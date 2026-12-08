"""Replay the eight pass-2 BTC cases and independently reconcile their recorded traces.

From the project directory, run python replay/compare.py after building quant-replay in release mode.
Traces are stored in typed Parquet with a verified reconstruction of the native JSON bytes.
"""

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "replay"
sys.path.insert(0,str(ROOT / "experiments"))
from perp_files import read_tape
from record_tables import read_document, write_document
HOUR = 3_600_000
CASES = (
    ("cash-1x", "cash", "one"),
    ("hold-1x", "hold", "one"),
    ("ema-1x", "graph", "one"),
    ("ema-3x", "graph", "three"),
)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def require(condition, label):
    if not condition:
        raise ValueError(label)


def close(actual, expected, label):
    if not math.isclose(actual, expected, rel_tol=1e-10, abs_tol=1e-7):
        raise ValueError(f"{label}: got {actual:.12g}, expected {expected:.12g}")


def month(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m")


def validate_tape(t):
    require(t["instrument"] == "BINANCE:USD-M:BTCUSDT", "Expected Binance USD-M BTCUSDT")
    require(t["step_ms"] == HOUR and t["start_ms"] % HOUR == 0, "Expected hourly UTC tape")
    require(t["end_ms"] == t["start_ms"] + len(t["bars"]) * HOUR, "Incomplete replay period")
    for i, b in enumerate(t["bars"]):
        require(b["open_ms"] == t["start_ms"] + i * HOUR, f"UTC continuity at {i}")
        for field in ("trade", "mark"):
            o, h, l, c = b[field]
            require(
                all(math.isfinite(x) and x > 0 for x in (o, h, l, c)), f"Invalid {field} at {i}"
            )
            require(l <= min(o, c) and max(o, c) <= h, f"Invalid {field} extrema at {i}")
    times = [f["time_ms"] for f in t["funding"]]
    require(
        times == sorted(set(times)) and all(t["start_ms"] <= x < t["end_ms"] for x in times),
        "Funding timestamps must be chronological, unique, and in the recorded period",
    )
    require(
        all(math.isfinite(f["rate"]) and f["settlement_mark"] > 0 for f in t["funding"]),
        "Missing actual funding settlement marks or rates",
    )


def run_native(
    binary,
    data,
    profile,
    strategy,
    output_path,
    graph=None,
    output_node="side",
    warmup_bars=24,
    expect_ok=True,
):
    argv = [
        str(binary),
        "--data",
        str(data),
        "--profile",
        str(profile),
        "--strategy",
        strategy,
        "--output",
        str(output_path),
        "--warmup-bars",
        str(warmup_bars),
    ]
    if strategy == "graph":
        argv.extend(["--graph", str(graph), "--output-node", output_node])
    if os.name == "nt":
        sys.path.insert(0, str(ROOT / "bench"))
        try:
            from benchmark import read_memory
        finally:
            sys.path.pop(0)
    with tempfile.TemporaryFile() as logs:
        started = time.perf_counter_ns()
        proc = subprocess.Popen(
            argv,
            stdout=logs,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if os.name == "nt":
            # The live process handle pins the kernel object (including its peak working set) after exit.
            sample, release = read_memory(proc.pid)
            try:
                rc = proc.wait()
                finished = time.perf_counter_ns()
                _, peak = sample()
            finally:
                release()
        else:
            _, status, usage = os.wait4(proc.pid, 0)
            finished = time.perf_counter_ns()
            rc = proc.returncode = os.waitstatus_to_exitcode(status)
            peak = int(usage.ru_maxrss) * (1 if sys.platform == "darwin" else 1024)
        logs.seek(0)
        message = logs.read().decode("utf-8", errors="replace").strip()
    if expect_ok:
        require(rc == 0 and output_path.is_file(), f"Replay failed ({rc}): {message}")
    else:
        require(rc != 0, "Invalid replay unexpectedly succeeded")
    return {"wall_ms": (finished - started) / 1e6, "peak_rss_bytes": peak, "message": message}


_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?')


def _wire(doc, layout):
    orders = {tuple(sorted(v)): v for v in layout["key_orders"]}

    def restore(v):
        if isinstance(v, dict):
            keys = sorted(v)
            return {k: restore(v[k]) for k in orders.get(tuple(keys), keys)}
        if isinstance(v, list):
            return [restore(i) for i in v]
        return v

    wire = json.dumps(restore(doc), separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if layout["float_spellings"]:
        spellings = layout["float_spellings"]
        wire = _TOKEN.sub(lambda m: spellings.get(m[0], m[0]), wire)
    return (wire + layout["newline"]).encode()


def save_trace(source, destination):
    """Keep enough JSON lexical metadata to verify the exact native receipt without a second copy."""
    raw = source.read_bytes()
    spellings, orders = {}, {}

    def number(token):
        value = float(token)
        if repr(value) != token:
            spellings[repr(value)] = token
        return value

    def ordered(pairs):
        d = dict(pairs)
        keys = tuple(sorted(d))
        if list(d) != list(keys):
            orders[keys] = list(d)
        return d

    doc = json.loads(raw, parse_float=number, object_pairs_hook=ordered)
    layout = {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "newline": "\n" if raw.endswith(b"\n") else "",
        "key_orders": list(orders.values()),
        "float_spellings": spellings,
    }
    require(
        _wire(doc, layout) == raw, "Receipt bytes could not be preserved by this Parquet schema"
    )
    groups = [
        k for k, v in doc.items() if isinstance(v, list) and all(isinstance(row, dict) for row in v)
    ]
    require("_json_receipt" not in doc, "Reserved receipt metadata field")
    write_document(destination, dict(doc, _json_receipt=layout), groups)


def read_trace(path, expected=None):
    if path.suffix == ".parquet":
        doc = read_document(path)
        layout = doc.pop("_json_receipt")
        sha256 = hashlib.sha256(_wire(doc, layout)).hexdigest()
        require(sha256 == layout["sha256"], f"Native receipt digest mismatch for {path.name}")
    else:
        raw = gzip.decompress(path.read_bytes())
        sha256, doc = hashlib.sha256(raw).hexdigest(), json.loads(raw)
    require(
        expected is None or sha256 == expected,
        f"Receipt differs from published digest for {path.name}",
    )
    return doc


def preferred_tape(path):
    parquet = path.with_suffix(".parquet")
    return parquet if parquet.is_file() else path


def expected_sides(tape, strategy, graph, warmup=24):
    """Reconstruct this specific exported EMA decision from raw closes without native code."""
    bars = tape["bars"]
    if strategy == "cash":
        return [0] * len(bars)
    if strategy == "hold":
        return [None] * (warmup - 1) + [1] * (len(bars) - warmup + 1)
    ops = {n["id"]: n for n in graph["nodes"]}
    require(
        len(ops) == 4
        and ops["side"]["op"] == "threshold"
        and ops["side"]["inputs"] == ["distance"]
        and ops["distance"]["op"] == "pct"
        and ops["distance"]["inputs"] == ["p", "ema"]
        and ops["ema"]["op"] == "ema"
        and ops["ema"]["inputs"] == ["p"]
        and ops["p"]["op"] == "source"
        and ops["p"]["params"]["field"] == "close",
        "Unsupported EMA graph topology for independent check",
    )
    window = ops["ema"]["params"]["window"]
    band = ops["side"]["params"]["band"]
    alpha = 2 / (window + 1)
    ema = None
    sides = []
    for i, b in enumerate(bars):
        price = b["trade"][3]
        ema = price if ema is None else ema + alpha * (price - ema)
        value = 100 * (price / ema - 1)
        sides.append(
            None
            if i + 1 < max(warmup, window)
            else 1 if value > band else -1 if value < -band else 0
        )
    return sides


def expected_hold(tape, profile, warmup=24):
    """Closed-form two-fill buy-and-hold check including the millisecond funding clock."""
    entry = tape["bars"][warmup]
    leave = tape["bars"][-1]
    e = entry["trade"][0]
    x = leave["trade"][3]
    slip = profile["slippage_bps"] / 10000
    fee = profile["fee_bps"] / 10000
    lev = profile["leverage"]
    qty = (profile["initial_equity"] * profile["margin_fraction"] * lev) / (
        (1 + lev * fee) * e * (1 + slip)
    )
    carry = -qty * math.fsum(
        ev["rate"] * ev["settlement_mark"]
        for ev in tape["funding"]
        if ev["time_ms"] > entry["open_ms"]
    )
    net = (
        qty * (x * (1 - slip) - e * (1 + slip))
        + carry
        - fee * qty * (x * (1 - slip) + e * (1 + slip))
    )
    return {"quantity": qty, "funding": carry, "final_equity": profile["initial_equity"] + net}


def reconcile(tape, trace, profile, strategy, graph):
    """Audit the published bracket-free profiles with an independent, signed-notional cash ledger."""
    bars = tape["bars"]
    initial = profile["initial_equity"]
    fee_rate = profile["fee_bps"] / 10000
    slip_rate = profile["slippage_bps"] / 10000
    require(
        profile["end_policy"] == "close_at_end"
        and profile["take_profit_pct"] is None
        and profile["stop_loss_pct"] is None,
        "Comparison audit expects terminal close and no brackets",
    )
    require(
        not trace["rejections"] and not trace["ambiguities"],
        "Unexpected ambiguous or rejected event in comparison",
    )
    require(trace["open_position"] is None, "Terminal position remains open")
    sides = expected_sides(tape, strategy, graph)
    if strategy == "graph":
        expected = [
            {"source_bar_open_ms": b["open_ms"], "side": s} for b, s in zip(bars[23:], sides[23:])
        ]
        require(
            trace["graph_signals_at_close"] == expected,
            "Independent close-only EMA decisions disagree",
        )
    require(len(trace["equity_curve"]) == len(bars), "Missing hourly equity observations")
    require(
        len(trace["funding_events"]) == len(tape["funding"]), "Missing or extra funding settlements"
    )
    funding = defaultdict(list)
    for event, raw in zip(trace["funding_events"], tape["funding"]):
        require(
            event["time_ms"] == raw["time_ms"] and event["mark_source"] == "settlement_mark",
            "Settlement source or clock mismatch",
        )
        for field in ("rate", "interval_hours", "settlement_mark"):
            close(event[field], raw[field], field)
        funding[(raw["time_ms"] // HOUR) * HOUR].append((event, raw))
    fills = defaultdict(list)
    for item in trace["fills"]:
        require(
            tape["start_ms"] <= item["bar_open_ms"] < tape["end_ms"]
            and item["bar_open_ms"] % HOUR == 0,
            "Invalid fill bar",
        )
        fills[item["bar_open_ms"]].append(item)
    trades = iter(trace["trades"])
    by = {s: defaultdict(float) for s in (-1, 0, 1)}
    monthly = {}
    previous_equity = peak = quote = initial
    previous_open_pnl = drawdown = 0.0
    active = None

    def held():
        return active["side"] if active is not None else 0

    def units():
        return active["qty"] * held() if active else 0.0

    for i, (b, snapshot) in enumerate(zip(bars, trace["equity_curve"])):
        t = b["open_ms"]
        m = month(t)
        if m not in monthly:
            monthly[m] = {
                "begin_equity": previous_equity,
                "begin_gross_unrealized": previous_open_pnl,
                "gross_realized": 0.0,
                "fees": 0.0,
                "slippage": 0.0,
                "funding": 0.0,
                "fills": 0,
            }
        bucket = monthly[m]

        def credit(pair):
            nonlocal quote
            event, raw = pair
            require(
                event["side"] == held() and event["bar_open_ms"] == t,
                "Settlement on the wrong side or bar",
            )
            close(event["quantity"], abs(units()), "Settlement quantity")
            owed = -units() * raw["settlement_mark"] * raw["rate"]
            close(event["amount"], owed, "Signed settlement")
            quote += owed
            bucket["funding"] += owed
            by[held()]["funding"] += owed
            if active:
                active["funded"] += owed

        def execute(f):
            nonlocal quote, active
            s = f["side"]
            entry = f["action"] == "entry"
            qty = f["quantity"]
            require(s in (-1, 1) and qty > 0, "Invalid side/quantity")
            require(f["time_exact"], "Unexpected intrabar exit in the bracket-free archive cases")
            at_end = f["reason"] == "end_of_tape"
            if at_end:
                require(
                    i == len(bars) - 1
                    and not entry
                    and f["time_ms"] == t + HOUR
                    and f["decision_bar_open_ms"] is None,
                    "Invalid terminal exit",
                )
            else:
                require(
                    i >= 24 and f["time_ms"] == t and f["decision_bar_open_ms"] == t - HOUR,
                    "Invalid decision/execution clock",
                )
                require(
                    f["reason"] in ("decision", "decision_flat", "decision_flip"),
                    "Unexpected non-decision fill",
                )
            ref = b["trade"][3 if at_end else 0]
            mark = b["mark"][3 if at_end else 0]
            close(f["reference_price"], ref, "Reference trade price")
            close(f["mark_price"], mark, "Reference mark")
            direction = s if entry else -s
            px = ref * (1 + direction * slip_rate)
            fee = qty * px * fee_rate
            slip = qty * abs(px - ref)
            for value, expected, label in [
                (f["fill_price"], px, "slipped fill"),
                (f["fee"], fee, "fee"),
                (f["slippage"], slip, "slippage"),
                (f["liquidation_fee"], 0, "liquidation fee"),
            ]:
                close(value, expected, label)
            if entry:
                require(
                    not active and sides[i - 1] == s,
                    "New entry violates prior close signal or single-position rule",
                )
                margin = quote * profile["margin_fraction"] / (1 + profile["leverage"] * fee_rate)
                close(qty, margin * profile["leverage"] / px, "Position size")
                close(f["initial_margin"], margin, "Isolated margin")
                active = {
                    "side": s,
                    "qty": qty,
                    "px": px,
                    "reference": ref,
                    "margin": margin,
                    "funded": 0.0,
                    "fee": fee,
                    "slippage": slip,
                    "entry_ms": t,
                }
            else:
                require(active and s == held() and (at_end or s != sides[i - 1]), "Unexpected exit")
                close(qty, active["qty"], "Closed units")
                trade = next(trades)
                require(
                    trade["side"] == s
                    and trade["entry_time_ms"] == active["entry_ms"]
                    and trade["exit_time_ms"] == f["time_ms"]
                    and trade["exit_reason"] == f["reason"],
                    "Trade has different fills",
                )
                gross = s * qty * (ref - active["reference"])
                total_slip = slip + active["slippage"]
                charges = fee + active["fee"]
                mapped = {
                    "gross_realized": gross,
                    "pnl_at_fills": s * qty * (px - active["px"]),
                    "initial_margin": active["margin"],
                    "fees": charges,
                    "slippage": total_slip,
                    "funding": active["funded"],
                    "net_pnl": gross - total_slip - charges + active["funded"],
                    "liquidation_fee": 0.0,
                    "insurance_credit": 0.0,
                }
                for field, value in mapped.items():
                    close(trade[field], value, "Closed trade " + field)
                by[s]["gross_realized"] += gross
                bucket["gross_realized"] += gross
                active = None
            quote -= direction * qty * px + fee
            by[s]["fees"] += fee
            by[s]["slippage"] += slip
            by[s]["entries" if entry else "exits"] += 1
            bucket["fills"] += 1
            bucket["fees"] += fee
            bucket["slippage"] += slip

        for ev in funding[t]:
            if ev[1]["time_ms"] == t:
                credit(ev)
        for f in fills[t]:
            if f["reason"] != "end_of_tape":
                execute(f)
        target = 0 if i < 24 else sides[i - 1]
        if target is not None:
            require(held() == target, "Position not aligned with the previous closed-bar signal")
        by[held()]["exposure_bars"] += 1
        for ev in funding[t]:
            if ev[1]["time_ms"] > t:
                credit(ev)
        if active:
            adverse = b["mark"][2 if held() == 1 else 1]
            margin = active["margin"] + active["funded"] + units() * (adverse - active["px"])
            floor = max(
                0.0,
                abs(units()) * adverse * profile["maintenance_margin_rate"]
                - profile["maintenance_amount"],
            )
            require(margin > floor, "Unreported maintenance breach")
        for f in fills[t]:
            if f["reason"] == "end_of_tape":
                execute(f)
        equity = quote + units() * b["mark"][3]
        gross_open = units() * (b["mark"][3] - active["reference"]) if active else 0.0
        open_at_fills = units() * (b["mark"][3] - active["px"]) if active else 0.0
        collateral = active["margin"] + active["funded"] if active else 0.0
        threshold = snapshot["liquidation_mark"]
        if active is None:
            require(threshold is None, "A flat account has no liquidation mark")
        elif threshold is None:
            require(
                units() > 0 and collateral - units() * active["px"] >= -1e-7,
                "Missing positive liquidation mark",
            )
        else:
            require(threshold > 0, "Liquidation mark is outside positive prices")
            close(
                collateral + units() * (threshold - active["px"]),
                max(
                    0.0,
                    abs(units()) * threshold * profile["maintenance_margin_rate"]
                    - profile["maintenance_amount"],
                ),
                "Marked collateral equals maintenance at the reported liquidation mark",
            )
        require(
            snapshot["bar_open_ms"] == t
            and snapshot["close_ms"] == t + HOUR
            and snapshot["side"] == held(),
            "Snapshot clock or side",
        )
        for field, v in {
            "equity": equity,
            "quantity": abs(units()),
            "isolated_collateral": collateral,
            "unrealized_at_fills": open_at_fills,
            "free_cash": equity - collateral - open_at_fills,
            "mark_close": b["mark"][3],
            "trade_close": b["trade"][3],
        }.items():
            close(snapshot[field], v, "Hourly " + field)
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
        bucket["end_equity"] = previous_equity = equity
        bucket["end_gross_unrealized"] = previous_open_pnl = gross_open
    require(next(trades, None) is None, "Extra trades without fills")
    stats = trace["summary"]
    by_side = trace["by_side"]
    for s, k in ((-1, "short"), (0, "flat"), (1, "long")):
        sums = by[s]
        sums["net_pnl"] = sums["gross_realized"] - sums["fees"] - sums["slippage"] + sums["funding"]
        for field, value in by_side[k].items():
            close(value, sums[field], k + " " + field)
    for field in (
        "gross_realized",
        "gross_unrealized",
        "fees",
        "slippage",
        "funding",
        "liquidation_fees",
        "insurance_credit",
        "net_pnl",
    ):
        close(stats[field], sum(a[field] for a in by.values()), "Total " + field)
    close(stats["final_equity"], previous_equity, "Closing equity")
    close(stats["net_pnl"], previous_equity - initial, "Net P&L")
    close(stats["max_drawdown"], drawdown, "Hourly close drawdown")
    require(
        stats["closed_trades"] == len(trace["trades"]) and stats["bars"] == len(bars),
        "Summary counts",
    )
    for m, bb in monthly.items():
        net = (
            bb["gross_realized"]
            + bb["end_gross_unrealized"]
            - bb["begin_gross_unrealized"]
            - bb["fees"]
            - bb["slippage"]
            + bb["funding"]
        )
        close(net, bb["end_equity"] - bb["begin_equity"], "Monthly P&L " + m)
        bb["net_pnl"] = net
        bb["return_pct"] = 100 * net / bb["begin_equity"]
    if strategy == "hold":
        require(len(trace["fills"]) == 2 and len(trace["trades"]) == 1, "Hold turnover")
        hold = expected_hold(tape, profile)
        close(trace["fills"][0]["quantity"], hold["quantity"], "Buy-and-hold quantity")
        for field in ("funding", "final_equity"):
            close(stats[field], hold[field], "Closed-form hold " + field)
    return {
        "monthly": monthly,
        "funding_events": len(tape["funding"]),
        "fills": len(trace["fills"]),
        "rejections": len(trace["rejections"]),
        "ambiguities": len(trace["ambiguities"]),
    }


def check_prefix(jan, q1, cutoff):
    # Terminal flattening at January's last close is intentionally absent from a continuing Q1 account.
    for field, clock in (
        ("equity_curve", "close_ms"),
        ("graph_signals_at_close", "source_bar_open_ms"),
        ("fills", "time_ms"),
        ("funding_events", "time_ms"),
        ("trades", "exit_time_ms"),
    ):
        a = [s for s in jan[field] if s[clock] < cutoff]
        b = [s for s in q1[field] if s[clock] < cutoff]
        require(a == b, "January/Q1 prefix differs for " + field)
    ongoing = next(row for row in q1["equity_curve"] if row["close_ms"] == cutoff)
    terminal = jan["equity_curve"][-1]
    exits = [f for f in jan["fills"] if f["reason"] == "end_of_tape"]
    adjustment = 0.0
    if exits:
        (f,) = exits
        adjustment = (
            ongoing["side"] * ongoing["quantity"] * (f["reference_price"] - ongoing["mark_close"])
            - f["fee"]
            - f["slippage"]
        )
    close(
        terminal["equity"] - ongoing["equity"],
        adjustment,
        "Terminal flatten versus ongoing month-end mark",
    )
    return {
        "unchanged_hourly_closes_before_cutoff": len(jan["equity_curve"]) - 1,
        "standalone_january_final_equity": terminal["equity"],
        "continuing_q1_january_mark": ongoing["equity"],
        "january_terminal_adjustment": adjustment,
    }


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    binary_name = "quant-replay" + (".exe" if os.name == "nt" else "")
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release" / binary_name)
    parser.add_argument("--data-dir", type=Path, default=HERE / "data")
    parser.add_argument("--profiles", type=Path, default=HERE / "profiles")
    parser.add_argument("--graph", type=Path, default=HERE / "ema-side.json")
    parser.add_argument("--output-dir", type=Path, default=HERE / "results")
    args = parser.parse_args()
    tapes = {period: args.data_dir / f"{period}.json" for period in ("jan", "q1")}
    profiles = {name: args.profiles / f"{name}.json" for name in ("one", "three")}
    graph = json.loads(args.graph.read_bytes())
    report = {
        "timing": "One fresh release process per case. Wall clock covers process launch through exit, including input and output file I/O. Peak resident memory is the OS lifetime high-water mark for that process.",
        "platform": platform.platform(),
        "binary_sha256": sha(args.binary),
        "graph_sha256": sha(args.graph),
        "output_node": "side",
        "warmup_bars": 24,
        "profile_sha256": {k: sha(p) for k, p in profiles.items()},
        "profiles": {k: json.loads(p.read_bytes()) for k, p in profiles.items()},
        "inputs": {},
        "cases": [],
        "january_prefix": {},
    }
    args.output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="replay-stage-", dir=args.output_dir) as stage_dir:
        stage = Path(stage_dir)
        jan = {}
        jan_tape = None
        files = []
        for period, input_path in tapes.items():
            path = preferred_tape(input_path)
            source, tape = read_tape(path)
            native_input = stage / f"{period}.input.json"
            native_input.write_bytes(source)
            validate_tape(tape)
            report["inputs"][period] = {
                "sha256": hashlib.sha256(source).hexdigest(),
                "storage_sha256": sha(path),
                "instrument": tape["instrument"],
                "start_ms": tape["start_ms"],
                "end_ms": tape["end_ms"],
                "bars": len(tape["bars"]),
                "settlements": len(tape["funding"]),
            }
            if period == "jan":
                jan_tape = tape
            else:
                require(
                    jan_tape["start_ms"] == tape["start_ms"]
                    and tape["bars"][: len(jan_tape["bars"])] == jan_tape["bars"],
                    "January candle prefix mismatch",
                )
                require(
                    [f for f in tape["funding"] if f["time_ms"] < jan_tape["end_ms"]]
                    == jan_tape["funding"],
                    "January settlement prefix mismatch",
                )
            for case, strategy, profile in CASES:
                name = f"{period}-{case}"
                raw = stage / f"{name}.json"
                timing = run_native(args.binary, native_input, profiles[profile], strategy, raw, args.graph)
                trace = json.loads(raw.read_bytes())
                provenance = trace["provenance"]
                expected = {
                    "market_sha256": report["inputs"][period]["sha256"],
                    "profile_sha256": report["profile_sha256"][profile],
                    "warmup_bars": 24,
                    "strategy": strategy,
                    "first_eligible_open_ms": tape["start_ms"] + 24 * HOUR,
                }
                if strategy == "graph":
                    expected.update(
                        graph_sha256=report["graph_sha256"],
                        graph=graph,
                        output_node="side",
                        decision_lookahead_bars=0,
                    )
                require(
                    all(provenance.get(k) == v for k, v in expected.items()),
                    "Trace provenance differs from invoked inputs",
                )
                current_profile = report["profiles"][profile]
                checked = reconcile(tape, trace, current_profile, strategy, graph)
                if period == "jan":
                    jan[case] = trace
                else:
                    report["january_prefix"][case] = check_prefix(
                        jan[case], trace, jan_tape["end_ms"]
                    )
                packed = stage / f"{name}.trace.parquet"
                save_trace(raw, packed)
                files.append(packed)
                report["cases"].append(
                    {
                        "case": case,
                        "period": period,
                        "strategy": strategy,
                        "profile": profile,
                        "trace": packed.name,
                        "trace_sha256": sha(raw),
                        "parquet_sha256": sha(packed),
                        "wall_ms": round(timing["wall_ms"], 3),
                        "peak_rss_bytes": timing["peak_rss_bytes"],
                        "summary": trace["summary"],
                        "by_side": trace["by_side"],
                        **checked,
                    }
                )
                print(
                    f"{name:14s} {timing['wall_ms']:7.2f} ms  {timing['peak_rss_bytes']/2**20:6.2f} MiB  {trace['summary']['final_equity']:,.2f} final equity",
                    flush=True,
                )
        summary = stage / "comparison.json"
        summary.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        for file in [*files, summary]:
            file.replace(args.output_dir / file.name)


if __name__ == "__main__":
    main()
