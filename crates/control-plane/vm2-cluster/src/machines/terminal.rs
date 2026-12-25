//! Read-only host checks for the terminal worker. Do not use the normal
//! slot preflight (creates a slot tree) or the machine probe (pulls an image).
use super::*;
use crate::preflight::AMD64;
use crate::remote_fs::run_remote;

#[derive(Default)]
struct Report(Vec<Value>);

impl Report {
    fn check(&mut self, id: &str, ok: bool, yes: &str, no: &str) {
        self.0.push(json!({
            "id": id, "level": "error", "ok":ok, "message": if ok { yes } else { no }
        }));
    }

    fn engine(&mut self, info: Option<&Value>) {
        let linux = info.is_some_and(|i| i["OSType"].as_str() == Some("linux"));
        self.check(
            "docker",
            linux,
            "Linux Docker 已连接",
            "需要可用的 Linux Docker 服务。",
        );
        if let Some(info) = info {
            let arch = info["Architecture"].as_str().unwrap_or("");
            self.check(
                "arch",
                AMD64.contains(&arch),
                "架构 amd64",
                "终端槽需要 x86_64 架构。",
            );
        }
    }

    fn finish(mut self, host: &str, kvm: Option<bool>) -> Value {
        if let Some(available) = kvm {
            self.check(
                "kvm",
                available,
                "宿主机 /dev/kvm 可用",
                "宿主机没有可用的 /dev/kvm。",
            );
        }
        json!({
            "node_id":host,
            "ok":self.0.iter().all(|c| c["ok"] == true),
            "checks":self.0,
            "image":{"ref":"","present":false,"job":null}
        })
    }
}

#[cfg(target_os = "linux")]
fn local_kvm() -> bool {
    use std::os::unix::fs::FileTypeExt;
    std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open("/dev/kvm")
        .and_then(|file| file.metadata())
        .is_ok_and(|m| m.file_type().is_char_device())
}

#[cfg(not(target_os = "linux"))]
fn local_kvm() -> bool {
    false
}

impl Machines {
    /// The same check is used for the form and immediately before reserving
    /// a terminal. Never substitute another host or enable software emulation.
    pub async fn terminal_preflight(&self, host: &str, kvm: bool) -> ClusterResult<Value> {
        let mut report = Report::default();
        let conn = if host == LOCAL {
            None
        } else {
            if self.mgr.repo.get(host).await?.is_none() {
                return Err(ClusterError::new(404, "node_not_found", "宿主机未登记。"));
            }
            let conn = self.mgr.conn(host).ok();
            let ready = self.mgr.is_leader() && self.mgr.link_ready(host) && conn.is_some();
            report.check("ssh", ready, "SSH 已连接", "宿主机尚未连接。");
            if !ready {
                return Ok(report.finish(host, kvm.then_some(false)));
            }
            if self.mgr.node_platform(host).await != "linux" {
                report.check("runtime", false, "", "终端槽需要 Linux 宿主机。");
                return Ok(report.finish(host, kvm.then_some(false)));
            }
            conn
        };
        let info = async {
            let docker = self.engine(host).await.ok()?;
            let info = docker_json(&docker, "/info", Duration::from_secs(8))
                .await
                .ok()??;
            Some(to_serde(&info))
        };
        let device = async {
            if !kvm {
                return None;
            }
            Some(match conn {
                None => local_kvm(),
                Some(c) => run_remote(
                    &*c.session,
                    "test -c /dev/kvm && test -r /dev/kvm && test -w /dev/kvm",
                    Some(Duration::from_secs(8)),
                    None,
                )
                .await
                .is_ok(),
            })
        };
        let (info, available) = tokio::join!(info, device);
        report.engine(info.as_ref());
        Ok(report.finish(host, available))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn orbit_terminal_preflight_checks_linux_amd64_and_requires_kvm_device() {
        for (os, arch, kvm, expected) in [
            ("linux", "amd64", None, true),
            ("linux", "x86_64", Some(true), true),
            ("linux", "amd64", Some(false), false),
            ("linux", "arm64", Some(true), false),
            ("windows", "amd64", None, false),
        ] {
            let mut report = Report::default();
            report.engine(Some(&json!({"OSType":os,"Architecture":arch})));
            let result = report.finish("node-0123abcd", kvm);
            assert_eq!(result["ok"], expected);
            let checks = result["checks"].as_array().unwrap();
            let check = checks.iter().find(|c| c["id"] == "kvm");
            assert_eq!(check.and_then(|c| c["ok"].as_bool()), kvm);
            assert!(checks.iter().all(|c| c["level"] == "error"));
            assert_eq!(result["image"]["ref"], "");
        }
        let mut unavailable = Report::default();
        unavailable.engine(None);
        assert_eq!(unavailable.finish(LOCAL, None)["ok"], false);
    }
}
