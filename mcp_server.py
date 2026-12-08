"""MCP stdio bridge for the running local Blackglass server."""

import argparse
import json
import sys
from pathlib import Path

import mcp_studies
from quant import (
    APIError,
    Client,
    DEFAULT_URL,
    edit_parameter,
    inspect_run,
    key,
    node_path,
    node_test,
    summary,
    sweep,
    template,
    window,
)

LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MODERN = "2026-07-28"
VERSIONS = [MODERN, *LEGACY]
INFO = {"name": "btc-quant-lab", "version": "0.1.0"}
CAP = {"tools": {"listChanged": False}}
STR, OBJ, BOOL = {"type": "string"}, {"type": "object"}, {"type": "boolean"}
STAMP = {
    "type": ["integer", "string"],
    "description": "Unix seconds or an ISO UTC date/time",
}
GRAPH = {
    "graph": OBJ,
    "experiment": {
        "type": "string",
        "description": "Saved experiment ID as an alternative to graph",
    },
}
SELECTOR = {
    "type": ["integer", "string"],
    "description": "Node ID, exact output display name, or zero-based output index",
}
REVISION = {"type": "integer", "minimum": 0}
DATES = {
    "start": STAMP,
    "end": STAMP,
    "expected_dataset_revision": {
        "type": "string",
        "description": "Optional archive SHA-256 to require before calculation",
    },
}


def formula_schema():
    # MCP clients receive a self-contained schema and can author a node without looking up the HTTP spec.
    path = Path(__file__).resolve().parent / "web" / "openapi.json"
    schemas = json.loads(path.read_text(encoding="utf-8"))["components"]["schemas"]
    definition = schemas["NodeDefinition"]
    definition["properties"]["params"]["items"] = schemas["FormulaParameter"]
    return definition


NODE_DEFINITION = formula_schema()


def tool(name, desc, props=None, required=()):
    readonly = name not in (
        "save_experiment",
        "save_node",
        "set_parameter",
        "refresh",
        "sweep",
        "run",
    )
    return {
        "name": name,
        "description": desc,
        "annotations": {"readOnlyHint": readonly},
        "inputSchema": {
            "type": "object",
            "properties": props or {},
            "required": list(required),
            "additionalProperties": False,
        },
    }


TOOLS = {
    t["name"]: t
    for t in [
        tool("replay_intraday_experiment",
             "Run the five BTC 5m noise-band variants from the saved native graph. Returns net comparison and fold metrics; simulated only. Graph pins the five-minute tape. No live orders.",
             {"id":STR, "fee_bps":{"type":"number","minimum":0,"maximum":100},
              "slippage_bps":{"type":"number","minimum":0,"maximum":100}}, ["id"]),
        tool("catalog", "List graph operators and their inputs and parameters."),
        tool(
            "node_language",
            "List custom formula syntax, numerical functions, examples and limits.",
        ),
        tool(
            "list_nodes",
            "Read the latest definition of every custom node in the local library.",
        ),
        tool(
            "get_node",
            "Read a custom node at its latest or a specific immutable revision.",
            {"id": STR, "revision": {"type": "integer", "minimum": 1}},
            ["id"],
        ),
        tool(
            "save_node",
            "Create a version of a formula. Use expected_revision 0 to create a node. Read node_language for syntax.",
            {"id": STR, "expected_revision": REVISION, "definition": NODE_DEFINITION},
            ["id", "expected_revision", "definition"],
        ),
        tool(
            "test_node",
            "Preview a custom formula against hourly OHLCV without creating a node or run. "
            "Bind every input to open, high, low, close or volume. Set full to read hourly scores.",
            {
                "definition": NODE_DEFINITION,
                "bindings": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "string",
                        "enum": ["open", "high", "low", "close", "volume"],
                    },
                },
                "params": {
                    "type": "object",
                    "additionalProperties": {"type": "number"},
                },
                **DATES,
                "full": BOOL,
            },
            ["definition", "bindings"],
        ),
        tool("dataset", "Inspect local BTC archive coverage and revision."),
        tool("datasets", "List installed markets, their coverage, timeframes and revisions. Use an id as graph.dataset_id or in an hourly market_source node."),
        tool(
            "list_templates", "List bundled starter graphs by ID, name and description."
        ),
        tool(
            "get_template",
            "Read the editable graph for a starter template.",
            {"id": STR},
            ["id"],
        ),
        tool(
            "list_experiments",
            "List saved graph identifiers and current revisions.",
        ),
        tool(
            "get_experiment",
            "Read a saved experiment and its graph.",
            {"id": STR},
            ["id"],
        ),
        tool(
            "save_experiment",
            "Save a graph with revision checking. Use expected_revision 0 to create.",
            {"id": STR, "expected_revision": REVISION, "graph": OBJ},
            ["id", "expected_revision", "graph"],
        ),
        tool(
            "set_parameter",
            "Update one named node parameter on a saved experiment using the exact revision previously read.",
            {
                "id": STR,
                "node": STR,
                "param": STR,
                "value": {"type": ["number", "string", "boolean", "null"]},
                "expected_revision": REVISION,
            },
            ["id", "node", "param", "value", "expected_revision"],
        ),
        tool(
            "validate",
            "Validate a graph, or a saved experiment, without creating a run.",
            GRAPH,
        ),
        tool(
            "preview",
            "Evaluate a graph or saved experiment without recording a run. Set full to read its rows and scores.",
            {**GRAPH, **DATES, "full": BOOL},
        ),
        tool(
            "run",
            "Record one saved graph evaluation. For fitted walk-forward research use study_launch. Set full to include OHLCV rows and scores.",
            {**GRAPH, **DATES, "full": BOOL},
        ),
        tool(
            "list_runs",
            "List saved run identifiers, windows and revisions, newest first.",
        ),
        tool(
            "get_run",
            "Read an immutable run summary and graph. Set full to include every score and row.",
            {"id": STR, "full": BOOL},
            ["id"],
        ),
        tool(
            "inspect_run",
            "Read 1–500 candle rows of a saved run. values align with outputs in order. "
            "matures_at is the declared maturity in UTC Unix seconds; available_at is null for missing scores. "
            "Use next_start to page forward. Price overlays have no class; binary scores use keep/reject.",
            {
                "id": STR,
                "output": SELECTOR,
                "outputs": {"type": "array", "minItems": 1, "items": SELECTOR},
                "start": STAMP,
                "end": STAMP,
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "default": 24,
                },
            },
            ["id"],
        ),
        tool(
            "refresh",
            "Refresh the local archive with the exchange's completed hourly candles.",
        ),
        tool(
            "sweep",
            "Evaluate up to 64 combinations of spot graph parameters and return their recorded graph run IDs. Use study_launch for fitted walk-forward trials.",
            {
                **GRAPH,
                **DATES,
                "parameters": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": ["number", "string", "boolean", "null"]},
                    },
                },
            },
            ["parameters"],
        ),
    ]
}

STUDY_TOOLS = {entry["name"]: entry for entry in mcp_studies.tools()}
for entry in STUDY_TOOLS.values():
    entry["inputSchema"]["properties"]["result_format"] = {
        "type": "string",
        "enum": ["text", "structured"],
        "default": "text",
        "description": "JSON text by default. Choose structured for structuredContent and a short text receipt on protocol 2025-06-18 or newer. Older sessions receive JSON text.",
    }
TOOLS.update(STUDY_TOOLS)


class RPCError(Exception):
    def __init__(self, code, message, data=None):
        self.payload = {"code": code, "message": message}
        if data is not None:
            self.payload["data"] = data


def arguments(name, args):
    schema = TOOLS[name]["inputSchema"]
    if (
        not isinstance(args, dict)
        or set(args) - schema["properties"].keys()
        or set(schema["required"]) - args.keys()
    ):
        if name in STUDY_TOOLS and isinstance(args, dict):
            raise APIError(
                400,
                {
                    "error": f"Check the arguments for {name}",
                    "code": "invalid_study_arguments",
                    "missing": sorted(set(schema["required"]) - args.keys()),
                    "unknown": sorted(args.keys() - schema["properties"].keys()),
                },
            )
        raise ValueError(f"Unrecognized or missing arguments for {name}")
    tests = {
        "object": lambda v: isinstance(v, dict),
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: type(v) is int,
        "boolean": lambda v: type(v) is bool,
        "number": lambda v: type(v) in (float, int),
        "null": lambda v: v is None,
        "array": lambda v: isinstance(v, list),
    }
    for k, v in args.items():
        allowed = schema["properties"][k]["type"]
        if not any(
            tests[t](v) for t in ([allowed] if isinstance(allowed, str) else allowed)
        ):
            raise ValueError(f"Invalid argument type for {k}")
    if "expected_revision" in args and args["expected_revision"] < 0:
        raise ValueError("Revision must be nonnegative")
    if name in ("validate", "run", "preview", "sweep") and ("graph" in args) == (
        "experiment" in args
    ):
        raise ValueError("Supply exactly one of graph and experiment")
    if name == "inspect_run" and (
        "output" in args
        and "outputs" in args
        or not all(type(v) in (str, int) for v in args.get("outputs", []))
    ):
        raise ValueError(
            "Use output or outputs with node IDs, names or zero-based indices"
        )
    if name == "sweep":
        if not all(
            isinstance(v, list)
            and all(type(x) in (str, int, float, bool, type(None)) for x in v)
            for v in args["parameters"].values()
        ):
            raise ValueError("Each sweep option must be a scalar value in an array")


def execute(client, name, args):
    arguments(name, args)
    if name in STUDY_TOOLS:
        if args.get("result_format", "text") not in ("text", "structured"):
            raise ValueError("result_format must be text or structured")
        return mcp_studies.execute(
            client, name, {k: v for k, v in args.items() if k != "result_format"}
        )
    if name == "replay_intraday_experiment":
        experiment = client.call("/api/experiments/" + key(args["id"]))
        from pathlib import Path
        import sys
        folder = str(Path(__file__).resolve().parent / "experiments")
        if folder not in sys.path:
            sys.path.insert(0, folder)
        from intraday_replay import graph_replay
        result = graph_replay(client, experiment["graph"], args.get("fee_bps", 4.), args.get("slippage_bps", 2.))
        for fold in result["folds"]:
            for row in fold["variants"].values():
                row.pop("trades_log", None)
                row.pop("equity_utc_daily", None)
        result["experiment_id"] = experiment["id"]
        result["experiment_revision"] = experiment["revision"]
        return result
    paths = {
        "catalog": "/api/catalog",
        "list_nodes": "/api/nodes",
        "node_language": "/api/nodes/language",
        "dataset": "/api/dataset",
        "datasets": "/api/datasets",
        "list_experiments": "/api/experiments",
        "list_runs": "/api/runs",
    }
    if name in paths:
        return client.call(paths[name])
    if name == "get_node":
        return client.call(node_path(args["id"], args.get("revision")))
    if name == "save_node":
        return client.call(
            node_path(args["id"]),
            {
                "expected_revision": args["expected_revision"],
                "definition": args["definition"],
            },
            "PUT",
        )
    if name == "test_node":
        dates = window(args.get("start"), args.get("end"))
        if "expected_dataset_revision" in args:
            dates["expected_dataset_revision"] = args["expected_dataset_revision"]
        return node_test(
            client,
            args["definition"],
            args["bindings"],
            args.get("params", {}),
            dates,
            args.get("full", False),
        )
    if name in ("list_templates", "get_template"):
        return template(client, args.get("id"))
    if name == "refresh":
        return client.call("/api/refresh", {})
    if name == "get_experiment":
        return client.call("/api/experiments/" + key(args["id"]))
    if name == "save_experiment":
        return client.call(
            "/api/experiments/" + key(args["id"]),
            {"graph": args["graph"], "expected_revision": args["expected_revision"]},
            "PUT",
        )
    if name == "set_parameter":
        if "." in args["param"] or not args["param"]:
            raise ValueError("Use the parameter key from the operator catalog")
        return edit_parameter(
            client,
            args["id"],
            args["node"] + "." + args["param"],
            args["value"],
            args["expected_revision"],
        )
    if name == "inspect_run":
        selectors = [args["output"]] if "output" in args else args.get("outputs")
        return inspect_run(
            client,
            args["id"],
            selectors,
            args.get("start"),
            args.get("end"),
            args.get("limit", 24),
        )
    if name == "get_run":
        route = "/api/runs/" + key(args["id"])
        if args.get("full"):
            return client.call(route)
        run = client.call(route + "/manifest")
        return {**summary(run["summary"]), "graph": run["graph"], "request": run["request"]}
    graph = (
        args["graph"]
        if "graph" in args
        else client.call("/api/experiments/" + key(args["experiment"]))["graph"]
    )
    if name == "validate":
        return client.call("/api/validate", {"graph": graph})
    dates = window(args.get("start"), args.get("end"))
    if "expected_dataset_revision" in args:
        dates["expected_dataset_revision"] = args["expected_dataset_revision"]
    if name == "sweep":
        return sweep(client, graph, args["parameters"], dates)
    projection = (
        {"response_format": "summary"} if name == "run" and not args.get("full") else {}
    )
    run = client.call("/api/" + name, {"graph": graph, **dates, **projection})
    return run if args.get("full") else summary(run)


def study_error(name, exc):
    status = getattr(exc, "status", 400)
    detail = getattr(exc, "detail", str(exc))
    recovery = {
        400: (
            "invalid_study_request",
            "Check the tool input schema and the allowed values from study_catalog.",
        ),
        403: (
            "study_access_denied",
            "Use the existing local Blackglass service and its loopback URL.",
        ),
        404: (
            "study_not_found",
            "Use the job_id from study_launch or the study's Experiments URL.",
        ),
        409: (
            "study_conflict",
            "Check study_status for the current attempt and state.",
        ),
        413: (
            "study_size_limit",
            "Use the adapter's published limits and a smaller grid.",
        ),
        429: (
            "study_busy",
            "Wait for the active operation to finish, then check its status.",
        ),
    }
    code, hint = recovery.get(
        status,
        (
            "study_service_error",
            "Check the local service and its Experiments job list.",
        ),
    )
    if isinstance(detail, dict):
        code = detail.get("code", code)
        hint = detail.get("recovery", hint)
    if name == "study_decision_evidence" and not (isinstance(detail, dict) and detail.get("recovery")):
        if status in (400, 404):
            hint = ("Check the study reference and input detail. Use trial_ids from one fold or "
                    "proposal_ids for two different targets with the same horizon and execution settings.")
        elif status == 409:
            hint = ("Read study_status and check the published results_sha256. If the artifact or scientific "
                    "revision differs, use the job's pinned inputs and original verified stage cache.")
    if code == "study_result_changed":
        hint = "Request offset 0 without expected_results_sha256 and use the returned digest for later pages."
    elif code == "study_request_key_conflict":
        hint = "Use the original unchanged config to recover this request. Choose a new request_key for an intentional separate study."
    elif name == "study_launch" and status in (429, 503, 504):
        hint = ("If you supplied a request_key, retry with the same key and identical config. "
                "For an unkeyed launch, inspect the Experiments job list before submitting again.")
    elif code == "study_results_pending":
        hint = "Poll study_status with this job_id until the current attempt stops."
    elif code == "study_identity_mismatch":
        hint = "Inspect the job and its frozen manifest in Experiments to verify the recorded identities."
    return {
        "tool": name,
        "status": status,
        "code": code,
        "detail": detail,
        "recovery": hint,
    }


def dispatch(message, client, session):
    if (
        not isinstance(message, dict)
        or message.get("jsonrpc") != "2.0"
        or not isinstance(message.get("method"), str)
    ):
        raise RPCError(-32600, "Invalid JSON-RPC request")
    if "id" not in message:
        return None  # The server never responds to a notification.
    if type(message["id"]) not in (str, int):
        raise RPCError(-32600, "Request ID must be an integer or string")
    method, params = message["method"], message.get("params", {})
    if not isinstance(params, dict) or not isinstance(params.get("_meta", {}), dict):
        raise RPCError(-32602, "Invalid request parameters")
    meta = params.get("_meta", {})
    version = meta.get("io.modelcontextprotocol/protocolVersion")
    if version is not None and version not in VERSIONS:
        raise RPCError(
            -32022,
            "Unsupported protocol version",
            {"supported": VERSIONS, "requested": version},
        )
    if method == "server/discover":
        return {
            "resultType": "complete",
            "supportedVersions": VERSIONS,
            "capabilities": CAP,
            "ttlMs": 0,
            "cacheScope": "private",
            "_meta": {"io.modelcontextprotocol/serverInfo": INFO},
        }
    if method == "initialize":
        requested = params.get("protocolVersion")
        if not isinstance(requested, str):
            raise RPCError(-32602, "protocolVersion is required")
        session["legacy"] = requested if requested in LEGACY else LEGACY[0]
        return {
            "protocolVersion": session["legacy"],
            "capabilities": CAP,
            "serverInfo": INFO,
        }
    if method == "ping":
        return {"resultType": "complete"} if version == MODERN else {}
    if not session.get("legacy") and version != MODERN:
        raise RPCError(
            -32002,
            "Initialize the session or declare a supported per-request protocol version",
        )
    if method == "tools/list":
        if params.get("cursor") is not None:
            raise RPCError(-32602, "Unknown cursor")
        result = {"tools": list(TOOLS.values())}
        if version == MODERN:
            result.update(ttlMs=0, cacheScope="private")
    elif method == "tools/call":
        name, args = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or name not in TOOLS:
            raise RPCError(-32602, "Unknown tool")
        try:
            data = execute(client, name, args)
            error = False
        except (ValueError, KeyError, APIError, OSError) as exc:
            data = (
                study_error(name, exc)
                if name in STUDY_TOOLS
                else {
                    "status": getattr(exc, "status", 400),
                    "detail": getattr(exc, "detail", str(exc)),
                }
            )
            error = True
        structured = (
            name in STUDY_TOOLS
            and isinstance(args, dict)
            and args.get("result_format") == "structured"
            and (version or session.get("legacy"))
            in (MODERN, "2025-11-25", "2025-06-18")
        )
        if structured:
            receipt = (
                f"{name} returned {data['code']}. {data['recovery']}"
                if error
                else f"{name} returned structured study data."
            )
            result = {
                "structuredContent": data,
                "content": [{"type": "text", "text": receipt}],
                "isError": error,
            }
        else:
            result = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            data,
                            ensure_ascii=False,
                            separators=(",", ":"),
                            allow_nan=False,
                        ),
                    }
                ],
                "isError": error,
            }
    else:
        raise RPCError(-32601, "Method not found")
    if version == MODERN:
        result["resultType"] = "complete"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    client = Client(parser.parse_args().url)
    session = {}
    limit = 1024 * 1024
    while raw := sys.stdin.buffer.readline(limit + 1):
        request_id = None
        try:
            if len(raw) > limit:
                while raw and not raw.endswith(b"\n"):
                    raw = sys.stdin.buffer.readline(limit + 1)
                raise RPCError(-32600, "Message exceeds 1 MiB")
            try:
                message = json.loads(raw.decode("utf-8"))
            except (UnicodeError, ValueError):
                raise RPCError(-32700, "Parse error") from None
            if isinstance(message, dict) and type(message.get("id")) in (str, int):
                request_id = message["id"]
            result = dispatch(message, client, session)
            if result is None:
                continue
            payload = {"result": result}
        except RPCError as exc:
            payload = {"error": exc.payload}
        except Exception as exc:
            payload = {"error": {"code": -32603, "message": str(exc)}}
        response = {"jsonrpc": "2.0", "id": request_id, **payload}
        sys.stdout.buffer.write(
            json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
            + b"\n"
        )
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
