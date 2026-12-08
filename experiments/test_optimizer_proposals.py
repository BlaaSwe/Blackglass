import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from backtest_search import sample_indices
from optimizer_proposals import Sampler, STARTUP, _Coordinate, _digits, _index, sampler_identity


AXES = [{"key":"k","range":{"start":-8,"stop":8,"step":1}},
        {"key":"mult","values":[0.05, 0.1, 0.9, 1, 10, 2]},
        {"key":"side","values":["both","long","short"]}]
SIZES = [17,6,3]


def run(method, seed=4, budget=28, direction=1):
    sampler = Sampler(method, AXES, SIZES, seed, budget)
    history = []
    for _ in range(budget):
        i, source = sampler.ask()
        history.append([i, source])
        sampler.tell(direction*i)
    return history


class OptimizerProposals(unittest.TestCase):
    def test_seed_prefix_equal_methods_and_random_compatibility(self):
        uniform = list(sample_indices(17*6*3, 28, 4))
        for method in ("random", "ga", "tpe"):
            history = run(method)
            self.assertEqual(history[:STARTUP], [[i,"seed"] for i in uniform[:STARTUP]])
            indices = [i for i,_ in history]
            self.assertEqual(len(indices),len(set(indices)))
            if method == "random":
                self.assertEqual(indices,uniform)
            else:
                self.assertIn(method,[source for _,source in history])
                self.assertNotEqual(history[STARTUP:],run(method,direction=-1)[STARTUP:])

    def test_roundtrip_exact_coordinates_reordered_list_and_irregular_spacing(self):
        import optuna
        axis = _Coordinate(AXES[1],6,optuna.distributions)
        self.assertTrue(axis.irregular)
        for digit, value in enumerate(AXES[1]["values"]):
            self.assertEqual(axis.value(digit),value)
            self.assertEqual(axis.digit(value),digit)
        self.assertEqual(axis.digit(2.1),5)
        self.assertEqual(axis.digit(4.0),5)
        self.assertEqual(axis.digit(9.9),4)
        even = _Coordinate({"key":"v","values":[1,11,6]},3,optuna.distributions)
        self.assertEqual([even.value(i) for i in range(3)],[0,2,1])
        optional = _Coordinate({"key":"stop","values":[2,4,None]},3,optuna.distributions)
        self.assertIsInstance(optional.distribution,optuna.distributions.CategoricalDistribution)
        for i in range(17*6*3):
            self.assertEqual(_index(_digits(i,SIZES),SIZES),i)

    def test_tpe_learns_only_exact_evaluated_settings(self):
        import optuna
        sampler = Sampler("tpe", AXES, SIZES, 11, 50)
        expected = []
        for n in range(50):
            i, _ = sampler.ask()
            score = n*1.1 if n%6 else None
            sampler.tell(score)
            if score is not None:
                x,y,z = _digits(i,SIZES)
                expected.append(({"k":x, "mult":AXES[1]["values"][y],"side":z},score))
        trials = sampler.tpe.study.get_trials(states=(optuna.trial.TrialState.COMPLETE,))
        self.assertEqual([(t.params,t.value) for t in trials],expected)

    def test_whole_space_and_no_eligible_fallback(self):
        for method in ("ga","tpe","random"):
            sizes = [19]
            sampler = Sampler(method,[{"key":"v","range":{"start":1,"stop":19,"step":1}}],sizes,5,50)
            trials = []
            for n in range(19):
                pick, source = sampler.ask()
                trials.append(pick)
                if n >= STARTUP:
                    self.assertEqual(source, "random" if method=="random" else "insufficient_scores")
                sampler.tell(None)
            self.assertEqual(sorted(trials),list(range(19)))
            with self.assertRaisesRegex(ValueError,"exhausted"):
                sampler.ask()
            sampler = Sampler(method,AXES,SIZES,7,3)
            for _ in range(3):
                self.assertEqual(sampler.ask()[1],"seed")
                sampler.tell(1)

    def test_duplicates_use_next_unseen_seeded_choice_at_actual_coordinates(self):
        axes = [{"key":"v","range":{"start":0,"stop":13,"step":1}}]
        order = list(sample_indices(14,14,4))
        for method in ("ga","tpe"):
            sampler = Sampler(method,axes,[14],4,14)
            seen, origins = set(), []
            while len(seen) < 14:
                i, origin = sampler.ask()
                self.assertNotIn(i,seen)
                if origin == "duplicate_fallback":
                    self.assertEqual(i,next(v for v in order if v not in seen))
                seen.add(i)
                origins.append(origin)
                sampler.tell(i)
            self.assertIn("duplicate_fallback",origins)
            self.assertIn(method,origins)

    def test_very_large_domain_and_exhaustion_order(self):
        size = 2**53-1
        axes = [{"key":"v","range":{"start":0,"stop":size-1,"step":1}}]
        for method in ("ga","tpe","random"):
            sampler = Sampler(method, axes, [size], 22, 12)
            with self.assertRaisesRegex(ValueError,"outstanding"):
                sampler.tell(0)
            for _ in range(12):
                i,_ = sampler.ask()
                self.assertTrue(0 <= i < size)
                with self.assertRaisesRegex(ValueError,"previous"):
                    sampler.ask()
                with self.assertRaisesRegex(ValueError,"finite"):
                    sampler.tell(float("nan"))
                sampler.tell(i)
            self.assertEqual(len(sampler.scores),12)

    def test_missing_optional_dependency_is_actionable(self):
        with patch.dict(sys.modules, {"optuna":None}):
            sampler_identity("random")
            run("ga")
            with self.assertRaisesRegex(ValueError,"optuna==4.1.0"):
                sampler_identity("tpe")
            with self.assertRaisesRegex(ValueError,"optuna==4.1.0"):
                run("tpe")

    def test_seeded_replay_across_fresh_processes(self):
        script = ("from test_optimizer_proposals import run; import json; "
                  "print(json.dumps([run('ga',seed=367),run('tpe',seed=367)]))")
        for hash_seed in ("11","203"):
            raw = subprocess.check_output([sys.executable,"-B","-c",script],
                cwd=Path(__file__).parent, env={**os.environ,"PYTHONHASHSEED":hash_seed})
            self.assertEqual(json.loads(raw),[run("ga",seed=367),run("tpe",seed=367)])


if __name__ == "__main__":
    unittest.main()
