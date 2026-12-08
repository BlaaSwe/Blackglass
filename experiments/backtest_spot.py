"""Replay Graph Studio's causal labels through the native unlevered cash book."""
from datetime import date, datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile

from backtest_workspace import implementation_hash, preview_selection, verify_graph
from intraday_market import DAY, ROOT, utc
from native import replay_many
from intraday_replay import available_at_close, summarize


HOUR = 3_600_000
SPOT = "BINANCE:SPOT:BTCUSDT"
DEFAULT_DATASET = "btc-spot-1h"
OTHER_BUILTINS = {"btc-5m-noise-v1", "btc-5m-clock-v1", "btc-1h-hawkes-github-v1"}
PROVENANCE_FIELDS = ("id", "instrument", "venue", "base_currency", "quote_currency", "market_type",
                     "revision", "step", "start", "end", "rows", "observed", "missing", "parquet_sha256")


def day(ms):
    return datetime.fromtimestamp(ms/1000, timezone.utc).date().isoformat()


def dataset_id(graph):
    if not isinstance(graph, dict):
        raise ValueError("Choose a graph on a cash-spot tape.")
    if "dataset_id" not in graph or graph["dataset_id"] == DEFAULT_DATASET:
        return None
    key = graph["dataset_id"]
    if not isinstance(key, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", key) or key in OTHER_BUILTINS:
        raise ValueError("Choose a graph on a cash-spot tape.")
    return key


def instrument_for(graph):
    key = dataset_id(graph)
    return SPOT if key is None else f"LOCAL:SPOT:{key}"


def market_for(client, graph):
    key = dataset_id(graph)
    market = client.call("/api/dataset" if key is None else f"/api/datasets/{key}")
    if key is not None and (market.get("id") != key or market.get("market_type") != "spot" or market.get("step") not in (300, 3600)
            or any(field not in market for field in PROVENANCE_FIELDS)
            or not isinstance(market["revision"], str) or not re.fullmatch(r"[0-9a-f]{64}", market["revision"])
            or any(not isinstance(market[c], str) or not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,15}", market[c])
                   for c in ("base_currency", "quote_currency"))):
        raise ValueError("The selected market is not a verified registered cash-spot tape.")
    return market


def market_provenance(market):
    return {**{field:market[field] for field in PROVENANCE_FIELDS},
            "dataset_id":market["id"], "dataset_revision":market["revision"],
            "instrument":f"LOCAL:SPOT:{market['id']}", "display_instrument":market["instrument"]}


def settings_for(graph, request, market):
    dataset_id(graph)
    declared = [o for o in graph.get("outputs",[]) if isinstance(o,dict) and isinstance(o.get("node"),str)]
    if not declared:
        raise ValueError("Declare a graph output to use as the spot signal.")
    step = market.get("step", 3600) * 1000
    oldest = ((market["start"]*1000-step+DAY-1)//DAY)*DAY
    latest = market["end"]*1000//DAY*DAY
    exit_signal = request.get("exit_signal") if isinstance(request, dict) else None
    entry_outputs = [o for o in declared if o["node"] != exit_signal] or declared
    signal = next((o["node"] for o in entry_outputs if o.get("unit") == "side" or o["node"] == "side"),
                  entry_outputs[0]["node"])
    defaults = {"signal":signal,"session":"always","period":"continuous","side":"long",
                "start":day(max(oldest,latest-90*DAY)),"end":day(latest),
                "fee_bps":4.,"slippage_bps":2.,"initial_cash":10000.,"stop_pct":2.}
    fixed = {"session":"always","period":"continuous","side":"long","initial_stop":None,
             "trail_stop":None,"initial_mult":1,"trail_mult":1}
    if not isinstance(request, dict) or request.keys() - (defaults.keys() | fixed.keys() | {"exit_signal"}):
        raise ValueError("Unrecognized cash-spot setting.")
    if any(v != fixed[k] for k,v in request.items() if k in fixed):
        raise ValueError("Cash spot supports long/flat, continuous 24/7 execution and an optional percentage stop.")
    settings = {**defaults, **{k:v for k,v in request.items() if k in defaults}}
    if settings["signal"] not in [o["node"] for o in declared]:
        raise ValueError("Choose a declared graph output for the spot signal.")
    if exit_signal not in (None, ""):
        if not isinstance(exit_signal, str) or exit_signal not in [o["node"] for o in declared]:
            raise ValueError("Choose a declared graph output for the spot exit signal.")
        settings["exit_signal"] = exit_signal
    for k,low,high in (("initial_cash",1,1e9),("fee_bps",0,100),("slippage_bps",0,100)):
        v = settings[k]
        if type(v) not in (float,int) or not math.isfinite(v) or not low <= v <= high:
            raise ValueError(f"{k} must be a number from {low:g} through {high:g}.")
    stop = settings["stop_pct"]
    if stop == "":
        settings["stop_pct"] = None
    elif stop is not None and (type(stop) not in (float,int) or not 0 < stop < 100):
        raise ValueError("Stop loss must be a percentage above zero and below 100, or null to disable.")
    try:
        start, end = [date.fromisoformat(settings[k]) for k in ("start","end")]
        if start.isoformat() != settings["start"] or end.isoformat() != settings["end"]:
            raise ValueError
    except (ValueError,TypeError):
        raise ValueError("Use YYYY-MM-DD for both UTC dates.") from None
    if not day(oldest) <= settings["start"] < settings["end"] <= day(latest) or (end-start).days > 366:
        raise ValueError(f"Choose up to 366 full UTC days within {day(oldest)} through {day(latest)} (end exclusive).")
    return settings


def native_ledger(bars, labels, settings, binary, instrument=SPOT, step=HOUR):
    start = bars[0][0]
    tape = {"instrument":instrument,"step_ms":step,"start_ms":start,"end_ms":bars[-1][0]+step,
            "bars":[{"open_ms":t,"trade":[o,h,l,c],"mark":[o,h,l,c],"volume":v} for t,o,h,l,c,v in bars],
            "funding":[]}
    orders = [{"source_open_ms":b[0], "decision_ms":b[0]+step, "feature_max_available_ms":b[0]+step,
               "side":int(label == 1)} for b,label in zip(bars, labels, strict=True) if label is not None]
    profile = {"initial_equity":settings["initial_cash"],"fee_bps":settings["fee_bps"],
               "slippage_bps":settings["slippage_bps"],"stop_loss_pct":settings["stop_pct"],
               "maintenance_margin_rate":0.,"end_policy":"close_at_end"}
    case = {"replay_id":"spot","profile":profile,"orders":{"latency_ms":0,"decisions":orders}}
    with tempfile.TemporaryDirectory(prefix="quant-spot-book-") as directory:
        tape_path = Path(directory)/"tape.json"
        tape_path.write_text(json.dumps(tape,allow_nan=False,separators=(",",":")),encoding="utf-8")
        result = replay_many(binary,tape_path,[case],full=True)["spot"]
    if "error" in result:
        raise ValueError(result["error"])
    return result


def chart_ledger(bars, labels, settings, ledger, exit_labels=None, step=HOUR):
    trades, signals, stops = [], [], []
    fills_by_source, stop_at_open = {}, {}
    held = None
    for fill in ledger["fills"]:
        entry = fill["action"] == "entry"
        if entry:
            held = f't{fill["time_ms"]}'
        source = fill["decision_bar_open_ms"]
        if source is not None:
            fills_by_source[source] = ("entered" if entry else "exited",held)
        if not entry:
            if fill["reason"] == "stop_loss" and fill["phase"] == "open":
                stop_at_open[fill["time_ms"]] = held
            held = None
    for i, (row, snap) in enumerate(zip(bars,ledger["equity_curve"],strict=True)):
        label = labels[i]
        exit_label = None if exit_labels is None else exit_labels[i]
        if label is None and exit_label != 1:
            continue
        opened, issued = row[0], row[0]+step
        action, ident = fills_by_source.get(opened,(None,None))
        if action is None:
            if i == len(bars)-1:
                action = "period_end"
            elif issued in stop_at_open:
                action, ident = "stopped_at_open", stop_at_open[issued]
            elif exit_label == 1:
                action = "exit_requested_flat"
            elif label == 1:
                action = "position_open" if snap["side"] == 1 else "no_cash"
            elif exit_labels is not None:
                action = "no_order"
            else:
                action = "flat"
        signal = {"bar_ms":opened,"decision_ms":issued,"price":row[4],"label":label,
                  "side":"long" if label == 1 else "flat","status":action,"trade_id":ident}
        if exit_labels is not None:
            signal["exit_label"] = exit_label
        signals.append(signal)
    cash = settings["initial_cash"]
    for tx in ledger["trades"]:
        entry, exit_bar = tx["entry_time_ms"], tx["exit_bar_open_ms"]
        ident = f"t{entry}"
        stop = None if settings["stop_pct"] is None else tx["entry_price"]*(1-settings["stop_pct"]/100)
        if stop is not None:
            stops.extend([t,stop,ident] for t in range(entry, exit_bar+step, step))
        cash += tx["net_pnl"]
        end = tx["exit_latest_ms"]
        reason = {"stop_loss":"stop","decision_flat":"signal flat","end_of_tape":"period end"}[tx["exit_reason"]]
        trade = {"id":ident,"side":"long","decision_ms":tx["order_decision_ms"],
                 "source_bar_ms":tx["entry_decision_bar_open_ms"],"entry_ms":entry,
                 "exit_ms":end,"exit_bar_ms":exit_bar,"exit_time_exact":tx["exit_time_exact"],
                 "entry_price":tx["entry_price"],"exit_price":tx["exit_price"],
                 "entry_reference":tx["entry_reference"],"exit_reference":tx["exit_reference"],
                 "initial_stop":stop,"exit_stop":stop,"quantity":tx["quantity"],"hold_minutes":(end-entry)/60000,
                 "reason":reason,"gross":tx["gross_realized"],"fees":tx["fees"],"slippage":tx["slippage"],
                 "funding":0.,"net":tx["net_pnl"],"equity_after":cash}
        if exit_labels is not None and tx["exit_reason"] == "decision_flat":
            trade.update(reason="graph exit", exit_decision_ms=end, exit_source_bar_ms=end-step)
        trades.append(trade)
    equity = [[r["close_ms"],r["equity"]] for r in ledger["equity_curve"] if r["close_ms"]%DAY == 0]
    return trades, signals, stops, equity


def run_backtest(client, graph, settings):
    market = market_for(client, graph)
    registered = dataset_id(graph) is not None
    instrument = instrument_for(graph)
    quote = market["quote_currency"] if registered else "USDT"
    settings = settings_for(graph, settings, market)
    step = market["step"] * 1000
    if step not in (300_000, HOUR) or not registered and step != HOUR:
        raise ValueError("Expected a supported pinned spot candle grid.")
    revision = market["revision"]
    if (graph.get("market_window") or {}).get("revision",revision) != revision:
        raise ValueError("The graph's pinned spot revision differs from the selected tape.")
    checked = client.call("/api/validate", {"graph":graph})
    signal = settings["signal"]
    exit_signal = settings.get("exit_signal")
    selected = {signal} if exit_signal is None else {signal, exit_signal}
    slim, price = preview_selection(graph, checked, selected, quote=quote)
    opened, end = utc(settings["start"]), utc(settings["end"])
    preview = client.call("/api/preview", {"graph":slim,"start":(opened+step)//1000,"end":end//1000,
                                         "response_format":"compact","expected_dataset_revision":revision})
    grid = preview["market"]
    if (preview["dataset_revision"] != revision or grid["start"]*1000 != opened+step
            or grid["count"]*step != end-opened or grid["step"]*1000 != step):
        raise ValueError("Spot preview and requested UTC period differ in grid or revision.")
    if registered and any(market[field] != (preview.get("dataset") or {}).get(field) for field in PROVENANCE_FIELDS):
        raise ValueError("The registered market metadata changed during the backtest. Run it again.")
    graph_hash, portable_graph = verify_graph(client,graph,checked,preview)
    bars = []
    cols = grid["columns"]
    for i, row in enumerate(zip(*(cols[name] for name in ("open","high","low","close","volume")), strict=True)):
        stamp = opened+i*step
        if any(value is None for value in row):
            when = datetime.fromtimestamp(stamp/1000,timezone.utc).strftime("%Y-%m-%d %H:%M")
            raise ValueError(f"Spot OHLCV is missing at {when} UTC. Choose a continuous observed interval.")
        bars.append([stamp,*row])
    outputs = {o["node"]:o for o in preview["outputs"]}
    if (len(bars) != grid["count"] or outputs.keys() != {o["node"] for o in slim["outputs"]}
            or any(not available_at_close(o) or len(o["scores"]) != len(bars) for o in outputs.values())):
        raise ValueError("The spot execution clock and causal outputs must match.")
    labels = outputs[signal]["labels"]
    if len(labels) != len(bars) or any(x not in (-1,0,1,None) for x in labels):
        raise ValueError("Spot graph output has an unknown classification.")
    exit_labels = None
    order_labels = labels
    if exit_signal is not None:
        exit_labels = outputs[exit_signal]["labels"]
        if len(exit_labels) != len(bars) or any(x not in (-1,0,1,None) for x in exit_labels):
            raise ValueError("Spot exit graph classifications must match the execution clock.")
        order_labels = [0 if out == 1 else 1 if entry == 1 else None
                        for entry, out in zip(labels, exit_labels, strict=True)]
    binary = Path(os.environ.get("REPLAY_BINARY",ROOT/"target/release"/("quant-replay.exe" if os.name=="nt" else "quant-replay")))
    receipt = native_ledger(bars,order_labels,settings,binary,instrument,step)
    ledger = receipt["ledger"]
    trades, signals, stops, equity = chart_ledger(bars, labels, settings, ledger, exit_labels, step)
    native = ledger["summary"]
    cash = settings["initial_cash"]
    summary = summarize([[level/cash for _,level in equity]])
    summary.pop("trades")
    summary.update({k:native[k] for k in ("final_equity","net_pnl","fees","slippage","funding")})
    summary.update(initial_cash=cash, trade_count=len(trades),win_count=sum(t["net"]>0 for t in trades),
                   long_count=len(trades), short_count=0, long_net=native["net_pnl"],short_net=0.,
                   gross=native["gross_realized"],unavailable_signal_bars=labels.count(None))
    folds = [{"start":settings["start"],"end":settings["end"],"initial_cash":cash,
              "final_equity":native["final_equity"],"trade_count":len(trades)}]
    result = {"schema_version":1,"instrument":instrument,"step_ms":step,"dataset_revision":revision,"graph":portable_graph,
            "market_source":market.get("source"),"graph_hash":graph_hash,"settings":settings,"summary":summary,
            "engine_sha256":implementation_hash(__file__,Path(__file__).with_name("backtest_workspace.py"),binary),
            "native_ledger_sha256":receipt["ledger_sha256"],"folds":folds,"bars":bars,"equity":equity,
            "trades":trades,"signals":signals,"stops":stops,"signal_values":outputs[signal]["scores"],
            "signal_unit":next(o.get("unit","") for o in graph["outputs"] if o["node"]==signal),
            "signal_band":outputs[signal]["band"],
            "price_series":[{"node":o["node"],"unit":quote,"name":o.get("name",o["node"]),
                             "values":outputs[o["node"]]["scores"]} for o in price]}
    if registered:
        result["market"] = market_provenance(market)
    return result
