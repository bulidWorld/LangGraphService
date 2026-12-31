"""通过 AG-UI HTTP 接口提供需求评审 Agent。"""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator

from ag_ui.core.types import RunAgentInput
from ag_ui.encoder import EventEncoder
from ag_ui_langgraph import LangGraphAgent
from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import StreamingResponse
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool

from board_system.requirement_review_agent.events import event_generator
from board_system.requirement_review_agent.graph import build_graph
from board_system.requirement_review_agent.state import WakeupRequest
from k8s_ops_agent.db_config import database_conninfo
from graph_constants import REQUIREMENT_REVIEW_AGENT


DATABASE_CONNINFO = database_conninfo()
APP_ENV = os.getenv("APP_ENV", "development").lower()
if APP_ENV == "production" and not DATABASE_CONNINFO:
    raise RuntimeError(
        "DB_HOST, DB_PORT, DB_NAME, DB_USER, and DB_PASSWORD are required "
        "when APP_ENV=production"
    )

_pool: AsyncConnectionPool | None = None
if DATABASE_CONNINFO:
    _pool = AsyncConnectionPool(
        conninfo=DATABASE_CONNINFO,
        min_size=1,
        max_size=int(os.getenv("POSTGRES_POOL_MAX_SIZE", "10")),
        kwargs={"autocommit": True, "prepare_threshold": 0},
        open=False,
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """初始化需求评审图及 AG-UI agent。

    参数：
        app: 当前 FastAPI 应用。
    返回值：应用运行期间的异步生命周期上下文。
    """
    pool_open = False
    try:
        if _pool is not None:
            await _pool.open()
            pool_open = True
            checkpointer: AsyncPostgresSaver | MemorySaver = AsyncPostgresSaver(_pool)
            await checkpointer.setup()
        else:
            checkpointer = MemorySaver()
        graph = build_graph(checkpointer=checkpointer)
        agent = LangGraphAgent(
            name=REQUIREMENT_REVIEW_AGENT,
            graph=graph,
            description="Review AgentBoard product requirements and return AgentResult",
            config={"recursion_limit": 30},
            enable_legacy_on_interrupt_event=False,
            emit_raw_events=False,
        )
        app.state.requirement_review_graph = graph
        app.state.requirement_review_agent = agent
        yield
    finally:
        if _pool is not None and pool_open:
            await _pool.close()


router = APIRouter()


@router.post(
    "/requirement_review_agent/wakeup", name="requirement_review_agent_wakeup"
)
async def requirement_review_agent_wakeup(
    input_data: RunAgentInput, request: Request
) -> Response:
    """接收 AgentBoard 唤醒请求并返回 AG-UI SSE 事件流。

    参数：
        input_data: AgentBoard 发送的 AG-UI 输入。
        request: 当前 HTTP 请求，用于读取 Accept 头和 agent 实例。
    返回值：包含 RUN_FINISHED.result 业务结果的 AG-UI SSE 响应。
    """
    try:
        normalized_input = _normalize_input(input_data, request.headers.get("Idempotency-Key"))
    except ValueError as error:
        return JSONResponse(
            status_code=400,
            content={
                "code": "INVALID_WAKEUP_REQUEST",
                "message": str(error),
                "event_id": _extract_event_id(input_data),
            },
        )
    encoder = EventEncoder(accept=request.headers.get("accept"))
    agent = request.app.state.requirement_review_agent.clone()
    return StreamingResponse(
        event_generator(normalized_input, agent, encoder),
        media_type=encoder.get_content_type(),
    )


def _normalize_input(
    input_data: RunAgentInput, idempotency_key: str | None = None
) -> RunAgentInput:
    """把 AG-UI state、context 与唤醒消息整理为评审图输入。

    参数：
        input_data: 原始 AG-UI 运行输入。
    返回值：已合并 AgentBoard 上下文的 AG-UI 输入副本。
    """
    state_payload = input_data.state
    state_payload = state_payload if isinstance(state_payload, dict) else None
    forwarded_props = input_data.forwarded_props
    forwarded_props = forwarded_props if isinstance(forwarded_props, dict) else {}
    forwarded_payload = forwarded_props.get("agentboard")
    if not isinstance(state_payload, dict) or not isinstance(forwarded_payload, dict):
        raise ValueError("state 和 forwardedProps.agentboard 都必须包含唤醒对象")
    try:
        state_wakeup = WakeupRequest.model_validate(state_payload)
        forwarded_wakeup = WakeupRequest.model_validate(forwarded_payload)
    except ValidationError as error:
        raise ValueError("唤醒载荷不符合 WakeupRequest 定义：" + str(error)) from error
    if state_wakeup != forwarded_wakeup:
        raise ValueError("state 与 forwardedProps.agentboard 中的唤醒载荷不一致")
    if not idempotency_key:
        raise ValueError("必须提供 Idempotency-Key 请求头")
    if idempotency_key != state_wakeup.event_id:
        raise ValueError("Idempotency-Key 必须与唤醒载荷 event_id 一致")

    context: dict[str, Any] = state_wakeup.model_dump(mode="json")
    agent_context: list[dict[str, Any]] = []
    for item in input_data.context or []:
        value = item.value
        if isinstance(value, dict):
            agent_context.append(value)
        elif isinstance(value, str):
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError:
                decoded = None
            if isinstance(decoded, dict):
                agent_context.append(decoded)
        elif item.description:
            agent_context.append({str(item.description): value})
    if agent_context:
        context["agui_context"] = agent_context
    state = state_wakeup.model_dump(mode="json")
    state["board_context"] = context
    state["wakeup_request"] = state_wakeup.model_dump(mode="json")
    return input_data.model_copy(update={"state": state})


def _extract_event_id(input_data: RunAgentInput) -> str | None:
    """从唤醒 state 提取错误响应需要回显的 event_id。

    参数：
        input_data: 原始 AG-UI 运行输入。
    返回值：存在字符串 event_id 时返回该值，否则返回 None。
    """
    state = input_data.state
    event_id = state.get("event_id") if isinstance(state, dict) else None
    return event_id if isinstance(event_id, str) else None
