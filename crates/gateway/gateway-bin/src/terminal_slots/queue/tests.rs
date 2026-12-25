use super::*;
use axum::{body::Body, extract::ConnectInfo};
use futures_util::poll;
use http::{Request, StatusCode};
use std::{future::ready, net::SocketAddr};

const FIRST: &str = "22222222-2211-47b1-8aaa-000000000001";
const OTHER: &str = "22222222-2211-47b1-8aaa-000000000002";
const PROTO: WireProtocol = WireProtocol::OpenAiChat;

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
    admit(key(slot, limit), &parts(session), PROTO, None, || {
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
    assert_eq!(snapshot(id, 1)["waiting"], 2);
    drop(active);
    assert!(poll!(&mut third).is_pending());
    assert!(poll!(&mut second).is_pending());
    drop(first);
    assert!(poll!(&mut third).is_pending());
    let admitted = second.await.unwrap();
    assert_eq!(snapshot(id, 1)["waiting"], 1);
    assert_eq!(snapshot(id, 1)["cancelled"], 1);
    drop(admitted);
    drop(third.await.unwrap());
    assert_eq!(snapshot(id, 1)["running"], 0);
}

#[tokio::test(start_paused = true)]
async fn sleeping_waiter_wakes_on_a_higher_limit_after_another_task_aborts() {
    let id = "slot9921";
    let current = turn(id, 1, None).await.unwrap();
    let cancelled = tokio::spawn(turn(id, 1, None));
    tokio::task::yield_now().await;
    let following = tokio::spawn(async move {
        let request = parts(None);
        admit(key(id, 1), &request, PROTO, None, || ready(Ok(key(id, 2)))).await
    });
    tokio::task::yield_now().await;
    assert_eq!(snapshot(id, 1)["waiting"], 2);
    cancelled.abort();
    assert!(cancelled.await.is_err());
    assert_eq!(snapshot(id, 1)["cancelled"], 1);
    assert_eq!(snapshot(id, 2)["limit"], 2);
    let (_, permit) = tokio::time::timeout(Duration::from_millis(50), following)
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    assert_eq!(snapshot(id, 2)["running"], 2);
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
    let stats = snapshot(id, 3);
    assert_eq!(stats["running"], 2);
    assert_eq!(stats["waiting"], 2);
    assert!(stats.as_object().unwrap().values().all(|n| n.is_u64()));
    assert_eq!(stats.as_object().unwrap().len(), 9);
    drop(current);
    assert!(poll!(&mut later).is_pending());
    let next = same.await.unwrap();
    assert!(poll!(&mut later).is_pending());
    drop(next);
    drop(later.await.unwrap());
    drop((other, independent));
    assert_eq!(snapshot(id, 3)["waiting"], 0);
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
    assert_eq!(snapshot(id, 2)["running"], 0);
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
    let mut first = Box::pin(admit(key(id, 4), &request, PROTO, None, || {
        ready(Ok(key(id, 4)))
    }));
    assert!(poll!(&mut first).is_pending());
    initial.bind_response(&parts(Some(FIRST)).headers);
    let request2 = alias("x-conversation-id");
    let mut second = Box::pin(admit(key(id, 4), &request2, PROTO, None, || {
        ready(Ok(key(id, 4)))
    }));
    let mut direct = Box::pin(turn(id, 4, Some(FIRST)));
    assert!(poll!(&mut second).is_pending());
    assert!(poll!(&mut direct).is_pending());
    let parallel = turn(id, 4, Some("conv-2")).await.unwrap();
    assert_eq!(snapshot(id, 4)["waiting"], 3);
    drop(initial);
    let (_, held) = first.await.unwrap();
    assert!(poll!(&mut second).is_pending());
    drop(held);
    drop(second.await.unwrap());
    drop(direct.await.unwrap());
    drop(parallel);
    assert_eq!(snapshot(id, 4)["running"], 0);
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
        let stats = snapshot(id, limit);
        assert_eq!(stats["key_limit"], limit);
        assert_eq!(stats["limit"], 4);
        assert_eq!(stats["capacity"], CAPACITY);
        assert_eq!(stats["waiting"], CAPACITY);
        assert_eq!(stats["rejected"], 1);
        let error = waiters.pop().unwrap().await.err().unwrap();
        assert_eq!(error.status(), StatusCode::TOO_MANY_REQUESTS);
        assert_eq!(snapshot(id, limit)["timed_out"], 1);
        drop(waiters);
        assert_eq!(snapshot(id, limit)["waiting"], 0);
        assert_eq!(snapshot(id, limit)["cancelled"], CAPACITY - 1);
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
        || async {
            tokio::time::sleep(Duration::from_secs(2)).await;
            Ok(key(id, 1))
        },
    ));
    assert!(poll!(&mut slow).is_pending());
    drop(active);
    let error = slow.await.err().unwrap();
    assert_eq!(error.status(), StatusCode::TOO_MANY_REQUESTS);
    assert_eq!(Instant::now(), deadline);
    assert_eq!(snapshot(id, 1)["timed_out"], 1);
    assert_eq!(snapshot(id, 1)["running"], 0);
    drop(turn(id, 1, None).await.unwrap());
}

#[tokio::test(start_paused = true)]
async fn queued_credentials_must_still_match_the_original_key_and_scope() {
    let id = "slot9916";
    let request = parts(None);
    for new_slot in [id, "slot9917"] {
        let active = turn(id, 1, None).await.unwrap();
        let mut queued = Box::pin(admit(key(id, 1), &request, PROTO, None, || {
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
        assert_eq!(snapshot(id, 1)["running"], 0);
        assert_eq!(snapshot(id, 1)["waiting"], 0);
    }
}

#[tokio::test(start_paused = true)]
async fn latest_lower_limit_is_respected_before_dispatch() {
    let id = "slot9918";
    let first = turn(id, 2, None).await.unwrap();
    let second = turn(id, 2, None).await.unwrap();
    let request = parts(None);
    let mut lowered = Box::pin(admit(key(id, 2), &request, PROTO, None, || {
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
        let res = admit(key(id, 1), &req, PROTO, None, || ready(Ok(key(id, 1)))).await;
        assert!(res.err().unwrap().status().is_client_error());
    }
    assert!(!QUEUES.lock().contains_key(id));
}
