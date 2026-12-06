"""覆盖活动条目各生成路径的 JSON Schema 约束。"""

from __future__ import annotations

import unittest
from pathlib import Path
from uuid import uuid4

import jsonschema
import yaml
from ag_ui.core.types import RunAgentInput
from ag_ui.core.events import ToolCallResultEvent

from k8s_ops_agent.activity.handlers import ToolCallResultHandler, _a2a_tool_lifecycle
from k8s_ops_agent.activity.state import ActivityState


class ActivitySchemaComplianceTest(unittest.TestCase):
    """校验 state 层创建的活动类型及公共字段。"""

    @classmethod
    def setUpClass(cls) -> None:
        """加载仓库活动 schema。

        参数：无。
        返回值：无。
        """
        schema_path = Path(__file__).parents[1] / "models" / "activity.schema.yaml"
        with schema_path.open(encoding="utf-8") as schema_file:
            cls.validator = jsonschema.Draft202012Validator(yaml.safe_load(schema_file))

    def test_supported_activity_items_validate(self) -> None:
        """验证各受支持活动条目的完整快照符合 schema。

        参数：无。
        返回值：无；任一类型不符合 schema 时断言失败。
        """
        state = ActivityState(RunAgentInput(thread_id="thread-schema", run_id="run-schema", messages=[]))
        approval_id = str(uuid4())
        state.add_activity("mode_selection", "模式选择")
        state.add_activity("reasoning", "Thinking")
        state.add_activity("model_summary", "模型总结")
        state.add_activity("tool_execution", "sample", {
            "tool": {"name": "sample"}, "correlation": {"toolCallId": "call-1"},
        })
        state.add_activity("tool_execution", "approved", {
            "tool": {"name": "approved"}, "correlation": {"toolCallId": approval_id},
            "request_id": approval_id, "status": "awaiting_approval",
        })
        state.add_activity("a2a_tool_execution", "remote", {
            "tool": {"name": "remote", "server": "a2a-agent"},
            "correlation": {"toolCallId": "remote-call"},
        })
        state.add_activity("a2a_task", "Coding Agent", {
            "correlation": {"taskId": "task-1"},
            "output": {
                "taskId": "task-1",
                "status": {"state": "TASK_STATE_WORKING"},
                "update": {"contextId": "ctx-1", "status": {"state": "TASK_STATE_WORKING"}},
            },
        })

        self.validator.validate(state.content)

    def test_tool_result_and_a2a_lifecycle_validate_after_each_update(self) -> None:
        """验证本地及 A2A 工具成功、失败状态和输出符合 schema。

        参数：无。
        返回值：无；生成的活动不符合 schema 时断言失败。
        """
        state = ActivityState(RunAgentInput(thread_id="thread-schema", run_id="run-schema", messages=[]))
        tool, _ = state.add_activity("tool_execution", "local", {
            "tool": {"name": "local"}, "correlation": {"toolCallId": "call-local"},
        })
        state.active_by_tool_call["call-local"] = tool
        list(ToolCallResultHandler().handle(ToolCallResultEvent(
            messageId="result-local", toolCallId="call-local", content="failed output",
            metadata={"isError": True},
        ), state))

        list(_a2a_tool_lifecycle({"parts": [{"data": {
            "type": "TOOL_EXECUTION_START", "toolCallId": "call-remote",
            "toolName": "remote", "arguments": {"key": "value"},
        }}]}, state))
        list(_a2a_tool_lifecycle({"parts": [{"data": {
            "type": "TOOL_EXECUTION_END", "toolCallId": "call-remote",
            "error": "remote failed", "result": None,
        }}]}, state))

        self.assertEqual(state.content["events"][0]["status"], "failed")
        self.assertEqual(state.content["events"][1]["status"], "failed")
        self.validator.validate(state.content)


if __name__ == "__main__":
    unittest.main()
