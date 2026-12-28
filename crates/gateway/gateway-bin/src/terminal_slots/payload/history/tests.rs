use super::*;
use serde_json::json;

const A: &str = "resp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const B: &str = "resp_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
const C: &str = "resp_cccccccccccccccccccccccccccccccc";
const SID: &str = "aaaa0000-0000-4000-8000-000000000000";
const OTHER: &str = "bbbb0000-0000-4000-8000-000000000000";

fn key() -> ApiKeyAuthRecord {
    ApiKeyAuthRecord {
        id: "key_terminal_slot5400".into(),
        key_hash: "synthetic-version-1".into(),
        owner_id: Some("synthetic-owner".into()),
        role: "user".into(),
        status: "active".into(),
        ..Default::default()
    }
}

fn ready() -> Arc<ReadySlot> {
    Arc::new(ReadySlot {
        worker: Worker::Cluster,
        id: "slot5400".into(),
        proxy_id: None,
        since: Some(1),
    })
}

fn scope(slot: &Arc<ReadySlot>) -> Scope {
    Scope::new(&key(), "sonnet", Selector::None, slot, 0).unwrap()
}

fn parse(data: &[u8]) -> NormalizedFlatRequest {
    super::parse(data, &HeaderMap::new()).unwrap()
}

fn count_value(cache: &Mutex<Cache>, scope: &Scope, body: &Value) -> Option<u64> {
    let raw = serde_json::to_vec(body).unwrap();
    estimate(&raw, &parse(&raw), cache, || Some(scope.clone()))
}

fn cost(body: Value) -> u64 {
    let raw = serde_json::to_vec(&body).unwrap();
    estimate(&raw, &parse(&raw), &Mutex::default(), || {
        panic!("fresh input needs no slot")
    })
    .unwrap()
}

fn text(value: &str) -> Value {
    json!({"type":"message","role":"assistant","status":"completed",
        "content":[{"type":"output_text","text":value,"annotations":[]}]})
}

fn envelope(id: &str, output: Value) -> Value {
    json!({"object":"response","status":"completed","error":null,
        "incomplete_details":null,"id":id,"model":"sonnet","output":output,
        "usage":{"input_tokens":900000,"output_tokens":987654321}})
}

fn response(status: u16, sid: &str, mode: &str, mime: &str) -> reqwest::Response {
    http::Response::builder()
        .status(status)
        .header("x-session-id", sid)
        .header("x-orbit-history", mode)
        .header("content-type", mime)
        .body("")
        .unwrap()
        .into()
}

fn decode(sid: &str, mode: &str, stream: bool, data: &[u8]) -> Option<event::Completed> {
    let mime = if stream {
        "text/event-stream; charset=utf-8"
    } else {
        "application/json"
    };
    let mut decoder = event::Decoder::new(&response(200, sid, mode, mime))?;
    for chunk in data.chunks(3) {
        decoder.push(chunk)?;
    }
    decoder.finish()
}

fn json_reply(sid: &str, mode: &str, body: &Value) -> event::Completed {
    decode(sid, mode, false, &serde_json::to_vec(body).unwrap()).unwrap()
}

fn stream(id: &str, output: Value) -> String {
    let created = json!({"type":"response.created","response":{"id":id,"status":"in_progress"}});
    let delta = json!({"type":"response.output_text.delta","delta":"不要重复计算增量 ☕"});
    let complete = json!({"type":"response.completed","response":envelope(id,output)});
    format!(
        ":waiting\r\n\r\nevent: response.created\r\ndata: {created}\r\n\r\ndata: {delta}\n\ndata: {delta}\n\nevent: response.completed\ndata: {complete}\n\n"
    )
}

fn plan(cache: &Mutex<Cache>, scope: &Scope, body: &Value) -> Plan {
    Plan::parse(scope.clone(), &serde_json::to_vec(body).unwrap(), cache).unwrap()
}

fn seed(cache: &Mutex<Cache>, scope: &Scope, body: Value) {
    let p = plan(cache, scope, &body);
    let out = json_reply(SID, "new", &envelope(A, json!([text("ok")])));
    p.commit(out, &mut cache.lock());
}

#[test]
fn chain_matches_full_history_with_tools_and_turn_local_instructions() {
    let target = ready();
    let scope = scope(&target);
    let cache = Mutex::default();
    let tools = json!([{"type":"function","name":"get_color","description":"A synthetic color tool",
        "parameters":{"type":"object","properties":{"id":{"type":"integer"}}}}]);
    let call = json!({"type":"function_call","name":"get_color","call_id":"call_1",
        "arguments":"{\"id\":123}","status":"completed"});
    let result = json!({"type":"function_call_output","call_id":"call_1","output":"blue"});
    let first = json!({"instructions":"never carry these initial instructions into the next turn",
        "tools":tools,"input":"pick a color"});
    let sse = stream(A, json!([text("查询颜色"), call]));
    let completed = decode(SID, "new", true, sse.as_bytes()).unwrap();
    plan(&cache, &scope, &first).commit(completed, &mut cache.lock());
    let mut second =
        json!({"input":[result],"previous_response_id":A,"instructions":"only this time"});
    let mut full = json!({"input":[{"role":"user","content":"pick a color"},text("查询颜色"),call,result],
        "tools":tools,"instructions":"only this time"});
    let expected = cost(full.clone());
    for _ in 0..2 {
        assert_eq!(count_value(&cache, &scope, &second), Some(expected));
    }
    assert_eq!(cache.lock().rows.len(), 1);
    second["tools"] = json!([]);
    full["tools"] = json!([]);
    assert_eq!(
        count_value(&cache, &scope, &second),
        Some(cost(full.clone()))
    );
    assert!(cost(full.clone()) < expected);
    let out = json_reply(SID, "tool", &envelope(B, json!([text("蓝色 ☕")])));
    plan(&cache, &scope, &second).commit(out, &mut cache.lock());
    assert_eq!(count_value(&cache, &scope, &second), None);
    let third = json!({"input":"and now?","previous_response_id":B});
    let history = full["input"].as_array_mut().unwrap();
    history.push(text("蓝色 ☕"));
    history.push(json!({"role":"user","content":"and now?"}));
    full["instructions"] = Value::Null;
    assert_eq!(count_value(&cache, &scope, &third), Some(cost(full)));
    let sse = stream(C, json!([text("still blue")]));
    let out = decode(SID, "resumed", true, sse.as_bytes()).unwrap();
    plan(&cache, &scope, &third).commit(out, &mut cache.lock());
    assert_eq!(count_value(&cache, &scope, &third), None);
    assert!(
        count_value(
            &cache,
            &scope,
            &json!({"input":"next","previous_response_id":C})
        )
        .is_some()
    );
}

#[test]
fn bare_id_and_hosted_search_match_the_visible_history_without_replay() {
    let slot = ready();
    let base = scope(&slot);
    let cache = Mutex::default();
    let initial = json!({"input":[{"role":"developer","content":"keep this directive"},{"role":"user","content":"find"}],
        "instructions":"drop this per-turn prompt"});
    let search = json!({"type":"web_search_call","id":"ws_1","status":"completed",
        "action":{"type":"search","query":"synthetic"}});
    let reply = envelope(A, json!([search, text("found")]));
    let mut replay = initial.clone();
    replay["input"]
        .as_array_mut()
        .unwrap()
        .extend(reply["output"].as_array().unwrap().clone());
    plan(&cache, &base, &initial).commit(json_reply(SID, "new", &reply), &mut cache.lock());
    for extra in [
        json!({}),
        json!({"instructions":"now count this one"}),
        json!({"input":[]}),
    ] {
        replay["instructions"] = extra["instructions"].clone();
        let mut query = extra;
        query["previous_response_id"] = json!(A);
        assert_eq!(
            count_value(&cache, &base, &query),
            Some(cost(replay.clone()))
        );
    }
}

#[test]
fn parallel_tools_require_the_same_set_of_unique_calls_in_any_order() {
    let slot = ready();
    let base = scope(&slot);
    let cache = Mutex::default();
    let call = |id: &str| {
        json!({"type":"function_call","name":"synthetic","call_id":id,
        "arguments":"{}","status":"completed"})
    };
    let result = |id: &str| json!({"type":"function_call_output","call_id":id,"output":"ok"});
    let reply = envelope(A, json!([call("a"), call("b")]));
    plan(&cache, &base, &json!({"input":"go"}))
        .commit(json_reply(SID, "new", &reply), &mut cache.lock());
    for results in [
        json!([result("wrong"), result("b")]),
        json!([result("b")]),
        json!([result("b"), result("b")]),
        json!("skip"),
    ] {
        let body = json!({"previous_response_id":A,"input":results});
        assert_eq!(count_value(&cache, &base, &body), None);
        assert!(Plan::parse(base.clone(), &serde_json::to_vec(&body).unwrap(), &cache).is_none());
    }
    let valid = json!({"previous_response_id":A,"input":[result("b"),result("a")]});
    let full = json!({"input":[{"role":"user","content":"go"},call("a"),call("b"),result("a"),result("b")]});
    assert_eq!(count_value(&cache, &base, &valid), Some(cost(full)));
    let duplicate = envelope(B, json!([call("dup"), call("dup")]));
    assert!(decode(SID, "new", false, duplicate.to_string().as_bytes()).is_none());
}

#[test]
fn tenant_model_key_user_session_and_vm_lifetime_are_independent() {
    let slot = ready();
    let other = ready();
    let base = scope(&slot);
    let cache = Mutex::default();
    seed(
        &cache,
        &base,
        json!({"metadata":{"user_id":"one"},"input":"abc"}),
    );
    let q = json!({"previous_response_id":A,"metadata":{"user_id":"one"},"input":"next"});
    let valid = count_value(&cache, &base, &q).unwrap();
    let check = |v| count_value(&cache, &v, &q);
    assert_eq!(check(scope(&other)), None);
    for altered in [
        ApiKeyAuthRecord {
            key_hash: "synthetic-v2".into(),
            ..key()
        },
        ApiKeyAuthRecord {
            owner_id: Some("another".into()),
            ..key()
        },
        ApiKeyAuthRecord {
            role: "other".into(),
            ..key()
        },
        ApiKeyAuthRecord {
            tier_policy: Some(json!({"owner_id":"another"})),
            ..key()
        },
    ] {
        assert_eq!(
            check(Scope::new(&altered, "sonnet", Selector::None, &slot, 0).unwrap()),
            None
        );
    }
    for denied in [
        ApiKeyAuthRecord {
            key_hash: "".into(),
            ..key()
        },
        ApiKeyAuthRecord {
            status: "disabled".into(),
            ..key()
        },
        ApiKeyAuthRecord {
            expires_at: Some("2000-01-01T00:00:00Z".into()),
            ..key()
        },
        ApiKeyAuthRecord {
            key_mode: KeyMode::ImageOnly,
            ..key()
        },
        ApiKeyAuthRecord {
            id: "key_terminal_slot5401".into(),
            ..key()
        },
        ApiKeyAuthRecord {
            allowed_models: vec!["other".into()],
            ..key()
        },
    ] {
        assert!(Scope::new(&denied, "sonnet", Selector::None, &slot, 0).is_none());
    }
    for selector in [
        Selector::Label(tag(&["beta"])),
        Selector::Direct(tag(&[OTHER])),
    ] {
        assert_eq!(
            check(Scope {
                selector,
                ..base.clone()
            }),
            None
        );
    }
    assert_eq!(
        check(Scope {
            selector: Selector::Direct(tag(&[SID])),
            ..base.clone()
        }),
        Some(valid)
    );
    assert_eq!(
        check(Scope {
            model: tag(&["opus"]),
            ..base.clone()
        }),
        None
    );
    for mismatch in [json!({"user_id":"two"}), json!({}), json!({"user_id":33})] {
        let mut bad = q.clone();
        bad["metadata"] = mismatch;
        assert_eq!(count_value(&cache, &base, &bad), None);
    }
    drop(slot);
    assert_eq!(check(base), None);
}

#[test]
fn malformed_incomplete_failed_or_oversized_never_create_a_reference() {
    let ok = envelope(A, json!([text("hello")]));
    for (field, invalid) in [
        ("status", json!("incomplete")),
        ("status", json!("failed")),
        ("id", json!("resp_invalid")),
        ("error", json!({"message":"synthetic"})),
        ("incomplete_details", json!({"reason":"max_output_tokens"})),
        ("output", json!([])),
        (
            "output",
            json!([{"type":"function_call","status":"in_progress"}]),
        ),
        (
            "output",
            json!([{"type":"message","role":"user","status":"completed","content":[]}]),
        ),
    ] {
        let mut bad = ok.clone();
        bad[field] = invalid;
        assert!(decode(SID, "new", false, bad.to_string().as_bytes()).is_none());
    }
    for response in [
        response(500, SID, "new", "application/json"),
        response(200, "bad", "new", "application/json"),
        response(200, SID, "unknown", "application/json"),
        response(200, SID, "new", "text/plain"),
    ] {
        assert!(event::Decoder::new(&response).is_none());
    }
    let sse = stream(A, json!([text("hello")]));
    for bad in [
        sse.trim_end().to_owned(),
        sse.replacen(A, B, 1),
        sse.replace("response.completed", "response.failed"),
        sse.replace("response.completed", "response.incomplete"),
        sse.replace("response.created", "response.in_progress"),
        sse.replace("response.output_text.delta", "response.canceled"),
        sse.replacen("response.completed", "response.created", 1),
        format!("{sse}{sse}"),
        format!("{sse}data: {{\"type\":\"error\"}}\n\n"),
        format!("{sse}data: incomplete"),
        sse.split("event: response.completed")
            .next()
            .unwrap()
            .to_owned(),
    ] {
        assert!(decode(SID, "new", true, bad.as_bytes()).is_none());
    }
    let too_big = vec![b'x'; event::MAX_FRAME + 16_384];
    for mime in ["application/json", "text/event-stream"] {
        let mut decoder = event::Decoder::new(&response(200, SID, "new", mime)).unwrap();
        assert!(decoder.push(&too_big).is_none());
    }
}

#[test]
fn expired_evicted_and_consumed_are_not_reused_or_revived() {
    let slot = ready();
    let scope = scope(&slot);
    let cache = Mutex::default();
    seed(&cache, &scope, json!({"input":"fresh"}));
    let next = json!({"previous_response_id":A,"input":"ok"});
    let p = plan(&cache, &scope, &next);
    assert!(count_value(&cache, &scope, &next).is_some());
    cache.lock().rows[0].saved = Instant::now() - TTL;
    assert_eq!(count_value(&cache, &scope, &next), None);
    p.commit(
        json_reply(SID, "warm", &envelope(B, json!([text("ok")]))),
        &mut cache.lock(),
    );
    assert_eq!(
        count_value(
            &cache,
            &scope,
            &json!({"previous_response_id":B,"input":"ok"})
        ),
        None
    );
    let mut cache = cache.lock();
    let user = tag(&["", "", ""]);
    for i in 0..=MAX_ROWS {
        let id = tag(&[&i.to_string()]);
        cache.insert(Row {
            scope: scope.clone(),
            user,
            session: id,
            response: id,
            pending: tag(&[]),
            amount: Amount::default(),
            saved: Instant::now(),
        });
    }
    assert_eq!(cache.rows.len(), MAX_ROWS);
    assert!(
        cache
            .find(&scope, user, tag(&["0"]), Instant::now())
            .is_none()
    );
    assert!(
        cache
            .find(&scope, user, tag(&["1"]), Instant::now())
            .is_some()
    );
}

#[test]
fn unknown_selectors_mismatched_worker_and_partial_resume_cannot_poison_estimates() {
    let target = ready();
    let scope = scope(&target);
    let cache = Mutex::default();
    seed(&cache, &scope, json!({"input":"first"}));
    let next = json!({"previous_response_id":A,"input":"ok"});
    for id in [
        json!(1),
        json!(""),
        json!("invalid"),
        json!(format!(" {A}")),
        json!(B),
    ] {
        assert_eq!(
            count_value(
                &cache,
                &scope,
                &json!({"input":"q","previous_response_id":id})
            ),
            None
        );
    }
    let duplicate =
        format!(r#"{{"previous_response_id":"{A}","previous_response_id":"{A}","input":"q"}}"#);
    assert!(reference(duplicate.as_bytes(), &parse(duplicate.as_bytes())).is_none());
    for (sid, mode, model) in [
        (OTHER, "warm", "sonnet"),
        (SID, "new", "sonnet"),
        (SID, "warm", "opus"),
    ] {
        let mut out = envelope(B, json!([text("changed")]));
        out["model"] = json!(model);
        plan(&cache, &scope, &next).commit(json_reply(sid, mode, &out), &mut cache.lock());
        assert_eq!(cache.lock().rows[0].response, response_tag(A).unwrap());
    }
    plan(&cache, &scope, &json!({"input":"just one turn"})).commit(
        json_reply(SID, "warm", &envelope(C, json!([text("continued")]))),
        &mut cache.lock(),
    );
    assert!(cache.lock().rows.is_empty());
}

#[test]
fn login_mutations_fence_inflight_observers_healthy_polls_do_not() {
    assert_eq!(slot_index("slot"), Some(0));
    assert_eq!(slot_index("slot1"), Some(1));
    assert!(slot_index("slot0").is_none());
    let target = ready();
    let mut scope = scope(&target);
    let epoch = || CACHE.lock().epoch(5400);
    let suffix = "/slot5400/v1/login";
    scope.epoch = epoch();
    for login in [
        json!({"loggedIn":true}),
        json!({"loggedIn":false,"statusUnknown":true}),
        json!({}),
    ] {
        panel_request(&Method::GET, suffix).observe(&login);
        assert_eq!(epoch(), scope.epoch);
    }
    let p = plan(&CACHE, &scope, &json!({"input":"first"}));
    panel_request(&Method::GET, suffix).observe(&json!({"loggedIn":false}));
    assert_ne!(epoch(), scope.epoch);
    p.commit(
        json_reply(SID, "new", &envelope(A, json!([text("ok")]))),
        &mut CACHE.lock(),
    );
    assert!(CACHE.lock().rows.iter().all(|r| r.scope.slot != 5400));
    for action in [
        "proxy",
        "delete",
        "restore",
        "start",
        "stop",
        "v1/login",
        "v1/login/code",
        "v1/login/cancel",
    ] {
        let before = epoch();
        let mutation = panel_request(&Method::POST, &format!("/slot5400/{action}"));
        let during = epoch();
        assert_ne!(before, during);
        drop(mutation);
        assert_ne!(epoch(), during);
    }
    let after = epoch();
    drop(panel_request(&Method::POST, "/slot5401/stop"));
    assert_eq!(epoch(), after);
}
