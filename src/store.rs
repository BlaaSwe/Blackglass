use crate::{bad, internal, not_found, now, ApiError, ApiResult};
use serde_json::{json, Value};
use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

static SERIAL: AtomicU64 = AtomicU64::new(1);

pub(crate) fn token() -> String {
    let micros = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_micros();
    format!(
        "{micros:020}-{:x}-{:x}",
        std::process::id(),
        SERIAL.fetch_add(1, Ordering::Relaxed)
    )
}

pub fn id(input: &str) -> ApiResult<&str> {
    if input.is_empty()
        || input.len() > 96
        || !input
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_')
    {
        return Err(bad(
            "Use a 1–96 character ID containing only letters, numbers, underscores or dashes",
        ));
    }
    // Prefix storage directories to avoid Windows device filenames such as CON.
    Ok(input)
}

pub(crate) fn read(path: &Path) -> ApiResult<Value> {
    let file = fs::File::open(path).map_err(|e| {
        if e.kind() == io::ErrorKind::NotFound {
            not_found("Record not found")
        } else {
            internal(e)
        }
    })?;
    serde_json::from_reader(io::BufReader::new(file)).map_err(internal)
}

pub(crate) fn write(path: &Path, value: &Value) -> ApiResult<()> {
    let file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(path)
        .map_err(internal)?;
    let mut buffer = io::BufWriter::new(file);
    serde_json::to_writer(&mut buffer, value).map_err(internal)?;
    buffer.flush().map_err(internal)?;
    buffer.get_ref().sync_all().map_err(internal)
}

pub(crate) fn dirs(root: &Path, prefix: &str) -> ApiResult<Vec<(String, PathBuf)>> {
    let mut items = Vec::new();
    for entry in fs::read_dir(root).map_err(internal)? {
        let entry = entry.map_err(internal)?;
        let name = entry.file_name();
        if let Some(key) = name.to_str().and_then(|s| s.strip_prefix(prefix)) {
            if entry.file_type().map_err(internal)?.is_dir() && id(key).is_ok() {
                items.push((key.to_owned(), entry.path()));
            }
        }
    }
    Ok(items)
}

pub(crate) fn latest(dir: &Path) -> ApiResult<u64> {
    let files = match fs::read_dir(dir) {
        Ok(v) => v,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(0),
        Err(e) => return Err(internal(e)),
    };
    let mut revision = 0;
    for entry in files {
        let entry = entry.map_err(internal)?;
        if let Some(n) = entry
            .file_name()
            .to_str()
            .and_then(|s| s.strip_suffix(".json"))
            .and_then(|s| s.parse::<u64>().ok())
        {
            revision = revision.max(n);
        }
    }
    Ok(revision)
}

fn conflict(revision: u64) -> ApiError {
    ApiError(
        409,
        json!({"error":"Record was changed since it was loaded", "revision":revision}),
    )
}

pub fn experiment(root: &Path, key: &str) -> ApiResult<Value> {
    let dir = root.join(format!("e-{}", id(key)?));
    let rev = latest(&dir)?;
    if rev == 0 {
        return Err(not_found("Experiment not found"));
    }
    read(&dir.join(format!("{rev}.json")))
}

pub fn experiments(root: &Path) -> ApiResult<Value> {
    let mut items = Vec::new();
    for (key, dir) in dirs(root, "e-")? {
        let rev = latest(&dir)?;
        if rev == 0 {
            continue;
        }
        let mut item = read(&dir.join(format!("{rev}.json")))?;
        if let Some(dataset) = item["graph"].get("dataset_id").cloned() {
            item["dataset_id"] = dataset;
        }
        item.as_object_mut()
            .ok_or_else(|| internal("Invalid saved experiment"))?
            .remove("graph");
        item["id"] = json!(key);
        items.push(item);
    }
    items.sort_by_key(|v| std::cmp::Reverse(v["updated_at"].as_u64().unwrap_or(0)));
    Ok(json!({"experiments":items}))
}

pub fn save(root: &Path, key: &str, expected: u64, graph: &Value, hash: &str) -> ApiResult<Value> {
    let dir = root.join(format!("e-{}", id(key)?));
    append_revision(&dir, expected, |next| {
        json!({"id":key,"name":graph["name"],"revision":next,"updated_at":now(),
                        "graph_hash":hash,"graph":graph})
    })
}

pub(crate) fn append_revision(
    dir: &Path,
    expected: u64,
    make_record: impl FnOnce(u64) -> Value,
) -> ApiResult<Value> {
    fs::create_dir_all(dir).map_err(internal)?;
    let current = latest(dir)?;
    if current != expected {
        return Err(conflict(current));
    }
    let next = current
        .checked_add(1)
        .ok_or_else(|| internal("Revision limit reached"))?;
    let record = make_record(next);
    let tmp = dir.join(format!(".pending-{}", token()));
    let dest = dir.join(format!("{next}.json"));
    let result = write(&tmp, &record).and_then(|_| {
        // A no-replace hard link publishes a fully written immutable revision atomically,
        // including races with another local server serving the same project.
        fs::hard_link(&tmp, &dest).map_err(|e| {
            if e.kind() == io::ErrorKind::AlreadyExists {
                conflict(next)
            } else {
                internal(e)
            }
        })
    });
    let _ = fs::remove_file(tmp);
    result.map(|_| record)
}

pub fn save_run(root: &Path, mut record: Value, dataset: &crate::market::Dataset) -> ApiResult<Value> {
    let key = token();
    record["id"] = json!(key);
    let tmp = root.join(format!(".pending-{key}"));
    fs::create_dir(&tmp).map_err(internal)?;
    let metadata = json!({"id":key,"name":record["graph"]["name"],"created_at":record["created_at"],
        "graph_hash":record["graph_hash"],"dataset_revision":record["dataset_revision"],
        "elapsed_ms":record["elapsed_ms"],"window":record["window"],"row_count":record["rows"].as_array().map(Vec::len)});
    let result = crate::recordings::publish(&tmp,root.parent().ok_or_else(||internal("Invalid run root"))?, &record, dataset)
        .and_then(|_| write(&tmp.join("metadata.json"), &metadata))
        .and_then(|_| fs::rename(&tmp, root.join(format!("r-{key}"))).map_err(internal));
    if result.is_err() {
        for file in ["manifest.json", "signals.parquet"] { let _ = fs::remove_file(tmp.join("parquet").join(file)); }
        let _ = fs::remove_dir(tmp.join("parquet"));
        let _ = fs::remove_file(tmp.join("metadata.json"));
        let _ = fs::remove_dir(&tmp);
    }
    result.map(|_| record)
}

pub fn runs(root: &Path) -> ApiResult<Value> {
    let mut items = dirs(root, "r-")?;
    items.sort_by(|a, b| b.0.cmp(&a.0));
    let metadata: ApiResult<Vec<_>> = items
        .iter()
        .map(|(_, dir)| read(&dir.join("metadata.json")))
        .collect();
    Ok(json!({"runs":metadata?}))
}

pub fn run(root: &Path, key: &str) -> ApiResult<Value> {
    crate::recordings::read(root, key, false, None)
}

/// Return just what a sweep or an agent summary consumes. The stored run is complete.
pub fn run_summary(record: &Value) -> ApiResult<Value> {
    let rows = record["rows"]
        .as_array()
        .ok_or_else(|| internal("Missing recorded candles"))?
        .len();
    let outputs = record["outputs"]
        .as_array()
        .ok_or_else(|| internal("Missing recorded outputs"))?;
    let mut summaries = Vec::with_capacity(outputs.len());
    for (index, output) in outputs.iter().enumerate() {
        let unit = record["graph"]["outputs"][index]
            .get("unit")
            .cloned()
            .unwrap_or(json!(""));
        let normalized = unit.as_str().unwrap_or("").trim().to_ascii_lowercase();
        let labels = output["labels"]
            .as_array()
            .ok_or_else(|| internal("Missing recorded labels"))?;
        let changes = labels
            .windows(2)
            .filter(|pair| !pair[0].is_null() && !pair[1].is_null() && pair[0] != pair[1])
            .count();
        let counts = &output["stats"];
        let (kind, stats) = match normalized.as_str() {
            "price" | "usdt" => (
                "price",
                json!({"valid":counts["valid"],"missing":counts["missing"],"mean":counts["mean"]}),
            ),
            "binary" => {
                let scores = output["scores"]
                    .as_array()
                    .ok_or_else(|| internal("Missing binary scores"))?;
                let (mut keep, mut reject) = (0, 0);
                for score in scores {
                    if let Some(value) = score.as_f64() {
                        if value == 1.0 {
                            keep += 1;
                        } else if value == 0.0 {
                            reject += 1;
                        }
                    }
                }
                (
                    "binary",
                    json!({"keep":keep,"reject":reject,"missing_or_inactive":scores.len()-keep-reject}),
                )
            }
            _ => ("directional", counts.clone()),
        };
        let mut item = json!({"name":output["name"],"node":output["node"],"band":output["band"],
            "lookahead":output["lookahead"],"index":index,"unit":unit,"kind":kind,"stats":stats,"changes":changes});
        // The studio's sweep table reports thresholded classes even on binary output bands.
        if kind == "binary" {
            item["class_counts"] = counts.clone();
        }
        summaries.push(item);
    }
    let mut summary = json!({"id":record["id"],"created_at":record["created_at"],"graph_hash":record["graph_hash"],
        "dataset_revision":record["dataset_revision"],"elapsed_ms":record["elapsed_ms"],"window":record["window"],
        "name":record["graph"]["name"],"rows":rows,"outputs":summaries});
    if let Some(dataset) = record.get("dataset") {
        summary["dataset"] = dataset.clone();
    }
    Ok(summary)
}
