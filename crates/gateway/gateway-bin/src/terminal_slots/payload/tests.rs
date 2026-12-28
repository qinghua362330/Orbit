use super::*;
use axum::{
    body::{Body, to_bytes},
    extract::ConnectInfo,
};
use http::Request;
use serde_json::json;
use std::net::SocketAddr;

fn key() -> ApiKeyAuthRecord {
    ApiKeyAuthRecord {
        id: "key_terminal_slot5012".into(),
        status: "active".into(),
        tier_policy: Some(json!({"access_mode":"scoped","platforms":[]})),
        ..Default::default()
    }
}

fn post(path: &str) -> Parts {
    Request::post(path)
        .header(header::HOST, "127.0.0.1:8787")
        .extension(ConnectInfo("127.0.0.1:4142".parse::<SocketAddr>().unwrap()))
        .extension(key())
        .body(Body::empty())
        .unwrap()
        .into_parts()
        .0
}

#[test]
fn aliases_preserve_the_canonical_receipt_path_and_never_authorize_other_routes() {
    for leaf in [
        "messages",
        "chat/completions",
        "responses",
        "messages/count_tokens",
        "responses/input_tokens",
    ] {
        let alias = format!("/{leaf}");
        let full = format!("/v1/{leaf}");
        let kind = endpoint(&Method::POST, &full).unwrap();
        assert_eq!(endpoint(&Method::POST, &alias), Some(kind.clone()));
        for path in [alias, full.clone()] {
            let p = post(&path);
            assert!(super::super::authorized_resource(
                &key(),
                &p.headers,
                &p.uri
            ));
            assert_eq!(
                canonical_inference(&Method::POST, &path),
                (!kind.is_count_tokens()).then_some(full.as_str())
            );
            assert!(!super::super::aux_path(&Method::POST, &path));
            assert!(endpoint(&Method::GET, &path).is_none());
            assert!(endpoint(&Method::DELETE, &path).is_none());
        }
    }
    for path in [
        "/v1/messages/",
        "/inputs",
        "/v1/responses/compact",
        "/v1/google-ai-plan/v1/messages",
        "/v1/files",
        "/v1/messages%2Fcount_tokens",
        "/messages/count_tokens/admin",
    ] {
        let p = post(path);
        assert!(endpoint(&Method::POST, path).is_none());
        assert!(!super::super::authorized_resource(
            &key(),
            &p.headers,
            &p.uri
        ));
    }
}

#[test]
fn legacy_text_routes_reserve_both_sizes_and_preserve_scope() {
    static BUDGET: Semaphore = Semaphore::const_new(4096);
    let proto = WireProtocol::OpenAiChat;
    for route in ["/v1/completions", "/completions"] {
        let mut p = post(route);
        assert_eq!(
            canonical_inference(&Method::POST, route),
            Some("/v1/chat/completions")
        );
        assert_eq!(endpoint(&Method::GET, route), None);
        assert!(super::super::authorized_resource(
            &key(),
            &p.headers,
            &p.uri
        ));
        let body = Bytes::from_static(br#"{"prompt":["one","two"],"suffix":"!","stream":true}"#);
        p.headers
            .insert(header::CONTENT_LENGTH, HeaderValue::from(body.len()));
        reserve_in(&BUDGET, &p, 256, proto)
            .unwrap()
            .retain(&mut p, body.len());
        let chat = legacy::chat_input(&mut p, body).unwrap();
        assert_eq!(BUDGET.available_permits(), 4096 - chat.len());
        assert_eq!(p.headers[header::CONTENT_LENGTH], chat.len().to_string());
        let value: Value = serde_json::from_slice(&chat).unwrap();
        assert_eq!(
            value,
            json!({"messages":[{"role":"user","content":"one\ntwo!"}],"stream":true})
        );
        assert_eq!(p.uri.path(), route);
        drop(p);
        assert_eq!(BUDGET.available_permits(), 4096);
    }
    let body = Bytes::from_static(br#"{"prompt":"hi"}"#);
    let mut p = post("/completions");
    reserve_in(&BUDGET, &p, body.len(), proto)
        .unwrap()
        .retain(&mut p, body.len());
    assert_eq!(legacy::chat_input(&mut p, body).unwrap_err().status(), 413);
    for packet in [
        r#"{}"#,
        r#"{"prompt":null}"#,
        r#"{"prompt":[]}"#,
        r#"{"prompt":"a","prompt":"b"}"#,
        r#"{"prompt":"a","tools":[{}]}"#,
        r#"{"prompt":"a","functions":[{}]}"#,
    ] {
        assert_eq!(
            legacy::chat_input(&mut p, Bytes::from_static(packet.as_bytes()))
                .unwrap_err()
                .status(),
            400
        );
    }
}

#[tokio::test]
async fn legacy_incomplete_body_never_turns_into_a_synthetic_success() {
    use crate::cp_routes::inference_extra::completions_response;
    for raw in [
        "not-json",
        "{}",
        r#"{"choices":[]}"#,
        r#"{"error":{"message":"private"}}"#,
    ] {
        let res = Response::builder()
            .header("x-request-id", "req_synthetic")
            .body(Body::from(raw))
            .unwrap();
        let output = completions_response(res, "sonnet".into(), true).await;
        assert_eq!(output.status(), 502);
        assert_eq!(output.headers()["x-request-id"], "req_synthetic");
        assert_eq!(output.headers()["x-should-retry"], "false");
        assert!(
            !String::from_utf8_lossy(&to_bytes(output.into_body(), 4096).await.unwrap())
                .contains("private")
        );
    }
}

#[test]
fn counting_never_accepts_external_labels() {
    static TEST: Semaphore = Semaphore::const_new(4096);
    for path in ["/messages/count_tokens", "/v1/responses/input_tokens"] {
        let mut p = post(path);
        p.headers
            .insert("x-session-id", HeaderValue::from_static("conv-1"));
        let result = reserve_in(&TEST, &p, 4096, WireProtocol::Anthropic);
        assert_eq!(result.err().unwrap().status(), 400);
        assert_eq!(TEST.available_permits(), 4096);
    }
}

#[test]
fn upload_cap_is_terminal_only_and_respects_lower_configuration() {
    let proto = WireProtocol::Anthropic;
    let mut p = post("/v1/messages");
    p.headers
        .insert(header::CONTENT_LENGTH, HeaderValue::from_static("33554433"));
    let resp = reserve(&p, 2 * MAX_UPLOAD, proto).err().unwrap();
    assert_eq!(resp.status(), 413);
    p.headers
        .insert(header::CONTENT_LENGTH, HeaderValue::from_static("65536"));
    assert_eq!(reserve(&p, 65535, proto).err().unwrap().status(), 413);
    assert_eq!(reserve(&p, MAX_UPLOAD, proto).unwrap().limit, 65536);
    p.headers
        .insert(header::CONTENT_ENCODING, HeaderValue::from_static("gzip"));
    assert_eq!(
        reserve(&p, MAX_UPLOAD * 2, proto).unwrap().limit,
        MAX_UPLOAD
    );
    p.headers.remove(header::CONTENT_LENGTH);
    assert_eq!(
        reserve(&p, MAX_UPLOAD * 2, proto).unwrap().limit,
        MAX_UPLOAD
    );
    p.headers
        .insert("x-forwarded-host", HeaderValue::from_static("localhost"));
    assert_eq!(reserve(&p, MAX_UPLOAD, proto).err().unwrap().status(), 403);
    p.extensions.remove::<ApiKeyAuthRecord>();
    let pass = reserve(&p, MAX_UPLOAD * 2, proto).unwrap();
    assert_eq!(pass.limit, MAX_UPLOAD * 2);
    assert!(pass.permit.is_none());
}

#[test]
fn reservations_shrink_to_actual_body_and_follow_cancellation() {
    static TEST: Semaphore = Semaphore::const_new(2048);
    let mut p = post("/v1/messages");
    let r = reserve_in(&TEST, &p, 2048, WireProtocol::Anthropic).unwrap();
    assert_eq!(TEST.available_permits(), 0);
    let full = reserve_in(&TEST, &p, 2048, WireProtocol::Anthropic)
        .err()
        .unwrap();
    assert_eq!(full.status(), 429);
    assert_eq!(full.headers()[header::RETRY_AFTER], "1");
    r.retain(&mut p, 215);
    assert_eq!(TEST.available_permits(), 2048 - 215);
    let second = reserve_in(&TEST, &p, 2048 - 215, WireProtocol::Anthropic).unwrap();
    assert_eq!(TEST.available_permits(), 0);
    drop(second);
    drop(p);
    assert_eq!(TEST.available_permits(), 2048);
}

fn count_policy(kind: InboundEndpointKind, raw: Value) -> client_admission::Policy {
    client_admission::Policy::new(
        Arc::new(gateway_risk::NoopPreDispatchGate),
        Arc::new(gateway_store::RoutingSnapshot {
            raw,
            ..Default::default()
        }),
        "count-test".into(),
        kind,
    )
}

async fn counted(path: &str, body: Value, key: ApiKeyAuthRecord, routing: Value) -> Response {
    let kind = endpoint(&Method::POST, path).unwrap();
    count(
        key,
        post(path),
        serde_json::to_vec(&body).unwrap().into(),
        count_policy(kind, routing),
    )
    .await
}

async fn parse_count(path: &str, body: Value) -> Value {
    let r = counted(path, body, key(), json!({})).await;
    assert_eq!(r.status(), 200);
    assert_eq!(r.headers()["x-token-count-mode"], "local");
    assert_eq!(r.headers()[header::CACHE_CONTROL], "no-store");
    serde_json::from_slice(&to_bytes(r.into_body(), 2048).await.unwrap()).unwrap()
}

#[tokio::test]
async fn local_counts_use_upstream_cjk_estimator_and_wire_shapes() {
    let messages = json!({"model":"sonnet","messages":[{"role":"user","content":"你好"}]});
    let expected = json!({"input_tokens":10});
    for path in ["/v1/messages/count_tokens", "/messages/count_tokens"] {
        assert_eq!(parse_count(path, messages.clone()).await, expected);
    }
    for path in ["/v1/responses/input_tokens", "/responses/input_tokens"] {
        assert_eq!(
            parse_count(path, json!({"model":"sonnet","input":"你好"})).await,
            json!({"input_tokens":10,"object":"response.input_tokens"})
        );
    }
    let with_tools = json!({"model":"sonnet","messages":[{"role":"user","content":"你好"}],
        "tools":[{"name":"check","input_schema":{"type":"object","properties":{}}}]});
    assert!(
        parse_count("/v1/messages/count_tokens", with_tools).await["input_tokens"]
            .as_u64()
            .unwrap()
            > 10
    );
}

#[tokio::test]
async fn counts_fail_closed_for_unavailable_context_disabled_models_or_nonlocal_calls() {
    let path = "/v1/responses/input_tokens";
    let disallowed = ApiKeyAuthRecord {
        allowed_models: vec!["haiku".into()],
        ..key()
    };
    let data = json!({"model":"sonnet","input":"ok"});
    assert_eq!(
        counted(path, data.clone(), disallowed, json!({}))
            .await
            .status(),
        403
    );
    assert_eq!(
        counted(
            path,
            data,
            key(),
            json!({"compatibility":{"count_tokens":false}})
        )
        .await
        .status(),
        404
    );
    assert_eq!(
        counted(
            path,
            json!({"input":"ok","previous_response_id":"resp_missing"}),
            key(),
            json!({})
        )
        .await
        .status(),
        400
    );
    assert_eq!(
        counted(path, json!({"model":"sonnet"}), key(), json!({}))
            .await
            .status(),
        400
    );
    let mut p = post(path);
    p.headers
        .insert("x-real-ip", HeaderValue::from_static("192.0.2.2"));
    assert_eq!(
        count(
            key(),
            p,
            Bytes::new(),
            count_policy(InboundEndpointKind::OpenAiResponsesInputTokens, json!({}))
        )
        .await
        .status(),
        403
    );
}
