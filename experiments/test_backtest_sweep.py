"""Fold clocks, selection commitments and revision guards for graph backtest sweeps."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

import backtest_sweep as sweep
from intraday_market import DAY, STEP, utc


GRAPH = {"version":1,"name":"fixture","dataset_id":"btc-5m-noise-v1",
         "nodes":[{"id":"side","op":"const","inputs":[],"params":{"value":1}}],
         "outputs":[{"node":"side","band":0}]}
SETTINGS = {"start":"2024-04-02","end":"2024-05-01","signal":"side","initial_stop":None,"trail_stop":None}
SPEC = {"axes":[{"key":"node.side.value","values":[-1,1]}],"fold_count":2,"test_days":5,"embargo_days":2,
        "confirmation_days":4}


class Fixture:
    revision = "f"*64
    leaking = None

    def call(self,path,body=None):
        if path=="/api/health":return {"engine_sha256":"a"*64}
        if path=="/api/datasets/btc-5m-noise-v1":
            return {"revision":self.revision,"source":"fixture","step":300}
        if path=="/api/validate":
            g=body["graph"]
            return {"graph_hash":sweep.ident("fixture",g),"outputs":[{"node":"side",
                "lookahead":int(self.leaking==g["nodes"][0]["params"]["value"])}]}
        raise AssertionError(path)


class Sweep(TestCase):
    def setUp(self):
        self.client=Fixture()
        self.plan=sweep.prepare_sweep(self.client,GRAPH,SETTINGS,SPEC)
        self.events=[]
        self.fail_at=None
        self.changed=False
        self.zero=False
        self.tie=False

    def replay(self,client,g,s):
        value=g["nodes"][0]["params"]["value"]
        a,b=s["start"],s["end"]
        n=sweep.day_count(a,b)
        self.events.append(("replay",value,a,b))
        if self.fail_at==(a,b,value):raise ValueError("fixture failed")
        # A later test window favors the opposite candidate. Formation always starts on April 2.
        rate=0. if self.zero else .001 if self.tie else value*(.001 if a==SETTINGS["start"] else -.004)
        equity=[[utc(a)+(i+1)*DAY,s["initial_cash"]*(1+rate)**(i+1)] for i in range(n)]
        metrics={k:0 for k in ("long_count","short_count","long_net","short_net","fees","slippage","funding",
                               "gross","daily_max_drawdown","sortino")}
        metrics.update(initial_cash=s["initial_cash"],final_equity=equity[-1][1],trade_count=int(not self.zero),
                       days=n,net_return=equity[-1][1]/s["initial_cash"]-1,net_pnl=equity[-1][1]-s["initial_cash"])
        net=metrics["net_pnl"]
        metrics.update(long_net=net,long_count=int(not self.zero),gross=net)
        trades=[] if self.zero else [{"side":"long","quantity":100,"entry_price":100,"exit_price":100+net/100,
                "source_bar_ms":utc(a),"decision_ms":utc(a)+STEP,"entry_ms":utc(a)+STEP,"exit_ms":utc(b),
                "gross":net,"net":net,"fees":0,"funding":0,"slippage":0}]
        return {"dataset_revision":"altered" if self.changed else self.client.revision,"graph_hash":sweep.ident("fixture",g),
                "engine_sha256":self.plan["pins"]["replay_sha256"],"instrument":"BINANCE:USD-M:BTCUSDT","step_ms":STEP,
                "bars":[[t] for t in range(utc(a),utc(b),STEP)],"signal_values":[value]*(288*n),
                "signals":[],"stops":[],"trades":trades,"equity":equity,"settings":s,"summary":metrics}

    def run_grid(self):
        with patch.object(sweep.perp,"run_backtest",self.replay):
            return sweep.run_sweep(self.client,GRAPH,SETTINGS,SPEC,expected_plan=self.plan,
                                   on_selection=lambda r:self.events.append(("select",r["selection_id"])))

    def test_calendar_commitment_selection_before_test_and_final_once(self):
        r=self.run_grid()
        folds=self.plan["folds"]
        self.assertEqual([(f["train_end"],f["test_start"],f["test_end"]) for f in folds],
                         [("2024-04-13","2024-04-15","2024-04-20"),("2024-04-18","2024-04-20","2024-04-25")])
        self.assertEqual(self.plan["confirmation"]["test_start"],"2024-04-27")
        plus=next(p["proposal_id"] for p in self.plan["proposals"] if p["parameters"]["node.side.value"]==1)
        for i,row in enumerate(r["fold_results"]):
            self.assertEqual(row["selected_id"],plus)
            self.assertEqual(self.events[i*5+2],("select",row["selection_id"]))
        self.assertEqual(len([v for v in self.events if v[0]=="replay" and v[2]=="2024-04-27"]),1)
        self.assertEqual(r["confirmation"]["trial"]["proposal_id"],plus)
        self.assertEqual(len(r["daily_returns"]),20)
        self.assertEqual(len(r["confirmation"]["daily_returns"]),4)
        self.assertAlmostEqual(r["selected_path"]["net_return"],(1-.004)**10-1)
        self.assertAlmostEqual(r["selected_path"]["daily_max_drawdown"],(1-.004)**10-1)
        self.assertGreater(r["trials"][0]["metrics"]["turnover_on_starting_equity"],1)
        self.assertEqual(self.plan["counts"]["replays"],11)
        self.assertEqual(r["counts"]["completed_replays"],11)
        self.assertLess(max(v["day"] for v in r["daily_returns"]), min(v["day"] for v in r["confirmation"]["daily_returns"]))
        self.events.clear()
        self.assertEqual(self.run_grid(),r)

    def test_failed_formation_and_missing_confirmation_never_choose_sibling(self):
        self.fail_at=(SETTINGS["start"],self.plan["folds"][0]["train_end"],-1)
        r=self.run_grid()
        self.assertIsNone(r["fold_results"][0]["selected_id"])
        self.assertIsNone(r["selected_path"]["net_return"])
        self.assertIsNone(r["selected_path"]["daily_max_drawdown"])
        self.assertEqual(r["selected_path"]["days"],5)
        self.assertEqual(len([x for x in r["trials"] if x["state"]=="failed"]),1)
        self.fail_at=("2024-04-27","2024-05-01",1)
        r=self.run_grid()
        self.assertEqual(r["confirmation"]["state"],"incomplete")
        self.assertFalse(r["confirmation"]["daily_returns"])
        self.zero=True
        r=self.run_grid()
        self.assertIsNone(r["confirmation"]["trial"])
        self.assertEqual(r["counts"]["skipped_replays"],1)

    def test_changed_plan_or_revision_and_oracle_are_rejected(self):
        with self.assertRaisesRegex(sweep.RevisionChanged,"frozen plan"):
            sweep.run_sweep(self.client,GRAPH,SETTINGS,{**SPEC,"embargo_days":1},expected_plan=self.plan)
        self.changed=True
        with self.assertRaisesRegex(sweep.RevisionChanged,"revision changed"):self.run_grid()
        self.client.leaking=-1
        with self.assertRaisesRegex(ValueError,"future candles"):
            sweep.prepare_sweep(self.client,GRAPH,SETTINGS,SPEC)

    def test_equal_formation_scores_tie_independent_of_future_tape_revision(self):
        self.tie=True
        choices=[]
        with patch.object(sweep.perp,"run_backtest",self.replay):
            for revision in ("a"*64,"b"*64):
                self.client.revision=revision
                graph={**GRAPH,"market_window":{"revision":revision}}
                r=sweep.run_sweep(self.client,graph,SETTINGS,SPEC)
                by_id={p["proposal_id"]:p for p in r["plan"]["proposals"]}
                choices.append([by_id[f["selected_id"]]["parameters"] for f in [*r["fold_results"],r["confirmation"]]])
        self.assertEqual(choices[0],choices[1])
        self.assertEqual(choices[0],[{"node.side.value":-1}]*3)

    def test_bad_grid_and_canonical_order(self):
        for change in ({"embargo_days":0},{"confirmation_days":1},{"test_days":16},
                       {"axes":[{"key":"setting.fee_bps","values":[1,2]}]},
                       {"axes":[{"key":"setting.initial_mult","values":[1,2]}]},
                       {"axes":[{"key":"node.side.value","values":[1,1.0]}]},
                       {"axes":[{"key":"node.fake.value","values":[1,2]}]}):
            with self.subTest(change=change),self.assertRaises(ValueError):
                sweep.prepare_sweep(self.client,GRAPH,SETTINGS,{**SPEC,**change})
        spec=deepcopy(SPEC);spec["axes"][0]["values"].reverse()
        self.assertEqual(sweep.prepare_sweep(self.client,GRAPH,SETTINGS,spec),self.plan)

    def test_missing_stop_clock_and_unavailable_signal(self):
        s=self.plan["settings"]
        r=self.replay(self.client,GRAPH,s)
        r["signals"]=[{"status":"unavailable_stop"}]
        with self.assertRaisesRegex(ValueError,"unavailable initial stop"):sweep.net_days(r,s["start"],s["end"])
        r["signals"]=[];r["bars"][2][0]+=1
        with self.assertRaisesRegex(ValueError,"gaps"):sweep.net_days(r,s["start"],s["end"])
        r["bars"][2][0]-=1;r["signal_values"]=[None]*len(r["bars"])
        with self.assertRaisesRegex(ValueError,"usable signal"):sweep.net_days(r,s["start"],s["end"])

    def test_fill_costs_and_both_sides_reconcile_with_equity(self):
        s=self.plan["settings"]
        r=self.replay(self.client,GRAPH,s)
        sweep.reconcile(r)
        for field in ("short_net","gross","fees","slippage","funding","final_equity","long_count","net_return"):
            altered=deepcopy(r)
            altered["summary"][field]+=1
            with self.subTest(field=field),self.assertRaises(ValueError):sweep.reconcile(altered)
        r["trades"][0]["exit_price"]=0.
        with self.assertRaisesRegex(ValueError,"invalid fill"):sweep.reconcile(r)
