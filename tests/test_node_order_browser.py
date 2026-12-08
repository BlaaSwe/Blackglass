"""Exercise graph placement and library search against an isolated release server."""
import json
import unittest
from itertools import combinations

from test_workshop_browser import temporary_lab

try:
    from playwright.sync_api import Error as BrowserError, expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright, "Requires Playwright and Chromium")
class NodeOrder(unittest.TestCase):
    def test_arrange_import_undo_and_custom_library(self):
        with temporary_lab() as (base, _), sync_playwright() as pw:
            try:
                browser = pw.chromium.launch()
            except BrowserError as exc:
                if "Executable doesn't exist" in str(exc):
                    self.skipTest("Install Chromium for the optional browser test")
                raise
            with browser:
                page = browser.new_page(viewport={"width": 1500, "height": 1000})
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.on("dialog", lambda dialog: dialog.accept())
                page.goto(base)
                expect(page.locator("#previewState")).to_contain_text("Preview ready", timeout=25000)
                editor = page.locator("#editor")
                op = "user.order-test.v1"
                definition = {"name":"Fixture formula", "expression":"x", "inputs":["x"],
                              "params":[], "description":"Pass the input through.", "unit":"USDT", "band":0}
                specs = [
                    ("composite", "where", ["condition", "fast", "slow"], {}),
                    ("volume", "source", [], {"field":"volume"}),
                    ("slow", "ema", ["price"], {"window":14}), ("condition", "gt", ["fast", "slow"], {}),
                    ("volume_copy", op, ["volume"], {}), ("price", "source", [], {"field":"close"}),
                    ("fast", "ema", ["price"], {"window":5})]
                graph = {"version":1,"name":"Node layout fixture","custom_nodes":{op:definition},
                         "outputs":[{"node":node, "name":node, "unit":"USDT","band":0}
                                    for node in ("composite","volume_copy")],
                         "nodes":[{"id":key,"op":name,"inputs":inputs,"params":params,"x":7, "y":11}
                                  for key,name,inputs,params in specs]}

                def load_graph(data):
                    page.locator("#importFile").set_input_files({
                        "name":"layout.json","mimeType":"application/json","buffer":json.dumps(data).encode()})
                    expect(editor.get_by_label("Graph name")).to_have_value(data["name"])

                def positions():
                    return editor.locator(".qe-node").evaluate_all("""nodes => Object.fromEntries(nodes.map(n => {
                      const m = new DOMMatrix(n.style.transform);
                      return [n.dataset.id, [m.e, m.f, n.offsetWidth, n.offsetHeight]];
                    }))""")

                def check_rects(rects):
                    for (a,(ax,ay,aw,ah)), (b,(bx,by,bw,bh)) in combinations(rects.items(), 2):
                        self.assertTrue(ax + aw < bx or bx + bw < ax or ay + ah < by or by + bh < ay, (a,b))

                load_graph(graph)
                initial = positions()
                self.assertEqual({tuple(p[:2]) for p in initial.values()}, {(7,11)})
                arrange = editor.get_by_role("button", name="Arrange nodes by dependency")
                arrange.click()
                placed = positions()
                check_rects(placed)
                for key, _, inputs, _ in specs:
                    self.assertTrue(all(placed[src][0] < placed[key][0] for src in inputs))
                self.assertGreater(placed["volume"][1], max(placed[k][1] for k in ("fast","slow","composite")))
                current = page.evaluate("JSON.parse(localStorage.getItem('btc-quant-lab.workspace.v1')).graph")
                for old, new in zip(graph["nodes"], current["nodes"], strict=True):
                    self.assertEqual({k:v for k,v in new.items() if k not in ("x","y")},
                                     {k:v for k,v in old.items() if k not in ("x","y")})
                self.assertEqual(current["outputs"], graph["outputs"])
                self.assertEqual(current["custom_nodes"], graph["custom_nodes"])
                arrange.click()
                page.get_by_role("button", name="Undo graph edit").click()
                self.assertEqual(positions(), initial)
                page.get_by_role("button", name="Redo graph edit").click()
                self.assertEqual(positions(), placed)
                page.reload()
                expect(editor.get_by_label("Graph name")).to_have_value(graph["name"])
                self.assertEqual(positions(), placed)
                graph["name"] = "Automatic placement"
                for n in graph["nodes"]:
                    del n["x"], n["y"]
                load_graph(graph)
                self.assertEqual(positions(), placed)

                if not editor.get_by_role("searchbox").is_visible():
                    editor.get_by_role("button", name="Toggle node library").click()
                ops = editor.locator(".qe-operations")
                self.assertEqual(ops.locator("summary").all_text_contents()[:3], ["Inputs","Custom","Filters"])
                self.assertEqual(ops.locator("details").first.locator(".qe-item").first.inner_text(), "Market series")
                entry = editor.get_by_role("button", name="Add Entry signal", exact=True)
                exit_condition = editor.get_by_role("button", name="Add Exit condition", exact=True)
                expect(entry).to_be_visible()
                expect(exit_condition).to_be_visible()
                purpose = editor.get_by_label("Node purpose")
                purpose.select_option("exit")
                expect(entry).to_have_count(0)
                expect(exit_condition).to_be_visible()
                expect(ops.get_by_role("button", name="Add Greater than")).to_be_visible()
                expect(ops.get_by_role("button", name="Add Rolling correlation")).to_be_visible()
                expect(ops.get_by_role("button", name="Add Triple-barrier first touch")).to_have_count(0)
                purpose.select_option("modifier")
                expect(ops.get_by_role("button", name="Add Choose by condition")).to_be_visible()
                expect(ops.get_by_role("button", name="Add Scale")).to_be_visible()
                purpose.select_option("stop")
                expect(ops.get_by_role("button", name="Add Rolling maximum")).to_be_visible()
                purpose.select_option("all")
                editor.get_by_role("searchbox").fill("entry signals")
                expect(entry).to_be_visible()
                expect(exit_condition).to_have_count(0)
                editor.get_by_role("searchbox").fill("fixture formula")
                result = ops.get_by_role("button", name="Add Fixture formula · v1 (in graph)")
                expect(result).to_be_visible()
                result.click()
                self.assertEqual(len(positions()), len(placed) + 1)
                check_rects(positions())
                self.assertEqual(errors, [])
