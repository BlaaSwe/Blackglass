"""Generate a deterministic, explicitly synthetic demo, with no network access."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import math
import sys
import tempfile

import market_archive
from market_import import import_document

ROOT=Path(__file__).resolve().parent
HOUR=3_600_000
FILES=("data/market.parquet","walkforward/data/h1.parquet","walkforward/data/manifest.json",
       "walkforward/study.json","walkforward/period-roles.json")
DEMO_PAIRS = (("ETH", 2200., 0.7), ("SOL", 98., 2.4))
DEMO_MARKET_FILES = tuple(f"data/markets/demo-{asset.lower()}-usdt/{name}"
                          for asset, _, _ in DEMO_PAIRS for name in ("manifest.json", "market.parquet"))


def demo_pairs(root, start, hours):
    for asset, base_price, phase in DEMO_PAIRS:
        dataset_id = f"demo-{asset.lower()}-usdt"
        if (root/"data/markets"/dataset_id/"manifest.json").is_file():
            continue
        rows = ["time_ms,open,high,low,close,volume"]
        previous = base_price
        for i in range(hours):
            close = base_price*math.exp(.00004*i + .053*math.sin(i/110 + phase)
                                        + .025*math.sin(i/17 + phase) + .008*math.cos(i/3.5))
            high, low = max(previous,close)*1.002, min(previous,close)*.998
            volume = 300 + 110*abs(math.sin(i/11 + phase))
            rows.append(f"{start+i*HOUR},{previous:.8f},{high:.8f},{low:.8f},{close:.8f},{volume:.8f}")
            previous = close
        import_document({"id":dataset_id, "instrument":asset+"/USDT", "venue":"Synthetic demo",
                         "base_currency":asset, "quote_currency":"USDT", "timestamp_convention":"open",
                         "csv":"\n".join(rows)}, root)

def compact(obj):
    return json.dumps(obj,separators=(",",":"),allow_nan=False).encode("utf-8")

def bootstrap(root=ROOT):
    spot=market_archive.active_path(root/"data")
    tape=market_archive.active_path(root/"walkforward/data","h1")
    existing=[spot.exists(),tape.exists(),*((root/key).exists() for key in FILES[2:])]
    if all(existing):
        manifest = json.loads((root / FILES[2]).read_bytes())
        if manifest.get("source_notes","").startswith("Synthetic demo."):
            fixture = manifest["fixture"]
            demo_pairs(root, fixture["start_ms"], fixture["hourly_bars"])
        return False
    if any(existing):
        raise ValueError("Partial lab inputs found. Use an empty checkout for the synthetic demo.")
    start=int(datetime(2024,1,1,tzinfo=timezone.utc).timestamp()*1000)
    hours=4368
    pairs=[]
    columns={name:[] for name in ("open","high","low","close","volume")}
    previous=40_000.
    funding=[]
    for i in range(hours):
        close=round(40_000*math.exp(.00004*i+.04*math.sin(i/110)+.015*math.sin(i/17)+.006*math.cos(i/3.5)),8)
        spread=0.0015+0.001*abs(math.sin(i/6))
        low=round(min(previous,close)*(1-spread),8)
        high=round(max(previous,close)*(1+spread),8)
        volume=round(240+110*abs(math.sin(i/11))+23*abs(math.cos(i/2)),8)
        row=[previous,high,low,close]
        ts=start+i*HOUR
        pairs.append({"open_ms":ts,"trade":row,"mark":row,"volume":volume})
        if i%8==0:
            funding.append({"time_ms":ts,"rate":round(.00007+.00004*math.sin(i/73),9),
                            "interval_hours":8,"settlement_mark":previous})
        for name,value in zip(columns,[*row,volume],strict=True):
            columns[name].append(value)
        previous=close
    end=start+hours*HOUR
    market=compact({"source":"Synthetic Quant Lab demo; no exchange data",
                    "start":(start+HOUR)//1000,"step":3600,"columns":columns})
    tape=compact({"instrument":"BINANCE:USD-M:BTCUSDT","step_ms":HOUR,"start_ms":start,
                  "end_ms":end,"bars":pairs,"funding":funding})
    sha=hashlib.sha256(tape).hexdigest()
    manifest={"schema_version":1,"fixture":{"sha256":sha,"start_ms":start,
        "end_ms_exclusive":end,"hourly_bars":hours,"exact_settlement_marks":len(funding)},
        "source_notes":"Synthetic demo. Instrument routing key denotes the replay format, not a feed or a venue claim."}
    study=json.loads((ROOT/"packaging/demo-study.json").read_bytes())
    study.update(tape_sha256=sha,study="Synthetic target comparison",
                 period_role="synthetic demo development; no market validation")
    roles={"role":"Synthetic development data only. No market history or investment conclusions."}
    with tempfile.TemporaryDirectory(dir=root) as work:
        stage=Path(work)
        market_archive.publish(stage/"data", json.loads(market), hashlib.sha256(market).hexdigest(), None)
        # tape_table imports inside write_tape use the same local experiment module path as the CLI.
        sys.path.insert(0,str(ROOT/"experiments"))
        try:
            from perp_files import write_tape
            write_tape(stage/FILES[1],tape)
        finally:
            sys.path.pop(0)
        for key, value in zip(FILES[2:], (manifest, study, roles), strict=True):
            (stage/key).write_bytes(compact(value))
        written=[]
        try:
            for key in FILES:
                path=root/key
                path.parent.mkdir(parents=True,exist_ok=True)
                with path.open("xb") as output:
                    written.append(path)
                    output.write((stage/key).read_bytes())
        except OSError:
            for path in written:path.unlink()
            raise
    demo_pairs(root, start, hours)
    return True


if __name__=="__main__":
    print("Created synthetic demo inputs." if bootstrap() else "Keeping existing lab inputs.")
