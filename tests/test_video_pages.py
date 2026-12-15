"""视频笔记页面与接口的测试。

**测什么**：
- `GET /videonotes` 返回设计稿原文件的内容，且注入
  `window.PAWREAD_VIDEO`，不改动原有样式与结构。
- `GET /videonotes/<不存在的 id>` 返回 404，但依然是同一份设计稿。
- `GET /api/videos/<id>/stream` 支持 Range（206 + Content-Range），
  并校验访问权限。
- `GET /api/video-notes/<id>` 只返回有权读的笔记。

**测哪个库**：MySQL 的 `pawread_test` 库，跑完删除；
MySQL 不可连时整组跳过。

运行：

```bash
python3 -m pytest tests/test_video_pages.py -v
```
"""

import json
import unittest
from pathlib import Path

from tornado.testing import AsyncHTTPTestCase
from sqlalchemy import text

from pawread.web import app as web_app, db


TEST_DB_NAME = "pawread_test"
ROOT = Path(__file__).resolve().parent.parent
DESIGN_HTML = (ROOT / "templates" / "video.html").read_text(encoding="utf-8")


def _async_value(value):
    """包成协程返回值。

    Args:
        value: 任意值。

    Returns:
        一个可被 `await` 的协程。
    """
    async def _inner():
        return value
    return _inner()


class VideoPagesTest(AsyncHTTPTestCase):
    """页面与接口的端到端测试。"""

    @classmethod
    def setUpClass(cls):
        """把连接指向测试库。

        Returns:
            无。
        """
        super().setUpClass()
        cls._orig_url = db.database_url
        head, _, _ = cls._orig_url().rpartition("/")
        db.database_url = lambda: head + f"/{TEST_DB_NAME}?charset=utf8mb4"
        db._ENGINE = None

    @classmethod
    def tearDownClass(cls):
        """还原连接配置。

        Returns:
            无。
        """
        db._ENGINE = None
        db.database_url = cls._orig_url
        super().tearDownClass()

    def get_app(self):
        """构造 Tornado 应用。

        Returns:
            应用实例。
        """
        return web_app.make_app()

    def setUp(self):
        """建库建表并清空视频相关表。

        **`AsyncHTTPTestCase` 不是 `IsolatedAsyncioTestCase`**，
        没有 `asyncSetUp` 钩子，所以这里用 `asyncio.run` 做一次异步准备。

        Returns:
            无。
        """
        super().setUp()
        # **用 Tornado 自己的 IOLoop 跑准备与播种** —— 请求处理也在
        # 这个循环上，连接池里的连接不能跨循环复用。
        # 每个用例一个循环，先把上一个用例留下的引擎丢掉。
        db._ENGINE = None
        self.io_loop.run_sync(self._prepare)

    async def _prepare(self):
        """异步准备测试库。

        Returns:
            无。
        """
        from pawread.web import db as web_db
        from sqlalchemy.ext.asyncio import create_async_engine

        # **`_orig_url` 是存在类上的函数**，用 `self._orig_url()` 会把它
        # 当成方法绑定（多传一个 self）。从类上取就不会绑定。
        base = type(self)._orig_url()
        head, _, _ = base.rpartition("/")
        admin = create_async_engine(head + "/?charset=utf8mb4", future=True)
        try:
            async with admin.begin() as conn:
                await conn.execute(text(
                    f"CREATE DATABASE IF NOT EXISTS `{TEST_DB_NAME}` "
                    "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"))
        except Exception:
            self.skipTest("MySQL 不可连，跳过视频页面测试")
        finally:
            await admin.dispose()

        await web_db.create_all()
        async with web_db.db_session() as conn:
            for table in ("task_chunk", "reading_task", "video_segment",
                          "video_note", "video_transcript", "user_video",
                          "video"):
                await conn.execute(text(f"DELETE FROM `{table}`"))


    def _seed(self, seed):
        """在 Tornado 的 IOLoop 上跑一次异步播种。

        Args:
            seed: 无参协程函数，返回播种结果。

        Returns:
            播种结果。
        """
        return self.io_loop.run_sync(seed)

    def test_videonotes_page_serves_design_untouched(self):
        """页面就是设计稿原文件，只追加了数据脚本。"""
        response = self.fetch("/videonotes")
        self.assertEqual(response.code, 200)
        body = response.body.decode("utf-8")

        # 注入的脚本在原文件之后，原文件内容原样保留。
        self.assertIn("window.PAWREAD_VIDEO", body)
        original = DESIGN_HTML.replace("</body>",
                                       "", 1) if "</body>" in DESIGN_HTML \
            else DESIGN_HTML
        self.assertTrue(body.startswith(original.rstrip()[:200]),
                        "页面开头应与设计稿一致")
        # 样式块与主结构必须原样出现。
        self.assertIn('id="panelTranscript"', body)
        self.assertIn('id="langTaskMenu"', body)
        self.assertIn("pawrune-sanctuary-bg", body)

    def test_videonotes_not_found_returns_404_with_page(self):
        """无权或不存在的视频：404，但仍是同一份设计稿。"""
        response = self.fetch("/videonotes/999999")
        self.assertEqual(response.code, 404)
        body = response.body.decode("utf-8")
        self.assertIn("window.PAWREAD_VIDEO", body)
        self.assertIn('"notFound": true', body)

    def test_stream_supports_range(self):
        """Range 请求返回 206 与 Content-Range。"""
        import tempfile
        media = Path(tempfile.mkdtemp()) / "sample.mp4"
        media.write_bytes(bytes(range(256)) * 40)  # 10240 字节

        async def seed():
            video = await db.upsert_video(
                1, "sample", file_path=str(media),
                file_bytes=media.stat().st_size,
                file_sha256="9" * 64, file_format="mp4")
            await db.link_user_video(0, video["id"])
            return video["id"]

        video_id = self._seed(seed)

        full = self.fetch(f"/api/videos/{video_id}/stream")
        self.assertEqual(full.code, 200)
        self.assertEqual(len(full.body), 10240)
        self.assertEqual(full.headers["Accept-Ranges"], "bytes")

        part = self.fetch(f"/api/videos/{video_id}/stream",
                          headers={"Range": "bytes=100-199"})
        self.assertEqual(part.code, 206)
        self.assertEqual(len(part.body), 100)
        self.assertEqual(part.headers["Content-Range"],
                         "bytes 100-199/10240")

    def test_stream_denies_private_video_of_others(self):
        """别人的私密视频：404，不暴露存在性。"""
        import tempfile
        media = Path(tempfile.mkdtemp()) / "private.mp4"
        media.write_bytes(b"x" * 100)

        async def seed():
            video = await db.upsert_video(
                2, "private", file_path=str(media), file_sha256="8" * 64,
                file_format="mp4")
            await db.link_user_video(2, video["id"], visibility="private")
            return video["id"]

        video_id = self._seed(seed)
        # 以另一个用户身份访问才叫「别人的私密视频」。
        # 登录态由 cookie 表达，这里直接替换当前用户解析。
        from unittest import mock
        with mock.patch("pawread.web.auth.current_user",
                        new=lambda handler: _async_value({"id": 5})):
            response = self.fetch(f"/api/videos/{video_id}/stream")
        self.assertEqual(response.code, 404)

    def test_unimplemented_method_returns_json_not_500(self):
        """POST 打到只支持 GET 的接口：405 的 JSON 错误，而不是序列化崩溃。

        Tornado 在 `write_error(405, exc_info=...)` 里把异常类塞进参数，
        异常类是 `type` 对象，不能直接 json.dumps。
        HEAD 不能用 —— 它的响应按规范没有正文，断言不了 JSON。
        """
        response = self.fetch("/api/videos/1/stream", method="POST",
                              body="")
        self.assertEqual(response.code, 405)
        payload = json.loads(response.body)
        self.assertEqual(payload["error_code"], "httpStatus")
        self.assertEqual(payload["error_params"]["status"], 405)

    def test_transcribe_creates_task_for_owner(self):
        """主人点「提取字幕」：建任务并返回 task_id。"""
        import tempfile
        from unittest import mock
        media = Path(tempfile.mkdtemp()) / "mine.mp4"
        media.write_bytes(b"x" * 100)

        async def seed():
            video = await db.upsert_video(
                3, "mine", file_path=str(media), file_sha256="7" * 64,
                file_format="mp4")
            await db.link_user_video(3, video["id"], visibility="private")
            return video["id"]

        video_id = self._seed(seed)

        submitted = {}

        async def fake_submit(video, owner_id=0, note_language="zh"):
            submitted.update(video_id=video["id"], owner_id=owner_id,
                             note_language=note_language)
            return type("J", (), {"task_id": "task-abc"})()

        with mock.patch("pawread.web.auth.current_user",
                        new=lambda handler: _async_value(
                            {"id": 3, "name": "owner"})), \
                mock.patch("pawread.web.api.has_llm_credentials_async",
                           new=lambda owner_id=0: _async_value(True)), \
                mock.patch("pawread.web.api.JOB_RUNNER") as runner:
            runner.submit_video_transcription = fake_submit
            response = self.fetch(
                f"/api/videos/{video_id}/transcribe", method="POST",
                body="{}", headers={"Content-Type": "application/json"})
        self.assertEqual(response.code, 200)
        self.assertEqual(json.loads(response.body)["task_id"], "task-abc")
        self.assertEqual(submitted["video_id"], video_id)
        self.assertEqual(submitted["owner_id"], 3)

    def test_transcribe_logs_request_processing_and_response(self):
        """每次 transcribe 请求都记录参数、进入处理和完成结果。"""
        import tempfile
        from unittest import mock

        media = Path(tempfile.mkdtemp()) / "logged.mp4"
        media.write_bytes(b"x" * 100)

        async def seed():
            video = await db.upsert_video(
                6, "logged", file_path=str(media), file_sha256="6" * 64,
                file_format="mp4")
            await db.link_user_video(6, video["id"], visibility="private")
            return video["id"]

        video_id = self._seed(seed)
        recorded = []

        async def fake_submit(video, owner_id=0, note_language="cn"):
            return type("Job", (), {
                "task_id": "task-logged", "state": "pending",
                "note_language": note_language,
            })()

        def fake_log(event, **fields):
            recorded.append((event, fields))

        with mock.patch("pawread.web.auth.current_user",
                        new=lambda handler: _async_value({"id": 6})), \
                mock.patch("pawread.web.api.has_llm_credentials_async",
                           new=lambda owner_id=0: _async_value(True)), \
                mock.patch("pawread.web.api._log", new=fake_log), \
                mock.patch("pawread.web.api.JOB_RUNNER") as runner:
            runner.submit_video_transcription = fake_submit
            response = self.fetch(
                f"/api/videos/{video_id}/transcribe", method="POST",
                body='{"note_language": "cn"}',
                headers={"Content-Type": "application/json"})

        self.assertEqual(response.code, 200)
        events = [event for event, _ in recorded]
        self.assertTrue(any(item.startswith("video_") and item.endswith("_button_received") for item in events))
        self.assertIn("video_transcribe_request", events)
        self.assertIn("video_transcribe_processing", events)
        self.assertIn("video_api_response", events)
        request_fields = next(fields for event, fields in recorded
                              if event.endswith("_button_received")
                              and fields.get("api_event") == "transcribe")
        self.assertIn("note_language", request_fields["body"])
        processing_fields = next(fields for event, fields in recorded
                                 if event == "video_transcribe_processing")
        self.assertEqual(processing_fields["language"], "zh")
        response_fields = [fields for event, fields in recorded
                           if event == "video_api_response"
                           and fields.get("api_event") == "transcribe"]
        self.assertEqual(response_fields[-1]["status"], 200)
        self.assertEqual(response_fields[-1]["task_id"], "task-logged")

    def test_transcribe_denies_private_video_of_others(self):
        """别人的私密视频：不允许建任务，404。"""
        import tempfile
        from unittest import mock
        media = Path(tempfile.mkdtemp()) / "other.mp4"
        media.write_bytes(b"x" * 100)

        async def seed():
            video = await db.upsert_video(
                4, "other", file_path=str(media), file_sha256="6" * 64,
                file_format="mp4")
            await db.link_user_video(4, video["id"], visibility="private")
            return video["id"]

        video_id = self._seed(seed)
        with mock.patch("pawread.web.auth.current_user",
                        new=lambda handler: _async_value({"id": 5})):
            response = self.fetch(
                f"/api/videos/{video_id}/transcribe", method="POST",
                body="{}", headers={"Content-Type": "application/json"})
        self.assertEqual(response.code, 404)

    def test_reset_logs_request_processing_and_response(self):
        """每次 reset 请求都记录参数、进入处理和完成结果。"""
        import tempfile
        from unittest import mock

        media = Path(tempfile.mkdtemp()) / "reset-logged.mp4"
        media.write_bytes(b"x" * 100)

        async def seed():
            video = await db.upsert_video(
                7, "reset-logged", file_path=str(media),
                file_sha256="7" * 64, file_format="mp4")
            await db.link_user_video(7, video["id"], visibility="private")
            return video["id"]

        video_id = self._seed(seed)
        recorded = []

        def fake_log(event, **fields):
            recorded.append((event, fields))

        with mock.patch("pawread.web.auth.current_user",
                        new=lambda handler: _async_value({"id": 7})), \
                mock.patch("pawread.web.api._log", new=fake_log), \
                mock.patch("pawread.web.api.JOB_RUNNER") as runner:
            runner.purge_video_tasks = lambda video_id: _async_value(0)
            response = self.fetch(
                f"/api/videos/{video_id}/reset-state", method="POST",
                body="{}", headers={"Content-Type": "application/json"})

        self.assertEqual(response.code, 200)
        events = [event for event, _ in recorded]
        self.assertTrue(any(item.startswith("video_") and item.endswith("_button_received") for item in events))
        self.assertIn("video_state_reset_processing", events)
        self.assertIn("video_api_response", events)
        request_fields = next(fields for event, fields in recorded
                              if event.endswith("_button_received")
                              and fields.get("api_event") == "reset")
        self.assertIn("body", request_fields)
        response_fields = [fields for event, fields in recorded
                           if event == "video_api_response"
                           and fields.get("api_event") == "reset"]
        self.assertEqual(response_fields[-1]["status"], 200)
        self.assertIn("result", response_fields[-1])

    def test_other_users_incomplete_or_private_notes_are_not_versions(self):
        """别人的非公开/未完成笔记不进下拉框，也不当作任务显示。"""
        import tempfile
        from unittest import mock

        media = Path(tempfile.mkdtemp()) / "hidden.mp4"
        media.write_bytes(b"x" * 100)

        async def seed():
            video = await db.upsert_video(
                23, "hidden", file_path=str(media),
                file_sha256="c" * 64, file_format="mp4")
            await db.link_user_video(23, video["id"], visibility="public")
            async with db.db_session() as session:
                session.add(db.VideoNote(
                    video_id=video["id"], user_id=2, language="zh",
                    visibility="private", status="complete"))
                session.add(db.VideoNote(
                    video_id=video["id"], user_id=2, language="en",
                    visibility="public", status="none"))
                await session.commit()
            return video["id"]

        video_id = self._seed(seed)
        with mock.patch("pawread.web.auth.current_user",
                        new=lambda handler: _async_value({"id": 1})):
            page = self.fetch(f"/videonotes/{video_id}")
            self.assertEqual(page.code, 200)
            page_data = json.loads(page.body.decode("utf-8").split(
                "<script>window.PAWREAD_VIDEO = ")[1].split(";</script>")[0])
        self.assertEqual(page_data["video"]["notes"], [])

    def test_other_users_running_tasks_never_appear(self):
        """别人的任务不显示：Redis 里 owner=2 的任务不属于当前用户。"""
        import tempfile
        from unittest import mock

        from pawread.web import task_state, video_pipeline

        media = Path(tempfile.mkdtemp()) / "other-task.mp4"
        media.write_bytes(b"x" * 100)

        async def seed():
            video = await db.upsert_video(
                24, "other-task", file_path=str(media),
                file_sha256="d" * 64, file_format="mp4")
            await db.link_user_video(24, video["id"], visibility="public")
            return video["id"]

        video_id = self._seed(seed)
        key = f"test-hidden-task-{video_id}"
        task = {"id": key, "owner_id": 2, "video_id": video_id,
                "note_language": "en", "state": "noting", "progress": 45,
                "is_deleted": 0}

        async def staged_list():
            return await video_pipeline.resolve_accessible_video(
                str(video_id), 1)

        with mock.patch.object(task_state, "list_all_tasks",
                               new=lambda: _async_value([task])):
            resolved = self.io_loop.run_sync(staged_list)
        self.assertEqual(resolved["notes"], [])

    def test_transcribe_reports_running_task(self):
        """同一视频同一语言已在跑：409，而不是再建一个任务。"""
        import tempfile
        from unittest import mock
        media = Path(tempfile.mkdtemp()) / "busy.mp4"
        media.write_bytes(b"x" * 100)

        async def seed():
            video = await db.upsert_video(
                5, "busy", file_path=str(media), file_sha256="5" * 64,
                file_format="mp4")
            await db.link_user_video(5, video["id"], visibility="private")
            return video["id"]

        video_id = self._seed(seed)

        async def fake_submit(video, owner_id=0, note_language="cn"):
            return None

        with mock.patch("pawread.web.auth.current_user",
                        new=lambda handler: _async_value(
                            {"id": 5, "name": "owner"})), \
                mock.patch("pawread.web.api.has_llm_credentials_async",
                           new=lambda owner_id=0: _async_value(True)), \
                mock.patch("pawread.web.api.JOB_RUNNER") as runner:
            runner.submit_video_transcription = fake_submit
            response = self.fetch(
                f"/api/videos/{video_id}/transcribe", method="POST",
                body="{}", headers={"Content-Type": "application/json"})
        self.assertEqual(response.code, 409)
        self.assertEqual(json.loads(response.body)["error_code"],
                         "videoTranscribeRunning")

    def test_public_notes_are_versions_not_tasks_and_block_duplicates(self):
        """别人的公开完成笔记可作为版本读取，但不能变成任务，且阻止重建。"""
        import tempfile
        from unittest import mock

        media = Path(tempfile.mkdtemp()) / "public-note.mp4"
        media.write_bytes(b"x" * 100)

        async def seed():
            video = await db.upsert_video(
                21, "public-note", file_path=str(media),
                file_sha256="a" * 64, file_format="mp4")
            await db.link_user_video(21, video["id"], visibility="public")
            path = Path(tempfile.mkdtemp()) / "other.md"
            path.write_text("# 别人的英文笔记", encoding="utf-8")
            async with db.db_session() as session:
                session.add(db.VideoNote(
                    video_id=video["id"], user_id=2, language="en",
                    visibility="public", status="complete",
                    file_path=str(path)))
                await session.commit()
            return video["id"]

        video_id = self._seed(seed)
        with mock.patch("pawread.web.auth.current_user",
                        new=lambda handler: _async_value({"id": 1})):
            page = self.fetch(f"/videonotes/{video_id}")
            self.assertEqual(page.code, 200)
            page_data = json.loads(page.body.decode("utf-8").split(
                "<script>window.PAWREAD_VIDEO = ")[1].split(";</script>")[0])
            async def notes():
                return await db.list_video_notes(video_id)
            seeded = self.io_loop.run_sync(notes)
            self.assertEqual([(row["video_id"], row["user_id"],
                               row["visibility"], row["status"])
                              for row in seeded],
                             [(video_id, 2, "public", "complete")])
            versions = page_data["video"]["notes"]
            self.assertEqual(len(versions), 1,
                             (page_data["video"].get("reference"), versions))
            en_versions = [entry for entry in versions
                           if entry["language"] == "en"]
            self.assertEqual(len(en_versions), 1)
            self.assertFalse(en_versions[0]["is_mine"])
            self.assertFalse(en_versions[0].get("task_id", ""))
            note_id = en_versions[0]["id"]
            note_response = self.fetch(f"/api/video-notes/{note_id}")
            self.assertEqual(note_response.code, 200)
            self.assertIn("别人的英文笔记", note_response.body.decode())

        async def no_task(video, owner_id=0, note_language="en"):
            return None

        with mock.patch("pawread.web.auth.current_user",
                        new=lambda handler: _async_value({"id": 1})), \
                mock.patch("pawread.web.api.has_llm_credentials_async",
                           new=lambda owner_id=0: _async_value(True)), \
                mock.patch("pawread.web.api.JOB_RUNNER") as runner:
            runner.submit_video_transcription = no_task
            response = self.fetch(
                f"/api/videos/{video_id}/transcribe", method="POST",
                body='{"note_language":"en"}',
                headers={"Content-Type": "application/json"})
        self.assertEqual(response.code, 409)
        self.assertEqual(json.loads(response.body)["error_code"],
                         "videoTranscribeRunning")

    def test_dropdown_switching_returns_each_entry_own_data(self):
        """下拉任务切换的后端模拟：前端每次只带一个条目的 note_id/task_id。

        前端链路（static/js/video.js）：
        - 页面加载：GET /videonotes/<video_id> 注入 PAWREAD_VIDEO，
          其中 video.notes 就是下拉条目；
        - 点条目：pawreadSelectNote(noteId, button, taskId) 把
          info.note_id 设为该条目 id（纯任务条目为 0）；
        - 取内容：loadNote() 只对 note_id != 0 发
          GET /api/video-notes/<note_id>，运行任务条目不发请求，
          改靠 WS 按 watchedTaskId 过滤 task_id 后渲染。

        本测试在后端复刻这三步，断言切换参数后拿到的是
        各自条目的数据，而不是上一条的残留或默认条目。
        """
        import tempfile
        from unittest import mock

        from pawread.web import task_state

        media = Path(tempfile.mkdtemp()) / "dropdown.mp4"
        media.write_bytes(b"x" * 100)
        zh_path = Path(tempfile.mkdtemp()) / "zh.md"
        zh_path.write_text("# 中文笔记 ZH-UNIQUE", encoding="utf-8")
        en_path = Path(tempfile.mkdtemp()) / "en.md"
        en_path.write_text("# English note EN-UNIQUE", encoding="utf-8")
        other_path = Path(tempfile.mkdtemp()) / "other.md"
        other_path.write_text("# 别人的私钥 OTHER-UNIQUE", encoding="utf-8")

        async def seed():
            video = await db.upsert_video(
                31, "dropdown", file_path=str(media),
                file_sha256="e" * 64, file_format="mp4")
            await db.link_user_video(31, video["id"], visibility="public")
            async with db.db_session() as session:
                session.add(db.VideoNote(
                    video_id=video["id"], user_id=31, language="zh",
                    visibility="private", status="complete",
                    file_path=str(zh_path)))
                session.add(db.VideoNote(
                    video_id=video["id"], user_id=31, language="en",
                    visibility="private", status="complete",
                    file_path=str(en_path)))
                # 别人的私密笔记：既不该进下拉框，也不能按 id 读到。
                session.add(db.VideoNote(
                    video_id=video["id"], user_id=99, language="ja",
                    visibility="private", status="complete",
                    file_path=str(other_path)))
                await session.commit()
            notes = await db.list_video_notes(video["id"])
            by_language = {row["language"]: row for row in notes
                           if row["user_id"] == 31}
            return video["id"], by_language["zh"]["id"], \
                by_language["en"]["id"], \
                [row["id"] for row in notes if row["user_id"] == 99][0]

        video_id, zh_note_id, en_note_id, other_note_id = self._seed(seed)
        running_task = {
            "id": "task-dropdown-ja", "owner_id": 31,
            "video_id": video_id, "note_language": "ja",
            "state": "noting", "progress": 45, "is_deleted": 0,
            "created_time": "2026-12-15 10:00:00",
        }

        with mock.patch("pawread.web.auth.current_user",
                        new=lambda handler: _async_value({"id": 31})), \
                mock.patch.object(task_state, "list_all_tasks",
                                  new=lambda: _async_value([running_task])):
            # 第一步：页面注入的下拉条目必须三条互不相同。
            page = self.fetch(f"/videonotes/{video_id}")
            self.assertEqual(page.code, 200)
            page_data = json.loads(page.body.decode("utf-8").split(
                "<script>window.PAWREAD_VIDEO = ")[1].split(";</script>")[0])
            entries = page_data["video"]["notes"]
            by_language = {entry["language"]: entry for entry in entries}
            self.assertEqual(set(by_language), {"zh", "en", "ja"})
            self.assertEqual(by_language["zh"]["id"], zh_note_id)
            self.assertEqual(by_language["en"]["id"], en_note_id)
            self.assertFalse(by_language["zh"].get("task_id", ""))
            self.assertFalse(by_language["en"].get("task_id", ""))
            # 运行任务条目：note_id 为 0、task_id 指向该任务、带进度。
            running_entry = by_language["ja"]
            self.assertEqual(running_entry["task_id"], "task-dropdown-ja")
            self.assertEqual(running_entry["status"], "running")
            self.assertEqual(running_entry["progress"], 45)
            self.assertFalse(running_entry["id"])

            # 第二步：按前端 loadNote() 实际发的参数切换两个已完成条目，
            # 返回内容必须各自对应且互不串扰。
            zh_response = self.fetch(f"/api/video-notes/{zh_note_id}")
            self.assertEqual(zh_response.code, 200)
            self.assertIn("ZH-UNIQUE", zh_response.body.decode("utf-8"))
            self.assertNotIn("EN-UNIQUE", zh_response.body.decode("utf-8"))

            en_response = self.fetch(f"/api/video-notes/{en_note_id}")
            self.assertEqual(en_response.code, 200)
            self.assertIn("EN-UNIQUE", en_response.body.decode("utf-8"))
            self.assertNotIn("ZH-UNIQUE", en_response.body.decode("utf-8"))

            # 反向再切回，确保不是缓存了第一次响应。
            zh_again = self.fetch(f"/api/video-notes/{zh_note_id}")
            self.assertIn("ZH-UNIQUE", zh_again.body.decode("utf-8"))
            self.assertEqual(zh_response.body, zh_again.body)

            # 纯任务条目前端不发 /api/video-notes/0；后端对 0 也必须拒绝，
            # 不能退回默认笔记冒充该任务的内容。
            zero_response = self.fetch("/api/video-notes/0")
            self.assertEqual(zero_response.code, 404)

            # 不存在的 id 与别人的私密笔记 id 都不能读到内容。
            missing_response = self.fetch("/api/video-notes/999999")
            self.assertEqual(missing_response.code, 404)
            other_response = self.fetch(f"/api/video-notes/{other_note_id}")
            self.assertEqual(other_response.code, 404)
            self.assertNotIn("OTHER-UNIQUE",
                             other_response.body.decode("utf-8"))

    def test_reset_soft_deletes_all_video_tasks_and_allows_new_task(self):
        """Reset 清掉所有任务记录并释放名额，之后能立即新建中文任务。"""
        import tempfile
        from unittest import mock

        from pawread.web import jobs as jobs_module
        from pawread.web.jobs import JobRunner

        media = Path(tempfile.mkdtemp()) / "reset-all.mp4"
        media.write_bytes(b"x" * 100)

        async def seed():
            video = await db.upsert_video(
                22, "reset-all", file_path=str(media),
                file_sha256="b" * 64, file_format="mp4")
            await db.link_user_video(22, video["id"], visibility="private")
            for note_language, state in (("zh", "noted"), ("en", "transcribing")):
                await db.upsert_reading_task(
                    f"task-{note_language}", owner_id=22, title="reset-all",
                    note_language=note_language, video_id=video["id"],
                    state=state)
            return video["id"]

        video_id = self._seed(seed)

        async def before():
            async with db.db_session() as session:
                result = await session.execute(
                    text("SELECT COUNT(*) AS task_count FROM reading_task "
                         "WHERE video_id = :video_id"),
                    {"video_id": video_id})
                return result.scalar_one()

        self.assertEqual(self.io_loop.run_sync(before), 2)
        with mock.patch("pawread.web.auth.current_user",
                        new=lambda handler: _async_value({"id": 22})), \
                mock.patch("pawread.web.api.JOB_RUNNER") as runner:
            runner.purge_video_tasks = mock.AsyncMock(return_value=2)
            response = self.fetch(
                f"/api/videos/{video_id}/reset-state", method="POST", body="")

        self.assertEqual(response.code, 200)
        self.assertEqual(json.loads(response.body)["purged_tasks"], 2)

        async def after():
            async with db.db_session() as session:
                result = await session.execute(
                    text("SELECT state, is_deleted FROM reading_task "
                         "WHERE video_id = :video_id"),
                    {"video_id": video_id})
                rows = [dict(row._mapping) for row in result]
            return rows, await db.find_running_video_task(
                video_id, "zh", 22), await db.find_running_video_task(
                video_id, "en", 22)

        rows, running_zh, running_en = self.io_loop.run_sync(after)
        self.assertTrue(all(row["is_deleted"] for row in rows))
        self.assertTrue(all(row["state"] == "cancelled" for row in rows))
        self.assertIsNone(running_zh)
        self.assertIsNone(running_en)

        # 真实提交链路：只 mock 凭据和 Redis 资源写入，不 mock JobRunner。
        runner = JobRunner()
        calls = []

        async def fake_upsert(task_id, **fields):
            calls.append((task_id, fields))
            return fields

        async def fake_credentials(owner_id=0):
            return True

        async def fake_resource(task_id, **fields):
            return True

        with mock.patch.object(jobs_module, "has_llm_credentials_async",
                               new=fake_credentials), \
                mock.patch.object(jobs_module.task_state, "write_resource",
                                  new=fake_resource), \
                mock.patch.object(db, "upsert_reading_task",
                                  new=fake_upsert):
            job = self.io_loop.run_sync(lambda: runner.submit_video_transcription(
                {"id": video_id, "title": "reset-all",
                 "file_path": str(media)}, owner_id=22,
                note_language="zh"))
        self.assertEqual(job.note_language, "zh")
        self.assertEqual(calls[0][1]["video_id"], video_id)


if __name__ == "__main__":
    unittest.main()
