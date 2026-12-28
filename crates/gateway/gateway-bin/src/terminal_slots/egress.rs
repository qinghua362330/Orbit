//! Compare a private controller snapshot with the current pool record. This
//! read never schedules work. A separate admin recovery asks the existing
//! monitor to recheck the current generation without changing its binding.
use super::{
    BINDING_TIMEOUT, PanelState, ProxyBinding, Response, Worker, controls, proxy_guard::ProxyGuard,
    resolve_proxy, valid_proxy_id, wrapped,
};
use bytes::Bytes;
use http::{Method, StatusCode};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::net::IpAddr;
use vm2_slot::naming::is_local_egress_id;

// Never serialize or log the worker response. An absent field differs from an
// explicit null. Even a legacy 404 cannot establish that a slot is unbound.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Saved {
    #[serde(deserialize_with = "Option::deserialize")]
    proxy_id: Option<String>,
    #[serde(deserialize_with = "Option::deserialize")]
    proxy_url: Option<String>,
    proxy_expect: String,
}

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "lowercase")]
enum Binding {
    Current,
    Changed,
    Unavailable,
    Local,
    Unbound,
}

fn response(binding: Binding, result: Option<bool>) -> Response {
    let check = match result {
        Some(true) => "passed",
        Some(false) => "blocked",
        None => "pending",
    };
    wrapped(StatusCode::OK, json!({"binding":binding, "check":check}))
}

fn valid_proxy(url: &str, hint: &str) -> bool {
    url.len() <= 2040
        && url.bytes().all(|c| (0x21..=0x7e).contains(&c))
        && url.split_once("://").is_some_and(|(scheme, rest)| {
            matches!(scheme, "http" | "socks5h" | "socks5")
                && !rest.contains(['/', '?', '#', '\\'])
                && rest
                    .rsplit_once(':')
                    .is_some_and(|(_, port)| port.parse::<u16>().is_ok_and(|n| n > 0))
        })
        && url::Url::parse(url).is_ok_and(|url| url.has_host())
        && (hint.is_empty() || hint.parse::<IpAddr>().is_ok())
}

async fn snapshot(mut res: reqwest::Response) -> Option<Saved> {
    if res.status() != StatusCode::OK
        || res
            .content_length()
            .is_some_and(|n| n > controls::MAX_REPLY as u64)
    {
        return None;
    }
    let mut buf = Vec::new();
    while let Some(chunk) = res.chunk().await.ok()? {
        if chunk.len() > controls::MAX_REPLY - buf.len() {
            return None;
        }
        buf.extend_from_slice(&chunk);
    }
    let saved = controls::object::<Saved>(&buf)?;
    let valid = match (saved.proxy_id.as_deref(), saved.proxy_url.as_deref()) {
        (None, None) => saved.proxy_expect.is_empty(),
        (Some(id), Some(url)) if valid_proxy_id(id) => {
            if is_local_egress_id(id) {
                url.is_empty() && saved.proxy_expect.is_empty()
            } else {
                valid_proxy(url, &saved.proxy_expect)
            }
        }
        _ => false,
    };
    valid.then_some(saved)
}

async fn read_controller(owner: Worker, id: &str) -> Option<Saved> {
    if Worker::for_id(id).ok()? != owner {
        return None;
    }
    let res = owner
        .backend()
        .ok()?
        .send(Method::GET, &format!("/{id}/proxy"), "", None, Bytes::new())
        .await
        .ok()?;
    snapshot(res).await
}

async fn inspect<F: Future<Output = Option<ProxyBinding>>>(
    guard: &ProxyGuard,
    owner: Worker,
    id: &str,
    read: impl Future<Output = Option<Saved>>,
    resolve: impl FnOnce(String) -> F,
) -> Response {
    // A stopped slot still has a saved configuration. Only report a check
    // when its generation remains visible throughout both local reads.
    let target = guard.egress_target(owner, id);
    let compare = async {
        let saved = read.await?;
        let binding = match saved.proxy_id.as_deref() {
            None => Binding::Unbound,
            Some(proxy) if is_local_egress_id(proxy) => Binding::Local,
            Some(proxy) => {
                let pool = resolve(proxy.to_owned()).await?;
                if pool.id != proxy || !valid_proxy(&pool.url, &pool.expect) {
                    return None;
                }
                if saved.proxy_url.as_deref() == Some(pool.url.as_str())
                    && saved.proxy_expect == pool.expect
                {
                    Binding::Current
                } else {
                    Binding::Changed
                }
            }
        };
        // This describes the saved binding's existing verdict, not a test of
        // the new pool address when its configuration has changed.
        let check = target
            .as_ref()
            .and_then(|generation| guard.egress_result(generation, saved.proxy_id.as_deref()));
        Some((binding, check))
    };
    let (binding, check) = tokio::time::timeout(BINDING_TIMEOUT, compare)
        .await
        .ok()
        .flatten()
        .unwrap_or((Binding::Unavailable, None));
    response(binding, check)
}

pub(super) async fn reply(state: &PanelState, owner: Worker, id: &str) -> Response {
    inspect(
        super::proxy_guard::shared(),
        owner,
        id,
        read_controller(owner, id),
        |proxy| async move { resolve_proxy(state, &proxy).await.ok() },
    )
    .await
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Recovery {
    since: u64,
    #[serde(deserialize_with = "Option::deserialize")]
    proxy_id: Option<String>,
}

/// Strictly a request to the normal monitor. A binding change is never
/// auto-applied, and even an operator cannot mark a failed check as passed.
pub(super) async fn recover(owner: Worker, id: &str, body: &[u8]) -> super::Reply<Response> {
    let query: Recovery = controls::object(body).ok_or_else(super::invalid)?;
    if query.since == 0
        || query.since > (1 << 53) - 1
        || query
            .proxy_id
            .as_deref()
            .is_some_and(|name| !valid_proxy_id(name))
    {
        return Err(super::invalid());
    }
    let checked = super::proxy_guard::shared()
        .recheck(owner, id, query.since, query.proxy_id.as_deref())
        .await
        .map_err(|_| {
            super::failure(
                StatusCode::CONFLICT,
                "terminal_changed",
                "槽位已变化或暂未就绪，请刷新后重试。",
            )
        })?;
    let result = match checked {
        Some(true) => "passed",
        Some(false) => "blocked",
        None => "pending",
    };
    Ok(wrapped(StatusCode::OK, json!({"check":result})))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::terminal_slots::{
        accounting_or_cleanup, aux_path, includes_queue, inference_path, panel_action,
        proxy_guard::{Entry, Leader},
        workers::ReadySlot,
    };
    use axum::body::to_bytes;
    use http::header;
    use serde_json::Value;
    use std::future::{pending, ready};
    use tokio::time::Instant;

    const OWNER: Worker = Worker::Cluster;
    const SLOT: &str = "slot5321";
    const PROXY: &str = "px-private-pool-id";
    const ADDRESS: &str = "socks5h://secret-user:synthetic-pass@site.invalid:1080";
    const EXIT: &str = "203.0.113.11";

    #[tokio::test]
    async fn recovery_requires_a_bound_admin_post_and_never_accepts_a_verdict() {
        assert!(panel_action(&Method::POST, "recover"));
        for method in [Method::GET, Method::DELETE, Method::PUT] {
            assert!(!panel_action(&method, "recover"));
        }
        assert!(!aux_path(&Method::POST, "/v1/recover"));
        assert!(!inference_path(&Method::POST, "/v1/recover"));
        for body in [
            r#"{}"#,
            r#"{"since":1}"#,
            r#"{"since":0,"proxy_id":null}"#,
            r#"{"since":3,"proxy_id":"file:///tmp"}"#,
            r#"{"since":1,"proxy_id":null,"passed":true}"#,
            r#"{"since":1,"since":2,"proxy_id":null}"#,
            r#"{"since":1,"proxy_id":null,"proxy_id":"px-1"}"#,
        ] {
            let err = recover(Worker::Local, "slot42", body.as_bytes())
                .await
                .unwrap_err();
            assert_eq!(err.status(), StatusCode::BAD_REQUEST);
        }
    }

    fn received(status: u16, body: String) -> reqwest::Response {
        http::Response::builder()
            .status(status)
            .header("x-request-id", "sensitive")
            .header("set-cookie", "sensitive")
            .body(body)
            .unwrap()
            .into()
    }

    fn saved() -> Value {
        json!({"proxy_id":PROXY,"proxy_url":ADDRESS,"proxy_expect":EXIT})
    }

    fn pool(url: &str, expect: &str) -> Option<ProxyBinding> {
        Some(ProxyBinding {
            id: PROXY.into(),
            url: url.into(),
            expect: expect.into(),
        })
    }

    async fn clean(res: Response, binding: &str, check: &str) {
        assert_eq!(res.status(), StatusCode::OK);
        assert_eq!(res.headers()[header::CACHE_CONTROL], "no-store");
        assert!(!res.headers().contains_key(header::SET_COOKIE));
        assert!(!res.headers().contains_key("x-request-id"));
        let body = to_bytes(res.into_body(), 128).await.unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&body).unwrap(),
            json!({
                "ok":true,"data":{"binding":binding, "check":check}
            })
        );
    }

    fn unexpected(_: String) -> std::future::Ready<Option<ProxyBinding>> {
        panic!("invalid, local or unbound records must not query the pool")
    }

    async fn verified(guard: &ProxyGuard, ok: bool) -> Leader<'_> {
        let leader = guard.activate();
        let row = ReadySlot {
            id: SLOT.into(),
            worker: OWNER,
            proxy_id: Some(PROXY.into()),
            since: Some(100),
        };
        leader.reconcile(
            leader.revision().unwrap(),
            OWNER,
            Some([(row.id.clone(), row)].into()),
        );
        leader
            .claim()
            .unwrap()
            .run(ready(Entry {
                ok,
                checked_at: Instant::now(),
                binding_ms: 1,
                proxy_ms: Some(3),
                host_ms: None,
            }))
            .await;
        leader
    }

    #[test]
    fn diagnostic_is_a_panel_only_read_with_no_inference_or_admission() {
        for method in [
            Method::GET,
            Method::HEAD,
            Method::POST,
            Method::DELETE,
            Method::PUT,
        ] {
            assert_eq!(panel_action(&method, "egress"), method == Method::GET);
            for alias in ["egress/", "v1/egress", "/proxy"] {
                assert!(!panel_action(&method, alias));
            }
            for route in ["/v1/egress", "/egress", "/v1/proxy", "/proxy"] {
                assert!(!inference_path(&method, route));
                assert!(!aux_path(&method, route));
                assert!(!includes_queue(route));
                assert!(!accounting_or_cleanup(route));
            }
        }
        assert!(!panel_action(&Method::GET, "proxy"));
    }

    #[tokio::test(start_paused = true)]
    async fn proxy_edits_are_distinct_from_the_old_bindings_cached_exit_check() {
        let guard = ProxyGuard::default();
        let _leader = verified(&guard, true).await;
        for (address, hint, status) in [
            (ADDRESS, EXIT, "current"),
            (ADDRESS, "", "changed"),
            (ADDRESS, "203.0.113.12", "changed"),
            ("http://relay.invalid:9000", EXIT, "changed"),
            (
                "socks5h://secret-user:other@site.invalid:1080",
                EXIT,
                "changed",
            ),
        ] {
            let result = inspect(
                &guard,
                OWNER,
                SLOT,
                snapshot(received(200, saved().to_string())),
                |id| {
                    assert_eq!(id, PROXY);
                    ready(pool(address, hint))
                },
            )
            .await;
            clean(result, status, "passed").await;
        }
        let _leader = verified(&guard, false).await;
        let mut old = saved();
        old["proxy_expect"] = json!("");
        let result = inspect(
            &guard,
            OWNER,
            SLOT,
            snapshot(received(200, old.to_string())),
            |_| ready(pool("http://relay.invalid:9000", EXIT)),
        )
        .await;
        clean(result, "changed", "blocked").await;
        let result = inspect(
            &guard,
            OWNER,
            SLOT,
            snapshot(received(200, saved().to_string())),
            |_| ready(None),
        )
        .await;
        clean(result, "unavailable", "pending").await;
    }

    #[tokio::test(start_paused = true)]
    async fn stopped_local_unbound_and_rebound_slots_do_not_inherit_a_pass() {
        let guard = ProxyGuard::default();
        let read = || snapshot(received(200, saved().to_string()));
        for (hint, status) in [(EXIT, "current"), ("", "changed")] {
            let result = inspect(&guard, OWNER, SLOT, read(), |_| ready(pool(ADDRESS, hint))).await;
            clean(result, status, "pending").await;
        }
        let _leader = verified(&guard, true).await;
        for (id, url, status) in [
            (Some("px-local"), Some(""), "local"),
            (Some("px-local-node-test"), Some(""), "local"),
            (None, None, "unbound"),
        ] {
            let raw = json!({"proxy_id":id, "proxy_url":url,"proxy_expect":""});
            let result = inspect(
                &guard,
                OWNER,
                SLOT,
                snapshot(received(200, raw.to_string())),
                unexpected,
            )
            .await;
            clean(result, status, "pending").await;
        }
        let result = inspect(&guard, OWNER, SLOT, read(), |_| {
            guard.stop();
            ready(pool(ADDRESS, EXIT))
        })
        .await;
        clean(result, "current", "pending").await;
    }

    #[tokio::test(start_paused = true)]
    async fn missing_malformed_or_oversized_snapshot_and_timeout_are_never_a_pass() {
        let guard = ProxyGuard::default();
        let _leader = verified(&guard, true).await;
        let unbound = json!({"proxy_id":null,"proxy_url":null,"proxy_expect":""}).to_string();
        for (code, body) in [
            (404, unbound.clone()),
            (500, saved().to_string()),
            (302, saved().to_string()),
            (200, "sensitive error".into()),
            (200, format!("{unbound}{}", " ".repeat(controls::MAX_REPLY))),
            (
                200,
                r#"{"proxy_id":null,"proxy_id":null,"proxy_url":null,"proxy_expect":""}"#.into(),
            ),
            (
                200,
                r#"{"proxy_id":null,"proxy_url":null,"proxy_expect":"","secret":123}"#.into(),
            ),
            (200, r#"{"proxy_url":null,"proxy_expect":""}"#.into()),
            (200, r#"{"proxy_id":null,"proxy_expect":""}"#.into()),
            (200, r#"{"proxy_id":null,"proxy_url":null}"#.into()),
            (
                200,
                r#"{"proxy_id":null,"proxy_url":"http://private:80","proxy_expect":""}"#.into(),
            ),
            (
                200,
                r#"{"proxy_id":"px-local","proxy_url":"http://private:80","proxy_expect":""}"#
                    .into(),
            ),
            (
                200,
                r#"{"proxy_id":"px","proxy_url":"file:///private","proxy_expect":""}"#.into(),
            ),
            (
                200,
                r#"{"proxy_id":"px","proxy_url":"http://private:80","proxy_expect":"bad"}"#.into(),
            ),
            (
                200,
                r#"{"proxy_id":"../px","proxy_url":"http://private:80","proxy_expect":""}"#.into(),
            ),
        ] {
            let result = inspect(
                &guard,
                OWNER,
                SLOT,
                snapshot(received(code, body)),
                unexpected,
            )
            .await;
            clean(result, "unavailable", "pending").await;
        }
        let start = Instant::now();
        let result = inspect(&guard, OWNER, SLOT, pending(), unexpected).await;
        assert_eq!(start.elapsed(), BINDING_TIMEOUT);
        clean(result, "unavailable", "pending").await;
        let start = Instant::now();
        let result = inspect(
            &guard,
            OWNER,
            SLOT,
            snapshot(received(200, saved().to_string())),
            |_| pending(),
        )
        .await;
        assert_eq!(start.elapsed(), BINDING_TIMEOUT);
        clean(result, "unavailable", "pending").await;
    }
}
