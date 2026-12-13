"""验证内容寻址存储的端到端行为。

**这些测试直接读写真实磁盘** —— 它们在临时目录里建文件、跑
`storage.promote`、断言结果，不碰 MySQL 与 Redis。目的是把
「同一份内容只存一份」「临时文件不残留」这两件事固定下来。

**为什么值得单独测** —— 这套逻辑刚替换掉「合并后原地不动」的
旧实现。旧实现下同一本书传 11 次就是 11 份相同的文件（线上实测
占 200MB 以上），回归没人会注意到，只有磁盘占用会慢慢涨。
"""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from pawread.web import storage


class OfficialPathTest(unittest.TestCase):
    """正式路径的生成规则。"""

    def test_path_is_content_addressed(self):
        """路径由校验和决定，前两位做目录。"""
        checksum = "0123456789abcdef" * 4
        path = storage.official_path(checksum, ".pdf")
        self.assertEqual(path.name, f"{checksum}.pdf")
        self.assertEqual(path.parent.name, checksum[:2])
        self.assertEqual(path.parent.parent, storage.STORAGE_DIR)

    def test_suffix_is_optional(self):
        """不带后缀时文件名只有校验和。"""
        path = storage.official_path("abcd1234")
        self.assertEqual(path.name, "abcd1234")

    def test_empty_checksum_rejected(self):
        """空校验和没有位置可言 —— 直接报错，不生成怪路径。"""
        with self.assertRaises(ValueError):
            storage.official_path("")

    def test_is_official_distinguishes_temp_from_storage(self):
        """正式区之外一律不是正式文件。"""
        inside = storage.official_path("ff00" + "0" * 60)
        self.assertTrue(storage.is_official(inside))
        self.assertFalse(storage.is_official(Path(tempfile.gettempdir())))


class PromoteTest(unittest.TestCase):
    """把临时文件迁进正式区。"""

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)

    def _make_file(self, name: str, content: bytes) -> tuple[Path, str]:
        """建一个临时文件，返回它的路径与校验和。"""
        path = self.root / name
        path.write_bytes(content)
        return path, hashlib.sha256(content).hexdigest()

    def test_promote_moves_file_and_removes_source(self):
        """迁移后源文件消失，正式区出现内容相同的文件。"""
        source, checksum = self._make_file("a.pdf", b"hello world")
        target = storage.promote(source, checksum, ".pdf")

        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), b"hello world")
        self.assertFalse(source.exists())
        self.assertEqual(target.name, f"{checksum}.pdf")

    def test_same_content_twice_lands_on_one_file(self):
        """同一份内容上传两次，正式区只有一个文件。

        **这是这套存储的意义所在** —— 旧实现两次上传就是两个
        文件名带 upload_id 的独立文件，内容一模一样。
        """
        first, checksum = self._make_file("one.pdf", b"same bytes")
        second, _ = self._make_file("two.pdf", b"same bytes")

        target = storage.promote(first, checksum, ".pdf")
        again = storage.promote(second, checksum, ".pdf")

        self.assertEqual(target, again)
        self.assertEqual(len(list(target.parent.glob("*.pdf"))), 1)
        # 第二份临时文件也被清掉，不留副本。
        self.assertFalse(second.exists())

    def test_discard_refuses_official_files(self):
        """正式区的文件不会被 `discard` 删掉。"""
        source, checksum = self._make_file("b.pdf", b"keep me")
        target = storage.promote(source, checksum, ".pdf")

        self.assertFalse(storage.discard(target))
        self.assertTrue(target.exists())
        # 收尾 —— 这个文件是本次测试建的，删掉属于任务内清理。
        target.unlink()

    def test_cleanup_tree_refuses_official_directory(self):
        """正式区的目录树不会被 `cleanup_tree` 清掉。"""
        storage.STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        storage.cleanup_tree(storage.STORAGE_DIR)
        self.assertTrue(storage.STORAGE_DIR.exists())


if __name__ == "__main__":
    unittest.main()
