#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_proctree.py — 只读进程快照与进程树管理（Windows Toolhelp，不依赖 WMI）。

为什么不用 taskkill / tasklist：
  Windows 上的 taskkill / tasklist 依赖 WMI（系统管理接口），不仅平时要
  2–5 秒，WMI 提供程序加载失败时还会 0.1 秒返回码 1、什么都不杀或答错
  「程序是否在运行」。本模块直接用 kernel32 的 Toolhelp 只读进程快照
  （PROCESSENTRY32W）与 OpenProcess / GetProcessTimes / GetExitCodeProcess /
  os.kill，不起任何子进程、不走 WMI。

导出接口：
  - list_tree(root_pid) -> [(pid, ctime_sec), ...]
  - kill_tree(root_pid) -> [pid, ...]
  - stop_tree(root_pid, timeout) -> (hit, still)
  - pids_by_image(name) -> [pid, ...]
  - image_state(name) -> True / False / None
  - kill_pid(pid) -> bool
  - wait_gone(pid, timeout) -> bool
  - is_running(name) -> bool

快照取不到（非 Windows、或快照调用失败）时的降级：
  - list_tree / kill_tree 维持原有降级（只含通过入口校验的 root_pid 本身）；
  - image_state 返回 None；pids_by_image 返回空列表，is_running 返回 False；
    注意「空列表不等于一定没在运行」。
  - wait_gone 等到的是「进程号已经不存在（错误码 87），或者退出码不是 STILL_ACTIVE(259)」；
    没权限打开（如错误码 5）视为仍在运行。

只 import 标准库。
"""

import os
import time

_STILL_ACTIVE = 259
_TH32CS_SNAPPROCESS = 0x2
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_WIN_API = None


def _win_api():
    """延迟初始化并返回 Windows kernel32 私有句柄与结构体；非 Windows 返回 None。"""
    global _WIN_API
    if os.name != "nt":
        return None
    if _WIN_API is not None:
        return _WIN_API
    import ctypes
    from ctypes import wintypes

    class _PE(ctypes.Structure):       # PROCESSENTRY32W
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260)]

    class _FT(ctypes.Structure):       # FILETIME
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snap_fn = k32.CreateToolhelp32Snapshot
    first_fn = k32.Process32FirstW
    next_fn = k32.Process32NextW
    open_fn = k32.OpenProcess
    times_fn = k32.GetProcessTimes
    exit_fn = k32.GetExitCodeProcess
    close_fn = k32.CloseHandle

    snap_fn.restype = wintypes.HANDLE
    snap_fn.argtypes = [wintypes.DWORD, wintypes.DWORD]
    first_fn.restype = next_fn.restype = wintypes.BOOL
    first_fn.argtypes = next_fn.argtypes = [wintypes.HANDLE,
                                            ctypes.POINTER(_PE)]
    open_fn.restype = wintypes.HANDLE
    open_fn.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    times_fn.restype = wintypes.BOOL
    times_fn.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(_FT)] * 4
    exit_fn.restype = wintypes.BOOL
    exit_fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    close_fn.argtypes = [wintypes.HANDLE]

    _WIN_API = (ctypes, wintypes, _PE, _FT,
                snap_fn, first_fn, next_fn,
                open_fn, times_fn, exit_fn, close_fn)
    return _WIN_API


def _snapshot_entries():
    """拍一份 Toolhelp 进程快照：返回 [(pid, ppid, szExeFile), ...]。
    非 Windows 或快照调用失败时返回 None。"""
    api = _win_api()
    if api is None:
        return None
    ctypes, wintypes, _PE, _FT, snap_fn, first_fn, next_fn, _open, _times, _exit, close_fn = api
    snap = snap_fn(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        return None
    entries = []
    try:
        pe = _PE()
        pe.dwSize = ctypes.sizeof(_PE)
        more = first_fn(snap, ctypes.byref(pe))
        while more:
            entries.append((int(pe.th32ProcessID),
                            int(pe.th32ParentProcessID),
                            str(pe.szExeFile)))
            more = next_fn(snap, ctypes.byref(pe))
    finally:
        close_fn(snap)
    return entries


def _proc_ctime(pid):
    """进程创建时刻（秒）；打不开（已退出 / 没权限）或非 Windows 返回 None。"""
    api = _win_api()
    if api is None:
        return None
    ctypes, _wt, _PE, _FT, _s, _f, _n, open_fn, times_fn, _exit, close_fn = api
    h = open_fn(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return None
    try:
        buf = [_FT() for _ in range(4)]
        if not times_fn(h, *[ctypes.byref(b) for b in buf]):
            return None
        return float((buf[0].hi << 32) | buf[0].lo) / 1e7
    finally:
        close_fn(h)


def _proc_alive(pid):
    """判断进程是否仍在运行：Windows 上仅进程号不存在（错误码 87）或退出码不是
    STILL_ACTIVE(259) 才算已退出；打不开但错误码不是 87（如没权限 5）视为仍在运行。"""
    p = int(pid)
    if p <= 0:
        return False
    api = _win_api()
    if api is not None:
        ctypes, wintypes, _PE, _FT, _s, _f, _n, open_fn, _t, exit_fn, close_fn = api
        h = open_fn(_PROCESS_QUERY_LIMITED_INFORMATION, False, p)
        if not h:
            # 打不开不等于已退出：进程号不存在（87）才是真的没了。没权限（5）的进程还活着；
            # 其余错误拿不准，也按「还在」算——等退出时宁可多等，不把还在的说成已经退出。
            return ctypes.get_last_error() != 87
        try:
            code = wintypes.DWORD(0)
            ok = exit_fn(h, ctypes.byref(code))
            return bool(ok and code.value == _STILL_ACTIVE)
        finally:
            close_fn(h)
    try:
        os.kill(p, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def list_tree(root_pid):
    """root_pid 及其后代进程的创建时刻：返回 [(进程号, 创建时刻秒), ...]，
    根在首位、父先于子。根进程号非法（非数字 / <= 0）、是 4（System）或是
    本进程自己时一律返回 []。非 Windows 或取不到快照时返回 [(root_pid, None)]。
    只用只读的进程快照（Toolhelp），不走 taskkill：taskkill 要先加载 WMI
    提供程序，实测 2–5 秒，而且加载失败的那一刻连普通子进程都杀不掉、
    直接返回 1（更新脚本的注释里记着同一个坑，见 qq_update.py）。
    只认「创建时刻不早于父进程」的父子关系：快照里的父进程号可能已被别的
    进程重用，光看它会把无关进程算成后代。
    能找到哪些后代：顺着「父进程号」一路连得上的。父进程刚退出、进程对象还没
    被收割的那一小段时间里它仍在快照里，后代照样连得上、也会被带走；父进程
    对象被收割（最后一个句柄关掉）之后，它的后代就成了找不到的孤儿，不在
    结果里。"""
    try:
        root = int(root_pid)
    except (TypeError, ValueError):
        return []
    if root <= 0 or root in (4, os.getpid()):
        return []
    if os.name != "nt":
        return [(root, None)]
    root_ct = _proc_ctime(root)
    if root_ct is None:
        return [(root, None)]
    entries = _snapshot_entries()
    if entries is None:
        return [(root, root_ct)]
    kids = {}
    for pid, ppid, _exe in entries:
        kids.setdefault(ppid, []).append(pid)
    out = [(root, root_ct)]
    stack = [(root, root_ct)]
    seen = {root}
    while stack:
        parent, pct = stack.pop()
        for pid in kids.get(parent, ()):
            if pid in seen or pid in (0, 4, os.getpid()):
                continue
            seen.add(pid)
            ct = _proc_ctime(pid)
            if ct is None or ct < pct:
                continue    # 打不开，或它比「父进程」创建得还早（父进程号被重用）
            out.append((pid, ct))
            stack.append((pid, ct))
    return out


def kill_tree(root_pid):
    """结束 root_pid 及其后代：后代先于父进程，逐个 os.kill（Windows 上就是
    TerminateProcess）。根进程号非法（非数字 / <= 0）、是 4（System）或是
    本进程自己时一律返回 []、一个进程都不结束；本进程自己、<= 0 与 System 永不在
    名单里；结束不了的（已退出 / 没权限）跳过。返回发出过结束信号的进程号。"""
    try:
        root = int(root_pid)
    except (TypeError, ValueError):
        return []
    mine = os.getpid()
    if root <= 0 or root in (4, mine):
        return []
    try:
        nodes = list_tree(root)
    except Exception:
        nodes = [(root, None)]
    hit = []
    for pid, _ct in reversed(nodes):
        if pid <= 0 or pid in (4, mine):
            continue
        try:
            os.kill(pid, 9)
        except (OSError, ValueError):
            continue
        hit.append(pid)
    return hit


def stop_tree(root_pid, timeout):
    """结束 root_pid 及其后代，并在整棵树共享的 timeout 秒内等待全部节点退出。

    返回 (hit, still)：
      - hit：发出过结束信号的进程号列表（即 kill_tree 的返回）；
      - still：等到最后仍在运行的进程号列表；调用时就已退出的进程不计入 still。
    根进程号非法（非数字 / <= 0）、是 4（System）或是本进程自己时，不结束任何
    进程，返回 ([], [根])。list_tree 抛异常时名单退回只含根进程本身。"""
    try:
        root = int(root_pid)
    except (TypeError, ValueError):
        return [], [root_pid]
    if root <= 0 or root in (4, os.getpid()):
        return [], [root]
    try:
        nodes = list_tree(root)
    except Exception:
        nodes = [(root, None)]
    watch = []
    for pid, _ct in nodes:
        if pid not in watch:
            watch.append(pid)
    if root not in watch:
        watch.insert(0, root)
    hit = kill_tree(root)
    for pid in hit:
        if pid not in watch:
            watch.append(pid)
    deadline = time.monotonic() + max(0.0, float(timeout))
    still = []
    for pid in watch:
        rem = max(0.0, deadline - time.monotonic())
        if not wait_gone(pid, rem):
            still.append(pid)
    return hit, still


def pids_by_image(name):
    """按映像名（不分大小写）返回全部匹配进程的进程号列表。
    不排除任何进程（是否排除自己或系统关键进程由调用方决定）。
    快照取不到（非 Windows、或快照调用失败）或查不到时返回空列表；
    注意：空列表不等于一定没在运行。"""
    target = str(name or "").strip().lower()
    if not target:
        return []
    entries = _snapshot_entries()
    if entries is None:
        return []
    return [pid for pid, _ppid, exe in entries if exe.lower() == target]


def image_state(name):
    """映像名（不分大小写）对应的进程是否在运行：
    返回 True（在运行）/ False（不在运行或名字为空）/ None（快照取不到、答不了）。"""
    target = str(name or "").strip().lower()
    if not target:
        return False
    entries = _snapshot_entries()
    if entries is None:
        return None
    return any(exe.lower() == target for _pid, _ppid, exe in entries)


def kill_pid(pid):
    """结束单个进程（os.kill 9，Windows 上即强制结束）。
    进程已经不存在、进程号非法或没权限返回 False。"""
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return False
    if p <= 0 or p in (4, os.getpid()):
        return False
    try:
        os.kill(p, 9)
        return True
    except (OSError, ValueError):
        return False


def wait_gone(pid, timeout):
    """轮询到进程消失为止（进程号已经不存在[错误码 87]，或退出码不是
    STILL_ACTIVE(259)；没权限打开[如错误码 5]视为仍在运行）。
    在 timeout 秒内消失返回 True，超时仍存活返回 False。"""
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return True
    if p <= 0:
        return True
    if not _proc_alive(p):
        return True
    deadline = time.monotonic() + max(0.0, float(timeout))
    while time.monotonic() < deadline:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(0.05, rem))
        if not _proc_alive(p):
            return True
    return not _proc_alive(p)


def is_running(name):
    """映像名对应的进程是否在运行（image_state(...) is True）。
    快照取不到（非 Windows、或快照调用失败）时返回 False；
    注意：空列表不等于一定没在运行。"""
    return image_state(name) is True
