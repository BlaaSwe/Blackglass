//! Read the same UTC bar and settlement columns used by the experiment cache.
use crate::replay::{Bar, Funding, Tape};
use parquet::file::reader::{FileReader, SerializedFileReader};
use parquet::record::Field;
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::fs::File;
use std::io::{self, Seek};

#[derive(Deserialize)]
struct Grid {
    instrument: String,
    start_ms: i64,
    end_ms: i64,
    step_ms: i64,
}

pub fn read(path: &str) -> Result<(Tape, String), String> {
    let error = |e: io::Error| format!("{path}: {e}");
    let mut handle = File::open(path).map_err(error)?;
    let mut digest = Sha256::new();
    io::copy(&mut handle, &mut digest).map_err(error)?;
    handle.rewind().map_err(error)?;
    let file = SerializedFileReader::new(handle).map_err(|e| e.to_string())?;
    let meta = file.metadata().file_metadata();
    let hdr = meta
        .key_value_metadata()
        .into_iter()
        .flatten()
        .find(|kv| kv.key == "quant.tape.v1")
        .and_then(|kv| kv.value.as_deref())
        .ok_or("Expected a Quant Lab USD-M Parquet tape")?;
    let grid: Grid = serde_json::from_str(hdr).map_err(|e| e.to_string())?;
    if !(1..=2_000_000).contains(&meta.num_rows()) {
        return Err("Invalid perpetual tape row count".into());
    }
    let fields: HashMap<_, _> = meta
        .schema_descr()
        .columns()
        .iter()
        .enumerate()
        .map(|(i, f)| (f.name(), i))
        .collect();
    let index = |name: &str| {
        fields
            .get(name)
            .copied()
            .ok_or_else(|| format!("Missing tape column {name}"))
    };
    let time = index("time_ms")?;
    let event = index("is_funding")?;
    let names = [
        "trade_open",
        "trade_high",
        "trade_low",
        "trade_close",
        "mark_open",
        "mark_high",
        "mark_low",
        "mark_close",
        "volume",
        "interval_hours",
        "rate",
        "settlement_mark",
    ];
    let cols = names
        .iter()
        .map(|name| {
            Ok((
                index(name)?,
                fields.get(format!("{name}.i64").as_str()).copied(),
            ))
        })
        .collect::<Result<Vec<_>, String>>()?;
    let mut tape = Tape {
        instrument: grid.instrument,
        start_ms: grid.start_ms,
        end_ms: grid.end_ms,
        step_ms: grid.step_ms,
        bars: vec![],
        funding: vec![],
    };
    for row in file.get_row_iter(None).map_err(|e| e.to_string())? {
        let row = row.map_err(|e| e.to_string())?.into_columns();
        let stamp = match row[time].1 {
            Field::Long(n) => n,
            _ => return Err("Invalid UTC millisecond value".into()),
        };
        let number = |i: usize| -> Result<Option<f64>, String> {
            let (col, integers) = cols[i];
            let mut field = &row[col].1;
            if let Some(other) = integers {
                if row[other].1 != Field::Null {
                    if *field != Field::Null {
                        return Err("Conflicting numeric tape columns".into());
                    }
                    field = &row[other].1;
                }
            }
            match field {
                Field::Null => Ok(None),
                Field::Double(n) if n.is_finite() => Ok(Some(*n)),
                Field::Long(n) => Ok(Some(*n as f64)),
                _ => Err(format!("Invalid {} in perpetual tape", names[i])),
            }
        };
        let required =
            |i| number(i)?.ok_or_else(|| format!("Missing {} in perpetual tape", names[i]));
        match row[event].1 {
            Field::Byte(0) => tape.bars.push(Bar {
                open_ms: stamp,
                trade: [required(0)?, required(1)?, required(2)?, required(3)?],
                mark: [required(4)?, required(5)?, required(6)?, required(7)?],
                volume: required(8)?,
            }),
            Field::Byte(1) => tape.funding.push(Funding {
                time_ms: stamp,
                interval_hours: required(9)?,
                rate: required(10)?,
                settlement_mark: number(11)?,
            }),
            _ => return Err("Invalid perpetual event type".into()),
        }
    }
    Ok((tape, format!("{:x}", digest.finalize())))
}
