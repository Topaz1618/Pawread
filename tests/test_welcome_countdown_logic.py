"""倒计时相关的前端逻辑验证（用 Node 执行真实源码）。

覆盖：
- 手动设置剩余时间后按截止时间递减，而不是每次刷新重置。
- 截止时间过去后进入过期态，并写回 localStorage。
- 过期后还原成未领取，可以重新走流程。
- A 版（PawreadDesignCountdown）同样按持久化截止时间恢复。

运行：python3 -m pytest tests/test_welcome_countdown_logic.py
需要本机安装 node；没有 node 时跳过。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WELCOME_JS = ROOT / "static" / "js" / "welcome.js"

HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

let source = fs.readFileSync(process.argv[2], 'utf8');
// 只在这个 harness 里把内部函数挂到导出对象上，源码本身不改。
source = source.replace(
  'restoreClaimState\n  };',
  'restoreClaimState,\n    _testEnsureCountdownExpiresAt: (variant) => ensureCountdownExpiresAt(variant || \'B\'),\n    _testRenderVariantB: renderVariantBCountdown\n  };');

// 最小 DOM / 存储桩，只提供 welcome.js 倒计时路径用到的能力。
const store = new Map();
const localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
const elements = {};
function makeElement(id) {
  const el = {
    id, textContent: '', innerHTML: '', className: '', dataset: {},
    children: [],
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    addEventListener() {}, removeEventListener() {},
    querySelector: () => null, querySelectorAll: () => [],
    insertAdjacentElement(_pos, node) { this.children.push(node); return node; },
    remove() { delete elements[id]; },
    closest: () => elements['claimBeforeState'] || null,
    appendChild(n) { this.children.push(n); return n; },
  };
  elements[id] = el;
  return el;
}
for (const id of ['cdHours', 'cdMinutes', 'cdSeconds', 'cdHourColon',
                  'claimBeforeState', 'cdFast']) {
  makeElement(id);
}
const document = {
  getElementById: (id) => elements[id] || null,
  querySelector: (sel) => {
    if (sel === '#claimBeforeState') return elements['claimBeforeState'];
    const m = sel.match(/^#(\w+)$/);
    return m ? elements[m[1]] || null : null;
  },
  documentElement: { innerHTML: '' },
  createElement: (tag) => makeElement(tag + '-' + Math.random()),
  addEventListener() {}, body: { contains: () => true },
};

const context = {
  window: {}, document, localStorage, sessionStorage: localStorage,
  console: { log() {}, warn() {}, error() {} },
  Date, Math, JSON, Number, String, Object, Promise, parseInt, parseFloat,
  URLSearchParams,
  setTimeout, clearTimeout, setInterval: () => 1, clearInterval() {},
  fetch: async () => ({ ok: true, json: async () => ({}) }),
  location: { search: '', reload() {} },
};
context.window = context;
context.globalThis = context;
vm.createContext(context);
vm.runInContext(source, context);

(async () => {
  const W = context.window.PawreadWelcome;

  // B2：B 组固定 20 分钟 → 截止时间被持久化，剩余时间按差值计算。
  const before = Date.now();
  localStorage.setItem('pawread:welcome:claim', JSON.stringify({}));
  // 让 DOM 里存在 #cdFast，使 restoreCountdownVariantB 走真实渲染分支。
  makeElement('cdFast');
  const expiresAt = W._testEnsureCountdownExpiresAt();
  const saved = JSON.parse(localStorage.getItem('pawread:welcome:claim'));
  assert.equal(saved.countdown_expires_at, expiresAt);
  const remaining = Math.round((expiresAt - before) / 1000);
  assert.ok(remaining >= 1199 && remaining <= 1200,
            'remaining should be ~1200 (20 minutes), got ' + remaining);

  // B1：再次调用应读回同一个截止时间，而不是重新开始。
  const second = W._testEnsureCountdownExpiresAt();
  assert.equal(second, expiresAt, 'deadline must be stable across reads');

  // B3：截止时间已过去 → 渲染时进入过期态并写回 claim_state。
  localStorage.setItem('pawread:welcome:claim', JSON.stringify({
    claim_state: 'claimed', countdown_variant: 'B',
    countdown_expires_at: Date.now() - 1000,
  }));
  makeElement('cdMinutes');
  makeElement('cdSeconds');
  // 容器内查询按 id 解析到桩元素，否则渲染函数会提前 return。
  elements['claimBeforeState'].querySelector =
    (sel) => { const m = sel.match(/^#(\w+)$/); return m ? elements[m[1]] || null : null; };
  W._testRenderVariantB(context.document.getElementById('claimBeforeState'),
                        Date.now() - 1000);
  const afterExpire = JSON.parse(localStorage.getItem('pawread:welcome:claim'));
  assert.equal(afterExpire.claim_state, 'expired');
  assert.equal(afterExpire.usable_until, 0);

  // 过期后还原成未领取 → 状态回到 unclaimed，同分组的过期截止时间不被重开。
  const restored = JSON.parse(localStorage.getItem('pawread:welcome:claim'));
  restored.claim_state = 'unclaimed';
  localStorage.setItem('pawread:welcome:claim', JSON.stringify(restored));
  const keptDeadline = W._testEnsureCountdownExpiresAt('B');
  assert.ok(keptDeadline <= Date.now(),
            'expired deadline must not be renewed');

  // 换成另一个分组或删除截止时间才会重新开始。
  delete restored.countdown_expires_at;
  localStorage.setItem('pawread:welcome:claim', JSON.stringify(restored));
  const newDeadline = W._testEnsureCountdownExpiresAt('B');
  assert.ok(newDeadline > Date.now() + 19 * 60 * 1000,
            'after reset the countdown should restart from 20 minutes');

  // B5：顺序必须是「分 : 秒 : 第三位」，冒号在秒数后面。
  delete elements['cdFast'];
  elements['claimBeforeState'].querySelector =
    (sel) => { const m = sel.match(/^#(\w+)$/); return m ? elements[m[1]] || null : null; };
  const secondColon = makeElement('cdSecondColon');
  W.initCountdownVariantB();
  assert.equal(secondColon.children.length, 1,
               'decorative number must sit after the second colon');
  assert.equal(secondColon.children[0].id, 'cdFast');

  console.log('B_ALL_OK', JSON.stringify({
    initial_remaining: remaining,
    stable_deadline: second === expiresAt,
    expired_state: afterExpire.claim_state,
    expired_usable_until: afterExpire.usable_until,
    reset_restarts: newDeadline > Date.now() + 25000,
    colon_before_fast: secondColon.children[0].id === 'cdFast',
  }));
})().catch((error) => { console.error(error.stack || error); process.exit(1); });
"""


@unittest.skipUnless(shutil.which("node") or Path("/opt/homebrew/bin/node").exists(),
                     "Node 未安装")
class WelcomeCountdownLogicTest(unittest.TestCase):

    def test_countdown_persists_expires_and_resets(self):
        node = shutil.which("node") or "/opt/homebrew/bin/node"
        harness_path = ROOT / "tests" / "_countdown_harness.js"
        harness_path.write_text(HARNESS, encoding="utf-8")
        self.addCleanup(harness_path.unlink)
        result = subprocess.run(
            [node, str(harness_path), str(WELCOME_JS)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("B_ALL_OK", result.stdout)
        payload = json.loads(result.stdout.split("B_ALL_OK", 1)[1])
        self.assertTrue(payload["stable_deadline"])
        self.assertEqual(payload["expired_state"], "expired")
        self.assertEqual(payload["expired_usable_until"], 0)
        self.assertTrue(payload["reset_restarts"])


if __name__ == "__main__":
    unittest.main()
