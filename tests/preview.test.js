const test = require("node:test");
const assert = require("node:assert/strict");
const {createMarketPreview} = require("../web/preview.js");

test("compact preview reuses only the exact pinned candles, including clamped windows and gaps", async () => {
  const data = {revision:"a",start:3600,end:10800,step:3600};
  const columns = {open:[9,null,10], high:[1000,null,13], low:[1,null,9], close:[10,null,12], volume:[3,null,4]};
  const requests = [];
  const preview = createMarketPreview(async (_, query) => {
    requests.push(query);
    const hit = query.market_cache?.dataset_revision === data.revision;
    return {dataset_revision:data.revision, window:{start:3600,end:10800},
      market:{start:3600,step:3600,count:3,columns:hit?null:columns},outputs:[]};
  },()=>data);
  const first = await preview("/api/preview", {start:-100,end:999999});
  assert.deepEqual(first.rows.map(r=>[r.time,r.high,r.low]), [[3600,1000,1],[7200,null,null],[10800,13,9]]);
  const second=await preview("/api/nodes/test",{});
  assert.equal(first.rows,second.rows);
  assert.deepEqual(requests[1].market_cache,{dataset_revision:"a",start:3600,end:10800});
  data.revision="b";
  const third=await preview("/api/preview",{});
  assert.equal(requests[2].market_cache,undefined);assert.notEqual(third.rows,first.rows);
});

test("an in-flight cache hit retains its original entry past eviction", async () => {
  const data={revision:"v1",start:0,end:36000,step:3600};
  let release;
  const preview=createMarketPreview(async (_,q)=>{
    const start=q.start,cols=Object.fromEntries(["open","high","low","close","volume"].map(k=>[k,[start]]));
    if(q.market_cache)await new Promise(resolve=>{release=resolve;});
    return {window:{start,end:start},dataset_revision:"v1",market:{start,step:3600,count:1,columns:q.market_cache?null:cols}};
  },()=>data);
  const one=await preview("",{start:0,end:0});
  const delayed=preview("",{start:0,end:0});
  for(let i=1;i<=5;i++)await preview("",{start:i*3600,end:i*3600});
  release();
  assert.equal((await delayed).rows,one.rows);
});
