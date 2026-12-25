//! A terminal uses one immutable native key ID. Its token can rotate without
//! changing the slot. No regular scheduler platform or custom pool is granted.

use super::*;
use crate::acl::PanelRole;
use crate::auth::AuthKind;

const PREFIX: &str = "key_terminal_";

fn valid_slot_id(id: &str) -> bool {
    let Some(n) = id.strip_prefix("slot") else {
        return false;
    };
    n.is_empty() || (n.len() <= 4 && !n.starts_with('0') && n.bytes().all(|b| b.is_ascii_digit()))
}

/// Reserve the entire namespace. Malformed IDs must never fall through to a regular upstream.
pub fn is_terminal_key_id(key_id: &str) -> bool {
    key_id.starts_with(PREFIX)
}

pub fn terminal_slot_id(key_id: &str) -> Option<&str> {
    key_id
        .strip_prefix(PREFIX)
        .filter(|slot| valid_slot_id(slot))
}

pub fn terminal_key_id(slot_id: &str) -> Option<String> {
    valid_slot_id(slot_id).then(|| format!("{PREFIX}{slot_id}"))
}

fn checked_key_id(slot_id: &str) -> Result<String, Response> {
    terminal_key_id(slot_id).ok_or_else(|| {
        key_failure(
            KeyError::new("invalid_terminal_slot", "终端槽位编号无效"),
            None,
        )
    })
}

/// Test primary-key occupancy only. Disabled or soft-deleted rows still own the ID.
pub async fn terminal_key_exists(state: &PanelState, slot_id: &str) -> Result<bool, Response> {
    let id = checked_key_id(slot_id)?;
    let data = data_of(state).map_err(IntoResponse::into_response)?;
    let client = data
        .store
        .db()
        .hot()
        .await
        .map_err(|_| crate::response::internal_error())?;
    client
        .query_one(
            "SELECT EXISTS (SELECT 1 FROM api_keys WHERE id = $1)",
            &[&id],
        )
        .await
        .and_then(|row| row.try_get(0))
        .map_err(|_| crate::response::internal_error())
}

pub(super) fn check_delete(id: &str) -> Result<(), KeyError> {
    if is_terminal_key_id(id) {
        return Err(KeyError::new(
            "terminal_key_delete_forbidden",
            "终端密钥与槽位固定绑定，不能删除。请改用停用或轮换。",
        )
        .with_status(409));
    }
    Ok(())
}

// Until the first native guest has claimed it the local marker is tied to
// the exact imported token. Rotation would strand that handoff permanently.
fn rotation_allowed(id: &str, binding_dir: Option<&std::path::Path>) -> bool {
    if id != "key_terminal_slot" {
        return true;
    }
    let Some(dir) = binding_dir else { return true };
    matches!(dir.join("native.pending").try_exists(), Ok(false))
}

pub(super) fn require_rotatable(id: &str) -> Result<(), Response> {
    if crate::terminal_origin::linux_docker()
        && !rotation_allowed(
            id,
            std::env::var_os("VM2API_TERMINAL_BINDING_DIR")
                .as_deref()
                .map(std::path::Path::new),
        )
    {
        return Err(key_failure(
            KeyError::new(
                "terminal_owner_pending",
                "个人密钥等待绑定，请先创建首个原生 Claude Code 槽，再轮换密钥。",
            )
            .with_status(409),
            None,
        ));
    }
    Ok(())
}

pub(super) fn check_limits(id: &str, body: &Value) -> Result<(), KeyError> {
    // Check wire names before normalization: the legacy `quota` field counts
    // requests, whereas the database column of the same name stores USD.
    if is_terminal_key_id(id)
        && [
            "quota_usd",
            "rate_limit_5h",
            "rate_limit_1d",
            "rate_limit_7d",
        ]
        .iter()
        .filter_map(|field| body.get(*field))
        .any(|amount| !amount.is_null() && to_number(Some(amount)) != 0.0)
    {
        return Err(KeyError::new(
            "terminal_money_limit_unsupported",
            "终端槽没有可靠的美元计价，不能设置金额上限。请使用请求次数、RPM 或并发限制。",
        )
        .with_status(400));
    }
    Ok(())
}

pub(super) fn admin(auth: &AuthContext) -> bool {
    match auth.kind {
        AuthKind::Master => true,
        AuthKind::Session => {
            auth.identity().role == PanelRole::Admin
                && auth
                    .user_id
                    .as_deref()
                    .is_some_and(|id| !js_trim(id).is_empty())
        }
        AuthKind::Integration | AuthKind::Managed => false,
    }
}

pub(super) fn local_admin(auth: &AuthContext, meta: &RequestMeta) -> bool {
    admin(auth) && crate::terminal_origin::key_admin_origin(meta)
}

fn require_admin(auth: &AuthContext) -> Result<(), Response> {
    if !admin(auth) {
        return Err(forbidden(
            "terminal_admin_required",
            "仅限管理员使用终端密钥",
        ));
    }
    Ok(())
}

pub(super) fn require_encryption(data: &PanelData) -> Result<(), Response> {
    if !data.store.secret().enabled() {
        return Err(key_failure(
            KeyError::new(
                "terminal_encryption_required",
                "请先配置 VM2API_DB_SECRET 以加密保存终端密钥",
            )
            .with_status(503),
            None,
        ));
    }
    Ok(())
}

pub(super) fn require_active(rec: &Value) -> Result<(), Response> {
    if rec["status"] != "active" {
        return Err(key_failure(
            KeyError::new(
                "terminal_key_inactive",
                "此终端密钥已停用，请在密钥页检查状态",
            )
            .with_status(409),
            None,
        ));
    }
    Ok(())
}

fn terminal_input(auth: &AuthContext, name: &str) -> Result<(Value, PoolBinding), KeyError> {
    let mut input = normalize_panel_api_key_input(
        &json!({
            "name": name,
            "max_concurrency": 1,
            "access_mode": "scoped",
            "platforms": [],
            "allowed_pool_ids": [],
        }),
        auth,
        true,
    );
    // This empty selection is intentional. A normal panel create requires at
    // least one platform or pool. Unbound terminal keys must grant neither.
    resources::normalize(&mut input, true, &Value::Null, &[], &[], true)?;
    let binding = resources::binding(&input)?;
    Ok((input, binding))
}

/// Called only after the HTTP handler verifies the transport peer is loopback.
/// An existing slot is a conflict, never an implicit request to reveal a token.
pub async fn issue_terminal_key(
    state: &PanelState,
    auth: &AuthContext,
    slot_id: &str,
    slot_name: &str,
) -> Result<(String, String), Response> {
    issue_terminal_key_inner(state, auth, slot_id, slot_name, None).await
}

// Match the owner recorded by the normal panel create flow. Master-owned
// credentials are deliberately invisible to a signed-in administrator.
fn import_owner(user: crate::store::PanelUserRecord) -> Option<AuthContext> {
    if !user.enabled || user.role != "admin" || js_trim(&user.id).is_empty() {
        return None;
    }
    Some(AuthContext {
        kind: AuthKind::Session,
        user: Some(user.username),
        role: Some(user.role),
        user_id: Some(user.id),
        ..AuthContext::master()
    })
}

/// Only for a pre-existing operator credential supplied locally at startup.
/// Neither the client nor any request field can choose a credential or slot ID.
pub async fn import_terminal_owner(state: &PanelState, token: &str) -> Result<(), Response> {
    if !crate::terminal_origin::linux_docker()
        || token.len() != 70
        || !token.strip_prefix("sk-vm-").is_some_and(|s| {
            s.bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
        })
    {
        return Err(crate::response::internal_error());
    }
    let owner = state
        .users
        .get_by_username(&state.config.admin.username)
        .await
        .map_err(|_| crate::response::internal_error())?
        .and_then(import_owner)
        .ok_or_else(crate::response::internal_error)?;
    issue_terminal_key_inner(state, &owner, "slot", "个人 API Key", Some(token))
        .await
        .map(|_| ())
}

async fn issue_terminal_key_inner(
    state: &PanelState,
    auth: &AuthContext,
    slot_id: &str,
    slot_name: &str,
    imported: Option<&str>,
) -> Result<(String, String), Response> {
    require_admin(auth)?;
    let id = checked_key_id(slot_id)?;
    let data = data_of(state).map_err(IntoResponse::into_response)?;
    require_encryption(data)?;
    let runtime = if crate::terminal_origin::linux_docker() {
        "Claude Code"
    } else {
        "本机终端"
    };
    let name = format!("{runtime} · {slot_id} {}", slot_name.trim());
    let (mut input, binding) = terminal_input(auth, &name).map_err(|e| key_failure(e, None))?;
    // Preserve extension transaction hooks, but never accept a caller-selected
    // token, key ID, owner or custom pool through the general key-create body.
    let mut body = input.clone();
    let prepared = prepare_key_write(state, data, auth, None, &mut body, false)
        .map_err(|e| key_failure(e, None))?;
    if body != input {
        return Err(forbidden(
            "terminal_scope_locked",
            "终端密钥的签发策略不能被改写",
        ));
    }
    if let Some(value) = imported {
        input["key"] = json!(value);
    }
    let (record, key) = create_record(state, &prepared, &input, Some(&binding), Some(id))
        .await
        .map_err(|e| match e.code.as_deref() {
            Some("key_exists") => key_failure(e, None),
            _ => crate::response::internal_error(),
        })?;
    data.key_list_cache.clear();
    Ok((record.id, key))
}

/// Only an explicit, loopback-verified copy request may call this helper.
pub async fn reveal_terminal_key(
    state: &PanelState,
    auth: &AuthContext,
    key_id: &str,
) -> Result<String, Response> {
    require_admin(auth)?;
    if terminal_slot_id(key_id).is_none() {
        return Err(not_found());
    }
    let data = data_of(state).map_err(IntoResponse::into_response)?;
    let rec = owned(data, auth, key_id)
        .await
        .map_err(|response| *response)?;
    reveal_plain(&rec, data)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn terminal_keys_keep_their_identity_and_allow_non_monetary_limits() {
        let id = "key_terminal_slot2";
        let denied = check_delete(id).unwrap_err();
        assert_eq!(denied.status, Some(409));
        assert_eq!(
            denied.code.as_deref(),
            Some("terminal_key_delete_forbidden")
        );
        assert!(check_delete("key_abbadd").is_ok());
        assert!(check_limits(id, &json!({
            "quota_requests": 40, "rpm": 5, "max_concurrency": 1, "status": "disabled",
            "quota_usd": 0, "rate_limit_5h": 0.0, "rate_limit_1d": "0", "rate_limit_7d": null
        })).is_ok());
        assert!(check_limits(id, &json!({"quota": 25})).is_ok());
        for field in [
            "quota_usd",
            "rate_limit_5h",
            "rate_limit_1d",
            "rate_limit_7d",
        ] {
            for value in [json!(0.01), json!("2.5"), json!(-1)] {
                let patch = json!({(field): value});
                let rejected = check_limits(id, &patch).unwrap_err();
                assert_eq!(rejected.status, Some(400));
                assert_eq!(
                    rejected.code.as_deref(),
                    Some("terminal_money_limit_unsupported")
                );
                assert!(check_limits("key_abbadd", &patch).is_ok());
            }
        }
    }

    #[test]
    fn ids_are_canonical_and_the_prefix_is_reserved() {
        for slot in ["slot", "slot1", "slot42", "slot9999"] {
            let id = terminal_key_id(slot).unwrap();
            assert!(is_terminal_key_id(&id));
            assert_eq!(terminal_slot_id(&id), Some(slot));
        }
        for invalid in [
            "",
            "Slot",
            "slot0",
            "slot01",
            "slot10000",
            "slot/2",
            "slot２",
            "slot2\n",
        ] {
            let id = format!("{PREFIX}{invalid}");
            assert!(is_terminal_key_id(&id));
            assert!(terminal_slot_id(&id).is_none());
            assert!(terminal_key_id(invalid).is_none());
        }
        assert!(!is_terminal_key_id("key_1234"));
        assert!(terminal_slot_id("key_1234").is_none());
    }

    #[test]
    fn terminal_policy_has_no_regular_platform_or_pool() {
        let (input, binding) = terminal_input(&AuthContext::master(), "test").unwrap();
        assert_eq!(input["access_mode"], "scoped");
        assert_eq!(input["platforms"], json!([]));
        assert_eq!(input["max_concurrency"], 1);
        assert_eq!(binding.pool_binding_mode, "strict_pool");
        assert!(binding.default_pool_id.is_none());
        assert!(binding.allowed_pool_ids.is_empty());
        assert!(input.get("key").is_none());

        let key = gateway_store::ApiKeyAuthRecord {
            id: "key_terminal_slot".into(),
            tier_policy: Some(input),
            ..Default::default()
        };
        assert!(key.valid_key_policy());
        assert!(key.has_resource_scope());
        let (_, scope) = key.resource_scheduler_scope(Vec::new(), Default::default());
        assert_eq!(
            scope.allowed_node_keys,
            [gateway_store::NO_ELIGIBLE_NODE_SENTINEL]
        );
    }

    #[tokio::test]
    async fn native_record_is_encrypted_masked_and_recoverable_only_while_active() {
        use crate::config::{Env, PanelConfig};
        use crate::services::NoSlots;
        use crate::state::PanelStateBuilder;
        use crate::store::{MemorySessions, MemorySettings, MemoryUsers};
        use std::sync::Arc;

        // This pool is lazy. The test exercises record construction without a DB connection.
        let pool = gateway_store::build_pg_pool("postgres://127.0.0.1/unused", 1).unwrap();
        let config = PanelConfig::from_env(Env::from_pairs([("VM2API_DB_SECRET", "test-only")]));
        let state = PanelStateBuilder::new(
            config,
            Arc::new(MemorySettings::new()),
            Arc::new(MemoryUsers::new()),
            Arc::new(MemorySessions::new()),
        )
        .build();
        assert_eq!(
            terminal_key_exists(&state, "slot01")
                .await
                .unwrap_err()
                .status(),
            StatusCode::BAD_REQUEST
        );
        assert!(terminal_key_exists(&state, "slot").await.is_err());
        let make_data = |secret| {
            let store = vm2_store::Store::new(
                vm2_store::pool::Db::from_pool(pool.clone()),
                vm2_store::time::ManualClock::new(1_760_000_000_000),
                vm2_store::config::CacheConfig::resolve(&Map::new()),
                vm2_store::secure::SecretBox::new(secret),
            );
            PanelData::new(store, Arc::new(NoSlots))
        };
        assert!(require_encryption(&make_data(None)).is_err());
        let data = make_data(Some("test-only".to_owned()));
        assert!(require_encryption(&data).is_ok());
        let (input, binding) = terminal_input(&AuthContext::master(), "test").unwrap();
        let (mut rec, token) = build_record(&state, &data, &input).unwrap();
        rec.id = terminal_key_id("slot").unwrap();
        resources::apply(&mut rec, &input, Some(&binding)).unwrap();
        assert!(
            rec.key_secret
                .as_deref()
                .is_some_and(vm2_store::secure::is_encrypted)
        );
        assert!(rec.key.starts_with(HASH_MARKER));
        assert!(token.starts_with(KEY_PREFIX));
        let mut row = rec_json(&rec);
        assert!(!row.to_string().contains(&token));
        let view = Value::Object(public_key_view(&row, false, &data));
        assert!(!view.to_string().contains(&token));
        assert!(reveal_plain(&row, &data).is_ok_and(|value| value == token));
        row["status"] = json!("disabled");
        assert!(reveal_plain(&row, &data).is_err());
    }

    #[test]
    fn terminal_pending_import_blocks_only_its_own_rotation() {
        let dir = std::env::temp_dir().join(crate::jscompat_local::random_uuid());
        std::fs::create_dir(&dir).unwrap();
        let id = "key_terminal_slot";
        assert!(rotation_allowed(id, None));
        assert!(rotation_allowed(id, Some(&dir)));
        let marker = dir.join("native.pending");
        std::fs::write(&marker, b"fixture").unwrap();
        assert!(!rotation_allowed(id, Some(&dir)));
        assert!(rotation_allowed("key_terminal_slot2", Some(&dir)));
        std::fs::remove_file(marker).unwrap();
        assert!(rotation_allowed(id, Some(&dir)));
        std::fs::remove_dir(dir).unwrap();
    }

    #[test]
    fn terminal_import_is_owned_by_the_configured_active_administrator() {
        let mut user = crate::store::PanelUserRecord {
            username: "operator".into(),
            id: "owner".into(),
            role: "admin".into(),
            enabled: true,
            ..Default::default()
        };
        let owner = import_owner(user.clone()).unwrap();
        let (row, _) = terminal_input(&owner, "existing").unwrap();
        assert_eq!(row["user_id"], "owner");
        assert!(panel_owns_key(&owner, &row));
        assert!(!panel_owns_key(&AuthContext::master(), &row));
        user.enabled = false;
        assert!(import_owner(user.clone()).is_none());
        user.enabled = true;
        user.role = "user".into();
        assert!(import_owner(user.clone()).is_none());
        user.role = "admin".into();
        user.id.clear();
        assert!(import_owner(user).is_none());
    }

    #[test]
    fn terminal_ownership_is_not_delegated() {
        let mut auth = AuthContext::master();
        let record = json!({"id":"key_terminal_slot2","user_id":"u1","key_mode":"standard"});
        assert!(!panel_owns_key(&auth, &record));
        assert!(!panel_owns_key(&AuthContext::integration(), &record));
        auth.kind = AuthKind::Session;
        auth.user_id = Some("u1".into());
        assert!(panel_owns_key(&auth, &record));
        auth.role = Some("user".into());
        assert!(!panel_owns_key(&auth, &record));
        auth.role = Some("admin".into());
        auth.user_id = Some("u2".into());
        assert!(!panel_owns_key(&auth, &record));
        auth.kind = AuthKind::Managed;
        assert!(!admin(&auth));
    }

    #[test]
    fn only_transport_peer_determines_loopback() {
        let mut meta = RequestMeta {
            method: "POST".into(),
            path: String::new(),
            search: String::new(),
            raw_url: String::new(),
            headers: crate::node_headers::NodeHeaders::from_pairs([(
                "x-forwarded-for",
                "127.0.0.1",
            )]),
            remote_addr: None,
            encrypted: false,
        };
        let auth = AuthContext::master();
        assert!(!local_admin(&auth, &meta));
        meta.remote_addr = Some("192.0.2.22".into());
        assert!(!local_admin(&auth, &meta));
        for peer in ["127.0.0.1", "::1"] {
            meta.remote_addr = Some(peer.into());
            assert!(local_admin(&auth, &meta));
            assert!(!local_admin(&AuthContext::integration(), &meta));
        }
    }
}
