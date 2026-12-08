"""任务状态（Redis）与流水线辅助逻辑的测试。

**测什么**：
- `task_state.set_state()` 切状态时进度按状态重置。
- `task_state` 的读写、任务列表。
- `pipeline.normalize_title()` 归一书名。
- `pipeline.negotiate_language()` 按浏览器语言选笔记语言。
- `pipeline.notes_markdown_path()` 路径带 owner 与语言，不撞名。

**测哪个库**：Redis 的 `pawread_test` 库（库号 15），
跑完清掉自己写的键。不碰业务键。

运行：

```bash
python3 -m pytest tests/test_task_state.py -v
```
"""

import asyncio
import unittest

from pawread.web import pipeline, task_state
from pawread.web.redis_client import close_redis, get_redis


class RedisAvailableTest(unittest.IsolatedAsyncioTestCase):
    """Redis 不可用时整组跳过。

    **每个用例都要重建 Redis 连接** —— `IsolatedAsyncioTestCase`
    给每个用例开一个新的事件循环，而 Redis 客户端单例里的连接
    绑定在第一个循环上。循环关掉之后再用就会报
    `Event loop is closed`。
    """

    async def asyncSetUp(self):
        """重建 Redis 连接并确认可连。

        Returns:
            无。
        """
        await close_redis()
        try:
            await get_redis().ping()
        except Exception as exc:  # noqa: BLE001 - 不可连就跳过
            self.skipTest(f"Redis 不可连：{exc}")

    async def asyncTearDown(self):
        """关掉连接，别把已关闭的循环留给下一个用例。

        Returns:
            无。
        """
        await close_redis()


class TaskStateTest(RedisAvailableTest):
    """任务状态读写。"""

    async def asyncTearDown(self):
        """清掉测试写入的键。

        Returns:
            无。
        """
        for task_id in await task_state.list_task_ids():
            if task_id.startswith("task-test"):
                await task_state.delete_task(task_id)

    async def test_write_and_read(self):
        """写入后能读回来。"""
        task_id = "task-test-write"
        await task_state.write_task(task_id, {
            "owner_id": 42,
            "title": "系统之美",
            "state": task_state.STATE_PENDING,
        })
        data = await task_state.read_task(task_id)
        self.assertIsNotNone(data)
        self.assertEqual(data["owner_id"], "42")
        self.assertEqual(data["title"], "系统之美")

    async def test_set_state_resets_progress(self):
        """切状态时进度按状态的默认值重置。

        **两个阶段各有一条独立进度条** —— 从 `downloading`
        切到 `noting` 时进度必须归零，不能带着 55% 过去。
        """
        task_id = "task-test-progress"
        await task_state.write_task(task_id, {"owner_id": 1})
        await task_state.set_state(task_id, task_state.STATE_DOWNLOADING,
                                  progress=55)
        self.assertEqual(await task_state.read_progress(task_id), 55)

        await task_state.set_state(task_id, task_state.STATE_NOTING)
        self.assertEqual(await task_state.read_progress(task_id), 0)

    async def test_set_state_defaults(self):
        """不传进度时用状态的默认值。"""
        task_id = "task-test-defaults"
        await task_state.write_task(task_id, {"owner_id": 1})
        await task_state.set_state(task_id, task_state.STATE_SEARCHING)
        self.assertEqual(await task_state.read_progress(task_id), 10)

        await task_state.set_state(task_id, task_state.STATE_VERIFYING)
        self.assertEqual(await task_state.read_progress(task_id), 60)

    async def test_set_state_positional_detail_does_not_clobber_progress(self):
        """说明文字不能把进度冲掉。

        **这是前端进度条不动的根因** —— 块进度回调曾经写成
        `set_state(task_id, STATE_NOTING, percent, job.detail)`，
        位置参数错位：百分比落到了 `detail`，说明文字落到了
        `progress`。`int("正在处理第 21/140 块")` 抛 ValueError，
        回落成 `STATE_DEFAULT_PROGRESS[STATE_NOTING]`（0）。

        症状是 Redis 里 `progress=0` 而 `stage2_progress` 正常推进，
        页面上进度条一直停在 0%。
        """
        task_id = "task-test-detail-progress"
        await task_state.write_task(task_id, {"owner_id": 1})
        await task_state.set_state(task_id, task_state.STATE_NOTING,
                                  detail="正在处理第 21/140 块", progress=27)
        self.assertEqual(await task_state.read_progress(task_id), 27)
        data = await task_state.read_task(task_id)
        self.assertEqual(data["detail"], "正在处理第 21/140 块")
        self.assertEqual(data["state"], task_state.STATE_NOTING)

    async def test_set_state_rejects_non_numeric_progress(self):
        """进度收到非数字时回落到状态默认值，而不是抛异常。"""
        task_id = "task-test-bad-progress"
        await task_state.write_task(task_id, {"owner_id": 1})
        await task_state.set_state(task_id, task_state.STATE_NOTING,
                                  detail="说明", progress="不是数字")
        self.assertEqual(await task_state.read_progress(task_id), 0)

    async def test_stage_switches_with_state(self):
        """阶段随状态切换。"""
        task_id = "task-test-stage"
        await task_state.write_task(task_id, {"owner_id": 1})
        await task_state.set_state(task_id, task_state.STATE_SEARCHING)
        data = await task_state.read_task(task_id)
        self.assertEqual(data["stage"], task_state.STAGE_ACQUIRE)

        await task_state.set_state(task_id, task_state.STATE_NOTING)
        data = await task_state.read_task(task_id)
        self.assertEqual(data["stage"], task_state.STAGE_NOTE)

    async def test_rejects_unknown_state(self):
        """未知状态不写入。"""
        task_id = "task-test-unknown"
        await task_state.write_task(task_id, {"owner_id": 1})
        self.assertFalse(await task_state.set_state(task_id, "bogus_state"))
        data = await task_state.read_task(task_id)
        self.assertNotEqual(data.get("state"), "bogus_state")

    async def test_list_tasks_for_owner(self):
        """按发起人过滤任务。"""
        mine = "task-test-owner-mine"
        theirs = "task-test-owner-theirs"
        await task_state.write_task(mine, {"owner_id": 7, "title": "我的"})
        await task_state.write_task(theirs, {"owner_id": 8, "title": "别人的"})

        found = await task_state.list_tasks_for_owner(7)
        ids = [item["id"] for item in found]
        self.assertIn(mine, ids)
        self.assertNotIn(theirs, ids)

    async def test_list_task_ids_excludes_subkeys(self):
        """列任务 id 时不把子键算进去。"""
        task_id = "task-test-subkey"
        await task_state.write_task(task_id, {"owner_id": 1})
        await task_state.write_progress(task_id, 50)
        found = await task_state.list_task_ids()
        self.assertIn(task_id, found)
        self.assertNotIn(f"{task_id}:progress", found)

    async def test_list_all_tasks_includes_id(self):
        """列全部任务时带上任务 id。

        **恢复任务靠 `id` 字段** —— 没有它就没法把
        Redis 里的记录对应回内存队列里的任务。
        """
        task_id = "task-test-list-all"
        await task_state.write_task(task_id, {"owner_id": 1, "title": "某本书"})
        found = await task_state.list_all_tasks()
        ids = [item["id"] for item in found]
        self.assertIn(task_id, ids)
        record = next(item for item in found if item["id"] == task_id)
        self.assertEqual(record.get("title"), "某本书")

    async def test_list_all_tasks_sorted_by_creation(self):
        """列全部任务时按创建时间升序。"""
        first = "task-test-order-a"
        second = "task-test-order-b"
        await task_state.write_task(first, {"owner_id": 1, "created_time": "100"})
        await task_state.write_task(second, {"owner_id": 1, "created_time": "200"})
        found = await task_state.list_all_tasks()
        stamps = [str(item.get("created_time", "")) for item in found]
        self.assertEqual(stamps, sorted(stamps),
                         "任务没有按创建时间升序排")


class TaskResourceTest(RedisAvailableTest):
    """资源信息（`file`、`source`、`source_url`、`bytes`、`license`）。

    **资源信息与状态存在同一个 HASH 里** —— 权威数据在 Redis，
    `Job` 对象不持有副本。
    """

    async def asyncTearDown(self):
        """清掉测试写入的键。

        Returns:
            无。
        """
        for task_id in await task_state.list_task_ids():
            if task_id.startswith("task-test"):
                await task_state.delete_task(task_id)

    async def test_write_and_read_resource(self):
        """写入资源信息后能读回来。"""
        task_id = "task-test-resource"
        await task_state.write_task(task_id, {"owner_id": 1})
        await task_state.write_resource(
            task_id,
            file="/data/books/系统之美.txt",
            source="本地已有",
            source_url="https://example.com/book",
            bytes=12345,
            license="CC-BY-4.0",
        )

        resource = await task_state.read_resource(task_id)
        self.assertEqual(resource["file"], "/data/books/系统之美.txt")
        self.assertEqual(resource["source"], "本地已有")
        self.assertEqual(resource["source_url"], "https://example.com/book")
        self.assertEqual(resource["bytes"], 12345)
        self.assertEqual(resource["license"], "CC-BY-4.0")

    async def test_read_resource_missing_task_returns_empty(self):
        """任务不存在时读回来是空值，不是 None。"""
        resource = await task_state.read_resource("task-test-not-exist")
        self.assertEqual(resource["file"], "")
        self.assertEqual(resource["source"], "")
        self.assertEqual(resource["source_url"], "")
        self.assertEqual(resource["bytes"], 0)
        self.assertEqual(resource["license"], "")

    async def test_write_resource_rejects_unknown_field(self):
        """非资源字段写不进去 —— 防止把状态字段混进来。"""
        task_id = "task-test-resource-guard"
        await task_state.write_task(task_id, {"owner_id": 1})
        with self.assertRaises(ValueError):
            await task_state.write_resource(task_id, state="noted")

    async def test_resource_shares_hash_with_state(self):
        """资源信息与状态在同一个 HASH 里。"""
        task_id = "task-test-resource-same-hash"
        await task_state.write_task(task_id, {"owner_id": 1})
        await task_state.set_state(task_id, task_state.STATE_DOWNLOADING,
                                  progress=35)
        await task_state.write_resource(task_id, file="/tmp/a.txt", bytes=10)

        data = await task_state.read_task(task_id)
        self.assertEqual(data["state"], task_state.STATE_DOWNLOADING)
        self.assertEqual(data["file"], "/tmp/a.txt")
        self.assertEqual(data["bytes"], "10")


class NormalizeTitleTest(unittest.TestCase):
    """书名归一。"""

    def test_strips_punctuation_and_case(self):
        """去标点、压空白、转小写。"""
        self.assertEqual(pipeline.normalize_title("Thinking in Systems!"),
                         "thinkinginsystems")
        self.assertEqual(pipeline.normalize_title("  The   Limits  to Growth "),
                         "thelimitstogrowth")

    def test_keeps_chinese_characters(self):
        """中文书名保留汉字。"""
        self.assertEqual(pipeline.normalize_title("系统之美"), "系统之美")

    def test_same_book_different_input_matches(self):
        """同一本书的不同写法归一后一致。"""
        self.assertEqual(pipeline.normalize_title("Thinking in Systems"),
                         pipeline.normalize_title("thinking in systems"))


class NegotiateLanguageTest(unittest.TestCase):
    """按浏览器语言选笔记语言。"""

    def test_matches_supported_language(self):
        """命中支持的语言。"""
        self.assertEqual(pipeline.negotiate_language("fr-FR,fr;q=0.9"), "fr")
        self.assertEqual(pipeline.negotiate_language("de-DE"), "de")
        self.assertEqual(pipeline.negotiate_language("en-US,en;q=0.9"), "en")

    def test_chinese_maps_to_zh(self):
        """中文的各种写法都归到 `zh`。"""
        self.assertEqual(pipeline.negotiate_language("zh-CN"), "zh")
        self.assertEqual(pipeline.negotiate_language("zh-TW"), "zh")

    def test_unsupported_falls_back_to_default(self):
        """不支持的语言用默认值。

        **默认是英文** —— 界面默认语言是英语，
        笔记语言跟着走。

        **日文与韩文现在算「支持」** —— 2026-12-08 起
        笔记语言列表包含它们（提示词写法改对了）。
        意大利语、俄语等没验证过的仍然算不支持，
        浏览器首选这些语言时退到默认的英文。
        """
        self.assertEqual(pipeline.negotiate_language("xx-YY"), "en")
        self.assertEqual(pipeline.negotiate_language(""), "en")
        self.assertEqual(pipeline.negotiate_language("it-IT"), "en")
        self.assertEqual(pipeline.negotiate_language("ru-RU"), "en")

    def test_japanese_and_korean_are_supported(self):
        """日文与韩文现在是支持的笔记语言。"""
        self.assertEqual(pipeline.negotiate_language("ja-JP"), "ja")
        self.assertEqual(pipeline.negotiate_language("ko-KR"), "ko")

    def test_respects_quality_order(self):
        """按偏好顺序取第一个支持的。"""
        header = "sv-SE,sv;q=0.9,fr;q=0.8,en;q=0.7"
        self.assertEqual(pipeline.negotiate_language(header), "fr")


class NotesPathTest(unittest.TestCase):
    """笔记文件路径。"""

    def test_path_includes_owner_and_language(self):
        """路径带 owner 与语言，两个维度都不撞名。"""
        mine = pipeline.notes_markdown_path(42, "thinking-in-systems", "cn")
        other = pipeline.notes_markdown_path(43, "thinking-in-systems", "cn")
        japanese = pipeline.notes_markdown_path(42, "thinking-in-systems", "ja")

        self.assertNotEqual(mine, other)
        self.assertNotEqual(mine, japanese)
        self.assertTrue(str(mine).endswith("thinking-in-systems_cn.md"))
        self.assertTrue(str(japanese).endswith("thinking-in-systems_ja.md"))

    def test_public_books_go_to_public_folder(self):
        """公共库的书放 `public` 目录。"""
        path = pipeline.notes_markdown_path(pipeline.PUBLIC_OWNER_ID,
                                            "book", "cn")
        self.assertIn("public", str(path))


class SupportedLanguagesTest(unittest.TestCase):
    """支持的笔记语言。"""

    def test_has_the_common_languages(self):
        """用户点名要的那几种语言都在。"""
        for code in ("zh", "en", "es", "de", "fr"):
            self.assertIn(code, pipeline.SUPPORTED_NOTE_LANGUAGES)

    def test_has_japanese_and_korean(self):
        """日文与韩文在笔记语言里。

        **2026-12-08 改变了结论** —— 之前把日韩排除掉，
        理由是「模型会输出中文正文」。实测发现真正的原因是
        **提示词写法**：旧写法把「用简体中文写」写死，
        只有 `{language_guide}` 一段是目标语言，模型在长中文
        语境里会滑回中文。

        改成 `reader/generate_note.txt`（目标语言名放在提示词
        最前面）之后，7 种语言实测全部按目标语言输出：
        日文假名 590 字 / 汉字 550 字，韩文谚文 1105 字 / 汉字 0。
        """
        for code in ("ja", "ko"):
            self.assertIn(code, pipeline.SUPPORTED_NOTE_LANGUAGES)

    def test_excludes_untested_languages(self):
        """没实测过的语言不在笔记语言里。

        意大利语、俄语实测过会跑回中文（与提示词写法有关，
        换成 `generate_note` 后未重新验证），不放进支持列表。
        """
        for code in ("it", "ru", "pt", "ar", "hi", "th", "nl", "tr", "vi"):
            self.assertNotIn(code, pipeline.SUPPORTED_NOTE_LANGUAGES)

    def test_default_language_is_supported(self):
        """默认语言必须在支持列表里。"""
        self.assertIn(pipeline.DEFAULT_NOTE_LANGUAGE,
                      pipeline.SUPPORTED_NOTE_LANGUAGES)


if __name__ == "__main__":
    unittest.main()
