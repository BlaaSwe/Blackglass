/* A published index is sufficient for comparison. Only explicit inspection loads a ledger. */
(() => {
  "use strict";

  const TARGETS = {
    forward_log: "Forward return",
    first_hit: "First hit",
    lowpass_change: "Low-pass change",
  };
  const PAGE_SIZE = 15;
  const HOUR = 3600000;
  const DASH = "—";
  const num = new Intl.NumberFormat("en", { maximumFractionDigits: 2 });
  const rate = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 });
  const fmt = (val, transform = num.format) => (Number.isFinite(val) ? transform(val) : DASH);
  const pct = (val) => fmt(val, rate.format);
  const hours = (val) => fmt(val, (n) => n + " h");
  const leverage = (val) => fmt(val, (n) => n + "×");
  const latency = (val) =>
    fmt(val, (n) => (n === 0 ? "0 ms" : n % HOUR === 0 ? n / HOUR + " h" : num.format(n) + " ms"));
  const title = (val) => TARGETS[val] || val || DASH;
  const stamp = (ms) =>
    Number.isFinite(ms) ? new Date(ms).toISOString().slice(0, 16).replace("T", " ") : DASH;
  const sideName = (value) => ({ "-1": "Short", 0: "Flat", 1: "Long" })[value] || DASH;
  const compact = (val) => (val ? val.slice(0, 12) : DASH);

  function tag(name, text, cls) {
    const node = document.createElement(name);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function button(label, fn, cls) {
    const el = tag("button", label, cls);
    el.type = "button";
    el.addEventListener("click", fn);
    return el;
  }
  function dropdown(label, pairs) {
    const field = tag("label", label);
    const select = tag("select");
    select.setAttribute("aria-label", label);
    for (const [id, text] of pairs) select.add(new Option(text, id));
    field.append(select);
    return [field, select];
  }
  function headingRow(headers) {
    const tr = tag("tr");
    for (const text of headers) {
      const th = tag("th", text);
      th.scope = "col";
      tr.append(th);
    }
    return tr;
  }
  function tableBox(headers, rows, caption) {
    const wrap = tag("div", null, "sr-scroll");
    const table = tag("table", null, "sr-facts");
    table.append(tag("caption", caption, "sr-vh"));
    table.createTHead().append(headingRow(headers));
    const body = table.createTBody();
    for (const vals of rows) {
      const tr = body.insertRow();
      if (vals.length === 1) {
        const group = tag("th", vals[0], "sr-section-label");
        group.colSpan = headers.length;
        tr.append(group);
        continue;
      }
      const label = tag("th", vals[0]);
      label.scope = "row";
      tr.append(label);
      vals.slice(1).forEach((val) => (tr.insertCell().textContent = val ?? DASH));
    }
    wrap.append(table);
    return wrap;
  }
  function details(text, child) {
    const box = tag("details");
    box.append(tag("summary", text), child);
    return box;
  }
  function facts(pairs, hashes = false) {
    const dl = tag("dl", null, hashes ? "sr-values sr-hashes" : "sr-values");
    for (const [key, value] of pairs) dl.append(tag("dt", key), tag("dd", value ?? DASH));
    return dl;
  }
  function mark(name, start) {
    performance.measure("study-results:" + name, { start, end: performance.now() });
  }
  function focusHere(node) {
    node.focus({ preventScroll: true });
    node.scrollIntoView({ block: "nearest", behavior: "instant" });
  }
  function download(blob, name) {
    const url = URL.createObjectURL(blob);
    const link = tag("a");
    link.href = url;
    link.download = name;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  function equalJson(a, b) {
    if (a === b) return true;
    if (!a || !b || typeof a !== "object" || typeof b !== "object" || Array.isArray(a) !== Array.isArray(b))
      return false;
    const keys = Object.keys(a);
    return (
      keys.length === Object.keys(b).length && keys.every((k) => Object.hasOwn(b, k) && equalJson(a[k], b[k]))
    );
  }
  async function verifiedDigest(response, raw, label) {
    const expected = response.headers.get("X-Content-SHA256");
    if (!/^[\da-f]{64}$/i.test(expected || "")) throw new Error("Missing file digest on the " + label + " response.");
    const digest = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", raw)),
      b => b.toString(16).padStart(2, "0")).join("");
    if (digest !== expected.toLowerCase()) throw new Error(label + " file checksum differs from the response digest.");
    return digest;
  }

  const fillNames = { next_bar_open: "Next bar open", historical_bid_ask: "Historical bid/ask" };
  const fillPrice = new Intl.NumberFormat("en", { maximumFractionDigits: 6 }).format;
  const utcUs = (us) => Number.isSafeInteger(us)
    ? new Date(Math.floor(us / 1000)).toISOString().slice(0, -1).replace("T", " ") +
      String(us % 1000).padStart(3, "0")
    : DASH;

  function fillComparison(job, trial, linkedTrial) {
    const body = tag("div", null, "sr-trace sr-fill-view");
    const panel = details("Compare execution fills", body);
    panel.id = "study-fill-comparison";
    const status = tag("p", null, "sr-help");
    status.setAttribute("role", "status");
    const query = new URLSearchParams(location.search);
    const linked = linkedTrial === trial.trial_id && query.get("fills") === "1";
    let request, observer, palette, loaded = false;
    body.append(status);

    function show(data) {
      const { rows, bars, quote_source: source } = data;
      const paired = rows.filter(r => r.historical_bid_ask.status === "filled");
      const dates = [...new Set(source.intervals.map(i => stamp(i.start_us / 1000).slice(0, 10)))];
      status.textContent = paired.length + " of " + rows.length + " decision-driven legs have both fills.";
      if (source.intervals.length)
        status.textContent += " Quotes cover " + source.intervals.length + " sampled UTC windows.";
      if (source.status === "no_overlap") status.textContent += " This fold has no historical quote coverage.";
      if (source.status === "incompatible_market") status.textContent += " The quote tape is for a different market.";
      if (source.status === "not_installed") status.textContent += " The historical quote tape is unavailable.";
      if (!rows.length) return;
      const head = tag("div", null, "sr-fill-tools");
      const [modelLabel, model] = dropdown("Fill model", [["both", "Compare both"], ...Object.entries(fillNames)]);
      const [signalLabel, signal] = dropdown("Decision and order leg", []);
      const legLabel = r => stamp(r.decision_ms) + " · " + r.order_side + " · " + r.position_side + " " + r.action;
      for (const [label, items] of [["Both models filled", paired],
        ["Without a historical fill", rows.filter(r => r.historical_bid_ask.status !== "filled")]]) {
        if (!items.length) continue;
        const group = tag("optgroup");
        group.label = label;
        items.forEach(r => group.append(new Option(legLabel(r), r.leg_index)));
        signal.append(group);
      }
      const linkLeg = linked && query.has("leg") ? query.get("leg") : null;
      const requested = rows.find(r => String(r.leg_index) === linkLeg);
      if (linkLeg !== null && !requested) status.textContent += " The linked leg is unavailable. Showing the first available comparison.";
      const initial = requested || paired[0] || rows[0];
      signal.value = String(initial.leg_index);
      const plot = tag("div", null, "sr-fill-plot");
      const info = tag("div", null, "sr-fill-info");
      const header = tag("div", null, "sr-bar");
      const link = tag("a", "Link to this fill");
      header.append(tag("h5", "BTCUSDT USD-M perpetual · hourly mark"), link);
      const legend = tag("p", null, "sr-fill-legend sr-help");
      const markLabel = tag("span", "Hourly mark", "sr-key-mark");
      const decisionLabel = tag("span", "Decision", "sr-key-decision");
      const nextLabel = tag("span", "Next bar open", "sr-key-next");
      const quoteLabel = tag("span", "Historical bid/ask", "sr-key-quote");
      legend.append(markLabel, decisionLabel, nextLabel, quoteLabel);
      const { markEntry, chosenColor } = QuantCharts;
      const colorEntries = [markEntry,
        { key: "fill.next_bar_open", label: fillNames.next_bar_open, fallback: "#e4b574" },
        { key: "fill.historical_bid_ask", label: fillNames.historical_bid_ask, fallback: "#91b5d3" }];
      const colorVars = ["--chart-mark", "--fill-open", "--fill-quote"];
      function colors() {
        colorEntries.forEach((v, i) => body.style.setProperty(colorVars[i], chosenColor(v.key, v.fallback)));
      }
      palette = QuantCharts.colorControls(() => colorEntries, colors);
      colors();
      head.append(modelLabel, signalLabel, palette.toggle);
      const assumptions = details("Fill assumptions and quote coverage", facts([
          ["Market orders", "Same order leg and BTC quantity. Decision-driven entries and exits only."],
          ["Next bar open", "Verified trial fill including " + fmt(data.slippage_bps) + " bps modeled slippage."],
          ["Historical bid/ask", "First observed quote strictly after eligibility, within 5 seconds and the recorded window. Buy at ask, sell at bid, subject to displayed size."],
          ["Fee per fill", fmt(data.fee_bps) + " bps on both models. The quote supplies the historical spread."],
          ["Decision delay", latency(data.latency_ms)],
          ["Quote source", source.label],
          ["Sampled UTC dates", dates.join(", ") || DASH],
          ["Quote revision", source.revision],
        ], true));
      if (source.intervals.length) {
        const bounds = tag("details");
        bounds.append(tag("summary", "Quote window boundaries (UTC)"));
        bounds.addEventListener("toggle", () => {
          if (bounds.open && bounds.childElementCount === 1)
            bounds.append(tableBox(["From (inclusive)", "To (exclusive)"],
              source.intervals.map(w => [utcUs(w.start_us), utcUs(w.end_us)]), "Verified UTC quote windows"));
        });
        assumptions.append(bounds);
      }
      body.append(head, palette.panel, header, plot, legend, info, assumptions);

      function render() {
        const row = rows.find(r => String(r.leg_index) === signal.value);
        const open = row.next_bar_open, quote = row.historical_bid_ask;
        const available = quote.status === "filled";
        const showOpen = model.value !== "historical_bid_ask", showQuote = model.value !== "next_bar_open";
        const fillLink = new URL(location.href);
        fillLink.searchParams.set("fills", "1");
        fillLink.searchParams.set("leg", row.leg_index);
        fillLink.hash = "experiments/" + job.job_id + "/" + trial.trial_id;
        link.href = fillLink.href;
        nextLabel.hidden = !showOpen;
        quoteLabel.hidden = !showQuote;
        const clocks = [row.decision_ms, open.time_ms, ...(available ? [quote.time_us / 1000] : [])];
        const earliest = Math.min(...clocks), latest = Math.max(...clocks);
        const start = Math.max(Math.floor(earliest / HOUR) * HOUR - 3 * HOUR,
          Math.min(earliest, bars[0]?.[0] ?? earliest));
        const end = Math.max(start + HOUR, Math.min(Math.ceil(latest / HOUR) * HOUR + 3 * HOUR,
          Math.max(latest, bars.at(-1)?.[0] ?? latest)));
        const market = bars.filter(b => b[0] >= start && b[0] <= end && Number.isFinite(b[1]));
        // Keep axes fixed when toggling models so differences can be seen in place.
        const prices = [...market.map(b => b[1]), open.price, ...(available ? [quote.price] : [])];
        const low = Math.min(...prices), high = Math.max(...prices);
        const pad = Math.max((high - low) * 0.1, 0.1);
        const width = Math.max(240, plot.clientWidth), left = 64, right = width - 18;
        const x = t => left + (t - start) / (end - start) * (right - left);
        const y = p => 138 - (p - low + pad) / (high - low + 2 * pad) * 126;
        const ns = "http://www.w3.org/2000/svg";
        const svg = document.createElementNS(ns, "svg");
        svg.setAttribute("viewBox", "0 0 " + width + " 168");
        svg.setAttribute("role", "group");
        svg.setAttribute("aria-label", "BTC perpetual hourly mark and model fills for " + legLabel(row) + " UTC");
        svg.dataset.selectionDecisionMs = row.decision_ms;
        svg.dataset.legIndex = row.leg_index;
        function shape(type, attrs, value) {
          const el = document.createElementNS(ns, type);
          Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, v));
          if (value != null) el.textContent = value;
          svg.append(el);
          return el;
        }
        for (const p of new Set([low, high])) {
          shape("line", { x1: left, x2: right, y1: y(p), y2: y(p), class: "sr-gridline" });
          shape("text", { x: left - 6, y: y(p) + 4, "text-anchor": "end" }, num.format(p));
        }
        for (const [t, anchor] of [[start, "start"], [row.decision_ms, "middle"], [end, "end"]]) {
          if (anchor === "middle" && (x(t) - left < 60 || right - x(t) < 60)) continue;
          shape("text", { x: x(t), y: 157, "text-anchor": anchor }, stamp(t).slice(11) + (anchor === "end" ? "Z" : ""));
        }
        shape("line", { x1: x(row.decision_ms), x2: x(row.decision_ms), y1: 8, y2: 138, class: "sr-fill-clock" });
        const path = market.map(([t, p], i) =>
          (i && t - market[i-1][0] === HOUR ? "L" : "M") + x(t) + "," + y(p)).join(" ");
        shape("path", { d: path, class: "sr-priceline" });
        market.forEach(([t, p]) => shape("circle", { cx: x(t), cy: y(p), r: 1.8, class: "sr-pricedot" }));
        const samples = [];
        if (showOpen) samples.push(["next_bar_open", open.time_ms * 1000, open.price, open.fee]);
        if (showQuote) samples.push(available
          ? ["historical_bid_ask", quote.time_us, quote.price, quote.fee]
          : ["historical_bid_ask", null, null, null]);
        const table = tableBox(["Fill model", "Fill time (UTC)", "Price (USDT)", "Fee (USDT)"],
          samples.map(([key, us, price, fee]) => [fillNames[key],
            key === "historical_bid_ask" && !available ? quote.status.replaceAll("_", " ") : utcUs(us),
            fmt(price, fillPrice), fmt(fee, fillPrice)]), "Model comparison for the selected order leg");
        const tr = Array.from(table.querySelectorAll("tbody tr"));
        samples.forEach(([key, us, p], i) => {
          tr[i].dataset.fillRow = key;
          if (!Number.isFinite(us) || !Number.isFinite(p)) return;
          const cx = x(us / 1000), cy = y(p);
          const symbol = key === "next_bar_open"
            ? shape("rect", { x: cx-7, y: cy-7, width: 14, height: 14, class: "sr-fill-open" })
            : shape("circle", { cx, cy, r: 4, class: "sr-fill-quote" });
          // Opposite hit regions keep coincident fills independently clickable without shifting their prices.
          const hit = shape("rect", { x: key === "next_bar_open" ? cx-19 : cx+4,
            y: cy-9, width: 15, height: 18, fill: "transparent" });
          const marker = shape("g", { cursor: "pointer" });
          marker.append(hit, symbol);
          const label = fillNames[key] + " · " + utcUs(us) + " UTC · " + fillPrice(p) + " USDT";
          const tooltip = document.createElementNS(ns, "title");
          tooltip.textContent = label;
          marker.append(tooltip);
          marker.setAttribute("aria-label", label);
          marker.setAttribute("tabindex", "0");
          marker.setAttribute("role", "button");
          marker.dataset.fillModel = key;
          marker.dataset.fillTimeUs = us;
          marker.dataset.fillPrice = p;
          marker.dataset.legIndex = row.leg_index;
          const inspect = () => tr.forEach((el, n) => el.classList.toggle("sr-fill-selected", i === n));
          marker.addEventListener("focus", inspect);
          marker.addEventListener("click", inspect);
          marker.addEventListener("keydown", e => {
            if (e.key === "Enter" || e.key === " ") { e.preventDefault(); inspect(); }
          });
        });
        plot.replaceChildren(svg);
        const context = tag("p", row.order_side.toUpperCase() + " " + fillPrice(row.quantity) + " BTC · " +
          row.position_side + " " + row.action + " · eligible " + utcUs(row.eligible_from_ms * 1000) + " UTC", "sr-fill-order");
        info.replaceChildren(context, table);
        if (showOpen && Number.isFinite(open.reference_price))
          info.append(tag("p", "Traded open " + fillPrice(open.reference_price) +
            " USDT before " + fmt(data.slippage_bps) + " bps modeled slippage.", "sr-help"));
        if (showOpen && showQuote && available && open.price > 0) {
          const extra = (quote.price - open.price) * (row.order_side === "buy" ? 1 : -1);
          const gap = extra === 0 ? "Same fill price." : "Historical fill was " +
            fillPrice(Math.abs(extra / open.price) * 10000) + " bps " + (extra > 0 ? "worse" : "better") +
            " for this " + row.order_side + ".";
          info.append(tag("p", gap, "sr-help"));
        }
        if (showQuote && Number.isFinite(quote.bid) && Number.isFinite(quote.ask))
          info.append(tag("p", "Bid " + fillPrice(quote.bid) + " / ask " + fillPrice(quote.ask) +
            " USDT · displayed " + (row.order_side === "buy" ? "ask" : "bid") + " size " +
            fillPrice(quote.quoted_size) + " BTC" + (Number.isFinite(quote.available_size) && quote.available_size < quote.quoted_size
              ? " · remaining after earlier legs " + fillPrice(quote.available_size) + " BTC" : ""), "sr-help"));
        if (row.quantity_from_later_open)
          info.append(tag("p", "Quantity comes from the later bar-open fill. The quote comparison holds that size fixed.", "sr-caution"));
      }
      model.addEventListener("change", render);
      signal.addEventListener("change", render);
      render();
      let width = plot.clientWidth;
      observer = new ResizeObserver(() => {
        if (width !== plot.clientWidth && plot.clientWidth) { width = plot.clientWidth; render(); }
      });
      observer.observe(plot);
    }

    async function load() {
      if (!panel.open || loaded || request) return;
      const controller = new AbortController();
      request = controller;
      status.textContent = "Loading decision fills and quote coverage…";
      try {
        const res = await fetch("/api/research/jobs/" + encodeURIComponent(job.job_id) +
          "/fill-comparison/" + encodeURIComponent(trial.replay_id), { signal: controller.signal, cache: "no-store" });
        if (!res.ok) {
          const error = await res.json().catch(() => ({}));
          throw new Error(error.error?.message || error.error || "Request failed (" + res.status + ").");
        }
        const bytes = await res.arrayBuffer();
        await verifiedDigest(res, bytes, "Fill comparison");
        const data = JSON.parse(new TextDecoder().decode(bytes));
        if (data.schema_version !== 1 || data.job_id !== job.job_id || data.trial_id !== trial.trial_id ||
            data.replay_id !== trial.replay_id || data.ledger_sha256 !== trial.ledger_sha256 ||
            data.results_sha256 !== job.results_sha256)
          throw new Error("Fill evidence differs from the selected published trial. Refresh the study.");
        if (controller.signal.aborted) return;
        show(data);
        loaded = true;
      } catch (e) {
        if (!controller.signal.aborted) status.textContent = "Fill comparison unavailable. " + e.message +
          " Reopen to retry.";
      } finally { if (request === controller) request = null; }
    }
    panel.addEventListener("toggle", load);
    if (linked) panel.open = true;
    return { panel, destroy() { request?.abort(); observer?.disconnect(); palette?.destroy(); } };
  }

  function evidenceChart(ledger, trial, host, onCleanup) {
    const region = tag("section", null, "sr-trace");
    const curves = ledger.equity_curve || [];
    const clocks = ledger.order_clock || [];
    const begin = Date.parse(trial.dates.start);
    const end = Date.parse(trial.dates.end);
    const days = [];
    for (let ms = begin; ms < end; ms += 24 * HOUR) days.push([String(ms), stamp(ms).slice(0, 10)]);
    if (!days.length || !curves.length) return tag("p", "This ledger has no dated price observations.");

    const head = tag("div", null, "sr-bar");
    const [label, day] = dropdown("Evidence date (UTC)", days);
    const { markEntry, stateEntry, chosenColor } = QuantCharts;
    const updateMark = () => region.style.setProperty("--chart-mark", chosenColor(markEntry.key, markEntry.fallback));
    const palette = QuantCharts.colorControls(
      () => [markEntry, ...["long", "flat", "short"].map(stateEntry)],
      updateMark,
    );
    updateMark();
    head.append(tag("h4", "BTC mark, issued orders and held positions"), label, palette.toggle);
    const plot = tag("div");
    const events = tag("div");
    region.append(head, palette.panel, plot, events);
    let width = Math.max(254, Math.floor(host.clientWidth));
    function render() {
      const start = Number(day.value),
        stop = Math.min(end, start + 24 * HOUR);
      const bars = curves.filter(
        (b) => b.close_ms >= start && b.close_ms <= stop && Number.isFinite(b.mark_close),
      );
      const clock = clocks.filter((x) => x.decision_ms >= start && x.decision_ms < stop);
      const requested = new Map(
        clocks.filter((c) => c.decision_ms >= start && c.decision_ms <= stop).map((c) => [c.decision_ms, c]),
      );
      const held = new Map(bars.map((b) => [b.close_ms, b]));
      const times = [...new Set([...held.keys(), ...requested.keys()])].sort((a, b) => a - b);
      plot.replaceChildren();
      events.replaceChildren();
      if (!bars.length) {
        plot.append(tag("p", "No observed hourly closes on this date."));
        return;
      }
      const low = Math.min(...bars.map((b) => b.mark_close)),
        high = Math.max(...bars.map((b) => b.mark_close));
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("viewBox", "0 0 " + width + " 170");
      svg.setAttribute("role", "img");
      svg.setAttribute(
        "aria-label",
        "BTC hourly mark close in USDT, requested side at decision time, and position at close for " +
          stamp(start).slice(0, 10) +
          ". Accessible hourly evidence follows.",
      );
      function shape(type, attrs, value) {
        const node = document.createElementNS(svg.namespaceURI, type);
        for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
        if (value != null) node.textContent = value;
        svg.append(node);
      }
      const left = 54,
        right = width - 24;
      const x = (t) => left + ((t - start) / (stop - start)) * (right - left);
      const pad = Math.max((high - low) * 0.06, 0.1);
      const y = (price) => 86 - ((price - low + pad) / (high - low + 2 * pad)) * 66;
      for (const price of low === high ? [low] : [low, high]) {
        shape("line", { x1: left, x2: right, y1: y(price), y2: y(price), class: "sr-gridline" });
        shape("text", { x: 49, y: y(price) + 4, "text-anchor": "end" }, num.format(Math.round(price)));
      }
      let prev = null,
        path = "";
      for (const bar of bars) {
        path +=
          (prev && prev.close_ms === bar.bar_open_ms ? "L" : "M") +
          x(bar.close_ms) +
          " " +
          y(bar.mark_close) +
          " ";
        prev = bar;
        shape("circle", { cx: x(bar.close_ms), cy: y(bar.mark_close), r: 1.8, class: "sr-pricedot" });
      }
      shape("path", { d: path, class: "sr-priceline" });
      // Mark observations at their exact clocks. The preceding close and next decision can share a timestamp.
      const cellWidth = Math.min(22, Math.max(4, (right - left) / 24 - 2));
      function glyph(ms, side, centerY) {
        const label = sideName(side),
          px = x(ms);
        const char = side === 1 ? "+" : side === -1 ? "−" : side === 0 ? "0" : "○";
        if (label !== DASH)
          shape("rect", {
            x: px - cellWidth / 2,
            y: centerY - 8,
            width: cellWidth,
            height: 16,
            class: "sr-cell-" + label.toLowerCase(),
          });
        shape(
          "text",
          { x: px, y: centerY + 4, "text-anchor": "middle", class: "sr-side", "data-time-ms": ms },
          char,
        );
      }
      shape("text", { x: 2, y: 107 }, "Issued");
      shape("text", { x: 2, y: 131 }, "Held");
      for (const ms of times) {
        glyph(ms, requested.get(ms)?.side, 103);
        glyph(ms, held.get(ms)?.side, 127);
      }
      for (let h = 0; h <= 24; h += 6)
        shape(
          "text",
          { x: x(start + h * HOUR), y: 157, "text-anchor": "middle" },
          String(h).padStart(2, "0") + ":00",
        );
      const frame = tag("div", null, "sr-plot-frame");
      frame.append(svg);
      plot.append(
        frame,
        tag(
          "p",
          "Price is the hourly BTC mark close in USDT. Issued shows the order at its decision time. Held shows the position at the just-ended bar’s close. + long, − short, 0 flat, ○ no observation. All times UTC.",
          "sr-help",
        ),
      );
      events.append(
        details(
          "Hourly prices, orders and close positions",
          tableBox(
            ["Time (UTC)", "BTC mark (USDT)", "Issued", "Held at close"],
            times.map((ms) => [
              stamp(ms),
              fmt(held.get(ms)?.mark_close),
              requested.has(ms) ? sideName(requested.get(ms).side) : "No order",
              held.has(ms) ? sideName(held.get(ms).side) : "No close",
            ]),
            "Evidence at each observation clock, including the closing midnight.",
          ),
        ),
      );
      const clockRows = clock.map((c) => [
        stamp(c.decision_ms),
        sideName(c.side),
        stamp(c.feature_max_available_ms),
        stamp(c.eligible_from_ms),
        stamp(c.fill_open_ms),
        c.exchange_sequence_unverified ? "Unverified tie" : "Distinct times",
      ]);
      if (clockRows.length)
        events.append(
          details(
            "Decision clock · " + clockRows.length + " orders",
            tableBox(
              ["Decision (UTC)", "Order", "Features available", "Eligible from", "Mapped open", "Ordering"],
              clockRows,
              "Order clock. Mapped open is an execution opportunity and can yield no fill.",
            ),
          ),
        );
      const fills = (ledger.fills || []).filter(
        (f) =>
          f.time_ms >= start &&
          (f.time_ms < stop || (f.phase === "close" && f.time_ms === end && end === stop)),
      );
      const fillRows = fills.map((f) => [
        stamp(f.time_ms),
        f.time_exact === false ? stamp(f.latest_ms) : "Exact",
        f.action,
        sideName(f.side),
        fmt(f.fill_price),
        fmt(f.fee),
        fmt(f.slippage),
        f.reason,
      ]);
      events.append(
        details(
          "Executed fills · " + fills.length,
          fillRows.length
            ? tableBox(
                [
                  "Time (UTC)",
                  "Latest possible",
                  "Action",
                  "Position",
                  "Price",
                  "Fee (USDT)",
                  "Slippage (USDT)",
                  "Reason",
                ],
                fillRows,
                "Executed fills in the selected UTC day.",
              )
            : tag("p", "No fills on this UTC date."),
        ),
      );
    }
    day.addEventListener("change", render);
    render();
    const observer = new ResizeObserver(() => {
      const newWidth = Math.max(254, Math.floor(host.clientWidth));
      if (newWidth !== width) {
        width = newWidth;
        render();
      }
    });
    observer.observe(host);
    onCleanup(() => {
      observer.disconnect();
      palette.destroy();
    });
    return region;
  }

  function mount(host, { job, results, manifest, trialId = null, onSelect, announce } = {}) {
    const root = tag("div", null, "study-results");
    const runs = Array.isArray(results?.runs) ? results.runs : [];
    const proposals = results?.proposals || [];
    const entries = runs.map((r, i) => ({
      r,
      n: i + 1,
      opt: proposals[r.proposal_index]?.options || {},
      proposal: proposals[r.proposal_index] || null,
    }));
    const byId = new Map(entries.map((item) => [item.r.trial_id, item]));
    const pins = results?.input_revisions || manifest?.pins || {};
    const profile = results?.base_profile || manifest?.base_profile || {};
    const picks = [];
    let active = null,
      pending = null,
      updateScore = null,
      cleanChart = null,
      fillView = null,
      page = 0,
      order = "n",
      down = false,
      disposed = false;
    const header = tag("div", null, "sr-bar");
    header.append(tag("h3", "Trial results"));
    const count = tag("span", "", "sr-range");
    header.append(count);
    const toolbox = tag("div", null, "sr-tools");
    const allOptions = (key, values, print) => [
      ["", "All " + key],
      ...[...new Set(values.filter(Boolean))].sort().map((v) => [v, print(v)]),
    ];
    const [targetLabel, target] = dropdown(
      "Filter target",
      allOptions(
        "targets",
        runs.map((r) => r.target),
        title,
      ),
    );
    const [foldLabel, fold] = dropdown(
      "Filter fold",
      allOptions(
        "folds",
        runs.map((r) => r.dates?.start),
        (v) => v,
      ),
    );
    const [stateLabel, state] = dropdown(
      "Filter state",
      allOptions(
        "states",
        runs.map((r) => r.state),
        (v) => v,
      ),
    );
    const [cohortLabel, cohort] = dropdown("Predictive cohort", [
      ["matched", "Matched across targets"],
      ["own", "Target-specific"],
    ]);
    const searchLabel = tag("label", "Search trials");
    const search = tag("input");
    search.type = "search";
    search.placeholder = "Trial or replay ID";
    searchLabel.append(search);
    toolbox.append(targetLabel, foldLabel, stateLabel, cohortLabel, searchLabel);
    const note = tag("p", "", "sr-help");
    const scroll = tag("div", null, "sr-scroll sr-index");
    scroll.tabIndex = 0;
    scroll.setAttribute("role", "region");
    scroll.setAttribute("aria-label", "Trial index, horizontally scrollable");
    const table = tag("table");
    table.append(
      tag(
        "caption",
        "Published trial index. Select two rows to compare or inspect a trial for its evidence.",
        "sr-vh",
      ),
    );
    const thRow = table.createTHead().insertRow();
    const body = table.createTBody();
    const score = (item) => item.r.predictive?.[cohort.value] || {};
    const columns = [
      ["pick", "Compare"],
      ["n", "Trial"],
      ["target", "Target"],
      ["start", "Fold start"],
      ["h", "Horizon"],
      ["lev", "Leverage"],
      ["delay", "Delay"],
      ["scoreN", "Scored"],
      ["acc", "Balanced accuracy"],
      ["fills", "Fills"],
      ["state", "State"],
    ];
    const values = {
      n: (e) => e.n,
      target: (e) => title(e.r.target),
      start: (e) => e.r.dates?.start,
      h: (e) => e.r.horizon_bars,
      lev: (e) => e.opt.leverage,
      delay: (e) => e.opt.latency_ms,
      scoreN: (e) => score(e).n,
      acc: (e) => score(e).balanced_accuracy,
      fills: (e) => e.r.summary?.fill_count,
      state: (e) => e.r.state,
    };
    const format = { h: hours, lev: leverage, delay: latency, scoreN: fmt, acc: pct, fills: fmt };
    for (const [key, text] of columns) {
      const th = tag("th");
      th.scope = "col";
      th.dataset.key = key;
      if (key === "pick") th.textContent = text;
      else {
        const sorter = button(
          text,
          () => {
            down = order === key ? !down : false;
            order = key;
            page = 0;
            draw();
          },
          "sr-sort",
        );
        sorter.setAttribute("aria-label", text);
        th.append(sorter);
      }
      thRow.append(th);
    }
    scroll.append(table);
    const nav = tag("div", null, "sr-pager");
    const back = button("Previous", () => {
      page--;
      draw();
    });
    const next = button("Next", () => {
      page++;
      draw();
    });
    const pages = tag("span");
    const compareJump = button("View comparison", () => focusHere(compareTitle));
    nav.append(back, pages, next, compareJump);
    const compare = tag("section", null, "sr-compare");
    compare.hidden = true;
    const compareTitle = tag("h4", "Trial comparison");
    compareTitle.tabIndex = -1;
    const inspection = tag("section", null, "sr-inspection");
    inspection.hidden = true;
    const live = tag("span", "", "sr-vh");
    live.setAttribute("role", "status");
    function say(text) {
      if (announce) announce(text);
      else live.textContent = text;
    }
    function draw() {
      const startTime = performance.now(),
        query = search.value.trim().toLowerCase();
      const found = entries.filter(
        (e) =>
          (!target.value || e.r.target === target.value) &&
          (!fold.value || e.r.dates?.start === fold.value) &&
          (!state.value || e.r.state === state.value) &&
          (!query ||
            [
              String(e.n),
              e.r.trial_id,
              e.r.replay_id,
              e.r.proposal_id,
              e.r.fit_id,
              e.r.target,
              title(e.r.target),
            ].some((v) => v?.toLowerCase().includes(query))),
      );
      found.sort((a, b) => {
        const va = values[order](a),
          vb = values[order](b);
        if (va == null || vb == null) return (va == null) - (vb == null) || a.n - b.n;
        const diff = (va > vb) - (va < vb);
        return (down ? -diff : diff) || a.n - b.n;
      });
      const pageCount = Math.max(1, Math.ceil(found.length / PAGE_SIZE));
      page = Math.max(0, Math.min(pageCount - 1, page));
      const fragment = document.createDocumentFragment();
      for (const e of found.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE)) {
        const tr = tag("tr");
        tr.classList.toggle("sr-current", active === e.r.trial_id);
        const checkbox = tag("input");
        checkbox.type = "checkbox";
        checkbox.dataset.compare = e.r.trial_id;
        checkbox.setAttribute("aria-label", "Compare trial " + e.n);
        checkbox.checked = picks.includes(e.r.trial_id);
        checkbox.disabled = !checkbox.checked && picks.length === 2;
        checkbox.addEventListener("change", () => toggle(e.r.trial_id));
        tr.insertCell().append(checkbox);
        const inspect = button(
          "#" + e.n,
          () => {
            select(e.r.trial_id, true);
          },
          "sr-inspect",
        );
        inspect.dataset.inspect = e.r.trial_id;
        inspect.setAttribute(
          "aria-label",
          "Inspect trial " + e.n + ", " + title(e.r.target) + ", " + (e.r.dates?.start || ""),
        );
        tr.insertCell().append(inspect);
        for (const [key] of columns.slice(2)) {
          const v = values[key](e),
            td = tr.insertCell();
          td.textContent = (format[key] ? format[key](v) : v) ?? DASH;
          if (key === "target") td.className = "sr-target";
          if (key === "state" && e.r.reason) td.title = e.r.reason;
        }
        fragment.append(tr);
      }
      if (!found.length) {
        const tr = tag("tr"),
          td = tr.insertCell();
        td.colSpan = columns.length;
        td.textContent = runs.length
          ? "No trials match these filters."
          : results?.error || "No trial results are available.";
        fragment.append(tr);
      }
      body.replaceChildren(fragment);
      for (const h of thRow.cells) {
        if (h.dataset.key === order) h.setAttribute("aria-sort", down ? "descending" : "ascending");
        else h.removeAttribute("aria-sort");
      }
      count.textContent =
        found.length === runs.length
          ? num.format(runs.length) + " trials"
          : num.format(found.length) + " of " + num.format(runs.length) + " trials";
      pages.textContent = "Page " + (page + 1) + " of " + pageCount;
      back.disabled = page === 0;
      next.disabled = page >= pageCount - 1;
      compareJump.hidden = picks.length === 0;
      note.textContent =
        cohort.value === "matched"
          ? "Matched scores use hours with scorable outcomes for all three targets in the same fold and horizon."
          : "Target-specific scores use each target’s available outcomes. Sample sizes can differ.";
      mark("table", startTime);
    }
    function scoreRows(e) {
      const s = score(e);
      return [
        ["Scored decisions", fmt(s.n)],
        ["Balanced accuracy", pct(s.balanced_accuracy)],
        ["EMA balanced accuracy", pct(s.ema_balanced_accuracy)],
        ["Direction accuracy", pct(s.direction_accuracy)],
        ["Out-of-sample R²", fmt(s.oos_r2_vs_train_mean, (n) => n.toFixed(3))],
      ];
    }
    function identity(e) {
      return [
        ["Trial ID", e.r.trial_id],
        ["Proposal ID", e.r.proposal_id],
        ["Fold ID", e.r.fold_id],
        ["Fit ID", e.r.fit_id],
        ["Training decision IDs · SHA-256", e.r.training_ids_sha256],
        ["Replay ID", e.r.replay_id],
        ["Native ledger · SHA-256", e.r.ledger_sha256],
      ];
    }
    function differences(e) {
      const r = e.r,
        s = r.summary || {},
        opt = e.opt;
      return [
        ["Target and evaluation window"],
        ["Target", title(r.target)],
        ["Horizon", hours(r.horizon_bars)],
        ["Fit cutoff (UTC)", r.dates?.fit],
        ["Evaluation start (UTC)", r.dates?.start],
        ["Evaluation end (exclusive)", r.dates?.end],
        ["Training decisions", fmt(r.n_train)],
        ["Predictive score · " + cohort.selectedOptions[0].text],
        ...scoreRows(e),
        ["Execution assumptions"],
        ["Leverage", leverage(opt.leverage)],
        ["Decision delay", latency(opt.latency_ms)],
        ["Fee per fill (bps)", fmt(opt.fee_bps)],
        ["Slippage per fill (bps)", fmt(opt.slippage_bps)],
        ["Replay accounting"],
        ["State", r.state],
        ["Fills", fmt(s.fill_count)],
        ["Fees (USDT)", fmt(s.fees)],
        ["Slippage (USDT)", fmt(s.slippage)],
        ["Signed funding (USDT)", fmt(s.funding)],
        ["Long net P&L (USDT)", fmt(s.by_side?.long?.net_pnl)],
        ["Short net P&L (USDT)", fmt(s.by_side?.short?.net_pnl)],
        ["Net P&L (USDT)", fmt(s.net_pnl)],
        ["Maximum drawdown", pct(s.max_drawdown)],
        ["Provenance"],
        ["Fit ID", compact(r.fit_id)],
        ["Replay ID", compact(r.replay_id)],
      ];
    }
    function drawCompare() {
      const started = performance.now();
      compare.hidden = !picks.length;
      compare.replaceChildren(compareTitle);
      if (!picks.length) return;
      const selected = picks.map((id) => byId.get(id));
      const row = tag("div", null, "sr-bar sr-picked");
      for (const e of selected)
        row.append(
          button("Remove trial " + e.n, () => {
            toggle(e.r.trial_id);
            if (compare.hidden) focusHere(scroll);
            else focusHere(compareTitle);
          }),
        );
      compare.append(row);
      if (picks.length < 2)
        compare.append(
          tag(
            "p",
            "Select one more trial in the index to compare its fold, scores and execution assumptions.",
          ),
        );
      else {
        const [a, b] = selected,
          av = differences(a),
          bv = differences(b);
        if (
          a.r.dates?.start !== b.r.dates?.start ||
          a.r.dates?.end !== b.r.dates?.end ||
          a.r.horizon_bars !== b.r.horizon_bars
        )
          compare.append(
            tag(
              "p",
              "These trials use different time windows or horizons. Their scored decisions can differ even with the matched cohort selected.",
              "sr-caution",
            ),
          );
        compare.append(
          tableBox(
            ["Measure", "Trial " + a.n, "Trial " + b.n],
            av.map((values, i) => (values.length === 1 ? values : [...values, bv[i][1]])),
            "Compared trial settings and results",
          ),
        );
      }
      mark("compare", started);
    }
    function toggle(id) {
      const index = picks.indexOf(id);
      if (index >= 0) picks.splice(index, 1);
      else if (picks.length < 2) picks.push(id);
      draw();
      drawCompare();
      body.querySelector('[data-compare="' + CSS.escape(id) + '"]')?.focus({ preventScroll: true });
      say(picks.length + " of two trials selected for comparison.");
    }
    function abort() {
      if (pending) pending.abort();
      pending = null;
    }
    function select(id, user = false) {
      abort();
      fillView?.destroy();
      fillView = null;
      cleanChart?.();
      cleanChart = null;
      updateScore = null;
      active = byId.has(id) ? id : null;
      const item = byId.get(id);
      inspection.hidden = !id;
      inspection.replaceChildren();
      for (const btn of body.querySelectorAll("[data-inspect]"))
        btn.closest("tr").classList.toggle("sr-current", btn.dataset.inspect === active);
      if (!id) return;
      if (!item) {
        inspection.append(tag("p", "This trial ID does not appear in the selected job."));
        return;
      }
      const started = performance.now(),
        { r, opt } = item,
        s = r.summary || {};
      const top = tag("div", null, "sr-bar");
      const name = tag("h4", "Trial " + item.n + " · " + title(r.target));
      name.tabIndex = -1;
      top.append(
        name,
        button("Back to trials", () => {
          const btn = Array.from(body.querySelectorAll("[data-inspect]")).find(
            (el) => el.dataset.inspect === id,
          );
          focusHere(btn || scroll);
        }),
      );
      inspection.append(
        top,
        tag(
          "p",
          (r.dates?.start || DASH) +
            " through " +
            (r.dates?.end || DASH) +
            " (exclusive), UTC · " +
            (results?.period_role || manifest?.period_role || "Period role unavailable"),
          "sr-help",
        ),
      );
      if (r.reason) inspection.append(tag("p", r.state + " · " + r.reason, "sr-caution"));
      if (r.state === "completed" && r.replay_id && r.ledger_sha256) {
        fillView = fillComparison(job, r, trialId);
        inspection.append(fillView.panel);
      }
      const columns = tag("div", null, "sr-detail-grid");
      const science = tag("div"),
        assumptions = tag("div");
      updateScore = () => {
        const data = score(item),
          expanded = science.querySelector("details")?.open;
        const units = r.target === "first_hit" ? "class units" : "log-return units";
        const errorMeasure = (v) => fmt(v, (n) => Number(n.toPrecision(4)).toString());
        science.replaceChildren(
          tag("h5", "Predictive score"),
          facts([
            ["Cohort", cohort.selectedOptions[0].text],
            ["Training decisions", fmt(r.n_train)],
            ...scoreRows(item),
            ["MAE (" + units + ")", errorMeasure(data.mae)],
            ["RMSE (" + units + ")", errorMeasure(data.rmse)],
          ]),
        );
        if (Array.isArray(data.confusion_true_by_order)) {
          const names = ["Short", "Flat", "Long"];
          const matrix = details(
            "Actual class by issued order",
            tableBox(
              ["Actual class", "Short order", "Flat order", "Long order"],
              data.confusion_true_by_order.map((row, i) => [names[i], ...row.map((v) => fmt(v))]),
              "Count of orders for each actual class in the selected scoring cohort.",
            ),
          );
          matrix.open = Boolean(expanded);
          science.append(matrix);
        }
      };
      updateScore();
      assumptions.append(
        tag("h5", "Replay assumptions"),
        facts([
          ["Fit cutoff (UTC)", r.dates?.fit],
          ["Horizon", hours(r.horizon_bars)],
          ["Leverage", leverage(opt.leverage)],
          ["Decision delay", latency(opt.latency_ms)],
          ["Fee / slippage per fill (bps)", fmt(opt.fee_bps) + " / " + fmt(opt.slippage_bps)],
          ["Funding marks", profile.funding_mark_policy],
          ["Initial equity (USDT)", fmt(profile.initial_equity)],
        ]),
      );
      columns.append(science, assumptions);
      inspection.append(columns);
      if (s.by_side) {
        const ledgerRows = [
          ["Exposure (bars)", "exposure_bars"],
          ["Entries", "entries"],
          ["Gross realized (USDT)", "gross_realized"],
          ["Fees (USDT)", "fees"],
          ["Slippage (USDT)", "slippage"],
          ["Signed funding (USDT)", "funding"],
          ["Net P&L (USDT)", "net_pnl"],
        ].map(([label, key]) => [
          label,
          ...["long", "short", "flat"].map((side) => fmt(s.by_side[side]?.[key])),
        ]);
        inspection.append(
          tag("h5", "Execution by side"),
          tableBox(["Measure", "Long", "Short", "Flat"], ledgerRows, "Replay accounting by held position"),
        );
      }
      const hashes = [
        ...identity(item),
        ["Published results · SHA-256", job?.results_sha256],
        ["Study spec ID", results?.spec_id],
        ...Object.entries(pins).map(([k, v]) => [k + " revision", v]),
      ];
      inspection.append(details("Source revisions and identifiers", facts(hashes, true)));
      const controls = tag("div", null, "sr-actions");
      controls.append(
        button("Download selected result", () => {
          const payload = {
            schema_version: results.schema_version,
            job_id: job.job_id,
            spec_id: results.spec_id,
            results_sha256: job.results_sha256 || null,
            period_role: results.period_role,
            instrument: results.instrument,
            input_revisions: pins,
            base_profile: profile,
            proposal: item.proposal,
            run: r,
            source_revisions: manifest?.sources || null,
            runtime: manifest?.runtime || null,
          };
          download(
            new Blob([JSON.stringify(payload, null, 2) + "\n"], { type: "application/json" }),
            "trial-" + r.trial_id + ".json",
          );
        }),
      );
      const trace = tag("div", null, "sr-evidence"),
        status = tag("p", "", "sr-help");
      status.setAttribute("role", "status");
      if (r.state === "completed" && r.replay_id && r.ledger_sha256) {
        const load = button("Load verified ledger", async () => {
          abort();
          const request = new AbortController();
          pending = request;
          load.disabled = true;
          status.textContent = "Loading the selected replay’s ledger…";
          try {
            const wire = performance.now();
            const res = await fetch(
              "/api/research/jobs/" +
                encodeURIComponent(job.job_id) +
                "/ledger/" +
                encodeURIComponent(r.replay_id),
              { signal: request.signal, cache: "no-store" },
            );
            if (!res.ok) {
              const error = await res.json().catch(() => ({}));
              throw new Error(
                typeof error.error === "string"
                  ? error.error
                  : error.error?.message || "Ledger request failed (HTTP " + res.status + ").",
              );
            }
            const raw = await res.arrayBuffer();
            mark("ledger-network", wire);
            const verify = performance.now();
            const digest = await verifiedDigest(res, raw, "Ledger");
            const data = JSON.parse(new TextDecoder().decode(raw));
            if (
              data.replay_id !== r.replay_id ||
              data.ledger_sha256 !== r.ledger_sha256 ||
              !data.ledger ||
              (r.summary && !equalJson(r.summary, data.summary))
            )
              throw new Error(
                "Ledger identity, commitment or financial totals differ from the selected result.",
              );
            mark("ledger-verify", verify);
            if (request.signal.aborted || disposed || active !== id) return;
            const chart = performance.now(),
              blob = new Blob([raw], { type: "application/json" });
            trace.replaceChildren(
              evidenceChart(data.ledger, r, inspection, (fn) => {
                cleanChart = fn;
              }),
              details(
                "Verified export digests",
                facts(
                  [
                    ["Downloaded bytes · SHA-256", digest],
                    ["Native ledger commitment", data.ledger_sha256],
                  ],
                  true,
                ),
              ),
            );
            load.replaceWith(
              button("Download verified ledger", () => download(blob, "ledger-" + r.replay_id + ".json")),
            );
            status.textContent = "Verified full ledger · " + num.format(raw.byteLength) + " bytes.";
            mark("ledger-render", chart);
          } catch (error) {
            if (request.signal.aborted || disposed) return;
            status.textContent = "Unable to verify this ledger. " + error.message;
            load.disabled = false;
          } finally {
            if (pending === request) pending = null;
          }
        });
        controls.append(load);
      }
      inspection.append(controls, status, trace);
      if (user) {
        onSelect?.(id);
        focusHere(name);
      }
      mark("inspect", started);
    }
    for (const el of [target, fold, state, search, cohort])
      el.addEventListener(el === search ? "input" : "change", () => {
        page = 0;
        draw();
        if (el === cohort) {
          drawCompare();
          updateScore?.();
        }
        say(count.textContent);
      });
    root.append(header, toolbox, note, scroll, nav, compare, inspection, live);
    host.replaceChildren(root);
    draw();
    if (trialId) {
      select(trialId);
      requestAnimationFrame(() => {
        if (!disposed) inspection.scrollIntoView({ block: "start" });
      });
    }
    return {
      select(id) {
        if (id !== active || !id) select(id);
      },
      destroy() {
        disposed = true;
        abort();
        fillView?.destroy();
        cleanChart?.();
        host.replaceChildren();
      },
    };
  }
  function showDecision(host, data, fold, item) {
    const root = tag("article", null, "study-results");
    root.id = "study-decision";
    root.dataset.decisionMs = item.decision_ms;
    root.dataset.resultsSha256 = data.results_sha256;
    const when = (ms) => Number.isSafeInteger(ms)
      ? new Date(ms).toISOString().replace("T", " ").replace(".000Z", "").replace(/Z$/, "")
      : "Unavailable";
    const value = (n) => Number.isFinite(n) ? String(Number(n.toPrecision(10))) : "Unavailable";
    const direction = (n) => ({ "-1": "Down", 0: "Neutral", 1: "Up" })[n] ?? "Unavailable";
    const sides = ["left", "right"];
    const line = (label, key, format) => [label, ...sides.map((s) =>
      item[s] == null ? "No decision row" : format(item[s][key]))];
    root.append(
      tag("h2", "Decision at " + when(item.decision_ms) + " UTC"),
      tag("p", "BTCUSDT mark close · " + fmt(item.mark_close) + " USDT · Hour opened " + when(item.source_open_ms)
        + " UTC · Target horizon " + hours(data.policy.horizon_bars), "sr-help"),
      tableBox(["Evaluation evidence", ...sides.map((s) => title(data[s].target))], [
        ["At decision time"],
        line("Latest feature available (UTC)", "asof_ms", when),
        line("Model prediction", "prediction", value),
        line("Prediction direction", "prediction_sign", (n) => n === 0 ? "Zero" : direction(n)),
        ["Flat when |prediction| ≤", ...sides.map((s) => value(fold[s + "_bands"].action))],
        line("Recommended action", "action", (n) => n == null ? "Unavailable" : sideName(n)),
        ["Observed outcome"],
        line("Observed label", "label", value),
        ["Neutral when |label| ≤", ...sides.map((s) => value(fold[s + "_bands"].label))],
        line("Outcome class", "label_class", direction),
        line("Outcome window ends (UTC)", "label_end_ms", when),
        line("Label available (UTC)", "label_available_ms", when),
        line("Censor reason", "censor", (reason) => reason ?? DASH),
        ["Target units", ...sides.map((s) => data[s].unit)],
      ], "Forecast, recommended action and later outcome at the selected UTC decision"),
    );
    const comparable = sides.every((s) => Number.isSafeInteger(item[s]?.asof_ms)
      && item[s].asof_ms <= item.decision_ms) && item.left.asof_ms === item.right.asof_ms;
    if (!comparable)
      root.append(tag("p", "Excluded from paired counts. Matching, available decision records are required on both sides.", "sr-caution"));
    const base = "#experiments/" + data.job_id;
    const links = tag("nav", null, "sr-actions");
    links.setAttribute("aria-label", "Study and trials");
    for (const [label, href] of [
      ["Open study", base],
      ...sides.map((s) => ["Open " + data[s].target + " trial", base + "/" + fold[s + "_trial_id"]]),
    ]) {
      const link = tag("a", label);
      link.href = href;
      links.append(link);
    }
    root.append(links, details("Sources and identifiers", facts([
      ["Decision evidence", data.semantics.source],
      ["Period role", data.period_role], ["Evaluation start (UTC)", when(fold.start_ms)],
      ["Evaluation end, exclusive (UTC)", when(fold.end_ms)], ["Fit cutoff (UTC)", when(fold.fit_ms)],
      ["Published result index · SHA-256", data.results_sha256], ["Market · SHA-256", data.market_sha256],
      ["Feature table · SHA-256", data.feature_artifact_sha256],
      ["Comparison ID", data.comparison_id], ["Fold ID", fold.fold_id],
      ...sides.flatMap((s) => [
        [data[s].target + " proposal ID", data[s].proposal_id],
        [data[s].target + " trial ID", fold[s + "_trial_id"]],
        [data[s].target + " fit ID", fold[s + "_fit_id"]],
        [data[s].target + " evidence · SHA-256", fold[s + "_artifact_sha256"]],
      ]),
    ], true)));
    host.replaceChildren(root);
  }
  window.StudyResults = { mount, showDecision };
})();
