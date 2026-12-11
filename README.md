# 04-Video Remux

批量视频无损重封装工具（macOS），当前版本 **v1.3.1**。

只拷贝音视频码流（`-c copy`），不重新编码；支持 MOV / MP4 / MKV 输出，扫描后可按格式和逐行勾选筛选文件，支持 macOS 原生文件夹拖放。

## 主要功能

- 批量并发扫描视频文件，自动排除目标输出目录（防止 `remuxed` 嵌套重扫）、macOS `._*` 隐藏文件及 `*.remux.*` 临时文件，无损重封装到 MOV / MP4 / MKV。
- 选择/拖入源文件夹后，若未手动修改目标路径，默认跟随源文件夹在其下建立 `remuxed`；用户明确选择/拖入/编辑的目标路径原样使用。
- 扫描后的勾选支持按格式批量切换、点击任意行或按空格逐行切换、「全选/全不选」、点击表头排序，以及转换后一键「仅选失败项」重试。
- 支持单文件与整体实时进度条及转换倍速显示；扫描与转换阶段均可随时点击「取消」立即中断并清理临时文件。
- 保留子目录层级（关闭时自动检测同名输出冲突并提示防覆盖序号命名）；后台校验已存在文件不阻塞界面；单文件失败不影响整批。
- MXF → MOV：保留格式级元数据，同时跳过辅助数据轨；多条 mono 音轨保持独立并全部标记为默认/启用。
- HEVC 视频输出 MOV/MP4 时统一修正为 `hvc1` 标签，解决 macOS 快速查看无法预览的问题（包括无 fourcc 标签的 Matroska/MKV 源）；历史生成的 `hev1` 坏输出会自动重转。
- 自动记忆上次转换选项；日志统一写入 `~/Library/Logs/VideoRemuxer/` 并自动轮转，可从菜单栏一键打开日志目录。
- 完全离线运行，内置 Python 运行时、Tk 与 ffmpeg（构建 `.app` 时打包）。

## 目录结构

```text
04-Video Remux/
├── README.md
├── .gitignore
├── RemuxTool/
│   ├── remux_gui.py          # 图形界面主程序
│   ├── remux_core.py         # 核心业务逻辑（无 UI 依赖）
│   ├── drop_target.py        # macOS 原生拖放（ctypes + AppKit）
│   ├── 启动工具.command      # 源码方式启动
│   ├── 使用说明.md
│   ├── bin/
│   │   └── README.md         # 放置 ffmpeg 的位置说明
│   ├── tests/
│   │   └── test_remux_core.py # 单元测试（纯标准库 unittest）
│   └── _build/               # 统一 .app 构建脚本
│       ├── build.py          # 统一构建脚本（x86_64 / arm64）
│       ├── icon_gen.py       # .icns 图标生成器
│       └── macho_arch.py     # Mach-O 架构校验工具
└── 视频重封装工具*.app       # 构建产物，未纳入版本库
```

## 使用

### 使用已构建 .app

构建产物 `视频重封装工具.app`（Intel）与 `视频重封装工具-arm64.app`（Apple Silicon）未提交到版本库，可在本地用 `RemuxTool/_build/build.py` 重建，或从发布包获取。

### 源码方式

1. 将 `ffmpeg` 可执行文件放到 `RemuxTool/bin/ffmpeg`（或确保系统 PATH 中已有 `ffmpeg`）。
2. 双击 `RemuxTool/启动工具.command`，或用带 tkinter 的 Python 3.9+ 运行 `remux_gui.py`。
3. 选择/拖入源目录、目标目录和输出格式，扫描后勾选文件，开始转换。

## 构建 .app

使用统一的 `RemuxTool/_build/build.py` 构建 x86_64 或 arm64 自包含 `.app`（支持自动生成图标、Mach-O 架构校验、原生 Mach-O C 启动器、`.pyc` 打包与 ad-hoc 签名）：

```bash
# 构建 Apple Silicon (arm64) 版
python3 RemuxTool/_build/build.py \
  --arch arm64 \
  --python /path/to/python-arm64 \
  --ffmpeg /path/to/ffmpeg-arm64

# 构建 Intel (x86_64) 版
python3 RemuxTool/_build/build.py \
  --arch x86_64 \
  --python /path/to/python-x86_64 \
  --ffmpeg RemuxTool/bin/ffmpeg
```

## 运行测试

```bash
python3 -m unittest discover -s RemuxTool/tests -v
```

## 版本记录

- **v1.3.1**：修复 `启动工具.command` 在 macOS 上优先命中系统自带 Python 3.9（Tk 8.5）导致启动闪退的问题；`remux_gui.py` 启动前校验 Tk 版本；`build.py` 增加 `.pyc` 编译与目标 Python 主次版本一致性校验。
- **v1.3.0**：
  - 拆分核心模块 `remux_core.py` 并补充标准库 `unittest` 自动化测试套件。
  - 修复 `faulthandler` 文件句柄被回收导致 native 崩溃日志失效的问题；日志统一迁移至 `~/Library/Logs/VideoRemuxer/` 并支持大小轮转及菜单栏一键打开。
  - 升级 `drop_target.py`：修正 `objc_getProtocol` 函数名及 64 位指针签名、修正 `draggingUpdated:` / `prepareForDragOperation:` ABI 签名、兼容 `public.file-url`、窗口缩放自动同步热区、透传鼠标事件恢复输入框完整编辑体验。
  - 扫描提速与防套娃：4 线程并发探测，自动排除目标输出目录 / `._*` / `*.remux.*`；扫描阶段启用「取消」按钮。
  - 转换升级：改用 `Popen` + `-progress pipe:1` 实现单文件实时进度/倍速及即时取消终止 ffmpeg；将已存在文件 `hvc1` 校验移入后台线程消除 UI 卡顿；支持同名输出冲突预警与防覆盖序号、NAS 优先 `remove + rename` 安全落盘。
  - 交互增强：修复原生 arm64 `.app` 启动误弹窗、修复点击行后按空格切换错行、支持未改目标时随源目录联动、支持点击表头排序、新增「打开目标文件夹」与「仅选失败项」、记忆用户选项。
  - 统一 `_build/build.py` 构建脚本，支持原生 Mach-O C 启动器与自动图标生成/ad-hoc 签名。
- v1.2.10：默认目标改为源文件夹下的 `remuxed`；简化勾选交互为“按格式批量勾选 + 点击任意行逐行勾选 + 一个全选/全不选”。
- v1.2.9：HEVC→hvc1 覆盖所有 HEVC 源；已存在但标签不合规的输出自动重转；修复逐行勾选不生效。
- v1.2.8：MOV/MP4 输出时把所有音轨标记为 default/enabled，修复多 mono 音轨只显示一条的问题。
- v1.2.7：扫描后格式筛选与逐行勾选。
- v1.2.6：修复 macOS 拖放文件夹到路径栏导致 native 崩溃的问题。
