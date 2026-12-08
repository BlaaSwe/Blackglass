"""Verify that Graph Studio builds editable signals and targets on the real BTC tape."""
import datetime as dt
import unittest

from test_workshop_browser import temporary_lab

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright, "Requires headless Playwright Chromium")
class OutputLabBrowser(unittest.TestCase):
    def test_decision_clock_masks_an_intermediate_dependency_in_replay(self):
        fixture = {
            "version": 1,
            "name": "Lag then lead",
            "nodes": [
                {"id": "p", "op": "source", "inputs": [], "params": {"field": "close"}},
                {"id": "lag", "op": "shift", "inputs": ["p"], "params": {"bars": -1}},
                {"id": "lead", "op": "shift", "inputs": ["lag"], "params": {"bars": 1}},
            ],
            "outputs": [
                {"node": "p", "name": "Current close", "unit": "USDT", "band": 0},
                {"node": "lead", "name": "Materialized lead", "unit": "USDT", "band": 0},
            ],
        }
        with temporary_lab() as (base, _), sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(viewport={"width": 1440, "height": 920})
            saved = page.request.put(base + "api/experiments/clock-fixture",
                headers={"Origin": base.rstrip("/")}, data={"graph": fixture, "expected_revision": 0})
            self.assertTrue(saved.ok, saved.text())
            preview = page.request.post(base + "api/preview", data={"graph": fixture}).json()
            lead = preview["outputs"][1]
            self.assertEqual((lead["lookahead"], lead["decision_lookahead"]), (0, 1))

            page.goto(base + "#studio")
            page.locator("#picker").select_option("saved/clock-fixture")
            expect(page.locator("#previewState")).to_contain_text("Preview ready")
            page.get_by_role("button", name="Signals & targets", exact=True).click()
            modal = page.locator("#outputLab")
            rows = modal.locator("#outputChecks tbody tr")
            expect(rows.filter(has_text="Current close")).to_contain_text("Bar close")
            expect(rows.filter(has_text="Materialized lead")).to_contain_text("+1 bar")
            modal.get_by_role("button", name="Plot Materialized lead", exact=True).click()
            chart = page.locator("#charts")
            lead_value = page.locator("#results .qa-reading").filter(has_text="Materialized lead")
            expect(lead_value.locator(".qa-tag")).to_have_text("USDT")
            chart.get_by_role("button", name="Replay", exact=True).click()
            expect(lead_value.locator(".qa-tag")).to_have_text("Pending")
            expect(lead_value.locator(".qa-figure")).to_have_text("—")
            chart.get_by_role("button", name="Next hour", exact=True).click()
            chart.locator(".qa-frame").press("Home")
            expect(lead_value.locator(".qa-tag")).to_have_text("USDT")
            close_value = page.locator("#results .qa-reading").filter(has_text="Current close")
            self.assertEqual(lead_value.locator(".qa-figure").inner_text(), close_value.locator(".qa-figure").inner_text())

    def test_create_inspect_undo_and_save_outputs(self):
        with temporary_lab() as (base, market), sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(viewport={"width": 1440, "height": 920})
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(base + "?starter=starter-regime-lab#studio")
            expect(page.locator("#previewState")).to_contain_text("Preview ready", timeout=25000)

            def graph():
                return page.evaluate("JSON.parse(localStorage.getItem('btc-quant-lab.workspace.v1')).graph")

            def output_preview(value):
                last = market["start"] + (len(market["columns"]["close"]) - 1) * market["step"]
                result = page.request.post(base + "api/preview", data={
                    "graph": value, "start": last - 14 * 86400 + market["step"], "end": last,
                })
                self.assertTrue(result.ok, result.text())
                return result.json()

            initial = graph()
            opener = page.get_by_role("button", name="Signals & targets", exact=True)
            opener.click()
            modal = page.locator("#outputLab")
            checks = modal.locator("#outputChecks tbody tr")
            recipe = modal.locator("#outputRecipe")
            add = modal.locator("#outputAdd")
            status = modal.locator("#outputStatus")
            expect(modal).to_be_visible()
            expect(status).to_have_attribute("role", "status")
            expect(checks).to_have_count(len(initial["outputs"]))
            expect(checks.filter(has_text="Forward return")).to_contain_text("+6 bars")
            expect(checks.filter(has_text="Regime at close")).to_contain_text("Bar close")

            recipe.select_option("forward-return")

            def field(name):
                return modal.locator(f'input[name="{name}"]')

            field("horizon").fill("0")
            if add.is_enabled():
                add.click()
                expect(modal.locator("#outputFormError")).to_contain_text("Horizon")
            self.assertEqual(graph(), initial)
            expect(modal).to_be_visible()

            def add_to_graph(op, **params):
                recipe.select_option(op)
                for key, value in params.items():
                    field(key).fill(str(value))
                before = graph()
                expect(add).to_be_enabled()
                add.click()
                expect(checks).to_have_count(len(before["outputs"]) + 1, timeout=10000)
                after = graph()
                self.assertEqual(after["nodes"][:len(before["nodes"])], before["nodes"])
                self.assertEqual(after["outputs"][:-1], before["outputs"])
                return after["outputs"][-1]

            first = add_to_graph("forward-return", horizon=3, band=0.25)
            second = add_to_graph("forward-return", horizon=3, band=0.25)
            hit = add_to_graph("first-touch", horizon=4, up=1.5, down=0.75)
            lowpass = add_to_graph("low-pass", horizon=3, radius=2, band=0.1)
            spread = add_to_graph("ema-spread", fast=8, slow=23, band=0.2)
            self.assertNotEqual(first["node"], second["node"])
            self.assertNotEqual(first["name"], second["name"])

            current = graph()
            preview = output_preview(current)
            by_node = {o["node"]: o for o in preview["outputs"]}
            for output, bars in [(first, 3), (second, 3), (hit, 4), (lowpass, 5), (spread, 0)]:
                row = checks.filter(has=page.get_by_role("button", name="Plot " + output["name"], exact=True))
                expect(row).to_have_count(1)
                result = by_node[output["node"]]
                self.assertEqual(result["lookahead"], bars)
                for key in ("valid", "missing"):
                    expect(row).to_contain_text(f'{result["stats"][key]:,} {key}')
                if bars:
                    expect(row).to_contain_text(f"+{bars} bars")
                if output in (first, second, lowpass):
                    self.assertEqual(result["scores"][-bars:], [None] * bars)
            returns = by_node[first["node"]]
            self.assertEqual(returns["scores"], by_node[second["node"]]["scores"])
            rows = preview["rows"]
            closes = [bar["close"] for bar in rows]
            scored = 0
            for i, score in enumerate(returns["scores"][:-3]):
                current_close, later_close = closes[i], closes[i+3]
                if current_close is not None and later_close is not None:
                    expected = 100 * (later_close / current_close - 1)
                    self.assertAlmostEqual(score, expected)
                    self.assertEqual(returns["labels"][i], (expected > 0.25) - (expected < -0.25))
                    scored += 1
            self.assertGreater(scored, 20)
            touch = by_node[hit["node"]]
            scored = 0
            for i, score in enumerate(touch["scores"][:-4]):
                path = rows[i:i+5]
                if any(candle["close"] is None for candle in path):
                    continue
                entry = path[0]["close"]
                expected = 0
                for future in path[1:]:
                    upper = future["high"] >= entry * 1.015
                    lower = future["low"] <= entry * 0.9925
                    if upper or lower:
                        expected = None if upper and lower else upper - lower
                        break
                self.assertEqual(score, expected)
                scored += 1
            self.assertGreater(scored, 20)

            modal.locator("#outputClose").click()
            expect(modal).to_be_hidden()
            expect(opener).to_be_focused()
            page.get_by_role("button", name="Undo graph edit").click()
            self.assertEqual(graph()["outputs"], current["outputs"][:-1])
            page.get_by_role("button", name="Save revision").click()
            expect(page.locator("#rev")).to_contain_text("r1")
            saved = page.request.get(base + "api/experiments").json()["experiments"]
            self.assertEqual(len(saved), 1)
            published = page.request.get(base + "api/experiments/" + saved[0]["id"]).json()
            self.assertEqual(published["graph"]["outputs"], current["outputs"][:-1])

            page.set_viewport_size({"width": 390, "height": 844})
            page.reload()
            expect(page.locator("#previewState")).to_contain_text("Preview ready")
            opener.click()
            expect(modal).to_be_visible()
            expect(checks).to_have_count(len(current["outputs"]) - 1)
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
            self.assertLessEqual(modal.evaluate("el => el.scrollWidth"), modal.evaluate("el => el.clientWidth"))
            page.keyboard.press("Escape")
            expect(modal).to_be_hidden()
            expect(opener).to_be_focused()

            opener.click()
            modal.get_by_role("button", name="Plot " + second["name"], exact=True).click()
            expect(modal).to_be_hidden()
            chart = page.locator("#charts")
            expect(chart).to_be_visible()
            chip = chart.get_by_role("button", name=second["name"], exact=True)
            expect(chip).to_have_attribute("aria-pressed", "true")
            expect(chip).to_be_focused()
            last_score = max(i for i, score in enumerate(returns["scores"]) if score is not None)
            last_time = dt.datetime.fromtimestamp(rows[last_score]["time"], dt.timezone.utc)
            expect(chart.locator(".qa-scrub")).to_have_attribute(
                "aria-valuetext", last_time.strftime("%Y-%m-%d %H:%M UTC"),
            )
            expect(chart.locator('.qa-ohlc-field [data-field="close"]')).not_to_have_text("—")
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
