//! Administrator-only PTY console. The upstream panel gate owns authentication,
//! role checks and cross-site write protection for this extension.
use crate::terminal_slots::{backend_port, panel};
use axum::{
    Extension,
    extract::{FromRequestParts, Request, State, ws::WebSocketUpgrade},
    response::{IntoResponse, Response},
    routing::{MethodRouter, get, on},
};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use bytes::Bytes;
use http::{HeaderMap, HeaderValue, StatusCode, Version, header, uri::Authority};
use http_body_util::Empty;
use hyper::upgrade::{OnUpgrade, Upgraded};
use hyper_util::rt::TokioIo;
use std::{
    net::{IpAddr, Ipv4Addr},
    time::Duration,
};
use tokio::{net::TcpStream, time::timeout};
use vm2_panel::{
    acl::{AclDecision, MSG_FORBIDDEN_DEFAULT, PanelRole},
    auth::{AuthContext, AuthKind},
    ext::PanelExtension,
    handlers::RequestMeta,
    routes::spec::Method,
    state::PanelState,
};

const ROOT: &str = "/api/panel/terminal-slots";
const WS: &str = "/api/panel/terminal-slots/:id/ws";
const HANDSHAKE: Duration = Duration::from_secs(5);
const HTTP: &[(Method, &str)] = &[
    (Method::Get, "/api/panel/terminal-slots"),
    (Method::Post, "/api/panel/terminal-slots"),
    (Method::Get, "/api/panel/terminal-slots/:id/key"),
    (Method::Get, "/api/panel/terminal-slots/:id/snapshot"),
    (Method::Post, "/api/panel/terminal-slots/:id/start"),
    (Method::Post, "/api/panel/terminal-slots/:id/stop"),
    (Method::Post, "/api/panel/terminal-slots/:id/proxy"),
    (Method::Get, "/api/panel/terminal-slots/:id/egress"),
    (Method::Post, "/api/panel/terminal-slots/:id/recover"),
    (Method::Post, "/api/panel/terminal-slots/:id/management"),
    (Method::Get, "/api/panel/terminal-slots/:id/login"),
    (Method::Post, "/api/panel/terminal-slots/:id/login"),
    (Method::Post, "/api/panel/terminal-slots/:id/login/code"),
    (Method::Post, "/api/panel/terminal-slots/:id/login/cancel"),
    (Method::Get, "/api/panel/terminal-slots/:id/telemetry"),
    (Method::Post, "/api/panel/terminal-slots/:id/telemetry"),
    (Method::Get, "/api/panel/terminal-slots/:id/quota"),
    (Method::Post, "/api/panel/terminal-slots/:id/quota"),
    (Method::Get, "/api/panel/terminal-slots/:id/subscription"),
    (Method::Post, "/api/panel/terminal-slots/:id/ticket"),
    (Method::Get, "/api/panel/terminal-slots/:id/v1/runtime"),
    (Method::Get, "/api/panel/terminal-slots/:id/v1/models"),
    (Method::Get, "/api/panel/terminal-slots/:id/v1/slots"),
    (Method::Get, "/api/panel/terminal-slots/:id/v1/sessions"),
    (Method::Get, "/api/panel/terminal-slots/:id/v1/usage"),
    (Method::Get, "/api/panel/terminal-slots/:id/v1/overview"),
];

pub(crate) struct TerminalPanel;

impl PanelExtension for TerminalPanel {
    fn owns_path(&self, path: &str) -> bool {
        path.strip_prefix(ROOT)
            .is_some_and(|tail| tail.is_empty() || tail.starts_with('/'))
    }

    fn authorize(&self, _method: &str, path: &str, role: PanelRole) -> Option<AclDecision> {
        self.owns_path(path).then(|| match role {
            PanelRole::Admin => AclDecision::allow(role),
            _ => AclDecision::deny(role, MSG_FORBIDDEN_DEFAULT),
        })
    }

    fn routes(&self) -> Vec<(Method, &'static str, MethodRouter<PanelState>)> {
        let mut routes: Vec<_> = HTTP
            .iter()
            .map(|&(method, path)| (method, path, on(method.filter(), panel)))
            .collect();
        routes.push((Method::Get, WS, get(terminal_ws)));
        if vm2_panel::terminal_origin::linux_docker() {
            routes.push((Method::Get, "/api/panel/terminal-slots/trash", get(panel)));
            for path in [
                "/api/panel/terminal-slots/:id/delete",
                "/api/panel/terminal-slots/:id/restore",
            ] {
                routes.push((Method::Post, path, axum::routing::post(panel)));
            }
        }
        routes
    }
}

fn local_origin(headers: &HeaderMap, meta: &RequestMeta) -> bool {
    let Some(host) = headers
        .get(header::HOST)
        .and_then(|h| h.to_str().ok())
        .and_then(|h| h.parse::<Authority>().ok())
    else {
        return false;
    };
    headers.get_all(header::HOST).iter().count() == 1
        && headers.get_all(header::ORIGIN).iter().count() == 1
        && matches!(host.host(), "127.0.0.1" | "localhost" | "[::1]")
        && meta
            .remote_addr
            .as_deref()
            .is_some_and(|addr| addr.parse::<IpAddr>().is_ok_and(|ip| ip.is_loopback()))
        && meta.same_origin_post(None)
}

fn terminal_id(path: &str) -> Option<&str> {
    let id = path
        .strip_prefix(ROOT)?
        .strip_prefix('/')?
        .strip_suffix("/ws")?;
    let suffix = id.strip_prefix("slot")?;
    if suffix.len() > 4 || suffix.starts_with('0') || !suffix.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    Some(id)
}

// Rebuild the target from the fixed runtime contract. Never forward unrelated
// query fields, a panel session, an Authorization header or browser cookies.
fn terminal_target(path: &str, query: &str) -> Option<String> {
    let id = terminal_id(path)?;
    if query.len() > 512 {
        return None;
    }
    let (mut ticket, mut cols, mut rows) = (None, None, None);
    for (field, value) in url::form_urlencoded::parse(query.as_bytes()) {
        match field.as_ref() {
            "ticket"
                if ticket.is_none()
                    && value.len() == 43
                    && value
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_')) =>
            {
                ticket = Some(value);
            }
            "cols" if cols.is_none() => cols = Some(value.parse::<u16>().ok()?),
            "rows" if rows.is_none() => rows = Some(value.parse::<u16>().ok()?),
            _ => return None,
        }
    }
    let (ticket, cols, rows) = (ticket?, cols?, rows?);
    if !(2..=500).contains(&cols) || !(1..=250).contains(&rows) {
        return None;
    }
    Some(format!(
        "/terminal/{id}?ticket={ticket}&cols={cols}&rows={rows}"
    ))
}

async fn terminal_ws(
    State(state): State<PanelState>,
    Extension(auth): Extension<AuthContext>,
    Extension(meta): Extension<RequestMeta>,
    req: Request,
) -> Result<Response, StatusCode> {
    if !matches!(auth.kind, AuthKind::Session | AuthKind::Master)
        || auth.identity().role != PanelRole::Admin
        || !(local_origin(req.headers(), &meta)
            || vm2_panel::terminal_origin::via_edge(
                meta.remote_addr.as_deref().and_then(|s| s.parse().ok()),
                req.headers(),
                true,
            ))
    {
        return Err(StatusCode::FORBIDDEN);
    }
    let id = terminal_id(req.uri().path()).ok_or(StatusCode::BAD_REQUEST)?;
    let port = backend_port(id).ok_or(StatusCode::SERVICE_UNAVAILABLE)?;
    let mut shutdown = state.streams.register();
    if state.lifecycle.is_shutting_down() {
        return Err(StatusCode::SERVICE_UNAVAILABLE);
    }
    let target = terminal_target(req.uri().path(), req.uri().query().unwrap_or_default())
        .ok_or(StatusCode::BAD_REQUEST)?;
    let (mut parts, _) = req.into_parts();
    let h = &parts.headers;
    if parts.version != Version::HTTP_11
        || h.contains_key(header::TRANSFER_ENCODING)
        || h.get_all(header::CONTENT_LENGTH).iter().any(|v| v != "0")
        || [
            header::SEC_WEBSOCKET_KEY,
            header::SEC_WEBSOCKET_VERSION,
            header::UPGRADE,
        ]
        .iter()
        .any(|name| h.get_all(name).iter().count() != 1)
    {
        return Err(StatusCode::BAD_REQUEST);
    }
    let key = h
        .get(header::SEC_WEBSOCKET_KEY)
        .and_then(|v| v.to_str().ok())
        .filter(|v| v.len() == 24 && STANDARD.decode(v).is_ok_and(|b| b.len() == 16))
        .ok_or(StatusCode::BAD_REQUEST)?
        .to_owned();
    // Axum consumes the extension when validating the browser's handshake.
    // Keep an unpolled clone for the same raw-upgrade path used by the gateway.
    let browser = parts
        .extensions
        .get::<OnUpgrade>()
        .cloned()
        .ok_or(StatusCode::BAD_REQUEST)?;
    let _validated = WebSocketUpgrade::from_request_parts(&mut parts, &())
        .await
        .map_err(|_| StatusCode::BAD_REQUEST)?;
    let accept = HeaderValue::from_str(&gateway_upstream::compute_ws_accept(&key))
        .map_err(|_| StatusCode::BAD_GATEWAY)?;
    let runtime = timeout(HANDSHAKE, connect_runtime(port, &target, &key, &accept))
        .await
        .map_err(|_| StatusCode::GATEWAY_TIMEOUT)??;
    tokio::spawn(async move {
        let Ok(Ok(browser)) = timeout(HANDSHAKE, browser).await else {
            return;
        };
        let mut browser = TokioIo::new(browser);
        let mut runtime = TokioIo::new(runtime);
        tokio::select! {
            _ = shutdown.closed() => {},
            _ = tokio::io::copy_bidirectional(&mut browser, &mut runtime) => {},
        }
    });

    let mut response = StatusCode::SWITCHING_PROTOCOLS.into_response();
    let out = response.headers_mut();
    out.insert(header::UPGRADE, HeaderValue::from_static("websocket"));
    out.insert(header::CONNECTION, HeaderValue::from_static("Upgrade"));
    out.insert(header::SEC_WEBSOCKET_ACCEPT, accept);
    Ok(response)
}

async fn connect_runtime(
    port: u16,
    target: &str,
    key: &str,
    accept: &HeaderValue,
) -> Result<Upgraded, StatusCode> {
    let host = format!("127.0.0.1:{port}");
    let request = http::Request::get(target)
        .header(header::HOST, &host)
        .header(header::ORIGIN, format!("http://{host}"))
        .header(header::CONNECTION, "Upgrade")
        .header(header::UPGRADE, "websocket")
        .header(header::SEC_WEBSOCKET_KEY, key)
        .header(header::SEC_WEBSOCKET_VERSION, "13")
        .body(Empty::<Bytes>::new())
        .map_err(|_| StatusCode::BAD_REQUEST)?;
    let stream = TcpStream::connect((Ipv4Addr::LOCALHOST, port))
        .await
        .map_err(|_| StatusCode::BAD_GATEWAY)?;
    let (mut sender, connection) = hyper::client::conn::http1::handshake(TokioIo::new(stream))
        .await
        .map_err(|_| StatusCode::BAD_GATEWAY)?;
    tokio::spawn(async move {
        let _ = timeout(HANDSHAKE, connection.with_upgrades()).await;
    });
    let mut reply = sender
        .send_request(request)
        .await
        .map_err(|_| StatusCode::BAD_GATEWAY)?;
    if reply.status() != StatusCode::SWITCHING_PROTOCOLS {
        return Err(match reply.status() {
            StatusCode::BAD_REQUEST
            | StatusCode::FORBIDDEN
            | StatusCode::NOT_FOUND
            | StatusCode::CONFLICT
            | StatusCode::TOO_MANY_REQUESTS
            | StatusCode::SERVICE_UNAVAILABLE => reply.status(),
            _ => StatusCode::BAD_GATEWAY,
        });
    }
    let h = reply.headers();
    if h.get(header::SEC_WEBSOCKET_ACCEPT) != Some(accept)
        || h.get_all(header::SEC_WEBSOCKET_ACCEPT).iter().count() != 1
        || !h
            .get(header::UPGRADE)
            .is_some_and(|v| v.as_bytes().eq_ignore_ascii_case(b"websocket"))
        || !h
            .get(header::CONNECTION)
            .is_some_and(|v| v.as_bytes().eq_ignore_ascii_case(b"upgrade"))
        || h.contains_key(header::SEC_WEBSOCKET_EXTENSIONS)
        || h.contains_key(header::SEC_WEBSOCKET_PROTOCOL)
    {
        return Err(StatusCode::BAD_GATEWAY);
    }
    hyper::upgrade::on(&mut reply)
        .await
        .map_err(|_| StatusCode::BAD_GATEWAY)
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::Body;
    use std::sync::Arc;
    use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
    use tower::ServiceExt;
    use vm2_panel::{
        config::{Env, PanelConfig},
        node_headers::NodeHeaders,
        state::PanelStateBuilder,
        store::{MemorySessions, MemorySettings, MemoryUsers},
    };

    #[test]
    fn admin_panel_never_dispatches_or_bills_inference() {
        assert_eq!(
            HTTP.iter()
                .filter(|(_, path)| path.ends_with("/egress"))
                .copied()
                .collect::<Vec<_>>(),
            [(Method::Get, "/api/panel/terminal-slots/:id/egress")]
        );
        assert_eq!(
            HTTP.iter()
                .filter(|(_, path)| path.ends_with("/subscription"))
                .copied()
                .collect::<Vec<_>>(),
            [(Method::Get, "/api/panel/terminal-slots/:id/subscription")]
        );
        for &(method, path) in HTTP {
            if path.contains("/v1/") {
                assert_eq!(
                    method,
                    Method::Get,
                    "{path} must use the public key API for writes"
                );
            }
            assert!(!path.ends_with("/check"));
        }
    }

    #[tokio::test]
    async fn subscription_rejects_untrusted_or_ambiguous_reads_before_contacting_the_worker() {
        rejects_ambiguous_read("/api/panel/terminal-slots/slot/subscription").await;
    }

    #[tokio::test]
    async fn egress_rejects_untrusted_or_ambiguous_reads_before_contacting_the_worker() {
        rejects_ambiguous_read("/api/panel/terminal-slots/slot/egress").await;
    }

    async fn rejects_ambiguous_read(path: &str) {
        let state = PanelStateBuilder::new(
            PanelConfig::from_env(Env::from_pairs([("KIN_API_KEY", "test-only-key")])),
            Arc::new(MemorySettings::new()),
            Arc::new(MemoryUsers::new()),
            Arc::new(MemorySessions::new()),
        )
        .extension(Arc::new(TerminalPanel))
        .build();
        let denied = StatusCode::FORBIDDEN;
        let invalid = StatusCode::BAD_REQUEST;
        let session = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";
        let admin = (AuthKind::Session, "admin");
        for ((kind, role), query, field, body, expected) in [
            ((AuthKind::Managed, "admin"), "", None, "", denied),
            ((AuthKind::Integration, "admin"), "", None, "", denied),
            ((AuthKind::Session, "user"), "", None, "", denied),
            (
                admin,
                "",
                Some(("origin", "https://other.test")),
                "",
                denied,
            ),
            (
                admin,
                "",
                Some(("sec-fetch-site", "cross-site")),
                "",
                denied,
            ),
            ((AuthKind::Master, "admin"), "?", None, "", invalid),
            (admin, "?beta=true", None, "", invalid),
            (admin, "?slot=slot2", None, "", invalid),
            (admin, "", Some(("x-session-id", session)), "", invalid),
            (admin, "", Some(("x-conversation-id", session)), "", invalid),
            (
                admin,
                "",
                Some(("x-claude-code-session-id", session)),
                "",
                invalid,
            ),
            (admin, "", Some(("x-vm2api-pool", "other")), "", invalid),
            (admin, "", Some(("content-length", "1")), "", invalid),
            (
                admin,
                "",
                Some(("transfer-encoding", "chunked")),
                "",
                invalid,
            ),
            (admin, "", None, "{}", invalid),
        ] {
            let mut builder = Request::builder()
                .method("GET")
                .uri(format!("{path}{query}"))
                .header(header::HOST, "127.0.0.1:8787");
            if let Some((field, value)) = field {
                builder = builder.header(field, value);
            }
            let req = builder.body(Body::from(body)).unwrap();
            let meta = RequestMeta {
                method: "GET".to_owned(),
                raw_url: format!("{path}{query}"),
                path: path.to_owned(),
                search: query.to_owned(),
                headers: NodeHeaders::from_header_map(req.headers()),
                remote_addr: Some("127.0.0.1".to_owned()),
                encrypted: false,
            };
            let auth = AuthContext {
                kind,
                role: Some(role.to_owned()),
                ..AuthContext::master()
            };
            let res = panel(State(state.clone()), Extension(auth), Extension(meta), req)
                .await
                .unwrap_err();
            assert_eq!(res.status(), expected);
            assert_eq!(res.headers()[header::CACHE_CONTROL], "no-store");
        }
    }

    #[test]
    fn manifest_and_admin_grants_are_scoped_to_the_registered_routes() {
        let owners = crate::RouteOwnership::embedded_default();
        for (method, path, _) in TerminalPanel.routes() {
            let concrete = path.replace(":id", "slot2").replace(":session", "fixture");
            if path == WS {
                assert!(owners.should_serve_control_plane_ws_in_rust(&concrete));
            } else {
                assert!(owners.should_serve_control_plane_http_in_rust(method.as_str(), &concrete));
            }
            for role in [
                PanelRole::Admin,
                PanelRole::Super,
                PanelRole::User,
                PanelRole::Unknown,
            ] {
                let decision = TerminalPanel
                    .authorize(method.as_str(), &concrete, role)
                    .unwrap();
                assert_eq!(decision.ok, role == PanelRole::Admin);
            }
        }
        for other in [
            "/api/panel/vms",
            "/api/panel/terminal-slots-other",
            "/v1/messages",
        ] {
            assert!(!TerminalPanel.owns_path(other));
            assert!(
                TerminalPanel
                    .authorize("GET", other, PanelRole::Admin)
                    .is_none()
            );
        }
    }

    #[tokio::test]
    async fn original_panel_gate_still_requires_authentication() {
        let state = PanelStateBuilder::new(
            PanelConfig::from_env(Env::from_pairs([("KIN_API_KEY", "test-only-key")])),
            Arc::new(MemorySettings::new()),
            Arc::new(MemoryUsers::new()),
            Arc::new(MemorySessions::new()),
        )
        .extension(Arc::new(TerminalPanel))
        .build();
        let app = vm2_panel::panel_app(state);
        for (method, path) in [
            ("GET", ROOT),
            ("POST", ROOT),
            ("GET", "/api/panel/terminal-slots/slot/login"),
            ("POST", "/api/panel/terminal-slots/slot/login"),
            ("POST", "/api/panel/terminal-slots/slot/login/code"),
            ("POST", "/api/panel/terminal-slots/slot/login/cancel"),
            ("GET", "/api/panel/terminal-slots/slot/subscription"),
            ("GET", "/api/panel/terminal-slots/slot/egress"),
            ("GET", "/api/panel/terminal-slots/slot/ws"),
        ] {
            let req = Request::builder()
                .method(method)
                .uri(path)
                .header(header::HOST, "127.0.0.1:8787")
                .header(header::UPGRADE, "websocket")
                .body(Body::empty())
                .unwrap();
            let resp = app.clone().oneshot(req).await.unwrap();
            assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
        }
    }

    #[tokio::test]
    async fn login_rejects_foreign_writes_and_non_admin_keys_before_reading_input() {
        let state = PanelStateBuilder::new(
            PanelConfig::from_env(Env::from_pairs([("KIN_API_KEY", "test-only-key")])),
            Arc::new(MemorySettings::new()),
            Arc::new(MemoryUsers::new()),
            Arc::new(MemorySessions::new()),
        )
        .extension(Arc::new(TerminalPanel))
        .build();
        let same = "http://127.0.0.1:8787";
        let denied = StatusCode::FORBIDDEN;
        let invalid = StatusCode::BAD_REQUEST;
        for (kind, role, origin, expected) in [
            (AuthKind::Managed, "admin", same, denied),
            (AuthKind::Integration, "admin", same, denied),
            (AuthKind::Session, "user", same, denied),
            (AuthKind::Session, "admin", "https://other.test", denied),
            (AuthKind::Session, "admin", "", denied),
            (AuthKind::Session, "admin", same, invalid),
            (AuthKind::Master, "admin", same, invalid),
        ] {
            let path = "/api/panel/terminal-slots/slot/login/cancel";
            let mut request = Request::builder()
                .method("POST")
                .uri(path)
                .header(header::HOST, "127.0.0.1:8787");
            if !origin.is_empty() {
                request = request.header(header::ORIGIN, origin);
            }
            // Even an authorized request stops before opening a worker connection.
            let req = request
                .body(Body::from(r#"{"attempt":"fixture-only-invalid"}"#))
                .unwrap();
            let meta = RequestMeta {
                method: "POST".to_owned(),
                raw_url: path.to_owned(),
                path: path.to_owned(),
                search: String::new(),
                headers: NodeHeaders::from_header_map(req.headers()),
                remote_addr: Some("127.0.0.1".to_owned()),
                encrypted: false,
            };
            let auth = AuthContext {
                kind,
                role: Some(role.to_owned()),
                ..AuthContext::master()
            };
            let res = panel(State(state.clone()), Extension(auth), Extension(meta), req)
                .await
                .unwrap_err();
            assert_eq!(res.status(), expected);
            assert_eq!(res.headers()[header::CACHE_CONTROL], "no-store");
            let raw = axum::body::to_bytes(res.into_body(), 4096).await.unwrap();
            assert!(!String::from_utf8_lossy(&raw).contains("fixture-only-invalid"));
        }
    }

    #[test]
    fn websocket_requires_a_unique_same_origin_loopback_host() {
        let allowed = |host: &str, origin: &str, duplicate: bool| {
            let mut h = HeaderMap::new();
            h.insert(header::HOST, HeaderValue::from_str(host).unwrap());
            h.insert(header::ORIGIN, HeaderValue::from_str(origin).unwrap());
            if duplicate {
                h.append(header::ORIGIN, HeaderValue::from_str(origin).unwrap());
            }
            let meta = RequestMeta {
                method: "GET".to_owned(),
                raw_url: String::new(),
                path: String::new(),
                search: String::new(),
                headers: NodeHeaders::from_header_map(&h),
                remote_addr: Some("127.0.0.1".to_owned()),
                encrypted: false,
            };
            local_origin(&h, &meta)
        };
        assert!(allowed("127.0.0.1:8787", "http://127.0.0.1:8787", false));
        assert!(!allowed("127.0.0.1:8787", "http://127.0.0.1:8788", false));
        assert!(!allowed("127.0.0.1:8787", "http://127.0.0.1:8787", true));
        assert!(!allowed("example.invalid", "http://example.invalid", false));
    }

    #[test]
    fn websocket_rebuilds_a_fixed_target() {
        let ticket = "a".repeat(43);
        let query = format!("cols=90&rows=25&ticket={ticket}");
        let path = "/api/panel/terminal-slots/slot2/ws";
        assert_eq!(
            terminal_target(path, &query).unwrap(),
            format!("/terminal/slot2?ticket={ticket}&cols=90&rows=25")
        );
        for id in ["slot", "slot4999", "slot5000", "slot9999"] {
            let path = format!("{ROOT}/{id}/ws");
            assert_eq!(terminal_id(&path), Some(id));
            assert_eq!(
                terminal_target(&path, &query).unwrap(),
                format!("/terminal/{id}?ticket={ticket}&cols=90&rows=25")
            );
        }
        for invalid in [
            format!("{query}&rows=1"),
            format!("{query}&extra=x"),
            query.replace("90", "501"),
            query.replace(&ticket, "invalid"),
        ] {
            assert!(terminal_target(path, &invalid).is_none());
        }
        for id in [
            "slot0",
            "slot01",
            "slot10000",
            "slot/extra",
            "other",
            "slot%2F",
        ] {
            assert!(terminal_target(&format!("{ROOT}/{id}/ws"), &query).is_none());
        }
    }

    #[tokio::test]
    async fn runtime_upgrade_preserves_the_first_buffered_terminal_frame() {
        let listener = tokio::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0))
            .await
            .unwrap();
        let port = listener.local_addr().unwrap().port();
        let key = "dGhlIHNhbXBsZSBub25jZQ==";
        let expected = HeaderValue::from_static("s3pPLMBiTxaQ9kYGzzhZRbK+xOo=");
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let mut stream = BufReader::new(stream);
            let mut headers = String::new();
            while !headers.ends_with("\r\n\r\n") {
                assert!(stream.read_line(&mut headers).await.unwrap() > 0);
            }
            let headers = headers.to_ascii_lowercase();
            assert!(headers.starts_with("get /terminal/slot?ticket=test http/1.1\r\n"));
            assert!(headers.contains(&format!("\r\nhost: 127.0.0.1:{port}\r\n")));
            assert!(headers.contains(&format!("\r\norigin: http://127.0.0.1:{port}\r\n")));
            assert!(!headers.contains("authorization:") && !headers.contains("cookie:"));
            stream.get_mut().write_all(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: WebSocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n\r\n\x82\x02ok").await.unwrap();
        });
        let upgraded = timeout(
            HANDSHAKE,
            connect_runtime(port, "/terminal/slot?ticket=test", key, &expected),
        )
        .await
        .unwrap()
        .unwrap();
        let mut io = TokioIo::new(upgraded);
        let mut frame = [0; 4];
        timeout(HANDSHAKE, io.read_exact(&mut frame))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(&frame, b"\x82\x02ok");
        server.await.unwrap();
    }
}
