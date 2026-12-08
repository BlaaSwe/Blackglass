"""Pinned Binance USD-M top of book. Runtime reads only packaged local files."""
from bisect import bisect_left, bisect_right
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
REVISION = "c442e0f70c199a25c23f149e059b1bc292d28c1df5d35039c082f6e91b8d2c00"


def quote_manifest():
    meta = json.loads((HERE / "manifest.json").read_bytes())
    revision = meta.pop("revision")
    canonical = json.dumps(meta, sort_keys=True, separators=(",", ":")).encode()
    if hashlib.sha256(canonical).hexdigest() != revision or revision != REVISION:
        raise ValueError("Restore the pinned BTC quote manifest.")
    return {**meta, "revision": revision}


def quote_windows(start_us=None, end_us=None, *, eligible_us=None):
    """Return verified manifest and full observations for intersecting UTC windows.

    With eligible_us, return only contiguous intervals from each requested clock
    through all updates of its first strictly later publication millisecond.
    No projection extends coverage or forwards a quote across missing hours.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    meta = quote_manifest()
    blob = (HERE / "btc-usdm-book-ticker.parquet").read_bytes()
    if hashlib.sha256(blob).hexdigest() != meta["parquet_sha256"]:
        raise ValueError("Restore the pinned BTC quote Parquet.")
    source = pq.ParquetFile(pa.BufferReader(blob)).read()
    # Native Arrow buffers avoid importing pandas to look up integer timestamps.
    event_times = memoryview(source["event_ms"].combine_chunks().buffers()[1]).cast("q")
    clocks = None if eligible_us is None else sorted(set(eligible_us))
    out = []
    for window in meta["windows"]:
        start, end = window["start_us"], window["end_us"]
        if (start_us is not None and end <= start_us) or (end_us is not None and start >= end_us):
            continue
        lo, hi = bisect_left(event_times, start // 1000), bisect_left(event_times, end // 1000)
        if clocks is None:
            ranges = [(start, end)]
        else:
            ranges = []
            for clock in clocks[bisect_left(clocks, start):bisect_left(clocks, end)]:
                pos = bisect_right(event_times, clock // 1000, lo, hi)
                until = event_times[pos] * 1000 + 1 if pos < hi else end
                if ranges and clock <= ranges[-1][1]:
                    ranges[-1] = ranges[-1][0], max(ranges[-1][1], until)
                else:
                    ranges.append((clock, until))
        for lower, upper in ranges:
            left = bisect_left(event_times, (lower + 999) // 1000, lo, hi)
            right = bisect_left(event_times, (upper + 999) // 1000, left, hi)
            batch = source.slice(left, right - left)
            # Decimal -> Python float rounds once, as parsing the Binance CSV price would.
            values = [map(float, batch[k].to_pylist()) for k in ("bid", "ask", "bid_size", "ask_size")]
            ids = batch["update_id"].to_pylist()
            quotes = [{"time_us": t * 1000, "update_id": i, "bid": b, "ask": a, "bid_size": bs, "ask_size": az}
                      for t, i, b, a, bs, az in zip(event_times[left:right], ids, *values)]
            out.append({"start_us": lower, "end_us": upper, "quotes": quotes})
    return meta, out
