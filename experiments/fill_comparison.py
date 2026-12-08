"""Reprice the decision-driven legs of a verified trial against local BTC quotes."""

import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

from record_tables import published_index
from runner import ledger
from spec import ROOT, FILES, canonical, decode, file_hash, read, require


def quote_input(market_sha, instrument, begin, end, eligible_us):
    folder = ROOT / "replay/quotes"
    if not (folder / "manifest.json").exists() and not (folder / "btc-usdm-book-ticker.parquet").exists():
        return {"label": "No local quote sample", "status": "not_installed", "revision": None, "intervals": []}, []
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from replay.quotes import quote_manifest, quote_windows
    manifest = quote_manifest()
    compatible = instrument == manifest["instrument"] and market_sha in manifest["compatible_market_sha256"]
    intervals = [{"start_us": max(w["start_us"], begin), "end_us": min(w["end_us"], end)}
                 for w in manifest["windows"] if compatible and w["start_us"] < end and w["end_us"] > begin]
    windows = []
    if intervals:
        verified, windows = quote_windows(start_us=begin, end_us=end, eligible_us=eligible_us)
        require(verified["revision"] == manifest["revision"], "Quote revision changed. Reopen this trial.")
    return {
        "label": manifest["label"],
        "revision": manifest["revision"],
        "status": ("available" if intervals else "no_overlap") if compatible else "incompatible_market",
        "intervals": intervals,
    }, windows


def compare_fills(home, job, rid, expected_index):
    state = read(job / "job.json")
    require(state.get("results_sha256") == expected_index, "Published result changed. Reopen this trial.")
    index = published_index(job, state)
    row = next((r for r in index["runs"] if r.get("replay_id") == rid and r["state"] == "completed"), None)
    if row is None:
        raise FileNotFoundError("This study has no completed trial with that replay ID.")
    receipt = ledger(home, job, rid)
    require(receipt["ledger_sha256"] == row["ledger_sha256"], "Baseline ledger commitment changed.")
    native = receipt["ledger"]
    # The fold tape contains a warmup candle. Show prices on the evaluation clock only.
    epoch = date(1970, 1, 1)
    start, stop = ((date.fromisoformat(row["dates"][name]) - epoch).days * 86_400_000 for name in ("start", "end"))
    bars = [[b["close_ms"], b["mark_close"]] for b in native["equity_curve"] if start <= b["close_ms"] <= stop]
    pins = index["input_revisions"]
    decisions = {f.get("order_decision_ms") for f in native["fills"]}
    eligible = [r["eligible_from_ms"] * 1000 for r in native["order_clock"] if r["decision_ms"] in decisions]
    quote_source, windows = quote_input(pins["market"], index["instrument"], start * 1000, stop * 1000, eligible)
    options = index["proposals"][row["proposal_index"]]["options"]
    request = {"instrument": index["instrument"], "fee_bps": options["fee_bps"],
               "order_clock": native["order_clock"], "fills": native["fills"], "quote_windows": windows}
    # Old jobs still regenerate their baseline with their own frozen executable.
    # The optional diagnostic uses this installation's versioned comparator.
    engine = ROOT / "target/release" / FILES["engine"]
    engine_digest = file_hash(engine)
    with tempfile.TemporaryDirectory(prefix="quant-fill-model-") as work:
        path = Path(work) / "comparison.json"
        path.write_bytes(canonical(request))
        proc = subprocess.run([str(engine), "--strategy", "compare-fills", "--cases", str(path)],
                              capture_output=True, timeout=30)
    if proc.returncode:
        raise ValueError("Rust fill comparison failed: " + proc.stderr.decode(errors="replace").strip()[:400])
    comparison = decode(proc.stdout)
    require(comparison["schema_version"] == 1 and isinstance(comparison["rows"], list),
            "Unexpected Rust fill comparison format.")
    return {**comparison, "job_id": job.name, "trial_id": row["trial_id"], "replay_id": rid,
            "results_sha256": expected_index, "ledger_sha256": row["ledger_sha256"], "instrument": index["instrument"],
            "market_sha256": pins["market"], "replay_engine_sha256": pins["engine"],
            "comparison_engine_sha256": engine_digest, "quote_source": quote_source, "bars": bars,
            **{k: options[k] for k in ("fee_bps", "slippage_bps", "latency_ms")}}
