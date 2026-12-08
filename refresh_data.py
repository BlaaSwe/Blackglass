"""Append only confirmed closed hourly Binance BTCUSDT candles to the local archive."""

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

import market_archive

FIELDS = ("open", "high", "low", "close", "volume")
HOUR = 3600000
HOSTS = ("https://data-api.binance.vision", "https://api.binance.com")


def get(host, path, params=None):
    q = "?" + urllib.parse.urlencode(params) if params else ""
    req = urllib.request.Request(
        host + "/api/v3/" + path + q, headers={"User-Agent": "BTC-Quant-Lab/1.0"}
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.load(response)


def extend(market, host):
    if str(market.get("source","")).startswith("Synthetic"):
        raise ValueError("Synthetic demo cannot be refreshed with exchange candles.")
    clock = int(get(host, "time")["serverTime"])
    cutoff = clock - clock % HOUR
    cols = market["columns"]
    last = (market["start"] + (len(cols["close"]) - 1) * market["step"]) * 1000
    if cutoff < last:
        raise ValueError("Exchange clock precedes the archived close")
    additions = []
    cursor = last - HOUR
    while cursor < cutoff:
        rows = get(
            host,
            "klines",
            {
                "symbol": "BTCUSDT",
                "interval": "1h",
                "startTime": cursor,
                "endTime": cutoff - 1,
                "limit": 1000,
            },
        )
        if not rows:
            raise ValueError("Exchange omitted expected closed candles; archive kept")
        for raw in rows:
            opened = int(raw[0])
            if (
                opened != cursor
                or raw[6] != opened + HOUR - 1
                or opened + HOUR > cutoff
            ):
                raise ValueError("Unexpected candle order, gap, or unfinished hour")
            o, hi, lo, c, v = values = [float(raw[i]) for i in range(1, 6)]
            if (
                not all(math.isfinite(x) for x in values)
                or min(o, hi, lo, c) <= 0
                or v <= 0
                or raw[8] <= 0
                or hi < max(o, c, lo)
                or lo > min(o, c, hi)
            ):
                raise ValueError("Invalid completed candle")
            if opened == last - HOUR:
                if any(
                    cols[f][-1] is None
                    or not math.isclose(cols[f][-1], x, rel_tol=1e-10, abs_tol=1e-9)
                    for f, x in zip(FIELDS, values)
                ):
                    raise ValueError(
                        "Exchange and archive disagree on the overlap candle"
                    )
            else:
                additions.append(values)
            cursor += HOUR
    for row in additions:
        for f, v in zip(FIELDS, row):
            cols[f].append(v)
    return {
        "added": len(additions),
        "last": int(cutoff // 1000),
        "checked_at": dt.datetime.fromtimestamp(
            clock / 1000, dt.timezone.utc
        ).isoformat(),
        "source": host,
    }


def refresh(path):
    directory = path.parent
    active = market_archive.active_path(directory,path.stem)
    market, previous = market_archive.read(active)
    errors = []
    for host in HOSTS:
        try:
            result = extend(market, host)
        except (OSError, ValueError, TypeError, KeyError, IndexError) as e:
            errors.append(f"{host}: {e}")
            continue
        if result["added"] or active.suffix != ".parquet":
            revision = hashlib.sha256(market_archive.json_bytes(market)).hexdigest() if result["added"] else previous
            market_archive.publish(directory, market, revision, previous, path.stem)
        return result
    raise ValueError(" · ".join(errors))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="Local spot .parquet archive or its original .json source")
    try:
        print(json.dumps(refresh(parser.parse_args().data)))
    except Exception as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)
