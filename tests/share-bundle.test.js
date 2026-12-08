"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const share = require("../web/share-bundle.js");
const op = "user.alpha.v4";
const def = {name:"Two bar mean", inputs:["price"], expression:"mean(price, 2)"};
const lib = [{op,definition:def}];
const graph = {version:1,name:"Mean / demo",nodes:[
  {id:"p",op:"source",params:{field:"close"},x:8,y:4},
  {id:"s",op,inputs:["p"],params:{}}],outputs:[{node:"s",band:0,unit:"USDT"}]};
const tape = {revision:"sample",step:3600,source:"local/private",columns:{close:[100]}};
const settings = {signal:"s",side:"long",session:"always",period:"continuous",start:"2024-01-01",
  end:"2024-04-01",fee_bps:4,slippage_bps:2,initial_cash:10000,stop_pct:2};

test("strategy carries used formulas, coordinates and optional execution defaults only", () => {
  const orig = structuredClone(graph);
  orig.custom_nodes = {"user.unused.v1":{name:"Private"}};
  orig.backtest_defaults = {fee_bps:88};
  orig.history = ["PRIVATE"];
  const bundle = share.strategy(orig, settings, lib, tape);
  assert.deepEqual(bundle.dataset,{id:"btc-spot-1h",revision:"sample",step:3600});
  assert.deepEqual(bundle.backtest,settings);
  assert.deepEqual(bundle.graph,{...graph,custom_nodes:{[op]:def}});
  assert.deepEqual(share.parse(JSON.parse(JSON.stringify(bundle))),bundle);
  for (const text of ["backtest_defaults","Private","PRIVATE","local/private","columns"]) assert.ok(!JSON.stringify(bundle).includes(text));
  assert.equal(share.filename(bundle),"Mean-demo.strategy.quant.json");
  assert.equal(share.strategy(orig,null,lib).backtest,undefined);
  assert.equal(share.parse({...bundle,graph:{...bundle.graph,backtest_defaults:{fee_bps:6}}}).graph.backtest_defaults,undefined);
  assert.deepEqual(orig.custom_nodes,{"user.unused.v1":{name:"Private"}});
});

test("indicators round-trip saved revisions and editable drafts", () => {
  for (const revision of [null,4]) {
    const b = share.indicator({...def,test_chart:[900]}, "alpha",revision);
    assert.deepEqual(share.parse(b),b);
    assert.equal(b.revision,revision??undefined);
    assert.deepEqual(b.definition,def);
    assert.equal(share.filename(b),"alpha.indicator.quant.json");
  }
  const probe = share.indicatorGraph(def);
  assert.deepEqual(probe.custom_nodes[probe.nodes.at(-1).op], def);
  assert.deepEqual(probe.nodes.at(-1).inputs,["input0"]);
  assert.throws(() => share.indicator(def,"../alpha"), /node ID/);
  assert.throws(() => share.indicator(def,"alpha",0), /positive revision/);
  assert.throws(() => share.parse({format:"quant-lab/share",kind:"indicator",version:11}),/version/);
  assert.throws(() => share.parse({...share.indicator(def,"alpha"), url:"https://example.invalid"}),/Unknown/);
  assert.equal(share.isBundle(graph),false);
});

test("conflicting names are remapped only inside the imported graph", () => {
  const bundled = share.strategy(graph,null,lib).graph;
  const local = [{op,definition:{...def,expression:"price"}},{op:"user.alpha-shared.v4",definition:def}];
  const result = share.resolveConflicts(bundled,local);
  const alias = "user.alpha-shared-2.v4";
  assert.equal(result.nodes[1].op,alias);
  assert.deepEqual(result.custom_nodes,{[alias]:def});
  assert.deepEqual(result.outputs,graph.outputs);
  assert.equal(local[0].definition.expression,"price");
  assert.equal(bundled.nodes[1].op,op);
  assert.deepEqual(share.resolveConflicts(bundled,[{op,definition:{expression:def.expression,name:def.name,inputs:["price"]}}]),bundled);
});

test("a strategy file must carry the definitions it references and maintain dataset identity", () => {
  assert.throws(() => share.strategy(graph), /Missing formula/);
  const pinned = { ...graph,dataset_id:"btc-5m-noise-v1",market_window:{start:10,end:990,step:300,revision:"xyz"}};
  const b = share.strategy(pinned,null,lib,tape);
  assert.deepEqual(b.dataset,{id:"btc-5m-noise-v1",step:300,revision:"xyz"});
  assert.throws(() => share.parse({...b,dataset:{...b.dataset,id:"another-source"}}), /Dataset identity/);
  assert.throws(() => share.parse({...b,dataset:{...b.dataset,revision:"old"}}), /revision differs/);
  assert.throws(() => share.parse({...b,graph:{...b.graph,dataset_id:"https://example.invalid"}}), /Dataset identity/);
  assert.throws(() => share.parse({...b,graph:{...b.graph,custom_nodes:{}}}), /Missing formula/);
  assert.throws(() => share.parse({...b,dataset:{...b.dataset,path:"local.file"}}), /Unknown/);
});

test("setup fields and dates must suit declared outputs and the replay profile", () => {
  const {stop_pct, ...remaining} = settings;
  const perp = {...graph,dataset_id:"btc-5m-noise-v1"};
  const config = {...remaining,start:"2024-03-01",side:"short",initial_stop:"s",trail_stop:null,initial_mult:2,trail_mult:1};
  assert.deepEqual(share.settings(perp,config),config);
  assert.throws(() => share.settings(graph,{...settings,side:"short"}),/profile/);
  assert.throws(() => share.settings(graph,{...settings,orders:[]}),/Unknown/);
  assert.throws(() => share.settings(graph,{...settings,signal:"missing"}),/output/);
  assert.throws(() => share.settings(graph,{...settings,initial_cash:NaN}),/must be/);
  assert.throws(() => share.settings(graph,{...settings,start:"2024-02-31"}),/UTC date/);
  assert.throws(() => share.settings(graph,{...settings,start:settings.end}),/end/);
  assert.throws(() => share.settings(perp,{...config,stop_pct}),/stop outputs/);
  assert.throws(() => share.settings(perp,{...config,start:"2024-01-01"}),/tape/);
  const hawkes={...graph,dataset_id:"btc-1h-hawkes-github-v1"};
  assert.deepEqual(share.settings(hawkes,{signal:"s",fee_bps:0}),{signal:"s",fee_bps:0});
  assert.throws(() => share.settings(hawkes,{fee_bps:1}),/profile/);
});

test("output roles, colors and execution bindings survive a portable strategy", () => {
  const {stop_pct, ...remaining} = settings;
  const styled = {...graph, dataset_id:"btc-5m-noise-v1", outputs:[
    {...graph.outputs[0], role:"trail_stop", color:"#b06cf0"}, {node:"p", role:"exit"}
  ]};
  const setup = {...remaining, start:"2024-03-01", exit_signal:"p", trail_stop:"s", trail_mode:"price", trail_mult:1};
  const roundtrip = share.parse(share.strategy(styled, setup, lib));
  assert.deepEqual(roundtrip.graph.outputs,styled.outputs);
  assert.deepEqual(roundtrip.backtest, setup);
  assert.throws(() => share.settings(styled, {...setup, trail_mult:2}), /price levels/);
  assert.throws(() => share.settings(styled, {...setup, exit_signal:"missing"}), /exit_signal/);
  assert.throws(() => share.parse({...roundtrip,graph:{...roundtrip.graph,outputs:[{node:"p",color:"red"}]}}), /color/);
});
