"""Install the pinned upstream Hawkes tape and its Quant Lab reference graph."""
import argparse
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import sys
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quant import Client, DEFAULT_URL
from strategy_nodes.install_hawkes import make_graph, install, get_optional

DATASET = "btc-1h-hawkes-github-v1"
COMMIT = "51c8557eb078f1be368e1ff82c53c9118685e7de"
BASE = f"https://raw.githubusercontent.com/neurotrader888/VolatilityHawkes/{COMMIT}/"
CSV_SHA256 = "aed8c429397f95191d05e2af9f827c5d1699f4c2c8396dc0a282952151785b93"
HOME = Path(__file__).resolve().parents[1] / "data" / "hawkes-reference"
SOURCE = "VolatilityHawkes bundled BTCUSDT3600.csv (GitHub; hourly)"
GRAPH_ID = "btc-1h-volatility-hawkes-reference"


def fetch():
    with urllib.request.urlopen(BASE + "BTCUSDT3600.csv", timeout=30) as reply:
        raw = reply.read(5_000_000)
    if hashlib.sha256(raw).hexdigest() != CSV_SHA256:
        raise ValueError("Upstream CSV checksum mismatch")
    cols = {k: [] for k in ("open","high","low","close","volume")}
    start = None
    for i, row in enumerate(csv.DictReader(io.StringIO(raw.decode("utf-8")))):
        timestamp = int(datetime.fromisoformat(row["date"]).replace(tzinfo=timezone.utc).timestamp())
        if start is None:
            start = timestamp + 3600
        if timestamp + 3600 != start + i*3600:
            raise ValueError("Expected the pinned hourly grid")
        for key in cols:
            cols[key].append(float(row[key]) if row[key] else None)
    if len(cols["close"]) != 43824 or cols["close"].count(None) != 1 or cols["close"][0] is not None:
        raise ValueError("Unexpected archival candle count")
    result = {"source": SOURCE, "start":start,"step":3600,"columns":cols}
    data = json.dumps(result,allow_nan=False,separators=(",",":")).encode()
    HOME.mkdir(parents=True,exist_ok=True)
    tape = HOME / "tape.json"
    if tape.exists():
        if tape.read_bytes() != data:
            raise ValueError("Existing reference tape differs; not replacing it")
    else:
        tmp=tape.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(tape)
    return hashlib.sha256(data).hexdigest()


def register(client):
    install(client)
    market = client.call(f"/api/datasets/{DATASET}")
    graph = {**make_graph(),"name":"BTC 1h | Volatility Hawkes (GitHub reference)",
             "dataset_id":DATASET,
             "market_window":{k:market[k] for k in ("start","end","step","revision")}}
    ep=f"/api/experiments/{GRAPH_ID}"
    saved=get_optional(client,ep)
    if saved is not None:
        if saved["graph"] != graph:
            raise ValueError("Existing reference graph was edited; not replacing it")
        return saved
    return client.call(ep,{"graph":graph,"expected_revision":0},"PUT")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("step", choices=("fetch","register"))
    p.add_argument("--url",default=DEFAULT_URL)
    a=p.parse_args()
    print(fetch() if a.step=="fetch" else register(Client(a.url))["id"])
