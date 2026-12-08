"""Verify the starter graphs and companion study on a synthetic demo."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from quant import Client


@contextmanager
def launched_demo(root=ROOT):
    from demo_data import bootstrap

    suffix = ".exe" if os.name == "nt" else ""
    binaries = ROOT / "target/release"
    server, replay = (binaries / (name + suffix) for name in ("btc-quant-lab", "quant-replay"))
    if not server.is_file() or not replay.is_file():
        raise ValueError("Build both release binaries with cargo build --release --locked first.")
    bootstrap(root)
    with tempfile.TemporaryDirectory(prefix="quant-lab-smoke-") as work:
        work = Path(work)
        log = work / "server.log"
        env = {
            **os.environ,
            "QUANT_LAB_RESEARCH_HOME": str(work / "research"),
            "QUANT_LAB_BACKTEST_HOME": str(work / "backtests"),
            "REPLAY_BINARY": str(replay),
        }
        with log.open("wb") as stream:
            proc = subprocess.Popen(
                [str(server), "--root", str(root), "--port", "0", "--python", sys.executable],
                cwd=root, env=env, stdout=stream, stderr=subprocess.STDOUT,
            )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and proc.poll() is None:
                address = re.search(r"http://127\.0\.0\.1:\d+", log.read_text(encoding="utf-8", errors="replace"))
                if address:
                    yield address.group()
                    return
                time.sleep(0.05)
            raise RuntimeError("The smoke-test server did not start. " + log.read_text(encoding="utf-8", errors="replace"))
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def verify(url):
    client = Client(url)
    market = client.call("/api/dataset")
    if not market["source"].startswith("Synthetic"):
        raise ValueError("This smoke run needs a disposable synthetic demo.")
    catalog = client.call("/api/research/catalog")
    if not catalog["provenance"]["source_role"].startswith("Synthetic"):
        raise ValueError("The study fixture must also be synthetic.")
    starters = [t for t in client.call("/templates.json") if "level" in t]
    ids = ["starter-price-average", "starter-ema-crossover", "starter-regime-lab"]
    assert [t["id"] for t in starters] == ids
    for template in starters:
        preview = client.call("/api/preview", {"graph": template["graph"],
            "start": market["end"] - 167 * 3600, "end": market["end"]})
        assert len(preview["rows"]) == 168
        assert all(any(value is not None for value in o["scores"]) for o in preview["outputs"])
    setup = json.loads((ROOT / "examples/regime-target-study.json").read_bytes())
    validated = client.call("/api/research/validate", setup)
    assert validated["state"] == "valid", validated
    trials = validated["counts"]["pending"]
    job = client.call("/api/research/jobs", setup)
    path = "/api/research/jobs/" + job["job_id"]
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        state = client.call(path)
        if state["state"] not in ("queued", "running"):
            break
        time.sleep(0.15)
    assert state["state"] == "completed" and state["counts"]["completed"] == trials, state
    index, digest = client.verified(path + "/results")
    assert digest == state["results_sha256"] and len(index["runs"]) == trials
    return {"graph_ids": ids, "rows_per_preview": 168, "source": market["source"],
            "job_id": job["job_id"], "trials": trials, "results_sha256": digest}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--url", default="http://127.0.0.1:8765")
    source.add_argument("--launch", action="store_true", help="generate the demo and use an ephemeral loopback server")
    args = parser.parse_args()
    if args.launch:
        from check_mcp import diagnose

        with launched_demo() as url:
            result = verify(url)
            client = Client(url)
            strategy = next(t["graph"] for t in client.call("/templates.json") if t["id"] == "starter-ema-crossover")
            backtest = client.call("/api/backtests", {"graph": strategy, "settings": {
                "signal": "side", "start": "2024-04-02", "end": "2024-05-01",
            }})
            saved = client.call("/api/backtests/" + backtest["id"])
            assert backtest["trades"] and saved["native_ledger_sha256"] == backtest["native_ledger_sha256"]
            result["spot_trades"] = len(backtest["trades"])
            result["spot_ledger_sha256"] = backtest["native_ledger_sha256"]
            result["mcp"] = diagnose(url)
    else:
        result = verify(args.url)
    print(json.dumps(result, indent=2))
