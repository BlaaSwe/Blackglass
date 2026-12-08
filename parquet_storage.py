"""Verify and convert local Blackglass history. Safely repeat after interruption."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "experiments"))
from jobs import Busy, writer
from migrate_stages import migrate as migrate_stages
from perp_files import read_tape, write_tape
from record_tables import published_index, write_document
from runner import job_plan
from spec import file_hash, read


def tape(source, expected, apply):
    dest = source.with_suffix(".parquet")
    if source.is_file() and file_hash(source) != expected:
        raise ValueError(f"{source}: source revision differs from its manifest")
    if not dest.is_file() and apply:
        write_tape(dest, source.read_bytes())
    if dest.is_file():
        raw, value = read_tape(dest)
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(f"{dest}: Parquet revision differs from its manifest")
        return {"source_bytes": len(raw), "parquet_bytes": dest.stat().st_size,
                "bars": len(value["bars"]), "settlements": len(value["funding"])}
    if not source.exists():
        raise FileNotFoundError(source)
    return {"pending": True, "source_bytes": source.stat().st_size}


def convert(root, home, apply):
    import market_archive
    from migrate_offline import migrate as migrate_offline
    data = root / "data"
    report = {"applied": apply, "perpetual_tapes": {}, "studies": {}}
    if apply:
        report["spot"] = market_archive.migrate(data)
        executable = ROOT / "target/release" / ("btc-quant-lab.exe" if os.name == "nt" else "btc-quant-lab")
        out = subprocess.run([executable, "--root", root, "--migrate-recordings"], capture_output=True, check=True)
        report["recordings"] = json.loads(out.stdout)
    else:
        spot, rev = market_archive.read(market_archive.active_path(data))
        report["spot"] = {"revision": rev, "rows": len(spot["columns"]["close"])}
        report["recordings"] = {"count": sum(1 for _ in (data / "runs").glob("r-*/metadata.json"))}
    sources = root / "replay/data"
    for name, info in read(sources / "manifest.json")["fixtures"].items():
        if name not in ("jan.json", "q1.json"):
            raise ValueError("Unexpected replay fixture")
        report["perpetual_tapes"][name] = tape(sources / name, info["sha256"], apply)
    h1 = root / "walkforward/data"
    report["perpetual_tapes"]["h1"] = tape(h1 / "h1.json", read(h1 / "manifest.json")["fixture"]["sha256"], apply)
    for receipt in (root / "experiments/presets").glob("*/preset.json"):
        expected = read(receipt)["pins"]["market"]
        report["perpetual_tapes"][receipt.parent.name] = tape(receipt.parent / "market.json", expected, apply)
    if (home / "cache").is_dir():
        report["study_stages"] = migrate_stages(home, apply)
    for job in sorted((home / "jobs").glob("*")):
        if not (job / "plan.json").is_file():
            continue
        try:
            with writer(job):
                state = read(job / "job.json")
                if state["state"] in ("running", "queued"):
                    report["studies"][job.name] = {"skipped": state["state"]}
                    continue
                plan = job_plan(job)
                item = {"market": tape(job / "inputs/market.json", plan["pins"]["market"], apply)}
                if state.get("results_sha256"):
                    index = published_index(job, state)
                    dest = job / "results.parquet"
                    if apply and not dest.exists():
                        write_document(dest, index, ["runs"])
                        published_index(job, state)
                    item.update(trials=len(index["runs"]), results_sha256=state["results_sha256"],
                                result_parquet_bytes=dest.stat().st_size if dest.exists() else None)
                report["studies"][job.name] = item
        except Busy:
            report["studies"][job.name] = {"skipped": "active writer"}
    report["historical_exports"] = migrate_offline(root, apply)
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, default=ROOT)
    cli.add_argument("--home", type=Path, help="Override the local study job store")
    cli.add_argument("--apply", action="store_true", help="Publish verified Parquet files alongside the originals")
    args = cli.parse_args()
    root = args.root.resolve()
    print(json.dumps(convert(root, args.home or root / "data/research-jobs", args.apply), indent=2))
