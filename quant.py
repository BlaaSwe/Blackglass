"""Blackglass client. Commands print JSON and use only the local workspace API."""

import argparse
import copy
import datetime as dt
import hashlib
import itertools
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:8765"


class APIError(Exception):
    def __init__(self, status, detail):
        self.status, self.detail = status, detail
        super().__init__(
            detail.get("error", str(detail))
            if isinstance(detail, dict)
            else str(detail)
        )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Client:
    def __init__(self, url):
        parts = urllib.parse.urlsplit(url)
        if (
            parts.scheme != "http"
            or parts.hostname not in ("localhost", "127.0.0.1")
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or parts.path not in ("", "/")
            or parts.port == 0
        ):
            raise ValueError(
                "Use a local http://127.0.0.1:PORT or http://localhost:PORT URL"
            )
        self.url = url.rstrip("/")
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )

    def call(self, path, body=None, method=None):
        # A 429 on these routes is generated before the server calculates or saves anything.
        for delay in (0.15, 0.35, 0.7, 1.4, None):
            try:
                return self._request(path, body, method)
            except APIError as error:
                if (
                    delay is None
                    or error.status != 429
                    or path not in ("/api/run", "/api/preview", "/api/nodes/test")
                ):
                    raise
                time.sleep(delay)

    def verified(self, path, *, max_bytes=32 * 1024 * 1024):
        """Return the verified research index and SHA-256 of its exact HTTP body."""
        if not re.fullmatch(r"/api/research/jobs/[0-9a-f]{32}/results", path):
            raise ValueError("Expected a local research result index")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 32 * 1024 * 1024:
            raise ValueError("Invalid research index byte limit")
        return self._request(path, None, "GET", verified_limit=max_bytes)

    def _request(self, path, body, method, *, verified_limit=None):
        payload = (
            None
            if body is None
            else json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
        )
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if (
            payload is not None
            and (method is None or method == "POST")
            and re.fullmatch(
                r"/api/(?:backtests|backtest-sweeps(?:/plan|/[0-9a-f]{32}/(?:cancel|retry|trials/[0-9a-f]{64}/backtest))?|research/(?:validate|jobs(?:/[0-9a-f]{32}/(?:cancel|resume|decision-evidence))?))",
                path,
            )
        ):
            headers["Origin"] = self.url
        request = urllib.request.Request(
            self.url + path,
            data=payload,
            method=method,
            headers=headers,
        )
        try:
            with self.opener.open(request, timeout=145) as response:
                if verified_limit is not None:
                    raw = response.read(verified_limit + 1)
                    if len(raw) > verified_limit:
                        raise APIError(
                            413,
                            {"error": "Research result index exceeds the byte limit"},
                        )
                    digest = hashlib.sha256(raw).hexdigest()
                    if digest != response.headers.get("X-Content-SHA256"):
                        raise APIError(
                            502,
                            {
                                "error": "Research result index failed transport verification"
                            },
                        )
                    try:
                        index = json.loads(raw)
                    except (ValueError, UnicodeError) as err:
                        raise APIError(
                            502,
                            {"error": "Research result index contains invalid JSON"},
                        ) from err
                    if not isinstance(index, dict):
                        raise APIError(
                            502,
                            {"error": "Research result index must be a JSON object"},
                        )
                    return index, digest
                return json.load(response)
        except urllib.error.HTTPError as error:
            raw = error.read(8192).decode("utf-8", "replace")
            try:
                detail = json.loads(raw)
            except ValueError:
                detail = {"error": raw or error.reason}
            raise APIError(error.code, detail) from error
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            raise APIError(
                503,
                {"error": f"Cannot reach Blackglass at {self.url}. {error}"},
            ) from error


def key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", value):
        raise ValueError("IDs must contain 1–96 letters, digits, dashes or underscores")
    return value


def clock(value, end=False):
    if value is None:
        return None
    if type(value) is int or (isinstance(value, str) and re.fullmatch(r"-?\d+", value)):
        return int(value)
    if not isinstance(value, str):
        raise ValueError("Expected Unix seconds or an ISO UTC date/time")
    stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=dt.timezone.utc)
    if end and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        stamp += dt.timedelta(hours=23, minutes=59, seconds=59)
    return int(stamp.timestamp())


def file_object(filename, field):
    value = (
        json.load(sys.stdin)
        if filename in (None, "-")
        else json.loads(Path(filename).read_text(encoding="utf-8-sig"))
    )
    if isinstance(value, dict) and field in value and "nodes" not in value:
        value = value[field]
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON {field} object")
    return value


def file_graph(filename):
    return file_object(filename, "graph")


def node_path(ident, revision=None):
    path = "/api/nodes/" + key(ident)
    if revision is None:
        return path
    if type(revision) is not int or revision < 1:
        raise ValueError("Revision must be a positive integer")
    return f"{path}/{revision}"


def node_test(client, definition, bindings, params, dates, full):
    result = client.call(
        "/api/nodes/test",
        {"definition": definition, "bindings": bindings, "params": params, **dates},
    )
    return result if full else summary(result)


def assignments(values, parse):
    result = {}
    for pair in values:
        name, separator, raw = pair.partition("=")
        if not name or not separator or not raw or name in result:
            raise ValueError("Supply each NAME=VALUE once")
        result[name] = parse(raw)
    return result


def select_graph(client, args):
    return (
        client.call("/api/experiments/" + key(args.experiment))["graph"]
        if getattr(args, "experiment", None)
        else file_graph(getattr(args, "graph", None))
    )


def set_param(graph, field, value):
    node_id, sep, param = field.rpartition(".")
    target = next((node for node in graph["nodes"] if node["id"] == node_id), None)
    if not sep or not param or target is None:
        raise ValueError(f"Unknown parameter path {field!r}; use NODE_ID.PARAMETER")
    target.setdefault("params", {})[param] = value


def edit_parameter(client, ident, field, value, revision):
    path = "/api/experiments/" + key(ident)
    record = client.call(path)
    if record["revision"] != revision:
        raise APIError(
            409, {"error": "Revision conflict", "revision": record["revision"]}
        )
    graph = record["graph"]
    set_param(graph, field, value)
    return client.call(path, {"graph": graph, "expected_revision": revision}, "PUT")


def template(client, ident=None):
    items = client.call("/templates.json")
    if ident is None:
        return [
            {"id": t["id"], "name": t["graph"]["name"], "description": t["description"]}
            for t in items
        ]
    for item in items:
        if item["id"] == ident:
            return item["graph"]
    raise ValueError(f"Unknown template: {ident}")


def scalar(raw):
    try:
        value = json.loads(raw)
    except ValueError:
        value = raw
    if isinstance(value, (dict, list)) or (
        isinstance(value, float) and not math.isfinite(value)
    ):
        raise ValueError("Use a finite scalar parameter value")
    return value


def output_info(result, i):
    out = result["outputs"][i]
    unit = result["graph"]["outputs"][i].get("unit", "")
    normalized = str(unit).strip().lower()
    kind = (
        "price"
        if normalized in ("price", "usdt")
        else "binary" if normalized == "binary" else "directional"
    )
    return {k: out[k] for k in ("name", "node", "band", "lookahead")} | {
        "index": i,
        "unit": unit,
        "kind": kind,
    }


def summary(result):
    if isinstance(result["rows"], int):
        # Keep the existing CLI/MCP contract; the native response also serves the sweep UI.
        return {
            **result,
            "outputs": [
                {
                    key: value
                    for key, value in output.items()
                    if key not in ("changes", "class_counts")
                }
                for output in result["outputs"]
            ],
        }
    outputs = []
    for i, out in enumerate(result["outputs"]):
        info = output_info(result, i)
        if info["kind"] == "binary":
            keep, reject = out["scores"].count(1), out["scores"].count(0)
            stats = {
                "keep": keep,
                "reject": reject,
                "missing_or_inactive": len(out["scores"]) - keep - reject,
            }
        elif info["kind"] == "price":
            stats = {k: out["stats"][k] for k in ("valid", "missing", "mean")}
        else:
            stats = out["stats"]
        outputs.append({**info, "stats": stats})
    return {
        k: result[k]
        for k in (
            "id",
            "created_at",
            "graph_hash",
            "dataset_revision",
            "elapsed_ms",
            "window",
        )
    } | {
        "name": result["graph"]["name"],
        "rows": len(result["rows"]),
        "outputs": outputs,
    } | ({"dataset": result["dataset"]} if "dataset" in result else {})


def window(start, end):
    result = {"start": clock(start), "end": clock(end, True)}
    if None not in result.values() and result["end"] < result["start"]:
        raise ValueError("End must be on or after start")
    return {k: v for k, v in result.items() if v is not None}


def inspect_run(client, ident, selectors=None, start=None, end=None, limit=24):
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("limit must be an integer from 1 to 500")
    dates = window(start, end)
    route = "/api/runs/" + key(ident)
    run = client.call(route + "/manifest")
    available = [output_info(run, i) for i in range(len(run["outputs"]))]
    selected = []
    if selectors is None:
        selected = available
    elif not isinstance(selectors, list) or not selectors:
        raise ValueError(
            "outputs must contain at least one node ID, output name, or zero-based index"
        )
    else:
        for item in selectors:
            if type(item) is int:
                matches = [o for o in available if o["index"] == item]
            else:
                matches = [o for o in available if item in (o["node"], o["name"])]
            if len(matches) != 1:
                raise ValueError(
                    f"Unknown or ambiguous output {item!r}; use a unique node ID, name or index"
                )
            if matches[0] not in selected:
                selected.extend(matches)
    first, last = run["window"]["start"], run["window"]["end"]
    step = run["window"].get("step", 3600)
    start_hour = max(first, -(-dates.get("start", first) // step) * step)
    end_hour = min(last, dates.get("end", last) // step * step)
    through = min(end_hour, start_hour + (limit - 1) * step)
    next_start = through + step if through < end_hour else None
    page = client.call(route + "/window", {"start": start_hour, "end": through,
                       "outputs": [o["index"] for o in selected]}) if start_hour <= end_hour else {"rows": []}
    rows = []
    for i, r in enumerate(page["rows"]):
        t = r["time"]
        values = []
        for info, out in zip(selected, page["outputs"]):
            score = out["scores"][i]
            maturity = t + step * info["lookahead"]
            if score is None or info["kind"] == "price":
                label = None
            elif info["kind"] == "binary":
                label = {1: "keep", 0: "reject"}.get(score)
            else:
                label = {-1: "short", 0: "flat", 1: "long"}.get(out["labels"][i])
            values.append(
                {
                    "score": score,
                    "label": label,
                    "matures_at": maturity,
                    "available_at": maturity if score is not None else None,
                }
            )
        rows.append({"time": t, "close": r["close"], "values": values})
    return {
        "id": ident,
        "graph_hash": run["graph_hash"],
        "dataset_revision": run["dataset_revision"],
        "window": run["window"],
        "outputs": selected,
        "rows": rows,
        "next_start": next_start,
    }


def sweep(client, graph, params, dates):
    if not params or not all(
        isinstance(k, str) and isinstance(v, list) and v for k, v in params.items()
    ):
        raise ValueError("Each sweep parameter needs one or more values")
    total = math.prod(len(v) for v in params.values())
    if total > 64:
        raise ValueError("A sweep can contain up to 64 combinations")
    results = []
    dataset_id = graph.get("dataset_id")
    market_path = "/api/dataset"
    if dataset_id is not None:
        if not isinstance(dataset_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", dataset_id):
            raise ValueError("Invalid graph dataset_id")
        market_path = "/api/datasets/" + dataset_id
    revision = (
        dates.get("expected_dataset_revision")
        or client.call(market_path)["revision"]
    )
    for values in itertools.product(*params.values()):
        selected = dict(zip(params, values))
        candidate = copy.deepcopy(graph)
        try:
            for name, value in selected.items():
                set_param(candidate, name, value)
            run = summary(
                client.call(
                    "/api/run",
                    {
                        "graph": candidate,
                        **dates,
                        "expected_dataset_revision": revision,
                        "response_format": "summary",
                    },
                )
            )
            results.append({"params": selected, **run})
            if run["dataset_revision"] != revision:
                raise ValueError(
                    "Dataset changed during the sweep; completed run IDs are preserved"
                )
        except (APIError, ValueError) as error:
            raise APIError(
                getattr(error, "status", 400),
                {
                    "error": str(error),
                    "parameters": selected,
                    "completed_runs": results,
                },
            ) from error
    return {"runs": results, "combinations": total, "dataset_revision": revision}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in (
        "catalog",
        "dataset",
        "datasets",
        "refresh",
        "list",
        "runs",
        "templates",
        "nodes",
        "node-language",
    ):
        sub.add_parser(name)
    get_node = sub.add_parser(
        "node", help="Read a custom node at its latest or a pinned revision"
    )
    get_node.add_argument("id")
    get_node.add_argument("--revision", type=int)
    save_node = sub.add_parser(
        "save-node", help="Create an immutable custom-node revision"
    )
    save_node.add_argument("id")
    save_node.add_argument("file", nargs="?", help="Definition as JSON; default stdin")
    save_node.add_argument("--expected-revision", type=int, required=True)
    test_node = sub.add_parser(
        "test-node", help="Evaluate a formula without saving a definition or run"
    )
    test_node.add_argument("file", nargs="?", help="Definition as JSON; default stdin")
    test_node.add_argument(
        "--bind",
        action="append",
        default=[],
        help="INPUT=OHLCV_FIELD; repeat for each input",
    )
    test_node.add_argument(
        "--param", action="append", default=[], help="KEY=VALUE to override a parameter"
    )
    test_node.add_argument("--start")
    test_node.add_argument("--end")
    test_node.add_argument("--full", action="store_true")
    for name in ("get", "result", "template"):
        sub.add_parser(name).add_argument("id")
    inspect = sub.add_parser(
        "inspect", help="Read a small chronological slice of a recorded run"
    )
    inspect.add_argument("id")
    inspect.add_argument(
        "--output",
        action="append",
        help="Node ID or exact name; repeat for multiple outputs",
    )
    inspect.add_argument("--start")
    inspect.add_argument("--end")
    inspect.add_argument(
        "--limit", type=int, default=24, help="Return 1–500 candle rows (default 24)"
    )
    save = sub.add_parser("save")
    save.add_argument("id")
    save.add_argument("file", nargs="?", help="JSON file, or - for stdin")
    save.add_argument("--graph", help="JSON graph file, or - for stdin")
    save.add_argument("--expected-revision", type=int, required=True)
    param = sub.add_parser("set-param")
    param.add_argument("id")
    param.add_argument("field", help="NODE_ID.PARAMETER")
    param.add_argument("value", help="Number, boolean, string or null")
    param.add_argument("--expected-revision", required=True, type=int)
    for name in ("validate", "run", "preview", "sweep"):
        cmd = sub.add_parser(name)
        group = cmd.add_mutually_exclusive_group(required=True)
        group.add_argument("--graph", help="JSON file, or - for stdin")
        group.add_argument("--experiment", help="Saved experiment ID")
        if name != "validate":
            cmd.add_argument("--start", help="Unix seconds or UTC ISO date/time")
            cmd.add_argument(
                "--end",
                help="Inclusive Unix seconds or UTC ISO date/time (whole days included)",
            )
            cmd.add_argument(
                "--dataset-revision",
                help="Require a specific archive SHA-256 before calculation",
            )
        if name in ("run", "preview"):
            cmd.add_argument(
                "--full", action="store_true", help="Print all rows and time series"
            )
        if name == "sweep":
            cmd.add_argument(
                "--param",
                action="append",
                required=True,
                help="NODE_ID.PARAMETER=v1,v2",
            )
    args = parser.parse_args(argv)
    client = Client(args.url)
    paths = {
        "catalog": "/api/catalog",
        "nodes": "/api/nodes",
        "node-language": "/api/nodes/language",
        "dataset": "/api/dataset",
        "datasets": "/api/datasets",
        "list": "/api/experiments",
        "runs": "/api/runs",
    }
    if args.cmd in paths:
        return client.call(paths[args.cmd])
    if args.cmd == "refresh":
        return client.call("/api/refresh", {})
    if args.cmd == "node":
        return client.call(node_path(args.id, args.revision))
    if args.cmd == "save-node":
        return client.call(
            node_path(args.id),
            {
                "expected_revision": args.expected_revision,
                "definition": file_object(args.file, "definition"),
            },
            "PUT",
        )
    if args.cmd == "test-node":
        return node_test(
            client,
            file_object(args.file, "definition"),
            assignments(args.bind, str),
            assignments(args.param, scalar),
            window(args.start, args.end),
            args.full,
        )
    if args.cmd in ("templates", "template"):
        return template(client, getattr(args, "id", None))
    if args.cmd == "inspect":
        return inspect_run(
            client, args.id, args.output, args.start, args.end, args.limit
        )
    if args.cmd in ("get", "result"):
        return client.call(
            ("/api/experiments/" if args.cmd == "get" else "/api/runs/") + key(args.id)
        )
    if args.cmd == "set-param":
        return edit_parameter(
            client, args.id, args.field, scalar(args.value), args.expected_revision
        )
    if args.cmd == "save":
        path = "/api/experiments/" + key(args.id)
        if args.graph and args.file:
            raise ValueError("Supply the JSON file once")
        graph = file_graph(args.graph or args.file)
        return client.call(
            path, {"graph": graph, "expected_revision": args.expected_revision}, "PUT"
        )
    graph = select_graph(client, args)
    if args.cmd == "validate":
        return client.call("/api/validate", {"graph": graph})
    dates = window(args.start, args.end)
    if args.dataset_revision:
        dates["expected_dataset_revision"] = args.dataset_revision
    if args.cmd in ("run", "preview"):
        projection = (
            {"response_format": "summary"}
            if args.cmd == "run" and not args.full
            else {}
        )
        result = client.call(
            "/api/" + args.cmd, {"graph": graph, **dates, **projection}
        )
        return result if args.full else summary(result)
    params = {}
    for assignment in args.param:
        name, sep, options = assignment.partition("=")
        if (
            not sep
            or not options
            or name in params
            or any(not v.strip() for v in options.split(","))
        ):
            raise ValueError("Use each --param NODE_ID.KEY=v1,v2 once")
        params[name] = [scalar(v.strip()) for v in options.split(",")]
    return sweep(client, graph, params, dates)


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=True, indent=2, allow_nan=False))
    except (ValueError, KeyError, OSError, APIError) as exc:
        print(
            json.dumps(
                {
                    "status": getattr(exc, "status", 400),
                    "detail": getattr(exc, "detail", str(exc)),
                }
            ),
            file=sys.stderr,
        )
        sys.exit(1)
