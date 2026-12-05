"""自动测试图的共享状态与请求异常。"""

from __future__ import annotations

from typing import Any

from langgraph.graph import MessagesState


class AutoTestState(MessagesState, total=False):
    """自动测试请求及 A2A 子图共享的图状态。"""

    a2a_payload: dict[str, Any]
    a2a_response: dict[str, Any]
    a2a_task: dict[str, Any]
    a2a_task_id: str
    a2a_status: dict[str, Any]
    a2a_events: list[dict[str, Any]]
    a2a_artifacts: list[dict[str, Any]]
    repositoryBranch: str
    repositoryUrl: str
    task_instruction_sent: bool


class AutoTestRequestError(ValueError):
    """用户消息缺少代码仓库或 branch 时抛出的请求异常。"""
