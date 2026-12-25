<!--
请将改动提交到 qinghua362330/Orbit 的 orbit 分支。main 保留原版本。
提交前请检查变更文件，不要包含部署配置、密钥、登录文件、官方 CLI 或虚拟机磁盘。

Target the orbit branch of qinghua362330/Orbit. Leave main unchanged.
Exclude credentials, machine state, private images and the official CLI binary.
-->

## 问题与结果

<!-- 改之前是什么行为，改之后是什么行为。关联 issue 写 `Fixes #1234`。 -->

## 实现

<!-- 关键改动与取舍，不必逐文件罗列。涉及协议、数据库迁移或兼容性时写明。 -->

## 验证

<!--
写实际跑过的命令和结果。按改动范围选择检查。

- 终端与放置逻辑可在 terminal/ 下运行 `python3 -B -m unittest test_run test_linux_worker test_cluster_worker kvm.test_runner`
- 后端 `npm run test:repo` 与本次改动涉及的 `cargo test`
- 前端 `pnpm -C web test:ci`、TypeScript 检查与生产构建
- 改动文件的格式检查（方法见 docs/FORMAT.md）

没跑的项写明原因。不要靠重试或忽略失败制造绿灯。
-->
