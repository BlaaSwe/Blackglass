"""Verify optional graph exits and trailing price levels on synthetic perpetual bars."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backtest_store import publish, reopen
import backtest_workspace as replay
from intraday_market import Bar, STEP, utc
from intraday_replay import simulate


def graph():
    return {
        "name": "Perpetual replay fixture",
        "dataset_id": "btc-5m-noise-v1",
        "outputs": [{"node": key} for key in ("entry", "exit", "level")],
    }


def run(prices, signals, *, initial=5, levels=None, exits=None, funding=None):
    bars = [Bar(i * STEP, *ohlc) for i, ohlc in enumerate(prices)]
    outputs = {
        "always_rolling": signals,
        "initial_stop": [initial] * len(bars),
        "trail_stop": levels,
        "exit_signal": exits,
    }
    trace = {"stops": [], "signals": []}
    _, trades = simulate(bars, funding or {}, 0, len(bars), "always-rolling", 0., 0.,
                         outputs, initial_cash=1000, trace=trace, trail_mode="price")
    return trades, trace


class PerpetualGraphControls(unittest.TestCase):
    def test_graph_exit_fills_at_next_open_and_keeps_boundary_funding(self):
        prices = [(100, 100, 100, 100)] * 6
        prices[1] = (100, 106, 98, 102)
        prices[2] = (103, 105, 101, 104)
        trades, trace = run(
            prices, [1, -1, 1, 0, 0, 0], exits=[0, 1, 1, None, -1, 0], funding={2 * STEP: (.001, 100)},
        )
        trade, = trades
        self.assertEqual((trade["entry_ms"], trade["exit_ms"], trade["exit_reference"], trade["reason"]),
                         (STEP, 2 * STEP, 103, "graph exit"))
        self.assertTrue(trade["exit_time_exact"])
        self.assertAlmostEqual(trade["funding"], -1.)
        self.assertEqual([s["status"] for s in trace["signals"]], ["entered", "exited", "exit_requested_flat"])
        exit_event = trace["signals"][1]
        self.assertEqual((exit_event["decision_ms"], exit_event["label"], exit_event["exit_label"], exit_event["trade_id"]),
                         (trade["exit_ms"], -1, 1, trade["id"]))

    def test_existing_gap_protection_and_fold_close_precede_graph_exit(self):
        prices = [(100, 100, 100, 100), (100, 101, 99, 100), (94, 97, 90, 95)]
        for pad, expected_reason, expected_status in [(1, "stop", "stopped_at_open"), (0, "fold end", "exit_superseded")]:
            with self.subTest(pad=pad):
                trades, trace = run(
                    prices + [(100, 100, 100, 100)] * pad, [1, 0, 0] + [0] * pad, exits=[0, 1, 0] + [0] * pad,
                )
                trade, = trades
                self.assertEqual((trade["exit_ms"], trade["exit_reference"], trade["reason"]),
                                 (2 * STEP, 94, expected_reason))
                self.assertEqual(trace["signals"][1]["status"], expected_status)

    def test_trailing_price_levels_activate_next_bar_and_never_loosen(self):
        scenarios = [
            (1, 101, 99, [(100, 103, 97, 102), (103, 104, 102, 103), (103, 104, 102, 103), (102, 104, 100, 103)]),
            (-1, 99, 101, [(100, 103, 97, 98), (97, 98, 96, 97), (97, 98, 96, 97), (98, 100, 96, 97)]),
        ]
        for side, level, loosened, active in scenarios:
            with self.subTest(side=side):
                bounds = [(100, 100, 100, 100)]
                trades, trace = run(bounds + active + bounds,
                                    [side, 0, 0, 0, 0, 0], levels=[None, level, loosened, None, None, None])
                trade, = trades
                self.assertEqual((trade["exit_bar_ms"], trade["exit_reference"], trade["exit_time_exact"]),
                                 (4 * STEP, level, False))
                self.assertEqual([(t, price) for t, price, _ in trace["stops"]],
                                 [(STEP, 100 - 5 * side)] + [(i * STEP, level) for i in (2, 3, 4)])

    def test_settings_omit_legacy_defaults_and_validate_new_inputs(self):
        g = graph()
        baseline = replay.settings_for(g, {})
        self.assertEqual(baseline, replay.settings_for(g, {"exit_signal": None, "trail_mode": "distance"}))
        self.assertEqual(baseline, replay.settings_for(g, {"trail_mode": "price"}))
        settings = replay.settings_for(g, {
            "exit_signal": "exit", "trail_stop": "level", "trail_mode": "price", "trail_mult": 5.,
        })
        self.assertEqual((settings["exit_signal"], settings["trail_mode"], settings["trail_mult"]), ("exit", "price", 1.))
        for invalid in [{"exit_signal": "unknown"}, {"trail_mode": "literal"}]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                replay.settings_for(g, invalid)
        with self.assertRaisesRegex(ValueError, "active graph trailing price"):
            run([(100, 100, 100, 100)] * 4, [1, 0, 0, 0], levels=[None, 0, None, None])

    def test_selected_exit_uses_classes_and_both_outputs_must_be_causal(self):
        start = utc("2024-06-01")
        n = 86400000 // STEP
        bars = [(100, 100, 100, 100)] * n
        bars[1] = (100, 103, 97, 102)
        bars[2] = (103, 105, 102, 104)
        cols = dict(zip(("open", "high", "low", "close"), map(list, zip(*bars))))
        cols["volume"] = [1] * n
        first = (start + STEP) // 1000
        data = {"start": first, "step": STEP // 1000, "source": {"sources": []}, "columns": cols}
        raw = json.dumps(data).encode()
        revision = hashlib.sha256(raw).hexdigest()

        class Fixture:
            oracle = None

            def call(self, path, body=None):
                if path == "/api/datasets/btc-5m-noise-v1":
                    return {"revision": revision}
                outputs = [{**o, "lookahead": 0, "decision_lookahead": int(o["node"] == self.oracle)}
                           for o in body["graph"]["outputs"]]
                if path == "/api/validate":
                    return {"graph_hash": "fixture", "outputs": outputs}
                if path != "/api/preview":
                    raise AssertionError(path)
                for o in outputs:
                    o["scores"] = ({"entry": [1, -1], "exit": [2, 7], "level": [None, 101]}[o["node"]]
                                   + [None] * (n - 2))
                    if o["node"] == "exit":
                        o["labels"] = [0, 1] + [None] * (n - 2)
                return {"market": {"start": first, "count": n, "step": STEP // 1000},
                        "dataset_revision": revision, "graph": body["graph"], "outputs": outputs}

        opts = {"start": "2024-06-01", "end": "2024-06-02", "period": "continuous",
                "session": "always", "trail_stop": "level", "trail_mode": "price", "exit_signal": "exit"}
        client = Fixture()
        with tempfile.TemporaryDirectory() as work, patch.object(replay, "CACHE", Path(work)), \
                patch.object(replay, "PINS", {}), patch.object(replay, "settlements", return_value=({}, 0)):
            (Path(work) / "tape.json").write_bytes(raw)
            result = replay.run_backtest(client, graph(), opts)
            trade, = result["trades"]
            self.assertEqual((trade["exit_ms"], trade["reason"], trade["exit_stop"]),
                             (start + 2 * STEP, "graph exit", 101))
            home = Path(work) / "backtests"
            published = publish(home, graph(), result)
            saved = reopen(home, published["id"])
            for key in ("settings", "trades", "signals", "stops"):
                self.assertEqual(saved[key], published[key])
            for node in ("exit", "level"):
                client.oracle = node
                with self.subTest(node=node), self.assertRaisesRegex(ValueError, "future candles"):
                    replay.run_backtest(client, graph(), opts)


if __name__ == "__main__":
    unittest.main()
