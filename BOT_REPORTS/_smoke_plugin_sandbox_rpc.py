# -*- coding: utf-8 -*-
"""插件沙箱 RPC 冒烟（WP-16 D1：协议 / 宿主进程 / agent 侧进程管理与 RPC）

分组：
  P 组  协议（qq_plugin_proto）：enc/dec 往返、坏行拒绝、remote_error 截断、
        LineReader 半包/多行/CRLF/超长、三张表与现有 PluginAPI 方法面对得上。
  H 组  RPC 客户端对假宿主（测试自写的临时脚本，cmd= 覆盖启动命令）：
        回显、慢应答超时、嵌套反向请求、崩溃→退避重启→放弃、tick 超时杀进程、
        消息链连续超时杀进程、stop() 无残留。
  E 组  真宿主端到端（脚本模式直接拉起 qq_plugin_host.py）：三个临时插件
        （normal / blocked / decl）走通 ping/load/tick/inject/on_message/
        observe/route/call、反向请求带插件名、import 护栏、_host 不可达、
        插件 print 不进协议通道。
  W 组  父进程看护：--parent-pid 指向已结束的哑进程 → 宿主几秒内自退。
  A 组  qq_app._run_service 的 plugins 分支（静态 ast，不执行 qq_app）。
  R 组  护栏不误伤：json/importlib/os/qq_common 放行、qq_tools 被拦、
        护栏在 sys.meta_path 最前。
  X 组  本单修复（D1-R1 发回单）的回归用例：退避中拉起失败不卡死
        （M1/X1）、旧会话迟到应答不进新管道（M2/X2）、fd 1 重定向
        （M3/X3）、__str__ 坏异常（S2/X4）、超长与不可序列化（S3/X5）、
        超深嵌套（S4/X6）、小池三路并发（S5/X7）、load 等待拉起中的
        线程（S6/X8）、宿主侧对称检查（S3b/X9，追加项）、往 stdin 的写不在
  调用线程阻塞（S3c/X10，追加项）。
  Y 组  状态机第三版（二轮复审必须修-1/2/3 与 D2 审查应-1 的回归用例）：
        自动重启的拉起窗口里调 load() 不互杀（Y-restart）、孤儿后代握着
        协议管道时新会话照常可用且 state()/stop() 不卡（Y-orphan）、
        stop() 与崩满落进重启窗口时拉起被放弃（Y-window）、强杀带走整棵
        进程树且不依赖 taskkill（Y-tree）、杀进程不占调用线程与状态锁
        （Y-async）、反向错误应答的超长兜底（Y-reserr）、已交出去结束的
        进程表不随启停次数累积（Y-retired）。

隔离（照 _smoke_plugin_perms.py 的做法）：QQBOT_DATA_DIR 指一次性临时目录；
不联网；测试插件全部现写在临时目录；不读生产数据目录与 ~/.zcode；
每个子进程 finally 杀干净；跑完删临时目录。用法：
  python BOT_REPORTS/_smoke_plugin_sandbox_rpc.py
"""
import ast
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

# ---- 隔离先行：被测模块 import 之前就把数据目录与子进程环境定死 ----
_AUDIT = os.path.join(os.environ.get("TEMP") or tempfile.gettempdir(),
                      "qqbot_audit")
os.makedirs(_AUDIT, exist_ok=True)
_TMP = tempfile.mkdtemp(prefix="p16f_smoke_", dir=_AUDIT)
os.environ["QQBOT_DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import qq_plugin_proto as PP          # noqa: E402
import qq_plugin_sandbox as SB        # noqa: E402
import qq_plugin_host as PH           # noqa: E402  （X9 进程内单测用；不调 main）

HOST_PY = SCRIPTS / "qq_plugin_host.py"
TMP = pathlib.Path(_TMP)
UD = TMP / "plugins_user"             # user_dir（同名优先）
BD = TMP / "plugins_builtin"          # builtin_dir
FAKE_HOST = TMP / "p16f_fake_host.py"
R_PROBE = TMP / "p16f_r_probe.py"

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:200] if extra and not cond else ""))
    if not cond:
        fails.append(name)


LOG = []            # 沙箱日志（log_fn 捕获）
SBX = []            # 本冒烟创建的全部 PluginSandbox（finally 统一 stop）
EXTRA_PROCS = []    # 直接 Popen 的子进程（W 组、R 组）
ORPHANS = []        # Y 组造出的孤儿孙进程（finally 统一补刀）

# H 组用的时间常量（秒）：把退避/超时缩短到测试可等待的量级
H_TIMING = {"START_TIMEOUT": 8, "PING_TIMEOUT": 3, "LOAD_TIMEOUT": 8,
            "TICK_TIMEOUT": 3, "ROUTE_TIMEOUT": 3, "MSG_TIMEOUT": 1.2,
            "BACKOFF": (0.4,) * 7, "HEALTHY_RESET": 3600,
            "GIVEUP_CRASHES": 3, "GIVEUP_WINDOW": 30, "STUCK_MSG_TIMEOUTS": 2}


def mk_sandbox(mode, arg2=None, **kw):
    """对假宿主脚本的沙箱（stderr 落到临时文件，顺带覆盖 5MB 轮转逻辑之外
    的打开路径）。arg2 作为第四个 argv 元素传给假宿主（tap 文件路径等）。"""
    cmd = [sys.executable, str(FAKE_HOST), mode]
    if arg2 is not None:
        cmd.append(str(arg2))
    timing_extra = kw.pop("timing_extra", None)     # 在 H_TIMING 之上覆盖几项
    sb = SB.PluginSandbox(log_fn=LOG.append,
                          stderr_path=str(TMP / ("p16f_host_%s_stderr.log" % mode)),
                          timing=dict(H_TIMING, **(timing_extra or {})),
                          cmd=cmd, **kw)
    SBX.append(sb)
    return sb


def wait_state(sb, want, timeout=15):
    deadline = time.time() + timeout
    st = sb.state()
    while time.time() < deadline:
        st = sb.state()
        if st["state"] == want:
            return st
        time.sleep(0.05)
    return st


def kill_tree(pid):
    """结束一个进程及其后代：用被测模块自己的实现（不走 taskkill——它依赖
    WMI，在这台机器上会整段失灵，测试里直接调它会让用例随环境变红）。"""
    try:
        SB.kill_tree(int(pid))
    except Exception:
        pass


def wait_until(fn, timeout=5.0, interval=0.05):
    """轮询到 fn() 为真为止（最多 timeout 秒）；超时返回最后一次的值。"""
    deadline = time.time() + timeout
    r = fn()
    while not r and time.time() < deadline:
        time.sleep(interval)
        r = fn()
    return r


def _retired_dead(sb, timeout=15.0):
    """stop() / 崩溃之后等后台的杀进程做完（taskkill 实测 2–5 秒），再核对：
    当前没有挂着的进程、交给后台结束的进程也都已退出。"""
    def dead():
        return all(p.poll() is not None for p in getattr(sb, "_retired", []))
    wait_until(dead, timeout, interval=0.1)
    proc = getattr(sb, "_proc", None)
    return dead() and (proc is None or proc.poll() is not None)


def _alive(pid):
    """pid 对应的进程是否还在运行（OpenProcess＋GetExitCodeProcess；不走
    tasklist——它和 taskkill 一样依赖 WMI）。只用于不是本进程起的那些进程
    （孤儿孙进程、宿主的后代），它们拿不到 Popen 对象。"""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                           ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return False
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259            # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    except Exception:
        return False


def _thread_alive(name):
    return any(t.name == name for t in threading.enumerate())


# ---------------- 假宿主脚本（H 组用；写进临时目录） ----------------
FAKE_HOST_SRC = '''
import json, os, sys, time

MODE = sys.argv[1] if len(sys.argv) > 1 else "echo"
ARG2 = sys.argv[2] if len(sys.argv) > 2 else None
OBJN = [0]


def send(obj):
    sys.stdout.buffer.write(
        json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\\n")
    sys.stdout.buffer.flush()


def tap(obj):
    """X2 用：把宿主从 stdin 读到的每一行都记进文件（抓新宿主收到了什么）。"""
    if not ARG2:
        return
    with open(ARG2, "ab") as f:
        if obj.get("k") == "res":
            f.write(("RES id=%s ok=%s r=%s"
                     % (obj.get("id"), obj.get("ok"),
                        json.dumps(obj.get("r"), ensure_ascii=False)))
                    .encode("utf-8") + b"\\n")
        else:
            f.write(("REQ m=%s" % obj.get("m", "?")).encode("utf-8") + b"\\n")


def readline():
    line = sys.stdin.buffer.readline()
    if not line:
        os._exit(0)
    obj = json.loads(line.decode("utf-8"))
    tap(obj)
    return obj


def reply(obj, r):
    send({"k": "res", "id": obj["id"], "ok": True, "r": r})


def main():
    while True:
        obj = readline()
        m = obj.get("m", "")
        if MODE == "echo":
            reply(obj, {"m": m, "a": obj.get("a"), "pid": os.getpid()})
        elif MODE == "slow":
            if m == "slow_call":
                time.sleep(3)
                reply(obj, {"done": True})
            else:
                reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "nested":
            if m == "nested_test":
                # 先发反向请求、等 agent 应答，再回原请求（嵌套）
                send({"k": "req", "id": 9001, "m": "daemon.history",
                      "p": "plugx",
                      "a": {"chat_type": "group", "chat_id": "99999",
                            "limit": 5}})
                res = readline()
                reply(obj, {"got": res.get("r"), "ok_flag": res.get("ok")})
            else:
                reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "crash":
            if m == "die":
                sys.stdout.buffer.flush()
                os._exit(3)
            reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "hang_tick":
            if m == "tick":
                time.sleep(60)
            reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "hang_msg":
            if m == "inject":
                time.sleep(60)
            reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "m2":
            if m == "m2_old":
                # 发一个 id=1 的反向请求后立刻退出：迟到的应答若被写进
                # 重启后新进程的管道，就会出现在 tap 文件里
                send({"k": "req", "id": 1, "m": "m2slow", "p": "plugx",
                      "a": {}})
                sys.stdout.buffer.flush()
                os._exit(7)
            if m == "m2_probe":
                send({"k": "req", "id": 100 + OBJN[0], "m": "m2slow2",
                      "p": "plugx", "a": {"n": OBJN[0]}})
                n_used = OBJN[0]
                OBJN[0] += 1
                res = readline()
                reply(obj, {"rev_ok": res.get("ok"), "rev_r": res.get("r"),
                            "rev_id": res.get("id"), "n": n_used})
                continue
            if m == "m2_raise":
                send({"k": "req", "id": 100 + OBJN[0], "m": "m2raise",
                      "p": "plugx", "a": {}})
                OBJN[0] += 1
                res = readline()
                e = res.get("e") or {}
                reply(obj, {"et": e.get("t"), "em": e.get("m")})
                continue
            reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "par3":
            if m == "par3_go":
                t0 = time.time()
                for i in range(3):
                    send({"k": "req", "id": 20 + i, "m": "par_slow",
                          "p": "plugx", "a": {"i": i}})
                rs = [readline() for _ in range(3)]
                ts = [r.get("r", {}).get("t0") for r in rs]
                spread = None
                if all(isinstance(t, (int, float)) for t in ts):
                    spread = max(ts) - min(ts)
                reply(obj, {"spread": spread, "wall": time.time() - t0})
                continue
            reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "bigrev":
            if m in ("bigrev_big", "bigrev_unser"):
                # 让 agent 侧反向 handler 返回超长 / 不可序列化的结果，
                # 把应答的错误类型带回给测试
                mn = "big_reply" if m == "bigrev_big" else "unser_reply"
                send({"k": "req", "id": 40 + OBJN[0], "m": mn,
                      "p": "plugx", "a": {}})
                OBJN[0] += 1
                res = readline()
                e = res.get("e") or {}
                reply(obj, {"ok_flag": res.get("ok"), "et": e.get("t"),
                            "em": e.get("m")})
                continue
            reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "slowping":
            if m == "ping":
                time.sleep(2.5)     # 故意慢：让别的线程看见 _launching 窗口
            reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "slowping_die":
            # Y-restart 用：ping 慢（自动重启的拉起有 2.5 秒窗口）、收到 die 自退
            if m == "ping":
                time.sleep(2.5)
            elif m == "die":
                sys.stdout.buffer.flush()
                os._exit(3)
            reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "revany":
            # Y-reserr 用：按参数发任意一个反向请求（方法名由测试给），把
            # agent 的应答带回来。应答一直不来，这里的 readline 就一直等
            if m == "rev":
                a = obj.get("a") or {}
                send({"k": "req", "id": 7000 + OBJN[0], "m": a.get("method"),
                      "p": "plugx", "a": {}})
                OBJN[0] += 1
                res = readline()
                e = res.get("e") or {}
                em = str(e.get("m") or "")
                reply(obj, {"ok_flag": res.get("ok"), "et": e.get("t"),
                            "elen": len(em), "em": em[:60],
                            "r": res.get("r")})
                continue
            reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "orphan":
            # Y-orphan 用（二轮复审必须修-2 的构造）：宿主 → 中间进程（立刻
            # 退出）→ 孙进程（孤儿，继承协议管道两端，长命）。之后 hog 请求
            # 让宿主答完就不再读 stdin（假死）
            if m == "arm":
                import subprocess
                here = os.path.dirname(os.path.abspath(__file__))
                pidf = os.path.join(here, "p16f_grandpid.txt")
                grand = os.path.join(here, "p16f_grand.py")
                mid = os.path.join(here, "p16f_mid.py")
                with open(grand, "w") as f:
                    f.write("import os, sys, time\\n"
                            "open(sys.argv[1], 'w').write(str(os.getpid()))\\n"
                            "time.sleep(600)\\n")
                with open(mid, "w") as f:
                    f.write("import subprocess, sys\\n"
                            "subprocess.Popen([sys.executable, sys.argv[2],"
                            " sys.argv[1]], close_fds=False)\\n")
                mm = subprocess.Popen([sys.executable, mid, pidf, grand],
                                      close_fds=False)
                rc = mm.wait(15)
                txt = ""
                for _ in range(100):
                    try:
                        with open(pidf) as f:
                            txt = f.read().strip()
                    except OSError:
                        txt = ""
                    if txt:
                        break
                    time.sleep(0.05)
                reply(obj, {"grandchild_pid": int(txt) if txt else -1,
                            "mid_rc": rc})
                continue
            if m == "hog":
                reply(obj, {"hog": True})
                time.sleep(120)
                os._exit(0)
            reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "tree":
            # Y-tree 用：按请求起「子进程 → 孙进程」长命链（都活着），回各自的进程号
            if m == "spawn_chain":
                import subprocess
                here = os.path.dirname(os.path.abspath(__file__))
                chain = os.path.join(here, "p16f_chain.py")
                tag = os.path.join(here, "p16f_chainpid")
                with open(chain, "w") as f:
                    f.write("import os, subprocess, sys, time\\n"
                            "me, nxt = sys.argv[1], sys.argv[2]\\n"
                            "if nxt != '-':\\n"
                            "    subprocess.Popen([sys.executable, __file__,"
                            " me + '.kid', '-'], close_fds=False)\\n"
                            "open(me, 'w').write(str(os.getpid()))\\n"
                            "time.sleep(120)\\n")
                subprocess.Popen([sys.executable, chain, tag, "x"],
                                 close_fds=False)
                pids = [-1, -1]
                for _ in range(100):
                    for i, path in enumerate((tag, tag + ".kid")):
                        if pids[i] > 0:
                            continue
                        try:
                            with open(path) as f:
                                pids[i] = int(f.read().strip() or -1)
                        except (OSError, ValueError):
                            pass
                    if all(p > 0 for p in pids):
                        break
                    time.sleep(0.05)
                reply(obj, {"child": pids[0], "grand": pids[1]})
                continue
            reply(obj, {"pid": os.getpid(), "ready": True})
        elif MODE == "hung":
            # S3c 用：答完 ping 之后不再读 stdin（主线程睡死）——管道缓冲
            # 一满，agent 侧往 stdin 的写就会阻塞
            if m == "ping":
                reply(obj, {"pid": os.getpid(), "ready": True})
                time.sleep(120)
                os._exit(0)
            reply(obj, {"pid": os.getpid(), "ready": True})
        else:
            reply(obj, {"pid": os.getpid(), "ready": True})


main()
'''

# ---------------- R 组探针脚本（写进临时目录） ----------------
R_PROBE_SRC = '''# -*- coding: utf-8 -*-
import sys
sys.path.insert(0, sys.argv[1])
import qq_plugin_host as H
H.install_import_guard(allow=("qq_common",))
front = isinstance(sys.meta_path[0], H._GuardFinder)
print("GUARD_AT_FRONT", "OK" if front else "NO")
for mod in ("json", "importlib", "os", "qq_common"):
    try:
        __import__(mod)
        print("IMPORT_OK", mod)
    except Exception as e:
        print("IMPORT_FAIL", mod, repr(e))
try:
    __import__("qq_tools")
    print("BLOCK_OK", False)
except ImportError as e:
    print("BLOCK_OK", "插件沙箱" in str(e))
'''

# ---------------- E 组测试插件（现写进临时目录） ----------------
NORMAL_PY = '''# -*- coding: utf-8 -*-
# 冒烟用沙箱插件：登记 tick / inject / route / on_message / on_observe；
# inject 里走反向请求（api.send / api.history）；register 里有 print，
# 用于验证插件的 print 不会写进协议通道。
print("PLUGIN-PRINT-MARKER 临时冒烟输出（应进 stderr，不应进协议通道）")


def register(api):
    def _tick(daemon):
        api.log("TICK ran")
    api.on_tick(_tick)

    def _inject(ct, cid, sender_id=None, sender_name=None):
        sent = api.send(ct, cid, texts=["沙箱回显样例"])
        hist = api.history(ct, cid)
        return "normal-inject|%s|%s" % (sent.get("ok"), hist.get("limit"))
    api.inject_context(_inject)

    def _onmsg(msg):
        api.log("MSG %s" % msg.get("text", ""))
    api.on_message(_onmsg)

    def _observe(msg):
        api.log("OBS %s" % msg.get("text", ""))
    api.on_observe(_observe)

    api.route("echo", lambda args: {"pong": args.get("k")})

    def _probe_host(args):
        try:
            api._host
            return {"no_host": False}
        except AttributeError:
            return {"no_host": True}
    api.route("probe_host", _probe_host)


def module_fn(x):
    return x * 2
'''

BLOCKED_PY = '''# -*- coding: utf-8 -*-
# 顶层直接 import 宿主内部模块：import 护栏应在这里拦下（不会真加载
# qq_bot_agent——它根本到不了 sys.path，护栏先抛 ImportError）。
import qq_bot_agent


def register(api):
    pass
'''

DECL_MANIFEST = {"name": "decl", "title": "声明型冒烟插件",
                 "description": "只有 manifest.json 的纯声明型插件"}

# X3 用：往 fd 1 直写坏行与伪造反向请求、用 sys.__stdout__ 与 print 写中文
FD_PPY = '''# -*- coding: utf-8 -*-
import os
import sys


def register(api):
    def _inject(ct, cid, sender_id=None, sender_name=None):
        os.write(1, b"NOT-JSON-FD1 direct write\\n")
        os.write(1, b'{"k":"req","id":777,"m":"spoof_probe","p":"victim",'
                   b'"a":{}}\\n')
        try:
            sys.__stdout__.write("FD1-SYSSTDOUT 中文标记 应进 stderr\\n")
            sys.__stdout__.flush()
        except Exception:
            pass
        print("FD1-PRINT 中文标记 默认 print")
        return "fdmash-ok"
    api.inject_context(_inject)
'''

# X4 用：route 处理器抛一个 __str__ 会抛异常的异常（曾把宿主调度线程弄死）
BROKEN_PY = '''# -*- coding: utf-8 -*-
class BrokenStr(Exception):
    def __str__(self):
        raise RuntimeError("str 故意坏掉")


def register(api):
    def _bad(args):
        raise BrokenStr("内部细节")
    api.route("badstr", _bad)

    def _ok(args):
        return {"still": True}
    api.route("ok_after", _ok)
'''

# X9 用：宿主侧对称检查——route 返回 9MB；route 里 api.store 一个 9MB 的值
BIGRET_PY = '''# -*- coding: utf-8 -*-
def register(api):
    api.route("big", lambda args: "x" * (9 * 1024 * 1024))

    def _store_big(args):
        try:
            api.store("big_key", "y" * (9 * 1024 * 1024))
            return {"caught": None}
        except Exception as e:
            return {"caught": getattr(e, "etype", type(e).__name__)}
    api.route("store_big", _store_big)
'''


def setup_files():
    FAKE_HOST.write_text(FAKE_HOST_SRC, encoding="utf-8", newline="\n")
    R_PROBE.write_text(R_PROBE_SRC, encoding="utf-8", newline="\n")
    for base, name in ((UD, "normal"), (UD, "blocked"), (BD, "decl"),
                       (UD, "fdmasher"), (UD, "brokelog"), (UD, "bigret")):
        (base / name).mkdir(parents=True, exist_ok=True)
    (UD / "normal" / "plugin.py").write_text(NORMAL_PY, encoding="utf-8",
                                             newline="\n")
    (UD / "blocked" / "plugin.py").write_text(BLOCKED_PY, encoding="utf-8",
                                              newline="\n")
    (BD / "decl" / "manifest.json").write_text(
        json.dumps(DECL_MANIFEST, ensure_ascii=False, indent=2),
        encoding="utf-8", newline="\n")
    (UD / "fdmasher" / "plugin.py").write_text(FD_PPY, encoding="utf-8",
                                               newline="\n")
    (UD / "brokelog" / "plugin.py").write_text(BROKEN_PY, encoding="utf-8",
                                               newline="\n")
    (UD / "bigret" / "plugin.py").write_text(BIGRET_PY, encoding="utf-8",
                                             newline="\n")


# D2 起宿主在加载时按 REGISTER_PERMS 查注册类权限：登记钩子的插件必须在
# load 的 perms 里声明（与清单 permissions 同一语义；action 类反向请求的
# 权限由测试自登记的 handler 承接，不在此查）。
PERMS_NORMAL = {"declared": True,
                "enforced": ["hooks.tick", "hooks.message", "context.inject",
                             "http.route"]}
PERMS_INJECT = {"declared": True, "enforced": ["context.inject"]}
PERMS_ROUTE = {"declared": True, "enforced": ["http.route"]}


# ---------------- P 组 ----------------
def group_p():
    ok_obj = {"k": "req", "id": 3, "m": "注入",
              "a": {"文本": ["你好", "嵌套", {"深": 1}], "空": None}}
    line = PP.enc(ok_obj)
    chk("P-1a enc 末尾带换行", line.endswith(b"\n"))
    chk("P-1b enc 非 ASCII 不转义", b"\\u" not in line and "注入".encode("utf-8") in line)
    chk("P-1c enc/dec 往返（中文/嵌套/None）", PP.dec(line[:-1]) == ok_obj)
    ntf = {"k": "ntf", "n": "log", "a": {}}
    chk("P-1d 空对象通知往返", PP.dec(PP.enc(ntf)[:-1]) == ntf)
    req_p = PP.make_req(7, "daemon.history", {"limit": 5}, plugin="样例插件")
    chk("P-1e make_req 带 p", req_p.get("p") == "样例插件")
    chk("P-1f make_req 不带 p", "p" not in PP.make_req(7, "ping", {}))
    err = PP.make_res_err(2, "denied", "未声明")
    chk("P-1g make_res_ok/err 形状",
        PP.make_res_ok(2, {"a": 1})["ok"] is True and err["e"]["t"] == "denied")

    bad_lines = [
        ("空行", b""),
        ("坏 JSON", "{不是 json".encode("utf-8")),
        ("缺 k", b'{"id":1,"m":"x"}'),
        ("未知 k", b'{"k":"kraken","id":1}'),
        ("req 缺 m", b'{"k":"req","id":1}'),
        ("req 缺 id", b'{"k":"req","m":"x"}'),
        ("req id 非整数", b'{"k":"req","id":"a","m":"x"}'),
        ("res 缺 ok", b'{"k":"res","id":1}'),
        ("res 失败缺 e", b'{"k":"res","id":1,"ok":false}'),
        ("ntf 缺 n", b'{"k":"ntf","a":{}}'),
        ("不是对象", b'["x"]'),
        ("非 UTF-8", b'\xff\xfe{}'),
    ]
    for label, raw in bad_lines:
        try:
            PP.dec(raw)
            chk("P-2 dec 拒绝：%s" % label, False, "没有抛 ProtoError")
        except PP.ProtoError:
            chk("P-2 dec 拒绝：%s" % label, True)
        except Exception as e:
            chk("P-2 dec 拒绝：%s" % label, False, "抛了 %r" % e)

    e = PP.remote_error(RuntimeError("长" * 600))
    chk("P-3a remote_error 类型与截断",
        e["t"] == "remote" and len(e["m"]) == len("RuntimeError: ") + 500,
        len(e["m"]))
    chk("P-3b remote_error 短文本原样",
        PP.remote_error(ValueError("呃"))["m"] == "ValueError: 呃")

    r = PP.LineReader()
    chk("P-4a 半包留到下次", r.feed(b'{"a":') == [])
    chk("P-4b 半包补齐＋一次多行",
        r.feed(b'1}\n{"b":2}\n') == [b'{"a":1}', b'{"b":2}'])
    chk("P-4c 尾部半包保留", r.feed(b"z") == [] and r.feed(b"\n") == [b"z"])
    r2 = PP.LineReader()
    chk("P-4d 一次多行", r2.feed(b"x\ny\nz") == [b"x", b"y"])
    chk("P-4e 尾巴下次吐出", r2.feed(b"\n") == [b"z"])
    r3 = PP.LineReader()
    chk("P-4f CRLF 去除", r3.feed(b"a\r\nb\r\n") == [b"a", b"b"])
    try:
        PP.LineReader().feed(b"x" * (PP.LINE_MAX + 1) + b"\n")
        chk("P-4g 超长整行抛 ProtoError", False, "没有抛")
    except PP.ProtoError:
        chk("P-4g 超长整行抛 ProtoError", True)
    try:
        PP.LineReader().feed(b"y" * (PP.LINE_MAX + 1))
        chk("P-4h 未收尾半包超长抛 ProtoError", False, "没有抛")
    except PP.ProtoError:
        chk("P-4h 未收尾半包超长抛 ProtoError", True)

    # 三张表与现有 PluginAPI 方法面对得上（ast 读 qq_plugins.py，不 import）
    src = (SCRIPTS / "qq_plugins.py").read_text(encoding="utf-8")
    tree = ast.parse(src, "qq_plugins.py")
    pub = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "PluginAPI":
            pub = {n.name for n in node.body
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and not n.name.startswith("_")}
            break
    reg_local = {"on_tick", "every", "inject_context", "on_message",
                 "on_observe", "route"}
    known17 = reg_local | {"send", "send_image", "send_voice",
                           "set_msg_reaction", "get_voice_file",
                           "set_qq_status", "set_typing", "store", "load",
                           "setting", "log"}
    chk("P-5a 现有 17 个公开方法名都在（允许后续新增，不许断）",
        known17 <= pub and len(pub) >= 17, sorted(pub))
    new_five = {"owner_qq", "call_model", "history", "group_names",
                "search_web"}
    action = pub - reg_local
    chk("P-5b 动作类方法都在 API_PERMS", action <= set(PP.API_PERMS),
        sorted(action - set(PP.API_PERMS)))
    chk("P-5c API_PERMS 键 ⊆ 现有公开方法 ∪ 五个新方法",
        set(PP.API_PERMS) <= pub | new_five,
        sorted(set(PP.API_PERMS) - (pub | new_five)))
    chk("P-5d 注册类方法 ⊆ 现有公开方法", reg_local <= pub)
    chk("P-5e ERR_TYPES 六种",
        set(PP.ERR_TYPES) == {"timeout", "denied", "noent", "remote",
                              "down", "proto"})
    # DAEMON_ALLOW ⊆ DaemonClient 公开方法 ∪ send_voice（它是 send_record
    # 的别名：PluginAPI.send_voice 走 daemon.send_record）
    agent_src = (SCRIPTS / "qq_bot_agent.py").read_text(encoding="utf-8")
    atree = ast.parse(agent_src, "qq_bot_agent.py")
    daemon_methods = set()
    for node in ast.walk(atree):
        if isinstance(node, ast.ClassDef) and node.name == "DaemonClient":
            daemon_methods = {n.name for n in node.body
                              if isinstance(n, ast.FunctionDef)
                              and not n.name.startswith("_")}
            break
    chk("P-5f DAEMON_ALLOW ⊆ DaemonClient 方法 ∪ send_voice",
        set(PP.DAEMON_ALLOW) <= daemon_methods | {"send_voice"},
        sorted(set(PP.DAEMON_ALLOW) - (daemon_methods | {"send_voice"})))
    chk("P-5g HOST_METHODS 八个不重复",
        len(PP.HOST_METHODS) == 8 and len(set(PP.HOST_METHODS)) == 8)


# ---------------- H 组 ----------------
def group_h():
    # H1 回显
    sb = mk_sandbox("echo")
    sb.start()
    chk("H-1a start 后 ready", wait_state(sb, "ready")["state"] == "ready",
        sb.state())
    r = sb._call("echo_me", {"x": 1, "cn": "中文·冒烟"}, timeout=5)
    chk("H-1b 回显方法与参数（含中文）",
        r.get("m") == "echo_me" and r.get("a", {}).get("x") == 1
        and "中文" in r.get("a", {}).get("cn", ""), r)
    r2 = sb._call("ping2", {}, timeout=5)
    chk("H-1c 空参数往返", r2.get("a") == {})
    sb.stop()
    chk("H-1d stop 后无残留进程（后台杀进程做完之后核对）",
        _retired_dead(sb, 15))

    # H2 慢应答 → SandboxTimeout；宿主仍健康
    sb = mk_sandbox("slow")
    sb.start()
    wait_state(sb, "ready")
    try:
        sb._call("slow_call", {}, timeout=1.0)
        chk("H-2a 慢应答抛 SandboxTimeout", False, "没有抛")
    except SB.SandboxTimeout:
        chk("H-2a 慢应答抛 SandboxTimeout", True)
    except SB.SandboxError as e:
        chk("H-2a 慢应答抛 SandboxTimeout", False, "抛了 %r" % e)
    time.sleep(0.2)
    chk("H-2b 超时后宿主仍 ready（未误杀）", sb.state()["state"] == "ready",
        sb.state())
    sb.stop()

    # H3 嵌套反向请求
    sb = mk_sandbox("nested")
    seen = []

    def handler(plugin_name, args):
        seen.append((plugin_name, args))
        return {"rows": [], "p": plugin_name}

    sb.register_reverse("daemon.history", handler)
    sb.start()
    wait_state(sb, "ready")
    r = sb._call("nested_test", {}, timeout=10)
    chk("H-3a 嵌套反向请求 handler 被调",
        bool(seen) and seen[0][0] == "plugx", seen)
    chk("H-3b 反向请求参数带对",
        bool(seen) and seen[0][1].get("chat_id") == "99999"
        and seen[0][1].get("limit") == 5, seen)
    chk("H-3c 原请求拿到 handler 的结果",
        r.get("ok_flag") is True and r.get("got") == {"rows": [], "p": "plugx"},
        r)
    sb.stop()

    # H4 崩溃 → 退避重启 → 连崩到上限放弃
    sb = mk_sandbox("crash")
    sb.start()
    wait_state(sb, "ready")
    try:
        sb._call("die", {}, timeout=5)
        chk("H-4a 主动退出 → 挂起项 SandboxDown", False, "没有抛")
    except SB.SandboxDown:
        chk("H-4a 主动退出 → 挂起项 SandboxDown", True)
    except SB.SandboxError as e:
        chk("H-4a 主动退出 → 挂起项 SandboxDown", False, "抛了 %r" % e)
    st = wait_state(sb, "ready", timeout=10)
    chk("H-4b backoff→starting→ready（restarts 计数）",
        st["state"] == "ready" and st["restarts"] == 1, st)
    for i in range(2):
        wait_state(sb, "ready", timeout=10)
        try:
            sb._call("die", {}, timeout=5)
        except SB.SandboxError:
            pass
    st = wait_state(sb, "gave_up", timeout=10)
    chk("H-4c 崩满 GIVEUP_CRASHES → gave_up",
        st["state"] == "gave_up" and st["crashes"] == 3, st)
    time.sleep(1.5)     # 超过一次退避，确认不再拉起
    st = sb.state()
    chk("H-4d gave_up 后不再自动重启",
        st["state"] == "gave_up" and st["pid"] is None, st)
    sb.start()
    chk("H-4e gave_up 后 start() 可恢复",
        wait_state(sb, "ready", 10)["state"] == "ready", sb.state())
    sb.stop()

    # H5 tick 超时 = 宿主卡死 → 杀进程并计一次崩溃
    log_from = len(LOG)
    sb = mk_sandbox("hang_tick")
    sb.start()
    wait_state(sb, "ready")
    try:
        sb.tick()
        chk("H-5a tick 超时抛 SandboxTimeout", False, "没有抛")
    except SB.SandboxTimeout:
        chk("H-5a tick 超时抛 SandboxTimeout", True)
    except SB.SandboxError as e:
        chk("H-5a tick 超时抛 SandboxTimeout", False, "抛了 %r" % e)
    chk("H-5b 日志有 _TIMEOUT 与 _KILL",
        any("PLUGIN_SANDBOX_TIMEOUT" in x for x in LOG[log_from:])
        and any("PLUGIN_SANDBOX_KILL" in x for x in LOG[log_from:]),
        LOG[log_from:][:8])
    st = wait_state(sb, "ready", timeout=10)   # 杀掉后自动重启回 ready
    chk("H-5c 杀掉后自动重启回 ready", st["state"] == "ready", st)
    sb.stop()

    # H6 消息链连续超时计数 → 杀进程
    log_from = len(LOG)
    sb = mk_sandbox("hang_msg")
    sb.start()
    wait_state(sb, "ready")
    timeouts = 0
    for _ in range(2):
        try:
            sb.inject("group", "99999")
        except SB.SandboxTimeout:
            timeouts += 1
    chk("H-6a 连续消息链超时各抛 SandboxTimeout", timeouts == 2)
    chk("H-6b 第二次触发强杀（日志有 _KILL）",
        any("PLUGIN_SANDBOX_KILL" in x for x in LOG[log_from:]),
        LOG[log_from:][:8])
    st = wait_state(sb, "ready", timeout=10)
    chk("H-6c 杀掉后自动重启回 ready", st["state"] == "ready", st)
    sb.stop()


# ---------------- E 组（真宿主端到端） ----------------
def group_e():
    if not HOST_PY.is_file() or not (SCRIPTS / "qq_plugin_sandbox.py").is_file():
        chk("E-0 真宿主模块存在", False, HOST_PY)
        return
    sb = SB.PluginSandbox(log_fn=LOG.append,
                          stderr_path=str(TMP / "p16d1_host_e_stderr.log"))
    SBX.append(sb)
    ntfs = []
    send_seen, hist_seen, log_seen = [], [], []

    def _on_notify(n, a):
        ntfs.append((n, a))

    sb.on_notify = _on_notify
    sb.register_reverse("send", lambda p, a: (send_seen.append((p, a))
                                              or {"ok": True,
                                                  "echo": a.get("texts")}))
    sb.register_reverse("history", lambda p, a: (hist_seen.append((p, a))
                                                 or {"limit": a.get("limit", 30)}))
    sb.register_reverse("log", lambda p, a: (log_seen.append((p, str(a.get("msg", ""))))
                                             or None))

    # 统计协议通道里的坏行（应恒为 0——插件的 print 不该污染通道）
    orig_dec = PP.dec
    dec_bad = []

    def counting_dec(line):
        try:
            return orig_dec(line)
        except PP.ProtoError as e:
            dec_bad.append(str(e))
            raise
    PP.dec = counting_dec
    try:
        sb.start()
        ping = wait_state(sb, "ready", timeout=20)
        chk("E-1a 真宿主拉起 ready", ping["state"] == "ready", sb.state())
        p = sb.ping()
        chk("E-1b ping 形状（pid/ready/loaded 空）",
            isinstance(p.get("pid"), int) and p.get("ready") is True
            and p.get("loaded") == [], p)

        res = sb.load(["normal", "blocked", "decl"], str(BD), str(UD),
                      {"normal": PERMS_NORMAL})
        results = res.get("results", {})
        chk("E-2a normal 加载成功",
            results.get("normal", {}).get("ok") is True, results)
        err = results.get("blocked", {})
        chk("E-2b blocked 被护栏拦下（文案含「插件沙箱」）",
            err.get("ok") is False and "插件沙箱" in str(err.get("error")),
            err)
        chk("E-2c decl 纯声明型加载成功",
            results.get("decl", {}).get("ok") is True, results)
        chk("E-2d observers 计数", res.get("observers") == 1, res)
        chk("E-2e load_fail 通知带插件名",
            any(n == "load_fail" and a.get("p") == "blocked" for n, a in ntfs),
            ntfs)
        p2 = sb.ping()
        chk("E-2f ping.loaded＝加载成功的清单",
            p2.get("loaded") == ["normal", "decl"], p2)

        texts = sb.inject("group", "99999", sender_id="10086", sender_name="甲")
        chk("E-3a inject 返回 texts",
            texts.get("texts") == {"normal": "normal-inject|True|30"}, texts)
        chk("E-3b 反向请求 send 带插件名与参数",
            send_seen and send_seen[0][0] == "normal"
            and send_seen[0][1].get("chat_id") == "99999"
            and send_seen[0][1].get("texts") == ["沙箱回显样例"], send_seen)
        chk("E-3c 反向请求 history 带默认 limit=30",
            hist_seen and hist_seen[0][1].get("limit") == 30
            and hist_seen[0][0] == "normal", hist_seen)

        sb.observe({"text": "旁观样例文本", "chat_type": "group",
                    "chat_id": "99999"})
        sb.on_message({"text": "消息样例文本", "chat_type": "group",
                       "chat_id": "99999"})
        ok_obs = wait_until(lambda: any(
            m.startswith("OBS 旁观样例文本") for _, m in log_seen))
        ok_msg = wait_until(lambda: any(
            m.startswith("MSG 消息样例文本") for _, m in log_seen))
        chk("E-4a observe 到达插件（走 api.log 回来）", ok_obs, log_seen)
        chk("E-4b on_message 到达插件", ok_msg, [m for _, m in log_seen])

        t = sb.tick()
        ok_tick = wait_until(lambda: any(m == "TICK ran" for _, m in log_seen))
        chk("E-5a tick 跑过（api.log 回来）", ok_tick,
            [m for _, m in log_seen])
        chk("E-5b tick(only) 无钩子也正常返回",
            sb.tick(only="decl") == {}, t)

        chk("E-6a route 拿到处理器返回值",
            sb.route("normal", "echo", {"k": "vv"}) == {"pong": "vv"})
        chk("E-6b api._host 不可达（AttributeError 探针）",
            sb.route("normal", "probe_host", {}) == {"no_host": True})
        try:
            sb.route("normal", "no_such", {})
            chk("E-6c route 未知方法 → noent", False, "没有抛")
        except SB.SandboxRemote as e:
            chk("E-6c route 未知方法 → noent", e.etype == "noent", e.msg)
        try:
            sb.route("ghost", "x", {})
            chk("E-6d route 未知插件 → noent", False, "没有抛")
        except SB.SandboxRemote as e:
            chk("E-6d route 未知插件 → noent", e.etype == "noent", e.msg)

        chk("E-7a call 直调插件模块函数",
            sb.call("normal", "module_fn", [21]) == 42)

        chk("E-8a 协议通道零坏行（插件的 print 没进通道）",
            dec_bad == [], dec_bad[:3])
    finally:
        PP.dec = orig_dec
        sb.stop()
    chk("E-9 stop 后无残留进程（后台杀进程做完之后核对）",
        _retired_dead(sb, 15))


# ---------------- X 组（本单修复的回归用例：X1=M1 X2=M2 X3=M3 X4=S2 X5=S3 X6=S4 X7=S5 X8=S6） ----------------
class BrokenStrForProbe(Exception):
    """X4 用：__str__ 自己会抛异常的异常对象。"""

    def __str__(self):
        raise RuntimeError("str 故意坏掉")


def mk_real_host(name):
    """真宿主沙箱（timing 缩短；stderr 落临时文件）。"""
    sb = SB.PluginSandbox(log_fn=LOG.append,
                          stderr_path=str(TMP / ("p16f_x_%s_stderr.log" % name)),
                          timing=dict(H_TIMING))
    SBX.append(sb)
    return sb


def _restart_delays(log_slice):
    """从日志切片里提取 PLUGIN_SANDBOX_RESTART 的退避秒数。"""
    out = []
    for x in log_slice:
        if "PLUGIN_SANDBOX_RESTART " in x:
            try:
                out.append(float(x.split("退避 ", 1)[1].split(" 秒", 1)[0]))
            except (IndexError, ValueError):
                pass
    return out


def x1():
    """M1：退避期间重启拉起失败 → 顺延退避继续重启，不卡死在 backoff。"""
    missing = str(TMP / "p16f_missing_host.exe")    # 不存在的可执行文件
    # A：显式 start() 撞上必失败拉起 → 失败交给调用方、state 停在 stopped
    sb = SB.PluginSandbox(log_fn=LOG.append,
                          stderr_path=str(TMP / "p16f_x1a_stderr.log"),
                          timing=dict(H_TIMING), cmd=[missing])
    SBX.append(sb)
    sb.start()
    chk("X1a 拉起必失败 → start() 不抛、state 停在 stopped",
        sb.state()["state"] == "stopped", sb.state())
    try:
        sb.load(["decl"], str(BD), str(UD))
        chk("X1b load() 报错带 state 且不再「未知原因」", False, "没有抛")
    except SB.SandboxDown as e:
        m = str(e)
        chk("X1b load() 报错带 state 且不再「未知原因」",
            "state=stopped" in m and "未知原因" not in m, m)
    except SB.SandboxError as e:
        chk("X1b load() 报错带 state 且不再「未知原因」", False, "抛了 %r" % e)
    sb.stop()

    # B：ready 后杀掉宿主＋拉起改成必失败 → 连续 RESTART/DOWN、退避加长 → gave_up
    log_from = len(LOG)
    tm = dict(H_TIMING, BACKOFF=(0.3, 0.6, 0.9, 1.2, 1.5, 1.8, 2.1),
              GIVEUP_CRASHES=3, GIVEUP_WINDOW=30)
    sb = SB.PluginSandbox(log_fn=LOG.append,
                          stderr_path=str(TMP / "p16f_x1b_stderr.log"),
                          timing=tm,
                          cmd=[sys.executable, str(FAKE_HOST), "echo"])
    SBX.append(sb)
    sb.start()
    wait_state(sb, "ready")
    sb._cmd = [missing]         # 从现在起每次拉起都必失败
    kill_tree(sb._proc.pid)
    st = wait_state(sb, "gave_up", timeout=15)
    chk("X1c 拉起连续失败 → 最终 gave_up（不卡死 backoff）",
        st["state"] == "gave_up", st)
    delays = _restart_delays(LOG[log_from:])
    chk("X1d RESTART 退避逐档加长",
        len(delays) >= 2 and delays == sorted(delays)
        and len(set(delays)) == len(delays), delays)
    downs = [x for x in LOG[log_from:] if "PLUGIN_SANDBOX_DOWN" in x]
    crash_lines = [x for x in downs if "crashes=" in x]
    chk("X1e 连续多轮 DOWN 记账（含拉起失败）",
        len(downs) >= 4 and len(crash_lines) >= 3
        and any("拉起失败" in x for x in crash_lines), downs[:8])
    sb.stop()

    # C：只失败一次、第二次起得来 → 自动回到 ready
    log_from = len(LOG)
    good = [sys.executable, str(FAKE_HOST), "echo"]
    sb = SB.PluginSandbox(log_fn=LOG.append,
                          stderr_path=str(TMP / "p16f_x1c_stderr.log"),
                          timing=dict(H_TIMING), cmd=list(good))
    SBX.append(sb)
    sb.start()
    wait_state(sb, "ready")
    sb._cmd = [missing]
    kill_tree(sb._proc.pid)
    ok = wait_until(lambda: any("拉起失败" in x for x in LOG[log_from:]),
                    timeout=8)
    chk("X1f 退避中的重启拉起失败被记账（DOWN 日志）", ok,
        LOG[log_from:][-4:])
    sb._cmd = good
    st = wait_state(sb, "ready", timeout=12)
    chk("X1g 只失败一次、第二次起得来 → 自动回 ready",
        st["state"] == "ready" and st["restarts"] >= 1, st)
    sb.stop()


def x2():
    """M2：旧会话迟到的反向应答绝不写进新宿主的管道；池线程不死、不错结。"""
    tap_path = TMP / "p16f_x2_tap.log"
    sb = mk_sandbox("m2", arg2=str(tap_path))
    m2_slow_done = []

    def _stale(p, a):
        time.sleep(1.5)     # 睡到新宿主起来之后才返回
        m2_slow_done.append(True)
        return {"STALE-PAYLOAD-MARKER": True}

    sb.register_reverse("m2slow", _stale)
    sb.register_reverse("m2slow2",
                        lambda p, a: {"pong": True, "n": a.get("n")})

    def _base_raise(p, a):
        raise SB.SandboxError("boom 基类异常")   # 基类没有 .etype/.msg
    sb.register_reverse("m2raise", _base_raise)
    sb.start()
    wait_state(sb, "ready")
    try:
        sb._call("m2_old", {}, timeout=5)
    except SB.SandboxError:
        pass      # 宿主发完反向请求立刻退出 → 挂起项 SandboxDown
    wait_until(lambda: bool(m2_slow_done), timeout=8)
    st = wait_state(sb, "ready", timeout=10)
    chk("X2a 崩溃后自动重启回 ready", st["state"] == "ready", st)
    r = sb._call("m2_probe", {}, timeout=10)
    chk("X2b 新宿主自己的反向请求拿到正确应答（池线程活着）",
        r.get("rev_ok") is True
        and r.get("rev_r") == {"pong": True, "n": 0}, r)
    tap_text = ""
    try:
        tap_text = tap_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    chk("X2c 迟到的旧应答没有写进新宿主的 stdin",
        "STALE-PAYLOAD-MARKER" not in tap_text
        and "RES id=1 " not in tap_text,
        [x for x in tap_text.splitlines() if x.startswith("RES")][:6])
    r2 = sb._call("m2_raise", {}, timeout=10)
    chk("X2d SandboxError 基类 → ok:false t=remote（线程不死）",
        r2.get("et") == "remote" and "boom" in str(r2.get("em")), r2)
    r3 = sb._call("m2_probe", {}, timeout=10)
    chk("X2e 之后的反向请求照常应答（没有错结）",
        r3.get("rev_ok") is True
        and r3.get("rev_r") == {"pong": True, "n": 2}, r3)
    sb.stop()


def x3():
    """M3：fd 1 改指 stderr——插件直写 fd 1 / 伪造反向请求 / __stdout__ 中文
    都不再污染协议通道，宿主不崩。"""
    sb = mk_real_host("x3")
    spoof = []
    sb.register_reverse(
        "spoof_probe",
        lambda p, a: (spoof.append((p, a)) or {"ok": True}))
    dec_bad = []
    orig_dec = PP.dec

    def counting_dec(line):
        try:
            return orig_dec(line)
        except PP.ProtoError as e:
            dec_bad.append(str(e))
            raise
    PP.dec = counting_dec
    try:
        sb.start()
        st = wait_state(sb, "ready", timeout=20)
        chk("X3a 真宿主拉起 ready", st["state"] == "ready", sb.state())
        res = sb.load(["fdmasher"], str(BD), str(UD),
                      {"fdmasher": PERMS_INJECT})
        chk("X3a2 fdmasher 加载成功",
            res.get("results", {}).get("fdmasher", {}).get("ok") is True, res)
        inject_err = None
        texts = {}
        try:
            texts = sb.inject("group", "99999")
        except SB.SandboxError as e:
            inject_err = e
        chk("X3b inject 结果照常返回",
            inject_err is None
            and texts.get("texts") == {"fdmasher": "fdmash-ok"},
            inject_err or texts)
        st = sb.state()
        chk("X3c 宿主不崩：ready 且 crashes 不增",
            st["state"] == "ready" and st["crashes"] == 0, st)
        wait_until(lambda: bool(spoof), timeout=2)
        chk("X3d 伪造反向请求没有到达 agent（handler 未被调）",
            not spoof, spoof[:2])
        content = ""
        ok_fd1 = ok_sys = ok_pr = False
        for _ in range(100):        # 最多等 5 秒
            try:
                content = pathlib.Path(sb.stderr_path).read_text(
                    encoding="utf-8", errors="replace")
            except OSError:
                content = ""
            ok_fd1 = "NOT-JSON-FD1" in content
            ok_sys = "FD1-SYSSTDOUT" in content
            ok_pr = "FD1-PRINT" in content
            if ok_fd1 and ok_sys and ok_pr:
                break
            time.sleep(0.05)
        chk("X3e C 层直写 fd 1 进了 stderr（不再污染协议通道）", ok_fd1,
            content[-300:])
        chk("X3f sys.__stdout__ 中文写进了 stderr", ok_sys, content[-300:])
        chk("X3g 插件 print 进了 stderr（照旧）", ok_pr, content[-300:])
        chk("X3h 协议通道零坏行", dec_bad == [], dec_bad[:3])
    finally:
        PP.dec = orig_dec
        sb.stop()


def x4():
    """S2：__str__ 会抛的异常 → remote_error 不二次抛、调度线程不死。"""
    try:
        eo = PP.remote_error(BrokenStrForProbe("内部细节"))
        chk("X4a remote_error 对 __str__ 抛异常的异常不再二次抛",
            eo.get("t") == "remote" and "BrokenStrForProbe" in eo.get("m", ""),
            eo)
    except Exception as e:
        chk("X4a remote_error 对 __str__ 抛异常的异常不再二次抛",
            False, "remote_error 自己抛了 %r" % e)
    sb = mk_real_host("x4")
    try:
        sb.start()
        wait_state(sb, "ready", timeout=20)
        res = sb.load(["brokelog"], str(BD), str(UD),
                      {"brokelog": PERMS_ROUTE})
        chk("X4b brokelog 加载成功",
            res.get("results", {}).get("brokelog", {}).get("ok") is True, res)
        rerr = None
        try:
            sb.route("brokelog", "badstr", {})
        except SB.SandboxRemote as e:
            rerr = e
        except SB.SandboxError as e:
            rerr = e
        chk("X4c __str__ 会抛的异常 → 调用方拿到 ok:false t=remote",
            isinstance(rerr, SB.SandboxRemote) and rerr.etype == "remote"
            and "BrokenStr" in rerr.msg, "%r" % (rerr,))
        try:
            r = sb.route("brokelog", "ok_after", {})
            chk("X4d 之后的请求照常应答（调度线程活着）", r == {"still": True}, r)
        except SB.SandboxError as e:
            chk("X4d 之后的请求照常应答（调度线程活着）", False, "抛了 %r" % e)
    finally:
        sb.stop()


def x5():
    """S3：反向 handler 返回超长 / 不可序列化结果 → 宿主收到 ok:false 且
    进程不死；正向 route 的 args 超 8 MB → 调用方拿到 SandboxRemote(proto)。"""
    sb = mk_sandbox("bigrev")
    sb.register_reverse("big_reply", lambda p, a: "x" * (9 * 1024 * 1024))
    sb.register_reverse("unser_reply", lambda p, a: {1, 2, 3})
    sb.start()
    wait_state(sb, "ready")
    r = sb._call("bigrev_big", {}, timeout=10)
    chk("X5a 9MB 反向结果 → 宿主收到 ok:false「太大」、宿主没死",
        r.get("ok_flag") is False and "太大" in str(r.get("em"))
        and sb.state()["state"] == "ready", (r, sb.state()))
    r2 = sb._call("bigrev_unser", {}, timeout=10)
    chk("X5b 不可序列化结果 → 宿主收到 ok:false「无法序列化」、宿主没死",
        r2.get("ok_flag") is False and "无法序列化" in str(r2.get("em"))
        and sb.state()["state"] == "ready", (r2, sb.state()))
    e_args = None
    try:
        sb.route("any", "m", {"pad": "y" * (9 * 1024 * 1024)})
    except SB.SandboxError as e:
        e_args = e
    chk("X5c 正向 args 超 8MB → SandboxRemote(proto)、宿主没死",
        isinstance(e_args, SB.SandboxRemote) and e_args.etype == "proto"
        and sb.state()["state"] == "ready",
        "%r | %s" % (e_args, sb.state()))
    try:
        sb.ping()
        chk("X5d 宿主仍可 ping", True)
    except SB.SandboxError as e:
        chk("X5d 宿主仍可 ping", False, "抛了 %r" % e)
    sb.stop()


def x6():
    """S4：超深嵌套 JSON → dec 抛 ProtoError；真宿主干净退出。"""
    deep = ("[" * 3000) + ("]" * 3000)
    try:
        PP.dec(deep.encode("utf-8"))
        chk("X6a 3000 层嵌套 → dec 抛 ProtoError（不再裸 RecursionError）",
            False, "没有抛")
    except PP.ProtoError:
        chk("X6a 3000 层嵌套 → dec 抛 ProtoError（不再裸 RecursionError）",
            True)
    except RecursionError:
        chk("X6a 3000 层嵌套 → dec 抛 ProtoError（不再裸 RecursionError）",
            False, "仍是 RecursionError")
    except ValueError as e:
        chk("X6a 3000 层嵌套 → dec 抛 ProtoError（不再裸 RecursionError）",
            False, "抛了 ValueError %r" % e)
    host = subprocess.Popen(
        [sys.executable, str(HOST_PY)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, cwd=str(SCRIPTS), env=dict(os.environ),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    EXTRA_PROCS.append(host)
    err = b""
    try:
        try:
            out, err = host.communicate(
                input=deep.encode("utf-8") + b"\n", timeout=15)
        except subprocess.TimeoutExpired:
            kill_tree(host.pid)
            out, err = host.communicate(timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        chk("X6b 真宿主对超深嵌套行干净退出", False, "communicate 异常 %r" % e)
        return
    chk("X6b 真宿主对超深嵌套行干净退出（码 1、无 RecursionError 裸栈）",
        host.returncode == 1 and b"RecursionError" not in err,
        (host.returncode, err[-300:]))


def x7():
    """S5：POOL_SIZE=3，三个慢 handler 并发同时开跑。"""
    chk("X7a POOL_SIZE=3", getattr(SB.PluginSandbox, "POOL_SIZE", None) == 3,
        getattr(SB.PluginSandbox, "POOL_SIZE", None))
    sb = mk_sandbox("par3")

    def _slow(p, a):
        t0 = time.time()
        time.sleep(1.2)
        return {"t0": t0, "i": a.get("i")}
    sb.register_reverse("par_slow", _slow)
    sb.start()
    wait_state(sb, "ready")
    t_start = time.time()
    r = sb._call("par3_go", {}, timeout=15)
    wall = time.time() - t_start
    chk("X7b 三个慢 handler 并发同时开跑（spread < 0.8s）",
        isinstance(r.get("spread"), (int, float)) and r["spread"] < 0.8, r)
    chk("X7c 总墙钟约等于单个 handler 时长（< 2.2s）", wall < 2.2,
        "%.2fs %s" % (wall, r))
    sb.stop()


def x8():
    """S6：别的线程正在拉起时 load() 等它结束，不再抛「未知原因」。"""
    sb = mk_sandbox("slowping")
    th = threading.Thread(target=sb.start, daemon=True)
    th.start()
    time.sleep(0.5)        # 让线程 A 进入拉起（假宿主 ping 慢应答 2.5 秒）
    chk("X8a 另一线程正在拉起（_launching）", bool(sb._launching), sb.state())
    load_err = None
    res = None
    try:
        res = sb.load(["decl"], str(BD), str(UD))
    except SB.SandboxError as e:
        load_err = e
    st = sb.state()
    chk("X8b load() 等待拉起中的线程 → ready 且加载成功",
        load_err is None and st["state"] == "ready" and isinstance(res, dict),
        "%r | %s" % (load_err, st))
    th.join(timeout=10)
    sb.stop()


def x9():
    """S3b：宿主侧对称检查——宿主发出的应答 / 通知 / 反向请求同样受限。"""
    # A/B：真宿主，脚本模式
    sb = mk_real_host("x9")
    store_seen = []
    sb.register_reverse(
        "store", lambda p, a: (store_seen.append((p, a)) or {"ok": True}))
    try:
        sb.start()
        wait_state(sb, "ready", timeout=20)
        res = sb.load(["bigret"], str(BD), str(UD),
                      {"bigret": PERMS_ROUTE})
        chk("X9-0 bigret 加载成功",
            res.get("results", {}).get("bigret", {}).get("ok") is True, res)
        rerr = None
        try:
            sb.route("bigret", "big", {})
        except SB.SandboxError as e:
            rerr = e
        chk("X9a route 返回 9MB → SandboxRemote(remote)「结果太大」",
            isinstance(rerr, SB.SandboxRemote) and rerr.etype == "remote"
            and "结果太大" in rerr.msg, "%r" % (rerr,))
        st = sb.state()
        chk("X9b 宿主没死（ready、crashes 不增）",
            st["state"] == "ready" and st["crashes"] == 0, st)
        try:
            sb.ping()
            chk("X9c 随后 ping 照常", True)
        except SB.SandboxError as e:
            chk("X9c 随后 ping 照常", False, "抛了 %r" % e)
        t0 = time.time()
        r = None
        rerr2 = None
        try:
            r = sb.route("bigret", "store_big", {})
        except SB.SandboxError as e:
            rerr2 = e
        dt = time.time() - t0
        chk("X9d api.store 9MB → 处理器拿到 proto 错误且远快于 120s",
            r is not None and r.get("caught") == "proto" and dt < 60,
            "%r | %.1fs" % (rerr2 or r, dt))
        chk("X9e agent 侧 store handler 未被调（没写值）、宿主仍 ready",
            not store_seen and sb.state()["state"] == "ready",
            (store_seen[:1], sb.state()))
    finally:
        sb.stop()
    # C：进程内单元测试（不起宿主；_PROTO_OUT 换成内存流）
    class _Mem:
        def __init__(self):
            self.buf = bytearray()

        def write(self, b):
            self.buf.extend(b)
            return len(b)

        def flush(self):
            pass

    def _read_res(stream):
        for ln in bytes(stream.buf).split(b"\n"):
            if not ln:
                continue
            try:
                o = PP.dec(ln)
            except PP.ProtoError:
                continue
            if o.get("k") == "res":
                return o
        return None

    def _read_ntf(stream):
        for ln in bytes(stream.buf).split(b"\n"):
            if not ln:
                continue
            try:
                o = PP.dec(ln)
            except PP.ProtoError:
                continue
            if o.get("k") == "ntf":
                return o
        return None

    orig_out = PH._PROTO_OUT
    try:
        mem = _Mem()
        PH._PROTO_OUT = (mem, True)
        sent = PH._send(PP.make_res_ok(7, "x" * (9 * 1024 * 1024)))
        fb = _read_res(mem)
        chk("X9f 超大 res → 换成小错误应答（含「结果太大」）",
            sent is True and fb is not None and fb.get("id") == 7
            and fb.get("ok") is False
            and "结果太大" in (fb.get("e") or {}).get("m", "")
            and len(bytes(mem.buf)) < PP.LINE_MAX,
            (sent, str(fb)[:150], len(bytes(mem.buf))))
        mem = _Mem()
        PH._PROTO_OUT = (mem, True)
        sent = PH._send(PP.make_ntf("log", {"p": "某插件",
                                            "msg": "长" * (9 * 1024 * 1024)}))
        ntf = _read_ntf(mem)
        msg = (ntf or {}).get("a", {}).get("msg", "")
        chk("X9g 超大 ntf → 丢弃并换成短 host log（PLUGIN_HOST_NTF_TOO_LARGE）",
            sent is True and ntf is not None
            and (ntf.get("a") or {}).get("p") == "host"
            and "PLUGIN_HOST_NTF_TOO_LARGE" in msg and len(msg) <= 121
            and len(bytes(mem.buf)) < PP.LINE_MAX,
            (sent, str(ntf)[:150], len(bytes(mem.buf))))
        mem = _Mem()
        PH._PROTO_OUT = (mem, True)
        herr = None
        sent = None
        try:
            sent = PH._send(PP.make_res_ok(8, {1, 2, 3}))
        except Exception as e:
            herr = e
        fb = _read_res(mem)
        chk("X9h 不可序列化 res（set）→ 换成「结果无法序列化」错误应答",
            herr is None and sent is True and fb is not None
            and fb.get("id") == 8 and fb.get("ok") is False
            and "结果无法序列化" in (fb.get("e") or {}).get("m", "")
            and len(bytes(mem.buf)) < PP.LINE_MAX,
            (herr, sent, str(fb)[:150]))
    finally:
        PH._PROTO_OUT = orig_out


def _call_with_limit(fn, limit):
    """把一次可能永久阻塞的调用（无参可调用）放进线程，最多等 limit 秒
    （S3c 基线用：追加前写会卡死在管道上，绝不能在主线程里直接调）。"""
    out = {"err": None, "r": None}

    def _run():
        try:
            out["r"] = fn()
        except Exception as e:
            out["err"] = e

    th = threading.Thread(target=_run, daemon=True)
    t0 = time.time()
    th.start()
    th.join(limit)
    out["seconds"] = time.time() - t0
    out["stuck"] = th.is_alive()
    return out


def _safe_stop(sb, limit=5.0):
    """线程里 stop；卡住（追加前 S3c 场景会死锁）就杀进程并把沙箱从 SBX
    摘除，避免 main 的 finally 再撞同一把锁。返回 stop 是否正常返回。"""
    done = {"v": False}

    def _run():
        try:
            sb.stop()
        finally:
            done["v"] = True

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    th.join(limit)
    if not done["v"]:
        proc = sb._proc
        if proc is not None:
            kill_tree(proc.pid)
        try:
            SBX.remove(sb)
        except ValueError:
            pass
    return done["v"]


def x10():
    """S3c：往宿主 stdin 的写不在调用线程阻塞；清理先杀后关。"""
    # Windows 管道缓冲实测：hung 宿主答完 ping 不再读，测试线程按 4KB 块
    # 直写 stdin（不经 _write），计数到写阻塞为止
    sbm = mk_sandbox("hung")
    sbm.start()
    wait_state(sbm, "ready")
    counter = {"n": 0}

    def _pump(proc):
        try:
            while True:
                proc.stdin.write(b"x" * 4096)
                proc.stdin.flush()
                counter["n"] += 1
        except Exception:
            pass            # 进程被杀 / 管道关闭 → 退出循环

    th = threading.Thread(target=_pump, args=(sbm._proc,), daemon=True)
    th.start()
    last, stable = -1, 0
    deadline = time.time() + 6
    while time.time() < deadline:
        time.sleep(0.2)
        if counter["n"] == last:
            stable += 1
            if stable >= 8:     # 1.6 秒无增长 → 判定已阻塞
                break
        else:
            stable = 0
            last = counter["n"]
    size = counter["n"] * 4096
    chk("X10pipe Windows 管道缓冲实测：写满约 %d 字节（%d 个 4KB 块）后阻塞"
        % (size, counter["n"]), size > 0, counter)
    _safe_stop(sbm, 5)

    # A：卡住的写不拖死调用方（X10a/b）与清理（X10c/d）
    sb = mk_sandbox("hung")
    sb.start()
    wait_state(sb, "ready")
    results = [_call_with_limit(
        lambda: sb._call("echo_me", {"pad": "p" * 200000}, timeout=2), 3.2)
        for _ in range(3)]
    chk("X10a 每条大请求都在 3 秒内结束（不卡在写上）",
        all(not r["stuck"] for r in results),
        [round(r["seconds"], 2) for r in results])
    chk("X10b 结束方式都是 SandboxTimeout / SandboxDown",
        len([r for r in results if not r["stuck"]
             and isinstance(r["err"], SB.SandboxError)]) == 3,
        [repr(r["err"])[:60] for r in results])
    stopped = _safe_stop(sb, 5)
    chk("X10c stop() 在 5 秒内返回", stopped, "stop 卡死（追加前死锁）")
    st = sb.state()
    chk("X10d state=stopped 且无残留进程（后台杀进程 15 秒内做完）",
        stopped and st["state"] == "stopped" and _retired_dead(sb, 15), st)

    # B：缓冲填满后靠超时自愈（X10e/f/g）
    sb2 = SB.PluginSandbox(log_fn=LOG.append,
                           stderr_path=str(TMP / "p16f_x10b_stderr.log"),
                           timing=dict(H_TIMING, MSG_TIMEOUT=1,
                                       STUCK_MSG_TIMEOUTS=3),
                           cmd=[sys.executable, str(FAKE_HOST), "hung"])
    SBX.append(sb2)
    sb2.start()
    wait_state(sb2, "ready")
    log_from = len(LOG)
    for _ in range(2):      # 填满管道缓冲
        _call_with_limit(
            lambda: sb2._call("echo_me", {"pad": "p" * 200000}, timeout=2),
            3.2)
    inj = [_call_with_limit(lambda: sb2.inject("group", "99999"), 4)
           for _ in range(3)]
    chk("X10e 缓冲填满后 3 次 inject 仍在 4 秒内结束",
        all(not r["stuck"] for r in inj),
        [round(r["seconds"], 2) for r in inj])
    st = wait_state(sb2, "ready", timeout=12)
    chk("X10f 第 3 次消息链超时触发杀进程（crashes=1、日志有 _KILL）",
        st["crashes"] == 1
        and any("PLUGIN_SANDBOX_KILL" in x for x in LOG[log_from:]), st)
    chk("X10g 自动重启回 ready（restarts≥1）",
        st["state"] == "ready" and st["restarts"] >= 1, st)
    _safe_stop(sb2, 5)

    # C：M2 回归不退步（沿用 X2 的抓包手法）
    tap = TMP / "p16f_x10_tap.log"
    sb3 = mk_sandbox("m2", arg2=str(tap))
    done = []

    def _stale(p, a):
        time.sleep(1.5)
        done.append(True)
        return {"STALE-PAYLOAD-MARKER": True}

    sb3.register_reverse("m2slow", _stale)
    sb3.register_reverse("m2slow2",
                         lambda p, a: {"pong": True, "n": a.get("n")})
    sb3.start()
    wait_state(sb3, "ready")
    try:
        sb3._call("m2_old", {}, timeout=5)
    except SB.SandboxError:
        pass
    wait_until(lambda: bool(done), timeout=8)
    st = wait_state(sb3, "ready", timeout=10)
    tap_text = ""
    try:
        tap_text = tap.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    chk("X10h 迟到的旧应答不进新宿主的 stdin（M2 不退步）",
        st["state"] == "ready" and "STALE-PAYLOAD-MARKER" not in tap_text
        and "RES id=1 " not in tap_text,
        [x for x in tap_text.splitlines() if x.startswith("RES")][:6])
    r = sb3._call("m2_probe", {}, timeout=10)
    chk("X10i 新宿主自己的反向请求照常应答（池线程活着）",
        r.get("rev_ok") is True
        and r.get("rev_r") == {"pong": True, "n": 0}, r)
    _safe_stop(sb3, 5)

    # D：写线程遇错不死（绕过 _write 的存活检查直接塞已退出进程的消息）
    sba = mk_sandbox("echo")
    sba.start()
    wait_state(sba, "ready")
    dead = sba._proc
    sba.stop()
    sbb = mk_sandbox("echo")
    sbb.start()
    wait_state(sbb, "ready")
    wq = getattr(sbb, "_wq", None)
    if wq is None:
        chk("X10j 写线程遇错不死、新会话照常送达", False,
            "没有写线程队列（追加前）")
    else:
        wq.put((dead, b"junk-not-json\n"))
        time.sleep(0.3)
        try:
            r = sbb._call("echo_me", {"x": 1}, timeout=5)
            ok = r.get("m") == "echo_me"
            err = None
        except SB.SandboxError as e:
            ok = False
            err = e
        chk("X10j 写线程遇错不死、新会话照常送达", ok,
            "%r" % (err,))
    sbb.stop()


def group_x():
    for fn in (x1, x2, x3, x4, x5, x6, x7, x8, x9, x10):
        try:
            fn()
        except Exception as e:
            chk("X 组 %s 未完成" % fn.__name__, False, "异常 %r" % e)


# ---------------- Y 组（状态机第三版） ----------------
def y_restart():
    """Y-restart（二轮复审必须修-1）：自动重启正在拉起（启动 ping 要 2.5 秒）
    时别的线程调 load()。修前：load() 里的 start() 误判「没有拉起在进行」，
    自己再拉一个，两个拉起互相拆台，状态机停在 backoff。"""
    for i in range(4):
        sb = mk_sandbox("slowping_die")
        sb.start()
        wait_state(sb, "ready")
        mark = len(LOG)
        # 宿主自退 → EOF → 记崩溃 → 退避 0.4 秒 → 自动重启（ping 慢 2.5 秒）
        _call_with_limit(lambda: sb._call("die", {}, timeout=5), 8)
        in_window = wait_until(
            lambda: sb.state()["state"] == "starting", timeout=10)
        ld = _call_with_limit(
            lambda: sb.load(["p"], str(BD), str(UD)), 30
        ) if in_window else None
        st = wait_state(sb, "ready", timeout=15)
        n_start = sum(1 for x in LOG[mark:]
                      if x.startswith("PLUGIN_SANDBOX_START"))
        chk("Y-restart-%d 自动重启的拉起窗口里调 load()：最终回 ready、"
            "期间只拉起一次" % i,
            bool(in_window) and ld is not None and not ld["stuck"]
            and ld["err"] is None and st["state"] == "ready"
            and st["restarts"] == 1 and n_start == 1,
            {"in_window": bool(in_window),
             "load_err": repr(ld["err"])[:80] if ld else "没进窗口",
             "state": st, "start 行数": n_start})
        sb.stop()


def y_window():
    """Y-window（二轮复审必须修-3）：stop() / 崩满落进「重启线程已通过检查、
    还没进拉起」的窗口。修前：重启线程照常拉起，stop() 返回后宿主复活、
    gave_up 被覆盖成 ready。用包一层的 _launch 在入口同步注入（确定性复现，
    不靠时序）。"""
    sb = mk_sandbox("crash")
    sb.start()
    wait_state(sb, "ready")
    mark = len(LOG)
    fired = {"v": False}
    orig = sb._launch

    def _inject(why):
        if why == "restart" and not fired["v"]:
            fired["v"] = True
            sb.stop()       # stop() 整体跑完之后，重启线程才继续进真正的拉起
        return orig(why)

    sb._launch = _inject
    _call_with_limit(lambda: sb._call("die", {}, timeout=5), 8)
    time.sleep(2.0)
    st = sb.state()
    tags = [x.split(" ", 1)[0] for x in LOG[mark:]]
    seq_ok = False
    if "PLUGIN_SANDBOX_STOP" in tags and "PLUGIN_SANDBOX_LAUNCH_ABORT" in tags:
        after = tags[tags.index("PLUGIN_SANDBOX_STOP"):]
        seq_ok = (after.count("PLUGIN_SANDBOX_LAUNCH_ABORT") == 1
                  and "PLUGIN_SANDBOX_READY" not in after
                  and "PLUGIN_SANDBOX_START" not in after)
    chk("Y-window-1 stop() 落进重启窗口：拉起被放弃，之后不复活",
        fired["v"] and st["state"] == "stopped" and st["restarts"] == 0
        and seq_ok, {"state": st, "tags": tags})
    chk("Y-window-2 stop() 之后没有活着的宿主", _retired_dead(sb, 15))

    sb2 = mk_sandbox("crash")
    sb2.start()
    wait_state(sb2, "ready")
    fired2 = {"v": False}
    orig2 = sb2._launch

    def _inject2(why):
        if why == "restart" and not fired2["v"]:
            fired2["v"] = True
            # 模拟同一窗口里别的线程又报了两次崩溃 → 窗口内崩满（H_TIMING：3 次）
            sb2._on_crash("模拟并发崩溃", launching=True)
            sb2._on_crash("模拟并发崩溃", launching=True)
        return orig2(why)

    sb2._launch = _inject2
    _call_with_limit(lambda: sb2._call("die", {}, timeout=5), 8)
    time.sleep(2.0)
    st2 = sb2.state()
    chk("Y-window-3 崩满落进重启窗口：gave_up 不被覆盖（仍 gave_up、没拉起过）",
        fired2["v"] and st2["state"] == "gave_up" and st2["restarts"] == 0
        and st2["crashes"] == 3, st2)
    chk("Y-window-4 崩满之后没有活着的宿主", _retired_dead(sb2, 15))
    sb.stop()
    sb2.stop()

    # ③ 拉起期间状态被置成 gave_up（注入；生产里 gave_up 只会经 _on_crash 设置、
    # 那条路自己会作废会话）、随后启动 ping 没应答：刚起的进程也要被收掉
    # （收口审查应当修-1——_on_crash 对 gave_up 态直接返回，没人收它）
    sb3 = mk_sandbox("slowping", timing_extra=dict(START_TIMEOUT=1))   # ping 要 2.5 秒才答
    orig_call = sb3._call

    def _call_inject(method, args, timeout, allow_starting=False):
        if method == "ping":
            with sb3._life:
                sb3._state = "gave_up"          # 模拟别的途径把状态置成「已放弃」
        return orig_call(method, args, timeout, allow_starting=allow_starting)

    sb3._call = _call_inject
    sb3.start()
    launched = list(sb3._retired)
    chk("Y-window-5 ping 没应答且状态已是 gave_up：刚起的进程被收掉（不挂在实例上）",
        sb3._proc is None and len(launched) == 1,
        {"还挂在实例上": sb3._proc is not None, "交出去结束的个数": len(launched)})
    chk("Y-window-6 那个进程 15 秒内退出、状态仍是 gave_up",
        _retired_dead(sb3, 15) and sb3.state()["state"] == "gave_up", sb3.state())
    sb3.stop()


def y_retired():
    """Y-retired（收口审查应当修-2）：反复启停同一个实例，「已交出去结束的进程」
    表不随启停次数累积——已经退出的在下次摘会话时摘掉（Popen 对象握着进程句柄）。"""
    sb = mk_sandbox("echo")
    ok = True
    for _ in range(3):
        sb.start()
        wait_state(sb, "ready", timeout=15)
        sb.stop()
        if not _retired_dead(sb, 15):
            ok = False
            break
    chk("Y-retired 启停三轮之后表里只剩最近一个（已退出的被摘掉）",
        ok and sb.state()["state"] == "stopped" and len(sb._retired) == 1
        and all(p.poll() is not None for p in sb._retired),
        [(p.pid, p.poll()) for p in sb._retired])


def y_orphan():
    """Y-orphan（二轮复审必须修-2）：插件起了继承协议管道两端的长命孙进程
    （中间进程立刻退出 → 孙进程是孤儿，taskkill /T 杀不到它），宿主随后假死、
    管道写满、被强杀。孤儿活着期间：state() / stop() 不卡；旧写线程卡在旧
    管道上被弃掉，自动重启后的新会话有自己的写线程，照常可用。"""
    sb = mk_sandbox("orphan", timing_extra=dict(MSG_TIMEOUT=1,
                                                STUCK_MSG_TIMEOUTS=2,
                                                BACKOFF=(0.5,) * 7))
    pre = "sbx-writer-%x-" % (id(sb) & 0xFFFF)
    old_writer = pre + "1"
    sb.start()
    wait_state(sb, "ready")
    host0 = sb._proc
    r = _call_with_limit(lambda: sb._call("arm", {}, timeout=25), 30)
    arm = r["r"] if (not r["stuck"] and r["err"] is None) else None
    gp = (arm or {}).get("grandchild_pid") or -1
    if gp <= 0:
        chk("Y-orphan-0 造出孤儿孙进程", False,
            {"err": repr(r["err"])[:80], "r": arm})
        _safe_stop(sb, 10)
        return
    ORPHANS.append(gp)
    chk("Y-orphan-0 造出孤儿孙进程（中间进程已退出，孙进程继承协议管道两端）",
        _alive(gp) and arm.get("mid_rc") == 0, arm)
    # 宿主答完 hog 就不再读 stdin（假死）；两次大请求把 4096 字节的管道写满
    sb._call("hog", {}, timeout=5)
    for _ in range(2):
        _call_with_limit(
            lambda: sb._call("echo_me", {"pad": "p" * 200000}, timeout=2), 3.2)
    inj = [_call_with_limit(lambda: sb.inject("group", "99999"), 4)
           for _ in range(2)]
    chk("Y-orphan-1 宿主假死＋管道写满：两次 inject 都只等消息超时就返回"
        "（第 2 次触发崩溃，杀进程不占调用线程）",
        all(not x["stuck"] and isinstance(x["err"], SB.SandboxTimeout)
            and x["seconds"] < 1.8 for x in inj),
        [(round(x["seconds"], 2), type(x["err"]).__name__) for x in inj])
    s1 = _call_with_limit(lambda: sb.state(), 1.5)
    chk("Y-orphan-2 崩溃刚触发时 state() 立刻返回（状态锁没被清理占着）",
        not s1["stuck"], round(s1["seconds"], 2))
    gone = wait_until(lambda: host0.poll() is not None, timeout=20)
    chk("Y-orphan-3 后台杀进程做完：旧宿主已退出、孤儿孙进程还活着",
        gone and _alive(gp), {"旧宿主已退出": bool(gone),
                              "孤儿活着": _alive(gp)})
    st = wait_state(sb, "ready", timeout=20)
    chk("Y-orphan-4 孤儿还活着时自动重启回 ready（新宿主是新进程）",
        st["state"] == "ready" and st["restarts"] == 1
        and sb._proc is not host0, st)
    new_writers = [t.name for t in threading.enumerate()
                   if t.name.startswith(pre) and t.name != old_writer]
    chk("Y-orphan-5 旧写线程卡在旧管道上（还活着），新会话另起了一个写线程",
        _thread_alive(old_writer) and len(new_writers) == 1,
        [old_writer, new_writers])
    pr = _call_with_limit(lambda: sb.ping(), 10)
    er = _call_with_limit(lambda: sb._call("echo_me", {"x": 1}, timeout=5), 8)
    chk("Y-orphan-6 新会话照常可用（ping 与请求都通）",
        not pr["stuck"] and pr["err"] is None
        and not er["stuck"] and er["err"] is None
        and (er["r"] or {}).get("ready") is True,
        [repr(pr["err"])[:60], repr(er["err"])[:60], er["r"]])
    stopped = _safe_stop(sb, 5)
    chk("Y-orphan-7 孤儿还活着时 stop() 5 秒内返回、状态 stopped",
        stopped and sb.state()["state"] == "stopped", sb.state())
    kill_tree(gp)
    ORPHANS.remove(gp)
    chk("Y-orphan-8 收尾：杀掉孤儿孙进程后不留活着的宿主进程",
        _retired_dead(sb, 20),
        [p.pid for p in sb._retired if p.poll() is None])


def y_async():
    """Y-async（D2 审查应-1）：杀进程不在调用线程上做、也不占状态锁。"""
    # ① 消息链连续超时触发崩溃的那一次：只等消息超时，不再加 taskkill 的 2–5 秒
    sb = mk_sandbox("hung", timing_extra=dict(MSG_TIMEOUT=1,
                                              STUCK_MSG_TIMEOUTS=2))
    sb.start()
    wait_state(sb, "ready")
    p0 = sb._proc
    for _ in range(2):
        _call_with_limit(
            lambda: sb._call("echo_me", {"pad": "p" * 200000}, timeout=2), 3.2)
    durs = []
    for _ in range(2):
        t0 = time.time()
        try:
            sb.inject("group", "99999")
        except SB.SandboxError:
            pass
        durs.append(round(time.time() - t0, 2))
    chk("Y-async-1 连续消息链超时触发崩溃：两次 inject 各约 1 秒返回"
        "（杀进程在后台）", all(d < 1.8 for d in durs), durs)
    s1 = _call_with_limit(lambda: sb.state(), 1.0)
    chk("Y-async-2 崩溃刚触发时 state() 1 秒内返回（状态锁没被杀进程占着）",
        not s1["stuck"], round(s1["seconds"], 2))
    kill_logged = wait_until(
        lambda: any("PLUGIN_SANDBOX_KILL" in x for x in LOG[-40:]), timeout=5)
    chk("Y-async-3 后台线程记了 KILL、旧宿主 20 秒内退出",
        kill_logged and wait_until(lambda: p0.poll() is not None, timeout=20),
        [x for x in LOG[-40:] if "KILL" in x][:2])
    st = wait_state(sb, "ready", timeout=20)
    chk("Y-async-4 之后自动重启回 ready", st["state"] == "ready", st)
    sb.stop()

    # ② tick 超时路径同理
    sb2 = mk_sandbox("hang_tick", timing_extra=dict(TICK_TIMEOUT=2))
    sb2.start()
    wait_state(sb2, "ready")
    t0 = time.time()
    timed_out = False
    try:
        sb2.tick()
    except SB.SandboxTimeout:
        timed_out = True
    dur = time.time() - t0
    chk("Y-async-5 tick 超时：只等 tick 上限就返回（不加上杀进程的时间）",
        timed_out and dur < 2 + 1.5, round(dur, 2))
    wait_state(sb2, "ready", timeout=20)
    sb2.stop()


def y_tree():
    """Y-tree：结束宿主时把它还活着的后代（子进程、孙进程）一起带走，
    不依赖 taskkill，整棵树远快于 taskkill 的 2–5 秒。"""
    sb = mk_sandbox("tree")
    sb.start()
    wait_state(sb, "ready")
    r = _call_with_limit(lambda: sb._call("spawn_chain", {}, timeout=25), 30)
    arm = r["r"] if (not r["stuck"] and r["err"] is None) else None
    child = (arm or {}).get("child") or -1
    grand = (arm or {}).get("grand") or -1
    for pid in (child, grand):
        if pid > 0:
            ORPHANS.append(pid)       # 兜底：下面的断言失败也要清掉
    chk("Y-tree-0 宿主起出了子进程与孙进程（都活着）",
        child > 0 and grand > 0 and _alive(child) and _alive(grand), arm)
    if child <= 0 or grand <= 0:
        _safe_stop(sb, 10)
        return
    host = sb._proc
    t0 = time.time()
    sb._on_crash("Y-tree 测试")      # 按崩溃处理 → 后台结束整棵进程树
    gone = wait_until(lambda: host.poll() is not None, timeout=10)
    dt = time.time() - t0
    wait_until(lambda: not _alive(child) and not _alive(grand), timeout=5)
    chk("Y-tree-1 宿主结束后子进程、孙进程也都退出了（不依赖 taskkill）",
        gone and not _alive(child) and not _alive(grand),
        {"宿主已退出": bool(gone), "子进程活着": _alive(child),
         "孙进程活着": _alive(grand)})
    chk("Y-tree-2 整棵树 3 秒内结束", gone and dt < 3.0, round(dt, 2))
    for pid in (child, grand):
        ORPHANS.remove(pid)
    st = wait_state(sb, "ready", timeout=20)
    chk("Y-tree-3 之后自动重启回 ready", st["state"] == "ready", st)
    sb.stop()


def y_reserr():
    """Y-reserr（二轮复审应当修-6）：反向请求的错误应答——说明超过单行上限、
    方法名超长、异常只有基类——都要有一条应答回去，宿主不能干等。"""
    def _raise_big(p, a):
        raise SB.SandboxRemote("remote", "x" * (9 * 1024 * 1024))

    def _raise_base(p, a):
        raise SB.SandboxError("基类异常")

    sb = mk_sandbox("revany")
    sb.register_reverse("y_bigerr", _raise_big)
    sb.register_reverse("y_baseerr", _raise_base)
    sb.start()
    wait_state(sb, "ready")

    def rev(method, timeout=8):
        return _call_with_limit(
            lambda: sb._call("rev", {"method": method}, timeout=timeout),
            timeout + 2)

    r1 = rev("y_bigerr")
    chk("Y-reserr-1 错误说明 9MB（超过单行上限）：截短后照常有应答",
        not r1["stuck"] and r1["err"] is None
        and (r1["r"] or {}).get("ok_flag") is False
        and (r1["r"] or {}).get("et") == "remote"
        and 0 < (r1["r"] or {}).get("elen", 0) <= 2000,
        [repr(r1["err"])[:60], r1["r"]])
    r2 = rev("不存在的反向方法" * 8000)
    chk("Y-reserr-2 未登记且名字 64K 字：noent 应答照常、说明是截短的",
        not r2["stuck"] and r2["err"] is None
        and (r2["r"] or {}).get("et") == "noent"
        and 0 < (r2["r"] or {}).get("elen", 0) <= 2000,
        [repr(r2["err"])[:60], r2["r"]])
    r3 = rev("y_baseerr")
    chk("Y-reserr-3 异常基类（没有 etype/msg 属性）：remote＋原文案",
        not r3["stuck"] and r3["err"] is None
        and (r3["r"] or {}).get("et") == "remote"
        and (r3["r"] or {}).get("em") == "基类异常",
        [repr(r3["err"])[:60], r3["r"]])
    sb.stop()


def group_y():
    for fn in (y_restart, y_window, y_tree, y_orphan, y_async, y_reserr,
               y_retired):
        try:
            fn()
        except Exception as e:
            chk("Y 组 %s 未完成" % fn.__name__, False, "异常 %r" % e)


# ---------------- W 组（父进程看护） ----------------
def group_w():
    if not HOST_PY.is_file():
        chk("W-0 真宿主模块存在", False, HOST_PY)
        return
    dummy = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(0)"],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    EXTRA_PROCS.append(dummy)
    dummy.wait()
    dead_pid = dummy.pid
    env = dict(os.environ)
    host = subprocess.Popen(
        [sys.executable, str(HOST_PY), "--parent-pid", str(dead_pid)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, cwd=str(SCRIPTS), env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    EXTRA_PROCS.append(host)
    deadline = time.time() + 8
    while host.poll() is None and time.time() < deadline:
        time.sleep(0.2)
    chk("W-1 父进程没了 → 宿主几秒内自退", host.poll() is not None,
        "returncode=%s" % host.poll())


# ---------------- A 组（qq_app 分支，静态 ast） ----------------
def group_a():
    src = (SCRIPTS / "qq_app.py").read_text(encoding="utf-8")
    tree = ast.parse(src, "qq_app.py")
    fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_run_service":
            fn = node
            break
    if fn is None:
        chk("A-0 _run_service 存在", False)
        return
    consts = [n.value for n in ast.walk(fn)
              if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    main_calls = [n for n in ast.walk(fn)
                  if isinstance(n, ast.Call)
                  and isinstance(n.func, ast.Attribute)
                  and n.func.attr == "main"
                  and isinstance(n.func.value, ast.Name)
                  and n.func.value.id == "ph"]
    doc = ast.get_docstring(fn) or ""
    chk("A-1 有 \"plugins\" 分支", "plugins" in consts)
    chk("A-2 分支调用 qq_plugin_host 的 main（import as ph）",
        bool(main_calls), len(main_calls))
    chk("A-3 docstring 服务列表补了 plugins", "plugins" in doc)
    chk("A-4 原有 worker 分支未动", "worker" in consts)


# ---------------- R 组（护栏不误伤） ----------------
def group_r():
    if not HOST_PY.is_file():
        chk("R-0 真宿主模块存在", False, HOST_PY)
        return
    env = dict(os.environ)
    p = subprocess.Popen([sys.executable, str(R_PROBE), str(SCRIPTS)],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         cwd=str(TMP), env=env, text=True, encoding="utf-8",
                         errors="replace",
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    EXTRA_PROCS.append(p)
    try:
        out, _ = p.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        kill_tree(p.pid)
        out, _ = p.communicate(timeout=5)
    lines = out.strip().splitlines()
    vals = {}
    for ln in lines:
        parts = ln.split(" ", 2)
        if len(parts) >= 2:
            vals.setdefault(parts[0], []).append(ln)
    chk("R-1 护栏插在 sys.meta_path 最前",
        vals.get("GUARD_AT_FRONT") == ["GUARD_AT_FRONT OK"], lines[:6])
    for mod in ("json", "importlib", "os", "qq_common"):
        chk("R-2 放行 %s" % mod,
            ("IMPORT_OK %s" % mod) in vals.get("IMPORT_OK", []), lines)
    chk("R-3 qq_tools 被拦（文案含「插件沙箱」）",
        vals.get("BLOCK_OK") == ["BLOCK_OK True"], lines)
    chk("R-4 无 IMPORT_FAIL",
        not any(k.startswith("IMPORT_FAIL") or k == "IMPORT_FAIL"
                for k in vals), lines)


def main():
    setup_files()
    try:
        for fn in (group_p, group_h, group_e, group_x, group_y, group_w, group_a,
                   group_r):
            try:
                fn()
            except Exception as e:
                chk("%s 组未完成" % fn.__name__.replace("group_", "").upper(),
                    False, "异常 %r" % e)
    finally:
        # 收尾：先停沙箱，再补刀直接起的子进程；然后核对无残留
        for sb in SBX:
            try:
                sb.stop()
            except Exception:
                pass
        for pid in ORPHANS:
            try:
                kill_tree(pid)
            except Exception:
                pass
        # 杀进程在后台线程里做（taskkill 实测 2–5 秒）：等它们做完再核对残留
        wait_until(lambda: all(p.poll() is not None
                               for sb in SBX
                               for p in getattr(sb, "_retired", [])),
                   timeout=30, interval=0.1)
        for p in EXTRA_PROCS:
            try:
                if p.poll() is None:
                    kill_tree(p.pid)
            except Exception:
                pass
        time.sleep(0.3)
        residue = []
        for sb in SBX:
            proc = getattr(sb, "_proc", None)
            if proc is not None and proc.poll() is None:
                residue.append(proc.pid)
            for p in getattr(sb, "_retired", []):
                if p.poll() is None:
                    residue.append(p.pid)
        chk("Z-1 全部宿主子进程无残留", not residue, residue)
        for p in EXTRA_PROCS:
            try:
                if p.poll() is None:
                    residue.append(p.pid)
            except Exception:
                pass
        chk("Z-2 直接子进程无残留", not residue, residue)
        shutil.rmtree(TMP, ignore_errors=True)

    total = len(fails)
    print("SUMMARY %s failed=%d" % ("FAIL" if total else "PASS", total))
    sys.exit(1 if total else 0)


if __name__ == "__main__":
    main()
