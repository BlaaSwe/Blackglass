"""Reproduce the two-day bounded, exchange-checksummed best-quote sample."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import urllib.request
import zipfile

import numpy as np
import pyarrow as pa
import pyarrow.csv as csv
import pyarrow.parquet as pq

HERE = Path(__file__).resolve().parent
BASE = "https://data.binance.vision/data/futures/um/daily/bookTicker/BTCUSDT/"
PINS = {
    "2024-02-02": (227114832, "eea5e0cf2e135fed9b931dc978850e5bb4d9590626810acaafe8b4805883539e"),
    "2024-03-02": (248070669, "6f86766491460e0b0af4bae98a95e129429f0a4349e75df27bba2457d24bbbbe"),
}
HOUR = 3600000
WINDOW_MS = 10000
COLS = ["update_id", "best_bid_price", "best_bid_qty", "best_ask_price", "best_ask_qty",
        "transaction_time", "event_time"]
PRICES = COLS[1:5]
NAMES = ["update_id", "bid", "bid_size", "ask", "ask_size", "transaction_ms", "event_ms"]
SCHEMA = pa.schema([(name, pa.decimal128(20, 8) if name in NAMES[1:5] else pa.int64()) for name in NAMES])


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def source(day, directory, fetch):
    size, pin = PINS[day]
    name = f"BTCUSDT-bookTicker-{day}.zip"
    archive = directory / name
    url = BASE + name
    if not archive.exists() and fetch:
        with urllib.request.urlopen(url + ".CHECKSUM", timeout=30) as response:
            if response.read(256).decode().split() != [pin, name]:
                raise ValueError(f"{day}: Binance checksum changed")
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
            partial = Path(out.name)
        try:
            with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as out:
                total = 0
                while block := response.read(2 << 20):
                    total += len(block)
                    if total > size:
                        raise ValueError(f"{day}: archive exceeds pinned size")
                    out.write(block)
            if total != size or digest(partial) != pin:
                raise ValueError(f"{day}: archive digest changed")
            partial.replace(archive)
        finally:
            partial.unlink(missing_ok=True)
    if archive.stat().st_size != size or digest(archive) != pin:
        raise ValueError(f"{day}: archive failed verification")
    return archive, {"day_utc": day, "bytes": size, "sha256": pin, "url": url, "checksum_url": url + ".CHECKSUM"}


def extract(archive, day):
    day_ms = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000)
    read_types = {c: pa.string() if c in PRICES else pa.int64() for c in COLS}
    batches = []
    count = 0
    with zipfile.ZipFile(archive) as zip_file, zip_file.open(archive.stem + ".csv") as stream:
        reader = csv.open_csv(stream, read_options=csv.ReadOptions(block_size=8 << 20),
                              convert_options=csv.ConvertOptions(column_types=read_types))
        if reader.schema.names != COLS:
            raise ValueError(f"Unknown bookTicker columns in {archive.name}")
        for batch in reader:
            count += batch.num_rows
            times = batch.column("event_time")
            ms = np.frombuffer(times.buffers()[1], np.int64, count=len(times), offset=times.offset * 8)
            delta = ms - day_ms
            # Omit midnight: cross-date publication can straddle two archive partitions.
            mask = (delta >= HOUR) & (delta < 24 * HOUR) & ((delta % HOUR) < WINDOW_MS)
            indices = np.flatnonzero(mask)
            if len(indices):
                selected = pa.Array.from_buffers(pa.int64(), len(indices), [None, pa.py_buffer(indices)])
                batches.append(batch.take(selected))
    kept = pa.Table.from_batches(batches).rename_columns(NAMES).cast(SCHEMA)
    kept = kept.sort_by([("event_ms", "ascending"), ("update_id", "ascending")])
    windows = []
    all_times = np.frombuffer(kept["event_ms"].combine_chunks().buffers()[1], np.int64)
    for hour in range(1, 24):
        begin = day_ms + hour * HOUR
        lo, hi = np.searchsorted(all_times, (begin, begin + WINDOW_MS))
        rows = kept.slice(int(lo), int(hi - lo))
        if not len(rows):
            raise ValueError(f"{day} {hour}: no quote observations")
        ids = rows["update_id"].to_pylist()
        if any(b <= a for a, b in zip(ids, ids[1:])):
            raise ValueError(f"{day} {hour}: repeated or out-of-order exchange update")
        for row in rows.to_pylist():
            if not (row["transaction_ms"] <= row["event_ms"] and 0 < row["bid"] < row["ask"] and
                    row["bid_size"] > 0 and row["ask_size"] > 0):
                raise ValueError(f"{day} {hour}: invalid BBO {row}")
        windows.append({"start_us": begin * 1000, "end_us": (begin + WINDOW_MS) * 1000,
                        "rows": len(rows)})
    return kept, windows, count


def build(directory, dest, fetch=False):
    directory.mkdir(parents=True, exist_ok=True)
    dest.mkdir(parents=True, exist_ok=True)
    sources, windows, tables = [], [], []
    for day in PINS:
        archive, meta = source(day, directory, fetch)
        table, day_windows, meta["archive_rows"] = extract(archive, day)
        tables.append(table)
        windows.extend(day_windows)
        sources.append(meta)
    with tempfile.TemporaryDirectory(dir=dest) as scratch:
        tmp = Path(scratch)
        name = "btc-usdm-book-ticker.parquet"
        pq.write_table(pa.concat_tables(tables), tmp / name, compression="zstd",
                       compression_level=9, row_group_size=8192, version="2.6")
        meta = {"schema": 1, "instrument": "BINANCE:USD-M:BTCUSDT",
                "label": "Binance USD-M BTCUSDT bookTicker",
                "compatible_market_sha256": ["7024b15a1ad12f90b549210707069c063fcb74fa5fb3d53b1c85b43ecb59d439"],
                "sources": sources, "parquet_sha256": digest(tmp / name),
                "clock": "Binance event_time (ms UTC); update_id orders equal publication times",
                "windows": windows}
        meta["revision"] = hashlib.sha256(json.dumps(meta, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        (tmp / "manifest.json").write_bytes((json.dumps(meta, indent=2) + "\n").encode())
        (tmp / name).replace(dest / name)
        (tmp / "manifest.json").replace(dest / "manifest.json")
    return meta


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archives", type=Path, required=True, help="directory for the two pinned source ZIPs")
    parser.add_argument("--output", type=Path, default=HERE)
    parser.add_argument("--download", action="store_true", help="retrieve missing pinned archives from Binance")
    args = parser.parse_args()
    result = build(args.archives, args.output, args.download)
    print(result["revision"], sum(w["rows"] for w in result["windows"]), "quotes")
