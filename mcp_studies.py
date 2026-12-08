"""MCP tools for the local Blackglass research HTTP API."""

import json
from pathlib import Path
import re

from quant import APIError


ROOT = "/api/research"
JOB_ID = {"type": "string", "pattern": "^[0-9a-f]{32}$"}
DIGEST = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
PAGE_SIZE = 8
PAGE_MAX = 25
SCHEMAS = json.loads((Path(__file__).with_name("web") / "openapi.json").read_bytes())["components"]["schemas"]
EVIDENCE_QUERY = SCHEMAS["ResearchDecisionQuery"]["properties"]
PREDICTIVE = (
    "n",
    "direction_accuracy",
    "balanced_accuracy",
    "ema_balanced_accuracy",
    "mae",
    "rmse",
    "oos_r2_vs_train_mean",
)
ECONOMIC = (
    "net_pnl",
    "initial_equity",
    "final_equity",
    "fees",
    "funding",
    "slippage",
    "max_drawdown",
    "turnover_usdt",
    "fill_count",
    "trade_count",
    "rejection_count",
    "liquidation_count",
    "exchange_sequence_unverified_count",
)
SIDE = ("net_pnl", "fees", "funding", "exposure_bars", "entries", "exits")
ROW = (
    "trial_id",
    "state",
    "proposal_id",
    "proposal_index",
    "dates",
    "target",
    "horizon_bars",
    "fold_id",
    "fit_id",
    "n_train",
    "training_ids_sha256",
    "replay_id",
    "ledger_sha256",
)


def tools():
    config = SCHEMAS["ResearchConfig"]
    workers = {**config["properties"]["workers"], "default": 3}

    def tool(name, desc, props, required, read_only):
        return {
            "name": name,
            "description": desc,
            "annotations": {"readOnlyHint": read_only, "openWorldHint": False},
            "inputSchema": {
                "type": "object",
                "properties": props,
                "required": required,
                "additionalProperties": False,
            },
        }

    return [
        tool(
            "study_catalog",
            "Read the built-in and locally registered BTC perpetual presets, pinned source and target settings, "
            "published development folds, limits and a ready-to-validate two-target example.",
            {},
            [],
            True,
        ),
        tool(
            "study_validate",
            "Check a catalog configuration against the pinned research inputs. Inspect trial "
            "counts and duplicate proposals before launching.",
            {"config": config},
            ["config"],
            True,
        ),
        tool(
            "study_launch",
            "Launch a frozen walk-forward study. Give each intended run a unique request_key. "
            "If the reply is lost, resend the same config and key to recover its job_id and link. "
            "A new key or an unkeyed launch creates a separate job.",
            {"config": config, "request_key": SCHEMAS["ResearchRequestKey"]},
            ["config"],
            False,
        ),
        tool(
            "study_status",
            "Read a job's state, counts, attempt and published result commitment.",
            {"job_id": JOB_ID},
            ["job_id"],
            True,
        ),
        tool(
            "study_results",
            "Read a verified page from a stopped job in original proposal/fold order. "
            "Carry results_sha256 into expected_results_sha256 on subsequent pages. Includes predictive "
            "scores, separate long/short economics and links for deeper inspection.",
            {
                "job_id": JOB_ID,
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": PAGE_MAX,
                    "default": PAGE_SIZE,
                },
                "expected_results_sha256": DIGEST,
            },
            ["job_id"],
            True,
        ),
        tool(
            "study_decision_evidence",
            "Compare two targets at matching hourly evaluation decisions in a completed study. "
            "Start with just the study reference for its unique forward_log / lowpass_change pair. "
            "On an ambiguous grid use study_results to select two compatible IDs. Counts cover "
            "observed outcome classes, prediction signs and signed recommendations. Open a case's "
            "ui_url to inspect both forecasts at that UTC hour. Keep the same query and pin "
            "results_sha256 when using page.next_offset. Reads saved evidence.",
            {
                "study": {"type": "string", "description": "Completed job ID or its study-level Experiments URL on this server."},
                **EVIDENCE_QUERY,
            },
            ["study"],
            True,
        ),
        tool(
            "study_cancel",
            "Request cooperative cancellation. Active batches may finish. Poll study_status "
            "for the stopped state.",
            {"job_id": JOB_ID},
            ["job_id"],
            False,
        ),
        tool(
            "study_resume",
            "Start another attempt of the same frozen job, verifying and reusing its "
            "checkpoints. The default worker count is 3.",
            {"job_id": JOB_ID, "workers": workers},
            ["job_id"],
            False,
        ),
    ]


def _pick(data, names):
    return {key: data[key] for key in names if key in data}


def _hex(value, size, field):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{%d}" % size, value):
        raise ValueError(
            f"{field} must contain exactly {size} lowercase hexadecimal characters"
        )
    return value


def _conflict(code, message, **context):
    return APIError(409, {"code": code, "error": message, **context})


def _job_response(client, data, expected=None):
    job = _hex(data.get("job_id"), 32, "job_id")
    if expected is not None and job != expected:
        raise _conflict(
            "study_identity_mismatch", "The response belongs to a different job."
        )
    return {
        **{k: v for k, v in data.items() if k != "metrics"},
        "ui_url": f"{client.url}/#experiments/{job}",
    }


def _catalog(client):
    catalog = client.call(ROOT + "/catalog")
    defaults = catalog["defaults"]
    grid = defaults["grid"]
    first = catalog["folds"][0]
    example = {
        "name": "Forward and smoothed BTC returns",
        "fold_start": first["start"],
        "fold_end": first["end"],
        "workers": 1,
        "grid": {
            "targets": ["forward_log", "lowpass_change"],
            **{
                k: [grid[k][0]] for k in ("horizons", "leverage", "costs", "latency_ms")
            },
        },
    }
    return {
        **catalog,
        "example": example,
        "ui_url": f"{client.url}/#experiments/new",
        "target_definitions": {
            "forward_log": "Log change from the current mark close to the horizon mark close.",
            "first_hit": "First upper or lower volatility-scaled mark barrier reached before the horizon. "
            "Timeout is flat and unresolved dual touches are censored.",
            "lowpass_change": "Log of the ratio of two Gaussian-weighted arithmetic mean mark closes. "
            "Both kernels are centered. This training outcome matures after the horizon plus the kernel radius.",
        },
    }


def _validation(client, config):
    check = client.call(ROOT + "/validate", config)
    catalog = client.call(ROOT + "/catalog")
    selected = catalog
    if "preset_id" in config:
        selected = next((p for p in catalog["presets"]
                         if p["preset_id"] == config["preset_id"] and
                         p["preset_revision"] == config["preset_revision"]), None)
        if selected is None:
            raise _conflict("study_preset_changed", "The validated preset revision is no longer available.",
                            recovery="Refresh study_catalog, select an available preset and validate its config.")
    info = selected["provenance"]
    # Subset studies get their own pinned study document at launch. These hashes
    # describe the published input catalog used to construct the validation.
    result = _pick(
        check,
        ("schema_version", "name", "state", "spec_id", "counts", "folds", "error"),
    )
    result.update(_pick(selected, ("preset_id", "preset_revision")))
    proposals = check.get("proposals", [])
    result.update(
        fold_count=len(check.get("folds", [])),
        proposal_count=len(proposals),
        proposals=proposals[:PAGE_SIZE],
        proposals_truncated=len(proposals) > PAGE_SIZE,
        period_role=info["period_role"],
        source_role=info["source_role"],
        instrument=info["instrument"],
        catalog_input_revisions=info["inputs"],
    )
    return result


def _trial(row, proposals, ui_url):
    idx = row["proposal_index"]
    if (
        type(idx) is not int
        or not 0 <= idx < len(proposals)
        or proposals[idx]["proposal_id"] != row["proposal_id"]
    ):
        raise _conflict(
            "study_identity_mismatch", "The trial refers to an inconsistent proposal."
        )
    item = _pick(row, ROW)
    item["ui_url"] = ui_url + "/" + _hex(row["trial_id"], 64, "trial_id")
    if "options" in proposals[idx]:
        item["options"] = proposals[idx]["options"]
    if "reason" in row:
        item["reason"] = row["reason"][:512]
    if "summary" in row:
        summary = row["summary"]
        item["summary"] = {
            **_pick(summary, ECONOMIC),
            "by_side": {
                k: _pick(summary["by_side"][k], SIDE) for k in ("long", "short", "flat")
            },
        }
    if "predictive" in row:
        item["predictive"] = {
            k: _pick(row["predictive"][k], PREDICTIVE) for k in ("own", "matched")
        }
    return item


def _results(client, key, args):
    offset, limit = args.get("offset", 0), args.get("limit", PAGE_SIZE)
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a nonnegative integer")
    if type(limit) is not int or not 1 <= limit <= PAGE_MAX:
        raise ValueError(f"limit must be an integer from 1 to {PAGE_MAX}")
    expected = args.get("expected_results_sha256")
    if "expected_results_sha256" in args:
        _hex(expected, 64, "expected_results_sha256")
    path = ROOT + "/jobs/" + key
    status = _job_response(client, client.call(path), key)
    if status["state"] in ("queued", "running"):
        raise _conflict(
            "study_results_pending",
            "Poll study_status until this attempt stops.",
            job_id=key,
            state=status["state"],
            ui_url=status["ui_url"],
        )
    index, digest = client.verified(path + "/results")
    if expected is not None and expected != digest:
        raise _conflict(
            "study_result_changed",
            "Restart at offset 0 to inspect the new result index.",
            job_id=key,
            expected_results_sha256=expected,
            actual_results_sha256=digest,
        )
    published = status.get("results_sha256")
    if status["state"] in ("completed", "completed_with_errors"):
        if digest != published:
            raise _conflict(
                "study_result_changed",
                "The verified result differs from the published job commitment.",
                job_id=key,
                published_results_sha256=published,
                actual_results_sha256=digest,
            )
        kind = "published"
    else:
        # A resume can start between status and index retrieval. A checkpoint
        # lacks the terminal file commitment; confirm the same stopped attempt.
        current = client.call(path)
        if any(
            current.get(k) != status.get(k)
            for k in ("job_id", "state", "attempt", "spec_id")
        ):
            raise _conflict(
                "study_result_changed",
                "The attempt changed. Poll its current status and retry.",
                job_id=key,
            )
        kind = "invalid_request" if index["spec_id"] is None else "checkpoint"
    if status["spec_id"] != index["spec_id"]:
        raise _conflict(
            "study_identity_mismatch",
            "The result index has a different frozen spec ID.",
        )
    manifest = {}
    if index["spec_id"] is not None:
        manifest = client.call(path + "/manifest")
        if (
            manifest["spec_id"] != index["spec_id"]
            or manifest["pins"] != index["input_revisions"]
            or manifest["period_role"] != index["period_role"]
            or manifest["instrument"] != index["instrument"]
            or manifest["base_profile"] != index["base_profile"]
        ):
            raise _conflict(
                "study_identity_mismatch",
                "The result index differs from its frozen manifest.",
            )
    rows = index["runs"]
    if offset > len(rows):
        raise ValueError(f"offset must be at most {len(rows)} for this result index")
    end = min(offset + limit, len(rows))
    return {
        "schema_version": index["schema_version"],
        "job_id": key,
        "name": status["name"],
        "attempt": status["attempt"],
        "state": status["state"],
        "spec_id": index["spec_id"],
        "index_kind": kind,
        "results_sha256": digest,
        "published_results_sha256": published,
        "instrument": index.get("instrument"),
        "period_role": index.get("period_role"),
        "source_role": manifest.get("source_role"),
        "input_revisions": manifest.get("pins", {}),
        "base_profile": manifest.get("base_profile"),
        "sources": manifest.get("sources", {}),
        "runtime": manifest.get("runtime"),
        "ui_url": status["ui_url"],
        "counts": status["counts"],
        **_pick(index, ("error",)),
        "total": len(rows),
        "offset": offset,
        "limit": limit,
        "next_offset": end if end < len(rows) else None,
        "runs": [
            _trial(r, index["proposals"], status["ui_url"]) for r in rows[offset:end]
        ],
    }


def _decision_evidence(client, args):
    # Extract the ID only. Build every HTTP route and browser link from the configured origin.
    ref = args["study"]
    prefix = client.url + "/#experiments/"
    key = _hex(ref.removeprefix(prefix), 32, "study (job ID or study-level URL on this server)")
    query = {k: v for k, v in args.items() if k != "study"}
    if "proposal_ids" in query and "trial_ids" in query:
        raise ValueError("Choose proposal_ids or trial_ids, or omit both to compare the unique target pair")
    for field in ("proposal_ids", "trial_ids"):
        if field in query:
            ids = query[field]
            if not isinstance(ids, list) or len(ids) != 2 or ids[0] == ids[1]:
                raise ValueError(f"{field} requires two distinct IDs in left, right order")
            for value in ids:
                _hex(value, 64, field)
    filters = EVIDENCE_QUERY["match"]
    if query.get("match", filters["default"]) not in filters["enum"]:
        raise ValueError("match must be one of " + ", ".join(filters["enum"]))
    for field in ("offset", "start_ms", "end_ms"):
        if field in query and not 0 <= query[field] <= 9007199254740991:
            raise ValueError(f"{field} must be a nonnegative safe integer")
    if "start_ms" in query and "end_ms" in query and query["start_ms"] >= query["end_ms"]:
        raise ValueError("end_ms must be later than start_ms")
    if not 1 <= query.get("limit", EVIDENCE_QUERY["limit"]["default"]) <= PAGE_MAX:
        raise ValueError(f"limit must be an integer from 1 to {PAGE_MAX}")
    if "expected_results_sha256" in query:
        _hex(query["expected_results_sha256"], 64, "expected_results_sha256")
    result = client.call(ROOT + "/jobs/" + key + "/decision-evidence", query)
    digest = _hex(result["results_sha256"], 64, "results_sha256")
    if result["job_id"] != key or query.get("expected_results_sha256", digest) != digest:
        raise _conflict("study_identity_mismatch", "The decision evidence differs from the requested study or index.")
    base = prefix + key
    result["ui_url"] = base
    pairs = {}
    shown = {case["fold_id"] for case in result["cases"]}
    for fold in result["folds"]:
        left, right = (_hex(fold[side + "_trial_id"], 64, side + "_trial_id") for side in ("left", "right"))
        if fold["fold_id"] in shown or "trial_ids" in query:
            fold["left_trial_url"] = base + "/" + left
            fold["right_trial_url"] = base + "/" + right
        pairs[fold["fold_id"]] = (left, right)
    for case in result["cases"]:
        left, right = pairs[case["fold_id"]]
        ms = case["decision_ms"]
        if type(ms) is not int or ms < 0:
            raise _conflict("study_identity_mismatch", "Invalid decision timestamp in the saved comparison.")
        case["ui_url"] = f"{base}/decision/{left}/{right}/{ms}/{digest}"
    return result


def execute(client, name, args):
    if name == "study_catalog":
        return _catalog(client)
    if name == "study_validate":
        return _validation(client, args["config"])
    if name == "study_launch":
        config = args["config"]
        if "request_key" in config:
            raise ValueError("Supply request_key beside config in study_launch.")
        if "request_key" in args:
            request_key = args["request_key"]
            if not re.fullmatch(SCHEMAS["ResearchRequestKey"]["pattern"], request_key, re.ASCII):
                raise ValueError("request_key must start with an ASCII letter or digit and use 1–64 letters, digits, dots, underscores or hyphens.")
            config = {**config, "request_key": request_key}
        job = _job_response(client, client.call(ROOT + "/jobs", config))
        if "request_key" in args:
            receipt = job.get("admission") or {}
            if (receipt.get("request_key") != args["request_key"] or
                    receipt.get("disposition") not in ("created", "reused", "recovered") or
                    not re.fullmatch(r"[a-f0-9]{64}", str(receipt.get("request_sha256", "")))):
                raise _conflict("study_admission_unverified",
                                "The service returned a job without a matching keyed launch receipt.",
                                job_id=job["job_id"], ui_url=job["ui_url"],
                                recovery="Inspect this job in Experiments and verify the serving release before retrying.")
        return job
    if name == "study_decision_evidence":
        return _decision_evidence(client, args)
    key = _hex(args.get("job_id"), 32, "job_id")
    path = ROOT + "/jobs/" + key
    if name == "study_status":
        return _job_response(client, client.call(path), key)
    if name == "study_cancel":
        return _job_response(client, client.call(path + "/cancel", {}), key)
    if name == "study_resume":
        workers = args.get("workers", 3)
        if type(workers) is not int or not 1 <= workers <= 8:
            raise ValueError("workers must be an integer from 1 to 8")
        return _job_response(
            client, client.call(path + "/resume", {"workers": workers}), key
        )
    if name == "study_results":
        return _results(client, key, args)
    raise ValueError("Unknown study tool")
