import bisect
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from replay import quotes


class HistoricalQuotes(unittest.TestCase):
    def test_selected_clocks_match_full_tape_first_event_and_ties(self):
        manifest, complete = quotes.quote_windows()
        self.assertEqual(len(complete), 46)
        self.assertEqual(sum(len(w["quotes"]) for w in complete), 193866)
        expected = {}
        for w, documented in zip(complete, manifest["windows"]):
            events = w["quotes"]
            times = [q["time_us"] for q in events]
            self.assertEqual(len(events), documented["rows"])
            self.assertEqual([q["update_id"] for q in events], sorted({q["update_id"] for q in events}))
            tied = next(t for a, t in zip(times, times[1:]) if t == a and t > w["start_us"])
            for clock in (w["start_us"], tied - 1, tied, tied + 1, w["end_us"] - 1):
                i = bisect.bisect_right(times, clock)
                expected[clock] = events[i:bisect.bisect_right(times, times[i])] if i < len(times) else []
        _, selected = quotes.quote_windows(eligible_us=[*expected, complete[0]["end_us"] + 1])
        for clock, group in expected.items():
            w, = [w for w in selected if w["start_us"] <= clock < w["end_us"]]
            later = [q for q in w["quotes"] if q["time_us"] > clock]
            first = [] if not later else [q for q in later if q["time_us"] == later[0]["time_us"]]
            self.assertEqual(first, group)
        self.assertEqual(quotes.quote_windows(eligible_us=[complete[0]["end_us"]])[1], [])

    def test_verified_binance_source_row(self):
        # Independently read from the checksum-matched Binance CSV.
        _, (window,) = quotes.quote_windows(eligible_us=[1706835600000000])
        first = window["quotes"][0]
        self.assertEqual((first["time_us"], first["update_id"]), (1706835600006000, 3920911678423))
        self.assertEqual((first["bid"], first["ask"], first["bid_size"], first["ask_size"]),
                         (43156.0, 43156.1, 4.233, 2.092))

    def test_tampering_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            manifest = quotes.quote_manifest()
            with patch.object(quotes, "HERE", path):
                (path / "manifest.json").write_text(json.dumps(manifest))
                (path / "btc-usdm-book-ticker.parquet").write_bytes(b"damaged")
                with self.assertRaisesRegex(ValueError, "Parquet"):
                    quotes.quote_windows()
                manifest["clock"] = "modified"
                (path / "manifest.json").write_text(json.dumps(manifest))
                with self.assertRaisesRegex(ValueError, "manifest"):
                    quotes.quote_manifest()


if __name__ == "__main__":
    unittest.main()
