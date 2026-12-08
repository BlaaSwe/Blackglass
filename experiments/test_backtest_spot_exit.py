from pathlib import Path
import tempfile
import unittest

import backtest_spot as spot
from backtest_store import publish, reopen
from test_backtest_workspace import FixtureClient


class ExitFixture(FixtureClient):
    def __init__(self):
        super().__init__()
        node = {"node": "exit", "name": "Exit", "unit": "side", "band": 0}
        self.graph["outputs"].append(node)
        self.desc["exit"] = {**node, "lookahead": 0}
        self.labels = [1, 0, -1, 1, 1, 1, None] + [0] * 17
        self.exit_labels = [0, None, -1, 1, 1, 0, 1] + [0] * 17

    def call(self, path, body=None):
        result = super().call(path, body)
        if path == "/api/preview":
            for output in result["outputs"]:
                if output["node"] == "exit":
                    output["labels"] = self.exit_labels
                    output["scores"] = self.exit_labels
        return result


class GraphExit(unittest.TestCase):
    def test_exit_overrides_entry_and_neutral_entries_hold(self):
        fixture = ExitFixture()
        fixture.fields["open"][4] = 103
        fixture.fields["open"][7] = 106
        result = spot.run_backtest(fixture, fixture.graph, {
            "exit_signal": "exit", "stop_pct": None, "fee_bps": 0, "slippage_bps": 0,
        })
        first, second = result["trades"]

        def end(i):
            return fixture.start + (i + 1) * spot.HOUR

        self.assertEqual((first["entry_ms"], first["exit_ms"], first["exit_price"]),
                         (end(0), end(3), 103))
        self.assertEqual((second["entry_ms"], second["exit_ms"], second["exit_price"]),
                         (end(5), end(6), 106))
        self.assertEqual(first["reason"], "graph exit")
        self.assertEqual(first["exit_decision_ms"], end(3))
        signals = {signal["decision_ms"]: signal for signal in result["signals"]}
        self.assertEqual(signals[end(1)]["status"], "no_order")
        self.assertEqual((signals[end(3)]["label"], signals[end(3)]["exit_label"], signals[end(3)]["status"]),
                         (1, 1, "exited"))
        self.assertEqual(signals[end(4)]["status"], "exit_requested_flat")
        self.assertEqual((signals[end(6)]["label"], signals[end(6)]["status"]), (None, "exited"))
        self.assertEqual(result["settings"]["exit_signal"], "exit")
        with tempfile.TemporaryDirectory() as work:
            published = publish(Path(work), fixture.graph, result)
            self.assertEqual(reopen(Path(work), published["id"]), published)

    def test_open_gap_stop_takes_precedence_over_graph_exit(self):
        fixture = ExitFixture()
        fixture.exit_labels[1] = 1
        fixture.fields["open"][2] = 95
        result = spot.run_backtest(fixture, fixture.graph, {"exit_signal": "exit", "stop_pct": 2})
        first = result["trades"][0]
        self.assertEqual(first["reason"], "stop")
        self.assertEqual(first["exit_reference"], 95)
        signal = result["signals"][1]
        self.assertEqual((signal["status"], signal["exit_label"]), ("stopped_at_open", 1))

    def test_blank_exit_preserves_ledger_and_oracle_is_rejected(self):
        fixture = ExitFixture()
        default = spot.run_backtest(fixture, fixture.graph, {})
        self.assertEqual(default, spot.run_backtest(fixture, fixture.graph, {"exit_signal": None}))
        self.assertEqual(default, spot.run_backtest(fixture, fixture.graph, {"exit_signal": ""}))
        with self.assertRaisesRegex(ValueError, "future candles"):
            spot.run_backtest(fixture, fixture.graph, {"exit_signal": "oracle"})
        with self.assertRaisesRegex(ValueError, "declared graph output"):
            spot.run_backtest(fixture, fixture.graph, {"exit_signal": "unknown"})
