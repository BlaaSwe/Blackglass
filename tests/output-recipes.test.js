"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const {recipes, create} = require("../web/output-recipes.js");

test("recipe defaults build independent branches with resolved ports", () => {
  for (const recipe of recipes) {
    const graph = create(recipe.id);
    assert.equal(graph.version, 1);
    const seen = new Set();
    for (const node of graph.nodes) {
      assert.ok(!seen.has(node.id));
      assert.ok(node.inputs.every(input => seen.has(input)));
      assert.ok(Number.isFinite(node.x) && Number.isFinite(node.y));
      seen.add(node.id);
    }
    assert.equal(graph.outputs.length, 1);
    assert.ok(seen.has(graph.outputs[0].node));
    graph.nodes[0].params.field = "volume";
    assert.equal(create(recipe.id).nodes[0].params.field, "close");
  }
});

test("EMA uses the fast average as percent change numerator and the slow average as base", () => {
  const graph = create("ema-spread", {fast: "4", slow: 12, band: 0.125});
  const [close, fast, slow, spread] = graph.nodes;
  assert.deepEqual([fast.params.window, slow.params.window], [4, 12]);
  assert.deepEqual(fast.inputs, [close.id]);
  assert.deepEqual(slow.inputs, [close.id]);
  assert.deepEqual(spread.inputs, [fast.id, slow.id]);
  assert.equal(graph.outputs[0].band, 0.125);
});

test("forward and low-pass change preserve baseline and horizon", () => {
  const graph = create("forward-return", {horizon: "20"});
  const [close, future, ret] = graph.nodes;
  assert.equal(future.params.bars, 20);
  assert.deepEqual(ret.inputs, [future.id, close.id]);
  const smoothChange = create("low-pass", {horizon: 20, radius: 11, band: 0});
  const [, smooth, shifted, change] = smoothChange.nodes;
  assert.equal(smooth.op, "gauss");
  assert.equal(smooth.params.radius, 11);
  assert.equal(shifted.params.bars, 20);
  assert.deepEqual(change.inputs, [shifted.id, smooth.id]);
  assert.equal(smoothChange.outputs[0].band, 0);
});

test("first touch passes actual market extrema and asymmetric barriers", () => {
  const graph = create("first-touch", {horizon: 30, up: 0.7, down: 0.5});
  const barrier = graph.nodes.at(-1);
  assert.equal(barrier.op, "triple_barrier");
  assert.deepEqual(barrier.inputs, ["close", "high", "low"]);
  assert.deepEqual(barrier.params, {horizon: 30, up: 0.7, down: 0.5});
  assert.equal(graph.outputs[0].unit, "class");
});

test("rejects unavailable recipes, bad windows, empty inputs and invalid barriers", () => {
  assert.throws(() => create("unknown"), /Choose a signal or target/);
  assert.throws(() => create("ema-spread", {fast: 12, slow: 12}), /shorter/);
  assert.throws(() => create("first-touch", {horizon: 721}), /720/);
  assert.throws(() => create("first-touch", {down: 100}), /99.999999/);
  assert.throws(() => create("forward-return", {band: -0.1}), /Neutral band/);
  assert.throws(() => create("forward-return", {horizon: " "}), /whole number/);
  assert.throws(() => create("low-pass", {radius: 2.5}), /whole number/);
});
