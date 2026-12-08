//! Parse the custom-node expression language and lower it to the native numeric DAG.
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};

const MAX_NODES: usize = 96;
const MAX_NUMBER: f64 = 1e12;

struct Function(&'static str, &'static str, &'static str, &'static str);
// name, arguments, native operation, help. Window/offset functions take a scalar last argument.
static FUNCTIONS: &[Function] = &[
    Function(
        "lag",
        "x, n",
        "shift",
        "Read x from n bars earlier (n ≥ 0).",
    ),
    Function("lead", "x, n", "shift", "Read x from n bars later (n ≥ 0)."),
    Function(
        "shift",
        "x, n",
        "shift",
        "Read x at t+n. A positive offset looks ahead.",
    ),
    Function(
        "mean",
        "x, n",
        "mean",
        "Trailing arithmetic mean of n bars.",
    ),
    Function(
        "std",
        "x, n",
        "std",
        "Trailing population standard deviation.",
    ),
    Function("rolling_min", "x, n", "min", "Minimum in the last n bars."),
    Function("min", "x, n", "min", "Alias for rolling_min."),
    Function("rolling_max", "x, n", "max", "Maximum in the last n bars."),
    Function("max", "x, n", "max", "Alias for rolling_max."),
    Function("ema", "x, n", "ema", "Trailing exponential moving average."),
    Function(
        "zscore",
        "x, n",
        "zscore",
        "Standardize x against its trailing window.",
    ),
    Function(
        "rank",
        "x, n",
        "rank",
        "Trailing midpoint percentile rank, from 0 to 100.",
    ),
    Function("rsi", "x, n", "rsi", "Wilder RSI over n changes."),
    Function(
        "efficiency",
        "x, n",
        "efficiency",
        "Absolute displacement divided by total distance over n bars.",
    ),
    Function("corr", "x, y, n", "corr", "Trailing Pearson correlation."),
    Function(
        "tri",
        "x, r",
        "tri",
        "Centered triangular average with radius r. Uses r future bars.",
    ),
    Function(
        "gauss",
        "x, r",
        "gauss",
        "Centered Gaussian average with radius r. Uses r future bars.",
    ),
    Function("pct", "x, base", "pct", "100 × (x/base − 1)."),
    Function(
        "threshold",
        "x, band",
        "threshold",
        "Long/flat/short as +1/0/−1, inclusive neutral band.",
    ),
    Function(
        "where",
        "condition, yes, no",
        "where",
        "Select yes for nonzero condition, otherwise no.",
    ),
    Function(
        "missing",
        "",
        "_fx_missing",
        "A missing value. Use inside where() to abstain on specific bars.",
    ),
    Function("abs", "x", "abs", "Absolute value."),
    Function("sign", "x", "_fx_sign", "Sign as −1, 0, or +1."),
    Function("tanh", "x", "_fx_tanh", "Hyperbolic tangent."),
    Function("log", "x", "_fx_log", "Natural logarithm of positive x."),
    Function("exp", "x", "_fx_exp", "Natural exponential."),
    Function("sqrt", "x", "_fx_sqrt", "Square root of nonnegative x."),
    Function(
        "pow",
        "x, exponent",
        "_fx_pow",
        "Ordinary real-valued power.",
    ),
    Function(
        "signed_pow",
        "x, exponent",
        "_fx_signed_pow",
        "sign(x) × |x|^exponent. Zero to a nonnegative exponent gives zero.",
    ),
    Function(
        "minimum",
        "a, b",
        "_fx_minimum",
        "Smaller of the two values at each bar.",
    ),
    Function(
        "maximum",
        "a, b",
        "_fx_maximum",
        "Larger of the two values at each bar.",
    ),
    Function(
        "clip",
        "x, low, high",
        "_fx_clip",
        "Clamp x between low and high. Inverted bounds yield missing.",
    ),
];

pub fn language() -> Value {
    let functions: Vec<Value> = FUNCTIONS
        .iter()
        .map(|f| {
            json!({
                "name":f.0, "signature":format!("{}({})",f.0,f.1), "description":f.3
            })
        })
        .collect();
    json!({
        "version":1,"functions":functions,
        "operators":["||","&&","==","!=","<","<=",">",">=","+","-","*","/","!"],
        "precedence_low_to_high":["||","&&","== != < <= > >=","+ -","* /","unary + - !","function calls and parentheses"],
        "grammar":"Finite decimal or scientific-notation numbers, named inputs and scalar parameters, parentheses, infix operators and function calls. Names are case-sensitive ASCII identifiers. Numeric truth uses 0=false. Window lengths, shifts, radii, and neutral thresholds must be scalar expressions. Invalid arithmetic yields a missing value.",
        "examples":["tanh(zscore(price, period))","log(price / lag(price, 1))","pct(lead(price, horizon), price)","where(price > ema(price, n), clip(zscore(price,n),-3,3), 0)","where(direction != 0, direction * outcome > 0, missing())"],
        "limits":{"inputs":8,"parameters":16,"expression_bytes":2048,"tokens":320,"nesting":32,"expanded_graph_nodes":MAX_NODES}
    })
}

#[derive(Clone, Debug)]
enum Token {
    Num(f64),
    Name(String),
    Op(&'static str),
    Open,
    Close,
    Comma,
}

fn tokens(text: &str) -> Result<Vec<Token>, String> {
    if text.trim().is_empty() || text.len() > 2048 {
        return Err("Use an expression of 1–2048 bytes.".into());
    }
    let bytes = text.as_bytes();
    let mut i = 0;
    let mut result = Vec::new();
    while i < bytes.len() {
        let b = bytes[i];
        let start = i;
        if b.is_ascii_whitespace() {
            i += 1;
            continue;
        }
        let tok = if b.is_ascii_digit() || b == b'.' {
            while i < bytes.len() && bytes[i].is_ascii_digit() {
                i += 1;
            }
            if bytes.get(i) == Some(&b'.') {
                i += 1;
                while i < bytes.len() && bytes[i].is_ascii_digit() {
                    i += 1;
                }
            }
            if matches!(bytes.get(i), Some(b'e' | b'E')) {
                i += 1;
                if matches!(bytes.get(i), Some(b'+' | b'-')) {
                    i += 1;
                }
                while i < bytes.len() && bytes[i].is_ascii_digit() {
                    i += 1;
                }
            }
            let n = text[start..i]
                .parse::<f64>()
                .ok()
                .filter(|x| x.is_finite() && x.abs() <= MAX_NUMBER)
                .ok_or_else(|| {
                    format!(
                        "Invalid numeric literal at byte {} (limit 1e12).",
                        start + 1
                    )
                })?;
            Token::Num(n)
        } else if b == b'_' || b.is_ascii_alphabetic() {
            i += 1;
            while i < bytes.len() && (bytes[i] == b'_' || bytes[i].is_ascii_alphanumeric()) {
                i += 1;
            }
            Token::Name(text[start..i].to_owned())
        } else if let Some(op) = [
            "&&", "||", "<=", ">=", "==", "!=", "+", "-", "*", "/", "!", "<", ">",
        ]
        .into_iter()
        .find(|op| text[start..].starts_with(op))
        {
            i += op.len();
            Token::Op(op)
        } else {
            i += 1;
            match b {
                b'(' => Token::Open,
                b')' => Token::Close,
                b',' => Token::Comma,
                _ => return Err(format!("Unexpected character at byte {}.", start + 1)),
            }
        };
        result.push(tok);
        if result.len() > 320 {
            return Err("Expression exceeds 320 tokens.".into());
        }
    }
    Ok(result)
}

#[derive(Debug)]
enum Expr {
    Number(f64),
    Name(String),
    Call(String, Vec<Expr>),
}
struct Parser {
    tokens: Vec<Token>,
    at: usize,
}

fn precedence(op: &str) -> u8 {
    match op {
        "||" => 1,
        "&&" => 2,
        "==" | "!=" | "<" | "<=" | ">" | ">=" => 3,
        "+" | "-" => 4,
        "*" | "/" => 5,
        _ => 0,
    }
}
impl Parser {
    fn expression(&mut self, minimum: u8, depth: usize) -> Result<Expr, String> {
        if depth > 32 {
            return Err("Expression nesting exceeds 32 levels.".into());
        }
        let token = self
            .tokens
            .get(self.at)
            .cloned()
            .ok_or("Expected an expression at the end of the formula.")?;
        self.at += 1;
        let mut left = match token {
            Token::Num(n) => Expr::Number(n),
            Token::Name(s) if matches!(self.tokens.get(self.at), Some(Token::Open)) => {
                self.at += 1;
                let mut args = Vec::new();
                if !matches!(self.tokens.get(self.at), Some(Token::Close)) {
                    loop {
                        args.push(self.expression(1, depth + 1)?);
                        if !matches!(self.tokens.get(self.at), Some(Token::Comma)) {
                            break;
                        }
                        self.at += 1;
                    }
                }
                self.close()?;
                Expr::Call(s, args)
            }
            Token::Name(s) => Expr::Name(s),
            Token::Open => {
                let e = self.expression(1, depth + 1)?;
                self.close()?;
                e
            }
            Token::Op(op @ ("+" | "-" | "!")) => {
                let func = match op {
                    "+" => "u+",
                    "-" => "u-",
                    _ => "!",
                };
                Expr::Call(func.into(), vec![self.expression(6, depth + 1)?])
            }
            _ => {
                return Err(format!(
                    "Expected a number, input or function at token {}.",
                    self.at
                ))
            }
        };
        while let Some(Token::Op(op)) = self.tokens.get(self.at) {
            let op = *op;
            let p = precedence(op);
            if p < minimum {
                break;
            }
            self.at += 1;
            left = Expr::Call(op.into(), vec![left, self.expression(p + 1, depth + 1)?]);
        }
        Ok(left)
    }
    fn close(&mut self) -> Result<(), String> {
        if !matches!(self.tokens.get(self.at), Some(Token::Close)) {
            return Err(format!("Expected ')' at token {}.", self.at + 1));
        }
        self.at += 1;
        Ok(())
    }
}
fn parse(text: &str) -> Result<Expr, String> {
    let mut p = Parser {
        tokens: tokens(text)?,
        at: 0,
    };
    let exp = p.expression(1, 0)?;
    if p.at != p.tokens.len() {
        return Err(format!("Unexpected token {} after expression.", p.at + 1));
    }
    Ok(exp)
}

fn ident(name: &str) -> bool {
    let mut bytes = name.bytes();
    name.len() <= 40
        && bytes
            .next()
            .is_some_and(|b| b == b'_' || b.is_ascii_alphabetic())
        && bytes.all(|b| b == b'_' || b.is_ascii_alphanumeric())
}
fn number(value: &Value, field: &str) -> Result<f64, String> {
    value
        .as_f64()
        .filter(|x| x.is_finite() && x.abs() <= MAX_NUMBER)
        .ok_or_else(|| format!("{field} must be a finite number within ±1e12."))
}
struct Parameter {
    key: String,
    default: f64,
    min: f64,
    max: f64,
}
struct Definition {
    inputs: Vec<String>,
    params: Vec<Parameter>,
    expr: Expr,
}

impl Definition {
    fn read(value: &Value) -> Result<Self, String> {
        if !value.is_object() {
            return Err("Expected a custom node definition object.".into());
        }
        let name = value["name"]
            .as_str()
            .ok_or("A custom node needs a name.")?;
        if name.trim().is_empty() || name.len() > 160 {
            return Err("Use a nonempty name of at most 160 bytes.".into());
        }
        for (k, limit) in [("description", 2048), ("unit", 64)] {
            if value
                .get(k)
                .is_some_and(|v| v.as_str().is_none_or(|s| s.len() > limit))
            {
                return Err(format!("{k} must be text within {limit} bytes."));
            }
        }
        if let Some(b) = value.get("band") {
            if number(b, "Band")? < 0. {
                return Err("Band must be nonnegative.".into());
            }
        }
        let raw = value["inputs"]
            .as_array()
            .ok_or("inputs must be an array of names.")?;
        let raw_params = match value.get("params") {
            None => &[][..],
            Some(v) => v.as_array().ok_or("params must be an array.")?.as_slice(),
        };
        if raw.len() > 8 || raw_params.len() > 16 {
            return Err("Use at most 8 inputs and 16 scalar parameters.".into());
        }
        let mut names = HashSet::new();
        let mut register = |s: &str| -> Result<String, String> {
            if !ident(s) || !names.insert(s.to_owned()) {
                return Err(format!("Invalid or repeated variable name '{s}'. Use a unique ASCII identifier of 1–40 characters."));
            }
            Ok(s.into())
        };
        let inputs = raw
            .iter()
            .map(|v| register(v.as_str().ok_or("Input names must be strings.")?))
            .collect::<Result<_, String>>()?;
        let mut params = Vec::new();
        for p in raw_params {
            let key = register(p["key"].as_str().ok_or("Each parameter needs a key.")?)?;
            let default = number(&p["default"], "Default")?;
            let min = number(&p["min"], "Minimum")?;
            let max = number(&p["max"], "Maximum")?;
            let step = number(&p["step"], "Step")?;
            if !(min <= default && default <= max && step > 0.) {
                return Err(format!("Invalid range, step or default for '{key}'."));
            }
            if p.get("label")
                .is_some_and(|v| v.as_str().is_none_or(|s| s.len() > 160))
            {
                return Err(format!("Invalid label on '{key}'."));
            }
            params.push(Parameter {
                key,
                default,
                min,
                max,
            });
        }
        let expr = parse(
            value["expression"]
                .as_str()
                .ok_or("Missing expression text.")?,
        )?;
        Ok(Self {
            inputs,
            params,
            expr,
        })
    }
}

#[derive(Clone)]
enum Operand {
    Scalar(f64),
    Series(String),
}
struct Builder<'a> {
    nodes: &'a mut Vec<Value>,
    ids: &'a mut HashSet<String>,
    serial: &'a mut usize,
    env: HashMap<String, Operand>,
    constants: HashMap<u64, String>,
}

impl Builder<'_> {
    fn emit(&mut self, op: &str, inputs: Vec<String>, params: Value) -> Result<String, String> {
        if self.nodes.len() >= MAX_NODES {
            return Err(
                "Expanded graph exceeds 96 native nodes. Simplify the formula or graph.".into(),
            );
        }
        let id = loop {
            let id = format!("_cf{}", self.serial);
            *self.serial += 1;
            if self.ids.insert(id.clone()) {
                break id;
            }
        };
        self.nodes
            .push(json!({"id":id,"op":op,"inputs":inputs,"params":params}));
        Ok(id)
    }
    fn materialize(&mut self, value: Operand) -> Result<String, String> {
        match value {
            Operand::Series(id) => Ok(id),
            Operand::Scalar(n) => {
                if !n.is_finite() || n.abs() > MAX_NUMBER {
                    return Err("A numeric constant exceeded ±1e12.".into());
                }
                if let Some(id) = self.constants.get(&n.to_bits()) {
                    return Ok(id.clone());
                }
                let id = self.emit("const", vec![], json!({"value":n}))?;
                self.constants.insert(n.to_bits(), id.clone());
                Ok(id)
            }
        }
    }
    fn lower(&mut self, expr: &Expr) -> Result<Operand, String> {
        let Expr::Call(name, args) = expr else {
            return match expr {
                Expr::Number(x) => Ok(Operand::Scalar(*x)),
                Expr::Name(n) => self
                    .env
                    .get(n)
                    .cloned()
                    .ok_or_else(|| format!("Unknown input or parameter '{n}'.")),
                _ => unreachable!(),
            };
        };
        let builtin = FUNCTIONS.iter().find(|f| f.0 == name);
        let op = match name.as_str() {
            "+" => "add",
            "-" => "sub",
            "*" => "mul",
            "/" => "div",
            "<" => "_fx_lt",
            "<=" => "_fx_le",
            ">" => "gt",
            ">=" => "_fx_ge",
            "==" => "_fx_eq",
            "!=" => "_fx_ne",
            "&&" => "and",
            "||" => "or",
            "!" => "_fx_not",
            "u-" => "scale",
            "u+" => "identity",
            _ => {
                builtin
                    .ok_or_else(|| format!("Unknown function '{name}'."))?
                    .2
            }
        };
        let arity = builtin.map_or_else(
            || {
                if matches!(name.as_str(), "!" | "u-" | "u+") {
                    1
                } else {
                    2
                }
            },
            |f| {
                if f.1.is_empty() {
                    0
                } else {
                    f.1.split(',').count()
                }
            },
        );
        if args.len() != arity {
            return Err(format!(
                "'{name}' expects {arity} argument(s), received {}.",
                args.len()
            ));
        }
        if name == "missing" {
            return Ok(Operand::Series(self.emit(
                "_fx_missing",
                vec![],
                json!({}),
            )?));
        }
        let mut values = args
            .iter()
            .map(|e| self.lower(e))
            .collect::<Result<Vec<_>, _>>()?;
        if name == "u+" {
            return Ok(values.remove(0));
        }
        if let Some(consts) = values
            .iter()
            .map(|v| {
                if let Operand::Scalar(x) = v {
                    Some(*x)
                } else {
                    None
                }
            })
            .collect::<Option<Vec<_>>>()
        {
            if let Some(n) = scalar_result(name, &consts) {
                return if n.is_finite() {
                    Ok(Operand::Scalar(n))
                } else {
                    Ok(Operand::Series(self.emit(
                        "_fx_missing",
                        vec![],
                        json!({}),
                    )?))
                };
            }
        }
        let mut params = json!({});
        let parameter = match name.as_str() {
            "shift" => Some(("bars", -1441., 1441.)),
            "lag" | "lead" => Some(("bars", 0., 1441.)),
            "tri" | "gauss" => Some(("radius", 0., 720.)),
            "mean" | "min" | "max" | "rolling_min" | "rolling_max" => Some(("window", 1., 2883.)),
            "ema" | "std" | "zscore" | "rank" | "rsi" | "efficiency" | "corr" => {
                Some(("window", 1., 1441.))
            }
            "threshold" => Some(("band", 0., MAX_NUMBER)),
            _ => None,
        };
        if let Some((key, min, max)) = parameter {
            let Operand::Scalar(x) = values.pop().unwrap() else {
                return Err(format!(
                    "'{name}' needs a scalar {key}, independent of price inputs."
                ));
            };
            if x < min || x > max || !x.is_finite() || (key != "band" && x.fract() != 0.) {
                return Err(format!(
                    "Invalid {key} {x} in '{name}' (range {min}…{max}{}).",
                    if key == "band" { "" } else { ", whole bars" }
                ));
            }
            params[key] = json!(if name == "lag" { -x } else { x });
        }
        if name == "u-" {
            params["factor"] = json!(-1);
        }
        let inputs = values
            .into_iter()
            .map(|v| self.materialize(v))
            .collect::<Result<_, _>>()?;
        Ok(Operand::Series(self.emit(op, inputs, params)?))
    }
}

fn scalar_result(name: &str, n: &[f64]) -> Option<f64> {
    let a = n[0];
    let b = || n[1];
    let truth = |b: bool| if b { 1. } else { 0. };
    Some(match name {
        "u-" => -a,
        "+" => a + b(),
        "-" => a - b(),
        "*" => a * b(),
        "/" => a / b(),
        "<" => truth(a < b()),
        "<=" => truth(a <= b()),
        ">" => truth(a > b()),
        ">=" => truth(a >= b()),
        "==" => truth(a == b()),
        "!=" => truth(a != b()),
        "!" => truth(a == 0.),
        "&&" => truth(a != 0. && b() != 0.),
        "||" => truth(a != 0. || b() != 0.),
        "abs" => a.abs(),
        "sign" => {
            if a == 0. {
                0.
            } else {
                a.signum()
            }
        }
        "sqrt" => a.sqrt(),
        "log" => a.ln(),
        "exp" => a.exp(),
        "tanh" => a.tanh(),
        "pow" => a.powf(b()),
        "signed_pow" => {
            if a == 0. {
                if b() < 0. {
                    f64::NAN
                } else {
                    0.
                }
            } else {
                a.signum() * a.abs().powf(b())
            }
        }
        "minimum" => a.min(b()),
        "maximum" => a.max(b()),
        "clip" => {
            if b() > n[2] {
                f64::NAN
            } else {
                a.clamp(b(), n[2])
            }
        }
        "pct" => 100. * (a / b() - 1.),
        "where" => {
            if a == 0. {
                n[2]
            } else {
                b()
            }
        }
        _ => return None,
    })
}

fn apply(
    def: &Definition,
    instance: &Value,
    nodes: &mut Vec<Value>,
    ids: &mut HashSet<String>,
    serial: &mut usize,
) -> Result<(), String> {
    let id = instance["id"].as_str().ok_or("Missing instance id.")?;
    let input = match instance.get("inputs") {
        None => &[][..],
        Some(v) => v
            .as_array()
            .ok_or("Custom node inputs must be an array.")?
            .as_slice(),
    };
    if input.len() != def.inputs.len() {
        return Err(format!(
            "Expected {} input(s), received {}.",
            def.inputs.len(),
            input.len()
        ));
    }
    let empty = Map::new();
    let overrides = match instance.get("params") {
        None => &empty,
        Some(x) => x
            .as_object()
            .ok_or("Custom parameter overrides must be an object.")?,
    };
    let mut env = HashMap::new();
    for (name, link) in def.inputs.iter().zip(input) {
        env.insert(
            name.clone(),
            Operand::Series(
                link.as_str()
                    .ok_or("Input node ids must be strings.")?
                    .into(),
            ),
        );
    }
    for k in overrides.keys() {
        if !def.params.iter().any(|p| &p.key == k) {
            return Err(format!("Unknown custom parameter '{k}'."));
        }
    }
    for p in &def.params {
        let n = if let Some(v) = overrides.get(&p.key) {
            number(v, &p.key)?
        } else {
            p.default
        };
        if n < p.min || n > p.max {
            return Err(format!(
                "'{}' must be between {} and {}.",
                p.key, p.min, p.max
            ));
        }
        env.insert(p.key.clone(), Operand::Scalar(n));
    }
    let start = nodes.len();
    let mut builder = Builder {
        nodes,
        ids,
        serial,
        env,
        constants: HashMap::new(),
    };
    let value = builder.lower(&def.expr)?;
    let result = builder.materialize(value)?;
    if builder.nodes.len() > start && builder.nodes.last().is_some_and(|v| v["id"] == result) {
        builder.nodes.last_mut().unwrap()["id"] = json!(id);
    } else {
        builder.emit("scale", vec![result], json!({"factor":1}))?;
        builder.nodes.last_mut().unwrap()["id"] = json!(id);
    }
    Ok(())
}

fn validated(value: &Value) -> Result<Definition, String> {
    let def = Definition::read(value)?;
    let inputs: Vec<String> = (0..def.inputs.len()).map(|i| format!("arg{i}")).collect();
    let mut ids = inputs.iter().cloned().collect();
    let probe = json!({"id":"result","inputs":inputs,"params":{}});
    apply(&def, &probe, &mut Vec::new(), &mut ids, &mut 0)?;
    Ok(def)
}

pub fn validate_definition(value: &Value) -> Result<(), String> {
    validated(value).map(|_| ())
}

pub fn expand(graph: &Value, definitions: &HashMap<String, Value>) -> Result<Value, String> {
    let raw = graph["nodes"]
        .as_array()
        .ok_or("Graph nodes must be an array.")?;
    if raw.len() > MAX_NODES {
        return Err("Use at most 96 graph nodes.".into());
    }
    if !raw
        .iter()
        .any(|n| n["op"].as_str().is_some_and(|s| s.starts_with("user.")))
    {
        return Ok(graph.clone());
    }
    let mut ids = HashSet::new();
    let mut links = HashMap::new();
    for node in raw {
        let id = node["id"].as_str().ok_or("Missing node id.")?;
        if id.trim().is_empty() || id.len() > 100 || !ids.insert(id.to_owned()) {
            return Err(format!("Invalid or duplicate node id '{id}'."));
        }
        let inputs = match node.get("inputs") {
            None => vec![],
            Some(v) => v
                .as_array()
                .ok_or("Node inputs must be an array.")?
                .iter()
                .map(|x| x.as_str().ok_or("Input id must be a string."))
                .collect::<Result<Vec<_>, _>>()?,
        };
        links.insert(id, inputs);
    }
    fn visit<'a>(
        id: &'a str,
        links: &HashMap<&'a str, Vec<&'a str>>,
        active: &mut HashSet<&'a str>,
        done: &mut HashSet<&'a str>,
    ) -> Result<(), String> {
        if done.contains(id) {
            return Ok(());
        }
        if !active.insert(id) {
            return Err(format!("Cycle at custom graph node '{id}'."));
        }
        for parent in links
            .get(id)
            .ok_or_else(|| format!("Missing input '{id}'."))?
        {
            visit(parent, links, active, done)?;
        }
        active.remove(id);
        done.insert(id);
        Ok(())
    }
    let mut done = HashSet::new();
    let mut active = HashSet::new();
    for id in links.keys() {
        visit(id, &links, &mut active, &mut done)?;
    }
    let mut nodes = Vec::new();
    let mut serial = 0;
    let mut parsed = HashMap::new();
    for node in raw {
        let op = node["op"].as_str().ok_or("Missing node operation.")?;
        if op.starts_with("user.") {
            if !parsed.contains_key(op) {
                let value = definitions
                    .get(op)
                    .ok_or_else(|| format!("Missing pinned custom definition '{op}'."))?;
                parsed.insert(op, validated(value).map_err(|e| format!("{op}: {e}"))?);
            }
            apply(&parsed[op], node, &mut nodes, &mut ids, &mut serial)
                .map_err(|e| format!("{} ({op}): {e}", node["id"].as_str().unwrap()))?;
        } else {
            nodes.push(node.clone());
        }
        if nodes.len() > MAX_NODES {
            return Err("Expanded graph exceeds 96 native nodes.".into());
        }
    }
    let mut expanded = graph.clone();
    expanded["nodes"] = Value::Array(nodes);
    Ok(expanded)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::engine::{catalog, evaluate, Evaluation, Series};

    const CUSTOM: &str = "user.test.v1";

    fn definition(expression: &str) -> Value {
        json!({"name":"Test","inputs":["x"],"expression":expression})
    }

    fn with_window(expression: &str) -> Value {
        let mut def = definition(expression);
        def["params"] = json!([{"key":"n","default":2,"min":1,"max":5,"step":1}]);
        def
    }

    fn single_graph(args: Value) -> Value {
        json!({"version":1,"nodes":[{"id":"p","op":"source"},
            {"id":"out","op":CUSTOM,"inputs":["p"],"params":args}],
            "outputs":[{"node":"out","name":"Custom label","band":0.1}]})
    }

    fn calculate(def: Value, prices: &[Option<f64>]) -> Evaluation {
        let raw = single_graph(json!({}));
        let graph = expand(&raw, &HashMap::from([(CUSTOM.into(), def)])).unwrap();
        evaluate(&graph, &HashMap::from([("close".into(), prices.to_vec())])).unwrap()
    }

    #[test]
    fn market_gaps_forward_bounds_and_native_graph_parity() {
        let prices = [
            Some(1.),
            Some(2.),
            Some(4.),
            None,
            Some(8.),
            Some(16.),
            Some(32.),
        ];
        let data = HashMap::from([("close".into(), prices.to_vec())]);
        let actual = calculate(with_window("pct(lead(x, n), x)"), &prices);
        let native = json!({"version":1,"nodes":[{"id":"p","op":"source"},
            {"id":"f","op":"shift","inputs":["p"],"params":{"bars":2}},
            {"id":"out","op":"pct","inputs":["f","p"]}],"outputs":[{"node":"out"}]});
        let reference = evaluate(&native, &data).unwrap();
        assert_eq!(actual.values["out"], reference.values["out"]);
        assert_eq!(
            actual.values["out"],
            [Some(300.), None, None, None, Some(300.), None, None]
        );
        assert_eq!(actual.lookahead["out"], 2);
        let offset = calculate(definition("lead(lag(x, 2), 1)"), &prices);
        assert_eq!(offset.lookahead["out"], 0);
        assert_eq!(offset.values["out"][2], Some(2.));
        let z = calculate(with_window("tanh(zscore(x,n))"), &prices);
        assert_eq!(
            z.values["out"],
            [
                None,
                Some(1_f64.tanh()),
                Some(1_f64.tanh()),
                None,
                None,
                Some(1_f64.tanh()),
                Some(1_f64.tanh())
            ]
        );
    }

    #[test]
    fn arithmetic_precedence_conditions_and_scalar_domain() {
        let prices = [
            Some(-2.),
            Some(-1.),
            Some(0.),
            Some(1.),
            None,
            Some(3.),
            Some(4.),
        ];
        let values = |expr| -> Series {
            calculate(definition(expr), &prices)
                .values
                .remove("out")
                .unwrap()
        };
        assert_eq!(
            values("where(x >= 1 && x != 3, 10 + 2 * x, signed_pow(x,2))"),
            [
                Some(-4.),
                Some(-1.),
                Some(0.),
                Some(12.),
                None,
                Some(9.),
                Some(18.)
            ]
        );
        assert_eq!(
            values("!(x < 0 || x == 3)"),
            [
                Some(0.),
                Some(0.),
                Some(1.),
                Some(1.),
                None,
                Some(0.),
                Some(1.)
            ]
        );
        assert_eq!(
            values("sqrt(x)"),
            [
                None,
                None,
                Some(0.),
                Some(1.),
                None,
                Some(3_f64.sqrt()),
                Some(2.)
            ]
        );
        assert_eq!(values("pow(x,.5)"), values("sqrt(x)"));
        assert_eq!(
            values("clip(x,-1,maximum(1,minimum(x,2)))"),
            [
                Some(-1.),
                Some(-1.),
                Some(0.),
                Some(1.),
                None,
                Some(2.),
                Some(2.)
            ]
        );
        assert_eq!(values("clip(x,2,-1)"), [None; 7]);
        assert_eq!(
            values("log(x)"),
            [
                None,
                None,
                None,
                Some(0.),
                None,
                Some(3_f64.ln()),
                Some(4_f64.ln())
            ]
        );
        assert_eq!(
            values("exp(x * 1e3)"),
            [Some(0.), Some(0.), Some(1.), None, None, None, None]
        );
        assert_eq!(values("signed_pow(x,-1)")[2], None);
        assert_eq!(values("where(x <= 0, -x, +x)"), values("abs(x)"));
        let abstain = [None, None, None, Some(1.), None, Some(3.), Some(4.)];
        assert_eq!(values("where(x > 0, x, missing())"), abstain);
        assert_eq!(values("where(x > 0, x, log(-1))"), abstain);
        assert_eq!(values("where(x > 0, x, 1/0)"), abstain);
    }

    #[test]
    fn reusable_calls_preserve_instance_ids_and_overrides_without_collisions() {
        let raw = json!({"version":1,"name":"pinned","custom_nodes":{"metadata":"untouched"},"nodes":[
            {"id":"chain","op":"user.alias.v1","inputs":["_cf1"]},
            {"id":"_cf1","op":CUSTOM,"inputs":["_cf0"],"params":{"n":3}},
            {"id":"short","op":CUSTOM,"inputs":["_cf0"]},
            {"id":"const_out","op":"user.const.v1"},
            {"id":"_cf0","op":"source"}],"outputs":[{"node":"chain"},{"node":"short"},{"node":"const_out"}]});
        let pinned = HashMap::from([
            (CUSTOM.into(), with_window("lead(x,n) + 2")),
            ("user.alias.v1".into(), definition("x")),
            (
                "user.const.v1".into(),
                json!({"name":"Constant","inputs":[],"expression":"3 + 5 * 2"}),
            ),
        ]);
        let expanded = expand(&raw, &pinned).unwrap();
        assert_eq!(expanded["custom_nodes"], raw["custom_nodes"]);
        assert_eq!(expanded["outputs"], raw["outputs"]);
        assert_eq!(raw["nodes"][1]["op"], CUSTOM);
        let ids: HashSet<_> = expanded["nodes"]
            .as_array()
            .unwrap()
            .iter()
            .map(|n| n["id"].as_str().unwrap())
            .collect();
        assert_eq!(ids.len(), expanded["nodes"].as_array().unwrap().len());
        let data = HashMap::from([("close".into(), [1., 2., 4., 8., 16.].map(Some).to_vec())]);
        let result = evaluate(&expanded, &data).unwrap();
        assert_eq!(result.lookahead["chain"], 3);
        assert_eq!(result.lookahead["short"], 2);
        assert_eq!(
            result.values["chain"],
            [Some(10.), Some(18.), None, None, None]
        );
        assert_eq!(
            result.values["short"],
            [Some(6.), Some(10.), Some(18.), None, None]
        );
        assert_eq!(result.values["const_out"], [Some(13.); 5]);
    }

    #[test]
    fn rejects_invalid_formulas_parameters_and_expanded_graphs() {
        for expr in [
            "",
            "x);alert(1)",
            "foo(x)",
            "close",
            "(x + 1",
            "x x",
            "mean(x)",
            "mean(x,x)",
            "mean(x,-1)",
            "lag(x,1.5)",
            "gauss(x,721)",
            "1e9999",
            "missing(x)",
        ] {
            assert!(validate_definition(&definition(expr)).is_err(), "{expr}");
        }
        assert!(validate_definition(&definition(&"x".repeat(2049))).is_err());
        assert!(validate_definition(&definition(&format!(
            "{}x{}",
            "abs(".repeat(40),
            ")".repeat(40)
        )))
        .is_err());
        assert!(validate_definition(&definition(&vec!["x"; 110].join(" + "))).is_err());
        for params in [
            json!([{"key":"x","default":1,"min":0,"max":2,"step":1}]),
            json!([{"key":"n","default":6,"min":1,"max":5,"step":1}]),
            json!([{"key":"n","default":2,"min":1,"max":5,"step":0}]),
        ] {
            let mut def = with_window("mean(x,n)");
            def["params"] = params;
            assert!(validate_definition(&def).is_err());
        }
        let pinned = HashMap::from([(CUSTOM.into(), with_window("mean(x,n)"))]);
        for args in [
            json!({"n":0}),
            json!({"n":2.5}),
            json!({"n":"2"}),
            json!({"unknown":1}),
        ] {
            assert!(expand(&single_graph(args), &pinned).is_err());
        }
        let mut broken = single_graph(json!({}));
        assert!(expand(&broken, &HashMap::new()).is_err());
        broken["nodes"][1]["inputs"] = json!(["absent"]);
        assert!(expand(&broken, &pinned).is_err());
        broken["nodes"][1]["inputs"] = json!(["out"]);
        assert!(expand(&broken, &pinned).is_err());
        broken["nodes"][1]["id"] = json!("p");
        assert!(expand(&broken, &pinned).is_err());
        let mut bad_default = with_window("mean(x,n - 2)");
        bad_default["params"][0]["max"] = json!(8);
        assert!(expand(
            &single_graph(json!({"n":8})),
            &HashMap::from([(CUSTOM.into(), bad_default)])
        )
        .is_err());
    }

    #[test]
    fn docs_describe_public_functions_and_private_kernels_stay_off_palette() {
        let language = language();
        for f in language["functions"].as_array().unwrap() {
            let name = f["name"].as_str().unwrap();
            assert!(f["signature"]
                .as_str()
                .unwrap()
                .starts_with(&format!("{name}(")));
            assert!(!f["description"].as_str().unwrap().is_empty());
        }
        let palette = catalog();
        assert!(["shape_dtw", "candle_dtw", "vmd_vintage", "campaign"].iter().all(|op| palette.as_array().unwrap().iter().any(|row| row["op"] == *op)));
        assert!(palette
            .as_array()
            .unwrap()
            .iter()
            .all(|n| !n["op"].as_str().unwrap().starts_with("_fx_")));
    }

    #[test]
    fn rolling_functions_match_native_operators_on_sparse_prices() {
        let prices = [
            Some(1.),
            Some(4.),
            Some(2.),
            Some(2.),
            None,
            Some(1.),
            Some(5.),
            Some(3.),
            Some(9.),
        ];
        let data = HashMap::from([("close".into(), prices.to_vec())]);
        for (f, op, key, setting) in [
            ("mean", "mean", "window", 3),
            ("std", "std", "window", 3),
            ("ema", "ema", "window", 3),
            ("min", "min", "window", 3),
            ("rolling_min", "min", "window", 3),
            ("max", "max", "window", 3),
            ("rolling_max", "max", "window", 3),
            ("efficiency", "efficiency", "window", 3),
            ("rsi", "rsi", "window", 3),
            ("rank", "rank", "window", 3),
            ("zscore", "zscore", "window", 3),
            ("tri", "tri", "radius", 1),
            ("gauss", "gauss", "radius", 1),
            ("threshold", "threshold", "band", 3),
            ("shift", "shift", "bars", -1),
        ] {
            let graph = json!({"version":1,"nodes":[{"id":"p","op":"source"},
                {"id":"out","op":op,"inputs":["p"],"params":{(key):setting}}],"outputs":[{"node":"out"}]});
            let native = evaluate(&graph, &data).unwrap();
            let custom = calculate(definition(&format!("{f}(x, {setting})")), &prices);
            assert_eq!(custom.values["out"], native.values["out"], "{f}");
            assert_eq!(custom.lookahead["out"], native.lookahead["out"], "{f}");
        }
        let r = calculate(definition("corr(x,-x,3)"), &prices);
        assert!((r.values["out"][2].unwrap() + 1.).abs() < 1e-12);
        assert!(r.values["out"][6].is_none());
    }
}
