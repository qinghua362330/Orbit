//! Legacy text completions share the stock wire codec. Conversion happens
//! only after terminal authentication, decompression and upload accounting.
//! Keep the incoming path for protocol policy, and send Chat to the guest.
use super::{
    Arc, Bytes, HeaderValue, Parts, Reply, Upload, Value, WireProtocol, header, invalid,
    localized_error_response, private, upload_busy,
};
use crate::cp_routes::inference_extra::completions_body_to_chat_body;
use serde::de::{Deserialize, Deserializer, Error, MapAccess, Visitor};
use serde_json::Map;

pub(crate) fn is_path(path: &str) -> bool {
    matches!(path, "/v1/completions" | "/completions")
}

// Avoid letting a subsequent model, prompt or tool definition silently win
// during conversion. The regular terminal wires retain their original bytes.
struct Object(Map<String, Value>);
impl<'de> Deserialize<'de> for Object {
    fn deserialize<D: Deserializer<'de>>(de: D) -> Result<Self, D::Error> {
        struct Fields;
        impl<'de> Visitor<'de> for Fields {
            type Value = Object;
            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("completion fields")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut src: A) -> Result<Object, A::Error> {
                let mut map = Map::new();
                while let Some(key) = src.next_key::<String>()? {
                    if map.contains_key(&key) {
                        return Err(A::Error::custom("duplicate completion field"));
                    }
                    map.insert(key, src.next_value()?);
                }
                Ok(Object(map))
            }
        }
        de.deserialize_map(Fields)
    }
}

pub(in crate::terminal_slots) fn chat_input(parts: &mut Parts, body: Bytes) -> Reply<Bytes> {
    if !is_path(parts.uri.path()) {
        return Ok(body);
    }
    let upload = parts.extensions.get_mut::<Upload>().ok_or_else(private)?;
    let Object(fields) = serde_json::from_slice(&body).map_err(|_| invalid())?;
    // A text completion cannot represent a tool round-trip. Never leave the
    // guest waiting on a call that the text codec would silently discard.
    if [
        "tools",
        "functions",
        "tool_choice",
        "function_call",
        "messages",
    ]
    .iter()
    .any(|field| {
        fields
            .get(*field)
            .is_some_and(|v| !v.is_null() && !v.as_array().is_some_and(Vec::is_empty))
    }) {
        return Err(localized_error_response(
            WireProtocol::OpenAiChat,
            400,
            "invalid_request_error",
            "Use /v1/chat/completions for messages or tool calls.",
        ));
    }
    if !match fields.get("prompt") {
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(items)) => items.iter().any(|s| !s.is_null() && s.as_str() != Some("")),
        _ => false,
    } {
        return Err(localized_error_response(
            WireProtocol::OpenAiChat,
            400,
            "invalid_request_error",
            "prompt must be a non-empty string or array",
        ));
    }
    let chat = completions_body_to_chat_body(&fields);
    drop(fields);
    drop(body);
    let bytes = serde_json::to_vec(&chat).map_err(|_| invalid())?;
    if bytes.len() > upload.limit {
        return Err(localized_error_response(
            WireProtocol::OpenAiChat,
            413,
            "payload_too_large",
            "Converted text completion exceeds the terminal body limit.",
        ));
    }
    let extra = bytes.len().saturating_sub(upload._original.num_permits());
    if extra != 0 {
        let permit = upload
            .budget
            .try_acquire_many(extra as u32)
            .map_err(|_| upload_busy(WireProtocol::OpenAiChat))?;
        upload.expanded = Some(Arc::new(permit));
    }
    parts.headers.remove(header::TRANSFER_ENCODING);
    parts
        .headers
        .insert(header::CONTENT_LENGTH, HeaderValue::from(bytes.len()));
    parts.headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/json"),
    );
    Ok(Bytes::from(bytes))
}
