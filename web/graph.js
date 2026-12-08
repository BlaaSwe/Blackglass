// Offline graph canvas. Edits are delivered as plain, serializable graph snapshots.
(() => {
  "use strict";
  const editors = new WeakMap();
  const NS = "http://www.w3.org/2000/svg";
  const clone = (value) => JSON.parse(JSON.stringify(value));
  const clamp = (n, low, high) => Math.min(high, Math.max(low, n));
  const names = (values) => values.map((v) => (typeof v === "string" ? v : v.name || v.label || v.key));
  const inputNames = (spec) => names(spec?.inputs || []);
  const numberOf = (value) => typeof value === "number" && Number.isFinite(value);
  const nodeWidth = 178, columnStep = 236, rowGap = 20;
  const nodeHeight = n => 56 + 23 * Math.max(1, n.inputs.length);
  const libraryOrder = ["Inputs", "Custom", "Filters", "Windows", "Time", "Math", "Logic", "Targets",
    "Research shapes", "Research decomposition", "Research sizing"];
  const byName = new Intl.Collator("en", {numeric: true, sensitivity: "base"});
  const groupRank = name => libraryOrder.includes(name) ? libraryOrder.indexOf(name) : libraryOrder.length;
  const operatorGroup = (spec, op = spec?.op) => spec?.group || (op?.startsWith("user.") ? "Custom" : "Operators");
  const future = (spec) =>
    /future|lookahead|target|label|forward|centered/i.test(
      (spec?.group || "") + " " + (spec?.name || spec?.op || ""),
    );

  const purposes = [
    {key:"entry", label:"Entry signals",
      ops:"gt and or where threshold ema rsi pct efficiency", custom:/\b(entry|breakout|breakdown|rebound|direction|cross(?:ing| over| under| above| below)?)\b/i},
    {key:"exit", label:"Exit conditions",
      ops:"gt and or where threshold corr ema rsi min max campaign", custom:/\b(exit|drawdown|cross(?:ing| over| under| above| below)?|prior range|anchor|stop|regime agreement)\b/i},
    {key:"stop", label:"Protective stops",
      ops:"min max mean std rolling_quantile study_input const scale add sub mul where sample_on_event", custom:/\b(stop|risk|atr|drawdown|true range|range high|range low|loss cap|volatility scale)\b/i},
    {key:"modifier", label:"Signal modifiers",
      ops:"and or where threshold scale add sub mul div abs pct shift sample_on_event latch_until_reset mean std zscore ema adjusted_rma exponential_accumulator rank efficiency corr",
      custom:/\b(gate|filter|scale|normalize|cap|tolerance|persist\w*|hold|align\w*|weight|size|agreement|confirm\w*|overlay)\b/i},
    {key:"research", label:"Research targets",
      ops:"triple_barrier tri gauss shift", custom:/\b(target|forward|outcome|lookahead|centered)\b/i},
  ].map(purpose => ({...purpose, ops:new Set(purpose.ops.split(" "))}));
  const suits = (spec, purpose) => purpose.ops.has(spec.op) ||
    (spec.custom && purpose.custom.test(spec.name || ""));
  const strategyRuleRoles = ["entry", "exit"];

  function element(tag, cls, parent, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined) el.textContent = text;
    parent?.append(el);
    return el;
  }
  function button(parent, cls, text, action, title) {
    const b = element("button", cls, parent, text);
    b.type = "button";
    if (title) {
      b.title = title;
      b.setAttribute("aria-label", title);
    }
    if (action) b.addEventListener("click", action);
    return b;
  }
  function field(parent, text, control) {
    const label = element("label", "qe-field", parent);
    control.setAttribute("aria-label", text);
    label.append(document.createTextNode(text), control);
    return control;
  }
  function textField(value, change) {
    const input = element("input");
    input.type = "text";
    input.value = value ?? "";
    input.addEventListener("change", () => change(input.value));
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") input.blur();
    });
    return input;
  }
  function numericField(value, change, spec = {}) {
    const input = element("input");
    input.type = "number";
    input.value = value ?? "";
    for (const key of ["min", "max", "step"]) if (spec[key] !== undefined) input[key] = spec[key];
    if (!spec.step) input.step = "any";
    input.addEventListener("change", () => {
      if (!Number.isFinite(input.valueAsNumber) || !input.checkValidity()) {
        input.reportValidity();
        return;
      }
      change(input.valueAsNumber);
    });
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") input.blur();
    });
    return input;
  }
  function svgEl(tag, attrs, parent) {
    const n = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    parent.append(n);
    return n;
  }

  // Follow output and input order within each connected branch. Each column has its
  // own row heights so a multi-input node can never overlap the following node.
  function graphPositions(graph) {
    const nodes = new Map(graph.nodes.map(n => [n.id, n]));
    const inputs = new Map(graph.nodes.map(n => [n.id, n.inputs.filter(id => nodes.has(id))]));
    const consumers = new Map(graph.nodes.map(n => [n.id, []]));
    for (const [id, sources] of inputs) for (const source of sources) consumers.get(source).push(id);
    const roots = [...new Set([...graph.outputs.map(o => o.node),
      ...graph.nodes.filter(n => !consumers.get(n.id).length).map(n => n.id), ...nodes.keys()])];
    const positions = new Map();
    let top = 0;
    for (const root of roots) {
      if (!nodes.has(root) || positions.has(root)) continue;
      const component = new Set([root]);
      for (const id of component) {
        for (const adjacent of [...inputs.get(id), ...consumers.get(id)]) component.add(adjacent);
      }
      const depth = new Map(), columns = [];
      function visit(id) {
        if (depth.has(id)) return depth.get(id);
        depth.set(id, 0); // Cyclic drafts must still open for repair.
        const level = Math.max(0, ...inputs.get(id).map(source => visit(source) + 1));
        depth.set(id, level);
        (columns[level] ||= []).push(id);
        return level;
      }
      for (const id of roots) if (component.has(id)) visit(id);
      const heights = columns.map(column => column.reduce((h, id) => h + nodeHeight(nodes.get(id)) + rowGap, -rowGap));
      const height = Math.max(...heights.filter(numberOf));
      columns.forEach((column, level) => {
        let y = top + Math.round((height - heights[level]) / 2);
        for (const id of column) {
          positions.set(id, {x: columnStep * level, y});
          y += nodeHeight(nodes.get(id)) + rowGap;
        }
      });
      top += height + rowGap * 2;
    }
    return positions;
  }

  function freePosition(node, x, y, placed, keepY = false) {
    // Keep an authored coordinate on partial imports. Only move the other coordinate.
    for (let i = 0; i < placed.length; i++) {
      const hit = placed.find(n => x < n.x + nodeWidth + rowGap && x + nodeWidth + rowGap > n.x &&
        y < n.y + nodeHeight(n) + rowGap && y + nodeHeight(node) + rowGap > n.y);
      if (!hit) break;
      if (keepY) x = hit.x + columnStep;
      else y = hit.y + nodeHeight(hit) + rowGap;
    }
    return {x, y};
  }

  function mount(host, options) {
    editors.get(host)?.destroy();
    host.classList.add("qe-host");
    let catalog = Array.isArray(options.catalog) ? options.catalog : [];
    const specs = new Map();
    function indexSpecs() {
      specs.clear();
      for (const spec of catalog) specs.set(spec.op, spec);
      for (const [op, definition] of Object.entries(graph?.custom_nodes || {})) {
        const match = /^user\.(.+)\.v(\d+)$/.exec(op);
        if (match && definition && typeof definition === "object") {
          specs.set(op, {
            ...specs.get(op),
            ...definition,
            op,
            id: match[1],
            revision: Number(match[2]),
            group: "Custom",
            custom: true,
            definition,
          });
        }
      }
    }
    let graph,
      selected,
      tab = "node",
      drawer = "",
      pending = null,
      gesture = null,
      nextId = 0;
    let zoom = 1,
      tx = 20,
      ty = 20,
      fitFrame = 0,
      dead = false,
      autoFit = true;
    const bindings = new Map(),
      controller = new AbortController();
    const root = element("section", "qe");
    host.replaceChildren(root);
    root.setAttribute("aria-label", "Signal graph editor");
    const tools = element("div", "qe-tools", root);
    const graphName = textField("", (v) => {
      graph.name = v.trim() || "Untitled graph";
      graphName.value = graph.name;
      emit();
    });
    graphName.className = "qe-name";
    graphName.setAttribute("aria-label", "Graph name");
    tools.append(graphName);
    const count = element("span", "qe-count", tools);
    const libraryBtn = button(
      tools,
      "qe-mobile",
      "Nodes",
      () => toggleDrawer("library"),
      "Toggle node library",
    );
    const inspectorBtn = button(
      tools,
      "qe-mobile",
      "Inspect",
      () => toggleDrawer("inspector"),
      "Toggle inspector",
    );
    button(tools, "qe-control", "−", () => zoomBy(1 / 1.2), "Zoom out");
    const zoomLabel = element("span", "qe-zoom", tools);
    button(tools, "qe-control", "+", () => zoomBy(1.2), "Zoom in");
    button(tools, "qe-control", "Fit", () => fit(), "Fit graph to canvas");
    const arrange = button(tools, "qe-control", "Arrange", () => {
      const positions = graphPositions(graph);
      if (graph.nodes.some(n => n.x !== positions.get(n.id).x || n.y !== positions.get(n.id).y)) {
        for (const n of graph.nodes) Object.assign(n, positions.get(n.id));
        refresh();
        emit();
      }
      fit();
    }, "Arrange nodes by dependency");

    const library = element("aside", "qe-library", root);
    element("h3", "qe-title", library, "Node library");
    const search = element("input", "qe-search", library);
    search.type = "search";
    search.placeholder = "Find an operation";
    search.setAttribute("aria-label", "Find an operation");
    const purpose = element("select", "qe-purpose", library);
    purpose.setAttribute("aria-label", "Node purpose");
    purpose.add(new Option("All purposes", "all"));
    for (const filter of purposes) purpose.add(new Option(filter.label, filter.key));
    const ruleShortcuts = element("div", "qe-rule-shortcuts", library);
    const operations = element("div", "qe-operations", library);
    const expandedGroups = new Map();
    const board = element("div", "qe-board", root);
    board.tabIndex = 0;
    board.setAttribute("aria-label", "Graph canvas. Arrow keys pan. Plus and minus zoom. F fits the graph.");
    const world = element("div", "qe-world", board);
    const wires = svgEl("svg", { class: "qe-wires", "aria-hidden": "true" }, world);
    const help = element("div", "qe-hint", board);
    help.setAttribute("role", "status");
    const inspector = element("aside", "qe-inspector", root);
    const quick = element("div", "qe-quick", root);
    const tabs = element("div", "qe-tabs", inspector);
    const nodeTab = button(tabs, "", "Node", () => {
      tab = "node";
      inspect();
    });
    const outTab = button(tabs, "", "Outputs", () => {
      tab = "outputs";
      inspect();
    });
    const attributes = element("div", "qe-attrs", inspector);
    const nodeById = (id) => graph.nodes.find((n) => n.id === id);
    const specFor = (n) => specs.get(n?.op);
    const nodeName = (n) =>
      n?.name ||
      graph?.outputs?.find((o) => o.node === n?.id)?.name ||
      specFor(n)?.name ||
      n?.op ||
      "Unknown";
    const nodeGroup = (n) => operatorGroup(specFor(n), n.op);
    function emit() {
      if (!dead && typeof options.onChange === "function") options.onChange(clone(graph));
    }
    function setHint(text, warning = false) {
      help.textContent = text || "";
      help.hidden = !text;
      help.classList.toggle("qe-warning", warning);
    }
    function toggleDrawer(which) {
      const contents = which === "library" ? library : inspector;
      if (contents.parentElement !== root) {
        contents.scrollIntoView({block: "nearest"});
        (which === "library" ? search : nodeTab).focus({preventScroll: true});
        return;
      }
      drawer = drawer === which ? "" : which;
      syncDrawer();
      if (drawer === "library") search.focus();
    }
    function syncDrawer() {
      root.dataset.drawer = drawer;
      libraryBtn.setAttribute("aria-pressed", String(drawer === "library"));
      inspectorBtn.setAttribute("aria-pressed", String(drawer === "inspector"));
    }
    function position() {
      world.style.transform = `translate(${tx}px,${ty}px) scale(${zoom})`;
      zoomLabel.textContent = Math.round(100 * zoom) + "%";
    }
    function graphPoint(clientX, clientY) {
      const b = board.getBoundingClientRect();
      return { x: (clientX - b.left - tx) / zoom, y: (clientY - b.top - ty) / zoom };
    }
    function zoomBy(factor, clientX, clientY) {
      autoFit = false;
      const b = board.getBoundingClientRect(),
        x = clientX ?? b.left + b.width / 2,
        y = clientY ?? b.top + b.height / 2;
      const anchor = graphPoint(x, y);
      zoom = clamp(zoom * factor, 0.12, 2.4);
      tx = x - b.left - anchor.x * zoom;
      ty = y - b.top - anchor.y * zoom;
      position();
    }
    function fit() {
      autoFit = true;
      if (!board.clientWidth || !board.clientHeight) return;
      if (!graph.nodes.length) {
        zoom = 1;
        tx = 25;
        ty = 35;
        position();
        return;
      }
      let x1 = Infinity,
        y1 = Infinity,
        x2 = -Infinity,
        y2 = -Infinity;
      for (const n of graph.nodes) {
        const view = bindings.get(n.id)?.view;
        x1 = Math.min(x1, n.x);
        y1 = Math.min(y1, n.y);
        x2 = Math.max(x2, n.x + (view?.offsetWidth || 178));
        y2 = Math.max(y2, n.y + (view?.offsetHeight || 74));
      }
      zoom = clamp(
        Math.min((board.clientWidth - 46) / (x2 - x1), (board.clientHeight - 64) / (y2 - y1)),
        0.12,
        1,
      );
      tx = (board.clientWidth - (x2 - x1) * zoom) / 2 - x1 * zoom;
      ty = (board.clientHeight - (y2 - y1) * zoom) / 2 - y1 * zoom;
      position();
    }
    function catalogList() {
      operations.replaceChildren();
      const terms = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean),
        filter = purposes.find(option => option.key === purpose.value),
        filtered = terms.length > 0 || !!filter,
        groups = new Map();
      const rules = typeof options.onBuildRule === "function" ? strategyRuleRoles
        .map(role => ({role, ...QuantOutputStyle.role(role)}))
        .filter(({role, label}) => (!filter || filter.key === role) &&
          terms.every(term => (label.toLowerCase() + "s strategy rules").includes(term))) : [];
      ruleShortcuts.hidden = !rules.length;
      ruleShortcuts.replaceChildren();
      if (rules.length) {
        element("h4", "qe-section", ruleShortcuts, "Strategy rules");
        for (const {role, label, color} of rules) {
          const item = button(ruleShortcuts, "qe-item", label, () => options.onBuildRule(role, selected), "Add " + label);
          item.style.setProperty("--qe-tone", color);
        }
      }
      const sorted = [...specs.values()].sort((a, b) => {
        return groupRank(a.group) - groupRank(b.group) || byName.compare(a.group || "", b.group || "") ||
          Number(b.op === "source") - Number(a.op === "source") ||
          (a.group === "Filters" ? Number(future(a)) - Number(future(b)) : 0) ||
          byName.compare(a.name || a.op, b.name || b.op) || byName.compare(a.op, b.op);
      });
      for (const s of sorted) {
        const pinned = s.latest === false && graph?.custom_nodes?.[s.op];
        if (s.latest === false && !pinned) continue;
        const group = operatorGroup(s);
        const uses = purposes.filter(option => suits(s, option));
        if (filter && !uses.includes(filter)) continue;
        const searchable = [s.name, s.op, group, s.description, ...uses.map(option => option.label)].join(" ").toLowerCase();
        if (!terms.every(term => searchable.includes(term))) continue;
        if (!groups.has(group)) {
          const d = element("details", "qe-group", operations);
          d.dataset.group = group;
          d.open = filtered || (expandedGroups.get(group) ?? ["Inputs", "Filters", "Windows"].includes(group));
          d.addEventListener("toggle", () => {
            if (!filtered && d.isConnected) expandedGroups.set(group, d.open);
          });
          element("summary", "", d, group);
          groups.set(group, d);
        }
        const name = (s.name || s.op) + (pinned ? " · v" + s.revision + " (in graph)" : "");
        const b = button(
          groups.get(group),
          "qe-item",
          name,
          () => add(s.op),
          "Add " + name,
        );
        if (s.description) b.title = s.description;
      }
      if (!groups.size && !rules.length) element("p", "qe-help", operations, "No matching operations.");
    }
    search.addEventListener("input", catalogList);
    purpose.addEventListener("change", catalogList);
    function uniqueId(op) {
      let id;
      do {
        id = String(op).replace(/[^a-zA-Z0-9_]/g, "_") + "_" + ++nextId;
      } while (nodeById(id));
      return id;
    }
    function placeNew(n) {
      const b = board.getBoundingClientRect(),
        at = graphPoint(b.left + b.width * 0.5, b.top + b.height * 0.48);
      const x = Math.round((at.x - nodeWidth / 2) / 10) * 10,
        y = Math.round((at.y - 35) / 10) * 10;
      return freePosition(n, x, y, graph.nodes);
    }
    function revealNode(n) {
      if (!board.clientWidth || !board.clientHeight) return;
      tx = clamp(tx, 10 - n.x * zoom,
        Math.max(10, board.clientWidth - 10 - nodeWidth * zoom) - n.x * zoom);
      ty = clamp(ty, 10 - n.y * zoom,
        Math.max(10, board.clientHeight - 10 - nodeHeight(n) * zoom) - n.y * zoom);
      position();
    }
    function add(op) {
      const spec = specs.get(op);
      if (!spec) return;
      const n = {
        id: uniqueId(op),
        op,
        inputs: inputNames(spec).map(() => null),
        params: Object.fromEntries((spec.params || []).map((p) => [p.key, p.default ?? null])),
      };
      Object.assign(n, placeNew(n));
      if (spec.custom && spec.definition) {
        graph.custom_nodes ||= {};
        graph.custom_nodes[op] = clone(spec.definition);
      }
      graph.nodes.push(n);
      selected = n.id;
      pending = null;
      tab = "node";
      drawer = "";
      syncDrawer();
      refresh();
      revealNode(n);
      emit();
      setHint("Added " + nodeName(n) + ". Select its node to edit.");
      return n.id;
    }
    function duplicate() {
      const orig = nodeById(selected);
      if (!orig) return;
      const n = clone(orig);
      n.id = uniqueId(orig.op);
      n.name = nodeName(orig) + " copy";
      Object.assign(n, freePosition(n, orig.x, orig.y + nodeHeight(orig) + rowGap, graph.nodes));
      graph.nodes.push(n);
      selected = n.id;
      tab = "node";
      refresh();
      revealNode(n);
      emit();
      setHint("Duplicated " + nodeName(orig) + ".");
    }
    function remove() {
      const n = nodeById(selected);
      if (!n) return;
      const index = graph.nodes.indexOf(n);
      graph.nodes.splice(index, 1);
      for (const other of graph.nodes) other.inputs = other.inputs.map((v) => (v === n.id ? null : v));
      graph.outputs = graph.outputs.filter((o) => o.node !== n.id);
      selected = graph.nodes[Math.min(index, graph.nodes.length - 1)]?.id ?? null;
      pending = null;
      refresh();
      emit();
      setHint("Removed " + nodeName(n) + ".");
    }
    function dependsOn(source, id) {
      const todo = [source],
        seen = new Set();
      while (todo.length) {
        const v = todo.pop();
        if (v === id) return true;
        if (seen.has(v)) continue;
        seen.add(v);
        for (const input of nodeById(v)?.inputs || []) if (input != null) todo.push(input);
      }
      return false;
    }
    function allowed(source, destination, slot) {
      const from = nodeById(source),
        to = nodeById(destination);
      if (!from || !to) return false;
      const input = specFor(to)?.inputs?.[slot];
      if (!input || dependsOn(source, destination)) return false;
      const expected = typeof input === "object" ? input.type : null;
      const produced = specFor(from)?.outputType;
      return !expected || !produced || expected === produced || expected === "any" || produced === "any";
    }
    function connect(a, b) {
      const output = a.output ? a : b,
        input = a.output ? b : a;
      if (a.output === b.output || !allowed(output.id, input.id, input.slot)) {
        setHint("Choose a compatible input on a different node without a feedback loop.", true);
        return;
      }
      nodeById(input.id).inputs[input.slot] = output.id;
      pending = null;
      refresh();
      emit();
      setHint("Connected " + nodeName(nodeById(output.id)) + " to " + nodeName(nodeById(input.id)) + ".");
    }
    function samePort(a, b) {
      return !!a && !!b && a.id === b.id && a.output === b.output && a.slot === b.slot;
    }
    function pickPort(p) {
      if (samePort(pending, p)) {
        pending = null;
        setHint();
        ports();
        return;
      }
      if (pending && pending.output !== p.output) {
        connect(pending, p);
        return;
      }
      pending = p;
      setHint(
        p.output
          ? "Select an input port to connect. Escape cancels."
          : "Select a source output port. Escape cancels.",
      );
      ports();
    }
    function portButton(parent, n, slot, output, label) {
      const p = { id: n.id, slot, output };
      const b = button(parent, "qe-port " + (output ? "qe-out" : "qe-in"), "", () => {
        if (suppressClick) {
          suppressClick = false;
          return;
        }
        pickPort(p);
      });
      b._qePort = p;
      const type = output ? specFor(n)?.outputType : specFor(n)?.inputs?.[slot]?.type;
      const desc =
        nodeName(n) + " · " + (output ? "output " : "input ") + label + " · " + (type || "numeric series");
      b.title = desc;
      b.setAttribute("aria-label", desc);
      const dot = element("i", "", b);
      dot.setAttribute("aria-hidden", "true");
      element("span", "", b, label);
      return b;
    }
    function renderNode(n) {
      const spec = specFor(n);
      const view = element("article", "qe-node", world);
      view.dataset.id = n.id;
      view.dataset.group = nodeGroup(n);
      view.style.transform = `translate(${n.x}px,${n.y}px)`;
      view.dataset.active = String(n.id === selected);
      const header = button(view, "qe-nodehead", "", () => {
        if (suppressClick) {
          suppressClick = false;
          return;
        }
        choose(n.id, true);
      });
      header._qeNode = n.id;
      header.setAttribute("aria-label", "Inspect " + nodeName(n));
      const output = graph.outputs.find(o => o.node === n.id);
      const details = [view.dataset.group];
      if (n.op === "source") details.push(n.params.field);
      else if (n.op === "shift") details.push((n.params.bars > 0 ? "+" : "") + n.params.bars + " bars");
      else if (n.params.window != null) details.push(n.params.window + " bars");
      else if (n.params.radius != null) details.push("R " + n.params.radius);
      if (output) details.push(QuantOutputStyle.role(output.role)?.label ?? "Output");
      const subtitle = details.filter(Boolean).join(" · ");
      element("small", "", header, subtitle).title = subtitle;
      element("strong", "", header, nodeName(n)).title = nodeName(n);
      const sockets = element("div", "qe-sockets", view),
        ins = inputNames(spec);
      const inPorts = ins.map((label, j) => portButton(sockets, n, j, false, label));
      if (!ins.length) sockets.style.minHeight = "32px";
      const out = portButton(sockets, n, -1, true, spec?.outputName || "series");
      bindings.set(n.id, { view, header, inPorts, out });
    }
    function socketPoint(port) {
      const view = bindings.get(port.id);
      if (!view) return null;
      const el = port.output ? view.out : view.inPorts[port.slot];
      if (!el) return null;
      const rect = el.firstChild.getBoundingClientRect();
      return graphPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
    }
    function curve(a, b) {
      const bend = clamp(Math.abs(b.x - a.x) * 0.5, 35, 135);
      return `M${a.x},${a.y} C${a.x + bend},${a.y} ${b.x - bend},${b.y} ${b.x},${b.y}`;
    }
    function wiresOnly() {
      const paths = document.createDocumentFragment();
      for (const n of graph.nodes)
        n.inputs.forEach((source, slot) => {
          if (source == null) return;
          const a = socketPoint({ id: source, output: true }),
            b = socketPoint({ id: n.id, output: false, slot });
          if (!a || !b) return;
          svgEl(
            "path",
            { class: "qe-wire", "data-group": nodeGroup(n), d: curve(a, b) },
            paths,
          );
        });
      if (gesture?.kind === "port" && gesture.moved) {
        const a = socketPoint(gesture.port),
          b = graphPoint(gesture.clientX, gesture.clientY);
        if (a)
          svgEl("path", { class: "qe-preview", d: gesture.port.output ? curve(a, b) : curve(b, a) }, paths);
      }
      wires.replaceChildren(paths);
    }
    function ports() {
      for (const n of graph.nodes) {
        const view = bindings.get(n.id);
        if (!view) continue;
        for (const b of [view.out, ...view.inPorts]) {
          b.dataset.pending = String(samePort(pending, b._qePort));
          if (!b._qePort.output) b.dataset.connected = String(n.inputs[b._qePort.slot] != null);
        }
      }
      wiresOnly();
    }
    function choose(id, mobileInspect = false) {
      selected = id;
      tab = "node";
      if (mobileInspect && inspector.parentElement === root && inspectorBtn.getClientRects().length) {
        drawer = "inspector";
        syncDrawer();
      }
      for (const [key, view] of bindings) view.view.dataset.active = String(key === id);
      inspect();
    }
    function focusNode(id) {
      const n = nodeById(id);
      if (!n) return false;
      choose(id, true);
      autoFit = false;
      cancelAnimationFrame(fitFrame);
      fitFrame = requestAnimationFrame(() => {
        if (dead || selected !== id) return;
        const view = bindings.get(id)?.view;
        if (view && board.clientWidth && board.clientHeight) {
          const overlay = inspector.parentElement === root && drawer === "inspector" &&
            inspectorBtn.getClientRects().length ? inspector.offsetWidth : 0;
          tx = (board.clientWidth - overlay) / 2 - (n.x + view.offsetWidth / 2) * zoom;
          ty = board.clientHeight / 2 - (n.y + view.offsetHeight / 2) * zoom;
          position();
        }
        inspector.scrollIntoView({block: "nearest"});
        (attributes.querySelector("input[type=number]") || attributes.querySelector("select, input, textarea")
          || nodeTab).focus({preventScroll: true});
      });
      return true;
    }
    function showPurpose(key) {
      purpose.value = purposes.some(item => item.key === key) ? key : "all";
      search.value = "";
      if (library.parentElement === root) {
        drawer = "library";
        syncDrawer();
      }
      catalogList();
      library.scrollIntoView({block:"nearest"});
      purpose.focus({preventScroll:true});
    }
    function selectField(parent, label, choices, value, change) {
      const sel = element("select");
      for (const [id, title] of choices) sel.add(new Option(title, String(id)));
      sel.value = value == null ? "" : String(value);
      sel.addEventListener("change", () => change(sel.value));
      return field(parent, label, sel);
    }
    function graphSelect(parent, label, value, filter, change, blank) {
      const choices = blank ? [["", blank]] : [];
      const candidates = graph.nodes.filter(filter).sort((a, b) => a.x - b.x || a.y - b.y || byName.compare(nodeName(a), nodeName(b)));
      for (const n of candidates) choices.push([n.id, nodeName(n) + " · " + n.id]);
      return selectField(parent, label, choices, value, change);
    }
    function outputName(base) {
      const busy = new Set(graph.outputs.map((o) => o.name));
      let s = base,
        i = 2;
      while (busy.has(s)) s = base + " " + i++;
      return s;
    }
    function addOutput(id) {
      const n = nodeById(id);
      if (!n) return;
      const def = specFor(n);
      graph.outputs.push({
        node: n.id,
        name: outputName(nodeName(n)),
        band: def?.band ?? 0.1,
        ...(def?.unit ? { unit: def.unit } : {}),
      });
      tab = "outputs";
      refresh();
      emit();
    }
    function inspectOutputs() {
      if (!graph.outputs.length)
        element("p", "qe-help", attributes, "Choose a node to expose its series on the chart and in Backtest.");
      graph.outputs.forEach((o, j) => {
        const box = element("div", "qe-output", attributes);
        graphSelect(
          box,
          "Output source",
          o.node,
          () => true,
          (id) => {
            o.node = id;
            refresh();
            emit();
          },
        );
        field(
          box,
          "Output name",
          textField(o.name, (v) => {
            o.name = v.trim() || specFor(nodeById(o.node))?.name || o.node;
            refresh();
            emit();
          }),
        );
        const roleChoices = [["", "Automatic"], ...Object.entries(QuantOutputStyle.roles).map(([key, {label}]) => [key, label])];
        selectField(box, "Output role", roleChoices, o.role, value => {
          if (value) o.role = value;
          else delete o.role;
          refresh();
          emit();
        });
        const colorGroup = element("div", "qe-output-color", box);
        const swatch = element("input");
        swatch.type = "color";
        swatch.value = QuantOutputStyle.color(o) || "#91b5d3";
        field(colorGroup, "Series color", swatch);
        const automatic = button(colorGroup, "", "Reset color", () => {
          delete o.color;
          refresh();
          emit();
        });
        automatic.disabled = !o.color;
        swatch.addEventListener("change", () => {
          o.color = swatch.value;
          automatic.disabled = false;
          emit();
        });
        field(
          box,
          "Unit",
          textField(o.unit || "", (v) => {
            o.unit = v.trim();
            inspect();
            emit();
          }),
        );
        field(
          box,
          "Flat band (±" + (o.unit ? " " + o.unit : "") + ")",
          numericField(
            o.band,
            (v) => {
              o.band = v;
              emit();
            },
            { min: 0, step: "any" },
          ),
        );
        button(box, "qe-delete-output", "Remove output", () => {
          graph.outputs.splice(j, 1);
          refresh();
          emit();
        });
      });
      if (graph.nodes.length) {
        const add = graphSelect(
          attributes,
          "Add output from",
          selected || graph.nodes[0].id,
          () => true,
          () => {},
        );
        button(attributes, "", "Add output", () => addOutput(add.value));
      }
    }
    function inspect() {
      quick.replaceChildren();
      const picked = nodeById(selected);
      if (picked) {
        const rename = textField(nodeName(picked), (value) => {
          picked.name = value.trim() || specFor(picked)?.name || picked.op;
          refresh();
          emit();
        });
        rename.className = "qe-quick-name";
        rename.setAttribute("aria-label", "Rename selected node");
        rename.title = "Edit selected node name";
        quick.append(rename);
        const param = (specFor(picked)?.params || []).find(
          (p) => typeof (picked.params[p.key] ?? p.default) === "number",
        );
        if (param) {
          const label = element("label", "", quick, param.label || param.key);
          const input = numericField(
            picked.params[param.key] ?? param.default,
            (value) => {
              picked.params[param.key] = value;
              refresh();
              emit();
            },
            param,
          );
          input.setAttribute("aria-label", "Quick edit " + (param.label || param.key));
          label.append(input);
        }
        const output = graph.outputs.find((o) => o.node === picked.id);
        if (output && !["usdt", "price", "binary"].includes(String(output.unit || "").toLowerCase())) {
          const label = element("label", "", quick, "Band ±");
          const input = numericField(
            output.band ?? 0,
            (value) => {
              output.band = value;
              refresh();
              emit();
            },
            { min: 0, step: "any" },
          );
          input.setAttribute("aria-label", "Quick edit output neutral band");
          label.append(input);
        }
        button(quick, "", "Edit node", () => {
          choose(picked.id, true);
          attributes.querySelector("input, select, button")?.focus({ preventScroll: true });
        });
      } else {
        element("span", "", quick, "Select a node to edit its settings.");
      }
      attributes.replaceChildren();
      nodeTab.setAttribute("aria-pressed", String(tab === "node"));
      outTab.setAttribute("aria-pressed", String(tab === "outputs"));
      outTab.textContent = "Outputs (" + graph.outputs.length + ")";
      if (tab === "outputs") {
        inspectOutputs();
        return;
      }
      const n = nodeById(selected);
      if (!n) {
        element("p", "qe-help", attributes, "Select a node or add one from the library.");
        return;
      }
      const spec = specFor(n);
      element("h3", "qe-title", attributes, spec?.name || n.op);
      if (spec?.custom || n.op.startsWith("user.")) {
        element("p", "qe-version", attributes, n.op);
        if (typeof options.onOpenCustom === "function")
          button(attributes, "", "Open definition", () => options.onOpenCustom(n.op, n.id));
      }
      if (spec?.description) element("p", "qe-help", attributes, spec.description);
      field(
        attributes,
        "Node name",
        textField(n.name || nodeName(n), (v) => {
          n.name = v.trim() || spec?.name || n.op;
          refresh();
          emit();
        }),
      );
      const ins = inputNames(spec);
      if (ins.length) element("h4", "qe-section", attributes, "Inputs");
      ins.forEach((label, j) => {
        graphSelect(
          attributes,
          label,
          n.inputs[j],
          (candidate) => allowed(candidate.id, n.id, j),
          (id) => {
            n.inputs[j] = id || null;
            pending = null;
            refresh();
            emit();
            setHint(id ? "Input connected." : "Input disconnected.");
          },
          "Disconnected",
        );
      });
      if (spec?.params?.length) element("h4", "qe-section", attributes, "Parameters");
      for (const p of spec?.params || []) {
        const value = n.params[p.key] ?? p.default;
        const change = (v) => {
          n.params[p.key] = v;
          refresh();
          emit();
        };
        if (Array.isArray(p.choices)) {
          const vals = p.choices.map((c) =>
            typeof c === "object" ? [c.value ?? c.key, c.label ?? c.name ?? c.value] : [c, c],
          );
          selectField(attributes, p.label || p.key, vals, value, (v) =>
            change(vals.find((c) => String(c[0]) === v)?.[0] ?? v),
          );
        } else if (typeof value === "number" || p.min != null || p.max != null) {
          field(attributes, p.label || p.key, numericField(value, change, p));
        } else if (typeof value === "boolean") {
          selectField(
            attributes,
            p.label || p.key,
            [
              ["true", "True"],
              ["false", "False"],
            ],
            String(value),
            (v) => change(v === "true"),
          );
        } else field(attributes, p.label || p.key, textField(value, change));
      }
      const actions = element("div", "qe-actions", attributes);
      button(actions, "", "Use as output", () => addOutput(n.id));
      button(actions, "", "Duplicate", duplicate);
      button(actions, "qe-danger", "Delete node", remove);
    }
    function refresh() {
      arrange.disabled = graph.nodes.length === 0;
      for (const { view } of bindings.values()) view.remove();
      bindings.clear();
      for (const n of graph.nodes) renderNode(n);
      count.textContent =
        graph.nodes.length +
        " nodes · " +
        graph.nodes.reduce((sum, n) => sum + n.inputs.filter((v) => v != null).length, 0) +
        " links";
      graphName.value = graph.name || "";
      inspect();
      ports();
      if (!graph.nodes.length) setHint("Add an operation from the node library.");
    }

    let suppressClick = false;
    board.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 && e.button !== 1) return;
      const b = e.target.closest("button"),
        p = b?._qePort,
        id = b?._qeNode;
      if (e.button === 0 && p) gesture = { kind: "port", port: p };
      else if (e.button === 0 && id) {
        const n = nodeById(id);
        gesture = { kind: "node", id, x: n.x, y: n.y };
      } else {
        gesture = { kind: "pan", x: tx, y: ty };
        board.focus({ preventScroll: true });
      }
      Object.assign(gesture, { pid: e.pointerId, x0: e.clientX, y0: e.clientY, moved: false });
    });
    window.addEventListener(
      "pointermove",
      (e) => {
        if (!gesture || gesture.pid !== e.pointerId) return;
        const g = gesture,
          dx = e.clientX - g.x0,
          dy = e.clientY - g.y0;
        if (!g.moved && Math.abs(dx) + Math.abs(dy) < 5) return;
        if (!g.moved) {
          g.moved = true;
          if (g.kind === "node") choose(g.id);
          if (g.kind === "pan") board.classList.add("qe-grab");
        }
        if (g.kind === "pan") {
          autoFit = false;
          tx = g.x + dx;
          ty = g.y + dy;
          position();
        }
        if (g.kind === "node") {
          const n = nodeById(g.id);
          n.x = Math.round(g.x + dx / zoom);
          n.y = Math.round(g.y + dy / zoom);
          bindings.get(n.id).view.style.transform = `translate(${n.x}px,${n.y}px)`;
          wiresOnly();
        }
        if (g.kind === "port") {
          g.clientX = e.clientX;
          g.clientY = e.clientY;
          wiresOnly();
        }
        if (e.cancelable) e.preventDefault();
      },
      { signal: controller.signal, passive: false },
    );
    function endGesture(e) {
      if (!gesture || gesture.pid !== e.pointerId) return;
      const g = gesture;
      gesture = null;
      board.classList.remove("qe-grab");
      if (!g.moved) return;
      suppressClick = true;
      setTimeout(() => {
        suppressClick = false;
      }, 0);
      if (g.kind === "node") emit();
      if (g.kind === "port") {
        const target = document.elementFromPoint(e.clientX, e.clientY)?.closest("button")?._qePort;
        if (e.type === "pointerup" && target && target.output !== g.port.output) connect(g.port, target);
        else {
          pending = null;
          ports();
        }
      }
    }
    window.addEventListener("pointerup", endGesture, { signal: controller.signal });
    window.addEventListener("pointercancel", endGesture, { signal: controller.signal });
    board.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        if (e.ctrlKey || e.metaKey)
          zoomBy(Math.exp(clamp(-e.deltaY * 0.01, -0.5, 0.5)), e.clientX, e.clientY);
        else {
          autoFit = false;
          tx -= e.shiftKey ? e.deltaY : e.deltaX;
          ty -= e.shiftKey ? 0 : e.deltaY;
          position();
        }
      },
      { passive: false },
    );
    root.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        pending = null;
        gesture = null;
        drawer = "";
        syncDrawer();
        setHint();
        ports();
        return;
      }
      if (!board.contains(e.target) || e.altKey || e.ctrlKey || e.metaKey) return;
      const key = e.key,
        id = e.target._qeNode;
      if (
        ![
          "ArrowLeft",
          "ArrowRight",
          "ArrowUp",
          "ArrowDown",
          "Delete",
          "Backspace",
          "+",
          "=",
          "-",
          "f",
          "F",
        ].includes(key)
      )
        return;
      e.preventDefault();
      if (key === "f" || key === "F") {
        fit();
        return;
      }
      if (key === "+" || key === "=" || key === "-") {
        zoomBy(key === "-" ? 1 / 1.2 : 1.2);
        return;
      }
      if (key === "Delete" || key === "Backspace") {
        if (id) {
          selected = id;
          remove();
          board.focus();
        }
        return;
      }
      const delta = e.shiftKey ? 50 : 15,
        dx = key === "ArrowRight" ? delta : key === "ArrowLeft" ? -delta : 0,
        dy = key === "ArrowDown" ? delta : key === "ArrowUp" ? -delta : 0;
      if (id) {
        const n = nodeById(id);
        n.x += dx;
        n.y += dy;
        refresh();
        bindings.get(id).header.focus({ preventScroll: true });
        emit();
      } else {
        autoFit = false;
        tx += dx;
        ty += dy;
        position();
      }
    });
    function setGraph(value) {
      const prev = graph;
      graph = clone(value || { version: 1, name: "Untitled graph", nodes: [], outputs: [] });
      indexSpecs();
      graph.nodes = graph.nodes || [];
      graph.outputs = graph.outputs || [];
      graph.version = graph.version ?? 1;
      const byId = new Map(graph.nodes.map((n) => [n.id, n]));
      for (const n of graph.nodes) {
        n.inputs = Array.isArray(n.inputs) ? n.inputs : [];
        n.params = n.params || {};
        while (n.inputs.length < inputNames(specFor(n)).length) n.inputs.push(null);
      }
      const placed = graph.nodes.filter(n => numberOf(n.x) && numberOf(n.y));
      if (placed.length < graph.nodes.length) {
        const positions = graphPositions(graph);
        for (const n of graph.nodes) {
          if (numberOf(n.x) && numberOf(n.y)) continue;
          const at = positions.get(n.id);
          Object.assign(n, freePosition(n, numberOf(n.x) ? n.x : at.x, numberOf(n.y) ? n.y : at.y, placed, numberOf(n.y)));
          placed.push(n);
        }
      }
      const shared = prev?.nodes.some((n) => byId.has(n.id));
      if (!byId.has(selected)) selected = graph.outputs[0]?.node ?? graph.nodes[0]?.id ?? null;
      pending = null;
      gesture = null;
      setHint();
      refresh();
      catalogList();
      if (!shared) {
        fit();
        cancelAnimationFrame(fitFrame);
        fitFrame = requestAnimationFrame(() => {
          if (!dead) fit();
        });
      }
    }
    const resize = new ResizeObserver(() => {
      if (!dead && board.clientWidth) {
        if (autoFit) fit();
        wiresOnly();
      }
    });
    resize.observe(board);
    function destroy() {
      dead = true;
      resize.disconnect();
      controller.abort();
      cancelAnimationFrame(fitFrame);
      root.remove();
      host.classList.remove("qe-host");
    }
    catalogList();
    syncDrawer();
    position();
    setGraph(options.graph);
    function setCatalog(next) {
      catalog = Array.isArray(next) ? next : [];
      indexSpecs();
      catalogList();
      refresh();
    }
    function dock(which, host) {
      const contents = which === "library" ? library : inspector;
      const shell = element("div", "qe qe-dock", host);
      shell.append(contents);
      root.classList.add("qe-docked-" + which);
      if (drawer === which) { drawer = ""; syncDrawer(); }
      return { destroy() {
        root.append(contents);
        root.classList.remove("qe-docked-" + which);
        shell.remove();
      }};
    }
    const api = { setGraph, setCatalog, addNode: add, focusNode, showPurpose, getGraph: () => clone(graph), fit, destroy, dock };
    editors.set(host, api);
    return api;
  }
  window.GraphEditor = { mount };
})();
