"""Generate an offline Rust differential test using two pinned decoder sources."""

from pathlib import Path

COMMIT = "43042b952c6d3c5aa1388c7cbe241d3612f43c1b"
GATEWAY = Path("crates/gateway/gateway-bin/src")
CODEC = GATEWAY / "proxy/ws_codec.rs"


def section(source, start, end):
    begin = source.index(start)
    stop = source.index(end, begin + len(start))
    return source[begin:stop] + "\n"


def codec(source):
    # Both sides use the real decoding and replacement functions, not a Python
    # model of the decoder. Only the replay fields needed by this predicate
    # are present in the fixture.
    before = "fn ws_input_contains_prior_assistant_turn"
    if "pub(super) " + before in source:
        before = "pub(super) " + before
    return "\n".join(
        [
            "use serde_json::json;",
            section(
                source,
                "pub(crate) const RESPONSES_WS_REPLAY_MAX_ITEMS",
                "pub(crate) fn ws_error_frame_value",
            ),
            section(
                source,
                "pub(crate) fn ws_error_frame_value",
                "pub(crate) fn ws_error_frame(",
            ),
            section(
                source,
                "pub(crate) fn is_ws_protocol_warmup",
                "#[derive(serde::Deserialize)]",
            ),
            section(
                source,
                "pub(super) fn ws_upgrade_header_session_id",
                "pub(crate) fn normalize_ws_responses_input",
            ),
            section(source, before, "pub(crate) struct WsConnectionReplay"),
            section(
                source, "pub(super) fn ws_previous_not_found", "#[derive(Default)]"
            ),
            "pub(super) struct WsConnectionReplay { pub(super) last_codex_window: Option<CodexWindow> }",
            "impl WsConnectionReplay {",
            section(
                source,
                "pub(super) fn is_codex_replacement",
                "pub(super) fn implicit_global",
            ),
            "}",
        ]
    )


def source_files(orbit: Path, upstream: Path):
    main = orbit / GATEWAY / "proxy"
    baseline = (upstream / CODEC).read_text(encoding="utf-8")
    source = (main / "terminal_ws.rs").read_text(encoding="utf-8")
    cases = (main / "terminal_ws/tests.rs").read_text(encoding="utf-8")
    store = orbit / "crates/gateway/gateway-upstream/src/unified/session_stores.rs"
    prefix = next(
        line
        for line in store.read_text(encoding="utf-8").splitlines()
        if "pub const WS_WARMUP_PREFIX:" in line
    )
    return "\n".join(
        [
            "#![allow(dead_code,unused_imports)]",
            "mod upstream {",
            codec(baseline),
            "}",
            "mod ws_codec {",
            codec((orbit / CODEC).read_text(encoding="utf-8")),
            "}",
            "mod terminal_ws {",
            "use super::ws_codec::*;",
            "use serde_json::{Map,Value,json};",
            "use std::collections::VecDeque;",
            "use tokio::sync::{Semaphore,SemaphorePermit};",
            "use http::{HeaderMap,HeaderValue};",
            "struct PreviousResponseStore;",
            "impl PreviousResponseStore {",
            prefix,
            "}",
            section(source, "type Object =", "fn denied"),
            section(source, "const MAX_HANDLE", "    async fn warmup("),
            "}",
            section(source, "fn input_items(", "fn stream_error"),
            "mod tests { use super::*;",
            section(cases, "fn decode_single(", "#[test]"),
            section(cases, "#[test]\nfn protocol_frames", "#[test]\nfn sse_boundaries"),
            NATIVE_TESTS,
            "}",
            "}",
            DIFFERENTIAL,
        ]
    )


NATIVE_TESTS = r"""
#[test]
fn terminal_vs_upstream_transport() {
    let mut count = 0;
    for model in ["sonnet", "opus"] {
        for input in [json!("next"), json!([{"role":"user","content":"hi"}]),
                      json!([{"type":"function_call_output","call_id":"call_mock","output":"ok"}])] {
            for nested in [false, true] {
                for stream in [false, true] {
                    for tools in [false, true] {
                        for generate in [None, Some(false), Some(true)] {
                            for store in [false, true] {
                                let mut frame = json!({"model":model,"input":input});
                                if tools {
                                    frame["tools"] = json!([{"type":"function","name":"fixture",
                                        "parameters":{"type":"object"}}]);
                                }
                                if nested { frame = json!({"response":frame}); }
                                frame["type"] = json!("response.create");
                                if stream { frame["stream"] = json!(true); }
                                if store { frame["store"] = json!(false); }
                                if let Some(generate) = generate { frame["generate"] = json!(generate); }
                                let raw = serde_json::to_vec(&frame).unwrap();
                                let mut before = crate::upstream::decode_ws_response_create_frame(&raw).unwrap();
                                let turn = decode_single(&raw, &HeaderMap::new(), None, MAX_FRAME).unwrap();
                                assert_eq!(turn.next.warmup, crate::upstream::is_ws_protocol_warmup(&before));
                                // The HTTP-only native guest must not receive the WS transport flag.
                                // Explicit generate=true maps to a normal, non-warmup HTTP turn.
                                if before.get("generate") == Some(&Value::Bool(true)) { before.remove("generate"); }
                                assert_eq!(payload(&turn), Value::Object(before));
                                count += 1;
                            }
                        }
                    }
                }
            }
        }
    }
    assert_eq!(count, 288);
    println!("native transport after documented generate=true normalization: {count}");
}

#[test]
fn malformed_transport_errors_match() {
    let mut count = 0;
    for raw in [
        "{", "1", "null", "[]", "{}", r#"{"type":"unsupported"}"#,
        r#"{"type":"response.create","response":null}"#,
        r#"{"type":"response.create","stream":false}"#,
        r#"{"type":"response.create","response":{"stream":false}}"#,
        r#"{"type":"response.create","stream":"true"}"#,
    ] {
        let frame = raw.as_bytes();
        let before = crate::upstream::decode_ws_response_create_frame(frame).err().unwrap();
        let after = decode_single(frame, &HeaderMap::new(), None, MAX_FRAME).err().unwrap();
        assert_eq!(before, after);
        count += 1;
    }
    assert_eq!(count, 10);
    println!("native malformed frame exact error matches: {count}");
}
"""

DIFFERENTIAL = r"""
use serde_json::{Value, json};
fn options() -> [Option<Value>; 6] {
    [
        None,
        Some(Value::Null),
        Some(json!(false)),
        Some(json!(true)),
        Some(json!("resp_prev")),
        Some(json!({"bad":1})),
    ]
}
#[test]
fn decoder_parity() {
    let mut n = 0;
    for k1 in [
        "generate",
        "store",
        "previous_response_id",
        "stream",
        "session_id",
        "client_metadata",
    ] {
        for k2 in [
            "generate",
            "store",
            "previous_response_id",
            "stream",
            "session_id",
            "client_metadata",
        ] {
            for v1 in options() {
                for v2 in options() {
                    for shape in [0, 1, 2, 3] {
                        let mut val = json!({"type":"response.create","input":"outer"});
                        match shape {
                            0 => {}
                            1 => val["response"] = json!({"input":"nested"}),
                            2 => val["response"] = json!({}),
                            _ => val["response"] = json!(false),
                        }
                        if let Some(v) = v1.as_ref() {
                            val[k1] = v.clone()
                        }
                        if let Some(v) = v2.as_ref() {
                            if matches!(shape, 1 | 2) {
                                val["response"][k2] = v.clone()
                            } else {
                                val[k2] = v.clone()
                            }
                        }
                        let raw = serde_json::to_vec(&val).unwrap();
                        let expected = upstream::decode_ws_response_create_frame(&raw);
                        let actual = ws_codec::decode_ws_response_create_frame(&raw);
                        assert_eq!(expected, actual);
                        n += 1;
                    }
                }
            }
        }
    }
    assert_eq!(n, 5184);
    println!("upstream(43042b9) ordinary response.create exact matches: {n}");
}
#[test]
fn codex_parity() {
    let mut n = 0;
    let thread = "4dc5b671-bc7b-425b-a7b1-3209931efe9b";
    let before =
        json!({"client_metadata":{"thread_id":thread,"x-codex-window-id":format!("{thread}:1")}});
    let orig = upstream::WsConnectionReplay {
        last_codex_window: upstream::CodexWindow::from_frame(before.as_object().unwrap()),
    };
    let current = ws_codec::WsConnectionReplay {
        last_codex_window: ws_codec::CodexWindow::from_frame(before.as_object().unwrap()),
    };
    for thread in [thread, "c56c271c-d000-46b6-b41e-d15aaac59d07", "bad"] {
        for num in ["0", "1", "2", "3", "-1", "bad"] {
            for input in [
                json!([]),
                json!([{"type":"message","role":"developer"},{"type":"message","role":"user"}]),
                json!([{"type":"function_call_output"}]),
                json!([{"type":"message","role":"assistant"}]),
                json!("delta"),
                json!([{"type":"additional_tools","role":"developer"},{"type":"message","role":"developer"},{"type":"message","role":"user"}]),
            ] {
                let val = json!({"client_metadata":{"thread_id":thread,"x-codex-window-id":format!("{thread}:{num}")},"input":input});
                let body = val.as_object().unwrap();
                assert_eq!(
                    orig.is_codex_replacement(body),
                    current.is_codex_replacement(body)
                );
                n += 1;
            }
        }
    }
    assert_eq!(n, 108);
    println!("upstream(43042b9) Codex window exact matches: {n}");
}
"""
