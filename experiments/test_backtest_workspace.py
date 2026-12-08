import unittest

import backtest_spot as spot
import backtest_workspace as five
from intraday_market import Bar, STEP, utc
from intraday_replay import simulate


class FixtureClient:
    def __init__(self, step=3600):
        self.start = utc("2024-06-01")
        self.step = step
        self.count = 86400 // step
        self.graph = {"name":"Fixture","nodes":[],"outputs":[
            {"node":"entry","name":"Entry score","unit":"bps","band":10},
            {"node":"avg","name":"Price average","unit":"USDT","band":0},
            {"node":"oracle","name":"Centered","unit":"USDT","band":0}]}
        self.desc = {o["node"]:{**o,"lookahead":int(o["node"]=="oracle")} for o in self.graph["outputs"]}
        self.fields = {field:[value]*self.count for field,value in
                       {"open":100,"high":107,"low":99,"close":100,"volume":1}.items()}
        self.fields["low"][2] = 90
        self.labels = [1,1,None,-1,1,0]+[0]*(self.count-6)

    def call(self, path, body=None):
        if path == "/api/dataset":
            return {"step":self.step,"start":self.start//1000+self.step,"end":self.start//1000+86400,
                    "revision":"abc","source":"Fixture cash spot"}
        if path == "/api/validate":
            return {"graph_hash":"stable","outputs":list(self.desc.values())}
        self.assert_preview(path,body)
        outputs = [{**self.desc[o["node"]],"labels":self.labels,
                    "scores":[40 if v==1 else None if v is None else -25 if v==-1 else 2 for v in self.labels]
                    if o["node"]=="entry" else [100]*self.count} for o in body["graph"]["outputs"]]
        return {"dataset_revision":"abc","graph":body["graph"],"market":{"start":self.start//1000+self.step,
                "step":self.step,"count":self.count,"columns":self.fields},"outputs":outputs}

    def assert_preview(self,path,body):
        if path != "/api/preview" or body["start"]*1000 != self.start+self.step*1000:
            raise AssertionError("Unexpected spot preview")


class InteractivePerpetual(unittest.TestCase):
    def run_fixture(self, signals, initial=2, trailing=3, side="both", gap=False, fee=0., slip=0.):
        bars = [Bar(i*STEP,100,100,100,100) for i in range(len(signals))]
        bars[1] = Bar(STEP,100,105,99,104)
        bars[2] = Bar(2*STEP,100 if gap else 104,105,99 if gap else 101,104)
        outputs = {"always_rolling":signals,"initial_stop":None if initial is None else [initial]*len(signals),
                   "trail_stop":None if trailing is None else [trailing]*len(signals)}
        trace = {"stops":[],"signals":[]}
        _, trades = simulate(bars,{2*STEP:(.001,100)},0,len(bars),"always-rolling",fee,slip,outputs,
                             initial_cash=1000,side_filter=side,trace=trace)
        return trades, trace

    def test_trace_distinguishes_decision_open_and_intrabar_stop_with_exact_funding(self):
        trades, trace = self.run_fixture([1,1,0,0,1],fee=.0004,slip=.0002)
        t, = trades
        self.assertEqual((t["source_bar_ms"],t["decision_ms"],t["entry_ms"]),(0,STEP,STEP))
        self.assertEqual((t["exit_bar_ms"],t["exit_ms"],t["exit_time_exact"]),(2*STEP,3*STEP,False))
        self.assertEqual([x["status"] for x in trace["signals"]],["entered","position_open","period_end"])
        self.assertEqual(trace["signals"][0]["trade_id"],t["id"])
        self.assertEqual([x[0] for x in trace["stops"]],[STEP,2*STEP])
        self.assertAlmostEqual(trace["stops"][0][1],100.02-2)
        self.assertAlmostEqual(trace["stops"][1][1],102)
        self.assertEqual(t["exit_reference"],102)
        self.assertAlmostEqual(t["net"],t["gross"]-t["fees"]-t["slippage"]+t["funding"])
        self.assertAlmostEqual(t["funding"],-.001*t["quantity"]*100)

    def test_gap_stop_is_exact_open_and_disabled_stops_are_absent(self):
        trades, _ = self.run_fixture([1,0,0,0,0],gap=True)
        self.assertEqual((trades[0]["exit_ms"],trades[0]["exit_price"],trades[0]["exit_time_exact"]),
                         (2*STEP,100,True))
        trades, trace = self.run_fixture([-1,1,0,0,0],initial=None,trailing=None,side="long")
        self.assertEqual(trace["stops"],[])
        self.assertEqual(trace["signals"][0]["status"],"side_filtered")
        self.assertIsNone(trace["signals"][0]["trade_id"])
        self.assertIsNone(trades[0]["initial_stop"])
        self.assertEqual(trades[0]["reason"],"fold end")

    def test_settings_validate_and_clip_only_study_windows(self):
        g = {"dataset_id":"btc-5m-noise-v1","outputs":[{"node":k} for k in ("ny_session","initial_stop","trail_stop")]}
        s = five.settings_for(g,{"start":"2024-04-30","end":"2024-05-04","trail_stop":""})
        self.assertEqual(five.periods(s),[("2024-04-30","2024-05-01"),("2024-05-02","2024-05-04")])
        self.assertEqual(five.periods({**s,"period":"continuous"}),[("2024-04-30","2024-05-04")])
        self.assertIsNone(s["trail_stop"])
        custom = five.settings_for({**g,"outputs":[{"node":"close"},{"node":"action","unit":"side"}]}, {})
        self.assertEqual((custom["signal"],custom["initial_stop"],custom["trail_stop"]),("action",None,None))
        for invalid in ({"fee_bps":float("inf")},{"initial_cash":True},{"signal":"unknown"},{"leverage":5}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                five.settings_for(g,invalid)
        with self.assertRaisesRegex(ValueError,"no study fold"):
            five.periods({**s,"start":"2024-05-01","end":"2024-05-02"})

    def test_oracle_signal_or_stop_rejected_before_tape_read(self):
        c = FixtureClient()
        g = {**c.graph,"dataset_id":"btc-5m-noise-v1"}
        for settings in ({"signal":"oracle","initial_stop":None,"trail_stop":None},
                         {"signal":"entry","initial_stop":"oracle","trail_stop":None}):
            with self.subTest(settings=settings), self.assertRaisesRegex(ValueError,"future candles"):
                five.run_backtest(c,g,settings)


class NativeCashSpot(unittest.TestCase):
    def test_spot_chart_uses_graph_labels_and_verified_native_cash_fills(self):
        c = FixtureClient()
        r = spot.run_backtest(c,c.graph,{"stop_pct":2,"fee_bps":0,"slippage_bps":0,"initial_cash":1000})
        first, second = r["trades"]
        self.assertEqual(first["entry_ms"],c.start+spot.HOUR)
        self.assertEqual((first["exit_bar_ms"],first["exit_ms"],first["exit_price"],first["exit_time_exact"]),
                         (c.start+2*spot.HOUR,c.start+3*spot.HOUR,98,False))
        self.assertEqual(second["reason"],"signal flat")
        self.assertEqual(r["signals"][0]["trade_id"],first["id"])
        cash_signal = next(s for s in r["signals"] if s["decision_ms"]==second["exit_ms"])
        self.assertEqual((cash_signal["side"],cash_signal["status"],cash_signal["trade_id"]),("flat","exited",second["id"]))
        self.assertEqual(r["signals"][-1]["status"],"period_end")
        self.assertEqual(r["signal_values"][:6],[40,40,None,-25,40,2])
        self.assertEqual((r["signal_unit"],r["signal_band"]),("bps",10))
        self.assertEqual(len(r["signals"]),23)
        self.assertEqual([s["node"] for s in r["price_series"]],["avg"])
        self.assertEqual(r["price_series"][0]["values"],[100]*24)
        self.assertEqual([s[0] for s in r["stops"] if s[2]==first["id"]],[c.start+spot.HOUR,c.start+2*spot.HOUR])
        self.assertEqual(r["summary"]["funding"],0)
        self.assertEqual(r["summary"]["short_count"],0)
        self.assertAlmostEqual(r["equity"][-1][1],980)
        self.assertEqual(len(r["native_ledger_sha256"]),64)
        without = spot.run_backtest(c,c.graph,{"stop_pct":None})
        self.assertEqual(without["stops"],[])
        self.assertEqual(without["trades"][0]["reason"],"signal flat")
        self.assertNotEqual(without["native_ledger_sha256"],r["native_ledger_sha256"])

    def test_revision_and_clock_gaps_and_unavailable_settings_refused(self):
        c = FixtureClient()
        with self.assertRaisesRegex(ValueError,"revision"):
            spot.run_backtest(c,{**c.graph,"market_window":{"revision":"changed"}},{})
        with self.assertRaisesRegex(ValueError,"future candles"):
            spot.run_backtest(c,c.graph,{"signal":"oracle"})
        for invalid in ({"side":"short"},{"initial_stop":"atr"},{"stop_pct":100},{"start":"2024-06-02"},
                        {"stop_pct":float("nan")},{"leverage":2}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                spot.run_backtest(c,c.graph,invalid)
        c.fields["low"][3] = None
        with self.assertRaisesRegex(ValueError,"missing at 2024-06-01 03:00 UTC"):
            spot.run_backtest(c,c.graph,{})
