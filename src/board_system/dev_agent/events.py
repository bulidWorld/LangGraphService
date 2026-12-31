"""将 dev_agent LangGraph 结果编码为 AG-UI SSE 事件。"""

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
    """运行开发图并将每个 AG-UI 事件编码为 SSE 文本。

    参数：normalized_input 为校验并合并上下文后的 AG-UI 输入；request_agent 为本次运行图；
    encoder 为响应事件编码器。
    返回值：按 AG-UI SSE 格式产生的事件文本异步生成器。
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
                raise RuntimeError("dev_agent 图已结束，但未生成 AgentResult")
            event = event.model_copy(update={"result": result})
        yield encoder.encode(event)
