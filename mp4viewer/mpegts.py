"""MPEG-TS 包、节目表与 PES 索引。只保留包位置和头部信息，按需读取载荷。"""
from dataclasses import dataclass
from struct import Struct

from .model import FrameInfo, Node
from .nal import annex_b_type
from .streams import read_at

STREAM_TYPES = {
    0x01: "MPEG-1 视频", 0x02: "MPEG-2 视频", 0x03: "MPEG-1 音频", 0x04: "MPEG-2 音频",
    0x06: "私有数据", 0x0F: "AAC ADTS", 0x10: "MPEG-4 视频", 0x11: "AAC LATM",
    0x15: "ID3", 0x1B: "H.264 / AVC", 0x24: "H.265 / HEVC", 0x33: "H.266 / VVC",
    0x81: "AC-3", 0x87: "E-AC-3",
}
SYSTEM_PIDS = {0: "PAT", 1: "CAT", 0x10: "NIT", 0x11: "SDT / BAT", 0x12: "EIT",
               0x14: "TDT / TOT", 0x1FFF: "空包"}


@dataclass(frozen=True)
class Layout:
    stride: int
    start: int

    def packet_offset(self, pos):
        # FFmpeg 有时将上个包末尾（含纠错尾部之前）或同步字节作为位置。
        delta = (pos - self.start) % self.stride
        if self.stride == 204 and delta == 188:
            return pos + 16
        if self.stride == 192 and delta == 4:
            return pos - 4
        return pos

    @property
    def prefix(self):
        return 4 if self.stride == 192 else 0


def detect_ts(data):
    """按连续同步字节识别包长。192 B 的 M2TS 带 4 B 前缀，204 B 带 16 B 尾部。"""
    if data[4:8] in (b"ftyp", b"styp", b"moov", b"moof", b"mdat", b"sidx", b"free"):
        return None
    pos = data.find(b'\x47')
    while pos >= 0:
        for stride in (188, 192, 204):
            start = pos - (4 if stride == 192 else 0)
            available = (len(data) - start) // stride
            if start < 0 or available < 1 or (available < 3 and start > 0):
                continue
            if available == 1 and len(data) != stride:
                continue
            checks = min(available, 5)
            hits = sum(1 for p in range(pos, pos + stride * checks, stride)
                       if data[p] == 0x47 and data[p + 3] & 0x30)
            if hits == checks or (start == 0 and hits == 4):
                return Layout(stride, start)
        pos = data.find(b'\x47', pos + 1)
    return None


def pid_at(data, i):
    return ((data[i] & 31) << 8) | data[i + 1]


def timestamp(data):
    if len(data) == 5 and data[0] & data[2] & data[4] & 1:
        return ((data[0] & 14) << 29 | data[1] << 22 | (data[2] >> 1) << 15
                | data[3] << 7 | data[4] >> 1)


class Sections:
    """按 PID 跨包组装 PSI section，处理 pointer_field 和同包多段。"""
    def __init__(self):
        self.pending = bytearray()

    def feed(self, payload, start):
        if start:
            split = 1 + payload[0]
            if self.pending:
                self.pending.extend(payload[1:split])
                yield from self.complete()
            self.pending.clear()
            payload = payload[split:]
        elif not self.pending:
            return
        self.pending.extend(payload)
        yield from self.complete()

    def complete(self):
        buf = self.pending
        while len(buf) >= 3:
            length = 3 + ((buf[1] & 15) << 8 | buf[2])
            if buf[0] == 0xFF or length > 1024 or length < 12:
                buf.clear()
                return
            if len(buf) < length:
                return
            if buf[5] & 1:  # current_next_indicator
                yield bytes(buf[:length - 4])  # 去除 CRC
            del buf[:length]


class Programs:
    def __init__(self):
        self.sections = {0: Sections()}
        self.programs = {}
        self.pcr = {}
        self.streams = {}

    def feed(self, pid, payload, start):
        for data in self.sections[pid].feed(payload, start):
            if pid == 0 and data[0] == 0:
                for i in range(8, len(data) - 3, 4):
                    number = int.from_bytes(data[i:i+2], "big")
                    if number:
                        pmt = pid_at(data, i+2)
                        self.programs[number] = pmt
                        if pmt not in self.sections:
                            self.sections[pmt] = Sections()
            elif data[0] == 2 and len(data) >= 12:
                number = int.from_bytes(data[3:5], "big")
                if self.programs.get(number) != pid:
                    continue
                self.pcr[number] = pid_at(data, 8)
                i = 12 + (int.from_bytes(data[10:12], "big") & 0xFFF)
                while i + 5 <= len(data):
                    end = i + 5 + (int.from_bytes(data[i+3:i+5], "big") & 0xFFF)
                    if end > len(data):
                        break
                    self.streams[pid_at(data, i+1)] = number, data[i]
                    i = end

    def name(self, pid):
        if pid in self.streams:
            number, kind = self.streams[pid]
            return f"{STREAM_TYPES.get(kind, '未知编码')}  (0x{kind:02X}) · 节目 {number}"
        if pid and pid in self.sections:
            return "PMT"
        return SYSTEM_PIDS.get(pid, "未标识")

    def describe(self, pid=0):
        lines = []
        for number, pmt in sorted(self.programs.items()):
            if pid and pmt != pid:
                continue
            text = f"节目 {number}    PMT PID 0x{pmt:04X}"
            if number in self.pcr:
                text += f"    PCR PID 0x{self.pcr[number]:04X}"
            lines.append(text)
            for es, (program, kind) in self.streams.items():
                if program == number:
                    lines.append(f"    PID 0x{es:04X}    {self.name(es)}")
        return lines


@dataclass
class Packet:
    offset: int
    size: int
    text: str

    def describe(self):
        return self.text


# 复用索引中 PUSI/TEI 字节的低位。PID 已由节点标明。
DUPLICATE = 1
CC_ERROR = 2
INVALID = 4


class PacketRows:
    # 每包仅存 12 B（偏移、PUSI/TEI、控制字、适配字段标志、有效载荷长度）。
    record = Struct("<QBBBB")

    def __init__(self, layout):
        self.layout = layout
        self.data = bytearray()
        self.pcr = {}

    def __len__(self):
        return len(self.data) // self.record.size

    def __getitem__(self, i):
        if not 0 <= i < len(self):
            raise IndexError(i)
        offset, flags, control, af, length = self.record.unpack_from(self.data, i * self.record.size)
        text = (f"包 #{i+1}    offset {offset}    CC {control & 15}    PUSI {(flags >> 6) & 1}"
                f"    AFC {(control >> 4) & 3}    payload {length} B")
        if i in self.pcr:
            text += f"    PCR {self.pcr[i]} ({self.pcr[i] / 27000000:.6f}s)"
        if af & 0x80:
            text += "    discontinuity"
        if af & 0x40:
            text += "    随机访问"
        if flags & 0x80:
            text += "    TEI"
        if control & 0xC0:
            text += "    加扰"
        if flags & DUPLICATE:
            text += "    重复包"
        if flags & CC_ERROR:
            text += "    CC 异常"
        if flags & INVALID:
            text += "    错误包"
        return Packet(offset, self.layout.stride, text)

    def read_pes(self, stream, first, count, skip, size):
        """载荷分散在同一 PID 的多个包中，不能从首包位置直接连续读取。"""
        result = bytearray()
        for i in range(first, first + count):
            offset, flags, _, _, length = self.record.unpack_from(self.data, i * self.record.size)
            if flags & DUPLICATE:
                continue
            if skip >= length:
                skip -= length
                continue
            pos = offset + self.layout.prefix + 188 - length + skip
            result.extend(read_at(stream, pos, min(length - skip, size - len(result))))
            if len(result) == size:
                return bytes(result)
            skip = 0
        raise ValueError("PES 载荷不足")


@dataclass
class PES(FrameInfo):
    packets: PacketRows
    first: int
    count: int

    def describe(self):
        def show(t):
            return "?" if t is None else f"{t} ({t / 90000:.6f}s)"

        return (f"PES #{self.index}  {self.flags}  PTS {show(self.pts)}  DTS {show(self.dts)}  "
                f"PID 0x{self.track_id:04X}  offset {self.offset}  {self.count} 包  {self.size} B")

    def read(self, stream, skip, size):
        return self.packets.read_pes(stream, self.first, self.count, skip, size)


class PidIndex:
    def __init__(self, pid, layout):
        self.pid = pid
        self.packets = PacketRows(layout)
        self.entries = []
        self.last_cc = self.last_packet = None
        self.errors = self.gaps = self.scrambled = self.duplicates = 0
        self.pending = None

    def add(self, offset, ts, programs):
        control = ts[3]
        start = bool(ts[1] & 0x40)
        payload = 5 + ts[4] if control & 0x20 else 4
        af = ts[5] if control & 0x20 and ts[4] else 0
        length = 188 - payload if control & 0x10 and payload <= 188 else 0
        if af & 0x10 and 12 <= payload <= 188:
            base = int.from_bytes(ts[6:11], "big") >> 7
            self.packets.pcr[len(self.packets)] = base * 300 + ((ts[10] & 1) << 8 | ts[11])
        flags = ts[1] & 0xC0
        if self.pid != 0x1FFF:
            if ts[1] & 0x80 or payload > 188 or not control & 0x30 or (control & 0x10 and not length):
                self.errors += 1
                flags |= INVALID
            if control & 0xC0:
                self.scrambled += 1
            if af & 0x80:
                self.last_cc = None
            if length:
                cc = control & 15
                if cc == self.last_cc and ts == self.last_packet:
                    self.duplicates += 1
                    flags |= DUPLICATE
                elif self.last_cc is not None and cc != (self.last_cc + 1) % 16:
                    self.gaps += 1
                    flags |= CC_ERROR
                self.last_cc, self.last_packet = cc, ts
        self.packets.data.extend(self.packets.record.pack(offset, flags, control, af, length))
        if self.pid == 0x1FFF or flags & DUPLICATE:
            return
        if flags & (INVALID | CC_ERROR) or control & 0xC0 or af & 0x80:
            if self.pid in programs.sections:
                programs.sections[self.pid].pending.clear()
            if self.pending:
                self.pending.flags += " 数据不连续"
            if flags & INVALID or control & 0xC0:
                self.finish()
                return
        if not length:
            return
        if self.pid in programs.sections:
            programs.feed(self.pid, ts[payload:], start)
            return
        if start:
            self.finish()
            if ts[payload:payload+3] != b"\x00\x00\x01"[:length]:
                return
            self.pending = PES(len(self.entries)+1, self.pid, None, None, None,
                               offset, 0, "随机访问" if af & 0x40 else "", 90000,
                               self.packets, len(self.packets)-1, 0)
            self.header = bytearray()
            self.stream_type = programs.streams.get(self.pid, (None, None))[1]
            # 仅为视频多读一小段，用来找首个切片。索引中不保存载荷。
            self.probe_size = 4096 if self.stream_type in (0x1B, 0x24) else 19
        if self.pending:
            if len(self.header) < self.probe_size:
                self.header.extend(ts[payload:payload + self.probe_size - len(self.header)])
            self.pending.size += length
            self.pending.count = len(self.packets) - self.pending.first

    def finish(self):
        pes = self.pending
        if not pes:
            return
        self.pending = None
        h = self.header
        if len(h) < 6 or h[:3] != b"\x00\x00\x01":
            return
        length = int.from_bytes(h[4:6], "big")
        if length:
            if pes.size < length + 6:
                pes.flags += " 截断"
            pes.size = min(pes.size, length + 6)
        if len(h) >= 9 and h[6] & 0xC0 == 0x80:
            if h[7] & 0x80 and h[8] >= 5:
                pes.pts = timestamp(h[9:14])
            if h[7] & 0xC0 == 0xC0 and h[8] >= 10:
                pes.dts = timestamp(h[14:19])
            if self.stream_type in (0x1B, 0x24):
                kind = annex_b_type(h, 9 + h[8], self.stream_type)
                if kind:
                    pes.flags = f"{kind} {pes.flags}".strip()
        self.entries.append(pes)

    def node(self, programs):
        self.finish()
        pid = self.pid
        first = self.packets[0]
        name = programs.name(pid)
        title = f"PID 0x{pid:04X} · {name}"
        lines = [f"{title}    共 {len(self.packets)} 包    首包偏移 {first.offset}",
                 f"CC 异常 {self.gaps}    重复 {self.duplicates}    错误包 {self.errors}    加扰包 {self.scrambled}    PCR {len(self.packets.pcr)} 个"]
        if pid in programs.sections:
            lines.extend(programs.describe(pid))
        packets = Node("原始 TS 包", "TS", first.offset, first.size,
                       "\n".join(lines + ["选择一行查看对应原始包，含包头及适配字段。"]), rows=self.packets)
        if not self.entries:
            packets.title = title
            packets.kind = f"0x{pid:04X}"
            return packets
        lines.extend([f"{len(self.entries)} 个 PES，按文件顺序排列。PTS / DTS 时基为 90 kHz，? 表示未携带或无效。",
                      "PES 可含多帧。选中后预览首帧，Hex 显示重组后的 PES（含 PES 头）。"])
        return Node(title, f"0x{pid:04X}", first.offset, first.size,
                    "\n".join(lines), children=[packets], rows=self.entries)


def next_packet(block, pos, stride):
    """丢失或插入字节时，至少要求两个同步字节重新对齐。"""
    pos = block.find(b"\x47", pos)
    while pos >= 0 and pos + stride < len(block):
        if block[pos + stride] == 0x47 and block[pos + 3] & 0x30:
            return pos
        pos = block.find(b"\x47", pos + 1)
    return None


def parse_ts(stream, size, layout, stop=None, progress=None):
    """分块扫描，允许关闭窗口或打开其他文件时中止。"""
    stride, prefix = layout.stride, layout.prefix
    programs = Programs()
    pids = {}
    offset = layout.start
    skipped = 0
    while offset + stride <= size:
        if stop and stop.is_set():
            return []
        block = read_at(stream, offset, min(4096 * stride, size - offset))
        i = 0
        while i + stride <= len(block):
            sync = i + prefix
            if block[sync] != 0x47:
                found = next_packet(block, sync + 1, stride)
                if found is None:
                    # 保留末尾不足两包的数据，用下一块确认同步位置。
                    remaining = len(block) - i
                    skip = remaining - 2 * stride if remaining > 2 * stride else stride
                else:
                    skip = found - sync
                skipped += skip
                i += skip
                continue
            pid = pid_at(block, sync + 1)
            if pid not in pids:
                pids[pid] = PidIndex(pid, layout)
            pids[pid].add(offset + i, block[sync:sync+188], programs)
            i += stride
        offset += i
        if progress is not None:
            progress(offset)
    packets = sum(len(p.packets) for p in pids.values())
    lines = [f"MPEG-TS    包长 {stride} B    {packets} 包    {len(pids)} 个 PID    文件 {size} B",
             f"前导 {layout.start} B    失步跳过 {skipped} B    尾部不足一包 {size - offset} B",
             "展开 PID 查看 PES 或原始包。树中偏移和大小对应首个原始包。"]
    lines.extend(programs.describe() or ["未找到完整的 PAT，仍可按 PID 查看数据。"])
    nodes = [pids[pid].node(programs) for pid in sorted(pids)]
    return [Node("MPEG-TS · 节目与 PID", "MPEG-TS", 0, size, "\n".join(lines), nodes)]
