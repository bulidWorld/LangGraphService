# 日志记录
- 必须区分日志级别: debug,info,warn,error
- 区分日志类型：业务日志，请求日志
- 日志输出到控制台，便于K8s来手机
- 日志输出用json格式
- 每条日志必须有：timestamp， level， log_type
- log_type分类：
  - business ：业务日志
  - http: 服务发起的外部请求
  - access: 服务被外部请求记录
  - exception: 程序异常
- 入站 HTTP 请求使用 `access`，出站请求使用 `http`；两者都记录 method、path、duration_ms 和 status。
- 日志样例：
``` 
{"timestamp":"2026-11-10T10:00:00Z","level":"INFO","log_type":"business","trace_id":"abc123","message":"订单创建成功","order_id":"10001"}
{"timestamp":"2026-11-10T10:00:01Z","level":"INFO","log_type":"http","trace_id":"abc123","method":"POST","path":"/api/orders","status":200,"duration_ms":35}
{"timestamp":"2026-11-10T10:00:02Z","level":"ERROR","log_type":"exception","trace_id":"def456","message":"数据库连接超时","exceptionInfo":"Error: 数据库连接超时\\n    at ..."}
```
## log_type:http 日志记录要求
- method：请求方法
- path: 路径
- duration_ms: 耗时
- status: 响应状态码

## log_type:exception 日志记录要求
- exceptionInfo: 记录代码堆栈，便于后续定位

## HTTP 参数与响应日志开关
- `HTTP_LOG_PAYLOAD_ENABLED=true` 时，入站 `access` 日志增加 `request_query`（保留重复参数的键值对列表）、`request_body`、`response_body`；出站 `http` 日志记录可用的 `request_body`、`response_body`。默认 `false`，不记录这些字段。
- 正文最多保留 20000 个字符，超出时通过 `request_body_truncated` / `response_body_truncated` 标识。入站正文按 UTF-8 解码，仅记录应用实际读取的请求正文，不主动读取请求或阻塞流式响应；流式响应正文在请求结束时输出。MCP 工具出站日志的正文为工具调用参数及工具返回结果的 JSON 文本。
- `/langgraph-service/health` 不生成中间件访问日志，Uvicorn 将成功的 `GET /langgraph-service/health`（200）访问日志记为 DEBUG。不记录请求头。开启后正文和查询参数可能包含敏感业务内容，请按需开启。
- 文件搜索结果超过 `SEARCH_FILE_CONTENT_MAX_OUTPUT_CHARS` 配置的字符上限时，记录 `business` 类型的 WARN 日志；默认上限为 8000 字符。
