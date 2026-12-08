"""Chronological selection and evaluation of frozen Graph Studio backtest grids."""
from copy import deepcopy
from datetime import date, timedelta
import hashlib
import itertools
import math
import os
from pathlib import Path

import backtest_spot as spot
import backtest_workspace as perp
from intraday_market import DAY, ROOT, utc
from intraday_replay import APIError
from spec import canonical, file_hash, require


POLICY = {
    "objective": "Highest mean daily net log growth in expanding formation, with at least one closed trade.",
    "tie_break": "First grid ordinal at equal scores. Axis names and each axis's canonical JSON values sort lexicographically, independently of tape revisions. Any failed formation replay prevents selection.",
    "clock": "UTC full days, start inclusive and end exclusive. Each replay starts flat at the fixed initial balance and closes its position within its segment.",
    "as_of": "Only zero-lookahead graph signal and protective outputs can drive orders. Historical warm-up may precede the segment. Decisions use the completed bar; entries use the next open.",
    "missing": "A flat day earns its actual zero. An unavailable actionable stop or a wholly missing signal fails the trial. A failed trial supplies no returns.",
    "costs": "All candidates use the same fixed per-side fees, slippage, starting cash and venue profile.",
    "evaluation": "Evaluation starts after the elapsed-time embargo. Only formation determines selection. Earlier evaluation days may enter later expanding formation.",
    "confirmation": "If reserved, only the final preselected candidate is replayed on the terminal window. These returns are excluded from all cross-validation statistics.",
}
ROLE = "Historical walk-forward development. Prior inspection is possible. No period is certified as fresh."
PERP_SETTINGS = {"initial_mult","trail_mult","initial_stop","trail_stop","signal","side","session"}
SPOT_SETTINGS = {"stop_pct","signal"}


def ident(kind, *parts):
    return hashlib.sha256(canonical([kind+"-v1",*parts])).hexdigest()


def trace_digest(result):
    return ident("graph-sweep-trace",result["signal_values"],result["signals"],
                 result["trades"],result["stops"],result["equity"])


def grid_number(x):
    return type(x) is int and abs(x)<=2**53 or type(x) is float and math.isfinite(x)


def date_offset(value, days):
    return (date.fromisoformat(value) + timedelta(days=days)).isoformat()


def day_count(a, b):
    return (date.fromisoformat(b)-date.fromisoformat(a)).days


def is_perp(graph):
    if isinstance(graph, dict) and graph.get("dataset_id") == "btc-5m-noise-v1":
        return True
    spot.dataset_id(graph)
    return False


def market_for(client, graph):
    return client.call("/api/datasets/btc-5m-noise-v1") if is_perp(graph) else spot.market_for(client, graph)


def spot_name(graph, market):
    step = (market or {}).get("step", 3600)
    timeframe = "five-minute" if step == 300 else "hourly"
    pair = "BTCUSDT" if spot.dataset_id(graph) is None else (market or {}).get("instrument", graph["dataset_id"])
    return f"{pair} {timeframe}"


def normalized_settings(graph, settings, market):
    if is_perp(graph):
        return perp.settings_for(graph,settings)
    if market is None:
        require(all(k in settings for k in ("start","end")), "Choose start and end UTC dates.")
        market = {"start":(utc(settings["start"])+spot.HOUR)//1000,"end":utc(settings["end"])//1000}
    return spot.settings_for(graph,settings,market)


def edited(graph, settings, parameters):
    g, s = deepcopy(graph), dict(settings)
    nodes = {n["id"]:n for n in g["nodes"]}
    allowed = PERP_SETTINGS if is_perp(g) else SPOT_SETTINGS
    for key, value in parameters.items():
        if key.startswith("setting."):
            field = key[len("setting."):]
            require(field in allowed, f"Unsupported sweep setting {field}. Costs, capital and dates stay fixed across candidates.")
            if field in ("initial_stop","trail_stop","stop_pct"):
                require(value != "", f"Use null to disable {field}.")
            s[field] = value
        elif key.startswith("node."):
            node, sep, param = key[len("node."):].rpartition(".")
            require(sep and node in nodes and type(nodes[node].get("params",{}).get(param)) in (int,float),
                    f"{key} must name an existing numeric graph-node parameter.")
            require(grid_number(value),f"{key} needs finite numbers.")
            nodes[node]["params"][param] = value
        else:
            raise ValueError(f"Unknown axis {key}. Use node.ID.PARAM or setting.FIELD.")
    return g,s


def normalize_spec(spec):
    require(isinstance(spec,dict) and not spec.keys()-{"axes","fold_count","test_days","embargo_days","confirmation_days"},
            "Unknown sweep field. Supply axes, fold_count, test_days, embargo_days and optional confirmation_days.")
    limits = {"fold_count":(2,8),"test_days":(2,90),"embargo_days":(1,90),"confirmation_days":(0,90)}
    out = {}
    for key,(low,high) in limits.items():
        value = spec.get(key, 0 if key=="confirmation_days" else None)
        require(type(value) is int and low<=value<=high and not (key=="confirmation_days" and value==1),
                f"{key} must be a whole number from {low} through {high}"+(" (except 1)." if key=="confirmation_days" else "."))
        out[key] = value
    raw = spec.get("axes")
    require(isinstance(raw,list) and 1<=len(raw)<=5, "Choose one to five distinct parameter axes.")
    axes = {}
    for axis in raw:
        require(isinstance(axis,dict) and set(axis)=={"key","values"}, "Each axis requires key and values.")
        key, vals = axis["key"],axis["values"]
        require(isinstance(key,str) and 1<=len(key)<=220 and key not in axes, "Axes need unique parameter keys.")
        require(isinstance(vals,list) and 1<=len(vals)<=32 and all(
            v is None or type(v) is str and 0<len(v)<=100 or grid_number(v)
            for v in vals), f"Invalid or nonfinite values for {key}.")
        require(len(set(vals))==len(vals),f"Duplicate grid value for {key}.")
        # 1 and 1.0 are the same experimental choice in this domain.
        vals = [int(x) if type(x) is float and x.is_integer() and abs(x)<=2**53 else x for x in vals]
        axes[key] = sorted(vals,key=canonical)
    count = math.prod(len(v) for v in axes.values())
    require(2<=count<=32,"The Cartesian grid must contain 2–32 distinct proposals.")
    out["axes"] = [{"key":key,"values":axes[key]} for key in sorted(axes)]
    return out


def plan_sweep(graph,settings,spec,market=None):
    require(isinstance(settings,dict),"Backtest settings must be an object.")
    spec = normalize_spec(spec)
    settings = normalized_settings(graph, settings, market)
    settings["period"] = "continuous"
    train_start, end = settings["start"], settings["end"]
    embargo, tests, count, reserve = (spec[x] for x in ("embargo_days","test_days","fold_count","confirmation_days"))
    require(day_count(train_start,end)>=7+embargo+count*tests+(embargo+reserve if reserve else 0),
            "Choose a longer window or shorter folds: formation needs at least 7 full UTC days before the first embargo.")
    def fold(index, start, stop, role):
        cutoff = date_offset(start,-embargo)
        return {"index":index,"fold_id":ident("graph-sweep-fold",role,train_start,cutoff,start,stop),
                "train_start":train_start,"train_end":cutoff,"test_start":start,"test_end":stop}
    confirmation = fold(count+1,date_offset(end,-reserve),end,"confirmation") if reserve else None
    test_end = confirmation["train_end"] if confirmation else end
    folds = [fold(i+1,date_offset(test_end,(i-count)*tests),date_offset(test_end,(i-count+1)*tests),"cv") for i in range(count)]
    proposals = []
    axes = spec["axes"]
    for values in itertools.product(*(a["values"] for a in axes)):
        params = dict(zip([a["key"] for a in axes],values,strict=True))
        candidate, configured = edited(graph,settings,params)
        normalized_settings(candidate,configured,market)
        for field in ("initial","trail"):
            if "setting."+field+"_mult" in params:
                require(configured.get(field+"_stop") is not None, f"Enable the {field} stop before sweeping its multiplier.")
        proposals.append({"proposal_id":ident("graph-sweep-proposal",graph,params,settings),
                          "parameters":params,"ordinal":len(proposals)})
    p = len(proposals)
    model = ("BTCUSDT USD-M, 1× long/short; completed five-minute signal enters at next open. Scheduled funding uses a five-minute mark-open proxy before boundary fills. Protective stops use the active level; intrabar exit time is bounded by the candle. No liquidation simulation."
             if is_perp(graph) else f"{spot_name(graph,market)} cash spot, long or cash; a completed graph label executes at the next open. No funding or liquidation. Optional fixed stop relative to entry; intrabar exit time is bounded by the candle.")
    plan = {"schema_version":1,"spec":spec,"settings":settings,"folds":folds,"confirmation":confirmation,
            "graph_hash_input":ident("graph-definition",graph),"proposals":proposals,"policy":{**POLICY,"execution":model,
            "turnover":"Gross fill notional (quantity × entry price plus quantity × exit price) divided by segment starting equity, in multiples."},
            "period_role":ROLE,
            "counts":{"proposals":p,"folds":count,"replays":2*p*count+(p+1 if reserve else 0),
                      "formation":p*count,"evaluation":p*count,"confirmation_max":p+1 if reserve else 0}}
    return {**plan,"plan_id":ident("graph-sweep-plan",plan)}


def current_pins(client,graph,market):
    import backtest_statistics
    h = client.call("/api/health").get("engine_sha256")
    require(isinstance(h,str) and len(h)==64,"Restart Quant Lab with the current release to fingerprint the running graph evaluator.")
    deps = [spot.__file__,*perp.REPLAY_SOURCES,
            Path(spot.__file__).with_name("native.py"),__file__,backtest_statistics.__file__]
    revision = market.get("revision")
    require(isinstance(revision,str) and revision, "Missing source tape revision.")
    require((graph.get("market_window") or {}).get("revision",revision)==revision,
            "The graph's pinned tape revision differs from the active archive.")
    if is_perp(graph):
        replay_hash = perp.implementation_hash(*perp.REPLAY_SOURCES)
        native_hash = None
    else:
        binary = Path(os.environ.get("REPLAY_BINARY",ROOT/"target/release"/("quant-replay.exe" if os.name=="nt" else "quant-replay")))
        replay_hash = perp.implementation_hash(spot.__file__,perp.__file__,binary)
        native_hash = file_hash(binary)
    source = market.get("source")
    pins = {"dataset_revision":revision,"graph_engine_sha256":h,"replay_sha256":replay_hash,
            "native_book_sha256":native_hash,"sweep_code_sha256":perp.implementation_hash(*deps),
            "instrument":"BINANCE:USD-M:BTCUSDT" if is_perp(graph) else spot.instrument_for(graph),"step_ms":market["step"]*1000,
            "market_source":source.get("name") if isinstance(source,dict) else source,
            "market_source_sha256":ident("graph-sweep-source",source)}
    if not is_perp(graph) and spot.dataset_id(graph) is not None:
        pins["market"] = spot.market_provenance(market)
    return pins


def pin_graph(client, graph, pins):
    checked = client.call("/api/validate", {"graph":graph})
    pins["graph_hash"] = checked["graph_hash"]
    if "market_bindings" in checked:
        pins["market_bindings"] = checked["market_bindings"]


def prepare_sweep(client,graph,settings,spec):
    market = market_for(client,graph)
    plan = plan_sweep(graph,settings,spec,market)
    pins = current_pins(client,graph,market)
    checked_graphs = {}
    for p in plan["proposals"]:
        g,s = edited(graph,plan["settings"],p["parameters"])
        key = ident("sweep-graph-input",g)
        if key not in checked_graphs:
            checked_graphs[key] = client.call("/api/validate",{"graph":g})
        checked = checked_graphs[key]
        nodes = {s[k] for k in ("signal","exit_signal","initial_stop","trail_stop") if s.get(k) is not None}
        perp.preview_selection(g,checked,nodes)
        p["graph_hash"] = checked["graph_hash"]
    pin_graph(client, graph, pins)
    plan["pins"] = pins
    plan.pop("plan_id")
    return {**plan,"plan_id":ident("graph-sweep-plan",plan)}


class RevisionChanged(ValueError):
    """A changed engine/tape invalidates the plan as a whole."""


def verify_trial(result, pins, graph_hash):
    keys = ("dataset_revision", "engine_sha256", "graph_hash", "instrument", "step_ms")
    expected = (pins["dataset_revision"], pins["replay_sha256"], graph_hash, pins["instrument"], pins["step_ms"])
    if (tuple(result[k] for k in keys) != expected or result.get("market") != pins.get("market")
            or ("market_bindings" in pins and result["graph"].get("market_bindings") != pins["market_bindings"])):
        raise RevisionChanged("A graph, tape or execution revision changed during replay. Review the search again.")


def net_days(result,start,end):
    first,stop = utc(start),utc(end)
    step = result["step_ms"]
    require(len(result["bars"])*step==stop-first and all(b[0]==first+i*step for i,b in enumerate(result["bars"])),
            "Replay has gaps or observations outside its pinned segment.")
    signals = result["signal_values"]
    require(len(signals)==len(result["bars"]) and any(x is not None for x in signals),
            "No usable signal observations in this segment.")
    missing_stops = sum(s["status"]=="unavailable_stop" for s in result["signals"])
    require(not missing_stops,f"{missing_stops} actionable entry signals have an unavailable initial stop.")
    require(all(s["decision_ms"]==s["bar_ms"]+step and first<=s["bar_ms"]<stop for s in result["signals"]),
            "Decision availability falls outside the closed-bar clock.")
    require(all(first<=t["source_bar_ms"] and t["source_bar_ms"]+step==t["decision_ms"] and
                t["decision_ms"]<=t["entry_ms"]<=t["exit_ms"]<=stop for t in result["trades"]),
            "Trade crossed a replay boundary or filled before its decision.")
    days = {}
    last = result["settings"]["initial_cash"]
    for i,(ms,value) in enumerate(result["equity"]):
        require(ms==first+DAY*(i+1) and value>0 and math.isfinite(value),"Missing/non-positive UTC daily equity.")
        days[date_offset(start,i)] = value/last-1
        last = value
    require(len(days)==day_count(start,end) and math.isclose(last,result["summary"]["final_equity"],rel_tol=1e-10),
            "Daily ledger does not reconcile to the complete UTC interval.")
    return days


def reconcile(result):
    trades, summary = result["trades"],result["summary"]
    require(len(trades)==summary["trade_count"] and all(t["side"] in ("long","short") for t in trades),
            "Closed trades differ from the ledger's trade count or side.")
    def equal(a,b):
        tol = max(1e-8, max(summary["initial_cash"],abs(a),abs(b))*1e-10)
        return math.isfinite(a) and math.isfinite(b) and abs(a-b)<=tol
    require(all(t["quantity"]>0 and t["entry_price"]>0 and t["exit_price"]>0 and
                equal(t["net"], t["gross"]-t["fees"]-t["slippage"]+t["funding"]) for t in trades),
            "A closed trade has invalid fill notional or unreconciled costs.")
    for key in ("gross","fees","slippage","funding"):
        require(equal(math.fsum(t[key] for t in trades),summary[key]),f"Closed trades do not reconcile {key}.")
    for side in ("long","short"):
        group = [t for t in trades if t["side"]==side]
        require(len(group)==summary[side+"_count"] and equal(math.fsum(t["net"] for t in group),summary[side+"_net"]),
                f"Closed {side} trades do not reconcile count and net P&L.")
    net = math.fsum(t["net"] for t in trades)
    require(equal(net,summary["net_pnl"]) and equal(net,summary["final_equity"]-summary["initial_cash"]) and
            equal(net,summary["net_return"]*summary["initial_cash"]),
            "Closed trade net P&L does not reconcile to the ending equity.")
    return math.fsum(t["quantity"]*(t["entry_price"]+t["exit_price"]) for t in trades)/summary["initial_cash"]


def selected_path(daily,selected,calendar):
    days = [(fid,pid,day) for fid,pid in selected.items() for day in calendar[fid]]
    returns = [daily.get(pid,{}).get(fid,{}).get(day) for fid,pid,day in days]
    observed = sum(v is not None for v in returns)
    path = {"state":"incomplete","expected_days":len(days),"days":observed,"net_return":None,"daily_max_drawdown":None}
    if observed==len(days) and observed:
        equity=peak=1.
        drawdown=0.
        for r in returns:
            equity*=1+r
            if not math.isfinite(equity) or equity<=0:
                return {**path,"reason":"Selected daily equity is outside the positive finite range."}
            peak=max(peak,equity)
            drawdown=min(drawdown,equity/peak-1)
        path.update(state="completed",net_return=equity-1,daily_max_drawdown=drawdown)
    return path


def run_sweep(client,graph,settings,spec,progress=None,expected_plan=None,on_selection=None,on_trial=None):
    import backtest_statistics
    plan = prepare_sweep(client,graph,settings,spec)
    if expected_plan is not None and canonical(plan)!=canonical(expected_plan):
        raise RevisionChanged("The frozen plan, graph, tape or engine changed. Validate and register a new sweep.")
    pins = plan["pins"]
    proposals = plan["proposals"]
    daily = {p["proposal_id"]:{} for p in proposals}
    rows, selections, fold_results, daily_returns = [], {}, [], []
    replay = perp.run_backtest if is_perp(graph) else spot.run_backtest
    prepared = {p["proposal_id"]:edited(graph,plan["settings"],p["parameters"]) for p in proposals}
    total = plan["counts"]["replays"]

    def trial(p,f,stage,formation):
        pid = p["proposal_id"]
        a,b = (f["train_start"],f["train_end"]) if formation else (f["test_start"],f["test_end"])
        row = {"fold_id":f["fold_id"],"proposal_id":pid,"stage":stage,"start":a,"end":b,
               "trial_id":ident("graph-sweep-trial",plan["plan_id"],f["fold_id"],pid,stage)}
        g,s = prepared[pid]
        days = {}
        try:
            r = replay(client,g,{**s,"start":a,"end":b})
            verify_trial(r, pins, p["graph_hash"])
            days = net_days(r,a,b)
            turnover = reconcile(r)
            m = {k:r["summary"][k] for k in ("initial_cash","final_equity","net_return","net_pnl","trade_count",
                 "long_count","short_count","long_net","short_net","fees","slippage","funding","gross","daily_max_drawdown","sortino","days")}
            m["missing_signal_bars"] = r["signal_values"].count(None)
            m["bars"] = len(r["bars"])
            m["turnover_on_starting_equity"] = turnover
            row.update(state="completed",metrics=m,evidence_sha256=trace_digest(r),daily_sha256=ident("graph-sweep-days",days))
            if r.get("native_ledger_sha256"):
                row["native_ledger_sha256"] = r["native_ledger_sha256"]
        except RevisionChanged:
            raise
        except (ValueError,APIError,OSError,RuntimeError) as exc:
            row.update(state="failed",metrics=None,error=str(exc)[:800])
            days = {}
        rows.append(row)
        if on_trial: on_trial(deepcopy(row))
        if progress: progress(len(rows),total)
        return row,days

    confirmation = None
    for f in [*plan["folds"],*([plan["confirmation"]] if plan["confirmation"] else [])]:
        final = f==plan["confirmation"]
        scores, receipts = [], []
        for p in proposals:
            row, _ = trial(p,f,"confirmation_formation" if final else "formation",True)
            m = row["metrics"]
            ok = m is not None and m["trade_count"]>0
            score = math.log(m["final_equity"]/m["initial_cash"])/m["days"] if ok else None
            scores.append({"proposal_id":p["proposal_id"],"ordinal":p["ordinal"],"score":score,"eligible":ok,
                           "reason":None if ok else row.get("error","No closed formation trades.")})
            receipts.append(ident("graph-sweep-formation-receipt",row))
        complete = all("error" not in r for r in rows[-len(proposals):])
        choices = sorted((s for s in scores if s["eligible"]),key=lambda s:(-s["score"],s["ordinal"]))
        picked = choices[0]["proposal_id"] if complete and choices else None
        record = {"fold_id":f["fold_id"],"selected_id":picked,"formation_scores":scores,"formation_receipts":receipts,
                  "cutoff":f["train_end"],"train_start":f["train_start"],"test_start":f["test_start"],"test_end":f["test_end"],
                  "step_ms":pins["step_ms"],"role":"confirmation" if final else "walk_forward",
                  "reason":None if picked else ("Incomplete formation family." if not complete else "No eligible formation candidate.")}
        record["selection_id"] = ident("graph-sweep-selection",plan["plan_id"],record)
        if on_selection: on_selection(deepcopy(record))
        record["state"] = "completed" if picked else "incomplete"
        if final:
            confirmation = {**record,"trial":None,"daily_returns":[]}
        else:
            selections[f["fold_id"]] = picked
            fold_results.append(record)
        for p in proposals:
            if final and p["proposal_id"]!=picked: continue
            row,days = trial(p,f,"confirmation_evaluation" if final else "evaluation",False)
            entries = [{"proposal_id":p["proposal_id"],"fold_id":f["fold_id"],"day":d,"return":v} for d,v in days.items()]
            if final:
                confirmation.update(trial=row,daily_returns=entries)
            else:
                daily[p["proposal_id"]][f["fold_id"]] = days
                daily_returns.extend(entries)
            if picked==p["proposal_id"] and row["state"]!="completed":
                (confirmation if final else record).update(state="incomplete",reason="Selected evaluation failed: "+row["error"])
    if plan["plan_id"] != prepare_sweep(client,graph,settings,spec)["plan_id"]:
        raise RevisionChanged("The frozen graph, tape or engine changed before publication.")
    dates = {f["fold_id"]:[date_offset(f["test_start"],i) for i in range(day_count(f["test_start"],f["test_end"]))] for f in plan["folds"]}
    stats = backtest_statistics.report(daily,selections,dates,{p["proposal_id"]:p["parameters"] for p in proposals})
    return {"schema_version":1,"plan":plan,"fold_results":fold_results,"trials":rows,"daily_returns":daily_returns,
            "confirmation":confirmation,"statistics":stats,"selected_path":selected_path(daily,selections,dates),
            "provenance":{**pins,"period_role":ROLE,"execution_model":plan["policy"]["execution"]},
            "counts":{"replay_attempts":len(rows),"completed_replays":sum(r["state"]=="completed" for r in rows),
                      "failed_replays":sum(r["state"]=="failed" for r in rows),
                      "skipped_replays":total-len(rows),"maximum_replays":total}}
