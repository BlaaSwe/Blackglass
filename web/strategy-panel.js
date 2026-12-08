"use strict";

(() => {
  const slots = [
    {key: "entry", name: "Entry signal", short: "Entry", help: "Direction used to open a position."},
    {key: "exit", name: "Exit condition", short: "Exit", help: "+1 requests an exit after bar close."},
    {key: "initial_stop", name: "Initial stop", short: "Initial stop", help: "Distance from the entry fill."},
    {key: "trail_stop", name: "Trailing stop", short: "Trailing stop", help: "Price level or distance from the running extreme."},
  ];
  const graphStops = new Set(["btc-5m-noise-v1", "btc-5m-clock-v1"]);
  const conditionRecipes = new Set(["signal-threshold", "series-threshold"]);
  const count = new Intl.NumberFormat("en-US");

  function element(tag, className = "", text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function button(text, label) {
    const node = element("button", "", text);
    node.type = "button";
    if (label) node.setAttribute("aria-label", label);
    return node;
  }

  function fieldControl(field, prior) {
    const label = element("label", "", field.label);
    const input = element(field.choices ? "select" : "input");
    input.name = field.name;
    input.required = true;
    const value = prior ?? field.value;
    if (field.choices) {
      input.replaceChildren(...field.choices.map(({value, label}) => new Option(label, value)));
      if (field.choices.some(option => String(option.value) === String(value))) {
        input.value = value;
      } else {
        input.prepend(new Option(field.choices.length ? "Choose a series" : "Add a graph node first", ""));
        input.value = "";
      }
    } else {
      input.type = "number";
      for (const attribute of ["min", "max", "step"])
        if (field[attribute] !== undefined) input[attribute] = field[attribute];
      input.value = value ?? "";
    }
    label.append(input);
    return label;
  }

  function choiceControl(name, label, options, value) {
    return fieldControl({name, label, choices:options.map(([value, label]) => ({value, label}))}, value);
  }

  function showField(field, visible) {
    field.hidden = !visible;
    field.control.disabled = !visible;
  }

  function branch(id, nodes) {
    const seen = new Set();
    const result = [];
    function visit(key) {
      if (seen.has(key) || !nodes.has(key)) return;
      seen.add(key);
      const node = nodes.get(key);
      result.push(node);
      for (const input of node.inputs ?? []) visit(input);
    }
    visit(id);
    return result;
  }

  function fingerprint(graph, output, nodes) {
    const dependencies = branch(output.node, nodes).map(({id, op, inputs, params}) =>
      [id, op, inputs ?? [], params ?? {}, graph.custom_nodes?.[op]]);
    return JSON.stringify(
      [graph.dataset_id, graph.market_window?.revision, graph.market_bindings, output.band ?? 0, dependencies],
      (_key, value) => value && typeof value === "object" && !Array.isArray(value)
        ? Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]])) : value,
    );
  }

  function mount(host, {getGraph, assign, focusNode, addRule, backtest, browseNodes, suggestedRules, assignSuggested, operatorName}) {
    const root = element("div", "strategy-workflow");
    const intro = element("div", "strategy-intro");
    const introText = element("p", "", "Choose an entry, then add an exit or stop.");
    const useExisting = button("Use existing rules");
    intro.append(introText, useExisting);
    const rules = element("div", "strategy-rules");
    const profile = element("p", "strategy-profile");
    const footer = element("div", "strategy-footer");
    const launch = button("Backtest this setup");
    const status = element("p", "strategy-status");
    status.setAttribute("role", "status");
    footer.append(profile, launch);
    root.append(intro, rules, footer, status);
    host.replaceChildren(root);
    launch.onclick = async () => {
      try { await backtest(); }
      catch (error) { status.textContent = error.message; }
    };

    let graph, preview, nodes, outputs, optionSignature;
    let suggestions = [];
    useExisting.onclick = () => {
      try {
        assignSuggested(suggestions);
        status.textContent = "Existing rules assigned. Save to keep the assignments.";
        rows[0].select.focus();
      } catch (error) { status.textContent = error.message; }
    };
    let activeRecipe = null;
    const recipeForm = element("form", "strategy-recipe");
    const recipeLabel = element("label", "strategy-recipe-picker", "Recipe");
    const recipeSelect = element("select");
    const fields = element("div", "strategy-fields");
    const advanced = element("details", "strategy-advanced");
    const advancedSummary = element("summary", "", "Advanced conditions");
    const advancedControls = element("div", "strategy-fields");
    const extraFields = element("div", "strategy-extra-fields");
    const more = button("Add condition");
    advanced.append(advancedSummary, advancedControls, extraFields, more);
    let readConditions = null;
    const description = element("p", "strategy-recipe-description");
    const submit = element("button", "primary", "Add rule");
    submit.type = "submit";
    const recipeError = element("p", "strategy-recipe-error");
    recipeError.setAttribute("role", "status");
    recipeLabel.append(recipeSelect);
    recipeForm.append(recipeLabel, description, fields, advanced, submit, recipeError);

    function nodeName(id) {
      const node = nodes.get(id);
      return outputs.get(id)?.name || node?.name || operatorName?.(node?.op) || id;
    }

    function formSettings() {
      const settings = Object.fromEntries([...fields.querySelectorAll("input, select")]
        .filter(control => !control.disabled).map(control => [control.name, control.value]));
      return {...settings, ...readConditions?.()};
    }

    function configureConditions(recipe, previous, expanded) {
      advancedControls.replaceChildren();
      extraFields.replaceChildren();
      more.onclick = null;
      advanced.hidden = !conditionRecipes.has(recipe?.id);
      advanced.open = !advanced.hidden && expanded;
      readConditions = null;
      if (advanced.hidden) return;

      const series = recipe.fields.find(field => field.name === "series");
      const direction = recipe.fields.find(field => field.name === "direction");
      const level = recipe.fields.find(field => field.name === "level");
      const firstLevel = fields.querySelector('[name="level"]').closest("label");
      const extras = [];
      const match = choiceControl("match", "Match", [["all", "All conditions (AND)"], ["any", "Any condition (OR)"]], previous.match ?? "all");
      const trigger = recipe.role === "entry" ? choiceControl("trigger", "Fire", [
        ["condition", "While condition is true"], ["crossing", "When condition first becomes true"],
      ], previous.trigger ?? "condition") : null;

      function refreshConditions() {
        showField(match, extras.length > 0);
        extras.forEach(({title}, index) => { title.textContent = "Condition " + (index + 2); });
        advancedSummary.textContent = extras.length ? "Advanced conditions · " + (extras.length + 1) + " total"
          : first.mode.value === "series" || trigger?.control.value === "crossing"
            ? "Advanced conditions · active" : "Advanced conditions";
      }

      function target(label, numeric, settings) {
        const type = choiceControl("target", label, [["level", "Fixed level"], ["series", "Graph series"]],
          Object.hasOwn(settings, "compare_series") ? "series" : "level");
        const comparison = fieldControl({...series, name:"compare_series", label:"Comparison series"},
          settings.compare_series ?? "");
        const toggleTarget = () => {
          const compareSeries = type.control.value === "series";
          showField(numeric, !compareSeries);
          showField(comparison, compareSeries);
        };
        toggleTarget();
        type.control.onchange = () => { toggleTarget(); refreshConditions(); };
        return {
          type, comparison, mode:type.control,
          value: () => type.control.value === "series"
            ? {compare_series:comparison.control.value} : {level:numeric.control.value},
        };
      }

      const first = target("Compare first condition to", firstLevel, previous);
      advancedControls.append(first.type, first.comparison);
      if (trigger) {
        advancedControls.append(trigger);
        trigger.control.onchange = refreshConditions;
      }
      advancedControls.append(match);

      function addCondition(settings, focus = false) {
        const group = element("fieldset", "strategy-condition");
        const title = element("legend");
        const controls = element("div", "strategy-fields");
        const left = fieldControl(series, settings.series);
        const relation = fieldControl({...direction, label:"Direction"}, settings.direction);
        const numeric = fieldControl(level, settings.level);
        const right = target("Compare to", numeric, settings);
        const remove = button("Remove condition");
        const row = {title, value: () => ({series:left.control.value, direction:relation.control.value, ...right.value()})};
        remove.onclick = () => {
          extras.splice(extras.indexOf(row), 1);
          group.remove();
          refreshConditions();
          more.focus();
        };
        controls.append(left, relation, right.type, numeric, right.comparison);
        group.append(title, controls, remove);
        extraFields.append(group);
        extras.push(row);
        if (focus) left.control.focus();
      }

      for (const settings of previous.conditions ?? []) addCondition(settings);
      more.onclick = () => {
        addCondition({series:fields.querySelector('[name="series"]').value}, true);
        refreshConditions();
      };
      refreshConditions();
      readConditions = () => ({...first.value(), conditions:extras.map(row => row.value()), match:match.control.value,
        ...(trigger && {trigger:trigger.control.value})});
    }

    function configureRecipe(previous = {}, expanded = false) {
      const recipe = QuantStrategyRecipes.list(activeRecipe.slot.key, graph, node => nodeName(node.id))
        .find(r => r.id === recipeSelect.value);
      description.textContent = recipe?.description || "";
      fields.replaceChildren(...(recipe?.fields ?? []).map(field => fieldControl(field, previous[field.name])));
      configureConditions(recipe, previous, expanded);
      submit.disabled = !recipe || recipe.fields.some(field => field.choices?.length === 0);
      recipeError.textContent = "";
    }

    function closeRecipe(returnFocus = false) {
      if (!activeRecipe) return;
      const opener = activeRecipe.build;
      opener.setAttribute("aria-expanded", "false");
      recipeForm.remove();
      activeRecipe = null;
      if (returnFocus) opener.focus();
    }

    function showRecipe(row, recipeId, values) {
      closeRecipe();
      activeRecipe = row;
      row.build.setAttribute("aria-expanded", "true");
      recipeSelect.replaceChildren(...QuantStrategyRecipes.list(row.slot.key, graph)
        .map(recipe => new Option(recipe.label, recipe.id)));
      if (recipeId) recipeSelect.value = recipeId;
      submit.textContent = row.selected.length ? "Replace rule" : "Add rule";
      row.section.append(recipeForm);
      configureRecipe(values);
      (fields.querySelector('[name="series"]') ?? recipeSelect).focus();
    }

    recipeSelect.onchange = () => configureRecipe();
    recipeForm.oninput = () => { recipeError.textContent = ""; };
    recipeForm.addEventListener("invalid", event => {
      if (advanced.contains(event.target)) advanced.open = true;
    }, true);
    recipeForm.onsubmit = async event => {
      event.preventDefault();
      if (!activeRecipe) return;
      const row = activeRecipe;
      submit.disabled = true;
      try {
        await addRule(row.slot.key, recipeSelect.value, formSettings());
        update(getGraph());
        status.textContent = row.slot.short + " rule added.";
        if (activeRecipe === row) closeRecipe(true);
      } catch (error) {
        recipeError.textContent = error.message;
      } finally {
        submit.disabled = false;
      }
    };

    const rows = slots.map(slot => {
      const section = element("section", "strategy-rule");
      section.dataset.strategyRole = slot.key;
      section.style.setProperty("--strategy-color", QuantOutputStyle.role(slot.key)?.color || "var(--fg)");
      const controls = element("div", "strategy-rule-controls");
      const label = element("label", "strategy-assignment");
      const select = element("select");
      select.setAttribute("aria-label", slot.name);
      label.append(element("span", "", slot.short), select);
      const build = button("Build", "Build " + slot.name.toLowerCase());
      build.setAttribute("aria-expanded", "false");
      const edit = button("Edit");
      const meta = element("p", "strategy-rule-meta");
      const details = element("details", "strategy-dependencies");
      const summary = element("summary", "", "Edit nodes");
      const list = element("ul");
      details.append(summary, list);
      controls.append(label, build, edit);
      section.append(controls, meta, details);
      if (slot.key === "exit" && browseNodes) {
        const browse = button("Browse exit nodes");
        browse.className = "strategy-browse";
        browse.onclick = () => browseNodes(slot.key);
        section.append(browse);
      }
      rules.append(section);
      const row = {slot, section, select, build, edit, meta, details, list, selected: [], signature: ""};
      build.onclick = () => {
        if (activeRecipe === row) closeRecipe(true);
        else showRecipe(row);
      };
      edit.onclick = () => { if (row.selected.length === 1) focusNode(row.selected[0].node); };
      select.onchange = async () => {
        const id = select.value || null;
        try {
          await assign(slot.key, id);
          update(getGraph());
          status.textContent = id ? slot.name + " assigned." : slot.name + " cleared.";
        } catch (error) {
          status.textContent = error.message;
          update(getGraph());
        }
      };
      return row;
    });

    function renderDependencies(row) {
      const used = [...new Map(row.selected.flatMap(output => branch(output.node, nodes))
        .map(node => [node.id, node])).values()];
      const signature = JSON.stringify(used.map(({id, op, params}) => [id, nodeName(id), op, params]));
      if (signature === row.signature) return;
      row.signature = signature;
      row.details.hidden = !used.length;
      row.list.replaceChildren(...used.map(node => {
        const entry = element("li");
        const edit = button(nodeName(node.id), "Edit " + nodeName(node.id));
        edit.onclick = () => focusNode(node.id);
        entry.append(edit);
        const params = Object.entries(node.params ?? {}).map(([name,value]) => name.replaceAll("_", " ") + " " + value);
        if (params.length) entry.append(element("small", "", params.join(" · ")));
        return entry;
      }));
    }

    function renderMeta(row, previewNodes) {
      const {slot, selected, meta} = row;
      meta.classList.remove("strategy-rule-attention");
      if (selected.length > 1) {
        meta.textContent = "Choose one of the " + selected.length + " assigned outputs.";
        meta.classList.add("strategy-rule-attention");
        return;
      }
      const output = selected[0];
      const measured = preview?.outputs?.find(candidate => candidate.node === output?.node);
      if (!output || !measured || !preview.graph ||
          fingerprint(graph, output, nodes) !== fingerprint(preview.graph, measured, previewNodes)) {
        meta.textContent = slot.help;
        return;
      }
      const horizon = measured.decision_lookahead ?? measured.lookahead;
      if (horizon > 0) {
        meta.textContent = "Needs " + horizon + " future " + (horizon === 1 ? "bar" : "bars") + ".";
        meta.classList.add("strategy-rule-attention");
      } else if (measured.stats?.valid === 0) {
        meta.textContent = "No valid values in this preview.";
        meta.classList.add("strategy-rule-attention");
      } else {
        const {long, short} = measured.stats ?? {};
        if (slot.key === "entry" && Number.isFinite(long) && Number.isFinite(short)) {
          meta.textContent = count.format(long) + " long · " + count.format(short) + " short signals in preview";
        } else if (slot.key === "exit" && Number.isFinite(long)) {
          meta.textContent = count.format(long) + " exit triggers in preview · bar close";
        } else {
          meta.textContent = "Available at bar close";
        }
      }
    }

    function update(value = getGraph(), result = null) {
      graph = value ?? {nodes: [], outputs: []};
      preview = result;
      nodes = new Map((graph.nodes ?? []).map(node => [node.id, node]));
      outputs = new Map((graph.outputs ?? []).map(output => [output.node, output]));
      const previewNodes = new Map((preview?.graph?.nodes ?? []).map(node => [node.id, node]));
      const options = [...nodes.keys()].map(id => [id, nodeName(id), outputs.get(id)?.role]);
      const signature = JSON.stringify(options);
      const optionsChanged = signature !== optionSignature;
      optionSignature = signature;
      for (const row of rows) {
        row.selected = [...outputs.values()].filter(output => output.role === row.slot.key && nodes.has(output.node));
        if (optionsChanged) {
          row.select.replaceChildren(new Option("Choose a node", ""), ...options.map(([id, name, role]) => {
            const assigned = role && role !== row.slot.key;
            const option = new Option(assigned ? name + " · " + (QuantOutputStyle.role(role)?.label ?? role) : name, id);
            option.disabled = assigned && role !== "indicator";
            return option;
          }));
        }
        row.select.options[0].textContent = row.selected.length ? "No " + row.slot.short.toLowerCase() : "Choose a node";
        row.select.value = row.selected.length === 1 ? row.selected[0].node : "";
        row.select.disabled = nodes.size === 0;
        row.edit.hidden = row.selected.length !== 1;
        if (!row.edit.hidden) row.edit.setAttribute("aria-label", "Edit " + row.slot.name.toLowerCase() + " output");
        renderMeta(row, previewNodes);
        renderDependencies(row);
      }
      if (activeRecipe && optionsChanged) configureRecipe(formSettings(), advanced.open);
      suggestions = Object.entries(suggestedRules?.(graph) ?? {}).filter(([role, id]) =>
        nodes.has(id) && !outputs.get(id)?.role && !rows.find(row => row.slot.key === role)?.selected.length);
      useExisting.hidden = suggestions.length === 0;
      introText.textContent = suggestions.length
        ? "Available from this graph · " + suggestions.map(([, id]) => nodeName(id)).join(", ")
        : "Choose an entry, then add an exit or stop.";
      profile.textContent = graphStops.has(graph.dataset_id) ? "Graph stops apply in BTC 5m perpetual Backtest." :
        graph.dataset_id === "btc-1h-hawkes-github-v1" ? "The reference replay uses its fixed rules." :
          "Spot Backtest is long-only and supports a percentage stop.";
      launch.disabled = rows[0].selected.length !== 1;
      launch.title = launch.disabled ? "Assign one entry signal to open Backtest." : "";
    }

    update();
    return {
      update,
      build(role, source) {
        const row = rows.find(candidate => candidate.slot.key === role);
        if (!row) return;
        if (nodes.size === 0) {
          showRecipe(row);
          return;
        }
        showRecipe(row, role === "entry" ? "signal-threshold" : "series-threshold", {
          series: source,
          ...(role === "exit" && {trigger: "condition"}),
        });
      },
    };
  }

  window.QuantStrategyPanel = {mount};
})();
