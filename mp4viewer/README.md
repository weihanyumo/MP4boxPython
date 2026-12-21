# MP4 / MPEG-TS 查看器

将 `parseMp4.py` 和整个 `mp4viewer/` 目录放在一起，在入口脚本所在目录运行 `python parseMp4.py`。图形界面需要 Tkinter。只解析本地文件时无需第三方包。

- 画面与波形预览可用 `python -m pip install av` 安装 PyAV。
- 网络文件需安装 `requests`，服务器需支持 HTTP Range 且提供文件长度。请使用媒体文件直链，直播和 M3U8 播放列表不在支持范围内。
- 普通 MP4 和 fMP4 可查看 box，选择 `mdat` 或 `trun` 中的样本预览。等长编辑只允许在有效的 `mdat` 范围内进行。

## 查看 TS

1. 选择本地文件或输入网络 URL。工具按同步字节识别 188、192 和 204 字节包，后台扫描文件建立索引。
2. 选择根节点查看节目、PMT、PCR PID 和流类型。选中音视频 PID 可按文件顺序查看 PES。PTS、DTS 保留 90 kHz 原值，缺失时显示问号。
3. 选中一行查看该 PES 的首帧预览。Hex 中显示重组后的 PES，包含 PES 头，偏移相对 PES 起点。PES 和编码帧并非一一对应，缺少解码参考帧时仍可查看字节。
4. 展开 PID，选择“原始 TS 包”查看 CC、PUSI、PCR 和文件偏移。无 PES 的 PID 直接列出原始包。TS 为只读，重复包保留在包列表中，重组时跳过。

## 模块和测试

`mp4.py` 与 `mpegts.py` 分别解析两类容器，`nal.py` 解析视频参数集和切片。`model.py` 定义界面使用的节点和样本。`streams.py` 负责读写，`preview.py` 负责解码与缓存，`ui.py` 和 `widgets.py` 负责界面。

在入口脚本所在目录运行 `python -m unittest mp4viewer.test_parsers` 可执行无图形界面的解析测试。
