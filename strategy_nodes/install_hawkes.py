"""Install the VolatilityHawkes research graph through Quant Lab's local API."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quant import APIError, Client, DEFAULT_URL

ID = "btc-1h-volatility-hawkes"
FORMULAS = {
    "ql-log-candle-range": ("Log candle range", ["high", "low"],
                            "log(high) - log(low)", "Log high minus log low."),
    "ql-log-true-range": ("Log true range", ["high", "low", "close"],
                          "maximum(log(high) - log(low), maximum(abs(log(high) - lag(log(close), 1)), abs(log(low) - lag(log(close), 1))))",
                          "Largest log range including the last completed close. First or missing previous close abstains."),
    "ql-cross-above": ("Cross above a moving threshold", ["value", "level"],
                       "value > level && lag(value, 1) <= lag(level, 1)",
                       "One-bar event when the series crosses from at/below into strictly above."),
    "ql-anchor-return": ("Return from event anchor", ["price", "anchor"],
                         "log(price / anchor)", "Log change from the last sampled event price."),
    "ql-hawkes-side-event": ("Hawkes breakout side", ["crossing", "move"],
                             "where(crossing, where(move > 0, 1, -1), missing())",
                             "On upper crossing only, direction from the last quiet close. Flat move gives short, as upstream."),
}


def definition(value):
    name, inputs, expression, description = value
    return dict(name=name, inputs=inputs, params=[], expression=expression,
                description=description, unit="", band=0)


def make_graph():
    nodes = []
    def add(key, name, op, inputs, col, row, **params):
        nodes.append(dict(id=key, name=name, op=op, inputs=inputs, params=params,
                          x=col*250, y=row*105))
    def fx(key, name, op, inputs, col, row):
        add(key, name, f"user.ql-{op}.v1", inputs, col, row)

    for i, field in enumerate(("high", "low", "close")):
        add(field, field.title(), "source", [], 0, i, field=field)
    fx("log_range", "Log candle range", "log-candle-range", ["high","low"], 1, 0)
    fx("true_range", "Log true range", "log-true-range", ["high","low","close"], 1, 1)
    add("atr", "Adjusted log ATR", "adjusted_rma", ["true_range"], 2, 1, window=336)
    add("norm_range", "ATR-normalized range", "div", ["log_range","atr"], 3, 0)
    add("vol", "Hawkes volatility", "exponential_accumulator", ["norm_range"], 4, 0, kappa=0.1)
    add("quiet", "Quiet threshold (5%)", "rolling_quantile", ["vol"], 5, 0, window=168, quantile=0.05)
    add("burst", "Burst threshold (95%)", "rolling_quantile", ["vol"], 5, 1, window=168, quantile=0.95)
    add("reset", "Below quiet threshold", "gt", ["quiet","vol"], 6, 0)
    fx("crossing", "Upper threshold crossing", "cross-above", ["vol","burst"], 6, 1)
    add("anchor", "Last quiet close", "sample_on_event", ["close","reset"], 7, 0)
    fx("move", "Return since quiet close", "anchor-return", ["close","anchor"], 8, 0)
    fx("side", "Breakout side update", "hawkes-side-event", ["crossing","move"], 9, 1)
    add("position", "Held long / flat / short", "latch_until_reset", ["side","reset"], 10, 0)
    outputs = [("position","Hawkes long / flat / short",""), ("vol","Hawkes volatility",""),
               ("quiet","Quiet threshold (5%)",""), ("burst","Burst threshold (95%)",""),
               ("norm_range","Normalized range",""), ("atr","Log ATR",""),
               ("anchor","Last quiet close","USDT"), ("move","Return since quiet close","log return"),
               ("reset","Quiet reset",""), ("crossing","Upper crossing","")]
    return dict(name="BTC 1h | Volatility Hawkes", version=1, nodes=nodes,
                custom_nodes={f"user.{key}.v1": definition(value) for key,value in FORMULAS.items()},
                outputs=[dict(node=n, name=label, unit=unit, band=0) for n,label,unit in outputs])


def get_optional(client, path):
    try:
        return client.call(path)
    except APIError as exc:
        if exc.status != 404:
            raise
        return None


def install(client):
    native = {"adjusted_rma", "exponential_accumulator", "rolling_quantile",
              "sample_on_event", "latch_until_reset"}
    assert native <= {row["op"] for row in client.call("/api/catalog")}, "Rebuild Quant Lab first."
    ep = f"/api/experiments/{ID}"
    graph = make_graph()
    existing = get_optional(client, ep)
    if existing is not None and existing["graph"] != graph:
        raise ValueError(f"{ID} already exists with edits; refusing to overwrite it.")
    for key, value in FORMULAS.items():
        path = f"/api/nodes/{key}"
        expected = definition(value)
        existing_node = get_optional(client, path + "/1")
        if existing_node is None:
            client.call(path, dict(expected_revision=0, definition=expected), "PUT")
        elif existing_node["definition"] != expected:
            raise ValueError(f"Existing version differs for {key}; refusing to overwrite it.")
    validated = client.call("/api/validate", {"graph": graph})
    if existing is None:
        existing = client.call(ep, dict(expected_revision=0, graph=graph), "PUT")
    return dict(id=ID, revision=existing["revision"], validated=validated)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    print(json.dumps(install(Client(parser.parse_args().url))))
