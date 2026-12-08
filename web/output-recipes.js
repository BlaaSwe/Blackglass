"use strict";

(() => {
  const bars = (name, label, value, max) => ({name, label, value, min: 1, max, step: 1});
  const band = value => ({name: "band", label: "Neutral band (%)", value, min: 0, max: 1e12, step: "any"});
  const recipes = [
    {
      id: "ema-spread",
      label: "EMA spread",
      description: "Compare fast and slow trailing averages at each bar close. The neutral band defines when the spread has no direction.",
      fields: [bars("fast", "Fast EMA (bars)", 12, 1441), bars("slow", "Slow EMA (bars)", 26, 1441), band(0.1)],
    },
    {
      id: "forward-return",
      label: "Forward return",
      description: "Measure the percentage change from this close to a future close.",
      fields: [bars("horizon", "Horizon (bars)", 4, 1441), band(0.15)],
    },
    {
      id: "first-touch",
      label: "First barrier touched",
      description: "Record the first upper or lower price touch. Zero means timeout. If both touch in one bar, the value is missing.",
      fields: [
        bars("horizon", "Horizon (bars)", 12, 720),
        {name: "up", label: "Upper barrier (%)", value: 1, min: 0.000001, max: 10000, step: "any"},
        {name: "down", label: "Lower barrier (%)", value: 1, min: 0.000001, max: 99.999999, step: "any"},
      ],
    },
    {
      id: "low-pass",
      label: "Low-pass change",
      description: "Measure the forward percentage change between two Gaussian-smoothed closes. It needs the horizon plus the filter radius in future bars.",
      fields: [bars("horizon", "Horizon (bars)", 6, 1441), bars("radius", "Filter radius (bars)", 3, 720), band(0.15)],
    },
  ];

  function create(id, form = {}) {
    const recipe = recipes.find(option => option.id === id);
    if (!recipe) throw new Error("Choose a signal or target recipe.");
    const settings = {};
    for (const field of recipe.fields) {
      const input = Object.hasOwn(form, field.name) ? form[field.name] : field.value;
      const value = typeof input === "number" || (typeof input === "string" && input.trim()) ? Number(input) : NaN;
      if (!Number.isFinite(value) || value < field.min || value > field.max ||
          (field.step === 1 && !Number.isInteger(value))) {
        const type = field.step === 1 ? "a whole number" : "a number";
        throw new Error(field.label + " needs " + type + " from " + field.min + " to " + field.max + ".");
      }
      settings[field.name] = value;
    }

    const nodes = [];
    function add(id, name, op, inputs, params, col, row = 0) {
      nodes.push({id, name, op, inputs, params, x: col * 244, y: row * 150});
      return id;
    }
    const close = add("close", "Close", "source", [], {field: "close"}, 0);
    let node, unit = "%", name = recipe.label;
    const {fast, slow, horizon, radius, up, down} = settings;

    switch (recipe.id) {
      case "ema-spread": {
        if (fast >= slow) throw new Error("The fast EMA window must be shorter than the slow window.");
        const shortAvg = add("recipe-fast", "Fast EMA", "ema", [close], {window: fast}, 1);
        const longAvg = add("recipe-slow", "Slow EMA", "ema", [close], {window: slow}, 1, 1);
        name += " (" + fast + "/" + slow + ")";
        node = add("recipe-spread", name, "pct", [shortAvg, longAvg], {}, 2);
        break;
      }
      case "forward-return": {
        const future = add("recipe-future-close", "Future close", "shift", [close], {bars: horizon}, 1);
        name += " (" + horizon + " bars)";
        node = add("recipe-return", name, "pct", [future, close], {}, 2);
        break;
      }
      case "first-touch": {
        const high = add("high", "High", "source", [], {field: "high"}, 0, 1);
        const low = add("low", "Low", "source", [], {field: "low"}, 0, 2);
        name += " (" + horizon + " bars)";
        unit = "class";
        node = add("recipe-first-touch", name, "triple_barrier", [close, high, low], {horizon, up, down}, 1, 1);
        break;
      }
      case "low-pass": {
        const smooth = add("recipe-gaussian", "Centered Gaussian", "gauss", [close], {radius}, 1);
        const future = add("recipe-future-gaussian", "Future smoothed close", "shift", [smooth], {bars: horizon}, 2);
        name += " (" + horizon + " bars, radius " + radius + ")";
        node = add("recipe-low-pass", name, "pct", [future, smooth], {}, 3);
        break;
      }
    }
    const role = recipe.id === "ema-spread" ? "entry" : "target";
    return {version: 1, name, nodes, outputs: [{node, name, unit, role, band: settings.band ?? 0}]};
  }

  const api = {recipes, create};
  if (typeof window !== "undefined") window.QuantOutputRecipes = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
