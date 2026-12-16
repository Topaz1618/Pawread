"""WebSocket 推送负载的单元测试。

**不建立真实连接**：只验证 `JobsSocketHandler._send_job` 把
不同种类的负载包成前端能按 `type` 分发的形状。
"""

from __future__ import annotations

import json
from unittest import mock

from pawread.web import api


class TestSendJobPayload:
    """`_send_job` 的负载包装。"""

    def _handler(self):
        handler = object.__new__(api.JobsSocketHandler)
        handler._connection_id = "c1"
        handler.messages = []
        handler.write_message = lambda payload: handler.messages.append(
            json.loads(payload))
        return handler

    def test_progress_message_is_wrapped_as_job(self):
        handler = self._handler()
        handler._send_job({"task_id": "t1", "state": "noting"})
        assert handler.messages == [
            {"type": "job", "job": {"task_id": "t1", "state": "noting"}}]

    def test_transcript_event_is_not_double_wrapped(self):
        handler = self._handler()
        event = {"type": "transcript", "task_id": "t1", "video_id": 7,
                 "segments": [{"segment_index": 0, "text": "a"}]}
        handler._send_job(event)
        assert handler.messages == [event]

    def test_closed_connection_unregisters_callback(self):
        handler = self._handler()
        handler.write_message = mock.Mock(
            side_effect=api.tornado.websocket.WebSocketClosedError)
        with mock.patch.object(api.JOB_RUNNER,
                               "remove_client_message_callback") as remove:
            handler._send_job({"task_id": "t1"})
        remove.assert_called_once_with("c1")
