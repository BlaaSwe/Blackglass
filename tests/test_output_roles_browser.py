"""Verify that role and series color survive saving, charting and private sharing."""
import json
import unittest

from test_workshop_browser import temporary_lab

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright, "Requires headless Playwright Chromium")
class OutputRolesBrowser(unittest.TestCase):
    def test_role_and_color_follow_the_strategy(self):
        target = "Crossover side"
        color = "#d582bc"
        with temporary_lab() as (sender, _), temporary_lab() as (recipient, _), \
                sync_playwright() as pw, pw.chromium.launch() as browser:
            errors = []

            def open_studio(base, query=""):
                page = browser.new_page(viewport={"width": 1500, "height": 1000}, accept_downloads=True)
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.add_init_script("""(() => {
                    window.seriesStrokes = new Set();
                    const stroke = CanvasRenderingContext2D.prototype.stroke;
                    CanvasRenderingContext2D.prototype.stroke = function (...args) {
                        if (this.canvas.closest("#studioCharts")) window.seriesStrokes.add(this.strokeStyle);
                        return stroke.apply(this, args);
                    };
                })()""")
                page.goto(base + query + "#studio", wait_until="commit")
                expect(page.locator("#previewState")).to_contain_text("Preview ready", timeout=25000)
                return page

            def outputs(page):
                tab = page.locator("#editor .qe-tabs").get_by_role("button", name="Outputs", exact=False)
                if not tab.is_visible():
                    page.get_by_role("button", name="Toggle inspector", exact=True).click()
                tab.click()
                return page.locator("#editor .qe-output").first

            def check_style(page):
                chip = page.locator("#studioCharts .qa-chips").get_by_role("button", name=target, exact=True)
                expect(chip).to_have_attribute("title", "Show or hide " + target + " · Exit condition")
                expect(chip.locator(".qa-dot")).to_have_css("background-color", "rgb(213, 130, 188)")
                page.wait_for_function("color => window.seriesStrokes.has(color)", arg=color)
                page.get_by_role("button", name="Signals & targets", exact=True).click()
                lab = page.locator("#outputLab")
                name = lab.get_by_role("rowheader", name=target, exact=False)
                expect(name).to_contain_text("Exit condition")
                self.assertEqual(name.evaluate("el => el.style.getPropertyValue('--output-color')"), color)
                expect(lab.get_by_role("row").filter(has_text=target)).to_contain_text("Bar close")
                lab.locator("#outputClose").click()

            editor = open_studio(sender, "?starter=starter-ema-crossover")
            fields = outputs(editor)
            expect(fields.get_by_label("Output name", exact=True)).to_have_value(target)
            fields.get_by_label("Output role", exact=True).select_option("exit")
            expect(fields.get_by_label("Series color", exact=True)).to_have_value("#e4b574")
            fields.get_by_label("Series color", exact=True).fill(color)
            check_style(editor)
            editor.get_by_role("button", name="Save revision", exact=True).click()
            expect(editor.locator("#rev")).to_contain_text("r1")

            def only_saved(page, base):
                item, = page.request.get(base + "api/experiments").json()["experiments"]
                graph = page.request.get(base + "api/experiments/" + item["id"]).json()["graph"]
                return graph

            self.assertEqual(only_saved(editor, sender)["outputs"][0]["role"], "exit")
            self.assertEqual(only_saved(editor, sender)["outputs"][0]["color"], color)
            editor.reload(wait_until="commit")
            expect(editor.locator("#previewState")).to_contain_text("Preview ready")
            check_style(editor)
            editor.locator("#shareStrategy").click()
            with editor.expect_download() as downloaded:
                editor.get_by_role("button", name="Download strategy", exact=True).click()
            attachment = downloaded.value.path()
            self.assertEqual(json.loads(attachment.read_bytes())["graph"]["outputs"][0]["color"], color)

            receiver = open_studio(recipient)
            receiver.locator("#shareStrategy").click()
            receiver.locator("#shareFile").set_input_files({
                "name": downloaded.value.suggested_filename,
                "mimeType": "application/json",
                "buffer": attachment.read_bytes(),
            })
            confirm = receiver.get_by_role("button", name="Import strategy", exact=True)
            expect(confirm).to_be_enabled()
            self.assertEqual(receiver.request.get(recipient + "api/experiments").json()["experiments"], [])
            confirm.click()
            expect(receiver.locator("#shareDialog")).to_be_hidden()
            expect(receiver.locator("#previewState")).to_contain_text("Preview ready")
            imported = only_saved(receiver, recipient)["outputs"][0]
            self.assertEqual((imported["name"], imported["role"], imported["color"]), (target, "exit", color))
            check_style(receiver)
            copied_fields = outputs(receiver)
            expect(copied_fields.get_by_label("Output role", exact=True)).to_have_value("exit")
            expect(copied_fields.get_by_label("Series color", exact=True)).to_have_value(color)
            copied_fields.get_by_role("button", name="Reset color", exact=True).click()
            expect(copied_fields.get_by_label("Series color", exact=True)).to_have_value("#e4b574")
            reset_dot = receiver.locator("#studioCharts .qa-chips").get_by_role("button", name=target, exact=True)
            expect(reset_dot.locator(".qa-dot")).to_have_css("background-color", "rgb(228, 181, 116)")
            self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
