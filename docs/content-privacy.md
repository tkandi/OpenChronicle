# 内容脱敏与私有检测服务

## 配置与数据边界

在已有的 `[capture]` 表中配置以下字段。默认关闭。启用前先准备独立的检测服务、密钥和故障监控。

```toml
[capture]
content_privacy_enabled = false
content_privacy_timeout_seconds = 30.0
content_privacy_retention_hours = 24
content_privacy_endpoint = ""
```

- 开启后先过滤采集文本，再进入持久缓冲和全文检索。未经检查的图片不进入这条管线。模型请求和 MCP 输出也有检查点。开关不会重写旧记录，也不能保证识别所有敏感事实。
- 空端点使用运行目录的 `content-privacy.sock`。本机安装工具为 `scripts/install-content-privacy.py`，服务入口为 `scripts/content-privacy-service.py`。模型权重和检测器依赖由独立环境管理。
- 如使用受信任的私有 Windows 主机，先评审 `scripts/install-content-privacy-windows.ps1`、监督程序和访问控制。监督进程管理检测器超时和重启。远程检查会向选定主机发送待检测文本。只允许受支持的私网 HTTPS 主机、443 或 8443 端口和 `/v1/inspect` 路径。凭据单独放在运行根的 `private/content-privacy/remote-token`，不写入 TOML 或测试报告。客户端禁用代理继承和重定向。
- 检测超时范围为 1 至 300 秒。超时、服务忙或身份范围不可用时要检查运行健康与积压状态。禁止将原文作为失败回退值。检查恢复后再确认队列排空、时间线水位前进、积压会话消化和写入回执一致。

## 待处理数据和恢复

待处理采集先移除已知凭据，再加密入队。队列有 5,000 项和 128 MiB 两项容量限制，默认保留 24 小时，允许 1 至 720 个整小时。容量和保留期独立生效。监控过期、容量淘汰和其他损失计数。延长保留期无法恢复已淘汰的数据。时间戳、长度及计数等元数据仍可见。

私有身份范围、别名映射、密钥和待处理队列共同决定恢复结果。恢复演练应使用同一一致性时间点的副本，并隔离所有外部入口。没有密钥时应停止并查明原因，勿以空映射、全新密钥或关闭保护的方式消除告警。

## 本机访问与验证

菜单入口或 `openchronicle privacy-console` 使用本机 MCP 端口和短时一次性登录链接。链接、会话及临时还原的文本均应保密。控制台检查 Host、来源和写请求令牌。身份范围变更、临时阅读及审计应分别验证。共享推理队列与本机加密采集队列是两个独立组件。

使用假检测器运行 Python 测试，用 Node 内置测试器运行 `tests/privacy_reader_client.test.cjs` 和 `tests/privacy_scope_client.test.cjs`。只需合成数据时，可使用 `scripts/privacy-chinese-eval.py --generate` 指定仓库外的新文件，生成 360 条固定用例，包括 80 条负例和 20 条策略缺口。生成不加载模型。失败项不得计作成功，策略缺口单独统计。模板变体存在相关性，覆盖率不能外推至真实使用场景。

`benchmark-content-privacy.py`、`evaluate-content-privacy.py`、`verify-content-privacy.py`、`verify-content-privacy-workflow.py` 和 `verify-general-person-boundaries.py` 可在另行配置的隔离环境做集成验收。部分工具会读取服务凭据、请求检测器或载入模型。仅对专用测试端点、测试凭据与合成输入运行。输出留在仓库外，不发布检测正文、身份名单、设备信息或运行报告。
