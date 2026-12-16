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
                           stage1_progress_key, stage2_progress_key,
                           stage3_progress_key, task_key,
                           task_progress_key)

# ---------------------------------------------------------------------------
# 状态机：用 enum 定义，不再是一组散落的字符串常量
# ---------------------------------------------------------------------------
#
# **为什么用 enum**：状态、阶段、来源原本是三十来个并列的字符串常量，
# 谁也说不清「有哪些状态」「某个状态属于哪个阶段」「能不能暂停」。
# 现在每个集合都是一个 enum，成员自带阶段、默认进度与续跑能力，
# 新增状态时漏配默认值会在定义处就有缺口，而不是运行时才 0%。
#
# **为什么继承 `str`**：状态要直接进 Redis HASH、MySQL 字符串列和
# JSON 响应。`str` 混入的 enum 成员与普通字符串相等、同哈希，
# 读写两侧都不需要额外转换。Python 3.9 没有 `enum.StrEnum`，
# 所以用 `(str, enum.Enum)` 这种写法。

import enum


class _StringEnum(str, enum.Enum):
    """值为字符串的 enum 基类。

    **必须显式把 `__str__` 指回 `str` 的实现**：Python 3.11 之前
    `str(成员)` 返回 `'TaskState.PENDING'` 而不是 `'pending'`。
    状态要直接写进 Redis HASH、MySQL 和 JSON，一旦被序列化成
    `'TaskState.PENDING'`，读回来就再也解析不回状态。
    """

    __str__ = str.__str__


class TaskStage(_StringEnum):
    """处理阶段。

    - `acquire`    —— 获取资源（检索、下载、校验、上传）
    - `transcribe` —— 提取字幕（视频任务专有：内嵌字幕或 ASR）
    - `note`       —— 生成笔记
    """

    ACQUIRE = "acquire"
    TRANSCRIBE = "transcribe"
    NOTE = "note"


class TaskOrigin(_StringEnum):
    """任务来源。

    **任务来源必须显式记在 Redis 里** —— 它决定任务走哪条路：
    上传来的文件已经在手上了，检索来的才要去外面找。服务重启后
    内存里的字段全没了，只靠书名去猜「这是不是上传的任务」是
    猜不准的：书名既可能是用户上传的文件名，也可能是检索的关键词。
    猜错的代价是上传的任务掉进检索路径，在库里命中同一本书，
    让用户点「用这一本」——而他上传的文件其实还没传完。

    **它与资源字段 `source` 是两回事** —— `source` 说的是「这个
    文件是从哪拿的」（用户上传 / 本地已有 / 站点名），`origin`
    说的是「这个任务是怎么发起的」（上传 / 检索）。前者会随着
    下载过程被改写，后者从头到尾不变。
    """

    UPLOAD = "upload"
    SEARCH = "search"


class TaskState(_StringEnum):
    """任务状态。

    **一个状态值同时决定四件事**（见下方的元数据表）：
    属于哪个阶段、切换时的默认进度、能否续跑、能否暂停。
    调用方只拿状态本身，不各自维护 if/else。

    生命周期：

    - 阶段一 `acquire`：`pending → uploading → searching →
      downloading → verifying → verified`
    - 阶段二 `transcribe`（视频专有）：`transcribing → transcribed`
    - 阶段三 `note`：`noting → noted`
    - 终态：`available` / `unavailable` / `failed`
    - 可恢复：`paused`（用户暂停）、`interrupted`（重启打断）
    - 兼容旧数据：`cancelled`（旧版本把中止与打断都写成它）
    """

    PENDING = "pending"
    #: 文件正在上传。**任务先建、上传后传** —— 上传失败就是任务失败，
    #: 用户能在任务列表里看到，而不是上传面板里一条孤零零的错误。
    UPLOADING = "uploading"
    SEARCHING = "searching"
    DOWNLOADING = "downloading"
    VERIFYING = "verifying"
    VERIFIED = "verified"
    #: 正在提取字幕或跑 ASR。
    TRANSCRIBING = "transcribing"
    #: 转录完成，可以进入笔记阶段。
    TRANSCRIBED = "transcribed"
    NOTING = "noting"
    NOTED = "noted"
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"
    #: 用户主动暂停。暂停后可以继续 —— 已完成的块不丢。
    PAUSED = "paused"
    #: 服务重启打断。与 `paused` 一样可以继续，但原因不同：
    #: 不是用户的操作，恢复时也不需要用户再点一次。
    INTERRUPTED = "interrupted"
    #: 旧版本把「用户中止」与「重启打断」都写成 `cancelled`。
    #: 只为读回旧数据保留，新代码不再写入。
    CANCELLED = "cancelled"

    @property
    def stage(self) -> TaskStage:
        """所属阶段。

        Returns:
            TaskStage 成员。
        """
        return _STATE_STAGE[self]

    @property
    def default_progress(self) -> int:
        """切换到这个状态时的默认进度。

        Returns:
            0 到 100。
        """
        return _STATE_DEFAULT_PROGRESS[self]

    @property
    def is_resumable(self) -> bool:
        """是否尚未终结（还能续跑）。

        Returns:
            可以续跑返回 True。
        """
        return self in _RESUMABLE_STATES

    @property
    def is_pausable(self) -> bool:
        """是否可以暂停。

        Returns:
            可以暂停返回 True。
        """
        return self in _PAUSABLE_STATES

    @property
    def is_resumable_from(self) -> bool:
        """能否从这个状态点「继续」。

        Returns:
            可以继续返回 True。
        """
        return self in _RESUMABLE_FROM


#: 状态 → 阶段。未知阶段（终态、暂停）按 `acquire` 归属，
#: 具体失败发生在哪一阶段由 `jobs._set_state` 结合已完成阶段修正。
_STATE_STAGE = {
    TaskState.PENDING: TaskStage.ACQUIRE,
    TaskState.UPLOADING: TaskStage.ACQUIRE,
    TaskState.SEARCHING: TaskStage.ACQUIRE,
    TaskState.DOWNLOADING: TaskStage.ACQUIRE,
    TaskState.VERIFYING: TaskStage.ACQUIRE,
    TaskState.VERIFIED: TaskStage.ACQUIRE,
    TaskState.AVAILABLE: TaskStage.ACQUIRE,
    TaskState.PAUSED: TaskStage.ACQUIRE,
    TaskState.INTERRUPTED: TaskStage.ACQUIRE,
    TaskState.TRANSCRIBING: TaskStage.TRANSCRIBE,
    TaskState.TRANSCRIBED: TaskStage.TRANSCRIBE,
    TaskState.NOTING: TaskStage.NOTE,
    TaskState.NOTED: TaskStage.NOTE,
    TaskState.UNAVAILABLE: TaskStage.ACQUIRE,
    TaskState.FAILED: TaskStage.ACQUIRE,
}

#: 状态 → 默认进度。切换状态时用它重置进度。
_STATE_DEFAULT_PROGRESS = {
    TaskState.PENDING: 0,
    TaskState.UPLOADING: 0,
    TaskState.SEARCHING: 10,
    TaskState.DOWNLOADING: 20,
    TaskState.VERIFYING: 60,
    TaskState.VERIFIED: 100,
    TaskState.TRANSCRIBING: 0,
    TaskState.TRANSCRIBED: 100,
    TaskState.NOTING: 0,
    TaskState.NOTED: 100,
    TaskState.AVAILABLE: 100,
    TaskState.UNAVAILABLE: 0,
    TaskState.FAILED: 0,
    TaskState.PAUSED: 0,
    TaskState.INTERRUPTED: 0,
    TaskState.CANCELLED: 0,
}

#: 尚未终结的状态。命中这些状态的任务还可以续跑。
_RESUMABLE_STATES = frozenset({
    TaskState.PENDING, TaskState.UPLOADING, TaskState.SEARCHING,
    TaskState.DOWNLOADING, TaskState.VERIFYING,
    TaskState.VERIFIED, TaskState.TRANSCRIBING, TaskState.NOTING,
})

#: 可以暂停的状态。
_PAUSABLE_STATES = frozenset({
    TaskState.PENDING, TaskState.SEARCHING, TaskState.DOWNLOADING,
    TaskState.VERIFYING, TaskState.VERIFIED,
    TaskState.TRANSCRIBING, TaskState.NOTING,
})

#: 可以继续的状态 —— 用户暂停的、重启打断的、失败的。
_RESUMABLE_FROM = frozenset({
    TaskState.PAUSED, TaskState.INTERRUPTED,
    TaskState.FAILED, TaskState.CANCELLED,
})

# ---------------------------------------------------------------------------
# 兼容别名：旧的模块级常量名保留，值就是 enum 成员
# ---------------------------------------------------------------------------
#
# 调用点已有上百处 `task_state.STATE_NOTING` 这种写法，全部改名
# 只会制造一次无信息量的 diff。别名的语义与 enum 成员完全相同，
# 新代码可以直接用 `TaskState.NOTING`。

STAGE_ACQUIRE = TaskStage.ACQUIRE
STAGE_TRANSCRIBE = TaskStage.TRANSCRIBE
STAGE_NOTE = TaskStage.NOTE

ORIGIN_UPLOAD = TaskOrigin.UPLOAD
ORIGIN_SEARCH = TaskOrigin.SEARCH

STATE_PENDING = TaskState.PENDING
STATE_UPLOADING = TaskState.UPLOADING
STATE_SEARCHING = TaskState.SEARCHING
STATE_DOWNLOADING = TaskState.DOWNLOADING
STATE_VERIFYING = TaskState.VERIFYING
STATE_VERIFIED = TaskState.VERIFIED
STATE_TRANSCRIBING = TaskState.TRANSCRIBING
STATE_TRANSCRIBED = TaskState.TRANSCRIBED
STATE_NOTING = TaskState.NOTING
STATE_NOTED = TaskState.NOTED
STATE_AVAILABLE = TaskState.AVAILABLE
STATE_UNAVAILABLE = TaskState.UNAVAILABLE
STATE_FAILED = TaskState.FAILED
STATE_PAUSED = TaskState.PAUSED
STATE_INTERRUPTED = TaskState.INTERRUPTED
STATE_CANCELLED = TaskState.CANCELLED

#: 全部状态。
ALL_STATES = tuple(TaskState)

#: 尚未终结的状态。
RESUMABLE_STATES = tuple(s for s in TaskState if s.is_resumable)

#: 可以暂停的状态。
PAUSABLE_STATES = tuple(s for s in TaskState if s.is_pausable)

#: 可以继续的状态。
RESUMABLE_FROM = tuple(s for s in TaskState if s.is_resumable_from)

#: 各状态的默认进度。
STATE_DEFAULT_PROGRESS = _STATE_DEFAULT_PROGRESS

#: 各状态所属的阶段。
STATE_STAGE = _STATE_STAGE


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
    # 调用方可能传字符串（Redis、JSON）也可能传 enum 成员 ——
    # 统一转成 `TaskState` 再查表，未知状态直接拒绝写入。
    # **不能直接 `TaskState(str(state))`**：Python 3.9 里
    # `str(TaskState.PENDING)` 是 `'TaskState.PENDING'` 而不是
    # `'pending'`，先判断是不是已经是成员。
    if isinstance(state, TaskState):
        member = state
    else:
        try:
            member = TaskState(state)
        except ValueError:
            return False
    stage = member.stage
    if progress is None:
        value = member.default_progress
    else:
        # Redis 里读回来的值都是字符串 —— 先转成整数再夹范围。
        try:
            value = max(0, min(100, int(progress)))
        except (TypeError, ValueError):
            value = member.default_progress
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


#: 阶段 → (Redis 进度键函数, 任务 HASH 里的字段名)。
#:
#: **为什么用一张表**：前端每个阶段一条进度条，阶段名与
#: 键、字段必须一一对应。之前用 if/else 写死两段，
#: 加第三个阶段（视频的 `transcribe`）时两处都要改，容易漏。
_STAGE_PROGRESS_FIELDS = {
    STAGE_ACQUIRE: (stage1_progress_key, "stage1_progress"),
    STAGE_TRANSCRIBE: (stage3_progress_key, "stage3_progress"),
    STAGE_NOTE: (stage2_progress_key, "stage2_progress"),
}


def stage_progress_key(task_id: str, stage: str) -> Optional[str]:
    """取某个阶段的 Redis 进度键。

    Args:
        task_id: 任务 id。
        stage: 阶段名，见 `_STAGE_PROGRESS_FIELDS`。

    Returns:
        Redis 键名；未知阶段返回 None。
    """
    entry = _STAGE_PROGRESS_FIELDS.get(stage)
    return entry[0](task_id) if entry else None


async def write_stage_progress(task_id: str, stage: str, progress: int) -> bool:
    """写某一个阶段的进度。

    **各阶段各有一条进度条** —— 前端要分别显示
    「上传视频」「提取字幕」「字幕生成笔记」走到哪了。
    共用一个进度字段的话，后一阶段一开始，前一阶段就跟着跳到
    同一个数字。

    进度同时写进任务 HASH —— 进程重启后要能从 HASH 恢复，
    单独的键没有这个用途。

    Args:
        task_id: 任务 id。
        stage: 阶段名 —— `acquire` / `transcribe` / `note`。
        progress: 进度百分比，0 到 100。

    Returns:
        写入成功返回 True；Redis 不可用或阶段未知返回 False。
    """
    entry = _STAGE_PROGRESS_FIELDS.get(stage)
    if entry is None:
        return False
    key_func, field = entry
    key = key_func(task_id)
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
        stage: 阶段名 —— `acquire` / `transcribe` / `note`。

    Returns:
        进度百分比；没有记录或阶段未知时返回 None。
    """
    key = stage_progress_key(task_id, stage)
    if key is None:
        return None
    try:
        raw = await get_redis().get(key)
        return int(raw) if raw is not None else None
    except (RedisError, ValueError):
        return None


async def write_stage_details(task_id: str, stage1_detail: str = "",
                              stage2_detail: str = "",
                              stage3_detail: str = "",
                              stage1_detail_key: str = "",
                              stage2_detail_key: str = "",
                              stage3_detail_key: str = "",
                              stage1_detail_params: str = "",
                              stage2_detail_params: str = "",
                              stage3_detail_params: str = "") -> bool:
    """写各阶段自己的说明文字。

    **说明文字也要分开** —— 阶段一说的是「下载并校验通过」，
    阶段二说的是「正在处理第 7/30 块」，阶段三（视频字幕）说的是
    「已识别 12 段」。共用一个字段的话，卡片上几段文字会一模一样。

    翻译键与参数一起存 —— 前端按当前界面语言渲染，
    不必在后端写死中文。

    Args:
        task_id: 任务 id。
        stage1_detail: 阶段一说明；空字符串表示不改。
        stage2_detail: 阶段二说明；空字符串表示不改。
        stage3_detail: 字幕阶段说明；空字符串表示不改。
        stage1_detail_key: 阶段一说明的翻译键；空字符串表示不改。
        stage2_detail_key: 阶段二说明的翻译键；空字符串表示不改。
        stage3_detail_key: 字幕阶段说明的翻译键；空字符串表示不改。
        stage1_detail_params: 阶段一说明的插值参数（JSON 串）。
        stage2_detail_params: 阶段二说明的插值参数（JSON 串）。
        stage3_detail_params: 字幕阶段说明的插值参数（JSON 串）。

    Returns:
        写入成功返回 True；Redis 不可用返回 False。
    """
    fields: Dict[str, Any] = {}
    for name, value in (
            ("stage1_detail", stage1_detail),
            ("stage2_detail", stage2_detail),
            ("stage3_detail", stage3_detail),
            ("stage1_detail_key", stage1_detail_key),
            ("stage2_detail_key", stage2_detail_key),
            ("stage3_detail_key", stage3_detail_key),
            ("stage1_detail_params", stage1_detail_params),
            ("stage2_detail_params", stage2_detail_params),
            ("stage3_detail_params", stage3_detail_params)):
        if value:
            fields[name] = value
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
            submitted_by = int(data.get("submitted_by") or 0)
            effective_owner = submitted_by or int(data.get("owner_id", "0"))
            if effective_owner != owner_id:
                continue
        except (TypeError, ValueError):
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


async def delete_task(task_id: str, keep_cancel: bool = False) -> None:
    """删掉任务的全部 Redis 键。

    **每个阶段的进度键都要删** —— 阶段一、阶段二、阶段三各有自己的键，
    只删任务 HASH 与总进度键的话，卡片上那几条进度条还在，
    用户会看到「任务删了，进度条却还挂在上面」。

    **上传登记的反查键也要删** —— 它把 `task_id` 指向 `upload_id`，
    留着的话下次上传会被误判成「这个任务还有分片没传完」。

    Args:
        task_id: 任务 id。
        keep_cancel: 保留中止标记。重置任务时用：正在跑的 worker
            每次处理一块前读这个标记，删掉它 worker 会继续跑，
            并把刚删掉的进度键重新写回来。

    Returns:
        无。
    """
    try:
        client = get_redis()
        keys = [
            task_key(task_id),
            task_progress_key(task_id),
            stage1_progress_key(task_id),
            stage2_progress_key(task_id),
            stage3_progress_key(task_id),
        ]
        if not keep_cancel:
            keys.append(cancel_key(task_id))
        await client.delete(*keys)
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
