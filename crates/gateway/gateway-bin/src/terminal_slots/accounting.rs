//! Use a request-specific receipt, never differences of cumulative totals.
//! A usage failure must not trigger a repeat inference.
use super::{ApiKeyAuthRecord, Backend, Bytes, GatewayDataPlane, Method, Value};
use crate::proxy::current_time_ms;
use gateway_store::{BillingDelta, UsageLogRow};
use gateway_upstream::{api_key_kind_for_log, format_utc_rfc3339_ms, group_id_for_log};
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
    cancelled: bool,
    mut fetch: impl FnMut() -> F,
) -> Option<Value> {
    // A single KVM usage lookup can take more than a second. Share one
    // deadline across the GETs, snapshot fallback and backoff.
    let budget = Duration::from_secs(if cancelled { 8 } else { 3 });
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
            created_at: format_utc_rfc3339_ms(current_time_ms()),
            log_mode: Some("standard".into()),
            method: Some("POST".into()),
            path: Some(path.to_owned()),
            protocol: Some(protocol.to_owned()),
            requested_model: input.model.clone(),
            stream: Some(i32::from(input.stream.unwrap_or_default())),
            status: Some(i32::from(res.status().as_u16())),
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
    pub(super) async fn settle(mut self, worker: &Backend, cancelled: bool) {
        let item = collect_receipt(cancelled, || self.fetch(worker)).await;
        let row = &mut self.row;
        let Some(detail) = item else {
            // The HTTP rejection is known even when accounting is delayed.
            row.error_code = Some(
                if row.status == Some(400) {
                    "invalid_request_error"
                } else {
                    "terminal_usage_missing"
                }
                .into(),
            );
            row.final_state = Some("unverified".into());
            tracing::warn!(request_id=%row.request_id,"terminal usage receipt unavailable");
            self.dp.log_sink.enqueue_usage(self.row);
            return;
        };
        let count = |name: &str| detail[name].as_i64().unwrap_or_default().max(0);
        let ms = |name: &str| detail[name].as_f64().map(|v| v.round() as i64);
        row.input_tokens = count("input_tokens");
        row.output_tokens = count("output_tokens");
        row.cache_read_tokens = count("cache_read_input_tokens");
        row.cache_creation_tokens = detail["cache_creation_input_tokens"].as_i64();
        row.model = detail["model"].as_str().map(str::to_owned);
        row.upstream_model = row.model.clone();
        row.session_id = detail["session"]
            .as_str()
            .filter(|id| super::session(id))
            .map(str::to_owned);
        row.first_token_ms = ms("first_ms");
        row.duration_ms = ms("elapsed_ms");
        let ok = matches!(detail["status"].as_str(), Some("ok" | "tool"));
        if !ok {
            let (status, code) = receipt_failure(row.status, detail["status"] == "cancelled");
            row.status = Some(status);
            row.error_code = Some(code.into());
        }
        row.final_state = Some(
            if !ok {
                "failed"
            } else if detail["unknown_usage"].as_bool().unwrap_or(true) {
                "unverified"
            } else {
                "verified"
            }
            .into(),
        );
        if ok
            || row.input_tokens > 0
            || row.output_tokens > 0
            || row.cache_read_tokens > 0
            || row.cache_creation_tokens.unwrap_or(0) > 0
        {
            let delta = BillingDelta {
                api_key_id: self.key.id.clone(),
                requests: 1,
                tokens_in: row.input_tokens as u64,
                tokens_out: row.output_tokens as u64,
                cache_read: row.cache_read_tokens as u64,
                cache_write: row.cache_creation_tokens.unwrap_or_default().max(0) as u64,
                cost_usd: 0.0,
                now_ms: current_time_ms(),
                force_sync_flush: true,
            };
            if self
                .dp
                .auth_store
                .record_billing_delta(delta)
                .await
                .is_err()
            {
                tracing::warn!(request_id=%row.request_id,"terminal key counter write failed");
                row.error_code = Some("terminal_counter_write_failed".into());
            }
        }
        self.dp.log_sink.enqueue_usage(self.row);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
