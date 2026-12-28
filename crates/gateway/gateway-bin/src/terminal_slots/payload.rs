//! Only terminal inference and local counting accept large JSON bodies.
//! Hold a bounded byte reservation across upload, queueing and dispatch.
use super::{
    ApiKeyAuthRecord, Bytes, HeaderValue, Method, Parts, Reply, Response, StatusCode, Value,
    WireProtocol, client_admission, failure, header, invalid, keys, local_client, private,
    session_header, unavailable,
};
use crate::proxy::{localized_error_response, rendered_to_axum_response};
use gateway_proto::{
    convert::{InboundEndpointKind, parse_inbound_normalized},
    estimate_calibrated_flat_input_tokens, is_count_tokens_enabled,
    wire::{
        anthropic::render_anthropic_count_tokens, openai_responses::render_responses_input_tokens,
    },
};
use serde::{Deserialize, de::IgnoredAny};
use std::sync::Arc;
use tokio::sync::{Semaphore, SemaphorePermit};

pub(super) mod history;
pub(crate) mod legacy;
mod media;
pub(super) use media::materialize_images;

pub(super) fn remote_images(routing: &Value) -> bool {
    routing
        .pointer("/compatibility/materialize_remote_images")
        .and_then(Value::as_bool)
        .unwrap_or(true)
}

const MAX_UPLOAD: usize = 32 * 1024 * 1024;
static UPLOADS: Semaphore = Semaphore::const_new(4 * MAX_UPLOAD);

/// Keep only fields used for model authorization and receipt metadata. In
/// particular we never keep a second parsed copy of a base64 upload here.
#[derive(Deserialize)]
pub(super) struct ReceiptFields {
    pub model: Option<String>,
    pub stream: Option<bool>,
    pub tools: Option<Vec<IgnoredAny>>,
}

pub(crate) fn endpoint(method: &Method, path: &str) -> Option<InboundEndpointKind> {
    if method != Method::POST {
        return None;
    }
    use InboundEndpointKind::*;
    match path {
        "/v1/messages" | "/messages" => Some(AnthropicMessages),
        "/v1/chat/completions" | "/chat/completions" | "/v1/completions" | "/completions" => {
            Some(OpenAiChatCompletions)
        }
        "/v1/responses" | "/responses" => Some(OpenAiResponsesHttp),
        "/v1/messages/count_tokens" | "/messages/count_tokens" => Some(AnthropicCountTokens),
        "/v1/responses/input_tokens" | "/responses/input_tokens" => {
            Some(OpenAiResponsesInputTokens)
        }
        _ => None,
    }
}

pub(super) fn canonical_inference(method: &Method, path: &str) -> Option<&'static str> {
    match endpoint(method, path)? {
        InboundEndpointKind::AnthropicMessages => Some("/v1/messages"),
        InboundEndpointKind::OpenAiChatCompletions => Some("/v1/chat/completions"),
        InboundEndpointKind::OpenAiResponsesHttp => Some("/v1/responses"),
        _ => None,
    }
}

pub(crate) struct Reservation {
    pub limit: usize,
    expanded_limit: usize,
    budget: &'static Semaphore,
    permit: Option<SemaphorePermit<'static>>,
}

// The configured limit is distinct from the often much smaller Content-Length
// of an upload containing a URL. Both buffers can live until worker dispatch.
#[derive(Clone)]
struct Upload {
    limit: usize,
    budget: &'static Semaphore,
    _original: Arc<SemaphorePermit<'static>>,
    expanded: Option<Arc<SemaphorePermit<'static>>>,
}

impl Reservation {
    pub(crate) fn retain(self, parts: &mut Parts, size: usize) {
        if let Some(mut permit) = self.permit {
            // The decompressed size is now known. Release unused space before
            // waiting in the session queue. Ownership follows the request even
            // if it is moved into the detached receipt task on cancellation.
            let excess = permit.num_permits().saturating_sub(size);
            if excess > 0 {
                drop(permit.split(excess));
            }
            parts.extensions.insert(Upload {
                limit: self.expanded_limit,
                budget: self.budget,
                _original: Arc::new(permit),
                expanded: None,
            });
        }
    }
}

pub(crate) fn reserve(parts: &Parts, limit: usize, proto: WireProtocol) -> Reply<Reservation> {
    reserve_in(&UPLOADS, parts, limit, proto)
}

fn reserve_in(
    budget: &'static Semaphore,
    parts: &Parts,
    limit: usize,
    proto: WireProtocol,
) -> Reply<Reservation> {
    if !parts
        .extensions
        .get::<ApiKeyAuthRecord>()
        .is_some_and(|key| keys::is_terminal_key_id(&key.id))
    {
        return Ok(Reservation {
            limit,
            expanded_limit: limit,
            budget,
            permit: None,
        });
    }
    let Some(kind) = endpoint(&parts.method, parts.uri.path()) else {
        return Err(private());
    };
    if !local_client(parts) {
        return Err(private());
    }
    session_header(&parts.headers, !kind.is_count_tokens())?;
    let limit = limit.min(MAX_UPLOAD);
    let size = parts
        .headers
        .get(header::CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.parse::<usize>().ok());
    if size.is_some_and(|bytes| bytes > limit) {
        return Err(localized_error_response(
            proto,
            413,
            "payload_too_large",
            format!("terminal request exceeds {limit} bytes"),
        ));
    }
    // For encoded and chunked uploads we cannot infer a smaller maximum.
    // Applying the same cap to to_bytes and the decoder prevents underpayment
    // for malformed bodies and for requests compressed on the wire.
    let expanded_limit = limit;
    let limit = if parts.headers.contains_key(header::CONTENT_ENCODING)
        || parts.headers.contains_key(header::TRANSFER_ENCODING)
    {
        limit
    } else {
        size.unwrap_or(limit)
    };
    let permit = budget
        .try_acquire_many(limit as u32)
        .map_err(|_| upload_busy(proto))?;
    Ok(Reservation {
        limit,
        expanded_limit,
        budget,
        permit: Some(permit),
    })
}

fn upload_busy(proto: WireProtocol) -> Response {
    let mut r = localized_error_response(
        proto,
        429,
        "terminal_upload_busy",
        "本机附件请求过多，请稍后重试。",
    );
    r.headers_mut()
        .insert(header::RETRY_AFTER, HeaderValue::from_static("1"));
    r
}

/// Uses vm2api's normal wire parser, estimator and response types after the
/// ordinary scope, quota and RPM-peek gates. No VM, provider or billing calls.
pub(crate) async fn count(
    key: ApiKeyAuthRecord,
    parts: Parts,
    body: Bytes,
    clients: client_admission::Policy,
) -> Response {
    let kind = clients.kind.clone();
    if !local_client(&parts)
        || endpoint(&parts.method, parts.uri.path()).as_ref() != Some(&kind)
        || !kind.is_count_tokens()
    {
        return private();
    }
    if !is_count_tokens_enabled(&clients.routing.raw) {
        return failure(
            StatusCode::NOT_FOUND,
            "count_tokens_disabled",
            "本地 Token 估算已关闭。",
        );
    }
    // The parser can be CPU-intensive for attachments. Move the reservation
    // with the work so cancellation cannot create unbounded background jobs.
    tokio::task::spawn_blocking(move || {
        let Some(request) = (if kind == InboundEndpointKind::OpenAiResponsesInputTokens {
            history::parse(&body, &parts.headers)
        } else {
            parse_inbound_normalized(&kind, &body, &parts.headers).ok()
        }) else {
            return invalid();
        };
        let model = request.facts.requested_model.trim();
        let model = match (&kind, model) {
            (InboundEndpointKind::OpenAiResponsesInputTokens, "") => "sonnet",
            (_, "") => return invalid(),
            (_, name) => name,
        };
        if !key.allows_model(model) {
            return failure(
                StatusCode::FORBIDDEN,
                "model_disabled",
                "该密钥不允许此模型。",
            );
        }
        if let Some(response) = clients.check(&key, &parts, &body, model) {
            return response;
        }
        let has_history = request.passthrough.previous_response_id.is_some();
        let tokens = if kind == InboundEndpointKind::OpenAiResponsesInputTokens {
            let Some(tokens) = history::count(&key, model, &parts.headers, &body, &request) else {
                return failure(
                    StatusCode::BAD_REQUEST,
                    "count_requires_history",
                    "上次响应不可用、已过期或与当前会话不匹配。请传完整历史并移除 previous_response_id。",
                );
            };
            tokens
        } else if has_history {
            return failure(
                StatusCode::BAD_REQUEST,
                "count_requires_history",
                "请传完整历史，不要传 previous_response_id。",
            );
        } else {
            estimate_calibrated_flat_input_tokens(&request, false)
        };
        let rendered = match kind {
            InboundEndpointKind::AnthropicCountTokens => render_anthropic_count_tokens(tokens),
            InboundEndpointKind::OpenAiResponsesInputTokens => {
                render_responses_input_tokens(tokens)
            }
            _ => return private(),
        };
        let mut response = rendered_to_axum_response(rendered);
        response
            .headers_mut()
            .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
        response
            .headers_mut()
            .insert("x-token-count-mode", HeaderValue::from_static("local"));
        if has_history {
            response.headers_mut().insert(
                "x-orbit-token-history",
                HeaderValue::from_static("estimated"),
            );
        }
        response
    })
    .await
    .unwrap_or_else(|_| unavailable())
}

#[cfg(test)]
mod tests;
