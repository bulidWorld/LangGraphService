"""验证活动快照与增量事件可按 RFC 6902 顺序重放。"""

from __future__ import annotations

import unittest

import jsonpatch
from ag_ui.core.types import RunAgentInput

from k8s_ops_agent.activity.state import ActivityState


class ActivityJsonPatchTest(unittest.TestCase):
    """确保产生的活动事件不会被后续状态变化反向修改。"""

    def test_snapshot_and_deltas_replay_to_current_state(self) -> None:
        """验证附件中的活动创建、结束和远端消息覆盖序列可重放。

        参数：无。
        返回值：无；patch 无法应用或最终状态不一致时断言失败。
        """
        state = ActivityState(RunAgentInput(thread_id="thread-test", run_id="run-test", messages=[]))
        snapshot_event = state.snapshot()
        client_state = snapshot_event.content
        deltas = []

        first, delta = state.add_activity("tool_execution", "analyze_pod_issue")
        deltas.append(delta)
        deltas.append(state.update_activity(first, {
            "status": "completed", "finishedAt": "2026-11-29T02:16:40.485Z", "output": None,
        }))

        remote, delta = state.add_activity("a2a_task", "Coding Agent", {
            "status": "completed", "finishedAt": "2026-11-29T02:16:40.550Z",
            "output": {"taskId": "task-test", "status": {"state": "TASK_STATE_COMPLETED"}, "update": {"status": {"state": "TASK_STATE_COMPLETED"}}},
            "error": None, "correlation": {"taskId": "task-test"},
        })
        deltas.append(delta)
        # 模拟后续 progress 更新同一条记录，字段值包含嵌套对象。
        deltas.append(state.update_activity(remote, {
            "status": "completed", "finishedAt": "2026-11-29T02:16:40.559Z",
            "output": {"taskId": "task-test", "status": {"state": "TASK_STATE_WORKING"}, "update": {"contextId": "ctx", "status": {"state": "TASK_STATE_WORKING"}}}, "error": None,
            "correlation": {"taskId": "task-test"},
        }))

        for delta_event in deltas:
            operations = [operation.model_dump() for operation in delta_event.patch]
            client_state = jsonpatch.apply_patch(client_state, operations, in_place=False)

        self.assertEqual(client_state, state.content)
        self.assertEqual(client_state["events"][1]["output"]["taskId"], "task-test")

    def test_emitted_snapshot_is_not_mutated_by_later_updates(self) -> None:
        """验证状态更新不改变已发送快照的嵌套内容。

        参数：无。
        返回值：无；快照被修改时断言失败。
        """
        state = ActivityState(RunAgentInput(thread_id="thread-test", run_id="run-test", messages=[]))
        snapshot = state.snapshot()
        item, _ = state.add_activity("a2a_task", "Coding Agent")
        state.update_activity(item, {"output": {"text": "更新内容"}})

        self.assertEqual(snapshot.content["events"], [])


if __name__ == "__main__":
    unittest.main()
