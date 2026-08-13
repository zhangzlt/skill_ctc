# 环境

- CTC 系统基址：`http://10.0.5.246:10100`
- 发票确收菜单：`http://10.0.5.246:10100/#/invoice`
- 登录页：`http://10.0.5.246:10100/#/login`
- 默认测试账号：`dstest`
- Git origin：`http://openclaw@10.0.45.145:3300/openclaw/ctc-invoice-skill.git`

密码、Cookie、token 不得写入本技能、提示词、聊天输入、命令行或 Git。

## 身份凭证读取顺序

客户端按以下顺序取得身份：

1. 环境变量 `CTC_INVOICE_TOKEN`：当前用户的短期 CTC token；存在时跳过登录接口。
2. 环境变量 `CTC_INVOICE_PASSWORD`：只用于单用户测试环境。
3. macOS 钥匙串：service=`ctc-invoice-skill`，account=`CTC_INVOICE_USERNAME`（默认 `dstest`）。
4. 只有同时设置 `CTC_INVOICE_ALLOW_PASSWORD_PROMPT=1` 且标准输入是终端时，才安全读取密码。

缺少以上凭证时立即返回 `stage=ERROR`，不得等待交互输入。Dify 等沙箱即使提供伪终端，也不得自动提示密码。

可覆盖的环境变量：

```text
CTC_INVOICE_BASE_URL=http://10.0.5.246:10100
CTC_INVOICE_USERNAME=dstest
CTC_INVOICE_TOKEN=<可信运行时注入的当前用户短期 token>
CTC_INVOICE_PASSWORD=<仅单用户测试使用的安全凭证>
CTC_INVOICE_ALLOW_PASSWORD_PROMPT=0
CTC_INVOICE_TIMEOUT=20
```

## Dify 多用户接入

Dify 请求中的 `user` 只用于区分终端用户和会话，不能当作 CTC API 凭证。Agent 级环境变量也是共享静态配置，不能为多个用户保存 `CTC_INVOICE_TOKEN`。

推荐在外部系统后端与 CTC 之间增加可信身份网关或 MCP 工具：

1. 浏览器只把当前系统会话交给外部系统后端，不把 Cookie、密码或 CTC token 发进 Dify 对话。
2. 后端验证当前会话，签发 1～5 分钟、单次使用的委托凭证，至少包含 `sub`、`aud=ctc-invoice`、`exp`、`jti`。
3. 身份网关验证签名、受众、过期时间和防重放，再换取或代持当前用户的短期 CTC token。
4. 网关在受控进程环境中设置 `CTC_INVOICE_TOKEN` 后执行脚本，或直接把本脚本的四类原子操作封装成 MCP 工具。
5. 日志只记录用户 ID、请求 ID 和结果状态，不记录委托凭证、CTC token、密码或完整发票载荷。

当前 Dify 实例的 MCP 提供方接口已包含 `identity_mode`，但已配置提供方的值为 `off`。该能力只在 MCP 提供方启用 `idp_token` 且 Dify 用户通过受支持的企业 SSO 登录时转发 Dify 的 IdP 身份；它不会自动把任意第三方系统的 Cookie 或登录态传给普通 Skill。

- 外部系统与 Dify 使用同一 IdP：把本脚本的原子操作封装成 CTC MCP 服务，在专用 MCP 提供方上启用 `identity_mode=idp_token`，由 MCP 服务校验 Dify 转发的身份 token，再换取 CTC token。
- 外部系统与 Dify 不使用同一 IdP：使用上述身份网关，由外部系统后端验证自己的会话并做 token exchange；不要依赖 Dify 的 `user` 字段。

上线前必须完成其中一种服务端身份交换方案。普通 Skill 本身不能安全接收多用户浏览器登录态。

Git remote 不嵌入令牌；当前工作区使用 `credential.helper=osxkeychain` 且 `credential.useHttpPath=true`，凭证限定到该仓库路径。
