"""带时间戳与耗时的日志测试。

**测什么**：
1. 每条日志带 ISO 时间戳 —— 事后回答「卡在哪一步」全靠它。
2. 每条日志带 `elapsed_ms`（距任务第一条日志）与
   `gap_ms`（距该任务上一条日志）—— 没有它就看不出「卡了多久」。
3. 两个任务的时间基准互不干扰 —— 多本书并行时不能串。
4. `reset_task_timings()` 能清掉基准 —— 测试之间不能互相污染。

**测哪个库**：不碰数据库与 Redis，纯文件与时间。

运行：

```bash
python3 -m pytest tests/test_logging_util.py -v
```
"""

import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from pawread import logging_util


class LogTimingTest(unittest.TestCase):
    """日志格式与耗时计算。"""

    def setUp(self):
        """准备临时日志文件并清空时间基准。

        Returns:
            无。
        """
        self.temp_dir = tempfile.TemporaryDirectory()
        self.log_path = Path(self.temp_dir.name) / "pawread.log"
        self.env_patch = mock.patch.dict(
            os.environ, {"PAWREAD_LOG_FILE": str(self.log_path)})
        self.env_patch.start()
        self.handle_patch = mock.patch.object(logging_util, "_LOG_FILE", None)
        self.handle_patch.start()
        logging_util.reset_task_timings()

    def tearDown(self):
        """关掉句柄并清理。

        Returns:
            无。
        """
        handle = logging_util._LOG_FILE
        if handle is not None:
            handle.close()
        self.handle_patch.stop()
        self.env_patch.stop()
        self.temp_dir.cleanup()
        logging_util.reset_task_timings()

    def _lines(self):
        """读日志文件的行。

        Returns:
            行列表。
        """
        return self.log_path.read_text(encoding="utf-8").splitlines()

    def test_line_has_iso_timestamp(self):
        """每条日志都要有 ISO 时间戳。

        Returns:
            无。
        """
        logging_util.log("enqueue", "task-t1")
        line = self._lines()[0]
        self.assertRegex(
            line,
            r"^\[pawread\] \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}"
            r"[+-]\d{2}:\d{2} enqueue task=task-t1")

    def test_line_has_elapsed_and_gap(self):
        """每条日志都要有 `elapsed_ms` 与 `gap_ms`。

        Returns:
            无。
        """
        logging_util.log("enqueue", "task-t2")
        logging_util.log("chunk", "task-t2", finished=1)
        lines = self._lines()
        self.assertIn("elapsed_ms=", lines[0])
        self.assertIn("gap_ms=", lines[0])
        self.assertIn("elapsed_ms=", lines[1])
        self.assertIn("gap_ms=", lines[1])

    def test_first_line_is_zero(self):
        """第一条日志的耗时是 0 —— 没有「上一条」可算。

        Returns:
            无。
        """
        logging_util.log("enqueue", "task-t3")
        line = self._lines()[0]
        self.assertIn("elapsed_ms=0", line)
        self.assertIn("gap_ms=0", line)

    def test_gap_grows_with_real_sleep(self):
        """`gap_ms` 要真的随时间增长。

        **这是「卡了多久」的唯一依据** —— 它不涨就说明日志写错了。

        Returns:
            无。
        """
        logging_util.log("enqueue", "task-t4")
        time.sleep(0.15)
        logging_util.log("chunk", "task-t4", finished=1)
        second = self._lines()[1]
        gap = int(re.search(r"gap_ms=(\d+)", second).group(1))
        self.assertGreaterEqual(gap, 100)

    def test_elapsed_accumulates_across_lines(self):
        """`elapsed_ms` 是距第一条日志，不是距上一条。

        Returns:
            无。
        """
        logging_util.log("enqueue", "task-t5")
        time.sleep(0.12)
        logging_util.log("chunk", "task-t5", finished=1)
        time.sleep(0.12)
        logging_util.log("chunk", "task-t5", finished=2)
        lines = self._lines()
        first_gap = int(re.search(r"gap_ms=(\d+)", lines[0]).group(1))
        second_gap = int(re.search(r"gap_ms=(\d+)", lines[1]).group(1))
        third_gap = int(re.search(r"gap_ms=(\d+)", lines[2]).group(1))
        third_elapsed = int(re.search(r"elapsed_ms=(\d+)", lines[2]).group(1))
        self.assertEqual(first_gap, 0)
        # 第三条的 elapsed 应该约等于前两条 gap 之和。
        self.assertGreaterEqual(third_elapsed, second_gap + third_gap - 20)

    def test_tasks_do_not_share_timing(self):
        """两个任务的时间基准不能互相干扰。

        **多本书并行时这是必须的** —— 否则一本书的耗时
        会算到另一本书头上。

        Returns:
            无。
        """
        logging_util.log("enqueue", "task-a")
        time.sleep(0.15)
        logging_util.log("enqueue", "task-b")
        lines = self._lines()
        # 任务 b 的第一条日志 —— 它的 elapsed 必须是 0。
        self.assertIn("task=task-b elapsed_ms=0", lines[1])

    def test_reset_clears_timing(self):
        """`reset_task_timings()` 清掉基准。

        Returns:
            无。
        """
        logging_util.log("enqueue", "task-t6")
        logging_util.reset_task_timings("task-t6")
        logging_util.log("chunk", "task-t6", finished=1)
        second = self._lines()[1]
        self.assertIn("elapsed_ms=0", second)

    def test_no_task_id_means_no_timing_fields(self):
        """不带任务 id 的日志不加耗时字段。

        **全局事件**（比如 worker 启动）不属于任何任务，
        硬加 `elapsed_ms` 反而误导。

        Returns:
            无。
        """
        logging_util.log("worker_start", workers=16)
        line = self._lines()[0]
        self.assertNotIn("elapsed_ms=", line)
        self.assertNotIn("gap_ms=", line)

    def test_fields_are_written_in_order(self):
        """补充字段按传入顺序写。

        Returns:
            无。
        """
        logging_util.log("chunk", "task-t7", finished=3, total=52,
                         percent=5, in_flight=8)
        line = self._lines()[0]
        self.assertIn("finished=3 total=52 percent=5 in_flight=8", line)


if __name__ == "__main__":
    unittest.main()
