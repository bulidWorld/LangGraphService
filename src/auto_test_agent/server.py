"""自动测试 A2A agent 的 AG-UI HTTP 服务。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from ag_ui.core.types import RunAgentInput
from ag_ui.encoder import EventEncoder
from ag_ui_langgraph import LangGraphAgent
from fastapi import APIRouter, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool

from auto_test_agent.graph import AutoTestRequestError, build_graph
from graph_constants import AUTO_TEST_AGENT
from k8s_ops_agent.activity.events import event_generator
from k8s_ops_agent.db_config import database_conninfo
from k8s_ops_agent.middleware import AccessLogMiddleware
from k8s_ops_agent.resume_validation import validate_resume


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
    """初始化 checkpoint 和 AG-UI agent，并在服务关闭时释放连接池。

    参数：
        app: 当前 FastAPI 应用。
    返回值：服务运行期间的异步生命周期上下文。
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
            name=AUTO_TEST_AGENT,
            graph=graph,
            description="Run automated tests for the user provided Git repository and branch",
            config={"recursion_limit": 100},
            enable_legacy_on_interrupt_event=False,
            emit_raw_events=True,
        )
        app.state.agent = agent
        app.state.auto_test_agent = agent
        yield
    finally:
        if _pool is not None and pool_open:
            await _pool.close()


router = APIRouter()

app = FastAPI(title="Auto Test A2A Agent", version="0.1.0", lifespan=lifespan)
app.add_middleware(AccessLogMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in os.getenv(
            "CORS_ORIGINS", "http://localhost:3000,http://localhost:5173"
        ).split(",")
        if origin.strip()
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


@router.post("/auto-test-agent", name="auto_test_agent_endpoint")
async def auto_test_agent_endpoint(
    input_data: RunAgentInput, request: Request
) -> StreamingResponse | JSONResponse:
    """校验代码仓和 branch 后运行 A2A 子图并返回 AG-UI SSE。

    参数：
        input_data: AG-UI 输入，包含用户消息和会话标识。
        request: 当前 HTTP 请求，用于读取 SSE Accept 头及应用状态。
    返回值：成功时返回 AG-UI SSE；参数缺失时返回 400 JSON。
    """
    try:
        normalized_input = await validate_resume(input_data, request)
        messages = normalized_input.messages
        if not messages:
            raise AutoTestRequestError("请在消息中提供代码仓库地址和 branch")
        from langchain_core.messages import HumanMessage

        last_message = messages[-1]
        if not isinstance(last_message, HumanMessage):
            raise AutoTestRequestError("最后一条消息必须是用户消息")
        from auto_test_agent.graph import extract_repository_and_branch

        extract_repository_and_branch(last_message.text)
    except AutoTestRequestError as error:
        return JSONResponse(status_code=400, content={"detail": str(error)})

    encoder = EventEncoder(accept=request.headers.get("accept"))
    request_agent = getattr(request.app.state, "auto_test_agent", request.app.state.agent).clone()
    return StreamingResponse(
        event_generator(input_data, normalized_input, request_agent, encoder),
        media_type=encoder.get_content_type(),
    )


app.add_api_route(
    "/agent",
    auto_test_agent_endpoint,
    methods=["POST"],
    name="auto_test_agent_compat_endpoint",
    include_in_schema=False,
)
app.include_router(router)
