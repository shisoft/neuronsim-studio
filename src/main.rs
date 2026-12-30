mod catalog;
mod dataset;
#[path = "../worker/src/execution.rs"]
mod execution;
mod jobs;
mod replay;

use anyhow::{Context, Result, bail};
use axum::{
    Json, Router,
    body::{Body, to_bytes},
    extract::{ConnectInfo, State},
    http::{Request, StatusCode, header},
    response::{IntoResponse, Response},
};
use ipnet::Ipv4Net;
use serde_json::{Value as V, json};
use std::{
    collections::{HashMap, HashSet},
    fs,
    io::Write,
    net::{Ipv4Addr, SocketAddr},
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
};
use tower::ServiceExt;
use tower_http::services::ServeFile;
use uuid::Uuid;

type Query = HashMap<String, String>;
struct App {
    root: PathBuf,
    state: PathBuf,
    config: V,
    catalog: Mutex<V>,
    runtimes: Mutex<V>,
    hosts: HashSet<String>,
    networks: Vec<Ipv4Net>,
    datasets: Mutex<HashMap<String, Arc<dataset::Dataset>>>,
    sizes: Mutex<HashMap<PathBuf, V>>,
    recordings: Mutex<std::collections::VecDeque<(PathBuf, Arc<replay::Recording>)>>,
    operations: Mutex<()>,
    local: jobs::Local,
}
#[derive(Debug)]
struct ApiError(u16, String);
impl std::fmt::Display for ApiError {
    fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        f.write_str(&self.1)
    }
}
impl std::error::Error for ApiError {}
fn bad<T>(s: impl Into<String>) -> Result<T> {
    Err(ApiError(400, s.into()).into())
}
fn missing<T>(s: impl Into<String>) -> Result<T> {
    Err(ApiError(404, s.into()).into())
}
fn read(path: impl AsRef<Path>) -> Result<V> {
    let file = fs::File::open(path.as_ref())
        .with_context(|| format!("opening {}", path.as_ref().display()))?;
    Ok(serde_json::from_reader(std::io::BufReader::new(file))?)
}
fn write(path: &Path, value: &V) -> Result<()> {
    let parent = path.parent().context("missing parent")?;
    fs::create_dir_all(parent)?;
    let mut tmp = tempfile::NamedTempFile::new_in(parent)?;
    {
        let mut writer = std::io::BufWriter::new(tmp.as_file_mut());
        serde_json::to_writer(&mut writer, value)?;
        writer.flush()?;
    }
    tmp.persist(path)?;
    Ok(())
}
fn s(v: &V) -> &str {
    v.as_str().unwrap_or("")
}
fn id() -> String {
    Uuid::new_v4().simple().to_string()
}
fn strings(v: &V) -> impl Iterator<Item = &str> {
    v.as_array().into_iter().flatten().filter_map(V::as_str)
}
fn overlay(mut a: V, b: &V) -> V {
    if let Some(obj) = b.as_object() {
        for (k, v) in obj {
            a[k] = v.clone();
        }
    }
    a
}
enum Reply {
    SomaCsv(Arc<replay::Recording>),
    Json(V, u16),
    File(PathBuf, bool),
}
fn ok(v: V) -> Result<Reply> {
    Ok(Reply::Json(v, 200))
}
impl App {
    fn route(self: &Arc<Self>, post: bool, path: &str, q: Query, body: V) -> Result<Reply> {
        let parts = path.trim_matches('/').split('/').collect::<Vec<_>>();
        match (post, parts.as_slice()) {
            (false, [""] | ["style.css"] | ["app.js"]) => Ok(Reply::File(
                self.root
                    .join("web")
                    .join(if path == "/" { "index.html" } else { parts[0] }),
                false,
            )),
            (false, ["api", "catalog"]) => ok(self.public_catalog()?),
            (false, ["api", "catalog", "manage"]) => ok(self.list_catalog(true)?),
            (false, ["api", "catalog", "runtimes", key, "source"]) => ok(
                json!({"source": if q.get("scope").is_some_and(|scope|scope=="launch") {self.launch_source(key,q.get("file").map(String::as_str).unwrap_or(""))?} else {self.source(key,q.get("file").map(String::as_str).unwrap_or(""))?}}),
            ),
            (true, ["api", "catalog", "import-runtime"]) => {
                Ok(Reply::Json(self.import_runtime(&body)?, 201))
            }
            (true, ["api", "catalog", kind]) => {
                Ok(Reply::Json(self.change(kind, None, &body)?, 201))
            }
            (true, ["api", "catalog", kind, key]) => ok(self.change(kind, Some(key), &body)?),
            (false, ["api", "compute", "status"]) => {
                ok(self.compute_status(q.get("resources").is_some_and(|v| v == "1"))?)
            }
            (false, ["api", "datasets", key, tail @ ..]) => self.dataset_route(key, tail, &q),
            (true, ["api", "estimate"]) => ok(self.estimate_request(&body)?),
            (true, ["api", "compartment-default"]) => ok(self.compartments(&body)?),
            (true, ["api", "runs"]) => Ok(Reply::Json(self.launch(&body)?, 201)),
            (true, ["api", "sweeps"]) => Ok(Reply::Json(self.sweep(&body, false)?, 201)),
            (true, ["api", "sweeps", "estimate"]) => ok(self.sweep(&body, true)?),
            (false, ["api", "runs"]) => ok(self.runs(q.get("summary").is_some_and(|v| v == "1"))?),
            (true, ["api", "runs", key, "retry"]) => Ok(Reply::Json(self.retry(key)?, 201)),
            (true, ["api", "runs", key, "cancel"]) => ok(self.cancel(key)?),
            (false, ["api", "runs", key, op]) => self.run_route(key, op, &q),
            _ => missing("Resource unavailable"),
        }
    }
}

fn error(code: u16, message: &str) -> Response {
    let mut r = (
        StatusCode::from_u16(code).unwrap(),
        Json(json!({"error":message})),
    )
        .into_response();
    r.headers_mut()
        .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
    r
}
async fn handle(
    State(app): State<Arc<App>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    req: Request<Body>,
) -> Response {
    if !app
        .networks
        .iter()
        .any(|n| matches!(peer.ip(),std::net::IpAddr::V4(ip) if n.contains(&ip)))
    {
        return error(403, "Client is outside the trusted network");
    }
    let host = req
        .headers()
        .get(header::HOST)
        .and_then(|h| h.to_str().ok())
        .unwrap_or("")
        .to_owned();
    if !app
        .hosts
        .contains(&host.split(':').next().unwrap_or("").to_lowercase())
    {
        return error(403, "Host does not match this workspace");
    }
    let post = req.method() == axum::http::Method::POST;
    if !post && req.method() != axum::http::Method::GET {
        return error(405, "Method unavailable");
    }
    let path = req.uri().path().to_owned();
    let mut query = Query::new();
    for (k, v) in url::form_urlencoded::parse(req.uri().query().unwrap_or("").as_bytes()) {
        if !v.is_empty() {
            query.entry(k.into_owned()).or_insert(v.into_owned());
        }
    }
    let (parts, stream) = req.into_parts();
    let mut body = V::Null;
    if post {
        if let Some(origin) = parts.headers.get(header::ORIGIN) {
            let parsed = origin.to_str().ok().and_then(|s| url::Url::parse(s).ok());
            if !parsed.is_some_and(|u| {
                u[url::Position::BeforeHost..url::Position::AfterPort].eq_ignore_ascii_case(&host)
            }) {
                return error(403, "Origin does not match this workspace");
            }
        }
        let large = matches!(
            path.trim_end_matches('/'),
            "/api/estimate"
                | "/api/compartment-default"
                | "/api/runs"
                | "/api/sweeps"
                | "/api/sweeps/estimate"
        );
        let limit = if path == "/api/catalog/import-runtime" {
            12 * 1024 * 1024
        } else if large {
            4000000
        } else {
            160000
        };
        if !parts
            .headers
            .get(header::CONTENT_TYPE)
            .and_then(|h| h.to_str().ok())
            .is_some_and(|v| {
                v.split(';')
                    .next()
                    .unwrap_or("")
                    .trim()
                    .eq_ignore_ascii_case("application/json")
            })
        {
            return error(400, "Expected application/json");
        }
        let Ok(bytes) = to_bytes(stream, limit).await else {
            return error(400, "Request exceeds JSON size limit");
        };
        match serde_json::from_slice(&bytes) {
            Ok(v) => body = v,
            Err(e) => return error(400, &e.to_string()),
        }
    }
    match tokio::task::spawn_blocking(move || app.route(post, &path, query, body)).await {
        Ok(Ok(Reply::Json(v, code))) => {
            let mut r = (StatusCode::from_u16(code).unwrap(), Json(v)).into_response();
            r.headers_mut()
                .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
            r
        }
        Ok(Ok(Reply::SomaCsv(recording))) => (
            [
                (header::CONTENT_TYPE, "text/csv; charset=utf-8"),
                (
                    header::CONTENT_DISPOSITION,
                    "attachment; filename=\"soma_voltage.csv\"",
                ),
                (header::CACHE_CONTROL, "private, no-store"),
            ],
            recording.soma_csv(),
        )
            .into_response(),
        Ok(Ok(Reply::File(path, download))) => {
            let name = path
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .into_owned();
            let response = ServeFile::new(path)
                .oneshot(Request::from_parts(parts, Body::empty()))
                .await
                .unwrap();
            if response.status() == StatusCode::NOT_FOUND {
                return error(404, "File unavailable");
            }
            let mut response = response.into_response();
            response.headers_mut().insert(
                header::CACHE_CONTROL,
                if name == "propagation.mp4" {
                    "private, no-cache"
                } else {
                    "no-cache"
                }
                .parse()
                .unwrap(),
            );
            if download && let Ok(h) = format!("attachment; filename=\"{name}\"").parse() {
                response
                    .headers_mut()
                    .insert(header::CONTENT_DISPOSITION, h);
            }
            response
        }
        Ok(Err(e)) => {
            if let Some(e) = e.downcast_ref::<ApiError>() {
                error(e.0, &e.1)
            } else {
                eprintln!("{e:#}");
                error(
                    503,
                    "Resource or scheduler unavailable. Check the server log.",
                )
            }
        }
        Err(e) => {
            eprintln!("{e}");
            error(503, "Worker unavailable")
        }
    }
}
#[tokio::main]
async fn main() -> Result<()> {
    let mut port = 8765;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--port" => port = args.next().context("expected port")?.parse::<u16>()?,
            "--help" | "-h" => {
                println!("neuronsim-studio [--port PORT]");
                return Ok(());
            }
            _ => bail!("Unknown option {arg}"),
        }
    }
    let root = std::env::current_dir()?;
    let config = catalog::settings(&root)?;
    let addresses: Vec<Ipv4Addr> = if config["listen_addresses"].is_null() {
        vec![Ipv4Addr::LOCALHOST]
    } else {
        strings(&config["listen_addresses"])
            .map(str::parse)
            .collect::<Result<_, _>>()?
    };
    if addresses.is_empty() {
        bail!("No listen addresses")
    }
    let hosts = addresses
        .iter()
        .map(ToString::to_string)
        .chain(["localhost".into()])
        .chain(strings(&config["public_hosts"]).map(str::to_lowercase))
        .collect();
    let networks = std::iter::once("127.0.0.0/8")
        .chain(strings(&config["trusted_clients"]))
        .map(str::parse)
        .collect::<Result<_, _>>()?;
    let state = PathBuf::from(
        config["state"]
            .as_str()
            .context("missing state directory")?,
    );
    fs::create_dir_all(&state)?;
    let (catalog, runtimes) = catalog::init(&config, &state)?;
    let app = Arc::new(App {
        root,
        state,
        config,
        catalog: Mutex::new(catalog),
        runtimes: Mutex::new(runtimes),
        hosts,
        networks,
        datasets: Default::default(),
        sizes: Default::default(),
        recordings: Default::default(),
        operations: Default::default(),
        local: Default::default(),
    });
    let mut listeners = Vec::new();
    for addr in addresses {
        listeners.push(tokio::net::TcpListener::bind((addr, port)).await?);
    }
    app.recover()?;
    let router = Router::new().fallback(handle).with_state(app);
    let mut servers = tokio::task::JoinSet::new();
    for listener in listeners {
        println!("NeuronSim Studio at http://{}", listener.local_addr()?);
        let service = router
            .clone()
            .into_make_service_with_connect_info::<SocketAddr>();
        servers.spawn(async move { axum::serve(listener, service).await });
    }
    servers.join_next().await.context("no listeners")???;
    Ok(())
}
