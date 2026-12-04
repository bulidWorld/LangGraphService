"""自动测试 A2A agent 图定义。"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph

from k8s_ops_agent.observability import build_opik_graph

from auto_test_agent.graph_node.a2a import build_a2a_node
from auto_test_agent.graph_node.prepare_a2a_request import prepare_a2a_request
from auto_test_agent.state import AutoTestState


def build_graph(*, checkpointer: Any = None):
    """构建先解析代码仓信息再执行 A2A 子图的自动测试流程。

    参数：
        checkpointer: 可选的 LangGraph checkpoint 实现。
    返回值：编译后的自动测试 LangGraph。
    """
    builder = StateGraph(AutoTestState)
    builder.add_node("prepare_a2a_request", prepare_a2a_request)
    builder.add_node("a2a", build_a2a_node())
    builder.add_edge(START, "prepare_a2a_request")
    builder.add_edge("prepare_a2a_request", "a2a")
    builder.add_edge("a2a", END)
    return build_opik_graph(builder.compile(checkpointer=checkpointer))
