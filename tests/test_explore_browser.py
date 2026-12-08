"""Explore actual starter strategies without replacing a working draft until accepted."""
from pathlib import Path
import tempfile
import unittest

from test_research_api import server
try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright, "Requires headless Playwright Chromium")
class ExploreBrowser(unittest.TestCase):
    def test_examples_live_edit_draft_protection_and_navigation(self):
        with tempfile.TemporaryDirectory() as work, server(Path(work)) as endpoint, sync_playwright() as pw, pw.chromium.launch() as browser:
            root = endpoint.split("/api/")[0]
            page = browser.new_page(viewport={"width":1440,"height":920})
            errors, previews = [], []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on("request", lambda r: previews.append(r.post_data_json) if r.url.endswith("/api/preview") else None)
            page.goto(root+"/#studio", wait_until="commit")
            examples = page.get_by_role("button", name="Examples",exact=True)
            expect(examples).to_be_enabled(timeout=20000)
            name = page.get_by_label("Graph name",exact=True)
            name.fill("Local draft")
            name.press("Tab")
            examples.click()
            dialog = page.get_by_role("dialog",name="Explore examples")
            status = dialog.locator("#exampleStatus")
            expect(status).to_contain_text("168 hourly bars")
            for level in ("Traditional TA","Advanced","Simple"):
                dialog.get_by_role("button",name=level,exact=False).click()
                expect(status).to_contain_text("168 hourly bars")
                self.assertGreater(len(dialog.locator("#examplePlot path").first.get_attribute("d")),100)
            original = dialog.locator("#examplePlot .ex-line-1").get_attribute("d")
            slider=dialog.get_by_role("slider",name="Average window")
            slider.focus()
            slider.press("ArrowRight")
            expect(status).to_contain_text("168 hourly bars")
            self.assertNotEqual(dialog.locator("#examplePlot .ex-line-1").get_attribute("d"),original)
            self.assertEqual(previews[-1]["graph"]["nodes"][-1]["params"]["window"],13)
            dialog.get_by_role("button",name="Reset").click()
            expect(status).to_contain_text("168 hourly bars")
            self.assertEqual(dialog.locator("#examplePlot .ex-line-1").get_attribute("d"),original)
            slider.press("ArrowRight")
            page.once("dialog",lambda d:d.dismiss())
            dialog.get_by_role("button",name="Open editable copy").click()
            expect(dialog).to_be_visible()
            expect(name).to_have_value("Local draft")
            page.once("dialog",lambda d:d.accept())
            dialog.get_by_role("button",name="Open editable copy").click()
            expect(dialog).to_be_hidden()
            expect(name).to_have_value("Price and its average")
            expect(page.locator("#previewState")).to_contain_text("Preview ready")
            stored=page.evaluate("JSON.parse(localStorage.getItem('btc-quant-lab.workspace.v1'))")
            self.assertTrue(stored["dirty"])
            self.assertEqual(stored["graph"]["nodes"][-1]["params"]["window"],13)
            self.assertIsNone(stored["savedId"])
            page.set_viewport_size({"width":390,"height":844})
            examples.click()
            expect(dialog).to_be_visible()
            self.assertLessEqual(dialog.evaluate("e=>e.scrollWidth"),dialog.evaluate("e=>e.clientWidth"))
            page.keyboard.press("Escape")
            expect(examples).to_be_focused()
            views = page.locator("#mobileViews")
            views.focus()
            views.press("Enter")
            page.locator("#moreViews summary").click()
            page.locator('[data-tab="automation"]').click()
            expect(page.locator("#automation")).to_be_visible()
            expect(views).to_have_attribute("aria-expanded","false")
            expect(views).to_contain_text("AI & API")
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"),390)
            self.assertFalse(errors,errors)


if __name__=="__main__":
    unittest.main()
