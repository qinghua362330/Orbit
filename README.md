<p align="center">
  <img src="web/public/favicon.svg" width="76" alt="Orbit">
</p>

# Orbit

**在一套面板里选机器、开 Claude Code 终端，再用这个槽的 API Key 调用它。**

Orbit 是 [vm2api](https://github.com/dofastted/vm2api) 的非商用 Fork。它沿用原项目的 Rust 网关、集群管理和槽位页面，为 Claude 加入了独立的终端运行环境。每个槽有自己的工作目录、会话、用量记录和密钥。原生模式下，登录和授权由槽内的官方 Claude Code 处理。

[Linux 部署](deploy/terminal-linux/README.md) · [接口能力](接口能力对照.md) · [与 vm2api 对照](能力核对.md) · [本机工具与 MCP](本机工具接入.md) · [Apple Silicon 本机版](终端槽说明.md) · [许可](LICENSE)

Orbit 2.0.284 对照 [vm2api 2.0.284](https://github.com/dofastted/vm2api/tree/43042b952c6d3c5aa1388c7cbe241d3612f43c1b)，配套 Codex 内核 0.5.34。详见[能力核对与验收边界](能力核对.md)和[离线复验步骤](tools/orbit-parity/README.md)。专用终端槽仍需原版 Claude Code，原项目的签名运行包需独立准备。

## 从哪里开始

1. 在 **集群 → 接入 VPS** 登记 Linux 主机，核对 SSH 主机指纹。只想试用时，直接用网关本机 Docker 即可。
2. 在 **虚拟机 → 创建槽位 → Claude Code** 选择目标节点和运行环境。选 KVM 时可以指定内存、vCPU 和磁盘大小。
3. 第一次建议选 **离线演示**，用模拟回复验证终端、流式传输、工具回填和用量记录。选择 **原生 Claude Code** 时，打开槽位详情的 **Claude Code 授权**，也可以在槽内终端使用官方客户端登录。
4. 在 **虚拟机 → Anthropic** 找到槽位。点 **详情** 打开终端，切换到 **接口** 选模型、复制地址和 Key，或在 **用量** 查看消耗、缓存读写和历史会话。槽就绪仅说明运行环境可用，模型访问权限以实际调用为准。

原生槽沿用原版的简明巡检、详细运维、方格树和行尾 **⋯** 菜单。运行中的原生槽会在列表和详情中显示订阅套餐，点 **刷新套餐** 可重新读取，已确认的 Max 倍率也会显示。点 **⋯ → 重新授权** 进入槽内授权，点 **⋯ → 探测用量** 查询官方客户端可见的订阅额度。**查看统计** 展示槽内请求、缓存和会话。进入 **设置 → Anthropic**，在 **探测** 页集中查看并刷新各槽额度，在 **遥测** 页单独或批量管理运行中的原生槽。管理员还可以暂停接单，等待已发出的工具完成后再维护。支持恢复的 Linux 控制器在 **虚拟机 → 全部** 和 **Anthropic** 提供独立的 **终端槽回收站**。恢复前会核对原绑定和磁盘，恢复后保持停机。

原生槽默认关闭非必要流量。主动刷新额度时，独立的官方客户端会联网读取订阅，仍关闭产品遥测、错误报告和反馈。详见[原生槽管理](终端槽说明.md#原生槽管理)。

![Orbit 创建槽位，可选节点、Docker 或 KVM、虚拟机规格及模型来源](docs/orbit/create-slot.png)

*界面示例使用模拟节点和演示数据。实际可用的选项由目标主机的预检结果决定。*

## 登录自己的 Claude Code

在槽位详情中打开 **Claude Code 授权**。支持邮箱登录的新槽会显示 **邮箱快捷登录**。

1. 填写本人的邮箱并请求登录邮件。等官方页面提示查收后再继续。
2. 粘贴本次邮件、其中的登录链接或六位验证码，确认登录。面板在本地提取一条登录信息。整封邮件不会上传。请勿把邮件或授权信息发到聊天、工单或公共仓库。
3. 槽内浏览器在同一会话中继续登录，由原版 CLI 换票和保存凭证。只有本次 CLI 正常退出并核实登录邮箱后，面板才显示完成。

官方页面可能需要本人同意或额外验证。这时请按面板提示在官方页面完成操作。旧镜像或不支持浏览器沙箱的环境仍可用 **手动授权**。实际可用性受服务提供方支持的地区和账号状态限制。详见 [授权流程和排查](terminal/kvm/README.md#槽内授权)。

## 选 Docker 还是 KVM

| | Docker 容器 | KVM 虚拟机 |
|---|---|---|
| 适合 | 快速启动、较低资源开销 | 需要独立 Linux 内核实例和磁盘的任务 |
| 默认部署位置 | 网关本机或已接入的 Linux 节点 | 有可用 `/dev/kvm` 的已接入 Linux 节点 |
| 隔离方式 | 独立容器和 HOME，与宿主共享内核 | 每槽一台 QEMU/KVM 来宾，单独的 qcow2、UUID、MAC 和磁盘序列号 |
| 启动检查 | 固定镜像、CPU 架构、原版 CLI 文件摘要 | 额外核对 KVM 硬件加速状态和来宾身份 |

Docker 和 KVM 都通过 Rust 终端运行固定版本的 Claude Code。KVM 使用容器封装 QEMU，目标节点也要运行 Docker。节点离线或硬件加速不可用时，创建会失败，Orbit 不会偷偷换节点或降级到软件模拟。独立虚拟机仍可能共享内核版本、宿主资源和出口 IP。

## 一个 API 请求如何执行

```text
客户端 ── 槽位 Key ──▶ Rust 网关 ──▶ 对应槽的控制器
                                      ├─ 本机 Docker
                                      └─ 已登记节点的 Docker 或 KVM
                                                  │
                                槽内 Rust PTY + 官方 Claude Code
                                                  │
                                    结构化事件、工具调用、用量
```

- **网页终端**用管理员会话和一次性票据连接该槽。API Key 只用于请求接口。
- **API 对话**使用 CLI 的结构化输入输出。网关按协议返回 JSON、SSE 或已启用的 Responses WebSocket 事件。新对话复用槽里的运行环境，独立分配会话和工作目录。
- **并发**默认每把 Key 一路。原生槽依据已生效的 Key、套餐和机器资源限制安排请求，当前前台执行上限为 12 路。同一会话依次处理。空白预热进程最多 4 个，内存紧张时先回收空闲进程。详见[排队和预热](终端槽说明.md#新对话会发生什么)。
- **续聊**优先复用会话进程。进程退出后，符合恢复条件的会话通过 `--resume` 继续。可用 `X-Session-ID` 指定会话，Responses 也支持 `previous_response_id`。进程复用和模型侧缓存命中是两个指标。
- **客户端自带历史**时，原生槽的 `/v1/messages` 先匹配已保存会话。没有指定内部 ID 且找不到匹配项时，可用本次提交的完整对话创建独立分支。响应头 `X-Orbit-History` 标明本轮采用的方式。详见[续聊和工具回填规则](终端槽说明.md#什么时候能找回上下文)。
- **排查首字延迟**时，按 `X-Request-ID` 查询本次用量，区分会话复用、进程初始化、首个内容块和首段正文。详见[首字耗时说明](终端槽说明.md#怎样看首字耗时)。
- **本机工具**由客户端按本机权限执行，再回传结果。Skill 内容和工具结果可能进入模型上下文。远端不会自动获得本机文件或 MCP 服务的访问权。

## 试一次请求

从 **接口** 复制不带 `/v1` 的服务地址到 `ORBIT_BASE_URL`，把本槽密钥放入 `ORBIT_API_KEY`。以下示例使用 Python 标准库，先检查槽状态，再发送一条消息。原生和 DeepSeek 模式可能产生上游用量。

```python
import json
import os
from urllib.request import Request, urlopen

base = os.environ["ORBIT_BASE_URL"].rstrip("/")
headers = {"x-api-key": os.environ["ORBIT_API_KEY"], "Content-Type": "application/json"}

def call(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = Request(base + path, data=data, headers=headers)
    with urlopen(request, timeout=120) as response:
        return json.load(response)

status = call("/v1/runtime")
print(status["state"], status["platform"], status["cli"])
if status["state"] == "ready":
    models = [row["id"] for row in call("/v1/models")["data"]]
    print("当前 Key 的模型", models)
    if not models:
        raise SystemExit("请检查槽的授权和 Key 的模型范围")
    model = next((m for m in models if m.startswith("claude-sonnet-")), models[0])
    reply = call("/v1/messages", {
        "model": model,
        "max_tokens": 128,
        "messages": [{"role": "user", "content": "用一句话介绍你自己。"}],
    })
    print(reply["content"])
```

| 客户端 | 接口 | SDK 的 Base URL |
|---|---|---|
| Anthropic Messages | `POST /v1/messages` | 服务地址 |
| OpenAI Chat Completions | `POST /v1/chat/completions` | 服务地址加 `/v1` |
| OpenAI Responses | `POST /v1/responses` 或 WebSocket 升级 `GET /v1/responses` | 服务地址加 `/v1` |
| 旧版文本补全 | `POST /v1/completions` | 服务地址加 `/v1` |
| Key 自助查询 | `GET /v1/me/quota`、`GET /v1/me/usage` | 使用当前槽的 Key |

原生槽在 Claude Code 预热时读取完整模型 ID。模型列表按当前槽和这把 Key 的范围筛选，保留旧客户端使用的 `sonnet`、`opus`、`haiku` 调用方式。使用原会话 ID 时沿用原来的模型名。需要换模型时，可新开对话，或通过 Messages 提交完整历史并省略旧会话 ID。

支持图片与 PDF 输入、部分工具与结构化输出。文件服务、批处理、部分高级参数和云端计费语义有差异。计数端点使用本地估算。具体字段、限制和用量口径见 [接口能力对照](接口能力对照.md)。

## 部署和维护

Linux 版从 [独立部署指南](deploy/terminal-linux/README.md) 开始。仅复制上游镜像无法得到 Orbit 的终端能力。网关、前端、控制器和来宾镜像应成套构建。仓库包含 CLI 的校验资料，官方程序由部署者通过授权渠道准备。维护时请备份数据库、控制器状态和各节点的槽位数据。

- [本机 Docker 运行约定](terminal/linux/README.md)
- [KVM 来宾与硬件检查](terminal/kvm/README.md)
- [Linux 服务模板和离线镜像准备](deploy/terminal-linux/)
- [项目源码分支](https://github.com/qinghua362330/Orbit/tree/orbit)

## 项目来源和使用范围

感谢 [vm2api](https://github.com/dofastted/vm2api) 贡献者。上游的版权声明和 [许可证全文](LICENSE) 保留在仓库中。仅供个人学习、研究、评估和非商用自建。商业使用需另获书面授权。请仅连接自己有权使用的主机和模型服务，遵守提供方的账号与使用条款。Orbit 是独立社区项目，与 Anthropic 无隶属关系。
