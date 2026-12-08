"""Verify and convert published standalone replay and walk-forward tables, keeping their original receipts."""
import argparse
from dataclasses import dataclass
import gzip
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from perp_files import read_tape, write_tape
from record_tables import read_document, write_document
from replay.compare import read_trace, save_trace
from spec import canonical

INDEX = "parquet-migration.json"
LIMIT = 256 * 1024**2


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def check(ok, message):
    if not ok:
        raise ValueError(message)


def within(base, name):
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts or relative.drive:
        raise ValueError(f"Invalid offline artifact reference {name}")
    path = (base / relative).resolve()
    check(path.is_relative_to(base.resolve()), f"Offline artifact escapes its results folder: {name}")
    return path


def committed(path, expected=None):
    check(path.stat().st_size <= LIMIT, f"Oversized offline artifact {path.name}")
    raw = path.read_bytes()
    check(not expected or sha(raw) == expected, f"Source file checksum mismatch for {path.name}")
    return raw


@dataclass(frozen=True)
class Entry:
    source: Path
    target: Path
    kind: str
    file_sha: str | None = None
    raw_sha: str | None = None


def entries(base, manifest):
    if manifest.name == "comparison.json":
        for case in json.loads(committed(manifest))["cases"]:
            file = within(base, case["trace"])
            if file.suffix == ".gz":
                target = file.with_name(file.name.removesuffix(".json.gz") + ".trace.parquet")
                yield Entry(file, target, "trace", case["gzip_sha256"], case["trace_sha256"])
        return
    audit = base / "receipt-audit.json"
    expected = json.loads(committed(audit))["summary_sha256"] if audit.exists() else None
    summary = json.loads(committed(manifest, expected))
    if "fold_ledgers" in summary:  # A study written directly in Parquet.
        return
    file = base / "fold-ledgers.json"
    yield Entry(file, file.with_suffix(".parquet"), "records", summary["fold_ledgers_sha256"])
    ledgers = json.loads(committed(file, summary["fold_ledgers_sha256"]))
    for fold in summary["folds"]:
        file = within(base, fold["path"])
        meta = json.loads(committed(file, fold["sha256"]))
        for name, key in [("forecasts", "forecasts_sha256"), ("fit-labels", "fit_labels_sha256")]:
            yield Entry(file.parent / (name+".jsonl.gz"), file.parent / (name+".parquet"), "jsonl", meta[key])
    tapes = {}
    for row in ledgers:
        for key in ("receipt","decisions"):
            file = within(base / "replays", row[key])
            target = file.with_name(file.name.removesuffix(".json.gz") + ".parquet")
            yield Entry(file, target, "trace", raw_sha=row[key+"_sha256"])
        tape = file.parent / "tape.json.gz"
        check(tapes.setdefault(tape, row["market_sha256"]) == row["market_sha256"], "Conflicting fold market revisions")
        committed(file.parent / "profile.json", row["profile_sha256"])
    for file, pin in tapes.items():
        yield Entry(file, file.with_name("tape.parquet"), "tape", raw_sha=pin)


def publish(private, target):
    # A concurrent local migration may have published the same immutable output.
    try:
        os.link(private, target)
    except FileExistsError:
        pass


def convert(entry, apply):
    source = committed(entry.source, entry.file_sha)
    if entry.source.suffix == ".gz":
        from io import BytesIO
        with gzip.GzipFile(fileobj=BytesIO(source)) as stream:
            raw = stream.read(LIMIT+1)
        check(len(raw) <= LIMIT, f"Oversized decoded artifact {entry.source.name}")
    else:
        raw = source
    raw_sha = sha(raw)
    check(not entry.raw_sha or raw_sha == entry.raw_sha, f"Native receipt checksum mismatch for {entry.source.name}")
    target = entry.target
    exists = target.is_file()
    if not apply and not exists:
        return "pending", len(source), None
    doc = [json.loads(line) for line in raw.splitlines()] if entry.kind == "jsonl" else json.loads(raw)

    def verify(path):
        if entry.kind == "trace":
            restored = read_trace(path, raw_sha)
        elif entry.kind == "tape":
            exact, restored = read_tape(path)
            check(exact == raw, f"Historical tape byte mismatch for {target.name}")
        else:
            restored = read_document(path)["rows"]
        check(canonical(restored) == canonical(doc), f"Historical Parquet values differ for {target.name}")

    if not exists:
        with tempfile.TemporaryDirectory(prefix=".parquet-", dir=target.parent) as tmp:
            private = Path(tmp) / target.name
            if entry.kind == "trace":
                plain = Path(tmp) / "raw.json"
                plain.write_bytes(raw)
                save_trace(plain, private)
            elif entry.kind == "tape":
                write_tape(private, raw)
            else:
                write_document(private, {"rows":doc}, ["rows"])
            verify(private)
            lexical = private.with_suffix(".source.json")
            if lexical.exists():
                publish(lexical, target.with_suffix(".source.json"))
            publish(private, target)
    verify(target)
    return ("verified" if exists else "converted"), len(source), {
        "source_sha256":sha(source), "native_sha256":raw_sha, "parquet_sha256":sha(committed(target))}


def load_index(base, manifest_sha):
    file = base / INDEX
    if not file.exists():
        return {}
    sealed = json.loads(committed(file))
    data = sealed["data"]
    check(sealed["sha256"] == sha(canonical(data)) and data["schema"] == 1 and
          data["manifest_sha256"] == manifest_sha, f"Offline Parquet index does not match {base.name}")
    return data["files"]


def preferred(base, source, index, source_sha=None):
    if not index or source.suffix == ".parquet":
        if source_sha:
            committed(source, source_sha)
        return source
    key = source.resolve().relative_to(base.resolve()).as_posix()
    entry = index[key]
    check(not source_sha or source_sha == entry["source_sha256"], f"Published file commitment changed for {key}")
    target = within(base, entry["target"])
    committed(target, entry["parquet_sha256"])
    return target


def migrate(root, apply=False):
    root = Path(root).resolve()
    totals = {"pending":0, "converted":0, "verified":0, "legacy_bytes_retained":0, "parquet_bytes":0}
    for project, name in (("replay","comparison.json"), ("walkforward","summary.json")):
        base = root / project / "results"
        manifest = base / name
        if not manifest.exists():
            continue
        pin = sha(committed(manifest))
        existing = load_index(base, pin)
        files = {}
        for item in entries(base, manifest):
            key = item.source.relative_to(base).as_posix()
            if existing:
                preferred(base, item.source, existing, item.file_sha)
            status, source_size, receipt = convert(item, apply)
            totals[status] += 1
            totals["legacy_bytes_retained"] += source_size
            check(key not in files, f"Duplicate offline artifact {key}")
            if receipt is not None:
                files[key] = {**receipt, "target":item.target.relative_to(base).as_posix()}
                totals["parquet_bytes"] += item.target.stat().st_size
        if existing:
            check(files == existing, f"Offline Parquet artifacts differ from the committed index in {project}")
        elif apply and files:
            data = {"schema":1,"manifest_sha256":pin,"files":files}
            sealed = canonical({"data":data,"sha256":sha(canonical(data))})
            with tempfile.TemporaryDirectory(prefix=".parquet-",dir=base) as tmp:
                private = Path(tmp) / INDEX
                private.write_bytes(sealed)
                publish(private, base / INDEX)
            check(load_index(base,pin) == files, "Concurrent migration produced a different commitment")
    return {"schema":1, "apply":apply, **totals}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=HERE.parent)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(migrate(args.root, args.apply)))
