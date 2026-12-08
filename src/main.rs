use btc_quant_lab::{engine, formula};
mod experiments;
mod market;
mod nodes;
mod recordings;
mod spot_tape;
mod store;

use serde_json::{json, Value};
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{mpsc, Arc, Mutex, RwLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tiny_http::{Header, Method, Request, Response, Server};

#[derive(Debug)]
pub(crate) struct ApiError(u16, Value);
type ApiResult<T> = Result<T, ApiError>;
fn bad(s: impl ToString) -> ApiError {
    ApiError(400, json!({"error":s.to_string()}))
}
fn not_found(s: impl ToString) -> ApiError {
    ApiError(404, json!({"error":s.to_string()}))
}
fn internal(s: impl ToString) -> ApiError {
    ApiError(500, json!({"error":s.to_string()}))
}
fn busy(s: &str) -> ApiError {
    ApiError(429, json!({"error":s}))
}
fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

#[derive(Default)]
pub(crate) struct Timings {
    pub eval: Duration,
    pub prepare: Duration,
    pub cleanup: Duration,
    pub assemble: Duration,
    pub encode: Duration,
    pub persist: Duration,
}
impl Timings {
    fn header(&self, total: Duration) -> String {
        let dispatch = total.saturating_sub(
            self.eval + self.assemble + self.encode + self.persist + self.prepare + self.cleanup,
        );
        format!("dispatch;dur={:.3}, eval;dur={:.3}, assemble;dur={:.3}, encode;dur={:.3}, persist;dur={:.3}, prepare;dur={:.3}, cleanup;dur={:.3}",
                dispatch.as_secs_f64()*1000., self.eval.as_secs_f64()*1000., self.assemble.as_secs_f64()*1000.,
                self.encode.as_secs_f64()*1000., self.persist.as_secs_f64()*1000., self.prepare.as_secs_f64()*1000., self.cleanup.as_secs_f64()*1000.)
    }
}

struct App {
    root: PathBuf,
    web: PathBuf,
    port: u16,
    python: String,
    data: RwLock<Arc<market::Dataset>>,
    intraday: Option<Arc<market::Dataset>>,
    intraday_clock: Option<Arc<market::Dataset>>,
    hawkes_reference: Option<Arc<market::Dataset>>,
    evaluating: Mutex<()>,
    backtesting: Mutex<()>,
    engine_sha256: String,
    backtest_home: PathBuf,
    refreshing: Mutex<()>,
    research: experiments::Research,
}

fn header<'a>(req: &'a Request, name: &'static str) -> Option<&'a str> {
    req.headers()
        .iter()
        .find(|h| h.field.equiv(name))
        .map(|h| h.value.as_str())
}

fn check_origin(req: &Request, app: &App) -> ApiResult<()> {
    let host = header(req, "Host").unwrap_or("").to_ascii_lowercase();
    let local = ["127.0.0.1", "localhost"]
        .iter()
        .any(|h| host == format!("{h}:{}", app.port) || (app.port == 80 && host == *h));
    if !local {
        return Err(ApiError(
            403,
            json!({"error":"Use the local Quant Lab URL"}),
        ));
    }
    if !matches!(req.method(), Method::Get | Method::Head) {
        if let Some(origin) = header(req, "Origin") {
            if !origin.eq_ignore_ascii_case(&format!("http://{host}")) {
                return Err(ApiError(
                    403,
                    json!({"error":"Changes must come from the local application"}),
                ));
            }
        }
        if header(req, "Sec-Fetch-Site") == Some("cross-site") {
            return Err(ApiError(
                403,
                json!({"error":"Cross-site changes are blocked"}),
            ));
        }
        if !header(req, "Content-Type")
            .unwrap_or("")
            .split(';')
            .next()
            .unwrap_or("")
            .trim()
            .eq_ignore_ascii_case("application/json")
        {
            return Err(ApiError(415, json!({"error":"Send application/json"})));
        }
    }
    Ok(())
}

fn body(req: &mut Request) -> ApiResult<Value> {
    const LIMIT: usize = 262_144;
    let large = || ApiError(413, json!({"error":"Request exceeds the 256 KiB limit"}));
    if req.body_length().is_some_and(|n| n > LIMIT) {
        return Err(large());
    }
    let mut bytes = vec![];
    req.as_reader()
        .take((LIMIT + 1) as u64)
        .read_to_end(&mut bytes)
        .map_err(bad)?;
    if bytes.len() > LIMIT {
        return Err(large());
    }
    let result: Value =
        serde_json::from_slice(&bytes).map_err(|e| bad(format!("Invalid JSON: {e}")))?;
    if !result.is_object() {
        return Err(bad("Expected a JSON object"));
    }
    Ok(result)
}

fn refresh(app: &App) -> ApiResult<Value> {
    let _guard = app
        .refreshing
        .try_lock()
        .map_err(|_| busy("A data refresh is already running"))?;
    let file_lock = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(app.root.join("data/.refresh.lock"))
        .map_err(internal)?;
    match file_lock.try_lock() {
        Ok(()) => (),
        Err(fs::TryLockError::WouldBlock) => {
            return Err(busy("Another server is refreshing this archive"))
        }
        Err(fs::TryLockError::Error(e)) => return Err(internal(e)),
    }
    let path = market::active_path(&app.root.join("data"));
    let mut command = Command::new(&app.python);
    command
        .arg(app.root.join("refresh_data.py"))
        .arg("--data")
        .arg(&path)
        .current_dir(&app.root)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000);
    }
    let mut child = command
        .spawn()
        .map_err(|e| internal(format!("Could not start data refresh: {e}")))?;
    let started = Instant::now();
    while child.try_wait().map_err(internal)?.is_none() {
        if started.elapsed() > Duration::from_secs(120) {
            let _ = child.kill();
            let _ = child.wait();
            return Err(ApiError(504, json!({"error":"Data refresh timed out"})));
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    let output = child.wait_with_output().map_err(internal)?;
    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let stdout = String::from_utf8_lossy(&output.stdout);
        let detail = if stderr.trim().is_empty() {
            stdout.trim()
        } else {
            stderr.trim()
        };
        return Err(ApiError(
            502,
            json!({"error":format!("Data refresh failed: {}", detail.chars().take(1200).collect::<String>())}),
        ));
    }
    let report: Value = serde_json::from_slice(&output.stdout).map_err(internal)?;
    let new = Arc::new(market::Dataset::load(&market::active_path(&app.root.join("data")))?);
    let info = new.info();
    *app.data
        .write()
        .map_err(|_| internal("Could not replace market data"))? = new;
    Ok(json!({"dataset":info,"refresh":report}))
}

fn graph_dataset(app: &App, graph: &Value) -> ApiResult<Arc<market::Dataset>> {
    match graph.get("dataset_id") {
        None => app.data.read().map(|d| Arc::clone(&d)).map_err(|_| internal("Could not read dataset")),
        Some(v) if v == "btc-5m-noise-v1" => app.intraday.clone()
            .ok_or_else(|| not_found("BTC 5m study tape not installed")),
        Some(v) if v == "btc-5m-clock-v1" => app.intraday_clock.clone()
            .ok_or_else(|| not_found("BTC 5m clock study tape not installed")),
        Some(v) if v == "btc-1h-hawkes-github-v1" => app.hawkes_reference.clone()
            .ok_or_else(|| not_found("Hawkes GitHub reference tape not installed")),
        _ => Err(bad("Unknown graph dataset_id")),
    }
}

fn api(req: &mut Request, app: &App, path: &str) -> ApiResult<Value> {
    let method = req.method().clone();
    let exps = app.root.join("data/experiments");
    let runs = app.root.join("data/runs");
    let node_dir = app.root.join("data/nodes");
    match (method, path) {
        (Method::Get, "/api/health") => {
            let bridge = app.root.join("mcp_server.py");
            let path = bridge.to_string_lossy();
            let path = path.strip_prefix(r"\\?\").unwrap_or(&path);
            Ok(json!({"ok":true,"status":"ok","service":"btc-quant-lab","version":1,"engine_sha256":app.engine_sha256,
                "local_mcp":{"python":app.python, "bridge":path, "keyed_launch":true,
                             "bridge_present":bridge.is_file(), "diagnostic_present":app.root.join("check_mcp.py").is_file()}}))
        }
        (Method::Get, "/api/catalog") => nodes::list(&node_dir, true),
        (Method::Get, "/api/nodes") => nodes::list(&node_dir, false),
        (Method::Get, "/api/nodes/language") => Ok(formula::language()),
        (Method::Get, path) if path.starts_with("/api/nodes/") => {
            nodes::get(&node_dir, &path[11..])
        }
        (Method::Put, path) if path.starts_with("/api/nodes/") => {
            nodes::save(&node_dir, &path[11..], &body(req)?)
        }
        (Method::Get, "/api/dataset") => Ok(graph_dataset(app, &Value::Null)?.info()),
        (Method::Get, "/api/datasets/btc-5m-noise-v1") =>
            Ok(graph_dataset(app, &json!({"dataset_id":"btc-5m-noise-v1"}))?.info()),
        (Method::Get, "/api/datasets/btc-5m-clock-v1") =>
            Ok(graph_dataset(app, &json!({"dataset_id":"btc-5m-clock-v1"}))?.info()),
        (Method::Get, "/api/datasets/btc-1h-hawkes-github-v1") =>
            Ok(graph_dataset(app, &json!({"dataset_id":"btc-1h-hawkes-github-v1"}))?.info()),
        (Method::Get, "/api/experiments") => store::experiments(&exps),
        (Method::Get, path) if path.starts_with("/api/experiments/") => {
            store::experiment(&exps, &path[17..])
        }
        (Method::Put, path) if path.starts_with("/api/experiments/") => {
            let req = body(req)?;
            let expected = req["expected_revision"]
                .as_u64()
                .ok_or_else(|| bad("Supply expected_revision (0 for a new experiment)"))?;
            let (graph, executable) = nodes::prepare(&node_dir, &req["graph"])?;
            let checked = graph_dataset(app, &graph)?.validate(&graph, &executable)?;
            store::save(
                &exps,
                &path[17..],
                expected,
                &graph,
                checked["graph_hash"].as_str().unwrap_or_default(),
            )
        }
        (Method::Get, "/api/runs") => store::runs(&runs),
        (Method::Get, path) if path.starts_with("/api/runs/") => {
            if let Some(key) = path[10..].strip_suffix("/manifest") {
                recordings::read(&runs,key,true,None)
            } else { store::run(&runs,&path[10..]) }
        }
        (Method::Post, path) if path.starts_with("/api/runs/") && path.ends_with("/window") => {
            recordings::read(&runs,path[10..].strip_suffix("/window").unwrap(),false,Some(&body(req)?))
        }
        (Method::Post, "/api/validate") => {
            let (graph, executable) = nodes::prepare(&node_dir, &body(req)?["graph"])?;
            graph_dataset(app, &graph)?.validate(&graph, &executable)
        }
        (Method::Post, "/api/refresh") => {
            if req.body_length() != Some(0) {
                body(req)?;
            }
            refresh(app)
        }
        (_, _) => Err(not_found("Unknown API route or HTTP method")),
    }
}

fn calculate(
    req: &mut Request,
    app: &App,
    path: &str,
    timings: &mut Timings,
) -> ApiResult<market::Reply> {
    let mut input = body(req)?;
    let recording = path == "/api/run";
    let format = match input.get("response_format") {
        None => "full",
        Some(v) => v
            .as_str()
            .ok_or_else(|| bad("response_format must be a string"))?,
    };
    let (compact, summary) = match (recording, format) {
        (_, "full") => (false, false),
        (false, "compact") => (true, false),
        (true, "summary") => (false, true),
        _ => {
            return Err(bad(
                "Use full or compact for a preview, and full or summary for a saved run",
            ))
        }
    };
    let cache = input.get("market_cache").cloned().unwrap_or(Value::Null);
    let _guard = app
        .evaluating
        .try_lock()
        .map_err(|_| busy("Another calculation is running; retry shortly"))?;
    let preparing = Instant::now();
    if path == "/api/nodes/test" {
        input = nodes::test_request(&input)?;
    }
    let (graph, executable) = nodes::prepare(&app.root.join("data/nodes"), &input["graph"])?;
    input["graph"] = graph;
    timings.prepare = preparing.elapsed();
    let dataset = graph_dataset(app, &input["graph"])?;
    let result = dataset.simulation(&input, &executable, recording, compact, &cache, timings)?;
    if let market::Reply::Json(record) = result {
        let start = Instant::now();
        let saved = store::save_run(&app.root.join("data/runs"), record, &dataset)?;
        timings.persist = start.elapsed();
        if summary {
            let start = Instant::now();
            let reply = store::run_summary(&saved)?;
            timings.assemble += start.elapsed();
            let start = Instant::now();
            drop(saved);
            timings.cleanup += start.elapsed();
            return Ok(market::Reply::Json(reply));
        }
        Ok(market::Reply::Json(saved))
    } else {
        Ok(result)
    }
}

fn static_asset(app: &App, path: &str) -> ApiResult<(Vec<u8>, &'static str)> {
    let name = if path == "/" {
        "index.html"
    } else {
        path.strip_prefix('/').unwrap_or("")
    };
    if name.is_empty()
        || name.starts_with('.')
        || !name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"-_.".contains(&c))
    {
        return Err(not_found("Unknown asset"));
    }
    let mime = match Path::new(name).extension().and_then(|v| v.to_str()) {
        Some("json") if matches!(name, "templates.json" | "openapi.json") => "application/json",
        Some("html") => "text/html; charset=utf-8",
        Some("css") => "text/css; charset=utf-8",
        Some("js" | "mjs") => "text/javascript; charset=utf-8",
        Some("svg") => "image/svg+xml",
        Some("png") => "image/png",
        Some("ico") => "image/x-icon",
        Some("woff2") => "font/woff2",
        _ => return Err(not_found("Unknown asset type")),
    };
    let canonical = app
        .web
        .join(name)
        .canonicalize()
        .map_err(|_| not_found("Asset not found"))?;
    if !canonical.starts_with(&app.web) || !canonical.is_file() {
        return Err(not_found("Asset not found"));
    }
    Ok((fs::read(canonical).map_err(internal)?, mime))
}

fn send(
    req: Request,
    status: u16,
    bytes: Vec<u8>,
    mime: &str,
    timings: Option<&str>,
    digest: Option<&str>,
) {
    let mut r = Response::from_data(bytes).with_status_code(status);
    for (name, value) in [
        ("Content-Type", mime),
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
    ] {
        if let Ok(h) = Header::from_bytes(name.as_bytes(), value.as_bytes()) {
            r.add_header(h);
        }
    }
    if let Some(value) = timings {
        if let Ok(header) = Header::from_bytes(b"Server-Timing", value.as_bytes()) {
            r.add_header(header);
        }
    }
    if let Some(digest) = digest {
        r.add_header(Header::from_bytes(b"X-Content-SHA256", digest.as_bytes()).unwrap());
        r.add_header(Header::from_bytes(b"ETag", format!("\"{digest}\"").as_bytes()).unwrap());
    }
    let _ = req.respond(r);
}

fn handle(mut req: Request, app: &App) {
    let started = Instant::now();
    let mut timings = Timings::default();
    let path = req.url().split('?').next().unwrap_or("").to_owned();
    let mut digest = None;
    let result = check_origin(&req, app).and_then(|_| {
        let backtest = path == "/api/backtests" || path.starts_with("/api/backtests/");
        let sweep = path == "/api/backtest-sweeps" || path.starts_with("/api/backtest-sweeps/");
        if sweep || backtest || path.starts_with("/api/research/") {
            if req.method() == &Method::Post {
                let expected = format!("http://{}", header(&req, "Host").unwrap_or(""));
                let mut origins = req.headers().iter().filter(|h| h.field.equiv("Origin"));
                if origins.next().map(|h| h.value.as_str()) != Some(expected.as_str()) || origins.next().is_some() {
                    return Err(ApiError(403, json!({"error":"Research changes require the exact local application Origin"})));
                }
            }
            let input = if req.method() == &Method::Post {
                body(&mut req)?
            } else {
                json!({})
            };
            if backtest {
                return Ok((experiments::graph_backtests(app, req.method(), &path, &input)?, "application/json"));
            }
            let (bytes, hash) = if sweep { experiments::sweep_route(app, req.method(), &path, &input)? }
                else { experiments::route(app, req.method(), &path, &input)? };
            digest = hash;
            Ok((bytes, "application/json"))
        } else if path.starts_with("/api/") {
            let result = if req.method() == &Method::Post
                && matches!(
                    path.as_str(),
                    "/api/run" | "/api/preview" | "/api/nodes/test"
                ) {
                calculate(&mut req, app, &path, &mut timings)?
            } else {
                market::Reply::Json(api(&mut req, app, &path)?)
            };
            let v = match result {
                market::Reply::Encoded(bytes) => return Ok((bytes, "application/json")),
                market::Reply::Json(value) => value,
            };
            let start = Instant::now();
            let bytes = serde_json::to_vec(&v).map_err(internal)?;
            timings.encode = start.elapsed();
            let cleanup = Instant::now();
            drop(v);
            timings.cleanup += cleanup.elapsed();
            Ok((bytes, "application/json"))
        } else if matches!(req.method(), Method::Get | Method::Head) {
            static_asset(app, &path)
        } else {
            Err(ApiError(405, json!({"error":"Method not allowed"})))
        }
    });
    let measured = path
        .starts_with("/api/")
        .then(|| timings.header(started.elapsed()));
    match result {
        Ok((bytes, mime)) => {
            let unchanged = digest.as_ref().is_some_and(|s| {
                header(&req, "If-None-Match") == Some(format!("\"{s}\"").as_str())
            });
            let (status, bytes) = if unchanged {
                (304, Vec::new())
            } else {
                (200, bytes)
            };
            send(
                req,
                status,
                bytes,
                mime,
                measured.as_deref(),
                digest.as_deref(),
            )
        }
        Err(ApiError(code, error)) => send(
            req,
            code,
            error.to_string().into_bytes(),
            "application/json",
            measured.as_deref(),
            None,
        ),
    }
}

fn serve() -> Result<(), String> {
    let mut args = std::env::args().skip(1);
    let mut root = std::env::current_dir().map_err(|e| e.to_string())?;
    let mut port = 8765u16;
    let mut migrate_recordings = false;
    let mut python = std::env::var("QUANT_LAB_PYTHON").unwrap_or_else(|_| "python".to_owned());
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--migrate-recordings" => migrate_recordings = true,
            "--root" => root = PathBuf::from(args.next().ok_or("Missing root")?),
            "--port" => {
                port = args
                    .next()
                    .ok_or("Missing port")?
                    .parse()
                    .map_err(|_| "Invalid port")?
            }
            "--python" => python = args.next().ok_or("Missing Python interpreter")?,
            _ => return Err(format!("Unknown option: {arg}")),
        }
    }
    if !root.join("web").is_dir() && root.join("quant-lab/web").is_dir() {
        root = root.join("quant-lab");
    }
    let root = root.canonicalize().map_err(|e| e.to_string())?;
    let web = root
        .join("web")
        .canonicalize()
        .map_err(|e| format!("Missing web directory: {e}"))?;
    for d in ["experiments", "runs", "nodes"] {
        fs::create_dir_all(root.join("data").join(d)).map_err(|e| e.to_string())?;
    }
    let data =
        market::Dataset::load(&market::active_path(&root.join("data"))).map_err(|e| e.1.to_string())?;
    if migrate_recordings {
        println!("{}", recordings::migrate(&root.join("data"),&data).map_err(|e| e.1.to_string())?);
        return Ok(());
    }
    let server = Server::http(("127.0.0.1", port))
        .map_err(|e| format!("Could not open loopback listener: {e}"))?;
    let actual_port = server
        .server_addr()
        .to_ip()
        .ok_or("Expected TCP address")?
        .port();
    let mut engine_file = fs::File::open(std::env::current_exe().map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
    use sha2::{Digest, Sha256};
    let mut engine_hash = Sha256::new();
    std::io::copy(&mut engine_file, &mut engine_hash).map_err(|e| e.to_string())?;
    let app = Arc::new(App {
        engine_sha256: format!("{:x}", engine_hash.finalize()),
        research: experiments::Research::new(&root),
        backtesting: Mutex::new(()),
        backtest_home: std::env::var_os("QUANT_LAB_BACKTEST_HOME").map(PathBuf::from)
            .unwrap_or_else(|| root.join("data/backtests")),
        web,
        port: actual_port,
        python,
        intraday: {
            let path = root.join("data/intraday-noise/tape.json");
            if path.is_file() {
                Some(Arc::new(market::Dataset::load_grid(&path, 300).map_err(|e| e.1.to_string())?))
            } else { None }
        },
        intraday_clock: {
            let path = root.join("data/intraday-clock/tape.json");
            if path.is_file() {
                Some(Arc::new(market::Dataset::load_grid(&path, 300).map_err(|e| e.1.to_string())?))
            } else { None }
        },
        hawkes_reference: {
            let path = root.join("data/hawkes-reference/tape.json");
            if path.is_file() {
                Some(Arc::new(market::Dataset::load(&path).map_err(|e| e.1.to_string())?))
            } else { None }
        },
        data: RwLock::new(Arc::new(data)),
        root,
        evaluating: Mutex::new(()),
        refreshing: Mutex::new(()),
    });
    let (tx, rx) = mpsc::sync_channel::<Request>(12);
    let rx = Arc::new(Mutex::new(rx));
    for _ in 0..4 {
        let receiver = Arc::clone(&rx);
        let state = Arc::clone(&app);
        std::thread::spawn(move || loop {
            let request = match receiver.lock() {
                Ok(q) => q.recv(),
                Err(_) => break,
            };
            match request {
                Ok(r) => handle(r, &state),
                Err(_) => break,
            }
        });
    }
    println!("BTC Quant Lab listening on http://127.0.0.1:{actual_port}/");
    for req in server.incoming_requests() {
        if let Err(mpsc::TrySendError::Full(req)) = tx.try_send(req) {
            send(
                req,
                503,
                br#"{"error":"Server busy; retry shortly"}"#.to_vec(),
                "application/json",
                None,
                None,
            );
        }
    }
    Ok(())
}

fn main() {
    if let Err(e) = serve() {
        eprintln!("{e}");
        std::process::exit(1);
    }
}
