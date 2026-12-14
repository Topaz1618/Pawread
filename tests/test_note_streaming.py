"""流式笔记：SSE 解析与增量回调。

**测的是接缝而不是网络**：`LLMClient._stream_lines` 读的是
`httpx.AsyncClient.stream` 的返回，测试用一个只提供
`aiter_lines()` 的假响应替换它。

**要证明的事**：
1. 原生端点与兼容端点的增量都能被正确取出，且按顺序回调。
2. `[DONE]` 与非 `data:` 行被忽略，半截 JSON 不抛异常。
3. `usage` 从最后一个事件里取到，缺省时有兜底。
4. `_read_one_chunk` 在 `on_delta` 下回调的增量拼起来
   与最终返回的正文一致。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from pawread import llm as llm_module
from pawread.llm import LLMClient
from pawread.reader import _read_one_chunk
from pawread.extract import TextChunk


class _FakeResponse:
    """只实现流式读取所需的最小接口。"""

    def __init__(self, lines, status_code=200):
        self._lines = lines
        self.status_code = status_code

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self):
        return b""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeStreamClient:
    """替换 `_get_async_client`：`stream()` 返回预置的响应行。"""

    def __init__(self, lines):
        self._lines = lines

    def stream(self, method, url, **kwargs):
        return _FakeResponse(self._lines)


def _native_lines(pieces):
    lines = ["id:1", "event:result", ":HTTP_STATUS/200"]
    for piece in pieces:
        lines.append("data:" + json.dumps({
            "output": {"choices": [{"message": {"content": piece,
                                                "role": "assistant"},
                                    "finish_reason": "null"}]}}, ensure_ascii=False))
    lines.append("data:" + json.dumps({
        "output": {"choices": [{"message": {"content": "",
                                            "role": "assistant"},
                                "finish_reason": "stop"}]},
        "usage": {"input_tokens": 10, "output_tokens": 7,
                  "total_tokens": 17}}))
    return lines


def _compat_lines(pieces):
    lines = []
    for piece in pieces:
        lines.append("data: " + json.dumps({
            "choices": [{"delta": {"content": piece}, "index": 0}]},
            ensure_ascii=False))
    lines.append("data: " + json.dumps({
        "choices": [{"delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3,
                  "total_tokens": 8}}))
    lines.append("data: [DONE]")
    return lines


class StreamLinesTest(unittest.TestCase):
    """`_stream_lines` 的解析与回调。"""

    def _run(self, lines, native):
        import asyncio
        client = LLMClient(api_key="test-key")
        received = []

        async def run():
            with mock.patch.object(LLMClient, "_get_async_client",
                                   return_value=_FakeStreamClient(lines)):
                return await client._stream_lines(
                    "http://example.invalid", {}, received.append, native)

        text, usage = asyncio.run(run())
        return text, usage, received

    def test_native_increments_in_order(self):
        text, usage, received = self._run(
            _native_lines(["流式", "输出", "测试"]), native=True)
        self.assertEqual(text, "流式输出测试")
        self.assertEqual(received, ["流式", "输出", "测试"])
        self.assertEqual(usage["total_tokens"], 17)

    def test_compat_increments_and_done_marker(self):
        text, usage, received = self._run(
            _compat_lines(["hello ", "world"]), native=False)
        self.assertEqual(text, "hello world")
        self.assertEqual(received, ["hello ", "world"])
        self.assertEqual(usage["total_tokens"], 8)

    def test_ignores_noise_and_broken_json(self):
        lines = ["event:result", ":comment", "data:{not json",
                 "data: " + json.dumps(
                     {"choices": [{"delta": {"content": "ok"}}]})]
        text, _usage, received = self._run(lines, native=False)
        self.assertEqual(text, "ok")
        self.assertEqual(received, ["ok"])


class _FakeStreamLLM:
    """假客户端：`complete_stream_async` 分段回调后返回完整文本。"""

    def __init__(self, pieces):
        self.pieces = pieces
        self.calls = []

    async def complete_stream_async(self, prompt, on_delta, **kwargs):
        from pawread.llm import LLMUsage
        self.calls.append(prompt)
        for piece in self.pieces:
            on_delta(piece)
        return "".join(self.pieces), LLMUsage(
            model="fake", prompt_tokens=1, completion_tokens=1,
            total_tokens=2, latency_ms=1)


class ReadOneChunkStreamTest(unittest.TestCase):
    """`_read_one_chunk` 走流式时增量与最终文本一致。"""

    def test_deltas_join_to_final_note(self):
        import asyncio
        pieces = ["### 1. 主题\n\n", "- **要点**：说明\n", "- 第二条\n"]
        client = _FakeStreamLLM(pieces)
        chunk = TextChunk(index=0, start_page=1, end_page=1,
                          text="这是一段足够长的字幕文本，用于测试流式。",
                          chapter="片段 1", approx_chars=20)
        seen = []
        note = asyncio.run(_read_one_chunk(
            client, "标题", chunk, prompt_version="video_generate_note",
            judge_version="judge-v1", judge=False, skip_insufficient=True,
            titles={}, note_language="zh", accept_skip=False,
            on_delta=seen.append))
        self.assertFalse(note.skipped)
        self.assertEqual(seen, pieces)
        self.assertIn("### 1. 主题", note.note)
        self.assertTrue(client.calls)


if __name__ == "__main__":
    unittest.main()
