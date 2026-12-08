"""Parquet storage for verified USD-M bars and funding, preserving source-byte identities."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

from spec import canonical, decode, file_hash

TAG = b"quant.perpetual.source.v1"
MAX_TAPE = 256 * 1024 * 1024


def _wire(tape, layout):
    def ordered(row, keys):
        return {key: row[key] for key in keys if key in row} | {k: v for k, v in row.items() if k not in keys}
    doc = ordered(tape, layout["keys"])
    for kind in ("bars", "funding"):
        doc[kind] = [ordered(r, layout[kind]) for r in doc[kind]]
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode() + layout["newline"].encode()


def read_tape(path, limit=MAX_TAPE):
    """Return original market bytes and decoded values. Every returned byte revision is verified."""
    path = Path(path)
    if path.stat().st_size > limit:
        raise ValueError("Market tape exceeds the size limit")
    if path.suffix != ".parquet":
        raw = path.read_bytes()
        return raw, decode(raw)
    import pyarrow.parquet as pq
    from tape_table import decode_tape

    with path.open("rb") as stream:
        file = pq.ParquetFile(stream, page_checksum_verification=True)
        info = file.metadata
        if sum(info.row_group(i).total_byte_size for i in range(info.num_row_groups)) > limit or info.num_rows > 2_000_000:
            raise ValueError("Decoded market tape exceeds the size limit")
        meta = json.loads(file.schema_arrow.metadata[TAG])
        if not 0 <= meta["bytes"] <= limit:
            raise ValueError("Original market tape exceeds the size limit")
        tape = decode_tape(file.read())
    if meta["layout"] is None:
        source = path.with_suffix(".source.json")
        if source.stat().st_size != meta["bytes"]:
            raise ValueError("Missing or damaged original market source")
        raw = source.read_bytes()
        if canonical(decode(raw)) != canonical(tape):
            raise ValueError("Original market source differs from its Parquet rows")
    else:
        raw = _wire(tape, meta["layout"])
    if len(raw) != meta["bytes"] or hashlib.sha256(raw).hexdigest() != meta["sha256"]:
        raise ValueError("Market Parquet differs from its pinned source bytes")
    # Legacy fold receipts reserialize clipped rows in input key order.
    return raw, decode(raw)


def write_tape(path, raw):
    from tape_table import tape_table, write_table

    path = Path(path)
    tape = decode(raw)
    layout = {"keys": list(tape), "newline": "\n" if raw.endswith(b"\n") else "",
              **{kind: list(tape[kind][0]) if tape[kind] else [] for kind in ("bars", "funding")}}
    if _wire(tape, layout) != raw:
        layout = None
    meta = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw), "layout": layout}
    table = tape_table(tape)
    table = table.replace_schema_metadata({**(table.schema.metadata or {}), TAG: canonical(meta)})
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".tape-") as work:
        tmp = Path(work) / path.name
        if layout is None:
            tmp.with_suffix(".source.json").write_bytes(raw)
        write_table(tmp, table)
        if read_tape(tmp)[0] != raw:
            raise ValueError("Parquet market round trip changed its source revision")
        if layout is None:
            source = path.with_suffix(".source.json")
            if source.exists() and source.read_bytes() != raw:
                raise ValueError("A different immutable source receipt already exists at this path")
            if not source.exists():
                os.replace(tmp.with_suffix(".source.json"), source)
        os.replace(tmp, path)
    return meta["sha256"]


def freeze_market(source, destination):
    source = Path(source)
    parquet = source.with_suffix(".parquet")
    if not parquet.is_file():
        return write_tape(destination, source.read_bytes())
    # Copy first, then verify the exact bytes that the job will retain.
    shutil.copyfile(parquet, destination)
    receipt = parquet.with_suffix(".source.json")
    if receipt.is_file():
        shutil.copyfile(receipt, destination.with_suffix(".source.json"))
    raw, _ = read_tape(destination)
    digest = hashlib.sha256(raw).hexdigest()
    if source != parquet and source.is_file() and file_hash(source) != digest:
        raise ValueError("Market source changed. Rebuild its Parquet file before freezing the job.")
    return digest


def market_hash(path):
    path = Path(path)
    if path.suffix == ".json" and not path.exists():
        path = path.with_suffix(".parquet")
    return hashlib.sha256(read_tape(path)[0]).hexdigest() if path.suffix == ".parquet" else file_hash(path)
