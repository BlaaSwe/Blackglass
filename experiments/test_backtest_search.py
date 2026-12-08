"""Parameter-space, budget, receipt and temporal isolation checks for adaptive search."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

import backtest_search as search
import backtest_sweep as grid
from intraday_market import DAY, utc
import test_backtest_sweep as fixtures


GRAPH = fixtures.GRAPH
SETTINGS = {**fixtures.SETTINGS, "end":"2024-06-05"}
SPEC = {**fixtures.SPEC, "search":{"method":"successive_halving", "seed":42, "budget":6},
        "axes":[{"key":"node.side.value", "range":{"start":1, "stop":7, "step":1}}]}


class Fixture(fixtures.Fixture):
    def call(self, path, body=None):
        if path == "/api/catalog":
            return [{"op":"const","params":[{"key":"value","min":-1e12,"max":1e12,"step":0.01}]}]
        return super().call(path,body)


class Space(TestCase):
    def test_seeded_sampling_is_prefix_stable_distinct_and_large(self):
        fixed = [15, 51, 74, 30, 25, 49, 38, 12]
        self.assertEqual(list(search.sample_indices(100, 8, 42)), fixed)
        self.assertEqual(list(search.sample_indices(100, 4, 42)), fixed[:4])
        for n in (2, 4, 255, 256, 10**12, search.MAX_SPACE):
            picks = list(search.sample_indices(n, 256, 42))
            self.assertEqual(len(set(picks)), min(n,256))
            self.assertTrue(all(0 <= i < n for i in picks))
        self.assertNotEqual(list(search.sample_indices(100, 8, 43)), fixed)

    def test_decimal_endpoints_canonical_order_large_lazy_space(self):
        extra = {"id":"b", "op":"const", "inputs":[], "params":{"value":0}}
        graph = {**GRAPH, "nodes":[*GRAPH["nodes"], extra]}
        a = {"key":"node.side.value", "range":{"start":-2.5, "stop":2.5, "step":0.1}}
        b = {"key":"node.b.value", "range":{"start":0, "stop":10**12, "step":1}}
        spec = {**SPEC, "axes":[a,b]}
        plan = search.plan_sweep(graph, SETTINGS, spec)
        self.assertEqual(plan["search"]["space_size"], 51*(10**12+1))
        self.assertEqual(plan["counts"]["proposals"], 6)
        self.assertEqual(plan, search.plan_sweep(graph, SETTINGS, {**spec, "axes":[b,a]}))
        self.assertEqual(search._decode(0, [a], [51])[a["key"]], -2.5)
        self.assertEqual(search._decode(50, [a], [51])[a["key"]], 2.5)
        self.assertEqual(search._decode(27, [a], [51])[a["key"]], 0.2)
        for p in plan["proposals"]:
            self.assertEqual(p["parameters"], search._decode(p["space_index"], [b,a], [10**12+1,51]))
        for values in ([3,1,2], [1.,2,3.]):
            self.assertEqual(search.normalize_spec({**SPEC, "axes":[{"key":a["key"],"values":values}]})[0]["axes"],
                             [{"key":a["key"], "values":[1,2,3]}])

    def test_invalid_budget_range_and_hidden_settings_rejected(self):
        for change in ({"seed":-1}, {"seed":2**32}, {"budget":1}, {"budget":2**53}, {"budget":True},
                       {"method":"pick_winner"}, {"promotion":"oos_growth"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                search.plan_sweep(GRAPH, SETTINGS, {**SPEC,"search":{**SPEC["search"],**change}})
        axes = [[{"key":"node.side.value", "range":{"start":1, "stop":3, "step":.3}}],
                [{"key":"node.side.value", "range":{"start":1, "stop":3, "step":0}}],
                [{"key":"node.side.value", "range":{"start":1, "stop":2, "step":1e-16}}],
                [{"key":"node.side.value", "values":[1,1.]}],
                [{"key":"node.side.value", "values":[1,False]}],
                [{"key":"setting.side", "values":["both", "oops", "short", "long"]}],
                [{"key":"setting.fee_bps", "values":[1,2]}],
                [{"key":"setting.initial_mult", "values":[1,2]}],
                [{"key":"node.side.value", "values":[2,1]}]*2]
        for changes in axes:
            with self.subTest(axes=changes), self.assertRaises(ValueError):
                search.plan_sweep(GRAPH, SETTINGS, {**SPEC, "axes":changes})
        with self.assertRaisesRegex(ValueError,"14 full formation"):
            search.plan_sweep(GRAPH, fixtures.SETTINGS, SPEC)

    def test_limit_is_replay_work_before_sampling_and_oversized_budget_is_harmless(self):
        axes = [{"key":"node.side.value", "range":{"start":1, "stop":2000, "step":1}}]
        spec = {**SPEC, "axes":axes, "confirmation_days":0, "search":{**SPEC["search"],"budget":1165}}
        plan = search.plan_sweep(GRAPH,SETTINGS,spec)
        self.assertEqual(plan["counts"]["proposals"],1165)
        self.assertEqual(plan["counts"]["replays"],3500)
        with patch.object(search,"sample_indices",side_effect=AssertionError("premature enumeration")):
            with self.assertRaisesRegex(ValueError, "3,502 replays.*1,165 sampled"):
                search.plan_sweep(GRAPH,SETTINGS,{**spec,"search":{**spec["search"],"budget":1166}})
        small = search.plan_sweep(GRAPH,SETTINGS,{**SPEC,"search":{**SPEC["search"],"budget":search.MAX_SPACE}})
        self.assertEqual(small["search"]["sampled"],7)

    def test_operator_bounds_cover_unsampled_values_and_integer_steps(self):
        graph = {**GRAPH, "nodes":[{"id":"side", "op":"ema", "params":{"window":12}}]}
        catalog = [{"op":"ema","params":[{"key":"window","min":1,"max":1441,"step":1}]}]
        for axis, error in (({"values":[1,2,3,2000]},"operator range"), ({"values":[1,2,2.1,3]},"whole numbers"),
                            ({"range":{"start":1,"stop":12,"step":0.5}},"whole numbers")):
            spec = {**SPEC,"axes":[{"key":"node.side.window",**axis}],"search":{**SPEC["search"],"budget":2}}
            with self.subTest(axis=axis), self.assertRaisesRegex(ValueError,error):
                search.plan_sweep(graph,SETTINGS,spec,catalog=catalog)
        custom = "user.test.v1"
        defn = {"params":[{"key":"window","min":1,"max":3,"step":1}]}
        graph = {**graph,"nodes":[{**graph["nodes"][0],"op":custom}],"custom_nodes":{custom:defn}}
        valid = {**SPEC,"axes":[{"key":"node.side.window","range":{"start":1,"stop":3,"step":0.5}}]}
        self.assertEqual(search.plan_sweep(graph,SETTINGS,valid,catalog=catalog)["search"]["space_size"],5)
        invalid = {**valid,"axes":[{"key":"node.side.window","values":[1,2,3,4]}]}
        with self.assertRaisesRegex(ValueError,"operator range"): search.plan_sweep(graph,SETTINGS,invalid,catalog=catalog)


class Search(TestCase):
    def setUp(self):
        self.client = Fixture()
        self.events = []
        self.plan = search.prepare_sweep(self.client, GRAPH, SETTINGS, SPEC)
        self.zero = False
        self.bad = None
        self.change_revision = False
        self.rate = lambda day, value: .0001*value

    def replay(self, g, settings):
        start, end = settings["start"], settings["end"]
        value = g["nodes"][0]["params"]["value"]
        self.events.append(("replay", start, end, value))
        if self.bad == (start, end, value):
            raise ValueError("fixture interrupted")
        n = search.day_count(start,end)
        cash = float(settings["initial_cash"])
        equity = []
        for i in range(n):
            day = search.date_offset(start,i)
            cash *= 1 + (0. if self.zero else self.rate(day,value))
            equity.append([utc(day)+DAY, cash])
        net = cash-settings["initial_cash"]
        metrics = {k:0. for k in ("short_net","short_count","fees","slippage","funding","daily_max_drawdown","sortino")}
        metrics.update(initial_cash=settings["initial_cash"], final_equity=cash, net_pnl=net, net_return=cash/settings["initial_cash"]-1,
                       trade_count=int(not self.zero), long_count=int(not self.zero), long_net=net, gross=net, days=n)
        trades = [] if self.zero else [{"side":"long", "quantity":100,"entry_price":500, "exit_price":500+net/100,
                "source_bar_ms":utc(start), "decision_ms":utc(start)+fixtures.STEP, "entry_ms":utc(start)+fixtures.STEP,
                "exit_ms":utc(end), "gross":net, "net":net, "fees":0, "funding":0, "slippage":0}]
        return {"dataset_revision":"altered" if self.change_revision else self.client.revision, "graph_hash":grid.ident("fixture",g),
                "engine_sha256":self.plan["pins"]["replay_sha256"], "instrument":"BINANCE:USD-M:BTCUSDT", "step_ms":fixtures.STEP,
                "bars":[[t] for t in range(utc(start),utc(end),fixtures.STEP)], "signal_values":[value]*(288*n),
                "signals":[], "stops":[], "trades":trades, "equity":equity, "settings":settings, "summary":metrics}

    def run_search(self, spec=SPEC, graph=GRAPH, expected=None):
        with patch("search_replay.SearchReplay") as executor:
            executor.return_value.run.side_effect = self.replay
            executor.return_value.metrics = {}
            return search.run_sweep(self.client,graph,SETTINGS,spec,expected_plan=expected,
                                    on_trial=lambda r:self.events.append(("trial",r["stage"],r["proposal_id"])),
                                    on_selection=lambda r:self.events.append(("selection",r["selection_id"])))

    def test_winners_baseline_and_receipts_follow_declared_stages(self):
        report = self.run_search(expected=self.plan)
        plan = report["plan"]
        counts = plan["counts"]
        self.assertEqual((counts["screening"],counts["formation"],counts["evaluation"],counts["confirmation_max"]), (12,6,4,10))
        by_id = {p["proposal_id"]:p["parameters"]["node.side.value"] for p in plan["proposals"]}
        baseline = plan["search"]["baseline_id"]
        highest = sorted(by_id,key=by_id.get,reverse=True)
        for fold, trace in zip([*plan["folds"], plan["confirmation"]],report["search_trace"],strict=True):
            final = fold == plan["confirmation"]
            self.assertEqual(trace["promoted_ids"], highest[:3])
            self.assertEqual(trace["selected_id"], highest[0])
            expected = {highest[0]} if final else {highest[0],baseline}
            self.assertEqual(set(trace["evaluated_ids"]),expected)
            self.assertEqual(set(trace["oos_not_run_ids"]),set(by_id)-expected)
            self.assertLess(fold["screen_end"],fold["train_end"])
            self.assertLess(fold["train_end"],fold["test_start"])
            idx = self.events.index(("selection",trace["selection_id"]))
            self.assertEqual(self.events[idx+1][1:3], (fold["test_start"], fold["test_end"]))
        self.assertEqual(len(report["statistics"]["candidates"]),1)
        self.assertEqual(report["statistics"]["paired_difference"]["n"],10)
        self.assertEqual(report["statistics"]["method"]["family_size"],3)
        self.assertEqual(report["selected_path"]["expected_days"],10)
        self.assertEqual(report["confirmation"]["trial"]["proposal_id"],highest[0])
        self.assertEqual(self.run_search(),report)

    def test_future_changes_do_not_change_pretest_promotion_or_selection(self):
        a = self.run_search()
        first_test = self.plan["folds"][0]["test_start"]
        self.rate = lambda day, value: (-.001*value if day >= first_test else .0001*value)
        b = self.run_search()
        self.assertEqual(a["search_trace"][0]["promotion_id"], b["search_trace"][0]["promotion_id"])
        self.assertEqual(a["fold_results"][0], b["fold_results"][0])
        self.assertNotEqual(a["daily_returns"][0], b["daily_returns"][0])

    def test_new_full_history_can_reverse_screen_rank(self):
        fold = self.plan["folds"][0]
        self.rate = lambda day, value: .0001*value if day < fold["screen_end"] else -.0005*value
        trace = self.run_search()["search_trace"][0]
        self.assertEqual(trace["selected_id"],trace["promoted_ids"][-1])

    def test_failure_empty_family_and_no_test_substitution(self):
        fold = self.plan["folds"][0]
        self.bad = (fold["train_start"],fold["screen_end"],self.plan["proposals"][0]["parameters"]["node.side.value"])
        r = self.run_search()
        self.assertFalse(r["search_trace"][0]["promoted_ids"])
        self.assertIsNone(r["fold_results"][0]["selected_id"])
        self.assertEqual(r["statistics"]["paired_difference"]["status"],"incomplete")
        self.assertEqual(r["statistics"]["correlations"][0]["right_only"],5)
        self.bad = None
        clean = self.run_search()
        winner = clean["search_trace"][0]["selected_id"]
        value = next(p["parameters"]["node.side.value"] for p in self.plan["proposals"] if p["proposal_id"] == winner)
        self.bad = (fold["test_start"],fold["test_end"],value)
        failed = self.run_search()
        self.assertEqual(failed["fold_results"][0]["selected_id"],winner)
        self.assertEqual(failed["search_trace"][0]["failed_evaluation_ids"],[winner])
        self.assertIsNone(failed["selected_path"]["net_return"])
        self.bad = None
        self.zero = True
        empty = self.run_search()
        self.assertTrue(all(t["selected_id"] is None for t in empty["search_trace"]))
        self.assertIsNone(empty["confirmation"]["trial"])
        self.assertEqual(empty["statistics"]["candidates"][0]["mean_daily"],0.)

    def test_ties_seeding_and_cutoff_rejections(self):
        self.rate = lambda day, value: .001
        first = self.run_search()
        self.client.revision = "a"*64
        second = self.run_search(graph={**GRAPH,"market_window":{"revision":self.client.revision}})
        for report in (first,second):
            baseline = report["plan"]["search"]["baseline_id"]
            self.assertTrue(all(t["selected_id"]==baseline for t in report["search_trace"]))
            self.assertTrue(all(t["evaluated_ids"]==[baseline] for t in report["search_trace"]))
        self.assertEqual([p["space_index"] for p in first["plan"]["proposals"]],[p["space_index"] for p in second["plan"]["proposals"]])
        with self.assertRaisesRegex(grid.RevisionChanged, "frozen plan"):
            self.run_search(expected=self.plan)
        self.change_revision = True
        with self.assertRaisesRegex(grid.RevisionChanged, "revision changed"):
            self.run_search()
        self.client.leaking = self.plan["proposals"][0]["parameters"]["node.side.value"]
        with self.assertRaisesRegex(ValueError, "future candles"):
            search.prepare_sweep(self.client,GRAPH,SETTINGS,SPEC)
