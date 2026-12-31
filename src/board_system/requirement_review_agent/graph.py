"""需求评审 Agent 的 LangGraph 定义。"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.tool import ToolCall
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field

from board_system.base.prompt import system_prompt as protocol_prompt
from board_system.requirement_review_agent.prompt import build_review_prompt
from board_system.requirement_review_agent.repository import (
    changed_files,
    build_repository_tools,
    clone_repository,
    commit_changes,
    load_design_skill,
    repository_workspace,
)
from board_system.requirement_review_agent.state import RequirementReviewState
from k8s_ops_agent.observability import build_opik_graph
from tools.search_tool import search_file_content


class AgentTaskOutcome(BaseModel):
    """约束模型返回的需求评审任务状态。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["RESOLVED", "BLOCKED"] = Field(
        description="评审任务结果；RESOLVED 表示评审已完成，BLOCKED 表示存在需要负责人处理的阻塞。"
    )


class RequirementReviewOutput(BaseModel):
    """定义大模型负责生成的需求评审结论字段。"""

    model_config = ConfigDict(extra="forbid")

    task_outcome: AgentTaskOutcome
    summary: str = Field(
        max_length=500,
        description="不超过 500 字的评审结论摘要，概括需求是否可进入后续阶段及主要原因。",
    )
    content: str = Field(
        description=(
            "Markdown 格式的详细评审结果，必须包含‘审核结论’、‘建议’、"
            "‘风险与约束’、‘待确认事项’四个章节；没有待确认事项时明确写‘无’。"
        )
    )


def _model() -> ChatOpenAI:
    """创建需求评审使用的聊天模型。

    参数：无。
    返回值：按服务环境变量配置的确定性聊天模型。
    """
    return ChatOpenAI(model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"), temperature=0)


def _context_text(context: dict[str, Any]) -> str:
    """序列化 AgentBoard 上下文，供评审提示词阅读。

    参数：
        context: AG-UI state 与 context 合并后的业务上下文。
    返回值：保留中文并可处理未知对象的 JSON 文本。
    """
    return json.dumps(context, ensure_ascii=False, default=str)


async def review_node(
    state: RequirementReviewState, config: RunnableConfig
) -> dict[str, Any]:
    """分析需求并合并模型结论与图中收集的文件产物。

    参数：
        state: 当前唤醒消息与看板上下文。
    返回值：追加 assistant 结果消息并保存解析后的业务结果。
    """
    context = state.get("board_context", {})
    tools: list[BaseTool] = []
    if state.get("repository_path"):
        tools.extend(build_repository_tools(config).values())
        tools.append(search_file_content)
    system_message = (
        protocol_prompt
        + "\n"
        + build_review_prompt(
            has_repository=bool(state.get("repository_path")),
            design_skill=state.get("design_skill", ""),
            tools=tools,
        )
        + "\n请只输出 AgentResult JSON 对象，不要使用 Markdown 代码围栏。"
    )
    messages: list[BaseMessage] = [SystemMessage(content=system_message)]
    messages.append(HumanMessage(content="AgentBoard 上下文：\n" + _context_text(context)))
    messages.extend(state.get("messages", []))
    response = await _model().bind_tools(
        tools,
        parallel_tool_calls=False,
        response_format=RequirementReviewOutput,
        strict=False,
    ).ainvoke(messages)
    if response.tool_calls:
        return {"messages": [response]}
    raw_result = response.content
    if isinstance(raw_result, list):
        raw_result = "".join(
            part.get("text", "") for part in raw_result if isinstance(part, dict)
        )
    try:
        result = json.loads(str(raw_result))
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("需求评审模型未返回有效的 AgentResult JSON") from error
    if not isinstance(result, dict) or set(result) != {"task_outcome", "summary", "content"}:
        raise ValueError("需求评审模型必须且只能返回 task_outcome、summary 和 content")
    _validate_review_output(result)
    artifacts = list(state.get("workspace_files", []))
    agent_result = {**result, "artifacts": artifacts}
    return {
        "messages": [AIMessage(content=json.dumps(agent_result, ensure_ascii=False))],
        "agent_result": agent_result,
    }


def prepare_review_node(state: RequirementReviewState) -> dict[str, Any]:
    """清除 checkpoint 中上次运行的 AgentResult，避免结果串用。

    参数：
        state: 当前线程已有的需求评审状态。
    返回值：清空旧结果后的状态更新。
    """
    return {
        "agent_result": {},
        "workspace_files": [],
        "repository_path": "",
        "design_skill": "",
        "repository_changes": [],
    }


async def initialize_repository_node(state: RequirementReviewState, config: RunnableConfig) -> dict[str, Any]:
    """按仓库地址决定是否初始化代码仓与设计 resource。

    参数：state：当前需求评审状态；config：LangGraph 运行配置。
    返回值：代码仓目录和设计规范文本状态更新。
    """
    request = state.get("wakeup_request", {})
    repo_url = request.get("repo_url")
    if not isinstance(repo_url, str) or not repo_url.strip():
        return {"repository_path": "", "design_skill": ""}
    branch = request.get("work_branch") or request.get("base_branch")
    if not isinstance(branch, str) or not branch.strip():
        raise ValueError("存在代码仓地址时必须提供有效的 work_branch 或 base_branch")
    skill = await load_design_skill()
    repository = await clone_repository(config, repo_url.strip(), branch.strip())
    return {
        "repository_path": str(repository),
        "design_skill": skill,
        "workspace_files": [{"path": "repository/", "type": "git_repository"}],
    }


def route_after_prepare(state: RequirementReviewState) -> str:
    """按唤醒载荷分流至仓库初始化或从零设计。

    参数：state：已清理的需求评审状态。
    返回值：repository_init 或 review 节点名称。
    """
    request = state.get("wakeup_request", {})
    return "repository_init" if request.get("repo_url") else "review"


async def commit_repository_node(state: RequirementReviewState, config: RunnableConfig) -> dict[str, Any]:
    """检查代码仓变更，使用模型生成提交说明并提交变更。

    参数：state：包含模型结论与仓库目录的需求评审状态；config：LangGraph 配置。
    返回值：包含新增或修改文件 artifact 及提交 SHA 的结果状态。
    """
    repository = repository_workspace(config)
    files = changed_files(repository)
    if not files:
        return {"repository_changes": []}
    prompt = (
        "根据以下代码变更摘要生成简洁、准确的 Git commit message。"
        "仅输出一行，不要引号、Markdown 或解释。\n"
        + "\n".join(files)
        + "\n需求摘要："
        + str(state.get("agent_result", {}).get("summary", ""))
    )
    response = await _model().ainvoke([HumanMessage(content=prompt)])
    message = str(response.content).strip().splitlines()[0].strip(" `\"'")
    if not message:
        raise ValueError("模型未生成有效的 Git commit message")
    sha = await asyncio.to_thread(commit_changes, repository, message)
    artifacts = list(state.get("workspace_files", []))
    artifacts.extend({"path": f"repository/{path}", "type": "repository_change"} for path in files)
    result = dict(state.get("agent_result", {}))
    result["artifacts"] = artifacts
    result["content"] = str(result.get("content", "")) + f"\n\nGit 提交：`{sha}`（{message}）"
    return {
        "repository_changes": files,
        "workspace_files": artifacts,
        "agent_result": result,
        "messages": [AIMessage(content=json.dumps(result, ensure_ascii=False))],
    }


async def tools_node(
    state: RequirementReviewState, config: RunnableConfig
) -> dict[str, Any]:
    """按模型请求顺序执行本地图工具调用。

    参数：
        state: 包含最新模型工具调用的图状态。
        config: 当前 LangGraph 运行配置。
    返回值：工具结果消息及本轮实际保存的工作区文件引用。
    """
    last_message = state["messages"][-1]
    if not isinstance(last_message, AIMessage):
        return {"messages": []}
    tool_map: dict[str, BaseTool] = {}
    if state.get("repository_path"):
        tool_map.update(build_repository_tools(config))
        tool_map.update(
            {search_file_content.name: search_file_content}
        )
    results: list[ToolMessage] = []
    workspace_files = list(state.get("workspace_files", []))
    for call in last_message.tool_calls:
        tool_call: ToolCall = {
            "name": call["name"],
            "args": call["args"],
            "id": call["id"],
            "type": "tool_call",
        }
        tool = tool_map.get(call["name"])
        if tool is None:
            results.append(
                ToolMessage(
                    content=f"本地工具 {call['name']!r} 未注册。",
                    tool_call_id=call["id"],
                    status="error",
                )
            )
            continue
        output = await tool.ainvoke({"type": "tool_call", **tool_call}, config=config)
        results.append(
            output
            if isinstance(output, ToolMessage)
            else ToolMessage(content=str(output), tool_call_id=call["id"])
        )
    return {"messages": results, "workspace_files": workspace_files}


def route_after_review(state: RequirementReviewState) -> str:
    """按模型最新回复判断继续执行工具还是结束评审。

    参数：
        state: 包含最新模型回复的需求评审状态。
    返回值：工具节点名称或 LangGraph 结束标识。
    """
    last_message = state["messages"][-1]
    if isinstance(last_message, AIMessage) and last_message.tool_calls:
        return "tools"
    return "commit_repository" if state.get("repository_path") else END


def _validate_review_output(result: Any) -> None:
    """验证模型评审字段满足 AgentResult 的字段约束。

    参数：
        result: 待校验的模型返回值。
    返回值：校验通过时无返回；结构无效时抛出 ValueError。
    """
    if not isinstance(result, dict):
        raise ValueError("需求评审结果必须是 JSON 对象")
    required_keys = {"task_outcome", "summary", "content"}
    if set(result) != required_keys:
        raise ValueError("需求评审模型结果必须且只能包含 task_outcome、summary 和 content")
    outcome = result.get("task_outcome")
    if (
        not isinstance(outcome, dict)
        or set(outcome) != {"status"}
        or outcome.get("status") not in {"RESOLVED", "BLOCKED"}
    ):
        raise ValueError("需求评审结果 task_outcome.status 必须为 RESOLVED 或 BLOCKED")
    if not isinstance(result.get("summary"), str) or len(result["summary"]) > 500:
        raise ValueError("需求评审结果 summary 必须为不超过 500 字的字符串")
    if not isinstance(result.get("content"), str):
        raise ValueError("需求评审结果 content 必须为字符串")


def build_graph(*, checkpointer: Any = None) -> Any:
    """构建并编译需求评审流程。

    参数：
        checkpointer: 可选的 LangGraph checkpoint 实现。
    返回值：编译后的需求评审 LangGraph。
    """
    builder = StateGraph(RequirementReviewState)
    builder.add_node("prepare_review", prepare_review_node)
    builder.add_node("repository_init", initialize_repository_node)
    builder.add_node("review", review_node)
    builder.add_node("tools", tools_node)
    builder.add_node("commit_repository", commit_repository_node)
    builder.add_edge(START, "prepare_review")
    builder.add_conditional_edges("prepare_review", route_after_prepare, ["repository_init", "review"])
    builder.add_edge("repository_init", "review")
    builder.add_conditional_edges("review", route_after_review, ["tools", "commit_repository", END])
    builder.add_edge("tools", "review")
    builder.add_edge("commit_repository", END)
    return build_opik_graph(builder.compile(checkpointer=checkpointer))
