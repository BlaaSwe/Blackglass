"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const nav = $("viewNavigation"), toggle = $("mobileViews"), tools = $("moreViews");
  function setMobile(open, focus = false) {
    toggle.setAttribute("aria-expanded", String(open));
    if (focus) toggle.focus();
  }
  function syncView() {
    const active = nav.querySelector('[aria-current="page"]');
    if (active) {
      $("mobileViewName").textContent = active.title || active.textContent.trim();
      if (tools.contains(active)) tools.open = true;
    }
  }
  toggle.onclick = () => setMobile(toggle.getAttribute("aria-expanded") !== "true");
  nav.addEventListener("click", event => {
    if (event.target.closest("[data-tab],[data-space-route]") && toggle.offsetWidth) setMobile(false, true);
  });
  document.addEventListener("click", event => {
    if (!nav.contains(event.target) && !toggle.contains(event.target)) setMobile(false);
  });
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    if (toggle.offsetWidth && toggle.getAttribute("aria-expanded") === "true") setMobile(false, true);
    else if (tools.open && tools.contains(document.activeElement)) {
      tools.open = false;
      tools.querySelector("summary").focus();
    }
  });
  new MutationObserver(syncView).observe(nav, {subtree:true, childList:true, attributes:true, attributeFilter:["aria-current","title"]});
  syncView();

  const spec = {
    "starter-price-average": {node:"average", label:"Average window", max:48,
      description:"Overlay a trailing average on hourly BTC closes."},
    "starter-ema-crossover": {node:"fast", label:"Fast EMA window", max:25,
      description:"Compare two moving averages and the long or short side at each close."},
    "starter-regime-lab": {node:"fast", label:"Fast EMA window", max:47,
      description:"Build a volatility-scaled trend with custom nodes and compare it with three forward targets."},
  };
  const svgNS = "http://www.w3.org/2000/svg";
  function mark(parent, tag, attrs, textValue) {
    const element = document.createElementNS(svgNS, tag);
    for (const [k,v] of Object.entries(attrs)) element.setAttribute(k, v);
    if (textValue !== undefined) element.textContent = textValue;
    parent.append(element);
    return element;
  }
  function renderChart(result, graph) {
    const svg = $("examplePlot"), key = $("exampleLegend");
    const lines = [{name:"BTC close", values:result.rows.map(row => row.close)}];
    for (const output of result.outputs) {
      if (graph.outputs.some(o => o.node === output.node && o.unit === "USDT"))
        lines.push({name:output.name, values:output.scores});
    }
    const points = lines.flatMap(line => line.values.filter(Number.isFinite));
    if (!points.length) throw Error("No BTC prices or indicator values in this window.");
    const lo = Math.min(...points), hi = Math.max(...points), span = hi-lo || 1;
    const x = i => 3 + i*446/Math.max(1,result.rows.length-1);
    const y = v => 12+(hi-v)*106/span;
    const fmt = new Intl.NumberFormat("en-US",{maximumFractionDigits:0});
    const utc = secs => new Date(secs*1000).toISOString().slice(0,16).replace("T"," ");
    svg.replaceChildren(); key.replaceChildren();
    for (const price of (hi===lo?[hi]:[hi,(hi+lo)/2,lo])) {
      mark(svg,"line",{x1:3,x2:450,y1:y(price),y2:y(price),class:"ex-grid"});
      mark(svg,"text",{x:516,y:y(price)+3,"text-anchor":"end"},fmt.format(price));
    }
    lines.forEach((line,n) => {
      const label = document.createElement("span");
      label.className = "ex-line-"+n; label.textContent = line.name; key.append(label);
      let path = "", connected = false;
      line.values.forEach((v,i) => {
        if (!Number.isFinite(v)) { connected = false; return; }
        path += (connected?" L":" M")+x(i).toFixed(2)+" "+y(v).toFixed(2);
        connected = true;
      });
      mark(svg,"path",{d:path, class:"ex-line-"+n});
    });
    const side = result.outputs.find(o => o.node==="side" && o.lookahead===0);
    if (side) {
      for (let i=0; i<side.labels.length; i++) {
        const s=side.labels[i];
        if (s !== 0 && s !== 1 && s !== -1) continue;
        mark(svg,"rect",{x:x(i), y:128, width:i===side.labels.length-1?1:x(i+1)-x(i), height:4,
          class:"ex-side-"+(s>0?"long":s<0?"short":"flat")});
      }
      const label=document.createElement("span"); label.className="ex-side-legend"; label.append("Side at close ");
      for (const name of ["long","flat","short"]) {
        const item=document.createElement("span"); item.className="ex-side-"+name; item.textContent=name; label.append(" ",item);
      }
      key.append(label);
    }
    mark(svg,"text",{x:3,y:151},utc(result.rows[0].time).slice(0,10));
    mark(svg,"text",{x:516,y:151,"text-anchor":"end"},utc(result.rows.at(-1).time)+" UTC");
    const last = result.rows.filter(r=>Number.isFinite(r.close)).at(-1);
    svg.setAttribute("aria-label",last?"Hourly BTC spot and "+lines.slice(1).map(l=>l.name).join(" and ")+". Last available close "+fmt.format(last.close)+" USDT.":"Hourly BTC spot and indicators.");
  }

  function mount({templates, api, getDataset, openGraph}) {
    const dialog = $("exploreDialog"), open = $("exploreExamples"), slider = $("exampleWindow");
    const starters = templates.filter(t=>Object.hasOwn(spec,t.id));
    if (!starters.length) return;
    const status = $("exampleStatus"), choices = $("exampleChoices");
    let active, draft, timer, version = 0;
    const buttons = new Map();
    function update() {
      const token = ++version;
      clearTimeout(timer);
      const control = spec[active.id];
      draft.nodes.find(n=>n.id===control.node).params.window=Number(slider.value);
      $("exampleValue").textContent = slider.value+" h";
      slider.setAttribute("aria-valuetext",slider.value+" hours");
      $("resetExample").disabled = Number(slider.value)===active.graph.nodes.find(n=>n.id===control.node).params.window;
      $("examplePlot").replaceChildren(); $("exampleLegend").replaceChildren();
      status.textContent="Loading BTC preview…";
      timer=setTimeout(async () => {
        try {
          const tape=getDataset();
          const result=await api("/api/preview", {graph:structuredClone(draft),start:Math.max(tape.start,tape.end-167*tape.step),
            end:tape.end,expected_dataset_revision:tape.revision});
          if (version!==token || !dialog.open) return;
          renderChart(result,draft);
          const observed=result.rows.filter(row=>Number.isFinite(row.close)).length;
          status.textContent=(observed<result.rows.length?observed+" of ":"")+result.rows.length+" hourly bars · USDT";
        } catch (error) {
          if (version===token && dialog.open) status.textContent=error.message;
        }
      },85);
    }
    function choose(starter) {
      active=starter; draft=structuredClone(starter.graph);
      for (const [id,button] of buttons) button.setAttribute("aria-pressed",String(id===active.id));
      const control=spec[active.id];
      $("exampleName").textContent=active.graph.name;
      $("exampleSize").textContent=draft.nodes.length+" nodes · "+draft.outputs.length+" output"+(draft.outputs.length===1?"":"s");
      $("exampleDescription").textContent=control.description;
      $("exampleParam").textContent=control.label;
      slider.max=control.max;
      slider.value=draft.nodes.find(n=>n.id===control.node).params.window;
      update();
    }
    for (const starter of starters) {
      const button=document.createElement("button"), name=document.createElement("span"), level=document.createElement("small");
      button.type="button"; name.textContent=starter.graph.name; level.textContent=starter.level;
      button.append(level,name); button.onclick=()=>choose(starter); buttons.set(starter.id,button); choices.append(button);
    }
    open.disabled=false;
    open.onclick=()=>{dialog.showModal(); choose(active || starters[0]);};
    slider.oninput=update;
    $("resetExample").onclick=()=>choose(active);
    $("openExample").onclick=()=>{if (openGraph(structuredClone(draft))) dialog.close();};
    $("closeExamples").onclick=()=>dialog.close();
    dialog.addEventListener("close",()=>{version++; clearTimeout(timer); open.focus();});
  }
  window.QuantExplore={mount};
})();
