"""Reproduce the verified BTCUSDT five-minute tape for imported graphs."""
import argparse
import hashlib
import json
import os

from intraday_market import CACHE, MONTHS, STEP, archive, load, tape_features

TAPE = CACHE / "tape.json"
# The v1 manifest commits to the original input builder. Preserve its archive identity
# when the same columns are reproduced independently of the strategy code.
FEATURE_CODE_SHA256 = "2b34092477fa092bf59069ce57d47f232b6673f7c85fc5460f4775f426fdfc8b"


def pin(fetch=False):
    bars, _, _, sources, _ = load(fetch)
    feat = tape_features(bars)
    volumes = [float(r[5]) for month in MONTHS
               for r in archive("trade",month,False)[1]]
    assert len(volumes) == len(bars)
    data = {"start": (bars[0].t + STEP)//1000, "step": STEP//1000,
            "source": {"name":"Binance USD-M BTCUSDT 5-minute", "sources": sources,
                       "feature_code_sha256": FEATURE_CODE_SHA256},
            "columns": {"open":[b.o for b in bars], "high":[b.h for b in bars],
                        "low":[b.l for b in bars], "close":[b.c for b in bars], "volume":volumes,
                        "atr14":[r[0] for r in feat], "ny_move":[r[1][0] if r[1] else None for r in feat],
                        "ny_band":[r[1][1] if r[1] else None for r in feat],
                        "rolling_move":[r[2][0] if r[2] else None for r in feat],
                        "rolling_band":[r[2][1] if r[2] else None for r in feat],
                        "ny_ready":[int(bool(r[1] and r[2] and r[4] and 580<=r[3]<=900)) for r in feat],
                        "always_ready":[int(bool(r[2])) for r in feat]}}
    raw=json.dumps(data,allow_nan=False,separators=(",",":")).encode()
    if TAPE.exists():
        if TAPE.read_bytes()!=raw:
            raise ValueError("Pinned v1 differs. Do not silently overwrite the tape.")
    else:
        tmp=TAPE.with_suffix(".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp,TAPE)
    return hashlib.sha256(raw).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="download missing checksum-pinned market files")
    print(pin(parser.parse_args().fetch))
