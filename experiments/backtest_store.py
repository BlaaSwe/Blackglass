"""Publish immutable graph replays. Identical candle windows share one Parquet file."""
import os
from pathlib import Path
import re
import tempfile
import time
import uuid

from jobs import checked_read, checked_write
from record_tables import _column, read_document, write_document
from spec import canonical, file_hash


FIELDS = {
    "bars": (("open_ms","int"),("open","float"),("high","float"),("low","float"),("close","float"),("volume","float")),
    "equity": (("close_ms","int"),("equity","float")),
    "stops": (("open_ms","int"),("stop","float"),("trade_id","str")),
}
SUMMARY = ("id","name","created_at","graph_hash","dataset_revision","instrument","step_ms","settings","summary")


def write_rows(path, key, rows):
    import pyarrow as pa
    import pyarrow.parquet as pq

    fields = FIELDS[key]
    cols = list(zip(*rows, strict=True)) if rows else [[] for _ in fields]
    table = pa.table({name: _column(kind, vals) for (name,kind), vals in zip(fields,cols,strict=True)})
    encodings = {name: "DELTA_BINARY_PACKED" if kind == "int" else "BYTE_STREAM_SPLIT"
                 for name,kind in fields if kind in ("int","float")}
    pq.write_table(table, path, compression="zstd", use_dictionary=False,
                   column_encoding=encodings, write_page_checksum=True)


def publish(home, graph, result, *, key=None):
    key = key or uuid.uuid4().hex
    if not re.fullmatch(r"[a-f0-9]{32}", key):
        raise ValueError("Invalid recorded backtest ID")
    result.setdefault("graph",graph)
    result.update(id=key, name=graph["name"], created_at=time.time())
    result.setdefault("step_ms", 300000 if graph.get("dataset_id") == "btc-5m-noise-v1" else 3600000)
    if len(canonical(result)) > 30 * 1024**2:
        raise ValueError("This replay exceeds the interactive evidence limit. Choose a shorter window.")
    home.mkdir(parents=True, exist_ok=True)
    market = home / "market"
    market.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=home, prefix=".staging-") as work:
        stage = Path(work) / "run"
        stage.mkdir()
        tables = {}
        for field in FIELDS:
            path = stage / f"{field}.parquet"
            write_rows(path, field, result[field])
            tables[field] = file_hash(path)
            if field == "bars":
                # Atomic immutable publication, including across simultaneous local servers.
                shared = market / (tables[field] + ".parquet")
                if shared.exists():
                    if file_hash(shared) != tables[field]:
                        raise ValueError("Shared candle table checksum mismatch")
                    path.unlink()
                else:
                    # A concurrent publisher can only place identical bytes at this digest.
                    os.replace(path, shared)
        records = {field: result[field] for field in ("signals","trades")}
        write_document(stage / "events.parquet", records, list(records))
        tables["events"] = file_hash(stage / "events.parquet")
        header = {k:v for k,v in result.items() if k not in FIELDS and k not in records}
        if "signal_values" in header:
            import pyarrow as pa
            import pyarrow.parquet as pq

            columns = {"signal":header.pop("signal_values")}
            if "price_series" in header:
                header["price_series"] = []
                for i, series in enumerate(result["price_series"]):
                    columns[f"p{i}"] = series["values"]
                    header["price_series"].append({k:v for k,v in series.items() if k != "values"})
            if any(len(values) != len(result["bars"]) for values in columns.values()):
                raise ValueError("Indicator and candle clocks differ")
            indicators = pa.table({name:_column("float",values) for name,values in columns.items()})
            pq.write_table(indicators, stage / "indicators.parquet", compression="zstd",
                           use_dictionary=False, use_byte_stream_split=True, write_page_checksum=True)
            tables["indicators"] = file_hash(stage / "indicators.parquet")
        checked_write(stage / "manifest.json", {"header": header, "tables": tables})
        summary = {k:result[k] for k in SUMMARY}
        if "sweep_trial" in result:
            summary["sweep_trial"] = result["sweep_trial"]
        checked_write(stage / "summary.json", summary)
        os.replace(stage, home / ("b-" + key))
    return result


def reopen(home, key):
    import pyarrow.parquet as pq

    if not re.fullmatch(r"[a-f0-9]{32}", key):
        raise ValueError("Invalid backtest ID")
    folder = home / ("b-" + key)
    manifest = checked_read(folder / "manifest.json")
    header, tables = manifest["header"], manifest["tables"]
    if header["id"] != key or set(tables) - {"indicators"} != {*FIELDS, "events"}:
        raise ValueError("Backtest manifest does not match the selected run")
    for field, sha in tables.items():
        if not re.fullmatch(r"[a-f0-9]{64}", sha):
            raise ValueError("Invalid backtest table digest")
        path = home / "market" / (sha + ".parquet") if field == "bars" else folder / (field + ".parquet")
        if file_hash(path) != sha:
            raise ValueError(f"Recorded {field} checksum mismatch")
        if field == "events":
            header.update(read_document(path))
        elif field == "indicators":
            table = pq.ParquetFile(path, page_checksum_verification=True).read()
            header["signal_values"] = table.column("signal").to_pylist()
            for i,series in enumerate(header.get("price_series", [])):
                series["values"] = table.column(f"p{i}").to_pylist()
        else:
            table = pq.ParquetFile(path, page_checksum_verification=True).read()
            header[field] = list(map(list, zip(*(table.column(name).to_pylist() for name,_ in FIELDS[field]), strict=True)))
    return header


def dispatch(action, home, arg, request):
    if action == "read-backtest":
        if not (home / ("b-" + arg)).is_dir():
            return {"bridge_error":"This saved backtest does not exist.","status":404}
        try:
            return reopen(home, arg)
        except (ValueError, KeyError, OSError) as exc:
            return {"bridge_error":f"Cannot verify the saved backtest. {exc}","status":409}
    from intraday_replay import APIError, Client
    graph = request["graph"]
    if graph.get("dataset_id") in ("btc-5m-noise-v1","btc-5m-clock-v1"):
        from backtest_workspace import run_backtest
    elif graph.get("dataset_id") == "btc-1h-hawkes-github-v1":
        from backtest_hawkes import run_backtest
    elif "dataset_id" not in graph:
        from backtest_spot import run_backtest
    else:
        raise ValueError("No execution profile for this graph dataset")
    try:
        result = run_backtest(Client("http://127.0.0.1:" + str(int(arg))), graph, request["settings"])
    except APIError as exc:
        return {"bridge_error":str(exc),"status":exc.status}
    return publish(home, graph, result)
