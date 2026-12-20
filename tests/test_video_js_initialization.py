"""video.js 初始化顺序与按钮绑定的静态回归测试。

**为什么需要这组测试**：`renderSegments()` 在脚本启动时就会被调用，
它读到的 `activeCard` / `segmentRenderTimer` 等顶层 `let` 一旦声明在
调用点之后，就落在暂时性死区里，页面直接抛 ReferenceError。脚本
中断后右侧笔记面板仍是设计稿里的假内容，三个按钮也都绑不上。

**测什么**：
- 所有在启动阶段被函数读取的顶层状态变量，声明行早于首次调用点；
- 同一个变量没有重复声明（修复 TDZ 时很容易留下旧声明）；
- 右侧笔记面板由 `renderNote()` 真正替换，并且脚本末尾会调用 `loadNote()`；
- Reset 按钮有事件绑定；
- 可用的 Node 运行时能成功执行 `node --check`。

运行：

```bash
python3 -m pytest tests/test_video_js_initialization.py -v
```
"""

import re
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
VIDEO_JS = ROOT / "static" / "js" / "video.js"
VIDEO_TEMPLATE = ROOT / "templates" / "video.html"
VIDEO_HANDLER = ROOT / "pawread" / "web" / "handlers.py"


class VideoJsInitializationTest(unittest.TestCase):
    """防止 video.js 再次在启动时崩溃。"""

    @classmethod
    def setUpClass(cls):
        cls.source = VIDEO_JS.read_text(encoding="utf-8")
        cls.lines = cls.source.splitlines()
        cls.template = VIDEO_TEMPLATE.read_text(encoding="utf-8")
        cls.handler = VIDEO_HANDLER.read_text(encoding="utf-8")

    def declaration_line(self, keyword, name):
        """返回顶层变量的声明行号（1 开始，找不到返回 None）。"""
        pattern = re.compile(
            rf"^  {keyword}\s+{re.escape(name)}\b", re.MULTILINE)
        matches = list(pattern.finditer(self.source))
        if not matches:
            return None
        return self.source.count("\n", 0, matches[0].start()) + 1

    def first_call_line(self, name):
        """返回调用语句的第一处行号（允许分支缩进）。"""
        pattern = re.compile(rf"^\s+{re.escape(name)}\(", re.MULTILINE)
        match = pattern.search(self.source)
        if not match:
            return None
        return self.source.count("\n", 0, match.start()) + 1

    def assert_declared_before_startup(self, keyword, name,
                                       call_name="renderSegments"):
        """断言变量在启动调用之前声明，且只有一处声明。"""
        declarations = list(re.finditer(
            rf"^  {keyword}\s+{re.escape(name)}\b",
            self.source, re.MULTILINE))
        self.assertEqual(len(declarations), 1,
                         f"{name} 必须且只能声明一次")
        declaration_line = self.source.count("\n", 0, declarations[0].start()) + 1
        call_line = self.first_call_line(call_name)
        self.assertIsNotNone(call_line, f"找不到 {call_name} 的顶层调用")
        self.assertLess(declaration_line, call_line,
                        f"{name} 在 {call_name} 之后声明会触发 TDZ")

    def test_segment_state_declared_before_render_segments_call(self):
        """字幕渲染读到的状态全部在首次渲染前声明。"""
        for keyword, name in (
            ("const", "cards"),
            ("let", "followLatest"),
            ("let", "expectedScrollTop"),
            ("let", "locateUntil"),
            ("let", "activeCard"),
            ("let", "segmentRenderTimer"),
            ("const", "segmentQueue"),
            ("let", "segmentTimer"),
            ("const", "stageCard"),
            ("let", "stage2Value"),
            ("let", "stage3Value"),
            ("let", "lastJobState"),
            ("let", "currentNoteMarkdown"),
            ("let", "growFrame"),
            ("const", "noteChunksByTask"),
            ("let", "noteFrame"),
            ("let", "watchedTaskId"),
            ("let", "currentNoteId"),
            ("let", "currentTaskId"),
        ):
            with self.subTest(variable=name):
                self.assert_declared_before_startup(keyword, name)

    def test_no_duplicate_segment_render_timer_declaration(self):
        """旧位置残留的 segmentRenderTimer 声明必须删掉。"""
        for name in ("activeCard", "segmentRenderTimer", "growFrame",
                     "noteChunksByTask", "currentNoteId", "currentTaskId"):
            with self.subTest(variable=name):
                declarations = list(re.finditer(
                    rf"^  (?:let|const)\s+{name}\b",
                    self.source, re.MULTILINE))
                self.assertEqual(len(declarations), 1)

    def test_note_panel_is_replaced_with_real_data(self):
        """右侧面板由 renderNote 写入真实笔记或空态。"""
        self.assertRegex(
            self.source,
            r"function\s+renderNote\s*\([^)]*\)\s*\{[\s\S]*?"
            r"notes\.dataset\.placeholder\s*=\s*['\"]0['\"]")
        self.assertIn("loadNote();", self.source)

    def test_action_buttons_have_listeners(self):
        """Reset 按钮仍要绑定。"""
        self.assertRegex(
            self.source,
            r"resetBtn\.addEventListener\(['\"]click['\"]")

    def test_template_has_user_dropdown_styles(self):
        """独立视频外壳要自带账号下拉菜单样式。"""
        for selector in (".user-dropdown-menu", ".user-dropdown-item",
                         ".user-dropdown-divider"):
            self.assertIn(selector, self.template)

    def test_template_loads_video_js(self):
        """页面处理器必须实际加载 video.js。"""
        self.assertIn("/static/js/video.js", self.handler)

    def test_node_syntax_check(self):
        """有 Node 时执行语法检查；没装 Node 就跳过。"""
        node = shutil.which("node") or shutil.which("nodejs")
        if not node:
            self.skipTest("Node 未安装")
        result = subprocess.run(
            [node, "--check", str(VIDEO_JS)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_mocked_dom_boot_binds_buttons_and_clears_placeholders(self):
        """有 Node 时用最小 DOM 跑一遍初始化，直接复现原报错。"""
        node = shutil.which("node") or shutil.which("nodejs")
        if not node:
            self.skipTest("Node 未安装")
        harness = r"""
const src = Buffer.from(process.argv[2], 'hex').toString('utf8');
const ids = ['panelNotes','panelTldr','subtitleHint','panelTranscript',
  'resetVideoStateBtn',
  'stageCard','metaDate','metaMedia','langTaskItems','langTriggerShort',
  'langTriggerStatus','langTriggerRing','langTriggerRingArc',
  'langTriggerDoneIcon','langTaskCount','toastHost','exportNoteBtn',
  'stage2Pct','stage2Bar','stage2Detail','stage3Pct','stage3Bar','stage3Detail',
  'copySubtitlesBtn','userMenuWrap','headerSignIn','userMenuButton',
  'userMenuAvatarImage','userMenuAvatarInitial','userMenuProfileLink',
  'userMenuProfileText','userMenuDropdownAvatarImage',
  'userMenuDropdownAvatarInitial'];
const listeners = {};
const makeElement = (id) => ({
  id, hidden: false, disabled: false, textContent: '', innerHTML: '',
  value: '', style: {}, dataset: {}, attrs: {},
  classList: {contains: () => false, toggle() {}, remove() {}, add() {}},
  addEventListener(name, fn) { listeners[id + ':' + name] = fn; this['on' + name] = fn; },
  querySelectorAll: () => [], querySelector: () => null,
  setAttribute(name, value) { this.attrs[name] = String(value); },
  getAttribute(name) { return this.attrs[name] ?? ''; }, closest() { return null; },
  appendChild() {}, remove() {}, focus() {}, blur() {}, play() {}, pause() {},
});
const nodes = {};
for (const id of ids) nodes[id] = makeElement(id);
nodes.userMenuProfileLink.attrs.href = '/profile';
const list = makeElement('subtitleList');
list.querySelectorAll = () => [];
nodes.panelTranscript.querySelector = () => list;
const player = makeElement('videoPlayer');
const playerCard = {
  querySelector: (selector) => selector === 'video' ? player : null,
  querySelectorAll: () => [], appendChild() {},
};
const snapshots = [];
global.subscribeJobs = (onSnapshot, onJob) => { snapshots.push(onSnapshot); };
global.window = {
  PAWREAD_VIDEO: {video: {mysql_id: 1, note_id: 0, notes: [], segments: [],
    created_time: '2026-12-13 10:00:00', file_bytes: 1, file_format: 'mp4',
    file_duration: 180}, segments: [], notes: [],
    user: {email: 'hangyan166@gmail.com', name: 'hangyan166@gmail.com', picture: ''},
    avatar: {initial: 'H', bg: '#fce7f3', fg: '#9d5b74'}},
  addEventListener() {}, PawreadI18n: null,
};
global.document = {
  getElementById: (id) => nodes[id] || null,
  querySelector: () => playerCard,
  createElement: () => makeElement('created'),
  addEventListener() {}, querySelectorAll: () => [],
};
global.location = {search: '', reload() {}};
global.performance = {now: () => 0};
global.requestAnimationFrame = (fn) => setTimeout(fn, 0);
global.setInterval = (fn) => { fn(); return 1; };
global.clearInterval = () => {};
global.fetch = async () => ({ok: false, status: 404,
  json: async () => ({}), text: async () => ''});
global.navigator = {};
global.URLSearchParams = URLSearchParams;
global.ResizeObserver = undefined;
global.toast = () => {};
global.tr = (key) => key;
global.pawreadLog = () => {};
try { new Function(src)(); } catch (error) {
  console.error('BOOT_FAIL', error && error.stack || error);
  process.exit(1);
}
(async () => {
  await nodes.resetVideoStateBtn.onclick();
  console.log('CLICK_OK',
    ['resetVideoStateBtn'].every((id) => listeners[id + ':click']) ? 1 : 0);
  console.log('PROFILE_HREF', nodes.userMenuProfileLink.getAttribute('href'));
  console.log('PROFILE_INITIAL', nodes.userMenuDropdownAvatarInitial.textContent);
  console.log('PROFILE_TEXT', nodes.userMenuProfileText.textContent);
  console.log('PANEL_PLACEHOLDER', nodes.panelNotes.dataset.placeholder);
  snapshots.forEach((onSnapshot) => onSnapshot([
    {task_id: 'task-en', video_id: 1, note_language: 'en', state: 'noting',
     progress: 99, stage3_progress: 100, stage2_progress: 99},
    {task_id: 'task-zh', video_id: 1, note_language: 'zh', state: 'transcribing',
     progress: 47, stage3_progress: 47, stage2_progress: 0},
  ]));
  console.log('PROGRESS_AFTER_SNAPSHOT', nodes.stage2Pct.textContent,
    nodes.stage3Pct.textContent);
  window.pawreadSelectNote(0, null, 'task-zh');
  console.log('PROGRESS_AFTER_SWITCH', nodes.stage2Pct.textContent,
    nodes.stage3Pct.textContent);
  window.pawreadSelectNote(0, null, 'task-en');
  console.log('PROGRESS_AFTER_SWITCH_BACK', nodes.stage2Pct.textContent,
    nodes.stage3Pct.textContent);
  // 桩环境里 requestAnimationFrame 由 setTimeout 模拟，会一直排下一次
  // 回调，事件循环永不空转结束。断言已经全部打印，显式退出即可。
  process.exit(0);
})();
"""
        import tempfile
        encoded = self.source.encode("utf-8").hex()
        with tempfile.TemporaryDirectory() as directory:
            script_path = Path(directory) / "video-dom-check.js"
            script_path.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                [node, str(script_path), encoded],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CLICK_OK 1", result.stdout)
        self.assertIn("PANEL_PLACEHOLDER 0", result.stdout)
        self.assertIn("PROGRESS_AFTER_SWITCH 47% 0%", result.stdout)
        self.assertIn("PROGRESS_AFTER_SWITCH_BACK 100% 99%", result.stdout)
        self.assertIn("PROFILE_HREF /profile", result.stdout)
        self.assertIn("PROFILE_INITIAL H", result.stdout)
        self.assertIn("PROFILE_TEXT hangyan166@gmail.com", result.stdout)


if __name__ == "__main__":
    unittest.main()
