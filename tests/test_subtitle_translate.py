"""双语字幕（译文层）的基础行为测试。

**只测纯逻辑**：提示词拼装、模型输出解析、缺译文判定。
真实翻译要调 LLM，放在手工验证里，不进单元测试。
"""

from __future__ import annotations

from pawread.web import subtitle_translate


def test_target_name_known_and_unknown():
    assert subtitle_translate._target_name("en") == "English"
    assert subtitle_translate._target_name("cn") == "Simplified Chinese"
    #: 未知代码原样返回，方便以后加语言时先看到实际值。
    assert subtitle_translate._target_name("xx") == "xx"


def test_prompt_contains_every_line_with_index():
    prompt = subtitle_translate.build_translation_prompt(
        [{"index": 0, "text": "你好"},
         {"index": 1, "text": "再见"}],
        "en")
    assert "English" in prompt
    assert '"index": 0' in prompt
    assert '"index": 1' in prompt
    assert "你好" in prompt
    assert "再见" in prompt


def test_parse_plain_json_array():
    raw = '[{"index": 0, "translation": "Hello"}, ' \
          '{"index": 3, "translation": "Bye"}]'
    assert subtitle_translate.parse_translation_response(raw) == {
        0: "Hello", 3: "Bye"}


def test_parse_tolerates_markdown_fence_and_noise():
    raw = ('Sure, here you go:\n```json\n'
           '[{"index": 1, "translation": "Second"}]\n```\nDone.')
    assert subtitle_translate.parse_translation_response(raw) == {
        1: "Second"}


def test_parse_rejects_garbage_and_skips_bad_entries():
    assert subtitle_translate.parse_translation_response("no json") == {}
    raw = '[{"index": "x", "translation": "a"}, ' \
          '{"index": 2, "translation": ""}, ' \
          '{"index": 4, "translation": "ok"}]'
    assert subtitle_translate.parse_translation_response(raw) == {4: "ok"}


def test_needs_translation_reports_first_gap():
    segments = [{"segment_index": 0}, {"segment_index": 1}]
    assert subtitle_translate.needs_translation(segments, {0: "a"}) == 1
    assert subtitle_translate.needs_translation(segments, {}) == 0
    assert subtitle_translate.needs_translation(
        segments[:1], {0: "a"}) is None
