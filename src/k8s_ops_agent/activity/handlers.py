"""按 AG-UI 事件类型构建活动时间线。"""

import json
from collections.abc import Iterator
from typing import Any, Protocol

from ag_ui.core.events import (
    BaseEvent,
    EventType,
    CustomEvent,
    TextMessageStartEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
)

from k8s_ops_agent import graph_node_constants as nodes
from a2a_client.graph import A2A_ARTIFACT_EVENT, A2A_PROGRESS_EVENT
from k8s_ops_agent.approve.mcp_tool import tool_approval_request_id

from .state import ActivityState, iso_now, timestamp_ms


class EventHandler(Protocol):
    """单个 AG-UI 事件的处理策略。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """处理输入事件并按发送顺序产生输出事件。

        参数：event 为原始事件，state 为本次运行的活动状态。
        返回值：按发送顺序产生原始事件或活动事件的迭代器。
        """
        ...


def _a2a_error_summary(message: Any) -> str | None:
    """提取 A2A 状态消息中的安全错误摘要。

    参数：message 为 A2A TaskStatus.message 对象或其他消息值。
    返回值：最多 1000 字符的文本摘要；没有可用文本时返回 None。
    """
    if isinstance(message, str):
        return message[:1000] or None
    if not isinstance(message, dict):
        return None
    parts = message.get("parts")
    if not isinstance(parts, list):
        return None
    structured_text = _a2a_message_text(message)
    if structured_text:
        return structured_text[:1000]
    texts = [part["text"] for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str)]
    return "\n".join(texts)[:1000] or None


def _a2a_message_text(message: Any) -> str | None:
    """提取 A2A 消息 parts 中的文本内容。

    参数：message 为 A2A Message 字典或其他值。
    返回值：按 parts 顺序拼接的文本；没有文本时返回 None。
    """
    if not isinstance(message, dict):
        return None
    parts = message.get("parts")
    if not isinstance(parts, list):
        return None
    texts = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str):
            texts.append(part["text"])
            continue
        data = part.get("data")
        if isinstance(data, dict) and data.get("type") == "MESSAGE" and isinstance(data.get("text"), str):
            texts.append(data["text"])
    return "\n".join(texts) or None


def _a2a_tool_lifecycle(message: Any, state: ActivityState) -> Iterator[BaseEvent]:
    """把扩展 A2A 消息中的工具生命周期映射为远端工具活动。

    参数：message 为包含 data part 的 A2A 消息；state 为当前活动状态。
    返回值：用于创建或更新 a2a_tool_execution 条目的活动增量。
    """
    if not isinstance(message, dict) or not isinstance(message.get("parts"), list):
        return

    for part in message["parts"]:
        if not isinstance(part, dict):
            continue
        data = part.get("data")
        if not isinstance(data, dict):
            continue
        event_type = data.get("type")
        if event_type == "MESSAGE":
            # MESSAGE 文本随父级 a2a_task 的原始 update 保留，避免为同一协议事件重复建活动。
            continue
        if event_type not in {"TOOL_EXECUTION_START", "TOOL_EXECUTION_END"}:
            continue

        tool_call_id = data.get("toolCallId") or part.get("toolCallId") or data.get("toolName")
        if not isinstance(tool_call_id, str) or not tool_call_id:
            tool_call_id = f"a2a-tool-{state.sequence + 1}"

        if event_type == "TOOL_EXECUTION_START":
            tool_name = data.get("toolName")
            if not isinstance(tool_name, str) or not tool_name:
                tool_name = "远端工具"
            arguments = data.get("arguments")
            item, delta = state.add_activity("a2a_tool_execution", tool_name, {
                "tool": {"name": tool_name, "server": "a2a-agent"},
                "correlation": {"toolCallId": tool_call_id},
                "input": arguments if isinstance(arguments, dict) else {"value": arguments},
            })
            state.active_by_tool_call[tool_call_id] = item
            yield delta
            continue

        item = state.active_by_tool_call.pop(tool_call_id, None)
        if item is None:
            # 某些 SDK 只在结束事件补发 toolCallId；用工具名关联尚未结束的同名调用。
            tool_name = data.get("toolName")
            if isinstance(tool_name, str) and tool_name:
                fallback = next(
                    (
                        (active_id, active_item)
                        for active_id, active_item in state.active_by_tool_call.items()
                        if active_item.get("type") == "a2a_tool_execution"
                        and active_item.get("tool", {}).get("name") == tool_name
                    ),
                    None,
                )
                if fallback is not None:
                    active_id, item = fallback
                    state.active_by_tool_call.pop(active_id, None)
        # 远端状态和退出码共同决定活动结果，原始结果仍保留在输出中。
        error = data.get("error")
        result = data.get("result")
        tool_status = data.get("status")
        exit_code = data.get("exitCode")
        failed = bool(error) or (
            isinstance(tool_status, str) and tool_status.casefold() in {"error", "failed", "failure"}
        ) or (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0)
        if tool_status is not None or exit_code is not None:
            result = {
                **({"result": result} if result is not None else {}),
                **({"status": tool_status} if tool_status is not None else {}),
                **({"exitCode": exit_code} if exit_code is not None else {}),
            }
        error_summary = str(error)[:1000] if error else (
            f"远端工具退出码：{exit_code}"
            if failed and isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0
            else f"远端工具状态：{tool_status}" if failed and tool_status else None
        )
        if item is not None:
            values = {
                "status": "failed" if failed else "completed",
                "finishedAt": iso_now(),
                "output": result,
                "error": error_summary,
            }
            if tool_call_id != item.get("correlation", {}).get("toolCallId"):
                values["correlation"] = {"toolCallId": tool_call_id}
            yield state.update_activity(item, values)
        else:
            # 收到结束事件但没有匹配的开始事件时，仍为这次远端调用生成最终活动。
            _, delta = state.add_activity("a2a_tool_execution", data.get("toolName") or "远端工具", {
                "tool": {"name": data.get("toolName") or "远端工具", "server": "a2a-agent"},
                "correlation": {"toolCallId": tool_call_id},
                "status": "failed" if failed else "completed",
                "finishedAt": iso_now(),
                "output": result,
                "error": error_summary,
            })
            yield delta


def _a2a_message_events(message: Any, remote_state: Any, state: ActivityState) -> Iterator[BaseEvent]:
    """将工作状态中的 A2A MESSAGE part 转成 AG-UI 文本消息事件。

    参数：message 为 A2A TaskStatus.message；remote_state 为 A2A 任务状态；state 为当前活动状态。
    返回值：按消息开始、文本内容、消息结束顺序产生的 AG-UI 事件。
    """
    if remote_state != "TASK_STATE_WORKING" or not isinstance(message, dict):
        return
    parts = message.get("parts")
    if not isinstance(parts, list):
        return

    for index, part in enumerate(parts):
        data = part.get("data") if isinstance(part, dict) else None
        if not isinstance(data, dict) or data.get("type") != "MESSAGE":
            continue
        text = data.get("text")
        if not isinstance(text, str):
            continue
        message_id = message.get("messageId")
        if not isinstance(message_id, str) or not message_id:
            message_id = f"a2a-{message.get('taskId') or 'message'}-{state.sequence + 1}-{index}"
        # A2A agent 角色映射为 AG-UI assistant；按协议消息 ID 累计最终回复文本。
        state.final_message_id = message_id
        state.final_message_parts.append(text)
        yield TextMessageStartEvent(timestamp=timestamp_ms(), message_id=message_id, role="assistant")
        yield TextMessageContentEvent(timestamp=timestamp_ms(), message_id=message_id, delta=text)
        yield TextMessageEndEvent(timestamp=timestamp_ms(), message_id=message_id)


class RawEventHandler:
    """过滤 A2A 进度的原始副本，其他 RAW 事件照常转发。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """过滤将由 CUSTOM 事件处理的 A2A 进度 RAW 副本。

        参数：event 为 RAW 事件，state 为本次运行的活动状态。
            返回值：普通 RAW 事件；A2A 进度副本不产生输出。
        """
        raw = event.event
        if not (
            isinstance(raw, dict)
            and raw.get("event") == "on_custom_event"
            and raw.get("name") == A2A_PROGRESS_EVENT
        ):
            yield event
            return

        # LangGraphAgent 还会为同一 on_custom_event 发出 AG-UI CUSTOM；由 CUSTOM 唯一创建 activity。
        return


def _a2a_progress_activity(progress: Any, state: ActivityState) -> Iterator[BaseEvent]:
    """把 A2A progress payload 转成活动时间线增量。

    参数：progress 为 A2A_PROGRESS_EVENT 的 value；state 为当前运行活动状态。
    返回值：活动快照（如尚未发送）及对应活动增量。
    """
    if not isinstance(progress, dict):
        return

    # A2A JSON 编码器可能输出协议名称或数值枚举；两种形式都归一到 schema 状态。
    task_id = progress.get("taskId") or ""
    task_status = progress.get("status")
    task_status = task_status if isinstance(task_status, dict) else {}
    remote_state = task_status.get("state")
    state_names = {
        0: "TASK_STATE_UNSPECIFIED",
        1: "TASK_STATE_SUBMITTED",
        2: "TASK_STATE_WORKING",
        3: "TASK_STATE_COMPLETED",
        4: "TASK_STATE_FAILED",
        5: "TASK_STATE_CANCELED",
        6: "TASK_STATE_INPUT_REQUIRED",
        7: "TASK_STATE_REJECTED",
        8: "TASK_STATE_AUTH_REQUIRED",
    }
    if isinstance(remote_state, int) and not isinstance(remote_state, bool):
        remote_state = state_names.get(remote_state, remote_state)
    update = progress.get("update")
    update = update if isinstance(update, dict) else {}
    message = task_status.get("message")
    if message is None:
        message = update.get("message")
    message_text = _a2a_message_text(message)
    if remote_state == "TASK_STATE_COMPLETED" and message_text:
        # 保存远端完成答复的文本供 RUN_FINISHED 使用。
        state.a2a_completed_text = message_text
    elif remote_state == "TASK_STATE_FAILED":
        # 失败状态消息或 artifact 是远端失败任务唯一可交付的诊断结果。
        state.a2a_failed_text = message_text or _a2a_error_summary(message)
    status = {
        "TASK_STATE_COMPLETED": "completed",
        "TASK_STATE_FAILED": "failed",
        "TASK_STATE_CANCELED": "cancelled",
        "TASK_STATE_REJECTED": "rejected",
        "TASK_STATE_INPUT_REQUIRED": "awaiting_input",
        "TASK_STATE_AUTH_REQUIRED": "awaiting_auth",
    }.get(remote_state, "running")
    progress_output = {
        "taskId": task_id,
        "status": task_status,
        "update": update,
    }
    values = {
        "correlation": {"taskId": task_id},
        "status": status,
        "output": progress_output,
        "error": _a2a_error_summary(task_status.get("message")) if status == "failed" else None,
        "finishedAt": iso_now() if status in {"completed", "failed", "cancelled", "rejected"} else None,
    }
    yield from state.ensure_snapshot()
    activity_key = task_id or "__unknown_task__"
    activity = state.a2a_activities.get(activity_key)
    if activity is None:
        state.latest_a2a_activity, delta = state.add_activity("a2a_task", "Coding Agent", values)
        state.a2a_activities[activity_key] = state.latest_a2a_activity
        # 新增 patch 直接包含完整状态，避免先插入后重复发送相同字段更新。
        yield delta
    else:
        state.latest_a2a_activity = activity
        # 同一Coding Agent的状态更新复用原活动，直到Coding Agent进入终态。
        yield state.update_activity(activity, values)
    yield from _a2a_tool_lifecycle(message, state)
    yield from _a2a_message_events(message, remote_state, state)


class CustomEventHandler:
    """将指定 AG-UI CUSTOM 事件转换为Coding Agent活动。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """处理 A2A progress 自定义事件，其他 CUSTOM 事件照常透传。

        参数：event 为 AG-UI CUSTOM 事件；state 为本次运行活动状态。
        返回值：A2A 活动快照/增量，或未识别的原始自定义事件。
        """
        if getattr(event, "name", None) != A2A_PROGRESS_EVENT:
            if getattr(event, "name", None) == A2A_ARTIFACT_EVENT:
                yield event
                return
            yield event
            return
        yield from _a2a_progress_activity(getattr(event, "value", None), state)


_STEP_ACTIVITY_TYPES = {
    nodes.ROUTE_TURN: ("mode_selection", "模式选择"),
    nodes.ASSISTANT: ("reasoning", "Thinking"),
    nodes.ASSESS_POD: ("reasoning", "Thinking"),
    nodes.FINALIZE: ("model_summary", "模型总结"),
    nodes.A2A_FALLBACK: ("model_summary", "模型总结"),
    nodes.APPROVE_POD_HANDOFF: ("tool_execution", "analyze_pod_issue"),
}


class StepStartedHandler:
    """为已配置的步骤创建活动条目。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """开始收集当前步骤的消息。

        参数：event 为步骤开始事件，state 为本次运行的活动状态。
        返回值：可选的活动增量及原始步骤开始事件。
        """
        step_name = getattr(event, "step_name", None)
        if step_name in _STEP_ACTIVITY_TYPES:
            state.step_parts.clear()
            state.step_reasoning_id = None
            state.active_step_name = step_name
            activity_type, title = _STEP_ACTIVITY_TYPES[step_name]
            extra = None
            if step_name == nodes.APPROVE_POD_HANDOFF:
                request_id = tool_approval_request_id(
                    state.content["run"]["threadId"], f"handoff:{state.content['run']['runId']}"
                )
                extra = {
                    "tool": {"name": "analyze_pod_issue", "server": "a2a-agent"},
                    "correlation": {"toolCallId": request_id},
                    "request_id": request_id,
                }
            state.step_activity, delta = state.add_activity(activity_type, title, extra)
            yield delta
        yield event


class StepFinishedHandler:
    """结束当前步骤活动并记录已收集的消息。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """在步骤名匹配时完成活动。

        参数：event 为步骤结束事件，state 为本次运行的活动状态。
        返回值：可选的活动增量及原始步骤结束事件。
        """
        step_name = getattr(event, "step_name", None)
        if (
            step_name in _STEP_ACTIVITY_TYPES
            and step_name == state.active_step_name
            and state.step_activity is not None
        ):
            yield state.update_activity(state.step_activity, {
                "status": "completed",
                "finishedAt": iso_now(),
                "output": state.step_output(),
            })
            state.step_activity = None
            state.active_step_name = None
            state.step_parts.clear()
        yield event


def _append_text(event: Any, state: ActivityState) -> None:
    """将助手文本片段追加到最终消息及当前步骤。

    参数：event 为带文本片段的事件，state 为本次运行的活动状态。
    返回值：无。
    """
    message_id = event.message_id or state.final_message_id
    if message_id and message_id == state.final_message_id and event.delta:
        state.final_message_parts.append(event.delta)
        if state.step_activity is not None:
            state.step_parts.setdefault(("text", message_id), []).append(event.delta)


class TextMessageStartHandler:
    """开始收集新的助手消息。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """在助手消息开始时重置累计文本。

        参数：event 为文本开始事件，state 为本次运行的活动状态。
        返回值：原始文本开始事件。
        """
        if event.role == "assistant" and event.message_id:
            state.final_message_id = event.message_id
            state.final_message_parts = []
        yield event


class TextMessageContentHandler:
    """收集当前助手消息的文本。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """追加匹配当前助手消息的内容。

        参数：event 为文本内容事件，state 为本次运行的活动状态。
        返回值：原始文本内容事件。
        """
        _append_text(event, state)
        yield event


class TextMessageChunkHandler:
    """处理可同时携带消息标识与文本的分块事件。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """切换到新的助手消息并追加分块内容。

        参数：event 为文本分块事件，state 为本次运行的活动状态。
        返回值：原始文本分块事件。
        """
        if event.role == "assistant" and event.message_id and event.message_id != state.final_message_id:
            state.final_message_id = event.message_id
            state.final_message_parts = []
        _append_text(event, state)
        yield event


class ReasoningMessageStartHandler:
    """记录当前步骤的推理消息标识。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """记录开始接收的推理消息。

        参数：event 为推理开始事件，state 为本次运行的活动状态。
        返回值：原始推理开始事件。
        """
        if state.step_activity is not None:
            state.step_reasoning_id = event.message_id
        yield event


class ReasoningMessageContentHandler:
    """将推理内容和推理分块中的增量追加到当前步骤。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """按推理消息标识累计当前步骤的推理内容。

        参数：event 为推理内容或分块事件，state 为本次运行的活动状态。
        返回值：原始推理事件。
        """
        if state.step_activity is not None:
            state.step_reasoning_id = event.message_id or state.step_reasoning_id
            if state.step_reasoning_id and event.delta:
                state.step_parts.setdefault(("reasoning", state.step_reasoning_id), []).append(event.delta)
        yield event


class ReasoningMessageEndHandler:
    """清除当前步骤的推理消息标识。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """结束当前推理消息的接收。

        参数：event 为推理结束事件，state 为本次运行的活动状态。
        返回值：原始推理结束事件。
        """
        if state.step_activity is not None:
            state.step_reasoning_id = None
        yield event


class ToolCallStartHandler:
    """为工具调用创建活动条目。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """登记工具调用标识及其活动条目。

        参数：event 为工具调用开始事件，state 为本次运行的活动状态。
        返回值：活动增量及原始工具调用开始事件。
        """
        item, delta = state.add_activity("tool_execution", event.tool_call_name, {
            "tool": {"name": event.tool_call_name},
            "correlation": {"toolCallId": event.tool_call_id},
            "input": {},
        })
        state.active_by_tool_call[event.tool_call_id] = item
        yield delta
        yield event


class ToolCallResultHandler:
    """将工具结果写入关联的活动条目。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """结束有匹配条目的工具调用并保留其结果。

        参数：event 为工具调用结果事件，state 为本次运行的活动状态。
        返回值：可选的活动增量及原始工具结果事件。
        """
        item = state.active_by_tool_call.pop(event.tool_call_id, None)
        if item:
            result = getattr(event, "result", None)
            failed = getattr(result, "status", None) == "error"
            failed = failed or bool((getattr(event, "metadata", None) or {}).get("isError"))
            if isinstance(result, str):
                failed = result.startswith("Tool call failed (")
            if isinstance(result, dict):
                failed = failed or bool(result.get("isError", result.get("is_error", False)))
                if failed:
                    result = result.get("content", result)
            try:
                normalized = json.loads(json.dumps(result, ensure_ascii=False, default=str))
            except (TypeError, ValueError):
                normalized = {"summary": str(result)[:2000]}
            yield state.update_activity(item, {
                "status": "failed" if failed else "completed",
                "finishedAt": iso_now(),
                "output": normalized,
                "error": str(result)[:1000] if failed else None,
            })
        yield event


class RunStartedHandler:
    """发送运行开始事件和初始活动快照。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """转发运行开始事件并按需发送快照。

        参数：event 为运行开始事件，state 为本次运行的活动状态。
        返回值：原始运行开始事件及可选的活动快照。
        """
        yield event
        yield from state.ensure_snapshot()


def _mark_approval_activities(outcome: Any, state: ActivityState) -> Iterator[BaseEvent]:
    """根据审批中断关联工具调用，并补齐图节点直接发起的工具活动。

    参数：outcome 为运行中断结果，state 为本次运行的活动状态。
    返回值：工具活动的创建与待审批状态增量。
    """
    thread_id = state.content["run"]["threadId"]
    by_request_id = {
        item.get("request_id", tool_approval_request_id(thread_id, call_id)): item
        for call_id, item in state.active_by_tool_call.items()
    }
    for interrupt in outcome.interrupts:
        request = (interrupt.metadata or {}).get("langgraph", {}).get("raw")
        if not isinstance(request, dict) or request.get("type") != "approval_request":
            continue
        request_id = request["request_id"]
        item = by_request_id.get(request_id)
        if (
            item is None
            and state.active_step_name == nodes.APPROVE_POD_HANDOFF
            and state.step_activity is not None
        ):
            item = state.step_activity
            yield state.update_activity(item, {
                "type": "tool_execution",
                "correlation": {"toolCallId": request_id},
                "request_id": request_id,
            })
            by_request_id[request_id] = item
        if item is None:
            tool_name = request["tool_name"]
            item, delta = state.add_activity("tool_execution", tool_name, {
                "tool": {"name": tool_name},
                "correlation": {"toolCallId": request_id},
                "request_id": request_id,
            })
            by_request_id[request_id] = item
            yield delta
        elif item.get("type") == "tool_execution":
            # 审批请求中记录的 ID 是权威值，确保活动满足 UUID 约束。
            yield state.update_activity(item, {
                "correlation": {"toolCallId": request_id},
                "request_id": request_id,
            })
        elif item.get("type") == "a2a_tool_execution":
            # A2A 扩展工具由远端执行，不属于本地 MTAP 审批请求。
            continue
        yield state.update_activity(item, {
            "status": "awaiting_approval",
            "finishedAt": None,
            "request_id": request_id,
        })


def _finish_run(
    state: ActivityState,
    status: str,
    error: str | None,
    interrupted: bool,
    *,
    approval_activities_marked: bool = False,
) -> Iterator[BaseEvent]:
    """收尾尚未结束的活动并更新运行状态。

    参数：state 为本次运行的活动状态，status 为运行终态，error 为错误信息，
        interrupted 表示运行是否暂停等待审批，approval_activities_marked 表示已按审批请求更新工具活动。
    返回值：按Coding Agent、步骤、工具调用、运行的顺序产生相关增量事件。
    """
    latest_a2a_activity = state.latest_a2a_activity
    if status == "failed" and latest_a2a_activity is not None and latest_a2a_activity["status"] == "running":
        yield state.update_activity(latest_a2a_activity, {
            "status": "failed",
            "finishedAt": iso_now(),
            "error": error,
        })

    terminal = "completed" if status == "completed" else status
    if state.step_activity is not None:
        step_status = "awaiting_approval" if interrupted and state.step_activity.get("type") == "tool_execution" else terminal
        yield state.update_activity(state.step_activity, {
            "status": step_status,
            "finishedAt": None if interrupted else iso_now(),
            "output": state.step_output(),
        })
    for item in state.active_by_tool_call.values():
        if item["status"] == "running" and not approval_activities_marked:
            yield state.update_activity(item, {
                "status": terminal,
                "finishedAt": None if terminal == "awaiting_approval" else iso_now(),
            })

    now = iso_now()
    values = {
        "status": status,
        "updatedAt": now,
        "finishedAt": now,
        "error": (error[:1000] or None) if error is not None else None,
    }
    state.content["run"].update(values)
    yield state.patch([
        {"op": "replace", "path": f"/run/{key}", "value": value}
        for key, value in values.items()
    ])


class RunFinishedHandler:
    """处理运行成功或暂停等待审批。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """填写成功结果并收尾运行中的活动。

        参数：event 为运行结束事件，state 为本次运行的活动状态。
        返回值：可选快照、活动增量及原始运行结束事件。
        """
        yield from state.ensure_snapshot()
        outcome = getattr(event, "outcome", None)
        interrupted = getattr(outcome, "type", None) == "interrupt"
        if not interrupted and state.a2a_failed_text is not None:
            event.result = state.a2a_failed_text
        elif not interrupted and state.a2a_completed_text is not None:
            event.result = state.a2a_completed_text
        elif not interrupted and state.final_message_parts:
            event.result = "".join(state.final_message_parts)
        event.timestamp = event.timestamp or timestamp_ms()
        status = "awaiting_approval" if interrupted else (
            "failed" if state.a2a_failed_text is not None else "completed"
        )
        approval_activities_marked = False
        if interrupted:
            for delta in _mark_approval_activities(outcome, state):
                approval_activities_marked = True
                yield delta
        yield from _finish_run(
            state, status, state.a2a_failed_text if status == "failed" else None, interrupted,
            approval_activities_marked=approval_activities_marked,
        )
        yield event


class RunErrorHandler:
    """处理运行失败。"""

    def handle(self, event: Any, state: ActivityState) -> Iterator[BaseEvent]:
        """记录运行错误并结束仍在运行的活动。

        参数：event 为运行错误事件，state 为本次运行的活动状态。
        返回值：可选快照、活动增量及原始运行错误事件。
        """
        yield from state.ensure_snapshot()
        interrupted = getattr(getattr(event, "outcome", None), "type", None) == "interrupt"
        yield from _finish_run(state, "failed", str(getattr(event, "message", "")), interrupted)
        yield event


_REASONING_CONTENT = ReasoningMessageContentHandler()
EVENT_HANDLERS: dict[EventType, EventHandler] = {
    EventType.RAW: RawEventHandler(),
    EventType.CUSTOM: CustomEventHandler(),
    EventType.STEP_STARTED: StepStartedHandler(),
    EventType.STEP_FINISHED: StepFinishedHandler(),
    EventType.TEXT_MESSAGE_START: TextMessageStartHandler(),
    EventType.TEXT_MESSAGE_CONTENT: TextMessageContentHandler(),
    EventType.TEXT_MESSAGE_CHUNK: TextMessageChunkHandler(),
    EventType.REASONING_MESSAGE_START: ReasoningMessageStartHandler(),
    EventType.REASONING_MESSAGE_CONTENT: _REASONING_CONTENT,
    EventType.REASONING_MESSAGE_CHUNK: _REASONING_CONTENT,
    EventType.REASONING_MESSAGE_END: ReasoningMessageEndHandler(),
    EventType.TOOL_CALL_START: ToolCallStartHandler(),
    EventType.TOOL_CALL_RESULT: ToolCallResultHandler(),
    EventType.RUN_STARTED: RunStartedHandler(),
    EventType.RUN_FINISHED: RunFinishedHandler(),
    EventType.RUN_ERROR: RunErrorHandler(),
}
