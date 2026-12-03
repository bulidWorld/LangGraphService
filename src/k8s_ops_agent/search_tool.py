"""提供当前 LangGraph 会话工作区内的模糊文件内容搜索工具。"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool
from rapidfuzz import fuzz, process

from k8s_ops_agent.workspace_resources import workspace_path


@tool
def search_file_content(
    path: str,
    query: str | list[str],
    config: Annotated[RunnableConfig, InjectedToolArg],
    context_lines: int = 3,
    max_results: int = 20,
) -> str:
    """在当前会话 workspace 的文本文件中模糊搜索并返回行号及上下文。

    参数：
        path: workspace 内文件的相对路径。
        query: 要搜索的文本或文本列表，匹配时忽略大小写。
        config: LangGraph 注入的运行配置，包含当前 thread_id。
        context_lines: 每个命中行前后包含的上下文行数，范围为 0 至 20。
        max_results: 最多返回的命中行数，范围为 1 至 100。
    返回值：带行号的匹配结果和上下文；出错或无匹配时返回说明文本。
    """
    thread_id = str(config.get("configurable", {}).get("thread_id", ""))
    if not thread_id:
        return "搜索失败：当前运行缺少会话标识。"
    queries = [query] if isinstance(query, str) else query
    if not isinstance(queries, list) or not queries:
        return "搜索失败：query 必须是非空文本或非空文本列表。"
    if any(not isinstance(item, str) or not item.strip() for item in queries):
        return "搜索失败：每个 query 都必须是非空文本。"
    if not 0 <= context_lines <= 20:
        return "搜索失败：context_lines 必须在 0 到 20 之间。"
    if not 1 <= max_results <= 100:
        return "搜索失败：max_results 必须在 1 到 100 之间。"

    workspace = workspace_path(thread_id).resolve()
    requested = Path(path)
    if requested.is_absolute():
        return "搜索失败：path 只能是 workspace 内的相对路径。"
    candidate = workspace / requested
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(workspace)
    except (OSError, ValueError):
        return "搜索失败：文件不存在，或路径不在当前会话 workspace 内。"
    if not resolved.is_file():
        return "搜索失败：目标不是普通文件。"
    try:
        lines = resolved.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return "搜索失败：文件无法作为 UTF-8 文本读取。"

    folded_lines = [line.casefold() for line in lines]
    # 汇总各 query 的命中，行号作为键以避免重复展示同一行。
    hit_queries: dict[int, list[str]] = {}
    hit_scores: dict[int, int] = {}
    for item in queries:
        matches = process.extract(
            item.casefold(),
            folded_lines,
            scorer=fuzz.WRatio,
            processor=None,
            score_cutoff=75,
            limit=max_results,
        )
        for _, score, index in matches:
            hit_queries.setdefault(index, []).append(item)
            hit_scores[index] = max(hit_scores.get(index, 0), score)
    if not hit_queries:
        query_label = ", ".join(repr(item) for item in queries)
        return f"未找到与 {query_label} 相似度不低于 75% 的行。"

    # 多个 query 的候选合并后仍遵循 max_results 总行数上限。
    hit_indexes = sorted(
        sorted(hit_queries, key=lambda index: (-hit_scores[index], index))[:max_results]
    )
    ranges: list[list[int]] = []
    for index in hit_indexes:
        start = max(0, index - context_lines)
        end = min(len(lines) - 1, index + context_lines)
        if ranges and start <= ranges[-1][1] + 1:
            ranges[-1][1] = max(ranges[-1][1], end)
        else:
            ranges.append([start, end])

    hit_set = set(hit_indexes)
    output = [f"文件：{resolved}", f"命中行数：{len(hit_indexes)}（最多返回 {max_results} 行）"]
    for start, end in ranges:
        output.append("---")
        for index in range(start, end + 1):
            marker = "匹配" if index in hit_set else "上下文"
            query_label = f"（query：{', '.join(hit_queries[index])}）" if index in hit_set else ""
            output.append(f"{index + 1:>6} [{marker}]{query_label} {lines[index]}")
    return "\n".join(output)
