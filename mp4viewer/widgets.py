"""等长编辑对话框与固定高度的预览文本。"""
import re
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk


class HexEditDialog(simpledialog.Dialog):
    """仅替换当前样本或 mdat 有效载荷中的连续字节。"""
    def __init__(self, parent, bounds, start, length, read_bytes):
        self.low, self.high = bounds
        self.read_bytes = read_bytes
        self.start = start
        self.length = length
        self.loaded = None
        super().__init__(parent, "等长修改 mdat")

    def body(self, master):
        ttk.Label(master, text=f"有效文件范围  [0x{self.low:X}, 0x{self.high:X})    "
                              "偏移支持十进制和 0x 十六进制").pack(anchor="w")
        bar = ttk.Frame(master)
        bar.pack(fill=tk.X, pady=6)
        ttk.Label(bar, text="文件偏移").pack(side=tk.LEFT)
        self.offset = ttk.Entry(bar, width=18)
        self.offset.pack(side=tk.LEFT, padx=5)
        self.offset.insert(0, f"0x{self.start:X}")
        ttk.Label(bar, text="长度 (B)").pack(side=tk.LEFT)
        self.count = ttk.Entry(bar, width=9)
        self.count.pack(side=tk.LEFT, padx=5)
        self.count.insert(0, str(self.length))
        ttk.Button(bar, text="读取范围", command=self.load).pack(side=tk.LEFT)
        self.text = tk.Text(master, font=("Courier", 11), height=15, width=54, undo=True, wrap="none")
        scroll = ttk.Scrollbar(master, command=self.text.yview)
        self.text.config(yscrollcommand=scroll.set)
        ttk.Label(master, text="仅替换等量字节。修改压缩数据可能导致无法解码，请保留原文件。").pack(side=tk.BOTTOM)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.text.pack(fill=tk.BOTH, expand=True)
        self.load()
        return self.text

    def interval(self):
        raw = self.offset.get().strip()
        start = int(raw, 16 if raw.lower().startswith("0x") else 10)
        length = int(self.count.get())
        if not self.low <= start < start + length <= self.high:
            raise ValueError("所选范围必须完整位于当前样本或 mdat 有效载荷内。")
        if length > 1024 * 1024:
            raise ValueError("单次编辑最多 1 MiB，较大的区域可以分段修改。")
        return start, length

    def load(self):
        try:
            start, length = self.interval()
            data = self.read_bytes(start, length)
        except (OSError, ValueError) as error:
            messagebox.showerror("读取失败", str(error), parent=self)
            return
        self.loaded = start, length
        self.text.delete("1.0", tk.END)
        self.text.insert("1.0", "\n".join(data[i:i+16].hex(" ").upper() for i in range(0, length, 16)))
        self.text.edit_reset()
        self.text.mark_set("insert", "1.0")
        self.text.see("1.0")

    def validate(self):
        try:
            start, length = self.interval()
            if self.loaded != (start, length):
                raise ValueError("偏移或长度已改变，请先点“读取范围”。")
            value = self.text.get("1.0", "end-1c")
            if re.search(r"[^0-9a-fA-F\s]", value):
                raise ValueError("仅允许输入十六进制数字和空白。")
            digits = "".join(value.split())
            if len(digits) != length * 2:
                raise ValueError(f"需要 {length} B，即 {length * 2} 个十六进制数字，当前为 {len(digits)} 个。")
            self.result = start, bytes.fromhex(digits)
            return True
        except ValueError as error:
            messagebox.showerror("修改无效", str(error), parent=self)
            return False

    def buttonbox(self):
        bar = ttk.Frame(self)
        bar.pack(fill=tk.X, padx=8, pady=8)
        ttk.Button(bar, text="取消", command=self.cancel).pack(side=tk.RIGHT)
        ttk.Button(bar, text="应用修改", command=self.ok).pack(side=tk.RIGHT, padx=5)
        self.bind("<Escape>", self.cancel)
        self.bind("<Control-Return>", self.ok)


class PreviewText(tk.Text):
    """按固定行数预留空间，长文本在控件内换行、滚动。"""
    def __init__(self, parent, lines, font="TkDefaultFont"):
        style = ttk.Style(parent)
        super().__init__(parent, height=lines, width=1, wrap=tk.WORD, font=font,
                         bg=style.lookup("TFrame", "background") or parent.winfo_toplevel()["bg"],
                         fg=style.lookup("TLabel", "foreground") or "black",
                         borderwidth=0, highlightthickness=0, padx=0, pady=0,
                         state=tk.DISABLED, exportselection=False)

    def set(self, text):
        self.config(state=tk.NORMAL)
        self.replace("1.0", tk.END, text)
        self.yview_moveto(0)
        self.config(state=tk.DISABLED)
