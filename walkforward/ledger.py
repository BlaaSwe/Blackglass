"""Replay issued targets in fresh fold accounts, retaining the native receipts.

Returns and drawdowns are fractions. Sortino uses arithmetic UTC-day returns,
zero minimum acceptable return, the all-days downside RMS, and sqrt(365).
Turnover is gross executed fill notional (entries and exits) per initial equity.
Linked turnover scales each independently funded fold by the preceding linked
equity. USDT figures sum the actual independent accounts rather than rescaling.
"""

from collections import defaultdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from bench.benchmark import read_memory
from replay.compare import HOUR, close, require, save_trace, sha
from perp_files import read_tape, write_tape

DAY = 24 * HOUR
LATENCIES = (0, HOUR)
TOTAL_FIELDS = (
    "initial_equity",
    "final_equity",
    "net_pnl",
    "long_net_pnl",
    "short_net_pnl",
    "gross_realized",
    "fees",
    "slippage",
    "funding",
    "liquidation_fees",
    "insurance_credit",
    "fill_notional",
    "trades",
    "fills",
    "long_bars",
    "short_bars",
    "flat_bars",
    "bars",
    "funding_events",
    "funded_events",
    "issued_decisions",
    "unscheduled_decisions",
    "rejections",
    "ambiguities",
    "wall_ms",
    "cpu_ms",
)


def utc_date(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date().isoformat()


def daily_metrics(daily):
    growth = peak = 1.0
    drawdown = 0.0
    returns = [row["return"] for row in daily]
    require(bool(returns), "A ledger needs at least one active day")
    for r in returns:
        require(math.isfinite(r) and r >= -1, "Invalid daily account return")
        growth *= 1 + r
        peak = max(peak, growth)
        drawdown = max(drawdown, 1 - growth / peak)
    downside = math.sqrt(math.fsum(min(r, 0) ** 2 for r in returns) / len(returns))
    return {
        "days": len(returns),
        "net_return": growth - 1,
        "daily_max_drawdown": drawdown,
        "sortino": (
            math.sqrt(365) * (math.fsum(returns) / len(returns)) / downside if downside else None
        ),
    }


def _process(argv):
    """Measure only the native process, including startup, file I/O and exit."""
    with tempfile.TemporaryFile() as logs:
        start = time.perf_counter_ns()
        proc = subprocess.Popen(
            argv,
            stdout=logs,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            sample, release = read_memory(proc.pid)
            try:
                status = proc.wait()
                finished = time.perf_counter_ns()
                _, peak = sample()
                created, exited, kernel, user = (ctypes.c_ulonglong() for _ in range(4))
                get_times = ctypes.WinDLL("kernel32", use_last_error=True).GetProcessTimes
                get_times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
                if not get_times(
                    int(proc._handle), *(ctypes.byref(x) for x in (created, exited, kernel, user))
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                cpu = (kernel.value + user.value) / 10000
            finally:
                release()
        else:
            _, status_code, usage = os.wait4(proc.pid, 0)
            finished = time.perf_counter_ns()
            status = proc.returncode = os.waitstatus_to_exitcode(status_code)
            peak = int(usage.ru_maxrss) * (1 if sys.platform == "darwin" else 1024)
            cpu = (usage.ru_utime + usage.ru_stime) * 1000
        if status:
            logs.seek(0)
            raise RuntimeError(
                f"Native replay exited {status}: {logs.read().decode(errors='replace')}"
            )
    return {"wall_ms": (finished - start) / 1e6, "cpu_ms": cpu, "peak_rss_bytes": peak}


def _document(path, payload):
    path.write_bytes((json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n").encode())


def _clip(tape, start, end):
    require(
        start % DAY == 0 and end % DAY == 0 and start < end, "Expected whole UTC evaluation days"
    )
    first = start - HOUR
    require(
        tape["step_ms"] == HOUR and tape["start_ms"] <= first and end <= tape["end_ms"],
        "Fold needs a complete active window and the preceding hour",
    )
    i = (first - tape["start_ms"]) // HOUR
    bars = tape["bars"][i : i + (end - first) // HOUR]
    require(
        [b["open_ms"] for b in bars] == list(range(first, end, HOUR)), "Noncontinuous fold tape"
    )
    return {
        **tape,
        "start_ms": first,
        "end_ms": end,
        "bars": bars,
        "funding": [e for e in tape["funding"] if first <= e["time_ms"] < end],
    }


def _check_clock(orders, trace, start, end, latency):
    clock = trace["order_clock"]
    require(len(clock) == len(orders), "Native clock must cover every issued decision")
    scheduled = {}
    for order, receipt in zip(orders, clock):
        require(
            all(
                receipt[k] == order[k]
                for k in ("source_open_ms", "decision_ms", "feature_max_available_ms", "side")
            ),
            "Issued decision mismatch",
        )
        source, decision = order["source_open_ms"], order["decision_ms"]
        require(
            source % HOUR == 0
            and start - HOUR <= source < end
            and decision >= max(source + HOUR, order["feature_max_available_ms"]),
            "Noncausal order clock",
        )
        eligible = ((decision + latency + HOUR - 1) // HOUR) * HOUR
        expected = eligible if eligible < end else None
        require(receipt["fill_open_ms"] == expected, "Native latency scheduling mismatch")
        if expected is not None:
            require(expected not in scheduled, "Two decisions target one open")
            scheduled[expected] = order["side"]
    for f in trace["fills"]:
        if f["reason"] in ("decision", "decision_flip", "decision_flat"):
            t = f["time_ms"]
            require(
                t in scheduled and f["time_exact"] and f["phase"] == "open",
                "Found a decision fill on an ineligible or skipped row",
            )
            if f["action"] == "entry":
                require(scheduled[t] == f["side"], "Decision fill has wrong side")
    return scheduled


def _summarize(trace, tape, orders, start, end, latency):
    stats = trace["summary"]
    by = trace["by_side"]
    scheduled = _check_clock(orders, trace, start, end, latency)
    initial = stats["initial_equity"]
    curve = trace["equity_curve"]
    require(
        len(curve) == len(tape["bars"])
        and curve[0]["close_ms"] == start
        and curve[0]["side"] == 0
        and trace["open_position"] is None,
        "Fold account did not begin/end flat",
    )
    close(curve[0]["equity"], initial, "Prewindow equity")
    require(
        trace["profile"]["end_policy"] == "close_at_end",
        "Every independent fold requires terminal flattening",
    )
    require(
        all(start <= f["bar_open_ms"] < end for f in trace["fills"]),
        "Execution outside the active fold",
    )
    fills, events = defaultdict(list), defaultdict(list)
    for f in trace["fills"]:
        fills[f["bar_open_ms"]].append(f)
    raw_funding = tape["funding"]
    require(
        len(raw_funding) == len(trace["funding_events"]),
        "Native funding ledger omitted a tape event",
    )
    for raw, e in zip(raw_funding, trace["funding_events"]):
        require(
            raw["time_ms"] == e["time_ms"] and raw["rate"] == e["rate"],
            "Wrong source funding event",
        )
        if raw.get("settlement_mark") is not None:
            close(e["settlement_mark"], raw["settlement_mark"], "Funding settlement mark")
        close(
            e["amount"],
            -e["side"] * e["quantity"] * (e["settlement_mark"] or 0) * e["rate"],
            "Funding amount",
        )
        events[e["bar_open_ms"]].append(e)
    for e in events[start - HOUR]:
        require(
            e["side"] == 0 and e["quantity"] == 0 and e["amount"] == 0, "Warmup funding exposure"
        )

    daily = []
    quote = previous_day = peak = trough = initial
    qty = drawdown = turnover_usdt = 0.0
    exposed = {-1: 0, 0: 0, 1: 0}
    rejected_times = {r["bar_open_ms"] for r in trace["rejections"]}
    for bar, snap in zip(tape["bars"][1:], curve[1:]):
        t = bar["open_ms"]
        require(snap["bar_open_ms"] == t and snap["close_ms"] == t + HOUR, "Equity clock mismatch")
        open_qty = qty
        boundary_qty = qty
        exposure_qty = qty
        open_risk = False
        had_open_order = False
        has_intrabar_fill = False
        for f in fills[t]:
            side = f["side"] * (1 if f["action"] == "entry" else -1)
            change = side * f["quantity"]
            notional = f["fill_price"] * f["quantity"]
            turnover_usdt += notional
            quote -= change * f["fill_price"] + f["fee"] + f["liquidation_fee"]
            quote += f.get("insurance_credit", 0.0)
            qty += change
            if f["phase"].startswith("open"):
                open_qty = qty
                if f["reason"].startswith("decision"):
                    had_open_order = True
                    exposure_qty = qty
                else:
                    open_risk = True
                    if not had_open_order:
                        exposure_qty = qty
            elif f["phase"].startswith("intrabar"):
                has_intrabar_fill = True
        open_side = (exposure_qty > 0) - (exposure_qty < 0)
        exposed[open_side] += 1
        if t in scheduled and t not in rejected_times and not open_risk:
            require(open_side == scheduled[t], "Scheduled target was not executed")
        for e in events[t]:
            if e["time_ms"] == t or not has_intrabar_fill:
                expected_qty = boundary_qty if e["time_ms"] == t else open_qty
                close(e["side"] * e["quantity"], expected_qty, "Actual held BTC at funding receipt")
        quote += math.fsum(e["amount"] for e in events[t])
        equity = quote + qty * bar["mark"][3]
        close(equity, snap["equity"], "Hourly cash plus marked BTC vs native equity")
        close(qty, snap["quantity"] * snap["side"], "Hourly signed BTC")
        equity = snap["equity"]
        peak = max(peak, equity)
        trough = min(trough, equity)
        drawdown = max(drawdown, 1 - equity / peak)
        if (t + HOUR) % DAY == 0:
            if previous_day == 0:
                require(equity == 0, "Unexpected account resurrection")
            daily.append(
                {
                    "date": utc_date(t),
                    "start_equity": previous_day,
                    "end_equity": equity,
                    "return": equity / previous_day - 1 if previous_day else 0.0,
                }
            )
            previous_day = equity
    close(drawdown, stats["max_drawdown"], "Max hourly-close drawdown")
    close(previous_day, stats["final_equity"], "Terminal equity")
    close(
        previous_day - initial,
        sum(by[s]["net_pnl"] for s in ("long", "short")),
        "Long and short attribution",
    )
    for key, trade_key in (
        ("net_pnl", "net_pnl"),
        ("fees", "fees"),
        ("slippage", "slippage"),
        ("funding", "funding"),
        ("gross_realized", "gross_realized"),
        ("liquidation_fees", "liquidation_fee"),
        ("insurance_credit", "insurance_credit"),
    ):
        close(stats[key], math.fsum(x[trade_key] for x in trace["trades"]), "Closed-trade " + key)
    bars = (end - start) // HOUR
    long_bars, short_bars = [by[s]["exposure_bars"] for s in ("long", "short")]
    flat = by["flat"]["exposure_bars"] - 1
    require(
        long_bars + short_bars + flat == bars
        and exposed == {-1: short_bars, 0: flat, 1: long_bars},
        "Invalid exposure reconciliation",
    )
    result = {
        "bars": bars,
        "long_bars": long_bars,
        "short_bars": short_bars,
        "flat_bars": flat,
        "long_exposure": long_bars / bars,
        "short_exposure": short_bars / bars,
        "trades": len(trace["trades"]),
        "fills": len(trace["fills"]),
        "by_side": by | {"flat": by["flat"] | {"exposure_bars": flat}},
        "funding_events": sum(len(es) for t, es in events.items() if t >= start),
        "funded_events": sum(e["side"] != 0 for e in trace["funding_events"]),
        "issued_decisions": len(orders),
        "unscheduled_decisions": len(orders) - len(scheduled),
        "rejections": len(trace["rejections"]),
        "ambiguities": len(trace["ambiguities"]),
        "turnover": turnover_usdt / initial,
        "fill_notional": turnover_usdt,
        "max_drawdown": drawdown,
        "hourly_peak_ratio": peak / initial,
        "hourly_trough_ratio": trough / initial,
        "long_net_pnl": by["long"]["net_pnl"],
        "short_net_pnl": by["short"]["net_pnl"],
        "daily": daily,
        **daily_metrics(daily),
    }
    for field in (
        "initial_equity",
        "final_equity",
        "net_pnl",
        "fees",
        "slippage",
        "funding",
        "gross_realized",
        "liquidation_fees",
        "insurance_credit",
    ):
        result[field] = stats[field]
    close(result["net_return"], stats["net_pnl"] / initial, "Compounded daily account return")
    return result


def replay_fold(binary, tape, start_ms, end_ms, strategies, profile_path, outdir):
    """Replay the same issued decisions at zero and one-hour latency for every named strategy.

    Artifact paths in the output rows are relative to outdir. The fold subdirectory
    includes the exact market tape and profile bytes used to generate the receipts.
    """
    binary, profile_path, outdir = Path(binary).resolve(), Path(profile_path), Path(outdir)
    if not isinstance(tape, dict):
        tape = read_tape(Path(tape))[1]
    clipped = _clip(tape, start_ms, end_ms)
    fold = utc_date(start_ms)
    directory = outdir / f"{fold}_{utc_date(end_ms)}"
    directory.mkdir(parents=True, exist_ok=True)
    rows = []
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        stage = Path(tmp)
        data, profile = stage / "tape.json", stage / "profile.json"
        _document(data, clipped)
        profile.write_bytes(profile_path.read_bytes())
        require(
            json.loads(profile.read_bytes()).get("end_policy") == "close_at_end",
            "Expected terminal flatten",
        )
        tape_sha, profile_sha = sha(data), sha(profile)
        packed_tape = stage / "tape.parquet"
        write_tape(packed_tape,data.read_bytes())
        artifacts = [packed_tape, profile]
        source_receipt = packed_tape.with_suffix(".source.json")
        if source_receipt.exists():
            artifacts.append(source_receipt)
        for position, (name, orders) in enumerate(strategies.items()):
            orders = list(orders)
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name).strip("-") or "strategy"
            for latency in LATENCIES:
                stem = f"{position:02d}-{slug}-{latency // HOUR}h"
                decisions = stage / (stem + ".decisions.json")
                raw = stage / (stem + ".trace.json")
                _document(decisions, {"decisions": orders, "latency_ms": latency})
                timing = _process(
                    [
                        str(binary),
                        "--strategy",
                        "orders",
                        "--data",
                        str(data),
                        "--profile",
                        str(profile),
                        "--decisions",
                        str(decisions),
                        "--output",
                        str(raw),
                    ]
                )
                trace = json.loads(raw.read_bytes())
                p = trace["provenance"]
                decision_sha = sha(decisions)
                require(
                    p["market_sha256"] == tape_sha
                    and p["profile_sha256"] == profile_sha
                    and p["decisions_sha256"] == decision_sha
                    and p["latency_ms"] == latency,
                    "Mismatched native run provenance",
                )
                summary = _summarize(trace, clipped, orders, start_ms, end_ms, latency)
                packed = raw.with_suffix(".parquet")
                issued = decisions.with_suffix(".parquet")
                save_trace(raw, packed)
                save_trace(decisions, issued)
                artifacts.extend([packed, issued])
                rows.append(
                    {
                        "name": name,
                        "fold": fold,
                        "start_ms": start_ms,
                        "end_ms": end_ms,
                        "latency_ms": latency,
                        "receipt": (directory / packed.name).relative_to(outdir).as_posix(),
                        "decisions": (directory / issued.name).relative_to(outdir).as_posix(),
                        "receipt_sha256": sha(raw),
                        "decisions_sha256": decision_sha,
                        "receipt_parquet_sha256": sha(packed),
                        "decisions_parquet_sha256": sha(issued),
                        "market_sha256": tape_sha,
                        "profile_sha256": profile_sha,
                        **timing,
                        **summary,
                    }
                )
        for artifact in artifacts:
            artifact.replace(directory / artifact.name)
    return rows


def aggregate(records):
    """Link disjoint evaluation days. Gaps contribute neither a return nor a sample."""
    groups = defaultdict(list)
    for r in records:
        groups[(r["name"], r["latency_ms"])].append(r)
    output = []
    common = None
    for (name, latency), rows in groups.items():
        rows.sort(key=lambda r: r["start_ms"])
        windows = [(r["start_ms"], r["end_ms"]) for r in rows]
        require(all(a[1] <= b[0] for a, b in zip(windows, windows[1:])), "Overlapping fold records")
        if common is not None:
            require(windows == common, "Every method and latency requires the same folds")
        common = windows
        daily = []
        growth = peak = 1.0
        turnover = drawdown = 0.0
        for r in rows:
            require(
                [d["date"] for d in r["daily"]]
                == [utc_date(t) for t in range(r["start_ms"], r["end_ms"], DAY)],
                "Missing or duplicate active UTC day",
            )
            for d in r["daily"]:
                daily.append(
                    {
                        "date": d["date"],
                        "return": d["return"],
                        "start_equity": growth * d["start_equity"] / r["initial_equity"],
                        "end_equity": growth * d["end_equity"] / r["initial_equity"],
                    }
                )
            turnover += growth * r["turnover"]
            drawdown = max(
                drawdown, r["max_drawdown"], 1 - growth * r["hourly_trough_ratio"] / peak
            )
            peak = max(peak, growth * r["hourly_peak_ratio"])
            growth *= 1 + r["net_return"]
        totals = {k: sum(row[k] for row in rows) for k in TOTAL_FIELDS}
        by = {
            s: {k: sum(row["by_side"][s][k] for row in rows) for k in rows[0]["by_side"][s]}
            for s in ("long", "short", "flat")
        }
        metrics = daily_metrics(daily)
        close(growth - 1, metrics["net_return"], "Linked fold vs daily compounding")
        close(
            totals["final_equity"] - totals["initial_equity"],
            totals["net_pnl"],
            "Independent fold dollars",
        )
        close(
            totals["long_net_pnl"] + totals["short_net_pnl"],
            totals["net_pnl"],
            "Aggregate side attribution",
        )
        output.append(
            {
                "name": name,
                "latency_ms": latency,
                "folds": len(rows),
                **totals,
                **metrics,
                "daily": daily,
                "by_side": by,
                "max_drawdown": drawdown,
                "turnover": turnover,
                "gross_notional_per_contributed_capital": totals["fill_notional"]
                / totals["initial_equity"],
                "long_exposure": totals["long_bars"] / totals["bars"],
                "short_exposure": totals["short_bars"] / totals["bars"],
                "peak_rss_bytes": max(r["peak_rss_bytes"] for r in rows),
            }
        )
    return output
