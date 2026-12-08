"""Verify the shipped examples against an isolated release server and its hourly tape."""
import statistics
import unittest
from contextlib import ExitStack

from test_workshop_browser import temporary_lab
from quant import Client

try:
    from playwright.sync_api import Error as BrowserError, expect, sync_playwright
except ImportError:
    sync_playwright = None


IDS = ["starter-price-average", "starter-ema-crossover", "starter-regime-lab"]


class StarterExamples(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        context = ExitStack()
        cls.addClassCleanup(context.close)
        cls.url, cls.market = context.enter_context(temporary_lab())
        cls.api = Client(cls.url)
        cls.templates = cls.api.call("/templates.json")
        cls.examples = {t["id"]: t["graph"] for t in cls.templates if "level" in t}

    def test_graph_scores_units_and_clocks(self):
        self.assertEqual(self.templates[0]["id"], "low-pass")
        self.assertEqual(list(self.examples), IDS)
        candles = self.market["columns"]
        closes = candles["close"]
        start = max(0, len(closes) - 336)
        start_time = self.market["start"] + 3600 * start
        series = []
        for key in IDS:
            graph = self.examples[key]
            result = self.api.call("/api/preview", {"graph": graph, "start": start_time,
                "end": self.market["start"] + 3600 * (len(closes) - 1)})
            self.assertEqual(len(result["rows"]), len(closes) - start)
            series.append({out["node"]: out for out in result["outputs"]})
        simple, ta, advanced = series
        self.assertEqual([o["lookahead"] for o in simple.values()], [0])
        self.assertTrue(all(o["lookahead"] == 0 for o in ta.values()))
        self.assertEqual({key: out["lookahead"] for key, out in advanced.items()},
                         {"side": 0, "fast": 0, "slow": 0, "outcome": 6, "hit": 6, "keep": 6})
        self.assertEqual([o["unit"] for o in self.examples[IDS[0]]["outputs"]], ["USDT"])
        checked = 0
        for j in range(len(closes) - start):
            i = start + j
            if i < 48 or i + 6 >= len(closes) or None in closes[i-48:i+7]:
                continue
            self.assertAlmostEqual(simple["average"]["scores"][j], statistics.mean(closes[i-11:i+1]), places=7)
            fast, slow = (ta[k]["scores"][j] for k in ("fast", "slow"))
            self.assertEqual(ta["side"]["scores"][j], (fast > slow) - (fast < slow))
            fast, slow = (advanced[k]["scores"][j] for k in ("fast", "slow"))
            sigma = statistics.pstdev(100 * (closes[k] / closes[k-1] - 1) for k in range(i-47, i+1))
            score = 100 * (fast / slow - 1) / sigma if sigma else None
            side = (score > 0.8) - (score < -0.8) if score is not None else None
            outcome = 100 * (closes[i+6] / closes[i] - 1)
            self.assertEqual(advanced["side"]["scores"][j], side)
            self.assertAlmostEqual(advanced["outcome"]["scores"][j], outcome)
            self.assertEqual(advanced["keep"]["scores"][j], int(side * outcome > 0.15) if side else None)
            hit = 0
            for h in range(i+1, i+7):
                up = candles["high"][h] >= closes[i] + closes[i] * 0.01
                down = candles["low"][h] <= closes[i] - closes[i] * 0.01
                if up or down:
                    hit = None if up and down else 1 if up else -1
                    break
            self.assertEqual(advanced["hit"]["scores"][j], hit)
            checked += 1
        self.assertGreater(checked, 24)
        self.assertEqual(advanced["outcome"]["scores"][-6:], [None] * 6)

    @unittest.skipUnless(sync_playwright, "Requires Chromium and Playwright")
    def test_starter_links_and_draft_recovery(self):
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except BrowserError as error:
                if "Executable doesn't exist" in str(error):
                    self.skipTest("Install Chromium for browser acceptance")
                raise
            with browser:
                page = browser.new_page(viewport={"width": 1500, "height": 1000})
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                def link(key):
                    page.goto(self.url.rstrip("/") + "/?starter=" + key + "#studio", wait_until="commit")
                name = page.get_by_label("Graph name", exact=True)
                state = page.locator("#previewState")
                link(IDS[0])
                expect(name).to_have_value(self.examples[IDS[0]]["name"])
                expect(state).to_contain_text("Preview ready")
                self.assertNotIn("starter=", page.url)
                options = page.locator('#picker optgroup[label="Starter examples"] option')
                self.assertEqual(options.evaluate_all("opts => opts.map(o => o.value)"),
                                 ["template/" + key for key in IDS])
                page.locator("#picker").select_option("template/" + IDS[1])
                expect(name).to_have_value(self.examples[IDS[1]]["name"])
                name.fill("My crossover variation")
                name.press("Enter")
                link(IDS[2])
                dialog = page.get_by_role("dialog", name="Open starter example?")
                dialog.get_by_role("button", name="Keep my draft").click()
                expect(name).to_have_value("My crossover variation")
                page.reload(wait_until="commit")
                expect(name).to_have_value("My crossover variation")
                link(IDS[2])
                dialog.get_by_role("button", name="Replace draft").click()
                expect(name).to_have_value(self.examples[IDS[2]]["name"])
                expect(page.locator("#studioCharts .qa-chips")).to_contain_text("Keep active call")
                self.assertNotIn("starter=", page.url)
                name.fill("Edited outcome study")
                name.press("Enter")
                page.reload(wait_until="commit")
                expect(name).to_have_value("Edited outcome study")
                link("low-pass")
                expect(name).to_have_value("Edited outcome study")
                expect(dialog).to_be_hidden()
                self.assertNotIn("starter=", page.url)
                self.assertEqual(self.api.call("/templates.json"), self.templates)
                self.assertEqual(errors, [])
