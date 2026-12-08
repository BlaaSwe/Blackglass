"""Seeded, two-rung chronological parameter search on the existing graph backtester."""
from copy import deepcopy
from fractions import Fraction
import hashlib
import math

import backtest_statistics as stats
import backtest_sweep as grid
from backtest_sweep import date_offset, day_count, edited, ident, is_perp, normalized_settings
from intraday_replay import APIError
from spec import canonical, file_hash, require


MAX_SPACE = 2**53 - 1
MAX_REPLAYS = 3500
MIN_SCREEN_DAYS = 7
POLICY = {
    **grid.POLICY,
    "objective": "Highest mean daily net log growth with at least one closed trade, at both formation stages.",
    "tie_break": "Equal scores use the lower seeded sample ordinal, fixed independently of price and dataset revision.",
    "screening": "Replay the first half of each expanding formation interval (rounded down to full UTC days). "
                 "Promote the highest scoring eligible half of the sample (capacity rounded up). Refit no models. "
                 "Restart each promoted replay flat on the full formation interval, then select its highest score.",
    "failures": "A failed screening or full formation replay prevents selection for that fold. No trades means "
                "ineligible at that stage. The prespecified baseline is still evaluated on development folds.",
    "evaluation": "Freeze the selection before opening the evaluation segment. Replay only the frozen choice and "
                  "the fixed first sampled proposal, once if identical. Later folds can train on earlier evaluations.",
    "turnover": "Gross entry and exit fill notional divided by starting equity, in multiples.",
}


def _number(value):
    return grid.grid_number(value) and abs(value) <= MAX_SPACE


def _numeric(value):
    return int(value) if type(value) is float and value.is_integer() else value


def _range_parts(axis):
    r = axis["range"]
    start, stop, step = (Fraction(str(r[k])) for k in ("start", "stop", "step"))
    intervals = (stop - start) / step
    require(intervals.denominator == 1, f"{axis['key']}: step must land exactly on the inclusive stop.")
    return start, step, int(intervals) + 1


def _axis(raw):
    require(isinstance(raw, dict) and (set(raw) == {"key", "values"} or set(raw) == {"key", "range"}),
            "Each axis requires a key and either values or a numeric range.")
    key = raw["key"]
    require(isinstance(key, str) and 1 <= len(key) <= 220, "Each axis needs a parameter key.")
    if "values" in raw:
        values = raw["values"]
        require(isinstance(values, list) and 1 <= len(values) <= 4096 and
                all(v is None or type(v) is str and 0 < len(v) <= 100 or _number(v) for v in values),
                f"{key}: supply 1–4096 finite numbers, names or nulls.")
        require(len(set(values)) == len(values), f"Duplicate value for {key}.")
        values = sorted((_numeric(v) for v in values), key=canonical)
        return {"key":key, "values":values}, len(values)
    r = raw["range"]
    require(isinstance(r, dict) and set(r) == {"start", "stop", "step"} and all(_number(v) for v in r.values()),
            f"{key}: range requires finite numeric start, stop and step.")
    require(r["start"] < r["stop"] and r["step"] > 0, f"{key}: stop must exceed start, with a positive step.")
    axis = {"key":key, "range":{k:_numeric(v) for k,v in r.items()}}
    _, _, count = _range_parts(axis)
    # Distinct decimal ticks must stay distinct when passed through a JSON double to Rust.
    require(r["step"] >= math.ulp(float(max(abs(r["start"]), abs(r["stop"])))),
            f"{key}: step is too small to represent distinct numeric choices.")
    return axis, count


def normalize_spec(spec):
    require(isinstance(spec, dict) and not spec.keys() -
            {"axes", "search", "fold_count", "test_days", "embargo_days", "confirmation_days"},
            "Unknown parameter-search setting.")
    search = spec.get("search")
    require(isinstance(search, dict) and not search.keys() - {"method", "budget", "seed", "promotion"} and
            search.get("method") == "successive_halving", "Choose the successive_halving search method.")
    require(search.get("promotion", "score") == "score", "Choose score promotion.")
    budget, seed = search.get("budget"), search.get("seed")
    require(type(budget) is int and 2 <= budget <= MAX_SPACE,
            f"The candidate budget must be a whole number between 2 and {MAX_SPACE}.")
    require(type(seed) is int and 0 <= seed < 2**32, "The search seed must be an integer from 0 to 4294967295.")
    out = {"search":{"method":"successive_halving", "promotion":"score", "budget":budget, "seed":seed}}
    for key, low, high in (("fold_count",2,8), ("test_days",2,90), ("embargo_days",1,90), ("confirmation_days",0,90)):
        value = spec.get(key, 0 if key == "confirmation_days" else None)
        require(type(value) is int and low <= value <= high and not (key == "confirmation_days" and value == 1),
                f"Invalid {key}. Choose {low}–{high} whole days/counts; reserved confirmation takes 0 or at least 2 days.")
        out[key] = value
    raw_axes = spec.get("axes")
    require(isinstance(raw_axes, list) and 1 <= len(raw_axes) <= 12, "Choose one to twelve distinct parameter axes.")
    axes_and_sizes = sorted((_axis(a) for a in raw_axes), key=lambda pair:pair[0]["key"])
    out["axes"] = [axis for axis, _ in axes_and_sizes]
    require(len({a["key"] for a in out["axes"]}) == len(raw_axes), "Axes need unique parameter keys.")
    sizes = [size for _, size in axes_and_sizes]
    size = math.prod(sizes)
    require(2 <= size <= MAX_SPACE, f"Choose a parameter space of 2 through {MAX_SPACE} distinct combinations.")
    n = min(size, budget)
    folds, final = out["fold_count"], int(out["confirmation_days"] > 0)
    max_evaluations = 2*folds + final
    expected = (folds+final)*(n+(n+1)//2) + max_evaluations
    capacity = (MAX_REPLAYS-max_evaluations)//(folds+final)
    require(expected <= MAX_REPLAYS,
            f"This plan needs up to {expected:,} replays. The job limit is {MAX_REPLAYS:,}. "
            f"Choose at most {2*capacity//3:,} sampled candidates at these fold settings, or reduce the number of folds.")
    return out, sizes


def sample_indices(size, budget, seed):
    """Partial Fisher–Yates over an implicit identity permutation; bounded unbiased SHA-256 draws."""
    swaps = {}
    counter = 0
    for slot in range(min(size, budget)):
        width = size - slot
        limit = 2**256 - 2**256 % width
        while True:
            draw = int.from_bytes(hashlib.sha256(f"quant-lab/search/v1/{seed}/{counter}".encode("ascii")).digest(), "big")
            counter += 1
            if draw < limit:
                break
        index = slot + draw % width
        chosen = swaps.get(index, index)
        swaps[index] = swaps.get(slot, slot)
        yield chosen


def _decode(index, axes, sizes):
    values = {}
    for axis, size in reversed(list(zip(axes, sizes, strict=True))):
        index, digit = divmod(index, size)
        if "values" in axis:
            value = axis["values"][digit]
        else:
            start, step, _ = _range_parts(axis)
            tick = start + step * digit
            value = int(tick) if tick.denominator == 1 else float(tick)
        values[axis["key"]] = value
    return values


def _validate_node_domain(node, param, axis, catalog, embedded):
    op = node["op"]
    definition = embedded.get(op, catalog.get(op))
    require(isinstance(definition, dict), f"Missing operator definition for {op}. Refresh the graph or install its pinned revision.")
    field = next((f for f in definition.get("params", []) if f.get("key") == param), None)
    require(field and all(grid.grid_number(field.get(k)) for k in ("min","max","step")),
            f"{axis['key']} requires a declared numeric operator parameter.")
    values = axis.get("values")
    bounds = values if values is not None else [axis["range"]["start"], axis["range"]["stop"]]
    require(all(field["min"] <= v <= field["max"] for v in bounds),
            f"{axis['key']} must stay within the operator range {field['min']:g} through {field['max']:g}.")
    # Native step=1 is an integer constraint. Formula parameter steps are editor increments;
    # custom formulas can impose additional constraints when Rust compiles the chosen combination.
    multiple = 2 if op == "vmd_vintage" and param == "window" else 1 if not op.startswith("user.") and field["step"] == 1 else None
    if multiple:
        ticks = values if values is not None else [axis["range"]["start"], axis["range"]["step"]]
        require(all(v % multiple == 0 for v in ticks),
                f"{axis['key']} needs {'even integers' if multiple == 2 else 'whole numbers'} throughout the range.")


def _validate_axes(graph, settings, axes, market, catalog):
    operators = {op["op"]:op for op in catalog} if catalog is not None else {}
    nodes = {n["id"]:n for n in graph["nodes"]}
    embedded = graph.get("custom_nodes", {})
    require(isinstance(embedded, dict), "custom_nodes must map operator revisions to their definitions.")
    for axis in axes:
        key = axis["key"]
        values = axis["values"] if "values" in axis else [axis["range"]["start"], axis["range"]["stop"]]
        # Node type, settings allowlist and fixed cost profile also apply to unsampled choices.
        if key.startswith("node."):
            require(all(_number(v) for v in values), f"{key} requires numeric choices.")
            edited(graph, settings, {key:values[0]})
            if catalog is not None:
                node_id, _, param = key[5:].rpartition(".")
                _validate_node_domain(nodes[node_id], param, axis, operators, embedded)
        else:
            for value in values:
                g, s = edited(graph, settings, {key:value})
                normalized_settings(g, s, market)
    for field in ("initial", "trail"):
        if any(a["key"] == f"setting.{field}_mult" for a in axes):
            stop_key = f"{field}_stop"
            choices = next((a["values"] for a in axes if a["key"] == "setting." + stop_key), [settings.get(stop_key)])
            require(None not in choices, f"Enable the {field} stop for all choices before searching its multiplier.")


def plan_sweep(graph, settings, spec, market=None, catalog=None):
    require(isinstance(settings, dict), "Backtest settings must be an object.")
    spec, sizes = normalize_spec(spec)
    settings = normalized_settings(graph, settings, market)
    settings["period"] = "continuous"
    axes = spec["axes"]
    _validate_axes(graph, settings, axes, market, catalog)
    first, end = settings["start"], settings["end"]
    fold_count, test_days, gap, reserve = (spec[k] for k in ("fold_count", "test_days", "embargo_days", "confirmation_days"))
    require(day_count(first, end) >= 2*MIN_SCREEN_DAYS + gap + fold_count*test_days + (gap+reserve if reserve else 0),
            "Choose a longer interval or shorter folds. Adaptive search needs at least 14 full formation days before the first embargo.")

    def fold(index, start, stop, role):
        cutoff = date_offset(start, -gap)
        screen_end = date_offset(first, day_count(first, cutoff)//2)
        return {"index":index, "fold_id":ident("graph-search-fold", role, first, screen_end, cutoff, start, stop),
                "train_start":first, "screen_end":screen_end, "train_end":cutoff, "test_start":start, "test_end":stop}

    confirmation = fold(fold_count+1, date_offset(end, -reserve), end, "confirmation") if reserve else None
    last = confirmation["train_end"] if confirmation else end
    folds = [fold(i+1, date_offset(last,(i-fold_count)*test_days), date_offset(last,(i+1-fold_count)*test_days), "cv")
             for i in range(fold_count)]
    search = spec["search"]
    size = math.prod(sizes)
    proposals = []
    for ordinal, index in enumerate(sample_indices(size, search["budget"], search["seed"])):
        params = _decode(index, axes, sizes)
        p = {"proposal_id":ident("graph-sweep-proposal", graph, params, settings),
             "parameters":params, "ordinal":ordinal, "space_index":index}
        proposals.append(p)
    n = len(proposals)
    promoted = (n+1)//2
    max_evals = fold_count*2
    final_runs = n+promoted+1 if reserve else 0
    model = ("BTCUSDT USD-M 5m long/short, next open, scheduled funding at the five-minute mark-open proxy, "
             "active protective stops, bar-bounded intrabar exit time, no liquidation simulation."
             if is_perp(graph) else "BTCUSDT hourly cash spot, long/cash, next open, optional percentage stop, no funding.")
    plan = {"schema_version":1, "spec":spec, "settings":settings, "folds":folds, "confirmation":confirmation,
            "graph_hash_input":ident("graph-definition", graph), "proposals":proposals, "period_role":grid.ROLE,
            "policy":{**POLICY, "execution":model},
            "search":{**search, "version":1, "space_size":size, "sampled":n, "promoted_per_fold":promoted,
                      "baseline_id":proposals[0]["proposal_id"], "min_screen_days":MIN_SCREEN_DAYS,
                      "max_planned_replays":MAX_REPLAYS,
                      "space_definition":"Declared parameter tuples within axis bounds. The sampled combinations are "
                                         "compiled and checked for causal selected outputs before registration.",
                      "sampling":"SHA-256 rejection draws, partial Fisher–Yates, sorted axes, last axis varies fastest; "
                                 "explicit values in canonical JSON order, numeric ranges ascending."},
            "counts":{"proposals":n, "folds":fold_count, "screening":n*fold_count, "formation":promoted*fold_count,
                      "evaluation":max_evals, "confirmation_max":final_runs,
                      "replays":fold_count*(n+promoted)+max_evals+final_runs}}
    return {**plan, "plan_id":ident("graph-search-plan", plan)}


def prepare_sweep(client, graph, settings, spec):
    import search_replay
    market = client.call("/api/datasets/btc-5m-noise-v1" if is_perp(graph) else "/api/dataset")
    plan = plan_sweep(graph, settings, spec, market, client.call("/api/catalog"))
    pins = grid.current_pins(client, graph, market)
    pins["search_code_sha256"] = ident("parameter-search-implementation", file_hash(__file__), file_hash(search_replay.__file__))
    checked = {}
    for p in plan["proposals"]:
        g, s = edited(graph, plan["settings"], p["parameters"])
        key = ident("sweep-graph-input", g)
        if key not in checked:
            checked[key] = client.call("/api/validate", {"graph":g})
        nodes = {s[k] for k in ("signal", "exit_signal", "initial_stop", "trail_stop") if s.get(k) is not None}
        grid.perp.preview_selection(g, checked[key], nodes)
        p["graph_hash"] = checked[key]["graph_hash"]
    pins["graph_hash"] = client.call("/api/validate", {"graph":graph})["graph_hash"]
    plan["pins"] = pins
    del plan["plan_id"]
    return {**plan, "plan_id":ident("graph-search-plan", plan)}


def _statistics(daily, choices, baseline, dates):
    clock, spans = stats._clock(dates)
    selected = stats._series({f:daily.get(pid, {}).get(f, {}) for f, pid in choices.items()}, dates, clock)
    fixed = stats._series(daily[baseline], dates, clock)
    chosen_test = stats._inference("selected", selected, spans, len(dates))
    baseline_test = stats._inference(baseline, fixed, spans, len(dates))
    diff_test = stats._inference("selected_minus_baseline", selected-fixed, spans, len(dates))
    family = [chosen_test, baseline_test, diff_test]
    stats._holm(family)
    return {"selected":chosen_test, "candidates":[baseline_test], "paired_difference":diff_test,
            "correlations":[{"left":"selected", "right":baseline, **stats._paired(selected,fixed)}],
            "parameter_sensitivity":[], "method":{
                "version":1, "test":"Two-sided within-fold moving-block bootstrap of arithmetic mean net daily returns.",
                "baseline":"The first proposal in the frozen, seeded sample is the fixed comparator. Cash has zero daily return.",
                "adjustment":"Holm correction over three prespecified means: adaptive vs cash, baseline vs cash and "
                             "adaptive minus baseline on identical evaluation days. Untestable hypotheses remain in the family.",
                "ci":"Pointwise basic 95% interval. Three-day overlapping blocks stay in each contiguous evaluation fold.",
                "correlation":"Pearson and tied-rank Spearman use only days with both policy outcomes.",
                "sensitivity":"Candidate-wide evaluation and marginal parameter sensitivity are unavailable in adaptive search.",
                "limits":"Development inference conditions on observed training choices and fold lengths. It does not "
                         "account for repeated searches, long-memory dependence, or uncertainty in selection.",
                "coverage":"Each inference needs the complete calendar, two folds, 30 days total and six days in each "
                           "contiguous evaluation segment. Constant, incomplete and underpowered series have no p-value.",
                "resampling":"Centered noncircular moving-block bootstrap, seeded PCG64.",
                "seed":stats.SEED, "draws":stats.DRAWS, "block_days":stats.BLOCK_DAYS, "min_days":stats.MIN_DAYS,
                "family_size":len(family), "tested":sum(r["p_raw"] is not None for r in family)}}


def _trial(replay, plan, candidate, inputs, fold, stage, start, end):
    pid = candidate["proposal_id"]
    row = {"fold_id":fold["fold_id"], "proposal_id":pid, "stage":stage, "start":start, "end":end,
           "trial_id":ident("graph-search-trial", plan["plan_id"], fold["fold_id"], pid, stage)}
    g, settings = inputs
    try:
        result = replay.run(g, {**settings, "start":start, "end":end})
        pins = plan["pins"]
        keys = ("dataset_revision", "engine_sha256", "graph_hash", "instrument", "step_ms")
        expected = (pins["dataset_revision"], pins["replay_sha256"], candidate["graph_hash"], pins["instrument"], pins["step_ms"])
        if tuple(result[k] for k in keys) != expected:
            raise grid.RevisionChanged("A graph, tape or execution revision changed during replay. Revalidate the search.")
        daily = grid.net_days(result, start, end)
        turnover = grid.reconcile(result)
        fields = ("initial_cash", "final_equity", "net_return", "net_pnl", "trade_count", "long_count", "short_count",
                  "long_net", "short_net", "fees", "slippage", "funding", "gross", "daily_max_drawdown", "sortino", "days")
        metrics = {k:result["summary"][k] for k in fields}
        require(metrics["days"] == len(daily) and metrics["initial_cash"] == settings["initial_cash"],
                "Replay scoring days or initial equity differ from the frozen segment.")
        metrics.update(missing_signal_bars=result["signal_values"].count(None), bars=len(result["bars"]),
                       turnover_on_starting_equity=turnover)
        row.update(state="completed", metrics=metrics, evidence_sha256=grid.trace_digest(result),
                   daily_sha256=ident("graph-sweep-days", daily))
        if result.get("native_ledger_sha256"):
            row["native_ledger_sha256"] = result["native_ledger_sha256"]
        return row, daily
    except grid.RevisionChanged:
        raise
    except (ValueError, APIError, OSError, RuntimeError) as exc:
        return {**row, "state":"failed", "metrics":None, "error":str(exc)[:800]}, {}


def _rank(rows, ordinals):
    scores = []
    for row in rows:
        metrics = row["metrics"]
        eligible = metrics is not None and metrics["trade_count"] > 0
        score = math.log(metrics["final_equity"]/metrics["initial_cash"])/metrics["days"] if eligible else None
        scores.append({"proposal_id":row["proposal_id"], "ordinal":ordinals[row["proposal_id"]], "score":score,
                       "eligible":eligible, "state":row["state"], "rank":None,
                       "reason":None if eligible else row.get("error", "No closed formation trades.")})
    ranked = sorted((s for s in scores if s["eligible"]), key=lambda s:(-s["score"],s["ordinal"]))
    for rank, score in enumerate(ranked, start=1):
        score["rank"] = rank
    return scores, [s["proposal_id"] for s in ranked]


def run_sweep(client, graph, settings, spec, progress=None, expected_plan=None, on_selection=None, on_trial=None):
    from search_replay import SearchReplay
    plan = prepare_sweep(client, graph, settings, spec)
    if expected_plan is not None and canonical(plan) != canonical(expected_plan):
        raise grid.RevisionChanged("The frozen plan, graph, tape or engine changed. Validate and register a new search.")
    replay = SearchReplay(client, expected_pins=plan["pins"])
    by_id = {p["proposal_id"]:p for p in plan["proposals"]}
    inputs = {pid:edited(graph, plan["settings"], p["parameters"]) for pid, p in by_id.items()}
    ordinals = {pid:p["ordinal"] for pid, p in by_id.items()}
    baseline = plan["search"]["baseline_id"]
    total = plan["counts"]["replays"]
    trials, fold_results, traces, daily_returns = [], [], [], []
    daily = {pid:{} for pid in by_id}
    selections = {}
    confirmation = None

    def trial(pid, fold, stage, start, end):
        row, days = _trial(replay, plan, by_id[pid], inputs[pid], fold, stage, start, end)
        trials.append(row)
        if on_trial:
            on_trial(deepcopy(row))
        if progress:
            progress(len(trials), total)
        return row, days

    for fold in [*plan["folds"], *([plan["confirmation"]] if plan["confirmation"] else [])]:
        final = fold == plan["confirmation"]
        fid = fold["fold_id"]
        prefix = "confirmation_" if final else ""
        start, screen_end, cutoff = (fold[k] for k in ("train_start", "screen_end", "train_end"))
        screen_rows = [trial(pid,fold,prefix+"screening",start,screen_end)[0] for pid in by_id]
        screen_scores, ranking = _rank(screen_rows, ordinals)
        failed_screen = any(r["state"] == "failed" for r in screen_rows)
        promoted = [] if failed_screen else ranking[:plan["search"]["promoted_per_fold"]]
        promoted_set = set(promoted)
        trace = {"fold_id":fid, "screen_end":screen_end, "screened_ids":list(by_id), "screen_scores":screen_scores,
                 "screen_receipts":[ident("graph-search-screen-receipt", row) for row in screen_rows],
                 "promoted_ids":promoted, "cut_ids":[pid for pid in by_id if pid not in promoted_set]}
        trace["promotion_id"] = ident("graph-search-promotion", plan["plan_id"], trace)
        formation = [trial(pid,fold,prefix+"formation",start,cutoff)[0] for pid in promoted]
        scores, ranking = _rank(formation, ordinals)
        failed_formation = any(r["state"] == "failed" for r in formation)
        picked = ranking[0] if ranking and not failed_formation else None
        reason = None
        if not picked:
            reason = ("Incomplete screening family." if failed_screen else "Incomplete full formation family."
                      if failed_formation else "No eligible formation candidate.")
        record = {"fold_id":fid, "selected_id":picked, "formation_scores":scores, "promotion_id":trace["promotion_id"],
                  "formation_receipts":[ident("graph-search-formation-receipt", row) for row in formation],
                  "cutoff":cutoff, "train_start":start, "test_start":fold["test_start"], "test_end":fold["test_end"],
                  "step_ms":plan["pins"]["step_ms"], "role":"confirmation" if final else "walk_forward", "reason":reason}
        record["selection_id"] = ident("graph-search-selection", plan["plan_id"], record)
        if on_selection:
            on_selection(deepcopy(record))
        record["state"] = "completed" if picked else "incomplete"
        if final:
            confirmation = {**record, "trial":None, "daily_returns":[]}
            record = confirmation
        else:
            selections[fid] = picked
            fold_results.append(record)
        eval_ids = list(dict.fromkeys(pid for pid in ([picked] if final else [picked, baseline]) if pid))
        trace.update(selected_id=picked, selection_id=record["selection_id"], evaluated_ids=eval_ids,
                     oos_not_run_ids=[pid for pid in by_id if pid not in eval_ids], failed_evaluation_ids=[])
        for pid in eval_ids:
            row, days = trial(pid,fold,prefix+"evaluation",fold["test_start"],fold["test_end"])
            entries = [{"proposal_id":pid, "fold_id":fid, "day":d, "return":v} for d,v in days.items()]
            if final:
                record.update(trial=row, daily_returns=entries)
            else:
                daily[pid][fid] = days
                daily_returns.extend(entries)
            if row["state"] == "failed":
                trace["failed_evaluation_ids"].append(pid)
                if picked == pid:
                    record.update(state="incomplete", reason="Selected evaluation failed: "+row["error"])
        traces.append(trace)
    if prepare_sweep(client, graph, settings, spec)["plan_id"] != plan["plan_id"]:
        raise grid.RevisionChanged("The frozen graph, tape or engine changed before publication.")
    dates = {f["fold_id"]:[date_offset(f["test_start"],i) for i in range(day_count(f["test_start"],f["test_end"]))]
             for f in plan["folds"]}
    return {"schema_version":1, "plan":plan, "fold_results":fold_results, "confirmation":confirmation,
            "trials":trials, "daily_returns":daily_returns, "search_trace":traces,
            "statistics":_statistics(daily,selections,baseline,dates), "selected_path":grid.selected_path(daily,selections,dates),
            "provenance":{**plan["pins"], "period_role":grid.ROLE, "execution_model":plan["policy"]["execution"]},
            "counts":{"replay_attempts":len(trials), "completed_replays":sum(r["state"] == "completed" for r in trials),
                      "failed_replays":sum(r["state"] == "failed" for r in trials),
                      "skipped_replays":total-len(trials), "maximum_replays":total},
            "replay_work":dict(replay.metrics)}
