"use strict";
(() => {
  async function recording(api, id) {
    const url = "/api/runs/" + encodeURIComponent(id);
    const record = await api(url + "/manifest");
    record.readWindow = (start, end, outputs, signal) =>
      api(url + "/window", {start, end, outputs}, "POST", signal);
    return record;
  }
  // All panes following the current preview share its exact rows and output arrays.
  function feed({ market, api, currentLabel }) {
    let latest = null, active = false;
    const followers = new Set();
    const wake = new Set(), reading = new Map();
    function setActive(value) {
      if (value === active) return;
      active = value;
      if (active) for (const load of wake) load();
    }
    function setResult(value) {
      latest = value;
      for (const update of followers) update(value);
    }
    let listing = null;
    function runs() {
      if (!listing) listing = api("/api/runs").finally(() => { listing = null; });
      return listing;
    }
    function readRun(id) {
      if (!reading.has(id)) reading.set(id, recording(api, id).finally(() => reading.delete(id)));
      return reading.get(id);
    }
    function pane(kind, body, { settings, saveSettings }) {
      let config = { ...settings }, ticket = 0, dead = false;
      function save(patch) {
        config = { ...config, ...patch };
        saveSettings(config);
      }
      const source = document.createElement("select"), bar = document.createElement("label");
      bar.className = "pane-chart-source";
      bar.append("Source ", source);
      source.setAttribute("aria-label", "Chart data source");
      source.add(new Option(currentLabel, ""));
      let runId = typeof config.runId === "string" && /^[a-zA-Z0-9_-]+$/.test(config.runId) ? config.runId : "";
      if (runId) source.add(new Option(runId, runId));
      source.value = runId;
      const status = document.createElement("span");
      status.setAttribute("role", "status");
      bar.append(status);
      const host = document.createElement("div");
      host.className = "pane-chart-host";
      body.append(bar, host);
      const chart = QuantCharts.mount(host, market, {
        kind, settings: config, onSettingsChange: save,
      });
      const displayCurrent = (value) => { if (!runId) chart.setResult(value); };
      followers.add(displayCurrent);
      async function displaySource() {
        const seq = ++ticket;
        body.dataset.chartSource = runId ? "recorded" : "current";
        status.textContent = "";
        if (!runId) { chart.setResult(latest); return; }
        chart.setResult(null);
        status.textContent = "Loading run…";
        try {
          const result = await readRun(runId);
          if (dead || seq !== ticket) return;
          source.selectedOptions[0].textContent = runLabel(result.graph?.name, result.created_at, runId);
          chart.setResult(result);
          status.textContent = "";
        } catch (e) {
          if (!dead && seq === ticket) status.textContent = "Run unavailable · " + e.message;
        }
      }
      function runLabel(name, stamp, id) {
        const utc = Number.isFinite(stamp) ? new Date(stamp * 1000).toISOString().slice(0, 16).replace("T", " ") : "";
        return [name || "Recorded run", utc && utc + " UTC", id].filter(Boolean).join(" · ");
      }
      async function listSources() {
        try {
          const data = await runs();
          if (dead) return;
          const options = data.runs.map(r => new Option(runLabel(r.name, r.created_at, r.id), r.id));
          if (runId && !options.some(o => o.value === runId)) options.push(new Option(runId, runId));
          source.replaceChildren(new Option(currentLabel, ""), ...options);
          source.value = runId;
        } catch (e) { if (!dead) status.textContent = e.message; }
      }
      source.addEventListener("focus", listSources);
      source.onchange = () => { runId = source.value; save({ runId }); displaySource(); };
      function start() {
        wake.delete(start);
        displaySource();
        listSources();
      }
      if (active) start(); else wake.add(start);
      return { destroy() { dead = true; wake.delete(start); followers.delete(displayCurrent); chart.destroy(); } };
    }
    const types = Object.fromEntries([
      ["chart-extra", "Price & signals", "all"], ["price", "Price chart", "price"], ["signals", "Signal chart", "signals"],
    ].map(([key, label, kind]) => [key, { label, width: 6, height: 11,
      create: (body, ctx) => pane(kind, body, ctx) }]));
    return { types, setResult, setActive };
  }
  // A native pane keeps its mounted controller while layouts move, hide or restore its DOM.
  function bindPrimary(host, market, options = {}) {
    let grid, activePane, signature = "";
    const chart = QuantCharts.mount(host, market, {
      ...options, onSettingsChange: patch => {
        if (!grid) return;
        grid.saveSettings("chart", patch);
        signature = JSON.stringify(grid.settings("chart") || {});
      },
    });
    function sync(layout) {
      if (!layout) return;
      grid = layout;
      const pane = grid.active().panes.find(p => p.type === "chart");
      const current = JSON.stringify(pane?.settings || {});
      if (pane?.id === activePane && signature === current) return;
      activePane = pane?.id;
      signature = current;
      chart.applySettings(pane?.settings || {});
    }
    return {chart, sync};
  }
  window.WorkspaceCharts = { feed, bindPrimary, recording };
})();
