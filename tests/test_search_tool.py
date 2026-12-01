"""会话文件搜索工具测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from k8s_ops_agent.search_tool import search_file_content


class SearchFileContentTests(unittest.TestCase):
    """验证文件引用可以通过搜索工具按需检索。"""

    def test_searches_a_saved_workspace_file(self) -> None:
        """按相对路径和查询词返回命中行及其上下文。

        参数：
            self: 当前测试用例。
        返回值：无；断言失败时由测试框架报告。
        """
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "report.txt").write_text(
                "CPU usage is low\nslow query evidence\nconnection timeout\n",
                encoding="utf-8",
            )
            with patch(
                "k8s_ops_agent.search_tool.workspace_path",
                return_value=Path(directory),
            ):
                result = search_file_content.func(
                    path="report.txt",
                    query="slow query",
                    config={"configurable": {"thread_id": "thread-1"}},
                    context_lines=0,
                    max_results=20,
                )

        self.assertIn("slow query evidence", result)
        self.assertIn("1（最多返回 20 行）", result)
