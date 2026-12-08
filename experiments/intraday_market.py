"""Pinned five-minute market inputs and causal candle-derived tape columns."""
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import csv
import hashlib
import io
import json
import math
from pathlib import Path
from statistics import mean
from urllib.request import urlopen
from zipfile import ZipFile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data" / "intraday-noise"
STEP = 300_000
DAY = 288 * STEP
try:
    NY = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError as e:
    raise SystemExit("Install IANA time-zone data or use run with the tzdata Python package.") from e
HOLIDAYS = {"2024-02-19", "2024-03-29", "2024-05-27", "2024-06-19"}
MONTHS = [f"2024-{m:02}" for m in range(2, 7)]
FOLDS = [("2024-04-02", "2024-05-01"), ("2024-05-02", "2024-06-01"),
         ("2024-06-02", "2024-07-01")]
VENUE = "https://data.binance.vision/data/"
PINS = json.loads(Path(__file__).with_name("intraday_noise_sources.json").read_text(encoding="utf-8"))
KINDS = {"trade": "futures/um/monthly/klines", "mark": "futures/um/monthly/markPriceKlines",
         "funding": "futures/um/monthly/fundingRate", "spot": "spot/monthly/klines"}


def utc(s):
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp() * 1000)


def archive(kind, month, fetch):
    suffix = "fundingRate" if kind == "funding" else "5m"
    name = f"BTCUSDT-{suffix}-{month}.zip"
    product = "BTCUSDT/" + ("" if kind == "funding" else "5m/")
    url = f"{VENUE}{KINDS[kind]}/{product}{name}"
    path = CACHE / kind / name
    pin = path.with_suffix(".sha256")
    if fetch and not (path.exists() and pin.exists()):
        path.parent.mkdir(parents=True, exist_ok=True)
        with urlopen(url + ".CHECKSUM", timeout=30) as f:
            expected = f.read().decode().split()[0].lower()
        with urlopen(url, timeout=30) as f:
            raw = f.read()
        if hashlib.sha256(raw).hexdigest() != expected or expected != PINS[url]:
            raise ValueError(f"{url}: exchange checksum differs")
        path.write_bytes(raw)
        pin.write_text(expected, encoding="ascii")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != PINS[url] or digest != pin.read_text(encoding="ascii").strip():
        raise ValueError(f"{url}: cached checksum differs")
    with ZipFile(io.BytesIO(raw)) as z:
        names = [name for name in z.namelist() if name.endswith(".csv")]
        if len(names) != 1:
            raise ValueError(f"{url}: expected one CSV")
        with z.open(names[0]) as f:
            rows = [r for r in csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig"))
                    if r and r[0].strip().isdigit()]
    return kind, rows, {"url": url, "sha256": digest}


@dataclass(frozen=True)
class Bar:
    t: int
    o: float
    h: float
    l: float
    c: float


def candles(rows):
    out = [Bar(int(r[0]), *map(float, r[1:5])) for r in rows]
    if not out or any(b.t != out[0].t + i * STEP or b.t % STEP
                      or not all(math.isfinite(x) and x > 0 for x in (b.o, b.h, b.l, b.c))
                      or b.l > min(b.o, b.c) or b.h < max(b.o, b.c)
                      for i, b in enumerate(out)):
        raise ValueError("Invalid or discontinuous 5m candles")
    return out


def load(fetch):
    with ThreadPoolExecutor(max_workers=8) as pool:
        chunks = list(pool.map(lambda p: archive(*p, fetch),
                               [(kind, month) for kind in KINDS for month in MONTHS]))
    rows = defaultdict(list)
    for kind, data, _ in chunks:
        rows[kind].extend(data)
    bars = candles(rows["trade"])
    marks = candles(rows["mark"])
    spot = candles(rows["spot"])
    if any((x[0].t, x[-1].t, len(x)) != (bars[0].t, bars[-1].t, len(bars))
           for x in (marks, spot)):
        raise ValueError("Trade, spot and mark clocks differ")
    funding, max_offset = funding_schedule(marks, rows["funding"])
    return bars, spot, funding, [x[2] for x in chunks], max_offset


def funding_schedule(marks, funding_rows):
    # Archive calc_time can be a few milliseconds after the scheduled boundary.
    # Record the observed tolerance and reject duplicates, missing slots or drift.
    cadence = DAY // 3
    rates = {}
    max_offset = 0
    for timestamp, interval, rate, *_ in funding_rows:
        slot, offset = divmod(int(timestamp), cadence)
        if int(interval) != 8 or offset > 1000 or slot*cadence in rates:
            raise ValueError("Unexpected funding interval, offset or duplicate")
        max_offset = max(max_offset, offset)
        rates[slot*cadence] = float(rate)
    required = set(range(marks[0].t, marks[-1].t + STEP, DAY // 3))
    if (len(rates) != len(funding_rows) or not required <= rates.keys()
            or any(t % (DAY // 3) or not math.isfinite(rates[t]) for t in rates)):
        raise ValueError("Missing or irregular funding schedule")
    funding = {b.t: (rates[b.t], b.o) for b in marks if b.t in rates}
    return funding, max_offset


def clocks(t):
    d = datetime.fromtimestamp(t / 1000, timezone.utc).astimezone(NY)
    return d.date().isoformat(), d.hour * 60 + d.minute, d.weekday() < 5 and d.date().isoformat() not in HOLIDAYS


def tape_features(bars):
    """Use completed candles only; compare each slot to previous sessions."""
    rolling = defaultdict(lambda: deque(maxlen=14))
    session = defaultdict(lambda: deque(maxlen=14))
    opens = {}
    out = []
    closes = [b.c for b in bars]
    tr_seed, atr = [], None
    for i, b in enumerate(bars):
        prior = closes[i-1] if i else b.o
        tr = max(b.h - b.l, abs(b.h - prior), abs(b.l - prior))
        if atr is None:
            tr_seed.append(tr)
            if len(tr_seed) == 14:
                atr = mean(tr_seed)
        else:
            atr += (tr - atr) / 14
        end = b.t + STEP
        day, minute, regular = clocks(end)
        if regular and minute == 575:
            opens[day] = b.o
        prev_band = None
        if regular and day in opens and 575 <= minute <= 960:
            r = math.log(b.c / opens[day])
            h = session[minute]
            if len(h) == 14:
                prev_band = (r, mean(h))
            h.append(abs(r))
        roll_band = None
        if i >= 12:
            r = math.log(b.c / closes[i-12])
            utc_day, slot = divmod(end, DAY)
            weekend = datetime.fromtimestamp(utc_day * 86400, timezone.utc).weekday() >= 5
            h = rolling[(weekend, slot)]
            if len(h) == 14:
                roll_band = (r, mean(h))
            h.append(abs(r))
        out.append((atr, prev_band, roll_band, minute, regular))
    return out
