//! Exercises the real ingress gate with an in-memory key store and no worker.
use super::*;
use crate::handover::GatewayRole;
use axum::{body::Body, extract::ConnectInfo};
use gateway_store::{BillingDelta, LogSink, UsageLogRow};
use gateway_upstream::{AgentSessionClient, ClusterDirectDialer, PriceCatalog};
use scheduler_core::SchedulerEngine;
use std::{
    net::SocketAddr,
    sync::atomic::{AtomicUsize, Ordering},
};

#[derive(Default)]
struct TestAuth {
    credential: Mutex<Option<ApiKeyAuthRecord>>,
    rpm: AtomicUsize,
}

#[async_trait::async_trait]
impl AuthStore for TestAuth {
    async fn authenticate_api_key(
        &self,
        token: &str,
    ) -> Result<Option<ApiKeyAuthRecord>, StoreError> {
        assert_eq!(token, "local-test-token");
        Ok(self.credential.lock().unwrap().clone())
    }

    async fn check_and_incr_rpm(
        &self,
        _: &str,
        _: u32,
        now: u64,
    ) -> Result<RpmCheckResult, StoreError> {
        self.rpm.fetch_add(1, Ordering::SeqCst);
        Ok(RpmCheckResult::allowed_unlimited(now))
    }

    async fn acquire_concurrency(&self, _: &str, _: u32) -> Result<ConcurrencyPermit, StoreError> {
        panic!("the separate concurrency step belongs to the caller")
    }

    async fn record_billing_delta(&self, _: BillingDelta) -> Result<(), StoreError> {
        panic!("admission must not bill an inference")
    }
}

fn gateway(auth_dyn: Arc<dyn AuthStore>) -> GatewayDataPlane {
    use gateway_risk::{CragLicenseVerdict, CragLicenseVerifier, NoopPreDispatchGate};
    use gateway_store::{
        ApiEndpointRecord, DrainStats, FleetSnapshotStore, InflightMeta, RequestAttemptRow,
        RequestDebugRow, RoutingSnapshot, StoreError, VmRuntimeRecord,
    };
    use gateway_upstream::{ApiDirectClient, CragUdsClient, FailoverRunner};
    use std::path::Path;

    struct StubFleet;
    impl FleetSnapshotStore for StubFleet {
        fn routing(&self) -> Arc<RoutingSnapshot> {
            Arc::new(RoutingSnapshot::default())
        }
        fn get_vm(&self, _: &str) -> Option<Arc<VmRuntimeRecord>> {
            None
        }
        fn list_vms(&self) -> Vec<Arc<VmRuntimeRecord>> {
            vec![]
        }
        fn get_api_endpoint(&self, _: &str) -> Option<Arc<ApiEndpointRecord>> {
            None
        }
        fn list_api_endpoints(&self) -> Vec<Arc<ApiEndpointRecord>> {
            vec![]
        }
        fn read_token_cached(&self, _: &Path) -> Result<Arc<str>, StoreError> {
            Err(StoreError::NotFound("none".into()))
        }
    }

    struct AllowLicense;
    impl CragLicenseVerifier for AllowLicense {
        fn check_slot(&self, _: &Path, _: &VmRuntimeRecord, _: i64) -> CragLicenseVerdict {
            CragLicenseVerdict::Allowed
        }
    }

    struct TestSink;
    #[async_trait::async_trait]
    impl LogSink for TestSink {
        fn enqueue_usage(&self, _: UsageLogRow) {
            panic!("a queued request must not write usage")
        }
        fn enqueue_attempt(&self, _: RequestAttemptRow) {}
        fn enqueue_debug(&self, _: RequestDebugRow) {}
        fn mark_inflight(&self, _: &str, _: &InflightMeta) {}
        fn clear_inflight(&self, _: &str) {}
        async fn drain(&self, _: std::time::Duration) -> Result<DrainStats, StoreError> {
            Ok(DrainStats::default())
        }
    }

    let engine = Arc::new(SchedulerEngine::new(
        scheduler_core::EngineOptions::default(),
    ));
    let fleet: Arc<dyn FleetSnapshotStore> = Arc::new(StubFleet);
    let sink_dyn: Arc<dyn LogSink> = Arc::new(TestSink);
    let crag = Arc::new(CragUdsClient::new(
        std::env::temp_dir(),
        fleet.clone(),
        Arc::new(AllowLicense),
    ));
    let failover = Arc::new(FailoverRunner::new(
        engine.clone(),
        auth_dyn.clone(),
        fleet.clone(),
        sink_dyn.clone(),
        Arc::new(NoopPreDispatchGate),
        crag.clone(),
        Arc::new(ApiDirectClient::default()),
    ));
    GatewayDataPlane {
        engine,
        auth_store: auth_dyn,
        fleet_store: fleet,
        pre_dispatch: Arc::new(NoopPreDispatchGate),
        failover,
        log_sink: sink_dyn,
        agent_sessions: Arc::new(AgentSessionClient::new(crag)),
        price_catalog: Arc::new(PriceCatalog::new()),
        direct_dialer: Arc::new(ClusterDirectDialer::default()),
        observability: None,
    }
}

#[tokio::test(start_paused = true)]
async fn terminal_wait_rechecks_original_token_and_charges_rpm_only_on_success() {
    let key = ApiKeyAuthRecord {
        id: "key_terminal_slot9920".into(),
        key_hash: "before-rotation".into(),
        status: "active".into(),
        tier_policy: Some(serde_json::json!({"access_mode":"scoped","platforms":[]})),
        max_concurrency: Some(1),
        rpm: 15,
        ..Default::default()
    };
    let auth = Arc::new(TestAuth::default());
    let dp = gateway(auth.clone());
    let handover = Arc::new(HandoverCoordinator::new(GatewayRole::Leader, None));
    let (parts, _) = http::Request::post("/v1/messages")
        .extension(ConnectInfo("127.0.0.1:4142".parse::<SocketAddr>().unwrap()))
        .header("host", "127.0.0.1:8080")
        .header("x-api-key", "local-test-token")
        .body(Body::empty())
        .unwrap()
        .into_parts();
    let gate = || {
        authenticate_and_gate_quota_inner(
            &dp,
            None,
            &parts.headers,
            &parts.uri,
            WireProtocol::OpenAiChat,
            true,
            Some((
                &handover,
                tokio::time::Instant::now() + std::time::Duration::from_secs(30),
                "test deadline".to_owned(),
            )),
            // The original verification may have happened at an earlier middleware.
            Some(key.clone()),
            KeyOperation::Other,
            Some(("test-ingress", &parts)),
            None,
        )
    };

    let disabled = ApiKeyAuthRecord {
        status: "disabled".into(),
        ..key.clone()
    };
    let expired = ApiKeyAuthRecord {
        expires_at: Some("2001-01-01T00:00:00Z".into()),
        ..key.clone()
    };
    let exhausted = ApiKeyAuthRecord {
        quota_requests: 1,
        quota_requests_used: 1,
        ..key.clone()
    };
    let unbound = ApiKeyAuthRecord {
        tier_policy: None,
        ..key.clone()
    };
    for (fresh, expected) in [
        (None, 401),
        (Some(disabled), 403),
        (Some(expired), 403),
        (Some(exhausted), 429),
        (Some(unbound), 403),
        (Some(key.clone()), 200),
    ] {
        *auth.credential.lock().unwrap() = Some(key.clone());
        let active = gate().await.unwrap();
        let count = auth.rpm.load(Ordering::SeqCst);
        let mut waiting = Box::pin(gate());
        assert!(futures_util::poll!(&mut waiting).is_pending());
        assert_eq!(auth.rpm.load(Ordering::SeqCst), count);
        *auth.credential.lock().unwrap() = fresh;
        drop(active);
        let result = waiting.await;
        if expected == 200 {
            assert!(result.is_ok());
            assert_eq!(auth.rpm.load(Ordering::SeqCst), count + 1);
        } else {
            assert_eq!(result.err().unwrap().status().as_u16(), expected);
            assert_eq!(auth.rpm.load(Ordering::SeqCst), count);
        }
    }
}

#[tokio::test]
async fn terminal_count_endpoints_use_the_scoped_read_only_gate_and_no_backend() {
    use crate::proxy::{GatewayHttpState, build_gateway_router};
    use tower::ServiceExt;

    let key = ApiKeyAuthRecord {
        id: "key_terminal_slot9944".into(),
        status: "active".into(),
        tier_policy: Some(serde_json::json!({"access_mode":"scoped","platforms":[]})),
        max_concurrency: Some(1),
        rpm: 1,
        ..Default::default()
    };
    let auth = Arc::new(TestAuth::default());
    let handover = Arc::new(HandoverCoordinator::new(GatewayRole::Leader, None));
    let router = build_gateway_router(GatewayHttpState::new(handover, Some(gateway(auth.clone()))));
    *auth.credential.lock().unwrap() = Some(key.clone());
    let paths = [
        "/messages/count_tokens",
        "/v1/messages/count_tokens?beta=true",
        "/responses/input_tokens",
        "/v1/responses/input_tokens",
    ];
    let request = |path: &str| {
        let data = if path.ends_with("/input_tokens") {
            r#"{"model":"sonnet","input":"你好"}"#
        } else {
            r#"{"model":"sonnet","messages":[{"role":"user","content":"你好"}]}"#
        };
        http::Request::post(path)
            .extension(ConnectInfo("127.0.0.1:4133".parse::<SocketAddr>().unwrap()))
            .header("host", "127.0.0.1:8787")
            .header("x-api-key", "local-test-token")
            .header("content-type", "application/json")
            .body(Body::from(data))
            .unwrap()
    };
    for path in paths {
        let res = router.clone().oneshot(request(path)).await.unwrap();
        assert_eq!(res.status(), 200, "{path}");
        assert_eq!(res.headers()["x-token-count-mode"], "local");
    }
    for (header, value, expected) in [
        ("x-forwarded-for", "192.0.2.42", 403),
        ("x-vm2api-pool", "other", 403),
        ("content-length", "33554433", 413),
    ] {
        let mut req = request(paths[0]);
        req.headers_mut()
            .insert(header, HeaderValue::from_static(value));
        let res = router.clone().oneshot(req).await.unwrap();
        assert_eq!(res.status(), expected, "{header}");
    }
    let mut disabled = key.clone();
    disabled.status = "disabled".into();
    let mut unbound = key.clone();
    unbound.tier_policy = None;
    let mut exhausted = key.clone();
    exhausted.quota_requests = 1;
    exhausted.quota_requests_used = 1;
    for (credential, expected) in [
        (Some(disabled), 403),
        (Some(unbound), 403),
        (Some(exhausted), 429),
        (None, 401),
    ] {
        *auth.credential.lock().unwrap() = credential;
        let res = router.clone().oneshot(request(paths[3])).await.unwrap();
        assert_eq!(res.status(), expected);
    }
    assert_eq!(auth.rpm.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn terminal_self_service_preserves_scope_rate_and_exhausted_read_access() {
    use crate::proxy::{GatewayHttpState, build_gateway_router};
    use tower::ServiceExt;
    let auth = Arc::new(TestAuth::default());
    let handover = Arc::new(HandoverCoordinator::new(GatewayRole::Leader, None));
    let router = build_gateway_router(GatewayHttpState::new(handover, Some(gateway(auth.clone()))));
    let mut key = ApiKeyAuthRecord {
        id: "key_terminal_slot9928".into(),
        status: "quota_exhausted".into(),
        tier_policy: Some(serde_json::json!({"access_mode":"scoped","platforms":[]})),
        max_concurrency: Some(3),
        quota_requests: 2,
        quota_requests_used: 2,
        ..Default::default()
    };
    *auth.credential.lock().unwrap() = Some(key.clone());
    let call = |uri: &str, header: &str| {
        let request = http::Request::get(uri)
            .extension(ConnectInfo("127.0.0.1:4142".parse::<SocketAddr>().unwrap()))
            .header("host", "127.0.0.1:8787")
            .header("x-api-key", "local-test-token")
            .header(header, "other")
            .body(Body::empty())
            .unwrap();
        router.clone().oneshot(request)
    };
    for (path, expected) in [
        ("/v1/me/quota", "api_key_quota"),
        ("/v1/me/usage?limit=2&tz=Asia%2FShanghai", "api_key_usage"),
    ] {
        let resp = call(path, "x-client-tag").await.unwrap();
        assert_eq!(resp.status(), 200);
        let body = axum::body::to_bytes(resp.into_body(), 32768).await.unwrap();
        let value: serde_json::Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(value["object"], expected);
        assert!(!String::from_utf8_lossy(&body).contains("local-test-token"));
        if expected == "api_key_quota" {
            assert_eq!(value["accepting"], false);
        } else {
            for period in ["today", "7d", "30d"] {
                assert!(value["periods"][period].is_object());
            }
        }
        for deny in ["x-forwarded-for", "x-vm2api-pool"] {
            assert_eq!(call(path, deny).await.unwrap().status(), 403);
        }
    }
    assert_eq!(
        call("/v1/me/usage?before=bogus", "x-client-tag")
            .await
            .unwrap()
            .status(),
        400
    );
    assert_eq!(
        call("/v1/usage?platform=nonexistent", "x-client-tag")
            .await
            .unwrap()
            .status(),
        400
    );
    assert_eq!(
        call("/v1/usage?platform=codex", "x-client-tag")
            .await
            .unwrap()
            .status(),
        403
    );
    key.status = "disabled".into();
    *auth.credential.lock().unwrap() = Some(key.clone());
    assert_eq!(
        call("/v1/me/usage", "x-client-tag").await.unwrap().status(),
        401
    );
    key.tier_policy = None;
    key.status = "active".into();
    *auth.credential.lock().unwrap() = Some(key);
    assert_eq!(
        call("/v1/me/quota", "x-client-tag").await.unwrap().status(),
        403
    );
    assert_eq!(auth.rpm.load(Ordering::SeqCst), 0);
}

#[path = "../terminal_ws/loopback.rs"]
mod websocket;
