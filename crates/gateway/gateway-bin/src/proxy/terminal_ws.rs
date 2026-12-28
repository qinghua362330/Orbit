//! Responses WebSocket for a native guest. There is one authority for a turn:
//! the HTTP terminal path owns admission, tool pairing, billing and cancellation.
//! Never send this socket to the regular account scheduler or reconstruct a
//! completed conversation from client-supplied output.
use super::ws_codec::{
    CodexWindow, RESPONSES_WS_REPLAY_MAX_BYTES, RESPONSES_WS_REPLAY_MAX_ITEMS, WsTurnObserver,
    codex_upstream_transport_is_http, decode_ws_response_create_envelope,
    is_responses_websocket_enabled, is_ws_protocol_warmup, ws_error_frame_value,
    ws_extract_request_defaults, ws_http_error_to_frame, ws_input_contains_prior_assistant_turn,
    ws_previous_not_found, ws_upgrade_header_session_id,
};
use super::ws_session::{WsIngressAction, handle_ws_incoming_message};
use super::{
    GatewayDataPlane, GatewayHttpState, KeyOperation, authenticate_and_check_quota,
    handle_unified_http, image_key, localized_error_response,
};
use crate::handover::InflightGuard;
use axum::body::{Body, to_bytes};
use axum::extract::ws::{Message, WebSocket, WebSocketUpgrade};
use axum::extract::{ConnectInfo, FromRequestParts, Request};
use axum::http::{HeaderMap, HeaderValue, Method, Uri, header};
use axum::response::{IntoResponse, Response};
use futures_util::StreamExt;
use gateway_ir::WireProtocol;
use gateway_proto::Utf8SseFrameDecoder;
use gateway_proto::wire::InboundParser;
use gateway_proto::wire::openai_responses::{OpenAiResponsesWireParser, render_ws_warmup_events};
use gateway_store::ApiKeyAuthRecord;
use gateway_upstream::{InboundEndpointKind, PreviousResponseStore};
use serde_json::{Map, Value, json};
use std::collections::VecDeque;
use std::net::SocketAddr;
use std::sync::atomic::Ordering;
use std::time::Duration;
use tokio::sync::{Semaphore, SemaphorePermit};
use tokio::time::{Instant, Interval, MissedTickBehavior};
use vm2_panel::handlers::keys;

type Object = Map<String, Value>;
const MAX_FRAME: usize = 32 * 1024 * 1024;
const MAX_ERROR: usize = 64 * 1024;
// The HTTP upload reservation takes over at dispatch. Bound what is waiting
// *before* it, including idle connections holding a warmup or tool defaults.
static BUFFER: Semaphore = Semaphore::const_new(4 * MAX_FRAME);

fn reserve(bytes: usize) -> Result<SemaphorePermit<'static>, Value> {
    BUFFER.try_acquire_many(bytes as u32).map_err(|_| {
        ws_error_frame_value(
            429,
            "rate_limit_error",
            "terminal_upload_busy",
            "Terminal WebSocket buffer is full",
            None,
            None,
            None,
        )
    })
}

fn invalid(code: &str, detail: &str) -> Value {
    ws_error_frame_value(400, "invalid_request_error", code, detail, None, None, None)
}

fn denied() -> Response {
    localized_error_response(
        WireProtocol::OpenAiResponses,
        403,
        "terminal_scope_forbidden",
        "This key only authorizes its original terminal slot and origin",
    )
}

fn same_key(left: &ApiKeyAuthRecord, right: &ApiKeyAuthRecord) -> bool {
    keys::terminal_slot_id(&left.id).is_some()
        && left.id == right.id
        && left.owner_id == right.owner_id
        && left.key_hash == right.key_hash
        && super::authorize_key_operation(right, KeyOperation::Other)
}

pub(crate) fn enabled(dp: &GatewayDataPlane) -> bool {
    let routing = dp.fleet_store.routing();
    is_responses_websocket_enabled(&routing.raw)
        && dp
            .fleet_store
            .routing_for_vendor(routing, "anthropic")
            .raw
            .pointer("/websocket/enabled")
            != Some(&Value::Bool(false))
}

pub(super) async fn upgrade(
    state: &GatewayHttpState,
    req: Request,
    inflight: InflightGuard,
) -> Response {
    let Some(dp) = state.dataplane.as_ref() else {
        return localized_error_response(
            WireProtocol::OpenAiResponses,
            503,
            "dataplane_unwired",
            "Terminal data plane unavailable",
        );
    };
    let (mut parts, _) = req.into_parts();
    if !crate::terminal_slots::local_client(&parts) {
        return denied();
    }
    let Some(peer) = parts.extensions.get::<ConnectInfo<SocketAddr>>().copied() else {
        return denied();
    };
    if !enabled(dp) {
        return localized_error_response(
            WireProtocol::OpenAiResponses,
            403,
            "websocket_disabled",
            "Responses WebSocket is disabled for this provider",
        );
    }
    let Some(binding) = parts.extensions.remove::<ApiKeyAuthRecord>() else {
        return denied();
    };
    let key = match authenticate_and_check_quota(
        dp,
        state.rate_limiter.as_ref(),
        &parts.headers,
        &parts.uri,
        WireProtocol::OpenAiResponses,
    )
    .await
    {
        Ok(key) if same_key(&binding, &key) => key,
        Ok(_) => return denied(),
        Err(error) => return error,
    };
    let ws = match WebSocketUpgrade::from_request_parts(&mut parts, &()).await {
        Ok(upgrade) => upgrade,
        Err(error) => return error.into_response(),
    };
    let limit = crate::config::resolve_inbound_body_limit_bytes(
        &dp.fleet_store.routing().raw,
        state.max_body_bytes,
    )
    .min(MAX_FRAME);
    let origin = Origin {
        peer,
        headers: parts.headers,
        uri: parts.uri,
        key,
    };
    let state = state.clone();
    ws.max_frame_size(limit)
        .max_message_size(limit)
        .on_upgrade(move |socket| async move {
            let _inflight = inflight;
            let Some(dp) = state.dataplane.as_ref() else {
                return;
            };
            let mut conn = Connection {
                socket,
                dp,
                limit,
                queue: VecDeque::new(),
                permits: VecDeque::new(),
                bytes: 0,
                ping: None,
            };
            conn.run(&state, origin).await;
        })
}

struct Origin {
    peer: ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    uri: Uri,
    key: ApiKeyAuthRecord,
}

impl Origin {
    // Recheck the original credential on every frame. A missing or changed
    // record cannot fall through to ordinary HTTP discovery. HTTP does the
    // actual quota, RPM, concurrency, model, queue and receipt work once.
    async fn start(&self, state: &GatewayHttpState, turn: &Turn) -> Result<Response, Value> {
        let key = match image_key::check_credentials(
            state,
            &self.headers,
            &self.uri,
            KeyOperation::Other,
            None,
        )
        .await
        {
            Ok(Some(key)) if same_key(&self.key, &key) => key,
            Ok(_) => {
                return Err(ws_error_frame_value(
                    401,
                    "authentication_error",
                    "authentication_error",
                    "Reconnect with the current terminal key",
                    None,
                    None,
                    None,
                ));
            }
            Err(e) => return Err(error_frame(e).await),
        };
        let request = self.post(key, turn);
        let response = handle_unified_http(
            state,
            InboundEndpointKind::OpenAiResponsesHttp,
            request,
            state.handover.track_request(),
        )
        .await;
        if !response.status().is_success() {
            return Err(error_frame(response).await);
        }
        if !response
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .is_some_and(|v| {
                v.split(';')
                    .next()
                    .is_some_and(|kind| kind.trim().eq_ignore_ascii_case("text/event-stream"))
            })
        {
            return Err(stream_error());
        }
        Ok(response)
    }

    fn post(&self, key: ApiKeyAuthRecord, turn: &Turn) -> Request {
        let mut request = Request::new(Body::from(turn.payload.clone()));
        *request.method_mut() = Method::POST;
        *request.uri_mut() = self.uri.clone();
        request.extensions_mut().insert(self.peer);
        request.extensions_mut().insert(key);
        let h = request.headers_mut();
        h.clone_from(&self.headers);
        // No stale handshake lengths, compression flags or request IDs. Do
        // retain Host, Origin, peer, edge fields and credentials for rechecks.
        for name in [
            "connection",
            "upgrade",
            "sec-websocket-key",
            "sec-websocket-version",
            "sec-websocket-protocol",
            "sec-websocket-extensions",
            "transfer-encoding",
            "content-encoding",
            "x-request-id",
            "x-client-request-id",
            "x-session-id",
            "x-conversation-id",
            "x-claude-code-session-id",
        ] {
            h.remove(name);
        }
        h.insert(
            header::CONTENT_TYPE,
            HeaderValue::from_static("application/json"),
        );
        h.insert(
            header::CONTENT_LENGTH,
            HeaderValue::from(turn.payload.len()),
        );
        if let Some(label) = &turn.next.label {
            // A client-side thread UUID is a label, not a guest --resume target.
            h.insert("x-conversation-id", label.clone());
        }
        request
    }
}

async fn error_frame(response: Response) -> Value {
    let (parts, body) = response.into_parts();
    let status = parts.status.as_u16();
    let data = to_bytes(body, MAX_ERROR).await.unwrap_or_default();
    let mut frame = ws_http_error_to_frame(status, &data);
    // Allow-list only the retry decision, bounded delay and request handle.
    if matches!(status, 409 | 410) {
        frame["headers"]["x-should-retry"] = json!("false");
    }
    if matches!(status, 429 | 503) {
        let mut values = parts.headers.get_all(header::RETRY_AFTER).iter();
        if let (Some(raw), None) = (values.next(), values.next())
            && let Ok(delay) = raw.to_str()
            && delay.len() <= 6
            && delay.bytes().all(|b| b.is_ascii_digit())
            && let Ok(n @ 1..=605_100) = delay.parse::<u64>()
        {
            frame["headers"]["retry-after"] = json!(n.to_string());
        }
    }
    if let Some(id) = parts
        .headers
        .get("x-request-id")
        .and_then(|v| v.to_str().ok())
        && !id.is_empty()
        && id.len() <= 128
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_-.".contains(&b))
    {
        frame["request_id"] = json!(id);
        frame["headers"]["x-request-id"] = json!(id);
        frame["headers"]["x-gateway-request-id"] = json!(id);
    }
    frame
}

// Keep only live native handles and configuration. A warmup has no guest
// handle, so its input lives on this socket until the next turn consumes it.
const MAX_HANDLE: usize = 256;

struct Continuation {
    id: String,
    label: Option<HeaderValue>,
    user: Option<[u8; 32]>,
    defaults: Vec<u8>,
    warmup: bool,
    window: Option<CodexWindow>,
    buffer: SemaphorePermit<'static>,
}

// Owned by just one upgraded socket and its immutable key binding. An
// explicit response ID may select an earlier independent chain. Labels
// alone never authorize jumping to another chain, including after cancel.
#[derive(Default)]
struct Chains {
    live: VecDeque<Continuation>,
    spent: VecDeque<String>,
    implicit: bool,
}

impl Chains {
    fn lookup(&self, previous: Option<&str>) -> Result<Option<&Continuation>, Value> {
        match previous {
            Some(id) if self.spent.iter().any(|s| s == id) => Err(ws_previous_not_found()),
            Some(id) => Ok(self.live.iter().find(|entry| entry.id == id)),
            None if self.implicit => Ok(self.live.back()),
            None => Ok(None),
        }
    }

    // A pre-claim refusal (e.g. a wrong tool ID) must not consume anything.
    // Retiring a handle drops its defaults, leaving just a bounded tombstone.
    fn finish(&mut self, consumed: Option<String>, next: Option<Continuation>) {
        self.implicit = next.is_some();
        if let Some(id) = consumed {
            self.live.retain(|item| item.id != id);
            self.spent.push_back(id);
            if self.spent.len() > RESPONSES_WS_REPLAY_MAX_ITEMS {
                self.spent.pop_front();
            }
        }
        let Some(next) = next else { return };
        self.live.retain(|item| item.id != next.id);
        self.live.push_back(next);
        let mut bytes: usize = self.live.iter().map(|item| item.buffer.num_permits()).sum();
        while self.live.len() > RESPONSES_WS_REPLAY_MAX_ITEMS
            || bytes > RESPONSES_WS_REPLAY_MAX_BYTES
        {
            let Some(oldest) = self.live.pop_front() else {
                break;
            };
            bytes -= oldest.buffer.num_permits();
        }
    }
}

struct Turn {
    payload: bytes::Bytes,
    consumed: Option<String>,
    next: Continuation,
}

// The guest also partitions sessions by metadata.user_id. A local warmup
// has not reached it yet, so independently fence its input on this socket.
// Never infer a different caller's user_id from inherited request defaults.
fn user_scope(body: &Object) -> Result<Option<[u8; 32]>, Value> {
    use sha2::{Digest, Sha256};
    let metadata = body.get("metadata").filter(|v| !v.is_null());
    if metadata.is_some_and(|v| !v.is_object()) {
        return Err(invalid("invalid_request", "Expected metadata object"));
    }
    match metadata.and_then(|m| m.get("user_id")) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(user)) if user.is_empty() => Ok(None),
        Some(Value::String(user)) if user.chars().count() <= 2048 => {
            Ok(Some(Sha256::digest(user.as_bytes()).into()))
        }
        _ => Err(invalid("invalid_request", "Invalid metadata.user_id")),
    }
}

fn label(headers: &HeaderMap, body: &mut Object) -> Result<(Option<HeaderValue>, bool), Value> {
    let invalid_label = || invalid("invalid_session", "Invalid or conflicting session label");
    let mut from_header = None;
    for k in [
        "x-session-id",
        "x-conversation-id",
        "x-claude-code-session-id",
    ] {
        let mut entries = headers.get_all(k).iter();
        if let Some(v) = entries.next() {
            if entries.next().is_some() || from_header.is_some_and(|old| old != v) {
                return Err(invalid_label());
            }
            from_header = Some(v);
        }
    }
    // The generic WS codec also uses turn_id and prompt_cache_key for
    // routing. Neither is a durable native conversation selector. A change
    // between a function call and its result must not orphan the handoff.
    let frame = ["session_id", "conversation_id", "conversation"]
        .into_iter()
        .find_map(|key| body.get(key)?.as_str())
        .or_else(|| {
            let metadata = body.get("client_metadata")?.as_object()?;
            ["session_id", "conversation_id", "thread_id"]
                .into_iter()
                .find_map(|key| metadata.get(key)?.as_str())
        });
    let supplied = frame.is_some();
    let selected = frame
        .map(str::to_owned)
        .or_else(|| ws_upgrade_header_session_id(headers))
        .or_else(|| from_header.and_then(|v| v.to_str().ok()).map(str::to_owned));
    for field in ["session_id", "conversation_id", "conversation"] {
        if let Some(val) = body.remove(field)
            && !val.is_null()
            && val.as_str().is_none_or(|s| s.trim().is_empty())
        {
            return Err(invalid_label());
        }
    }
    let Some(label) = selected else {
        return if from_header.is_some() {
            Err(invalid_label())
        } else {
            Ok((None, false))
        };
    };
    if !(1..=128).contains(&label.len())
        || !label
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._:@+-".contains(&b))
    {
        return Err(invalid_label());
    }
    let mut label = HeaderValue::from_str(&label).map_err(|_| invalid_label())?;
    label.set_sensitive(true);
    Ok((Some(label), supplied))
}

fn too_large() -> Value {
    ws_error_frame_value(
        413,
        "invalid_request_error",
        "payload_too_large",
        "Responses WebSocket message exceeds the allowed buffer",
        None,
        None,
        None,
    )
}

impl Turn {
    fn decode<'a>(
        frame: &[u8],
        headers: &HeaderMap,
        lookup: impl FnOnce(Option<&str>) -> Result<Option<&'a Continuation>, Value>,
        limit: usize,
    ) -> Result<Self, Value> {
        // Never let an inner generate=true turn an outer warmup into billed
        // work. Preserve an explicit null previous ID as a conversation reset.
        let mut body = decode_ws_response_create_envelope(
            frame,
            &[
                "generate",
                "store",
                "previous_response_id",
                "session_id",
                "conversation_id",
                "conversation",
                "client_metadata",
            ],
        )?;
        let warmup = is_ws_protocol_warmup(&body);
        if !warmup
            && let Some(v) = body.remove("generate")
            && v != Value::Bool(true)
        {
            return Err(invalid(
                "invalid_generate",
                "Use generate=false only for a no-store warmup",
            ));
        }
        let user = user_scope(&body)?;
        let (mut label, supplied) = label(headers, &mut body)?;
        let implicit = !warmup
            && !body.contains_key("previous_response_id")
            && !body
                .get("input")
                .and_then(Value::as_array)
                .is_some_and(|items| ws_input_contains_prior_assistant_turn(items));
        let previous = body.get("previous_response_id").filter(|v| !v.is_null());
        if previous.is_some_and(|v| {
            v.as_str()
                .is_none_or(|s| !s.starts_with("resp_") || s.len() > MAX_HANDLE)
        }) {
            return Err(invalid(
                "invalid_previous_response_id",
                "Invalid previous_response_id",
            ));
        }
        let previous = previous.and_then(Value::as_str);
        let last = lookup(previous)?;
        let mut consumed = previous.map(str::to_owned);
        if let Some(prior) = last.filter(|p| {
            previous == Some(p.id.as_str())
                || (implicit
                    && user == p.user
                    && (!supplied || label == p.label)
                    && !p.window.is_some_and(|window| window.replaced_by(&body)))
        }) {
            if user != prior.user || (supplied && label != prior.label) {
                return Err(ws_previous_not_found());
            }
            consumed = Some(prior.id.clone());
            label.clone_from(&prior.label);
            let mut defaults: Object =
                serde_json::from_slice(&prior.defaults).map_err(|_| ws_previous_not_found())?;
            // Different spellings of the same limit must not be merged.
            let limits = ["max_tokens", "max_output_tokens", "max_completion_tokens"];
            if limits.iter().any(|&name| body.contains_key(name)) {
                for name in limits {
                    defaults.remove(name);
                }
            }
            if prior.warmup {
                body.remove("previous_response_id");
                let mut prefix = input_items(defaults.remove("input"))?;
                if !prefix.is_empty() {
                    prefix.extend(input_items(body.remove("input"))?);
                    body.insert("input".into(), Value::Array(prefix));
                }
            } else {
                // Keep the previous id for the guest to verify. Re-injecting a
                // complete transcript would lose pending tool and CLI state.
                body.insert("previous_response_id".into(), json!(prior.id));
            }
            for (k, v) in defaults {
                body.entry(k).or_insert(v);
            }
        } else if previous.is_some_and(|id| id.starts_with(PreviousResponseStore::WS_WARMUP_PREFIX))
        {
            return Err(ws_previous_not_found());
        }
        if warmup
            && body
                .get("previous_response_id")
                .is_some_and(|v| !v.is_null())
        {
            // A real guest handle can't be consumed by a local-only warmup.
            return Err(invalid(
                "unsupported_prewarm",
                "Warm up before a native response",
            ));
        }
        let payload =
            serde_json::to_vec(&body).map_err(|_| invalid("invalid_request", "Invalid request"))?;
        if payload.len() > limit {
            return Err(too_large());
        }
        let mut defaults = ws_extract_request_defaults(&body).unwrap_or_default();
        for key in [
            "model",
            "max_output_tokens",
            "max_tokens",
            "max_completion_tokens",
            "reasoning",
            "reasoning_effort",
            "effort",
            "inference_geo",
            "text",
            "output_config",
        ] {
            if let Some(v) = body.remove(key) {
                defaults.insert(key.to_owned(), v);
            }
        }
        if warmup && let Some(v) = body.remove("input") {
            defaults.insert("input".to_owned(), v);
        }
        let defaults = serde_json::to_vec(&defaults)
            .map_err(|_| invalid("invalid_request", "Invalid request"))?;
        let bytes = defaults.len() + MAX_HANDLE + label.as_ref().map_or(0, HeaderValue::len);
        if bytes > RESPONSES_WS_REPLAY_MAX_BYTES {
            return Err(too_large());
        }
        let next = Continuation {
            id: String::new(),
            label,
            user,
            warmup,
            window: if warmup {
                None
            } else {
                CodexWindow::from_frame(&body)
            },
            buffer: reserve(bytes)?,
            defaults,
        };
        Ok(Self {
            payload: payload.into(),
            consumed,
            next,
        })
    }

    async fn warmup(
        &mut self,
        state: &GatewayHttpState,
        dp: &GatewayDataPlane,
        origin: &Origin,
        routing: &Value,
    ) -> Result<Vec<String>, Value> {
        let key = match authenticate_and_check_quota(
            dp,
            state.rate_limiter.as_ref(),
            &origin.headers,
            &origin.uri,
            WireProtocol::OpenAiResponses,
        )
        .await
        {
            Ok(key) if same_key(&origin.key, &key) => key,
            Ok(_) => return Err(error_frame(denied()).await),
            Err(e) => return Err(error_frame(e).await),
        };
        if codex_upstream_transport_is_http(routing) {
            return Err(invalid(
                "unsupported_prewarm",
                "generate=false warmup requires upstream WebSocket",
            ));
        }
        let parsed = OpenAiResponsesWireParser
            .parse(&self.payload, &origin.headers)
            .map_err(|_| invalid("invalid_request", "Invalid warmup payload"))?;
        let model = &parsed.facts.requested_model;
        if !key.allows_model(model) {
            return Err(ws_error_frame_value(
                403,
                "permission_error",
                "model_disabled",
                "Model not allowed for this key",
                None,
                None,
                None,
            ));
        }
        self.next.id = format!(
            "{}{}",
            PreviousResponseStore::WS_WARMUP_PREFIX,
            uuid::Uuid::new_v4().simple()
        );
        Ok(render_ws_warmup_events(model, Some(&self.next.id)))
    }
}

fn input_items(value: Option<Value>) -> Result<Vec<Value>, Value> {
    match value {
        None | Some(Value::Null) => Ok(Vec::new()),
        Some(Value::String(s)) if s.is_empty() => Ok(Vec::new()),
        Some(Value::String(s)) => Ok(vec![json!({"type":"message", "role":"user", "content":s})]),
        Some(Value::Array(items)) => Ok(items),
        _ => Err(invalid("invalid_request", "Expected string or array input")),
    }
}

fn stream_error() -> Value {
    ws_error_frame_value(
        502,
        "api_error",
        "terminal_stream_interrupted",
        "Terminal response ended without a complete Responses event",
        None,
        None,
        None,
    )
}

struct Connection<'a> {
    socket: WebSocket,
    dp: &'a GatewayDataPlane,
    limit: usize,
    queue: VecDeque<Vec<u8>>,
    permits: VecDeque<SemaphorePermit<'static>>,
    bytes: usize,
    ping: Option<Interval>,
}

enum Stop {
    Closed,
    Interrupted,
    Error(Value),
}

impl From<Value> for Stop {
    fn from(value: Value) -> Self {
        Self::Error(value)
    }
}

const SEND_WAIT: Duration = Duration::from_secs(15);

impl Connection<'_> {
    async fn send(&mut self, msg: Message) -> Result<(), Stop> {
        match tokio::time::timeout(SEND_WAIT, self.socket.send(msg)).await {
            Ok(Ok(())) => Ok(()),
            _ => Err(Stop::Closed),
        }
    }

    // Share upstream's text-only, ping, interrupt and bounded receive queue.
    async fn receive(
        &mut self,
        message: Option<Result<Message, axum::Error>>,
        active: bool,
        id: Option<&str>,
    ) -> Result<(), Stop> {
        let old_bytes = self.bytes;
        let action = tokio::time::timeout(
            SEND_WAIT,
            handle_ws_incoming_message(
                &mut self.socket,
                self.dp,
                message,
                &mut self.queue,
                &mut self.bytes,
                self.limit,
                active,
                id,
            ),
        )
        .await
        .map_err(|_| Stop::Closed)?;
        match action {
            WsIngressAction::Closed => return Err(Stop::Closed),
            WsIngressAction::InterruptActive => return Err(Stop::Interrupted),
            WsIngressAction::Continue => {}
        }
        if self.bytes > old_bytes {
            match reserve(self.bytes - old_bytes) {
                Ok(permit) => self.permits.push_back(permit),
                Err(frame) => {
                    let _ = self.send(Message::Text(frame.to_string().into())).await;
                    return Err(Stop::Closed);
                }
            }
        }
        Ok(())
    }

    async fn wait<T>(
        &mut self,
        operation: impl Future<Output = T>,
        observer: &mut WsTurnObserver,
    ) -> Result<T, Stop> {
        tokio::pin!(operation);
        loop {
            tokio::select! {
                result = &mut operation => return Ok(result),
                msg = self.socket.recv() => {
                    let active = observer.terminal.is_none();
                    match self.receive(msg, active, observer.response_id.as_deref()).await {
                        Err(Stop::Interrupted) => {
                            if let Some(event) = observer.interrupt() {
                                self.send(Message::Text(event.into())).await?;
                            }
                            return Err(Stop::Interrupted);
                        }
                        result => result?,
                    }
                }
                () = async {
                    match self.ping.as_mut() {
                        Some(interval) => { interval.tick().await; }
                        None => std::future::pending::<()>().await,
                    }
                } => self.send(Message::Ping(bytes::Bytes::new())).await?,
            }
        }
    }

    async fn relay(
        &mut self,
        response: Response,
        observer: &mut WsTurnObserver,
    ) -> Result<(), Stop> {
        let mut stream = response.into_body().into_data_stream();
        let mut decoder = Utf8SseFrameDecoder::new(gateway_proto::MAX_BUFFER_BYTES);
        // Keep polling the HTTP body to EOF, even after response.completed.
        // The terminal relay uses that final poll to confirm delivery.
        loop {
            let chunk = self.wait(stream.next(), observer).await?;
            let Some(chunk) = chunk else { break };
            let chunk = chunk.map_err(|_| stream_error())?;
            let frames = decoder.push_events(&chunk).map_err(|_| stream_error())?;
            for (_, data) in frames {
                if event(observer, &data)? {
                    self.send(Message::Text(data.into())).await?;
                }
            }
        }
        if observer.terminal.is_none() {
            return Err(stream_error().into());
        }
        Ok(())
    }

    async fn turn(
        &mut self,
        state: &GatewayHttpState,
        origin: &Origin,
        mut turn: Turn,
        upload: SemaphorePermit<'static>,
    ) -> Result<Option<Continuation>, Stop> {
        if state.handover.is_shutting_down() || state.restoring.load(Ordering::Acquire) {
            return Err(ws_error_frame_value(
                503,
                "api_error",
                "controller_draining",
                "Gateway is switching versions; retry shortly",
                None,
                None,
                None,
            )
            .into());
        }
        if !enabled(self.dp) {
            return Err(ws_error_frame_value(
                403,
                "permission_error",
                "websocket_disabled",
                "Responses WebSocket is disabled for this provider",
                None,
                None,
                None,
            )
            .into());
        }
        let routing = self
            .dp
            .fleet_store
            .routing_for_vendor(self.dp.fleet_store.routing(), "anthropic");
        if turn.next.warmup {
            for event in turn.warmup(state, self.dp, origin, &routing.raw).await? {
                self.send(Message::Text(event.into())).await?;
            }
            return Ok(Some(turn.next));
        }
        let keepalive = gateway_proto::stream_keepalive_ms(Some(&routing.raw), Some(15_000));
        self.ping = (keepalive > 0).then(|| {
            let period = Duration::from_millis(keepalive);
            let mut interval = tokio::time::interval_at(Instant::now() + period, period);
            interval.set_missed_tick_behavior(MissedTickBehavior::Delay);
            interval
        });
        let mut observer = WsTurnObserver::default();
        let response = self
            .wait(origin.start(state, &turn), &mut observer)
            .await??;
        drop(turn.payload);
        drop(upload);
        self.relay(response, &mut observer).await?;
        if observer.terminal == Some("completed")
            && let Some(id) = observer
                .response_id
                .filter(|id| id.starts_with("resp_") && id.len() <= MAX_HANDLE)
        {
            turn.next.id = id;
            return Ok(Some(turn.next));
        }
        Ok(None)
    }

    async fn run(&mut self, state: &GatewayHttpState, origin: Origin) {
        let mut chains = Chains::default();
        loop {
            while self.queue.is_empty() {
                let msg = self.socket.recv().await;
                if self.receive(msg, false, None).await.is_err() {
                    return;
                }
            }
            let (Some(frame), Some(permit)) = (self.queue.pop_front(), self.permits.pop_front())
            else {
                return;
            };
            self.bytes = self.bytes.saturating_sub(frame.len());
            let decoded = Turn::decode(&frame, &origin.headers, |id| chains.lookup(id), self.limit);
            drop(frame);
            let mut turn = match decoded {
                Ok(turn) => turn,
                Err(error) => {
                    if self
                        .send(Message::Text(error.to_string().into()))
                        .await
                        .is_err()
                    {
                        return;
                    }
                    continue;
                }
            };
            let consumed = turn.consumed.take();
            match self.turn(state, &origin, turn, permit).await {
                Ok(next) => chains.finish(consumed, next),
                Err(Stop::Closed) => return,
                Err(Stop::Interrupted) => chains.finish(consumed, None),
                Err(Stop::Error(error)) => {
                    if error["error"]["code"] == "terminal_stream_interrupted" {
                        chains.finish(consumed, None);
                    }
                    if self
                        .send(Message::Text(error.to_string().into()))
                        .await
                        .is_err()
                    {
                        return;
                    }
                }
            }
        }
    }
}

// Keep native Responses JSON verbatim. Do not forward SSE comments, [DONE],
// malformed data, or invent a successful end on a cut connection.
fn event(observer: &mut WsTurnObserver, data: &str) -> Result<bool, Value> {
    if observer.terminal.is_some() || data.trim() == "[DONE]" {
        return Ok(false);
    }
    #[derive(serde::Deserialize)]
    struct Envelope<'a> {
        #[serde(rename = "type")]
        kind: &'a str,
    }
    let frame: Envelope<'_> = serde_json::from_str(data).map_err(|_| stream_error())?;
    if frame.kind == "ping" {
        return Ok(false);
    }
    if !(frame.kind.starts_with("response.") || frame.kind == "error") {
        return Err(stream_error());
    }
    observer.observe_frame_str(data);
    Ok(true)
}

#[cfg(test)]
mod tests;
