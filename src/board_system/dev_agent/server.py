"""通过 AG-UI HTTP 接口提供 dev_agent。"""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator

from ag_ui.core.types import RunAgentInput
from ag_ui.encoder import EventEncoder
from ag_ui_langgraph import LangGraphAgent
from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool
from pydantic import ValidationError

from board_system.dev_agent.events import event_generator
from board_system.dev_agent.graph import build_graph
from board_system.dev_agent.state import WakeupRequest
from graph_constants import DEV_AGENT
from k8s_ops_agent.db_config import database_conninfo


DATABASE_CONNINFO = database_conninfo()
APP_ENV = os.getenv("APP_ENV", "development").lower()
if APP_ENV == "production" and not DATABASE_CONNINFO:
    raise RuntimeError("生产环境必须配置 DB_HOST、DB_PORT、DB_NAME、DB_USER 和 DB_PASSWORD")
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
    """初始化 dev_agent LangGraph 和 AG-UI agent。

    参数：app 为当前 FastAPI 应用实例。
    返回值：覆盖服务运行期的异步生命周期上下文。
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
        app.state.dev_agent_graph = graph
        app.state.dev_agent = LangGraphAgent(
            name=DEV_AGENT,
            graph=graph,
            description="Implement AgentBoard development tasks in a Git workspace with Codex SDK",
            config={"recursion_limit": 20},
            enable_legacy_on_interrupt_event=False,
            emit_raw_events=False,
        )
        yield
    finally:
        if _pool is not None and pool_open:
            await _pool.close()


router = APIRouter()


@router.post("/dev_agent/wakeup", name="dev_agent_wakeup")
async def dev_agent_wakeup(input_data: RunAgentInput, request: Request) -> Response:
    """校验 AgentBoard AG-UI 输入并返回 RUN_FINISHED.result SSE。

    参数：input_data 为 AG-UI RunAgentInput；request 用于访问请求头和 agent 实例。
    返回值：包含符合 dev-agent.yaml 的 AgentResult 的 SSE 响应。
    """

    try:
        normalized_input = normalize_input(
            input_data, request.headers.get("Idempotency-Key")
        )
    except ValueError as error:
        return JSONResponse(
            status_code=400,
            content={
                "code": "INVALID_WAKEUP_REQUEST",
                "message": str(error),
                "event_id": extract_event_id(input_data),
            },
        )
    encoder = EventEncoder(accept=request.headers.get("accept"))
    agent: LangGraphAgent = request.app.state.dev_agent.clone()
    return StreamingResponse(
        event_generator(normalized_input, agent, encoder),
        media_type=encoder.get_content_type(),
    )


def normalize_input(
    input_data: RunAgentInput, idempotency_key: str | None = None
) -> RunAgentInput:
    """校验 state 与 forwardedProps.agentboard 并整理图状态上下文。

    参数：input_data 为原始 AG-UI 请求；idempotency_key 为 HTTP 幂等请求头。
    返回值：state 中含唤醒对象、任务上下文和 AG-UI 原始 context 的输入副本。
    """

    state_payload = input_data.state if isinstance(input_data.state, dict) else None
    forwarded = input_data.forwarded_props
    forwarded = forwarded if isinstance(forwarded, dict) else {}
    forwarded_payload = forwarded.get("agentboard")
    if not isinstance(state_payload, dict) or not isinstance(forwarded_payload, dict):
        raise ValueError("state 和 forwardedProps.agentboard 都必须包含唤醒对象")
    try:
        state_wakeup = WakeupRequest.model_validate(state_payload)
        forwarded_wakeup = WakeupRequest.model_validate(forwarded_payload)
    except ValidationError as error:
        raise ValueError("唤醒载荷不符合 WakeupRequest 定义：" + str(error)) from error
    if state_wakeup != forwarded_wakeup:
        raise ValueError("state 与 forwardedProps.agentboard 中的唤醒载荷不一致")
    if not idempotency_key or idempotency_key != state_wakeup.event_id:
        raise ValueError("Idempotency-Key 必须与唤醒载荷 event_id 一致")
    context: dict[str, Any] = state_wakeup.model_dump(mode="json")
    agui_context = []
    for item in input_data.context or []:
        value = item.value
        if isinstance(value, dict):
            agui_context.append(value)
        elif isinstance(value, str):
            try:
                decoded = json.loads(value)
            except json.JSONDecodeError:
                decoded = None
            if isinstance(decoded, dict):
                agui_context.append(decoded)
        elif item.description:
            agui_context.append({str(item.description): value})
    if agui_context:
        context["agui_context"] = agui_context
    state = dict(state_payload)
    state["board_context"] = context
    state["wakeup_request"] = state_wakeup.model_dump(mode="json")
    return input_data.model_copy(update={"state": state})


def extract_event_id(input_data: RunAgentInput) -> str | None:
    """从原始 state 提取错误响应中的 event_id。

    参数：input_data 为原始 AG-UI 请求。
    返回值：state.event_id 为字符串时返回其内容，否则返回 None。
    """

    state = input_data.state
    value = state.get("event_id") if isinstance(state, dict) else None
    return value if isinstance(value, str) else None
