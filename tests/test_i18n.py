"""国际化文案表的测试。

**测什么**：
- 每种语言都有完整的键集合 —— 缺一个键就回退到中文，
  这在页面上表现为「某个按钮还是上一个语言」。
- 每个语言块里的键**不串** —— 之前出过一次：四个语言的
  新键全插进了 `cn` 块里，后写的覆盖先写的，
  表现是所有语言都显示最后写入的那一种语言。

**怎么测**：直接解析 `static/js/i18n.js`，按语言切块，
比对键集合。

运行：

```bash
python3 -m pytest tests/test_i18n.py -v
```
"""

import re
import unittest
from pathlib import Path

#: i18n 文件路径。
I18N_PATH = (Path(__file__).resolve().parent.parent
             / "static" / "js" / "i18n.js")

#: 支持的语言。**7 种** —— 简体中文、英语、西班牙语、德语、
#: 日语、韩语、法语。
LANGUAGES = ("cn", "en", "es", "de", "ja", "ko", "fr")

#: 后端任务状态定义 —— 状态机的权威来源。
task_state_path = (Path(__file__).resolve().parent.parent
                   / "pawread" / "web" / "task_state.py")


def backend_states() -> set:
    """从 `task_state.py` 里解析出全部状态值。

    **两种写法都要认**：
    - `TaskState` 枚举成员：`    PENDING = "pending"`（当前写法）；
    - 旧的模块级常量：`STATE_PENDING = "pending"`（兼容别名，可能被删）。

    只解析枚举类体内部，避免把 `TaskStage` 的 `ACQUIRE = "acquire"`
    之类也当成任务状态。

    Returns:
        状态字符串集合。
    """
    text = task_state_path.read_text(encoding="utf-8")
    states = set(re.findall(r'^STATE_[A-Z_]+\s*=\s*"([a-z_]+)"', text, re.M))
    # 枚举类体：从 `class TaskState(` 到第一个 `@property` 之前，
    # 成员行是 4 空格缩进的 `NAME = "value"`。
    match = re.search(r"class TaskState\(.*?\):(.*?)\n    @property",
                      text, re.S)
    if match:
        states |= {value for _name, value in re.findall(
            r'^    ([A-Z_]+) = "([a-z_]+)"', match.group(1), re.M)}
    return states

#: 键名格式。
#:
#: **值的引号有两种** —— 单引号是常规写法；双引号用于值里
#: 带英文撇号的文案（法语的 `l'ouvrage`、`l'interface` 等）。
#: 两种都要认，否则法语块会被整段解析成空。
KEY_PATTERN = re.compile(
    r"^\s*'([a-zA-Z0-9_.]+)':\s*(?:'([^']*)'|\"([^\"]*)\"),?\s*$")


def parse_language_blocks() -> dict:
    """解析 i18n.js，按语言切块。

    **按语言的起始标记切** —— `    cn: {` 这样的一行。
    块内的键就是这一段里的所有 `'key': '...'`。

    Returns:
        `{语言: {键: 值}}` 字典。
    """
    text = I18N_PATH.read_text(encoding="utf-8")
    lines = text.splitlines()

    # 找每个语言的起始行号。
    starts = {}
    for index, line in enumerate(lines):
        match = re.match(r"^\s{4}([a-z]{2}):\s*\{\s*$", line)
        if match:
            starts[match.group(1)] = index
    assert starts, "i18n.js 里没找到语言块"

    # 按起始行号切成区间。
    ordered = sorted(starts.items(), key=lambda item: item[1])
    blocks = {}
    for position, (lang, begin) in enumerate(ordered):
        end = (ordered[position + 1][1] if position + 1 < len(ordered)
               else len(lines))
        entries = {}
        for line in lines[begin:end]:
            match = KEY_PATTERN.match(line)
            if match:
                # 两个捕获组分别对应单引号与双引号的值。
                value = match.group(2) if match.group(2) is not None else match.group(3)
                entries[match.group(1)] = value
        blocks[lang] = entries
    return blocks


class I18nStructureTest(unittest.TestCase):
    """文案表结构。"""

    def setUp(self):
        """解析文案表。

        Returns:
            无。
        """
        self.blocks = parse_language_blocks()

    def test_all_languages_present(self):
        """七种语言都在。"""
        for lang in LANGUAGES:
            self.assertIn(lang, self.blocks)

    def test_all_languages_have_same_keys(self):
        """每种语言的键集合完全一样。

        **缺键会静默回退到中文** —— 页面上表现为「某个按钮
        还是上一个语言」，很难排查。
        """
        reference = set(self.blocks["cn"].keys())
        self.assertTrue(reference, "cn 块不应为空")
        for lang in LANGUAGES[1:]:
            keys = set(self.blocks[lang].keys())
            missing = reference - keys
            extra = keys - reference
            self.assertFalse(missing, f"{lang} 缺少这些键：{sorted(missing)}")
            self.assertFalse(extra, f"{lang} 多出这些键：{sorted(extra)}")

    def test_new_feature_keys_exist(self):
        """新功能用到的键都在。"""
        required = {
            "ingest.stageAcquire", "ingest.stageNote", "ingest.confirmUse",
            "ingest.uploadBook", "ingest.confirmed", "ingest.noteLang",
            "upload.title", "upload.desc", "upload.file", "upload.visibility",
            "upload.private", "upload.public", "upload.noteLanguage",
            "upload.autoLanguage", "upload.start", "upload.preparing",
            "upload.sending", "upload.merging", "upload.done",
            "upload.failed", "upload.noFile",
            # 多文件上传
            "upload.dropHint", "upload.limits", "upload.waiting",
            "upload.badType", "upload.emptyFile", "upload.tooLarge",
            "upload.tooMany", "upload.allDone", "upload.partialDone",
        }
        for lang in LANGUAGES:
            keys = set(self.blocks[lang].keys())
            missing = required - keys
            self.assertFalse(missing, f"{lang} 缺少这些键：{sorted(missing)}")

    def test_values_are_distinct_per_language(self):
        """同一键在不同语言下是不同的文案。

        **这条是防止「键全插进同一个块」的护栏** ——
        之前四个语言的新键都插进了 `cn`，后写的覆盖先写的，
        结果所有语言都显示同一种语言。
        """
        sample_keys = ["ingest.uploadBook", "upload.title", "state.failed",
                       "ingest.stageAcquire"]
        for key in sample_keys:
            values = [self.blocks[lang].get(key) for lang in LANGUAGES]
            self.assertEqual(len(set(values)), len(values),
                             f"键 {key} 在不同语言下文案相同：{values}")

    def test_state_labels_present(self):
        """所有状态都有文案。

        **12 个状态一个都不能少** —— 少了就回退到中文，
        页面上表现为「这个任务卡显示的是中文状态」。
        """
        states = ["pending", "uploading", "searching", "downloading",
                  "verifying", "verified", "noting", "noted", "available",
                  "unavailable", "failed", "cancelled"]
        for lang in LANGUAGES:
            for state in states:
                self.assertIn(f"state.{state}", self.blocks[lang],
                              f"{lang} 缺少状态文案 state.{state}")

    def test_state_labels_match_backend_states(self):
        """文案表里的状态集合与后端状态机完全一致。

        **后端加状态，前端不加，这里就会挂** ——
        前端会拿 `STATE_STYLE[state]` 找不到的样式兜底，
        页面上的状态图标变成默认的「排队中」。
        """
        backend_state_values = backend_states()
        self.assertTrue(backend_state_values, "没从后端解析出状态常量")

        label_states = {
            key.split(".", 1)[1]
            for key in self.blocks["cn"]
            if key.startswith("state.")
        }
        self.assertEqual(
            backend_state_values - label_states, set(),
            f"后端有这些状态但前端没有文案："
            f"{sorted(backend_state_values - label_states)}")
        self.assertEqual(
            label_states - backend_state_values, set(),
            f"前端有这些文案但后端没有对应状态："
            f"{sorted(label_states - backend_state_values)}")

    def test_placeholder_variables_preserved(self):
        """插值变量在各语言下都保留。

        **变量名必须一致** —— 中文写 `{n}` 而英文漏了，
        英文界面就会显示字面量 `{n}`。
        """
        import re
        for key in ["ingest.count", "ingest.submitted", "upload.sending",
                    "upload.failed", "ingest.noteLang", "upload.badType",
                    "upload.tooLarge", "upload.allDone", "upload.partialDone",
                    "upload.tooMany"]:
            variables = {}
            for lang in LANGUAGES:
                text = self.blocks[lang].get(key, "")
                variables[lang] = set(re.findall(r"\{(\w+)\}", text))
            reference = variables["cn"]
            for lang in LANGUAGES[1:]:
                self.assertEqual(
                    variables[lang], reference,
                    f"键 {key} 在 {lang} 下的变量与中文不一致："
                    f"{variables[lang]} vs {reference}")

    def test_task5_keys_complete(self):
        """task5 首页用到的键四种语言都有。

        **task5.html 是一整页靠 `data-i18n` 驱动的** ——
        缺一个键就回退成中文，页面会半中半英。
        """
        required = {
            # 输入区
            "t5.badge", "t5.title", "t5.desc", "t5.ph", "t5.uploadBtn",
            "t5.formats", "t5.privacy", "t5.visibilityPrivate",
            "t5.visibilityPublic", "t5.noteLangLabel", "t5.langAuto",
            "t5.submit", "t5.countFiles", "t5.countChars", "t5.removeFile",
            "t5.dropHint",
            # 顶栏
            "t5.navGenerate", "t5.navLibrary", "t5.navAllNotes",
            "t5.headerLangTitle", "t5.login",
            # 页脚
            "t5.footerAbout", "t5.footerStatus", "t5.footerProduct",
            "t5.footerLibrary", "t5.footerReader", "t5.footerGuide",
            "t5.footerUpload", "t5.footerTasks", "t5.footerReuse",
            "t5.footerLegal", "t5.footerPrivacy", "t5.footerTerms",
            "t5.footerFaq", "t5.footerPrivacyNote",
            # 任务区
            "t5.taskSectionTitle", "t5.taskSectionHint", "t5.filterAll",
            "t5.filterActive", "t5.filterAvailable", "t5.filterNoted",
            "t5.filterError", "t5.pauseAll", "t5.pauseAllLabel",
            "t5.pauseAllDone", "t5.empty", "t5.emptyHint", "t5.taskCount",
            # 任务卡动作
            "t5.actionCancel", "t5.actionManualUpload", "t5.actionRetry",
            "t5.actionViewNote", "t5.actionDelete", "t5.actionToggle",
            "t5.actionConfirmUse", "t5.actionDownloadNote", "t5.actionResume",
            "t5.stageAcquire", "t5.stageNote", "t5.candidatesTitle",
            "t5.candidatesTargetLang", "t5.candidateRecommended",
            "t5.noteLangShort", "t5.sourceUserUpload", "t5.authorLocalUpload",
            "t5.createdJustNow", "t5.noteDone", "t5.noteWaitingConfirm",
            "t5.noteCancelled",
            # 操作提示
            "t5.toastNeedInput", "t5.toastConflict", "t5.toastSubmitted",
            "t5.toastRemoved", "t5.toastCancelled", "t5.toastResumed",
            "t5.toastRetrying", "t5.toastManualUpload", "t5.toastViewNote",
            "t5.toastUploadAllDone", "t5.toastUploadPartial",
            "t5.toastUploadFailed", "t5.toastBadType", "t5.toastEmptyFile",
            "t5.toastTooLarge", "t5.toastTooMany",             "t5.toastDuplicate",
            "t5.toastNetwork", "t5.toastConfirmDelete",
            "t5.toastConfirmDeleteOk", "t5.toastConfirmDeleteCancel",
        }
        for lang in LANGUAGES:
            keys = set(self.blocks[lang].keys())
            missing = required - keys
            self.assertFalse(missing, f"{lang} 缺少这些键：{sorted(missing)}")

    def test_task5_placeholders_preserved(self):
        """task5 的插值变量在各语言下都保留。"""
        import re
        keys = ["t5.countFiles", "t5.countChars", "t5.noteLangShort",
                "t5.candidatesTargetLang", "t5.toastSubmitted",
                "t5.toastRemoved", "t5.toastCancelled", "t5.toastResumed",
                "t5.toastRetrying", "t5.toastViewNote", "t5.toastUploadAllDone",
                "t5.toastUploadPartial", "t5.toastUploadFailed",
                "t5.toastBadType", "t5.toastEmptyFile", "t5.toastTooLarge",
                "t5.toastTooMany", "t5.toastDuplicate", "t5.toastNetwork",
                "t5.toastConfirmDelete"]
        for key in keys:
            variables = {}
            for lang in LANGUAGES:
                text = self.blocks[lang].get(key, "")
                variables[lang] = set(re.findall(r"\{(\w+)\}", text))
            reference = variables["cn"]
            self.assertTrue(reference, f"键 {key} 的中文文案里没有插值变量")
            for lang in LANGUAGES[1:]:
                self.assertEqual(
                    variables[lang], reference,
                    f"键 {key} 在 {lang} 下的变量与中文不一致："
                    f"{variables[lang]} vs {reference}")

    def test_task5_button_labels_have_no_placeholders(self):
        """按钮文案不带插值变量。

        **按钮上出现 `{xxx}` 就是漏了替换** ——
        页面上会直接显示花括号。
        """
        import re
        keys = ["t5.toastConfirmDeleteOk", "t5.toastConfirmDeleteCancel",
                "t5.login", "t5.navGenerate", "t5.navLibrary", "t5.navAllNotes",
                "t5.headerLangTitle", "t5.badge", "t5.title"]
        for key in keys:
            for lang in LANGUAGES:
                text = self.blocks[lang].get(key, "")
                self.assertNotRegex(text, r"\{\w+\}",
                                   f"键 {key} 在 {lang} 下有没替换的插值变量")

    def test_task5_badge_and_title_are_english_in_all_languages(self):
        """徽章与主标题四种语言都是英文。

        **这两句是品牌口号** —— 不翻译。
        """
        for lang in LANGUAGES:
            self.assertEqual(self.blocks[lang].get("t5.badge"),
                             "Pawread Reading Desk",
                             f"{lang} 的徽章文案不对")
            self.assertEqual(self.blocks[lang].get("t5.title"),
                             "Read Less, know More.",
                             f"{lang} 的主标题不对")

    def test_default_language_is_english(self):
        """默认语言是英语。"""
        text = (Path(__file__).resolve().parent.parent
                / "static" / "js" / "i18n.js").read_text(encoding="utf-8")
        self.assertIn("let current = 'en';", text,
                      "默认语言不是英语")
        self.assertRegex(
            text,
            r"current = \(saved && Object\.prototype\.hasOwnProperty\.call\(I18N, saved\)\) \? saved : 'en';",
            "没有保存的语言时不该回退到英语")

    def test_langchange_event_bubbles_to_window(self):
        """语言变更事件必须冒泡到 `window`。

        **`CustomEvent` 默认不冒泡** —— 事件在 `document` 上发出，
        监听 `window` 的页面脚本（任务卡片是 JS 渲染的）就收不到，
        切语言后卡片上的文案还是上一种语言。
        """
        text = (Path(__file__).resolve().parent.parent
                / "static" / "js" / "i18n.js").read_text(encoding="utf-8")
        match = re.search(
            r"dispatchEvent\(new CustomEvent\(\s*'pawread:langchange'"
            r"(?P<body>[^;]*)\)\s*\)", text, re.DOTALL)
        self.assertIsNotNone(match, "找不到语言变更事件的派发代码")
        self.assertIn("bubbles: true", match.group("body"),
                      "语言变更事件没有冒泡，监听 window 的脚本收不到")

    def test_job_detail_keys_exist_in_all_languages(self):
        """后端给的说明文字，四种语言都有对应的翻译键。

        **后端给的是「键 + 参数」** —— 键缺一个语言，
        那个语言的卡片就会显示后端的中文原文。
        """
        keys = ["job.source.userUpload", "job.source.localExisting",
                "job.detail.uploadReady", "job.detail.uploadFailed",
                "job.detail.uploadVerified", "job.detail.usingConfirmed",
                "job.detail.searching", "job.detail.verifying",
                "job.detail.verified", "job.detail.noting",
                "job.detail.reused", "job.detail.available",
                "job.detail.noCandidate", "job.detail.downloadingCandidate",
                "job.detail.allCandidatesFailed", "job.detail.noFileToVerify",
                "job.detail.verifyFailed", "job.detail.noReadableFile",
                "job.detail.noText", "job.detail.chunkProgress",
                "job.detail.chunksDone", "job.detail.cancelledWithChunks",
                "job.detail.cancelled", "job.detail.resumed",
                "job.detail.noNotes", "job.detail.completed",
                "job.detail.restartInterrupted"]
        for key in keys:
            for lang in LANGUAGES:
                self.assertIn(key, self.blocks[lang],
                              f"键 {key} 在 {lang} 下缺失")

    def test_job_detail_placeholders_match(self):
        """后端说明文字的插值变量，四种语言一致。

        **参数名对不上就是漏替换** —— 页面上会显示 `{finished}`。
        """
        keys = ["job.detail.uploadFailed", "job.detail.downloadingCandidate",
                "job.detail.chunkProgress", "job.detail.chunksDone",
                "job.detail.cancelledWithChunks"]
        for key in keys:
            variables = {}
            for lang in LANGUAGES:
                text = self.blocks[lang].get(key, "")
                variables[lang] = set(re.findall(r"\{(\w+)\}", text))
            reference = variables["cn"]
            self.assertTrue(reference, f"键 {key} 的中文文案里没有插值变量")
            for lang in LANGUAGES[1:]:
                self.assertEqual(
                    variables[lang], reference,
                    f"键 {key} 在 {lang} 下的变量与中文不一致："
                    f"{variables[lang]} vs {reference}")

    def test_backend_detail_keys_have_translations(self):
        """后端发出的每个翻译键，前端都有对应的文案。

        **后端写键、前端查键** —— 后端加了一个键而前端没加，
        卡片上就会显示后端的中文原文，切换语言时看不出来。
        """
        jobs_path = (Path(__file__).resolve().parent.parent
                     / "pawread" / "web" / "jobs.py")
        text = jobs_path.read_text(encoding="utf-8")
        used = set(re.findall(r'detail_key="([^"]+)"', text))
        self.assertTrue(used, "jobs.py 里没有发出任何翻译键")
        for key in sorted(used):
            self.assertIn(key, self.blocks["en"],
                          f"后端发出的键 {key} 在英文文案里缺失")
            self.assertIn(key, self.blocks["cn"],
                          f"后端发出的键 {key} 在中文文案里缺失")

    def test_job_detail_values_are_translated(self):
        """后端说明文字的四种语言文案不同。

        **全塞成同一个文案就等于没翻译** ——
        卡片上的说明还是那句话。
        """
        for key in ["job.detail.searching", "job.detail.noting",
                    "job.detail.chunkProgress", "job.detail.cancelled"]:
            values = [self.blocks[lang].get(key) for lang in LANGUAGES]
            self.assertEqual(len(set(values)), len(values),
                             f"键 {key} 在不同语言下文案相同：{values}")

    def test_task5_values_distinct_per_language(self):
        """task5 的键在不同语言下文案不同。

        **防止「键全插进同一个块」的护栏** ——
        七个语言插错块的话，页面会只显示一种语言。

        **品牌口号（`t5.title`、`t5.badge`）不算** ——
        它们七种语言本来就一样。
        """
        for key in ["t5.submit", "t5.filterAll", "t5.actionRetry",
                    "t5.stageAcquire", "t5.toastNeedInput",
                    "t5.navGenerate", "t5.login", "t5.headerLangTitle"]:
            values = [self.blocks[lang].get(key) for lang in LANGUAGES]
            self.assertEqual(len(set(values)), len(values),
                             f"键 {key} 在不同语言下文案相同：{values}")

    def test_state_detail_fallback_keys_exist(self):
        """按状态兜底的说明文字，七种语言都有。

        **后端没写 `detail_key` 时前端靠这组键兜底** ——
        早于翻译键机制写入的历史任务，Redis 里只有中文原文。
        缺了这组键，那些任务切语言后还是中文。
        """
        states = ["pending", "uploading", "searching", "downloading",
                  "verifying", "verified", "noting", "noted", "available",
                  "unavailable", "failed", "cancelled"]
        for lang in LANGUAGES:
            for state in states:
                self.assertIn(f"stateDetail.{state}", self.blocks[lang],
                              f"{lang} 缺少兜底文案 stateDetail.{state}")

    def test_common_keys_exist(self):
        """通用文案七种语言都有。

        **`common.cancel` 是提示框的取消按钮** —— 写死中文的话，
        切到英语后提示框里还是「取消」。
        """
        for key in ["common.cancel", "common.listSep", "t5.pageTitle",
                    "t5.ariaHome", "t5.footerCopyright"]:
            for lang in LANGUAGES:
                self.assertIn(key, self.blocks[lang],
                              f"键 {key} 在 {lang} 下缺失")

    def test_state_detail_matches_backend_states(self):
        """兜底文案的状态集合与后端状态机完全一致。

        **后端加状态、前端不加** —— 那个状态的任务就显示不出说明文字。
        """
        backend_state_values = backend_states()
        detail_states = {
            key.split(".", 1)[1]
            for key in self.blocks["cn"]
            if key.startswith("stateDetail.")
        }
        self.assertEqual(backend_state_values - detail_states, set(),
                         f"后端有这些状态但前端没有兜底文案："
                         f"{sorted(backend_state_values - detail_states)}")
        self.assertEqual(detail_states - backend_state_values, set(),
                         f"前端有这些兜底文案但后端没有对应状态："
                         f"{sorted(detail_states - backend_state_values)}")

    def test_no_untranslated_copies_of_chinese(self):
        """非中文语言块里不能直接抄中文原文。

        **漏翻的文案最常见的形式就是忘了改** ——
        中文块里的原文被复制到别的语言块里没翻译。

        **判据是「与中文完全相同」** —— 不能靠「有没有汉字」判断，
        日文与韩文本来就用汉字与谚文。

        **`ingest.ph` 除外** —— 它的占位示例故意混了
        中英西三种书名，用来演示「多语言书名归一化」。
        """
        # 故意保留多语言书名的示例键。
        allowed = {"ingest.ph"}
        # 品牌文案七种语言本来就一样 —— 不是漏翻。
        brand = {"t5.badge", "t5.title",
                 "outoftoken.provider.gemini", "outoftoken.provider.openai",
                 "outoftoken.provider.anthropic", "outoftoken.provider.deepseek"}
        # 日文的句点本来就是「。」，不是漏翻。
        punctuation = {"faq.sentencePeriod"}
        for lang in LANGUAGES:
            if lang == "cn":
                continue
            for key, value in self.blocks[lang].items():
                if key in allowed or key in brand or key in punctuation:
                    continue
                chinese_value = self.blocks["cn"].get(key)
                self.assertNotEqual(value, chinese_value,
                                    f"键 {key} 在 {lang} 下还是中文原文：{value}")


if __name__ == "__main__":
    unittest.main()
