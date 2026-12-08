/* Portable strategy and formula definitions. Files contain data and never supply a destination. */
"use strict";
(() => {
  const styles = typeof module !== "undefined" && module.exports ? require("./output-style") : window.QuantOutputStyle;
  const format = "quant-lab/share";
  const customOp = /^user\.([a-z][a-z0-9_-]{0,47})\.v([1-9]\d*)$/;
  const slug = /^[a-z][a-z0-9_-]{0,47}$/;
  const object = x => x !== null && typeof x === "object" && !Array.isArray(x);
  const own = (x,k) => Object.hasOwn(x,k);
  function check(ok, text) { if (!ok) throw new Error(text); }
  function pick(x, keys) {
    return Object.fromEntries(keys.filter(k => own(x,k)).map(k => [k, x[k]]));
  }
  function exactKeys(x, keys, label) {
    check(object(x) && Object.keys(x).every(k => keys.includes(k)), "Unknown or invalid "+label+" field.");
  }
  function validSlug(id) { return typeof id === "string" && slug.test(id) && !["language","test"].includes(id); }
  function positiveInt(n) { return Number.isSafeInteger(n) && n > 0; }
  function date(s) {
    if (typeof s !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
    const ms = Date.parse(s+"T00:00:00Z");
    return Number.isFinite(ms) && new Date(ms).toISOString().slice(0,10) === s;
  }
  function named(x) { return typeof x === "string" && x.trim().length > 0; }

  function definition(value) {
    check(object(value) && named(value.name) && named(value.expression) &&
      Array.isArray(value.inputs) && value.inputs.every(named), "Choose a named indicator with inputs and a formula.");
    check(["description","unit"].every(k => !own(value,k) || typeof value[k] === "string") &&
      (!own(value,"band") || Number.isFinite(value.band) && value.band>=0), "Invalid indicator description, unit or band.");
    const def = pick(value,["name","description","unit","band","inputs","expression"]);
    def.inputs = [...value.inputs];
    if (own(value,"params")) {
      check(Array.isArray(value.params) && value.params.every(object), "Indicator parameters must be a list.");
      def.params = value.params.map(p => {
        check(named(p.key) && (!own(p,"label") || typeof p.label==="string") &&
          ["default","min","max","step"].every(k => Number.isFinite(p[k])), "Invalid numeric indicator parameter.");
        return pick(p,["key","label","default","min","max","step"]);
      });
    }
    return def;
  }
  function indicator(value, id, revision=null) {
    check(validSlug(id), "Choose a node ID starting with a lowercase letter, up to 48 characters.");
    check(revision === null || positiveInt(revision), "Use a saved positive revision or share a draft.");
    return {format,version:1,kind:"indicator",id,...(revision === null ? {} : {revision}),definition:definition(value)};
  }
  function indicatorGraph(value) {
    const def = definition(value), op = "user.share-preview.v1";
    const sources = def.inputs.map((_,i) => ({id:"input"+i,op:"source",params:{field:"close"}}));
    return {version:1,name:def.name,custom_nodes:{[op]:def},nodes:[
      ...sources,{id:"result",op,inputs:sources.map(n => n.id)}],outputs:[{node:"result"}]};
  }
  function portableGraph(g, catalog) {
    check(object(g) && g.version === 1 && named(g.name) && Array.isArray(g.nodes) &&
      g.nodes.length >= 1 && g.nodes.length <= 96 && Array.isArray(g.outputs) &&
      g.outputs.length >= 1 && g.outputs.length <= 32, "Choose a version 1 graph with nodes and outputs.");
    const result = pick(g,["version","name","dataset_id"]);
    if (own(g,"dataset_id")) check(typeof g.dataset_id === "string" && /^[a-z0-9][a-z0-9_-]{0,95}$/.test(g.dataset_id), "Invalid dataset ID.");
    if (own(g,"market_window")) {
      const w = g.market_window;
      check(object(w) && Number.isSafeInteger(w.start) && Number.isSafeInteger(w.end) && w.start <= w.end &&
        positiveInt(w.step) && named(w.revision) && w.revision.length <= 128, "Invalid pinned market window.");
      result.market_window = pick(w,["start","end","step","revision"]);
    }
    if (own(g,"market_bindings")) {
      check(object(g.market_bindings) && Object.keys(g.market_bindings).length <= 96 &&
        Object.entries(g.market_bindings).every(([id, revision]) =>
          /^[a-z0-9][a-z0-9_-]{0,47}$/.test(id) && typeof revision === "string" && /^[a-f0-9]{64}$/.test(revision)),
        "Invalid pinned market inputs.");
      result.market_bindings = {...g.market_bindings};
    }
    const library = new Map(catalog.map(c => [c.op,c.definition]));
    const defs = {}, ids = new Set();
    result.nodes = g.nodes.map(source => {
      check(object(source) && named(source.op) && named(source.id) && !ids.has(source.id), "Invalid or repeated graph node.");
      check(["x","y"].every(k => !own(source,k) || Number.isFinite(source[k])) &&
        (!own(source,"name") || typeof source.name==="string"), "Invalid graph node label or position.");
      ids.add(source.id);
      const n = pick(source,["id","op","name","x","y"]);
      if (own(source,"inputs")) {
        check(Array.isArray(source.inputs) && source.inputs.every(v => v === null || named(v)), "Invalid node inputs.");
        n.inputs = [...source.inputs];
      }
      if (own(source,"params")) {
        check(object(source.params) && Object.values(source.params).every(v =>
          typeof v === "string" || typeof v === "boolean" || Number.isFinite(v)), "Invalid graph node parameters.");
        n.params = {...source.params};
      }
      if (source.op.startsWith("user.")) {
        check(customOp.test(source.op), "Invalid custom operator revision.");
        const def = g.custom_nodes?.[source.op] ?? library.get(source.op);
        check(def, "Missing formula for "+source.op+". Open its original revision before sharing.");
        defs[source.op] = definition(def);
      }
      return n;
    });
    result.outputs = g.outputs.map(o => {
      check(object(o) && ids.has(o.node), "An output refers to an unknown node.");
      check(["unit","name"].every(k => !own(o,k) || typeof o[k]==="string") &&
        (!own(o,"band") || Number.isFinite(o.band) && o.band>=0), "Invalid graph output label or band.");
      check((!own(o,"role") || styles.role(o.role)) && (!own(o,"color") || styles.validColor(o.color)),
        "Invalid graph output role or color.");
      return pick(o,["node","name","unit","band","role","color"]);
    });
    if (Object.keys(defs).length) result.custom_nodes = defs;
    return result;
  }

  function settings(graph, value) {
    const keys = ["signal","exit_signal","initial_stop","trail_stop","trail_mode","initial_mult","trail_mult","stop_pct",
      "start","end","session","period","side","initial_cash","fee_bps","slippage_bps"];
    exactKeys(value, keys, "backtest");
    const s = pick(value,keys);
    check(Object.keys(s).length, "The backtest setup is empty.");
    const outputs = new Set(graph.outputs.map(o => o.node));
    for (const k of ["signal","exit_signal","initial_stop","trail_stop"]) if (own(s,k))
      check(outputs.has(s[k]) || k!=="signal" && s[k]===null, "Choose a declared graph output for "+k+".");
    for (const [k,min,max] of [["initial_cash",1,1e9],["fee_bps",0,100],["slippage_bps",0,100],
      ["initial_mult",0.01,100],["trail_mult",0.01,100]]) if (own(s,k))
      check(Number.isFinite(s[k]) && s[k] >= min && s[k] <= max, "Backtest "+k+" must be between "+min+" and "+max+".");
    if (own(s,"stop_pct") && s.stop_pct !== null)
      check(Number.isFinite(s.stop_pct) && s.stop_pct > 0 && s.stop_pct < 100, "Stop loss must be between 0 and 100 percent.");
    for (const [k,allowed] of [["side",["both","long","short"]],["period",["continuous","study"]],["session",["always","ny"]],["trail_mode",["distance","price"]]])
      if (own(s,k)) check(allowed.includes(s[k]), "Unsupported backtest "+k+".");
    for (const k of ["start","end"]) if (own(s,k)) check(date(s[k]), "Use a UTC date in YYYY-MM-DD format for "+k+".");
    if (s.start && s.end) check(s.start < s.end, "The backtest end must follow the start.");
    let fixed;
    if (graph.dataset_id === "btc-1h-hawkes-github-v1") {
      fixed = {side:"both",session:"always",period:"continuous",start:"2018-01-01",end:"2023-01-01",fee_bps:0,slippage_bps:0,stop_pct:null};
      check(!["exit_signal","initial_stop","trail_stop","initial_mult","trail_mult","trail_mode"].some(k => own(s,k)), "The hourly reference profile has fixed exit and stop rules.");
    } else if (["btc-5m-noise-v1","btc-5m-clock-v1"].includes(graph.dataset_id)) {
      check(!own(s,"stop_pct"), "The perpetual profile uses graph stop outputs.");
      if (s.trail_mode === "price") check(s.trail_stop && (s.trail_mult ?? 1) === 1,
        "Choose a trailing stop output and leave its multiplier at 1 for price levels.");
      const clock=graph.dataset_id==="btc-5m-clock-v1";
      check((!s.start || s.start >= (clock?"2024-01-01":"2024-02-01")) && (!s.end || s.end <= (clock?"2026-11-01":"2024-07-01")), "Choose dates inside the pinned five-minute tape.");
      if(clock) fixed={session:"ny",period:"continuous"};
    } else if (!graph.dataset_id || graph.dataset_id === "btc-spot-1h" || [300,3600].includes(graph.market_window?.step)) {
      fixed = {session:"always",period:"continuous",side:"long",initial_stop:null,trail_stop:null,initial_mult:1,trail_mult:1,trail_mode:"distance"};
      if (s.start && s.end) check(Date.parse(s.end)-Date.parse(s.start)<=366*86400000, "Cash spot supports up to 366 full days.");
    } else {
      throw new Error("This dataset has no portable backtest profile. Share the graph without execution settings.");
    }
    for (const [k,v] of Object.entries(fixed || {})) if (own(s,k))
      check(s[k] === v, "Backtest "+k+" differs from the graph’s execution profile.");
    return s;
  }
  function strategy(value, setup=null, catalog=[], market=null) {
    const graph = portableGraph(value,catalog);
    const dataset = {id:graph.dataset_id || "btc-spot-1h"};
    const tape = graph.market_window || market;
    if (typeof tape?.revision === "string") dataset.revision = tape.revision;
    if (positiveInt(tape?.step)) dataset.step = tape.step;
    const doc = {format,version:1,kind:"strategy",graph,dataset};
    if (setup !== null) doc.backtest = settings(graph,setup);
    return doc;
  }
  function isBundle(data) { return object(data) && (data.format === format || own(data,"format") && ["strategy","indicator"].includes(data.kind)); }
  function parse(data) {
    check(object(data) && data.format === format, "Choose a Blackglass strategy or indicator file.");
    check(data.version === 1, "Blackglass reads version 1 share files.");
    if (data.kind === "indicator") {
      exactKeys(data,["format","version","kind","id","revision","definition"],"indicator file");
      return indicator(data.definition,data.id,data.revision);
    }
    check(data.kind === "strategy", "Choose a strategy or indicator share file.");
    exactKeys(data,["format","version","kind","graph","dataset","backtest"],"strategy file");
    const tape = data.dataset;
    if (tape !== undefined) {
      exactKeys(tape,["id","revision","step"],"dataset");
      check(tape.id === (data.graph?.dataset_id || "btc-spot-1h") &&
        (!own(tape,"revision") || named(tape.revision) && tape.revision.length<=128) &&
        (!own(tape,"step") || positiveInt(tape.step)), "Dataset identity differs from the strategy.");
      for (const k of ["revision","step"]) if (data.graph?.market_window && own(tape,k))
        check(tape[k] === data.graph.market_window[k], "Dataset "+k+" differs from the pinned graph.");
    }
    return strategy(data.graph,data.backtest,[],tape);
  }
  function sorted(value) {
    if (Array.isArray(value)) return value.map(sorted);
    if (!object(value)) return value;
    return Object.fromEntries(Object.keys(value).sort().map(k => [k,sorted(value[k])]));
  }
  function resolveConflicts(graph, catalog=[]) {
    const g = portableGraph(graph,catalog);
    if (!g.custom_nodes) return g;
    const local = new Map(catalog.filter(c => c.definition).map(c => [c.op,c.definition]));
    const used = new Set(Object.keys(g.custom_nodes));
    for (const [op,def] of Object.entries(g.custom_nodes)) {
      if (!local.has(op) || JSON.stringify(sorted(def)) === JSON.stringify(sorted(local.get(op)))) continue;
      const [,id,rev] = customOp.exec(op);
      let n = 1, alias;
      do {
        const suffix = n===1 ? "-shared" : "-shared-"+n;
        alias = "user."+id.slice(0,48-suffix.length)+suffix+".v"+rev;
        n++;
      } while (used.has(alias) || local.has(alias));
      used.add(alias);
      g.custom_nodes[alias] = def;
      delete g.custom_nodes[op];
      for (const node of g.nodes) if (node.op===op) node.op=alias;
    }
    return g;
  }
  function filename(doc) {
    const name = doc.kind === "indicator" ? doc.id : doc.graph.name;
    const base = name.replace(/[^A-Za-z0-9_-]+/g,"-").replace(/^-+|-+$/g,"").slice(0,80) || doc.kind;
    return base+"."+doc.kind+".quant.json";
  }
  const api = {strategy,indicator,indicatorGraph,settings,resolveConflicts,parse,isBundle,filename};
  if (typeof window !== "undefined") window.QuantShare=api;
  if (typeof module !== "undefined" && module.exports) module.exports=api;
})();
