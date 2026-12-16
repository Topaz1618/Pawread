#!/usr/bin/env python3
"""重新组织 i18n.js 的文案分组。

**只调整顺序和分组注释，不改任何一条文案。**

分类按文案的用途，而不是按它来自哪个页面：

1. 导航与外壳 —— 顶栏、侧栏、页脚、语言选择
2. 页面文案 —— 按页面分组：首页 / 书库 / 阅读页 / 用户中心 / 操作页
3. 动态状态与任务进度 —— 状态名、状态说明、任务卡说明
4. 提示与弹窗 —— toast、确认弹窗、表单校验
5. 错误码 —— `error.*`

用法：`python tools/reorganize_i18n.py`，跑完用 `node --check` 和
`tests/test_i18n.py` 验证。
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
I18N_PATH = ROOT / "static" / "js" / "i18n.js"
LANGUAGES = ("cn", "en", "es", "de", "ja", "ko", "fr")

ENTRY_PATTERN = re.compile(
    r"^\s*'(?P<key>[a-zA-Z0-9_.]+)': ('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"),\s*$")

# 分组定义：顺序即输出顺序。每组是 (标题, 判定函数)。
# 判定函数第一个命中生效，所以把提示类放在页面类前面。
GROUPS = [
    ("导航与外壳", lambda k: k.split(".")[0] in ("nav", "auth", "group")),
    ("页脚", lambda k: k.startswith("t5.footer")),
    ("首页 · 生成笔记与任务列表", lambda k: k.startswith("t5.") and not k.startswith("t5.toast") and not k.startswith("t5.action")),
    ("任务卡片动作", lambda k: k.startswith("t5.action")),
    ("书库", lambda k: k.startswith("library.")),
    ("阅读页", lambda k: k.startswith("reader.")),
    ("用户中心", lambda k: k.startswith("profile.")),
    ("旧版书单页", lambda k: k.split(".")[0] in ("lib", "prio")),
    ("操作页（导入 / 上传）", lambda k: k.split(".")[0] in ("ingest", "upload")),
    ("笔记语言", lambda k: k.startswith("noteLang.")),
    ("任务状态名", lambda k: k.startswith("state.")),
    ("任务状态说明", lambda k: k.startswith("stateDetail.")),
    ("任务卡说明（后端给的键）", lambda k: k.startswith("job.")),
    ("通用", lambda k: k.startswith("common.")),
    ("提示条（页面级）", lambda k: ".toast" in k),
    ("错误码", lambda k: k.startswith("error.")),
]


def classify(key: str) -> str:
    """返回键所属的分组标题。

    Args:
        key: 文案键，例如 `t5.toastSubmitted`。

    Returns:
        分组标题。
    """
    for title, matches in GROUPS:
        if matches(key):
            return title
    return "其他"


def parse_block(lines):
    """解析一种语言的文案块。

    Args:
        lines: 该语言的文本行（不含语言块的首尾大括号）。

    Returns:
        (键到原始行的映射, 原顺序的键列表)。
    """
    entries = {}
    order = []
    for line in lines:
        match = ENTRY_PATTERN.match(line)
        if not match:
            continue
        key = match.group("key")
        if key not in entries:
            order.append(key)
        entries[key] = line.strip()
    return entries, order


def find_block_end(text: str, block_start: int) -> int:
    """找到语言块的结束位置。

    语言块内部可能嵌着对象或数组，所以不能只找第一个 `},`：
    必须从块的起始大括号开始按括号深度配对。

    Args:
        text: 整个文件内容。
        block_start: 语言块起始位置（形如 `    cn: {`）。

    Returns:
        `    },` 行的起始下标。
    """
    depth = 0
    in_string = None
    index = text.index("{", block_start)
    while index < len(text):
        char = text[index]
        if in_string:
            if char == "\\":
                index += 2
                continue
            if char == in_string:
                in_string = None
        elif char in "'\"":
            in_string = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                line_start = text.rfind("\n", 0, index) + 1
                return line_start
        index += 1
    raise ValueError("语言块没有正确闭合")


def main():
    """重排整个文件。

    Returns:
        无。
    """
    text = I18N_PATH.read_text(encoding="utf-8")
    result = []
    cursor = 0
    for lang in LANGUAGES:
        start_match = re.search(rf"^    {lang}: \{{\n", text[cursor:], re.M)
        assert start_match, lang
        block_start = cursor + start_match.start()
        block_end = find_block_end(text, block_start)

        # start_match 是在 text[cursor:] 上匹配的，所以 end() 要再加 cursor 才是绝对位置。
        body = text[cursor + start_match.end():block_end]

        entries, order = parse_block(body.split("\n"))
        unknown = [k for k in order if classify(k) == "其他"]
        assert not unknown, f"{lang} 里无法归类的键：{unknown}"

        grouped = {}
        for key in order:
            grouped.setdefault(classify(key), []).append(entries[key])

        rebuilt = [f"    {lang}: {{"]
        for title, _ in GROUPS:
            items = grouped.get(title)
            if not items:
                continue
            rebuilt.append(f"      /* ---- {title} ---- */")
            rebuilt.extend(f"      {item}" for item in items)
            rebuilt.append("")
        rebuilt.append("    },")
        result.append(text[cursor:block_start])
        result.append("\n".join(rebuilt) + "\n")
        cursor = block_end + len("    },\n")
    result.append(text[cursor:])
    I18N_PATH.write_text("".join(result), encoding="utf-8")
    print("已重排", I18N_PATH)


if __name__ == "__main__":
    main()
