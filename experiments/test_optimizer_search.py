"""Fold-local optimizer accounting, cutoff and receipt tests."""
from unittest import TestCase
from unittest.mock import patch

import backtest_sweep as grid
import optimizer_search as engine
from test_backtest_search import Fixture, GRAPH, SETTINGS, SPEC


def spec_for(method, training):
    return {**SPEC, "axes":[{"key":"node.side.value","range":{"start":1,"stop":40,"step":1}}],
            "search":{"method":method,"training":training,"budget":14,"seed":42}}


class OptimizerEngine(TestCase):
    def setUp(self):
        self.client = Fixture()
        self.events = []
        self.rate = lambda start, end, value: (value-19) / 10000.
        self.no_trade = False
        self.fail_trial = None

    def simulate(self, replay, plan, candidate, inputs, fold, stage, start, end):
        value = inputs[0]["nodes"][0]["params"]["value"]
        pid = candidate["proposal_id"]
        self.events.append(("replay",fold["fold_id"],stage))
        row = {"trial_id":grid.ident("fixture-trial",fold["fold_id"],pid,stage),"fold_id":fold["fold_id"],
               "stage":stage,"proposal_id":pid,"start":start,"end":end,"state":"completed"}
        if self.fail_trial == (stage,value):
            return {**row,"state":"failed","error":"fixture replay failed","metrics":None}, {}
        n = grid.day_count(start,end)
        gain = self.rate(start,end,value)
        row["metrics"] = {"trade_count":int(not self.no_trade),"days":n,"initial_cash":100.,"final_equity":100.*(1+gain)**n}
        return row,{grid.date_offset(start,i):gain for i in range(n)}

    def run_search(self, spec):
        self.events = []
        with patch.object(engine.screening,"_trial",side_effect=self.simulate):
            return engine.run_sweep(self.client,GRAPH,SETTINGS,spec,
                       on_selection=lambda r:self.events.append(("seal",r["fold_id"],r["proposal_history_id"])))

    def test_six_modes_share_start_but_freeze_distinct_plans(self):
        plan_ids, prefixes = set(),set()
        for method in ("random","ga","tpe"):
            for training in ("screening","full"):
                with self.subTest(method=method,training=training):
                    spec = spec_for(method,training)
                    result = self.run_search(spec)
                    self.assertEqual(self.run_search(spec),result)
                    plan = result["plan"]
                    plan_ids.add(plan["plan_id"])
                    periods = [*plan["folds"],plan["confirmation"]]
                    catalog = {p["proposal_id"]:p for p in result["proposals"]}
                    self.assertEqual(len(plan["proposals"]),14 if method == "random" else 8)
                    for fold, trace in zip(periods,result["search_trace"],strict=True):
                        asks = trace["asks"]
                        prefixes.add(tuple(q["space_index"] for q in asks[:8]))
                        self.assertEqual([q["ordinal"] for q in asks],list(range(14)))
                        self.assertEqual(len({q["space_index"] for q in asks}),14)
                        self.assertEqual([q["proposal_id"] for q in asks],trace["proposed_ids"])
                        self.assertEqual(len(trace["screened_ids"]),14 if training == "screening" else 0)
                        self.assertEqual(len(trace["promoted_ids"]),7 if training == "screening" else 0)
                        fid = fold["fold_id"]
                        first = next(i for i,e in enumerate(self.events) if e[1]==fid and e[2].endswith("evaluation"))
                        self.assertEqual(self.events[first-1],("seal",fid,trace["proposal_history_id"]))
                        final = fold == plan["confirmation"]
                        expected = {trace["selected_id"]} if final else {trace["selected_id"],plan["search"]["baseline_id"]}
                        self.assertEqual(set(trace["evaluated_ids"]),expected)
                        full = [r for r in result["trials"] if r["fold_id"]==fid and r["stage"].endswith("formation")]
                        self.assertEqual(len(full),7 if training == "screening" else 14)
                        self.assertEqual(catalog[trace["selected_id"]]["parameters"]["node.side.value"],
                                         max(catalog[r["proposal_id"]]["parameters"]["node.side.value"] for r in full))
                        for row in full:
                            ask = asks[row["proposal_ordinal"]]
                            self.assertEqual((row["space_index"],row["proposal_source"]),(ask["space_index"],ask["source"]))
                    self.assertLessEqual(len(result["trials"]),plan["counts"]["replays"])
        self.assertEqual(len(plan_ids),6)
        self.assertEqual(len(prefixes),1)

    def test_future_and_prior_fold_test_scores_cannot_steer_proposals(self):
        for method in ("ga","tpe"):
            for training in ("screening","full"):
                spec = spec_for(method,training)
                spec["axes"].append({"key":"setting.side","values":["long","short","both"]})
                self.rate = lambda _,end,value: value*.0001
                first = self.run_search(spec)
                self.rate = lambda start,end,value: value*(.0001 if start == SETTINGS["start"] else -.001)
                second = self.run_search(spec)
                self.assertEqual(first["search_trace"],second["search_trace"])
                self.assertEqual(first["fold_results"],second["fold_results"])
                self.assertNotEqual(first["daily_returns"],second["daily_returns"])
                self.rate = lambda _,end,value: -.0001*value
                third = self.run_search(spec)
                a,b = (r["search_trace"][0]["proposed_ids"] for r in (first,third))
                self.assertEqual(a[:8],b[:8])
                self.assertNotEqual(a[8:],b[8:])

    def test_no_trade_or_failed_formation_and_one_baseline_evaluation(self):
        for training in ("full","screening"):
            spec = spec_for("ga",training)
            self.no_trade = True
            result = self.run_search(spec)
            baseline = result["plan"]["search"]["baseline_id"]
            self.assertTrue(all(f["selected_id"] is None for f in result["fold_results"]))
            self.assertTrue(all(t["evaluated_ids"]==[baseline] for t in result["search_trace"][:-1]))
            self.assertEqual(result["search_trace"][-1]["evaluated_ids"],[])
            self.assertTrue(all(a["score"] is None for t in result["search_trace"] for a in t["asks"]))
            self.no_trade = False
            seed_value = result["plan"]["proposals"][0]["parameters"]["node.side.value"]
            self.fail_trial = ("formation" if training=="full" else "screening",seed_value)
            failed = self.run_search(spec)
            self.assertGreater(failed["counts"]["failed_replays"],0)
            self.assertTrue(all(t["selected_id"] is None for t in failed["fold_results"]))
            self.fail_trial = None

    def test_admission_respects_schedule_and_maximum_work(self):
        spec = spec_for("random","full")
        # A seven-day formation allows direct training. Screening requires fourteen.
        settings = {**SETTINGS,"start":"2024-04-02","end":"2024-04-21"}
        short = {**spec,"embargo_days":2,"confirmation_days":0}
        plan = engine.prepare_sweep(self.client,GRAPH,settings,short)
        self.assertIsNone(plan["folds"][0]["screen_end"])
        with self.assertRaisesRegex(ValueError,"14 full training"):
            engine.prepare_sweep(self.client,GRAPH,settings,{**short,"search":{**spec["search"],"training":"screening"}})
        wide = {**short,"axes":[{"key":"node.side.value","range":{"start":1,"stop":5000,"step":1}}],
                "search":{**spec["search"],"budget":1748}}
        self.assertEqual(engine._settings(wide)[2],1748)
        with self.assertRaisesRegex(ValueError,"1,748"):
            engine._settings({**wide,"search":{**wide["search"],"budget":1749}})
        with self.assertRaisesRegex(ValueError,"1,165"):
            engine._settings({**wide,"search":{**wide["search"],"training":"screening"}})
        for invalid in ({"method":"grid"},{"training":"later_test"},{"budget":True}):
            with self.assertRaises(ValueError):
                engine._settings({**spec,"search":{**spec["search"],**invalid}})

    def test_dynamic_causal_rejection_is_a_failed_training_trial(self):
        spec = spec_for("ga","full")
        clean = self.run_search(spec)
        trace = clean["search_trace"][0]
        self.client.leaking = clean["proposals"][8]["parameters"]["node.side.value"]
        failed = self.run_search(spec)
        self.assertEqual(failed["search_trace"][0]["asks"][8]["state"],"failed")
        self.assertIsNone(failed["search_trace"][0]["asks"][8]["score"])
        self.assertIsNone(failed["fold_results"][0]["selected_id"])
        self.assertEqual(trace["asks"][:8], failed["search_trace"][0]["asks"][:8])
