//! A real TCP upgrade through the router and the in-memory TestAuth above.
//! The fake store panics on model dispatch or billing.
use super::*;
use crate::proxy::{GatewayHttpState, build_gateway_router};
use serde_json::{Value, json};
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, TcpStream};

#[path = "guest.rs"]
mod guest;

async fn handshake(addr: SocketAddr, path: &str, extra: &str, expected: u16) -> TcpStream {
    let mut stream = TcpStream::connect(addr).await.unwrap();
    let head = format!(
        "GET {path} HTTP/1.1\r\nHost: {addr}\r\nAuthorization: Bearer local-test-token\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n{extra}\r\n"
    );
    stream.write_all(head.as_bytes()).await.unwrap();
    let mut lines = BufReader::new(&mut stream).lines();
    let status = lines.next_line().await.unwrap().unwrap();
    assert!(
        status.starts_with(&format!("HTTP/1.1 {expected} ")),
        "{status}"
    );
    while !lines.next_line().await.unwrap().unwrap().is_empty() {}
    stream
}

async fn write(stream: &mut TcpStream, data: Value) {
    let data = serde_json::to_vec(&data).unwrap();
    assert!(data.len() < 126);
    let mask: [u8; 4] = [0x17, 0x29, 0x43, 0x9c];
    let mut out = vec![0x81, 0x80 | data.len() as u8];
    out.extend(mask);
    out.extend(data.into_iter().enumerate().map(|(i, b)| b ^ mask[i % 4]));
    stream.write_all(&out).await.unwrap();
}

async fn read(stream: &mut TcpStream) -> Value {
    let opcode = stream.read_u8().await.unwrap();
    assert_eq!(opcode, 0x81);
    let len = match stream.read_u8().await.unwrap() {
        126 => usize::from(stream.read_u16().await.unwrap()),
        n if n < 126 => usize::from(n),
        n => panic!("Unexpected masked or oversized server frame {n}"),
    };
    let mut data = vec![0; len];
    stream.read_exact(&mut data).await.unwrap();
    serde_json::from_slice(&data).unwrap()
}

#[tokio::test]
async fn terminal_ws_loopback_uses_real_upgrade_no_worker_and_revocation_on_each_turn() {
    tokio::time::timeout(Duration::from_secs(10), exercise())
        .await
        .expect("WS test timed out");
}

async fn exercise() {
    let auth = Arc::new(TestAuth::default());
    let key = ApiKeyAuthRecord {
        id: "key_terminal_slot9901".into(),
        owner_id: Some("synthetic-owner".into()),
        status: "active".into(),
        tier_policy: Some(json!({"access_mode":"scoped","platforms":[]})),
        max_concurrency: Some(1),
        rpm: 20,
        ..Default::default()
    };
    *auth.credential.lock().unwrap() = Some(key.clone());
    let state = GatewayHttpState::new(
        Arc::new(HandoverCoordinator::new(GatewayRole::Leader, None)),
        Some(gateway(auth.clone())),
    );
    let app = build_gateway_router(state);
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        axum::serve(
            listener,
            app.into_make_service_with_connect_info::<SocketAddr>(),
        )
        .await
        .unwrap();
    });
    for extra in [
        "Origin: https://invalid.example\r\n",
        "X-Forwarded-For: 192.0.2.1\r\n",
        "X-Vm2api-Pool: other\r\n",
    ] {
        drop(handshake(addr, "/v1/responses", extra, 403).await);
    }
    drop(handshake(addr, "/v1/messages", "", 403).await);
    assert_eq!(auth.rpm.load(Ordering::SeqCst), 0);
    for path in ["/v1/responses", "/responses"] {
        *auth.credential.lock().unwrap() = Some(key.clone());
        let mut ws = handshake(addr, path, "", 101).await;
        write(&mut ws, json!({"type":"ping"})).await;
        assert_eq!(read(&mut ws).await["type"], "pong");
        write(&mut ws, json!({"type":"response.create","stream":false})).await;
        assert_eq!(
            read(&mut ws).await["error"]["code"],
            "websocket_stream_false"
        );
        let n = auth.rpm.load(Ordering::SeqCst);
        write(
            &mut ws,
            json!({"type":"response.create","model":"sonnet","generate":false,"input":"warm"}),
        )
        .await;
        for ty in [
            "response.created",
            "response.in_progress",
            "response.completed",
        ] {
            let frame = read(&mut ws).await;
            assert_eq!(frame["type"], ty, "{frame}");
            assert!(
                frame["response"]["id"]
                    .as_str()
                    .unwrap()
                    .starts_with("resp_warmup_")
            );
        }
        assert_eq!(auth.rpm.load(Ordering::SeqCst), n + 1);
        let disabled = ApiKeyAuthRecord {
            status: "disabled".into(),
            ..key.clone()
        };
        let moved = ApiKeyAuthRecord {
            owner_id: Some("new-owner".into()),
            ..key.clone()
        };
        let ordinary = ApiKeyAuthRecord {
            id: "ordinary".into(),
            ..key.clone()
        };
        let blocked = ApiKeyAuthRecord {
            quota_requests: 1,
            quota_requests_used: 1,
            ..key.clone()
        };
        for (fresh, status) in [
            (Some(disabled), 403),
            (Some(blocked), 429),
            (Some(moved), 401),
            (Some(ordinary), 401),
            (None, 401),
        ] {
            *auth.credential.lock().unwrap() = fresh;
            write(
                &mut ws,
                json!({"type":"response.create","input":"never dispatch"}),
            )
            .await;
            let frame = read(&mut ws).await;
            assert_eq!(frame["type"], "error", "{frame}");
            assert_eq!(frame["status"], status, "{frame}");
        }
        assert_eq!(auth.rpm.load(Ordering::SeqCst), n + 1);
    }
    server.abort();
}

#[tokio::test]
async fn terminal_ws_mixed_credentials_cannot_rebind_the_slot_to_a_panel_cookie() {
    use crate::proxy::{KeyOperation, image_key::check_credentials};
    use tower::ServiceExt;

    struct SyntheticAuth;

    #[async_trait::async_trait]
    impl AuthStore for SyntheticAuth {
        async fn authenticate_api_key(
            &self,
            token: &str,
        ) -> Result<Option<ApiKeyAuthRecord>, StoreError> {
            let id = match token {
                "fixture-terminal" => "key_terminal_slot9940",
                "fixture-ordinary" => "ordinary",
                "fixture-panel" => "panel",
                _ => return Ok(None),
            };
            Ok(Some(ApiKeyAuthRecord {
                id: id.into(),
                status: "active".into(),
                ..Default::default()
            }))
        }

        async fn acquire_concurrency(
            &self,
            _: &str,
            _: u32,
        ) -> Result<ConcurrencyPermit, StoreError> {
            panic!("ambiguous credentials must be rejected before dispatch")
        }

        async fn record_billing_delta(&self, _: BillingDelta) -> Result<(), StoreError> {
            panic!("ambiguous credentials must never be billed")
        }
    }

    let state = GatewayHttpState::new(
        Arc::new(HandoverCoordinator::new(GatewayRole::Leader, None)),
        Some(gateway(Arc::new(SyntheticAuth))),
    );
    let app = build_gateway_router(state.clone());
    for (uri, method) in [
        ("/v1/messages", "POST"),
        ("/v1/models", "GET"),
        ("/v1/completions", "POST"),
        ("/completions", "POST"),
        ("/v1/me/quota", "GET"),
        ("/v1/me/usage", "GET"),
        ("/v1/usage?platform=claude", "GET"),
        ("/v1/responses", "GET"),
        ("/responses", "GET"),
    ] {
        for (header, value) in [
            ("authorization", "Bearer fixture-terminal"),
            ("x-api-key", "fixture-terminal"),
        ] {
            let req = http::Request::builder()
                .method(method)
                .uri(uri)
                .header(header, value)
                .header("cookie", "kin_panel_token=fixture-panel")
                .body(Body::empty())
                .unwrap();
            let res = app.clone().oneshot(req).await.unwrap();
            assert_eq!(res.status(), 400);
            let body = axum::body::to_bytes(res.into_body(), 1024).await.unwrap();
            assert_eq!(
                serde_json::from_slice::<Value>(&body).unwrap(),
                json!({"error":{"code":"conflicting_credentials","message":"Supply exactly one credential"}})
            );
        }
    }
    let uri = http::Uri::from_static("/v1/responses");
    for (token, other, expected) in [
        ("fixture-terminal", None, Some("key_terminal_slot9940")),
        (
            "fixture-terminal",
            Some(("authorization", "Bearer fixture-terminal")),
            Some("key_terminal_slot9940"),
        ),
        (
            "fixture-ordinary",
            Some(("cookie", "kin_panel_token=fixture-panel")),
            Some("panel"),
        ),
        (
            "fixture-terminal",
            Some(("cookie", "kin_panel_token=invalid")),
            None,
        ),
        ("invalid", Some(("cookie", "kin_panel_token=invalid")), None),
    ] {
        let mut headers = http::HeaderMap::new();
        headers.insert("x-api-key", token.parse().unwrap());
        if let Some((name, value)) = other {
            headers.insert(name, value.parse().unwrap());
        }
        let selected = check_credentials(&state, &headers, &uri, KeyOperation::Other, None)
            .await
            .unwrap();
        assert_eq!(selected.as_ref().map(|key| key.id.as_str()), expected);
    }
}
