"""解析用户消息并准备 A2A coding 请求的图节点。"""

from __future__ import annotations

import re
import uuid
from typing import Any

from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig

from auto_test_agent.prompts import get_auto_test_task_instruction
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


def extract_repository_and_branch(text: str) -> tuple[str, str]:
    """从用户消息中提取 Git 仓库地址和 branch。

    参数：
        text: 用户当前发送的完整消息。
    返回值：代码仓库地址和 branch 名称。
    异常：无法识别仓库或 branch 时抛出 AutoTestRequestError。
    """
    repository_match = re.search(
        r"(?P<url>(?:https?|ssh)://[^\s<>\"']+|git@[^:\s]+:[^\s<>\"']+)",
        text,
        re.IGNORECASE,
    )
    branch_match = re.search(
        r"(?im)(?:branch|分支)\s*[:：=]?\s*[`\"']?(?P<branch>[^\s,，;；`\"']+)",
        text,
    )
    if repository_match is None or branch_match is None:
        missing = []
        if repository_match is None:
            missing.append("代码仓库地址")
        if branch_match is None:
            missing.append("branch")
        raise AutoTestRequestError(f"请在消息中提供{'和'.join(missing)}")

    repository = repository_match.group("url").rstrip(".,，;；)")
    branch = branch_match.group("branch").strip().removeprefix("refs/heads/")
    if not repository or not branch:
        raise AutoTestRequestError("代码仓库地址和 branch 不能为空")
    return repository, branch


async def prepare_a2a_request(
    state: AutoTestState, config: RunnableConfig
) -> dict[str, Any]: 
    """将本轮用户消息转换为 A2A coding请求。

    参数：
        state: 包含本轮用户消息的图状态。
        config: LangGraph 运行配置。
    返回值：更新 A2A 请求载荷及清空后的任务生命周期状态。
    """
    del config  # 当前节点不需要额外的运行配置。
    messages = state.get("messages", [])
    if not messages:
        raise AutoTestRequestError("最后一条消息必须是用户消息")
    user_text = extract_user_message_text(messages[-1])
    repository, branch = extract_repository_and_branch(user_text)
    return {
        "a2a_payload": {
            "message": {
                "messageId": str(uuid.uuid4()),
                "role": "ROLE_USER",
                "parts": [{
                    "data": {
                        "type": "coding",
                        "repository": repository,
                        "branch": branch,
                        "instruction": get_auto_test_task_instruction(user_text.strip()),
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
    }
