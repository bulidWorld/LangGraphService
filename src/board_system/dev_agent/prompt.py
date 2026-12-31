"""开发智能体的系统提示词构造。"""

from __future__ import annotations

from board_system.base.prompt import system_prompt as protocol_prompt


def build_dev_prompt(skill_text: str) -> str:
    """构造开发任务系统提示词并注入数据库设计 skill。

    参数：skill_text 为 MCP 返回的 postgresql-schema-conventions/SKILL.md 原文。
    返回值：包含协议约束、开发规则和 skill 标签的系统提示词。
    """

    return (
        protocol_prompt
        + "\n"
        + "你是 dev_agent。必须在指定 Git 工作区内完成 AgentBoard 当前任务。"
        "先阅读仓库现有规范和相关实现，再实施最小必要变更；不得伪造执行或验证结果。"
        "完成后只返回 JSON 对象，字段为 task_outcome、summary、content；"
        "task_outcome.status 只能是 RESOLVED 或 BLOCKED，summary 不超过 500 字，"
        "artifacts 由图根据实际文件变更填充。\n\n"
        "数据库设计要求如下，必须完整遵循：\n<skill>\n"
        + skill_text
        + "\n</skill>"
    )
