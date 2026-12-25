#!/bin/bash
# 视频批量重封装工具 - macOS 双击启动脚本
# 自动探测带现代 tkinter (Tk >= 8.6) 的 Python，跳过 macOS 自带会闪退的 Tk 8.5

cd "$(dirname "$0")" || exit 1

PY=""
CANDIDATES=(
  "/Library/Frameworks/Python.framework/Versions/Current/bin/python3"
  "/opt/homebrew/bin/python3"
  "/usr/local/bin/python3"
  "$HOME/.workbuddy/binaries/python/versions/current/bin/python3"
  "$HOME/.workbuddy/binaries/python/versions/3.13.12/bin/python3"
)

# 追加 WorkBuddy 其它版本（倒序优先高版本）
for p in "$HOME"/.workbuddy/binaries/python/versions/*/bin/python3; do
  [ -x "$p" ] && CANDIDATES+=("$p")
done

# PATH 中的 python3 放在最后，避免优先命中 macOS 系统自带的 Tk 8.5 (/usr/bin/python3)
PATH_PY="$(command -v python3 2>/dev/null)"
[ -n "$PATH_PY" ] && CANDIDATES+=("$PATH_PY")

for p in "${CANDIDATES[@]}"; do
  [ -n "$p" ] || continue
  [ -x "$p" ] || continue
  # macOS 系统自带 Python 3.9 使用已废弃的 Tk 8.5，调用 tk.Tk() 会直接 SIGABRT 闪退
  if "$p" -c "import tkinter; assert tkinter.TkVersion >= 8.6" >/dev/null 2>&1; then
    PY="$p"
    break
  fi
done

if [ -z "$PY" ]; then
  osascript -e 'display dialog "未找到带可用图形界面支持(Tk >= 8.6)的 Python。\n\nmacOS 系统自带的 Python 3.9 (Tk 8.5) 会导致闪退。\n请从 python.org 安装新版 Python 3，或运行 brew install python-tk。" buttons {"确定"} with icon stop' >/dev/null 2>&1
  echo "错误：未找到带 Tk >= 8.6 的 Python，退出。"
  exit 1
fi

echo "使用 Python: $PY"
exec "$PY" "$(dirname "$0")/remux_gui.py"
