//! Administrator-only, non-destructive retirement. The controller owns the
//! disks and the registry. The gateway proves key ownership without reading
//! or issuing a credential. Nothing here calls the VM, starts a slot or
//! delegates restoration to the pool scheduler.
use super::{
    Body, Bytes, HeaderMap, Method, PanelState, Reply, Response, StatusCode, Value, Worker,
    controls, empty_control_read, failure, invalid, json, keys, payload, private, proxy_guard,
    queue, resolve_proxy, to_bytes, valid_proxy_id, workers, wrapped,
};
use deadpool_postgres::GenericClient;
use serde::{Deserialize, Deserializer};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, HashSet},
    time::Duration,
};
use tokio::time::timeout;

const MAX_LIST: usize = 8 * 1024 * 1024;
const LIMIT: Duration = Duration::from_secs(5);

fn offline() -> Response {
    failure(
        StatusCode::SERVICE_UNAVAILABLE,
        "terminal_trash_unavailable",
        "回收站暂不可用。请核对网关、终端控制器和数据库版本，再刷新列表。",
    )
}

fn conflict() -> Response {
    failure(
        StatusCode::CONFLICT,
        "terminal_trash_conflict",
        "当前状态、原盘、代理或密钥归属无法核实。请刷新并检查原槽配置，未自动重试。",
    )
}

fn lower_hex(value: &str, length: usize) -> bool {
    value.len() == length
        && value
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

// Explicit nulls are part of this protocol. Missing fields must never be
// interpreted as a direct connection or an unbound legacy slot.
fn nullable<'de, D: Deserializer<'de>>(d: D) -> Result<Option<String>, D::Error> {
    Option::<String>::deserialize(d)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Item {
    id: String,
    name: String,
    mode: String,
    engine: String,
    #[serde(deserialize_with = "nullable")]
    node_id: Option<String>,
    retired_ms: u64,
    #[serde(deserialize_with = "nullable")]
    revision: Option<String>,
    #[serde(deserialize_with = "nullable")]
    binding: Option<String>,
    #[serde(deserialize_with = "nullable")]
    proxy_id: Option<String>,
    #[serde(deserialize_with = "nullable")]
    proxy_sha256: Option<String>,
}

impl Item {
    fn valid(&self, worker: Worker, split: bool) -> bool {
        let cluster = worker == Worker::Cluster;
        self.id != "slot1"
            && workers::ordinal(&self.id).is_some_and(|n| Worker::owner(n, split) == worker)
            && !self.name.is_empty()
            && self.name.trim() == self.name
            && self.name.chars().count() <= 36
            && !self.name.chars().any(char::is_control)
            && matches!(self.mode.as_str(), "native" | "demo" | "deepseek")
            && (self.engine == "docker" || (cluster && self.engine == "kvm"))
            && match &self.node_id {
                None => !cluster,
                Some(n) => cluster && vm2_panel::handlers::cluster::valid_node_id(n),
            }
            && (1..=8_640_000_000_000_000).contains(&self.retired_ms)
            && self.revision.is_some() == self.binding.is_some()
            && self.revision.as_ref().is_none_or(|r| lower_hex(r, 32))
            && self.binding.as_ref().is_none_or(|b| lower_hex(b, 64))
            && self.proxy_id.is_some() == self.proxy_sha256.is_some()
            && self.proxy_id.as_deref().is_none_or(valid_proxy_id)
            && self.proxy_sha256.as_ref().is_none_or(|s| lower_hex(s, 64))
    }

    fn project(&self, bindings: Option<&Proofs>) -> Value {
        let reason = match (self.binding.as_deref(), bindings) {
            (None, _) => Some("legacy"),
            (_, None) => Some("unverified"),
            (Some(recorded), Some(current))
                if current.get(&self.id).map(String::as_str) == Some(recorded) =>
            {
                None
            }
            _ => Some("key_changed"),
        };
        json!({
            "id":self.id, "name":self.name, "mode":self.mode, "engine":self.engine,
            "node_id":self.node_id, "retired_ms":self.retired_ms,
            "revision":self.revision, "restorable":reason.is_none(),"reason":reason,
        })
    }

    async fn check_proxy(&self, state: &PanelState) -> Reply<()> {
        if let Some(id) = &self.proxy_id {
            let live = resolve_proxy(state, id).await.map_err(|_| conflict())?;
            if self.proxy_sha256.as_deref()
                != Some(format!("{:x}", Sha256::digest(live.url.as_bytes())).as_str())
            {
                return Err(conflict());
            }
        }
        Ok(())
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct List {
    data: Vec<Box<serde_json::value::RawValue>>,
}

fn parse_list(worker: Worker, split: bool, raw: &[u8]) -> Reply<Vec<Item>> {
    let List { data } = controls::object::<List>(raw).ok_or_else(offline)?;
    if data.len() > 9999 {
        return Err(offline());
    }
    let mut seen = HashSet::with_capacity(data.len());
    let mut items = Vec::with_capacity(data.len());
    for record in data {
        let item = controls::object::<Item>(record.get().as_bytes()).ok_or_else(offline)?;
        if !item.valid(worker, split) || !seen.insert(item.id.clone()) {
            return Err(offline());
        }
        items.push(item);
    }
    Ok(items)
}

pub(super) async fn bounded(mut response: reqwest::Response, limit: usize) -> Reply<Vec<u8>> {
    if response.status() != StatusCode::OK {
        return Err(match response.status() {
            StatusCode::CONFLICT | StatusCode::GONE | StatusCode::LOCKED => conflict(),
            _ => offline(),
        });
    }
    let mut raw = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(|_| offline())? {
        if chunk.len() > limit - raw.len() {
            return Err(offline());
        }
        raw.extend_from_slice(&chunk);
    }
    Ok(raw)
}

async fn read(worker: Worker) -> Reply<Vec<Item>> {
    timeout(LIMIT, async {
        let response = worker
            .backend()?
            .send(Method::GET, "/trash", "", None, Bytes::new())
            .await
            .map_err(|_| offline())?;
        parse_list(
            worker,
            workers::enabled(),
            &bounded(response, MAX_LIST).await?,
        )
    })
    .await
    .map_err(|_| offline())?
}

// Only the primary key, immutable owner and creation date are compared.
// Key rotation, expiration, disabling and rate changes deliberately keep
// the same proof. Never SELECT the secret, hash, password or credentials.
type Proofs = BTreeMap<String, String>;
const PROOF_QUERY: &str = "SELECT k.id, k.user_id, k.created_at
 FROM api_keys k
 WHERE k.id=ANY($1::text[]) AND k.deleted_at IS NULL
 AND k.created_at IS NOT NULL AND btrim(k.created_at) <> ''
 AND k.key_mode='standard' AND k.access_mode='scoped' AND k.platforms='[]'::jsonb
 AND NULLIF(k.default_pool_id, '') IS NULL
 AND NOT EXISTS (SELECT 1 FROM api_key_pool_bindings b WHERE b.api_key_id=k.id)
 AND (k.user_id IS NULL OR EXISTS (
   SELECT 1 FROM users u WHERE u.id=k.user_id AND u.deleted_at IS NULL
 ))";

fn proof(key: &str, user: Option<&str>, created: &str) -> String {
    let material = json!(["orbit-terminal-owner-v1", key, user, created]);
    format!("{:x}", Sha256::digest(material.to_string().as_bytes()))
}

async fn fetch(client: &impl GenericClient, ids: &[String], lock: bool) -> Reply<Proofs> {
    let query = if lock {
        format!("{PROOF_QUERY} FOR SHARE OF k")
    } else {
        PROOF_QUERY.to_string()
    };
    let rows = client.query(&query, &[&ids]).await.map_err(|_| offline())?;
    let mut result = Proofs::new();
    for row in rows {
        let key: &str = row.try_get(0).map_err(|_| offline())?;
        let user: Option<&str> = row.try_get(1).map_err(|_| offline())?;
        let created: &str = row.try_get(2).map_err(|_| offline())?;
        let slot = keys::terminal_slot_id(key).ok_or_else(offline)?;
        result.insert(slot.into(), proof(key, user, created));
    }
    Ok(result)
}

async fn current_keys(state: &PanelState, items: &[Item]) -> Option<Proofs> {
    let ids: Vec<String> = items
        .iter()
        .filter(|item| item.revision.is_some())
        .filter_map(|s| keys::terminal_key_id(&s.id))
        .collect();
    if ids.is_empty() {
        return Some(Proofs::new());
    }
    let client = state.data.as_ref()?.store.db().hot().await.ok()?;
    fetch(&client, &ids, false).await.ok()
}

fn validate_origin(headers: &HeaderMap) -> Reply<()> {
    let mut sites = headers.get_all("sec-fetch-site").iter();
    if sites
        .next()
        .is_some_and(|v| v != "same-origin" && v != "none")
        || sites.next().is_some()
    {
        return Err(private());
    }
    if headers.contains_key("x-vm2api-pool") {
        return Err(invalid());
    }
    Ok(())
}

pub(super) async fn list(state: &PanelState, headers: &HeaderMap, body: Body) -> Reply<Response> {
    validate_origin(headers)?;
    empty_control_read(headers, body).await?;
    let mut items = if workers::enabled() {
        let (mut a, b) = tokio::try_join!(read(Worker::Local), read(Worker::Cluster))?;
        a.extend(b);
        a
    } else {
        read(Worker::Local).await?
    };
    items.sort_by_key(|s| std::cmp::Reverse(s.retired_ms));
    let bindings = timeout(LIMIT, current_keys(state, &items))
        .await
        .ok()
        .flatten();
    let rows = items.iter().map(|s| s.project(bindings.as_ref())).collect();
    Ok(wrapped(StatusCode::OK, Value::Array(rows)))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Confirm {
    confirm: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Restore {
    confirm: bool,
    revision: String,
}

fn confirmation(action: &str, bytes: &[u8]) -> Reply<Option<String>> {
    match action {
        "delete" if controls::object::<Confirm>(bytes).is_some_and(|r| r.confirm) => Ok(None),
        "restore" => controls::object::<Restore>(bytes)
            .filter(|r| r.confirm && lower_hex(&r.revision, 32))
            .map(|r| Some(r.revision))
            .ok_or_else(invalid),
        _ => Err(invalid()),
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Restored {
    restored: String,
    state: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Retired {
    deleted: String,
    recoverable: bool,
}

fn checked_reply(id: &str, restore: bool, raw: &[u8]) -> Reply<Response> {
    let data = if restore {
        let saved = controls::object::<Restored>(raw).ok_or_else(offline)?;
        if saved.restored != id || saved.state != "stopped" {
            return Err(offline());
        }
        json!({"restored":id,"state":"stopped"})
    } else {
        let saved = controls::object::<Retired>(raw).ok_or_else(offline)?;
        if saved.deleted != id || !saved.recoverable {
            return Err(offline());
        }
        json!({"deleted":id,"recoverable":true})
    };
    Ok(wrapped(StatusCode::OK, data))
}

pub(super) async fn update(
    state: &PanelState,
    id: &str,
    action: &str,
    headers: &HeaderMap,
    body: Body,
) -> Reply<Response> {
    validate_origin(headers)?;
    let bytes = to_bytes(body, 256).await.map_err(|_| invalid())?;
    let revision = confirmation(action, &bytes)?;
    // Finish the ownership check and write under one lock even if the
    // authenticated browser leaves after submitting the confirmation.
    let state = state.clone();
    let id = id.to_owned();
    tokio::spawn(async move { change(&state, &id, revision).await })
        .await
        .map_err(|_| offline())?
}

async fn change(state: &PanelState, id: &str, revision: Option<String>) -> Reply<Response> {
    let action = if revision.is_some() {
        "restore"
    } else {
        "delete"
    };
    if id == "slot1" || queue::has_traffic(id) {
        return Err(conflict());
    }
    let key = keys::terminal_key_id(id).ok_or_else(invalid)?;
    let worker = Worker::for_id(id)?;
    let _placement = workers::PLACEMENT.read().await;
    // Require a current, readable registry before accepting a mutation. An
    // older controller must never interpret a new retirement as a legacy one.
    let existing = read(worker).await?.into_iter().find(|s| s.id == id);
    match (&existing, &revision) {
        (Some(item), Some(expected)) if item.revision.as_ref() == Some(expected) => {
            item.check_proxy(state).await?
        }
        (None, None) => {}
        _ => return Err(conflict()),
    }
    // Keep the immutable owner stable until the controller's revision CAS
    // finishes. No quota updates or token issuance are part of this path.
    let mut client = state
        .data
        .as_ref()
        .ok_or_else(offline)?
        .store
        .db()
        .hot()
        .await
        .map_err(|_| offline())?;
    let tx = client.transaction().await.map_err(|_| offline())?;
    tx.batch_execute("SET LOCAL lock_timeout = '2s'")
        .await
        .map_err(|_| offline())?;
    let mut binding = fetch(&tx, &[key], true).await?;
    let current = binding.remove(id).ok_or_else(conflict)?;
    if existing
        .as_ref()
        .is_some_and(|s| s.binding.as_ref() != Some(&current))
        || queue::has_traffic(id)
    {
        return Err(conflict());
    }
    let expires_ms = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_err(|_| offline())?
        .as_millis() as u64
        + 20_000;
    let mut data = json!({"confirm":true,"binding":current,"expires_ms":expires_ms});
    if let Some(r) = &revision {
        data["revision"] = json!(r);
    }
    let suffix = format!("/{id}/{action}");
    let _change = proxy_guard::shared().changing(id);
    let _history = payload::history::panel_request(&Method::POST, &suffix);
    // Never hold a DB lock for the much longer inference timeout. A lost
    // acknowledgement is ambiguous. Read the registry, never repeat the POST.
    let raw = timeout(Duration::from_secs(30), async {
        let res = worker
            .backend()?
            .send(
                Method::POST,
                &suffix,
                "",
                None,
                Bytes::from(data.to_string()),
            )
            .await
            .map_err(|_| offline())?;
        bounded(res, 512).await
    })
    .await
    .map_err(|_| offline())??;
    let response = checked_reply(id, revision.is_some(), &raw)?;
    tx.commit().await.map_err(|_| offline())?;
    Ok(response)
}

#[cfg(test)]
mod loopback;
#[cfg(test)]
mod tests;
