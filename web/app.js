"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const all = (selector) => [...document.querySelectorAll(selector)];
  const el = (tag, content, cls) => {
    const node = document.createElement(tag);
    if (content !== undefined) node.textContent = content;
    if (cls) node.className = cls;
    return node;
  };
  const clone = (value) => JSON.parse(JSON.stringify(value));
  const date = (epoch) => new Date(epoch * 1000).toISOString().slice(0, 10);
  const stamp = (epoch) => new Date(epoch * 1000).toISOString().slice(0, 16).replace("T", " ");
  const short = (hash) => String(hash || "").slice(0, 9);
  const num = (value) => (value == null ? "—" : value.toLocaleString("en-US", { maximumFractionDigits: 2 }));
  const isoDay = (str, end = false) => Date.parse(str + (end ? "T23:59:59Z" : "T00:00:00Z")) / 1000;
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  async function request(path, body, method = body === undefined ? "GET" : "POST", signal) {
    for (let attempt = 0; ; attempt++) {
      const req = await fetch(path, {
        method, signal,
        headers: body === undefined ? {} : { "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      const data = await req.json();
      if (req.ok) return data;
      if ((req.status === 429 || req.status === 503) && attempt < 4 && path !== "/api/refresh") {
        await sleep(220 * (attempt + 1));
        continue;
      }
      const error = new Error(data.error || req.statusText);
      error.status = req.status;
      throw error;
    }
  }
  const KEY = "btc-quant-lab.workspace.v1";
  const compactPreview = createMarketPreview(request, id => markets.find(m => m.id === id) || dataset);
  let previewQueue = Promise.resolve();
  function api(path, body, method, signal) {
    if (body && !method && (path === "/api/preview" || path === "/api/nodes/test")) {
      // The local evaluator has one slot. Share it between editor, tape header and Workshop.
      const task = previewQueue.then(() => compactPreview(path, body));
      previewQueue = task.catch(() => {});
      return task;
    }
    return request(path, body, method, signal);
  }
  let graph,
    savedId = null,
    revision = 0,
    dirty = false,
    editor,
    charts,
    dataset,
    markets = [],
    catalog,
    templates,
    experiments = [],
    tab = "studio";
  let lastPreview = null,
    pinned = null,
    generation = 0,
    pending,
    calculating = false,
    deferredPreview = false,
    waiting = false,
    refreshing = false,
    sweepActive = false,
    stopSweep = false;
  let deferredSpotStartup = false,
    studioCharts,
    replayFeed,
    studioFeed,
    comparePanel,
    workshop,
    sharing,
    outputLab,
    strategyPanel,
    marketWorkspace,
    backtester,
    studioLayout,
    replayLayout,
    catalogBase = [],
    librarySignature = "",
    pinnedCatalogSignature = "";
  // Node definitions travel with a graph so an exported experiment can run on a different lab.
  function definitionSpec(op, def) {
    return {
      op,
      name: def.name,
      description: def.description || "",
      group: "Custom nodes",
      inputs: def.inputs,
      params: def.params || [],
      definition: def,
      custom: true,
      latest: false,
    };
  }
  function applyCatalog(value, force = false) {
    const embedded = Object.entries(value?.custom_nodes || {}).filter(
      ([op]) => !catalogBase.some((c) => c.op === op),
    );
    const step = graphMarket(value)?.step;
    const choices = (marketWorkspace?.available(value) ?? markets)
      .filter(m => m.step === step && m.market_type === "spot")
      .map(m => ({value:m.id, label:QuantMarkets.label(m)}));
    const sig = JSON.stringify([embedded, choices]);
    if (!force && sig === pinnedCatalogSignature) return;
    pinnedCatalogSignature = sig;
    const base = catalogBase.map(spec => spec.op !== "market_source" ? spec : {
      ...spec, params: spec.params.map(param => param.key !== "dataset_id" || !choices.length
        ? param : {...param, choices, default:choices.some(c => c.value === param.default) ? param.default : choices[0].value}),
    });
    catalog = [...base, ...embedded.map(([op, def]) => definitionSpec(op, def))];
    editor?.setCatalog(catalog);
  }
  function pinDefinitions(value) {
    const defs = {};
    for (const n of value.nodes) {
      if (!n.op.startsWith("user.")) continue;
      const def = value.custom_nodes?.[n.op] || catalog.find((c) => c.op === n.op)?.definition;
      if (!def) throw new Error("Missing definition for " + n.op + ".");
      defs[n.op] = def;
    }
    if (Object.keys(defs).length) value.custom_nodes = defs;
    else delete value.custom_nodes;
    return value;
  }
  async function refreshNodeLibrary(payload) {
    const list = payload || (await api("/api/nodes")),
      signature = JSON.stringify(list.nodes.map((r) => [r.id, r.revision]));
    workshop?.setLibrary(list.nodes);
    if (signature === librarySignature) return;
    const base = await api("/api/catalog");
    catalogBase = base;
    librarySignature = signature;
    applyCatalog(graph, true);
    automation();
  }
  async function openNodeDefinition(op, nodeId) {
    const pinned = workshop.suffix(op);
    if (!pinned) return;
    let record;
    try {
      record = await api("/api/nodes/" + pinned.id + "/" + pinned.revision);
    } catch (e) {
      if (e.status !== 404 || !graph.custom_nodes?.[op]) throw e;
      record = { ...pinned, op, definition: graph.custom_nodes[op], embedded: true };
    }
    const n = graph.nodes.find((n) => n.id === nodeId && n.op === op),
      def = record.definition;
    const context = n
      ? {
          nodeId,
          op,
          epoch: graphEpoch,
          graphName: graph.name,
          bindings: def.inputs.map((k, i) => {
            const source = graph.nodes.find((p) => p.id === n.inputs[i]);
            return source?.op === "source" ? source.params?.field || "close" : null;
          }),
          overrides: (def.params || []).map((p) => n.params?.[p.key] ?? null),
        }
      : null;
    if (await workshop.openRecord(record, true, context)) {
      activate("workshop");
      workshop.layout.reveal("definition");
    }
  }
  async function insertCustom(record, bindings, overrides, target = null) {
    const baseline = graph,
      value = clone(graph),
      def = record.definition,
      used = new Set(value.nodes.map((n) => n.id));
    const previous = target ? value.nodes.find((n) => n.id === target.nodeId && n.op === target.op) : null;
    if (target && (!previous || target.epoch !== graphEpoch))
      throw Error("The source graph changed. Open this node from its graph inspector again.");
    const priorDef = previous
      ? value.custom_nodes?.[previous.op] || catalog.find((c) => c.op === previous.op)?.definition
      : null;
    function fresh(base) {
      let id = base,
        suffix = 2;
      while (used.has(id)) id = base + "_" + suffix++;
      used.add(id);
      return id;
    }
    const y = value.nodes.length ? Math.max(...value.nodes.map((n) => Number(n.y) || 0)) + 170 : 0;
    const inputs = def.inputs.map((key, i) => {
      const oldPort = priorDef?.inputs.indexOf(key) ?? -1;
      if (oldPort >= 0 && previous.inputs[oldPort]) return previous.inputs[oldPort];
      const field = bindings[key] || "close";
      const source = value.nodes.find((n) => n.op === "source" && (n.params?.field || "close") === field);
      if (source) return source.id;
      const id = fresh(field);
      value.nodes.push({ id, op: "source", params: { field }, inputs: [], x: 0, y: y + i * 115 });
      return id;
    });
    const id = previous?.id ?? fresh(record.id.replaceAll("-", "_"));
    const params = Object.fromEntries((def.params || []).map((p) => [p.key, overrides[p.key] ?? p.default]));
    if (previous) {
      Object.assign(previous, { op: record.op, params, inputs });
      if (previous.name === priorDef?.name) previous.name = def.name;
      for (const o of value.outputs.filter((o) => o.node === id)) {
        if (o.name === priorDef?.name) o.name = def.name;
        if (o.unit === (priorDef?.unit || "score")) o.unit = def.unit || "score";
        if (o.band === (priorDef?.band ?? 0)) o.band = def.band ?? 0;
      }
    } else {
      value.nodes.push({ id, op: record.op, name: def.name, params, inputs, x: 260, y });
      value.outputs.push({ node: id, name: def.name, unit: def.unit || "score", band: def.band ?? 0 });
    }
    value.custom_nodes = { ...value.custom_nodes, [record.op]: def };
    if (value.nodes.length > 96 || value.outputs.length > 32)
      throw Error("This graph has reached its node or output limit.");
    await api("/api/nodes/test", {
      definition: def,
      bindings,
      params: overrides,
      start: dataset.end,
      end: dataset.end,
    });
    if (graph !== baseline) throw Error("The current graph changed while inserting this node. Try again.");
    edit(value);
    editor.setGraph(value);
    activate("studio");
    if (!studioLayout.has("graph")) studioLayout.reveal("graph");
    requestAnimationFrame(() => editor.fit());
    notice(
      (previous ? "Updated " : "Added ") + def.name + " v" + record.revision + " in " + graph.name + ".",
    );
  }
  let messageTimer,
    storageWarned = false,
    graphEpoch = 0,
    saving = false,
    syncing = false,
    conflictSeen = 0;
  const past = [],
    future = [];
  function undoTools() {
    $("undo").disabled = !past.length;
    $("redo").disabled = !future.length;
  }
  function traverse(from, to) {
    if (!from.length) return;
    to.push(graph);
    graph = from.pop();
    applyCatalog(graph);
    dirty = true;
    pinned = null;
    editor.setGraph(graph);
    windowInfo();
    pickList();
    persist();
    undoTools();
    schedule(0);
  }
  function notice(msg = "", error = false) {
    clearTimeout(messageTimer);
    $("notice").textContent = msg;
    $("notice").hidden = !msg;
    $("notice").classList.toggle("error", error);
    if (msg && !error)
      messageTimer = setTimeout(() => {
        $("notice").hidden = true;
      }, 7500);
  }
  function state(text, stale = false, result = null) {
    $("previewState").textContent = text;
    $("previewState").classList.toggle("stale", stale);
    outputLab?.update(text, result);
    strategyPanel?.update(graph, result);
  }
  function persist() {
    try {
      localStorage.setItem(
        KEY,
        JSON.stringify({
          graph,
          savedId,
          revision,
          dirty,
          range: $("range").value,
          start: $("start").value,
          end: $("end").value,
          split: studioLayout?.has("chart") ?? true,
        }),
      );
    } catch {
      if (!storageWarned) {
        storageWarned = true;
        notice(
          "Browser draft storage is unavailable. Save a revision or export the graph to keep your edits.",
          true,
        );
      }
    }
    $("rev").textContent = savedId
      ? "r" + revision + (dirty ? " · edited" : " · saved")
      : dirty
        ? "Edited draft"
        : "Draft";
  }
  function snapshot() {
    const market = graphMarket();
    const days = $("range").value;
    let start, end;
    if (days === "custom") {
      start = isoDay($("start").value);
      end = isoDay($("end").value, true);
      if (!Number.isFinite(start) || !Number.isFinite(end) || start > end)
        throw new Error("Choose a start date on or before the end date.");
    } else {
      if (!market) throw new Error("Missing experiment market window");
      end = market.end;
      start = Number(days)
        ? Math.max(market.start, end - Number(days) * 86400 + market.step)
        : market.start;
    }
    return { start, end };
  }
  function windowInfo() {
    const info = graphMarket();
    const row = markets.find(m => m.id === (graph?.dataset_id ?? QuantMarkets.defaultId));
    $("openMarkets").textContent = row
      ? "Market · " + row.instrument + (row.step === 3600 ? "" : " · " + QuantMarkets.interval(row))
      : "Graph market";
    $("openMarkets").title = row ? QuantMarkets.label(row) : "Choose the graph market";
    if (info) {
      for (const id of ["start", "end"]) {
        $(id).min = date(info.start);
        $(id).max = date(info.end);
      }
    }
    $("dates").hidden = $("range").value !== "custom";
    try {
      const w = snapshot();
      $("windowText").textContent = date(w.start) + " – " + date(w.end) + " UTC";
    } catch {
      $("windowText").textContent = "";
    }
  }
  function graphMarket(value = graph) {
    if (!value?.dataset_id || value.dataset_id === QuantMarkets.defaultId && !value.market_window) return dataset;
    return value.market_window || markets.find(m => m.id === value.dataset_id);
  }
  function withArchiveEnd(result) {
    const id = result.graph?.dataset_id ?? QuantMarkets.defaultId;
    const row = markets.find(m => m.id === id && (id === QuantMarkets.defaultId || m.revision === result.dataset_revision));
    const market_quotes = [...new Set(Object.keys(result.graph?.market_bindings || {})
      .map(source => markets.find(m => m.id === source)?.quote_currency).filter(Boolean))];
    return {...result, dataset:result.dataset ?? row, market_quotes,
      dataset_end:result.dataset_end ?? (result.dataset_revision === dataset.revision ? dataset.end : row?.end)};
  }
  async function refreshMarkets() {
    const data = await api("/api/datasets").catch(error => {
      if (error.status !== 404) throw error;
      return {datasets:[]};
    });
    const fallback = {id:QuantMarkets.defaultId, instrument:"BTC/USDT", venue:"Binance",
      base_currency:"BTC", quote_currency:"USDT", market_type:"spot", ...dataset};
    const next = data.datasets.some(m => m.id === fallback.id) ? data.datasets : [fallback, ...data.datasets];
    if (JSON.stringify(markets) === JSON.stringify(next)) return;
    markets = next;
    applyCatalog(graph, true);
    if (graph) windowInfo();
  }
  function pinMarketInputs(value) {
    const pins = {};
    for (const node of value.nodes) {
      if (node.op !== "market_source") continue;
      const id = node.params?.dataset_id ?? QuantMarkets.defaultId;
      if (!/^[a-z0-9][a-z0-9_-]{0,47}$/.test(id)) continue;
      const revision = Object.hasOwn(value.market_bindings || {}, id)
        ? value.market_bindings[id] : markets.find(m => m.id === id)?.revision;
      if (revision) Object.defineProperty(pins, id, {value:revision, enumerable:true, configurable:true});
    }
    if (Object.keys(pins).length) value.market_bindings = pins;
    else delete value.market_bindings;
    return value;
  }
  function usePrimaryMarket(market) {
    if (!market) return;
    const value = clone(graph), {id,start,end,step,revision} = market;
    if (value.nodes.some(n => n.op === "market_source" &&
        markets.find(m => m.id === (n.params?.dataset_id ?? QuantMarkets.defaultId))?.step !== step))
      throw Error("Remove or replace market inputs with a different timeframe before changing the primary tape.");
    if (id === QuantMarkets.defaultId) {
      delete value.dataset_id;
      delete value.market_window;
    } else {
      value.dataset_id = id;
      value.market_window = {start,end,step,revision};
    }
    $("range").value = "14";
    $("start").value = date(Math.max(start, end - 13 * 86400));
    $("end").value = date(end);
    edit(value);
    editor.setGraph(graph);
    activate("studio");
  }
  function addMarketSeries(market, field) {
    if (!market || graphMarket()?.step !== market.step || market.market_type !== "spot")
      throw Error("Choose a spot tape with the same timeframe as the primary market.");
    const value = clone(graph), id = market.id;
    if (Object.hasOwn(value.market_bindings || {}, id) && value.market_bindings[id] !== market.revision)
      throw Error("This graph pins a different revision of " + market.instrument + ".");
    let node = value.nodes.find(n => n.op === "market_source" && n.params?.dataset_id === id && n.params?.field === field);
    const name = market.instrument + " " + field;
    if (!node) {
      const base = (id.replaceAll("-", "_").slice(0,30) + "_" + field).replace(/^[0-9]/, "m$&");
      let key = base, version = 2;
      while (value.nodes.some(n => n.id === key)) key = base + "_" + version++;
      node = {id:key, name, op:"market_source", params:{dataset_id:id, field}, inputs:[],
        x:Math.min(0,...value.nodes.map(n => Number(n.x) || 0)),
        y:value.nodes.length ? Math.max(...value.nodes.map(n => Number(n.y) || 0)) + 130 : 0};
      value.nodes.push(node);
    }
    if (value.outputs.some(o => o.node === node.id)) throw Error(name + " is already plotted.");
    value.outputs.push({node:node.id,name,unit:field === "volume" ? "volume" : market.quote_currency,role:"indicator"});
    if (value.nodes.length > 96 || value.outputs.length > 32)
      throw Error("The graph limit is 96 nodes and 32 outputs.");
    edit(value);
    editor.setGraph(graph);
    editor.fit();
    activate("studio");
  }
  function showResult(result) {
    if (!result || tab !== "results") return;
    charts.setResult(withArchiveEnd(result));
    replayFeed.setResult(withArchiveEnd(result));
    $("provenance").textContent =
      (result.id ? "Recorded run " + result.id : "Current preview") +
      " · " +
      result.graph.name +
      " · " +
      stamp(result.window.start) +
      " → " +
      stamp(result.window.end) +
      " UTC · data " +
      short(result.dataset_revision) +
      " · graph " +
      short(result.graph_hash) +
      " · " +
      result.elapsed_ms +
      " ms";
    $("livePreview").hidden = !pinned;
  }
  function schedule(delay = 400) {
    generation++;
    clearTimeout(pending);
    state("Preview out of date", true);
    if (!pinned) $("provenance").textContent = "Updating preview for the current graph and window…";
    pending = setTimeout(preview, delay);
  }
  async function preview() {
    if (tab === "backtest") {
      deferredPreview = true;
      return;
    }
    deferredPreview = false;
    if (calculating) {
      waiting = true;
      return;
    }
    calculating = true;
    const ticket = generation;
    try {
      if (!graph.nodes.length || !graph.outputs.length)
        throw new Error("Connect a node and mark it as an output.");
      const window = snapshot();
      state("Computing preview…");
      const result = await api("/api/preview", { graph, ...window });
      if (ticket !== generation) return;
      lastPreview = withArchiveEnd(result);
      state("Preview ready · " + result.elapsed_ms + " ms", false, result);
      if (tab === "studio") updateStudioCharts(lastPreview);
      if (!pinned) showResult(lastPreview);
    } catch (error) {
      if (ticket === generation) {
        state(error.message, true);
        lastPreview = null;
        updateStudioCharts(null);
        if (!pinned) {
          $("provenance").textContent = "Current preview unavailable · " + error.message;
          if (charts) charts.setResult(null);
          replayFeed?.setResult(null);
        }
      }
    } finally {
      calculating = false;
      if (waiting) {
        waiting = false;
        clearTimeout(pending);
        pending = setTimeout(preview, 0);
      }
    }
  }
  function pickList() {
    const picker = $("picker");
    picker.replaceChildren(new Option(graph?.name || "Untitled graph", ""));
    function group(name, list, prefix) {
      if (!list.length) return;
      const opt = el("optgroup");
      opt.label = name;
      for (const row of list) {
        const label = row.name || row.graph?.name;
        const choice = new Option(row.level ? row.level + " · " + label : label, prefix + row.id);
        choice.title = row.description || "";
        opt.append(choice);
      }
      picker.append(opt);
    }
    group("Starter examples", templates.filter(t => t.level), "template/");
    group("Saved experiments", experiments, "saved/");
    group("Templates", templates.filter(t => !t.level), "template/");
    picker.value = "";
  }
  async function loadList() {
    experiments = (await api("/api/experiments")).experiments;
    pickList();
  }
  function checkReplace() {
    return (
      !dirty ||
      window.confirm(
        "Replace the current edited draft? Save a revision or export it first if you want to keep it.",
      )
    );
  }
  function install(value, id = null, rev = 0, edited = false) {
    graphEpoch++;
    graph = pinDefinitions(clone(value));
    applyCatalog(graph);
    savedId = id;
    revision = rev;
    dirty = edited;
    pinned = null;
    lastPreview = null;
    conflictSeen = 0;
    past.length = 0;
    future.length = 0;
    undoTools();
    editor.setGraph(graph);
    windowInfo();
    editor.fit();
    pickList();
    persist();
    setupAxes();
    schedule(0);
  }
  function edit(value) {
    past.push(graph);
    if (past.length > 64) past.shift();
    future.length = 0;
    undoTools();
    graph = pinMarketInputs(pinDefinitions(value));
    applyCatalog(graph);
    dirty = true;
    pinned = null;
    windowInfo();
    pickList();
    persist();
    schedule();
    if (tab === "sweeps") setupAxes();
  }
  const workspaceLayouts = {};
  let linking = false, navReady = false, linkSignature = "";
  function workspaceRoute(kind) {
    const layout = workspaceLayouts[kind];
    if (!layout) return kind;
    const active = layout.active();
    return layout.list().find(s => s.id === active.id)?.default ? kind : kind + "/" + active.id;
  }
  function renderWorkspaceLinks() {
    if (!navReady) return;
    for (const [kind, layout] of Object.entries(workspaceLayouts)) {
      const base = document.querySelector('[data-tab="' + kind + '"]');
      const name = layout.list().find(s => s.default)?.name;
      if (name && base.querySelector("span").textContent !== name) {
        base.querySelector("span").textContent = name;
        base.title = name;
      }
    }
    const items = Object.entries(workspaceLayouts).flatMap(([kind, layout]) =>
      layout.list().filter(s => !s.default).map(s => ({kind, id:s.id, name:s.name})));
    const signature = JSON.stringify(items);
    if (linkSignature !== signature) {
      linkSignature = signature;
      $("workspaceLinks").replaceChildren(...items.map(s => {
        const label = el("span", s.name), button = el("button");
        button.type = "button";
        button.dataset.spaceRoute = s.kind + "/" + s.id;
        button.title = s.name;
        const icon = document.querySelector('[data-tab="' + s.kind + '"] svg')?.cloneNode(true);
        if (icon) button.append(icon);
        button.append(label);
        button.onclick = () => activate(button.dataset.spaceRoute);
        return button;
      }));
    }
    const route = workspaceRoute(tab);
    for (const button of all("[data-tab],[data-space-route]")) {
      if ((button.dataset.spaceRoute || button.dataset.tab) === route) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    }
    if (!linking && workspaceLayouts[tab] && location.hash !== "#" + route)
      history.pushState(null, "", "#" + route);
  }
  function activate(next, writeHash = true, baseWorkspace = false, useDraft = false, preferRoles = false) {
    const route = next;
    const [kind, spaceId] = route.split("/");
    linking = true;
    const layout = workspaceLayouts[kind];
    if (layout) {
      const desired = spaceId || (baseWorkspace && layout.list().find(s => s.default)?.id);
      if (desired && layout.active().id !== desired) layout.select(desired);
      next = kind;
    }
    if (next.startsWith("experiments/")) next = "experiments";
    if (kind === "backtest") next = kind;
    if (!all(".view").some((v) => v.id === next)) next = "studio";
    const withinResearch = tab === next && (next === "experiments" || next === "backtest");
    tab = next;
    studioFeed.setActive(next === "studio");
    replayFeed.setActive(next === "results");
    if (next !== "studio") studioLayout?.leave();
    if (next !== "results") replayLayout?.leave();
    document.body.dataset.view = next;
    const destination = next === "backtest" ? route : workspaceRoute(next);
    if (writeHash && location.hash !== "#" + destination) history.pushState(null, "", "#" + destination);
    else if (!writeHash && layout && spaceId && route !== destination) history.replaceState(null, "", "#" + destination);
    workshop?.setActive(next === "workshop");
    if (!withinResearch) requestAnimationFrame(() => window.scrollTo({ top: 0, behavior: "instant" }));
    for (const section of all(".view")) section.hidden = section.id !== next;
    renderWorkspaceLinks();
    linking = false;
    if (next === "backtest") backtester?.enter(route, {useDraft, preferRoles});
    else backtester?.leave();
    if (deferredPreview && !deferredSpotStartup && (next === "studio" || next === "results")) schedule(0);
    if (next === "results") {
      if (pinned || lastPreview) showResult(pinned || lastPreview);
      else { charts.setResult(null); replayFeed.setResult(null); }
    }
    $("split").hidden = next !== "studio";
    if (next === "studio") updateStudioCharts(lastPreview);
    if (next === "compare" && comparePanel) comparePanel.refresh().catch((e) => notice(e.message, true));
    if (next === "history") runHistory().catch((e) => notice(e.message, true));
    if (next === "markets") marketWorkspace?.enter();
    if (next === "sweeps" && !sweepActive) setupAxes();
    if (next === "automation") loadAgentSetup();
    window.StudyWorkspace?.setActive(next === "experiments", route);
    if (deferredSpotStartup && next !== "experiments" && next !== "backtest") {
      deferredSpotStartup = false;
      loadSpotWorkspace().catch((error) => {
        deferredSpotStartup = true;
        notice("Could not load the spot workspace. " + error.message, true);
      });
    }
    if (!withinResearch && matchMedia("(max-width:760px)").matches)
      document.querySelector('.tabs [aria-current="page"]').scrollIntoView({block:"nearest", inline:"center"});
  }
  async function save() {
    if (saving) return;
    saving = true;
    $("save").disabled = true;
    const value = clone(graph),
      epoch = graphEpoch;
    const id =
      savedId ||
      (graph.name
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .slice(0, 55)
        .replace(/^-|-$/g, "") || "experiment") +
        "-" +
        crypto.randomUUID().slice(0, 8);
    try {
      const item = await api("/api/experiments/" + id, { expected_revision: revision, graph: value }, "PUT");
      if (epoch === graphEpoch) {
        savedId = item.id;
        revision = item.revision;
        dirty = JSON.stringify(value) !== JSON.stringify(graph);
        persist();
      }
      await loadList();
      notice("Saved " + item.name + " as revision " + item.revision + ".");
    } catch (e) {
      notice(
        e.status === 409
          ? "Another editor saved a newer revision. Fork to keep your draft, or reopen the saved experiment to load its latest revision."
          : e.message,
        true,
      );
    } finally {
      saving = false;
      $("save").disabled = false;
    }
  }
  function download(value, name) {
    const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2)], { type: "application/json" })),
      a = el("a");
    a.href = url;
    a.download = name;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
  }
  function checkGraph(value) {
    if (
      !value ||
      value.version !== 1 ||
      typeof value.name !== "string" ||
      !Array.isArray(value.nodes) ||
      value.nodes.length > 96 ||
      !Array.isArray(value.outputs)
    )
      throw new Error(
        "Import a version 1 graph with a name, up to 96 nodes and outputs, or a Target Lab recipe export.",
      );
    const seen = new Set(),
      ops = new Set(catalog.map((s) => s.op));
    for (const [op, def] of Object.entries(value.custom_nodes || {})) {
      if (
        !/^user\.[a-z][a-z0-9_-]{0,47}\.v[1-9]\d*$/.test(op) ||
        !def ||
        typeof def.name !== "string" ||
        !Array.isArray(def.inputs) ||
        typeof def.expression !== "string"
      )
        throw new Error("Invalid embedded custom node.");
      ops.add(op);
    }
    for (const n of value.nodes) {
      if (!n || typeof n.id !== "string" || seen.has(n.id) || !ops.has(n.op))
        throw new Error("Invalid or unknown graph node.");
      n.inputs ??= [];
      n.params ??= {};
      if (
        !Array.isArray(n.inputs) ||
        !n.inputs.every((i) => i === null || typeof i === "string") ||
        typeof n.params !== "object" ||
        Array.isArray(n.params)
      )
        throw new Error("Invalid node inputs or parameters.");
      seen.add(n.id);
    }
    if (!value.outputs.every((o) => o && seen.has(o.node)))
      throw new Error("An output refers to an unknown node.");
    return value;
  }
  async function importFile(file) {
    if (!file || !checkReplace()) return;
    if (file.size > 2e6) throw new Error("Graph import exceeds 2 MB.");
    const data = JSON.parse(await file.text());
    const value = checkGraph(Array.isArray(data?.targets) ? LegacyTargets.convert(data) : data.graph || data);
    install(value, null, 0, true);
    activate("studio");
    notice("Imported " + value.name + " as a new draft.");
  }
  const shareMarkets = {
    "btc-spot-1h": ["/api/dataset","BTCUSDT spot · 1h"],
    "btc-5m-clock-v1": ["/api/datasets/btc-5m-clock-v1","BTCUSDT perpetual / 5m clock study"],
    "btc-5m-noise-v1": ["/api/datasets/btc-5m-noise-v1","BTCUSDT perpetual · 5m"],
    "btc-1h-hawkes-github-v1": ["/api/datasets/btc-1h-hawkes-github-v1","BTC reference tape · 1h"],
  };
  function shareMarket(graph) {
    const key = graph.dataset_id ?? "btc-spot-1h";
    if (Object.hasOwn(shareMarkets,key)) return shareMarkets[key];
    const market = markets.find(m => m.id === key);
    if (!market) throw Error("Import the pinned " + key + " tape in Markets before opening this strategy.");
    return ["/api/datasets/" + encodeURIComponent(key), QuantMarkets.label(market)];
  }
  function openStrategyShare(value, directSettings, id) {
    const frozen = clone(value);
    sharing.open(async () => {
      const [route] = shareMarket(frozen);
      const [market,settings] = await Promise.all([
        api(route), directSettings === undefined ? backtester.settingsForShare(frozen,id) : directSettings,
      ]);
      const checked = await api("/api/validate",{graph:frozen});
      const value = {...frozen, ...(checked.market_bindings ? {market_bindings:checked.market_bindings} : {})};
      const bundle = QuantShare.strategy(value,null,catalog,market);
      if (settings) {
        try { bundle.backtest = QuantShare.settings(bundle.graph,settings); }
        catch (e) { return {bundle,note:"Graph ready. Backtest setup omitted: "+e.message}; }
      }
      return {bundle};
    });
  }
  function openIndicatorShare(def,id,revision) {
    sharing.open(async () => {
      const bundle = QuantShare.indicator(def,id || "indicator",revision);
      const probe = QuantShare.resolveConflicts(QuantShare.indicatorGraph(bundle.definition),catalogBase);
      await api("/api/validate",{graph:probe});
      return {bundle};
    });
  }
  function freshId(name) {
    const base = name.toLowerCase().replace(/[^a-z0-9_-]+/g,"-").replace(/^[^a-z]+/,"").slice(0,39);
    return (base || "copy")+"-"+crypto.randomUUID().slice(0,8);
  }
  async function prepareShareImport(data) {
    const [currentCatalog] = await Promise.all([api("/api/catalog"), refreshMarkets()]);
    let bundle;
    if (QuantShare.isBundle(data) || Object.hasOwn(data ?? {}, "format") && !data?.targets) {
      bundle = QuantShare.parse(data);
    } else if (typeof (data?.definition ?? data)?.expression === "string") {
      const def = data.definition ?? data;
      bundle = QuantShare.indicator(def,data.id || freshId(def.name || "indicator"),data.revision || null);
    } else {
      const value = Array.isArray(data?.targets) ? LegacyTargets.convert(data) : data?.graph || data;
      bundle = QuantShare.strategy(checkGraph(value),null,currentCatalog);
    }
    const notes = [];
    if (bundle.kind === "indicator") {
      const probe = QuantShare.resolveConflicts(QuantShare.indicatorGraph(bundle.definition),currentCatalog);
      await api("/api/validate",{graph:probe});
      const exists = currentCatalog.some(op=>op.custom && op.id === bundle.id);
      const id = exists ? freshId(bundle.id) : bundle.id;
      notes.push(exists ? "Library ID already in use. The copy will use "+id+"." : "New library ID: "+id+".");
      if (!workshop.canOpenImport()) notes.push("Your edited Workshop draft will stay open.");
      return {bundle,id,notes};
    }
    const source = bundle.graph;
    const value = QuantShare.resolveConflicts(source,currentCatalog);
    const [route,label] = shareMarket(value);
    const [,market] = await Promise.all([api("/api/validate",{graph:value}),api(route)]);
    if (bundle.dataset?.step && bundle.dataset.step !== market.step)
      throw Error("The shared timeframe differs from the installed dataset.");
    const pinnedRevision = source.market_window?.revision;
    if (pinnedRevision && pinnedRevision !== market.revision)
      throw Error("The strategy pins a different version of "+label+". Install its matching tape before importing.");
    if (bundle.dataset?.revision && bundle.dataset.revision !== market.revision)
      notes.push("The sender used a different data revision. Your local results may differ.");
    if (bundle.backtest) {
      const {start,end} = bundle.backtest;
      const earliest = Math.ceil((market.start-market.step)/86400)*86400;
      const latest = Math.floor(market.end/86400)*86400;
      if (start && isoDay(start) < earliest || end && isoDay(end) > latest)
        notes.push("The attached backtest dates extend beyond your local tape. Adjust the dates in Backtest.");
    }
    if (source.nodes.some((n,i)=>n.op !== value.nodes[i].op))
      notes.push("Conflicting local indicator IDs were remapped inside this copy.");
    if (dirty || saving) notes.push("Your edited Studio draft will stay open.");
    return {bundle,value,id:freshId(value.name),market:label,notes};
  }
  async function saveShareImport(item) {
    const {bundle,id} = item;
    if (bundle.kind === "indicator") {
      const create = key => api("/api/nodes/"+encodeURIComponent(key),{
        expected_revision:0,definition:bundle.definition},"PUT");
      let record;
      try { record = await create(id); }
      catch (e) {
        if (e.status !== 409) throw e;
        record = await create(freshId(id));
      }
      try {
        await refreshNodeLibrary();
        if (workshop.canOpenImport()) {
          await workshop.openRecord(record,false);
          activate("workshop");
          workshop.layout.reveal("definition");
        }
      } catch (e) {
        return "Saved "+record.definition.name+" in the node library. Reopen Workshop to view it. "+e.message;
      }
      return "Imported "+record.definition.name+" into the node library ("+record.id+").";
    }
    const value = item.value;
    if (bundle.backtest) value.backtest_defaults = clone(bundle.backtest);
    const record = await api("/api/experiments/"+encodeURIComponent(id),{expected_revision:0,graph:value},"PUT");
    try {
      if (bundle.backtest) await backtester.applySharedSettings(record.graph,id,bundle.backtest);
      await loadList();
      if (!dirty && !saving) {
        install(record.graph,id,record.revision);
        activate("studio");
      }
    } catch (e) {
      return "Saved "+record.name+" in the strategy library. Reopen Studio to view it. "+e.message;
    }
    return "Imported "+record.name+" as a new saved strategy.";
  }
  async function addBranch(key) {
    if (!key) return;
    const [type, id] = key.split("/");
    const branch =
      type === "saved"
        ? (await api("/api/experiments/" + id)).graph
        : templates.find((t) => t.id === id).graph;
    insertBranch(branch);
    notice("Inserted " + branch.name + " as a branch.");
    activate("studio");
  }
  function insertBranch(branch, distinguishOutputs = false, strategyRole = null) {
    const value = clone(graph),
      remap = new Map(),
      existing = new Set(value.nodes.map((n) => n.id));
    if (branch.dataset_id && branch.dataset_id !== (value.dataset_id ?? QuantMarkets.defaultId))
      throw Error("This branch has a different primary tape. Use Markets to add its series to the current graph.");
    for (const [id, pin] of Object.entries(branch.market_bindings || {})) {
      value.market_bindings ??= {};
      if (Object.hasOwn(value.market_bindings, id) && value.market_bindings[id] !== pin)
        throw Error("Branches pin different revisions of " + id + ".");
      Object.defineProperty(value.market_bindings, id, {value:pin, enumerable:true, configurable:true});
    }
    if (branch.custom_nodes) {
      for (const [op, def] of Object.entries(branch.custom_nodes)) {
        value.custom_nodes ??= {};
        const ordered = (obj) =>
          JSON.stringify(obj, (_k, v) =>
            v && typeof v === "object" && !Array.isArray(v)
              ? Object.fromEntries(Object.entries(v).sort(([a], [b]) => a.localeCompare(b)))
              : v,
          );
        if (value.custom_nodes[op] && ordered(value.custom_nodes[op]) !== ordered(def))
          throw Error("Branches contain different definitions for " + op + ".");
        value.custom_nodes[op] = def;
      }
    }
    const sources = new Map(
      value.nodes.filter((n) => n.op === "source").map((n) => [n.params?.field || "close", n.id]),
    );
    const low = Math.min(0, ...branch.nodes.map((n) => Number(n.y) || 0));
    const offset = value.nodes.length ? Math.max(...value.nodes.map((n) => Number(n.y) || 0)) + 180 - low : 0;
    for (const n of branch.nodes) {
      if (n.op === "source" && sources.has(n.params?.field || "close")) {
        remap.set(n.id, sources.get(n.params?.field || "close"));
        continue;
      }
      let next = n.id,
        i = 2;
      while (existing.has(next)) next = n.id + "_" + i++;
      existing.add(next);
      remap.set(n.id, next);
      if (n.op === "source") sources.set(n.params?.field || "close", next);
      value.nodes.push({ ...clone(n), id: next, y: (Number(n.y) || 0) + offset });
    }
    const original = new Set(graph.nodes.map((n) => n.id));
    for (const n of value.nodes)
      if (!original.has(n.id)) n.inputs = (n.inputs || []).map((k) => remap.get(k) ?? k);
    const outputNames = new Set(value.outputs.map(o => o.name || o.node));
    for (const output of branch.outputs) {
      const newNode = remap.get(output.node);
      if (value.outputs.some((o) => o.node === newNode)) continue;
      const next = { ...clone(output), node: newNode };
      if (distinguishOutputs) {
        const base = next.name || newNode;
        let name = base, version = 2;
        while (outputNames.has(name)) name = base + " #" + version++;
        next.name = name;
        outputNames.add(name);
      }
      value.outputs.push(next);
    }
    if (strategyRole) setStrategyRole(value, strategyRole, remap.get(branch.outputs[0].node));
    if (value.nodes.length > 96 || value.outputs.length > 32)
      throw new Error("The combined graph exceeds 96 nodes or 32 outputs.");
    edit(value);
    editor.setGraph(graph);
    editor.fit();
  }
  function setStrategyRole(value, role, nodeId) {
    if (!["entry","exit","initial_stop","trail_stop"].includes(role)) throw Error("Choose a strategy role.");
    if (nodeId) {
      const node = value.nodes.find(n => n.id === nodeId);
      if (!node) throw Error("Choose a node from this graph.");
      let out = value.outputs.find(o => o.node === nodeId);
      if (out?.role && out.role !== role && out.role !== "indicator") {
        const label = QuantOutputStyle.role(out.role)?.label ?? out.role;
        throw Error("This output is assigned to " + label + ". Clear that role or choose another node.");
      }
      if (!out) {
        if (value.outputs.length >= 32) throw Error("The graph limit is 32 outputs.");
        out = {node:nodeId, name:node.name || node.id, band:0};
        value.outputs.push(out);
      }
      out.role = role;
    }
    for (const out of value.outputs)
      if (out.role === role && out.node !== nodeId) delete out.role;
  }
  function openStrategyBuilder() {
    if (tab !== "studio") activate("studio");
    studioLayout.reveal("strategy");
  }
  function focusGraphNode(id) {
    if (tab !== "studio") activate("studio");
    studioLayout.reveal("graph");
    requestAnimationFrame(() => editor.focusNode(id));
  }
  function updateStudioCharts(result) {
    studioCharts?.setResult(result);
    studioFeed?.setResult(result);
  }
  async function record() {
    $("run").disabled = true;
    try {
      const result = await api("/api/run", { graph: clone(graph), ...snapshot(), response_format: "summary" });
      await replay(result.id);
      notice("Recorded " + result.name + " with " + num(result.rows) + " candles.");
    } catch (error) {
      notice(error.message, true);
    } finally {
      $("run").disabled = false;
    }
  }
  function metadata() {
    workshop?.marketChanged();
    if (isSynthetic()) {
      $("market-source-label").textContent = "Synthetic demo";
      $("study-source-label").textContent = "Demo workspace. Check the selected study's data and provenance.";
    }
    $("lastCandle").textContent = stamp(dataset.end);
    $("coverage").textContent = num(dataset.observed) + " bars · " + num(dataset.missing) + " gaps";
    windowInfo();
  }
  async function marketTape() {
    const end = dataset.end,
      simple = {
        version: 1,
        name: "Market tape",
        nodes: [{ id: "close", op: "source", inputs: [], params: { field: "close" } }],
        outputs: [{ node: "close" }],
      };
    const data = await api("/api/preview", { graph: simple, start: end - 168 * dataset.step, end });
    if (dataset.end !== end) return;
    const prices = data.rows.map((r) => r.close),
      last = prices.at(-1),
      prior = prices.at(-25),
      change = last != null && prior > 0 ? 100 * (last / prior - 1) : null;
    $("lastClose").textContent = num(last);
    $("change24").textContent =
      change === null ? "" : (change >= 0 ? "+" : "") + change.toFixed(2) + "% · 24h";
    $("change24").className = change === null ? "" : change >= 0 ? "up" : "down";
    const valid = prices.filter(Number.isFinite),
      min = Math.min(...valid),
      max = Math.max(...valid);
    const svg = $("spark"),
      p = document.createElementNS("http://www.w3.org/2000/svg", "path");
    svg.replaceChildren();
    p.setAttribute(
      "d",
      prices
        .map((v, i) =>
          v == null
            ? ""
            : (i === 0 || prices[i - 1] == null ? "M" : "L") +
              (2 + (166 * i) / (prices.length - 1)).toFixed(2) +
              " " +
              (40 - (36 * (v - min)) / (max - min || 1)).toFixed(2),
        )
        .join(" "),
    );
    p.setAttribute("fill", "none");
    const fallback = change != null && change < 0 ? "var(--short)" : "var(--long)";
    const markColor = isSynthetic() ? "--chart-synthetic-close" : "--chart-binance-spot-close";
    p.setAttribute("stroke", "var(" + markColor + ", " + fallback + ")");
    p.setAttribute("stroke-width", "1.8");
    svg.append(p);
  }
  function isSynthetic() { return String(dataset?.source || "").startsWith("Synthetic"); }
  async function refreshBtc() {
    if (refreshing) throw new Error("The BTC feed is already refreshing.");
    if (isSynthetic()) throw new Error("Synthetic BTC data is a fixed tape.");
    refreshing = true;
    try {
      const out = await api("/api/refresh", {}),
        changed = out.dataset.revision !== dataset.revision;
      dataset = out.dataset;
      await refreshMarkets();
      metadata();
      if (changed) {
        await marketTape();
        schedule(0);
      }
      return {...out, changed};
    } finally {
      refreshing = false;
    }
  }
  async function sync() {
    if (tab === "experiments" || tab === "backtest") return;
    if (syncing || saving || document.hidden || !dataset || !editor) return;
    syncing = true;
    try {
      const [list, metadataNow, custom] = await Promise.all([
        api("/api/experiments"),
        api("/api/dataset"),
        api("/api/nodes"),
      ]);
      await refreshNodeLibrary(custom);
      $("serviceState").textContent = "Rust online";
      $("serviceDot").className = "on";
      if (JSON.stringify(experiments) !== JSON.stringify(list.experiments)) {
        experiments = list.experiments;
        pickList();
      }
      const update = experiments.find((e) => e.id === savedId && e.revision > revision);
      if (update && !dirty && !saving) {
        const id = savedId,
          previous = revision,
          epoch = graphEpoch,
          record = await api("/api/experiments/" + id);
        if (!dirty && !saving && graphEpoch === epoch && savedId === id && revision === previous) {
          const held = pinned;
          install(record.graph, id, record.revision);
          pinned = held;
          if (held) showResult(held);
          notice("Loaded revision " + record.revision + " saved by another editor.");
        }
      } else if (update && dirty && conflictSeen !== update.revision) {
        conflictSeen = update.revision;
        notice(
          "Revision " +
            update.revision +
            " is available. Your draft is still open. Fork it or reopen the saved experiment.",
          true,
        );
      }
      if (metadataNow.revision !== dataset.revision && !refreshing) {
        dataset = metadataNow;
        await refreshMarkets();
        metadata();
        await marketTape();
        schedule(0);
      }
      if (tab === "history") await runHistory();
    } catch {
      $("serviceState").textContent = "Connection interrupted";
      $("serviceDot").className = "";
    } finally {
      syncing = false;
    }
  }
  const action = (title, fn) => {
    const b = el("button", title);
    b.onclick = () =>
      Promise.resolve()
        .then(fn)
        .catch((e) => notice(e.message, true));
    return b;
  };
  function grid(host, headers, rows, empty) {
    host.replaceChildren();
    if (!rows.length) {
      host.append(el("p", empty, "empty"));
      return;
    }
    const wrap = el("div", undefined, "tablewrap"),
      table = el("table"),
      th = el("tr");
    for (const header of headers) th.append(el("th", header));
    table.createTHead().append(th);
    const body = table.createTBody();
    for (const row of rows) {
      const tr = el("tr");
      for (const value of row) {
        const cell = el("td");
        if (value instanceof Node) cell.append(value);
        else cell.textContent = value;
        tr.append(cell);
      }
      body.append(tr);
    }
    wrap.append(table);
    host.append(wrap);
  }
  async function replay(id) {
    const result = await WorkspaceCharts.recording(api, id);
    pinned = result;
    activate("results");
  }
  async function runHistory() {
    const data = await api("/api/runs");
    grid(
      $("historyTable"),
      ["Experiment", "Recorded · UTC", "Candles", "Dataset", "Graph", "Compute", ""],
      data.runs.map((r) => {
        const actions = el("div");
        actions.append(
          action("Replay", () => replay(r.id)),
          action("Fork", async () => {
            if (!checkReplace()) return;
            const full = await api("/api/runs/" + r.id + "/manifest");
            const value = clone(full.graph);
            value.name += " · fork";
            install(value, null, 0, true);
            activate("studio");
          }),
        );
        return [
          r.name,
          stamp(r.created_at),
          num(r.row_count),
          short(r.dataset_revision),
          short(r.graph_hash),
          r.elapsed_ms + " ms",
          actions,
        ];
      }),
      "No recorded runs yet. Record the current graph or run a parameter sweep.",
    );
  }
  let axisKey = "",
    axisDefs = [],
    axisRows = [];
  function defaults(d) {
    const value = Number(d.value),
      step = d.param.step ?? 1,
      decimal = step < 1;
    const others = [
      value,
      decimal ? value * 0.5 : Math.floor(value * 0.5),
      decimal ? value * 2 : Math.ceil(value * 2),
      value - step,
      value + step,
    ];
    return [
      ...new Set(
        others.map((v) => Number(v.toPrecision(8))).filter((v) => v >= d.param.min && v <= d.param.max),
      ),
    ]
      .slice(0, 3)
      .sort((a, b) => a - b)
      .join(", ");
  }
  function axis(def = 0) {
    const row = el("div", undefined, "axis"),
      select = el("select"),
      values = el("input");
    select.setAttribute("aria-label", "Parameter to vary");
    values.setAttribute("aria-label", "Comma-separated parameter values");
    for (const [i, d] of axisDefs.entries()) select.append(new Option(d.title, String(i)));
    select.selectedIndex = def;
    values.value = defaults(axisDefs[def]);
    select.onchange = () => {
      values.value = defaults(axisDefs[select.selectedIndex]);
    };
    for (const [name, input] of [
      ["Parameter", select],
      ["Values", values],
    ]) {
      const label = el("label", name);
      label.append(input);
      row.append(label);
    }
    if (axisRows.length)
      row.append(
        action("Remove", () => {
          row.remove();
          axisRows.pop();
          $("secondAxis").disabled = false;
        }),
      );
    $("axes").append(row);
    axisRows.push({ select, values });
  }
  function setupAxes() {
    if (!graph || sweepActive) return;
    const defs = [];
    for (const n of graph.nodes) {
      const spec = catalog.find((c) => c.op === n.op);
      for (const p of spec?.params || [])
        if (typeof p.default === "number")
          defs.push({
            node: n.id,
            key: p.key,
            param: p,
            value: n.params[p.key] ?? p.default,
            title: (n.name || n.id) + " · " + p.label,
          });
    }
    for (const [idx, o] of graph.outputs.entries())
      defs.push({
        output: idx,
        key: "band",
        param: { min: 0, max: 1e12, step: 0.01 },
        value: o.band ?? 0,
        title: (o.name || o.node) + " · Output band",
      });
    const key = graphEpoch + JSON.stringify(defs);
    if (key === axisKey) return;
    axisKey = key;
    axisDefs = defs;
    axisRows = [];
    $("axes").replaceChildren();
    if (defs.length) axis();
    else $("axes").append(el("p", "Add a numeric parameter or output to the graph."));
    $("secondAxis").disabled = defs.length < 2;
    $("sweep").disabled = !defs.length;
  }
  let sweepCases = [];
  function sweepTable() {
    grid(
      $("sweepTable"),
      [
        "Settings",
        "Output",
        "+1 · Long / Keep",
        "−1 · Short",
        "0 · Flat / Reject",
        "Missing",
        "Label changes¹",
        "",
      ],
      sweepCases.flatMap((c) =>
        c.out.map((o, idx) => {
          return [
            idx === 0 ? c.setting : "",
            o.name,
            o.overlay ? "—" : num(o.stats.long),
            o.binary || o.overlay ? "—" : num(o.stats.short),
            o.overlay ? "—" : num(o.stats.flat),
            num(o.stats.missing),
            o.overlay ? "—" : num(o.flips),
            idx === 0 ? action("Replay", () => replay(c.id)) : "",
          ];
        }),
      ),
      "Sweep results will appear here.",
    );
    if (sweepCases.length)
      $("sweepTable").append(el("p", "¹ Changes between adjacent candles with observed labels.", "footline"));
  }
  async function runSweep() {
    if (sweepActive) return;
    const dims = axisRows.map(({ select, values }) => {
      const d = axisDefs[select.selectedIndex],
        tokens = values.value.split(",").map((s) => s.trim());
      const nums = [...new Set(tokens.map(Number))];
      if (
        tokens.includes("") ||
        nums.some(
          (v) =>
            !Number.isFinite(v) ||
            v < d.param.min ||
            v > d.param.max ||
            (d.param.step === 1 && !Number.isInteger(v)),
        )
      )
        throw new Error("Enter valid comma-separated numbers for " + d.title + ".");
      return { d, nums };
    });
    if (!dims.length || new Set(dims.map((a) => a.d)).size !== dims.length)
      throw new Error("Choose distinct parameters.");
    const cases = dims.reduce((rows, axis) => rows.flatMap((row) => axis.nums.map((v) => [...row, v])), [[]]);
    if (cases.length > 64) throw new Error("Choose at most 64 combinations per sweep.");
    const base = clone(graph),
      w = snapshot(),
      revision = dataset.revision;
    sweepActive = true;
    stopSweep = false;
    sweepCases = [];
    sweepTable();
    $("stopSweep").disabled = false;
    $("sweep").disabled = true;
    $("axes").inert = true;
    $("secondAxis").disabled = true;
    try {
      for (const [idx, values] of cases.entries()) {
        if (stopSweep) break;
        const candidate = clone(base),
          names = [];
        dims.forEach(({ d }, i) => {
          if (d.output !== undefined) candidate.outputs[d.output].band = values[i];
          else candidate.nodes.find((n) => n.id === d.node).params[d.key] = values[i];
          names.push(
            (d.output !== undefined
              ? (candidate.outputs[d.output].name || candidate.outputs[d.output].node) + ".band"
              : d.node + "." + d.key) +
              "=" +
              values[i],
          );
        });
        const setting = names.join(", ");
        $("sweepProgress").textContent = "Running " + (idx + 1) + " of " + cases.length + " · " + setting;
        const result = await api("/api/run", { graph: candidate, ...w, expected_dataset_revision: revision, response_format:"summary" });
        if (result.dataset_revision !== revision)
          throw new Error("Archive changed during the sweep. Earlier runs remain available in history.");
        const out = result.outputs.map((o, i) => {
          let flips = o.changes;
          if (flips === undefined) { // Older releases return the full saved run.
            flips = 0;
            for (let j = 1; j < o.labels.length; j++)
              if (o.labels[j] != null && o.labels[j - 1] != null && o.labels[j] !== o.labels[j - 1]) flips++;
          }
          const unit = String(candidate.outputs[i].unit || "").toLowerCase();
          return {
            name: o.name,
            stats: o.class_counts ?? o.stats,
            flips,
            overlay: ["price", "usdt"].includes(unit),
            binary: unit === "binary",
          };
        });
        sweepCases.push({ setting, id: result.id, out });
        sweepTable();
      }
      $("sweepProgress").textContent =
        (stopSweep ? "Stopped · " : "Complete · ") +
        sweepCases.length +
        " of " +
        cases.length +
        " cases · data " +
        short(revision);
    } catch (e) {
      $("sweepProgress").textContent = sweepCases.length + " cases completed.";
      throw e;
    } finally {
      sweepActive = false;
      $("stopSweep").disabled = true;
      $("axes").inert = false;
      $("sweep").disabled = false;
      $("secondAxis").disabled = axisRows.length >= 2 || axisDefs.length < 2;
      setupAxes();
    }
  }
  let connection = null;
  function showAgentConfig() {
    const codex = $("agentClient").value === "codex";
    $("agentConfigHelp").textContent = codex
      ? "Use this entry in Codex config.toml. Open a fresh session and check /mcp."
      : "Save this JSON as blackglass.mcp.json and start Claude Code with --mcp-config PATH_TO_FILE. Check /mcp.";
    const ready = Boolean(connection?.bridge_present && connection?.keyed_launch);
    $("copyMcp").disabled = !ready;
    $("copyAgentCheck").disabled = !connection?.diagnostic_present;
    if (!connection) {
      $("mcpExample").textContent = "Waiting for the local server’s bridge path.";
      $("agentCheck").textContent = "";
      return;
    }
    const normalized = (s) => s.replaceAll("\\", "/");
    const command = normalized(connection.python), bridge = normalized(connection.bridge);
    const args = ["-B", bridge, "--url", location.origin];
    $("mcpExample").textContent = !ready ? "The bridge files or keyed-launch server are missing from this lab copy." :
      codex ? ["[mcp_servers.btc-quant-lab]", "command = " + JSON.stringify(command),
        "args = " + JSON.stringify(args), "startup_timeout_sec = 20"].join("\n") :
      JSON.stringify({mcpServers: {"btc-quant-lab": {type: "stdio", command, args}}}, null, 2);
    const ps = (s) => "'" + s.replaceAll("'", "''") + "'";
    const folder = bridge.slice(0, bridge.lastIndexOf("/") + 1);
    $("agentCheck").textContent = "& " + ps(folder + "open_lab.ps1") + " -NoBrowser -Port " +
      (location.port || "80") + "\n& " + ps(command) + " -B " + ps(folder + "check_mcp.py") +
      " --url " + ps(location.origin);
    $("agentConnectionStatus").textContent = ready && connection.diagnostic_present
      ? "A successful check reports the negotiated protocol, tool count, BTC data revision and available folds."
      : "Restore the local bridge and diagnostic files, then use open_lab.ps1 -Rebuild -NoBrowser.";
  }
  function showEvidencePrompt() {
    const id = $("agentStudy").value;
    const url = id ? location.origin + "/#experiments/" + id : "[paste your completed Experiments study link]";
    $("evidenceMcpExample").textContent = [
      "Use study_decision_evidence to inspect " + url + ". Compare forward return and low-pass change on the same horizon, folds, costs, leverage and delay.",
      "If several pairs qualify, use detail.selection.example_arguments.proposal_ids or choose a compatible pair from study_results. Report the exact settings you used.",
      "Give agree/disagree counts and denominators for observed classes, forecast signs and actions. Open one action disagreement at its UTC time; include the comparison_id and case ui_url. Pin results_sha256 as expected_results_sha256 on subsequent reads. Use only saved evidence.",
    ].join("\n\n");
  }
  async function loadAgentSetup() {
    const report = (error) => { $("agentConnectionStatus").textContent = error.message; };
    await Promise.all([
      api("/api/health").then((health) => {
        connection = health.local_mcp || null;
        showAgentConfig();
        if (!connection) report(new Error("Rebuild this server with open_lab.ps1 -Rebuild -NoBrowser to load connection details."));
      }).catch(report),
      api("/api/research/jobs").then(({jobs}) => {
        const picker = $("agentStudy"), prior = picker.value;
        const eligible = jobs.filter((j) => ["completed", "completed_with_errors"].includes(j.state));
        picker.replaceChildren(...eligible.map((j) => new Option(j.name + " · " + j.job_id.slice(0, 8), j.job_id)));
        if (eligible.some((j) => j.job_id === prior)) picker.value = prior;
        if (!eligible.length) picker.add(new Option("Paste a completed study link in your prompt", ""));
        showEvidencePrompt();
      }).catch(report),
    ]);
  }
  function automation() {
    $("cliExample").textContent = [
      "uv run --locked --no-dev quant.py datasets",
      "uv run --locked --no-dev quant.py node-language",
      "uv run --locked --no-dev quant.py node bounded-momentum --revision 1 | uv run --locked --no-dev quant.py test-node --bind price=close --param period=12 --start 2026-11-20 --end 2026-11-21",
      "uv run --locked --no-dev quant.py node bounded-momentum --revision 1 | uv run --locked --no-dev quant.py save-node my-momentum --expected-revision 0",
    ].join("\n");
    $("agentClient").onchange = showAgentConfig;
    $("agentStudy").onchange = showEvidencePrompt;
    showAgentConfig();
    showEvidencePrompt();
    $("studyMcpExample").textContent = [
      "Use study_catalog’s two-target example. Validate the config and report its fold, trial count and cost assumptions.",
      "For this intended study, choose and record a new unique request_key before calling study_launch with config and request_key. If the reply is lost, resend the same config and key. Keep the returned job_id and ui_url.",
      "Poll study_status. Fetch one study_results page, report the completed trials, and include the published results_sha256 and Experiments link. Use a new key only for a deliberate new run.",
    ].join("\n\n");
    for (const [btn, src] of [
      ["copyCli", "cliExample"],
      ["copyMcp", "mcpExample"],
      ["copyAgentCheck", "agentCheck"],
      ["copyStudyMcp", "studyMcpExample"],
      ["copyEvidenceMcp", "evidenceMcpExample"],
    ])
      $(btn).onclick = () =>
        navigator.clipboard
          .writeText($(src).textContent)
          .then(() => notice("Copied to clipboard."))
          .catch(() => notice("Select and copy the displayed text.", true));
    grid(
      $("catalogTable"),
      ["Group", "Operator", "Inputs", "Description"],
      catalog.map((o) => [o.group, o.op, o.inputs.join(", ") || "—", o.description]),
      "Catalog unavailable.",
    );
  }
  function bind() {
    $("openBacktest").onclick = () => activate("backtest", true, false, true);
    $("openStrategyBuilder").onclick = openStrategyBuilder;
    for (const b of all("[data-tab]")) b.onclick = () => activate(b.dataset.tab, true, true);
    window.addEventListener("hashchange", () => activate(location.hash.slice(1) || "studio", false, true));
    $("newCustomNode").onclick = () => {
      if (workshop.newDraft()) {
        activate("workshop");
        workshop.layout.reveal("definition");
        $("workshopHost").querySelector("[data-w=name]").focus();
      }
    };
    document.addEventListener("click", (event) => {
      for (const menu of all("details.actions-menu[open],details.feed[open]")) {
        if (!menu.contains(event.target) || (menu.matches(".actions-menu") && event.target.closest("button")))
          menu.open = false;
      }
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape")
        for (const menu of all("details.actions-menu[open],details.feed[open]")) {
          menu.open = false;
          menu.querySelector("summary")?.focus();
        }
    });
    $("seeResults").onclick = () => activate("results");
    $("livePreview").onclick = () => {
      pinned = null;
      activate("results");
      if (!lastPreview) schedule(0);
    };
    $("picker").onchange = async () => {
      const value = $("picker").value;
      $("picker").value = "";
      if (!value || !checkReplace()) return;
      try {
        const [type, id] = value.split("/");
        if (type === "saved") {
          const e = await api("/api/experiments/" + id);
          install(e.graph, e.id, e.revision);
        } else install(templates.find((t) => t.id === id).graph);
        activate("studio");
      } catch (e) {
        notice(e.message, true);
      }
    };
    $("blank").onclick = () => {
      if (checkReplace()) {
        install({ version: 1, name: "Untitled experiment", nodes: [], outputs: [] });
        activate("studio");
      }
    };
    $("branch").onclick = () => {
      const pick = $("branchPicker");
      pick.replaceChildren(...[...$("picker").querySelectorAll("optgroup")].map((g) => g.cloneNode(true)));
      $("branchDialog").returnValue = "";
      $("branchDialog").showModal();
    };
    $("branchDialog").onclose = () => {
      if ($("branchDialog").returnValue === "insert")
        addBranch($("branchPicker").value).catch((e) => notice(e.message, true));
    };
    $("fork").onclick = () => {
      const g = clone(graph);
      g.name += " · fork";
      install(g, null, 0, true);
      activate("studio");
    };
    $("save").onclick = save;
    $("shareStrategy").onclick = () => openStrategyShare(graph,undefined,savedId);
    $("run").onclick = record;
    $("import").onclick = () => $("importFile").click();
    $("undo").onclick = () => traverse(past, future);
    $("redo").onclick = () => traverse(future, past);
    document.addEventListener("keydown", (event) => {
      if (
        tab === "studio" &&
        !event.altKey &&
        (event.ctrlKey || event.metaKey) &&
        event.key.toLowerCase() === "s" &&
        !document.querySelector("dialog[open]")
      ) {
        event.preventDefault();
        if (document.activeElement?.matches("input,textarea,select")) document.activeElement.blur();
        if (dirty || !savedId) save();
        return;
      }
      if (
        tab !== "studio" ||
        document.querySelector("dialog[open]") ||
        event.altKey ||
        !(event.ctrlKey || event.metaKey) ||
        event.target.closest("input,textarea,select,[contenteditable=true]")
      )
        return;
      if (event.key.toLowerCase() === "z") {
        event.preventDefault();
        if (event.shiftKey) traverse(future, past);
        else traverse(past, future);
      }
      if (event.key.toLowerCase() === "y") {
        event.preventDefault();
        traverse(future, past);
      }
    });
    $("importFile").onchange = async (e) => {
      try {
        await importFile(e.target.files[0]);
      } catch (err) {
        notice(err.message, true);
      }
      e.target.value = "";
    };
    $("export").onclick = () => download(graph, (savedId || "btc-experiment") + ".json");
    for (const id of ["range", "start", "end"])
      $(id).onchange = () => {
        pinned = null;
        windowInfo();
        persist();
        schedule(0);
      };
    $("reloadRuns").onclick = () => runHistory().catch((e) => notice(e.message, true));
    $("secondAxis").onclick = () => {
      const other = axisDefs.findIndex((_, i) => i !== axisRows[0].select.selectedIndex);
      if (other >= 0) axis(other);
      $("secondAxis").disabled = true;
    };
    $("sweep").onclick = () => runSweep().catch((e) => notice(e.message, true));
    $("stopSweep").onclick = () => {
      stopSweep = true;
      $("stopSweep").disabled = true;
    };
  }
  async function loadSpotWorkspace() {
    await loadList();
    if (tab === "backtest" || tab === "experiments") {
      deferredSpotStartup = true;
      return;
    }
    await marketTape();
    schedule(0);
  }
  function openLinkedStarter() {
    const id = new URL(location.href).searchParams.get("starter");
    if (id === null) return;
    const starter = templates.find(t => t.level && t.id === id);
    function finish(open) {
      if (open) {
        $("range").value = "14";
        windowInfo();
        install(starter.graph);
        activate("studio", false, true);
      }
      const url = new URL(location.href);
      url.searchParams.delete("starter");
      if (open) url.hash = "studio";
      history.replaceState(history.state, "", url);
    }
    if (!starter) {
      notice("Unknown starter example. Choose one from the graph picker.", true);
      finish(false);
    } else if (dirty) {
      const dialog = $("starterDialog");
      $("starterMessage").textContent = "Replace your edited draft with “" + starter.graph.name + "”?";
      dialog.addEventListener("close", () => finish(dialog.returnValue === "open"), {once: true});
      dialog.showModal();
    } else finish(true);
  }
  async function boot() {
    let nodeList;
    [catalogBase, templates, dataset, nodeList] = await Promise.all([
      api("/api/catalog"),
      api("/templates.json"),
      api("/api/dataset"),
      api("/api/nodes"),
    ]);
    await refreshMarkets();
    catalog = catalogBase;
    librarySignature = JSON.stringify(nodeList.nodes.map((r) => [r.id, r.revision]));
    $("serviceState").textContent = "Rust online";
    $("serviceDot").className = "on";
    let restored = null;
    try {
      const item = JSON.parse(localStorage.getItem(KEY));
      if (item) {
        checkGraph(item.graph);
        restored = item;
      }
    } catch {}
    graph = restored?.graph || clone(templates[0].graph);
    applyCatalog(graph, true);
    savedId = restored?.savedId || null;
    revision = restored?.revision || 0;
    dirty = !!restored?.dirty;
    $("range").value = restored?.range || "14";
    const primary = graphMarket() || dataset;
    $("start").value = restored?.start || date(Math.max(primary.start, primary.end - 13 * 86400));
    $("end").value = restored?.end || date(primary.end);
    editor = GraphEditor.mount($("editor"), {
      catalog,
      graph,
      onChange: edit,
      onOpenCustom: (op, id) => openNodeDefinition(op, id).catch((e) => notice(e.message, true)),
      onBuildRule(role, source) {
        openStrategyBuilder();
        strategyPanel.build(role, source);
      },
    });
    strategyPanel = QuantStrategyPanel.mount($("strategyPanel"), {
      getGraph: () => graph,
      operatorName: op => catalog.find(spec => spec.op === op)?.name,
      assign(role, nodeId) {
        const value = clone(graph);
        setStrategyRole(value, role, nodeId);
        edit(value);
        editor.setGraph(graph);
      },
      suggestedRules: QuantBacktest.legacyFiveMinuteRules,
      assignSuggested(rules) {
        const value = clone(graph);
        for (const [role, nodeId] of rules) setStrategyRole(value, role, nodeId);
        edit(value);
        editor.setGraph(graph);
      },
      focusNode: focusGraphNode,
      browseNodes(role) {
        studioLayout.reveal("graph");
        requestAnimationFrame(() => editor.showPurpose(role === "entry" || role === "exit" ? role : "stop"));
      },
      addRule(role, recipeId, form) {
        const branch = QuantStrategyRecipes.create(recipeId, form, graph);
        if (branch.outputs[0].role !== role) throw Error("Choose a recipe for this role.");
        insertBranch(branch, true, role);
      },
      backtest() {
        if (graph.outputs.filter(out => out.role === "entry").length !== 1)
          throw Error("Assign one entry signal to open this setup in Backtest.");
        for (const role of ["exit", "initial_stop", "trail_stop"]) {
          if (graph.outputs.filter(out => out.role === role).length > 1)
            throw Error("Choose one " + QuantOutputStyle.role(role).label.toLowerCase() + " for this setup.");
        }
        activate("backtest", true, false, true, true);
      },
    });
    $("openStrategyBuilder").disabled = false;
    marketWorkspace = QuantMarkets.mount({api, list:() => markets, refresh:refreshMarkets, graph:() => graph,
      primary:usePrimaryMarket, add:addMarketSeries, refreshBtc, manage:() => activate("markets"),
      onWorkingSet:() => applyCatalog(graph, true)});
    applyCatalog(graph, true);
    const market = () => dataset;
    const mountCharts = (host, options) => QuantCharts.mount(host, market, options);
    const replayMain = WorkspaceCharts.bindPrimary($("charts"), market, { separateDetails:true });
    const studioMain = WorkspaceCharts.bindPrimary($("studioCharts"), market);
    charts = replayMain.chart;
    studioCharts = studioMain.chart;
    studioFeed = WorkspaceCharts.feed({market, api, currentLabel:"Current graph preview"});
    replayFeed = WorkspaceCharts.feed({market, api, currentLabel:"Active replay"});
    workshop = NodeWorkshop.mount($("workshopHost"), {
      api,
      market,
      onSaved: () => refreshNodeLibrary(),
      onInsert: insertCustom,
      onShare: openIndicatorShare,
      onLayoutChange: renderWorkspaceLinks,
    });
    workshop.setLibrary(nodeList.nodes);
    backtester = window.QuantBacktest.mount($("backtest"), {
      getDraft: () => ({graph: clone(graph), id: savedId, revision, dirty}),
      onShare: (value,settings) => openStrategyShare(value,settings),
      editGraph: (value, source, nodeId) => {
        const sameRevision = source?.id && savedId === source.id && revision === source.revision;
        if (!source?.draft && !(sameRevision && JSON.stringify(graph) === JSON.stringify(value))) {
          if (!checkReplace()) return;
          install(clone(value), source?.id || null, source?.revision || 0, !source?.id);
        }
        activate("studio");
        if (nodeId) {
          openStrategyBuilder();
          focusGraphNode(nodeId);
        }
      },
    });
    if (window.RunCompare)
      comparePanel = RunCompare.mount($("compareHost"), {
        getRun: async (id) => withArchiveEnd(await WorkspaceCharts.recording(api, id)),
        getRuns: async () => (await api("/api/runs")).runs,
        mountCharts,
      });
    studioLayout = PaneGrid.mount({
      kind: "studio", defaultName: "Graph studio",
      grid: $("studioGrid"),
      button: $("split"),
      host: $("layoutTools"),
      types: {
        graph: { label:"Graph editor", getElement:() => $("editor") },
        chart: { label:"Graph preview", duplicateAs:"chart-extra", getElement:() => $("studioCharts") },
        strategy: { label:"Strategy Builder", single:true, width:6, height:14, getElement:() => $("strategyPanel") },
        library: { label:"Node library", single:true, width:3, height:10, create:body => editor.dock("library", body) },
        inspector: { label:"Node inspector", single:true, width:3, height:10, create:body => editor.dock("inspector", body) },
        ...studioFeed.types,
      },
      defaults:[{type:"graph", x:8, y:0, w:4, h:15}, {type:"chart", x:0, y:0, w:8, h:15}],
      onChange: () => { studioMain.sync(studioLayout); renderWorkspaceLinks(); },
      initialSplit: restored?.split ?? true,
    });
    replayLayout = PaneGrid.mount({
      kind:"results", defaultName:"Signal replay", grid:$("replayGrid"), host:$("replayLayoutTools"),
      types: {
        chart: { label:"Replay chart", duplicateAs:"chart-extra", getElement:() => $("charts") },
        inspection: { label:"Selected observation", width:6, height:4, getElement:() => charts.sections.inspection },
        distribution: { label:"Label distribution", width:6, height:5, getElement:() => charts.sections.distribution },
        ...replayFeed.types,
      },
      defaults:[{type:"chart", x:0, y:0, w:12, h:12},
        {type:"inspection", x:0, y:12, w:6, h:4}, {type:"distribution", x:6, y:12, w:6, h:4}],
      onChange: () => { replayMain.sync(replayLayout); renderWorkspaceLinks(); },
    });
    Object.assign(workspaceLayouts, {studio:studioLayout, results:replayLayout, workshop:workshop.layout});
    studioMain.sync(studioLayout);
    replayMain.sync(replayLayout);
    navReady = true;
    StudioLayout.bindRail($("railToggle"));
    sharing = QuantShareUI.mount({prepare:prepareShareImport,save:saveShareImport,download,onSaved:notice});
    outputLab = QuantOutputLab.mount({
      insert: branch => insertBranch(branch, true),
      plot(index) {
        pinned = null;
        activate("results");
        if (!replayLayout.has("chart")) replayLayout.reveal("chart");
        charts.showOutput(index);
      },
    });
    window.QuantExplore?.mount({templates,api,getDataset:()=>dataset,openGraph(value) {
      if (!checkReplace()) return false;
      install(value,null,0,true);
      activate("studio");
      return true;
    }});
    bind();
    automation();
    metadata();
    setupAxes();
    sweepTable();
    pickList();
    activate(location.hash.slice(1) || "studio", false, true);
    openLinkedStarter();
    if (tab === "experiments" || tab === "backtest") deferredSpotStartup = true;
    else await loadSpotWorkspace();
    function syncViews() {
      sync();
      if (tab === "markets" && !document.hidden) marketWorkspace.sync();
    }
    setInterval(syncViews, 5500);
    window.addEventListener("focus", syncViews);
  }
  boot().catch((e) => {
    notice("Could not initialize the lab. " + e.message, true);
    $("serviceState").textContent = "Setup incomplete";
    $("serviceDot").className = "";
  });
})();
