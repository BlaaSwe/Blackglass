"""Batch the same local Rust order replay used by the walk-forward study."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile


def _verified_full_receipt(path):
    # Rust commits to the compact UTF-8 ledger value. Re-encoding a parsed
    # dictionary with Python's float formatting can change those bytes.
    wire = path.read_bytes().decode("utf-8")
    header = re.match(r'^\{"schema_version":1,"market_sha256":"([0-9a-f]{64})","detail":"full","results":\[', wire)
    if not header:
        raise RuntimeError("Unexpected native full batch header.")
    pos = header.end()
    decoder = json.JSONDecoder()

    def take(literal):
        nonlocal pos
        if not wire.startswith(literal, pos):
            raise RuntimeError(f"Malformed native full batch at character {pos}.")
        pos += len(literal)

    def value():
        nonlocal pos
        result, pos = decoder.raw_decode(wire, pos)
        return result

    records = []
    while not wire.startswith("]", pos):
        if records:
            take(",")
        take("{")
        if wire.startswith('"error":', pos):
            take('"error":')
            record = {"error": value()}
            if not isinstance(record["error"], str):
                raise RuntimeError("Invalid native batch error.")
        else:
            take('"ledger":')
            start = pos
            ledger = value()
            actual = hashlib.sha256(wire[start:pos].encode("utf-8")).hexdigest()
            take(',"ledger_sha256":')
            record = {"ledger": ledger, "ledger_sha256": value()}
            if not isinstance(ledger, dict):
                raise RuntimeError("Invalid native ledger body.")
        take(',"replay_id":')
        record["replay_id"] = value()
        if "ledger" in record:
            if actual != record["ledger_sha256"]:
                raise RuntimeError(f"Native ledger SHA-256 mismatch for {record['replay_id']!r}.")
            take(',"summary":')
            record["summary"] = value()
            if not isinstance(record["summary"], dict):
                raise RuntimeError("Invalid native ledger summary.")
        take("}")
        records.append(record)
    take("]}")
    if wire[pos:] not in ("", "\n"):
        raise RuntimeError("Unexpected trailing data in native full batch.")
    return {"schema_version": 1, "market_sha256": header[1], "detail": "full", "results": records}


def replay_many(binary, tape_path, cases, full=False):
    """Return records keyed by replay_id; a case-level error leaves its siblings usable.

    Full mode returns the native economic ledger whose compact, sorted-key serde_json
    representation was hashed (without a trailing newline). This excludes file-input
    provenance and the empty graph-signals array from the standalone orders command.
    """
    results = {}
    sent = []
    seen = set()
    with tempfile.TemporaryDirectory(prefix="quant-replay-batch-") as work:
        path = Path(work) / "cases.json"
        with path.open("w", encoding="utf-8", newline="") as file:
            file.write('{"cases":[')
            for case in cases:
                replay_id = case.get("replay_id") if isinstance(case, dict) else None
                if not isinstance(replay_id, str) or not replay_id.strip() or replay_id in seen:
                    raise ValueError(f"Missing, invalid or duplicate replay_id {replay_id!r}")
                seen.add(replay_id)
                try:
                    encoded = json.dumps(case, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
                except (TypeError, ValueError) as exc:
                    results[replay_id] = {"replay_id": replay_id, "error": str(exc)}
                    continue
                if sent:
                    file.write(",")
                file.write(encoded)
                sent.append(replay_id)
            file.write("]}")
        if not sent:
            return results

        args = [str(binary), "--strategy", "batch", "--data", str(tape_path),
                "--cases", str(path), "--detail", "full" if full else "summary"]
        output = Path(work) / "ledgers.json"
        if full:
            args.extend(["--output", str(output)])
        run = subprocess.run(args, capture_output=True)
        if run.returncode:
            raise RuntimeError(f"Native batch replay failed ({run.returncode}): {run.stderr.decode(errors='replace').strip()}")
        if full:
            payload = _verified_full_receipt(output)
        else:
            payload = json.loads(run.stdout)
        records = payload["results"]
        if payload["schema_version"] != 1 or [r["replay_id"] for r in records] != sent:
            raise RuntimeError("The native batch receipt does not match the requested replay IDs.")
        results.update((r["replay_id"], r) for r in records)
    return results
