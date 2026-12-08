"""Post-selection statistics on the frozen out-of-sample UTC clock."""
from datetime import date
from itertools import combinations
import math

import numpy as np


BLOCK_DAYS = 3
DRAWS = 4095
SEED = 271828
MIN_DAYS = 30


def _clock(expected_days):
    """Split at test boundaries and elapsed-day gaps, even between consecutive test folds."""
    clock, spans = [], []
    seen = set()
    for fold, days in sorted(expected_days.items(), key=lambda item: min(item[1], default="")):
        if not days:
            raise ValueError(f"Empty evaluation calendar for {fold}")
        previous = None
        start = len(clock)
        for day in days:
            parsed = date.fromisoformat(day)
            if day != parsed.isoformat() or day in seen or (clock and day <= clock[-1][1]):
                raise ValueError("Evaluation dates must be distinct, chronological YYYY-MM-DD values across folds")
            if previous is not None and (parsed - previous).days != 1:
                spans.append(slice(start, len(clock)))
                start = len(clock)
            clock.append((fold, day))
            seen.add(day)
            previous = parsed
        spans.append(slice(start, len(clock)))
    if not clock:
        raise ValueError("Supply at least one evaluation day")
    return clock, spans


def _series(by_fold, expected_days, clock):
    if by_fold.keys() - expected_days.keys():
        raise ValueError("Return evidence contains an unknown evaluation fold")
    for fold, daily in by_fold.items():
        if daily.keys() - set(expected_days[fold]):
            raise ValueError("Return evidence contains a day outside its evaluation fold")
    values = []
    for fold, day in clock:
        value = by_fold.get(fold, {}).get(day)
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
            raise ValueError("Use finite daily simple returns or null for unavailable observations")
        values.append(np.nan if value is None else value)
    return np.asarray(values, dtype=float)


def _ranks(values):
    # Average ranks for ties. Ranks start at 1.
    _, indices, counts = np.unique(values, return_inverse=True, return_counts=True)
    return (np.cumsum(counts) - (counts - 1) / 2)[indices]


def _correlation(left, right):
    # Subtracting the first value preserves constant-series detection for non-binary decimals.
    x, y = left - left[0], right - right[0]
    x -= x.mean()
    y -= y.mean()
    scale = np.linalg.norm(x) * np.linalg.norm(y)
    return float(np.clip(np.dot(x, y) / scale, -1, 1)) if scale else None


def _paired(left, right):
    observed_left, observed_right = np.isfinite(left), np.isfinite(right)
    both = observed_left & observed_right
    counts = {"n":int(both.sum()), "expected_n":len(left),
              "left_only":int((observed_left & ~observed_right).sum()),
              "right_only":int((~observed_left & observed_right).sum()),
              "both_missing":int((~observed_left & ~observed_right).sum())}
    pearson = spearman = None
    status = "insufficient_pairs"
    if counts["n"] >= 3:
        x, y = left[both], right[both]
        pearson = _correlation(x, y)
        spearman = _correlation(_ranks(x), _ranks(y))
        status = "ok" if pearson is not None else "constant"
    return {**counts, "pearson":pearson, "spearman":spearman, "status":status}


def _bootstrap_errors(values, spans):
    """Draw errors about each noncircular block design's exact conditional expectation."""
    rng = np.random.Generator(np.random.PCG64(SEED))
    errors = np.zeros(DRAWS)
    for span in spans:
        segment = values[span]
        # Within-fold centering leaves block-sum deviations unchanged and reduces roundoff.
        segment = segment - segment[0]
        blocks, remainder = divmod(len(segment), BLOCK_DAYS)
        for width, count in ((BLOCK_DAYS, blocks), (remainder, int(remainder != 0))):
            if not count:
                continue
            sums = np.lib.stride_tricks.sliding_window_view(segment, width).sum(axis=1)
            # Endpoints participate in fewer moving blocks than middle observations.
            # Centering the overlapping sums corrects that boundary weighting under H0.
            deviations = sums - sums.mean()
            starts = rng.integers(len(sums), size=(DRAWS,count))
            errors += deviations[starts].sum(axis=1)
    return errors / len(values)


def _inference(ident, values, spans, folds):
    n = int(np.isfinite(values).sum())
    row = {"id":ident, "n":n, "expected_n":len(values), "mean_daily":None, "ci95":None,
           "p_raw":None, "p_holm":None, "status":"incomplete"}
    if n != len(values):
        return row
    estimate = float(values.mean())
    row["mean_daily"] = estimate
    if np.all(values == values[0]):
        return {**row, "status":"constant"}
    if n < MIN_DAYS or folds < 2:
        return {**row, "status":"insufficient_history"}
    if any(s.stop - s.start < 2 * BLOCK_DAYS for s in spans):
        return {**row, "status":"short_segment"}
    errors = _bootstrap_errors(values, spans)
    if np.ptp(errors) == 0:
        return {**row, "status":"zero_resampling_variance"}
    lo, hi = np.quantile(errors, [0.025,0.975], method="linear")
    # Include the observed statistic as one draw to avoid a spurious zero p-value.
    exceed = int(np.count_nonzero(np.abs(errors) >= abs(estimate)))
    return {**row, "status":"ok", "ci95":[float(estimate-hi), float(estimate-lo)],
            "p_raw":(1+exceed)/(DRAWS+1)}


def _holm(rows):
    ranked = sorted((r for r in rows if r["p_raw"] is not None), key=lambda r:r["p_raw"])
    previous = 0.
    for i, row in enumerate(ranked):
        previous = min(1., max(previous, (len(rows)-i)*row["p_raw"]))
        row["p_holm"] = previous


def _sensitivity(parameters, candidates):
    rows = []
    for axis in sorted({key for axes in parameters.values() for key in axes}):
        pairs = [(parameters[c["id"]][axis], c["mean_daily"]) for c in candidates if
                 c["mean_daily"] is not None and axis in parameters.get(c["id"], {})]
        row = {"axis":axis, "n":len(pairs), "expected_n":len(candidates), "spearman":None}
        if any(type(axes[axis]) not in (int,float) for axes in parameters.values() if axis in axes):
            row["status"] = "categorical"
        elif len(pairs) < 3:
            row["status"] = "insufficient_pairs"
        else:
            x, y = np.asarray(pairs).T
            row["spearman"] = _correlation(_ranks(x), _ranks(y))
            row["status"] = "ok" if row["spearman"] is not None else "constant"
        rows.append(row)
    return rows


def report(daily_by_proposal, selections, expected_days, parameters=None):
    """IDs and calendar are fixed by the plan. A missing return stays unavailable.

    daily_by_proposal[proposal_id][fold_id][YYYY-MM-DD] holds that UTC day's net
    simple return. The selected ID for a fold is frozen before that fold's evaluation.
    """
    if not daily_by_proposal or set(selections) != set(expected_days):
        raise ValueError("Supply all planned proposals and one frozen selection per evaluation fold")
    if any(choice is not None and choice not in daily_by_proposal for choice in selections.values()):
        raise ValueError("Selected policy references an unknown proposal")
    if parameters is not None and set(parameters) != set(daily_by_proposal):
        raise ValueError("Return evidence must include every planned proposal, including failures")
    clock, spans = _clock(expected_days)
    series = {key:_series(daily_by_proposal[key], expected_days, clock) for key in sorted(daily_by_proposal)}
    selection = np.array([series[selections[fold]][i] if selections[fold] is not None else np.nan
                          for i,(fold,_) in enumerate(clock)])
    selected = _inference("selected", selection, spans, len(expected_days))
    candidates = [_inference(key, values, spans, len(expected_days)) for key,values in series.items()]
    family = [selected, *candidates]
    _holm(family)
    correlations = [{"left":a,"right":b,**_paired(series[a],series[b])} for a,b in combinations(series,2)]
    return {
        "selected":selected, "candidates":candidates, "correlations":correlations,
        "parameter_sensitivity":_sensitivity(parameters or {}, candidates),
        "method":{
            "version":1, "test":"Two-sided moving-block bootstrap test of arithmetic mean net daily return.",
            "baseline":"Cash earns zero per UTC evaluation day. Fees, slippage and applicable funding enter daily equity.",
            "ci":"Pointwise basic 95% interval for the arithmetic daily mean. Overlapping block sums are centered at their resampling expectation.",
            "adjustment":"Holm adjusts the selected policy and every proposed candidate within this sweep. Untestable hypotheses count toward the family size.",
            "correlation":"Pearson and average-rank Spearman use matched evaluation days within the same folds. At least three pairs and variation in both series are required.",
            "sensitivity":"Marginal Spearman across candidates compares a numeric setting to its mean net daily return on the complete calendar. Other settings can confound this descriptive association.",
            "limits":"Development inference conditions on observed training choices and fold lengths. It assumes short-range dependence within each period. Selection uncertainty, dependence longer than the block and repeated searches across studies can change these conclusions.",
            "coverage":"Tests require every scheduled day, two or more folds, at least 30 days total and six days in every contiguous segment. Missing or degenerate series have no p-value.",
            "resampling":"Each fold and each continuous calendar segment retains its original length. Three-day overlapping blocks and a shorter remainder block are sampled with replacement inside that segment.",
            "seed":SEED, "draws":DRAWS, "block_days":BLOCK_DAYS, "min_days":MIN_DAYS,
            "family_size":len(family), "tested":sum(r["p_raw"] is not None for r in family),
            "references":["https://doi.org/10.1214/aos/1176347265",
                          "https://stat.ethz.ch/R-manual/R-devel/library/stats/html/p.adjust.html"]
        }
    }
