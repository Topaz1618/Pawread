"""task5 前端契约的测试。

**测什么**：
`static/js/task5.js` 是真实后端的前端适配层。它绑定的
后端状态、接口路径、以及「没有任务就不渲染任务区」这条规则，
一旦对不上，页面上就会出现按钮点不动、状态显示错、
空页面还挂着任务区这类问题。

这些是静态检查 —— 读脚本源码，核对它引用的状态与接口
和后端实际提供的一致。

运行：

```bash
python3 -m pytest tests/test_task5_frontend.py -v
```
"""

import re
import unittest
from pathlib import Path

#: task5 前端脚本路径。
TASK5_JS = (Path(__file__).resolve().parent.parent
            / "static" / "js" / "task5.js")

#: task5 模板路径。
#:
#: **产品首页已经换成 task5 这一版设计** —— 模板落在
#: `templates_pawread/home.html`（走 Tornado 渲染），
#: `templates/task5.html` 只是设计原稿，仓库不跟踪。
TASK5_HTML = (Path(__file__).resolve().parent.parent
               / "templates_pawread" / "home.html")

#: 后端状态定义 —— 状态机的权威来源。
TASK_STATE_PY = (Path(__file__).resolve().parent.parent
                  / "pawread" / "web" / "task_state.py")


def read_script() -> str:
    """读 task5.js 源码。

    Returns:
        脚本文本。
    """
    return TASK5_JS.read_text(encoding="utf-8")


def strip_js_comments(text: str) -> str:
    """去掉 JavaScript 里的注释。

    **检查「有没有真的调用某个函数」时必须去注释** ——
    注释里提到 `window.confirm` 是说明为什么不用它，
    不是调用它。

    Args:
        text: 脚本文本。

    Returns:
        去掉注释后的文本。
    """
    without_block = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return re.sub(r"//[^\n]*", " ", without_block)


class Task5StateContractTest(unittest.TestCase):
    """前端覆盖的后端状态。"""

    def setUp(self):
        """读脚本与后端状态定义。

        Returns:
            无。
        """
        self.script = read_script()
        backend = TASK_STATE_PY.read_text(encoding="utf-8")
        # 状态现在定义在 `TaskState` 枚举里（`    PENDING = "pending"`），
        # 旧的 `STATE_XXX = "xxx"` 别名可能还在。两种写法都认。
        self.backend_states = set(re.findall(
            r'^STATE_[A-Z_]+\s*=\s*"([a-z_]+)"', backend, re.M))
        enum_body = re.search(
            r"class TaskState\(.*?\):(.*?)\n    @property", backend, re.S)
        if enum_body:
            self.backend_states |= set(re.findall(
                r'^    [A-Z_]+ = "([a-z_]+)"', enum_body.group(1), re.M))

    def test_backend_states_all_handled(self):
        """后端的每个状态前端都有样式。

        **后端加状态，前端不加，这里就挂** ——
        页面上的状态图标会退回默认的「排队中」。
        """
        style_block = re.search(
            r"const STATE_STYLE = \{(.*?)\n  \};", self.script, re.S)
        self.assertIsNotNone(style_block, "task5.js 里没找到 STATE_STYLE")
        handled = set(re.findall(r"^\s{4}([a-z_]+):\s*\{", style_block.group(1),
                                  re.M))
        missing = self.backend_states - handled
        self.assertFalse(missing, f"前端没处理这些状态：{sorted(missing)}")

    def test_no_unknown_states_declared(self):
        """前端不声明后端没有的状态。

        **写了不存在的状态就是死代码** ——
        永远不会命中，但读代码的人会以为它有效。
        """
        style_block = re.search(
            r"const STATE_STYLE = \{(.*?)\n  \};", self.script, re.S)
        self.assertIsNotNone(style_block)
        declared = set(re.findall(r"^\s{4}([a-z_]+):\s*\{", style_block.group(1),
                                  re.M))
        unknown = declared - self.backend_states
        self.assertFalse(unknown, f"前端声明了后端没有的状态：{sorted(unknown)}")

    def test_every_state_has_a_group(self):
        """每个状态都归到一个筛选分组。

        **漏了分组就是任务永远不出现在任何筛选里** ——
        用户按「处理中」「已完成」都看不到它。
        """
        style_block = re.search(
            r"const STATE_STYLE = \{(.*?)\n  \};", self.script, re.S)
        self.assertIsNotNone(style_block)
        body = style_block.group(1)
        blocks = re.findall(r"^\s{4}([a-z_]+):\s*\{(.*?)\n    \},",
                            body, re.M | re.S)
        self.assertTrue(blocks, "没解析出状态块")
        for name, content in blocks:
            self.assertIn("group:", content, f"状态 {name} 没有分组")


class Task5EndpointContractTest(unittest.TestCase):
    """前端调用的后端接口。"""

    def setUp(self):
        """读脚本。

        Returns:
            无。
        """
        self.script = read_script()

    def test_job_action_endpoints_exist(self):
        """任务动作用的接口路径后端都有。

        **接口路径写错不会立刻报错** ——
        只有用户点了按钮才会看到 404。
        """
        api_py = (Path(__file__).resolve().parent.parent
                  / "pawread" / "web" / "api.py")
        backend = api_py.read_text(encoding="utf-8")
        routes = set(re.findall(r"/api/jobs/<task_id>/(\w+)", backend))
        used = set(re.findall(r"postJobAction\(\s*\w+\s*,\s*'(\w+)'", self.script))
        self.assertTrue(used, "没解析出前端调用的任务动作")
        missing = used - routes
        self.assertFalse(missing, f"前端调了后端没有的动作：{sorted(missing)}")

    def test_ingest_and_upload_endpoints_exist(self):
        """提交与上传用的接口路径后端都有。"""
        api_py = (Path(__file__).resolve().parent.parent
                  / "pawread" / "web" / "api.py")
        backend = api_py.read_text(encoding="utf-8")
        for path in ("/api/ingest", "/api/tasks/upload", "/api/upload/init",
                     "/api/upload/chunk", "/api/upload/complete",
                     "/api/tasks/<task_id>/upload-failed"):
            self.assertIn(path, backend, f"后端没有 {path}")
            self.assertIn(path.split("<task_id>")[0], self.script,
                          f"前端没调用 {path}")


class Task5TaskSectionVisibilityTest(unittest.TestCase):
    """没有任务时不渲染任务区。"""

    def setUp(self):
        """读脚本与模板。

        Returns:
            无。
        """
        self.script = read_script()
        self.template = TASK5_HTML.read_text(encoding="utf-8")

    def test_template_task_section_starts_hidden(self):
        """模板里任务区默认带 `hidden`。

        **JS 加载前那一瞬间不该看到任务区** ——
        没有任务时先闪一下空壳再消失。
        """
        match = re.search(r'<section id="taskSection"[^>]*>', self.template)
        self.assertIsNotNone(match, "模板里没找到 taskSection")
        self.assertIn("hidden", match.group(0),
                      "taskSection 初始应带 hidden 类")

    def test_script_hides_section_when_no_tasks(self):
        """脚本在没有任务时隐藏整个任务区。"""
        self.assertIn("taskSection", self.script,
                      "task5.js 里没引用 taskSection")
        self.assertIn("classList.add('hidden')", self.script,
                      "task5.js 里没有隐藏任务区的逻辑")

    def test_script_shows_section_when_tasks_exist(self):
        """有任务时任务区要显示出来。"""
        self.assertIn("classList.remove('hidden')", self.script,
                      "task5.js 里没有显示任务区的逻辑")

    def test_any_state_counts_as_a_task(self):
        """失败与已中止的任务也算任务。

        **统计口径必须是「任务总数」而不是「处理中的任务数」** ——
        失败的任务如果被排除，用户刷新页面就看不到它了。
        """
        match = re.search(
            r"function countGroups\(\)\s*\{(.*?)\n  \}", self.script, re.S)
        self.assertIsNotNone(match, "没找到 countGroups")
        body = match.group(1)
        self.assertIn("all", body, "countGroups 没有统计任务总数")
        # 统计基数是任务总数，不是某个状态子集。
        self.assertRegex(body, r"all:\s*tasks\.size",
                         "任务总数应直接取 tasks.size")

    def test_failed_and_cancelled_are_counted(self):
        """失败与已中止的任务计入任务总数。"""
        match = re.search(
            r"function countGroups\(\)\s*\{(.*?)\n  \}", self.script, re.S)
        self.assertIsNotNone(match)
        body = match.group(1)
        self.assertIn("tasks.forEach", body, "countGroups 没有遍历任务")
        # 分组统计基于全部任务，不排除失败状态。
        self.assertNotRegex(body, r"state\s*!==\s*'failed'",
                            "countGroups 不该排除失败的任务")


class Task5UploadContractTest(unittest.TestCase):
    """上传流程与后端常量一致。"""

    def setUp(self):
        """读脚本。

        Returns:
            无。
        """
        self.script = read_script()

    def test_allowed_extensions_match_backend(self):
        """前端允许的扩展名与后端一致。"""
        from pawread.web.upload import ALLOWED_EXTENSIONS

        match = re.search(r"const ALLOWED_EXTENSIONS = \[(.*?)\];",
                          self.script, re.S)
        self.assertIsNotNone(match, "没找到前端 ALLOWED_EXTENSIONS")
        frontend = set(re.findall(r"'(\.[a-z0-9]+)'", match.group(1)))
        self.assertTrue(frontend, "没解析出前端扩展名")
        self.assertEqual(frontend, set(ALLOWED_EXTENSIONS),
                         "前后端允许的扩展名不一致")

    def test_max_file_bytes_match_backend(self):
        """前端单文件上限与后端一致。"""
        from pawread.web.upload import MAX_UPLOAD_BYTES

        frontend_match = re.search(
            r"const MAX_FILE_BYTES = (\d+) \* 1024 \* 1024", self.script)
        self.assertIsNotNone(frontend_match, "没找到前端 MAX_FILE_BYTES")
        self.assertEqual(int(frontend_match.group(1)) * 1024 * 1024,
                         MAX_UPLOAD_BYTES, "前后端单文件上限不一致")

    def test_max_files_match_backend(self):
        """前端一次上传文件数上限与后端一致。"""
        from pawread.web.upload import MAX_UPLOAD_FILES

        frontend_match = re.search(r"const MAX_FILES = (\d+);", self.script)
        self.assertIsNotNone(frontend_match, "没找到前端 MAX_FILES")
        self.assertEqual(int(frontend_match.group(1)), MAX_UPLOAD_FILES,
                         "前后端一次上传文件数上限不一致")

    def test_resume_uses_received_slices(self):
        """上传用后端返回的 `received_slices` 跳过已收到的片。

        **断点续传靠这个** —— 传过的片不重传。
        """
        self.assertIn("received_slices", self.script,
                      "上传流程没有用 received_slices")


class Task5NoMockDataTest(unittest.TestCase):
    """页面上不能留假数据。"""

    def setUp(self):
        """读模板。

        Returns:
            无。
        """
        self.template = TASK5_HTML.read_text(encoding="utf-8")

    def test_no_hardcoded_mock_tasks(self):
        """模板里没有写死的假任务。"""
        self.assertNotRegex(
            self.template, r"task_id:\s*'task-[0-9a-f]{8}",
            "模板里还有写死的假任务 —— 真实任务由 /api/jobs 推送")

    def test_no_inline_behaviour_script(self):
        """模板不再带内联的行为脚本。

        **行为全在 `static/js/task5.js` 里** —— 模板只管
        结构与样式。`<head>` 里那段 Tailwind 配置是设计
        令牌，不算行为脚本。

        判据：`<body>` 之后不能有内联 `<script>`。
        """
        body_start = self.template.find("<body")
        self.assertNotEqual(body_start, -1, "模板里没找到 body")
        body = self.template[body_start:]
        without_src = re.sub(r"<script[^>]*\bsrc=[^>]*>\s*</script>", "", body)
        self.assertNotRegex(without_src, r"<script(?![^>]*\bsrc=)",
                            "body 里还有内联脚本 —— 行为应该在 task5.js 里")

    def test_loads_real_dependencies(self):
        """模板引入了真实的后端脚本。"""
        for src in ("/static/js/common.js", "/static/js/i18n.js",
                    "/static/js/task5.js"):
            self.assertIn(src, self.template, f"模板没有引入 {src}")


class Task5HeaderTest(unittest.TestCase):
    """顶栏的结构与样式。

    **顶栏是设计定稿的** —— 视觉细节都写在 class 里，
    换掉任何一个 class 都会让页面和设计稿对不上。
    这个测试把顶栏的关键结构锁住。
    """

    def setUp(self):
        """读模板。

        Returns:
            无。
        """
        self.template = TASK5_HTML.read_text(encoding="utf-8")
        match = re.search(r"<header\b.*?</header>", self.template, re.S)
        self.assertIsNotNone(match, "模板里没找到 header")
        self.header = match.group(0)

    def test_header_exists(self):
        """顶栏在。"""
        self.assertIn("<header", self.template)

    def test_header_has_language_dropdown(self):
        """顶栏带「界面语言」下拉框（带国旗）。"""
        for element_id in ("headerLangDropdown", "headerLangTrigger",
                           "headerLangFlag", "headerLangLabel",
                           "headerLangChevron", "headerLangMenu",
                           "headerLangOptions"):
            self.assertIn(f'id="{element_id}"', self.header,
                          f"顶栏缺少 {element_id}")
            self.assertIn(element_id, read_script(),
                          f"task5.js 没有处理 {element_id}")

    def test_header_shows_flag_svg(self):
        """语言按钮里内嵌国旗 SVG。"""
        self.assertIn("<svg viewBox=\"0 0 24 18\"", self.header,
                      "顶栏语言按钮里没有国旗 SVG")

    def test_header_logo_mark(self):
        """左侧 logo 是圆形白底加图标加文字。"""
        self.assertIn('w-9 h-9 rounded-full bg-white border border-pink-100/80',
                      self.header, "顶栏 logo 的样式被改了")
        self.assertIn(">Pawread</span>", self.header, "顶栏缺少 Pawread 文字")

    def test_header_nav_has_active_underline(self):
        """当前页的导航项下面有黑色下划线。"""
        self.assertRegex(self.header,
                         r'absolute left-0 right-0 -bottom-0\.5 h-\[2px\] '
                         r'rounded-full bg-\[#000000\]',
                         "顶栏当前页导航项的下划线被改了")

    def test_header_has_no_text_only_language_buttons(self):
        """顶栏不能用「中 / EN / ES / DE」文字按钮当语言切换。

        **设计稿用的是带国旗的下拉框** —— 文字按钮是
        另一套做法，不能混着用。
        """
        self.assertNotIn('id="langSwitch"', self.header,
                         "顶栏不该有 langSwitch 文字语言按钮")
        self.assertNotRegex(self.header, r'data-lang="(cn|en|es|de)"',
                            "顶栏不该有 data-lang 文字语言按钮")

    def test_login_link_present(self):
        """顶栏右侧有「登录」链接。"""
        self.assertIn('href="/login?next=/"', self.header)

    def test_header_is_fixed_and_translucent(self):
        """顶栏固定在顶部，半透明白底加底边线。"""
        self.assertIn("fixed top-0 w-full z-50", self.header)
        self.assertRegex(self.header, r"bg-white/\d+ backdrop-blur-xl "
                                     r"border-b border-pink-100/50",
                         "顶栏的半透明底色与底边线被改了")

    def test_header_text_is_internationalized(self):
        """顶栏的文字走 i18n。

        **顶栏写死中文就切不了语言** —— 换语言后
        导航还是中文。
        """
        for key in ("t5.navGenerate", "t5.navLibrary", "t5.navAllNotes",
                    "t5.headerLangTitle", "t5.login"):
            self.assertIn(f'data-i18n="{key}"', self.header,
                          f"顶栏缺少 {key} 的 i18n 绑定")

    def test_header_starts_in_english(self):
        """顶栏默认显示英语。

        **默认语言是英语** —— 首屏不能闪一下中文。
        """
        self.assertIn('id="headerLangLabel" class="hidden sm:inline">English',
                      self.header, "顶栏语言按钮默认不是 English")
        # 初始国旗是英国旗。
        flag = re.search(r'id="headerLangFlag".*?</svg>', self.header, re.S)
        self.assertIsNotNone(flag, "没找到顶栏国旗")
        self.assertIn("#3C3B6E", flag.group(0),
                      "顶栏初始国旗不是英国旗")

    def test_no_hardcoded_chinese_in_header(self):
        """顶栏没有写死的中文。

        **写死就切不了语言** —— 换语言后顶栏还是中文。
        """
        text = re.sub(r"<!--.*?-->", " ", self.header, flags=re.S)
        chinese = re.findall(r"[\u4e00-\u9fff]+", text)
        self.assertFalse(chinese, f"顶栏还有写死的中文：{chinese}")

    def test_no_hardcoded_chinese_in_footer(self):
        """页脚没有写死的中文。"""
        match = re.search(r"<footer\b.*?</footer>", self.template, re.S)
        self.assertIsNotNone(match, "模板里没找到 footer")
        text = re.sub(r"<!--.*?-->", " ", match.group(0), flags=re.S)
        chinese = re.findall(r"[\u4e00-\u9fff]+", text)
        self.assertFalse(chinese, f"页脚还有写死的中文：{chinese}")

    def test_footer_text_is_internationalized(self):
        """页脚的文字都绑了 i18n。"""
        match = re.search(r"<footer\b.*?</footer>", self.template, re.S)
        self.assertIsNotNone(match)
        for key in ("t5.footerAbout", "t5.footerStatus", "t5.footerProduct",
                    "t5.footerLibrary", "t5.footerReader", "t5.footerGuide",
                    "t5.footerUpload", "t5.footerTasks", "t5.footerReuse",
                    "t5.footerLegal", "t5.footerPrivacy", "t5.footerTerms",
                    "t5.footerFaq", "t5.footerPrivacyNote"):
            self.assertIn(f'data-i18n="{key}"', match.group(0),
                          f"页脚缺少 {key} 的 i18n 绑定")


class Task5NoNativeDialogTest(unittest.TestCase):
    """不用浏览器原生弹窗。

    **原生 `window.confirm` 会打断整个页面的视觉** ——
    删除这类操作要用页面自己的 toast 提示做二次确认。
    """

    def setUp(self):
        """读脚本。

        Returns:
            无。
        """
        self.script = read_script()

    def test_no_window_confirm(self):
        """脚本里没有调用浏览器原生的 `window.confirm`。

        **注释里提到它不算** —— 要看的是有没有真的调用。
        """
        calls = strip_js_comments(read_script())
        self.assertNotIn("window.confirm", calls,
                         "不要用浏览器原生 confirm —— 用 toastConfirm")
        self.assertNotRegex(calls, r"(?<![.\w])confirm\s*\(",
                            "不要用浏览器原生 confirm —— 用 toastConfirm")

    def test_no_window_alert(self):
        """脚本里没有调用浏览器原生的 `window.alert`。"""
        calls = strip_js_comments(read_script())
        self.assertNotIn("window.alert", calls,
                         "不要用浏览器原生 alert —— 用 toast")
        self.assertNotRegex(calls, r"(?<![.\w])alert\s*\(",
                            "不要用浏览器原生 alert —— 用 toast")

    def test_delete_uses_toast_confirm(self):
        """删除动作走 `toastConfirm`。"""
        self.assertIn("toastConfirm", self.script,
                      "删除动作没有用 toastConfirm 做二次确认")
        self.assertIn("t5.toastConfirmDeleteOk", self.script,
                      "删除确认没有用到确认按钮文案")

    def test_common_js_provides_toast_confirm(self):
        """`common.js` 提供 `toastConfirm`。"""
        common = (Path(__file__).resolve().parent.parent
                  / "static" / "js" / "common.js")
        text = common.read_text(encoding="utf-8")
        self.assertIn("function toastConfirm", text,
                      "common.js 里没有 toastConfirm")
        self.assertIn("function toast", text)


if __name__ == "__main__":
    unittest.main()
