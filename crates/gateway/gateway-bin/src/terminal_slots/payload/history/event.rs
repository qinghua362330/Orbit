//! Bounded tap. The guest emits the entire final output in response.completed.
//! Never add deltas, a usage report, or an unfinished tool to the subtotal.
use super::{
    HeaderMap, InboundEndpointKind, Tag, Value, item_cost, parse_inbound, response_tag, session,
    tag, tool_set,
};
use gateway_proto::sse::{Utf8SseFrameDecoder, parse_sse_frame_event};
use serde::{Deserialize, de::IgnoredAny};
use serde_json::value::RawValue;

pub(super) const MAX_FRAME: usize = 512 * 1024;
const MAX_STREAM: usize = 8 * 1024 * 1024;

pub(super) struct Completed {
    pub id: Tag,
    pub model: Tag,
    pub session: Tag,
    pub continuation: bool,
    pub pending: Tag,
    pub tokens: u64,
}

pub(super) struct Decoder {
    session: Tag,
    continuation: bool,
    input: Body,
}

enum Body {
    Json(Vec<u8>),
    Sse {
        framer: Utf8SseFrameDecoder,
        received: usize,
        created: Option<Tag>,
        done: Option<Summary>,
    },
}

struct Summary {
    id: Tag,
    model: Tag,
    pending: Tag,
    tokens: u64,
}

fn single<'a>(headers: &'a HeaderMap, name: &'static str) -> Option<&'a str> {
    let mut values = headers.get_all(name).iter();
    let value = values.next()?.to_str().ok()?;
    values.next().is_none().then_some(value)
}

impl Decoder {
    pub(super) fn new(response: &reqwest::Response) -> Option<Self> {
        if response.status() != http::StatusCode::OK {
            return None;
        }
        let headers = response.headers();
        let sid = single(headers, "x-session-id").filter(|sid| session(sid))?;
        let continuation = match single(headers, "x-orbit-history")? {
            "new" | "imported" => false,
            "warm" | "resumed" | "tool" => true,
            _ => return None,
        };
        let ty = single(headers, "content-type")?.split(';').next()?.trim();
        let input = if ty.eq_ignore_ascii_case("application/json") {
            Body::Json(Vec::new())
        } else if ty.eq_ignore_ascii_case("text/event-stream") {
            Body::Sse {
                framer: Utf8SseFrameDecoder::new(MAX_FRAME + 8192),
                received: 0,
                created: None,
                done: None,
            }
        } else {
            return None;
        };
        Some(Self {
            session: tag(&[sid]),
            continuation,
            input,
        })
    }

    pub(super) fn push(&mut self, chunk: &[u8]) -> Option<()> {
        match &mut self.input {
            Body::Json(data) => {
                if data.len().saturating_add(chunk.len()) > MAX_FRAME {
                    return None;
                }
                data.extend_from_slice(chunk);
            }
            Body::Sse {
                framer,
                received,
                created,
                done,
            } => {
                *received = received.checked_add(chunk.len())?;
                if *received > MAX_STREAM {
                    return None;
                }
                for part in chunk.chunks(8192) {
                    for frame in framer.push(part).ok()? {
                        if frame.len() > MAX_FRAME || std::str::from_utf8(&frame).is_err() {
                            return None;
                        }
                        let Some((name, data)) = parse_sse_frame_event(&frame) else {
                            continue;
                        };
                        let event: Event<'_> = serde_json::from_str(&data).ok()?;
                        if done.is_some() || name.is_some_and(|v| v != event.kind) {
                            return None;
                        }
                        match event.kind {
                            "response.created" | "response.in_progress" => {
                                let start: Start<'_> =
                                    serde_json::from_str(event.response?.get()).ok()?;
                                let id = response_tag(start.id)?;
                                if (event.kind == "response.created" && created.is_some())
                                    || (event.kind == "response.in_progress"
                                        && *created != Some(id))
                                {
                                    return None;
                                }
                                *created = Some(id);
                            }
                            "response.completed" => {
                                let complete = summarize(event.response?.get().as_bytes())?;
                                if *created != Some(complete.id) {
                                    return None;
                                }
                                *done = Some(complete);
                            }
                            "response.failed"
                            | "response.incomplete"
                            | "response.error"
                            | "response.cancelled"
                            | "response.canceled"
                            | "error" => return None,
                            kind if kind.starts_with("response.") && created.is_some() => {}
                            _ => return None,
                        }
                    }
                }
            }
        }
        Some(())
    }

    pub(super) fn finish(self) -> Option<Completed> {
        let summary = match self.input {
            Body::Json(data) => summarize(&data)?,
            Body::Sse {
                mut framer, done, ..
            } => {
                if framer.finish().is_some() {
                    return None;
                }
                done?
            }
        };
        Some(Completed {
            id: summary.id,
            model: summary.model,
            session: self.session,
            continuation: self.continuation,
            pending: summary.pending,
            tokens: summary.tokens,
        })
    }
}

#[derive(Deserialize)]
struct Event<'a> {
    #[serde(rename = "type")]
    kind: &'a str,
    #[serde(borrow)]
    response: Option<&'a RawValue>,
}

#[derive(Deserialize)]
struct Start<'a> {
    id: &'a str,
}

#[derive(Deserialize)]
struct Envelope<'a> {
    id: &'a str,
    object: &'a str,
    status: &'a str,
    model: &'a str,
    error: Option<IgnoredAny>,
    incomplete_details: Option<IgnoredAny>,
    output: &'a RawValue,
}

fn summarize(data: &[u8]) -> Option<Summary> {
    let res: Envelope<'_> = serde_json::from_slice(data).ok()?;
    if res.object != "response"
        || res.status != "completed"
        || res.error.is_some()
        || res.incomplete_details.is_some()
    {
        return None;
    }
    let id = response_tag(res.id)?;
    let items: Vec<Value> = serde_json::from_str(res.output.get()).ok()?;
    if items.is_empty() || items.iter().any(|v| !complete_item(v)) {
        return None;
    }
    drop(items);
    // Reparse only the *visible output* as input, precisely as a client
    // resending the complete history would do. No echoed instructions, tools,
    // content length or billable usage from the envelope can affect the count.
    let body = format!(r#"{{"input":{}}}"#, res.output.get());
    let req = parse_inbound(
        &InboundEndpointKind::OpenAiResponsesInputTokens,
        body.as_bytes(),
        &HeaderMap::new(),
    )
    .ok()?;
    Some(Summary {
        id,
        model: tag(&[res.model]),
        pending: tool_set(&req, true)?,
        tokens: item_cost(&req)?,
    })
}

fn complete_item(item: &Value) -> bool {
    if item["status"] != "completed" {
        return false;
    }
    match item["type"].as_str() {
        Some("message") => {
            item["role"] == "assistant"
                && item["content"].as_array().is_some_and(|parts| {
                    !parts.is_empty()
                        && parts
                            .iter()
                            .all(|p| p["type"] == "output_text" && p["text"].is_string())
                })
        }
        Some("function_call") => {
            ["name", "call_id"]
                .iter()
                .all(|field| item[*field].as_str().is_some_and(|s| !s.is_empty()))
                && item["arguments"]
                    .as_str()
                    .is_some_and(|s| serde_json::from_str::<Value>(s).is_ok_and(|v| v.is_object()))
        }
        Some("web_search_call") => item["action"].is_object(),
        _ => false,
    }
}
