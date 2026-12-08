"""Verify the local client-to-stdio-to-Rust path without starting a study."""

import argparse
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import time

from quant import Client, DEFAULT_URL


def diagnose(url):
    client = Client(url)
    bridge = Path(__file__).resolve().with_name("mcp_server.py")
    try:
        with client.opener.open(client.url + "/api/health", timeout=5) as reply:
            health = json.load(reply)
    except (OSError, ValueError) as error:
        raise ValueError(f"Start Open Blackglass.cmd in {bridge.parent} and check {client.url}/api/health. {error}") from error
    if health.get("service") != "btc-quant-lab":
        raise ValueError("This port is serving a different application. Use the URL printed by open_lab.ps1.")
    setup = health.get("local_mcp", {})
    if not setup.get("keyed_launch"):
        raise ValueError("This server predates keyed study launches. Rebuild the local release with open_lab.ps1 -Rebuild -NoBrowser.")
    if not setup.get("bridge_present") or not bridge.is_file() or Path(setup["bridge"]).resolve() != bridge:
        raise ValueError(f"Run the diagnostic from the serving lab copy. The server reports {setup.get('bridge')}.")
    if importlib.util.find_spec("numpy") is None:
        raise ValueError(f"The study runner needs NumPy. Use the lab's Python interpreter: {setup['python']}")

    version = "2025-11-25"
    messages = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": version, "capabilities": {},
         "clientInfo": {"name": "blackglass-check", "version": "1"}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "study_catalog", "arguments": {}}},
    ]
    wire = "".join(json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in messages).encode()
    start = time.perf_counter()
    try:
        run = subprocess.run([sys.executable, "-B", str(bridge), "--url", client.url],
                             input=wire, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired as error:
        raise ValueError("Stdio discovery timed out after 30 seconds. Check the Python path and catalog data, then reconnect.") from error
    if run.returncode:
        detail = run.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ValueError("Bridge startup failed. Check mcp_server.py, quant.py, mcp_studies.py and web/openapi.json. "
                         + (detail[-1] if detail else f"Process exit {run.returncode}"))
    replies = [json.loads(line) for line in run.stdout.splitlines()]
    if [r.get("id") for r in replies] != [1, 2, 3] or any("result" not in r for r in replies):
        raise ValueError("Unexpected stdio responses. Use the Python bridge matching the running lab.")
    init, listing, call = [r["result"] for r in replies]
    tools = {t["name"]: t["inputSchema"] for t in listing["tools"]}
    if (init.get("protocolVersion") != version or "study_decision_evidence" not in tools
            or "request_key" not in tools.get("study_launch", {}).get("properties", {})):
        raise ValueError("The bridge catalog is out of date. Reconnect using the launch arguments in AI & API.")
    payload = json.loads(call["content"][0]["text"])
    if call.get("isError"):
        raise ValueError(f"Stdio connected. The research catalog failed: {payload.get('detail', payload)}. "
                         "Restore the local walkforward and replay inputs listed in experiments/example.json.")
    return {"ok": True, "service": client.url, "python": sys.executable, "bridge": str(bridge),
            "protocol": version, "tools": len(tools), "keyed_launch": True, "instrument": payload["provenance"]["instrument"],
            "market_sha256": payload["provenance"]["inputs"]["market"], "folds": len(payload["folds"]),
            "stdio_through_catalog_ms": round((time.perf_counter() - start) * 1000, 1)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    try:
        result = diagnose(parser.parse_args().url)
    except (KeyError, OSError, TypeError, ValueError) as error:
        print(json.dumps({"ok": False, "error": str(error)}))
        sys.exit(1)
    print(json.dumps(result, indent=2))
