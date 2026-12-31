"""需求评审图的状态定义。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from langgraph.graph import MessagesState
from pydantic import BaseModel, ConfigDict


class WakeupRequest(BaseModel):
    """AgentBoardService 发送的需求评审唤醒载荷。

    属性：
        event_id: 唤醒事件幂等标识。
        board_id: 当前看板标识。
        msg_id: 本次唤醒事件对应的留言标识。
        task_msg_id: 当前需要处理的任务留言标识。
        repo_url: 看板配置的仓库地址，可为空。
        base_branch: 看板基准分支。
        work_branch: 看板工作分支，可为空。
        intent: 触发本次唤醒的留言意图。
        target_agent: 接收任务的 Agent 标识。
        occurred_at: 唤醒事件时间。
        status: 唤醒前任务状态。
    """

    model_config = ConfigDict(extra="forbid")

    event_id: str
    board_id: str
    msg_id: str
    task_msg_id: str
    repo_url: str | None
    base_branch: str
    work_branch: str | None
    intent: Literal["REQUEST_ACTION", "HANDOFF", "DECISION"]
    target_agent: Literal["requirement_review_agent"]
    occurred_at: datetime
    status: Literal["IN_PROGRESS"]


class RequirementReviewState(MessagesState, total=False):
    """保存 AgentBoard 唤醒输入和需求评审结果。

    属性：
        board_context: AgentBoard 传入的看板与需求上下文。
        wakeup_request: 已通过 OpenAPI 约束校验的唤醒载荷。
        agent_result: 符合 AgentResult 业务结构的评审结果。
        workspace_files: 图中工具执行期间实际保存到工作区的文件引用。
        repository_path: 已克隆代码仓在会话工作区中的相对路径。
        design_skill: MCP resource 返回的设计规范文本。
        repository_changes: Git 检测到的新增或修改文件路径。
    """

    board_context: dict[str, Any]
    wakeup_request: dict[str, Any]
    agent_result: dict[str, Any]
    workspace_files: list[dict[str, str]]
    repository_path: str
    design_skill: str
    repository_changes: list[str]
