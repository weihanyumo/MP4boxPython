"""MP4 / fMP4 与 MPEG-TS 查看器。画面和波形预览可选安装 PyAV（pip install av）。"""
import tkinter as tk
from tkinter import filedialog, simpledialog

from mp4viewer.ui import MP4ParserApp


def main():
    root = tk.Tk()
    root.title("MP4 / MPEG-TS 查看器")
    root.geometry("1200x760")
    try:
        root.iconbitmap("icon.ico")
    except tk.TclError:
        pass

    app = None

    def close_media():
        nonlocal app
        if app is not None:
            if not app.may_close():
                return False
            app.remove_trees()
            app = None
        return True

    def open_media(source):
        nonlocal app
        if source and close_media():
            app = MP4ParserApp(root, source)

    def select_file():
        open_media(filedialog.askopenfilename(parent=root, title="选择媒体文件", filetypes=[
            ("媒体文件", "*.mp4 *.m4v *.m4a *.m4s *.mov *.ts *.m2ts *.mts *.m2t *.trp"),
            ("MPEG-TS", "*.ts *.m2ts *.mts *.m2t *.trp"), ("所有文件", "*.*")]))

    def select_url():
        url = simpledialog.askstring("输入网络 URL", "请输入 MP4 或 MPEG-TS 文件的 HTTP(S) 地址", parent=root)
        if url:
            open_media(url.strip())

    def close_window():
        if close_media():
            root.destroy()

    buttons = tk.Frame(root)
    buttons.pack(anchor="w", padx=10, pady=10)
    tk.Button(buttons, text="选择本地文件", command=select_file).pack(side=tk.LEFT)
    tk.Button(buttons, text="输入网络URL", command=select_url).pack(side=tk.LEFT, padx=10)
    root.protocol("WM_DELETE_WINDOW", close_window)
    root.mainloop()


if __name__ == "__main__":
    main()
