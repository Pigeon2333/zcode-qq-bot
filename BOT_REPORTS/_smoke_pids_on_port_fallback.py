# -*- coding: utf-8 -*-
"""冒烟：按端口查监听进程的 netstat 兜底不许读崩（qq_services.pids_on_port）。

来由（2026-12-19 全套回归查出）：pids_on_port 先走 PowerShell 的 Get-NetTCPConnection
（超时 12 秒），查不到再退回 netstat -ano。这台机器的 PowerShell 冷启动实测 9 秒、
机器忙时超过 12 秒，于是走到 netstat；netstat 的输出是系统编码（中文 Windows 上是
GBK，头一行「活动连接」），而子进程文本读取没写 errors——在 UTF-8 模式
（环境变量 PYTHONUTF8=1）下读线程按 UTF-8 解码直接抛 UnicodeDecodeError、拿回的
stdout 是 None，兜底等于没兜：查询结果成了空，identify 与「已在运行」的判断跟着错。

钉住的不变量：
  - PowerShell 路径：只收正整数、去重、保持顺序；
  - netstat 兜底：GBK 表头读不崩，认出「监听这个端口」的进程；别的端口的 LISTENING
    行、这个端口的非 LISTENING 行都不算；同一个进程号出现多次只算一个；
  - netstat 不存在（FileNotFoundError）时回空列表、不抛；
  - 两处子进程文本读取都写明 errors="replace"（静态核对）。

隔离：QQBOT_DATA_DIR 在 import 被测模块前指到一次性临时目录（名字带
qqbot_pidsfb_iso_）；不起任何组件进程、不绑定任何端口（端口只当数字用）、
启停函数全部打桩；全离线零外联。
用法：
  python BOT_REPORTS/_smoke_pids_on_port_fallback.py [--scripts <被测 scripts 目录>]
"""
import argparse
import ast
import os
import shutil
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测的 scripts 目录（仓库当前版或任意导出副本）")
args = ap.parse_args()

sys.dont_write_bytecode = True
SCRIPTS = os.path.abspath(args.scripts)
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 硬性前置 ③：数据目录隔离（必须在 import 被测模块前生效：DATA_DIR 在 import 时定死）
_TMP = tempfile.mkdtemp(prefix="qqbot_pidsfb_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_services as S  # noqa: E402

_PROD = os.path.join(os.path.expanduser("~"), ".zcode-qq-bot")
assert os.path.realpath(C.DATA_DIR) == os.path.realpath(_TMP), "数据目录不是这次的临时目录"
assert not os.path.realpath(C.DATA_DIR).startswith(os.path.realpath(_PROD) + os.sep), \
    "数据目录在生产目录下"

# 硬性前置 ②：启停函数全部打桩（这个冒烟一个都不该调到）
_BANNED_CALLS = []


def _ban(name):
    def _f(*_a, **_k):
        _BANNED_CALLS.append(name)
        raise AssertionError("不该调到 %s" % name)
    return _f


for _name in ("power_on", "power_off", "ensure_daemon", "ensure_agent", "ensure_ui",
              "start_daemon", "start_agent", "start_ui", "_spawn", "stop_napcat",
              "stop_llonebot", "stop_daemon", "stop_agent", "stop_ui", "_wd_recover"):
    if hasattr(S, _name):
        setattr(S, _name, _ban(_name))

# 硬性前置 ①：用到的端口号（只当数字、不绑定）都不是生产端口
PORT = 54321
PID = 4242
BAN_PORTS = (3001, 3002, 39763, 39764, 39765, 6099, 9880)
assert PORT not in BAN_PORTS and PORT + 1 not in BAN_PORTS

n_pass = 0
fails = []


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)[:220]) if (extra and not cond) else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)
    return cond


def guarded(caseid, fn):
    try:
        fn()
    except Exception as e:
        chk(caseid + "-error 用例执行抛异常", False, repr(e)[:200])


# netstat 在中文 Windows 上的头两行（系统编码＝GBK）；下面几行数据全是 ASCII
_HEADER = ("\r\n活动连接\r\n\r\n  协议  本地地址          外部地址               "
           "状态           PID\r\n").encode("gbk")
_REAL_RUN = subprocess.run
_PAYLOAD = os.path.join(_TMP, "netstat_payload.bin")


def _fake_run(argv, **kw):
    """subprocess.run 的替身：只拦 netstat 那一条，换成真子进程把预制字节原样写到
    stdout（读取方式、解码报错都走产品代码自己的那套参数）；其余调用原样放行。"""
    if list(argv)[:1] != ["netstat"]:
        return _REAL_RUN(argv, **kw)
    return _REAL_RUN(
        [sys.executable, "-c",
         "import sys;sys.stdout.buffer.write(open(sys.argv[1],'rb').read())", _PAYLOAD],
        **kw)


def _line(port, state, pid, remote="0.0.0.0:0"):
    return ("  TCP    127.0.0.1:%d         %-21s %-14s %d\r\n"
            % (port, remote, state, pid)).encode("ascii")


def _with_stubs(ps_lines, run, fn):
    """临时换掉 PowerShell 慢查询与 subprocess.run，跑完 fn 后原样恢复。"""
    o_ps, o_run = S._ps_lines, S.subprocess.run
    S._ps_lines = ps_lines
    S.subprocess.run = run
    try:
        return fn()
    finally:
        S._ps_lines, S.subprocess.run = o_ps, o_run


def case_fast_path():
    got = _with_stubs(lambda script, timeout=15: ["4242", "4242", "abc", "", "0", "777"],
                      _fake_run, lambda: S.pids_on_port(PORT))
    chk("F1 PowerShell 路径：只收正整数、去重、保持顺序", got == [PID, 777], got)


def case_fallback_gbk():
    payload = (_HEADER + _line(PORT, "LISTENING", PID)
               + _line(PORT + 1, "LISTENING", 5151)
               + _line(51000, "ESTABLISHED", 6161, remote="127.0.0.1:%d" % PORT)
               + _line(PORT, "LISTENING", PID))
    with open(_PAYLOAD, "wb") as f:
        f.write(payload)
    got = _with_stubs(lambda script, timeout=15: [], _fake_run,
                      lambda: S.pids_on_port(PORT))
    chk("F2 PowerShell 查不到时走 netstat 兜底：GBK 表头不读崩，认出监听这个端口的进程",
        got == [PID], got)


def case_fallback_miss():
    payload = _HEADER + _line(PORT + 1, "LISTENING", 5151) + _line(PORT, "ESTABLISHED", 6161)
    with open(_PAYLOAD, "wb") as f:
        f.write(payload)
    got = _with_stubs(lambda script, timeout=15: [], _fake_run,
                      lambda: S.pids_on_port(PORT))
    chk("F3 兜底：别的端口的监听行、这个端口的非监听行都不算", got == [], got)


def case_netstat_missing():
    def _no_netstat(argv, **kw):
        if list(argv)[:1] == ["netstat"]:
            raise FileNotFoundError("netstat")
        return _REAL_RUN(argv, **kw)
    got = _with_stubs(lambda script, timeout=15: [], _no_netstat,
                      lambda: S.pids_on_port(PORT))
    chk("F4 netstat 不存在时回空列表、不抛", got == [], got)


def case_static_errors_replace():
    with open(os.path.join(SCRIPTS, "qq_services.py"), "r", encoding="utf-8") as f:
        tree = ast.parse(f.read())
    found = {}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name in ("_ps_lines", "pids_on_port"):
            for n in ast.walk(fn):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                        and n.func.attr == "run":
                    kws = {k.arg: k.value for k in n.keywords}
                    found[fn.name] = bool(
                        isinstance(kws.get("text"), ast.Constant) and kws["text"].value is True
                        and isinstance(kws.get("errors"), ast.Constant)
                        and kws["errors"].value == "replace")
    chk("F5 两处子进程文本读取都写明 errors=\"replace\"（读不出也不让读线程崩）",
        found == {"_ps_lines": True, "pids_on_port": True}, found)


guarded("F1", case_fast_path)
guarded("F2", case_fallback_gbk)
guarded("F3", case_fallback_miss)
guarded("F4", case_netstat_missing)
guarded("F5", case_static_errors_replace)
chk("F6 全程没调到任何启停函数", _BANNED_CALLS == [], _BANNED_CALLS)

shutil.rmtree(_TMP, ignore_errors=True)
print("SUMMARY PASS %d / FAIL %d%s" % (
    n_pass, len(fails), ("  " + " ".join(fails)) if fails else ""))
print("# 临时目录已清理: exists=%s" % os.path.isdir(_TMP))
sys.exit(1 if fails else 0)
