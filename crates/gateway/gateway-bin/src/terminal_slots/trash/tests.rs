use super::*;
use http::{HeaderValue, header};

fn disk() -> Value {
    json!({"id":"slot5100","name":"合成工作区","mode":"native","engine":"kvm",
        "node_id":"node-test","retired_ms":12345678,"revision":"b".repeat(32),
        "binding":"c".repeat(64),"proxy_id":"px-demo","proxy_sha256":"d".repeat(64)})
}
fn cluster(items: Value) -> Reply<Vec<Item>> {
    parse_list(
        Worker::Cluster,
        true,
        json!({"data":items}).to_string().as_bytes(),
    )
}

#[test]
fn records_must_belong_to_the_configured_worker() {
    let mut local = disk();
    local["node_id"] = Value::Null;
    local["engine"] = json!("docker");
    let parse = |value: &Value, split| {
        parse_list(
            Worker::Local,
            split,
            json!({"data":[value]}).to_string().as_bytes(),
        )
    };
    assert!(parse(&local, true).is_err());
    assert!(parse(&local, false).is_ok());
    assert!(cluster(json!([local])).is_err());
    for id in ["slot", "slot2", "slot4999"] {
        local["id"] = json!(id);
        assert!(parse(&local, true).is_ok());
    }
    for id in [
        "slot1",
        "slot0",
        "slot01",
        "slot001",
        "slot10000",
        "slotx",
        "../slot",
        "slot%32",
    ] {
        local["id"] = json!(id);
        assert!(parse(&local, false).is_err());
    }
    local["id"] = json!("slot3");
    local["engine"] = json!("kvm");
    assert!(parse(&local, true).is_err());
}

#[test]
fn incomplete_or_ambiguous_controller_responses_are_never_empty_success() {
    assert!(cluster(json!([])).unwrap().is_empty());
    for key in disk().as_object().unwrap().keys() {
        let mut v = disk();
        v.as_object_mut().unwrap().remove(key);
        assert!(cluster(json!([v])).is_err(), "{key}");
    }
    for (k, value) in [
        ("name", json!(" a ")),
        ("name", json!("x\nz")),
        ("name", json!("e".repeat(37))),
        ("mode", json!("unknown")),
        ("engine", json!("shell")),
        ("binding", Value::Null),
        ("retired_ms", json!(0)),
        ("retired_ms", json!(9_000_000_000_000_000_u64)),
        ("secret", json!("must never reach the panel")),
        ("node_id", json!("a/b")),
        ("id", json!("slot4")),
        ("revision", json!("B".repeat(32))),
        ("revision", json!("a".repeat(33))),
        ("binding", json!("c".repeat(63))),
        ("proxy_id", json!("http://invalid")),
        ("proxy_id", Value::Null),
        ("proxy_sha256", Value::Null),
        ("proxy_sha256", json!("f".repeat(65))),
    ] {
        let mut v = disk();
        v[k] = value;
        assert!(cluster(json!([v])).is_err(), "{k}");
    }
    assert!(cluster(json!([disk(), disk()])).is_err());
    for raw in [
        r#"{"data":[],"data":[]}"#,
        r#"{"data":[],"owner":true}"#,
        r#"{"data":[{"id":"slot2","id":"slot3"}]}"#,
        r#"{"data":[null]}"#,
        r#"[[]]"#,
    ] {
        assert!(parse_list(Worker::Local, false, raw.as_bytes()).is_err());
    }
    let row = disk();
    let fields = [
        "id",
        "name",
        "mode",
        "engine",
        "node_id",
        "retired_ms",
        "revision",
        "binding",
        "proxy_id",
        "proxy_sha256",
    ];
    let seq: Vec<_> = fields.iter().map(|k| &row[*k]).collect();
    assert!(cluster(json!([seq])).is_err());
}

#[test]
fn public_inventory_exposes_no_binding_proxy_or_secret() {
    let items = cluster(json!([disk()])).unwrap();
    let row = &items[0];
    let mut proofs = Proofs::new();
    assert_eq!(row.project(None)["reason"], "unverified");
    assert_eq!(row.project(Some(&proofs))["reason"], "key_changed");
    proofs.insert("slot5100".into(), "b".repeat(64));
    assert_eq!(row.project(Some(&proofs))["restorable"], false);
    proofs.insert("slot5100".into(), "c".repeat(64));
    let public = row.project(Some(&proofs));
    assert_eq!(
        public,
        json!({"id":"slot5100","name":"合成工作区","mode":"native",
        "engine":"kvm","node_id":"node-test","retired_ms":12345678,
        "revision":"b".repeat(32),"restorable":true,"reason":null})
    );
    let mut old = disk();
    for key in ["binding", "revision", "proxy_id", "proxy_sha256"] {
        old[key] = Value::Null;
    }
    let old = cluster(json!([old])).unwrap()[0].project(Some(&proofs));
    assert_eq!(old["reason"], "legacy");
    assert_eq!(old["restorable"], false);
}

#[test]
fn browser_provides_only_a_confirmation_and_restore_revision() {
    assert!(
        confirmation("delete", br#"{"confirm":true}"#)
            .unwrap()
            .is_none()
    );
    let revision = "f".repeat(32);
    let valid = json!({"confirm":true,"revision":revision}).to_string();
    assert_eq!(
        confirmation("restore", valid.as_bytes()).unwrap(),
        Some(revision)
    );
    assert!(confirmation("delete", valid.as_bytes()).is_err());
    for raw in [
        r#"{"confirm":true,"confirm":true}"#,
        r#"{"confirm":false}"#,
        r#"{"confirm":"true"}"#,
        r#"{"confirm":true,"binding":"client-selected"}"#,
        r#"{"confirm":true,"revision":"X"}"#,
        r#"{"confirm":true,"id":"slot2"}"#,
        r#"[true]"#,
    ] {
        for action in ["delete", "restore", "delete/other"] {
            assert!(confirmation(action, raw.as_bytes()).is_err());
        }
    }
    assert!(confirmation("restore", br#"{"confirm":true}"#).is_err());
}

#[test]
fn no_foreign_origins_or_pool_selectors() {
    let mut h = HeaderMap::new();
    assert!(validate_origin(&h).is_ok());
    h.insert("sec-fetch-site", HeaderValue::from_static("same-origin"));
    assert!(validate_origin(&h).is_ok());
    h.append("sec-fetch-site", HeaderValue::from_static("none"));
    assert_eq!(
        validate_origin(&h).unwrap_err().status(),
        StatusCode::FORBIDDEN
    );
    for site in ["cross-site", "same-site", "unknown"] {
        h.insert("sec-fetch-site", HeaderValue::from_static(site));
        assert!(validate_origin(&h).is_err());
    }
    h.clear();
    h.insert("x-vm2api-pool", HeaderValue::from_static("other"));
    assert!(validate_origin(&h).is_err());
}

#[tokio::test]
async fn only_stopped_verified_acknowledgements_reach_the_panel() {
    for (restore, raw) in [
        (true, r#"{"restored":"slot3","state":"stopped"}"#),
        (false, r#"{"deleted":"slot3","recoverable":true}"#),
    ] {
        let reply = checked_reply("slot3", restore, raw.as_bytes()).unwrap();
        assert_eq!(reply.status(), StatusCode::OK);
        assert_eq!(reply.headers()[header::CACHE_CONTROL], "no-store");
        let bytes = to_bytes(reply.into_body(), 512).await.unwrap();
        let value: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(value["data"], serde_json::from_str::<Value>(raw).unwrap());
        assert!(checked_reply("slot4", restore, raw.as_bytes()).is_err());
        assert!(checked_reply("slot3", !restore, raw.as_bytes()).is_err());
    }
    for raw in [
        r#"{"restored":"slot3","state":"running"}"#,
        r#"{"deleted":"slot3","recoverable":false}"#,
        r#"{"restored":"slot3","state":"stopped","key":"hidden"}"#,
    ] {
        assert!(checked_reply("slot3", true, raw.as_bytes()).is_err());
        assert!(checked_reply("slot3", false, raw.as_bytes()).is_err());
    }
}

#[test]
fn immutable_identity_includes_owner_and_creation_but_never_a_token() {
    let base = proof("key_terminal_slot2", Some("owner"), "t0");
    assert!(lower_hex(&base, 64));
    assert_ne!(base, proof("key_terminal_slot2", None, "t0"));
    assert_ne!(base, proof("key_terminal_slot3", Some("owner"), "t0"));
    assert_ne!(base, proof("key_terminal_slot2", Some("owner"), "t1"));
    assert_ne!(proof("a", Some("b:c"), "d"), proof("a:b", Some("c"), "d"));
}

#[tokio::test]
async fn only_an_unchanged_private_key_can_recover_postgres() {
    use deadpool_postgres::{
        Manager, Pool,
        tokio_postgres::{Config, NoTls},
    };
    let Ok(url) = std::env::var("VM2API_TEST_PG_URL") else {
        return;
    };
    let cfg = url
        .parse::<Config>()
        .expect("test PostgreSQL configuration");
    let pool = Pool::builder(Manager::new(cfg, NoTls))
        .max_size(1)
        .build()
        .unwrap();
    let mut client = pool.get().await.unwrap();
    let tx = client.transaction().await.unwrap();
    // No credential column exists. This checks that proof lookup is metadata-only.
    tx.batch_execute("
        CREATE TEMP TABLE users(id text primary key, deleted_at text) ON COMMIT DROP;
        CREATE TEMP TABLE api_keys(id text primary key, user_id text, created_at text, deleted_at text,
            key_mode text default 'standard',access_mode text default 'scoped',
            platforms jsonb default '[]',default_pool_id text,status text default 'active') ON COMMIT DROP;
        CREATE TEMP TABLE api_key_pool_bindings(api_key_id text) ON COMMIT DROP;
        INSERT INTO users(id) VALUES ('owner'),('other');
        INSERT INTO api_keys(id,user_id,created_at) VALUES
          ('key_terminal_slot3','owner','t0'),('key_terminal_slot4',NULL,'t2');
    ").await.unwrap();
    let ids = vec![
        "key_terminal_slot3".into(),
        "key_terminal_slot4".into(),
        "key_terminal_slot7".into(),
    ];
    let initial = fetch(&tx, &ids, false).await.unwrap();
    assert_eq!(initial.len(), 2);
    assert_eq!(initial["slot4"], proof("key_terminal_slot4", None, "t2"));
    tx.batch_execute("UPDATE api_keys SET status='disabled'")
        .await
        .unwrap();
    assert_eq!(initial, fetch(&tx, &ids, true).await.unwrap());
    for statement in [
        "UPDATE api_keys SET user_id='other'",
        "UPDATE api_keys SET created_at='t1'",
        "UPDATE api_keys SET user_id=NULL",
    ] {
        tx.batch_execute("SAVEPOINT changes").await.unwrap();
        tx.batch_execute(statement).await.unwrap();
        let changed = fetch(&tx, &ids, true).await.unwrap();
        assert_ne!(initial["slot3"], changed["slot3"]);
        tx.batch_execute("ROLLBACK TO changes").await.unwrap();
    }
    for statement in [
        "UPDATE users SET deleted_at='gone'",
        "UPDATE api_keys SET user_id='gone'",
        "UPDATE api_keys SET created_at=''",
        "UPDATE api_keys SET deleted_at='gone'",
        "UPDATE api_keys SET key_mode='image'",
        "UPDATE api_keys SET access_mode='all'",
        "UPDATE api_keys SET platforms='[\"anthropic\"]'",
        "UPDATE api_keys SET default_pool_id='p'",
        "INSERT INTO api_key_pool_bindings VALUES('key_terminal_slot3')",
    ] {
        tx.batch_execute("SAVEPOINT changes").await.unwrap();
        tx.batch_execute(statement).await.unwrap();
        assert!(!fetch(&tx, &ids, true).await.unwrap().contains_key("slot3"));
        tx.batch_execute("ROLLBACK TO changes").await.unwrap();
    }
    tx.rollback().await.unwrap();
}
