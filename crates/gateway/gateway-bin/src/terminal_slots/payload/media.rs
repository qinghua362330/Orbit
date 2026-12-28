//! Inline remote images only at the terminal's final, authorized dispatch.
//! Splice exactly the image source so numbers, tool arguments, signatures and
//! context elsewhere in the wire request do not round-trip through Value.
use super::{
    Bytes, Parts, Reply, Upload, Value, WireProtocol, invalid, localized_error_response, private,
    upload_busy,
};
use gateway_upstream::{
    DEFAULT_REMOTE_IMAGE_TIMEOUT, GatewayError, RemoteImageMaterializeOptions,
    fetch_remote_image_base64,
};
use serde::{
    Deserialize, Deserializer,
    de::{Error, SeqAccess, Visitor},
};
use serde_json::value::RawValue;
use std::{borrow::Cow, collections::HashMap, fmt, future::Future, ops::Range, sync::Arc};
use tokio::time::{Instant, timeout_at};

// Match the guest's base64 limit and attachment count in terminal/slot/media.py.
// The guest also checks the signatures and the total decoded attachment size.
const MAX_BASE64: usize = 10_000_000;
const MAX_IMAGES: usize = 100;

#[derive(Deserialize)]
struct Envelope<'a> {
    #[serde(borrow)]
    messages: Option<&'a RawValue>,
    #[serde(borrow)]
    input: Option<&'a RawValue>,
}

#[derive(Deserialize)]
struct Item<'a> {
    #[serde(default, borrow, rename = "type")]
    kind: Cow<'a, str>,
    #[serde(default, borrow)]
    role: Cow<'a, str>,
    #[serde(borrow)]
    content: Option<&'a RawValue>,
    #[serde(borrow)]
    output: Option<&'a RawValue>,
    #[serde(borrow)]
    source: Option<&'a RawValue>,
    #[serde(borrow)]
    image_url: Option<&'a RawValue>,
    #[serde(borrow)]
    file_id: Option<&'a RawValue>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ImageSource<'a> {
    #[serde(default, borrow, rename = "type")]
    kind: Cow<'a, str>,
    #[serde(borrow)]
    url: &'a RawValue,
    // The original parser accepts these optional hints. The bytes, not the
    // hints, determine the MIME type of a newly materialized image.
    #[serde(rename = "media_type")]
    _media_type: Option<serde::de::IgnoredAny>,
    #[serde(rename = "filename")]
    _filename: Option<serde::de::IgnoredAny>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ImageUrl<'a> {
    #[serde(borrow)]
    url: &'a RawValue,
    #[serde(rename = "detail")]
    _detail: Option<serde::de::IgnoredAny>,
}

// Visit arrays without allocating a Vec per history entry. Text messages,
// tool inputs, metadata and non-image blocks must never supply fetch targets.
fn items<'a>(
    raw: Option<&'a RawValue>,
    apply: impl FnMut(Item<'a>) -> serde_json::Result<()>,
) -> serde_json::Result<()> {
    let Some(array) = raw.filter(|s| s.get().starts_with('[')) else {
        return Ok(());
    };
    struct Each<F>(F);
    impl<'de, F: FnMut(Item<'de>) -> serde_json::Result<()>> Visitor<'de> for Each<F> {
        type Value = ();

        fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
            f.write_str("an array of message items")
        }

        fn visit_seq<A: SeqAccess<'de>>(mut self, mut seq: A) -> Result<(), A::Error> {
            while let Some(item) = seq.next_element()? {
                (self.0)(item).map_err(A::Error::custom)?;
            }
            Ok(())
        }
    }
    serde_json::Deserializer::from_str(array.get()).deserialize_seq(Each(apply))
}

struct Target {
    range: Range<usize>,
    url: String,
}

fn targets(body: &str, proto: WireProtocol) -> serde_json::Result<Vec<Target>> {
    let mut found = Vec::new();
    // Normal text and base64 Messages requests do not need another JSON pass.
    // Escaped field names still require the structural check.
    let anthropic = proto == WireProtocol::Anthropic;
    let has_image_url = if anthropic {
        body.contains("\"image\"") && body.contains("\"url\"")
    } else {
        body.contains("\"image_url\"")
    };
    if !has_image_url && !body.contains("\\u") {
        return Ok(found);
    }
    let envelope: Envelope<'_> = serde_json::from_str(body)?;
    let responses = proto == WireProtocol::OpenAiResponses;
    let input = if responses { envelope.input } else { None };
    if input.is_some() && envelope.messages.is_some() {
        return Err(serde_json::Error::custom("ambiguous input"));
    }
    let mut image = |block: Item<'_>| {
        let (replace, url) = match block.kind.as_ref() {
            "image" if anthropic => {
                let Some(raw) = block.source else {
                    return Ok(());
                };
                let Ok(source) = serde_json::from_str::<ImageSource<'_>>(raw.get()) else {
                    return Ok(());
                };
                if !matches!(source.kind.as_ref(), "" | "url") {
                    return Ok(());
                }
                (raw, source.url)
            }
            "input_image" | "image_url" if !anthropic && block.file_id.is_none() => {
                let Some(raw) = block.image_url else {
                    return Ok(());
                };
                let url = if raw.get().starts_with('{') {
                    serde_json::from_str::<ImageUrl<'_>>(raw.get())?.url
                } else {
                    raw
                };
                (url, url)
            }
            _ => return Ok(()),
        };
        // Skip an inline OpenAI image without copying its base64 text.
        if url
            .get()
            .get(1..6)
            .is_some_and(|p| p.eq_ignore_ascii_case("data:"))
        {
            return Ok(());
        }
        let url: String = serde_json::from_str(url.get())?;
        if !gateway_ir::is_remote_http_url_str(&url) {
            return Ok(());
        }
        if found.len() >= MAX_IMAGES {
            return Err(serde_json::Error::custom("too many remote images"));
        }
        // RawValue borrows a literal subslice of the original UTF-8 input.
        let start = replace.get().as_ptr().addr() - body.as_ptr().addr();
        let range = start..start + replace.get().len();
        found.push(Target { range, url });
        Ok(())
    };
    items(input.or(envelope.messages), |message| {
        match (message.kind.as_ref(), message.role.as_ref()) {
            ("input_image", _) if input.is_some() => image(message),
            ("function_call_output", _) if !anthropic => items(message.output, &mut image),
            (_, "tool") if !anthropic => items(message.content, &mut image),
            ("" | "message", "user") => items(message.content, |block| {
                if anthropic && block.kind == "tool_result" {
                    items(block.content, &mut image)
                } else if anthropic && block.kind == "document" {
                    // The CLI accepts content documents containing image
                    // blocks. Never dereference a document URL itself.
                    if let Some(source) = block.source
                        && let Ok(source) = serde_json::from_str::<Item<'_>>(source.get())
                        && source.kind == "content"
                    {
                        return items(source.content, &mut image);
                    }
                    Ok(())
                } else {
                    image(block)
                }
            }),
            _ => Ok(()),
        }
    })?;
    Ok(found)
}

pub(in crate::terminal_slots) async fn materialize_images(
    parts: &mut Parts,
    body: Bytes,
    path: &str,
    routing: &Value,
    deadline: Instant,
) -> Reply<Bytes> {
    let proto = match path {
        "/v1/messages" => WireProtocol::Anthropic,
        "/v1/chat/completions" => WireProtocol::OpenAiChat,
        "/v1/responses" => WireProtocol::OpenAiResponses,
        _ => return Err(private()),
    };
    let enabled = super::remote_images(routing);
    inline(
        parts,
        body,
        proto,
        enabled,
        deadline,
        |url, options| async move { fetch_remote_image_base64(&url, &options).await },
    )
    .await
}

async fn inline<F, Fut>(
    parts: &mut Parts,
    body: Bytes,
    proto: WireProtocol,
    enabled: bool,
    deadline: Instant,
    mut fetch: F,
) -> Reply<Bytes>
where
    F: FnMut(String, RemoteImageMaterializeOptions) -> Fut,
    Fut: Future<Output = Result<(&'static str, String), GatewayError>>,
{
    let text = std::str::from_utf8(&body).map_err(|_| invalid())?;
    let targets = targets(text, proto).map_err(|_| invalid())?;
    if targets.is_empty() {
        return Ok(body);
    }
    if !enabled {
        return Err(localized_error_response(
            proto,
            400,
            "remote_images_disabled",
            "远程图片转换已关闭，请传入内联图片。",
        ));
    }
    let upload = parts.extensions.get_mut::<Upload>().ok_or_else(private)?;
    let too_large = || {
        localized_error_response(
            proto,
            413,
            "payload_too_large",
            "图片转换后超出终端槽附件大小限制。",
        )
    };
    let timeout = || localized_error_response(proto, 504, "upstream_timeout", "加载远程图片超时。");
    // Retain the original reservation while rewriting. Grow the second
    // reservation one image at a time and release unused space before dispatch.
    let mut total = body.len() - targets.iter().map(|t| t.range.len()).sum::<usize>();
    let mut permit = upload
        .budget
        .try_acquire_many(0)
        .map_err(|_| upload_busy(proto))?;
    let mut out = Vec::new();
    let mut copied = 0;
    let mut seen: HashMap<String, Range<usize>> = HashMap::new();
    for target in targets {
        if Instant::now() >= deadline {
            return Err(timeout());
        }
        let remaining = upload.limit.checked_sub(total).ok_or_else(too_large)?;
        let prior = seen.get(&target.url);
        let reserve = total + remaining.min(prior.map_or(MAX_BASE64 + 128, Range::len));
        if reserve > permit.num_permits() {
            permit.merge(
                upload
                    .budget
                    .try_acquire_many((reserve - permit.num_permits()) as u32)
                    .map_err(|_| upload_busy(proto))?,
            );
        }
        out.reserve_exact(total - out.len());
        out.extend_from_slice(&body[copied..target.range.start]);
        copied = target.range.end;
        let start = out.len();
        if let Some(range) = prior {
            if range.len() > remaining {
                return Err(too_large());
            }
            out.reserve_exact(total - out.len() + range.len());
            out.extend_from_within(range.clone());
        } else {
            let options = RemoteImageMaterializeOptions {
                max_bytes: MAX_BASE64.min(remaining) / 4 * 3,
                fetch_timeout: DEFAULT_REMOTE_IMAGE_TIMEOUT
                    .min(deadline.saturating_duration_since(Instant::now())),
                ..Default::default()
            };
            // The upstream downloader pins DNS, enforces redirect, size and
            // dimension limits and never receives client headers or credentials.
            // Never forward its raw error: it can include the entire signed URL.
            let (mime, encoded) =
                match timeout_at(deadline, fetch(target.url.clone(), options)).await {
                    Ok(Ok(image)) => image,
                    Err(_) => return Err(timeout()),
                    Ok(Err(error)) if error.is_timeout() => return Err(timeout()),
                    Ok(Err(error)) => {
                        return Err(localized_error_response(
                            proto,
                            error.http_status(),
                            "invalid_remote_image",
                            "远程图片获取失败，请检查链接、格式、大小和网络策略。",
                        ));
                    }
                };
            let (head, tail) = if proto == WireProtocol::Anthropic {
                (
                    format!("{{\"type\":\"base64\",\"media_type\":\"{mime}\",\"data\":\""),
                    "\"}",
                )
            } else {
                (format!("\"data:{mime};base64,"), "\"")
            };
            if encoded.len() > MAX_BASE64 || head.len() + encoded.len() + tail.len() > remaining {
                return Err(too_large());
            }
            out.reserve_exact(total - out.len() + head.len() + encoded.len() + tail.len());
            out.extend_from_slice(head.as_bytes());
            out.extend_from_slice(encoded.as_bytes());
            out.extend_from_slice(tail.as_bytes());
            seen.insert(target.url, start..out.len());
        }
        total += out.len() - start;
    }
    out.extend_from_slice(&body[copied..]);
    debug_assert_eq!(out.len(), total);
    drop(permit.split(permit.num_permits() - out.len()));
    upload.expanded = Some(Arc::new(permit));
    Ok(out.into())
}

#[cfg(test)]
mod tests;
