"""Hand-calculated label values, information clocks, gaps and ambiguous paths."""

import math
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from targets import TARGETS, target_rows

HOUR = 3_600_000
SPEC = {
    "horizon_bars": 3,
    "vol_window": 1,
    "barrier_multiplier": 1.0,
    "gaussian_radius": 1,
    "gaussian_sigma": 1.0,
}


def tape(prices):
    bars = []
    for i, p in enumerate(prices):
        candle = list(p) if isinstance(p, list) else [p] * 4
        bars.append({"open_ms": i * HOUR, "mark": candle})
    return {"start_ms": 0, "end_ms": len(bars) * HOUR, "step_ms": HOUR, "bars": bars}


class Labels(unittest.TestCase):
    def test_pinned_h1_coverage_and_original_q1_prefix(self):
        project = Path(__file__).resolve().parents[1]
        prefix = json.loads((project / "replay/data/q1.json").read_bytes())
        h1 = json.loads((project / "walkforward/data/h1.json").read_bytes())
        self.assertEqual(h1["bars"][: len(prefix["bars"])], prefix["bars"])
        self.assertEqual(h1["funding"][: len(prefix["funding"])], prefix["funding"])
        self.assertEqual(h1["bars"][len(prefix["bars"])]["open_ms"], prefix["end_ms"])
        self.assertEqual((len(h1["bars"]), len(h1["funding"])), (4368, 546))
        self.assertTrue(all(e["settlement_mark"] > 0 for e in h1["funding"]))
        labels = target_rows(h1)
        self.assertEqual(
            [sum(r["value"] is not None for r in labels[tag]) for tag in TARGETS],
            [4362, 4308, 4356],
        )
        self.assertEqual(
            sum(r["censor"] == "ambiguous_dual_touch" for r in labels["first_hit"]), 34
        )

    def test_log_and_centered_filter(self):
        sample = tape([80, 100, 110, 130, 140, 159, 170])
        res = target_rows(sample, {**SPEC, "horizon_bars": 2})
        forward = res["forward_log"][2]
        self.assertAlmostEqual(forward["value"], math.log(140 / 110))
        self.assertEqual(
            (
                forward["decision_ms"],
                forward["observation_start_ms"],
                forward["available_ms"],
            ),
            (3 * HOUR, 3 * HOUR, 5 * HOUR),
        )
        g = res["lowpass_change"][2]
        # Radius one includes the neighboring closes with weight exp(-1/2) on each side.
        w = math.exp(-0.5)
        expected = math.log((130 * w + 140 + 159 * w) / (100 * w + 110 + 130 * w))
        self.assertAlmostEqual(g["value"], expected)
        self.assertEqual(
            (g["observation_start_ms"], g["observation_end_ms"], g["available_ms"]),
            (2 * HOUR, 6 * HOUR, 6 * HOUR),
        )
        self.assertEqual(res["lowpass_change"][0]["censor"], "warmup")
        self.assertEqual(res["lowpass_change"][-3]["censor"], "right_edge")
        self.assertIsNone(res["forward_log"][-2]["available_ms"])
        self.assertEqual(res["first_hit"][0]["censor"], "warmup")

    def test_first_hit_duration_and_timeout(self):
        # 50→100 means last log return ln(2). The bands are exactly 50 and 200.
        origin = [50, 100]
        cases = [
            ([[100, 200, 70, 105]], 1, 1, "intrabar_hit"),
            ([[100, 110, 75, 105], [105, 120, 50, 80]], -1, 2, "intrabar_hit"),
            (
                [[100, 110, 75, 105], [105, 115, 75, 102], [102, 111, 85, 101]],
                0,
                3,
                "timeout",
            ),
        ]
        for prices, value, delay, reason in cases:
            row = target_rows(tape(origin + prices), SPEC)["first_hit"][1]
            self.assertEqual(
                (row["value"], row["censor"], row["resolution"]), (value, None, reason)
            )
            self.assertEqual(row["observation_start_ms"], HOUR)
            self.assertEqual(row["available_ms"], (2 + delay) * HOUR)
        # End of tape after one untouched candle: the third future candle was never observed.
        tail = target_rows(tape([50, 100, 105]), SPEC)["first_hit"][1]
        self.assertEqual(
            (tail["censor"], tail["observation_end_ms"], tail["available_ms"]),
            ("right_edge", 3 * HOUR, None),
        )

    def test_open_gap_resolves_before_intrabar_extremes(self):
        for mark, side in [([205, 220, 40, 90], 1), ([45, 225, 40, 90], -1)]:
            hit = target_rows(tape([50, 100, mark]), SPEC)["first_hit"][1]
            self.assertEqual((hit["value"], hit["resolution"]), (side, "opening_hit"))
            self.assertEqual(
                (hit["observation_end_ms"], hit["available_ms"]), (2 * HOUR, 3 * HOUR)
            )
        ambiguous = target_rows(tape([50, 100, [100, 210, 40, 100]]), SPEC)[
            "first_hit"
        ][1]
        self.assertEqual(
            (ambiguous["censor"], ambiguous["value"], ambiguous["available_ms"]),
            ("ambiguous_dual_touch", None, None),
        )
        flat = target_rows(tape([100] * 10), SPEC)["first_hit"][1]
        self.assertEqual((flat["censor"], flat["value"]), ("zero_volatility", None))

    def test_gaps_do_not_shorten_horizons_or_turn_into_timeouts(self):
        sample = tape([50, 100, 103, 107, 105, 109, 102])
        del sample["bars"][2]
        res = target_rows(sample, SPEC)
        for name in TARGETS:
            self.assertEqual(len(res[name]), len(sample["bars"]))
            self.assertEqual(
                (res[name][1]["censor"], res[name][1]["available_ms"]), ("gap", None)
            )
        missing = tape([50, 100, None, 110, 120, 130, 140])
        for series in target_rows(missing, SPEC).values():
            self.assertEqual((series[1]["censor"], series[1]["value"]), ("gap", None))

    def test_available_values_equal_a_truncated_feed(self):
        full = tape([50, 100, 125, 124, 145, 147, 153, 129, 111, 108, 119, 125])
        original = target_rows(full, SPEC)
        for n in range(3, len(full["bars"])):
            prefix = {**full, "end_ms": n * HOUR, "bars": full["bars"][:n]}
            part = target_rows(prefix, SPEC)
            for name in TARGETS:
                for i, row in enumerate(part[name]):
                    saved = original[name][i]
                    if (
                        saved["available_ms"] is not None
                        and saved["available_ms"] <= prefix["end_ms"]
                    ):
                        self.assertEqual(row, saved)
                    elif row["value"] is not None:
                        self.fail(f"{name} produced an immature value at {i}")


if __name__ == "__main__":
    unittest.main()
