"""Five-minute replay from graph signals and graph-specified stops."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import math
from pathlib import Path
from statistics import mean
import sys

from intraday_market import CACHE, DAY, FOLDS, ROOT, STEP, clocks, load, utc

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from quant import APIError, Client


VARIANTS = {"ny-session": ("session", True), "ny-rolling": ("rolling", True),
            "ny-no-band": ("none", True), "always-rolling": ("rolling", False),
            "always-no-band": ("none", False)}
VARIANT_IDS = {name: name.replace("-", "_") for name in VARIANTS}
TAPE = CACHE / "tape.json"


def available_at_close(output):
    return output.get("decision_lookahead", output["lookahead"]) == 0


@dataclass
class Position:
    side: int
    entry: float
    qty: float
    opened: int
    stop: float | None
    extreme: float
    before: float
    reference: float
    initial_stop: float | None
    decision_ms: int
    funding: float = 0.


def simulate(bars, funding, lo, hi, variant, fee, slip, graph_outputs, *,
             initial_cash=1., side_filter="both", enforce_session=False, trace=None,
             trail_mode="distance"):
    """Replay signed graph outputs using the pinned five-minute execution profile."""
    ny = VARIANTS[variant][1]
    cash = initial_cash
    daily, trades = [], []
    pos = None
    pending = None
    pending_exit = None
    exit_labels = graph_outputs.get("exit_signal")
    price_trail = trail_mode == "price"
    initial_enabled = graph_outputs["initial_stop"] is not None
    trail_enabled = graph_outputs["trail_stop"] is not None

    def close(p, t, reason, bar_open, exact=True):
        nonlocal cash, pos
        side, entry, qty = pos.side, pos.entry, pos.qty
        fill = p * (1-side*slip)
        cash += side * qty * (fill-entry) - qty*fill*fee
        row = {"side": "long" if side > 0 else "short", "entry_ms": pos.opened,
               "exit_ms": t, "hold_minutes": (t-pos.opened)/60000,
               "net": cash-pos.before, "funding": pos.funding, "reason": reason,
               "weekend_entry": datetime.fromtimestamp(pos.opened/1000, timezone.utc).weekday() >= 5}
        if trace is not None:
            row.update(id=f"t{pos.opened}", decision_ms=pos.decision_ms,
                       source_bar_ms=pos.decision_ms-STEP, entry_price=entry, entry_reference=pos.reference,
                       exit_price=fill, exit_reference=p, exit_bar_ms=bar_open, exit_time_exact=exact,
                       initial_stop=pos.initial_stop, exit_stop=pos.stop, quantity=qty,
                       gross=side*qty*(p-pos.reference), fees=qty*(entry+fill)*fee,
                       slippage=qty*(abs(entry-pos.reference)+abs(fill-p)), equity_after=cash)
        trades.append(row)
        pos = None

    for i in range(lo, hi):
        b = bars[i]
        # At a settlement boundary only a position held entering the boundary pays.
        if pos and b.t in funding:
            rate, mark = funding[b.t]
            debit = -pos.side*pos.qty*mark*rate
            cash += debit
            pos.funding += debit
        if pos:
            if trace is not None and pos.stop is not None:
                trace["stops"].append([b.t, pos.stop, f"t{pos.opened}"])
            minute = clocks(b.t)[1]
            reason = ("fold end" if i == hi-1 else "NY flat" if ny and minute >= 955
                      else "6h limit" if not ny and b.t-pos.opened >= 72*STEP else None)
            if reason:
                if pending_exit is not None:
                    pending_exit["status"] = "exit_superseded"
                close(b.o,b.t,reason,b.t)
            elif pending_exit is not None:
                # The existing protective order is live before a discretionary exit at this open.
                stopped = pos.stop is not None and (b.o-pos.stop)*pos.side <= 0
                pending_exit["status"] = "stopped_at_open" if stopped else "exited"
                close(b.o, b.t, "stop" if stopped else "graph exit", b.t)
        pending_exit = None
        if pending and not pos and i < hi-1:
            side, initial, issued = pending
            fill = b.o * (1+side*slip)
            qty = cash / fill
            stop = fill-side*initial if initial_enabled else None
            pos = Position(side, fill, qty, b.t, stop, fill, cash, b.o, stop, issued)
            cash -= qty*fill*fee
            if trace is not None and stop is not None:
                trace["stops"].append([b.t, stop, f"t{b.t}"])
        pending = None
        if pos:
            side, stop = pos.side, pos.stop
            if stop is not None and ((side > 0 and b.l <= stop) or (side < 0 and b.h >= stop)):
                price = min(b.o,stop) if side > 0 else max(b.o,stop)
                close(price,b.t if price == b.o else b.t+STEP,"stop",b.t,price == b.o)
            elif trail_enabled:
                trail = graph_outputs["trail_stop"][i]
                if trail is not None or not price_trail:
                    if trail is None or not math.isfinite(trail) or trail <= 0:
                        raise ValueError(f"Missing or invalid active graph trailing {trail_mode}")
                    if price_trail:
                        candidate = trail
                    else:
                        extreme = max(pos.extreme,b.h) if side > 0 else min(pos.extreme,b.l)
                        candidate = extreme - side*trail
                        pos.extreme = extreme
                    # The next candle is the first candle the updated stop can affect.
                    pos.stop = candidate if stop is None else (max(stop,candidate) if side > 0 else min(stop,candidate))
        value = graph_outputs[variant.replace("-", "_")][i]
        if value not in (None, -1, 0, 1):
            raise ValueError("Choose a signed entry output with values -1, 0 or +1. A threshold node can convert a score.")
        signal = int(value or 0)
        initial = graph_outputs["initial_stop"][i] if initial_enabled else None
        exit_label = exit_labels[i] if exit_labels is not None else None
        if exit_label == 1:
            exit_event = {
                "bar_ms": b.t, "decision_ms": b.t+STEP, "price": b.c, "side": "flat",
                "status": "exit_requested" if pos else "exit_requested_flat",
                "trade_id": f"t{pos.opened}" if pos else None, "label": value, "exit_label": exit_label,
            }
            if pos:
                pending_exit = exit_event
            if trace is not None:
                trace["signals"].append(exit_event)
        elif signal:
            side_name = "long" if signal > 0 else "short"
            session_ok = True
            if enforce_session and ny:
                _, minute, regular = clocks(b.t+STEP)
                session_ok = regular and 580 <= minute <= 900
            if side_filter not in ("both", side_name):
                status = "side_filtered"
            elif not session_ok:
                status = "session_closed"
            elif pos:
                status = "position_open"
            elif cash <= 0:
                status = "no_cash"
            elif initial_enabled and (initial is None or not math.isfinite(initial) or initial <= 0):
                status = "unavailable_stop"
            elif i+1 >= hi-1:
                status = "period_end"
            else:
                status = "entered"
                pending = (signal,initial,b.t+STEP)
            if trace is not None:
                entry_event = {"bar_ms":b.t, "decision_ms":b.t+STEP, "price":b.c, "side":side_name,
                               "status":status, "trade_id":f"t{b.t+STEP}" if pending else None}
                if exit_labels is not None:
                    entry_event.update(label=value, exit_label=exit_label)
                trace["signals"].append(entry_event)
        if (b.t+STEP) % DAY == 0:
            value = cash if not pos else cash + pos.side*pos.qty*(b.c-pos.entry)
            daily.append(value)
    return daily, trades


def summarize(levels, trades=None):
    eq = peak = 1.
    dd = 0.
    rs = []
    for fold in levels:
        last = 1.
        for value in fold:
            if last <= 0:
                raise ValueError("Non-positive research equity")
            r = value/last-1
            rs.append(r)
            last = value
            eq *= 1+r
            peak = max(peak,eq)
            dd = min(dd,eq/peak-1)
    downside = math.sqrt(mean([min(r,0.)**2 for r in rs])) if rs else 0
    return {"net_return": eq-1, "sortino": mean(rs)*math.sqrt(365)/downside if downside else None,
            "daily_max_drawdown": dd, "days": len(rs), "trades": None if trades is None else len(trades)}


def summarize_study(bars, spot, funding, sources, max_offset, fee, slip, graph_outputs, code_sha256):
    if not (math.isfinite(fee) and math.isfinite(slip) and 0 <= fee <= 100 and 0 <= slip <= 100):
        raise ValueError("fee and slip must each be 0 to 100 bps")
    result = {"study": "BTC five-minute graph replay", "version": 1,
              "code_sha256": code_sha256,
              "period_role": "Fixed chronological development evaluation; not a fresh holdout.",
              "fee_bps_per_side": fee, "slippage_bps_per_side": slip, "sources": sources,
              "funding_max_timestamp_offset_ms": max_offset, "folds": [], "aggregate": {}}
    combined = defaultdict(list)
    all_trades = defaultdict(list)
    f,s = fee/10000,slip/10000
    for start,end in FOLDS:
        a,b = [(utc(x)-bars[0].t)//STEP for x in (start,end)]
        if not 0 <= a < b <= len(bars) or bars[a].t != utc(start):
            raise ValueError("Fold outside fully available dataset")
        fold = {"start_utc":start,"end_utc_exclusive":end,"variants":{}}
        basis = spot[a].o*(1+s)*(1+f)
        hold = [spot[i].c/basis for i in range(a+287,b,288)]
        hold[-1] = spot[b-1].o*(1-s)*(1-f)/basis
        fold["variants"]["spot-hold"] = summarize([hold])
        combined["spot-hold"].append(hold)
        for v in VARIANTS:
            levels,trades = simulate(bars,funding,a,b,v,f,s,graph_outputs)
            combined[v].append(levels)
            all_trades[v].extend(trades)
            fold["variants"][v] = {**summarize([levels],trades), "trades_log":trades,"equity_utc_daily":levels}
        result["folds"].append(fold)
    for v,levels in combined.items():
        trades = all_trades.get(v)
        row = summarize(levels,trades)
        if trades is not None:
            row["side_breakdown"] = {side: {"count":sum(t["side"]==side for t in trades),
                "sum_net_fold_equity_units":sum(t["net"] for t in trades if t["side"]==side)}
                for side in ("long","short")}
            row["weekend_entries"] = sum(t["weekend_entry"] for t in trades)
            row["weekend_entry_sum_net_fold_equity_units"] = sum(t["net"] for t in trades if t["weekend_entry"])
        result["aggregate"][v] = row
    return result


def graph_replay(c, g, fee=4., slip=2.):
    if g.get("dataset_id")!="btc-5m-noise-v1":
        raise ValueError("Select the pinned BTCUSDT 5-minute experiment")
    market=c.call("/api/datasets/btc-5m-noise-v1")
    raw=TAPE.read_bytes()
    if market["revision"]!=hashlib.sha256(raw).hexdigest():
        raise ValueError("Server and local tape revision differ")
    from copy import deepcopy
    slim=deepcopy(g)
    wanted=set(VARIANT_IDS.values())
    slim["outputs"]=[o for o in slim["outputs"] if o["node"] in wanted or o["node"] in {"initial_stop","trail_stop"}]
    if {o["node"] for o in slim["outputs"]}!=wanted|{"initial_stop","trail_stop"}:
        raise ValueError("Expose all five entry gates and both stop distances as graph outputs")
    x=c.call("/api/preview",{"graph":slim,"start":market["start"],"end":market["end"],
                             "expected_dataset_revision":market["revision"],"response_format":"compact"})
    if not all(available_at_close(o) for o in x["outputs"]):
        raise ValueError("The study cannot replay forward-looking signals")
    outputs={o["node"]:o["scores"] for o in x["outputs"]}
    bars, spot, funding, sources, max_offset = load(False)
    result = summarize_study(bars, spot, funding, sources, max_offset, fee, slip, outputs,
                             hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    result["graph_hash"]=c.call("/api/validate",{"graph":g})["graph_hash"]
    result["native_preview_graph_hash"]=x["graph_hash"]
    result["dataset_revision"]=market["revision"]
    return result
