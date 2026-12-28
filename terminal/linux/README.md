# Orbit 的 Linux 终端槽

在 Orbit 的 **虚拟机 → 创建槽位 → Claude Code** 中选择目标机器和运行环境。[Linux 部署模板](../../deploy/terminal-linux/README.md)默认使用网关本机 Docker。启用集群终端服务后，还可选择已登记的 Linux 节点，在该节点上使用 Docker 或 KVM。Apple Silicon Mac 版通过 Lima 在 Mac 本机运行虚拟机，见 [Mac 本机说明](../../终端槽说明.md)。

| 目标和运行环境 | 槽内环境 | 私有数据 |
| --- | --- | --- |
| 网关本机 Docker | 每槽一个非特权容器，与网关宿主共用 Linux 内核 | 本机独立 HOME |
| 已登记节点 Docker | 每槽一个独立容器，与目标节点共用 Linux 内核 | 节点上的独立 Docker 卷 |
| 已登记节点 KVM | 每槽一台运行独立 Linux 内核的 QEMU 虚拟机，需可用的 `/dev/kvm` | 节点上独立卷内的虚拟机磁盘 |

选择 **原生 Claude Code** 后，等状态变成「运行中」，再打开该槽的 **终端**，在官方客户端中完成登录。运行状态只说明环境和槽内接口可用。调用 API 时使用该槽的地址和 Key。每个新对话由槽内 Rust 终端进程处理，已完成的会话可从该槽的独立 HOME 恢复。

## 宿主与控制器

- 网关宿主运行 `terminal/linux_worker.py` 和 `bin/kin-terminal-host`。控制器只监听本机回环地址，使用 Rust 网关的私有票据与控制凭证，无需为每个槽开放公网端口。
- 本机 Docker 槽只挂载独立 HOME、私有 Unix 套接字目录和只读官方 CLI。容器不挂载 Docker 套接字或宿主凭据。
- 集群控制器 `terminal/cluster_worker.py` 通过 Orbit 已登记节点的 SSH 连接访问该节点的 Docker 服务。创建前检查连接、Linux、Docker 和架构。KVM 槽还要检查设备，启动时通过 QMP 确认 KVM 已实际启用。所选节点不可用时创建失败，不会改到本机，也不会用软件模拟代替 KVM。
- 管理员终端持有一次性票据，只能打开本槽的 Claude Code。浏览器断开后，本次交互进程随连接锁释放而结束。API 会话和用量记录不会随网页关闭而删除。
- 原版模式让 Claude Code 自行处理登录。离线演示使用无外网的容器与模拟模型。DeepSeek 模式启动时通过专用管道接收上游 Key，控制器不保存该 Key，重启后需重新填写。

## 本机 Docker 槽的构建

平台为 Linux x86_64，宿主和镜像均使用 Python 3.11 或更新版本。准备与 `terminal/release/manifest.json` 中 `linux-x64` 一致的官方程序，运行 `python3 -B terminal/verify_release.py` 核对发布清单及签名。程序文件须归 UID 32271 所有，权限 0500，保存在受保护的宿主目录中。容器启动和新进程执行时使用内置固定值校验程序。

分别使用 `terminal/rust-host/Cargo.toml` 和 `terminal/rust-guest/Cargo.toml` 构建 Linux x86_64 程序。宿主和镜像材料的相对位置如下。

```text
安装根目录/
  bin/kin-terminal-host
  terminal/
    linux_worker.py  linux_docker.py  worker.py  fleet.py
    offline.py  guest_http.py  vm.py  tui.py  vendor/
    slot/official.py  slot/proxyenv.py

镜像构建目录/
  linux/Dockerfile  linux/Dockerfile.dockerignore  linux/guest.py
  slot/  从 terminal/slot/ 复制 Python 模块，再放入 kin-terminal-guest
```

从镜像构建目录执行 `docker build -f linux/Dockerfile -t vm2api/terminal-slot:va5 .`。该标签用于兼容已有部署。宿主控制器和镜像应成对升级，运行中的容器在下一次启槽时使用新镜像。

## 本机 Docker 控制器

通过宿主私有服务执行 `/usr/bin/python3 -IB /安装根目录/terminal/linux_worker.py`。服务需具备访问 Docker、创建私有目录和更改新文件属主的权限。Docker CLI 路径为 `/usr/bin/docker`。控制端口仅供本机 Rust 网关使用。

| 配置项 | 要求 |
| --- | --- |
| `SLOT_VM_HOME` | 独立绝对路径，root 所有，权限 0700。每个部署使用单独根目录。 |
| `VM2API_TERMINAL_PORT` | 与 Rust 网关约定的私有端口，1024–65535。 |
| `VM2API_TERMINAL_SECRET_FILE` | 与网关一致的 43 字符 base64url 凭证，root 所有，权限 0400 或 0600。 |
| `SLOT_CLAUDE_BIN` | 已验证的 Linux x86_64 程序绝对路径，允许显式指定。 |
| `SLOT_DOCKER_IMAGE` | 预构建镜像标签或摘要，默认 `vm2api/terminal-slot:va5`。启槽不会拉取镜像。 |
| `SLOT_DOCKER_NETWORK` | 已存在的专用桥接网络，默认 `va-claude-private`。需设置 `com.docker.network.bridge.enable_icc=false`。 |
| `SLOT_RESERVE_NATIVE` | 设为 `1` 时，编号 `slot` 预留给首个原生槽，其余模式从 `slot2` 分配。仅预留编号，不自动创建槽。实际 Key 绑定由网关负责。 |

## 已登记节点的 Docker 和 KVM

先在 **集群 → 接入 VPS** 中登记目标 Linux x86_64 机器并核对 SSH 主机指纹。按 [部署指南](../../deploy/terminal-linux/README.md) 准备集群控制器的专用目录、端口、控制凭证和 `cluster.json`。网关通过 `VM2API_TERMINAL_CLUSTER_PORT` 与 `VM2API_TERMINAL_CLUSTER_SECRET_FILE` 连接第二个控制器。两个控制器各自使用自己的 `SLOT_VM_HOME`、`VM2API_TERMINAL_PORT` 和 `VM2API_TERMINAL_SECRET_FILE`。

启用双控制器前，请先确认已有本机槽没有占用 `slot5000` 至 `slot9999`。启用后，本机 Docker 使用 `slot` 至 `slot4999`，集群控制器使用 `slot5000` 至 `slot9999`。原有槽位不会自动迁移。

节点 Docker 镜像使用 `terminal/cluster/Dockerfile`，KVM 镜像见 [KVM 构建与验证](../kvm/README.md)。使用独立构建目录。含官方 CLI 的镜像、归档和虚拟机磁盘仅供已获授权的节点私有使用，请勿提交到 Git 或推送到公开镜像仓库。

## 停止与恢复

停止前结束本槽中的请求和网页终端。控制器会保留用量快照。宿主服务重启时恢复此前运行中的原生槽和演示槽，保持手动停止的槽不变。重启不能恢复仍在等待工具回填的进程，遇到中断请检查上一笔回执。

面板移除只接受已停止且无运行容器的槽。移除后，槽退出注册表，编号不再分配，关联 Key 保留。控制器保存 `retired/<编号>.json`。备份前先停槽，保留控制器的 `SLOT_VM_HOME` 和网关的 Key 数据库。集群槽的数据卷位于目标节点，需另行备份。请勿把这些私有数据放入发布包。

## 离线验证

在仓库根目录执行以下命令。第一组核对宿主安装清单、本机 Docker、集群 Docker 和 KVM 的来宾模块，以及面板构建清单。第二组使用临时工作区和模拟进程验证控制器及恢复流程。

```sh
(cd deploy/terminal-linux && python3 -B -m unittest -v test_release_layout)
(cd terminal && python3 -B -m unittest test_linux_worker test_cluster_worker kvm.test_runner test_worker test_offline test_release test_retired_slots)
```

两组测试均不需要真实模型。实际 KVM 是否启用仍需在目标宿主机验收。
