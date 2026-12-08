"""在飞 LLM 调用的登记表。

**为什么需要它** —— 中止任务时，光在 Redis 写一个标记是不够的。
正在跑的模型调用是 `await client.post(...)`，它在等 HTTP 响应，
**不会主动去看那个标记**。标记只保证「下一块开始前会停下」，
在飞的那几个请求还是会跑完 —— 每个 4 到 10 秒。

要把在飞的请求真正打断，必须能拿到它的 `asyncio.Task` 并调用
`task.cancel()`。`CancelledError` 会在 await 点抛出，
`httpx` 会关闭那条连接，请求不再等响应。

**为什么登记表按 `task_id` 分组** —— 一本书对应一个 `task_id`，
一个 `task_id` 下可能有 8 个块协程、每个块一次模型调用。
中止时要打断的是「这本书的所有在飞请求」，不是全局所有请求
（别的书还在正常跑，不能连带停掉）。

**线程安全** —— 登记与取消都发生在事件循环线程里
（`JobRunner.cancel` 是 async，`reader` 的 worker 也是协程），
所以用普通 `dict` + `set` 就够，不需要锁。加锁反而增加复杂度。

**为什么不用弱引用** —— `asyncio.Task` 被移除时必须有别的强引用
（事件循环的 `_scheduled` 或 `gather` 的 future），
否则 Task 可能在完成前被 GC 掉。这里显式持有，
保证「在飞」的 Task 一定活着，登记才准确。
"""

from __future__ import annotations

import asyncio
from typing import Dict, Set


#: 在飞 LLM 调用的登记表。键是 `task_id`，值是该任务的 Task 集合。
_LLM_TASKS: Dict[str, Set["asyncio.Task"]] = {}

#: 已经被中止过的任务。键是 `task_id`。
#:
#: **为什么需要它** —— `cancel_all()` 只能取消「调用它的那一刻」
#: 已经登记在册的 Task。但块 worker 从 Redis 读到中止标记、
#: 到它真正登记 LLM 调用之间有一个窗口：
#:
#: ```
#: process_chunk:  is_cancelled() 检查通过  ← 中止发生在这之后
#: process_chunk:  登记 LLM 调用              ← cancel_all 已经跑完了
#: ```
#:
#: 这时候这个新登记的调用就漏掉了 —— 它不会被取消，
#: 也不会被中止标记拦住（标记只在块开头检查一次）。
#:
#: 记下「这个任务已经中止过」，登记时就知道要立刻取消。
_CANCELLED_TASKS: Set[str] = set()


def register(task_id: str, task: "asyncio.Task") -> None:
    """登记一个在飞的 LLM 调用。

    **已经在中止中的任务** —— 登记的同时就把这个 Task 取消掉。
    这是为了堵住「检查中止标记」与「登记调用」之间的窗口。

    **必须在同一个事件循环里调用** —— `asyncio.Task` 不跨循环使用。

    Args:
        task_id: 任务 id。
        task: 模型调用对应的 Task。

    Returns:
        无。
    """
    if not task_id:
        return
    bucket = _LLM_TASKS.setdefault(task_id, set())
    bucket.add(task)
    # ★ 这个任务已经中止过了 —— 新登记的调用立刻取消。
    if task_id in _CANCELLED_TASKS:
        task.cancel()


def mark_cancelled(task_id: str) -> None:
    """记下「这个任务已经中止过」。

    **之后登记到这个任务上的调用都会被立刻取消** ——
    堵住「检查中止标记」与「登记调用」之间的那个窗口。

    Args:
        task_id: 任务 id。

    Returns:
        无。
    """
    if task_id:
        _CANCELLED_TASKS.add(task_id)


def clear_cancelled(task_id: str) -> None:
    """清掉「这个任务已经中止过」。

    **恢复任务时必须调用** —— 不清的话，恢复后的新调用
    一登记就被取消，任务永远跑不动。

    Args:
        task_id: 任务 id。

    Returns:
        无。
    """
    _CANCELLED_TASKS.discard(task_id)


def is_cancelled(task_id: str) -> bool:
    """查这个任务是不是已经被中止过。

    **这是进程内的记号** —— 与 Redis 里的中止标记是两回事。
    Redis 的标记能跨进程、跨重启；这个记号只管当前进程，
    用来堵住「检查标记」与「登记调用」之间的那个窗口。

    Args:
        task_id: 任务 id。

    Returns:
        已被中止过返回 True。
    """
    return task_id in _CANCELLED_TASKS


def unregister(task_id: str, task: "asyncio.Task") -> None:
    """注销一个 LLM 调用。

    **调用结束（成功、失败、被取消）后都要注销** ——
    否则登记表里会攒下已完成的 Task，取消时会去 cancel 一个
    已结束的 Task（无害，但会让计数不准）。

    Args:
        task_id: 任务 id。
        task: 模型调用对应的 Task。

    Returns:
        无。
    """
    bucket = _LLM_TASKS.get(task_id)
    if bucket is None:
        return
    bucket.discard(task)
    if not bucket:
        _LLM_TASKS.pop(task_id, None)


def in_flight(task_id: str) -> int:
    """查这个任务当前有几 个在飞的模型调用。

    Args:
        task_id: 任务 id。

    Returns:
        在飞调用数；任务没有登记时返回 0。
    """
    return len(_LLM_TASKS.get(task_id, ()))


def cancel_all(task_id: str) -> int:
    """取消这个任务下所有在飞的模型调用。

    **`task.cancel()` 是协作式的** —— 它只是给 Task 发一个取消请求，
    Task 会在下一个 await 点抛出 `CancelledError`。
    正在等 HTTP 响应的 `await client.post(...)` 就是那个 await 点，
    所以响应一回来（或连接一断）就会中断。

    **同时记下「这个任务已中止」** —— 之后登记到这个任务上的
    调用会被立刻取消，堵住「检查标记」与「登记调用」之间的窗口。

    **注意：已经发出去并被服务端处理的请求，token 照样消耗** ——
    取消只能省下等待的时间，省不下已经花掉的算力。

    Args:
        task_id: 任务 id。

    Returns:
        被发出取消请求的 Task 数。
    """
    mark_cancelled(task_id)
    bucket = _LLM_TASKS.get(task_id)
    if not bucket:
        return 0
    count = 0
    for task in list(bucket):
        if task.done():
            continue
        task.cancel()
        count += 1
    return count


def clear(task_id: str) -> None:
    """清掉这个任务的全部登记。

    **任务删除时调用** —— 删了任务还留着登记，
    之后 `cancel_all` 会去取消一个已经不存在的任务的 Task。

    Args:
        task_id: 任务 id。

    Returns:
        无。
    """
    _LLM_TASKS.pop(task_id, None)
    _CANCELLED_TASKS.discard(task_id)


def clear_all() -> None:
    """清掉全部登记。

    **测试用** —— 每个用例都要干净的状态，
    否则上一个用例的登记会污染断言。

    Returns:
        无。
    """
    _LLM_TASKS.clear()
    _CANCELLED_TASKS.clear()
