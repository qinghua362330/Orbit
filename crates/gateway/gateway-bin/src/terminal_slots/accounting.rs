//! Use a request-specific receipt, never differences of cumulative totals.
//! A usage failure must not trigger a repeat inference.
use super::{
    ApiKeyAuthRecord, Backend, Bytes, Delivery, GatewayDataPlane, Method, Value, timing::Timings,
};
use crate::proxy::current_time_ms;
use gateway_store::{BillingDelta, RequestAttemptRow, UsageLogRow};
use gateway_upstream::{
    PriceCatalog, PricingChannelContext, UnifiedPricingInput, api_key_kind_for_log,
    format_utc_rfc3339_ms, group_id_for_log,
};
use std::time::Duration;

pub(super) fn valid_receipt(value: &str) -> bool {
    value.strip_prefix("req_").is_some_and(|s| {
        s.len() == 32
            && s.bytes()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
    })
}

fn receipt_failure(status: Option<i32>, cancelled: bool) -> (i32, &'static str) {
    if cancelled {
        return (499, "client_cancelled");
    }
    // The guest sends 400 before committing headers, but a stream can fail
    // after HTTP 200. Classify from the status alone, without logging the body.
    match status {
        Some(400) => (400, "invalid_request_error"),
        Some(code @ 400..=599) => (code, "terminal_error"),
        Some(_) => (500, "terminal_error"),
        None => (502, "terminal_error"),
    }
}

async fn collect_receipt<F: Future<Output = Option<Value>>>(
    interrupted: bool,
    mut fetch: impl FnMut() -> F,
) -> Option<Value> {
    // A single KVM usage lookup can take more than a second. Share one
    // deadline across the GETs, snapshot fallback and backoff.
    let budget = Duration::from_secs(if interrupted { 8 } else { 3 });
    let deadline = tokio::time::Instant::now() + budget;
    // Keep room for one last read if the row was still being committed.
    let last_poll = deadline - Duration::from_millis(150);
    tokio::time::timeout_at(deadline, async {
        let mut delay = Duration::from_millis(100);
        loop {
            let row = fetch().await;
            let now = tokio::time::Instant::now();
            if row.is_some() || now >= last_poll {
                return row;
            }
            tokio::time::sleep_until((now + delay).min(last_poll)).await;
            delay = (delay * 2).min(Duration::from_secs(1));
        }
    })
    .await
    .unwrap_or_default()
}

pub(super) struct Receipt {
    dp: GatewayDataPlane,
    key: ApiKeyAuthRecord,
    id: String,
    row: UsageLogRow,
}

impl Receipt {
    pub(super) fn new(
        res: &reqwest::Response,
        dp: GatewayDataPlane,
        key: &ApiKeyAuthRecord,
        id: &str,
        path: &str,
        input: &super::payload::ReceiptFields,
    ) -> Option<Self> {
        let rid = res
            .headers()
            .get("x-request-id")?
            .to_str()
            .ok()
            .filter(|s| valid_receipt(s))?;
        let protocol = match path {
            "/v1/messages" => "anthropic.messages",
            "/v1/responses" => "openai.responses",
            "/v1/chat/completions" => "openai.chat",
            _ => return None,
        };
        let row = UsageLogRow {
            id: rid.to_owned(),
            request_id: rid.to_owned(),
            log_mode: Some("standard".into()),
            method: Some("POST".into()),
            path: Some(path.to_owned()),
            protocol: Some(protocol.to_owned()),
            requested_model: input.model.clone(),
            stream: Some(i32::from(input.stream.unwrap_or_default())),
            status: Some(i32::from(res.status().as_u16())),
            upstream_status: Some(i32::from(res.status().as_u16())),
            api_key_id: Some(key.id.to_string()),
            api_key_kind: Some(api_key_kind_for_log(key).to_owned()),
            user_id: key.owner_id.as_ref().map(ToString::to_string),
            group_id: group_id_for_log(key),
            vm_id: Some(id.to_owned()),
            via: Some("terminal".into()),
            has_tools: Some(i32::from(
                input.tools.as_ref().is_some_and(|t| !t.is_empty()),
            )),
            attempt_count: Some(1),
            ..Default::default()
        };
        Some(Self {
            dp,
            key: key.clone(),
            id: id.to_owned(),
            row,
        })
    }

    async fn fetch(&self, worker: &Backend) -> Option<Value> {
        let req = &self.row.request_id;
        let url = format!("/{}/v1/usage", self.id);
        let res = worker
            .send(
                Method::GET,
                &url,
                &format!("request_id={req}&limit=1"),
                None,
                Bytes::new(),
            )
            .await
            .ok()?;
        // A user may power down a guest immediately after receiving the last
        // byte. Its shutdown snapshot includes the same validated receipt IDs.
        let mut body = if res.status() == http::StatusCode::SERVICE_UNAVAILABLE {
            let snapshot = worker
                .send(
                    Method::GET,
                    &format!("/{}/snapshot", self.id),
                    "",
                    None,
                    Bytes::new(),
                )
                .await
                .ok()?;
            if !snapshot.status().is_success() {
                return None;
            }
            snapshot
                .json::<Value>()
                .await
                .ok()?
                .get_mut("report")?
                .take()
        } else if res.status().is_success() {
            res.json::<Value>().await.ok()?
        } else {
            return None;
        };
        let item = body
            .get_mut("recent")?
            .as_array_mut()?
            .iter_mut()
            .find(|entry| entry["request_id"].as_str() == Some(req))?;
        (item["route"].as_str() == self.row.path.as_deref()).then(|| item.take())
    }
    pub(super) async fn settle(
        mut self,
        worker: &Backend,
        delivery: Delivery,
        committed: bool,
        timings: Timings,
    ) {
        // The client is already done. Do not count the asynchronous receipt
        // GET, its backoff, or a slow billing write as response latency.
        let complete_ms = timings.elapsed_ms();
        let finished_at = current_time_ms();
        let item = collect_receipt(delivery != Delivery::Complete, || self.fetch(worker)).await;
        if item.is_none() {
            tracing::warn!(request_id=%self.row.request_id,"terminal usage receipt unavailable");
        }
        // Only the GET above may be retried. Consume this receipt once, even
        // when upstream finished before the caller closed its connection.
        if let Some(delta) = apply_receipt(&mut self.row, item.as_ref(), delivery, &self.key.id)
            && self
                .dp
                .auth_store
                .record_billing_delta(delta)
                .await
                .is_err()
        {
            tracing::warn!(request_id=%self.row.request_id,"terminal key counter write failed");
            self.row
                .error_code
                .get_or_insert_with(|| "terminal_counter_write_failed".into());
        }
        reference_cost(
            &mut self.row,
            item.as_ref(),
            &self.dp.price_catalog,
            finished_at,
        );
        let attempt = delivery_attempt(
            &mut self.row,
            &timings,
            item.as_ref(),
            committed,
            complete_ms,
            finished_at,
        );
        // Both queues share a bound. Give the last place to the usage row,
        // not to optional diagnostics. The panel also hydrates late attempts.
        self.dp.log_sink.enqueue_usage(self.row);
        self.dp.log_sink.enqueue_attempt(attempt);
    }
}

fn delivery_attempt(
    row: &mut UsageLogRow,
    timings: &Timings,
    detail: Option<&Value>,
    committed: bool,
    complete_ms: i64,
    finished_at: u64,
) -> RequestAttemptRow {
    row.created_at = format_utc_rfc3339_ms(finished_at);
    row.duration_ms = Some(complete_ms);
    row.first_byte_ms = timings.first_event_ms;
    if row.stream == Some(1) {
        // Never substitute a guest offset, a ping or tool arguments for a
        // missing gateway observation. JSON replies retain the guest TTFT.
        row.first_token_ms = timings.first_text_ms;
    }
    let stopped = matches!(row.final_state.as_deref(), Some("failed" | "cancelled"));
    RequestAttemptRow {
        request_id: row.request_id.clone(),
        attempt_no: 1,
        vm_id: row.vm_id.clone(),
        model: row.model.clone().or_else(|| row.requested_model.clone()),
        selection_reason: Some("terminal".into()),
        selection_notes_json: Some(timings.notes(complete_ms, detail)),
        // Derive both timestamps from the same wall-clock sample. The panel
        // validates that started_at belongs to this exact usage interval.
        started_at: Some(format_utc_rfc3339_ms(
            finished_at.saturating_sub(complete_ms as u64),
        )),
        completed_at: Some(row.created_at.clone()),
        upstream_status: row.upstream_status,
        downstream_committed: Some(i32::from(committed)),
        terminal_state: row.final_state.clone(),
        action: Some(if stopped { "stop" } else { "complete" }.into()),
        error_code: row.error_code.clone(),
        queue_wait_ms: Some(timings.queue_ms),
        scheduling_ms: Some(timings.admission_ms),
        wait_ms: Some(timings.queue_ms + timings.admission_ms),
        ttft_ms: timings.first_text_ms,
        latency_ms: row.duration_ms,
        ..Default::default()
    }
}

/// An optional standard-price comparison, never a charge. A subscription
/// receipt is not an API invoice: do not set actual_cost or bill the key.
/// No guessed prices for incomplete receipts or unknown models.
fn reference_cost(row: &mut UsageLogRow, details: Option<&Value>, prices: &PriceCatalog, at: u64) {
    let Some(details) = details.filter(|v| v["unknown_usage"].as_bool() == Some(false)) else {
        return;
    };
    if [
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    ]
    .iter()
    .any(|key| details[*key].as_u64().is_none_or(|n| n > u32::MAX as u64))
    {
        return;
    }
    let Some(model) = row
        .upstream_model
        .as_deref()
        .filter(|m| m.starts_with("claude-"))
    else {
        return;
    };
    let input = UnifiedPricingInput {
        input_tokens: row.input_tokens as u64,
        output_tokens: row.output_tokens as u64,
        cache_read_tokens: row.cache_read_tokens as u64,
        cache_creation_tokens: row.cache_creation_tokens.unwrap_or_default().max(0) as u64,
        cache_creation_5m_tokens: row.cache_creation_5m_tokens as u64,
        cache_creation_1h_tokens: row.cache_creation_1h_tokens as u64,
        channel: PricingChannelContext {
            via: Some("terminal".to_owned()),
            auth_method: Some("oauth".to_owned()),
        },
        ..Default::default()
    };
    let quote = prices.calculate_cost(model, &input, 1.0, at as i64);
    if !quote.known || !quote.total_cost.is_finite() || quote.total_cost < 0.0 {
        return;
    }
    row.pricing_model = Some(quote.db_pricing_model().to_owned());
    row.input_cost = Some(quote.input_cost);
    row.output_cost = Some(quote.output_cost);
    row.cache_read_cost = Some(quote.cache_read_cost);
    row.cache_creation_cost = Some(quote.cache_creation_cost);
    row.total_cost = Some(quote.total_cost);
    row.price_version = quote.price_version;
    row.price_source = quote.price_source;
}

/// A successful guest turn can still fail in transit. Keep provider usage
/// independent of delivery and never overwrite an observed HTTP rejection.
fn apply_receipt(
    row: &mut UsageLogRow,
    detail: Option<&Value>,
    delivery: Delivery,
    key_id: &str,
) -> Option<BillingDelta> {
    let status = detail.and_then(|d| d["status"].as_str());
    let ok = matches!(status, Some("ok" | "tool"));
    let failure = if matches!(row.status, Some(400..=599)) {
        Some(receipt_failure(row.status, false))
    } else {
        match delivery {
            Delivery::ClientGone => Some((499, "client_cancelled")),
            Delivery::SendTimeout => Some((504, "terminal_send_timeout")),
            Delivery::ReadError => Some((502, "terminal_stream_read_error")),
            Delivery::Complete if detail.is_some() && !ok => {
                Some(receipt_failure(row.status, status == Some("cancelled")))
            }
            Delivery::Complete => None,
        }
    };
    if let Some((code, error)) = failure {
        row.status = Some(code);
        row.error_code = Some(error.into());
        row.final_state = Some(if code == 499 { "cancelled" } else { "failed" }.into());
    } else if detail.is_none_or(|d| d["unknown_usage"].as_bool() != Some(false)) {
        row.final_state = Some("unverified".into());
    } else {
        row.final_state = Some("verified".into());
    }
    let Some(detail) = detail else {
        row.error_code
            .get_or_insert_with(|| "terminal_usage_missing".into());
        return None;
    };
    let count = |name: &str| detail[name].as_i64().unwrap_or_default().max(0);
    row.input_tokens = count("input_tokens");
    row.output_tokens = count("output_tokens");
    row.cache_read_tokens = count("cache_read_input_tokens");
    row.cache_creation_tokens = detail["cache_creation_input_tokens"]
        .as_i64()
        .filter(|v| *v >= 0);
    if let (Some(five), Some(hour), Some(total)) = (
        detail["cache_creation_5m_tokens"].as_u64(),
        detail["cache_creation_1h_tokens"].as_u64(),
        row.cache_creation_tokens,
    ) && five.checked_add(hour) == Some(total as u64)
    {
        row.cache_creation_5m_tokens = five as i64;
        row.cache_creation_1h_tokens = hour as i64;
    }
    row.model = detail["model"].as_str().map(str::to_owned);
    row.upstream_model = detail["reported_model"]
        .as_str()
        .filter(|name| {
            name.starts_with("claude-")
                && name.len() <= 107
                && name
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"-._[]".contains(&c))
        })
        .map(str::to_owned)
        .or_else(|| row.model.clone());
    row.session_id = detail["session"]
        .as_str()
        .filter(|id| super::session(id))
        .map(str::to_owned);
    row.first_token_ms = detail["first_ms"]
        .as_f64()
        .filter(|v| (0.0..i64::MAX as f64).contains(v))
        .map(|v| v.round() as i64);
    if ok
        || row.input_tokens > 0
        || row.output_tokens > 0
        || row.cache_read_tokens > 0
        || row.cache_creation_tokens.unwrap_or(0) > 0
    {
        Some(BillingDelta {
            api_key_id: key_id.into(),
            requests: 1,
            tokens_in: row.input_tokens as u64,
            tokens_out: row.output_tokens as u64,
            cache_read: row.cache_read_tokens as u64,
            cache_write: row.cache_creation_tokens.unwrap_or_default().max(0) as u64,
            cost_usd: 0.0,
            now_ms: current_time_ms(),
            force_sync_flush: true,
        })
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::terminal_slots::timing::Ingress;
    use tokio::time::{Instant, advance};

    fn row(status: i32) -> UsageLogRow {
        UsageLogRow {
            status: Some(status),
            ..Default::default()
        }
    }

    #[tokio::test(start_paused = true)]
    async fn terminal_attempt_uses_receipt_id_and_remains_visible_after_slow_accounting() {
        let start = Instant::now();
        let at = |millis| start + Duration::from_millis(millis);
        let ingress = Ingress {
            started: start,
            body_read: at(13),
            request_bytes: 173_853,
        };
        advance(Duration::from_millis(624)).await;
        let mut timings = ingress.headers(
            at(90),
            at(96),
            at(223),
            at(223),
            at(224),
            Some(Duration::from_millis(45)),
        );
        timings.first_event_ms = Some(628);
        timings.first_text_ms = Some(8400);
        advance(Duration::from_millis(8376)).await;
        let complete = timings.elapsed_ms();
        assert_eq!(complete, 9000);
        let finished = 1_800_000_009_000;
        advance(Duration::from_secs(8)).await;

        let mut log = UsageLogRow {
            via: Some("terminal".into()),
            request_id: "req_0123456789abcdef0123456789abcdef".into(),
            vm_id: Some("slot9991".into()),
            stream: Some(1),
            upstream_status: Some(200),
            ..row(200)
        };
        let detail = serde_json::json!({
            "status":"ok","unknown_usage":false,"intake_ms":8.1,
            "message_start_ms":350.2,"first_ms":8010.7,"elapsed_ms":8725,
            "private":"not for display"
        });
        apply_receipt(&mut log, Some(&detail), Delivery::Complete, "test").unwrap();
        let attempt = delivery_attempt(&mut log, &timings, Some(&detail), true, complete, finished);
        assert_eq!(
            (log.first_byte_ms, log.first_token_ms, log.duration_ms),
            (Some(628), Some(8400), Some(9000))
        );
        assert_eq!(attempt.ttft_ms, Some(8400));
        assert_eq!(attempt.request_id, log.request_id);
        assert_eq!(attempt.attempt_no, 1);
        assert_eq!(
            attempt.started_at,
            Some(format_utc_rfc3339_ms(finished - 9000))
        );
        assert_eq!(attempt.completed_at.as_ref(), Some(&log.created_at));
        assert_eq!(attempt.wait_ms, Some(77));
        assert_eq!(attempt.queue_wait_ms, Some(45));
        assert_eq!(attempt.scheduling_ms, Some(32));
        assert!(
            !attempt
                .selection_notes_json
                .as_ref()
                .unwrap()
                .contains("not for display")
        );

        // Exercise the panel's real attempt time-window guard and field projection.
        let panel = vm2_panel::logview::hydrate_with_names(
            &[serde_json::to_value(&log).unwrap()],
            &[serde_json::to_value(&attempt).unwrap()],
            &Default::default(),
            &Default::default(),
        );
        assert_eq!(
            panel[0]["providerChain"][0]["orbitTiming"],
            serde_json::json!({
                "bodyMs":13, "admissionMs":32, "queueMs":45, "policyMs":6,
                "egressMs":127, "reserveMs":1, "workerMs":400, "headersMs":624,
                "firstEventMs":628, "firstTextMs":8400, "completeMs":9000,
                "slotIntakeMs":8, "slotStartMs":350, "slotFirstMs":8011,
                "requestBytes":173853
            })
        );
    }

    #[tokio::test(start_paused = true)]
    async fn missing_stream_observations_do_not_fall_back_to_guest_or_http_header_times() {
        let start = Instant::now();
        let clock = Ingress {
            started: start,
            body_read: start,
            request_bytes: 9,
        };
        let timings = clock.headers(start, start, start, start, start, None);
        for stream in [0, 1] {
            let mut log = UsageLogRow {
                stream: Some(stream),
                upstream_status: Some(200),
                ..row(200)
            };
            let detail = serde_json::json!({"status":"ok","first_ms":100});
            apply_receipt(&mut log, Some(&detail), Delivery::ClientGone, "test").unwrap();
            let attempt = delivery_attempt(&mut log, &timings, Some(&detail), false, 800, 1000);
            assert_eq!(log.first_token_ms, (stream == 0).then_some(100));
            assert_eq!(log.first_byte_ms, None);
            assert_eq!(attempt.ttft_ms, None);
            assert_eq!(attempt.upstream_status, Some(200));
            assert_eq!(log.status, Some(499));
            assert_eq!(attempt.action.as_deref(), Some("stop"));
            assert_eq!(attempt.downstream_committed, Some(0));
            assert_eq!(attempt.terminal_state.as_deref(), Some("cancelled"));
        }
    }

    #[test]
    fn split_cache_receipt_matches_standard_price_but_preserves_the_subscription() {
        let prices = PriceCatalog::new();
        let mut r = row(200);
        let detail = serde_json::json!({
            "status":"ok", "unknown_usage":false,
            "model":"sonnet", "reported_model":"claude-sonnet-5-5",
            "input_tokens":180, "output_tokens":11, "cache_read_input_tokens":24,
            "cache_creation_input_tokens":150, "cache_creation_5m_tokens":50, "cache_creation_1h_tokens":100
        });
        let delta = apply_receipt(&mut r, Some(&detail), Delivery::Complete, "test").unwrap();
        reference_cost(&mut r, Some(&detail), &prices, 0);
        let reference = prices.calculate_cost(
            "claude-sonnet-5-5",
            &UnifiedPricingInput {
                input_tokens: 180,
                output_tokens: 11,
                cache_read_tokens: 24,
                cache_creation_tokens: 150,
                cache_creation_5m_tokens: 50,
                cache_creation_1h_tokens: 100,
                ..Default::default()
            },
            1.0,
            0,
        );
        assert!(reference.known && reference.total_cost > 0.0);
        assert_eq!(r.total_cost, Some(reference.total_cost));
        assert_eq!(r.cache_creation_cost, Some(reference.cache_creation_cost));
        assert_eq!(r.model.as_deref(), Some("sonnet"));
        assert_eq!(r.upstream_model.as_deref(), Some("claude-sonnet-5-5"));
        assert_eq!(
            (r.cache_creation_5m_tokens, r.cache_creation_1h_tokens),
            (50, 100)
        );
        assert_eq!(delta.cache_write, 150);
        assert_eq!(delta.cost_usd, 0.0);
        assert!(r.actual_cost.is_none());
        assert!(r.rate_multiplier.is_none());
        for patch in [
            serde_json::json!({"unknown_usage":true}),
            serde_json::json!({"reported_model":"bad value"}),
            serde_json::json!({"input_tokens":null}),
            serde_json::json!({"cache_creation_input_tokens":-1}),
        ] {
            let mut missing = detail.clone();
            missing
                .as_object_mut()
                .unwrap()
                .extend(patch.as_object().unwrap().clone());
            let mut log = row(200);
            apply_receipt(&mut log, Some(&missing), Delivery::Complete, "test");
            reference_cost(&mut log, Some(&missing), &prices, 0);
            assert!(log.total_cost.is_none() && log.actual_cost.is_none());
        }
        let mut bad = detail;
        bad["cache_creation_1h_tokens"] = serde_json::json!(u64::MAX);
        let mut log = row(200);
        apply_receipt(&mut log, Some(&bad), Delivery::Complete, "test");
        assert_eq!(
            (log.cache_creation_5m_tokens, log.cache_creation_1h_tokens),
            (0, 0)
        );
    }

    #[test]
    fn confirmed_usage_survives_every_delivery_outcome() {
        for status in ["ok", "tool"] {
            let receipt = serde_json::json!({
                "status":status, "unknown_usage":false,
                "input_tokens":20, "output_tokens":4,
                "cache_read_input_tokens":7, "cache_creation_input_tokens":2,
            });
            for (delivery, code, state, error) in [
                (Delivery::Complete, 200, "verified", None),
                (
                    Delivery::ClientGone,
                    499,
                    "cancelled",
                    Some("client_cancelled"),
                ),
                (
                    Delivery::SendTimeout,
                    504,
                    "failed",
                    Some("terminal_send_timeout"),
                ),
                (
                    Delivery::ReadError,
                    502,
                    "failed",
                    Some("terminal_stream_read_error"),
                ),
            ] {
                let mut log = row(200);
                let delta = apply_receipt(&mut log, Some(&receipt), delivery, "test").unwrap();
                assert_eq!(log.status, Some(code));
                assert_eq!(log.final_state.as_deref(), Some(state));
                assert_eq!(log.error_code.as_deref(), error);
                assert_eq!(delta.requests, 1);
                assert_eq!((delta.tokens_in, delta.tokens_out), (20, 4));
                assert_eq!((delta.cache_read, delta.cache_write), (7, 2));
            }
        }
    }

    #[test]
    fn known_http_rejections_outrank_disconnects_and_transport_failures() {
        let rejected = serde_json::json!({"status":"error"});
        for status in [400, 409, 410, 429, 503] {
            for detail in [None, Some(&rejected)] {
                for delivery in [
                    Delivery::ClientGone,
                    Delivery::ReadError,
                    Delivery::SendTimeout,
                ] {
                    let mut log = row(status);
                    assert!(apply_receipt(&mut log, detail, delivery, "test").is_none());
                    assert_eq!(log.status, Some(status));
                    assert_ne!(log.final_state.as_deref(), Some("verified"));
                    if status == 400 {
                        assert_eq!(log.error_code.as_deref(), Some("invalid_request_error"));
                    }
                }
            }
        }
    }

    #[test]
    fn a_missing_receipt_never_invents_a_bill_or_hides_a_broken_stream() {
        for (delivery, status, error) in [
            (Delivery::Complete, 200, "terminal_usage_missing"),
            (Delivery::ClientGone, 499, "client_cancelled"),
            (Delivery::SendTimeout, 504, "terminal_send_timeout"),
            (Delivery::ReadError, 502, "terminal_stream_read_error"),
        ] {
            let mut log = row(200);
            assert!(apply_receipt(&mut log, None, delivery, "test").is_none());
            assert_eq!(log.status, Some(status));
            assert_eq!(log.error_code.as_deref(), Some(error));
            assert_ne!(log.final_state.as_deref(), Some("verified"));
        }
    }

    #[test]
    fn clean_eof_alone_cannot_verify_a_failed_or_partial_turn() {
        for (status, expected, state) in [
            ("error", 500, "failed"),
            ("cancelled", 499, "cancelled"),
            ("ok", 200, "unverified"),
        ] {
            let receipt =
                serde_json::json!({"status":status,"unknown_usage":true,"input_tokens":8});
            let mut log = row(200);
            let delta =
                apply_receipt(&mut log, Some(&receipt), Delivery::Complete, "test").unwrap();
            assert_eq!(log.status, Some(expected));
            assert_eq!(log.final_state.as_deref(), Some(state));
            assert_eq!(
                (delta.requests, delta.tokens_in, delta.tokens_out),
                (1, 8, 0)
            );
        }
    }

    #[test]
    fn failure_preserves_http_errors_and_marks_late_stream_failures() {
        assert_eq!(
            receipt_failure(Some(400), false),
            (400, "invalid_request_error")
        );
        for status in [401, 429, 500, 503, 599] {
            assert_eq!(
                receipt_failure(Some(status), false),
                (status, "terminal_error")
            );
        }
        assert_eq!(receipt_failure(Some(200), false), (500, "terminal_error"));
        assert_eq!(receipt_failure(None, false), (502, "terminal_error"));
        assert_eq!(receipt_failure(Some(200), true), (499, "client_cancelled"));
    }

    #[tokio::test(start_paused = true)]
    async fn slow_usage_lookup_completes_in_a_single_attempt() {
        let mut attempts = 0;
        let receipt = collect_receipt(false, || {
            attempts += 1;
            async {
                tokio::time::sleep(Duration::from_millis(1800)).await;
                Some(Value::Bool(true))
            }
        })
        .await;
        assert!(receipt.is_some());
        assert_eq!(attempts, 1);
    }

    #[tokio::test(start_paused = true)]
    async fn backoff_leaves_time_to_read_a_late_receipt() {
        let start = tokio::time::Instant::now();
        let receipt = collect_receipt(false, || async {
            (start.elapsed() >= Duration::from_millis(2550)).then_some(Value::Bool(true))
        })
        .await;
        assert!(receipt.is_some());
        assert!(start.elapsed() < Duration::from_secs(3));
    }

    #[tokio::test(start_paused = true)]
    async fn retries_share_one_deadline_including_backoff() {
        for (cancelled, seconds) in [(false, 3), (true, 8)] {
            let start = tokio::time::Instant::now();
            let mut attempts = 0;
            let receipt = collect_receipt(cancelled, || {
                attempts += 1;
                let first = attempts == 1;
                async move {
                    if !first {
                        tokio::time::sleep(Duration::from_secs(9)).await;
                    }
                    None
                }
            })
            .await;
            assert!(receipt.is_none());
            assert_eq!(attempts, 2);
            assert!(
                start.elapsed().abs_diff(Duration::from_secs(seconds)) < Duration::from_millis(10)
            );
        }
    }
}
