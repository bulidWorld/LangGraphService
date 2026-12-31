"""组合各业务 agent，并提供统一健康检查的 FastAPI 应用。"""

from __future__ import annotations

import os
from contextlib import AsyncExitStack, asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from auto_test_agent.server import lifespan as auto_test_lifespan
from auto_test_agent.server import router as auto_test_router
from agent_state.router import router as agent_state_router
from board_system.requirement_review_agent.server import lifespan as requirement_review_lifespan
from board_system.requirement_review_agent.server import router as requirement_review_router
from board_system.dev_agent.server import lifespan as dev_agent_lifespan
from board_system.dev_agent.server import router as dev_agent_router
from k8s_ops_agent.middleware import AccessLogMiddleware
from k8s_ops_agent.observability import logger
from k8s_ops_agent.server import lifespan as k8s_ops_lifespan
from k8s_ops_agent.server import router as k8s_ops_router


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """初始化两个 agent，并在应用关闭时依次释放资源。

    参数：
        app: 当前组合 FastAPI 应用。
    返回值：应用运行期间的异步生命周期上下文。
    """
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(k8s_ops_lifespan(app))
        await stack.enter_async_context(auto_test_lifespan(app))
        await stack.enter_async_context(requirement_review_lifespan(app))
        await stack.enter_async_context(dev_agent_lifespan(app))
        yield


app = FastAPI(title="LangGraph Agent Service", version="0.1.0", lifespan=lifespan)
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
SERVICE_NAME = "langgraph-service"

app.include_router(k8s_ops_router, prefix=f"/{SERVICE_NAME}")
app.include_router(auto_test_router, prefix=f"/{SERVICE_NAME}")
app.include_router(agent_state_router, prefix=f"/{SERVICE_NAME}")
app.include_router(requirement_review_router, prefix=f"/{SERVICE_NAME}")
app.include_router(dev_agent_router, prefix=f"/{SERVICE_NAME}")


@app.get(f"/{SERVICE_NAME}/health")
async def health(request: Request) -> dict[str, object]:
    """返回组合服务及已配置 agent 的健康状态。

    参数：
        request: 当前 HTTP 请求，用于读取应用级 agent 状态。
    返回值：服务状态及两个 agent 的标识。
    """
    logger.debug("Health check completed", extra={"log_type": "business"})
    agents = []
    for state_name in ("k8s_ops_agent", "auto_test_agent", "requirement_review_agent", "dev_agent"):
        agent = getattr(request.app.state, state_name, None)
        if agent is not None:
            agents.append({"name": agent.name})
    return {"status": "ok", "agents": agents}
