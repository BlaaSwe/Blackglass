"""Column layouts for the runner's verified feature rows, fitted decisions and fold tapes."""

import hashlib
import json
import os

import pyarrow as pa
import pyarrow.parquet as pq

from stage_codec import StageAccessError
from tape_table import column, compact, decode_tape, numbers, numeric_columns, tape_table, write_table


KEY = b"quant.stage.v1"
ORDER_FIELDS = ("source_open_ms", "feature_max_available_ms", "decision_ms", "side")


def feature_column(name):
    return "feature." + name.replace("%", "%25").replace(".", "%2E")


def _features(rows):
    names = sorted(rows[0]["values"]) if rows else []
    expected = set(names)
    if any(set(row) != {"source_open_ms", "feature_max_available_ms", "values"}
           or row["values"].keys() != expected for row in rows):
        raise ValueError("Inconsistent feature row fields")
    cols = {k: column([r[k] for r in rows], "q") for k in ("source_open_ms", "feature_max_available_ms")}
    for name in names:
        cols.update(numeric_columns(feature_column(name), [r["values"][name] for r in rows]))
    return pa.Table.from_arrays(list(cols.values()), names=list(cols)), names


def _fit(obj):
    training, orders = obj["training_decision_ids"], obj["orders"]
    if any(order.keys() != set(ORDER_FIELDS) for order in orders):
        raise ValueError("Unsupported issued order fields")
    cols = {"is_training": column([1] * len(training) + [0] * len(orders), "b")}
    for key in ORDER_FIELDS:
        lead = training if key == "decision_ms" else [None] * len(training)
        cols[key] = column(lead + [o[key] for o in orders], "b" if key == "side" else "q")
    return pa.Table.from_arrays(list(cols.values()), names=list(cols))


def write(path, kind, key, obj, raw, digest):
    if kind == "features":
        table, names = _features(obj["rows"])
        exclude = {"rows"}
    elif kind == "fit":
        table = _fit(obj)
        exclude = {"orders", "training_decision_ids"}
    elif kind == "fold":
        table = tape_table(obj["tape"])
        exclude = {"tape"}
    else:
        raise ValueError("Unsupported tabular stage kind")
    info = {"schema": 3, "kind": kind, "id": key, "bytes": len(raw), "payload_sha256": digest,
            "attributes": {k: v for k, v in obj.items() if k not in exclude}}
    if kind == "features":
        info["feature_names"] = names
    info["manifest_sha256"] = hashlib.sha256(compact(["stage-manifest", info])).hexdigest()
    md = {**(table.schema.metadata or {}), KEY: compact(info)}
    write_table(path, table.replace_schema_metadata(md))


def reconstruct(table, kind, info):
    attrs = info["attributes"]
    if kind == "fold":
        return {**attrs, "tape": decode_tape(table)}
    cols = numbers(table.to_pydict())
    if kind == "features":
        features = [(name, cols[feature_column(name)]) for name in info["feature_names"]]
        rows = [{"source_open_ms": stamp, "feature_max_available_ms": cols["feature_max_available_ms"][i],
                 "values": {name: values[i] for name, values in features}}
                for i, stamp in enumerate(cols["source_open_ms"])]
        return {**attrs, "rows": rows}
    training, orders = [], []
    for i, train in enumerate(cols["is_training"]):
        if train == 1:
            training.append(cols["decision_ms"][i])
        elif train == 0:
            orders.append({field: cols[field][i] for field in ORDER_FIELDS})
        else:
            raise ValueError("Invalid training/evaluation row flag")
    return {**attrs, "training_decision_ids": training, "orders": orders}


def read(stream, kind, key, limit):
    size = os.fstat(stream.fileno()).st_size
    if limit is not None and size > limit:
        raise StageAccessError(f"The stored stage exceeds the {limit:,}-byte evidence limit.")
    parquet = pq.ParquetFile(stream, page_checksum_verification=True,
                             thrift_string_size_limit=4 * 1024**2, thrift_container_size_limit=1_000_000)
    metadata = parquet.metadata
    info = json.loads(metadata.metadata[KEY])
    seal = info.pop("manifest_sha256")
    if (info["schema"] != 3 or info["id"] != key or info["kind"] != kind
            or seal != hashlib.sha256(compact(["stage-manifest", info])).hexdigest()):
        raise ValueError("Parquet stage manifest or identity mismatch")
    expected = info["bytes"]
    if type(expected) is not int or expected < 0:
        raise ValueError("Invalid canonical byte count")
    if limit is not None and expected > limit:
        raise StageAccessError(f"The decoded stage exceeds the {limit:,}-byte evidence limit.")
    if metadata.num_rows > expected or any(
        field.type not in (pa.int64(), pa.int8(), pa.float64()) for field in parquet.schema_arrow
    ):
        raise ValueError("Invalid numeric stage columns or row count")
    column_bytes = sum(metadata.row_group(i).total_byte_size for i in range(metadata.num_row_groups))
    if column_bytes > 4 * expected + 128 * 1024:
        raise ValueError("Parquet column size exceeds the stage's canonical size bound")
    try:
        table = parquet.read(use_threads=False)
    except OSError as exc:
        raise ValueError("Failed to verify Parquet stage pages") from exc
    obj = reconstruct(table, kind, info)
    raw = compact(obj)
    digest = hashlib.sha256(raw).hexdigest()
    if len(raw) != expected or digest != info["payload_sha256"]:
        raise ValueError("Parquet data disagrees with the canonical stage payload")
    return digest, obj
