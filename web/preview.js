"use strict";

// Each cache entry is a complete, immutable window of actual candles.
// In-flight requests retain the exact entry they offered, even after eviction.
function createMarketPreview(request, datasetInfo) {
  const entries = new Map();
  const rowBudget = 100000;
  const fields = ["open", "high", "low", "close", "volume"];
  let retainedRows = 0;
  const key = (dataset, revision, start, end) => [dataset, revision, start, end].join("/");

  function remember(id, entry) {
    if (entry.rows.length > rowBudget) return;
    if (entries.has(id)) retainedRows -= entries.get(id).rows.length;
    entries.delete(id);
    entries.set(id, entry);
    retainedRows += entry.rows.length;
    while (entries.size > 4 || retainedRows > rowBudget) {
      const oldest = entries.keys().next().value;
      retainedRows -= entries.get(oldest).rows.length;
      entries.delete(oldest);
    }
  }

  return async function preview(path, body) {
    const dataset = body.graph?.dataset_id || "btc-spot-1h";
    const data = body.graph?.market_window ?? datasetInfo(dataset);
    let entry = null;
    if (data?.revision && (!data.id || data.id === dataset) && [data.start, data.end, data.step].every(Number.isSafeInteger) && data.step > 0) {
      const from = Math.max(body.start ?? data.start, data.start);
      const through = Math.min(body.end ?? data.end, data.end);
      const start = data.start + Math.ceil((from - data.start) / data.step) * data.step;
      const end = data.start + Math.floor((through - data.start) / data.step) * data.step;
      entry = entries.get(key(dataset, data.revision, start, end));
    }
    const query = { ...body, response_format: "compact" };
    if (entry) query.market_cache = entry.token;
    const result = await request(path, query);
    if (Array.isArray(result.rows)) return result; // A previously running release can still serve the UI.
    const m = result.market;
    if (!m || !Number.isSafeInteger(m.count) || m.count < 1 || !Number.isSafeInteger(m.step) || m.step <= 0 ||
        m.start !== result.window.start || m.start + (m.count - 1) * m.step !== result.window.end)
      throw new Error("The returned candle grid does not match the preview window.");
    const token = {dataset_revision: result.dataset_revision, start: result.window.start, end: result.window.end};
    const id = key(result.dataset?.id || dataset, token.dataset_revision, token.start, token.end);
    let rows;
    if (m.columns === null) {
      if (!entry || entry.token.dataset_revision !== token.dataset_revision || entry.token.start !== token.start || entry.token.end !== token.end)
        throw new Error("The server referenced a different candle window. Refresh the preview.");
      rows = entry.rows;
    } else {
      const c = m.columns;
      if (!c || !fields.every(f => Array.isArray(c[f]) && c[f].length === m.count))
        throw new Error("The preview contains incomplete market columns.");
      rows = Array.from({length:m.count}, (_,i) => ({
        time:m.start+i*m.step, open:c.open[i], high:c.high[i], low:c.low[i], close:c.close[i], volume:c.volume[i]
      }));
    }
    remember(id, {token, rows});
    delete result.market;
    result.rows = rows;
    return result;
  };
}
if (typeof module !== "undefined" && module.exports) module.exports = {createMarketPreview};
