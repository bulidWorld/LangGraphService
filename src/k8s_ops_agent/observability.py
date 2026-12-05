"""结构化应用日志及 LangGraph 的 Opik 追踪适配。"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sys
import traceback
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, AsyncGenerator, TypeVar


_trace_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "trace_id", default="-"
)


def _filter_successful_httpx_request_log(record: logging.LogRecord) -> bool:
    """过滤 HTTPX 发出的成功请求日志。

    参数：
        record: 待处理的日志记录。
    返回值：非 HTTPX 成功请求日志返回 True，其余返回 False。
    """
    if record.name != "httpx" or not record.getMessage().startswith("HTTP Request:"):
        return True
    match = re.search(r'HTTP/\d(?:\.\d)?\s+(\d{3})\b', record.getMessage())
    if match is None:
        return True
    status = int(match.group(1))
    return not 200 <= status < 300


class JsonFormatter(logging.Formatter):
    """将每条日志格式化为一个 JSON 对象，便于容器日志采集。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "level": "WARN" if record.levelno == logging.WARNING else record.levelname,
            "log_type": getattr(record, "log_type", "business"),
            "trace_id": getattr(record, "trace_id", _trace_id.get()),
            "message": record.getMessage(),
        }
        # 保留调用方传入的结构化字段，并排除 LogRecord 内部字段，避免日志内容冗长。
        standard_fields = logging.LogRecord("", 0, "", 0, "", (), None).__dict__
        for key, value in record.__dict__.items():
            if key not in standard_fields and key not in {
                "message", "asctime", "log_type", "trace_id"
            } and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exceptionInfo"] = "".join(traceback.format_exception(*record.exc_info))
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(_filter_successful_httpx_request_log)
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)


configure_logging()
logger = logging.getLogger("k8s_ops_agent")


def current_trace_id() -> str:
    return _trace_id.get()


@asynccontextmanager
async def request_trace_context(trace_id: str) -> AsyncGenerator[None, None]:
    """在异步请求范围内设置日志 trace ID。

    参数：
        trace_id: 当前 HTTP 请求的关联标识。
    返回值：请求执行期间生效的异步上下文。
    """
    token = _trace_id.set(trace_id)
    try:
        yield
    finally:
        # ContextVar 按异步任务隔离；请求结束后恢复旧值，避免复用工作任务串用 trace ID。
        _trace_id.reset(token)


def new_trace_id() -> str:
    return uuid.uuid4().hex


GraphT = TypeVar("GraphT")


def build_opik_graph(graph: GraphT) -> GraphT:
    """在启用且配置了服务地址时包装编译后的 LangGraph。

    参数：
        graph: 已编译的 LangGraph 图。
    返回值：启用 Opik 追踪后的图；初始化失败时返回原图。
    """
    enabled = os.getenv("OPIK_ENABLED", "true").lower() in {"1", "true", "yes"}
    url = os.getenv("OPIK_URL_OVERRIDE", "").strip()
    if not enabled or not url:
        return graph
    try:
        from opik.integrations.langchain import OpikTracer, track_langgraph

        tracer = OpikTracer(project_name=os.getenv("OPIK_PROJECT_NAME", "k8s-ops-agent"))
        logger.info(
            "Opik LangGraph tracing enabled",
            extra={"log_type": "business", "opik_url": url},
        )
        return track_langgraph(graph, tracer)
    except Exception:
        logger.exception(
            "Opik LangGraph adapter initialization failed; continuing without tracing",
            extra={"log_type": "exception"},
        )
        return graph
