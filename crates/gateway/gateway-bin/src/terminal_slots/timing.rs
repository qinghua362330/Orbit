//! One monotonic clock from the gateway HTTP handler through delivery. No
//! data from a client or a worker can inject a header or a log field here.
use super::{Instant, Response, queue};
use gateway_proto::sse::Utf8SseFrameDecoder;
use http::{HeaderValue, header};
use serde_json::{Value, json};
use std::time::Duration;

#[derive(Clone, Copy)]
pub(crate) struct Ingress {
    pub(crate) started: Instant,
    pub(crate) body_read: Instant,
    /// Decoded bytes passed to the controller, without HTTP framing.
    pub(crate) request_bytes: usize,
}

fn ms(duration: Duration) -> i64 {
    duration.as_millis().min(i64::MAX as u128) as i64
}

impl Ingress {
    fn offset(self, at: Instant) -> i64 {
        ms(at.saturating_duration_since(self.started))
    }

    // Take differences of cumulative integer offsets so a long list of
    // sub-millisecond stages still adds up to the measured header time.
    fn split(self, end_ms: i64, waited: Duration) -> (i64, i64, i64) {
        let body = self.offset(self.body_read);
        let admission = end_ms - body;
        let queue = ms(waited).min(admission);
        (body, admission - queue, queue)
    }

    /// A rejected queue entry never dispatches and cannot have a guest
    /// receipt. Keep it distinguishable from an RPM or billing rejection.
    pub(crate) fn queue_rejection(self, response: &mut Response, request_id: &str) {
        let Some(queue::Rejected(waited)) = response.extensions_mut().remove() else {
            return;
        };
        let headers_ms = self.offset(Instant::now());
        let (body_ms, admission_ms, queue_ms) = self.split(headers_ms, waited);
        let timing = format!(
            "orbit-queue;dur={queue_ms}, orbit-body;dur={body_ms}, orbit-admission;dur={admission_ms}, orbit-ingress;dur={headers_ms}"
        );
        if let Ok(value) = HeaderValue::from_str(&timing) {
            response.headers_mut().insert("server-timing", value);
        }
        tracing::warn!(
            %request_id, body_ms, admission_ms, queue_ms, headers_ms,
            request_bytes = self.request_bytes, "terminal queue rejected before dispatch"
        );
    }

    pub(super) fn headers(
        self,
        policy_start: Instant,
        egress_start: Instant,
        media_start: Instant,
        reserve_start: Instant,
        worker_start: Instant,
        waited: Option<Duration>,
    ) -> Timings {
        let headers_ms = self.offset(Instant::now());
        let policy = self.offset(policy_start);
        let egress = self.offset(egress_start);
        let media = self.offset(media_start);
        let reserve = self.offset(reserve_start);
        let worker = self.offset(worker_start);
        let (body_ms, admission_ms, queue_ms) = self.split(policy, waited.unwrap_or_default());
        Timings {
            ingress: self,
            body_ms,
            admission_ms,
            queue_ms,
            policy_ms: egress - policy,
            egress_ms: media - egress,
            media_ms: reserve - media,
            probe: None,
            reserve_ms: worker - reserve,
            worker_ms: headers_ms - worker,
            headers_ms,
            first_event_ms: None,
            first_text_ms: None,
        }
    }
}

/// Background work for the binding that was used by this dispatch. None of
/// these values are elapsed segments of the current HTTP request.
struct EgressSample {
    cached: bool,
    binding_ms: Option<u64>,
    proxy_ms: Option<u64>,
    host_ms: Option<u64>,
}

pub(super) struct Timings {
    ingress: Ingress,
    body_ms: i64,
    pub(super) admission_ms: i64,
    pub(super) queue_ms: i64,
    policy_ms: i64,
    egress_ms: i64,
    media_ms: i64,
    probe: Option<EgressSample>,
    reserve_ms: i64,
    worker_ms: i64,
    headers_ms: i64,
    pub(super) first_event_ms: Option<i64>,
    pub(super) first_text_ms: Option<i64>,
}

impl Timings {
    pub(super) fn egress_probe(
        &mut self,
        cached: bool,
        binding_ms: Option<u64>,
        proxy_ms: Option<u64>,
        host_ms: Option<u64>,
    ) {
        self.probe = Some(EgressSample {
            cached,
            binding_ms,
            proxy_ms,
            host_ms,
        });
    }

    /// Only local measurements available at the response headers. In
    /// particular, never hold a response open waiting for the first text.
    pub(super) fn server_timing(&self) -> String {
        format!(
            "orbit-policy;dur={}, orbit-egress;dur={}, orbit-media;dur={}, orbit-reserve;dur={}, orbit-worker;dur={}, orbit-queue;dur={}, orbit-body;dur={}, orbit-admission;dur={}, orbit-ingress;dur={}",
            self.policy_ms,
            self.egress_ms,
            self.media_ms,
            self.reserve_ms,
            self.worker_ms,
            self.queue_ms,
            self.body_ms,
            self.admission_ms,
            self.headers_ms,
        )
    }

    pub(super) fn elapsed_ms(&self) -> i64 {
        self.ingress.offset(Instant::now())
    }

    pub(super) fn notes(&self, complete_ms: i64, receipt: Option<&Value>) -> String {
        let mut values = json!({
            "body_ms": self.body_ms,
            "admission_ms": self.admission_ms,
            "queue_ms": self.queue_ms,
            "policy_ms": self.policy_ms,
            "egress_ms": self.egress_ms,
            "media_ms": self.media_ms,
            "reserve_ms": self.reserve_ms,
            "worker_ms": self.worker_ms,
            "headers_ms": self.headers_ms,
            "complete_ms": complete_ms,
            "request_bytes": self.ingress.request_bytes,
        });
        if let Some(event) = self.first_event_ms {
            values["first_event_ms"] = event.into();
        }
        if let Some(text) = self.first_text_ms {
            values["first_text_ms"] = text.into();
        }
        if let Some(probe) = &self.probe {
            values["egress_cached"] = u8::from(probe.cached).into();
            for (name, elapsed) in [
                ("egress_binding_ms", probe.binding_ms),
                ("egress_proxy_ms", probe.proxy_ms),
                ("egress_host_ms", probe.host_ms),
            ] {
                if let Some(n) = elapsed {
                    values[name] = n.into();
                }
            }
        }
        // Guest offsets have a different origin. Track them independently,
        // never add them to worker_ms or copy arbitrary receipt properties.
        if let Some(detail) = receipt {
            for (source, dest) in [
                ("intake_ms", "slot_intake_ms"),
                ("dispatch_ms", "slot_dispatch_ms"),
                ("cli_init_ms", "slot_cli_init_ms"),
                ("message_start_ms", "slot_start_ms"),
                ("first_block_ms", "slot_block_ms"),
                ("first_ms", "slot_first_ms"),
            ] {
                if let Some(n) = detail[source].as_f64()
                    && (0.0..i64::MAX as f64).contains(&n)
                {
                    values[dest] = (n.round() as i64).into();
                }
            }
        }
        json!({"orbit_timing": values}).to_string()
    }
}

// Observe only the start of a stream. An oversized frame, a long stream of
// thinking, or malformed SSE must never change a byte of the original reply.
const MAX_FRAME: usize = 64 * 1024;
const MAX_OBSERVED: usize = 512 * 1024;

pub(super) struct StreamTap {
    path: &'static str,
    framer: Option<Utf8SseFrameDecoder>,
    remaining: usize,
}

impl StreamTap {
    pub(super) fn new(path: &'static str, response: &reqwest::Response) -> Self {
        let sse = response.status().is_success()
            && response
                .headers()
                .get(header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok())
                .and_then(|v| v.split(';').next())
                .is_some_and(|v| v.trim().eq_ignore_ascii_case("text/event-stream"));
        Self {
            path,
            framer: sse.then(|| Utf8SseFrameDecoder::new(MAX_FRAME)),
            remaining: MAX_OBSERVED,
        }
    }

    pub(super) fn observe(&mut self, bytes: &[u8], timings: &mut Timings) {
        let Some(framer) = &mut self.framer else {
            return;
        };
        let arrived = timings.elapsed_ms();
        let take = bytes.len().min(self.remaining);
        self.remaining -= take;
        // A coalesced read can be much larger than an individual SSE frame.
        for part in bytes[..take].chunks(8192) {
            let Ok(events) = framer.push_events(part) else {
                self.framer = None;
                return;
            };
            for (_, data) in events {
                let Ok(event) = serde_json::from_str::<Value>(&data) else {
                    continue;
                };
                if let Some(text) = protocol_event(self.path, &event) {
                    timings.first_event_ms.get_or_insert(arrived);
                    if text {
                        timings.first_text_ms = Some(arrived);
                        self.framer = None;
                        return;
                    }
                }
            }
        }
        if self.remaining == 0 {
            self.framer = None;
        }
    }
}

/// Some(false) means a real protocol event with no visible text. Ignore
/// comments, pings, metadata-only keepalives and malformed event bodies.
fn protocol_event(path: &str, event: &Value) -> Option<bool> {
    // Match the CLI probe: leading blank lines are bytes, not visible text.
    let nonempty = |s: &Value| s.as_str().is_some_and(|s| !s.trim().is_empty());
    match path {
        "/v1/messages" => match event["type"].as_str()? {
            "message_start" | "content_block_stop" | "message_delta" | "message_stop" => {
                Some(false)
            }
            "content_block_start" => {
                let block = &event["content_block"];
                Some(block["type"] == "text" && nonempty(&block["text"]))
            }
            "content_block_delta" => {
                let delta = &event["delta"];
                Some(delta["type"] == "text_delta" && nonempty(&delta["text"]))
            }
            _ => None,
        },
        "/v1/responses" => match event["type"].as_str()? {
            "response.output_text.delta" => Some(nonempty(&event["delta"])),
            "response.created"
            | "response.in_progress"
            | "response.output_item.added"
            | "response.content_part.added"
            | "response.function_call_arguments.delta"
            | "response.completed" => Some(false),
            _ => None,
        },
        "/v1/chat/completions" if event["object"] == "chat.completion.chunk" => Some(
            event["choices"]
                .as_array()?
                .iter()
                .any(|choice| nonempty(&choice["delta"]["content"])),
        ),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::terminal_slots::{Delivery, relay_body, relay_response};
    use bytes::Bytes;
    use futures_util::{StreamExt, stream};
    use tokio::time::advance;

    fn stream_tap(path: &'static str, content_type: &str) -> StreamTap {
        let res = http::Response::builder()
            .header(header::CONTENT_TYPE, content_type)
            .body("")
            .unwrap()
            .into();
        StreamTap::new(path, &res)
    }

    fn clock() -> Timings {
        let start = Instant::now();
        Ingress {
            started: start,
            body_read: start,
            request_bytes: 0,
        }
        .headers(start, start, start, start, start, None)
    }

    #[tokio::test(start_paused = true)]
    async fn a_background_ip_lookup_is_not_chat_latency() {
        let mut timings = clock();
        timings.egress_probe(true, Some(2), Some(1241), None);
        assert!(timings.server_timing().contains("orbit-egress;dur=0,"));
        assert!(!timings.server_timing().contains("1241"));
        let receipt = json!({
            "intake_ms": 1.4, "dispatch_ms": 23.5, "cli_init_ms": null,
            "first_block_ms": 421.2, "first_ms": -1, "text": "do not store"
        });
        let report: Value = serde_json::from_str(&timings.notes(800, Some(&receipt))).unwrap();
        let data = &report["orbit_timing"];
        assert_eq!(data["egress_cached"], 1);
        assert_eq!(data["egress_proxy_ms"], 1241);
        assert_eq!(data["egress_binding_ms"], 2);
        assert!(data.get("egress_host_ms").is_none());
        assert_eq!(data["egress_ms"], 0);
        assert_eq!(data["slot_dispatch_ms"], 24);
        assert_eq!(data["slot_block_ms"], 421);
        assert!(data.get("slot_first_ms").is_none());
        assert!(data.get("slot_cli_init_ms").is_none());
        assert!(!report.to_string().contains("do not store"));
    }

    #[tokio::test(start_paused = true)]
    async fn observe_sse_across_split_utf8_and_crlf_without_rewriting_or_waiting_for_eof() {
        let mut tap = stream_tap("/v1/messages", "text/event-stream; charset=utf-8");
        let mut times = clock();
        let ignored = ": heartbeat\r\n\r\ndata: {\"type\":\"ping\"}\n\ndata: not-json\n\n";
        tap.observe(ignored.as_bytes(), &mut times);
        assert_eq!(times.first_event_ms, None);
        advance(Duration::from_millis(61)).await;
        let first = concat!(
            "event: message_start\r\ndata: {\"type\":\"message_start\"}\r\n\r\n",
            "data: {\"type\":\"content_block_start\",\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\n",
            "data: {\"type\":\"content_block_delta\",\"delta\":{\"type\":\"text_delta\",\"text\":\" \\n\\t\"}}\n\n",
            "data: {\"type\":\"content_block_delta\",\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"internal\"}}\n\n",
        );
        tap.observe(first.as_bytes(), &mut times);
        assert_eq!(times.first_event_ms, Some(61));
        assert_eq!(times.first_text_ms, None);

        let frame = "data: {\"type\":\"content_block_delta\",\"delta\":{\"type\":\"text_delta\",\"text\":\"字\"}}\r\n\r\n";
        let cut = frame.find('字').unwrap() + 1;
        let chunks = [
            Bytes::copy_from_slice(&frame.as_bytes()[..cut]),
            Bytes::copy_from_slice(&frame.as_bytes()[cut..]),
        ];
        let incoming = stream::iter(chunks)
            .then(|bytes| async move {
                advance(Duration::from_millis(20)).await;
                Ok::<_, ()>(bytes)
            })
            .inspect(|part| tap.observe(part.as_ref().unwrap(), &mut times));
        let (tx, body) = relay_body();
        let (outcome, raw) = tokio::join!(
            relay_response(incoming, tx, ()),
            axum::body::to_bytes(body, 1024)
        );
        assert_eq!(outcome, Delivery::Complete);
        assert_eq!(raw.unwrap(), frame.as_bytes());
        assert_eq!(times.first_event_ms, Some(61));
        assert_eq!(times.first_text_ms, Some(101));
        assert!(tap.framer.is_none());
        assert!(!times.notes(101, None).contains("internal"));
    }

    #[tokio::test(start_paused = true)]
    async fn initial_text_and_openai_text_are_distinct_from_tool_calls_and_progress() {
        for (path, preliminary, text) in [
            (
                "/v1/messages",
                json!({"type":"content_block_start","content_block":{"type":"tool_use","name":"test"}}),
                json!({"type":"content_block_start","content_block":{"type":"text","text":"ok"}}),
            ),
            (
                "/v1/chat/completions",
                json!({"object":"chat.completion.chunk","choices":[{"delta":{"role":"assistant","content":"\n "}}]}),
                json!({"object":"chat.completion.chunk","choices":[{"delta":{"content":"ok"}}]}),
            ),
            (
                "/v1/responses",
                json!({"type":"response.function_call_arguments.delta","delta":"{}"}),
                json!({"type":"response.output_text.delta","delta":"ok"}),
            ),
            (
                "/v1/responses",
                json!({"type":"response.output_text.delta","delta":"\t "}),
                json!({"type":"response.output_text.delta","delta":"ok"}),
            ),
        ] {
            let mut tap = stream_tap(path, "text/event-stream");
            let mut times = clock();
            tap.observe(format!("data: {preliminary}\n\n").as_bytes(), &mut times);
            assert_eq!(times.first_event_ms, Some(0));
            assert_eq!(times.first_text_ms, None);
            advance(Duration::from_millis(13)).await;
            tap.observe(
                format!("data: {text}\n\ndata: [DONE]\n\n").as_bytes(),
                &mut times,
            );
            assert_eq!(times.first_text_ms, Some(13));
        }
    }

    #[tokio::test(start_paused = true)]
    async fn tap_limits_never_turn_a_malformed_or_non_streaming_response_into_a_sample() {
        for kind in ["text/event-stream", "application/json"] {
            let mut tap = stream_tap("/v1/messages", kind);
            let mut times = clock();
            if kind == "text/event-stream" {
                tap.observe(&vec![b'a'; MAX_FRAME + 1], &mut times);
            }
            assert!(tap.framer.is_none());
            tap.observe(b"data: {\"type\":\"message_start\"}\n\n", &mut times);
            let mut detail = json!({"first_ms":-1,"intake_ms":false,"message_start_ms":"5"});
            detail["private"] = json!("confidential");
            let notes = times.notes(0, Some(&detail));
            assert!(!notes.contains("slot_") && !notes.contains("confidential"));
            assert_eq!((times.first_event_ms, times.first_text_ms), (None, None));
        }
        let mut unrelated = Response::builder()
            .status(429)
            .body(axum::body::Body::empty())
            .unwrap();
        clock()
            .ingress
            .queue_rejection(&mut unrelated, "server-assigned");
        assert!(!unrelated.headers().contains_key("server-timing"));
    }
}
