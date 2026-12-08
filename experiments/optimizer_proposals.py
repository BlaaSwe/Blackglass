"""Fold-local proposals over the frozen mixed-radix parameter space."""
from bisect import bisect_left
from fractions import Fraction
import math
import platform
import random

from backtest_search import sample_indices


STARTUP = 8
OPTUNA_VERSION = "4.1.0"


def _optuna():
    try:
        import optuna
    except ImportError as exc:
        raise ValueError(f"TPE requires optuna=={OPTUNA_VERSION} in the lab's Python environment.") from exc
    if optuna.__version__ != OPTUNA_VERSION:
        raise ValueError(f"TPE requires optuna=={OPTUNA_VERSION}; found {optuna.__version__}.")
    return optuna


def sampler_identity(method):
    if method not in ("random", "ga", "tpe"):
        raise ValueError("Choose random, ga or tpe as the optimizer.")
    identity = {"version":1, "method":method, "startup_candidates":STARTUP, "python":platform.python_version()}
    if method == "ga":
        identity.update(elite_size=STARTUP, tournament_size=3, mutation_probability=.25, duplicate_attempts=32)
    if method == "tpe":
        optuna = _optuna()
        import numpy
        identity.update(optuna=optuna.__version__, numpy=numpy.__version__,
                        sampler="independent TPESampler", duplicate_policy="next unseen seeded draw")
    return identity


def _digits(index, sizes):
    point = [0] * len(sizes)
    for i in reversed(range(len(sizes))):
        index, point[i] = divmod(index, sizes[i])
    return point


def _index(point, sizes):
    index = 0
    for digit, size in zip(point, sizes, strict=True):
        index = index*size + digit
    return index


class _Coordinate:
    """Translate a frozen axis digit into a numeric or categorical Optuna coordinate."""

    def __init__(self, axis, size, distributions):
        self.key = axis["key"]
        self.values = axis.get("values")
        self.ordered_digits = None
        self.irregular = False
        # A discrete likelihood at adjacent integer ticks loses precision for enormous axes.
        # Model a unit interval there and project onto exact ticks before scoring.
        self.scale = size-1 if self.values is None and size > 2**31 else None
        if self.values is None:
            self.distribution = (distributions.FloatDistribution(0., 1.) if self.scale
                                 else distributions.IntDistribution(0, size-1))
        elif all(type(v) in (float, int) for v in self.values):
            # The frozen explicit values are sorted by canonical JSON, which can put 10 before 2.
            self.ordered_digits = sorted(range(size), key=self.values.__getitem__)
            self.ordered = [self.values[i] for i in self.ordered_digits]
            self.ranks = {digit:rank for rank,digit in enumerate(self.ordered_digits)}
            exact = [Fraction(str(v)) for v in self.ordered]
            self.irregular = any(b-a != exact[1]-exact[0] for a,b in zip(exact[1:], exact[2:]))
            self.distribution = (distributions.FloatDistribution(self.ordered[0], self.ordered[-1]) if self.irregular
                                 else distributions.IntDistribution(0, size-1))
        else:
            # String, null and mixed options are unordered; their indices are categorical names.
            self.distribution = distributions.CategoricalDistribution(range(size))

    def value(self, digit):
        if self.scale:
            return digit / self.scale
        if self.irregular:
            return self.values[digit]
        if self.ordered_digits is not None:
            return self.ranks[digit]
        return digit

    def digit(self, value):
        if self.scale:
            return round(value*self.scale)
        if self.irregular:
            pos = bisect_left(self.ordered, value)
            if pos == len(self.ordered) or (pos and value-self.ordered[pos-1] <= self.ordered[pos]-value):
                pos -= 1
            return self.ordered_digits[pos]
        if self.ordered_digits is not None:
            return self.ordered_digits[int(value)]
        return int(value)


class _TPE:
    def __init__(self, axes, sizes, seed):
        self.optuna = _optuna()
        self.coords = [_Coordinate(axis, size, self.optuna.distributions)
                       for axis, size in zip(axes, sizes, strict=True)]
        self.distributions = {c.key:c.distribution for c in self.coords}
        sampler = self.optuna.samplers.TPESampler(seed=seed, n_startup_trials=STARTUP)
        self.study = self.optuna.create_study(direction="maximize", sampler=sampler)
        self.pending = None

    def propose(self):
        self.pending = self.study.ask(self.distributions)
        return [c.digit(self.pending.params[c.key]) for c in self.coords]

    def record(self, point, score):
        params = {c.key:c.value(digit) for c,digit in zip(self.coords, point, strict=True)}
        fail = self.optuna.trial.TrialState.FAIL
        if self.pending is not None:
            if self.pending.params == params:
                self.study.tell(self.pending, score, state=fail if score is None else None)
                self.pending = None
                return
            # Snapped numeric choices and duplicate replacements train only at the actual evaluated point.
            self.study.tell(self.pending, state=fail)
            self.pending = None
        if score is not None:
            actual = self.optuna.trial.create_trial(params=params, distributions=self.distributions, value=score)
            self.study.add_trial(actual)


class Sampler:
    """Ask once, replay, then tell its eligible training score (or None). Create a fresh instance per fold."""

    def __init__(self, method, axes, sizes, seed, budget):
        if method not in ("random", "ga", "tpe"):
            raise ValueError("Choose random, ga or tpe as the optimizer.")
        self.method = method
        self.sizes = sizes
        size = math.prod(sizes)
        self.budget = min(budget, size)
        self.uniform = sample_indices(size, self.budget, seed)
        self.rng = random.Random(seed)
        self.tpe = _TPE(axes, sizes, seed) if method == "tpe" else None
        self.scores = {}
        self.pending = None

    def _unseen(self):
        return next(i for i in self.uniform if i not in self.scores)

    def _genetic(self, eligible):
        elite = sorted(eligible, key=self.scores.get, reverse=True)[:STARTUP]
        def parent():
            return _digits(max(self.rng.sample(elite, 3), key=self.scores.get), self.sizes)
        for _ in range(32):
            pairs = zip(parent(), parent(), strict=True)
            child = [self.rng.randrange(size) if self.rng.random()<.25 else self.rng.choice(pair)
                     for size,pair in zip(self.sizes,pairs,strict=True)]
            index = _index(child, self.sizes)
            if index not in self.scores:
                return index, "ga"
        return self._unseen(), "duplicate_fallback"

    def ask(self):
        if self.pending is not None:
            raise ValueError("The previous candidate needs its training result before the next proposal.")
        if len(self.scores) >= self.budget:
            raise ValueError("The candidate budget has been exhausted.")
        if len(self.scores) < STARTUP:
            index, origin = self._unseen(), "seed"
        elif self.method == "random":
            index, origin = self._unseen(), "random"
        else:
            eligible = [i for i,score in self.scores.items() if score is not None]
            if len(eligible) < STARTUP:
                index, origin = self._unseen(), "insufficient_scores"
            elif self.method == "ga":
                index, origin = self._genetic(eligible)
            else:
                index, origin = _index(self.tpe.propose(), self.sizes), "tpe"
                if index in self.scores:
                    index, origin = self._unseen(), "duplicate_fallback"
        self.pending = index
        return index, origin

    def tell(self, score):
        if self.pending is None:
            raise ValueError("A training score requires an outstanding proposal.")
        if score is not None and (type(score) not in (int,float) or not math.isfinite(score)):
            raise ValueError("Training score must be finite or None for an ineligible replay.")
        if self.tpe is not None:
            self.tpe.record(_digits(self.pending, self.sizes), score)
        self.scores[self.pending] = score
        self.pending = None
