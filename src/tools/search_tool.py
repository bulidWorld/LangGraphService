"""提供当前 LangGraph 会话工作区内的模糊文件内容搜索工具。"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Annotated

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool
from rapidfuzz import fuzz, process

from graph_constants import K8S_OPS_AGENT
from k8s_ops_agent.workspace_resources import workspace_path


_DEFAULT_MAX_OUTPUT_CHARS = 8000
_TRUNCATION_NOTICE_RESERVE = 128
logger = logging.getLogger("k8s_ops_agent")


def _configured_output_limit() -> int:
    """读取搜索结果字符上限配置。

    参数：无。
    返回值：有效的搜索结果字符上限；配置缺失或无效时使用默认值。
    """
    raw_limit = os.getenv(
        "SEARCH_FILE_CONTENT_MAX_OUTPUT_CHARS", str(_DEFAULT_MAX_OUTPUT_CHARS)
    )
    try:
        return max(256, int(raw_limit))
    except ValueError:
        logger.warning(
            "搜索结果字符上限配置无效，使用默认值。",
            extra={"log_type": "business", "config_key": "SEARCH_FILE_CONTENT_MAX_OUTPUT_CHARS"},
        )
        return _DEFAULT_MAX_OUTPUT_CHARS


def _expand_json_strings(value: object) -> object:
    """递归解析 JSON 结构中以对象或数组形式保存的字符串。

    参数：
        value: 已解析的 JSON 值。
    返回值：展开可解析 JSON 字符串后的值；解析失败时保留原字符串。
    """
    if isinstance(value, dict):
        return {key: _expand_json_strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_json_strings(item) for item in value]
    if isinstance(value, str):
        candidate = value.lstrip()
        if candidate.startswith(("{", "[")):
            try:
                return _expand_json_strings(json.loads(value))
            except (json.JSONDecodeError, RecursionError):
                return value
    return value


def _searchable_text(text: str) -> tuple[str, bool]:
    """将可解析的 JSON 转为便于逐行检索的格式化文本。

    参数：
        text: 文件中读取的原始 UTF-8 文本。
    返回值：供搜索的文本及是否成功解析为 JSON 对象或数组。
    """
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        return text, False
    if not isinstance(value, (dict, list)):
        return text, False
    try:
        expanded = _expand_json_strings(value)
        return json.dumps(expanded, ensure_ascii=False, indent=2), True
    except (TypeError, ValueError, RecursionError):
        return text, False


def _line_excerpt(
    line: str, match_start: int, match_end: int, context_chars: int
) -> str:
    """截取匹配位置附近的行内容。

    参数：
        line: 原始文件行。
        match_start: 匹配片段在行内的起始字符偏移。
        match_end: 匹配片段在行内的结束字符偏移。
        context_chars: 匹配片段前后各保留的字符数。
    返回值：包含匹配内容、字符范围和省略标记的文本。
    """
    if len(line) <= context_chars * 2 + (match_end - match_start):
        return line
    start = max(0, match_start - context_chars)
    end = min(len(line), match_end + context_chars)
    prefix = "…" if start else ""
    suffix = "…" if end < len(line) else ""
    return f"{prefix}{line[start:end]}{suffix}（字符 {start + 1}-{end}/{len(line)}）"


@tool
def search_file_content(
    path: str,
    query: str | list[str],
    config: Annotated[RunnableConfig, InjectedToolArg],
    context_lines: int = 3,
    context_chars: int = 100,
    max_results: int = 20,
) -> str:
    """在当前会话 workspace 的文本文件中搜索并返回行号及上下文。

    参数：
        path: workspace 内文件的相对路径。
        query: 要搜索的文本或文本列表，匹配时忽略大小写。
        config: LangGraph 注入的运行配置，包含当前 thread_id。
        context_lines: 每个命中行前后包含的上下文行数，范围为 0 至 20。
        context_chars: 长行命中内容前后各返回的字符数，范围为 100 至 500，默认 100。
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
    if not isinstance(context_chars, int) or not 100 <= context_chars <= 500:
        return "搜索失败：context_chars 必须是 100 到 500 之间的整数。"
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
        file_text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "搜索失败：文件无法作为 UTF-8 文本读取。"
    searchable_text, json_parsed = _searchable_text(file_text)
    lines = searchable_text.splitlines()

    folded_lines = [line.casefold() for line in lines]
    # 精确子串优先，避免短词在 JSON 等长行中被整行模糊评分过滤。
    hit_queries: dict[int, list[str]] = {}
    hit_scores: dict[int, int] = {}
    hit_spans: dict[int, list[tuple[int, int]]] = {}
    for item in queries:
        folded_query = item.casefold()
        exact_indexes = []
        for index, line in enumerate(folded_lines):
            position = line.find(folded_query)
            if position >= 0:
                exact_indexes.append(index)
                hit_spans.setdefault(index, []).append(
                    (position, position + len(folded_query))
                )
        for index in exact_indexes:
            hit_queries.setdefault(index, []).append(item)
            hit_scores[index] = 100

        # 子串未命中时再做部分相似度匹配，适配短词和较长的 JSON 行。
        matches = process.extract(
            folded_query,
            folded_lines,
            scorer=fuzz.partial_ratio,
            processor=None,
            score_cutoff=75,
            limit=max_results,
        )
        for _, score, index in matches:
            if index in exact_indexes:
                continue
            hit_queries.setdefault(index, []).append(item)
            hit_scores[index] = max(hit_scores.get(index, 0), score)
            alignment = fuzz.partial_ratio_alignment(folded_query, folded_lines[index])
            if alignment is not None:
                hit_spans.setdefault(index, []).append(
                    (alignment.dest_start, alignment.dest_end)
                )
    if not hit_queries:
        query_label = ", ".join(repr(item) for item in queries)
        file_size = resolved.stat().st_size
        return (
            f"搜索文件：{resolved}\n"
            f"文件大小：{file_size} 字节\n"
            f"未找到与 {query_label} 相似度不低于 75% 的行。"
        )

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
    output = [f"文件：{resolved}"]
    if json_parsed:
        output.append("检索视图：JSON 解析并展开后的逻辑文本（行号对应此视图）")
    output.append(f"命中行数：{len(hit_indexes)}（最多返回 {max_results} 行）")
    output_chars = sum(map(len, output)) + 1
    max_output_chars = _configured_output_limit()
    content_limit = max_output_chars - _TRUNCATION_NOTICE_RESERVE
    omitted_lines = 0
    omitted_chars = 0
    for start, end in ranges:
        separator = "---"
        if output_chars + len(separator) + 1 <= content_limit:
            output.append(separator)
            output_chars += len(separator) + 1
        for index in range(start, end + 1):
            marker = "匹配" if index in hit_set else "上下文"
            query_label = f"（query：{', '.join(hit_queries[index])}）" if index in hit_set else ""
            if index in hit_set:
                spans = hit_spans.get(index, [])
                match_start, match_end = spans[0] if spans else (0, len(lines[index]))
                content = _line_excerpt(
                    lines[index], match_start, match_end, context_chars
                )
            else:
                content = _line_excerpt(
                    lines[index], 0, min(len(lines[index]), 1), context_chars
                )
            rendered_line = f"{index + 1:>6} [{marker}]{query_label} {content}"
            if output_chars + len(rendered_line) + 1 > content_limit:
                omitted_lines += 1
                omitted_chars += len(rendered_line) + 1
                continue
            output.append(rendered_line)
            output_chars += len(rendered_line) + 1
    if omitted_lines:
        logger.warning(
            "文件搜索结果超过字符上限，部分行未返回。",
            extra={
                "log_type": "business",
                "file_path": str(resolved),
                "max_output_chars": max_output_chars,
                "returned_chars": output_chars,
                "omitted_lines": omitted_lines,
                "omitted_chars": omitted_chars,
            },
        )
        output.append(
            f"结果超过 {max_output_chars} 字符上限，另有 {omitted_lines} 行未显示。"
        )
    return "\n".join(output)


# 自定义工具注解：该本地工具只注册到运维 graph。
search_file_content.metadata = {"for_agent": [K8S_OPS_AGENT]}
