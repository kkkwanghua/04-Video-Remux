#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
macOS 原生文件/文件夹拖放支持（纯标准库，ctypes + Objective-C 运行时）。
不依赖 tkinterdnd2 / pyobjc，可直接打包进自包含 app。

v3（v1.3.0 稳定性与交互增强）：
  - 修正协议查询函数名（objc_getProtocol）并声明 64 位 restype/argtypes，消除指针截断隐患。
  - 修正 NSDraggingDestination 协议方法名与 ABI 签名：
    draggingUpdated: (Q@:@)、prepareForDragOperation: (c@:@ BOOL)。
  - 同时兼容 public.file-url (NSPasteboardTypeFileURL) 与 NSFilenamesPboardType，
    拖入非文件对象时不显示错误 "+" 光标。
  - 转发 mouseDown/mouseUp/mouseDragged/rightMouseDown/scrollWheel 给 superview
    (TKContentView)，不再拦截输入框光标定位、双击全选、拖选与右键操作。
  - 监听窗口/控件 <Configure> 事件同步 NSView frame，解决窗口缩放后拖放热区错位。
  - 日志统一写入 ~/Library/Logs/VideoRemuxer/remux_drop.log 并支持轮转。
"""
import ctypes
import datetime
import os
import sys
import tempfile

try:
    from remux_core import get_drop_log_path, rotate_log_if_needed
except Exception:
    def get_drop_log_path():
        return os.path.join(tempfile.gettempdir(), "remux_drop.log")

    def rotate_log_if_needed(path, max_bytes=5 * 1024 * 1024):
        pass

P = ctypes.c_void_p
IDX = ctypes.c_size_t          # NSUInteger / NSDragOperation (64-bit)
BOOL = ctypes.c_int8           # macOS 64-bit BOOL 实为 signed char（1 字节）


class NSRect(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_double),
        ("y", ctypes.c_double),
        ("w", ctypes.c_double),
        ("h", ctypes.c_double),
    ]


def _dlog(msg):
    try:
        log_path = get_drop_log_path()
        rotate_log_if_needed(log_path)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (
                datetime.datetime.now().isoformat(timespec="milliseconds"), msg))
    except Exception:
        pass


_is_mac = sys.platform == "darwin"
_objc = None
_MSGSEND_ADDR = None
_msg_cache = {}                # (restype, argtypes) -> 独立 CFUNCTYPE 函数指针
_filename_type_obj = None      # alloc/init 持有，永不释放（进程级）
_file_url_type_obj = None      # public.file-url，alloc/init 持有

_callbacks = {}     # token -> {"drop": fn, "click": fn}
_views = {}         # token -> view id（防止 GC）
_view_meta = {}     # view id(int) -> token
_keep_alive = []    # IMP 函数指针 + 持有的 OC 对象，防止 GC
_class_ready = False
_drop_class = None


def _load():
    global _objc, _MSGSEND_ADDR
    if _objc is not None:
        return _objc
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation",
                mode=ctypes.RTLD_GLOBAL)
    ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit",
                mode=ctypes.RTLD_GLOBAL)
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = P
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = P
    objc.objc_allocateClassPair.argtypes = [P, ctypes.c_char_p, IDX]
    objc.objc_allocateClassPair.restype = P
    objc.objc_registerClassPair.argtypes = [P]
    objc.objc_registerClassPair.restype = None
    objc.class_addMethod.argtypes = [P, P, P, ctypes.c_char_p]
    objc.class_addMethod.restype = ctypes.c_int
    objc.class_addProtocol.argtypes = [P, P]
    objc.class_addProtocol.restype = ctypes.c_int
    # 关键：Objective-C 运行时函数名为 objc_getProtocol，且必须声明 64 位返回指针
    objc.objc_getProtocol.argtypes = [ctypes.c_char_p]
    objc.objc_getProtocol.restype = P
    # 取 objc_msgSend 的原始地址；后续按签名构造独立函数指针，不碰这个全局对象
    objc.objc_msgSend.restype = P
    objc.objc_msgSend.argtypes = [P, P]
    _MSGSEND_ADDR = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
    _objc = objc
    return objc


def _msg(restype, *argtypes):
    """按 (返回类型, 参数类型...) 返回【独立】的 objc_msgSend 函数指针。"""
    key = (restype, argtypes)
    fn = _msg_cache.get(key)
    if fn is None:
        proto = ctypes.CFUNCTYPE(restype, P, P, *argtypes)
        fn = proto(_MSGSEND_ADDR)
        _msg_cache[key] = fn
    return fn


def _cls(name):
    return _load().objc_getClass(name.encode())


def _seln(name):
    return _load().sel_registerName(name.encode())


def _send(obj, sel, *args):
    """通用发送：所有参数按指针处理，返回指针。"""
    return _msg(P, *([P] * len(args)))(obj, sel, *args)


def _send_count(obj, sel):
    """无参消息，返回 NSUInteger。"""
    return _msg(IDX)(obj, sel)


def _send_bool_p(obj, sel, arg):
    """单对象参数，返回 BOOL。"""
    return _msg(BOOL, P)(obj, sel, arg)


def _send_cstr(obj, sel):
    """无参消息，返回 const char*。"""
    return _msg(ctypes.c_char_p)(obj, sel)


def _alloc_nsstring(utf8_bytes):
    ns = _msg(P)(_cls("NSString"), _seln("alloc"))
    ns = _msg(P, ctypes.c_char_p)(ns, _seln("initWithUTF8String:"), utf8_bytes)
    _keep_alive.append(ns)
    return ns


def _filename_type():
    global _filename_type_obj
    if _filename_type_obj is None:
        _filename_type_obj = _alloc_nsstring(b"NSFilenamesPboardType")
    return _filename_type_obj


def _file_url_type():
    global _file_url_type_obj
    if _file_url_type_obj is None:
        _file_url_type_obj = _alloc_nsstring(b"public.file-url")
    return _file_url_type_obj


def _cb_for(view_ptr):
    token = _view_meta.get(int(view_ptr))
    return _callbacks.get(token) if token else None


def _has_file_payload(sender):
    """判断拖拽剪贴板是否包含文件/文件夹。"""
    try:
        pboard = _send(sender, _seln("draggingPasteboard"))
        if not pboard:
            return False
        types = _send(pboard, _seln("types"))
        if not types:
            return False
        contains = _seln("containsObject:")
        if _send_bool_p(types, contains, _filename_type()):
            return True
        if _send_bool_p(types, contains, _file_url_type()):
            return True
    except Exception:
        pass
    return False


def _extract_dropped_path(sender):
    """优先从 NSFilenamesPboardType 提取路径，回退到 public.file-url (NSURL)。"""
    pboard = _send(sender, _seln("draggingPasteboard"))
    if not pboard:
        return None

    # 1. NSFilenamesPboardType -> NSArray<NSString*>
    arr = _msg(P, P)(pboard, _seln("propertyListForType:"), _filename_type())
    if arr:
        cnt = _send_count(arr, _seln("count"))
        if cnt >= 1:
            ns_path = _msg(P, IDX)(arr, _seln("objectAtIndex:"), 0)
            if ns_path:
                cpath = _send_cstr(ns_path, _seln("UTF8String"))
                if cpath:
                    return cpath.decode("utf-8", "replace")

    # 2. public.file-url -> NSURL -> path
    url_str = _msg(P, P)(pboard, _seln("stringForType:"), _file_url_type())
    if url_str:
        nsurl = _msg(P, P)(_cls("NSURL"), _seln("URLWithString:"), url_str)
        if nsurl:
            ns_path = _send(nsurl, _seln("path"))
            if ns_path:
                cpath = _send_cstr(ns_path, _seln("UTF8String"))
                if cpath:
                    return cpath.decode("utf-8", "replace")
    return None


# ---------- IMP 回调 ----------
IMP_DRAG = ctypes.CFUNCTYPE(IDX, P, P, P)     # draggingEntered/Updated -> NSDragOperation
IMP_BOOL = ctypes.CFUNCTYPE(BOOL, P, P, P)    # prepare/performDragOperation -> BOOL(1字节)
IMP_VOID = ctypes.CFUNCTYPE(None, P, P, P)    # mouse/scroll events -> void


def _imp_entered(self_, cmd, sender):
    return 1 if _has_file_payload(sender) else 0  # NSDragOperationCopy / None


def _imp_updated(self_, cmd, sender):
    return 1 if _has_file_payload(sender) else 0


def _imp_prepare(self_, cmd, sender):
    return 1 if _has_file_payload(sender) else 0


def _imp_perform(self_, cmd, sender):
    try:
        _dlog("performDragOperation 回调进入")
        cbs = _cb_for(self_)
        if not cbs or not cbs.get("drop"):
            _dlog("无 drop 回调，返回 NO")
            return 0
        path = _extract_dropped_path(sender)
        if not path:
            _dlog("未能从剪贴板提取文件路径")
            return 0
        _dlog("拖入路径: %s" % path)
        cbs["drop"](path)
        _dlog("drop 回调完成")
        return 1
    except Exception as e:
        _dlog("perform 异常: %r" % (e,))
        return 0


def _make_event_forwarder(sel_name, notify_click=False):
    """将鼠标/滚轮事件转发给 superview (TKContentView)，避免遮挡输入框交互。"""
    def _imp(self_, cmd, event):
        try:
            superview = _send(self_, _seln("superview"))
            if superview:
                _msg(None, P)(superview, _seln(sel_name), event)
            if notify_click:
                cbs = _cb_for(self_)
                if cbs and cbs.get("click"):
                    cbs["click"]()
        except Exception:
            pass
    return _imp


def _build_class():
    global _class_ready, _drop_class
    if _class_ready:
        return _drop_class
    objc = _load()
    name = b"RemuxDropView3"
    newcls = objc.objc_allocateClassPair(_cls("NSView"), name, 0)
    if not newcls:
        _drop_class = objc.objc_getClass(name)
        _class_ready = True
        return _drop_class

    # NSDragOperation 返回：编码 Q@:@（NSUInteger=64位 unsigned long long）
    for sel_name, fn in [
        ("draggingEntered:", _imp_entered),
        ("draggingUpdated:", _imp_updated),
    ]:
        imp = IMP_DRAG(fn)
        objc.class_addMethod(newcls, _seln(sel_name), ctypes.cast(imp, P), b"Q@:@")
        _keep_alive.append(imp)

    # prepareForDragOperation: 与 performDragOperation: 均返回 BOOL(1字节)，编码 c@:@
    for sel_name, fn in [
        ("prepareForDragOperation:", _imp_prepare),
        ("performDragOperation:", _imp_perform),
    ]:
        imp = IMP_BOOL(fn)
        objc.class_addMethod(newcls, _seln(sel_name), ctypes.cast(imp, P), b"c@:@")
        _keep_alive.append(imp)

    # 透传鼠标和滚轮事件给 TKContentView，保持 ttk.Entry 完整编辑能力
    for sel_name, notify_click in [
        ("mouseDown:", True),
        ("mouseUp:", False),
        ("mouseDragged:", False),
        ("rightMouseDown:", False),
        ("rightMouseUp:", False),
        ("scrollWheel:", False),
    ]:
        imp = IMP_VOID(_make_event_forwarder(sel_name, notify_click=notify_click))
        objc.class_addMethod(newcls, _seln(sel_name), ctypes.cast(imp, P), b"v@:@")
        _keep_alive.append(imp)

    try:
        proto = objc.objc_getProtocol(b"NSDraggingDestination")
        if proto:
            objc.class_addProtocol(newcls, proto)
    except Exception:
        pass

    objc.objc_registerClassPair(newcls)
    _drop_class = newcls
    _class_ready = True
    return newcls


def _compute_frame(root, widget):
    """计算 Tk 控件相对于 NSWindow contentView 左下角的 NSRect。"""
    rx = widget.winfo_rootx() - root.winfo_rootx()
    ry = widget.winfo_rooty() - root.winfo_rooty()
    w = max(1, widget.winfo_width())
    h = max(1, widget.winfo_height())
    win_h = max(1, root.winfo_height())
    mac_y = win_h - ry - h
    return NSRect(rx, mac_y, w, h)


def enable_drop(root, widget, on_drop, on_click=None):
    """让控件支持拖放文件夹/文件，并在窗口缩放时自动同步热区位置。"""
    if not _is_mac:
        return False
    try:
        _dlog("enable_drop 开始")
        root.update_idletasks()
        cls = _build_class()

        nsapp = _send(_cls("NSApplication"), _seln("sharedApplication"))
        window = _send(nsapp, _seln("keyWindow")) or _send(nsapp, _seln("mainWindow"))
        if not window:
            wins = _send(nsapp, _seln("windows"))
            if wins and _send_count(wins, _seln("count")) > 0:
                window = _msg(P, IDX)(wins, _seln("objectAtIndex:"), 0)
        if not window:
            _dlog("未找到 NSWindow")
            return False
        content = _send(window, _seln("contentView"))
        if not content:
            _dlog("未找到 contentView")
            return False

        frame = _compute_frame(root, widget)
        inst = _msg(P, NSRect)(
            _send(cls, _seln("alloc")), _seln("initWithFrame:"), frame)

        # 注册两种拖拽类型（使用 NSMutableArray 避免可变参 ABI 风险）
        arr = _send(_cls("NSMutableArray"), _seln("array"))
        _msg(None, P)(arr, _seln("addObject:"), _filename_type())
        _msg(None, P)(arr, _seln("addObject:"), _file_url_type())
        _msg(None, P)(inst, _seln("registerForDraggedTypes:"), arr)
        _msg(None, P)(content, _seln("addSubview:"), inst)

        token = str(id(on_drop))
        _callbacks[token] = {"drop": on_drop, "click": on_click}
        _views[token] = inst
        _view_meta[int(inst)] = token

        # 监听窗口与控件尺寸变化，保持拖放热区与输入框完全重合
        pending = {"id": None}

        def _sync_frame():
            pending["id"] = None
            try:
                if not root.winfo_exists() or not widget.winfo_exists():
                    return
                new_frame = _compute_frame(root, widget)
                _msg(None, NSRect)(inst, _seln("setFrame:"), new_frame)
            except Exception:
                pass

        def _schedule_sync(_event=None):
            if pending["id"] is None:
                try:
                    pending["id"] = root.after_idle(_sync_frame)
                except Exception:
                    pass

        root.bind("<Configure>", _schedule_sync, add="+")
        widget.bind("<Configure>", _schedule_sync, add="+")

        _dlog("enable_drop 成功, token=%s" % token)
        return True
    except Exception as e:
        _dlog("enable_drop 失败: %r" % (e,))
        return False
