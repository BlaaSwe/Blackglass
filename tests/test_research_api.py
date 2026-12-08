"""Loopback research API against real BTC inputs and isolated, disposable job storage."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
BINARY = ROOT / "target/release" / ("btc-quant-lab.exe" if os.name == "nt" else "btc-quant-lab")


@contextmanager
def server(home, python=sys.executable):
    log = home / "server.log"
    binary = home / BINARY.name
    shutil.copyfile(BINARY, binary)
    binary.chmod(0o700)
    with log.open("wb") as stream:
        proc = subprocess.Popen([binary, "--root", ROOT, "--port", "0", "--python", python],
                                env={**os.environ, "QUANT_LAB_RESEARCH_HOME": str(home)},
                                stdout=stream, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and proc.poll() is None:
            m = re.search(r"http://127\.0\.0\.1:\d+", log.read_text())
            if m:
                yield m[0] + "/api/research"
                return
            time.sleep(.025)
        raise RuntimeError(log.read_text())
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def fetch(base, path, body=None, headers=None, origin=True):
    head = {"Content-Type": "application/json"}
    if origin and body is not None:
        head["Origin"] = base.split("/api/")[0]
    req = Request(base + path, headers={**head, **(headers or {})},
                  data=None if body is None else json.dumps(body, allow_nan=False).encode())
    try:
        response = urlopen(req, timeout=30)
    except HTTPError as exc:
        response = exc
    with response:
        return response.status, response.read(), response.headers


class ResearchAPI(unittest.TestCase):
    def test_cancel_checkpoint_stale_writer_and_resume(self):
        with tempfile.TemporaryDirectory() as work:
            home = Path(work)
            with server(home) as base:
                catalog = json.loads(fetch(base, "/catalog")[1])
                config = catalog["defaults"]
                config.update(workers=1)
                code, wire, _ = fetch(base, "/jobs", config)
                self.assertEqual(code, 200, wire)
                key = json.loads(wire)["job_id"]
                path = "/jobs/" + key
                self.assertEqual(fetch(base, path+"/results")[0], 409)
                self.assertEqual(fetch(base, path+"/decision-evidence", {})[0], 409)
                self.assertIn(fetch(base, path+"/resume", {"workers": 1})[0], (409,429))
                self.assertEqual(fetch(base, "/jobs", config)[0], 429)
                code, wire, _ = fetch(base, path+"/cancel", {})
                self.assertEqual(code, 200, wire)
                self.assertTrue(json.loads(wire)["cancel_requested"])
                def stopped():
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline:
                        state = json.loads(fetch(base, path)[1])
                        if state["state"] != "running":
                            return state
                        time.sleep(.04)
                    self.fail("Job did not reach a stopped state")
                state = stopped()
                self.assertEqual(state["state"], "cancelled")
                code, wire, hdr = fetch(base, path+"/results")
                self.assertEqual(code, 200, wire)
                self.assertEqual(hdr["X-Content-SHA256"], hashlib.sha256(wire).hexdigest())
                self.assertTrue(any(r["state"]=="cancelled" for r in json.loads(wire)["runs"]))
                # The OS has released the writer. Simulate the last published status
                # before an abrupt exit, retaining the actual verified trial checkpoint.
                status_file = home / "jobs" / key / "job.json"
                status_file.write_text(json.dumps({**state, "state": "running"}))
                interrupted = stopped()
                self.assertEqual(interrupted["state"], "interrupted")
                self.assertEqual(interrupted["counts"]["running"], 0)
                checkpoint = status_file.parent / "attempts/0001.checkpoint.json"
                good = checkpoint.read_bytes()
                checkpoint.write_bytes(good.replace(b'"state":"cancelled"', b'"state":"completed"', 1))
                code, wire, _ = fetch(base, path+"/results")
                self.assertEqual(code, 409, wire)
                checkpoint.write_bytes(good)
                deadline = time.monotonic()+3
                while True:
                    code, wire, _ = fetch(base,path+"/resume", {"workers": 2})
                    if code != 429 or time.monotonic() >= deadline:
                        break
                    time.sleep(.04)
                self.assertEqual(code, 200, wire)
                terminal = stopped()
                self.assertEqual((terminal["state"], terminal["attempt"]), ("completed", 2))
                self.assertEqual(terminal["counts"]["completed"], 120)

    def test_execution_verification_and_native_polls(self):
        with tempfile.TemporaryDirectory() as work:
            home = Path(work)
            with server(home) as base:
                code, wire, _ = fetch(base, "/catalog")
                self.assertEqual(code, 200, wire)
                catalog = json.loads(wire)
                config = catalog["defaults"]
                config.update(name='épreuve "BTC"', workers=1, fold_end=catalog["folds"][0]["end"])
                config["grid"] = {"targets": ["forward_log", "forward_log"], "horizons": [3],
                                  "leverage": [1], "costs": [{"fee_bps": 4, "slippage_bps": 2}], "latency_ms": [0]}
                for bad in [{**config, "inputs": {"market": "../test"}}, {**config, "workers": 9},
                            {**config, "fold_end": catalog["folds"][0]["start"]},
                            {**config, "grid": {**config["grid"], "horizons": [1]*129}}]:
                    self.assertEqual(fetch(base, "/validate", bad)[0], 400)
                self.assertEqual(fetch(base, "/jobs", config, {"Origin": "https://example.com"})[0], 403)
                self.assertEqual(fetch(base, "/jobs", config, origin=False)[0], 403)
                code, wire, _ = fetch(base, "/validate", config)
                self.assertEqual(code, 200, wire)
                validated = json.loads(wire)
                self.assertEqual((validated["state"], validated["counts"]["skipped"]), ("valid", 1))
                self.assertEqual(json.loads(fetch(base, "/jobs")[1])["jobs"], [])
                code, wire, _ = fetch(base, "/jobs", config)
                self.assertEqual(code, 200, wire)
                started = json.loads(wire)
                key = started["job_id"]
                path = "/jobs/" + key
                self.assertEqual(started["state"], "running")
                self.assertEqual(started["spec_id"], validated["spec_id"])
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    state = json.loads(fetch(base, path)[1])
                    self.assertNotEqual(state["state"], "interrupted", state)
                    if state["state"] != "running":
                        break
                    time.sleep(.03)
                self.assertEqual(state["state"], "completed", state)
                self.assertEqual(json.loads(fetch(base, path+"/config")[1]), config)
                plan = json.loads(fetch(base, path+"/manifest")[1])
                query = path + "/decision-evidence"
                self.assertEqual(fetch(base, query, {}, origin=False)[0], 403)
                self.assertEqual(fetch(base, query, {}, {"Origin": "http://localhost:1"})[0], 403)
                self.assertEqual(fetch(base, query, [])[0], 400)
                self.assertEqual(fetch(base, query, {"unrecognized": "x"*4096})[0], 400)
                self.assertEqual(plan["folds"], catalog["folds"][:1])
                self.assertEqual(plan["pins"]["market"], catalog["provenance"]["inputs"]["market"])
                code, b, hdr = fetch(base, path+"/results")
                self.assertEqual(code, 200, b)
                self.assertEqual(b, (home / "jobs" / key / "results.json").read_bytes())
                digest = hashlib.sha256(b).hexdigest()
                self.assertEqual((hdr["X-Content-SHA256"], state["results_sha256"]), (digest, digest))
                self.assertEqual(fetch(base, path+"/results", headers={"If-None-Match": hdr["ETag"]})[:2], (304, b""))
                index = json.loads(b)
                row = next(r for r in index["runs"] if r["state"] == "completed")
                ledger_path = path+"/ledger/"+row["replay_id"]
                code, b, hdr = fetch(base, ledger_path)
                self.assertEqual(code, 200, b[:1000])
                receipt = json.loads(b)
                self.assertEqual((receipt["summary"], receipt["ledger_sha256"]), (row["summary"],row["ledger_sha256"]))
                self.assertEqual(hdr["X-Content-SHA256"], hashlib.sha256(b).hexdigest())
                self.assertEqual(fetch(base, ledger_path, headers={"If-None-Match": hdr["ETag"]})[0], 304)
                self.assertEqual(fetch(base, path+"/ledger/"+"0"*64)[0], 404)
            # Dropping the Python runtime must leave all status polls and verified terminal results usable.
            with server(home, str(home/"absent-python")) as base:
                for resource in ["/jobs", path]:
                    code, progress, headers = fetch(base, resource)
                    self.assertEqual(code, 200, progress)
                    digest_of_progress = hashlib.sha256(progress).hexdigest()
                    self.assertEqual(headers["ETag"], '"'+digest_of_progress+'"')
                    self.assertEqual(fetch(base, resource, headers={"If-None-Match": headers["ETag"]})[:2], (304, b""))
                    compact = json.loads(progress)
                    if resource == "/jobs":
                        compact = compact["jobs"][0]
                    self.assertEqual((compact["job_id"],compact["state"]), (key,"completed"))
                    self.assertNotIn("metrics", compact)
                self.assertEqual(fetch(base, path+"/results")[0], 200)
                published = home / "jobs" / key / "results.json"
                published.write_bytes(published.read_bytes() + b" ")
                code, err, _ = fetch(base, path+"/results", headers={"If-None-Match": '"'+digest+'"'})
                self.assertEqual(code, 409, err)
                self.assertIn("checksum", json.loads(err)["error"])


if __name__ == "__main__":
    unittest.main()
