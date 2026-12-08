"""Local experiment service. Scientific stage objects are separate from mutable job progress."""

from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import platform
import shutil
import tempfile
import time
import uuid

from jobs import (
    checked_read,
    checked_write,
    checkpoint_file,
    status,
    stopped_writer,
    write,
    writer,
)
from native import replay_many
from perp_files import freeze_market, read_tape
from record_tables import published_index, write_document
from spec import (
    FILES,
    ROOT,
    canonical,
    decode,
    file_hash,
    read,
    require,
    sources,
    validate,
    validate_axis,
    validate_study,
)
from stages import FitStage, StageStore, ident
from storage_compat import can_resume
import numpy

SCHEMA = 1
STATES = (
    "pending",
    "running",
    "completed",
    "skipped",
    "invalid",
    "failed",
    "cancelled",
)
BATCH = 12


def now():
    return datetime.now(timezone.utc).isoformat()


def runtime_profile():
    blas = (
        getattr(numpy.__config__, "CONFIG", {})
        .get("Build Dependencies", {})
        .get("blas", {})
    )
    return {
        "python": platform.python_version(),
        "numpy": numpy.__version__,
        "architecture": platform.machine(),
        "blas": {k: blas.get(k) for k in ("name", "version", "openblas configuration")},
    }


def counts(rows):
    states = Counter(r["state"] for r in rows)
    return {"total": len(rows), **{s: states[s] for s in STATES}}


def new_job(home, spec_path):
    job = home / "jobs" / uuid.uuid4().hex
    job.mkdir(parents=True)
    state = {
        "schema_version": SCHEMA,
        "job_id": job.name,
        "state": "queued",
        "spec_id": None,
        "name": spec_path.name,
        "attempt": 0,
        "created_at": now(),
        "updated_at": now(),
        "counts": counts([]),
        "metrics": {},
    }
    try:
        spec_path = spec_path.resolve(strict=True)
        shutil.copyfile(spec_path, job / "request.json")
        spec = read(job / "request.json")
        grid = list(validate(spec))
        state["name"] = spec["name"]
        pins = {}
        folder = job / "inputs"
        folder.mkdir()
        for k, file in FILES.items():
            path = (
                ROOT / "target/release" / file
                if k == "engine"
                else ROOT / spec["inputs"][k]
            )
            if k == "market":
                pins[k] = freeze_market(path, folder / "market.parquet")
                continue
            require(path.is_file(), f"Missing local {k}: {path}")
            shutil.copyfile(path, folder / file)
            if k == "engine" and os.name != "nt":
                (folder / file).chmod(0o700)
            pins[k] = file_hash(folder / file)
        study = read(folder / FILES["study"])
        validate_study(study, pins["market"])
        manifest = read(folder / FILES["source_manifest"])
        require(
            manifest.get("fixture", {}).get("sha256") == pins["market"],
            "Source manifest must pin the selected market file",
        )
        roles = read(folder / FILES["period_roles"])
        require(isinstance(roles.get("role"), str), "Missing period-role declaration")
        profile = read(folder / FILES["profile"])
        require(
            profile.get("end_policy") == "close_at_end",
            "Independent folds require terminal flattening",
        )
        fingerprints = sources()
        runtime = runtime_profile()
        context = ident(
            "experiment-context-v1",
            {
                "pins": pins,
                "sources": fingerprints,
                "schema": SCHEMA,
                "runtime": runtime,
            },
        )
        proposals, seen = [], set()
        for raw in grid:
            try:
                options = validate_axis(raw)
                pid = ident("proposal-v1", {"context": context, "options": options})
                record = {
                    "proposal_id": pid,
                    "options": options,
                    "state": "skipped" if pid in seen else "pending",
                }
                if pid in seen:
                    record["reason"] = "duplicate configuration"
                seen.add(pid)
            except (TypeError, ValueError) as exc:
                record = {
                    "proposal_id": ident(
                        "invalid-proposal-v1", {"context": context, "values": raw}
                    ),
                    "values": raw,
                    "state": "invalid",
                    "reason": str(exc),
                }
            proposals.append(record)
        plan = {
            "schema_version": SCHEMA,
            "market_parquet_sha256": file_hash(folder / "market.parquet"),
            "name": spec["name"],
            "context": context,
            "pins": pins,
            "sources": fingerprints,
            "folds": study["folds"],
            "period_role": study["period_role"],
            "source_role": roles["role"],
            "instrument": study["instrument"],
            "base_profile": profile,
            "proposals": proposals,
            "runtime": runtime,
        }
        plan["spec_id"] = ident("experiment-spec-v1", plan)
        checked_write(job / "plan.json", plan)
        state["spec_id"] = plan["spec_id"]
        state["counts"] = counts(initial_rows(plan))
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
    ) as exc:
        state.update(state="invalid", error=str(exc))
    write(job / "job.json", state)
    return job


def initial_rows(plan):
    rows = []
    for i, p in enumerate(plan["proposals"]):
        for d in plan["folds"]:
            key = {"proposal_id": p["proposal_id"], "dates": d}
            if p["state"] in ("skipped", "invalid"):
                key["entry_index"] = i
            row = {
                "trial_id": ident("trial-v1", key),
                "proposal_id": p["proposal_id"],
                "dates": d,
                "proposal_index": i,
                "state": p["state"],
            }
            if "options" in p:
                row.update(
                    target=p["options"]["target"],
                    horizon_bars=p["options"]["horizon_bars"],
                )
            if "reason" in p:
                row["reason"] = p["reason"]
            rows.append(row)
    return rows


def inputs(job, plan):
    paths = {k: job / "inputs" / f for k, f in FILES.items()}
    for k, path in paths.items():
        if k == "market" and (plan.get("market_parquet_sha256") or path.with_suffix(".parquet").is_file()):
            paths[k] = path.with_suffix(".parquet")
            if plan.get("market_parquet_sha256"):
                require(file_hash(paths[k]) == plan["market_parquet_sha256"], "Frozen market Parquet checksum mismatch")
            require(hashlib.sha256(read_tape(paths[k])[0]).hexdigest() == plan["pins"][k], "Frozen market revision mismatch")
            continue
        require(
            file_hash(path) == plan["pins"][k],
            f"Frozen {k} file is missing or damaged; restore the pinned bytes",
        )
    return paths


def job_plan(job):
    plan = checked_read(job / "plan.json")
    state = read(job / "job.json")
    require(
        plan["spec_id"]
        == state["spec_id"]
        == ident(
            "experiment-spec-v1", {k: v for k, v in plan.items() if k != "spec_id"}
        ),
        "Job and plan fingerprints differ",
    )
    return plan


def policy(plan, index):
    opt = plan["proposals"][index]["options"]
    return {
        **plan["base_profile"],
        **{k: opt[k] for k in ("fee_bps", "slippage_bps", "leverage")},
    }


def replay_key(plan, row, fit, profile):
    delay = plan["proposals"][row["proposal_index"]]["options"]["latency_ms"]
    return ident(
        "execution-replay-v1",
        {
            "fold": fit["fold_id"],
            "fit": fit["fit_id"],
            "profile": profile,
            "orders": ident("issued-orders-v1", fit["orders"]),
            "latency_ms": delay,
            "engine": plan["pins"]["engine"],
            "adapter": plan["sources"]["experiments/native.py"],
            "schema": SCHEMA,
        },
    )


def results(job):
    state = status(job)
    if not (job / "plan.json").exists():
        return {
            "schema_version": SCHEMA,
            "spec_id": None,
            "state": state["state"],
            "error": state.get("error"),
            "proposals": [],
            "runs": [],
        }
    plan = job_plan(job)
    if state.get("results_sha256") and state["state"] in (
        "completed",
        "completed_with_errors",
    ):
        return published_index(job, state)
    checkpoint = checkpoint_file(job, state["attempt"])
    rows = checked_read(checkpoint) if checkpoint.is_file() else initial_rows(plan)
    if state["state"] == "interrupted":
        for row in rows:
            if row["state"] == "running":
                row.update(
                    state="interrupted",
                    reason="Writer stopped before this run was confirmed",
                )
    return result_index(plan, rows)


def result_index(plan, rows):
    return {
        "schema_version": SCHEMA,
        "spec_id": plan["spec_id"],
        "name": plan["name"],
        "instrument": plan["instrument"],
        "period_role": plan["period_role"],
        "input_revisions": plan["pins"],
        "base_profile": plan["base_profile"],
        "proposals": [
            {k: v for k, v in p.items() if k != "state"} for p in plan["proposals"]
        ],
        "runs": rows,
    }


def replay_tape_path(plan, store, fold, work):
    if "market_parquet_sha256" in plan:
        saved = store.path("fold", fold["fold_id"])
        if saved.suffix == ".parquet" and saved.is_file():
            return saved
        from tape_table import tape_table, write_table
        path = Path(work) / (fold["fold_id"] + ".parquet")
        if not path.exists():
            write_table(path, tape_table(fold["tape"]))
    else:
        # Older studies pin their original executable, which consumes JSON.
        path = Path(work) / (fold["fold_id"] + ".json")
        if not path.exists():
            write(path, fold["tape"])
    return path


def execute(
    home, job, workers=3, serial=False, stop_after=None, stop=None, notify=None
):
    require(
        type(workers) is int and 1 <= workers <= 8, "workers must be between 1 and 8"
    )
    require(
        stop_after is None or (type(stop_after) is int and stop_after >= 1),
        "stop-after must be positive",
    )
    with writer(job):
        state = read(job / "job.json")
        if state["state"] == "invalid":
            return state
        plan = job_plan(job)
        rows = initial_rows(plan)
        if state["attempt"]:
            previous = (
                stopped_writer(job, state) if state["state"] == "running" else state
            )
            checked_write(
                job / "attempts" / f"{state['attempt']:04d}.status.json", previous
            )
        state.update(
            state="running",
            attempt=state["attempt"] + 1,
            updated_at=now(),
            counts=counts(rows),
            metrics={},
            started_at=now(),
        )
        for key in ("error", "message", "results_sha256", "results_parquet_sha256"):
            state.pop(key, None)
        attempts_started = time.perf_counter()
        metrics = Counter()

        def publish(checkpoint=True):
            if checkpoint:
                checked_write(
                    checkpoint_file(job, state["attempt"]),
                    [
                        {
                            k: v
                            for k, v in row.items()
                            if k not in ("summary", "predictive")
                        }
                        for row in rows
                    ],
                )
            state.update(counts=counts(rows), updated_at=now(), metrics=dict(metrics))
            write(job / "job.json", state)
            if notify:
                notify(state)

        def cancelled():
            if stop is not None and stop.is_set():
                return True
            marker = job / "cancel.json"
            return marker.is_file() and read(marker).get("attempt") == state["attempt"]

        publish()
        try:
            paths = inputs(job, plan)
            require(
                can_resume(plan["sources"], sources()),
                "Runner source revision has changed. Launch a new study or restore the pinned sources.",
            )
            require(
                runtime_profile() == plan["runtime"],
                "Fitting runtime differs from the frozen experiment. Restore it or launch a new study.",
            )
            store = StageStore(home / "cache")

            def fit_stage(use_cache):
                return FitStage(
                    paths["engine"],
                    paths["market"],
                    paths["graph"],
                    paths["study"],
                    store,
                    use_cache=use_cache,
                )

            shared = None if serial else fit_stage(True)
            groups = defaultdict(list)
            for idx, row in enumerate(rows):
                if row["state"] == "pending":
                    key = (
                        (idx,)
                        if serial
                        else (row["dates"]["start"], row["horizon_bars"])
                    )
                    groups[key].append(row)
            workers = 1 if serial else workers
            future_cases = {}
            admitted = 0

            def finish():
                for future in wait(future_cases, return_when=FIRST_COMPLETED).done:
                    batch = future_cases.pop(future)
                    try:
                        records = future.result()
                    except (OSError, ValueError, RuntimeError) as exc:
                        records = {
                            r["replay_id"]: {"error": str(exc)} for r, _ in batch
                        }
                    for row, case in batch:
                        out = records[row["replay_id"]]
                        if "error" in out:
                            row.update(state="failed", reason=out["error"])
                        else:
                            require(
                                out["replay_id"] == row["replay_id"]
                                and isinstance(out["summary"], dict)
                                and len(out["ledger_sha256"]) == 64,
                                "Invalid native replay result",
                            )
                            store.put("replay", row["replay_id"], out)
                            row.update(
                                state="completed",
                                summary=out["summary"],
                                ledger_sha256=out["ledger_sha256"],
                            )
                    publish()

            with tempfile.TemporaryDirectory(
                prefix="ql-folds-"
            ) as work, ThreadPoolExecutor(max_workers=workers) as pool:
                for group in groups.values():
                    if cancelled() or (stop_after and admitted >= stop_after):
                        break
                    while len(future_cases) >= workers:
                        finish()
                    if cancelled():
                        break
                    selected = (
                        group[: max(0, stop_after - admitted)] if stop_after else group
                    )
                    admitted += len(selected)
                    dates, horizon = selected[0]["dates"], selected[0]["horizon_bars"]
                    stage = shared if shared is not None else fit_stage(False)
                    try:
                        fold = stage.fold(dates)
                        fits = stage.fits(
                            dates,
                            horizon,
                            list(dict.fromkeys(r["target"] for r in selected)),
                        )
                        if serial:
                            store.put("fold", fold["fold_id"], fold)
                            for fit in fits.values():
                                store.put("fit", fit["fit_id"], fit)
                        tape_file = replay_tape_path(plan, store, fold, work)
                    except (
                        ValueError,
                        KeyError,
                        TypeError,
                        RuntimeError,
                        OSError,
                    ) as exc:
                        for row in selected:
                            row.update(state="failed", reason=str(exc))
                        publish()
                        continue
                    finally:
                        if serial:
                            metrics.update(stage.metrics)
                    batch = []
                    for row in selected:
                        fit = fits[row["target"]]
                        prof = policy(plan, row["proposal_index"])
                        rid = replay_key(plan, row, fit, prof)
                        row.update(
                            fold_id=fold["fold_id"],
                            fit_id=fit["fit_id"],
                            replay_id=rid,
                            n_train=fit["n_train"],
                            training_ids_sha256=fit["training_ids_sha256"],
                            predictive=fit["predictive"],
                        )
                        cached = store.get("replay", rid) if not serial else None
                        if cached is not None:
                            require(
                                cached["replay_id"] == rid,
                                "Cached replay identity mismatch",
                            )
                            row.update(
                                state="completed",
                                ledger_sha256=cached["ledger_sha256"],
                                summary=cached["summary"],
                            )
                            metrics["replay_hits"] += 1
                            continue
                        delay = plan["proposals"][row["proposal_index"]]["options"][
                            "latency_ms"
                        ]
                        batch.append(
                            (
                                row,
                                {
                                    "replay_id": rid,
                                    "profile": prof,
                                    "orders": {
                                        "latency_ms": delay,
                                        "decisions": fit["orders"],
                                    },
                                },
                            )
                        )
                        row["state"] = "running"
                        metrics["replay_misses"] += 1
                    for i in range(0, len(batch), BATCH):
                        while len(future_cases) >= workers:
                            finish()
                        part = batch[i : i + BATCH]
                        fut = pool.submit(
                            replay_many,
                            paths["engine"],
                            tape_file,
                            [c for _, c in part],
                        )
                        future_cases[fut] = part
                        metrics["native_batches"] += 1
                        metrics["native_cases"] += len(part)
                    publish()
                while future_cases:
                    finish()
            if shared is not None:
                metrics.update(shared.metrics)
            for k, v in store.metrics.items():
                metrics["store_" + k] = v
            for k in (
                "native_batches",
                "native_cases",
                "replay_hits",
                "replay_misses",
                "feature_exports",
                "fit_groups_computed",
            ):
                metrics.setdefault(k, 0)
            if cancelled():
                for row in rows:
                    if row["state"] == "pending":
                        row.update(
                            state="cancelled", reason="user requested cancellation"
                        )
                state["state"] = "cancelled"
            elif any(r["state"] == "pending" for r in rows):
                state["state"] = "interrupted"
            else:
                state["state"] = (
                    "completed_with_errors"
                    if any(r["state"] in ("invalid", "failed") for r in rows)
                    else "completed"
                )
                index = result_index(plan, rows)
                write_document(job / "results.parquet", index, ["runs"])
                destination = job / "results.json"
                write(destination, index)
                checksum = hashlib.sha256(canonical(index) + b"\n").hexdigest()
                require(
                    file_hash(destination) == checksum,
                    "Result index failed publication verification",
                )
                state["results_sha256"] = checksum
                state["results_parquet_sha256"] = file_hash(job / "results.parquet")
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            state.update(state="failed", error=str(exc))
            for row in rows:
                if row["state"] in ("pending", "running"):
                    row.update(state="failed", reason=str(exc))
        metrics["attempt_wall_seconds"] = time.perf_counter() - attempts_started
        publish()
        return state


def cancel(job):
    state = status(job)
    if state["state"] in ("running", "queued"):
        attempt = state["attempt"] + int(state["state"] == "queued")
        write(job / "cancel.json", {"attempt": attempt, "requested_at": now()})
        return {
            "schema_version": SCHEMA,
            "job_id": job.name,
            "cancel_requested": True,
            "attempt": attempt,
        }
    return {
        "schema_version": SCHEMA,
        "job_id": job.name,
        "cancel_requested": False,
        "state": state["state"],
    }


def ledger(home, job, rid):
    require(isinstance(rid, str) and len(rid) == 64, "Expected a full replay ID")
    index = results(job)
    row = next(
        (
            r
            for r in index["runs"]
            if r.get("replay_id") == rid and r["state"] == "completed"
        ),
        None,
    )
    require(row is not None, "This job has no completed replay with that ID")
    plan = job_plan(job)
    paths = inputs(job, plan)
    cache = StageStore(home / "cache")
    fit = cache.get("fit", row["fit_id"])
    fold = cache.get("fold", row["fold_id"])
    require(
        fit is not None and fold is not None,
        "A required fit or fold is missing or damaged. Resume the job to rebuild it.",
    )
    prof = policy(plan, row["proposal_index"])
    require(
        fit["fold_id"] == row["fold_id"] and replay_key(plan, row, fit, prof) == rid,
        "Replay dependencies disagree",
    )
    delay = plan["proposals"][row["proposal_index"]]["options"]["latency_ms"]
    case = {
        "replay_id": rid,
        "profile": prof,
        "orders": {"latency_ms": delay, "decisions": fit["orders"]},
    }
    with tempfile.TemporaryDirectory() as work:
        path = replay_tape_path(plan, cache, fold, work)
        out = replay_many(paths["engine"], path, [case], full=True)[rid]
    expected = row.get("summary")
    if expected is None:
        saved = cache.get("replay", rid)
        require(
            saved is not None,
            "Replay summary is missing or damaged. Resume the job to rebuild it.",
        )
        expected = saved["summary"]
    require(
        out.get("ledger_sha256") == row["ledger_sha256"] and out["summary"] == expected,
        "Regenerated ledger differs from its published commitment",
    )
    return out
