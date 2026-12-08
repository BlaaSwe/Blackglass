"""Check chart-first geometry and inspection in a disposable copy of the running lab."""
import re
import unittest

from test_workshop_browser import temporary_lab, sync_playwright, BrowserError

if sync_playwright:
    from playwright.sync_api import expect


@unittest.skipUnless(sync_playwright, "Requires Chromium and Playwright")
class TerminalWorkspace(unittest.TestCase):
    def test_chart_focus_inspection_and_saved_geometry(self):
        with temporary_lab() as (base, _), sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except BrowserError as exc:
                if "Executable doesn't exist" in str(exc):
                    self.skipTest("Install Chromium for browser acceptance")
                raise
            with browser:
                page = browser.new_page(viewport={"width": 1500, "height": 950})
                page.goto(base.rstrip("/") + "/?starter=starter-price-average#studio")
                expect(page.locator("#previewState")).to_contain_text("Preview ready")
                grid = page.locator("#studioGrid")
                chart = grid.locator('[data-pane-type="chart"]')
                editor = grid.locator('[data-pane-type="graph"]')
                expect(chart.locator("canvas")).to_have_attribute("role", "img")
                expect(chart.get_by_label("Price display")).to_have_value("candles")
                original = chart.bounding_box()
                self.assertLess(original["x"], editor.bounding_box()["x"])
                self.assertGreater(original["width"], editor.bounding_box()["width"] * 1.8)
                chart.get_by_role("button", name="Maximize Graph preview").click()
                expect(editor).to_be_hidden()
                self.assertGreater(chart.bounding_box()["width"], original["width"] * 1.4)

                frame = chart.locator(".qa-frame")
                frame.scroll_into_view_if_needed()
                rect = frame.bounding_box()
                page.mouse.move(rect["x"] + rect["width"] / 2, rect["y"] + 50)
                utc_hour = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:00Z")
                expect(chart.locator(".qa-cursor-time")).to_have_text(utc_hour)
                badge = chart.locator(".qa-level-left")
                expect(badge).to_be_visible()
                upper = float(badge.inner_text().replace(",", ""))
                page.mouse.move(rect["x"] + rect["width"] / 2, rect["y"] + 75)
                self.assertLess(float(badge.inner_text().replace(",", "")), upper)
                frame.press("ArrowLeft")
                expect(chart.locator(".qa-cursor-time")).to_have_text(utc_hour)
                expect(badge).to_be_hidden()
                frame.press("Escape")
                expect(editor).to_be_visible()
                self.assertAlmostEqual(chart.bounding_box()["width"], original["width"], delta=1)

                page.set_viewport_size({"width": 390, "height": 844})
                expect(grid).to_have_attribute("data-narrow", "true")
                self.assertLess(chart.bounding_box()["y"], editor.bounding_box()["y"])
                self.assertEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
                page.get_by_role("button", name="Layout", exact=True).first.click()
                page.get_by_role("button", name="Swap panes", exact=True).click()
                self.assertLess(editor.bounding_box()["y"], chart.bounding_box()["y"])
                page.reload()
                expect(grid).to_have_attribute("data-narrow", "true")
                self.assertLess(editor.bounding_box()["y"], chart.bounding_box()["y"])
