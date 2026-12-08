"""Verify existing study tables and publish matching Parquet copies in the local job home."""

import argparse
from collections import Counter
import json
from pathlib import Path

from stages import ROOT, StageStore
from stage_codec import is_table


def migrate(home, apply=False):
    root = Path(home) / "cache"
    if not root.is_dir():
        raise ValueError(f"No study cache at {root}")
    store = StageStore(root)
    stats = Counter()
    for kind in ("features", "fit", "fold"):
        folder = root / kind
        keys = sorted({f.stem for suffix in ("*.obj", "*.parquet") for f in folder.glob("??/" + suffix)})
        for key in keys:
            path = store.path(kind, key)
            source, target = path.with_suffix(".obj"), path.with_suffix(".parquet")
            if source.is_file():
                stats["legacy_bytes_retained"] += source.stat().st_size
                if apply:
                    outcome = store.migrate(kind, key)
                else:
                    old = store._read(source, kind, key)
                    if old is None:
                        raise ValueError(f"Damaged legacy {kind} object {key}")
                    if target.is_file() and store._read(target, kind, key, False) != (old[0], None):
                        raise ValueError(f"Parquet copy differs from original {kind} object {key}")
                    outcome = "verified" if target.is_file() else ("pending" if is_table(kind, old[1]) else "receipt")
            else:
                if store._read(target, kind, key, False) is None:
                    raise ValueError(f"Damaged Parquet {kind} object {key}")
                outcome = "verified"
            stats[outcome] += 1
            if target.is_file():
                stats["parquet_bytes"] += target.stat().st_size
    return {"schema": 1, "apply": apply, **stats}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=ROOT / "data/research-jobs")
    parser.add_argument("--apply", action="store_true", help="Atomically publish verified Parquet files; retain each original.")
    args = parser.parse_args()
    print(json.dumps(migrate(args.home, args.apply)))
