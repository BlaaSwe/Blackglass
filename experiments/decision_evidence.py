"""Read-only comparison of evaluation decisions from an immutable experiment publication."""

import hashlib
import re
from pathlib import Path

from runner import job_plan, policy, replay_key, result_index
from spec import FILES, ROOT, TARGETS, canonical, decode, file_hash, read
from stage_codec import StageAccessError
from stages import StageStore, ident, wf


LAYERS = {"label": "label_class", "prediction": "prediction_sign", "action": "action"}
MATCHES = {"all", *(f"{layer}_{relation}" for layer in LAYERS for relation in ("agrees", "disagrees"))}
UNITS = {"forward_log": "log mark return", "lowpass_change": "log smoothed mark change",
         "first_hit": "signed barrier outcome"}
MAX_OBJECT_BYTES = 32 * 1024 * 1024


class EvidenceError(ValueError):
    def __init__(self, status, message, selection=None):
        super().__init__(message)
        self.status = status
        self.selection = selection


def check(condition, message, status=409):
    if not condition:
        raise EvidenceError(status, message)


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)


def query(config):
    optional = {"proposal_ids", "trial_ids", "start_ms", "end_ms", "match", "offset", "limit",
                "expected_results_sha256"}
    check(isinstance(config, dict) and config.keys() <= optional, "Unknown decision evidence field.", 400)
    check(not ("trial_ids" in config and "proposal_ids" in config), "Choose proposals or trials.", 400)
    for key in ("proposal_ids", "trial_ids"):
        if key in config:
            ids = config[key]
            check(isinstance(ids, list) and len(ids) == 2 and all(map(valid_id, ids)) and ids[0] != ids[1],
                  f"{key} needs two distinct full lowercase SHA-256 IDs from this study.", 400)
    if "expected_results_sha256" in config:
        check(valid_id(config["expected_results_sha256"]), "Supply the published results SHA-256.", 400)
    options = {"match": "action_disagrees", "limit": 2, "offset": 0, **config}
    check(isinstance(options["match"], str) and options["match"] in MATCHES, "Unknown match filter.", 400)
    for key in ("start_ms", "end_ms", "offset", "limit"):
        if key in options:
            check(type(options[key]) is int and 0 <= options[key] <= 9007199254740991,
                  f"{key} must be a nonnegative safe integer.", 400)
    check(1 <= options["limit"] <= 25, "Choose a page limit from 1 to 25.", 400)
    if "start_ms" in options and "end_ms" in options:
        check(options["start_ms"] < options["end_ms"], "end_ms must be later than start_ms.", 400)
    return options


def compatible(left, right):
    return left["target"] != right["target"] and {k: v for k, v in left.items() if k != "target"} == {
        k: v for k, v in right.items() if k != "target"}


def selections(index, plan, options):
    completed = [r for r in index["runs"] if r["state"] == "completed"]
    proposals = {p["proposal_id"]: p["options"] for p in index["proposals"] if "options" in p}
    tids = options.get("trial_ids")
    pids = options.get("proposal_ids")
    if tids:
        lookup = {r["trial_id"]: r for r in completed}
        check(all(t in lookup for t in tids), "Choose two completed trial IDs from this study.", 404)
        pair = tuple(lookup[t] for t in tids)
        check(pair[0]["dates"] == pair[1]["dates"], "Select trials from the same evaluation fold.", 400)
        pairs = [pair]
        pids = [r["proposal_id"] for r in pair]
    else:
        if not pids:
            candidates = [(a, b) for a, l in proposals.items() if l["target"] == "forward_log"
                          for b, r in proposals.items() if r["target"] == "lowpass_change" and compatible(l, r)]
            if len(candidates) != 1:
                message = (f"Found {len(candidates)} compatible forward_log / lowpass_change pairs. "
                           "Choose two proposal_ids with matching settings from study_results.")
                if candidates:
                    a, b = candidates[0]
                    selection = {"compatible_pairs": len(candidates),
                                 "example_policy": {k: v for k, v in proposals[a].items() if k != "target"},
                                 "example_arguments": {"proposal_ids": [a, b]}}
                    raise EvidenceError(400, message + " See selection for the first compatible pair and its settings.",
                                        selection=selection)
                raise EvidenceError(400, message)
            pids = candidates[0]
        check(all(p in proposals for p in pids), "Choose two proposal IDs from this study.", 404)
        by_fold = {(r["proposal_id"], r["dates"]["start"]): r for r in completed}
        pairs = []
        for dates in plan["folds"]:
            pair = tuple(by_fold.get((p, dates["start"])) for p in pids)
            check(all(pair), "A proposal lacks a completed trial in a scheduled fold. Select two completed "
                  "trial_ids for one fold.")
            pairs.append(pair)
    left, right = (proposals[p] for p in pids)
    check(compatible(left, right), "Choose different targets with identical horizon, latency, costs and leverage.", 400)
    for a, b in pairs:
        check(a["fold_id"] == b["fold_id"] and a["dates"] == b["dates"] and a["dates"] in plan["folds"],
              "Selected decisions have incompatible fold identities or boundaries.")
        for row, pid in zip((a, b), pids):
            proposal = plan["proposals"][row["proposal_index"]]
            check(pid == row["proposal_id"] == proposal["proposal_id"] and
                  pid == ident("proposal-v1", {"context": plan["context"], "options": proposal["options"]})
                  and row["target"] == proposal["options"]["target"]
                  and row["horizon_bars"] == proposal["options"]["horizon_bars"]
                  and row["trial_id"] == ident("trial-v1", {"proposal_id": pid, "dates": row["dates"]}),
                  "Published trial and proposal identities differ.")
    return pairs, [(p, proposals[p]) for p in pids]


def read_stage(store, kind, key):
    # Publishers atomically replace stage files. Verify the bytes behind one read-only handle;
    # StageStore.get takes a reader lock which can create a persistent lock file.
    path = store.path(kind, key)
    if path.is_file():
        check(path.stat().st_size <= MAX_OBJECT_BYTES, f"The {kind} object exceeds the 32 MiB evidence limit.")
    try:
        verified = store._read(path, kind, key, byte_limit=MAX_OBJECT_BYTES)
    except StageAccessError as error:
        raise EvidenceError(409, str(error)) from error
    check(verified is not None, f"The saved {kind} object is missing or damaged. Restore the verified "
          "stage cache for this study. Cold CLI --serial runs may lack cached native features.")
    return verified


def bounded_bytes(path):
    with path.open("rb") as stream:
        data = stream.read(MAX_OBJECT_BYTES + 1)
    check(len(data) <= MAX_OBJECT_BYTES, f"{path.name} exceeds the 32 MiB evidence limit.")
    return data


def frozen(job, plan, kind):
    parquet = job / "inputs/market.parquet"
    if kind == "market" and (plan.get("market_parquet_sha256") or parquet.is_file()):
        from perp_files import read_tape
        physical = plan.get("market_parquet_sha256")
        check(not physical or file_hash(parquet) == physical, "Restore this study's pinned market Parquet.")
        raw, value = read_tape(parquet, limit=MAX_OBJECT_BYTES)
        check(hashlib.sha256(raw).hexdigest() == plan["pins"][kind], "Restore this study's pinned market file.")
        return value
    data = bounded_bytes(job / "inputs" / FILES[kind])
    check(hashlib.sha256(data).hexdigest() == plan["pins"][kind], f"Restore this study's pinned {kind} file.")
    return decode(data)


def validate_fit(plan, row, fit, feature_id, fit_ms):
    training = fit["training_decision_ids"]
    check(fit["target"] == row["target"] and fit["horizon"] == row["horizon_bars"]
          and fit["fold_id"] == row["fold_id"] and fit["feature_id"] == feature_id
          and fit["fit_id"] == row["fit_id"] == ident("fit", {"target": fit["target"],
              "derivation_id": fit["derivation_id"], "training_ids_sha256": row["training_ids_sha256"]})
          and fit["n_train"] == row["n_train"] == len(training) and bool(training)
          and training == sorted(set(training)) and training[-1] < fit_ms
          and fit["max_fit_label_available_ms"] <= fit_ms
          and fit["training_ids_sha256"] == row["training_ids_sha256"] == hashlib.sha256(canonical(training)).hexdigest()
          and fit["predictive"] == row["predictive"]
          and replay_key(plan, row, fit, policy(plan, row["proposal_index"])) == row["replay_id"],
          "Saved fit, training cutoff or issued-order commitment disagrees with the published trial.")


def dated_orders(orders, start, end):
    indexed = {}
    for row in orders:
        t = row["decision_ms"]
        check(type(t) is int and t % wf.HOUR == 0 and start <= t < end and t not in indexed
              and row["source_open_ms"] == t - wf.HOUR and type(row["feature_max_available_ms"]) is int
              and row["feature_max_available_ms"] <= t
              and type(row["side"]) is int and row["side"] in (-1, 0, 1),
              "Saved order has a duplicate, a late feature, an invalid side, or a decision outside evaluation.")
        indexed[t] = row
    return indexed


def evaluated_rows(fit, study, labels, features, start, end):
    name = fit["target"]
    model = fit["model"]
    issued = dated_orders(fit["orders"], start, end)
    table, scored, matched = {}, [], []
    for t in range(start, end, wf.HOUR):
        feature = features.get(t)
        order = issued.get(t)
        if feature is None:
            check(order is None, "A saved instruction is missing its feature timestamp.")
            continue
        available = feature["feature_max_available_ms"]
        x = [feature["values"][k] for k in study["features"]]
        ready = available is not None and available <= t and all(v is not None for v in x)
        if ready and order is None:
            # A missing issuance is distinct from an explicitly recommended flat side.
            continue
        prediction = wf.predict(model, x) if ready else None
        side = order["side"] if order is not None else None
        if order is not None:
            check(ready and order["feature_max_available_ms"] == available
                  and side == wf.order_rule(prediction, model),
                  "Saved side or issuance clock differs from its fitted forecast.")
        outcomes = labels.get(t, {})
        lab = outcomes.get(name)
        known = lab is not None and wf.known_label(lab, end)
        if lab is not None:
            check(lab["decision_ms"] == t and (lab["value"] is None or known)
                  and (not known or t <= lab["observation_end_ms"] <= lab["available_ms"] <= end),
                  "A label is dated outside its evaluation outcome lock.")
        value = lab["value"] if known else None
        row = {"asof_ms": available, "label": value,
               "label_class": wf.classify(value, model["target_class_band"]) if known else None,
               "label_available_ms": lab["available_ms"] if lab else None,
               "label_end_ms": lab["observation_end_ms"] if lab else None,
               "censor": (lab["censor"] if lab else "missing_bar"),
               "prediction": prediction, "prediction_sign": wf.classify(prediction, 0) if ready else None,
               "action": side}
        table[t] = row
        if known and ready:
            scored_row = {"name": name, "decision_ms": t, "raw": value, "prediction": prediction,
                          "baseline": model["intercept"], "true_class": row["label_class"], "side": side,
                          "ema": feature["values"][study["no_fit_node"]]}
            scored.append(scored_row)
            if all(wf.known_label(outcomes[n], end) for n in TARGETS):
                matched.append(scored_row)
    for cohort, observations in (("own", scored), ("matched", matched)):
        check(wf.predictive_scores(observations)[name]["own"] == fit["predictive"][cohort],
              f"Recreated {name} {cohort} scores differ from the committed fit. Restore its exact inputs and runtime.")
    return table


def empty_counts():
    return {"grid": 0, "outside_range": 0, "left_only": 0, "right_only": 0, "both_absent": 0,
            "aligned": 0, "asof_mismatch": 0, "asof_unavailable": 0, **{k: {"compared": 0, "agree": 0, "disagree": 0,
            "unavailable": 0} for k in LAYERS}}


def sum_counts(total, counts):
    for key in counts:
        if key in LAYERS:
            for name, value in counts[key].items():
                total[key][name] += value
        else:
            total[key] += counts[key]


def align(fold_id, left, right, start, end, options, closes, page, examples):
    counts = empty_counts()
    for t in range(start, end, wf.HOUR):
        if not options.get("start_ms", start) <= t < options.get("end_ms", end):
            counts["outside_range"] += 1
            continue
        counts["grid"] += 1
        a, b = left.get(t), right.get(t)
        filters = {"all"}
        if a is None:
            counts["both_absent" if b is None else "right_only"] += 1
        elif b is None:
            counts["left_only"] += 1
        elif any(r["asof_ms"] is None or r["asof_ms"] > t for r in (a, b)):
            counts["asof_unavailable"] += 1
        elif a["asof_ms"] != b["asof_ms"]:
            counts["asof_mismatch"] += 1
        else:
            counts["aligned"] += 1
            for layer, field in LAYERS.items():
                histogram = counts[layer]
                lv, rv = a[field], b[field]
                if lv is None or rv is None:
                    histogram["unavailable"] += 1
                else:
                    histogram["compared"] += 1
                    relation = "agree" if lv == rv else "disagree"
                    histogram[relation] += 1
                    filters.add(f"{layer}_{relation}s")
        if page["match"] in filters:
            if page["offset"] <= page["total"] < page["offset"] + page["limit"]:
                examples.append({"fold_id": fold_id, "decision_ms": t, "source_open_ms": t - wf.HOUR,
                                 "mark_close": closes.get(t), "left": a, "right": b})
            page["total"] += 1
    return counts


def compare(home, job, config):
    """Resolve only job-owned references. No fits, executions, locks or persistent writes."""
    options = query(config)
    try:
        return _compare(home, Path(job), options)
    except EvidenceError:
        raise
    except (OSError, ValueError, TypeError, IndexError, KeyError) as error:
        raise EvidenceError(409, "A required published input or saved stage failed verification. "
                            "Restore the study's original inputs and stage cache.") from error


def _compare(home, job, opts):
    state = read(job / "job.json")
    check(state["state"] in ("completed", "completed_with_errors"), "Wait for a published terminal study.")
    digest = state.get("results_sha256")
    check(valid_id(digest) and opts.get("expected_results_sha256", digest) == digest,
          "Published results checksum changed. Refresh study_status and restart the comparison from offset zero.")
    from record_tables import published_index
    try:
        index = published_index(job, state, MAX_OBJECT_BYTES)
    except ValueError as exc:
        raise EvidenceError(409, str(exc)) from exc
    check((job / "plan.json").stat().st_size <= MAX_OBJECT_BYTES, "The frozen plan exceeds the 32 MiB evidence limit.")
    plan = job_plan(job)
    check(index == result_index(plan, index["runs"]), "The result publication differs from its frozen plan.")
    pairs, selected = selections(index, plan, opts)
    for file in ("walkforward/targets.py", "walkforward/study.py"):
        check(file_hash(ROOT / file) == plan["sources"][file], "Restore the scientific source revision pinned by this study.")
    study = frozen(job, plan, "study")
    tape = frozen(job, plan, "market")
    pins = plan["pins"]
    check(tape["instrument"] == plan["instrument"] == study["instrument"] and tape["step_ms"] == wf.HOUR
          and study["tape_sha256"] == pins["market"] and plan["folds"] == study["folds"]
          and study["period_role"] == plan["period_role"], "Incompatible market revision, timeframe or evaluation periods.")
    feature_id = ident("features", {"schema": "native-hourly-v1", "binary": pins["engine"],
                                    "market": pins["market"], "graph": pins["graph"]})
    folder = Path(home) / "cache"
    check(folder.is_dir(), "Restore the verified stage cache for this study.")
    store = StageStore(folder)
    feature_sha, feature_obj = read_stage(store, "features", feature_id)
    features = {row["source_open_ms"] + wf.HOUR: row for row in feature_obj["rows"]}
    check(feature_obj["feature_id"] == feature_id and len(features) == len(feature_obj["rows"]),
          "Saved feature table has incompatible identity or duplicate timestamps.")
    horizon = selected[0][1]["horizon_bars"]
    target_config = {**study["targets"], "horizon_bars": horizon}
    warmup = max(target_config["vol_window"], target_config["gaussian_radius"]) * wf.HOUR
    examples, folds = [], []
    page = {"match": opts["match"], "offset": opts["offset"], "limit": opts["limit"], "total": 0}
    total = empty_counts()
    previous_end = None
    for first, second in pairs:
        dates = first["dates"]
        fit_ms, start, end = (wf.utc(dates[k]) for k in ("fit", "start", "end"))
        check(fit_ms < start < end and (previous_end is None or previous_end <= fit_ms)
              and start - fit_ms == study["gap_hours"] * wf.HOUR, "Overlapping or incompatible fold boundaries.")
        previous_end = end
        # Clip outcome tails at this fold's lock. The lookback contains all historical
        # observations used by the frozen label definitions. It is never a decision cohort.
        bars = [bar for bar in tape["bars"] if start - warmup - wf.HOUR <= bar["open_ms"] < end]
        labels = wf.target_rows({**tape, "end_ms": end, "bars": bars}, target_config)
        observed = {bar["open_ms"] + wf.HOUR: {n: labels[n][i] for n in TARGETS}
                    for i, bar in enumerate(bars)}
        closes = {bar["open_ms"] + wf.HOUR: bar["mark"][3] for bar in bars if bar.get("mark")}
        fold = {"fold_id": first["fold_id"], "fit_ms": fit_ms, "start_ms": start, "end_ms": end}
        tables = []
        bands = {}
        for side, trial in (("left", first), ("right", second)):
            checksum, fit = read_stage(store, "fit", trial["fit_id"])
            validate_fit(plan, trial, fit, feature_id, fit_ms)
            tables.append(evaluated_rows(fit, study, observed, features, start, end))
            fold.update({side + "_trial_id": trial["trial_id"], side + "_fit_id": fit["fit_id"],
                         side + "_artifact_sha256": checksum})
            bands[side + "_bands"] = {"label": fit["model"]["target_class_band"], "action": fit["model"]["order_band"]}
        prior_cases = len(examples)
        fold["counts"] = align(fold["fold_id"], *tables, start, end, opts, closes, page, examples)
        if len(examples) > prior_cases:
            fold.update(bands)
        sum_counts(total, fold["counts"])
        folds.append(fold)
    identity = {"index": digest, "proposal_ids": [pid for pid, _ in selected],
                "fold_ids": [fold["fold_id"] for fold in folds],
                "feature_sha256": feature_sha, "fits": [[f["left_artifact_sha256"], f["right_artifact_sha256"]]
                                                       for f in folds]}
    next_offset = opts["offset"] + len(examples)
    page["next_offset"] = next_offset if next_offset < page["total"] else None
    check(read(job / "job.json").get("results_sha256") == digest, "Publication changed during inspection. Retry with study_status.")
    return {"schema_version": 1, "job_id": job.name, "spec_id": plan["spec_id"], "results_sha256": digest,
            "comparison_id": ident("paired-decisions-v1", identity), "market_sha256": pins["market"],
            "feature_id": feature_id, "feature_artifact_sha256": feature_sha, "instrument": plan["instrument"],
            "timeframe_ms": wf.HOUR, "period_role": plan["period_role"],
            **{side: {"proposal_id": pid, "target": o["target"], "unit": UNITS[o["target"]]}
               for side, (pid, o) in zip(("left", "right"), selected)},
            "policy": {k: v for k, v in selected[0][1].items() if k != "target"},
            "target_parameters": target_config, "range": {k: opts.get(k) for k in ("start_ms", "end_ms")},
            "semantics": {
                "label": "Observed target class in its own training-fitted neutral band. Availability may follow issuance; each fold locks outcomes at end_ms.",
                "prediction": "Sign of each saved model's raw forecast at issuance (zero is exactly zero). Raw values use target-specific units.",
                "action": "Recorded recommendation after the fitted order band: -1 short, 0 flat, 1 long.",
                "counts": "UTC [start,end). Grid counts requested evaluation hours. Aligned requires both records with identical known feature as-of at or before issuance. Per layer: compared=agree+disagree; unavailable=aligned-compared.",
                "source": "Saved fit issuance tables supply actions. Native feature rows and frozen model project forecasts; pinned mark tape and target transform project outcomes. Verified against published own/matched scores and issued actions."},
            "overall": total, "folds": folds, "cases": examples, "page": page}
