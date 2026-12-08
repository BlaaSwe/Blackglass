"""Verify an isolated packaged lab can import, combine, share, and replay different tapes."""
from contextlib import ExitStack
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from test_market_import import binance_fixture
from test_workshop_browser import open_lab_page, expect, sync_playwright
from quant import Client


ROOT = Path(__file__).resolve().parents[1]


def load_packaging(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "packaging" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture_months(root):
    """Keep the loopback download and refresh test independent of the public network."""
    now = datetime.now(timezone.utc)
    year_month = now.year * 12 + now.month - 1
    months = []
    provider = root / "fixture-provider"
    provider.mkdir()
    for offset in (2, 1):
        year, month = divmod(year_month - offset, 12)
        name = f"{year:04d}-{month + 1:02d}"
        months.append(name)
        for filename, content in binance_fixture("LTCUSDT", name, "5m").items():
            (provider / filename).write_bytes(content)
    year, month = map(int, months[1].split("-"))
    end = int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp())
    (provider / "clock-ms").write_text(str(end * 1000), encoding="utf-8")
    (provider / "sitecustomize.py").write_text("""
from io import BytesIO
import json
from pathlib import Path
import time
import urllib.request
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

original = urllib.request.urlopen
provider = Path(__file__).parent
def urlopen(request, *args, **kwargs):
    url = request if isinstance(request, str) else request.full_url
    address = urlsplit(url)
    if address.hostname == "data.binance.vision":
        path = provider / address.path.rsplit("/", 1)[-1]
        if not path.is_file():
            raise HTTPError(url, 404, "Fixture month is unavailable", None, None)
        return path.open("rb")
    if address.hostname in {"data-api.binance.vision", "api.binance.com"}:
        now = int((provider / "clock-ms").read_text())
        if address.path == "/api/v3/time":
            return BytesIO(json.dumps({"serverTime": now}).encode())
        if address.path == "/api/v3/klines":
            params = {name: values[0] for name, values in parse_qs(address.query).items()}
            assert params["symbol"] == "LTCUSDT" and params["interval"] == "5m", params
            start, end = int(params["startTime"]), int(params["endTime"])
            step = 300_000
            assert start % step == 0 and end < now - now % step, params
            deadline = time.monotonic() + 8
            while not (provider / "allow-feed").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert (provider / "allow-feed").exists(), "Browser test must close the page before releasing live candles"
            with (provider / "requests").open("a", encoding="utf-8") as log:
                print(json.dumps(params), file=log)
            rows = [[opened, "105", "107", "103", "106", "20", opened + step - 1, "2100", 10, "10", "1050", "0"]
                    for opened in range(start, end + 1, step)][:int(params["limit"])]
            return BytesIO(json.dumps(rows).encode())
        raise HTTPError(url, 404, "Unexpected fixture route", None, None)
    return original(request, *args, **kwargs)

urllib.request.urlopen = urlopen
""".lstrip(), encoding="utf-8")
    return months, end, provider, os.pathsep.join(filter(None, (str(provider), os.environ.get("PYTHONPATH"))))


class MultiMarket(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        context = ExitStack()
        cls.addClassCleanup(context.close)
        cls.root = Path(context.enter_context(tempfile.TemporaryDirectory(prefix="blackglass-markets-")))
        for name, content in load_packaging("build_release").source_files().items():
            path = cls.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        cls.fixture_months, cls.fixture_end, cls.provider, fixture_path = fixture_months(cls.root)
        with patch.dict(os.environ, {"PYTHONPATH": fixture_path}):
            cls.url = context.enter_context(load_packaging("smoke").launched_demo(cls.root))
        cls.api = Client(cls.url)
        cls.markets = {m["id"]: m for m in cls.api.call("/api/datasets")["datasets"]}

    def test_api_aligned_sources_and_registered_replay(self):
        self.assertIn("btc-spot-1h", self.markets)
        eth = self.markets["demo-eth-usdt"]
        sol = self.markets["demo-sol-usdt"]
        btc = self.api.call("/api/dataset")
        base = next(t["graph"] for t in self.api.call("/templates.json") if t["id"] == "starter-ema-crossover")
        branch = [
            {"id":"eth", "op":"market_source", "params":{"dataset_id":eth["id"], "field":"close"}},
            {"id":"sol", "op":"market_source", "params":{"dataset_id":sol["id"], "field":"close"}},
        ]
        graph = {**base, "nodes":[*base["nodes"], *branch],
                 "outputs":[*base["outputs"], {"node":"eth","unit":"USDT"}, {"node":"sol","unit":"USDT"}]}
        start = eth["start"]
        bounds = {"start":start, "end":start + 23*3600}
        preview = self.api.call("/api/preview", {"graph":graph, **bounds})
        self.assertEqual(preview["dataset_revision"], btc["revision"])
        self.assertEqual(preview["graph"]["market_bindings"], {m["id"]:m["revision"] for m in [eth, sol]})
        scores = {o["node"]:o["scores"] for o in preview["outputs"]}
        for node, market in (("eth", eth), ("sol", sol)):
            primary = self.api.call("/api/preview", {"graph":{**base,"dataset_id":market["id"]}, **bounds})
            self.assertEqual(scores[node], [row["close"] for row in primary["rows"]])
        selected = {**preview["graph"], "dataset_id":eth["id"], "market_window":{
            key:eth[key] for key in ("start","end","step","revision")}}
        result = self.api.call("/api/backtests", {"graph":selected, "settings":{
            "signal":"side", "start":"2024-01-03", "end":"2024-02-01"}})
        self.assertEqual(result["instrument"], "LOCAL:SPOT:demo-eth-usdt")
        self.assertEqual(result["dataset_revision"], eth["revision"])
        self.assertEqual(result["market"]["quote_currency"], "USDT")
        self.assertGreater(len(result["trades"]), 0)
        self.assertEqual(result["graph"]["market_bindings"], preview["graph"]["market_bindings"])
        stored = self.api.call("/api/backtests/" + result["id"])
        self.assertEqual(stored["native_ledger_sha256"], result["native_ledger_sha256"])

    @unittest.skipUnless(sync_playwright, "Requires Chromium and Playwright")
    def test_import_add_switch_share_and_reload(self):
        for action in ("import", "download", "refresh", "auto-refresh"):
            request = Request(self.url+"/api/datasets/"+action, data=b"{}", headers={"Content-Type":"application/json"})
            with self.assertRaises(HTTPError) as rejected:
                urlopen(request, timeout=5)
            self.assertEqual(rejected.exception.code, 403, action)
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(viewport={"width":1440,"height":920}, accept_downloads=True)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            open_lab_page(page, self.url, "#previewState", "Preview ready")
            page.locator("#range").select_option("0")
            page.locator('button[data-tab="markets"]').click()
            expect(page.locator("#markets")).to_be_visible()
            form = page.locator("#marketImport")
            if not form.is_visible():
                form.locator("xpath=ancestor::details").locator("summary").click()
            source = self.markets["btc-spot-1h"]["start"]
            lines = ["time,open,high,low,close,volume", f"{source},1.08,1.10,1.07,1.09,15",
                     f"{source+7200},1.09,1.13,1.08,1.12,18"]
            page.locator('#marketImport input[name="file"]').set_input_files({
                "name":"eur-usd.csv", "mimeType":"text/csv", "buffer":"\n".join(lines).encode()})
            for name, value in (("base_currency","EUR"),("quote_currency","USD"),("venue","Test FX")):
                page.locator(f'#marketImport input[name="{name}"]').fill(value)
            page.locator("#marketImportSubmit").click()
            expect(page.locator("#marketWorkspaceStatus")).to_contain_text("EUR/USD", timeout=25000)
            expect(page.locator('#marketRows tr[data-market-id="eur-usd"]')).to_have_count(1)
            page.locator('button[data-tab="studio"]').click()
            page.locator("#openMarkets").click()
            expect(page.locator("#marketDialog #marketImport")).to_have_count(0)
            page.locator("#marketTape").select_option("eur-usd")
            expect(page.locator("#marketCoverage")).to_contain_text("1 gaps")
            with page.expect_response(lambda r: r.url.endswith("/api/preview")
                    and any(n["op"] == "market_source" for n in r.request.post_data_json["graph"]["nodes"])) as response:
                page.locator("#marketInput").click()
            data = response.value.json()
            self.assertEqual(data["outputs"][-1]["scores"][:3], [1.09, None, 1.12])
            self.assertEqual(data["graph"]["outputs"][-1]["unit"], "USD")

            page.locator("#openMarkets").click()
            page.locator("#marketTape").select_option("demo-eth-usdt")
            page.locator("#marketPrimary").click()
            expect(page.locator("#openMarkets")).to_have_text("Market · ETH/USDT")
            expect(page.locator("#previewState")).to_contain_text("Preview ready")
            page.get_by_role("button", name="Save revision").click()
            expect(page.locator("#notice")).to_contain_text("Saved")
            page.reload()
            expect(page.locator("#openMarkets")).to_have_text("Market · ETH/USDT")
            expect(page.locator("#previewState")).to_contain_text("Preview ready")
            saved = self.api.call("/api/experiments")["experiments"]
            graph = self.api.call("/api/experiments/" + saved[0]["id"])["graph"]
            self.assertEqual(graph["dataset_id"], "demo-eth-usdt")
            self.assertIn("eur-usd", graph["market_bindings"])
            page.locator("#shareStrategy").click()
            with page.expect_download() as downloaded:
                page.get_by_role("button", name="Download strategy").click()
            shared = json.loads(downloaded.value.path().read_bytes())["graph"]
            self.assertEqual(shared["market_bindings"], graph["market_bindings"])
            self.assertEqual(shared["market_window"], graph["market_window"])
            self.assertEqual(errors, [])

    @unittest.skipUnless(sync_playwright, "Requires Chromium and Playwright")
    def test_workspace_download_and_selected_refresh(self):
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            context = browser.new_context(viewport={"width":1440,"height":920})
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            open_lab_page(page, self.url + "/#markets", "#markets")
            expect(page.locator("#markets")).to_be_visible()
            form = page.locator("#marketDownload")
            if not form.is_visible():
                form.locator("xpath=ancestor::details").locator("summary").click()
            first, _ = self.fixture_months
            for name, value in (("base_currency","LTC"),("quote_currency","USDT"),
                                ("first_month",first),("last_month",first)):
                form.locator(f'[name="{name}"]').fill(value)
            form.locator('[name="timeframe"]').select_option("5m")
            with page.expect_response("**/api/datasets/download") as response:
                page.locator("#marketDownloadSubmit").click()
            self.assertTrue(response.value.ok, response.value.text())
            downloaded = response.value.json()
            self.assertEqual(downloaded["step"], 300)
            self.assertEqual(downloaded["end"], self.fixture_end)
            ident = downloaded["id"]
            original = page.locator(f'#marketRows tr[data-market-id="{ident}"]')
            working = '[data-market-setting="working"]'
            refresh = '[data-market-setting="refresh"]'
            hide_demo = page.locator('#marketRows tr[data-market-id="demo-sol-usdt"]').locator(working)
            expect(original.locator(working)).to_be_checked()
            expect(original.locator(refresh)).not_to_be_checked()
            hide_demo.uncheck()
            page.reload()
            expect(page.locator("#markets")).to_be_visible()
            expect(original.locator(working)).to_be_checked()
            expect(hide_demo).not_to_be_checked()

            csv = "time,open,high,low,close,volume\n" + "\n".join(
                f"{self.fixture_end - 600 + i * 300},{30+i},{32+i},{29+i},{30+i},10" for i in range(3)
            )
            extra = page.request.post(self.url + "/api/datasets/import", headers={"Origin": self.url}, data={
                "id":"five-market-fixture", "instrument":"FIX/USDT", "venue":"Synthetic fixture",
                "base_currency":"FIX", "quote_currency":"USDT", "timeframe":"5m", "csv":csv,
            })
            self.assertTrue(extra.ok, extra.text())
            self.assertEqual(extra.json()["step"], 300)
            page.locator('button[data-tab="studio"]').click()
            page.locator("#openMarkets").click()
            expect(page.locator('#marketTape option[value="demo-sol-usdt"]')).to_have_count(0)
            page.locator("#marketTape").select_option(ident)
            page.locator("#marketPrimary").click()
            expect(page.locator("#openMarkets")).to_have_text("Market · LTC/USDT · 5m")
            expect(page.locator("#previewState")).to_contain_text("Preview ready")
            page.locator("#openMarkets").click()
            page.locator("#marketTape").select_option("demo-eth-usdt")
            expect(page.locator("#marketInput")).to_be_disabled()
            page.locator("#marketTape").select_option("five-market-fixture")
            expect(page.locator("#marketInput")).to_be_enabled()
            with page.expect_response(lambda r: r.url.endswith("/api/preview")
                    and any(n.get("params",{}).get("dataset_id") == "five-market-fixture"
                            for n in r.request.post_data_json["graph"]["nodes"])) as derived:
                page.locator("#marketInput").click()
            self.assertTrue(derived.value.ok, derived.value.text())
            preview = derived.value.json()
            self.assertEqual(preview["window"]["step"], 300)
            self.assertEqual(preview["outputs"][-1]["scores"][-3:], [30, 31, 32])
            page.locator('button[data-tab="markets"]').click()

            requests = []
            def record(request):
                if request.method == "POST" and request.url.endswith("/refresh"):
                    requests.append((request.url, request.post_data_json))
            page.on("request", record)
            cutoff = self.fixture_end + 600
            (self.provider / "clock-ms").write_text(str(cutoff * 1000 + 3000), encoding="utf-8")
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/auto-refresh")) as saved:
                original.locator(refresh).check()
            self.assertTrue(saved.value.ok, saved.value.text())
            self.assertEqual(saved.value.request.post_data_json, {"dataset_id":ident, "enabled":True})
            page.close()
            (self.provider / "allow-feed").touch()
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                entries = self.api.call("/api/datasets/auto-refresh")["entries"]
                if entries and entries[0]["dataset_id"] != ident:
                    break
                time.sleep(0.15)
            else:
                self.fail(f"The server did not auto-refresh with every browser page closed: {entries}")
            self.assertEqual(len(entries), 1)
            successor = entries[0]["dataset_id"]
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", record)
            open_lab_page(page, self.url + "/#markets", "#markets")
            original = page.locator(f'#marketRows tr[data-market-id="{ident}"]')
            selected = page.locator('#marketRows tr:has([data-market-setting="refresh"]:checked)')
            expect(selected).to_have_count(1, timeout=22000)
            expect(selected.locator("strong")).to_have_text("LTC/USDT")
            expect(original.locator(refresh)).not_to_be_checked(timeout=22000)
            newer = self.api.call("/api/datasets/" + selected.get_attribute("data-market-id"))
            self.assertEqual(newer["id"], successor)
            self.assertEqual(newer["end"], cutoff)
            self.assertEqual(newer["observed"], downloaded["observed"] + 2)
            self.assertEqual([a["month"] for a in newer["archives"]], [first])
            self.assertEqual(requests, [], "Background refresh must continue without a browser refresh POST")
            feed_calls = [json.loads(line) for line in (self.provider / "requests").read_text().splitlines()]
            self.assertEqual(len(feed_calls), 1)
            self.assertEqual(int(feed_calls[0]["startTime"]), self.fixture_end * 1000)
            self.assertEqual(int(feed_calls[0]["endTime"]), cutoff * 1000 - 1)
            expect(selected.locator(working)).to_be_checked()
            expect(original.locator(working)).not_to_be_checked()
            self.assertEqual(self.api.call("/api/datasets/" + ident)["revision"], downloaded["revision"])

            page.reload()
            expect(page.locator("#markets")).to_be_visible()
            expect(selected.locator(working)).to_be_checked()
            expect(original.locator(working)).not_to_be_checked()
            page.locator("#marketFilter").select_option("refresh")
            expect(page.locator("#marketRows tr[data-market-id]")).to_have_count(1)
            with page.expect_response("**/api/datasets/refresh") as response:
                page.locator("#refreshSelectedMarkets").click()
            self.assertTrue(response.value.ok, response.value.text())
            result = response.value.json()
            self.assertEqual(requests, [(self.url + "/api/datasets/refresh", {"dataset_id": newer["id"]})])
            self.assertFalse(result["changed"])
            self.assertEqual(result["previous_id"], newer["id"])
            self.assertEqual(len((self.provider / "requests").read_text().splitlines()), 1)

            page.locator('button[data-tab="studio"]').click()
            page.locator("#openMarkets").click()
            expect(page.locator("#marketTape")).to_have_value(ident)
            expect(page.locator(f'#marketTape option[value="{newer["id"]}"]')).to_have_count(1)
            page.locator("#manageMarkets").click()
            expect(page.locator("#markets")).to_be_visible()
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/auto-refresh")) as saved:
                selected.locator(refresh).click()
            self.assertTrue(saved.value.ok, saved.value.text())
            self.assertEqual(saved.value.request.post_data_json, {"dataset_id":newer["id"], "enabled":False})
            self.assertEqual(errors, [])

    @unittest.skipUnless(sync_playwright, "Requires Chromium and Playwright")
    def test_registered_spot_currency_axes_and_saved_trade(self):
        def csv(price):
            rows = ["time,open,high,low,close,volume"]
            for i in range(24 * 10):
                level = price + i / 10_000
                rows.append(f"{1704326400 + i * 3600},{level},{level + .01},{level - .01},{level},10")
            return "\n".join(rows)

        fixture = {
            "version": 1, "name": "Mixed-currency chart fixture", "dataset_id": "eth-eur",
            "nodes": [
                {"id": "primary", "op": "source", "inputs": [], "params": {"field": "close"}},
                {"id": "same", "op": "market_source", "inputs": [], "params": {"field": "close", "dataset_id": "sol-eur"}},
                {"id": "other", "op": "market_source", "inputs": [], "params": {"field": "close", "dataset_id": "demo-eth-usdt"}},
            ],
            "outputs": [
                {"node": "primary", "name": "Primary close", "unit": "EUR", "band": 0, "role": "entry"},
                {"node": "same", "name": "Same quote", "unit": "EUR", "band": 0},
                {"node": "other", "name": "Different quote", "unit": "USDT", "band": 0},
            ],
        }
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(viewport={"width": 1500, "height": 920})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            for base, quote, level in [("ETH", "EUR", 2200), ("SOL", "EUR", 100)]:
                response = page.request.post(self.url + "/api/datasets/import", headers={"Origin": self.url}, data={
                    "id": f"{base}-{quote}".lower(), "instrument": f"{base}/{quote}", "venue": "Synthetic fixture",
                    "base_currency": base, "quote_currency": quote, "timestamp_convention": "open", "csv": csv(level),
                })
                self.assertTrue(response.ok, response.text())
            self.api.call("/api/experiments/eur-chart-fixture", {"graph": fixture, "expected_revision": 0}, "PUT")
            open_lab_page(page, self.url + "/#studio", '#picker option[value="saved/eur-chart-fixture"]')
            page.locator("#picker").select_option("saved/eur-chart-fixture")
            expect(page.locator("#previewState")).to_contain_text("Preview ready")
            chart = page.locator("#studioCharts")
            expect(chart).to_contain_text("ETH/EUR spot")
            chart.get_by_role("button", name="Axes", exact=True).click()
            expect(chart.get_by_label("Plot for Primary close")).to_have_value("price")
            expect(chart.get_by_label("Plot for Same quote")).to_have_value("price")
            expect(chart.get_by_label("Plot for Different quote")).to_have_value("currency:USDT")

            page.goto(self.url + "/#backtest")
            page.locator('#bt-graph option[value="eur-chart-fixture"]').wait_for(state="attached")
            page.locator("#bt-graph").select_option("eur-chart-fixture")
            expect(page.locator("#bt-status")).to_contain_text("Ready")
            expect(page.locator(".bt-instrument")).to_have_text("ETH/EUR spot · 1h")
            expect(page.get_by_text("Starting cash (EUR)", exact=True)).to_be_visible()
            page.locator("#bt-run").click()
            expect(page.locator("#bt-status")).to_contain_text("closed trades", timeout=20000)
            expect(page.locator(".btc-plot-name")).to_have_text("ETH/EUR spot · 1h")
            expect(page.get_by_role("columnheader", name="Entry EUR")).to_be_visible()
            expect(page.locator(".bt-inspector strong")).to_contain_text("ETH")
            expect(page.locator(".bt-inspector")).to_contain_text("EUR")
            page.reload()
            expect(page.locator(".btc-plot-name")).to_have_text("ETH/EUR spot · 1h", timeout=20000)
            self.assertEqual(errors, [])
