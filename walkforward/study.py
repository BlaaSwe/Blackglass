"""Fit point-in-time predictors and issue orders. Economic outcomes are evaluated separately."""

import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from datetime import datetime, timezone

import numpy as np

from targets import TARGETS, target_rows

HOUR = 3_600_000
DAY = 24 * HOUR


def utc(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000)


def digest(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def encode(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")


def write_rows(path, rows):
    with Path(path).open("wb") as file, gzip.GzipFile(
        filename="", fileobj=file, mode="wb", mtime=0
    ) as out:
        for row in rows:
            out.write(encode(row) + b"\n")


def feature_export(binary, tape_path, graph_path, cache):
    """Content-addressed native export. Altering tape bytes, graph or build gives a new cache key."""
    pins = [digest(p) for p in (binary, tape_path, graph_path)]
    key = hashlib.sha256(encode(["numeric-features-v1", *pins])).hexdigest()
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / (key + ".json")
    checksum = cache / (key + ".sha256")
    hit = dest.is_file() and checksum.is_file() and digest(dest) == checksum.read_text().strip()
    if not hit:
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            output = Path(tmp) / "export.json"
            args = [
                str(binary),
                "--strategy",
                "features",
                "--data",
                str(tape_path),
                "--graph",
                str(graph_path),
                "--output",
                str(output),
            ]
            result = subprocess.run(args, capture_output=True, text=True)
            if result.returncode:
                raise ValueError(f"Native feature export failed: {result.stderr.strip()}")
            stamp = Path(tmp) / "export.sha256"
            stamp.write_text(digest(output), encoding="ascii")
            os.replace(output, dest)
            os.replace(stamp, checksum)
    with dest.open(encoding="utf-8") as file:
        exported = json.load(file)
    if (
        exported["provenance"]["market_sha256"] != pins[1]
        or exported["provenance"]["graph_sha256"] != pins[2]
    ):
        raise ValueError("Cached feature export and input revisions disagree")
    return exported["rows"], {"key": key, "cache_hit": hit, "content_sha256": digest(dest)}


def available_feature(observation_end, published_at, decision):
    return observation_end <= decision and published_at <= decision


def known_label(label, cutoff):
    return (
        label["censor"] is None
        and label["value"] is not None
        and label["available_ms"] is not None
        and label["observation_end_ms"] is not None
        and label["observation_end_ms"] <= cutoff
        and label["available_ms"] <= cutoff
    )


def fit_eligible(decision, observation_end, feature_available, label, train_start, fit_time):
    return (
        train_start <= decision < fit_time
        and available_feature(observation_end, feature_available, decision)
        and known_label(label, fit_time)
    )


def prefix(tape, stop):
    end = min(stop, tape["end_ms"])
    return {
        **tape,
        "end_ms": end,
        "bars": [b for b in tape["bars"] if b["open_ms"] < end],
        "funding": [f for f in tape["funding"] if f["time_ms"] < end],
    }


def classify(value, band):
    return int(value > band) - int(value < -band)


def fit_predictor(x, y, target, settings):
    """Ridge on standardized inputs, with an unpenalized intercept in native target units."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    if (
        x.ndim != 2
        or len(y) != len(x)
        or len(y) <= x.shape[1]
        or not np.isfinite(x).all()
        or not np.isfinite(y).all()
    ):
        raise ValueError(f"Insufficient finite fit observations for {target}")
    mu, sd = x.mean(axis=0), x.std(axis=0)
    sd[sd == 0] = 1.0
    z = (x - mu) / sd
    mean = float(y.mean())
    ridge = settings["ridge_lambda"]
    if (
        not np.isfinite(ridge)
        or ridge <= 0
        or any(
            not 0 <= settings[key] <= 1
            for key in ("continuous_label_abs_quantile", "order_abs_prediction_quantile")
        )
    ):
        raise ValueError(
            "Ridge strength must be positive and both training quantiles must be in [0, 1]"
        )
    coef = np.linalg.solve(z.T @ z + len(y) * ridge * np.eye(z.shape[1]), z.T @ (y - mean))
    fitted = mean + z @ coef
    actual_band = (
        0.5
        if target == "first_hit"
        else float(np.quantile(abs(y), settings["continuous_label_abs_quantile"]))
    )
    return {
        "feature_mean": mu.tolist(),
        "feature_sd": sd.tolist(),
        "intercept": mean,
        "coefficients": coef.tolist(),
        "lambda": ridge,
        "target_class_band": actual_band,
        "order_band": float(np.quantile(abs(fitted), settings["order_abs_prediction_quantile"])),
    }


def predict(model, x):
    return model["intercept"] + sum(
        b * ((v - mu) / sd)
        for v, mu, sd, b in zip(
            x, model["feature_mean"], model["feature_sd"], model["coefficients"]
        )
    )


def order_rule(prediction, model):
    return classify(prediction, model["order_band"])


def make_fold(tape, features, cfg, dates):
    train_start, fit, start, end = [
        utc(s) for s in (cfg["train_start"], dates["fit"], dates["start"], dates["end"])
    ]
    if not (train_start < fit < start < end and start - fit == cfg["gap_hours"] * HOUR):
        raise ValueError("Invalid training, elapsed gap or evaluation window")
    # Truncation is also used by the independent prefix check. Production requires full folds.
    actual_end = min(tape["end_ms"], end)
    training = prefix(tape, fit)
    train_targets = target_rows(training, cfg["targets"])
    names = cfg["features"]
    train_log = []
    train_features = {name: [] for name in TARGETS}
    train_y = {name: [] for name in TARGETS}
    train_ids = {name: [] for name in TARGETS}
    if len(features) != len(tape["bars"]):
        raise ValueError("Feature grid length mismatch")
    for i, row in enumerate(features):
        if row["source_open_ms"] != tape["bars"][i]["open_ms"]:
            raise ValueError("Feature grid is not aligned to the tape")
        t = row["source_open_ms"] + HOUR
        if t >= fit:
            break
        values = [row["values"][name] for name in names]
        entry = {
            "decision_ms": t,
            "source_open_ms": row["source_open_ms"],
            "feature_max_available_ms": row["feature_max_available_ms"],
            "targets": {},
        }
        for name in TARGETS:
            lab = train_targets[name][i]
            if lab["decision_ms"] != t:
                raise ValueError("Training label and feature clocks differ")
            used = all(v is not None for v in values) and fit_eligible(
                t, t, row["feature_max_available_ms"], lab, train_start, fit
            )
            entry["targets"][name] = {**lab, "used_in_fit": used}
            if used:
                train_ids[name].append(t)
                train_features[name].append(values)
                train_y[name].append(lab["value"])
        train_log.append(entry)
    models = {n: fit_predictor(train_features[n], train_y[n], n, cfg["model"]) for n in TARGETS}
    strategies = {name: [] for name in (*TARGETS, "ema", "cash", "hold")}
    forecast_rows = []
    for i, row in enumerate(features):
        t = row["source_open_ms"] + HOUR
        if not start <= t < actual_end:
            continue
        if t != tape["bars"][i]["open_ms"] + HOUR:
            raise ValueError("Forecast candle and tape clocks differ")
        available = row["feature_max_available_ms"]
        clock = {
            "source_open_ms": row["source_open_ms"],
            "decision_ms": t,
            "feature_max_available_ms": available,
        }
        x = [row["values"][n] for n in names]
        ready = available_feature(t, available, t) and all(v is not None for v in x)
        observation = {**clock, "features": x, "predictions": {}, "orders": {}}
        if t == start:
            strategies["hold"].append({**clock, "feature_max_available_ms": t, "side": 1})
        for name in TARGETS:
            yhat = predict(models[name], x) if ready else None
            observation["predictions"][name] = yhat
            observation["orders"][name] = order_rule(yhat, models[name]) if ready else None
        observation["orders"]["ema"] = (
            row["values"][cfg["no_fit_node"]] if available_feature(t, available, t) else None
        )
        for name, side in observation["orders"].items():
            if side is not None:
                if side not in (-1, 0, 1):
                    raise ValueError("Invalid signed decision")
                strategies[name].append({**clock, "side": int(side)})
        forecast_rows.append(observation)
    # Outcomes are joined only after the fit, forecasts and signed instructions exist.
    outcomes = target_rows(prefix(tape, actual_end), cfg["targets"])
    for row in forecast_rows:
        i = (row["source_open_ms"] - tape["start_ms"]) // HOUR
        labs = {n: outcomes[n][i] for n in TARGETS}
        for lab in labs.values():
            if lab["decision_ms"] != row["decision_ms"] or (
                lab["value"] is not None and not known_label(lab, actual_end)
            ):
                raise ValueError("Scored label outside the permitted outcome window")
        row["targets"] = labs
    return {
        "models": models,
        "training_ids": train_ids,
        "training_log": train_log,
        "forecasts": forecast_rows,
        "strategies": strategies,
    }


def scored_rows(fold):
    rows = []
    for row in fold["forecasts"]:
        for name in TARGETS:
            pred, label = row["predictions"][name], row["targets"][name]
            if pred is None or label["censor"] is not None or label["value"] is None:
                continue
            model = fold["models"][name]
            rows.append(
                {
                    "name": name,
                    "decision_ms": row["decision_ms"],
                    "raw": label["value"],
                    "prediction": pred,
                    "baseline": model["intercept"],
                    "true_class": classify(label["value"], model["target_class_band"]),
                    "side": row["orders"][name],
                    "ema": row["orders"]["ema"],
                }
            )
    return rows


def predictive_scores(rows):
    ids = {n: {r["decision_ms"] for r in rows if r["name"] == n} for n in TARGETS}
    common = set.intersection(*ids.values())
    result = {}
    for name in TARGETS:
        result[name] = {}
        for cohort in ("own", "matched"):
            chosen = [
                r
                for r in rows
                if r["name"] == name and (cohort == "own" or r["decision_ms"] in common)
            ]
            if not chosen:
                result[name][cohort] = {"n": 0}
                continue
            y, p, base = [
                np.array([r[k] for r in chosen]) for k in ("raw", "prediction", "baseline")
            ]
            sse_base = float(((y - base) ** 2).sum())
            actual = np.array([r["true_class"] for r in chosen])
            classes = sorted(set(actual.tolist()))
            pred_side = np.array([r["side"] for r in chosen])
            counts = {str(c): int((actual == c).sum()) for c in (-1, 0, 1)}
            confusion = [
                [int(((actual == a) & (pred_side == b)).sum()) for b in (-1, 0, 1)]
                for a in (-1, 0, 1)
            ]

            def balanced(key):
                side = np.array([r[key] for r in chosen])
                return float(np.mean([(side[actual == c] == c).mean() for c in classes]))

            result[name][cohort] = {
                "n": len(chosen),
                "counts": counts,
                "confusion_true_by_order": confusion,
                "mae": float(abs(y - p).mean()),
                "rmse": float(np.sqrt(((y - p) ** 2).mean())),
                "oos_r2_vs_train_mean": (
                    1 - float(((y - p) ** 2).sum()) / sse_base if sse_base else None
                ),
                "direction_accuracy": float((pred_side == actual).mean()),
                "balanced_accuracy": balanced("side"),
                "ema_balanced_accuracy": balanced("ema"),
            }
    return result
