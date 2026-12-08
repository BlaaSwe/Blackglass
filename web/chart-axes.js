(() => {
  "use strict";

  const PRICE = "price";
  const currencyPlot = (unit) => "currency:" + unit;
  const sideOf = (value) => value === "right" ? "right" : "left";
  let editorCount = 0;

  function create(onChange) {
    let entries = [];
    let plots = [];
    let assignments = new Map();
    let rows = new Map();
    let rowSignature = "";
    let market = null;

    function automatic(entry) {
      if (entry.index === -1) return PRICE;
      if (!entry.priceUnit) return "series:" + entry.key;
      return entry.unit === market?.unit ? PRICE : currencyPlot(entry.unit);
    }

    function element(tag, text, className) {
      const el = document.createElement(tag);
      if (text) el.textContent = text;
      if (className) el.className = className;
      return el;
    }

    const toggle = element("button", "Axes");
    toggle.type = "button";
    toggle.title = "Configure series and shared axes";
    const panel = element("section", "", "qa-axes");
    panel.id = "qa-axis-editor-" + ++editorCount;
    panel.hidden = true;
    panel.setAttribute("aria-label", "Series and axes");
    toggle.setAttribute("aria-controls", panel.id);
    toggle.setAttribute("aria-expanded", "false");

    const table = element("table");
    table.setAttribute("aria-label", "Series placement");
    const header = table.createTHead().insertRow();
    for (const name of ["Series", "Plot", "Y-axis"]) {
      const th = element("th", name);
      th.scope = "col";
      header.append(th);
    }
    const body = table.createTBody();
    const actions = element("div", "", "qa-axes-actions");
    const overlay = element("button", "Overlay visible");
    const reset = element("button", "Reset axes");
    overlay.type = reset.type = "button";
    overlay.title = "Move all visible series onto the same left axis";
    reset.title = "Restore automatic plots and axes";
    const addPlot = element("form", "", "qa-axes-add");
    const manage = element("select");
    manage.setAttribute("aria-label", "Edit named plot");
    manage.hidden = true;
    let plotChoices = "";
    const nameInput = element("input");
    nameInput.type = "text";
    nameInput.placeholder = "New plot name";
    nameInput.setAttribute("aria-label", "New plot name");
    nameInput.maxLength = 60;
    nameInput.required = true;
    const add = element("button", "Add plot");
    add.type = "submit";
    const remove = element("button", "Remove plot");
    remove.type = "button";
    remove.hidden = true;
    addPlot.append(manage, nameInput, add, remove);
    actions.append(overlay, reset, addPlot);
    panel.append(table, actions);

    // A series may use another series' plot even if that owner is hidden.
    // Keep saved assignments for temporarily absent sources, but draw only available plots.
    function availablePlots() {
      return new Map([[PRICE, market?.label || "Primary price"],
        ...entries.filter(entry => entry.index !== -1 && entry.priceUnit && entry.unit !== market?.unit)
          .map(entry => [currencyPlot(entry.unit), entry.unit + " price"]),
        ...entries.filter((entry) => entry.index !== -1).map((entry) => ["series:" + entry.key, entry.label]),
        ...plots.map(({id, name}) => [id, name])]);
    }
    function placement(entry, available) {
      const saved = assignments.get(entry.key);
      return saved && available.has(saved.plot) ? saved : {plot: automatic(entry), side: "left"};
    }
    function assign(entry, plot, side) {
      if (plot === automatic(entry) && side === "left") assignments.delete(entry.key);
      else assignments.set(entry.key, {plot, side});
    }
    function publish() {
      onChange({axisLayout: {plots: plots.map(({id, name}) => ({id, name})),
        assignments: Object.fromEntries([...assignments].map(([key, {plot, side}]) => [key, {plot, side}]))}});
      refresh();
    }
    function groups() {
      const available = availablePlots();
      const byPlot = new Map();
      for (const entry of entries) {
        if (!entry.visible) continue;
        const {plot, side} = placement(entry, available);
        if (!byPlot.has(plot)) byPlot.set(plot, []);
        byPlot.get(plot).push({index: entry.index, side});
      }
      return [...available].filter(([id]) => byPlot.has(id))
        .map(([id, label]) => ({id, label, series: byPlot.get(id)}));
    }
    function editPlot() {
      const current = plots.find(({id}) => id === manage.value);
      nameInput.value = current?.name || "";
      nameInput.placeholder = current ? "Plot name" : "New plot name";
      nameInput.setAttribute("aria-label", nameInput.placeholder);
      nameInput.setCustomValidity("");
      add.textContent = current ? "Rename plot" : "Add plot";
      remove.hidden = !current;
    }
    function syncPlotChoices() {
      const signature = JSON.stringify(plots);
      if (plotChoices === signature) return;
      plotChoices = signature;
      const editing = manage.value;
      manage.replaceChildren(new Option("New plot", ""));
      for (const {id, name} of plots) manage.add(new Option(name, id));
      manage.hidden = !plots.length;
      if (editing) {
        manage.value = plots.some(({id}) => id === editing) ? editing : "";
        editPlot();
      }
    }

    function buildRows(available) {
      const active = document.activeElement;
      const focus = [...rows].find(([, controls]) =>
        [controls.show, controls.plot, controls.side].includes(active));
      const focusControl = focus && Object.keys(focus[1]).find((name) => focus[1][name] === active);
      body.replaceChildren();
      rows = new Map();
      for (const entry of entries) {
        const row = body.insertRow();
        const description = element("label", "", "qa-axes-series");
        const show = element("input");
        show.type = "checkbox";
        const dot = element("span", "", "qa-dot");
        const name = element("span", entry.label);
        description.title = entry.unit ? entry.label + " (" + entry.unit + ")" : entry.label;
        show.setAttribute("aria-label", "Show " + entry.label);
        description.append(show, dot, name);
        row.insertCell().append(description);
        const plot = element("select");
        plot.setAttribute("aria-label", "Plot for " + entry.label);
        for (const [id, label] of available) plot.add(new Option(label, id));
        row.insertCell().append(plot);
        const side = element("select");
        side.setAttribute("aria-label", "Y-axis for " + entry.label);
        side.add(new Option("Left", "left"));
        side.add(new Option("Right", "right"));
        row.insertCell().append(side);

        show.addEventListener("change", () => onChange({visibleChanges: {[entry.key]: show.checked}}));
        const changePlacement = () => {
          assign(entry, plot.value, side.value);
          publish();
        };
        plot.addEventListener("change", changePlacement);
        side.addEventListener("change", changePlacement);
        rows.set(entry.key, {show, plot, side, dot});
      }
      if (focusControl) rows.get(focus[0])?.[focusControl]?.focus({preventScroll: true});
    }
    function refresh() {
      if (panel.hidden) return;
      syncPlotChoices();
      const available = availablePlots();
      const signature = JSON.stringify([[...available], entries.map(({key, label, unit}) => [key, label, unit])]);
      if (signature !== rowSignature) {
        buildRows(available);
        rowSignature = signature;
      }
      for (const entry of entries) {
        const row = rows.get(entry.key);
        const {plot, side} = placement(entry, available);
        row.show.checked = !!entry.visible;
        row.plot.value = plot;
        row.side.value = side;
        row.dot.style.backgroundColor = entry.tint || "";
      }
      overlay.disabled = entries.filter((entry) => entry.visible).length < 2;
      reset.disabled = !assignments.size && !plots.length;
    }
    toggle.addEventListener("click", () => {
      panel.hidden = !panel.hidden;
      toggle.setAttribute("aria-expanded", String(!panel.hidden));
      refresh();
    });
    panel.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !event.defaultPrevented) {
        panel.hidden = true;
        toggle.setAttribute("aria-expanded", "false");
        toggle.focus();
      }
    });
    overlay.addEventListener("click", () => {
      for (const entry of entries) if (entry.visible) assign(entry, PRICE, "left");
      publish();
    });
    reset.addEventListener("click", () => {
      assignments.clear();
      plots = [];
      publish();
    });
    nameInput.addEventListener("input", () => nameInput.setCustomValidity(""));
    manage.addEventListener("change", editPlot);
    addPlot.addEventListener("submit", (event) => {
      event.preventDefault();
      const name = nameInput.value.trim();
      const editing = manage.value;
      const duplicate = [...availablePlots()].some(([id, label]) =>
        id !== editing && label.toLowerCase() === name.toLowerCase());
      if (!name || duplicate) {
        nameInput.setCustomValidity(duplicate ? "Choose a distinct plot name." : "Enter a plot name.");
        nameInput.reportValidity();
        return;
      }
      if (editing) {
        const selected = plots.find(({id}) => id === editing);
        if (selected) selected.name = name;
        nameInput.value = name;
      } else {
        let n = 1;
        while (plots.some(({id}) => id === "plot:" + n)) n++;
        plots.push({id: "plot:" + n, name});
        nameInput.value = "";
      }
      publish();
    });
    remove.addEventListener("click", () => {
      const removed = manage.value;
      if (!removed) return;
      plots = plots.filter(({id}) => id !== removed);
      for (const [key, owner] of assignments) if (owner.plot === removed) assignments.delete(key);
      manage.value = "";
      editPlot();
      publish();
      (plots.length ? manage : nameInput).focus();
    });

    function setSeries(next) {
      entries = next;
      market = entries.find(entry => entry.index === -1);
      refresh();
    }
    function setSettings(settings) {
      const layout = settings?.axisLayout;
      const ids = new Set();
      plots = [];
      for (const item of Array.isArray(layout?.plots) ? layout.plots : []) {
        if (typeof item?.id !== "string" || !/^plot:[1-9]\d*$/.test(item.id) || ids.has(item.id)
            || typeof item.name !== "string" || !item.name.trim()) continue;
        ids.add(item.id);
        plots.push({id: item.id, name: item.name.trim().slice(0, 60)});
      }
      assignments = new Map();
      if (layout?.assignments && typeof layout.assignments === "object" && !Array.isArray(layout.assignments)) {
        for (const [key, value] of Object.entries(layout.assignments)) {
          const plot = value?.plot;
          if (typeof plot === "string" && (plot === PRICE || plot.startsWith("series:") || plot.startsWith("currency:") || ids.has(plot)))
            assignments.set(key, {plot, side: sideOf(value.side)});
        }
      }
      refresh();
    }
    function destroy() {
      toggle.remove();
      panel.remove();
      entries = [];
      rows.clear();
      assignments.clear();
    }
    return {toggle, panel, setSeries, setSettings, groups, refresh, destroy};
  }
  window.QuantChartAxes = {create};
})();
