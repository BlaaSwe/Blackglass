use crate::{internal, market::FIELDS, ApiResult};
use parquet::{
    basic::{Compression, Encoding, Type as Physical, ZstdLevel},
    column::reader::ColumnReader,
    data_type::{DoubleType, Int64Type},
    file::{
        metadata::KeyValue,
        properties::WriterProperties,
        reader::{FileReader, RowGroupReader, SerializedFileReader},
        writer::{SerializedColumnWriter, SerializedFileWriter},
    },
    schema::{parser::parse_message_type, types::ColumnPath},
};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    fs::{self, File},
    io,
    path::{Path, PathBuf},
    sync::Arc,
};

pub const GROUP: usize = 4096;
const SCHEMA: &str = "message candles { REQUIRED INT64 time; OPTIONAL DOUBLE open; OPTIONAL DOUBLE high; OPTIONAL DOUBLE low; OPTIONAL DOUBLE close; OPTIONAL DOUBLE volume; }";
pub type Prices = HashMap<String, Vec<Option<f64>>>;

pub struct Tape {
    pub start: i64,
    pub step: i64,
    pub source: Value,
    pub revision: String,
    pub columns: Prices,
}

fn checksum(start: i64, step: i64, revision: &str, source: &str, columns: &Prices) -> String {
    let mut sha = Sha256::new();
    if step == 3600 {
        sha.update(b"quant-lab-spot-v1\0");
    } else {
        sha.update(b"quant-lab-spot-v2\0");
        sha.update(step.to_le_bytes());
    }
    sha.update(revision.as_bytes());
    sha.update(start.to_le_bytes());
    sha.update(source.as_bytes());
    sha.update([0]);
    for key in FIELDS {
        for value in &columns[key] {
            if let Some(value) = value {
                sha.update([1]);
                sha.update(value.to_le_bytes());
            } else {
                sha.update([0]);
            }
        }
    }
    format!("{:x}", sha.finalize())
}

pub fn read_times(group: &dyn RowGroupReader, column: usize, n: usize) -> ApiResult<Vec<i64>> {
    let ColumnReader::Int64ColumnReader(mut reader) =
        group.get_column_reader(column).map_err(internal)?
    else {
        return Err(internal("Expected INT64 time"));
    };
    let mut data = Vec::with_capacity(n);
    if reader
        .read_records(n, None, None, &mut data)
        .map_err(internal)?
        != (n, n, n)
    {
        return Err(internal("Incomplete Parquet clock"));
    }
    Ok(data)
}

pub fn read_floats(
    group: &dyn RowGroupReader,
    column: usize,
    n: usize,
) -> ApiResult<Vec<Option<f64>>> {
    let ColumnReader::DoubleColumnReader(mut reader) =
        group.get_column_reader(column).map_err(internal)?
    else {
        return Err(internal("Expected DOUBLE values"));
    };
    let mut data = Vec::with_capacity(n);
    let mut defs = Vec::with_capacity(n);
    let (records, values, levels) = reader
        .read_records(n, Some(&mut defs), None, &mut data)
        .map_err(internal)?;
    if records != n
        || levels != n
        || defs.len() != n
        || defs.iter().filter(|d| **d == 1).count() != values
    {
        return Err(internal("Incomplete nullable Parquet column"));
    }
    let mut data = data.into_iter();
    defs.iter()
        .map(|d| match d {
            0 => Ok(None),
            1 => data
                .next()
                .map(Some)
                .ok_or_else(|| internal("Missing Parquet value")),
            _ => Err(internal("Invalid Parquet definition level")),
        })
        .collect()
}

pub fn read(path: &Path) -> ApiResult<Tape> {
    read_file(File::open(path).map_err(internal)?)
}

pub(crate) fn read_file(file: File) -> ApiResult<Tape> {
    let file = SerializedFileReader::new(file).map_err(internal)?;
    let meta = file.metadata().file_metadata();
    let rows = meta.num_rows();
    let desc = meta.schema_descr();
    if !(1..=1_000_000).contains(&rows) || desc.num_columns() != 6 {
        return Err(internal("Invalid spot Parquet dimensions"));
    }
    for (i, key) in std::iter::once("time").chain(FIELDS).enumerate() {
        let col = desc.column(i);
        if col.path().string() != key
            || col.max_rep_level() != 0
            || col.max_def_level() != if i == 0 { 0 } else { 1 }
            || col.physical_type()
                != if i == 0 {
                    Physical::INT64
                } else {
                    Physical::DOUBLE
                }
        {
            return Err(internal(format!("Unexpected spot Parquet column {key}")));
        }
    }
    let metadata_value = |key| {
        meta.key_value_metadata()
            .and_then(|v| v.iter().find(|f| f.key == key))
    };
    let field = |key| {
        metadata_value(key)
            .and_then(|f| f.value.as_deref())
            .ok_or_else(|| internal(format!("Missing Parquet metadata {key}")))
    };
    let revision = field("quant_lab.revision")?.to_owned();
    if revision.len() != 64
        || !revision
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
    {
        return Err(internal("Invalid spot revision"));
    }
    let raw_source = field("quant_lab.source")?;
    let start: i64 = field("quant_lab.start")?.parse().map_err(internal)?;
    let step = if metadata_value("quant_lab.step").is_some() {
        field("quant_lab.step")?.parse().map_err(internal)?
    } else {
        3600
    };
    if !matches!(step, 300 | 3600)
        || start.rem_euclid(step) != 0
        || start.checked_add((rows - 1) * step).is_none()
    {
        return Err(internal("Invalid spot Parquet clock"));
    }
    let source = serde_json::from_str(raw_source).map_err(internal)?;
    let mut columns: Prices = FIELDS
        .iter()
        .map(|k| (k.to_string(), Vec::with_capacity(rows as usize)))
        .collect();
    let mut offset = 0;
    for i in 0..file.num_row_groups() {
        let g = file.get_row_group(i).map_err(internal)?;
        let n = usize::try_from(g.metadata().num_rows()).map_err(internal)?;
        if n == 0 || n > rows as usize - offset {
            return Err(internal("Invalid spot row group"));
        }
        let time = read_times(&*g, 0, n)?;
        if time
            .iter()
            .enumerate()
            .any(|(i, t)| *t != start + (offset + i) as i64 * step)
        {
            return Err(internal("Discontinuous spot Parquet clock"));
        }
        for (c, k) in FIELDS.iter().enumerate() {
            columns
                .get_mut(*k)
                .unwrap()
                .extend(read_floats(&*g, c + 1, n)?);
        }
        offset += n;
    }
    if offset != rows as usize
        || checksum(start, step, &revision, raw_source, &columns) != field("quant_lab.sha256")?
    {
        return Err(internal("Spot Parquet payload checksum mismatch"));
    }
    Ok(Tape {
        start,
        step,
        source,
        revision,
        columns,
    })
}

pub fn write_floats(
    column: &mut SerializedColumnWriter<'_>,
    values: &[Option<f64>],
) -> ApiResult<()> {
    let defs: Vec<_> = values.iter().map(|v| i16::from(v.is_some())).collect();
    let present: Vec<_> = values.iter().flatten().copied().collect();
    column
        .typed::<DoubleType>()
        .write_batch(&present, Some(&defs), None)
        .map_err(internal)?;
    Ok(())
}

fn write(
    file: File,
    start: i64,
    step: i64,
    revision: &str,
    source: &Value,
    columns: &Prices,
) -> ApiResult<()> {
    let source = serde_json::to_string(source).map_err(internal)?;
    let seal = checksum(start, step, revision, &source, columns);
    let mut metadata = vec![
        KeyValue::new("quant_lab.start".into(), start.to_string()),
        KeyValue::new("quant_lab.revision".into(), revision.to_string()),
        KeyValue::new("quant_lab.source".into(), source),
        KeyValue::new("quant_lab.sha256".into(), seal),
    ];
    if step != 3600 {
        metadata.push(KeyValue::new("quant_lab.step".into(), step.to_string()));
    }
    let mut props = WriterProperties::builder()
        .set_dictionary_enabled(false)
        .set_compression(Compression::ZSTD(ZstdLevel::try_new(1).map_err(internal)?))
        .set_column_encoding(ColumnPath::from("time"), Encoding::DELTA_BINARY_PACKED)
        .set_key_value_metadata(Some(metadata));
    for k in FIELDS {
        props = props.set_column_encoding(ColumnPath::from(k), Encoding::BYTE_STREAM_SPLIT);
    }
    let schema = Arc::new(parse_message_type(SCHEMA).map_err(internal)?);
    let mut writer =
        SerializedFileWriter::new(file, schema, Arc::new(props.build())).map_err(internal)?;
    for (i, chunk) in columns["close"].chunks(GROUP).enumerate() {
        let base = i * GROUP;
        let times: Vec<_> = (base..base + chunk.len())
            .map(|r| start + r as i64 * step)
            .collect();
        let mut group = writer.next_row_group().map_err(internal)?;
        let mut col = group.next_column().map_err(internal)?.unwrap();
        col.typed::<Int64Type>()
            .write_batch(&times, None, None)
            .map_err(internal)?;
        col.close().map_err(internal)?;
        for k in FIELDS {
            let mut col = group.next_column().map_err(internal)?.unwrap();
            write_floats(&mut col, &columns[k][base..base + chunk.len()])?;
            col.close().map_err(internal)?;
        }
        group.close().map_err(internal)?;
    }
    writer
        .into_inner()
        .map_err(internal)?
        .sync_all()
        .map_err(internal)
}

// Linking the staged inode keeps a revision immutable even when two lab processes pin it.
pub fn pin(
    data: &Path,
    revision: &str,
    start: i64,
    step: i64,
    source: &Value,
    columns: &Prices,
) -> ApiResult<PathBuf> {
    let dir = data.join("market-tapes");
    fs::create_dir_all(&dir).map_err(internal)?;
    let path = dir.join(format!("{revision}.parquet"));
    let verify = |path: &Path| -> ApiResult<()> {
        let tape = read(path)?;
        if tape.revision != revision
            || tape.start != start
            || tape.step != step
            || tape.source != *source
            || tape.columns != *columns
        {
            return Err(internal(
                "Pinned spot tape differs from the evaluated archive",
            ));
        }
        Ok(())
    };
    if path.exists() {
        verify(&path)?;
        return Ok(path);
    }
    let tmp = dir.join(format!(".{}.tmp", crate::store::token()));
    let result = (|| {
        // A concurrent refresh may already have advanced the active file.
        let linked = match fs::hard_link(data.join("market.parquet"), &tmp) {
            Ok(()) => {
                let active = read(&tmp)?;
                if active.revision == revision {
                    if active.start != start
                        || active.step != step
                        || active.source != *source
                        || active.columns != *columns
                    {
                        return Err(internal(
                            "Active spot tape differs from its evaluated revision",
                        ));
                    }
                    true
                } else {
                    fs::remove_file(&tmp).map_err(internal)?;
                    false
                }
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => false,
            Err(e) => return Err(internal(e)),
        };
        if !linked {
            let f = File::create_new(&tmp).map_err(internal)?;
            write(f, start, step, revision, source, columns)?;
            verify(&tmp)?;
        }
        match fs::hard_link(&tmp, &path) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => verify(&path),
            Err(e) => Err(internal(e)),
        }
    })();
    let _ = fs::remove_file(&tmp);
    result.map(|_| path)
}
