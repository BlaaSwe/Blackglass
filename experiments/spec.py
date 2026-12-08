"""Version 1 local experiment specification and deterministic expansion."""

from datetime import date
import hashlib
import itertools
import json
import math
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = ("forward_log", "first_hit", "lowpass_change")
INPUTS = ("market", "source_manifest", "graph", "study", "period_roles", "profile")
AXES = ("targets", "horizons", "leverage", "costs", "latency_ms")
MAX_PROPOSALS = 256
FILES = {
    "market": "market.json",
    "source_manifest": "source-manifest.json",
    "graph": "graph.json",
    "study": "study.json",
    "period_roles": "period-roles.json",
    "profile": "profile.json",
    "engine": "quant-replay.exe" if os.name == "nt" else "quant-replay",
}


def fail(message):
    raise ValueError(message)


def require(condition, message):
    if not condition:
        fail(message)


def canonical(obj):
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def file_hash(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def object_pairs(pairs):
    obj = {}
    for k, v in pairs:
        require(k not in obj, f"Duplicate JSON key: {k}")
        obj[k] = v
    return obj


def decode(data):
    return json.loads(
        data,
        object_pairs_hook=object_pairs,
        parse_constant=lambda x: fail(f"Nonfinite JSON number: {x}"),
    )


def read(path):
    return decode(Path(path).read_bytes())


def keys(obj, fields, label):
    require(
        isinstance(obj, dict) and set(obj) == set(fields),
        f"{label} requires exactly {', '.join(fields)}",
    )


def numeric(x):
    return type(x) in (float, int) and math.isfinite(x)


def validate_axis(raw):
    target, horizon, lev, costs, delay = raw
    require(target in TARGETS, f"Unknown target {target!r}")
    require(
        type(horizon) is int and 1 <= horizon <= 720,
        "horizon must be a whole number from 1 to 720 hours",
    )
    require(
        numeric(lev) and 0 < lev <= 125,
        "research leverage must be positive and at most 125",
    )
    keys(costs, ("fee_bps", "slippage_bps"), "costs entry")
    require(
        all(numeric(v) and 0 <= v < 10000 for v in costs.values()),
        "fees and slippage must be in [0, 10000) basis points",
    )
    require(
        type(delay) is int and 0 <= delay <= 7 * 86400000,
        "latency_ms must be an integer from zero through seven days",
    )
    return {
        "target": target,
        "horizon_bars": horizon,
        "leverage": float(lev),
        "fee_bps": float(costs["fee_bps"]),
        "slippage_bps": float(costs["slippage_bps"]),
        "latency_ms": delay,
    }


def validate(spec):
    keys(spec, ("schema_version", "name", "inputs", "grid"), "experiment")
    require(
        type(spec["schema_version"]) is int and spec["schema_version"] == 1,
        "Unsupported experiment schema_version",
    )
    require(
        isinstance(spec["name"], str) and 0 < len(spec["name"].strip()) <= 120,
        "name must be 1–120 characters",
    )
    keys(spec["inputs"], INPUTS, "inputs")
    for k, s in spec["inputs"].items():
        require(
            isinstance(s, str)
            and s.strip()
            and not s.startswith(("\\", "//"))
            and "://" not in s,
            f"{k} must name a local file",
        )
    grid = spec["grid"]
    keys(grid, AXES, "grid")
    require(
        all(isinstance(grid[k], list) and grid[k] for k in AXES),
        "Every grid axis needs a nonempty array",
    )
    size = math.prod(len(grid[k]) for k in AXES)
    require(
        size <= MAX_PROPOSALS, f"Grid has {size} proposals; maximum is {MAX_PROPOSALS}"
    )
    return itertools.product(*(grid[k] for k in AXES))


def validate_study(study, market_hash):
    require(
        study.get("tape_sha256") == market_hash,
        "Study requires a different market revision",
    )
    require(
        study.get("instrument") == "BINANCE:USD-M:BTCUSDT",
        "Study must use the BTCUSDT USD-M perpetual",
    )
    require(
        isinstance(study.get("period_role"), str) and study["period_role"],
        "Study period role is required",
    )
    folds = study.get("folds")
    require(
        isinstance(folds, list) and 0 < len(folds) <= 60,
        "A study needs 1–60 chronological folds",
    )
    prev = date.fromisoformat(study["train_start"])
    for f in folds:
        keys(f, ("fit", "start", "end"), "fold")
        fit, start, end = [date.fromisoformat(f[k]) for k in ("fit", "start", "end")]
        require(
            prev <= fit < start < end and 24 * (start - fit).days == study["gap_hours"],
            "Folds must be chronological with the declared elapsed gap",
        )
        prev = end


def sources():
    files = (
        "experiments/runner.py",
        "experiments/spec.py",
        "experiments/jobs.py",
        "experiments/stages.py",
        "experiments/stage_codec.py",
        "experiments/stage_parquet.py",
        "experiments/tape_table.py",
        "experiments/record_tables.py",
        "experiments/perp_files.py",
        "experiments/storage_compat.py",
        "experiments/native.py",
        "walkforward/study.py",
        "walkforward/targets.py",
        "walkforward/ledger.py",
    )
    return {f: file_hash(ROOT / f) for f in files}
