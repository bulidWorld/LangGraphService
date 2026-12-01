"""工具长文本保存和文件引用转换测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from k8s_ops_agent.workspace_resources import save_embedded_text_resources


class WorkspaceResourceTests(unittest.TestCase):
    """验证超长工具结果只以文件引用进入模型上下文。"""

    def test_saves_long_plain_text_and_returns_reference(self) -> None:
        """超过 8000 字符的普通文本写入文件并替换为引用。

        参数：
            self: 当前测试用例。
        返回值：无；断言失败时由测试框架报告。
        """
        with tempfile.TemporaryDirectory() as directory:
            with patch(
                "k8s_ops_agent.workspace_resources.workspace_path",
                return_value=Path(directory),
            ):
                converted, files = save_embedded_text_resources(
                    "x" * 8001,
                    thread_id="thread-1",
                    server_name="test-server",
                    tool_name="get_report",
                )

            self.assertEqual(len(files), 1)
            self.assertEqual(Path(files[0]["path"]).read_text(encoding="utf-8"), "x" * 8001)
            self.assertIsInstance(converted, list)
            self.assertIn(files[0]["path"], converted[0]["text"])
            self.assertLess(len(converted[0]["text"]), 8000)

    def test_saves_structured_content_that_duplicates_resource_body(self) -> None:
        """结构化字段重复携带长正文时整体落盘，不泄漏进工具消息。

        参数：
            self: 当前测试用例。
        返回值：无；断言失败时由测试框架报告。
        """
        long_body = "large-result-" * 1000
        output = {
            "content": [{
                "type": "resource",
                "resource": {
                    "uri": "tool_resource_schema.yaml",
                    "mimeType": "application/yaml",
                    "text": "short resource body",
                },
            }],
            "structuredContent": {"body": long_body},
        }
        with tempfile.TemporaryDirectory() as directory:
            with patch(
                "k8s_ops_agent.workspace_resources.workspace_path",
                return_value=Path(directory),
            ):
                converted, files = save_embedded_text_resources(
                    output,
                    thread_id="thread-1",
                    server_name="test-server",
                    tool_name="get_report",
                )

            self.assertEqual(len(files), 2)
            self.assertTrue(all(Path(item["path"]).is_file() for item in files))
            self.assertEqual(Path(files[0]["path"]).read_text(encoding="utf-8"), "short resource body")
            self.assertIn(long_body, Path(files[1]["path"]).read_text(encoding="utf-8"))
            self.assertNotIn(long_body, json.dumps(converted, ensure_ascii=False))
            self.assertIn(files[1]["path"], converted[0]["text"])

    def test_keeps_short_plain_text_inline(self) -> None:
        """不超过 8000 字符的普通文本保持原样内联。

        参数：
            self: 当前测试用例。
        返回值：无；断言失败时由测试框架报告。
        """
        short_text = "短工具结果"
        with tempfile.TemporaryDirectory() as directory:
            with patch(
                "k8s_ops_agent.workspace_resources.workspace_path",
                return_value=Path(directory),
            ):
                converted, files = save_embedded_text_resources(
                    short_text,
                    thread_id="thread-1",
                    server_name="test-server",
                    tool_name="get_report",
                )

        self.assertEqual(converted, short_text)
        self.assertEqual(files, [])
