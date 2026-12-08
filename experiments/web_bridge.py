"""Private process interface for the loopback server. Only pinned local research inputs are exposed."""

import json
from pathlib import Path
import sys
import tempfile

from jobs import Busy, get_job, status, write, writer
from perp_files import market_hash
from spec import ROOT, decode, file_hash, read, require, validate, validate_axis


def emit(obj):
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=False, allow_nan=False,
                                      separators=(",", ":")).encode() + b"\n")
    sys.stdout.buffer.flush()


def preset(config):
    if "preset_id" not in config and "preset_revision" not in config:
        return read(ROOT / "experiments/example.json"), None
    from register_preset import SLUG, revision_of

    slug = config.get("preset_id", "")
    require(isinstance(slug, str) and SLUG.fullmatch(slug) and slug != "default",
            "Invalid registered preset ID")
    folder = ROOT.resolve() / "experiments/presets" / slug
    require(folder.is_dir() and folder.resolve() == folder,
            "Preset is not registered as a local folder. Refresh the study catalog.")
    require(all(p.resolve().parent == folder for p in (folder / "preset.json", folder / "experiment.json")),
            "Registered preset metadata must stay inside its folder")
    receipt = read(folder / "preset.json")
    require(receipt["id"] == slug and config.get("preset_revision") == receipt["revision"],
            "Preset revision changed. Refresh the study catalog and validate again.")
    template = read(folder / "experiment.json")
    from spec import INPUTS
    inputs = {k: folder / f"{k}.json" for k in INPUTS}
    if (folder / "market.parquet").is_file():
        inputs["market"] = folder / "market.parquet"
        require((folder / "market.source.json").resolve().parent == folder, "Registered source escaped its folder")
    require(set(receipt["pins"]) == set(inputs) and
            revision_of(slug, template, receipt["pins"]) == receipt["revision"] and
            all(p.resolve().parent == folder and (market_hash(p) if k == "market" else file_hash(p)) == receipt["pins"][k]
                for k, p in inputs.items()),
            "Registered preset input checksum mismatch")
    return {**template, "inputs": {k: p.relative_to(ROOT.resolve()).as_posix() for k, p in inputs.items()}}, receipt


def new_web_job(home, config):
    from runner import new_job

    template, registration = preset(config)
    spec = {**template, "name": config["name"], "grid": config["grid"]}
    list(validate(spec))
    with tempfile.TemporaryDirectory() as work:
        work = Path(work)
        study = read(ROOT / template["inputs"]["study"])
        folds = study["folds"]
        first = next((i for i, f in enumerate(folds) if f["start"] == config["fold_start"]), -1)
        last = next((i for i, f in enumerate(folds) if f["end"] == config["fold_end"]), -1)
        require(0 <= first <= last, "Choose an ordered range of published fold boundaries")
        if first != 0 or last != len(folds) - 1:
            write(work / "subset.json", {**study, "folds": folds[first:last + 1]})
            spec["inputs"] = {**spec["inputs"], "study": str(work / "subset.json")}
        path = work / "experiment.json"
        write(path, spec)
        job = new_job(home, path)
    selection = ({"preset_id": registration["id"], "preset_revision": registration["revision"]}
                 if registration else {})
    if registration and status(job)["state"] != "invalid":
        from runner import job_plan

        plan = job_plan(job)
        require(all(plan["pins"][k] == v for k, v in registration["pins"].items() if k != "study"),
                "Registered input changed during job freezing")
        frozen_study = read(job / "inputs/study.json")
        require(read(ROOT / template["inputs"]["study"]) == {**frozen_study, "folds": folds},
                "Registered study changed during job freezing")
    write(job / "web-settings.json", {"workers": config["workers"], **selection})
    return job


def editable_config(job):
    from runner import job_plan

    plan = job_plan(job)
    settings = job / "web-settings.json"
    frozen_settings = read(settings) if settings.is_file() else {"workers": 3}
    selection = {k: v for k, v in frozen_settings.items() if k in ("preset_id", "preset_revision")}
    template, _ = preset(selection)
    study = read(ROOT / template["inputs"]["study"])
    frozen = job / "inputs/study.json"
    require(plan["pins"]["study"] == file_hash(frozen), "Frozen study checksum mismatch")
    require(read(frozen) == {**study, "folds": plan["folds"]}, "This study has settings outside the web catalog")
    first = study["folds"].index(plan["folds"][0])
    require(study["folds"][first:first + len(plan["folds"])] == plan["folds"],
            "The original study did not use a contiguous published fold range")
    for key, path in template["inputs"].items():
        if key != "study":
            digest = market_hash(ROOT / path) if key == "market" else file_hash(ROOT / path)
            require(plan["pins"][key] == digest, "This job uses different fixed research inputs")
    request = read(job / "request.json")
    raw = list(validate(request))
    proposals = plan["proposals"]
    require(len(raw) == len(proposals), "Request grid differs from the frozen plan")
    for axis, proposal in zip(raw, proposals):
        if "options" in proposal:
            require(validate_axis(axis) == proposal["options"], "Request options differ from the frozen plan")
        else:
            require(list(axis) == proposal["values"], "Invalid proposal differs from the frozen plan")
    return {"name": plan["name"], "fold_start": plan["folds"][0]["start"],
            "fold_end": plan["folds"][-1]["end"], "grid": request["grid"],
            "workers": frozen_settings["workers"], **selection}


def main():
    action, home, *ids = sys.argv[1:]
    home = Path(home)
    config = decode(sys.stdin.buffer.read(262145))
    if action.startswith("sweep-"):
        from backtest_sweep_jobs import handle
        handle(action, Path(ids[0]), home, ids[1:], config, emit)
        return
    if action in ("graph-backtest", "read-backtest"):
        from backtest_store import dispatch

        emit(dispatch(action, Path(ids[0]), ids[1], config))
        return
    if action == "fill-comparison":
        from fill_comparison import compare_fills
        try:
            emit(compare_fills(home, get_job(home, ids[0]), ids[1], config["expected_results_sha256"]))
        except (ValueError, KeyError, OSError) as exc:
            emit({"bridge_error": str(exc), "status": 409})
            sys.exit(1)
        return
    if action == "decision-evidence":
        from decision_evidence import compare, EvidenceError

        try:
            emit(compare(home, get_job(home, ids[0]), config))
        except EvidenceError as exc:
            error = {"bridge_error": str(exc), "status": exc.status}
            if exc.selection:
                error["selection"] = exc.selection
            emit(error)
            sys.exit(1)
        return

    from runner import cancel, execute, job_plan, ledger
    if action == "validate":
        with tempfile.TemporaryDirectory() as tmp:
            job = new_web_job(Path(tmp), config)
            state = status(job)
            if state["state"] == "invalid":
                emit(state)
            else:
                plan = job_plan(job)
                emit({**{k: state[k] for k in ("name", "schema_version", "spec_id", "counts")},
                      "state": "invalid" if state["counts"]["invalid"] else "valid",
                      "proposals": plan["proposals"], "folds": plan["folds"]})
        return
    if action in ("launch", "launch-keyed", "resume"):
        acknowledged = False

        def acknowledge(state):
            nonlocal acknowledged
            if not acknowledged:
                acknowledged = True
                try:
                    emit(state)
                except BrokenPipeError:
                    if action != "launch-keyed":
                        raise
                    # The accepted job owns its writer independently of the connection.

        home.mkdir(parents=True, exist_ok=True)
        if action == "launch-keyed":
            from admission import AdmissionError, launch

            try:
                key = config.pop("request_key")
                result = launch(home, key, config, new_web_job, execute, acknowledge)
            except AdmissionError as exc:
                emit({"bridge_error": str(exc), "status": exc.status_code,
                      "code": exc.code, "job_id": exc.job_id})
                sys.exit(1)
            acknowledge(result)
            return
        # A running child can outlive the HTTP server. This lock survives a server
        # restart and bounds web-launched work across servers using this job home.
        with writer(home):
            job = new_web_job(home, config) if action == "launch" else get_job(home, ids[0])
            result = execute(home, job, workers=config["workers"], notify=acknowledge)
            acknowledge(result)
        return
    job = get_job(home, ids[0])
    if action == "cancel":
        emit(cancel(job))
    elif action == "config":
        emit(editable_config(job))
    elif action == "ledger":
        emit(ledger(home, job, ids[1]))
    else:
        raise ValueError("Unknown web bridge action")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        code = (429 if sys.argv[1] == "launch" else 409) if isinstance(exc, Busy) else 400
        emit({"bridge_error": str(exc), "status": code})
        sys.exit(1)
