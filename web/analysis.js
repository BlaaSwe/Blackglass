(() => {
  "use strict";
  // Canvas needs resolved colors; use the same palette as the DOM legends and controls.
  const theme = getComputedStyle(document.documentElement);
  const ink = (name) => theme.getPropertyValue("--" + name).trim();
  const seriesColors = [ink("signal"), ink("accent"), ink("pending"), ink("long"), ink("short"), "#82b7bc"];
  const plot = Object.fromEntries(["inset", "line", "muted", "control-line", "price"].map((key) => [key, ink(key)]));
  const tones = {
    long: ink("long"),
    flat: "#80878c",
    short: ink("short"),
    keep: ink("signal"),
    reject: "#b09e8a",
    inactive: "#5d676e",
    missing: "#484e53",
    pending: ink("pending"),
  };
  const words = {
    long: "Long",
    flat: "Flat",
    short: "Short",
    keep: "Keep",
    reject: "Reject",
    inactive: "No signal",
    missing: "Missing",
    pending: "Pending",
  };
  const classes = ["long", "flat", "short", "keep", "reject", "inactive", "missing", "pending"];
  const colorPrefix = "quant-lab.chart-color.v1.";
  const preferences = new Map();
  const paletteEvents = new EventTarget();
  const validColor = (value) => typeof value === "string" && /^#[\da-f]{6}$/i.test(value);
  function chosenColor(key, fallback) {
    if (!preferences.has(key)) {
      let saved;
      try { saved = localStorage.getItem(colorPrefix + key); } catch {}
      preferences.set(key, validColor(saved) ? saved : null);
    }
    return preferences.get(key) || fallback;
  }
  function setColor(key, value) {
    preferences.set(key, value);
    try {
      if (value) localStorage.setItem(colorPrefix + key, value);
      else localStorage.removeItem(colorPrefix + key);
    } catch {}
  }
  function paletteChanged() {
    for (const [instrument, token] of [["binance-spot-btcusdt", "--chart-binance-spot-close"], ["synthetic-btc", "--chart-synthetic-close"]]) {
      document.documentElement.style.setProperty(token, chosenColor("price." + instrument, ""));
    }
    for (const state of classes) {
      document.documentElement.style.setProperty("--chart-" + state, chosenColor("state." + state, tones[state]));
    }
    paletteEvents.dispatchEvent(new Event("change"));
  }
  window.addEventListener("storage", (e) => {
    if (e.key !== null && !e.key.startsWith(colorPrefix)) return;
    if (e.key === null) preferences.clear();
    else preferences.delete(e.key.slice(colorPrefix.length));
    paletteChanged();
  });
  paletteChanged();
  const clip = (x, a, b) => Math.max(a, Math.min(b, x));
  const formatScore = new Intl.NumberFormat("en-US", { maximumSignificantDigits: 6 });
  const formatPrice = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const formatSmallPrice = new Intl.NumberFormat("en-US", {maximumFractionDigits: 8});
  const priceText = value => (Math.abs(value) < 1 ? formatSmallPrice : formatPrice).format(value);
  const formatVolume = new Intl.NumberFormat("en-US", { maximumFractionDigits: 3 });
  const completeCandle = row => row && Number.isFinite(row.open) && Number.isFinite(row.high) &&
    Number.isFinite(row.low) && Number.isFinite(row.close);
  const tickNumber = new Intl.NumberFormat("en-US", { notation: "compact", maximumSignificantDigits: 4 });
  const tickDate = new Intl.DateTimeFormat("en-GB", { month: "short", day: "2-digit", timeZone: "UTC" });
  const iso = (seconds) => new Date(seconds * 1000).toISOString();
  const timestamp = (seconds) => iso(seconds).slice(0, 16).replace("T", " ") + " UTC";
  const shortLabel = (x) => (x === 1 ? "long" : x === -1 ? "short" : x === 0 ? "flat" : "missing");
  const mounts = new WeakMap();

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function button(text, title) {
    const b = el("button", "", text);
    b.type = "button";
    b.title = title;
    return b;
  }
  function dot(color) {
    const mark = el("i", "qa-dot");
    mark.style.background = color;
    return mark;
  }
  function marketName(source) {
    if (/synthetic/i.test(source || "")) return "Synthetic BTC";
    if (/binance/i.test(source || "") && /spot/i.test(source)) return "Binance spot BTC";
    return "BTC";
  }
  const currencyCodes = new Set([...(Intl.supportedValuesOf?.("currency") || ["EUR", "GBP", "JPY", "USD"]),
    "BTC", "ETH", "USDC", "USDT", "DAI", "FDUSD"]);
  const timeframe = (step) => step % 3600 === 0 ? step / 3600 + "h" : step % 60 === 0 ? step / 60 + "m" : step + "s";
  const stateEntry = (key) => ({ key: "state." + key, label: words[key], fallback: tones[key] });
  const markEntry = { key: "price.binance-usdm-perp-mark", label: "Perpetual mark", fallback: plot.price };

  function colorControls(entries, onChange, scope) {
    const toggle = button("Colors", "Chart colors");
    const panel = el("div", "qa-colors");
    panel.hidden = true;
    panel.setAttribute("role", "group");
    panel.setAttribute("aria-label", "Chart colors");
    toggle.setAttribute("aria-expanded", "false");
    const fields = new Map();
    let fieldSignature;
    const resolve = scope?.read || chosenColor;
    const picker = scope && el("select");
    if (picker) {
      picker.setAttribute("aria-label", "Color scope");
      picker.add(new Option("Linked charts", "linked"));
      picker.add(new Option("This pane", "pane"));
      picker.onchange = () => {
        scope.select(picker.value);
        sync();
      };
    }
    function sync() {
      if (picker) picker.value = scope.current();
      for (const [key, { input, fallback }] of fields) input.value = resolve(key, fallback);
      onChange();
    }
    function save(keys, value) {
      if (scope?.current() === "pane") {
        scope.write(keys, value);
        sync();
      } else {
        for (const key of keys) setColor(key, value);
        paletteChanged();
      }
    }
    function refresh() {
      if (panel.hidden) return;
      const current = entries();
      const signature = JSON.stringify(current);
      if (fieldSignature === signature) return;
      fieldSignature = signature;
      fields.clear();
      panel.replaceChildren();
      if (picker) {
        picker.value = scope.current();
        panel.append(picker);
      }
      for (const { key, label, fallback } of current) {
        const row = el("label"), input = el("input");
        input.type = "color";
        input.setAttribute("aria-label", label + " color");
        input.value = resolve(key, fallback);
        input.oninput = () => {
          if (validColor(input.value)) save([key], input.value);
        };
        fields.set(key, { input, fallback });
        row.append(input, document.createTextNode(label));
        panel.append(row);
      }
      const reset = button("Reset colors", "Restore these series and signal colors");
      reset.onclick = () => save(current.map(({key}) => key), null);
      panel.append(reset);
    }
    toggle.onclick = () => {
      panel.hidden = !panel.hidden;
      toggle.setAttribute("aria-expanded", String(!panel.hidden));
      refresh();
    };
    paletteEvents.addEventListener("change", sync);
    return { toggle, panel, refresh, sync, destroy: () => paletteEvents.removeEventListener("change", sync) };
  }
  function mount(host, getMarket, options = {}) {
    if (mounts.has(host)) return mounts.get(host);
    const panel = el("section", "qa");
    const empty = el("p", "qa-empty", "No chart data.");
    const body = el("div", "qa-body");
    body.hidden = true;
    const header = el("header", "qa-head");
    const kind = options.kind || "all";
    const title = el("h3", "", kind === "price" ? "Price" : kind === "signals" ? "Signals" : "Price & signals");
    const tools = el("div", "qa-tools");
    const priceDisplay = el("select", "qa-price-display");
    priceDisplay.setAttribute("aria-label", "Price display");
    priceDisplay.title = "Price display";
    priceDisplay.add(new Option("Candles", "candles"));
    priceDisplay.add(new Option("Close line", "line"));
    let priceStyle = "candles";
    function savePane(patch) {
      options.onSettingsChange?.({ priceStyle, ...patch });
    }
    priceDisplay.onchange = () => {
      priceStyle = priceDisplay.value;
      savePane({});
      schedule();
    };
    const zoomLabel = el("label", "qa-zoom", "View ");
    const zoom = el("select");
    zoom.title = "Visible chart interval";
    for (const [v, l] of [
      [0, "Full window"],
      [24, "24 hours"],
      [48, "48 hours"],
      [168, "7 days"],
      [720, "30 days"],
    ]) {
      const option = el("option", "", l);
      option.value = v;
      zoom.append(option);
    }
    zoomLabel.append(zoom);
    const replayButton = button(
      "Replay",
      "Hide future market observations and withhold labels until they mature.",
    );
    replayButton.setAttribute("aria-pressed", "false");
    const download = button(
      "Export CSV",
      "Export the displayed time range and selected outputs, respecting the replay clock.",
    );
    const magnification = el("div", "qa-magnify");
    const zoomOut = button("−", "Zoom chart out (−)");
    const zoomIn = button("+", "Zoom chart in (+)");
    const resetZoom = button("Fit", "Reset chart zoom (0)");
    zoomOut.setAttribute("aria-label", "Zoom chart out");
    zoomIn.setAttribute("aria-label", "Zoom chart in");
    resetZoom.setAttribute("aria-label", "Reset chart zoom");
    magnification.append(zoomOut, zoomIn, resetZoom);
    const customRange = new Option("", "custom");
    customRange.hidden = true;
    zoom.add(customRange);
    let colorScope = "linked", overrides = {};
    function paneColor(key, fallback) {
      return (colorScope === "pane" && overrides[key]) || chosenColor(key, fallback);
    }
    const scope = options.onSettingsChange && {
      current: () => colorScope,
      read: paneColor,
      select(value) {
        colorScope = value;
        savePane({ colorScope });
      },
      write(keys, value) {
        for (const key of keys) {
          if (value) overrides[key] = value;
          else delete overrides[key];
        }
        savePane({ colorOverrides: { ...overrides } });
      },
    };
    const palette = colorControls(colorEntries, () => {
      for (const chip of chips.querySelectorAll("button[data-output]")) {
        chip.querySelector(".qa-dot").style.background = color(Number(chip.dataset.output));
      }
      syncAxisEntries();
      schedule();
    }, scope);
    const axes = QuantChartAxes.create(onAxisChange);
    tools.append(priceDisplay, zoomLabel, magnification, replayButton, axes.toggle, palette.toggle, download);
    header.append(title, tools);
    const chips = el("div", "qa-chips");
    chips.setAttribute("aria-label", "Visible target series");
    const quote = el("div", "qa-ohlc"), quoteSymbol = el("strong");
    quote.setAttribute("role", "group");
    quote.setAttribute("aria-label", "Selected candle");
    quote.append(quoteSymbol);
    const quoteFields = new Map();
    for (const [field, label] of [["open","O"], ["high","H"], ["low","L"], ["close","C"], ["volume","V"]]) {
      const cell = el("span", "qa-ohlc-field"), value = el("b");
      value.dataset.field = field;
      cell.title = field[0].toUpperCase() + field.slice(1);
      cell.append(el("span", "", label), value);
      quote.append(cell);
      quoteFields.set(field, value);
    }
    const frame = el("div", "qa-frame"),
      canvas = el("canvas"),
      cross = el("div", "qa-cross");
    frame.tabIndex = 0;
    frame.setAttribute(
      "aria-label",
      "Inspect the chart. Arrow keys select an hour, plus and minus zoom, shift and arrows pan, zero resets.",
    );
    frame.title = "Wheel to zoom · Drag to pan · Click to inspect";
    canvas.setAttribute("aria-hidden", "true");
    const cursorTime = el("span", "qa-cursor-time");
    const cursorLevel = el("div", "qa-cursor-level");
    const levelLabels = {left: el("span", "qa-level-left"), right: el("span", "qa-level-right")};
    cursorLevel.append(levelLabels.left, levelLabels.right);
    for (const mark of [cross, cursorTime, cursorLevel]) {
      mark.hidden = true;
      mark.setAttribute("aria-hidden", "true");
    }
    frame.append(canvas, cross, cursorLevel, cursorTime);
    let cursorY = null, inspectingChart = false;
    const cursorScales = [];
    const nav = el("div", "qa-nav"),
      play = button("Play", "Advance the replay clock"),
      prev = button("‹", "Previous hour"),
      next = button("›", "Next hour");
    prev.setAttribute("aria-label", "Previous hour");
    next.setAttribute("aria-label", "Next hour");
    const slider = el("input", "qa-scrub");
    slider.type = "range";
    slider.min = 0;
    slider.step = 1;
    const clock = el("span", "qa-clock");
    nav.append(play, prev, slider, next, clock);
    const inspection = el("section", "qa-inspection");
    inspection.setAttribute("aria-label", "Selected candle observation");
    const inspectHead = el("div", "qa-inspect-head"),
      picked = el("strong"),
      priceValue = el("span");
    inspectHead.append(picked, priceValue);
    const readings = el("div", "qa-readings");
    inspection.append(inspectHead, readings);
    const distribution = el("section", "qa-distribution"),
      distHead = el("div", "qa-dist-head");
    distHead.append(el("h4", "", "Label distribution"));
    const countRange = el("span");
    distHead.append(countRange);
    const legend = el("div", "qa-legend");
    const bars = el("div", "qa-dist-rows");
    distribution.append(distHead, legend, bars);
    body.append(header, axes.panel, palette.panel, chips, quote, frame, nav, inspection, distribution);
    panel.append(empty, body);
    host.replaceChildren(panel);
    let rows = [],
      outputs = [],
      prices = [],
      visible = [],
      cursor = 0,
      asOf = 0,
      start = 0,
      replay = false,
      timer = null,
      range = 0,
      archiveId = null,
      datasetEnd = null,
      priceName = "BTC",
      priceCurrency = "USDT",
      priceKey = "",
      outputKeys = [],
      axisKeys = [],
      priceVisible = false,
      disposed = false,
      sizedPane = null;
    let visibility = {};
    let savedViewport = null;
    let remote = null, loaded = null, pendingWindow = null;
    let candleStep = 3600;
    const timeAt = i => remote ? remote.window.start + i * candleStep : rows[i].time;
    const windowStatus = el("span", "qa-window-status");
    windowStatus.setAttribute("role", "status");
    header.append(windowStatus);
    let pad = 0,
      plotWidth = 1,
      span = 1,
      end = 0,
      raf = 0;
    const fallback = (i) => outputs[i]?.graphColor || seriesColors[i % seriesColors.length];
    const color = (i) => paneColor(outputKeys[i], fallback(i));
    const currentOutputs = () => visible.flatMap((on, i) => (on ? [i] : []));
    const isPrice = (o) => o.priceUnit === true;
    const supports = (o) => kind === "price" ? isPrice(o) : kind === "signals" ? !isPrice(o) : true;
    const defaultVisible = (o, i) => supports(o) && (isPrice(o) || i < 4);
    const priceLabel = () => priceName.startsWith("Binance spot") ? "Spot close" : priceName + " close";
    const candleColor = up => up ? paneColor(priceKey + ".up", tones.long) : paneColor(priceKey + ".down", tones.short);
    function outputLabel(o, i) {
      const label = o.name || o.node;
      return outputs.some((other, j) => j !== i && (other.name || other.node) === label)
        ? label + " · output " + (i + 1) : label;
    }
    function syncAxisEntries() {
      axes.setSeries(rows.length ? [
        { key: "market.close", index: -1, label: priceLabel(), unit: priceCurrency, priceUnit: true,
          binary: false, defaultVisible: kind !== "signals", visible: priceVisible, tint: paneColor(priceKey, plot.price) },
        ...outputs.map((o, i) => ({ key: axisKeys[i], index: i, label: outputLabel(o, i),
          unit: o.unit, priceUnit: isPrice(o), binary: o.binary, defaultVisible: defaultVisible(o, i),
          visible: visible[i], tint: color(i) })),
      ] : []);
    }
    function onAxisChange(change) {
      const settings = {};
      if (change.axisLayout !== undefined) settings.axisLayout = change.axisLayout;
      if (change.visibleChanges) {
        Object.assign(visibility, change.visibleChanges);
        settings.visible = { ...visibility };
        setVisibility();
        chipsForOutputs();
      }
      savePane(settings);
      schedule();
    }
    function chartGroups() {
      return axes.groups();
    }
    function colorEntries() {
      const entries = [
        {key: priceKey, label: priceLabel(), fallback: plot.price},
        {key: priceKey + ".up", label: "Up candle", fallback: tones.long},
        {key: priceKey + ".down", label: "Down candle", fallback: tones.short},
      ];
      outputs.forEach((o, i) => {
        entries.push({ key: outputKeys[i], label: outputLabel(o, i), fallback: fallback(i) });
      });
      const signed = outputs.some((o) => !o.binary && !isPrice(o));
      const binary = outputs.some((o) => o.binary);
      if (signed) entries.push(...classes.slice(0, 3).map(stateEntry));
      if (binary) entries.push(...classes.slice(3, 6).map(stateEntry));
      if (signed || binary) entries.push(...classes.slice(6).map(stateEntry));
      return entries;
    }
    const status = (o, i) => {
      const observed = Number.isFinite(o.scores[i]);
      if (!observed && !Number.isFinite(prices[i])) return "missing";
      if (replay && i + o.availability > asOf) return "pending";
      if (!observed && datasetEnd !== null && timeAt(i) + candleStep * o.availability > datasetEnd)
        return "pending";
      if (isPrice(o)) return observed ? "price" : "missing";
      if (o.binary)
        return o.scores[i] === 1
          ? "keep"
          : o.scores[i] === 0
            ? "reject"
            : o.scores[i] == null
              ? "inactive"
              : "missing";
      return shortLabel(o.labels[i]);
    };

    function stop() {
      if (timer !== null) clearInterval(timer);
      timer = null;
      play.textContent = "Play";
    }
    function clampView(anchor) {
      span = Math.min(rows.length, range || rows.length);
      if (anchor < start || anchor >= start + span) start = anchor - Math.floor(span / 2);
      start = clip(start, 0, Math.max(0, rows.length - span));
      end = start + span - 1;
    }
    function select(i, changeClock) {
      if (!rows.length) return;
      if (replay && changeClock) asOf = clip(i, 0, rows.length - 1);
      const target = clip(i, 0, replay ? asOf : rows.length - 1),
        old = start;
      cursor = target;
      clampView(target);
      if (changeClock || old !== start) schedule();
      else inspect();
    }
    function step(n) {
      select((replay ? asOf : cursor) + n, true);
    }
    function showViewport(first, count) {
      if (!rows.length) return;
      span = clip(Math.round(count), Math.min(2, rows.length), rows.length);
      start = clip(Math.round(first), 0, rows.length - span);
      end = start + span - 1;
      range = span === rows.length ? 0 : span;
      if ([...zoom.options].some((o) => o.value === String(range))) zoom.value = String(range);
      else {
        customRange.text = span.toLocaleString("en-US") + " hours";
        zoom.value = "custom";
      }
      zoomIn.disabled = span <= Math.min(rows.length, 2);
      zoomOut.disabled = resetZoom.disabled = span === rows.length;
      schedule();
    }
    function rememberViewport() {
      if (!rows.length) return;
      const next = range || remote ? { hours: span, startUtc: timeAt(start) } : null;
      if (next?.hours === savedViewport?.hours && next?.startUtc === savedViewport?.startUtc) return;
      savedViewport = next;
      savePane({ viewport: next });
    }
    function restoreViewport() {
      if (!savedViewport) {
        const hours = remote && rows.length > 720 ? 168 : rows.length;
        showViewport(rows.length - hours, hours);
        return;
      }
      const { hours, startUtc } = savedViewport;
      // Another selected run can have a disjoint date window. Keep the zoom and show its latest observations.
      const overlaps = startUtc <= timeAt(rows.length - 1) && startUtc + (hours - 1) * candleStep >= timeAt(0);
      showViewport(overlaps ? (startUtc - timeAt(0)) / candleStep : rows.length - hours, hours);
    }
    function applySettings(settings) {
      if (disposed) return;
      // Old customized panes were line charts. Preserve their appearance on first opening.
      const previousChart = ["visible","axisLayout","viewport","colorOverrides"].some(key => settings?.[key] != null);
      priceStyle = settings?.priceStyle === "candles" || settings?.priceStyle === "line"
        ? settings.priceStyle : previousChart ? "line" : "candles";
      priceDisplay.value = priceStyle;
      visibility = { ...settings?.visible };
      axes.setSettings(settings || {});
      colorScope = scope && settings?.colorScope === "pane" ? "pane" : "linked";
      overrides = Object.fromEntries(Object.entries(settings?.colorOverrides || {}).filter(([, value]) => validColor(value)));
      palette.sync();
      const view = settings?.viewport;
      savedViewport = Number.isSafeInteger(view?.hours) && view.hours > 0 && Number.isSafeInteger(view.startUtc)
        ? { hours: view.hours, startUtc: view.startUtc } : null;
      if (!rows.length) return;
      setVisibility();
      chipsForOutputs();
      restoreViewport();
    }
    function setVisibility() {
      const savedPrice = visibility["market.close"];
      priceVisible = typeof savedPrice === "boolean" ? savedPrice : kind !== "signals";
      quote.hidden = priceDisplay.hidden = !priceVisible;
      visible = outputs.map((o, i) => {
        const saved = visibility[axisKeys[i]] ?? visibility[outputKeys[i]];
        return typeof saved === "boolean" ? saved : defaultVisible(o, i);
      });
      syncAxisEntries();
      distribution.hidden = !outputs.some((o, i) => visible[i] && !isPrice(o));
    }
    function magnify(factor, ratio = 0.5) {
      if (!rows.length) return;
      const anchor = start + span * ratio;
      const count = clip(Math.round(span * factor), Math.min(rows.length, 2), rows.length);
      showViewport(anchor - count * ratio, count);
      rememberViewport();
    }
    function panBy(offset) {
      showViewport(start + offset, span);
      rememberViewport();
    }
    function chipsForOutputs() {
      chips.replaceChildren();
      outputs.forEach((o, i) => {
        if (!supports(o) && !visible[i] && !Object.hasOwn(visibility, axisKeys[i])) return;
        const role = QuantOutputStyle.role(o.role);
        const chip = button(
          o.name || o.node,
          "Show or hide " + (o.name || o.node),
        );
        if (role) chip.title += " · " + role.label;
        chip.dataset.output = String(i);
        chip.setAttribute("aria-pressed", String(visible[i]));
        chip.prepend(dot(color(i)));
        chip.onclick = () => {
          visibility[axisKeys[i]] = !visible[i];
          setVisibility();
          savePane({ visible: { ...visibility } });
          chip.setAttribute("aria-pressed", String(visible[i]));
          schedule();
        };
        chips.append(chip);
      });
    }
    function hideGuides() {
      inspectingChart = false;
      cursorY = null;
      cursorTime.hidden = cursorLevel.hidden = cross.hidden = true;
    }
    function drawGuides() {
      const onChart = inspectingChart && cursor >= start && cursor <= end;
      cursorTime.hidden = cross.hidden = !onChart;
      const lane = onChart && cursorY !== null && cursorScales.find(l => cursorY >= l.top && cursorY <= l.bottom);
      cursorLevel.hidden = !lane;
      if (!onChart) return;
      const x = pad + ((cursor - start + 0.5) / span) * plotWidth;
      cross.style.left = x + "px";
      cursorTime.style.left = "clamp(0px, calc(" + x + "px - 9.5ch), calc(100% - 19ch))";
      cursorTime.textContent = iso(timeAt(cursor)).slice(0, 16).replace("T", " ") + "Z";
      if (!lane) return;
      cursorLevel.style.top = cursorY + "px";
      cursorLevel.style.left = pad + "px";
      cursorLevel.style.width = plotWidth + "px";
      const fraction = (cursorY - lane.top) / (lane.bottom - lane.top);
      for (const [side, badge] of Object.entries(levelLabels)) {
        const bounds = lane.scales[side];
        badge.hidden = !bounds;
        if (bounds) badge.textContent = formatScore.format(bounds.high * (1 - fraction) + bounds.low * fraction);
      }
    }
    function updateQuote() {
      if (!priceVisible || !rows.length) return;
      const row = rows[cursor];
      quoteSymbol.textContent = priceName + " · " + timeframe(candleStep);
      quote.title = timestamp(timeAt(cursor));
      for (const [field, value] of quoteFields) {
        const format = field === "volume" ? formatVolume.format : priceText;
        value.textContent = Number.isFinite(row?.[field]) ? format(row[field]) : "—";
      }
      quote.style.setProperty("--quote-ink", completeCandle(row)
        ? candleColor(row.close >= row.open) : plot.muted);
    }
    function inspect() {
      if (!rows.length) return;
      updateQuote();
      if (remote && (!rows[cursor] || pendingWindow)) return;
      drawGuides();
      picked.textContent = timestamp(timeAt(cursor));
      priceValue.textContent = Number.isFinite(prices[cursor])
        ? priceName + " close  " + priceText(prices[cursor]) + " " + priceCurrency
        : priceName + " close unavailable";
      if (priceVisible) priceValue.prepend(dot(paneColor(priceKey, plot.price)));
      readings.replaceChildren();
      for (const i of currentOutputs()) {
        const o = outputs[i],
          state = status(o, cursor),
          item = el("div", "qa-reading");
        const name = el("span", "qa-output-name", o.name || o.node);
        name.prepend(dot(color(i)));
        const known = state !== "pending" && Number.isFinite(o.scores[cursor]);
        const value = el(
          "b",
          "qa-figure",
          known ? (isPrice(o) ? priceText(o.scores[cursor]) : formatScore.format(o.scores[cursor])) : "—",
        );
        const label = el(
          "span",
          "qa-tag " + (isPrice(o) && known ? "qa-price" : "qa-" + state),
          isPrice(o) && known ? o.unit : words[state],
        );
        if (state !== "price") label.style.setProperty("--tone", paneColor("state." + state, tones[state]));
        label.title =
          state === "pending"
            ? "Availability clock: " + timestamp(timeAt(cursor) + candleStep * o.availability)
            : (isPrice(o)
                ? "Price series. "
                : o.binary
                  ? "Keep = 1, reject = 0. "
                  : "Neutral band ±" + formatScore.format(o.band) + ". ") +
              "Lookahead " +
              o.availability +
              " bars.";
        item.append(name, value, label);
        readings.append(item);
      }
      slider.value = String(replay ? asOf : cursor);
      slider.setAttribute("aria-label", replay ? "As-of replay hour" : "Selected hour");
      slider.setAttribute("aria-valuetext", timestamp(timeAt(replay ? asOf : cursor)));
      clock.textContent = (replay ? "As of " : "") + timestamp(timeAt(replay ? asOf : cursor));
      prev.disabled = (replay ? asOf : cursor) === 0;
      next.disabled = (replay ? asOf : cursor) >= rows.length - 1;
      play.hidden = !replay;
    }
    function distributionRows() {
      bars.replaceChildren();
      const stopAt = replay ? Math.min(end, asOf) : end;
      const directional = currentOutputs().filter((i) => !isPrice(outputs[i]));
      distribution.hidden = !directional.length;
      const binary = directional.some((i) => outputs[i].binary),
        signed = directional.some((i) => !outputs[i].binary);
      legend.replaceChildren();
      for (const c of classes) {
        if (
          (["long", "flat", "short"].includes(c) && !signed) ||
          (["keep", "reject", "inactive"].includes(c) && !binary)
        )
          continue;
        const key = el("span");
        key.append(dot(paneColor("state." + c, tones[c])), words[c]);
        legend.append(key);
      }
      countRange.textContent = (stopAt - start + 1).toLocaleString("en-US") + " displayed hours";
      for (const idx of directional) {
        const o = outputs[idx],
          counts = { long: 0, flat: 0, short: 0, keep: 0, reject: 0, inactive: 0, missing: 0, pending: 0 };
        for (let i = start; i <= stopAt; i++) counts[status(o, i)]++;
        const item = el("div", "qa-distribution-row"),
          name = el("span", "qa-output-name", o.name || o.node);
        name.prepend(dot(color(idx)));
        const mix = el("div", "qa-mix"),
          text = el("span", "qa-counts");
        const total = stopAt - start + 1;
        const textParts = [];
        for (const c of classes) {
          const n = counts[c];
          if (!n) continue;
          const piece = el("span");
          piece.style.width = (100 * n) / total + "%";
          piece.style.background = paneColor("state." + c, tones[c]);
          piece.title = words[c] + ": " + n + " (" + ((100 * n) / total).toFixed(1) + "%)";
          mix.append(piece);
          textParts.push(words[c] + " " + n.toLocaleString("en-US"));
        }
        text.textContent = textParts.join(" · ");
        item.append(name, mix, text);
        bars.append(item);
      }
    }
    function chart() {
      if (!rows.length) return;
      const pane = host.closest(".pg-body");
      if (sizedPane !== pane) {
        if (sizedPane) observer.unobserve(sizedPane);
        if (pane) observer.observe(pane);
        sizedPane = pane;
      }
      if (frame.clientWidth < 10 || !host.isConnected) {
        if (options.separateDetails && inspection.getClientRects().length) inspect();
        if (options.separateDetails && distribution.getClientRects().length) distributionRows();
        return;
      }
      const groups = chartGroups(),
        width = frame.clientWidth,
        mobile = width < 540;
      const hasSide = (side) => groups.some(group => group.series.some(s => s.side === side));
      const axisWidth = Math.min(mobile ? 52 : 77, Math.floor(width * 0.23));
      pad = hasSide("left") ? axisWidth : 12;
      const right = hasSide("right") ? axisWidth : 12;
      plotWidth = Math.max(1, width - pad - right);
      const naturalHeights = groups.map(group =>
        group.series.some(s => s.index === -1 || isPrice(outputs[s.index])) ? (mobile ? 178 : 220) : (mobile ? 93 : 102)
      );
      let scale = 1;
      if (pane && pane.clientHeight) {
        // Account for toolbars above the plot even in the nested Workshop test bench.
        const abovePlot = frame.getBoundingClientRect().top - pane.getBoundingClientRect().top + pane.scrollTop;
        const reserve = panel.contains(inspection) ? Math.min(90, pane.clientHeight * 0.14) : 0;
        const room = pane.clientHeight - abovePlot - nav.offsetHeight - reserve - 30;
        scale = clip(room / Math.max(1, naturalHeights.reduce((sum, h) => sum + h, 0)), 0.42, 4);
      }
      const heights = naturalHeights.map(h => Math.max(72, Math.round(h * scale)));
      const height = Math.max(52, heights.reduce((sum, h) => sum + h, 0)) + 30;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      canvas.style.height = height + "px";
      canvas.width = Math.ceil(width * dpr);
      canvas.height = Math.ceil(height * dpr);
      const ctx = canvas.getContext("2d");
      ctx.scale(dpr, dpr);
      ctx.fillStyle = plot.inset;
      ctx.fillRect(0, 0, width, height);
      ctx.font = "11px 'Segoe UI', sans-serif";
      const x = (i) => pad + ((i - start + 0.5) / span) * plotWidth;
      const edge = (i) => pad + ((i - start) / span) * plotWidth;
      const last = replay ? Math.min(end, asOf) : end;
      function hline(y, col, dashed = false) {
        ctx.strokeStyle = col;
        ctx.lineWidth = 1;
        ctx.setLineDash(dashed ? [3, 4] : []);
        ctx.beginPath();
        ctx.moveTo(pad, y + 0.5);
        ctx.lineTo(width - right, y + 0.5);
        ctx.stroke();
        ctx.setLineDash([]);
      }
      function axis(layers, band) {
        let low = Infinity,
          high = -Infinity;
        for (const { source, stopAt, candles } of layers) {
          for (let i = start; i <= stopAt; i++) {
            if (candles) {
              const row = rows[i];
              if (completeCandle(row)) {
                low = Math.min(low, row.low);
                high = Math.max(high, row.high);
              }
              continue;
            }
            const v = source[i];
            if (Number.isFinite(v)) {
              low = Math.min(low, v);
              high = Math.max(high, v);
            }
          }
        }
        if (low === Infinity) {
          low = 0;
          high = 1;
        }
        if (layers.every(layer => layer.binary)) {
          low = Math.min(0, low);
          high = Math.max(1, high);
        } else if (Number.isFinite(band)) {
          low = Math.min(low, -band, 0);
          high = Math.max(high, band, 0);
        }
        const buffer = high === low ? (Math.abs(high) * 0.01 || 0.001) : high * 0.08 - low * 0.08;
        return {low: Math.max(-Number.MAX_VALUE, low - buffer), high: Math.min(Number.MAX_VALUE, high + buffer)};
      }
      function position(v, {low, high}, top, bottom) {
        // Halving both operands keeps the span finite even for opposite-sign extremes.
        const frac = Number.isFinite(high - low) ? (v - low) / (high - low) :
          (v / 2 - low / 2) / (high / 2 - low / 2);
        return bottom - frac * (bottom - top);
      }
      function ticks(bounds, side, top, bottom, grid) {
        ctx.font = "11px Consolas, monospace";
        const isLeft = side === "left";
        ctx.textAlign = isLeft ? "right" : "left";
        for (const frac of [0, 0.5, 1]) {
          const py = top + frac * (bottom - top),
            v = bounds.high * (1 - frac) + bounds.low * frac;
          if (grid) hline(py, plot.line);
          ctx.fillStyle = plot.muted;
          ctx.fillText(tickNumber.format(v), isLeft ? pad - 7 : width - right + 7, py + 3, Math.max(1, axisWidth - 9));
        }
      }
      function stroke(layer, bounds, top, bottom) {
        ctx.strokeStyle = layer.tint;
        ctx.lineWidth = layer.price ? 2 : 1.5;
        ctx.beginPath();
        let drawing = false, previousY = 0;
        for (let i = start; i <= layer.stopAt; i++) {
          const v = layer.source[i];
          if (!Number.isFinite(v)) {
            drawing = false;
            continue;
          }
          const px = x(i), py = position(v, bounds, top, bottom);
          if (drawing) {
            if (layer.binary) ctx.lineTo(px, previousY);
            ctx.lineTo(px, py);
          } else {
            ctx.moveTo(px - 0.55, py);
            ctx.lineTo(px + 0.55, py);
          }
          drawing = true;
          previousY = py;
        }
        ctx.stroke();
      }
      function drawCandles(layer, bounds, top, bottom) {
        const perBar = plotWidth / span;
        const width = Math.max(1, Math.min(20, perBar * 0.72));
        const bars = [];
        let current;
        for (let i = start; i <= layer.stopAt; i++) {
          const row = rows[i];
          if (!completeCandle(row)) { current = null; continue; }
          // Multiple hours may occupy a single column. Preserve its extrema and break at gaps.
          const column = perBar < 1 ? Math.floor((i - start) * perBar) : i;
          if (!current || current.column !== column) {
            current = {column, first: i, end: i, open: row.open, high: row.high, low: row.low, close: row.close};
            bars.push(current);
          } else {
            current.high = Math.max(current.high, row.high);
            current.low = Math.min(current.low, row.low);
            current.close = row.close;
            current.end = i;
          }
        }
        const y = v => position(v, bounds, top, bottom);
        for (const up of [true, false]) {
          ctx.strokeStyle = ctx.fillStyle = candleColor(up);
          ctx.lineWidth = 1;
          ctx.beginPath();
          for (const bar of bars) {
            if ((bar.close >= bar.open) !== up) continue;
            const px = x((bar.first + bar.end) / 2);
            const o = y(bar.open), c = y(bar.close);
            ctx.moveTo(px, y(bar.high));
            ctx.lineTo(px, y(bar.low));
            ctx.fillRect(px - width / 2, Math.min(o, c), width, Math.max(1, Math.abs(o - c)));
          }
          ctx.stroke();
        }
      }
      function closeGuide(layer, bounds, top, bottom) {
        const value = prices[layer.stopAt];
        if (layer.stopAt < start || !Number.isFinite(value) || (layer.candles && !completeCandle(rows[layer.stopAt]))) return;
        const py = position(value, bounds, top, bottom);
        const leftAxis = layer.side === "left";
        const edgeX = leftAxis ? pad : width - right;
        ctx.save();
        ctx.globalAlpha = 0.42;
        ctx.strokeStyle = plot["control-line"];
        ctx.setLineDash([2, 4]);
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(pad, py);
        ctx.lineTo(edge(layer.stopAt + 1), py);
        ctx.stroke();
        ctx.restore();
        const w = axisWidth - 1;
        const badgeX = leftAxis ? edgeX - w : edgeX;
        ctx.fillStyle = plot.inset;
        ctx.fillRect(badgeX, py - 8, w, 16);
        ctx.fillStyle = layer.tint;
        ctx.fillRect(edgeX - (leftAxis ? 2 : 0), py - 8, 2, 16);
        ctx.font = "600 11px Consolas, monospace";
        ctx.textAlign = leftAxis ? "right" : "left";
        ctx.fillText(priceText(value), edgeX + (leftAxis ? -5 : 5), py + 4, Math.max(1,w - 7));
      }
      function ribbon(o, y) {
        const pixels = Math.max(1, Math.floor(plotWidth)),
          bins = Math.min(span, pixels);
        for (let j = 0; j < bins; j++) {
          const first = start + Math.floor((j * span) / bins),
            limit = start + Math.floor(((j + 1) * span) / bins);
          if (first > last) break;
          const counts = {
            long: 0,
            flat: 0,
            short: 0,
            keep: 0,
            reject: 0,
            inactive: 0,
            missing: 0,
            pending: 0,
          };
          for (let i = first; i < limit && i <= last; i++) counts[status(o, i)]++;
          const n = Math.min(limit, last + 1) - first;
          let dy = y;
          for (const c of classes) {
            if (!counts[c]) continue;
            const dh = (8 * counts[c]) / n;
            ctx.fillStyle = paneColor("state." + c, tones[c]);
            ctx.fillRect(edge(first), dy, Math.max(0.5, edge(Math.min(limit, last + 1)) - edge(first)), dh);
            dy += dh;
          }
        }
      }
      function layer({index, side}) {
        if (index === -1) return {index, side, price: true, unit: priceCurrency, candles: priceStyle === "candles",
          name: priceName + (priceStyle === "candles" ? " candles" : " close"),
          tint: paneColor(priceKey, plot.price), source: prices, stopAt: last};
        const output = outputs[index];
        return {index, side, price: isPrice(output), unit: output.unit,
          binary: output.binary, name: output.name || output.node,
          tint: color(index), source: output.scores, stopAt: replay ? Math.min(last, asOf - output.availability) : last};
      }
      function fitHeading(text, space) {
        if (ctx.measureText(text).width <= space) return text;
        if (ctx.measureText("…").width > space) return "";
        let low = 0, high = text.length;
        while (low < high) {
          const middle = Math.ceil((low + high) / 2);
          if (ctx.measureText(text.slice(0, middle) + "…").width <= space) low = middle;
          else high = middle - 1;
        }
        return text.slice(0, low) + "…";
      }
      let offset = 0;
      const descriptions = [];
      cursorScales.length = 0;
      groups.forEach((group, lane) => {
        const layers = group.series.map(layer);
        const classification = layers.length === 1 && !layers[0].price ? outputs[layers[0].index] : null;
        const band = classification?.band;
        const top = offset + 22, bottom = offset + heights[lane] - (classification ? 17 : 10);
        offset += heights[lane];
        const sides = ["left", "right"].filter(side => layers.some(l => l.side === side));
        const scales = {};
        cursorScales.push({top, bottom, scales});
        for (const side of sides) {
          const members = layers.filter(l => l.side === side);
          const bounds = scales[side] = axis(members, band);
          ticks(bounds, side, top, bottom, side === sides[0]);
          const isLeft = side === "left", dual = sides.length === 2;
          const names = members.map(l => l.name);
          const units = [...new Set(members.map(l => l.unit || ""))];
          const unit = units.length > 1 ? "mixed units" : units[0];
          const suffix = unit ? " · " + unit : "";
          const xLeft = mobile ? 7 : pad, xRight = mobile ? width - 7 : width - right;
          const widthLimit = (xRight - xLeft) * (dual ? 0.48 : 1);
          const plotName = group.id.startsWith("plot:") && side === sides[0] ? group.label : "";
          const prefix = dual ? (isLeft ? "L  " : "R  ") : "";
          ctx.font = "600 11px 'Segoe UI', sans-serif";
          const nameSpace = widthLimit - ctx.measureText(prefix + suffix).width;
          let summary = (plotName ? [plotName, ...names.filter(name => name !== plotName)] : names).join(" · ");
          if (ctx.measureText(summary).width > nameSpace) {
            summary = plotName || (names[0] + (names.length > 1 ? " +" + (names.length - 1) : ""));
          }
          const heading = prefix + fitHeading(summary, nameSpace) + suffix;
          ctx.fillStyle = members.length === 1 ? members[0].tint : plot.muted;
          ctx.textAlign = isLeft ? "left" : "right";
          ctx.fillText(heading, isLeft ? xLeft : xRight, top - 8, widthLimit);
          descriptions.push(group.label + ", " + side + " axis, " + names.join(", ") +
            ", range " + formatScore.format(bounds.low) + " to " + formatScore.format(bounds.high) +
            (units.length > 1 ? ", mixed units (" + units.map(u => u || "unspecified").join(", ") + ")" :
              unit ? ", " + unit : ", unit unspecified"));
        }
        ctx.save();
        ctx.beginPath();
        ctx.rect(pad, top, plotWidth, bottom - top);
        ctx.clip();
        if (classification) {
          const bounds = scales[layers[0].side];
          const y = v => position(v, bounds, top, bottom);
          if (classification.binary) hline(y(0.5), plot["control-line"], true);
          else if (Number.isFinite(band)) {
            ctx.fillStyle = "rgba(155,162,170,.08)";
            ctx.fillRect(pad, y(band), plotWidth, y(-band) - y(band));
            hline(y(0), plot["control-line"], true);
          }
        }
        for (const item of layers) {
          if (item.candles) drawCandles(item, scales[item.side], top, bottom);
          else stroke(item, scales[item.side], top, bottom);
        }
        ctx.restore();
        const marketLayer = layers.find(item => item.index === -1);
        if (marketLayer) closeGuide(marketLayer, scales[marketLayer.side], top, bottom);
        if (classification) ribbon(classification, bottom + 5);
      });
      if (!groups.length) {
        ctx.textAlign = "left";
        ctx.fillStyle = plot.muted;
        ctx.fillText("No visible series", pad, 23);
      }
      canvas.removeAttribute("aria-hidden");
      canvas.setAttribute("role", "img");
      canvas.setAttribute("aria-label", descriptions.length ? descriptions.join(". ") : "No visible series");
      if (replay && last < end) {
        const after = edge(Math.max(start, last + 1));
        ctx.fillStyle = "rgba(16,18,20,.62)";
        ctx.fillRect(after, 0, width - right - after, height - 26);
      }
      ctx.font = "11px Consolas, monospace";
      ctx.fillStyle = plot.muted;
      const nticks = Math.min(span, Math.max(2, Math.floor(plotWidth / (mobile ? 97 : 125))));
      for (let j = 0; j < nticks; j++) {
        const i = start + Math.round(((span - 1) * j) / Math.max(1, nticks - 1)),
          date = new Date(timeAt(i) * 1000);
        const label = tickDate.format(date) + (span <= 168 ? " " + iso(timeAt(i)).slice(11, 16) : "");
        ctx.textAlign = j === 0 ? "left" : j === nticks - 1 ? "right" : "center";
        ctx.fillText(label, x(i), height - 7);
      }
      inspect();
      distributionRows();
    }
    function fetchVisible() {
      if (!remote) return true;
      const selected = currentOutputs();
      const columns = selected.join(",");
      const outside = cursor < start || cursor > end ? cursor : null;
      if (loaded && loaded.start <= start && loaded.end >= end && columns === loaded.columns &&
          (outside === null || outside === loaded.outside || (outside >= loaded.start && outside <= loaded.end))) {
        if (pendingWindow) pendingWindow.controller.abort();
        pendingWindow = null; windowStatus.textContent = ""; download.disabled = false;
        return true;
      }
      const key = [start, end, outside, columns].join(":");
      if (pendingWindow?.key === key) return false;
      pendingWindow?.controller.abort();
      const controller = new AbortController();
      const query = {key, controller, start, end, outside, columns};
      pendingWindow = query;
      updateQuote();
      windowStatus.textContent = "Loading recorded hours…";
      download.disabled = true;
      const parts = [[start, end]];
      if (outside !== null) parts.push([outside, outside]);
      Promise.all(parts.map(([lo, hi]) => remote.readWindow(timeAt(lo), timeAt(hi), selected, controller.signal)))
        .then(parts => {
          if (disposed || pendingWindow !== query) return;
          // Retain just the visible hours and the selected observation after a pan.
          rows = new Array(remote.row_count);
          prices = [];
          for (const o of outputs) { o.scores = []; o.labels = []; }
          for (const part of parts) {
            part.rows.forEach((row, i) => { rows[part.row_offset+i] = row; prices[part.row_offset+i] = row.close; });
            part.outputs.forEach((o, column) => {
              const dest = outputs[part.output_indices[column]];
              o.scores.forEach((v, i) => { dest.scores[part.row_offset+i] = v; dest.labels[part.row_offset+i] = o.labels[i]; });
            });
          }
          loaded = query; pendingWindow = null;
          schedule();
        }).catch(error => {
          if (disposed || pendingWindow !== query || controller.signal.aborted) return;
          pendingWindow = null; windowStatus.textContent = error.message;
        });
      return false;
    }
    function schedule() {
      if (!disposed && !raf)
        raf = requestAnimationFrame(() => {
          raf = 0;
          if (fetchVisible()) chart();
        });
    }
    function setResult(data) {
      if (disposed) return;
      hideGuides();
      const dataset = data?.dataset;
      candleStep = data?.window?.step ?? dataset?.step ?? 3600;
      const isRemote = typeof data?.readWindow === "function";
      const newRows = isRemote ? new Array(data.row_count) : Array.isArray(data?.rows) ? data.rows : [];
      const newId = data?.id ?? null;
      const keep =
        rows.length &&
        newRows.length &&
        archiveId === newId &&
        timeAt(0) <= (isRemote ? data.window.end : newRows.at(-1).time) &&
        (isRemote ? data.window.start : newRows[0].time) <= timeAt(rows.length - 1);
      const old = keep
        ? {
            cursor: timeAt(cursor),
            asOf: timeAt(asOf),
            start: timeAt(start),
          }
        : null;
      const market = getMarket?.();
      pendingWindow?.controller.abort();
      pendingWindow = null; loaded = null;
      remote = isRemote ? data : null;
      windowStatus.textContent = ""; download.disabled = false;
      const knownMarket = data?.dataset_revision && data.dataset_revision === market?.revision;
      const datasetId = dataset?.id || data?.graph?.dataset_id;
      const legacy5m = ["btc-5m-noise-v1", "btc-5m-clock-v1"].includes(datasetId);
      const historicalReference = datasetId === "btc-1h-hawkes-github-v1";
      const registered = dataset?.instrument && datasetId !== "btc-spot-1h" && !legacy5m && !historicalReference;
      priceName = legacy5m ? "BTCUSDT perp" : historicalReference ? "BTCUSDT reference" :
        registered ? dataset.instrument + (dataset.market_type === "spot" ? " spot" : "") :
        marketName(knownMarket ? market.source : null);
      priceCurrency = dataset?.quote_currency || "USDT";
      const instrument = registered ? "market." + datasetId : priceName === "Binance spot BTC" ? "binance-spot-btcusdt" :
        priceName === "Synthetic BTC" ? "synthetic-btc" : "revision." + (data?.dataset_revision || "unknown");
      priceKey = "price." + instrument;
      rows = newRows;
      archiveId = newId;
      datasetEnd = Number.isFinite(data?.dataset_end) ? data.dataset_end : null;
      outputs = Array.isArray(data?.outputs)
        ? data.outputs.map((o, i) => {
            const spec = data.graph?.outputs?.[i];
            const declared = String(spec?.unit || o.unit || "").trim();
            const code = declared.toUpperCase();
            const unit = code === "PRICE" ? priceCurrency : code;
            const priceUnit = unit === priceCurrency || currencyCodes.has(unit) || data.market_quotes?.includes(unit);
            const availability = o.decision_lookahead ?? o.lookahead;
            return { ...o, unit: priceUnit ? unit : declared, availability, role: spec?.role, graphColor: QuantOutputStyle.color(spec),
              priceUnit, binary: code === "BINARY" };
          })
        : [];
      prices = remote ? [] : rows.map(r => r.close);
      const occurrences = new Map();
      axisKeys = outputs.map((o) => {
        const count = occurrences.get(o.node) || 0;
        occurrences.set(o.node, count + 1);
        return "node." + JSON.stringify([data.graph?.name || "Chart", o.node, count]);
      });
      occurrences.clear();
      outputKeys = outputs.map((o) => {
        const identity = JSON.stringify([instrument, data.graph?.name || "Chart", o.node, o.name || ""]);
        const count = occurrences.get(identity) || 0;
        occurrences.set(identity, count + 1);
        return count ? identity + "#" + count : identity;
      });
      setVisibility();
      empty.hidden = rows.length > 0;
      body.hidden = !rows.length;
      if (old) {
        const at = (t) => clip(Math.round((t - timeAt(0)) / candleStep), 0, rows.length - 1);
        asOf = at(old.asOf);
        cursor = at(old.cursor);
        start = at(old.start);
      } else {
        stop();
        replay = false;
        replayButton.setAttribute("aria-pressed", "false");
        range = 0;
        zoom.value = "0";
        start = 0;
        cursor = asOf = Math.max(0, rows.length - 1);
      }
      if (!rows.length) {
        picked.textContent = "No observation";
        priceValue.replaceChildren();
        readings.replaceChildren();
        countRange.textContent = "";
        legend.replaceChildren();
        bars.replaceChildren();
        distribution.hidden = true;
        return;
      }
      if (old) showViewport(start, range || rows.length);
      else restoreViewport();
      slider.max = String(rows.length - 1);
      chipsForOutputs();
      palette.refresh();
      schedule();
    }
    zoom.onchange = () => {
      if (zoom.value === "custom") return;
      const count = Math.min(rows.length, Number(zoom.value) || rows.length);
      showViewport(cursor - Math.floor(count / 2), count);
      rememberViewport();
    };
    zoomIn.onclick = () => magnify(0.65);
    zoomOut.onclick = () => magnify(1 / 0.65);
    resetZoom.onclick = () => { showViewport(0, rows.length); rememberViewport(); };
    prev.onclick = () => step(-1);
    next.onclick = () => step(1);
    slider.oninput = () => {
      stop();
      select(Number(slider.value), true);
    };
    replayButton.onclick = () => {
      stop();
      replay = !replay;
      replayButton.setAttribute("aria-pressed", String(replay));
      if (replay) {
        asOf = start;
        cursor = start;
      }
      schedule();
    };
    play.onclick = () => {
      if (timer !== null) {
        stop();
        return;
      }
      if (asOf >= rows.length - 1) select(start === asOf ? 0 : start, true);
      play.textContent = "Pause";
      timer = setInterval(() => {
        if (asOf >= rows.length - 1 || document.hidden || !frame.getClientRects().length) {
          stop();
          return;
        }
        step(1);
      }, 380);
    };
    function pointerRatio(e) {
      return clip((e.clientX - frame.getBoundingClientRect().left - pad) / plotWidth, 0, 1);
    }
    let drag = null;
    frame.addEventListener(
      "wheel",
      (e) => {
        if (!rows.length) return;
        e.preventDefault();
        const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? frame.clientHeight : 1;
        if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) {
          panBy(
            Math.sign(e.deltaX) * Math.max(1, Math.round((Math.abs(e.deltaX) * unit * span) / plotWidth)),
          );
        } else {
          magnify(Math.exp(clip(e.deltaY * unit * 0.0025, -1.5, 1.5)), pointerRatio(e));
        }
      },
      { passive: false },
    );
    frame.onpointerdown = (e) => {
      if (e.button !== 0 || !e.isPrimary || !rows.length) return;
      drag = { id: e.pointerId, x: e.clientX, start, moved: false };
      frame.setPointerCapture(e.pointerId);
      frame.focus({ preventScroll: true });
    };
    frame.onpointermove = (e) => {
      if (drag && drag.id === e.pointerId) {
        const dx = e.clientX - drag.x;
        if (Math.abs(dx) >= 4) drag.moved = true;
        if (drag.moved) {
          hideGuides();
          frame.classList.add("qa-panning");
          showViewport(drag.start - (dx * span) / plotWidth, span);
        }
      } else if (e.pointerType === "mouse" && !e.buttons) pointer(e);
    };
    frame.onpointerup = (e) => {
      if (!drag || drag.id !== e.pointerId) return;
      if (drag.moved) rememberViewport();
      else pointer(e);
      drag = null;
      frame.classList.remove("qa-panning");
      if (frame.hasPointerCapture(e.pointerId)) frame.releasePointerCapture(e.pointerId);
    };
    frame.onpointercancel = frame.onlostpointercapture = () => {
      if (drag?.moved) rememberViewport();
      drag = null;
      frame.classList.remove("qa-panning");
    };
    function pointer(e) {
      const rect = frame.getBoundingClientRect();
      const x = e.clientX - rect.left - pad;
      if (x < 0 || x > plotWidth) { hideGuides(); return; }
      const hour = clip(start + Math.floor(x * span / plotWidth), start, end);
      if (replay && hour > asOf) { hideGuides(); return; }
      inspectingChart = true;
      cursorY = e.clientY - rect.top;
      select(hour, false);
    }
    frame.onpointerleave = e => { if (e.pointerType === "mouse") hideGuides(); };
    frame.onblur = hideGuides;
    frame.onkeydown = (e) => {
      inspectingChart = true;
      cursorY = null;
      if (["+", "=", "-", "0"].includes(e.key)) {
        e.preventDefault();
        if (e.key === "0") resetZoom.onclick();
        else magnify(e.key === "-" ? 1 / 0.65 : 0.65);
        return;
      }
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
      e.preventDefault();
      if (e.shiftKey && (e.key === "ArrowLeft" || e.key === "ArrowRight")) {
        panBy((e.key === "ArrowLeft" ? -1 : 1) * Math.max(1, Math.round(span / 5)));
        return;
      }
      select(
        e.key === "Home" ? start : e.key === "End" ? end : cursor + (e.key === "ArrowLeft" ? -1 : 1),
        false,
      );
    };
    download.onclick = () => {
      if (!fetchVisible()) return;
      const active = currentOutputs(),
        quote = (value) => '"' + String(value ?? "").replaceAll('"', '""') + '"';
      const columns = ["time_utc", "open", "high", "low", "close", "volume"];
      for (const i of active) {
        const o = outputs[i],
          name = o.name + " [" + o.node + "]";
        if (isPrice(o)) columns.push("price_usdt " + name, "available_at_utc " + name);
        else columns.push("score " + name, "label " + name, "available_at_utc " + name);
      }
      const lines = [columns.map(quote).join(",")];
      for (let i = start; i <= (replay ? Math.min(end, asOf) : end); i++) {
        const r = rows[i],
          cells = [iso(r.time), r.open, r.high, r.low, r.close, r.volume];
        for (const j of active) {
          const o = outputs[j],
            s = status(o, i);
          cells.push(s === "pending" ? "" : o.scores[i]);
          if (!isPrice(o)) cells.push(words[s]);
          cells.push(iso(r.time + candleStep * o.availability));
        }
        lines.push(cells.map(quote).join(","));
      }
      const url = URL.createObjectURL(new Blob([lines.join("\r\n")], { type: "text/csv;charset=utf-8" }));
      const a = el("a");
      a.href = url;
      a.download = "btc-targets-" + iso(timeAt(start)).slice(0, 10) + (replay ? "-as-of" : "") + ".csv";
      document.body.append(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 2000);
    };
    const observer = new ResizeObserver(schedule);
    observer.observe(frame);
    observer.observe(axes.panel);
    observer.observe(palette.panel);
    if (options.separateDetails) {
      observer.observe(inspection);
      observer.observe(distribution);
    }
    const api = {
      setResult, applySettings, refresh: schedule,
      showOutput(index) {
        if (!outputs[index]) return;
        if (!visible[index]) {
          visibility[axisKeys[index]] = true;
          setVisibility();
          savePane({ visible: { ...visibility } });
          chipsForOutputs();
        }
        if (!replay) {
          const lastValue = outputs[index].scores.findLastIndex(Number.isFinite);
          if (lastValue >= 0) select(lastValue, true);
        }
        chips.querySelector('[data-output="' + index + '"]')?.focus();
        schedule();
      },
      sections: { inspection, distribution },
      destroy() {
        if (disposed) return;
        disposed = true;
        pendingWindow?.controller.abort();
        stop();
        observer.disconnect();
        cancelAnimationFrame(raf);
        palette.destroy();
        axes.destroy();
        mounts.delete(host);
        panel.remove();
        inspection.remove();
        distribution.remove();
      },
    };
    applySettings(options.settings);
    mounts.set(host, api);
    return api;
  }
  window.QuantCharts = { mount, marketName, colorControls, stateEntry, markEntry, chosenColor };
})();
