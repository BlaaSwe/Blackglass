"""Write and inspect local spot archives with candle closes in UTC seconds."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import struct
import tempfile

FIELDS = ("open", "high", "low", "close", "volume")
DATA = Path(__file__).resolve().parent / "data"


def active_path(directory, stem="market"):
    parquet = directory / f"{stem}.parquet"
    return parquet if parquet.exists() else directory / f"{stem}.json"


def json_bytes(market):
    return json.dumps(market, separators=(",", ":"), allow_nan=False).encode()


def _arrow():
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise RuntimeError(
            "The spot archive writer/reader needs PyArrow in the lab Python environment."
        ) from exc
    return pa, pq


def _check(market):
    start = market["start"]
    step = market["step"]
    cols = market["columns"]
    rows = len(cols["close"])
    if (
        type(start) is not int
        or type(step) is not int
        or step not in (300, 3600)
        or start % step
        or not 1 <= rows <= 1_000_000
    ):
        raise ValueError("Invalid spot candle grid")
    if not -(2**63) <= start <= start + (rows - 1) * step < 2**63:
        raise ValueError("Invalid spot time range")
    for k in FIELDS:
        if len(cols[k]) != rows or any(
            v is not None
            and (
                type(v) not in (int, float)
                or not math.isfinite(v)
                or (v < 0 if k == "volume" else v <= 0)
            )
            for v in cols[k]
        ):
            raise ValueError(f"Invalid spot column {k}")
    return rows


def _checksum(market, revision, source_json):
    step = market["step"]
    # Keep the original hour seal so legacy revisions remain readable byte for byte.
    clock = b"quant-lab-spot-v1\0" if step == 3600 else b"quant-lab-spot-v2\0" + struct.pack("<q", step)
    h = hashlib.sha256(
        clock
        + revision.encode("ascii")
        + struct.pack("<q", market["start"])
        + source_json
        + b"\0"
    )
    value = struct.Struct("<Bd").pack
    for k in FIELDS:
        h.update(b"".join(b"\0" if v is None else value(1, v) for v in market["columns"][k]))
    return h.hexdigest()


def _read_parquet(path):
    pa, pq = _arrow()
    with pq.ParquetFile(path, page_checksum_verification=True) as f:
        schema = f.schema_arrow
        order = ["time", *FIELDS]
        if (
            schema.names != order
            or f.metadata.num_rows < 1
            or f.metadata.num_rows > 1_000_000
            or schema.field("time").type != pa.int64()
            or schema.field("time").nullable
            or any(
                schema.field(k).type != pa.float64() or not schema.field(k).nullable for k in FIELDS
            )
        ):
            raise ValueError("Invalid spot Parquet schema")
        # Native Rust files have no embedded Arrow schema; the Parquet footer carries these keys.
        meta = f.metadata.metadata or {}
        revision = meta[b"quant_lab.revision"].decode("ascii")
        if not re.fullmatch("[a-f0-9]{64}", revision):
            raise ValueError("Invalid spot dataset revision")
        source = meta[b"quant_lab.source"]
        start = int(meta[b"quant_lab.start"])
        step = int(meta.get(b"quant_lab.step", b"3600"))
        table = f.read()
        if any(t != start + i * step for i, t in enumerate(table["time"].to_pylist())):
            raise ValueError("Discontinuous spot Parquet clock")
        market = {
            "source": json.loads(source),
            "start": start,
            "step": step,
            "columns": {k: table[k].to_pylist() for k in FIELDS},
        }
        _check(market)
        if _checksum(market, revision, source) != meta[b"quant_lab.sha256"].decode("ascii"):
            raise ValueError("Spot Parquet payload checksum mismatch")
        return market, revision


def read(path):
    if path.suffix == ".parquet":
        return _read_parquet(path)
    raw = path.read_bytes()
    market = json.loads(raw)
    _check(market)
    return market, hashlib.sha256(raw).hexdigest()


def _write(path, market, revision):
    pa, pq = _arrow()
    from experiments.tape_table import column

    rows = _check(market)
    source = json.dumps(market.get("source"), separators=(",", ":"), ensure_ascii=False).encode()
    step = market["step"]
    metadata = {
        b"quant_lab.start": str(market["start"]).encode(),
        b"quant_lab.revision": revision.encode(),
        b"quant_lab.source": source,
        b"quant_lab.sha256": _checksum(market, revision, source).encode(),
    }
    if step != 3600:
        metadata[b"quant_lab.step"] = str(step).encode()
    schema = pa.schema(
        [
            pa.field("time", pa.int64(), nullable=False),
            *[pa.field(k, pa.float64()) for k in FIELDS],
        ],
        metadata=metadata,
    )
    # Construct Arrow arrays from typed buffers. Pandas and its optional extensions are unnecessary here.
    start = market["start"]
    arrays = [column(range(start, start + rows * step, step), "q")]
    arrays.extend(column(market["columns"][k], "d") for k in FIELDS)
    pq.write_table(
        pa.Table.from_arrays(arrays, schema=schema),
        path,
        row_group_size=4096,
        compression="zstd",
        compression_level=1,
        use_dictionary=False,
        column_encoding={
            "time": "DELTA_BINARY_PACKED",
            **dict.fromkeys(FIELDS, "BYTE_STREAM_SPLIT"),
        },
        write_page_checksum=True,
    )


@contextmanager
def _writer(directory):
    with (directory / ".market-write.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def publish(directory, market, revision, previous, stem="market"):
    """Recheck the original revision under the writer lock and publish only after exact readback."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{stem}.parquet"
    with _writer(directory):
        current = active_path(directory,stem)
        observed = read(current)[1] if current.exists() else None
        if observed != previous:
            raise ValueError(
                "Archive changed during publication. Retry against the current spot revision."
            )
        if current == target and observed == revision:
            return target
        with tempfile.NamedTemporaryFile(
            dir=directory, prefix=".spot-", suffix=".parquet", delete=False
        ) as f:
            tmp = Path(f.name)
        try:
            _write(tmp, market, revision)
            verified, received = read(tmp)
            if (
                received != revision
                or verified["columns"] != market["columns"]
                or verified["source"] != market.get("source")
                or verified["start"] != market["start"]
                or verified["step"] != market["step"]
            ):
                raise ValueError("Spot archive round trip failed")
            with tmp.open("r+b") as f:
                os.fsync(f.fileno())
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    return target


def migrate(directory):
    path = active_path(directory)
    market, revision = read(path)
    target = publish(directory, market, revision, revision) if path.suffix != ".parquet" else path
    return {
        "dataset_revision": revision,
        "rows": len(market["columns"]["close"]),
        "missing": market["columns"]["close"].count(None),
        "bytes": target.stat().st_size,
        "archive": str(target),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["migrate", "inspect", "export-json"])
    parser.add_argument("--data-dir", type=Path, default=DATA)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.command == "migrate":
        print(json.dumps(migrate(args.data_dir)))
    else:
        path = active_path(args.data_dir)
        market, revision = read(path)
        if args.command == "inspect":
            print(
                json.dumps(
                    {
                        "archive": str(path),
                        "dataset_revision": revision,
                        "rows": len(market["columns"]["close"]),
                    }
                )
            )
        else:
            if not args.out:
                parser.error("export-json requires --out")
            with args.out.open("xb") as out:
                out.write(json_bytes(market))
