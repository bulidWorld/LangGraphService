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


if __name__ == "__main__":
    unittest.main()
