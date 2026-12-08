use crate::{bad, engine, formula, internal, not_found, store, ApiError, ApiResult};
use serde_json::{json, Map, Value};
use std::collections::{BTreeSet, HashMap};
use std::path::Path;

fn slug(key: &str) -> ApiResult<&str> {
    if key.len() > 48
        || !key.as_bytes().first().is_some_and(u8::is_ascii_lowercase)
        || !key
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-' || b == b'_')
    {
        return Err(bad("Node IDs start with a lowercase ASCII letter and contain up to 48 lowercase letters, digits, underscores or dashes"));
    }
    Ok(key)
}

fn version(text: &str) -> ApiResult<u64> {
    text.parse::<u64>()
        .ok()
        .filter(|v| *v > 0 && v.to_string() == text)
        .ok_or_else(|| bad("Use a positive revision number"))
}

fn parse_op(op: &str) -> ApiResult<(&str, u64)> {
    let (key, rev) = op
        .strip_prefix("user.")
        .and_then(|s| s.rsplit_once(".v"))
        .ok_or_else(|| bad("Custom operators use user.<id>.v<revision>"))?;
    Ok((slug(key)?, version(rev)?))
}

pub fn get(root: &Path, path: &str) -> ApiResult<Value> {
    let (key, rev) = match path.split_once('/') {
        Some((key, rev)) => (slug(key)?, Some(version(rev)?)),
        None => (slug(path)?, None),
    };
    let dir = root.join(format!("n-{key}"));
    let revision = match rev {
        Some(n) => n,
        None => store::latest(&dir)?,
    };
    if revision == 0 {
        return Err(not_found("Custom node not found"));
    }
    store::read(&dir.join(format!("{revision}.json")))
}

pub fn save(root: &Path, key: &str, body: &Value) -> ApiResult<Value> {
    let key = slug(key)?;
    if matches!(key, "language" | "test") {
        return Err(bad("Choose a different node ID; this name is reserved"));
    }
    let expected = body["expected_revision"]
        .as_u64()
        .ok_or_else(|| bad("Supply expected_revision (0 to create)"))?;
    let definition = &body["definition"];
    formula::validate_definition(definition).map_err(bad)?;
    store::append_revision(
        &root.join(format!("n-{key}")),
        expected,
        |n| json!({"id":key,"revision":n,"op":format!("user.{key}.v{n}"),"definition":definition}),
    )
}

pub fn list(root: &Path, catalog: bool) -> ApiResult<Value> {
    let mut result = if catalog {
        engine::catalog()
            .as_array()
            .cloned()
            .ok_or_else(|| internal("Invalid built-in catalog"))?
    } else {
        Vec::new()
    };
    let mut dirs = store::dirs(root, "n-")?;
    dirs.sort_by(|a, b| a.0.cmp(&b.0));
    for (_, dir) in dirs {
        let last = store::latest(&dir)?;
        if last == 0 {
            continue;
        }
        if !catalog {
            result.push(store::read(&dir.join(format!("{last}.json")))?);
            continue;
        }
        for revision in 1..=last {
            let record = store::read(&dir.join(format!("{revision}.json")))?;
            let def = &record["definition"];
            let params: Vec<_> = def["params"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|p| {
                    let mut param = p.clone();
                    if param.get("label").is_none() {
                        param["label"] = p["key"].clone();
                    }
                    param
                })
                .collect();
            result.push(json!({"op":record["op"],"name":def["name"],"description":def["description"].as_str().unwrap_or(""),
                "group":"Custom","inputs":def["inputs"],"params":params,"unit":def["unit"].as_str().unwrap_or(""),
                "band":def["band"].as_f64().unwrap_or(0.),"id":record["id"],"revision":revision,"custom":true,"latest":revision==last,
                "definition":def}));
        }
    }
    Ok(if catalog {
        Value::Array(result)
    } else {
        json!({"nodes":result})
    })
}

// Browser JSON encoders write 1 for 1.0. Preserve the stored revision across that round trip.
fn same_json(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) => match (x.as_i128(), y.as_i128()) {
            (Some(i), Some(j)) => i == j,
            (Some(i), None) => y
                .as_f64()
                .is_some_and(|v| v.fract() == 0. && v as i128 == i),
            (None, Some(j)) => x
                .as_f64()
                .is_some_and(|v| v.fract() == 0. && v as i128 == j),
            _ => x == y,
        },
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len()
                && x.iter()
                    .all(|(k, v)| y.get(k).is_some_and(|w| same_json(v, w)))
        }
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y).all(|(v, w)| same_json(v, w))
        }
        _ => a == b,
    }
}

// Keep the portable graph (including UI layout) and its executable graph separate so hashes and exports stay reproducible.
pub fn prepare(root: &Path, graph: &Value) -> ApiResult<(Value, Value)> {
    let mut embedded = match graph.get("custom_nodes") {
        None => Map::new(),
        Some(v) => v
            .as_object()
            .cloned()
            .ok_or_else(|| bad("custom_nodes must map versioned operator keys to definitions"))?,
    };
    let operators: BTreeSet<_> = graph["nodes"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|n| n["op"].as_str())
        .filter(|op| op.starts_with("user."))
        .chain(embedded.keys().map(String::as_str))
        .map(str::to_owned)
        .collect();
    if operators.is_empty() {
        return Ok((graph.clone(), graph.clone()));
    }
    if operators.len() > 96 {
        return Err(bad("A graph may pin up to 96 custom operators"));
    }
    let mut definitions = HashMap::new();
    for op in operators {
        let (key, rev) = parse_op(&op)?;
        let local = match store::read(&root.join(format!("n-{key}/{rev}.json"))) {
            Ok(rec) => Some(rec["definition"].clone()),
            Err(ApiError(404, _)) => None,
            Err(e) => return Err(e),
        };
        let def = match (embedded.get(&op),local) {
            (Some(portable),Some(local)) if !same_json(portable,&local) => {
                return Err(ApiError(409,json!({"error":format!("Embedded definition for {op} conflicts with its local immutable revision"),"op":op})));
            }
            (_,Some(local)) => local,
            (Some(portable),None) => portable.clone(),
            (None,None) => return Err(bad(format!("Missing definition for {op}; include it in graph.custom_nodes or install that revision"))),
        };
        formula::validate_definition(&def).map_err(bad)?;
        embedded.insert(op.clone(), def.clone());
        definitions.insert(op, def);
    }
    let mut pinned = graph.clone();
    pinned["custom_nodes"] = Value::Object(embedded);
    if serde_json::to_vec(&pinned).map_err(internal)?.len() > 240 * 1024 {
        return Err(bad(
            "The graph including pinned custom nodes exceeds 240 KiB",
        ));
    }
    let executable = formula::expand(&pinned, &definitions).map_err(bad)?;
    Ok((pinned, executable))
}

pub fn test_request(input: &Value) -> ApiResult<Value> {
    let def = &input["definition"];
    formula::validate_definition(def).map_err(bad)?;
    let fields = def["inputs"]
        .as_array()
        .ok_or_else(|| bad("Expected definition.inputs"))?;
    let bindings = input["bindings"]
        .as_object()
        .ok_or_else(|| bad("bindings must map each input to an OHLCV field"))?;
    if bindings.len() != fields.len() {
        return Err(bad("Bind each declared input exactly once"));
    }
    let mut nodes = Vec::new();
    let mut ids = Vec::new();
    for (i, key) in fields.iter().enumerate() {
        let field = key
            .as_str()
            .and_then(|k| bindings.get(k))
            .and_then(Value::as_str)
            .filter(|f| matches!(*f, "open" | "high" | "low" | "close" | "volume"))
            .ok_or_else(|| bad(format!("Bind {key} to open, high, low, close or volume")))?;
        let id = format!("source_{i}");
        nodes.push(json!({"id":id,"op":"source","inputs":[],"params":{"field":field}}));
        ids.push(id);
    }
    let params = input.get("params").cloned().unwrap_or_else(|| json!({}));
    if !params.is_object() {
        return Err(bad("params must be an object"));
    }
    nodes.push(json!({"id":"result","op":"user.test.v1","inputs":ids,"params":params}));
    let graph = json!({"version":1,"name":def["name"],"nodes":nodes,"custom_nodes":{"user.test.v1":def},
        "outputs":[{"node":"result","name":def["name"],"unit":def["unit"].as_str().unwrap_or(""),"band":def["band"].as_f64().unwrap_or(0.)}]});
    let mut request = json!({"graph":graph});
    for key in ["start", "end", "expected_dataset_revision"] {
        if let Some(value) = input.get(key) {
            request[key] = value.clone();
        }
    }
    Ok(request)
}
