use super::*;
use axum::{body::Body, extract::ConnectInfo};
use futures_util::poll;
use http::{Request, StatusCode};
use std::{future::ready, net::SocketAddr};

const FIRST: &str = "22222222-2211-47b1-8aaa-000000000001";
const OTHER: &str = "22222222-2211-47b1-8aaa-000000000002";
const PROTO: WireProtocol = WireProtocol::OpenAiChat;

#[test]
fn scheduled_usage_checks_do_not_allocate_or_edit_queue_settings() {
    let slot = "slot4679";
    assert!(!QUEUES.lock().contains_key(slot));
    assert!(!has_traffic(slot));
    assert!(!QUEUES.lock().contains_key(slot));
    let q = for_slot(slot);
    {
        let mut s = q.state.lock();
        s.key_limit = 3;
        assert!(has_traffic(slot));
        s.waiting.push_back((1, None));
    }
    assert!(has_traffic(slot));
    let permit = {
        let mut s = q.state.lock();
        assert_eq!(s.waiting.len(), 1);
        s.waiting.clear();
        s.claim(&q, None)
    };
    assert!(has_traffic(slot));
    drop(permit);
    assert!(!has_traffic(slot));
    let s = q.state.lock();
    assert_eq!((s.key_limit, s.limit_revision, s.rejected), (3, 0, 0));
}

fn parts(session: Option<&str>) -> Parts {
    let mut builder = Request::post("/v1/messages")
        .header("host", "127.0.0.1:8080")
        .extension(ConnectInfo("127.0.0.1:4321".parse::<SocketAddr>().unwrap()));
    if let Some(session) = session {
        builder = builder.header("x-session-id", session);
    }
    builder.body(Body::empty()).unwrap().into_parts().0
}

fn key(slot: &str, limit: u32) -> ApiKeyAuthRecord {
    ApiKeyAuthRecord {
        id: keys::terminal_key_id(slot).unwrap().into(),
        key_hash: "test-only".into(),
        max_concurrency: Some(limit),
        status: "active".into(),
        ..Default::default()
    }
}

async fn turn(slot: &str, limit: u32, session: Option<&str>) -> Reply<Permit> {
    admit(key(slot, limit), &parts(session), PROTO, None, None, || {
        ready(Ok(key(slot, limit)))
    })
    .await
    .map(|(_, permit)| permit)
}

#[tokio::test(start_paused = true)]
async fn eligible_fifo_cannot_be_barged_and_cancellation_releases_the_head() {
    let id = "slot9910";
    let active = turn(id, 1, None).await.unwrap();
    let mut first = Box::pin(turn(id, 1, None));
    let mut second = Box::pin(turn(id, 1, None));
    let mut third = Box::pin(turn(id, 1, None));
    assert!(poll!(&mut first).is_pending());
    assert!(poll!(&mut second).is_pending());
    assert_eq!(snapshot(id, 1, None).await["waiting"], 2);
    drop(active);
    assert!(poll!(&mut third).is_pending());
    assert!(poll!(&mut second).is_pending());
    drop(first);
    assert!(poll!(&mut third).is_pending());
    let admitted = second.await.unwrap();
    assert_eq!(snapshot(id, 1, None).await["waiting"], 1);
    assert_eq!(snapshot(id, 1, None).await["cancelled"], 1);
    drop(admitted);
    drop(third.await.unwrap());
    assert_eq!(snapshot(id, 1, None).await["running"], 0);
}

#[tokio::test(start_paused = true)]
async fn sleeping_waiter_wakes_on_a_higher_limit_after_another_task_aborts() {
    let id = "slot9921";
    let current = turn(id, 1, None).await.unwrap();
    let cancelled = tokio::spawn(turn(id, 1, None));
    tokio::task::yield_now().await;
    let following = tokio::spawn(async move {
        let request = parts(None);
        admit(key(id, 1), &request, PROTO, None, None, || {
            ready(Ok(key(id, 2)))
        })
        .await
    });
    tokio::task::yield_now().await;
    assert_eq!(snapshot(id, 1, None).await["waiting"], 2);
    cancelled.abort();
    assert!(cancelled.await.is_err());
    assert_eq!(snapshot(id, 1, None).await["cancelled"], 1);
    assert_eq!(snapshot(id, 2, None).await["limit"], 2);
    let (_, permit) = tokio::time::timeout(Duration::from_millis(50), following)
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    assert_eq!(snapshot(id, 2, None).await["running"], 2);
    drop((permit, current));
}

#[tokio::test(start_paused = true)]
async fn one_writer_per_session_is_scoped_to_its_slot_and_does_not_block_others() {
    let id = "slot9911";
    let current = turn(id, 3, Some(FIRST)).await.unwrap();
    let mut same = Box::pin(turn(id, 3, Some(FIRST)));
    assert!(poll!(&mut same).is_pending());
    let other = turn(id, 3, Some(OTHER)).await.unwrap();
    let independent = turn("slot9912", 1, Some(FIRST)).await.unwrap();
    let mut later = Box::pin(turn(id, 3, Some(FIRST)));
    assert!(poll!(&mut later).is_pending());
    let stats = snapshot(id, 3, None).await;
    assert_eq!(stats["running"], 2);
    assert_eq!(stats["waiting"], 2);
    assert!(stats.as_object().unwrap().values().all(|n| n.is_u64()));
    assert_eq!(stats.as_object().unwrap().len(), 12);
    assert_eq!(stats["guest_limit"], GUEST_LIMIT);
    assert_eq!(stats["guest_measured"], 0);
    assert_eq!(stats["limit"], 3);
    assert_eq!(stats["waiting_session"], 2);
    drop(current);
    assert!(poll!(&mut later).is_pending());
    let next = same.await.unwrap();
    assert!(poll!(&mut later).is_pending());
    drop(next);
    drop(later.await.unwrap());
    drop((other, independent));
    assert_eq!(snapshot(id, 3, None).await["waiting"], 0);
}

#[tokio::test(start_paused = true)]
async fn parallel_checks_reserve_the_earliest_independent_positions() {
    let id = "slot9931";
    let mut busy = Vec::new();
    for _ in 0..4 {
        let active = turn(id, 4, None).await.unwrap();
        assert!(active.waited.is_none());
        busy.push(active);
    }
    let request = parts(Some(FIRST));
    let allow = Notify::new();
    let mut slow = Box::pin(admit(key(id, 4), &request, PROTO, None, None, || async {
        allow.notified().await;
        Ok(key(id, 4))
    }));
    let mut duplicate = Box::pin(turn(id, 4, Some(FIRST)));
    let mut others: Vec<_> = (0..4).map(|_| Box::pin(turn(id, 4, None))).collect();
    assert!(poll!(&mut slow).is_pending());
    assert!(poll!(&mut duplicate).is_pending());
    for later in &mut others {
        assert!(poll!(later).is_pending());
    }
    drop(busy);
    assert!(poll!(&mut slow).is_pending());
    tokio::time::advance(Duration::from_millis(80)).await;
    assert_eq!(snapshot(id, 4, None).await["waiting_session"], 1);
    let mut tail = others.pop().unwrap();
    assert!(poll!(&mut tail).is_pending());
    let mut admitted = Vec::new();
    for later in others {
        let permit = poll!(later).map(Result::unwrap);
        let std::task::Poll::Ready(permit) = permit else {
            panic!("an independent turn was blocked by a slow auth read");
        };
        assert_eq!(permit.waited, Some(Duration::from_millis(80)));
        admitted.push(permit);
    }
    assert!(poll!(&mut tail).is_pending());
    assert!(poll!(&mut duplicate).is_pending());
    allow.notify_one();
    let (_, first) = slow.await.unwrap();
    assert_eq!(snapshot(id, 4, None).await["running"], 4);
    assert!(poll!(&mut duplicate).is_pending());
    drop(first);
    assert!(poll!(&mut tail).is_pending());
    drop(duplicate.await.unwrap());
    drop(tail.await.unwrap());
    drop(admitted);
    assert_eq!(snapshot(id, 4, None).await["running"], 0);
}

#[tokio::test(start_paused = true)]
async fn overlapping_checks_cannot_restore_a_stale_higher_limit() {
    let id = "slot9932";
    let a = turn(id, 2, None).await.unwrap();
    let b = turn(id, 2, None).await.unwrap();
    let request = parts(None);
    let mut lower = Box::pin(admit(key(id, 2), &request, PROTO, None, None, || {
        ready(Ok(key(id, 1)))
    }));
    let reads = std::cell::Cell::new(0);
    let allow = Notify::new();
    let mut stale = Box::pin(admit(key(id, 2), &request, PROTO, None, None, || async {
        reads.set(reads.get() + 1);
        if reads.get() == 1 {
            allow.notified().await;
            Ok(key(id, 2))
        } else {
            Ok(key(id, 1))
        }
    }));
    assert!(poll!(&mut lower).is_pending());
    assert!(poll!(&mut stale).is_pending());
    drop((a, b));
    assert!(poll!(&mut stale).is_pending());
    assert_eq!(reads.get(), 1);
    let first = lower.await.unwrap();
    allow.notify_one();
    assert!(poll!(&mut stale).is_pending());
    assert_eq!(for_slot(id).state.lock().limit(), 1);
    drop(first);
    let (fresh, last) = stale.await.unwrap();
    assert_eq!(reads.get(), 2);
    assert_eq!(fresh.max_concurrency, Some(1));
    drop(last);
}

#[tokio::test(start_paused = true)]
async fn a_session_returned_in_sse_headers_stays_busy_until_eof() {
    let id = "slot9922";
    let mut initial = turn(id, 2, None).await.unwrap();
    initial.bind_response(&parts(Some(FIRST)).headers);
    let mut follow_up = Box::pin(turn(id, 2, Some(FIRST)));
    assert!(poll!(&mut follow_up).is_pending());
    drop(initial);
    drop(follow_up.await.unwrap());
    assert_eq!(snapshot(id, 2, None).await["running"], 0);
}

#[tokio::test(start_paused = true)]
async fn labels_lock_all_spellings_and_the_guest_id_until_eof() {
    let id = "slot9923";
    let mut initial = turn(id, 4, Some("conv-1")).await.unwrap();
    let alias = |field| {
        let mut request = parts(None);
        request
            .headers
            .insert(field, HeaderValue::from_static("conv-1"));
        request
    };
    let request = alias("x-claude-code-session-id");
    let mut first = Box::pin(admit(key(id, 4), &request, PROTO, None, None, || {
        ready(Ok(key(id, 4)))
    }));
    assert!(poll!(&mut first).is_pending());
    initial.bind_response(&parts(Some(FIRST)).headers);
    let request2 = alias("x-conversation-id");
    let mut second = Box::pin(admit(key(id, 4), &request2, PROTO, None, None, || {
        ready(Ok(key(id, 4)))
    }));
    let mut direct = Box::pin(turn(id, 4, Some(FIRST)));
    assert!(poll!(&mut second).is_pending());
    assert!(poll!(&mut direct).is_pending());
    let parallel = turn(id, 4, Some("conv-2")).await.unwrap();
    assert_eq!(snapshot(id, 4, None).await["waiting"], 3);
    drop(initial);
    let (_, held) = first.await.unwrap();
    assert!(poll!(&mut second).is_pending());
    drop(held);
    drop(second.await.unwrap());
    drop(direct.await.unwrap());
    drop(parallel);
    assert_eq!(snapshot(id, 4, None).await["running"], 0);
    assert!(for_slot(id).state.lock().sessions.is_empty());
}

#[test]
fn external_uuid_labels_do_not_address_guest_sessions_or_cross_keys() {
    let mut label = parts(None);
    label
        .headers
        .insert("x-conversation-id", HeaderValue::from_static(FIRST));
    let mut key = key("slot9924", 1);
    let external = session_key(&label.headers, &key).unwrap();
    assert!(matches!(external, Some(SessionKey::Label(_))));
    let internal = session_key(&parts(Some(FIRST)).headers, &key).unwrap();
    assert!(matches!(internal, Some(SessionKey::Direct(_))));
    key.key_hash = "rotated".into();
    assert!(session_key(&label.headers, &key).unwrap() != external);
}

#[tokio::test(start_paused = true)]
async fn unlimited_or_large_keys_obey_the_guest_cap_and_never_build_an_unbounded_backlog() {
    for (id, limit) in [("slot9913", 0), ("slot9914", 999)] {
        let mut active = Vec::new();
        for _ in 0..GUEST_LIMIT {
            active.push(turn(id, limit, None).await.unwrap());
        }
        let mut waiters = Vec::new();
        for _ in 0..CAPACITY {
            let mut request = Box::pin(turn(id, limit, None));
            assert!(poll!(&mut request).is_pending());
            waiters.push(request);
        }
        let error = turn(id, limit, None).await.err().unwrap();
        assert_eq!(error.status(), StatusCode::TOO_MANY_REQUESTS);
        assert_eq!(error.headers()[header::RETRY_AFTER], "1");
        let stats = snapshot(id, limit, None).await;
        assert_eq!(stats["key_limit"], limit);
        assert_eq!(stats["limit"], 4);
        assert_eq!(stats["capacity"], CAPACITY);
        assert_eq!(stats["waiting"], CAPACITY);
        assert_eq!(stats["rejected"], 1);
        let error = waiters.pop().unwrap().await.err().unwrap();
        assert_eq!(error.status(), StatusCode::TOO_MANY_REQUESTS);
        assert_eq!(snapshot(id, limit, None).await["timed_out"], 1);
        drop(waiters);
        assert_eq!(snapshot(id, limit, None).await["waiting"], 0);
        assert_eq!(snapshot(id, limit, None).await["cancelled"], CAPACITY - 1);
        drop(active);
    }
}

#[tokio::test(start_paused = true)]
async fn original_deadline_bounds_wait_and_slow_refresh_without_losing_a_permit() {
    let id = "slot9915";
    let active = turn(id, 1, None).await.unwrap();
    let start = Instant::now();
    let request = parts(None);
    let deadline = start + Duration::from_millis(75);
    let mut slow = Box::pin(admit(
        key(id, 1),
        &request,
        PROTO,
        Some(deadline),
        None,
        || async {
            tokio::time::sleep(Duration::from_secs(2)).await;
            Ok(key(id, 1))
        },
    ));
    assert!(poll!(&mut slow).is_pending());
    drop(active);
    let mut error = slow.await.err().unwrap();
    assert_eq!(error.status(), StatusCode::TOO_MANY_REQUESTS);
    assert_eq!(Instant::now(), deadline);
    let ingress = super::super::timing::Ingress {
        started: start - Duration::from_millis(15),
        body_read: start - Duration::from_millis(3),
        request_bytes: 49,
    };
    ingress.queue_rejection(&mut error, "server-assigned");
    assert_eq!(error.headers()[header::RETRY_AFTER], "1");
    assert_eq!(
        error.headers()["server-timing"],
        "orbit-queue;dur=75, orbit-body;dur=12, orbit-admission;dur=3, orbit-ingress;dur=90"
    );
    assert_eq!(snapshot(id, 1, None).await["timed_out"], 1);
    assert_eq!(snapshot(id, 1, None).await["running"], 0);
    drop(turn(id, 1, None).await.unwrap());
}

#[tokio::test(start_paused = true)]
async fn queued_credentials_must_still_match_the_original_key_and_scope() {
    let id = "slot9916";
    let request = parts(None);
    for new_slot in [id, "slot9917"] {
        let active = turn(id, 1, None).await.unwrap();
        let mut queued = Box::pin(admit(key(id, 1), &request, PROTO, None, None, || {
            let mut fresh = key(new_slot, 1);
            if new_slot == id {
                fresh.key_hash = "rotated".into();
            }
            ready(Ok(fresh))
        }));
        assert!(poll!(&mut queued).is_pending());
        drop(active);
        let error = queued.await.err().unwrap();
        assert_eq!(error.status(), StatusCode::UNAUTHORIZED);
        assert_eq!(snapshot(id, 1, None).await["running"], 0);
        assert_eq!(snapshot(id, 1, None).await["waiting"], 0);
    }
}

#[tokio::test(start_paused = true)]
async fn latest_lower_limit_is_respected_before_dispatch() {
    let id = "slot9918";
    let first = turn(id, 2, None).await.unwrap();
    let second = turn(id, 2, None).await.unwrap();
    let request = parts(None);
    let mut lowered = Box::pin(admit(key(id, 2), &request, PROTO, None, None, || {
        ready(Ok(key(id, 1)))
    }));
    assert!(poll!(&mut lowered).is_pending());
    drop(first);
    assert!(poll!(&mut lowered).is_pending());
    drop(second);
    let (fresh, permit) = lowered.await.unwrap();
    assert_eq!(fresh.max_concurrency, Some(1));
    drop(permit);
}

#[tokio::test]
async fn invalid_sessions_duplicates_and_remote_requests_cannot_enter() {
    let id = "slot9919";
    let mut dup = parts(Some(FIRST));
    dup.headers
        .append("x-session-id", HeaderValue::from_static(OTHER));
    let mut remote = parts(None);
    remote.extensions.remove::<ConnectInfo<SocketAddr>>();
    for req in [parts(Some("bad/name")), dup, remote] {
        let res = admit(key(id, 1), &req, PROTO, None, None, || {
            ready(Ok(key(id, 1)))
        })
        .await;
        assert!(res.err().unwrap().status().is_client_error());
    }
    assert!(!QUEUES.lock().contains_key(id));
}

fn vendor(capacity: u64, timeout_ms: u64) -> Value {
    json!({
        "vendors": {
            "anthropic": {"scheduler": {"queue_max": capacity, "queue_timeout_ms": timeout_ms}},
            "openai": {"scheduler": {"queue_max": 751, "queue_timeout_ms": 14000}}
        }
    })
}

#[test]
fn only_applied_anthropic_limits_are_used_even_without_pool_members() {
    use scheduler_core::snapshot::IndexedSnapshot;
    use scheduler_proto::{ConfigSnapshot, MainPoolKind, PoolConfig};
    let current = IndexedSnapshot::from_config(ConfigSnapshot {
        pools: vec![
            PoolConfig {
                id: MainPoolKind::Openai.virtual_pool_id().into(),
                queue_max: 751,
                queue_wait_ms: 14_000,
                ..Default::default()
            },
            PoolConfig {
                id: MainPoolKind::Anthropic.virtual_pool_id().into(),
                queue_max: 50,
                queue_wait_ms: 30_000,
                ..Default::default()
            },
        ],
        ..Default::default()
    });
    let original = vendor(50, 30_000);
    let draft = vendor(2, 20);
    let gateway = Settings::from_applied(&draft, &current);
    assert_eq!(gateway, Settings::checked(50, 30_000));
    assert_eq!(gateway, Settings::from_routing(&original));
    assert_eq!(Settings::from_applied(&json!({}), &current), None);
    assert!(
        Settings::from_applied(
            &draft,
            &IndexedSnapshot::from_config(ConfigSnapshot::default())
        )
        .is_none()
    );
    for raw in [vendor(0, 100), vendor(1_000, 100), vendor(1, 600_001)] {
        assert_eq!(Settings::from_routing(&raw), None);
    }
    let mut raw = vendor(1, 0);
    raw["vendors"]["anthropic"]["scheduler"]["queue_max"] = json!(1.5);
    assert_eq!(Settings::from_routing(&raw), None);
    raw["vendors"]["anthropic"]["scheduler"]["queue_max"] = json!(1.0);
    assert_eq!(Settings::from_routing(&raw), Settings::checked(1, 0));
}

#[tokio::test(start_paused = true)]
async fn demo_and_deepseek_do_not_inherit_native_admission_limits() {
    let configured = Settings::from_routing(&vendor(999, 600_000));
    assert!(configured.is_some());
    assert_eq!(
        native_mode("slot9925", &json!({"id":"slot9926","mode":"native"})),
        None
    );
    assert_eq!(
        native_mode("slot9925", &json!({"id":"slot9925","mode":"unknown"})),
        None
    );
    for (id, mode) in [("slot9925", "deepseek"), ("slot9926", "demo")] {
        let native = native_mode(id, &json!({"id": id, "mode":mode})).unwrap();
        assert!(!native);
        for_slot(id).native.set(native).unwrap();
        let stats = snapshot(id, 2, configured).await;
        assert_eq!(stats["capacity"], 32);
        assert_eq!(stats["timeout_ms"], 8_000);
        assert_eq!(stats["limit"], 2);
    }
}

async fn native_turn(id: &str, configured: Option<Settings>) -> Reply<Permit> {
    admit(key(id, 1), &parts(None), PROTO, None, configured, || {
        ready(Ok(key(id, 1)))
    })
    .await
    .map(|(_, permit)| permit)
}

#[tokio::test(start_paused = true)]
async fn zero_wait_admits_free_turns_but_never_enqueues_and_honors_prior_deadline() {
    let id = "slot9927";
    for_slot(id).native.set(true).unwrap();
    let configured = Settings::from_routing(&vendor(1, 0));
    let started = Instant::now();
    let active = native_turn(id, configured).await.unwrap();
    let busy = native_turn(id, configured).await.err().unwrap();
    assert_eq!(busy.status(), StatusCode::TOO_MANY_REQUESTS);
    assert_eq!(
        busy.extensions().get::<Rejected>().unwrap().0,
        Duration::ZERO
    );
    let stats = snapshot(id, 1, configured).await;
    assert_eq!(stats["waiting"], 0);
    assert_eq!(stats["timeout_ms"], 0);
    assert_eq!(stats["rejected"], 1);
    assert_eq!(stats["timed_out"], 0);
    drop(active);
    let expired = admit(
        key(id, 1),
        &parts(None),
        PROTO,
        Some(started),
        configured,
        || ready(Ok(key(id, 1))),
    )
    .await
    .err()
    .unwrap();
    assert_eq!(expired.status(), StatusCode::TOO_MANY_REQUESTS);
    assert_eq!(Instant::now(), started);
    assert_eq!(snapshot(id, 1, configured).await["timed_out"], 1);
    drop(native_turn(id, configured).await.unwrap());
}

#[tokio::test(start_paused = true)]
async fn policy_reload_affects_new_turns_and_snapshots_without_displacing_waiters() {
    let id = "slot9928";
    for_slot(id).native.set(true).unwrap();
    let old = Settings::from_routing(&vendor(1, 3_000));
    let new = Settings::from_routing(&vendor(2, 60));
    let active = native_turn(id, old).await.unwrap();
    let mut first = Box::pin(native_turn(id, old));
    assert!(poll!(&mut first).is_pending());
    let rejected = native_turn(id, old).await.err().unwrap();
    assert_eq!(rejected.status(), StatusCode::TOO_MANY_REQUESTS);
    let start = Instant::now();
    let mut next = Box::pin(native_turn(id, new));
    assert!(poll!(&mut next).is_pending());
    let stats = snapshot(id, 1, new).await;
    assert_eq!(stats["capacity"], 2);
    assert_eq!(stats["timeout_ms"], 60);
    assert_eq!(stats["waiting"], 2);
    assert_eq!(
        next.await.err().unwrap().status(),
        StatusCode::TOO_MANY_REQUESTS
    );
    assert_eq!(Instant::now(), start + Duration::from_millis(60));
    assert_eq!(snapshot(id, 1, new).await["waiting"], 1);
    assert!(poll!(&mut first).is_pending());
    drop(active);
    drop(first.await.unwrap());
    let defaulted = snapshot(id, 1, None).await;
    assert_eq!(defaulted["capacity"], CAPACITY);
    assert_eq!(defaulted["timeout_ms"], 8_000);
    assert_eq!(defaulted["running"], 0);
}

#[test]
fn private_turn_limits_require_one_canonical_bounded_number() {
    for value in ["4", "1", "12", "0", "13", "+1", "01", " 2", "1.0", "1,2"] {
        let mut h = HeaderMap::new();
        h.insert("x-orbit-turn-limit", HeaderValue::from_str(value).unwrap());
        assert_eq!(
            reported_limit(&h).is_some(),
            matches!(value, "4" | "1" | "12")
        );
        h.append("x-orbit-turn-limit", HeaderValue::from_static("2"));
        assert_eq!(reported_limit(&h), None);
    }
}

fn sample_target(id: &str) -> Arc<super::super::workers::ReadySlot> {
    Arc::new(super::super::workers::ReadySlot {
        worker: super::super::Worker::Cluster,
        id: id.to_owned(),
        since: Some(1),
        proxy_id: None,
    })
}

#[tokio::test(start_paused = true)]
async fn hardware_reports_do_not_raise_key_limits_or_preempt_inflight_requests() {
    let id = "slot9931";
    let target = sample_target(id);
    observe(&target, 12, Instant::now());
    assert!(!QUEUES.lock().contains_key(id));
    let active = turn(id, 2, None).await.unwrap();
    let before = Instant::now();
    tokio::time::advance(Duration::from_millis(1)).await;
    observe(&target, 12, Instant::now());
    observe(&target, 1, before);
    assert_eq!(snapshot(id, 2, None).await["limit"], 2);
    let mut group = Vec::new();
    for _ in 0..11 {
        group.push(turn(id, 0, None).await.unwrap());
    }
    let mut waiting = Box::pin(turn(id, 0, None));
    assert!(poll!(&mut waiting).is_pending());
    observe(&target, 1, Instant::now());
    assert_eq!(snapshot(id, 0, None).await["running"], 12);
    drop(group);
    assert!(poll!(&mut waiting).is_pending());
    drop(active);
    let last = waiting.await.unwrap();
    assert_eq!(snapshot(id, 0, None).await["limit"], 1);
    drop(target);
    assert_eq!(snapshot(id, 0, None).await["limit"], GUEST_LIMIT);
    drop(last);
}

#[tokio::test(start_paused = true)]
async fn short_lived_capacity_can_wake_the_existing_fifo_in_either_direction() {
    let id = "slot9932";
    let first = turn(id, 0, None).await.unwrap();
    let target = sample_target(id);
    observe(&target, 1, Instant::now());
    tokio::time::advance(RESOURCE_TTL - Duration::from_secs(1)).await;
    let second = turn(id, 0, None).await.unwrap();
    assert_eq!(snapshot(id, 0, None).await["guest_measured"], 0);
    observe(&target, 2, Instant::now());
    let mut wake = Box::pin(turn(id, 0, None));
    assert!(poll!(&mut wake).is_pending());
    observe(&target, 5, Instant::now());
    let third = wake.await.unwrap();
    assert_eq!(snapshot(id, 0, None).await["running"], 3);
    assert_eq!(snapshot(id, 0, None).await["limit"], 5);
    drop((first, second, third));
}
