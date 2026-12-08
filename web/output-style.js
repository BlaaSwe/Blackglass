"use strict";
(() => {
  const roles = {
    indicator: {label: "Indicator", color: "#91b5d3"},
    entry: {label: "Entry signal", color: "#55bba9"},
    exit: {label: "Exit condition", color: "#e4b574"},
    initial_stop: {label: "Initial stop", color: "#e48177"},
    trail_stop: {label: "Trailing stop", color: "#e48177"},
    target: {label: "Research target", color: "#ac9fc1"},
  };
  const validColor = value => typeof value === "string" && /^#[\da-f]{6}$/i.test(value);
  const role = key => Object.hasOwn(roles, key) ? roles[key] : undefined;
  const color = output => validColor(output?.color) ? output.color : role(output?.role)?.color;
  const api = {roles, role, color, validColor};
  if (typeof window !== "undefined") window.QuantOutputStyle = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
