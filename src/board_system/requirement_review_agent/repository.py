"""需求评审 Agent 的代码仓与设计资源工具。"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

from agno.tools.file import FileTools
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from k8s_ops_agent.env_util import workspace_path


DESIGN_RESOURCE_URI = "skill://design/SKILL.md"


def _git_environment() -> dict[str, str]:
    """根据服务环境变量为 Git 子进程配置可选的凭据 helper。

    参数：无。
    返回值：含凭据 helper 设置的 Git 子进程环境副本。
    """
    environment = os.environ.copy()
    username = environment.get("GITEA_USERNAME", "").strip()
    token = environment.get("GITEA_TOKEN", "").strip()
    if username and token:
        config_count = int(environment.get("GIT_CONFIG_COUNT", "0") or "0")
        environment[f"GIT_CONFIG_KEY_{config_count}"] = "credential.helper"
        environment[f"GIT_CONFIG_VALUE_{config_count}"] = (
            '!f() { printf "username=%s\\npassword=%s\\n" '
            '"$GITEA_USERNAME" "$GITEA_TOKEN"; }; f'
        )
        environment["GIT_CONFIG_COUNT"] = str(config_count + 1)
    return environment


def repository_workspace(config: RunnableConfig) -> Path:
    """取得当前会话的代码仓工作区。

    参数：config：LangGraph 运行配置，包含 thread_id。
    返回值：工作区中的 repository 目录绝对路径。
    """
    thread_id = str(config.get("configurable", {}).get("thread_id", ""))
    if not thread_id:
        raise ValueError("当前运行缺少 thread_id，无法定位代码仓工作区")
    root = workspace_path(thread_id).resolve()
    repository = (root / "repository").resolve()
    repository.relative_to(root)
    return repository


def _run_git(repository: Path, *args: str) -> str:
    """在指定代码仓中执行 Git 命令。

    参数：repository：Git 仓库目录；args：Git 子命令及参数。
    返回值：Git 命令标准输出文本。
    """
    result = subprocess.run(
        ["git", "-C", str(repository), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
        env=_git_environment(),
    )
    return result.stdout.strip()


async def clone_repository(config: RunnableConfig, repo_url: str, branch: str) -> Path:
    """克隆看板指定代码仓和工作分支。

    参数：config：LangGraph 运行配置；repo_url：代码仓地址；branch：目标分支。
    返回值：克隆完成的代码仓目录。
    """
    repository = repository_workspace(config)
    repository.parent.mkdir(parents=True, exist_ok=True)
    if (repository / ".git").is_dir():
        origin = await asyncio.to_thread(_run_git, repository, "remote", "get-url", "origin")
        if origin != repo_url:
            raise ValueError("会话工作区已有不同来源的代码仓，拒绝覆盖")
        pending = await asyncio.to_thread(_run_git, repository, "status", "--porcelain")
        if pending:
            raise ValueError("会话代码仓存在未提交变更，拒绝重置工作区")
        await asyncio.to_thread(_run_git, repository, "fetch", "origin", branch)
        await asyncio.to_thread(_run_git, repository, "checkout", "-B", branch, f"origin/{branch}")
        return repository
    if repository.exists() and any(repository.iterdir()):
        raise ValueError("会话代码仓工作区已存在非 Git 内容，拒绝覆盖")
    repository.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(
        subprocess.run,
        ["git", "clone", "--branch", branch, "--single-branch", repo_url, str(repository)],
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
        env=_git_environment(),
    )
    return repository


async def load_design_skill() -> str:
    """从配置的设计 MCP Server 读取 design skill resource。

    参数：无。
    返回值：resource 的 UTF-8 文本内容。
    """
    url = os.getenv("DESIGN_MCP_URL", "http://design-mcp-server:8000/mcp").strip()
    if not url:
        raise ValueError("DESIGN_MCP_URL 未配置")
    async with streamablehttp_client(url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            result = await session.read_resource(DESIGN_RESOURCE_URI)
    text_parts = [item.text for item in result.contents if hasattr(item, "text")]
    if not text_parts:
        raise ValueError(f"MCP resource {DESIGN_RESOURCE_URI} 未返回文本内容")
    return "\n".join(text_parts)


def build_repository_tools(config: RunnableConfig) -> dict[str, BaseTool]:
    """构建基于 Agno FileTools 的当前仓库本地工具映射。

    参数：config：LangGraph 运行配置，包含当前会话标识。
    返回值：LangChain 可调用的 Agno 文件工具映射。
    """
    files = FileTools(
        base_dir=repository_workspace(config),
        enable_delete_file=False,
        expose_base_directory=False,
    )
    bindings = (
        ("read_repository_file", files.read_file, "读取代码仓内的 UTF-8 文件。"),
        ("write_repository_file", files.save_file, "新增或覆盖代码仓内文件。"),
        ("list_repository_files", files.list_files, "列出代码仓目录中的文件。"),
        ("search_repository_files", files.search_files, "按 glob 模式查找代码仓文件路径。"),
        ("search_repository_content", files.search_content, "在代码仓文本文件中搜索内容。"),
        ("read_repository_file_chunk", files.read_file_chunk, "读取代码仓文件的指定行范围。"),
        ("replace_repository_file_chunk", files.replace_file_chunk, "替换代码仓文件的指定行范围。"),
    )
    return {
        name: StructuredTool.from_function(func=method, name=name, description=description)
        for name, method, description in bindings
    }


def changed_files(repository: Path) -> list[str]:
    """列出工作区相对 Git 基线新增、修改或删除的文件。

    参数：repository：Git 仓库目录。
    返回值：Git 状态中的文件路径列表。
    """
    output = _run_git(repository, "status", "--porcelain", "--untracked-files=all")
    return [line[3:].strip().strip('"') for line in output.splitlines() if len(line) > 3]


def commit_changes(repository: Path, message: str) -> str:
    """提交并推送代码仓中的所有新增和修改文件。

    参数：repository：Git 仓库目录；message：大模型生成的提交说明。
    返回值：新提交的 Git SHA。
    """
    _run_git(repository, "add", "--all")
    _run_git(repository, "-c", "user.name=Requirement Review Agent", "-c", "user.email=requirement-review-agent@localhost", "commit", "-m", message)
    sha = _run_git(repository, "rev-parse", "HEAD")
    _run_git(repository, "push", "origin", "HEAD")
    return sha
