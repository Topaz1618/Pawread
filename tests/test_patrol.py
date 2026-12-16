"""定期巡检：只清理软删后无人引用的磁盘文件。

**安全的边界**：

1. 默认只读，不改磁盘。
2. 仍被有效记录引用的文件不删。
3. 正式存储区 `data/all_books/` 下的文件永不在这里删。
"""

from pathlib import Path
from unittest import mock

from pawread.web import db, patrol

from tests.test_db import AsyncTestCase


class PatrolTest(AsyncTestCase):
    """`plan_patrol` 与 `run_patrol`。"""

    async def _make_deleted_task_with_chunks(self, task_id: str,
                                            chunk_files: int = 2):
        """建一个已软删的任务，磁盘上有块文件。

        Args:
            task_id: 任务 id。
            chunk_files: 写几个块文件。

        Returns:
            任务目录。
        """
        folder = patrol.note_dir(task_id)
        folder.mkdir(parents=True, exist_ok=True)
        await db.upsert_reading_task(task_id, title="巡检测试",
                                    owner_id=7)
        for index in range(chunk_files):
            path = folder / f"chunk-{index:04d}.json"
            path.write_text('{"note": "内容"}', encoding="utf-8")
            await db.upsert_task_chunk(task_id, index, state="done",
                                      note_path=str(path))
        await db.soft_delete_reading_task(task_id)
        return folder

    async def test_default_is_read_only(self):
        """不传 apply 时只出计划，文件不动。"""
        task_id = "patrol-readonly"
        folder = await self._make_deleted_task_with_chunks(task_id)
        result = await patrol.run_patrol()
        self.assertFalse(result["apply"])
        self.assertEqual(result["deleted"], [])
        self.assertTrue(any(str(folder) in item["path"]
                            for item in result["planned"]))
        self.assertTrue(folder.exists())

    async def test_apply_removes_unreferenced_chunks(self):
        """apply 时删掉软删任务的块文件。"""
        task_id = "patrol-apply"
        folder = await self._make_deleted_task_with_chunks(task_id)
        result = await patrol.run_patrol(apply=True)
        self.assertTrue(result["deleted"])
        self.assertGreater(result["freed_bytes"], 0)
        self.assertFalse(folder.exists())

    async def test_live_task_is_not_cleaned(self):
        """未软删任务的块文件不动。"""
        task_id = "patrol-live"
        folder = patrol.note_dir(task_id)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "chunk-0000.json"
        path.write_text("{}", encoding="utf-8")
        await db.upsert_reading_task(task_id, title="进行中", owner_id=7)
        await db.upsert_task_chunk(task_id, 0, state="done",
                                  note_path=str(path))
        await patrol.run_patrol(apply=True)
        self.assertTrue(path.exists())

    async def test_official_storage_is_never_deleted(self):
        """正式存储区的文件即使出现在计划里也不会被删。"""
        with mock.patch.object(patrol, "STORAGE_DIR",
                               Path(patrol.STORAGE_DIR)) as storage:
            official = storage / "ab" / ("ab" * 32 + ".pdf")
            official.parent.mkdir(parents=True, exist_ok=True)
            official.write_bytes(b"%PDF-1.4 test")
            await patrol.run_patrol(apply=True)
            self.assertTrue(official.exists())
            official.unlink()
