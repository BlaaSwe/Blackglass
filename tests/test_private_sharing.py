"""Transfer actual downloaded files between two independent local Quant Lab installations."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_research_api as service
from test_workshop_browser import open_lab_page
try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(PROJECT))
from quant import Client
from market_archive import active_path


@contextmanager
def independent_lab(folder):
    files = runpy.run_path(str(PROJECT/"packaging/build_release.py"))["source_files"]()
    for relative, content in files.items():
        target = folder/relative
        target.parent.mkdir(parents=True,exist_ok=True)
        target.write_bytes(content)
    (folder/"data").mkdir()
    shutil.copyfile(active_path(PROJECT/"data"),folder/"data/market.parquet")
    native = "quant-replay"+(".exe" if os.name=="nt" else "")
    (folder/"target/release").mkdir(parents=True)
    shutil.copy2(PROJECT/"target/release"/native,folder/"target/release"/native)
    with patch.object(service,"ROOT",folder),service.server(folder) as research:
        yield Client(research.split("/api/")[0])


@unittest.skipUnless(sync_playwright and service.BINARY.is_file(),"Requires Playwright and a release build")
class PrivateSharing(unittest.TestCase):
    def test_indicator_and_strategy_between_independent_labs(self):
        key = "private-slope"
        definition = {"name":"Private slope","inputs":["price"],"params":[],"unit":"%","band":0,
                      "expression":"100 * log(price / lag(price, 1))","description":"One-bar change"}
        graph = {"version":1,"name":"Slope strategy","nodes":[
            {"id":"p","op":"source","inputs":[],"params":{"field":"close"}},
            {"id":"side","op":"user.private-slope.v1","inputs":["p"],"params":{}}],
            "outputs":[{"node":"side","name":"Direction","band":0,"unit":"%"}]}
        with tempfile.TemporaryDirectory() as work, independent_lab(Path(work)/"author") as author, \
                independent_lab(Path(work)/"recipient") as recipient, sync_playwright() as pw, pw.chromium.launch() as browser:
            for lab, node in [(author,definition),(recipient,{**definition,"expression":"-price"})]:
                lab.call("/api/nodes/"+key,{"definition":node,"expected_revision":0},"PUT")
            author.call("/api/experiments/slope",{"graph":graph,"expected_revision":0},"PUT")
            sender, receiver = browser.new_page(accept_downloads=True), browser.new_page(accept_downloads=True)
            errors = []
            for page in (sender,receiver):
                page.on("pageerror",lambda e: errors.append(str(e)))

            def download(page, label, name):
                with page.expect_download() as downloaded:
                    page.get_by_role("button",name=label,exact=True).click()
                path = Path(work)/name
                downloaded.value.save_as(path)
                return path,json.loads(path.read_bytes())

            open_lab_page(sender, author.url + "/#backtest", '#bt-graph option[value="slope"]')
            sender.locator("#bt-graph").select_option("slope")
            expect(sender.locator("#bt-status")).to_contain_text("Ready")
            for field,value in (("start","2024-04-02"),("end","2024-04-10"),("fee_bps","7"),("stop_pct","1.4")):
                sender.locator("#bt-"+field).fill(value)
            sender.locator("#bt-run").click()
            expect(sender.locator("#bt-status")).to_contain_text("closed trades",timeout=30000)
            expected = author.call("/api/backtests/"+sender.locator("#bt-history").input_value())
            self.assertGreater(len(expected["trades"]),0)
            sender.locator("#bt-share").click()
            strategy, payload = download(sender,"Download strategy","strategy.quant.json")
            self.assertEqual(payload["backtest"]["fee_bps"],7)
            self.assertEqual(payload["graph"]["custom_nodes"]["user.private-slope.v1"]["expression"],definition["expression"])
            sender.get_by_role("button", name="Close sharing", exact=True).click()
            open_lab_page(sender, author.url + "/#workshop", '[data-w="library"] option[value="private-slope"]')
            sender.locator('[data-w="library"]').select_option(key)
            sender.locator('[data-w="share"]').click()
            indicator, payload = download(sender,"Download indicator","indicator.quant.json")
            self.assertEqual(payload["definition"]["expression"],definition["expression"])
            sender.get_by_role("button", name="Close sharing", exact=True).click()

            open_lab_page(receiver, recipient.url + "/#studio", "#previewState", "Preview ready")
            receiver.locator("#shareStrategy").click()
            receiver.locator("#shareFile").set_input_files(str(strategy))
            confirm = receiver.get_by_role("button",name="Import strategy",exact=True)
            expect(confirm).to_be_enabled()
            self.assertEqual(recipient.call("/api/experiments")["experiments"],[])
            confirm.click()
            receiver.wait_for_function("() => !document.querySelector('#shareDialog')?.open")
            saved, = recipient.call("/api/experiments")["experiments"]
            imported = recipient.call("/api/experiments/"+saved["id"])["graph"]
            self.assertEqual(imported["backtest_defaults"]["stop_pct"],1.4)
            self.assertEqual(recipient.call("/api/nodes/"+key)["definition"]["expression"],"-price")
            self.assertEqual(len(recipient.call("/api/nodes")["nodes"]),1)

            # A fresh browser with empty preferences exercises the saved strategy's own setup.
            clean = browser.new_page()
            clean.on("pageerror",lambda e: errors.append(str(e)))
            open_lab_page(clean, recipient.url + "/#backtest", f'#bt-graph option[value="{saved["id"]}"]')
            clean.locator("#bt-graph").select_option(saved["id"])
            expect(clean.locator("#bt-fee_bps")).to_have_value("7")
            expect(clean.locator("#bt-start")).to_have_value("2024-04-02")
            clean.locator("#bt-run").click()
            expect(clean.locator("#bt-status")).to_contain_text("closed trades",timeout=30000)
            actual = recipient.call("/api/backtests/"+clean.locator("#bt-history").input_value())
            for field in ("settings","signal_values","signals","trades","equity","summary","native_ledger_sha256"):
                self.assertEqual(expected[field],actual[field],field)

            open_lab_page(receiver, recipient.url + "/#workshop", '[data-w="library"] option[value="private-slope"]')
            receiver.locator('[data-w="share"]').click()
            receiver.locator("#shareFile").set_input_files(str(indicator))
            confirm = receiver.get_by_role("button",name="Import indicator",exact=True)
            expect(confirm).to_be_enabled()
            self.assertEqual(len(recipient.call("/api/nodes")["nodes"]),1)
            confirm.click()
            receiver.wait_for_function("() => !document.querySelector('#shareDialog')?.open")
            nodes = recipient.call("/api/nodes")["nodes"]
            self.assertEqual(len(nodes),2)
            new, = [n for n in nodes if n["id"]!=key]
            self.assertEqual(new["definition"]["expression"],definition["expression"])
            graph["nodes"][1]["op"] = new["op"]
            self.assertTrue(recipient.call("/api/validate",{"graph":graph})["valid"])
            self.assertFalse(errors,errors)


if __name__=="__main__":
    unittest.main()
