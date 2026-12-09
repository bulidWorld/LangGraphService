"""验证 A2A 进度活动输出符合活动 JSON Schema。"""

from __future__ import annotations

import json
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import Mock

import jsonschema
import yaml
from ag_ui.core.events import CustomEvent, EventType, RunFinishedEvent, RunStartedEvent, TextMessageChunkEvent
from ag_ui.core.types import RunAgentInput
from ag_ui.encoder import EventEncoder

from a2a_client.graph import A2A_PROGRESS_EVENT
from k8s_ops_agent.activity.events import event_generator
from k8s_ops_agent.activity.handlers import CustomEventHandler
from k8s_ops_agent.activity.state import ActivityState


class A2AToolStreamTest(unittest.IsolatedAsyncioTestCase):
    """验证服务通过 SSE 活动增量发送远端工具调用。"""

    async def test_remote_tool_calls_only_emit_activity_updates(self) -> None:
        """重放四次远端工具调用，并覆盖仅在结束时提供调用标识的兼容路径。

        参数：无。
        返回值：无；SSE 活动缺失、顺序错误或出现工具调用事件时断言失败。
        """
        request = RunAgentInput(thread_id="thread-test", run_id="run-test", messages=[])
        calls = (
            ("exec-1", "commandExecution"),
            ("exec-2", "commandExecution"),
            ("exec-3", "fileChange"),
            ("exec-4", "commandExecution"),
            ("exec-5", "commandExecution"),
        )
        events = [RunStartedEvent(thread_id=request.thread_id, run_id=request.run_id)]
        for call_id, name in calls:
            for phase in ("START", "END"):
                data = {"type": f"TOOL_EXECUTION_{phase}", "toolName": name}
                if call_id != "exec-5" or phase == "END":
                    data["toolCallId"] = call_id
                if phase == "END":
                    data.update(status="completed", result="模拟工具结果")
                else:
                    data["arguments"] = {"value": "模拟工具参数"}
                events.append(CustomEvent(name=A2A_PROGRESS_EVENT, value={
                    "taskId": "task-tools",
                    "status": {"state": "TASK_STATE_WORKING", "message": {"parts": [{"data": data}]}},
                }))
        events.append(CustomEvent(name=A2A_PROGRESS_EVENT, value={
            "taskId": "task-tools",
            "status": {"state": "TASK_STATE_COMPLETED"},
        }))
        events.append(RunFinishedEvent(thread_id=request.thread_id, run_id=request.run_id))

        async def run(_request: RunAgentInput) -> AsyncIterator[RunStartedEvent | CustomEvent | RunFinishedEvent]:
            """模拟适配器依次产生远端进度和运行事件。

            参数：_request 为服务传入的运行请求。
            返回值：按接收顺序产生模拟事件的异步生成器。
            """
            for event in events:
                yield event

        agent = Mock(run=run)
        payloads = [
            json.loads(chunk.removeprefix("data: "))
            async for chunk in event_generator(request, request, agent, EventEncoder())
        ]
        self.assertEqual(payloads[-1]["type"], "RUN_FINISHED")
        self.assertFalse(any(payload["type"].startswith("TOOL_CALL_") for payload in payloads))
        patches = [
            patch
            for payload in payloads if payload["type"] == "ACTIVITY_DELTA"
            for patch in payload["patch"]
        ]
        tools = [
            patch["value"] for patch in patches
            if patch["op"] == "add" and patch["value"].get("type") == "a2a_tool_execution"
        ]
        self.assertEqual(
            [tool["correlation"]["toolCallId"] for tool in tools],
            ["exec-1", "exec-2", "exec-3", "exec-4", "commandExecution"],
        )
        for tool in tools:
            self.assertEqual(tool["status"], "running")
            self.assertEqual(tool["input"], {"value": "模拟工具参数"})
            path = f"/events/{tool['sequence'] - 1}"
            updates = {patch["path"]: patch["value"] for patch in patches if patch["path"].startswith(path + "/")}
            self.assertEqual(updates[f"{path}/status"], "completed")
            self.assertEqual(updates[f"{path}/output"]["result"], "模拟工具结果")
        self.assertEqual(updates[f"{path}/correlation"], {"toolCallId": "exec-5"})

    async def test_completed_remote_message_takes_precedence(self) -> None:
        """验证远端完成消息优先于本地文本，并能保留到 SSE 结束事件。

        参数：无。
        返回值：无；结束事件未携带远端消息时断言失败。
        """
        request = RunAgentInput(thread_id="thread-test", run_id="run-test", messages=[])
        message = {
            "parts": [
                {"text": "远端答复"},
                {"data": {"type": "MESSAGE", "text": "检查完成"}},
                {"data": {"count": 2}},
            ],
        }

        async def run(_request: RunAgentInput) -> AsyncIterator[TextMessageChunkEvent | CustomEvent | RunFinishedEvent]:
            """模拟本地文本和先后到达的两条远端完成事件。

            参数：_request 为服务传入的运行请求。
            返回值：按接收顺序产生模拟事件的异步生成器。
            """
            yield TextMessageChunkEvent(message_id="local", role="assistant", delta="正在转交")
            for status in (
                {"state": "TASK_STATE_COMPLETED", "message": message},
                {"state": "TASK_STATE_COMPLETED"},
            ):
                yield CustomEvent(name=A2A_PROGRESS_EVENT, value={"taskId": "remote", "status": status})
            yield RunFinishedEvent(thread_id=request.thread_id, run_id=request.run_id)

        payloads = [
            json.loads(chunk.removeprefix("data: "))
            async for chunk in event_generator(request, request, Mock(run=run), EventEncoder())
        ]
        self.assertEqual(payloads[-1]["result"], "远端答复\n检查完成")

    async def test_failed_remote_message_is_in_run_finished_result(self) -> None:
        """验证远端失败消息出现在 RUN_FINISHED.result 和 run 活动错误中。

        参数：无。
        返回值：无；结束事件缺少失败摘要或活动状态不正确时断言失败。
        """
        request = RunAgentInput(thread_id="thread-test", run_id="run-test", messages=[])
        failure = "智能体任务失败：运行环境不可用"

        async def run(_request: RunAgentInput) -> AsyncIterator[CustomEvent | RunFinishedEvent]:
            """模拟远端 TASK_STATE_FAILED 后图正常结束的事件序列。

            参数：_request 为服务传入的运行请求。
            返回值：远端失败进度和运行结束事件。
            """
            yield CustomEvent(name=A2A_PROGRESS_EVENT, value={
                "taskId": "remote-failed",
                "status": {"state": "TASK_STATE_FAILED", "message": {
                    "parts": [{"data": {"type": "MESSAGE", "text": failure}}],
                }},
            })
            yield RunFinishedEvent(thread_id=request.thread_id, run_id=request.run_id)

        payloads = [
            json.loads(chunk.removeprefix("data: "))
            async for chunk in event_generator(request, request, Mock(run=run), EventEncoder())
        ]
        self.assertEqual(payloads[-1]["type"], "RUN_FINISHED")
        self.assertEqual(payloads[-1]["result"], failure)
        snapshot = next(payload["content"] for payload in payloads if payload["type"] == "ACTIVITY_SNAPSHOT")
        self.assertEqual(snapshot["run"]["status"], "running")
        updates = [
            operation for payload in payloads if payload["type"] == "ACTIVITY_DELTA"
            for operation in payload["patch"]
        ]
        self.assertIn({"op": "replace", "path": "/run/status", "value": "failed"}, updates)


class A2AProgressActivityTest(unittest.TestCase):
    """校验真实 handler 产生的 A2A 时间线数据。"""

    @classmethod
    def setUpClass(cls) -> None:
        """加载活动 schema 并创建校验器。

        参数：无。
        返回值：无。
        """
        schema_path = Path(__file__).parents[1] / "models" / "activity.schema.yaml"
        with schema_path.open(encoding="utf-8") as schema_file:
            cls.validator = jsonschema.Draft202012Validator(yaml.safe_load(schema_file))

    def test_progress_with_no_message_retains_schema_required_output(self) -> None:
        """验证缺少 message 的进度仍输出完整的必需 progress 字段。

        参数：无。
        返回值：无；活动数据不符合 schema 时断言失败。
        """
        progress = {
            "taskId": "task-123",
            "status": {"state": "TASK_STATE_WORKING"},
            "update": {"contextId": "context-123", "status": {"state": "TASK_STATE_WORKING"}},
        }
        state = ActivityState(RunAgentInput(thread_id="thread-test", run_id="run-test", messages=[]))

        events = list(CustomEventHandler().handle(
            CustomEvent(name=A2A_PROGRESS_EVENT, value=progress), state,
        ))
        deltas = [event for event in events if event.type == EventType.ACTIVITY_DELTA]
        self.assertEqual(len(deltas), 1)
        output = deltas[0].patch[0].value["output"]
        self.assertEqual(output, progress)
        self.assertEqual(deltas[0].patch[0].value["status"], "running")

        self.validator.validate(state.content)

    def test_completed_progress_has_full_output_and_terminal_status(self) -> None:
        """验证完成进度保留原始更新且按 schema 标记终态。

        参数：无。
        返回值：无；活动数据不符合 schema 时断言失败。
        """
        progress = {
            "taskId": "task-done",
            "status": {"state": "TASK_STATE_COMPLETED"},
            "update": {"contextId": "context-done", "status": {"state": "TASK_STATE_COMPLETED"}, "message": {"parts": []}},
        }
        state = ActivityState(RunAgentInput(thread_id="thread-test", run_id="run-test", messages=[]))

        events = list(CustomEventHandler().handle(
            CustomEvent(name=A2A_PROGRESS_EVENT, value=progress), state,
        ))

        self.assertEqual(state.content["events"][0]["output"], progress)
        self.assertEqual(state.content["events"][0]["status"], "completed")
        self.assertIsNotNone(state.content["events"][0]["finishedAt"])
        self.validator.validate(state.content)

    def test_status_update_message_emits_a2a_tool_lifecycle(self) -> None:
        """验证新版协议的 statusUpdate.message 承载工具开始和结束事件。

        参数：无。
        返回值：无；工具活动或 AG-UI 工具事件不符合预期时断言失败。
        """
        state = ActivityState(RunAgentInput(thread_id="thread-test", run_id="run-test", messages=[]))
        handler = CustomEventHandler()
        start_progress = {
            "taskId": "da4c8911-fb13-49ed-89ea-ba4b4281e133",
            "status": {
                "state": "TASK_STATE_WORKING",
                "message": {
                    "messageId": "46d699fb-eff0-4ed5-807d-030ecb8d274c",
                    "contextId": "9c4c9320-0d08-4442-bece-bf606b99d6ee",
                    "taskId": "da4c8911-fb13-49ed-89ea-ba4b4281e133",
                    "role": "ROLE_AGENT",
                    "parts": [{"data": {
                    "type": "TOOL_EXECUTION_START",
                    "toolName": "commandExecution",
                    "toolCallId": "exec-9b404ca7-b021-4e41-acb7-5bf4af4fb86e",
                    }}]},
            },
            "update": {"statusUpdate": {"taskId": "da4c8911-fb13-49ed-89ea-ba4b4281e133"}},
        }
        end_progress = {
            "taskId": "da4c8911-fb13-49ed-89ea-ba4b4281e133",
            "status": {
                "state": "TASK_STATE_WORKING",
                "message": {
                    "messageId": "30ffd05b-4eda-455e-8a45-95d36cd93fdb",
                    "contextId": "9c4c9320-0d08-4442-bece-bf606b99d6ee",
                    "taskId": "da4c8911-fb13-49ed-89ea-ba4b4281e133",
                    "role": "ROLE_AGENT",
                    "parts": [{"data": {
                    "result": "redacted command output",
                    "status": "completed",
                    "type": "TOOL_EXECUTION_END",
                    "toolName": "commandExecution",
                    "exitCode": 0.0,
                    "toolCallId": "exec-9b404ca7-b021-4e41-acb7-5bf4af4fb86e",
                    }}]},
            },
            "update": {"statusUpdate": {"taskId": "da4c8911-fb13-49ed-89ea-ba4b4281e133"}},
        }

        start_events = list(handler.handle(
            CustomEvent(name=A2A_PROGRESS_EVENT, value=start_progress), state,
        ))
        end_events = list(handler.handle(
            CustomEvent(name=A2A_PROGRESS_EVENT, value=end_progress), state,
        ))

        tool = state.content["events"][1]
        self.assertEqual(tool["type"], "a2a_tool_execution")
        self.assertEqual(tool["tool"]["name"], "commandExecution")
        self.assertEqual(tool["correlation"]["toolCallId"], "exec-9b404ca7-b021-4e41-acb7-5bf4af4fb86e")
        self.assertEqual(tool["status"], "completed")
        self.assertEqual(tool["output"], {
            "result": "redacted command output", "status": "completed", "exitCode": 0.0,
        })
        self.assertFalse(any(event.type.value.startswith("TOOL_CALL_") for event in start_events + end_events))
        self.assertTrue(any(
            event.type == EventType.ACTIVITY_DELTA
            and any(operation.path == "/events/1/status" for operation in event.patch)
            for event in end_events
        ))
        self.validator.validate(state.content)

    def test_message_part_keeps_nonterminal_a2a_task_running(self) -> None:
        """验证非终态协议 MESSAGE 不会提前结束 A2A 任务活动。

        参数：无。
        返回值：无；消息活动未完成时断言失败。
        """
        progress = {
            "taskId": "task-message",
            "status": {
                "state": "TASK_STATE_WORKING",
                "message": {"parts": [{"data": {
                    "type": "MESSAGE", "text": "执行结果已生成",
                }}]},
            },
            "update": {"statusUpdate": {"taskId": "task-message"}},
        }
        state = ActivityState(RunAgentInput(thread_id="thread-test", run_id="run-test", messages=[]))

        list(CustomEventHandler().handle(
            CustomEvent(name=A2A_PROGRESS_EVENT, value=progress), state,
        ))

        message_activity = state.content["events"][0]
        self.assertEqual(message_activity["type"], "a2a_task")
        self.assertEqual(message_activity["status"], "running")
        self.assertEqual(message_activity["output"]["status"]["message"]["parts"][0]["data"]["text"], "执行结果已生成")
        self.assertIsNone(message_activity["finishedAt"])
        self.assertEqual(len(state.content["events"]), 1)
        self.validator.validate(state.content)

    def test_original_stream_updates_reuse_one_task_activity_and_close_it(self) -> None:
        """重放原始 A2A 流中的工具及任务事件，验证任务活动去重并在终态闭环。

        参数：无。
        返回值：无；任务活动重复、工具未闭环或最终任务状态未完成时断言失败。
        """
        fixture_path = Path(__file__).with_name("fixtures_a2a_task_lifecycle.json")
        with fixture_path.open(encoding="utf-8") as fixture_file:
            stream_events = json.load(fixture_file)
        state = ActivityState(RunAgentInput(thread_id="thread-original", run_id="run-original", messages=[]))
        handler = CustomEventHandler()
        emitted = []

        for stream_event in stream_events:
            status_update = stream_event["statusUpdate"]
            progress = {
                "taskId": status_update["taskId"],
                "status": status_update["status"],
                "update": stream_event,
            }
            emitted.extend(handler.handle(CustomEvent(name=A2A_PROGRESS_EVENT, value=progress), state))

        tasks = [item for item in state.content["events"] if item["type"] == "a2a_task"]
        tools = [item for item in state.content["events"] if item["type"] == "a2a_tool_execution"]
        task_patches = [
            operation for event in emitted if event.type == EventType.ACTIVITY_DELTA
            for operation in event.patch
            if operation.path == "/events/-" and operation.value.get("type") == "a2a_task"
        ]

        self.assertEqual(len(tasks), 1)
        self.assertEqual(len(task_patches), 1)
        self.assertEqual(tasks[0]["correlation"]["taskId"], "1d5d263a-cac5-4dd5-be52-b0cdb8419837")
        self.assertEqual(tasks[0]["status"], "completed")
        self.assertIsNotNone(tasks[0]["finishedAt"])
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["status"], "completed")
        self.assertIsNotNone(tools[0]["finishedAt"])
        self.validator.validate(state.content)

    def test_plain_text_status_message_keeps_task_running(self) -> None:
        """验证普通文本 message 不会覆盖远端 WORKING 状态。

        参数：无。
        返回值：无；事件活动状态不符合预期时断言失败。
        """
        progress = {
            "taskId": "task-text-message",
            "status": {
                "state": "TASK_STATE_WORKING",
                "message": {"role": "ROLE_AGENT", "parts": [{"text": "Codex 终端命令结束"}]},
            },
            "update": {"statusUpdate": {
                "taskId": "task-text-message",
                "status": {
                    "state": "TASK_STATE_WORKING",
                    "message": {"role": "ROLE_AGENT", "parts": [{"text": "Codex 终端命令结束"}]},
                },
            }},
        }
        state = ActivityState(RunAgentInput(thread_id="thread-test", run_id="run-test", messages=[]))

        list(CustomEventHandler().handle(
            CustomEvent(name=A2A_PROGRESS_EVENT, value=progress), state,
        ))

        activity = state.content["events"][0]
        self.assertEqual(activity["status"], "running")
        self.assertIsNone(activity["finishedAt"])
        self.assertEqual(activity["output"]["status"]["state"], "TASK_STATE_WORKING")
        self.validator.validate(state.content)

    def test_structured_message_part_keeps_task_running(self) -> None:
        """验证 data.type=MESSAGE 文本不会提前结束仍在执行的任务。

        参数：无。
        返回值：无；活动状态未标记 completed 时断言失败。
        """
        message = {
            "messageId": "eec29e01-d926-4da8-bea8-5862b8328388",
            "contextId": "9c4c9320-0d08-4442-bece-bf606b99d6ee",
            "taskId": "da4c8911-fb13-49ed-89ea-ba4b4281e133",
            "role": "ROLE_AGENT",
            "parts": [{"data": {
                "type": "MESSAGE", "text": "正在同步仓库分支 customize",
            }}],
        }
        progress = {
            "taskId": message["taskId"],
            "status": {"state": "TASK_STATE_WORKING"},
            "update": {"message": message},
        }
        state = ActivityState(RunAgentInput(thread_id="thread-test", run_id="run-test", messages=[]))

        list(CustomEventHandler().handle(
            CustomEvent(name=A2A_PROGRESS_EVENT, value=progress), state,
        ))

        activity = state.content["events"][0]
        self.assertEqual(activity["status"], "running")
        self.assertIsNone(activity["finishedAt"])
        self.validator.validate(state.content)

    def test_tool_exit_code_marks_a2a_tool_failed(self) -> None:
        """验证扩展协议的非零 exitCode 会将远端工具活动标为 failed。

        参数：无。
        返回值：无；工具活动未按退出码失败时断言失败。
        """
        state = ActivityState(RunAgentInput(thread_id="thread-test", run_id="run-test", messages=[]))
        handler = CustomEventHandler()
        for tool_event in (
            {"type": "TOOL_EXECUTION_START", "toolCallId": "exec-fail", "toolName": "commandExecution"},
            {"type": "TOOL_EXECUTION_END", "toolCallId": "exec-fail", "status": "completed", "exitCode": 2},
        ):
            progress = {
                "taskId": "task-tools",
                "status": {"state": "TASK_STATE_WORKING", "message": {"parts": [{"data": tool_event}]}},
                "update": {"statusUpdate": {"taskId": "task-tools"}},
            }
            list(handler.handle(CustomEvent(name=A2A_PROGRESS_EVENT, value=progress), state))

        tool_activity = next(item for item in state.content["events"] if item["type"] == "a2a_tool_execution")
        self.assertEqual(tool_activity["status"], "failed")
        self.assertEqual(tool_activity["output"], {"status": "completed", "exitCode": 2})
        self.assertIn("退出码：2", tool_activity["error"])
        self.validator.validate(state.content)


if __name__ == "__main__":
    unittest.main()
