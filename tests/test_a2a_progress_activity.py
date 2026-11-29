"""验证 A2A 进度活动输出符合活动 JSON Schema。"""

from __future__ import annotations

import unittest
from pathlib import Path

import jsonschema
import yaml
from ag_ui.core.events import CustomEvent, EventType
from ag_ui.core.types import RunAgentInput

from k8s_ops_agent.a2a_client.graph import A2A_PROGRESS_EVENT
from k8s_ops_agent.activity.handlers import CustomEventHandler
from k8s_ops_agent.activity.state import ActivityState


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
        self.assertEqual(len(deltas), 2)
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
            "taskId": "task-tools",
            "status": {
                "state": "TASK_STATE_WORKING",
                "message": {"parts": [{"data": {
                    "type": "TOOL_EXECUTION_START",
                    "toolCallId": "exec-1",
                    "toolName": "commandExecution",
                    "arguments": {"command": "ls"},
                }}]},
            },
            "update": {"statusUpdate": {"taskId": "task-tools"}},
        }
        end_progress = {
            "taskId": "task-tools",
            "status": {
                "state": "TASK_STATE_WORKING",
                "message": {"parts": [{"data": {
                    "type": "TOOL_EXECUTION_END",
                    "toolCallId": "exec-1",
                    "result": {"exitCode": 0},
                }}]},
            },
            "update": {"statusUpdate": {"taskId": "task-tools"}},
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
        self.assertEqual(tool["correlation"]["toolCallId"], "exec-1")
        self.assertEqual(tool["status"], "completed")
        self.assertEqual(tool["output"], {"exitCode": 0})
        self.assertTrue(any(event.type == EventType.TOOL_CALL_START for event in start_events))
        self.assertTrue(any(event.type == EventType.TOOL_CALL_RESULT for event in end_events))
        self.validator.validate(state.content)

    def test_message_part_creates_completed_a2a_activity(self) -> None:
        """验证协议 MESSAGE 事件生成的 AG-UI 活动状态为 completed。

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

        message_activity = state.content["events"][1]
        self.assertEqual(message_activity["type"], "a2a_task")
        self.assertEqual(message_activity["status"], "completed")
        self.assertEqual(message_activity["output"]["update"]["message"]["parts"][0]["text"], "执行结果已生成")
        self.assertIsNotNone(message_activity["finishedAt"])
        self.validator.validate(state.content)

    def test_plain_text_status_message_activity_is_completed(self) -> None:
        """验证普通文本 message 即使远端任务仍为 WORKING，其 AG-UI 事件活动也会结束。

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
        self.assertEqual(activity["status"], "completed")
        self.assertIsNotNone(activity["finishedAt"])
        self.assertEqual(activity["output"]["status"]["state"], "TASK_STATE_WORKING")
        self.validator.validate(state.content)


if __name__ == "__main__":
    unittest.main()
