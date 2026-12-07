"""自动测试 A2A agent 图定义。"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage, BaseMessage
from langgraph.graph import END, START, StateGraph

from k8s_ops_agent.observability import build_opik_graph

from auto_test_agent.graph_node.a2a import build_a2a_node
from auto_test_agent.graph_node.prepare_a2a_request import prepare_a2a_request
from auto_test_agent.state import AutoTestState


def _a2a_completion_text(events: list[dict[str, Any]]) -> str:
    """提取 A2A TASK_STATE_COMPLETED 状态消息中的回复文本。

    参数：
        events: 本轮收到的 A2A 事件列表。
    返回值：按原顺序换行拼接的完成文本，没有完成文本时返回空字符串。
    """
    for event in reversed(events):
        status_update = event.get("statusUpdate") or event.get("status_update") or {}
        status = status_update.get("status") or {}
        if status.get("state") not in ("TASK_STATE_COMPLETED", 3):
            continue
        message = status.get("message") or {}
        if message.get("role") not in ("ROLE_AGENT", 2):
            continue
        reply_parts = []
        for part in message.get("parts", []):
            if isinstance(part.get("text"), str) and part["text"].strip():
                reply_parts.append(part["text"])
                continue
            data = part.get("data")
            if (
                isinstance(data, dict)
                and data.get("type") == "MESSAGE"
                and isinstance(data.get("text"), str)
                and data["text"].strip()
            ):
                reply_parts.append(data["text"])
        text = "\n".join(reply_parts)
        if text:
            return text
    return ""


async def a2a_completion_node(state: AutoTestState) -> dict[str, list[BaseMessage]]:
    """将 A2A 完成内容追加到 LangGraph 的持久化对话历史。

    参数：
        state: 包含 A2A 事件的当前图状态。
    返回值：包含一条 assistant 回复的消息更新。
    """
    return {"messages": [AIMessage(content=_a2a_completion_text(state.get("a2a_events", [])))]}


def route_after_a2a(state: AutoTestState) -> str:
    """有 A2A 完成文本时追加 assistant 消息，否则结束本轮。

    参数：
        state: 包含本轮 A2A 事件的图状态。
    返回值：assistant 消息节点或图结束标识。
    """
    return "a2a_completion" if _a2a_completion_text(state.get("a2a_events", [])) else END


def build_graph(*, checkpointer: Any = None):
    """构建先解析代码仓信息再执行 A2A 子图的自动测试流程。

    参数：
        checkpointer: 可选的 LangGraph checkpoint 实现。
    返回值：编译后的自动测试 LangGraph。
    """
    builder = StateGraph(AutoTestState)
    builder.add_node("prepare_a2a_request", prepare_a2a_request)
    builder.add_node("a2a", build_a2a_node())
    builder.add_node("a2a_completion", a2a_completion_node)
    builder.add_edge(START, "prepare_a2a_request")
    builder.add_edge("prepare_a2a_request", "a2a")
    builder.add_conditional_edges("a2a", route_after_a2a, ["a2a_completion", END])
    builder.add_edge("a2a_completion", END)
    return build_opik_graph(builder.compile(checkpointer=checkpointer))
