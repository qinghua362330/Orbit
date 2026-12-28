# Orbit 的 KVM 终端槽

选定的 Linux x86_64 节点用一个受限 Docker 容器管理一台 QEMU 虚拟机。来宾运行自己的 Linux 内核、systemd、原版 Claude Code 和 Rust PTY。Docker 容器只负责启动、转发和关机。每个槽使用单独的命名卷，禁止多个槽共享一个卷。

```text
Orbit 控制器
 ├─ 管理管道 ─────── orbit-guest native ─── SSH ── gateway.py --managed
 ├─ API 字节流 ───── orbit-guest relay ──── 常驻 SSH 转发 ── 来宾回环 8787
 └─ 管理员 Rust PTY ─ orbit-guest attach ─── SSH TTY ── attach.py ── 官方 Claude Code
```

`native` 模式的用户在来宾的「终端」里直接登录原版客户端。登录配置保存在该槽的来宾 HOME。终端与 API 共享该 HOME，分别维护对话。API 继续使用既有的会话恢复、计量和调用端工具通道。面板生成的用户 Key 由网关校验，控制管道只使用独立的槽内通信凭证。

## 已登录但终端提示 UnsupportedProxyProtocol

[Claude Code 的代理配置](https://code.claude.com/docs/en/network-config)支持 HTTP 和 HTTPS 代理，不能直接使用 SOCKS。面板显示已登录只代表 CLI 能识别本地账号。

使用 SOCKS5 或 SOCKS5H 的原生槽通过私有 HTTP CONNECT 端点访问 Claude 服务。原代理负责解析目标域名并建立连接，TLS 仍由客户端处理。端点仅允许预设的 Claude 服务和登录目标使用 443 端口。代理不可用时请求失败，不会改成直连。浏览器的目标范围保持独立。

- KVM 的包装进程只在本槽容器回环地址上监听。来宾通过 QEMU 用户网络的 `10.0.2.2` 访问该端点。更新包装镜像后，使用原盘重启即可生效。
- Docker 的槽内网关在 `127.0.0.1` 提供相同功能。终端、登录和常驻会话使用同一端点。原始 SOCKS 地址通过校验后的私有控制管道传入。
- 首次升级请先关闭使用中的终端，保留原出口和磁盘。槽就绪后打开「终端」，旧窗口如已断开，点击「重新打开」。无需为解决此错误退出登录或删除槽。

## 槽内授权

Docker 和 KVM 使用同一个管理入口。只有原生槽接受授权请求。管理面板需要管理员会话，普通推理 Key 无法发起登录。请用 HTTPS 访问面板，关闭代理、网关和监控系统针对登录接口的请求体记录。

- **邮箱快捷登录**。原版 CLI 在来宾中创建本次 OAuth 请求。槽内 Chromium 打开官方页面，按本人指示填写邮箱。页面进入查收邮件步骤后，面板才开放粘贴框。面板只提交识别出的单个登录链接或验证码，登录信息会经管理网关和控制器转发到对应槽。该槽的浏览器在同一临时会话的新标签中打开链接，保留发起登录的页面。若得到与本次登录匹配的官方回调，回调直接交给本次 CLI。核实登录成功后，网关自动更换登录前启动的空白预热进程。进行中的对话和等待工具回填的进程保持原状。
- **手动授权**。用户用自己的浏览器打开官方页面，完成登录后把完整回调链接或 `code#state` 粘贴到面板。此时网页访问使用用户的网络，CLI 换票在槽内完成。单独的邮箱验证码不能当作 OAuth 回调。遇到本人确认、人机验证或无法识别的页面，自动步骤停止。若官方明确提示当前地区不可用，本次流程结束。
- **凭证保护**。CLI 已登录或无法确定状态时，不开始新授权。每次操作绑定槽和本次尝试，30 分钟后过期，官方链接可能更早失效。提交给 CLI 前可以取消，提交后需等待核对。若账号不符或无法核实，槽会暂停接受新 API 请求。请在该槽终端运行 `claude auth status` 检查，确认需要退出时自行运行 `claude auth logout`，再回面板刷新。授权由官方 CLI 完成，凭证留在槽内。
- **套餐识别**。运行中的原生槽优先读取官方 CLI 的登录状态。若已确认第一方登录且缺少套餐或 Max 倍率，槽内程序会核对本地订阅字段。套餐接口不返回凭证、邮箱或组织标识。
- **浏览器条件**。新 Linux 镜像内置 Chromium，首次探测时要求普通用户、进程沙箱及 Seccomp-BPF。浏览器使用私有临时目录、匿名控制管道和限定目标的回环 HTTPS 隧道。已绑定出口的槽不会在配置损坏或缺失时改成直连。Docker 的内核策略可能不允许浏览器沙箱，此时保留手动入口。不要为此给容器提权或关闭沙箱。
- **升级边界**。新 KVM 镜像的基础盘为 3 GiB。已有 KVM 卷沿用原来宾系统，替换包装镜像不会为旧卷安装浏览器。旧服务的手动回调协议继续可用。请勿为了启用邮箱登录而删除原槽或重建数据卷。

### 无账号验证

在仓库根目录执行以下测试。第一组使用模拟 CLI 和登录页。第二组在明确指定浏览器后使用真实 Chromium 运行内存中的测试页面，网络代理指向不可用的回环端口。测试不会投递邮件或向外部服务发送验证码。

```sh
(cd terminal && python3 -B -m unittest test_worker test_linux_worker test_cluster_worker kvm.test_runner)
(cd terminal/slot && python3 -B -m unittest test_browserlogin)
(cd terminal/slot && ORBIT_TEST_CHROMIUM=/usr/bin/chromium python3 -B -m unittest test_signin_chromium)
```

## 构建

将下列文件复制到专用构建目录。原版 Claude Code、用户配置、登录文件、宿主密钥和磁盘均不作为源码提交。含有原版程序的成品镜像仅在获授权的节点上私有使用。

- `kvm/` 目录，包含 Dockerfile 及其 dockerignore。
- `slot/` 下的运行时 Python 模块。
- `slot/kin-terminal-guest`，由 `terminal/rust-guest/Cargo.toml` 构建的 Linux x86_64 可执行文件。
- `slot/claude`，与 `slot/official.py` 固定版本和 Linux x64 摘要一致的原版程序。按 `terminal/verify_release.py` 核对官方签名清单，再放入构建上下文。

在构建目录执行。第一行可选，只下载和安装构建依赖。其余构建阶段不需要槽位凭证。

```sh
docker build --target prewarm -f kvm/Dockerfile -t orbit-kvm-prewarm .
docker build -f kvm/Dockerfile -t orbit-terminal-kvm:local .
docker image inspect --format '{{.Id}}' orbit-terminal-kvm:local
```

镜像标签为 `vm2api.terminal.kvm=1`。建议控制器使用完整镜像 ID。首次启动将压缩的 qcow2、内核和 initrd 一起复制到卷内，再扩大来宾文件系统。该副本独立于构建缓存和旧镜像。复制优先使用文件系统 reflink，文件系统不支持时会执行普通拷贝。宿主需预留与来宾写入量相符的物理空间。

## 给已有 KVM 槽更新 Orbit

原卷上的 `/dev/vda` 保存来宾系统、Claude Code、登录信息和会话。包装镜像额外提供一个 16 MiB 的只读应用盘 `/dev/vdb`，仅包含 Orbit 适配层和 Rust 终端程序。开机时 systemd 在启动私有 SSH 服务前将其挂载到 `/opt/orbit`。QEMU 和来宾均以只读方式使用应用盘。该挂载依赖 [systemd 254 起提供的 systemd.mount-extra](https://www.freedesktop.org/software/systemd/man/latest/systemd-fstab-generator.html)，仓库的 Debian trixie 来宾满足这一条件。

升级时先等请求结束、关闭终端，再用新包装镜像和原卷重启。核对槽的设备信息和登录状态，并用该槽的 Key 查询 `/v1/models`。如需回退，正常关机后用先前的包装镜像挂回原卷。整个过程保留原卷里的应用文件、内核、原版 CLI 和数据。更新来宾操作系统或 CLI 需要另行安排。

## 控制器契约

默认入口是 `/usr/local/bin/orbit-guest`，只允许下列动作。创建时附加一个独立参数 `native`、`demo` 或 `deepseek`，保持标准输入打开，禁止分配 TTY。

| 环境变量 | 约束 |
| --- | --- |
| `ORBIT_VM_UUID` | 按槽生成并持久化的小写标准 UUID，对应 QEMU 的 SMBIOS UUID |
| `ORBIT_VM_MAC` | 槽内唯一的本地管理单播 MAC，如 `02:…` |
| `ORBIT_VM_SERIAL` | 1 至 20 位，首位为字母或数字，后续可使用字母、数字、点、下划线或连字符 |
| `ORBIT_VM_CPUS` | 1 至 128 个 vCPU |
| `ORBIT_VM_RAM_MIB` | 512 至 1048576 MiB，实际还受节点和容器资源限制 |
| `ORBIT_VM_DISK_GB` | 3 至 65535 GiB，创建后固定 |

控制器应在节点上为每槽指定以下容器选项，并设置内存上限为来宾内存加 QEMU 运行开销。示例中的变量应由控制器提供。

```sh
docker run -i --init --read-only --stop-timeout 60 \
  --device /dev/kvm:/dev/kvm:rw \
  --cap-drop ALL --cap-add CHOWN --cap-add SETUID --cap-add SETGID --cap-add KILL \
  --security-opt no-new-privileges \
  --mount "type=volume,source=$SLOT_VOLUME,target=/vm" \
  --tmpfs /run:rw,nosuid,nodev,size=128m \
  --tmpfs /tmp:rw,nosuid,nodev,size=128m \
  --network none \
  -e ORBIT_VM_UUID -e ORBIT_VM_MAC -e ORBIT_VM_SERIAL \
  -e ORBIT_VM_CPUS -e ORBIT_VM_RAM_MIB -e ORBIT_VM_DISK_GB \
  "$IMAGE_ID" demo
```

- 离线演示必须使用 `--network none`，QEMU 同时限制来宾外联。演示模式仍运行原版 CLI，由已有的本机模拟模型返回结果。
- 原版或 DeepSeek 模式使用选定节点上隔离的 Docker bridge，按节点策略限制对宿主、私有网段和云元数据服务的访问。不要使用 host 网络、发布端口、映射 Docker 套接字或挂载任何个人 HOME。
- 初始进程以 root 创建私有子目录并打开 `/dev/kvm`，随后永久降到 UID/GID 32272。给 docker-init 保留的 KILL 能力用于转发停机信号，降权后的运行器不再持有该能力。来宾 SSH 只允许非特权用户 `slot`，UID 32271。运行器不修改宿主设备权限。缺少 KVM 或打开设备失败会阻止启动。
- QEMU 只使用 KVM，启动时暂停 vCPU。控制器必须先收到 `@orbit:kvm-enabled`。该标记要求 QMP 的 `query-kvm` 同时报告 `present` 与 `enabled`，随后才执行 `cont`。没有软件模拟回退。
- 包装进程每次启动生成临时 SSH 身份，公钥通过 QEMU fw_cfg 注入。来宾另外生成临时 SSH 主机密钥，经该次启动独享的串口回传公钥，包装器据此严格核验来宾身份。容器只在 `127.0.0.1:12222` 接受 SSH。未提供宿主或来宾的通用 shell。
- 来宾设备信息通过核验后，标准输出依次返回 CLI 版本、`@slot:verified <sha256>`、`@slot:config`。控制器核对固定版本和摘要后，按现有 `fleet.Machine` 契约向标准输入写入一行 JSON，包含 `client_key` 和可选的 `upstream_key`。收到 `@slot:ready` 代表槽内接口已启动，账号登录需由客户端完成。禁止将任何 Key 写入 Docker 参数、环境变量或日志。

## 访问与关机

只对已核验归属的完整容器 ID 执行命令。下列命令由控制器调用，终端关联一次性管理员票据和随机生成的 32 位小写十六进制租约。

```sh
docker exec "$CID" /usr/local/bin/orbit-guest verify
docker exec -i "$CID" /usr/local/bin/orbit-guest relay
docker exec -it -e ORBIT_PTY_LEASE="$LEASE" "$CID" /usr/local/bin/orbit-guest attach
docker exec -e ORBIT_PTY_LEASE="$LEASE" "$CID" /usr/local/bin/orbit-guest detach
```

- `verify` 重新查询 QMP，并核对来宾 Linux 实际读取的 UUID、网卡地址和磁盘序列号。公开 JSON 仅含 `kvm`、`qmp`、`boot_id`、`uuid`、`mac` 和 `serial`。
- `relay` 只传原始 HTTP 字节，禁止分配 TTY。每个连接可复用，转发端不会重新提交任何请求。
- `attach` 只打开来宾 `attach.py`。控制器必须在连接结束的清理分支里使用同一份租约执行 `detach`，即使启动过程中断也要执行。撤销先于连接到达时同样生效。
- 确认没有活动请求或终端后，关闭管理进程的标准输入。来宾先关闭 API 与会话记账，再由 QMP 发送 ACPI 电源事件，正常卸载磁盘。控制器应等待进程结束，建议预留 60 秒。退出码 137 表示未确认正常关机，需要检查磁盘和会话状态。
- 重启使用原卷、原模式、原 UUID、MAC、磁盘序列号和磁盘大小。允许调整 CPU 和内存。卷不匹配、目录不完整或被另一进程占用时拒绝启动。运行器不会删除旧卷，更新包装镜像也不会覆盖既有来宾内核或 CLI。升级既有来宾前应单独安排备份与迁移。

## 验收

在 `terminal/` 下运行离线测试，无需 Docker 或账号。

```sh
python3 -IB -m unittest discover -s kvm -p 'test_*.py' -v
```

实机验收应至少创建两个独立的离线演示槽，检查每个槽的 `verify` 结果。两个槽的 UUID、MAC、serial 和 boot_id 都应不同。正常关机再启动同一槽后，前三项保持不变，boot_id 改变，先前的历史记录仍可读取。还应验证无 KVM 时无法新建、终端断开后租约被回收、流式与非流式请求均可完成。离线测试只验证运行器逻辑和通信协议，实机结果以目标节点为准。
