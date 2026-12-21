"""本地和 HTTP Range 读取、等长修改与另存。"""
import io
import os
import re
import tempfile
from contextlib import closing
from dataclasses import dataclass

try:
    import requests
except ImportError:
    requests = None


def read_at(stream, start, count):
    stream.seek(start)
    data = stream.read(count)
    if len(data) != count:
        raise ValueError(f"文件截断，位置 {start} 需要 {count} B")
    return data


class NetStream:
    def __init__(self, url):
        if requests is None:
            raise RuntimeError("网络文件需要 requests，请运行 python -m pip install requests。")
        self.url = url
        self.session = requests.Session()
        self.session.headers.update({
            'Accept-Encoding': 'identity',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        })
        try:
            self.size = self.get_size()
        except (OSError, ValueError):
            self.session.close()
            raise
        self.position = 0
        self.buffer = b''
        self.chunk_size = 32768

    def close(self):
        self.session.close()

    def get_size(self):
        try:
            with self.session.head(self.url, timeout=20, allow_redirects=True) as resp:
                if resp.ok and resp.headers.get("Content-Length"):
                    return int(resp.headers["Content-Length"])
        except (requests.RequestException, ValueError):
            pass
        # 一些服务只支持 GET。206 响应的 Content-Length 仅为本次返回的长度。
        with self.session.get(self.url, headers={"Range": "bytes=0-0"}, stream=True, timeout=20) as resp:
            resp.raise_for_status()
            match = re.search(r"/(\d+)$", resp.headers.get("Content-Range", ""))
            if match:
                return int(match.group(1))
            if resp.status_code == 200 and resp.headers.get("Content-Length"):
                return int(resp.headers["Content-Length"])
        raise OSError("无法取得文件总长度，请下载后打开。")

    def read(self, size=None):
        available = self.size - self.position
        size = available if size is None or size < 0 else min(size, available)
        result = bytearray()
        while len(result) < size:
            if not self.buffer:
                start = self.position
                end = min(self.size, start + max(self.chunk_size, size - len(result)))
                headers = {'Range': f'bytes={start}-{end-1}'}
                with self.session.get(self.url, headers=headers, stream=True, timeout=20) as resp:
                    resp.raise_for_status()
                    if resp.status_code == 206:
                        if not resp.headers.get("Content-Range", "").startswith(f"bytes {start}-"):
                            raise OSError("HTTP 返回的字节范围与请求不一致")
                        self.buffer = resp.raw.read(end - start)
                    elif start == 0:
                        self.buffer = resp.raw.read(end)
                    else:
                        raise OSError("服务器不支持 HTTP Range，无法随机读取，请下载后打开")
                if not self.buffer:
                    raise OSError(f"网络流在字节 {start} 提前结束")
            n = min(size - len(result), len(self.buffer))
            result.extend(self.buffer[:n])
            self.buffer = self.buffer[n:]
            self.position += n
        return bytes(result)

    def seek(self, offset, whence=io.SEEK_SET):
        if whence == io.SEEK_CUR:
            offset += self.position
        elif whence == io.SEEK_END:
            offset += self.size
        offset = max(0, min(offset, self.size))
        advance = offset - self.position
        self.buffer = self.buffer[advance:] if 0 <= advance <= len(self.buffer) else b''
        self.position = offset
        return offset


@dataclass(frozen=True)
class ByteChange:
    offset: int
    data: bytes


def overlay(data, start, changes):
    """按操作顺序应用重叠的等长修改，只复制与当前读取范围相交的字节。"""
    result = None
    for change in changes:
        left = max(change.offset, start)
        right = min(change.offset + len(change.data), start + len(data))
        if left < right:
            if result is None:
                result = bytearray(data)
            result[left-start:right-start] = change.data[left-change.offset:right-change.offset]
    return bytes(result) if result is not None else data


def file_stamp(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


class MediaReader:
    """预览和导出各用独立的只读流，避免与主界面争用文件游标。"""
    def __init__(self, source, stamp, changes, stop=None):
        self.changes = changes
        self.stop = stop
        self.stamp = stamp
        self.stream = NetStream(source) if stamp is None else open(source, "rb")
        if stamp is not None and file_stamp(os.fstat(self.stream.fileno())) != stamp:
            self.stream.close()
            raise OSError("源文件已改变，请重新打开。")

    def tell(self):
        return self.stream.position if self.stamp is None else self.stream.tell()

    def seek(self, offset, whence=0):
        return self.stream.seek(offset, whence)

    def read(self, count=-1):
        if self.stop is not None and self.stop.is_set():
            return b""
        start = self.tell()
        return overlay(self.stream.read(count), start, self.changes)

    def close(self):
        self.stream.close()


def save_media(source, stamp, changes, size, destination):
    if stamp is not None and os.path.exists(destination) and os.path.samefile(source, destination):
        raise ValueError("请选择不同的输出文件，保留原文件。")
    folder = os.path.dirname(os.path.abspath(destination))
    temp_path = None
    try:
        with closing(MediaReader(source, stamp, changes)) as reader:
            with tempfile.NamedTemporaryFile(dir=folder, prefix=".mdat-", delete=False) as out:
                temp_path = out.name
                remaining = size
                while remaining:
                    chunk = reader.read(min(remaining, 4 * 1024 * 1024))
                    if not chunk:
                        raise OSError("源文件提前结束，已取消保存。")
                    out.write(chunk)
                    remaining -= len(chunk)
                if reader.read(1) or (stamp is not None and file_stamp(os.stat(source)) != stamp):
                    raise OSError("读取期间源文件发生变化，已取消保存。")
                out.flush()
                os.fsync(out.fileno())
        os.replace(temp_path, destination)
        temp_path = None
    finally:
        if temp_path is not None:
            os.unlink(temp_path)
