"""将需求评审 LangGraph 事件编码为 AG-UI SSE 事件。"""

from __future__ import annotations

from collections.abc import AsyncGenerator

from ag_ui.core.events import EventType
from ag_ui.core.types import RunAgentInput
from ag_ui.encoder import EventEncoder
from ag_ui_langgraph import LangGraphAgent


async def event_generator(
    normalized_input: RunAgentInput,
    request_agent: LangGraphAgent,
    encoder: EventEncoder,
) -> AsyncGenerator[str, None]:
    """运行需求评审 Agent 并逐条编码其 AG-UI 事件。

    参数：
        normalized_input: 已合并 AgentBoard 上下文的 AG-UI 输入。
        request_agent: 当前请求独占的需求评审 Agent 实例。
        encoder: 与 HTTP 响应媒体类型匹配的 AG-UI 编码器。
    返回值：逐条产生 AG-UI SSE 编码文本的异步生成器。
    """
    async for event in request_agent.run(normalized_input):
        raw = event.event if event.type == EventType.RAW else getattr(event, "raw_event", None)
        if isinstance(raw, dict) and (raw.get("metadata") or {}).get("emit-messages") is False:
            continue
        if event.type == EventType.RUN_FINISHED:
            graph_state = await request_agent.graph.aget_state(
                {"configurable": {"thread_id": normalized_input.thread_id}}
            )
            result = (graph_state.values or {}).get("agent_result")
            if not isinstance(result, dict):
                raise RuntimeError("需求评审图已结束，但没有生成模型 AgentResult")
            event = event.model_copy(update={"result": result})
        yield encoder.encode(event)
