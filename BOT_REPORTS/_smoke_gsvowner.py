# -*- coding: utf-8 -*-
"""冒烟：语音引擎归属判定按引擎端口占用（Z-2），不再只看本进程句柄。

全离线：QQBOT_DATA_DIR 指到系统临时目录（qq_common 在 import 时读它）；
qq_tts._gsv_port_open（TCP 探测）与 _gsv_port_listener（占用者查询）全程
打桩，qq_proctree.kill_tree 与 subprocess.run / subprocess.Popen 打桩
（不真杀进程、不真跑 powershell、不真连任何端口）；不启动、不停止任何
真实引擎，不碰生产目录与 ~/.zcode-qq-bot。
覆盖（派单四条 + 发回 1）：
  - 路径在引擎 runtime 目录内 → running/ours 真，gsv_stop 按该 PID 结束
  - 路径在目录外 → ours 假，gsv_stop 一律不动（返回原有说明）
  - 端口没人听 → running 假，且不触发占用者查询
  - 取路径失败（空路径）→ ours 假
  - running 为真时 3 秒内连续两次状态查询只查一次占用者（缓存）
  - running 由真变假 → 缓存里的占用者清掉
  - 保活检查那条路径不查占用者、不起任何子进程
  - gsv_start 端口被占不重复启动（开头判断零占用者查询）；runtime 外但
    gsv 目录内不算 ours（钉住「gsv 目录下的 runtime」这个范围）；路径
    大小写/斜杠不敏感。
"""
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

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="qqbot-smoke-gsvowner-"))
os.environ["QQBOT_DATA_DIR"] = str(_TMP / "data")   # 必须在 import qq_common 前
import qq_common as QC  # noqa: E402
import qq_proctree as PT  # noqa: E402
import qq_tts as T  # noqa: E402

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    if cond:
        n_pass += 1
        print("PASS " + name)
    else:
        fails.append(name)
        tail = (" | " + str(extra)) if extra else ""
        print("FAIL " + name + tail)


# 假引擎目录：<tmp>/gsv/runtime/python.exe（文件只是占位，供 dir_ok 判断）
GSV = _TMP / "gsv"
(GSV / "runtime").mkdir(parents=True, exist_ok=True)
(GSV / "runtime" / "python.exe").write_bytes(b"")
(GSV / "api_v2.py").write_bytes(b"")
CFG = {"gsv_dir": str(GSV), "gsv_port": 9880}
IN_PATH = str(GSV / "runtime" / "python.exe")
OUT_PATH = r"C:\Windows\System32\notepad.exe"
NOTE = "外部启动的进程不受管理"


class FakeCompleted:
    def __init__(self, returncode=0):
        self.stdout = b""
        self.stderr = b""
        self.returncode = returncode


def stub_listener(results):
    """_gsv_port_listener 的假身：按调用次序返回 (pid, path)，末项兜底。"""
    state = {"calls": 0}

    def fake(port):
        i = state["calls"]
        state["calls"] += 1
        return results[i] if i < len(results) else results[-1]
    return state, fake


def const_open(value):
    """_gsv_port_open 的假身：恒返回 value（running 的来源），记调用次数。"""
    state = {"calls": 0}

    def fake(port, timeout=0.3):
        state["calls"] += 1
        return value
    return state, fake


def reset_cache():
    T._GSV_OURS_CACHE.clear()


def make_run_guard():
    calls = []

    def fake_run(args, **kwargs):
        calls.append({"args": list(args), "kwargs": kwargs})
        return FakeCompleted(returncode=0)
    return calls, fake_run


def make_kill_guard(ret=None, exc=None):
    """qq_proctree.kill_tree 的假身：记下被结束的 PID，按 ret/exc 返回或抛错。"""
    kt_calls = []

    def fake_kill(pid):
        kt_calls.append(int(pid))
        if exc is not None:
            raise exc
        if ret is None:
            return [int(pid)]
        return list(ret)
    return kt_calls, fake_kill


def patched(open_value, results, guard, kill_guard=None, wait_gone_val=False):
    ostate, ostub = const_open(open_value)
    lstate, lstub = stub_listener(results)
    if kill_guard is None:
        _, kill_guard = make_kill_guard()
    return ostate, lstate, \
        mock.patch.object(T, "_gsv_port_open", ostub), \
        mock.patch.object(T, "_gsv_port_listener", lstub), \
        mock.patch.object(subprocess, "run", side_effect=guard), \
        mock.patch.object(PT, "kill_tree", side_effect=kill_guard), \
        mock.patch.object(PT, "wait_gone", return_value=wait_gone_val)


# --- 场景 A：占用进程可执行文件在引擎 runtime 内 → ours 真，stop 按 PID 结束 ---
calls, guard = make_run_guard()
kt, kguard = make_kill_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH)], guard, kguard)
reset_cache()
with p1, p2, p3, p4, p5:
    st = T.gsv_status(CFG)
chk("A1 端口连得上 → running 真（TCP 探测）；端口取配置值 9880",
    st["running"] is True and st["port"] == 9880, st)
chk("A2 可执行文件在 runtime 内 → ours 真", st["ours"] is True, st)
chk("A3 dir_ok 判定不受影响", st["dir_ok"] is True, st)
chk("A3b running 真时才查占用者（查询恰 1 次，写入缓存）",
    lstate["calls"] == 1 and ostate["calls"] == 1,
    (lstate["calls"], ostate["calls"]))
calls, guard = make_run_guard()
kt, kguard = make_kill_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH), (0, "")], guard, kguard)
reset_cache()
with p1, p2, p3, p4, p5:
    r = T.gsv_stop(CFG)
chk("A4 stop：返回 ok 真、stopped 真", r.get("ok") is True and r.get("stopped") is True, r)
chk("A5 stop：按 PID 结束（qq_proctree.kill_tree(4242)），不按映像名",
    kt == [4242], kt)
chk("A6 stop：不走外部子进程（零 subprocess.run）",
    calls == [], calls)
chk("A7 stop：占用者查询共 2 次（结束前 1 次 + 等端口释放 1 次）",
    lstate["calls"] == 2, lstate["calls"])

# --- 场景 B：可执行文件在目录外 → ours 假，stop 一律不动 ---
calls, guard = make_run_guard()
kt, kguard = make_kill_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, OUT_PATH)], guard, kguard)
reset_cache()
with p1, p2, p3, p4, p5:
    st = T.gsv_status(CFG)
chk("B1 路径在引擎目录外 → running 真、ours 假",
    st["running"] is True and st["ours"] is False, st)
calls, guard = make_run_guard()
kt, kguard = make_kill_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, OUT_PATH)], guard, kguard)
reset_cache()
with p1, p2, p3, p4, p5:
    r = T.gsv_stop(CFG)
chk("B2 stop：目录外不动（无 kill_tree、无子进程、返回原说明、不谎报 stopped）",
    not kt and not calls and r.get("ok") is True and r.get("stopped") is False
    and NOTE in str(r.get("note")), (r, kt, calls))
chk("B3 stop：只查 1 次占用者（没进等待循环）", lstate["calls"] == 1, lstate["calls"])

# --- 场景 C：端口没人听 → running 假，不查占用者，stop 无事可做 ---
calls, guard = make_run_guard()
kt, kguard = make_kill_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(False, [(0, "")], guard, kguard)
reset_cache()
with p1, p2, p3, p4, p5:
    st = T.gsv_status(CFG)
chk("C1 端口没人听 → running 假、ours 假",
    st["running"] is False and st["ours"] is False, st)
chk("C1b running 为假 → 不查占用者（零 listener 调用），缓存被清",
    lstate["calls"] == 0 and 9880 not in T._GSV_OURS_CACHE,
    (lstate["calls"], dict(T._GSV_OURS_CACHE)))
calls, guard = make_run_guard()
kt, kguard = make_kill_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(False, [(0, "")], guard, kguard)
reset_cache()
with p1, p2, p3, p4, p5:
    r = T.gsv_stop(CFG)
chk("C2 stop：无监听则不动（无 kill_tree、无子进程、返回原说明）",
    not kt and not calls and r.get("stopped") is False and NOTE in str(r.get("note")),
    (r, kt, calls))

# --- 场景 D：取路径失败（空路径）→ ours 假，stop 不动 ---
calls, guard = make_run_guard()
kt, kguard = make_kill_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, "")], guard, kguard)
reset_cache()
with p1, p2, p3, p4, p5:
    st = T.gsv_status(CFG)
chk("D1 取路径失败 → running 真、ours 假（拿不准就当不是自己的）",
    st["running"] is True and st["ours"] is False, st)
calls, guard = make_run_guard()
kt, kguard = make_kill_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, "")], guard, kguard)
reset_cache()
with p1, p2, p3, p4, p5:
    r = T.gsv_stop(CFG)
chk("D2 取路径失败 stop 不动", not kt and not calls and r.get("stopped") is False
    and NOTE in str(r.get("note")), (r, kt, calls))

# --- 场景 E：runtime 外但 gsv 目录内 → 仍不算 ours（范围=gsv 目录下的 runtime） ---
calls, guard = make_run_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, str(GSV / "python.exe"))], guard)
reset_cache()
with p1, p2, p3, p4, p5:
    st = T.gsv_status(CFG)
chk("E1 gsv 目录内但不在 runtime 下 → ours 假", st["ours"] is False, st)

# --- 场景 F：路径比较大小写/斜杠不敏感（Windows 路径事实） ---
calls, guard = make_run_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, str(GSV / "runtime" / "PYTHON.EXE"))], guard)
reset_cache()
with p1, p2, p3, p4, p5:
    st = T.gsv_status(CFG)
chk("F1 路径大小写不同仍判 ours 真", st["ours"] is True, st)
calls, guard = make_run_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH.replace("\\", "/"))], guard)
reset_cache()
with p1, p2, p3, p4, p5:
    st = T.gsv_status(CFG)
chk("F2 正斜杠路径仍判 ours 真", st["ours"] is True, st)

# --- 场景 G：端口被占 → gsv_start 不重复启动，开头判断零占用者查询 ---
def boom(*a, **k):
    raise AssertionError("端口被占还尝试启动引擎")


calls, guard = make_run_guard()
kt, kguard = make_kill_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH)], guard, kguard)
reset_cache()
with p1, p2, p3, p4, p5, mock.patch.object(subprocess, "Popen", boom):
    r = T.gsv_start(CFG)
chk("G1 端口被占 → gsv_start 返回 already，不启动新引擎",
    r.get("ok") is True and r.get("already") is True
    and r.get("running") is True, r)
chk("G2 start 开头只要 running（零占用者查询、零子进程/kill_tree）",
    lstate["calls"] == 0 and calls == [] and kt == [],
    (lstate["calls"], calls, kt))

# --- 场景 H：running 真 → 3 秒内连续两次状态查询只查一次占用者（缓存） ---
calls, guard = make_run_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH)], guard)
reset_cache()
with p1, p2, p3, p4, p5:
    st1 = T.gsv_status(CFG)
    st2 = T.gsv_status(CFG)
chk("H1 两次状态查询只触发一次占用者查询（3 秒缓存命中）",
    lstate["calls"] == 1, lstate["calls"])
chk("H2 两次 ours 都为真且与缓存一致",
    st1["ours"] is True and st2["ours"] is True, (st1["ours"], st2["ours"]))

# --- 场景 I：running 由真变假 → 缓存里的占用者清掉 ---
calls, guard = make_run_guard()
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH)], guard)
reset_cache()
with p1, p2, p3, p4, p5:
    st1 = T.gsv_status(CFG)
chk("I1 预置：running 真，缓存已写入", st1["ours"] is True
    and 9880 in T._GSV_OURS_CACHE, dict(T._GSV_OURS_CACHE))
ostate, lstate, p1, p2, p3, p4, p5 = patched(False, [(4242, IN_PATH)], guard)
with p1, p2, p3, p4, p5:
    st2 = T.gsv_status(CFG)
chk("I2 running 变假 → ours 假且缓存 pid 项已清",
    st2["running"] is False and st2["ours"] is False
    and 9880 not in T._GSV_OURS_CACHE,
    (st2, dict(T._GSV_OURS_CACHE)))

# --- 场景 J：保活检查不查占用者、不起任何子进程 ---
calls, guard = make_run_guard()
kt, kguard = make_kill_guard()
ostate, ostub = const_open(True)
lstate, lstub = stub_listener([(4242, IN_PATH)])
reset_cache()
T._GSV_KEEPALIVE.clear()
T._GSV_KEEPALIVE["last"] = time.time() - 400   # 超过 5 分钟保活窗口


def popen_boom(*a, **k):
    raise AssertionError("保活路径不应启动进程")


try:
    with mock.patch.object(T, "_gsv_port_open", ostub), \
         mock.patch.object(T, "_gsv_port_listener", lstub), \
         mock.patch.object(subprocess, "run", side_effect=guard), \
         mock.patch.object(PT, "kill_tree", side_effect=kguard), \
         mock.patch.object(subprocess, "Popen", popen_boom):
        T.gsv_keepalive_tick(CFG)   # CFG 无参考音频：走到状态判断后自然收尾
    chk("J1 保活：只要 running，零占用者查询", lstate["calls"] == 0,
        lstate["calls"])
    chk("J2 保活：全程零子进程调用（也不调 kill_tree）",
        calls == [] and kt == [], (calls, kt))
finally:
    T._GSV_KEEPALIVE.clear()

# --- 场景 K/L/M/N（T1-R1：qq_proctree.kill_tree + 根未结束立刻报失败） ---
calls, guard = make_run_guard()
kt, kguard = make_kill_guard(ret=[4243, 4242])
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH), (0, "")], guard, kguard)
reset_cache()
with p1, p2, p3, p4, p5:
    r = T.gsv_stop(CFG)
chk("K1 kill_tree 成功（含后代）→ ok/stopped 真、fallback 键保留且为假、只调一次",
    r.get("ok") is True and r.get("stopped") is True
    and "fallback" in r and r.get("fallback") is False
    and kt == [4242] and calls == [],
    (r, kt, calls))

calls, guard = make_run_guard()
kt, kguard = make_kill_guard(ret=[])
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH)], guard, kguard, wait_gone_val=False)
reset_cache()
with p1, p2, p3, p4, p5:
    r = T.gsv_stop(CFG)
chk("L1 kill_tree 失败（空列表且根仍在）→ ok/stopped 假、带原错误文案、只试一次不进等待循环",
    r.get("ok") is False and r.get("stopped") is False
    and "结束引擎进程（PID 4242）失败" in str(r.get("error"))
    and kt == [4242] and lstate["calls"] == 1,
    (r, kt, lstate["calls"]))

calls, guard = make_run_guard()
kt, kguard = make_kill_guard(exc=RuntimeError("boom"))
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH)], guard, kguard, wait_gone_val=False)
reset_cache()
with p1, p2, p3, p4, p5:
    r = T.gsv_stop(CFG)
chk("M1 kill_tree 异常且根仍在 → ok/stopped 假、带原错误文案、不进等待循环",
    r.get("ok") is False and r.get("stopped") is False
    and "结束引擎进程（PID 4242）失败" in str(r.get("error"))
    and kt == [4242] and lstate["calls"] == 1,
    (r, kt, lstate["calls"]))

# N1（审查 F3 复现）：kill_tree 只杀了子进程 4243、没杀根 4242 且根还活着 → 立刻报失败不进端口等待循环
#     审查第二轮补：失败路径不该清占用者缓存——先预置一条，事后必须还在
calls, guard = make_run_guard()
kt, kguard = make_kill_guard(ret=[4243])
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH), (4242, IN_PATH)], guard, kguard, wait_gone_val=False)
reset_cache()
T._GSV_OURS_CACHE[9880] = (100.0, 4242, IN_PATH)
with p1, p2, p3, p4, p5:
    r = T.gsv_stop(CFG)
chk("N1 kill_tree 只杀子未杀根且根仍在 → 立刻回「结束引擎进程失败」、不进等端口循环",
    r.get("ok") is False and r.get("stopped") is False
    and "结束引擎进程（PID 4242）失败" in str(r.get("error"))
    and kt == [4242] and lstate["calls"] == 1,
    (r, kt, lstate["calls"]))
chk("N1b 停不下来时不清占用者缓存（预置的那条事后还在）",
    T._GSV_OURS_CACHE.get(9880) == (100.0, 4242, IN_PATH), T._GSV_OURS_CACHE)

# N2：等端口释放循环超时后复查 wait_gone(pid, 0)：根仍在→报结束失败；根真死了→报端口仍被占用
t_seq1 = iter([100.0, 100.5, 111.0])
calls, guard = make_run_guard()
kt, kguard = make_kill_guard(ret=[4242])
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH)], guard, kguard, wait_gone_val=False)
reset_cache()
with p1, p2, p3, p4, p5, \
     mock.patch.object(T.time, "time", side_effect=lambda: next(t_seq1, 120.0)), \
     mock.patch.object(T.time, "sleep", lambda _s: None):
    r_still = T.gsv_stop(CFG)

t_seq2 = iter([100.0, 100.5, 111.0])
calls, guard = make_run_guard()
kt, kguard = make_kill_guard(ret=[4242])
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH)], guard, kguard, wait_gone_val=True)
reset_cache()
with p1, p2, p3, p4, p5, \
     mock.patch.object(T.time, "time", side_effect=lambda: next(t_seq2, 120.0)), \
     mock.patch.object(T.time, "sleep", lambda _s: None):
    r_port = T.gsv_stop(CFG)
chk("N2 端口等待超时后复查 wait_gone：根仍在报「结束失败」、根已退报「端口仍被占用」",
    r_still.get("ok") is False and "结束引擎进程（PID 4242）失败" in str(r_still.get("error"))
    and r_port.get("ok") is False and "端口 9880 仍被占用" in str(r_port.get("error")),
    (r_still, r_port))

# N3：调 kill_tree 时根恰好已自行退出（hit=[] 但 wait_gone(pid, 0)=True）且端口释放 → 成功
#     （N1b 的另一半：真去停、走完了，缓存的占用者要作废）
calls, guard = make_run_guard()
kt, kguard = make_kill_guard(ret=[])
ostate, lstate, p1, p2, p3, p4, p5 = patched(True, [(4242, IN_PATH), (0, "")], guard, kguard, wait_gone_val=True)
reset_cache()
T._GSV_OURS_CACHE[9880] = (100.0, 4242, IN_PATH)
with p1, p2, p3, p4, p5:
    r_gone = T.gsv_stop(CFG)
chk("N3 kill_tree 时根已自退（hit=[] 但 wait_gone=True）且端口释放 → ok/stopped 真、fallback 假",
    r_gone.get("ok") is True and r_gone.get("stopped") is True
    and r_gone.get("fallback") is False, r_gone)
chk("N3b 停下来之后清掉占用者缓存（引擎已停，缓存的占用者作废）",
    9880 not in T._GSV_OURS_CACHE, T._GSV_OURS_CACHE)

# --- 清理：只删本脚本建的前缀临时目录 ---
for _i in range(3):          # Windows 上刚写完的文件可能被杀软短暂锁住
    try:
        shutil.rmtree(_TMP)
        break
    except OSError:
        time.sleep(1.0)
else:
    print("清理临时目录失败（残留 %s）" % _TMP)
print()
print("%d 项通过，%d 项失败" % (n_pass, len(fails)))
sys.exit(1 if fails else 0)
