"""视频字幕提取。

**两种来源，按优先级尝试**：

1. 内嵌字幕（软字幕）—— MKV/MP4 里自带的字幕流。它有精确的
   起止时间戳，不需要模型，速度是秒级。
2. 语音识别（ASR）—— 没有内嵌字幕时，解出音轨交给
   Faster-Whisper 做带时间戳的转录。它慢得多（分钟级），
   所以必须边识别边落库、边推送进度。

**依赖是可选的**：`av`（PyAV）与 `faster-whisper` 不在基础依赖里。
缺库时抛出 `TranscriptionUnavailable`，由任务层转成用户可见的
失败说明，而不是让整个 Web 服务起不来。

**并发约束**：本模块全是阻塞调用（解码、推理），调用方必须放进
线程池。ASR 的并行度由任务层用信号量单独限制为 2 路
（见 `jobs.JobRunner` 的 `_asr_slots`）。

**上游**：`pawread/web/jobs.py` 的视频任务分支。
**下游**：`pawread/web/db.py`（video_transcript / video_segment）。
"""

from __future__ import annotations

import dataclasses
import os
import threading
from pathlib import Path
from typing import Callable, Iterator, List, Optional


class TranscriptionUnavailable(RuntimeError):
    """缺少提取字幕所需的可选依赖。"""


@dataclasses.dataclass
class SubtitleSegment:
    """一条带时间戳的字幕。

    时间统一用毫秒：数据库 `video_segment.start_ms/end_ms` 是毫秒，
    播放器 `currentTime` 是秒，只在前后端边界处换算一次，
    内部不再混用两种单位。
    """

    start_ms: int
    end_ms: int
    text: str
    speaker: str = ""
    #: 模型对整段文本的平均对数概率。越低越可疑（幻觉、噪声）。
    avg_logprob: float = 0.0
    #: 该段被判定为「不是人声」的概率。高值多半是静音或音效。
    no_speech_prob: float = 0.0


# --------------------------------------------------------------------------- #
# 1. 探测：容器里有没有字幕流
# --------------------------------------------------------------------------- #

def _require_av():
    """导入 PyAV，缺库时给出可操作的信息。

    Returns:
        `av` 模块。

    Raises:
        TranscriptionUnavailable: 没装 PyAV。
    """
    try:
        import av
    except ImportError as exc:      # 缺库只影响视频转录，不影响服务启动
        raise TranscriptionUnavailable(
            "缺少 PyAV（pip install av）") from exc
    return av


def probe_subtitle_streams(file_path: Path) -> List[dict]:
    """列出容器里的字幕流。

    **只探测，不解码**：打开容器读流元信息后立即关闭，
    对几百 MB 的视频是毫秒级的。

    Args:
        file_path: 视频文件路径。

    Returns:
        每条字幕流的描述：`index`（流下标）、`language`（语言代码，
        缺失时 `und`）、`codec`（`subrip` / `ass` / `mov_text` 等）。
        没有字幕流时返回空列表。
    """
    av = _require_av()
    streams: List[dict] = []
    with av.open(str(file_path)) as container:
        for stream in container.streams:
            if stream.type != "subtitle":
                continue
            metadata = stream.metadata or {}
            streams.append({
                # 语言可能缺失（`und`）—— 挑流时按偏好顺序兜底
                "language": metadata.get("language", "und") or "und",
                "codec": stream.codec_context.name or "",
                "index": stream.index,
            })
    return streams


def probe_media_info(file_path: Path) -> dict:
    """读视频的基本信息（时长、分辨率、有无音轨/字幕轨）。

    上传落库时用它填充 `video` 表的 `duration_ms`、`width`、
    `height`、`has_audio`、`has_subtitle`。

    Args:
        file_path: 视频文件路径。

    Returns:
        含 `duration_ms`、`width`、`height`、`has_audio`、
        `has_subtitle`、`language` 的字典。
    """
    av = _require_av()
    info = {
        "duration_ms": 0, "width": 0, "height": 0,
        "has_audio": False, "has_subtitle": False, "language": "und",
    }
    with av.open(str(file_path)) as container:
        if container.duration:
            info["duration_ms"] = int(container.duration / 1000)  # av 单位是微秒
        for stream in container.streams:
            if stream.type == "video" and not info["width"]:
                info["width"] = int(stream.codec_context.width or 0)
                info["height"] = int(stream.codec_context.height or 0)
            elif stream.type == "audio":
                info["has_audio"] = True
                language = (stream.metadata or {}).get("language", "")
                if language and info["language"] == "und":
                    info["language"] = language
            elif stream.type == "subtitle":
                info["has_subtitle"] = True
    return info


def choose_subtitle_stream(streams: List[dict],
                           preferred_languages: List[str]) -> Optional[dict]:
    """按语言偏好挑一条字幕流。

    **顺序就是偏好顺序**：先找用户笔记语言，再找别的语言，
    最后任何一条有字幕的流都比没有强。

    Args:
        streams: `probe_subtitle_streams` 的结果。
        preferred_languages: 语言代码，按优先级排列。

    Returns:
        选中的流；`streams` 为空时返回 None。
    """
    if not streams:
        return None
    for language in preferred_languages:
        for stream in streams:
            if stream["language"].startswith(language):
                return stream
    return streams[0]


# --------------------------------------------------------------------------- #
# 2. 路径一：内嵌字幕 demux
# --------------------------------------------------------------------------- #

def extract_embedded_subtitles(file_path: Path, stream_index: int
                               ) -> Iterator[SubtitleSegment]:
    """把一条内嵌字幕流解成带时间戳的段落。

    **用生成器而不是返回列表**：一条电影字幕有上千段，
    调用方逐段落库、逐段推送，不必等全部解完。

    **时间来自帧的 pts 与时长**：字幕帧的 `pts` 是起点，
    `duration` 是显示时长；缺失时用下一段的起点兜底。

    Args:
        file_path: 视频文件路径。
        stream_index: 字幕流下标。

    Yields:
        SubtitleSegment，按容器内顺序（通常是时间升序）。
    """
    av = _require_av()
    with av.open(str(file_path)) as container:
        stream = container.streams[stream_index]
        # `demux` 只拆包不解码；字幕包本身就是文本，够用了
        for packet in container.demux(stream):
            for frame in packet.decode():
                start_s = (frame.pts or 0) * float(frame.time_base or 1)
                end_s = start_s + float(frame.duration or 0) * \
                    float(frame.time_base or 1)
                text = _clean_subtitle_text(_frame_text(frame))
                if not text:
                    continue
                yield SubtitleSegment(
                    start_ms=int(start_s * 1000),
                    end_ms=int(end_s * 1000) or int(start_s * 1000),
                    text=text,
                )


def _frame_text(frame) -> str:
    """取字幕帧的正文。

    ASS/SSA 帧带样式标记，`plaintext` 是去掉标记后的纯文本；
    SRT/mov_text 直接用 `text`。

    Args:
        frame: PyAV 字幕帧。

    Returns:
        原始文本，可能含换行与标记。
    """
    plain = getattr(frame, "plaintext", None)
    if plain:
        return str(plain)
    return str(getattr(frame, "text", "") or "")


def _clean_subtitle_text(text: str) -> str:
    """清理字幕文本。

    Args:
        text: 原始文本。

    Returns:
        去掉换行、压缩空白后的文本；空字幕（纯音效标记）返回空串。
    """
    return " ".join((text or "").split())


# --------------------------------------------------------------------------- #
# 3. 路径二：音轨 → ASR
# --------------------------------------------------------------------------- #

def extract_audio_track(file_path: Path, target: Path,
                        sample_rate: int = 16000) -> int:
    """把音轨解成 16kHz 单声道 WAV。

    **为什么落成文件而不是内存**：Faster-Whisper 直接接受文件路径，
    且它对整段音频做 VAD；几百 MB 的 PCM 放内存没有必要。
    16kHz 单声道是 Whisper 系列的输入格式，省掉内部重采样。

    **阻塞调用**：解码整段音轨是 IO + CPU 密集的，
    调用方必须放到线程池里跑（与 `build_chunks` 的处理一致）。

    Args:
        file_path: 视频文件路径。
        target: 输出 WAV 路径（临时目录里）。
        sample_rate: 采样率。

    Returns:
        写入的音频时长（毫秒）；没有音轨时返回 0。
    """
    av = _require_av()
    written_ms = 0
    with av.open(str(file_path)) as container:
        audio = next((s for s in container.streams if s.type == "audio"),
                     None)
        if audio is None:
            return 0
        # 输出容器：`pcm_s16le` 是 Whisper 接受的 16 位 PCM
        output = av.open(str(target), mode="w", format="wav")
        out_stream = output.add_stream("pcm_s16le", rate=sample_rate)
        out_stream.layout = "mono"
        resampler = av.AudioResampler(format="s16", layout="mono",
                                     rate=sample_rate)
        for frame in container.decode(audio):
            for converted in resampler.resample(frame):
                for packet in out_stream.encode(converted):
                    output.mux(packet)
            written_ms += int(float(frame.duration or 0)
                              * float(frame.time_base or 0) * 1000)
        for packet in out_stream.encode(None):   # 冲刷编码器
            output.mux(packet)
        output.close()
    return written_ms


#: 项目内的笔记语言代码 → Whisper 接受的 ISO 639-1 代码。
#:
#: **两套代码不是一回事**：项目的笔记语言是 `cn`（简体中文）、
#: `ja`、`ko`…… 而 Whisper 只认 `zh`、`ja`、`ko`。直接把 `cn`
#: 传进去会报 `'cn' is not a valid language code`。
#: **容器元数据还常给三位代码**（`eng`、`zho`），也要折成两位。
_LANGUAGE_ALIASES = {
    "cn": "zh", "zh-cn": "zh", "zh-hans": "zh", "zh-hant": "zh",
    "tw": "zh", "jp": "ja", "kr": "ko",
    "eng": "en", "zho": "zh", "chi": "zh", "jpn": "ja", "kor": "ko",
    "spa": "es", "deu": "de", "ger": "de", "fra": "fr", "fre": "fr",
    "por": "pt", "rus": "ru", "ita": "it", "hin": "hi", "ara": "ar",
    "nld": "nl", "dut": "nl", "tur": "tr", "pol": "pl", "ukr": "uk",
    "vie": "vi", "tha": "th", "ind": "id", "msa": "ms", "may": "ms",
}


def whisper_language(language: str) -> Optional[str]:
    """把项目的语言代码换成 Whisper 的代码。

    Args:
        language: 项目里的语言代码，如 `cn`；`auto` 或空串表示自动。

    Returns:
        Whisper 的代码；自动识别时返回 None（它会自己检测）。
    """
    code = (language or "").strip().lower()
    # `und` / `unknown` 是「容器没标语言」，不是一种语言。
    if not code or code in ("auto", "und", "unknown", "mul", "zxx"):
        return None
    code = _LANGUAGE_ALIASES.get(code, code)
    return code.split("-")[0]


_WHISPER_MODEL = None
#: 模型加载锁 —— 服务启动时预热与首个任务可能同时请求模型。
_WHISPER_LOCK = threading.Lock()


def _load_whisper_model():
    """加载 Whisper 模型（线程安全，只加载一次）。

    **必须共享**：加载模型要几秒到几十秒、占几百 MB 内存，
    每个任务重载一次无法接受。模型名、设备与计算精度从环境变量读：
    `PAWREAD_ASR_MODEL`（缺省 `small`）、`PAWREAD_ASR_DEVICE`
    （缺省 `cpu`）、`PAWREAD_ASR_COMPUTE_TYPE`（缺省 `int8`）。

    Returns:
        WhisperModel 实例。
    """
    global _WHISPER_MODEL
    with _WHISPER_LOCK:
        if _WHISPER_MODEL is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise TranscriptionUnavailable(
                    "缺少 faster-whisper（pip install faster-whisper）") from exc
            _WHISPER_MODEL = WhisperModel(
                os.environ.get("PAWREAD_ASR_MODEL", "small"),
                device=os.environ.get("PAWREAD_ASR_DEVICE", "cpu"),
                compute_type=os.environ.get("PAWREAD_ASR_COMPUTE_TYPE", "int8"),
            )
    return _WHISPER_MODEL


def _shared_whisper_model():
    """取进程内共享的 Whisper 模型，没加载过就加载。

    Returns:
        WhisperModel 实例。
    """
    return _WHISPER_MODEL or _load_whisper_model()


def preload_whisper_model() -> bool:
    """在服务启动时预热 Whisper 模型。

    **为什么放到启动时**：模型加载要几秒到几十秒，
    放在第一个任务里会让用户点「提取字幕」后长时间看不到任何进度。
    启动时加载一次，之后每个任务直接复用。

    **失败不阻断启动**：缺 faster-whisper 时服务仍应能起来，
    字幕任务自己会报 `asrUnavailable`。

    Returns:
        加载成功返回 True；依赖缺失或加载失败返回 False。
    """
    try:
        _load_whisper_model()
        return True
    except TranscriptionUnavailable:
        return False
    except Exception:      # noqa: BLE001 - 预热失败不影响服务启动
        return False


def run_speech_recognition(audio_path: Path, language: str,
                           on_segment: Callable[[SubtitleSegment], None],
                           should_stop: Optional[Callable[[], bool]] = None,
                           on_info: Optional[Callable[[dict], None]] = None
                           ) -> int:
    """对音轨做带时间戳的语音识别。

    **逐段回调，不攒到最后**：ASR 比内嵌字幕慢一到两个数量级，
    用户要看到字幕一条条出现、进度条一格格走，
    所以边识别边回调（回调里写库 + 广播）。

    **模型参数**：
    - `compute_type="int8"`：CPU 上可跑，内存占用小；
    - `vad_filter=True`：先用 VAD 切掉静音，长视频快很多，
      也避免静音段被识别成重复的空话；
    - `beam_size=5`：默认的准确率/速度平衡点。

    Args:
        audio_path: 16k 单声道 WAV。
        language: 语言代码；`auto` 或空串表示让模型自己判定。
        on_segment: 每识别一段调用一次。
        should_stop: 返回 True 时中途停下（任务被暂停/中止）。
        on_info: 识别开始时回调一次模型元信息（语言、置信度、时长、
            模型名、设备、计算精度）。用于日志与事后核对，
            不传就不回调。

    Returns:
        识别出的段数。
    """
    model = _shared_whisper_model()
    segments, info = model.transcribe(
        str(audio_path),
        language=whisper_language(language),
        beam_size=5,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
    )
    if on_info is not None:
        # 原始元信息必须可观测：语言置信度、VAD 前后时长、
        # 实际模型与设备决定了结果能达到什么水平。
        on_info({
            "language": info.language,
            "language_probability": round(float(info.language_probability or 0), 4),
            "duration_ms": int(float(info.duration or 0) * 1000),
            "duration_after_vad_ms": int(float(
                getattr(info, "duration_after_vad", 0) or 0) * 1000),
            "model": os.environ.get("PAWREAD_ASR_MODEL", "small"),
            "device": os.environ.get("PAWREAD_ASR_DEVICE", "cpu"),
            "compute_type": os.environ.get("PAWREAD_ASR_COMPUTE_TYPE", "int8"),
            # faster-whisper 不输出说话人标签，这个能力边界要写死。
            "speaker_diarization": False,
        })
    count = 0
    for segment in segments:
        if should_stop is not None and should_stop():
            break          # 暂停：已回调的段都已落库，可续
        text = (segment.text or "").strip()
        if not text:
            continue
        raw_segment = {
            "start": segment.start, "end": segment.end, "text": text,
            "avg_logprob": getattr(segment, "avg_logprob", None),
            "no_speech_prob": getattr(segment, "no_speech_prob", None),
            "compression_ratio": getattr(segment, "compression_ratio", None),
            "temperature": getattr(segment, "temperature", None),
            "tokens": list(getattr(segment, "tokens", None) or []),
            "id": getattr(segment, "id", None),
            "seek": getattr(segment, "seek", None),
        }
        if count == 0 and on_info is not None:
            # 裸数据至少一条：模型对第一段的全部原始输出字段。
            on_info({"raw": raw_segment})
        on_segment(SubtitleSegment(
            start_ms=int(segment.start * 1000),
            end_ms=int(segment.end * 1000),
            text=text,
            avg_logprob=float(getattr(segment, "avg_logprob", 0) or 0),
            no_speech_prob=float(getattr(segment, "no_speech_prob", 0) or 0),
        ))
        count += 1
    return count
