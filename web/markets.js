"use strict";
(() => {
  const defaultId = "btc-spot-1h";
  const key = "blackglass.market-selection.v1";
  const route = "/api/datasets/auto-refresh";
  const interval = market => market.step === 3600 ? "1h" : market.step / 60 + "m";
  const source = market => market.venue + " · " + interval(market) + " " + market.market_type;
  const label = market => market.instrument + " · " + source(market);
  const day = epoch => new Date(epoch * 1000).toISOString().slice(0, 10);
  const clock = epoch => new Date(epoch * 1000).toISOString().slice(0, 16).replace("T", " ");
  const num = value => value.toLocaleString("en-US");

  function mount({api, list, refresh, graph, primary, add, manage, onWorkingSet, refreshBtc}) {
    const $ = id => document.getElementById(id);
    const dialog = $("marketDialog"), tape = $("marketTape"), status = $("marketStatus");
    const use = $("marketPrimary"), addInput = $("marketInput");
    const rows = $("marketRows"), workspaceStatus = $("marketWorkspaceStatus");
    const refreshButton = $("refreshSelectedMarkets"), filter = $("marketFilter");
    const importForm = $("marketImport"), downloadForm = $("marketDownload");
    let excluded, included, followed, entries = [], configuration = "", autoAvailable = false;
    let busy = false, syncing = false, updateVersion = 0;

    function readPreferences() {
      let prefs;
      try { prefs = JSON.parse(localStorage.getItem(key)); } catch {}
      const selectedIds = value => new Set((Array.isArray(value) ? value : []).filter(id => typeof id === "string"));
      excluded = selectedIds(prefs?.excluded);
      included = selectedIds(prefs?.included);
      followed = new Map(Object.entries(prefs?.followed || {}).filter(([,id]) => typeof id === "string"));
    }

    readPreferences();

    function store() {
      try {
        localStorage.setItem(key, JSON.stringify({
          excluded:[...excluded], included:[...included], followed:Object.fromEntries(followed),
        }));
      } catch {
        workspaceStatus.textContent = "The market selection could not be saved in this browser.";
      }
    }

    const originOf = market => market.refresh_origin || market.id;
    const inWorkingSet = market => !excluded.has(market.id) &&
      (included.has(market.id) || (followed.get(originOf(market)) || market.id) === market.id);

    const available = value => {
      const used = new Set([value?.dataset_id ?? defaultId]);
      for (const node of value?.nodes || []) {
        if (node.op === "market_source") used.add(node.params?.dataset_id ?? defaultId);
      }
      return list().filter(m => inWorkingSet(m) || used.has(m.id));
    };
    const selected = () => list().find(m => m.id === tape.value);
    const currentId = () => graph()?.dataset_id ?? defaultId;
    const btcFeed = m => m.id === defaultId && !String(m.source || "").startsWith("Synthetic");
    const canRefresh = m => btcFeed(m) || m.refresh_kind === "binance_spot" || m.venue === "Binance" && !!m.archives?.length;
    const settingFor = id => entries.find(entry => entry.dataset_id === id);
    const selectedForRefresh = () => list().filter(m => settingFor(m.id) && canRefresh(m));

    async function applyStatus(result, version = updateVersion) {
      const signature = JSON.stringify(result);
      if (signature === configuration) return false;
      const next = result.entries || [];
      if (next.some(entry => !list().some(m => m.id === entry.dataset_id))) await refresh();
      if (version !== updateVersion) return false;
      configuration = signature;
      autoAvailable = result.available !== false;
      entries = next;
      let moved = false;
      for (const entry of entries) {
        const current = list().find(m => m.id === entry.dataset_id);
        if (!current) continue;
        const origin = originOf(current);
        const followedId = followed.get(origin);
        if (followedId === current.id) continue;
        const previous = entry.previous_id ? followedId || entry.selection_id || entry.previous_id : current.id;
        const previousMarket = list().find(m => m.id === previous);
        if (previous !== current.id && (!previousMarket || originOf(previousMarket) === origin)) {
          if (excluded.has(previous)) excluded.add(current.id);
          else excluded.delete(current.id);
          excluded.delete(previous);
          included.delete(previous);
        }
        followed.set(origin, current.id);
        moved = true;
      }
      if (moved) {
        store();
        onWorkingSet();
      }
      if (!autoAvailable) workspaceStatus.textContent = result.error || "Automatic refresh is unavailable.";
      return true;
    }

    async function sync() {
      if (busy || syncing) return;
      syncing = true;
      const version = updateVersion;
      try {
        const result = await api(route);
        if (version === updateVersion && !busy && await applyStatus(result, version)) {
          renderWorkspace();
          if (dialog.open) select(tape.value || currentId());
        }
      } catch (error) {
        if (!busy) workspaceStatus.textContent = error.message;
      } finally {
        syncing = false;
      }
    }

    function renderDialog() {
      const market = selected();
      const current = list().find(m => m.id === currentId());
      const compatible = current && market?.step === current.step && market.market_type === "spot";
      $("marketCoverage").textContent = market
        ? day(market.start) + " – " + clock(market.end) + " UTC · " +
          num(market.observed) + " bars · " + num(market.missing) + " gaps"
        : "";
      use.disabled = !market || market.id === currentId();
      use.textContent = market?.id === currentId() ? "Primary tape" : "Use as primary";
      addInput.disabled = !compatible;
      addInput.title = compatible ? "Add this field to the graph and chart" : "Choose a spot tape with the same timeframe as the primary market";
      $("marketField").disabled = !compatible;
    }

    function select(id) {
      const entries = available(graph());
      const labels = entries.map(label);
      tape.replaceChildren(...entries.map((m, i) => new Option(
        labels.indexOf(labels[i]) === labels.lastIndexOf(labels[i]) ? labels[i] : labels[i] + " · " + m.id, m.id)));
      if (entries.some(m => m.id === id)) tape.value = id;
      renderDialog();
    }

    function action(handler) {
      try {
        handler(selected());
        dialog.close();
      } catch (error) {
        status.textContent = error.message;
      }
    }

    $("openMarkets").onclick = async () => {
      select(currentId());
      status.textContent = "";
      dialog.showModal();
      try {
        await refresh();
        await sync();
        if (dialog.open) select(tape.value || currentId());
      } catch (error) {
        status.textContent = error.message;
      }
    };
    $("closeMarkets").onclick = () => dialog.close();
    $("manageMarkets").onclick = () => { dialog.close(); manage(); };
    tape.onchange = () => { status.textContent = ""; renderDialog(); };
    use.onclick = () => action(primary);
    addInput.onclick = () => action(market => add(market, $("marketField").value));

    function syncControls() {
      const selectedCount = selectedForRefresh().length;
      $("marketCounts").textContent = list().filter(inWorkingSet).length +
        " in working set · " + selectedCount + " auto-refreshing";
      refreshButton.disabled = busy || !selectedCount;
      $("marketDownloadSubmit").disabled = busy;
      $("marketImportSubmit").disabled = busy;
    }

    function renderWorkspace() {
      const focus = document.activeElement;
      const focused = rows.contains(focus) && [focus.closest("tr")?.dataset.marketId, focus.dataset.marketSetting];
      const mode = filter.value;
      const visible = list().filter(m =>
        mode === "all" || (mode === "working" ? inWorkingSet(m) : settingFor(m.id) && canRefresh(m)));
      const marketRows = visible.map(m => {
        const row = document.createElement("tr");
        row.dataset.marketId = m.id;
        const cell = document.createElement("th");
        cell.scope = "row";
        const pair = document.createElement("strong"), context = document.createElement("small");
        pair.textContent = m.instrument;
        context.textContent = source(m) + " · " + m.id;
        cell.append(pair, context);
        row.append(cell);
        const coverage = row.insertCell(), counts = document.createElement("small");
        coverage.textContent = day(m.start) + " – " + clock(m.end);
        counts.textContent = num(m.observed) + " bars" + (m.missing ? " · " + num(m.missing) + " gaps" : "");
        coverage.append(counts);
        function option(setting, name, checked, disabled = false) {
          const field = row.insertCell(), input = document.createElement("input");
          input.type = "checkbox";
          input.dataset.marketSetting = setting;
          input.setAttribute("aria-label", name + " " + m.instrument + " (" + m.id + ")");
          input.checked = checked;
          input.disabled = busy || disabled;
          field.append(input);
          return field;
        }
        option("working", "Use in graphs", inWorkingSet(m));
        if (canRefresh(m)) {
          const entry = settingFor(m.id);
          const currentId = followed.get(originOf(m));
          const superseded = !!currentId && currentId !== m.id;
          const field = option("refresh", "Auto-refresh", !!entry, !autoAvailable || superseded);
          if (superseded) field.title = "Auto-refresh uses the newer snapshot.";
          if (entry) {
            const detail = document.createElement("small");
            detail.textContent = entry.message || (entry.state === "running" ? "Refreshing…" : "Scheduled");
            field.append(detail);
          }
        } else {
          row.insertCell().textContent = "Fixed tape";
        }
        return row;
      });
      rows.replaceChildren(...marketRows);
      if (!marketRows.length) {
        const cell = rows.insertRow().insertCell();
        cell.colSpan = 4;
        cell.textContent = "No markets in this view.";
      }
      syncControls();
      if (focused && focused[0] && focused[1]) {
        const row = marketRows.find(row => row.dataset.marketId === focused[0]);
        row?.querySelector('[data-market-setting="' + focused[1] + '"]')?.focus({preventScroll:true});
      }
    }

    rows.onchange = event => {
      const setting = event.target.dataset.marketSetting;
      const id = event.target.closest("tr")?.dataset.marketId;
      if (!setting || !id) return;
      if (setting === "refresh") {
        const enabled = event.target.checked;
        const name = list().find(m => m.id === id)?.instrument || id;
        run("Saving automatic refresh…", async () => {
          await applyStatus(await api(route, {dataset_id:id, enabled}));
          return "Automatic refresh " + (enabled ? "enabled for " : "paused for ") + name + ".";
        });
        return;
      }
      if (!event.target.checked) {
        excluded.add(id);
        included.delete(id);
      } else {
        excluded.delete(id);
        included.add(id);
      }
      store();
      onWorkingSet();
      if (filter.value === "all") syncControls();
      else renderWorkspace();
    };
    filter.onchange = renderWorkspace;

    async function run(message, operation) {
      if (busy) return;
      busy = true;
      updateVersion++;
      renderWorkspace();
      workspaceStatus.textContent = message;
      try {
        workspaceStatus.textContent = await operation();
      } catch (error) {
        workspaceStatus.textContent = error.message;
      } finally {
        busy = false;
        renderWorkspace();
      }
    }

    function include(market) {
      excluded.delete(market.id);
      included.add(market.id);
      store();
      onWorkingSet();
    }

    const now = new Date();
    const completed = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), 0)).toISOString().slice(0, 7);
    const defaultMonth = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - 1, 0)).toISOString().slice(0, 7);
    const first = downloadForm.elements.first_month, last = downloadForm.elements.last_month;
    first.value = last.value = defaultMonth;
    first.max = last.max = completed;
    first.onchange = () => {
      last.min = first.value;
      if (last.value < first.value) last.value = first.value;
    };
    downloadForm.onsubmit = event => {
      event.preventDefault();
      const input = new FormData(downloadForm);
      run("Downloading verified candles…", async () => {
        const market = await api("/api/datasets/download", {
          base_currency:input.get("base_currency").trim().toUpperCase(),
          quote_currency:input.get("quote_currency").trim().toUpperCase(),
          first_month:first.value, last_month:last.value, timeframe:input.get("timeframe"),
        });
        await refresh();
        include(market);
        return "Downloaded " + market.instrument + " · " + num(market.observed) + " candles.";
      });
    };

    importForm.onsubmit = event => {
      event.preventDefault();
      const input = new FormData(importForm);
      run("Importing CSV…", async () => {
        const file = input.get("file");
        if (!file?.size || file.size > 12 * 1024 * 1024) throw Error("Choose a CSV up to 12 MiB.");
        const base = input.get("base_currency").trim().toUpperCase();
        const quote = input.get("quote_currency").trim().toUpperCase();
        const timeframe = input.get("timeframe");
        const autoId = (base + "-" + quote + (timeframe === "5m" ? "-5m" : "")).toLowerCase().replace(/[^a-z0-9_-]+/g, "-");
        const id = input.get("id").trim() || autoId;
        const market = await api("/api/datasets/import", {
          id, instrument: base + "/" + quote, venue: input.get("venue").trim(),
          base_currency:base, quote_currency:quote, timestamp_convention:input.get("timestamp_convention"), timeframe,
          csv:await file.text(),
        });
        await refresh();
        include(market);
        importForm.reset();
        return "Imported " + market.instrument + ".";
      });
    };

    refreshButton.onclick = () => {
      const targets = selectedForRefresh();
      run("Refreshing selected markets…", async () => {
        const outcomes = [];
        for (const [index, market] of targets.entries()) {
          workspaceStatus.textContent = "Refreshing " + market.instrument + " (" + (index + 1) + "/" + targets.length + ")…";
          try {
            const result = market.id === defaultId ? await refreshBtc() :
              await api("/api/datasets/refresh", {dataset_id:market.id});
            const added = result.added ?? result.refresh?.added;
            const text = added ? num(added) + " candles added" :
              result.changed ? "updated through " + clock(result.dataset.end) + " UTC" :
              result.remaining || result.more_available ? "waiting for missing candles" : "up to date";
            outcomes.push(market.instrument + " · " + text +
              (result.more_available ? ". More data remains to fetch." : "."));
          } catch (error) {
            outcomes.push(market.instrument + " · " + error.message);
          }
        }
        await refresh();
        await applyStatus(await api(route));
        return outcomes.join("\n");
      });
    };

    window.addEventListener("storage", event => {
      if (event.key !== key) return;
      readPreferences();
      onWorkingSet();
      if (!$("markets").hidden) renderWorkspace();
      if (dialog.open) select(tape.value || currentId());
    });

    return {
      available,
      sync,
      async enter() {
        renderWorkspace();
        try {
          await refresh();
          renderWorkspace();
          await sync();
        } catch (error) {
          if (!busy) workspaceStatus.textContent = error.message;
        }
      },
    };
  }

  window.QuantMarkets = {mount, label, interval, defaultId};
})();
