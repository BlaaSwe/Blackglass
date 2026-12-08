"""Typed Parquet groups for published trial rows, forecasts and accounting traces."""
import hashlib
import json
import os
from pathlib import Path
from array import array
from itertools import accumulate
import sys
import tempfile

from spec import canonical, decode, file_hash

TAG = b"quant.records.v1"
MAX_BYTES = 256 * 1024 * 1024


def _kind(value):
    if not isinstance(value, list) or not value:
        return type(value).__name__
    children = {_kind(v) for v in value if v is not None}
    if len(children) > 1 or children.intersection({None, "dict", "list"}):
        return None
    return "list:" + next(iter(children), "NoneType")


def _leaves(record, path=()):
    items = enumerate(record) if isinstance(record, list) else sorted(record.items())
    for key, value in items:
        here = (*path, key)
        kind = _kind(value)
        if (isinstance(value, dict) and value) or kind is None:
            yield from _leaves(value, here)
        else:
            yield here, kind, value


def _bits(values):
    bits = bytearray((len(values) + 7) // 8)
    for i, bit in enumerate(values):
        if bit:
            bits[i // 8] |= 1 << (i % 8)
    return bits


def _column(kind, values):
    """Construct primitive Arrow arrays directly, without invoking optional pandas dtype inference."""
    import pyarrow as pa
    from tape_table import column

    if kind in ("int", "float"):
        return column(values, "q" if kind == "int" else "d")
    if kind == "NoneType":
        return pa.nulls(len(values))
    valid = pa.py_buffer(_bits([v is not None for v in values])) if None in values else None
    if kind == "bool":
        return pa.Array.from_buffers(pa.bool_(), len(values), [valid, pa.py_buffer(_bits(values))])
    if kind == "str" or kind.startswith("list:"):
        if kind == "str":
            parts = [v.encode("utf-8") if v is not None else b"" for v in values]
        else:
            parts = [v if v is not None else [] for v in values]
        offsets = array("i", accumulate(map(len, parts), initial=0))
        if sys.byteorder != "little":
            offsets.byteswap()
        if kind.startswith("list:"):
            child = _column(kind[5:], [v for part in parts for v in part])
            return pa.Array.from_buffers(pa.list_(child.type), len(values), [valid, pa.py_buffer(offsets)],
                                         children=[child])
        return pa.Array.from_buffers(pa.string(), len(values),
                                     [valid, pa.py_buffer(offsets), pa.py_buffer(b"".join(parts))])
    raise ValueError(f"Unsupported JSON record value type: {kind}")


def _pack(document, groups, raw):
    import pyarrow as pa

    fields, layouts, rows, streams, shapes = {}, {}, [], [], []
    for group in groups:
        for record in document[group]:
            row, layout = {}, []
            for path, kind, value in _leaves(record):
                # Preserve absent fields, explicit null, empty objects and numeric types.
                signature = (path, kind)
                if signature not in fields:
                    name = ".".join(str(p).replace("~", "~0").replace(".", "~1") for p in path)
                    used = {col for col in fields.values() if col is not None}
                    if kind in ("NoneType", "dict", "list"):
                        name = None
                    elif name in used or name.startswith("__"):
                        name = f"__field{len(fields)}"
                    fields[signature] = name
                col = fields[signature]
                layout.append(signature)
                if col is not None:
                    row[col] = value
            signature = tuple(layout)
            shapes.append(layouts.setdefault(signature, len(layouts)))
            streams.append(group)
            rows.append(row)
    columns = {"__group": _column("str", streams), "__shape": _column("int", shapes)}
    for (_, kind), col in fields.items():
        if col is not None:
            columns[col] = _column(kind, [r.get(col) for r in rows])
    meta = {"header": {k: v for k, v in document.items() if k not in groups}, "groups": groups,
            "layouts": [[[list(path), kind, fields[(path, kind)]] for path, kind in layout] for layout in layouts],
            "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    return pa.Table.from_arrays(list(columns.values()), names=list(columns)).replace_schema_metadata({TAG: canonical(meta)})


def _assign_indexed(record, path, value):
    current = record
    for i, key in enumerate(path):
        last = i + 1 == len(path)
        child = value if last else ([] if isinstance(path[i+1], int) else {})
        if isinstance(current, list):
            if type(key) is not int or not 0 <= key <= len(current):
                raise ValueError("Invalid list index in Parquet record layout")
            if key == len(current):
                current.append(child)
            elif last:
                current[key] = child
        elif last or key not in current:
            current[key] = child
        if not last:
            current = current[key]


def read_document(path, limit=MAX_BYTES):
    import pyarrow.parquet as pq

    with Path(path).open("rb") as stream:
        if os.fstat(stream.fileno()).st_size > limit:
            raise ValueError(f"{path} exceeds the Parquet size limit")
        file = pq.ParquetFile(stream, page_checksum_verification=True,
                              thrift_string_size_limit=min(limit, 16 * 1024**2), thrift_container_size_limit=1_000_000)
        info = file.metadata
        if info.num_rows > 2_000_000 or sum(info.row_group(i).total_byte_size for i in range(info.num_row_groups)) > limit:
            raise ValueError("Parquet result exceeds the decoded evidence limit")
        meta = json.loads(file.schema_arrow.metadata[TAG])
        declared = meta.get("bytes", 0)
        if type(declared) is not int or not 0 <= declared <= limit:
            raise ValueError("Parquet result exceeds the decoded evidence limit")
        doc = {**meta["header"], **{group: [] for group in meta["groups"]}}
        layouts = [[(path, kind, col, any(type(k) is int for k in path)) for path, kind, col in shape]
                   for shape in meta["layouts"]]
        for batch in file.iter_batches(batch_size=1024, use_threads=False):
            if batch.nbytes > limit:
                raise ValueError("Parquet batch exceeds the decoded evidence limit")
            for row in batch.to_pylist():
                record = {}
                for path, kind, col, indexed in layouts[row["__shape"]]:
                    value = row[col] if col is not None else ({} if kind == "dict" else [] if kind == "list" else None)
                    if indexed:
                        _assign_indexed(record, path, value)
                        continue
                    nested = record
                    for key in path[:-1]:
                        nested = nested.setdefault(key, {})
                    nested[path[-1]] = value
                doc[row["__group"]].append(record)
    raw = canonical(doc)
    if len(raw) > limit or hashlib.sha256(raw).hexdigest() != meta["sha256"]:
        raise ValueError("Parquet row content checksum mismatch or decoded size exceeds limit")
    return doc


def write_document(path, document, groups):
    import pyarrow as pa
    import pyarrow.parquet as pq

    path = Path(path)
    expected = canonical(document)
    if len(expected) > MAX_BYTES:
        raise ValueError("Document exceeds the Parquet size limit")
    table = _pack(document, list(groups), expected)
    encodings = {}
    for field in table.schema:
        if pa.types.is_float64(field.type):
            encodings[field.name] = "BYTE_STREAM_SPLIT"
        elif pa.types.is_integer(field.type):
            encodings[field.name] = "DELTA_BINARY_PACKED"
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".parquet-", delete=False) as file:
        tmp = Path(file.name)
    try:
        with pq.ParquetWriter(tmp, table.schema, compression="zstd", compression_level=1,
                              use_dictionary=False, column_encoding=encodings,
                              store_schema=False, write_page_checksum=True) as writer:
            writer.add_key_value_metadata(table.schema.metadata)
            writer.write_table(table, row_group_size=4096)
        if canonical(read_document(tmp)) != expected:
            raise ValueError("Parquet publication changed a value, type, or missing field")
        with tmp.open("rb+") as f:
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def published_index(job, state, limit=32 * 1024 * 1024):
    with (job / "results.json").open("rb") as stream:
        wire = stream.read(limit + 1)
    if len(wire) > limit or hashlib.sha256(wire).hexdigest() != state["results_sha256"]:
        raise ValueError("Published results checksum mismatch. Resume to rebuild.")
    table = job / "results.parquet"
    physical = state.get("results_parquet_sha256")
    if physical or table.is_file():
        if physical and file_hash(table) != physical:
            raise ValueError("Published Parquet checksum mismatch. Resume to rebuild.")
        index = read_document(table, limit)
        if canonical(index) + b"\n" != wire:
            raise ValueError("Published Parquet and JSON results disagree")
        return index
    return decode(wire)
