//! Committed recording descriptors refer to immutable Parquet candle and signal tables.
use crate::{bad, internal, market, spot_tape, store, ApiResult};
use parquet::{
    basic::{Compression, Encoding, ZstdLevel},
    column::reader::ColumnReader,
    data_type::{Int32Type, Int64Type},
    file::{
        properties::WriterProperties,
        reader::{FileReader, RowGroupReader, SerializedFileReader},
        writer::SerializedFileWriter,
    },
    schema::{parser::parse_message_type, types::ColumnPath},
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    fs::{self, File},
    io::{self, Seek},
    path::Path,
    sync::Arc,
};

const GROUP: usize = 4096;
const MAX_ROWS: usize = 1_000_000;
const PRICE: [&str; 5] = ["open", "high", "low", "close", "volume"];

fn array(v: &Value) -> ApiResult<&Vec<Value>> {
    v.as_array()
        .ok_or_else(|| internal("Invalid recording array"))
}
fn integer(v: &Value) -> ApiResult<i64> {
    v.as_i64()
        .ok_or_else(|| internal("Invalid recording timestamp"))
}
fn digest_ok(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
}
fn digest(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn open_recorded(path: &Path) -> ApiResult<File> {
    let mut options = File::options();
    options.read(true);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        options.share_mode(1); // FILE_SHARE_READ: the verified handle cannot be modified while decoding.
    }
    options.open(path).map_err(internal)
}
fn hash_file(file: &mut File) -> ApiResult<String> {
    let mut hash = Sha256::new();
    io::copy(file, &mut hash).map_err(internal)?;
    Ok(format!("{:x}", hash.finalize()))
}
fn file_digest(path: &Path) -> ApiResult<String> {
    hash_file(&mut open_recorded(path)?)
}
fn verified_file(path: &Path, expected: &str) -> ApiResult<File> {
    let mut file = open_recorded(path)?;
    if hash_file(&mut file)? != expected {
        return Err(internal("Recorded Parquet table checksum mismatch"));
    }
    file.rewind().map_err(internal)?;
    Ok(file)
}

enum Column {
    Time(Vec<i64>),
    Float(Vec<Option<f64>>),
    Label(Vec<Option<i32>>),
}
fn floats<'a>(items: impl Iterator<Item = &'a Value>) -> ApiResult<Column> {
    items
        .map(|v| {
            if v.is_null() {
                Ok(None)
            } else {
                v.as_f64()
                    .filter(|x| x.is_finite())
                    .map(Some)
                    .ok_or_else(|| internal("Invalid recorded number"))
            }
        })
        .collect::<ApiResult<Vec<_>>>()
        .map(Column::Float)
}
fn labels(items: &[Value]) -> ApiResult<Column> {
    items
        .iter()
        .map(|v| {
            if v.is_null() {
                Ok(None)
            } else {
                v.as_i64()
                    .filter(|x| (-1..=1).contains(x))
                    .map(|x| Some(x as i32))
                    .ok_or_else(|| internal("Invalid recorded label"))
            }
        })
        .collect::<ApiResult<Vec<_>>>()
        .map(Column::Label)
}
fn write_table(path: &Path, cols: &[(String, Column)], count: usize) -> ApiResult<()> {
    let mut schema = String::from("message recording { ");
    let mut props = WriterProperties::builder()
        .set_compression(Compression::ZSTD(ZstdLevel::try_new(1).map_err(internal)?))
        .set_dictionary_enabled(false);
    for (name, col) in cols {
        let (def, length, encoding) = match col {
            Column::Time(v) => ("REQUIRED INT64", v.len(), Encoding::DELTA_BINARY_PACKED),
            Column::Float(v) => ("OPTIONAL DOUBLE", v.len(), Encoding::BYTE_STREAM_SPLIT),
            Column::Label(v) => ("OPTIONAL INT32", v.len(), Encoding::RLE_DICTIONARY),
        };
        if length != count {
            return Err(internal("Recorded columns must share an hourly grid"));
        }
        schema += &format!(
            "{def} {name}{}; ",
            if matches!(col, Column::Label(_)) {
                " (INT_8)"
            } else {
                ""
            }
        );
        if !matches!(col, Column::Label(_)) {
            props = props.set_column_encoding(ColumnPath::from(name.as_str()), encoding);
        }
    }
    schema.push('}');
    let desc = Arc::new(parse_message_type(&schema).map_err(internal)?);
    let file = File::create_new(path).map_err(internal)?;
    let mut writer =
        SerializedFileWriter::new(&file, desc, Arc::new(props.build())).map_err(internal)?;
    for lo in (0..count).step_by(GROUP) {
        let hi = (lo + GROUP).min(count);
        let mut group = writer.next_row_group().map_err(internal)?;
        for (_, values) in cols {
            let mut col = group
                .next_column()
                .map_err(internal)?
                .ok_or_else(|| internal("Missing output column"))?;
            match values {
                Column::Time(v) => {
                    col.typed::<Int64Type>()
                        .write_batch(&v[lo..hi], None, None)
                        .map_err(internal)?;
                }
                Column::Float(v) => {
                    spot_tape::write_floats(&mut col, &v[lo..hi])?;
                }
                Column::Label(v) => {
                    let part = &v[lo..hi];
                    let defs: Vec<_> = part.iter().map(|x| i16::from(x.is_some())).collect();
                    let valid: Vec<_> = part.iter().copied().flatten().collect();
                    col.typed::<Int32Type>()
                        .write_batch(&valid, Some(&defs), None)
                        .map_err(internal)?;
                }
            }
            col.close().map_err(internal)?;
        }
        group.close().map_err(internal)?;
    }
    writer.close().map_err(internal)?;
    file.sync_all().map_err(internal)
}

#[derive(Serialize, Deserialize)]
struct Layout {
    schema: u8,
    record: Value,
    summary: Value,
    rows: usize,
    tape: String,
    tape_offset: usize,
    tape_sha256: String,
    signals_sha256: String,
}
fn descriptor(record: &Value) -> ApiResult<Value> {
    let mut meta = record
        .as_object()
        .ok_or_else(|| internal("Invalid recording"))?
        .iter()
        .filter(|(k, _)| k.as_str() != "rows" && k.as_str() != "outputs")
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect::<Map<_, _>>();
    meta.insert(
        "outputs".into(),
        Value::Array(
            array(&record["outputs"])?
                .iter()
                .map(|o| {
                    o.as_object()
                        .map(|obj| {
                            Value::Object(
                                obj.iter()
                                    .filter(|(k, _)| {
                                        k.as_str() != "scores" && k.as_str() != "labels"
                                    })
                                    .map(|(k, v)| (k.clone(), v.clone()))
                                    .collect(),
                            )
                        })
                        .ok_or_else(|| internal("Invalid recorded output"))
                })
                .collect::<ApiResult<_>>()?,
        ),
    );
    Ok(Value::Object(meta))
}
fn step(record: &Value) -> ApiResult<i64> {
    match record["window"].get("step").and_then(Value::as_i64).unwrap_or(3600) {
        v @ (300 | 3600) => Ok(v),
        _ => Err(internal("Unsupported recording grid")),
    }
}
fn checked_clock(record: &Value) -> ApiResult<Vec<i64>> {
    let rows = array(&record["rows"])?;
    if rows.is_empty() || rows.len() > MAX_ROWS || array(&record["outputs"])?.len() > 32 {
        return Err(internal("Invalid recorded dimensions"));
    }
    let first = integer(&record["window"]["start"])?;
    let times: Vec<_> = rows
        .iter()
        .map(|r| integer(&r["time"]))
        .collect::<ApiResult<_>>()?;
    let grid = step(record)?;
    if first.rem_euclid(grid) != 0
        || first != times[0]
        || Some(integer(&record["window"]["end"])?) != times.last().copied()
        || times
            .windows(2)
            .any(|p| p[0].checked_add(grid) != Some(p[1]))
    {
        return Err(internal("Invalid recorded hourly clock"));
    }
    Ok(times)
}
fn signal_columns(record: &Value, times: &[i64]) -> ApiResult<Vec<(String, Column)>> {
    let mut cols = vec![("time".into(), Column::Time(times.to_vec()))];
    for (i, o) in array(&record["outputs"])?.iter().enumerate() {
        cols.push((format!("score_{i}"), floats(array(&o["scores"])?.iter())?));
        cols.push((format!("label_{i}"), labels(array(&o["labels"])?)?));
    }
    Ok(cols)
}
fn read_labels(group: &dyn RowGroupReader, idx: usize, n: usize) -> ApiResult<Vec<Value>> {
    let ColumnReader::Int32ColumnReader(mut col) =
        group.get_column_reader(idx).map_err(internal)?
    else {
        return Err(internal("Invalid label column type"));
    };
    let (mut vals, mut defs) = (Vec::with_capacity(n), Vec::with_capacity(n));
    let (records, _, _) = col
        .read_records(n, Some(&mut defs), None, &mut vals)
        .map_err(internal)?;
    if records != n || defs.len() != n || vals.iter().any(|x| !(-1..=1).contains(x)) {
        return Err(internal("Invalid Parquet label data"));
    }
    let mut values = vals.into_iter();
    defs.into_iter()
        .map(|def| match def {
            0 => Ok(Value::Null),
            1 => values
                .next()
                .map(|v| json!(v))
                .ok_or_else(|| internal("Truncated label column")),
            _ => Err(internal("Invalid label definition")),
        })
        .collect()
}
fn select_table(
    file: File,
    lo: usize,
    count: usize,
    names: &[String],
) -> ApiResult<HashMap<String, Vec<Value>>> {
    let reader = SerializedFileReader::new(file).map_err(internal)?;
    let metadata = reader.metadata().file_metadata();
    let total = usize::try_from(metadata.num_rows()).map_err(internal)?;
    let hi = lo
        .checked_add(count)
        .filter(|hi| *hi <= total && total <= MAX_ROWS)
        .ok_or_else(|| internal("Recorded Parquet window is outside the tape"))?;
    let mut columns = Vec::new();
    for name in names {
        let index = metadata
            .schema_descr()
            .columns()
            .iter()
            .position(|c| c.name() == name)
            .ok_or_else(|| internal(format!("Missing Parquet column {name}")))?;
        columns.push((name, index, Vec::with_capacity(count)));
    }
    let mut pos = 0;
    for i in 0..reader.num_row_groups() {
        let n = usize::try_from(reader.metadata().row_group(i).num_rows()).map_err(internal)?;
        if n > MAX_ROWS {
            return Err(internal("Invalid Parquet row group size"));
        }
        if pos + n > lo && pos < hi {
            let group = reader.get_row_group(i).map_err(internal)?;
            let from = lo.saturating_sub(pos);
            let until = (hi - pos).min(n);
            for (name, index, dest) in &mut columns {
                if name.as_str() == "time" {
                    let v = spot_tape::read_times(group.as_ref(), *index, n)?;
                    dest.extend(v[from..until].iter().map(|x| json!(x)));
                } else if name.starts_with("label_") {
                    let v = read_labels(group.as_ref(), *index, n)?;
                    dest.extend_from_slice(&v[from..until]);
                } else {
                    let v = spot_tape::read_floats(group.as_ref(), *index, n)?;
                    dest.extend(v[from..until].iter().map(|x| json!(x)));
                }
            }
        }
        pos += n;
        if pos >= hi {
            break;
        }
    }
    if columns.iter().any(|(_, _, v)| v.len() != count) {
        return Err(internal("Incomplete Parquet range"));
    }
    Ok(columns
        .into_iter()
        .map(|(k, _, v)| (k.clone(), v))
        .collect())
}
fn commit_window(tapes: &Path, record: &Value, times: &[i64], revision: &str) -> ApiResult<String> {
    // A historical partial recording cannot claim to be the original complete dataset.
    let rows = array(&record["rows"])?;
    let mut hash = Sha256::new();
    hash.update(revision.as_bytes());
    serde_json::to_writer(&mut hash, rows).map_err(internal)?;
    let stem = format!("window-{:x}", hash.finalize());
    let path = tapes.join(format!("{stem}.parquet"));
    if !path.try_exists().map_err(internal)? {
        let tmp = tapes.join(format!(".pending-{}", store::token()));
        let mut cols = vec![("time".into(), Column::Time(times.to_vec()))];
        for field in PRICE {
            cols.push((field.into(), floats(rows.iter().map(|r| &r[field]))?));
        }
        let result =
            write_table(&tmp, &cols, times.len()).and_then(|_| match fs::hard_link(&tmp, &path) {
                Ok(()) => Ok(()),
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Ok(()),
                Err(e) => Err(internal(e)),
            });
        let _ = fs::remove_file(tmp);
        result?;
    }
    Ok(stem)
}
fn parse_layout(path: &Path, id: &str) -> ApiResult<Layout> {
    let head = store::read(&path.join("manifest.json"))?;
    if head["sha256"].as_str()
        != Some(&digest(
            &serde_json::to_vec(&head["layout"]).map_err(internal)?,
        ))
    {
        return Err(internal("Recording manifest checksum mismatch"));
    }
    let layout: Layout = serde_json::from_value(head["layout"].clone()).map_err(internal)?;
    if layout.schema != 1
        || layout.record["id"].as_str() != Some(id)
        || layout.rows == 0
        || layout.rows > MAX_ROWS
        || !digest_ok(layout.tape.strip_prefix("window-").unwrap_or(&layout.tape))
        || (!layout.tape.starts_with("window-")
            && layout.record["dataset_revision"].as_str() != Some(&layout.tape))
        || !digest_ok(&layout.tape_sha256)
        || !digest_ok(&layout.signals_sha256)
    {
        return Err(internal("Invalid recording manifest"));
    }
    Ok(layout)
}
fn available(dir: &Path) -> ApiResult<bool> {
    dir.join("parquet").try_exists().map_err(internal)
}
fn get_record(
    path: &Path,
    tapes: &Path,
    layout: &Layout,
    lo: usize,
    count: usize,
    indices: &[usize],
) -> ApiResult<Value> {
    let tape = tapes.join(format!("{}.parquet", layout.tape));
    let signals = path.join("signals.parquet");
    let mut price = select_table(
        verified_file(&tape, &layout.tape_sha256)?,
        layout
            .tape_offset
            .checked_add(lo)
            .ok_or_else(|| internal("Invalid tape offset"))?,
        count,
        &["time", "open", "high", "low", "close", "volume"].map(String::from),
    )?;
    let mut cols = vec!["time".to_owned()];
    for i in indices {
        cols.push(format!("score_{i}"));
        cols.push(format!("label_{i}"));
    }
    let mut series = select_table(
        verified_file(&signals, &layout.signals_sha256)?,
        lo,
        count,
        &cols,
    )?;
    let times = price
        .remove("time")
        .ok_or_else(|| internal("Missing recorded time"))?;
    let first = integer(&layout.record["window"]["start"])?;
    let grid = step(&layout.record)?;
    if series.remove("time").as_ref() != Some(&times)
        || times
            .iter()
            .enumerate()
            .any(|(i, t)| t.as_i64() != first.checked_add((lo + i) as i64 * grid))
    {
        return Err(internal("Candle and signal clocks disagree"));
    }
    let mut result = layout.record.clone();
    result["rows"] = Value::Array(
        times
            .iter()
            .enumerate()
            .map(|(i, t)| {
                let mut row = json!({"time":t});
                for f in PRICE {
                    row[f] = price[f][i].clone();
                }
                row
            })
            .collect(),
    );
    let descriptors = array(&layout.record["outputs"])?;
    result["outputs"] = Value::Array(
        indices
            .iter()
            .map(|&i| {
                let mut o = descriptors[i].clone();
                o["scores"] = json!(series.remove(&format!("score_{i}")));
                o["labels"] = json!(series.remove(&format!("label_{i}")));
                o
            })
            .collect(),
    );
    Ok(result)
}
fn populate(dir: &Path, data: &Path, record: &Value, dataset: &market::Dataset) -> ApiResult<()> {
    let times = checked_clock(record)?;
    let revision = record["dataset_revision"]
        .as_str()
        .filter(|s| digest_ok(s))
        .ok_or_else(|| internal("Invalid recorded data revision"))?;
    let id = store::id(record["id"].as_str().unwrap_or(""))?;
    let tapes = data.join("market-tapes");
    fs::create_dir_all(&tapes).map_err(internal)?;
    let grid = step(record)?;
    let (stem, start) = if grid != 3600 {
        (commit_window(&tapes, record, &times, revision)?, times[0])
    } else if revision == dataset.revision {
        dataset.pin(data)?;
        (revision.to_owned(), integer(&dataset.info()["start"])?)
    } else if tapes
        .join(format!("{revision}.parquet"))
        .try_exists()
        .map_err(internal)?
    {
        let t = select_table(
            open_recorded(&tapes.join(format!("{revision}.parquet")))?,
            0,
            1,
            &["time".to_owned()],
        )?;
        (revision.to_owned(), integer(&t["time"][0])?)
    } else {
        (commit_window(&tapes, record, &times, revision)?, times[0])
    };
    let offset = times[0]
        .checked_sub(start)
        .filter(|v| *v >= 0 && *v % grid == 0)
        .ok_or_else(|| internal("Invalid recorded tape position"))?
        / grid;
    let signals = dir.join("signals.parquet");
    write_table(&signals, &signal_columns(record, &times)?, times.len())?;
    let layout = Layout {
        schema: 1,
        record: descriptor(record)?,
        summary: store::run_summary(record)?,
        rows: times.len(),
        tape_sha256: file_digest(&tapes.join(format!("{stem}.parquet")))?,
        tape: stem,
        tape_offset: offset as usize,
        signals_sha256: file_digest(&signals)?,
    };
    let body = serde_json::to_value(layout).map_err(internal)?;
    store::write(
        &dir.join("manifest.json"),
        &json!({"sha256":digest(&serde_json::to_vec(&body).map_err(internal)?),"layout":body}),
    )?;
    let checked = parse_layout(dir, id)?;
    let outputs = (0..array(&record["outputs"])?.len()).collect::<Vec<_>>();
    if &get_record(dir, &tapes, &checked, 0, checked.rows, &outputs)? != record {
        return Err(internal("Parquet read-back differs from recorded result"));
    }
    Ok(())
}
pub fn publish(
    dir: &Path,
    data: &Path,
    record: &Value,
    dataset: &market::Dataset,
) -> ApiResult<()> {
    let pending = dir.join(format!(".parquet-{}", store::token()));
    fs::create_dir(&pending).map_err(internal)?;
    let dest = dir.join("parquet");
    let result = populate(&pending, data, record, dataset)
        .and_then(|_| fs::rename(&pending, &dest).map_err(internal));
    if result.is_err() {
        for f in ["signals.parquet", "manifest.json"] {
            let _ = fs::remove_file(pending.join(f));
        }
        let _ = fs::remove_dir(&pending);
    }
    result
}
fn dimensions(meta: &Value, count: usize) -> ApiResult<(usize, usize)> {
    if count == 0 || count > MAX_ROWS {
        return Err(internal("Invalid recorded row count"));
    }
    let n = array(&meta["outputs"])?.len();
    if n > 32 {
        return Err(internal("Invalid recorded output count"));
    }
    Ok((count, n))
}
fn selection(
    input: Option<&Value>,
    meta: &Value,
    count: usize,
) -> ApiResult<(usize, usize, Vec<usize>)> {
    let (_, n) = dimensions(meta, count)?;
    let Some(q) = input else {
        return Ok((0, count, (0..n).collect()));
    };
    let map = q
        .as_object()
        .ok_or_else(|| bad("Expected a recording query"))?;
    if map
        .keys()
        .any(|k| !["start", "end", "outputs"].contains(&k.as_str()))
    {
        return Err(bad("Use start, end and outputs"));
    }
    let first = integer(&meta["window"]["start"])?;
    let grid = step(meta)?;
    let get = |key: &str, default: usize| -> ApiResult<usize> {
        match map.get(key) {
            None => Ok(default),
            Some(v) => v
                .as_i64()
                .and_then(|t| t.checked_sub(first))
                .filter(|d| *d >= 0 && d % grid == 0 && *d / grid < count as i64)
                .map(|d| (d / grid) as usize)
                .ok_or_else(|| bad("Choose an aligned UTC candle timestamp inside the recording")),
        }
    };
    let lo = get("start", 0)?;
    let end = get("end", count - 1)?;
    if lo > end {
        return Err(bad("Recording start must be at or before end"));
    }
    let mut out = Vec::new();
    if let Some(values) = q.get("outputs") {
        for value in values
            .as_array()
            .filter(|a| a.len() <= n)
            .ok_or_else(|| bad("Choose distinct output indices from the recording"))?
        {
            let idx = value
                .as_u64()
                .filter(|i| *i < n as u64)
                .ok_or_else(|| bad("Unknown recording output index"))?
                as usize;
            if out.contains(&idx) {
                return Err(bad("Duplicate recording output index"));
            }
            out.push(idx);
        }
    } else {
        out.extend(0..n)
    }
    Ok((lo, end - lo + 1, out))
}
pub fn read(root: &Path, id: &str, info: bool, query: Option<&Value>) -> ApiResult<Value> {
    let dir = root.join(format!("r-{}", store::id(id)?));
    let dest = dir.join("parquet");
    let mut record;
    let count;
    if available(&dir)? {
        let layout = parse_layout(&dest, id)?;
        count = layout.rows;
        if info {
            record = layout.record;
            record["summary"] = layout.summary;
        } else {
            let (lo, n, outputs) = selection(query, &layout.record, count)?;
            let mut view = get_record(
                &dest,
                &root
                    .parent()
                    .ok_or_else(|| internal("Invalid run root"))?
                    .join("market-tapes"),
                &layout,
                lo,
                n,
                &outputs,
            )?;
            if query.is_some() {
                view["output_indices"] = json!(outputs);
                view["row_offset"] = json!(lo);
            }
            return Ok(view);
        }
    } else {
        record = store::read(&dir.join("result.json"))?;
        count = array(&record["rows"])?.len();
        if info {
            let summary = store::run_summary(&record)?;
            record = descriptor(&record)?;
            record["summary"] = summary;
        } else if query.is_some() {
            let (lo, n, indices) = selection(query, &record, count)?;
            record["rows"] = Value::Array(array(&record["rows"])?[lo..lo + n].to_vec());
            record["outputs"] = Value::Array(
                indices
                    .iter()
                    .map(|i| {
                        let mut o = record["outputs"][*i].clone();
                        for k in ["scores", "labels"] {
                            o[k] = Value::Array(
                                array(&o[k])?
                                    .get(lo..lo + n)
                                    .ok_or_else(|| internal("Truncated recording"))?
                                    .to_vec(),
                            );
                        }
                        Ok(o)
                    })
                    .collect::<ApiResult<_>>()?,
            );
            record["output_indices"] = json!(indices);
            record["row_offset"] = json!(lo);
            return Ok(record);
        } else {
            return Ok(record);
        }
    }
    dimensions(&record, count)?;
    record["row_count"] = json!(count);
    Ok(record)
}
pub fn migrate(data: &Path, dataset: &market::Dataset) -> ApiResult<Value> {
    let root = data.join("runs");
    let mut migrated = Vec::new();
    let mut existing = 0;
    for (id, dir) in store::dirs(&root, "r-")? {
        if available(&dir)? {
            let verified = read(&root, &id, false, None)?;
            if dir.join("result.json").is_file()
                && store::read(&dir.join("result.json"))? != verified
            {
                return Err(internal("Legacy and Parquet recordings differ"));
            }
            existing += 1;
            continue;
        }
        let record = store::read(&dir.join("result.json"))?;
        if record["id"] != json!(id) {
            return Err(internal("Run ID differs from directory"));
        }
        publish(&dir, data, &record, dataset)?;
        migrated.push(id);
    }
    Ok(json!({"migrated":migrated,"already_verified":existing}))
}
