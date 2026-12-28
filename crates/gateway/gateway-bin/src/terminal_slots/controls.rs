//! Validate subscription probes, privacy preferences and management notes.
//! Never forward arbitrary CLI fields or diagnostics to the browser.
use super::{Reply, failure, invalid, unavailable, wrapped};
use axum::response::Response;
use http::StatusCode;
use serde::{Deserialize, Serialize};
use serde_json::Value;

const MAX_SAFE_INTEGER: u64 = (1 << 53) - 1;
pub(super) const MAX_REPLY: usize = 4096;

/// Use the same control list for routing, request checks and reply filtering.
pub(super) fn handles(action: &str) -> bool {
    matches!(
        action,
        "telemetry" | "quota" | "subscription" | "management" | "dispatch"
    )
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Dispatch {
    revision: u64,
    enabled: bool,
}

fn dispatch(bytes: &[u8]) -> Option<Dispatch> {
    let record: Dispatch = object(bytes)?;
    (1..=MAX_SAFE_INTEGER)
        .contains(&record.revision)
        .then_some(record)
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Policy {
    revision: u64,
    disable_nonessential_traffic: bool,
    disable_telemetry: bool,
    disable_error_reporting: bool,
    disable_feedback_survey: bool,
    disable_feedback_command: bool,
}

pub(super) fn object<T: serde::de::DeserializeOwned>(bytes: &[u8]) -> Option<T> {
    if bytes.iter().find(|c| !c.is_ascii_whitespace()) != Some(&b'{') {
        return None;
    }
    serde_json::from_slice(bytes).ok()
}

fn policy(bytes: &[u8]) -> Option<Policy> {
    let v: Policy = object(bytes)?;
    (v.revision <= MAX_SAFE_INTEGER).then_some(v)
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Management {
    revision: u64,
    // Clearing one field requires an explicit null, never an omitted value.
    #[serde(deserialize_with = "Option::deserialize")]
    supplier: Option<String>,
    #[serde(deserialize_with = "Option::deserialize")]
    subscription_expires_at: Option<String>,
}

fn management(bytes: &[u8]) -> Option<Management> {
    let record: Management = object(bytes)?;
    if record.revision > MAX_SAFE_INTEGER {
        return None;
    }
    if let Some(label) = record.supplier.as_deref()
        && (label.is_empty() || label.trim() != label || !super::printable_search(label))
    {
        return None;
    }
    if let Some(date) = record.subscription_expires_at.as_deref() {
        if date.len() != 10 || !date.starts_with("20") || !date.is_ascii() {
            return None;
        }
        let ms = vm2_slot::lifecycle::parse_iso_ms(date)?;
        if !vm2_slot::util::iso_from_ms(ms).starts_with(date) {
            return None;
        }
    }
    Some(record)
}

// Older tabs sent {} on mount. Never turn a passive view from one of
// those tabs into a new CLI process that contacts the subscription service.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct QuotaRefresh {
    refresh: bool,
}

// Decode directly into a closed struct so even duplicate nullable fields
// fail. Require string scalars, never externally tagged enum objects.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Subscription {
    status: String,
    subscription_type: Option<String>,
    rate_limit_tier: Option<String>,
    seat_tier: Option<String>,
}

impl Subscription {
    fn valid(&self) -> bool {
        matches!(
            (
                self.status.as_str(),
                self.subscription_type.as_deref(),
                self.rate_limit_tier.as_deref(),
                self.seat_tier.as_deref(),
            ),
            ("ok", Some("free" | "pro" | "enterprise"), None, None)
                | (
                    "ok",
                    Some("max"),
                    None | Some("default_claude_max_5x" | "default_claude_max_20x"),
                    None,
                )
                | (
                    "ok",
                    Some("team"),
                    None,
                    None | Some("standard" | "premium")
                )
                | (
                    "unknown" | "signed_out" | "busy" | "unavailable" | "unsupported",
                    None,
                    None,
                    None,
                )
        )
    }
}

pub(super) fn check_body(action: &str, bytes: &[u8]) -> Reply<()> {
    let valid = match action {
        "dispatch" => dispatch(bytes).is_some(),
        "telemetry" => policy(bytes).is_some(),
        "management" => management(bytes).is_some(),
        "quota" => object::<QuotaRefresh>(bytes).is_some_and(|v| v.refresh),
        _ => false,
    };
    valid.then_some(()).ok_or_else(invalid)
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Window {
    used_percentage: f64,
    resets_at: Option<u64>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Quota {
    status: String,
    checked_at_ms: Option<u64>,
    stale: bool,
    five_hour: Option<Window>,
    seven_day: Option<Window>,
    seven_day_sonnet: Option<Window>,
    seven_day_opus: Option<Window>,
}

impl Quota {
    fn valid(&self) -> bool {
        let mut any = false;
        for w in [
            &self.five_hour,
            &self.seven_day,
            &self.seven_day_sonnet,
            &self.seven_day_opus,
        ]
        .into_iter()
        .flatten()
        {
            if !(0.0..=100.0).contains(&w.used_percentage)
                || w.resets_at
                    .is_some_and(|t| !(1..10_000_000_000).contains(&t))
            {
                return false;
            }
            any = true;
        }
        if self
            .checked_at_ms
            .is_some_and(|t| !(1..=MAX_SAFE_INTEGER).contains(&t))
            || any != self.checked_at_ms.is_some()
        {
            return false;
        }
        match self.status.as_str() {
            "ok" => any,
            "empty" | "signed_out" | "unsupported" => !any,
            "busy" | "unavailable" | "timeout" | "limited" => !any || self.stale,
            _ => false,
        }
    }
}

/// Internal projection only. Never expose the plan or an unchecked value
/// from the controller as a public key or panel response.
pub(super) fn capacity(buf: &[u8]) -> Option<(u32, Value)> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Snapshot {
        plan: Subscription,
        quota: Quota,
        max_turns: u32,
    }
    if buf.len() > MAX_REPLY {
        return None;
    }
    let data: Snapshot = object(buf)?;
    if !data.plan.valid() || !data.quota.valid() || !(1..=12).contains(&data.max_turns) {
        return None;
    }
    let limit = if data.plan.status == "ok" {
        data.max_turns
    } else {
        data.max_turns.min(4)
    };
    Some((limit, serde_json::to_value(data.quota).ok()?))
}

pub(super) fn sanitized(action: &str, buf: &[u8]) -> Option<Value> {
    if buf.len() > MAX_REPLY {
        return None;
    }
    match action {
        "dispatch" => serde_json::to_value(dispatch(buf)?).ok(),
        "telemetry" => serde_json::to_value(policy(buf)?).ok(),
        "management" => serde_json::to_value(management(buf)?).ok(),
        "subscription" => {
            let plan: Subscription = object(buf)?;
            if !plan.valid() {
                return None;
            }
            serde_json::to_value(plan).ok()
        }
        "quota" => {
            let q: Quota = object(buf)?;
            if !q.valid() {
                return None;
            }
            serde_json::to_value(q).ok()
        }
        _ => None,
    }
}

pub(super) async fn reply(action: &str, mut res: reqwest::Response) -> Reply<Response> {
    let status = res.status();
    if status != StatusCode::OK {
        let message = match status {
            StatusCode::BAD_REQUEST => "槽位操作参数无效，请刷新后重试。",
            StatusCode::NOT_FOUND => "该槽不支持此操作，请核对运行模式和镜像版本。",
            StatusCode::CONFLICT => "槽位有进行中的操作或设置已变更，请刷新后再试。",
            StatusCode::TOO_MANY_REQUESTS => "操作过于频繁，请稍后重试。",
            _ => "槽位控制操作失败，请检查登录、连接和槽位状态。",
        };
        let code = if status.is_client_error() || status.is_server_error() {
            status
        } else {
            StatusCode::BAD_GATEWAY
        };
        return Err(failure(code, "terminal_control_error", message));
    }
    let mut bytes = Vec::new();
    while let Some(chunk) = res.chunk().await.map_err(|_| unavailable())? {
        if chunk.len() > MAX_REPLY - bytes.len() {
            return Err(unavailable());
        }
        bytes.extend_from_slice(&chunk);
    }
    let v = sanitized(action, &bytes).ok_or_else(unavailable)?;
    Ok(wrapped(status, v))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::terminal_slots::{
        accounting_or_cleanup, aux_path, includes_queue, inference_path, panel_action,
    };
    use http::Method;
    use serde_json::json;

    #[test]
    fn admin_only_telemetry_and_quota_are_not_key_routes() {
        for action in ["telemetry", "quota", "dispatch"] {
            let path = format!("/v1/{action}");
            for method in [Method::GET, Method::POST, Method::DELETE] {
                assert_eq!(panel_action(&method, action), method != Method::DELETE);
                assert!(!aux_path(&method, &path));
                assert!(!panel_action(&method, &format!("{action}/")));
                assert!(!panel_action(&method, &format!("v1/{action}")));
            }
        }
    }

    #[test]
    fn dispatch_is_revision_bound_and_cannot_relay_diagnostics() {
        assert!(handles("dispatch"));
        for enabled in [true, false] {
            let packet = json!({"revision":42, "enabled": enabled});
            let wire = packet.to_string();
            assert!(check_body("dispatch", wire.as_bytes()).is_ok());
            assert_eq!(sanitized("dispatch", wire.as_bytes()), Some(packet));
        }
        for wire in [
            r#"{"revision":0,"enabled":true}"#,
            r#"{"revision":2,"enabled":0}"#,
            r#"{"revision":2,"enabled":false,"enabled":true}"#,
            r#"{"revision":2,"enabled":false,"token":"unset"}"#,
            r#"{"revision":9007199254740992,"enabled":true}"#,
            r#"[1,false]"#,
            r#"{"enabled":true}"#,
        ] {
            assert!(check_body("dispatch", wire.as_bytes()).is_err());
            assert!(sanitized("dispatch", wire.as_bytes()).is_none());
        }
    }

    #[test]
    fn subscription_is_read_only_and_never_an_api_key_or_queue_route() {
        let path = "/v1/subscription";
        assert!(handles("subscription"));
        for method in [
            Method::GET,
            Method::HEAD,
            Method::POST,
            Method::PUT,
            Method::PATCH,
            Method::DELETE,
        ] {
            assert_eq!(panel_action(&method, "subscription"), method == Method::GET);
            assert!(!panel_action(&method, "v1/subscription"));
            assert!(!panel_action(&method, "subscription/"));
            assert!(!aux_path(&method, path));
            assert!(!inference_path(&method, path));
        }
        assert!(!includes_queue(path));
        assert!(!accounting_or_cleanup(path));
        assert!(check_body("subscription", br#"{"refresh":true}"#).is_err());
    }

    #[test]
    fn subscription_accepts_only_the_tiers_for_the_reported_plan() {
        let accepts = |v: &Value| sanitized("subscription", v.to_string().as_bytes()).is_some();
        for plan in ["free", "pro", "max", "team", "enterprise"] {
            let mut data = json!({"status":"ok","subscription_type":plan});
            assert!(accepts(&data));
            for rate in ["default_claude_max_5x", "default_claude_max_20x"] {
                data["rate_limit_tier"] = json!(rate);
                assert_eq!(accepts(&data), plan == "max");
                data["seat_tier"] = json!("standard");
                assert!(!accepts(&data));
                data["seat_tier"] = Value::Null;
            }
            data["rate_limit_tier"] = Value::Null;
            for seat in ["standard", "premium"] {
                data["seat_tier"] = json!(seat);
                assert_eq!(accepts(&data), plan == "team");
            }
        }
        for status in [
            "unknown",
            "signed_out",
            "busy",
            "unavailable",
            "unsupported",
        ] {
            let mut data = json!({"status":status});
            assert!(accepts(&data));
            for (field, value) in [
                ("subscription_type", "pro"),
                ("seat_tier", "premium"),
                ("rate_limit_tier", "default_claude_max_5x"),
            ] {
                data[field] = json!(value);
                assert!(!accepts(&data));
                data[field] = Value::Null;
                assert!(accepts(&data));
            }
        }
    }

    #[test]
    fn subscription_rejects_duplicate_unexpected_oversized_or_malformed_fields() {
        for body in [
            "",
            "[]",
            "{}",
            r#"["unknown",null,null,null]"#,
            r#"{"status":"unknown"}{}"#,
            r#"{"status":{"unknown":null}}"#,
            r#"{"status":"ok"}"#,
            r#"{"status":"ok","subscription_type":null}"#,
            r#"{"status":"ok","subscription_type":"MAX"}"#,
            r#"{"status":"ok","subscription_type":"max","rate_limit_tier":"max"}"#,
            r#"{"status":"ok","subscription_type":"team","seat_tier":false}"#,
            r#"{"status":"ok","subscription_type":"team","seat_tier":"enterprise"}"#,
            r#"{"status":"timeout"}"#,
            r#"{"status":"unknown","email":null}"#,
            r#"{"status":"unknown","status":"unknown"}"#,
            r#"{"status":"unknown","subscription_type":null,"subscription_type":null}"#,
            r#"{"status":"unknown","seat_tier":null,"seat_\u0074ier":null}"#,
            r#"{"status":"unknown","rate_limit_tier":null,"rate_limit_tier":null}"#,
        ] {
            assert!(sanitized("subscription", body.as_bytes()).is_none());
        }
        let oversized = format!(r#"{{"status":"unknown"}}{}"#, " ".repeat(MAX_REPLY));
        assert!(sanitized("subscription", oversized.as_bytes()).is_none());
        assert!(sanitized("subscription", b"{\"status\":\"\xff\"}").is_none());
    }

    #[tokio::test]
    async fn subscription_preserves_legacy_404_without_reflecting_worker_errors() {
        let response = |status: u16, body: Vec<u8>| {
            reqwest::Response::from(
                http::Response::builder()
                    .status(status)
                    .header("X-Request-ID", "fixture-private")
                    .body(body)
                    .unwrap(),
            )
        };
        for (status, body, expected) in [
            (404, b"fixture-private".to_vec(), StatusCode::NOT_FOUND),
            (302, b"fixture-private".to_vec(), StatusCode::BAD_GATEWAY),
            (200, vec![b' '; MAX_REPLY + 1], StatusCode::BAD_GATEWAY),
            (
                200,
                br#"{"status":"unknown","email":"fixture-private"}"#.to_vec(),
                StatusCode::BAD_GATEWAY,
            ),
        ] {
            let error = reply("subscription", response(status, body))
                .await
                .unwrap_err();
            assert_eq!(error.status(), expected);
            assert_eq!(error.headers()[http::header::CACHE_CONTROL], "no-store");
            assert!(!error.headers().contains_key("X-Request-ID"));
            let bytes = axum::body::to_bytes(error.into_body(), MAX_REPLY)
                .await
                .unwrap();
            assert!(!String::from_utf8_lossy(&bytes).contains("fixture-private"));
        }
        let body = br#"{"status":"ok","subscription_type":"max"}"#.to_vec();
        let result = reply("subscription", response(200, body)).await.unwrap();
        assert_eq!(result.headers()[http::header::CACHE_CONTROL], "no-store");
        assert!(!result.headers().contains_key("X-Request-ID"));
        let bytes = axum::body::to_bytes(result.into_body(), MAX_REPLY)
            .await
            .unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&bytes).unwrap(),
            json!({"ok":true,"data":{"status":"ok","subscription_type":"max",
                "rate_limit_tier":null,"seat_tier":null}})
        );
    }

    #[test]
    fn notes_are_admin_only_and_validate_both_nullable_fields() {
        assert!(panel_action(&Method::POST, "management"));
        assert!(!panel_action(&Method::GET, "management"));
        assert!(!aux_path(&Method::POST, "/v1/management"));
        let mut data = json!({"revision": 0, "supplier": null, "subscription_expires_at": null});
        let valid = |v: &Value| management(v.to_string().as_bytes()).is_some();
        assert!(valid(&data));
        assert!(!valid(&json!({"revision":0, "supplier":null})));
        assert!(!valid(
            &json!({"revision":0, "subscription_expires_at":null})
        ));
        assert!(!valid(&json!([0, null, null])));
        assert!(
            management(
                br#"{"revision":0,"revision":1,"supplier":null,"subscription_expires_at":null}"#
            )
            .is_none()
        );
        data["supplier"] = json!("原生槽");
        for day in ["2000-01-01", "2028-02-29", "2099-12-31"] {
            data["subscription_expires_at"] = json!(day);
            assert!(valid(&data));
        }
        for day in [
            "",
            "1999-12-31",
            "2026-02-29",
            "2028-04-31",
            "2100-01-01",
            "2026-12-27Z",
        ] {
            data["subscription_expires_at"] = json!(day);
            assert!(!valid(&data));
        }
        data["subscription_expires_at"] = Value::Null;
        for label in [
            json!(""),
            json!(" a"),
            json!("a\u{200b}b"),
            json!("a\nb"),
            json!("x".repeat(65)),
            json!(2),
        ] {
            data["supplier"] = label;
            assert!(!valid(&data));
        }
    }

    #[test]
    fn settings_are_a_strict_versioned_object() {
        let good = br#"{"revision":1,"disable_nonessential_traffic":true,"disable_telemetry":false,"disable_error_reporting":true,"disable_feedback_survey":true,"disable_feedback_command":false}"#;
        assert!(check_body("telemetry", good).is_ok());
        assert!(sanitized("telemetry", good).is_some());
        let mut value = serde_json::from_slice::<Value>(good).unwrap();
        let dup = format!(r#"{{"revision":1,{}"#, &value.to_string()[1..]);
        assert!(check_body("telemetry", dup.as_bytes()).is_err());
        for bad in [
            json!(-1),
            json!(true),
            json!("1"),
            json!(MAX_SAFE_INTEGER + 1),
        ] {
            value["revision"] = bad;
            assert!(check_body("telemetry", value.to_string().as_bytes()).is_err());
        }
        for bad in [
            b"{}".as_slice(),
            b"[]",
            b"[1,true,true,true,true,true]",
            b"null",
        ] {
            assert!(check_body("telemetry", bad).is_err());
        }
        assert!(check_body("quota", br#"{"refresh":true}"#).is_ok());
        for bad in [
            b"{}".as_slice(),
            b"[]",
            b"[true]",
            br#"{"refresh":false}"#,
            br#"{"refresh":true,"scheduled":true}"#,
            br#"{"refresh":true,"if_since":1,"if_proxy_id":null}"#,
            br#"{"refresh":1}"#,
            br#"{"refresh":"true"}"#,
            br#"{"refresh":true,"refresh":true}"#,
            br#"{"refresh":true,"prompt":"x"}"#,
        ] {
            assert!(check_body("quota", bad).is_err());
        }
    }

    #[test]
    fn bounded_quota_schema_never_returns_unexpected_cli_fields() {
        let mut data = json!({"status":"ok","checked_at_ms":10,"stale":false,
            "five_hour":{"used_percentage":0.2,"resets_at":null}});
        let encode = |v: &Value| sanitized("quota", v.to_string().as_bytes());
        assert!(encode(&data).is_some());
        data["status"] = json!("signed_out");
        assert!(encode(&data).is_none());
        data["status"] = json!("unavailable");
        assert!(encode(&data).is_none());
        data["stale"] = json!(true);
        assert!(encode(&data).is_some());
        data["five_hour"]["used_percentage"] = json!(101);
        assert!(encode(&data).is_none());
        data["five_hour"]["used_percentage"] = json!(0);
        data["five_hour"]["email"] = json!("unrelated");
        assert!(encode(&data).is_none());
        data["five_hour"] = Value::Null;
        data["checked_at_ms"] = Value::Null;
        assert!(encode(&data).is_some());
        data["debug"] = json!("not for the panel");
        assert!(encode(&data).is_none());
    }
}
