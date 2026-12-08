/* Candle bounds, source availability, exact fills and intrabar intervals use the replay clock. */
(() => {
  "use strict";
  const HOUR = 3600000, DAY = 24 * HOUR;
  const stamp = ms => new Date(ms).toISOString().slice(0, 16).replace("T", " ");
  const normalPrice = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format;
  const smallPrice = new Intl.NumberFormat("en-US", { maximumFractionDigits: 8 }).format;
  const price = x => Math.abs(x) < 1 ? smallPrice(x) : normalPrice(x);
  const clamp = (n, low, high) => Math.max(low, Math.min(high, n));
  const ns = "http://www.w3.org/2000/svg";
  let serial = 0;
  function html(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    return node;
  }
  function button(label, text, action) {
    const node = html("button", "", text);
    node.type = "button";
    node.title = label;
    node.setAttribute("aria-label", label);
    node.onclick = action;
    return node;
  }
  function svg(tag, attrs, parent, text) {
    const e = document.createElementNS(ns, tag);
    for (const [k,v] of Object.entries(attrs)) e.setAttribute(k, v);
    if (text != null) e.textContent = text;
    parent?.append(e);
    return e;
  }
  function firstAt(array, t, key) {
    let a = 0, b = array.length;
    while (a < b) {
      const m = (a + b) >>> 1;
      if (key(array[m]) < t) a = m + 1; else b = m;
    }
    return a;
  }
  // Sample only for display. Keep first, last and both extremes in time order at each pixel.
  function linePath(bars, values, from, to, step, x, y) {
    let d="", connected=false, bucket=null;
    function emit() {
      if (!bucket) return;
      const ids=[...new Set([bucket.first,bucket.low,bucket.high,bucket.last])].sort((a,b)=>a-b);
      for (const id of ids) {
        d+=(connected ? "L" : "M")+x(bars[id][0]+step)+","+y(values[id]);
        connected=true;
      }
      bucket=null;
    }
    for (let i=from; i<to; i++) {
      if (!Number.isFinite(values[i]) || (i>from && bars[i][0]!==bars[i-1][0]+step)) {
        emit(); connected=false;
      }
      if (!Number.isFinite(values[i])) continue;
      const px=Math.floor(x(bars[i][0]+step));
      if (!bucket || px!==bucket.px) {
        emit(); bucket={first:i,last:i,low:i,high:i,px};
      } else {
        bucket.last=i;
        if (values[i]<values[bucket.low]) bucket.low=i;
        if (values[i]>values[bucket.high]) bucket.high=i;
      }
    }
    emit();
    return d;
  }
  const layers = [["signals", "◇ Decisions"], ["values","Signal line"], ["entries", "▲ Entries"], ["exits", "× Exits"], ["stops", "┄ Stop"]];
  const decisionLabel = s => s.exit_label === 1 ? "Graph exit condition" : s.side + " signal";
  const layerLabel = k => k === "values" ? "Show signal line" : "Show " + k;
  const valueFmt = new Intl.NumberFormat("en-US", {maximumSignificantDigits:5}).format;
  const colors = [
    {key:"backtest.candle.up",label:"Rising candle",fallback:"#82aaa4"},
    {key:"backtest.candle.down",label:"Falling candle",fallback:"#b28580"},
    {key:"backtest.signal",label:"Decision signal",fallback:"#91b5d3"},
    QuantCharts.stateEntry("long"), QuantCharts.stateEntry("short"),
    {key:"backtest.stop",label:"Active stop",fallback:"#e4b574"},
    {key:"backtest.signal.line",label:"Signal line",fallback:"#a6acd5"},
  ];

  function create(host, {onSelect} = {}) {
    const root = html("section", "btc-plot"), tools = html("div", "btc-plot-tools");
    const legend = html("div", "btc-plot-layers"), nav = html("div", "btc-plot-nav");
    const frame = html("div", "btc-plot-frame"), empty = html("p", "btc-plot-empty", "Run a backtest to chart its trades.");
    const label = html("strong", "btc-plot-name", "Price");
    const readout = html("output", "btc-plot-readout");
    readout.setAttribute("aria-live","off");
    const art = svg("svg", {class:"btc-plot-svg",role:"group",tabindex:0}, frame);
    frame.append(empty);
    const clipId = "btc-window-" + ++serial;
    host.append(root);
    const enabled = {};
    for (const [key, name] of layers) {
      let saved;
      try { saved = localStorage.getItem("quant-lab.backtest.chart." + key); } catch {}
      enabled[key] = saved == null ? key !== "values" : saved !== "off";
      const b = button(layerLabel(key), name, () => {
        enabled[key] = !enabled[key];
        b.setAttribute("aria-pressed", String(enabled[key]));
        try { localStorage.setItem("quant-lab.backtest.chart." + key, enabled[key] ? "on" : "off"); } catch {}
        draw();
      });
      b.dataset.layer = key;
      b.setAttribute("aria-pressed", String(enabled[key]));
      legend.append(b);
    }
    let bars = [], trades = [], signals = [], stops = [], values = [], unit = "", signalName = "", quoteCurrency = "USDT";
    let tradeMap = new Map(), selected = null;
    const lineButton = legend.querySelector('[data-layer="values"]');
    let step = 300000, minT = 0, maxT = 0, lo = 0, hi = 0, layout, hoverMs = null, drag, pending = 0, destroyed = false;
    const navButtons = [
      button("Pan earlier","‹",() => pan(-0.65)),
      button("Zoom out","−",() => zoom(1.7)),
      button("Zoom in","+",() => zoom(1 / 1.7)),
      button("Pan later","›",() => pan(0.65)),
      button("Fit selected trade","Trade",() => selectTrade(selected, {focus:true})),
      button("Fit full backtest","All",() => domain(minT, maxT)),
    ];
    nav.append(...navButtons);
    let indicators = [];
    const indicatorPanel = html("div","btc-indicators");
    indicatorPanel.hidden = true;
    const indicatorToggle = button("Price indicators","Indicators",() => {
      indicatorPanel.hidden = !indicatorPanel.hidden;
      indicatorToggle.setAttribute("aria-expanded",String(!indicatorPanel.hidden));
    });
    indicatorToggle.setAttribute("aria-expanded","false");
    const colorEntries = () => colors.concat(indicators.map(s=>s.color));
    const palette = QuantCharts.colorControls(colorEntries, () => {
      colorEntries().forEach((v, i) => root.style.setProperty("--bt-ink-" + i, QuantCharts.chosenColor(v.key, v.fallback)));
    });
    palette.sync();
    tools.append(label, legend, nav, indicatorToggle, palette.toggle);
    root.append(tools, indicatorPanel, palette.panel, frame, readout);
    function domain(left, right) {
      if (!bars.length) return;
      const span = clamp(right-left, Math.min(7*step,maxT-minT), maxT-minT);
      lo = clamp((left+right-span)/2, minT, maxT-span);
      hi = lo + span;
      hoverMs = null;
      draw();
    }
    function zoom(factor, pivot = (lo+hi)/2) {
      domain(pivot+(lo-pivot)*factor, pivot+(hi-pivot)*factor);
    }
    function pan(part) { const delta = part*(hi-lo); domain(lo+delta,hi+delta); }
    function selectTrade(id, {focus = false} = {}) {
      selected = tradeMap.has(id) ? id : null;
      if (focus && selected != null) {
        const trade = tradeMap.get(selected);
        const pad = Math.max(12*step, (trade.exit_ms-trade.decision_ms)*.3);
        domain(trade.decision_ms-pad, trade.exit_ms+pad);
      } else draw();
    }
    function setRun(run, id = null) {
      step = Number.isSafeInteger(run?.step_ms) && run.step_ms > 0 ? run.step_ms : 300000;
      const venue = run?.execution_model === "github_signed_close_log_returns" ? "reference" :
        (run?.instrument || "").includes("SPOT") ? "spot" : "USD-M perp";
      quoteCurrency = run?.market?.quote_currency || "USDT";
      const symbol = run?.market?.display_instrument || "BTCUSDT";
      label.textContent = run ? symbol+" "+venue+" · "+(step===HOUR?"1h":step/60000+"m") : "Price";
      art.setAttribute("aria-label", label.textContent+" execution chart. Arrow keys inspect candles. Plus and minus zoom.");
      bars = run?.bars || []; signals = run?.signals || [];
      indicatorPanel.replaceChildren();
      indicators=(run?.price_series || []).filter(s=>s.unit===quoteCurrency && s.values?.length===bars.length).map((s,i)=>{
        const key="backtest.overlay."+s.node, name=s.name || s.node;
        const color={key,label:name,fallback:["#b6aea2","#8fb7bf","#b58da7","#a6b981"][i%4]};
        const row=html("label"), box=html("input");
        box.type="checkbox";
        try { box.checked=localStorage.getItem("quant-lab."+key)==="on"; } catch {}
        box.onchange=()=>{
          try { localStorage.setItem("quant-lab."+key,box.checked?"on":"off"); } catch {}
          draw();
        };
        row.append(box,document.createTextNode(name)); indicatorPanel.append(row);
        return {...s,color,box};
      });
      indicatorToggle.disabled=!indicators.length;
      if (!indicators.length) { indicatorPanel.hidden=true; indicatorToggle.setAttribute("aria-expanded","false"); }
      palette.refresh(); palette.sync();
      values = run?.signal_values || [];
      unit = run?.signal_unit || "";
      signalName = run?.settings?.signal || "Signal";
      lineButton.disabled = !values.length;
      trades = run?.trades || []; stops = run?.stops || [];
      tradeMap = new Map(trades.map(t => [t.id,t]));
      selected = tradeMap.has(id) ? id : null;
      minT = bars[0]?.[0] || 0;
      maxT = bars.length ? bars[bars.length-1][0]+step : 0;
      lo = minT; hi = Math.min(maxT,minT + 288*step);
      hoverMs = null; drag = null;
      if (selected) selectTrade(selected, {focus:true}); else draw();
    }
    const barT = r => r[0], signalT = r => r.decision_ms;
    function draw() {
      cancelAnimationFrame(pending); pending = 0;
      if (destroyed) return;
      const w = Math.max(64,frame.clientWidth), h = Math.max(140,frame.clientHeight);
      const withLine = enabled.values && values.length;
      const left = 5, right = Math.max(16,w-71), top = 14, chartBottom = h-26;
      const bottom = chartBottom - (withLine ? clamp(Math.round(h*.23),42,90) : 0);
      art.setAttribute("viewBox", "0 0 "+w+" "+h);
      art.replaceChildren(); layout = null;
      empty.hidden = !!bars.length;
      navButtons.forEach((b, i) => b.disabled = !bars.length || (i === 4 && !selected));
      if (!bars.length) { readout.textContent = ""; return; }
      root.dataset.startMs = Math.round(lo); root.dataset.endMs = Math.round(hi);
      root.dataset.selectedTrade = selected || "";
      const x = t => left+(right-left)*(t-lo)/(hi-lo);
      const inView = t => lo <= t && t <= hi;
      const a = firstAt(bars,lo-step+1,barT), b = firstAt(bars,hi,barT);
      const sa = firstAt(signals,lo,signalT), sb = firstAt(signals,hi+1,signalT);
      const ta = firstAt(stops,lo-step+1,barT), tb = firstAt(stops,hi,barT);
      const from=firstAt(bars,lo-step,barT), to=firstAt(bars,hi-step+1,barT);
      let low = Infinity, high = -Infinity;
      function include(p) { if (Number.isFinite(p)) { low = Math.min(low,p); high = Math.max(high,p); } }
      for (let i=a; i<b; i++) { include(bars[i][3]); include(bars[i][2]); }
      for (const s of indicators) if (s.box.checked) for (let i=from; i<to; i++) include(s.values[i]);
      if (enabled.stops) for (let i=ta; i<tb; i++) include(stops[i][1]);
      if (enabled.signals) for (let i=sa; i<sb; i++) include(signals[i].price);
      const markers = [];
      for (const trade of trades) {
        if (enabled.entries && inView(trade.entry_ms)) {
          markers.push([trade,"entry",trade.entry_ms,trade.entry_price]);
          include(trade.entry_price);
        }
        if (enabled.exits && trade.exit_ms >= lo && (trade.exit_time_exact ? trade.exit_ms : trade.exit_bar_ms) <= hi) {
          const time = trade.exit_time_exact ? trade.exit_ms : (trade.exit_bar_ms+trade.exit_ms)/2;
          markers.push([trade,"exit",time,trade.exit_price]);
          include(trade.exit_price);
        }
      }
      if (!Number.isFinite(low)) {
        const n = Math.min(a,bars.length-1); low = bars[n][4]; high = low;
      }
      const pad = Math.max(.1,(high-low)*.09); low -= pad; high += pad;
      const y = p => bottom-(bottom-top)*(p-low)/(high-low);
      const time = px => lo+(px-left)*(hi-lo)/(right-left);
      const defs = svg("defs", {}, art);
      svg("rect", {x:left,y:1,width:right-left,height:bottom+8}, svg("clipPath",{id:clipId},defs));
      const plot = svg("g", {"clip-path":"url(#"+clipId+")"}, art);
      for (let i=0; i<4; i++) {
        const val = low+(high-low)*(i+.35)/3.7, yy = y(val);
        svg("line", {x1:left,x2:right,y1:yy,y2:yy,class:"btc-chart-grid"},plot);
        svg("text", {x:right+6,y:yy+3},art,price(val));
      }
      const desiredTick = (hi-lo)/(w > 650 ? 4 : 2);
      const intervals = [1,2,5,10,15,30,60,120,240,360,720,1440,2880,10080,20160,43200,86400,172800]
        .map(minutes=>minutes*60000);
      const tick = intervals.reduce((a,b)=>Math.abs(a-desiredTick)<Math.abs(b-desiredTick)?a:b);
      for (let t=Math.ceil(lo/tick)*tick; t<=hi; t+=tick) {
        const date = stamp(t);
        const px=x(t), anchor=px-left<35?"start":right-px<35?"end":"middle";
        svg("text", {x:px,y:h-5,"text-anchor":anchor},art,
          hi-lo > 3*DAY ? date.slice(5,10) : hi-lo>12*HOUR ? date.slice(5) : date.slice(11));
      }
      const active = tradeMap.get(selected);
      if (active && active.entry_ms < hi && active.exit_ms >= lo)
        svg("rect", {x:x(active.entry_ms),y:top,width:Math.max(1,x(active.exit_ms)-x(active.entry_ms)),height:bottom-top,
          class:"btc-trade-range"}, plot);

      // Combine contiguous candles at pixel density. Each bucket retains both extremes.
      const groups = [];
      for (let i=a; i<b; i++) {
        const [t,o,high,low,c] = bars[i];
        const bucket = Math.floor(x(t+step/2)/3);
        const prev = groups[groups.length-1];
        if (prev && prev.bucket === bucket && t === prev.end) {
          prev.end=t+step; prev.high=Math.max(prev.high,high); prev.low=Math.min(prev.low,low); prev.c=c;
        } else groups.push({bucket,start:t,end:t+step,o,high,low,c});
      }
      const wicks = ["",""], bodies = ["",""];
      for (const group of groups) {
        const index = group.c >= group.o ? 0 : 1;
        const cx = x((group.start+group.end)/2);
        const bodyWidth = clamp((x(group.end)-x(group.start))*.7,1,18);
        wicks[index] += "M"+cx+","+y(group.high)+"V"+y(group.low);
        const yy = Math.min(y(group.c),y(group.o)), bh = Math.max(1,Math.abs(y(group.c)-y(group.o)));
        bodies[index] += "M"+(cx-bodyWidth/2)+","+yy+"h"+bodyWidth+"v"+bh+"h"+(-bodyWidth)+"Z";
      }
      wicks.forEach((d,i) => {
        svg("path", {d,fill:"none",stroke:"var(--bt-ink-"+i+")"},plot);
        svg("path", {d:bodies[i],fill:"var(--bt-ink-"+i+")"},plot);
      });
      indicators.forEach((s,i)=>{
        if (s.box.checked) svg("path",{d:linePath(bars,s.values,from,to,step,x,y),fill:"none",
          stroke:"var(--bt-ink-"+(colors.length+i)+")","data-price-series":s.node},plot);
      });
      if (enabled.stops) {
        const paths=["",""]; let lastEnd, lastId;
        for (let i=ta; i<tb; i++) {
          const [t,p,id] = stops[i], trade = tradeMap.get(id);
          if (!Number.isFinite(p) || !trade) continue;
          const end = Math.min(t+step, trade.exit_ms);
          if (end <= t) continue;
          const connect = lastEnd===t && lastId===id, index = id===selected ? 1 : 0;
          paths[index] += (connect?"V"+y(p):"M"+x(t)+","+y(p))+"H"+x(end);
          lastEnd=end; lastId=id;
        }
        paths.forEach((d,i) => svg("path", {d, class:"btc-active-stop"+(i?" btc-selected-stop":""), "data-stop-layer":i?"selected":"other"},plot));
      }
      if (enabled.signals) {
        // A setup belongs to its completed candle. Its hollow diamond sits at the decision clock.
        let d = ""; const used = new Set();
        for (let i=sa; i<sb; i++) {
          const s = signals[i], cx = x(s.decision_ms), cy = y(s.price);
          if (sb-sa<=100) {
            const text = decisionLabel(s)+" · "+s.status.replace(/_/g," ")+" · "+stamp(s.decision_ms)+" UTC";
            const marker = svg("circle",{cx,cy,r:5,fill:"transparent",role:"button",tabindex:0,
              "aria-label":text,"data-source-ms":s.bar_ms,"data-linked-trade":s.trade_id || ""},plot);
            svg("title",{},marker,text);
          }
          const cell = Math.floor(cx/3)+":"+Math.floor(cy/3);
          if (used.has(cell)) continue;
          used.add(cell);
          d += "M"+cx+","+(cy-3)+"l3,3 -3,3 -3,-3Z";
        }
        svg("path", {d,class:"btc-signal","data-signal-count":sb-sa}, plot);
      }
      // Keep fills interactive at their individual prices, including legs sharing a timestamp.
      // A triangle points to the exact entry; its body is offset from the exit cross.
      for (const [trade,kind,t,p] of markers) {
        const entry = kind === "entry", exact = entry || trade.exit_time_exact;
        const cx=x(t), cy=y(p), sign=trade.side==="long"?1:-1;
        const name = kind+" · "+trade.side+" · "+price(p)+" "+quoteCurrency+" · "+
          (exact ? stamp(t)+" UTC" : stamp(trade.exit_bar_ms)+"–"+stamp(trade.exit_ms).slice(11)+" UTC · intrabar time unknown");
        const g=svg("g", {class:"btc-marker"+(trade.id===selected?" btc-selected-marker":""), role:"button",tabindex:0,
          "aria-label":name,"aria-pressed":String(trade.id===selected),"data-trade-id":trade.id,"data-marker":kind,
          "data-time-ms":entry?trade.entry_ms:trade.exit_ms,"data-time-exact":String(exact),"data-price":p},plot);
        const ink = sign===1 ? "var(--bt-ink-3)" : "var(--bt-ink-4)";
        svg("title",{},g,name);
        svg("circle",{cx,cy:entry?cy+sign*7:cy,r:8,fill:"transparent"},g);
        if (entry)
          svg("path",{d:"M"+cx+","+cy+"l-4.8,"+(sign*8.6)+"h9.6Z",fill:ink,class:"btc-entry"},g);
        else {
          if (!exact) svg("path", {d:"M"+x(trade.exit_bar_ms)+","+cy+"H"+x(trade.exit_ms),stroke:ink,class:"btc-intrabar"},g);
          svg("path",{d:"M"+(cx-3.5)+","+(cy-3.5)+"l7,7m-7,0l7,-7",stroke:ink,class:"btc-exit"},g);
        }
      }
      if (withLine) {
        const trackTop=bottom+16;
        let min=Infinity, max=-Infinity;
        for (let i=from; i<to; i++) {
          if (Number.isFinite(values[i])) { min=Math.min(min,values[i]); max=Math.max(max,values[i]); }
        }
        const track=svg("g",{"data-signal-unit":unit},art);
        svg("line",{x1:left,x2:right,y1:bottom+6,y2:bottom+6,class:"btc-chart-grid"},track);
        svg("text",{x:left+3,y:trackTop+1},track,signalName+" · "+(unit || "unit unspecified"));
        if (min<=max) {
          const sy = p => max===min ? (chartBottom+trackTop)/2 : chartBottom-(p-min)*(chartBottom-trackTop)/(max-min);
          svg("text",{x:right+6,y:sy(max)+3},track,valueFmt(max));
          if (min!==max) svg("text",{x:right+6,y:sy(min)+3},track,valueFmt(min));
          svg("path",{d:linePath(bars,values,from,to,step,x,sy),class:"btc-signal-line"},track);
        }
      }
      const cursor=svg("line",{class:"btc-crosshair",y1:top,y2:chartBottom,visibility:"hidden"},art);
      layout={x,time,cursor,left,right};
      showBar();
    }
    function showBar() {
      if (!layout) return;
      const {x,cursor} = layout;
      const selectedTrade = tradeMap.get(selected);
      const index = hoverMs == null ? -1 : firstAt(bars,hoverMs,barT);
      const bar = bars[index];
      if (!bar || bar[0] !== hoverMs) {
        cursor.setAttribute("visibility","hidden");
        readout.textContent = stamp(lo)+" — "+stamp(hi)+" UTC" +
          (selectedTrade ? " · "+selectedTrade.side+" · "+price(selectedTrade.entry_price)+" → "+price(selectedTrade.exit_price) : "");
        return;
      }
      const [t,o,h,l,c] = bar;
      const sig=signals[firstAt(signals,t+step,signalT)], s=stops[firstAt(stops,t,barT)];
      const px=x(t+step/2);
      cursor.setAttribute("x1",px);cursor.setAttribute("x2",px);cursor.setAttribute("visibility","visible");
      readout.textContent = stamp(t)+" UTC · O "+price(o)+"  H "+price(h)+"  L "+price(l)+"  C "+price(c)
        +(enabled.values && values.length ? " · "+signalName+" "+(Number.isFinite(values[index])?valueFmt(values[index])+(unit?" "+unit:""):"unavailable") : "")
        +indicators.filter(s=>s.box.checked && Number.isFinite(s.values[index])).map(s=>" · "+s.color.label+" "+price(s.values[index])).join("")
        +(enabled.signals && sig?.bar_ms===t ? " · "+decisionLabel(sig)+" ("+sig.status.replace(/_/g," ")+")" : "")
        +(enabled.stops && s?.[0]===t ? " · stop "+price(s[1]) : "");
    }
    function clickMarker(e) {
      const marker=e.target.closest("[data-trade-id],[data-source-ms]");
      if (!marker) return;
      if (e.type==="keydown" && ![" ","Enter"].includes(e.key)) return;
      e.preventDefault();
      const {linkedTrade,sourceMs,tradeId,marker:kind} = marker.dataset;
      const id = tradeId || linkedTrade;
      if (id) { if (onSelect) onSelect(id); else selectTrade(id); }
      if (sourceMs!=null) { hoverMs=Number(sourceMs); showBar(); }
      if (e.type==="keydown") {
        const target = kind ? '[data-marker="'+kind+'"][data-trade-id="'+CSS.escape(id)+'"]'
          : '[data-source-ms="'+sourceMs+'"]';
        art.querySelector(target)?.focus({preventScroll:true});
      }
    }
    art.addEventListener("click",clickMarker);
    art.addEventListener("keydown",e => {
      if (e.target.closest("[data-trade-id],[data-source-ms]") && [" ","Enter"].includes(e.key)) { clickMarker(e); return; }
      if (!bars.length) return;
      if (e.key==="+" || e.key==="=") zoom(1/1.7);
      else if (e.key==="-") zoom(1.7);
      else if (["ArrowLeft","ArrowRight"].includes(e.key)) {
        const delta=e.key==="ArrowLeft"?-1:1;
        const start=hoverMs ?? (lo+hi)/2;
        const idx=clamp(firstAt(bars,start,barT)+(delta<0 || hoverMs!=null ? delta:0),0,bars.length-1);
        const t=bars[idx][0];
        if (t<lo || t+step>hi) { const half=(hi-lo)/2; domain(t-half,t+half); }
        hoverMs=t; showBar();
      } else return;
      e.preventDefault();
    });
    art.addEventListener("wheel",e => {
      if (!layout || e.deltaY===0) return;
      e.preventDefault();
      const px=clamp(e.clientX-art.getBoundingClientRect().left,layout.left,layout.right);
      zoom(e.deltaY<0?.8:1.25,layout.time(px));
    },{passive:false});
    art.addEventListener("pointerdown",e => {
      if (!layout || e.button!==0 || e.target.closest("[data-trade-id],[data-source-ms]")) return;
      drag={x:e.clientX,lo,hi,width:layout.right-layout.left,pointer:e.pointerId};
      art.setPointerCapture(e.pointerId);
      art.classList.add("btc-dragging");
    });
    art.addEventListener("pointermove",e => {
      if (!layout) return;
      if (drag && drag.pointer===e.pointerId) {
        const dt=(drag.x-e.clientX)*(drag.hi-drag.lo)/drag.width;
        domain(drag.lo+dt,drag.hi+dt);
      } else {
        const px=e.clientX-art.getBoundingClientRect().left;
        const s=e.target.closest("[data-source-ms]");
        hoverMs=s ? Number(s.dataset.sourceMs) : px<layout.left || px>layout.right ? null : Math.floor(layout.time(px)/step)*step;
        showBar();
      }
    });
    art.addEventListener("lostpointercapture",() => { drag=null; art.classList.remove("btc-dragging"); });
    art.addEventListener("pointerleave",() => { if (!drag) { hoverMs=null; showBar(); } });
    const observer = new ResizeObserver(() => {
      if (!destroyed && !pending) pending=requestAnimationFrame(draw);
    });
    observer.observe(frame);
    setRun(null);
    return {setRun, selectTrade, destroy() {
      destroyed=true; cancelAnimationFrame(pending); observer.disconnect(); palette.destroy(); root.remove();
    }};
  }
  window.BacktestChart = { create };
})();
