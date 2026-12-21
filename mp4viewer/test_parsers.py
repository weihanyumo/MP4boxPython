"""在 parseMp4.py 所在目录运行 python -m unittest mp4viewer.test_parsers。"""
import io
import unittest
from threading import Event

from .mp4 import MP4Parser
from .mpegts import Layout, detect_ts, parse_ts, timestamp

# 节目 1 的 PMT 在 0x1000，视频/PCR 在 0x100，AAC 在 0x101。
PAT = bytes.fromhex("00 00 b0 0d 00 01 c1 00 00 00 01 f0 00 2a b1 04 b2")
PMT = bytes.fromhex("00 02 b0 17 00 01 c1 00 00 e1 00 f0 00 1b e1 00 f0 00 0f e1 01 f0 00 2f 44 b9 9b")
VIDEO = bytes.fromhex("00 00 01 e0 00 00 80 c0 0a 31 00 09 10 a1 11 00 07 d8 61 00 00 00 01 65 aa")
AUDIO = bytes.fromhex("00 00 01 c0 00 0a 80 80 05 21 00 09 01 a1 ff f1")


def packet(pid, data, cc=0, start=True):
    header = bytes([0x47, (pid >> 8) | (0x40 if start else 0), pid & 255, 0x30 | cc])
    return header + bytes([183 - len(data), 0]) + b'\xff' * (182 - len(data)) + data


def parse(data):
    stream = io.BytesIO(data)
    root, = parse_ts(stream, len(data), detect_ts(data))
    return stream, root, {node.kind: node for node in root.children}


class TSTests(unittest.TestCase):
    def test_interleaved_packets(self):
        # 刻意让节目表和 PES 时间戳分别跨包，中间插入音频包。
        packets = [packet(0, PAT), packet(0x1000, PMT[:8]), packet(0x1000, PMT[8:], 1, False),
                   packet(0x100, VIDEO[:12], 15), packet(0x101, AUDIO + b'\xff'),
                   packet(0x100, VIDEO[12:], 0, False)]
        for width, prefix, suffix in [(188, b'', b''), (192, b'ABCD', b''), (204, b'', bytes(16))]:
            with self.subTest(width=width):
                data = b'lead' + b''.join(prefix + ts + suffix for ts in packets)
                self.assertEqual(detect_ts(data), Layout(width, 4))
                stream, root, nodes = parse(data)
                self.assertIn("PMT PID 0x1000", root.description)
                self.assertIn("PCR PID 0x0100", root.description)
                self.assertIn("H.264", nodes["0x0100"].title)
                self.assertIn("AAC", nodes["0x0101"].title)
                video, = nodes["0x0100"].rows
                self.assertEqual((video.pts, video.dts, video.flags), (133200, 126000, "IDR"))
                self.assertEqual((video.offset, video.count, video.size), (4 + 3*width, 2, len(VIDEO)))
                self.assertEqual(video.read(stream, 0, video.size), VIDEO)
                self.assertEqual(video.read(stream, 10, 5), VIDEO[10:15])
                self.assertEqual(video.packets[1].offset, 4 + 5*width)
                audio, = nodes["0x0101"].rows
                self.assertIsNone(audio.dts)
                self.assertEqual(audio.pts, 131280)
                self.assertEqual(audio.read(stream, 0, audio.size), AUDIO)

    def test_duplicate_and_gap(self):
        start = packet(0x100, VIDEO[:12])
        middle = packet(0x100, VIDEO[12:21], 1, False)
        end = packet(0x100, VIDEO[21:], 2, False)
        stream, _, nodes = parse(start + middle * 2 + end)
        video, = nodes["0x0100"].rows
        self.assertEqual(video.read(stream, 0, video.size), VIDEO)
        self.assertIn("重复包", video.packets[2].describe())
        _, _, nodes = parse(start + end)
        self.assertIn("不连续", nodes["0x0100"].rows[0].flags)

    def test_damage_and_cancel(self):
        data = packet(0, PAT) * 5 + b"bad" + packet(0x101, AUDIO[:-1]) + packet(0x100, VIDEO) + b"tail"
        _, root, nodes = parse(data)
        self.assertIn("失步跳过 3 B", root.description)
        self.assertIn("尾部不足一包 4 B", root.description)
        self.assertIn("截断", nodes["0x0101"].rows[0].flags)
        stop = Event()
        stop.set()
        self.assertEqual(parse_ts(io.BytesIO(data), len(data), detect_ts(data), stop), [])

    def test_pts_markers(self):
        self.assertEqual(timestamp(bytes.fromhex("2f ff ff ff ff")), (1 << 33) - 1)
        self.assertIsNone(timestamp(bytes.fromhex("2f ff ff ff fe")))


class MP4Tests(unittest.TestCase):
    def test_nested_boxes_and_edit_range(self):
        data = bytes.fromhex("00000010") + b"moov" + bytes.fromhex("00000008") + b"free"
        data += bytes.fromhex("00000000") + b"mdat" + packet(0, PAT) * 8
        self.assertIsNone(detect_ts(data))
        parser = MP4Parser(io.BytesIO(data))
        moov, mdat = parser.parse()
        self.assertEqual(moov.children[0].kind, "free")
        self.assertEqual(parser.mdat_ranges[mdat], (24, len(data)))
