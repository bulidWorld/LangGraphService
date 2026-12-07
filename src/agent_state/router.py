"""线程状态查询路由及 LangGraph 状态转换逻辑。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

router = APIRouter(tags=["thread-state"])


def _message_to_response(
    message: Any, checkpoint_timestamp: str | None = None
) -> dict[str, Any]:
    """将 LangChain 消息转换为 REST 契约定义的消息对象。

    参数：
        message: LangGraph 状态中的 LangChain 消息或兼容字典。
        checkpoint_timestamp: 从消息对应检查点历史中推导出的时间戳。
    返回值：包含 id、type、content 和 timestamp 的消息字典。
    """
    if isinstance(message, dict):
        message_id = message.get("id")
        message_type = message.get("type", "unknown")
        content = message.get("content", "")
    else:
        message_id = getattr(message, "id", None)
        message_type = getattr(message, "type", "unknown")
        content = getattr(message, "content", "")

    return {
        "id": str(message_id) if message_id is not None else "",
        "type": str(message_type),
        "content": content,
        "timestamp": _message_timestamp(message) or checkpoint_timestamp,
    }


def _message_timestamp(message: Any) -> str | None:
    """读取消息自带的时间戳元数据。

    参数：
        message: LangChain 消息对象或兼容字典。
    返回值：消息元数据中的 ISO 8601 时间戳；不存在时返回 None。
    """
    if isinstance(message, dict):
        direct_timestamp = message.get("timestamp")
        additional_kwargs = message.get("additional_kwargs") or {}
        response_metadata = message.get("response_metadata") or {}
    else:
        direct_timestamp = getattr(message, "timestamp", None)
        additional_kwargs = getattr(message, "additional_kwargs", None) or {}
        response_metadata = getattr(message, "response_metadata", None) or {}

    timestamp = (
        direct_timestamp
        or additional_kwargs.get("timestamp")
        or response_metadata.get("timestamp")
    )
    return str(timestamp) if timestamp is not None else None


async def _read_graph_state(graph: Any, thread_id: str) -> dict[str, Any] | None:
    """从指定 graph 读取线程快照，无此线程检查点时返回空值。

    参数：
        graph: 已编译的 LangGraph graph。
        thread_id: 要查询的线程唯一标识。
    返回值：符合 REST 契约的状态对象；没有检查点时返回 None。
    """
    snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
    configurable = (getattr(snapshot, "config", None) or {}).get("configurable", {})
    checkpoint_id = configurable.get("checkpoint_id")
    values = getattr(snapshot, "values", None) or {}

    # 无检查点时 LangGraph 可能返回空快照，不能将其误认为有效线程状态。
    if not checkpoint_id:
        return None

    messages = values.get("messages", [])
    timestamps = await _message_timestamps(graph, thread_id, messages)
    return {
        "values": {
            "messages": [
                _message_to_response(item, timestamps.get(_message_id(item)))
                for item in messages
            ]
        },
        "next": list(getattr(snapshot, "next", None) or []),
        "checkpoint": {"thread_id": thread_id, "checkpoint_id": checkpoint_id},
    }


def _message_id(message: Any) -> str:
    """读取消息标识，用于关联检查点历史中的消息时间。

    参数：
        message: LangChain 消息对象或兼容字典。
    返回值：消息标识；消息没有标识时返回空字符串。
    """
    message_id = (
        message.get("id")
        if isinstance(message, dict)
        else getattr(message, "id", None)
    )
    return str(message_id) if message_id is not None else ""


async def _message_timestamps(
    graph: Any, thread_id: str, messages: list[Any]
) -> dict[str, str | None]:
    """从线程检查点历史中推导每条消息首次进入状态的时间。

    参数：
        graph: 已编译的 LangGraph graph。
        thread_id: 要查询的线程唯一标识。
        messages: 当前状态中的消息列表。
    返回值：以消息 ID 为键、ISO 8601 时间戳为值的映射。
    """
    timestamps = {
        _message_id(message): _message_timestamp(message) for message in messages
    }
    unresolved_ids = {message_id for message_id, value in timestamps.items() if value is None}
    if not unresolved_ids:
        return timestamps

    config = {"configurable": {"thread_id": thread_id}}
    async for snapshot in graph.aget_state_history(config):
        created_at = getattr(snapshot, "created_at", None)
        if not created_at:
            continue
        snapshot_values = getattr(snapshot, "values", None) or {}
        for message in snapshot_values.get("messages", []):
            message_id = _message_id(message)
            # 历史按新到旧遍历；持续覆盖后保留该消息最早出现的检查点时间。
            if message_id in unresolved_ids:
                timestamps[message_id] = created_at

    return timestamps


@router.get("/threads/{thread_id}/state", name="get_thread_state")
async def get_thread_state(thread_id: str, request: Request) -> dict[str, Any]:
    """根据 thread_id 查询各 agent 保存的线程消息状态。

    参数：
        thread_id: 要查询的线程唯一标识。
        request: 当前请求，用于读取应用启动时创建的 LangGraph graph。
    返回值：包含状态值、待执行节点和检查点标识的线程快照。
    """
    if not thread_id.strip():
        raise HTTPException(status_code=422, detail="Invalid thread_id")

    # 两个 agent 使用各自的 graph；按顺序查找第一个包含检查点的状态。
    graphs = (
        getattr(request.app.state, "graph", None),
        getattr(request.app.state, "auto_test_graph", None),
    )
    for graph in graphs:
        if graph is None:
            continue
        state = await _read_graph_state(graph, thread_id)
        if state is not None:
            return state

    return {
        "values": {"messages": []},
        "next": [],
        "checkpoint": {"thread_id": thread_id, "checkpoint_id": ""},
    }
