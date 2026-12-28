use super::*;

fn slot_key(name: &str) -> ApiKeyAuthRecord {
    ApiKeyAuthRecord {
        id: name.into(),
        owner_id: Some("owner".into()),
        status: "active".into(),
        tier_policy: Some(json!({"access_mode":"scoped","platforms":[]})),
        ..Default::default()
    }
}

fn decode_single(
    frame: &[u8],
    headers: &HeaderMap,
    last: Option<&Continuation>,
    limit: usize,
) -> Result<Turn, Value> {
    Turn::decode(frame, headers, |_| Ok(last), limit)
}

fn in_chains(chains: &Chains, body: Value) -> Result<Turn, Value> {
    Turn::decode(
        &serde_json::to_vec(&body).unwrap(),
        &HeaderMap::new(),
        |id| chains.lookup(id),
        MAX_FRAME,
    )
}

fn decoded(body: Value, last: Option<&Continuation>) -> Turn {
    decode_single(
        &serde_json::to_vec(&body).unwrap(),
        &HeaderMap::new(),
        last,
        MAX_FRAME,
    )
    .unwrap()
}

fn payload(turn: &Turn) -> Value {
    serde_json::from_slice(&turn.payload).unwrap()
}

#[test]
fn a_socket_cannot_move_to_another_key_owner_or_key_class() {
    let key = slot_key("key_terminal_slot301");
    assert!(same_key(&key, &key));
    for id in ["ordinary", "key_terminal_slot302", "key_terminal_broken"] {
        assert!(!same_key(&key, &slot_key(id)));
        assert!(!same_key(&slot_key(id), &key));
    }
    let mut edited = key.clone();
    edited.owner_id = Some("other".into());
    assert!(!same_key(&key, &edited));
    let mut edited = key.clone();
    edited.key_hash = "rotated".into();
    assert!(!same_key(&key, &edited));
    let mut edited = key.clone();
    edited.key_mode = gateway_store::KeyMode::ImageOnly;
    assert!(!same_key(&key, &edited));
    let mut edited = key.clone();
    edited.max_concurrency = Some(2);
    assert!(same_key(&key, &edited));
}

#[test]
fn synthetic_post_preserves_authority_but_uses_a_fresh_length_and_no_upgrade_headers() {
    let sid = "04c035b9-cb87-4d04-9458-ef87603a9a84";
    let key = slot_key("key_terminal_slot301");
    let mut headers = HeaderMap::new();
    for (k, v) in [
        ("host", "127.0.0.1:8787"),
        ("origin", "http://127.0.0.1:8787"),
        ("connection", "Upgrade"),
        ("upgrade", "websocket"),
        ("content-length", "0"),
        ("x-request-id", "old-id"),
        ("sec-websocket-key", "not-a-secret"),
        ("x-session-id", sid),
        ("x-api-key", "offline-test-key"),
        ("content-encoding", "gzip"),
    ] {
        headers.insert(k, HeaderValue::from_str(v).unwrap());
    }
    let turn = decode_single(
        br#"{"type":"response.create","input":"hello"}"#,
        &headers,
        None,
        MAX_FRAME,
    )
    .unwrap();
    for path in ["/responses", "/v1/responses"] {
        let origin = Origin {
            peer: ConnectInfo("127.0.0.1:41234".parse().unwrap()),
            headers: headers.clone(),
            uri: path.parse().unwrap(),
            key: key.clone(),
        };
        let (mut p, _) = origin.post(key.clone(), &turn).into_parts();
        assert_eq!(p.method, Method::POST);
        assert_eq!(p.uri.path(), path);
        assert_eq!(p.headers["x-conversation-id"], sid);
        assert_eq!(p.headers["x-api-key"], "offline-test-key");
        assert_eq!(
            p.headers["content-length"]
                .to_str()
                .unwrap()
                .parse::<usize>()
                .unwrap(),
            turn.payload.len()
        );
        assert!(p.extensions.get::<ApiKeyAuthRecord>().is_some());
        assert!(crate::terminal_slots::local_client(&p));
        assert!(crate::terminal_slots::authorized_resource(
            &key, &p.headers, &p.uri
        ));
        for h in [
            "upgrade",
            "connection",
            "content-encoding",
            "x-request-id",
            "sec-websocket-key",
            "x-session-id",
        ] {
            assert!(!p.headers.contains_key(h));
        }
        p.headers.insert(
            header::ORIGIN,
            HeaderValue::from_static("https://invalid.example"),
        );
        assert!(!crate::terminal_slots::local_client(&p));
        p.headers.remove(header::ORIGIN);
        p.extensions.insert(ConnectInfo(
            "192.0.2.2:32123".parse::<SocketAddr>().unwrap(),
        ));
        assert!(!crate::terminal_slots::local_client(&p));
    }
}

#[test]
fn protocol_frames_are_streaming_and_never_convert_bad_warmup_to_paid_work() {
    for (frame, code) in [
        (json!({"type":"other"}), "invalid_value"),
        (
            json!({"type":"response.create","stream":false}),
            "websocket_stream_false",
        ),
        (
            json!({"type":"response.create","response":{"stream":false}}),
            "websocket_stream_false",
        ),
        (
            json!({"type":"response.create","generate":false,"store":true}),
            "invalid_generate",
        ),
        (
            json!({"type":"response.create","generate":"false"}),
            "invalid_generate",
        ),
        (
            json!({"type":"response.create","previous_response_id":{}}),
            "invalid_previous_response_id",
        ),
        (
            json!({"type":"response.create","generate":false,"previous_response_id":"resp_a"}),
            "unsupported_prewarm",
        ),
        (
            json!({"type":"response.create","conversation":{"id":"x"}}),
            "invalid_session",
        ),
        (
            json!({"type":"response.create","previous_response_id":"resp_warmup_foreign"}),
            "previous_response_not_found",
        ),
    ] {
        let e = decode_single(
            &serde_json::to_vec(&frame).unwrap(),
            &HeaderMap::new(),
            None,
            MAX_FRAME,
        )
        .err()
        .unwrap();
        assert_eq!(e["error"]["code"], code, "{e}");
    }
    let mut h = HeaderMap::new();
    h.append("x-session-id", HeaderValue::from_static("first"));
    h.append("x-session-id", HeaderValue::from_static("second"));
    let raw = br#"{"type":"response.create","input":"hello"}"#;
    assert!(decode_single(raw, &h, None, MAX_FRAME).is_err());
    assert_eq!(
        decode_single(raw, &HeaderMap::new(), None, 5)
            .err()
            .unwrap()["status"],
        413
    );
}

#[test]
fn native_tool_result_is_a_delta_not_reconstructed_history() {
    let mut first = decoded(
        json!({
            "type":"response.create","response":{
                "model":"claude-sonnet-5-6","max_output_tokens":512,"input":"private-turn",
                "tools":[{"type":"function","name":"read_example","parameters":{"type":"object"}}],
                "session_id":"external","instructions":"stay"
            }
        }),
        None,
    );
    assert_eq!(payload(&first)["stream"], true);
    assert!(payload(&first).get("session_id").is_none());
    first.next.id = "resp_first".into();
    assert!(!String::from_utf8_lossy(&first.next.defaults).contains("private-turn"));
    let result = json!([{"type":"function_call_output","call_id":"call_1","output":"ok"}]);
    for body in [
        json!({"type":"response.create","input":result}),
        json!({"type":"response.create","response":{"input":result},"previous_response_id":"resp_first"}),
    ] {
        let second = decoded(body, Some(&first.next));
        let data = payload(&second);
        assert_eq!(data["previous_response_id"], "resp_first");
        assert_eq!(data["input"], result);
        assert_eq!(data["model"], "claude-sonnet-5-6");
        assert_eq!(data["max_output_tokens"], 512);
        assert_eq!(data["tools"][0]["name"], "read_example");
        assert_eq!(second.next.label.as_ref().unwrap(), "external");
    }
    let data = payload(&decoded(
        json!({
            "type":"response.create","previous_response_id":"resp_other","input":"new"
        }),
        Some(&first.next),
    ));
    assert_eq!(data["previous_response_id"], "resp_other");
    assert!(data.get("tools").is_none());
    let changed =
        br#"{"type":"response.create","previous_response_id":"resp_first","session_id":"foreign"}"#;
    let err = decode_single(changed, &HeaderMap::new(), Some(&first.next), MAX_FRAME)
        .err()
        .unwrap();
    assert_eq!(err["error"]["code"], "previous_response_not_found");
}

#[test]
fn per_turn_metadata_changes_do_not_drop_a_waiting_tool() {
    let mut first = decoded(
        json!({
            "type":"response.create","input":"start","prompt_cache_key":"cache-one",
            "client_metadata":{"turn_id":"turn-1","thread_id":"project-a"}
        }),
        None,
    );
    first.next.id = "resp_waiting".into();
    let reply = decoded(
        json!({
            "type":"response.create","prompt_cache_key":"cache-two",
            "client_metadata":{"turn_id":"turn-2","thread_id":"project-a"},
            "input":[{"type":"function_call_output","call_id":"call_1","output":"ok"}]
        }),
        Some(&first.next),
    );
    assert_eq!(payload(&reply)["previous_response_id"], "resp_waiting");
    assert_eq!(reply.next.label.as_ref().unwrap(), "project-a");
}

#[test]
fn native_controls_must_agree_across_response_envelopes() {
    let raw = br#"{"type":"response.create","generate":false,"response":{"generate":true,"input":"charged?"}}"#;
    // Keep the pre-existing inner-value rule for ordinary vm2api keys.
    assert_eq!(
        super::super::ws_codec::decode_ws_response_create_frame(raw).unwrap()["generate"],
        true
    );
    for (field, outer, inner) in [
        ("generate", json!(false), json!(true)),
        ("store", json!(true), json!(false)),
        ("previous_response_id", json!(null), json!("resp_old")),
        ("session_id", json!("first"), json!("second")),
    ] {
        let frame = json!({"type":"response.create",(field):outer,"response":{(field):inner}});
        let err = decode_single(
            &serde_json::to_vec(&frame).unwrap(),
            &HeaderMap::new(),
            None,
            MAX_FRAME,
        )
        .err()
        .unwrap();
        assert_eq!(err["error"]["code"], "conflicting_response_fields");
    }
    let same = decoded(
        json!({"type":"response.create","generate":false,"response":{"generate":false,"input":"warm"}}),
        None,
    );
    assert!(same.next.warmup);
}

#[test]
fn replacing_a_thread_or_sending_full_history_does_not_replay_prior_turn() {
    let mut first = decoded(
        json!({"type":"response.create","session_id":"a","input":"a","instructions":"no leak"}),
        None,
    );
    first.next.id = "resp_first".into();
    for frame in [
        json!({"type":"response.create","input":"new","session_id":"b"}),
        json!({"type":"response.create","response":{"input":"new"},"session_id":"b"}),
        json!({"type":"response.create","input":"new","previous_response_id":null}),
        json!({"type":"response.create","response":{"input":"new"},"previous_response_id":null}),
        json!({"type":"response.create","input":[{"role":"assistant","content":"a"},{"role":"user","content":"b"}]}),
        json!({"type":"response.create","input":[{"type":"function_call","call_id":"a"},{"type":"function_call_output","call_id":"a"}]}),
        json!({"type":"response.create","input":[{"type":"compaction_summary"}]}),
    ] {
        let next = payload(&decoded(frame, Some(&first.next)));
        assert!(next.get("previous_response_id").is_none_or(Value::is_null));
        assert!(next.get("instructions").is_none());
    }
}

#[test]
fn independent_chains_only_move_by_explicit_handle_and_never_replay_spent_tools() {
    let mut chains = Chains::default();
    for (id, session, model) in [
        ("resp_a", "project-a", "sonnet"),
        ("resp_b", "project-b", "opus"),
    ] {
        let mut first = in_chains(
            &chains,
            json!({
                "type":"response.create","session_id":session,"input":"private-turn","model":model,
                "tools":[{"type":"function","name":session,"parameters":{"type":"object"}}]
            }),
        )
        .unwrap();
        assert!(first.consumed.is_none());
        first.next.id = id.into();
        chains.finish(first.consumed, Some(first.next));
    }
    let request = json!({"type":"response.create","previous_response_id":"resp_a",
        "input":[{"type":"function_call_output","call_id":"call_1","output":"OK"}]});
    let mut wrong_label = request.clone();
    wrong_label["session_id"] = json!("project-b");
    assert_eq!(
        in_chains(&chains, wrong_label).err().unwrap()["error"]["code"],
        "previous_response_not_found"
    );
    let mut reply = in_chains(&chains, request.clone()).unwrap();
    assert_eq!(reply.next.label.as_ref().unwrap(), "project-a");
    assert_eq!(payload(&reply)["model"], "sonnet");
    assert_eq!(payload(&reply)["tools"][0]["name"], "project-a");
    assert!(!String::from_utf8_lossy(&reply.payload).contains("private-turn"));
    reply.next.id = "resp_done".into();
    chains.finish(reply.consumed, Some(reply.next));
    assert_eq!(
        in_chains(&chains, request).err().unwrap()["error"]["code"],
        "previous_response_not_found"
    );
    chains.finish(Some("resp_done".into()), None);
    let fresh = in_chains(&chains, json!({"type":"response.create","input":"new"})).unwrap();
    assert!(payload(&fresh).get("previous_response_id").is_none());
    let other = in_chains(
        &chains,
        json!({"type":"response.create","input":"next","previous_response_id":"resp_b"}),
    )
    .unwrap();
    assert_eq!(payload(&other)["model"], "opus");
    assert_eq!(payload(&other)["tools"][0]["name"], "project-b");
}

#[test]
fn a_local_warmup_cannot_leak_across_guest_user_scopes() {
    let mut chains = Chains::default();
    let mut initial = in_chains(
        &chains,
        json!({
            "type":"response.create","generate":false,"metadata":{"user_id":"fixture-a"},
            "input":"private-warmup","instructions":"private-default"
        }),
    )
    .unwrap();
    initial.next.id = "resp_warmup_private".into();
    chains.finish(None, Some(initial.next));
    for metadata in [json!({"user_id":"fixture-b"}), json!({}), json!(null)] {
        let mut frame = json!({"type":"response.create","metadata":metadata,"input":"new"});
        let clean = in_chains(&chains, frame.clone()).unwrap();
        assert!(!String::from_utf8_lossy(&clean.payload).contains("private"));
        frame["previous_response_id"] = json!("resp_warmup_private");
        assert_eq!(
            in_chains(&chains, frame).err().unwrap()["error"]["code"],
            "previous_response_not_found"
        );
    }
    let own = in_chains(
        &chains,
        json!({"type":"response.create","metadata":{"user_id":"fixture-a"},"input":"follow"}),
    )
    .unwrap();
    assert_eq!(payload(&own)["input"][0]["content"], "private-warmup");
}

#[test]
fn explicit_frame_scope_outlives_stale_upgrade_headers_and_token_limit_aliases() {
    let mut headers = HeaderMap::new();
    headers.insert("x-session-id", HeaderValue::from_static("upgrade-label"));
    let mut initial = decode_single(
        br#"{"type":"response.create","session_id":"fresh","input":"start","effort":"high","max_completion_tokens":128}"#,
        &headers,None,MAX_FRAME
    ).unwrap();
    initial.next.id = "resp_filtered".into();
    let reply = decode_single(
        br#"{"type":"response.create","input":"follow","previous_response_id":"resp_filtered","max_output_tokens":256}"#,
        &headers,Some(&initial.next),MAX_FRAME
    ).unwrap();
    assert_eq!(reply.next.label.as_ref().unwrap(), "fresh");
    let data = payload(&reply);
    assert_eq!(data["max_output_tokens"], 256);
    assert_eq!(data["effort"], "high");
    assert!(data.get("max_completion_tokens").is_none());
}

#[test]
fn chains_evict_by_count_and_bytes_without_replaying_evicted_warmups() {
    let mut chains = Chains::default();
    for n in 0..=RESPONSES_WS_REPLAY_MAX_ITEMS {
        let mut next = decoded(
            json!({"type":"response.create","generate":false,"input":"warm"}),
            None,
        )
        .next;
        next.id = format!("resp_warmup_{n}");
        chains.finish(None, Some(next));
    }
    assert_eq!(chains.live.len(), RESPONSES_WS_REPLAY_MAX_ITEMS);
    assert_eq!(
        in_chains(
            &chains,
            json!({"type":"response.create","previous_response_id":"resp_warmup_0","input":"hi"})
        )
        .err()
        .unwrap()["error"]["code"],
        "previous_response_not_found"
    );
    for n in 0..2 {
        let mut next = decoded(json!({"type":"response.create","input":"new"}), None).next;
        next.id = format!("resp_larger_{n}");
        next.buffer = reserve(RESPONSES_WS_REPLAY_MAX_BYTES / 2 + 1).unwrap();
        chains.finish(None, Some(next));
    }
    assert_eq!(chains.live.len(), 1);
    assert_eq!(chains.live.back().unwrap().id, "resp_larger_1");
}

#[test]
fn codex_window_replacement_matches_upstream_without_orphaning_tool_deltas() {
    let meta = |n| {
        json!({"thread_id":"85f91490-8906-4967-a3a9-877632b499b0",
        "x-codex-window-id":format!("85f91490-8906-4967-a3a9-877632b499b0:{n}")})
    };
    let mut first = decoded(
        json!({"type":"response.create","client_metadata":meta(1),
        "input":"private-before","instructions":"old-default"}),
        None,
    );
    first.next.id = "resp_before".into();
    let summary = decoded(
        json!({"type":"response.create","client_metadata":meta(2),
        "input":[{"type":"message","role":"developer","content":"summary"},
        {"type":"message","role":"user","content":"question"}]}),
        Some(&first.next),
    );
    assert!(payload(&summary).get("previous_response_id").is_none());
    assert!(payload(&summary).get("instructions").is_none());
    let delta = decoded(
        json!({"type":"response.create","client_metadata":meta(2),
        "input":[{"type":"function_call_output","call_id":"call_1","output":"OK"}]}),
        Some(&first.next),
    );
    assert_eq!(payload(&delta)["previous_response_id"], "resp_before");
}

#[test]
fn warmup_defaults_and_inputs_stay_local_then_are_consumed_once() {
    let mut warm = decoded(
        json!({
            "type":"response.create","generate":false,"response":{"model":"sonnet","input":"before","instructions":"use me"}
        }),
        None,
    );
    assert!(warm.next.warmup);
    warm.next.id = "resp_warmup_local".into();
    let mut real = decoded(
        json!({"type":"response.create","previous_response_id":warm.next.id,
        "generate":true,"input":"after"}),
        Some(&warm.next),
    );
    let data = payload(&real);
    assert_eq!(data["input"][0]["content"], "before");
    assert_eq!(data["input"][1]["content"], "after");
    assert_eq!(data["instructions"], "use me");
    assert!(data.get("previous_response_id").is_none());
    assert!(data.get("generate").is_none());
    assert!(!real.next.warmup);
    real.next.id = "resp_real".into();
    let data = payload(&decoded(
        json!({"type":"response.create","input":"delta"}),
        Some(&real.next),
    ));
    assert_eq!(data["previous_response_id"], "resp_real");
    assert_eq!(data["input"], "delta");
}

#[test]
fn sse_boundaries_unicode_tools_and_a_clean_end_preserve_the_original_events() {
    let events = [
        r#"{"type":"response.created","response":{"id":"resp_example"}}"#,
        r#"{"type":"response.output_text.delta","delta":"中文"}"#,
        r#"{"type":"response.output_item.done","output_index":0,"item":{"type":"function_call","name":"example","call_id":"one"}}"#,
        r#"{"type":"response.completed","response":{"id":"resp_example","usage":{"input_tokens":42}}}"#,
    ];
    let mut bytes = ": comment\r\n\r\n".to_owned();
    for data in events {
        bytes.push_str(&format!("event: response\r\ndata: {data}\r\n\r\n"));
    }
    bytes.push_str("data: [DONE]\n\n");
    for split in 0..=bytes.len() {
        let mut decoder = Utf8SseFrameDecoder::new(4096);
        let mut observer = WsTurnObserver::default();
        let mut received = Vec::new();
        for chunk in [&bytes.as_bytes()[..split], &bytes.as_bytes()[split..]] {
            for (_, data) in decoder.push_events(chunk).unwrap() {
                if event(&mut observer, &data).unwrap() {
                    received.push(data);
                }
            }
        }
        assert_eq!(received, events);
        assert_eq!(observer.response_id.as_deref(), Some("resp_example"));
        assert_eq!(observer.terminal, Some("completed"));
        assert!(observer.interrupt().is_none());
    }
}

#[test]
fn interrupted_or_truncated_turns_never_generate_a_completed_event() {
    let mut observer = WsTurnObserver::default();
    assert!(
        event(
            &mut observer,
            r#"{"type":"response.created","response":{"id":"resp_a"}}"#
        )
        .unwrap()
    );
    assert!(!event(&mut observer, "[DONE]").unwrap());
    assert!(observer.terminal.is_none());
    assert!(event(&mut observer, "bad").is_err());
    assert!(event(&mut observer, r#"{"type":"agent.action"}"#).is_err());
    let interrupted: Value = serde_json::from_str(&observer.interrupt().unwrap()).unwrap();
    assert_eq!(interrupted["type"], "response.incomplete");
    assert_eq!(interrupted["response"]["id"], "resp_a");
    assert!(interrupted["response"].get("usage").is_none());
    assert!(!event(&mut observer, r#"{"type":"response.completed"}"#).unwrap());
    let mut error = WsTurnObserver::default();
    assert!(event(&mut error, r#"{"type": "error", "message":"failure"}"#).unwrap());
    assert_eq!(error.terminal, Some("error"));
}

#[tokio::test]
async fn http_status_and_retry_contract_are_visible_but_other_headers_are_not() {
    for (status, delay, allowed) in [
        (409, "5", false),
        (410, "2", false),
        (429, "5", true),
        (503, "60", true),
        (503, "999999", false),
        (401, "2", false),
        (429, "today", false),
    ] {
        let resp = Response::builder().status(status)
            .header("x-request-id","pre_test").header("retry-after",delay)
            .header("set-cookie","private").header("x-api-key","private")
            .body(Body::from(r#"{"error":{"code":"example","type":"invalid_request_error","message":"pending"}}"#))
            .unwrap();
        let frame = error_frame(resp).await;
        assert_eq!(frame["status"], status);
        assert_eq!(frame["error"]["message"], "pending");
        assert_eq!(frame["error"]["code"], "example");
        assert_eq!(frame["headers"]["x-request-id"], "pre_test");
        assert_eq!(
            frame["headers"]["retry-after"].as_str(),
            allowed.then_some(delay)
        );
        assert!(!frame.to_string().contains("private"));
        if matches!(status, 409 | 410) {
            assert_eq!(frame["headers"]["x-should-retry"], "false");
        }
    }
}
