# -*- coding: utf-8 -*-
"""冒烟：qq_proctree 进程树/映像名工具模块与全仓库去 taskkill/tasklist 改造（T1）。

全离线隔离：
  - import 被测模块之前把 QQBOT_DATA_DIR 指到 %TEMP%/qqbot_audit/p16t1_* 临时目录；
  - sys.dont_write_bytecode = True，不写 __pycache__；
  - 不读不写 ~/.zcode-qq-bot 与 ~/.zcode，不联网，不连运行中服务；
  - 只结束本测试自己 Popen 的进程（按 PID，绝不用映像名、不用 taskkill/tasklist）；
  - 跑完核对全部子进程退出并删除临时目录。

分组：
  A 组  模块导入与 qq_plugin_sandbox 重新导出一致性（同一函数对象）
  B 组  三层真进程树（父 → 子 → 孙）：list_tree 顺序/过滤 + kill_tree + wait_gone
  C 组  pids_by_image 大小写不敏感 / 不存在名 / kill_pid / wait_gone
  D 组  调用点行为（_kill_tree / _kill_pid / devctrl close 文案 / chatimport.probe）
  S 组  静态 AST 断言（各文件零 taskkill/tasklist 调用；qq_bot_agent 仅余优雅关闭 1 处）
  Z 组  子进程无残留 + 临时目录删净
"""
import ast
import logging
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
from unittest import mock

sys.dont_write_bytecode = True
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ---- 隔离先行：必须在 import 任何项目模块之前设置 QQBOT_DATA_DIR ----
_AUDIT = os.path.join(os.environ.get("TEMP") or tempfile.gettempdir(),
                      "qqbot_audit")
os.makedirs(_AUDIT, exist_ok=True)
_TMP = tempfile.mkdtemp(prefix="p16t1_smoke_", dir=_AUDIT)
os.makedirs(os.path.join(_TMP, "data"), exist_ok=True)
os.environ["QQBOT_DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
sys.path.insert(0, str(SCRIPTS))

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

try:
    import qq_proctree as PT          # noqa: E402
except ImportError:
    PT = None

import qq_plugin_sandbox as SB        # noqa: E402
import qq_services as S               # noqa: E402
import qq_chatimport as CI            # noqa: E402
import qq_bot_agent as A              # noqa: E402
import qq_tools_builtin as TB         # noqa: E402
import qq_admin_ui as UI              # noqa: E402

fails = []
n_pass = 0
SPAWNED_PROCS = []      # (Popen, extra_pids_list) 仅限本测试自己 Popen 的进程
TRACKED_PIDS = set()    # 本测试产生的全部子/孙 PID（用于 finally 按 PID 兜底）


def chk(name, cond, extra=""):
    global n_pass
    if cond:
        n_pass += 1
        print("PASS " + name)
    else:
        fails.append(name)
        tail = (" | " + str(extra)[:200]) if extra else ""
        print("FAIL " + name + tail)


def _child_env():
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _pid_alive_os(pid):
    """不依赖被测模块、也不调外部命令的独立存活检测（用于 finally 核对）。"""
    p = int(pid)
    if p <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x1000, False, p)
        if not h:
            return False
        try:
            code = wintypes.DWORD(0)
            ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
            return bool(ok and code.value == 259)
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(p, 0)
        return True
    except OSError:
        return False


def _force_kill_tracked():
    """收尾：只按精确 PID 结束本测试自己拉起的进程（先子后父，不走 taskkill）。"""
    mine = os.getpid()
    for pid in sorted(TRACKED_PIDS, reverse=True):
        if pid in (0, 4, mine):
            continue
        if _pid_alive_os(pid):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
    for proc in SPAWNED_PROCS:
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not any(_pid_alive_os(pid) for pid in TRACKED_PIDS):
            break
        time.sleep(0.05)


def _close_tmp_log_handlers():
    """关闭指向临时目录的 logging FileHandler，防止 Windows 锁住目录删不掉。"""
    tmp_norm = os.path.normcase(os.path.abspath(_TMP))
    loggers = [logging.getLogger()] + [
        lg for lg in logging.Logger.manager.loggerDict.values()
        if isinstance(lg, logging.Logger)
    ]
    for lg in loggers:
        for h in list(lg.handlers):
            fn = getattr(h, "baseFilename", "") or ""
            if fn and os.path.normcase(os.path.abspath(fn)).startswith(tmp_norm):
                try:
                    lg.removeHandler(h)
                    h.close()
                except Exception:
                    pass


def _find_tool_calls(py_path):
    """AST 扫描：找出文件里所有在函数调用实参（含列表/元组/表达式）中出现
    taskkill 或 tasklist 字符串字面量的调用点。注释与文档字符串不计入。"""
    src = py_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(py_path))
    hits = []

    def _collect_strings(node):
        out = []
        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                out.append(sub.value)
        return out

    matched_nodes = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            strs = []
            for a in node.args:
                strs.extend(_collect_strings(a))
            for kw in node.keywords:
                strs.extend(_collect_strings(kw.value))
            matched = [s for s in strs
                       if ("taskkill" in s.lower() or "tasklist" in s.lower())]
            if matched:
                hits.append((getattr(node, "lineno", 0), strs))
                for sub in ast.walk(node):
                    matched_nodes.add(id(sub))
    for node in ast.walk(tree):
        if id(node) in matched_nodes:
            continue
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            first = node.elts[0]
            if (isinstance(first, ast.Constant)
                    and isinstance(first.value, str)
                    and first.value.lower() in ("taskkill", "tasklist")):
                hits.append((getattr(node, "lineno", 0), _collect_strings(node)))
    return hits


try:
    # ======================== A 组：模块与导出 ========================
    req_fns = ("list_tree", "kill_tree", "stop_tree", "pids_by_image",
               "image_state", "kill_pid", "wait_gone", "is_running")
    chk("A1 qq_proctree 可导入并导出 8 个函数",
        PT is not None and all(callable(getattr(PT, fn, None)) for fn in req_fns),
        "PT=None" if PT is None else [fn for fn in req_fns if not callable(getattr(PT, fn, None))])
    chk("A2 qq_plugin_sandbox.list_tree 与 qq_proctree.list_tree 是同一个函数对象",
        PT is not None and SB.list_tree is PT.list_tree)
    chk("A3 qq_plugin_sandbox.kill_tree 与 qq_proctree.kill_tree 是同一个函数对象",
        PT is not None and SB.kill_tree is PT.kill_tree)
    doc_all = ((getattr(PT, "__doc__", "") or "")
               + "\n" + (getattr(PT.pids_by_image, "__doc__", "") or "")
               + "\n" + (getattr(PT.is_running, "__doc__", "") or "")) if PT else ""
    chk("A4 文档写明快照取不到时「空列表不等于一定没在运行」",
        PT is not None and "空列表不等于一定没在运行" in doc_all)

    # ======================== B 组：三层真进程树 ========================
    if PT is None:
        for bname in (
            "B1 三层真进程树全部拉起",
            "B2 list_tree 包含根/子/孙三个进程",
            "B3 list_tree 根在首位且父先于子、创建时刻单调不降",
            "B4 list_tree 名单不含本进程、0、4",
            "B5 kill_tree 发出信号覆盖整棵三层树",
            "B6 kill_tree 后三层进程 3 秒内全部退出（wait_gone）",
        ):
            chk(bname, False, "qq_proctree 未导入")
    else:
        tree_script = pathlib.Path(_TMP) / "p16t1_tree_node.py"
        pid_file = pathlib.Path(_TMP) / "p16t1_tree_pids.txt"
        tree_script.write_text(
            "import os, subprocess, sys, time\n"
            "depth = int(sys.argv[1])\n"
            "out_path = sys.argv[2]\n"
            "with open(out_path, 'a', encoding='utf-8') as f:\n"
            "    f.write('%d:%d\\n' % (depth, os.getpid()))\n"
            "    f.flush()\n"
            "if depth > 0:\n"
            "    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)\n"
            "    subprocess.Popen([sys.executable, __file__, str(depth - 1), out_path],\n"
            "                     creationflags=flags)\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        root_proc = subprocess.Popen(
            [sys.executable, str(tree_script), "2", str(pid_file)],
            env=_child_env(), creationflags=CREATE_NO_WINDOW)
        SPAWNED_PROCS.append(root_proc)
        TRACKED_PIDS.add(root_proc.pid)

        # 等三层进程全部落盘（最多 6 秒）
        levels = {}
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if pid_file.is_file():
                for ln in pid_file.read_text(encoding="utf-8").splitlines():
                    if ":" in ln:
                        d_s, p_s = ln.split(":", 1)
                        if d_s.isdigit() and p_s.isdigit():
                            levels[int(d_s)] = int(p_s)
            if {2, 1, 0}.issubset(levels):
                break
            time.sleep(0.05)

        root_pid = levels.get(2, root_proc.pid)
        child_pid = levels.get(1, -1)
        grand_pid = levels.get(0, -1)
        for p in (root_pid, child_pid, grand_pid):
            if p > 0:
                TRACKED_PIDS.add(p)

        mine = os.getpid()
        chk("B1 三层真进程树全部拉起",
            {2, 1, 0}.issubset(levels) and root_pid == root_proc.pid
            and len({root_pid, child_pid, grand_pid, mine}) == 4,
            levels)

        nodes = PT.list_tree(root_pid)
        pids = [p for p, _ct in nodes]
        cts = dict(nodes)
        chk("B2 list_tree 包含根/子/孙三个进程",
            root_pid in pids and child_pid in pids and grand_pid in pids,
            (nodes, levels))
        order_ok = (
            len(pids) >= 3
            and pids[0] == root_pid
            and root_pid in pids and child_pid in pids and grand_pid in pids
            and pids.index(root_pid) < pids.index(child_pid) < pids.index(grand_pid)
            and all(cts.get(p) is not None for p in (root_pid, child_pid, grand_pid))
            and cts[root_pid] <= cts[child_pid] <= cts[grand_pid]
        )
        chk("B3 list_tree 根在首位且父先于子、创建时刻单调不降",
            order_ok, (nodes, levels))
        chk("B4 list_tree 名单不含本进程、0、4",
            mine not in pids and 0 not in pids and 4 not in pids, pids)

        killed = PT.kill_tree(root_pid)
        chk("B5 kill_tree 发出信号覆盖整棵三层树",
            root_pid in killed and child_pid in killed and grand_pid in killed,
            (killed, levels))
        gone = {p: PT.wait_gone(p, 3.0) for p in (root_pid, child_pid, grand_pid)}
        chk("B6 kill_tree 后三层进程 3 秒内全部退出（wait_gone）",
            all(gone.values()), gone)

    # ======================== C 组：映像名 / kill_pid / wait_gone ========================
    if PT is None:
        for cname in (
            "C1 pids_by_image('python.exe') 包含刚起的子进程与本进程",
            "C2 pids_by_image 大小写不分",
            "C3 is_running 对运行中映像返回 True（大小写不分）",
            "C4 不存在的映像名 pids_by_image 返回 []、is_running 返回 False",
            "C5 wait_gone 对仍在运行的进程超时返回 False",
            "C6 kill_pid 结束单个子进程返回 True 且 wait_gone 3 秒内返回 True",
            "C7 kill_pid 对已经退出的进程返回 False",
            "C8 wait_gone 对已退出进程返回 True",
            "C9 kill_pid 对 0 / 负数返回 False",
        ):
            chk(cname, False, "qq_proctree 未导入")
    else:
        solo = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            env=_child_env(), creationflags=CREATE_NO_WINDOW)
        SPAWNED_PROCS.append(solo)
        TRACKED_PIDS.add(solo.pid)
        img_exe = os.path.basename(sys.executable)
        # 条件轮询等待子进程进入进程快照（最多 3 秒，替代固定 sleep）
        wait_dl = time.monotonic() + 3.0
        while time.monotonic() < wait_dl:
            if solo.pid in PT.pids_by_image(img_exe.lower()):
                break
            time.sleep(0.03)

        p_lo = PT.pids_by_image(img_exe.lower())
        p_hi = PT.pids_by_image(img_exe.upper())
        p_mx = PT.pids_by_image("PyThOn.ExE" if img_exe.lower() == "python.exe" else img_exe.swapcase())
        chk("C1 pids_by_image('python.exe') 包含刚起的子进程与本进程",
            solo.pid in p_lo and os.getpid() in p_lo,
            (img_exe, solo.pid, p_lo[:10]))
        chk("C2 pids_by_image 大小写不分",
            solo.pid in p_hi and solo.pid in p_mx and set(p_lo) >= {solo.pid, os.getpid()},
            (len(p_lo), len(p_hi), len(p_mx)))
        chk("C3 is_running 对运行中映像返回 True（大小写不分）",
            PT.is_running(img_exe.lower()) is True and PT.is_running(img_exe.upper()) is True)
        ghost = "__p16t1_nonexistent_proc_9f8e7d__.exe"
        chk("C4 不存在的映像名 pids_by_image 返回 []、is_running 返回 False",
            PT.pids_by_image(ghost) == [] and PT.is_running(ghost) is False)

        chk("C5 wait_gone 对仍在运行的进程超时返回 False",
            PT.wait_gone(solo.pid, 0.15) is False)
        k_ok = PT.kill_pid(solo.pid)
        g_ok = PT.wait_gone(solo.pid, 3.0)
        try:
            solo.wait(timeout=1.0)
        except Exception:
            pass
        chk("C6 kill_pid 结束单个子进程返回 True 且 wait_gone 3 秒内返回 True",
            k_ok is True and g_ok is True, (k_ok, g_ok))
        chk("C7 kill_pid 对已经退出的进程返回 False",
            PT.kill_pid(solo.pid) is False)
        chk("C8 wait_gone 对已退出进程返回 True",
            PT.wait_gone(solo.pid, 0.5) is True)

        # C9 / C10：入口拦截（0 / 负数 / 4 / 本进程号 / 非数字），桩 os.kill 验零调用
        bad_roots = [0, -1, -999, 4, os.getpid(), "abc", None]
        kill_log = []
        with mock.patch.object(PT.os, "kill", side_effect=lambda p, sig: kill_log.append((p, sig))):
            kp_res = [PT.kill_pid(x) for x in bad_roots]
        chk("C9 kill_pid 对 0/负数/4/本进程/非数字全返 False 且零 os.kill",
            all(r is False for r in kp_res) and kill_log == [],
            (kp_res, kill_log))

        kill_log2 = []
        with mock.patch.object(PT.os, "kill", side_effect=lambda p, sig: kill_log2.append((p, sig))):
            lt_res = [PT.list_tree(x) for x in bad_roots]
            kt_res = [PT.kill_tree(x) for x in bad_roots]
        chk("C10 list_tree/kill_tree 对 0/负数/4/本进程/非数字全返 [] 且零 os.kill",
            all(r == [] for r in lt_res) and all(r == [] for r in kt_res) and kill_log2 == [],
            (lt_res, kt_res, kill_log2))

        # C11：F1 _proc_alive / wait_gone 区分错误码 5（没权限）与 87（不存在）
        import ctypes as _ct

        def _make_fail_open_api(err_code):
            def _fake_open(_acc, _inh, _pid):
                _ct.set_last_error(err_code)
                return 0
            return (_ct, None, None, None, None, None, None, _fake_open, None, None, lambda _h: None)

        with mock.patch.object(PT, "_win_api", return_value=_make_fail_open_api(5)):
            al5 = PT._proc_alive(54321)
            t0 = time.monotonic()
            wg5 = PT.wait_gone(54321, 0.2)
            dt5 = time.monotonic() - t0
        with mock.patch.object(PT, "_win_api", return_value=_make_fail_open_api(87)):
            al87 = PT._proc_alive(54321)
            wg87 = PT.wait_gone(54321, 0.5)
        chk("C11 wait_gone 错误码 5（没权限）判仍在运行、错误码 87（不存在）立刻判已退出",
            al5 is True and wg5 is False and dt5 >= 0.15
            and al87 is False and wg87 is True,
            (al5, wg5, round(dt5, 3), al87, wg87))

        # C12：image_state 三态（True / False / None）与 is_running 对 None 的行为
        with mock.patch.object(PT, "_snapshot_entries", return_value=None):
            st_none = PT.image_state(img_exe)
            ir_none = PT.is_running(img_exe)
        chk("C12 image_state 区分在运行/不在/快照失败（True/False/None）且 is_running 对 None 返 False",
            PT.image_state(img_exe) is True
            and PT.image_state(ghost) is False
            and PT.image_state("") is False
            and st_none is None
            and ir_none is False,
            (st_none, ir_none))

        # C13a–C13e：stop_tree 五种结果（真进程 + 桩 os.kill）
        def _spawn_2level(tag):
            pf = pathlib.Path(_TMP) / ("p16t1_st_%s.txt" % tag)
            p = subprocess.Popen(
                [sys.executable, str(tree_script), "1", str(pf)],
                env=_child_env(), creationflags=CREATE_NO_WINDOW)
            SPAWNED_PROCS.append(p)
            TRACKED_PIDS.add(p.pid)
            lv = {}
            dl = time.monotonic() + 6.0
            while time.monotonic() < dl:
                if pf.is_file():
                    for ln in pf.read_text(encoding="utf-8").splitlines():
                        if ":" in ln:
                            d_s, p_s = ln.split(":", 1)
                            if d_s.isdigit() and p_s.isdigit():
                                lv[int(d_s)] = int(p_s)
                if {1, 0}.issubset(lv):
                    break
                time.sleep(0.03)
            r_pid = lv.get(1, p.pid)
            c_pid = lv.get(0, -1)
            for x in (r_pid, c_pid):
                if x > 0:
                    TRACKED_PIDS.add(x)
            return r_pid, c_pid

        # C13a：全部结束 → still 为空
        r1, c1 = _spawn_2level("all")
        h1, s1 = PT.stop_tree(r1, 3.0)
        chk("C13a stop_tree 全部结束 → hit 含父子、still 为空",
            r1 in h1 and c1 in h1 and s1 == [], (h1, s1, r1, c1))

        # C13b：只结束了子进程、根还在（对根 os.kill 抛 PermissionError）
        r2, c2 = _spawn_2level("keep_root")
        real_kill = os.kill

        def _deny_pid(target_pid):
            def _fn(pid, sig):
                if int(pid) == target_pid:
                    raise PermissionError("mock deny %d" % target_pid)
                return real_kill(pid, sig)
            return _fn

        with mock.patch.object(PT.os, "kill", side_effect=_deny_pid(r2)):
            h2, s2 = PT.stop_tree(r2, 0.3)
        try:
            real_kill(r2, 9)
        except OSError:
            pass
        PT.wait_gone(r2, 3.0)
        chk("C13b stop_tree 只杀子未杀根 → still 含根且不含已死子进程",
            c2 in h2 and r2 not in h2 and s2 == [r2], (h2, s2, r2, c2))

        # C13c：根结束了、某个子进程没被结束
        r3, c3 = _spawn_2level("keep_child")
        with mock.patch.object(PT.os, "kill", side_effect=_deny_pid(c3)):
            h3, s3 = PT.stop_tree(r3, 0.3)
        try:
            real_kill(c3, 9)
        except OSError:
            pass
        PT.wait_gone(c3, 3.0)
        chk("C13c stop_tree 根死子未死 → still 恰好是那个子进程",
            r3 in h3 and c3 not in h3 and s3 == [c3], (h3, s3, r3, c3))

        # C13d：调用时整棵树已经退出 → ([], [])
        h4, s4 = PT.stop_tree(r1, 1.0)
        chk("C13d stop_tree 对已退出进程 → ([], [])",
            (h4, s4) == ([], []), (h4, s4))

        # C13e：根是 4 / 本进程号 / 0 / -1 → ([], [根]) 且零 os.kill
        kill_log3 = []
        with mock.patch.object(PT.os, "kill", side_effect=lambda p, sig: kill_log3.append((p, sig))):
            st_4 = PT.stop_tree(4, 1.0)
            st_me = PT.stop_tree(os.getpid(), 1.0)
            st_0 = PT.stop_tree(0, 1.0)
            st_neg = PT.stop_tree(-5, 1.0)
        chk("C13e stop_tree 对 4/本进程/0/负数 → ([], [根]) 且零 os.kill",
            st_4 == ([], [4]) and st_me == ([], [os.getpid()])
            and st_0 == ([], [0]) and st_neg == ([], [-5]) and kill_log3 == [],
            (st_4, st_me, st_0, st_neg, kill_log3))

    # ======================== D 组：调用点行为验证 ========================
    if PT is None:
        for dname in (
            "D1 qq_bot_agent._kill_tree 调 kill_tree 并 wait_gone(pid, 10)",
            "D2 qq_services._kill_pid tree=False/True 分别走 kill_pid / kill_tree",
            "D3a devctrl close：taskkill 返回非 0 且仍在运行 → 如实说明请求没能发出",
            "D3b devctrl close：taskkill 返回 0 且仍在运行 → 仍报部分成功",
            "D3c devctrl close：taskkill 返回 0 且随后退出 → 报关闭成功",
            "D3d devctrl close：本就不在运行 → 零 subprocess，直接返回未运行",
            "D4 qq_chatimport.probe 走 qq_proctree.is_running，不调 tasklist",
        ):
            chk(dname, False, "qq_proctree 未导入")
    else:
        # D1a/D1b: qq_bot_agent._kill_tree（F6：仅根在 hit 中时才等 5 秒）
        seq = []
        with mock.patch.object(PT, "kill_tree", side_effect=lambda p: seq.append(("kill_tree", p)) or [p]), \
             mock.patch.object(PT, "wait_gone", side_effect=lambda p, t: seq.append(("wait_gone", p, t)) or True):
            A._kill_tree(12345)
        chk("D1a qq_bot_agent._kill_tree 根在 hit 里 → 调 wait_gone(pid, 5)",
            seq == [("kill_tree", 12345), ("wait_gone", 12345, 5)], seq)

        seq_miss = []
        with mock.patch.object(PT, "kill_tree", side_effect=lambda p: seq_miss.append(("kill_tree", p)) or []), \
             mock.patch.object(PT, "wait_gone", side_effect=lambda p, t: seq_miss.append(("wait_gone", p, t)) or True):
            A._kill_tree(12345)
        with mock.patch.object(PT, "kill_tree", side_effect=lambda p: seq_miss.append(("kill_tree", p)) or [99999]), \
             mock.patch.object(PT, "wait_gone", side_effect=lambda p, t: seq_miss.append(("wait_gone", p, t)) or True):
            A._kill_tree(12345)
        chk("D1b qq_bot_agent._kill_tree 根不在 hit 里（空或仅含子）→ 不调 wait_gone",
            seq_miss == [("kill_tree", 12345), ("kill_tree", 12345)], seq_miss)

        # D2: qq_services._kill_pid（F3：tree=True 只看根是否在 hit 里）
        s_calls = []
        with mock.patch.object(PT, "kill_pid", side_effect=lambda p: s_calls.append(("pid", p)) or True), \
             mock.patch.object(PT, "kill_tree", side_effect=lambda p: s_calls.append(("tree", p)) or [p]):
            r_one = S._kill_pid(2222, tree=False)
            r_tree = S._kill_pid(3333, tree=True)
        with mock.patch.object(PT, "kill_pid", return_value=False), \
             mock.patch.object(PT, "kill_tree", return_value=[]):
            r_one_f = S._kill_pid(2222, tree=False)
            r_tree_f = S._kill_pid(3333, tree=True)
        with mock.patch.object(PT, "kill_tree", return_value=[4444]):
            r_child_only = S._kill_pid(3333, tree=True)
        chk("D2 qq_services._kill_pid tree=False/True 分别走 kill_pid / kill_tree（仅杀子未杀根返 False）",
            s_calls == [("pid", 2222), ("tree", 3333)]
            and r_one is True and r_tree is True
            and r_one_f is False and r_tree_f is False
            and r_child_only is False,
            (s_calls, r_one, r_tree, r_one_f, r_tree_f, r_child_only))

        # D3: qq_bot_agent._devctrl_step close 分支（F4 全部 7 分支 + _devctrl_ok 归类）
        class _FakeRC:
            def __init__(self, rc):
                self.returncode = rc
                self.stdout = b""
                self.stderr = b""

        with mock.patch.object(A, "_actions_enabled", return_value=True):
            # D3a: taskkill 非 0 且第二次查本来会答 False（F4 复现）→ 立刻失败、不睡不复查
            slept_a = []
            st_calls_a = []
            st_iter_a = iter([True, False])

            def _img_a(nm):
                st_calls_a.append(nm)
                return next(st_iter_a)

            with mock.patch.object(PT, "image_state", side_effect=_img_a), \
                 mock.patch.object(A.time, "sleep", side_effect=lambda s: slept_a.append(s)), \
                 mock.patch.object(A.subprocess, "run", return_value=_FakeRC(1)):
                res_fail = A._devctrl_step(None, ("private", "1"), "close", "notepad")
            chk("D3a devctrl close：taskkill 返回非 0（即便二次查会答 False）→ 立刻报没能发出、不睡不复查",
                "关闭请求没能发出" in res_fail
                and "没有能接收关闭消息的窗口" in res_fail
                and "系统的进程工具没有响应" in res_fail
                and "部分成功" not in res_fail
                and "已发送关闭请求" not in res_fail
                and slept_a == [] and len(st_calls_a) == 1
                and TB._devctrl_ok(res_fail) is False,
                (res_fail, slept_a, st_calls_a))

            # D3b: taskkill 返回 0 且第二次仍在运行
            with mock.patch.object(PT, "image_state", return_value=True), \
                 mock.patch.object(A.time, "sleep", lambda _s: None), \
                 mock.patch.object(A.subprocess, "run", return_value=_FakeRC(0)):
                res_part = A._devctrl_step(None, ("private", "1"), "close", "notepad")
            chk("D3b devctrl close：taskkill 返回 0 且仍在运行 → 仍报部分成功（_devctrl_ok=False）",
                "close 部分成功" in res_part and "已发送关闭请求" in res_part
                and TB._devctrl_ok(res_part) is False,
                res_part)

            # D3c: taskkill 返回 0 且随后不在运行
            states_c = iter([True, False])
            with mock.patch.object(PT, "image_state", side_effect=lambda _n: next(states_c)), \
                 mock.patch.object(A.time, "sleep", lambda _s: None), \
                 mock.patch.object(A.subprocess, "run", return_value=_FakeRC(0)), \
                 mock.patch.object(A, "out", lambda _m: None):
                res_ok = A._devctrl_step(None, ("private", "1"), "close", "notepad")
            chk("D3c devctrl close：taskkill 返回 0 且随后退出 → 报关闭成功（_devctrl_ok=True）",
                "close 成功" in res_ok and "notepad.exe" in res_ok
                and TB._devctrl_ok(res_ok) is True, res_ok)

            # D3d: 本就不在运行 → 零 subprocess.run
            sp_called = []
            with mock.patch.object(PT, "image_state", return_value=False), \
                 mock.patch.object(A.subprocess, "run", side_effect=lambda *a, **k: sp_called.append(a)):
                res_not = A._devctrl_step(None, ("private", "1"), "close", "notepad")
            chk("D3d devctrl close：本就不在运行 → 零 subprocess，直接返回未运行（_devctrl_ok=True）",
                "当前没有在运行" in res_not and sp_called == []
                and TB._devctrl_ok(res_not) is True,
                (res_not, sp_called))

            # D3e: 第一次查是 None（快照无响应）→ 零 subprocess，报失败
            sp_e = []
            with mock.patch.object(PT, "image_state", return_value=None), \
                 mock.patch.object(A.subprocess, "run", side_effect=lambda *a, **k: sp_e.append(a)):
                res_n0 = A._devctrl_step(None, ("private", "1"), "close", "notepad")
            chk("D3e devctrl close：第一次查 None → 零 subprocess、报快照无响应（_devctrl_ok=False）",
                res_n0.startswith("close 失败：") and "进程快照没有响应" in res_n0
                and "没有发关闭请求" in res_n0 and sp_e == []
                and TB._devctrl_ok(res_n0) is False,
                (res_n0, sp_e))

            # D3f: subprocess.run 抛 TimeoutExpired → 立刻报没能发出、不睡不复查
            slept_f = []
            st_calls_f = []
            with mock.patch.object(PT, "image_state", side_effect=lambda nm: st_calls_f.append(nm) or True), \
                 mock.patch.object(A.time, "sleep", side_effect=lambda s: slept_f.append(s)), \
                 mock.patch.object(A.subprocess, "run",
                                   side_effect=subprocess.TimeoutExpired(cmd="taskkill", timeout=10)):
                res_to = A._devctrl_step(None, ("private", "1"), "close", "notepad")
            chk("D3f devctrl close：请求超时 → 立刻报没能发出、不睡不复查（_devctrl_ok=False）",
                res_to.startswith("close 失败：") and "关闭请求没能发出" in res_to
                and slept_f == [] and len(st_calls_f) == 1
                and TB._devctrl_ok(res_to) is False,
                (res_to, slept_f, st_calls_f))

            # D3g: 发出了 + 睡 1.5 秒 + 第二次查 None → 部分成功且没能确认（与原部分成功归类一致）
            slept_g = []
            states_g = iter([True, None])
            with mock.patch.object(PT, "image_state", side_effect=lambda _n: next(states_g)), \
                 mock.patch.object(A.time, "sleep", side_effect=lambda s: slept_g.append(s)), \
                 mock.patch.object(A.subprocess, "run", return_value=_FakeRC(0)):
                res_n1 = A._devctrl_step(None, ("private", "1"), "close", "notepad")
            chk("D3g devctrl close：发出了且二次查 None → 报没能确认（归类与原部分成功一致）",
                res_n1.startswith("close 部分成功：") and "没能确认" in res_n1
                and "进程快照没有响应" in res_n1 and slept_g == [1.5]
                and TB._devctrl_ok(res_n1) == TB._devctrl_ok(res_part)
                and TB._devctrl_ok(res_n1) is False,
                (res_n1, slept_g))

        # D4: qq_chatimport.probe
        seen_names = []
        sp_ci = []
        with mock.patch.object(PT, "is_running", side_effect=lambda nm: seen_names.append(nm) or (nm == "QQ.exe")), \
             mock.patch.object(CI, "_py_exe", return_value=["python"]), \
             mock.patch.object(CI.subprocess, "run", side_effect=lambda *a, **k: sp_ci.append(a)):
            pr_qq = CI.probe("qq")
            pr_wx = CI.probe("wx")
        chk("D4 qq_chatimport.probe 走 qq_proctree.is_running，不调 tasklist",
            seen_names == ["QQ.exe", "Weixin.exe"]
            and pr_qq.get("client_running") is True
            and pr_wx.get("client_running") is False
            and sp_ci == [],
            (seen_names, pr_qq.get("client_running"), pr_wx.get("client_running"), sp_ci))

        # D5: /api/zcode-status 行为级断言
        zc_seen = []
        replies = []

        def _call_zcode_status(run_val):
            h = UI.UiHandler.__new__(UI.UiHandler)
            h.path = "/api/zcode-status"
            h.headers = {}
            h._authed = lambda _u, _q: True
            h._reply = lambda code, obj: replies.append((code, obj))
            with mock.patch.object(PT, "is_running", side_effect=lambda nm: zc_seen.append(nm) or run_val), \
                 mock.patch.object(UI.C, "load_app_config", return_value={"zcode_bridge_enabled": False}), \
                 mock.patch.object(UI.C, "zcode_installed", return_value=True):
                h.do_GET()

        _call_zcode_status(True)
        _call_zcode_status(False)
        chk("D5 /api/zcode-status 调 qq_proctree.is_running('ZCode.exe') 且 running 跟随桩变",
            zc_seen == ["ZCode.exe", "ZCode.exe"]
            and len(replies) == 2
            and replies[0][0] == 200 and replies[0][1].get("running") is True
            and replies[1][0] == 200 and replies[1][1].get("running") is False,
            (zc_seen, replies))

    # ======================== S 组：静态 AST 断言 ========================
    zero_files = [
        ("S1", "qq_proctree.py"),
        ("S2", "qq_plugin_sandbox.py"),
        ("S3", "qq_services.py"),
        ("S4", "qq_tts.py"),
        ("S5", "qq_chatimport.py"),
        ("S6", "qq_admin_ui.py"),
    ]
    for code, fname in zero_files:
        fp = SCRIPTS / fname
        if not fp.is_file():
            chk("%s %s 不存在对 taskkill/tasklist 的调用" % (code, fname),
                False, "文件不存在")
        else:
            hits = _find_tool_calls(fp)
            chk("%s %s 不存在对 taskkill/tasklist 的调用" % (code, fname),
                len(hits) == 0, hits)

    agent_hits = _find_tool_calls(SCRIPTS / "qq_bot_agent.py")
    agent_ok = (
        len(agent_hits) == 1
        and any(s.lower() == "taskkill" for s in agent_hits[0][1])
        and any(s.upper() == "/IM" for s in agent_hits[0][1])
        and not any(s.upper() == "/F" for s in agent_hits[0][1])
        and not any("tasklist" in s.lower() for s in agent_hits[0][1])
    )
    chk("S7 qq_bot_agent.py 只剩设备操控优雅关闭 1 处 taskkill /IM（无 /F、无 tasklist）",
        agent_ok, agent_hits)

finally:
    _force_kill_tracked()
    alive_left = [p for p in TRACKED_PIDS if _pid_alive_os(p)]
    chk("Z1 测试产生的子进程全部退出无残留", len(alive_left) == 0, alive_left)

    _close_tmp_log_handlers()
    removed = False
    for _i in range(5):
        try:
            shutil.rmtree(_TMP)
            removed = True
            break
        except OSError:
            time.sleep(0.3)
    chk("Z2 临时目录已删净", removed and not os.path.exists(_TMP), _TMP)

print()
print("共 %d 项：%d 项通过，%d 项失败" % (n_pass + len(fails), n_pass, len(fails)))
sys.exit(1 if fails else 0)
