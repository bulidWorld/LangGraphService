"""开发智能体的 AG-UI 输入与 LangGraph 状态定义。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from langgraph.graph import MessagesState
from pydantic import BaseModel, ConfigDict


class WakeupRequest(BaseModel):
    """验证 dev-agent.yaml 定义的 AgentBoard 唤醒对象。

    属性：event_id、board_id、msg_id、task_msg_id、repo_url、base_branch、
    work_branch、intent、target_agent、occurred_at 和 status 对应 YAML 字段。
    """

    model_config = ConfigDict(extra="forbid")

    event_id: str
    board_id: str
    msg_id: str
    task_msg_id: str
    repo_url: str | None
    base_branch: str
    work_branch: str | None
    intent: Literal["REQUEST_ACTION", "HANDOFF", "CHALLENGE", "DECISION"]
    target_agent: Literal["dev_agent"]
    occurred_at: datetime
    status: Literal["IN_PROGRESS"]


class DevAgentState(MessagesState, total=False):
    """保存开发任务输入、workspace 初始化信息和最终 AgentResult。

    属性：board_context 为看板上下文；wakeup_request 为已校验唤醒数据；
    repository_path 为仓库绝对路径；skill_text 为 MCP 返回的设计规范；
    agent_result 为符合 agent-result.yaml 的运行结果；workspace_files 为产物引用。
    """

    board_context: dict[str, Any]
    wakeup_request: dict[str, Any]
    repository_path: str
    skill_text: str
    workspace_files: list[dict[str, Any]]
    agent_result: dict[str, Any]
    baseline_commit: str
