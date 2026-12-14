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

        async def fake_submit(video, owner_id=0, note_language="cn"):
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


if __name__ == "__main__":
    unittest.main()
