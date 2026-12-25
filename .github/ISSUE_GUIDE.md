# Orbit 问题反馈

请先确认使用的是 [Orbit 的 orbit 分支](https://github.com/qinghua362330/Orbit/tree/orbit)。Orbit 基于上游 vm2api 开发，两个项目的安装和升级方式不同。

1. 写明提交版本。使用 Git 安装时，在仓库内运行 `git rev-parse --short HEAD`。使用源码压缩包时，提供下载页面和日期。
2. 说明运行环境。Apple Silicon Mac 版只在本机运行虚拟机。Linux 版请注明槽位在网关本机还是已登记的节点上，用的是 Docker 还是 KVM。问题涉及 KVM 时，附上预检结果中的失败项。
3. 写下最少的复现步骤、预期结果和实际结果。可附上 HTTP 状态码、错误代码和脱敏后的简短报错。请勿粘贴整份运行日志。

Issue 对所有人可见。请遮盖域名、IP、邮箱、用户名、请求正文、密钥和登录信息。不要上传 `.env`、`local.json`、`config/`、`state/`、数据库、磁盘、镜像或会话目录。安全问题请勿在公开 Issue 中披露可利用的细节。

[Linux 部署](../deploy/terminal-linux/README.md) · [Mac 本机使用](../终端槽说明.md) · [接口范围](../接口能力对照.md)
