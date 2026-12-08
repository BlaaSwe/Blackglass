"use strict";
(() => {
  const DAY = 86400;
  const preferences = "quant-lab.backtest.settings.v1.";
  const num = new Intl.NumberFormat("en", {maximumFractionDigits: 2});
  const quantity = new Intl.NumberFormat("en", {maximumFractionDigits: 8});
  const pct = new Intl.NumberFormat("en", {style: "percent", maximumFractionDigits: 2});
  const show = (x, fmt = num) => Number.isFinite(x) ? fmt.format(x) : "—";
  const price = x => show(x, Math.abs(x) < 1 ? quantity : num);
  const utc = ms => Number.isFinite(ms) ? new Date(ms).toISOString().slice(0,16).replace("T"," ") : "—";
  const day = seconds => new Date(seconds*1000).toISOString().slice(0,10);
  const clock = g => g?.dataset_id === "btc-5m-clock-v1";
  const five = g => clock(g) || g?.dataset_id === "btc-5m-noise-v1";
  const reference = g => g?.dataset_id === "btc-1h-hawkes-github-v1";
  const defaultMarket = g => !g?.dataset_id || g.dataset_id === "btc-spot-1h";
  const registeredSpot = m => m?.market_type === "spot" && [300,3600].includes(m.step);
  function legacyFiveMinuteRules(graph) {
    if (!five(graph)) return {};
    const outputs = new Set(graph.outputs?.map(output => output.node));
    return Object.fromEntries(Object.entries({entry:"ny_session", initial_stop:"initial_stop", trail_stop:"trail_stop"})
      .filter(([, node]) => outputs.has(node)));
  }
  function element(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function button(text, fn) {
    const node = element("button", "", text);
    node.type = "button";
    node.addEventListener("click", fn);
    return node;
  }
  function options(selector, pairs) {
    selector.replaceChildren(...pairs.map(([value, name]) => new Option(name, value)));
  }
  async function api(path, signal, data) {
    const response = await fetch(path, {method: data === undefined ? "GET" : "POST", signal,
      cache: "no-store", credentials: "same-origin", ...(data === undefined ? {} :
        {headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)})});
    const value = await response.json();
    if (!response.ok) throw new Error(value.error || "Request failed (" + response.status + ")");
    return value;
  }
  function mount(root, {getDraft, editGraph, onShare}) {
    root.innerHTML = `
      <header class="bt-heading"><h1>Backtest</h1><nav class="bt-modes" aria-label="Backtest mode"><button type="button" id="bt-single" aria-pressed="true">Single run</button><button type="button" id="bt-sweeps" aria-pressed="false">Parameter search</button></nav><span class="bt-instrument"></span><div class="bt-layout"></div><div class="bt-sweep-layout" hidden></div></header>
      <div class="bt-command"><label>Graph<select id="bt-graph"></select></label><button type="button" id="bt-edit">Edit graph</button><button type="button" id="bt-share">Share strategy</button>
        <label>Saved run<select id="bt-history"></select></label><button type="submit" form="bt-form" class="primary" id="bt-run">Run backtest</button></div>
      <p class="bt-status" id="bt-status" role="status" aria-live="polite"></p><div id="bt-grid"></div><section id="bt-sweep-host" aria-label="Parameter search" hidden></section>`;
    const $ = sel => root.querySelector(sel);
    const sources = $("#bt-graph"), historyList = $("#bt-history"), action = $("#bt-run"), status = $("#bt-status");
    const form = element("form","bt-form");
    form.id = "bt-form";
    const fields = {};
    function group(name) {
      const box = element("fieldset"); box.append(element("legend","",name)); form.append(box); return box;
    }
    function field(box, key, label, type, values) {
      const wrap = element("label", "bt-field"), text = element("span","",label);
      const input = element(type === "select" ? "select" : "input");
      if (type === "select") { if (values) options(input, values); }
      else { input.type = type; input.required = true; if (type === "number") input.step = "any"; }
      input.id = "bt-" + key; input.name = key; fields[key] = input;
      wrap.append(text,input); box.append(wrap); return input;
    }
    const strategy = group("Strategy");
    field(strategy,"signal","Signal output","select").parentElement.classList.add("bt-wide");
    field(strategy,"exit_signal","Exit condition output","select").parentElement.classList.add("bt-wide");
    const editExit = button("Edit exit in Studio", () => {
      if (graph && fields.exit_signal.value) editGraph?.(graph,sourceIdentity,fields.exit_signal.value);
    });
    editExit.classList.add("bt-wide");
    editExit.hidden = true;
    fields.exit_signal.parentElement.after(editExit);
    field(strategy,"side","Trade direction","select",[["both","Long and short"],["long","Long only"],["short","Short only"]]);
    field(strategy,"session","Session","select",[["ny","New York session"],["always","24/7"]]);
    const period = group("Period · UTC");
    field(period,"period","Evaluation","select",[["study","Development folds"],["continuous","Continuous"]]).parentElement.classList.add("bt-wide");
    field(period,"start","Start","date"); field(period,"end","End (exclusive)","date");
    const costs = group("Execution");
    const startingCash = field(costs,"initial_cash","Starting cash (USDT)","number").parentElement;
    startingCash.classList.add("bt-wide");
    field(costs,"fee_bps","Fee (bps / side)","number"); field(costs,"slippage_bps","Slippage (bps / side)","number");
    const risk = group("Stops");
    field(risk,"initial_stop","Initial distance output","select"); field(risk,"initial_mult","Initial multiplier","number");
    field(risk,"trail_stop","Trailing stop output","select");
    field(risk,"trail_mode","Trail uses","select",[["distance","Distance from price"],["price","Price level"]]);
    field(risk,"trail_mult","Trail multiplier","number");
    const fixedStop = field(risk,"stop_pct","Stop loss (% from entry)","number"); fixedStop.required = false;
    fixedStop.placeholder = "Off"; fixedStop.parentElement.classList.add("bt-wide");
    const fillModel = element("p","bt-fill-model");
    const comparison = element("a","","Compare hourly perpetual bid/ask fills");
    comparison.href="#experiments";
    fillModel.append("Signal fills at next open · ",comparison);
    const referenceFill = element("p","bt-fill-model","GitHub reference: signed close-to-close log returns; no simulated exchange fills.");
    costs.append(fillModel,referenceFill);
    const assumptions = element("details","bt-assumptions");
    const rule = element("p");
    assumptions.append(element("summary","","Execution rules"),rule);
    form.append(assumptions);

    const summary = element("div","bt-summary"), inspector = element("div","bt-inspector");
    const tradeView = element("div","bt-trades"), listHead = element("div","bt-list-tools");
    const filter = element("select");
    filter.setAttribute("aria-label","Filter trades by side");
    options(filter,[["both","All trades"],["long","Long trades"],["short","Short trades"]]);
    const ledgerCount = element("span","bt-count");
    const prev = button("Previous",()=>{page--; drawTrades();});
    const next = button("Next",()=>{page++; drawTrades();});
    prev.setAttribute("aria-label","Previous trade page"); next.setAttribute("aria-label","Next trade page");
    const pager = element("span","bt-page");
    listHead.append(filter,ledgerCount,pager,prev,next);
    const wrap = element("div","bt-table-wrap"), table = element("table");
    table.append(element("caption","sr","Backtest trades in chronological order"));
    const tr = table.createTHead().insertRow();
    for (const title of ["Trade","Side","Entry UTC","Entry USDT","Exit UTC","Exit USDT","Exit reason","Net USDT"]) {
      const th = element("th","",title); th.scope="col"; tr.append(th);
    }
    const tbody = table.createTBody(); wrap.append(table); tradeView.append(listHead,wrap,inspector);

    let active=false, graph=null, sourceKey="", sourceIdentity=null, snapshot=null, run=null, selected=null, page=0, busy=false;
    let records=[], savedGraphs=[], market=null, request=null, lists=null, preferenceId="", snapshotHash="";
    let markets=new Map();
    const registered = (g, result=null) => defaultMarket(g) || five(g) || reference(g) ? null :
      (result?.market?.dataset_id === g.dataset_id ? result.market : markets.get(g.dataset_id));
    const supported = g => g && (defaultMarket(g) || five(g) || reference(g) || registeredSpot(registered(g, run)));
    const shareable = g => supported(g) || (typeof g?.dataset_id === "string" && [300,3600].includes(g.market_window?.step));
    const instrument = (g, result=null) => {
      const m = registered(g, result);
      if (m) return (m.display_instrument || m.instrument) + " spot · " + (m.step === 300 ? "5m" : "1h");
      if (reference(g)) return "BTCUSDT hourly | GitHub reference";
      if (five(g)) return "BTCUSDT USD-M perpetual · 5m";
      return /synthetic/i.test(result?.market_source || market?.source || "") ? "BTCUSDT synthetic spot demo · 1h" : "BTCUSDT spot · 1h";
    };
    function renderInstrument(g, result=null) {
      const m = registered(g, result), quote = m?.quote_currency || "USDT";
      $(".bt-instrument").textContent=instrument(g,result);
      startingCash.firstElementChild.textContent="Starting cash ("+quote+")";
      tr.cells[3].textContent="Entry "+quote;
      tr.cells[5].textContent="Exit "+quote;
      tr.cells[7].textContent="Net "+quote;
      fillModel.firstChild.nodeValue=m ? "Signal fills at next open" : "Signal fills at next open · ";
      comparison.hidden=!!m;
    }
    const charts = new Set(), pageSize=20;
    const sweep = window.BacktestSweep.mount($("#bt-sweep-host"),$(".bt-sweep-layout"), {
      api, getContext:()=> graph ? {graph,settings:readSettings(),preferenceId,bounds:bounds(graph),
        marketSource:registered(graph,run)?.venue || market?.source,
        quoteCurrency:registered(graph,run)?.quote_currency || "USDT"} : null,
      showRecorded:yes=>root.classList.toggle("bt-sweep-recorded",yes)
    });
    function showSweep(yes) {
      root.classList.toggle("bt-sweeping",yes);
      $("#bt-sweep-host").hidden=!yes;$("#bt-grid").hidden=yes;$("#bt-status").hidden=yes;
      $(".bt-layout").hidden=yes;$(".bt-sweep-layout").hidden=!yes;
      $("#bt-sweeps").setAttribute("aria-pressed",String(yes));
      $("#bt-single").setAttribute("aria-pressed",String(!yes));
      if(yes)layout.leave();
    }
    $("#bt-sweeps").onclick=()=>{if(!root.classList.contains("bt-sweeping")) location.hash="backtest/sweep";};
    $("#bt-single").onclick=()=>{if(root.classList.contains("bt-sweeping")) location.hash="backtest"+(run?"/"+run.id+(selected?"/"+selected:""):"");};
    const layout = PaneGrid.mount({kind:"backtest", defaultName:"Backtest", grid:$("#bt-grid"), host:$(".bt-layout"),
      types:{
        chart:{label:"Price & execution",width:8,height:11,create(body){
          const host = element("div","bt-chart-host"); body.append(host);
          const chart = BacktestChart.create(host,{onSelect:id=>selectTrade(id,false)});
          charts.add(chart); chart.setRun(run,selected);
          return ()=>{ charts.delete(chart); chart.destroy(); };
        }},
        setup:{label:"Setup",width:4,height:11,getElement:()=>form},
        ledger:{label:"Trades",width:8,height:7,getElement:()=>tradeView},
        summary:{label:"Performance",width:4,height:7,getElement:()=>summary},
      },defaults:[{type:"chart",x:0,y:0,w:8,h:11},{type:"setup",x:8,y:0,w:4,h:11},
        {type:"ledger",x:0,y:11,w:8,h:7},{type:"summary",x:8,y:11,w:4,h:7}]});

    function say(text,error=false) { status.textContent=text; status.classList.toggle("bt-error",error); }
    function lock(value) {
      busy=value;
      action.disabled=value || !supported(graph) || !fields.signal.value;
      action.textContent=value?"Running…":"Run backtest";
      for (const fieldset of form.querySelectorAll("fieldset")) fieldset.disabled=value || !graph;
      $("#bt-edit").disabled=!graph || !editGraph;
      $("#bt-share").disabled=value || !graph || !onShare;
    }
    function requestScope() { request?.abort(); request=new AbortController(); return request.signal; }
    function settingsKey(g,owner) { return preferences+(g?.dataset_id || "btc-spot-1h")+"."+owner; }
    function storedSettings(g,owner) {
      try { return JSON.parse(localStorage.getItem(settingsKey(g,owner))); }
      catch { return null; }
    }
    function settingsForShare(g,id) {
      if(!shareable(g))return null;
      const owner=id?"saved."+id:"draft."+g.name;
      if(preferenceId===owner && graph && JSON.stringify(g)===JSON.stringify(graph) && !busy && form.checkValidity())return readSettings();
      const candidate=storedSettings(g,owner) || g.backtest_defaults;
      const outputs=new Set(g.outputs?.map(o=>o.node));
      if(!candidate || !outputs.has(candidate.signal) ||
        [candidate.exit_signal,candidate.initial_stop,candidate.trail_stop].some(node=>node!=null && !outputs.has(node)))return null;
      return {...candidate};
    }
    function applySharedSettings(g,id,values) {
      if(!id || !values || !shareable(g))return;
      try { localStorage.setItem(settingsKey(g,"saved."+id),JSON.stringify(values)); } catch {}
    }
    function bounds(g) {
      const w=defaultMarket(g) ? market : g.market_window || registered(g,run);
      if (!Number.isFinite(w?.start) || !Number.isFinite(w?.end)) return null;
      const step=w.step ?? (five(g)?300:3600);
      return {first:day(Math.ceil((w.start-step)/DAY)*DAY), end:day(Math.floor(w.end/DAY)*DAY)};
    }
    function defaults(g) {
      const tape=bounds(g);
      const intraday=five(g);
      const legacy=legacyFiveMinuteRules(g);
      const byRole = role => {
        const tagged = g.outputs?.filter(o => o.role === role) ?? [];
        return tagged.length === 1 ? tagged[0] : null;
      };
      const entry = byRole("entry"), trail = byRole("trail_stop");
      const side=entry || g.outputs?.find(o=>o.unit==="side" || o.node==="side");
      if (reference(g)) return {signal:side?.node || g.outputs?.[0]?.node || "",side:"both",
        session:"always",period:"continuous",start:tape?.first || "2018-01-01",end:tape?.end || "2023-01-01",
        initial_cash:10000,fee_bps:0,slippage_bps:0,stop_pct:null};
      return {signal:entry?.node || legacy.entry || side?.node || g.outputs?.[0]?.node || "",
        exit_signal:byRole("exit")?.node ?? null,
        side:intraday?"both":"long", session:intraday?"ny":"always",period:intraday&&!clock(g)?"study":"continuous",
        start:clock(g)?"2026-01-08":intraday?"2024-04-02":tape ? [day(Date.parse(tape.end)/1000-90*DAY),tape.first].sort().at(-1) : "",
        end:clock(g)?"2026-04-01":intraday?"2024-07-01":tape?.end || "", initial_cash:10000,fee_bps:4,slippage_bps:2,
        initial_stop:intraday ? byRole("initial_stop")?.node || legacy.initial_stop || null : null,
        trail_stop:intraday ? trail?.node || legacy.trail_stop || null : null,
        trail_mode:intraday && ["usdt","price"].includes(String(trail?.unit).toLowerCase()) ? "price" : "distance",
        initial_mult:1,trail_mult:1,stop_pct:2};
    }
    function limitDates(g) {
      const limits=bounds(g);
      for (const k of ["start","end"]) {
        if (limits) { fields[k].min=limits.first;fields[k].max=limits.end; }
        else { fields[k].removeAttribute("min");fields[k].removeAttribute("max"); }
      }
    }
    function readSettings() {
      const val=k=>fields[k].value, n=k=>fields[k].valueAsNumber;
      const x={signal:val("signal"), period:val("period"), side:val("side"), session:val("session"),
        start:val("start"),end:val("end"),fee_bps:n("fee_bps"),slippage_bps:n("slippage_bps"),initial_cash:n("initial_cash")};
      if (!reference(graph) && val("exit_signal")) x.exit_signal=val("exit_signal");
      if (five(graph)) Object.assign(x,{initial_stop:val("initial_stop") || null,trail_stop:val("trail_stop") || null,
        initial_mult:n("initial_mult"),trail_mult:val("trail_mode")==="price" && val("trail_stop") ? 1 : n("trail_mult")});
      else x.stop_pct=val("stop_pct")?n("stop_pct"):null;
      if (five(graph) && val("trail_stop") && val("trail_mode")==="price") x.trail_mode="price";
      return x;
    }
    function changeHint() {
      if (!run || !graph || busy) return;
      const x=readSettings(), changed=[...Object.keys(x),"exit_signal","trail_mode"].some(k=>(run.settings[k]??null)!==(x[k]??null));
      say(changed?"Settings changed. Run again to update the chart.":"Saved run · "+(run.summary?.trade_count??run.trades.length)+" closed trades.");
    }
    function checkForm() {
      const length=(Date.parse(fields.end.value)-Date.parse(fields.start.value))/86400000;
      fields.end.setCustomValidity(length<=0 ? "End must be after start." :
        !five(graph) && !reference(graph) && length>366 ? "Select at most 366 days for a cash-spot replay." : "");
      fields.stop_pct.setCustomValidity(!five(graph) && fields.stop_pct.value && fields.stop_pct.valueAsNumber>=100 ?
        "Use a stop below 100%, or clear this field to disable it." : "");
      fields.initial_mult.disabled=!five(graph) || !fields.initial_stop.value;
      fields.trail_mode.disabled=!five(graph) || !fields.trail_stop.value;
      fields.trail_mult.disabled=fields.trail_mode.disabled || fields.trail_mode.value==="price";
      editExit.hidden=reference(graph) || !fields.exit_signal.value || !editGraph;
    }
    function setup(g,values,preferRoles=false) {
      graph=g; const intraday=five(g), d=defaults(g);
      const outputs=g.outputs || [], pairs=outputs.map(o=>[o.node,
        [o.name || o.node,QuantOutputStyle.role(o.role)?.label].filter(Boolean).join(" · ")]);
      options(fields.signal,pairs);
      for (const k of ["exit_signal","initial_stop","trail_stop"]) options(fields[k],[["","Off"],...pairs]);
      values ??= storedSettings(g,preferenceId) || g.backtest_defaults;
      const ref=reference(g);
      const x=ref ? {...d,signal:values?.signal ?? d.signal,initial_cash:values?.initial_cash ?? d.initial_cash} : {...d,...values};
      if (values) {
        x.exit_signal=values.exit_signal ?? "";
        x.trail_mode=values.trail_mode ?? "distance";
      }
      if (preferRoles) {
        const tagged = role => {
          const matches = outputs.filter(o => o.role === role);
          return matches.length === 1 ? matches[0].node : "";
        };
        Object.assign(x, {signal:tagged("entry"), exit_signal:tagged("exit"),
          initial_stop:tagged("initial_stop"), trail_stop:tagged("trail_stop"),
          trail_mode:d.trail_mode, initial_mult:d.initial_mult, trail_mult:d.trail_mult});
      }
      for (const [k,f] of Object.entries(fields)) {
        f.value=x[k]??"";
        if (f.tagName==="SELECT" && f.selectedIndex<0) f.value=d[k]??"";
      }
      for (const k of ["exit_signal","session","side","period","initial_stop","initial_mult","trail_stop","trail_mode","trail_mult","stop_pct"]) {
        const hidden=ref || (k==="stop_pct"?intraday:k!=="exit_signal" && !intraday);
        fields[k].parentElement.hidden=hidden; fields[k].disabled=hidden;
      }
      if (!intraday && !ref) { fields.period.value="continuous";fields.side.value="long";fields.session.value="always"; }
      for (const k of ["start","end","fee_bps","slippage_bps"]) fields[k].readOnly=ref;
      fillModel.hidden=ref; referenceFill.hidden=!ref; risk.hidden=ref;
      $("#bt-sweeps").disabled=ref||clock(g);
      if (clock(g)) { fields.session.disabled=true; fields.period.disabled=true; }
      limitDates(g);
      for (const [k,lo,hi] of [["initial_cash",1,1e9],["fee_bps",0,100],["slippage_bps",0,100],
        ["initial_mult",0.01,100],["trail_mult",0.01,100],["stop_pct",0.00000001,100]]) {
        fields[k].min=lo;fields[k].max=hi;
      }
      renderInstrument(g,run);
      rule.textContent=ref?
        "Full upstream BTCUSDT CSV. A completed close sets the signed exposure on the next close-to-close interval. No fees, slippage, funding, stop or forced final exit. Equity exponentiates cumulative signed log return. Trade markers are reference closes, not exchange fills.":
        clock(g)? "Same New York eligibility for all clock variants. Orders follow completed candles and are flat by 15:55. Choose the clock in Signal output. Funding uses observed rates with a five-minute mark-open proxy.":
        intraday?
        "A completed candle can trigger one long or short position. An updated trailing stop takes effect on the next bar. Funding uses a five-minute mark-open proxy. The New York session accepts entries from 09:40 through 15:00 and closes at 15:55. A 24/7 position can stay open for six hours. Each development fold starts flat and skips the first UTC day of the month.":
        "A positive signal enters at the next open. With the exit condition off, neutral and negative signals move to cash. With a separate exit condition, a positive exit closes at the next open. Spot replay is long only and has no funding.";
      if (intraday) rule.textContent += " A positive exit condition closes at the next eligible open. A price trail keeps the tighter valid level.";
      checkForm(); lock(false);
      sweep.contextChanged();
    }
    function updateSources() {
      const draft=getDraft?.();
      const items=[];
      if (draft?.graph && supported(draft.graph)) items.push(["draft","Studio draft · "+(draft.graph.name || "Untitled")]);
      if (snapshot) items.push(["snapshot","Saved run · "+(snapshot.name || "Graph")]);
      for (const g of savedGraphs.filter(supported)) items.push([g.id,g.name+" · r"+g.revision+" · "+instrument(g)]);
      options(sources,items.length?items:[["","No compatible graph"]]);
      if (items.some(([id])=>id===sourceKey)) sources.value=sourceKey;
    }
    function updateHistory() {
      const items=records.map(r=>[r.id,(Number.isFinite(r.created_at)?utc(r.created_at*1000)+" · ":"")+
        (r.name || "Backtest")+" · "+(r.settings?.signal || "")+" · "+r.id.slice(0,7)]);
      options(historyList,[["","Current setup"],...items]);
      if (run) historyList.value=run.id;
    }
    function navigate(id,trade=null,replace=false) {
      const hash="#backtest"+(id?"/"+encodeURIComponent(id):"")+(trade?"/"+encodeURIComponent(trade):"");
      if (location.hash!==hash) history[replace?"replaceState":"pushState"](null,"",hash);
    }
    function clearRun() {
      run=null; selected=null; page=0; filter.value="both";
      for (const chart of charts) chart.setRun(null);
      drawTrades(); drawSummary(); updateHistory();
    }
    function pnl(node,n) { node.classList.toggle("bt-positive",n>0);node.classList.toggle("bt-negative",n<0); }
    function drawSummary() {
      summary.replaceChildren();
      if (!run) { summary.append(element("p","bt-empty","Run a backtest to see performance."));return; }
      const s=run.summary, dl=element("dl","bt-stats"), quote=run.market?.quote_currency || "USDT";
      const ref=run.execution_model==="github_signed_close_log_returns";
      const returnLabel=ref?"Gross return (from log returns)":"Net return";
      for (const [name,n,fmt,signed] of [[returnLabel,s.net_return,pct,true],
        ...(ref?[["Profit factor (log returns)",s.profit_factor],["Time in market",s.exposure,pct],["Open at end",s.open_at_end?1:0]]:[]),["Net P&L · "+quote,s.net_pnl,num,true],
        ["Ending equity · "+quote,s.final_equity],["Max daily drawdown",s.daily_max_drawdown,pct],
        ["Sortino",s.sortino],["Long trades",s.long_count],["Long P&L · "+quote,s.long_net,num,true],["Short trades",s.short_count],["Short P&L · "+quote,s.short_net,num,true],
        ["Fees · "+quote,s.fees],["Slippage · "+quote,s.slippage],["Funding · "+quote,s.funding,num,true]]) {
        const value=element("dd","",show(n,fmt)); if(signed) pnl(value,n);
        dl.append(element("dt","",name),value);
      }
      const details=element("details","bt-assumptions bt-identity");
      details.append(element("summary","","Run details"));
      for (const [label, value] of [["Run",run.id],["Graph",run.graph_hash],["Tape",run.dataset_revision],
        ["Engine",run.engine_sha256],["Market",run.market?.venue || run.market_source]]) {
        if(value) details.append(element("p","",label+" · "+value));
      }
      summary.append(dl,details);
    }
    function filtered() { return (run?.trades || []).filter(t=>filter.value==="both" || t.side===filter.value); }
    function drawTrades() {
      const visible=filtered(), total=visible.length;
      const pages=Math.max(1,Math.ceil(total/pageSize));
      page=Math.max(0,Math.min(pages-1,page));
      ledgerCount.textContent=total+" "+(total===1?"trade":"trades");
      pager.textContent=pages>1?(page+1)+" / "+pages:"";
      prev.disabled=page===0;next.disabled=page>=pages-1;
      tbody.replaceChildren();
      for (const t of visible.slice(page*pageSize,(page+1)*pageSize)) {
        const row=tbody.insertRow();row.dataset.tradeId=t.id;
        if(t.id===selected) row.classList.add("bt-selected");
        const label=button(String(run.trades.indexOf(t)+1),()=>selectTrade(t.id,true,true));
        label.setAttribute("aria-label","Select trade "+label.textContent); label.setAttribute("aria-pressed",String(t.id===selected));
        row.insertCell().append(label);
        for(const v of [t.side,utc(t.entry_ms),price(t.entry_price),(t.exit_time_exact===false?"≤ ":"")+utc(t.exit_ms),
          price(t.exit_price),t.reason,show(t.net)]) row.insertCell().textContent=v;
        pnl(row.lastElementChild,t.net);
        row.addEventListener("click",e=>{if(!e.target.closest("button")) selectTrade(t.id,true);});
      }
      if(!total) {const c=tbody.insertRow().insertCell();c.colSpan=8;c.textContent=run?"No closed trades match this view.":"Run a backtest to inspect trades.";c.className="bt-empty";}
      inspector.replaceChildren();
      const t=run?.trades.find(x=>x.id===selected);
      if (t) {
        const quote=run.market?.quote_currency || "USDT", base=run.market?.base_currency || "BTC";
        const time=t.exit_time_exact===false ? "Intrabar exit · "+utc(t.exit_bar_ms)+"–"+utc(t.exit_ms).slice(11)+" UTC" :
          "Exit "+utc(t.exit_ms)+" UTC";
        inspector.append(element("strong","",t.side+" · "+show(t.quantity,quantity)+" "+base),
          element("span","","Signal "+utc(t.decision_ms)+" UTC"),element("span","",time),
          element("span","","Fees "+show(t.fees)+" "+quote),element("span","","Slippage "+show(t.slippage)+" "+quote),
          element("span","","Funding "+show(t.funding)+" "+quote));
        if (Number.isFinite(t.initial_stop)) inspector.append(element("span","","Initial stop "+price(t.initial_stop)+" "+quote));
        if (Number.isFinite(t.exit_stop)) inspector.append(element("span","","Final stop "+price(t.exit_stop)+" "+quote));
      }
    }
    function selectTrade(id,focusChart,restore=false,updateUrl=true) {
      const t=run?.trades.find(x=>x.id===id); if(!t)return;
      selected=t.id;
      if(filter.value!=="both" && filter.value!==t.side) filter.value="both";
      page=Math.floor(filtered().findIndex(x=>x.id===id)/pageSize);drawTrades();
      for(const chart of charts) chart.selectTrade(id,{focus:focusChart});
      if(updateUrl) navigate(run.id,id,true);
      if(restore) tbody.querySelector(".bt-selected button")?.focus({preventScroll:true});
    }
    function display(result,tradeId,fromHistory) {
      if (!result.graph || !Array.isArray(result.trades) || !result.summary) throw new Error("Incomplete backtest result.");
      run=result;selected=result.trades.some(t=>t.id===tradeId)?tradeId:result.trades[0]?.id || null;
      filter.value="both";page=Math.max(0,Math.floor(result.trades.findIndex(t=>t.id===selected)/pageSize));
      if(fromHistory) {
        snapshot=result.graph;snapshotHash=result.graph_hash;sourceKey="snapshot";sourceIdentity=null;
        preferenceId="snapshot."+snapshotHash;setup(snapshot,result.settings);updateSources();
      }
      renderInstrument(result.graph,result);
      updateHistory();drawSummary();drawTrades();for(const chart of charts)chart.setRun(result,selected);
      say(tradeId && tradeId!==selected ? "The linked trade is missing from this run." :
        "Saved run · "+result.trades.length+" closed trades.");
    }
    async function choose(key,preferRoles=false) {
      const signal=requestScope();
      clearRun();graph=null;sourceKey=key;sourceIdentity=null;$(".bt-instrument").textContent="";lock(false);
      sweep.contextChanged();
      if(!key){say("Open a graph in Studio to run a backtest.");return;}
      say("Loading graph…");
      try{
        const record=key==="draft"?getDraft():key==="snapshot"?{graph:snapshot}:await api("/api/experiments/"+encodeURIComponent(key),signal);
        if(signal.aborted)return;
        const g=record?.graph;
        if(!supported(g))throw new Error("This graph's market is unavailable for replay.");
        sourceIdentity=key==="draft"?{draft:true}:key==="snapshot"?null:{id:key,revision:record.revision};
        preferenceId=key==="snapshot"?"snapshot."+snapshotHash:key==="draft"?
          (record.id?"saved."+record.id:"draft."+g.name):"saved."+key;
        setup(g,undefined,preferRoles);if(!fields.signal.value) say("Expose a causal signal output in Graph Studio to run this graph.");
        else say("Ready · "+(g.name || "Graph"));
      }catch(e){if(!signal.aborted){lock(false);say(e.message,true);}}
    }
    async function open(id,tradeId) {
      if(run?.id===id) {
        if(tradeId && !run.trades.some(t=>t.id===tradeId)) say("The linked trade is missing from this run.",true);
        else if(tradeId) selectTrade(tradeId,true,false,false);
        return;
      }
      const signal=requestScope();clearRun();graph=null;lock(false);say("Loading saved run…");
      $(".bt-instrument").textContent="";
      try{
        const result=await api("/api/backtests/"+encodeURIComponent(id),signal);
        if(!signal.aborted)display(result,tradeId,true);
      }catch(e){if(!signal.aborted)say(e.message,true);}
    }
    async function submit(e) {
      e.preventDefault();if(!graph || busy)return;
      checkForm();if(!form.reportValidity())return;
      const signal=requestScope(), settings=readSettings();
      lock(true);say("Running backtest…");
      try{
        const result=await api("/api/backtests",signal,{graph,settings});
        if(signal.aborted)return;
        records=[result,...records.filter(r=>r.id!==result.id)].map(({id,name,created_at,settings})=>({id,name,created_at,settings}));
        display(result,null,false);navigate(result.id,selected);
      }catch(e){if(!signal.aborted)say(e.message,true);}
      finally{if(!signal.aborted)lock(false);}
    }
    form.addEventListener("submit",submit);
    form.addEventListener("input",e=>{
      if(e.target===fields.signal && five(graph)) {
        if(fields.signal.value.startsWith("ny_")) fields.session.value="ny";
        if(fields.signal.value.startsWith("always_")) fields.session.value="always";
      }
      checkForm();changeHint();
      if(graph && form.checkValidity()) {try{localStorage.setItem(settingsKey(graph,preferenceId),JSON.stringify(readSettings()));}catch{}}
    });
    filter.onchange=()=>{
      const visible=filtered();
      if(selected && !visible.some(t=>t.id===selected)) {
        if(visible.length){selectTrade(visible[0].id,true);return;}
        selected=null;for(const chart of charts)chart.selectTrade(null);navigate(run?.id,null,true);
      }
      page=selected?Math.max(0,Math.floor(visible.findIndex(t=>t.id===selected)/pageSize)):0;drawTrades();
    };
    sources.onchange=()=>{if(!root.classList.contains("bt-sweeping"))navigate(null);choose(sources.value);};
    historyList.onchange=()=>{
      const id=historyList.value;navigate(id);
      if(id)open(id);else choose(sourceKey || sources.value);
    };
    $("#bt-edit").onclick=()=>{if(graph)editGraph?.(graph,sourceIdentity);};
    $("#bt-share").onclick=()=>{if(graph && !busy)onShare?.(graph,form.checkValidity()?readSettings():null);};
    drawTrades();drawSummary();lock(false);

    async function enter(route="backtest",{useDraft=false,preferRoles=false}={}) {
      active=true;lists?.abort();request?.abort();lock(false);
      lists=new AbortController();const signal=lists.signal;
      const [,id,tradeId]=route.replace(/^#/,"").split("/");
      const sweeping=id==="sweep" && !useDraft;
      showSweep(sweeping);
      if(sweeping)sweep.enter(tradeId);else sweep.leave();
      if(useDraft){navigate(null,null,true);sourceKey="draft";}
      else if(id && !sweeping)await open(id,tradeId);
      if(signal.aborted)return;
      const expected=request;
      try{
        const [experiments, runs, tape, catalog]=await Promise.all([api("/api/experiments",signal),api("/api/backtests",signal),api("/api/dataset",signal),
          api("/api/datasets",signal).catch(()=>null)]);
        if(signal.aborted || !active || request!==expected)return;
        savedGraphs=experiments.experiments || [];records=runs.runs || [];market=tape;
        if (Array.isArray(catalog?.datasets)) markets=new Map(catalog.datasets.map(m=>[m.id,m]));
        updateSources();updateHistory();
        if(graph && !five(graph)) {
          limitDates(graph);
          renderInstrument(graph,run);
        }
        if(useDraft){await choose("draft",preferRoles);return;}
        if(id && !sweeping || sweeping && graph)return;
        if(run)return;
        const first=sourceKey || sources.value;
        sources.value=first;await choose(first);
      }catch(e){if(!signal.aborted)say(e.message,true);}
    }
    return {enter,settingsForShare,applySharedSettings,leave(){active=false;lists?.abort();request?.abort();lock(false);layout.leave();sweep.leave();}};
  }
  window.QuantBacktest={mount,legacyFiveMinuteRules};
})();
