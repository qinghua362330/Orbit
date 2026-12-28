use super::*;
use crate::terminal_slots::payload::reserve_in;
use WireProtocol::{Anthropic, OpenAiChat, OpenAiResponses};
use axum::{body::to_bytes, extract::ConnectInfo};
use gateway_store::ApiKeyAuthRecord;
use http::{Request, header};
use serde_json::json;
use std::{future::ready, net::SocketAddr, time::Duration};
use tokio::sync::Semaphore;

const URL: &str = "https://example.invalid/diagram.png";
const PNG: &str =
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";

fn admission(body: &Bytes, limit: usize, budget: &'static Semaphore) -> Parts {
    let mut parts = Request::post("/v1/messages")
        .header(header::HOST, "127.0.0.1:8787")
        .header(header::CONTENT_LENGTH, body.len())
        .extension(ConnectInfo("127.0.0.1:1234".parse::<SocketAddr>().unwrap()))
        .extension(ApiKeyAuthRecord {
            id: "key_terminal_slot5012".into(),
            status: "active".into(),
            ..Default::default()
        })
        .body(())
        .unwrap()
        .into_parts()
        .0;
    let reservation = reserve_in(budget, &parts, limit, Anthropic).unwrap();
    assert_eq!(reservation.limit, body.len());
    reservation.retain(&mut parts, body.len());
    parts
}

fn deadline() -> Instant {
    Instant::now() + Duration::from_secs(30)
}

fn messages(url: &str) -> Bytes {
    json!({"messages":[{"role":"user","content":[
        {"type":"image","source":{"type":"url","url":url}}
    ]}]})
    .to_string()
    .into()
}

#[tokio::test]
async fn preserves_original_bytes_and_deduplicates_only_within_one_request() {
    static BUDGET: Semaphore = Semaphore::const_new(8192);
    let raw = r#"{
      "messages":[
        {"role":"assistant","content":[{"type":"tool_use","input":{"url":"https://never.invalid/"}}]},
        {"role":"user","content":[
          {"type":"tool_result","content":[{"type":"image","source":{"type":"url","url":"https://example.invalid/diagram.png"}}]},
          {"type":"image","source":{"url":"https:\/\/example.invalid\/diagram.png","type":"url"},"cache_control":{"type":"ephemeral"}}
        ]}
      ], "raw_number":987654321987654321987654321987654321, "other": 3.1000e-9
    }"#;
    let body = Bytes::from_static(raw.as_bytes());
    for _ in 0..2 {
        let mut parts = admission(&body, 4096, &BUDGET);
        let mut calls = 0;
        let out = inline(
            &mut parts,
            body.clone(),
            Anthropic,
            true,
            deadline(),
            |url, opts| {
                calls += 1;
                assert_eq!(url, URL);
                assert!(opts.block_private_ips);
                assert_eq!(
                    opts.max_redirects,
                    RemoteImageMaterializeOptions::default().max_redirects
                );
                assert_eq!(opts.fetch_timeout, DEFAULT_REMOTE_IMAGE_TIMEOUT);
                assert!(opts.max_bytes <= 4096);
                ready(Ok(("image/png", PNG.into())))
            },
        )
        .await
        .unwrap();
        let block = format!(r#"{{"type":"base64","media_type":"image/png","data":"{PNG}"}}"#);
        let expected = raw
            .replace(
                r#"{"type":"url","url":"https://example.invalid/diagram.png"}"#,
                &block,
            )
            .replace(
                r#"{"url":"https:\/\/example.invalid\/diagram.png","type":"url"}"#,
                &block,
            );
        assert_eq!(out.as_ref(), expected.as_bytes());
        assert_eq!(calls, 1);
        assert_eq!(BUDGET.available_permits(), 8192 - body.len() - out.len());
        drop(parts);
        assert_eq!(BUDGET.available_permits(), 8192);
    }
}

#[tokio::test]
async fn chat_and_responses_handle_objects_strings_flat_items_and_tool_results() {
    static BUDGET: Semaphore = Semaphore::const_new(8192);
    let block = json!({"type":"image_url","image_url":{"url":URL,"detail":"high"}});
    let flat = json!({"type":"input_image","image_url":URL});
    let fixtures = [
        (
            OpenAiChat,
            json!({"messages":[
                {"role":"user","content":[block]},
                {"role":"tool","content":[flat]}
            ]}),
            "/messages/0/content/0/image_url/url",
            "/messages/1/content/0/image_url",
        ),
        (
            OpenAiResponses,
            json!({"input":[flat,{"type":"function_call_output","output":[block]}]}),
            "/input/0/image_url",
            "/input/1/output/0/image_url/url",
        ),
        (
            OpenAiResponses,
            json!({"input":[
                {"type":"message","role":"user","content":[block, flat]}
            ]}),
            "/input/0/content/0/image_url/url",
            "/input/0/content/1/image_url",
        ),
    ];
    for (proto, mut expected, first, second) in fixtures {
        let input = Bytes::from(expected.to_string());
        let mut parts = admission(&input, 4096, &BUDGET);
        let out = inline(&mut parts, input, proto, true, deadline(), |url, _| {
            assert_eq!(url, URL);
            ready(Ok(("image/png", PNG.into())))
        })
        .await
        .unwrap();
        for path in [first, second] {
            *expected.pointer_mut(path).unwrap() =
                Value::String(format!("data:image/png;base64,{PNG}"));
        }
        assert_eq!(serde_json::from_slice::<Value>(&out).unwrap(), expected);
    }
}

#[tokio::test]
async fn unchanged_inputs_never_trigger_network_or_reencode() {
    let mut parts = Request::post("/messages").body(()).unwrap().into_parts().0;
    let remote = json!({"type":"image","source":{"type":"url","url":URL}});
    for (proto, value) in [
        (
            Anthropic,
            json!({"messages":[{"role":"user","content":"hello"}]}),
        ),
        (
            Anthropic,
            json!({"messages":[
            {"role":"assistant","content":[remote, {"type":"tool_use","input":remote}]},
            {"role":"user","content":[
                {"type":"text","text":URL},
                {"type":"image","source":{"type":"url","url":format!("data:image/png;base64,{PNG}")}},
                {"type":"document","source":{"type":"url","url":URL}},
                {"type":"document","source":{"type":"file","file_id":"file-example"}}
            ]}
        ],"system":[remote],"tools":[{"name":"check","input_schema":remote}]}),
        ),
        (
            OpenAiChat,
            json!({"messages":[{"role":"user","content":[
                {"type":"image_url","image_url":{"url":format!("data:image/png;base64,{PNG}")}},
                {"type":"image_url","image_url":"file:///tmp/not-an-image"}
            ]}]}),
        ),
        (
            OpenAiResponses,
            json!({"input":[
                {"type":"input_file","file_url":URL},
                {"type":"function_call","arguments":{"type":"input_image","image_url":URL}}
            ]}),
        ),
    ] {
        let orig = Bytes::from(value.to_string());
        let out = inline(
            &mut parts,
            orig.clone(),
            proto,
            true,
            deadline(),
            |_, _| async { panic!("not a remote image") },
        )
        .await
        .unwrap();
        assert_eq!(orig.as_ptr(), out.as_ptr());
    }
}

#[tokio::test]
async fn routing_toggle_and_ssrf_guard_apply_before_any_network_access() {
    static BUDGET: Semaphore = Semaphore::const_new(8192);
    let body = messages("http://127.0.0.1/private.png?signature=sensitive-value");
    let mut parts = admission(&body, 4096, &BUDGET);
    for (routing, code) in [
        (
            json!({"compatibility":{"materialize_remote_images":false}}),
            "remote_images_disabled",
        ),
        (json!({}), "invalid_remote_image"),
    ] {
        let resp = materialize_images(
            &mut parts,
            body.clone(),
            "/v1/messages",
            &routing,
            deadline(),
        )
        .await
        .unwrap_err();
        assert_eq!(resp.status(), 400);
        let bytes = to_bytes(resp.into_body(), 4096).await.unwrap();
        let error = std::str::from_utf8(&bytes).unwrap();
        assert!(!error.contains("sensitive-value") && !error.contains("127.0.0.1"));
        assert!(error.contains(code), "{error}");
        assert_eq!(BUDGET.available_permits(), 8192 - body.len());
    }
}

#[tokio::test]
async fn reject_oversize_busy_and_timeout_without_leaking_reservations() {
    static BUDGET: Semaphore = Semaphore::const_new(8192);
    let body = messages(URL);
    let mut parts = admission(&body, 256, &BUDGET);
    let too_big = inline(
        &mut parts,
        body.clone(),
        Anthropic,
        true,
        deadline(),
        |_, _| ready(Ok(("image/png", "A".repeat(256)))),
    )
    .await
    .unwrap_err();
    assert_eq!(too_big.status(), 413);
    let timeout = inline(
        &mut parts,
        body.clone(),
        Anthropic,
        true,
        deadline(),
        |_, _| ready(Err(GatewayError::UpstreamTimeout(URL.into()))),
    )
    .await
    .unwrap_err();
    assert_eq!(timeout.status(), 504);
    let budget = BUDGET.try_acquire_many((8192 - body.len()) as u32).unwrap();
    let busy = inline(
        &mut parts,
        body.clone(),
        Anthropic,
        true,
        deadline(),
        |_, _| async { panic!("budget must be reserved before fetching") },
    )
    .await
    .unwrap_err();
    assert_eq!(busy.status(), 429);
    assert_eq!(busy.headers()[header::RETRY_AFTER], "1");
    drop(budget);
    drop(parts);
    assert_eq!(BUDGET.available_permits(), 8192);
}

#[tokio::test(start_paused = true)]
async fn timeouts_cancel_pending_fetch_and_release_the_expansion_budget() {
    static BUDGET: Semaphore = Semaphore::const_new(8192);
    let body = messages(URL);
    let mut parts = admission(&body, 4096, &BUDGET);
    let elapsed = inline(
        &mut parts,
        body.clone(),
        Anthropic,
        true,
        Instant::now() + Duration::from_secs(2),
        |_, opts| {
            assert!(opts.fetch_timeout <= Duration::from_secs(2));
            std::future::pending()
        },
    )
    .await
    .unwrap_err();
    assert_eq!(elapsed.status(), 504);
    assert_eq!(BUDGET.available_permits(), 8192 - body.len());
}

#[test]
fn media_hints_and_embedded_content_only_target_the_image() {
    let nested = json!({"url":URL, "media_type":"image/png","filename":"photo.png"});
    let data = json!({"messages":[{"role":"user","content":[
        {"type":"image","source":{"type":"url","url":URL,"headers":{"ignored":false}}},
        {"type":"document","source":{"type":"content","content":[
            {"type":"text","text":URL},
            {"type":"image","source":nested}
        ]}}
    ]}]})
    .to_string();
    let selected = targets(&data, Anthropic).unwrap();
    assert_eq!(selected.len(), 1);
    assert_eq!(selected[0].url, URL);
    assert_eq!(&data[selected[0].range.clone()], nested.to_string());
}

#[test]
fn escaped_keys_still_find_images_and_too_many_are_rejected_before_fetching() {
    let raw = r#"{"input":[{"type":"input_image","image_\u0075rl":"https://example.invalid/diagram.png"}]}"#;
    let result = targets(raw, OpenAiResponses).unwrap();
    assert_eq!(result.len(), 1);
    assert_eq!(result[0].url, URL);
    let image = json!({"type":"input_image","image_url":URL});
    let data = json!({"input":vec![image; MAX_IMAGES + 1]});
    assert!(targets(&data.to_string(), OpenAiResponses).is_err());
}
