"""复现脚本：英文笔记为何生成中文 + 切换任务流式内容为何丢失。

不调真实模型（不烧额度）：用假客户端按真实模型在中文提示词骨架下
的常见行为返回中文正文（第一次），若后端发出重试提示则返回英文。
由此验证后置语言检查是否放行了中文正文。
同时按前端 video.js 当前 onNoteDelta 的守卫逻辑模拟切换。
运行：/Users/topaz/Projects/py311/bin/python tools/repro_video_note_language_switch.py
"""
import asyncio, sys
sys.path.insert(0, ".")
from pawread.web.jobs import Job
from pawread.reader import _read_one_chunk, is_target_language
from pawread.extract import TextChunk
from pawread.language import detect_language

ENGLISH_TRANSCRIPT = (
    "The speaker talks about AI assisted code review. "
    "He first thought AI was not useful, then found it becomes "
    "more interesting when used as a tool. People expect chatbots "
    "to perfectly implement requirements from managers."
)
CHINESE_NOTE = (
    "### 1. 代码审查中的 AI 辅助\n"
    "* **目标**：让审查过程更轻松、更成功，对所有人更有用。\n"
    "* **态度转变**：讲者最初认为 AI 不很好，后来觉得它作为工具很有意思，"
    "现在则认为如果正确使用，AI 是一个很棒的工具。maintainer technical lead "
    "kernel programming acoustic pedal equalizer JavaScript。"
)
ENGLISH_NOTE = (
    "### 1. AI assistance in code review\n"
    "* **Goal**: make review easier and more successful for everyone.\n"
    "* **Attitude**: the speaker first doubted AI, then found it fun as a tool."
)

class FakeClient:
    def __init__(self):
        self.prompts = []
    async def complete_async(self, prompt, max_tokens=4000, temperature=0.2, task_id=""):
        self.prompts.append(prompt)
        if "现在重新输出笔记" in prompt:   # 后端重试提示
            return ENGLISH_NOTE, None
        return CHINESE_NOTE, None          # 模拟模型滑回中文（截图现象）
    # _read_one_chunk 流式时走 complete_stream_async
    async def complete_stream_async(self, prompt, on_delta, max_tokens=4000, temperature=0.2, task_id=""):
        text, usage = await self.complete_async(prompt, max_tokens, temperature, task_id)
        on_delta(text)
        return text, usage

async def main():
    print("=== 1) Job 笔记语言是否被正确保存 ===")
    for code in ("zh", "en", "cn"):
        j = Job(f"t-{code}", "x", owner_id=1, note_language=code)
        print(f"  requested={code!r} -> job.note_language={j.note_language!r}")

    print("\n=== 2) 用已有英文字幕块生成英文笔记（真实链路） ===")
    chunk = TextChunk(index=0, text=ENGLISH_TRANSCRIPT, chapter="片段 1",
                      start_page=1, end_page=1, approx_chars=len(ENGLISH_TRANSCRIPT))
    print(f"  字幕识别语言: {detect_language(ENGLISH_TRANSCRIPT)}")
    for lang in ("zh", "en"):
        client = FakeClient()
        note = await _read_one_chunk(
            client, "1213 测试视频", chunk, "video_generate_note", "judge-v1",
            False, True, {}, note_language=lang, source_language=None,
            task_id="repro", accept_skip=False, on_delta=None)
        first_line = client.prompts[0].splitlines()[0] if client.prompts else ""
        print(f"  note_language={lang}: 调用次数={len(client.prompts)}")
        print(f"    首行提示词: {first_line}")
        print(f"    后置检查 is_target_language(中文正文,{lang}) = {is_target_language(CHINESE_NOTE, lang)}")
        print(f"    最终笔记语言识别: {detect_language(note.note)}  skipped={note.skipped}")
        print(f"    正文前60字: {note.note[:60]!r}")

    print("\n=== 3) 切换任务流式丢失（新逻辑：按 task_id 分开存） ===")
    by_task = {}
    watched = "task-zh"
    def on_delta_new(msg):
        chunks = by_task.setdefault(msg["task_id"], {})
        chunks[msg["chunk_index"]] = chunks.get(msg["chunk_index"], "") + msg["text"]
        return "PAINTED" if msg["task_id"] == watched else "BUFFERED_ONLY"
    print("  中文增量:", on_delta_new({"task_id": "task-zh", "chunk_index": 0, "text": "中文A"}))
    watched = "task-en"
    print("  切到英文收到英文增量:", on_delta_new({"task_id": "task-en", "chunk_index": 0, "text": "English A"}))
    print("  英文任务后台又来一段:", on_delta_new({"task_id": "task-en", "chunk_index": 0, "text": " more"}))
    watched = "task-zh"
    print("  切回中文面板:", by_task.get("task-zh"))
    watched = "task-en"
    print("  切回英文面板:", by_task.get("task-en"))
    assert by_task["task-zh"][0] == "中文A"
    assert by_task["task-en"][0] == "English A more"
    print("  PASS: 两份流式内容各自保留，切换不丢失、不串话")

if __name__ == '__main__':
    asyncio.run(main())
