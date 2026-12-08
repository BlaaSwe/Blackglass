"""Optional end-to-end UI test. Build --release and install Playwright + Chromium first."""

import csv
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import subprocess
import tempfile
import time
import unittest
from contextlib import contextmanager

try:
    from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, expect, sync_playwright
except ImportError:
    sync_playwright = None


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(PROJECT))
import market_archive
NAME = "BTC hourly log change"
OP = "user.btc-hourly-log-change.v1"
FORMULA = "100 * log(price / lag(price, 1))"


def open_lab_page(page, url, selector, ready_text=None):
    """Wait for app startup and retry one stalled loopback navigation."""
    pending = set()
    failed = []

    def started(request):
        pending.add(request.url)

    def finished(request):
        pending.discard(request.url)

    def aborted(request):
        failed.append((request.url, request.failure))
        finished(request)

    def responded(response):
        if response.status >= 400:
            failed.append((response.url, response.status))

    listeners = (("request", started), ("requestfinished", finished), ("requestfailed", aborted),
                 ("response", responded))
    for event, callback in listeners:
        page.on(event, callback)
    try:
        for attempt, timeout in enumerate((12000, 25000)):
            try:
                page.goto(url, wait_until="commit", timeout=timeout)
                ready = page.locator(selector)
                if ready_text is None:
                    ready.wait_for(state="attached", timeout=timeout)
                else:
                    expect(ready).to_contain_text(ready_text, timeout=timeout)
                return
            except (BrowserTimeout, AssertionError):
                print(f"Loopback startup {attempt + 1} stalled for {url}. "
                      f"Pending {sorted(pending)}. Failed {failed}.", file=sys.stderr, flush=True)
                if attempt:
                    raise
                page.goto("about:blank", wait_until="commit", timeout=10000)
                pending.clear()
                failed.clear()
    finally:
        for event, callback in listeners:
            page.remove_listener(event, callback)


@contextmanager
def temporary_lab(executable=None, archive=None, templates=None):
    executable = executable or PROJECT / "target/release" / (
        "btc-quant-lab.exe" if os.name == "nt" else "btc-quant-lab"
    )
    market_file = archive or market_archive.active_path(PROJECT / "data")
    if not executable.is_file() or not market_file.is_file():
        raise unittest.SkipTest("Build the release server and prepare the BTC archive first")
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        shutil.copytree(PROJECT / "web", root / "web")
        if templates is not None:
            shutil.copy2(templates, root / "web/templates.json")
        (root / "data").mkdir()
        local = root / "data" / ("market" + market_file.suffix)
        shutil.copy2(market_file,local)
        market,_ = market_archive.read(local)
        binary = shutil.copy2(executable, root / executable.name)
        log = root / "server.log"
        with log.open("wb") as stream:
            process = subprocess.Popen(
                [str(binary), "--root", str(root), "--port", "0"],
                stdout=stream, stderr=subprocess.STDOUT,
            )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and process.poll() is None:
                address = re.search(r"http://127\.0\.0\.1:\d+/", log.read_text())
                if address:
                    yield address.group(), market
                    return
                time.sleep(0.05)
            raise RuntimeError(f"Local BTC test server did not start. {log.read_text()}")
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@unittest.skipUnless(sync_playwright, "Optional browser test requires playwright and Chromium")
class WorkshopBrowser(unittest.TestCase):
    def test_create_validate_reuse_and_replay(self):
        with temporary_lab() as (base, market), sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except BrowserError as exc:
                if "Executable doesn't exist" in str(exc):
                    self.skipTest("Install the optional browser with playwright install chromium")
                raise
            try:
                self.exercise(browser, base, market)
            finally:
                browser.close()

    def exercise(self, browser, base, market):
        errors = []

        def open_context():
            context = browser.new_context(viewport={"width": 1500, "height": 1050}, color_scheme="light")
            page = context.new_page()
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.goto(base)
            expect(page.locator("#serviceState")).to_have_text("Rust online")
            expect(page.locator("#previewState")).to_contain_text("Preview ready", timeout=25000)
            return context, page

        def response_json(response):
            if not response.ok:
                self.fail(f"{response.status} {response.url}: {response.text()[:300]}")
            return response.json()

        def check_values(result, *, linear=False):
            output = next(out for out in result["outputs"] if out["name"] == NAME)
            self.assertEqual(len(output["scores"]), len(result["rows"]))
            self.assertEqual(output["lookahead"], 0)
            closes = market["columns"]["close"]
            checked = 0
            for row, score in zip(result["rows"], output["scores"]):
                i, remainder = divmod(row["time"] - market["start"], market["step"])
                self.assertEqual(remainder, 0)
                self.assertTrue(0 <= i < len(closes))
                self.assertEqual(row["close"], closes[i])
                previous = closes[i - 1] if i else None
                if closes[i] is None or (not linear and previous is None):
                    self.assertIsNone(score)
                else:
                    expected = 2 * closes[i] if linear else 100 * math.log(closes[i] / previous)
                    self.assertTrue(math.isclose(score, expected, rel_tol=1e-10, abs_tol=1e-11),
                                    f"BTC at {row['time']}: {score} vs {expected}")
                    checked += 1
            self.assertGreater(checked, 12)

        def tab(name):
            if name == "history" and not page.locator('#moreViews').evaluate("e => e.open"):
                page.locator('#moreViews summary').click()
            page.locator(f'[data-tab="{name}"]').click()

        def workshop(key):
            return page.locator(f'[data-w="{key}"]')

        def test_formula(expression):
            workshop("expression").fill(expression)
            with page.expect_response(lambda r: r.url.endswith("/api/nodes/test")
                                      and r.request.post_data_json["definition"]["expression"] == expression) as event:
                workshop("test").click()
            result = response_json(event.value)
            expect(workshop("state")).to_contain_text("Tested")
            if "market" in result:
                # Check the hydrated chart, including the second edit with cached candles.
                with page.expect_download() as downloaded:
                    workshop("chart").get_by_role("button", name="Export CSV").click()
                with open(downloaded.value.path(), newline="", encoding="utf-8-sig") as source:
                    result["rows"] = [
                        {"time": int(dt.datetime.fromisoformat(r["time_utc"].replace("Z","+00:00")).timestamp()),
                         "close": float(r["close"]) if r["close"] else None}
                        for r in csv.DictReader(source)
                    ]
                self.assertEqual(len(result["rows"]), result["market"]["count"])
            return result

        def record_graph():
            workshop("use").click()
            expect(page.locator("body")).to_have_attribute("data-view", "studio")
            with page.expect_response(lambda r: r.url.endswith("/api/run")) as event:
                page.locator(".actions-menu summary").click()
                page.locator("#run").click()
            saved = response_json(event.value)
            result = response_json(page.request.get(base + "api/runs/" + saved["id"]))
            expect(page.locator("#provenance")).to_contain_text(result["id"])
            self.assertEqual(result["graph"]["custom_nodes"][OP]["expression"], FORMULA)
            self.assertTrue(any(node["op"] == OP for node in result["graph"]["nodes"]))
            check_values(result)
            return result

        first_context, page = open_context()
        tab("workshop")
        workshop("new").click()
        workshop("auto").uncheck()
        workshop("name").fill(NAME)
        workshop("unit").fill("%")
        workshop("range").select_option("48")
        check_values(test_formula("2 * price"), linear=True)
        test = test_formula(FORMULA)
        check_values(test)
        expect(workshop("valid")).to_have_text(f"{test['outputs'][0]['stats']['valid']} / 48")
        expect(workshop("time")).to_have_text("At bar close")

        workshop("layoutButton").click()
        workshop("layout").get_by_role("button", name="Stacked", exact=True).click()
        divider = page.locator("#workshop").get_by_role("separator", name="Resize workspace panes")
        expect(divider).to_have_attribute("aria-orientation", "horizontal")
        editor = page.get_by_role("region", name="Custom node definition")
        pane_height = editor.bounding_box()["height"]
        old_height = int(divider.get_attribute("aria-valuenow"))
        divider.press("ArrowDown")
        resized = int(divider.get_attribute("aria-valuenow"))
        self.assertGreater(resized, old_height)
        self.assertAlmostEqual(editor.bounding_box()["height"] - pane_height, resized - old_height, delta=1)
        chart = workshop("chart")
        # A light OS preference must not switch either the controls or the actual plot to a light theme.
        expect(chart.locator(".qa")).to_have_css("color-scheme", "dark")
        page.wait_for_function(
            """() => {
                const c = document.querySelector('#workshop canvas');
                if (!c?.width) return false;
                const [r, g, b, a] = c.getContext('2d').getImageData(1, 1, 1, 1).data;
                return a === 255 && Math.max(r, g, b) < 70;
            }"""
        )
        chart.get_by_role("button", name="Zoom chart in", exact=True).click()
        expect(chart.get_by_title("Visible chart interval")).to_have_value("custom")
        chart.get_by_role("button", name="Reset chart zoom").click()
        expect(chart.get_by_title("Visible chart interval")).to_have_value("0")

        workshop("save").click()
        expect(workshop("revision")).to_contain_text("v1")
        first = record_graph()
        tab("workshop")
        page.reload()
        expect(workshop("name")).to_have_value(NAME)
        expect(workshop("expression")).to_have_value(FORMULA)
        expect(divider).to_have_attribute("aria-valuenow", str(resized))
        workshop("layoutButton").click()
        expect(workshop("layout").get_by_role("button", name="Stacked", exact=True)).to_have_attribute("aria-pressed", "true")
        first_context.close()

        # A fresh browser profile can reuse the saved formula and replay the recorded first graph.
        second_context, page = open_context()
        page.locator("#picker").select_option("template/forward-return")
        tab("workshop")
        workshop("library").select_option("btc-hourly-log-change")
        expect(workshop("expression")).to_have_value(FORMULA)
        second = record_graph()
        self.assertNotEqual(second["id"], first["id"])
        self.assertNotEqual(second["graph"]["name"], first["graph"]["name"])
        tab("history")
        first_row = page.locator("#historyTable tr").filter(has_text=first["graph"]["name"])
        with page.expect_response(lambda r: r.url.endswith("/api/runs/" + first["id"] + "/window")) as replay:
            first_row.get_by_role("button", name="Replay", exact=True).click()
        restored = response_json(replay.value)
        offset, count = restored["row_offset"], len(restored["rows"])
        self.assertEqual(restored["rows"], first["rows"][offset:offset+count])
        for output, i in zip(restored["outputs"],restored["output_indices"]):
            self.assertEqual(output["scores"],first["outputs"][i]["scores"][offset:offset+count])
            self.assertEqual(output["labels"],first["outputs"][i]["labels"][offset:offset+count])
        expect(page.locator("#provenance")).to_contain_text(first["id"])
        second_context.close()
        self.assertEqual(errors, [], "Uncaught browser errors")


if __name__ == "__main__":
    unittest.main()
