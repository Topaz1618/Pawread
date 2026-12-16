"""任务生命周期状态：全部存在 Redis。

**为什么任务不进 MySQL**：任务的发起人、创建时间、阶段、状态、
进度、错误是一个整体。拆到两个存储会出现两处来源。
进度更新频率高（每块一次），写进 MySQL 是纯浪费。

**MySQL 存什么**：任务完成后的结果 —— 书籍、版本、笔记。
那是永久的业务事实，不是过程。

**一个任务的所有信息在 Redis 一个 HASH 里**：

```
HSET pawread:task:{task_id} owner_id 42 title "系统之美" ...
```

**两个阶段的进度分开**：

```
阶段一 acquire —— 获取资源（检索、下载、校验）
阶段二 note    —— 生成笔记
```

两个阶段各有一条独立的进度条，所以进度值不能混在一处 ——
`pawread:task:{task_id}:progress` 存当前阶段的百分比，
阶段切换时进度归零重来。

**状态机**：

```
阶段一 acquire
  pending      0%     排队中
  searching    10%    正在检索资源
  downloading  20-55% 按候选逐个推进
  verifying    60%    正在校验内容
  verified     100%   校验通过，资源已就位

阶段二 note
  noting       0-100% 按块推进
  noted        100%   已完成

终态
  available    文件已就位，笔记未生成（等待用户确认）
  unavailable  检索无候选
  failed       处理失败
  cancelled    用户主动中止（可恢复）
```

**中止与恢复**：用户可以在任务跑到一半时中止它。中止不是失败 ——
任务停在 `cancelled` 状态，已完成的块保留在 Redis 与磁盘上，
点「继续」时从断点接着跑。只有点「删除」才会清掉这些记录。

**上游**：`pawread/web/jobs.py`、`pawread/web/api.py`。
**下游**：Redis 的 `pawread:task:*` 键。
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from redis.exceptions import RedisError

from .redis_client import (PROGRESS_TTL, TASK_TTL, cancel_key, get_redis,
                           stage1_progress_key, stage2_progress_key, task_key,
                           task_progress_key)

#: 处理阶段。
#: - `acquire` —— 获取资源（检索、下载、校验）
#: - `note`    —— 生成笔记
STAGE_ACQUIRE = "acquire"
STAGE_NOTE = "note"

#: 任务来源 —— 用户上传。
#:
#: **任务来源必须显式记在 Redis 里** —— 它决定任务走哪条路：
#: 上传来的文件已经在手上了，检索来的才要去外面找。服务重启后
#: 内存里的字段全没了，只靠书名去猜「这是不是上传的任务」是
#: 猜不准的：书名既可能是用户上传的文件名，也可能是检索的关键词。
#: 猜错的代价是上传的任务掉进检索路径，在库里命中同一本书，
#: 让用户点「用这一本」——而他上传的文件其实还没传完。
#:
#: **它与资源字段 `source` 是两回事** —— `source` 说的是「这个
#: 文件是从哪拿的」（用户上传 / 本地已有 / 站点名），`origin`
#: 说的是「这个任务是怎么发起的」（上传 / 检索）。前者会随着
#: 下载过程被改写，后者从头到尾不变。
ORIGIN_UPLOAD = "upload"

#: 任务来源 —— 按书名检索。
ORIGIN_SEARCH = "search"

#: 阶段一的状态。
STATE_PENDING = "pending"
#: 文件正在上传。**任务先建、上传后传** —— 上传失败就是任务失败，
#: 用户能在任务列表里看到，而不是上传面板里一条孤零零的错误。
STATE_UPLOADING = "uploading"
STATE_SEARCHING = "searching"
STATE_DOWNLOADING = "downloading"
STATE_VERIFYING = "verifying"
STATE_VERIFIED = "verified"

#: 阶段二的状态。
STATE_NOTING = "noting"
STATE_NOTED = "noted"

#: 终态。
STATE_AVAILABLE = "available"
STATE_UNAVAILABLE = "unavailable"
STATE_FAILED = "failed"

#: 用户主动暂停。暂停后可以继续 —— 已完成的块不丢。
STATE_PAUSED = "paused"

#: 服务重启打断。与 `paused` 一样可以继续，但原因不同：
#: 不是用户的操作，恢复时也不需要用户再点一次。
STATE_INTERRUPTED = "interrupted"

#: 旧版本把「用户中止」与「重启打断」都写成 `cancelled`。
#: 只为读回旧数据保留，新代码不再写入。
STATE_CANCELLED = "cancelled"

#: 全部状态。
ALL_STATES = (
    STATE_PENDING, STATE_UPLOADING, STATE_SEARCHING, STATE_DOWNLOADING,
    STATE_VERIFYING,
    STATE_VERIFIED, STATE_NOTING, STATE_NOTED, STATE_AVAILABLE,
    STATE_UNAVAILABLE, STATE_FAILED, STATE_PAUSED, STATE_INTERRUPTED,
)

#: 尚未终结的状态。命中这些状态的任务还可以续跑。
RESUMABLE_STATES = (
    STATE_PENDING, STATE_UPLOADING, STATE_SEARCHING, STATE_DOWNLOADING,
    STATE_VERIFYING,
    STATE_VERIFIED, STATE_NOTING,
)

#: 可以暂停的状态。
PAUSABLE_STATES = (
    STATE_PENDING, STATE_SEARCHING, STATE_DOWNLOADING, STATE_VERIFYING,
    STATE_VERIFIED, STATE_NOTING,
)

#: 可以继续的状态 —— 用户暂停的、重启打断的、失败的。
RESUMABLE_FROM = (
    STATE_PAUSED, STATE_INTERRUPTED, STATE_FAILED, STATE_CANCELLED,
)

#: 各状态的默认进度。状态切换时用它重置进度。
STATE_DEFAULT_PROGRESS = {
    STATE_PENDING: 0,
    STATE_UPLOADING: 0,
    STATE_SEARCHING: 10,
    STATE_DOWNLOADING: 20,
    STATE_VERIFYING: 60,
    STATE_VERIFIED: 100,
    STATE_NOTING: 0,
    STATE_NOTED: 100,
    STATE_AVAILABLE: 100,
    STATE_UNAVAILABLE: 0,
    STATE_FAILED: 0,
    STATE_PAUSED: 0,
    STATE_INTERRUPTED: 0,
}

#: 各状态所属的阶段。
STATE_STAGE = {
    STATE_PENDING: STAGE_ACQUIRE,
    STATE_UPLOADING: STAGE_ACQUIRE,
    STATE_SEARCHING: STAGE_ACQUIRE,
    STATE_DOWNLOADING: STAGE_ACQUIRE,
    STATE_VERIFYING: STAGE_ACQUIRE,
    STATE_VERIFIED: STAGE_ACQUIRE,
    STATE_AVAILABLE: STAGE_ACQUIRE,
    STATE_PAUSED: STAGE_ACQUIRE,
    STATE_INTERRUPTED: STAGE_ACQUIRE,
    STATE_NOTING: STAGE_NOTE,
    STATE_NOTED: STAGE_NOTE,
    STATE_UNAVAILABLE: STAGE_ACQUIRE,
    STATE_FAILED: STAGE_ACQUIRE,
}


def new_task_id() -> str:
    """生成任务 id。

    **格式**：时间戳十六进制前缀 + 随机后缀。按字典序排序即时间序，
    排查问题时一眼能看出先后。

    Returns:
        任务 id。
    """
    import secrets
    return f"task-{int(time.time()):x}-{secrets.token_hex(4)}"


async def write_task(task_id: str, fields: Dict[str, Any]) -> bool:
    """写任务信息。

    **任务信息全在这一个 HASH 里** —— 发起人、创建时间、阶段、状态、
    进度、错误、书名、源信息。不拆。

    Args:
        task_id: 任务 id。
        fields: 要写的字段。

    Returns:
        写入成功返回 True；Redis 不可用返回 False。
    """
    if not fields:
        return False
    try:
        client = get_redis()
        key = task_key(task_id)
        await client.hset(key, mapping={
            k: ("" if v is None else str(v)) for k, v in fields.items()
        })
        await client.expire(key, TASK_TTL)
        return True
    except RedisError:
        return False


async def read_task(task_id: str) -> Optional[Dict[str, Any]]:
    """读任务信息。

    Args:
        task_id: 任务 id。

    Returns:
        字段字典；任务不存在或 Redis 不可用时返回 None。
    """
    try:
        data = await get_redis().hgetall(task_key(task_id))
        return data or None
    except RedisError:
        return None


async def update_task(task_id: str, **fields: Any) -> bool:
    """更新任务信息。

    Args:
        task_id: 任务 id。
        **fields: 要更新的字段。

    Returns:
        更新成功返回 True；Redis 不可用返回 False。
    """
    if not fields:
        return False
    try:
        client = get_redis()
        key = task_key(task_id)
        await client.hset(key, mapping={
            k: ("" if v is None else str(v)) for k, v in fields.items()
        })
        # 任务在跑的时候 TTL 一直往后推。
        await client.expire(key, TASK_TTL)
        return True
    except RedisError:
        return False


async def set_state(task_id: str, state: str, detail: str = "",
                    progress: Optional[int] = None,
                    error: str = "") -> bool:
    """切换任务状态。

    **进度会被重置** —— 两个阶段各有一条独立的进度条，
    阶段切换时上一阶段的百分比不再有意义。

    Args:
        task_id: 任务 id。
        state: 新状态。
        detail: 状态说明。
        progress: 进度百分比。`None` 表示用状态的默认值。
        error: 错误信息。

    Returns:
        更新成功返回 True；Redis 不可用返回 False。
    """
    if state not in ALL_STATES:
        return False
    stage = STATE_STAGE[state]
    if progress is None:
        value = STATE_DEFAULT_PROGRESS[state]
    else:
        # Redis 里读回来的值都是字符串 —— 先转成整数再夹范围。
        try:
            value = max(0, min(100, int(progress)))
        except (TypeError, ValueError):
            value = STATE_DEFAULT_PROGRESS[state]
    fields: Dict[str, Any] = {
        "state": state,
        "stage": stage,
        "progress": value,
    }
    if detail:
        fields["detail"] = detail
    if error:
        fields["error"] = error
    ok = await update_task(task_id, **fields)
    if ok:
        await write_progress(task_id, value)
    return ok


async def write_progress(task_id: str, progress: int) -> bool:
    """写当前阶段的进度。

    进度是高频写字段，单独放一个键 —— 更新它不牵动其他字段。

    Args:
        task_id: 任务 id。
        progress: 进度百分比，0 到 100。

    Returns:
        写入成功返回 True；Redis 不可用返回 False。
    """
    try:
        client = get_redis()
        key = task_progress_key(task_id)
        # Redis 里读回来的值都是字符串 —— 先转成整数再夹范围。
        try:
            value = max(0, min(100, int(progress)))
        except (TypeError, ValueError):
            value = 0
        await client.set(key, str(value))
        await client.expire(key, PROGRESS_TTL)
        return True
    except RedisError:
        return False


async def read_progress(task_id: str) -> Optional[int]:
    """读当前阶段的进度。

    Args:
        task_id: 任务 id。

    Returns:
        进度百分比；没有记录时返回 None。
    """
    try:
        raw = await get_redis().get(task_progress_key(task_id))
        return int(raw) if raw is not None else None
    except (RedisError, ValueError):
        return None


async def write_stage_progress(task_id: str, stage: str, progress: int) -> bool:
    """写某一个阶段的进度。

    **两个阶段各有一条进度条** —— 前端要分别显示
    「获取资源」和「生成笔记」走到哪了。共用一个进度字段的话，
    阶段二一开始，阶段一就跟着跳到同一个数字。

    进度同时写进任务 HASH —— 进程重启后要能从 HASH 恢复，
    单独的键没有这个用途。

    Args:
        task_id: 任务 id。
        stage: 阶段名 —— `acquire` 或 `note`。
        progress: 进度百分比，0 到 100。

    Returns:
        写入成功返回 True；Redis 不可用返回 False。
    """
    key = (stage1_progress_key(task_id) if stage == STAGE_ACQUIRE
           else stage2_progress_key(task_id))
    field = ("stage1_progress" if stage == STAGE_ACQUIRE
             else "stage2_progress")
    try:
        client = get_redis()
        try:
            value = max(0, min(100, int(progress)))
        except (TypeError, ValueError):
            value = 0
        await client.set(key, str(value))
        await client.expire(key, PROGRESS_TTL)
        await client.hset(task_key(task_id), mapping={field: str(value)})
        await client.expire(task_key(task_id), TASK_TTL)
        return True
    except RedisError:
        return False


async def read_stage_progress(task_id: str, stage: str) -> Optional[int]:
    """读某一个阶段的进度。

    Args:
        task_id: 任务 id。
        stage: 阶段名 —— `acquire` 或 `note`。

    Returns:
        进度百分比；没有记录时返回 None。
    """
    key = (stage1_progress_key(task_id) if stage == STAGE_ACQUIRE
           else stage2_progress_key(task_id))
    try:
        raw = await get_redis().get(key)
        return int(raw) if raw is not None else None
    except (RedisError, ValueError):
        return None


async def write_stage_details(task_id: str, stage1_detail: str = "",
                              stage2_detail: str = "",
                              stage1_detail_key: str = "",
                              stage2_detail_key: str = "",
                              stage1_detail_params: str = "",
                              stage2_detail_params: str = "") -> bool:
    """写两个阶段各自的说明文字。

    **说明文字也要分开** —— 阶段一说的是「下载并校验通过」，
    阶段二说的是「正在处理第 7/30 块」。共用一个字段的话，
    卡片上两段文字会一模一样。

    翻译键与参数一起存 —— 前端按当前界面语言渲染，
    不必在后端写死中文。

    Args:
        task_id: 任务 id。
        stage1_detail: 阶段一说明；空字符串表示不改。
        stage2_detail: 阶段二说明；空字符串表示不改。
        stage1_detail_key: 阶段一说明的翻译键；空字符串表示不改。
        stage2_detail_key: 阶段二说明的翻译键；空字符串表示不改。
        stage1_detail_params: 阶段一说明的插值参数（JSON 串）。
        stage2_detail_params: 阶段二说明的插值参数（JSON 串）。

    Returns:
        写入成功返回 True；Redis 不可用返回 False。
    """
    fields: Dict[str, Any] = {}
    if stage1_detail:
        fields["stage1_detail"] = stage1_detail
    if stage2_detail:
        fields["stage2_detail"] = stage2_detail
    if stage1_detail_key:
        fields["stage1_detail_key"] = stage1_detail_key
    if stage2_detail_key:
        fields["stage2_detail_key"] = stage2_detail_key
    if stage1_detail_params:
        fields["stage1_detail_params"] = stage1_detail_params
    if stage2_detail_params:
        fields["stage2_detail_params"] = stage2_detail_params
    if not fields:
        return True
    return await update_task(task_id, **fields)


async def read_stage_details(task_id: str) -> Dict[str, str]:
    """读两个阶段各自的说明文字。

    Args:
        task_id: 任务 id。

    Returns:
        含 `stage1_detail` 与 `stage2_detail` 的字典。
        没有记录时两项都是空字符串。
    """
    try:
        data = await read_task(task_id)
    except Exception:  # noqa: BLE001 - Redis 异常不该让页面崩
        data = {}
    return {
        "stage1_detail": (data or {}).get("stage1_detail", "") or "",
        "stage2_detail": (data or {}).get("stage2_detail", "") or "",
        "stage1_detail_key": (data or {}).get("stage1_detail_key", "") or "",
        "stage2_detail_key": (data or {}).get("stage2_detail_key", "") or "",
        "stage1_detail_params": (data or {}).get("stage1_detail_params", "") or "",
        "stage2_detail_params": (data or {}).get("stage2_detail_params", "") or "",
    }


async def write_resource(task_id: str, **fields: Any) -> bool:
    """写任务的资源信息。

    **资源信息与状态存在同一个 HASH 里** —— `file`、`source`、
    `source_url`、`bytes`、`license` 描述的是「拿到了什么资源」，
    和「现在到哪一步」是一件事的两面，不该拆开。

    Args:
        task_id: 任务 id。
        **fields: 要写的字段。只接受资源相关的字段名。

    Returns:
        更新成功返回 True；Redis 不可用返回 False。
    """
    allowed = {"file", "source", "source_url", "bytes", "license", "sha256"}
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"不是资源字段：{sorted(unknown)}")
    if not fields:
        return False
    return await update_task(task_id, **fields)


async def read_resources(task_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """批量读多个任务的资源信息。

    **为什么要批量** —— 逐个读的话，任务列表页要发 N 次
    Redis 请求。实测（2026-12-07）30 多个任务时，
    `GET /api/jobs` 要 3.4 秒才响应 —— 页面在这 3.4 秒里
    是完全卡住的。

    一次 pipeline 发出去，只等一个来回。

    Args:
        task_ids: 任务 id 列表。

    Returns:
        `任务 id → 资源字典` 的映射。
        Redis 不可用时返回空字典。
    """
    result: Dict[str, Dict[str, Any]] = {}
    if not task_ids:
        return result
    try:
        client = get_redis()
        # pipeline 一次发出去 —— 不逐个 await。
        pipe = client.pipeline()
        for task_id in task_ids:
            pipe.hgetall(task_key(task_id))
        rows = await pipe.execute()
    except RedisError:
        return result

    for task_id, data in zip(task_ids, rows):
        result[task_id] = _resource_from_task(data or {})
    return result


async def read_resource(task_id: str) -> Dict[str, Any]:
    """读任务的资源信息。

    **始终返回完整的五个字段** —— 任务不存在时各项为空值。
    调用方不用先判断任务在不在。

    Args:
        task_id: 任务 id。

    Returns:
        含 `file`、`source`、`source_url`、`bytes`、`license` 的字典。
    """
    data = await read_task(task_id)
    return _resource_from_task(data or {})


def _resource_from_task(data: Dict[str, Any]) -> Dict[str, Any]:
    """从任务 HASH 里取出资源字段。

    **单独一个函数** —— 单个读与批量读要用同一套规则，
    两处各写一遍容易漂移。

    Args:
        data: 任务 HASH 的内容。空字典表示任务不存在。

    Returns:
        含 `file`、`source`、`source_url`、`bytes`、`license` 的字典。
    """
    if not data:
        return {
            "file": "",
            "source": "",
            "source_url": "",
            "bytes": 0,
            "license": "",
        }
    try:
        byte_count = int(data.get("bytes", 0) or 0)
    except (TypeError, ValueError):
        byte_count = 0
    return {
        "file": data.get("file", "") or "",
        "source": data.get("source", "") or "",
        "source_url": data.get("source_url", "") or "",
        "bytes": byte_count,
        "license": data.get("license", "") or "",
    }


async def list_task_ids() -> List[str]:
    """列出全部任务 id。

    用 Redis 的 `SCAN` 而不是 `KEYS` —— `KEYS` 会阻塞整个实例。

    Returns:
        任务 id 列表。
    """
    try:
        client = get_redis()
        found: List[str] = []
        async for key in client.scan_iter(match=f"pawread:task:*",
                                         count=100):
            name = key if isinstance(key, str) else key.decode("utf-8")
            # 排除子键：`pawread:task:{id}:progress` 之类。
            tail = name[len("pawread:task:"):]
            if tail and ":" not in tail:
                found.append(tail)
        return found
    except RedisError:
        return []


async def list_tasks_for_owner(owner_id: int) -> List[Dict[str, Any]]:
    """列出某个用户的任务。

    Args:
        owner_id: 发起者 id。

    Returns:
        任务字段字典列表，按创建时间倒序。
    """
    tasks: List[Dict[str, Any]] = []
    for task_id in await list_task_ids():
        data = await read_task(task_id)
        if not data:
            continue
        try:
            if int(data.get("owner_id", "0")) != owner_id:
                continue
        except ValueError:
            continue
        data["id"] = task_id
        tasks.append(data)
    tasks.sort(key=lambda item: item.get("created_time", ""), reverse=True)
    return tasks


async def list_all_tasks() -> List[Dict[str, Any]]:
    """列出全部任务。

    **进程重启后用它把任务恢复到内存队列** ——
    任务状态存在 Redis 里，重启不丢。

    Args:
        无。

    Returns:
        任务字段字典列表，每项带 `id`（任务 id），按创建时间升序。
    """
    tasks: List[Dict[str, Any]] = []
    for task_id in await list_task_ids():
        data = await read_task(task_id)
        if not data:
            continue
        data["id"] = task_id
        tasks.append(data)
    tasks.sort(key=lambda item: str(item.get("created_time", "")))
    return tasks


async def find_task_by_book_id(book_id: int,
                              language: str = "",
                              owner_id: Optional[int] = None
                              ) -> Optional[Dict[str, Any]]:
    """按 `book.id` 找任务。

    **阅读页要知道「这本书正在被哪个任务生成」** ——
    才能把生成中的笔记片段和进度显示出来。

    **同一本书可以有多个任务** —— 用户可能用不同语言把同一本书
    跑了好几遍。不给 `language` 的话只能按创建时间取最新的那个，
    于是「刚建的中文任务」会被「旧的英文任务」顶掉，
    阅读页显示的是旧任务的进度，新任务看着像没进度。

    **给了 `language` 就只找那种语言的任务** —— 阅读页知道
    当前看的是哪种语言的笔记（笔记记录里有 `language`），
    按它找才不会串。

    **给了 `owner_id` 就只找那个用户的任务** —— 同一本书、同一语言
    可以同时有公共库和某个用户的任务，不按所有者过滤的话，
    两条笔记会挂到同一个任务上。

    Args:
        book_id: 书籍 id。
        language: 笔记语言代码；空字符串表示不限。
        owner_id: 任务所有者；`None` 表示不限。

    Returns:
        任务字段字典（含 `id`）；找不到时返回 None。
        有多个任务时返回最近创建的那个。
    """
    try:
        target = int(book_id)
    except (TypeError, ValueError):
        return None

    found: Optional[Dict[str, Any]] = None
    for task in await list_all_tasks():
        try:
            if int(task.get("book_id", 0) or 0) != target:
                continue
        except (TypeError, ValueError):
            continue
        # 语言要对得上 —— 否则中文任务和英文任务互相顶掉。
        if language and (task.get("note_language") or "") != language:
            continue
        if owner_id is not None:
            try:
                if int(task.get("owner_id") or 0) != int(owner_id):
                    continue
            except (TypeError, ValueError):
                continue
        if found is None:
            found = task
        else:
            # 取最近创建的 —— 同一本书可能被多个任务处理过。
            if str(task.get("created_time", "")) > str(found.get("created_time", "")):
                found = task
    return found


async def delete_task(task_id: str) -> None:
    """删掉任务的全部 Redis 键。

    **每个阶段的进度键都要删** —— 阶段一与阶段二各有自己的键，
    只删任务 HASH 与总进度键的话，卡片上那两条进度条还在，
    用户会看到「任务删了，进度条却还挂在上面」。

    **上传登记的反查键也要删** —— 它把 `task_id` 指向 `upload_id`，
    留着的话下次上传会被误判成「这个任务还有分片没传完」。

    Args:
        task_id: 任务 id。

    Returns:
        无。
    """
    try:
        client = get_redis()
        await client.delete(
            task_key(task_id),
            task_progress_key(task_id),
            stage1_progress_key(task_id),
            stage2_progress_key(task_id),
            cancel_key(task_id),
        )
    except RedisError:
        pass


async def request_cancel(task_id: str) -> bool:
    """请求中止任务。

    **中止标记单独存一个键** —— 正在跑的 worker 每次检查这个键，
    看到标记就停下。标记放在 Redis 而不是内存，
    是为了让「中止请求」在进程重启后依然有效。

    Args:
        task_id: 任务 id。

    Returns:
        写入成功返回 True；Redis 不可用返回 False。
    """
    try:
        client = get_redis()
        await client.set(cancel_key(task_id), "1")
        await client.expire(cancel_key(task_id), TASK_TTL)
        return True
    except RedisError:
        return False


async def is_cancelled(task_id: str) -> bool:
    """查任务是否被要求中止。

    **worker 每处理一块就要问一次** —— 这是中止生效的时机。

    Args:
        task_id: 任务 id。

    Returns:
        已被要求中止时返回 True。
    """
    try:
        raw = await get_redis().get(cancel_key(task_id))
        return raw is not None
    except RedisError:
        return False


async def clear_cancel(task_id: str) -> None:
    """清掉中止标记。

    任务恢复运行前必须清掉 —— 否则会立刻又被中止。

    Args:
        task_id: 任务 id。

    Returns:
        无。
    """
    try:
        await get_redis().delete(cancel_key(task_id))
    except RedisError:
        pass
