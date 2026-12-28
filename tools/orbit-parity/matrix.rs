//! Offline comparison of synthetic inputs using the local upstream checkout.
//! Only structural metrics reach stdout. No external requests, no CLI.
//! Optional offline comparison sends the generated bodies over a private child stdin.
use gateway_ir::{
    AttemptDraft, DirectivePos, FlatBlock, NormalizedFlatRequest, SlotContext, TargetChannel,
    WireProtocol,
};
use gateway_platform::{PlatformBuilder, cc_native::CcNativeBuilder};
use gateway_proto::{
    convert::{InboundEndpointKind as Endpoint, parse_inbound},
    session_identity::static_system_fingerprint,
};
use serde_json::{Value, json};
use std::{
    collections::HashSet,
    io::{Read, Write},
    os::unix::net::UnixStream,
    sync::Arc,
    time::Duration,
};
mod original {
    use super::*;
    // Identical to the function of the same name from upstream session_stores.rs.
    include!("common/upstream_tail.rs");
}

const MODEL: &str = "claude-opus-5-5";
const UPDATE: &str = "You are powered by the model named Opus 5.5. The exact model ID is claude-opus-5-5. Assistant knowledge cutoff is June 2026.";
const INITIAL: &str = "Initial scoped fixture instructions.";
const EXTRA: &str = "Additional scoped fixture instructions.";
const USER_TAIL: &str = "Additional user fixture.";
const SIGNATURE: &str = "EqUBCFixtureSyntheticText";
const MCP: &str = "mcp__fixture__lookup";
const OUT_A: &str = "fixture-output-1";
const OUT_B: &str = "fixture-output-2";
const OUT_C: &str = "fixture-output-3";
const A: &str = "toolu_alpha";
const B: &str = "toolu_beta";
const C: &str = "toolu_gamma";

fn usr(text: &str) -> Value {
    json!({"role":"user","content":text})
}
fn u(blocks: Vec<Value>) -> Value {
    json!({"role":"user","content":blocks})
}
fn a(blocks: Vec<Value>) -> Value {
    json!({"role":"assistant","content":blocks})
}
fn t(s: &str) -> Value {
    json!({"type":"text","text":s})
}
fn sys(s: &str) -> Value {
    json!({"role":"system","content":[t(s)],"output_config":{"effort":"high"}})
}
fn call(id: &str) -> Value {
    let (name, arg) = match id {
        A => (MCP, json!({"query":"synthetic"})),
        B => (
            "Bash",
            json!({"command":"echo synthetic","description":"Fixture only"}),
        ),
        C => ("ToolSearch", json!({"query":"select:mcp__fixture__lookup"})),
        _ => unreachable!(),
    };
    json!({"type":"tool_use","id":id,"name":name,"input":arg})
}
fn result(id: &str) -> Value {
    let text = match id {
        A => OUT_A,
        B => OUT_B,
        C => OUT_C,
        _ => unreachable!(),
    };
    json!({"type":"tool_result","tool_use_id":id,"content":text})
}
fn reference(name: &str) -> Value {
    json!({"type":"tool_result","tool_use_id":C,"content":[t(OUT_C),{"type":"tool_reference","tool_name":name}]})
}
fn signed() -> Value {
    json!({"type":"thinking","thinking":"","signature":SIGNATURE})
}
fn anthropic(messages: Vec<Value>) -> Value {
    json!({"model":MODEL,"max_tokens":1024,"system":[t("Stable fixture policy.")],
    "messages":messages, "thinking":{"type":"adaptive","display":"omitted"},
    "tools":[
        {"name":"Bash","description":"Simulated only","input_schema":{"type":"object","properties":{"command":{"type":"string"},"description":{"type":"string"}},"required":["command"]}},
        {"name":"ToolSearch","description":"Fixture lookup only","input_schema":{"type":"object","properties":{"query":{"type":"string"}},"required":["query"]}},
        {"name":MCP,"defer_loading":true,"description":"Fixture data","input_schema":{"type":"object","properties":{"query":{"type":"string"}},"required":["query"]}}
    ]})
}
fn claude_cases() -> Vec<(&'static str, Value)> {
    let start = usr("Fixture task.");
    let first = sys(INITIAL);
    let note = sys(UPDATE);
    let both = a(vec![call(A), call(B)]);
    let settled = u(vec![result(A), result(B)]);
    let mut cases = vec![];
    macro_rules! case {($label:literal,$($message:expr),+)=>{{
        cases.push(($label,anthropic(vec![$($message.clone()),+])));
    }}}
    let mut plain = anthropic(vec![start.clone()]);
    plain.as_object_mut().unwrap().remove("tools");
    plain.as_object_mut().unwrap().remove("thinking");
    cases.push(("plain", plain));
    case!("first", start, first);
    case!(
        "text_followup",
        start,
        first,
        a(vec![t("Reply.")]),
        usr("Next.")
    );
    case!(
        "signed_text",
        start,
        first,
        a(vec![signed(), t("Reply.")]),
        usr("Next.")
    );
    case!("mcp", start, first, a(vec![call(A)]), u(vec![result(A)]));
    case!("bash", start, first, a(vec![call(B)]), u(vec![result(B)]));
    case!(
        "serial",
        start,
        first,
        a(vec![call(A)]),
        u(vec![result(A)]),
        a(vec![call(B)]),
        u(vec![result(B)])
    );
    case!("parallel", start, first, both, settled);
    case!(
        "reverse_results",
        start,
        first,
        both,
        u(vec![result(B), result(A)])
    );
    case!(
        "split_results",
        start,
        first,
        both,
        u(vec![result(A)]),
        u(vec![result(B)])
    );
    case!(
        "split_calls",
        start,
        first,
        a(vec![call(A)]),
        a(vec![call(B)]),
        settled
    );
    case!(
        "reverse_calls",
        start,
        first,
        a(vec![call(B), call(A)]),
        settled
    );
    case!(
        "signed",
        start,
        first,
        a(vec![signed(), call(A), call(B)]),
        settled
    );
    case!(
        "signed_omitted_empty",
        start,
        first,
        a(vec![
            json!({"type":"thinking","signature":SIGNATURE}),
            call(A),
            call(B)
        ]),
        settled
    );
    case!(
        "signed_then_visible",
        start,
        first,
        a(vec![signed(), call(A)]),
        u(vec![result(A)]),
        a(vec![call(B)]),
        u(vec![result(B)])
    );
    case!(
        "search_referenced",
        start,
        first,
        a(vec![call(C)]),
        u(vec![reference(MCP)])
    );
    case!(
        "search_unlisted",
        start,
        first,
        a(vec![call(C)]),
        u(vec![reference("mcp__missing__lookup")])
    );
    case!(
        "search_then_parallel",
        start,
        first,
        a(vec![call(C)]),
        u(vec![reference(MCP)]),
        both,
        settled
    );
    case!(
        "search_parallel_bash",
        start,
        first,
        a(vec![call(C), call(B)]),
        u(vec![reference(MCP), result(B)])
    );
    case!(
        "result_with_text",
        start,
        first,
        both,
        u(vec![result(A), result(B), t(USER_TAIL)])
    );
    case!(
        "text_between_results",
        start,
        first,
        both,
        u(vec![result(A), t(USER_TAIL), result(B)])
    );
    case!(
        "result_then_user",
        start,
        first,
        both,
        settled,
        usr(USER_TAIL)
    );
    case!(
        "result_then_system",
        start,
        first,
        both,
        settled,
        sys(EXTRA)
    );
    case!(
        "result_then_system_uncontrolled",
        start,
        first,
        both,
        settled,
        json!({"role":"system","content":EXTRA})
    );
    case!("old_marker_and_model", start, first, both, settled, note);
    case!(
        "old_string_and_model",
        start,
        json!({"role":"system","content":INITIAL}),
        both,
        settled,
        note
    );
    case!(
        "model_without_control",
        start,
        first,
        both,
        settled,
        json!({"role":"system","content":UPDATE})
    );
    case!(
        "interposed_control",
        start,
        first,
        both,
        json!({"role":"system","output_config":{"effort":"high"},"content":[]}),
        settled
    );
    case!(
        "mixed_env_model",
        start,
        first,
        both,
        settled,
        sys(&format!(
            "# Environment\nYou have been invoked in the following environment:\n - Primary working directory: /fixture\n - Platform: linux\n - Shell: sh\n\n{UPDATE}\n\n# Language\n{EXTRA}"
        ))
    );
    case!(
        "continued_after_model",
        start,
        first,
        both,
        settled,
        note,
        a(vec![t("Done.")]),
        usr("Next.")
    );
    case!(
        "signed_search_model",
        start,
        first,
        a(vec![signed(), call(C), call(B)]),
        u(vec![reference(MCP), result(B)]),
        note
    );
    case!(
        "signed_search_mcp_next",
        start,
        first,
        a(vec![signed(), call(C), call(B)]),
        u(vec![reference(MCP), result(B)]),
        note,
        a(vec![signed(), call(A)]),
        u(vec![result(A)])
    );
    case!("missing_result", start, first, both, u(vec![result(A)]));
    case!(
        "wrong_id",
        start,
        first,
        both,
        u(vec![
            result(A),
            json!({"type":"tool_result","tool_use_id":"toolu_other","content":OUT_B})
        ])
    );
    case!(
        "duplicate_id",
        start,
        first,
        both,
        u(vec![result(A), result(A)])
    );
    case!(
        "extra_duplicate",
        start,
        first,
        both,
        u(vec![result(A), result(B), result(A)])
    );
    case!(
        "empty_id",
        start,
        first,
        both,
        u(vec![
            json!({"type":"tool_result","content":OUT_A}),
            result(B)
        ])
    );
    case!("only_results", start, first, settled);
    case!("calls_without_results", start, first, both);
    case!("calls_then_question", start, first, both, usr(USER_TAIL));
    let mut failure = result(B);
    failure["is_error"] = json!(true);
    case!(
        "tool_error",
        start,
        first,
        both,
        u(vec![result(A), failure])
    );
    let mut moved = anthropic(vec![
        start.clone(),
        first.clone(),
        both.clone(),
        settled.clone(),
        note.clone(),
    ]);
    moved["messages"][0]["content"] = json!([{"type":"text","text":"Fixture task.","cache_control":{"type":"ephemeral","ttl":"1h"}}]);
    moved["messages"][2]["content"][0]["cache_control"] = json!({"type":"ephemeral"});
    moved["messages"][3]["content"][1]["cache_control"] = json!({"type":"ephemeral"});
    moved["tools"][2]["cache_control"] = json!({"type":"ephemeral"});
    cases.push(("cache_invalid_order", moved.clone()));
    moved["tools"][2]["cache_control"]["ttl"] = json!("1h");
    cases.push(("cache_moved", moved.clone()));
    let mut excess = moved.clone();
    excess["messages"][4]["content"][0]["cache_control"] = json!({"type":"ephemeral"});
    cases.push(("cache_too_many", excess));
    moved["messages"][0]["content"][0]
        .as_object_mut()
        .unwrap()
        .remove("cache_control");
    moved["messages"][2]["content"][0]
        .as_object_mut()
        .unwrap()
        .remove("cache_control");
    moved["messages"][4]["content"][0]["cache_control"] = json!({"type":"ephemeral"});
    cases.push(("cache_tail", moved));
    let mut changed_args = both.clone();
    changed_args["content"][1]["input"]["run_in_background"] = json!(false);
    case!("implicit_flag", start, first, changed_args, settled);
    case!("model_repeated", start, note, both, settled, note);
    case!(
        "old_string_repeat",
        start,
        json!({"role":"system","content":UPDATE}),
        both,
        settled,
        note
    );
    case!(
        "shifted_effort",
        start,
        json!({"role":"system","content":INITIAL}),
        both,
        settled,
        json!({"role":"system","content":[t(UPDATE)],"output_config":{"effort":"medium"}})
    );
    case!(
        "model_blank",
        start,
        first,
        both,
        settled,
        json!({"role":"system","output_config":{"effort":"high"},"content":[]})
    );
    case!("interposed_text", start, first, both, sys(EXTRA), settled);
    case!(
        "result_followed_by_model_and_text",
        start,
        first,
        both,
        u(vec![result(A), result(B), t(USER_TAIL)]),
        note
    );
    case!(
        "second_pair",
        start,
        first,
        both,
        settled,
        note,
        a(vec![call(C)]),
        u(vec![reference(MCP)])
    );
    let mut drift = anthropic(vec![
        start.clone(),
        first.clone(),
        both.clone(),
        settled.clone(),
    ]);
    drift["system"] = json!([t("Changed fixture policy.")]);
    cases.push(("top_system_changed", drift));
    let mut no_control = anthropic(vec![
        start.clone(),
        first.clone(),
        both.clone(),
        settled.clone(),
        note.clone(),
    ]);
    no_control["model"] = json!("claude-haiku-4-5");
    cases.push(("per_turn_disabled", no_control));
    case!(
        "invalid_role",
        start,
        json!({"role":"invalid","content":"invalid"})
    );
    cases
}
fn openai_case(responses: bool, order: &[&str], follow: bool) -> Value {
    let mut tools = Vec::new();
    let mut calls = Vec::new();
    for id in [A, B] {
        let v = call(id);
        let tool = json!({"name":v["name"],"description":"Synthetic test","parameters":{"type":"object","properties":{}}});
        let fields = json!({"name":v["name"],"arguments":v["input"].to_string()});
        if responses {
            let mut tool = tool;
            tool["type"] = json!("function");
            tools.push(tool);
            let mut r = fields;
            r["type"] = json!("function_call");
            r["call_id"] = json!(id);
            calls.push(r);
        } else {
            tools.push(json!({"type":"function","function":tool}));
            calls.push(json!({"type":"function","id":id,"function":fields}));
        }
    }
    let mut b = json!({"model":MODEL,"tools":tools});
    let mut turns = vec![usr("Fixture task.")];
    if responses {
        turns.extend(calls);
    } else {
        turns.push(json!({"role":"assistant","content":null,"tool_calls":calls}));
    }
    for id in order {
        let content = if *id == A { OUT_A } else { OUT_B };
        turns.push(if responses {
            json!({"type":"function_call_output","call_id":id,"output":content})
        } else {
            json!({"role":"tool","tool_call_id":id,"content":content})
        });
    }
    if follow {
        turns.push(json!({"role":"assistant","content":"Done."}));
        turns.push(usr("Next."));
    }
    b[if responses { "input" } else { "messages" }] = Value::Array(turns);
    b
}

fn parse_stats(req: &NormalizedFlatRequest) -> Value {
    let (mut calls, mut results, mut errors, mut references, mut signatures) = (0, 0, 0, 0, 0);
    for item in &req.items {
        match &item.block {
            FlatBlock::ToolCall { .. } => calls += 1,
            FlatBlock::ToolResult {
                is_error,
                loaded_tools,
                ..
            } => {
                results += 1;
                errors += usize::from(*is_error);
                references += loaded_tools.len();
            }
            FlatBlock::Thinking {
                signature: Some(_), ..
            } => signatures += 1,
            _ => {}
        }
    }
    json!({"calls":calls,"results":results,"errors":errors,"references":references,"signed":signatures,
        "tail_directives":req.directives.iter().filter(|d|matches!(d.position,DirectivePos::AfterItem(n) if n+1==req.items.len())).count()})
}

// The actual builder and parser are above/below; transport only simulates local delivery
// over an unnamed socketpair. No external socket, credential, HTTP service or kernel.
fn loopback(frame: &Value) -> Value {
    let bytes = serde_json::to_vec(frame).expect("encode");
    assert!(bytes.len() < 1024 * 1024);
    let (mut tx, rx) = UnixStream::pair().expect("anonymous socketpair");
    tx.set_write_timeout(Some(Duration::from_secs(3))).unwrap();
    rx.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
    let reader = std::thread::spawn(move || {
        let mut buf = Vec::new();
        rx.take(1024 * 1024)
            .read_to_end(&mut buf)
            .expect("read synthetic frame");
        buf
    });
    tx.write_all(&bytes).expect("write synthetic frame");
    drop(tx);
    let received = reader.join().unwrap();
    assert!(received == bytes, "transport corrupt");
    serde_json::from_slice(&received).expect("decode")
}
fn arr(v: &Value) -> &[Value] {
    v.as_array().map_or(&[], Vec::as_slice)
}
fn at(payload: &Value, s: &str) -> Vec<&'static str> {
    let mut loc = Vec::new();
    if payload["system"].to_string().contains(s) {
        loc.push("top");
    }
    for m in arr(&payload["messages"]) {
        for b in arr(&m["content"]) {
            if b["text"].as_str().is_some_and(|x| x.contains(s)) {
                loc.push(match m["role"].as_str() {
                    Some("user") if b["text"].as_str().unwrap().contains("<system-reminder>") => {
                        "reminder"
                    }
                    Some("user") => "user",
                    Some("system") => "system",
                    _ => "other",
                })
            }
        }
    }
    loc
}
fn metrics(payload: &Value) -> Value {
    let msgs = arr(&payload["messages"]);
    let mut calls = Vec::new();
    let mut results = Vec::new();
    let mut shape = Vec::new();
    let mut adjacent = true;
    let mut tools_first = true;
    let mut kept_arguments = 0;
    let (
        mut errors,
        mut repaired,
        mut refs,
        mut ref_text,
        mut output_matches,
        mut signatures,
        mut empty_thoughts,
        mut text_results,
    ) = (0, 0, 0, 0, 0, 0, 0, 0);
    for (idx, m) in msgs.iter().enumerate() {
        let mut role = String::from(match m["role"].as_str() {
            Some("user") => "U",
            Some("assistant") => "A",
            Some("system") => "S",
            _ => "?",
        });
        if !m["output_config"].is_null() {
            role.push('!');
        }
        let mut seen_regular = false;
        let mut expected = HashSet::new();
        for b in arr(&m["content"]) {
            let kind = b["type"].as_str().unwrap_or("");
            if kind != "tool_result" {
                seen_regular = true;
            }
            let letter = match kind {
                "text" => {
                    if [OUT_A, OUT_B, OUT_C]
                        .iter()
                        .any(|probe| b["text"].as_str().is_some_and(|s| s.contains(probe)))
                    {
                        text_results += 1;
                    }
                    't'
                }
                "thinking" => {
                    if b["signature"] == SIGNATURE {
                        signatures += 1;
                    }
                    if b["thinking"] == "" {
                        empty_thoughts += 1;
                    }
                    's'
                }
                "tool_use" => {
                    let id = b["id"].as_str().unwrap_or("");
                    calls.push(id);
                    expected.insert(id);
                    if [A, B, C].contains(&id)
                        && call(id)["name"] == b["name"]
                        && call(id)["input"] == b["input"]
                    {
                        kept_arguments += 1;
                    }
                    'c'
                }
                "tool_result" => {
                    if seen_regular {
                        tools_first = false;
                    }
                    let id = b["tool_use_id"].as_str().unwrap_or("");
                    results.push(id);
                    let content = &b["content"];
                    let actual = content
                        .as_str()
                        .or_else(|| arr(content).iter().find_map(|inner| inner["text"].as_str()))
                        .unwrap_or_default();
                    if matches!(
                        actual,
                        "[tool_result unavailable]"
                            | "[Tool result missing in conversation history]"
                    ) {
                        repaired += 1;
                    }
                    if [A, B, C].contains(&id) && result(id)["content"] == actual {
                        output_matches += 1;
                    }
                    if b["is_error"] == true {
                        errors += 1;
                    }
                    for inner in arr(content) {
                        if inner["type"] == "tool_reference" && inner["tool_name"] == MCP {
                            refs += 1;
                        }
                        if inner["type"] == "text"
                            && inner["text"]
                                .as_str()
                                .is_some_and(|s| s.starts_with("[tool_reference:"))
                        {
                            ref_text += 1;
                        }
                    }
                    'r'
                }
                _ => '?',
            };
            role.push(letter);
        }
        if !expected.is_empty() {
            let next = msgs.get(idx + 1);
            let next_ids = next
                .into_iter()
                .flat_map(|v| arr(&v["content"]))
                .filter(|b| b["type"] == "tool_result")
                .filter_map(|b| b["tool_use_id"].as_str())
                .collect::<HashSet<_>>();
            adjacent &= next.is_some_and(|m| m["role"] == "user") && expected == next_ids;
        }
        shape.push(role);
    }
    let cs = calls.iter().copied().collect::<HashSet<_>>();
    let rs = results.iter().copied().collect::<HashSet<_>>();
    json!({"stream":payload["stream"],"shape":shape,"calls":calls.len(),"results":results.len(),
        "unique_pairs":cs==rs&&cs.len()==calls.len()&&rs.len()==results.len(),"adjacent":adjacent,
        "result_order_matches_calls":calls==results,"results_first":tools_first,
        "exact_call_arguments":kept_arguments,"exact_output_by_id":output_matches,
        "errors":errors,"placeholders":repaired,"outputs_demoted_to_text":text_results,
        "declared_refs":refs,"ref_placeholders":ref_text,"signed":signatures,"empty_thoughts":empty_thoughts,
        "initial_location":at(payload,INITIAL),"model_location":at(payload,UPDATE),"extra_location":at(payload,EXTRA),"user_text_location":at(payload,USER_TAIL)})
}

fn inspect(
    case: &str,
    endpoint: &Endpoint,
    source: &Value,
    stream: bool,
    channel: TargetChannel,
    baseline: &Value,
) -> Value {
    let mut body = source.clone();
    body["stream"] = json!(stream);
    let raw = serde_json::to_vec(&body).unwrap();
    let protocol = match endpoint {
        Endpoint::AnthropicMessages => "messages",
        Endpoint::OpenAiChatCompletions => "chat",
        Endpoint::OpenAiResponsesHttp => "responses",
        _ => unreachable!(),
    };
    let (ids, n) = original::extract_trailing_tool_result_call_ids(endpoint.wire_protocol(), &body);
    let mut row = json!({"case":case,"protocol":protocol,"channel":format!("{channel:?}"),"requested_stream":stream,
        "trailing":n,"trailing_distinct":ids.len(),"static_system_same":static_system_fingerprint(baseline)==static_system_fingerprint(&body)});
    let mut req = match parse_inbound(endpoint, &raw, &Default::default()) {
        Ok(req) => req,
        Err(err) => {
            let message = err.to_string();
            row["stage"] = json!("parser_rejected");
            row["reason"] = json!(if message.contains("1h before 5m") {
                "cache_order"
            } else if message.contains("four breakpoints") {
                "cache_count"
            } else if message.contains("unsupported role") {
                "role"
            } else {
                "other"
            });
            return row;
        }
    };
    row["parsed"] = parse_stats(&req);
    let original_calls: Vec<_> = req
        .items
        .iter()
        .filter_map(|item| {
            if let FlatBlock::ToolCall {
                call_id,
                name,
                args_json,
                ..
            } = &item.block
            {
                Some((
                    call_id.clone(),
                    name.clone(),
                    serde_json::from_str::<Value>(args_json).ok(),
                ))
            } else {
                None
            }
        })
        .collect();
    req.after_parse();
    row["normalized"] = parse_stats(&req);
    let draft = AttemptDraft::from_shared(Arc::new(req));
    let ctx = SlotContext::new(channel, "synthetic");
    let Ok(out) = CcNativeBuilder.fill(&draft, &ctx) else {
        row["stage"] = json!("builder_rejected");
        return row;
    };
    let bytes = loopback(&json!({"body":out.payload,"envelope":out.transport_envelope}));
    row["stage"] = json!("built");
    row["continuation"] = bytes["envelope"]["is_tool_continuation"].clone();
    row["out"] = metrics(&bytes["body"]);
    let sent_calls: Vec<_> = arr(&bytes["body"]["messages"])
        .iter()
        .flat_map(|message| arr(&message["content"]))
        .filter(|block| block["type"] == "tool_use")
        .collect();
    row["out"]["same_calls_as_parsed"] = json!(
        sent_calls.len() == original_calls.len()
            && original_calls.iter().zip(sent_calls).all(
                |((id, name, input), actual)| actual["id"] == id.as_str()
                    && actual["name"] == name.as_str()
                    && input.as_ref() == Some(&actual["input"])
            )
    );
    row
}
fn main() {
    // Input is generated exclusively here, never from user data.
    let cases = claude_cases();
    let baseline = &cases.iter().find(|(name, _)| *name == "first").unwrap().1;
    let mut orbit = if std::env::args().nth(1).as_deref() == Some("--orbit-pipe") {
        let mut options = std::env::args_os().skip(2);
        let mut cmd = std::process::Command::new(options.next().expect("python executable"));
        let script = options.next().expect("comparison script");
        let slot = options.next().expect("Orbit terminal/slot directory");
        let mut proc = cmd
            .env_clear()
            .env("HOME", ".")
            .env("TMPDIR", ".")
            .arg("-I")
            .arg("-B")
            .arg(script)
            .arg("--from-fixtures")
            .arg(slot)
            .stdin(std::process::Stdio::piped())
            .spawn()
            .expect("offline worker");
        let markers = json!({"initial":INITIAL,"model":UPDATE,"extra":EXTRA,"user_text":USER_TAIL,
            "signature":SIGNATURE,"mcp":MCP,"outputs":{(A):OUT_A,(B):OUT_B,(C):OUT_C}});
        writeln!(proc.stdin.as_mut().unwrap(), "{markers}").expect("markers");
        Some(proc)
    } else {
        None
    };
    let mut observe = |name: &str,
                       ep: &Endpoint,
                       source: &Value,
                       stream: bool,
                       channel: TargetChannel,
                       baseline: &Value| {
        let row = inspect(name, ep, source, stream, channel, baseline);
        if let Some(proc) = orbit.as_mut() {
            let mut body = source.clone();
            body["stream"] = json!(stream);
            // The serialized request uses the same serde_json conversion as inspect.
            // Delimit the structural report with a tab, not a field in the request.
            writeln!(proc.stdin.as_mut().unwrap(), "{row}\t{body}").expect("private fixture pipe");
        } else {
            println!("{row}");
        }
    };
    for channel in [TargetChannel::CcNativeCrag, TargetChannel::CcNativeShm] {
        for stream in [false, true] {
            for (name, source) in &cases {
                observe(
                    name,
                    &Endpoint::AnthropicMessages,
                    source,
                    stream,
                    channel,
                    baseline,
                );
            }
            for responses in [false, true] {
                let endpoint = if responses {
                    Endpoint::OpenAiResponsesHttp
                } else {
                    Endpoint::OpenAiChatCompletions
                };
                let base = openai_case(responses, &[A, B], false);
                for (label, order, follow) in [
                    ("parallel", vec![A, B], false),
                    ("reverse_results", vec![B, A], false),
                    ("continued_after_results", vec![A, B], true),
                    ("missing_result", vec![A], false),
                    ("wrong_id", vec![A, "toolu_other"], false),
                    ("duplicate_id", vec![A, A], false),
                ] {
                    observe(
                        label,
                        &endpoint,
                        &openai_case(responses, &order, follow),
                        stream,
                        channel,
                        &base,
                    );
                }
            }
        }
    }
    if let Some(mut proc) = orbit {
        drop(proc.stdin.take());
        assert!(
            proc.wait().expect("fixture worker status").success(),
            "worker failed"
        );
    }
}
