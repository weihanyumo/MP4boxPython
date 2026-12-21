"""使用 PyAV 在后台解码，按轨道和文件偏移缓存预览结果。"""
import os
import struct
from collections import OrderedDict
from contextlib import closing
from fractions import Fraction

from .mpegts import PES
from .streams import MediaReader, file_stamp


def frame_pixels(av, frame, width, height):
    if isinstance(frame, av.AudioFrame):
        mono = av.AudioResampler(format="s16", layout="mono", rate=frame.sample_rate).resample(frame)
        if not mono:
            raise ValueError("没有可显示的音频样本。")
        pcm = mono[0]
        samples = struct.unpack_from(f"={pcm.samples}h", pcm.planes[0])
        return "audio", f"音频波形 · {frame.sample_rate} Hz · {frame.layout.name} · {frame.samples} 个采样", samples
    ratio = min(width / frame.width, height / frame.height)
    w, h = max(1, int(frame.width * ratio)), max(1, int(frame.height * ratio))
    image = frame.reformat(width=w, height=h, format="rgb24")
    plane = image.planes[0]
    stride = plane.line_size
    # RGB 平面有行对齐填充，Tk 的 PPM 数据必须紧密排列。
    raw = memoryview(plane)
    pixels = b"".join(raw[i*stride:i*stride + w*3] for i in range(h))
    ppm = f"P6\n{w} {h}\n255\n".encode("ascii") + pixels
    return "video", f"视频画面 · {frame.width} × {frame.height} · {frame.format.name}", ppm


def decode_frames(source, stamp, changes, frame, width, height, stop):
    """定位目标样本，之后按显示顺序继续输出，调用方用 send 传入本次取消信号。"""
    try:
        import av
    except ImportError as error:
        raise RuntimeError("画面和波形需要 PyAV，请运行 python -m pip install av 后重新打开。") from error
    # 先从目标前的关键帧开始。若容器索引让 seek 越过目标，再从头确认。
    ts = isinstance(frame, PES)
    options = {"format": "mpegts"} if ts else {"format": "mov", "options": {"ignore_editlist": "1"}}
    ticks = frame.pts if ts and frame.dts is None else frame.dts
    seconds = Fraction(ticks, frame.timescale) if ticks and frame.timescale else 0
    for try_seek in (True, False):
        if stop.is_set():
            return None
        with closing(MediaReader(source, stamp, changes, stop)) as reader:
            with av.open(reader, **options) as movie:
                stream = next((s for s in movie.streams if s.id == frame.track_id), None)
                if stream is None or stream.type not in ("audio", "video"):
                    if ts:
                        raise ValueError(f"无法解码 PID 0x{frame.track_id:04X}，可查看 PES 原始数据。")
                    raise ValueError("找不到对应的音视频轨道。独立分片请与初始化段一起打开。")
                # 视频直接回退到目标 DTS 前的关键帧，音频保留一秒预解码。
                start = seconds if stream.type == "video" else seconds - 1
                if ts and stream.type == "video":
                    # TS 通常没有关键帧索引，提前定位以保留解码所需的参考帧。
                    start -= 2
                seek = try_seek and start > 0
                if seek:
                    try:
                        movie.seek(int(start / stream.time_base), stream=stream, backward=True)
                    except (ValueError, OSError):
                        continue
                codec = stream.codec_context
                if codec is None:
                    raise ValueError("此编码没有可用的解码器。")
                if stream.type == "video":
                    codec.thread_count = min(8, os.cpu_count() or 1)
                    codec.thread_type = "AUTO"
                # 利用解码器传递源 packet 的文件位置，B 帧重排后仍能精确匹配。
                use_opaque = hasattr(codec, "copy_opaque")
                if use_opaque:
                    codec.copy_opaque = True
                target_pts = None
                found = matched = False
                for packet in movie.demux(stream):
                    if stop.is_set():
                        return None
                    pos = packet.pos
                    if ts and pos is not None:
                        pos = frame.packets.layout.packet_offset(pos)
                    if pos == frame.offset:
                        target_pts = packet.pts
                        found = True
                    if use_opaque and pos is not None:
                        packet.opaque = pos
                    for decoded in packet.decode():
                        if stop.is_set():
                            return None
                        origin = getattr(decoded, "opaque", None)
                        if not matched:
                            matched = (origin == frame.offset if origin is not None else
                                       target_pts is not None and decoded.pts == target_pts)
                            if not matched:
                                continue
                        if decoded.is_corrupt:
                            raise ValueError("解码器报告帧已损坏，请检查样本字节。")
                        stop = yield origin, frame_pixels(av, decoded, width, height)
                        reader.stop = stop
                    if seek and not found and pos is not None and pos > frame.offset:
                        break
                if matched:
                    return
                if not seek:
                    break
    raise ValueError("未能匹配该样本的解码输出，仍可在 Hex 页查看原始内容。")


class PreviewDecoder:
    """单个预览线程独占解码器，连续切帧时复用解码进度。"""
    MAX_ADVANCE = 8

    def __init__(self, source, stamp):
        self.source, self.stamp = source, stamp
        self.frames = self.last = None
        self.cache = OrderedDict()
        self.changes = self.size = None

    def close(self):
        self.close_frames()
        self.cache.clear()
        self.changes = self.size = None

    def close_frames(self):
        if self.frames is not None:
            self.frames.close()
            self.frames = self.last = None

    def decode(self, changes, frame, width, height, stop):
        if stop.is_set():
            return
        if self.stamp is not None and file_stamp(os.stat(self.source)) != self.stamp:
            self.close()
            raise OSError("源文件已改变，请重新打开。")
        if self.changes is not changes or self.size != (width, height):
            self.close()
            self.changes, self.size = changes, (width, height)

        key = (frame.track_id, frame.offset)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]

        # B 帧的文件位置与显示顺序可能不同，按 PTS 判断方向，按源位置确认命中。
        last = self.last
        if last and last.track_id == frame.track_id and self.can_advance(last, frame):
            for _ in range(self.MAX_ADVANCE):
                try:
                    offset, preview = self.frames.send(stop)
                except (StopIteration, ValueError, OSError):
                    break
                if offset is None or stop.is_set():
                    break
                self.remember(frame.track_id, offset, preview)
                if offset == frame.offset:
                    self.last = frame
                    return preview

        self.close_frames()
        if stop.is_set():
            return
        self.frames = decode_frames(self.source, self.stamp, changes, frame, width, height, stop)
        result = next(self.frames, None)
        if result is None:
            self.close_frames()
            return
        offset, preview = result
        if self.stamp is not None and preview[0] == "video":
            self.remember(frame.track_id, frame.offset, preview)
            if offset is not None:
                self.last = frame
                return preview
        self.close_frames()
        return preview

    def can_advance(self, last, frame):
        if last.pts is None or frame.pts is None or last.pts >= frame.pts:
            return False
        if isinstance(frame, PES):
            return abs(frame.index - last.index) <= self.MAX_ADVANCE
        return last.duration and frame.pts - last.pts <= self.MAX_ADVANCE * last.duration

    def remember(self, track_id, offset, preview):
        # 缓存的是缩放后的 RGB 数据，最多 16 帧、约 24 MiB。
        limit = min(16, (24 * 1024 * 1024) // (3 * self.size[0] * self.size[1]))
        self.cache[track_id, offset] = preview
        self.cache.move_to_end((track_id, offset))
        while len(self.cache) > limit:
            self.cache.popitem(last=False)
