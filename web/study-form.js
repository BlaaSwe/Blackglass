"use strict";
(() => {
  const field = (id) => document.getElementById("study-" + id);
  const targetInputs = () => [...field("form").querySelectorAll('[name="study-target"]')];
  const plural = (n, term) => n + " " + term + (n === 1 ? "" : "s");
  const rawFields = ["name", "horizons", "leverage", "delay", "workers", "from", "to"];
  const decimal = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i;
  const numeric = (text) => decimal.test(text.trim()) ? Number(text) : NaN;
  function option(date) {
    return new Option(
      new Date(date + "T00:00:00Z").toLocaleDateString("en-GB", {
        day: "numeric",
        month: "short",
        year: "numeric",
        timeZone: "UTC",
      }),
      date,
    );
  }
  function mount({ onValidate, onRun, onExport, onChange }) {
    const form = field("form");
    let catalog, profiles,
      busy = false,
      revision = 0;
    const storagePrefix = "quant-lab.study-draft.v1.";
    const memory = new Map();
    function recall(key) {
      if (memory.has(key)) return memory.get(key);
      try { return JSON.parse(localStorage.getItem(storagePrefix + key)); }
      catch { return null; }
    }
    function store(key, value) {
      memory.set(key, value);
      try { localStorage.setItem(storagePrefix + key, JSON.stringify(value)); }
      catch { /* Storage can be disabled. Keep edits for this session. */ }
    }
    const draftKey = (p) => "preset." + (p.preset_id || "default");
    const profileRevision = (p) => p.preset_revision || JSON.stringify(p.provenance.inputs);
    function saveDraft() {
      const values = Object.fromEntries(rawFields.map((id) => [id, field(id).value]));
      values.targets = targetInputs().filter((n) => n.checked).map((n) => n.value);
      values.costs = [...field("costs").children].map((row) =>
        Object.fromEntries([...row.querySelectorAll("input")].map((n) => [n.dataset.cost, n.value]))
      );
      store(draftKey(catalog), { revision: profileRevision(catalog), values });
    }
    function usable(values) {
      return values && rawFields.every((k) => typeof values[k] === "string") &&
        Array.isArray(values.targets) && values.targets.every((t) => typeof t === "string") &&
        Array.isArray(values.costs) && values.costs.length > 0 && values.costs.every((cost) =>
          typeof cost?.fee_bps === "string" && typeof cost.slippage_bps === "string");
    }
    function costRow(cost) {
      const row = document.createElement("div");
      row.className = "study-cost-row";
      for (const [k, label] of [
        ["fee_bps", "Fee (bps)"],
        ["slippage_bps", "Slippage (bps)"],
      ]) {
        const l = document.createElement("label");
        l.className = "study-field";
        l.textContent = label;
        const input = document.createElement("input");
        input.inputMode = "decimal";
        input.required = true;
        input.dataset.cost = k;
        input.value = String(cost[k]);
        l.append(input);
        row.append(l);
      }
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "Remove";
      remove.className = "study-remove";
      remove.setAttribute("aria-label", "Remove cost scenario");
      remove.onclick = () => {
        row.remove();
        changed();
        field("add-cost").focus();
      };
      row.append(remove);
      field("costs").append(row);
      return row;
    }
    function readForm() {
      const invalid = [],
        grid = {};
      function fault(node, message) {
        node.setAttribute("aria-invalid", "true");
        invalid.push(message);
      }
      form.querySelectorAll("[aria-invalid]").forEach((n) => n.removeAttribute("aria-invalid"));
      const name = field("name").value.trim();
      if (!name || name.length > 120) fault(field("name"), "Give the study a name of 1–120 characters.");
      grid.targets = targetInputs()
        .filter((n) => n.checked)
        .map((n) => n.value);
      if (!grid.targets.length) fault(targetInputs()[0], "Select at least one target.");
      function list(id, check, message, map = (x) => x) {
        const input = field(id),
          parts = input.value.split(",").map((s) => s.trim());
        const numbers = parts.map(numeric);
        if (numbers.some((n) => !Number.isFinite(n) || !check(n)))
          fault(input, message);
        return numbers.map(map);
      }
      grid.horizons = list(
        "horizons",
        (n) => Number.isInteger(n) && n >= 1 && n <= 720,
        "Horizons must be whole hours from 1 to 720.",
      );
      grid.leverage = list("leverage", (n) => n > 0 && n <= 125, "Leverage must be above 0 and at most 125.");
      grid.latency_ms = list(
        "delay",
        (n) => n >= 0 && n <= 10080 && Math.abs(n * 60000 - Math.round(n * 60000)) < 1e-6,
        "Use delays from 0 to 10,080 minutes, in whole milliseconds.",
        (n) => Math.round(n * 60000),
      );
      grid.costs = [...field("costs").children].map((row) => {
        const entry = {};
        for (const input of row.querySelectorAll("input")) {
          const n = numeric(input.value);
          if (!Number.isFinite(n) || n < 0 || n >= 10000)
            fault(input, "Fees and slippage must be at least 0 and below 10,000 bps.");
          entry[input.dataset.cost] = n;
        }
        return entry;
      });
      const workers = numeric(field("workers").value);
      if (!Number.isInteger(workers) || workers < 1 || workers > 8)
        fault(field("workers"), "Choose 1–8 replay workers.");
      const fold_start = field("from").value,
        fold_end = field("to").value;
      const selected = catalog.folds.filter((f) => f.start >= fold_start && f.end <= fold_end);
      if (!fold_start || !fold_end || !selected.length)
        fault(field("to"), "Choose an ordered range of published folds.");
      const proposals = Object.values(grid).reduce((n, axis) => n * axis.length, 1);
      if (proposals > 256) invalid.push("This grid exceeds 256 proposals. Reduce one of the axes.");
      return {
        config: { name, fold_start, fold_end, grid, workers,
          ...(catalog.preset_id ? {preset_id: catalog.preset_id, preset_revision: catalog.preset_revision} : {}) },
        errors: [...new Set(invalid)],
        proposals,
        folds: selected.length,
      };
    }
    function paint() {
      if (!catalog) return;
      const { errors, proposals, folds } = readForm();
      field("estimate").textContent = errors.length ? "Check setup to estimate trials" :
        plural(proposals, "proposal") +
        " × " +
        plural(folds, "fold") +
        " = " +
        plural(proposals * folds, "trial");
      field("fold-note").textContent = plural(folds, "evaluation fold") + " selected";
      field("errors").textContent = errors.join(" ");
      field("preset").disabled = busy;
      for (const id of ["run", "validate", "export-draft"]) field(id).disabled = busy || !!errors.length;
      for (const button of field("costs").querySelectorAll("button"))
        button.disabled = field("costs").children.length === 1;
    }
    function changed() {
      revision++;
      saveDraft();
      paint();
      onChange();
    }
    function load(meta, config = null, selectedId = null) {
      profiles = [meta, ...(meta.presets || [])];
      const requested = config ? config.preset_id || "" : selectedId ?? recall("active") ?? "";
      const chosen = profiles.find((p) => (p.preset_id || "") === requested);
      if (config && (!chosen || config.preset_revision !== chosen.preset_revision))
        throw new Error("This preset revision is no longer available. Refresh the catalog and choose a current setup.");
      catalog = chosen || meta;
      const saved = config ? null : recall(draftKey(catalog));
      const restored = saved?.revision === profileRevision(catalog) && usable(saved.values);
      const notice = !chosen ? "The previous preset is unavailable. Showing the built-in setup." :
        saved && !restored ? "The saved draft no longer matches this preset. Showing its current defaults." : "";
      const setup = config || catalog.defaults;
      const g = setup.grid;
      const values = restored ? saved.values : {
        name: setup.name, horizons: g.horizons.join(", "), leverage: g.leverage.join(", "),
        delay: g.latency_ms.map((ms) => ms / 60000).join(", "), workers: setup.workers,
        from: setup.fold_start, to: setup.fold_end, targets: g.targets, costs: g.costs,
      };
      const synthetic = p => /^Synthetic\b/i.test(p.provenance.source_role);
      field("preset").replaceChildren(...profiles.map((p) => new Option(p.name ||
        (synthetic(p) ? "Synthetic BTC demo" : "Built-in January–June 2024 BTC"), p.preset_id || "")));
      field("preset").value = catalog.preset_id || "";
      revision++;
      const source = catalog.provenance;
      const utcDay = (t) => new Date(t).toISOString().slice(0, 10);
      field("coverage").textContent = (synthetic(catalog) ? "Synthetic demo | " : "Development only | ") + utcDay(source.fixture.start_ms) +
        " to " + utcDay(source.fixture.end_ms_exclusive) + " UTC (end exclusive)";
      field("gap-hint").textContent = "Choose consecutive published folds. Expanding training; " +
        source.gap_hours + "-hour gap before evaluation.";
      field("input-note").textContent =
        source.fixture.hourly_bars.toLocaleString("en-US") +
        " published hours, " +
        source.fixture.exact_settlement_marks +
        (synthetic(catalog) ? " generated funding marks. Training begins " : " exact funding marks. Training begins ") +
        source.train_start +
        " UTC.";
      field("feature-note").textContent =
        "The browser uses the pinned ridge model and graph outputs " +
        source.features.join(", ") +
        ". Use the local runner for another causal graph or different ridge settings.";
      field("lowpass-note").textContent = "Change in the smoothed mark. The label matures " +
        (source.target_parameters?.gaussian_radius ?? 3) + " hours beyond the horizon.";
      field("from").replaceChildren(...catalog.folds.map((f) => option(f.start)));
      field("to").replaceChildren(...catalog.folds.map((f) => option(f.end)));
      for (const id of rawFields) field(id).value = values[id];
      targetInputs().forEach((n) => { n.checked = values.targets.includes(n.value); });
      field("costs").replaceChildren();
      values.costs.forEach(costRow);
      store("active", catalog.preset_id || "");
      if (config) saveDraft();
      busy = false;
      paint();
      return notice;
    }
    function run(action) {
      const v = readForm();
      if (!v.errors.length && !busy) action(v.config, revision);
    }
    field("preset").onchange = () => {
      if (busy) return;
      onChange(load(profiles[0], null, field("preset").value));
    };
    form.oninput = (e) => { if (e.target !== field("preset")) changed(); };
    form.onsubmit = (e) => {
      e.preventDefault();
      run(onRun);
    };
    field("validate").onclick = () => run(onValidate);
    field("export-draft").onclick = () => run(onExport);
    field("add-cost").onclick = () => {
      const row = costRow({ fee_bps: 4, slippage_bps: 2 });
      changed();
      row.querySelector("input").focus();
    };
    return {
      load,
      revision: () => revision,
      setBusy(on) {
        busy = on;
        paint();
      },
    };
  }
  window.StudyForm = { mount };
})();
