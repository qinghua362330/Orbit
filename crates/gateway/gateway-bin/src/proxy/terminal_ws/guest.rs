//! End-to-end synthetic turns through the real socket, guest HTTP relay,
//! background binding check, queue, permits and receipt settlement. A private
//! test subprocess gives the controller's OnceLock a loopback-only environment.
use super::*;
use axum::response::{IntoResponse, Response};
use axum::{Json, Router};
use gateway_store::{DrainStats, InflightMeta, RequestAttemptRow, RequestDebugRow};
use tokio::sync::mpsc;

const KEY: &str = "key_terminal_slot3917";
const MARKER: &str = "ORBIT_LOOPBACK_WS_TEST";
const ADMIN: &str = "synthetic_controller_only__________________";
const FIRST: &str = "req_00000000000000000000000000000001";
const SECOND: &str = "req_00000000000000000000000000000002";
const CANCELLED: &str = "req_00000000000000000000000000000003";
const TEXT: &str = "req_00000000000000000000000000000004";
const STREAMED: &str = "req_00000000000000000000000000000005";

#[tokio::test]
async fn terminal_ws_loopback_guest_and_receipts() {
    if std::env::var(MARKER).as_deref() == Ok("child") {
        assert_eq!(std::env::var("VM2API_TERMINAL_SECRET").unwrap(), ADMIN);
        tokio::time::timeout(Duration::from_secs(20), turns())
            .await
            .expect("guest turns");
        return;
    }
    assert_eq!(ADMIN.len(), 43);
    let calls = Arc::new(AtomicUsize::new(0));
    let observed = calls.clone();
    let worker = Router::new()
        .fallback(move |req: axum::extract::Request| worker_reply(req, observed.clone()));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let server = tokio::spawn(async move { axum::serve(listener, worker).await.unwrap() });
    let module = module_path!().split_once("::").unwrap().1;
    let test = format!("{module}::terminal_ws_loopback_guest_and_receipts");
    let child = tokio::process::Command::new(std::env::current_exe().unwrap())
        .args(["--exact", &test, "--nocapture"])
        .env_clear()
        .env(MARKER, "child")
        .env("HOST", "127.0.0.1")
        .env("VM2API_TERMINAL_PORT", addr.port().to_string())
        .env("VM2API_TERMINAL_SECRET", ADMIN)
        .env("ORBIT_EGRESS_IP_URL", format!("http://{addr}/never-probe"))
        .kill_on_drop(true)
        .output();
    let output = tokio::time::timeout(Duration::from_secs(30), child)
        .await
        .unwrap()
        .unwrap();
    server.abort();
    assert!(
        output.status.success(),
        "{} {}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    // New turn, pre-claim rejection, corrected tool result, cancelled turn.
    assert_eq!(calls.load(Ordering::SeqCst), 4);
}

async fn worker_reply(req: axum::extract::Request, calls: Arc<AtomicUsize>) -> Response {
    assert_eq!(req.headers()["x-slot-admin"], ADMIN);
    assert!(!req.headers().contains_key("authorization"));
    assert!(!req.headers().contains_key("x-api-key"));
    let path = req.uri().path();
    if path == "/control/slots" {
        return Json(json!({"data":[{"id":"slot3917","state":"ready","since":1}]})).into_response();
    }
    if path == "/control/slots/slot3917/proxy" {
        return Json(json!({"proxy_id":null,"proxy_url":null})).into_response();
    }
    if path == "/control/slots/slot3917/v1/usage" {
        let query = req.uri().query().unwrap();
        if query == "limit=0" {
            return Json(json!({"platform":"anthropic","unit":"percent_used","five_hour":{"utilization":12},"seven_day":null,"recent":[]})).into_response();
        }
        let (id, status) = if query.contains(TEXT) {
            (TEXT, "ok")
        } else if query.contains(STREAMED) {
            (STREAMED, "ok")
        } else if query.contains(FIRST) {
            (FIRST, "tool")
        } else if query.contains(SECOND) {
            (SECOND, "ok")
        } else {
            assert!(query.contains(CANCELLED));
            (CANCELLED, "cancelled")
        };
        return Json(json!({"recent":[{
            "request_id":id,"session":"55fd13c0-ac02-4b67-9eaf-ba1d9bc51f46",
            "route":if id == TEXT || id == STREAMED {"/v1/chat/completions"}else{"/v1/responses"},"status":status,"input_tokens":7,"output_tokens":3,
            "model":"sonnet","unknown_usage":false
        }]}))
        .into_response();
    }
    if path == "/control/slots/slot3917/v1/chat/completions" {
        let data = axum::body::to_bytes(req.into_body(), 8192).await.unwrap();
        let parsed: Value = serde_json::from_slice(&data).unwrap();
        assert_eq!(
            parsed["messages"],
            json!([{"role":"user","content":"one\ntwo!"}])
        );
        assert!(parsed.get("prompt").is_none());
        assert!(parsed.get("suffix").is_none());
        if parsed["stream"] == true {
            return Response::builder()
            .header("content-type","text/event-stream")
            .header("x-request-id",STREAMED)
            .body(Body::from("data: {\"model\":\"sonnet\",\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}\n\ndata: {\"choices\":[{\"finish_reason\":\"stop\"}],\"usage\":{\"total_tokens\":10}}\n\ndata: [DONE]\n\n")).unwrap();
        }
        return Response::builder()
            .header("content-type","application/json")
            .header("x-request-id",TEXT)
            .body(Body::from(json!({"id":"test","model":"sonnet","choices":[{"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"total_tokens":10}}).to_string())).unwrap();
    }
    assert_eq!(path, "/control/slots/slot3917/v1/responses");
    assert_eq!(req.method(), http::Method::POST);
    assert_eq!(req.headers()["x-conversation-id"], "thread-fixture");
    let data = axum::body::to_bytes(req.into_body(), 8192).await.unwrap();
    let parsed: Value = serde_json::from_slice(&data).unwrap();
    assert_eq!(parsed["model"], "sonnet");
    assert_eq!(parsed["stream"], true);
    let (rid, id, item) = match calls.fetch_add(1, Ordering::SeqCst) {
        0 => {
            assert_eq!(parsed["input"][0]["content"], "before");
            assert_eq!(parsed["input"][1]["content"], "start");
            assert!(parsed.get("previous_response_id").is_none());
            (
                FIRST,
                "resp_first",
                json!({"type":"function_call","call_id":"call_ok","name":"lookup","arguments":"{}"}),
            )
        }
        1 => {
            assert_eq!(parsed["previous_response_id"], "resp_first");
            assert_eq!(parsed["input"][0]["call_id"], "wrong");
            return Response::builder()
                .status(409)
                .header("content-type", "application/json")
                .header("x-request-id", "pre_conflict")
                .body(Body::from(
                    r#"{"error":{"message":"No matching pending tool.","code":"tool_conflict"}}"#,
                ))
                .unwrap();
        }
        2 => {
            assert_eq!(parsed["previous_response_id"], "resp_first");
            assert_eq!(parsed["input"][0]["type"], "function_call_output");
            assert_eq!(parsed["input"][0]["call_id"], "call_ok");
            assert_eq!(parsed["input"].as_array().unwrap().len(), 1);
            (
                SECOND,
                "resp_second",
                json!({"type":"message","role":"assistant","content":[{"type":"output_text","text":"done"}]}),
            )
        }
        3 => {
            assert_eq!(parsed["previous_response_id"], "resp_second");
            assert_eq!(parsed["input"], "stop");
            (CANCELLED, "resp_stopping", Value::Null)
        }
        _ => panic!("unexpected replay"),
    };
    let created = format!(
        "data: {}\n\n",
        json!({"type":"response.created","response":{"id":id}})
    );
    let body = if rid == CANCELLED {
        use futures_util::StreamExt;
        let stream = futures_util::stream::once(async move {
            Ok::<_, std::io::Error>(bytes::Bytes::from(created))
        })
        .chain(futures_util::stream::pending());
        Body::from_stream(stream)
    } else {
        let output = json!({"type":"response.output_item.done","output_index":0,"item":item});
        let done = json!({"type":"response.completed","response":{"id":id,"output":[item]}});
        Body::from(format!("{created}data: {output}\n\ndata: {done}\n\n"))
    };
    Response::builder()
        .header("content-type", "text/event-stream")
        .header("x-request-id", rid)
        .body(body)
        .unwrap()
}

#[derive(Default)]
struct Auth {
    admissions: AtomicUsize,
    permits: Arc<AtomicUsize>,
    billed: AtomicUsize,
}

#[async_trait::async_trait]
impl AuthStore for Auth {
    async fn authenticate_api_key(
        &self,
        token: &str,
    ) -> Result<Option<ApiKeyAuthRecord>, StoreError> {
        assert_eq!(token, "local-test-token");
        Ok(Some(ApiKeyAuthRecord {
            id: KEY.into(),
            status: "active".into(),
            key_hash: "synthetic-only".into(),
            tier_policy: Some(json!({"access_mode":"scoped","platforms":[]})),
            max_concurrency: Some(1),
            ..Default::default()
        }))
    }
    async fn acquire_concurrency(&self, id: &str, _: u32) -> Result<ConcurrencyPermit, StoreError> {
        assert_eq!(id, KEY);
        self.admissions.fetch_add(1, Ordering::SeqCst);
        let counter = self.permits.clone();
        assert_eq!(counter.fetch_add(1, Ordering::SeqCst), 0);
        Ok(ConcurrencyPermit::new(
            KEY,
            "synthetic-permit",
            Some(Box::new(move || {
                counter.fetch_sub(1, Ordering::SeqCst);
            })),
        ))
    }
    async fn record_billing_delta(&self, delta: BillingDelta) -> Result<(), StoreError> {
        assert_eq!(delta.api_key_id, KEY);
        assert_eq!(
            (delta.tokens_in, delta.tokens_out, delta.requests),
            (7, 3, 1)
        );
        self.billed.fetch_add(1, Ordering::SeqCst);
        Ok(())
    }
}

struct Ledger(mpsc::UnboundedSender<UsageLogRow>);
#[async_trait::async_trait]
impl LogSink for Ledger {
    fn enqueue_usage(&self, row: UsageLogRow) {
        self.0.send(row).unwrap();
    }
    fn enqueue_attempt(&self, _: RequestAttemptRow) {}
    fn enqueue_debug(&self, _: RequestDebugRow) {}
    fn mark_inflight(&self, _: &str, _: &InflightMeta) {}
    fn clear_inflight(&self, _: &str) {}
    async fn drain(&self, _: Duration) -> Result<DrainStats, StoreError> {
        Ok(DrainStats::default())
    }
}

async fn turns() {
    let auth = Arc::new(Auth::default());
    let mut dp = gateway(auth.clone());
    let (tx, mut logs) = mpsc::unbounded_channel();
    dp.log_sink = Arc::new(Ledger(tx));
    let state = GatewayHttpState::new(
        Arc::new(HandoverCoordinator::new(GatewayRole::Leader, None)),
        Some(dp),
    );
    let app = build_gateway_router(state);
    let monitor = tokio::spawn(crate::terminal_slots::monitor::activate());
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        axum::serve(
            listener,
            app.into_make_service_with_connect_info::<SocketAddr>(),
        )
        .await
        .unwrap();
    });
    let mut ws = handshake(
        addr,
        "/v1/responses",
        "X-Conversation-ID: thread-fixture\r\n",
        101,
    )
    .await;
    // The second warmup must not replace the first one's independent chain.
    let mut earlier = None;
    for (model, input) in [("sonnet", "before"), ("opus", "other")] {
        write(
            &mut ws,
            json!({"type":"response.create","model":model,"generate":false,"input":input}),
        )
        .await;
        for kind in [
            "response.created",
            "response.in_progress",
            "response.completed",
        ] {
            let frame = read(&mut ws).await;
            assert_eq!(frame["type"], kind, "{frame}");
            if model == "sonnet" && kind == "response.completed" {
                earlier = Some(frame["response"]["id"].clone());
            }
        }
    }
    let start =
        json!({"type":"response.create","previous_response_id":earlier.unwrap(),"input":"start"});
    write(&mut ws, start.clone()).await;
    for (id, rid) in [("resp_first", FIRST), ("resp_second", SECOND)] {
        for ty in [
            "response.created",
            "response.output_item.done",
            "response.completed",
        ] {
            let frame = read(&mut ws).await;
            assert_eq!(frame["type"], ty, "{frame}");
            if ty == "response.completed" {
                assert_eq!(frame["response"]["id"], id);
            }
        }
        let row = logs.recv().await.unwrap();
        assert_eq!(row.request_id, rid);
        assert_eq!(row.status, Some(200));
        assert_eq!(row.protocol.as_deref(), Some("openai.responses"));
        assert_eq!(row.final_state.as_deref(), Some("verified"));
        assert_eq!(auth.permits.load(Ordering::SeqCst), 0);
        if id == "resp_first" {
            write(&mut ws, start.clone()).await;
            let failure = read(&mut ws).await;
            assert_eq!(
                failure["error"]["code"], "previous_response_not_found",
                "{failure}"
            );
            for call_id in ["wrong", "call_ok"] {
                write(&mut ws,json!({"type":"response.create","input":[{"type":"function_call_output","call_id":call_id,"output":"OK"}]})).await;
                if call_id == "wrong" {
                    let failure = read(&mut ws).await;
                    assert_eq!(failure["status"], 409, "{failure}");
                    assert_eq!(failure["headers"]["x-should-retry"], "false");
                    assert_eq!(failure["request_id"], "pre_conflict");
                    assert_eq!(auth.billed.load(Ordering::SeqCst), 1);
                }
            }
        }
    }
    write(&mut ws, json!({"type":"response.create","input":"stop"})).await;
    assert_eq!(read(&mut ws).await["type"], "response.created");
    write(
        &mut ws,
        json!({"type":"response.cancel","response_id":"resp_stopping"}),
    )
    .await;
    assert_eq!(read(&mut ws).await["type"], "response.interrupt.accepted");
    assert_eq!(read(&mut ws).await["type"], "response.incomplete");
    let row = logs.recv().await.unwrap();
    assert_eq!(row.request_id, CANCELLED);
    assert_eq!(row.status, Some(499));
    assert_eq!(auth.admissions.load(Ordering::SeqCst), 4);
    assert_eq!(auth.billed.load(Ordering::SeqCst), 3);
    assert_eq!(auth.permits.load(Ordering::SeqCst), 0);
    assert!(logs.try_recv().is_err());
    // Exercise both legacy aliases through a real authenticated HTTP socket.
    let http = reqwest::Client::builder().no_proxy().build().unwrap();
    let totals = http
        .get(format!("http://{addr}/v1/usage?platform=claude&limit=0"))
        .header("x-api-key", "local-test-token")
        .send()
        .await
        .unwrap();
    assert_eq!(totals.status(), 200);
    assert_eq!(
        totals.json::<Value>().await.unwrap()["five_hour"]["utilization"],
        12
    );
    assert_eq!(auth.admissions.load(Ordering::SeqCst), 4);
    for (path, stream, receipt) in [
        ("/v1/completions", false, TEXT),
        ("/completions", true, STREAMED),
    ] {
        let res = http
            .post(format!("http://{addr}{path}"))
            .header("x-api-key", "local-test-token")
            .json(&json!({"prompt":["one","two"],"suffix":"!","model":"sonnet","stream":stream}))
            .send()
            .await
            .unwrap();
        assert_eq!(res.status(), 200);
        assert_eq!(res.headers()["x-request-id"], receipt);
        if stream {
            let lines = res.text().await.unwrap();
            assert!(lines.ends_with("data: [DONE]\n\n"), "{lines}");
            let events: Vec<Value> = lines
                .split("\n\n")
                .filter_map(|line| serde_json::from_str(line.strip_prefix("data: ")?).ok())
                .collect();
            assert_eq!(events.len(), 2);
            assert_eq!(events[0]["object"], "text_completion");
            assert_eq!(events[0]["choices"][0]["text"], "ok");
            assert_eq!(events[0]["id"], events[1]["id"]);
            assert_eq!(events[1]["usage"]["total_tokens"], 10);
        } else {
            let v = res.json::<Value>().await.unwrap();
            assert_eq!(v["object"], "text_completion");
            assert_eq!(v["choices"][0]["text"], "ok");
            assert_eq!(v["usage"]["total_tokens"], 10);
        }
        let row = logs.recv().await.unwrap();
        assert_eq!(row.request_id, receipt);
        assert_eq!(row.status, Some(200));
        assert_eq!(row.final_state.as_deref(), Some("verified"));
    }
    assert_eq!(auth.admissions.load(Ordering::SeqCst), 6);
    assert_eq!(auth.billed.load(Ordering::SeqCst), 5);
    assert_eq!(auth.permits.load(Ordering::SeqCst), 0);
    assert!(logs.try_recv().is_err());
    server.abort();
    monitor.abort();
}
