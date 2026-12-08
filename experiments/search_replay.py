"""Job-scoped read-only inputs for repeated Graph Studio replays."""
from collections import OrderedDict
from copy import deepcopy
from datetime import date, timedelta
import hashlib
import json

import backtest_spot as spot
import backtest_workspace as perp
from backtest_sweep import RevisionChanged, is_perp
from intraday_replay import available_at_close


class SearchReplay:
    """Keep immutable market inputs and exact-window, causal graph scores. Every book starts flat."""

    SCORE_LIMIT = 500_000

    def __init__(self, client, expected_pins=None):
        self.client = client
        self.expected_pins = expected_pins or {}
        self.revision = None
        self.bars = ()
        self.volume = ()
        self.funding_months = {}
        self.previews = OrderedDict()
        self.score_count = 0
        self.engine_hash = perp.implementation_hash(*perp.REPLAY_SOURCES)
        self.metrics = dict(tape_loads=0, funding_months_loaded=0, graph_previews=0, preview_hits=0,
                            peak_cached_scores=0, perpetual_books=0, spot_books=0)

    def _check_engine(self):
        expected = self.expected_pins.get("graph_engine_sha256")
        if expected and self.client.call("/api/health")["engine_sha256"] != expected:
            raise RevisionChanged("The graph evaluator changed. Revalidate the search.")

    def _market(self, graph):
        revision = self.client.call("/api/datasets/btc-5m-noise-v1")["revision"]
        pinned = (graph.get("market_window") or {}).get("revision")
        if any(value is not None and value != revision for value in (pinned, self.revision, self.expected_pins.get("dataset_revision"))):
            raise RevisionChanged("The graph, server and local execution tape must use the same pinned revision.")
        if self.revision is not None:
            return
        raw = (perp.CACHE/"tape.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != revision:
            raise RevisionChanged("The server and local execution tape must use the same pinned revision.")
        tape = json.loads(raw)
        if tape["step"] * 1000 != perp.STEP or {s["url"]:s["sha256"] for s in tape["source"]["sources"]} != perp.PINS:
            raise ValueError("The five-minute tape requires the verified USD-M archive revisions.")
        cols = tape["columns"]
        first_open = tape["start"]*1000 - perp.STEP
        self.bars = tuple(perp.Bar(first_open+i*perp.STEP, *ohlc) for i, ohlc in enumerate(
            zip(*(cols[k] for k in ("open","high","low","close")), strict=True)))
        self.volume = tuple(cols["volume"])
        if not self.bars or len(self.bars) != len(self.volume):
            raise ValueError("Invalid execution tape length.")
        self.revision = revision
        self.metrics["tape_loads"] += 1

    def _funding(self, first, end):
        funding, offsets = {}, []
        for month in perp.MONTHS:
            if first[:7] <= month and month+"-01" < end:
                if month not in self.funding_months:
                    begin = date.fromisoformat(month+"-01")
                    after = (begin+timedelta(days=32)).replace(day=1)
                    self.funding_months[month] = perp.settlements(begin.isoformat(), after.isoformat())
                    self.metrics["funding_months_loaded"] += 1
                rates, offset = self.funding_months[month]
                funding.update(rates)
                offsets.append(offset)
        return funding, max(offsets)

    def _preview(self, graph, settings, start, end):
        selected = {settings[k] for k in ("signal","initial_stop","trail_stop")} - {None}
        # Re-resolve custom definitions even on hits. validate hashes the fully pinned graph.
        checked = self.client.call("/api/validate", {"graph":graph})
        slim, price = perp.preview_selection(graph, checked, selected)
        nodes = tuple(o["node"] for o in slim["outputs"])
        key = (self.revision, checked["graph_hash"], nodes, start, end)
        if key in self.previews:
            self.previews.move_to_end(key)
            self.metrics["preview_hits"] += 1
            scores, custom_nodes = self.previews[key]
            portable = {**graph,"custom_nodes":deepcopy(custom_nodes)} if custom_nodes is not None else graph
        else:
            first, last = (start+perp.STEP)//1000, end//1000
            preview = self.client.call("/api/preview", {"graph":slim,"start":first,"end":last,
                "response_format":"compact","expected_dataset_revision":self.revision,
                "market_cache":{"dataset_revision":self.revision,"start":first,"end":last}})
            self.metrics["graph_previews"] += 1
            n = (end-start)//perp.STEP
            grid = preview["market"]
            if (preview["dataset_revision"] != self.revision or grid["count"] != n or grid["start"] != first
                    or grid["step"]*1000 != perp.STEP):
                raise ValueError("Graph preview and execution candles have different timestamps or revisions.")
            if any(not available_at_close(o) or len(o["scores"]) != n for o in preview["outputs"]):
                raise ValueError("Graph replay requires causal outputs on every expected candle.")
            scores = {o["node"]:tuple(o["scores"]) for o in preview["outputs"]}
            if set(scores) != set(nodes):
                raise ValueError("Missing selected graph output.")
            _, portable = perp.verify_graph(self.client, graph, checked, preview)
            self._check_engine()
            cells = n*len(scores)
            if cells <= self.SCORE_LIMIT:
                while self.previews and (self.score_count+cells > self.SCORE_LIMIT or len(self.previews) >= 64):
                    _, (old, _) = self.previews.popitem(last=False)
                    self.score_count -= sum(len(v) for v in old.values())
                self.previews[key] = (scores, deepcopy(portable.get("custom_nodes")))
                self.score_count += cells
                self.metrics["peak_cached_scores"] = max(self.score_count, self.metrics["peak_cached_scores"])
        return checked["graph_hash"], portable, scores, price

    def run(self, graph, settings):
        self._check_engine()
        if not is_perp(graph):
            self.metrics["spot_books"] += 1
            result = spot.run_backtest(self.client, graph, settings)
            self._check_engine()
            return result
        settings = perp.settings_for(graph, settings)
        if settings["period"] != "continuous" or settings.get("exit_signal") or settings.get("trail_mode") == "price":
            return perp.run_backtest(self.client, graph, settings)
        self._market(graph)
        first, end = settings["start"], settings["end"]
        start_ms, end_ms = perp.utc(first), perp.utc(end)
        lo, hi = ((t-self.bars[0].t)//perp.STEP for t in (start_ms, end_ms))
        if lo < 0 or hi > len(self.bars):
            raise ValueError("The execution tape does not cover the requested interval.")
        graph_hash, portable, scores, prices = self._preview(graph, settings, start_ms, end_ms)
        funding, offset = self._funding(first, end)
        bars = self.bars[lo:hi]
        signal = settings["signal"]
        variant = "ny-session" if settings["session"] == "ny" else "always-rolling"
        inputs = {variant.replace("-","_"):scores[signal]}
        for field in ("initial","trail"):
            node, mult = settings[field+"_stop"], settings[field+"_mult"]
            inputs[field+"_stop"] = [None if x is None else x*mult for x in scores[node]] if node else None
        trace = {"stops":[],"signals":[]}
        initial = settings["initial_cash"]
        self.metrics["perpetual_books"] += 1
        levels, trades = perp.simulate(bars, funding, 0, len(bars), variant,
            settings["fee_bps"]/10000, settings["slippage_bps"]/10000, inputs,
            initial_cash=initial, side_filter=settings["side"], enforce_session=True, trace=trace)
        summary = perp.summarize([[x/initial for x in levels]])
        summary.pop("trades")
        summary.update(initial_cash=initial, final_equity=levels[-1], net_pnl=levels[-1]-initial,
                       trade_count=len(trades), win_count=sum(t["net"] > 0 for t in trades))
        for name in ("gross","fees","slippage","funding"):
            summary[name] = sum(t[name] for t in trades)
        for side in ("long","short"):
            group = [t for t in trades if t["side"] == side]
            summary[side+"_count"] = len(group)
            summary[side+"_net"] = sum(t["net"] for t in group)
        return {"schema_version":1,"dataset_revision":self.revision,"graph_hash":graph_hash,"graph":portable,
                "engine_sha256":self.engine_hash,"instrument":"BINANCE:USD-M:BTCUSDT","settings":settings,
                "summary":summary,"step_ms":perp.STEP,"funding_max_timestamp_offset_ms":offset,
                "folds":[{"start":first,"end":end,"initial_cash":initial,"final_equity":levels[-1],"trade_count":len(trades)}],
                "bars":[[b.t,b.o,b.h,b.l,b.c,self.volume[i]] for i,b in enumerate(bars,lo)],
                "signal_values":list(scores[signal]),"signal_unit":next(o.get("unit","") for o in graph["outputs"] if o["node"]==signal),
                "price_series":[{"node":o["node"],"unit":o["unit"],"name":o.get("name",o["node"]),
                                 "values":list(scores[o["node"]])} for o in prices],
                "equity":[[start_ms+(i+1)*perp.DAY,x] for i,x in enumerate(levels)],"trades":trades,**trace}
