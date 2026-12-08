"""Verify the local market import contract and immutable Parquet publication."""

import calendar
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZIP_DEFLATED, ZipFile

import market_archive
import market_import
import refresh_data
from market_import import import_document


ROOT = Path(__file__).resolve().parents[1]
CSV = """time,open,high,low,close,volume
2024-01-01T02:00:00Z,105,110,101,108,23
2024-01-01T01:00:00+01:00,100,106,98,105,20
"""
DOC = {"id": "eth-usdt", "instrument": "ETH/USDT", "venue": "Synthetic test",
       "base_currency": "ETH", "quote_currency": "USDT", "csv": CSV}


def binance_fixture(symbol, month, timeframe="1h"):
    """Provide one contiguous official-format archive and its checksum."""
    year, number = map(int, month.split("-"))
    begin = int(datetime(year, number, 1, tzinfo=timezone.utc).timestamp())
    scale = 1000 if year < 2025 else 1_000_000
    price = 100 + number
    step = refresh_data.STEPS[timeframe]
    count = calendar.monthrange(year, number)[1] * 86400 // step
    name = f"{symbol}-{timeframe}-{month}"
    data = BytesIO()
    lines = (f"{(begin + i * step) * scale},{price},{price+2},{price-1},{price+1},20,"
             f"{(begin + (i+1) * step) * scale - 1},2100,10,10,1050,0\n"
             for i in range(count))
    with ZipFile(data, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr(name + ".csv", "".join(lines))
    raw = data.getvalue()
    checksum = f"{hashlib.sha256(raw).hexdigest()}  {name}.zip\n".encode()
    return {name + ".zip": raw, name + ".zip.CHECKSUM": checksum}


class FixtureBinance:
    def __init__(self, symbol, *months, timeframe="1h"):
        self.files = {}
        self.calls = []
        for month in months:
            self.files.update(binance_fixture(symbol, month, timeframe))

    def __call__(self, url, *, timeout):
        self.calls.append(url)
        name = url.rsplit("/", 1)[-1]
        if name not in self.files:
            raise HTTPError(url, 404, "Fixture month is unavailable", None, None)
        return BytesIO(self.files[name])


class FixtureRest:
    def __init__(self, end, bars, step=3600, *, clock_offset=0):
        self.end = end
        self.bars = bars
        self.step = step
        self.clock_offset = clock_offset
        self.calls = []

    def __call__(self, host, path, params=None):
        self.calls.append((path, params))
        if path == "time":
            return {"serverTime": self.end * 1000 + self.clock_offset}
        assert path == "klines"
        assert refresh_data.STEPS[params["interval"]] == self.step
        return [self.row(close, price) for close, price in sorted(self.bars.items())
                if params["startTime"] <= (close - self.step) * 1000 <= params["endTime"]]

    def row(self, close, price):
        return [(close - self.step) * 1000, str(price), str(price + 1), str(price - 1), str(price),
                "20", close * 1000 - 1, "1000", 10, "10", "500", "0"]

    def ranges(self):
        return [(params["startTime"], params["endTime"], params["limit"])
                for path, params in self.calls if path == "klines"]


class MarketImport(unittest.TestCase):
    def test_explicit_clock_and_missing_bars_round_trip(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            manifest = import_document({**DOC, "timestamp_convention": "open"}, root)
            self.assertEqual((manifest["start"], manifest["end"]), (1704070800, 1704078000))
            self.assertEqual((manifest["rows"], manifest["observed"], manifest["missing"]), (3, 2, 1))
            directory = root / "data" / "markets" / "eth-usdt"
            self.assertEqual(json.loads((directory / "manifest.json").read_text(encoding="utf-8")), manifest)
            tape = directory / "market.parquet"
            self.assertEqual(sorted(path.name for path in directory.iterdir()), ["manifest.json", "market.parquet"])
            self.assertEqual(hashlib.sha256(tape.read_bytes()).hexdigest(), manifest["parquet_sha256"])
            market, revision = market_archive.read(tape)
            self.assertEqual(revision, manifest["revision"])
            self.assertEqual(market["columns"]["close"], [105, None, 108])
            self.assertEqual(market["columns"]["volume"], [20, None, 23])

    def test_identical_retry_and_changed_input_do_not_write(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            prior = import_document(DOC, root)
            tape = root / "data" / "markets" / "eth-usdt" / "market.parquet"
            before = tape.stat().st_mtime_ns
            self.assertEqual(import_document(DOC, root), prior)
            with self.assertRaisesRegex(ValueError, "already exists"):
                import_document({**DOC, "csv": CSV.replace("108,23", "109,23")}, root)
            self.assertEqual(tape.stat().st_mtime_ns, before)

    def test_invalid_upload_creates_no_market(self):
        failures = (
            ({**DOC, "id": "../escape"}, "market ID"),
            ({**DOC, "id": "btc-spot-1h"}, "market ID"),
            ({**DOC, "id": "nul"}, "market ID"),
            ({**DOC, "venue": "Injected\nvenue"}, "printable"),
            ({**DOC, "path": "another.csv"}, "Provide id"),
            ({**DOC, "csv": CSV.replace("T02:00:00Z", "T02:00:01Z")}, "hourly UTC"),
            ({**DOC, "csv": CSV.replace("T02:00:00Z", "T02:00:00")}, "explicit UTC offset"),
            ({**DOC, "csv": CSV.replace("T02:00:00Z", "T00:00:00Z")}, "duplicate"),
            ({**DOC, "csv": CSV.replace("108,23", "120,23")}, "finite prices"),
            ({**DOC, "csv": CSV.replace("108,23", "NaN,23")}, "finite prices"),
            ({**DOC, "csv": CSV.replace("108,23", "108,-1")}, "nonnegative volume"),
        )
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            for document, message in failures:
                with self.subTest(message=message):
                    with self.assertRaisesRegex(ValueError, message):
                        import_document(document, root)
            self.assertFalse((root / "data").exists())

    def test_failed_stage_never_makes_the_market_visible(self):
        with tempfile.TemporaryDirectory() as work, patch.object(
            market_archive, "publish", side_effect=OSError("test write failure")
        ):
            root = Path(work)
            with self.assertRaisesRegex(OSError, "test write failure"):
                import_document(DOC, root)
            self.assertEqual(list((root / "data" / "markets").iterdir()), [])

    def test_web_protocol_accepts_epoch_milliseconds(self):
        with tempfile.TemporaryDirectory() as work:
            csv = "time_ms,open,high,low,close,volume\n1704067200000,1,2,1,2,0\n"
            run = subprocess.run(
                [sys.executable, "-B", ROOT / "market_import.py", "web-import", "--root", work],
                input=json.dumps({**DOC, "csv": csv}).encode(), capture_output=True, timeout=30,
            )
            self.assertEqual(run.returncode, 0, run.stderr.decode())
            output = json.loads(run.stdout)
            self.assertEqual((output["observed"], output["start"]), (1, 1704067200))

    def test_binance_refresh_fetches_only_closed_tail_and_missing_ranges_and_keeps_old_pin(self):
        now = datetime(2025, 3, 10, tzinfo=timezone.utc)
        provider = FixtureBinance("LTCUSDT", "2025-01")
        with tempfile.TemporaryDirectory() as work, patch.object(market_import, "urlopen", provider):
            root = Path(work)
            original = market_import.download_document({
                "base_currency": "LTC", "quote_currency": "USDT", "first_month": "2025-01",
            }, root, now=now)
            self.assertEqual([Path(url).name for url in provider.calls],
                             ["LTCUSDT-1h-2025-01.zip.CHECKSUM", "LTCUSDT-1h-2025-01.zip"])
            directory = root / "data" / "markets"
            original_path = directory / original["id"] / "manifest.json"
            original_path.write_text(json.dumps({key: value for key, value in original.items()
                                                 if key not in {"refresh_kind", "refresh_origin"}}), encoding="utf-8")
            original_files = {p.name: p.read_bytes() for p in (directory / original["id"]).iterdir()}
            provider.calls.clear()
            end = original["end"]
            rest = FixtureRest(end + 3 * 3600, {end + 3600: 103, end + 3 * 3600: 105},
                               clock_offset=3599999)
            with patch.object(refresh_data, "get", rest):
                refreshed = market_import.refresh_document({"dataset_id": original["id"]}, root)
            newer = refreshed["dataset"]
            self.assertTrue(refreshed["changed"])
            self.assertEqual(refreshed["previous_id"], original["id"])
            self.assertNotEqual(newer["id"], original["id"])
            self.assertNotEqual(newer["revision"], original["revision"])
            self.assertEqual(rest.ranges(), [(end * 1000, (end + 3 * 3600) * 1000 - 1, 3)])
            self.assertEqual(provider.calls, [])
            self.assertEqual(newer["archives"], original["archives"])
            self.assertEqual(newer["refresh_origin"], original["id"])
            self.assertEqual(refreshed["latest_closed"], end + 3 * 3600)
            self.assertEqual((refreshed["added"], refreshed["remaining"], refreshed["more_available"]), (2, 1, False))
            self.assertEqual((newer["start"], newer["rows"], newer["missing"]), (original["start"], 31 * 24 + 3, 1))
            self.assertEqual({p.name: p.read_bytes() for p in (directory / original["id"]).iterdir()}, original_files)
            tape, revision = market_archive.read(directory / newer["id"] / "market.parquet")
            self.assertEqual(revision, newer["revision"])
            self.assertEqual(tape["columns"]["close"], [102.0] * (31 * 24) + [103.0, None, 105.0])

            rest = FixtureRest(end + 4 * 3600, {end + 2 * 3600: 104, end + 4 * 3600: 106})
            with patch.object(refresh_data, "get", rest):
                # Retry from the stale ID as if the first response was interrupted after publication.
                complete = market_import.refresh_document({"dataset_id": original["id"]}, root)
                self.assertEqual(rest.ranges(), [
                    ((end + 3 * 3600) * 1000, (end + 4 * 3600) * 1000 - 1, 1),
                    ((end + 3600) * 1000, (end + 2 * 3600) * 1000 - 1, 1),
                ])
                rest.calls.clear()
                current = market_import.refresh_document({"dataset_id": complete["dataset"]["id"]}, root)
            self.assertEqual((complete["added"], complete["remaining"]), (2, 0))
            final_tape = directory / complete["dataset"]["id"] / "market.parquet"
            self.assertEqual(market_archive.read(final_tape)[0]["columns"]["close"][-4:], [103.0, 104.0, 105.0, 106.0])
            self.assertFalse(current["changed"])
            self.assertEqual(current["dataset"]["id"], complete["dataset"]["id"])
            self.assertEqual(rest.calls, [("time", None)])

    def test_binance_rejects_unfinished_month_and_bad_checksum(self):
        now = datetime(2025, 3, 10, tzinfo=timezone.utc)
        provider = FixtureBinance("LTCUSDT", "2025-01", "2025-02")
        with tempfile.TemporaryDirectory() as work, patch.object(market_import, "urlopen", provider):
            root = Path(work)
            document = {"base_currency": "LTC", "quote_currency": "USDT", "first_month": "2025-01"}
            with self.assertRaisesRegex(ValueError, "complete"):
                market_import.download_document({**document, "last_month": "2025-03"}, root, now=now)
            self.assertEqual(provider.calls, [])
            original = market_import.download_document(document, root, now=now)
            directory = root / "data" / "markets"
            tape = directory / original["id"] / "market.parquet"
            provider.files["LTCUSDT-1h-2025-02.zip"] += b"corrupted"
            with self.assertRaisesRegex(ValueError, "checksum"):
                market_import.download_document({**document, "last_month": "2025-02"}, root, now=now)
            self.assertEqual(sorted(p.name for p in directory.iterdir() if p.is_dir()), [original["id"]])
            self.assertEqual(hashlib.sha256(tape.read_bytes()).hexdigest(), original["parquet_sha256"])

    def test_five_minute_download_and_refresh_excludes_current_candle_and_preserves_invalid_response(self):
        now = datetime(2025, 3, 10, tzinfo=timezone.utc)
        provider = FixtureBinance("SOLUSDT", "2025-02", timeframe="5m")
        with tempfile.TemporaryDirectory() as work, patch.object(market_import, "urlopen", provider):
            root = Path(work)
            original = market_import.download_document({
                "base_currency": "SOL", "quote_currency": "USDT", "first_month": "2025-02", "timeframe": "5m",
            }, root, now=now)
            self.assertEqual((original["observed"], original["step"]), (28 * 24 * 12, 300))
            directory = root / "data" / "markets"
            end = original["end"]
            rest = FixtureRest(end + 300, {end + 300: 130}, step=300, clock_offset=299999)
            call_rest = rest.__call__

            def unclosed(host, path, params=None):
                return call_rest(host, path, params) if path == "time" else [rest.row(end + 600, 131)]

            with patch.object(refresh_data, "get", unclosed):
                with self.assertRaisesRegex(ValueError, "unclosed candle"):
                    market_import.refresh_document({"dataset_id": original["id"]}, root)
            self.assertEqual([p.name for p in directory.iterdir() if p.is_dir()], [original["id"]])
            with patch.object(refresh_data, "get", rest):
                result = market_import.refresh_document({"dataset_id": original["id"]}, root)
            self.assertEqual(rest.ranges(), [(end * 1000, (end + 300) * 1000 - 1, 1)])
            self.assertEqual((result["latest_closed"], result["added"], result["remaining"]), (end + 300, 1, 0))
            self.assertEqual(result["dataset"]["step"], 300)

    def test_bounded_catchup_and_provider_gaps_have_distinct_status(self):
        seed = 1704067200
        market = {"source":"Live test", "start":seed, "step":3600,
                  "columns":{field:[100.0] for field in market_archive.FIELDS}}
        bars = {seed + i * 3600:100 + i for i in range(1, 7)}
        rest = FixtureRest(seed + 6 * 3600, bars)
        with (patch.object(refresh_data, "get", rest), patch.object(refresh_data, "PAGE_SIZE", 2),
              patch.object(refresh_data, "MAX_PAGES", 2)):
            result = refresh_data.refresh_candles(market, "BTCUSDT", "1h")
        self.assertEqual((result["added"], result["remaining"], result["more_available"]), (4, 2, True))
        self.assertEqual(market["columns"]["close"], [100, 101, 102, None, None, 105, 106])
        unavailable = FixtureRest(seed + 6 * 3600, {})
        with patch.object(refresh_data, "get", unavailable):
            result = refresh_data.refresh_candles(market, "BTCUSDT", "1h")
        self.assertEqual(unavailable.ranges(), [((seed + 2 * 3600) * 1000, (seed + 4 * 3600) * 1000 - 1, 2)])
        self.assertEqual((result["added"], result["remaining"], result["more_available"]), (0, 2, False))

    def test_fragmented_gaps_rotate_without_starving_recent_closed_candles(self):
        seed, step = 1704067200, 3600
        history = [100.0 if i % 2 == 0 else None for i in range(13)]
        market = {"source":"Live test", "start":seed, "step":step,
                  "columns":{field:history.copy() for field in market_archive.FIELDS}}
        requested = set()
        with patch.object(refresh_data, "MAX_PAGES", 3):
            for i in range(13, 19):
                cutoff = seed + i * step
                rest = FixtureRest(cutoff, {cutoff:110})
                with patch.object(refresh_data, "get", rest):
                    report = refresh_data.refresh_candles(market, "BTCUSDT", "1h")
                ranges = rest.ranges()
                self.assertEqual(ranges[0], ((cutoff - step) * 1000, cutoff * 1000 - 1, 1))
                self.assertEqual((report["added"], report["remaining"], report["more_available"]), (1, 6, True))
                requested.update((end + 1) // 1000 for _, end, _ in ranges[1:])
        self.assertEqual(requested, {seed + i * step for i in range(1, 13, 2)})
        self.assertEqual(market["columns"]["close"][:len(history)], history)


if __name__ == "__main__":
    unittest.main()
