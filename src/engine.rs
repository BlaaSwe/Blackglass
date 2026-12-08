//! Evaluate market series on the original UTC grid. Missing observations stay missing.
use serde::Deserialize;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::ops::Range;

pub const STUDY_FIELDS: [&str; 12] = ["atr14", "ny_move", "ny_band", "rolling_move", "rolling_band", "ny_ready", "always_ready", "clock_ready", "ny_range_high", "ny_range_low", "liquidity_range_high", "liquidity_range_low"];

pub type Series = Vec<Option<f64>>;
pub type Columns = HashMap<String, Series>;

pub fn valid_market_id(id: &str) -> bool {
    let alnum = |c: u8| c.is_ascii_lowercase() || c.is_ascii_digit();
    id.len() <= 48
        && id.as_bytes().first().copied().is_some_and(alnum)
        && id.bytes().all(|c| alnum(c) || c == b'-' || c == b'_')
}

pub struct MarketSeries<'a> {
    // Index in the secondary tape at primary index 0. Both clocks use the same timeframe.
    pub offset: i64,
    pub columns: &'a Columns,
    pub gap_prefix: &'a [u32],
}

impl MarketSeries<'_> {
    fn index(&self, index: usize) -> Option<usize> {
        usize::try_from((index as i64).checked_add(self.offset)?).ok()
    }

    fn read(&self, index: usize, field: &str) -> Option<f64> {
        self.columns.get(field)?.get(self.index(index)?).copied().flatten()
    }

    fn has_gap(&self, first: usize, last: usize) -> bool {
        match (self.index(first), self.index(last)) {
            (Some(a), Some(b)) if b < self.gap_prefix.len().saturating_sub(1) => {
                self.gap_prefix[a] != self.gap_prefix[b + 1]
            }
            _ => true,
        }
    }
}

#[derive(Debug)]
pub struct Evaluation {
    pub values: HashMap<String, Series>,
    pub lookahead: HashMap<String, usize>,
    pub decision_lookahead: HashMap<String, usize>,
}

fn param(key: &str, label: &str, default: f64, min: f64, max: f64, step: f64) -> Value {
    json!({ "key":key, "label":label, "default":default, "min":min, "max":max, "step":step })
}

pub fn catalog() -> Value {
    let node = |op: &str,
                name: &str,
                group: &str,
                inputs: &[&str],
                params: Value,
                description: &str| {
        json!({ "op":op, "name":name, "group":group, "inputs":inputs, "params":params, "description":description })
    };
    let window = || json!([param("window", "Window (bars)", 4., 1., 1441., 1.)]);
    let wide_window = || param("window", "Window (bars)", 4., 1., 2883., 1.);
    let radius = || json!([param("radius", "Radius (bars)", 4., 0., 720., 1.)]);
    let series = &["Series"];
    let pair = &["Left", "Right"];
    Value::Array(vec![
        node("source","Market series","Inputs",&[],json!([{"key":"field","label":"Field","default":"close","choices":["open","high","low","close","volume"]}]),"Read a recorded OHLCV field for the completed bar."),
        node("market_source","Other market series","Inputs",&[],json!([{"key":"dataset_id","label":"Market","type":"dataset_id","default":"btc-spot-1h"},{"key":"field","label":"Field","default":"close","choices":["open","high","low","close","volume"]}]),"Read a market field at the same UTC bar close. The timeframe must match the primary market. Missing bars stay missing."),
        node("study_input","Intraday study input","Inputs",&[],json!([{"key":"field","label":"Field","default":"ny_band","choices":STUDY_FIELDS}]),"Read a pinned 5-minute input: causal band, calendar eligibility or Wilder ATR. Requires the BTC 5m study tape."),
        node("const","Constant","Inputs",&[],json!([param("value","Value",1.,-1e12,1e12,0.01)]),"Use the same finite numeric value at every index."),
        node("shift","Shift","Time",series,json!([param("bars","Offset (bars)",1.,-1441.,1441.,1.)]),"Read the input at t + offset. A positive offset reads a future bar."),
        node("mean","Rolling mean","Windows",series,json!([wide_window(),{"key":"summation","label":"Summation","default":"stable","choices":["stable","ordered"]}]),"Average the last window bars including the current bar. Ordered summation reproduces left-to-right arithmetic."),
        node("std","Rolling standard deviation","Windows",series,window(),"Population standard deviation of the last window bars."),
        node("min","Rolling minimum","Windows",series,json!([wide_window()]),"Lowest value in the last window bars."),
        node("max","Rolling maximum","Windows",series,json!([wide_window()]),"Highest value in the last window bars."),
        node("ema","Exponential moving average","Filters",series,window(),"Trailing EMA with alpha = 2/(window+1). Seed at the first observation after a gap and emit after a full window."),
        node("adjusted_rma","Adjusted Wilder average","Filters",series,json!([wide_window()]),"Trailing RMA with alpha=1/window, adjusted weights, and a full observation warm-up. Missing bars emit no value; elapsed bars still decay the weights."),
        node("exponential_accumulator","Exponential accumulator","Filters",series,json!([param("kappa","Decay per bar",0.1,0.000001,10.,0.01)]),"Return kappa times the exponentially decayed sum. A missing input resets state; the next valid observation seeds it. Discrete filter, not a fitted point process."),
        node("rolling_quantile","Rolling quantile","Windows",series,json!([wide_window(),param("quantile","Quantile",0.95,0.,1.,0.01)]),"Trailing full window including the current value; linearly interpolated empirical quantile."),
        node("sample_on_event","Sample on event","Logic",&["Value","Event"],json!([]),"Capture the value on a nonzero event and hold it. Missing event means no update; a missing value on an event clears it."),
        node("latch_until_reset","Latch until reset","Logic",&["Update","Reset"],json!([]),"Start at zero; a finite update changes the value, a missing update holds it, and a nonzero reset takes priority and returns zero."),
        node("tri","Centered triangular average","Filters",series,radius(),"Weighted mean from tâˆ’radius to t+radius with weights increasing toward the center."),
        node("gauss","Centered Gaussian average","Filters",series,radius(),"Finite symmetric Gaussian average with standard deviation max(0.5, radius/2) in bars."),
        node("efficiency","Trend efficiency","Windows",series,window(),"Absolute net change divided by the sum of absolute changes in the trailing window. A flat path scores zero."),
        node("zscore","Rolling z-score","Windows",series,window(),"Current value minus the trailing mean, divided by the population standard deviation. A constant window has no z-score."),
        node("corr","Rolling correlation","Windows",pair,window(),"Pearson correlation of two complete trailing windows. A constant input gives no correlation."),
        node("rank","Rolling percentile rank","Windows",series,window(),"Percentile of the current value in its trailing window, from 0 to 100. Ties use their average rank. A singleton scores 50."),
        node("rsi","Wilder RSI","Filters",series,window(),"Relative strength index over smoothed gains and losses. Seed with the first window changes after a gap. A completely flat series scores 50."),
        node("pct","Percent change","Math",&["Value","Base"],json!([]),"Calculate 100 Ã— (value / base âˆ’ 1)."),
        node("scale","Scale","Math",series,json!([param("factor","Factor",1.,-1e12,1e12,0.01)]),"Multiply the series by a constant."),
        node("add","Add","Math",pair,json!([]),"Add the two inputs."),
        node("sub","Subtract","Math",pair,json!([]),"Subtract the right input from the left."),
        node("mul","Multiply","Math",pair,json!([]),"Multiply the two inputs."),
        node("div","Divide","Math",pair,json!([]),"Divide the left input by the right. A zero denominator has no value."),
        node("abs","Absolute value","Math",series,json!([]),"Take the absolute value of each observation."),
        node("gt","Greater than","Logic",pair,json!([]),"Return 1 if left is greater than right, otherwise 0."),
        node("and","Both true","Logic",pair,json!([]),"Return 1 if both inputs are nonzero, otherwise 0."),
        node("or","Either true","Logic",pair,json!([]),"Return 1 if either input is nonzero, otherwise 0."),
        node("where","Choose by condition","Logic",&["Condition","If true","If false"],json!([]),"Choose the first branch for a nonzero condition and the second for zero."),
        node("threshold","Three-way threshold","Logic",series,json!([param("band","Neutral band",0.10,0.,1e12,0.01)]),"Return +1 above the band, âˆ’1 below its negative, and 0 inside or on the boundaries."),
        node("shape_dtw","Anchored shape DTW","Research shapes",pair,
             json!([param("window","Path length (bars)",24.,2.,128.,1.),param("radius","Maximum warp (bars)",4.,0.,32.,1.),param("floor","RMS floor",0.0003,0.000000001,1e6,0.0001)]),
             "Anchor both trailing paths at their first observation, scale by their own RMS movement, then score their band-constrained DTW alignment. A gap stays missing."),
        node("candle_dtw","OHLC + volume DTW","Research shapes",&["A open","A high","A low","A close","A volume","B open","B high","B low","B close","B volume"],
             json!([param("window","Path length (bars)",24.,2.,128.,1.),param("radius","Maximum warp (bars)",4.,0.,32.,1.),param("floor","RMS floor",0.0003,0.000000001,1e6,0.0001)]),
             "Joint five-channel DTW with one shared alignment. Connect log OHLCV series or other pretransformed channels. Equal channel weights. No fitting or historical prototype selection."),
        node("vmd_vintage","Trailing VMD vintage projection","Research decomposition",series,
             json!([param("window","Samples per fit (even)",144.,16.,256.,2.),param("stride","Hours per fitted sample",4.,1.,24.,1.),
                    param("cadence","Refit every N source hours",12.,1.,168.,1.),param("phase","Archive index phase",11.,0.,167.,1.),
                    param("alpha","Bandwidth penalty",2000.,1.,100000.,1.),param("at","Read N samples inside the vintage",0.,0.,255.,1.),
                    param("delta","Subtract N samples earlier in same fit",0.,0.,255.,1.),
                    {"key":"measure","label":"Projection","default":"slow","choices":["slow","middle","fast","residual","slow_middle","oscillation","iterations"]}]),
             "3-mode DC VMD, trailing complete data only. Project fixed frequency bands, residual, or a difference inside the same vintage. Every output is stamped at the fit decision, never the older projected sample. Capped fits abstain."),
        node("campaign","Volatility-locked campaign","Research sizing",&["Price","Entry side","Keep permission","Log-volatility","Requested size"],
             json!([param("timeout","Maximum bars held",120.,1.,1441.,1.),param("multiple","Trailing log-volatility stop",1.,0.01,100.,0.01),
                    {"key":"output","label":"Output","default":"request","choices":["request","reason"]}]),
             "Independent signed position request or exit code: 1 permission lost, 2 trailing stop, 3 timeout, 4 price unavailable. Size and stop width freeze at entry; no same-bar reentry. Not an exchange fill."),
        node("triple_barrier","Triple-barrier first touch","Targets",&["Entry close","High","Low"],
             json!([param("horizon","Horizon (bars)",4.,1.,720.,1.),param("up","Upper barrier (%)",1.,0.000001,10000.,0.01),param("down","Lower barrier (%)",1.,0.000001,99.999999,0.01)]),
             "Look at subsequent bars. Return +1 on the first upper touch, âˆ’1 on the first lower touch, and 0 if neither touches by expiry. A same-bar double touch or missing data before resolution gives no label. Replay uses the full horizon as the availability delay."),
    ])
}

// These scalar kernels are emitted by the formula compiler. The visual operator
// catalog stays focused on user-facing building blocks.
fn formula_primitive(op: &str) -> Option<Value> {
    let arity = match op {
        "_fx_missing" => 0,
        "_fx_tanh" | "_fx_log" | "_fx_exp" | "_fx_sqrt" | "_fx_not" | "_fx_sign" => 1,
        "_fx_pow" | "_fx_signed_pow" | "_fx_minimum" | "_fx_maximum" | "_fx_lt" | "_fx_le"
        | "_fx_ge" | "_fx_eq" | "_fx_ne" => 2,
        "_fx_clip" => 3,
        _ => return None,
    };
    Some(json!({"inputs":vec!["series";arity],"params":[]}))
}

#[derive(Deserialize)]
struct Node {
    id: String,
    op: String,
    #[serde(default)]
    inputs: Vec<String>,
    #[serde(default)]
    params: Map<String, Value>,
}

#[derive(Deserialize)]
struct Output {
    node: String,
    #[serde(default)]
    band: Option<f64>,
}

#[derive(Deserialize)]
struct Graph {
    version: u64,
    nodes: Vec<Node>,
    #[serde(default)]
    outputs: Vec<Output>,
}

fn prepare(node: &mut Node, definition: &Value) -> Result<(), String> {
    let inputs = definition["inputs"].as_array().unwrap().len();
    if node.inputs.len() != inputs {
        return Err(format!("{} needs {inputs} input(s).", node.id));
    }
    let fields = definition["params"].as_array().unwrap();
    for key in node.params.keys() {
        if !fields.iter().any(|f| f["key"].as_str() == Some(key)) {
            return Err(format!("Unknown parameter '{key}' on {}.", node.id));
        }
    }
    for field in fields {
        let key = field["key"].as_str().unwrap();
        let value = node
            .params
            .entry(key)
            .or_insert_with(|| field["default"].clone());
        if let Some(choices) = field["choices"].as_array() {
            if !choices.contains(value) {
                return Err(format!("Unknown {key} on {}.", node.id));
            }
        } else if field["type"] == "dataset_id" {
            if !value.as_str().is_some_and(valid_market_id) {
                return Err(format!("Invalid market id on {}.", node.id));
            }
        } else {
            let x = value
                .as_f64()
                .filter(|x| x.is_finite())
                .ok_or_else(|| format!("{key} on {} must be a finite number.", node.id))?;
            if x < field["min"].as_f64().unwrap()
                || x > field["max"].as_f64().unwrap()
                || (field["step"].as_f64() == Some(1.) && x.fract() != 0.)
            {
                return Err(format!(
                    "Invalid {key} on {}. Expected {} through {}{}.",
                    node.id,
                    field["min"],
                    field["max"],
                    if field["step"].as_f64() == Some(1.) {
                        " in whole bars"
                    } else {
                        ""
                    }
                ));
            }
        }
    }
    Ok(())
}

fn visit(
    i: usize,
    nodes: &[Node],
    index: &HashMap<String, usize>,
    states: &mut [u8],
    ordered: &mut Vec<usize>,
) -> Result<(), String> {
    match states[i] {
        1 => return Err(format!("Cycle detected at {}.", nodes[i].id)),
        2 => return Ok(()),
        _ => {}
    }
    states[i] = 1;
    for upstream in &nodes[i].inputs {
        let &j = index
            .get(upstream)
            .ok_or_else(|| format!("{} refers to missing input '{upstream}'.", nodes[i].id))?;
        visit(j, nodes, index, states, ordered)?;
    }
    states[i] = 2;
    ordered.push(i);
    Ok(())
}

fn finite(x: f64) -> Option<f64> {
    x.is_finite().then_some(x)
}

// Latest offsets remain signed here. A lag followed by a lead can still be causal.
// The lower bound for an EMA covers its required warm-up; earlier EMA state resets at gaps.
type Support = Option<(isize, isize)>;

fn vintage_params(node:&Node) -> crate::vmd::Params {
    let v=|k:&str| node.params[k].as_f64().unwrap();
    crate::vmd::Params{width:v("window") as usize,stride:v("stride") as usize,cadence:v("cadence") as usize,phase:v("phase") as usize,
                       alpha:v("alpha"),at:v("at") as usize,delta:v("delta") as usize}
}

fn support(node: &Node, previous: &HashMap<String, Support>) -> Support {
    if matches!(node.op.as_str(), "source" | "study_input" | "market_source") {
        return Some((0, 0));
    }
    support_inputs(node, |id| previous[id])
}

fn support_inputs(node: &Node, get: impl Fn(&str) -> Support) -> Support {
    if node.op == "triple_barrier" {
        let h = node.params["horizon"].as_f64().unwrap() as isize;
        return node
            .inputs
            .iter()
            .enumerate()
            .filter_map(|(i, id)| {
                get(id).map(|(lo, hi)| if i == 0 { (lo, hi) } else { (lo + 1, hi + h) })
            })
            .reduce(|(a, b), (c, d)| (a.min(c), b.max(d)));
    }
    let (low, high) = node
        .inputs
        .iter()
        .filter_map(|s| get(s))
        .reduce(|(a, b), (c, d)| (a.min(c), b.max(d)))?;
    let setting = |key: &str| node.params[key].as_f64().unwrap() as isize;
    Some(match node.op.as_str() {
        "shift" => (low + setting("bars"), high + setting("bars")),
        "tri" | "gauss" => (low - setting("radius"), high + setting("radius")),
        "mean" | "std" | "min" | "max" | "ema" | "efficiency" | "corr" | "zscore" | "rank" => {
            (low + 1 - setting("window"), high)
        }
        "rolling_quantile" | "adjusted_rma" => (low + 1 - setting("window"), high),
        "rsi" => (low - setting("window"), high),
        "shape_dtw" | "candle_dtw" => (low + 1 - setting("window"), high),
        "vmd_vintage" => (low - crate::vmd::required(vintage_params(node)) as isize, high),
        _ => (low, high),
    })
}

fn windows(
    op: &str,
    src: &[Option<f64>],
    right: Option<&[Option<f64>]>,
    width: usize,
    radius: usize,
) -> Series {
    let mut result = vec![None; src.len()];
    if width > src.len() {
        return result;
    }
    let weights: Vec<f64> = match op {
        "tri" => (0..width)
            .map(|j| (radius + 1 - j.abs_diff(radius)) as f64)
            .collect(),
        "gauss" => {
            let sigma = (radius as f64 / 2.).max(0.5);
            (0..width)
                .map(|j| (-0.5 * (j.abs_diff(radius) as f64 / sigma).powi(2)).exp())
                .collect()
        }
        _ => vec![],
    };
    let weights_sum: f64 = weights.iter().sum();
    // Center before summation so a constant fractional-valued window has exactly zero variance.
    let mean_of = |v: &[Option<f64>]| {
        let origin = v[0].unwrap();
        origin
            + v.iter()
                .map(|x| (x.unwrap() - origin) / v.len() as f64)
                .sum::<f64>()
    };
    for (start, prices) in src.windows(width).enumerate() {
        if prices.iter().any(Option::is_none) {
            continue;
        }
        let values = || prices.iter().map(|p| p.unwrap());
        let value = match op {
            "mean" => mean_of(prices),
            "ordered_mean" => values().sum::<f64>() / width as f64,
            "std" | "zscore" => {
                let mean = mean_of(prices);
                let sd = (values().map(|x| (x - mean).powi(2)).sum::<f64>() / width as f64).sqrt();
                if op == "std" {
                    sd
                } else {
                    (prices[width - 1].unwrap() - mean) / sd
                }
            }
            "min" => values().fold(f64::INFINITY, f64::min),
            "max" => values().fold(f64::NEG_INFINITY, f64::max),
            "rank" => {
                let current = prices[width - 1].unwrap();
                let less = values().filter(|v| *v < current).count() as f64;
                let equal = values().filter(|v| *v == current).count() as f64;
                if width == 1 {
                    50.
                } else {
                    100. * (less + (equal - 1.) / 2.) / (width - 1) as f64
                }
            }
            "corr" => {
                let ys = &right.unwrap()[start..start + width];
                if ys.iter().any(Option::is_none) {
                    continue;
                }
                let mx = mean_of(prices);
                let my = mean_of(ys);
                let (mut xx, mut yy, mut xy) = (0., 0., 0.);
                for (x, y) in values().zip(ys) {
                    let (dx, dy) = (x - mx, y.unwrap() - my);
                    xx += dx * dx;
                    yy += dy * dy;
                    xy += dx * dy;
                }
                let r = xy / xx.sqrt() / yy.sqrt();
                if r.is_finite() {
                    r.clamp(-1., 1.)
                } else {
                    r
                }
            }
            "efficiency" => {
                let distance: f64 = prices
                    .windows(2)
                    .map(|p| (p[1].unwrap() - p[0].unwrap()).abs())
                    .sum();
                if distance == 0. {
                    0.
                } else {
                    (prices.last().unwrap().unwrap() - prices[0].unwrap()).abs() / distance
                }
            }
            _ => values().zip(&weights).map(|(x, w)| x * w).sum::<f64>() / weights_sum,
        };
        result[start + width - 1 - radius] = finite(value);
    }
    result
}

fn compute(
    node: &Node,
    inputs: &[&[Option<f64>]],
    columns: &Columns,
    markets: &HashMap<String, MarketSeries<'_>>,
    clock: Range<usize>,
) -> Result<Series, String> {
    let n = clock.len();
    let setting = |key: &str| node.params[key].as_f64().unwrap();
    let op = node.op.as_str();
    match op {
        "adjusted_rma" => Ok(crate::strategy::adjusted_rma(inputs[0], setting("window") as usize)),
        "exponential_accumulator" => Ok(crate::strategy::exponential_accumulator(inputs[0], setting("kappa"))),
        "rolling_quantile" => Ok(crate::strategy::rolling_quantile(inputs[0], setting("window") as usize, setting("quantile"))),
        "sample_on_event" => Ok(crate::strategy::sample_on_event(inputs[0], inputs[1])),
        "latch_until_reset" => Ok(crate::strategy::latch_until_reset(inputs[0], inputs[1])),
        "shape_dtw" | "candle_dtw" => Ok(crate::strategy::dtw(inputs,setting("window") as usize,setting("radius") as usize,setting("floor"))),
        "campaign" => Ok(crate::strategy::campaign(inputs,setting("timeout") as usize,setting("multiple"),node.params["output"].as_str().unwrap())),
        "vmd_vintage" => Ok(crate::vmd::evaluate(inputs[0],clock.start,vintage_params(node),node.params["measure"].as_str().unwrap())),
        "source" | "study_input" => {
            let field = node.params["field"].as_str().unwrap();
            let src = columns
                .get(field)
                .ok_or_else(|| format!("No '{field}' data available for {}.", node.id))?;
            Ok(src[clock].iter().map(|x| x.and_then(finite)).collect())
        }
        "market_source" => {
            let id = node.params["dataset_id"].as_str().unwrap();
            let field = node.params["field"].as_str().unwrap();
            let market = markets.get(id).ok_or_else(|| format!("No market '{id}' bound to {}.", node.id))?;
            Ok(clock.map(|i| market.read(i, field).and_then(finite)).collect())
        }
        "const" => Ok(vec![Some(setting("value")); n]),
        "_fx_missing" => Ok(vec![None; n]),
        "triple_barrier" => {
            let h = setting("horizon") as usize;
            let up = setting("up") / 100.;
            let down = setting("down") / 100.;
            Ok((0..n)
                .map(|i| {
                    let entry = inputs[0][i].filter(|p| *p > 0.)?;
                    let upper = finite(entry + entry * up)?;
                    let lower = finite(entry - entry * down)?;
                    for j in i + 1..=i + h {
                        let high = *inputs[1].get(j)?.as_ref()?;
                        let low = *inputs[2].get(j)?.as_ref()?;
                        if low <= 0.
                            || high < low
                            || columns
                                .get("close")
                                .is_some_and(|s| s[clock.start + j].and_then(finite).is_none())
                        {
                            return None;
                        }
                        match (high >= upper, low <= lower) {
                            (true, true) => return None,
                            (true, false) => return Some(1.),
                            (false, true) => return Some(-1.),
                            _ => {}
                        }
                    }
                    Some(0.)
                })
                .collect())
        }
        "shift" => {
            let bars = setting("bars") as isize;
            Ok((0..n)
                .map(|i| {
                    i.checked_add_signed(bars)
                        .and_then(|j| inputs[0].get(j).copied().flatten())
                })
                .collect())
        }
        "mean" | "std" | "min" | "max" | "efficiency" | "zscore" | "rank" | "corr" => Ok(windows(
            if op == "mean" && node.params["summation"] == "ordered" {
                "ordered_mean"
            } else {
                op
            },
            inputs[0],
            inputs.get(1).copied(),
            setting("window") as usize,
            0,
        )),
        "tri" | "gauss" => {
            let r = setting("radius") as usize;
            Ok(windows(op, inputs[0], None, 2 * r + 1, r))
        }
        "rsi" => {
            let w = setting("window") as usize;
            let (mut average_gain, mut average_loss) = (0., 0.);
            let mut last_price: Option<f64> = None;
            let mut changes = 0;
            Ok(inputs[0]
                .iter()
                .map(|&price| {
                    let change = price.zip(last_price).map(|(p, old)| p - old);
                    last_price = price;
                    let Some(change) = change else {
                        changes = 0;
                        average_gain = 0.;
                        average_loss = 0.;
                        return None;
                    };
                    changes += 1;
                    let gain = change.max(0.);
                    let loss = (-change).max(0.);
                    if changes <= w {
                        average_gain += gain / w as f64;
                        average_loss += loss / w as f64;
                        if changes < w {
                            return None;
                        }
                    } else {
                        average_gain += (gain - average_gain) / w as f64;
                        average_loss += (loss - average_loss) / w as f64;
                    }
                    if average_gain == 0. && average_loss == 0. {
                        Some(50.)
                    } else {
                        finite(100. * (average_gain / (average_gain + average_loss)))
                    }
                })
                .collect())
        }
        "ema" => {
            let w = setting("window") as usize;
            let alpha = 2. / (w as f64 + 1.);
            let mut last = None;
            let mut count = 0;
            Ok(inputs[0]
                .iter()
                .map(|p| {
                    last = p.and_then(|v| {
                        finite(last.map_or(v, |old: f64| alpha * v + (1. - alpha) * old))
                    });
                    count = if last.is_none() { 0 } else { count + 1 };
                    last.filter(|_| count >= w)
                })
                .collect())
        }
        _ => {
            let factor = node
                .params
                .get("factor")
                .and_then(Value::as_f64)
                .unwrap_or(1.);
            let band = node
                .params
                .get("band")
                .and_then(Value::as_f64)
                .unwrap_or(0.);
            Ok((0..n)
                .map(|i| {
                    let a = inputs[0][i]?;
                    let b = || inputs[1][i];
                    finite(match op {
                        "pct" => 100. * (a / b()? - 1.),
                        "scale" => a * factor,
                        "add" => a + b()?,
                        "sub" => a - b()?,
                        "mul" => a * b()?,
                        "div" => a / b()?,
                        "abs" => a.abs(),
                        "_fx_tanh" => a.tanh(),
                        "_fx_log" => a.ln(),
                        "_fx_exp" => a.exp(),
                        "_fx_sqrt" => a.sqrt(),
                        "_fx_sign" => {
                            if a == 0. {
                                0.
                            } else {
                                a.signum()
                            }
                        }
                        "_fx_not" => (a == 0.) as u8 as f64,
                        "_fx_lt" => (a < b()?) as u8 as f64,
                        "_fx_le" => (a <= b()?) as u8 as f64,
                        "_fx_ge" => (a >= b()?) as u8 as f64,
                        "_fx_eq" => (a == b()?) as u8 as f64,
                        "_fx_ne" => (a != b()?) as u8 as f64,
                        "_fx_pow" => a.powf(b()?),
                        "_fx_signed_pow" => {
                            let exponent = b()?;
                            if a == 0. {
                                if exponent < 0. {
                                    return None;
                                }
                                0.
                            } else {
                                a.signum() * a.abs().powf(exponent)
                            }
                        }
                        "_fx_minimum" => a.min(b()?),
                        "_fx_maximum" => a.max(b()?),
                        "_fx_clip" => {
                            let lower = b()?;
                            let upper = inputs[2][i]?;
                            if lower > upper {
                                return None;
                            }
                            a.clamp(lower, upper)
                        }
                        "gt" => {
                            if a > b()? {
                                1.
                            } else {
                                0.
                            }
                        }
                        "and" | "or" => {
                            let other = b()? != 0.;
                            if if op == "and" {
                                a != 0. && other
                            } else {
                                a != 0. || other
                            } {
                                1.
                            } else {
                                0.
                            }
                        }
                        "threshold" => {
                            if a > band {
                                1.
                            } else if a < -band {
                                -1.
                            } else {
                                0.
                            }
                        }
                        "where" => {
                            if a != 0. {
                                inputs[1][i]?
                            } else {
                                inputs[2][i]?
                            }
                        }
                        _ => unreachable!("operation validated against catalog"),
                    })
                })
                .collect())
        }
    }
}

// Keep intermediate indices as well as observed prices: lag(lead(x, n), n)
// can be missing at a real archive boundary even though its net offset is zero.
fn input_clock(node: &Node, needed: &Range<usize>, n: usize) -> Range<usize> {
    let setting = |k: &str| node.params[k].as_f64().unwrap() as usize;
    let (past, future) = match node.op.as_str() {
        "shift" => {
            let shift = node.params["bars"].as_f64().unwrap() as isize;
            ((-shift).max(0) as usize, shift.max(0) as usize)
        }
        "tri" | "gauss" => (setting("radius"), setting("radius")),
        "mean" | "min" | "max" | "std" | "zscore" | "rank" | "corr" | "efficiency" | "rolling_quantile" => {
            (setting("window") - 1, 0)
        }
        "triple_barrier" => (0, setting("horizon")),
        // Recursive state has no finite warm-up that guarantees an identical bit pattern.
        "ema" | "rsi" | "campaign" | "adjusted_rma" | "exponential_accumulator"
        | "sample_on_event" | "latch_until_reset" => (needed.start, 0),
        "shape_dtw" | "candle_dtw" => (setting("window") - 1, 0),
        "vmd_vintage" => (crate::vmd::required(vintage_params(node)),0),
        _ => (0, 0),
    };
    needed.start.saturating_sub(past)..(needed.end + future).min(n)
}

pub fn evaluate(graph: &Value, columns: &Columns) -> Result<Evaluation, String> {
    evaluate_window(
        graph,
        columns,
        0,
        columns.values().next().map_or(0, Vec::len),
    )
}

/// Values are indexed from the requested first bar. Lookahead is in original UTC bars.
pub fn evaluate_window(
    graph: &Value,
    columns: &Columns,
    first: usize,
    stop: usize,
) -> Result<Evaluation, String> {
    evaluate_market_window(graph, columns, &HashMap::new(), first, stop)
}

pub fn evaluate_market_window(
    graph: &Value,
    columns: &Columns,
    markets: &HashMap<String, MarketSeries<'_>>,
    first: usize,
    stop: usize,
) -> Result<Evaluation, String> {
    evaluate_grid::<false>(graph, columns, markets, first, stop)
}

/// Also count the availability of intermediate graph rows on a growing live clock.
/// For example, lead(lag(x, 1), 1) still needs a row that does not exist at decision time.
pub fn evaluate_decision_features(graph: &Value, columns: &Columns) -> Result<Evaluation, String> {
    evaluate_grid::<true>(
        graph,
        columns,
        &HashMap::new(),
        0,
        columns.values().next().map_or(0, Vec::len),
    )
}

fn evaluate_grid<const DECISION_CLOCK: bool>(
    graph: &Value,
    columns: &Columns,
    markets: &HashMap<String, MarketSeries<'_>>,
    first: usize,
    stop: usize,
) -> Result<Evaluation, String> {
    let mut graph: Graph =
        serde_json::from_value(graph.clone()).map_err(|e| format!("Invalid graph: {e}"))?;
    if graph.version != 1 {
        return Err("Unsupported graph version.".into());
    }
    if graph.nodes.len() > 96 || graph.outputs.len() > 96 {
        return Err("Use at most 96 nodes and outputs.".into());
    }
    let n = columns
        .values()
        .next()
        .ok_or("Market data has no columns.")?
        .len();
    if n == 0 || columns.values().any(|c| c.len() != n) {
        return Err("Market data columns must share a nonempty hourly grid.".into());
    }
    if first >= stop || stop > n {
        return Err("Invalid half-open evaluation window.".into());
    }
    if n > 1_000_000 || (stop - first).saturating_mul(graph.nodes.len()) > 8_000_000 {
        return Err("Graph exceeds the result size limit.".into());
    }
    let catalog = catalog();
    let definitions = catalog.as_array().unwrap();
    let mut index = HashMap::new();
    let mut work = 0usize;
    for (i, node) in graph.nodes.iter_mut().enumerate() {
        if node.id.trim().is_empty()
            || node.id.len() > 100
            || index.insert(node.id.clone(), i).is_some()
        {
            return Err(format!(
                "Missing, repeated or too-long node id '{}'.",
                node.id
            ));
        }
        let hidden = formula_primitive(&node.op);
        let def = definitions
            .iter()
            .find(|def| def["op"].as_str() == Some(&node.op))
            .or(hidden.as_ref())
            .ok_or_else(|| format!("Unknown operation '{}' on {}.", node.op, node.id))?;
        prepare(node, def)?;
        if node.op == "vmd_vintage" {
            let x=vintage_params(node);
            if x.width%2 != 0 || x.phase>=x.cadence || x.at+x.delta>=x.width ||
               x.cadence%x.stride!=0 {
                return Err("VMD requires even samples, phase below cadence, cadence divisible by stride, and projection offsets inside the fit.".into());
            }
        }
    }
    for output in &graph.outputs {
        if !index.contains_key(&output.node) {
            return Err(format!("Missing output node '{}'.", output.node));
        }
        if output.band.is_some_and(|x| !x.is_finite() || x < 0.) {
            return Err("Output bands must be finite and nonnegative.".into());
        }
    }
    let mut order = Vec::new();
    let mut states = vec![0; graph.nodes.len()];
    for i in 0..graph.nodes.len() {
        visit(i, &graph.nodes, &index, &mut states, &mut order)?;
    }
    let mut needed = vec![first..stop; graph.nodes.len()];
    let mut clocks = needed.clone();
    if first != 0 || stop != n {
        for &i in order.iter().rev() {
            clocks[i] = input_clock(&graph.nodes[i], &needed[i], n);
            for id in &graph.nodes[i].inputs {
                let parent = &mut needed[index[id]];
                parent.start = parent.start.min(clocks[i].start);
                parent.end = parent.end.max(clocks[i].end);
            }
        }
    }
    if needed.iter().map(|range| range.len()).sum::<usize>() > 8_000_000 {
        return Err("Graph exceeds the result size limit after indicator warm-up.".into());
    }
    for (node, clock) in graph.nodes.iter().zip(&clocks) {
        let cost = match node.op.as_str() {
            "mean" | "std" | "min" | "max" | "efficiency" | "corr" | "zscore" | "rank" | "rolling_quantile" => {
                node.params["window"].as_f64().unwrap() as usize
            }
            "tri" | "gauss" => 2 * node.params["radius"].as_f64().unwrap() as usize + 1,
            "triple_barrier" => node.params["horizon"].as_f64().unwrap() as usize,
            _ => 1,
        };
        work = work.saturating_add(clock.len().saturating_mul(cost));
    }
    if work > 540_000_000 {
        return Err("Graph exceeds the calculation limit. Reduce window sizes or node count.".into());
    }
    let mut strategy_work=0usize;
    for (node, clock) in graph.nodes.iter().zip(&clocks) {
        let n=clock.len();
        let budget=if node.op=="vmd_vintage" {
            let p=vintage_params(node);
            n.div_ceil(p.cadence).saturating_mul(p.width*(2*p.width+3*499))
        }else if matches!(node.op.as_str(),"shape_dtw"|"candle_dtw") {
            let w=node.params["window"].as_f64().unwrap() as usize;
            let r=node.params["radius"].as_f64().unwrap() as usize;
            n.saturating_mul(w*(2*r+1).min(w)*node.inputs.len()/2)
        }else{0};
        strategy_work=strategy_work.saturating_add(budget);
    }
    if strategy_work > 180_000_000 {
        return Err("Research-node calculation limit. Reduce the display interval, window size, refit frequency, or number of projections.".into());
    }
    // Each input edge consumes its series once, including repeated uses by one node.
    // Requested outputs keep a final reference. Without an output list, expose all nodes.
    let mut remaining = vec![usize::from(graph.outputs.is_empty()); graph.nodes.len()];
    for node in &graph.nodes {
        for id in &node.inputs {
            remaining[index[id]] += 1;
        }
    }
    for output in &graph.outputs {
        remaining[index[&output.node]] += 1;
    }
    let mut values: HashMap<String, Series> = HashMap::new();
    let mut supports = HashMap::new();
    let mut required_clocks = HashMap::new();
    let mut path_dependent = HashSet::new();
    let mut lookahead = HashMap::new();
    let mut decision_lookahead = HashMap::new();
    // Missing UTC bars invalidate a comparison across them, even when both endpoints exist.
    let mut gaps = vec![0usize; n + 1];
    if let Some(close) = columns.get("close") {
        for (i, x) in close.iter().enumerate() {
            gaps[i + 1] = gaps[i] + usize::from(x.and_then(finite).is_none());
        }
    }
    let mut source_bounds = HashMap::<&str, HashMap<&str, Support>>::new();
    for i in order {
        let node = &graph.nodes[i];
        let inputs = node
            .inputs
            .iter()
            .map(|key| {
                let offset = needed[index[key]].start;
                &values[key][clocks[i].start - offset..clocks[i].end - offset]
            })
            .collect::<Vec<_>>();
        let bounds = support(node, &supports);
        let all = compute(node, &inputs, columns, markets, clocks[i].clone())?;
        let mut data = if clocks[i] == needed[i] {
            all
        } else {
            let offset = needed[i].start - clocks[i].start;
            all[offset..offset + needed[i].len()].to_vec()
        };
        for id in &node.inputs {
            let count = &mut remaining[index[id]];
            *count -= 1;
            if *count == 0 {
                values.remove(id);
            }
        }
        let variable_support =
            matches!(node.op.as_str(), "triple_barrier" | "adjusted_rma" | "exponential_accumulator"
                | "rolling_quantile" | "sample_on_event" | "latch_until_reset")
                || node.inputs.iter().any(|id| path_dependent.contains(id));
        if variable_support {
            path_dependent.insert(node.id.clone());
        }
        if markets.is_empty() {
            // First-touch and explicit gap-aware operators enforce their own validity.
            if let Some((low, high)) = bounds.filter(|(low, high)| !variable_support && low < high && gaps[n] > 0) {
                for (i, p) in (needed[i].start..).zip(&mut data) {
                    if let (Some(a), Some(b)) =
                        (i.checked_add_signed(low), i.checked_add_signed(high))
                    {
                        if b < n && gaps[a] != gaps[b + 1] {
                            *p = None;
                        }
                    }
                }
            }
        } else {
            let clocks = match node.op.as_str() {
                "source" | "study_input" => HashMap::from([("", Some((0, 0)))]),
                "market_source" => HashMap::from([(node.params["dataset_id"].as_str().unwrap(), Some((0, 0)))]),
                _ => node.inputs.iter()
                    .flat_map(|id| source_bounds[id.as_str()].keys().copied())
                    .collect::<HashSet<_>>()
                    .into_iter()
                    .map(|source| {
                        (source, support_inputs(node, |id| source_bounds[id].get(source).copied().flatten()))
                    })
                    .collect(),
            };
            if !variable_support {
                for (&source, &range) in &clocks {
                    let Some((low, high)) = range.filter(|(low, high)| low < high) else {
                        continue;
                    };
                    for (i, value) in (needed[i].start..).zip(&mut data) {
                        let missing = match (i.checked_add_signed(low), i.checked_add_signed(high)) {
                            (Some(a), Some(b)) if b < n && source.is_empty() => gaps[a] != gaps[b + 1],
                            (Some(a), Some(b)) if b < n => markets[source].has_gap(a, b),
                            _ => false,
                        };
                        if missing {
                            *value = None;
                        }
                    }
                }
            }
            source_bounds.insert(&node.id, clocks);
        }
        let decision_delay = support(node, &required_clocks).map_or(0, |(_, end)| end.max(0));
        required_clocks.insert(node.id.clone(), Some((0, decision_delay)));
        decision_lookahead.insert(node.id.clone(), decision_delay as usize);
        let latest = if DECISION_CLOCK {
            decision_delay
        } else {
            bounds.map_or(0, |(_, end)| end.max(0))
        };
        lookahead.insert(node.id.clone(), latest as usize);
        supports.insert(node.id.clone(), bounds);
        if remaining[i] != 0 {
            values.insert(node.id.clone(), data);
        }
    }
    // A requested output can also feed a downstream node that requires extra history.
    for (id, series) in &mut values {
        if series.len() != stop - first {
            let start = first - needed[index[id]].start;
            *series = series[start..start + stop - first].to_vec();
        }
    }
    Ok(Evaluation { values, lookahead, decision_lookahead })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn signed_orders_require_materialized_intermediate_rows_and_match_causal_prefixes() {
        let market = close_data(&[100., 102., 99., 98., 104., 110., 107., 109.]);
        let graph = json!({"version":1,"nodes":[
            node("p","source",&[],json!({"field":"close"})),
            node("smooth","gauss",&["p"],json!({"radius":1})),
            node("lagged","shift",&["smooth"],json!({"bars":-1})),
            node("lag","shift",&["p"],json!({"bars":-1})),
            node("lead_lag","shift",&["lag"],json!({"bars":1})),
            node("c","const",&[],json!({"value":1})),
            node("future_constant","shift",&["c"],json!({"bars":1}))
        ]});
        let evaluated = evaluate_decision_features(&graph, &market).unwrap();
        let preview = evaluate(&graph, &market).unwrap();
        assert_eq!(preview.values, evaluated.values);
        assert_eq!(preview.decision_lookahead, evaluated.lookahead);
        assert_eq!(preview.lookahead["lead_lag"], 0);
        assert_eq!(evaluated.lookahead["smooth"], 1);
        assert_eq!(evaluated.lookahead["lead_lag"], 1);
        assert_eq!(evaluated.lookahead["future_constant"], 1);
        assert_eq!(evaluated.lookahead["lagged"], 0);
        for n in 1..=market["close"].len() {
            let prefix = HashMap::from([("close".to_owned(), market["close"][..n].to_vec())]);
            let live = evaluate(&graph, &prefix).unwrap();
            assert_eq!(
                live.values["lagged"][n - 1],
                evaluated.values["lagged"][n - 1]
            );
        }
    }

    fn node(id: &str, op: &str, inputs: &[&str], params: Value) -> Value {
        json!({"id":id,"op":op,"inputs":inputs,"params":params})
    }

    fn close_data(prices: &[f64]) -> Columns {
        HashMap::from([(
            "close".to_string(),
            prices.iter().map(|&x| Some(x)).collect(),
        )])
    }

    fn run(nodes: Vec<Value>, columns: &Columns) -> Result<Evaluation, String> {
        evaluate(&json!({"version":1,"nodes":nodes}), columns)
    }

    #[test]
    fn reproduce_original_three_btc_labels() {
        let close = close_data(&[
            60339.99, 59943.7, 60057.11, 60083., 60165.07, 60364.02, 60460.16, 60479.08, 60149.57,
            60215.77,
        ]);
        let evaluation = run(
            vec![
                node("A", "pct", &["future", "p"], json!({})),
                node("B", "pct", &["future_avg", "p"], json!({})),
                node("C", "scale", &["slope_fraction"], json!({"factor":400})),
                node("future", "shift", &["p"], json!({"bars":4})),
                node("future_avg", "mean", &["future"], json!({"window":4})),
                node("trend", "tri", &["p"], json!({"radius":4})),
                node("prior", "shift", &["trend"], json!({"bars":-1})),
                node("change", "sub", &["trend", "prior"], json!({})),
                node("slope_fraction", "div", &["change", "p"], json!({})),
                node("p", "source", &[], json!({"field":"close"})),
            ],
            &close,
        )
        .unwrap();
        for (id, expected) in [
            ("A", -0.2455933186689685),
            ("B", -0.06274433014898939),
            ("C", 0.2861916751071298),
        ] {
            assert!((evaluation.values[id][5].unwrap() - expected).abs() < 1e-10);
            assert_eq!(evaluation.lookahead[id], 4);
            assert_eq!(evaluation.values[id][6], None);
        }
    }

    #[test]
    fn other_markets_align_closes_keep_gaps_and_use_only_required_timestamps() {
        let primary = close_data(&[10., 11., 12., 13., 14., 15., 16.]);
        let mut eth = HashMap::from([("close".to_owned(), vec![Some(20.), None, Some(24.), Some(26.), Some(28.)])]);
        let graph = json!({"version":1,"nodes":[
            node("primary", "source", &[], json!({})),
            node("eth", "market_source", &[], json!({"dataset_id":"eth-usdt"})),
            node("lag", "shift", &["eth"], json!({"bars":-2})),
            node("return", "pct", &["eth","lag"], json!({})),
            node("mixed_clock", "add", &["primary","lag"], json!({}))
        ]});
        let evaluate = |columns: &Columns, first, stop| evaluate_market_window(
            &graph, &primary,
            &HashMap::from([("eth-usdt".to_owned(), MarketSeries {
                offset: -1,
                columns,
                gap_prefix: &[0, 0, 1, 1, 1, 1],
            })]),
            first, stop,
        ).unwrap();
        let full = evaluate(&eth, 0, 7);
        assert_eq!(full.values["eth"], [None, Some(20.), None, Some(24.), Some(26.), Some(28.), None]);
        assert_eq!(full.values["return"][3], None);
        assert!((full.values["return"][5].unwrap() - 100. / 6.).abs() < 1e-12);
        assert_eq!(full.values["mixed_clock"][3], Some(33.));
        assert!(full.decision_lookahead.values().all(|v| *v == 0));
        let narrow = evaluate(&eth, 3, 5);
        for (id, values) in &narrow.values {
            assert_eq!(values, &full.values[id][3..5]);
        }
        eth.get_mut("close").unwrap()[4] = Some(999.);
        assert_eq!(narrow.values, evaluate(&eth, 3, 5).values);
    }

    #[test]
    fn signed_offsets_cancel_without_using_future_information() {
        let result = run(
            vec![
                node("p", "source", &[], json!({})),
                node("lag", "shift", &["p"], json!({"bars":-4})),
                node("lead", "shift", &["lag"], json!({"bars":2})),
                node("avg", "tri", &["lag"], json!({"radius":2})),
                node("constant", "const", &[], json!({})),
                node("adjusted", "add", &["lag", "constant"], json!({})),
                node("shifted", "shift", &["adjusted"], json!({"bars":3})),
                node("future", "shift", &["lag"], json!({"bars":5})),
            ],
            &close_data(&[1., 2., 3., 4., 5., 6., 7., 8., 9.]),
        )
        .unwrap();
        assert_eq!(result.lookahead["future"], 1);
        for id in ["lag", "lead", "avg", "shifted"] {
            assert_eq!(result.lookahead[id], 0);
        }
        assert_eq!(result.values["lead"][4], Some(3.));
        assert_eq!(result.values["avg"][6], Some(3.));
    }

    #[test]
    fn strict_gaps_and_finite_math() {
        let data = HashMap::from([(
            "close".into(),
            vec![
                Some(5.),
                None,
                Some(7.),
                Some(8.),
                Some(9.),
                Some(10.),
                Some(f64::INFINITY),
            ],
        )]);
        let result = run(
            vec![
                node("p", "source", &[], json!({})),
                node("future", "shift", &["p"], json!({"bars":2})),
                node("return", "pct", &["future", "p"], json!({})),
                node("avg", "ema", &["p"], json!({"window":2})),
                node("zero", "const", &[], json!({"value":0})),
                node("invalid", "div", &["p", "zero"], json!({})),
                node("chosen", "where", &["p", "p", "invalid"], json!({})),
                node("gauss", "gauss", &["p"], json!({"radius":2})),
            ],
            &data,
        )
        .unwrap();
        assert_eq!(result.values["return"][0], None);
        assert_eq!(result.values["gauss"][3], None);
        assert_eq!(result.values["p"][6], None);
        assert!(result.values["invalid"].iter().all(Option::is_none));
        assert_eq!(result.values["chosen"][2], Some(7.));
        assert_eq!(result.values["avg"][2], None);
        assert!((result.values["avg"][3].unwrap() - (7. + 2. / 3.)).abs() < 1e-12);
    }

    #[test]
    fn correlation_rsi_and_regime_fixtures() {
        let mut data = close_data(&[1., 2., 4., 3., 3., 3., 3.]);
        data.insert(
            "volume".into(),
            data["close"]
                .iter()
                .map(|p| p.map(|x| 15. - 2. * x))
                .collect(),
        );
        let result = run(
            vec![
                node("p", "source", &[], json!({})),
                node("v", "source", &[], json!({"field":"volume"})),
                node("corr", "corr", &["p", "v"], json!({"window":3})),
                node("z", "zscore", &["p"], json!({"window":3})),
                node("rsi", "rsi", &["p"], json!({"window":2})),
                node("eff", "efficiency", &["p"], json!({"window":3})),
                node("rank", "rank", &["p"], json!({"window":3})),
            ],
            &data,
        )
        .unwrap();
        assert!((result.values["corr"][3].unwrap() + 1.).abs() < 1e-12);
        assert_eq!(result.values["corr"][5], None);
        assert!((result.values["z"][2].unwrap() - 5. / 14_f64.sqrt()).abs() < 1e-12);
        assert_eq!(result.values["z"][5], None);
        assert_eq!(result.values["rsi"][1], None);
        assert_eq!(result.values["rsi"][2], Some(100.));
        assert!((result.values["rsi"][3].unwrap() - 60.).abs() < 1e-12);
        assert_eq!(result.values["eff"][2], Some(1.));
        assert_eq!(result.values["rank"][5], Some(50.));
    }

    #[test]
    fn rejects_cycles_dangling_inputs_and_invalid_parameters() {
        let data = close_data(&[1., 2., 3.]);
        for nodes in [
            vec![
                node("a", "abs", &["b"], json!({})),
                node("b", "abs", &["a"], json!({})),
            ],
            vec![node("a", "abs", &["missing"], json!({}))],
            vec![node("a", "source", &[], json!({"field":"unavailable"}))],
            vec![
                node("a", "source", &[], json!({})),
                node("b", "tri", &["a"], json!({"radius":1.5})),
            ],
            vec![
                node("a", "source", &[], json!({})),
                node("a", "const", &[], json!({})),
            ],
        ] {
            assert!(run(nodes, &data).is_err());
        }
    }

    #[test]
    fn constant_fractional_series_has_zero_variance() {
        let graph = vec![
            node("p", "source", &[], json!({})),
            node("sd", "std", &["p"], json!({"window":3})),
            node("z", "zscore", &["p"], json!({"window":3})),
            node("r", "corr", &["p", "p"], json!({"window":3})),
        ];
        let result = run(graph, &close_data(&[0.1, 0.1, 0.1])).unwrap();
        assert_eq!(result.values["sd"][2], Some(0.));
        assert_eq!(result.values["z"][2], None);
        assert_eq!(result.values["r"][2], None);
    }

    #[test]
    fn first_touch_ordering_ties_and_missing_paths() {
        let nodes = || {
            vec![
                node("p", "source", &[], json!({})),
                node("hi", "source", &[], json!({"field":"high"})),
                node("lo", "source", &[], json!({"field":"low"})),
                node(
                    "hit",
                    "triple_barrier",
                    &["p", "hi", "lo"],
                    json!({"horizon":3,"up":10,"down":5}),
                ),
                node("identity", "scale", &["hit"], json!({"factor":1})),
            ]
        };
        let at_origin = |high: &[Option<f64>], low: &[Option<f64>], close: &[Option<f64>]| {
            let columns = HashMap::from([
                ("close".into(), close.to_vec()),
                ("high".into(), high.to_vec()),
                ("low".into(), low.to_vec()),
            ]);
            let out = run(nodes(), &columns).unwrap();
            assert_eq!(out.lookahead["hit"], 3);
            assert_eq!(out.values["identity"][0], out.values["hit"][0]);
            out.values["hit"][0]
        };
        let prices = [Some(100.); 4];
        let hi = [Some(200.), Some(102.), Some(110.), Some(130.)];
        let lo = [Some(1.), Some(96.), Some(99.), Some(20.)];
        assert_eq!(at_origin(&hi, &lo, &prices), Some(1.));
        assert_eq!(
            at_origin(&hi, &[Some(99.), Some(95.), Some(96.), Some(100.)], &prices),
            Some(-1.)
        );
        assert_eq!(
            at_origin(&hi, &[Some(99.), Some(96.), Some(95.), Some(100.)], &prices),
            None
        );
        assert_eq!(
            at_origin(&[Some(102.); 4], &[Some(96.); 4], &prices),
            Some(0.)
        );
        assert_eq!(
            at_origin(&hi, &[Some(99.), None, Some(96.), Some(100.)], &prices),
            None
        );
        assert_eq!(
            at_origin(&hi, &lo, &[Some(100.), None, Some(100.), Some(100.)]),
            None
        );
        assert_eq!(
            at_origin(&hi, &lo, &[Some(100.), Some(100.), Some(100.), None]),
            Some(1.)
        );
        assert_eq!(at_origin(&hi[..3], &lo[..3], &prices[..3]), Some(1.));
        assert_eq!(at_origin(&hi[..2], &lo[..2], &prices[..2]), None);
    }

    #[test]
    fn ordered_mean_and_legacy_window_extents() {
        let data = close_data(&[0.1, 0.1, 0.1]);
        let result = run(
            vec![
                node("p", "source", &[], json!({})),
                node(
                    "average",
                    "mean",
                    &["p"],
                    json!({"window":3,"summation":"ordered"}),
                ),
                node("wide", "min", &["p"], json!({"window":2883})),
                node("wide2", "max", &["p"], json!({"window":2883})),
                node(
                    "wide3",
                    "mean",
                    &["p"],
                    json!({"window":2883,"summation":"ordered"}),
                ),
            ],
            &data,
        )
        .unwrap();
        assert_eq!(result.values["average"][2], Some((0.1 + 0.1 + 0.1) / 3.));
        for id in ["wide", "wide2", "wide3"] {
            assert!(result.values[id].iter().all(Option::is_none));
        }
    }

    #[test]
    fn keep_requested_outputs_across_branches_and_repeated_input_edges() {
        let nodes = vec![
            node("sum", "add", &["square", "twice"], json!({})),
            node("square", "mul", &["lead", "lead"], json!({})),
            node("twice", "scale", &["lead"], json!({"factor":2})),
            node("dead", "abs", &["p"], json!({})),
            node("lead", "shift", &["p"], json!({"bars":1})),
            node("p", "source", &[], json!({})),
        ];
        let data = close_data(&[2., 3., 5., 8.]);
        let all = run(nodes.clone(), &data).unwrap();
        let result = evaluate(
            &json!({"version":1,"nodes":nodes,
            "outputs":[{"node":"sum"},{"node":"lead"},{"node":"lead","name":"another threshold"}]}),
            &data,
        )
        .unwrap();
        assert_eq!(all.values.len(), 6);
        assert_eq!(result.values.len(), 2);
        for id in ["lead", "sum"] {
            assert_eq!(result.values[id], all.values[id]);
        }
        assert_eq!(result.lookahead, all.lookahead);
        assert_eq!(
            result.values["sum"],
            vec![Some(15.), Some(35.), Some(80.), None]
        );
    }

    #[test]
    fn narrow_windows_match_full_evaluation_on_gaps_recursive_state_and_path_labels() {
        use crate::formula;
        // The hole in high alone, the missing close, and simultaneous barrier
        // touches are different failure modes. Check boundaries on both sides.
        let mut columns = close_data(&[
            100., 102., 99., 100., 99., 101., 100., 110., 109., 111., 100., 111., 109., 110., 109.,
            108., 109., 110., 100., 105.,
        ]);
        let size = columns["close"].len();
        columns.insert(
            "high".into(),
            columns["close"].iter().map(|x| x.map(|v| v + 1.)).collect(),
        );
        columns.insert(
            "low".into(),
            columns["close"].iter().map(|x| x.map(|v| v - 1.)).collect(),
        );
        columns.get_mut("close").unwrap()[6] = None;
        columns.get_mut("high").unwrap()[5] = Some(112.);
        columns.get_mut("low").unwrap()[5] = Some(85.);
        columns.get_mut("high").unwrap()[12] = None;
        let source = |id, field| node(id, "source", &[], json!({"field":field}));
        let mut nodes = vec![
            source("p", "close"),
            source("hi", "high"),
            source("lo", "low"),
            node("ema", "ema", &["p"], json!({"window":3})),
            node("lag", "shift", &["ema"], json!({"bars":-2})),
            node("rsi", "rsi", &["lag"], json!({"window":2})),
            node("recursive_lead", "shift", &["rsi"], json!({"bars":3})),
            node(
                "nested_ema",
                "ema",
                &["recursive_lead"],
                json!({"window":2}),
            ),
            node("future", "shift", &["p"], json!({"bars":4})),
            node("cancel", "shift", &["future"], json!({"bars":-4})),
            node("straddle", "pct", &["future", "p"], json!({})),
            node(
                "barrier",
                "triple_barrier",
                &["p", "hi", "lo"],
                json!({"horizon":4,"up":1,"down":1}),
            ),
            node("after_barrier", "mean", &["barrier"], json!({"window":2})),
            node("c", "const", &[], json!({"value":3})),
            node("shift_constant", "shift", &["c"], json!({"bars":-3})),
            node("gauss", "gauss", &["shift_constant"], json!({"radius":2})),
            node("custom", "user.gate.v1", &["p", "barrier"], json!({})),
        ];
        let pinned = HashMap::from([(
            "user.gate.v1".into(),
            json!({
                "name":"Conditional future trend","inputs":["price","event"],
                "expression":"where(event != 0, tanh(zscore(lead(tri(price,1),2),3)), missing())"
            }),
        )]);
        let outputs: Vec<_> = nodes.iter().map(|v| json!({"node":v["id"]})).collect();
        nodes.reverse(); // Forward references and shared inputs must work in any ordering.
        let graph = formula::expand(
            &json!({"version":1,"nodes":nodes,"outputs":outputs}),
            &pinned,
        )
        .unwrap();
        let full = evaluate(&graph, &columns).unwrap();
        assert_eq!(full.values["barrier"][2], Some(1.));
        assert_eq!(full.values["barrier"][4], None); // both barriers touched on the next bar
        assert_eq!(full.values["barrier"][11], None); // missing high, observed close
        assert_eq!(full.values["barrier"][18], Some(1.)); // resolves before archive ends
        assert_eq!(full.values["barrier"][19], None);
        assert_eq!(full.values["straddle"][3], None); // endpoints exist across missing close
        assert!(full.values["nested_ema"].iter().any(Option::is_some));
        assert_eq!(full.lookahead["custom"], 4);
        for first in 0..size {
            for stop in first + 1..=size {
                let part = evaluate_window(&graph, &columns, first, stop).unwrap();
                assert_eq!(part.lookahead, full.lookahead);
                for (id, series) in &full.values {
                    let bits = |v: &Option<f64>| v.map(f64::to_bits);
                    assert!(
                        part.values[id]
                            .iter()
                            .map(bits)
                            .eq(series[first..stop].iter().map(bits)),
                        "{id} in {first}..{stop}"
                    );
                }
            }
        }
        for (start, end) in [(0, 0), (size, size + 1), (2, 1)] {
            assert!(evaluate_window(&graph, &columns, start, end).is_err());
        }
    }
}
