/* Backtest sweeps share the active graph, execution settings and local replay engine. */
"use strict";
(() => {
  const base = "/api/backtest-sweeps";
  const pct = new Intl.NumberFormat("en",{style:"percent",maximumFractionDigits:3});
  const number = new Intl.NumberFormat("en",{maximumFractionDigits:4});
  const display = (x,format=number) => Number.isFinite(x) ? format.format(x) : "—";
  const utc = n => Number.isFinite(n) ? new Date(n*1000).toISOString().slice(0,16).replace("T"," ") : "";
  const dayCount = (a,b) => Math.round((Date.parse(b)-Date.parse(a))/86400000);
  const dayMs = 86400000;
  const maxSpace = BigInt(Number.MAX_SAFE_INTEGER);
  const maxScheduledReplays = 3500;
  const methods={random:"Random search",ga:"Genetic algorithm",tpe:"Bayesian (TPE)",exact:"Exact grid",successive_halving:"Random search"};
  const schedules={full:"Full training",screening:"Screening"};
  const digits = n => n.toLocaleString("en-US");
  function axisSize(axis) {
    if(axis.values)return BigInt(axis.values.length);
    // Work in decimal units so 0.1..0.3 in steps of 0.1 has exactly three choices.
    const terms=["start","stop","step"].map(k=>axis.range[k]).map(value=>{
      const [base,exp="0"]=String(value).toLowerCase().split("e");
      const frac=(base.split(".")[1] || "").length;
      return {coefficient:BigInt(base.replace(".","")),power:Number(exp)-frac};
    });
    const power=Math.min(...terms.map(t=>t.power));
    const [start,stop,step]=terms.map(t=>t.coefficient*10n**BigInt(t.power-power));
    if(step<=0n || start>=stop)throw Error("A range needs a positive step and an end above its start.");
    if((stop-start)%step!==0n)throw Error("Choose a step that lands on the inclusive end of the range.");
    return (stop-start)/step+1n;
  }
  const svgNS = "http://www.w3.org/2000/svg";
  const el = (tag,text,cls) => {const e=document.createElement(tag);if(text!=null)e.textContent=text;if(cls)e.className=cls;return e;};
  function titleId(s) {const e=el("code",s?.slice(0,12) || "—");if(s)e.title=s;return e;}
  function table(parent,caption,titles,rows) {
    const wrap=el("div",null,"wf-table"), t=el("table"), c=el("caption",caption,"sr");
    const header=t.createTHead().insertRow();
    for(const text of titles){const th=el("th",text);th.scope="col";header.append(th);}
    const body=t.createTBody();
    for(const cells of rows) {
      const row=body.insertRow();
      for(const value of cells) {
        const cell=row.insertCell();
        if(value instanceof Node)cell.append(value);else cell.textContent=value??"—";
      }
    }
    t.prepend(c);wrap.append(t);parent.append(wrap);return t;
  }
  function note(parent,text) {parent.append(el("p",text,"wf-note"));}
  function facts(parent,entries) {
    const dl=el("dl",null,"wf-facts");
    for(const [k,v] of entries.filter(([,v])=>v!==undefined && v!==null)) {
      const dd=el("dd");if(v instanceof Node)dd.append(v);else dd.textContent=v;
      dl.append(el("dt",k),dd);
    }
    parent.append(dl);
  }
  function equityPlot(parent,report) {
    const path=report.selected_path;
    if(!path || path.state!=="completed")return;
    const f=report.plan.folds, a=Date.parse(f[0].test_start), z=Date.parse(f.at(-1).test_end);
    if(!Number.isFinite(a) || z<=a)return;
    const selections=new Map(report.fold_results.map(r=>[r.fold_id,r.selected_id]));
    const dates=new Map(report.daily_returns.filter(row=>selections.get(row.fold_id)===row.proposal_id)
      .map(row=>[row.fold_id+"/"+row.day,row.return]));
    let equity=1, low=1, high=1;
    const segments=[];
    for(const fold of f) {
      const start=Date.parse(fold.test_start),end=Date.parse(fold.test_end);
      const points=[[start,equity]];
      for(let t=start;t<end;t+=dayMs) {
        const r=dates.get(fold.fold_id+"/"+new Date(t).toISOString().slice(0,10));
        if(!Number.isFinite(r))return;
        equity*=1+r;low=Math.min(low,equity);high=Math.max(high,equity);points.push([t+dayMs,equity]);
      }
      segments.push(points);
    }
    if(high===low){high+=0.005;low-=0.005;}
    const x=t=>47+611*(t-a)/(z-a), y=v=>103-78*(v-low)/(high-low);
    const svg=document.createElementNS(svgNS,"svg");svg.setAttribute("viewBox","0 0 680 128");
    svg.setAttribute("role","img");svg.setAttribute("aria-label","Cumulative net return of the formation-selected strategy on walk-forward test days.");
    svg.classList.add("wf-equity");
    function mark(tag,attrs,text){
      const e=document.createElementNS(svgNS,tag);for(const [k,v] of Object.entries(attrs))e.setAttribute(k,v);
      if(text)e.textContent=text;svg.append(e);return e;
    }
    for(const v of [low,high]){mark("line",{x1:47,x2:658,y1:y(v),y2:y(v)});mark("text",{x:42,y:y(v)+3,"text-anchor":"end"},display(v-1,pct));}
    if(1>low && 1<high)mark("line",{x1:47,x2:658,y1:y(1),y2:y(1),"stroke-dasharray":"2 3"});
    segments.forEach((s,i)=>{
      const sx=x(s[0][0]);mark("line",{x1:sx,x2:sx,y1:18,y2:103});
      mark("text",{x:sx+3,y:12},"Fold "+f[i].index);
      mark("polyline",{points:s.map(([t,v])=>x(t).toFixed(1)+","+y(v).toFixed(1)).join(" ")});
    });
    mark("text",{x:47,y:122},f[0].test_start+" UTC");mark("text",{x:658,y:122,"text-anchor":"end"},f.at(-1).test_end+" UTC");
    parent.append(svg);
  }
  const descriptions = {initial_mult:"Initial stop multiplier",trail_mult:"Trailing stop multiplier",stop_pct:"Stop loss (%)",
    side:"Trade direction",session:"Session",signal:"Signal output",initial_stop:"Initial stop output",trail_stop:"Trailing stop output"};
  function axisChoices(g,settings) {
    const outputs=(g.outputs || []).map(o=>o.node), result=[];
    const setting=(key,values,choices)=>result.push({key:"setting."+key,label:descriptions[key],values,choices});
    if(g.dataset_id==="btc-5m-noise-v1") {
      if(settings.initial_stop)setting("initial_mult",[0.8,1]);
      if(settings.trail_stop)setting("trail_mult",[0.8,1]);
      setting("side",["long","short"],["both","long","short"]);setting("session",["ny","always"],["ny","always"]);
      setting("initial_stop",[settings.initial_stop,null],[...outputs,null]);setting("trail_stop",[settings.trail_stop,null],[...outputs,null]);
    } else setting("stop_pct",[1,2]);
    setting("signal",[settings.signal],outputs);
    for(const node of g.nodes || []) {
      for(const [k,value] of Object.entries(node.params || {})) {
        if(typeof value!=="number" || !Number.isFinite(value))continue;
        const values=Number.isInteger(value) ? [value,value+1] : [value,Number((value===0 ? 0.1 : value*1.1).toPrecision(6))];
        result.push({key:"node."+node.id+"."+k,label:node.id+" · "+k,values});
      }
    }
    return result;
  }

  function mount(host,layoutHost,{api,getContext,showRecorded}) {
    host.innerHTML='<div class="wf-actions"><label>Saved searches <select id="wf-history"></select></label><button id="wf-new" type="button">New search</button><button id="wf-export" type="button" disabled>Export report</button><button id="wf-retry" type="button" hidden>Retry frozen plan</button><button id="wf-stop" type="button" hidden>Stop search</button></div><p class="wf-status" id="wf-status" role="status" aria-live="polite"></p><div id="wf-grid"></div>';
    const $=s=>host.querySelector(s), actions={history:$("#wf-history"),download:$("#wf-export"),retry:$("#wf-retry"),stop:$("#wf-stop")};
    const setup=el("div",null,"wf-panel"), results=el("div",null,"wf-panel wf-results");
    const form=el("form");form.id="wf-form";
    form.innerHTML=`
      <fieldset><legend>Parameter search</legend><div class="wf-fields"><label>Optimizer <select name="method" aria-label="Optimizer"><option value="random">Random search</option><option value="ga">Genetic algorithm</option><option value="tpe">Bayesian (TPE)</option><option value="exact">Exact grid</option></select></label>
        <label data-budgeted>Training schedule <select name="training" aria-label="Training schedule"><option value="full">Full training</option><option value="screening">Screening</option></select></label>
        <label data-budgeted>Candidates per fold <input name="budget" type="number" min="2" max="9007199254740991" value="16" required></label>
        <label data-budgeted>Seed <input name="seed" type="number" min="0" max="4294967295" value="42" required></label></div>
        <p class="wf-note" id="wf-method-note"></p></fieldset>
      <fieldset><legend>Parameter space</legend><div class="wf-axes"></div><button id="wf-add" type="button">Add parameter</button>
        <p class="wf-note" id="wf-syntax"></p></fieldset>
      <fieldset><legend>Chronological split · UTC</legend>
        <div class="wf-fields"><label>Start <input name="start" type="date" required></label><label>End (exclusive) <input name="end" type="date" required></label>
        <label>Walk-forward folds <input name="fold_count" type="number" min="2" max="8" value="3" required></label><label>Test days per fold <input name="test_days" type="number" min="2" max="90" value="14" required></label>
        <label>Embargo days <input name="embargo_days" type="number" min="1" max="90" value="1" required></label><label>Final check days <input name="confirmation_days" type="number" min="0" max="90" title="0 disables the separate final check" value="7" required></label></div>
      </fieldset>
      <details class="wf-base"><summary>Fixed execution settings</summary><div></div></details>
      <div class="wf-submit"><button id="wf-plan" type="submit" disabled>Review plan</button><button id="wf-launch" type="button" class="primary" disabled>Freeze &amp; run</button></div>`;
    for(const group of form.querySelectorAll("fieldset"))group.disabled=true;
    const frozen=el("div",null,"wf-frozen");frozen.hidden=true;setup.append(form,frozen);
    const layout=PaneGrid.mount({kind:"backtest-sweeps",defaultName:"Parameter search",host:layoutHost,grid:$("#wf-grid"),
      types:{setup:{label:"Search setup",width:4,height:14,getElement:()=>setup},evidence:{label:"Search report",width:8,height:14,getElement:()=>results}},
      defaults:[{type:"setup",x:0,y:0,w:4,h:14},{type:"evidence",x:4,y:0,w:8,h:14}]});
    const axisBox=form.querySelector(".wf-axes"), field=k=>form.elements.namedItem(k);
    let active=false, job=null, wanted=null, currentPlan=null, reviewed=null, report=null, reportWire=null;
    let task=null, listing=null, poll=0, contextKey="", choices=[], records=[], tab="folds", filterFold="", filterStage="", filterState="";
    let chartRequest=null,frozenVersion="",listVersion="",stopping=false,trialPage=0;
    const candidateNumbers=new Map();
    const stateText=(text,error=false)=>{const s=$("#wf-status"); if(s.textContent!==text)s.textContent=text;s.classList.toggle("bt-error",error);};
    function cancelWork() {clearTimeout(poll);task?.abort();task=null;}
    function begin() {cancelWork();task=new AbortController();return task.signal;}
    const valid=s=>active && !s.aborted;
    function setRecord(value) {
      job=value;showRecorded(!!value);form.hidden=!!value;frozen.hidden=!value;
      actions.download.disabled=!reportWire;actions.stop.hidden=!value || !["running","queued"].includes(value.state);
      actions.stop.disabled=stopping && !actions.stop.hidden;
      actions.retry.hidden=!value || !["failed","interrupted","cancelled"].includes(value.state);
    }
    function historyList() {
      const signature=JSON.stringify([records.map(r=>[r.id,r.state,r.created_at]),wanted,job?.name]);
      if(signature===listVersion)return;listVersion=signature;
      const options=[new Option("Current setup",""), ...records.map(r=>new Option(
        [utc(r.created_at),r.name,methods[r.search?.method],schedules[r.search?.training],r.state,r.id.slice(0,7)].filter(Boolean).join(" · "),r.id))];
      if(wanted && !records.some(r=>r.id===wanted))options.push(new Option(job?.name || wanted.slice(0,12),wanted));
      actions.history.replaceChildren(...options);actions.history.value=wanted || "";
    }
    async function refreshHistory() {
      listing?.abort();listing=new AbortController();const {signal}=listing;
      try{const data=await api(base,signal);if(valid(signal)){records=data.runs;historyList();}}
      catch(e){if(valid(signal))stateText("Could not read search history. "+e.message,true);}
    }
    function invalidate() {
      if(!active || wanted)return;
      cancelWork();currentPlan=null;reviewed=null;form.querySelector("#wf-launch").disabled=true;
      form.querySelector("#wf-plan").disabled=!getContext();renderPreview();
      const method=field("method").value,adaptive=method!=="exact";
      for(const row of form.querySelectorAll("[data-budgeted]")){row.hidden=!adaptive;row.querySelector("input,select").disabled=!adaptive;}
      $("#wf-method-note").textContent=adaptive?(field("training").value==="screening"?"Score on early training, then replay the strongest half on full training.":"Score every proposal on full training."):"Replay every combination on each formation and fold test. Exact reports support up to 32 combinations.";
      $("#wf-syntax").textContent=adaptive?"Comma-separated choices or numeric start:end:step, e.g. 0.1:0.9:0.01 (inclusive).":"Enter comma-separated choices.";
      form.querySelector("#wf-add").disabled=axisBox.children.length>=Math.min(adaptive?12:5,choices.length);
      const ctx=getContext();
      if(ctx){
        const draft={axes:[...axisBox.children].map(line=>[line.children[0].value,line.children[1].value]),
          range:[ctx.settings.start,ctx.settings.end]};
        for(const k of ["method","training","budget","seed","start","end","fold_count","test_days","embargo_days","confirmation_days"])draft[k]=field(k).value;
        try{localStorage.setItem("quant-lab.sweep.draft.v1."+ctx.preferenceId,JSON.stringify(draft));}catch{}
      }
      if(!ctx){stateText("Choose a graph in Backtest to configure the search.");return;}
      try{
        const {spec}=request(), n=Number(spec.axes.reduce((a,x)=>a*axisSize(x),1n));
        if(adaptive){
          const sample=Math.min(n,spec.search.budget), promoted=spec.search.training==="screening"?Math.ceil(sample/2):0;
          const reserve=Number(spec.confirmation_days>0), max=(spec.fold_count+reserve)*(sample+promoted)+2*spec.fold_count+reserve;
          if(method==="ga" || method==="tpe"){
            $("#wf-method-note").textContent+=sample<=8?" All candidates fit within the seeded start. Set the budget and space above eight for guided proposals.":" The first eight candidates are seeded. Further proposals use training scores from this fold.";
          }
          stateText(digits(n)+" combinations · "+digits(sample)+" candidates per fold · "+(promoted?"up to "+digits(promoted)+" promoted · ":"")+spec.fold_count+" walk-forward folds · up to "+digits(max)+" replays.");
        }else{
          const max=2*n*spec.fold_count+(spec.confirmation_days?n+1:0);
          stateText(n+" candidates · "+spec.fold_count+" walk-forward folds · up to "+max+" replays. Review to verify the plan.");
        }
      }catch(e){stateText(e.message,true);}
    }
    function axisRow(selected,initialValues) {
      const line=el("div",null,"wf-axis"), select=el("select"), values=el("input"), remove=el("button","×");
      select.setAttribute("aria-label","Parameter");values.setAttribute("aria-label","Parameter values");values.required=true;
      values.autocomplete="off";values.spellcheck=false;remove.type="button";remove.setAttribute("aria-label","Remove parameter");
      for(const it of choices)select.add(new Option(it.label,it.key));
      select.value=selected || choices[0]?.key || "";
      function suggest() {
        const choice=choices.find(c=>c.key===select.value);
        values.value=choice?.values.map(v=>v==null?"null":v).join(", ") || "";
        values.title=choice?.choices ? "Allowed: "+choice.choices.map(v=>v??"null").join(", ") : "Numeric choices or a budgeted start:end:step range";
      }
      suggest();if(initialValues!=null)values.value=initialValues;
      select.addEventListener("change",()=>{suggest();invalidate();});
      remove.onclick=()=>{line.remove();invalidate();};
      line.append(select,values,remove);axisBox.append(line);return line;
    }
    function contextChanged(force=false) {
      if(!active || wanted)return;
      const ctx=getContext(), key=ctx?JSON.stringify([ctx.graph,ctx.settings]):"";
      if(!force && key===contextKey)return;
      contextKey=key;axisBox.replaceChildren();
      for(const node of form.querySelectorAll("fieldset"))node.disabled=!ctx;
      if(ctx) {
        const {graph,settings}=ctx;choices=axisChoices(graph,settings);
        let draft;
        try{draft=JSON.parse(localStorage.getItem("quant-lab.sweep.draft.v1."+ctx.preferenceId));}catch{}
        for(const k of ["start","end"]){field(k).value=settings[k];field(k).min=ctx.bounds?.first || "";field(k).max=ctx.bounds?.end || "";}
        for(const [k,v] of Object.entries({training:"screening",budget:16,seed:42,fold_count:3,test_days:14,embargo_days:1,confirmation_days:7}))field(k).value=draft?.[k]??v;
        field("method").value=draft?.method==="successive_halving"?"random":draft?.method??(draft?"exact":"random");
        if(draft?.range?.[0]===settings.start && draft.range[1]===settings.end)for(const k of ["start","end"])field(k).value=draft[k] || settings[k];
        const defaultKey=choices.find(c=>c.key==="node.er_threshold.value")?.key ||
          choices.find(c=>c.key.startsWith("node.") && /\.window$/.test(c.key))?.key || choices[0]?.key;
        const saved=Array.isArray(draft?.axes)?draft.axes.slice(0,12).filter(item=>Array.isArray(item) && choices.some(c=>c.key===item[0]) && typeof item[1]==="string"):null;
        if(saved?.length){for(const [k,v] of saved)axisRow(k,v);}
        else{
          if(defaultKey)axisRow(defaultKey,defaultKey==="node.er_threshold.value"?"0.30, 0.35, 0.40, 0.45, 0.50":null);
          const stop=choices.find(c=>["setting.initial_mult","setting.stop_pct"].includes(c.key));
          if(stop && stop.key!==defaultKey)axisRow(stop.key,defaultKey==="node.er_threshold.value"?"0.7, 0.85, 1, 1.15, 1.3":null);
        }
        const content=form.querySelector(".wf-base div");content.replaceChildren();
        facts(content,[["Signal",settings.signal],["Session",settings.session],["Direction",settings.side],["Starting cash",display(settings.initial_cash)+" "+ctx.quoteCurrency],
          ["Fee per fill",settings.fee_bps+" bps"],["Slippage per fill",settings.slippage_bps+" bps"]]);
        note(content,"Edit fixed settings in Single run.");
      } else choices=[];
      invalidate();
    }
    function readAxis(line) {
      const [select,input]=line.children, choice=choices.find(c=>c.key===select.value), s=input.value.trim();
      const adaptive=field("method").value!=="exact";
      if(!s.startsWith("[") && s.includes(":") && !choice.choices){
        if(!adaptive)throw Error("Select budgeted search to use numeric ranges, or list the exact grid values.");
        const tokens=s.split(":");
        if(tokens.length!==3 || tokens.some(t=>!t.trim() || !Number.isFinite(Number(t))))throw Error("Use numeric start:end:step for "+choice.label+".");
        const [start,stop,step]=tokens.map(Number);
        const axis={key:choice.key,range:{start,stop,step}};
        axisSize(axis);return axis;
      }
      let values;
      if(s.startsWith("[")){try{values=JSON.parse(s);}catch{throw Error("Use a comma-separated list or a JSON array for "+choice.label+".");}}
      else values=s.split(",").map(token=>{
        const text=token.trim();if(!text)throw Error("A value is missing for "+choice.label+".");
        if(text==="null")return null;
        return choice.choices?text:Number(text);
      });
      if(Array.isArray(values) && values.length>(adaptive?4096:32))throw Error("Too many listed choices for "+choice.label+". Use a compact numeric range in budgeted search.");
      if(!Array.isArray(values)||!values.length||
         values.some(v=>choice.choices ? !choice.choices.includes(v) : !(v===null && choice.key==="setting.stop_pct") && !Number.isFinite(v)))
        throw Error("Check values for "+choice.label+(choice.choices?". Allowed: "+choice.choices.map(v=>v??"null").join(", "):". Enter numbers separated by commas."));
      if(new Set(values).size!==values.length)throw Error("Remove duplicate values for "+choice.label+".");
      return {key:choice.key,values};
    }
    function request() {
      const ctx=getContext();if(!ctx)throw Error("Select a compatible graph first.");
      const axes=[...axisBox.children].map(readAxis);
      const method=field("method").value, training=field("training").value, adaptive=method!=="exact", limit=adaptive?12:5;
      if(!axes.length || axes.length>limit || new Set(axes.map(a=>a.key)).size!==axes.length)throw Error("Choose 1–"+limit+" different parameters.");
      const count=axes.reduce((n,a)=>n*axisSize(a),1n);
      if(count<2n)throw Error("Choose at least two unique combinations.");
      if(adaptive && count>maxSpace)throw Error("Reduce the space to "+digits(maxSpace)+" combinations or fewer.");
      if(!adaptive && count>32n)throw Error("Exact grid supports up to 32 combinations. Choose budgeted search for this space.");
      const spec={axes};for(const k of ["fold_count","test_days","embargo_days","confirmation_days"])spec[k]=field(k).valueAsNumber;
      if(![spec.fold_count,spec.test_days,spec.embargo_days,spec.confirmation_days].every(Number.isInteger))throw Error("Choose whole-day fold lengths.");
      if(adaptive) {
        const budget=field("budget").valueAsNumber,seed=field("seed").valueAsNumber;
        if(!Number.isSafeInteger(budget) || budget<2)throw Error("Set a whole-number sample budget between 2 and "+digits(maxSpace)+".");
        if(!Number.isInteger(seed) || seed<0 || seed>4294967295)throw Error("Set a whole-number seed between 0 and 4,294,967,295.");
        const folds=spec.fold_count, final=Number(spec.confirmation_days>0);
        const perFold=Math.floor((maxScheduledReplays-2*folds-final)/(folds+final));
        const feasible=training==="screening"?Math.floor(2*perFold/3):perFold;
        if(Math.min(Number(count),budget)>feasible)throw Error("This schedule allows up to "+digits(feasible)+" sampled candidates within "+digits(maxScheduledReplays)+" replays. Lower the sample budget or use fewer periods.");
        spec.search={method,training,budget,seed};
      }
      return {graph:ctx.graph,settings:{...ctx.settings,start:field("start").value,end:field("end").value},spec};
    }
    function schedule(parent,p) {
      parent.append(el("h3","Fold calendar · UTC"));
      const periods=[...p.folds,...(p.confirmation?[p.confirmation]:[])];
      const screening=p.search && p.search.training!=="full";
      const rows=periods.map(f=>[f===p.confirmation?"Final check":"Fold "+f.index,f.train_start,...(screening?[f.screen_end]:[]),f.train_end,f.test_start,f.test_end,dayCount(f.train_end,f.test_start)]);
      table(parent,"Expanding formation, elapsed embargo, and test dates",["Period","Formation start",...(screening?["Screen end excl."]:[]),"Formation end excl.","Test start","Test end excl.","Gap days"],rows);
      note(parent,"Each segment starts flat. Dates use exclusive ends. Only earlier formation results select the configuration for each test.");
    }
    function planFacts(parent,p) {
      const s=p.search;
      facts(parent,[["Optimizer",s?methods[s.method]:"Exact grid"],["Training schedule",s?schedules[s.training??"screening"]:null],
        ["Possible combinations",digits(s?.space_size??p.counts.proposals)],
        ...(s?[["Candidates per fold / budget",digits(s.sampled)+" / "+digits(s.budget)],
          ["Seeded starts per fold",s.method==="ga" || s.method==="tpe"?s.warmup_count:null],
          ["Promotions per fold",s.training==="full"?null:"Up to "+s.promoted_per_fold],
          ["Fold tests","Up to "+p.counts.evaluation+" · selection + fixed baseline"],["Sampling seed",s.seed]]:[]),
        ["Walk-forward folds",p.counts.folds],["Maximum replays",digits(p.counts.replays)],["Plan",titleId(p.plan_id)]]);
    }
    function renderPreview() {
      results.replaceChildren();if(!currentPlan){results.append(el("h3","Fold calendar"));note(results,"Review the search to see its replay budget and fold dates.");return;}
      const p=currentPlan;
      results.append(el("h3","Plan ready to freeze"));
      planFacts(results,p);
      schedule(results,p);
      if(p.policy?.objective)note(results,p.policy.objective);
      if(p.period_role)note(results,p.period_role);
    }
    form.querySelector("#wf-add").onclick=()=>{const used=new Set([...axisBox.querySelectorAll("select")].map(s=>s.value));const c=choices.find(x=>!used.has(x.key));if(c){axisRow(c.key);invalidate();}};
    form.oninput=invalidate;
    form.onsubmit=async e=>{
      e.preventDefault();if(!form.reportValidity())return;
      invalidate();let req;
      try{req=request();}catch(e){stateText(e.message,true);return;}
      const s=begin();form.querySelector("#wf-plan").disabled=true;stateText("Validating graph, parameters and fold boundaries…");
      try{
        const p=await api(base+"/plan",s,req);if(!valid(s))return;currentPlan=p;reviewed=req;
        renderPreview();form.querySelector("#wf-launch").disabled=false;
        stateText((p.search?digits(p.search.space_size)+" combinations · "+digits(p.search.sampled)+" candidates per fold":p.counts.proposals+" candidates")+" · "+p.counts.folds+" walk-forward folds · up to "+p.counts.replays+" replays.");
      }catch(e){if(valid(s))stateText(e.message,true);}finally{if(valid(s))form.querySelector("#wf-plan").disabled=false;}
    };
    form.querySelector("#wf-launch").onclick=async()=>{
      if(!reviewed || !currentPlan)return;
      const s=begin();form.querySelector("#wf-launch").disabled=true;
      stateText("Freezing the reviewed plan…");
      try{
        const id=(await api(base,s,{...reviewed,plan_id:currentPlan.plan_id})).id;
        if(valid(s))location.hash="backtest/sweep/"+id;
      }catch(e){if(valid(s)){stateText(e.message,true);form.querySelector("#wf-launch").disabled=false;}}
    };

    function stageName(stage) {return ({screening:"Early formation",formation:"Full formation",evaluation:"Fold test",confirmation_screening:"Final early formation",confirmation_formation:"Final formation",confirmation_evaluation:"Final check"})[stage] || stage;}
    function proposalLabel(id,p) {
      const i=candidateNumbers.size?(candidateNumbers.get(id)??-1):p.proposals.findIndex(v=>v.proposal_id===id);
      return i<0?"—":"P"+String(i+1).padStart(2,"0");
    }
    function labelId(id,p) {const n=el("span",proposalLabel(id,p));if(id)n.title=id;return n;}
    function params(x) {return Object.entries(x || {}).map(([k,v])=>k.replace(/^setting\./,"")+" = "+(v??"off")).join(" · ");}
    function statusLabel(s) {return String(s || "—").replaceAll("_"," ");}
    function recordedSetup() {
      if(!job)return;
      const p=report?.plan || currentPlan;
      const signature=[job.id,job.state,job.attempt,p?.plan_id,report ? job.report_sha256 : ""].join("/");
      if(signature===frozenVersion)return;frozenVersion=signature;
      frozen.replaceChildren();
      frozen.append(el("h3",job.name || "Parameter search"));
      facts(frozen,[["Study",titleId(job.id)],["Plan",titleId(job.plan_id)],["State",statusLabel(job.state)],
        ["Attempt",job.attempt],["Market",report?.provenance?.market?.display_instrument || p?.pins?.market?.display_instrument || report?.instrument || report?.provenance?.instrument],
        ["Feed",report?.provenance?.market_source || p?.pins?.market_source],
        ["Dataset revision",report?.provenance?.dataset_revision?titleId(report.provenance.dataset_revision):null]]);
      const x=job.exposure;
      if(x) {
        const detail=el("details",null,"wf-base");detail.append(el("summary","Known overlapping research · "+x.prior_overlapping_sweeps+" sweeps, "+x.prior_overlapping_backtests+" backtests, "+x.prior_overlapping_studies+" studies"));
        facts(detail,[["Sweeps",x.prior_overlapping_sweeps],["Sum of prior candidate budgets",x.prior_declared_proposals],
          ["Backtests",x.prior_overlapping_backtests],["Fitted studies",x.prior_overlapping_studies],["Unreadable records",x.unreadable_records]]);
        if(x.overlap_examples?.length)table(detail,"Examples of prior overlapping research",["Kind","ID","Start UTC","End excl."],
          x.overlap_examples.map(v=>[v.kind,titleId(v.id),v.overlap_start,v.overlap_end]));
        note(detail,x.scope);frozen.append(detail);
      }
      if(/^[a-f0-9]{32}$/.test(job.id) && job.state!=="loading"){
        const audit=el("a","Attempt audit (JSON)");audit.href=base+"/"+job.id+"/audit";audit.target="_blank";audit.rel="noopener";
        frozen.append(audit);
      }
      if(!p)return;
      frozen.append(el("h3","Frozen search"));
      planFacts(frozen,p);
      if(p.search){
        const space=el("details",null,"wf-base");space.append(el("summary","Parameter space · "+p.spec.axes.length+" axes"));
        table(space,"Registered axis definitions",["Parameter","Values","Choices"],p.spec.axes.map(a=>{
          const v=a.range?a.range.start+":"+a.range.stop+":"+a.range.step:
            a.values.slice(0,12).map(v=>v??"null").join(", ")+(a.values.length>12?" … (full list in export)":"");
          return [a.key,v,digits(axisSize(a))];
        }));
        frozen.append(space);
      }
      const candidates=el("details",null,"wf-base"), candidateBody=el("div");
      const catalog=report?.proposals??p.proposals;
      const catalogLabel=p.search?.version===2?(report?"Evaluated configurations":"Registered starts"):p.search?"Sampled candidates":"Exact grid candidates";
      candidates.append(el("summary",catalogLabel+" · "+catalog.length),candidateBody);
      candidates.ontoggle=()=>{
        if(candidates.open && !candidateBody.childElementCount)table(candidateBody,"Candidate configurations",["ID","Parameters"],catalog.map(v=>[labelId(v.proposal_id,p),params(v.parameters)]));
      };
      frozen.append(candidates);
      frozen.append(el("h3","Execution and coverage"));
      facts(frozen,[["Development start",p.settings.start],["End (exclusive)",p.settings.end],["Signal",p.settings.signal],["Initial cash",display(p.settings.initial_cash)+" "+(p.pins?.market?.quote_currency || "USDT")],
        ["Fee / slippage",p.settings.fee_bps+" / "+p.settings.slippage_bps+" bps per fill"],["Embargo",p.spec.embargo_days+" days"],["Maximum replays",p.counts.replays]]);
      note(frozen,p.period_role || "Walk-forward development on previously accessible history.");
      if(report){
        if(report.counts)facts(frozen,[["Attempted replays",report.counts.replay_attempts],["Completed / failed",report.counts.completed_replays+" / "+report.counts.failed_replays],["Unused replay slots",report.counts.skipped_replays]]);
        const detail=el("details",null,"wf-base");detail.append(el("summary","Report provenance"));
        for(const [k,v] of Object.entries(report.provenance || {}))if(typeof v==="string")facts(detail,[[k.replaceAll("_"," "),v]]);
        facts(detail,[["Report SHA-256",job.report_sha256]]);
        frozen.append(detail);
      }
    }
    function candidateRow(x,p) {
      return [labelId(x.id,p),x.n+" / "+x.expected_n,display(x.mean_daily,pct),
        x.ci95?.map(v=>display(v,pct)).join(" to ") || "—",display(x.p_raw),display(x.p_holm),statusLabel(x.status)];
    }
    function policyLabel(id,p) {
      if(id==="selected")return "Walk-forward selection";
      if(id===p.search?.baseline_id)return "Fixed baseline ("+proposalLabel(id,p)+")";
      return proposalLabel(id,p);
    }
    function renderInference(body,r) {
      const s=r.statistics,p=r.plan;
      body.append(el("h3","Mean daily net return versus cash"));
      const rows=[];if(s.selected){const row=candidateRow(s.selected,p);row[0]="Walk-forward selection";rows.push(row);}
      for(const c of s.candidates){const row=candidateRow(c,p);if(p.search)row[0]=policyLabel(c.id,p);rows.push(row);}
      if(p.search)note(body,"Inference uses recorded fold-test returns for the selected policy and the fixed baseline. Other candidates have formation evidence only.");
      table(body,"Pointwise confidence intervals and corrected hypothesis tests",["Policy","Days / scheduled","Mean / day","95% interval","Raw p","Holm p","Status"],rows);
      if(s.paired_difference){
        const row=candidateRow(s.paired_difference,p);row[0]="Selection minus baseline";
        body.append(el("h3","Paired difference"));
        table(body,"Difference on matched fold-test days",["Pair","Days / scheduled","Mean / day","95% interval","Raw p","Holm p","Status"],[row]);
      }
      const m=s.method;note(body,m.test);note(body,m.baseline);note(body,m.ci);note(body,m.adjustment);note(body,m.coverage);
      facts(body,[["Block length",m.block_days+" days"],["Bootstrap draws",m.draws],["Seed",m.seed],["Family size",m.family_size]]);
      if(m.limits)note(body,Array.isArray(m.limits)?m.limits.join(" "):m.limits);
    }
    function renderRelations(body,r) {
      const s=r.statistics,p=r.plan;
      body.append(el("h3","Correlations of paired daily test returns"));
      table(body,"Pearson and rank correlations for matched out-of-sample days",["Pair","Days / scheduled","Pearson r","Spearman ρ","Left only","Right only","Both missing","Status"],
        s.correlations.map(x=>[policyLabel(x.left,p)+" / "+policyLabel(x.right,p),x.n+" / "+x.expected_n,display(x.pearson),display(x.spearman),x.left_only,x.right_only,x.both_missing,statusLabel(x.status)]));
      note(body,s.method.correlation);
      if(p.search){note(body,"Candidate-wide correlations and parameter sensitivity require test paths for every candidate. This search tests only the selection and fixed baseline.");return;}
      body.append(el("h3","Parameter sensitivity"));
      table(body,"Rank association between each numeric grid axis and candidate performance",["Axis","Candidates","Spearman ρ","Status"],
        s.parameter_sensitivity.map(x=>[x.axis,x.n,display(x.spearman),statusLabel(x.status)]));
      note(body,s.method.sensitivity);
    }
    function renderFolds(body,r) {
      const p=r.plan,evals=r.trials.filter(t=>t.stage==="evaluation");
      body.append(el("h3","Walk-forward selections"));
      const rows=r.fold_results.map(f=>{
        const date=p.folds.find(x=>x.fold_id===f.fold_id);
        const t=evals.find(t=>t.fold_id===f.fold_id && t.proposal_id===f.selected_id);
        const score=f.formation_scores.find(s=>s.proposal_id===f.selected_id)?.score;
        return ["Fold "+date.index,date.test_start,date.test_end,labelId(f.selected_id,p),display(score,pct),display(t?.metrics?.net_return,pct),
          t?.metrics?.trade_count??"—",f.reason || statusLabel(f.state)];
      });
      table(body,"Formation selection and subsequent test result by fold",
        ["Fold","Test start","End excl.","Selected","Formation log / day","Test net","Trades","State"],rows);
      const s=r.statistics?.selected;
      if(s)facts(body,[["Selected path",s.n+" / "+s.expected_n+" test days"],["Mean net / day",display(s.mean_daily,pct)]]);
      if(r.selected_path) {
        const v=r.selected_path;
        facts(body,[["Cumulative net return",display(v.net_return,pct)],["Max daily drawdown",display(v.daily_max_drawdown,pct)]]);
        equityPlot(body,r);
      }
      if(r.confirmation && p.confirmation) {
        const c=r.confirmation,f=p.confirmation,m=c.trial?.metrics;
        body.append(el("h3","Reserved final check"));
        table(body,"Single frozen choice replayed on the final development segment",["Start UTC","End excl.","Selected","Net return","Trades","State"],
          [[f.test_start,f.test_end,labelId(c.selected_id,p),display(m?.net_return,pct),m?.trade_count??"—",c.reason || statusLabel(c.state)]]);
        note(body,"The final check evaluates one formation-selected candidate. Correlations and multiple-testing results use the earlier fold tests.");
      }
      schedule(body,p);
      const detail=el("details",null,"wf-base");
      const evidence=el("div");detail.append(el("summary","Selection evidence"),evidence);
      detail.ontoggle=()=>{
        if(!detail.open || evidence.childElementCount)return;
        if(p.policy)for(const text of Object.values(p.policy))note(evidence,text);
        for(const row of [...r.fold_results,...(r.confirmation?[r.confirmation]:[])]){
          const f=[...p.folds,...(p.confirmation?[p.confirmation]:[])].find(x=>x.fold_id===row.fold_id);
          evidence.append(el("h3",row===r.confirmation?"Final check":"Fold "+f.index));
          facts(evidence,[["Selection ID",row.selection_id],["Formation ends",row.cutoff]]);
          table(evidence,"Eligible candidates at the selection cutoff",["ID","Formation log / day","Eligibility"],row.formation_scores.map(x=>[labelId(x.proposal_id,p),display(x.score,pct),x.eligible?"Eligible":x.reason]));
        }
      };
      body.append(detail);
    }
    function renderSearch(body,r) {
      const p=r.plan,s=p.search;
      const periods=[...p.folds,...(p.confirmation?[p.confirmation]:[])];
      body.append(el("h3","Formation search"));
      if(s.version===2){
        const screening=s.training==="screening";
        const byProposal=new Map(r.proposals.map(v=>[v.proposal_id,v]));
        const bySelection=new Map([...r.fold_results,...(r.confirmation?[r.confirmation]:[])].map(v=>[v.fold_id,v]));
        facts(body,[["Optimizer",methods[s.method]],["Training schedule",schedules[s.training]],
          ["Design space",digits(s.space_size)],["Candidates per fold",digits(s.sampled)],
          ["Unique across periods",digits(r.proposals.length)],["Untried in this run",digits(s.space_size-r.proposals.length)],
          ["Fixed baseline",labelId(s.baseline_id,p)]]);
        const stageHeaders=screening?["Screened","Promoted","Cut"]:[];
        table(body,"Search stages and observed out-of-sample replays per period",["Period","Proposed",...stageHeaders,"Fully trained","Selection","Completed tests","Failed tests"],
          r.search_trace.map(t=>[foldName(t.fold_id),t.asks.length,...(screening?[t.screened_ids.length,t.promoted_ids.length,t.cut_ids.length]:[]),
            bySelection.get(t.fold_id).formation_scores.length,labelId(t.selected_id,p),t.evaluated_ids.length-t.failed_evaluation_ids.length,t.failed_evaluation_ids.length]));
        for(const t of r.search_trace){
          const details=el("details",null,"wf-base"), content=el("div");
          details.append(el("summary",foldName(t.fold_id)+" · proposal history"),content);
          details.ontoggle=()=>{
            if(!details.open || content.childElementCount)return;
            facts(content,[["History ID",titleId(t.proposal_history_id)],["Selection ID",titleId(t.selection_id)]]);
            const fullScores=new Map(bySelection.get(t.fold_id).formation_scores.map(v=>[v.proposal_id,v]));
            const promoted=new Set(t.promoted_ids);
            table(content,"Candidates in proposal order, observed scores and selected settings",["Ask","Candidate","Source","Parameters",...(screening?["Screen log / day","Screen decision"]:[]),"Full log / day","Selected"],
              t.asks.map(a=>{
                const full=fullScores.get(a.proposal_id), config=byProposal.get(a.proposal_id);
                return [a.ordinal+1,labelId(a.proposal_id,p),statusLabel(a.source),params(config.parameters),
                  ...(screening?[display(a.score,pct),promoted.has(a.proposal_id)?"Promoted":a.eligible?"Cut":statusLabel(a.state==="completed"?"ineligible":a.state)]:[]),
                  full?.eligible?display(full.score,pct):full?.reason??"—",t.selected_id===a.proposal_id?"Yes":"—"];
              }));
          };
          body.append(details);
        }
        return;
      }
      facts(body,[["Design space",digits(s.space_size)],["Sampled once",digits(s.sampled)],
        ["Unsampled",digits(s.space_size-s.sampled)],["Fixed baseline",labelId(s.baseline_id,p)]]);
      note(body,"The same seeded sample enters every period. Early formation scores rank candidates by mean daily net log growth. The full formation selects one promoted candidate.");
      const trace=r.search_trace;
      function foldName(id){const f=periods.find(v=>v.fold_id===id);return f===p.confirmation?"Final check":"Fold "+f.index;}
      table(body,"Search stages and observed out-of-sample replays per period",["Period","Screened","Promoted","Cut","Selection","Completed tests","Failed tests","Sampled without a test"],
        trace.map(t=>{
          const tests=r.trials.filter(x=>x.fold_id===t.fold_id && ["evaluation","confirmation_evaluation"].includes(x.stage));
          return [foldName(t.fold_id),t.screened_ids.length,t.promoted_ids.length,t.cut_ids.length,labelId(t.selected_id,p),
            tests.filter(x=>x.state==="completed").length,t.failed_evaluation_ids.length,t.oos_not_run_ids.length];
        }));
      note(body,"A cut skips full formation for this period. The fixed baseline always receives its scheduled fold test. A selection that matches it shares that replay.");
      for(const t of trace) {
        const details=el("details",null,"wf-base"), content=el("div");
        details.append(el("summary",foldName(t.fold_id)+" · screen ranking"),content);
        details.ontoggle=()=>{
          if(!details.open || content.childElementCount)return;
          facts(content,[["Promotion receipt",titleId(t.promotion_id)]]);
          const promoted=new Set(t.promoted_ids);
          const scores=[...t.screen_scores].sort((a,b)=>(a.rank??Infinity)-(b.rank??Infinity) || a.ordinal-b.ordinal);
          table(content,"Formation scores and advancement",["Rank","Candidate","Mean log / day","Screen state","Decision"],
            scores.map(x=>[x.rank??"—",labelId(x.proposal_id,p),display(x.score,pct),x.reason || statusLabel(x.state),promoted.has(x.proposal_id)?"Promoted":"Cut"]));
        };
        body.append(details);
      }
    }
    function renderTrials(body,r) {
      const p=r.plan, filters=el("div",null,"wf-filters");
      function pick(title,value,items,update) {const l=el("label",title+" "),s=el("select");s.replaceChildren(...items.map(([v,k])=>new Option(k,v)));s.value=value;s.onchange=()=>{update(s.value);trialPage=0;renderReport();results.querySelector('[aria-label="'+title+'"]')?.focus();};s.setAttribute("aria-label",title);l.append(s);filters.append(l);}
      const folds=[...p.folds,...(p.confirmation?[p.confirmation]:[])];
      pick("Period",filterFold,[["","All periods"],...folds.map(f=>[f.fold_id,f===p.confirmation?"Final check":"Fold "+f.index])],v=>filterFold=v);
      pick("Stage",filterStage,[["","All stages"],...Array.from(new Set(r.trials.map(t=>t.stage))).map(s=>[s,stageName(s)])],v=>filterStage=v);
      pick("State",filterState,[["","All states"],...Array.from(new Set(r.trials.map(t=>t.state))).map(s=>[s,statusLabel(s)])],v=>filterState=v);
      body.append(filters);
      const rows=r.trials.filter(t=>(!filterFold || t.fold_id===filterFold) && (!filterStage || t.stage===filterStage) && (!filterState || t.state===filterState));
      const pageSize=50, start=trialPage*pageSize, end=Math.min(start+pageSize,rows.length);
      note(body,rows.length+" of "+r.trials.length+" recorded trials."+(rows.length>pageSize?" Showing "+(start+1)+"–"+end+".":""));
      if(rows.length>pageSize){
        const nav=el("div",null,"wf-actions");
        for(const [name,delta,disabled] of [["Previous trials",-1,start===0],["Next trials",1,end===rows.length]]){
          const button=el("button",name);button.type="button";button.disabled=disabled;
          button.onclick=()=>{trialPage+=delta;renderReport();results.querySelector('[data-report-tab="trials"]').focus();};nav.append(button);
        }
        body.append(nav);
      }
      const quote=p.pins?.market?.quote_currency || "USDT";
      table(body,"Every attempted backtest, including failed trials",["Chart","Period","Stage","ID","State","Net return","Drawdown","Long / short","Long net "+quote,"Short net "+quote,"Turnover ×","Fees "+quote,"Slippage "+quote,"Funding "+quote,"Missing signal bars","Trial"],
        rows.slice(start,end).map(t=>{
          const f=folds.find(f=>f.fold_id===t.fold_id),m=t.metrics || {};
          let chart="—";
          if(t.state==="completed"){
            chart=el("button","Chart");chart.type="button";chart.dataset.trialChart=t.trial_id;chart.disabled=!!chartRequest;
            chart.title="Open verified fills for "+proposalLabel(t.proposal_id,p)+" · "+stageName(t.stage)+" · "+t.start;
            chart.onclick=()=>openChart(t.trial_id);
          }
          return [chart,f===p.confirmation?"Final check":"Fold "+f.index,stageName(t.stage),labelId(t.proposal_id,p),t.error || statusLabel(t.state),
            display(m.net_return,pct),display(m.daily_max_drawdown,pct),m.trade_count!=null?m.long_count+" / "+m.short_count:"—",display(m.long_net),display(m.short_net),display(m.turnover_on_starting_equity),display(m.fees),display(m.slippage),display(m.funding),m.missing_signal_bars??"—",titleId(t.trial_id)];
        }));
    }
    async function openChart(trialId) {
      if(chartRequest || !wanted)return;
      const id=wanted,s=(chartRequest=new AbortController()).signal;
      for(const b of results.querySelectorAll("[data-trial-chart]"))b.disabled=true;
      stateText("Replaying the frozen trial and verifying its chart evidence…");
      try{
        const result=await api(base+"/"+id+"/trials/"+trialId+"/backtest",s,{});
        if(!/^[a-f0-9]{32}$/.test(result.id))throw Error("Invalid recorded chart ID.");
        if(valid(s) && wanted===id)location.hash="backtest/"+result.id;
      }catch(e){if(valid(s))stateText(e.message,true);}
      finally{if(chartRequest?.signal===s)chartRequest=null;for(const b of results.querySelectorAll("[data-trial-chart]"))b.disabled=false;}
    }
    function renderReport() {
      results.replaceChildren();if(!report)return;
      const r=report;
      const nav=el("nav",null,"wf-tabs");nav.setAttribute("aria-label","Parameter search report sections");
      const content=el("div");
      const tabs=[["folds","Fold selections",renderFolds],...(r.plan.search?[["search","Search trace",renderSearch]]:[]),["tests","Statistical tests",renderInference],["correlations","Correlations",renderRelations],["trials","Trial ledger",renderTrials]];
      for(const [key,name,render] of tabs){const b=el("button",name);b.type="button";b.dataset.reportTab=key;
        b.setAttribute("aria-pressed",String(key===tab));b.onclick=()=>{tab=key;renderReport();results.querySelector('[data-report-tab="'+key+'"]').focus();};nav.append(b);
        if(key===tab)render(content,r);
      }
      results.append(nav,content);
    }
    async function readReport(id,digest,s) {
      const response=await fetch(base+"/"+id+"/report",{signal:s,cache:"no-store",credentials:"same-origin"});
      if(!response.ok){const err=await response.json();throw Error(err.error || "Report unavailable.");}
      const wire=await response.arrayBuffer();
      if(!/^[a-f0-9]{64}$/.test(digest || ""))throw Error("The published report digest is missing.");
      const actual=Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",wire)),v=>v.toString(16).padStart(2,"0")).join("");
      if(actual!==digest)throw Error("Report checksum changed. Reload the saved sweep to verify its published report.");
      if(!valid(s))return;
      report=JSON.parse(new TextDecoder().decode(wire));reportWire=wire;actions.download.disabled=false;
      candidateNumbers.clear();(report.proposals??report.plan.proposals).forEach((v,i)=>candidateNumbers.set(v.proposal_id,i));
      recordedSetup();renderReport();
    }
    async function monitor(id,s) {
      try{
        const state=await api(base+"/"+id,s);if(!valid(s))return;
        setRecord(state);historyList();
        if(!currentPlan && state.state!=="completed"){
          const plan=await api(base+"/"+id+"/plan",s);if(!valid(s))return;currentPlan=plan;
          results.replaceChildren();schedule(results,plan);
        }
        recordedSetup();
        const progress=state.progress || {};
        stateText((stopping && state.state==="running"?"Stopping after the current replay":statusLabel(state.state))+(progress.total!=null?" · "+(progress.done??0)+" replays / "+progress.total+" maximum":"")+(state.error?" · "+state.error:""),
          ["failed","interrupted"].includes(state.state));
        if(state.state==="completed") {await readReport(id,state.report_sha256,s);if(valid(s))refreshHistory();}
        else if(["queued","running","cancelling"].includes(state.state))poll=setTimeout(()=>monitor(id,s),900);
        else if(valid(s))refreshHistory();
      }catch(e){if(valid(s)){stateText(e.message,true);results.replaceChildren();const retry=el("button","Reload evidence");retry.onclick=()=>openJob(id);results.append(retry);}}
    }
    function openJob(id) {
      if(!/^[a-f0-9]{32}$/.test(id)){newSetup();stateText("Invalid search link. Choose a saved search.",true);return;}
      wanted=id;stopping=false;frozenVersion="";currentPlan=null;reviewed=null;report=null;reportWire=null;candidateNumbers.clear();tab="folds";trialPage=0;filterFold=filterStage=filterState="";
      setRecord({id,state:"loading"});historyList();frozen.replaceChildren();results.replaceChildren();note(results,"Loading frozen search evidence…");
      stateText("Opening search…");const s=begin();monitor(id,s);
    }
    async function jobAction(action) {
      if(!job || !wanted)return;const id=wanted,s=begin();actions.retry.disabled=true;actions.stop.disabled=true;
      try{await api(base+"/"+id+"/"+action,s,{});if(valid(s)){stopping=action==="cancel";await monitor(id,s);}}
      catch(e){if(valid(s))stateText(e.message,true);}
      finally{actions.retry.disabled=false;actions.stop.disabled=stopping && !actions.stop.hidden;}
    }
    actions.retry.onclick=()=>jobAction("retry");actions.stop.onclick=()=>jobAction("cancel");
    actions.download.onclick=()=>{
      if(!reportWire)return;const url=URL.createObjectURL(new Blob([reportWire],{type:"application/json"}));
      const a=el("a");a.href=url;a.download="backtest-sweep-"+wanted+".json";a.click();setTimeout(()=>URL.revokeObjectURL(url),2000);
    };
    function newSetup() {
      cancelWork();wanted=null;report=null;reportWire=null;candidateNumbers.clear();reviewed=null;currentPlan=null;setRecord(null);historyList();contextChanged(true);
    }
    $("#wf-new").onclick=()=>{if(location.hash==="#backtest/sweep")newSetup();else location.hash="backtest/sweep";};
    actions.history.onchange=()=>{location.hash="backtest/sweep"+(actions.history.value?"/"+actions.history.value:"");};
    return {
      contextChanged,
      enter(id) {const stayed=active;active=true;refreshHistory();if(id)openJob(id);else if(!stayed || wanted)newSetup();else contextChanged();},
      leave() {active=false;cancelWork();listing?.abort();chartRequest?.abort();chartRequest=null;layout.leave();}
    };
  }
  window.BacktestSweep={mount};
})();
