"""Local, foreground interface to Blackglass research jobs. Progress goes to stderr."""

import argparse
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading

from jobs import Busy, attempts, get_job, status, write
from spec import ROOT, file_hash


def emit(obj, stream):
    print(
        json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False),
        file=stream,
        flush=True,
    )


def progress(state):
    emit(
        {key: state[key] for key in ("job_id", "state", "attempt", "counts")},
        sys.stderr,
    )


def export_ledger(path, obj):
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "ledger.json"
        write(staged, obj)
        digest = file_hash(staged)
        os.link(staged, path)  # Atomic create. An existing export is never overwritten.
    return {
        "schema_version": 1,
        "replay_id": obj["replay_id"],
        "ledger_sha256": obj["ledger_sha256"],
        "path": str(path),
        "bytes": path.stat().st_size,
        "file_sha256": digest,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--home",
        type=Path,
        default=ROOT / "data/research-jobs",
        help="Local job and stage directory",
    )
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="List studies and progress")
    commands.add_parser(
        "validate", help="Check spec, data pins, folds and proposed settings"
    ).add_argument("spec", type=Path)
    for action in ("launch", "resume"):
        p = commands.add_parser(action)
        if action == "launch":
            p.add_argument("spec", type=Path)
        else:
            p.add_argument("job_id")
        p.add_argument("--workers", type=int, choices=range(1, 9), default=3)
        p.add_argument(
            "--serial",
            action="store_true",
            help="Uncached per-trial scientific reference",
        )
        p.add_argument(
            "--stop-after",
            type=int,
            help="Drain after admitting this many valid trials",
        )
    for action in ("status", "cancel", "attempts", "manifest", "results", "ledger"):
        p = commands.add_parser(action)
        p.add_argument("job_id")
        if action == "attempts":
            p.add_argument(
                "--attempt",
                type=int,
                help="Include the trial checkpoint from this attempt",
            )
        if action == "ledger":
            p.add_argument("replay_id")
            p.add_argument(
                "--out", type=Path, help="Create a full JSON ledger at this new path"
            )
        if action == "results":
            p.add_argument("--replay", help="Return one completed replay row")
    args = parser.parse_args(argv)
    home = args.home.resolve()
    try:
        if args.action == "list":
            jobs = []
            for path in (home / "jobs").glob("*/job.json"):
                try:
                    jobs.append(status(path.parent))
                except (ValueError, KeyError, OSError) as exc:
                    jobs.append(
                        {
                            "job_id": path.parent.name,
                            "state": "unreadable",
                            "error": str(exc),
                        }
                    )
            jobs.sort(key=lambda s: s.get("created_at", ""), reverse=True)
            output = {"schema_version": 1, "jobs": jobs}
        elif args.action in ("status", "cancel", "attempts"):
            job = get_job(home, args.job_id)
            if args.action == "status":
                output = status(job)
            elif args.action == "attempts":
                output = attempts(job, args.attempt)
            else:
                from runner import cancel

                output = cancel(job)
        elif args.action == "validate":
            from runner import new_job, job_plan

            with tempfile.TemporaryDirectory() as work:
                job = new_job(Path(work), args.spec)
                state = status(job)
                output = {
                    k: state[k]
                    for k in ("schema_version", "name", "state", "spec_id", "counts")
                }
                if state["state"] == "invalid":
                    output["error"] = state["error"]
                else:
                    plan = job_plan(job)
                    output.update(
                        state="invalid" if state["counts"]["invalid"] else "valid",
                        proposals=plan["proposals"],
                        folds=plan["folds"],
                    )
        elif args.action in ("launch", "resume"):
            from runner import execute, new_job

            if args.stop_after is not None and args.stop_after < 1:
                raise ValueError("--stop-after must be positive")
            job = (
                new_job(home, args.spec)
                if args.action == "launch"
                else get_job(home, args.job_id)
            )
            stop = threading.Event()
            old_handler = signal.signal(signal.SIGINT, lambda signum, frame: stop.set())
            try:
                output = execute(
                    home,
                    job,
                    args.workers,
                    args.serial,
                    args.stop_after,
                    stop,
                    progress,
                )
            finally:
                signal.signal(signal.SIGINT, old_handler)
        else:
            from runner import job_plan, results, ledger

            job = get_job(home, args.job_id)
            if args.action == "manifest":
                output = job_plan(job)
            elif args.action == "results":
                output = results(job)
                if args.replay:
                    row = next(
                        (
                            r
                            for r in output["runs"]
                            if r.get("replay_id") == args.replay
                        ),
                        None,
                    )
                    if row is None:
                        raise ValueError("This job has no such replay")
                    output = {"schema_version": 1, "run": row}
            else:
                output = ledger(home, job, args.replay_id)
                if args.out:
                    output = export_ledger(args.out, output)
        emit(output, sys.stdout)
        return (
            2
            if output.get("state") in ("failed", "invalid", "completed_with_errors")
            else 0
        )
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        emit(
            {
                "schema_version": 1,
                "error": str(exc),
                "state": "busy" if isinstance(exc, Busy) else "error",
            },
            sys.stdout,
        )
        return 3 if isinstance(exc, Busy) else 2


if __name__ == "__main__":
    sys.exit(main())
