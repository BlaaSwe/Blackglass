"use strict";
(() => {
  const field = (id) => document.getElementById("study-" + id);
  const API = "/api/research";
  const active = (s) => ["queued", "running"].includes(s);
  const scoped = () => document.body.dataset.view === "experiments";
  const labels = {
    queued: "Queued",
    running: "Running",
    completed: "Completed",
    completed_with_errors: "Completed with errors",
    invalid: "Invalid",
    failed: "Failed",
    interrupted: "Interrupted",
    cancelled: "Cancelled",
    unreadable: "Unreadable",
  };
  const hex = (data) => Array.from(new Uint8Array(data), (b) => b.toString(16).padStart(2, "0")).join("");
  function mark(name, start) {
    const key = "studies:" + name;
    const end = performance.mark(key + "-end");
    if (performance.getEntriesByName(key, "measure").length > 100) performance.clearMeasures(key);
    performance.measure(key, { start, end: end.startTime });
    performance.clearMarks(end.name);
  }
  function save(bytes, name) {
    const url = URL.createObjectURL(new Blob([bytes], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = name;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
  }
  async function fetchJson(path, { body, signal, tag, timing, verify, expected } = {}) {
    const headers = {};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (tag) headers["If-None-Match"] = tag;
    const started = performance.now();
    const response = await fetch(API + path, {
      method: body === undefined ? "GET" : "POST",
      headers,
      cache: "no-store",
      credentials: "same-origin",
      signal,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (response.status === 304) return { unchanged: true };
    const bytes = await response.arrayBuffer();
    if (timing) mark(timing + "-network", started);
    if (verify && response.ok) {
      const start = performance.now(),
        digest = hex(await crypto.subtle.digest("SHA-256", bytes));
      if (digest !== response.headers.get("X-Content-SHA256") || (expected && digest !== expected))
        throw new Error("Result index checksum mismatch. Refresh the study to verify it again.");
      if (timing) mark(timing + "-verify", start);
    }
    const start = performance.now();
    let data;
    try {
      data = JSON.parse(new TextDecoder().decode(bytes));
    } catch {
      throw new Error("The lab returned an unreadable response (" + response.status + ").");
    }
    if (timing) mark(timing + "-decode", start);
    if (!response.ok)
      throw new Error(data.error || data.message || "Request failed (" + response.status + ").");
    return { data, bytes, tag: response.headers.get("ETag") };
  }
  let meta,
    jobs = [],
    selected = null,
    trial = null,
    view = null,
    currentIndex = null,
    cache = null,
    form = null;
  let scope = null,
    pollTimer = null,
    statusTag = null,
    statusRequest = null,
    mode = "",
    returnToDraft = false,
    opening = null,
    ticket = 0;
  let commandBusy = false,
    cancelling = false,
    resumedWorkers = 3;
  const url = () => "/jobs/" + selected.job_id;
  function announce(text = "", visible = false, error = false) {
    const node = field("live");
    node.classList.toggle("study-notice", visible);
    node.classList.toggle("study-problem", error);
    if (node.textContent !== text) node.textContent = text;
  }
  function report(e, signal) {
    if (!signal?.aborted && e.name !== "AbortError" && scoped()) announce(e.message || String(e), true, true);
  }
  function newScope() {
    scope?.abort();
    clearTimeout(pollTimer);
    pollTimer = null;
    statusRequest?.abort();
    scope = new AbortController();
    statusTag = null;
    cancelling = false;
    commandBusy = false;
    return scope.signal;
  }
  function address(job, row, replace = false) {
    const hash = "#experiments" + (job ? "/" + job : "") + (row ? "/" + row : "");
    if (location.hash !== hash) history[replace ? "replaceState" : "pushState"](null, "", hash);
  }
  function clearResults() {
    view?.destroy();
    view = null;
    currentIndex = null;
    field("results-host").replaceChildren();
    field("files").hidden = true;
  }
  function renderPicker() {
    const start = performance.now(),
      picker = field("selector");
    const names = new Map();
    for (const j of jobs) names.set(j.name, (names.get(j.name) || 0) + 1);
    const options = jobs.map((j) => {
      const date = (j.created_at || "").slice(0, 16).replace("T", " ");
      const suffix = names.get(j.name) > 1 ? " · " + j.job_id.slice(0, 6) : "";
      const o = new Option((j.name || j.job_id) + " · " + date + suffix, j.job_id);
      o.title = date + " UTC · " + (labels[j.state] || j.state) + " · " + j.job_id;
      return o;
    });
    if (mode === "draft" || !jobs.length) options.unshift(new Option("New study setup", ""));
    picker.replaceChildren(...options);
    picker.value = mode === "draft" ? "" : selected?.job_id || jobs[0]?.job_id || "";
    mark("list-render", start);
  }
  function switchMode(next) {
    mode = next;
    field("form").hidden = mode !== "draft";
    field("progress").hidden = mode !== "job";
    document.querySelector(".study-job-tools").hidden = mode !== "job";
    field("new").disabled = mode === "draft";
    field("new").hidden = mode === "draft";
    if (mode === "draft") field("errors").after(field("live"));
    else field("progress").before(field("live"));
  }
  function openDraft(config, focus = false, replace = false) {
    const notice = form.load(meta, config);
    newScope();
    clearResults();
    selected = null;
    trial = null;
    switchMode("draft");
    renderPicker();
    announce(notice, !!notice);
    address("new", null, replace);
    if (focus) field("name").focus();
  }
  function counts(job) {
    const c = job.counts || {};
    const done =
      (c.completed || 0) + (c.skipped || 0) + (c.failed || 0) + (c.invalid || 0) + (c.cancelled || 0);
    field("state").textContent =
      cancelling && active(job.state) ? "Cancelling…" : labels[job.state] || job.state;
    field("counts").textContent =
      (c.completed || 0) +
      " / " +
      (c.total || 0) +
      " trials completed" +
      ["failed", "invalid", "skipped", "cancelled", "interrupted"]
        .filter((k) => c[k])
        .map((k) => " · " + c[k] + " " + k)
        .join("");
    const meter = field("meter");
    meter.hidden = !active(job.state);
    meter.max = c.total || 1;
    meter.value = done;
    field("cancel").hidden = !active(job.state);
    field("cancel").disabled = commandBusy || cancelling;
    field("resume").hidden = !["cancelled", "interrupted", "failed", "completed_with_errors"].includes(
      job.state,
    );
    field("resume").disabled = commandBusy;
    if (job.error) announce(job.error, true, true);
  }
  async function details(job, signal) {
    if (!view) announce("Loading fold results…", true);
    let item = cache;
    if (!item || item.id !== job.job_id || !job.results_sha256 || item.digest !== job.results_sha256) {
      const base = "/jobs/" + job.job_id;
      const [index, plan] = await Promise.all([
        fetchJson(base + "/results", {
          signal,
          verify: true,
          expected: job.results_sha256,
          timing: "summary",
        }),
        job.spec_id ? fetchJson(base + "/manifest", { signal }) : Promise.resolve(null),
      ]);
      if (signal.aborted) return;
      item = { id: job.job_id, digest: job.results_sha256, index, plan };
      if (job.results_sha256) cache = item;
    }
    if (signal.aborted) return;
    clearResults();
    currentIndex = item;
    const start = performance.now();
    view = StudyResults.mount(field("results-host"), {
      job,
      results: item.index.data,
      manifest: item.plan?.data || null,
      trialId: trial,
      onSelect(id) {
        trial = id;
        address(job.job_id, id);
      },
      announce,
    });
    mark("summary-render", start);
    requestAnimationFrame(() =>
      requestAnimationFrame(() => {
        if (!signal.aborted) mark("summary-frame", start);
      }),
    );
    field("files").hidden = false;
    field("save-manifest").hidden = !item.plan;
    if (job.error) announce(job.error, true, true);
    else announce(item.index.data.runs.length + " fold results available.");
  }
  function updateSelected(job) {
    selected = job;
    const i = jobs.findIndex((j) => j.job_id === job.job_id);
    if (i === -1) {
      jobs.unshift(job);
      renderPicker();
    } else if (jobs[i].state !== job.state) {
      jobs[i] = job;
      renderPicker();
    } else jobs[i] = job;
    counts(job);
  }
  function schedulePoll(signal) {
    clearTimeout(pollTimer);
    if (!signal.aborted && active(selected?.state))
      pollTimer = setTimeout(() => refreshStatus(signal, true), 950);
  }
  async function refreshStatus(signal, conditional = false) {
    statusRequest?.abort();
    statusRequest = new AbortController();
    const requestSignal = AbortSignal.any([signal, statusRequest.signal]);
    try {
      const reply = await fetchJson(url(), { signal: requestSignal, tag: conditional ? statusTag : null });
      if (requestSignal.aborted) return;
      if (!reply.unchanged) {
        statusTag = reply.tag;
        updateSelected(reply.data);
        if (!active(selected.state)) {
          await details(selected, requestSignal);
          return;
        }
        announce(
          (cancelling ? "Cancellation requested. " : "") +
            field("state").textContent +
            " · " +
            field("counts").textContent,
        );
      }
      schedulePoll(signal);
    } catch (e) {
      report(e, requestSignal);
      if (conditional && !requestSignal.aborted) schedulePoll(signal);
    }
  }
  async function openJob(id, row = null, replace = false) {
    const signal = newScope();
    clearResults();
    trial = row;
    selected = jobs.find((j) => j.job_id === id) || { job_id: id, state: "loading" };
    switchMode("job");
    counts(selected);
    renderPicker();
    announce("Loading study…", true);
    address(id, row, replace);
    await refreshStatus(signal);
  }
  async function openDecision(id, parts, signal) {
    const [left, right, ms, digest] = parts;
    if (parts.length !== 4 || ![left, right, digest].every((v) => /^[a-f0-9]{64}$/.test(v))
      || left === right || !/^\d{1,15}$/.test(ms))
      throw new Error("The decision link needs two trial IDs, a UTC timestamp and a published result checksum.");
    const t = Number(ms);
    selected = jobs.find((j) => j.job_id === id) || { job_id: id };
    trial = null;
    switchMode("decision");
    renderPicker();
    announce("Loading the recorded decision…", true);
    const { data } = await fetchJson("/jobs/" + id + "/decision-evidence", {
      body: { trial_ids: [left, right], expected_results_sha256: digest, start_ms: t, end_ms: t + 1,
        match: "all", limit: 1 }, signal, timing: "decision",
    });
    if (signal.aborted) return;
    const item = data.cases[0], fold = data.folds.find((f) =>
      f.left_trial_id === left && f.right_trial_id === right && f.fold_id === item?.fold_id);
    if (data.job_id !== id || data.results_sha256 !== digest || item?.decision_ms !== t || !fold)
      throw new Error("The recorded evidence does not match this decision link. Open the study and check its published result.");
    StudyResults.showDecision(field("results-host"), data, fold, item);
    announce("Decision evidence loaded for " + new Date(t).toISOString() + ".");
  }
  async function bootstrap(route) {
    const signal = newScope(),
      current = ++ticket;
    clearResults();
    switchMode("loading");
    announce("Loading studies…", true);
    try {
      const [catalog, listing] = await Promise.all([
        meta ? Promise.resolve(meta) : fetchJson("/catalog", { signal }).then((r) => r.data),
        fetchJson("/jobs", { signal, timing: "list" }).then((r) => r.data),
      ]);
      if (signal.aborted || ticket !== current) return;
      meta = catalog;
      jobs = listing.jobs;
      renderPicker();
      const [, id, row, ...rest] = route.split("/");
      if (row === "decision" && /^[a-f0-9]{32}$/.test(id)) {
        await openDecision(id, rest, signal);
        return;
      }
      if (
        rest.length ||
        (id && id !== "new" && !/^[a-f0-9]{32}$/.test(id)) ||
        (row && !/^[a-f0-9]{64}$/.test(row))
      )
        throw new Error("The study link contains an invalid job or trial ID.");
      if (id === "new" || (!id && (!jobs.length || returnToDraft))) openDraft(null, false, true);
      else await openJob(id || jobs[0].job_id, row || null, true);
    } catch (e) {
      report(e, signal);
    }
  }
  async function validate(config, rev, launch) {
    const signal = scope.signal;
    form.setBusy(true);
    announce("Checking setup against pinned research inputs…", true);
    try {
      const { data } = await fetchJson("/validate", { body: config, signal });
      if (signal.aborted) return;
      if (rev !== form.revision()) {
        announce("The setup changed during validation. Check the revised grid.", true);
        return;
      }
      if (data.state !== "valid")
        throw new Error(
          data.error || data.proposals?.find((p) => p.reason)?.reason || "Invalid research setup.",
        );
      const good = data.counts.pending,
        skipped = data.counts.skipped || 0;
      if (!launch) {
        announce(
          "Setup validated. " +
            good +
            " eligible trials" +
            (skipped ? " · " + skipped + " duplicate trials will be skipped" : "") +
            ".",
          true,
        );
        return;
      }
      announce("Starting study…", true);
      const { data: job } = await fetchJson("/jobs", { body: config, signal });
      if (signal.aborted) return;
      jobs.unshift(job);
      resumedWorkers = config.workers;
      await openJob(job.job_id);
    } catch (e) {
      report(e, signal);
    } finally {
      if (!signal.aborted) form.setBusy(false);
    }
  }
  async function command(action) {
    if (!selected || commandBusy) return;
    const signal = scope.signal;
    commandBusy = true;
    counts(selected);
    try {
      if (action === "resume") {
        const reply = await fetchJson(url() + "/config", { signal }).catch(() => null);
        if (signal.aborted) return;
        resumedWorkers = reply?.data.workers || 3;
      }
      const { data } = await fetchJson(url() + "/" + action, {
        signal,
        body: action === "resume" ? { workers: resumedWorkers } : {},
      });
      if (signal.aborted) return;
      if (action === "cancel") {
        cancelling = !!data.cancel_requested;
        announce(
          cancelling ? "Cancellation requested. Active batches are finishing." : "The study already stopped.",
          true,
        );
      } else {
        clearResults();
        updateSelected(data);
        announce("Resuming from verified stages.", true);
      }
      clearTimeout(pollTimer);
      statusTag = null;
      await refreshStatus(signal);
    } catch (e) {
      report(e, signal);
    } finally {
      if (!signal.aborted) {
        commandBusy = false;
        counts(selected);
      }
    }
  }
  async function useConfig(duplicate) {
    const signal = scope.signal;
    try {
      const { data, bytes } = await fetchJson(url() + "/config", { signal });
      if (signal.aborted) return;
      if (duplicate) openDraft({ ...data, name: data.name.slice(0, 112) + " (copy)" }, true);
      else save(bytes, "study-" + selected.job_id + "-setup.json");
    } catch (e) {
      report(e, signal);
    }
  }
  async function importSetup(file) {
    if (!file || !meta) return;
    const signal = scope.signal,
      rev = form.revision();
    try {
      if (file.size > 262144) throw new Error("Choose a setup JSON file below 256 KiB.");
      const cfg = JSON.parse(await file.text());
      const { data } = await fetchJson("/validate", { body: cfg, signal });
      if (signal.aborted || rev !== form.revision()) return;
      if (data.state !== "valid")
        throw new Error(
          data.error || data.proposals?.find((p) => p.reason)?.reason || "This setup could not be validated.",
        );
      openDraft(cfg, true, true);
      announce("Imported and validated " + file.name + ".", true);
    } catch (e) {
      report(e, signal);
    }
  }
  function bind() {
    form = StudyForm.mount({
      onRun: (cfg, r) => validate(cfg, r, true),
      onValidate: (cfg, r) => validate(cfg, r, false),
      onExport: (cfg) => save(JSON.stringify(cfg, null, 2) + "\n", "study-setup.json"),
      onChange: (notice) => announce(notice, !!notice),
    });
    field("new").onclick = () => {
      if (meta) openDraft(null, true);
    };
    field("refresh").onclick = async () => {
      if (mode !== "draft") {
        bootstrap(location.hash.slice(1));
        return;
      }
      const signal = scope.signal;
      try {
        jobs = (await fetchJson("/jobs", { signal, timing: "list" })).data.jobs;
        if (!signal.aborted) {
          renderPicker();
          announce("Study list refreshed.");
        }
      } catch (e) {
        report(e, signal);
      }
    };
    field("selector").onchange = (e) => {
      if (e.target.value) openJob(e.target.value);
    };
    field("duplicate").onclick = () => useConfig(true);
    field("export").onclick = () => useConfig(false);
    field("import").onclick = () => field("import-file").click();
    field("import-file").onchange = (e) => {
      const file = e.target.files[0];
      e.target.value = "";
      importSetup(file);
    };
    field("cancel").onclick = () => command("cancel");
    field("resume").onclick = () => command("resume");
    field("save-index").onclick = () => {
      if (currentIndex) save(currentIndex.index.bytes, "study-" + selected.job_id + "-results.json");
    };
    field("save-manifest").onclick = () => {
      if (currentIndex?.plan) save(currentIndex.plan.bytes, "study-" + selected.job_id + "-manifest.json");
    };
  }
  window.StudyWorkspace = {
    setActive(on, route) {
      if (!on) {
        if (mode) returnToDraft = mode === "draft";
        scope?.abort();
        clearTimeout(pollTimer);
        view?.destroy();
        view = null;
        opening = null;
        mode = "";
        return;
      }
      if (!form) bind();
      const [, id, row, ...rest] = route.split("/");
      if (mode === "job" && selected?.job_id === id && scope && !scope.signal.aborted
        && !rest.length && (!row || /^[a-f0-9]{64}$/.test(row))) {
        trial = row || null;
        view?.select(trial);
        return;
      }
      if (opening === route && mode === "loading") return;
      opening = route;
      bootstrap(route);
    },
  };
})();
