"""Register a pinned local hourly BTC perpetual study preset (no network or code loading)."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile

from jobs import write
from perp_files import freeze_market, market_hash, read_tape
from spec import INPUTS, ROOT, canonical, file_hash, numeric, read, require, validate, validate_study

HOUR = 3_600_000
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,39}\Z")
TARGET_FIELDS = {"horizon_bars", "vol_window", "barrier_multiplier", "gaussian_radius", "gaussian_sigma"}


def valid_ohlc(row):
    return (isinstance(row, list) and len(row) == 4 and
            all(numeric(v) and v > 0 for v in row) and
            row[2] <= min(row[0], row[3]) <= max(row[0], row[3]) <= row[1])


def audit(files):
    pins = {k: market_hash(v) if k == "market" else file_hash(v) for k, v in files.items()}
    tape, study = read_tape(files["market"])[1], read(files["study"])
    validate_study(study, pins["market"])
    roles, manifest = read(files["period_roles"]), read(files["source_manifest"])
    require("development" in study["period_role"].lower() and
            isinstance(roles.get("role"), str) and "development" in roles["role"].lower(),
            "Registered presets are development-only; no holdout may be inferred")
    require(tape["instrument"] == study["instrument"] and tape["step_ms"] == HOUR,
            "Expected hourly BTCUSDT USD-M perpetual data")
    start, end = tape["start_ms"], tape["end_ms"]
    require(type(start) == type(end) == int and start % HOUR == end % HOUR == 0 and end > start,
            "Invalid hourly UTC tape bounds")
    bars = tape["bars"]
    require(len(bars) == (end - start) // HOUR and all(
        b["open_ms"] == start + i * HOUR and valid_ohlc(b["mark"]) and valid_ohlc(b["trade"]) and
        numeric(b["volume"]) and b["volume"] >= 0 for i, b in enumerate(bars)),
        "Incomplete or invalid hourly trade/mark grid")
    funding = tape["funding"]
    expected = range(start, end, 8 * HOUR)
    require(start % (8 * HOUR) == 0 and len(funding) == len(expected) and all(
        type(row["time_ms"]) is int and 0 <= row["time_ms"] - t <= 60_000 and
        row["interval_hours"] == 8 and numeric(row["rate"]) and
        numeric(row["settlement_mark"]) and row["settlement_mark"] > 0
        for row, t in zip(funding, expected)), "Incomplete exact eight-hour funding records")
    f = manifest["fixture"]
    require(f["sha256"] == pins["market"] and f["start_ms"] == start and
            f["end_ms_exclusive"] == end and f["hourly_bars"] == len(bars) and
            f["exact_settlement_marks"] == len(funding), "Manifest does not match the selected tape")
    from datetime import date
    day = lambda s: (date.fromisoformat(s) - date(1970, 1, 1)).days * 24 * HOUR
    require(day(study["train_start"]) == start, "Training must start at the tape's UTC start date")
    require(start < day(study["folds"][0]["fit"]) and day(study["folds"][-1]["end"]) <= end,
            "Training and evaluation must be covered by the tape")
    t = study["targets"]
    require(set(t) == TARGET_FIELDS and all(type(t[k]) is int and 1 <= t[k] <= 720
            for k in ("horizon_bars", "vol_window")) and type(t["gaussian_radius"]) is int and
            0 <= t["gaussian_radius"] <= 48 and all(numeric(t[k]) and 0 < t[k] <= 100
            for k in ("barrier_multiplier", "gaussian_sigma")), "Invalid bounded target parameters")
    profile = read(files["profile"])
    require(profile["funding_mark_policy"] == "exact" and profile["end_policy"] == "close_at_end",
            "Registered presets require exact funding and terminal flattening")
    return pins


def revision_of(slug, spec, pins):
    return hashlib.sha256(canonical({
        "id": slug, "spec": spec["grid"], "name": spec["name"], "pins": pins
    })).hexdigest()


def register(slug, path, output=None):
    require(bool(SLUG.fullmatch(slug)) and slug != "default", "Use a non-reserved preset ID: lowercase letters, digits, hyphens")
    path = path.resolve(strict=True)
    spec = read(path)
    axes = list(validate(spec))
    from spec import validate_axis
    for axis in axes:
        validate_axis(axis)
    files = {k: (path.parent / spec["inputs"][k]).resolve(strict=True) for k in INPUTS}
    pins = audit(files)
    output = output or ROOT / "experiments" / "presets"
    output.mkdir(parents=True, exist_ok=True)
    folder = output / slug
    require(not folder.exists(), "Preset ID already exists. Register a new ID for a new revision.")
    with tempfile.TemporaryDirectory(dir=output, prefix=".register-") as work:
        stage = Path(work) / slug
        stage.mkdir()
        sources = {}
        for key, file in files.items():
            if key == "market":
                dest = stage / "market.parquet"
                require(freeze_market(file, dest) == pins[key], "Market changed during registration")
                sources[key] = str(folder / dest.name)
                continue
            dest = stage / f"{key}.json"
            shutil.copyfile(file, dest)
            require(file_hash(dest) == pins[key], f"{key} changed during registration")
            sources[key] = str(folder / dest.name)
        request = {**spec, "inputs": sources}
        revision = revision_of(slug, spec, pins)
        write(stage / "experiment.json", request)
        write(stage / "preset.json", {"id": slug, "revision": revision, "pins": pins,
                                       "name": spec["name"], "schema_version": 1})
        stage.rename(folder)
    return {"id": slug, "revision": revision, "path": str(folder / "experiment.json"), "pins": pins}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("id")
    parser.add_argument("spec", type=Path, help="Local CLI experiment JSON, with inputs relative to this file (or absolute)")
    args = parser.parse_args()
    try:
        print(json.dumps(register(args.id, args.spec), indent=2))
    except (ValueError, KeyError, TypeError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
