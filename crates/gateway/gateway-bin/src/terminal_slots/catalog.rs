//! Publish only the selected terminal's models. Never query a different
//! guest or turn the VM catalog into an authorization grant.
use super::*;
use std::collections::HashSet;
use vm2_sched_helpers::dataplane::catalog::{DOTTED_IDS, canonical_worker_id};

fn policy_id(id: &str) -> &str {
    canonical_worker_id(id.strip_suffix("[1m]").unwrap_or(id))
}

fn disabled_ids(setting: Option<&Value>) -> HashSet<String> {
    let mut disabled = HashSet::new();
    if let Some(models) = setting.and_then(|s| s.get("models")?.as_object()) {
        for (id, value) in models {
            let canonical = policy_id(id);
            // The canonical spelling wins if both spellings are present.
            let enabled = models
                .get(canonical)
                .and_then(|v| v["enabled"].as_bool())
                .or_else(|| value["enabled"].as_bool());
            if enabled == Some(false) {
                disabled.insert(canonical.to_owned());
            }
        }
    }
    disabled
}

fn denied() -> Response {
    failure(
        StatusCode::FORBIDDEN,
        "model_disabled",
        "当前密钥或模型策略不允许此模型。",
    )
}

// Session preparation permits an omitted model. The controller's local
// description is authoritative for this default, including text-only slots.
pub(super) async fn default_model(worker: &Backend, slot: &str) -> Reply<&'static str> {
    let res = worker
        .send(
            Method::GET,
            &format!("/{slot}/v1/runtime"),
            "",
            None,
            Bytes::new(),
        )
        .await?;
    let row = checked_json(res).await?;
    if row["id"] != slot {
        return Err(unavailable());
    }
    match row["mode"].as_str() {
        Some("native" | "demo") => Ok("sonnet"),
        Some("deepseek") => Ok("deepseek-flash"),
        _ => Err(unavailable()),
    }
}

/// Before billing or launching a new process, apply the same model policy as
/// discovery. Only ambiguous aliases with a disabled family member need a
/// lookup of the slot's already initialized catalog. Never replay inference.
pub(super) async fn authorize(
    dp: &GatewayDataPlane,
    worker: &Backend,
    key: &ApiKeyAuthRecord,
    slot: &str,
    request: &str,
) -> Reply<()> {
    if !key.allows_model(request) {
        return Err(denied());
    }
    let lower = request.to_ascii_lowercase();
    let id = policy_id(&lower);
    if id == "deepseek-flash" {
        return Ok(());
    }
    let setting = dp
        .auth_store
        .read_setting_json("model_policy")
        .await
        .map_err(|_| unavailable())?;
    let disabled = disabled_ids(setting.as_ref());
    if disabled.contains(id) {
        return Err(denied());
    }
    if matches!(id, "sonnet" | "opus" | "haiku") && !alias_enabled(id, &disabled, &[]) {
        let res = worker
            .send(
                Method::GET,
                &format!("/{slot}/v1/models"),
                "",
                None,
                Bytes::new(),
            )
            .await?;
        let list = checked_json(res).await?;
        let entries = list["data"].as_array().ok_or_else(unavailable)?;
        if !alias_enabled(id, &disabled, entries) {
            return Err(denied());
        }
    }
    Ok(())
}

fn alias_enabled(id: &str, disabled: &HashSet<String>, rows: &[Value]) -> bool {
    let prefix = format!("claude-{id}-");
    if !disabled.iter().any(|m| m.starts_with(&prefix)) {
        return true;
    }
    rows.iter()
        .find(|r| r["id"] == id && r["owned_by"] == "anthropic")
        .and_then(|r| r["resolved_model"].as_str())
        .is_some_and(|target| target.starts_with(&prefix) && !disabled.contains(policy_id(target)))
}

fn list(rows: Vec<Value>) -> Value {
    json!({
        "object":"list",
        "first_id":rows.first().map(|m| &m["id"]),
        "last_id":rows.last().map(|m| &m["id"]),
        "has_more":false,
        "data":rows,
    })
}

/// The panel needs a model allowlist, never the key's token or encrypted value.
pub(super) async fn for_panel(state: &PanelState, key_id: &str, raw: &Value) -> Reply<Value> {
    let rows = raw
        .get("data")
        .and_then(Value::as_array)
        .ok_or_else(unavailable)?;
    let data = state.data.as_ref().ok_or_else(unavailable)?;
    let client = data.store.db().hot().await.map_err(|_| unavailable())?;
    let found = client
        .query_opt(
            "SELECT allowed_models, (SELECT value FROM settings WHERE key = 'model_policy')
             FROM api_keys WHERE id = $1 AND status = 'active' AND deleted_at IS NULL",
            &[&key_id],
        )
        .await
        .map_err(|_| unavailable())?;
    let Some(row) = found else {
        return Ok(list(vec![]));
    };
    let raw: String = row.try_get(0).map_err(|_| unavailable())?;
    let policy: Option<String> = row.try_get(1).map_err(|_| unavailable())?;
    let key = panel_scope(key_id, &raw)?;
    let setting = policy
        .map(|s| serde_json::from_str(&s))
        .transpose()
        .map_err(|_| unavailable())?;
    Ok(list(select(rows, &key, setting, None)))
}

fn panel_scope(id: &str, allowed: &str) -> Reply<ApiKeyAuthRecord> {
    let models: Vec<String> = serde_json::from_str(allowed).map_err(|_| unavailable())?;
    Ok(ApiKeyAuthRecord {
        id: id.into(),
        allowed_models: models.iter().map(|s| s.trim().into()).collect(),
        ..Default::default()
    })
}

pub(super) async fn response(
    dp: &GatewayDataPlane,
    raw: Value,
    key: &ApiKeyAuthRecord,
    detail: Option<&str>,
) -> Response {
    let Some(rows) = raw.get("data").and_then(Value::as_array) else {
        return unavailable();
    };
    let Ok(setting) = dp.auth_store.read_setting_json("model_policy").await else {
        return unavailable();
    };
    let visible = select(rows, key, setting, detail);
    let reply = if detail.is_some() {
        let Some(item) = visible.into_iter().next() else {
            return failure(
                StatusCode::NOT_FOUND,
                "model_not_found",
                "此槽未提供该模型。",
            );
        };
        item
    } else {
        list(visible)
    };
    ([(header::CACHE_CONTROL, "no-store")], Json(reply)).into_response()
}

/// Only vm2api's explicitly equivalent version spellings can share discovery
/// evidence. The caller must still be allowed to send the exact published ID.
fn public_id<'a>(id: &'a str, key: &ApiKeyAuthRecord, detail: Option<&'a str>) -> Option<&'a str> {
    let canonical = canonical_worker_id(id);
    if let Some(requested) = detail {
        return (canonical_worker_id(requested) == canonical && key.allows_model(requested))
            .then_some(requested);
    }
    if key.allows_model(canonical) {
        return Some(canonical);
    }
    DOTTED_IDS.iter().find_map(|&(name, legacy)| {
        (name == canonical && key.allows_model(legacy)).then_some(legacy)
    })
}

fn select(
    rows: &[Value],
    key: &ApiKeyAuthRecord,
    setting: Option<Value>,
    detail: Option<&str>,
) -> Vec<Value> {
    let disabled = disabled_ids(setting.as_ref());
    let mut visible = Vec::new();
    let mut seen = HashSet::new();
    let advertised = |id: &str| {
        rows.iter().any(|row| {
            row["owned_by"] == "anthropic"
                && row["id"]
                    .as_str()
                    .is_some_and(|actual| canonical_worker_id(actual) == canonical_worker_id(id))
        })
    };
    // The policy supplies metadata, not evidence of account access. Do not
    // advertise historical models that this CLI did not actually offer.
    for mut item in crate::p2_routes::claude_policy_models(setting) {
        let Some(id) = item["id"]
            .as_str()
            .and_then(|id| public_id(id, key, detail))
        else {
            continue;
        };
        if id.starts_with("claude-")
            && !disabled.contains(policy_id(id))
            && advertised(id)
            && seen.insert(id.to_owned())
        {
            item["id"] = Value::String(id.to_owned());
            visible.push(item);
        }
    }
    // A newer CLI may know a model before the local policy does. Retain
    // legacy alias lookup for existing clients and alias-only key scopes.
    for item in rows {
        let Some(id) = item["id"]
            .as_str()
            .and_then(|id| public_id(id, key, detail))
        else {
            continue;
        };
        if disabled.contains(policy_id(id)) || seen.contains(id) {
            continue;
        }
        let native = item["owned_by"] == "anthropic";
        let alias = matches!(id, "sonnet" | "opus" | "haiku");
        if native {
            if !alias
                && !(id.starts_with("claude-")
                    && id.len() <= 103
                    && id
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_')))
            {
                continue;
            }
            if alias && !alias_enabled(id, &disabled, rows) {
                continue;
            }
            if alias
                && let Some(target) = item["resolved_model"].as_str()
                && (disabled.contains(policy_id(target))
                    || (detail.is_none()
                        && public_id(target, key, None).is_some()
                        && advertised(target)))
            {
                continue;
            }
        } else if id != "deepseek-flash" || item["owned_by"] != "deepseek" {
            continue;
        }
        seen.insert(id.to_owned());
        // Keep initialize-only fields (account, commands, tools, paths)
        // private even with a mismatched or older worker.
        visible.push(json!({
            "id": id, "type": "model", "object": "model", "owned_by": item["owned_by"],
            "display_name": item["display_name"].as_str().unwrap_or(id),
        }));
    }
    visible
}

#[cfg(test)]
mod tests {
    use super::*;

    fn key(allowed: &[&str]) -> ApiKeyAuthRecord {
        ApiKeyAuthRecord {
            id: "key_terminal_slot7".into(),
            allowed_models: allowed.iter().copied().map(Into::into).collect(),
            ..Default::default()
        }
    }

    fn rows() -> Vec<Value> {
        vec![
            json!({"id":"claude-opus-5-6","owned_by":"anthropic","account":"private"}),
            json!({"id":"claude-sonnet-5-6","owned_by":"anthropic"}),
            json!({"id":"claude-sonnet-5-6","owned_by":"anthropic"}),
            json!({"id":"opus","owned_by":"anthropic","resolved_model":"claude-opus-5-6"}),
            json!({"id":"sonnet","owned_by":"anthropic","resolved_model":"claude-sonnet-5-6"}),
        ]
    }

    #[test]
    fn enriches_only_advertised_ids_in_policy_order() {
        let models = select(&rows(), &key(&[]), None, None);
        assert_eq!(models.len(), 2);
        assert_eq!(models[0]["id"], "claude-sonnet-5-6");
        assert_eq!(models[1]["id"], "claude-opus-5-6");
        assert_eq!(models[1]["capabilities"]["image_input"]["supported"], true);
        assert!(models[1].get("account").is_none());
        assert_eq!(
            select(&rows(), &key(&[]), None, Some("claude-opus-5-6")),
            &models[1..]
        );
        assert!(select(&rows(), &key(&[]), None, Some("claude-opus-5")).is_empty());
    }

    #[test]
    fn dotted_versions_share_model_evidence_never_key_authorization() {
        for (canonical, legacy) in DOTTED_IDS {
            for discovered in [canonical, legacy] {
                let rows = [json!({"id":discovered, "owned_by":"anthropic", "account":"private"})];
                for (allowed, denied) in [(canonical, legacy), (legacy, canonical)] {
                    let k = key(&[allowed]);
                    let listing = select(&rows, &k, None, None);
                    assert_eq!(listing.len(), 1);
                    assert_eq!(listing[0]["id"], allowed);
                    assert!(listing[0].get("account").is_none());
                    assert_eq!(select(&rows, &k, None, Some(allowed)), listing);
                    assert!(select(&rows, &k, None, Some(denied)).is_empty());
                    assert!(select(&rows, &k, None, Some("opus")).is_empty());
                }
                assert!(select(&rows, &key(&["haiku"]), None, None).is_empty());
            }
        }
    }

    #[test]
    fn dotted_aliases_are_deduplicated_enriched_and_cannot_restore_disabled_models() {
        let legacy = "claude-opus-5.6";
        let canonical = "claude-opus-5-6";
        let mut rows = vec![
            json!({"id": legacy, "owned_by":"anthropic"}),
            json!({"id":"opus", "owned_by":"anthropic", "resolved_model":legacy}),
        ];
        let listing = select(&rows, &key(&[]), None, None);
        assert_eq!(listing.len(), 1);
        assert_eq!(listing[0]["id"], canonical);
        assert_eq!(listing[0]["capabilities"]["image_input"]["supported"], true);
        rows.push(json!({"id":canonical,"owned_by":"anthropic"}));
        assert_eq!(select(&rows, &key(&[]), None, None), listing);
        assert_eq!(select(&rows, &key(&["opus"]), None, None)[0]["id"], "opus");
        for disabled in [canonical, legacy] {
            let setting = json!({"models":{(disabled):{"enabled":false}}});
            for detail in [None, Some(legacy), Some(canonical), Some("opus")] {
                assert!(select(&rows, &key(&[]), Some(setting.clone()), detail).is_empty());
            }
        }
        for row in [
            json!({"id":legacy,"owned_by":"other"}),
            json!({"id":"claude-opus-5.60","owned_by":"anthropic"}),
            json!({"id":"opus","owned_by":"anthropic","resolved_model":legacy}),
        ] {
            assert!(select(&[row], &key(&[canonical]), None, None).is_empty());
        }
    }

    #[test]
    fn key_filter_applies_to_details_aliases_and_fallbacks() {
        let restricted = key(&["sonnet"]);
        let aliases = select(&rows(), &restricted, None, None);
        assert_eq!(aliases.len(), 1);
        assert_eq!(aliases[0]["id"], "sonnet");
        assert!(aliases[0].get("resolved_model").is_none());
        assert!(select(&rows(), &restricted, None, Some("claude-sonnet-5-6")).is_empty());
        assert!(select(&rows(), &restricted, None, Some("opus")).is_empty());
        assert_eq!(
            select(&rows(), &key(&["claude-opus-*"]), None, None).len(),
            1
        );
        assert_eq!(
            select(&rows(), &key(&[]), None, Some("opus"))[0]["id"],
            "opus"
        );
        let setting = json!({"models":{"claude-opus-5-6":{"enabled":false}}});
        assert_eq!(
            select(&rows(), &key(&[]), Some(setting.clone()), None).len(),
            1
        );
        assert!(select(&rows(), &key(&[]), Some(setting), Some("opus")).is_empty());
    }

    #[test]
    fn panel_and_api_share_key_scope_and_reject_invalid_settings() {
        let panel = panel_scope("key_terminal_slot7", r#"["sonnet"]"#).unwrap();
        let expected = select(&rows(), &key(&["sonnet"]), None, None);
        assert_eq!(select(&rows(), &panel, None, None), expected);
        assert_eq!(list(expected)["first_id"], "sonnet");
        assert!(panel_scope("key_terminal_slot7", "bad").is_err());
        let empty = list(select(&rows(), &key(&["haiku"]), None, None));
        assert_eq!(empty["data"], json!([]));
        assert!(empty["first_id"].is_null() && empty["last_id"].is_null());
    }

    #[test]
    fn a_disabled_legacy_model_cannot_resurface_as_an_alias_or_context_variant() {
        let setting = json!({"models":{"claude-opus-5.6":{"enabled":false}}});
        let disabled = disabled_ids(Some(&setting));
        assert!(disabled.contains(policy_id("claude-opus-5-6[1m]")));
        assert!(!alias_enabled("opus", &disabled, &rows()));
        assert!(alias_enabled("sonnet", &disabled, &rows()));
        assert!(!alias_enabled("opus", &disabled, &[]));
        for name in ["opus", "claude-opus-5-6"] {
            assert!(select(&rows(), &key(&[]), Some(setting.clone()), Some(name)).is_empty());
        }
        assert_eq!(select(&rows(), &key(&[]), Some(setting), None).len(), 1);
    }

    #[test]
    fn old_guests_deepseek_and_future_models_do_not_gain_unrelated_catalogs() {
        for (id, vendor) in [
            ("sonnet", "anthropic"),
            ("deepseek-flash", "deepseek"),
            ("claude-opus-99-9", "anthropic"),
        ] {
            let row = json!({"id":id,"owned_by":vendor,"private":"never"});
            let models = select(&[row], &key(&[]), None, None);
            assert_eq!(models.len(), 1);
            assert_eq!(models[0]["id"], id);
            assert!(models[0].get("private").is_none());
        }
    }
}
