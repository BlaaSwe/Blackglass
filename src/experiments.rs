use crate::{bad, busy, internal, not_found, ApiError, ApiResult, App};
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    mpsc, Arc, Mutex,
};
use std::time::Duration;
use tiny_http::Method;

const SMALL: usize = 262_144;
const RESULTS: usize = 32 * 1024 * 1024;
const LEDGER: usize = 16 * 1024 * 1024;
#[path = "backtest_sweeps.rs"]
mod backtest_sweeps;
pub use backtest_sweeps::route as sweep_route;

pub struct Research {
    home: PathBuf,
    writer: Arc<AtomicBool>,
    retrieval: Mutex<Option<CachedLedger>>,
    validating: Mutex<()>,
    evidence_reader: Mutex<()>,
}

struct CachedLedger {
    job: String,
    replay: String,
    index_digest: String,
    bytes: Vec<u8>,
    digest: String,
}

impl Research {
    pub fn new(root: &Path) -> Self {
        Self {
            home: std::env::var_os("QUANT_LAB_RESEARCH_HOME")
                .map(PathBuf::from)
                .unwrap_or_else(|| root.join("data/research-jobs")),
            writer: Arc::default(),
            retrieval: Mutex::default(),
            validating: Mutex::default(),
            evidence_reader: Mutex::default(),
        }
    }

    fn reserve(&self) -> ApiResult<Slot> {
        self.writer
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Relaxed)
            .map_err(|_| {
                busy("A web research job is running. Wait for it to finish or cancel it.")
            })?;
        Ok(Slot(Arc::clone(&self.writer)))
    }
}

struct Slot(Arc<AtomicBool>);
impl Drop for Slot {
    fn drop(&mut self) {
        self.0.store(false, Ordering::Release);
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    name: String,
    fold_start: String,
    fold_end: String,
    grid: Grid,
    workers: u8,
    preset_id: Option<String>,
    preset_revision: Option<String>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Grid {
    targets: Vec<String>,
    horizons: Vec<i64>,
    leverage: Vec<f64>,
    costs: Vec<Cost>,
    latency_ms: Vec<i64>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Cost {
    fee_bps: f64,
    slippage_bps: f64,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Workers {
    workers: u8,
}

fn encoded(v: Value) -> ApiResult<Vec<u8>> {
    serde_json::to_vec(&v).map_err(internal)
}
fn hash(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}
fn id(s: &str, len: usize) -> bool {
    s.len() == len && s.bytes().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f'))
}
fn conflict(message: &str) -> ApiError {
    ApiError(409, json!({"error":message}))
}
fn bytes(path: &Path, limit: usize) -> ApiResult<Vec<u8>> {
    let f = File::open(path).map_err(|e| {
        if e.kind() == std::io::ErrorKind::NotFound {
            not_found(format!(
                "Missing {}",
                path.file_name().unwrap_or_default().to_string_lossy()
            ))
        } else {
            internal(e)
        }
    })?;
    if f.metadata().map_err(internal)?.len() > limit as u64 {
        return Err(internal("Research document exceeds size limit"));
    }
    let mut out = Vec::new();
    f.take((limit + 1) as u64)
        .read_to_end(&mut out)
        .map_err(internal)?;
    if out.len() > limit {
        return Err(internal("Research document exceeds size limit"));
    }
    Ok(out)
}
fn document(path: &Path, limit: usize) -> ApiResult<Value> {
    serde_json::from_slice(&bytes(path, limit)?).map_err(internal)
}

// Python writes checked documents as {"data":<canonical JSON>,"sha256":"..."}.
// Hash its original bytes so exponent formatting always agrees across languages.
fn unpack(raw: &[u8]) -> ApiResult<&[u8]> {
    let failure = || conflict("Research document checksum mismatch");
    let raw = raw
        .strip_prefix(b"{\"data\":")
        .and_then(|b| b.strip_suffix(b"\"}\n"))
        .ok_or_else(failure)?;
    let (main, digest) = raw
        .split_at_checked(raw.len().checked_sub(64).ok_or_else(failure)?)
        .ok_or_else(failure)?;
    let content = main.strip_suffix(b",\"sha256\":\"").ok_or_else(failure)?;
    if hash(content).as_bytes() != digest {
        return Err(failure());
    }
    Ok(content)
}
fn checkpoint(job: &Path, attempt: u64) -> ApiResult<Value> {
    let data = bytes(
        &job.join(format!("attempts/{attempt:04}.checkpoint.json")),
        RESULTS,
    )?;
    serde_json::from_slice(unpack(&data)?).map_err(internal)
}
fn plan(job: &Path, state: &Value) -> ApiResult<Value> {
    let raw = bytes(&job.join("plan.json"), RESULTS)?;
    let data = unpack(&raw)?;
    let key = state["spec_id"]
        .as_str()
        .filter(|s| id(s, 64))
        .ok_or_else(|| conflict("Invalid frozen spec ID"))?;
    // spec_id is the final sorted key in schema 1. Its value identifies the rest of the plan.
    let suffix = format!(",\"spec_id\":\"{key}\"}}");
    let without = data
        .strip_suffix(suffix.as_bytes())
        .ok_or_else(|| conflict("Job and plan fingerprints differ"))?;
    let mut sha = Sha256::new();
    sha.update(b"[\"experiment-spec-v1\",");
    sha.update(without);
    sha.update(b"}]");
    if format!("{:x}", sha.finalize()) != key {
        return Err(conflict("Frozen plan fingerprint mismatch"));
    }
    serde_json::from_slice(data).map_err(internal)
}

fn workers(n: u8) -> ApiResult<()> {
    if !(1..=8).contains(&n) {
        return Err(bad("workers must be between 1 and 8"));
    }
    Ok(())
}
fn preset_slug(s: &str) -> bool {
    (1..=40).contains(&s.len()) && s != "default" &&
        (s.as_bytes()[0].is_ascii_lowercase() || s.as_bytes()[0].is_ascii_digit()) &&
        s.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-')
}

fn validate_config(root: Option<&Path>, value: &Value) -> ApiResult<()> {
    let c: Config = serde_json::from_value(value.clone()).map_err(bad)?;
    workers(c.workers)?;
    if c.name.trim().is_empty()
        || c.name.chars().count() > 120
        || c.name.chars().any(char::is_control)
    {
        return Err(bad("Name must have 1–120 printable characters"));
    }
    let g = c.grid;
    let sizes = [
        g.targets.len(),
        g.horizons.len(),
        g.leverage.len(),
        g.costs.len(),
        g.latency_ms.len(),
    ];
    if sizes.contains(&0)
        || sizes
            .iter()
            .try_fold(1usize, |a, b| a.checked_mul(*b))
            .is_none_or(|n| n > 256)
    {
        return Err(bad("The grid must contain 1–256 proposals"));
    }
    if g.targets
        .iter()
        .any(|s| !matches!(s.as_str(), "forward_log" | "first_hit" | "lowpass_change"))
        || g.horizons.iter().any(|h| !(1..=720).contains(h))
        || g.leverage.iter().any(|x| !(0.0 < *x && *x <= 125.0))
        || g.costs.iter().any(|c| {
            !(0.0..10_000.0).contains(&c.fee_bps) || !(0.0..10_000.0).contains(&c.slippage_bps)
        })
        || g.latency_ms.iter().any(|n| !(0..=604_800_000).contains(n))
    {
        return Err(bad("Use a supported target, 1–720 hourly bars, leverage above zero through 125, costs from zero to below 10000 bps, and latency of 0–604800000 ms"));
    }
    // Keyed lookup is independent of today's catalog. For new keyed jobs the
    // existing Python admission path validates the same published fold bounds.
    let selection = match (c.preset_id, c.preset_revision) {
        (None, None) => None,
        (Some(preset), Some(revision)) if preset_slug(&preset) && id(&revision, 64) => Some((preset, revision)),
        _ => return Err(bad("Set both a registered preset ID and its catalog revision")),
    };
    let Some(root) = root else { return Ok(()) };
    let path = if let Some((preset, revision)) = selection {
        let folder = root.join("experiments/presets").join(&preset);
        if !folder.is_dir() {
            return Err(bad("Preset is not registered. Refresh the study catalog."));
        }
        let receipt = document(&folder.join("preset.json"), SMALL)?;
        if receipt["id"] != preset || receipt["revision"] != revision {
            return Err(conflict("Preset revision changed. Refresh the study catalog."));
        }
        folder.join("study.json")
    } else {
        root.join("walkforward/study.json")
    };
    let study = document(&path, SMALL)?;
    let folds = study["folds"]
        .as_array()
        .ok_or_else(|| internal("Missing study folds"))?;
    let first = folds.iter().position(|v| v["start"] == c.fold_start);
    let last = folds.iter().position(|v| v["end"] == c.fold_end);
    if !matches!((first,last), (Some(a),Some(b)) if a<=b) {
        return Err(bad("Choose an ordered range of published fold boundaries"));
    }
    Ok(())
}

fn catalog(root: &Path) -> ApiResult<Value> {
    let ex = document(&root.join("experiments/example.json"), SMALL)?;
    let study = document(&root.join("walkforward/study.json"), SMALL)?;
    let roles = document(&root.join("walkforward/period-roles.json"), SMALL)?;
    let manifest = document(&root.join("walkforward/data/manifest.json"), SMALL)?;
    let profile = document(&root.join("replay/profiles/one.json"), SMALL)?;
    let folds = study["folds"]
        .as_array()
        .filter(|f| !f.is_empty())
        .ok_or_else(|| internal("Missing study folds"))?;
    let mut pins = serde_json::Map::new();
    for (name, path) in ex["inputs"]
        .as_object()
        .ok_or_else(|| internal("Missing input catalog"))?
    {
        let path = path
            .as_str()
            .ok_or_else(|| internal("Invalid input catalog"))?;
        let source = root.join(path);
        let digest = if name == "market" && !source.exists() && source.with_extension("parquet").is_file() {
            let pinned = study["tape_sha256"].as_str().filter(|s| id(s, 64))
                .ok_or_else(|| internal("Missing study market revision"))?;
            if manifest["fixture"]["sha256"] != pinned {
                return Err(conflict("Market revision differs from the source manifest"));
            }
            // Catalog advertises the source revision; admission verifies the full Parquet tape.
            pinned.to_owned()
        } else {
            hash(&bytes(&source, RESULTS)?)
        };
        pins.insert(name.to_owned(), json!(digest));
    }
    let mut presets = Vec::new();
    if let Ok(entries) = std::fs::read_dir(root.join("experiments/presets")) {
        for entry in entries.flatten().take(64) {
            let folder = entry.path();
            let slug = entry.file_name().to_string_lossy().to_string();
            if !preset_slug(&slug) || !entry.file_type().is_ok_and(|t| t.is_dir()) {
                continue;
            }
            let row = || -> ApiResult<Value> {
                let receipt = document(&folder.join("preset.json"), SMALL)?;
                let cfg = document(&folder.join("experiment.json"), SMALL)?;
                let st = document(&folder.join("study.json"), SMALL)?;
                let manifest = document(&folder.join("source_manifest.json"), SMALL)?;
                let roles = document(&folder.join("period_roles.json"), SMALL)?;
                let profile = document(&folder.join("profile.json"), SMALL)?;
                let revision = receipt["revision"].as_str().filter(|s| id(s, 64)).ok_or_else(|| bad("Invalid preset revision"))?;
                if receipt["id"] != slug || receipt["schema_version"] != 1 {
                    return Err(bad("Invalid preset identity"));
                }
                let published = st["folds"].as_array().filter(|f| !f.is_empty()).ok_or_else(|| bad("Missing registered folds"))?;
                Ok(json!({"preset_id":slug,"preset_revision":revision,"name":receipt["name"],"folds":published,
                    "defaults":{"name":cfg["name"],"preset_id":slug,"preset_revision":revision,"fold_start":published[0]["start"],
                        "fold_end":published.last().unwrap()["end"],"grid":cfg["grid"],"workers":3},
                    "provenance":{"instrument":st["instrument"],"period_role":st["period_role"],"source_role":roles["role"],
                        "train_start":st["train_start"],"gap_hours":st["gap_hours"],"fixture":manifest["fixture"],"base_profile":profile,
                        "features":st["features"],"model":st["model"],"target_parameters":st["targets"],"inputs":receipt["pins"]}}))
            };
            if let Ok(item) = row() { presets.push(item); }
        }
    }
    presets.sort_by(|a, b| a["preset_id"].as_str().cmp(&b["preset_id"].as_str()));
    Ok(
        json!({"schema_version":1,"presets":presets,"targets":["forward_log","first_hit","lowpass_change"],"folds":folds,
        "limits":{"workers":8,"max_proposals":256,"max_trials":256*folds.len(),"concurrent_jobs":1,"ledger_bytes":LEDGER},
        "defaults":{"name":ex["name"],"fold_start":folds[0]["start"],"fold_end":folds.last().unwrap()["end"],
            "grid":ex["grid"],"workers":3},
        "provenance":{"instrument":study["instrument"],"period_role":study["period_role"],"source_role":roles["role"],
            "train_start":study["train_start"],"gap_hours":study["gap_hours"],"fixture":manifest["fixture"],"base_profile":profile,
            "features":study["features"],"model":study["model"],"minimum_acceptable_availability":study["minimum_acceptable_availability"],
            "inputs":pins}}),
    )
}

fn status(job: &Path, key: &str) -> ApiResult<Value> {
    let current = || -> ApiResult<Value> {
        let s = document(&job.join("job.json"), SMALL)?;
        if s["job_id"] != key || s["schema_version"] != 1 {
            return Err(conflict("Job status identity mismatch"));
        }
        Ok(s)
    };
    let mut s = current()?;
    if s["state"] == "running" {
        let file = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(job.join("writer.lock"))
            .map_err(internal)?;
        match file.try_lock() {
            Err(fs::TryLockError::WouldBlock) => return Ok(s),
            Err(fs::TryLockError::Error(e)) => return Err(internal(e)),
            Ok(()) => (),
        }
        s = current()?;
        if s["state"] == "running" {
            let a = s["attempt"]
                .as_u64()
                .ok_or_else(|| internal("Missing attempt"))?;
            s["state"] = json!("interrupted");
            s["message"] = json!("The writer exited. Resume from verified checkpoints.");
            match checkpoint(job, a) {
                Ok(rows) => {
                    let rows = rows
                        .as_array()
                        .ok_or_else(|| internal("Invalid checkpoint rows"))?;
                    if let Some(counts) = s["counts"].as_object_mut() {
                        for (name, n) in counts.iter_mut() {
                            *n = json!(if name == "total" {
                                rows.len()
                            } else {
                                rows.iter().filter(|r| r["state"] == *name).count()
                            });
                        }
                    }
                }
                Err(e) => s["checkpoint_error"] = e.1["error"].clone(),
            }
            s["counts"]["interrupted"] = s["counts"]["running"].clone();
            s["counts"]["running"] = json!(0);
        }
    }
    Ok(s)
}

fn list(home: &Path) -> ApiResult<Value> {
    let mut jobs = vec![];
    let dir = home.join("jobs");
    if dir.is_dir() {
        for entry in fs::read_dir(dir).map_err(internal)? {
            let entry = entry.map_err(internal)?;
            let name = entry.file_name().to_string_lossy().to_string();
            if !id(&name, 32) || !entry.path().join("job.json").is_file() {
                continue;
            }
            let s = status(&entry.path(), &name).unwrap_or_else(
                |e| json!({"job_id":name,"state":"unreadable","error":e.1["error"]}),
            );
            jobs.push(compact_status(s));
        }
    }
    jobs.sort_by(|a, b| b["created_at"].as_str().cmp(&a["created_at"].as_str()));
    Ok(json!({"schema_version":1,"jobs":jobs}))
}

fn compact_status(mut state: Value) -> Value {
    if let Some(fields) = state.as_object_mut() {
        fields.remove("metrics");
    }
    state
}

fn result_bytes(job: &Path, state: &Value) -> ApiResult<(Vec<u8>, String)> {
    let phase = state["state"].as_str().unwrap_or("");
    if matches!(phase, "queued" | "running") {
        return Err(conflict(
            "Results are pending until the current attempt stops",
        ));
    }
    if phase == "invalid" && state["spec_id"].is_null() {
        let b = encoded(
            json!({"schema_version":1,"spec_id":null,"state":"invalid","error":state["error"],"proposals":[],"runs":[]}),
        )?;
        let digest = hash(&b);
        return Ok((b, digest));
    }
    let p = plan(job, state)?;
    if matches!(phase, "completed" | "completed_with_errors") {
        if let Some(expected) = state.get("results_parquet_sha256") {
            let physical = bytes(&job.join("results.parquet"), RESULTS)?;
            if expected != &hash(&physical) {
                return Err(conflict("Published Parquet checksum mismatch. Resume to rebuild."));
            }
        }
        let b = bytes(&job.join("results.json"), RESULTS)?;
        let digest = hash(&b);
        if state["results_sha256"] != digest {
            return Err(conflict(
                "Published results checksum mismatch. Resume to rebuild.",
            ));
        }
        return Ok((b, digest));
    }
    if !matches!(phase, "interrupted" | "cancelled" | "failed") {
        return Err(conflict("Unknown experiment state"));
    }
    let mut rows = checkpoint(
        job,
        state["attempt"]
            .as_u64()
            .ok_or_else(|| internal("Missing attempt"))?,
    )?;
    if phase == "interrupted" {
        for row in rows
            .as_array_mut()
            .ok_or_else(|| internal("Invalid checkpoint"))?
        {
            if row["state"] == "running" {
                row["state"] = json!("interrupted");
                row["reason"] = json!("Writer stopped before this run was confirmed");
            }
        }
    }
    let mut proposals = p["proposals"].clone();
    for proposal in proposals
        .as_array_mut()
        .ok_or_else(|| internal("Invalid proposals"))?
    {
        if let Some(obj) = proposal.as_object_mut() {
            obj.remove("state");
        }
    }
    let b = encoded(
        json!({"schema_version":1,"name":p["name"],"spec_id":p["spec_id"],"instrument":p["instrument"],
        "period_role":p["period_role"],"input_revisions":p["pins"],"base_profile":p["base_profile"],"proposals":proposals,"runs":rows}),
    )?;
    let digest = hash(&b);
    Ok((b, digest))
}

// Workers emit one acknowledgement after acquiring the Python writer lock.
// The remaining execution is supervised outside the HTTP request thread.
fn bridge(
    app: &App,
    action: &str,
    ids: &[&str],
    input: &Value,
    limit: usize,
    slot: Option<Slot>,
) -> ApiResult<Vec<u8>> {
    let mut cmd = Command::new(&app.python);
    cmd.arg("-B")
        .arg(app.root.join("experiments/web_bridge.py"))
        .arg(action)
        .arg(&app.research.home)
        .args(ids)
        .current_dir(&app.root)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000);
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| internal(format!("Could not start the research runner: {e}")))?;
    let stdin = child.stdin.take().unwrap();
    let mut stdout = BufReader::new(child.stdout.take().unwrap()).take((limit + 1) as u64);
    let (tx, rx) = mpsc::channel();
    let message = encoded(input.clone())?;
    std::thread::spawn(move || {
        let mut line = Vec::new();
        let sent = {
            let mut pipe = stdin;
            pipe.write_all(&message)
        };
        let result = sent
            .and_then(|_| stdout.read_until(b'\n', &mut line))
            .map(|_| line);
        let _ = tx.send(result);
    });
    let reply = (|| {
        let line = rx
            .recv_timeout(Duration::from_secs(60))
            .map_err(|_| ApiError(504, json!({"error":"Research runner timed out"})))?
            .map_err(internal)?;
        if line.len() > limit {
            return Err(internal("Research runner response exceeds size limit"));
        }
        let value:Value=serde_json::from_slice(&line).map_err(|_|internal("Research runner returned an unreadable response. Check the configured Python interpreter and project files."))?;
        if let Some(err) = value["bridge_error"].as_str() {
            let mut detail = json!({"error":err});
            if action == "decision-evidence" && value["selection"].is_object() {
                detail["selection"] = value["selection"].clone();
                detail["code"] = json!("study_pair_ambiguous");
            }
            if action == "launch-keyed" {
                if let Some(code @ ("study_request_key_conflict" | "study_admission_damaged" | "study_admission_busy"))
                    = value["code"].as_str()
                {
                    detail["code"] = json!(code);
                    if let Some(job) = value["job_id"].as_str().filter(|s| id(s, 32)) {
                        detail["job_id"] = json!(job);
                    }
                }
            }
            return Err(ApiError(
                match value["status"].as_u64() {
                    Some(404) => 404,
                    Some(409) => 409,
                    Some(429) => 429,
                    _ => 400,
                },
                detail,
            ));
        }
        Ok(line)
    })();
    if reply.is_err() {
        let _ = child.kill();
    }
    if reply.is_ok() && (slot.is_some() || matches!(action, "launch-keyed" | "sweep-launch" | "sweep-retry")) {
        std::thread::spawn(move || {
            let _slot = slot;
            let _ = child.wait();
        });
    } else {
        let status = child.wait().map_err(internal)?;
        if reply.is_ok() && !status.success() {
            return Err(internal("Research runner exited unexpectedly"));
        }
    }
    reply
}

pub fn graph_backtests(app: &App, method: &Method, route: &str, input: &Value) -> ApiResult<Vec<u8>> {
    let home = app.backtest_home.to_str().ok_or_else(|| internal("Invalid backtest directory"))?;
    if route == "/api/backtests" && method == &Method::Get {
        let mut runs = Vec::new();
        if app.backtest_home.exists() {
            for entry in fs::read_dir(&app.backtest_home).map_err(internal)? {
                let path = entry.map_err(internal)?.path();
                if let Some(key) = path.file_name().and_then(|n| n.to_str()).and_then(|s| s.strip_prefix("b-")).filter(|s| id(s, 32)) {
                    let raw = bytes(&path.join("summary.json"), SMALL)?;
                    let row: Value = serde_json::from_slice(unpack(&raw)?).map_err(internal)?;
                    if row["id"].as_str() != Some(key) {
                        return Err(conflict("Backtest summary ID mismatch"));
                    }
                    runs.push(row);
                }
            }
        }
        runs.sort_by(|a,b| b["created_at"].as_f64().partial_cmp(&a["created_at"].as_f64())
            .unwrap_or(std::cmp::Ordering::Equal).then_with(|| a["id"].as_str().cmp(&b["id"].as_str())));
        return encoded(json!({"schema_version":1,"runs":runs}));
    }
    if route == "/api/backtests" && method == &Method::Post {
        let _slot = app.backtesting.try_lock().map_err(|_| busy("A graph backtest is running. Retry after it completes."))?;
        if !input.as_object().is_some_and(|o| o.len() == 2 && o.contains_key("graph") && o["settings"].is_object()) {
            return Err(bad("Send a graph and a settings object"));
        }
        let (graph, _) = crate::nodes::prepare(&app.root.join("data/nodes"), &input["graph"])?;
        return bridge(app, "graph-backtest", &[home, &app.port.to_string()], &json!({"graph":graph,"settings":input["settings"]}), RESULTS, None);
    }
    if let Some(key) = route.strip_prefix("/api/backtests/").filter(|s| id(s, 32)) {
        if method == &Method::Get {
            return bridge(app, "read-backtest", &[home, key], &json!({}), RESULTS, None);
        }
    }
    Err(not_found("Unknown backtest or HTTP method"))
}

fn selected_ledger(
    app: &App,
    job: &Path,
    key: &str,
    rid: &str,
    state: &Value,
) -> ApiResult<(Vec<u8>, String)> {
    if !id(rid, 64) {
        return Err(bad("Invalid replay ID"));
    }
    let mut cache = app
        .research
        .retrieval
        .try_lock()
        .map_err(|_| busy("A selected ledger is already being verified"))?;
    let (index, index_digest) = result_bytes(job, state)?;
    if let Some(c) = cache.as_ref() {
        if c.job == key && c.replay == rid && c.index_digest == index_digest {
            return Ok((c.bytes.clone(), c.digest.clone()));
        }
    }
    let index: Value = serde_json::from_slice(&index).map_err(internal)?;
    let row = index["runs"]
        .as_array()
        .and_then(|rows| {
            rows.iter()
                .find(|r| r["state"] == "completed" && r["replay_id"] == rid)
        })
        .ok_or_else(|| not_found("This job has no completed replay with that ID"))?;
    let raw = bridge(app, "ledger", &[key, rid], &json!({}), LEDGER, None)?;
    let ledger: Value = serde_json::from_slice(&raw).map_err(internal)?;
    if ledger["replay_id"] != rid
        || !ledger["ledger"].is_object()
        || !ledger["summary"].is_object()
        || row["ledger_sha256"].as_str().is_none_or(|s| !id(s, 64))
        || ledger["ledger_sha256"] != row["ledger_sha256"]
        || (!row["summary"].is_null() && ledger["summary"] != row["summary"])
    {
        return Err(conflict(
            "Selected ledger differs from its verified research result",
        ));
    }
    let digest = hash(&raw);
    *cache = Some(CachedLedger {
        job: key.to_owned(),
        replay: rid.to_owned(),
        index_digest,
        bytes: raw.clone(),
        digest: digest.clone(),
    });
    Ok((raw, digest))
}

pub fn route(
    app: &App,
    method: &Method,
    path: &str,
    input: &Value,
) -> ApiResult<(Vec<u8>, Option<String>)> {
    let parts: Vec<&str> = path
        .trim_start_matches("/api/research/")
        .split('/')
        .collect();
    let raw = match (method, parts.as_slice()) {
        (&Method::Get, ["catalog"]) => encoded(catalog(&app.root)?)?,
        (&Method::Get, ["jobs"]) => encoded(list(&app.research.home)?)?,
        (&Method::Post, ["validate"]) => {
            let _slot = app
                .research
                .validating
                .try_lock()
                .map_err(|_| busy("An experiment validation is running"))?;
            validate_config(Some(&app.root), input)?;
            bridge(app, "validate", &[], input, RESULTS, None)?
        }
        (&Method::Post, ["jobs"]) => {
            if let Some(key) = input.get("request_key") {
                let key = key.as_str().unwrap_or("");
                if !(1..=64).contains(&key.len()) || !key.as_bytes()[0].is_ascii_alphanumeric()
                    || !key.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'.' | b'-')) {
                    return Err(bad("request_key must be 1–64 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit"));
                }
                let mut config = input.clone();
                config.as_object_mut().unwrap().remove("request_key");
                validate_config(None, &config)?;
                // Repeated keys can read a running or finished job while another worker holds the
                // execution slot. The keyed bridge acquires the same process-wide writer file.
                bridge(app, "launch-keyed", &[], input, SMALL, None)?
            } else {
                validate_config(Some(&app.root), input)?;
                bridge(app, "launch", &[], input, SMALL, Some(app.research.reserve()?))?
            }
        }
        (_, ["jobs", key, tail @ ..]) => {
            if !id(key, 32) {
                return Err(bad("Invalid job ID"));
            }
            let job = app.research.home.join("jobs").join(key);
            let state = status(&job, key)?;
            match (method, tail) {
                (&Method::Get, []) => encoded(compact_status(state))?,
                (&Method::Get, ["manifest"]) => encoded(plan(&job, &state)?)?,
                (&Method::Get, ["config"]) => bridge(app, "config", &[key], input, SMALL, None)?,
                (&Method::Get, ["results"]) => {
                    let (b, d) = result_bytes(&job, &state)?;
                    return Ok((b, Some(d)));
                }
                (&Method::Get, ["ledger", rid]) => {
                    let (b, d) = selected_ledger(app, &job, key, rid, &state)?;
                    return Ok((b, Some(d)));
                }
                (&Method::Get, ["fill-comparison", rid]) => {
                    if !id(rid, 64) {
                        return Err(bad("Invalid replay ID"));
                    }
                    if !matches!(state["state"].as_str(), Some("completed" | "completed_with_errors")) {
                        return Err(conflict("Fill comparison requires a published study."));
                    }
                    let _reader = app.research.evidence_reader.try_lock()
                        .map_err(|_| busy("Another trial is reading evidence. Retry this comparison."))?;
                    let (raw, digest) = result_bytes(&job, &state)?;
                    let index: Value = serde_json::from_slice(&raw).map_err(internal)?;
                    let row = index["runs"].as_array().and_then(|rows| rows.iter()
                        .find(|r| r["state"] == "completed" && r["replay_id"] == *rid))
                        .ok_or_else(|| not_found("This study has no completed trial with that replay ID"))?;
                    let page = bridge(app, "fill-comparison", &[key, rid],
                        &json!({"expected_results_sha256":digest}), LEDGER, None)?;
                    let data: Value = serde_json::from_slice(&page).map_err(internal)?;
                    if data["trial_id"] != row["trial_id"] || data["replay_id"] != *rid
                        || data["ledger_sha256"] != row["ledger_sha256"] || data["results_sha256"] != digest {
                        return Err(conflict("Fill comparison differs from the published trial"));
                    }
                    let digest = hash(&page);
                    return Ok((page, Some(digest)));
                }
                (&Method::Post, ["decision-evidence"]) => {
                    if !matches!(state["state"].as_str(), Some("completed" | "completed_with_errors")) {
                        return Err(conflict("Decision evidence requires a completed study. Check study_status."));
                    }
                    if !input.is_object() || encoded(input.clone())?.len() > 4096 {
                        return Err(bad("Send a compact decision query with proposal or trial IDs and optional page filters."));
                    }
                    let _reader = app.research.evidence_reader.try_lock()
                        .map_err(|_| busy("Another decision comparison is reading evidence. Retry this read."))?;
                    // The reader verifies the exact index and artifact bytes. Pin its view to this
                    // published attempt even when the caller did not supply a continuation digest.
                    let mut query = input.clone();
                    if !query.as_object().unwrap().contains_key("expected_results_sha256") {
                        query["expected_results_sha256"] = state["results_sha256"].clone();
                    }
                    let page = bridge(app, "decision-evidence", &[key], &query, SMALL, None)?;
                    let digest = hash(&page);
                    return Ok((page, Some(digest)));
                }
                (&Method::Post, ["cancel"]) => {
                    if input != &json!({}) {
                        return Err(bad("Cancel accepts an empty object"));
                    }
                    bridge(app, "cancel", &[key], input, SMALL, None)?
                }
                (&Method::Post, ["resume"]) => {
                    let settings: Workers = serde_json::from_value(input.clone()).map_err(bad)?;
                    workers(settings.workers)?;
                    if state["state"] == "running" {
                        return Err(conflict("This job already has an active writer"));
                    }
                    bridge(
                        app,
                        "resume",
                        &[key],
                        input,
                        SMALL,
                        Some(app.research.reserve()?),
                    )?
                }
                _ => return Err(not_found("Unknown research route or method")),
            }
        }
        _ => return Err(not_found("Unknown research route or method")),
    };
    let digest = if method == &Method::Get && matches!(parts.as_slice(), ["jobs"] | ["jobs", _]) {
        Some(hash(&raw))
    } else {
        None
    };
    Ok((raw, digest))
}
