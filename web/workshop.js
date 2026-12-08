"use strict";
(() => {
  const DRAFT_KEY = "btc-quant-lab.custom-node.v1";
  const fields = ["close", "open", "high", "low", "volume"];
  const examples = [
    {
      name: "Bounded momentum",
      description: "A trailing z-score compressed into a range from −1 to +1.",
      inputs: ["price"],
      expression: "tanh(zscore(price, period))",
      unit: "score",
      band: 0.35,
      params: [{ key: "period", label: "Window (bars)", default: 24, min: 2, max: 240, step: 1 }],
    },
    {
      name: "Log return",
      description: "The logarithmic price change over a trailing interval.",
      inputs: ["price"],
      expression: "100 * log(price / lag(price, period))",
      unit: "%",
      band: 0.15,
      params: [{ key: "period", label: "Lookback (bars)", default: 4, min: 1, max: 168, step: 1 }],
    },
    {
      name: "Forward log return",
      description: "A future price target that matures after the selected horizon.",
      inputs: ["price"],
      expression: "100 * log(lead(price, horizon) / price)",
      unit: "%",
      band: 0.15,
      params: [{ key: "horizon", label: "Horizon (bars)", default: 4, min: 1, max: 168, step: 1 }],
    },
    {
      name: "Candle position",
      description: "Where the close sits between the hourly low and high.",
      inputs: ["price", "high", "low"],
      expression: "2 * (price - low) / (high - low) - 1",
      unit: "score",
      band: 0.3,
      params: [],
    },
  ];
  const copy = (v) => JSON.parse(JSON.stringify(v));
  const slug = (s) =>
    s
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 48);
  const utcDate = (t) => new Date(t * 1000).toISOString().slice(0, 10);
  const num = (n) =>
    Number.isFinite(n) ? Number(n.toPrecision(5)).toLocaleString("en-US", { maximumFractionDigits: 6 }) : "—";
  function node(tag, text) {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = text;
    return n;
  }
  function suffix(op) {
    const parts = /^user\.([^.]+)\.v(\d+)$/.exec(op || "");
    return parts ? { id: parts[1], revision: Number(parts[2]) } : null;
  }
  function mount(host, { api, market, onSaved, onInsert, onShare, onLayoutChange }) {
    host.innerHTML = `
      <div class="nw-library"><div class="nw-library-pick">
        <label>Node library<select data-w="library" aria-label="Open a saved custom node"></select></label></div>
        <div class="nw-row"><button data-w="new">New node</button><button data-w="fork">Fork node</button><button type="button" data-w="share">Share or import</button><div data-w="layout"><button data-w="layoutButton">Layout</button></div></div></div>
      <div class="nw-layout"><section class="nw-editor" aria-label="Custom node definition">
        <label class="nw-field"><span class="nw-name-line">Node name <span data-w="revision" class="nw-badge">Draft</span></span><input data-w="name" maxlength="160" placeholder="Name this node"></label>
        <label class="nw-field">Formula<textarea data-w="expression" spellcheck="false" rows="3" placeholder="tanh(zscore(price, period))"></textarea></label>
        <div class="nw-formula-tools"><select data-w="example" aria-label="Load example formula"></select><button data-w="helpToggle" aria-expanded="false">Function reference</button></div>
        <section data-w="help" class="nw-help" hidden><label class="nw-field">Find a function<input data-w="search" type="search" placeholder="e.g. lag or tanh"></label><div data-w="functions"></div></section>
        <div class="nw-commit"><button data-w="save" class="primary">Save node</button><button data-w="use">Use in graph →</button><button data-w="update" hidden>Update graph instance</button></div>
        <p data-w="message" aria-live="polite" hidden></p>
      </section>
      <section class="nw-editor nw-settings" aria-label="Node bindings and parameters">
        <fieldset><legend>Series inputs</legend><div class="nw-col-labels nw-input-grid"><span>Variable</span><span>Test against</span><span></span></div>
          <div data-w="inputs"></div><button class="nw-link" data-w="addInput">+ Input</button></fieldset>
        <fieldset><legend>Parameters</legend><div data-w="params"></div><button class="nw-link" data-w="addParam">+ Parameter</button></fieldset>
        <div class="nw-pair"><label class="nw-field">Output unit<input data-w="unit" list="nw-units" placeholder="score"></label>
        <datalist id="nw-units"><option value="score"><option value="%"><option value="USDT"><option value="binary"></datalist>
        <label class="nw-field">Neutral band ±<input data-w="band" type="number" step="any" min="0"></label></div>
        <details class="nw-details"><summary>Library details</summary>
          <label class="nw-field">Library ID<input data-w="id" maxlength="48" placeholder="bounded-momentum"></label>
          <label class="nw-field">Description<input data-w="description" maxlength="500"></label>
          <button data-w="jsonButton">Edit definition JSON</button></details>
      </section>
      <section class="nw-preview" aria-label="BTC custom node test"><div class="nw-heading"><small data-w="marketName"></small>
        <select data-w="range" aria-label="Custom node test window"><option value="48">48 hours</option><option value="168" selected>7 days</option><option value="720">30 days</option><option value="custom">Custom dates</option></select></div>
        <div class="nw-date" data-w="dates" hidden><label>From <input type="date" data-w="start"></label><label>Through <input type="date" data-w="end"></label></div>
        <div class="nw-test-controls"><label><input data-w="auto" type="checkbox" checked> Live test</label>
          <button data-w="test" title="Test formula (Ctrl+Enter)">Test on BTC</button><span data-w="state" role="status"></span></div>
        <div class="nw-metrics"><div><small>Availability</small><strong data-w="time">—</strong></div><div><small>Valid hours</small><strong data-w="valid">—</strong></div><div><small>Last valid value</small><strong data-w="last">—</strong></div></div>
      </section><div data-w="chart"></div></div>
      <dialog class="nw-json" data-w="jsonDialog"><form method="dialog"><div class="nw-heading"><h2>Definition JSON</h2><button value="cancel" aria-label="Close definition JSON">×</button></div>
      <label class="nw-field">Node definition<textarea data-w="jsonText" spellcheck="false" rows="12"></textarea></label>
      <p data-w="jsonError" role="status" hidden></p><div class="nw-commit"><button value="cancel">Cancel</button><button type="button" class="primary" data-w="applyJson">Apply to draft</button></div></form></dialog>`;
    const ui = Object.fromEntries([...host.querySelectorAll("[data-w]")].map((e) => [e.dataset.w, e]));
    const primary = WorkspaceCharts.bindPrimary(ui.chart, market);
    const feed = WorkspaceCharts.feed({ api, market, currentLabel: "Current node test" });
    const chart = { setResult(r) { primary.chart.setResult(r); feed.setResult(r); } };
    let layout;
    layout = PaneGrid.mount({
      grid: host.querySelector(".nw-layout"),
      button: ui.layoutButton,
      host: ui.layout,
      kind: "workshop",
      defaultName: "Node workshop",
      legacyTypes: ["definition", "chart"],
      types: {
        definition: { label: "Definition", getElement: () => host.querySelector(".nw-editor") },
        inputs: { label: "Bindings & parameters", getElement: () => host.querySelector(".nw-settings") },
        bench: { label: "BTC test bench", getElement: () => host.querySelector(".nw-preview") },
        chart: { label: "Node test chart", duplicateAs:"chart-extra", getElement: () => ui.chart },
        ...feed.types,
      },
      defaults: [
        { type:"definition", x:0, y:0, w:5, h:6 }, { type:"inputs", x:0, y:6, w:5, h:10 },
        { type:"bench", x:5, y:0, w:7, h:4 }, { type:"chart", x:5, y:4, w:7, h:12 },
      ],
      onChange: () => { primary.sync(layout); onLayoutChange?.(); },
    });
    primary.sync(layout);
    let rows = [],
      functions = [],
      definition,
      savedDefinition,
      instance = null,
      id,
      revision = 0,
      dirty = false,
      bindings = [],
      overrides = [],
      idManual = false;
    let generation = 0,
      delay,
      testRunning = false,
      testAgain = false,
      active = false,
      saving = false,
      held = false,
      saveEpoch = 0,
      requestOpen = 0,
      lastLibrarySignature = "";
    function say(text = "", error = false) {
      ui.message.hidden = !text;
      ui.message.textContent = text;
      ui.message.classList.toggle("error", error);
    }
    function status(text, error = false) {
      ui.state.textContent = text;
      ui.state.classList.toggle("error", error);
    }
    function preserve() {
      try {
        localStorage.setItem(
          DRAFT_KEY,
          JSON.stringify({
            definition,
            savedDefinition,
            id,
            revision,
            dirty,
            bindings,
            overrides,
            idManual,
            held,
            range: ui.range.value,
            start: ui.start.value,
            end: ui.end.value,
            auto: ui.auto.checked,
          }),
        );
      } catch {
        say("Browser storage is unavailable. Save a version to keep this node.", true);
      }
    }
    function buttons() {
      ui.revision.textContent = revision
        ? "v" + revision + (dirty ? " · edited" : " · saved")
        : "Unsaved draft";
      ui.save.disabled = saving || (!dirty && revision > 0) || held;
      ui.save.textContent = revision ? "Save new version" : "Save node";
      ui.use.disabled = dirty || !revision || saving;
      ui.update.hidden = !instance;
      ui.update.disabled = ui.use.disabled;
      if (instance)
        ui.update.title =
          "Update " +
          instance.nodeId +
          " in " +
          instance.graphName +
          ". Connections with matching input names are retained.";
      ui.use.title = ui.use.disabled
        ? "Save the definition before adding it to a graph."
        : "Add this pinned version with the current test bindings.";
      ui.id.disabled = revision > 0;
      ui.fork.disabled = saving;
    }
    function queueTest(ms = 450) {
      generation++;
      clearTimeout(delay);
      status(ui.auto.checked ? "Updating…" : "Changed · test to update");
      for (const key of ["time", "valid", "last"]) ui[key].textContent = "—";
      ui.chart.classList.add("nw-stale");
      host.classList.add("nw-test-stale");
      if (active && ui.auto.checked) delay = setTimeout(test, ms);
    }
    function changed(isDefinition = true) {
      if (isDefinition) {
        dirty = true;
        saveEpoch++;
        say();
      }
      preserve();
      buttons();
      queueTest();
    }
    function repopulateLibrary() {
      ui.library.replaceChildren(
        new Option(revision ? definition.name + " · v" + revision : "Current draft", ""),
      );
      for (const row of rows) ui.library.add(new Option(row.definition.name + " · v" + row.revision, row.id));
      ui.library.value = "";
    }
    function setLibrary(list) {
      if (!Array.isArray(list)) return;
      const signature = JSON.stringify(list.map((r) => [r.id, r.revision, r.definition.name]));
      if (signature === lastLibrarySignature) return;
      rows = [...list].sort((a, b) => a.definition.name.localeCompare(b.definition.name, "en", {numeric:true}) || a.id.localeCompare(b.id));
      lastLibrarySignature = signature;
      repopulateLibrary();
      if (initialExample && !dirty && !revision && rows.some((r) => r.id === "bounded-momentum")) {
        const starter = rows.find((r) => r.id === "bounded-momentum");
        initialExample = false;
        setDefinition(starter.definition, starter.id, starter.revision);
        return;
      }
      initialExample = false;
      const latest = rows.find((r) => r.id === id);
      if (latest && revision && latest.revision > revision)
        say(
          "Version " +
            latest.revision +
            " is available in the library. Your open version is v" +
            revision +
            ".",
          false,
        );
    }
    function numeric(value, fn, label) {
      const e = node("input");
      e.type = "number";
      e.step = "any";
      e.value = value ?? "";
      e.setAttribute("aria-label", label);
      e.oninput = () => fn(e.value === "" ? null : e.valueAsNumber);
      return e;
    }
    function textInput(value, fn, label) {
      const e = node("input");
      e.value = value;
      e.setAttribute("aria-label", label);
      e.spellcheck = false;
      e.oninput = () => fn(e.value);
      return e;
    }
    function labeled(text, control) {
      const label = node("label", text);
      label.className = "nw-field";
      label.append(control);
      return label;
    }
    function removeButton(label, fn) {
      const b = node("button", "×");
      b.className = "nw-delete";
      b.title = label;
      b.setAttribute("aria-label", label);
      b.onclick = fn;
      return b;
    }
    function paintSignature() {
      ui.inputs.replaceChildren();
      ui.params.replaceChildren();
      definition.inputs.forEach((v, i) => {
        const row = node("div");
        row.className = "nw-input-grid";
        const select = node("select");
        fields.forEach((f) => select.add(new Option(f, f)));
        select.value = bindings[i] || "close";
        select.setAttribute("aria-label", "Test source for " + v);
        select.onchange = () => {
          bindings[i] = select.value;
          changed(false);
        };
        row.append(
          textInput(
            v,
            (s) => {
              definition.inputs[i] = s;
              changed();
            },
            "Input " + (i + 1) + " name",
          ),
          select,
          removeButton("Remove input " + (i + 1), () => {
            definition.inputs.splice(i, 1);
            bindings.splice(i, 1);
            paintSignature();
            changed();
          }),
        );
        ui.inputs.append(row);
      });
      definition.params.forEach((p, i) => {
        const row = node("div");
        row.className = "nw-param";
        const line = node("div");
        line.className = "nw-param-line";
        line.append(
          labeled(
            "Variable",
            textInput(
              p.key,
              (s) => {
                p.key = s;
                changed();
              },
              "Parameter " + (i + 1) + " name",
            ),
          ),
          labeled(
            "Default",
            numeric(
              p.default,
              (v) => {
                p.default = v;
                changed();
              },
              "Default value " + (i + 1),
            ),
          ),
          labeled(
            "Test value",
            numeric(
              overrides[i],
              (v) => {
                overrides[i] = v;
                changed(false);
              },
              "Test value " + (i + 1),
            ),
          ),
          removeButton("Remove parameter " + (i + 1), () => {
            definition.params.splice(i, 1);
            overrides.splice(i, 1);
            paintSignature();
            changed();
          }),
        );
        line.children[2].querySelector("input").placeholder = "Default";
        const details = node("details");
        details.className = "nw-param-settings";
        details.append(node("summary", "Range and display name"));
        const settings = node("div");
        settings.className = "nw-param-fields";
        settings.append(
          labeled(
            "Display name",
            textInput(
              p.label,
              (s) => {
                p.label = s;
                changed();
              },
              "Parameter display name",
            ),
          ),
        );
        ["min", "max", "step"].forEach((k) =>
          settings.append(
            labeled(
              k,
              numeric(
                p[k],
                (v) => {
                  p[k] = v;
                  changed();
                },
                k + " for parameter " + (i + 1),
              ),
            ),
          ),
        );
        details.append(settings);
        row.append(line, details);
        ui.params.append(row);
      });
    }
    function setDefinition(def, key = null, rev = 0, opts = {}) {
      requestOpen++;
      saveEpoch++;
      held = !!opts.held;
      savedDefinition = rev ? copy(opts.savedDefinition || def) : null;
      instance = opts.instance || null;
      definition = copy(def);
      definition.params ??= [];
      definition.description ??= "";
      definition.unit ??= "score";
      definition.band ??= 0;
      id = key || slug(definition.name);
      revision = rev;
      dirty = opts.dirty ?? false;
      idManual = opts.idManual ?? !!rev;
      bindings = definition.inputs.map((v, i) => opts.bindings?.[i] || (fields.includes(v) ? v : "close"));
      overrides = definition.params.map((p, i) => opts.overrides?.[i] ?? null);
      for (const k of ["name", "description", "unit", "band", "expression"]) ui[k].value = definition[k];
      ui.id.value = id;
      say();
      paintSignature();
      buttons();
      repopulateLibrary();
      chart.setResult(null);
      queueTest(0);
      preserve();
    }
    function canReplace() {
      return !dirty || window.confirm("Replace your unsaved custom-node edits?");
    }
    async function openRecord(record, ask = true, context = null) {
      if (ask && !canReplace()) return false;
      const local = rows.find((r) => r.id === record.id);
      const target = context || (instance && suffix(instance.op)?.id === record.id ? instance : null);
      setDefinition(record.definition, record.id, record.revision, {
        held: !!record.embedded || (!!local && local.revision > record.revision),
        instance: target,
        bindings: context?.bindings,
        overrides: context?.overrides,
      });
      if (held)
        say(
          "This graph uses a pinned version. Fork it to edit independently, or open the latest library version.",
        );
      else if (target)
        say(
          "Editing " +
            target.nodeId +
            " from " +
            target.graphName +
            ". Update the graph instance after saving to keep its connections.",
        );
      return true;
    }
    function newDraft(ask = true) {
      if (ask && !canReplace()) return false;
      setDefinition({
        name: "Untitled node",
        description: "",
        inputs: ["price"],
        params: [],
        expression: "price",
        unit: "USDT",
        band: 0,
      });
      ui.name.focus();
      ui.name.select();
      return true;
    }
    function currentParams() {
      return Object.fromEntries(
        definition.params.flatMap((p, i) =>
          overrides[i] === null || overrides[i] === undefined ? [] : [[p.key, overrides[i]]],
        ),
      );
    }
    function currentBindings() {
      return Object.fromEntries(definition.inputs.map((v, i) => [v, bindings[i]]));
    }
    function windowRange() {
      const d = market();
      if (ui.range.value === "custom") {
        const start = Date.parse(ui.start.value + "T00:00:00Z") / 1000,
          end = Date.parse(ui.end.value + "T23:59:59Z") / 1000;
        if (!Number.isFinite(start) || !Number.isFinite(end) || start > end)
          throw Error("Choose a valid date range.");
        return { start, end };
      }
      return { start: Math.max(d.start, d.end - (Number(ui.range.value) - 1) * d.step), end: d.end };
    }
    async function test() {
      clearTimeout(delay);
      if (!active) return;
      if (testRunning) {
        testAgain = true;
        return;
      }
      testRunning = true;
      const ticket = generation;
      try {
        status("Testing…");
        const r = await api("/api/nodes/test", {
          definition: copy(definition),
          bindings: currentBindings(),
          params: currentParams(),
          ...windowRange(),
        });
        if (ticket !== generation || !active) return;
        const o = r.outputs[0];
        ui.time.textContent = o.lookahead ? "After " + o.lookahead + " h" : "At bar close";
        ui.valid.textContent = o.stats.valid.toLocaleString() + " / " + r.rows.length.toLocaleString();
        const last = o.scores.findLastIndex(Number.isFinite);
        ui.last.textContent = last >= 0 ? num(o.scores[last]) + " " + (definition.unit || "") : "—";
        if (last >= 0) ui.last.title = new Date(r.rows[last].time * 1000).toISOString();
        status("Tested · " + r.elapsed_ms + " ms");
        chart.setResult(r);
        host.classList.remove("nw-test-stale");
        ui.chart.classList.remove("nw-stale");
      } catch (e) {
        if (ticket === generation && active) {
          status(e.message, true);
          chart.setResult(null);
          ui.chart.classList.remove("nw-stale");
          host.classList.remove("nw-test-stale");
        }
      } finally {
        testRunning = false;
        if (testAgain) {
          testAgain = false;
          if (active) test();
        }
      }
    }
    async function save() {
      if (saving || held) return;
      if (!/^[a-z][a-z0-9_-]{0,47}$/.test(id)) {
        say(
          "Use a library ID starting with a lowercase letter, followed by up to 47 lowercase letters, digits, hyphens or underscores.",
          true,
        );
        return;
      }
      const epoch = saveEpoch,
        view = requestOpen,
        def = copy(definition);
      saving = true;
      buttons();
      say();
      try {
        const record = await api(
          "/api/nodes/" + encodeURIComponent(id),
          { definition: def, expected_revision: revision },
          "PUT",
        );
        if (view === requestOpen) {
          revision = record.revision;
          id = record.id;
          ui.id.value = id;
          savedDefinition = copy(record.definition);
          dirty = epoch !== saveEpoch;
          idManual = true;
          persistAfterSave();
        }
        await onSaved(record);
        if (view === requestOpen) say("Saved " + record.definition.name + " · v" + record.revision + ".");
      } catch (e) {
        say(
          e.status === 409
            ? "This ID already has a newer version. Save as a copy, or open the latest version from the library."
            : e.message,
          true,
        );
      } finally {
        saving = false;
        buttons();
      }
    }
    function persistAfterSave() {
      preserve();
      repopulateLibrary();
      buttons();
    }
    function showFunctions() {
      const q = ui.search.value.trim().toLowerCase();
      ui.functions.replaceChildren();
      for (const f of functions.filter((x) => (x.name + " " + x.signature).toLowerCase().includes(q))) {
        const row = node("div"),
          c = node("code", f.signature || f.name);
        row.append(c);
        if (f.description) row.append(node("small", f.description));
        ui.functions.append(row);
      }
      if (!ui.functions.children.length)
        ui.functions.append(
          node("p", functions.length ? "No matching functions." : "Loading function reference…"),
        );
    }
    function setActive(value) {
      if (active === value) return;
      active = value;
      feed.setActive(value);
      if (active) {
        if (ui.auto.checked) queueTest(0);
        if (!functions.length)
          api("/api/nodes/language")
            .then((l) => {
              functions = l.functions || [];
              showFunctions();
            })
            .catch((e) => status(e.message, true));
      } else {
        generation++;
        clearTimeout(delay);
        layout.leave();
      }
    }
    ui.new.onclick = () => { if (newDraft()) layout.reveal("definition"); };
    ui.share.onclick = () => onShare(copy(definition),id,revision && !dirty ? revision : null);
    ui.fork.onclick = () => {
      const def = copy(definition);
      def.name += " copy";
      setDefinition(def, null, 0, { dirty: true, bindings, overrides, instance });
      ui.name.focus();
    };
    ui.library.onchange = () => {
      const rec = rows.find((r) => r.id === ui.library.value);
      ui.library.value = "";
      if (rec) openRecord(rec);
    };
    ui.example.add(new Option("Load an example…", ""));
    examples.forEach((x, i) => ui.example.add(new Option(x.name, String(i))));
    ui.example.onchange = () => {
      const option = ui.example.value;
      ui.example.value = "";
      if (option !== "" && canReplace()) setDefinition(examples[Number(option)]);
    };
    for (const k of ["name", "description", "unit", "expression", "band"])
      ui[k].oninput = () => {
        definition[k] = k === "band" ? (ui.band.value === "" ? null : ui.band.valueAsNumber) : ui[k].value;
        if (k === "name" && !idManual && !revision) {
          id = slug(definition.name);
          ui.id.value = id;
        }
        changed();
      };
    ui.id.oninput = () => {
      id = ui.id.value;
      idManual = !!id;
      changed();
    };
    ui.helpToggle.onclick = () => {
      ui.help.hidden = !ui.help.hidden;
      ui.helpToggle.setAttribute("aria-expanded", String(!ui.help.hidden));
      if (!ui.help.hidden) {
        showFunctions();
        ui.search.focus();
      }
    };
    ui.search.oninput = showFunctions;
    function unique(base) {
      const used = new Set([...definition.inputs, ...definition.params.map((p) => p.key)]);
      let next = base,
        i = 2;
      while (used.has(next)) next = base + i++;
      return next;
    }
    ui.addInput.onclick = () => {
      definition.inputs.push(unique("source"));
      bindings.push("close");
      paintSignature();
      changed();
    };
    ui.addParam.onclick = () => {
      const key = unique("period");
      definition.params.push({ key, label: key, default: 12, min: 1, max: 240, step: 1 });
      overrides.push(null);
      paintSignature();
      changed();
    };
    ui.range.onchange = () => {
      ui.dates.hidden = ui.range.value !== "custom";
      changed(false);
    };
    ui.start.onchange = ui.end.onchange = () => changed(false);
    ui.auto.onchange = () => {
      clearTimeout(delay);
      preserve();
      if (ui.auto.checked) queueTest(0);
    };
    ui.test.onclick = () => {
      generation++;
      test();
    };
    ui.expression.onkeydown = (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        generation++;
        test();
      }
    };
    ui.jsonButton.onclick = () => {
      ui.jsonText.value = JSON.stringify(definition, null, 2);
      ui.jsonError.hidden = true;
      ui.jsonDialog.showModal();
    };
    ui.applyJson.onclick = () => {
      try {
        const obj = JSON.parse(ui.jsonText.value);
        if (
          !obj ||
          typeof obj.name !== "string" ||
          typeof obj.expression !== "string" ||
          !Array.isArray(obj.inputs) ||
          !obj.inputs.every((s) => typeof s === "string") ||
          !Array.isArray(obj.params ?? []) ||
          !(obj.params ?? []).every((p) => p && typeof p.key === "string")
        )
          throw Error(
            "Supply a definition with a name, formula expression, named inputs and parameter specifications.",
          );
        const nextId = revision || idManual ? id : slug(obj.name);
        const testBindings = obj.inputs.map(
          (v) => bindings[definition.inputs.indexOf(v)] ?? (fields.includes(v) ? v : "close"),
        );
        setDefinition(obj, nextId, revision, {
          dirty: true,
          bindings: testBindings,
          idManual,
          held,
          instance,
          savedDefinition,
        });
        ui.jsonDialog.close();
      } catch (e) {
        ui.jsonError.hidden = false;
        ui.jsonError.textContent = e.message;
      }
    };
    async function use(target) {
      if (!revision || dirty) return;
      try {
        await onInsert(
          {
            id,
            revision,
            op: "user." + id + ".v" + revision,
            definition: copy(savedDefinition || definition),
          },
          currentBindings(),
          currentParams(),
          target,
        );
        if (target) {
          instance = null;
          buttons();
        }
      } catch (e) {
        say(e.message, true);
      }
    }
    ui.save.onclick = save;
    document.addEventListener("keydown", (event) => {
      if (
        active &&
        !document.querySelector("dialog[open]") &&
        (event.ctrlKey || event.metaKey) &&
        !event.altKey &&
        event.key.toLowerCase() === "s"
      ) {
        event.preventDefault();
        if (!ui.save.disabled) save();
      }
    });
    ui.use.onclick = () => use(null);
    ui.update.onclick = () => use(instance);
    function showMarket() {
      ui.marketName.textContent = QuantCharts.marketName(market().source) + "/USDT · 1h close";
    }
    const d = market();
    showMarket();
    let draft;
    try {
      draft = JSON.parse(localStorage.getItem(DRAFT_KEY));
      if (
        !draft?.definition?.name ||
        typeof draft.definition.expression !== "string" ||
        !Array.isArray(draft.definition.inputs) ||
        !Array.isArray(draft.definition.params)
      )
        draft = null;
    } catch {}
    let initialExample = !draft;
    ui.range.value = draft?.range || "168";
    ui.dates.hidden = ui.range.value !== "custom";
    ui.start.value = draft?.start || utcDate(d.end - 6 * 86400);
    ui.end.value = draft?.end || utcDate(d.end);
    ui.auto.checked = draft?.auto ?? true;
    setDefinition(draft?.definition || examples[0], draft?.id, draft?.revision || 0, draft || {});
    return {
      layout,
      setActive,
      setLibrary,
      newDraft,
      openRecord,
      canOpenImport: () => !dirty && !saving,
      marketChanged: () => {
        showMarket();
        if (active && ui.auto.checked) queueTest(0);
      },
      suffix,
    };
  }
  window.NodeWorkshop = { mount };
})();
