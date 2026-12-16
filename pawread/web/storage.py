"""书籍文件的正式存储区（内容寻址）。

**为什么需要这一层** —— 上传的分片目录 `data/uploads/{upload_id}/`
有 24 小时 TTL，合并后的 `data/uploads/final/{upload_id}.ext` 用的
是上传 id 而不是内容，检索下载的 `books/{task_id}/` 在任务删除时
会被整目录 `rmtree`。三处都不是「正式入库」的位置，而
`book_version.file_path` 却指向它们 —— 文件随时可能消失。

**内容寻址** —— 文件的磁盘位置由它自己的 SHA-256 决定：

```
data/books/{sha256[:2]}/{sha256}{后缀}
```

同一份内容只会有一个文件。同一内容被两个用户上传、被检索重复
下载，都指向同一个路径，不再各存一份。

**两层分桶** —— 前两位十六进制做目录，避免单目录堆积过多文件；
256 个桶足以支撑百万级文件量。

**与 `books/` 的关系** —— `books/` 是检索缓存（`pawread.pipeline`
的 `find_existing_file` 按标题在那里找），本模块的
`data/books/` 是入库正品。两者并存，不互相迁移。

**上游**：`pawread/web/upload.py`、`pawread/web/jobs.py`。
**下游**：磁盘 `data/books/`。
"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Optional

from .state import ROOT

#: 书籍文件的正式存储根目录。
STORAGE_DIR = ROOT / "data" / "all_books"

#: 摘要计算与复制的块大小。1 MB —— 与 `pipeline.file_sha256` 一致。
BLOCK_BYTES = 1024 * 1024


def official_path(checksum: str, suffix: str = "") -> Path:
    """取某个校验和对应的正式存储路径。

    Args:
        checksum: 文件 SHA-256（十六进制小写）。
        suffix: 文件后缀，含点（`.pdf`）；空串表示无后缀。

    Returns:
        正式存储路径。
    """
    key = (checksum or "").strip().lower()
    if not key:
        raise ValueError("校验和不能为空")
    return STORAGE_DIR / key[:2] / f"{key}{suffix or ''}"


def is_official(path: Path) -> bool:
    """判断一个路径是否已经在正式存储区内。

    Args:
        path: 待判断的路径。

    Returns:
        在 `data/books/` 之下返回 True。
    """
    try:
        path.resolve().relative_to(STORAGE_DIR.resolve())
    except (ValueError, OSError):
        return False
    return True


def copy_with_checksum(source: Path, target: Path) -> str:
    """把文件复制到目标位置，并在复制过程中计算校验和。

    **一次读盘** —— 复制与摘要共用同一遍读取。先复制再单独
    `file_sha256` 会把文件读两遍，大文件上等于多花一倍 IO。

    Args:
        source: 源文件。
        target: 目标文件。父目录需已存在。

    Returns:
        `(校验和, 字节数)`。
    """
    digest = hashlib.sha256()
    written = 0
    with source.open("rb") as reader, target.open("wb") as writer:
        while True:
            block = reader.read(BLOCK_BYTES)
            if not block:
                break
            digest.update(block)
            writer.write(block)
            written += len(block)
    return digest.hexdigest(), written


def promote(source: Path, checksum: str,
            suffix: Optional[str] = None) -> Path:
    """把文件迁移进正式存储区。

    **同文件系统用 `os.replace`** —— 原子、无中间态，源文件直接消失，
    不会留下半份拷贝。

    **跨文件系统退化为复制** —— `os.replace` 抛 `OSError` 时
    复制到目标，复核校验和通过后才删除源文件。复核不通过就删掉
    目标、保留源文件并抛错，绝不留下可疑的正式文件。

    **目标已存在直接丢弃源文件** —— 内容相同，正式区那份就是
    权威副本。

    Args:
        source: 待迁移的文件。
        checksum: 源文件的 SHA-256。
        suffix: 目标文件后缀；`None` 表示沿用 `source` 的后缀。

    Returns:
        正式存储路径。
    """
    ext = source.suffix if suffix is None else suffix
    target = official_path(checksum, ext)
    target.parent.mkdir(parents=True, exist_ok=True)

    if target.exists():
        # 正式区已有同一份内容 —— 源文件是多余副本。
        try:
            source.unlink()
        except OSError:
            pass
        return target

    try:
        os.replace(source, target)
        return target
    except OSError:
        pass

    # 跨设备 —— 复制、复核、再删源。
    actual, _ = copy_with_checksum(source, target)
    if actual != checksum:
        try:
            target.unlink()
        except OSError:
            pass
        raise OSError(
            f"迁移后校验和不符：期望 {checksum}，实际 {actual}")
    try:
        source.unlink()
    except OSError:
        pass
    return target


def discard(path: Path) -> bool:
    """删除一个临时文件。

    **只在调用方明确知道它是临时副本时使用** —— 正式存储区的文件
    不经过这个函数。

    Args:
        path: 待删除的文件。

    Returns:
        删除成功或文件本就不存在时返回 True。
    """
    if is_official(path):
        return False
    try:
        path.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def cleanup_tree(path: Path) -> None:
    """清掉一个临时目录树。

    Args:
        path: 目录路径。

    Returns:
        无。
    """
    if is_official(path):
        return
    shutil.rmtree(path, ignore_errors=True)
