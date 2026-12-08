# -*- coding: utf-8 -*-
"""冒烟：审计 B15——停止 LLOneBot 不再依赖 wmic。

全离线：QQBOT_DATA_DIR 指到系统临时目录（qq_common 在 import 时读它）；
subprocess.run / subprocess.Popen 与 qq_proctree.stop_tree 全程
打桩，不真跑 powershell / wmic / 杀进程；不连任何端口、不启停任何生产
进程、不碰生产目录。
覆盖：Popen 在手直接结束（不走 CIM）、Popen 在手失败时的三种日志并落 CIM
扫尾、Popen 不在时 PowerShell 参数列表形状（固定脚本常量、无外部输入、
shell=False）、样例输出解析出 PID 后逐个 stop_tree(pid, 5)（多 PID 逐个
处理、指纹不中不放行、父+子被连带带走也算结束）、PowerShell 缺失/超时
不杀并记 LLONEBOT_STOP_FAIL、没筛到/输出解析失败也不杀、句柄已退出落
CIM 扫尾、stop_tree 整棵树共享超时、start_llonebot 记录拉起句柄且启动
命令保持原逻辑。"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "plugins" / "qq-bot" / "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="qqbot-smoke-llobstop-"))
os.environ["QQBOT_DATA_DIR"] = str(_TMP / "data")   # 必须在 import qq_common 前
import qq_common as QC  # noqa: E402
import qq_proctree as PT  # noqa: E402
import qq_services as S  # noqa: E402

fails = []
n_pass = 0
ps_scripts = []          # 全程见过的 PowerShell 脚本文本（钉「固定无外部输入」）


def chk(name, cond):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name)
    if cond:
        n_pass += 1
    else:
        fails.append(name)


def llob_cfg(name):
    d = _TMP / name
    d.mkdir(parents=True, exist_ok=True)
    return {"llonebot_dir": str(d), "llonebot_ws_port": 3002}


def log_text():
    p = pathlib.Path(QC.DATA_DIR) / "logs" / "llonebot.log"
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


class FakeCompleted:
    def __init__(self, stdout=b"", returncode=0):
        self.stdout = stdout
        self.stderr = b""
        self.returncode = returncode


class FakeProc:
    def __init__(self, pid, returncode=None):
        self.pid = pid
        self.returncode = returncode

    def poll(self):
        return self.returncode


def make_runner(ps_stdout=b"", ps_exc=None):
    calls = []

    def fake_run(args, **kwargs):
        calls.append({"args": list(args), "kwargs": kwargs})
        head = args[0] if args else ""
        if head == "powershell":
            ps_scripts.append(args[4] if len(args) > 4 else None)
            if ps_exc is not None:
                raise ps_exc
            return FakeCompleted(stdout=ps_stdout)
        raise AssertionError("意外的进程调用：%r" % (args,))

    return calls, fake_run


def make_pt_stubs(ret=None, per_pid=None):
    """打桩 qq_proctree.stop_tree，记录每次 (pid, timeout) 调用。"""
    st_calls = []

    def fake_stop_tree(pid, timeout):
        p = int(pid)
        st_calls.append((p, timeout))
        if per_pid is not None and p in per_pid:
            return per_pid[p]
        if ret is not None:
            return ret
        return ([p], [])

    return st_calls, fake_stop_tree


# --- 场景 A：Popen 在手 → 直接 stop_tree(4242, 5)，不走 CIM ---
cfgA = llob_cfg("a")
S._LLOB_PROC = FakeProc(pid=4242, returncode=None)
calls, runner = make_runner()
stA, fstA = make_pt_stubs()
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstA):
    msgA = S.stop_llonebot(cfgA)
psA = [c for c in calls if c["args"] and c["args"][0] == "powershell"]
chk("A1 只调一次 stop_tree，不查 CIM", len(stA) == 1 and not psA)
chk("A2 参数为 stop_tree(4242, 5)", stA == [(4242, 5)])
chk("A3 全程零外部子进程调用", calls == [])
chk("A4 返回成功文案", "已停止" in str(msgA) and "失败" not in str(msgA))
chk("A5 句柄用后清空", S._LLOB_PROC is None)

# --- 场景 B：Popen 不在 → PowerShell 参数形状 + 解析 PID + 逐个 stop_tree ---
cfgB = llob_cfg("b")
base_b = str(cfgB["llonebot_dir"])
sample = json.dumps([
    {"ProcessId": 111, "CommandLine": "node D:\\other\\app.js",
     "ExecutablePath": "C:\\Program Files\\nodejs\\node.exe"},
    {"ProcessId": 222,
     "CommandLine": 'node "%s\\dist\\llbot.js" --port 3002' % base_b,
     "ExecutablePath": "C:\\Program Files\\nodejs\\node.exe"},
    {"ProcessId": 333, "CommandLine": "",
     "ExecutablePath": base_b + "\\node.exe"},
    {"ProcessId": 444, "CommandLine": "node C:\\else\\llonebot\\run.js",
     "ExecutablePath": "C:\\n\\node.exe"},
], ensure_ascii=True).encode("ascii")
calls, runner = make_runner(ps_stdout=sample)
stB, fstB = make_pt_stubs()
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstB):
    msgB = S.stop_llonebot(cfgB)
psB = [c for c in calls if c["args"] and c["args"][0] == "powershell"]
chk("B1 powershell 为参数列表且带 -NoProfile -NonInteractive -Command",
    len(psB) == 1 and psB[0]["args"][:4] ==
    ["powershell", "-NoProfile", "-NonInteractive", "-Command"])
chk("B2 脚本=固定常量，不含外部输入（目录指纹未拼进脚本）",
    psB and psB[0]["args"][4] == S._LLOB_PS_QUERY
    and base_b not in psB[0]["args"][4])
chk("B3 shell=False", all(c["kwargs"].get("shell") is False for c in calls))
chk("B4 只对指纹命中的 PID（222/333/444）执行 stop_tree，放过无关 111",
    sorted(p for p, _t in stB) == [222, 333, 444])
chk("B5 每个 PID 都走 stop_tree(pid, 5)",
    sorted(stB) == [(222, 5), (333, 5), (444, 5)])
chk("B6 多 PID 逐个处理且返回成功文案",
    len(stB) == 3 and "已停止（3 个进程）" in str(msgB) and "失败" not in str(msgB))

# --- 场景 C：PS 只筛到一个时输出裸对象（非数组）也要能解析 ---
cfgC = llob_cfg("c")
single = json.dumps({"ProcessId": 555,
                     "CommandLine": 'node "%s\\dist\\llbot.js"'
                                    % cfgC["llonebot_dir"],
                     "ExecutablePath": ""},
                    ensure_ascii=True).encode("ascii")
calls, runner = make_runner(ps_stdout=single)
stC, fstC = make_pt_stubs()
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstC):
    msgC = S.stop_llonebot(cfgC)
chk("C1 裸对象输出解析出 PID 并结束",
    stC == [(555, 5)] and "已停止" in str(msgC))

# --- 场景 D：PowerShell 不可用（FileNotFoundError）→ 不杀 + 记日志 + 返回失败 ---
cfgD = llob_cfg("d")
calls, runner = make_runner(
    ps_exc=FileNotFoundError(2, "系统找不到指定的文件。"))
stD, fstD = make_pt_stubs()
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstD):
    msgD = S.stop_llonebot(cfgD)
logD = log_text()
chk("D1 不调用 stop_tree", not stD)
chk("D2 记 LLONEBOT_STOP_FAIL 日志",
    "LLONEBOT_STOP_FAIL" in logD and "PowerShell 不可用" in logD)
chk("D3 返回失败文案", "失败" in str(msgD))

# --- 场景 E：PowerShell 查询超时 → 同样不杀 + 记日志 + 返回失败 ---
cfgE = llob_cfg("e")
calls, runner = make_runner(
    ps_exc=subprocess.TimeoutExpired(cmd="powershell", timeout=10))
stE, fstE = make_pt_stubs()
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstE):
    msgE = S.stop_llonebot(cfgE)
logE = log_text()
chk("E1 超时不调用 stop_tree", not stE)
chk("E2 记 LLONEBOT_STOP_FAIL 超时原因",
    "LLONEBOT_STOP_FAIL" in logE and "超时" in logE)
chk("E3 返回失败文案", "失败" in str(msgE))

# --- 场景 F：筛到 0 个 PID → 不杀，记日志说明原因，不装作已停止 ---
cfgF = llob_cfg("f")
calls, runner = make_runner(ps_stdout=b"[null]")
stF, fstF = make_pt_stubs()
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstF):
    msgF = S.stop_llonebot(cfgF)
logF = log_text()
chk("F1 没筛到不调用 stop_tree", not stF)
chk("F2 记日志说明原因（含安装目录）",
    "LLONEBOT_STOP_FAIL" in logF and "未筛到" in logF
    and str(cfgF["llonebot_dir"]) in logF)
chk("F3 不谎报已停止", "已停止" not in str(msgF) and "未发现" in str(msgF))

# --- 场景 G：输出解析失败（非 JSON）→ 不杀 + 记日志 + 返回失败 ---
cfgG = llob_cfg("g")
calls, runner = make_runner(ps_stdout=b"NOT_JSON")
stG, fstG = make_pt_stubs()
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstG):
    msgG = S.stop_llonebot(cfgG)
logG = log_text()
chk("G1 输出异常不调用 stop_tree", not stG)
chk("G2 记 LLONEBOT_STOP_FAIL 解析失败",
    "LLONEBOT_STOP_FAIL" in logG and "解析" in logG)
chk("G3 返回失败文案", "失败" in str(msgG))

# --- 场景 H：start_llonebot 记录拉起句柄，启动命令保持原逻辑 ---
cfgH = llob_cfg("h")
h_dir = pathlib.Path(cfgH["llonebot_dir"])
(h_dir / "dist").mkdir(parents=True, exist_ok=True)
(h_dir / "dist" / "llbot.js").write_bytes(b"")
(h_dir / "node.exe").write_bytes(b"")
captured = {}


class FakePopen:
    def __init__(self, args, **kwargs):
        captured["args"] = list(args)
        kw = dict(kwargs)
        if hasattr(kw.get("stdout"), "name"):
            # 只留文件名：钉住文件对象会让日志句柄漏到进程结束，rmtree 失败
            kw["stdout"] = kw["stdout"].name
        captured["kwargs"] = kw
        self.pid = 9999
        self.returncode = None

    def poll(self):
        return None


with mock.patch.object(S.subprocess, "Popen", FakePopen):
    okH, _msgH = S.start_llonebot(cfgH)
chk("H1 启动成功且句柄被记录", okH and isinstance(S._LLOB_PROC, FakePopen))
chk("H2 启动命令保持原逻辑（自带 node + dist/llbot.js 入口）",
    captured["args"][0] == str(h_dir / "node.exe")
    and captured["args"][1] == str(h_dir / "dist" / "llbot.js"))
chk("H3 cwd=安装目录，CREATE_NO_WINDOW 保持",
    captured["kwargs"]["cwd"] == str(h_dir)
    and captured["kwargs"]["creationflags"] == S.CREATE_NO_WINDOW)

# --- 场景 I：句柄在手但进程已退出 → 落 CIM 扫尾 ---
cfgI = llob_cfg("i")
S._LLOB_PROC = FakeProc(pid=777, returncode=1)
calls, runner = make_runner(ps_stdout=b"[null]")
stI, fstI = make_pt_stubs()
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstI):
    msgI = S.stop_llonebot(cfgI)
heads = [c["args"][0] for c in calls]
chk("I1 已退出的句柄不直接杀，落 CIM 扫尾",
    heads == ["powershell"] and not stI and "未发现" in str(msgI))
chk("I2 句柄清空", S._LLOB_PROC is None)

# --- 场景 J：CIM 扫尾三种失败（根未发信号 / 根超时 / 子进程还在）→ 记不含工具名日志 ---
cfgJ = llob_cfg("j")
singleJ = json.dumps({"ProcessId": 666,
                      "CommandLine": 'node "%s\\dist\\llbot.js"'
                                     % cfgJ["llonebot_dir"],
                      "ExecutablePath": ""},
                     ensure_ascii=True).encode("ascii")
calls, runner = make_runner(ps_stdout=singleJ)
stJ1, fstJ1 = make_pt_stubs(ret=([], [666]))
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstJ1):
    msgJ1 = S.stop_llonebot(cfgJ)
logJ1 = log_text()
chk("J1 CIM 根未发出信号 → 返回失败文案、记日志且不提工具名",
    "失败" in str(msgJ1) and "结束进程 666 失败" in logJ1
    and "taskkill" not in logJ1.lower() and "taskkill" not in str(msgJ1).lower())

calls, runner = make_runner(ps_stdout=singleJ)
stJ2, fstJ2 = make_pt_stubs(ret=([666], [666]))
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstJ2):
    msgJ2 = S.stop_llonebot(cfgJ)
logJ2 = log_text()
chk("J2 CIM 根超时未退 → 返回失败文案、记超时日志且不提工具名",
    "失败" in str(msgJ2) and stJ2 == [(666, 5)]
    and "结束进程 666 失败（等待退出超时）" in logJ2
    and "taskkill" not in logJ2.lower())

calls, runner = make_runner(ps_stdout=singleJ)
stJ3, fstJ3 = make_pt_stubs(ret=([666], [667]))
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstJ3):
    msgJ3 = S.stop_llonebot(cfgJ)
logJ3 = log_text()
chk("J3 CIM 根已退但子进程仍在 → 返回失败文案、记子进程失败日志且不提工具名",
    "失败" in str(msgJ3)
    and "结束进程 666 的子进程失败（1 个到最后仍在运行）" in logJ3
    and "taskkill" not in logJ3.lower())

# --- 场景 K：Popen 在手处的三种失败日志 + 落 CIM 扫尾 ---
cfgK = llob_cfg("k")

S._LLOB_PROC = FakeProc(pid=4242, returncode=None)
calls, runner = make_runner(ps_stdout=b"[null]")
stK1, fstK1 = make_pt_stubs(ret=([], [4242]))
before_k1 = len(log_text())
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstK1):
    S.stop_llonebot(cfgK)
add_k1 = log_text()[before_k1:]
chk("K1 Popen 在手根未发信号 → 记「结束进程 4242 失败」并落 CIM 扫尾",
    stK1 == [(4242, 5)] and any(c["args"][0] == "powershell" for c in calls)
    and "结束进程 4242 失败" in add_k1 and "等待退出超时" not in add_k1
    and "taskkill" not in add_k1.lower())

S._LLOB_PROC = FakeProc(pid=4242, returncode=None)
calls, runner = make_runner(ps_stdout=b"[null]")
stK2, fstK2 = make_pt_stubs(ret=([4242], [4242]))
before_k2 = len(log_text())
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstK2):
    S.stop_llonebot(cfgK)
add_k2 = log_text()[before_k2:]
chk("K2 Popen 在手根发出信号但超时 → 记「等待退出超时」并落 CIM 扫尾",
    stK2 == [(4242, 5)] and any(c["args"][0] == "powershell" for c in calls)
    and "结束进程 4242 失败（等待退出超时）" in add_k2
    and "taskkill" not in add_k2.lower())

S._LLOB_PROC = FakeProc(pid=4242, returncode=None)
calls, runner = make_runner(ps_stdout=b"[null]")
stK3, fstK3 = make_pt_stubs(ret=([4242], [4243, 4244]))
before_k3 = len(log_text())
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstK3):
    S.stop_llonebot(cfgK)
add_k3 = log_text()[before_k3:]
chk("K3 Popen 在手子进程仍在 → 记「子进程失败（2 个到最后仍在运行）」并落 CIM 扫尾",
    stK3 == [(4242, 5)] and any(c["args"][0] == "powershell" for c in calls)
    and "结束进程 4242 的子进程失败（2 个到最后仍在运行）" in add_k3
    and "taskkill" not in add_k3.lower())

# --- 场景 L：审查 F5（父+子同被指纹筛出，被连带带走也算结束）+ 整棵树共享超时 ---
cfgL = llob_cfg("l")
pair_l = json.dumps([
    {"ProcessId": 8001, "CommandLine": 'node "%s\\dist\\llbot.js"' % cfgL["llonebot_dir"],
     "ExecutablePath": ""},
    {"ProcessId": 8002, "CommandLine": 'node "%s\\dist\\child.js"' % cfgL["llonebot_dir"],
     "ExecutablePath": ""},
], ensure_ascii=True).encode("ascii")
calls, runner = make_runner(ps_stdout=pair_l)
stL, fstL = make_pt_stubs(per_pid={8001: ([8002, 8001], []), 8002: ([], [])})
with mock.patch.object(S.subprocess, "run", side_effect=runner), \
     mock.patch.object(PT, "stop_tree", side_effect=fstL):
    msgL = S.stop_llonebot(cfgL)
chk("L1 指纹筛出父+子、子已被连带带走（hit=[], still=[]）→ 2 个都算结束，不误报失败",
    stL == [(8001, 5), (8002, 5)]
    and msgL == "LLOneBot 已停止（2 个进程）")

with mock.patch.object(PT, "list_tree",
                       return_value=[(9001, 1.0), (9002, 1.1), (9003, 1.2)]), \
     mock.patch.object(PT, "kill_tree", return_value=[]), \
     mock.patch.object(PT, "_proc_alive", return_value=True):
    t0_l2 = time.monotonic()
    _h_l2, still_l2 = PT.stop_tree(9001, 0.25)
    dt_l2 = time.monotonic() - t0_l2
chk("L2 stop_tree 整棵树共用 timeout（3 个卡住节点总耗时 < 0.55s，非各等 0.25s）",
    still_l2 == [9001, 9002, 9003] and 0.20 <= dt_l2 < 0.55)

# --- 全局不变量 ---
import inspect  # noqa: E402
src = inspect.getsource(S.stop_llonebot) + inspect.getsource(
    S._llonebot_fingerprint_pids) + inspect.getsource(S._log_stop_tree_fail)
chk("Y1 停止逻辑不再调用 wmic/taskkill、不用 shell=True",
    '"wmic"' not in src and "'wmic'" not in src
    and "taskkill" not in src.lower()
    and "shell=True" not in src)
chk("Y2 全程 PowerShell 脚本唯一且等于固定常量",
    ps_scripts and set(ps_scripts) == {S._LLOB_PS_QUERY})

# --- 清理：只删本脚本建的前缀临时目录；句柄不得残留 ---
chk("Z1 测试结束句柄不残留", S._LLOB_PROC is None)
for _i in range(3):          # Windows 上刚写完的文件可能被杀软短暂锁住
    try:
        shutil.rmtree(_TMP)
        break
    except OSError as _e:
        if _i == 2:
            print("清理临时目录失败（残留 %s）：%r" % (_TMP, _e))
print()
print("%d 项通过，%d 项失败" % (n_pass, len(fails)))
sys.exit(1 if fails else 0)
