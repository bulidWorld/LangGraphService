"""解析用户消息并准备 A2A coding 请求的图节点。"""

from __future__ import annotations

import uuid
from typing import Any

from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig

from auto_test_agent.prompts import  get_first_trun_auto_test_task_instruction
from auto_test_agent.state import AutoTestRequestError, AutoTestState


def extract_user_message_text(message: Any) -> str:
    """校验消息是否为用户消息并提取其文本内容。

    参数：
        message: AG-UI 用户消息或 LangChain HumanMessage。
    返回值：消息正文文本。
    异常：消息不是用户消息或正文不是文本时抛出 AutoTestRequestError。
    """
    if isinstance(message, HumanMessage):
        content = message.text
    elif getattr(message, "role", None) == "user":
        content = getattr(message, "content", None)
    else:
        raise AutoTestRequestError("最后一条消息必须是用户消息")

    if isinstance(content, str):
        return content
    if isinstance(content, list):
        # AG-UI 多模态消息中仅拼接文本片段，忽略图片等非文本内容。
        parts = [
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        if all(isinstance(part, str) for part in parts):
            return "".join(parts)
    raise AutoTestRequestError("用户消息内容必须包含文本")


async def prepare_a2a_request(
    state: AutoTestState, config: RunnableConfig
) -> dict[str, Any]: 
    """将本轮用户消息转换为 A2A coding请求。

    参数：
        state: 包含本轮用户消息的图状态。
        config: LangGraph 运行配置。
    返回值：更新 A2A 请求载荷及清空后的任务生命周期状态。
    """
    messages = state.get("messages", [])
    if not messages:
        raise AutoTestRequestError("最后一条消息必须是用户消息")
    user_text = extract_user_message_text(messages[-1])
    repository = str(state.get("repositoryUrl", "")).strip()
    branch = str(state.get("repositoryBranch", "")).strip()
    session_id = str(config.get("configurable", {}).get("thread_id", "")).strip()
    if not repository or not branch:
        missing = []
        if not repository:
            missing.append("代码仓库地址")
        if not branch:
            missing.append("branch")
        raise AutoTestRequestError(f"Agent Context 未配置{'和'.join(missing)}")
    instruction = (
        user_text
        if state.get("task_instruction_sent", False)
        else get_first_trun_auto_test_task_instruction(
            user_text,
            str(state.get("taskRunId", "")).strip(),
        )
    )
    return {
        "a2a_payload": {
            "message": {
                "messageId": str(uuid.uuid4()),
                "role": "ROLE_USER",
                "parts": [{
                    "data": {
                        "type": "coding",
                        "sessionId": session_id,
                        "repository": repository,
                        "branch": branch,
                        "instruction": instruction,
                    }
                }],
            }
        },
        "a2a_response": {},
        "a2a_task": {},
        "a2a_task_id": "",
        "a2a_status": {},
        "a2a_events": [],
        "a2a_artifacts": [],
        "task_instruction_sent": True,
    }
