"""Fold-local candidate proposals and independent training schedules for graph backtests."""
from copy import deepcopy
import math

import backtest_search as screening
import backtest_sweep as grid
import optimizer_proposals
import search_replay
from backtest_sweep import date_offset, day_count, edited, ident
from intraday_replay import APIError
from spec import canonical, file_hash, require


def _settings(spec):
    require(isinstance(spec, dict), "Search settings must be an object.")
    search = spec.get("search")
    require(isinstance(search, dict) and not search.keys() - {"method","training","budget","seed","promotion"},
            "Supply method, training, budget and seed for the optimizer.")
    method, training, budget = (search.get(k) for k in ("method","training","budget"))
    require(method in ("random","ga","tpe"), "Choose random, ga or tpe as the optimizer.")
    require(training in ("full","screening"), "Choose full or screening training.")
    require(type(budget) is int and 2 <= budget <= screening.MAX_SPACE, "Choose a whole candidate budget of at least two within the safe integer range.")
    require(search.get("promotion","score") == "score", "Only fixed training-score promotion is supported.")
    # Validate canonical axes, dates and seed using the original contract. Each schedule
    # has its own replay count, so apply the shared domain checks at minimum budget.
    normalized, sizes = screening.normalize_spec({**spec, "search":{
        "method":"successive_halving","budget":2,"seed":search.get("seed")}})
    normalized["search"] = {"method":method,"training":training,"budget":budget,"seed":search["seed"]}
    n = min(math.prod(sizes), budget)
    promoted = (n+1)//2 if training == "screening" else 0
    folds, final = normalized["fold_count"], int(normalized["confirmation_days"] > 0)
    capacity = (screening.MAX_REPLAYS-2*folds-final)//(folds+final)
    expected = (folds+final)*(n+promoted)+2*folds+final
    require(expected <= screening.MAX_REPLAYS,
            f"This plan needs up to {expected:,} replays. The limit is {screening.MAX_REPLAYS:,}. "
            f"Choose at most {(2*capacity//3 if training == 'screening' else capacity):,} candidates with this schedule.")
    return normalized, sizes, n, promoted


def _folds(settings, spec):
    first, end = settings["start"], settings["end"]
    count, width, embargo, reserve = (spec[k] for k in ("fold_count","test_days","embargo_days","confirmation_days"))
    screen = spec["search"]["training"] == "screening"
    minimum = 2*screening.MIN_SCREEN_DAYS if screen else screening.MIN_SCREEN_DAYS
    require(day_count(first,end) >= minimum+embargo+count*width+(embargo+reserve if reserve else 0),
            f"Choose a longer interval or shorter folds. This schedule requires {minimum} full training days before the first embargo.")

    def fold(index, start, stop, role):
        cutoff = date_offset(start,-embargo)
        midpoint = date_offset(first,day_count(first,cutoff)//2) if screen else None
        return {"index":index,"fold_id":ident("optimizer-fold",role,first,midpoint,cutoff,start,stop),
                "train_start":first,"screen_end":midpoint,"train_end":cutoff,"test_start":start,"test_end":stop}

    confirmation = fold(count+1,date_offset(end,-reserve),end,"confirmation") if reserve else None
    last = confirmation["train_end"] if confirmation else end
    folds = [fold(i+1,date_offset(last,(i-count)*width),date_offset(last,(i+1-count)*width),"cv") for i in range(count)]
    return folds, confirmation


def _proposal(graph, settings, axes, sizes, ordinal, index):
    params = screening._decode(index, axes, sizes)
    return {"proposal_id":ident("graph-sweep-proposal",graph,params,settings),
            "parameters":params,"ordinal":ordinal,"space_index":index}


def _compile(client, graph, settings, checked):
    key = ident("sweep-graph-input",graph)
    signal_nodes = frozenset(settings[k] for k in ("signal","exit_signal","initial_stop","trail_stop") if settings.get(k) is not None)
    if (key,signal_nodes) not in checked:
        result = client.call("/api/validate",{"graph":graph})
        grid.perp.preview_selection(graph,result,signal_nodes)
        checked[key,signal_nodes] = result["graph_hash"]
    return checked[key,signal_nodes]


def prepare_sweep(client, graph, settings, spec):
    require(isinstance(settings,dict), "Backtest settings must be an object.")
    spec, sizes, n, promoted = _settings(spec)
    market = client.call("/api/datasets/btc-5m-noise-v1" if grid.is_perp(graph) else "/api/dataset")
    settings = grid.normalized_settings(graph,settings,market)
    settings["period"] = "continuous"
    axes = spec["axes"]
    screening._validate_axes(graph,settings,axes,market,client.call("/api/catalog"))
    folds, confirmation = _folds(settings,spec)
    search = spec["search"]
    runtime = optimizer_proposals.sampler_identity(search["method"])
    size = math.prod(sizes)
    warmup = min(optimizer_proposals.STARTUP,n)
    predetermined = n if search["method"] == "random" else warmup
    proposals, checked = [], {}
    for ordinal, index in enumerate(screening.sample_indices(size,predetermined,search["seed"])):
        p = _proposal(graph,settings,axes,sizes,ordinal,index)
        p["graph_hash"] = _compile(client,*edited(graph,settings,p["parameters"]),checked)
        proposals.append(p)
    pins = grid.current_pins(client,graph,market)
    pins["graph_hash"] = client.call("/api/validate",{"graph":graph})["graph_hash"]
    pins["optimizer_code_sha256"] = ident("optimizer-implementation",file_hash(__file__),
        file_hash(screening.__file__),file_hash(search_replay.__file__),file_hash(optimizer_proposals.__file__),runtime)
    count = len(folds)
    is_screening = search["training"] == "screening"
    execution = ("BTCUSDT USD-M 5m long/short, next open, scheduled funding at the five-minute mark-open proxy, "
                 "active protective stops, bar-bounded intrabar exit time, no liquidation simulation."
                 if grid.is_perp(graph) else "BTCUSDT hourly cash spot, long/cash, next open, optional percentage stop, no funding.")
    policy = {**screening.POLICY,"execution":execution,
              "objective":"Highest mean daily net log growth with at least one closed trade.",
              "tie_break":"Equal training scores use the earlier ask ordinal in that fold.",
              "proposal":"Each fold starts a new seeded optimizer. It observes one training score per unique ask, in order. A no-trade or failed trial has no score.",
              "screening":("Score asks on the first half of formation. Promote the strongest eligible half (capacity rounded up), then replay each survivor over full formation."
                           if is_screening else "Score each ask once over the full formation period. Select the highest eligible score.")}
    plan = {"schema_version":2,"spec":spec,"settings":settings,"folds":folds,"confirmation":confirmation,
            "graph_hash_input":ident("graph-definition",graph),"proposals":proposals,"pins":pins,"period_role":grid.ROLE,"policy":policy,
            "search":{**search,"version":2,"space_size":size,"sampled":n,"promoted_per_fold":promoted,"warmup_count":warmup,
                      "baseline_id":proposals[0]["proposal_id"],"max_planned_replays":screening.MAX_REPLAYS,"sampler":runtime},
            "counts":{"proposals":n,"folds":count,"screening":count*n if is_screening else 0,
                      "formation":count*(promoted if is_screening else n),"evaluation":2*count,
                      "confirmation_max":n+promoted+1 if confirmation else 0,
                      "replays":count*(n+promoted+2)+(n+promoted+1 if confirmation else 0)}}
    return {**plan,"plan_id":ident("optimizer-plan",plan)}


def run_sweep(client, graph, settings, spec, progress=None, expected_plan=None, on_selection=None, on_trial=None):
    plan = prepare_sweep(client,graph,settings,spec)
    if expected_plan is not None and canonical(plan) != canonical(expected_plan):
        raise grid.RevisionChanged("The frozen plan, graph, tape or optimizer changed. Review the search again.")
    _, sizes, n, promoted_count = _settings(plan["spec"])
    axes, search = plan["spec"]["axes"], plan["search"]
    replay = search_replay.SearchReplay(client,expected_pins=plan["pins"])
    candidates = {p["space_index"]:dict(p) for p in plan["proposals"]}
    checked = {}
    counts = plan["counts"]
    baseline = search["baseline_id"]
    rows, traces, folds, daily_rows = [], [], [], []
    daily, choices = {baseline:{}}, {}
    confirmation = None

    def trial(p, fold, stage, start, end, ordinal, source):
        params = edited(graph,plan["settings"],p["parameters"])
        if "graph_hash" not in p:
            try:
                p["graph_hash"] = _compile(client,*params,checked)
            except (ValueError,APIError) as exc:
                p["graph_hash"] = None
                p["validation_error"] = str(exc)[:800]
        if p["graph_hash"] is None:
            pid = p["proposal_id"]
            row = {"trial_id":ident("graph-search-trial",plan["plan_id"],fold["fold_id"],pid,stage),"fold_id":fold["fold_id"],
                   "proposal_id":pid,"stage":stage,"start":start,"end":end,"metrics":None,"state":"failed","error":p["validation_error"]}
            days = {}
        else:
            row, days = screening._trial(replay,plan,p,params,fold,stage,start,end)
        row.update(proposal_ordinal=ordinal,proposal_source=source,space_index=p["space_index"])
        rows.append(row)
        if on_trial:
            on_trial(deepcopy(row))
        if progress:
            progress(len(rows),counts["replays"])
        return row, days

    for fold in [*plan["folds"], *([plan["confirmation"]] if plan["confirmation"] else [])]:
        final = fold == plan["confirmation"]
        prefix = "confirmation_" if final else ""
        fid, start, midpoint, cutoff = (fold[k] for k in ("fold_id","train_start","screen_end","train_end"))
        sampler = optimizer_proposals.Sampler(search["method"],axes,sizes,search["seed"],n)
        by_id, ordinals, sources = {}, {}, {}
        acquired, asks = [], []
        for ordinal in range(n):
            index, source = sampler.ask()
            if index not in candidates:
                candidates[index] = _proposal(graph,plan["settings"],axes,sizes,len(candidates),index)
            p = candidates[index]
            pid = p["proposal_id"]
            require(pid not in by_id, "Optimizer repeated an already observed candidate within the fold.")
            by_id[pid], ordinals[pid], sources[pid] = p, ordinal, source
            row, _ = trial(p,fold,prefix+("screening" if midpoint else "formation"),start,midpoint or cutoff,ordinal,source)
            acquired.append(row)
            score = screening._rank([row],ordinals)[0][0]
            sampler.tell(score["score"])
            asks.append({"ordinal":ordinal,"proposal_id":pid,"space_index":index,"source":source,"graph_hash":p["graph_hash"],
                         "score":score["score"],"eligible":score["eligible"],"state":row["state"],"trial_id":row["trial_id"]})
        require(baseline in by_id and ordinals[baseline] == 0, "Optimizer changed its preregistered baseline.")
        initial_scores, ranked = screening._rank(acquired,ordinals)
        acquisition_failed = any(r["state"] == "failed" for r in acquired)
        promoted = ranked[:promoted_count] if midpoint and not acquisition_failed else []
        proposed = list(by_id)
        history = ident("optimizer-asks",plan["plan_id"],fid,asks)
        promoted_set = set(promoted)
        trace = {"fold_id":fid,"screen_end":midpoint,"asks":asks,"proposal_history_id":history,"proposed_ids":proposed,
                 "screened_ids":proposed if midpoint else [],"screen_scores":initial_scores if midpoint else [],
                 "promoted_ids":promoted,"cut_ids":[p for p in proposed if p not in promoted_set] if midpoint else []}
        trace["promotion_id"] = ident("optimizer-promotion",history,promoted) if midpoint else None
        if midpoint:
            formation = [trial(by_id[pid],fold,prefix+"formation",start,cutoff,ordinals[pid],sources[pid])[0] for pid in promoted]
            scores, ranked = screening._rank(formation,ordinals)
        else:
            formation, scores = acquired, initial_scores
        reason = None
        if acquisition_failed or any(row["state"] == "failed" for row in formation):
            reason = "Incomplete training family."
        elif not ranked:
            reason = "No eligible formation candidate."
        selected = ranked[0] if reason is None else None
        record = {"fold_id":fid,"selected_id":selected,"formation_scores":scores,"promotion_id":trace["promotion_id"],
                  "proposal_history_id":history,"formation_receipts":[ident("optimizer-formation",r) for r in formation],
                  "train_start":start,"cutoff":cutoff,"test_start":fold["test_start"],"test_end":fold["test_end"],
                  "step_ms":plan["pins"]["step_ms"],"role":"confirmation" if final else "walk_forward","reason":reason}
        record["selection_id"] = ident("optimizer-selection",plan["plan_id"],record)
        if on_selection:
            on_selection(deepcopy(record))
        record["state"] = "completed" if selected else "incomplete"
        if final:
            record.update(trial=None,daily_returns=[])
            confirmation = record
        else:
            choices[fid] = selected
            folds.append(record)
        eval_ids = list(dict.fromkeys(pid for pid in ([selected] if final else [selected,baseline]) if pid))
        trace.update(selected_id=selected,selection_id=record["selection_id"],evaluated_ids=eval_ids,
                     oos_not_run_ids=[pid for pid in proposed if pid not in eval_ids],failed_evaluation_ids=[])
        for pid in eval_ids:
            row, days = trial(by_id[pid],fold,prefix+"evaluation",fold["test_start"],fold["test_end"],ordinals[pid],sources[pid])
            entries = [{"proposal_id":pid,"fold_id":fid,"day":d,"return":v} for d,v in days.items()]
            if final:
                record.update(trial=row,daily_returns=entries)
            else:
                daily.setdefault(pid,{})[fid] = days
                daily_rows.extend(entries)
            if row["state"] == "failed":
                trace["failed_evaluation_ids"].append(pid)
                if pid == selected:
                    record.update(state="incomplete",reason="Selected evaluation failed: "+row["error"])
        traces.append(trace)
    if prepare_sweep(client,graph,settings,spec)["plan_id"] != plan["plan_id"]:
        raise grid.RevisionChanged("The frozen plan, graph, tape or optimizer changed before publication.")
    dates = {f["fold_id"]:[date_offset(f["test_start"],i) for i in range(day_count(f["test_start"],f["test_end"]))]
             for f in plan["folds"]}
    return {"schema_version":2,"plan":plan,"proposals":list(candidates.values()),"fold_results":folds,"confirmation":confirmation,
            "trials":rows,"daily_returns":daily_rows,"search_trace":traces,"statistics":screening._statistics(daily,choices,baseline,dates),
            "selected_path":grid.selected_path(daily,choices,dates),"replay_work":dict(replay.metrics),
            "provenance":{**plan["pins"],"period_role":grid.ROLE,"execution_model":plan["policy"]["execution"]},
            "counts":{"replay_attempts":len(rows),"completed_replays":sum(r["state"]=="completed" for r in rows),
                      "failed_replays":sum(r["state"]=="failed" for r in rows),
                      "skipped_replays":counts["replays"]-len(rows),"maximum_replays":counts["replays"]}}
