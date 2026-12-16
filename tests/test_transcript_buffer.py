"""字幕 Redis 缓冲的基础行为测试。

**不连真实 Redis**：用假的客户端替换 `redis_client.get_redis`，
只验证「先缓冲、再原子取出」的读写顺序与数据不丢。
"""

from __future__ import annotations

from unittest import mock

from pawread.web import redis_client


class FakePipeline:
    """只实现 lrange / delete / execute 的假管道。"""

    def __init__(self, store, key):
        self._store = store
        self._key = key
        self._ops = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def lrange(self, key, start, end):
        self._ops.append(("lrange", key))

    def delete(self, key):
        self._ops.append(("delete", key))

    async def execute(self):
        results = []
        for op, key in self._ops:
            if op == "lrange":
                results.append(list(self._store.get(key, [])))
            else:
                results.append(self._store.pop(key, None))
        return results


class FakeRedis:
    """最小可用的假 Redis：只有列表与过期。"""

    def __init__(self):
        self.store = {}
        self.expires = []

    async def rpush(self, key, value):
        self.store.setdefault(key, []).append(value)

    async def expire(self, key, ttl):
        self.expires.append((key, ttl))

    async def llen(self, key):
        return len(self.store.get(key, []))

    def pipeline(self, transaction=True):
        #: 假管道一次只服务一个键；真实实现支持多个。
        keys = list(self.store) or [""]
        return FakePipeline(self.store, keys[0])


class TestTranscriptBuffer:
    """缓冲写入与取出。"""

    async def test_buffer_then_drain_is_atomic(self):
        fake = FakeRedis()
        with mock.patch.object(redis_client, "get_redis",
                               return_value=fake):
            await redis_client.buffer_transcript_segment("t1", '{"a": 1}')
            await redis_client.buffer_transcript_segment("t1", '{"a": 2}')
            key = redis_client.transcript_buffer_key("t1")
            assert fake.store[key] == ['{"a": 1}', '{"a": 2}']
            assert await redis_client.transcript_buffer_length("t1") == 2
            drained = await redis_client.drain_transcript_buffer("t1")
        assert drained == ['{"a": 1}', '{"a": 2}']
        #: 取出即清空，不会重复写库。
        assert key not in fake.store
        assert await redis_client.drain_transcript_buffer("t1") == []

    async def test_ttl_is_refreshed_on_each_write(self):
        fake = FakeRedis()
        with mock.patch.object(redis_client, "get_redis",
                               return_value=fake):
            await redis_client.buffer_transcript_segment("t2", "x")
        key = redis_client.transcript_buffer_key("t2")
        assert fake.expires == [(key, redis_client.TRANSCRIPT_BUFFER_TTL)]
