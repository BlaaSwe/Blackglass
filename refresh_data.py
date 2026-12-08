"""Refresh Binance spot OHLCV using only missing closed-candle ranges."""

import argparse
import datetime as dt
import json
import math
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request
import hashlib
from itertools import groupby

import market_archive

FIELDS = market_archive.FIELDS
STEPS = {"5m": 300, "1h": 3600}
HOSTS = ("https://data-api.binance.vision", "https://api.binance.com")
PAGE_SIZE = 1000
MAX_PAGES = 20
MAX_ROWS = 1_000_000


def get(host, path, params=None):
    q = "?" + urllib.parse.urlencode(params) if params else ""
    req = urllib.request.Request(
        host + "/api/v3/" + path + q, headers={"User-Agent": "BTC-Quant-Lab/1.0"}
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.load(response)


def missing_ranges(closes, rows):
    observed_rows = len(closes)
    if rows > observed_rows:
        # Show the latest closes first even when an old archive needs several passes.
        newest = max(observed_rows, rows - PAGE_SIZE)
        yield newest, rows
    position = 0
    for missing, run in groupby(closes, key=lambda value: value is None):
        length = sum(1 for _ in run)
        if missing:
            yield position, position + length
        position += length
    if rows > observed_rows and newest > observed_rows:
        yield observed_rows, newest


def missing_pages(closes, wanted, close_ordinal):
    remaining = MAX_PAGES
    ranges = missing_ranges(closes, wanted)
    if wanted > len(closes):
        yield next(ranges)
        remaining -= 1
    old_ranges = list(ranges)
    pages = [(first, min(last, first + PAGE_SIZE))
             for start, last in old_ranges for first in range(start, last, PAGE_SIZE)]
    # Rotate only when fragmented gaps cannot all be tried on this close.
    offset = close_ordinal % len(pages) if len(old_ranges) > 1 and len(pages) > remaining else 0
    for i in range(min(remaining, len(pages))):
        yield pages[(offset + i) % len(pages)]


def _closed_page(host, symbol, timeframe, first_open, count, step_ms):
    until = first_open + count * step_ms
    rows = get(host, "klines", {
        "symbol": symbol, "interval": timeframe, "startTime": first_open,
        "endTime": until - 1, "limit": count,
    })
    if not isinstance(rows, list) or len(rows) > count:
        raise ValueError("Binance returned an invalid candle page.")
    previous_open = first_open - step_ms
    for raw in rows:
        if not isinstance(raw, list) or len(raw) != 12:
            raise ValueError("Binance returned an invalid candle.")
        opened, closed = raw[0], raw[6]
        if (type(opened) is not int or type(closed) is not int or not first_open <= opened < until
                or opened % step_ms or opened <= previous_open or closed != opened + step_ms - 1):
            raise ValueError("Binance returned an out-of-range, duplicate or unclosed candle.")
        try:
            o, hi, lo, c, v = values = [float(value) for value in raw[1:6]]
        except (ValueError, TypeError):
            raise ValueError("Binance returned invalid OHLCV values.") from None
        if (not all(math.isfinite(value) for value in values) or lo <= 0 or v < 0
                or not lo <= min(o, c) <= max(o, c) <= hi):
            raise ValueError("Binance returned invalid OHLCV values.")
        previous_open = opened
        yield (opened - first_open) // step_ms, values


def extend(market, host, symbol="BTCUSDT", timeframe="1h"):
    step = STEPS.get(timeframe)
    if step != market["step"]:
        raise ValueError("The market tape does not match the Binance candle interval.")
    stamp = get(host, "time")
    clock = stamp.get("serverTime") if isinstance(stamp, dict) else None
    if type(clock) is not int or not 0 < clock < 100_000_000_000_000:
        raise ValueError("Binance returned an invalid server clock.")
    step_ms = step * 1000
    cutoff = (clock // step_ms * step_ms) // 1000
    start = market["start"]
    cols = market["columns"]
    closes = cols["close"]
    wanted = (cutoff - start) // step + 1
    if wanted < len(closes):
        raise ValueError("Binance clock precedes the archived close.")
    if wanted > MAX_ROWS:
        raise ValueError("The expected market grid exceeds one million bars. Download a tape with a later start.")
    missing_before = wanted - len(closes) + closes.count(None)
    additions = []
    attempted = 0
    for first, last in missing_pages(closes, wanted, cutoff // step):
        count = last - first
        opened = (start + (first - 1) * step) * 1000
        additions.extend((first + offset, values)
                         for offset, values in _closed_page(host, symbol, timeframe, opened, count, step_ms))
        attempted += count
    if additions:
        extra_rows = max(index for index, _ in additions) + 1 - len(closes)
        if extra_rows > 0:
            for col in cols.values():
                col.extend([None] * extra_rows)
        for index, values in additions:
            for field, value in zip(FIELDS, values, strict=True):
                cols[field][index] = value
    return {
        "added": len(additions),
        "last": start + (len(closes) - 1) * step,
        "checked_at": dt.datetime.fromtimestamp(
            clock / 1000, dt.timezone.utc
        ).isoformat(),
        "source": host,
        "latest_closed": cutoff,
        "remaining": missing_before - len(additions),
        "more_available": missing_before > attempted,
    }


def refresh_candles(market, symbol, timeframe):
    if str(market.get("source", "")).startswith("Synthetic"):
        raise ValueError("Synthetic demo cannot be refreshed with exchange candles.")
    for host in HOSTS:
        try:
            return extend(market, host, symbol, timeframe)
        except urllib.error.HTTPError as error:
            if error.code == 429 or error.code == 418:
                raise ValueError("Binance rate limited the refresh. Try again later.") from None
            if error.code < 500:
                raise ValueError(f"Binance rejected the {symbol} refresh (HTTP {error.code}).") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
    raise ValueError(f"Could not reach Binance for {symbol}. Your saved candles are unchanged.")


def refresh(path):
    directory = path.parent
    active = market_archive.active_path(directory,path.stem)
    market, previous = market_archive.read(active)
    result = refresh_candles(market, "BTCUSDT", "1h")
    if result["added"] or active.suffix != ".parquet":
        revision = hashlib.sha256(market_archive.json_bytes(market)).hexdigest() if result["added"] else previous
        market_archive.publish(directory, market, revision, previous, path.stem)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="Local spot .parquet archive or its original .json source")
    try:
        print(json.dumps(refresh(parser.parse_args().data)))
    except Exception as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)
