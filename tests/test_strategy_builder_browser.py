"""Verify strategy recipes, node editing and the Backtest handoff through Chromium."""
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from test_multi_market_browser import load_packaging
from test_workshop_browser import open_lab_page, expect, sync_playwright


@unittest.skipUnless(sync_playwright, "Requires Chromium and Playwright")
class StrategyBuilderBrowser(unittest.TestCase):
    def blank_strategy(self, context):
        root = Path(context.enter_context(TemporaryDirectory(prefix="blackglass-strategy-")))
        for name, content in load_packaging("build_release").source_files().items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        url = context.enter_context(load_packaging("smoke").launched_demo(root))
        pw = context.enter_context(sync_playwright())
        browser = context.enter_context(pw.chromium.launch())
        page = browser.new_page(viewport={"width": 1500, "height": 1000})
        page.set_default_timeout(10000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        open_lab_page(page, url + "/#studio", "#previewState", "Preview ready")
        page.locator("summary[title='Graph actions']").click()
        page.locator("#blank").click()
        return page, errors

    def test_build_edit_and_backtest_an_exit(self):
        with ExitStack() as context:
            page, errors = self.blank_strategy(context)
            page.get_by_role("button", name="Strategy Builder", exact=True).click()
            pane = page.locator("#strategyPanel")
            entry = pane.locator('[data-strategy-role="entry"]')
            exit_rule = pane.locator('[data-strategy-role="exit"]')
            expect(pane).to_be_visible()
            entry.get_by_role("button", name="Build entry signal").click()
            entry.get_by_role("button", name="Add rule").click()
            expect(entry.get_by_label("Entry signal", exact=True)).not_to_have_value("")
            exit_rule.get_by_role("button", name="Build exit condition").click()
            exit_rule.get_by_label("EMA window (bars)").fill("8")
            exit_rule.get_by_role("button", name="Add rule").click()
            exit_id = exit_rule.get_by_label("Exit condition", exact=True).input_value()
            self.assertTrue(exit_id)
            expect(exit_rule.locator(".strategy-rule-meta")).to_contain_text("exit triggers in preview")

            exit_rule.get_by_text("Edit nodes", exact=True).click()
            exit_rule.get_by_role("button", name="Edit Exit EMA", exact=True).click()
            window = page.locator("#editor").get_by_label("Window (bars)", exact=True)
            expect(window).to_have_value("8")
            expect(window).to_be_focused()
            window.fill("10")
            window.press("Tab")
            expect(exit_rule.locator(".strategy-rule-meta")).to_contain_text("exit triggers in preview")

            page.evaluate("""() => localStorage.setItem(
                'quant-lab.backtest.settings.v1.btc-spot-1h.draft.Untitled experiment',
                JSON.stringify({exit_signal:null, start:'2024-02-02', end:'2024-04-01', fee_bps:7})
            )""")
            pane.get_by_role("button", name="Backtest this setup", exact=True).click()
            expect(page.locator("#bt-exit_signal")).to_have_value(exit_id)
            expect(page.locator("#bt-fee_bps")).to_have_value("7")
            with page.expect_response(lambda response: response.url.endswith("/api/backtests")
                                      and response.request.method == "POST", timeout=25000) as response:
                page.get_by_role("button", name="Run backtest", exact=True).click()
            result = response.value.json()
            self.assertTrue(response.value.ok, result)
            self.assertEqual(result["settings"]["exit_signal"], exit_id)
            self.assertEqual(next(n for n in result["graph"]["nodes"] if n.get("name") == "Exit EMA")["params"]["window"], 10)
            self.assertTrue(any(trade["reason"] == "graph exit" for trade in result["trades"]))

            page.get_by_role("button", name="Edit exit in Studio", exact=True).click()
            expect(page.locator("#studio")).to_be_visible()
            expect(page.locator("#editor .qe-node[data-active='true']")).to_contain_text("Close crosses below EMA")
            page.get_by_role("button", name="Save revision", exact=True).click()
            expect(page.locator("#rev")).to_contain_text("r1")
            page.reload(wait_until="commit")
            expect(exit_rule.get_by_label("Exit condition", exact=True)).to_have_value(exit_id)
            self.assertEqual(errors, [])

    def test_build_from_market_data_and_calculation_with_library_shortcuts(self):
        with ExitStack() as context:
            page, errors = self.blank_strategy(context)
            editor = page.locator("#editor")
            library = editor.get_by_role("button", name="Toggle node library")
            search = editor.get_by_role("searchbox")

            def open_library():
                if not search.is_visible():
                    library.click()

            open_library()
            editor.get_by_role("button", name="Add Market series", exact=True).click()
            source = editor.locator(".qe-node[data-active='true']")
            expect(source).to_contain_text("close")
            close_id = source.get_attribute("data-id")

            open_library()
            search.fill("Wilder RSI")
            editor.get_by_role("button", name="Add Wilder RSI", exact=True).click()
            editor.get_by_role("button", name="Inspect Wilder RSI", exact=True).click()
            rsi = editor.locator(".qe-node[data-active='true']")
            rsi_id = rsi.get_attribute("data-id")
            editor.get_by_label("Series", exact=True).select_option(close_id)
            window = editor.get_by_label("Window (bars)", exact=True)
            window.fill("8")
            window.press("Tab")

            pane = page.locator("#strategyPanel")
            entry = pane.locator('[data-strategy-role="entry"]')
            exit_rule = pane.locator('[data-strategy-role="exit"]')
            open_library()
            search.fill("")
            editor.get_by_role("button", name="Add Entry signal", exact=True).click()
            expect(entry.get_by_role("combobox", name="Recipe", exact=True)).to_have_value("signal-threshold")
            expect(entry.get_by_role("combobox", name="Series", exact=True)).to_have_value(rsi_id)
            expect(entry.get_by_role("combobox", name="Position when condition is true", exact=True)).to_have_value("long")
            expect(entry.get_by_role("combobox", name="When series is", exact=True)).to_have_value("above")
            entry.get_by_label("Level", exact=True).fill("55")
            entry.get_by_role("button", name="Add rule", exact=True).click()
            entry_assignment = entry.get_by_label("Entry signal", exact=True)
            expect(entry_assignment).not_to_have_value("")
            entry_id = entry_assignment.input_value()

            if search.is_visible():
                library.click()
            editor.get_by_role("button", name="Inspect Wilder RSI", exact=True).click()
            open_library()
            editor.get_by_role("button", name="Add Exit condition", exact=True).click()
            expect(exit_rule.get_by_role("combobox", name="Recipe", exact=True)).to_have_value("series-threshold")
            expect(exit_rule.get_by_role("combobox", name="Series", exact=True)).to_have_value(rsi_id)
            expect(exit_rule.get_by_role("combobox", name="Direction", exact=True)).to_have_value("below")
            expect(exit_rule.get_by_role("combobox", name="Fire", exact=True)).to_have_value("condition")
            exit_rule.get_by_label("Level", exact=True).fill("45")
            exit_rule.get_by_role("button", name="Add rule", exact=True).click()
            exit_assignment = exit_rule.get_by_label("Exit condition", exact=True)
            expect(exit_assignment).not_to_have_value("")
            exit_id = exit_assignment.input_value()
            expect(exit_rule.locator(".strategy-rule-meta")).to_contain_text("exit triggers in preview")

            pane.get_by_role("button", name="Backtest this setup", exact=True).click()
            expect(page.locator("#bt-signal")).to_have_value(entry_id)
            expect(page.locator("#bt-exit_signal")).to_have_value(exit_id)
            with page.expect_response(lambda response: response.url.endswith("/api/backtests")
                                      and response.request.method == "POST", timeout=25000) as response:
                page.get_by_role("button", name="Run backtest", exact=True).click()
            result = response.value.json()
            self.assertTrue(response.value.ok, result)
            self.assertEqual(result["settings"]["signal"], entry_id)
            self.assertEqual(result["settings"]["exit_signal"], exit_id)
            self.assertEqual({output["role"]: output["node"] for output in result["graph"]["outputs"]},
                             {"entry": entry_id, "exit": exit_id})
            calculation = next(node for node in result["graph"]["nodes"] if node["id"] == rsi_id)
            self.assertEqual(calculation["inputs"], [close_id])
            self.assertEqual(calculation["params"]["window"], 8)
            self.assertTrue(any(trade["reason"] == "graph exit" for trade in result["trades"]))
            self.assertEqual(errors, [])

    def test_compound_series_rules_match_comparisons_and_drive_replay(self):
        with ExitStack() as context:
            page, errors = self.blank_strategy(context)
            editor = page.locator("#editor")
            search = editor.get_by_role("searchbox")
            library = editor.get_by_role("button", name="Toggle node library")

            def open_library(term):
                if not search.is_visible():
                    library.click()
                search.fill(term)

            def add_node(name, window=None):
                open_library(name)
                editor.get_by_role("button", name="Add " + name, exact=True).click()
                node_id = editor.locator(".qe-node[data-active='true']").get_attribute("data-id")
                if window is not None:
                    editor.get_by_role("button", name="Inspect " + name, exact=True).click()
                    editor.get_by_label("Series", exact=True).select_option(close_id)
                    field = editor.get_by_label("Window (bars)", exact=True)
                    field.fill(str(window))
                    field.press("Tab")
                return node_id

            close_id = add_node("Market series")
            ema_id = add_node("Exponential moving average", 12)
            rsi_id = add_node("Wilder RSI", 8)
            pane = page.locator("#strategyPanel")

            def compound(role, title, direction, level, match):
                open_library("")
                editor.get_by_role("button", name="Add " + title, exact=True).click()
                rule = pane.locator(f'[data-strategy-role="{role}"]')
                form = rule.locator("form")
                form.get_by_role("combobox", name="Series", exact=True).select_option(close_id)
                summary = form.get_by_text("Advanced conditions", exact=True)
                first_compare = form.get_by_role("combobox", name="Compare first condition to", exact=True)
                expect(first_compare).to_be_hidden()
                summary.click()
                expect(first_compare).to_have_value("level")
                first_compare.select_option("series")
                form.get_by_role("combobox", name="Comparison series", exact=True).select_option(ema_id)
                form.get_by_role("button", name="Add condition", exact=True).click()
                second = form.get_by_role("group", name="Condition 2", exact=True)
                second.get_by_role("combobox", name="Series", exact=True).select_option(rsi_id)
                second.get_by_role("combobox", name="Direction", exact=True).select_option(direction)
                second.get_by_role("combobox", name="Compare to", exact=True).select_option("level")
                second.get_by_label("Level", exact=True).fill(str(level))
                form.get_by_role("combobox", name="Match", exact=True).select_option(match)
                form.get_by_role("combobox", name="Fire", exact=True).select_option("condition")
                form.get_by_role("button", name="Add rule", exact=True).click()
                assigned = rule.get_by_label(title, exact=True)
                expect(assigned).not_to_have_value("")
                return assigned.input_value()

            entry_id = compound("entry", "Entry signal", "above", 55, "all")
            exit_id = compound("exit", "Exit condition", "below", 45, "any")
            pane.get_by_role("button", name="Backtest this setup", exact=True).click()
            expect(page.locator("#bt-signal")).to_have_value(entry_id)
            expect(page.locator("#bt-exit_signal")).to_have_value(exit_id)
            with page.expect_response(lambda response: response.url.endswith("/api/backtests")
                                      and response.request.method == "POST", timeout=25000) as response:
                page.get_by_role("button", name="Run backtest", exact=True).click()
            result = response.value.json()
            self.assertTrue(response.value.ok, result)
            graph = result["graph"]
            outputs = {output["role"]: output["node"] for output in graph["outputs"]}
            self.assertEqual(outputs, {"entry": entry_id, "exit": exit_id})
            operations = {node["id"]: node["op"] for node in graph["nodes"]}
            self.assertEqual(operations[entry_id], "and")
            self.assertEqual(operations[exit_id], "or")
            for name, node in [("Close", close_id), ("EMA", ema_id), ("RSI", rsi_id)]:
                graph["outputs"].append({"node": node, "name": name, "band": 0})

            def timestamp(key):
                return int(datetime.fromisoformat(result["settings"][key]).replace(tzinfo=timezone.utc).timestamp())

            first = timestamp("start") + result["step_ms"] // 1000
            preview = page.request.post(page.evaluate("location.origin") + "/api/preview", data={
                "graph": graph, "start": first, "end": timestamp("end"), "response_format": "compact",
            })
            self.assertTrue(preview.ok, preview.text() if not preview.ok else "")
            measured = {output["node"]: output for output in preview.json()["outputs"]}
            for node in [entry_id, exit_id]:
                self.assertEqual(measured[node].get("decision_lookahead", measured[node].get("lookahead")), 0)
            entries = exits = 0
            for close, ema, rsi, entry, exit_ in zip(*(measured[node]["scores"] for node in
                                                    [close_id, ema_id, rsi_id, entry_id, exit_id]), strict=True):
                if None in (close, ema, rsi):
                    continue
                self.assertEqual(entry, int(close > ema and rsi > 55))
                self.assertEqual(exit_, int(close < ema or rsi < 45))
                entries += entry
                exits += exit_
            self.assertGreater(entries, 0)
            self.assertGreater(exits, 0)
            graph_exits = [trade for trade in result["trades"] if trade["reason"] == "graph exit"]
            self.assertTrue(graph_exits)
            for trade in graph_exits:
                row = (trade["exit_decision_ms"] - first * 1000) // result["step_ms"]
                self.assertEqual(measured[exit_id]["scores"][row], 1)
            self.assertEqual(errors, [])
