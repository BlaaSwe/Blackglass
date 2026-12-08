import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import backtest_spot as spot
import backtest_sweep as grid
from backtest_store import publish, reopen
from test_backtest_workspace import FixtureClient


class RegisteredFixture(FixtureClient):
    def __init__(self, step=3600):
        super().__init__(step)
        self.graph["dataset_id"] = "eth-eur"
        self.graph["outputs"][1]["unit"] = self.desc["avg"]["unit"] = "EUR"
        self.meta = {**super().call("/api/dataset"), "id":"eth-eur", "instrument":"ETH/EUR", "venue":"fixture",
                     "base_currency":"ETH", "quote_currency":"EUR", "market_type":"spot", "revision":"a"*64,
                     "parquet_sha256":"b"*64, "rows":self.count, "observed":self.count, "missing":0}
        self.window = {field:self.meta[field] for field in ("start", "end", "step", "revision")}
        self.bindings = {"btc-spot-1h":"d"*64}
        self.rebound = False

    def call(self, path, body=None):
        if path == "/api/datasets/eth-eur":
            return self.meta.copy()
        if path == "/api/health":
            return {"engine_sha256":"c"*64}
        if path == "/api/dataset":
            raise AssertionError("Registered execution must not read the default BTC tape")
        graph = {**body["graph"], "market_window":self.window, "market_bindings":self.bindings}
        if path == "/api/validate":
            digest = hashlib.sha256(json.dumps(graph, sort_keys=True).encode()).hexdigest()
            return {**super().call(path, body), "market_window":self.window, "market_bindings":self.bindings,
                    "graph_hash":digest}
        self.assert_registered_preview(body)
        result = super().call(path, body)
        if self.rebound:
            graph["market_bindings"] = {"btc-spot-1h":"e"*64}
        return {**result, "graph":graph, "dataset_revision":self.meta["revision"], "dataset":self.meta.copy()}

    def assert_registered_preview(self, body):
        if body["expected_dataset_revision"] != self.meta["revision"] or body["graph"]["dataset_id"] != "eth-eur":
            raise AssertionError("Preview was not pinned to the registered execution tape")


class RegisteredSpot(unittest.TestCase):
    def test_registered_five_minute_replay_uses_next_open_on_its_own_grid(self):
        fixture = RegisteredFixture(step=300)
        result = spot.run_backtest(fixture, fixture.graph, {})
        self.assertEqual(result["step_ms"], 300_000)
        self.assertEqual(len(result["bars"]), 288)
        self.assertEqual(result["market"]["step"], 300)
        first = result["trades"][0]
        self.assertEqual(first["source_bar_ms"], fixture.start)
        self.assertEqual(first["decision_ms"], fixture.start+300_000)
        self.assertEqual(first["entry_ms"], fixture.start+300_000)
        self.assertEqual(first["exit_bar_ms"], fixture.start+600_000)
        pins = grid.current_pins(fixture, fixture.graph, fixture.meta)
        grid.pin_graph(fixture, fixture.graph, pins)
        grid.verify_trial(result, pins, pins["graph_hash"])

    def test_graph_replay_preserves_quote_revision_and_market_bindings_when_saved(self):
        fixture = RegisteredFixture()
        result = spot.run_backtest(fixture, fixture.graph, {})
        self.assertEqual(result["instrument"], "LOCAL:SPOT:eth-eur")
        self.assertEqual(result["market"]["display_instrument"], "ETH/EUR")
        self.assertEqual(result["market"]["parquet_sha256"], fixture.meta["parquet_sha256"])
        self.assertEqual(result["graph"]["market_bindings"], fixture.bindings)
        self.assertEqual(result["graph"]["market_window"], fixture.window)
        self.assertEqual([x["unit"] for x in result["price_series"]], ["EUR"])
        self.assertEqual(result["trades"][0]["entry_ms"], fixture.start + spot.HOUR)
        self.assertEqual(result["summary"]["funding"], 0)
        self.assertEqual(result["summary"]["short_count"], 0)
        pins = grid.current_pins(fixture, fixture.graph, fixture.meta)
        grid.pin_graph(fixture, fixture.graph, pins)
        grid.verify_trial(result, pins, pins["graph_hash"])
        with tempfile.TemporaryDirectory() as work:
            home = Path(work)
            saved = publish(home, fixture.graph, result)
            self.assertEqual(reopen(home, saved["id"]), saved)

    def test_registered_spot_rejects_gaps_stale_bindings_and_other_tapes(self):
        fixture = RegisteredFixture()
        fixture.rebound = True
        with self.assertRaisesRegex(ValueError, "pinned market changed"):
            spot.run_backtest(fixture, fixture.graph, {})
        fixture.rebound = False
        for field in fixture.fields.values():
            field[4] = None
        with self.assertRaisesRegex(ValueError, "missing at 2024-06-01 04:00 UTC"):
            spot.run_backtest(fixture, fixture.graph, {})
        fixture.meta["market_type"] = "perpetual"
        with self.assertRaisesRegex(ValueError, "not a verified registered cash-spot tape"):
            spot.run_backtest(fixture, fixture.graph, {})
        for invalid in ("../eth-eur", "BTC/USDT", "btc-5m-noise-v1", False):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "cash-spot tape"):
                spot.run_backtest(fixture, {**fixture.graph,"dataset_id":invalid}, {})
