//! Native slots skip the ordinary failover runner, but use its exact inbound
//! client gate. This is independent of the guest's per-plan turn limits.
use super::{ApiKeyAuthRecord, Bytes, Parts, Response, StatusCode, failure, invalid, unavailable};
use crate::proxy::rendered_to_axum_response;
use axum::{Json, response::IntoResponse};
use compact_str::CompactString;
use gateway_ir::{CanonicalStreamError, WireProtocol};
use gateway_proto::{
    inbound::is_claude_desktop_connection_probe, wire::error_localize::write_error_as_with_details,
};
use gateway_risk::{
    ClaudeAdmissionCheck, ClaudeAdmissionOutcome, PreDispatchGate, desktop_probe_response,
    unpooled_claude_admission_active,
};
use gateway_store::RoutingSnapshot;
use gateway_upstream::{
    InboundEndpointKind, classify_model_family_and_virtual_pool, is_panel_diagnostics_request,
};
use http::{HeaderValue, header};
use scheduler_proto::ModelFamily;
use serde_json::Value;
use std::sync::Arc;

#[derive(Clone)]
pub(crate) struct Policy {
    pub(super) kind: InboundEndpointKind,
    pub(super) routing: Arc<RoutingSnapshot>,
    gate: Arc<dyn PreDispatchGate>,
    request_id: CompactString,
    active: bool,
}

impl Policy {
    pub(crate) fn new(
        gate: Arc<dyn PreDispatchGate>,
        routing: Arc<RoutingSnapshot>,
        request_id: CompactString,
        kind: InboundEndpointKind,
    ) -> Self {
        let active = unpooled_claude_admission_active(&routing.raw);
        Self {
            kind,
            routing,
            gate,
            request_id,
            active,
        }
    }

    fn needs_body(&self, parts: &Parts, raw: &[u8]) -> bool {
        // Only the caller's cache points count here. The CLI will choose its
        // own later, after the guest has removed the original hints. An ASCII
        // field name can also be written with JSON Unicode escapes.
        static CACHE: std::sync::LazyLock<regex::bytes::Regex> = std::sync::LazyLock::new(|| {
            regex::bytes::Regex::new(r#""cache_control"|\\u00"#).expect("cache field filter")
        });
        // This is a cheap negative filter, never evidence of client identity.
        self.active
            || (self.kind == InboundEndpointKind::AnthropicMessages
                && (CACHE.is_match(raw)
                    || parts.headers.get_all(header::USER_AGENT).iter().any(|ua| {
                        ua.to_str().is_ok_and(|v| {
                            v.trim_start().starts_with("Mozilla/5.0 ")
                                && v.contains("Claude/")
                                && v.contains("Electron/")
                        })
                    })))
    }

    pub(super) async fn inference(
        &self,
        key: &ApiKeyAuthRecord,
        parts: &Parts,
        raw: &Bytes,
        model: &str,
    ) -> Option<Response> {
        if !self.needs_body(parts, raw) {
            return None;
        }
        if raw.len() <= 128 * 1024 {
            return self.inspect(key, parts, raw, model);
        }
        // Keep the upload reservation (in Parts) alive while parsing a large
        // body, even if the HTTP caller disconnects on another runtime thread.
        let (policy, key, parts, raw, model) = (
            self.clone(),
            key.clone(),
            parts.clone(),
            raw.clone(),
            model.to_owned(),
        );
        tokio::task::spawn_blocking(move || policy.inspect(&key, &parts, &raw, &model))
            .await
            .unwrap_or_else(|_| Some(unavailable()))
    }

    /// Also called inside the count_tokens blocking task. The DOM is scoped to
    /// this check, before materialization, billing, or a guest request.
    pub(super) fn check(
        &self,
        key: &ApiKeyAuthRecord,
        parts: &Parts,
        raw: &[u8],
        model: &str,
    ) -> Option<Response> {
        if !self.needs_body(parts, raw) {
            return None;
        }
        self.inspect(key, parts, raw, model)
    }

    fn inspect(
        &self,
        key: &ApiKeyAuthRecord,
        parts: &Parts,
        raw: &[u8],
        model: &str,
    ) -> Option<Response> {
        let Ok(body @ Value::Object(_)) = serde_json::from_slice(raw) else {
            return Some(invalid());
        };
        let messages = self.kind == InboundEndpointKind::AnthropicMessages;
        if messages
            && let Some(fields) = body.as_object()
            && let Err(error) =
                gateway_proto::wire::anthropic::validate_inbound_anthropic_cache_controls(fields)
        {
            let gateway_proto::wire::WireError::InvalidRequest(message) = error else {
                return Some(invalid());
            };
            let mut response = crate::proxy::localized_error_response(
                WireProtocol::Anthropic,
                400,
                "invalid_request_error",
                message,
            );
            response
                .headers_mut()
                .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
            return Some(response);
        }
        if is_panel_diagnostics_request(key, &parts.headers) {
            return None;
        }
        let claude = matches!(
            classify_model_family_and_virtual_pool(&self.kind, model),
            Some((ModelFamily::Claude, _))
        );
        if self.active {
            let result = self.gate.evaluate_claude_admission(&ClaudeAdmissionCheck {
                headers: &parts.headers,
                body: &body,
                raw_body: raw,
                method: parts.method.as_str(),
                path: parts.uri.path(),
                routing_raw: &self.routing.raw,
                is_master_key: key.is_master_session()
                    || key.role.eq_ignore_ascii_case("master")
                    || key.id == "__master__",
                // Terminal keys grant no ordinary platform/pool membership.
                resolved_pool_id: None,
                is_anthropic_model: claude,
                is_count_tokens: self.kind == InboundEndpointKind::AnthropicCountTokens,
                panel_diagnostics: false,
                request_id: &self.request_id,
            });
            match result {
                ClaudeAdmissionOutcome::Rejected {
                    http_status,
                    code,
                    message,
                    body,
                    final_state,
                    ..
                } => {
                    tracing::info!(request_id = %self.request_id, final_state, error_code = %code, http_status, "terminal client admission denied");
                    let protocol = self.kind.wire_protocol();
                    let mut response = if protocol == WireProtocol::Anthropic {
                        (
                            StatusCode::from_u16(http_status).unwrap_or(StatusCode::FORBIDDEN),
                            Json(body),
                        )
                            .into_response()
                    } else {
                        let error = CanonicalStreamError {
                            code,
                            message,
                            status: http_status,
                            retryable: false,
                            is_context_length_exceeded: false,
                        };
                        rendered_to_axum_response(write_error_as_with_details(
                            protocol,
                            &error,
                            body.pointer("/error/details"),
                        ))
                    };
                    response
                        .headers_mut()
                        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
                    return Some(response);
                }
                ClaudeAdmissionOutcome::DesktopProbeAck { body } if messages => {
                    return Some(self.probe(body));
                }
                ClaudeAdmissionOutcome::NotApplicable => {
                    // A configured gate must not silently disappear on an unwired runner.
                    return Some(failure(
                        StatusCode::SERVICE_UNAVAILABLE,
                        "client_admission_unavailable",
                        "客户端准入检查暂不可用。",
                    ));
                }
                ClaudeAdmissionOutcome::Allowed { .. }
                | ClaudeAdmissionOutcome::DesktopProbeAck { .. } => {}
            }
        }
        // The common runner also recognizes this probe when policy is off.
        // A version rejection from the shared engine must take precedence.
        if messages && claude && is_claude_desktop_connection_probe(&parts.headers, &body) {
            return Some(self.probe(desktop_probe_response(&self.request_id, body.get("model"))));
        }
        None
    }

    fn probe(&self, body: Value) -> Response {
        tracing::debug!(request_id = %self.request_id, "terminal desktop connection probe");
        ([(header::CACHE_CONTROL, "no-store")], Json(body)).into_response()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::terminal_slots::payload;
    use axum::{body::to_bytes, extract::ConnectInfo};
    use gateway_risk::{
        PreDispatchDecision, PreDispatchInput, RiskError,
        client_release_guard::{
            VersionGateAction, client_version_outdated_error, evaluate_client_version_gate,
        },
    };
    use http::Request;
    use serde_json::json;
    use std::{
        net::SocketAddr,
        sync::atomic::{AtomicUsize, Ordering},
    };

    struct TestGate<F>(F, Arc<AtomicUsize>);

    #[async_trait::async_trait]
    impl<F> PreDispatchGate for TestGate<F>
    where
        F: Fn(&ClaudeAdmissionCheck<'_>) -> ClaudeAdmissionOutcome + Send + Sync,
    {
        async fn evaluate(
            &self,
            _: &PreDispatchInput<'_>,
        ) -> Result<PreDispatchDecision, RiskError> {
            panic!("must not run account-dependent checks on a terminal key")
        }
        fn evaluate_claude_admission(
            &self,
            c: &ClaudeAdmissionCheck<'_>,
        ) -> ClaudeAdmissionOutcome {
            self.1.fetch_add(1, Ordering::Relaxed);
            assert_eq!(c.method, "POST");
            assert_eq!(c.request_id, "req_test");
            assert!(!c.is_master_key && !c.panel_diagnostics);
            assert!(c.resolved_pool_id.is_none());
            assert_eq!(
                &serde_json::from_slice::<Value>(c.raw_body).unwrap(),
                c.body
            );
            (self.0)(c)
        }
    }

    fn key() -> ApiKeyAuthRecord {
        ApiKeyAuthRecord {
            id: "key_terminal_slot77".into(),
            role: "admin".into(),
            status: "active".into(),
            ..Default::default()
        }
    }
    fn fixture(
        path: &str,
        compatibility: Value,
        f: impl Fn(&ClaudeAdmissionCheck<'_>) -> ClaudeAdmissionOutcome + Send + Sync + 'static,
    ) -> (Policy, Parts, Arc<AtomicUsize>) {
        let parts = Request::post(path)
            .header(header::HOST, "localhost:8787")
            .extension(ConnectInfo("127.0.0.1:4142".parse::<SocketAddr>().unwrap()))
            .body(())
            .unwrap()
            .into_parts()
            .0;
        let calls = Arc::new(AtomicUsize::new(0));
        let policy = Policy::new(
            Arc::new(TestGate(f, calls.clone())),
            Arc::new(RoutingSnapshot {
                raw: json!({"compatibility":compatibility}),
                ..Default::default()
            }),
            "req_test".into(),
            payload::endpoint(&parts.method, parts.uri.path()).unwrap(),
        );
        (policy, parts, calls)
    }

    fn allowed() -> ClaudeAdmissionOutcome {
        ClaudeAdmissionOutcome::Allowed {
            restricted: false,
            client_class: None,
            relay_accepted: false,
        }
    }
    fn version_gate(mode: &str) -> Value {
        json!({"client_version_gate":{"enabled":true,"mode":mode,"reject_unknown_version":true}})
    }
    // Exercise the real release decision and error encoder with an offline snapshot.
    fn unknown_client(check: &ClaudeAdmissionCheck<'_>) -> ClaudeAdmissionOutcome {
        let decision = evaluate_client_version_gate(
            &Default::default(),
            check.body,
            check.routing_raw,
            &Default::default(),
            0,
            false,
        );
        if decision.action == VersionGateAction::Shadow {
            return allowed();
        }
        assert_eq!(decision.action, VersionGateAction::Reject);
        let err = client_version_outdated_error(&decision);
        ClaudeAdmissionOutcome::Rejected {
            http_status: err.status,
            code: err.code().into(),
            message: err.message().into(),
            body: err.body,
            final_state: "client_version_outdated",
            relay_reject: None,
        }
    }
    async fn json_body(response: Response, status: u16) -> Value {
        assert_eq!(response.status(), status);
        assert_eq!(response.headers()[header::CACHE_CONTROL], "no-store");
        serde_json::from_slice(&to_bytes(response.into_body(), 8192).await.unwrap()).unwrap()
    }
    fn probe_parts(parts: &mut Parts) -> Bytes {
        parts.headers.insert(
            header::USER_AGENT,
            HeaderValue::from_static("Mozilla/5.0 Electron/41.0.0 Claude/1.0.0"),
        );
        parts
            .headers
            .insert("anthropic-version", HeaderValue::from_static("2023-06-01"));
        Bytes::from_static(br#"{"model":"claude-sonnet-4-6","max_tokens":1,"messages":[{"role":"user","content":"."}]}"#)
    }

    #[tokio::test]
    async fn public_cache_rules_run_before_native_hint_removal_only_on_messages() {
        let hour = json!({"type":"ephemeral","ttl":"1h","scope":"global"});
        let short = json!({"type":"ephemeral"});
        let (policy, parts, calls) = fixture("/messages", json!({}), |_| panic!());
        let raw = json!({
            "tools":[{"name":"Read","cache_control":hour,"input_schema":{"cache_control":"not-a-hint"}}],
            "system":[{"type":"text","text":"example","cache_control":hour}],
            "messages":[{"role":"user","content":[
                {"type":"tool_result","content":[{"type":"text","text":"ok","cache_control":short}]},
                {"type":"text","text":"continue","cache_control":short}
            ]}]
        });
        assert!(
            policy
                .check(&key(), &parts, raw.to_string().as_bytes(), "sonnet")
                .is_none()
        );
        let mut too_many = raw.clone();
        too_many["cache_control"] = short.clone();
        let mut inverted = raw.clone();
        inverted["tools"][0]["cache_control"] = short.clone();
        for body in [too_many, inverted] {
            let text = body.to_string();
            for input in [
                text.clone(),
                text.replace("cache_control", r#"cache\u005fcontrol"#),
            ] {
                let raw = Bytes::from(input);
                let response = policy
                    .inference(&key(), &parts, &raw, "sonnet")
                    .await
                    .unwrap();
                let body = json_body(response, 400).await;
                assert_eq!(body["error"]["type"], "invalid_request_error");
            }
        }
        assert_eq!(calls.load(Ordering::SeqCst), 0);
        let (chat, parts, _) = fixture("/chat/completions", json!({}), |_| panic!());
        assert!(!chat.needs_body(&parts, b"cache_control"));
    }

    #[test]
    fn active_policies_are_exactly_the_unpooled_engine_switches() {
        for (compat, active) in [
            (json!({}), false),
            (json!({"count_tokens":true}), false),
            (json!({"claude_code_only":true}), true),
            (json!({"claude_client_policy":"claude_code_or_omp"}), true),
            (json!({"blocked_clients":{"openclaw":true}}), true),
            (json!({"blocked_clients":{"t3_code":true}}), true),
            (version_gate("shadow"), true),
        ] {
            let (policy, parts, _) = fixture("/v1/messages", compat, |_| allowed());
            assert_eq!(policy.needs_body(&parts, b"{}"), active);
        }
    }

    #[tokio::test]
    async fn disabled_policy_acknowledges_only_a_real_probe_shape() {
        let (policy, mut parts, calls) = fixture("/messages", json!({}), |_| panic!());
        let raw = probe_parts(&mut parts);
        let value = json_body(
            policy
                .inference(&key(), &parts, &raw, "claude-sonnet-4-6")
                .await
                .unwrap(),
            200,
        )
        .await;
        assert_eq!(value["id"], "msg_probe_req_test");
        assert_eq!(value["model"], "claude-sonnet-4-6");
        assert_eq!(value["content"][0]["text"], "OK");
        assert_eq!(value["usage"], json!({"input_tokens":0,"output_tokens":0}));
        for (key_name, value) in [
            ("tools", json!([])),
            ("stream", json!(true)),
            ("max_tokens", json!(2)),
        ] {
            let mut body: Value = serde_json::from_slice(&raw).unwrap();
            body[key_name] = value;
            assert!(
                policy
                    .check(
                        &key(),
                        &parts,
                        &serde_json::to_vec(&body).unwrap(),
                        "claude-sonnet-4-6"
                    )
                    .is_none()
            );
        }
        parts.headers.remove("anthropic-version");
        assert!(
            policy
                .check(&key(), &parts, &raw, "claude-sonnet-4-6")
                .is_none()
        );
        assert_eq!(calls.load(Ordering::Relaxed), 0);
    }

    #[tokio::test]
    async fn configured_gate_precedes_probe_and_a_pin_alone_is_not_diagnostics() {
        let (policy, mut parts, calls) = fixture("/v1/messages", version_gate("enforce"), |c| {
            assert_eq!(c.headers["x-kin-pin-vm"], "test");
            assert!(c.is_anthropic_model && !c.is_count_tokens);
            unknown_client(c)
        });
        let raw = probe_parts(&mut parts);
        parts
            .headers
            .insert("x-kin-pin-vm", HeaderValue::from_static("test"));
        let value = json_body(
            policy
                .check(&key(), &parts, &raw, "claude-sonnet-4-6")
                .unwrap(),
            403,
        )
        .await;
        assert_eq!(value["error"]["code"], "client_version_outdated");
        assert_eq!(
            value["error"]["details"]["reason"],
            "unknown_client_version"
        );
        let mut master = key();
        master.id = "__master__".into();
        assert!(
            policy
                .check(&master, &parts, &raw, "claude-sonnet-4-6")
                .is_none()
        );
        assert_eq!(calls.load(Ordering::Relaxed), 1);
    }

    #[tokio::test]
    async fn ack_is_local_only_for_messages_and_the_gate_is_not_repeated() {
        for path in ["/v1/messages", "/responses", "/chat/completions"] {
            let (policy, mut parts, calls) =
                fixture(path, json!({"claude_code_only":true}), |_| {
                    ClaudeAdmissionOutcome::DesktopProbeAck {
                        body: json!({"id":"from-shared-engine"}),
                    }
                });
            let raw = probe_parts(&mut parts);
            let response = policy
                .inference(&key(), &parts, &raw, "claude-sonnet-4-6")
                .await;
            if path == "/v1/messages" {
                assert_eq!(
                    json_body(response.unwrap(), 200).await["id"],
                    "from-shared-engine"
                );
            } else {
                assert!(response.is_none());
            }
            assert_eq!(calls.load(Ordering::Relaxed), 1);
        }
    }

    #[tokio::test]
    async fn counts_preserve_model_acl_and_only_anthropic_uses_count_gate() {
        for path in ["/messages/count_tokens", "/v1/responses/input_tokens"] {
            let (policy, parts, calls) = fixture(path, version_gate("enforce"), move |c| {
                assert_eq!(c.path, path);
                assert!(c.is_anthropic_model);
                assert_eq!(c.is_count_tokens, path.ends_with("count_tokens"));
                unknown_client(c)
            });
            let raw = if path.ends_with("count_tokens") {
                Bytes::from_static(
                    br#"{"model":"sonnet","messages":[{"role":"user","content":"hi"}]}"#,
                )
            } else {
                Bytes::from_static(br#"{"model":"sonnet","input":"hi"}"#)
            };
            let mut denied = key();
            denied.allowed_models = vec!["opus".into()];
            let resp = payload::count(denied, parts.clone(), raw.clone(), policy.clone()).await;
            assert_eq!(
                json_body(resp, 403).await["error"]["code"],
                "model_disabled"
            );
            assert_eq!(calls.load(Ordering::Relaxed), 0);
            let resp = payload::count(key(), parts, raw, policy).await;
            let error = json_body(resp, 403).await;
            assert_eq!(error["error"]["code"], "client_version_outdated");
            assert_eq!(
                error["error"]["details"]["reason"],
                "unknown_client_version"
            );
            assert_eq!(calls.load(Ordering::Relaxed), 1);
        }
    }

    #[tokio::test]
    async fn shadow_and_large_body_preserve_original_bytes_headers_and_wire() {
        let raw = Bytes::from(format!(
            r#"{{ "model" : "opus[1m]", "input" : "{}" }}"#,
            "a".repeat(140_000)
        ));
        let expected = raw.clone();
        let (policy, mut parts, calls) =
            fixture("/v1/responses?test=1", version_gate("shadow"), move |c| {
                assert_eq!(c.raw_body, &expected[..]);
                assert!(c.is_anthropic_model && !c.is_count_tokens);
                assert_eq!(c.path, "/v1/responses");
                assert_eq!(c.headers["x-fixture"], "original");
                unknown_client(c)
            });
        parts
            .headers
            .insert("x-fixture", HeaderValue::from_static("original"));
        assert!(
            policy
                .inference(&key(), &parts, &raw, "opus[1m]")
                .await
                .is_none()
        );
        assert_eq!(calls.load(Ordering::Relaxed), 1);
    }

    #[test]
    fn non_claude_is_not_promoted_and_a_missing_required_gate_fails_closed() {
        let (policy, parts, calls) = fixture("/messages", version_gate("enforce"), |c| {
            assert!(!c.is_anthropic_model);
            ClaudeAdmissionOutcome::NotApplicable
        });
        assert_eq!(
            policy
                .check(&key(), &parts, b"[]", "deepseek-flash")
                .unwrap()
                .status(),
            400
        );
        assert_eq!(calls.load(Ordering::Relaxed), 0);
        assert_eq!(
            policy
                .check(
                    &key(),
                    &parts,
                    br#"{"model":"deepseek-flash"}"#,
                    "deepseek-flash"
                )
                .unwrap()
                .status(),
            503
        );
        assert_eq!(calls.load(Ordering::Relaxed), 1);
    }
}
