"use strict";
(() => {
  function mount({prepare, save, download, onSaved}) {
    const dialog = document.createElement("dialog");
    dialog.id = "shareDialog";
    dialog.setAttribute("aria-labelledby","shareTitle");
    dialog.innerHTML = `
      <header><h2 id="shareTitle">Share or import</h2><button type="button" data-share="close" aria-label="Close sharing">×</button></header>
      <section data-share="out"><h3 data-share="name"></h3><p data-share="contents"></p>
        <label data-share="option" hidden><input type="checkbox" data-share="include"> Include backtest settings</label>
        <button type="button" data-share="download">Download</button>
        <p class="share-note">Anyone with the file can read and edit its formulas.</p></section>
      <section><label class="share-file-label" for="shareFile">Import from file</label>
        <input id="shareFile" type="file" accept=".json,application/json" aria-label="Choose a sharing file">
        <div data-share="preview" hidden><h3 data-share="incoming"></h3><p data-share="summary"></p>
          <details data-share="inspect"><summary>Inspect contents</summary><pre data-share="code"></pre></details>
          <p data-share="warning" class="share-note" hidden></p>
          <button type="button" class="primary" data-share="apply">Import copy</button></div></section>
      <p data-share="status" role="status" aria-live="polite"></p>`;
    document.body.append(dialog);
    const ui = Object.fromEntries([...dialog.querySelectorAll("[data-share]")].map(e=>[e.dataset.share,e]));
    const file = dialog.querySelector("#shareFile");
    let ticket = 0, fileRead = 0, outgoing = null, incoming = null, saving = false;
    function status(message,error=false) {
      ui.status.textContent = message;
      ui.status.classList.toggle("error",error);
    }
    function lock(value) {
      saving = value;
      file.disabled = ui.close.disabled = ui.apply.disabled = value;
      ui.download.disabled = value || !outgoing;
    }
    function describe(bundle) {
      if (bundle.kind === "indicator") {
        const def = bundle.definition;
        const n = def.inputs.length, p = (def.params || []).length;
        return `Indicator · ${n} input${n===1?"":"s"} · ${p} parameter${p===1?"":"s"}`;
      }
      const {graph} = bundle, pins = Object.keys(graph.custom_nodes || {}).length;
      return `Strategy · ${graph.nodes.length} nodes · ${graph.outputs.length} outputs · ${pins} embedded indicator${pins===1?"":"s"}`;
    }
    async function open(load) {
      if (saving) return;
      const mine = ++ticket;
      fileRead = 0;
      incoming = outgoing = null;
      file.value = "";
      ui.preview.hidden = ui.option.hidden = true;
      ui.inspect.open = false;
      ui.code.textContent = "";
      ui.out.hidden = false;
      ui.name.textContent = "Current selection";
      ui.contents.textContent = "";
      status("Preparing download…");
      lock(false);
      if (!dialog.open) dialog.showModal();
      try {
        const {bundle,note} = await load();
        if (mine !== ticket) return;
        outgoing = bundle;
        ui.name.textContent = bundle.graph?.name ?? bundle.definition.name;
        ui.contents.textContent = describe(bundle);
        ui.download.textContent = "Download " + bundle.kind;
        ui.option.hidden = !bundle.backtest;
        ui.include.checked = !!bundle.backtest;
        ui.download.disabled = saving;
        if (!fileRead) status(note || "");
      } catch (e) {
        if (mine !== ticket) return;
        ui.out.hidden = true;
        if (!fileRead) status("Download unavailable. " + e.message,true);
      }
    }
    ui.download.onclick = () => {
      if (!outgoing) return;
      const bundle = {...outgoing};
      if (!ui.include.checked) delete bundle.backtest;
      download(bundle,QuantShare.filename(bundle));
      status("Downloaded " + QuantShare.filename(bundle) + ".");
    };
    file.onchange = async () => {
      const selected = file.files[0];
      if (!selected || saving) return;
      const mine = ticket, read = ++fileRead;
      incoming = null;
      ui.preview.hidden = true;
      ui.inspect.open = false;
      ui.code.textContent = "";
      status("Checking file…");
      try {
        if (selected.size > 2_000_000) throw Error("Choose a JSON file smaller than 2 MB.");
        const candidate = await prepare(JSON.parse(await selected.text()));
        if (mine !== ticket || read !== fileRead) return;
        incoming = candidate;
        const bundle = candidate.bundle;
        ui.incoming.textContent = bundle.graph?.name ?? bundle.definition.name;
        ui.summary.textContent = [describe(bundle),candidate.market,bundle.backtest && "Backtest settings included"].filter(Boolean).join(" · ");
        ui.warning.textContent = candidate.notes.join(" ");
        ui.warning.hidden = !candidate.notes.length;
        ui.apply.textContent = "Import " + bundle.kind;
        ui.preview.hidden = false;
        status("Ready to save a new local copy.");
      } catch (e) {
        if (mine === ticket && read === fileRead) status("Cannot import this file. " + e.message,true);
      } finally {
        if (mine === ticket && read === fileRead) file.value = "";
      }
    };
    ui.inspect.ontoggle = () => {
      if (ui.inspect.open && incoming) ui.code.textContent = JSON.stringify(incoming.bundle,null,2);
    };
    ui.apply.onclick = async () => {
      if (!incoming || saving) return;
      lock(true);
      status("Saving local copy…");
      try {
        const message = await save(incoming);
        incoming = null;
        ui.preview.hidden = true;
        dialog.close();
        onSaved(message);
      } catch (e) {
        status("Import failed. " + e.message,true);
      } finally { lock(false); }
    };
    ui.close.onclick = () => dialog.close();
    dialog.oncancel = e => { if (saving) e.preventDefault(); };
    dialog.onclose = () => { ++ticket; incoming = outgoing = null; };
    return {open};
  }
  window.QuantShareUI = {mount};
})();
