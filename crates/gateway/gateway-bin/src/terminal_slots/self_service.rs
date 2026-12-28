//! Key-scoped, read-only queries. The stock self-service handlers use the
//! authenticated key's ledger, even when its inference quota is exhausted.
//! Do not route these through a worker or ask the scheduler for another account.
use super::{
    ApiKeyAuthRecord, GatewayHttpState, Method, Reply, Request, Response, WireProtocol, invalid,
    local_client, offline, private, scoped_key,
};
use crate::{p2_routes, proxy};
use http::Uri;

pub(crate) async fn read(state: &GatewayHttpState, request: Request) -> Response {
    let (parts, _) = request.into_parts();
    if parts.method != Method::GET
        || !local_client(&parts)
        || !parts
            .extensions
            .get::<ApiKeyAuthRecord>()
            .is_some_and(|key| scoped_key(key, &parts.headers))
    {
        return private();
    }
    let Some(dp) = state.dataplane.as_ref() else {
        return offline();
    };
    let id = proxy::resolve_request_id(&parts.headers);
    let response = match parts.uri.path() {
        "/v1/me/quota" => p2_routes::handle_me_quota(state, dp, &parts.headers, &parts.uri).await,
        "/v1/me/usage" => p2_routes::handle_me_usage(state, dp, &parts.headers, &parts.uri).await,
        _ => return private(),
    };
    proxy::stamp_dataplane_response(response, Some(WireProtocol::OpenAiChat), id.as_str()).await
}

// /v1/usage combines the original window view with Orbit's receipt filters.
// Consume only the gateway selector. Unknown or duplicate worker filters
// still go through the existing strict query validation.
pub(super) fn consume_usage_platform(uri: &mut Uri) -> Reply<()> {
    let Some(query) = uri.query() else {
        return Ok(());
    };
    if query.len() > 2048 {
        return Err(invalid());
    }
    let mut filtered = url::form_urlencoded::Serializer::new(String::new());
    let mut seen = false;
    for (key, value) in url::form_urlencoded::parse(query.as_bytes()) {
        if key == "platform" {
            if seen {
                return Err(invalid());
            }
            seen = true;
        } else {
            filtered.append_pair(&key, &value);
        }
    }
    if !seen {
        return Ok(());
    }
    if matches!(
        p2_routes::requested_usage_platform(uri)?,
        p2_routes::UsagePlatformParam::OpenAi
    ) {
        return Err(proxy::localized_error_response(
            WireProtocol::OpenAiResponses,
            403,
            "key_group_mismatch",
            "此密钥仅可调用 anthropic",
        ));
    }
    let query = filtered.finish();
    *uri = if query.is_empty() {
        Uri::from_static("/v1/usage")
    } else {
        format!("/v1/usage?{query}")
            .parse()
            .map_err(|_| invalid())?
    };
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn usage_selects_only_claude_and_retains_receipt_filters() {
        for platform in ["", "anthropic", "CLAUDE", "cc", "%20Claude%20"] {
            let mut uri = format!("/v1/usage?limit=1&platform={platform}&since_ms=12")
                .parse()
                .unwrap();
            consume_usage_platform(&mut uri).unwrap();
            assert_eq!(uri, "/v1/usage?limit=1&since_ms=12");
        }
        let mut uri = "/v1/usage?%70latform=claude".parse().unwrap();
        consume_usage_platform(&mut uri).unwrap();
        assert_eq!(uri, "/v1/usage");
        for (value, status) in [
            ("openai", 403),
            ("cx", 403),
            ("other", 400),
            ("claude&platform=cc", 400),
            ("cc&%70latform=openai", 400),
        ] {
            let mut uri = format!("/v1/usage?platform={value}").parse().unwrap();
            assert_eq!(
                consume_usage_platform(&mut uri).unwrap_err().status(),
                status
            );
        }
    }
}
