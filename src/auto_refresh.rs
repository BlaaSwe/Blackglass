use crate::{bad, dataset_info, internal, market, now, refresh_selected_market, store, ApiError, ApiResult, App};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fs::{self, File, OpenOptions};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

const MAX_SELECTIONS: usize = 32;

#[derive(Clone, Debug, Serialize, Deserialize)]
struct Entry {
    selection_id: String,
    dataset_id: String,
    previous_id: Option<String>,
    feed: String,
    step: u64,
    next_at: u64,
    last_checked: Option<u64>,
    latest_closed: Option<u64>,
    state: String,
    message: String,
}

impl Entry {
    fn new(id: &str, feed: String, step: u64) -> Self {
        Self {
            selection_id: id.into(), dataset_id: id.into(), previous_id: None, feed, step,
            next_at: 0, last_checked: None, latest_closed: None, state: "waiting".into(),
            message: "Waiting for the first check.".into(),
        }
    }

    fn matches(&self, id: &str) -> bool {
        self.dataset_id == id || self.selection_id == id || self.previous_id.as_deref() == Some(id)
    }
}

pub struct AutoRefresh {
    path: PathBuf,
    _lock: Option<File>,
    error: Option<String>,
    entries: Mutex<Vec<Entry>>,
}

impl AutoRefresh {
    pub fn new(data: &Path) -> Self {
        let path = data.join("market-auto-refresh.json");
        let open = || -> Result<(File, Vec<Entry>), String> {
            let lock = OpenOptions::new().create(true).truncate(false).write(true)
                .open(data.join(".market-auto-refresh.lock")).map_err(|e| e.to_string())?;
            lock.try_lock().map_err(|_| "Another server is managing this workspace's automatic refresh.".to_owned())?;
            let file = match fs::symlink_metadata(&path) {
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok((lock, Vec::new())),
                other => other.map_err(|e| e.to_string())?,
            };
            if !file.file_type().is_file() || file.len() > 262_144 {
                return Err("The automatic refresh settings file is invalid.".into());
            }
            let entries: Vec<Entry> = serde_json::from_slice(&fs::read(&path).map_err(|e| e.to_string())?)
                .map_err(|_| "The automatic refresh settings could not be read.".to_owned())?;
            if entries.len() > MAX_SELECTIONS || entries.iter().any(|e| {
                !valid_market_id(&e.dataset_id) || !valid_market_id(&e.selection_id) ||
                    !matches!(e.step, 300 | 3600)
            }) {
                return Err("The automatic refresh selections are invalid.".into());
            }
            Ok((lock, entries))
        };
        let (lock, entries, error) = match open() {
            Ok((lock, entries)) => (Some(lock), entries, None),
            Err(error) => (None, Vec::new(), Some(error)),
        };
        Self { path, _lock: lock, error, entries: Mutex::new(entries) }
    }

    pub fn view(&self) -> ApiResult<Value> {
        let entries = self.entries.lock().map_err(internal)?;
        Ok(json!({"available":self.error.is_none(),"entries":*entries,"error":self.error}))
    }

    fn save(&self, entries: &mut Vec<Entry>, next: Vec<Entry>) -> ApiResult<()> {
        let tmp = self.path.with_file_name(format!(".market-auto-refresh-{}.tmp", store::token()));
        store::write(&tmp, &json!(next))?;
        if let Err(e) = fs::rename(&tmp, &self.path) {
            let _ = fs::remove_file(tmp);
            return Err(internal(e));
        }
        *entries = next;
        Ok(())
    }

    pub fn select(&self, app: &App, request: &Value) -> ApiResult<Value> {
        if let Some(error) = &self.error {
            return Err(ApiError(409, json!({"error":error})));
        }
        if request.as_object().is_none_or(|o| o.len() != 2) {
            return Err(bad("Provide dataset_id and enabled."));
        }
        let id = request["dataset_id"].as_str().filter(|id| valid_market_id(id))
            .ok_or_else(|| bad("Choose an installed market ID."))?;
        let enabled = request["enabled"].as_bool().ok_or_else(|| bad("Set enabled to true or false."))?;
        let profile = if enabled {
            let meta = dataset_info(app, id)?;
            let step = meta["step"].as_u64().filter(|s| matches!(s, 300 | 3600))
                .ok_or_else(|| bad("This market has an unsupported timeframe."))?;
            let feed = if id == market::DEFAULT_ID && meta["venue"] == "BINANCE" {
                "active-btc-spot".to_owned()
            } else if meta["refresh_kind"] == "binance_spot"
                || meta["venue"] == "Binance" && meta["archives"].as_array().is_some_and(|a| !a.is_empty())
            {
                format!("binance:{}:{}:{step}",meta["base_currency"],meta["quote_currency"])
            } else {
                return Err(bad("This tape has no automatic refresh source."));
            };
            Some((feed, step))
        } else {
            None
        };
        {
            let mut entries = self.entries.lock().map_err(internal)?;
            let mut next = entries.clone();
            if let Some((feed, step)) = profile {
                if let Some(entry) = next.iter_mut().find(|e| e.feed == feed) {
                    if !entry.matches(id) {
                        let previous = entry.dataset_id.clone();
                        let selection_id = entry.selection_id.clone();
                        *entry = Entry::new(id, feed, step);
                        entry.selection_id = selection_id;
                        entry.previous_id = Some(previous);
                    }
                } else {
                    if next.len() == MAX_SELECTIONS {
                        return Err(bad(format!("Select up to {MAX_SELECTIONS} markets for automatic refresh.")));
                    }
                    next.push(Entry::new(id, feed, step));
                }
            } else {
                next.retain(|entry| !entry.matches(id));
            }
            self.save(&mut entries, next)?;
        }
        self.view()
    }

    pub fn current_id(&self, id: &str) -> ApiResult<String> {
        let entries = self.entries.lock().map_err(internal)?;
        Ok(entries.iter().find(|entry| entry.matches(id)).map(|entry| entry.dataset_id.as_str())
            .unwrap_or(id).to_owned())
    }

    pub fn claim(&self, id: &str) -> ApiResult<bool> {
        let mut entries = self.entries.lock().map_err(internal)?;
        let Some(entry) = entries.iter_mut().find(|e| e.dataset_id == id && e.next_at <= now()) else {
            return Ok(false);
        };
        entry.state = "checking".into();
        entry.message = "Checking the latest closed candle…".into();
        Ok(true)
    }

    pub fn record(&self, id: &str, outcome: &ApiResult<Value>) -> ApiResult<()> {
        let mut entries = self.entries.lock().map_err(internal)?;
        let mut next = entries.clone();
        let Some(entry) = next.iter_mut().find(|e| e.dataset_id == id) else {
            return Ok(());
        };
        let checked = now();
        entry.last_checked = Some(checked);
        match outcome {
            Ok(result) => {
                if let Some(current) = result["dataset"]["id"].as_str().filter(|id| valid_market_id(id) && *id != entry.dataset_id) {
                    entry.previous_id = Some(std::mem::replace(&mut entry.dataset_id, current.to_owned()));
                }
                let info = result.get("refresh").unwrap_or(result);
                let added = info["added"].as_u64().unwrap_or(0);
                let remaining = info["remaining"].as_u64().unwrap_or(0);
                entry.latest_closed = info["latest_closed"].as_u64().or_else(|| info["last"].as_u64());
                let tail_missing = entry.latest_closed.zip(result["dataset"]["end"].as_u64())
                    .is_some_and(|(closed, end)| closed > end);
                entry.next_at = if tail_missing || info["more_available"] == true && added > 0 {
                    checked + 45
                } else {
                    (checked / entry.step + 1) * entry.step + 5
                };
                (entry.state, entry.message) = if remaining > 0 {
                    ("pending".into(), format!("Added {added} candles. {remaining} closed candles still missing."))
                } else if added > 0 {
                    ("ready".into(), format!("Added {added} closed candles."))
                } else {
                    ("ready".into(), "Up to date.".into())
                };
            }
            Err(error) => {
                entry.state = "error".into();
                entry.message = error.1["error"].as_str().unwrap_or("Refresh failed.").chars().take(500).collect();
                entry.next_at = checked + entry.step.min(300);
            }
        }
        if let Err(error) = self.save(&mut entries, next) {
            // Avoid repeating a successful network operation while settings storage is unavailable.
            if let Some(entry) = entries.iter_mut().find(|e| e.dataset_id == id) {
                entry.state = "error".into();
                entry.message = "Could not save refresh settings. Check the workspace storage.".into();
                entry.next_at = checked + 300;
            }
            return Err(error);
        }
        Ok(())
    }

    fn due(&self) -> Option<String> {
        self.entries.lock().ok()?.iter().filter(|e| e.next_at <= now())
            .min_by_key(|e| e.next_at).map(|e| e.dataset_id.clone())
    }
}

fn valid_market_id(id: &str) -> bool {
    (1..=48).contains(&id.len()) && id.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-' || c == b'_')
}

pub fn start(app: &Arc<App>) {
    if app.auto_refresh.error.is_some() {
        return;
    }
    let app = Arc::downgrade(app);
    std::thread::spawn(move || {
        while let Some(app) = app.upgrade() {
            if let Some(id) = app.auto_refresh.due() {
                let _ = refresh_selected_market(&app, &id, true);
            }
            drop(app);
            std::thread::sleep(Duration::from_secs(2));
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn remembers_selection_and_successors_across_restart() {
        let data = std::env::temp_dir().join(format!("blackglass-refresh-{}", store::token()));
        fs::create_dir(&data).unwrap();
        {
            let refresh = AutoRefresh::new(&data);
            assert_eq!(refresh.view().unwrap()["available"], true);
            assert_eq!(AutoRefresh::new(&data).view().unwrap()["available"], false);
            {
                let mut entries = refresh.entries.lock().unwrap();
                refresh.save(&mut entries, vec![Entry::new("eth-usdt-5m", "eth-usdt:300".into(), 300)]).unwrap();
            }
            assert!(refresh.claim("eth-usdt-5m").unwrap());
            assert_eq!(refresh.view().unwrap()["entries"][0]["state"], "checking");
            let result = Ok(json!({"dataset":{"id":"eth-usdt-5m-new"},"added":2,"remaining":3,
                "more_available":true,"latest_closed":1700000100}));
            refresh.record("eth-usdt-5m", &result).unwrap();
            assert_eq!(refresh.current_id("eth-usdt-5m").unwrap(), "eth-usdt-5m-new");
            assert!(refresh.due().is_none());
            assert_eq!(refresh.view().unwrap()["entries"][0]["state"], "pending");
        }
        {
            let refresh = AutoRefresh::new(&data);
            let view = refresh.view().unwrap();
            let entry = &view["entries"][0];
            assert_eq!(entry["selection_id"], "eth-usdt-5m");
            assert_eq!(entry["dataset_id"], "eth-usdt-5m-new");
            assert_eq!(entry["previous_id"], "eth-usdt-5m");
            assert_eq!(entry["latest_closed"], 1700000100_u64);
        }
        fs::remove_dir_all(data).unwrap();
    }
}
