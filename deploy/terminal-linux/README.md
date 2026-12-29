# Orbit 独立部署指南

在一套面板里管理本机 Docker 槽和已登记机器上的 Docker、KVM 槽。新建 Claude 槽后，在槽内终端打开原版 Claude Code，使用授权账号登录。面板的槽位 Key 用于 API 请求。源码不包含官方程序、用户数据或登录凭证。参阅 [Linux 终端槽](../../terminal/linux/README.md)、[KVM 终端槽](../../terminal/kvm/README.md) 和 [许可](../../LICENSE)。

## 1. 规划独立目录和两个控制器

本例使用 Linux x86_64、systemd、Python 3.11+、Docker 和支持 `env_file.format: raw` 的 Compose。以 `/data/vm2api-fork-cc` 为部署根目录。可改为自己的短绝对路径，同步替换两个服务模板中的路径和下文 `ROOT`，禁止符号链接。下文 `panel.example.org` 仅为示例，请统一替换为自己的 HTTPS 域名。

| 进程 | 仅监听本机 | 负责范围 | 持久化目录 |
| --- | --- | --- | --- |
| `vm2api-orbit-worker.service` | 25775 | 本机 Docker | `state/slots` |
| `vm2api-orbit` | 25776 | 网关、面板、API、节点登记及 SSH 桥接 | `state/data`、`state/store`、`state/vms` |
| `vm2api-orbit-pg` | 25777 | PostgreSQL | `state/pg` |
| `vm2api-orbit-cluster-worker.service` | 25778 | 登记节点的 Docker 和 KVM，支持通过探测的本机 KVM | `state/cluster-slots` 和目标机 Docker 命名卷 |

网关通过两个私有回环端口管理槽。浏览器只访问 HTTPS 站点。不要对外开放这些端口、Docker 端口或槽内管理接口。两个控制器各自持有 Docker 管理权限，仅在可信主机上运行。默认 Compose **不挂载宿主 Docker 套接字到网关**，容器内本机 KVM 探测可能不可用。需要使用同一台物理机的 KVM 时，可按第 6 节将它作为独立 SSH 节点登记。

以下命令从源码仓库根目录执行，用于全新安装。先检查端口、容器名、网络名、systemd 单元名和目录未被占用。不要复用其他部署的数据、数据库或控制令牌。

```sh
set -eu
umask 077
ROOT=/data/vm2api-fork-cc
DEPLOY=deploy/terminal-linux
mkdir -m 700 "$ROOT"
mkdir -p "$ROOT"/config/worker "$ROOT"/release/bin "$ROOT"/release/web
for name in slots cluster-slots data store vms pg; do mkdir -p "$ROOT/state/$name"; done
install -m 600 "$DEPLOY/compose.yaml" "$ROOT/compose.yaml"
```

目录由 root 持有，权限 0700。仅新建的空 `state/pg` 按所选 PostgreSQL 镜像的 postgres UID 和 GID 设置属主。[compose.yaml](compose.yaml) 设置了 `pull_policy: never`。请事先在本机准备并核对 PostgreSQL 镜像，按下节在同一份源码构建 Orbit 控制镜像。部署数据、私有镜像、构建目录及密钥均须留在 Git 和公开发布包之外。

### 仅更新网关和静态面板

先备份数据库、配置和数据卷，使用独立空库验证迁移与回切。检查 `pg_dump --version` 和 `pg_restore --version`。本版控制镜像提供与 Compose 数据库相同主版本的 PostgreSQL 18 工具，两条命令各自加载配套的 libpq。保留旧镜像、挂载目录和 Compose 文件，确认没有进行中的请求、终端连接或未结算的用量后，只替换 `gateway` 服务。不要对整套服务执行 `down`。

保留旧控制器时，既有来宾仍执行原来的工具匹配逻辑。客户端需保留工具 ID。混合版本的回收站、工具回填和 Responses 行为见[能力核对](../../能力核对.md)。不要在网关更新时用全新安装步骤覆盖已存在的工作目录、代理配置或磁盘。

## 2. 构建同一版本的网关、页面和终端

使用本机 Linux x86_64 工具链编译。以下步骤假设 Cargo 使用各工作区默认的 `target` 目录。若在独立构建机运行，将产物按相同目录结构安装到部署机。

```sh
docker build --platform linux/amd64 --build-arg ORBIT_LINUX=1 \
  --build-arg VITE_PANEL_BASE=/orbit --build-arg VITE_TERMINAL_KVM=1 \
  -t "orbit-control:$(cat VERSION)" .
cargo build --locked --release -p gateway-bin --bin kin-gateway
cargo build --locked --release --manifest-path terminal/rust-host/Cargo.toml
cargo build --locked --release --manifest-path terminal/rust-guest/Cargo.toml
(
  cd web
  pnpm install --frozen-lockfile
  VITE_PANEL_BASE=/orbit VITE_TERMINAL_PLATFORM=linux VITE_TERMINAL_KVM=1 pnpm run build
  python3 -IB ../deploy/terminal-linux/check_panel.py dist --base /orbit
)
install -m 755 target/release/kin-gateway "$ROOT/release/bin/"
install -m 755 terminal/rust-host/target/release/kin-terminal-host "$ROOT/release/bin/"
cp -R VERSION migrations "$ROOT/release/"
cp -R web/dist "$ROOT/release/web/"
python3 -IB "$DEPLOY/check_panel.py" "$ROOT/release/web/dist" --base /orbit
mkdir -p "$ROOT/release/terminal/slot"
cp terminal/*.py "$ROOT/release/terminal/"
cp -R terminal/vendor "$ROOT/release/terminal/"
cp terminal/slot/official.py terminal/slot/proxyenv.py "$ROOT/release/terminal/slot/"
```

控制镜像根据同一份源码的版本和运行包清单构建，包括集群助手、Codex 离线质量检测数据、Python 和 NumPy。构建需要能访问锁定的依赖和上游公开运行包。运行包的访问权限、签名和许可仍由原发行方决定。独立 Compose 使用挂载的网关和页面，跳过通用升级入口。请在新发行目录内校验挂载版页面，保留上一版目录和镜像供回滚。

`VITE_TERMINAL_KVM=1` 打开目标节点和运行形态选择。原版命令行程序由使用者通过授权渠道准备。`terminal/verify_release.py` 以 GnuPG 复核仓库中的官方签名清单，随后用清单核对实际文件。示例中 `CLAUDE_LINUX_X64` 指向准备好的 Linux x64 程序。只复制程序本身。

```sh
python3 -B terminal/verify_release.py
python3 -IB - "$CLAUDE_LINUX_X64" <<'PY'
import hashlib, json, pathlib, sys
pin = json.loads(pathlib.Path("terminal/release/manifest.json").read_bytes())["platforms"]["linux-x64"]
binary = pathlib.Path(sys.argv[1])
with binary.open("rb") as stream:
    if binary.stat().st_size != pin["size"] or hashlib.file_digest(stream, "sha256").hexdigest() != pin["checksum"]:
        raise SystemExit("Claude Code 文件与官方清单不匹配")
PY
install -o 32271 -g 32271 -m 500 "$CLAUDE_LINUX_X64" "$ROOT/release/bin/claude"
```

### Codex 宿主内核和 Gemini 依赖

本部署直接启动 `kin-gateway`，会跳过基础镜像入口脚本的文件复制步骤。Codex 宿主槽由原版网关监督进程管理，需单独准备 `kin-codex-kernel`。在可信环境使用本版本的 [内核清单](../payload.json) 和 [准备脚本](prepare_codex.py)。从仓库根目录执行以下命令。

```sh
python3 -IB "$DEPLOY/prepare_codex.py" --release-root "$ROOT/release" --download
python3 -IB "$DEPLOY/prepare_codex.py" --release-root "$ROOT/release" --check
```

离线部署时把第一行的 `--download` 换成 `--source /absolute/path/kin-codex-kernel`。脚本核对清单、长度、SHA-256 和 Linux amd64 可执行文件格式。它只写入缺失的程序，遇到版本不符会停止。升级时请在新发行目录准备文件并保留原目录回滚。脚本不启动服务，不读取账号。Compose 只读挂载该文件，缺少时启动会报错，避免 Docker 自动创建同名目录。`KIN_CODEX_KERNEL_BIN` 留空，让原生版本管理先检查已选版本，再回退到此文件。

从「导入」选择新建槽位，Claude 走终端的 Docker 或 KVM，Codex 使用原版创建、出口、账号和上线流程。「内核 → VM 安装」可核对原生槽和 CLI 状态。原生槽不参与传统内核的批量重装。「内核 → Codex」中有内核文件只表示依赖已备好，首个宿主槽启动后再核对运行状态和调度状态。

Gemini 另需 [CRAGGemini 签名包和独立的宿主服务](../../docs/gemini-host.md)。缺少运行服务时，「导入 → Gemini」会说明原因，并链接至管理员的依赖检查。请勿把其他实例的控制套接字或账号目录挂到 Orbit。

### 三种镜像用途不同

| 构建文件 | 用途 | 镜像标记 |
| --- | --- | --- |
| `linux/Dockerfile` | 本机 Docker，启动时只读挂载原版程序 | `vm2api.terminal.guest=1` |
| `cluster/Dockerfile` | 已登记的 Docker 节点，自带程序和管理入口 | `vm2api.terminal.cluster=1` |
| `kvm/Dockerfile` | 受限容器托管 QEMU 来宾，内置独立内核和原版程序 | `vm2api.terminal.kvm=1` |

以下为**私有构建**，准备系统依赖可能需要联网。只构建 Linux amd64 单平台镜像。现代 BuildKit 可用 `BUILDX_NO_DEFAULT_ATTESTATIONS=1` 关闭额外证明清单，避免导出的归档包含多个平台或清单。保留各自的 `Dockerfile.dockerignore`。只向获授权的自管机器传送这些镜像。

```sh
CTX=$(mktemp -d "$ROOT/build-XXXXXXXX")
mkdir "$CTX/slot"
cp -R terminal/linux terminal/cluster terminal/kvm "$CTX/"
cp terminal/slot/*.py "$CTX/slot/"
install -m 755 terminal/rust-guest/target/release/kin-terminal-guest "$CTX/slot/"
install -m 500 "$ROOT/release/bin/claude" "$CTX/slot/claude"
(
  cd "$CTX"
  export BUILDX_NO_DEFAULT_ATTESTATIONS=1
  docker build -f linux/Dockerfile -t vm2api/terminal-slot:va5 .
  docker build -f cluster/Dockerfile -t orbit-terminal-cluster:local .
  docker build -f kvm/Dockerfile -t orbit-terminal-kvm:local .
)
docker network create --driver bridge --opt com.docker.network.bridge.enable_icc=false vm2api-orbit-guests
```

本机控制器沿用兼容标签 `vm2api/terminal-slot:va5`。投产时建议将服务中的 `SLOT_DOCKER_IMAGE` 固定为本机镜像的完整 `sha256:…` ID。集群控制器根据独立命名空间分配网络和卷，首次启槽时按固定 ID 检查目标机器，缺少才校验、传送并加载私有归档。

## 3. 离线准备集群镜像和控制令牌

[prepare_cluster.py](prepare_cluster.py) 使用 Python 标准库。用 root 运行，下面两种初始化方式**只选一种**。不会拉取镜像、连接 SSH、写入已存在的集群目录或覆盖已有私有配置。

**方式 A** 在部署机已有两种集群镜像时，按上文标签查询不可变 ID，导出并校验。

```sh
python3 -IB "$DEPLOY/prepare_cluster.py" --root "$ROOT"
```

可加 `--docker-image` 或 `--kvm-image` 指定镜像名或 ID。工具只连接 `unix:///run/docker.sock`，支持 `--docker-cli /opt/docker-cli/docker` 指定另一份可信 CLI，并兼容旧式 `docker inspect --type image`、`docker save`。运行期两个服务默认依赖 `/usr/bin/docker`，请确认其与本机及登记节点的 Docker Engine API 均兼容。如果需要为某个服务单独指定兼容版本，可通过该服务的 systemd 覆盖配置设置 `BindReadOnlyPaths=/opt/docker-cli/docker:/usr/bin/docker`，再重载并核对服务内的实际版本。

**方式 B** 构建机与部署机分离时，在构建机创建私有的离线归档目录。按 ID 导出，避免加载时覆盖目标节点的同名镜像标签。

```sh
BUNDLE=$(mktemp -d)
docker save "$(docker image inspect --format '{{.Id}}' orbit-terminal-cluster:local)" > "$BUNDLE/docker.tar"
docker save "$(docker image inspect --format '{{.Id}}' orbit-terminal-kvm:local)" > "$BUNDLE/kvm.tar"
(cd "$BUNDLE" && sha256sum docker.tar kvm.tar)
```

将两个未压缩 tar 安全转至部署机并通过独立可信渠道核对 SHA-256。下面 `BUNDLE` 指向部署机的私有归档目录。此步骤无需访问 Docker。另行准备本机 Docker 镜像与上文两个 Compose 基础镜像。

```sh
python3 -IB "$DEPLOY/prepare_cluster.py" --root "$ROOT" --archives "$BUNDLE"
```

两种方式生成相同的私有结构。脚本先验证单镜像、平台、角色标签、config ID 和归档 SHA-256。存在 OCI 索引时还核对清单及镜像层的摘要和长度，支持传统 config ID、manifest ID 和单平台上层索引 ID。镜像来源真实性需由部署者核实。

| 相对路径 | 内容 |
| --- | --- |
| `config/worker/cluster-key` | 集群控制器独立的随机令牌，权限 0600，不打印 |
| `state/cluster-slots/cluster.json` | 随机 16 位十六进制 `namespace`、`bridges` 和两份 `images` 元数据 |
| `state/cluster-slots/images/{docker,kvm}.tar` | 每份记录绝对 `archive` 路径、整包 `sha256` 和允许的 `ids` |

默认 `bridges=/data/vm2api-fork-cc/state/data/cluster`，对应网关内 `/opt/vm2api/data/cluster`。网关会为登记的节点创建 `<节点 ID>/docker.sock`。宿主侧 Unix 套接字完整路径必须短于 108 字节。不能把桥接目录指向其他部署。

复核已安装的包可重复运行以下命令，不访问 Docker。脚本拒绝覆盖已有集群配置、密钥或运行状态。升级时请保留同一命名空间与节点绑定，先备份，使用独立暂存目录核验新归档，再安排受控切换。

```sh
python3 -IB "$DEPLOY/prepare_cluster.py" --root "$ROOT" --verify
```

## 4. 配置网关及本机控制器

为本机控制器单独生成 43 字符 base64url 令牌。以下独占写入仅用于首次安装。两个服务各自读取 `VM2API_TERMINAL_PORT` 和 `VM2API_TERMINAL_SECRET_FILE`，端口和令牌均须不同。仅网关同时使用带 `CLUSTER` 的第二组变量，Compose 已只读挂载整个 `config/worker`。

```sh
python3 -IB - "$ROOT/config/worker/key" <<'PY'
import secrets, sys
with open(sys.argv[1], "x", encoding="ascii") as out:
    out.write(secrets.token_urlsafe(32) + "\n")
PY
```

两个环境文件均由 root 持有，权限 0600。把所有尖括号占位符替换为独立随机值，数据库密码使用 URL 安全字符。不要在公开日志中输出完整配置。保留 `SLOT_RESERVE_NATIVE=0`，不导入个人 Key。

`config/pg.env`

```dotenv
POSTGRES_USER=orbit
POSTGRES_PASSWORD=<db-password>
POSTGRES_DB=orbit
```

`config/gateway.env`

```dotenv
KIN_PROJECT_ROOT=/opt/vm2api
KIN_DATA_DIR=/opt/vm2api/data
KIN_ROUTING_FILE=/opt/vm2api/data/routing.json
VM2API_DB_DRIVER=postgres
DATABASE_URL=postgresql://orbit:<db-password>@127.0.0.1:25777/orbit
HOST=127.0.0.1
PORT=25776
VM2API_REDIS_DISABLED=1
REDIS_STATE_DISABLED=1
KIN_EXECUTION_BOARD=local
VM2API_ADMIN_USER=admin
VM2API_ADMIN_PASSWORD=<unique-admin-password>
VM2API_DB_SECRET=<unique-db-secret>
VM2API_API_KEY=<unique-master-key>
PUBLIC_BASE_URL=https://panel.example.org/orbit
VM2API_TERMINAL_RUNTIME=linux-docker
VM2API_TERMINAL_ORIGIN=https://panel.example.org
VM2API_TERMINAL_PORT=25775
VM2API_TERMINAL_SECRET_FILE=/run/cc-private/key
VM2API_TERMINAL_CLUSTER_PORT=25778
VM2API_TERMINAL_CLUSTER_SECRET_FILE=/run/cc-private/cluster-key
RUST_LOG=warn
```

若只需要本机 Docker，省略集群镜像、集群控制器及第 3 节，两个构建命令都设 `VITE_TERMINAL_KVM=0`，页面校验命令加 `--docker-only`，同时去掉两项 `VM2API_TERMINAL_CLUSTER_*`。只配置其中一项也会启用分流。双控制器下，`slot` 到 `slot4999` 归本机，`slot5000` 到 `slot9999` 归集群。从单控制器升级前先检查现有本机编号是否与集群范围冲突，有冲突请先规划迁移。已有集群槽时不要直接切回单控制器。

## 5. 启动与 HTTPS 入口

### 初始化网关路由

本机 Docker 和集群部署都要在启动网关前运行这一步。使用同一版本仓库里的 [初始化脚本](init_routing.py) 和 [公开路由模板](../../config/routing.json)。如果分开部署，需将这两个文件一并带到部署机，并将 `--template` 指向模板所在路径。

```sh
python3 -IB "$DEPLOY/init_routing.py" --root "$ROOT" --template config/routing.json
```

脚本仅在 `$ROOT/state/data/routing.json` 缺失时写入经 SHA-256 核对的模板，文件权限为 0600。它不会访问网络、修改已有配置或启动服务。旧版配置由网关启动时迁移至 `vendors`。如遇损坏、无法识别的配置、链接或不安全的权限，请先核查原文件，停止后续启动步骤。更新公开模板时，同步核对脚本中的摘要和部署测试。

已有部署若出现「没有读到」，先确认 `KIN_ROUTING_FILE` 和数据卷映射与上文一致。如果确认缺少文件且无需从备份恢复自定义策略，可在维护窗口内只停 Orbit 网关，执行以上初始化命令，再启动该网关。已登录的管理员可通过 `GET /api/panel/routing` 核对 `routing_version` 大于 0、`applied` 为 `true`，以及 `vendors.anthropic.scheduler` 中的分配策略、最多换号和排队设置。模板中的账号池设置与终端槽实际队列分别核验，终端槽可用槽位 Key 查询 `GET /orbit/v1/runtime` 的 `queue`。

### 启动服务

如果调整了部署路径或本机镜像 ID，请在安装前修改私有副本。仅在新部署、目标单元尚不存在时执行。网关和控制器使用同一套源码版本。

```sh
for unit in vm2api-orbit-worker.service vm2api-orbit-cluster-worker.service; do
  test ! -e "/etc/systemd/system/$unit"
  install -m 644 "$DEPLOY/$unit" /etc/systemd/system/
done
systemctl daemon-reload
systemctl enable --now vm2api-orbit-worker.service vm2api-orbit-cluster-worker.service
(cd "$ROOT" && docker compose -p vm2api-orbit config --quiet && docker compose -p vm2api-orbit up -d)
```

先检查两个服务状态、本机网关 `http://127.0.0.1:25776/healthz`、未带授权的 `/api/panel/terminal-slots` 和 `/v1/models`。后两项应返回 401。确认网关、数据库和控制端口只在回环地址可达。

将 [orbit-map.inc](orbit-map.inc) 包含在 Nginx `http` 层，将已替换域名的 [orbit.inc](orbit.inc) 包含在目标域名的 `server` 层。若站点没有 `$connection_upgrade` 映射，在 `http` 层添加一次。

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    '' close;
}
```

入口需透传 Host、Origin 和 WebSocket Upgrade，允许长连接并关闭响应缓冲。HTTPS 在前置入口终止时，确保外部请求无法绕过入口直接访问明文监听器。`nginx -t` 通过后再平滑加载。

[orbit.inc](orbit.inc) 在 `/orbit/v1/` 下边收边转发请求体。面板和终端 WebSocket 沿用原配置。响应头 `X-Orbit-Edge-Timing` 在入口发出响应头时采样，单位为秒。`request_s` 从入口收到请求开始计时，`upstream_s` 从开始连接网关到收到网关响应头，`connect_s` 是其中的连接时间。上传、网关读请求体和入口转发会有重叠，不能把三项直接相加。网关计时见[首字耗时说明](../../终端槽说明.md#怎样看首字耗时)。

- 面板入口 `https://panel.example.org/orbit/cc#/vm?platform=claude`。静态资源、面板接口和终端 WebSocket 均使用 `/orbit` 前缀。
- Anthropic 兼容客户端的 Base URL 为 `https://panel.example.org/orbit`，OpenAI 兼容客户端通常为 `https://panel.example.org/orbit/v1`。按客户端约定只拼接一次 `/v1`。各槽使用各自的 API Key。
- 登录 Cookie 为 `orbit_panel_token`，仅限 `/orbit/`。存储键和 Cookie 按路径分开可防止日常串号。同源路径仍共享浏览器安全边界，站点下的其他应用也必须可信。

## 6. 登记机器与验收

1. 在「集群」选择「接入 VPS」，填写获授权的 SSH 连接，独立核对主机指纹后登记。目标需为 Linux x86_64，具有可用的 Docker Engine。SSH 会话须允许将 Unix 套接字转发至目标的 `/var/run/docker.sock`，连接账号需获准访问该套接字。此权限可控制目标宿主，只能交给可信管理员。请勿启用公网 Docker TCP 端口。
2. 从节点操作栏或 Claude 列表新建槽，选择目标机器。页面通过 `GET /api/panel/cluster/nodes` 读取已登记的节点。远端预检调用 `POST /api/panel/cluster/nodes/<id>/preflight`，携带 `{"kernel":"orbit-terminal","runtime_type":"docker"}` 或对应的 `"kvm"`。不需要老式虚拟机镜像预置步骤。上文路径以网关为基准，外部访问加 `/orbit`。
3. 本机默认选 Docker。KVM 只在探测通过的节点上启用。本机要求 `GET /api/panel/vms/create-options` 返回 `kvm.ok=true` 和 `kvm.accel="kvm"`。登记机器需有可访问的 `/dev/kvm`，云主机还需支持嵌套虚拟化。来宾默认 3 GiB 内存、2 核、12 GiB 磁盘，另预留约 640 MiB 运行开销。KVM 使用独立 Linux 内核，Docker 共享宿主内核。
4. 先用「离线演示」验证本机 Docker、登记机器的 Docker 和 KVM。新建提交到 `POST /api/panel/vms/create`，使用 `name`、`mode`、`runtime_type`，远端加已登记的 `node_id`。仅 KVM 可加 `machine`，如 `{"memory":"3g","vcpus":2,"disk_gb":12}`。首次传包和引导可能需要数分钟。确认列表中的节点、运行形态和槽位编号正确，KVM 在就绪时应报告 `kvm_enabled=true`。核对 API 流式响应、用量、会话恢复、终端断开和停止后重启。
5. 原版模式 `native` 的「已就绪」只表示启动和完整性检查通过。请在槽位详情的「Claude Code 授权」中登录，或在该槽终端使用原版 Claude Code 登录。邮箱快捷登录要求新来宾镜像通过浏览器沙箱检查，详见 [槽内授权](../../terminal/kvm/README.md#槽内授权)。`deepseek` 模式还需提供 `upstream_key`，停止后重启须重新填写。只接入本人或已获明确授权的账户。

### 可选的客户端首字实测

在装有官方 Claude Code 的电脑上，从仓库根目录运行。使用自己的 HTTPS 地址，按提示在终端隐藏输入槽位 Key。每轮都会发送一条合成消息并消耗模型额度，测试不需要个人的历史对话。

```bash
python3 terminal/bench_claude.py --base-url https://panel.example.org/orbit --turns 3
```

默认在 CLI 启动时并行建连，超过 32 KiB 且压缩有效的请求用 gzip。加 `--plain` 可测关闭这两项优化后的结果。它们只影响这次测量，不修改客户端的日常配置。长测需显式使用 `--long --turns 2`，每轮上下文约 4.5 万 token，实际计量随模型和客户端版本变化。

首轮从启动 CLI 前计时，后续从写入本轮消息计时。`wire_text_ms` 是本地收到第一段非空白正文的时间，`client_text_ms` 是 CLI 给出第一段正文的时间，两者相减得到 `cli_delivery_ms`。首轮预连接和 CLI 启动可以重叠。工具输出计时、传输大小和校验结果，不输出 Key 和对话内容。

### 终端槽回收站

在 **虚拟机** 页以管理员身份打开 **终端槽回收站**。已停止且没有请求、工具或终端连接的槽，才能从操作菜单移入。首个保留编号、未确认停止或无法核对归属的槽会被拒绝。移入后该槽停止接单，原盘、登记号和 Key 绑定保留，不会释放磁盘空间。

1. 核对记录中的名称、原节点、运行方式和移入时间。缺少原归属证明的历史记录只能查看。
2. 恢复时网关复核当前 Key、用户归属和代理，控制器核对记录版本、原磁盘与停机状态。遇到 409 或未收到回执时先刷新列表，查明状态后再决定下一步。不要用同名新盘代替原盘。
3. 恢复成功后槽仍保持停机。停用的 Key 继续停用。检查节点和运行设置后再手动启动。原节点若还有回收记录，先处理这些记录，避免移除节点后丢失访问路径。

**成套备份**　先停止写入并核对所有槽已安全停机。保存 PostgreSQL 一致性备份、`state/slots` 和 `state/cluster-slots` 整个目录、原节点数据卷及控制器配置。这些文件可能含敏感信息，应限制访问。每个控制器目录下的 `control`、`retired/<槽号>.json`、`retired/<槽号>.archive/` 与登记记录的 `restored_revision` 一起决定可见状态。不要单独移动标记、手改归属或清空归档目录。

**升级和回滚**　网关、静态面板、控制器与客机镜像按同版发布。先在独立测试环境验证恢复后仍停机，确认无在途请求再切换。旧控制器无法识别新版恢复记录。回滚前核对数据兼容性，若需恢复快照，应将同一时间点的控制器、数据库和磁盘作为一组处理，不要直接用旧程序覆盖新状态。回收站只保留移入时仍存在的资源，无法重建已丢失的卷或凭据。

### 异常与回退

- 列表响应带 `x-terminal-cluster-unavailable: 1` 时仅显示本机槽。先检查第二个服务、独立端口和控制令牌，再查看节点连接状态。不要根据临时列表重新分配编号或删除卷。
- 镜像阶段失败时复核 `--verify`、目标可用磁盘、CLI 与 Engine API 版本。SSH 桥、节点 ID 或 Docker Engine 身份不符时先恢复原登记关系。不会自动改投其他机器或将 KVM 降级为 Docker。
- 备份前结束请求和交互终端，正常停槽。保留两个控制器的状态、命名空间、令牌、网关数据库和目标 Docker 命名卷。移除登记记录不会替你清空来宾磁盘。若需撤回对外入口，撤掉这套独立的 Nginx include，保留原有数据和配置。
- 仓库根目录运行 `python3 -IB -m unittest discover -s deploy/terminal-linux -p 'test_*.py' -v` 可离线验证归档、配置兼容及拒绝覆盖行为。真实 SSH、Docker 和硬件虚拟化需在部署机器单独验收。
