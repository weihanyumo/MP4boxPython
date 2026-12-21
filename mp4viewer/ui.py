"""MP4 和 MPEG-TS 共用的树、分页详情、十六进制与帧预览界面。"""
import io
import os
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from tkinter import filedialog, messagebox, simpledialog, ttk
from urllib.parse import urlparse

from .model import FrameInfo
from .mp4 import MP4Parser
from .mpegts import PES, Packet, detect_ts, parse_ts
from .preview import PreviewDecoder
from .streams import ByteChange, NetStream, file_stamp, overlay, read_at, save_media
from .widgets import HexEditDialog, PreviewText

PAGE_ROWS = 250
HEX_PAGE_SIZE = 4096


class MP4ParserApp:

    def __init__(self, root, source):
        self.root = root
        self.root.title("MP4 / MPEG-TS 查看器")

        self.source = source
        self.is_network_stream = urlparse(source).scheme in ("http", "https")
        self.stream = None
        self.mp4 = None
        self.nodes = {}
        self.index_stop = Event()
        self.index_timer = None
        self.preview_hint = "在 mdat 或 trun 中选中样本，查看画面或波形。"
        self.selected_item = None
        self.page = 0
        self.stamp = None
        self.changes = self.saved_changes = ()
        self.saving = False
        self.active_frame = None
        self.preview_stop = self.preview_timer = None
        self.preview_photo = self.preview_audio = self.preview_scaled = None
        self.file_jobs = ThreadPoolExecutor(max_workers=1)
        self.preview_jobs = ThreadPoolExecutor(max_workers=1)

        # main frame
        self.main_frame = tk.Frame(self.root)
        self.main_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        self.file_label = tk.Label(self.main_frame, text=source, font=("Arial", 12, "bold"))
        self.file_label.pack(anchor="w")

        vertical_pane = tk.PanedWindow(self.main_frame, orient=tk.VERTICAL)
        vertical_pane.pack(fill=tk.BOTH, expand=True)
        # 左侧 Treeview 组件
        tree_frame = tk.Frame(vertical_pane)

        self.tree = ttk.Treeview(tree_frame, columns=("Type",  "Start Address", "Size"))
        self.tree.heading("#0", text="Box · 用途", anchor="w")
        self.tree.heading("Type", text="FourCC", anchor="w")
        self.tree.heading("Size", text="大小 (B)", anchor="w")
        self.tree.heading("Start Address", text="文件偏移 (B)", anchor="w")

        self.tree.column("#0", width=320)
        self.tree.column("Type", width=100)
        self.tree.column("Size", width=100)
        self.tree.column("Start Address", width=150)

        tree_scroll = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.tree.yview)
        tree_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.config(yscrollcommand=tree_scroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.tree.bind("<<TreeviewSelect>>", self.on_tree_select)
        vertical_pane.add(tree_frame)

        bottom_pane = tk.PanedWindow(vertical_pane, orient=tk.HORIZONTAL)

        box_description_frame = tk.Frame(bottom_pane)
        toolbar = ttk.Frame(box_description_frame)
        toolbar.pack(fill=tk.X)
        self.description_label = ttk.Label(toolbar, text="Box 详情")
        self.description_label.pack(side=tk.LEFT)
        ttk.Button(toolbar, text="复制本页", width=9, command=self.copy_page).pack(side=tk.RIGHT)
        self.next_page = ttk.Button(toolbar, text="下一页", width=8, state="disabled",
                                    command=lambda: self.show_page(self.page + 1))
        self.prev_page = ttk.Button(toolbar, text="上一页", width=8, state="disabled",
                                    command=lambda: self.show_page(self.page - 1))
        self.next_page.pack(side=tk.RIGHT)
        self.prev_page.pack(side=tk.RIGHT)
        desc_scroll_x = ttk.Scrollbar(box_description_frame, orient=tk.HORIZONTAL)
        desc_scroll_x.pack(side=tk.BOTTOM, fill=tk.X)

        desc_scroll_y = tk.Scrollbar(box_description_frame, orient=tk.VERTICAL)
        self.frame_listbox = tk.Listbox(box_description_frame, height=14, font=("Arial", 10), exportselection=False)
        self.frame_listbox.config(xscrollcommand=desc_scroll_x.set)
        desc_scroll_x.config(command=self.frame_listbox.xview)
        self.frame_listbox.bind("<<ListboxSelect>>", self.on_frame_selected)
        self.frame_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        desc_scroll_y.config(command=self.frame_listbox.yview)
        self.frame_listbox.config(yscrollcommand=desc_scroll_y.set)
        desc_scroll_y.pack(side=tk.RIGHT, fill=tk.Y)

        bottom_pane.add(box_description_frame, minsize=220, width=580)

        hex_frame = tk.Frame(bottom_pane)
        edit_bar = ttk.Frame(hex_frame)
        edit_bar.pack(fill=tk.X, pady=(0, 3))
        self.edit_button = ttk.Button(edit_bar, text="编辑 mdat", command=self.open_editor, state="disabled")
        self.undo_button = ttk.Button(edit_bar, text="撤销", command=self.undo_change, state="disabled", width=7)
        self.save_button = ttk.Button(edit_bar, text="另存为…", command=self.save_as, state="disabled", width=9)
        for button in (self.edit_button, self.undo_button, self.save_button):
            button.pack(side=tk.LEFT, padx=(0, 4))
        self.edit_status = ttk.Label(edit_bar, text="选中 mdat 或帧后可编辑")
        self.edit_status.pack(side=tk.LEFT)

        self.tabs = ttk.Notebook(hex_frame)
        self.tabs.pack(fill=tk.BOTH, expand=True)
        self.hex_tab = ttk.Frame(self.tabs)
        self.frame_tab = ttk.Frame(self.tabs)
        self.tabs.add(self.hex_tab, text="Hex 数据")
        self.tabs.add(self.frame_tab, text="帧内容")
        self.preview_info = PreviewText(self.frame_tab, 2)
        self.preview_info.set(self.preview_hint)
        self.preview_info.pack(fill=tk.X, padx=5, pady=4)
        self.preview_status = PreviewText(self.frame_tab, 1)
        self.preview_status.pack(fill=tk.X, padx=5, pady=(0, 4))
        self.preview_raw = PreviewText(self.frame_tab, 2, font=("Courier", 9))
        self.preview_raw.pack(side=tk.BOTTOM, fill=tk.X, padx=5, pady=3)
        self.preview_canvas = tk.Canvas(self.frame_tab, highlightthickness=0, height=200)
        self.preview_background = self.preview_canvas.cget("background")
        self.preview_canvas.pack(fill=tk.BOTH, expand=True)
        self.preview_canvas.bind("<Configure>", self.resize_canvas)
        self.frame_tab.bind("<Configure>", self.resize_preview)

        hex_bar = ttk.Frame(self.hex_tab)
        hex_bar.pack(fill=tk.X)
        self.hex_label = ttk.Label(hex_bar, text="Hex")
        self.hex_label.pack(side=tk.LEFT)
        self.next_hex = ttk.Button(hex_bar, text="下一页", width=8, state="disabled", command=lambda: self.move_hex(1))
        self.prev_hex = ttk.Button(hex_bar, text="上一页", width=8, state="disabled", command=lambda: self.move_hex(-1))
        self.next_hex.pack(side=tk.RIGHT)
        self.prev_hex.pack(side=tk.RIGHT)

        hex_data_frame = tk.Frame(self.hex_tab)
        hex_data_frame.pack(fill=tk.BOTH, expand=True)

        hex_scroll_x = tk.Scrollbar(hex_data_frame, orient=tk.HORIZONTAL)
        hex_scroll_y = tk.Scrollbar(hex_data_frame, orient=tk.VERTICAL)

        self.hex_text = tk.Text(
            hex_data_frame, height=10, wrap="none", font=("Courier", 10),
            yscrollcommand=hex_scroll_y.set, xscrollcommand=hex_scroll_x.set
        )
        self.hex_text.config(state=tk.DISABLED, exportselection=False)
        self.hex_text.tag_configure("changed", background="#ffe090", foreground="#362100")
        self.hex_text.bind("<<Selection>>", self.on_hex_selection)
        self.hex_text.bind("<Double-Button-1>", self.open_editor)

        hex_scroll_x.config(command=self.hex_text.xview)
        hex_scroll_y.config(command=self.hex_text.yview)

        self.hex_text.grid(row=0, column=0, sticky="nsew")
        hex_scroll_y.grid(row=0, column=1, sticky="ns")
        hex_scroll_x.grid(row=1, column=0, sticky="ew")

        hex_data_frame.grid_rowconfigure(0, weight=1)
        hex_data_frame.grid_columnconfigure(0, weight=1)

        bottom_pane.add(hex_frame, minsize=220, width=580)
        vertical_pane.add(bottom_pane)

        try:
            self.stream = NetStream(source) if self.is_network_stream else open(source, 'rb')
            if not self.is_network_stream:
                self.stamp = file_stamp(os.fstat(self.stream.fileno()))
            self.file_size = self.stream.seek(0, io.SEEK_END)
            self.decoder = PreviewDecoder(source, self.stamp)
            layout = detect_ts(read_at(self.stream, 0, min(self.file_size, 65536)))
            if layout:
                self.start_ts(layout)
            else:
                self.mp4 = MP4Parser(self.stream, network=self.is_network_stream,
                                     ask_timescale=self.ask_timescale)
                self.show_nodes(self.mp4.parse())
        except (OSError, ValueError, RuntimeError) as error:
            messagebox.showerror("打开媒体文件失败", str(error), parent=self.root)

    def ask_timescale(self, track_id):
        return simpledialog.askinteger("缺少轨道时基",
            f"轨道 {track_id} 缺少 mdhd。可输入初始化段的 timescale，取消则显示原始 tick。",
            parent=self.root, minvalue=1)

    def start_ts(self, layout):
        self.tree.heading("#0", text="MPEG-TS · 节目与数据流")
        self.tree.heading("Type", text="PID / 类型")
        self.tree.heading("Start Address", text="首包偏移 (B)")
        self.tree.heading("Size", text="大小 (B)")
        self.preview_hint = "在音视频 PID 下选择 PES，查看首帧画面或波形。"
        self.preview_info.set(self.preview_hint)
        self.edit_status.config(text="MPEG-TS 只读")
        self.description_label.config(text=f"正在扫描 TS 包（{layout.stride} B）…")
        scanned = 0

        def progress(offset):
            nonlocal scanned
            scanned = offset

        self.index_job = self.file_jobs.submit(parse_ts, self.stream, self.file_size, layout,
                                               self.index_stop, progress)

        def check_index():
            if not self.index_job.done():
                self.description_label.config(text=f"正在扫描 TS 包 · {scanned / self.file_size:.0%}")
                self.index_timer = self.main_frame.after(80, check_index)
                return
            self.index_timer = None
            try:
                self.show_nodes(self.index_job.result())
            except (OSError, ValueError, RuntimeError) as error:
                self.description_label.config(text="TS 解析失败")
                messagebox.showerror("TS 解析失败", str(error), parent=self.root)
        self.index_timer = self.main_frame.after(20, check_index)

    def show_nodes(self, roots):
        def insert(node, parent):
            key = self.tree.insert(parent, "end", text=node.title, open=node.kind == "MPEG-TS",
                                   values=(node.kind, node.start, node.size))
            self.nodes[key] = node
            for child in node.children:
                insert(child, key)
        for node in roots:
            insert(node, "")
        if roots and roots[0].kind != "mdat":
            self.tree.selection_set(self.tree.get_children()[0])

    def remove_trees(self):
        self.clear_preview()
        if self.index_timer is not None:
            self.index_stop.set()
            self.main_frame.after_cancel(self.index_timer)
            # 工作线程可能仍在读取网络数据，由它在退出扫描后关闭文件。
            self.index_job.add_done_callback(lambda job, stream=self.stream: stream.close())
        elif self.stream is not None:
            self.stream.close()
        self.preview_jobs.shutdown(wait=False)
        self.file_jobs.shutdown(wait=False)
        self.main_frame.destroy()

    def on_tree_select(self, event=None):
        selected = self.tree.selection()
        if not selected:
            return
        node = self.selected_item = self.nodes[selected[0]]
        self.detail_text = node.description
        if self.mp4 and node in self.mp4.mdat_ranges:
            self.detail_text += self.mp4.load_mdat(node)
        self.rows = node.rows
        self.show_page(0)

    def show_page(self, page):
        self.clear_preview()
        self.tabs.select(self.hex_tab)
        node = self.selected_item
        self.show_hex(node.start, node.size)
        total = len(self.rows)
        pages = max(1, (total + PAGE_ROWS - 1) // PAGE_ROWS)
        self.page = min(max(0, page), pages - 1)
        self.description_label.config(text=f"详情   {self.page + 1}/{pages}")
        self.prev_page.config(state="normal" if self.page else "disabled")
        self.next_page.config(state="normal" if self.page + 1 < pages else "disabled")
        lines = self.detail_text.splitlines()
        self.row_start = len(lines)
        start = self.page * PAGE_ROWS
        for i in range(start, min(start + PAGE_ROWS, total)):
            row = self.rows[i]
            lines.append(node.format_row(i+1, row) if node.format_row else row.describe())
        self.frame_listbox.delete(0, tk.END)
        self.frame_listbox.insert(tk.END, *lines)
        self.frame_listbox.xview_moveto(0)
        self.frame_listbox.yview_moveto(0)

    def copy_page(self):
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join(self.frame_listbox.get(0, tk.END)))

    def on_frame_selected(self, event):
        selected = self.frame_listbox.curselection()
        if not selected or not self.rows or self.selected_item.format_row:
            return
        row = selected[0] - self.row_start
        if row < 0:
            self.clear_preview()
            self.tabs.select(self.hex_tab)
            self.show_hex(self.selected_item.start, self.selected_item.size)
            return
        entry = self.rows[self.page * PAGE_ROWS + row]
        if isinstance(entry, Packet):
            self.tabs.select(self.hex_tab)
        elif isinstance(entry, FrameInfo):
            self.tabs.select(self.frame_tab)
            self.request_preview(entry)
        self.show_hex(entry.offset, entry.size)

    def show_hex(self, start, size, page=0):
        self.hex_start, self.hex_size = start, size
        pages = max(1, ((size or 0) + HEX_PAGE_SIZE - 1) // HEX_PAGE_SIZE)
        self.hex_page = min(max(0, page), pages - 1)
        self.prev_hex.config(state="normal" if self.hex_page else "disabled")
        self.next_hex.config(state="normal" if self.hex_page + 1 < pages else "disabled")
        self.hex_origin = self.hex_end = 0
        self.update_actions()
        self.hex_text.config(state=tk.NORMAL)
        self.hex_text.delete("1.0", tk.END)
        if start is None or size is None or start < 0 or start + size > self.file_size:
            self.hex_text.config(state=tk.DISABLED)
            self.hex_label.config(text="Hex · 样本位置未知或越界")
            return
        delta = self.hex_page * HEX_PAGE_SIZE
        pes = self.active_frame if isinstance(self.active_frame, PES) else None
        location = f"PES + 0x{delta:X}" if pes else f"Hex @ 0x{start + delta:X}"
        self.hex_label.config(text=f"{location}   {self.hex_page + 1}/{pages}")
        try:
            self.hex_origin = start + delta
            count = min(size - delta, HEX_PAGE_SIZE)
            raw = pes.read(self.stream, delta, count) if pes else read_at(self.stream, self.hex_origin, count)
            self.hex_end = self.hex_origin + len(raw)
            data = overlay(raw, self.hex_origin, self.changes)
            if not delta and pes:
                self.preview_raw.set("PES 开头    " + data[:24].hex(" ").upper())
            self.hex_text.insert(tk.END, self.get_hex_data(data))
            if raw != data:
                for i, (a, b) in enumerate(zip(raw, data)):
                    if a != b:
                        column = (i % 16) * 3 + int(i % 16 >= 8)
                        pos = f"{i // 16 + 1}.{column}"
                        self.hex_text.tag_add("changed", pos, pos + "+2c")
        except (OSError, ValueError) as error:
            self.hex_text.insert(tk.END, f"读取失败 · {error}")
        finally:
            self.hex_text.config(state=tk.DISABLED)

    def edit_bounds(self):
        if not self.mp4:
            return None
        frame = self.active_frame
        if frame is None:
            return self.mp4.mdat_ranges.get(self.selected_item)
        if frame.offset is None or not frame.size or frame.size < 0:
            return None
        end = frame.offset + frame.size
        if any(low <= frame.offset < end <= high for low, high in self.mp4.mdat_ranges.values()):
            return frame.offset, end
        return None

    def update_actions(self):
        pending = self.changes != self.saved_changes
        if self.mp4 is None:
            label = "MPEG-TS 只读"
        elif self.saving:
            label = "正在另存，请稍候…"
        elif pending:
            label = f"{len(self.changes)} 处修改 · 未另存" if self.changes else "已撤销到原始内容"
        elif self.changes:
            label = f"{len(self.changes)} 处修改 · 已另存"
        else:
            label = "可双击 Hex 字节或框选范围" if self.edit_bounds() else "选中 mdat 或帧后可编辑"
        self.edit_status.config(text=label)
        self.edit_button.config(state="normal" if self.edit_bounds() and not self.saving else "disabled")
        self.undo_button.config(state="normal" if self.changes and not self.saving else "disabled")
        self.save_button.config(state="normal" if self.changes and not self.saving else "disabled")

    def edited_bytes(self, start, length):
        return overlay(read_at(self.stream, start, length), start, self.changes)

    def hex_index(self, index):
        row, column = map(int, self.hex_text.index(index).split("."))
        if column == 24:  # 第 8、9 字节间有两个空格
            return None
        if column >= 25:
            column -= 1
        if column >= 47 or column % 3 == 2:
            return None
        pos = self.hex_origin + (row - 1) * 16 + column // 3
        return pos if pos < self.hex_end else None

    def open_editor(self, event=None):
        bounds = self.edit_bounds()
        if not bounds or self.saving or self.hex_end <= self.hex_origin:
            return
        low, high = bounds
        start, end = max(low, self.hex_origin), min(high, self.hex_end)
        if event is not None:
            pos = self.hex_index(f"@{event.x},{event.y}")
            if pos is None or not low <= pos < high:
                return "break"
            start, end = pos, pos + 1
        elif self.hex_text.tag_ranges("sel"):
            first = self.hex_index("sel.first")
            last = self.hex_index("sel.last -1c")
            if first is None or last is None or not low <= first <= last < high:
                messagebox.showinfo("选择范围", "请在 Hex 数字区域内选中有效载荷字节，避开头部和右侧字符。", parent=self.root)
                return
            start, end = first, last + 1
        dialog = HexEditDialog(self.root, bounds, start, end - start, self.edited_bytes)
        if dialog.result:
            pos, data = dialog.result
            try:
                self.apply_change(pos, data)
            except (OSError, ValueError) as error:
                messagebox.showerror("修改失败", str(error), parent=self.root)
        return "break"

    def apply_change(self, pos, data):
        bounds = self.edit_bounds()
        if not bounds or not bounds[0] <= pos < pos + len(data) <= bounds[1]:
            raise ValueError("写入范围超出了当前样本或 mdat 有效载荷。")
        before = self.edited_bytes(pos, len(data))
        if data == before:
            return
        # 跳转到实际有变化的第一个字节，长页面中不必手动寻找。
        first = next(i for i, (a, b) in enumerate(zip(before, data)) if a != b)
        last = len(data)
        while data[last - 1] == before[last - 1]:
            last -= 1
        self.changes += (ByteChange(pos + first, data[first:last]),)
        self.refresh_edit(pos + first)

    def undo_change(self):
        if self.changes and not self.saving:
            pos = self.changes[-1].offset
            self.changes = self.changes[:-1]
            self.refresh_edit(pos)

    def refresh_edit(self, pos):
        if self.hex_start is not None and self.hex_size is not None and self.hex_start <= pos < self.hex_start + self.hex_size:
            self.show_hex(self.hex_start, self.hex_size, (pos - self.hex_start) // HEX_PAGE_SIZE)
            self.hex_text.see(f"{(pos-self.hex_origin)//16 + 1}.0")
        self.update_actions()
        if self.active_frame:
            self.request_preview(self.active_frame)

    def save_as(self):
        if not self.changes or self.saving:
            return
        name = urlparse(self.source).path if self.is_network_stream else self.source
        stem, ext = os.path.splitext(os.path.basename(name))
        path = filedialog.asksaveasfilename(parent=self.root, title="另存修改后的媒体文件",
            initialfile=f"{stem or 'media'}_edited{ext or '.mp4'}", defaultextension=ext or ".mp4",
            filetypes=[("媒体文件", "*.mp4 *.m4a *.m4s *.mov"), ("所有文件", "*.*")])
        if not path:
            return
        self.saving = True
        self.update_actions()
        changes = self.changes
        work = self.file_jobs.submit(save_media, self.source, self.stamp, changes, self.file_size, path)

        def check_save():
            if not work.done():
                self.main_frame.after(100, check_save)
                return
            self.saving = False
            if work.exception():
                messagebox.showerror("另存失败", str(work.exception()), parent=self.root)
            else:
                self.saved_changes = changes
                messagebox.showinfo("另存完成", f"已写入 {path}\n原文件保持不变。", parent=self.root)
            self.update_actions()
        self.main_frame.after(50, check_save)

    def may_close(self):
        if self.saving:
            messagebox.showinfo("正在另存", "请等待文件保存完成。", parent=self.root)
            return False
        if self.changes and self.changes != self.saved_changes:
            return messagebox.askyesno("尚未另存", "放弃未保存的 mdat 修改并继续吗？", parent=self.root)
        return True

    def cancel_preview(self):
        if self.preview_stop is not None:
            self.preview_stop.set()
            self.preview_stop = None
        if self.preview_timer is not None:
            self.main_frame.after_cancel(self.preview_timer)
            self.preview_timer = None

    def clear_preview_content(self, message=""):
        self.preview_canvas.delete("all")
        self.preview_canvas.config(bg=self.preview_background)
        self.preview_photo = self.preview_audio = self.preview_scaled = None
        self.preview_status.set(message)

    def clear_preview(self):
        self.cancel_preview()
        if self.active_frame is not None:
            self.preview_jobs.submit(self.decoder.close)
        self.active_frame = None
        self.clear_preview_content()
        self.preview_info.set(self.preview_hint)
        self.preview_raw.set("")

    def request_preview(self, frame):
        # 切帧时只取消旧任务，保留画面或波形直到新预览就绪。
        self.cancel_preview()
        self.active_frame = frame
        self.preview_info.set(frame.describe())
        self.preview_raw.set("")
        if not isinstance(frame, PES) and not self.edit_bounds():
            self.clear_preview_content("样本不在可用的 mdat 范围内，无法预览。")
            return
        if not isinstance(frame, PES):
            try:
                head = self.edited_bytes(frame.offset, min(frame.size, 24))
                self.preview_raw.set("样本开头    " + head.hex(" ").upper())
            except (OSError, ValueError) as error:
                self.clear_preview_content(str(error))
                return
        tracks = self.mp4.tracks if self.mp4 else ()
        track = next((t for t in tracks if t.trackID == frame.track_id), None)
        if track and track.encrypted:
            self.clear_preview_content("此轨道已加密，可在 Hex 页查看密文。")
            return
        stop = self.preview_stop = Event()
        has_preview = self.preview_photo is not None or self.preview_audio is not None
        self.preview_status.set("正在解码，暂时显示上次预览…" if has_preview else "正在解码所选样本…")

        def start_decode():
            self.preview_timer = None
            if self.preview_canvas.winfo_width() <= 1:
                # 首次从 Hex 切入时，Notebook 可能还未分配画布尺寸。
                self.preview_canvas.update_idletasks()
                if stop.is_set():
                    return
            width = max(160, self.preview_canvas.winfo_width() - 8)
            height = max(90, self.preview_canvas.winfo_height() - 8)
            work = self.preview_jobs.submit(self.decoder.decode, self.changes, frame, width, height, stop)

            def check_preview():
                self.preview_timer = None
                if stop.is_set():
                    return
                if not work.done():
                    self.preview_timer = self.main_frame.after(5, check_preview)
                    return
                try:
                    kind, title, content = work.result()
                    self.draw_preview(kind, content)
                    self.preview_status.set(title + (" · 已应用编辑" if self.changes else ""))
                except Exception as error:
                    self.clear_preview_content(f"无法预览 · {error}")
            check_preview()

        # 合并同一轮事件中的连续选择，等 Tk 完成布局后立即提交解码。
        self.preview_timer = self.main_frame.after_idle(start_decode)

    def draw_preview(self, kind, content):
        if kind == "video":
            self.preview_photo = tk.PhotoImage(master=self.preview_canvas, data=content, format="PPM")
            self.preview_audio = None
        else:
            self.preview_photo = self.preview_scaled = None
            self.preview_audio = content
        self.preview_canvas.config(bg="#111923")
        self.resize_canvas()

    def resize_canvas(self, event=None):
        canvas = self.preview_canvas
        w, h = max(1, canvas.winfo_width()), max(1, canvas.winfo_height())
        if self.preview_photo is not None:
            factor = max(1, (self.preview_photo.width() + w - 1) // w,
                         (self.preview_photo.height() + h - 1) // h)
            scaled = self.preview_photo.subsample(factor) if factor > 1 else self.preview_photo
            if canvas.find_withtag("video"):
                canvas.itemconfigure("video", image=scaled)
                canvas.coords("video", w / 2, h / 2)
            else:
                canvas.delete("all")
                canvas.create_image(w / 2, h / 2, image=scaled, tags="video")
            self.preview_scaled = scaled
        elif self.preview_audio is not None:
            canvas.delete("all")
            content = self.preview_audio
            canvas.create_line(0, h / 2, w, h / 2, fill="#566578")
            if len(content) < 2:
                return
            points = []
            for i, value in enumerate(content):
                points.extend((i * (w - 1) / (len(content) - 1), h / 2 - value * h * 0.46 / 32768))
            canvas.create_line(*points, fill="#51d4c4", width=1.5)

    def resize_preview(self, event):
        # 只根据面板宽度分配文字行数，切帧和解码状态更新不改变画布布局。
        extra = 1 if event.width < 420 else 0
        self.preview_info.config(height=2 + extra)
        self.preview_status.config(height=1 + extra)
        self.preview_raw.config(height=2 + extra)

    def move_hex(self, step):
        self.show_hex(self.hex_start, self.hex_size, self.hex_page + step)

    def get_hex_data(self, box_data):
        lines = []
        for i in range(0, len(box_data), 16):
            chunk = box_data[i:i+16]
            raw = (chunk[:8].hex(" ") + "  " + chunk[8:].hex(" ")).upper()
            visible = ''.join(chr(byte) if 32 <= byte <= 126 else '.' for byte in chunk)
            lines.append(f"{raw:<48}    {visible[:8]}  {visible[8:]}")
        return "\n".join(lines)

    def on_hex_selection(self, event):
        try:
            selection = self.hex_text.get(tk.SEL_FIRST, tk.SEL_LAST).strip()
        except tk.TclError:
            return
        hex_str = "".join(selection.split())
        if 0 < len(hex_str) <= 32 and len(hex_str) % 2 == 0:
            try:
                value = int.from_bytes(bytes.fromhex(hex_str), "big")
            except ValueError:
                return
            self.hex_label.config(text=f"Hex Data: Decimal {value}")
