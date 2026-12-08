//! Offline replay of signed graph decisions on a pinned perpetual or cash-spot tape.
mod replay;
mod perp_parquet;
mod replay_fills;

use btc_quant_lab::{engine, formula};
use replay::{Decision, Profile, Tape};
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::io::{self, Write};
use std::path::Path;

const HELP: &str = "quant-replay --data TAPE.json --profile PROFILE.json --strategy cash|hold|graph
             [--graph GRAPH.json --output-node ID] [--warmup-bars N] [--output TRACE.json]
quant-replay --strategy features --data TAPE.json --graph GRAPH.json [--output FEATURES.json]
quant-replay --strategy orders --data TAPE.json --profile PROFILE.json --decisions ORDERS.json
             [--warmup-bars N] [--output TRACE.json]
quant-replay --strategy batch --data TAPE.json --cases CASES.json [--detail summary|full]
             [--warmup-bars N] [--output RESULTS.json]
quant-replay --strategy compare-fills --cases LEDGER_LEGS_AND_QUOTES.json [--output COMPARISON.json]

Graph mode requires an exported Quant Lab graph and a declared side output (+1, 0, -1).
Inputs are completed USD-M or cash-spot candles. Future-dependent features are rejected.
Features exports all declared numeric outputs at the hourly close. Orders reads decisions
with source_open_ms, decision_ms, feature_max_available_ms, side, and a document-wide latency_ms.
The first eligible open follows N observed hourly closes (default 1). The earliest
observed open at or after decision plus latency may fill, after same-clock settlement.
All --data inputs accept perpetual Parquet or JSON. Cash-spot JSON from the lab uses
the pinned primary market only. Multi-market graph decisions must come from the lab.
The market_sha256 in native provenance identifies the supplied file's exact bytes.
Compare-fills prices decision-driven legs from a verified next-open ledger against archived
top-of-book updates for the same instrument. It preserves those quantities and does not compute
alternative position, funding or equity paths.
Omit --output or use - to write JSON to stdout.";

fn input<T: DeserializeOwned>(path: &str) -> Result<(T, String), String> {
    let bytes = fs::read(path).map_err(|e| format!("{path}: {e}"))?;
    let parsed = serde_json::from_slice(&bytes).map_err(|e| format!("{path}: {e}"))?;
    Ok((parsed, format!("{:x}", Sha256::digest(&bytes))))
}

fn arguments() -> Result<HashMap<String, String>, String> {
    let mut args = std::env::args().skip(1);
    let mut flags = HashMap::new();
    while let Some(key) = args.next() {
        if !matches!(
            key.as_str(),
            "--data"
                | "--profile"
                | "--strategy"
                | "--graph"
                | "--output-node"
                | "--decisions"
                | "--cases"
                | "--detail"
                | "--warmup-bars"
                | "--output"
        ) {
            return Err(format!("Unknown option {key}. {HELP}"));
        }
        let value = args
            .next()
            .filter(|s| !s.starts_with("--"))
            .ok_or_else(|| format!("{key} needs a value"))?;
        if flags.insert(key.clone(), value).is_some() {
            return Err(format!("Repeated option {key}"));
        }
    }
    Ok(flags)
}

fn evaluate_features(graph: &Value, tape: &Tape) -> Result<engine::Evaluation, String> {
    if let Some(id) = tape.instrument.strip_prefix("LOCAL:SPOT:") {
        if graph["dataset_id"].as_str() != Some(id) {
            return Err("The graph and registered cash-spot tape must use the same dataset ID.".into());
        }
    }
    let definitions = match graph.get("custom_nodes") {
        None => HashMap::new(),
        Some(value) => serde_json::from_value(value.clone())
            .map_err(|e| format!("Invalid custom_nodes: {e}"))?,
    };
    let expanded = formula::expand(graph, &definitions)?;
    if expanded["nodes"].as_array().into_iter().flatten().any(|node| node["op"] == "market_source") {
        return Err("Generate multi-market graph decisions in the lab before offline replay.".into());
    }
    let mut columns = HashMap::new();
    for (i, field) in ["open", "high", "low", "close", "volume"]
        .iter()
        .enumerate()
    {
        columns.insert(
            (*field).to_owned(),
            tape.bars
                .iter()
                .map(|b| Some(if i == 4 { b.volume } else { b.trade[i] }))
                .collect(),
        );
    }
    engine::evaluate_decision_features(&expanded, &columns)
}

fn causal(evaluated: &engine::Evaluation, id: &str) -> Result<(), String> {
    let delay = evaluated.lookahead[id];
    if delay != 0 {
        return Err(format!(
            "Oracle input rejected: '{id}' requires {delay} future bar(s) at decision time"
        ));
    }
    Ok(())
}

fn feature(graph: &Value, id: &str, tape: &Tape) -> Result<Vec<Option<i8>>, String> {
    let outputs = graph["outputs"]
        .as_array()
        .ok_or("Declare a signed graph output")?;
    if !outputs
        .iter()
        .any(|o| o["node"].as_str() == Some(id) && o["unit"].as_str() == Some("side"))
    {
        return Err(format!("'{id}' must be a declared output with unit 'side'. Use a threshold node to turn a score into -1, 0 or +1."));
    }
    let evaluated = evaluate_features(graph, tape)?;
    causal(&evaluated, id)?;
    evaluated.values[id]
        .iter()
        .map(|value| match value {
            None => Ok(None),
            Some(v) if matches!(*v, -1.0 | 0.0 | 1.0) => Ok(Some(*v as i8)),
            Some(_) => Err(format!(
                "'{id}' must emit signed sides -1, 0, +1 or missing"
            )),
        })
        .collect()
}

fn feature_export(
    graph: &Value,
    tape: &Tape,
    market_sha: &str,
    graph_sha: &str,
) -> Result<Value, String> {
    validate_market(tape)?;
    let outputs = graph["outputs"]
        .as_array()
        .filter(|x| !x.is_empty())
        .ok_or("Declare at least one numeric feature output.")?;
    let evaluated = evaluate_features(graph, tape)?;
    let mut ids = HashSet::new();
    let mut metadata = Vec::new();
    let mut vectors = vec![];
    for spec in outputs {
        let id = spec["node"]
            .as_str()
            .ok_or("Every feature output requires a node ID.")?;
        if !ids.insert(id) {
            return Err(format!("Duplicate feature output '{id}'."));
        }
        causal(&evaluated, id)?;
        let optional_text = |key: &str, fallback: &str| -> Result<String, String> {
            match spec.get(key) {
                None => Ok(fallback.to_owned()),
                Some(v) => v
                    .as_str()
                    .map(str::to_owned)
                    .ok_or_else(|| format!("Invalid {key} metadata on '{id}'.")),
            }
        };
        metadata.push(json!({"node":id,"name":optional_text("name",id)?,"unit":optional_text("unit","")?,"lookahead_bars":0}));
        vectors.push((id, &evaluated.values[id]));
    }
    let rows:Vec<_>=tape.bars.iter().enumerate().map(|(i,b)| {
        let values=serde_json::Map::from_iter(vectors.iter().map(|(id,series)|(id.to_string(),json!(series[i]))));
        json!({"source_open_ms":b.open_ms,"feature_max_available_ms":b.open_ms+tape.step_ms,"values":values})
    }).collect();
    Ok(
        json!({"rows":rows,"outputs":metadata,"provenance":{"schema_version":1,"strategy":"features",
        "graph_sha256":graph_sha,"market_sha256":market_sha,"graph":graph,"instrument":tape.instrument,"step_ms":tape.step_ms,
        "range_start_ms":tape.start_ms,"range_end_exclusive_ms":tape.end_ms,"bars":rows.len(),
        "clock":"USD-M traded OHLCV finalized at source_open_ms + step_ms; all exported outputs have zero decision-clock lookahead"}}),
    )
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Order {
    source_open_ms: i64,
    decision_ms: i64,
    feature_max_available_ms: i64,
    side: i8,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Orders {
    decisions: Vec<Order>,
    latency_ms: i64,
    metadata: Option<Value>,
}

struct MappedOrders {
    instructions: Vec<Decision>,
    clock: Vec<Value>,
    // simulate consumes the prior bar for a fill. Map that implementation key back to the real instruction.
    by_replay_bar: HashMap<i64, usize>,
    unfilled: Vec<Value>,
}

fn map_orders(tape: &Tape, document: &Orders, warmup: usize) -> Result<MappedOrders, String> {
    if document.latency_ms < 0 {
        return Err("latency_ms must be nonnegative.".into());
    }
    let mut mapped = MappedOrders {
        instructions: vec![],
        clock: vec![],
        by_replay_bar: HashMap::new(),
        unfilled: vec![],
    };
    let first_source = tape.bars[warmup - 1].open_ms;
    for (i, s) in document.decisions.iter().enumerate() {
        if !(-1..=1).contains(&s.side) || (tape.is_cash_spot() && s.side < 0) {
            return Err(format!("Invalid signed side at decision {i}."));
        }
        if !(tape.start_ms..tape.end_ms).contains(&s.source_open_ms)
            || (s.source_open_ms - tape.start_ms) % tape.step_ms != 0
        {
            return Err(format!(
                "Decision {i} must reference an observed, on-grid source open."
            ));
        }
        if s.source_open_ms < first_source {
            return Err(format!(
                "Decision {i} originates before the eligible warmup close."
            ));
        }
        let finalized = s.source_open_ms + tape.step_ms;
        if s.feature_max_available_ms < 0
            || s.decision_ms < finalized
            || s.decision_ms < s.feature_max_available_ms
        {
            return Err(format!("Decision {i} precedes source finalization or feature availability, or has an invalid feature timestamp."));
        }
        if i > 0 {
            let previous = &document.decisions[i - 1];
            if s.source_open_ms <= previous.source_open_ms || s.decision_ms <= previous.decision_ms
            {
                return Err(format!(
                    "Decision {i} is duplicate or out of chronological order."
                ));
            }
        }
        let eligible = s
            .decision_ms
            .checked_add(document.latency_ms)
            .ok_or("Decision plus latency overflows milliseconds.")?;
        let next = tape.bars.partition_point(|b| b.open_ms < eligible);
        let fill = tape.bars.get(next).map(|b| b.open_ms);
        let mut row = json!(s);
        row["eligible_from_ms"] = json!(eligible);
        row["fill_open_ms"] = json!(fill);
        let decision_tied = fill == Some(s.decision_ms);
        let funding_tied = fill.is_some_and(|open| {
            tape.funding
                .binary_search_by_key(&open, |event| event.time_ms)
                .is_ok()
        });
        row["decision_and_open_tied"] = json!(decision_tied);
        row["funding_and_open_tied"] = json!(funding_tied);
        row["exchange_sequence_unverified"] = json!(decision_tied || funding_tied);
        if fill.is_some() {
            let key = tape.bars[next - 1].open_ms; // validated finalization ensures next >= 1
            if mapped.by_replay_bar.insert(key, i).is_some() {
                return Err(format!(
                    "Ambiguous decisions map to the same fill open at {}.",
                    tape.bars[next].open_ms
                ));
            }
            mapped.instructions.push(Decision {
                bar_open_ms: key,
                side: s.side,
            });
        } else {
            row["reason"] = json!("no_subsequent_eligible_open");
            mapped.unfilled.push(row.clone());
        }
        mapped.clock.push(row);
    }
    Ok(mapped)
}

fn annotate_orders(result: &mut Value, mapped: &MappedOrders) {
    for (table, key) in [
        ("fills", "decision_bar_open_ms"),
        ("trades", "entry_decision_bar_open_ms"),
        ("rejections", "decision_bar_open_ms"),
    ] {
        for row in result[table].as_array_mut().into_iter().flatten() {
            let Some(replay_bar) = row[key].as_i64() else {
                continue;
            };
            let Some(&i) = mapped.by_replay_bar.get(&replay_bar) else {
                continue;
            };
            let issued = &mapped.clock[i];
            row["execution_clock_bar_open_ms"] = json!(replay_bar);
            row[key] = issued["source_open_ms"].clone();
            row["order_source_open_ms"] = issued["source_open_ms"].clone();
            row["order_decision_ms"] = issued["decision_ms"].clone();
            row["order_feature_max_available_ms"] = issued["feature_max_available_ms"].clone();
        }
    }
}

// The ordinary orders CLI adds the hashes of its raw input files outside this
// ledger. Inline cases share exactly the same economic trace and order clock.
fn orders_ledger(
    tape: &Tape,
    profile: &Profile,
    document: &Orders,
    warmup: usize,
) -> Result<Value, String> {
    let mapped = map_orders(tape, document, warmup)?;
    let mut result = replay::simulate(tape, profile, &mapped.instructions)?;
    annotate_orders(&mut result, &mapped);
    result["summary"]["unfilled_decision_count"] = json!(mapped.unfilled.len());
    result["summary"]["issued_decision_count"] = json!(mapped.clock.len());
    result["unfilled_decisions"] = Value::Array(mapped.unfilled);
    result["order_clock"] = Value::Array(mapped.clock);
    Ok(result)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct BatchCase {
    replay_id: String,
    profile: Profile,
    orders: Orders,
}

// Decode each case as it is read instead of retaining a JSON tree for every
// hourly order in the batch. A malformed case with an ID gets its own error.
struct CaseInput {
    id: String,
    case: Result<BatchCase, String>,
}
impl<'de> Deserialize<'de> for CaseInput {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        let value = Value::deserialize(d)?;
        let id = value["replay_id"]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .ok_or_else(|| {
                serde::de::Error::custom("Every batch case needs a nonempty replay_id.")
            })?
            .to_owned();
        let case = serde_json::from_value(value).map_err(|e| e.to_string());
        Ok(Self { id, case })
    }
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CaseFile {
    cases: Vec<CaseInput>,
}

fn compact_summary(ledger: &Value, warmup: usize) -> Value {
    let mut summary = ledger["summary"].clone();
    summary["by_side"] = ledger["by_side"].clone();
    for (field, key) in [
        ("fills", "fill_count"),
        ("trades", "trade_count"),
        ("rejections", "rejection_count"),
        ("ambiguities", "ambiguity_count"),
        ("funding_events", "funding_event_count"),
    ] {
        summary[key] = json!(ledger[field].as_array().unwrap().len());
    }
    let clock = ledger["order_clock"].as_array().unwrap();
    for flag in [
        "decision_and_open_tied",
        "funding_and_open_tied",
        "exchange_sequence_unverified",
    ] {
        summary[format!("{flag}_count")] = json!(clock
            .iter()
            .filter(|r| r[flag].as_bool() == Some(true))
            .count());
    }
    let fills = ledger["fills"].as_array().unwrap();
    summary["turnover_usdt"] = json!(fills
        .iter()
        .map(|f| f["fill_price"].as_f64().unwrap() * f["quantity"].as_f64().unwrap())
        .sum::<f64>());
    summary["liquidation_count"] = json!(fills
        .iter()
        .filter(|f| f["reason"] == "liquidation")
        .count());
    summary["active_bars"] = json!(ledger["equity_curve"].as_array().unwrap().len() - warmup);
    summary
}

fn batch_case(tape: &Tape, case: BatchCase, warmup: usize, full: bool) -> Result<Value, String> {
    let ledger = orders_ledger(tape, &case.profile, &case.orders, warmup)?;
    // serde_json::Value's maps are ordered by key. Stream the compact UTF-8 bytes
    // to SHA-256, without duplicating an entire trace in memory for summary mode.
    let mut hash = Sha256::new();
    {
        let mut writer = io::BufWriter::with_capacity(64 * 1024, &mut hash);
        serde_json::to_writer(&mut writer, &ledger).map_err(|e| e.to_string())?;
        writer.flush().map_err(|e| e.to_string())?;
    }
    let mut record = json!({"replay_id":case.replay_id,"summary":compact_summary(&ledger,warmup),
        "ledger_sha256":format!("{:x}",hash.finalize())});
    if full {
        record["ledger"] = ledger;
    }
    Ok(record)
}

fn validate_market(tape: &Tape) -> Result<(), String> {
    let mut profile = Profile::default();
    if tape.is_cash_spot() {
        profile.maintenance_margin_rate = 0.;
    }
    replay::validate(tape, &profile, &[])
}

fn batch_run(
    tape: &Tape,
    market_sha: &str,
    path: &str,
    detail: &str,
    warmup: usize,
    dest: &str,
) -> Result<(), String> {
    if !matches!(detail, "summary" | "full") {
        return Err("--detail must be summary or full.".into());
    }
    validate_market(tape)?;
    let input = fs::File::open(path).map_err(|e| format!("{path}: {e}"))?;
    let doc: CaseFile =
        serde_json::from_reader(io::BufReader::new(input)).map_err(|e| format!("{path}: {e}"))?;
    let mut seen = HashSet::new();
    for item in &doc.cases {
        if !seen.insert(item.id.as_str()) {
            return Err(format!("Duplicate replay_id '{}'.", item.id));
        }
    }
    // Stream full retrievals too. The writer holds one economic ledger at a time.
    write_document(dest, |out| {
        write!(out,"{{\"schema_version\":1,\"market_sha256\":\"{market_sha}\",\"detail\":\"{detail}\",\"results\":[").map_err(|e|e.to_string())?;
        for (i, item) in doc.cases.into_iter().enumerate() {
            let record = item
                .case
                .and_then(|c| batch_case(tape, c, warmup, detail == "full"))
                .unwrap_or_else(|message| json!({"replay_id":item.id,"error":message}));
            if i > 0 {
                out.write_all(b",").map_err(|e| e.to_string())?;
            }
            serde_json::to_writer(&mut *out, &record).map_err(|e| e.to_string())?;
        }
        out.write_all(b"]}\n").map_err(|e| e.to_string())
    })
}

fn run() -> Result<(), String> {
    let flags = arguments()?;
    let required = |key: &str| {
        flags
            .get(key)
            .map(String::as_str)
            .ok_or_else(|| format!("{key} required. {HELP}"))
    };
    let strategy = required("--strategy")?;
    let destination = flags.get("--output").map(String::as_str).unwrap_or("-");
    if strategy == "compare-fills" {
        if flags.keys().any(|k| !matches!(k.as_str(), "--strategy" | "--cases" | "--output")) {
            return Err("compare-fills accepts --cases and optional --output.".into());
        }
        let (request, _): (replay_fills::Request, _) = input(required("--cases")?)?;
        return write_output(&replay_fills::compare(&request)?, destination);
    }
    let market_path = required("--data")?;
    let (tape, market_sha256): (Tape, _) = if Path::new(market_path).extension().is_some_and(|ext| ext == "parquet") {
        perp_parquet::read(market_path)?
    } else {
        input(market_path)?
    };
    if strategy != "orders" && flags.contains_key("--decisions") {
        return Err("--decisions requires --strategy orders.".into());
    }
    if strategy != "batch" && (flags.contains_key("--cases") || flags.contains_key("--detail")) {
        return Err("--cases and --detail require --strategy batch.".into());
    }
    if strategy == "features" {
        if flags.contains_key("--output-node") || flags.contains_key("--warmup-bars") {
            return Err("Features exports all declared outputs on every tape bar; --output-node and --warmup-bars do not apply.".into());
        }
        let (document, graph_sha): (Value, _) = input(required("--graph")?)?;
        let graph = document.get("graph").unwrap_or(&document);
        return write_output(
            &feature_export(graph, &tape, &market_sha256, &graph_sha)?,
            destination,
        );
    }
    let warmup: usize = flags
        .get("--warmup-bars")
        .map_or("1", String::as_str)
        .parse()
        .map_err(|_| "--warmup-bars must be a positive whole number")?;
    if warmup == 0 || warmup >= tape.bars.len() {
        return Err(
            "The tape must include the warmup closes and at least one following fill bar".into(),
        );
    }
    if strategy != "graph" && (flags.contains_key("--graph") || flags.contains_key("--output-node"))
    {
        return Err("--graph and --output-node require --strategy graph".into());
    }
    if strategy == "batch" {
        if flags.contains_key("--profile") {
            return Err("Batch profiles are supplied inline with each case.".into());
        }
        return batch_run(
            &tape,
            &market_sha256,
            required("--cases")?,
            flags.get("--detail").map_or("summary", String::as_str),
            warmup,
            destination,
        );
    }
    let (profile, profile_sha256): (Profile, _) = input(required("--profile")?)?;
    let mut provenance = json!({"schema_version":1,"strategy":strategy,"market_sha256":market_sha256,
        "profile_sha256":profile_sha256,"warmup_bars":warmup,"first_eligible_open_ms":tape.bars[warmup].open_ms,
        "range_start_ms":tape.start_ms,"range_end_exclusive_ms":tape.end_ms,"instrument":tape.instrument,
        "bars":tape.bars.len(),"funding_settlements":tape.funding.len()});
    let mut decisions = Vec::new();
    let mut signals = Vec::new();
    let mut orders_result = None;
    match strategy {
        "cash" => {}
        "hold" => {
            let bar = &tape.bars[warmup - 1];
            decisions.push(Decision {
                bar_open_ms: bar.open_ms,
                side: 1,
            });
        }
        "graph" => {
            let (document, graph_sha256): (Value, _) = input(required("--graph")?)?;
            let graph = document.get("graph").unwrap_or(&document);
            let id = required("--output-node")?;
            let sides = feature(graph, id, &tape)?;
            provenance["graph_sha256"] = json!(graph_sha256);
            provenance["graph"] = graph.clone();
            provenance["output_node"] = json!(id);
            provenance["decision_lookahead_bars"] = json!(0);
            for (bar, side) in tape.bars.iter().zip(sides).skip(warmup - 1) {
                signals.push(json!({"source_bar_open_ms":bar.open_ms, "side": side}));
                if let Some(side) = side {
                    decisions.push(Decision {
                        bar_open_ms: bar.open_ms,
                        side,
                    });
                }
            }
        }
        "orders" => {
            replay::validate(&tape, &profile, &[])?;
            let (document, sha): (Orders, _) = input(required("--decisions")?)?;
            orders_result = Some(orders_ledger(&tape, &profile, &document, warmup)?);
            provenance["decisions_sha256"] = json!(sha);
            provenance["latency_ms"] = json!(document.latency_ms);
            provenance["decision_metadata"] = json!(document.metadata);
            provenance["order_timing"]=json!("First observed open >= decision_ms + latency_ms, after same-clock funding; fill_open_ms is eligibility, and unchanged sides or rejected orders may have no fill.");
            provenance["same_clock_assumption"]=json!("At an hourly boundary the candle finalizes, its decision becomes available, and a zero-delay order may fill at that same next open. Exact-boundary funding belongs to the carried position before open fills. These orderings are assumptions; the archive does not verify exchange sequencing at equal timestamps.");
            provenance["feature_time_source"]=json!("External issuer declares feature_max_available_ms; replay enforces source-close and feature receipt before the decision.");
        }
        _ => {
            return Err(format!(
                "Unknown strategy '{strategy}'; choose cash, hold, graph, features, orders, batch or compare-fills"
            ))
        }
    }
    let mut result = match orders_result {
        Some(r) => r,
        None => replay::simulate(&tape, &profile, &decisions)?,
    };
    provenance["missing_signal_policy"] = json!("No new order; retain current position.");
    result["provenance"] = provenance;
    result["graph_signals_at_close"] = json!(signals);
    write_output(&result, destination)
}

fn write_output(result: &Value, dest: &str) -> Result<(), String> {
    write_document(dest, |w| {
        serde_json::to_writer(&mut *w, result).map_err(|e| e.to_string())?;
        w.write_all(b"\n").map_err(|e| e.to_string())
    })
}

fn write_document(
    dest: &str,
    write: impl FnOnce(&mut dyn Write) -> Result<(), String>,
) -> Result<(), String> {
    if dest == "-" {
        let mut out = io::BufWriter::new(io::stdout().lock());
        write(&mut out)?;
        out.flush().map_err(|e| e.to_string())
    } else {
        let path = Path::new(dest);
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(path)
            .map_err(|e| format!("Cannot create new trace {dest}: {e}"))?;
        let result = {
            let mut out = io::BufWriter::new(&mut file);
            write(&mut out).and_then(|_| out.flush().map_err(|e| e.to_string()))
        };
        result.map_err(|e| {
            drop(file);
            let _ = fs::remove_file(path);
            format!("Writing trace {dest}: {e}")
        })
    }
}

fn main() -> std::process::ExitCode {
    if std::env::args().skip(1).any(|s| s == "--help" || s == "-h") {
        println!("{HELP}");
        return std::process::ExitCode::SUCCESS;
    }
    match run() {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("{}", json!({"error":e}));
            std::process::ExitCode::FAILURE
        }
    }
}
