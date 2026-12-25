//! Two independent loopback workers. Slot numbers, never caller-supplied
//! headers or host names, select the authority for an existing slot.
use super::*;
use tokio::sync::RwLock;

const FIRST_CLUSTER: u16 = 5000;
const INVENTORY_TIMEOUT: Duration = Duration::from_secs(2);
static LOCAL: OnceLock<Option<Backend>> = OnceLock::new();
static CLUSTER: OnceLock<Option<Backend>> = OnceLock::new();
// Hold a shared guard from the host check through commit. A simultaneous
// node deletion must not see an empty registry while a slot is being added.
pub(super) static PLACEMENT: RwLock<()> = RwLock::const_new(());

pub(super) fn enabled() -> bool {
    static ENABLED: OnceLock<bool> = OnceLock::new();
    *ENABLED.get_or_init(|| {
        // A partial or broken configuration must not send cluster IDs or
        // credentials back to the original worker.
        vm2_panel::terminal_origin::linux_docker()
            && (std::env::var_os("VM2API_TERMINAL_CLUSTER_PORT").is_some()
                || std::env::var_os("VM2API_TERMINAL_CLUSTER_SECRET_FILE").is_some())
    })
}

fn cluster_unavailable() -> Response {
    failure(
        StatusCode::SERVICE_UNAVAILABLE,
        "terminal_cluster_unavailable",
        "集群终端服务未配置或暂时不可用。",
    )
}

pub(super) fn ordinal(id: &str) -> Option<u16> {
    keys::terminal_key_id(id)?;
    if id == "slot" {
        Some(1)
    } else {
        id.strip_prefix("slot")?.parse().ok()
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Worker {
    Local,
    Cluster,
}

impl Worker {
    fn owner(ordinal: u16, split: bool) -> Self {
        if split && ordinal >= FIRST_CLUSTER {
            Self::Cluster
        } else {
            Self::Local
        }
    }

    pub(super) fn for_id(id: &str) -> Reply<Self> {
        ordinal(id)
            .map(|n| Self::owner(n, enabled()))
            .ok_or_else(invalid)
    }

    pub(super) fn first(self) -> u16 {
        match self {
            Self::Local => 1,
            Self::Cluster => FIRST_CLUSTER,
        }
    }

    pub(super) fn last(self) -> u16 {
        match self {
            Self::Local if enabled() => FIRST_CLUSTER - 1,
            _ => 9999,
        }
    }

    pub(super) fn backend(self) -> Reply<&'static Backend> {
        let local = LOCAL.get_or_init(|| Backend::configured(false)).as_ref();
        match self {
            Self::Local => local.ok_or_else(offline),
            Self::Cluster if enabled() => CLUSTER
                .get_or_init(|| {
                    let cluster = Backend::configured(true)?;
                    if local.is_some_and(|b| b.port == cluster.port || b.token == cluster.token) {
                        return None;
                    }
                    Some(cluster)
                })
                .as_ref()
                .ok_or_else(cluster_unavailable),
            Self::Cluster => Err(cluster_unavailable()),
        }
    }

    fn inventory(self, value: Value) -> Reply<Vec<Value>> {
        let Value::Array(mut rows) = value else {
            return Err(unavailable());
        };
        if rows
            .iter()
            .any(|row| row["id"].as_str().and_then(ordinal).is_none())
        {
            return Err(unavailable());
        }
        // The original service has no upper-bound setting. Never expose a
        // row from an authority that cannot receive that row's requests.
        rows.retain(|row| {
            row["id"]
                .as_str()
                .and_then(ordinal)
                .is_some_and(|n| Self::owner(n, true) == self)
        });
        Ok(rows)
    }

    async fn list(self) -> Reply<Vec<Value>> {
        let response = self
            .backend()?
            .send(Method::GET, "", "", None, Bytes::new())
            .await?;
        let mut value = checked_json(response).await?;
        self.inventory(value.get_mut("data").ok_or_else(unavailable)?.take())
    }
}

async fn cluster_inventory() -> Reply<Vec<Value>> {
    tokio::time::timeout(INVENTORY_TIMEOUT, Worker::Cluster.list())
        .await
        .map_err(|_| cluster_unavailable())?
}

pub(super) async fn combined_list() -> Reply<Response> {
    let (local, cluster) = tokio::join!(Worker::Local.list(), cluster_inventory());
    Ok(merge(local?, cluster))
}

fn merge(mut rows: Vec<Value>, cluster: Reply<Vec<Value>>) -> Response {
    let partial = cluster.is_err();
    if let Ok(extra) = cluster {
        rows.extend(extra);
    }
    let mut response = wrapped(StatusCode::OK, Value::Array(rows));
    if partial {
        response.headers_mut().insert(
            "x-terminal-cluster-unavailable",
            HeaderValue::from_static("1"),
        );
    }
    response
}

fn require_unused_node(id: &str, inventory: Reply<Vec<Value>>) -> Reply<()> {
    let slots = inventory.map_err(|_| {
        failure(
            StatusCode::SERVICE_UNAVAILABLE,
            "terminal_inventory_unavailable",
            "暂时无法核对终端槽，请在集群终端服务恢复后移除宿主机。",
        )
    })?;
    if slots.iter().any(|s| s["node_id"].as_str() == Some(id)) {
        return Err(failure(
            StatusCode::CONFLICT,
            "terminal_node_in_use",
            "该宿主机仍有终端槽，包含已停止的槽。请先处理这些槽位。",
        ));
    }
    Ok(())
}

pub(super) async fn remove_node(
    State(state): State<PanelState>,
    Extension(meta): Extension<RequestMeta>,
) -> Reply<Response> {
    let id = meta.path.split('/').nth(5).ok_or_else(invalid)?;
    let _guard = PLACEMENT.write().await;
    require_unused_node(id, cluster_inventory().await)?;
    Ok(vm2_panel::handlers::cluster::node_remove(State(state), Extension(meta)).await)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn terminal_worker_outage_preserves_local_inventory_but_blocks_node_removal() {
        let local = json!({"id":"slot","platform":"docker"});
        let response = merge(vec![local.clone()], Err(offline()));
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()["x-terminal-cluster-unavailable"], "1");
        let body = to_bytes(response.into_body(), 4096).await.unwrap();
        let result: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(result["data"], json!([local]));
        assert_eq!(
            require_unused_node("node-a", Err(offline()))
                .unwrap_err()
                .status(),
            StatusCode::SERVICE_UNAVAILABLE
        );
        let stopped = json!({"id":"slot5000","state":"stopped","node_id":"node-a"});
        assert_eq!(
            require_unused_node("node-a", Ok(vec![stopped.clone()]))
                .unwrap_err()
                .status(),
            StatusCode::CONFLICT
        );
        assert!(require_unused_node("node-b", Ok(vec![stopped])).is_ok());
    }

    #[test]
    fn terminal_worker_boundaries_are_opt_in_and_shared_by_every_endpoint() {
        for id in ["slot", "slot2", "slot4999", "slot5000", "slot9999"] {
            let n = ordinal(id).unwrap();
            assert_eq!(Worker::owner(n, false), Worker::Local);
            assert_eq!(
                Worker::owner(n, true),
                if n < 5000 {
                    Worker::Local
                } else {
                    Worker::Cluster
                }
            );
        }
        assert_eq!(Worker::Local.first(), 1);
        assert_eq!(Worker::Cluster.first(), 5000);
        for id in [
            "slot0",
            "slot0001",
            "slot10000",
            "slot-1",
            "slot/5000",
            "5000",
        ] {
            assert!(ordinal(id).is_none());
        }
    }

    #[test]
    fn terminal_worker_inventory_never_crosses_the_boundary() {
        let list =
            json!([{"id":"slot4999"},{"id":"slot5000","platform":"kvm","node_id":"node-ab12cd34"}]);
        assert_eq!(
            Worker::Local.inventory(list.clone()).unwrap(),
            vec![list[0].clone()]
        );
        assert_eq!(
            Worker::Cluster.inventory(list.clone()).unwrap(),
            vec![list[1].clone()]
        );
        assert!(
            Worker::Cluster
                .inventory(json!([{"id":"slot0500"}]))
                .is_err()
        );
    }
}
