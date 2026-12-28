# 在本机复验 Orbit 与 vm2api 的差异

这里用同一份合成输入分别执行上游公开代码和 Orbit 适配器。参照版本固定为 [vm2api 651274d](https://github.com/dofastted/vm2api/tree/651274d221e6e48b2ad1d889f1985aaddc27dc3f)。[能力核对](../../能力核对.md)列出验证范围。

## 1. 核对接口清单

从 Orbit 仓库根目录执行。`UPSTREAM` 指到含上述完整 Git 对象的本地仓库。如果 Orbit 的 Git 历史里已有该提交，可省略 `--upstream`。源码压缩包本身不含 Git 历史。

```sh
python3 -IB tools/orbit-parity/test_route_matrix.py
python3 -IB tools/orbit-parity/route_matrix.py --upstream "$UPSTREAM"
```

检查程序读取上游 `contracts/routes.json` 和扩展，逐项核对 HTTP 方法、路径、别名归属、分组和启用条件。任意条目消失、被替换或被重复声明都会以非零状态结束。输出给出增量、各组数量和本地清单摘要。它只能证明接口声明保留。运行时还需执行第 3 节。

## 2. 对照 Messages、工具和 Responses WebSocket

准备 Python 3.11 或更新版本、Git、项目锁定的 Rust 工具链和两个版本的 Cargo 离线依赖。请在可写入临时文件、允许本机回环连接的隔离环境中运行，关闭外部网络。无需登录模型服务。

```sh
work="$(mktemp -d)"
python3 -IB tools/orbit-parity/verify.py --upstream "$UPSTREAM" --out "$work/result"
```

`--out` 必须是工作树之外尚不存在的目录。仅检查基线导出和测试代码可加 `--prepare-only`，此时不会生成通过标记。若环境已有 `CARGO_TARGET_DIR`，本分支的网关测试会复用它。上游默认在本次结果目录内编译。多次运行可以用 `--upstream-target` 指向受信任的原版专用 Cargo 缓存，须在两个工作树外，且与 Orbit 的构建目录分开。

| 产物 | 如何判断 |
| --- | --- |
| `vm2api/` | 从固定 Git 对象导出的构建输入，加上测试入口。原仓库保持不动。上游尾部工具 ID 提取函数另做字节摘要核验 |
| `messages/orbit-comparison.csv` | 每行给出一个输入、上游分支和流式开关组合，列出解析、回填和内容位置差异 |
| `messages/orbit-comparison.jsonl` | 逐行结构化证据，适合定位某个异常组合 |
| `messages/orbit-summary.json` | 必须有 68 个案例和 272 行，常规样例的拒绝及目标字段差异为空，异常案例须满足各自的拒绝条件 |
| `verified.json` | 仅在上游构造器、WebSocket 解码、网关 12 个指定用例全部成功后写入，含参与检查的源码摘要。`live_provider` 恒为 `false` |

`matrix.rs` 调用上游的公开 Rust 构造器，`compare.py` 在隔离的 Python 进程检查本分支请求和预占用逻辑。它不向真实模型发送内容，也不会执行工具。`ws_fixture.py` 提取对应源码构建测试，普通请求和 Codex 窗口逐值比较，终端入口另核对默认 `generate=true` 归一化与异常帧。检查包含真实 TCP 升级的 Rust 测试。网关用例按完整测试名逐一确认，避免筛选到零个测试时误判成功。

## 3. 核对运行中的网关

在一次性 Linux 环境构建 `kin-gateway`。有 Docker 的隔离验收机可沿用上游脚本，需提前准备 PostgreSQL 18、Redis 8 镜像与 Node 依赖。脚本会启动并回收临时容器，只应在专用测试机运行。

```sh
cargo build --locked --offline -p gateway-bin --bin kin-gateway
GATEWAY_BIN="$PWD/target/debug/kin-gateway" bash tools/ci/route-ownership/ci.sh
```

若设置了 `CARGO_TARGET_DIR`，将上面的路径改为该目录下的 `debug/kin-gateway`。无 Docker 时，可在隔离网络内启动同版本的空数据库和 Redis，设置 `GATEWAY_BIN`、`DATABASE_URL`、`REDIS_URL`、`PROBE_KEY` 和 `PROBE_SECRET`，依次执行 `bash tools/ci/route-ownership/run.sh default`、`all` 和 `node`。只用临时数据库和合成测试密钥，脚本会写入测试数据。绝不能指向在线网关或用户数据库。

原版脚本检查已声明的路由是否误入通用 404，还测试未知路径和已废弃控制面模式。权限校验、参数校验或未配置服务返回的拒绝不代表业务调用成功。

## 4. 核对回收站、订阅与 SDK

Linux 上给 `VM2API_TEST_PG_URL` 配置一次性、仅回环可达的 PostgreSQL 数据库，确保有 Python 3.11 以上及完整源码。下面的忽略用例会启动临时控制器，用测试盘和合成账号验证恢复、重复提交及所有权。默认工作区测试会跳过该用例。

```sh
cargo test --locked --offline --workspace --lib -- \
  terminal_slots::trash::loopback::linux_panel_controller_roundtrip \
  --ignored --exact --nocapture
```

用量与结算另按 [quota-pg.sh](../ci/quota-pg.sh) 的环境说明准备专用 PostgreSQL 和两个独立的 Redis 实例。再执行 `bash tools/ci/quota-pg.sh`。

[SDK 联测](../../terminal/slot/sdk_check.py) 需要可运行的原版 CLI，以及安装了 `anthropic==2.25.0` 和 `openai==3.76.1` 的测试环境。只在独立临时 HOME 中运行，不继承真实密钥、代理或项目配置。网络仅允许回环，模型响应由测试服务合成。

```sh
python3 -IB terminal/slot/sdk_check.py
```

这些测试不包含非公开运行包、第三方登录、真实硬件虚拟化、线上额度扣减或真实模型首字时间。

## 5. 对比两套正在运行的 HTTP 网关

[http_matrix.py](http_matrix.py) 会分别启动两个真实网关，向它们发送相同的合成请求。需要在**只有 lo 接口的 Linux 测试网络命名空间**中运行，PostgreSQL、Redis 也在该空间。请预先准备两个空的临时数据库、两个独立的 Redis DB、`psql`、Node 和项目依赖。脚本会在空库里执行迁移并创建临时管理员和测试 Key。

| 环境变量 | 取值约束 |
| --- | --- |
| `GATEWAY_BIN` | 从本分支构建的 `kin-gateway` |
| `UPSTREAM_GATEWAY_BIN` | 从上游固定提交独立构建的 `kin-gateway`，使用同一 Rust 工具链及同一编译参数 |
| `DATABASE_URL`、`UPSTREAM_DATABASE_URL` | 各自指向一个全新空库。只接受 `127.0.0.1`、显式端口和 `orbit_chain_` 加 12 位小写十六进制的库名，不接受参数或外部主机 |
| `REDIS_URL`、`UPSTREAM_REDIS_URL` | 各自指向一个独立临时 DB，格式为 `redis://127.0.0.1:端口/编号` |

```sh
python3 -IB tools/orbit-parity/http_matrix.py "$work/http.json"
```

两端使用同一份配置和同样的面板突发请求上限 1024。测试会检查上游两个清单的摘要，对 652 个方法和路径组合沿用原版 `probe.py` 的普通 Key 和空参数请求。WS 条目在这一步只用 GET。另用临时管理员读取 148 个面板路径，再发送两条使用相同中文输入的有效计数请求。额外比较两个带状态的场景、两项诊断、八项备份操作、四项价格目录读写和两项入账后读取，合计 820 项。

- 在发送可能入账的请求前先读取 `/v1/me/usage`、仪表盘和面板用量页。等待个人用量产生记录后，对仪表盘和用量页用 `?refresh=1` 强制读取，要求请求总数大于零，账号数、请求数、输入、输出和读写缓存的 token 数相符。两套网关各自核对完毕后，还会交叉比对这些数字。超时会使测试失败。
- 通过 `VM2API_MODELS_DEV_URL` 接入只监听回环的合成价格源。先核对启动时的 503 错误，再切换到成功响应并主动同步。核对一条模型的上下文长度、输入和输出价格。第二次中断后，页面仍须保留第一次成功的时间、完整模型行及价格，同时报告新错误。
- 在管理接口读取当前调度配置，修改队列上限和超时，等运行态读回新值，再写回原值并验证。每个阶段都要成功。
- 等待启动约 5 秒后的自动备份任务，确认只出现一份成功的自动备份。再通过临时管理接口查看并暂停备份计划，手动创建一份备份。列表中只允许存在匹配的自动、手动两条记录。两次下载都在内存流式核对长度、gzip 文件头和 SHA-256。最后恢复备份计划并核对设置。仅验证本机测试库，未覆盖从备份还原磁盘。上游公开网关未将 `KIN_BACKUP_DISABLED` 传给备份服务，本测试直接使用面板的配置接口。
- 在回环网络触发代理探测和地理位置探测，核对外网不可用时的状态。此处 200 只表示诊断接口响应成功。没有使用任何真实代理。
- 首次登录与管理员创建可能并行。代理探测、数据库统计和价格同步也在后台写入。`stages` 保留这四个接口在首次读取时的结构摘要和待填字段。随后两端各重新登录一次，等相应的后台任务写入预期结果再作对照。缺失字段、HTTP 异常、超过 105 秒仍为空都将导致失败。

检查项包含 HTTP 状态、媒体类型、嵌套 JSON 的字段和类型、稳定的错误类型与错误码、计数结果和调度设置的关键值。结构对比将整数和小数统一按 JSON 数字处理，另记表示差异。数组比较出现过的结构，不比较顺序和重复次数。非 JSON 正文只检查分类。响应全文、令牌、动态时间和服务日志不进报告。清单、网关 SHA-256 和逐项结果可用于定位回归。任意目标字段不同即以非零状态结束。两端都拒绝的请求只表示拒绝行为一致。

## 6. 双端 Claude Code 与真实 WebSocket 联测

[loopback_chain.py](loopback_chain.py) 使用第 5 节的 Orbit 侧三个变量，**另建空数据库**，测试环境同样只允许回环。还需要与 [官方程序锁定信息](../../terminal/slot/official.py) 匹配的 `claude` 在 PATH 中、本机编译的 `terminal/slot/kin-terminal-guest`，以及测试 Python 环境中的 `websocket-client==1.8.0`。这些二进制和可选依赖不随源码包分发。

```sh
python3 -IB tools/orbit-parity/loopback_chain.py
```

测试在临时 HOME 中使用真实 Rust 网关、Python 控制器、Rust 终端、客户端和槽内原版 CLI，虚拟机开机和网络端点由本地测试服务替代。模型只返回合成数据。测试在未登录环境中打开原生历史匹配策略，保持模型地址固定在回环。原生路径检查三轮对话和一次工具回填对应同一会话，顺序须为 `new → warm → tool → warm`。演示路径另用临时 Skill 触发只读 MCP，验证随机结果与执行次数。WebSocket 连接先预存输入，再验证工具错配后仍能用正确 ID 回填和续问。

临时数据库和 Redis DB 由测试环境管理。测试程序不会删除数据库或清理其他服务。重新运行请使用新的空库。

## 7. 单网关和双网关并发入账

[dispatch_check.py](dispatch_check.py) 在**只有回环的 Linux 测试网络**中启动本地 [合成模型](../../terminal/slot/mock_model.py)。它调用原版随仓库公开的两项调度实验，不需要登录。它覆盖普通 JSON 和 SSE，不能替代上游独立的 `cli-replay` 语料测试。

先在工作区构建 `cargo test --locked --offline --workspace --test e2e_gateway_integration --no-run`。将 `DISPATCH_TEST_BIN` 设为输出中 `e2e_gateway_integration-<16 位摘要>` 测试程序的绝对路径。临时环境内另需 `psql`、`redis-cli`、空的 PostgreSQL 数据库和两个全新的 Redis 实例。Redis 需开启 AOF、`appendfsync always` 和 `noeviction`。由外层隔离测试环境负责创建与释放。下例端口和库名仅用于本地临时环境。

```sh
export VM2API_TEST_PG_URL=postgresql://postgres@127.0.0.1:55439/orbit_dispatch_76543210abcd
export VM2API_TEST_REDIS_URL=redis://127.0.0.1:56379/0
export VM2API_TEST_REDIS_STATE_URL=redis://127.0.0.1:56380/0
python3 -IB tools/orbit-parity/dispatch_check.py
```

每种模式各计 30 次预热和 84 次测量。单网关检查关键计时顺序。双网关分别使用分开的本地容量和共享的 Redis 容量，检查租约唯一、请求与上游关联、配额释放。共享模式还要求每条测量请求只获一次许可。测试程序按以下字段区分异步入账的两个时点。

- `at_last_response` 为最后一个响应结束时的抽样。`holds` 是仍在占用的额度，`missing` 依次为尚未写入的计费操作、用量记录和请求尝试数量。单网关没有这个抽样。
- `settled` 是 Rust 用例确认排空后的最终结果。每种模式的请求数、额度扣减次数和成功用量行数应均为 114，输入输出分别为 1,140 和 342 个合成 token。还需校验 Key 的汇总值与日志一致。`settlement_wait_us` 是上述排空和验证耗时，不能当作模型首字时间。

可另运行 `python3 -IB -m unittest discover -s tools/orbit-parity`，用故意破坏的输入验证脚本确实能识别漏记、重复和错配。

## 8. 同一请求走三条链路

[wire_chain.py](wire_chain.py) 分别启动上游公开网关、Orbit 普通网关与 Orbit 原生槽。前两者从管理接口新建合成上游、池和限池 Key，第三者使用临时工作进程与官方 CLI。三个实例都连接同一个回环合成模型。每条路径的模型输入都单独检查，不记录用户数据。

沿用第 5、6 节的隔离环境、可执行文件和数据库命名约束。每轮准备三套全新的空库。前两套按第 5 节配置，第三套用 `NATIVE_DATABASE_URL` 和 `NATIVE_REDIS_URL`。两个 Orbit 实例用同一个文件。

```sh
export NATIVE_GATEWAY_BIN="$GATEWAY_BIN"
python3 -IB tools/orbit-parity/wire_chain.py "$work/wire.json"
```

- 每条路径发 96 次请求，覆盖 `/v1` 及短路径、Messages、Chat、Responses、旧式补全、JSON、SSE、用量开关、单工具和顺序或倒序交回的双工具。每个请求必须恰有一次合成模型调用。每条路径核验 60 份工具结果与调用的对应关系。
- 对普通网关记录新池从创建到首次可列模型的时间。上游公开版只在模型列表返回 `pool_forbidden` 时允许等至多 5 秒，记录失败次数。Orbit 必须第一次即可读取。三条路径均不重试推理。
- 比较时对时间和动态 ID 做归一化，仍检查 ID 引用关系。原生 Responses 若附带调用方工具和选择配置，先逐项核对声明，把核对数量保留在 `catalog_fields`。所有响应字段都参与摘要比较，包括工具目录。只规范时间戳与生成的标识引用。
- `differences` 非空时脚本写完报告后以非零状态退出。`matches_separate_forward_run` 仅标出倒序回填与另一组顺序回填完全相符的情形，方便定位官方 CLI 的重排。这些行仍是差异项。`verified_tool_results` 计的是配对正确的结果数量。不要把 HTTP 200、工具配对正确和整条响应一致混在一起。

## 9. 新建池、面板登录和并发修改

下面三条命令分别从空库启动。沿用第 5 节的隔离网络与环境变量，每次调用前换一套未使用的数据库及 Redis DB。全部使用脚本生成的合成管理员和 Key，无需现有账户。

```sh
python3 -IB tools/orbit-parity/wire_chain.py --activation-only
python3 -IB tools/orbit-parity/login_latency.py "$work/login.json"
python3 -IB tools/orbit-parity/panel_edits.py "$work/edits.json"
```

- 第一条只用 Orbit 一侧。记录首次登录、创建合成渠道、新建池、签发 Key 和查询模型列表的分段时间。首次查询必须成功，建池时出现 `pool_activation_pending` 也会判失败。只查询列表，不发送推理请求。
- 第二条依次启动 vm2api 与 Orbit 两份构建，固定各有一个 I/O 工作线程。先等管理员在空库初始化完毕，再对照三组空闲读取与登录期间的读取。`read_during_login` 表示请求发出时登录尚未结束。`read_finished_before_login` 表示读请求完成时登录仍在处理。应在同一机器上使用相同编译配置。此处计时包括回环网络、解析和鉴权，不能推断真实模型延迟。
- 第三条只用 Orbit。创建一次性普通用户，先用顺序修改确认可读回并发和建槽上限，再重叠两次管理员修改。旧版本提交如遇冲突应返回 `409 user_changed`，已保存的额度不得丢失。最后重新修改测试用户的密码，用新值登录并核对登录时间。该冲突属于用户管理接口，和推理工具回填的 409 分开统计。
