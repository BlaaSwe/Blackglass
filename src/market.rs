use crate::{bad, engine, internal, not_found, now, ApiError, ApiResult};
use engine::valid_market_id as valid_id;
use serde::{Deserialize, Serialize, Serializer};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeSet, HashMap, VecDeque};
use std::fs;
use std::io::{Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Instant, SystemTime};

pub(crate) const FIELDS: [&str; 5] = ["open", "high", "low", "close", "volume"];

pub fn active_path(data: &Path) -> PathBuf {
    let file = data.join("market.parquet");
    if file.exists() {
        file
    } else {
        data.join("market.json")
    }
}

pub enum Reply {
    Json(Value),
    Encoded(Vec<u8>),
}

#[derive(Serialize, Clone, Copy)]
struct Columns<'a> {
    open: &'a [Option<f64>],
    high: &'a [Option<f64>],
    low: &'a [Option<f64>],
    close: &'a [Option<f64>],
    volume: &'a [Option<f64>],
}

#[derive(Serialize)]
struct Market<'a> {
    start: i64,
    step: i64,
    count: usize,
    columns: Option<Columns<'a>>,
}

struct Rows<'a> {
    start: i64,
    step: i64,
    columns: Columns<'a>,
}

impl Serialize for Rows<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        #[derive(Serialize)]
        struct Row {
            time: i64,
            open: Option<f64>,
            high: Option<f64>,
            low: Option<f64>,
            close: Option<f64>,
            volume: Option<f64>,
        }
        let c = &self.columns;
        serializer.collect_seq((0..c.close.len()).map(|i| Row {
            time: self.start + i as i64 * self.step,
            open: c.open[i],
            high: c.high[i],
            low: c.low[i],
            close: c.close[i],
            volume: c.volume[i],
        }))
    }
}

#[derive(Serialize)]
struct Descriptor<'a> {
    node: &'a str,
    name: &'a str,
    band: f64,
    lookahead: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    decision_lookahead: Option<usize>,
}
#[derive(Serialize)]
struct Stats {
    long: usize,
    short: usize,
    flat: usize,
    missing: usize,
    valid: usize,
    mean: Option<f64>,
}
#[derive(Serialize)]
struct Output<'a> {
    #[serde(flatten)]
    descriptor: Descriptor<'a>,
    scores: &'a [Option<f64>],
    labels: Vec<Option<i8>>,
    stats: Stats,
}

#[derive(Serialize)]
struct RunView<'a> {
    id: Option<&'a str>,
    graph: &'a Value,
    graph_hash: String,
    dataset_revision: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    dataset: Option<&'a Value>,
    dataset_end: i64,
    created_at: u64,
    elapsed_ms: u64,
    request: Value,
    window: Value,
    outputs: Vec<Output<'a>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    rows: Option<Rows<'a>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    market: Option<Market<'a>>,
}

pub struct Dataset {
    start: i64,
    step: i64,
    size: usize,
    columns: HashMap<String, Vec<Option<f64>>>,
    gap_prefix: Vec<u32>,
    pub revision: String,
    metadata: Value,
}

pub fn hash(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}

pub const DEFAULT_ID: &str = "btc-spot-1h";
pub const LEGACY_IDS: [&str; 3] = ["btc-5m-noise-v1", "btc-5m-clock-v1", "btc-1h-hawkes-github-v1"];

fn is_digest(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
struct ArchiveReceipt {
    month: String,
    file: String,
    sha256: String,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
struct Manifest {
    schema_version: u32,
    id: String,
    instrument: String,
    venue: String,
    base_currency: String,
    quote_currency: String,
    market_type: String,
    revision: String,
    parquet_sha256: String,
    start: i64,
    end: i64,
    step: i64,
    rows: usize,
    observed: usize,
    missing: usize,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    archives: Vec<ArchiveReceipt>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    refresh_kind: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    refresh_origin: Option<String>,
}

impl Manifest {
    fn info(&self) -> Value {
        let mut value = json!(self);
        value["columns"] = json!(FIELDS);
        value["dataset_revision"] = json!(self.revision);
        value
    }

    fn read(path: &Path, id: &str) -> ApiResult<Self> {
        let file = path.join("manifest.json");
        let metadata = fs::symlink_metadata(&file).map_err(internal)?;
        if !metadata.file_type().is_file() || metadata.len() > 16_384 {
            return Err(bad("Invalid local market manifest file"));
        }
        let manifest: Self = serde_json::from_slice(&fs::read(file).map_err(internal)?)
            .map_err(|error| bad(format!("Invalid local market manifest for '{id}': {error}")))?;
        let text_ok = |v: &str| !v.trim().is_empty() && v.len() <= 120 && !v.chars().any(char::is_control);
        let archive_ok = |a: &ArchiveReceipt| {
            a.month.len() == 7 && a.month.as_bytes()[4] == b'-'
                && a.month.bytes().all(|c| c.is_ascii_digit() || c == b'-')
                && a.file.len() <= 100 && a.file.ends_with(".zip")
                && a.file.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'.')
                && is_digest(&a.sha256)
        };
        let m = &manifest;
        if m.schema_version != 1 || m.id != id || m.market_type != "spot"
            || !matches!(m.step, 300 | 3600) || !(1..=1_000_000).contains(&m.rows)
            || m.start.rem_euclid(m.step) != 0
            || m.start.checked_add((m.rows as i64 - 1) * m.step) != Some(m.end)
            || m.observed == 0 || m.observed.checked_add(m.missing) != Some(m.rows)
            || !is_digest(&m.revision) || !is_digest(&m.parquet_sha256)
            || ![&m.instrument, &m.venue, &m.base_currency, &m.quote_currency].iter().all(|x| text_ok(x))
            || m.archives.len() > 96 || !m.archives.iter().all(archive_ok)
            || m.refresh_kind.as_deref().is_some_and(|kind| kind != "binance_spot" || m.venue != "Binance")
            || m.refresh_origin.as_deref().is_some_and(|origin| m.refresh_kind.is_none() || !valid_id(origin))
        {
            return Err(bad(format!("Invalid local market manifest for '{id}'")));
        }
        Ok(manifest)
    }
}

pub struct Registry {
    root: PathBuf,
    cache: Mutex<VecDeque<(Manifest, TapeStamp, Arc<Dataset>)>>,
    btc_archive: Mutex<VecDeque<(TapeStamp, Arc<Dataset>)>>,
}

#[derive(Eq, PartialEq)]
struct TapeStamp {
    size: u64,
    modified: SystemTime,
    created: Option<SystemTime>,
}

impl TapeStamp {
    fn read(path: &Path) -> ApiResult<Self> {
        let tape = fs::symlink_metadata(path).map_err(internal)?;
        if !tape.file_type().is_file() {
            return Err(bad("Invalid local market Parquet file"));
        }
        Ok(Self {
            size: tape.len(),
            modified: tape.modified().map_err(internal)?,
            created: tape.created().ok(),
        })
    }
}

impl Registry {
    pub fn new(root: PathBuf) -> Self {
        Self { root, cache: Mutex::new(VecDeque::new()), btc_archive: Mutex::new(VecDeque::new()) }
    }

    fn archived_btc_path(&self, revision: &str) -> PathBuf {
        self.root.with_file_name("market-tapes").join(format!("{revision}.parquet"))
    }

    fn cache_btc(cache: &mut VecDeque<(TapeStamp, Arc<Dataset>)>, stamp: TapeStamp, dataset: Arc<Dataset>) {
        cache.retain(|(_, existing)| existing.revision != dataset.revision);
        if cache.len() >= 4 {
            cache.pop_front();
        }
        cache.push_back((stamp, dataset));
    }

    pub fn preserve_btc(&self, active: &Arc<Dataset>) -> ApiResult<()> {
        let path = self.archived_btc_path(&active.revision);
        let mut cache = self.btc_archive.lock().map_err(|_| internal("Could not read the pinned BTC cache"))?;
        if let Ok(stamp) = TapeStamp::read(&path) {
            if cache.iter().any(|(s, tape)| *s == stamp && tape.revision == active.revision) {
                return Ok(());
            }
        }
        active.pin(self.root.parent().ok_or_else(|| internal("Missing market directory"))?)?;
        Self::cache_btc(&mut cache, TapeStamp::read(&path)?, active.clone());
        Ok(())
    }

    fn btc_binding(&self, active: &Arc<Dataset>, expected: Option<&Value>) -> ApiResult<Arc<Dataset>> {
        let Err(stale) = check_revision(DEFAULT_ID, &active.revision, expected) else {
            return Ok(active.clone());
        };
        let Some(revision) = expected.and_then(Value::as_str).filter(|v| is_digest(v)) else {
            return Err(stale);
        };
        let path = self.archived_btc_path(revision);
        if !path.exists() {
            return Err(stale);
        }
        let mut cache = self.btc_archive.lock().map_err(|_| internal("Could not read the pinned BTC cache"))?;
        let stamp = TapeStamp::read(&path)?;
        if let Some(position) = cache.iter().position(|(s, tape)| *s == stamp && tape.revision == revision) {
            let entry = cache.remove(position).unwrap();
            let result = entry.1.clone();
            cache.push_back(entry);
            return Ok(result);
        }
        let dataset = Arc::new(Dataset::load(&path)?);
        if dataset.revision != revision || TapeStamp::read(&path)? != stamp {
            return Err(bad("The archived BTC tape failed revision verification"));
        }
        Self::cache_btc(&mut cache, stamp, dataset.clone());
        Ok(dataset)
    }

    fn manifest(&self, id: &str) -> ApiResult<(PathBuf, Manifest)> {
        if !valid_id(id) {
            return Err(bad("Invalid dataset_id"));
        }
        let path = self.root.join(id);
        if !fs::symlink_metadata(&self.root).is_ok_and(|m| m.file_type().is_dir())
            || !fs::symlink_metadata(&path).is_ok_and(|m| m.file_type().is_dir())
        {
            return Err(not_found(format!("Market '{id}' is not installed")));
        }
        let manifest = Manifest::read(&path, id)?;
        Ok((path.join("market.parquet"), manifest))
    }

    pub fn list(&self) -> Vec<Value> {
        if !fs::symlink_metadata(&self.root).is_ok_and(|m| m.file_type().is_dir()) {
            return Vec::new();
        }
        let ids = fs::read_dir(&self.root).ok().into_iter().flatten().flatten()
            .filter_map(|entry| entry.file_name().into_string().ok())
            .filter(|id| valid_id(id) && id != DEFAULT_ID && !LEGACY_IDS.contains(&id.as_str()))
            .collect::<BTreeSet<_>>();
        ids.into_iter()
            .filter_map(|id| self.manifest(&id).ok())
            .filter(|(path, _)| fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_file()))
            .map(|(_, manifest)| manifest.info())
            .collect()
    }

    pub fn load(&self, id: &str, expected: Option<&Value>) -> ApiResult<Arc<Dataset>> {
        let (path, manifest) = self.manifest(id)?;
        check_revision(id, &manifest.revision, expected)?;
        let mut cache = self.cache.lock().map_err(|_| internal("Could not read market cache"))?;
        let stamp = TapeStamp::read(&path)?;
        if let Some(position) = cache.iter().position(|(m, s, _)| *m == manifest && *s == stamp) {
            let entry = cache.remove(position).unwrap();
            let result = entry.2.clone();
            cache.push_back(entry);
            return Ok(result);
        }
        let mut file = fs::File::open(&path).map_err(internal)?;
        let mut digest = Sha256::new();
        std::io::copy(&mut file, &mut digest).map_err(internal)?;
        if format!("{:x}", digest.finalize()) != manifest.parquet_sha256 {
            return Err(bad(format!("Market '{id}' Parquet file checksum changed")));
        }
        file.seek(SeekFrom::Start(0)).map_err(internal)?;
        let tape = crate::spot_tape::read_file(file)?;
        let mut data = Dataset::from_columns(tape.start, tape.step, tape.source, tape.revision, tape.columns)?;
        let info = manifest.info();
        if !["start", "end", "step", "rows", "observed", "missing", "revision"].iter().all(|key| data.metadata[key] == info[key]) {
            return Err(bad(format!("Market '{id}' manifest and tape disagree on identity or coverage")));
        }
        let [open, high, low, close, volume] = FIELDS.map(|field| &data.columns[field]);
        for i in 0..data.size {
            match (open[i], high[i], low[i], close[i], volume[i]) {
                (Some(o), Some(h), Some(l), Some(c), Some(_)) if l <= o.min(c) && h >= o.max(c) => {}
                (None, None, None, None, None) => {}
                _ => return Err(bad(format!("Market '{id}' has an invalid OHLCV bar at row {}", i + 1))),
            }
        }
        if TapeStamp::read(&path)? != stamp {
            return Err(ApiError(409, json!({"error":format!("Local market '{id}' changed during loading. Retry.")})));
        }
        data.metadata.as_object_mut().unwrap().extend(info.as_object().unwrap().clone());
        let data = Arc::new(data);
        cache.retain(|(m, _, _)| m.id != id);
        let mut retained = cache.iter().map(|(m, _, _)| m.rows).sum::<usize>();
        while cache.len() >= 16 || retained + manifest.rows > 2_000_000 {
            if let Some((m, _, _)) = cache.pop_front() {
                retained -= m.rows;
            }
        }
        cache.push_back((manifest, stamp, data.clone()));
        Ok(data)
    }
}

pub fn check_revision(id: &str, active: &str, expected: Option<&Value>) -> ApiResult<()> {
    if let Some(expected) = expected {
        let revision = expected.as_str().filter(|v| is_digest(v))
            .ok_or_else(|| bad(format!("Market '{id}' requires a SHA-256 revision")))?;
        if revision != active {
            return Err(ApiError(409, json!({
                "error":format!("Pinned market '{id}' has a different revision"),
                "dataset_id":id,"dataset_revision":active,"expected_dataset_revision":revision
            })));
        }
    }
    Ok(())
}

pub type Bindings = HashMap<String, Arc<Dataset>>;

pub fn resolve_bindings(
    primary: &Arc<Dataset>,
    graph: &mut Value,
    executable: &Value,
    default: &Arc<Dataset>,
    registry: &Registry,
) -> ApiResult<Bindings> {
    let pins = graph.get("market_bindings").map(|v| v.as_object()
        .ok_or_else(|| bad("market_bindings must be an object of dataset ids and revisions")))
        .transpose()?;
    let mut resolved = HashMap::new();
    let mut canonical = serde_json::Map::new();
    let mut rows = 0usize;
    for node in executable["nodes"].as_array().into_iter().flatten().filter(|n| n["op"] == "market_source") {
        let id = match node["params"].get("dataset_id") {
            None => DEFAULT_ID,
            Some(v) => v.as_str().filter(|id| valid_id(id))
                .ok_or_else(|| bad("Other market series needs a dataset_id"))?,
        };
        if resolved.contains_key(id) {
            continue;
        }
        let expected = pins.and_then(|m| m.get(id));
        let tape = if id == DEFAULT_ID {
            registry.btc_binding(default, expected)?
        } else if primary.metadata["id"].as_str() == Some(id) {
            check_revision(id, &primary.revision, expected)?;
            primary.clone()
        } else if LEGACY_IDS.contains(&id) {
            return Err(bad("Other market series require a spot tape"));
        } else {
            registry.load(id, expected)?
        };
        if tape.step != primary.step {
            return Err(bad(format!("Market '{id}' must use the same timeframe as the primary market")));
        }
        rows += tape.size;
        if rows > 4_000_000 {
            return Err(bad("Other markets exceed the combined archive size limit of 4,000,000 bars"));
        }
        canonical.insert(id.to_owned(), json!(tape.revision));
        resolved.insert(id.to_owned(), tape);
    }
    if !canonical.is_empty() || pins.is_some() {
        graph["market_bindings"] = Value::Object(canonical);
    }
    Ok(resolved)
}

impl Dataset {
    pub fn load(path: &Path) -> ApiResult<Self> {
        Self::load_grid(path, 3600)
    }

    pub fn load_grid(path: &Path, grid: i64) -> ApiResult<Self> {
        if path.extension().and_then(|v| v.to_str()) == Some("parquet") {
            let tape = crate::spot_tape::read(path)?;
            if tape.step != grid {
                return Err(internal("Spot Parquet timeframe differs from the requested grid"));
            }
            return Self::from_columns(tape.start, tape.step, tape.source, tape.revision, tape.columns);
        }
        let bytes = fs::read(path).map_err(internal)?;
        let revision = hash(&bytes);
        let data: Value = serde_json::from_slice(&bytes).map_err(internal)?;
        let start = data["start"]
            .as_i64()
            .ok_or_else(|| internal("Missing archive start"))?;
        let step = data["step"]
            .as_i64()
            .ok_or_else(|| internal("Missing archive step"))?;
        if !matches!(step, 300 | 3600) || step != grid || start.rem_euclid(step) != 0 {
            return Err(internal("Expected a matching UTC candle grid"));
        }
        let mut columns = HashMap::new();
        for field in FIELDS {
            let raw = data["columns"][field]
                .as_array()
                .ok_or_else(|| internal(format!("Missing {field} column")))?;
            let values: ApiResult<Vec<_>> = raw
                .iter()
                .map(|x| {
                    if x.is_null() {
                        return Ok(None);
                    }
                    x.as_f64()
                        .map(Some)
                        .ok_or_else(|| internal(format!("Invalid {field} value")))
                })
                .collect();
            columns.insert(field.to_owned(), values?);
        }
        if grid == 300 {
            for field in engine::STUDY_FIELDS {
                let Some(raw) = data["columns"][field].as_array() else { continue; };
                let values = raw.iter().map(|x| {
                    if x.is_null() { Ok(None) } else {
                        x.as_f64().filter(|v| v.is_finite()).map(Some)
                            .ok_or_else(|| internal(format!("Invalid {field} value")))
                    }
                }).collect::<ApiResult<Vec<_>>>()?;
                columns.insert(field.to_owned(), values);
            }
        }
        Self::from_columns(start, step, data["source"].clone(), revision, columns)
    }

    fn from_columns(
        start: i64,
        step: i64,
        source: Value,
        revision: String,
        columns: crate::spot_tape::Prices,
    ) -> ApiResult<Self> {
        for field in FIELDS {
            if columns[field]
                .iter()
                .flatten()
                .any(|v| !v.is_finite() || if field == "volume" { *v < 0. } else { *v <= 0. })
            {
                return Err(internal(format!("Invalid {field} value")));
            }
        }
        let size = columns["close"].len();
        if size == 0 || size > 1_000_000 || columns.values().any(|v| v.len() != size) {
            return Err(internal(
                "Market columns must share a nonempty candle clock",
            ));
        }
        let end = start
            .checked_add((size as i64 - 1) * step)
            .ok_or_else(|| internal("Invalid archive end"))?;
        let mut gap_prefix = Vec::with_capacity(size + 1);
        gap_prefix.push(0u32);
        for value in &columns["close"] {
            gap_prefix.push(gap_prefix.last().unwrap() + u32::from(value.is_none()));
        }
        let missing = gap_prefix[size] as usize;
        let observed = size - missing;
        let metadata = json!({"start":start,"end":end,"step":step,"rows":size,"observed":observed,
            "missing":missing,"source":source,"columns":FIELDS,"revision":revision,
            "dataset_revision":revision});
        Ok(Self {
            start,
            step,
            size,
            columns,
            gap_prefix,
            revision,
            metadata,
        })
    }

    pub fn info(&self) -> Value {
        self.metadata.clone()
    }

    pub fn window_pin(&self) -> Value {
        json!({"start":self.start,"end":self.metadata["end"],"step":self.step,"revision":self.revision})
    }

    fn other_markets<'a>(&self, bindings: &'a Bindings) -> HashMap<String, engine::MarketSeries<'a>> {
        bindings.iter().map(|(id, tape)| {
            // The common timeframe is validated before binding. Divide first to avoid overflow.
            let offset = self.start.div_euclid(self.step) - tape.start.div_euclid(self.step);
            (id.clone(), engine::MarketSeries { offset, columns: &tape.columns, gap_prefix: &tape.gap_prefix })
        }).collect()
    }

    pub fn pin(&self, data: &Path) -> ApiResult<PathBuf> {
        crate::spot_tape::pin(
            data,
            &self.revision,
            self.start,
            self.step,
            &self.metadata["source"],
            &self.columns,
        )
    }

    pub fn validate(&self, graph: &Value, executable: &Value, bindings: &Bindings) -> ApiResult<Value> {
        check_name(graph)?;
        let short = self
            .columns
            .iter()
            .map(|(k, v)| (k.clone(), v[..v.len().min(3)].to_vec()))
            .collect();
        let stop = self.size.min(3);
        let evaluation = engine::evaluate_market_window(executable, &short, &self.other_markets(bindings), 0, stop).map_err(bad)?;
        let specs = descriptors(graph, &evaluation, true)?;
        let mut reply = json!({"valid":true,"graph_hash":hash(&serde_json::to_vec(graph).map_err(internal)?),"outputs":specs});
        if let Some(pins) = graph.get("market_bindings") {
            reply["market_bindings"] = pins.clone();
        }
        if self.metadata.get("id").is_some() || graph["dataset_id"] == DEFAULT_ID {
            reply["market_window"] = graph["market_window"].clone();
        }
        if self.metadata.get("id").is_some() {
            reply["dataset"] = self.info();
        }
        Ok(reply)
    }

    pub fn simulation(
        &self,
        request: &Value,
        executable: &Value,
        bindings: &Bindings,
        recording: bool,
        compact: bool,
        cache: &Value,
        timings: &mut crate::Timings,
    ) -> ApiResult<Reply> {
        let started = Instant::now();
        if let Some(expected) = request
            .get("expected_dataset_revision")
            .filter(|v| !v.is_null())
        {
            let expected = expected
                .as_str()
                .ok_or_else(|| bad("expected_dataset_revision must be a SHA-256 string"))?;
            if expected != self.revision {
                return Err(crate::ApiError(
                    409,
                    json!({"error":"Dataset revision changed",
                    "dataset_revision":self.revision,"expected_dataset_revision":expected}),
                ));
            }
        }
        let graph = &request["graph"];
        check_name(graph)?;
        let end = self.start + (self.size as i64 - 1) * self.step;
        let from = timestamp(request, "start", self.start)?;
        let through = timestamp(request, "end", end)?;
        if from > through || from > end || through < self.start {
            return Err(bad("Window contains no archive rows"));
        }
        let min = from.max(self.start) - self.start;
        let max = through.min(end) - self.start;
        let first = ((min + self.step - 1) / self.step) as usize;
        let stop = (max / self.step + 1) as usize;
        if first >= stop {
            return Err(bad("No candle close falls in this window"));
        }
        let output_count = graph["outputs"].as_array().map(Vec::len).unwrap_or(0);
        if output_count == 0 || output_count > 32 || (stop - first) * output_count > 800_000 {
            return Err(bad(
                "Choose 1–32 outputs and a window containing at most 800,000 output scores",
            ));
        }
        let evaluating = Instant::now();
        let evaluation =
            engine::evaluate_market_window(executable, &self.columns, &self.other_markets(bindings), first, stop).map_err(bad)?;
        timings.eval = evaluating.elapsed();
        let assembling = Instant::now();
        let count = stop - first;
        let outputs = descriptors(graph, &evaluation, !recording)?
            .into_iter()
            .map(|descriptor| {
                let scores = evaluation
                    .values
                    .get(descriptor.node)
                    .filter(|v| v.len() == count)
                    .ok_or_else(|| internal("Engine result uses a different clock"))?;
                Ok(output(descriptor, scores))
            })
            .collect::<ApiResult<Vec<_>>>()?;
        let start = self.start + first as i64 * self.step;
        let last = self.start + (stop - 1) as i64 * self.step;
        let cached = cache["dataset_revision"].as_str() == Some(&self.revision)
            && cache["start"].as_i64() == Some(start)
            && cache["end"].as_i64() == Some(last);
        let slice = |key: &str| &self.columns[key][first..stop];
        let columns = Columns {
            open: slice("open"),
            high: slice("high"),
            low: slice("low"),
            close: slice("close"),
            volume: slice("volume"),
        };
        let view = RunView {
            id: None,
            graph,
            graph_hash: hash(&serde_json::to_vec(graph).map_err(internal)?),
            dataset_revision: &self.revision,
            dataset: self.metadata.get("id").map(|_| &self.metadata),
            dataset_end: end,
            created_at: now(),
            elapsed_ms: started.elapsed().as_millis() as u64,
            request: json!({"start":request["start"],"end":request["end"],"expected_dataset_revision":request["expected_dataset_revision"]}),
            window: if self.step == 3600 { json!({"start":start,"end":last}) } else { json!({"start":start,"end":last,"step":self.step}) },
            outputs,
            rows: (!compact).then_some(Rows {
                start,
                step: self.step,
                columns,
            }),
            market: compact.then_some(Market {
                start,
                step: self.step,
                count,
                columns: (!cached).then_some(columns),
            }),
        };
        let reply = if recording {
            let record = serde_json::to_value(&view).map_err(internal)?;
            timings.assemble = assembling.elapsed();
            Reply::Json(record)
        } else {
            timings.assemble = assembling.elapsed();
            let start = Instant::now();
            let bytes = serde_json::to_vec(&view).map_err(internal)?;
            timings.encode = start.elapsed();
            Reply::Encoded(bytes)
        };
        let start = Instant::now();
        drop(view);
        drop(evaluation);
        timings.cleanup += start.elapsed();
        Ok(reply)
    }
}

fn timestamp(request: &Value, key: &str, fallback: i64) -> ApiResult<i64> {
    match request.get(key) {
        None | Some(Value::Null) => Ok(fallback),
        Some(v) => v
            .as_i64()
            .ok_or_else(|| bad(format!("{key} must be a Unix timestamp in seconds"))),
    }
}

fn check_name(graph: &Value) -> ApiResult<()> {
    if !graph.is_object()
        || graph["name"]
            .as_str()
            .is_none_or(|s| s.trim().is_empty() || s.len() > 200)
    {
        return Err(bad("Give the graph a name (1–200 bytes)"));
    }
    let n = graph["outputs"].as_array().map(Vec::len).unwrap_or(0);
    if !(1..=32).contains(&n) {
        return Err(bad("Choose one to 32 graph outputs"));
    }
    Ok(())
}

fn descriptors<'a>(
    graph: &'a Value,
    result: &engine::Evaluation,
    include_decision_lookahead: bool,
) -> ApiResult<Vec<Descriptor<'a>>> {
    graph["outputs"]
        .as_array()
        .ok_or_else(|| bad("Missing outputs list"))?
        .iter()
        .map(|spec| {
            let node = spec["node"]
                .as_str()
                .ok_or_else(|| bad("An output must specify a node"))?;
            let name = spec["name"].as_str().unwrap_or(node);
            let band = match spec.get("band") {
                None => 0.,
                Some(b) => b
                    .as_f64()
                    .filter(|v| v.is_finite() && *v >= 0.)
                    .ok_or_else(|| bad("Output band must be finite and nonnegative"))?,
            };
            let lookahead = *result
                .lookahead
                .get(node)
                .ok_or_else(|| bad("Unknown output node"))?;
            Ok(Descriptor {
                node,
                name,
                band,
                lookahead,
                decision_lookahead: include_decision_lookahead
                    .then(|| result.decision_lookahead[node]),
            })
        })
        .collect()
}

fn output<'a>(descriptor: Descriptor<'a>, scores: &'a [Option<f64>]) -> Output<'a> {
    let mut counts = [0usize; 4];
    let mut sum = 0.;
    let labels = scores
        .iter()
        .map(|score| match score {
            Some(x) if x.is_finite() => {
                sum += x;
                let label = if *x > descriptor.band {
                    1
                } else if *x < -descriptor.band {
                    -1
                } else {
                    0
                };
                counts[(label + 1) as usize] += 1;
                Some(label)
            }
            _ => {
                counts[3] += 1;
                None
            }
        })
        .collect();
    let valid = scores.len() - counts[3];
    let stats = Stats {
        long: counts[2],
        short: counts[0],
        flat: counts[1],
        missing: counts[3],
        valid,
        mean: (valid > 0).then(|| sum / valid as f64),
    };
    Output {
        descriptor,
        scores,
        labels,
        stats,
    }
}
