"""Native research replay of the upstream signed close-to-close log-return model."""
import math
from pathlib import Path
import sys

from backtest_workspace import implementation_hash, verify_graph
from intraday_market import DAY, utc
from intraday_replay import available_at_close, summarize

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from strategy_nodes.hawkes_reference import BASE, COMMIT, CSV_SHA256, DATASET

HOUR = 3600000
SETTINGS = {"signal":"position","side":"both","session":"always","period":"continuous",
            "start":"2018-01-01","end":"2023-01-01","initial_cash":10000.,"fee_bps":0.,
            "slippage_bps":0.,"stop_pct":None}


def replay(bars, side, cash):
    # Index i's exposure earns the move from close i to close i+1. The
    # last close has no next return, and an open trade is not force-closed.
    wealth = cash
    log_returns, equity, trades, signals = [], [], [], []
    held = None
    prev = 0
    for i, (bar, state) in enumerate(zip(bars, side, strict=True)):
        stamp, _, _, _, price, _ = bar
        time = stamp + HOUR
        if state != prev:
            if held is not None:
                entry_ms, entry_price, initial, ident = held
                trade_return = prev * (price-entry_price)/entry_price
                trades.append({"id":ident,"side":"long" if prev > 0 else "short",
                    "decision_ms":entry_ms,"source_bar_ms":entry_ms-HOUR,"entry_ms":entry_ms,
                    "exit_ms":time,"exit_bar_ms":stamp,"exit_time_exact":True,
                    "entry_price":entry_price,"exit_price":price,"entry_reference":entry_price,
                    "exit_reference":price,"initial_stop":None,"exit_stop":None,
                    "quantity":initial/entry_price,"hold_minutes":(time-entry_ms)/60000,
                    "reason":"signal flat" if not state else "signal reversal",
                    "gross":wealth-initial,"net":wealth-initial,"equity_after":wealth,
                    "fees":0.,"slippage":0.,"funding":0.,"reference_trade_return":trade_return})
                held = None
            if state:
                held = (time,price,wealth,f"t{time}")
            signals.append({"bar_ms":stamp,"decision_ms":time,"price":price,"label":state,
                            "side":"long" if state>0 else "short" if state<0 else "flat",
                            "status":"entered" if state else "exited","trade_id":held[3] if held else None})
            prev = state
        if time % DAY == 0:
            equity.append([time, wealth])
        if i+1 < len(bars):
            r = state*(math.log(bars[i+1][4])-math.log(price))
            log_returns.append(r)
            wealth *= math.exp(r)
    if not equity or equity[-1][0] != bars[-1][0]+HOUR:
        equity.append([bars[-1][0]+HOUR,wealth])
    stats = summarize([[level/cash for _,level in equity]])
    stats.pop("trades")
    losses=-sum(min(0,r) for r in log_returns)
    stats.update(initial_cash=cash, final_equity=wealth, net_pnl=wealth-cash,
                 profit_factor=sum(max(0,r) for r in log_returns)/losses if losses else None,
                 cumulative_log_return=sum(log_returns), exposure=sum(bool(x) for x in side)/(len(side)+1),
                 fees=0.,slippage=0.,funding=0.,gross=wealth-cash, open_at_end=bool(held),
                 trade_count=len(trades),win_count=sum(t["reference_trade_return"]>0 for t in trades))
    for label in ("long","short"):
        cohort = [t for t in trades if t["side"]==label]
        stats[label+"_count"]=len(cohort)
        stats[label+"_net"]=sum(t["net"] for t in cohort)
        stats[label+"_win_rate"]=sum(t["reference_trade_return"]>0 for t in cohort)/len(cohort) if cohort else None
        stats[label+"_mean_trade_return"]=sum(t["reference_trade_return"] for t in cohort)/len(cohort) if cohort else None
    return stats, equity, trades, signals


def run_backtest(client, graph, request):
    if graph.get("dataset_id") != DATASET or not isinstance(request,dict) or request.keys()-SETTINGS.keys():
        raise ValueError("Invalid Hawkes reference backtest settings")
    settings = {**SETTINGS, **request}
    for key in SETTINGS.keys()-{"signal","initial_cash"}:
        if settings[key] != SETTINGS[key]:
            raise ValueError("The GitHub reference uses the full pinned period, both directions, and no stops or costs.")
    cash=settings["initial_cash"]
    if type(cash) not in (int,float) or not math.isfinite(cash) or not 1<=cash<=1e9:
        raise ValueError("Starting cash must be between 1 and 1 billion")
    check=client.call("/api/validate",{"graph":graph})
    signal=settings["signal"]
    if not any(o["node"]==signal and available_at_close(o) for o in check["outputs"]):
        raise ValueError("Choose a causal signed position output")
    market=client.call(f"/api/datasets/{DATASET}")
    rev=graph.get("market_window",{}).get("revision")
    if rev!=market["revision"]:
        raise ValueError("Reference graph must pin the upstream tape revision")
    slim={**graph,"outputs":[o for o in graph["outputs"] if o["node"]==signal]}
    preview=client.call("/api/preview",{"graph":slim,"response_format":"compact","expected_dataset_revision":rev})
    grid=preview["market"]
    output,=preview["outputs"]
    if grid["count"]!=43824 or grid["start"]*1000!=utc(settings["start"])+HOUR or grid["step"]*1000!=HOUR:
        raise ValueError("Reference graph did not use the full hourly tape")
    if (not available_at_close(output) or output["node"]!=signal or len(output["scores"])!=43824
        or any(x not in (-1,0,1) for x in output["scores"])):
        raise ValueError("Reference requires exact long (+1), flat (0) or short (-1) each hour")
    # Keep the original empty first row for graph warm-up; do not chart it.
    if output["scores"][0]!=0:
        raise ValueError("The first reference candle has no price and must be flat")
    cols=grid["columns"]
    bars=[[utc(settings["start"])+i*HOUR,o,h,l,c,v] for i,(o,h,l,c,v) in enumerate(zip(
        *(cols[k] for k in ("open","high","low","close","volume")),strict=True)) if i]
    if any(v is None for b in bars for v in b[1:]):
        raise ValueError("Unexpected missing candle in the observed reference tape")
    # Full API validation pins every embedded formula. The slim preview only
    # changes the requested output list.
    graph_hash, portable=verify_graph(client,graph,check,preview)
    side=output["scores"][1:]
    summary,equity,trades,signals=replay(bars,side,cash)
    return {"schema_version":1,"instrument":"BTCUSDT:GITHUB-REFERENCE","step_ms":HOUR,
            "execution_model":"github_signed_close_log_returns",
            "market_source":market["source"],"dataset_revision":rev,"graph":portable,
            "graph_hash":graph_hash,"engine_sha256":implementation_hash(__file__),
            "upstream":{"commit":COMMIT,"csv_sha256":CSV_SHA256,"code":BASE+"hawkes.py"},
            "settings":settings,"summary":summary,
            "folds":[{"start":settings["start"],"end":settings["end"],"initial_cash":cash,
                      "final_equity":summary["final_equity"],"trade_count":len(trades)}],
            "bars":bars,"equity":equity,"trades":trades,"signals":signals,"stops":[],
            "signal_values":side,"signal_unit":"side","signal_band":0.,"price_series":[]}
