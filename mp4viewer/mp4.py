"""ISO BMFF 结构、轨道索引和分片解析。"""
import io
import struct
import uuid
from collections import Counter
from datetime import datetime, timedelta

from . import nal
from .model import FrameInfo, Node
from .streams import read_at

# 描述与解码分开。未知 box 仍显示位置、长度和原始数据。
BOX_INFO = {
    "ftyp": "文件类型 | 声明主品牌和兼容的文件格式。品牌不等同于实际音视频编码。",
    "styp": "分段类型 | 声明当前媒体段兼容的封装规范。",
    "moov": "电影元数据 | 描述全局时间轴和各条轨道。普通 MP4 的样本索引也在这里。",
    "mvhd": "电影头 | 定义电影时间轴。tkhd 的时长与 elst 的片段长度使用这个时基。",
    "trak": "轨道 | 一路视频、音频或字幕。通过 tkhd.track_ID 与分片关联。",
    "tkhd": "轨道头 | 描述轨道编号、启用状态、显示尺寸和变换矩阵。",
    "edts": "编辑信息 | 将轨道的媒体时间映射到电影的播放时间轴。",
    "elst": "编辑列表 | segment_duration 使用 mvhd 时基，media_time 使用 mdhd 时基。-1 表示空编辑。",
    "mdia": "媒体信息 | 汇集本轨道的时基、媒体类型和样本索引。",
    "mdhd": "媒体头 | 本轨道的时间单位和原始媒体时长。应用编辑列表后播放时长可能不同。",
    "hdlr": "处理器 | handler_type 标识当前媒体或元数据的类型。",
    "minf": "媒体细节 | 包含媒体专用头、数据来源和样本表。",
    "vmhd": "视频媒体头 | 指定视频合成模式及操作颜色。",
    "smhd": "声音媒体头 | balance 为左右声道平衡，0 表示居中。",
    "nmhd": "空媒体头 | 当前媒体类型无需额外的媒体头字段。",
    "dinf": "数据来源 | 指定本轨道的媒体数据存放在哪里。",
    "dref": "数据引用表 | 采样条目的 data_reference_index 从 1 开始引用这里的条目。",
    "url ": "数据地址 | flags 的最低位为 1 时，媒体数据在当前文件内。",
    "urn ": "资源名称 | 给出媒体数据的资源名和地址。",
    "stbl": "样本表 | 组合时间、大小、块映射和字节偏移即可定位单个样本。",
    "stsd": "样本描述表 | 每个条目给出编码类型、解码参数及数据引用。",
    "stts": "解码时间表 | 每项描述一组连续样本。累加 sample_delta 得到解码时间 DTS。",
    "ctts": "显示时间偏移表 | PTS = DTS + sample_offset。版本 1 允许负偏移。",
    "stss": "同步样本表 | 样本序号从 1 开始。普通 MP4 缺少此表时，所有样本均视为同步样本。",
    "stsc": "样本到块的映射 | 从 first_chunk 起，直到下一项起始块之前，使用相同的每块样本数。",
    "stco": "块偏移表 | 32 位块起始字节位置。块内样本位置由 stsz 或 stz2 累加得到。",
    "co64": "大文件块偏移表 | 64 位块起始字节位置，适用于超过 4 GiB 的偏移。",
    "stsz": "样本大小表 | sample_size 为 0 时逐样本记录大小，否则全轨使用固定大小。",
    "stz2": "紧凑样本大小表 | 每个样本使用 4、8 或 16 位记录大小。",
    "sdtp": "样本依赖关系 | 每个字节描述一个样本的依赖和冗余信息。",
    "sgpd": "样本组描述 | 定义分组属性，sbgp 用索引将样本映射到组。",
    "sbgp": "样本分组 | 记录连续样本所属的组，索引 0 表示没有对应组。",
    "mdat": "媒体数据 | 存放编码后的样本。下方按索引列出本区域的样本，选中一行查看该样本的字节。",
    "free": "预留空间 | 可供改写元数据时使用，不参与解码。",
    "skip": "填充空间 | 读取时可跳过的字节。",
    "wide": "扩展预留 | QuickTime 为后续大尺寸 box 预留的空间。",
    "udta": "用户数据 | 可包含标题、作者、编码工具等信息。",
    "meta": "元数据 | hdlr 指定元数据格式，ilst 可包含具体标签。",
    "ilst": "元数据列表 | 每个子项代表一种标签，实际值通常存储在 data 中。",
    "©nam": "标题 | 作品或文件的名称。", "©ART": "艺术家 | 作品的创作者。",
    "©too": "编码工具 | 写入文件所用的软件。", "©alb": "专辑 | 作品所属专辑。",
    "data": "标签值 | 数据类型决定如何解释后续内容。",
    "mvex": "电影扩展 | 提供后续分片可继承的轨道默认值。",
    "mehd": "分片总时长 | 使用电影时间轴的时间单位。",
    "trex": "轨道扩展 | 本轨道所有分片的默认值，tfhd 与 trun 可以覆盖它们。",
    "sidx": "分段索引 | 从本 box 末尾加 first_offset 定位引用，再累加各项 referenced_size。",
    "moof": "电影分片 | 本段的索引。mfhd 给出顺序，traf 给出各轨样本布局。",
    "mfhd": "分片头 | sequence_number 标识分片顺序，可用于排查丢段或乱序。",
    "traf": "轨道分片 | 通过 tfhd 标识轨道，tfdt 定位时间，trun 描述样本。",
    "tfhd": "轨道分片头 | 给出本段的基地址及默认样本属性。未指定的值继承对应的 trex。",
    "tfdt": "解码起点 | 本段首个样本的 DTS，使用当前轨道的 mdhd 时基。",
    "trun": "连续样本 | 样本属性优先取 trun，其次 tfhd、trex。PTS = DTS + 合成偏移。",
    "mfra": "分片随机访问索引 | 按轨道记录可定位的分片位置。",
    "tfra": "轨道随机访问 | 通过时间和 moof 偏移定位分片中的样本。",
    "mfro": "随机访问索引大小 | 从文件末尾反向定位 mfra。",
    "emsg": "定时事件 | 描述与媒体时间关联的事件及消息。",
    "avc1": "H.264 视频 | avcC 保存解码初始化参数。",
    "avc3": "H.264 视频 | 参数集也可随样本传输。",
    "hvc1": "H.265 视频 | hvcC 保存解码初始化参数。",
    "hev1": "H.265 视频 | 参数集也可随样本传输。",
    "av01": "AV1 视频 | av1C 保存解码配置。", "vp09": "VP9 视频 | vpcC 保存解码配置。",
    "mp4a": "MPEG 音频 | 声道和采样率还需结合 esds 中的解码配置判断。",
    "Opus": "Opus 音频 | dOps 给出预跳过量和流配置。",
    "avcC": "AVC 解码配置 | 给出 Profile、Level、NAL 长度字段宽度以及 SPS/PPS 参数集。",
    "hvcC": "HEVC 解码配置 | 给出档次、级别、位深、色度采样以及 VPS/SPS/PPS 参数集。",
    "fiel": "场顺序 | 描述每个样本包含的场数及排列方式。",
    "dOps": "Opus 配置 | 描述音频流的预跳过量、输入采样率和声道映射。",
    "iods": "初始对象描述 | 提供对象描述符和播放配置。",
    "ac-3": "AC-3 音频 | dac3 中给出 AC-3 比特流参数。",
    "ec-3": "E-AC-3 音频 | dec3 描述增强型 AC-3 子流。",
    "mp4v": "MPEG-4 视频 | 编码初始化信息见 esds。",
    "wvtt": "WebVTT 字幕 | vttC 存储字幕初始化配置。",
    "av1C": "AV1 解码配置 | 记录序列配置和位深。",
    "esds": "基本流描述 | ObjectTypeIndication 描述编码系列，具体音频类型见 AudioSpecificConfig。",
    "btrt": "码率信息 | 编码器给出的缓冲区大小和码率，0 可能表示未指定。",
    "pasp": "像素宽高比 | 像素宽高比乘以图像宽高比得到显示宽高比。",
    "colr": "色彩信息 | 描述色彩原色、传递函数、矩阵系数及量化范围。",
    "mdcv": "母版显示信息 | HDR 母版显示器的原色、白点、最小及最大亮度。",
    "clli": "内容亮度信息 | HDR 内容的最大像素亮度及最大帧平均亮度。",
    "encv": "加密视频 | frma 指示原始编码，schm、tenc 描述保护方式。",
    "enca": "加密音频 | frma 指示原始编码，schm、tenc 描述保护方式。",
    "sinf": "保护信息 | 汇集原始格式、保护方案和参数。",
    "frma": "原始格式 | 加密前的样本编码类型。",
    "schm": "保护方案 | scheme_type 标识采用的保护方式。",
    "schi": "保护方案参数 | 包含 tenc 等与方案相关的参数。",
    "tenc": "轨道加密配置 | 指示保护状态、默认 KID 和初始化向量长度。",
    "pssh": "保护系统头 | SystemID 标识保护系统，KID 标识关联的密钥。",
    "senc": "样本加密信息 | 记录初始化向量，可按子样本列出明文和加密区域大小。",
    "saio": "辅助信息偏移 | 指向辅助数据，如样本加密信息。",
    "saiz": "辅助信息大小 | 按样本记录辅助信息所占字节。",
    "uuid": "自定义扩展 | 由 16 字节的用户类型标识其格式。",
}

CONTAINERS = set("moov trak mdia minf stbl udta edts moof traf dinf mvex sinf schi mfra ilst wave".split())
FULL_BOXES = set((
    "mvhd tkhd mdhd hdlr vmhd smhd nmhd elst dref stsd stts ctts stss stsz stz2 "
    "stsc stco co64 sdtp sgpd sbgp mehd trex mfhd tfhd tfdt trun sidx tfra mfro "
    "emsg esds iods schm tenc pssh saiz saio senc"
).split()) | {"url ", "urn "}
VIDEO_ENTRIES = set("avc1 avc3 hvc1 hev1 encv av01 vp08 vp09 mp4v dvhe dvh1".split())
AUDIO_ENTRIES = set("mp4a enca ac-3 ec-3 ac-4 Opus fLaC alac".split())


def fourcc(raw):
    return ''.join(chr(b) if b >= 32 else f"\\x{b:02x}" for b in raw)


def time_value(ticks, scale):
    if ticks is None:
        return "未知"
    if not scale:
        return f"{ticks} tick（时基未知）"
    return f"{ticks} tick  ({ticks / scale:.6f} s)"


def mp4_time(value):
    try:
        date = datetime(1904, 1, 1) + timedelta(seconds=value)
        return f"{value}  ({date:%Y-%m-%d %H:%M:%S} UTC)"
    except OverflowError:
        return f"{value}（日期越界）"


class Fields:
    """按大端顺序读取 box 的有效载荷。错误位置相对有效载荷起点。"""
    def __init__(self, data, pos=0):
        self.data = data
        self.pos = pos

    def take(self, n):
        end = self.pos + n
        if n < 0 or end > len(self.data):
            raise ValueError(f"偏移 +{self.pos} 需要 {n} B，仅剩 {len(self.data) - self.pos} B")
        value = self.data[self.pos:end]
        self.pos = end
        return value

    def unpack(self, fmt):
        spec = struct.Struct(">" + fmt)
        return spec.unpack(self.take(spec.size))

    def number(self, width=4, signed=False):
        return int.from_bytes(self.take(width), "big", signed=signed)

    def text(self):
        end = self.data.find(b'\x00', self.pos)
        if end < 0:
            raise ValueError(f"偏移 +{self.pos} 处的字符串缺少结束符")
        value = self.take(end - self.pos).decode("utf-8", "replace")
        self.pos += 1
        return value

    def rows(self, fmt, count):
        spec = struct.Struct(">" + fmt)
        return list(spec.iter_unpack(self.take(count * spec.size)))


def sample_flags(value):
    if value is None:
        return "未知"
    depends = ("未指定", "依赖其他样本", "独立解码", "保留值")[(value >> 24) & 3]
    sync = "非同步" if value & 0x10000 else "同步"
    return f"0x{value:08X} ({sync}, {depends})"


class Track:
    def __init__(self):
        self.timescale = 0
        self.handler_type = 'unknown'
        self.codec_type = "unknown"
        self.elst = []
        self.stts = []
        self.ctts = []
        self.stsz = []
        self.stsc = []
        self.stco = []
        self.stss = None
        self.trackID = 0
        self.nal_size = 4
        self.iv_size = None
        self.encrypted = False
        self.defaults = {}
        self.cumulativeTime = 0

    def calculate_frame_info(self, stream):
        total = len(self.stsz)
        if not total:
            return []
        if sum(n for n, _ in self.stts) != total:
            raise ValueError("stts 样本数与大小表不一致")
        if self.ctts and sum(n for n, _ in self.ctts) != total:
            raise ValueError("ctts 样本数与大小表不一致")
        if not self.stsc or self.stsc[0][0] != 1:
            raise ValueError("缺少从第 1 块开始的 stsc 映射")
        durations = (d for n, d in self.stts for _ in range(n))
        offsets = (d for n, d in self.ctts for _ in range(n))
        sync = set(self.stss) if self.stss is not None else None
        dts = 0
        frames = []
        for i, (first, count, _) in enumerate(self.stsc):
            stop = self.stsc[i + 1][0] if i + 1 < len(self.stsc) else len(self.stco) + 1
            if stop <= first or stop > len(self.stco) + 1 or not count:
                raise ValueError("stsc 引用了无效的块范围")
            for chunk in range(first - 1, stop - 1):
                pos = self.stco[chunk]
                for _ in range(count):
                    index = len(frames)
                    if index >= total:
                        raise ValueError("块中样本数超过大小表记录")
                    size = self.stsz[index]
                    duration = next(durations)
                    pts = dts + next(offsets, 0)
                    flag = self.handler_type
                    if self.handler_type == 'vide':
                        flag = '同步' if sync is None or index + 1 in sync else '非同步'
                        if self.codec_type == "avcc" and stream is not None and not self.encrypted:
                            flag = self.get_frame_type(stream, pos, size) or flag
                    frames.append(FrameInfo(index + 1, self.trackID, dts, pts, duration,
                                            pos, size, flag, self.timescale))
                    pos += size
                    dts += duration
        if len(frames) != total:
            raise ValueError("块中样本数少于大小表记录")
        return sorted(frames, key=lambda f: f.pts)

    def get_frame_type(self, file, offset, size):
        # 只在当前样本范围内找首个 VCL NAL。损坏的长度不能越过样本。
        end = offset + size
        while offset + self.nal_size < end:
            file.seek(offset)
            length = int.from_bytes(file.read(self.nal_size), "big")
            offset += self.nal_size
            if not length or offset + length > end:
                return None
            data = file.read(min(length, 32))
            if not data:
                return None
            if data[0] & 31 in (1, 5):
                return nal.avc_slice_type(data)
            offset += length


class MP4Parser:
    def __init__(self, stream, *, network=False, ask_timescale=None):
        self.stream = stream
        self.network = network
        self.ask_timescale = ask_timescale
        self.roots = []
        self.entry_counts = {}
        self.asked_timescale = set()
        self.timescale = self.duration = 0
        self.tracks = []
        self.current_track = None
        self.moof_start = 0
        self.next_data = None
        self.media_frames = None
        self.fragment_frames = []
        self.mdat_ranges = {}

    def parse(self):
        self.read_nested_boxes(0, self.stream.seek(0, io.SEEK_END))
        return self.roots

    def load_mdat(self, item):
        """普通 MP4 的逐样本索引仅在首次查看 mdat 时构建。"""
        if self.media_frames is None:
            self.media_frames = []
            self.media_errors = []
            for track in self.tracks:
                try:
                    stream = None if self.network else self.stream
                    self.media_frames.extend(track.calculate_frame_info(stream))
                except (ValueError, OSError) as error:
                    self.media_errors.append(f"轨道 {track.trackID} 无法定位样本 · {error}")
            self.media_frames.extend(self.fragment_frames)
        start, end = self.mdat_ranges[item]
        item.rows = [f for f in self.media_frames
                     if f.offset is not None and start <= f.offset < end
                     and f.size is not None and f.offset + f.size <= end]
        info = f"\n可定位样本数  {len(item.rows)}（轨道媒体时间，未应用 elst）"
        if not item.rows:
            info += "\n未找到可用索引，请检查 stbl、trun 或初始化段。"
        return info + "".join("\n" + error for error in self.media_errors)

    def read_nested_boxes(self, start, end, parent=None, parent_type="", depth=0):
        nodes = parent.children if parent else self.roots
        if depth > 48:
            raise ValueError("嵌套超过 48 层，停止展开")
        while start < end:
            remaining = end - start
            if remaining < 8:
                message = f"尾部剩余 {remaining} B，不足以构成 box 头。"
                if parent:
                    parent.description += "\n" + message
                else:
                    nodes.append(Node("不完整的头部", "?", start, remaining, message))
                break
            size, raw = struct.unpack(">I4s", read_at(self.stream, start, 8))
            kind = fourcc(raw)
            extra = ""
            header = 8
            if size == 1 and remaining >= 16:
                size = int.from_bytes(read_at(self.stream, start + 8, 8), "big")
                header = 16
                extra = "  (largesize)"
            elif size == 0:
                size = remaining
                extra = "  (size=0，延伸到末尾)"
            if kind == "uuid":
                header += 16
            invalid = size < header or size > remaining
            label = BOX_INFO.get(kind, "未识别类型").split(" | ", 1)[0]
            item = Node(f"{kind}  ·  {label}", kind, start, remaining if invalid else size)
            nodes.append(item)
            purpose = BOX_INFO.get(kind, "未识别的类型 | 可在右侧查看该 box 的原始字节。")
            title = f"{kind}  ·  {purpose}\n文件偏移  {start} (0x{start:X})    size  {size} B{extra}"
            if invalid:
                item.description = title + f"\n长度异常 · 头部需要 {header} B，父范围剩余 {remaining} B。"
                break
            pos = start + header
            end_pos = start + size
            title += f"\n头部  {header} B    有效载荷  {size - header} B    范围  [{pos}, {end_pos})"
            if kind == "uuid":
                title += f"\nuser_type  {uuid.UUID(bytes=read_at(self.stream, pos - 16, 16))}"
            item.description = title
            if kind == "mdat" and depth == 0 and pos < end_pos:
                self.mdat_ranges[item] = (pos, end_pos)
                item.description += "\n双击 Hex 数字修改单字节，或选中范围后点“编辑 mdat”。"
            try:
                child_start = self.read_contents(item, kind, parent_type, pos, end_pos)
                if child_start is not None:
                    self.read_nested_boxes(child_start, end_pos, item, kind, depth + 1)
                    children = item.children
                    names = Counter(c.kind for c in children)
                    summary = "  ".join(f"{key} × {n}" for key, n in names.items())
                    item.description += f"\n直接子项  {len(children)} 个    {summary}"
                    if item in self.entry_counts and self.entry_counts[item] != len(children):
                        item.description += "\n声明的条目数与实际子项数不一致。"
            except (ValueError, struct.error, IndexError, OverflowError, NotImplementedError) as error:
                item.description += f"\n字段解析未完成 · {error}"
            start = end_pos

    def read_contents(self, item, kind, parent, pos, end):
        size = end - pos
        if kind == "moof":
            self.moof_start = item.start
            self.next_data = self.moof_start
        if kind in ("trak", "traf"):
            self.current_track = None
        if kind in CONTAINERS or parent == "ilst":
            return pos
        if kind in {"mdat", "free", "skip", "wide", "uuid"}:
            return None
        if parent == "stsd":
            data = read_at(self.stream, pos, min(size, 78)) if size else b""
            text, consumed = self.parse_sample_entry(kind, data)
            item.description += "\n" + text
            if consumed is not None and consumed > size:
                raise ValueError(f"采样条目至少需要 {consumed} B")
            return pos + consumed if consumed is not None else None
        if kind in ("meta", "stsd", "dref"):
            prefix = read_at(self.stream, pos, min(size, 8)) if size else b""
            if kind == "meta" and prefix[4:8] == b"hdlr":
                item.description += "\nQuickTime 布局，无 FullBox 头。"
                return pos
            item.description += self.full_box(prefix)
            if kind == "meta":
                return pos + 4
            count = Fields(prefix, 4).number()
            self.entry_counts[item] = count
            item.description += f"\nentry_count  {count}（声明条目数）"
            return pos + 8
        if size > 64 * 1024 * 1024:
            item.description += "\n载荷超过 64 MiB，按页查看原始字节。"
            return None
        data = read_at(self.stream, pos, size) if size else b""
        if kind in FULL_BOXES:
            item.description += self.full_box(data)
        text = self.get_box_description(kind, data, item)
        if text:
            item.description += "\n" + text
        return None

    @staticmethod
    def full_box(data):
        version, flags = Fields(data).unpack("B3s")
        return f"\nFullBox    version  {version}    flags  0x{flags.hex().upper()}"

    def parse_sample_entry(self, kind, data):
        if kind in ("encv", "enca") and self.current_track:
            self.current_track.encrypted = True
        ref = Fields(data, 6).number(2)
        text = f"data_reference_index  {ref}（对应 dref）"
        if kind in VIDEO_ENTRIES:
            width, height, xres, yres, count, name, depth = Fields(data, 24).unpack("HHII4xH32sH2x")
            encoder = name[1:1 + min(31, name[0])].decode("utf-8", "replace")
            text += (f"\nwidth × height  {width} × {height} px（编码尺寸）"
                     f"\n分辨率  {xres / 65536:g} × {yres / 65536:g} dpi"
                     f"\nframe_count  {count}（每样本帧数）    depth  {depth} bit"
                     f"\ncompressorname  {encoder or '未指定'}")
            return text, 78
        if kind in AUDIO_ENTRIES:
            version, revision, vendor, channels, bits, mode, packet, rate = Fields(data, 8).unpack("HHIHHhHI")
            rate /= 65536
            if version == 2:
                rate, channels, bits = Fields(data, 32).unpack("dI4xI")
            text += (f"\n采样条目版本  {version}    revision  {revision}    vendor  0x{vendor:08X}"
                     f"\nchannelcount  {channels}    samplesize  {bits} bit"
                     f"\nsamplerate  {rate:g} Hz    compression_id  {mode}    packet_size  {packet}")
            return text, {0: 28, 1: 44, 2: 64}.get(version)
        return text, 8 if kind == "wvtt" else None

    def get_box_description(self, kind, data, item):
        if kind in ("ftyp", "styp"):
            major, minor = Fields(data).unpack("4sI")
            brands = "  ".join(fourcc(data[i:i+4]) for i in range(8, len(data), 4))
            return (f"major_brand  {fourcc(major)}（主品牌）\nminor_version  {minor} (0x{minor:08X})"
                    f"\ncompatible_brands  {brands or '无'}")
        if kind in ("mvhd", "mdhd", "tkhd"):
            return self.describe_header(kind, data)
        if kind in ("stts", "ctts", "stsz", "stz2", "stsc", "stss", "stco", "co64", "elst"):
            return self.describe_table(kind, data, item)
        if kind == "trun":
            return self.get_trun_description(data, item)
        if kind == "sidx":
            start, size = item.start, item.size
            return self.get_sidx_description(start, size, data, item)
        if kind in ("saio", "saiz", "senc"):
            return self.describe_aux(kind, data, item)
        method = getattr(self, f"get_{kind}_description", None)
        if method:
            return method(data)
        return self.describe_extra(kind, data, item)

    def describe_header(self, kind, data):
        version = data[0]
        if version not in (0, 1):
            raise ValueError(f"不支持的头部版本 {version}")
        f = Fields(data, 4)
        width = 8 if version else 4
        creation, modification = f.number(width), f.number(width)
        lines = [f"creation_time  {mp4_time(creation)}", f"modification_time  {mp4_time(modification)}"]
        if kind == "tkhd":
            track_id = f.number()
            f.take(4)
            self.current_track = self.get_or_create_track(track_id)
            flags = int.from_bytes(data[1:4], "big")
            states = [label for bit, label in [(1, "启用"), (2, "参与播放"), (4, "预览"), (8, "保持宽高比")] if flags & bit]
            lines.append(f"track_ID  {track_id}    标志  {'、'.join(states) or '未启用'}")
            scale = self.timescale
            lines.append(f"电影时基  {scale or '未知'} tick/s")
        else:
            scale = f.number()
            if kind == "mvhd":
                self.timescale = scale
            elif self.current_track:
                self.current_track.timescale = scale
            lines.append(f"timescale  {scale} tick/s（每秒的时间单位数）")
        duration = f.number(width)
        unknown = duration == (1 << (8 * width)) - 1
        lines.append("duration  " + ("未指定" if unknown else time_value(duration, scale)))
        if kind == "mdhd":
            code, quality = f.unpack("HH")
            chars = [(code >> shift) & 31 for shift in (10, 5, 0)]
            lang = ''.join(chr(96 + v) for v in chars) if all(1 <= v <= 26 for v in chars) else "未指定"
            lines.append(f"language  {lang} (0x{code:04X})    pre_defined  {quality}")
        else:
            if kind == "mvhd":
                self.duration = duration
                rate, volume = f.unpack("ih10x")
                lines.append(f"rate  {rate / 65536:g} 倍（建议播放速率）")
            else:
                layer, alternate, volume = f.unpack("8xhhh2x")
                lines.append(f"layer  {layer}（显示层）    alternate_group  {alternate}（互斥组）")
            lines.append(f"volume  {volume / 256:g}（1 为正常音量）")
            matrix = f.unpack("9i")
            values = [value / (1 << (30 if i % 3 == 2 else 16)) for i, value in enumerate(matrix)]
            lines.append("matrix  显示变换矩阵（已换算定点数）")
            lines.extend("    " + "    ".join(f"{v:g}" for v in values[i:i+3]) for i in (0, 3, 6))
            if kind == "mvhd":
                f.take(24)
                lines.append(f"next_track_ID  {f.number()}（下一轨道编号）")
            else:
                w, h = f.unpack("II")
                lines.append(f"width × height  {w / 65536:g} × {h / 65536:g}（轨道显示尺寸）")
        return "\n".join(lines)

    def get_hdlr_description(self, data):
        handler = fourcc(Fields(data, 8).take(4))
        if self.current_track and self.current_track.handler_type == "unknown":
            self.current_track.handler_type = handler
        name = data[24:].split(b'\0')[0].decode("utf-8", "replace")
        label = {"vide": "视频", "soun": "音频", "subt": "字幕", "text": "文本",
                 "sbtl": "字幕", "hint": "提示轨", "mdir": "元数据", "mdta": "元数据"}
        return f"handler_type  {handler}（{label.get(handler, '其他')}）\nname  {name or '未指定'}"

    def describe_table(self, kind, data, item):
        track = self.current_track
        scale = track.timescale if track else 0
        f = Fields(data, 4)
        version = data[0]
        if kind in ("stsz", "stz2"):
            field, count = f.unpack("II")
            if kind == "stsz":
                if field and count > 10000000:
                    raise ValueError(f"固定样本数 {count} 超出展开上限，单个样本 {field} B")
                rows = [field] * count if field else [v for v, in f.rows("I", count)]
                mode = f"sample_size  {field} B" if field else "sample_size  0（可变大小）"
            else:
                bits = field & 255
                mode = f"field_size  {bits} bit"
                if bits == 4:
                    raw = f.take((count + 1) // 2)
                    rows = [v for b in raw for v in (b >> 4, b & 15)][:count]
                elif bits in (8, 16):
                    rows = [v for v, in f.rows("B" if bits == 8 else "H", count)]
                else:
                    raise ValueError(f"无效的 field_size {bits}")
            if track:
                track.stsz = rows
            item.rows, item.format_row = (rows, lambda i, v: f"样本 #{i}    {v} B")
            summary = f"sample_count  {count}    {mode}\n样本总大小  {sum(rows)} B"
            if rows:
                summary += f"    最小 {min(rows)} B    最大 {max(rows)} B    平均 {sum(rows) / count:.1f} B"
            return summary

        count = f.number()
        formats = {"stts": "II", "ctts": "Ii" if version == 1 else "II", "stsc": "III",
                   "stco": "I", "co64": "Q", "stss": "I", "elst": "Qqi" if version == 1 else "Iii"}
        rows = f.rows(formats[kind], count)
        lines = [f"entry_count  {count}"]
        if kind in ("stco", "co64", "stss"):
            rows = [v for v, in rows]
            if kind == "stss":
                fmt = lambda i, v: f"#{i}    同步样本 sample_number  {v}"
            else:
                fmt = lambda i, v: f"块 #{i}    chunk_offset  {v} B (0x{v:X})"
        elif kind in ("stts", "ctts"):
            samples = sum(n for n, _ in rows)
            lines.append(f"覆盖样本数  {samples}    轨道时基  {scale or '未知'} tick/s")
            if kind == "stts":
                total = sum(n * d for n, d in rows)
                lines.append("总解码时长  " + time_value(total, scale))
                if total and scale:
                    lines.append(f"平均样本率  {samples * scale / total:.3f} 样本/s")
                field = "sample_delta"
            else:
                field = "sample_offset"
            fmt = lambda i, v: f"#{i}    sample_count {v[0]}    {field}  {time_value(v[1], scale)}"
        elif kind == "stsc":
            fmt = lambda i, v: (f"#{i}    first_chunk {v[0]}    samples_per_chunk {v[1]}"
                                f"    sample_description_index {v[2]}（stsd）")
        else:
            def fmt(i, v):
                media_scale = track.timescale if track else 0
                media = "空编辑 (-1)" if v[1] == -1 else time_value(v[1], media_scale)
                return (f"#{i}    segment_duration {time_value(v[0], self.timescale)}"
                        f"    media_time {media}    media_rate {v[2] / 65536:g}")
        if track:
            setattr(track, "stco" if kind == "co64" else kind, rows)
        item.rows, item.format_row = rows, fmt
        return "\n".join(lines)

    def get_sidx_description(self, start, size, data, item):
        f = Fields(data, 4)
        ref, scale = f.unpack("II")
        pts, first = f.unpack("QQ" if data[0] else "II")
        count, = f.unpack("2xH")
        rows = []
        pos = start + size + first
        for value, duration, sap in f.rows("III", count):
            length = value & 0x7fffffff
            target = "子索引" if value >> 31 else "媒体段"
            rows.append(f"{target}  @{pos}    {length} B    时长 {time_value(duration, scale)}"
                        f"    starts_with_SAP {sap >> 31}    SAP_type {(sap >> 28) & 7}"
                        f"    SAP_delta_time {sap & 0xfffffff}")
            pos += length
        item.rows, item.format_row = rows, lambda i, line: f"#{i}    {line}"
        return (f"reference_ID  {ref}    timescale  {scale} tick/s"
                f"\nearliest_presentation_time  {time_value(pts, scale)}"
                f"\nfirst_offset  {first} B    reference_count  {count}")

    def get_or_create_track(self, track_id):
        for track in self.tracks:
            if track.trackID == track_id:
                return track
        track = Track()
        track.trackID = track_id
        self.tracks.append(track)
        return track

    def get_trex_description(self, data):
        track_id, desc, duration, size, flags = Fields(data, 4).unpack("5I")
        track = self.get_or_create_track(track_id)
        track.defaults = dict(description=desc, duration=duration, size=size, flags=flags)
        return (f"track_ID  {track_id}    default_sample_description_index  {desc}"
                f"\ndefault_sample_duration  {time_value(duration, track.timescale)}"
                f"\ndefault_sample_size  {size} B\ndefault_sample_flags  {sample_flags(flags)}")

    def get_tfhd_description(self, data):
        flags = int.from_bytes(data[1:4], "big")
        f = Fields(data, 4)
        track_id = f.number()
        track = self.get_or_create_track(track_id)
        defaults = track.defaults.copy()
        lines = [f"track_ID  {track_id}    {track.handler_type}"]
        if not track.timescale and track_id not in self.asked_timescale:
            self.asked_timescale.add(track_id)
            if self.ask_timescale is not None:
                track.timescale = self.ask_timescale(track_id) or 0
        if flags & 1:
            base, source = f.number(8), "显式指定"
        elif flags & 0x020000:
            base, source = self.moof_start, "default-base-is-moof"
        else:
            base, source = self.next_data, "首轨取 moof 起点，后续轨取前一轨数据末尾"
        lines.append(f"base_data_offset  {base if base is not None else '未知'}（{source}）")
        if flags & 0x010000:
            lines.append("duration-is-empty  本分片无样本")
        for mask, key, label in ((2, 'description', 'sample_description_index'),
                                 (8, 'duration', 'default_sample_duration'),
                                 (16, 'size', 'default_sample_size'),
                                 (32, 'flags', 'default_sample_flags')):
            if flags & mask:
                defaults[key] = f.number()
            if key in defaults:
                value = defaults[key]
                if key == "flags":
                    value = sample_flags(value)
                elif key == "duration":
                    value = time_value(value, track.timescale)
                elif key == "size":
                    value = f"{value} B"
                origin = "tfhd" if flags & mask else "trex"
                lines.append(f"{label}  {value}（{origin}）")
        self.current_track = track
        self.fragment_defaults = defaults
        self.base_data_offset = self.next_data = base
        return "\n".join(lines)

    def get_tfdt_description(self, data):
        dts = Fields(data, 4).number(8 if data[0] else 4)
        track = self.current_track
        if track:
            track.cumulativeTime = dts
        return f"baseMediaDecodeTime  {time_value(dts, track.timescale if track else 0)}"

    def get_trun_description(self, data, item):
        track = self.current_track
        if not track:
            raise ValueError("本 traf 缺少有效的 tfhd")
        flags = int.from_bytes(data[1:4], "big")
        f = Fields(data, 4)
        count = f.number()
        lines = [f"track_ID  {track.trackID}    sample_count  {count}    轨道时基  {track.timescale or '未知'} tick/s"]
        pos = self.next_data
        if flags & 1:
            relative = f.number(signed=True)
            base = self.base_data_offset
            pos = base + relative if base is not None else None
            lines.append(f"data_offset  {relative:+d} B    首样本绝对位置  {pos if pos is not None else '未知'}")
        first_flags = f.number() if flags & 4 else None
        if first_flags is not None:
            lines.append(f"first_sample_flags  {sample_flags(first_flags)}")
        labels = [key for mask, key in ((0x100, "duration"), (0x200, "size"), (0x400, "flags"),
                                        (0x800, "composition_time_offset")) if flags & mask]
        if count > 1000000 or count * len(labels) * 4 > len(data) - f.pos:
            raise ValueError(f"样本数 {count} 超过载荷长度或单次展开上限")
        lines.append("逐样本字段  " + (", ".join(labels) or "全部使用默认值"))
        frames = []
        if track.cumulativeTime is not None:
            lines.append("首样本 DTS  " + time_value(track.cumulativeTime, track.timescale))
        lines.append("时间取轨道原值，未应用编辑列表或播放器时间平移。")
        start = pos
        defaults = self.fragment_defaults
        dts = track.cumulativeTime
        for i in range(count):
            duration = f.number() if flags & 0x100 else defaults.get("duration")
            size = f.number() if flags & 0x200 else defaults.get("size")
            value = f.number() if flags & 0x400 else defaults.get("flags")
            if i == 0 and first_flags is not None:
                value = first_flags
            cto = f.number(signed=data[0] == 1) if flags & 0x800 else 0
            pts = dts + cto if dts is not None else None
            label = sample_flags(value)
            if flags & 0x800:
                label += f"  CTO {cto} tick"
            frames.append(FrameInfo(i + 1, track.trackID, dts, pts, duration, pos, size, label, track.timescale))
            dts = dts + duration if dts is not None and duration is not None else None
            pos = pos + size if pos is not None and size is not None else None
        if pos is not None:
            lines.append(f"样本数据范围  [{start}, {pos})    合计 {pos - start} B")
        else:
            lines.append("样本大小或基地址未知，无法完整定位。")
        if dts is not None:
            lines.append("解码时长  " + time_value(dts - track.cumulativeTime, track.timescale))
        self.next_data = pos
        track.cumulativeTime = dts
        item.rows = frames
        self.fragment_frames.extend(frames)
        return "\n".join(lines)

    def get_pssh_description(self, data):
        f = Fields(data, 4)
        system = uuid.UUID(bytes=f.take(16))
        names = {"edef8ba9-79d6-4ace-a3c8-27dcd51d21ed": "Widevine",
                 "9a04f079-9840-4286-ab92-e65be0885f95": "PlayReady",
                 "1077efec-c0b2-4d02-ace3-3c1e52e2fb4b": "Common SystemID"}
        lines = [f"SystemID  {system}  {names.get(str(system), '')}"]
        if data[0] == 1:
            count = f.number()
            kids = f.take(count * 16)
            lines.append(f"KID_count  {count}")
            for i in range(min(count, 32)):
                lines.append(f"KID #{i+1}  {uuid.UUID(bytes=kids[i*16:i*16+16])}")
            if count > 32:
                lines.append("其余 KID 请查看原始字节。")
        length = f.number()
        payload = f.take(length)
        lines.append(f"DataSize  {length} B    数据预览  {payload[:48].hex(' ')}")
        return "\n".join(lines)

    def get_tenc_description(self, data):
        f = Fields(data, 5)
        pattern, protected, iv_size = f.unpack("BBB")
        kid = uuid.UUID(bytes=f.take(16))
        if self.current_track:
            self.current_track.iv_size = iv_size
        lines = [f"default_isProtected  {protected}", f"default_Per_Sample_IV_Size  {iv_size} B",
                 f"default_KID  {kid}"]
        if data[0]:
            lines.append(f"每组加密块数  {pattern >> 4}    跳过块数  {pattern & 15}")
        if protected and not iv_size:
            lines.append("constant_IV  " + f.take(f.number(1)).hex())
        return "\n".join(lines)

    def describe_aux(self, kind, data, item):
        flags = int.from_bytes(data[1:4], "big")
        f = Fields(data, 4)
        lines = []
        if kind in ("saio", "saiz") and flags & 1:
            lines.append(f"aux_info_type  {fourcc(f.take(4))}    parameter  {f.number()}")
        if kind == "saio":
            count = f.number()
            lines.append(f"entry_count  {count}")
            offsets = f.rows("Q" if data[0] else "I", count)
            item.rows, item.format_row = offsets, lambda i, row: f"#{i}    offset  {row[0]} B"
        elif kind == "saiz":
            default, count = f.unpack("BI")
            lines.append(f"default_sample_info_size  {default} B    sample_count  {count}")
            if not default:
                item.rows, item.format_row = f.take(count), lambda i, value: f"#{i}    辅助信息  {value} B"
        else:
            iv_size = self.current_track.iv_size if self.current_track else None
            if flags & 1:
                algorithm, iv_size = f.number(3), f.number(1)
                lines.append(f"AlgorithmID  {algorithm}    KID  {uuid.UUID(bytes=f.take(16))}")
            count = f.number()
            lines.append(f"sample_count  {count}")
            if iv_size is None and not flags & 2 and count and len(data) - f.pos in (count * 8, count * 16):
                iv_size = (len(data) - f.pos) // count
                lines.append("根据剩余长度推断 IV 长度")
            if iv_size not in (0, 8, 16):
                return "\n".join(lines + ["IV 长度未知，请结合 tenc 查看。"])
            lines.append(f"IV 大小  {iv_size} B")
            rows = []
            if iv_size or flags & 2:
                for i in range(count):
                    label = f"IV  {f.take(iv_size).hex()}" if iv_size else "常量 IV"
                    if flags & 2:
                        pairs = f.rows("HI", f.number(2))
                        label += "    子样本 (明文 B, 加密 B)  " + str(pairs)
                    rows.append(label)
                item.rows, item.format_row = rows, lambda i, value: f"#{i}    {value}"
        return "\n".join(lines)

    def describe_extra(self, kind, data, item):
        f = Fields(data, 4 if kind in FULL_BOXES else 0)
        if kind == "mfhd":
            return f"sequence_number  {f.number()}"
        if kind == "mehd":
            return "fragment_duration  " + time_value(f.number(8 if data[0] else 4), self.timescale)
        if kind == "mfro":
            return f"mfra_size  {f.number()} B"
        if kind == "tfra":
            track_id, widths, count = f.unpack("III")
            width = 8 if data[0] else 4
            rows = []
            for _ in range(count):
                ts, pos = f.number(width), f.number(width)
                traf, trun, sample = [f.number(1 + ((widths >> shift) & 3)) for shift in (4, 2, 0)]
                rows.append(f"time {ts} tick    moof_offset {pos}    traf {traf}    trun {trun}    sample {sample}")
            item.rows, item.format_row = rows, lambda i, row: f"#{i}    {row}"
            return f"track_ID  {track_id}    number_of_entry  {count}"
        if kind == "emsg":
            if data[0]:
                scale, pts, duration, event = f.unpack("IQII")
                uri, value = f.text(), f.text()
            else:
                uri, value = f.text(), f.text()
                scale, pts, duration, event = f.unpack("IIII")
            label = "presentation_time" if data[0] else "presentation_time_delta"
            return (f"scheme_id_uri  {uri}\nvalue  {value}    id  {event}\ntimescale  {scale} tick/s"
                    f"\n{label}  {time_value(pts, scale)}\nevent_duration  {time_value(duration, scale)}"
                    f"\nmessage_data  {len(data) - f.pos} B")
        if kind == "vmhd":
            mode, r, g, b = f.unpack("4H")
            return f"graphicsmode  {mode}    opcolor  ({r}, {g}, {b})"
        if kind == "smhd":
            return f"balance  {f.number(2, signed=True) / 256:g}（8.8 定点数）"
        if kind == "url ":
            return "数据来源  当前文件" if data[3] & 1 else "location  " + f.text()
        if kind == "urn ":
            return f"name  {f.text()}\nlocation  {f.text()}"
        if kind == "data":
            type_code, locale = f.unpack("II")
            value = data[8:]
            if type_code in (1, 2):
                text = value[:4096].decode("utf-8" if type_code == 1 else "utf-16-be", "replace")
            elif type_code in (21, 22) and len(value) <= 8:
                text = str(int.from_bytes(value, "big", signed=type_code == 21))
            else:
                text = f"{len(value)} B    {value[:32].hex(' ')}"
            return f"数据类型  {type_code}    locale  {locale}\n值  {text}"
        if kind == "sdtp":
            item.rows, item.format_row = data[4:], lambda i, v: (
                f"#{i}    is_leading {v >> 6}    depends_on {(v >> 4) & 3}"
                f"    is_depended_on {(v >> 2) & 3}    has_redundancy {v & 3}")
            return f"样本数  {len(data) - 4}"
        if kind in ("sbgp", "sgpd"):
            lines = [f"grouping_type  {fourcc(f.take(4))}"]
            if kind == "sgpd":
                if data[0] >= 1:
                    lines.append(f"default_length  {f.number()} B")
                if data[0] >= 2:
                    lines.append(f"default_sample_description_index  {f.number()}")
                lines.append(f"entry_count  {f.number()}")
            else:
                if data[0] == 1:
                    lines.append(f"grouping_type_parameter  {f.number()}")
                count = f.number()
                lines.append(f"entry_count  {count}")
                item.rows, item.format_row = f.rows("II", count), lambda i, v: (
                    f"#{i}    sample_count {v[0]}    group_description_index {v[1]}")
            return "\n".join(lines)
        if kind == "frma":
            return "data_format  " + fourcc(f.take(4))
        if kind == "schm":
            text = f"scheme_type  {fourcc(f.take(4))}    scheme_version  0x{f.number():08X}"
            return text + ("\nscheme_uri  " + f.text() if data[3] & 1 else "")
        if kind == "fiel":
            fields, order = f.unpack("BB")
            label = {1: "逐行", 2: "隔行"}.get(fields, "未知")
            return f"field_count  {fields}（{label}）    field_order  {order}"
        if kind == "pasp":
            w, h = f.unpack("II")
            return f"hSpacing  {w}    vSpacing  {h}\n像素宽高比  {w}:{h}"
        if kind == "btrt":
            buf, peak, avg = f.unpack("III")
            return f"bufferSizeDB  {buf} B\nmaxBitrate  {peak} bit/s\navgBitrate  {avg} bit/s"
        if kind == "colr":
            key = fourcc(f.take(4))
            lines = [f"colour_type  {key}"]
            if key in ("nclx", "nclc"):
                p, t, m = f.unpack("HHH")
                primaries = {1: "BT.709", 9: "BT.2020", 12: "Display P3"}
                transfer = {1: "BT.709", 13: "sRGB", 16: "PQ", 18: "HLG"}
                matrix = {0: "RGB", 1: "BT.709", 9: "BT.2020 NCL", 10: "BT.2020 CL"}
                lines.extend([f"colour_primaries  {p} {primaries.get(p, '')}",
                              f"transfer_characteristics  {t} {transfer.get(t, '')}",
                              f"matrix_coefficients  {m} {matrix.get(m, '')}"])
                if key == "nclx":
                    lines.append("量化范围  " + ("全范围" if f.number(1) & 128 else "有限范围"))
            return "\n".join(lines)
        if kind == "clli":
            peak, avg = f.unpack("HH")
            return f"MaxCLL  {peak} nit\nMaxFALL  {avg} nit"
        if kind == "av1C":
            version, config, flags, delay = f.unpack("4B")
            depth = 8 if not flags & 64 else (12 if flags & 32 else 10)
            return (f"version  {version & 127}    seq_profile  {config >> 5}    seq_level_idx_0  {config & 31}"
                    f"\n位深  {depth} bit    monochrome  {(flags >> 4) & 1}    configOBUs  {len(data) - 4} B")
        if kind == "dOps":
            version, channels, skip, rate, gain, mapping = f.unpack("BBHIhB")
            return (f"version  {version}    声道数  {channels}    pre_skip  {skip} 样本"
                    f"\n输入采样率  {rate} Hz    增益  {gain / 256:g} dB    映射族  {mapping}")
        if data:
            return "载荷预览  " + data[:32].hex(" ").upper() + (" …" if len(data) > 32 else "")

    @staticmethod
    def read_descriptor(f):
        tag = f.number(1)
        size = 0
        for _ in range(4):
            b = f.number(1)
            size = (size << 7) | (b & 127)
            if not b & 128:
                return tag, Fields(f.take(size))
        raise ValueError("描述符长度占用超过 4 字节")

    def get_iods_description(self, data):
        tag, f = self.read_descriptor(Fields(data, 4))
        flags = f.number(2)
        return (f"tag  0x{tag:02X}    描述符大小  {len(f.data)} B"
                f"\nobjectDescriptorID  {flags >> 6}    URL_flag  {(flags >> 5) & 1}")

    def get_esds_description(self, data):
        tag, es = self.read_descriptor(Fields(data, 4))
        lines = [f"ES_Descriptor  0x{tag:02X}    {len(es.data)} B"]
        if tag == 3:
            es_id, flags = es.unpack("HB")
            lines.append(f"ES_ID  {es_id}    streamPriority  {flags & 31}")
            if flags & 128:
                lines.append(f"dependsOn_ES_ID  {es.number(2)}")
            if flags & 64:
                es.take(es.number(1))
            if flags & 32:
                lines.append(f"OCR_ES_Id  {es.number(2)}")
            tag, es = self.read_descriptor(es)
        if tag != 4:
            return "\n".join(lines)
        obj, stream_type = es.unpack("BB")
        lines.extend([f"DecoderConfigDescriptor  0x04    {len(es.data)} B",
                      f"objectTypeIndication  0x{obj:02X}    streamType  {stream_type >> 2}",
                      f"bufferSizeDB  {es.number(3)} B",
                      f"maxBitrate  {es.number()} bit/s    avgBitrate  {es.number()} bit/s"])
        if es.pos < len(es.data):
            tag, cfg = self.read_descriptor(es)
            lines.append(f"解码配置  tag 0x{tag:02X}    {len(cfg.data)} B    {cfg.data[:32].hex(' ')}")
            if tag == 5 and obj in (0x40, 0x66, 0x67, 0x68):
                bits = nal.BitReader(cfg.data)
                profile = bits.read_bits(5)
                if profile == 31:
                    profile = 32 + bits.read_bits(6)
                types = {1: "AAC Main", 2: "AAC LC", 3: "AAC SSR", 5: "SBR", 29: "PS"}
                i = bits.read_bits(4)
                rates = [96000, 88200, 64000, 48000, 44100, 32000, 24000,
                         22050, 16000, 12000, 11025, 8000, 7350, "保留", "保留"]
                rate = bits.read_bits(24) if i == 15 else rates[i]
                channels = bits.read_bits(4)
                lines.extend([f"audioObjectType  {profile}  {types.get(profile, '')}",
                              f"samplingFrequencyIndex  {i}    采样率  {rate} Hz",
                              f"channelConfiguration  {channels}（0 时需结合 PCE）"])
        return "\n".join(lines)

    def get_mdcv_description(self, data):
        f = Fields(data)
        lines = []
        for label in ("绿色原色", "蓝色原色", "红色原色", "白点"):
            x, y = f.unpack("HH")
            lines.append(f"{label}  ({x / 50000:.5f}, {y / 50000:.5f})")
        highest, lowest = f.unpack("II")
        lines.append(f"亮度范围  {lowest / 10000:.4f} ~ {highest / 10000:.4f} nit")
        return "\n".join(lines)

    def get_avcC_description(self, data):
        f = Fields(data)
        version, profile, compat, level, length, count = f.unpack("6B")
        nal_size = (length & 3) + 1
        if self.current_track:
            self.current_track.codec_type = "avcc"
            self.current_track.nal_size = nal_size
        profiles = {66: "Baseline", 77: "Main", 88: "Extended", 100: "High",
                    110: "High 10", 122: "High 4:2:2", 244: "High 4:4:4 Predictive"}
        lines = [f"configurationVersion  {version}    profile  {profile} {profiles.get(profile, '')}",
                 f"兼容性  0x{compat:02X}    level_idc  {level} (Level {level / 10:.1f})",
                 f"NAL 长度字段  {nal_size} B"]
        self.describe_nals(f, count & 31, "SPS", nal.parse_sps, lines)
        self.describe_nals(f, f.number(1), "PPS", nal.parse_pps, lines)
        return "\n".join(lines)

    def get_hvcC_description(self, data):
        f = Fields(data)
        version, profile, compatibility = f.unpack("BBI")
        constraints = f.number(6)
        level, spatial, parallel, chroma, luma, chroma_depth, rate, packed, arrays = f.unpack("BHBBBBHBB")
        if self.current_track:
            self.current_track.codec_type = "hvcc"
            self.current_track.nal_size = (packed & 3) + 1
        names = {1: "Main", 2: "Main 10", 3: "Main Still Picture", 4: "Range Extensions"}
        formats = ("单色", "4:2:0", "4:2:2", "4:4:4")
        lines = [f"configurationVersion  {version}    profile_space  {profile >> 6}",
                 f"profile_idc  {profile & 31} {names.get(profile & 31, '')}    tier  {'High' if profile & 32 else 'Main'}",
                 f"general_level_idc  {level} (Level {level / 30:g})",
                 f"兼容性  0x{compatibility:08X}    约束  0x{constraints:012X}",
                 f"色度采样  {formats[chroma & 3]}    亮度位深  {8 + (luma & 7)}    色度位深  {8 + (chroma_depth & 7)}",
                 f"min_spatial_segmentation_idc  {spatial & 4095}    parallelismType  {parallel & 3}",
                 f"avgFrameRate  {rate} (单位 1/256 fps)    numTemporalLayers  {(packed >> 3) & 7}",
                 f"NAL 长度字段  {(packed & 3) + 1} B    参数数组数  {arrays}"]
        for _ in range(arrays):
            kind, count = f.unpack("BH")
            name = {32: "VPS", 33: "SPS", 34: "PPS", 39: "前缀 SEI", 40: "后缀 SEI"}.get(kind & 63, f"NAL {kind & 63}")
            self.describe_nals(f, count, name, nal.parse_hevc_sps if name == "SPS" else None, lines)
        return "\n".join(lines)

    def describe_nals(self, f, count, name, parser, lines):
        lines.append(f"{name} 数量  {count}")
        for i in range(count):
            unit = f.take(f.number(2))
            if i >= 8:
                if i == 8:
                    lines.append(f"另有 {count - 8} 项，请查看原始字节。")
                continue
            suffix = " …" if len(unit) > 64 else ""
            lines.append(f"{name} #{i+1}    {len(unit)} B    {unit[:64].hex(' ').upper()}{suffix}")
            if parser:
                try:
                    rbsp = unit.replace(b"\x00\x00\x03", b"\x00\x00")
                    fields = parser(rbsp)
                    lines.extend(f"    {k}  {v}" for k, v in fields.items())
                except (ValueError, NotImplementedError) as error:
                    lines.append(f"    {name} 详细解析未完成 · {error}")
