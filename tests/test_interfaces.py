"""Exercise the CLI and MCP against the compiled server in an isolated temporary project."""

import concurrent.futures
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from quant import APIError, Client


class Interfaces(unittest.TestCase):
    def test_btc_secondary_refresh_and_restart(self):
        from market_import import import_document

        executable = PROJECT / "target/release" / (
            "btc-quant-lab.exe" if os.name == "nt" else "btc-quant-lab"
        )
        if not executable.is_file():
            self.skipTest("Build the release server first")

        @contextmanager
        def serve(root, binary):
            server = subprocess.Popen(
                [str(binary), "--root", str(root), "--port", "0", "--python", sys.executable],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                address = server.stdout.readline().strip().split()[-1]
                yield Client(address)
            finally:
                server.terminate()
                server.communicate(timeout=10)

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "data").mkdir()
            (root / "web").mkdir()
            binary = Path(shutil.copy2(executable, root / executable.name))
            (root / "data/market.json").write_text(json.dumps({
                "start": 0, "step": 3600, "source": "fixture",
                "columns": {f: [100, 101, 102] for f in ("open", "high", "low", "close", "volume")},
            }))
            dataset = import_document({
                "id": "eth-usdt", "instrument": "ETH/USDT", "venue": "Synthetic fixture",
                "base_currency": "ETH", "quote_currency": "USDT",
                "csv": "time,open,high,low,close,volume\n0,20,20,20,20,1\n10800,24,24,24,24,1\n",
            }, root)
            (root / "refresh_data.py").write_text(
                "import json\n"
                "from pathlib import Path\n"
                "from sys import argv\n"
                "path = Path(argv[-1])\n"
                "tape = json.loads(path.read_bytes())\n"
                "for column in tape['columns'].values():\n"
                "    column.append(103)\n"
                "path.write_text(json.dumps(tape))\n"
                "print(json.dumps({'added':1,'last':10800}))\n"
            )
            graph = {
                "version": 1, "name": "ETH with BTC input", "dataset_id": dataset["id"],
                "nodes": [{"id": "btc", "op": "market_source", "params": {"dataset_id": "btc-spot-1h"}}],
                "outputs": [{"node": "btc"}],
            }
            with serve(root, binary) as api:
                old_rev = api.call("/api/dataset")["revision"]
                before = api.call("/api/preview", {"graph": graph})
                self.assertEqual(before["outputs"][0]["scores"], [100, 101, 102, None])
                saved = api.call("/api/experiments/eth-with-btc", {"graph": graph, "expected_revision": 0}, "PUT")
                self.assertEqual(saved["graph"]["market_bindings"]["btc-spot-1h"], old_rev)
                self.assertFalse((root / "data/market-tapes" / (old_rev + ".parquet")).exists())
                updated = api.call("/api/refresh", {})
                self.assertNotEqual(updated["dataset"]["revision"], old_rev)
                self.assertTrue((root / "data/market-tapes" / (old_rev + ".parquet")).is_file())
                pinned = api.call("/api/preview", {"graph": saved["graph"]})
                self.assertEqual(pinned["graph_hash"], before["graph_hash"])
                self.assertEqual(pinned["outputs"], before["outputs"])
                self.assertEqual(api.call("/api/preview", {"graph": graph})["outputs"][0]["scores"], [100, 101, 102, 103])
            with serve(root, binary) as api:
                saved = api.call("/api/experiments/eth-with-btc")
                pinned = api.call("/api/preview", {"graph": saved["graph"]})
                self.assertEqual(pinned["graph_hash"], before["graph_hash"])
                self.assertEqual(pinned["outputs"], before["outputs"])

    def check_registered_market_pins(self, api, root):
        from market_import import import_document

        dataset = import_document({
            "id": "eth-usdt", "instrument": "ETH/USDT", "venue": "Synthetic fixture",
            "base_currency": "ETH", "quote_currency": "USDT",
            "csv": "time,open,high,low,close,volume\n3600,20,20,20,20,1\n10800,24,24,24,24,1\n",
        }, root)
        graph = {
            "version": 1, "name": "Multi-market API fixture", "dataset_id": "eth-usdt",
            "nodes": [
                {"id": "eth", "op": "source"},
                {"id": "btc", "op": "market_source", "params": {"dataset_id": "btc-spot-1h"}},
            ],
            "outputs": [{"node": "eth"}, {"node": "btc"}],
        }
        checked = api.call("/api/validate", {"graph": graph})
        preview = api.call("/api/preview", {"graph": graph, "response_format": "compact"})
        self.assertEqual(preview["dataset"]["revision"], dataset["revision"])
        self.assertEqual(preview["outputs"][0]["scores"], [20., None, 24.])
        self.assertEqual(preview["outputs"][1]["scores"], [100.4, 100.8, 101.2])
        self.assertEqual(preview["graph_hash"], checked["graph_hash"])
        self.assertEqual(preview["graph"]["market_bindings"], checked["market_bindings"])
        canonical = preview["graph"]
        for field, key in (("market_window", "revision"), ("market_bindings", "btc-spot-1h")):
            stale = {**canonical, field: {**canonical[field], key: "0" * 64}}
            with self.assertRaises(APIError) as changed:
                api.call("/api/validate", {"graph": stale})
            self.assertEqual(changed.exception.status, 409)

        with (root / "data/markets/eth-usdt/market.parquet").open("ab") as tape:
            tape.write(b"changed")
        with self.assertRaisesRegex(APIError, "checksum changed"):
            api.call("/api/datasets/eth-usdt")

    def check_registered_five_minute_clock(self, api, root):
        import hashlib
        import market_archive

        def publish(key, start, prices):
            folder = root / "data" / "markets" / key
            instrument = key.removesuffix("-5m").upper() + "/USDT"
            market = {
                "source": "Fixture", "start": start, "step": 300,
                "columns": {f: prices for f in market_archive.FIELDS},
            }
            revision = hashlib.sha256(market_archive.json_bytes(market)).hexdigest()
            tape = market_archive.publish(folder, market, revision, None)
            self.assertEqual(market_archive.read(tape)[0], market)
            (folder / "manifest.json").write_text(json.dumps({
                "schema_version": 1, "id": key, "instrument": instrument, "venue": "Fixture",
                "base_currency": key.removesuffix("-5m").upper(), "quote_currency": "USDT", "market_type": "spot",
                "start": start, "end": start + (len(prices) - 1) * 300, "step": 300, "rows": len(prices),
                "observed": len(prices) - prices.count(None), "missing": prices.count(None),
                "revision": revision, "parquet_sha256": hashlib.sha256(tape.read_bytes()).hexdigest(),
            }))
            return revision

        btc = publish("btc-5m", 3600, [100, 101, 102, 103])
        eth = publish("eth-5m", 3900, [40, None, 42])
        graph = {
            "version": 1, "name": "Five-minute clock fixture", "dataset_id": "btc-5m",
            "nodes": [
                {"id": "btc", "op": "source"},
                {"id": "eth", "op": "market_source", "params": {"dataset_id": "eth-5m"}},
            ],
            "outputs": [{"node": "btc"}, {"node": "eth"}],
        }
        preview = api.call("/api/preview", {"graph": graph, "response_format": "compact"})
        self.assertEqual(preview["dataset_revision"], btc)
        self.assertEqual(preview["graph"]["market_bindings"], {"eth-5m": eth})
        self.assertEqual(preview["market"]["step"], 300)
        self.assertEqual(preview["window"], {"start": 3600, "end": 4500, "step": 300})
        self.assertEqual(preview["outputs"][1]["scores"], [None, 40., None, 42.])
        recorded = api.call("/api/run", {"graph": graph})
        self.assertEqual(api.call("/api/runs/" + recorded["id"]), recorded)
        graph["nodes"][1]["params"]["dataset_id"] = "btc-spot-1h"
        with self.assertRaisesRegex(APIError, "same timeframe"):
            api.call("/api/validate", {"graph": graph})

    def test_roundtrip(self):
        executable = (
            PROJECT
            / "target/release"
            / ("btc-quant-lab.exe" if os.name == "nt" else "btc-quant-lab")
        )
        if not executable.is_file():
            self.skipTest("Build the release server first")
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "data").mkdir()
            (root / "web").mkdir()
            shutil.copyfile(PROJECT / "web/templates.json", root / "web/templates.json")
            shutil.copyfile(executable, root / executable.name)
            (root / executable.name).chmod(0o755)
            p = [100.0 + 0.4 * i for i in range(150)]
            p[23] = None
            dataset = {
                "start": 0,
                "step": 3600,
                "source": "fixture",
                "columns": {f: p for f in ("open", "high", "low", "close", "volume")},
            }
            (root / "data/market.json").write_text(json.dumps(dataset))
            (root / "refresh_data.py").write_text(
                'print(\'{"added":0,"last":536400,"checked_at":"2026-01-01T00:00:00Z","source":"fixture"}\')'
            )
            service = subprocess.Popen(
                [
                    str(root / executable.name),
                    "--root",
                    str(root),
                    "--port",
                    "0",
                    "--python",
                    sys.executable,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                status = service.stdout.readline()
                self.assertIn("http://127.0.0.1:", status)
                base = status.split()[-1].strip().rstrip("/")
                api = Client(base)

                def cli(*args, stdin=None):
                    call = subprocess.run(
                        [
                            sys.executable,
                            str(PROJECT / "quant.py"),
                            "--url",
                            base,
                            *args,
                        ],
                        capture_output=True,
                        text=True,
                        input=stdin,
                        timeout=30,
                    )
                    self.assertEqual(call.returncode, 0, call.stderr)
                    return json.loads(call.stdout)

                self.assertTrue(cli("catalog"))
                self.assertEqual(cli("dataset")["missing"], 1)
                self.assertEqual(cli("datasets")["datasets"][0]["id"], "btc-spot-1h")
                self.assertTrue(cli("templates"))
                graph = cli("template", "forward-return")
                as_json = json.dumps(graph)
                self.assertTrue(cli("validate", "--graph", "-", stdin=as_json)["valid"])
                self.assertEqual(
                    cli("save", "trial", "--expected-revision", "0", stdin=as_json)[
                        "revision"
                    ],
                    1,
                )
                self.assertEqual(
                    cli(
                        "set-param",
                        "trial",
                        "future.bars",
                        "3",
                        "--expected-revision",
                        "1",
                    )["revision"],
                    2,
                )
                self.assertEqual(
                    cli("get", "trial")["graph"]["nodes"][1]["params"]["bars"], 3
                )

                def racing_save(_):
                    try:
                        return api.call(
                            "/api/experiments/trial",
                            {"expected_revision": 2, "graph": graph},
                            "PUT",
                        )["revision"]
                    except APIError as exc:
                        return exc.status

                with concurrent.futures.ThreadPoolExecutor(4) as pool:
                    self.assertEqual(
                        sorted(pool.map(racing_save, range(4))), [3, 409, 409, 409]
                    )
                self.assertEqual(cli("list")["experiments"][0]["revision"], 3)

                preview = api.call(
                    "/api/preview", {"graph": graph, "start": 3600, "end": 21600}
                )
                self.assertIsNone(preview["id"])
                cli_preview = cli(
                    "preview",
                    "--experiment",
                    "trial",
                    "--start",
                    "3600",
                    "--end",
                    "21600",
                    "--full",
                )
                self.assertIsNone(cli_preview["id"])
                self.assertEqual(preview["outputs"], cli_preview["outputs"])
                with self.assertRaises(APIError) as changed:
                    api.call(
                        "/api/run",
                        {"graph": graph, "expected_dataset_revision": "0" * 64},
                    )
                self.assertEqual(changed.exception.status, 409)
                self.assertEqual(cli("runs")["runs"], [])
                run = cli(
                    "run",
                    "--experiment",
                    "trial",
                    "--start",
                    "1970-01-02",
                    "--end",
                    "1970-01-02",
                )
                self.assertEqual(run["rows"], 24)
                saved = cli("result", run["id"])
                self.assertEqual(saved["rows"][0]["time"], 86400)
                self.assertEqual(saved["graph"], graph)
                suite = cli(
                    "sweep",
                    "--experiment",
                    "trial",
                    "--param",
                    "future.bars=1,2",
                    "--param",
                    "avg_exit.window=2,3",
                    "--start",
                    "3600",
                    "--end",
                    "21600",
                )
                self.assertEqual(len({j["id"] for j in suite["runs"]}), 4)
                self.assertEqual(len(cli("runs")["runs"]), 5)
                self.assertEqual(
                    cli("refresh")["dataset"]["revision"], run["dataset_revision"]
                )
                # Check the documented response contracts too, when jsonschema is installed.
                try:
                    from jsonschema import Draft202012Validator
                except ImportError:
                    Draft202012Validator = None
                if Draft202012Validator:
                    spec = json.loads(
                        (PROJECT / "web/openapi.json").read_text(encoding="utf-8")
                    )
                    catalog = cli("catalog")
                    builtins = spec["components"]["schemas"]["Node"]["properties"]["op"]["oneOf"][0]["enum"]
                    self.assertCountEqual(builtins, [op["op"] for op in catalog if not op.get("custom")])
                    for route, method, value in [
                        ("/api/health", "get", api.call("/api/health")),
                        ("/api/catalog", "get", catalog),
                        ("/api/dataset", "get", cli("dataset")),
                        ("/api/experiments", "get", cli("list")),
                        ("/api/experiments/{id}", "get", cli("get", "trial")),
                        (
                            "/api/experiments/{id}",
                            "put",
                            api.call(
                                "/api/experiments/trial",
                                {"expected_revision": 3, "graph": graph},
                                "PUT",
                            ),
                        ),
                        (
                            "/api/validate",
                            "post",
                            api.call("/api/validate", {"graph": graph}),
                        ),
                        ("/api/preview", "post", preview),
                        ("/api/run", "post", saved),
                        ("/api/runs/{id}", "get", saved),
                        ("/api/runs", "get", cli("runs")),
                        ("/api/refresh", "post", cli("refresh")),
                        ("/templates.json", "get", api.call("/templates.json")),
                    ]:
                        schema = spec["paths"][route][method]["responses"]["200"][
                            "content"
                        ]["application/json"]["schema"]
                        Draft202012Validator(
                            {**schema, "components": spec["components"]}
                        ).validate(value)
                req = urllib.request.Request(
                    base + "/api/refresh",
                    data=b"{}",
                    headers={
                        "Origin": "http://example.test",
                        "Content-Type": "application/json",
                    },
                )
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    urllib.request.urlopen(req, timeout=3)
                self.assertEqual(denied.exception.code, 403)

                inspection_graph = {
                    "version": 1,
                    "name": "Output interpretations",
                    "nodes": [
                        {"id": "price", "op": "source", "params": {"field": "close"}},
                        {"id": "zero", "op": "const", "params": {"value": 0}},
                        {"id": "one", "op": "const", "params": {"value": 1}},
                        {
                            "id": "lead",
                            "op": "shift",
                            "inputs": ["price"],
                            "params": {"bars": 2},
                        },
                    ],
                    "outputs": [
                        {"node": "zero", "name": "Reject flag", "unit": "binary"},
                        {
                            "node": "one",
                            "name": "Direction",
                            "unit": "side",
                            "band": 0.1,
                        },
                        {"node": "lead", "name": "Future quote", "unit": "USDT"},
                        {"node": "one", "name": "Keep flag", "unit": "binary"},
                    ],
                }
                example = cli(
                    "run",
                    "--graph",
                    "-",
                    "--start",
                    "0",
                    "--end",
                    "86400",
                    stdin=json.dumps(inspection_graph),
                )
                self.assertEqual(
                    example["outputs"][0]["stats"],
                    {"keep": 0, "reject": 25, "missing_or_inactive": 0},
                )
                self.assertEqual(example["outputs"][1]["stats"]["long"], 25)
                self.assertEqual(
                    set(example["outputs"][2]["stats"]), {"valid", "mean", "missing"}
                )
                self.assertEqual(example["outputs"][3]["stats"]["keep"], 25)
                sample = cli(
                    "inspect",
                    example["id"],
                    "--output",
                    "Future quote",
                    "--output",
                    "Keep flag",
                    "--start",
                    str(21 * 3600),
                    "--end",
                    str(22 * 3600),
                    "--limit",
                    "1",
                )
                self.assertEqual(sample["next_start"], 22 * 3600)
                self.assertEqual(
                    sample["rows"][0]["values"],
                    [
                        {
                            "score": None,
                            "label": None,
                            "available_at": None,
                            "matures_at": 23 * 3600,
                        },
                        {
                            "score": 1,
                            "label": "keep",
                            "available_at": 21 * 3600,
                            "matures_at": 21 * 3600,
                        },
                    ],
                )
                more = cli(
                    "inspect",
                    example["id"],
                    "--output",
                    "lead",
                    "--start",
                    str(sample["next_start"]),
                    "--end",
                    str(22 * 3600),
                    "--limit",
                    "1",
                )
                self.assertIsNone(more["next_start"])
                self.assertEqual(
                    more["rows"][0]["values"][0],
                    {
                        "score": p[24],
                        "label": None,
                        "matures_at": 24 * 3600,
                        "available_at": 24 * 3600,
                    },
                )
                revision = cli("get", "trial")["revision"]
                parameter = {
                    "id": "trial",
                    "node": "future",
                    "param": "bars",
                    "value": 6,
                    "expected_revision": revision,
                }
                definition = self.exercise_nodes(cli, api, Draft202012Validator)
                history = cli("runs")

                def request(i, method, params={}):
                    return json.dumps(
                        {"jsonrpc": "2.0", "id": i, "method": method, "params": params}
                    )

                def tool(i, name, args):
                    return request(i, "tools/call", {"name": name, "arguments": args})

                transcript = [
                    request(
                        1,
                        "initialize",
                        {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {},
                            "clientInfo": {"name": "fixture", "version": "1"},
                        },
                    ),
                    '{"jsonrpc":"2.0","method":"notifications/initialized"}',
                    request(2, "tools/list"),
                    request(
                        3,
                        "tools/call",
                        {"name": "get_run", "arguments": {"id": run["id"]}},
                    ),
                    request(
                        4,
                        "tools/call",
                        {
                            "name": "save_experiment",
                            "arguments": {
                                "id": "trial",
                                "expected_revision": 1,
                                "graph": graph,
                            },
                        },
                    ),
                    request(
                        5,
                        "server/discover",
                        {
                            "_meta": {
                                "io.modelcontextprotocol/protocolVersion": "2026-07-28"
                            }
                        },
                    ),
                    request(
                        6,
                        "tools/call",
                        {
                            "name": "dataset",
                            "_meta": {
                                "io.modelcontextprotocol/protocolVersion": "2026-07-28"
                            },
                        },
                    ),
                    request(7, "not-found"),
                    request(
                        8,
                        "tools/list",
                        {
                            "_meta": {
                                "io.modelcontextprotocol/protocolVersion": "2099-01-01"
                            }
                        },
                    ),
                    "not JSON",
                    tool(9, "list_templates", {}),
                    tool(10, "get_template", {"id": "forward-return"}),
                    tool(11, "set_parameter", parameter),
                    tool(12, "set_parameter", parameter),
                    tool(
                        13,
                        "preview",
                        {
                            "experiment": "trial",
                            "start": "1970-01-02",
                            "end": "1970-01-02",
                        },
                    ),
                    tool(
                        14,
                        "inspect_run",
                        {
                            "id": example["id"],
                            "outputs": [0, "Direction", "Future quote", "Keep flag"],
                            "limit": 1,
                        },
                    ),
                    tool(
                        15,
                        "inspect_run",
                        {"id": example["id"], "output": "lead", "limit": 501},
                    ),
                    tool(
                        16,
                        "inspect_run",
                        {"id": example["id"], "output": "lead", "outputs": [0]},
                    ),
                    tool(
                        17,
                        "inspect_run",
                        {"id": example["id"], "output": "lead", "limit": 0},
                    ),
                    tool(
                        18,
                        "inspect_run",
                        {
                            "id": example["id"],
                            "output": "lead",
                            "start": "3600",
                            "end": 3600,
                        },
                    ),
                ]
                node_args = {
                    "definition": definition,
                    "bindings": {"x": "close"},
                    "start": 0,
                    "end": 0,
                    "full": True,
                }
                transcript.extend(
                    [
                        tool(19, "list_nodes", {}),
                        tool(20, "get_node", {"id": "change", "revision": 1}),
                        tool(
                            21,
                            "save_node",
                            {
                                "id": "other",
                                "definition": definition,
                                "expected_revision": 0,
                            },
                        ),
                        tool(22, "test_node", node_args),
                        tool(23, "node_language", {}),
                        tool(24, "datasets", {}),
                    ]
                )
                mcp = subprocess.run(
                    [sys.executable, str(PROJECT / "mcp_server.py"), "--url", base],
                    input="\n".join(transcript) + "\n",
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(mcp.returncode, 0, mcp.stderr)
                out = [json.loads(v) for v in mcp.stdout.splitlines()]
                self.assertEqual(len(out), 25)
                self.assertEqual(out[0]["result"]["protocolVersion"], "2025-11-25")
                self.assertIn("sweep", [v["name"] for v in out[1]["result"]["tools"]])
                advertised = {v["name"]: v for v in out[1]["result"]["tools"]}
                self.assertIn("replay_intraday_experiment", advertised)
                self.assertEqual(len(advertised), 31)
                self.assertTrue(advertised["datasets"]["annotations"]["readOnlyHint"])
                self.assertEqual(
                    {name for name in advertised if name.startswith("study_")},
                    {"study_catalog", "study_validate", "study_launch", "study_status",
                     "study_results", "study_cancel", "study_resume", "study_decision_evidence"},
                )
                self.assertTrue(advertised["preview"]["annotations"]["readOnlyHint"])
                self.assertEqual(
                    json.loads(out[2]["result"]["content"][0]["text"])["id"], run["id"]
                )
                self.assertTrue(out[3]["result"]["isError"])
                self.assertEqual(
                    json.loads(out[3]["result"]["content"][0]["text"])["status"], 409
                )
                self.assertIn("2026-07-28", out[4]["result"]["supportedVersions"])
                self.assertEqual(out[5]["result"]["resultType"], "complete")
                self.assertEqual(
                    [r["error"]["code"] for r in out[6:9]], [-32601, -32022, -32700]
                )
                payload = lambda i: json.loads(out[i]["result"]["content"][0]["text"])
                self.assertIn("forward-return", [t["id"] for t in payload(9)])
                self.assertEqual(payload(10), graph)
                self.assertEqual(payload(11)["revision"], revision + 1)
                self.assertEqual(payload(12)["status"], 409)
                self.assertEqual(
                    cli("get", "trial")["graph"]["nodes"][1]["params"]["bars"], 6
                )
                self.assertIsNone(payload(13)["id"])
                self.assertEqual(payload(13)["rows"], 24)
                self.assertEqual(
                    [v["kind"] for v in payload(14)["outputs"]],
                    ["binary", "directional", "price", "binary"],
                )
                self.assertEqual(
                    [v["label"] for v in payload(14)["rows"][0]["values"]],
                    ["reject", "long", None, "keep"],
                )
                self.assertTrue(all(out[i]["result"]["isError"] for i in [15, 16, 17]))
                self.assertEqual([r["time"] for r in payload(18)["rows"]], [3600])
                self.assertEqual(payload(19)["nodes"][0]["revision"], 2)
                self.assertEqual(payload(20)["definition"], definition)
                self.assertEqual(payload(21)["op"], "user.other.v1")
                self.assertIsNone(payload(22)["id"])
                self.assertAlmostEqual(payload(22)["outputs"][0]["scores"][0], 0.8)
                self.assertIn("functions", payload(23))
                self.assertEqual(payload(24), cli("datasets"))
                self.assertEqual(cli("runs"), history)
                self.check_registered_market_pins(api, root)
                self.check_registered_five_minute_clock(api, root)
            finally:
                service.terminate()
                service.wait(timeout=10)
                service.stdout.close()
                service.stderr.close()

    def exercise_nodes(self, cli, api, validator):
        definition = {
            "name": "Future change",
            "description": "Forward percent change.",
            "inputs": ["x"],
            "params": [
                {
                    "key": "h",
                    "label": "Bars",
                    "default": 2.0,
                    "min": 1,
                    "max": 8,
                    "step": 1,
                }
            ],
            "expression": "pct(lead(x,h),x)",
            "unit": "%",
            "band": 0.1,
        }
        history = cli("runs")
        self.assertEqual(cli("nodes")["nodes"], [])
        language = cli("node-language")
        self.assertIn("lead", [f["name"] for f in language["functions"]])
        preview = cli(
            "test-node",
            "-",
            "--bind",
            "x=close",
            "--param",
            "h=3",
            "--start",
            "0",
            "--end",
            "3600",
            "--full",
            stdin=json.dumps(definition),
        )
        self.assertIsNone(preview["id"])
        self.assertAlmostEqual(preview["outputs"][0]["scores"][0], 1.2)
        self.assertEqual(preview["outputs"][0]["lookahead"], 3)
        with self.assertRaises(APIError):
            api.call(
                "/api/nodes/test",
                {"definition": definition, "bindings": {"x": "unavailable"}},
            )
        self.assertEqual(cli("runs"), history)
        self.assertEqual(cli("nodes")["nodes"], [])
        first = cli(
            "save-node",
            "change",
            "-",
            "--expected-revision",
            "0",
            stdin=json.dumps(definition),
        )
        self.assertEqual(first["op"], "user.change.v1")
        graph = {
            "version": 1,
            "name": "Pinned formula",
            "nodes": [
                {"id": "p", "op": "source", "params": {"field": "close"}},
                {"id": "output", "op": first["op"], "inputs": ["p"]},
            ],
            "outputs": [{"node": "output", "name": "Change", "unit": "%", "band": 0.1}],
        }
        saved = api.call(
            "/api/experiments/custom", {"graph": graph, "expected_revision": 0}, "PUT"
        )
        self.assertEqual(saved["graph"]["custom_nodes"], {first["op"]: definition})
        original = api.call("/api/run", {"graph": graph, "start": 0, "end": 86400})
        self.assertEqual(original["graph"], saved["graph"])
        self.assertEqual(original["graph_hash"], saved["graph_hash"])
        self.assertAlmostEqual(original["outputs"][0]["scores"][0], 0.8)
        self.assertIsNone(original["outputs"][0]["scores"][21])
        second = {**definition, "expression": "-pct(lead(x,h),x)"}

        def race(_):
            try:
                return api.call(
                    "/api/nodes/change",
                    {"definition": second, "expected_revision": 1},
                    "PUT",
                )["revision"]
            except APIError as error:
                return error.status

        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            self.assertEqual(sorted(pool.map(race, range(4))), [2, 409, 409, 409])
        self.assertEqual(cli("node", "change", "--revision", "1"), first)
        self.assertEqual(cli("node", "change")["definition"], second)
        self.assertEqual(
            cli("nodes")["nodes"], [cli("node", "change", "--revision", "2")]
        )
        entries = [v for v in cli("catalog") if v.get("custom")]
        self.assertEqual(
            [(v["latest"], v["definition"]) for v in entries],
            [(False, definition), (True, second)],
        )
        portable = cli("result", original["id"])["graph"]
        portable["custom_nodes"][first["op"]]["params"][0]["default"] = 2
        replay = api.call("/api/preview", {"graph": portable, **original["window"]})
        self.assertEqual(replay["graph_hash"], original["graph_hash"])
        self.assertEqual(replay["outputs"][0]["decision_lookahead"], 2)
        self.assertNotIn("decision_lookahead", original["outputs"][0])
        self.assertEqual(
            [{k: v for k, v in o.items() if k != "decision_lookahead"} for o in replay["outputs"]],
            original["outputs"],
        )
        portable["custom_nodes"][first["op"]] = second
        for route in ["/api/preview", "/api/validate", "/api/run"]:
            with self.assertRaises(APIError) as conflict:
                api.call(route, {"graph": portable})
            self.assertEqual(conflict.exception.status, 409)
        portable["nodes"][1]["op"] = "user.imported.v4"
        portable["custom_nodes"] = {"user.imported.v4": second}
        transferred = api.call(
            "/api/preview", {"graph": portable, "start": 0, "end": 0}
        )
        self.assertAlmostEqual(transferred["outputs"][0]["scores"][0], -0.8)
        if validator:
            spec = json.loads(
                (PROJECT / "web/openapi.json").read_text(encoding="utf-8")
            )
            for name, value in [
                ("NodeLibrary", cli("nodes")),
                ("CustomNode", first),
                ("NodeDefinition", definition),
                ("Graph", portable),
                ("Preview", preview),
                ("Operator", entries[0]),
            ]:
                validator(
                    {
                        "$ref": "#/components/schemas/" + name,
                        "components": spec["components"],
                    }
                ).validate(value)
        return definition


if __name__ == "__main__":
    unittest.main()
