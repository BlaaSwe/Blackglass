use super::{bridge, bytes, conflict, encoded, hash, id, unpack, RESULTS, SMALL};
use crate::{bad, busy, internal, not_found, ApiResult, App};
use serde_json::{json, Value};
use std::{fs, path::Path};
use tiny_http::Method;

fn checked(path: &Path) -> ApiResult<Value> {
    serde_json::from_slice(unpack(&bytes(path, SMALL)?)?).map_err(internal)
}

fn status(dir: &Path, key: &str) -> ApiResult<Value> {
    let read = || -> ApiResult<Value> {
        let s = checked(&dir.join("state.json"))?;
        if s["id"] != key || !s["plan_id"].as_str().is_some_and(|p| id(p,64) && p.starts_with(key)) {
            return Err(conflict("Sweep status identity mismatch"));
        }
        Ok(s)
    };
    let mut row = read()?;
    if row["state"] == "running" {
        let file = fs::OpenOptions::new().read(true).write(true).open(dir.join("writer.lock")).map_err(internal)?;
        match file.try_lock() {
            Ok(()) => {
                row = read()?;
                if row["state"] == "running" {
                    row["state"] = json!("interrupted");
                    row["error"] = json!("The previous worker stopped. Retry the frozen plan to start a new recorded attempt.");
                }
            }
            Err(fs::TryLockError::WouldBlock) => {
                if let Some(attempt) = row["attempt"].as_u64() {
                    row["cancel_requested"] = json!(dir.join(format!("attempt-{attempt}/cancel.json")).is_file());
                }
            }
            Err(fs::TryLockError::Error(e)) => return Err(internal(e)),
        }
    }
    Ok(row)
}

pub fn route(app: &App, method: &Method, route: &str, input: &Value) -> ApiResult<(Vec<u8>, Option<String>)> {
    let base = app.backtest_home.join("sweeps");
    let home = app.backtest_home.to_str().ok_or_else(|| internal("Invalid sweep home"))?;
    let port = app.port.to_string();
    let suffix = route.strip_prefix("/api/backtest-sweeps").ok_or_else(|| not_found("Unknown sweep endpoint"))?;
    let tail: Vec<&str> = suffix.split('/').skip(1).collect();
    let result = match (method, tail.as_slice()) {
        (&Method::Get, []) => {
            let mut rows = vec![];
            if base.is_dir() {
                for entry in fs::read_dir(&base).map_err(internal)? {
                    let entry = entry.map_err(internal)?;
                    if let Some(key) = entry.file_name().to_str().filter(|s| id(s,32)) {
                        rows.push(status(&entry.path(),key)?);
                    }
                }
            }
            rows.sort_by(|a,b| b["created_at"].as_f64().partial_cmp(&a["created_at"].as_f64()).unwrap_or(std::cmp::Ordering::Equal));
            encoded(json!({"schema_version":1,"runs":rows}))?
        }
        (&Method::Post, [] | ["plan"]) => {
            let _slot = app.backtesting.try_lock().map_err(|_| busy("Another backtest request is being prepared. Retry shortly."))?;
            let review = !tail.is_empty();
            if !input.as_object().is_some_and(|o| o.len() == if review {3} else {4})
                || !input["graph"].is_object() || !input["settings"].is_object() || !input["spec"].is_object()
                || (!review && !input["plan_id"].as_str().is_some_and(|s| id(s,64))) {
                return Err(bad("Send graph, settings and spec. Launch also requires the reviewed plan_id."));
            }
            let mut input = input.clone();
            input["graph"] = crate::nodes::prepare(&app.root.join("data/nodes"), &input["graph"])?.0;
            bridge(app,if review {"sweep-plan"} else {"sweep-launch"},&[home,&port],&input,RESULTS,None)?
        }
        (&Method::Get, [key]) if id(key,32) => encoded(status(&base.join(key),key)?)?,
        (&Method::Get, [key,"audit"]) if id(key,32) => bridge(app,"sweep-audit",&[home,key],input,RESULTS,None)?,
        (&Method::Get, [key,"plan"]) if id(key,32) => {
            let raw = bytes(&base.join(key).join("plan.json"), RESULTS)?;
            let body = unpack(&raw)?;
            let plan: Value = serde_json::from_slice(body).map_err(internal)?;
            if plan["plan_id"] != status(&base.join(key),key)?["plan_id"] {
                return Err(conflict("Registered plan does not match the requested sweep"));
            }
            body.to_vec()
        }
        (&Method::Get, [key,"report"]) if id(key,32) => {
            let state = status(&base.join(key),key)?;
            if state["state"] != "completed" { return Err(conflict("This sweep has no completed report")); }
            let data = bridge(app,"sweep-report",&[home,key],input,RESULTS,None)?;
            let sha = hash(&data);
            if state["report_sha256"] != sha { return Err(conflict("Report checksum mismatch")); }
            return Ok((data,Some(sha)));
        }
        (&Method::Post, [key,"trials",trial,"backtest"]) if id(key,32) && id(trial,64) => {
            if input != &json!({}) {return Err(bad("Send an empty object to open a verified trial chart"));}
            let _slot = app.backtesting.try_lock().map_err(|_| busy("A graph backtest is running"))?;
            bridge(app,"sweep-chart",&[home,&port,key,trial],input,SMALL,None)?
        }
        (&Method::Post, [key, action @ ("cancel" | "retry")]) if id(key,32) => {
            if input != &json!({}) {return Err(bad("Send an empty object for a sweep control"));}
            if *action == "retry" {
                let _slot = app.backtesting.try_lock().map_err(|_| busy("A backtest request is being prepared"))?;
                bridge(app,"sweep-retry",&[home,&port,key],input,SMALL,None)?
            } else {
                bridge(app,"sweep-cancel",&[home,key],input,SMALL,None)?
            }
        }
        _ => return Err(not_found("Unknown sweep or HTTP method")),
    };
    Ok((result,None))
}
