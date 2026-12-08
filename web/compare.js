(() => {
  "use strict";
  const mounts = new WeakMap();
  const formatPct = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 });
  const fmt = (n) => n.toLocaleString("en-US");
  const when = (t) => new Date(t * 1000).toISOString().slice(0, 16).replace("T", " ");

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function option(value, text) {
    const item = el("option", text);
    item.value = value;
    return item;
  }
  function unit(run, index) {
    return String(run.graph?.outputs?.[index]?.unit || run.outputs?.[index]?.unit || "")
      .trim()
      .toLowerCase();
  }
  const isPrice = (run, index) => ["usdt", "price"].includes(unit(run, index));
  function provenance(run) {
    const block = el("div", undefined, "rc-provenance");
    for (const [label, value] of [
      ["Graph", run.graph_hash],
      ["Data", run.dataset_revision],
    ]) {
      const code = el("code", value ? value.slice(0, 12) : "unknown");
      code.title = value || "";
      block.append(el("span", label), code);
    }
    return block;
  }
  function sortedRows(run) {
    if (
      !Array.isArray(run.rows) ||
      run.rows.some((r, i) => !Number.isSafeInteger(r.time) || (i > 0 && run.rows[i - 1].time >= r.time))
    ) {
      throw new Error("A run contains missing, duplicate, or unordered timestamps.");
    }
  }
  function comparison(left, right, li, ri) {
    if (!left.dataset_revision || left.dataset_revision !== right.dataset_revision) {
      throw new Error("Choose runs from the same dataset revision to compare their outputs.");
    }
    const step = left.window?.step ?? 3600;
    if (step !== (right.window?.step ?? 3600)) throw new Error('Choose runs on the same candle interval.');
    sortedRows(left);
    sortedRows(right);
    const runs = [left, right],
      indices = [li, ri],
      offsets = [[], []],
      rows = [];
    for (let a = 0, b = 0; a < left.rows.length && b < right.rows.length; ) {
      const x = left.rows[a],
        y = right.rows[b];
      if (x.time < y.time) {
        a++;
        continue;
      }
      if (x.time > y.time) {
        b++;
        continue;
      }
      if (
        ["open", "high", "low", "close"].some((f) => x[f] !== y[f]) ||
        !(x.close === null || Number.isFinite(x.close))
      ) {
        throw new Error("The stored BTC prices differ at " + when(x.time) + " UTC.");
      }
      if (rows.length && rows[rows.length - 1].time + step !== x.time) {
        throw new Error(
          "The candle clocks disagree inside the overlap.",
        );
      }
      rows.push(x);
      offsets[0].push(a++);
      offsets[1].push(b++);
    }
    if (!rows.length) throw new Error("These runs have no timestamps in common.");
    const outputs = runs.map((r, j) => {
      const o = r.outputs[indices[j]],
        tag = j ? "B" : "A";
      if (o.scores.length !== r.rows.length || o.labels.length !== r.rows.length) {
        throw new Error("A stored output has a different length from its price history.");
      }
      const scores = offsets[j].map((k) => o.scores[k]),
        labels = offsets[j].map((k) => o.labels[k]);
      return {
        ...o,
        node: tag + "::" + o.node,
        name: tag + " · " + o.name,
        scores,
        labels,
        stats: { long: 0, flat: 0, short: 0, missing: 0 },
      };
    });
    const graphOutputs = runs.map((r, j) => ({
      ...r.graph.outputs[indices[j]],
      node: outputs[j].node,
      name: outputs[j].name,
      unit: unit(r, indices[j]),
    }));
    const chart = {
      graph: { name: "Run comparison", outputs: graphOutputs },
      dataset_revision: left.dataset_revision,
      dataset_end: left.dataset_end ?? right.dataset_end,
      window: { start: rows[0].time, end: rows[rows.length - 1].time, step },
      rows,
      outputs,
    };
    if (runs.some((r, j) => isPrice(r, indices[j]))) return {chart, price: true};
    const binary = runs.map((r, j) => unit(r, indices[j]) === "binary");
    const names = binary[0] ? ["Keep", "Reject"] : ["Long", "Flat", "Short"];
    const matrix = names.map(() => names.map(() => 0));
    const missing = [0, 0];
    let pairs = 0,
      matches = 0;
    function bucket(o, i, isBinary) {
      if (!Number.isFinite(o.scores[i]) || !Number.isFinite(rows[i].close)) return -1;
      if (isBinary) return [1, 0].indexOf(o.scores[i]);
      return [1, 0, -1].indexOf(o.labels[i]);
    }
    rows.forEach((row, i) => {
      const codes = outputs.map((o, j) => {
        const label = o.labels[i],
          k = bucket(o, i, binary[j]);
        if (k < 0) missing[j]++;
        o.stats[k < 0 ? "missing" : label === 1 ? "long" : label === -1 ? "short" : "flat"]++;
        return k;
      });
      if (binary[0] !== binary[1] || codes.includes(-1)) return;
      matrix[codes[0]][codes[1]]++;
      pairs++;
      if (codes[0] === codes[1]) matches++;
    });
    return {
      chart,
      names,
      matrix,
      pairs,
      matches,
      missing,
      mixed: binary[0] !== binary[1],
    };
  }

  function mount(host, { getRun, getRuns, mountCharts }) {
    if (mounts.has(host)) return mounts.get(host);
    const panel = el("section", undefined, "rc");
    const setup = el("div", undefined, "rc-setup");
    const carriers = [0, 1].map((j) => {
      const tag = j ? "B" : "A",
        card = el("div", undefined, "rc-card");
      const picker = el("select"),
        choice = el("select"),
        info = el("div"),
        runLabel = el("label", "Run " + tag),
        outputLabel = el("label", "Output " + tag);
      picker.setAttribute("aria-label", "Run " + tag);
      choice.setAttribute("aria-label", "Output " + tag);
      runLabel.append(picker);
      outputLabel.append(choice);
      card.append(runLabel, outputLabel, info);
      setup.append(card);
      return { picker, choice, info, run: null, token: 0 };
    });
    const controls = el("div", undefined, "rc-controls"),
      go = el("button", "Compare", "primary");
    go.type = "button";
    go.disabled = true;
    const status = el("span");
    status.setAttribute("role", "status");
    controls.append(go, status);
    const metrics = el("section", undefined, "rc-metrics"),
      chartHost = el("div");
    const preferenceKey = "quant-lab.compare-chart.v1";
    let preference = {selection: [], settings: {}};
    try {
      const saved = JSON.parse(localStorage.getItem(preferenceKey));
      if (Array.isArray(saved?.selection) && saved.selection.length === 2 &&
          saved.selection.every(v => Array.isArray(v) && v.length === 2 && v.every(x => typeof x === "string")) &&
          saved.settings && typeof saved.settings === "object" && !Array.isArray(saved.settings)) preference = saved;
    } catch {}
    function remember() {
      try { localStorage.setItem(preferenceKey, JSON.stringify(preference)); } catch {}
    }
    const charts = mountCharts(chartHost, {
      onSettingsChange(patch) {
        if (!compared) return;
        Object.assign(preference.settings, patch);
        remember();
      },
    });
    panel.append(setup, controls, metrics, chartHost);
    host.replaceChildren(panel);
    let revision = 0,
      compared = "",
      inventory = [];
    function clear() {
      compared = "";
      metrics.replaceChildren();
      chartHost.hidden = true;
      charts.setResult(null);
    }
    function valid() {
      const [a, b] = carriers,
        both = a.run && b.run;
      let reason = "";
      if (inventory.length < 2) reason = "Record two runs in Graph studio to compare their outputs.";
      else if (!both) reason = "Loading the selected runs…";
      else if (a.run.id === b.run.id) reason = "Choose two different runs.";
      else if (!a.run.dataset_revision || a.run.dataset_revision !== b.run.dataset_revision) {
        reason = "Dataset revisions differ. Choose runs from the same revision.";
      } else if (!a.choice.value || !b.choice.value)
        reason = "Choose an output in each run.";
      go.disabled = Boolean(reason);
      if (reason) status.textContent = reason;
      return !reason;
    }
    const signature = () => JSON.stringify(carriers.map((v) => [v.picker.value, v.choice.value]));
    let comparing = 0;
    async function show() {
      if (!valid()) return;
      clear();
      const request = ++comparing, selection = signature();
      try {
        const [a, b] = carriers;
        const start = Math.max(a.run.window.start, b.run.window.start);
        const end = Math.min(a.run.window.end, b.run.window.end);
        if (start > end) throw new Error("These runs have no timestamps in common.");
        const indices = carriers.map(c => Number(c.choice.value));
        const runs = await Promise.all(carriers.map(async (c, j) => {
          if (!c.run.readWindow) return c.run;
          const part = await c.run.readWindow(start, end, [indices[j]]);
          return {...part, graph:{...part.graph, outputs:[part.graph.outputs[indices[j]]]}};
        }));
        if (request !== comparing || selection !== signature()) return;
        const r = comparison(runs[0], runs[1], a.run.readWindow ? 0 : indices[0], b.run.readWindow ? 0 : indices[1]);
        const { chart } = r;
        status.textContent =
          fmt(chart.rows.length) +
          " shared candle closes · " +
          when(chart.window.start) +
          " – " +
          when(chart.window.end) +
          " UTC";
        const head = el("div", undefined, "rc-metric-head");
        metrics.append(head);
        if (r.price) {
          head.append(el("strong", "Price overlay"), el("span", "Agreement requires two labeled outputs."));
        } else if (r.mixed) {
          head.append(
            el("strong", "Different label meanings"),
            el(
              "span",
              "One output measures keep/reject and the other measures direction. Compare two outputs of the same kind for agreement counts.",
            ),
          );
        } else {
          head.append(
            el(
              "strong",
              r.pairs ? formatPct.format(r.matches / r.pairs) + " agreement" : "No comparable labels",
            ),
            el(
              "span",
              fmt(r.matches) +
                " matching / " +
                fmt(r.pairs) +
                " jointly labeled hours · " +
                fmt(chart.rows.length - r.pairs) +
                " hours excluded for missing data",
            ),
          );
          const table = el("table"),
            caption = el("caption", "Class counts · rows show A, columns show B");
          table.append(caption);
          const ths = el("tr");
          ths.append(el("th", "A / B"));
          r.names.forEach((n) => ths.append(el("th", n)));
          table.createTHead().append(ths);
          const tbody = table.createTBody();
          r.matrix.forEach((row, j) => {
            const tr = el("tr"),
              name = el("th", r.names[j]);
            name.scope = "row";
            tr.append(name);
            row.forEach((v, k) => tr.append(el("td", fmt(v), j === k ? "rc-match" : undefined)));
            tbody.append(tr);
          });
          metrics.append(table);
        }
        const selected = carriers.map(c => [c.picker.value, c.choice.value]);
        const sameRuns = selected.every(([id], j) => preference.selection[j]?.[0] === id);
        preference = {selection: selected, settings: {colorScope: "pane", ...(sameRuns ? preference.settings : {})}};
        charts.applySettings?.(preference.settings);
        chartHost.hidden = false;
        charts.setResult(chart);
        compared = selection;
        remember();
      } catch (error) {
        if (request === comparing && selection === signature()) status.textContent = error.message;
      }
    }
    async function load(j) {
      const c = carriers[j],
        wanted = c.picker.value,
        seq = ++c.token;
      const saved = preference.selection[j];
      const oldChoice = c.run?.id === wanted ? c.choice.value : saved?.[0] === wanted ? saved[1] : "";
      if (c.run?.id !== wanted) c.run = null;
      if (!wanted) {
        c.choice.replaceChildren();
        c.info.replaceChildren();
        return;
      }
      try {
        const r = c.run || (await getRun(wanted));
        if (seq !== c.token) return;
        c.run = r;
        c.info.replaceChildren(provenance(r));
        const choices = r.outputs.map((o, i) => option(String(i), o.name || o.node));
        c.choice.replaceChildren(...choices);
        if (choices.some((o) => o.value === oldChoice)) c.choice.value = oldChoice;
        else if (choices.length) c.choice.selectedIndex = Math.max(0, r.outputs.findIndex((_, i) => !isPrice(r, i)));
        c.choice.disabled = !choices.length;
      } catch (error) {
        if (seq !== c.token) return;
        c.choice.replaceChildren();
        c.info.replaceChildren();
        status.textContent = error.message;
        go.disabled = true;
        throw error;
      }
    }
    carriers.forEach((c, j) => {
      c.picker.onchange = async () => {
        clear();
        c.choice.disabled = true;
        go.disabled = true;
        status.textContent = "Loading the selected run…";
        try {
          await load(j);
          if (valid()) status.textContent = "Ready to compare.";
        } catch (_) {
          /* load reported the failure */
        }
      };
      c.choice.onchange = () => {
        clear();
        if (valid()) status.textContent = "Ready to compare.";
      };
    });
    go.onclick = show;
    async function refresh() {
      const seq = ++revision,
        previous = signature();
      try {
        const all = await getRuns();
        if (seq !== revision) return;
        inventory = all;
        carriers.forEach((c, j) => {
          const saved = c.picker.value || preference.selection[j]?.[0];
          c.picker.replaceChildren(
            ...all.map((x) =>
              option(x.id, (x.name || x.id) + " · " + when(x.created_at) + " · " + x.id.slice(-8)),
            ),
          );
          if (all.some((x) => x.id === saved)) c.picker.value = saved;
          else if (all[j]) c.picker.value = all[j].id;
          c.picker.disabled = all.length < 2;
        });
        if (all.length < 2) {
          clear();
          carriers.forEach((c) => {
            c.token++;
            c.run = null;
            c.choice.replaceChildren();
            c.choice.disabled = true;
            c.info.replaceChildren();
          });
          valid();
          return;
        }
        await Promise.all(carriers.map((_, j) => load(j)));
        if (seq !== revision) return;
        if (!valid()) {
          clear();
          return;
        }
        if (compared && previous === signature() && compared === signature()) return;
        show();
      } catch (error) {
        if (seq === revision) {
          clear();
          go.disabled = true;
          status.textContent = error.message;
        }
      }
    }
    clear();
    const view = { refresh };
    mounts.set(host, view);
    return view;
  }
  window.RunCompare = { mount };
})();
