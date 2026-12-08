"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const count = new Intl.NumberFormat("en-US");
  const utc = time => new Date(time * 1000).toISOString().slice(0, 16).replace("T", " ");

  function mount({insert, plot}) {
    const dialog = $("outputLab"), form = $("outputForm"), picker = $("outputRecipe");
    const fields = $("outputFields"), table = $("outputChecks"), body = table.tBodies[0];
    const error = $("outputFormError");
    const {recipes, create} = QuantOutputRecipes;
    let message = $("previewState").textContent, preview;

    function render() {
      if (!dialog.open) return;
      const step = preview?.window.step ?? 3600;
      const interval = step === 3600 ? "1h" : step / 60 + "m";
      $("outputStatus").textContent = preview
        ? count.format(preview.rows.length) + " bars (" + interval + ") · " +
          utc(preview.window.start) + " – " + utc(preview.window.end) + " UTC"
        : message;
      table.hidden = !preview;
      body.replaceChildren();
      preview?.outputs.forEach((output, i) => {
        const row = body.insertRow(), name = document.createElement("th");
        const spec = preview.graph.outputs[i];
        name.scope = "row";
        name.textContent = output.name;
        const tint = QuantOutputStyle.color(spec);
        if (tint) {
          name.style.setProperty("--output-color", tint);
          name.classList.add("output-tinted");
        }
        const price = ["usdt", "price"].includes(String(spec.unit).toLowerCase());
        const meta = document.createElement("small");
        meta.textContent = [QuantOutputStyle.role(spec.role)?.label, spec.unit,
          !price && output.band > 0 ? "Band ±" + output.band : null].filter(Boolean).join(" · ");
        if (meta.textContent) name.append(meta);
        row.append(name);

        const clock = row.insertCell(), coverage = row.insertCell(), split = row.insertCell();
        const availability = output.decision_lookahead ?? output.lookahead;
        if (availability > 0) {
          clock.textContent = "+" + availability + (availability === 1 ? " bar" : " bars");
          clock.className = "output-future";
          clock.title = "Modeled availability after the decision bar closes";
        } else {
          clock.textContent = output.decision_lookahead === 0 ? "Bar close" : "0 future price bars";
        }
        const {valid, missing, long, flat, short} = output.stats;
        coverage.textContent = count.format(valid) + " valid";
        if (!valid) coverage.className = "output-empty";
        const absent = document.createElement("small");
        absent.textContent = count.format(missing) + " missing";
        coverage.append(absent);
        split.textContent = price ? "—" : [long, flat, short].map(n => count.format(n)).join(" / ");
        split.className = "output-counts";
        const button = document.createElement("button");
        button.textContent = "Plot";
        button.disabled = !valid;
        button.setAttribute("aria-label", "Plot " + output.name);
        button.onclick = () => { dialog.close(); plot(i); };
        row.insertCell().append(button);
      });
    }

    function configure() {
      const recipe = recipes.find(r => r.id === picker.value);
      $("outputDescription").textContent = recipe.description;
      fields.replaceChildren(...recipe.fields.map(field => {
        const label = document.createElement("label"), input = document.createElement("input");
        label.textContent = field.label;
        input.type = "number";
        for (const key of ["name", "min", "max", "step", "value"]) input[key] = field[key];
        label.append(input);
        return label;
      }));
      error.textContent = "";
    }
    picker.replaceChildren(...recipes.map(r => new Option(r.label, r.id)));
    picker.onchange = configure;
    form.oninput = () => { error.textContent = ""; };
    form.onsubmit = event => {
      event.preventDefault();
      try {
        insert(create(picker.value, Object.fromEntries(new FormData(form))));
      } catch (failure) {
        error.textContent = failure.message;
      }
    };
    configure();
    $("testOutputs").disabled = false;
    $("testOutputs").onclick = () => {
      error.textContent = "";
      dialog.showModal();
      render();
    };
    $("outputClose").onclick = () => dialog.close();
    return {
      update(text, result) {
        message = text;
        preview = result;
        render();
      },
    };
  }
  window.QuantOutputLab = {mount};
})();
