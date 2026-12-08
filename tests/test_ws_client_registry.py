"""WebSocket 推送的归属隔离与连接登记测试。

覆盖四件事：
1. 任务只推给它的所有者，其他用户的连接收不到。
2. 注销按连接 id 精确删除，不影响其他连接。
3. 快照按用户过滤。
4. 两条推送出口（事件循环未启动 / 已启动）产出的消息结构一致。
"""
import asyncio
import threading
import unittest

from pawread.web.jobs import Job, JobRunner


class ClientRegistrationTest(unittest.TestCase):
    """连接登记与注销。"""

    def test_add_and_remove_by_connection_id(self):
        """按连接 id 登记与注销。"""
        queue = JobRunner()
        received = []
        queue.add_client_message_callback("conn-a", 1, received.append)
        queue.add_client_message_callback("conn-b", 2, received.append)

        self.assertEqual(len(queue._client_message_callbacks), 2)

        queue.remove_client_message_callback("conn-a")
        self.assertEqual(len(queue._client_message_callbacks), 1)
        self.assertIn("conn-b", queue._client_message_callbacks)

    def test_remove_unknown_connection_id_is_noop(self):
        """注销不存在的连接 id 不报错，也不误删其他连接。"""
        queue = JobRunner()
        received = []
        queue.add_client_message_callback("conn-a", 1, received.append)

        queue.remove_client_message_callback("conn-not-exist")

        self.assertEqual(len(queue._client_message_callbacks), 1)
        self.assertIn("conn-a", queue._client_message_callbacks)

    def test_registration_carries_owner_id(self):
        """登记时带上用户 id。"""
        queue = JobRunner()
        queue.add_client_message_callback("conn-a", 42, lambda payload: None)

        client = queue._client_message_callbacks["conn-a"]
        self.assertEqual(client["owner_id"], 42)

    def test_connection_id_stored_only_once(self):
        """连接标识只存一份 —— 它是外层字典的键。

        **内层不再重复存一份** —— 同一数据两个来源容易漂移。
        """
        queue = JobRunner()
        queue.add_client_message_callback("conn-a", 42, lambda payload: None)

        client = queue._client_message_callbacks["conn-a"]
        self.assertNotIn("connection_id", client)
        # 键就是连接标识本身。
        self.assertIn("conn-a", queue._client_message_callbacks)

    def test_push_failure_log_names_the_connection(self):
        """推送失败时的日志带连接标识。

        **连接标识从外层键取** —— 内层值里不再重复存一份。
        日志必须仍然能指出是哪个连接出了问题。
        """
        import io
        import contextlib

        queue = JobRunner()

        def failing_callback(payload):
            raise RuntimeError("socket 已关闭")

        queue.add_client_message_callback("conn-boom", 1, failing_callback)

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            queue.send_job_message(Job(task_id="t1", title="甲", owner_id=1))

        output = buffer.getvalue()
        self.assertIn("conn-boom", output)
        self.assertIn("推送任务状态失败", output)
        self.assertIn("RuntimeError", output)

    def test_push_failure_does_not_stop_other_connections(self):
        """一个连接推送失败不影响其他连接。"""
        queue = JobRunner()
        received = []

        def failing_callback(payload):
            raise RuntimeError("socket 已关闭")

        queue.add_client_message_callback("conn-boom", 1, failing_callback)
        queue.add_client_message_callback("conn-ok", 1, received.append)

        queue.send_job_message(Job(task_id="t1", title="甲", owner_id=1))

        self.assertEqual(len(received), 1)


class OwnerIsolationTest(unittest.TestCase):
    """推送的归属隔离。"""

    def _make_job(self, owner_id: int) -> Job:
        job = Job(task_id=f"task-{owner_id}", title="测试书", owner_id=owner_id)
        job.state = "downloading"
        return job

    def test_push_only_to_owner(self):
        """任务只推给所有者。"""
        queue = JobRunner()
        owner_received = []
        other_received = []
        queue.add_client_message_callback("conn-owner", 1, owner_received.append)
        queue.add_client_message_callback("conn-other", 2, other_received.append)

        queue.send_job_message(self._make_job(1))

        self.assertEqual(len(owner_received), 1)
        self.assertEqual(len(other_received), 0)

    def test_same_user_multiple_connections_all_receive(self):
        """同一用户的多个连接都能收到。"""
        queue = JobRunner()
        first = []
        second = []
        queue.add_client_message_callback("conn-1", 1, first.append)
        queue.add_client_message_callback("conn-2", 1, second.append)

        queue.send_job_message(self._make_job(1))

        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)

    def test_unregistered_owner_receives_nothing(self):
        """没有连接时推送不报错。"""
        queue = JobRunner()
        queue.send_job_message(self._make_job(1))

    def test_disconnected_connection_stops_receiving(self):
        """连接断开后不再收到推送。"""
        queue = JobRunner()
        received = []
        queue.add_client_message_callback("conn-a", 1, received.append)
        queue.remove_client_message_callback("conn-a")

        queue.send_job_message(self._make_job(1))

        self.assertEqual(len(received), 0)


class SnapshotFilterTest(unittest.TestCase):
    """快照按用户过滤。"""

    def test_snapshot_filters_by_owner(self):
        """只返回该用户的任务。"""
        queue = JobRunner()
        queue._jobs["t1"] = Job(task_id="t1", title="甲", owner_id=1)
        queue._jobs["t2"] = Job(task_id="t2", title="乙", owner_id=2)
        queue._order = ["t1", "t2"]

        mine = queue.snapshot(owner_id=1)
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["title"], "甲")

    def test_snapshot_without_filter_returns_all(self):
        """不传过滤条件时返回全部。"""
        queue = JobRunner()
        queue._jobs["t1"] = Job(task_id="t1", title="甲", owner_id=1)
        queue._jobs["t2"] = Job(task_id="t2", title="乙", owner_id=2)
        queue._order = ["t1", "t2"]

        self.assertEqual(len(queue.snapshot()), 2)


class PushPathStructureTest(unittest.TestCase):
    """两条推送出口产出的消息结构一致。

    **出口 A**（事件循环未启动）直接发 `job.to_dict()`，
    **出口 B**（事件循环已启动）发 `job.to_dict(resource)`。
    两者必须产出同一组键 —— 客户端才能用同一套代码读。
    """

    def test_both_paths_produce_same_keys(self):
        """两条路径的键集合完全相同。"""
        job = Job(task_id="t1", title="甲", owner_id=1)

        without_resource = job.to_dict()
        with_resource = job.to_dict({
            "file": "/tmp/a.txt",
            "source": "用户上传",
            "source_url": "http://example.invalid",
            "bytes": 1024,
            "license": "CC-BY-4.0",
        })

        self.assertEqual(sorted(without_resource.keys()),
                         sorted(with_resource.keys()))

    def test_resource_fields_present_but_empty_without_resource(self):
        """没有资源信息时，字段仍然存在，只是取空值。

        **客户端读 `job.source` 时不会拿到 `undefined`**
        —— 少一个键和多一个空值是两种不同的故障。
        """
        job = Job(task_id="t1", title="甲", owner_id=1)
        payload = job.to_dict()

        for field in ("source", "source_url", "license"):
            self.assertIn(field, payload)
            self.assertEqual(payload[field], "")
        self.assertEqual(payload["bytes"], 0)

    def test_path_a_delivers_without_event_loop(self):
        """事件循环未启动时仍然推得出去。

        **这条路径服务的是单元测试与独立脚本** ——
        没有事件循环可投递，只能直接调用回调。
        """
        queue = JobRunner()
        received = []
        queue.add_client_message_callback("conn-a", 1, received.append)

        queue.send_job_message(Job(task_id="t1", title="甲", owner_id=1))

        self.assertEqual(len(received), 1)
        self.assertIn("task_id", received[0])


class CrossThreadPushTest(unittest.TestCase):
    """跨线程推送。"""

    def test_push_from_worker_thread_reaches_owner(self):
        """worker 线程调用时，推送投递回事件循环线程执行。

        模拟 worker 线程调 `_send_job_message` —— 它内部用
        `call_soon_threadsafe` 投递，所以回调实际跑在事件循环线程。
        """

        async def scenario():
            queue = JobRunner()
            queue._loop = asyncio.get_running_loop()
            received = []
            loop_thread = threading.current_thread().name

            def callback(payload):
                received.append((payload, threading.current_thread().name))

            queue.add_client_message_callback("conn-a", 1, callback)

            def worker():
                queue.send_job_message(Job(task_id="t1", title="甲", owner_id=1))

            thread = threading.Thread(target=worker, name="worker-1")
            thread.start()
            thread.join()

            # 让投递到事件循环的回调跑完。
            await asyncio.sleep(0.05)

            self.assertEqual(len(received), 1)
            self.assertEqual(received[0][1], loop_thread)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
