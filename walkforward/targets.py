"""Hourly mark-price research outcomes with explicit observation and maturity clocks."""

import math


TARGETS = ("forward_log", "first_hit", "lowpass_change")
DEFAULT_SPEC = {
    "horizon_bars": 6,
    "vol_window": 24,
    "barrier_multiplier": 1.5,
    "gaussian_radius": 3,
    "gaussian_sigma": 1.5,
}


def target_rows(tape, spec=None):
    """Return one row per supplied bar for each target, preserving the original bar order.

    All public times are UTC Unix milliseconds. The source bar's close is the decision.
    observation_start_ms includes the earliest past close used to define the label.
    observation_end_ms records its final price observation. available_ms also requires
    publication of the enclosing completed candle. Censored rows never have availability.
    """
    supplied = spec or {}
    unknown = set(supplied) - DEFAULT_SPEC.keys()
    if unknown:
        raise ValueError(f"Unknown target parameters: {', '.join(sorted(unknown))}")
    spec = {**DEFAULT_SPEC, **supplied}
    horizon, window, radius = (
        spec[k] for k in ("horizon_bars", "vol_window", "gaussian_radius")
    )
    mult, sigma = (spec[k] for k in ("barrier_multiplier", "gaussian_sigma"))
    if (
        any(type(n) is not int or n < 1 for n in (horizon, window))
        or type(radius) is not int
        or radius < 0
    ):
        raise ValueError(
            "Require positive integer horizon and vol window, and a nonnegative integer radius"
        )
    if not all(
        isinstance(n, (float, int))
        and not isinstance(n, bool)
        and math.isfinite(n)
        and n > 0
        for n in (mult, sigma)
    ):
        raise ValueError(
            "Volatility multiplier and Gaussian sigma must be positive finite numbers"
        )
    step = tape["step_ms"]
    if type(step) is not int or step != 3_600_000:
        raise ValueError("Targets require an hourly market tape")
    times = [bar["open_ms"] + step for bar in tape["bars"]]
    if any(type(t) is not int or t % step for t in times) or any(
        t <= p for p, t in zip(times, times[1:])
    ):
        raise ValueError("Bar times must increase strictly on a UTC hourly grid")
    if not times:
        return {key: [] for key in TARGETS}
    first = tape.get("start_ms", times[0] - step) + step
    last = tape.get("end_ms", times[-1])
    if first > times[0] or last < times[-1]:
        raise ValueError("A bar lies outside the declared tape")

    candles, closes = {}, {}

    def positive(number):
        return type(number) in (float, int) and math.isfinite(number) and number > 0

    for t, bar in zip(times, tape["bars"]):
        mark = bar.get("mark")
        if not isinstance(mark, (list, tuple)) or len(mark) != 4:
            continue
        if positive(mark[3]):
            closes[t] = mark[3]
        if (
            all(map(positive, mark))
            and mark[2] <= min(mark[0], mark[3]) <= max(mark[0], mark[3]) <= mark[1]
        ):
            candles[t] = mark

    def row(t, start, end, value=None, *, available=None, censor=None, resolution=None):
        return {
            "decision_ms": t,
            "outcome_start_ms": t,
            "observation_start_ms": start,
            "observation_end_ms": end,
            "available_ms": (
                None if censor else (end if available is None else available)
            ),
            "value": value,
            "censor": censor,
            "resolution": resolution,
        }

    def close_window(t, start, end):
        values = []
        for tick in range(start, end + step, step):
            if tick < first:
                return None, row(t, start, t, censor="warmup")
            if tick > last:
                return None, row(t, start, last, censor="right_edge")
            if tick not in closes:
                return None, row(t, start, max(t, tick), censor="gap")
            values.append(closes[tick])
        return values, None

    def first_hit(t):
        start = t - window * step
        prices, error = close_window(t, start, t)
        if error is not None:
            return error
        width = mult * math.sqrt(
            math.fsum(math.log(b / a) ** 2 for a, b in zip(prices, prices[1:])) / window
        )
        low = prices[-1] * math.exp(-width)
        high = prices[-1] * math.exp(width)
        if low >= high:
            return row(t, start, t, censor="zero_volatility")
        for k in range(1, horizon + 1):
            end = t + k * step
            if end > last:
                return row(t, start, last, censor="right_edge")
            if end not in candles:
                return row(t, start, end, censor="gap")
            opened, highest, lowest, _ = candles[end]
            if opened >= high or opened <= low:
                side = 1 if opened >= high else -1
                return row(
                    t, start, end - step, side, available=end, resolution="opening_hit"
                )
            upper = highest >= high
            lower = lowest <= low
            if upper and lower:
                return row(t, start, end, censor="ambiguous_dual_touch")
            if upper or lower:
                return row(t, start, end, 1 if upper else -1, resolution="intrabar_hit")
        return row(t, start, t + horizon * step, 0, resolution="timeout")

    weights = [math.exp(-0.5 * (i / sigma) ** 2) for i in range(-radius, radius + 1)]
    width = len(weights)
    out = {key: [] for key in TARGETS}
    for t in times:
        end = t + horizon * step
        span, error = close_window(t, t, end)
        out["forward_log"].append(
            error
            if error is not None
            else row(
                t, t, end, math.log(span[-1] / span[0]), resolution="fixed_horizon"
            )
        )
        out["first_hit"].append(first_hit(t))
        start, finish = t - radius * step, end + radius * step
        prices, error = close_window(t, start, finish)
        if error is not None:
            out["lowpass_change"].append(error)
        else:
            before = math.fsum(w * p for w, p in zip(weights, prices[:width]))
            after = math.fsum(w * p for w, p in zip(weights, prices[-width:]))
            # The same Gaussian normalization appears in both price levels and cancels in the ratio.
            out["lowpass_change"].append(
                row(
                    t,
                    start,
                    finish,
                    math.log(after / before),
                    resolution="centered_change",
                )
            )
    return out
