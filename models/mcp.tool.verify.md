# MCP Server 可用性验证规范

本文用于新 MCP Server 接入和升级后的验收。验证目标是确认工具配置能进入 Codex、MCP 握手成功、工具目录可见，并且 A2A 任务实际完成了工具调用。

## 验收原则

- 服务配置读取成功、`tools/list` 返回 HTTP 200、日志显示工具数大于零，都不能单独证明 Codex 可以调用工具。
- Streamable HTTP 通知必须按 MCP 规范响应。尤其是 `notifications/initialized`：即使请求的 `Accept` 同时包含 `application/json, text/event-stream`，也必须返回 **HTTP 202 且响应体为空**。不能为通知返回 200 SSE 空流。
- 区分“服务端探测”和“Codex SDK 运行状态”。最终以 Codex MCP 状态和实际 A2A 工具调用事件为准。
- 验证只调用只读工具。不得为了验收调用会启动任务、写数据或产生外部副作用的工具。
- 输出和日志中不得包含 Bearer Token、密码或其他凭据。

## 1. 检查配置

检查挂载的 MCP YAML 项：

```yaml
<server-name>:
  transport: streamable_http
  url: http://<service>/<mcp-path>
  headers:
    Authorization: Bearer <secret>
```

逐项确认：

- Server 名称唯一，`transport` 为 `streamable_http`。
- `url` 能从 CodingAgentService Pod 访问，路径指向 MCP endpoint。
- 如服务启用 Bearer 认证，Secret 中有正确的 `Authorization` 请求头；只核对是否配置，不打印凭据。
- CodingAgentService 传给 Codex 的配置使用 Codex 支持的字段：`url` 和 `http_headers`。服务侧的 `transport`、`headers` 是应用配置字段，不能原样当成 Codex 字段透传。
- 配置读取日志中的 Server 名称正确；`mcp_server_count` 仅表示配置数量，不代表服务已连接。

## 2. 验证 Streamable HTTP 握手

从 CodingAgentService Pod 或同等网络环境向 MCP endpoint 发起以下请求。每个请求都使用：

```text
Content-Type: application/json
Accept: application/json, text/event-stream
Authorization: Bearer <secret>
```

如 initialize 返回 `Mcp-Session-Id`，后续请求带上该值。initialize 协商出的协议版本要放入后续请求的 `MCP-Protocol-Version` 请求头。

### 2.1 初始化

请求 JSON-RPC `initialize`，包含协议版本、空 `capabilities` 和 `clientInfo`。验证：

- HTTP 状态为 200。
- 响应是可解析的 JSON 或 SSE JSON-RPC 消息，响应 ID 与请求 ID 一致。
- `result.protocolVersion` 存在，`result.serverInfo.name` 和 `version` 合理。
- 如果响应提供 `Mcp-Session-Id`，记录并在后续请求复用。

### 2.2 完成初始化通知

发送不带 JSON-RPC `id` 的 `notifications/initialized`。验证：

- HTTP 状态必须为 **202 Accepted**。
- 响应体必须为空；不得因客户端的 `Accept` 包含 `text/event-stream` 而返回 200 SSE 响应。
- 该通知不应包含 JSON-RPC 响应对象。

此项失败时，Codex 常会报告握手失败，例如 `Transport channel closed when send initialized notification`，随后该 Server 的 runtime 状态为 `failed`，工具目录为空。即使手动的 `tools/list` 后续能返回 HTTP 200，也不能判定握手通过。

### 2.3 查询工具目录

发送 `tools/list` JSON-RPC 请求。验证：

- HTTP 状态为 200，响应可解析为 JSON 或 SSE。
- JSON-RPC 响应 ID 与请求 ID 一致，且不存在 JSON-RPC `error`。
- `result.tools` 是数组；名称、用途和 `inputSchema` 与预期一致。
- 保存验收所需的工具名称清单，后续与 Codex runtime 和 A2A 实际调用结果对照。

## 3. 验证 Codex runtime 状态

通过 Codex SDK 建立带有目标 `mcp_servers` 配置的 thread，然后调用 `mcpServerStatus/list` 查询该 `threadId` 的 Server 状态。验收字段：

- `name` 与配置中的 Server 名称一致。
- `runtimeStatus` 为 `connected`。
- 需要 Bearer 认证的服务显示已认证状态，例如 `authStatus: bearerToken`。
- `toolsError` 为 `null`。
- `tools` 包含第 2.3 节记录的预期工具。
- `serverInfo` 与目标 MCP Server 相符。

出现 `failed`、空工具目录、`toolsError`，或名称缺失时，不通过验收。保存错误文本及对应 MCP Server 名称用于定位，但先检查错误文本不含敏感凭据再输出。

## 4. 验证 A2A 实际调用

创建一个只读 A2A chat 任务，指定目标 MCP Server 和一个只读工具，并要求使用安全的测试参数。明确要求不要调用执行类工具、修改数据或访问其他系统。

检查 A2A 任务响应和 CodingAgentService 日志：

- 记录 A2A `task_id` 和最终任务状态。
- 日志中出现 `mcp_tool_call_started`，且 `server` 和 `tool_name` 与测试目标一致。
- 工具完成事件显示 `status=completed`，A2A 响应中包含工具返回结果。
- 任务中没有出现未授权的其他工具调用或副作用。

以下日志仅是诊断线索，不能单独作为 A2A 调用成功的证据：

- `MCP server configured`：只说明配置被读取。
- `MCP tools listed` / `MCP tool listed`：由 CodingAgentService 的独立 HTTP 探测产生，不代表 Codex runtime 握手成功。
- `sdk_options_prepared` 中的 `mcp_server_count`：只说明配置被传入 SDK 参数，不代表 Codex 已连接。

## 5. 故障定位

| 现象 | 优先检查 |
| --- | --- |
| 缺少 `MCP server configured` | Secret 挂载路径、YAML 格式、服务名称及 `MCP_CONFIG_PATH` |
| 独立探测无法 initialize 或 `tools/list` | DNS/网络、endpoint、TLS、HTTP 状态、Bearer 认证和 JSON-RPC 响应格式 |
| 独立探测列出工具，但 Codex `runtimeStatus=failed` | `notifications/initialized` 的 202 空响应、Codex 配置字段、`http_headers`、协议版本及 `Mcp-Session-Id` |
| Codex `connected` 但工具为空或缺少预期名称 | `tools/list` 返回内容、工具 schema、Codex 侧 `toolsError` |
| Codex 已连接但 A2A 没有 MCP 工具事件 | 任务类型、模型收到的指令、具体工具可用性和任务日志；不能再归因于 MCP server 握手 |
| A2A 出现工具调用但工具失败 | 工具参数、MCP 返回的 `isError`、服务端业务日志和权限配置 |

## 6. 验收结论返回格式

每次新增或升级 MCP Server 后，按以下字段报告：

```text
MCP Server：<名称>
Endpoint：<脱敏后的 URL>
配置读取：通过/失败（不得输出凭据）
initialize：通过/失败；HTTP 状态；协商协议版本；是否建立 Session
notifications/initialized：通过/失败；期望 202 且响应体为空
tools/list：通过/失败；工具数量；预期工具名称是否齐全
Codex runtime：connected/failed；认证状态；toolsError（脱敏）
A2A 实测：task_id；完成状态；实际调用的 Server/工具及调用结果
结论：通过/不通过
未通过项及证据：<状态码、错误信息、对应日志事件；不得包含密钥>
```

只有握手、Codex runtime 和 A2A 实际调用全部通过，才可报告该 MCP Server 已可供 CodingAgentService 使用。
