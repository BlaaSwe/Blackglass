import json
import math
import unittest
from datetime import date, timedelta
from statistics import correlation, mean

import numpy as np

from backtest_statistics import BLOCK_DAYS, DRAWS, SEED, _bootstrap_errors, _clock, _holm, report


def days(start, length):
    day = date.fromisoformat(start)
    return [(day+timedelta(days=i)).isoformat() for i in range(length)]


def fixture():
    clock = {"a":days("2024-01-01",19), "b":days("2024-02-01",17)}
    data = {"positive":{}, "negative":{}, "missing":{}}
    for f, dates in clock.items():
        base = [0.002 + 0.0007*math.sin(i/2) for i in range(len(dates))]
        data["positive"][f] = dict(zip(dates,base))
        data["negative"][f] = {d:-v for d,v in zip(dates,base)}
    chosen = {"a":"positive", "b":"negative"}
    params = {name:{"stop":i+1, "side":name} for i,name in enumerate(data)}
    return data, chosen, clock, params


class SweepStatistics(unittest.TestCase):
    def test_selected_clock_and_candidate_family(self):
        data, chosen, clock, params = fixture()
        r = report(data,chosen,clock,params)
        expected = [v for f in clock for v in data[chosen[f]][f].values()]
        self.assertAlmostEqual(r["selected"]["mean_daily"],mean(expected))
        self.assertEqual(r["method"]["family_size"],4)
        self.assertEqual(r["method"]["tested"],3)
        hyp = {x["id"]:x for x in r["candidates"]}
        self.assertEqual((hyp["positive"]["n"],hyp["positive"]["expected_n"]), (36,36))
        self.assertGreater(hyp["positive"]["ci95"][0],0)
        self.assertEqual(hyp["positive"]["p_raw"],1/(DRAWS+1))
        self.assertEqual(hyp["positive"]["p_holm"],4/(DRAWS+1))
        self.assertAlmostEqual(hyp["positive"]["ci95"][0],-hyp["negative"]["ci95"][1])
        self.assertIsNone(hyp["missing"]["p_holm"])
        self.assertEqual(hyp["missing"]["n"],0)
        pair = next(x for x in r["correlations"] if (x["left"],x["right"])==("negative","positive"))
        self.assertAlmostEqual(pair["pearson"],-1)
        self.assertAlmostEqual(pair["spearman"],-1)
        reversed_data = dict(reversed(list(data.items())))
        self.assertEqual(json.dumps(r,allow_nan=False), json.dumps(report(reversed_data,chosen,clock,params)))
        # Losing a selection cannot turn the evaluation into a zero-return cash observation.
        missing = report(data, {**chosen, "b":None}, clock, params)
        self.assertEqual(missing["selected"]["n"],19)
        self.assertIsNone(missing["selected"]["mean_daily"])
        self.assertIsNone(missing["selected"]["p_raw"])

    def test_matched_days_ties_flat_and_missing(self):
        clock = {"f":days("2024-03-01",8)}
        a = [0,0,1,2,3,None,None,None]
        b = [0,1,2,2,None,5,None,None]
        data = {k:{"f":dict(zip(clock["f"],v))} for k,v in [("A",a),("B",b),("cash",[0]*8)]}
        r = report(data,{"f":"A"},clock)
        p = r["correlations"][0]
        self.assertEqual((p["n"],p["left_only"],p["right_only"],p["both_missing"]),(4,1,1,2))
        self.assertAlmostEqual(p["pearson"],correlation(a[:4],b[:4]))
        self.assertAlmostEqual(p["spearman"],correlation([1.5,1.5,3,4],[1,2,3.5,3.5]))
        self.assertEqual(r["correlations"][1]["status"],"constant")
        self.assertIsNone(r["correlations"][1]["pearson"])
        self.assertEqual(r["candidates"][2]["mean_daily"],0.)
        self.assertIsNone(r["candidates"][2]["p_holm"])
        self.assertEqual(r["selected"]["status"],"incomplete")

    def test_boundaries_and_center_against_independent_resampling(self):
        # Two separated test runs within fold a, then a different fold with no elapsed gap.
        c = {"b":days("2024-03-01",8),"a":days("2024-02-04",8)+days("2024-02-22",8)}
        _, spans = _clock(c)
        self.assertEqual([(s.start,s.stop) for s in spans], [(0,8),(8,16),(16,24)])
        x=np.tile([8.,.3,1.,2.,.8,.7,1.,21.],3)
        rng = np.random.Generator(np.random.PCG64(SEED))
        reference = [0.]*DRAWS
        for span in spans:
            segment = x[span].tolist()
            for width, nblocks in ((BLOCK_DAYS,2),(2,1)):
                sums = [sum(segment[i:i+width]) for i in range(len(segment)-width+1)]
                starts=rng.integers(len(sums),size=(DRAWS,nblocks))
                centered=mean(sums)
                for j,first in enumerate(starts):
                    reference[j] += sum(sums[int(i)]-centered for i in first)
        np.testing.assert_allclose(_bootstrap_errors(x,spans), np.array(reference)/len(x),atol=1e-14)
        # Arbitrary constant shifts of individual segments preserve the null distribution.
        np.testing.assert_allclose(_bootstrap_errors(x + np.repeat([3.,90.,-6.],8),spans),
                                   _bootstrap_errors(x,spans),atol=1e-13)
        with self.assertRaises(ValueError):
            _clock({"a":days("2024-03-03",3),"b":days("2024-03-04",4)})

    def test_reject_out_of_fold_data_and_unknown_policy_or_family(self):
        data, chosen, c, params = fixture()
        with self.assertRaises(ValueError):
            report(data,{**chosen,"b":"unknown"},c,params)
        with self.assertRaises(ValueError):
            report(data,chosen,c,{**params,"forgotten_proposal":{}})
        data["negative"]["a"]["2024-01-01"]=float("nan")
        with self.assertRaises(ValueError):
            report(data,chosen,c)
        data["negative"]["a"]["2024-01-01"]=0
        data["positive"]["a"][c["b"][0]]=0
        with self.assertRaises(ValueError):
            report(data,chosen,c)

    def test_small_sample_and_zero_within_fold_variance(self):
        for c, expected in [
                ({"a":days("2024-01-01",8),"b":days("2024-02-01",7)},"insufficient_history"),
                ({"a":days("2024-01-01",30),"b":days("2024-02-01",5)},"short_segment"),
                ({"a":days("2024-01-01",18),"b":days("2024-02-01",19)},"zero_resampling_variance")]:
            data={"flat_regimes":{k:dict.fromkeys(v,n/100) for n,(k,v) in enumerate(c.items())}}
            result=report(data,dict.fromkeys(c,"flat_regimes"),c)
            self.assertEqual(result["selected"]["status"],expected)
            self.assertIsNone(result["selected"]["ci95"])
            self.assertIsNone(result["selected"]["p_raw"])

    def test_holm_stepdown_includes_failed_hypotheses(self):
        rows=[{"p_raw":p,"p_holm":None} for p in (0.03,0.01,None,0.025,0.009)]
        _holm(rows)
        for r,v in zip(rows,[.075,.045,None,.075,.045]):
            self.assertAlmostEqual(r["p_holm"],v)

    def test_parameter_association_uses_complete_paths(self):
        data, chosen, c, _ = fixture()
        for i,k in enumerate(("A","B","C")):
            data[k]={f:dict.fromkeys(dates,i/100) for f,dates in c.items()}
        del data["positive"],data["negative"]
        params = {k:{"length":n,"class":k} for n,k in enumerate(("A","B","C","missing"))}
        r=report(data,dict.fromkeys(chosen,"A"),c,params)
        rows={v["axis"]:v for v in r["parameter_sensitivity"]}
        self.assertEqual(rows["length"]["n"],3)
        self.assertEqual(rows["length"]["expected_n"],4)
        self.assertAlmostEqual(rows["length"]["spearman"],1.)
        self.assertEqual(rows["class"]["status"],"categorical")


if __name__=="__main__":
    unittest.main()
