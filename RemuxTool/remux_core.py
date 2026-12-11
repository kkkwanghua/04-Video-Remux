#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
视频批量重封装工具核心模块 (remux_core.py)
==========================================
纯标准库业务逻辑，不依赖 tkinter，便于单元测试与命令行复用。
"""

import datetime
import glob
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import traceback
from pathlib import Path

# ----------------------------- 配置与常量 -----------------------------

APP_VERSION = "1.3.0"
APP_NAME = "视频批量重封装工具"

# 需要扫描的视频扩展名（小写）
VIDEO_EXTS = {
    ".mp4", ".mov", ".mxf", ".mkv", ".avi", ".ts", ".mts", ".m2ts",
    ".m4v", ".webm", ".flv", ".wmv", ".mpg", ".mpeg", ".vob", ".ogv",
    ".3gp", ".divx", ".f4v", ".rmvb", ".rm", ".dat", ".dv", ".hevc", ".h264",
}

# 目标容器 -> (ffmpeg muxer 名, 输出扩展名)
CONTAINERS = {
    "MOV": {"muxer": "mov", "ext": ".mov"},
    "MP4": {"muxer": "mp4", "ext": ".mp4"},
    "MKV": {"muxer": "matroska", "ext": ".mkv"},
}

# 无窗口模式启动 ffmpeg（Windows 下隐藏控制台）
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 临时重封装文件名正则（避免被二次扫描）
_REMUX_TMP_RE = re.compile(r"\.remux\.[^./\\]+$", re.IGNORECASE)

# 保持 faulthandler 文件句柄的全局引用，避免函数返回后被 GC 关闭底层 fd
_FAULT_FH = None

_LOG_MAX_BYTES = 5 * 1024 * 1024  # 5 MB 简单轮转上限


# ----------------------------- 路径与日志 -----------------------------

def get_log_dir():
    """返回统一的日志目录：macOS 使用 ~/Library/Logs/VideoRemuxer，不可写时回退临时目录。"""
    candidates = []
    if sys.platform == "darwin":
        candidates.append(os.path.join(os.path.expanduser("~"), "Library", "Logs", "VideoRemuxer"))
    candidates.append(os.path.join(tempfile.gettempdir(), "VideoRemuxer"))
    for d in candidates:
        try:
            os.makedirs(d, exist_ok=True)
            return d
        except OSError:
            continue
    return tempfile.gettempdir()


def get_crash_log_path():
    return os.path.join(get_log_dir(), "remux_crash.log")


def get_fault_log_path():
    return os.path.join(get_log_dir(), "remux_fault.log")


def get_drop_log_path():
    return os.path.join(get_log_dir(), "remux_drop.log")


def get_config_path():
    """返回用户配置 JSON 路径。"""
    if sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "VideoRemuxer")
    else:
        base = os.path.join(os.path.expanduser("~"), ".video_remuxer")
    return os.path.join(base, "config.json")


def load_config():
    """读取上次保存的用户选项；不存在或损坏时返回空字典。"""
    path = get_config_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_config(cfg):
    """原子保存用户选项。"""
    path = get_config_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


def rotate_log_if_needed(path, max_bytes=_LOG_MAX_BYTES):
    """若单个日志文件超过上限，滚动为 .bak 避免无限增长。"""
    try:
        if os.path.isfile(path) and os.path.getsize(path) > max_bytes:
            bak = path + ".bak"
            if os.path.exists(bak):
                os.remove(bak)
            os.replace(path, bak)
    except OSError:
        pass


def _enable_faulthandler():
    """捕获 native 层致命信号(SIGSEGV/SIGABRT等)，把 Python 栈写入独立日志。"""
    global _FAULT_FH
    try:
        import faulthandler
        fault_log = get_fault_log_path()
        rotate_log_if_needed(fault_log)
        fh = open(fault_log, "a", encoding="utf-8")
        fh.write("\n===== faulthandler 启动 %s (v%s) =====\n" % (
            datetime.datetime.now().isoformat(timespec="seconds"), APP_VERSION))
        fh.flush()
        # 必须保存到模块全局变量：faulthandler.enable 只记录 fileno，不持有 Python 文件对象
        old_fh = _FAULT_FH
        _FAULT_FH = fh
        faulthandler.enable(file=fh, all_threads=True)
        if old_fh is not None and old_fh is not fh:
            try:
                old_fh.close()
            except Exception:
                pass
    except Exception:
        pass


def _crash_writer(tag):
    def _write(exc_type, exc, tb):
        try:
            crash_log = get_crash_log_path()
            rotate_log_if_needed(crash_log)
            with open(crash_log, "a", encoding="utf-8") as f:
                f.write("\n===== %s | %s (v%s) =====\n" % (
                    tag, datetime.datetime.now().isoformat(timespec="seconds"), APP_VERSION))
                f.write("".join(traceback.format_exception(exc_type, exc, tb)))
        except Exception:
            pass
        try:
            sys.__excepthook__(exc_type, exc, tb)
        except Exception:
            pass
    return _write


def install_crash_hooks():
    """安装主线程与子线程的未捕获异常钩子 + native 信号栈转储。"""
    _enable_faulthandler()
    sys.excepthook = _crash_writer("主线程未捕获异常")
    try:
        threading.excepthook = lambda args: _crash_writer("子线程未捕获异常")(
            args.exc_type, args.exc_value, args.exc_traceback)
    except Exception:
        pass


def log_crash(msg):
    """手动记录一条错误到崩溃日志。"""
    try:
        crash_log = get_crash_log_path()
        rotate_log_if_needed(crash_log)
        with open(crash_log, "a", encoding="utf-8") as f:
            f.write("\n[%s] %s\n" % (
                datetime.datetime.now().isoformat(timespec="seconds"), msg))
    except Exception:
        pass


# ----------------------------- 资源与 ffmpeg -----------------------------

def resource_dir():
    """
    返回资源根目录（内置 ffmpeg 所在层的父目录）。
    - .app 内运行时由 launcher 设置 REMUX_RESOURCE_DIR 指向 Resources/
    - 直接运行 py 时回退到脚本所在目录
    """
    env = os.environ.get("REMUX_RESOURCE_DIR")
    if env and os.path.isdir(env):
        return env
    return os.path.dirname(os.path.abspath(__file__))


def is_path_under(path, root):
    """安全判断 path 是否位于 root 目录之下（避免字符串前缀误判）。"""
    if not path or not root:
        return False
    try:
        p = os.path.realpath(path)
        r = os.path.realpath(root)
        return os.path.commonpath([p, r]) == r
    except ValueError:
        return False


def detect_macho_arches(path):
    """纯标准库解析 Mach-O 二进制架构列表（x86_64 / arm64 / arm64e 等）。"""
    MH_MAGIC = 0xfeedface
    MH_MAGIC_64 = 0xfeedfacf
    FAT_MAGIC = 0xcafebabe
    FAT_MAGIC_64 = 0xcafebabf

    CPU_ARCH_ABI64 = 0x01000000
    ARCH_NAMES = {
        7 | CPU_ARCH_ABI64: "x86_64",
        7: "i386",
        12 | CPU_ARCH_ABI64: "arm64",
        12 | 0x02000000: "arm64_32",
        12: "arm",
    }

    def _name(ctype, csub=0):
        base = ctype & 0xffffffff
        nm = ARCH_NAMES.get(base, f"unknown(0x{base:x})")
        if nm == "arm64" and (csub & 0x00ffffff) == 2:
            return "arm64e"
        return nm

    try:
        with open(path, "rb") as f:
            header = f.read(64)
        if len(header) < 8:
            return []
        magic_be = struct.unpack_from(">I", header, 0)[0]
        magic_le = struct.unpack_from("<I", header, 0)[0]

        if magic_be in (FAT_MAGIC, FAT_MAGIC_64):
            is64 = magic_be == FAT_MAGIC_64
            nfat = struct.unpack_from(">I", header, 4)[0]
            if nfat > 32:
                return []
            entry_size = 32 if is64 else 20
            need = 8 + nfat * entry_size
            with open(path, "rb") as f:
                buf = f.read(need)
            out = []
            off = 8
            for _ in range(nfat):
                if off + entry_size > len(buf):
                    break
                ctype, csub = struct.unpack_from(">ii", buf, off)
                out.append(_name(ctype, csub))
                off += entry_size
            return out

        if magic_le == MH_MAGIC_64 and len(header) >= 12:
            ctype, csub = struct.unpack_from("<ii", header, 4)
            return [_name(ctype, csub)]
        if magic_le == MH_MAGIC:
            ctype = struct.unpack_from("<i", header, 4)[0]
            return [_name(ctype)]
    except OSError:
        return []
    return []


def verify_ffmpeg(path):
    """实际执行一次 ffmpeg -version，确认候选可用。"""
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return False
    try:
        proc = subprocess.run(
            [path, "-version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW, timeout=10,
        )
        return proc.returncode == 0 and b"ffmpeg version" in proc.stdout
    except Exception:
        return False


def find_ffmpeg():
    """
    按优先级探测 ffmpeg，并对每个候选做真实执行验证。
    返回 (path, is_bundled)；找不到返回 (None, False)。
    """
    home = os.path.expanduser("~")
    tool_dir = resource_dir()

    candidates = [
        os.path.join(tool_dir, "bin", "ffmpeg"),
        os.path.join(tool_dir, "bin", "ffmpeg.exe"),
    ]
    p = shutil.which("ffmpeg")
    if p:
        candidates.append(p)
    candidates += sorted(glob.glob(
        os.path.join(home, ".workbuddy", "binaries", "python", "versions", "*", "bin", "ffmpeg")
    ), reverse=True)
    candidates += [
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        os.path.join(home, "bin", "ffmpeg"),
    ]

    seen = set()
    for c in candidates:
        real = os.path.realpath(c) if c else c
        if not c or c in seen or real in seen:
            continue
        seen.add(c)
        seen.add(real)
        if verify_ffmpeg(c):
            bundled = is_path_under(c, tool_dir)
            return c, bundled
    return None, False


# ----------------------------- 格式化 -----------------------------

def human_size(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return str(n)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def fmt_duration(sec):
    if sec is None:
        return "-"
    sec = max(0, int(sec))
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# ----------------------------- 媒体探测 -----------------------------

def parse_ffmpeg_probe_output(text):
    """
    解析 ffmpeg -i 的文本输出。
    返回 dict 或 None（无法识别时）。
    会跳过封面图 (attached pic) 作为主视频流。
    """
    duration = None
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)", text)
    if m:
        h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
        duration = h * 3600 + mi * 60 + s

    video_codec = None
    video_tag = None
    width = height = None
    is_hev1 = False
    video_streams = 0
    audio_streams = 0
    primary_video_idx = 0
    raw_video_idx = -1

    for line in text.splitlines():
        if "Stream #" not in line:
            continue
        if "Video:" in line:
            raw_video_idx += 1
            is_attached = "(attached pic)" in line.lower()
            if is_attached:
                continue
            video_streams += 1
            if video_codec is None:  # 取第一条真实视频轨作为代表
                primary_video_idx = raw_video_idx
                vm = re.search(r"Video:\s*([a-zA-Z0-9_]+)", line)
                if vm:
                    video_codec = vm.group(1).lower()
                # 兼容大小写及含空格的 4 字符 fourcc（如 hvc1 / H264 / apch）
                tm = re.search(r"\(([a-zA-Z0-9 _]{4})\s*/\s*0x", line)
                if tm:
                    video_tag = tm.group(1).strip().lower()
                dm = re.search(r",\s*(\d{2,5})x(\d{2,5})(?:[\s,\[]|$)", line)
                if not dm:
                    dm = re.search(r"\b(\d{3,5})x(\d{3,5})\b", line)
                if dm:
                    width, height = int(dm.group(1)), int(dm.group(2))
                if video_tag == "hev1" or "hev1" in line.lower():
                    is_hev1 = True
        elif "Audio:" in line:
            audio_streams += 1

    if video_streams == 0 and audio_streams == 0:
        return None

    return {
        "duration": duration,
        "video_codec": video_codec,
        "video_tag": video_tag,
        "width": width,
        "height": height,
        "is_hevc": video_codec in ("hevc", "h265"),
        "is_hev1": is_hev1,
        "video_streams": video_streams,
        "audio_streams": audio_streams,
        "primary_video_idx": primary_video_idx,
    }


def probe_streams(ffmpeg, path, timeout=60):
    """用 ffmpeg -i 探测流信息（只读头部，不解码）。"""
    cmd = [ffmpeg, "-hide_banner", "-i", path]
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW, timeout=timeout,
        )
    except Exception:
        return None
    text = proc.stderr.decode("utf-8", "replace") + proc.stdout.decode("utf-8", "replace")
    return parse_ffmpeg_probe_output(text)


# ----------------------------- 扫描与路径规划 -----------------------------

def is_ignorable_filename(name):
    """过滤 macOS 元数据隐藏文件与残留的临时重封装文件。"""
    if not name:
        return True
    if name.startswith("._") or name == ".DS_Store":
        return True
    if _REMUX_TMP_RE.search(name):
        return True
    return False


def collect_video_files(src, recursive=True, exclude_dirs=None):
    """
    收集 src 下的视频文件，自动排除目标输出目录、AppleDouble (._*) 与临时文件 (*.remux.*)。
    """
    src_real = os.path.realpath(src)
    excl_reals = []
    for d in (exclude_dirs or ()):
        if d:
            rd = os.path.realpath(d)
            # 只有当排除目录不是 src 本身（而是子目录或其它目录）时才剪枝
            if rd != src_real:
                excl_reals.append(rd)

    def _is_excluded_dir(dir_path):
        rd = os.path.realpath(dir_path)
        for ex in excl_reals:
            try:
                if os.path.commonpath([rd, ex]) == ex:
                    return True
            except ValueError:
                continue
        return False

    files = []
    if recursive:
        for root, dirs, names in os.walk(src):
            # 剪枝排除目标输出目录和 macOS 隐藏目录（如 .Spotlight-V100 / .Trashes）
            kept_dirs = []
            for d in dirs:
                if d.startswith("."):
                    continue
                full_d = os.path.join(root, d)
                if _is_excluded_dir(full_d):
                    continue
                kept_dirs.append(d)
            dirs[:] = kept_dirs
            for n in names:
                if is_ignorable_filename(n):
                    continue
                if Path(n).suffix.lower() in VIDEO_EXTS:
                    files.append(os.path.join(root, n))
    else:
        for n in os.listdir(src):
            if is_ignorable_filename(n):
                continue
            fp = os.path.join(src, n)
            if os.path.isfile(fp) and Path(n).suffix.lower() in VIDEO_EXTS:
                files.append(fp)

    files.sort()
    return files


def default_target_for_source(src):
    """选择源文件夹后，默认在源文件夹自身下建立 remuxed。"""
    src = os.path.expanduser((src or "").strip())
    if not src:
        return src
    src = os.path.normpath(src)
    if os.path.basename(src).lower() == "remuxed":
        return src
    return os.path.join(src, "remuxed")


def compute_output_plan(scan_results, dst, container, keep_tree):
    """
    根据勾选结果计算输出任务列表，检测：
      - 未勾选跳过数 (skipped_filtered)
      - 源与目标同路径跳过列表 (same_as_source)
      - 不保留目录层级时的同名目标冲突 (collisions)，并自动生成去重后的安全路径
    返回 dict:
      jobs: list of (info, dst_path, out_rel)
      skipped_filtered: int
      same_as_source: list of info
      collisions: list of (info, original_out_rel, resolved_out_rel)
    """
    ext = CONTAINERS[container]["ext"]
    jobs = []
    skipped_filtered = 0
    same_as_source = []
    collisions = []
    used_norm_paths = set()

    for info in scan_results:
        if not info.get("enabled", True):
            skipped_filtered += 1
            continue
        rel = info["rel"]
        if keep_tree:
            out_rel = os.path.splitext(rel)[0] + ext
        else:
            out_rel = os.path.splitext(os.path.basename(rel))[0] + ext

        dst_path = os.path.join(dst, out_rel)
        # 防止源=目标同一路径
        if os.path.realpath(dst_path) == os.path.realpath(info["path"]):
            same_as_source.append(info)
            continue

        # 冲突检测（主要发生在 keep_tree=False 或不同扩展名源文件同名转到同一容器时）
        norm_key = os.path.normcase(os.path.abspath(dst_path))
        if norm_key in used_norm_paths:
            orig_rel = out_rel
            base_rel, rel_ext = os.path.splitext(out_rel)
            idx = 2
            while True:
                cand_rel = f"{base_rel}_{idx}{rel_ext}"
                cand_dst = os.path.join(dst, cand_rel)
                cand_key = os.path.normcase(os.path.abspath(cand_dst))
                if cand_key not in used_norm_paths and os.path.realpath(cand_dst) != os.path.realpath(info["path"]):
                    out_rel = cand_rel
                    dst_path = cand_dst
                    norm_key = cand_key
                    break
                idx += 1
            collisions.append((info, orig_rel, out_rel))

        used_norm_paths.add(norm_key)
        jobs.append((info, dst_path, out_rel))

    return {
        "jobs": jobs,
        "skipped_filtered": skipped_filtered,
        "same_as_source": same_as_source,
        "collisions": collisions,
    }


# ----------------------------- 命令构造与进度解析 -----------------------------

def build_remux_cmd(
    ffmpeg,
    src,
    dst,
    container,
    fix_hev1,
    is_hevc=False,
    video_streams=1,
    primary_video_idx=0,
    progress_pipe=False,
):
    """
    构造无损重封装命令。
    只取主视频轨 + 所有音轨，跳过 MXF 的辅助数据轨，不使用 faststart。
    """
    muxer = CONTAINERS[container]["muxer"]
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
    ]
    if progress_pipe:
        cmd += ["-progress", "pipe:1", "-nostats"]
    cmd += ["-i", src]

    if video_streams > 0:
        cmd += ["-map", f"0:v:{int(primary_video_idx)}"]
    cmd += [
        "-map", "0:a?",        # 所有音频轨（不存在则跳过）
        "-c", "copy",          # 无损：直接拷贝码流
        "-map_metadata", "0",  # 保留元数据
        "-f", muxer,           # 显式指定封装格式（不依赖扩展名）
    ]
    if muxer in ("mov", "mp4"):
        cmd += ["-disposition:a", "1"]
    if fix_hev1 and is_hevc and video_streams > 0 and muxer in ("mov", "mp4"):
        cmd += ["-tag:v", "hvc1"]
    cmd.append(dst)
    return cmd


def parse_progress_line(line):
    """
    解析 ffmpeg -progress pipe:1 的单行输出，返回 (key, value) 或 None。
    支持：
      - out_time_us / out_time_ms -> ("time_sec", float)
      - out_time=HH:MM:SS.xxxxxx  -> ("time_sec", float)
      - speed=12.3x               -> ("speed", "12.3x")
      - progress=continue|end     -> ("progress", str)
    """
    if not line or "=" not in line:
        return None
    k, v = line.strip().split("=", 1)
    k = k.strip()
    v = v.strip()
    if k in ("out_time_us", "out_time_ms"):
        if v == "N/A":
            return None
        try:
            # 注意：ffmpeg 的 out_time_ms 历史实现单位也是微秒
            return ("time_sec", max(0.0, int(v) / 1_000_000.0))
        except ValueError:
            return None
    if k == "out_time":
        m = re.match(r"(\d+):(\d+):(\d+\.?\d*)", v)
        if m:
            sec = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
            return ("time_sec", max(0.0, sec))
        return None
    if k == "speed":
        if v and v != "N/A":
            return ("speed", v)
        return None
    if k == "progress":
        return ("progress", v)
    return None


def check_existing_output(ffmpeg, dst_path, container, fix_hev1, is_hevc):
    """
    在后台线程检查目标是否已存在以及是否需要因 HEVC hev1 坏标签而重转。
    返回 (action, detail)：
      - ("proceed", "")       : 目标不存在，正常转换
      - ("skip", "")          : 目标已存在且合规，跳过
      - ("retry_hevc", tag)   : 目标已存在但 HEVC 标签非 hvc1，需重转
    """
    if not os.path.exists(dst_path):
        return ("proceed", "")
    if fix_hev1 and container in ("MOV", "MP4") and is_hevc:
        v = probe_streams(ffmpeg, dst_path)
        if not v or not v.get("is_hevc") or v.get("video_tag") != "hvc1":
            return ("retry_hevc", (v.get("video_tag") if v else "unknown") or "none")
    return ("skip", "")


def safe_replace_file(tmp_path, dst_path):
    """
    安全落盘临时文件到目标路径（适配本地与 NAS/SMB 挂载）：
      1. 首选原子 os.replace
      2. 若失败，尝试删除旧目标 + os.rename（避免大文件重复拷贝）
      3. 若跨文件系统等仍失败，回退 shutil.copy2；失败时清理残缺 dst_path
    """
    try:
        os.replace(tmp_path, dst_path)
        return
    except OSError:
        pass

    # 第二步：部分 SMB 挂载不允许覆盖式 rename，先删旧目标再 rename
    try:
        if os.path.exists(dst_path):
            os.remove(dst_path)
        os.rename(tmp_path, dst_path)
        return
    except OSError:
        pass

    # 第三步：跨设备或特殊文件系统，退化为复制；若失败则清理残缺文件
    try:
        shutil.copy2(tmp_path, dst_path)
    except Exception:
        if os.path.exists(dst_path):
            try:
                os.remove(dst_path)
            except OSError:
                pass
        raise
    else:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
