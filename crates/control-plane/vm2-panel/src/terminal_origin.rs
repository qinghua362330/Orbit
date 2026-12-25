//! The desktop integration is loopback-only. A Linux installation may opt into
//! one HTTPS origin served by a local reverse proxy. The peer is checked separately
//! from the headers, even when the web client uses an API key.
use crate::{handlers::RequestMeta, node_headers::NodeHeaders};
use http::HeaderMap;
use std::{net::IpAddr, sync::OnceLock};
use url::Url;

pub fn linux_docker() -> bool {
    cfg!(target_os = "linux")
        && std::env::var("VM2API_TERMINAL_RUNTIME").as_deref() == Ok("linux-docker")
}

fn parse_origin(s: &str) -> Option<String> {
    let url = Url::parse(s).ok()?;
    (url.scheme() == "https" && url.host_str().is_some() && url.origin().ascii_serialization() == s)
        .then(|| s.to_owned())
}

fn configured() -> Option<&'static str> {
    static EXPECTED: OnceLock<Option<String>> = OnceLock::new();
    EXPECTED
        .get_or_init(|| {
            if !linux_docker() || std::env::var("HOST").as_deref() != Ok("127.0.0.1") {
                return None;
            }
            let s = std::env::var("VM2API_TERMINAL_ORIGIN").ok()?;
            parse_origin(&s)
        })
        .as_deref()
}

fn edge_matches(h: &NodeHeaders, expected: &str, require_origin: bool) -> bool {
    if h.get("host") != expected.strip_prefix("https://")
        || h.get("x-forwarded-proto") != Some("https")
        || h.get("forwarded").is_some()
        || h.get("x-forwarded-host").is_some()
        || h.get("x-forwarded-port").is_some()
        || h.get("sec-fetch-site")
            .is_some_and(|s| s != "same-origin" && s != "none")
        || h.get("x-real-ip") != h.get("x-forwarded-for")
        || h.get_or_empty("x-real-ip").parse::<IpAddr>().is_err()
    {
        return false;
    }
    match h.get("origin") {
        Some(origin) => origin == expected,
        None => !require_origin,
    }
}

pub fn via_edge(peer: Option<IpAddr>, headers: &HeaderMap, require_origin: bool) -> bool {
    let Some(expected) = configured() else {
        return false;
    };
    if !peer.is_some_and(|ip| ip.is_loopback())
        || [
            "host",
            "origin",
            "x-real-ip",
            "x-forwarded-for",
            "x-forwarded-proto",
            "sec-fetch-site",
        ]
        .iter()
        .any(|h| {
            headers.get_all(*h).iter().count() > 1
                || headers.get(*h).is_some_and(|v| v.to_str().is_err())
        })
    {
        return false;
    }
    edge_matches(
        &NodeHeaders::from_header_map(headers),
        expected,
        require_origin,
    )
}

pub fn key_admin_origin(meta: &RequestMeta) -> bool {
    if !meta
        .remote_addr
        .as_deref()
        .is_some_and(crate::handlers::integration::is_loopback)
    {
        return false;
    }
    if !linux_docker() {
        return true;
    }
    let h = &meta.headers;
    if configured().is_some_and(|expected| edge_matches(h, expected, false)) {
        return true;
    }
    let authority = h.get_or_empty("host").parse::<http::uri::Authority>().ok();
    authority.is_some_and(|a| {
        matches!(a.host(), "127.0.0.1" | "[::1]" | "localhost")
            && h.get("origin").is_none_or(|o| o == format!("http://{a}"))
    }) && [
        "forwarded",
        "x-forwarded-host",
        "x-real-ip",
        "x-forwarded-for",
    ]
    .iter()
    .all(|n| h.get(n).is_none())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_tls_origin_no_paths_userinfo_or_fallback() {
        for bad in [
            "http://test.local",
            "https://test.local/",
            "https://a@b",
            "https://test.local/p",
            "https://test.local#p",
            "https://test.local:443",
            "",
        ] {
            assert!(parse_origin(bad).is_none(), "{bad}");
        }
        assert!(parse_origin("https://test.local:3443").is_some());
    }

    #[test]
    fn only_a_sanitized_proxy_can_deliver_browser_writes() {
        let expected = "https://test.local";
        let h = vec![
            ("host", "test.local"),
            ("x-forwarded-proto", "https"),
            ("x-real-ip", "192.0.2.6"),
            ("x-forwarded-for", "192.0.2.6"),
        ];
        let get = NodeHeaders::from_pairs(h.clone());
        assert!(edge_matches(&get, expected, false));
        assert!(!edge_matches(&get, expected, true));
        let mut valid = h.clone();
        valid.push(("origin", expected));
        assert!(edge_matches(
            &NodeHeaders::from_pairs(valid.clone()),
            expected,
            true
        ));
        for invalid in [
            ("origin", "null"),
            ("origin", "http://test.local"),
            ("host", "else.test"),
            ("sec-fetch-site", "cross-site"),
            ("x-forwarded-for", "192.0.2.6, 10.0.0.1"),
            ("x-forwarded-host", "test.local"),
            ("x-forwarded-proto", "http"),
            ("x-real-ip", "xx"),
        ] {
            let mut bad = valid.clone();
            bad.push(invalid);
            assert!(
                !edge_matches(&NodeHeaders::from_pairs(bad), expected, false),
                "{invalid:?}"
            );
        }
    }
}
