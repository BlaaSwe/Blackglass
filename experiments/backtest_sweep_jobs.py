"""Durable admission, selection receipts and verified Parquet output for graph sweeps."""
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import re
import tempfile
import time
import sys

from jobs import Busy, checked_read, checked_write, writer
from record_tables import read_document, write_document
from spec import canonical, file_hash


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Cancelled(BaseException):
    """Cancellation at a replay boundary must not be interpreted as a failed candidate."""


class Conflict(ValueError):
    pass


def state_of(folder):
    state = checked_read(folder / "state.json")
    if state["id"] != folder.name or state["plan_id"][:32] != folder.name:
        raise Conflict("Sweep status does not match its frozen identity")
    if state["state"] == "running":
        try:
            with writer(folder):
                state = checked_read(folder / "state.json")
                if state["state"] == "running":
                    state = {**state, "state":"interrupted"}
        except Busy:
            pass
    return state


def exposure(home, research, key, instrument, start, end):
    """Count known local overlaps, including failed sweeps. Never infer freshness from zero."""
    counts = dict(prior_overlapping_sweeps=0, prior_declared_proposals=0,
                  prior_overlapping_backtests=0, prior_overlapping_studies=0, unreadable_records=0)
    examples = []
    def overlaps(a,b):
        return isinstance(a,str) and isinstance(b,str) and a[:10] < end and start < b[:10]
    def example(kind, key, a, b):
        if len(examples) < 20:
            examples.append({"kind":kind,"id":key,"overlap_start":max(start,a[:10]),"overlap_end":min(end,b[:10])})
    for path in sorted((home / "sweeps").glob("*/state.json")):
        if path.parent.name == key:
            continue
        try:
            info = checked_read(path)
            if info["instrument"] == instrument and overlaps(info["start"],info["end"]):
                counts["prior_overlapping_sweeps"] += 1
                counts["prior_declared_proposals"] += info["counts"]["proposals"]
                example("sweep",info["id"],info["start"],info["end"])
        except (OSError, KeyError, ValueError, TypeError):
            counts["unreadable_records"] += 1
    for path in sorted(home.glob("b-*/summary.json")):
        try:
            info = checked_read(path)
            if "sweep_trial" not in info and info["instrument"] == instrument and overlaps(info["settings"]["start"],info["settings"]["end"]):
                counts["prior_overlapping_backtests"] += 1
                example("backtest",info["id"],info["settings"]["start"],info["settings"]["end"])
        except (OSError, KeyError, ValueError, TypeError):
            counts["unreadable_records"] += 1
    for path in sorted((research / "jobs").glob("*/plan.json")):
        try:
            p = checked_read(path)
            if p["instrument"] == instrument and any(overlaps(f["start"],f["end"]) for f in p["folds"]):
                counts["prior_overlapping_studies"] += 1
                for fold in p["folds"]:
                    if overlaps(fold["start"],fold["end"]):
                        example("study evaluation",path.parent.name,fold["start"],fold["end"])
        except (OSError, KeyError, ValueError, TypeError):
            counts["unreadable_records"] += 1
    return {**counts,"overlap_examples":examples,"examples_limit":20,
            "scope":"Earlier recorded sweeps, single backtests and study evaluation windows on this instrument in these local stores, at admission. Dates are UTC, end exclusive. Manual chart views, deleted records, other stores and externally inspected data are untracked."}


def _engine(spec):
    if isinstance(spec, dict) and "search" in spec:
        search = spec["search"]
        if isinstance(search, dict) and search.get("method") == "successive_halving":
            import backtest_search as engine
        else:
            import optimizer_search as engine
    else:
        import backtest_sweep as engine
    return engine


def prepare(client, request):
    return _engine(request["spec"]).prepare_sweep(client, request["graph"], request["settings"], request["spec"])


def launch(client, home, research, request, plan, acknowledge, retry=False):
    plan_id = plan["plan_id"]
    if not re.fullmatch(r"[a-f0-9]{64}",plan_id) or request["plan_id"] != plan_id:
        raise Conflict("The reviewed plan differs from the current graph, settings, data or engine. Review it again.")
    base = home / "sweeps"
    base.mkdir(parents=True,exist_ok=True)
    key = plan_id[:32]
    folder = base / key
    with ExitStack() as locks:
        def reusable():
            if folder.exists():
                state = state_of(folder)
                if state["plan_id"] != plan_id or checked_read(folder/"plan.json") != plan:
                    raise Conflict("Saved sweep plan failed identity verification")
                if not retry or state["state"] in ("running","completed"):
                    acknowledge(state)
                    return True
            return False
        if reusable():
            return
        try:
            locks.enter_context(writer(base))
        except Busy:
            if reusable():
                return
            raise
        if reusable():
            return
        if not folder.exists():
            settings = plan["settings"]
            instrument = "BINANCE:USD-M:BTCUSDT" if request["graph"].get("dataset_id") else "BINANCE:SPOT:BTCUSDT"
            previous = exposure(home,research,key,instrument,settings["start"],settings["end"])
            state = {"schema_version":1,"id":key,"plan_id":plan_id,"name":request["graph"]["name"],
                     "instrument":instrument,"start":settings["start"],"end":settings["end"],
                     "counts":plan["counts"],"attempt":0,"created_at":time.time(),"state":"interrupted",
                     "exposure":previous}
            if plan.get("search", {}).get("version") == 2:
                state["search"] = {field:plan["search"][field] for field in ("method","training")}
            with tempfile.TemporaryDirectory(dir=base,prefix=".staging-") as temp:
                stage = Path(temp)/"job"
                stage.mkdir()
                checked_write(stage/"plan.json",plan)
                checked_write(stage/"request.json",request)
                checked_write(stage/"state.json",state)
                os.replace(stage,folder)
        locks.enter_context(writer(folder))
        state = checked_read(folder/"state.json")
        # Always execute the originally accepted request, even on retry.
        original = checked_read(folder/"request.json")
        attempt = state["attempt"]+1
        if state["attempt"] and state["state"] == "running":
            checked_write(folder/f"attempt-{state['attempt']}"/"end.json",
                          {**state,"state":"interrupted","error":"Previous worker exited before publishing an outcome."})
        attempt_dir = folder / f"attempt-{attempt}"
        attempt_dir.mkdir(exist_ok=True)
        state = {**state,"attempt":attempt,"state":"running","progress":{"done":0,"total":plan["counts"]["replays"]},
                 "started_at":time.time(),"error":None}
        checked_write(folder/"state.json",state)
        checked_write(attempt_dir/"start.json",state)
        try:
            acknowledge(state)
        except BrokenPipeError:
            pass  # The accepted request already has a stable recoverable ID.
        receipts = []
        trial_receipts = []
        def check_cancel():
            if (attempt_dir/"cancel.json").is_file():
                raise Cancelled()
        def progress(done,total):
            check_cancel()
            state["progress"] = {"done":done,"total":total}
            checked_write(folder/"state.json",state)
        def seal(record):
            check_cancel()
            sha = digest(canonical(record))
            receipt = {"sequence":len(receipts)+1,"committed_at":time.time(),"fold_id":record["fold_id"],
                       "selected_id":record.get("selected_id"),"selection_id":record["selection_id"],
                       "record_sha256":sha}
            checked_write(attempt_dir/f"selection-{len(receipts)+1}.json", {"receipt":receipt,"record":record})
            receipts.append(receipt)
        def capture(row):
            receipt = {k:row[k] for k in ("trial_id","proposal_id","fold_id","stage","state","error",
                                           "proposal_ordinal","space_index","proposal_source") if k in row}
            receipt["record_sha256"] = digest(canonical(row))
            receipt["sequence"] = len(trial_receipts)+1
            checked_write(attempt_dir/f"trial-{receipt['sequence']:04d}.json",receipt)
            trial_receipts.append(receipt)

        try:
            report = _engine(original["spec"]).run_sweep(
                client,original["graph"],original["settings"],original["spec"],
                progress=progress,expected_plan=plan,on_selection=seal,on_trial=capture)
            check_cancel()
            if report["plan"] != plan:
                raise Conflict("Engine returned a different plan from the admitted plan")
            reported = list(report["fold_results"])
            if report.get("confirmation"):
                reported.append(report["confirmation"])
            if [(r["fold_id"],r["selection_id"]) for r in reported] != [(r["fold_id"],r["selection_id"]) for r in receipts]:
                raise Conflict("Reported fold selections differ from the pre-evaluation receipts")
            if [r["record_sha256"] for r in trial_receipts] != [digest(canonical(r)) for r in report["trials"]]:
                raise Conflict("Reported trial results differ from the execution receipts")
            report.update(id=key,attempt=attempt,exposure=state["exposure"],selection_receipts=receipts,
                          trial_receipts_sha256=digest(canonical(trial_receipts)),
                          frozen_request=original)
            groups = [k for k in ("trials","daily_returns","proposals") if k in report]
            write_document(attempt_dir/"report.parquet",report,groups)
            check_cancel()
            state.update(state="completed",report_sha256=digest(canonical(report)+b"\n"),
                         parquet_sha256=file_hash(attempt_dir/"report.parquet"))
        except Cancelled:
            state.update(state="cancelled",error="Stopped at a replay boundary.")
        except Exception as exc:
            state.update(state="failed",error=str(exc)[:2048] or type(exc).__name__)
        state.update(finished_at=time.time(),committed_selections=len(receipts),recorded_trials=len(trial_receipts))
        checked_write(attempt_dir/"end.json",state)
        checked_write(folder/"state.json",state)


def report_bytes(folder):
    state = state_of(folder)
    if state["state"] != "completed":
        raise Conflict("The sweep has no completed report")
    path = folder / f"attempt-{state['attempt']}" / "report.parquet"
    if file_hash(path) != state["parquet_sha256"]:
        raise Conflict("The published sweep Parquet checksum differs from its receipt")
    report = read_document(path)
    if report["id"] != folder.name or report["attempt"] != state["attempt"] or report["plan"]["plan_id"] != state["plan_id"]:
        raise Conflict("The selected sweep identity differs from the published report")
    if report["plan"] != checked_read(folder/"plan.json") or report["frozen_request"] != checked_read(folder/"request.json"):
        raise Conflict("The published report differs from the registered request or plan")
    for i, receipt in enumerate(report["selection_receipts"],1):
        committed = checked_read(path.parent/f"selection-{i}.json")
        if receipt != committed["receipt"] or digest(canonical(committed["record"])) != receipt["record_sha256"]:
            raise Conflict("The sweep selection receipt failed verification")
    trials = [checked_read(p) for p in sorted(path.parent.glob("trial-*.json"))]
    if digest(canonical(trials)) != report["trial_receipts_sha256"]:
        raise Conflict("The published trial receipts have changed")
    wire = canonical(report)+b"\n"
    if digest(wire) != state["report_sha256"]:
        raise Conflict("The published sweep report checksum differs from its receipt")
    return wire


def chart(client, home, folder, trial_id):
    from backtest_store import publish, reopen
    from backtest_sweep import edited, trace_digest
    from spec import decode

    report = decode(report_bytes(folder))
    plan = report["plan"]
    row = next((r for r in report["trials"] if r["trial_id"] == trial_id),None)
    if row is None or row["state"] != "completed":
        raise Conflict("Select a completed trial present in the published sweep")
    receipt = {"sweep_id":folder.name,"trial_id":trial_id,"plan_id":plan["plan_id"],
               "evidence_sha256":row["evidence_sha256"]}
    key = digest(canonical(["graph-sweep-chart-v1",receipt]))[:32]
    guard = folder/"chart-writer"
    guard.mkdir(exist_ok=True)
    with writer(guard):
        if (home/("b-"+key)).is_dir():
            saved = reopen(home,key)
            if saved.get("sweep_trial") != receipt or trace_digest(saved) != row["evidence_sha256"]:
                raise Conflict("The saved chart no longer matches the original execution evidence")
        else:
            request = report["frozen_request"]
            if prepare(client,request) != plan:
                raise Conflict("Graph, tape or engine changed. A new chart cannot reproduce this frozen trial.")
            catalog = report.get("proposals", plan["proposals"])
            proposal = next((p for p in catalog if p["proposal_id"] == row["proposal_id"]), None)
            if proposal is None:
                raise Conflict("The selected trial is missing its recorded configuration.")
            graph, settings = edited(request["graph"],plan["settings"],proposal["parameters"])
            if "dataset_id" in graph:
                from backtest_workspace import run_backtest
            else:
                from backtest_spot import run_backtest
            result = run_backtest(client,graph,{**settings,"start":row["start"],"end":row["end"]})
            pins = plan["pins"]
            if (result["dataset_revision"] != pins["dataset_revision"] or result["graph_hash"] != proposal["graph_hash"]
                    or result["engine_sha256"] != pins["replay_sha256"] or trace_digest(result) != row["evidence_sha256"]
                    or result.get("native_ledger_sha256") != row.get("native_ledger_sha256")):
                raise Conflict("Replay does not match the recorded trial. No chart was published.")
            result["sweep_trial"] = receipt
            publish(home,graph,result,key=key)
    return {"id":key,"ui_url":client.url+"/#backtest/"+key,**receipt}


def handle(action, home, research, args, request, emit):
    from intraday_replay import APIError, Client
    try:
        if action == "sweep-chart":
            port, key, trial = args
            if not re.fullmatch(r"[a-f0-9]{32}",key) or not re.fullmatch(r"[a-f0-9]{64}",trial):
                raise ValueError("Invalid sweep or trial ID")
            folder = home/"sweeps"/key
            if not folder.is_dir():
                emit({"bridge_error":"Unknown sweep","status":404})
                return
            try:
                result = chart(Client("http://127.0.0.1:"+str(int(port))),home,folder,trial)
            except (ValueError, KeyError, OSError) as exc:
                raise Conflict(str(exc)) from exc
            emit(result)
            return
        if action in ("sweep-retry","sweep-report","sweep-cancel","sweep-audit"):
            key = args[-1]
            if not re.fullmatch(r"[a-f0-9]{32}", key):
                raise ValueError("Invalid sweep ID")
            folder = home/"sweeps"/key
            if not folder.is_dir():
                emit({"bridge_error":"Unknown sweep","status":404})
                return
            if action == "sweep-audit":
                state = state_of(folder)
                attempts = []
                for i in range(1,state["attempt"]+1):
                    attempt_dir = folder/f"attempt-{i}"
                    end = attempt_dir/"end.json"
                    if end.exists():
                        summary = checked_read(end)
                    elif i == state["attempt"]:
                        summary = state
                    else:
                        raise Conflict("Missing outcome for a prior sweep attempt")
                    receipts = [] if summary["state"] == "running" else [
                        checked_read(p) for p in sorted(attempt_dir.glob("trial-*.json"))]
                    attempts.append({"attempt":i,"state":summary["state"],"started_at":summary["started_at"],
                                     "finished_at":summary.get("finished_at"),"error":summary.get("error"),"trials":receipts})
                emit({"id":key,"plan_id":state["plan_id"],"attempts":attempts})
                return
            if action == "sweep-report":
                try:
                    wire = report_bytes(folder)
                except (ValueError, KeyError, OSError) as exc:
                    raise Conflict(str(exc)) from exc
                sys.stdout.buffer.write(wire)
                sys.stdout.buffer.flush()
                return
            if action == "sweep-cancel":
                state = state_of(folder)
                if state["state"] == "running":
                    checked_write(folder / f"attempt-{state['attempt']}" / "cancel.json",
                                  {"requested_at":time.time()})
                    state["cancel_requested"] = True
                emit(state)
                return
            request = checked_read(folder/"request.json")
        client = Client("http://127.0.0.1:" + str(int(args[0])))
        plan = prepare(client, request)
        if action == "sweep-plan":
            emit(plan)
        elif action in ("sweep-launch","sweep-retry"):
            launch(client,home,research,request,plan,emit,retry=action=="sweep-retry")
        else:
            raise ValueError("Unknown sweep operation")
    except (Conflict, Busy, APIError) as exc:
        emit({"bridge_error":str(exc), "status":429 if isinstance(exc,Busy) else
              exc.status if isinstance(exc,APIError) else 409})
