"""带时间戳的任务日志。

**为什么单独一个模块** —— 日志要跨模块用：`pawread/web/jobs.py`
（调度）、`pawread/reader.py`（块处理）、`pawread/llm.py`（模型调用）
都要写。放在 `jobs.py` 里的话，`reader.py` 导入 `jobs` 会成环
（`jobs` 已经导入 `reader`）。

**为什么每条都要带时间** —— 原始格式是
`[pawread] chunk task=... finished=29 total=153 percent=18`，
**没有时间戳、没有耗时**。事后问「这个任务卡在哪一步、卡了多久」，
只能靠日志的先后顺序猜，看不出任何时长。

现在每条日志带三个时间量：

1. **绝对时间** —— ISO 8601 带时区与毫秒，跨进程、跨重启都能对齐。
2. **`elapsed_ms`** —— 距该任务**第一条**日志过了多久。
   「这个任务总共跑了多久」「它是在第几分钟卡住的」。
3. **`gap_ms`** —— 距该任务**上一条**日志过了多久。
   「这一步花了多久」「相邻两条之间是不是有异常长的空档」。

`elapsed_ms` 与 `gap_ms` 都是**按 task_id 分别记的**，
所以多本书并行时不会互相干扰。

**输出格式**（一行一条，`grep` 与 `awk` 都友好）：

```
[pawread] 2026-12-08T21:23:33.482+08:00 chunk task=task-abc finished=29 total=153 percent=18 elapsed_ms=287340 gap_ms=3902
```

**落盘** —— stdout 进的是终端滚动缓冲，只留最近几百行。一本 140 块的书
跑十几分钟，几分钟后「任务创建 / 入队 / 出队」那些关键行就被冲掉了。
落盘之后才能回答「这个任务当时卡在哪一步」。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .env import get_str

#: 日志文件路径。**空表示只写 stdout。**
#:
#: 环境变量 `PAWREAD_LOG_FILE` 可以指定路径，缺省 `logs/pawread.log`。
LOG_FILE_PATH = "logs/pawread.log"

#: 日志文件句柄。**惰性创建** —— 第一次写日志时才打开文件。
_LOG_FILE = None

#: 日志文件的锁。多个 worker 协程与线程会同时写。
_LOG_LOCK = threading.Lock()

#: 每个任务的时间基准。键是 `task_id`，值是 `(第一条日志的时间戳, 上一条日志的时间戳)`。
#:
#: **单调时钟** —— `time.monotonic()` 不受系统时间调整影响，
#: 算耗时必须用它，不能用 `time.time()`。
_TASK_TIMES: Dict[str, Tuple[float, float]] = {}

#: 任务时间基准的锁。
_TASK_TIMES_LOCK = threading.Lock()


def _log_file_handle():
    """取日志文件句柄（惰性创建）。

    **打不开就退回 stdout** —— 日志落盘失败不能让服务起不来。

    Returns:
        文件对象；打不开时返回 None。
    """
    global _LOG_FILE
    with _LOG_LOCK:
        if _LOG_FILE is not None:
            return _LOG_FILE
        raw = get_str("PAWREAD_LOG_FILE", LOG_FILE_PATH)
        if not raw:
            return None
        path = Path(raw)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # ★ 追加模式 —— 重启不覆盖历史日志。
            _LOG_FILE = path.open("a", encoding="utf-8")
        except OSError:
            return None
        return _LOG_FILE


def _now_iso() -> str:
    """取当前时间的 ISO 8601 字符串。

    **带时区与毫秒** —— 不带时区的话，日志跟别的机器上的记录对不上；
    只到秒的话，毫秒级的间隔（网络请求）分不出来。

    Returns:
        形如 `2026-12-08T21:23:33.482+08:00` 的字符串。
    """
    return datetime.now(timezone.utc).astimezone().isoformat(
        timespec="milliseconds")


def _task_timings(task_id: str) -> Tuple[int, int]:
    """取这个任务的 `elapsed_ms` 与 `gap_ms`，并推进时间基准。

    **第一个时间基准建立时**，`elapsed_ms` 与 `gap_ms` 都是 0 ——
    第一条日志没有「距上一条」可言。

    Args:
        task_id: 任务 id。空字符串表示与具体任务无关。

    Returns:
        `(elapsed_ms, gap_ms)` 二元组。
    """
    if not task_id:
        return (0, 0)
    now = time.monotonic()
    with _TASK_TIMES_LOCK:
        if task_id not in _TASK_TIMES:
            _TASK_TIMES[task_id] = (now, now)
            return (0, 0)
        first, previous = _TASK_TIMES[task_id]
        _TASK_TIMES[task_id] = (first, now)
        return (int((now - first) * 1000), int((now - previous) * 1000))


def reset_task_timings(task_id: Optional[str] = None) -> None:
    """清掉任务的时间基准。

    **测试用** —— 每个用例都要干净的时间基准，
    否则断言耗时会被上一个用例污染。

    Args:
        task_id: 任务 id。`None` 表示全部清掉。

    Returns:
        无。
    """
    with _TASK_TIMES_LOCK:
        if task_id is None:
            _TASK_TIMES.clear()
        else:
            _TASK_TIMES.pop(task_id, None)


def log(event: str, task_id: str = "", **fields: Any) -> None:
    """写一条任务日志。

    **任务生命周期必须可追溯** —— 队列是串行的，一个任务卡住
    后面所有人都在等。日志是唯一能回答「现在轮到谁了、
    卡在哪一步」的地方。

    **用 `print` 而不是 `logging`** —— 这个项目的日志走 stdout，
    `logging` 的 root logger 默认级别是 WARNING，INFO 级别的记录
    会被直接丢掉（这正是 Tornado 访问日志缺失的原因）。

    **同时写文件** —— stdout 进的是终端滚动缓冲，只留最近几百行。
    一本 140 块的书跑十几分钟，每块一条 `chunk` 日志，
    几分钟后「任务创建 / 入队 / 出队」那些关键行就被冲掉了。
    落盘之后才能回答「这个任务当时卡在哪一步」。

    **格式统一** —— `event` 是固定的动作名，`fields` 是补充信息，
    一行一条，便于 `grep` 与 `awk`。

    Args:
        event: 事件名，如 `enqueue`、`state`、`chunk`、`worker_error`。
        task_id: 任务 id。为空表示与具体任务无关。
        **fields: 补充字段。

    Returns:
        无。
    """
    parts = [f"[pawread] {_now_iso()} {event}"]
    if task_id:
        parts.append(f"task={task_id}")
    elapsed_ms, gap_ms = _task_timings(task_id)
    if task_id:
        parts.append(f"elapsed_ms={elapsed_ms}")
        parts.append(f"gap_ms={gap_ms}")
    for key, value in fields.items():
        parts.append(f"{key}={value}")
    line = " ".join(parts)
    print(line, flush=True)

    # ★ 落盘 —— 写文件失败不能影响主流程。
    handle = _log_file_handle()
    if handle is None:
        return
    with _LOG_LOCK:
        try:
            handle.write(line + "\n")
            handle.flush()
        except (OSError, ValueError):
            pass
