"""Physical encoding of stage payloads. Stage identities always refer to canonical JSON bytes."""

import hashlib
import os

try:
    import zstandard
except ImportError:
    zstandard = None


MIN_ZSTD_BYTES = 8 * 1024
MAX_ZSTD_BYTES = 256 * 1024 * 1024
ZSTD_KINDS = {"features", "fit"}


class StageAccessError(RuntimeError):
    """The object cannot be read in this environment; it must not be replaced."""


def parquet():
    try:
        import stage_parquet
    except ImportError as exc:
        raise StageAccessError("Reading or writing Parquet study tables requires pyarrow in the lab Python environment.") from exc
    return stage_parquet


def is_table(kind, value):
    return ((kind == "features" and "rows" in value)
            or (kind == "fit" and "orders" in value and "training_decision_ids" in value)
            or (kind == "fold" and "tape" in value))


def encode(kind, raw):
    if kind not in ZSTD_KINDS or not MIN_ZSTD_BYTES <= len(raw) <= MAX_ZSTD_BYTES or zstandard is None:
        return raw, {"schema": 1}
    encoded = zstandard.ZstdCompressor(level=1).compress(raw)
    if len(encoded) + 160 >= len(raw):
        return raw, {"schema": 1}
    return encoded, {"schema": 2, "codec": "zstd", "stored_bytes": len(encoded),
                     "stored_sha256": hashlib.sha256(encoded).hexdigest()}


def read_payload(stream, meta, limit):
    size = meta.get("bytes")
    if type(size) is not int or size < 0:
        raise ValueError("Invalid stage byte count")
    if limit is not None and size > limit:
        raise StageAccessError(f"The decoded stage exceeds the {limit:,}-byte evidence limit.")

    version = meta["schema"]
    stored = size if version == 1 else meta.get("stored_bytes")
    available = os.fstat(stream.fileno()).st_size - stream.tell()
    if type(stored) is not int or stored != available or stored < 0:
        raise ValueError("Invalid stored stage size")
    if version == 2 and (meta.get("codec") != "zstd" or meta["kind"] not in ZSTD_KINDS
                         or size > MAX_ZSTD_BYTES or not 0 < stored < size):
        raise ValueError("Invalid compressed stage manifest")
    data = stream.read(stored + 1)
    if len(data) != stored:
        raise ValueError("Incomplete stage")
    if version == 1:
        return data, stored
    if hashlib.sha256(data).hexdigest() != meta.get("stored_sha256"):
        raise ValueError("Invalid compressed stage checksum")
    if zstandard is None:
        raise StageAccessError("Reading this cache object requires the zstandard Python package. "
                               "Use the lab Python environment that wrote the stage.")
    try:
        params = zstandard.get_frame_parameters(data)
        if params.content_size != size or params.window_size > min(MAX_ZSTD_BYTES, limit or MAX_ZSTD_BYTES):
            raise ValueError("Invalid Zstandard frame size")
        raw = zstandard.ZstdDecompressor().decompress(data, max_output_size=size, allow_extra_data=False)
    except zstandard.ZstdError as exc:
        raise ValueError("Invalid Zstandard frame") from exc
    return raw, stored
