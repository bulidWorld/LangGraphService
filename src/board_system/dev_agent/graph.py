"""开发智能体的 LangGraph 执行流程。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Literal

from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field

from board_system.dev_agent.prompt import build_dev_prompt
from board_system.dev_agent.repository import (
    changed_files,
    commit_and_push,
    files_committed_since,
    install_schema_resources,
    pull_repository,
    read_schema_resources,
    repository_workspace,
    run_git,
)
from board_system.dev_agent.state import DevAgentState
from k8s_ops_agent.observability import build_opik_graph


class AgentTaskOutcome(BaseModel):
    """定义 AgentResult 中允许的任务状态值。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["RESOLVED", "BLOCKED"] = Field(description="开发任务是否完成或被阻塞")


class AgentResultPayload(BaseModel):
    """校验模型生成的 AgentResult 非 artifact 字段。"""

    model_config = ConfigDict(extra="forbid")

    task_outcome: AgentTaskOutcome
    summary: str = Field(max_length=500)
    content: str


async def invoke_codex(workspace: Path, prompt: str) -> str:
    """在指定工作目录调用配置好的 Codex SDK 并返回最终回复文本。

    参数：workspace 为 SDK 工作目录；prompt 为本轮任务文本。
    返回值：Codex SDK 最终回复；进程失败或输出不合法时抛出 RuntimeError。
    """

    runner = Path(__file__).with_name("codex_runner.js")
    try:
        process = await asyncio.create_subprocess_exec(
            "node", str(runner),
            cwd=str(workspace),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=os.environ.copy(),
        )
        request_data = json.dumps({"workspace": str(workspace), "prompt": prompt}).encode()
        stdout, stderr = await process.communicate(request_data)
    except OSError as error:
        raise RuntimeError(f"无法启动 Codex SDK：{error}") from error
    if process.returncode:
        detail = stderr.decode(errors="replace")[-3000:]
        raise RuntimeError(f"Codex SDK 执行失败：{detail}")
    try:
        payload = json.loads(stdout.decode())
    except json.JSONDecodeError as error:
        raise RuntimeError("Codex SDK 未返回有效 JSON") from error
    if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
        raise RuntimeError("Codex SDK 未返回最终文本")
    return payload["text"]


def blocked_result(message: str) -> dict[str, Any]:
    """构造符合 AgentResult schema 的阻塞结果。

    参数：message 为可直接呈现给 AgentBoard 负责人的阻塞说明。
    返回值：包含 task_outcome、summary、content 和 artifacts 的结果对象。
    """

    return {
        "task_outcome": {"status": "BLOCKED"},
        "summary": message[:500],
        "content": message,
        "artifacts": [],
    }


def prepare_node(state: DevAgentState) -> dict[str, Any]:
    """清空同一 thread 上次运行留下的开发结果。

    参数：state 为当前 LangGraph 状态。
    返回值：重置字段后的状态更新。
    """

    return {
        "agent_result": {},
        "repository_path": "",
        "skill_text": "",
        "workspace_files": [],
    }


async def setup_workspace_node(
    state: DevAgentState, config: RunnableConfig
) -> dict[str, Any]:
    """拉取 MCP 规范资源、更新仓库并设置 Codex 工作目录。

    参数：state 为含唤醒载荷的当前图状态；config 为 LangGraph thread 配置。
    返回值：repository_path、skill_text 和已复制资源文件的状态更新。
    """

    request = state.get("wakeup_request", {})
    repo_url = request.get("repo_url")
    if not isinstance(repo_url, str) or not repo_url.strip():
        return {"agent_result": blocked_result("缺少 repo_url，开发智能体无法建立代码工作区。")}
    branch = request.get("work_branch") or request.get("base_branch")
    if not isinstance(branch, str) or not branch.strip():
        return {"agent_result": blocked_result("唤醒载荷缺少有效的 work_branch 或 base_branch。")}
    try:
        resources = await read_schema_resources()
        repository = await pull_repository(config, repo_url.strip(), branch.strip())
        baseline_commit = await asyncio.to_thread(run_git, repository, "rev-parse", "HEAD")
        install_schema_resources(repository, resources)
    except Exception as error:
        return {
            "agent_result": blocked_result(
                "初始化开发工作区失败，未执行代码任务。请检查 DESIGN_MCP_URL、MCP resource、"
                f"仓库权限及分支配置。错误：{type(error).__name__}: {error}"
            )
        }
    return {
        "repository_path": str(repository),
        "baseline_commit": baseline_commit,
        "skill_text": resources["skill"],
        "workspace_files": [
            {"path": "script/sync_schema.py", "type": "repository_file"},
            {"path": "db/postgre/database.xsd", "type": "repository_file"},
        ],
    }


def route_after_setup(state: DevAgentState) -> str:
    """按工作区初始化结果选择结束或启动 Codex。

    参数：state 为 setup_workspace 节点生成的状态。
    返回值：setup_failed 或 codex_development 节点名称。
    """

    return "setup_failed" if state.get("agent_result") else "codex_development"


async def codex_development_node(
    state: DevAgentState, config: RunnableConfig
) -> dict[str, Any]:
    """在仓库工作区调用 Codex SDK 完成 AgentBoard 开发任务。

    参数：state 为包含用户任务、仓库路径和 skill 的状态；config 为图运行配置。
    返回值：包含解析后 AgentResult 的状态更新。
    """

    repository = Path(state.get("repository_path", ""))
    if not repository.is_dir():
        return {"agent_result": blocked_result("Codex 工作目录不存在或不可访问。")}
    request = state.get("wakeup_request", {})
    context = json.dumps(state.get("board_context", {}), ensure_ascii=False, default=str)
    messages = [
        message.model_dump(mode="json") if hasattr(message, "model_dump") else str(message)
        for message in state.get("messages", [])
    ]
    prompt = (
        build_dev_prompt(state.get("skill_text", ""))
        + "\n\nAgentBoard 唤醒数据：\n"
        + json.dumps(request, ensure_ascii=False, default=str)
        + "\n\nAgentBoard 上下文：\n"
        + context
        + "\n\nAG-UI 用户消息：\n"
        + json.dumps(messages, ensure_ascii=False, default=str)
        + "\n\n请在当前工作目录完成任务。先读取仓库指引和相关代码，完成实现并执行适当验证。"
        "只输出符合 AgentResultPayload 的 JSON，不要返回 artifacts 字段。"
    )
    try:
        response_text = await invoke_codex(repository, prompt)
    except RuntimeError as error:
        return {"agent_result": blocked_result(str(error))}
    try:
        parsed = json.loads(response_text)
        validated = AgentResultPayload.model_validate(parsed)
    except (json.JSONDecodeError, AttributeError, ValueError) as error:
        return {"agent_result": blocked_result(f"Codex 未返回符合 AgentResult 的 JSON：{error}")}
    return {"agent_result": {**validated.model_dump(mode="json"), "artifacts": []}}


async def setup_failed_node(state: DevAgentState) -> dict[str, Any]:
    """为工作区初始化失败补充结束消息。

    参数：state 为包含 setup 阶段阻塞结果的当前图状态。
    返回值：包含可供 AG-UI 事件展示的 AIMessage。
    """

    return {"messages": [AIMessage(content=json.dumps(state.get("agent_result", {}), ensure_ascii=False))]}


async def commit_node(state: DevAgentState, config: RunnableConfig) -> dict[str, Any]:
    """生成 LLM commit message，提交并推送全部实际文件变更。

    参数：state 为 Codex 执行结果；config 为当前 thread 的 LangGraph 配置。
    返回值：带文件 artifacts 和 commit SHA 的 AgentResult。
    """

    result = dict(state.get("agent_result", {}))
    if result.get("task_outcome", {}).get("status") == "BLOCKED":
        return {"messages": [AIMessage(content=json.dumps(result, ensure_ascii=False))]}
    repository = repository_workspace(config)
    baseline = str(state.get("baseline_commit", ""))
    committed_files = (
        await asyncio.to_thread(files_committed_since, repository, baseline)
        if baseline
        else []
    )
    pending_files = await asyncio.to_thread(changed_files, repository)
    files = sorted(set(committed_files) | set(pending_files))
    if not files:
        result["artifacts"] = []
        result["content"] = str(result.get("content", "")) + "\n\n未检测到文件变更，因此没有创建 Git 提交。"
        return {"agent_result": result, "messages": [AIMessage(content=json.dumps(result, ensure_ascii=False))]}
    prompt = (
        "为以下代码变更生成简洁准确的 Git commit message。只输出一行，不要解释。\n"
        + "\n".join(files)
        + "\n任务摘要："
        + str(result.get("summary", ""))
    )
    try:
        response_text = await invoke_codex(repository, prompt)
    except RuntimeError as error:
        return {"agent_result": blocked_result(f"生成 Git commit message 失败：{error}")}
    message = response_text.strip().splitlines()[0].strip(' `"')
    if not message:
        return {"agent_result": blocked_result("LLM 未能生成有效 Git commit message。")}
    if pending_files:
        try:
            sha = await asyncio.to_thread(commit_and_push, repository, message)
        except (OSError, subprocess.SubprocessError) as error:
            return {"agent_result": blocked_result(f"Git 提交或推送失败：{error}")}
    else:
        sha = await asyncio.to_thread(run_git, repository, "rev-parse", "HEAD")
    artifacts = [{"path": path, "type": "repository_change"} for path in files]
    result["artifacts"] = artifacts
    result["content"] = str(result.get("content", "")) + f"\n\nGit commit：`{sha}`（{message}）"
    return {
        "agent_result": result,
        "workspace_files": artifacts,
        "messages": [AIMessage(content=json.dumps(result, ensure_ascii=False))],
    }


def build_graph(*, checkpointer: Any = None) -> Any:
    """创建并编译包含 MCP、Codex 和 Git 交付步骤的开发图。

    参数：checkpointer 为可选 LangGraph checkpoint 实现。
    返回值：完成观测性包装的编译后 LangGraph。
    """

    builder = StateGraph(DevAgentState)
    builder.add_node("prepare", prepare_node)
    builder.add_node("setup_workspace", setup_workspace_node)
    builder.add_node("codex_development", codex_development_node)
    builder.add_node("setup_failed", setup_failed_node)
    builder.add_node("commit_and_push", commit_node)
    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "setup_workspace")
    builder.add_conditional_edges(
        "setup_workspace", route_after_setup, ["setup_failed", "codex_development"]
    )
    builder.add_edge("setup_failed", END)
    builder.add_edge("codex_development", "commit_and_push")
    builder.add_edge("commit_and_push", END)
    return build_opik_graph(builder.compile(checkpointer=checkpointer))
