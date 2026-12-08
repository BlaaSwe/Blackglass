"use strict";

(() => {
  const bars = (name, label, value, max = 1441) => ({name, label, value, min: 1, max, step: 1});
  const number = (name, label, value, min, max) => ({name, label, value, min, max, step: "any"});
  const choice = (name, label, value, choices) => ({
    name, label, value, choices: choices.map(([value, label]) => ({value, label})),
  });
  const recipes = [
    {
      id: "ema-direction", role: "entry", label: "EMA direction",
      description: "Go long when the fast EMA is above the slow EMA and short when it is below. The neutral band suppresses small spreads.",
      fields: [bars("fast", "Fast EMA (bars)", 12), bars("slow", "Slow EMA (bars)", 26),
        number("band", "Neutral band (%)", 0.1, 0, 1e12)],
    },
    {
      id: "signal-threshold", role: "entry", label: "Series threshold",
      description: "Request a long or short entry when a series is above or below a level.",
      fields: [
        {name: "series", label: "Series"},
        choice("direction", "When series is", "above", [["above", "Above"], ["below", "Below"]]),
        number("level", "Level", 0, -1e12, 1e12),
        choice("side", "Position when condition is true", "long", [["long", "Long"], ["short", "Short (perpetual replay)"]]),
      ],
    },
    ...["below", "above"].map(direction => ({
      id: "ema-cross-" + direction, role: "exit", label: "Close crosses " + direction + " EMA",
      description: "Request an exit once when the close crosses " + direction + " its trailing average.",
      fields: [bars("window", "EMA window (bars)", 20)],
    })),
    {
      id: "series-threshold", role: "exit", label: "Series threshold",
      description: "Request an exit when a graph series passes a level. Choose a one-bar crossing or a condition that stays active.",
      fields: [
        {name: "series", label: "Series"},
        choice("direction", "Direction", "below", [["below", "Below"], ["above", "Above"]]),
        number("level", "Level", 0, -1e12, 1e12),
        choice("trigger", "Fire", "crossing", [["crossing", "On crossing"], ["condition", "While condition is true"]]),
      ],
    },
    {
      id: "initial-range-distance", role: "initial_stop", label: "Average range distance",
      description: "Set the initial distance from the fill using a multiple of the trailing average high-to-low range.",
      fields: [bars("window", "Range window (bars)", 14, 2883), number("multiple", "Range multiplier", 2, 0.01, 100)],
    },
    {
      id: "range-trail-low", role: "trail_stop", label: "Rolling low trail",
      description: "Use the recent low as a trailing price level for long positions.",
      fields: [bars("window", "Range window (bars)", 20, 2883)],
    },
    {
      id: "range-trail-high", role: "trail_stop", label: "Rolling high trail",
      description: "Use the recent high as a trailing price level for short positions.",
      fields: [bars("window", "Range window (bars)", 20, 2883)],
    },
  ];

  function list(role, graph = {}, labelNode = node => node.name || node.id) {
    return recipes.filter(recipe => recipe.role === role).map(recipe => ({
      ...recipe,
      fields: recipe.fields.map(field => {
        if (field.name === "series") {
          const choices = (graph.nodes || []).map(node => {
            const label = labelNode(node);
            return {value: node.id, label: label === node.id ? label : label + " (" + node.id + ")"};
          });
          return {...field, choices, value: choices[0]?.value || ""};
        }
        return {...field, ...(field.choices && {choices: field.choices.map(option => ({...option}))})};
      }),
    }));
  }

  function readField(field, input) {
    if (field.choices) {
      if (!field.choices.some(option => input === option.value))
        throw new Error(field.name === "series" ? "Choose a series already in the graph." : "Choose a value for " + field.label + ".");
      return input;
    }
    const value = typeof input === "number" || (typeof input === "string" && input.trim()) ? Number(input) : NaN;
    if (!Number.isFinite(value) || value < field.min || value > field.max ||
        (field.step === 1 && !Number.isInteger(value))) {
      throw new Error(field.label + " needs " + (field.step === 1 ? "a whole number" : "a number") +
        " from " + field.min + " to " + field.max + ".");
    }
    return value;
  }

  function create(id, settings = {}, graph = {}) {
    const role = recipes.find(recipe => recipe.id === id)?.role;
    if (!role) throw new Error("Choose a strategy rule.");
    const recipe = list(role, graph).find(recipe => recipe.id === id);
    const grouped = id === "signal-threshold" || id === "series-threshold";
    const setting = (key, fallback) => Object.hasOwn(settings, key) ? settings[key] : fallback;
    const values = {};
    for (const field of recipe.fields) {
      if (grouped && field.name === "level") continue;
      values[field.name] = readField(field, setting(field.name, field.value));
    }

    const nodes = [], occupied = new Set((graph.nodes || []).map(node => node.id));
    const graphSize = (graph.nodes || []).length;
    function add(key, name, op, inputs, params, col, row = 0) {
      const base = "rule-" + key;
      let id = base, version = 2;
      while (occupied.has(id)) id = base + "-" + version++;
      occupied.add(id);
      nodes.push({id, name, op, inputs, params, x: col * 244, y: row * 150});
      return id;
    }
    const market = (field, row = 0) => add(field, field[0].toUpperCase() + field.slice(1), "source", [], {field}, 0, row);
    const average = (price, key, name, window, row = 0) => add(key, name, "ema", [price], {window}, 1, row);
    const compareInputs = (series, threshold, direction) => direction === "above" ? [series, threshold] : [threshold, series];

    function crossing(condition, key, name, col, row = 0) {
      const prior = add("prior-condition", "Previous condition", "shift", [condition], {bars: -1}, col + 1, row);
      const one = add("one", "True", "const", [], {value: 1}, col + 1, row + 1);
      const priorFalse = add("prior-false", "Previously inactive", "gt", [one, prior], {}, col + 2, row);
      // Both inputs are required by `and`, so a missing previous bar cannot trigger an edge.
      return add(key, name, "and", [condition, priorFalse], {}, col + 3, row);
    }

    function conditionOutput(name) {
      const extras = setting("conditions", []);
      if (!Array.isArray(extras)) throw new Error("Additional conditions must be a list.");
      if (graphSize + 1 + 2 * extras.length > 96)
        throw new Error("The combined graph exceeds 96 nodes.");
      const match = setting("match", "all");
      if (match !== "all" && match !== "any") throw new Error("Choose whether all or any conditions must be true.");
      const trigger = setting("trigger", values.trigger ?? "condition");
      if (trigger !== "condition" && trigger !== "crossing") throw new Error("Choose when the rule fires.");
      const levelField = recipe.fields.find(field => field.name === "level");
      function operand(input, number, numericLevel) {
        if (Object.hasOwn(input, "compare_series")) {
          if (!occupied.has(input.compare_series))
            throw new Error("Choose an existing comparison series for condition " + number + ".");
          return {compare: input.compare_series};
        }
        return {level: readField({...levelField, label: "Condition " + number + " level"}, numericLevel)};
      }
      const conditions = [
        {series: values.series, direction: values.direction, ...operand(settings, 1, setting("level", levelField.value))},
        ...Array.from(extras, (condition, index) => {
          const number = index + 2;
          if (!condition || typeof condition !== "object" || Array.isArray(condition))
            throw new Error("Condition " + number + " must specify a series, direction, and level or comparison series.");
          if (!occupied.has(condition.series)) throw new Error("Choose an existing series for condition " + number + ".");
          if (condition.direction !== "above" && condition.direction !== "below")
            throw new Error("Choose Above or Below for condition " + number + ".");
          if (Object.hasOwn(condition, "compare_series") && Object.hasOwn(condition, "level"))
            throw new Error("Choose a level or a comparison series for condition " + number + ".");
          return {series: condition.series, direction: condition.direction, ...operand(condition, number, condition.level)};
        }),
      ];
      const isShort = values.side === "short";
      const onCrossing = trigger === "crossing";
      const outputKey = role;
      const direct = !isShort && !onCrossing;
      const multiple = conditions.length > 1;
      const parts = conditions.map(({series, direction, compare, level}, index) => {
        const suffix = index === 0 ? "" : "-" + (index + 1);
        const threshold = compare ?? add("level" + suffix, multiple ? "Threshold level " + (index + 1) : "Threshold level",
          "const", [], {value: level}, 1, multiple ? index : 1);
        const output = !multiple && direct;
        const label = multiple ? "Comparison " + (index + 1) + " · " + direction : "Comparison";
        return add(output ? outputKey : "condition" + suffix, output ? name : label, "gt",
          compareInputs(series, threshold, direction), {}, 2, index);
      });
      let condition = parts[0];
      const col = multiple ? 3 : 2;
      const row = parts.length - 1;
      for (let index = 1; index < parts.length; index++) {
        const output = index === row && direct;
        const label = (match === "all" ? "All" : "Any") + " of first " + (index + 1) + " conditions";
        condition = add(output ? outputKey : "combine-" + (index + 1), output ? name : label,
          match === "all" ? "and" : "or", [condition, parts[index]], {}, col, index);
      }
      if (onCrossing) condition = crossing(condition, isShort ? "crossing" : outputKey,
        isShort ? "Condition turns true" : name, col, row);
      if (isShort) condition = add(outputKey, name, "scale", [condition], {factor: -1},
        col + (onCrossing ? 4 : 1), row);
      if (graphSize + nodes.length > 96) throw new Error("The combined graph exceeds 96 nodes.");
      return condition;
    }

    let node, name = recipe.label, unit = "side";
    if (id === "ema-direction") {
      const {fast, slow, band} = values;
      if (fast >= slow) throw new Error("The fast EMA window must be shorter than the slow window.");
      const close = market("close");
      const fastAvg = average(close, "fast-ema", "Fast EMA", fast);
      const slowAvg = average(close, "slow-ema", "Slow EMA", slow, 1);
      const spread = add("spread", "EMA spread", "pct", [fastAvg, slowAvg], {}, 2);
      node = add("entry", recipe.label, "threshold", [spread], {band}, 3);
    } else if (grouped) {
      name = role === "entry" ? "Entry signal" : "Exit condition";
      unit = role === "entry" ? "side" : "condition";
      node = conditionOutput(name);
    } else if (role === "exit") {
      unit = "condition";
      const close = market("close");
      const ema = average(close, "ema", "Exit EMA", values.window);
      const condition = add("condition", "Comparison", "gt",
        compareInputs(close, ema, id === "ema-cross-below" ? "below" : "above"), {}, 2);
      node = crossing(condition, "exit", name, 2);
    } else if (role === "initial_stop") {
      unit = "distance";
      const high = market("high"), low = market("low", 1);
      const range = add("range", "High-to-low range", "sub", [high, low], {}, 1);
      const mean = add("range-mean", "Average range", "mean", [range], {window: values.window}, 2);
      node = add("initial-stop", recipe.label, "scale", [mean], {factor: values.multiple}, 3);
    } else {
      unit = "price";
      const field = id === "range-trail-low" ? "low" : "high";
      node = add("trailing-stop", recipe.label, field === "low" ? "min" : "max", [market(field)], {window: values.window}, 1);
    }
    return {version: 1, name, nodes, outputs: [{node, name, role, unit, band: 0}]};
  }

  const api = {list, create};
  if (typeof window !== "undefined") window.QuantStrategyRecipes = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
