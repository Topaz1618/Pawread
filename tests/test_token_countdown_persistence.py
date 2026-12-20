"""A 版倒计时（templates/token.html 内联脚本）的持久化验证。

用 Node 执行模板里的真实内联脚本片段：
- 首次加载时把「初始秒数」换算成截止时间写入 localStorage。
- 刷新时按已保存的截止时间恢复，而不是回到初始秒数。
- localStorage 不可用时退化为本次会话计时，不抛错。

运行：python3 -m pytest tests/test_token_countdown_persistence.py
需要本机安装 node；没有 node 时跳过。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKEN_TEMPLATE = ROOT / "templates" / "token.html"

HARNESS = r"""
const fs = require('node:fs');
const assert = require('node:assert/strict');

const inline = fs.readFileSync(process.argv[2], 'utf8');

const store = new Map();
const localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
const elements = {};
const noop = () => {};
function makeElement(id) {
  const el = { id, textContent: '', style: {}, width: 0, height: 0,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    addEventListener() {}, appendChild() {},
    getContext: () => new Proxy({}, { get: () => noop }),
    remove() {} };
  elements[id] = el;
  return el;
}
for (const id of ['cdHours', 'cdMinutes', 'cdSeconds', 'confettiCanvas',
                  'shockwaveLayer', 'claimBeforeState', 'claimAfterState',
                  'claimExpiredState', 'claimBtn', 'bookScroller',
                  'scrollLeftBtn', 'scrollRightBtn', 'pawreadUserSlot',
                  'pawreadUserMenuTemplate', 'userMenuButton',
                  'userMenuPicture', 'userMenuInitial', 'userMenuEmail',
                  'userMenu']) makeElement(id);
const document = {
  body: { contains: () => true },
  getElementById: (id) => elements[id] || null,
  createElement: (tag) => makeElement(tag + '-' + Math.random()),
  querySelectorAll: () => [],
  querySelector: () => null,
  addEventListener() {},
};

// 内联脚本是一个 IIFE，remainingSeconds 在它内部。把最后一行改成
// 先导出剩余秒数再结束，这样能拿到脚本计算后的值。
const instrumented = inline.replace(/\}\)\(\);\s*$/,
  'window.__remainingSeconds = remainingSeconds;\n})();');
if (instrumented === inline) throw new Error('failed to instrument inline script');
const run = new Function('localStorage', 'document', 'window',
  instrumented + '\nreturn window.__remainingSeconds;');

// 真 setInterval 会让 node 进程永不退出；倒计时步进不是本测试的验证对象。
globalThis.setInterval = () => 1;
globalThis.requestAnimationFrame = () => 0;
const window = {
  innerWidth: 800, innerHeight: 600, addEventListener() {},
  requestAnimationFrame: () => 0, cancelAnimationFrame() {},
};
// 截止时间由 welcome.js 首次开始时写入，这里先预置一个 A 组截止时间。
localStorage.setItem('pawread:welcome:claim', JSON.stringify({
  countdown_variant: 'A', countdown_expires_at: Date.now() + 3600 * 1000,
}));
const first = run(localStorage, document, window);
const saved = JSON.parse(localStorage.getItem('pawread:welcome:claim'));
assert.ok(saved.countdown_expires_at > 0, 'deadline missing');
assert.ok(first <= 3600 && first >= 3599,
          'first load should show the stored hour, got ' + first);

// 模拟 100 秒后刷新：截止时间不变，剩余秒数应减少约 100。
saved.countdown_expires_at = Date.now() + 100 * 1000;
localStorage.setItem('pawread:welcome:claim', JSON.stringify(saved));
const afterRefresh = run(localStorage, document, window);
assert.ok(afterRefresh <= 101 && afterRefresh >= 99,
          'refresh should resume from deadline, got ' + afterRefresh);

// 回归：localStorage 里留着一个已经过去的截止时间时，刷新不能再获得时间，
// 必须保持 0 并进入过期态，而不是重开一个窗口（这是之前漏掉的漏洞）。
saved.countdown_expires_at = Date.now() - 60 * 1000;
localStorage.setItem('pawread:welcome:claim', JSON.stringify(saved));
const afterStaleDeadline = run(localStorage, document, window);
const kept = JSON.parse(localStorage.getItem('pawread:welcome:claim'));
assert.equal(afterStaleDeadline, 0,
             'stale deadline must not restart, got ' + afterStaleDeadline);
assert.equal(kept.countdown_expires_at, saved.countdown_expires_at,
             'stale deadline must be kept, not replaced');
assert.equal(kept.claim_state, 'expired',
             'stale deadline must persist expired state');

// localStorage 抛错时不能崩。
const brokenStorage = {
  getItem() { throw new Error('denied'); },
  setItem() { throw new Error('denied'); },
};
const resilient = run(brokenStorage, document, window);
assert.ok(resilient >= 0);

console.log('A_COUNTDOWN_OK', JSON.stringify({
  first_remaining: first,
  persisted_deadline: saved.countdown_expires_at > 0,
  after_refresh_remaining: afterRefresh,
  after_stale_deadline_remaining: afterStaleDeadline,
  stale_deadline_kept: kept.countdown_expires_at === saved.countdown_expires_at,
  stale_deadline_state: kept.claim_state,
  works_without_storage: resilient >= 0,
}));
"""


@unittest.skipUnless(shutil.which("node") or Path("/opt/homebrew/bin/node").exists(),
                     "Node 未安装")
class TokenCountdownPersistenceTest(unittest.TestCase):

    def _inline_countdown_script(self) -> str:
        """取出模板里设置倒计时的那段内联脚本。"""
        text = TOKEN_TEMPLATE.read_text(encoding="utf-8")
        blocks = re.findall(r"<script>(.*?)</script>", text, re.S)
        for block in blocks:
            if "countdownStorageKey" in block:
                return block
        self.fail("token.html 里找不到倒计时内联脚本")

    def test_variant_a_countdown_resumes_from_deadline(self):
        node = shutil.which("node") or "/opt/homebrew/bin/node"
        harness_path = ROOT / "tests" / "_token_countdown_harness.js"
        harness_path.write_text(HARNESS, encoding="utf-8")
        self.addCleanup(harness_path.unlink)
        inline_path = ROOT / "tests" / "_token_countdown_inline.js"
        inline_path.write_text(self._inline_countdown_script(), encoding="utf-8")
        self.addCleanup(inline_path.unlink)
        result = subprocess.run(
            [node, str(harness_path), str(inline_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload_line = result.stdout.split("A_COUNTDOWN_OK", 1)[1].strip().splitlines()[0]
        payload = json.loads(payload_line)
        self.assertTrue(payload["persisted_deadline"])
        self.assertTrue(payload["works_without_storage"])
        self.assertGreaterEqual(payload["after_refresh_remaining"], 99)
        self.assertLessEqual(payload["after_refresh_remaining"], 101)
        # 过期后不续期：保持 0，截止时间原样保留，并持久化 expired 状态。
        self.assertEqual(payload["after_stale_deadline_remaining"], 0)
        self.assertTrue(payload["stale_deadline_kept"])
        self.assertEqual(payload["stale_deadline_state"], "expired")


if __name__ == "__main__":
    unittest.main()
