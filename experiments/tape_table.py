"""Lossless Arrow columns for hourly perpetual bars and independently timed funding events."""

from array import array
import json
import sys

import pyarrow as pa
import pyarrow.parquet as pq


TAPE_KEY = b"quant.tape.v1"
OHLC = ("open", "high", "low", "close")
QUOTE = [f"{source}_{field}" for source in ("trade", "mark") for field in OHLC]


def compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def column(values, code):
    # All columns are native numbers. The Arrow buffer API avoids loading pandas on CLI startup.
    dtype = {"q": pa.int64, "d": pa.float64, "b": pa.int8}[code]()
    valid = None
    if None in values:
        valid = bytearray((len(values) + 7) // 8)
        for i, value in enumerate(values):
            if value is not None:
                valid[i // 8] |= 1 << (i % 8)
        valid = pa.py_buffer(valid)
    numbers = array(code, (0 if v is None else v for v in values))
    if sys.byteorder != "little":
        numbers.byteswap()
    return pa.Array.from_buffers(dtype, len(values), [valid, pa.py_buffer(numbers)])


def numeric_columns(name, values):
    # JSON integer and float encodings have distinct commitments (including values above 2**53).
    types = {type(x) for x in values if x is not None}
    if types - {int, float}:
        raise ValueError(f"{name} must contain finite floats, integers or null")
    if types == {float, int}:
        return {name: column([x if type(x) is float else None for x in values], "d"),
                name + ".i64": column([x if type(x) is int else None for x in values], "q")}
    return {name: column(values, "q" if types == {int} else "d")}


def numbers(columns):
    for key in list(columns):
        if key.endswith(".i64"):
            base = key[:-4]
            columns[base] = [v if i is None else i for v, i in zip(columns[base], columns.pop(key))]
    return columns


def tape_table(tape):
    bars, funding = tape["bars"], tape["funding"]
    if any(set(b) != {"open_ms", "trade", "mark", "volume"}
           or any(len(b[s]) != 4 for s in ("trade", "mark")) for b in bars):
        raise ValueError("Invalid perpetual OHLCV row")
    if any(set(f) not in ({"time_ms", "interval_hours", "rate", "settlement_mark"},
                          {"time_ms", "interval_hours", "rate"}) for f in funding):
        raise ValueError("Invalid funding event fields")
    pad_bars, pad_funding = [None] * len(bars), [None] * len(funding)
    columns = {"is_funding": column([0] * len(bars) + [1] * len(funding), "b"),
               "time_ms": column([b["open_ms"] for b in bars] + [e["time_ms"] for e in funding], "q")}
    for source in ("trade", "mark"):
        for i, field in enumerate(OHLC):
            columns.update(numeric_columns(f"{source}_{field}", [b[source][i] for b in bars] + pad_funding))
    columns.update(numeric_columns("volume", [b["volume"] for b in bars] + pad_funding))
    for field in ("interval_hours", "rate", "settlement_mark"):
        columns.update(numeric_columns(field, pad_bars + [f.get(field) for f in funding]))
    if any("settlement_mark" not in f for f in funding):
        columns["mark_present"] = column(pad_bars + [int("settlement_mark" in f) for f in funding], "b")
    attrs = {k: v for k, v in tape.items() if k not in ("bars", "funding")}
    return pa.Table.from_arrays(list(columns.values()), names=list(columns)).replace_schema_metadata(
        {TAPE_KEY: compact(attrs)})


def decode_tape(table):
    attrs = json.loads(table.schema.metadata[TAPE_KEY])
    cols = numbers(table.to_pydict())
    bars, funding = [], []
    for i, flag in enumerate(cols["is_funding"]):
        time = cols["time_ms"][i]
        if flag == 0:
            bars.append({"open_ms": time, "volume": cols["volume"][i],
                         "trade": [cols[k][i] for k in QUOTE[:4]],
                         "mark": [cols[k][i] for k in QUOTE[4:]]})
        elif flag == 1:
            f = {"time_ms": time, "interval_hours": cols["interval_hours"][i], "rate": cols["rate"][i]}
            if "mark_present" not in cols or cols["mark_present"][i]:
                f["settlement_mark"] = cols["settlement_mark"][i]
            funding.append(f)
        else:
            raise ValueError("Invalid perpetual event type")
    return {**attrs, "bars": bars, "funding": funding}


def write_table(path, table):
    encoding = {field.name: "BYTE_STREAM_SPLIT" if pa.types.is_floating(field.type) else "DELTA_BINARY_PACKED"
                for field in table.schema}
    with pq.ParquetWriter(path, table.schema, compression="zstd", compression_level=1,
                          use_dictionary=False, column_encoding=encoding, store_schema=False,
                          write_page_checksum=True) as writer:
        writer.add_key_value_metadata(table.schema.metadata or {})
        writer.write_table(table, row_group_size=4096)
