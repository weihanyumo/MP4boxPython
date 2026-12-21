"""解析结果与界面共享的数据结构，不依赖 Tk。"""
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence


@dataclass(eq=False)
class Node:
    """树节点。rows 既可以是索引表，也可以是按页读取的 TS 包。"""
    title: str
    kind: str
    start: int
    size: int
    description: str = ""
    children: list = field(default_factory=list)
    rows: Sequence = ()
    format_row: Optional[Callable] = None


@dataclass
class FrameInfo:
    index: int
    track_id: int
    dts: Optional[int]
    pts: Optional[int]
    duration: Optional[int]
    offset: Optional[int]
    size: Optional[int]
    flags: str
    timescale: int

    def describe(self):
        def timestamp(value):
            if value is None:
                return "?"
            return f"{value / self.timescale:.6f}s" if self.timescale else f"{value}tick"

        return (f"Track {self.track_id}  #{self.index}  PTS {timestamp(self.pts)}  "
                f"DTS {timestamp(self.dts)}  duration {timestamp(self.duration)}  "
                f"offset {self.offset if self.offset is not None else '?'}  "
                f"size {self.size if self.size is not None else '?'} B  {self.flags}")
