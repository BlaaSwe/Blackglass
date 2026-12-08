"""Time release-server previews and recorded sweeps on a private copy of the BTC archive.

Example from quant-lab: python bench/benchmark.py --binary target/release/btc-quant-lab.exe
    --mode legacy --output bench/legacy.json
Modes compact and hot use columnar previews and recorded-run summaries. Hot supplies the
prior market window and reuses hydrated rows when the server omits its columns.
"""

import argparse
import copy
import datetime as dt
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time


ROOT = Path(__file__).resolve().parents[1]
NAMES = ("low-pass", "three-targets")
STAGES = ("dispatch", "prepare", "eval", "assemble", "encode", "persist", "cleanup")
FIELDS = ("open", "high", "low", "close", "volume")
SWEEP_WINDOWS = (6, 12, 24, 48)


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def read_memory(pid):
    """Return resident bytes and lifetime high-water bytes (RSS, not commit or VMS)."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (key, ctypes.c_size_t)
                for key in (
                    "PeakWorkingSetSize",
                    "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage",
                    "QuotaNonPagedPoolUsage",
                    "PagefileUsage",
                    "PeakPagefileUsage",
                )
            ]

        lib = ctypes.WinDLL("kernel32", use_last_error=True)
        lib.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        lib.OpenProcess.restype = wintypes.HANDLE
        lib.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = lib.OpenProcess(0x0400 | 0x0010, False, pid)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        ps = ctypes.WinDLL("psapi", use_last_error=True)
        ps.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(Counters),
            wintypes.DWORD,
        ]
        c = Counters()
        c.cb = ctypes.sizeof(c)

        def sample():
            if not ps.GetProcessMemoryInfo(handle, ctypes.byref(c), c.cb):
                raise ctypes.WinError(ctypes.get_last_error())
            return c.WorkingSetSize, c.PeakWorkingSetSize

        return sample, lambda: lib.CloseHandle(handle)
    if Path(f"/proc/{pid}/status").exists():

        def sample():
            with open(f"/proc/{pid}/status") as source:
                counters = dict(re.findall(r"^(VmRSS|VmHWM):\s+(\d+) kB", source.read(), re.M))
            return int(counters["VmRSS"]) * 1024, int(counters["VmHWM"]) * 1024

        return sample, lambda: None
    import psutil

    proc = psutil.Process(pid)

    def sample():
        m = proc.memory_info()
        return m.rss, getattr(m, "peak_wset", None)

    return sample, lambda: None


def request(port, route, payload=None):
    encoded = (
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        if payload is not None
        else None
    )
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=180)
    clock = time.perf_counter_ns
    try:
        begin = clock()
        c.connect()
        connected = clock()
        c.request(
            "POST" if encoded is not None else "GET",
            route,
            body=encoded,
            headers={
                "Content-Type": "application/json",
                "Accept-Encoding": "identity",
                "Connection": "close",
            },
        )
        sent = clock()
        if not c.sock.recv(1, socket.MSG_PEEK):
            raise RuntimeError(f"No HTTP response from {route}")
        first = clock()
        response = c.getresponse()
        headers = clock()
        raw = response.read()
        received = clock()
        obj = json.loads(raw)
        parsed = clock()
        if response.status != 200:
            raise RuntimeError(f"{route} returned {response.status}: {str(obj)[:1000]}")
        timing = response.getheader("Server-Timing", "")
        server = {
            k: float(v) for k, v in re.findall(r"(?:^|,)\s*([\w-]+)\s*;\s*dur=([\d.]+)", timing)
        }
        metrics = {
            "connect_ms": (connected - begin) / 1e6,
            "request_send_ms": (sent - connected) / 1e6,
            "server_wait_ms": (first - sent) / 1e6,
            "ttfb_ms": (first - begin) / 1e6,
            "headers_ms": (headers - first) / 1e6,
            "body_transfer_ms": (received - headers) / 1e6,
            "json_decode_ms": (parsed - received) / 1e6,
            "response_bytes": len(raw),
            "request_bytes": len(encoded or b""),
            "http_and_decode_ms": (parsed - begin) / 1e6,
            "server_ms": server,
        }
        return obj, metrics
    finally:
        c.close()


def percentiles(values):
    samples = sorted(values)

    def p(frac):
        x = (len(samples) - 1) * frac
        a = math.floor(x)
        return samples[a] + (samples[math.ceil(x)] - samples[a]) * (x - a)

    return {
        "p50": round(statistics.median(samples), 3),
        "p95": round(p(0.95), 3),
        "min": round(samples[0], 3),
        "max": round(samples[-1], 3),
    }


def combine(parts):
    combined = {k: sum(m[k] for m in parts) for k in parts[0] if k != "server_ms"}
    common = set.intersection(*(set(m["server_ms"]) for m in parts))
    combined["server_ms"] = {s: sum(m["server_ms"][s] for m in parts) for s in sorted(common)}
    return combined


def browser_case(browser, port, info, graph, name, count, mode, repetitions, warmups):
    """Measure completed fetch → result.rows with the shipped hydration helper in Chromium."""
    page = browser.new_page()
    try:
        page.goto(f"http://127.0.0.1:{port}/bench.html")
        page.add_script_tag(content=(ROOT / "web/preview.js").read_text(encoding="utf-8-sig"))
        raw = page.evaluate(
            """
          async ({info,graph,name,count,mode,repetitions,warmups}) => {
            let current, parsedAt, priorRows;
            const path = "/api/preview", url = location.origin + path;
            const request = async (path, body) => {
              const response = await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},
                body:JSON.stringify(body)});
              const result = await response.json();
              parsedAt = performance.now();
              if (!response.ok) throw Error(JSON.stringify(result));
              current = result.market ? (result.market.columns===null ? "reuse":"columns") : "rows";
              return result;
            };
            const hot = createMarketPreview(request,()=>info);
            const cases = [];
            for(let rep=0;rep<warmups+repetitions;rep++){
              const nodes = graph.nodes;
              if(name==="low-pass") nodes.find(n=>n.id==="ema").params.window=12+rep;
              else nodes.find(n=>n.id==="smooth").params.radius=4+rep;
              const end=info.end,start=end-(count-1)*info.step;
              const payload={graph,start,end,expected_dataset_revision:info.revision};
              const preview=mode==="legacy"?request:mode==="hot"?hot:createMarketPreview(request,()=>info);
              performance.clearResourceTimings();
              const begin=performance.now(), result=await preview(path,payload), finish=performance.now();
              if(result.rows?.length!==count || result.dataset_revision!==info.revision)
                throw Error("Unexpected browser response shape or revision");
              const expected = mode==="legacy"?"rows":mode==="hot"&&rep>0?"reuse":"columns";
              if(current!==expected || (expected==="reuse" && priorRows!==result.rows))
                throw Error("Unexpected browser transport or candle reuse");
              priorRows = mode==="hot" ? result.rows : null;
              const t=performance.getEntriesByName(url,"resource").at(-1);
              if(!t?.encodedBodySize) throw Error("Missing browser network timing");
              cases.push({client_ms:finish-begin,ttfb_ms:t.responseStart-t.startTime,
                transfer_ms:t.responseEnd-t.responseStart,post_transfer_decode_ms:Math.max(0,parsedAt-t.responseEnd),
                helper_after_json_ms:finish-parsedAt,response_bytes:t.encodedBodySize,transport:current});
            }
            return cases;
          }
        """,
            {
                "info": info,
                "graph": graph,
                "name": name,
                "count": count,
                "mode": mode,
                "repetitions": repetitions,
                "warmups": warmups,
            },
        )
        samples = raw[warmups:]
        return {
            "case": name,
            "hours": count,
            "mode": mode,
            "dataset_revision": info["revision"],
            "warmups": raw[:warmups],
            "samples": samples,
            "summary": {
                k: percentiles([s[k] for s in samples]) for k in samples[0] if k != "transport"
            },
        }
    finally:
        page.close()


def run_case(binary, archive, graphs, name, size, mode, repetitions, warmups, browser=None):
    is_sweep = name == "sweep"
    graph = graphs["low-pass" if is_sweep else name]
    with tempfile.TemporaryDirectory(prefix="quant-bench-") as work:
        root = Path(work)
        (root / "web").mkdir()
        (root / "data").mkdir()
        shutil.copyfile(archive, root / "data" / ("market" + archive.suffix))
        # A separate executable copy also permits rebuilding the original on Windows during a run.
        exe = shutil.copy2(binary, root / binary.name)
        with (root / "startup.log").open("wb") as stream:
            proc = subprocess.Popen(
                [str(exe), "--root", str(root), "--port", "0"],
                stdout=stream,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        stop = threading.Event()
        monitor = None
        close_memory = lambda: None
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                log = (root / "startup.log").read_text(errors="replace")
                found = re.search(r"http://127\.0\.0\.1:(\d+)/", log)
                if found:
                    break
                if proc.poll() is not None:
                    raise RuntimeError(log)
                time.sleep(0.025)
            else:
                raise RuntimeError("Server startup timed out")
            port = int(found[1])
            meta, _ = request(port, "/api/dataset")
            count = meta["rows"] if size == "full" else size
            if browser:
                (root / "web/bench.html").write_text(
                    "<!doctype html><meta charset=utf-8><title>Benchmark</title>", encoding="utf-8"
                )
                result = browser_case(
                    browser, port, meta, graph, name, count, mode, repetitions, warmups
                )
                result["window"] = size
                return result
            end = meta["end"]
            start = end - (count - 1) * meta["step"]
            interval = {"start": start, "end": end, "expected_dataset_revision": meta["revision"]}
            memory, close_memory = read_memory(proc.pid)
            idle, startup_peak = memory()
            peak = [idle]

            def poll():
                while not stop.wait(0.002):
                    peak[0] = max(peak[0], memory()[0])

            monitor = threading.Thread(target=poll, daemon=True)
            monitor.start()
            raw, prelim = [], []
            cached_rows, hint = None, None
            for rep in range(warmups + repetitions):
                parts = []
                edits = []
                total_start = time.perf_counter_ns()
                for base in SWEEP_WINDOWS if is_sweep else (0,):
                    expr = copy.deepcopy(graph)
                    node_id, param, value = (
                        ("ema", "window", (base if is_sweep else 12) + rep)
                        if name != "three-targets"
                        else ("smooth", "radius", 4 + rep)
                    )
                    for n in expr["nodes"]:
                        if n["id"] == node_id:
                            n["params"][param] = value
                            break
                    payload = {"graph": expr, **interval}
                    if mode != "legacy":
                        payload["response_format"] = "summary" if is_sweep else "compact"
                        if mode == "hot" and hint is not None and not is_sweep:
                            payload["market_cache"] = hint
                    requested = time.perf_counter_ns()
                    data, marks = request(port, "/api/run" if is_sweep else "/api/preview", payload)
                    hydration = time.perf_counter_ns()
                    if mode == "legacy":
                        rows = data["rows"]
                        if len(rows) != count:
                            raise AssertionError("Wrong number of rows")
                    elif is_sweep:
                        if not data.get("id") or not data.get("outputs") or data["rows"] != count:
                            raise AssertionError(
                                "Expected persisted summary, output statistics, and a candle count"
                            )
                    else:
                        m = data["market"]
                        if m["count"] != count:
                            raise AssertionError("Wrong columnar row count")
                        if m["columns"] is not None:
                            if hint and mode == "hot":
                                raise AssertionError("Market window cache was missed")
                            cols = m["columns"]
                            rows = [
                                {"time": m["start"] + i * m["step"], **dict(zip(FIELDS, vs))}
                                for i, vs in enumerate(zip(*(cols[k] for k in FIELDS)))
                            ]
                            if len(rows) != count:
                                raise AssertionError("Column lengths disagree")
                            cached_rows = rows if mode == "hot" else None
                            hint = {
                                "dataset_revision": meta["revision"],
                                "start": start,
                                "end": end,
                            }
                        elif mode == "hot" and cached_rows is not None:
                            rows = cached_rows
                        else:
                            raise AssertionError("Expected market columns")
                    ready = time.perf_counter_ns()
                    marks["hydrate_ms"] = (ready - hydration) / 1e6
                    marks["client_ms"] = (ready - requested) / 1e6
                    if data.get("dataset_revision") != meta["revision"]:
                        raise AssertionError("Archive changed")
                    if not is_sweep and any(
                        len(o["scores"]) != count or len(o["labels"]) != count
                        for o in data["outputs"]
                    ):
                        raise AssertionError(
                            "Score/label lengths disagree with the requested market clock"
                        )
                    edits.append({node_id + "." + param: value})
                    parts.append(marks)
                    del data
                    if not is_sweep or mode == "legacy":
                        del rows
                sample = combine(parts)
                sample["sample_wall_ms"] = (time.perf_counter_ns() - total_start) / 1e6
                sample["edits"] = edits
                (prelim if rep < warmups else raw).append(sample)
            final, lifetime = memory()
            stop.set()
            monitor.join()
            values = {
                k: percentiles([s[k] for s in raw])
                for k in raw[0]
                if k not in ("edits", "server_ms")
            }
            stages = {
                s: percentiles([r["server_ms"][s] for r in raw])
                for s in STAGES
                if all(s in r["server_ms"] for r in raw)
            }
            report = {
                "case": name,
                "hours": count,
                "window": size,
                "mode": mode,
                "dataset_revision": meta["revision"],
                "memory_bytes": {
                    "idle_after_ready": idle,
                    "startup_hwm": startup_peak,
                    "sampled_active_peak": max(peak[0], final),
                    "peak_over_idle": max(peak[0], final) - idle,
                    "lifetime_hwm_end": lifetime,
                    "final_rss": final,
                },
                "summary": values,
                "server_stages_ms": stages,
                "warmups": prelim,
                "samples": raw,
            }
            if is_sweep:
                snapshots = sorted((root / "data/runs").glob("r-*"))
                expected = len(SWEEP_WINDOWS) * (warmups + repetitions)
                if len(snapshots) != expected:
                    raise AssertionError(
                        f"Expected {expected} durable sweep runs; got {len(snapshots)}"
                    )
                saved, _ = request(port, "/api/runs/" + snapshots[-1].name[2:])
                if len(saved["rows"]) != count or len(saved["outputs"][0]["scores"]) != count:
                    raise AssertionError(
                        "The recorded summary did not retain a full replay snapshot"
                    )
                report["recorded_runs"] = {
                    "count": len(snapshots),
                    "record_files_bytes": sum(f.stat().st_size for d in snapshots for f in d.rglob("*") if f.is_file()),
                    "pinned_candle_bytes": sum(f.stat().st_size for f in (root / "data/market-tapes").glob("*.parquet")),
                }
            return report
        finally:
            stop.set()
            if monitor is not None:
                monitor.join()
            close_memory()
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def main():
    sys.path.insert(0,str(ROOT))
    import market_archive
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--archive", type=Path, default=market_archive.active_path(ROOT / "data"))
    parser.add_argument("--templates", type=Path, default=ROOT / "web/templates.json")
    parser.add_argument(
        "--chromium-reference",
        type=Path,
        help="Run the real Chromium client cross-check using this reference release and --binary as candidate.",
    )
    parser.add_argument("--mode", choices=("legacy", "compact", "hot"), default="legacy")
    parser.add_argument("--cases", nargs="+", choices=(*NAMES, "sweep"), default=[*NAMES, "sweep"])
    parser.add_argument(
        "--windows", nargs="+", choices=("168", "8760", "full"), default=["168", "8760", "full"]
    )
    parser.add_argument("--repetitions", type=int, default=7)
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.repetitions < 1 or args.warmups < 1:
        parser.error("Use at least one warmup and measured request.")
    graphs = {t["id"]: t["graph"] for t in json.loads(args.templates.read_bytes())}
    out = {
        "started_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "binary": args.binary.name,
        "binary_sha256": digest(args.binary),
        "archive_sha256": digest(args.archive),
        "dataset_revision": market_archive.read(args.archive)[1],
        "templates_sha256": digest(args.templates),
        "mode": args.mode,
        "repetitions": args.repetitions,
        "warmups": args.warmups,
        "timing_notes": "Loopback fresh TCP; identity encoding; TTFB from connect start through first response byte. client_ms includes JSON decode and Python row hydration. Sweep phase totals are sums across four serial recorded cases. sample_wall_ms also includes request construction and object disposal. Per-case fresh process, RSS sampled every ~2 ms during warmup plus measured requests; lifetime HWM includes startup.",
        "results": [],
    }
    args.output.parent.mkdir(exist_ok=True, parents=True)
    if args.chromium_reference:
        from playwright.sync_api import sync_playwright

        out["reference_sha256"] = digest(args.chromium_reference)
        out["preview_helper_sha256"] = digest(ROOT / "web/preview.js")
        out["mode"] = "chromium"
        out["timing_notes"] = (
            "Headless Chromium, native fetch/response.json and portable web/preview.js. "
            "One isolated server/page per release, transport and window. Identity of cached row arrays is asserted. "
            "client_ms ends when hydrated rows are available; chart rendering is outside the measurement."
        )
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            out["chromium_version"] = browser.version
            try:
                for version, binary, mode in [
                    ("reference", args.chromium_reference, "legacy"),
                    ("candidate", args.binary, "compact"),
                    ("candidate", args.binary, "hot"),
                ]:
                    for name in (c for c in args.cases if c != "sweep"):
                        for window in (v if v == "full" else int(v) for v in args.windows):
                            result = run_case(
                                binary,
                                args.archive,
                                graphs,
                                name,
                                window,
                                mode,
                                args.repetitions,
                                args.warmups,
                                browser,
                            )
                            result["release"] = version
                            if result["dataset_revision"] != out["dataset_revision"]:
                                raise RuntimeError(
                                    "The benchmark archive changed between test cases."
                                )
                            out["results"].append(result)
                            args.output.write_text(json.dumps(out, indent=2), encoding="utf-8")
                            print(
                                f"{version} Chromium {name} {window} {mode}: {result['summary']['client_ms']['p50']} ms",
                                flush=True,
                            )
            finally:
                browser.close()
        return
    for name in args.cases:
        windows = (
            [8760] if name == "sweep" else [int(w) if w != "full" else w for w in args.windows]
        )
        for w in windows:
            result = run_case(
                args.binary,
                args.archive,
                graphs,
                name,
                w,
                args.mode,
                args.repetitions,
                args.warmups,
            )
            if result["dataset_revision"] != out["dataset_revision"]:
                raise RuntimeError("The benchmark archive changed between test cases.")
            out["results"].append(result)
            args.output.write_text(json.dumps(out, indent=2), encoding="utf-8")
            print(
                f"{name:14s} {str(w):>5s} {args.mode:7s} client p50/p95 {result['summary']['client_ms']['p50']:8.2f}/{result['summary']['client_ms']['p95']:8.2f} ms  peak {result['memory_bytes']['sampled_active_peak']/2**20:.1f} MiB",
                flush=True,
            )


if __name__ == "__main__":
    main()
