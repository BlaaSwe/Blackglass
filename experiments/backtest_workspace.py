"""Financial replay of a causal Graph Studio output on the pinned five-minute perpetual tape."""
from datetime import date, timedelta
import hashlib
import json
import math
from pathlib import Path
import sys

import intraday_market
import intraday_replay
from intraday_market import Bar, CACHE, DAY, FOLDS, MONTHS, PINS, STEP, archive, candles, funding_schedule, utc
from intraday_replay import Client, available_at_close, simulate, summarize


DEFAULTS = {"signal": "ny_session", "initial_stop": "initial_stop", "trail_stop": "trail_stop",
            "session": "ny", "side": "both", "period": "study", "start": "2024-04-02", "end": "2024-07-01",
            "initial_cash": 10000., "fee_bps": 4., "slippage_bps": 2., "initial_mult": 1., "trail_mult": 1.}


def settings_for(graph, request):
    clock = isinstance(graph, dict) and graph.get("dataset_id") == "btc-5m-clock-v1"
    if not isinstance(graph, dict) or graph.get("dataset_id") not in ("btc-5m-noise-v1","btc-5m-clock-v1"):
        raise ValueError("This execution profile requires a graph on the BTC 5m perpetual tape.")
    if not isinstance(request, dict) or request.keys() - (DEFAULTS.keys() | {"exit_signal", "trail_mode"}):
        raise ValueError("Unrecognized backtest setting.")
    declared = [o for o in graph.get("outputs", []) if isinstance(o, dict) and isinstance(o.get("node"), str)]
    outputs = {o["node"] for o in declared}
    if not outputs:
        raise ValueError("Declare at least one signed signal output.")
    defaults = {**DEFAULTS, "signal":"ny", "period":"continuous", "start":"2026-01-08", "end":"2026-04-01"} if clock else DEFAULTS
    settings = {**defaults, **request}
    if "signal" not in request and settings["signal"] not in outputs:
        settings["signal"] = next((o["node"] for o in declared if o.get("unit") == "side" or o["node"] == "side"),
                                  declared[0]["node"])
    for stop in ("initial_stop","trail_stop"):
        if stop not in request and stop not in outputs:
            settings[stop] = None
    for key in ("signal", "initial_stop", "trail_stop"):
        name = settings[key]
        if key != "signal" and name in (None, ""):
            settings[key] = None
        elif not isinstance(name, str) or name not in outputs:
            raise ValueError(f"Choose a declared graph output for {key}.")
    exit_signal = settings.pop("exit_signal", None)
    if exit_signal not in (None, ""):
        if not isinstance(exit_signal, str) or exit_signal not in outputs:
            raise ValueError("Choose a declared graph output for exit_signal.")
        settings["exit_signal"] = exit_signal
    trail_mode = settings.pop("trail_mode", "distance")
    if trail_mode not in ("distance", "price"):
        raise ValueError("Choose distance or price for the trailing stop.")
    for key, choices in (("session", ("ny","always")), ("period", ("study","continuous")),
                         ("side", ("both","long","short"))):
        if settings[key] not in choices:
            raise ValueError(f"Choose {', '.join(choices)} for {key}.")
    for key, low, high in (("initial_cash",1,1e9), ("fee_bps",0,100), ("slippage_bps",0,100),
                           ("initial_mult",.01,100), ("trail_mult",.01,100)):
        v = settings[key]
        if type(v) not in (int,float) or not math.isfinite(v) or not low <= v <= high:
            raise ValueError(f"{key} must be a number from {low:g} through {high:g}.")
    if trail_mode == "price" and settings["trail_stop"] is not None:
        settings.update(trail_mode="price", trail_mult=1.)
    for key in ("start","end"):
        try:
            if date.fromisoformat(settings[key]).isoformat() != settings[key]:
                raise ValueError
        except (ValueError,TypeError):
            raise ValueError(f"Use YYYY-MM-DD for the UTC {key} date.") from None
    start, end = ("2024-01-01","2026-11-01") if clock else ("2024-02-01","2024-07-01")
    if not start <= settings["start"] < settings["end"] <= end:
        raise ValueError(f"Choose an ordered UTC interval within {start} through {end} (end exclusive).")
    if clock and (settings["period"]!="continuous" or settings["session"]!="ny"):
        raise ValueError("The clock study uses continuous dates and New York exits.")
    return settings


def periods(settings):
    first, last = settings["start"], settings["end"]
    if settings["period"] == "continuous":
        return [(first, last)]
    spans = [(max(a,first),min(b,last)) for a,b in FOLDS if a < last and b > first]
    if not spans:
        raise ValueError("These dates contain no study fold. Choose Continuous or use April–June development dates.")
    return spans


def settlements(first, end):
    marks, rates = [], []
    for month in MONTHS:
        if first[:7] <= month and month+"-01" < end:
            marks.extend(archive("mark", month, False)[1])
            rates.extend(archive("funding", month, False)[1])
    return funding_schedule(candles(marks), rates)


def preview_selection(graph, checked, needed, quote="USDT"):
    descriptors = {row["node"]: row for row in checked["outputs"]}
    if needed - descriptors.keys():
        raise ValueError("Selected output is missing from this graph.")
    for node in needed:
        if not available_at_close(descriptors[node]):
            raise ValueError(f"Output {node} needs future candles at decision time. Choose a causal signal or stop.")
    price = [o for o in graph["outputs"] if o.get("unit") == quote
             and available_at_close(descriptors[o["node"]])][:4]
    shown = needed | {o["node"] for o in price}
    return {**graph, "outputs":[o for o in graph["outputs"] if o["node"] in shown]}, price


def verify_graph(client, graph, checked, preview):
    used = preview["graph"]
    for key in ("market_bindings", "market_window"):
        if key in checked and checked[key] != used.get(key):
            raise ValueError("A pinned market changed during the backtest. Run it again.")
    portable = {**graph, **{key:used[key] for key in ("custom_nodes", "market_bindings", "market_window") if key in used}}
    full_hash = (client.call("/api/validate", {"graph":portable})["graph_hash"]
                 if portable != graph else checked["graph_hash"])
    if full_hash != checked["graph_hash"]:
        raise ValueError("A graph definition changed during the backtest. Run it again.")
    return full_hash, portable


def implementation_hash(*paths):
    digest = hashlib.sha256()
    for path in paths:
        with Path(path).open("rb") as source:
            digest.update(hashlib.file_digest(source,"sha256").digest())
    return digest.hexdigest()


REPLAY_SOURCES = (__file__, intraday_market.__file__, intraday_replay.__file__)


def run_backtest(client, graph, settings):
    settings = settings_for(graph, settings)
    spans = periods(settings)
    selected = {settings.get(k) for k in ("signal","initial_stop","trail_stop","exit_signal")} - {None}
    checked = client.call("/api/validate", {"graph":graph})
    slim, price = preview_selection(graph, checked, selected)
    dataset=graph["dataset_id"]
    clock=dataset=="btc-5m-clock-v1"
    market = client.call("/api/datasets/"+dataset)
    if clock:
        import intraday_clock_market as clock_market
        TAPE = clock_market.TAPE
        raw=TAPE.read_bytes()
    else:
        raw=(CACHE/"tape.json").read_bytes()
    revision = hashlib.sha256(raw).hexdigest()
    graph_revision = (graph.get("market_window") or {}).get("revision")
    if market["revision"] != revision or (graph_revision is not None and graph_revision != revision):
        raise ValueError("The graph, server and local execution tape must use the same pinned revision.")
    tape = json.loads(raw)
    pins = ({x["url"]:x["sha256"] for x in json.loads(TAPE.with_name("sources.json").read_text(encoding="utf-8-sig")) if x["kind"]=="trade"} if clock else PINS)
    if tape["step"] * 1000 != STEP or {item["url"]:item["sha256"] for item in tape["source"]["sources"]} != pins:
        raise ValueError("The five-minute tape requires the verified USD-M archive revisions.")
    start, end = utc(spans[0][0]), utc(spans[-1][1])
    first = start//1000 + STEP//1000
    stop = end//1000
    preview = client.call("/api/preview", {"graph":slim, "start":first, "end":stop, "response_format":"compact",
        "expected_dataset_revision":revision, "market_cache":{"dataset_revision":revision,"start":first,"end":stop}})
    n = (end-start)//STEP
    if (preview["dataset_revision"] != revision or preview["market"]["count"] != n
            or preview["market"]["start"] != first or preview["market"]["step"] * 1000 != STEP):
        raise ValueError("Graph preview and execution candles have different timestamps or revisions.")
    descriptors = {o["node"]:o for o in preview["outputs"]}
    outputs = {node: output["scores"] for node, output in descriptors.items()}
    if set(outputs) != {o["node"] for o in slim["outputs"]} or any(len(o["scores"]) != n or not available_at_close(o) for o in preview["outputs"]):
        raise ValueError("Graph replay requires causal outputs on every expected candle.")
    # Pin all custom definitions actually evaluated by the preview.
    full_hash, portable_graph = verify_graph(client, graph, checked, preview)
    cols = tape["columns"]
    offset = (first-tape["start"])//tape["step"]
    if offset < 0 or offset+n > len(cols["close"]):
        raise ValueError("The execution tape does not cover the requested interval.")
    bars = [Bar(start+i*STEP, cols["open"][j], cols["high"][j], cols["low"][j], cols["close"][j])
            for i,j in enumerate(range(offset,offset+n))]
    if clock:
        rows,_=clock_market.archives(("mark","funding"),spans[0][0][:7],(date.fromisoformat(spans[-1][1])-timedelta(days=1)).isoformat()[:7])
        funding,funding_offset=funding_schedule(candles(rows["mark"]),rows["funding"])
    else:
        funding, funding_offset = settlements(spans[0][0], spans[-1][1])
    variant = "ny-session" if settings["session"] == "ny" else "always-rolling"
    graph_outputs = {variant.replace("-","_"):outputs[settings["signal"]]}
    if exit_node := settings.get("exit_signal"):
        labels = descriptors[exit_node]["labels"]
        if len(labels) != n or any(v not in (-1, 0, 1, None) for v in labels):
            raise ValueError("The graph exit output must classify each replay bar.")
        graph_outputs["exit_signal"] = labels
    for key, multiplier in (("initial_stop","initial_mult"),("trail_stop","trail_mult")):
        node = settings[key]
        graph_outputs[key] = ([None if v is None else v*settings[multiplier] for v in outputs[node]]
                              if node else None)
    trace = {"stops":[],"signals":[]}
    equity, trades, folded, chart_bars = [], [], [], []
    signal_values = []
    prices = [{**{k:o[k] for k in ("node","unit")}, "name":o.get("name",o["node"]), "values":[]} for o in price]
    cash = settings["initial_cash"]
    for start_date, end_date in spans:
        lo, hi = ((utc(d)-start)//STEP for d in (start_date,end_date))
        daily, closed = simulate(bars, funding, lo, hi, variant, settings["fee_bps"]/10000,
                                 settings["slippage_bps"]/10000, graph_outputs,
                                 initial_cash=cash, side_filter=settings["side"], enforce_session=True, trace=trace,
                                 trail_mode=settings.get("trail_mode", "distance"))
        folded.append({"start":start_date,"end":end_date,"initial_cash":cash,"final_equity":daily[-1],
                       "trade_count":len(closed)})
        cash = daily[-1]
        trades.extend(closed)
        equity.extend([utc(start_date)+(d+1)*DAY, level] for d,level in enumerate(daily))
        chart_bars.extend([b.t,b.o,b.h,b.l,b.c,cols["volume"][offset+i]] for i,b in enumerate(bars[lo:hi],lo))
        signal_values.extend(outputs[settings["signal"]][lo:hi])
        for series in prices:
            series["values"].extend(outputs[series["node"]][lo:hi])
    initial_cash = settings["initial_cash"]
    summary = summarize([[level/initial_cash for _,level in equity]])
    summary.pop("trades")
    summary.update(initial_cash=initial_cash, final_equity=cash, net_pnl=cash-initial_cash,
                   trade_count=len(trades), win_count=sum(t["net"] > 0 for t in trades))
    for key in ("gross","fees","slippage","funding"):
        summary[key] = sum(t[key] for t in trades)
    for side in ("long","short"):
        cohort = [t for t in trades if t["side"] == side]
        summary[side+"_count"] = len(cohort)
        summary[side+"_net"] = sum(t["net"] for t in cohort)
    return {"schema_version":1,"dataset_revision":revision,"graph_hash":full_hash,"graph":portable_graph,
            "engine_sha256":implementation_hash(*REPLAY_SOURCES, *([clock_market.__file__] if clock else [])),
            "instrument":"BINANCE:USD-M:BTCUSDT","settings":settings,"summary":summary,"folds":folded,
            "step_ms":STEP,"signal_values":signal_values,"price_series":prices,
            "signal_unit":next(o.get("unit","") for o in graph["outputs"] if o["node"] == settings["signal"]),
            "funding_max_timestamp_offset_ms":funding_offset,"bars":chart_bars,"equity":equity,
            "trades":trades,**trace}


if __name__ == "__main__":
    try:
        body = json.load(sys.stdin)
        result = run_backtest(Client(sys.argv[1]), body["graph"], body["settings"])
        print(json.dumps(result, separators=(",",":"), allow_nan=False))
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
        print(json.dumps({"error":str(error)}))
        sys.exit(1)
