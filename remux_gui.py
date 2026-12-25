#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
视频批量重封装工具 (Video Batch Remuxer)  v1.3.1
================================================
批量扫描文件夹下的视频文件，无损重封装（stream copy，不重新编码）到
指定的容器格式（MOV / MP4 / MKV），可保留子目录层级。

用法：
  python3 remux_gui.py
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import queue
import subprocess
import sys
import threading
import time
import traceback

import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext

from remux_core import (
    APP_NAME,
    APP_VERSION,
    CONTAINERS,
    CREATE_NO_WINDOW,
    VIDEO_EXTS,
    build_remux_cmd,
    check_existing_output,
    collect_video_files,
    compute_output_plan,
    default_target_for_source,
    detect_macho_arches,
    find_ffmpeg,
    fmt_duration,
    get_log_dir,
    human_size,
    install_crash_hooks,
    is_path_under,
    load_config,
    log_crash,
    parse_progress_line,
    probe_streams,
    resource_dir,
    safe_replace_file,
    save_config,
)


def _open_in_file_manager(path):
    """在系统文件管理器（macOS Finder）中打开目录。"""
    if not path or not os.path.exists(path):
        return False
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", path])
        elif sys.platform.startswith("win"):
            os.startfile(path)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", path])
        return True
    except Exception:
        return False


class RemuxApp:
    def __init__(self, root, ffmpeg_path, ffmpeg_bundled=False):
        self.root = root
        self.ffmpeg = ffmpeg_path
        self.ffmpeg_bundled = ffmpeg_bundled

        self.scan_results = []     # list of dict
        self.row_by_iid = {}       # iid -> info dict (O(1) 查找)
        self.ext_vars = {}
        self.ext_buttons = {}
        self._sort_col = None
        self._sort_reverse = False

        self.running = False
        self.scanning = False
        self.cancel_flag = threading.Event()
        self.scan_cancel = threading.Event()
        self._proc_lock = threading.Lock()
        self.current_proc = None
        self.msg_queue = queue.Queue()

        # 目标目录自动联动标志：用户未手动改过目标时，切换源目录会自动跟随更新
        self._dst_is_auto = True
        self._programmatic_dst = False

        root.title(f"{APP_NAME}  v{APP_VERSION}  ·  Video Batch Remuxer")
        root.geometry("1000x740")
        root.minsize(880, 620)

        self._build_app_menu(root)

        self.style = ttk.Style()
        try:
            available = self.style.theme_names()
            for pref in ("aqua", "clam", "vista", "default"):
                if pref in available:
                    self.style.theme_use(pref)
                    break
        except Exception:
            pass

        cfg = load_config()
        saved_container = cfg.get("container", "MOV")
        if saved_container not in CONTAINERS:
            saved_container = "MOV"

        self.src_var = tk.StringVar()
        self.dst_var = tk.StringVar()
        self.container_var = tk.StringVar(value=saved_container)
        self.recursive_var = tk.BooleanVar(value=bool(cfg.get("recursive", True)))
        self.keep_tree_var = tk.BooleanVar(value=bool(cfg.get("keep_tree", True)))
        self.fix_hev1_var = tk.BooleanVar(value=bool(cfg.get("fix_hev1", True)))
        self.skip_existing_var = tk.BooleanVar(value=bool(cfg.get("skip_existing", True)))

        # 监听目标路径栏手动编辑
        self.dst_var.trace_add("write", self._on_dst_var_write)

        self._build_ui()
        self._on_container_change(save=False)
        self._poll_queue()

        src_note = "（工具内置·离线可用）" if self.ffmpeg_bundled else "（系统/已安装）"
        self._log(f"已加载 ffmpeg{src_note}：{self.ffmpeg}")
        self._check_ffmpeg_arch_note()
        self._log("请选择源文件夹和目标格式，然后扫描。")

    def _check_ffmpeg_arch_note(self):
        """在 Apple Silicon 上检测内置 ffmpeg 架构，仅确实为 x86_64 时记录温和提示。"""
        if not self.ffmpeg_bundled or sys.platform != "darwin":
            return
        try:
            machine = os.uname().machine
        except Exception:
            return
        if machine != "arm64":
            return
        arches = detect_macho_arches(self.ffmpeg)
        if arches and "arm64" not in arches and "arm64e" not in arches and "x86_64" in arches:
            self._log(
                "提示：当前为 Apple Silicon，内置 ffmpeg 为 x86_64 架构（正通过 Rosetta 2 运行）；"
                "如需原生性能可使用 arm64 版应用或替换 bin/ffmpeg。"
            )

    def _persist_config(self):
        save_config({
            "container": self.container_var.get(),
            "recursive": bool(self.recursive_var.get()),
            "keep_tree": bool(self.keep_tree_var.get()),
            "fix_hev1": bool(self.fix_hev1_var.get()),
            "skip_existing": bool(self.skip_existing_var.get()),
        })

    def _build_app_menu(self, root):
        """构建应用菜单（含关于与打开日志目录）。"""
        try:
            menubar = tk.Menu(root)
            app_menu = tk.Menu(menubar, tearoff=0)
            app_menu.add_command(label=f"关于 {APP_NAME}", command=self._show_about)
            app_menu.add_command(label="打开日志目录", command=self._open_log_dir)
            app_menu.add_separator()
            app_menu.add_command(label="退出", command=self._on_close)
            menubar.add_cascade(label=APP_NAME, menu=app_menu)

            help_menu = tk.Menu(menubar, tearoff=0)
            help_menu.add_command(label="打开日志目录", command=self._open_log_dir)
            help_menu.add_separator()
            help_menu.add_command(label=f"关于 {APP_NAME}", command=self._show_about)
            menubar.add_cascade(label="帮助", menu=help_menu)
            root.config(menu=menubar)
        except Exception:
            pass

    def _show_about(self):
        ff_note = "ffmpeg 已内置 · 完全离线运行" if self.ffmpeg_bundled else "使用本机已安装的 ffmpeg"
        messagebox.showinfo(
            "关于",
            f"{APP_NAME}\n"
            f"Video Batch Remuxer\n\n"
            f"版本：v{APP_VERSION}\n"
            f"功能：批量无损重封装视频（MXF→MOV / HEVC 标签修复 / MKV→MP4）\n\n"
            f"{ff_note}\n"
            f"日志目录：{get_log_dir()}",
        )

    @staticmethod
    def _open_log_dir():
        log_dir = get_log_dir()
        if not _open_in_file_manager(log_dir):
            messagebox.showinfo("日志目录", f"日志目录位于：\n{log_dir}")

    @staticmethod
    def _is_bundled(path):
        return is_path_under(path, resource_dir())

    # ------------------------- UI -------------------------
    def _build_ui(self):
        pad = {"padx": 8, "pady": 5}

        # -- 路径选择 --
        path_frame = ttk.LabelFrame(self.root, text="① 选择路径")
        path_frame.pack(fill="x", **pad)

        ttk.Label(path_frame, text="源文件夹：").grid(row=0, column=0, sticky="w", padx=8, pady=6)
        self.src_entry = ttk.Entry(path_frame, textvariable=self.src_var, width=76)
        self.src_entry.grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Button(path_frame, text="浏览…", command=self._pick_src).grid(row=0, column=2, padx=6)

        ttk.Label(path_frame, text="目标文件夹：").grid(row=1, column=0, sticky="w", padx=8, pady=6)
        self.dst_entry = ttk.Entry(path_frame, textvariable=self.dst_var, width=76)
        self.dst_entry.grid(row=1, column=1, sticky="ew", padx=4)
        ttk.Button(path_frame, text="浏览…", command=self._pick_dst).grid(row=1, column=2, padx=6)

        hint = ttk.Label(
            path_frame,
            text="提示：可拖入文件夹；未手动指定目标时，默认跟随源文件夹在其下建立 remuxed",
            foreground="#888",
        )
        hint.grid(row=2, column=1, sticky="w", padx=4, pady=(2, 4))

        path_frame.columnconfigure(1, weight=1)

        # 启用原生拖放（不阻塞 UI，失败也不影响主功能）
        self.root.after(150, self._setup_drop)

        # -- 选项 --
        opt_frame = ttk.LabelFrame(self.root, text="② 转换选项")
        opt_frame.pack(fill="x", **pad)

        ttk.Label(opt_frame, text="目标格式：").grid(row=0, column=0, sticky="w", padx=8, pady=6)
        fmt_cb = ttk.Combobox(
            opt_frame, textvariable=self.container_var,
            values=list(CONTAINERS.keys()), state="readonly", width=10,
        )
        fmt_cb.grid(row=0, column=1, sticky="w", padx=4)
        fmt_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_container_change(save=True))

        ttk.Checkbutton(
            opt_frame, text="扫描子文件夹", variable=self.recursive_var,
            command=self._persist_config,
        ).grid(row=0, column=2, sticky="w", padx=14)
        ttk.Checkbutton(
            opt_frame, text="保留子目录层级", variable=self.keep_tree_var,
            command=self._persist_config,
        ).grid(row=0, column=3, sticky="w", padx=14)
        self.fix_hev1_cb = ttk.Checkbutton(
            opt_frame, text="修复 HEVC 标签(hvc1，仅 MOV/MP4)", variable=self.fix_hev1_var,
            command=self._persist_config,
        )
        self.fix_hev1_cb.grid(row=1, column=2, sticky="w", padx=14, pady=6)
        ttk.Checkbutton(
            opt_frame, text="跳过已存在文件", variable=self.skip_existing_var,
            command=self._persist_config,
        ).grid(row=1, column=3, sticky="w", padx=14, pady=6)

        self.hint_var = tk.StringVar(value="输出：*.mov")
        ttk.Label(opt_frame, textvariable=self.hint_var, foreground="#555").grid(
            row=0, column=4, sticky="w", padx=14)

        # -- 操作按钮 --
        btn_frame = ttk.Frame(self.root)
        btn_frame.pack(fill="x", **pad)
        self.scan_btn = ttk.Button(btn_frame, text="扫描文件", command=self._scan)
        self.scan_btn.pack(side="left", padx=5)
        self.start_btn = ttk.Button(btn_frame, text="开始转换", command=self._start)
        self.start_btn.pack(side="left", padx=5)
        self.cancel_btn = ttk.Button(btn_frame, text="取消", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=5)
        self.open_dst_btn = ttk.Button(btn_frame, text="打开目标文件夹", command=self._open_dst)
        self.open_dst_btn.pack(side="left", padx=5)
        ttk.Button(btn_frame, text="清空日志", command=self._clear_log).pack(side="left", padx=5)
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(btn_frame, textvariable=self.status_var, foreground="#0a6").pack(side="right", padx=10)

        # -- 文件列表 --
        list_frame = ttk.LabelFrame(self.root, text="③ 待转换文件")
        list_frame.pack(fill="both", expand=True, padx=8, pady=5)

        filter_frame = ttk.Frame(list_frame)
        filter_frame.pack(fill="x", padx=4, pady=(4, 2))
        ttk.Label(filter_frame, text="按格式勾选：").pack(side="left")
        self.filter_box = ttk.Frame(filter_frame)
        self.filter_box.pack(side="left", fill="x", expand=True)
        self.select_failed_btn = ttk.Button(
            filter_frame, text="仅选失败项", width=10, command=self._select_failed_only, state="disabled"
        )
        self.select_failed_btn.pack(side="left", padx=2)
        self.select_all_btn = ttk.Button(
            filter_frame, text="全选", width=8, command=self._toggle_select_all
        )
        self.select_all_btn.pack(side="left", padx=2)
        self.filter_count_var = tk.StringVar(value="")
        ttk.Label(filter_frame, textvariable=self.filter_count_var,
                  foreground="#555", width=14).pack(side="left", padx=(6, 2))
        ttk.Label(filter_frame, text="点击行勾选 · 点击表头排序",
                  foreground="#888").pack(side="left", padx=(4, 2))

        cols = ("sel", "file", "codec", "resolution", "duration", "size", "status")
        self.tree = ttk.Treeview(list_frame, columns=cols, show="headings", height=10)
        self._base_headings = {
            "sel": ("选", 42), "file": ("文件", 350), "codec": ("视频编码", 125),
            "resolution": ("分辨率", 100), "duration": ("时长", 85),
            "size": ("大小", 85), "status": ("状态", 95),
        }
        for c in cols:
            if c == "sel":
                self.tree.heading(c, text=self._base_headings[c][0])
            else:
                self.tree.heading(
                    c, text=self._base_headings[c][0],
                    command=lambda col=c: self._sort_by(col),
                )
            self.tree.column(c, width=self._base_headings[c][1], anchor="w",
                             stretch=(c in ("file",)))
        self.tree.column("sel", anchor="center", stretch=False)
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<space>", self._on_tree_space)
        vs = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vs.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        vs.pack(side="right", fill="y", pady=4)

        # -- 进度条 --
        prog_frame = ttk.Frame(self.root)
        prog_frame.pack(fill="x", **pad)
        self.progress = ttk.Progressbar(prog_frame, mode="determinate", value=0, maximum=100)
        self.progress.pack(fill="x", side="left", expand=True, padx=(0, 8))
        self.prog_label = ttk.Label(prog_frame, text="0%", width=6)
        self.prog_label.pack(side="right")

        # -- 日志 --
        log_frame = ttk.LabelFrame(self.root, text="日志")
        log_frame.pack(fill="both", expand=True, padx=8, pady=5)
        self.log = scrolledtext.ScrolledText(log_frame, height=8, state="disabled", wrap="word")
        self.log.pack(fill="both", expand=True, padx=4, pady=4)

    def _on_container_change(self, save=True):
        container = self.container_var.get()
        ext = CONTAINERS[container]["ext"]
        self.hint_var.set(f"输出：*{ext}")
        if hasattr(self, "fix_hev1_cb"):
            if container in ("MOV", "MP4"):
                self.fix_hev1_cb.configure(state="normal")
            else:
                self.fix_hev1_cb.configure(state="disabled")
        if save:
            self._persist_config()

    def _on_dst_var_write(self, *_args):
        if self._programmatic_dst:
            return
        if not self.dst_var.get().strip():
            # 清空后恢复自动联动
            self._dst_is_auto = True
        else:
            self._dst_is_auto = False

    def _set_dst(self, path, is_auto):
        self._programmatic_dst = True
        try:
            self.dst_var.set(path)
            self._dst_is_auto = is_auto
        finally:
            self._programmatic_dst = False

    def _apply_source_path(self, src_path):
        self.src_var.set(src_path)
        if self._dst_is_auto or not self.dst_var.get().strip():
            self._set_dst(default_target_for_source(src_path), is_auto=True)

    def _pick_src(self):
        d = filedialog.askdirectory(title="选择源文件夹")
        if d:
            self._apply_source_path(d)

    def _pick_dst(self):
        d = filedialog.askdirectory(title="选择目标文件夹")
        if d:
            # 用户明确选择的目标路径原样使用，并关闭自动跟随
            self._set_dst(d, is_auto=False)

    def _open_dst(self):
        dst = os.path.expanduser(self.dst_var.get().strip())
        if not dst:
            messagebox.showinfo("提示", "尚未设置目标文件夹。")
            return
        if not os.path.isdir(dst):
            messagebox.showinfo("提示", f"目标文件夹尚未创建：\n{dst}")
            return
        _open_in_file_manager(dst)

    @staticmethod
    def _normalize_dropped(path):
        """拖入项若是文件则取其所在目录；规范化路径。"""
        path = os.path.expanduser(path)
        if os.path.isfile(path):
            path = os.path.dirname(path)
        return path

    def _setup_drop(self):
        """为源/目标路径栏启用 macOS 原生拖放。"""
        try:
            import drop_target
        except Exception as e:
            self._log(f"（拖放不可用：{e}）")
            return

        def make_drop(role):
            def cb(path):
                # 原生回调位于 AppKit/ctypes 临时 tstate，绝不直接调用 Tk，仅入队。
                try:
                    p = self._normalize_dropped(path)
                    if role == "target":
                        self.msg_queue.put(("dstdrop", p))
                    else:
                        self.msg_queue.put(("srcdrop", p))
                except Exception:
                    pass
            return cb

        ok1 = drop_target.enable_drop(self.root, self.src_entry, make_drop("source"))
        ok2 = drop_target.enable_drop(self.root, self.dst_entry, make_drop("target"))
        if ok1 and ok2:
            self._log("拖放已启用：可把文件夹直接拖入路径栏。")

    # ------------------------- 日志与主线程队列 -------------------------
    def _log(self, msg):
        self.msg_queue.put(("log", msg))

    def _clear_log(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _poll_queue(self):
        """主线程轮询队列，安全更新 UI。"""
        try:
            # 批量处理队列消息，单次最多取 200 条避免极端情况下卡住主循环
            for _ in range(200):
                item = self.msg_queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    self.log.configure(state="normal")
                    self.log.insert("end", item[1] + "\n")
                    self.log.see("end")
                    self.log.configure(state="disabled")
                elif kind == "status":
                    self.status_var.set(item[1])
                elif kind == "dstdrop":
                    self._set_dst(item[1], is_auto=False)
                elif kind == "srcdrop":
                    self._apply_source_path(item[1])
                elif kind == "progress":
                    pct = max(0.0, min(100.0, float(item[1])))
                    self.progress["value"] = pct
                    self.prog_label.configure(text=f"{int(pct)}%")
                elif kind == "tree":
                    iid, status = item[1], item[2]
                    if self.tree.exists(iid):
                        vals = list(self.tree.item(iid, "values"))
                        vals[6] = status
                        self.tree.item(iid, values=vals)
                    info = self.row_by_iid.get(iid)
                    if info is not None:
                        info["last_status"] = status
                elif kind == "worker_done":
                    fail_count = item[1]
                    self._on_worker_done(fail_count)
                elif kind == "scan_row":
                    self._append_scan_row(item[1])
                elif kind == "scan_result":
                    count, cancelled = item[1], item[2]
                    if cancelled:
                        self.status_var.set(f"扫描已取消：已发现 {count} 个文件")
                        self._log(f"扫描已取消，当前列表保留 {count} 个文件。")
                    else:
                        self.status_var.set(f"扫描完成：{count} 个文件")
                        self._log(f"扫描完成，共 {count} 个可转换文件。")
                        if count == 0:
                            self._log("没有找到可转换的视频文件。")
                    self._on_scan_done()
        except queue.Empty:
            pass
        except Exception:
            log_crash("_poll_queue 异常:\n" + traceback.format_exc())
        self.root.after(100, self._poll_queue)

    # ------------------------- 扫描 -------------------------
    def _scan(self):
        src = os.path.expanduser(self.src_var.get().strip())
        if not src or not os.path.isdir(src):
            messagebox.showwarning("提示", "请先选择有效的源文件夹。")
            return
        if self.scanning or self.running:
            return

        self._clear_log()
        for row in self.tree.get_children():
            self.tree.delete(row)
        for w in self.filter_box.winfo_children():
            w.destroy()
        self.ext_vars = {}
        self.ext_buttons = {}
        self.filter_count_var.set("")
        self.scan_results = []
        self.row_by_iid = {}
        self._reset_sort_headers()
        self.select_failed_btn.configure(state="disabled")
        self._log(f"开始扫描：{src}")

        recursive = self.recursive_var.get()
        dst = os.path.expanduser(self.dst_var.get().strip())
        exclude_dirs = [dst] if dst else []
        # 如果默认输出目录尚未填但位于源下 remuxed，也防止扫进历史 remuxed
        auto_remuxed = default_target_for_source(src)
        if auto_remuxed and auto_remuxed not in exclude_dirs:
            exclude_dirs.append(auto_remuxed)

        try:
            files = collect_video_files(src, recursive=recursive, exclude_dirs=exclude_dirs)
        except Exception as e:
            self._log(f"  [错误] 遍历文件夹失败：{e}")
            log_crash("_scan 遍历失败: " + traceback.format_exc())
            return

        self._log(f"发现 {len(files)} 个视频文件，正在并发读取编码信息…")
        if not files:
            self.status_var.set("扫描完成：0 个文件")
            self._log("没有找到可转换的视频文件。")
            return

        self.scanning = True
        self.scan_cancel.clear()
        self.scan_btn.configure(state="disabled")
        self.start_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.status_var.set(f"扫描中… 0/{len(files)}")
        threading.Thread(target=self._scan_worker, args=(src, files), daemon=True).start()

    def _probe_one_file(self, src, fp):
        if self.scan_cancel.is_set():
            return None
        info = probe_streams(self.ffmpeg, fp)
        if info is None:
            return ("unrecognized", fp)
        try:
            size = os.path.getsize(fp)
        except OSError:
            size = 0
        try:
            rel = os.path.relpath(fp, src)
        except ValueError:
            rel = os.path.basename(fp)
        info.update({"path": fp, "rel": rel, "size": size})
        return ("ok", info)

    def _scan_worker(self, src, files):
        """后台并发探测编码，结果通过队列回报主线程，支持随时取消。"""
        total = len(files)
        found = 0
        done_cnt = 0
        workers = min(4, max(1, total))
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {pool.submit(self._probe_one_file, src, fp): fp for fp in files}
                for fut in as_completed(future_map):
                    if self.scan_cancel.is_set():
                        for pending in future_map:
                            pending.cancel()
                        break
                    done_cnt += 1
                    self.msg_queue.put(("status", f"扫描中… {done_cnt}/{total}"))
                    try:
                        res = fut.result()
                    except Exception:
                        continue
                    if not res:
                        continue
                    kind, payload = res
                    if kind == "unrecognized":
                        self.msg_queue.put(("log", f"  [跳过] 无法识别：{os.path.basename(payload)}"))
                    else:
                        found += 1
                        self.msg_queue.put(("scan_row", payload))
        except Exception:
            log_crash("_scan_worker 异常:\n" + traceback.format_exc())
            self.msg_queue.put(("log", "  [错误] 扫描过程出现异常，详见崩溃日志。"))
        finally:
            self.msg_queue.put(("scan_result", found, self.scan_cancel.is_set()))

    def _on_scan_done(self):
        self.scanning = False
        # 并发扫描返回顺序不定，完成后按相对路径统一整理列表顺序
        self.scan_results.sort(key=lambda x: x["rel"].lower())
        self._reorder_tree_from_results()
        self._build_ext_filter()
        self.scan_btn.configure(state="normal")
        self.start_btn.configure(state="normal")
        self.cancel_btn.configure(state="disabled")

    def _format_codec_label(self, info):
        if info.get("video_streams", 0) == 0:
            return "仅音频"
        codec = (info.get("video_codec") or "?").upper()
        if info.get("is_hevc", False):
            codec += " (HEVC)"
        return codec

    def _append_scan_row(self, info):
        """在主线程把单条扫描结果插入列表。"""
        codec = self._format_codec_label(info)
        dur = fmt_duration(info["duration"])
        res = f"{info['width']}x{info['height']}" if info["width"] else "-"
        iid = self.tree.insert("", "end", values=(
            "☑", info["rel"], codec, res, dur, human_size(info["size"]), "待转换"
        ))
        info["iid"] = iid
        info["ext"] = os.path.splitext(info["path"])[1].lower()
        info["row_enabled"] = True
        info["enabled"] = True
        info["last_status"] = "待转换"
        self.scan_results.append(info)
        self.row_by_iid[iid] = info

    # ------------------------- 排序 -------------------------
    def _reset_sort_headers(self):
        self._sort_col = None
        self._sort_reverse = False
        for c, (label, _) in self._base_headings.items():
            self.tree.heading(c, text=label)

    def _reorder_tree_from_results(self):
        for idx, info in enumerate(self.scan_results):
            iid = info.get("iid")
            if iid and self.tree.exists(iid):
                self.tree.move(iid, "", idx)

    def _sort_by(self, col):
        if self.scanning or self.running or not self.scan_results:
            return
        if self._sort_col == col:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_col = col
            self._sort_reverse = False

        key_funcs = {
            "file": lambda i: i.get("rel", "").lower(),
            "codec": lambda i: self._format_codec_label(i).lower(),
            "resolution": lambda i: ((i.get("width") or 0) * (i.get("height") or 0), i.get("width") or 0),
            "duration": lambda i: i.get("duration") if i.get("duration") is not None else -1.0,
            "size": lambda i: i.get("size", 0),
            "status": lambda i: i.get("last_status", ""),
        }
        key_fn = key_funcs.get(col)
        if key_fn is None:
            return
        self.scan_results.sort(key=key_fn, reverse=self._sort_reverse)
        self._reorder_tree_from_results()

        arrow = " ▼" if self._sort_reverse else " ▲"
        for c, (label, _) in self._base_headings.items():
            self.tree.heading(c, text=(label + arrow) if c == col else label)

    # ------------------------- 勾选控制 -------------------------
    def _build_ext_filter(self):
        """扫描完成后按实际扩展名生成批量勾选按钮（默认全部选中）。"""
        for w in self.filter_box.winfo_children():
            w.destroy()
        self.ext_vars = {}
        self.ext_buttons = {}
        exts = sorted({info["ext"] for info in self.scan_results if info.get("ext")})
        if not exts:
            self.filter_count_var.set("")
            self.select_all_btn.configure(text="全选")
            return
        for ext in exts:
            var = tk.BooleanVar(value=True)
            self.ext_vars[ext] = var
            btn = ttk.Checkbutton(
                self.filter_box, text=ext.lstrip(".").upper(), variable=var,
                command=lambda e=ext: self._on_format_toggle(e),
            )
            btn.pack(side="left", padx=(0, 8))
            self.ext_buttons[ext] = btn
        self._refresh_rows()

    def _on_format_toggle(self, ext):
        """按格式批量勾选/取消；最终仍以每行为准。"""
        if self.running or self.scanning:
            self._refresh_ext_counters()
            return
        var = self.ext_vars.get(ext)
        if var is None:
            return
        checked = bool(var.get())
        for info in self.scan_results:
            if info.get("ext") == ext:
                info["row_enabled"] = checked
                self._sync_single_row_display(info)
        self._refresh_ext_counters()

    def _sync_single_row_display(self, info):
        enabled = bool(info.get("row_enabled", True))
        info["enabled"] = enabled
        iid = info.get("iid")
        if iid and self.tree.exists(iid):
            vals = list(self.tree.item(iid, "values"))
            vals[0] = "☑" if enabled else "☐"
            if vals[6] in ("待转换", "已排除"):
                vals[6] = "待转换" if enabled else "已排除"
                info["last_status"] = vals[6]
            self.tree.item(iid, values=vals)

    def _refresh_ext_counters(self):
        counts = {}
        selected_counts = {}
        for info in self.scan_results:
            ext = info.get("ext")
            if not ext:
                continue
            counts[ext] = counts.get(ext, 0) + 1
            if info.get("row_enabled", True):
                selected_counts[ext] = selected_counts.get(ext, 0) + 1

        for ext, var in self.ext_vars.items():
            tot = counts.get(ext, 0)
            if not tot:
                continue
            sel = selected_counts.get(ext, 0)
            var.set(sel > 0)
            btn = self.ext_buttons.get(ext)
            if btn is not None:
                btn.configure(text=f"{ext.lstrip('.').upper()} ({sel}/{tot})")

        self._update_filter_count()

    def _refresh_rows(self):
        """全量同步列表行显示与顶部按钮计数。"""
        for info in self.scan_results:
            self._sync_single_row_display(info)
        self._refresh_ext_counters()

    def _update_filter_count(self):
        enabled = sum(1 for info in self.scan_results if info.get("row_enabled", True))
        total = len(self.scan_results)
        self.filter_count_var.set(f"已选 {enabled}/{total}")
        if hasattr(self, "select_all_btn"):
            self.select_all_btn.configure(text="全不选" if total and enabled == total else "全选")

    def _set_all_filter(self, value):
        if self.running or self.scanning:
            return
        for info in self.scan_results:
            info["row_enabled"] = bool(value)
        self._refresh_rows()

    def _set_all_rows(self, value):
        self._set_all_filter(value)

    def _toggle_select_all(self):
        if self.running or self.scanning:
            return
        total = len(self.scan_results)
        enabled = sum(1 for info in self.scan_results if info.get("row_enabled", True))
        self._set_all_filter(enabled != total)

    def _select_failed_only(self):
        """一键仅勾选上次失败的项，方便重跑。"""
        if self.running or self.scanning:
            return
        failed = 0
        for info in self.scan_results:
            is_fail = str(info.get("last_status", "")).startswith("✗")
            info["row_enabled"] = is_fail
            if is_fail:
                failed += 1
        self._refresh_rows()
        if failed:
            self._log(f"已仅勾选 {failed} 个失败文件，可重新点击「开始转换」。")

    def _toggle_row(self, iid):
        """O(1) 切换单个文件的勾选，并仅重绘这一行。"""
        info = self.row_by_iid.get(iid)
        if info is None:
            return False
        info["row_enabled"] = not info.get("row_enabled", True)
        self._sync_single_row_display(info)
        self._refresh_ext_counters()
        return True

    def _on_tree_click(self, event):
        """点击列表任意一行勾选/取消，同时同步焦点以便紧接按空格键操作。"""
        if self.running or self.scanning:
            return
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        self.tree.focus(iid)
        self.tree.selection_set(iid)
        if self._toggle_row(iid):
            return "break"

    def _on_tree_space(self, _event):
        """空格键切换当前焦点行的勾选。"""
        if self.running or self.scanning:
            return
        iid = self.tree.focus()
        if not iid:
            selected = self.tree.selection()
            iid = selected[0] if selected else None
        if iid and self._toggle_row(iid):
            return "break"

    # ------------------------- 转换 -------------------------
    def _start(self):
        if self.running or self.scanning:
            return
        if not self.scan_results:
            messagebox.showwarning("提示", "请先扫描文件。")
            return
        dst = os.path.expanduser(self.dst_var.get().strip())
        if not dst:
            messagebox.showwarning("提示", "请选择目标文件夹。")
            return

        container = self.container_var.get()
        ext = CONTAINERS[container]["ext"]

        # 在主线程读取全部 Tk 变量为普通值，后台线程绝不访问 Tk 对象
        keep_tree = bool(self.keep_tree_var.get())
        skip_existing = bool(self.skip_existing_var.get())
        fix_hev1 = bool(self.fix_hev1_var.get())
        self._persist_config()

        plan = compute_output_plan(self.scan_results, dst, container, keep_tree)
        jobs = plan["jobs"]
        skipped_filtered = plan["skipped_filtered"]
        same_as_source = plan["same_as_source"]
        collisions = plan["collisions"]

        for info in same_as_source:
            self._log(f"  [跳过] 源与目标相同：{info['rel']}")
            self._mark(info["iid"], "跳过")

        if skipped_filtered:
            self._log(f"  [筛选] 跳过未勾选的文件：{skipped_filtered} 个")

        if collisions:
            sample = "\n".join(
                f"  • {info['rel']}  →  {resolved}"
                for info, _orig, resolved in collisions[:5]
            )
            more = f"\n  … 另有 {len(collisions) - 5} 个" if len(collisions) > 5 else ""
            ok_proceed = messagebox.askyesno(
                "检测到同名输出冲突",
                f"当前未勾选「保留子目录层级」（或存在同名不同扩展文件），"
                f"共发现 {len(collisions)} 个输出文件重名。\n\n"
                f"为避免覆盖，工具将自动追加序号重命名：\n{sample}{more}\n\n"
                f"是否继续转换？（选「否」可返回勾选「保留子目录层级」）",
            )
            if not ok_proceed:
                return
            for info, orig_rel, resolved_rel in collisions:
                self._log(f"  [防重名] {info['rel']}：{orig_rel} → {resolved_rel}")

        if not jobs:
            messagebox.showinfo("提示", "没有需要转换的文件（请检查勾选或目标路径）。")
            return

        self.running = True
        self.cancel_flag.clear()
        self.scan_btn.configure(state="disabled")
        self.start_btn.configure(state="disabled")
        self.select_failed_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.progress["value"] = 0
        self.prog_label.configure(text="0%")
        self._log(f"开始转换 {len(jobs)} 个文件 → {container} ({ext})")

        t = threading.Thread(
            target=self._worker,
            args=(jobs, container, fix_hev1, skip_existing),
            daemon=True,
        )
        t.start()

    def _mark(self, iid, status):
        self.msg_queue.put(("tree", iid, status))

    def _terminate_current_proc(self):
        """立即终止正在执行的 ffmpeg 进程。"""
        with self._proc_lock:
            proc = self.current_proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception:
            pass

    def _run_ffmpeg_with_progress(self, cmd, idx, total, duration, iid):
        """
        使用 Popen 运行 ffmpeg 并实时读取 -progress pipe:1 更新单文件与总进度。
        返回 (returncode, stderr_text)。
        """
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW,
        )
        with self._proc_lock:
            self.current_proc = proc

        stderr_chunks = []

        def _drain_stderr():
            try:
                if proc.stderr is not None:
                    data = proc.stderr.read()
                    if data:
                        stderr_chunks.append(data)
            except Exception:
                pass

        err_thread = threading.Thread(target=_drain_stderr, daemon=True)
        err_thread.start()

        last_ui_ts = 0.0
        cur_time = 0.0
        cur_speed = ""

        try:
            if proc.stdout is not None:
                for raw in proc.stdout:
                    if self.cancel_flag.is_set():
                        self._terminate_current_proc()
                        break
                    line = raw.decode("utf-8", "replace")
                    parsed = parse_progress_line(line)
                    if not parsed:
                        continue
                    pk, pv = parsed
                    if pk == "time_sec":
                        cur_time = pv
                    elif pk == "speed":
                        cur_speed = pv
                    elif pk == "progress":
                        now = time.monotonic()
                        if pv == "end" or (now - last_ui_ts >= 0.15):
                            last_ui_ts = now
                            if duration and duration > 0:
                                file_frac = min(1.0, cur_time / duration)
                                overall_pct = ((idx - 1) + file_frac) / total * 100.0
                                self.msg_queue.put(("progress", overall_pct))
                                file_pct = int(file_frac * 100)
                                speed_txt = f" · {cur_speed}" if cur_speed else ""
                                self.msg_queue.put((
                                    "status",
                                    f"正在转换 {idx}/{total} · {file_pct}%{speed_txt}",
                                ))
                                self._mark(iid, f"转换中 {file_pct}%")
                            elif cur_speed:
                                self.msg_queue.put((
                                    "status",
                                    f"正在转换 {idx}/{total} ({cur_speed})",
                                ))
            proc.wait()
        finally:
            err_thread.join(timeout=2.0)
            with self._proc_lock:
                if self.current_proc is proc:
                    self.current_proc = None

        stderr_text = b"".join(stderr_chunks).decode("utf-8", "replace").strip()
        return proc.returncode, stderr_text

    def _worker(self, jobs, container, fix_hev1, skip_existing):
        """后台转换线程。禁止访问任何 tkinter 对象——状态一律用入参 + 队列传递。"""
        total = len(jobs)
        ok = skip = fail = 0
        cancelled = False
        try:
            for idx, (info, dst_path, out_rel) in enumerate(jobs, 1):
                if self.cancel_flag.is_set():
                    cancelled = True
                    self._log("用户取消，停止转换。")
                    break

                tmp_path = None
                try:
                    pct = (idx - 1) / total * 100.0
                    self.msg_queue.put(("progress", pct))
                    self.msg_queue.put(("status", f"正在处理 {idx}/{total}"))

                    # 跳过已存在 + HEVC hvc1 合规复检放到后台线程，避免阻塞 UI
                    if skip_existing and os.path.exists(dst_path):
                        self._mark(info["iid"], "校验中…")
                        action, detail = check_existing_output(
                            self.ffmpeg, dst_path, container, fix_hev1, info.get("is_hevc", False),
                        )
                        if self.cancel_flag.is_set():
                            cancelled = True
                            self._log("用户取消，停止转换。")
                            break
                        if action == "skip":
                            skip += 1
                            self._log(f"[{idx}/{total}] [跳过] 目标已存在：{out_rel}")
                            self._mark(info["iid"], "已存在")
                            continue
                        if action == "retry_hevc":
                            self._log(f"[{idx}/{total}] [重转] 已存在文件 HEVC 标签不合规({detail})：{out_rel}")

                    self._log(f"[{idx}/{total}] {info['rel']}")
                    self._mark(info["iid"], "转换中…")

                    try:
                        os.makedirs(os.path.dirname(dst_path), exist_ok=True)
                    except Exception as e:
                        self._log(f"  [失败] 无法创建输出目录：{e}")
                        self._mark(info["iid"], "✗ 失败")
                        log_crash("makedirs 失败 %s: %s" % (dst_path, traceback.format_exc()))
                        fail += 1
                        continue

                    # 临时文件保留目标容器扩展名，确保 ffmpeg 与文件系统兼容
                    base, ext = os.path.splitext(dst_path)
                    tmp_path = base + ".remux" + ext
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass

                    cmd = build_remux_cmd(
                        self.ffmpeg,
                        info["path"],
                        tmp_path,
                        container,
                        fix_hev1,
                        is_hevc=info.get("is_hevc", False),
                        video_streams=info.get("video_streams", 1),
                        primary_video_idx=info.get("primary_video_idx", 0),
                        progress_pipe=True,
                    )
                    try:
                        rc, stderr = self._run_ffmpeg_with_progress(
                            cmd, idx, total, info.get("duration"), info["iid"]
                        )
                    except Exception as e:
                        rc = -1
                        stderr = str(e)

                    if self.cancel_flag.is_set():
                        cancelled = True
                        self._mark(info["iid"], "已取消")
                        self._log("已取消，清理临时文件。")
                        break

                    # 验证：临时文件存在且非空且能被识别
                    valid = False
                    if rc == 0 and os.path.exists(tmp_path) and os.path.getsize(tmp_path) > 0:
                        v = probe_streams(self.ffmpeg, tmp_path)
                        if v and (v["video_streams"] > 0 or v["audio_streams"] > 0):
                            if (
                                fix_hev1
                                and container in ("MOV", "MP4")
                                and info.get("is_hevc", False)
                                and info.get("video_streams", 1) > 0
                            ):
                                if v.get("is_hevc") and v.get("video_tag") == "hvc1":
                                    valid = True
                                else:
                                    self._log(f"  [警告] hvc1 标签校验未通过（实际 {v.get('video_tag')}）")
                            else:
                                valid = True

                    if valid:
                        try:
                            safe_replace_file(tmp_path, dst_path)
                            self._log(f"  [成功] → {out_rel}  ({human_size(os.path.getsize(dst_path))})")
                            self._mark(info["iid"], "✓ 成功")
                            ok += 1
                        except Exception as e2:
                            log_crash("落盘失败 %s: %s" % (dst_path, traceback.format_exc()))
                            self._log(f"  [失败] 写入目标失败：{e2}")
                            self._mark(info["iid"], "✗ 失败")
                            fail += 1
                    else:
                        self._log(f"  [失败] {info['rel']}  {stderr[:300]}")
                        self._mark(info["iid"], "✗ 失败")
                        fail += 1

                except Exception:
                    log_crash("单文件处理异常 %s:\n%s" % (info.get("rel"), traceback.format_exc()))
                    self._log(f"  [失败] {info['rel']}  处理异常（详见崩溃日志）")
                    self._mark(info["iid"], "✗ 失败")
                    fail += 1
                finally:
                    if tmp_path and os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
        except Exception:
            log_crash("_worker 顶层异常:\n" + traceback.format_exc())
        finally:
            if not cancelled:
                self.msg_queue.put(("progress", 100))
                self.msg_queue.put(("status", "完成"))
            else:
                self.msg_queue.put(("status", "已取消"))
            tag = "已取消" if cancelled else "完成"
            self._log(f"===== {tag}：成功 {ok}，跳过 {skip}，失败 {fail} =====")
            self.running = False
            self.msg_queue.put(("worker_done", fail))

    def _on_worker_done(self, fail_count):
        self.scan_btn.configure(state="normal")
        self.start_btn.configure(state="normal")
        self.cancel_btn.configure(state="disabled")
        self.select_failed_btn.configure(state=("normal" if fail_count > 0 else "disabled"))

    def _cancel(self):
        if self.running:
            self.cancel_flag.set()
            self.cancel_btn.configure(state="disabled")
            self._log("正在取消并终止当前 ffmpeg 进程…")
            threading.Thread(target=self._terminate_current_proc, daemon=True).start()
        elif self.scanning:
            self.scan_cancel.set()
            self.cancel_btn.configure(state="disabled")
            self._log("正在取消扫描…")

    def _on_close(self):
        if self.running:
            if not messagebox.askyesno("确认退出", "当前有视频正在转换，确定立即中断并退出吗？"):
                return
            self.cancel_flag.set()
            self._terminate_current_proc()
        elif self.scanning:
            self.scan_cancel.set()
        self._persist_config()
        self.root.destroy()


def main():
    install_crash_hooks()
    if sys.platform == "darwin" and getattr(tk, "TkVersion", 0) < 8.6:
        msg = (
            f"当前 Python 使用的 Tk 版本过旧（Tk {getattr(tk, 'TkVersion', '?')}），"
            "在 macOS 上调用 tk.Tk() 会直接触发系统断言闪退。\n"
            "请使用「启动工具.command」或改用带 Tk >= 8.6 的 Python（如 python.org / Homebrew Python）。"
        )
        print(msg, file=sys.stderr)
        log_crash(msg)
        sys.exit(1)

    ffmpeg, bundled = find_ffmpeg()
    root = tk.Tk()
    root.withdraw()

    if ffmpeg is None:
        messagebox.showerror(
            "缺少 ffmpeg",
            "未找到可用的 ffmpeg。\n\n"
            "本工具可优先使用随附的 bin/ffmpeg，但当前环境未能找到或执行它。常见原因：\n"
            "  1) 随附的 ffmpeg 架构与本机不匹配（如 x86_64 版运行在未装 Rosetta 2 的 Apple Silicon）；\n"
            "  2) 文件未放置、损坏或被系统安全策略拦截。\n\n"
            "解决办法：\n"
            "  · 将对应架构的 ffmpeg 放到本工具目录的 bin/ 文件夹下；\n"
            "  · 或在本机安装 ffmpeg（如 brew install ffmpeg）。",
        )
        root.destroy()
        sys.exit(1)

    root.deiconify()
    app = RemuxApp(root, ffmpeg, ffmpeg_bundled=bundled)
    root.protocol("WM_DELETE_WINDOW", app._on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
