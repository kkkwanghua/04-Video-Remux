#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
统一 macOS .app 构建脚本 (支持 x86_64 / arm64)
=================================================
构建完全自包含、离线运行的「视频重封装工具.app」或「视频重封装工具-arm64.app」：
  - 内嵌精简 Python 3 运行时（自动探测 Python 与 Tcl/Tk 版本）
  - 内嵌目标架构 ffmpeg 并校验 Mach-O 架构
  - 将 remux_gui / remux_core / drop_target 及 stdlib 编译为 .pyc（可选保留源码）
  - 支持原生 Mach-O C 启动器（确保 macOS 隐私权限与活动监视器正确归属到 .app）或 bash 启动器
  - 自动生成图标、写入 Info.plist，并执行 ad-hoc 签名与清理隔离属性

用法示例：
  python3 build.py --arch arm64 --python /path/to/python-arm64 --ffmpeg /path/to/ffmpeg-arm64
  python3 build.py --arch x86_64 --python /path/to/python-x86_64 --ffmpeg ../bin/ffmpeg
"""

import argparse
import compileall
import glob
import os
import py_compile
import re
import shutil
import stat
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(HERE)

if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from remux_core import APP_VERSION, detect_macho_arches

APP_NAME = "视频重封装工具"
APP_MODULES = ("remux_gui.py", "remux_core.py", "drop_target.py")

PRUNE_NAMES = {
    "site-packages", "ensurepip", "idlelib", "test", "turtledemo",
    "pydoc_data", "lib2to3", "__pycache__",
}

C_LAUNCHER_TEMPLATE = r'''
#include <limits.h>
#include <libgen.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
    char raw_path[PATH_MAX];
    uint32_t size = sizeof(raw_path);
    if (_NSGetExecutablePath(raw_path, &size) != 0) {
        fprintf(stderr, "Failed to resolve executable path\n");
        return 1;
    }
    char resolved[PATH_MAX];
    if (!realpath(raw_path, resolved)) {
        strncpy(resolved, raw_path, sizeof(resolved) - 1);
        resolved[sizeof(resolved) - 1] = '\0';
    }
    char *macos_dir = dirname(resolved);
    char contents_dir[PATH_MAX];
    snprintf(contents_dir, sizeof(contents_dir), "%s/..", macos_dir);
    char contents_real[PATH_MAX];
    if (!realpath(contents_dir, contents_real)) {
        strncpy(contents_real, contents_dir, sizeof(contents_real) - 1);
        contents_real[sizeof(contents_real) - 1] = '\0';
    }

    char resources[PATH_MAX], pyhome[PATH_MAX], tcl_lib[PATH_MAX], tk_lib[PATH_MAX];
    char pypath[PATH_MAX], pybin[PATH_MAX], entry[PATH_MAX];
    snprintf(resources, sizeof(resources), "%s/Resources", contents_real);
    snprintf(pyhome, sizeof(pyhome), "%s/runtime", resources);
    snprintf(tcl_lib, sizeof(tcl_lib), "%s/runtime/lib/__TCL_DIR__", resources);
    snprintf(tk_lib, sizeof(tk_lib), "%s/runtime/lib/__TK_DIR__", resources);
    snprintf(pypath, sizeof(pypath), "%s/app", resources);
    snprintf(pybin, sizeof(pybin), "%s/runtime/bin/__PY_BIN__", resources);
    snprintf(entry, sizeof(entry), "%s/app/__ENTRY__", resources);

    setenv("PYTHONHOME", pyhome, 1);
    setenv("REMUX_RESOURCE_DIR", resources, 1);
    setenv("TCL_LIBRARY", tcl_lib, 1);
    setenv("TK_LIBRARY", tk_lib, 1);
    setenv("PYTHONPATH", pypath, 1);

    char **new_argv = (char **)calloc((size_t)(argc + 2), sizeof(char *));
    if (!new_argv) return 1;
    new_argv[0] = pybin;
    new_argv[1] = entry;
    for (int i = 1; i < argc; i++) {
        new_argv[i + 1] = argv[i];
    }
    new_argv[argc + 1] = NULL;
    execv(pybin, new_argv);
    perror("execv python failed");
    return 127;
}
'''


def run(cmd, check=True):
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if check and r.returncode != 0:
        print("CMD FAIL:", " ".join(str(c) for c in cmd))
        if r.stdout:
            print(r.stdout[-800:])
        if r.stderr:
            print(r.stderr[-800:])
        raise SystemExit(1)
    return r


def find_python_root(extracted):
    """自动识别 Python 根目录及 python3.x 可执行文件。"""
    candidates = [
        extracted,
        os.path.join(extracted, "python"),
        os.path.join(extracted, "cpython"),
    ]
    for c in candidates:
        bin_dir = os.path.join(c, "bin")
        if not os.path.isdir(bin_dir):
            continue
        bins = sorted(
            p for p in glob.glob(os.path.join(bin_dir, "python3.*"))
            if re.fullmatch(r"python3\.\d+", os.path.basename(p)) and os.path.isfile(p)
        )
        if bins:
            pybin = bins[-1]
            pyver = os.path.basename(pybin).replace("python", "")
            return c, pybin, pyver
    raise SystemExit(f"未找到 python3.x 可执行文件于 {candidates}")


def detect_tk_dirs(pyroot):
    """自动探测 tcl/tk 资源目录名与 dylib 名。"""
    libdir = os.path.join(pyroot, "lib")
    all_tcl = sorted({
        os.path.basename(p) for p in glob.glob(os.path.join(libdir, "tcl[0-9]*"))
        if os.path.isdir(p)
    })
    tcl_dirs = [d for d in all_tcl if os.path.isfile(os.path.join(libdir, d, "init.tcl"))] or all_tcl
    tk_dirs = sorted({
        os.path.basename(p) for p in glob.glob(os.path.join(libdir, "tk[0-9]*"))
        if os.path.isdir(p) and os.path.isfile(os.path.join(p, "tk.tcl"))
    })
    dylibs = [os.path.basename(p) for p in glob.glob(os.path.join(libdir, "*.dylib"))]
    tk_dylibs = [d for d in dylibs if d.startswith("libtcl") or d.startswith("libtk")]
    return tcl_dirs, tk_dirs, tk_dylibs


def check_arch(path, expected_arch, label):
    arches = detect_macho_arches(path)
    print(f"  校验架构 {label:14s}: {','.join(arches) or 'not-macho'}  ({path})")
    if expected_arch not in arches:
        raise SystemExit(f"{label} 架构不匹配：期望 {expected_arch}，实际 {arches}")


def write_shell_launcher(macos_dir, pybin_name, entry_name, tcl_dir, tk_dir, arch):
    content = f'''#!/bin/bash
# {APP_NAME} v{APP_VERSION} ({arch}) — 自包含启动器（离线）
RESOURCES="$(cd "$(dirname "$0")/../Resources" && pwd)"
export PYTHONHOME="$RESOURCES/runtime"
export REMUX_RESOURCE_DIR="$RESOURCES"
export TCL_LIBRARY="$RESOURCES/runtime/lib/{tcl_dir}"
export TK_LIBRARY="$RESOURCES/runtime/lib/{tk_dir}"
export PYTHONPATH="$RESOURCES/app"
exec "$RESOURCES/runtime/bin/{pybin_name}" "$RESOURCES/app/{entry_name}" "$@"
'''
    launcher = os.path.join(macos_dir, "launcher")
    with open(launcher, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(launcher, os.stat(launcher).st_mode | stat.S_IEXEC)
    return "shell"


def write_c_launcher(macos_dir, pybin_name, entry_name, tcl_dir, tk_dir, arch):
    clang = shutil.which("clang")
    if not clang:
        return None
    src = (
        C_LAUNCHER_TEMPLATE
        .replace("__TCL_DIR__", tcl_dir)
        .replace("__TK_DIR__", tk_dir)
        .replace("__PY_BIN__", pybin_name)
        .replace("__ENTRY__", entry_name)
    )
    min_sys = "11.0" if arch == "arm64" else "10.15"
    launcher = os.path.join(macos_dir, "launcher")
    with tempfile.TemporaryDirectory(prefix="remux_launcher_") as td:
        cfile = os.path.join(td, "launcher.c")
        with open(cfile, "w", encoding="utf-8") as f:
            f.write(src)
        r = subprocess.run(
            [clang, "-O2", "-arch", arch, f"-mmacosx-version-min={min_sys}", cfile, "-o", launcher],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        if r.returncode != 0:
            print(f"  [提示] C 启动器编译失败，将回退为 bash 启动器：{r.stderr.strip()[:200]}")
            return None
    os.chmod(launcher, os.stat(launcher).st_mode | stat.S_IEXEC)
    return "c"


def write_info_plist(contents_dir, arch):
    is_arm = arch == "arm64"
    display_name = f"{APP_NAME} (arm64)" if is_arm else APP_NAME
    bundle_id = "local.remux.tool.arm64" if is_arm else "local.remux.tool"
    min_sys = "11.0" if is_arm else "10.15"
    plist = f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>{display_name}</string>
    <key>CFBundleDisplayName</key>
    <string>{display_name}</string>
    <key>CFBundleExecutable</key>
    <string>launcher</string>
    <key>CFBundleIconFile</key>
    <string>appicon.icns</string>
    <key>CFBundleIdentifier</key>
    <string>{bundle_id}</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>{APP_VERSION}</string>
    <key>CFBundleVersion</key>
    <string>{APP_VERSION}</string>
    <key>LSMinimumSystemVersion</key>
    <string>{min_sys}</string>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>LSUIElement</key>
    <false/>
</dict>
</plist>
'''
    with open(os.path.join(contents_dir, "Info.plist"), "w", encoding="utf-8") as f:
        f.write(plist)


def pycify_stdlib(stdlib_dir):
    """把指定 stdlib 目录的 .py 编译为 legacy .pyc 并删除 .py。"""
    ok = compileall.compile_dir(stdlib_dir, quiet=1, force=True, legacy=True)
    if not ok:
        raise SystemExit(f"stdlib 编译失败: {stdlib_dir}")
    cnt = 0
    for dp, _, fn in os.walk(stdlib_dir):
        for f in fn:
            if f.endswith(".py"):
                os.remove(os.path.join(dp, f))
                cnt += 1
    print(f"  stdlib pyc 化完成：已移除 {cnt} 个 .py 文件")


def build_app(args):
    pyroot_arg = args.python or os.environ.get("REMUX_PYROOT")
    if not pyroot_arg:
        raise SystemExit("请通过 --python 或环境变量 REMUX_PYROOT 指定目标架构 Python 根目录。")

    ffmpeg_src = args.ffmpeg or os.environ.get("REMUX_FFMPEG") or os.path.join(PROJECT_ROOT, "bin", "ffmpeg")
    if not os.path.isfile(ffmpeg_src):
        raise SystemExit(f"未找到 ffmpeg：{ffmpeg_src}（可通过 --ffmpeg 或 REMUX_FFMPEG 指定）")

    pyroot, pybin, pyver = find_python_root(pyroot_arg)
    pybin_name = os.path.basename(pybin)

    # 自动推断目标架构
    detected_arches = detect_macho_arches(pybin)
    arch = args.arch or (detected_arches[0] if detected_arches else "")
    if arch not in ("x86_64", "arm64"):
        raise SystemExit(f"无法确定目标架构（检测到 {detected_arches}），请显式指定 --arch x86_64|arm64")

    default_app_name = f"{APP_NAME}-v{APP_VERSION}-arm64.app" if arch == "arm64" else f"{APP_NAME}-v{APP_VERSION}.app"
    app_path = os.path.abspath(args.output or os.path.join(PROJECT_ROOT, "dist", default_app_name))
    os.makedirs(os.path.dirname(app_path), exist_ok=True)
    contents = os.path.join(app_path, "Contents")
    macos = os.path.join(contents, "MacOS")
    resources = os.path.join(contents, "Resources")
    runtime = os.path.join(resources, "runtime")
    app_code = os.path.join(resources, "app")
    app_bin = os.path.join(resources, "bin")

    print(f"构建 {os.path.basename(app_path)}  v{APP_VERSION} ({arch}, Python {pyver})...")
    host_pyver = f"{sys.version_info.major}.{sys.version_info.minor}"
    if not args.no_pyc and host_pyver != pyver:
        raise SystemExit(
            f"编译 .pyc 要求运行 build.py 的 Python 主次版本 ({host_pyver}) 与目标运行时 ({pyver}) 一致，"
            f"否则打包后的 .app 会报 bad magic number。\n"
            f"请使用 Python {pyver} 执行 build.py（如 {pybin} build.py ...），或传入 --no-pyc。"
        )
    check_arch(pybin, arch, pybin_name)
    check_arch(ffmpeg_src, arch, "ffmpeg")

    libpython = os.path.join(pyroot, "lib", f"libpython{pyver}.dylib")
    if not os.path.exists(libpython):
        raise SystemExit(f"缺少 {libpython}")
    check_arch(libpython, arch, f"libpython{pyver}")

    tcl_dirs, tk_dirs, tk_dylibs = detect_tk_dirs(pyroot)
    if not tcl_dirs or not tk_dirs:
        raise SystemExit(f"未在 {pyroot}/lib 下探测到 Tcl/Tk 目录")
    tcl_dir, tk_dir = tcl_dirs[0], tk_dirs[0]
    print(f"  Tcl/Tk 目录: {tcl_dir}, {tk_dir} | dylib: {tk_dylibs}")

    # 清空并初始化目录
    if os.path.exists(app_path):
        shutil.rmtree(app_path)
    for d in (macos, resources, runtime, app_code, app_bin,
              os.path.join(runtime, "bin"), os.path.join(runtime, "lib")):
        os.makedirs(d, exist_ok=True)

    # 1. 打包应用模块（remux_gui / remux_core / drop_target）
    print("  [1/6] 打包应用代码 ...")
    for mod_name in APP_MODULES:
        src_mod = os.path.join(PROJECT_ROOT, mod_name)
        if not os.path.isfile(src_mod):
            raise SystemExit(f"缺少核心源码文件：{src_mod}")
        if args.no_pyc:
            shutil.copy2(src_mod, os.path.join(app_code, mod_name))
        else:
            pyc_name = os.path.splitext(mod_name)[0] + ".pyc"
            py_compile.compile(src_mod, cfile=os.path.join(app_code, pyc_name), doraise=True)
    entry_name = "remux_gui.py" if args.no_pyc else "remux_gui.pyc"

    # 2. 复制 Python 与核心 dylib
    print("  [2/6] 复制 Python 运行时与 dylib ...")
    shutil.copy2(pybin, os.path.join(runtime, "bin", pybin_name))
    os.chmod(os.path.join(runtime, "bin", pybin_name), 0o755)
    shutil.copy2(libpython, os.path.join(runtime, "lib", os.path.basename(libpython)))
    for dylib in tk_dylibs:
        shutil.copy2(os.path.join(pyroot, "lib", dylib), os.path.join(runtime, "lib", dylib))

    # 3. rsync 复制精简 stdlib
    print("  [3/6] 复制精简 stdlib ...")
    stdlib_src = os.path.join(pyroot, "lib", f"python{pyver}")
    stdlib_dst = os.path.join(runtime, "lib", f"python{pyver}")
    rsync_cmd = ["rsync", "-a"]
    for n in sorted(PRUNE_NAMES):
        rsync_cmd += ["--exclude", n]
    rsync_cmd += ["--exclude", f"config-{pyver}-darwin", "--exclude", "*.pyc",
                  stdlib_src + "/", stdlib_dst + "/"]
    run(rsync_cmd)

    # 4. 复制 Tcl/Tk 资源目录
    print("  [4/6] 复制 Tcl/Tk 资源 ...")
    all_tk_dirs = set(tcl_dirs) | set(tk_dirs)
    for pattern in ("tcl[0-9]*", "itcl*", "thread*"):
        for p in glob.glob(os.path.join(pyroot, "lib", pattern)):
            if os.path.isdir(p):
                all_tk_dirs.add(os.path.basename(p))
    for d in sorted(all_tk_dirs):
        src_d = os.path.join(pyroot, "lib", d)
        if os.path.isdir(src_d):
            run(["rsync", "-a", src_d + "/", os.path.join(runtime, "lib", d) + "/"])

    # 5. 复制 ffmpeg、生成/复制图标、写启动器与 Info.plist
    print("  [5/6] 写入 ffmpeg / 图标 / 启动器 / Info.plist ...")
    dst_ffmpeg = os.path.join(app_bin, "ffmpeg")
    shutil.copy2(ffmpeg_src, dst_ffmpeg)
    os.chmod(dst_ffmpeg, 0o755)

    dst_icns = os.path.join(resources, "appicon.icns")
    if args.icns and os.path.isfile(args.icns):
        shutil.copy2(args.icns, dst_icns)
    else:
        import icon_gen
        print("  自动生成 appicon.icns ...")
        icon_gen.generate_icns(dst_icns)

    launcher_mode = None
    if args.launcher in ("auto", "c"):
        launcher_mode = write_c_launcher(macos, pybin_name, entry_name, tcl_dir, tk_dir, arch)
        if args.launcher == "c" and launcher_mode != "c":
            raise SystemExit("指定了 --launcher c，但未能成功编译 C 启动器。")
    if launcher_mode is None:
        launcher_mode = write_shell_launcher(macos, pybin_name, entry_name, tcl_dir, tk_dir, arch)
    print(f"  启动器类型: {launcher_mode}")

    write_info_plist(contents, arch)

    readme = f"""{APP_NAME}  v{APP_VERSION}  ({arch})

完全自包含的 macOS 应用，无需安装 Python 或 ffmpeg，无需联网。

使用方法：
  双击打开 → 选择或拖入源文件夹 / 目标文件夹 → 选目标格式 → 扫描 → 开始转换。

主要特性：
  - 批量无损重封装到 MOV / MP4 / MKV（-c copy，不重新编码）
  - 并发扫描视频信息，自动排除目标目录 / 隐藏文件 / 临时文件
  - 单文件实时进度条与速度显示，随时可立即取消并终止 ffmpeg
  - MXF→MOV 多 mono 音轨全部启用；HEVC 统一修正 hvc1 标签
  - 临时文件校验 + 安全替换，单文件失败不影响整批

架构：{arch}（Python {pyver} + ffmpeg）
版本：v{APP_VERSION}
"""
    with open(os.path.join(resources, "使用说明.txt"), "w", encoding="utf-8") as f:
        f.write(readme)

    # 6. stdlib pyc 化 + 签名
    print("  [6/6] 收尾处理（pyc / 签名）...")
    if not args.no_pyc:
        pycify_stdlib(stdlib_dst)

    if not args.no_sign and sys.platform == "darwin":
        run(["xattr", "-cr", app_path], check=False)
        run(["codesign", "--force", "--deep", "--sign", "-", app_path])
        print("  已执行 ad-hoc 签名并清除扩展属性")

    size = run(["du", "-sh", app_path]).stdout.strip()
    print(f"BUILD_OK  v{APP_VERSION}  ({arch})  {size}")


def main():
    parser = argparse.ArgumentParser(description=f"构建 {APP_NAME} macOS .app")
    parser.add_argument("--arch", choices=("x86_64", "arm64"), help="目标架构（默认自动探测）")
    parser.add_argument("--python", help="目标架构 Python 根目录（或通过 REMUX_PYROOT 指定）")
    parser.add_argument("--ffmpeg", help="目标架构 ffmpeg 路径（默认 bin/ffmpeg）")
    parser.add_argument("--icns", help="自定义 .icns 图标路径（省略则自动生成）")
    parser.add_argument("--output", help="输出 .app 路径")
    parser.add_argument("--launcher", choices=("auto", "c", "shell"), default="auto",
                        help="启动器类型：auto 优先编译原生 Mach-O C 启动器，失败回退 shell")
    parser.add_argument("--no-pyc", action="store_true", help="保留 .py 源码，不执行 pyc 化")
    parser.add_argument("--no-sign", action="store_true", help="跳过 ad-hoc codesign 签名")
    args = parser.parse_args()
    build_app(args)


if __name__ == "__main__":
    main()
