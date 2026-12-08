use crate::{bad, engine, internal, now, ApiResult};
use serde::{Serialize, Serializer};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Instant;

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
    pub revision: String,
    metadata: Value,
}

pub fn hash(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}

impl Dataset {
    pub fn load(path: &Path) -> ApiResult<Self> {
        Self::load_grid(path, 3600)
    }

    pub fn load_grid(path: &Path, grid: i64) -> ApiResult<Self> {
        if grid == 3600 && path.extension().and_then(|v| v.to_str()) == Some("parquet") {
            let tape = crate::spot_tape::read(path)?;
            return Self::from_columns(tape.start, 3600, tape.source, tape.revision, tape.columns);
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
        if step != grid || start.rem_euclid(step) != 0 {
            return Err(internal("Expected UTC hourly archive"));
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
                "Market columns must share a nonempty hourly clock",
            ));
        }
        let end = start
            .checked_add((size as i64 - 1) * step)
            .ok_or_else(|| internal("Invalid archive end"))?;
        let observed = columns["close"].iter().filter(|v| v.is_some()).count();
        let metadata = json!({"start":start,"end":end,"step":step,"rows":size,"observed":observed,
            "missing":size-observed,"source":source,"columns":FIELDS,"revision":revision,
            "dataset_revision":revision});
        Ok(Self {
            start,
            step,
            size,
            columns,
            revision,
            metadata,
        })
    }

    pub fn info(&self) -> Value {
        self.metadata.clone()
    }

    pub fn pin(&self, data: &Path) -> ApiResult<PathBuf> {
        crate::spot_tape::pin(
            data,
            &self.revision,
            self.start,
            &self.metadata["source"],
            &self.columns,
        )
    }

    pub fn validate(&self, graph: &Value, executable: &Value) -> ApiResult<Value> {
        check_name(graph)?;
        let short = self
            .columns
            .iter()
            .map(|(k, v)| (k.clone(), v[..v.len().min(3)].to_vec()))
            .collect();
        let evaluation = engine::evaluate(executable, &short).map_err(bad)?;
        let specs = descriptors(graph, &evaluation, true)?;
        Ok(
            json!({"valid":true,"graph_hash":hash(&serde_json::to_vec(graph).map_err(internal)?),"outputs":specs}),
        )
    }

    pub fn simulation(
        &self,
        request: &Value,
        executable: &Value,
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
            engine::evaluate_window(executable, &self.columns, first, stop).map_err(bad)?;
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
