"""任务日志落盘的测试。

**测什么**：
`_log()` 写出的日志会同时进 stdout 和日志文件，
文件路径由 `PAWREAD_LOG_FILE` 指定，缺省 `logs/pawread.log`。

**为什么要落盘** —— stdout 进的是终端的滚动缓冲，只留最近几百行。
一本 140 块的书跑十几分钟，每块一条 `chunk` 日志，
几分钟后「任务创建 / 入队 / 出队」那些关键行就被冲掉了。
事后想回答「这个任务卡在哪一步」时，日志已经没了。

**测哪个库**：不碰数据库与 Redis，纯文件。

运行：

```bash
python3 -m pytest tests/test_job_logging.py -v
```
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pawread import logging_util
from pawread.web import jobs


class LogFileTest(unittest.TestCase):
    """日志落盘。"""

    def setUp(self):
        """准备一个临时日志文件。

        Returns:
            无。
        """
        self.temp_dir = tempfile.TemporaryDirectory()
        self.log_path = Path(self.temp_dir.name) / "pawread.log"
        self.env_patch = mock.patch.dict(
            os.environ, {"PAWREAD_LOG_FILE": str(self.log_path)})
        self.env_patch.start()
        # ★ 句柄是模块级单例 —— 每个用例都要重建，
        # ★ 否则上一个用例的临时目录被删掉后写入会失败。
        # ★ 句柄现在归 `logging_util` 管 —— `jobs._log` 委托给它，
        # ★ 补丁要打在真正持有句柄的那个模块上。
        self.handle_patch = mock.patch.object(logging_util, "_LOG_FILE", None)
        self.handle_patch.start()

    def tearDown(self):
        """关掉句柄并清理临时目录。

        Returns:
            无。
        """
        handle = logging_util._LOG_FILE
        if handle is not None:
            handle.close()
        self.handle_patch.stop()
        self.env_patch.stop()
        self.temp_dir.cleanup()

    def test_log_written_to_file(self):
        """一条日志要落进文件。

        Returns:
            无。
        """
        jobs._log("state", "task-test-log", state="noting", percent=27)
        self.assertTrue(self.log_path.exists())
        content = self.log_path.read_text(encoding="utf-8")
        # ★ 格式是 `[pawread] <ISO 时间戳> <事件名> ...` ——
        # ★ 时间戳夹在标记与事件名之间，断言要跟着改。
        self.assertIn("[pawread] ", content)
        self.assertIn(" state ", content)
        self.assertIn("task=task-test-log", content)
        self.assertIn("percent=27", content)
        # ★ 必须带绝对时间戳 —— 事后回答「卡在哪一步」全靠它。
        self.assertRegex(content, r"\[pawread\] \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
        # ★ 必须带耗时 —— 没有它就看不出「卡了多久」。
        self.assertIn("elapsed_ms=", content)
        self.assertIn("gap_ms=", content)

    def test_prompt_selection_log_has_depth_and_prompt(self):
        """提示词选择日志要记录详细程度与实际文件。

        Returns:
            无。
        """
        prompt_version = jobs.note_depth_prompt("full")
        jobs._log("note_prompt_selected", "task-test-depth",
                  note_depth="full", prompt_version=prompt_version,
                  prompt_file=jobs.note_prompt_file(prompt_version))
        content = self.log_path.read_text(encoding="utf-8")
        self.assertIn("note_prompt_selected", content)
        self.assertIn("note_depth=full", content)
        self.assertIn("prompt_version=generate_note_full", content)
        self.assertIn(
            "prompt_file=pawread/prompts/reader/generate_note_full.txt",
            content)

    def test_log_appends_not_truncates(self):
        """重启后追加，不覆盖历史。

        Returns:
            无。
        """
        jobs._log("enqueue", "task-test-log")
        first_size = self.log_path.stat().st_size
        jobs._log("chunk", "task-test-log", finished=1, total=10)
        self.assertGreater(self.log_path.stat().st_size, first_size)

    def test_unwritable_path_does_not_raise(self):
        """日志文件打不开时不能抛异常。

        **日志不能拖垮主流程** —— 磁盘满、目录没权限的时候，
        服务还得继续跑。

        Returns:
            无。
        """
        with mock.patch.object(logging_util, "_log_file_handle",
                               return_value=None):
            jobs._log("state", "task-test-log")

    def test_broken_file_handle_does_not_raise(self):
        """写文件中途失败不能抛异常。

        Returns:
            无。
        """
        handle = mock.Mock()
        handle.write.side_effect = OSError("disk full")
        with mock.patch.object(logging_util, "_log_file_handle",
                               return_value=handle):
            jobs._log("state", "task-test-log")
