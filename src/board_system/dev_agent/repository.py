"""开发智能体的代码仓管理和数据库规范 MCP 资源读取。"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

from langchain_core.runnables import RunnableConfig
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from k8s_ops_agent.env_util import workspace_path


SKILL_URI = "skill://postgresql-schema-conventions/SKILL.md"
SYNC_SCHEMA_URI = "skill://postgresql-schema-conventions/sync_schema.py"
DATABASE_XSD_URI = "skill://postgresql-schema-conventions/database.xsd"


def repository_workspace(config: RunnableConfig) -> Path:
    """返回当前 AG-UI thread 对应的 repository 工作目录。

    参数：config 为含 configurable.thread_id 的 LangGraph 运行配置。
    返回值：经过路径解析的仓库目录。
    """

    thread_id = str(config.get("configurable", {}).get("thread_id", "")).strip()
    if not thread_id:
        raise ValueError("当前运行缺少 thread_id，无法定位代码工作区")
    root = workspace_path(thread_id).resolve()
    repository = (root / "repository").resolve()
    repository.relative_to(root)
    return repository


def git_environment() -> dict[str, str]:
    """为 Git 子进程配置可选的 Gitea 凭据 helper。

    参数：无。
    返回值：包含 Git 凭据配置的环境变量副本。
    """

    environment = os.environ.copy()
    if environment.get("GITEA_USERNAME") and environment.get("GITEA_TOKEN"):
        count = int(environment.get("GIT_CONFIG_COUNT", "0") or "0")
        environment[f"GIT_CONFIG_KEY_{count}"] = "credential.helper"
        environment[f"GIT_CONFIG_VALUE_{count}"] = (
            '!f() { printf "username=%s\\npassword=%s\\n" '
            '"$GITEA_USERNAME" "$GITEA_TOKEN"; }; f'
        )
        environment["GIT_CONFIG_COUNT"] = str(count + 1)
    return environment


def run_git(repository: Path, *args: str) -> str:
    """在指定仓库执行 Git 子命令并返回标准输出。

    参数：repository 为工作仓目录；args 为 Git 子命令和参数。
    返回值：去除首尾空白后的标准输出。
    """

    result = subprocess.run(
        ["git", "-C", str(repository), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
        env=git_environment(),
    )
    return result.stdout.strip()


async def pull_repository(config: RunnableConfig, repo_url: str, branch: str) -> Path:
    """复用已有仓库目录，或克隆仓库并更新到指定远端分支。

    参数：config 为图运行配置；repo_url 为仓库地址；branch 为目标分支。
    返回值：更新到远端目标分支的 repository 路径。
    """

    repository = repository_workspace(config)
    repository.parent.mkdir(parents=True, exist_ok=True)
    if (repository / ".git").is_dir():
        origin = await asyncio.to_thread(run_git, repository, "remote", "get-url", "origin")
        if origin != repo_url:
            raise ValueError("当前 workspace 已绑定其他仓库，拒绝覆盖")
        dirty = await asyncio.to_thread(run_git, repository, "status", "--porcelain")
        if dirty:
            raise ValueError("复用的仓库目录存在未提交变更，无法安全更新")
        await asyncio.to_thread(run_git, repository, "fetch", "origin", branch)
        await asyncio.to_thread(run_git, repository, "checkout", "-B", branch, f"origin/{branch}")
        return repository
    if repository.exists() and any(repository.iterdir()):
        raise ValueError("workspace/repository 已存在非 Git 内容，拒绝覆盖")
    repository.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(
        subprocess.run,
        ["git", "clone", "--branch", branch, "--single-branch", repo_url, str(repository)],
        check=True,
        capture_output=True,
        text=True,
        timeout=600,
        env=git_environment(),
    )
    return repository


async def read_schema_resources() -> dict[str, str]:
    """从 DESIGN_MCP_URL 读取数据库 skill、同步脚本和 XSD。

    参数：无。
    返回值：以 skill、sync_schema.py 和 database.xsd 为键的 UTF-8 文本。
    """

    url = os.getenv("DESIGN_MCP_URL", "http://10.97.218.34:8000/mcp").strip()
    if not url:
        raise ValueError("DESIGN_MCP_URL 未配置")
    resources = {
        "skill": SKILL_URI,
        "sync_schema.py": SYNC_SCHEMA_URI,
        "database.xsd": DATABASE_XSD_URI,
    }
    values: dict[str, str] = {}
    async with streamablehttp_client(url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            for name, uri in resources.items():
                result = await session.read_resource(uri)
                parts = [item.text for item in result.contents if hasattr(item, "text")]
                if not parts:
                    raise ValueError(f"MCP resource {uri} 未返回文本")
                values[name] = "\n".join(parts)
    return values


def install_schema_resources(repository: Path, resources: dict[str, str]) -> None:
    """把 MCP 资源写入仓库根目录约定位置。

    参数：repository 为目标代码仓；resources 为 MCP 返回资源文本映射。
    返回值：无；内容写入 script/sync_schema.py 与 db/postgre/database.xsd。
    """

    script_path = repository / "script" / "sync_schema.py"
    schema_path = repository / "db" / "postgre" / "database.xsd"
    script_path.parent.mkdir(parents=True, exist_ok=True)
    schema_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(resources["sync_schema.py"], encoding="utf-8")
    schema_path.write_text(resources["database.xsd"], encoding="utf-8")


def changed_files(repository: Path) -> list[str]:
    """列出仓库中全部新增、修改和删除路径。

    参数：repository 为目标代码仓目录。
    返回值：Git status porcelain 输出中的仓库相对路径列表。
    """

    output = run_git(repository, "status", "--porcelain", "--untracked-files=all")
    return [line[3:].strip().strip('"') for line in output.splitlines() if len(line) > 3]


def files_committed_since(repository: Path, baseline: str) -> list[str]:
    """列出基线提交之后已提交变更涉及的仓库相对路径。

    参数：repository 为目标仓库；baseline 为开始任务前记录的 Git 提交 SHA。
    返回值：相对于 baseline 已提交的文件路径列表。
    """

    output = run_git(repository, "diff", "--name-only", f"{baseline}..HEAD")
    return [line.strip() for line in output.splitlines() if line.strip()]


def commit_and_push(repository: Path, message: str) -> str:
    """提交工作区变更并推送当前分支到 origin。

    参数：repository 为目标仓库；message 为 LLM 生成的提交说明。
    返回值：已推送提交的完整 SHA。
    """

    run_git(repository, "add", "--all")
    run_git(
        repository,
        "-c", "user.name=Dev Agent",
        "-c", "user.email=dev-agent@localhost",
        "commit", "-m", message,
    )
    sha = run_git(repository, "rev-parse", "HEAD")
    run_git(repository, "push", "origin", "HEAD")
    return sha

