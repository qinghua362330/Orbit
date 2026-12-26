# Orbit 的 KVM 终端槽

选定的 Linux x86_64 节点用一个受限 Docker 容器管理一台 QEMU 虚拟机。来宾运行自己的 Linux 内核、systemd、原版 Claude Code 和 Rust PTY。Docker 容器只负责启动、转发和关机。每个槽使用单独的命名卷，禁止多个槽共享一个卷。

```text
Orbit 控制器
 ├─ 管理管道 ─────── orbit-guest native ─── SSH ── gateway.py --managed
 ├─ API 字节流 ───── orbit-guest relay ──── 常驻 SSH 转发 ── 来宾回环 8787
 └─ 管理员 Rust PTY ─ orbit-guest attach ─── SSH TTY ── attach.py ── 官方 Claude Code
```

`native` 模式的用户在来宾的「终端」里直接登录原版客户端。登录配置保存在该槽的来宾 HOME。终端与 API 共享该 HOME，分别维护对话。API 继续使用既有的会话恢复、计量和调用端工具通道。面板生成的用户 Key 由网关校验，控制管道只使用独立的槽内通信凭证。

槽位详情里的「槽内自动登录」把授权也放在同一个来宾里完成：只填账号邮箱，来宾自己运行 `claude auth login --email`，并用来宾自己的 Chromium 打开它打印的授权链接。浏览器以有界面方式运行在 Xvfb 上（不用无头模式），语言和时区取来宾自己的设置，流量经一个只监听 127.0.0.1 的桥接到该槽绑定的出口（SOCKS5 带认证并远程解析域名，或 HTTP 代理），因此从请求邮件到完成授权都是同一个出口。邮件里的链接或验证码粘贴回来后由同一个浏览器会话继续，取得的 `code#state` 交给仍在等待的原版 CLI，凭证同样写在来宾 HOME。为此镜像额外安装 `chromium` 与 `xvfb`（安装后约 450 MB，来宾磁盘基准镜像为 3 GiB，运行时补 500 MB 左右内存即可）。容器（linux/cluster）镜像没有浏览器，那里只提示「此槽的镜像不支持浏览器登录」。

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
