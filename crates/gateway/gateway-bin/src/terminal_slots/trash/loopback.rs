//! Real panel middleware -> authenticated worker -> synthetic stopped disk.
//! Run in an isolated process to avoid carrying the OnceLock worker and
//! Linux activation flags into unrelated tests. The only SQL targets pg_temp.
use super::*;
use crate::terminal_panel::TerminalPanel;
use axum::{
    Router,
    extract::{ConnectInfo, Request},
};
use deadpool_postgres::{
    Manager, Pool,
    tokio_postgres::{Config, NoTls},
};
use std::{net::SocketAddr, process::Stdio, sync::Arc};
use tokio::{
    io::{AsyncBufReadExt, BufReader},
    process::Command,
};
use tower::ServiceExt;
use vm2_panel::{
    config::{Env, PanelConfig},
    services::{NoSlots, PanelData},
    state::PanelStateBuilder,
    store::{MemorySessions, MemorySettings, MemoryUsers},
};

const CHILD: &str = "ORBIT_PANEL_FIXTURE_CHILD";
const ADMIN: &str = "panel-only-synthetic-identity";

#[tokio::test]
#[ignore = "isolated Linux with Python 3.11+, the source tree and VM2API_TEST_PG_URL"]
async fn linux_panel_controller_roundtrip() {
    assert_eq!(std::env::consts::OS, "linux");
    let url = std::env::var("VM2API_TEST_PG_URL").expect("an isolated test database");
    let uri = url::Url::parse(&url).expect("test DB URL");
    assert!(matches!(
        uri.host_str(),
        Some("127.0.0.1" | "localhost" | "[::1]")
    ));
    if std::env::var(CHILD).as_deref() == Ok("local") {
        timeout(Duration::from_secs(20), exercise(&url))
            .await
            .expect("panel deadline");
        return;
    }
    let script = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../tools/orbit-parity/controller.py");
    let mut controller = Command::new("python3")
        .args(["-I", "-B"])
        .arg(script)
        .env_clear()
        .env("PATH", "/usr/local/bin:/usr/bin:/bin")
        .env("HOME", "/nonexistent")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .unwrap();
    let mut config = String::new();
    let mut reader = BufReader::new(controller.stdout.take().unwrap());
    timeout(Duration::from_secs(10), reader.read_line(&mut config))
        .await
        .unwrap()
        .unwrap();
    let Some((port, token)) = config.trim().split_once(' ') else {
        panic!("controller did not start")
    };
    assert!(port.parse::<u16>().is_ok_and(|p| p > 0));
    assert_eq!(token.len(), 43);
    let module = module_path!().split_once("::").unwrap().1;
    let child = Command::new(std::env::current_exe().unwrap())
        .args([
            "--ignored",
            "--exact",
            &format!("{module}::linux_panel_controller_roundtrip"),
            "--nocapture",
        ])
        .env_clear()
        .env(CHILD, "local")
        .env("HOST", "127.0.0.1")
        .env("VM2API_TERMINAL_RUNTIME", "linux-docker")
        .env("VM2API_TEST_PG_URL", url)
        .env("VM2API_TERMINAL_PORT", port)
        .env("VM2API_TERMINAL_SECRET", token)
        .kill_on_drop(true)
        .output();
    let output = timeout(Duration::from_secs(35), child)
        .await
        .unwrap()
        .unwrap();
    drop(controller.stdin.take());
    let ended = timeout(Duration::from_secs(10), controller.wait())
        .await
        .unwrap()
        .unwrap();
    assert!(
        output.status.success(),
        "panel child failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(String::from_utf8_lossy(&output.stdout).contains("1 passed"));
    assert!(ended.success());
}

async fn request(app: &Router, path: &str, body: Option<Value>, status: u16) -> Value {
    let uri = format!("/api/panel/terminal-slots/{path}");
    let method = if body.is_some() { "POST" } else { "GET" };
    let req = Request::builder()
        .method(method)
        .uri(&uri)
        .header("authorization", format!("Bearer {ADMIN}"))
        .header("host", "127.0.0.1:8787")
        .header("origin", "http://127.0.0.1:8787")
        .header("sec-fetch-site", "same-origin")
        .header("content-type", "application/json")
        .extension(ConnectInfo(
            "127.0.0.1:35701".parse::<SocketAddr>().unwrap(),
        ))
        .body(body.map_or_else(Body::empty, |v| Body::from(v.to_string())))
        .unwrap();
    let response = app.clone().oneshot(req).await.unwrap();
    let code = response.status().as_u16();
    let bytes = to_bytes(response.into_body(), 8192).await.unwrap();
    let reply: Value = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    assert_eq!(
        code,
        status,
        "{method} {uri}, code {:?}",
        reply.pointer("/error/code")
    );
    if code < 300 {
        assert_eq!(reply["ok"], true);
    }
    reply["data"].clone()
}

async fn exercise(url: &str) {
    let config = url.parse::<Config>().expect("test DB configuration");
    let pool = Pool::builder(Manager::new(config, NoTls))
        .max_size(1)
        .build()
        .unwrap();
    // Exactly one persistent private connection, no shared table reads.
    pool.get().await.unwrap().batch_execute("
        SET search_path TO pg_temp;
        CREATE TEMP TABLE users(id text primary key, deleted_at text);
        CREATE TEMP TABLE api_keys(id text primary key, user_id text, created_at text, deleted_at text,
            key_mode text default 'standard',access_mode text default 'scoped',
            platforms jsonb default '[]',default_pool_id text,status text default 'disabled');
        CREATE TEMP TABLE api_key_pool_bindings(api_key_id text);
        CREATE TEMP TABLE proxies(id text,protocol text,host text,port int,username text,password text,
            enabled int,deleted_at text,geo_ip text);
        INSERT INTO proxies VALUES('px-sample','http','fixture.invalid',3128,NULL,NULL,1,NULL,'192.0.2.1');
        INSERT INTO users(id) VALUES ('owner'),('other');
        INSERT INTO api_keys(id,user_id,created_at) VALUES ('key_terminal_slot','owner','t0');
    ").await.unwrap();
    let store = vm2_store::Store::new(
        vm2_store::pool::Db::from_pool(pool.clone()),
        vm2_store::time::ManualClock::new(1_760_000_000_000),
        vm2_store::config::CacheConfig::resolve(&serde_json::Map::new()),
        vm2_store::secure::SecretBox::new(None),
    );
    let state = PanelStateBuilder::new(
        PanelConfig::from_env(Env::from_pairs([("KIN_API_KEY", ADMIN)])),
        Arc::new(MemorySettings::new()),
        Arc::new(MemoryUsers::new()),
        Arc::new(MemorySessions::new()),
    )
    .extension(Arc::new(TerminalPanel))
    .data(PanelData::new(store, Arc::new(NoSlots)))
    .build();
    let app = vm2_panel::panel_app(state);
    let owned = crate::RouteOwnership::embedded_default();
    for (method, route) in [
        ("GET", "trash"),
        ("POST", "slot/delete"),
        ("POST", "slot/restore"),
        ("GET", "slot/dispatch"),
        ("POST", "slot/dispatch"),
    ] {
        assert!(owned.should_serve_control_plane_http_in_rust(
            method,
            &format!("/api/panel/terminal-slots/{route}")
        ));
    }
    assert_eq!(request(&app, "trash", None, 200).await, json!([]));
    request(&app, "trash?beta=true", None, 400).await;
    request(
        &app,
        "slot/delete",
        Some(json!({"confirm":true,"binding":"invalid"})),
        400,
    )
    .await;
    request(&app, "slot2/start", Some(json!({})), 409).await;
    let remove = Some(json!({"confirm":true}));
    assert_eq!(
        request(&app, "slot/delete", remove.clone(), 200).await,
        json!({"deleted":"slot","recoverable":true})
    );
    request(&app, "slot/delete", remove, 409).await;
    let rows = request(&app, "trash", None, 200).await;
    let row = &rows[0];
    assert_eq!(row["id"], "slot");
    assert_eq!(row["restorable"], true);
    for hidden in [
        "binding",
        "proxy_id",
        "proxy_sha256",
        "spec",
        "key",
        "proxy_url",
    ] {
        assert!(row.get(hidden).is_none());
    }
    let payload = Some(json!({"confirm":true,"revision":row["revision"]}));
    request(
        &app,
        "slot/restore",
        Some(json!({"confirm":true,"revision":"f".repeat(32)})),
        409,
    )
    .await;
    pool.get()
        .await
        .unwrap()
        .batch_execute("UPDATE api_keys SET user_id='other'")
        .await
        .unwrap();
    assert_eq!(
        request(&app, "trash", None, 200).await[0]["reason"],
        "key_changed"
    );
    request(&app, "slot/restore", payload.clone(), 409).await;
    pool.get()
        .await
        .unwrap()
        .batch_execute("UPDATE api_keys SET user_id='owner'; UPDATE proxies SET port=8080")
        .await
        .unwrap();
    request(&app, "slot/restore", payload.clone(), 409).await;
    pool.get()
        .await
        .unwrap()
        .batch_execute("UPDATE proxies SET port=3128")
        .await
        .unwrap();
    assert_eq!(
        request(&app, "slot/restore", payload.clone(), 200).await,
        json!({"restored":"slot","state":"stopped"})
    );
    request(&app, "slot/restore", payload, 409).await;
    assert_eq!(request(&app, "trash", None, 200).await, json!([]));
    let client = pool.get().await.unwrap();
    let key = client
        .query_one("SELECT user_id,status FROM api_keys", &[])
        .await
        .unwrap();
    assert_eq!(key.get::<_, &str>(0), "owner");
    assert_eq!(key.get::<_, &str>(1), "disabled");
}
