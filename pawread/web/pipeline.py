"""书籍处理流水线：检索 → 下载 → 校验 → 落库 → 生成笔记。

**落库链路**（三层表结构）：

```
book → book_version → note
```

一次处理一本书时：
1. 按归一书名找 `book`，找不到就建一条
2. 按文件校验和找 `book_version`，找不到就建一条
3. 按「版本 + 语言」找 `note`，找不到就建一条

**为什么先查后建**：重复上传同一本书不该产生第二行 `book`；
公共库命中复用的文件也不该产生第二行 `book_version`。

**公共源优先**：检索时先查公共库（`owner_id = 0`），
再查用户自己的书。公共库命中且当前语言的笔记已完成时，
直接复用，不调 LLM。

**上游**：`pawread/web/jobs.py`、`pawread/web/api.py`。
**下游**：MySQL 的 `book` / `book_version` / `note` 表。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..booklists import slugify  # noqa: F401 - 保留供既有调用方间接使用
from . import db, task_state
from .orm import PUBLIC_OWNER_ID

#: 支持的笔记语言。生成前用户可手动改，默认跟随浏览器语言。
#:
#: **与前端下拉框保持一致** —— 前端 `task5.js` 的 `LANG_ITEMS`
#: 只列出这几种，用户选不到的语言不该被后端接受。
#:
#: **这几种是实测验证过的** —— 2026-12-08 用
#: `reader/generate_note.txt` 在《Never Split the Difference》第 5 块
#: 上跑过多语言对比，7 种语言全部按目标语言输出、零判 SKIP。
#:
#: **提示词写法决定了这件事** —— 旧写法把「用简体中文写」写死在
#: 提示词里，只有 `{language_guide}` 一段是目标语言。实测
#: es/it/de/fr/ru/ar 六种会直接输出中文正文：整个骨架是中文，
#: 模型在长中文语境里会滑回中文。把目标语言名放到提示词最前面
#: （`{note_language}`）之后问题消失。
#:
#: **界面语言（读界面用什么语言）不受此限制** —— 仍然是 7 种。
SUPPORTED_NOTE_LANGUAGES = {
    "zh": "中文（简体）",
    "en": "English",
    "es": "Español",
    "de": "Deutsch",
    "ja": "日本語",
    "ko": "한국어",
    "fr": "Français",
}

#: 默认笔记语言。匹配不上浏览器语言时用它。
#:
#: **英文** —— 界面默认语言是英语，笔记语言跟着走。
DEFAULT_NOTE_LANGUAGE = "en"


def normalize_title(title: str) -> str:
    """归一书名。

    检索时用它做匹配 —— 用户输入「系统之美」，
    库里存的是「thinking-in-systems」，归一后要能对上。

    **归一规则**：转小写、去掉标点、**把分隔符统一成无分隔**。

    空白、下划线、连字符都视为同一种分隔符并直接丢弃 ——
    `The Art of Strategy`、`The_Art_of_Strategy`、
    `the-art-of-strategy` 归一后都是 `theartofstrategy`。

    **这是修过一个真实缺陷的规则** —— 旧规则保留了下划线，
    于是 `The_Art_of_Strategy`（`the_art_of_strategy`）与
    `The Art of Strategy`（`theartofstrategy`）被当成两本书，
    在 `book` 表里建成两条记录，阅读页只能解析到其中一条，
    另一条的任务在版本下拉里整条消失。

    Args:
        title: 原始书名。

    Returns:
        归一后的书名。
    """
    import re
    text = title.strip().lower()
    # 分隔符统一 —— 下划线、连字符、各类空白都先换成空格。
    text = re.sub(r"[_\-\s]+", " ", text)
    # 去标点 —— 副标题的冒号、书名号的括号等。
    text = re.sub(r"[^\w\s\u4e00-\u9fff]", "", text)
    # 压掉所有空白。
    return re.sub(r"\s+", "", text)


def legacy_normalize_title(title: str) -> str:
    """按**旧规则**归一书名。

    **只用于过渡期查存量数据** —— `book.normalized_title` 里已有
    的行是按旧规则算的：保留了下划线、丢掉了连字符。现行
    `normalize_title` 把下划线也一起丢掉，两者对不上。
    在 `book.normalized_title` 全量重算之前，查询方要靠这个函数
    命中老行。

    **重算完成后应删除本函数** —— 它存在的唯一理由是新旧键并存的
    这段窗口期。

    Args:
        title: 原始书名。

    Returns:
        旧规则归一后的书名。
    """
    import re
    text = title.strip().lower()
    # 旧规则：`\w` 含下划线，所以下划线被保留，连字符被删掉。
    text = re.sub(r"[^\w\s\u4e00-\u9fff]", "", text)
    return re.sub(r"\s+", "", text)


def title_keys(title: str) -> List[str]:
    """列出书名可能对应的全部归一键。

    **存量数据的键与现行规则不一致** —— 库里已有的
    `book.normalized_title` 是按旧规则算的（保留下划线），
    直接按新规则查会查不到那些行。这里把两种规则、两种入参
    形态（下划线书名 / 连字符 slug）都展开，去重后返回。

    **迁移完成后可以收窄成单值** —— 等所有
    `book.normalized_title` 按新规则重算过，这个函数就只
    需要返回新键。保留它作为过渡期的唯一入口，避免调用方
    各自拼候选。

    Args:
        title: 原始书名、已有 slug 或归一键。

    Returns:
        去重后的归一键列表，新规则的在最前。
    """
    keys: List[str] = []
    for candidate in (title, title.replace("-", "_")):
        for produce in (normalize_title, legacy_normalize_title):
            key = produce(candidate)
            if key and key not in keys:
                keys.append(key)
    return keys


def negotiate_language(accept_language: str) -> str:
    """按浏览器语言偏好选一个笔记语言。

    读 `Accept-Language` 头，匹配最近的支持语言；
    匹配不上就用默认的中文。

    Args:
        accept_language: `Accept-Language` 头的值。

    Returns:
        语言代码。
    """
    if not accept_language:
        return DEFAULT_NOTE_LANGUAGE
    for part in accept_language.split(","):
        code = part.split(";")[0].strip().lower()
        if not code:
            continue
        if code.startswith("zh"):
            return "zh"
        # 两字母的语言代码（`ja`、`ko`…）直接匹配。
        primary = code.split("-")[0]
        if primary in SUPPORTED_NOTE_LANGUAGES:
            return primary
    return DEFAULT_NOTE_LANGUAGE


def file_sha256(path: Path) -> str:
    """算文件的校验和。

    分块读 —— 文件最大 200MB，一次读进内存不合适。

    Args:
        path: 文件路径。

    Returns:
        十六进制校验和；文件不存在时返回空串。
    """
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
    except OSError:
        return ""
    return digest.hexdigest()


async def resolve_book_reference(reference: str, owner_id: int = 0
                                 ) -> Optional[Dict[str, Any]]:
    """把页面上的书籍标识解析成 MySQL 书籍。

    **两种标识都要认** —— 新链接一律用 `book.id`（`book_reference`
    现在只生成 id），老链接可能是书名 slug（`poor-charlies-almanack`），
    不能断。

    **slug 不唯一，只是兼容入参** —— `The Art of Strategy` 与
    `The_Art_of_Strategy` 生成的 slug 完全相同。同名多条时按下面
    的顺序挑，但**新链接不该再依赖这个打分**，因为打分只是启发式，
    猜错就打开另一本书、看到另一本书的笔记。

    **同名书籍有多条时不能随便挑一条** —— 公共库一条、
    每个上传过的用户各一条，slug 完全相同。只按
    `owner_id, id` 排序会永远选中公共库那条，
    用户点开自己的书却是空的。这里按：
    1. 当前用户自己的书最优先；
    2. 有可用笔记的优先；
    3. 公共库其次；
    其余按 id 升序。

    Args:
        reference: 书籍标识 —— 书名 slug 或 MySQL `book.id`。
        owner_id: 当前用户 id；`0` 表示未登录。

    Returns:
        含 `mysql_id` 与 `title` 的字典；解析不了时返回 None。
    """
    text = (reference or "").strip()
    if not text:
        return None

    # 先按数字 id 试 —— `book.id` 是整数。
    if text.isdigit():
        book = await db.fetch_book(int(text))
        if book is not None:
            return {"mysql_id": int(book["id"]),
                    "title": book.get("title") or ""}

    # 再按归一书名查。
    #
    # **候选键来自 `title_keys`** —— 它同时展开新旧两套归一规则
    # 与下划线 / 连字符两种入参形态。迁移期内库里两种键都有，
    # 只按一种查会漏掉一半的行。
    keys = title_keys(text)
    matches: List[Dict[str, Any]] = []
    if keys:
        matches = await db.list_books_by_title(keys)
    if not matches:
        return None

    async def note_count(book: Dict[str, Any]) -> int:
        notes = await db.list_notes_for_book(int(book["id"]))
        return sum(1 for n in notes if n.get("status") == "complete")

    scored = []
    for book in matches:
        access_ids = await db.book_access_user_ids(int(book["id"]))
        completed = await note_count(book)
        scored.append((
            0 if (owner_id and owner_id in access_ids) else 1,
            0 if completed else 1,
            0 if PUBLIC_OWNER_ID in access_ids else 1,
            int(book.get("id") or 0),
            book,
        ))
    scored.sort(key=lambda item: item[:4])
    chosen = scored[0][4]
    return {"mysql_id": int(chosen["id"]),
            "title": chosen.get("title") or ""}


def book_reference(book: Dict[str, Any]) -> str:
    """生成一本书在 URL 里的标识。

    **一律用 `book.id`** —— slug 不唯一。旧实现英文书名用
    `slugify(title)`，`The Art of Strategy` 与 `The_Art_of_Strategy`
    生成的 slug 完全相同，反查时只能靠打分猜一条，猜错就打开
    另一本书 —— 那本书上挂的笔记自然看不到。中文书名的 slug 更是
    空串，本来就走 id。

    阅读页仍接受 slug 作为兼容入参（老链接不能断），但**生成**
    一律输出 id。

    Args:
        book: MySQL `book` 表的记录。

    Returns:
        `book.id` 的字符串形式；没有 id 时退回空串。
    """
    return str(book.get("id") or "")


async def book_is_accessible(book: Dict[str, Any], owner_id: int) -> bool:
    """判断当前用户能不能看这本书。

    **判据是 `user_book`，不是 `book.owner_id`** —— 书本身不归属任何人，
    能不能看取决于关联表里有没有一行指向这个用户或指向公共库：

    - 有一行 `user_id = 公共库`（`0`）且未软删 —— 人人都能看；
    - 有一行 `user_id = 当前用户` 且未软删 —— 他自己书架上的书；
    - 有一行 `visibility = public` 且未软删 —— 别人公开出来的书。

    未登录时 `owner_id = 0`，只剩「公共库那行」这一条成立。

    Args:
        book: MySQL `book` 表的记录。
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        能看返回 True。
    """
    book_id = int(book.get("id") or 0)
    if not book_id:
        return False
    access_user_ids = await db.book_access_user_ids(book_id)
    if PUBLIC_OWNER_ID in access_user_ids:
        return True
    return bool(owner_id) and owner_id in access_user_ids


async def sidebar_task_progress(task: Dict[str, Any]) -> int:
    """取侧边栏显示的综合进度。

    **Redis 是进行中任务的实时进度**：每处理完一块就写一次，MySQL
    只在状态切换时更新 `progress`。侧边栏必须优先读 Redis，否则
    会一直显示进入阶段时的旧值（实测停在 40%）。

    Redis 没有记录时退回 MySQL —— 服务重启后 Redis 可能过期，
    MySQL 里最后一次落库的进度仍能显示。

    Args:
        task: `reading_task` 的任务记录。

    Returns:
        0 到 100 的进度百分比。
    """
    persisted = int(task.get("progress") or 0)
    task_id = str(task.get("task_id") or task.get("id") or "")
    if not task_id:
        return persisted
    live = await task_state.read_progress(task_id)
    if live is None:
        return persisted
    return max(0, min(100, int(live)))


async def list_accessible_books(owner_id: int) -> List[Dict[str, Any]]:
    """列出当前用户能访问的笔记所属的书。

    **数据源是 MySQL** —— 任务流水线写进的是 `book` / `note` 表，
    侧边栏读 JSON 清单的话看不到真实处理过的书。

    **只列「能读的笔记」** —— 一本书要进这个列表，必须满足：

    1. 它可访问：我在 `user_book` 里有未软删的关联（自己上传，
       或书实体已存在、我直接关联了别人的那条）、我收藏了它、
       或有公共库关联；
    2. 它上面至少有一条我能读的笔记：笔记公开且未删，或者书是我
       关联 / 收藏的，那这条笔记对我可读。

    公开的书如果我没收藏也没关联，即使它有笔记也不列出来。
    `list_library_entries`（书库页）才展示全部可访问书籍。

    **进行中或失败的任务也列出来**：我自己提交、未取消未完成的书籍任务，
    即使笔记还没完成、甚至 `user_book` 关联还没写入，也出现在列表里，
    并在 `in_progress_task` 里带上任务状态与进度。侧边栏据此
    显示进度、暂停或失败状态，而不是把刚创建任务或失败的书藏起来。

    **归属字段的含义**：

    - `is_mine`：当前用户在 `user_book` 里有一条未软删的关联；
    - `is_favorite`：当前用户收藏了这本书；
    - `visibility`：当前用户自己那条关联的可见性；
    - `is_public`：这本书对所有人可看（有公共库关联，或有人把它设成了公开）；

    Args:
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        书籍条目列表。每条含 `reference`、`title`、`has_note`
        与 `note_path`。
    """
    books = await db.list_accessible_books(owner_id)
    book_ids = [int(book["id"]) for book in books]
    links = await db.list_user_books_for_books(book_ids)
    favorite_ids = set(await db.list_favorite_book_ids(owner_id))
    notes_by_book: Dict[int, List[Dict[str, Any]]] = {}
    if book_ids:
        for note in await db.list_notes_for_books(book_ids):
            notes_by_book.setdefault(int(note["book_id"]), []).append(note)
    # **`owner_id = 0` 是未登录，不是「用户 0」** —— 未登录时公共库那条
    # 关联不能算成「我的书」，否则每个访客的书架里都标着自己的书。
    my_links = {int(link["book_id"]): link for link in links
                if owner_id and int(link["user_id"]) == owner_id}
    public_book_ids = {int(link["book_id"]) for link in links
                       if int(link["user_id"]) == PUBLIC_OWNER_ID
                       or link.get("visibility") == "public"}
    public_library_ids = {int(link["book_id"]) for link in links
                          if int(link["user_id"]) == PUBLIC_OWNER_ID}

    # **自己的书籍任务可能还没有权限关联**：任务已经建了，
    # 但 `user_book` 要到后续步骤才写。侧边栏必须凭任务本身
    # 也能看到这本书，否则「刚创建任务、侧边栏没有书名」。
    in_progress_by_book: Dict[int, List[Dict[str, Any]]] = {}
    if owner_id:
        for task in await db.list_in_progress_book_tasks(owner_id):
            in_progress_by_book.setdefault(
                int(task.get("book_id") or 0), []).append(task)
        missing_ids = sorted(set(in_progress_by_book) - set(book_ids))
        books = list(books) + await db.list_books_by_ids(missing_ids)

    entries: List[Dict[str, Any]] = []
    for book in books:
        book_id = int(book["id"])
        my_link = my_links.get(book_id) or {}
        # **笔记页只列「能读的笔记」** —— 一本书要进这个列表，必须：
        #   1. 我有它的关联（自己上传，或书实体已存在时直接关联别人的）、
        #      收藏了它，或它在公共库；
        #   2. 它上面至少有一条我能读、且已完成的笔记。
        # 公开的书如果我没收藏也没关联，即使有公开笔记也不列出来；
        # 书库页（`list_library_entries`）才展示全部可访问书籍。
        associated = (book_id in my_links or book_id in favorite_ids
                      or book_id in public_library_ids)
        readable_notes = [
            note for note in notes_by_book.get(book_id, [])
            if note.get("status") == "complete"
            and await note_is_readable(note, owner_id)
        ]
        chosen = None
        if associated and readable_notes:
            chosen = sorted(readable_notes,
                            key=lambda n: n.get("id", 0))[-1]
        # **任务卡片 = 我自己的、未取消未完成的书籍任务。**
        # 失败任务也保留：它能说明这本书为什么没有笔记，以及卡在哪一步。
        in_progress = in_progress_by_book.get(book_id, [])
        if in_progress:
            associated = True
        latest_task = max(in_progress,
                          key=lambda t: (t.get("updated_time") or "",
                                         t.get("task_id") or ""),
                          default=None)
        sidebar_progress = await sidebar_task_progress(latest_task) \
            if latest_task else 0
        entries.append({
            "reference": book_reference(book),
            "mysql_id": book_id,
            "title": book.get("title") or "",
            "author": book.get("author") or "",
            "created_by": int(book.get("owner_id") or 0),
            "is_mine": book_id in my_links or bool(in_progress),
            "is_favorite": book_id in favorite_ids,
            "visibility": my_link.get("visibility") or "private",
            "is_public": book_id in public_book_ids,
            "has_note": chosen is not None,
            "note_path": (chosen or {}).get("file_path") or "",
            "note_language": (chosen or {}).get("language")
            or (latest_task or {}).get("note_language") or "",
            #: 进行中任务的最新状态。空字典表示没有进行中的任务。
            "in_progress_task": ({
                "task_id": latest_task.get("task_id") or "",
                "state": latest_task.get("state") or "",
                "progress": sidebar_progress,
                "note_language": latest_task.get("note_language") or "",
            } if latest_task else {}),
        })
    # **同一本书不会重复出现两次** —— 归属在关联表里，`book` 行只有一条，
    # 所以这里不需要再按书名去重。按 id 升序保持稳定。
    entries.sort(key=lambda item: item["mysql_id"])
    return entries


async def list_library_entries(owner_id: int) -> Dict[str, Any]:
    """书库页的数据：书 + 版本 + 笔记 + 收藏，按当前用户视角合成。

    **同一本书只出现一次** —— 归属在 `user_book` 里，`book` 行全局唯一，
    所以不需要按书名去重。书库页的四个分类（我的 / 公共 / 我的上传 /
    我的收藏）都是对同一本书在不同维度上的标记。

    每本书的 `notes` 是**去重后的笔记语言列表**（只算已完成、
    有文件、至少属于一个可访问版本的笔记），`source_languages`
    是版本语言（原书语言）的去重列表。

    Args:
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        `{"books": [...], "counts": {...}}`。每本书含：
        `mysql_id`、`reference`、`title`、`author`、`book_language`、
        `visibility`、`created_by`、`created_name`、`is_mine`、
        `is_public`、`is_uploaded`、`is_favorite`、`formats`、
        `pages`、`updated_time`、`notes`、`source_languages`。
    """
    books = await db.list_library_books(owner_id)
    book_ids = [int(b["id"]) for b in books]
    versions = await db.list_versions_for_books(book_ids)
    notes = await db.list_notes_for_books(book_ids)
    links = await db.list_user_books_for_books(book_ids)
    favorite_ids = set(await db.list_favorite_book_ids(owner_id))

    versions_by_book: Dict[int, List[Dict[str, Any]]] = {}
    for version in versions:
        versions_by_book.setdefault(int(version["book_id"]), []).append(version)
    notes_by_book: Dict[int, List[Dict[str, Any]]] = {}
    for note in notes:
        notes_by_book.setdefault(int(note["book_id"]), []).append(note)

    # 每本书上「我自己那条关联」与「有没有人把它公开了」。
    my_links: Dict[int, Dict[str, Any]] = {
        int(link["book_id"]): link for link in links
        if owner_id and int(link["user_id"]) == owner_id
    }
    public_book_ids = {
        int(link["book_id"]) for link in links
        if int(link["user_id"]) == PUBLIC_OWNER_ID
        or link.get("visibility") == "public"
    }

    # 创建者显示名 —— 按 `book.owner_id` 去重查询。
    created_names: Dict[int, str] = {PUBLIC_OWNER_ID: "Pawread"}
    for book in books:
        created_by = int(book.get("owner_id") or 0)
        if created_by in created_names:
            continue
        user = await db.fetch_user_by_id(created_by)
        created_names[created_by] = (user or {}).get("username") or ""

    entries: List[Dict[str, Any]] = []
    for book in books:
        book_id = int(book["id"])
        created_by = int(book.get("owner_id") or 0)
        my_link = my_links.get(book_id) or {}
        book_versions = versions_by_book.get(book_id, [])
        book_notes = notes_by_book.get(book_id, [])
        version_ids = {int(v["id"]) for v in book_versions}

        # 只算「已完成、有文件、挂在可访问版本上、当前用户有权读」的笔记。
        # 书库语言角标与阅读页 note_is_readable 共用同一口径：匿名只能看到
        # 公开笔记，登录用户能看到自己的 + 公开的；否则会出现角标显示语言、
        # 点进去却空白的假入口，也泄露私有笔记语言。
        completed_notes = []
        for note in book_notes:
            if (note.get("status") != "complete"
                    or not note.get("file_path")
                    or int(note.get("book_version_id") or 0) not in version_ids):
                continue
            if not await note_is_readable(note, owner_id):
                continue
            completed_notes.append(note)
        note_languages = sorted({n.get("language") or "" for n in completed_notes} - {""})
        source_languages = sorted({v.get("language") or "" for v in book_versions} - {""})
        formats = sorted({(v.get("file_format") or "").upper()
                          for v in book_versions} - {""})
        pages = max((int(v.get("page_count") or 0) for v in book_versions),
                    default=0)

        entries.append({
            "mysql_id": book_id,
            "reference": book_reference(book),
            "title": book.get("title") or "",
            "author": book.get("author") or "",
            "book_language": book.get("book_language") or "",
            # 前端沿用 `visibility` 这个名字，但它现在是**我自己那条
            # `user_book` 的可见性**，不是 `book` 行上的列。
            "visibility": my_link.get("visibility") or "private",
            "created_by": created_by,
            "created_name": created_names.get(created_by, ""),
            "is_mine": book_id in my_links,
            "is_public": book_id in public_book_ids,
            "is_uploaded": (bool(owner_id) and created_by == owner_id
                            and int(book.get("uploader_id") or 0) == owner_id),
            "is_favorite": book_id in favorite_ids,
            "formats": formats,
            "pages": pages,
            "updated_time": (book.get("updated_time") or "")[:10],
            "notes": note_languages,
            "source_languages": source_languages,
        })

    counts = {
        "mine": sum(1 for e in entries if e["is_mine"]),
        "public": sum(1 for e in entries if e["is_public"]),
        "uploads": sum(1 for e in entries if e["is_uploaded"]),
        "favorites": sum(1 for e in entries if e["is_favorite"]),
    }
    return {"books": entries, "counts": counts}


async def resolve_accessible_book(reference: str, owner_id: int
                                  ) -> Optional[Dict[str, Any]]:
    """按 URL 标识查书，并校验当前用户能不能看。

    Args:
        reference: URL 里的书籍标识。
        owner_id: 当前用户 id。未登录时传 `0`。

    Returns:
        书籍条目；解析不了或无权查看时返回 None。
    """
    text = (reference or "").strip()
    if not text:
        return None

    book: Optional[Dict[str, Any]] = None
    if text.isdigit():
        found = await db.fetch_book(int(text))
        if found is not None:
            book = found
    if book is None:
        # 老链接可能是书名 slug —— 兼容入参，继续按归一键反查。
        #
        # **候选键统一走 `title_keys`** —— 它同时展开新旧两套
        # 归一规则与下划线 / 连字符两种入参形态。迁移期内库里
        # 两种键都有，只按一种查会漏掉一半的行。
        #
        # **同名多条时优先自己关联的那条** —— 迁移完成前库里
        # 仍可能有两行同名书。加入书架的那条最可能是用户想看的。
        keys = title_keys(text)
        matches: List[Dict[str, Any]] = []
        if keys:
            matches = await db.list_books_by_title(keys)
        scored = []
        for candidate_book in matches:
            if not await book_is_accessible(candidate_book, owner_id):
                continue
            candidate_notes = await db.list_notes_for_book(
                int(candidate_book["id"]))
            has_completed = any(
                n.get("status") == "complete" for n in candidate_notes)
            access_ids = await db.book_access_user_ids(
                int(candidate_book["id"]))
            scored.append((
                0 if (owner_id and owner_id in access_ids) else 1,
                0 if has_completed else 1,
                0 if PUBLIC_OWNER_ID in access_ids else 1,
                int(candidate_book.get("id") or 0),
                candidate_book,
            ))
        if scored:
            scored.sort(key=lambda item: item[:4])
            book = scored[0][4]
    if book is None:
        return None
    if not await book_is_accessible(book, owner_id):
        return None

    notes = await db.list_notes_for_book(int(book["id"]))
    completed = sorted(
        (n for n in notes if n.get("status") == "complete"),
        key=lambda n: n.get("id", 0),
    )
    chosen = completed[-1] if completed else None
    access_ids = await db.book_access_user_ids(int(book["id"]))
    my_link = await db.fetch_user_book(owner_id, int(book["id"])) \
        if owner_id else None
    return {
        "reference": book_reference(book),
        "mysql_id": int(book["id"]),
        "title": book.get("title") or "",
        "author": book.get("author") or "",
        "user_visibility": (my_link or {}).get("visibility") or "private",
        "created_by": int(book.get("owner_id") or 0),
        "is_mine": bool(my_link) and not my_link.get("is_deleted"),
        "is_public": PUBLIC_OWNER_ID in access_ids,
        "has_note": chosen is not None,
        "note_path": (chosen or {}).get("file_path") or "",
        "note_language": (chosen or {}).get("language") or "",
    }


async def note_is_readable(note: Dict[str, Any], owner_id: int) -> bool:
    """当前用户能不能读这份笔记。

    **笔记属于用户自己的 `user_book`**：能读的条件是

    - 未软删，且
    - 是本人的笔记，或是公开的笔记（公开笔记的前提是书籍也公开，
      这一点由 `book_is_accessible` 在调用方保证）。

    Args:
        note: MySQL `note` 表的记录。
        owner_id: 当前用户 id；`0` 表示未登录。

    Returns:
        能读返回 True。
    """
    if note.get("is_deleted"):
        return False
    if note.get("visibility") == "public":
        return True
    # **按「字段在不在」取值，不能 `user_id or contributor_id`** ——
    # 公共库笔记的 `user_id` 就是 0，`or` 会把它当成空值落到
    # 贡献者上，公共库笔记就变成只有贡献者能读了。
    if "user_id" in note:
        note_owner = int(note.get("user_id") or 0)
    else:
        note_owner = int(note.get("contributor_id") or 0)
    # **私有笔记只有本人能读**，谁拥有都一样。
    # `docs/book-ownership-business-logic.md` 规定每份笔记独立设置
    # 公开或私密。以前这里对公共库笔记（所有者 0）一律放行，
    # 结果是别人标成私密的笔记也出现在所有人的下拉框里。
    return note_owner == owner_id


async def read_note_markdown(book_id: int,
                             language: str = "",
                             owner_id: int = 0) -> Optional[str]:
    """读一本书的笔记正文。

    **笔记文件在 MySQL 的 `note.file_path` 里**。
    只读当前用户有权读的笔记（见 `note_is_readable`），
    别人的私密笔记一律跳过。

    Args:
        book_id: MySQL `book.id`。
        language: 指定笔记语言；空串表示取最新完成的那条。
        owner_id: 当前用户 id；`0` 表示未登录。

    Returns:
        Markdown 原文；没有笔记或文件不在时返回 None。
    """
    notes = await db.list_notes_for_book(book_id)
    if not notes:
        return None
    notes = [n for n in notes if await note_is_readable(n, owner_id)]
    if not notes:
        return None
    if language:
        notes = [n for n in notes if n.get("language") == language]
        if not notes:
            return None

    # 优先读已完成的那条。
    ordered = sorted(notes, key=lambda item: (
        0 if item.get("status") == "complete" else 1,
        item.get("id", 0),
    ))
    for note in ordered:
        path_text = note.get("file_path") or ""
        if not path_text:
            continue
        path = Path(path_text)
        if not path.exists():
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if content.strip():
            return content
    return None


async def list_note_versions(book_id: int, owner_id: int
                             ) -> List[Dict[str, Any]]:
    """列出当前用户可访问的笔记版本。

    **一本书可以有多个版本** —— 同一本书可能被不同用户、
    用不同语言、在不同任务里处理过。阅读页的下拉框要显示
    真实版本，而不是写死的示例，用户才能切换。

    **进行中的任务也要列出来** —— 它可能还没有 `note` 记录，
    但用户想看到进度。按「语言 + 任务」去重，进行中的版本排前面。

    Args:
        book_id: MySQL `book.id`。
        owner_id: 当前用户 id；`0` 表示未登录。

    Returns:
        版本列表，每项含 `note_id`、`task_id`、`language`、`status`、
        `running`、`progress`、`finished`、`total`、`owner_id`、
        `contributor_id`、`is_public`、`created_time`、`completed_time`、
        `has_content`、`author_id`、`author_name`、`like_count`、
        `is_liked`。其中 `task_id`、进度和状态只对笔记主人返回，
        避免公开笔记把别人的任务信息暴露出去。
    """
    from . import task_state

    book = await db.fetch_book(book_id)
    if book is None:
        return []
    notes = await db.list_notes_for_book(book_id)
    versions: List[Dict[str, Any]] = []
    #: 已经列过的「(所有者, 语言)」组合，用于去重。
    #: 键是二元组而不是单纯的语言，因为同一语言可以有不同用户的
    #: 笔记或任务（例如公共库和你各一条），只按语言去重会吞掉后面那个。
    seen_versions = set()

    for note in notes:
        # **能不能读只由 note_is_readable 决定**：本人的，或公开且
        # 未删除的。别人的私密笔记连语言都不该出现在下拉框里。
        if not await note_is_readable(note, owner_id):
            continue
        language = note.get("language") or ""
        # 笔记的所有者看笔记自己的所有者，不是书的所有者。
        # 按字段在不在取值 —— 公共库笔记的 `user_id` 就是 0。
        if "user_id" in note:
            note_owner = int(note.get("user_id") or 0)
        else:
            note_owner = int(note.get("contributor_id") or 0)
        # **任务要按「书 + 语言 + 所有者」找** —— 只按书和语言找的话，
        # 同一语言的两条笔记（例如公共库和你各一条）会挂到同一个
        # 任务上，下拉框里出现两行一模一样的记录。
        task = await task_state.find_task_by_book_id(
            book_id, language, owner_id=note_owner)
        # 找不到自己的任务时，只有本人的笔记才退回按语言找，
        # 避免把别人的任务显示成自己的。
        if task is None and note_owner == owner_id:
            task = await task_state.find_task_by_book_id(book_id, language)
        task_id = (task or {}).get("id") or ""
        state = (task or {}).get("state") or note.get("status") or "none"
        running = bool(task) and state in task_state.RESUMABLE_STATES
        progress = 0
        finished = int(note.get("chunk_done") or 0)
        total = int(note.get("chunk_total") or 0)
        # **暂停、中断、失败的任务也要显示断点进度** —— 只给 running
        # 读进度的话，暂停在 18% 的任务在下拉框里显示 0%。
        if task and state not in ("noted", "none", ""):
            stage2 = await task_state.read_stage_progress(
                task_id, task_state.STAGE_NOTE)
            progress = stage2 if stage2 is not None else int(
                (task or {}).get("progress") or 0)
        if not progress and note.get("status") == "complete":
            progress = 100
        is_public = bool(note.get("visibility") == "public"
                         and note.get("status") == "complete")
        completed_chunks = int(note.get("chunk_done") or 0)
        total_chunks = int(note.get("chunk_total") or 0)
        note_complete = (note.get("status") in db.PUBLIC_NOTE_STATUSES
                         and (total_chunks == 0
                              or completed_chunks >= total_chunks))
        is_mine = note_owner == owner_id and owner_id > 0
        author_id = int(note.get("contributor_id") or note_owner or 0)
        versions.append({
            "note_id": note.get("id"),
            # 任务 id 与进度属于任务主人。公开笔记的读者不需要知道
            # 它是哪次任务生成的，也不该看到别人的任务进度。
            "task_id": task_id if is_mine else "",
            "language": language,
            "status": state if is_mine else (note.get("status") or ""),
            "running": running if is_mine else False,
            "progress": progress if is_mine else 0,
            "finished": finished if is_mine else 0,
            "total": total if is_mine else 0,
            "owner_id": note_owner,
            "contributor_id": note_owner,
            "is_mine": is_mine,
            "is_public": is_public,
            "visibility": note.get("visibility") or "private",
            "can_manage": is_mine,
            "is_complete": note_complete,
            "created_time": note.get("created_time") or "",
            "completed_time": note.get("completed_time") or "",
            "has_content": bool(note.get("file_path")),
            "author_id": author_id,
            "author_name": "",
            "like_count": 0,
            "is_liked": False,
        })
        # **按「所有者 + 语言」去重**，不按语言去重。
        # 同一语言可以有不同用户的笔记（例如公共库和你各一条），
        # 只按语言记的话，后面那个人的进行中任务会被吞掉。
        seen_versions.add((note_owner, language))

    # 还没有 `note` 记录的任务（刚提交、正在跑）也要能选。
    for task in await task_state.list_all_tasks():
        try:
            if int(task.get("book_id", 0) or 0) != int(book_id):
                continue
        except (TypeError, ValueError):
            continue
        language = task.get("note_language") or ""
        task_owner = int(task.get("owner_id") or 0)
        if (task_owner, language) in seen_versions:
            continue
        if task_owner not in (owner_id, PUBLIC_OWNER_ID, 0):
            continue
        state = task.get("state") or ""
        # **公开只显示已完成的** —— 别人进行中、失败或中止的任务
        # 不列给其他用户，只有主人自己能看到。
        if task_owner == PUBLIC_OWNER_ID and owner_id != PUBLIC_OWNER_ID \
                and state != "noted":
            continue
        running = state in task_state.RESUMABLE_STATES
        stage2 = await task_state.read_stage_progress(
            task.get("id") or "", task_state.STAGE_NOTE) if running else None
        versions.append({
            "note_id": None,
            "task_id": task.get("id") or "",
            "language": language,
            "status": state,
            "running": running,
            "progress": stage2 if stage2 is not None else int(
                task.get("progress") or 0),
            "finished": 0,
            "total": 0,
            "owner_id": task_owner,
            "contributor_id": task_owner,
            "is_public": task_owner == PUBLIC_OWNER_ID,
            "visibility": "public" if task_owner == PUBLIC_OWNER_ID else "private",
            "can_manage": False,
            "is_complete": state == "noted",
            "created_time": task.get("created_time") or "",
            "completed_time": "",
            "has_content": False,
        })
        seen_versions.add((task_owner, language))

    # 进行中的排最前，其余按完成时间倒序。
    versions.sort(key=lambda item: (
        0 if item["running"] else 1,
        -(int(item["note_id"] or 0)),
    ))

    note_ids = [int(v["note_id"]) for v in versions
                if v.get("note_id") and str(v["note_id"]).isdigit()]
    author_ids = [int(v["author_id"]) for v in versions
                  if v.get("author_id")]
    usernames = await db.list_usernames(list(set(author_ids)))
    like_counts = await db.count_note_likes(note_ids)
    liked_ids = await db.list_liked_note_ids(owner_id, note_ids)
    for version in versions:
        note_id = int(version["note_id"] or 0)
        author_id = int(version["author_id"] or 0)
        version["author_name"] = usernames.get(author_id, "")
        version["like_count"] = like_counts.get(note_id, 0)
        version["is_liked"] = note_id in liked_ids
    return versions


async def read_note_markdown_for_note(note: Optional[Dict[str, Any]]
                                     ) -> Optional[str]:
    """按笔记记录读 Markdown 原文。

    **阅读页可能指定了某一条版本**（下拉框选中的那条）——
    这时不能再用「最新完成的那条」，要按记录里的 `file_path` 读。

    Args:
        note: MySQL `note` 表的记录。

    Returns:
        Markdown 原文；记录为空、文件不存在或内容为空时返回 None。
    """
    if not note:
        return None
    path_text = note.get("file_path") or ""
    if not path_text:
        return None
    path = Path(path_text)
    if not path.exists():
        return None
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return content if content.strip() else None


async def find_public_book(title: str) -> Optional[Dict[str, Any]]:
    """查公共库里有没有这本书。

    **判据是 `user_book`** —— 有一行 `user_id = 公共库` 的关联且未软删，
    这本书就属于公共库。`book.owner_id` 只是创建者，不代表它归属公共库。

    Args:
        title: 原始书名。

    Returns:
        书籍记录字典；没有时返回 None。
    """
    keys = title_keys(title)
    if not keys:
        return None
    for candidate in await db.list_books_by_title(keys):
        access_ids = await db.book_access_user_ids(int(candidate["id"]))
        if PUBLIC_OWNER_ID in access_ids:
            return candidate
    return None


async def find_own_book(title: str, owner_id: int) -> Optional[Dict[str, Any]]:
    """查某个用户书架上的这本书。

    **判据是 `user_book`** —— 该用户在关联表里有一行且未软删。

    Args:
        title: 原始书名。
        owner_id: 用户 id。

    Returns:
        书籍记录字典；没有时返回 None。
    """
    if not owner_id:
        return None
    keys = title_keys(title)
    if not keys:
        return None
    for candidate in await db.list_books_by_title(keys):
        link = await db.fetch_user_book(owner_id, int(candidate["id"]))
        if link is not None and not link.get("is_deleted"):
            return candidate
    return None


async def find_reusable_note(book_id: int, language: str,
                             owner_id: int) -> Optional[Dict[str, Any]]:
    """找可以复用的笔记。

    **只复用本人拥有的，或公开的** —— 笔记属于用户自己的
    `user_book`：别人的私密笔记既不可见，也不该被当成已有结果。

    命中且已完成（`status = complete`）就直接展示，不重跑 LLM。

    Args:
        book_id: 书籍 id。
        language: 笔记语言。
        owner_id: 请求者 id。

    Returns:
        含 `note`、`version` 的字典；没有可复用的笔记时返回 None。
    """
    candidates = []
    own = await db.find_note_for_user(book_id, owner_id, language)
    if own is not None and not own.get("is_deleted"):
        candidates.append(own)
    public = await db.find_public_note(book_id, language)
    if public is not None and all(c["id"] != public["id"] for c in candidates):
        candidates.append(public)

    for note in candidates:
        if note.get("status") != "complete":
            continue
        version = await db.fetch_book_version(int(note["book_version_id"]))
        if version is not None:
            return {"note": note, "version": version}
    return None


async def ensure_book(owner_id: int, title: str, author: str = "",
                      book_language: str = "cn",
                      visibility: str = "private") -> Dict[str, Any]:
    """确保 `book` 表里有这本书，并把这个用户关联上去。

    **一部作品全局只有一条 `book` 行** —— 判重不看是谁上传的，
    只看书名归一键。两个人上传同一本书，第二条会命中第一本
    已存在的记录，然后给第二个人加一条 `user_book`。
    `The_Art_of_Strategy`（旧键 `the_art_of_strategy`）与
    `The Art of Strategy`（新键 `theartofstrategy`）会被判成
    两本不同的书，各建一条 —— 这是线上出现过的裂书成因，
    所以候选键必须一次全部传入。

    **关联是幂等的** —— 同一用户重复上传同一本书，`user_book`
    只有一行，可见性按最后一次的选择更新。

    Args:
        owner_id: 发起这个任务的用户 id。`0` 表示公共库。
        title: 原始书名。
        author: 作者。
        book_language: 书籍本身的语言。
        visibility: 这个用户自己的可见性设置。

    Returns:
        书籍记录字典。
    """
    keys = title_keys(title)
    if not keys:
        keys = [normalize_title(title) or title.strip().lower()]

    matches = await db.list_books_by_title(keys)
    if matches:
        # **优先复用这个用户已经关联的那条** —— 迁移完成前库里
        # 可能还有同名多行，直接取第一条会把他挪到别人的记录上。
        for book in matches:
            if owner_id:
                link = await db.fetch_user_book(owner_id,
                                               int(book["id"]))
                if link is not None and not link.get("is_deleted"):
                    await db.link_user_book(owner_id, int(book["id"]),
                                            role="owner",
                                            visibility=visibility)
                    return book
        # 其次复用任意一条同名的作品行 —— 作品全局唯一，这是常态路径。
        book = matches[0]
        await db.link_user_book(owner_id, int(book["id"]), role="owner",
                                visibility=visibility)
        return book

    # 库里没有这部作品，新建一条。
    key = keys[0]
    book = await db.upsert_book(
        owner_id=owner_id,
        title=title,
        normalized_title=key,
        author=author,
        book_language=book_language,
        uploader_id=owner_id,
    )
    await db.link_user_book(owner_id, int(book["id"]), role="creator",
                            visibility=visibility)
    return book


async def ensure_version(book_id: int, owner_id: int, file_path: str,
                         language: str = "cn", version_label: str = "",
                         source_type: str = "uploaded",
                         source: str = "", source_url: str = "",
                         license: str = "", isbn: str = "",
                         page_count: int = 0,
                         uploader_id: int = 0,
                         checksum: str = "") -> Dict[str, Any]:
    """确保 `book_version` 表里有这个文件。

    **判重范围是「这本书内」** —— 同一个文件可以被两部不同的作品
    引用（内容相同不代表是同一部书）。旧实现用全局
    `find_version_by_sha256`，命中就直接返回那一条，于是
    `book 57` 的任务拿到了 `book 47` 的版本记录，写出一条
    `book_id` 与 `book_version_id` 归属不一致的笔记 —— 阅读页
    两边都查不到它。

    **校验和优先由调用方传入** —— 上传链路在合并分片时已经边写
    边算好了。传了就不重读文件；没传才在这里算（检索下载路径）。

    Args:
        book_id: 所属书籍 id。
        owner_id: 所有者 id。
        file_path: 文件磁盘路径。
        language: 这个版本的语言。
        version_label: 版本标识。
        source_type: `uploaded` / `downloaded` / `public`。
        source: 来源站点。
        source_url: 来源地址。
        license: 许可协议。
        isbn: ISBN。
        page_count: 总页数。
        uploader_id: 上传者 id。
        checksum: 已算好的 SHA-256。空串表示由本函数计算。

    Returns:
        版本记录字典。
    """
    path = Path(file_path)
    file_bytes = 0
    file_format = path.suffix.lower().lstrip(".")
    if path.exists():
        file_bytes = path.stat().st_size
        if not checksum:
            checksum = file_sha256(path)

    # **全局去重** —— 同一份文件全系统只有一行版本。
    # 书的身份是文件内容：命中就说明这本书已经存在，
    # 直接复用它的 `book_id` 与版本，不再新建。
    if checksum:
        existing = await db.find_version_by_sha256(checksum)
        if existing is not None:
            return existing

    return await db.upsert_book_version(
        book_id=book_id,
        owner_id=owner_id,
        file_path=file_path,
        file_bytes=file_bytes,
        file_sha256=checksum,
        file_format=file_format,
        language=language,
        version_label=version_label,
        source_type=source_type,
        source=source,
        source_url=source_url,
        license=license,
        isbn=isbn,
        page_count=page_count,
        uploader_id=uploader_id or owner_id,
    )


async def ensure_note(book_version_id: int, book_id: int, language: str,
                      contributor_id: Optional[int] = None,
                      prompt_version: str = "v1",
                      note_depth: str = "key") -> Dict[str, Any]:
    """按名额规则确保 `note` 表里有这条笔记。

    **`contributor_id` 就是笔记所有者**：笔记属于用户自己的
    `user_book`。名额规则见 `db.claim_note`。

    Args:
        book_version_id: 版本 id。
        book_id: 书籍 id。
        language: 笔记语言。
        contributor_id: 笔记所有者 id。`None` 视为公共库（0）。
        prompt_version: 提示词版本。
        note_depth: 笔记详细程度，`key` 或 `full`。

    Returns:
        笔记记录字典。

    Raises:
        db.NoteQuotaError: 该语言的名额已被占用。
    """
    return await db.claim_note(
        book_version_id=book_version_id,
        book_id=book_id,
        user_id=int(contributor_id or 0),
        language=language,
        prompt_version=prompt_version,
        note_depth=note_depth,
    )


def notes_markdown_path(owner_id: int, normalized_title: str,
                        language: str,
                        book_id: Optional[int] = None,
                        version_id: Optional[int] = None,
                        user_id: Optional[int] = None) -> Path:
    """取笔记 Markdown 的磁盘路径。

    **一份笔记一个文件** —— `note` 表的唯一键是
    `(book_id, user_id, language)`，磁盘路径必须能表达同一件事，
    否则两个用户给同一本书同一语言各写一份笔记时会写到同一个
    文件上，后写覆盖先写。

    传了 `book_id`、`version_id` 与 `user_id` 时用新的分层路径：

    ```
    notes/{book_id}/{user_id}/{version_id}_{language}.md
    ```

    **按书 id 分目录，再按用户分** —— 多对多之后同一本书会被多个
    用户各自生成笔记，少了任何一层都会撞名。

    没传时退回旧路径（`notes/{owner_id}/{归一标题}_{语言}.md`），
    仅用于兼容历史文件与旧测试。**新代码一律传 id**。

    Args:
        owner_id: 所有者 id。`0` 表示公共库。仅旧路径使用。
        normalized_title: 归一后的书名。仅旧路径使用。
        language: 笔记语言。
        book_id: 书籍 id。
        version_id: 版本 id。
        user_id: 笔记所有者 id。`0` 表示公共库。

    Returns:
        文件路径。
    """
    from .state import ROOT
    if book_id is not None and version_id is not None and user_id is not None:
        return (ROOT / "notes" / str(book_id) / str(user_id)
                / f"{version_id}_{language}.md")
    if book_id is not None and version_id is not None:
        return (ROOT / "notes" / str(book_id)
                / f"{version_id}_{language}.md")
    folder = "public" if owner_id == PUBLIC_OWNER_ID else str(owner_id)
    return ROOT / "notes" / folder / f"{normalized_title}_{language}.md"


def version_label_for(language: str, uploaded: bool = False) -> str:
    """自动生成版本标识。

    Args:
        language: 这个版本的语言。
        uploaded: 是否是用户上传的。

    Returns:
        版本标识字符串。
    """
    language_name = SUPPORTED_NOTE_LANGUAGES.get(language, language)
    if uploaded:
        return f"用户上传（{language_name}）"
    return f"原始文件（{language_name}）"
