"""上下文压缩策略回归测试。"""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from k8s_ops_agent.context_compression.compressor import ContextCompressor
from k8s_ops_agent.context_compression.models import CompressionConfig


class ContextCompressorTests(unittest.IsolatedAsyncioTestCase):
    """验证长工具交互可以压缩且当前请求得到保留。"""

    async def test_compresses_older_tool_groups_in_current_turn(self) -> None:
        """压缩本轮较早工具组并保留用户请求和最近工具组。

        参数：
            self: 当前异步测试用例。
        返回值：无；断言失败时由测试框架报告。
        """
        compressor = ContextCompressor(
            CompressionConfig(
                enabled=True,
                context_window_tokens=1024,
                keep_recent_messages=2,
                keep_first_messages=2,
            )
        )
        compressor._summarize = AsyncMock(return_value="已完成早期工具检查。")
        messages = [HumanMessage(content="检查数据库慢查询")]
        for index in range(7):
            call_id = f"call-{index}"
            messages.extend(
                [
                    AIMessage(
                        content=f"执行检查 {index}",
                        tool_calls=[
                            {
                                "name": "inspect",
                                "args": {"step": index},
                                "id": call_id,
                                "type": "tool_call",
                            }
                        ],
                    ),
                    ToolMessage(content=f"检查结果 {index}", tool_call_id=call_id),
                ]
            )
        messages.append(
            AIMessage(
                content="继续分析",
                usage_metadata={"input_tokens": 1000, "output_tokens": 1, "total_tokens": 1001},
            )
        )

        result = await compressor.compress(messages)

        self.assertTrue(result.compressed)
        self.assertEqual(result.summarized_message_count, 10)
        self.assertEqual(messages[0], result.messages[1])
        result_contents = [message.content for message in result.messages]
        for message in [*messages[:2], *messages[-2:]]:
            self.assertIn(message.content, result_contents)
        compressor._summarize.assert_awaited_once()

    async def test_skips_compression_without_complete_groups(self) -> None:
        """无完整可压缩组时返回原消息并附带告警码。

        参数：
            self: 当前异步测试用例。
        返回值：无；断言失败时由测试框架报告。
        """
        compressor = ContextCompressor(
            CompressionConfig(
                enabled=True,
                context_window_tokens=1024,
                keep_recent_messages=1,
                keep_first_messages=1,
            )
        )
        messages = [
            HumanMessage(content="检查数据库慢查询"),
            AIMessage(
                content="开始检查",
                usage_metadata={"input_tokens": 1000, "output_tokens": 1, "total_tokens": 1001},
                tool_calls=[
                    {"name": "inspect", "args": {}, "id": "pending", "type": "tool_call"}
                ],
            ),
        ]

        result = await compressor.compress(messages)

        self.assertFalse(result.compressed)
        self.assertEqual(result.warning_code, "no_summarizable_groups")
        self.assertEqual(result.messages, messages)

    async def test_summarizes_history_when_recent_window_covers_all_groups(self) -> None:
        """近期窗口覆盖全部消息组时仍摘要最新请求之前的历史。

        参数：
            self: 当前异步测试用例。
        返回值：无；断言失败时由测试框架报告。
        """
        compressor = ContextCompressor(
            CompressionConfig(
                enabled=True,
                context_window_tokens=1024,
                keep_recent_messages=1,
                keep_first_messages=1,
            )
        )
        compressor._summarize = AsyncMock(return_value="旧请求已检查数据库连接。")
        messages = [
            HumanMessage(content="旧请求"),
            AIMessage(content="旧请求结果"),
            HumanMessage(content="检查数据库慢查询"),
            AIMessage(
                content="开始检查",
                usage_metadata={"input_tokens": 1000, "output_tokens": 1, "total_tokens": 1001},
            ),
        ]

        result = await compressor.compress(messages)

        self.assertTrue(result.compressed)
        self.assertEqual(result.summarized_message_count, 1)
        self.assertIn(messages[2], result.messages)
        compressor._summarize.assert_awaited_once()

    async def test_skips_when_threshold_is_reached_but_under_12_messages(self) -> None:
        """默认头尾各保留六条时，少于十二条消息不执行压缩。

        参数：
            self: 当前异步测试用例。
        返回值：无；断言失败时由测试框架报告。
        """
        compressor = ContextCompressor(
            CompressionConfig(
                enabled=True,
                context_window_tokens=1024,
                keep_recent_messages=6,
            )
        )
        compressor._summarize = AsyncMock(return_value="不应调用摘要模型。")
        messages = [
            HumanMessage(content="检查数据库"),
            AIMessage(
                content="已有长上下文",
                usage_metadata={"input_tokens": 1000, "output_tokens": 1, "total_tokens": 1001},
            ),
        ]

        result = await compressor.compress(messages)

        self.assertFalse(result.compressed)
        self.assertEqual(result.warning_code, "below_minimum_message_count")
        self.assertEqual(result.messages, messages)
        compressor._summarize.assert_not_awaited()

    async def test_loads_head_and_tail_counts_from_environment(self) -> None:
        """从环境变量读取头尾保留条数。

        参数：
            self: 当前异步测试用例。
        返回值：无；断言失败时由测试框架报告。
        """
        with unittest.mock.patch.dict(
            "os.environ",
            {
                "CONTEXT_KEEP_FIRST_MESSAGES": "4",
                "CONTEXT_KEEP_RECENT_MESSAGES": "8",
            },
        ):
            compressor = ContextCompressor.from_env()

        self.assertEqual(compressor.config.keep_first_messages, 4)
        self.assertEqual(compressor.config.keep_recent_messages, 8)
