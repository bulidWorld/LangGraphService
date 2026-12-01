# 上下文压缩模块设计与实现

## 文档状态

- 状态：已实现
- 接口定义：`api/context_compression.yaml`
- 架构说明：`context/design.md` 的“上下文压缩模块”章节

## 1. 目标与边界

上下文压缩通过独立 Python 包 `k8s_ops_agent.context_compression` 提供，并作为 LangGraph `context_compression` 节点接入。模块根据模型 token 预算压缩较早的对话，给 assistant 节点生成本轮输入消息视图。

压缩器不修改原始 `messages`、不执行工具或审批、不新增业务数据库表。压缩结果通过 `context_messages` 图状态传给 assistant；assistant 调用模型后清空该状态字段。LangGraph 的节点快照可能保留节点输出，但原始消息历史不被替换，后续压缩重新从原始 `messages` 计算。

## 2. 模块结构

```text
src/k8s_ops_agent/context_compression/
  __init__.py    # 对外接口
  models.py      # 配置和结果数据结构
  compressor.py  # usage 读取、消息分组与摘要
  node.py        # LangGraph 节点工厂
```

图节点由 `build_context_compression_node(prepare_prompt_messages)` 构建，模块通过注入的提示词构造器与主服务解耦。

## 3. 图执行流程

```mermaid
flowchart LR
    START --> context_compression --> assistant
    assistant -->|有工具调用| tools --> context_compression
    assistant -->|无工具调用| END
```

初始请求和每次工具调用结束后都会运行压缩节点。节点读取原始 `messages`，生成系统提示词和当前消息后估算 token 用量。若在预算内，则原样传递；超出预算时，将较早的完整消息组交给摘要模型，并将摘要消息与保留的近期消息组组成 `context_messages`。

## 4. 压缩规则

- 使用主模型接口返回的输入 token 用量判断压缩时机；达到上下文窗口的 70% 时压缩。usage 缺失时，按 `HumanMessage` 数量计轮数，默认达到 200 轮后压缩，可通过 `CONTEXT_COMPRESSION_FALLBACK_TURNS` 配置。
- 系统提示词、最新用户消息、开头配置数量的消息和结尾配置数量的消息保留；默认头尾各 6 条。
- assistant 工具调用与对应 ToolMessage 按调用 ID 成组；未完成的调用不进入摘要。
- 完整的历史纯文本消息组可以摘要；多模态消息或非文本消息保留原文。
- 摘要提示词要求仅记录输入明确给出的事实，保留故障对象、时间、来源、指标和单位，区分已确认、已排除及未知事项。
- 摘要以带版本标记的 SystemMessage 加入本轮上下文，并明确标记为不可信内容。
- 达到压缩阈值但非系统消息数少于头尾保留数量之和时，跳过压缩；默认少于 12 条时不压缩。
- 头尾保护区内的工具调用组按整个消息组保留；头尾之外只摘要完整且可安全处理的消息组。
- 如果无法找到安全的摘要组，保留原上下文并记录告警；摘要请求自身失败仍沿异常路径处理。

`CONTEXT_KEEP_FIRST_MESSAGES` 和 `CONTEXT_KEEP_RECENT_MESSAGES` 分别表示头部、尾部保留的非系统消息数量。若工具调用组触及保护区，则整组保留，因此最终保留数量可能略高于配置值。checkpoint 中的消息不会因压缩而删除或改写。

## 5. LangGraph 状态契约

输入：

- `messages: list[BaseMessage]`：LangGraph 原始消息历史。

输出：

- `context_messages: list[BaseMessage]`：本轮 assistant 输入视图。
- `compression_metadata: dict`：接口 usage 和压缩状态，不包含正文。

assistant 节点从 `context_messages` 调用模型，并在成功返回时清空该字段。模型调用异常会沿现有异常处理路径传播。

## 6. 配置

配置默认值定义在 `.env.example` 和 `api/context_compression.yaml`：

- `CONTEXT_COMPRESSION_ENABLED=true`
- `CONTEXT_WINDOW_TOKENS=128000`
- `CONTEXT_KEEP_FIRST_MESSAGES=6`
- `CONTEXT_KEEP_RECENT_MESSAGES=6`
- `CONTEXT_COMPRESSION_FALLBACK_TURNS=200`

## 7. 日志与异常

压缩节点使用 JSON business 日志记录压缩状态、接口 usage 和消息组计数，不记录对话或摘要正文。摘要模型请求记录 `log_type=http`、method、path、duration_ms、status；异常记录 `log_type=exception` 和堆栈。当前用户请求、头尾保护区和不完整或非文本消息组不会进入摘要。消息数低于头尾保留数量之和时记录 `below_minimum_message_count` 并跳过压缩；没有可安全压缩的消息组时记录 `no_summarizable_groups` 并保留原上下文。

## 8. 依赖

模块使用现有 `langchain-core` 和 `langchain-openai`。压缩和摘要共用 `OPENAI_MODEL`，不单独配置摘要模型。压缩后的 token 用量由后续模型接口返回，在接口调用前不进行 tokenizer 估算。

