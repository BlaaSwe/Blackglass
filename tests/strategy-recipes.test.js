"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const {create, list} = require("../web/strategy-recipes.js");

function assertCrossing(nodes, direction, value, level) {
  const [comparison, previous, one, previouslyFalse, event] = nodes;
  assert.deepEqual(comparison.inputs, direction === "above" ? [value, level] : [level, value]);
  assert.equal(comparison.op, "gt");
  assert.equal(previous.op, "shift");
  assert.deepEqual(previous.inputs, [comparison.id]);
  assert.equal(previous.params.bars, -1);
  assert.equal(one.params.value, 1);
  assert.equal(previouslyFalse.op, "gt");
  assert.deepEqual(previouslyFalse.inputs, [one.id, previous.id]);
  assert.equal(event.op, "and");
  assert.deepEqual(event.inputs, [comparison.id, previouslyFalse.id]);
}

test("EMA direction thresholds the signed fast-over-slow spread with no delay", () => {
  const graph = create("ema-direction", {fast: "4", slow: 12, band: ".4"});
  const [close, fast, slow, spread, direction] = graph.nodes;
  assert.deepEqual([fast.params.window, slow.params.window], [4, 12]);
  assert.deepEqual(fast.inputs, [close.id]);
  assert.deepEqual(slow.inputs, [close.id]);
  assert.equal(spread.op, "pct");
  assert.deepEqual(spread.inputs, [fast.id, slow.id]);
  assert.equal(direction.op, "threshold");
  assert.equal(direction.params.band, 0.4);
  assert.deepEqual(graph.outputs, [{node: direction.id, name: "EMA direction", role: "entry", unit: "side", band: 0}]);
});

test("EMA exits request one exit on the crossing bar", () => {
  for (const direction of ["above", "below"]) {
    const graph = create("ema-cross-" + direction, {window: 30});
    const [close, ema, ...nodes] = graph.nodes;
    assert.equal(ema.params.window, 30);
    assertCrossing(nodes, direction, close.id, ema.id);
    assert.equal(graph.outputs[0].node, nodes.at(-1).id);
    assert.equal(graph.outputs[0].role, "exit");
    assert.equal(graph.outputs[0].band, 0);
  }
});

test("entry threshold uses a calculated series and emits a signed entry", () => {
  const graph = {nodes: [{id: "calculation", name: "My calculation"}]};
  const long = create("signal-threshold", {series: "calculation", level: 2}, graph);
  const [level, signal] = long.nodes;
  assert.equal(level.params.value, 2);
  assert.equal(signal.op, "gt");
  assert.deepEqual(signal.inputs, ["calculation", level.id]);
  assert.deepEqual(long.outputs, [{node: signal.id, name: "Entry signal", role: "entry", unit: "side", band: 0}]);
  const short = create("signal-threshold", {series: "calculation", direction: "below", side: "short"}, graph);
  const [zero, comparison, signed] = short.nodes;
  assert.deepEqual(comparison.inputs, [zero.id, "calculation"]);
  assert.equal(signed.op, "scale");
  assert.deepEqual(signed.inputs, [comparison.id]);
  assert.equal(signed.params.factor, -1);
  assert.equal(short.outputs[0].node, signed.id);
});

test("threshold uses the existing series without colliding and supports a sustained exit", () => {
  const existing = {nodes: [{id: "rule-level", name: "Correlation"}, {id: "rule-exit"}]};
  const fields = list("exit", existing).find(recipe => recipe.id === "series-threshold").fields;
  assert.deepEqual(fields[0].choices.map(option => option.value), ["rule-level", "rule-exit"]);
  const input = {series: "rule-level", level: .3, direction: "below"};
  const branch = create("series-threshold", input, existing);
  const [level, ...nodes] = branch.nodes;
  assert.equal(level.params.value, .3);
  assertCrossing(nodes, "below", "rule-level", level.id);
  assert.ok(branch.nodes.every(node => !existing.nodes.some(other => other.id === node.id)));
  const sustained = create("series-threshold", {...input, trigger: "condition"}, existing);
  assert.deepEqual(sustained.nodes.map(node => node.op), ["const", "gt"]);
  assert.deepEqual(sustained.nodes[1].inputs, [sustained.nodes[0].id, "rule-level"]);
});

test("compound entries compare live series and fixed levels before combining all conditions", () => {
  const graph = {nodes: ["fast", "slow", "rsi", "volume", "volume-mean", "rule-combine-2"].map(id => ({id}))};
  const branch = create("signal-threshold", {
    series: "fast", compare_series: "slow", level: "",
    conditions: [
      {series: "rsi", direction: "below", level: "65"},
      {series: "volume", direction: "above", compare_series: "volume-mean"},
    ],
  }, graph);
  const [trend, level, rsi, volume, firstTwo, all] = branch.nodes;
  assert.deepEqual(branch.nodes.map(node => node.op), ["gt", "const", "gt", "gt", "and", "and"]);
  assert.deepEqual(trend.inputs, ["fast", "slow"]);
  assert.equal(level.params.value, 65);
  assert.deepEqual(rsi.inputs, [level.id, "rsi"]);
  assert.deepEqual(volume.inputs, ["volume", "volume-mean"]);
  assert.deepEqual(firstTwo.inputs, [trend.id, rsi.id]);
  assert.notEqual(firstTwo.id, "rule-combine-2");
  assert.deepEqual(all.inputs, [firstTwo.id, volume.id]);
  assert.equal(branch.outputs[0].node, all.id);
  assert.equal(branch.outputs[0].role, "entry");
});

test("crossing compares the complete OR to its previous bar before applying a short sign", () => {
  const graph = {nodes: ["fast", "slow", "rsi"].map(id => ({id}))};
  const settings = {series: "fast", direction: "below", compare_series: "slow",
    conditions: [{series: "rsi", direction: "above", level: 75}], match: "any", trigger: "crossing"};
  const short = create("signal-threshold", {...settings, side: "short"}, graph);
  const [trend, , rsi, either, previous, truth, previouslyFalse, edge, signal] = short.nodes;
  assert.deepEqual(short.nodes.map(node => node.op), ["gt", "const", "gt", "or", "shift", "const", "gt", "and", "scale"]);
  assert.deepEqual(trend.inputs, ["slow", "fast"]);
  assert.deepEqual(either.inputs, [trend.id, rsi.id]);
  assert.deepEqual(previous.inputs, [either.id]);
  assert.deepEqual(previous.params, {bars: -1});
  assert.deepEqual(previouslyFalse.inputs, [truth.id, previous.id]);
  assert.deepEqual(edge.inputs, [either.id, previouslyFalse.id]);
  assert.deepEqual(signal.inputs, [edge.id]);
  assert.deepEqual(signal.params, {factor: -1});
  assert.equal(short.outputs[0].node, signal.id);

  const exit = create("series-threshold", settings, graph);
  assert.deepEqual(exit.nodes.map(node => node.op), short.nodes.slice(0, -1).map(node => node.op));
  assert.equal(exit.outputs[0].node, exit.nodes.at(-1).id);
  assert.equal(exit.outputs[0].role, "exit");
});

test("malformed and oversized conditions are rejected before inserting a branch", () => {
  const graph = {nodes: [{id: "a"}, {id: "b"}]};
  const settings = {series: "a", level: 0};
  for (const [invalid, error] of [
    [{compare_series: ""}, /comparison series for condition 1/],
    [{compare_series: "missing"}, /comparison series for condition 1/],
    [{level: ""}, /Condition 1 level/],
    [{conditions: {}}, /must be a list/],
    [{conditions: [null]}, /Condition 2 must specify/],
    [{conditions: [{series: "missing", direction: "below", level: 1}]}, /series for condition 2/],
    [{conditions: [{series: "b", direction: "equal", level: 1}]}, /Above or Below for condition 2/],
    [{conditions: [{series: "b", direction: "above", compare_series: "missing"}]}, /comparison series for condition 2/],
    [{conditions: [{series: "b", direction: "above", compare_series: "a", level: 0}]}, /level or a comparison series/],
    [{conditions: [{series: "b", direction: "above"}]}, /Condition 2 level/],
    [{conditions: [{series: "b", direction: "above", level: " "}]}, /Condition 2 level/],
    [{match: "none"}, /all or any/],
    [{trigger: "falling"}, /when the rule fires/],
    [{conditions: Array(50).fill({series: "b", direction: "above", level: 0})}, /exceeds 96/],
  ]) {
    assert.throws(() => create("signal-threshold", {...settings, ...invalid}, graph), error);
  }
  const full = {nodes: Array.from({length: 95}, (_, index) => ({id: "x" + index}))};
  assert.throws(() => create("signal-threshold", {series: "x0", level: 0}, full), /exceeds 96/);
  assert.equal(create("signal-threshold", {series: "x0", compare_series: "x1"}, full).nodes.length, 1);
});

test("stop recipes output the units consumed by Backtest", () => {
  const initial = create("initial-range-distance", {window: 10, multiple: 2});
  const [high, low, range, mean, scale] = initial.nodes;
  assert.deepEqual([high.params.field, low.params.field], ["high", "low"]);
  assert.deepEqual(range.inputs, [high.id, low.id]);
  assert.deepEqual(mean.params, {window: 10});
  assert.deepEqual(scale.params, {factor: 2});
  assert.equal(initial.outputs[0].unit, "distance");
  assert.equal(initial.outputs[0].role, "initial_stop");
  for (const [field, operator] of [["low", "min"], ["high", "max"]]) {
    const trail = create("range-trail-" + field, {window: 10});
    assert.equal(trail.nodes[0].params.field, field);
    assert.equal(trail.nodes[1].op, operator);
    assert.equal(trail.nodes[1].params.window, 10);
    assert.equal(trail.outputs[0].unit, "price");
    assert.equal(trail.outputs[0].role, "trail_stop");
  }
});

test("invalid inputs do not build a partial strategy rule", () => {
  assert.throws(() => create("unknown"), /Choose a strategy rule/);
  assert.throws(() => create("ema-direction", {fast: 12, slow: 12}), /shorter/);
  assert.throws(() => create("ema-cross-below", {window: 2.5}), /whole number/);
  assert.throws(() => create("ema-cross-above", {window: " "}), /whole number/);
  assert.throws(() => create("initial-range-distance", {multiple: 0}), /0.01/);
  assert.throws(() => create("series-threshold"), /series already in the graph/);
  assert.throws(() => create("series-threshold", {series: "missing"}, {nodes: [{id: "valid"}]}), /series already in the graph/);
  assert.throws(() => create("series-threshold", {direction: "left"}, {nodes: [{id: "valid"}]}), /Direction/);
});
