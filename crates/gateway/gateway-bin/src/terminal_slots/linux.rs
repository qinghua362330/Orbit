//! Linux integration for the original vm2api control plane. There is one
//! credential store, one /vms/create entry and no HTTP key-import endpoint.
use super::*;
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::Read,
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
};
use vm2_panel::terminal_origin::linux_docker;

pub(super) fn private_setting(path: &Path) -> Option<String> {
    if !path.is_absolute() {
        return None;
    }
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .ok()?;
    let stat = file.metadata().ok()?;
    if !stat.is_file()
        || stat.nlink() != 1
        || stat.mode() & 0o077 != 0
        || stat.len() > 256
        || stat.uid() != 0
    {
        return None;
    }
    let mut value = String::new();
    file.take(257).read_to_string(&mut value).ok()?;
    Some(value.trim_end_matches(['\r', '\n']).to_owned())
}

fn pending() -> Option<PathBuf> {
    if !linux_docker() {
        return None;
    }
    let dir = PathBuf::from(std::env::var_os("VM2API_TERMINAL_BINDING_DIR")?);
    let st = dir.symlink_metadata().ok()?;
    if !dir.is_absolute() || !st.is_dir() || st.mode() & 0o077 != 0 || st.uid() != 0 {
        return None;
    }
    let marker = dir.join("native.pending");
    if marker.exists() && !dir.join("native.bound").exists() {
        Some(marker)
    } else {
        None
    }
}

fn matches_owner(proof: &str, key: &str) -> bool {
    proof.len() == 64 && format!("{:x}", Sha256::digest(key.as_bytes())) == proof
}

/// Restore a previously issued personal key from a short-lived local credential.
/// Never overwrite a row (even a disabled one). Deployment removes the input
/// from tmpfs once verified. The pending marker alone cannot recover a key.
pub(crate) async fn restore_owner(state: &PanelState) -> Result<(), &'static str> {
    let Some(path) = pending() else { return Ok(()) };
    let proof = private_setting(&path).ok_or("invalid terminal owner marker")?;
    if keys::terminal_key_exists(state, "slot")
        .await
        .map_err(|_| "terminal key store unavailable")?
    {
        return Ok(());
    }
    let secret = std::env::var_os("VM2API_TERMINAL_OWNER_IMPORT_FILE")
        .and_then(|p| private_setting(Path::new(&p)))
        .ok_or("missing terminal owner import")?;
    if !matches_owner(&proof, &secret) {
        return Err("terminal owner import mismatch");
    }
    keys::import_terminal_owner(state, &secret)
        .await
        .map_err(|_| "terminal owner import rejected")
}

pub(super) fn waiting(id: &str) -> bool {
    id == "slot" && pending().is_some()
}

fn pending_error() -> Response {
    failure(
        StatusCode::CONFLICT,
        "owner_binding_invalid",
        "原个人 Key 暂时无法绑定，请核对密钥状态。",
    )
}

/// Only the initial native reservation can consume the administrator's explicit
/// handoff. Retired slots, demo slots and ordinary orphaned keys cannot bind it.
pub(super) async fn claim(
    state: &PanelState,
    auth: &AuthContext,
    id: &str,
    mode: &str,
) -> Reply<bool> {
    if id != "slot" || mode != "native" {
        return Ok(false);
    }
    let Some(path) = pending() else {
        return Ok(false);
    };
    let proof = private_setting(&path).ok_or_else(pending_error)?;
    let secret = keys::reveal_terminal_key(state, auth, "key_terminal_slot").await?;
    if !matches_owner(&proof, &secret) {
        return Err(pending_error());
    }
    // A link is atomic and won't replace an existing claim. If the process
    // crashes here the ID stays reserved instead of being silently re-used.
    let used = path.with_file_name("native.bound");
    fs::hard_link(&path, used).map_err(|_| pending_error())?;
    fs::remove_file(&path).map_err(|_| pending_error())?;
    if let Some(parent) = path.parent() {
        fs::File::open(parent)
            .and_then(|f| f.sync_all())
            .map_err(|_| pending_error())?;
    }
    Ok(true)
}

pub(super) fn no_slot() -> Response {
    failure(
        StatusCode::SERVICE_UNAVAILABLE,
        "terminal_no_slot",
        "暂无终端槽，请在槽位页新建 Claude Code 终端。",
    )
}
pub(super) fn empty_catalog(path: &str) -> Response {
    let data = match path {
        "/v1/runtime" => {
            json!({"state":"empty","mode":"native","scope":"single_owner","cli_version":null,"binary_sha256":null})
        }
        "/v1/models" | "/models" => {
            json!({"object":"list","data":[],"has_more":false,"first_id":null,"last_id":null})
        }
        _ => return no_slot(),
    };
    ([(header::CACHE_CONTROL, "no-store")], Json(data)).into_response()
}

fn select_codex(body: &Value) -> Reply<bool> {
    let mut codex = false;
    let mut claude = false;
    for key in ["platform", "family", "kind", "credential_kind", "node_type"] {
        if let Some(v) = body.get(key).filter(|v| !v.is_null()) {
            match v
                .as_str()
                .ok_or_else(invalid)?
                .trim()
                .to_ascii_lowercase()
                .as_str()
            {
                "openai" | "codex" | "codex_vm" | "openai_oauth" | "chatgpt" | "gpt" => {
                    codex = true
                }
                "claude" | "anthropic" | "claude_vm" => claude = true,
                "" => {}
                _ => return Err(invalid()),
            }
        }
    }
    if codex
        && (claude
            || body.get("claude").is_some()
            || body.get("upstream_key").is_some()
            || body.get("mode").is_some())
    {
        return Err(invalid());
    }
    Ok(codex)
}

/// Keep the original route for explicit Codex requests. An ambiguous request
/// never reaches the legacy Claude factory, even if the worker is unavailable.
pub(super) async fn create(
    State(state): State<PanelState>,
    Extension(auth): Extension<AuthContext>,
    Extension(meta): Extension<RequestMeta>,
    req: Request,
) -> Reply<Response> {
    let (parts, body) = req.into_parts();
    let bytes = to_bytes(body, 32 * 1024).await.map_err(|_| invalid())?;
    let mut value: Value = serde_json::from_slice(&bytes).map_err(|_| invalid())?;
    if select_codex(&value)? {
        let token = parts
            .extensions
            .get::<vm2_panel::IntegrationTokenId>()
            .cloned()
            .map(Extension);
        return Ok(vm2_panel::handlers::slots::create::create(
            State(state),
            Extension(meta),
            Extension(auth),
            token,
            Body::from(bytes),
        )
        .await);
    }
    let map = value.as_object_mut().ok_or_else(invalid)?;
    for key in ["platform", "family", "kind", "credential_kind", "node_type"] {
        map.remove(key);
    }
    if map.get("start").and_then(Value::as_bool) == Some(true) {
        map.remove("start");
    }
    // Keep the requested runtime intact. Both create endpoints validate it
    // before asking the worker to reserve a slot.
    if map.keys().any(|k| !create_field(k, true)) {
        return Err(failure(
            StatusCode::BAD_REQUEST,
            "terminal_create_fields",
            "Claude 已使用原版终端槽。请刷新面板，选择运行环境和模型来源。",
        ));
    }
    panel(
        State(state),
        Extension(auth),
        Extension(meta),
        Request::from_parts(parts, Body::from(value.to_string())),
    )
    .await
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn claude_always_uses_terminal_and_explicit_codex_is_preserved() {
        for input in [
            json!({"name":"VA"}),
            json!({"platform":"anthropic"}),
            json!({"family":"Claude"}),
            json!({"kind":"claude_vm"}),
            json!({"platform":"anthropic","runtime_type":"kvm"}),
            json!({"runtime_type":"docker"}),
            json!({"mode":"demo"}),
        ] {
            assert!(!select_codex(&input).unwrap());
        }
        assert!(select_codex(&json!({"platform":"openai","family":"codex"})).unwrap());
        assert!(select_codex(&json!({"platform":"openai","runtime_type":"host"})).unwrap());
        assert!(select_codex(&json!({"kind":"codex_vm"})).unwrap());
        assert!(select_codex(&json!({"credential_kind":"openai_oauth"})).unwrap());
        for bad in [
            json!({"platform":"anthropic","family":"codex"}),
            json!({"platform":"openai","mode":"native"}),
            json!({"platform":"unknown"}),
        ] {
            assert!(select_codex(&bad).is_err())
        }
    }
    #[test]
    fn owner_proof_is_exact_and_not_the_credential() {
        let proof = format!("{:x}", Sha256::digest(b"operator-test"));
        assert!(matches_owner(&proof, "operator-test"));
        assert!(!matches_owner(&proof, "operator-TEST"));
        assert!(!matches_owner(&proof, &proof));
    }
}
