"""Register an OHLCV tape in Blackglass from a CSV or Binance spot archives."""

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

import market_archive
from refresh_data import STEPS, refresh_candles


ROOT = Path(__file__).resolve().parent
HOUR = 3600
MAX_ROWS = 1_000_000
MAX_CSV_BYTES = 12 * 1024 * 1024
MAX_DOCUMENT_BYTES = 2 * MAX_CSV_BYTES + 4096
MAX_DOWNLOAD_MONTHS = 24
MAX_ARCHIVE_MONTHS = 96
MAX_BINANCE_FILE_BYTES = 4 * 1024 * 1024
RESERVED_IDS = {"btc-spot-1h", "btc-5m-noise-v1", "btc-5m-clock-v1", "btc-1h-hawkes-github-v1",
                "con", "prn", "aux", "nul", *(f"{port}{i}" for port in ("com", "lpt") for i in range(10))}
FIELDS = market_archive.FIELDS
TIME_HEADERS = {"time", "timestamp", "date", "time_ms", "timestamp_ms"}
REQUIRED_FIELDS = {"id", "instrument", "venue", "base_currency", "quote_currency", "csv"}


def _label(value, name):
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string.")
    value = value.strip()
    if not value or len(value.encode("utf-8")) > 96 or not value.isprintable():
        raise ValueError(f"{name} must contain 1 to 96 bytes of printable text.")
    return value


def _currency(value, name):
    value = _label(value, name).upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,15}", value):
        raise ValueError(f"{name} must be a ticker with at most 16 letters, numbers, dots, hyphens or underscores.")
    return value


def _market_id(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", value)
            or value in RESERVED_IDS):
        raise ValueError("Choose a market ID using lowercase letters, numbers, hyphens or underscores.")
    return value


def _timeframe(value):
    if not isinstance(value, str) or value not in STEPS:
        raise ValueError("Choose a 5m or 1h timeframe.")
    return value


def _close_time(value, millisecond_column, convention, step):
    value = value.strip()
    if re.fullmatch(r"-?[0-9]{1,15}", value):
        timestamp = int(value)
        if millisecond_column or abs(timestamp) >= 100_000_000_000:
            if timestamp % 1000:
                raise ValueError("time is not a whole second.")
            timestamp //= 1000
    elif not millisecond_column:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("use Unix time or an ISO-8601 timestamp with an explicit UTC offset.") from None
        if parsed.utcoffset() is None or parsed.microsecond:
            raise ValueError("use a whole-second timestamp with an explicit UTC offset.")
        try:
            timestamp = int(parsed.timestamp())
        except (OverflowError, OSError, ValueError):
            raise ValueError("time is outside the supported range.") from None
    else:
        raise ValueError("the millisecond time column must contain integers.")
    if timestamp % step or not -62_135_596_800 <= timestamp < 100_000_000_000:
        raise ValueError("time must align to an hourly UTC boundary." if step == HOUR
                         else "time must align to a five-minute UTC boundary.")
    return timestamp + (step if convention == "open" else 0)


def _csv_market(text, source, convention, step):
    if not isinstance(text, str) or not text or len(text.encode("utf-8")) > MAX_CSV_BYTES:
        raise ValueError("Provide a nonempty UTF-8 OHLCV CSV of at most 12 MiB.")
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
    header = [part.strip().lower() for part in next(reader, [])]
    clocks = [field for field in header if field in TIME_HEADERS]
    if len(clocks) != 1 or len(header) != len(set(header)) or any(field not in header for field in FIELDS):
        raise ValueError("CSV needs time, open, high, low, close and volume columns.")
    clock = header.index(clocks[0])
    fields = [header.index(field) for field in FIELDS]
    millisecond_column = clocks[0].endswith("_ms")
    candles = {}
    for row in reader:
        if not row:
            continue
        try:
            if len(row) != len(header):
                raise ValueError("column count differs from the header.")
            timestamp = _close_time(row[clock], millisecond_column, convention, step)
            if timestamp in candles:
                raise ValueError("duplicate candle timestamp.")
            try:
                op, hi, lo, close, volume = values = tuple(float(row[index]) for index in fields)
            except ValueError:
                raise ValueError("OHLCV fields must be numeric. Omit a row to represent a gap.") from None
            if (not all(math.isfinite(value) for value in values)
                    or lo <= 0 or volume < 0 or not lo <= min(op, close) <= max(op, close) <= hi):
                raise ValueError("expected finite prices with low ≤ open and close ≤ high, positive low, and nonnegative volume.")
            candles[timestamp] = values
        except ValueError as exc:
            raise ValueError(f"CSV line {reader.line_num}: {exc}") from None
    if not candles:
        raise ValueError("CSV contains no candles.")
    start, end = min(candles), max(candles)
    rows = (end - start) // step + 1
    if rows > MAX_ROWS:
        raise ValueError("The grid, including gaps, exceeds one million bars.")
    cols = {field: [None] * rows for field in FIELDS}
    for timestamp, values in candles.items():
        index = (timestamp - start) // step
        for field, value in zip(FIELDS, values, strict=True):
            cols[field][index] = value
    return {"source": source, "start": start, "step": step, "columns": cols}, len(candles)


def _file_sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _revision(market):
    return hashlib.sha256(market_archive.json_bytes(market)).hexdigest()


def _existing(directory, manifest):
    """Make a successful import safe to retry without rewriting an existing tape."""
    try:
        saved = json.loads((directory / "manifest.json").read_bytes())
        tape = directory / "market.parquet"
        expected = manifest
        if (isinstance(saved, dict) and "refresh_kind" not in saved and "refresh_origin" not in saved
                and manifest.get("archives") and manifest.get("refresh_origin") == manifest["id"]):
            # Repeated imports may use an existing verified download made in an older version.
            expected = {key: value for key, value in manifest.items() if key not in {"refresh_kind", "refresh_origin"}}
        if (isinstance(saved, dict)
                and {key: value for key, value in saved.items() if key != "parquet_sha256"} == expected
                and saved["parquet_sha256"] == _file_sha256(tape)
                and market_archive.read(tape)[1] == manifest["revision"]):
            return saved
    except (OSError, KeyError, TypeError, ValueError):
        pass
    raise ValueError(f"Market {manifest['id']} already exists. Choose a new ID for a different tape.")


def import_document(document, root=ROOT):
    """Validate a typed CSV upload and atomically publish a local Parquet directory."""
    if (not isinstance(document, dict) or not REQUIRED_FIELDS <= document.keys()
            or document.keys() - REQUIRED_FIELDS - {"timestamp_convention", "timeframe"}):
        raise ValueError("Provide id, instrument, venue, base_currency, quote_currency and csv.")
    dataset_id = _market_id(document["id"])
    instrument = _label(document["instrument"], "Instrument")
    venue = _label(document["venue"], "Venue")
    base = _currency(document["base_currency"], "Base currency")
    quote = _currency(document["quote_currency"], "Quote currency")
    convention = document.get("timestamp_convention", "close")
    if convention not in ("open", "close"):
        raise ValueError("Timestamp convention must be open or close.")
    source = f"{instrument} · {venue} · {base}/{quote} OHLCV"
    step = STEPS[_timeframe(document.get("timeframe", "1h"))]
    market, observed = _csv_market(document["csv"], source, convention, step)
    return _publish_market(root, dataset_id, instrument, venue, base, quote, market, observed)


def _publish_market(root, dataset_id, instrument, venue, base, quote, market, observed,
                    *, archives=None, refresh_origin=None, revision=None):
    rows = len(market["columns"]["close"])
    step = market["step"]
    revision = revision or _revision(market)
    manifest = {
        "schema_version": 1,
        "id": dataset_id,
        "instrument": instrument,
        "venue": venue,
        "base_currency": base,
        "quote_currency": quote,
        "market_type": "spot",
        "step": step,
        "start": market["start"],
        "end": market["start"] + (rows - 1) * step,
        "rows": rows,
        "observed": observed,
        "missing": rows - observed,
        "revision": revision,
    }
    if archives:
        manifest["archives"] = archives
    if refresh_origin:
        manifest["refresh_kind"] = "binance_spot"
        manifest["refresh_origin"] = _market_id(refresh_origin)
    registry = Path(root) / "data" / "markets"
    registry.mkdir(parents=True, exist_ok=True)
    if registry.is_symlink():
        raise ValueError("The market registry must be a local directory.")
    directory = registry / dataset_id
    if directory.is_symlink():
        raise ValueError("The market ID points to a linked directory. Choose a new ID.")
    if directory.exists():
        return _existing(directory, manifest)
    with tempfile.TemporaryDirectory(prefix=".market-import-", dir=registry) as work:
        stage = Path(work) / dataset_id
        tape = market_archive.publish(stage, market, revision, None)
        (stage / ".market-write.lock").unlink()
        complete = {**manifest, "parquet_sha256": _file_sha256(tape)}
        with (stage / "manifest.json").open("xb") as stream:
            stream.write(json.dumps(complete, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        with market_archive._writer(registry):
            if directory.is_symlink():
                raise ValueError("The market ID points to a linked directory. Choose a new ID.")
            if directory.exists():
                return _existing(directory, manifest)
            stage.rename(directory)
    return complete


def _read_limited(stream, limit):
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("The market import payload is too large.")
    return raw.decode("utf-8-sig")


def _pair(base, quote):
    base, quote = _currency(base, "Base currency"), _currency(quote, "Quote currency")
    if base == quote or not re.fullmatch(r"[A-Z0-9]+", base + quote):
        raise ValueError("Choose two different Binance asset symbols using letters and numbers.")
    return base, quote


def _month_ordinal(month):
    if not isinstance(month, str) or not re.fullmatch(r"20[0-9]{2}-(0[1-9]|1[0-2])", month):
        raise ValueError("Use YYYY-MM for each Binance archive month.")
    year, month = map(int, month.split("-"))
    return year * 12 + month - 1


def _month_label(ordinal):
    year, month = divmod(ordinal, 12)
    return f"{year:04d}-{month + 1:02d}"


def _month_start(ordinal):
    year, month = divmod(ordinal, 12)
    return int(datetime(year, month + 1, 1, tzinfo=timezone.utc).timestamp())


def _latest_completed_month(now):
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return current.year * 12 + current.month - 2


def _binance_month(symbol, month_text, timeframe):
    name = f"{symbol}-{timeframe}-{month_text}"
    url = f"https://data.binance.vision/data/spot/monthly/klines/{symbol}/{timeframe}/{name}.zip"
    try:
        with urlopen(url + ".CHECKSUM", timeout=20) as response:
            parts = response.read(1025).decode("ascii").split()
        if len(parts) != 2 or not re.fullmatch(r"[a-f0-9]{64}", parts[0]) or parts[1] != name + ".zip":
            raise ValueError(f"{name} has an invalid checksum file.")
        with urlopen(url, timeout=20) as response:
            raw = response.read(MAX_BINANCE_FILE_BYTES + 1)
    except HTTPError as exc:
        if exc.code == 404:
            raise ValueError(f"Binance has no published complete archive for {symbol} in {month_text}.") from None
        raise ValueError(f"Binance could not serve {symbol} for {month_text} (HTTP {exc.code}).") from None
    except (URLError, TimeoutError):
        raise ValueError(f"Could not reach Binance for {symbol} in {month_text}. Try again when online.") from None
    if len(raw) > MAX_BINANCE_FILE_BYTES or hashlib.sha256(raw).hexdigest() != parts[0]:
        raise ValueError(f"{name} failed ZIP checksum or size validation.")
    ordinal = _month_ordinal(month_text)
    begin = _month_start(ordinal) * 1000
    step = STEPS[timeframe]
    count = (_month_start(ordinal + 1) - _month_start(ordinal)) // step
    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            member = archive.getinfo(name + ".csv")
            if member.file_size > MAX_BINANCE_FILE_BYTES:
                raise ValueError(f"{name} has an oversized candle file.")
            with archive.open(member) as content:
                rows = list(csv.reader(io.TextIOWrapper(content, encoding="utf-8-sig")))
    except (BadZipFile, KeyError):
        raise ValueError(f"{name} does not contain its expected candle file.") from None
    if len(rows) != count:
        raise ValueError(f"{name} has {len(rows)} rows; a complete month requires {count}.")
    csv_output = io.StringIO(newline="")
    writer = csv.writer(csv_output, lineterminator="\n")
    for i, row in enumerate(rows):
        expected = begin + i * step * 1000
        if len(row) != 12 or row[0] not in (str(expected), str(expected * 1000)):
            raise ValueError(f"{name} has an invalid UTC open at row {i+1}.")
        scale = 1 if row[0] == str(expected) else 1000
        if row[6] != str((expected + step * 1000) * scale - 1):
            raise ValueError(f"{name} has an invalid UTC close at row {i+1}.")
        writer.writerow([expected, *row[1:6]])
    return csv_output.getvalue(), {"month":month_text, "file":name + ".zip", "sha256":parts[0]}


def _acquire_binance(root, base, quote, months, timeframe, *, dataset_id=None):
    instrument = f"{base}/{quote}"
    source = f"{instrument} · Binance · {instrument} OHLCV"
    step = STEPS[timeframe]
    receipts = []
    combined = None
    for month in months:
        rows, receipt = _binance_month(base + quote, month, timeframe)
        market, _ = _csv_market("time_ms," + ",".join(FIELDS) + "\n" + rows, source, "open", step)
        rows_before = 0 if combined is None else len(combined["columns"]["close"])
        if combined is None:
            combined = market
        else:
            if market["start"] != combined["start"] + rows_before * step:
                raise ValueError(f"{instrument} data for {month} does not extend the existing tape.")
            for field in FIELDS:
                combined["columns"][field].extend(market["columns"][field])
        receipts.append(receipt)
    if dataset_id is None:
        fingerprint = hashlib.sha256(market_archive.json_bytes(receipts)).hexdigest()[:12]
        pair = f"{base.lower()}-{quote.lower()}"[:20].rstrip("-")
        prefix = pair if timeframe == "1h" else f"{pair}-{timeframe}"
        dataset_id = f"{prefix}-{receipts[-1]['month']}-{fingerprint}"
    return _publish_market(root, _market_id(dataset_id), instrument, "Binance", base, quote,
                           combined, len(combined["columns"]["close"]), archives=receipts,
                           refresh_origin=dataset_id)


def binance_spot(base, quote, months, root=ROOT, dataset_id=None, *, timeframe="1h"):
    """Fetch complete Binance spot months and verify every ZIP before import."""
    base, quote = _pair(base, quote)
    timeframe = _timeframe(timeframe)
    if not 1 <= len(months) <= MAX_DOWNLOAD_MONTHS:
        raise ValueError(f"Choose 1 to {MAX_DOWNLOAD_MONTHS} completed months.")
    periods = sorted(_month_ordinal(month) for month in months)
    if periods != list(range(periods[0], periods[-1]+1)):
        raise ValueError("Choose consecutive months for one Binance tape.")
    if periods[-1] > _latest_completed_month(None):
        raise ValueError("Choose completed UTC months only.")
    months = [_month_label(period) for period in periods]
    pair = f"{base.lower()}-{quote.lower()}"
    prefix = pair if timeframe == "1h" else f"{pair}-{timeframe}"
    return _acquire_binance(root, base, quote, months, timeframe,
                            dataset_id=dataset_id or f"{prefix}-{months[0]}")


def download_document(document, root=ROOT, *, now=None):
    required = {"base_currency", "quote_currency", "first_month"}
    if (not isinstance(document, dict) or not required <= document.keys()
            or document.keys() - required - {"last_month", "timeframe"}):
        raise ValueError("Provide both asset symbols and the first, optionally last, archive month.")
    base, quote = _pair(document["base_currency"], document["quote_currency"])
    timeframe = _timeframe(document.get("timeframe", "1h"))
    first = _month_ordinal(document["first_month"])
    last = _month_ordinal(document.get("last_month", document["first_month"]))
    if not 1 <= last - first + 1 <= MAX_DOWNLOAD_MONTHS:
        raise ValueError(f"Choose up to {MAX_DOWNLOAD_MONTHS} consecutive months in order.")
    if last > _latest_completed_month(now):
        raise ValueError("Choose completed UTC months only.")
    return _acquire_binance(root, base, quote, [_month_label(month) for month in range(first, last + 1)], timeframe)


def _registered_binance(root, dataset_id):
    registry = Path(root) / "data" / "markets"
    directory = registry / dataset_id
    file = directory / "manifest.json"
    tape = directory / "market.parquet"
    if any(path.is_symlink() for path in (registry, directory, file, tape)) or not file.is_file() or not tape.is_file():
        raise ValueError("Select an installed Binance spot tape to refresh.")
    if file.stat().st_size > 16_384:
        raise ValueError("The installed market manifest is too large.")
    manifest = json.loads(file.read_bytes())
    by_step = {step: timeframe for timeframe, step in STEPS.items()}
    if (not isinstance(manifest, dict) or manifest.get("id") != dataset_id
            or manifest.get("schema_version") != 1 or manifest.get("venue") != "Binance"
            or manifest.get("market_type") != "spot" or type(manifest.get("step")) is not int
            or manifest["step"] not in by_step or manifest.get("refresh_kind") not in (None, "binance_spot")
            or not isinstance(manifest.get("archives"), list) or not 1 <= len(manifest["archives"]) <= MAX_ARCHIVE_MONTHS):
        raise ValueError("Refresh requires a Binance tape with verified monthly archive receipts.")
    if "refresh_kind" in manifest:
        _market_id(manifest.get("refresh_origin"))
    elif "refresh_origin" in manifest:
        raise ValueError("The installed tape has invalid refresh provenance.")
    step = manifest["step"]
    timeframe = by_step[step]
    base, quote = _pair(manifest.get("base_currency"), manifest.get("quote_currency"))
    periods = []
    for receipt in manifest["archives"]:
        if not isinstance(receipt, dict) or set(receipt) != {"month", "file", "sha256"}:
            raise ValueError("The installed tape has an invalid archive receipt.")
        month = _month_ordinal(receipt["month"])
        if (receipt["file"] != f"{base}{quote}-{timeframe}-{receipt['month']}.zip"
                or not isinstance(receipt["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", receipt["sha256"])):
            raise ValueError("The installed tape has an invalid archive receipt.")
        periods.append(month)
    if periods != list(range(periods[0], periods[-1]+1)) or manifest.get("parquet_sha256") != _file_sha256(tape):
        raise ValueError("The installed tape and its archive receipts could not be verified.")
    market, revision = market_archive.read(tape)
    columns = market["columns"]
    count = len(columns["close"])
    missing = columns["close"].count(None)
    start = _month_start(periods[0]) + step
    end = start + (count - 1) * step
    archived = (_month_start(periods[-1] + 1) - start) // step + 1
    instrument = f"{base}/{quote}"
    if (manifest.get("revision") != revision
            or revision != _revision(market) or market["step"] != step
            or manifest.get("start") != start or manifest.get("end") != end
            or manifest.get("base_currency") != base or manifest.get("quote_currency") != quote
            or manifest.get("instrument") != instrument or market["start"] != start
            or market["source"] != f"{instrument} · Binance · {instrument} OHLCV"
            or manifest.get("rows") != count or manifest.get("observed") != count - missing
            or manifest.get("missing") != missing or count < archived
            or "refresh_kind" not in manifest and count != archived
            or any(value is None for value in columns["close"][:archived])
            or any((value is None) != (close is None)
                   for col in columns.values() for value, close in zip(col, columns["close"], strict=True))):
        raise ValueError("Installed data and archive coverage disagree.")
    return manifest, market, base, quote, timeframe


def _snapshot_prefix(base, quote, origin):
    pair = f"{base.lower()}-{quote.lower()}"[:7].rstrip("-")
    lineage = hashlib.sha256(origin.encode("ascii")).hexdigest()[:8]
    return f"{pair}-{lineage}-"


def _snapshot_rank(end, observed):
    # Fixed widths keep archive end and observed count ordered by directory name.
    return f"{end:010x}-{observed:05x}-"


def _recover_snapshot(root, installed, origin):
    manifest, market, base, quote, timeframe = installed
    prefix = _snapshot_prefix(base, quote, origin)
    rank = _snapshot_rank(manifest["end"], manifest["observed"])
    registry = Path(root) / "data" / "markets"
    candidates = []
    with os.scandir(registry) as entries:
        for entry in entries:
            name = entry.name
            if not name.startswith(prefix) or not re.fullmatch(r"[a-f0-9]{10}-[a-f0-9]{5}-[a-f0-9]{14}", name[len(prefix):]):
                continue
            if name[len(prefix):len(prefix) + len(rank)] > rank and entry.is_dir(follow_symlinks=False):
                candidates.append(name)
    for candidate in sorted(candidates, reverse=True)[:4]:
        try:
            snapshot = _registered_binance(root, candidate)
        except (OSError, ValueError, TypeError, KeyError):
            continue
        newer, data, candidate_base, candidate_quote, candidate_timeframe = snapshot
        candidate_rank = _snapshot_rank(newer["end"], newer["observed"])
        if (candidate == prefix + candidate_rank + newer["revision"][:14]
                and candidate_base == base and candidate_quote == quote and candidate_timeframe == timeframe
                and newer.get("refresh_origin") == origin and newer["start"] == manifest["start"]
                and newer["rows"] >= manifest["rows"] and newer["observed"] > manifest["observed"]
                and newer["archives"] == manifest["archives"]
                and all(previous is None or previous == current for field in FIELDS
                        for previous, current in zip(market["columns"][field], data["columns"][field]))):
            return snapshot
    return installed


def refresh_document(document, root=ROOT):
    if not isinstance(document, dict) or set(document) != {"dataset_id"}:
        raise ValueError("Provide the installed dataset_id to refresh.")
    dataset_id = _market_id(document["dataset_id"])
    installed = _registered_binance(root, dataset_id)
    origin = installed[0].get("refresh_origin", dataset_id)
    manifest, market, base, quote, timeframe = _recover_snapshot(root, installed, origin)
    result = refresh_candles(market, base + quote, timeframe)
    updated = manifest
    if result["added"]:
        revision = _revision(market)
        observed = manifest["observed"] + result["added"]
        successor = _snapshot_prefix(base, quote, origin) + _snapshot_rank(result["last"], observed) + revision[:14]
        updated = _publish_market(root, _market_id(successor), manifest["instrument"], "Binance", base, quote,
                                  market, observed, archives=manifest["archives"], refresh_origin=origin,
                                  revision=revision)
    return {"dataset":updated, "changed":updated["id"] != dataset_id, "previous_id":dataset_id,
            "latest_closed":result["latest_closed"], "added":result["added"], "remaining":result["remaining"],
            "more_available":result["more_available"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    local = commands.add_parser("import", help="Import a CSV file")
    local.add_argument("file", type=Path)
    local.add_argument("--id", required=True, help="Local tape ID, e.g. eth-usdt")
    local.add_argument("--instrument", required=True, help="Display name, e.g. ETH/USDT")
    local.add_argument("--venue", required=True, help="Data venue or source label")
    local.add_argument("--base", required=True, dest="base_currency", help="Base asset ticker")
    local.add_argument("--quote", required=True, dest="quote_currency", help="Quote currency ticker")
    local.add_argument("--timestamp-convention", choices=("open", "close"), default="close",
                       help="Time column indicates candle open or close (default: close)")
    local.add_argument("--timeframe", choices=STEPS, default="1h")
    local.add_argument("--root", type=Path, default=ROOT)
    binance = commands.add_parser("binance-spot", help="Fetch and verify public Binance spot archives")
    binance.add_argument("--base", required=True)
    binance.add_argument("--quote", required=True)
    binance.add_argument("--month", action="append", required=True, help="YYYY-MM, repeat for consecutive months")
    binance.add_argument("--timeframe", choices=STEPS, default="1h")
    binance.add_argument("--id", help="New local tape ID")
    binance.add_argument("--root", type=Path, default=ROOT)
    web = {"web-import": import_document, "web-download": download_document, "web-refresh": refresh_document}
    for command in web:
        commands.add_parser(command).add_argument("--root", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "binance-spot":
            print(json.dumps(binance_spot(args.base, args.quote, args.month, args.root, args.id,
                                         timeframe=args.timeframe)))
            return 0
        if args.command in web:
            limit = MAX_DOCUMENT_BYTES if args.command == "web-import" else 262_144
            document = json.loads(_read_limited(sys.stdin.buffer, limit))
            print(json.dumps(web[args.command](document, args.root)))
            return 0
        document = {key: getattr(args, key) for key in (REQUIRED_FIELDS - {"csv"}) | {"timestamp_convention", "timeframe"}}
        with args.file.open("rb") as stream:
            document["csv"] = _read_limited(stream, MAX_CSV_BYTES)
        print(json.dumps(import_document(document, args.root)))
    except (OSError, RuntimeError) as exc:
        message = "Could not publish the market tape. Check local storage and Python setup."
        print(json.dumps({"error": message if args.command in web else str(exc)}))
        return 2
    except (ValueError, csv.Error, KeyError, BadZipFile) as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
