//! Local terminal slots live behind the real panel and gateway. The PTY worker
//! owns VM lifetimes. It never receives a panel cookie or vm2api client key.
mod accounting;
mod admission;
mod catalog;
pub(crate) mod client_admission;
mod controls;
mod egress;
pub(crate) mod linux;
pub(crate) mod monitor;
pub(crate) mod payload;
mod proxy_guard;
pub(crate) mod queue;
pub(crate) mod self_service;
pub(crate) mod timing;
mod trash;
pub(crate) mod usage_monitor;
mod workers;

use workers::Worker;

use crate::proxy::{GatewayDataPlane, GatewayHttpState, authenticate_and_peek_quota};
use axum::{
    Extension, Json,
    body::{Body, to_bytes},
    extract::{ConnectInfo, Request, State},
    response::{IntoResponse, Response},
    routing::{MethodRouter, post},
};
use bytes::Bytes;
use futures_util::{StreamExt, stream};
use gateway_ir::WireProtocol;
use gateway_store::ApiKeyAuthRecord;
use http::{HeaderMap, HeaderValue, Method, StatusCode, header, request::Parts, uri::Authority};
use serde_json::{Value, json};
use std::{
    net::{IpAddr, SocketAddr},
    sync::OnceLock,
    time::Duration,
};
use tokio::{
    sync::{mpsc, oneshot},
    time::Instant,
};
use vm2_panel::{
    acl::PanelRole,
    auth::{AuthContext, AuthKind},
    handlers::{RequestMeta, keys},
    routes::spec,
    state::PanelState,
};

type Reply<T> = Result<T, Response>;
const MAX_BODY: usize = 4 * 1024 * 1024;
// 4096 decoded ASCII characters, even when all are JSON Unicode escapes.
const LOGIN_CODE_BODY: usize = 32 * 1024;
const ROOT: &str = "/api/panel/terminal-slots";
const CREATE: &str = "/api/panel/vms/create";

/// Override the original panel routes themselves: integration delegates also
/// go through this router. Never silently create a legacy VM if the worker is down.
pub(crate) fn override_creation(
    routes: &mut Vec<(spec::Method, &'static str, MethodRouter<PanelState>)>,
) {
    if vm2_panel::terminal_origin::linux_docker() {
        routes.push((spec::Method::Post, CREATE, post(linux::create)));
        if workers::enabled() {
            routes.push((
                spec::Method::Delete,
                "/api/panel/cluster/nodes/:id",
                axum::routing::delete(workers::remove_node),
            ));
        }
        return;
    }
    routes.push((spec::Method::Post, CREATE, post(panel)));
    for path in [
        "/api/panel/vms/package",
        "/api/panel/gemini/environments",
        "/api/panel/gemini/package",
    ] {
        routes.push((
            spec::Method::Post,
            path,
            post(|| async {
                failure(
                    StatusCode::CONFLICT,
                    "terminal_slots_only",
                    "此分支只新建 Claude Code 终端槽，请到槽位页创建。",
                )
            }),
        ));
    }
}

fn failure(code: StatusCode, kind: &str, message: &str) -> Response {
    (code,[(header::CACHE_CONTROL,"no-store")],Json(json!({"ok":false,"type":"error","error":{"code":kind,"type":"api_error","message":message}}))).into_response()
}
fn offline() -> Response {
    failure(
        StatusCode::SERVICE_UNAVAILABLE,
        "terminal_offline",
        "终端槽服务未连接，请检查终端服务状态。",
    )
}
fn invalid() -> Response {
    failure(
        StatusCode::BAD_REQUEST,
        "invalid_terminal_request",
        "终端槽参数无效。",
    )
}
fn private() -> Response {
    failure(
        StatusCode::FORBIDDEN,
        "local_terminal_only",
        "请从已配置的面板或接口地址访问。",
    )
}
fn unavailable() -> Response {
    failure(
        StatusCode::BAD_GATEWAY,
        "terminal_worker_error",
        "终端服务响应异常，请查看槽位状态。",
    )
}
fn wrapped(status: StatusCode, value: Value) -> Response {
    (
        status,
        [(header::CACHE_CONTROL, "no-store")],
        Json(json!({"ok":true,"data":value})),
    )
        .into_response()
}
fn local_host(h: &HeaderMap) -> bool {
    let Some(host) = h
        .get(header::HOST)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.parse::<Authority>().ok())
    else {
        return false;
    };
    if h.get_all(header::HOST).iter().count() != 1
        || !matches!(host.host(), "127.0.0.1" | "localhost" | "[::1]")
    {
        return false;
    }
    if h.get_all(header::ORIGIN).iter().count() > 1 {
        return false;
    }
    if let Some(origin) = h.get(header::ORIGIN) {
        if origin.as_bytes() != format!("http://{host}").as_bytes() {
            return false;
        }
    }
    !h.contains_key("forwarded")
        && !h.contains_key("x-forwarded-for")
        && !h.contains_key("x-forwarded-host")
        && !h.contains_key("x-real-ip")
}
pub(crate) fn local_client(parts: &Parts) -> bool {
    let peer = parts
        .extensions
        .get::<ConnectInfo<SocketAddr>>()
        .map(|i| i.0.ip());
    (peer.is_some_and(|ip| ip.is_loopback()) && local_host(&parts.headers))
        || vm2_panel::terminal_origin::via_edge(peer, &parts.headers, false)
}

struct Backend {
    port: u16,
    token: HeaderValue,
    client: reqwest::Client,
}
impl Backend {
    fn configured(cluster: bool) -> Option<Self> {
        if std::env::var("HOST").ok()?.trim() != "127.0.0.1" {
            return None;
        }
        let (port_name, file_name) = if cluster {
            (
                "VM2API_TERMINAL_CLUSTER_PORT",
                "VM2API_TERMINAL_CLUSTER_SECRET_FILE",
            )
        } else {
            ("VM2API_TERMINAL_PORT", "VM2API_TERMINAL_SECRET_FILE")
        };
        let port = std::env::var(port_name)
            .ok()?
            .parse::<u16>()
            .ok()
            .filter(|p| *p != 0)?;
        let secret = match std::env::var_os(file_name) {
            Some(f) if vm2_panel::terminal_origin::linux_docker() => {
                linux::private_setting(std::path::Path::new(&f))?
            }
            _ if cluster => return None,
            _ => std::env::var("VM2API_TERMINAL_SECRET").ok()?,
        };
        if secret.len() != 43
            || !secret
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        {
            return None;
        }
        let mut token = HeaderValue::from_str(&secret).ok()?;
        token.set_sensitive(true);
        let client = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(Duration::from_secs(2))
            .timeout(Duration::from_secs(205))
            .build()
            .ok()?;
        Some(Backend {
            port,
            token,
            client,
        })
    }
}
pub(crate) fn backend_configured() -> bool {
    Worker::Local.backend().is_ok() || Worker::Cluster.backend().is_ok()
}

pub(crate) fn backend_port(id: &str) -> Option<u16> {
    Worker::for_id(id).ok()?.backend().ok().map(|b| b.port)
}

fn session(v: &str) -> bool {
    v.len() == 36 && uuid::Uuid::parse_str(v).is_ok_and(|id| id.hyphenated().to_string() == v)
}

enum SessionHeader {
    Direct(HeaderValue),
    Label(HeaderValue),
}

/// Only a canonical X-Session-ID is a guest session handle. A UUID in either
/// compatibility header is still an external label, never a --resume target.
fn session_header(headers: &HeaderMap, inference: bool) -> Reply<Option<SessionHeader>> {
    let mut selected = None;
    for name in [
        "x-session-id",
        "x-conversation-id",
        "x-claude-code-session-id",
    ] {
        let mut fields = headers.get_all(name).iter();
        let Some(value) = fields.next() else {
            continue;
        };
        if fields.next().is_some()
            || (!inference && name != "x-session-id")
            || selected.is_some_and(|previous| previous != value)
        {
            return Err(invalid());
        }
        selected = Some(value);
    }
    let Some(value) = selected else {
        return Ok(None);
    };
    if headers.contains_key("x-session-id") && value.to_str().is_ok_and(session) {
        return Ok(Some(SessionHeader::Direct(value.clone())));
    }
    let label = value.as_bytes();
    if !inference
        || !(1..=128).contains(&label.len())
        || !label
            .iter()
            .all(|c| c.is_ascii_alphanumeric() || b"._:@+-".contains(c))
    {
        return Err(invalid());
    }
    let mut value = value.clone();
    value.set_sensitive(true);
    Ok(Some(SessionHeader::Label(value)))
}

fn printable_search(value: &str) -> bool {
    // Match the guest's printable Unicode categories, including ordinary
    // spaces. Invalid UTF-8 is lossily decoded by form_urlencoded.
    static TEXT: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
        regex::Regex::new(r"^[\p{L}\p{M}\p{N}\p{P}\p{S} ]*$").expect("printable Unicode")
    });
    value.chars().count() <= 64
        && !value.contains(char::REPLACEMENT_CHARACTER)
        && TEXT.is_match(value)
}

fn query_string(query: &str, session_list: bool) -> Reply<String> {
    if query.len() > 2048 {
        return Err(invalid());
    }
    let mut out = url::form_urlencoded::Serializer::new(String::new());
    let mut seen = std::collections::HashSet::new();
    for (name, value) in url::form_urlencoded::parse(query.as_bytes()) {
        if !seen.insert(name.clone()) {
            return Err(invalid());
        }
        match name.as_ref() {
            "limit" | "since_ms" if value.parse::<u64>().is_ok() => {}
            "view" if session_list && value == "history" => {}
            "offset"
                if session_list
                    && value.bytes().all(|b| b.is_ascii_digit())
                    && value.parse::<u64>().is_ok_and(|n| n <= 1 << 53) => {}
            "q" if session_list && printable_search(&value) => {}
            "session" if session(&value) => {}
            "request_id" if accounting::valid_receipt(&value) => {}
            // Claude clients may add this flag. The guest uses its own
            // supported protocol and never forwards user-supplied headers.
            "beta" if value == "true" || value == "false" => continue,
            _ => return Err(invalid()),
        }
        out.append_pair(&name, &value);
    }
    Ok(out.finish())
}
impl Backend {
    async fn send(
        &self,
        method: Method,
        suffix: &str,
        query: &str,
        selector: Option<SessionHeader>,
        body: Bytes,
    ) -> Reply<reqwest::Response> {
        self.send_with_policy(method, suffix, query, selector, body, None)
            .await
    }

    async fn send_with_policy(
        &self,
        method: Method,
        suffix: &str,
        query: &str,
        selector: Option<SessionHeader>,
        body: Bytes,
        applied: Option<HeaderValue>,
    ) -> Reply<reqwest::Response> {
        let mut url = format!("http://127.0.0.1:{}/control/slots{suffix}", self.port);
        let q = query_string(
            query,
            method == Method::GET && suffix.ends_with("/v1/sessions"),
        )?;
        if !q.is_empty() {
            url.push('?');
            url.push_str(&q)
        }
        let mut req = self
            .client
            .request(method.clone(), url)
            .header("X-Slot-Admin", self.token.clone());
        if method == Method::POST {
            // The guest enforces a 180 s inactivity watchdog and a 15 min
            // turn limit. Allow startup, tool delivery and receipt collection
            // outside that budget, even for replies buffered for validation.
            if ["/v1/messages", "/v1/chat/completions", "/v1/responses"]
                .iter()
                .any(|route| suffix.ends_with(route))
            {
                req = req.timeout(Duration::from_secs(990));
                if let Some(policy) = applied {
                    req = req.header("x-orbit-admission", policy);
                }
            }
            req = req
                .header(header::CONTENT_TYPE, "application/json")
                .body(body);
        }
        req = match selector {
            Some(SessionHeader::Direct(value)) => req.header("x-session-id", value),
            Some(SessionHeader::Label(value)) => req.header("x-conversation-id", value),
            None => req,
        };
        req.send().await.map_err(|e| {
            if e.is_timeout() {
                failure(
                    StatusCode::GATEWAY_TIMEOUT,
                    "terminal_timeout",
                    "终端槽响应超时。",
                )
            } else {
                offline()
            }
        })
    }
    async fn post(&self, suffix: &str, body: &Value) -> Reply<Value> {
        let res = self
            .send(
                Method::POST,
                suffix,
                "",
                None,
                Bytes::from(body.to_string()),
            )
            .await?;
        checked_json(res).await
    }
}
async fn checked_json(res: reqwest::Response) -> Reply<Value> {
    let code = res.status();
    let value = res.json::<Value>().await.map_err(|_| unavailable())?;
    if !code.is_success() {
        return Err((code, [(header::CACHE_CONTROL, "no-store")], Json(value)).into_response());
    }
    Ok(value)
}
fn downstream(res: &reqwest::Response) -> http::response::Builder {
    let mut b = Response::builder()
        .status(res.status())
        .header(header::CACHE_CONTROL, "no-store")
        .header("x-accel-buffering", "no");
    if let Ok(Some(SessionHeader::Direct(value))) = session_header(res.headers(), false) {
        b = b.header("x-session-id", value);
    }
    for k in ["content-type", "x-request-id"] {
        if let Some(v) = res.headers().get(k) {
            b = b.header(k, v)
        }
    }
    b
}
fn raw(res: reqwest::Response) -> Response {
    downstream(&res)
        .body(Body::from_stream(res.bytes_stream()))
        .unwrap_or_else(|_| unavailable())
}

fn inference_headers(res: &reqwest::Response) -> http::response::Builder {
    let mut builder = downstream(res);
    // SDKs normally retry HTTP 409. An unchanged session conflict must not
    // submit a second inference or repeat an external tool result.
    if matches!(res.status(), StatusCode::CONFLICT | StatusCode::GONE)
        || (res.status() == StatusCode::FORBIDDEN
            && res
                .headers()
                .get("x-should-retry")
                .is_some_and(|v| v == "false"))
    {
        builder = builder.header("x-should-retry", "false");
    }
    let mut modes = res.headers().get_all("x-orbit-history").iter();
    if let Some(value) = modes.next()
        && modes.next().is_none()
        && matches!(
            value.to_str(),
            Ok("new" | "warm" | "resumed" | "imported" | "tool")
        )
    {
        builder = builder.header("x-orbit-history", value);
    }
    builder
}

fn create_field(key: &str, linux: bool) -> bool {
    matches!(key, "name" | "mode" | "upstream_key" | "proxy_id")
        || (linux && matches!(key, "runtime_type" | "node_id" | "machine"))
}

/// A binding may only name a pool entry, never a path or a credential.
fn valid_proxy_id(value: &str) -> bool {
    (1..=64).contains(&value.len())
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

fn valid_machine(value: &Value) -> bool {
    value.as_object().is_some_and(|machine| {
        machine.iter().all(|(key, value)| match key.as_str() {
            "memory" => matches!(value.as_str(), Some("2g" | "3g" | "4g" | "8g" | "16g")),
            "vcpus" => matches!(value.as_u64(), Some(1..=16)),
            "disk_gb" => matches!(value.as_u64(), Some(8..=200)),
            _ => false,
        })
    })
}

struct Provision<'a> {
    name: &'a str,
    mode: &'a str,
    upstream_key: &'a Value,
    runtime_type: Option<&'a str>,
    node_id: &'a str,
    machine: Option<&'a Value>,
    proxy_id: Option<&'a str>,
}

impl<'a> Provision<'a> {
    fn parse(config: &'a Value, linux: bool) -> Reply<Self> {
        let input = config.as_object().ok_or_else(invalid)?;
        if input.keys().any(|k| !create_field(k, linux)) {
            return Err(invalid());
        }
        let runtime_type = if linux {
            match input.get("runtime_type") {
                None => Some("docker"),
                Some(Value::String(s)) if matches!(s.as_str(), "docker" | "kvm") => {
                    Some(s.as_str())
                }
                _ => {
                    return Err(failure(
                        StatusCode::BAD_REQUEST,
                        "invalid_terminal_runtime",
                        "运行环境只能选择 Docker 或 KVM。",
                    ));
                }
            }
        } else {
            None
        };
        let node_id = input
            .get("node_id")
            .map_or(Some("local"), Value::as_str)
            .filter(|id| vm2_panel::handlers::cluster::valid_node_id(id))
            .ok_or_else(invalid)?;
        let machine = input.get("machine");
        if machine.is_some_and(|m| runtime_type != Some("kvm") || !valid_machine(m)) {
            return Err(failure(
                StatusCode::BAD_REQUEST,
                "invalid_terminal_machine",
                "请检查 KVM 的内存、CPU 和磁盘配置。Docker 槽不接受虚拟机配置。",
            ));
        }
        Ok(Self {
            name: config["name"].as_str().ok_or_else(invalid)?,
            mode: input
                .get("mode")
                .map_or(Some("native"), Value::as_str)
                .ok_or_else(invalid)?,
            upstream_key: &config["upstream_key"],
            runtime_type,
            node_id,
            machine,
            proxy_id: match input.get("proxy_id") {
                None | Some(Value::Null) => None,
                Some(Value::String(id)) if valid_proxy_id(id) => Some(id.as_str()),
                _ => return Err(invalid()),
            },
        })
    }

    fn worker(&self) -> Worker {
        if self.runtime_type == Some("kvm") || self.node_id != "local" {
            Worker::Cluster
        } else {
            Worker::Local
        }
    }

    async fn preflight(&self, state: &PanelState) -> Reply<()> {
        let machines = state
            .p7
            .as_ref()
            .and_then(|p| p.machines.as_ref())
            .ok_or_else(offline)?;
        let report = machines
            .terminal_preflight(self.node_id, self.runtime_type == Some("kvm"))
            .await
            .map_err(|e| match e.status {
                404 => failure(StatusCode::NOT_FOUND, "node_not_found", "宿主机未登记。"),
                _ => failure(
                    StatusCode::SERVICE_UNAVAILABLE,
                    "node_unavailable",
                    "暂时无法检查宿主机。",
                ),
            })?;
        if report["ok"] != true {
            let message = report["checks"]
                .as_array()
                .and_then(|checks| checks.iter().find(|c| c["ok"] == false))
                .and_then(|c| c["message"].as_str())
                .unwrap_or("宿主机未通过终端槽预检。");
            return Err(failure(
                StatusCode::CONFLICT,
                "terminal_preflight_failed",
                message,
            ));
        }
        Ok(())
    }

    fn reservation(&self, first: u16) -> Value {
        let mut body = json!({
            "name": self.name,
            "mode": self.mode,
            "upstream_key": self.upstream_key,
            "first": first,
        });
        if let Some(runtime) = self.runtime_type {
            body["runtime_type"] = json!(runtime);
        }
        if self.worker() == Worker::Cluster {
            body["node_id"] = json!(self.node_id);
            if let Some(machine) = self.machine {
                body["machine"] = machine.clone();
            }
        }
        if let Some(proxy_id) = self.proxy_id {
            body["proxy_id"] = json!(proxy_id);
        }
        body
    }

    fn matches_platform(&self, slot: &Value) -> bool {
        self.runtime_type.is_none_or(|runtime| {
            slot["platform"].as_str() == Some(runtime)
                && slot.get("node_id").map_or(Some("local"), Value::as_str) == Some(self.node_id)
        })
    }
}

async fn provision(state: PanelState, auth: AuthContext, body: Bytes) -> Reply<Response> {
    let config: Value = serde_json::from_slice(&body).map_err(|_| invalid())?;
    let request = Provision::parse(&config, vm2_panel::terminal_origin::linux_docker())?;
    // A slot that names a proxy gets it, or nothing at all: an unavailable
    // pool entry must never be created as a silently direct slot.
    let proxy = match request.proxy_id {
        Some(id) => Some(resolve_proxy(&state, id).await?),
        None => None,
    };
    let target = request.worker();
    let worker = target.backend()?;
    let _placement = if target == Worker::Cluster {
        let guard = workers::PLACEMENT.read().await;
        request.preflight(&state).await?;
        Some(guard)
    } else {
        None
    };
    // The database and VM registry are independently durable. Never reuse
    // an orphaned key after a crash, partial restore or lost registry write.
    let mut first = target.first();
    let (id, reservation) = loop {
        let mut entry = request.reservation(first);
        if let Some(binding) = &proxy {
            entry["proxy_url"] = json!(binding.url);
            entry["proxy_expect"] = json!(binding.expect);
        }
        let reserve = worker.post("", &entry).await?;
        let id = reserve["id"].as_str().ok_or_else(unavailable)?;
        let ordinal = workers::ordinal(id).ok_or_else(unavailable)?;
        let reservation = reserve["reservation_id"]
            .as_str()
            .filter(|s| s.len() == 43)
            .ok_or_else(unavailable)?;
        // An older worker ignores runtime_type and reserves Docker. Abort
        // before issuing a key or consuming the owner's pending binding.
        let outcome = if ordinal < first || ordinal > target.last() {
            Err(failure(
                StatusCode::CONFLICT,
                "terminal_slot_range",
                "终端服务未能在分配范围内预留槽位。",
            ))
        } else if !request.matches_platform(&reserve) {
            Err(failure(
                StatusCode::SERVICE_UNAVAILABLE,
                "terminal_runtime_unavailable",
                if request.runtime_type == Some("kvm") {
                    "KVM 终端服务未就绪，未创建槽位。"
                } else {
                    "Docker 终端服务未就绪，未创建槽位。"
                },
            ))
        } else if proxy.is_some() && reserve["proxy_id"] != json!(request.proxy_id) {
            // A worker that drops the binding would leave the slot direct.
            Err(failure(
                StatusCode::SERVICE_UNAVAILABLE,
                "terminal_proxy_unsupported",
                "终端服务不支持绑定出口代理，未创建槽位。",
            ))
        } else {
            match keys::terminal_key_exists(&state, id).await {
                Ok(false) if linux::waiting(id) => Err(failure(
                    StatusCode::SERVICE_UNAVAILABLE,
                    "owner_key_unavailable",
                    "原个人 Key 尚未就绪。",
                )),
                Ok(false) => keys::issue_terminal_key(&state, &auth, id, request.name)
                    .await
                    .map(|_| true),
                Ok(true) => linux::claim(&state, &auth, id, request.mode).await,
                Err(e) => Err(e),
            }
        };
        if matches!(outcome, Ok(true)) {
            break (id.to_owned(), reservation.to_owned());
        }
        let _ = worker
            .post(
                &format!("/{id}/abort"),
                &json!({"reservation_id":reservation}),
            )
            .await;
        outcome?;
        if ordinal >= target.last() {
            return Err(failure(
                StatusCode::CONFLICT,
                "no_terminal_slot",
                "没有可用的槽位编号。",
            ));
        }
        first = ordinal + 1;
    };
    // No prior verdict may be inherited by a new incarnation of a slot.
    let _change = proxy_guard::shared().changing(&id);
    let commit = format!("/{id}/commit");
    let mut args = json!({"upstream_key":request.upstream_key,"reservation_id":reservation});
    let result = match worker.post(&commit, &args).await {
        Err(e) if e.status().is_server_error() => {
            // The worker can distinguish a lost acknowledgement from a failed write.
            // Only the original reservation may be retried. Never relaunch the VM.
            args["retry"] = json!(true);
            worker.post(&commit,&args).await.map_err(|_|failure(StatusCode::BAD_GATEWAY,
                "terminal_commit_unknown",&format!("请核对槽位列表中的 {id} 和密钥页的对应密钥。写入失败或响应丢失，未再次启动虚拟机。")))?
        }
        other => other?,
    };
    if !request.matches_platform(&result) || result["id"].as_str() != Some(id.as_str()) {
        return Err(failure(
            StatusCode::BAD_GATEWAY,
            "terminal_runtime_mismatch",
            &format!("终端服务返回的运行环境不符，请核对槽位 {id} 的状态。"),
        ));
    }
    Ok(wrapped(StatusCode::ACCEPTED, result))
}

fn includes_queue(route: &str) -> bool {
    matches!(route, "/v1/runtime" | "/v1/overview")
}

// Panel requests carry an administrator session instead of the terminal key.
// Read just its configured limit, never decrypt or issue a client credential.
async fn panel_limit(state: &PanelState, key_id: &str) -> Option<u32> {
    let row = state
        .data
        .as_ref()?
        .store
        .db()
        .hot()
        .await
        .ok()?
        .query_opt(
            "SELECT COALESCE(max_concurrency, 0)::integer FROM api_keys WHERE id = $1",
            &[&key_id],
        )
        .await
        .ok()??;
    Some(row.try_get::<_, i32>(0).ok()?.max(0) as u32)
}

/// The egress a slot is forced through, resolved from the existing pool.
struct ProxyBinding {
    id: String,
    url: String,
    /// The pool entry's last known exit address; empty when never probed.
    expect: String,
}

fn encode_userinfo(value: &str) -> String {
    let mut out = String::new();
    for byte in value.bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => {
                out.push(char::from(byte));
            }
            _ => out.push_str(&format!("%{byte:02X}")),
        }
    }
    out
}

/// `socks5h://user:pass@host:port` (or `http://…`), like the legacy pool.
fn proxy_url(protocol: &str, host: &str, port: i64, user: &str, pass: &str) -> Option<String> {
    let host = host.trim();
    if host.is_empty()
        || host.len() > 255
        || host.chars().any(|c| {
            c.is_whitespace()
                || matches!(c, '/' | '@' | '?' | '#')
                || c == ':' && !host.starts_with('[')
        })
    {
        return None;
    }
    if !(1..=65535).contains(&port) {
        return None;
    }
    let scheme = if protocol.trim().eq_ignore_ascii_case("http") {
        "http"
    } else {
        "socks5h"
    };
    let auth = if user.is_empty() && pass.is_empty() {
        String::new()
    } else {
        format!("{}:{}@", encode_userinfo(user), encode_userinfo(pass))
    };
    let url = format!("{scheme}://{auth}{host}:{port}");
    // Exactly the shape the worker and the guest accept, never a shell word.
    (url.len() <= 2040 && url.bytes().all(|b| (0x21..=0x7e).contains(&b))).then_some(url)
}

/// A local egress row (`px-local`, `px-local-node-<node>`) binds with no
/// proxy address: the slot keeps that machine's own address.
fn local_egress_binding(id: &str) -> Option<ProxyBinding> {
    (valid_proxy_id(id) && vm2_slot::naming::is_local_egress_id(id)).then(|| ProxyBinding {
        id: id.to_owned(),
        url: String::new(),
        expect: String::new(),
    })
}

/// Validate one pool entry and turn it into the egress binding of a slot.
///
/// The local egress rows are pool entries too: choosing one keeps the slot on
/// that machine's own address (no proxy environment is injected), exactly like
/// the original panel's exit picker.
async fn resolve_proxy(state: &PanelState, id: &str) -> Reply<ProxyBinding> {
    if !valid_proxy_id(id) {
        return Err(invalid());
    }
    if let Some(local) = local_egress_binding(id) {
        return Ok(local);
    }
    let row = state
        .data
        .as_ref()
        .ok_or_else(offline)?
        .store
        .db()
        .heavy()
        .await
        .map_err(|_| unavailable())?
        .query_opt(
            "SELECT protocol, host, port, username, password, enabled, deleted_at, geo_ip \
             FROM proxies WHERE id = $1",
            &[&id],
        )
        .await
        .map_err(|_| unavailable())?;
    let Some(row) = row else {
        return Err(failure(
            StatusCode::NOT_FOUND,
            "terminal_proxy_missing",
            "找不到这个代理，请先在代理池中导入。",
        ));
    };
    let enabled = row
        .try_get::<_, Option<i32>>("enabled")
        .ok()
        .flatten()
        .unwrap_or(0);
    let deleted = row
        .try_get::<_, Option<String>>("deleted_at")
        .ok()
        .flatten()
        .is_some_and(|value| !value.trim().is_empty());
    if enabled == 0 || deleted {
        return Err(failure(
            StatusCode::CONFLICT,
            "terminal_proxy_disabled",
            "该代理已停用或已删除，不能绑定到终端槽。",
        ));
    }
    let protocol = row
        .try_get::<_, Option<String>>("protocol")
        .ok()
        .flatten()
        .unwrap_or_default();
    let url = proxy_url(
        &protocol,
        row.try_get::<_, Option<String>>("host")
            .ok()
            .flatten()
            .unwrap_or_default()
            .as_str(),
        i64::from(
            row.try_get::<_, Option<i32>>("port")
                .ok()
                .flatten()
                .unwrap_or(0),
        ),
        row.try_get::<_, Option<String>>("username")
            .ok()
            .flatten()
            .unwrap_or_default()
            .as_str(),
        row.try_get::<_, Option<String>>("password")
            .ok()
            .flatten()
            .unwrap_or_default()
            .as_str(),
    )
    .ok_or_else(|| {
        failure(
            StatusCode::CONFLICT,
            "terminal_proxy_invalid",
            "该代理的地址或端口不完整，请先在代理池中修正。",
        )
    })?;
    Ok(ProxyBinding {
        id: id.to_owned(),
        url,
        expect: row
            .try_get::<_, Option<String>>("geo_ip")
            .ok()
            .flatten()
            .unwrap_or_default()
            .trim()
            .to_owned(),
    })
}

/// How long one egress probe may take.
const EGRESS_TIMEOUT: Duration = Duration::from_secs(4);
/// How long the loopback binding lookup may take.
const BINDING_TIMEOUT: Duration = Duration::from_secs(3);

fn egress_endpoint() -> String {
    std::env::var("ORBIT_EGRESS_IP_URL")
        .ok()
        .map(|value| value.trim().to_owned())
        .filter(|value| value.starts_with("http://") || value.starts_with("https://"))
        .unwrap_or_else(|| "https://api.ipify.org".to_owned())
}

/// Measure the address a request reaches the internet from.
async fn measure_egress(proxy: Option<&str>) -> Result<String, String> {
    let mut builder = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_secs(2))
        .timeout(EGRESS_TIMEOUT);
    if let Some(url) = proxy {
        builder =
            builder.proxy(reqwest::Proxy::all(url).map_err(|_| "出口代理地址无效。".to_owned())?);
    }
    let client = builder
        .build()
        .map_err(|_| "无法建立出口检查连接。".to_owned())?;
    let res = client
        .get(egress_endpoint())
        .send()
        .await
        .map_err(|error| {
            if error.is_timeout() {
                "出口检查超时。".to_owned()
            } else {
                "无法通过代理连接出口检查地址。".to_owned()
            }
        })?;
    if !res.status().is_success() {
        return Err(format!("出口检查返回 {}。", res.status().as_u16()));
    }
    // The probe returns just one IP address. Bound allocations even on a
    // misconfigured streaming endpoint during a background check.
    let mut stream = res.bytes_stream();
    let mut body = Vec::new();
    while let Some(chunk) = stream.next().await {
        let chunk = chunk.map_err(|_| "出口检查响应无效。".to_owned())?;
        if chunk.len() > 256 - body.len() {
            return Err("出口检查响应过长。".to_owned());
        }
        body.extend_from_slice(&chunk);
    }
    let ip = std::str::from_utf8(&body)
        .map_err(|_| "出口检查响应无效。".to_owned())?
        .trim();
    ip.parse::<IpAddr>()
        .map_err(|_| "出口检查未返回 IP 地址。".to_owned())?;
    Ok(ip.to_owned())
}

fn proxy_unavailable(message: &str) -> Response {
    failure(
        StatusCode::SERVICE_UNAVAILABLE,
        "terminal_proxy_unavailable",
        message,
    )
}

const UNKNOWN_BINDING: &str = "无法确认终端槽的出口代理状态，已拒绝请求。";
const BAD_BINDING: &str = "终端槽的出口代理配置无效，已拒绝请求。";

/// Read only the slot owner's binding. A failed or malformed lookup is never
/// interpreted as an unbound slot and cannot prime a successful verdict.
async fn slot_binding(
    worker: &Backend,
    slot: &workers::ReadySlot,
) -> Result<Option<(String, String)>, &'static str> {
    let res = worker
        .send(
            Method::GET,
            &format!("/{}/proxy", slot.id),
            "",
            None,
            Bytes::new(),
        )
        .await
        .map_err(|_| UNKNOWN_BINDING)?;
    binding_response(res, slot.proxy_id.as_deref()).await
}

async fn binding_response(
    res: reqwest::Response,
    expected_id: Option<&str>,
) -> Result<Option<(String, String)>, &'static str> {
    if res.status() == StatusCode::NOT_FOUND && expected_id.is_none() {
        // Legacy controllers without a binding route cannot hold a binding.
        return Ok(None);
    }
    if !res.status().is_success() {
        return Err(UNKNOWN_BINDING);
    }
    let value = res.json::<Value>().await.map_err(|_| UNKNOWN_BINDING)?;
    let expect = match value.get("proxy_expect") {
        None => "",
        Some(Value::String(ip)) => ip.as_str(),
        _ => return Err(BAD_BINDING),
    };
    if expected_id.is_none()
        && value.get("proxy_id") == Some(&Value::Null)
        && value["proxy_url"].is_null()
        && expect.is_empty()
    {
        return Ok(None);
    }
    let proxy_id = value["proxy_id"]
        .as_str()
        .filter(|id| valid_proxy_id(id) && Some(*id) == expected_id)
        .ok_or(BAD_BINDING)?;
    let url = value["proxy_url"].as_str().ok_or(BAD_BINDING)?;
    if vm2_slot::naming::is_local_egress_id(proxy_id) {
        return if url.is_empty() {
            Ok(None)
        } else {
            Err(BAD_BINDING)
        };
    }
    if url.is_empty() || url.len() > 2040 {
        return Err(BAD_BINDING);
    }
    Ok(Some((url.to_owned(), expect.to_owned())))
}

/// Only the leader's periodic monitor can call this. Check the controller's
/// binding against the same slot generation before making an external probe.
async fn probe_binding(slot: &workers::ReadySlot, host: &monitor::HostCache) -> proxy_guard::Entry {
    let checked_at = Instant::now();
    let binding = async {
        let worker = slot.worker.backend().map_err(|_| UNKNOWN_BINDING)?;
        slot_binding(worker, slot).await
    };
    let binding = tokio::time::timeout(BINDING_TIMEOUT, binding).await;
    let binding_ms = monitor::elapsed_ms(checked_at);
    let (ok, proxy_ms, host_ms) = match binding {
        Ok(Ok(None)) => (true, None, None),
        Ok(Ok(Some((url, expect)))) => {
            host.verify(&expect, measure_egress(Some(&url)), measure_egress(None))
                .await
        }
        Ok(Err(_)) | Err(_) => (false, None, None),
    };
    proxy_guard::Entry {
        ok,
        checked_at,
        binding_ms,
        proxy_ms,
        host_ms,
    }
}

async fn proxy_gate(id: &str, deadline: Instant) -> Reply<proxy_guard::Decision> {
    let guard = proxy_guard::shared();
    let decision = guard.read(id, deadline).await.map_err(|reason| {
        let message = match reason {
            proxy_guard::Unready::Pending => {
                "后台尚未确认终端槽出口，请稍后重试。请求未发送到模型。"
            }
            proxy_guard::Unready::Changed => {
                "终端槽或出口配置正在切换，请稍后重试。请求未发送到模型。"
            }
        };
        let mut response = proxy_unavailable(message);
        response
            .headers_mut()
            .insert(header::RETRY_AFTER, HeaderValue::from_static("1"));
        response
    })?;
    if !guard.permits(id, &decision) {
        return Err(proxy_unavailable("出口代理检查未通过，已拒绝请求。"));
    }
    Ok(decision)
}

async fn empty_control_read(headers: &HeaderMap, body: Body) -> Reply<Bytes> {
    let mut lengths = headers.get_all(header::CONTENT_LENGTH).iter();
    if headers.contains_key(header::TRANSFER_ENCODING)
        || lengths.next().is_some_and(|length| length != "0")
        || lengths.next().is_some()
    {
        return Err(invalid());
    }
    to_bytes(body, 0).await.map_err(|_| invalid())
}

pub(crate) async fn panel(
    State(state): State<PanelState>,
    Extension(auth): Extension<AuthContext>,
    Extension(meta): Extension<RequestMeta>,
    req: Request,
) -> Reply<Response> {
    let (parts, body) = req.into_parts();
    let peer = meta
        .remote_addr
        .as_deref()
        .and_then(|s| s.parse::<IpAddr>().ok());
    let local = peer.is_some_and(|ip| ip.is_loopback())
        && local_host(&parts.headers)
        && (parts.method == Method::GET || meta.same_origin_post(None));
    let edge =
        vm2_panel::terminal_origin::via_edge(peer, &parts.headers, parts.method != Method::GET);
    if !matches!(auth.kind, AuthKind::Session | AuthKind::Master)
        || auth.identity().role != PanelRole::Admin
        || !(local || edge)
    {
        return Err(private());
    }
    let selector = session_header(&parts.headers, false)?;
    let path = parts.uri.path();
    let suffix = if path == CREATE {
        ""
    } else {
        path.strip_prefix(ROOT).ok_or_else(invalid)?
    };
    if suffix == "/trash" {
        if !vm2_panel::terminal_origin::linux_docker()
            || parts.method != Method::GET
            || parts.uri.query().is_some()
            || selector.is_some()
        {
            return Err(invalid());
        }
        return trash::list(&state, &parts.headers, body).await;
    }
    let mut stats = None;
    let mut catalog_key = None;
    let mut target = Worker::Local;
    let mut control = None;
    if !suffix.is_empty() {
        let (id, action) = suffix
            .strip_prefix('/')
            .and_then(|s| s.split_once('/'))
            .ok_or_else(invalid)?;
        let key_id = keys::terminal_key_id(id).ok_or_else(invalid)?;
        target = Worker::for_id(id)?;
        if matches!(action, "delete" | "restore") {
            if !vm2_panel::terminal_origin::linux_docker()
                || parts.method != Method::POST
                || parts.uri.query().is_some()
                || selector.is_some()
            {
                return Err(invalid());
            }
            return trash::update(&state, id, action, &parts.headers, body).await;
        }
        if action == "start"
            && parts.method == Method::POST
            && !keys::terminal_key_exists(&state, id).await?
        {
            // A restored Linux registry must not transfer ownership to the
            // first administrator who opens it after a database loss.
            if vm2_panel::terminal_origin::linux_docker() {
                return Err(failure(
                    StatusCode::CONFLICT,
                    "terminal_key_missing",
                    "原终端密钥的绑定已缺失。请先恢复对应数据库记录，再启动该槽。",
                ));
            }
            // If the administrator restored the VM registry without its database,
            // recreate a missing binding only for an actual registered guest.
            // Existing disabled/rotated keys are never replaced or reactivated.
            let worker = target.backend()?;
            let machine = checked_json(
                worker
                    .send(
                        Method::GET,
                        &format!("/{id}/v1/runtime"),
                        "",
                        None,
                        Bytes::new(),
                    )
                    .await?,
            )
            .await?;
            let name = machine["name"]
                .as_str()
                .filter(|_| machine["id"].as_str() == Some(id))
                .ok_or_else(unavailable)?;
            keys::issue_terminal_key(&state, &auth, id, name).await?;
        }
        if action == "key" && parts.method == Method::GET {
            let key = keys::reveal_terminal_key(&state, &auth, &key_id).await?;
            return Ok(wrapped(StatusCode::OK, json!({"key":key})));
        }
        if action.starts_with("v1/") {
            let route = &suffix[(id.len() + 1)..];
            if parts.method != Method::GET || !aux_path(&parts.method, route) {
                return Err(invalid());
            }
            if includes_queue(route) {
                stats = Some((id, key_id));
            } else if route == "/v1/models" {
                catalog_key = Some(key_id);
            }
        } else if !panel_action(&parts.method, action) {
            return Err(invalid());
        }
        if controls::handles(action)
            || matches!(
                action,
                "egress" | "recover" | "login" | "login/code" | "login/cancel"
            )
        {
            // Neither worker nor guest controls may become inference
            // requests. Keep private data out of URLs and selectors.
            let mut sites = parts.headers.get_all("sec-fetch-site").iter();
            if sites
                .next()
                .is_some_and(|site| site != "same-origin" && site != "none")
                || sites.next().is_some()
            {
                return Err(private());
            }
            if selector.is_some()
                || parts.uri.query().is_some()
                || parts.headers.contains_key("x-vm2api-pool")
            {
                return Err(invalid());
            }
            if action == "recover" {
                let input = to_bytes(body, 256).await.map_err(|_| invalid())?;
                return egress::recover(target, id, &input).await;
            }
            if action == "egress" {
                empty_control_read(&parts.headers, body).await?;
                // Never pass the private /proxy response through the panel
                // relay or treat this diagnostic as a proxy mutation.
                return Ok(egress::reply(&state, target, id).await);
            }
            let route = if action == "management" {
                // Slot notes stay at the worker and work when powered off.
                suffix.to_owned()
            } else {
                format!("/{id}/v1/{action}")
            };
            control = Some((action, route));
        }
    }
    let suffix = control.as_ref().map_or(suffix, |(_, path)| path.as_str());
    let body = if control.is_some() && parts.method == Method::GET {
        empty_control_read(&parts.headers, body).await?
    } else {
        let limit = if matches!(control, Some(("login/code", _))) {
            LOGIN_CODE_BODY
        } else {
            4096
        };
        to_bytes(body, limit).await.map_err(|_| invalid())?
    };
    if let Some((action, _)) = &control {
        if parts.method == Method::POST {
            if controls::handles(action) {
                controls::check_body(action, &body)?;
            } else {
                check_login_body(action, &body)?;
            }
        } else if !body.is_empty() {
            return Err(invalid());
        }
    }
    let body = if parts.method == Method::POST && suffix.ends_with("/proxy") {
        // The browser names a pool entry only. The credential never reaches
        // the page or the log: it is resolved here and handed to the worker.
        let value: Value = serde_json::from_slice(&body).map_err(|_| invalid())?;
        let input = value.as_object().ok_or_else(invalid)?;
        if input.keys().any(|key| key != "proxy_id") {
            return Err(invalid());
        }
        let resolved = match input.get("proxy_id") {
            None | Some(Value::Null) => json!({"proxy_id": null, "proxy_url": null}),
            Some(Value::String(proxy)) => {
                let binding = resolve_proxy(&state, proxy).await?;
                json!({
                    "proxy_id": binding.id,
                    "proxy_url": binding.url,
                    "proxy_expect": binding.expect,
                })
            }
            _ => return Err(invalid()),
        };
        Bytes::from(resolved.to_string())
    } else {
        body
    };
    if suffix.is_empty() && parts.method == Method::POST {
        // Finish the key/registry pair even when a browser leaves mid-create.
        return tokio::spawn(provision(state, auth, body))
            .await
            .map_err(|_| unavailable())?;
    }
    if suffix.is_empty() && parts.method == Method::GET && workers::enabled() {
        query_string(parts.uri.query().unwrap_or(""), false)?;
        return workers::combined_list().await;
    }
    // Keep the old check unusable from the start of a mutation, including
    // while waiting on an acknowledgement that might never arrive.
    let history_change = payload::history::panel_request(&parts.method, suffix);
    let _change = suffix
        .strip_prefix('/')
        .and_then(|path| path.split_once('/'))
        .filter(|(_, action)| matches!(*action, "proxy" | "start" | "stop"))
        .map(|(slot, _)| proxy_guard::shared().changing(slot));
    let request = target.backend()?.send(
        parts.method,
        suffix,
        parts.uri.query().unwrap_or(""),
        selector,
        body,
    );
    let (res, limit) = tokio::join!(request, async {
        let (id, key_id) = stats?;
        // An unavailable panel store should not block VM management.
        let limit = tokio::time::timeout(Duration::from_millis(250), panel_limit(&state, &key_id))
            .await
            .ok()??;
        Some((id, limit))
    });
    let res = res?;
    let status = res.status();
    if let Some((action, _)) = &control
        && controls::handles(action)
    {
        return controls::reply(action, res).await;
    }
    if control.is_some() && !status.is_success() {
        // Never reflect guest diagnostics, callback URLs or input in a panel error.
        return Err(login_error(status));
    }
    let mut value = checked_json(res).await?;
    history_change.observe(&value);
    if let Some(key_id) = catalog_key {
        value = catalog::for_panel(&state, &key_id, &value).await?;
    }
    if suffix.is_empty() {
        value = value.get_mut("data").ok_or_else(unavailable)?.take();
        if let Some(rows) = value.as_array_mut() {
            proxy_guard::shared().annotate(rows);
        }
    }
    if let Some((id, limit)) = limit {
        let configured = queue::Settings::panel(&state).await;
        let stats = queue::snapshot(id, limit, configured).await;
        value
            .as_object_mut()
            .ok_or_else(unavailable)?
            .insert("queue".into(), stats);
    }
    Ok(wrapped(status, value))
}

/// Only administrators may use these guest control calls. They must never
/// become client API routes or bill an inference turn.
fn panel_action(method: &Method, action: &str) -> bool {
    matches!(
        (method.as_str(), action),
        ("GET", "snapshot" | "subscription" | "egress")
            | ("GET" | "POST", "quota" | "telemetry" | "dispatch")
            | (
                "POST",
                "start" | "stop" | "ticket" | "proxy" | "management" | "recover"
            )
            | ("GET", "login")
            | ("POST", "login" | "login/code" | "login/cancel")
    )
}

fn login_error(status: StatusCode) -> Response {
    let message = match status {
        StatusCode::BAD_REQUEST => "请检查邮箱、验证码或授权链接的格式。",
        StatusCode::CONFLICT | StatusCode::GONE => "登录状态已变化，请刷新当前槽的登录状态后重试。",
        StatusCode::NOT_FOUND => "该槽或登录操作不可用，请检查槽位和版本。",
        StatusCode::TOO_MANY_REQUESTS => "登录请求过多，请稍后再试。",
        _ => "槽内登录操作未完成，请检查当前槽的登录状态。",
    };
    failure(status, "terminal_login_error", message)
}

/// Duplicate fields could give the gateway and the guest different login
/// attempts. Parse exactly one flat object before forwarding the original bytes.
fn check_login_body(action: &str, bytes: &[u8]) -> Reply<()> {
    struct LoginFields;
    impl<'de> serde::de::Visitor<'de> for LoginFields {
        type Value = Value;
        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str("login request object")
        }
        fn visit_map<A: serde::de::MapAccess<'de>>(self, mut map: A) -> Result<Value, A::Error> {
            let mut fields = serde_json::Map::new();
            while let Some((key, value)) = map.next_entry::<String, Value>()? {
                if fields.len() >= 2 || fields.insert(key, value).is_some() {
                    return Err(serde::de::Error::custom("unexpected login field"));
                }
            }
            Ok(Value::Object(fields))
        }
    }
    let mut reader = serde_json::Deserializer::from_slice(bytes);
    let body =
        serde::Deserializer::deserialize_map(&mut reader, LoginFields).map_err(|_| invalid())?;
    reader.end().map_err(|_| invalid())?;
    let valid = match action {
        "login" => valid_login_email(&body),
        "login/code" => valid_login_code(&body),
        "login/cancel" => body.as_object().is_some_and(|input| {
            input.len() == 1 && input.get("attempt").is_some_and(valid_login_attempt)
        }),
        _ => false,
    };
    valid.then_some(()).ok_or_else(invalid)
}

fn valid_login_attempt(value: &Value) -> bool {
    value.as_str().is_some_and(|id| {
        id.len() == 32
            && id
                .bytes()
                .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
    })
}

/// A manual code or a code for one specific in-guest browser attempt.
fn valid_login_code(value: &Value) -> bool {
    value.as_object().is_some_and(|input| {
        let scoped = match input.get("attempt") {
            Some(id) => input.len() == 2 && valid_login_attempt(id),
            None => input.len() == 1,
        };
        scoped
            && input
                .get("code")
                .and_then(Value::as_str)
                .is_some_and(|code| {
                    code.len() <= 4096
                        && !code.trim().is_empty()
                        && code.bytes().all(|b| (b' '..=b'~').contains(&b))
                })
    })
}

/// An empty hint remains valid only for the original manual CLI login.
fn valid_login_email(value: &Value) -> bool {
    let Some(input) = value.as_object() else {
        return false;
    };
    let Some(email) = input.get("email").and_then(Value::as_str) else {
        return false;
    };
    let browser = match input.get("browser") {
        None if input.len() == 1 => false,
        Some(Value::Bool(true)) if input.len() == 2 => true,
        _ => return false,
    };
    if email.is_empty() {
        return !browser;
    }
    let Some((name, host)) = email.split_once('@') else {
        return false;
    };
    !name.is_empty()
        && email.len() <= 320
        && !email.chars().any(|c| c.is_control() || c.is_whitespace())
        && !email.contains(['<', '>', '"', '\''])
        && !name.starts_with('.')
        && !name.ends_with('.')
        && !name.contains("..")
        && host.contains('.')
        && host.split('.').all(|label| {
            !label.is_empty()
                && !label.starts_with('-')
                && !label.ends_with('-')
                && label.chars().all(|c| c.is_alphanumeric() || c == '-')
        })
        && (!browser
            || (name.len() <= 64
                && host.len() <= 253
                && host.split('.').all(|label| label.len() <= 63)
                && name
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b".!#$%&*+/=?^_{|}~-".contains(&b))))
}

pub(crate) fn inference_path(method: &Method, path: &str) -> bool {
    payload::endpoint(method, path).is_some_and(|kind| !kind.is_count_tokens())
}

fn model_name(path: &str) -> Option<&str> {
    let name = path
        .strip_prefix("/v1/models/")
        .or_else(|| path.strip_prefix("/models/"))?;
    (name.len() <= 128
        && name
            .as_bytes()
            .first()
            .is_some_and(u8::is_ascii_alphanumeric)
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.')))
    .then_some(name)
}

fn aux_path(method: &Method, path: &str) -> bool {
    match method.as_str() {
        "GET" => {
            matches!(
                path,
                "/v1/models"
                    | "/models"
                    | "/v1/runtime"
                    | "/v1/sessions"
                    | "/v1/slots"
                    | "/v1/usage"
                    | "/v1/overview"
            ) || model_name(path).is_some()
        }
        "POST" => matches!(path, "/v1/sessions" | "/v1/slots"),
        "DELETE" => path
            .strip_prefix("/v1/sessions/")
            .or_else(|| path.strip_prefix("/v1/slots/"))
            .is_some_and(session),
        _ => false,
    }
}

// Reading a receipt and releasing a session must remain possible after
// the last permitted inference. This excludes session creation/prewarming.
pub(crate) fn accounting_or_cleanup(path: &str) -> bool {
    matches!(path, "/v1/usage" | "/v1/overview" | "/v1/runtime") || aux_path(&Method::DELETE, path)
}

fn scoped_key(key: &ApiKeyAuthRecord, headers: &HeaderMap) -> bool {
    keys::terminal_slot_id(&key.id).is_some()
        && key.policy_str("access_mode") == Some("scoped")
        && key.policy_string_list("platforms").is_empty()
        && key.allowed_pool_ids.is_empty()
        && !headers.contains_key("x-vm2api-pool")
}

pub(crate) fn authorized_resource(
    key: &ApiKeyAuthRecord,
    headers: &HeaderMap,
    uri: &http::Uri,
) -> bool {
    let path = uri.path();
    // The private backend chooses the VM by the authenticated key ID only.
    scoped_key(key, headers)
        && (payload::endpoint(&Method::POST, path).is_some()
            || [Method::GET, Method::POST, Method::DELETE]
                .iter()
                .any(|m| aux_path(m, path)))
        && query_string(uri.query().unwrap_or(""), path == "/v1/sessions").is_ok()
}

// Report gateway features only at its authenticated client boundary. A raw
// guest and a previous worker must not claim the public listener's options.
fn runtime_capabilities(data: &mut Value, vendor: &Value, websocket: bool, counts: bool) {
    let native = data.get("mode").and_then(Value::as_str) == Some("native");
    let Some(caps) = data.get_mut("capabilities").and_then(Value::as_object_mut) else {
        return;
    };
    let images = caps
        .get("input")
        .and_then(Value::as_array)
        .is_some_and(|types| types.iter().any(|t| t == "image"));
    let materialize = images && payload::remote_images(vendor);
    caps.insert("remote_images".into(), json!(materialize));
    if materialize {
        caps.insert("inline_only".into(), json!(false));
    }
    if let Some(protocols) = caps.get_mut("protocols").and_then(Value::as_array_mut)
        && protocols.iter().any(|p| p == "/v1/chat/completions")
        && !protocols.iter().any(|p| p == "/v1/completions")
    {
        protocols.push(json!("/v1/completions"));
    }
    caps.insert("responses_websocket".into(), json!(websocket));
    caps.insert(
        "token_counts".into(),
        json!(if counts { "local_estimate" } else { "disabled" }),
    );
    caps.insert("previous_response_estimate".into(), json!(counts && native));
}

pub(crate) async fn aux(state: &GatewayHttpState, req: Request) -> Response {
    let Some(dp) = state.dataplane.as_ref() else {
        return offline();
    };
    let (parts, body) = req.into_parts();
    if !local_client(&parts) || !aux_path(&parts.method, parts.uri.path()) {
        return private();
    }
    let mut parts = parts;
    if parts.uri.path() == "/v1/usage"
        && let Err(error) = self_service::consume_usage_platform(&mut parts.uri)
    {
        return error;
    }
    let key = match authenticate_and_peek_quota(
        dp,
        state.rate_limiter.as_ref(),
        &parts.headers,
        &parts.uri,
        WireProtocol::OpenAiChat,
    )
    .await
    {
        Ok(k) => k,
        Err(e) => return e,
    };
    let Some(id) = keys::terminal_slot_id(&key.id) else {
        return private();
    };
    if linux::waiting(id) {
        return linux::empty_catalog(parts.uri.path());
    }
    let selector = match session_header(&parts.headers, false) {
        Ok(value) => value,
        Err(error) => return error,
    };
    let Ok(body) = to_bytes(body, MAX_BODY).await else {
        return invalid();
    };
    let worker = match Worker::for_id(id).and_then(Worker::backend) {
        Ok(worker) => worker,
        Err(error) => return error,
    };
    // Catalog aliases and detail requests always read the authenticated
    // slot's catalog. No caller-controlled suffix reaches the guest here.
    let path = parts.uri.path();
    if parts.method == Method::POST {
        // Session preparation can start a CLI but cannot grant a different
        // model scope from an inference on the same terminal key.
        let Ok(options) = serde_json::from_slice::<payload::ReceiptFields>(&body) else {
            return invalid();
        };
        let model = match options.model.as_deref() {
            Some(model) => model,
            None => match catalog::default_model(worker, id).await {
                Ok(model) => model,
                Err(error) => return error,
            },
        };
        if let Err(reason) = catalog::authorize(dp, worker, &key, id, model).await {
            return reason;
        }
    }
    let detail = model_name(path);
    let target = if detail.is_some() || path == "/models" {
        "/v1/models"
    } else {
        path
    };
    match worker
        .send(
            parts.method,
            &format!("/{id}{target}"),
            parts.uri.query().unwrap_or(""),
            selector,
            body,
        )
        .await
    {
        Ok(res) if res.status().is_success() && target == "/v1/models" => {
            let Ok(raw) = res.json::<Value>().await else {
                return unavailable();
            };
            catalog::response(dp, raw, &key, detail).await
        }
        Ok(res) if res.status().is_success() && includes_queue(parts.uri.path()) => {
            let status = res.status();
            let Ok(mut value) = res.json::<Value>().await else {
                return unavailable();
            };
            if parts.uri.path() == "/v1/runtime" {
                let routing = dp.fleet_store.routing();
                let counts = gateway_proto::is_count_tokens_enabled(&routing.raw);
                let vendor = dp.fleet_store.routing_for_vendor(routing, "anthropic");
                runtime_capabilities(
                    &mut value,
                    &vendor.raw,
                    crate::proxy::terminal_ws_enabled(dp),
                    counts,
                );
            }
            let Some(data) = value.as_object_mut() else {
                return unavailable();
            };
            let configured = queue::Settings::gateway(dp);
            let stats = queue::snapshot(id, key.max_concurrency.unwrap_or(0), configured).await;
            data.insert("queue".into(), stats);
            (status, [(header::CACHE_CONTROL, "no-store")], Json(value)).into_response()
        }
        Ok(res) => raw(res),
        Err(e) => e,
    }
}

// Match the worker's socket write timeout. This bounds downstream backpressure
// only: thinking time and long pauses between upstream chunks do not count.
const SEND_WAIT: Duration = Duration::from_secs(30);
const RESPONSE_BUFFER: usize = 16;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Delivery {
    Complete,
    ClientGone,
    SendTimeout,
    ReadError,
}

enum RelayFrame {
    Chunk(Bytes),
    Eof(oneshot::Sender<()>),
}

fn relay_body() -> (mpsc::Sender<RelayFrame>, Body) {
    let (tx, rx) = mpsc::channel(RESPONSE_BUFFER);
    let stream = stream::unfold(Some(rx), |rx| async move {
        let mut rx = rx?;
        match rx.recv().await {
            Some(RelayFrame::Chunk(bytes)) => return Some((Ok(bytes), Some(rx))),
            Some(RelayFrame::Eof(ack)) => {
                // This confirms consumption by the HTTP body, not a TCP ACK.
                if ack.send(()).is_ok() {
                    return None;
                }
            }
            None => {}
        }
        // A dropped sender, read error or stalled writer must not turn a
        // truncated response into a clean EOF, even if the buffer was full.
        let error = std::io::Error::new(
            std::io::ErrorKind::UnexpectedEof,
            "terminal response interrupted",
        );
        Some((Err(error), None))
    });
    (tx, Body::from_stream(stream))
}

async fn relay_response<E>(
    incoming: impl stream::Stream<Item = Result<Bytes, E>>,
    tx: mpsc::Sender<RelayFrame>,
    permits: impl Send,
) -> Delivery {
    use mpsc::error::SendTimeoutError;
    {
        tokio::pin!(incoming);
        loop {
            let next = tokio::select! {
                biased;
                _ = tx.closed() => return Delivery::ClientGone,
                part = incoming.next() => part,
            };
            let bytes = match next {
                None => break,
                Some(Err(_)) => return Delivery::ReadError,
                Some(Ok(bytes)) => bytes,
            };
            match tx.send_timeout(RelayFrame::Chunk(bytes), SEND_WAIT).await {
                Ok(()) => {}
                Err(SendTimeoutError::Closed(_)) => return Delivery::ClientGone,
                Err(SendTimeoutError::Timeout(_)) => return Delivery::SendTimeout,
            }
        }
    }
    // The worker is done. Do not hold a session or execution permit while
    // the HTTP body drains its last buffered bytes or accounting settles.
    drop(permits);
    let (ack, drained) = oneshot::channel();
    let finish = async { tx.send(RelayFrame::Eof(ack)).await.is_ok() && drained.await.is_ok() };
    match tokio::time::timeout(SEND_WAIT, finish).await {
        Ok(true) => Delivery::Complete,
        Ok(false) => Delivery::ClientGone,
        Err(_) => Delivery::SendTimeout,
    }
}

pub(crate) async fn inference(
    dp: &GatewayDataPlane,
    key: &ApiKeyAuthRecord,
    mut parts: Parts,
    body: Bytes,
    (inflight, permit, terminal): (
        impl Send + 'static,
        impl Send + 'static,
        Option<queue::Permit>,
    ),
    proto: WireProtocol,
    (deadline, clock, clients): (
        tokio::time::Instant,
        timing::Ingress,
        client_admission::Policy,
    ),
) -> Response {
    if !local_client(&parts) {
        return private();
    }
    let Some(path) = payload::canonical_inference(&parts.method, parts.uri.path()) else {
        return private();
    };
    let Some(mut terminal) = terminal else {
        return private();
    };
    let Some(id) = keys::terminal_slot_id(&key.id) else {
        return private();
    };
    if linux::waiting(id) {
        return linux::no_slot();
    }
    let selector = match session_header(&parts.headers, true) {
        Ok(value) => value,
        Err(error) => return error,
    };
    let Ok(input) = serde_json::from_slice::<payload::ReceiptFields>(&body) else {
        return invalid();
    };
    let requested = input.model.as_deref().unwrap_or("sonnet");
    let worker = match Worker::for_id(id).and_then(Worker::backend) {
        Ok(worker) => worker,
        Err(error) => return error,
    };
    let routing = &clients.routing.raw;
    let observe_history =
        path == "/v1/responses" && gateway_proto::is_count_tokens_enabled(routing);
    let policy_start = Instant::now();
    if let Err(reason) = catalog::authorize(dp, worker, key, id, requested).await {
        return reason;
    }
    if let Some(response) = clients.inference(key, &parts, &body, requested).await {
        return response;
    }
    let body = match payload::legacy::chat_input(&mut parts, body) {
        Ok(body) => body,
        Err(error) => return error,
    };
    let egress_start = Instant::now();
    let decision = match proxy_gate(id, deadline).await {
        Ok(decision) => decision,
        Err(response) => return response,
    };
    let media_start = Instant::now();
    let body = match payload::materialize_images(&mut parts, body, path, routing, deadline).await {
        Ok(body) => body,
        Err(response) => return response,
    };
    let Some(policy) = admission::header(dp) else {
        return unavailable();
    };
    let reserve_start = Instant::now();
    let reservation = uuid::Uuid::new_v4().to_string();
    let dp = match dp
        .for_billable_dispatch(key, &reservation, proto, deadline)
        .await
    {
        Ok(d) => d,
        Err(e) => return e,
    };
    // The guest may finish and persist a non-streaming turn *before* it
    // returns HTTP headers. A disconnected caller must not cancel the task
    // that receives the receipt. A failed request is never replayed.
    let id = id.to_owned();
    let key = key.clone();
    let (reply, waiting) = oneshot::channel();
    tokio::spawn(async move {
        if !proxy_guard::shared().permits(&id, &decision) {
            let _ = reply.send(proxy_unavailable(UNKNOWN_BINDING));
            return;
        }
        let history = if observe_history {
            payload::history::begin(
                &key,
                &parts,
                &body,
                input.model.as_deref().unwrap_or("sonnet"),
            )
        } else {
            None
        };
        let worker_start = Instant::now();
        let call = worker
            .send_with_policy(
                Method::POST,
                &format!("/{id}{path}"),
                parts.uri.query().unwrap_or(""),
                selector,
                body,
                Some(policy),
            )
            .await;
        let res = match call {
            Ok(res) => res,
            Err(e) => {
                let _ = reply.send(e);
                return;
            }
        };
        if res.status() == StatusCode::OK
            && let Some(limit) = queue::reported_limit(res.headers())
            && proxy_guard::shared().permits(&id, &decision)
        {
            queue::observe(&decision.target, limit, worker_start);
        }
        let mut timings = clock.headers(
            policy_start,
            egress_start,
            media_start,
            reserve_start,
            worker_start,
            terminal.waited,
        );
        timings.egress_probe(
            decision.cached,
            Some(decision.entry.binding_ms),
            decision.entry.proxy_ms,
            decision.entry.host_ms,
        );
        terminal.bind_response(res.headers());
        // Even an error or missing receipt must hold the session and both
        // permits while the worker is still writing the response.
        let receipt = accounting::Receipt::new(&res, dp, &key, &id, path, &input);
        drop(input);
        drop(parts);
        let (tx, body) = relay_body();
        let response = inference_headers(&res)
            .header("server-timing", timings.server_timing())
            .body(body)
            .unwrap_or_else(|_| unavailable());
        // Dropping an undelivered response closes rx, exactly as if a
        // streaming client disconnected after it received the headers.
        let committed = reply.send(response).is_ok();
        // Inspect only bytes the normal relay actually reads. No additional
        // poll, task, send, or wait is introduced ahead of the HTTP body.
        let mut tap = timing::StreamTap::new(path, &res);
        let mut history = history.and_then(|h| h.response(&res));
        let incoming = res.bytes_stream().inspect(|part| {
            if let Ok(bytes) = part {
                tap.observe(bytes, &mut timings);
                if let Some(observer) = &mut history {
                    observer.observe(bytes);
                }
            }
        });
        let delivery = relay_response(incoming, tx, (permit, terminal)).await;
        // An optional estimate must not hold up accounting. Keep the
        // shutdown guard until the receipt settles, including on disconnect.
        let settle = async move {
            if let Some(receipt) = receipt {
                receipt.settle(worker, delivery, committed, timings).await;
            }
        };
        if committed
            && delivery == Delivery::Complete
            && let Some(observer) = history
        {
            tokio::join!(settle, observer.finish());
        } else {
            settle.await;
        }
        drop(inflight);
    });
    waiting.await.unwrap_or_else(|_| unavailable())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn method(name: &str) -> Method {
        Method::from_bytes(name.as_bytes()).unwrap()
    }

    #[test]
    fn terminal_inference_conflicts_are_not_automatically_retried() {
        for (code, history, allowed) in [
            (409, "untrusted-value", false),
            (410, "untrusted-value", false),
            (200, "imported", true),
            (200, "warm", true),
            (503, "unsupported", false),
        ] {
            let response: reqwest::Response = http::Response::builder()
                .status(code)
                .header("x-orbit-history", history)
                .header("x-should-retry", "true")
                .body("")
                .unwrap()
                .into();
            let out = inference_headers(&response).body(()).unwrap();
            assert_eq!(out.status().as_u16(), code);
            assert_eq!(
                out.headers().get("x-should-retry"),
                matches!(code, 409 | 410).then_some(&HeaderValue::from_static("false"))
            );
            assert_eq!(out.headers().contains_key("x-orbit-history"), allowed);
        }
    }

    #[test]
    fn panel_actions_allow_only_the_login_routes_that_exist() {
        for (verb, action) in [
            ("GET", "login"),
            ("POST", "login"),
            ("POST", "login/code"),
            ("POST", "login/cancel"),
            ("GET", "snapshot"),
            ("POST", "proxy"),
            ("POST", "ticket"),
        ] {
            assert!(panel_action(&method(verb), action), "{verb} {action}");
        }
        for (verb, action) in [
            ("DELETE", "login"),
            ("GET", "login/code"),
            ("GET", "login/cancel"),
            ("DELETE", "login/cancel"),
            ("POST", "login/cancel/"),
            ("POST", "login/cancel/extra"),
            ("POST", "v1/login/cancel"),
            ("POST", "login/other"),
            ("POST", "login/code/extra"),
            ("POST", "login/code/"),
            ("GET", "delete"),
            // These never use the generic pass-through to the worker.
            ("POST", "delete"),
            ("GET", "restore"),
            ("POST", "restore"),
            ("POST", "restore/"),
            ("GET", "key"),
            ("POST", "ws"),
        ] {
            assert!(!panel_action(&method(verb), action), "{verb} {action}");
        }
    }

    #[test]
    fn a_login_code_body_is_only_a_bounded_printable_string() {
        assert!(valid_login_code(&json!({"code": "code#state"})));
        assert!(valid_login_code(&json!({
            "code": "https://platform.claude.com/oauth/code/callback?code=a&state=b"
        })));
        assert!(valid_login_code(&json!({
            "code": "https://claude.ai/magic-link#AbCdEfGhIjKlMnOpQrStUvWxYz012345"
        })));
        assert!(valid_login_code(&json!({"code": "123456"})));
        for bad in [
            json!({}),
            json!({"code": ""}),
            json!({"code": " "}),
            json!({"code": "中文"}),
            json!({"code": 1}),
            json!({"code": "a\nb"}),
            json!({"code": "a\u{7f}b"}),
            json!({"code": "code#state", "extra": true}),
            json!({"other": "code#state"}),
            json!({"code": "x".repeat(4097)}),
        ] {
            assert!(!valid_login_code(&bad), "{bad}");
        }
    }

    #[test]
    fn a_login_start_body_is_only_an_email_address() {
        assert!(valid_login_email(&json!({"email": "owner@example.test"})));
        assert!(valid_login_email(&json!({"email": "a.b+c@sub.example.co"})));
        // Empty means: plain `claude auth login`, no --email hint on the link.
        assert!(valid_login_email(&json!({"email": ""})));
        for bad in [
            json!({}),
            json!({"email": "owner"}),
            json!({"email": "owner@example"}),
            json!({"email": "owner@.example"}),
            json!({"email": "@example.test"}),
            json!({"email": "owner name@example.test"}),
            json!({"email": "owner@example.test\r\nBcc: x"}),
            json!({"email": "<owner@example.test>"}),
            json!({"email": 7}),
            json!({"email": "owner@example.test", "extra": true}),
            json!({"code": "code#state"}),
            json!({"email": format!("{}@example.test", "x".repeat(320))}),
        ] {
            assert!(!valid_login_email(&bad), "{bad}");
        }
    }

    #[test]
    fn browser_login_requires_an_explicit_true_and_a_nonempty_valid_email() {
        assert!(valid_login_email(&json!({
            "email": "first.last+hint@sub.example.test", "browser": true
        })));
        for address in [
            "",
            "owner",
            "a@example",
            "a@b@example.test",
            "a..b@example.test",
            "a@example.test.",
            "a@example..test",
            "a@-example.test",
            "a@host.test/path",
        ] {
            assert!(!valid_login_email(
                &json!({"email":address, "browser":true})
            ));
        }
        for bad in [json!(null), json!(false), json!(1), json!("true")] {
            assert!(!valid_login_email(
                &json!({"email":"a@example.test", "browser":bad})
            ));
        }
        assert!(!valid_login_email(&json!({
            "email":"a@example.test", "browser":true, "slot":"slot2"
        })));
    }

    #[test]
    fn login_attempts_are_explicit_unique_and_bound_to_the_correct_action() {
        let attempt = "0123456789abcdef".repeat(2);
        let check = |action, payload: Value| {
            check_login_body(action, payload.to_string().as_bytes()).is_ok()
        };
        assert!(check("login", json!({"email":""})));
        assert!(check(
            "login",
            json!({"email":"a@example.test","browser":true})
        ));
        assert!(check("login/code", json!({"code":"code#state"})));
        assert!(check(
            "login/code",
            json!({"code":"~".repeat(4096), "attempt":attempt})
        ));
        assert!(check("login/cancel", json!({"attempt":attempt})));
        assert!(!check(
            "login/cancel",
            json!({"attempt":attempt, "code":"123456"})
        ));
        assert!(!check("login/cancel", json!({})));
        assert!(!check("login/code", json!({"attempt":attempt})));
        assert!(!check(
            "login/code",
            json!({"code":"123", "attempt":attempt, "slot":"slot2"})
        ));
        for bad in [
            json!(null),
            json!(123),
            json!(true),
            json!(""),
            json!("A".repeat(32)),
            json!("a".repeat(31)),
            json!("0".repeat(33)),
            json!("g".repeat(32)),
        ] {
            assert!(!check("login/cancel", json!({"attempt":bad})));
            assert!(!check(
                "login/code",
                json!({"code":"123456", "attempt":bad})
            ));
        }
        for bad in [
            r#"{"code":"one","co\u0064e":"two"}"#,
            r#"{"code":"one"} {"code":"two"}"#,
            r#"["one"]"#,
            r#"null"#,
        ] {
            assert!(check_login_body("login/code", bad.as_bytes()).is_err());
        }
        let escaped = format!(
            r#"{{"code":"{}","attempt":"{attempt}"}}"#,
            r"\u0061".repeat(4096)
        );
        assert!(escaped.len() <= LOGIN_CODE_BODY);
        assert!(check_login_body("login/code", escaped.as_bytes()).is_ok());
    }

    #[test]
    fn terminal_runtime_defaults_to_docker_only_on_linux() {
        let input = json!({"name":"Orbit"});
        let linux = Provision::parse(&input, true).unwrap();
        assert_eq!(
            linux.reservation(1),
            json!({"name":"Orbit","mode":"native","upstream_key":null,"first":1,"runtime_type":"docker"})
        );
        assert!(linux.matches_platform(&json!({"platform":"docker"})));
        assert!(!linux.matches_platform(&json!({"platform":"kvm"})));

        let desktop = Provision::parse(&input, false).unwrap();
        assert_eq!(
            desktop.reservation(1),
            json!({"name":"Orbit","mode":"native","upstream_key":null,"first":1})
        );
        assert!(desktop.matches_platform(&json!({"state":"booting"})));
        for runtime in ["docker", "kvm"] {
            let config = json!({"name":"Orbit","runtime_type":runtime});
            assert!(Provision::parse(&config, false).is_err());
        }
    }

    #[test]
    fn terminal_runtime_must_be_an_exact_linux_choice() {
        for runtime in [
            json!(null),
            json!(false),
            json!(1),
            json!([]),
            json!({}),
            json!(""),
            json!("host"),
            json!("KVM"),
            json!("kvm "),
        ] {
            let config = json!({"name":"Orbit","runtime_type":runtime});
            let error = Provision::parse(&config, true).err().unwrap();
            assert_eq!(error.status(), StatusCode::BAD_REQUEST);
        }
        assert!(Provision::parse(&json!({"name":"Orbit","platform":"kvm"}), true).is_err());
    }

    #[test]
    fn terminal_runtime_is_preserved_for_each_reservation_and_checked_before_binding() {
        for (runtime, other) in [("kvm", "docker"), ("docker", "kvm")] {
            let config = json!({"name":"Orbit","mode":"native","runtime_type":runtime});
            let request = Provision::parse(&config, true).unwrap();
            let start = if runtime == "kvm" { 5000 } else { 1 };
            assert_eq!(request.worker().first(), start);
            for first in [start, start + 7] {
                let mut expected = json!({"name":"Orbit","mode":"native","upstream_key":null,"first":first,"runtime_type":runtime});
                if runtime == "kvm" {
                    expected["node_id"] = json!("local");
                }
                assert_eq!(request.reservation(first), expected);
            }
            assert!(request.matches_platform(&json!({"platform":runtime,"state":"booting"})));
            assert!(!request.matches_platform(&json!({"platform":other})));
            assert!(!request.matches_platform(&json!({"platform":null})));
            assert!(!request.matches_platform(&json!({})));
        }
    }

    #[test]
    fn terminal_runtime_remote_placement_preserves_target_and_rejects_other_nodes() {
        for runtime in ["docker", "kvm"] {
            let mut input = json!({
                "name":"Orbit", "node_id":"node-0123abcd", "runtime_type":runtime
            });
            if runtime == "kvm" {
                input["machine"] = json!({"memory":"3g","vcpus":2,"disk_gb":12});
            }
            let request = Provision::parse(&input, true).unwrap();
            assert_eq!(request.worker(), Worker::Cluster);
            let reservation = request.reservation(request.worker().first());
            assert_eq!(reservation["first"], 5000);
            assert_eq!(reservation["node_id"], input["node_id"]);
            assert_eq!(reservation.get("machine"), input.get("machine"));
            assert!(
                request.matches_platform(&json!({"platform":runtime, "node_id":"node-0123abcd"}))
            );
            assert!(!request.matches_platform(&json!({"platform":runtime, "node_id":"local"})));
            assert!(
                !request.matches_platform(&json!({"platform":runtime, "node_id":"node-different"}))
            );
            assert!(!request.matches_platform(&json!({"platform":runtime})));
            assert!(Provision::parse(&input, false).is_err());
        }
        let local = json!({"name":"Orbit", "node_id":"local"});
        assert_eq!(
            Provision::parse(&local, true).unwrap().worker(),
            Worker::Local
        );
        for bad in [
            json!(null),
            json!(3),
            json!(""),
            json!("../x"),
            json!("NODE"),
            json!("a".repeat(65)),
        ] {
            assert!(Provision::parse(&json!({"name":"Orbit", "node_id":bad}), true).is_err());
        }
    }

    #[test]
    fn terminal_runtime_machine_only_accepts_kvm_and_bounded_partial_sizes() {
        for value in [
            json!({}),
            json!({"memory":"3g"}),
            json!({"memory":"2g","vcpus":1,"disk_gb":8}),
            json!({"memory":"16g","vcpus":16,"disk_gb":200}),
        ] {
            assert!(
                Provision::parse(
                    &json!({"name":"Orbit","runtime_type":"kvm","machine":value}),
                    true
                )
                .is_ok()
            );
            assert!(
                Provision::parse(
                    &json!({"name":"Orbit","runtime_type":"docker","machine":value}),
                    true
                )
                .is_err()
            );
        }
        for value in [
            json!(null),
            json!([]),
            json!({"memory":"7g"}),
            json!({"disk_gb":201}),
            json!({"disk_gb":7}),
            json!({"vcpus":0}),
            json!({"vcpus":17}),
            json!({"vcpus":1.5}),
            json!({"vcpus":"2"}),
            json!({"device":"/dev/kvm"}),
        ] {
            assert!(
                Provision::parse(
                    &json!({"name":"Orbit","runtime_type":"kvm","machine":value}),
                    true
                )
                .is_err()
            );
        }
    }

    #[test]
    fn a_proxy_binding_is_a_create_field_on_every_platform() {
        assert!(create_field("proxy_id", false));
        assert!(create_field("proxy_id", true));
        for bad in ["proxy_url", "proxy_expect", "provider", "placement", "key"] {
            assert!(!create_field(bad, true), "{bad}");
        }
    }

    #[test]
    fn a_created_slot_accepts_only_a_pool_entry_name_as_its_proxy() {
        let input = json!({"name":"Orbit","proxy_id":"px-7"});
        for linux in [false, true] {
            let request = Provision::parse(&input, linux).unwrap();
            assert_eq!(request.proxy_id, Some("px-7"));
            let mut expected = json!({
                "name":"Orbit","mode":"native","upstream_key":null,"first":1,"proxy_id":"px-7"
            });
            if linux {
                expected["runtime_type"] = json!("docker");
            }
            assert_eq!(request.reservation(1), expected);
            // Absent or null keeps the direct slot exactly as before.
            for empty in [
                json!({"name":"Orbit"}),
                json!({"name":"Orbit","proxy_id":null}),
            ] {
                let request = Provision::parse(&empty, linux).unwrap();
                assert_eq!(request.proxy_id, None);
                assert!(request.reservation(1).get("proxy_id").is_none());
            }
        }
        for bad in [
            json!(1),
            json!(true),
            json!([]),
            json!({}),
            json!(""),
            json!("px 7"),
            json!("px/7"),
            json!("../px"),
            json!("PX-7\n"),
            json!("p".repeat(65)),
        ] {
            let config = json!({"name":"Orbit","proxy_id":bad});
            assert!(Provision::parse(&config, true).is_err(), "{bad}");
        }
    }

    #[test]
    fn a_local_egress_row_binds_without_a_proxy_address() {
        for id in ["px-local", "px-local-node-2281563d"] {
            let b = local_egress_binding(id).expect("local row is bindable");
            assert_eq!(b.id, id);
            assert!(b.url.is_empty() && b.expect.is_empty());
        }
        for id in ["px-7", "px 7", "", &"p".repeat(65)] {
            assert!(local_egress_binding(id).is_none(), "{id}");
        }
    }

    #[test]
    fn a_pool_entry_becomes_one_forced_proxy_url() {
        assert_eq!(
            proxy_url("socks5", "203.0.113.9", 1080, "", "").as_deref(),
            Some("socks5h://203.0.113.9:1080")
        );
        assert_eq!(
            proxy_url("socks5", "203.0.113.9", 1081, "u@x", "p:w").as_deref(),
            Some("socks5h://u%40x:p%3Aw@203.0.113.9:1081")
        );
        assert_eq!(
            proxy_url("http", "proxy.example", 8080, "a", "").as_deref(),
            Some("http://a:@proxy.example:8080")
        );
        // No credential is ever spliced into the URL unencoded, and a broken
        // row is refused rather than bound.
        for (protocol, host, port, user, pass) in [
            ("socks5", "", 1080, "", ""),
            ("socks5", "203.0.113.9", 0, "", ""),
            ("socks5", "203.0.113.9", 65536, "", ""),
            ("socks5", "203.0.113.9/x", 1080, "", ""),
            ("socks5", "203.0.113.9:1080", 1080, "", ""),
        ] {
            assert!(
                proxy_url(protocol, host, port, user, pass).is_none(),
                "{host} {port} {user} {pass}"
            );
        }
        assert_eq!(
            proxy_url("socks5", "[2001:db8::1]", 1080, "", "").as_deref(),
            Some("socks5h://[2001:db8::1]:1080")
        );
    }

    #[tokio::test(start_paused = true)]
    async fn an_absent_monitor_never_falls_back_to_a_request_probe() {
        let guard = proxy_guard::ProxyGuard::default();
        let start = Instant::now();
        assert!(matches!(
            guard.read("slot", start + Duration::from_secs(10)).await,
            Err(proxy_guard::Unready::Changed)
        ));
        assert_eq!(Instant::now(), start);
        let leader = guard.activate();
        assert!(matches!(
            guard.read("slot", start + Duration::from_millis(25)).await,
            Err(proxy_guard::Unready::Pending)
        ));
        assert_eq!(Instant::now(), start + Duration::from_millis(25));
        assert!(leader.claim().is_none());
        assert!(
            tokio::time::timeout(Duration::from_millis(1), guard.wake.notified())
                .await
                .is_err()
        );
    }

    #[tokio::test]
    async fn only_confirmed_proxy_bindings_are_probed_and_lookup_failures_stay_closed() {
        fn reply(status: u16, value: Value) -> reqwest::Response {
            http::Response::builder()
                .status(status)
                .body(value.to_string())
                .unwrap()
                .into()
        }
        let unbound = json!({"proxy_id":null,"proxy_url":null,"proxy_expect":""});
        assert_eq!(
            binding_response(reply(200, unbound.clone()), None).await,
            Ok(None)
        );
        assert_eq!(
            binding_response(reply(404, json!({})), None).await,
            Ok(None)
        );
        assert_eq!(
            binding_response(reply(404, json!({})), Some("px-1")).await,
            Err(UNKNOWN_BINDING)
        );
        assert_eq!(
            binding_response(reply(503, unbound), None).await,
            Err(UNKNOWN_BINDING)
        );
        let local = json!({"proxy_id":"px-local","proxy_url":"","proxy_expect":""});
        assert_eq!(
            binding_response(reply(200, local), Some("px-local")).await,
            Ok(None)
        );
        let proxy = "socks5h://example.invalid:1080";
        let bound = json!({"proxy_id":"px-1","proxy_url":proxy,"proxy_expect":"203.0.113.9"});
        assert_eq!(
            binding_response(reply(200, bound.clone()), Some("px-1")).await,
            Ok(Some((proxy.to_owned(), "203.0.113.9".to_owned())))
        );
        assert_eq!(
            binding_response(reply(200, bound), Some("px-2")).await,
            Err(BAD_BINDING)
        );
        for value in [
            json!({}),
            json!({"proxy_id":"px-1"}),
            json!({"proxy_id":"px-1","proxy_url":""}),
            json!({"proxy_id":null,"proxy_url":proxy}),
            json!({"proxy_id":"px-1","proxy_url":proxy,"proxy_expect":true}),
            json!({"proxy_id":"bad/id","proxy_url":proxy}),
        ] {
            assert_eq!(
                binding_response(reply(200, value), Some("px-1")).await,
                Err(BAD_BINDING)
            );
        }
    }

    #[tokio::test(start_paused = true)]
    async fn inference_timings_only_expose_local_millisecond_durations() {
        let response: reqwest::Response = http::Response::builder()
            .status(200)
            .header("server-timing", "untrusted;desc=private")
            .body("")
            .unwrap()
            .into();
        assert!(
            !downstream(&response)
                .body(())
                .unwrap()
                .headers()
                .contains_key("server-timing")
        );
        let start = Instant::now();
        let clock = timing::Ingress {
            started: start,
            body_read: start,
            request_bytes: 32,
        };
        tokio::time::advance(Duration::from_millis(1473)).await;
        let timing = clock
            .headers(
                start,
                start + Duration::from_micros(901),
                start + Duration::from_millis(2),
                start + Duration::from_millis(12),
                start + Duration::from_millis(17),
                None,
            )
            .server_timing();
        let out = inference_headers(&response)
            .header("server-timing", timing)
            .body(())
            .unwrap();
        assert_eq!(out.headers().get_all("server-timing").iter().count(), 1);
        assert_eq!(
            out.headers()["server-timing"],
            "orbit-policy;dur=0, orbit-egress;dur=2, orbit-media;dur=10, orbit-reserve;dur=5, orbit-worker;dur=1456, orbit-queue;dur=0, orbit-body;dur=0, orbit-admission;dur=0, orbit-ingress;dur=1473"
        );
        let now = Instant::now();
        assert_eq!(
            clock
                .headers(now, now, now, now, now, Some(Duration::from_micros(19499)))
                .server_timing(),
            "orbit-policy;dur=0, orbit-egress;dur=0, orbit-media;dur=0, orbit-reserve;dur=0, orbit-worker;dur=0, orbit-queue;dur=19, orbit-body;dur=0, orbit-admission;dur=1454, orbit-ingress;dur=1473"
        );
    }

    #[test]
    fn session_headers_merge_only_unambiguous_inference_labels() {
        let internal = HeaderValue::from_static("22222222-2211-47b1-8aaa-000000000001");
        let label = HeaderValue::from_static("order.A_1:@+-");
        let mut headers = HeaderMap::new();
        for key in [
            "x-claude-code-session-id",
            "x-conversation-id",
            "x-session-id",
        ] {
            headers.insert(key, label.clone());
            assert!(matches!(
                session_header(&headers, true).unwrap(),
                Some(SessionHeader::Label(value)) if value == label && value.is_sensitive()
            ));
            assert!(session_header(&headers, false).is_err());
        }
        headers.insert("x-session-id", internal.clone());
        assert!(session_header(&headers, true).is_err());
        headers.insert("x-conversation-id", internal.clone());
        headers.insert("x-claude-code-session-id", internal.clone());
        assert!(matches!(
            session_header(&headers, true).unwrap(),
            Some(SessionHeader::Direct(value)) if value == internal
        ));
        headers.clear();
        headers.insert("x-session-id", internal.clone());
        assert!(matches!(
            session_header(&headers, false).unwrap(),
            Some(SessionHeader::Direct(value)) if value == internal
        ));
    }

    #[test]
    fn labels_are_short_ascii_and_duplicate_fields_are_rejected() {
        for name in [
            "x-session-id",
            "x-conversation-id",
            "x-claude-code-session-id",
        ] {
            let mut fields = HeaderMap::new();
            for bad in [
                "",
                "two words",
                "/path",
                "foo,bar",
                "a%20b",
                "中文",
                &"z".repeat(129),
            ] {
                fields.insert(name, HeaderValue::from_bytes(bad.as_bytes()).unwrap());
                assert!(session_header(&fields, true).is_err());
            }
            let valid = HeaderValue::from_str(&"a".repeat(128)).unwrap();
            fields.insert(name, valid.clone());
            assert!(session_header(&fields, true).is_ok());
            fields.append(name, valid);
            assert!(session_header(&fields, true).is_err());
        }
    }

    #[test]
    fn runtime_features_follow_gateway_switches_and_preserve_guest_restrictions() {
        let mut guest = json!({"mode":"native","capabilities":{
            "input":["text","image"],"inline_only":true
        }});
        let mut previous = guest.clone();
        runtime_capabilities(&mut guest, &json!({}), true, true);
        assert_eq!(guest["capabilities"]["inline_only"], false);
        assert_eq!(guest["capabilities"]["remote_images"], true);
        assert_eq!(guest["capabilities"]["responses_websocket"], true);
        assert_eq!(guest["capabilities"]["token_counts"], "local_estimate");
        assert_eq!(guest["capabilities"]["previous_response_estimate"], true);
        assert!(guest["capabilities"].get("claude_file_id").is_none());
        runtime_capabilities(
            &mut previous,
            &json!({"compatibility":{"materialize_remote_images":false}}),
            false,
            false,
        );
        assert_eq!(previous["capabilities"]["inline_only"], true);
        assert_eq!(previous["capabilities"]["remote_images"], false);
        assert_eq!(previous["capabilities"]["responses_websocket"], false);
        assert_eq!(previous["capabilities"]["token_counts"], "disabled");
        let mut text =
            json!({"mode":"deepseek","capabilities":{"input":["text"],"inline_only":true}});
        runtime_capabilities(&mut text, &json!({}), true, true);
        assert_eq!(text["capabilities"]["remote_images"], false);
        assert_eq!(text["capabilities"]["inline_only"], true);
        assert_eq!(text["capabilities"]["previous_response_estimate"], false);
        let mut empty = json!({"state":"empty"});
        runtime_capabilities(&mut empty, &json!({}), true, true);
        assert!(empty.get("capabilities").is_none());
    }

    #[test]
    fn completion_route_is_advertised_only_if_the_chat_backend_is_present() {
        let mut row = json!({"capabilities":{"protocols":["/v1/chat/completions"]}});
        for _ in 0..2 {
            runtime_capabilities(&mut row, &json!({}), false, true);
        }
        assert_eq!(
            row["capabilities"]["protocols"],
            json!(["/v1/chat/completions", "/v1/completions"])
        );
        let mut limited = json!({"capabilities":{"protocols":["/v1/messages"]}});
        runtime_capabilities(&mut limited, &json!({}), false, true);
        assert_eq!(
            limited["capabilities"]["protocols"],
            json!(["/v1/messages"])
        );
    }

    #[test]
    fn public_routes_never_accept_admin_or_legacy_paths() {
        for path in [
            "/models",
            "/v1/models",
            "/models/sonnet",
            "/v1/models/claude-opus-4.5",
        ] {
            assert!(aux_path(&Method::GET, path));
            assert!(!aux_path(&Method::POST, path));
        }
        for path in ["/v1/messages", "/v1/chat/completions", "/v1/responses"] {
            assert!(inference_path(&Method::POST, path));
            assert!(!inference_path(&Method::GET, path));
        }
        assert!(aux_path(
            &Method::DELETE,
            "/v1/sessions/22222222-2211-47b1-8aaa-000000000001"
        ));
        for path in [
            "/v1/sessions/../start",
            "/models/..",
            "/models/name%2fsecret",
            "/v1/models/foo/../stop",
            "/v1/slots/slot",
            "/v1/slots%2Fslot",
            "/v1/login",
            "/v1/login/code",
            "/v1/login/cancel",
            "/login",
            "/login/code",
            "/login/cancel",
            "/slot/key",
            "/v1/messages/count_tokens",
            "/admin",
            "/v1/images/generations",
            "/control/slots",
            "/v1/../commit",
        ] {
            for m in [Method::GET, Method::POST, Method::DELETE] {
                assert!(!aux_path(&m, path) && !inference_path(&m, path));
            }
        }
    }
    #[test]
    fn quota_cleanup_does_not_include_inference_or_prewarm() {
        for path in [
            "/v1/usage",
            "/v1/overview",
            "/v1/runtime",
            "/v1/sessions/22222222-2211-47b1-8aaa-000000000001",
        ] {
            assert!(accounting_or_cleanup(path));
        }
        for path in [
            "/v1/slots",
            "/v1/sessions",
            "/v1/messages",
            "/v1/responses",
            "/v1/chat/completions",
            "/v1/models",
            "/v1/slots/invalid",
        ] {
            assert!(!accounting_or_cleanup(path));
        }
    }
    #[test]
    fn queries_are_typed_and_cannot_smuggle_credentials() {
        let valid = format!("req_{}", "0a".repeat(16));
        assert!(accounting::valid_receipt(&valid));
        assert!(query_string(&format!("limit=1&request_id={valid}"), false).is_ok());
        assert_eq!(
            query_string("beta=true&since_ms=15", false).unwrap(),
            "since_ms=15"
        );
        for s in [
            "limit=1&limit=2",
            "limit=-1",
            "session=abc",
            "request_id=unsupported",
            "key=secret",
            "url=https://invalid.invalid",
            "%6bey=x",
            "request_id=../../stop",
        ] {
            assert!(query_string(s, false).is_err());
        }
    }
    #[test]
    fn history_search_is_bounded_and_only_allowed_on_session_lists() {
        let query = "view=history&offset=0&limit=10&q=%E4%BC%9A%E8%AF%9D+abc";
        assert_eq!(query_string(query, true).unwrap(), query);
        assert!(query_string(&format!("q={}", "槽".repeat(64)), true).is_ok());
        assert!(query_string(&format!("q={}", "槽".repeat(65)), true).is_err());
        for field in ["view=history", "offset=0", "q=name"] {
            assert!(query_string(field, false).is_err());
        }
        for field in [
            "view=other",
            "offset=-1",
            "offset=+3",
            "offset=1.5",
            "offset=",
            "offset=18446744073709551616",
            "offset=9007199254740993",
            "q=a&%71=b",
            "view=history&view=history",
            "q=%E2%80%8B",
            "q=%E2%80%AE",
            "q=%E2%80%A8",
            "q=%00",
            "q=%0A",
            "q=%7F",
            "q=%C2%85",
            "q=%FF",
            "q=ok&key=secret",
        ] {
            assert!(query_string(field, true).is_err(), "{field}");
        }
        // Encoded query separators remain part of the search text.
        assert_eq!(query_string("q=a%26b%3Dc", true).unwrap(), "q=a%26b%3Dc");
    }
    #[test]
    fn creation_overrides_all_new_slot_entry_points() {
        let mut routes = Vec::new();
        override_creation(&mut routes);
        assert_eq!(routes.len(), 4);
        for path in [
            CREATE,
            "/api/panel/vms/package",
            "/api/panel/gemini/package",
            "/api/panel/gemini/environments",
        ] {
            assert!(
                routes
                    .iter()
                    .any(|(method, p, _)| *method == spec::Method::Post && p == &path)
            );
        }
    }
    #[test]
    fn only_loopback_transport_and_host_may_reach_the_worker() {
        let (mut parts, _) = Request::builder()
            .header(header::HOST, "127.0.0.1:8787")
            .body(Body::empty())
            .unwrap()
            .into_parts();
        assert!(!local_client(&parts));
        parts
            .extensions
            .insert(ConnectInfo("192.0.2.1:4321".parse::<SocketAddr>().unwrap()));
        assert!(!local_client(&parts));
        parts
            .extensions
            .insert(ConnectInfo("127.0.0.1:4321".parse::<SocketAddr>().unwrap()));
        assert!(local_client(&parts));
        parts
            .headers
            .insert("x-forwarded-for", HeaderValue::from_static("127.0.0.1"));
        assert!(!local_client(&parts));
        parts.headers.remove("x-forwarded-for");
        parts.headers.insert(
            header::ORIGIN,
            HeaderValue::from_static("https://invalid.invalid"),
        );
        assert!(!local_client(&parts));
    }
}

#[cfg(test)]
mod relay_tests {
    use super::*;

    #[tokio::test(start_paused = true)]
    async fn slow_upstream_does_not_spend_the_downstream_budget() {
        let (tx, body) = relay_body();
        let incoming = stream::once(async {
            tokio::time::sleep(SEND_WAIT * 3).await;
            Ok::<_, ()>(Bytes::from_static(b"data: answer\n\n"))
        });
        let (delivery, bytes) = tokio::join!(relay_response(incoming, tx, ()), to_bytes(body, 100));
        assert_eq!(delivery, Delivery::Complete);
        assert_eq!(bytes.unwrap(), "data: answer\n\n");
    }

    #[tokio::test(start_paused = true)]
    async fn upstream_eof_releases_permits_even_if_the_client_drops_buffered_bytes() {
        let (tx, body) = relay_body();
        let (permit, released) = oneshot::channel::<()>();
        let incoming = stream::iter([Ok::<_, ()>(Bytes::from_static(b"reply"))]);
        let task = tokio::spawn(relay_response(incoming, tx, permit));
        assert!(released.await.is_err());
        assert!(!task.is_finished());
        drop(body);
        assert_eq!(task.await.unwrap(), Delivery::ClientGone);
    }

    #[tokio::test(start_paused = true)]
    async fn disconnect_interrupts_a_silent_stream_or_full_buffer() {
        for full in [false, true] {
            let (tx, body) = relay_body();
            let count = if full { RESPONSE_BUFFER + 1 } else { 0 };
            let incoming = stream::iter((0..count).map(|_| Ok::<_, ()>(Bytes::from_static(b"x"))))
                .chain(stream::pending());
            let start = Instant::now();
            let task = tokio::spawn(relay_response(incoming, tx, ()));
            tokio::task::yield_now().await;
            drop(body);
            assert_eq!(task.await.unwrap(), Delivery::ClientGone);
            assert_eq!(start.elapsed(), Duration::ZERO);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn stalled_data_and_eof_are_bounded_and_never_look_complete() {
        // A short reply can fit entirely in the buffer before the client
        // reads anything. Also cover a full buffer and an unsent data chunk.
        for count in [1, RESPONSE_BUFFER, RESPONSE_BUFFER + 1] {
            let (tx, body) = relay_body();
            let incoming = stream::iter((0..count).map(|_| Ok::<_, ()>(Bytes::from_static(b"x"))));
            let start = Instant::now();
            assert_eq!(
                relay_response(incoming, tx, ()).await,
                Delivery::SendTimeout
            );
            assert_eq!(start.elapsed(), SEND_WAIT);
            assert!(to_bytes(body, 1024).await.is_err());
        }
    }

    #[tokio::test]
    async fn read_error_stops_polling_and_never_emits_a_successful_tail() {
        let (tx, body) = relay_body();
        let mut reads = 0;
        let incoming = stream::iter([
            Ok(Bytes::from_static(b"data: partial\n\n")),
            Err("private upstream error"),
            Ok(Bytes::from_static(b"data: [DONE]\n\n")),
        ])
        .inspect(|_| reads += 1);
        assert_eq!(relay_response(incoming, tx, ()).await, Delivery::ReadError);
        assert_eq!(reads, 2);
        let mut body = body.into_data_stream();
        assert_eq!(body.next().await.unwrap().unwrap(), "data: partial\n\n");
        let error = body.next().await.unwrap().unwrap_err();
        assert!(!error.to_string().contains("private"));
        assert!(body.next().await.is_none());
    }
}
