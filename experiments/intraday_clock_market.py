"""Load pinned clock-tape archive data without the local clock strategy."""
from collections import defaultdict
from functools import lru_cache
import csv
import hashlib
import io
import json
from urllib.request import urlopen
from zipfile import ZipFile

from fetch_intraday_clock import CACHE, MONTHS, ROOT
from intraday_market import DAY, STEP, utc

TAPE = CACHE / "tape.json"


@lru_cache
def archives(kinds, first="2024-01", last="2026-10"):
    data=defaultdict(list)
    items=json.loads((CACHE/"sources.json").read_text(encoding="utf-8-sig"))
    chosen={(x["kind"],x["month"]):x for x in items if x["kind"] in kinds and first<=x["month"]<=last}
    out=[]
    for k in kinds:
        for m in MONTHS:
            if first<=m<=last:
                x=chosen[k,m]
                p=(ROOT/x["file"]).resolve()
                if not p.is_relative_to(ROOT/"data"):
                    raise ValueError("Invalid archive route")
                raw=p.read_bytes()
                if hashlib.sha256(raw).hexdigest()!=x["sha256"]: raise ValueError(str(p))
                with ZipFile(io.BytesIO(raw)) as z, z.open(z.namelist()[0]) as f:
                    data[k].extend(r for r in csv.reader(io.TextIOWrapper(f,encoding="utf-8-sig")) if r and r[0].isdigit())
                out.append({key:x[key] for key in ("url","sha256")})
    if "mark" in kinds and first<="2026-06"<=last:
        # Monthly mark archive is missing June 29; use Binance's verified daily file.
        url="https://data.binance.vision/data/futures/um/daily/markPriceKlines/BTCUSDT/5m/BTCUSDT-5m-2026-06-29.zip"
        digest="eef21086c97542d63dcc88d311e9c3835d107f9d4b4497f6b488e32640e778c7"
        p=CACHE/"mark"/url.rsplit("/",1)[1]
        if not p.exists():
            with urlopen(url,timeout=20) as f: raw=f.read()
            if hashlib.sha256(raw).hexdigest()!=digest: raise ValueError(url)
            p.write_bytes(raw)
        raw=p.read_bytes()
        if hashlib.sha256(raw).hexdigest()!=digest: raise ValueError(url)
        with ZipFile(io.BytesIO(raw)) as z, z.open(z.namelist()[0]) as f:
            extra=[r for r in csv.reader(io.TextIOWrapper(f,encoding="utf-8-sig")) if r and r[0].isdigit()]
        assert len(extra)==DAY//STEP and int(extra[0][0])==utc("2026-06-29")
        data["mark"].extend(extra);data["mark"].sort(key=lambda row:int(row[0]))
        out.append({"url":url,"sha256":digest})
    return data,out
