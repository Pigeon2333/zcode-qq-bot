#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_sandbox.py — 沙盒试聊的独立临时沙盒栈（WP-35 A 段，管理台进程内用）

在正在运行的生产那套之外另起一套独立的临时栈：假协议端（mock_onebot）＋
daemon ＋ agent 三个子进程，全部装进一个 Windows 作业对象
（JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE）——管理台进程一退出（包括崩溃）系统就
结束它们，不留孤儿。数据目录在系统临时目录下独立生成（zcode-qq-bot-sandbox-
前缀），端口全部现取空闲端口且避开生产端口。生产那套的进程、端口、数据目录
一概不动；沙盒 daemon 只连假协议端，发不出任何真实 QQ 消息。

数据目录种法（生产数据目录只读；东西只写进沙盒目录）：
  - app_config.json：从 C.DEFAULT_CONFIG 深拷贝起（不复制生产那份），只改
    本模块点名的键；protocol_backend=external_ws 直连假协议端；task_workspace
    /backup_dir/logs_dir 指到沙盒目录下的子目录（这三个键留空会落到用户主目录
    下的真实数据目录，绝不能留空）；
  - 令牌：WS 令牌与控制令牌各现生成（token_hex(32)），写进沙盒目录的
    ws_token 与 token 两个文件，也带进启动参数；只存在于内存与沙盒目录；
  - 模型与人设：model_chain.json、model_routes.json、api_keys.json、
    zhipu_api_key、personas/collection.json、persona_routes.json、styles/ 整个
    目录、记忆流（memory_stream.jsonl，与 qq_admin_ui.MEMORY_STREAM_PATH 同
    源）——存在哪个复制哪个，原样；
  - reply_config.json：复制生产那份再改——删掉 voice 整节（里面有密钥），点名
    的对外功能键一律 False，其余键原样；
  - plugins_state.json：扫描到的全部插件名一律 False（不靠默认值：有插件默认
    是开的）；
  - 不复制：private_config.json、mcp.json、群白名单与群模式、表情包库、定时
    任务、ZCode 相关的任何东西、任何日志。

管理台接线（B 段做；本模块是后端栈）：
    import qq_sandbox
    qq_sandbox.SANDBOX.key_check = <管理台「有可用模型密钥」的判断函数>
    qq_sandbox.SANDBOX.start() / .send(text) / .history(since) / .stop()
    管理台退出路径调 qq_sandbox.SANDBOX.shutdown()（幂等）；
    启动流程的后台线程跑 qq_sandbox.sweep()（清扫无主/过期沙盒目录）。
"""
import copy
import ctypes
import http.client
import json
import os
import random
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes

import mock_onebot
import qq_common as C
import qq_proctree
import qq_services as S

# 沙盒数据目录前缀（sweep 只按这个前缀找，不碰别的目录）
SANDBOX_PREFIX = "zcode-qq-bot-sandbox-"
# 生产端口表：沙盒的任何端口都不许等于其中之一
PROD_PORTS = frozenset((3001, 3002, 39763, 39764, 39765, 6099, 9880))
# 试聊者的假号（owner_qq；注入的私聊事件 user_id 也是它）
OWNER_QQ = "10001"
# 沙盒里机器人的假号（self_id；与 mock_onebot.get_login_info 的沙盒账号一致）
FAKE_BOT_QQ = 10000
# 就绪总超时（秒）：假协议端两端口 → daemon /health/live → agent /health/live
# → daemon /status 的 ws_connected 为真
READY_TIMEOUT_SEC = 60.0
# 优雅停每个组件的等待秒数
STOP_GRACE_SEC = 3.0
# shutdown()（退出路径）总等待上限（秒）
SHUTDOWN_MAX_SEC = 10.0
# sweep：目录创建超过这个秒数一律删（哪怕进程号还活着）
SWEEP_MAX_AGE_SEC = 24 * 3600

# reply_config.json 里进沙盒一律写成 False 的对外功能键（WP-35 派单第 2f 条）
REPLY_CONFIG_OFF_KEYS = (
    "sticker_rate_enabled",
    "web_search_enabled",
    "tool_web_fetch_enabled",
    "draw_enabled",
    "task_bridge_enabled",
    "remote_control_enabled",
    "daily_review_enabled",
    "proactive_groups_enabled",
    "proactive_private_enabled",
    "nudge_enabled",
    "nudge_group_enabled",
    "member_profiles_enabled",
    "env_pulse_enabled",
    "bili_scroll_enabled",
    "bili_share_enabled",
    "context_log_enabled",
)

# error 只用固定的几句中文：任何异常都不许把令牌、端口号、路径带进文案
ERR_NO_KEY = "没有可用的模型密钥"
ERR_START = "沙盒启动失败，请重试"
ERR_NOT_RUNNING = "沙盒没有在运行"
ERR_EMPTY_TEXT = "发送内容不能是空的"
ERR_SEND = "沙盒发送失败，请重试"
ERR_STOP = "沙盒停止失败，请重试"

# 记忆流源文件：与 qq_admin_ui.MEMORY_STREAM_PATH 同源（管理台里那条常量就是
# DATA_DIR/memory_stream.jsonl）。不 import 管理台——它 import 本模块，会成环。
MEMORY_STREAM_PATH = os.path.join(C.DATA_DIR, "memory_stream.jsonl")

# 沙盒里要现取的七个端口（free_port 顺序即此序）
_PORT_NAMES = ("mock_ws", "mock_api", "daemon", "agent_admin", "ui",
               "napcat_ws", "llonebot_ws")


# ---------------------------------------------------------------------------
# Windows 作业对象：三个子进程全装进去，管理台进程一退出系统就结束它们
# ---------------------------------------------------------------------------

_JOB_KILL_ON_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFO = 9


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _BASIC_LIMIT_INFORMATION(ctypes.Structure):
    # 64 位下的自然对齐：LONGLONG×2、DWORD、SIZE_T×2、DWORD、SIZE_T、DWORD×2
    # —— 与 winbase.h 的 JOBOBJECT_BASIC_LIMIT_INFORMATION 布局一致
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateJobObjectW.restype = wintypes.HANDLE
_k32.CreateJobObjectW.argtypes = [wintypes.LPCVOID, wintypes.LPCWSTR]
_k32.SetInformationJobObject.restype = wintypes.BOOL
_k32.SetInformationJobObject.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
_k32.AssignProcessToJobObject.restype = wintypes.BOOL
_k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]


def _job_create():
    """建 Windows 作业对象（KILL_ON_JOB_CLOSE）。失败返回 None——调用方据此
    让沙盒不启动（宁可不起，不留孤儿）。"""
    try:
        h = _k32.CreateJobObjectW(None, None)
        if not h:
            return None
        info = _EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_KILL_ON_CLOSE
        if not _k32.SetInformationJobObject(
                h, _JOB_OBJECT_EXTENDED_LIMIT_INFO, ctypes.byref(info),
                ctypes.sizeof(info)):
            _k32.CloseHandle(h)
            return None
        return h
    except Exception:
        return None


def _job_assign(job, proc):
    """把子进程分配进作业对象；失败返回 False（调用方按「沙盒不启动」收尾）。"""
    try:
        handle = int(getattr(proc, "_handle", 0) or 0)
        if not handle:
            return False
        return bool(_k32.AssignProcessToJobObject(job, handle))
    except Exception:
        return False


def _job_close(job):
    """关作业对象句柄：KILL_ON_JOB_CLOSE 之下，关掉最后一份句柄＝系统结束
    里面还活着的进程（优雅停之后的兜底）。"""
    try:
        if job:
            _k32.CloseHandle(job)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 端口 / HTTP 探测 / 进程拉起（模块级小函数：测试在这些名字上打桩）
# ---------------------------------------------------------------------------

_USED_PORTS = set()


def free_port():
    """现取空闲端口：bind(0) 让内核分配，避开生产端口与本进程已发过的号
    （同一进程内多次取号互不相同）。"""
    for _ in range(200):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", 0))
            p = int(s.getsockname()[1])
        finally:
            s.close()
        if p not in PROD_PORTS and p not in _USED_PORTS:
            _USED_PORTS.add(p)
            return p
    raise RuntimeError("no free port available")


def port_open(port):
    s = socket.socket()
    s.settimeout(1.0)
    try:
        s.connect(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _http_json(port, method, path, body=None, timeout=6, headers=None):
    """本机回环 JSON 请求（与 qq_services.http_json 同做法）。"""
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json"} if payload else {}
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=payload, headers=hdrs)
        return json.loads(conn.getresponse().read().decode("utf-8"))
    finally:
        conn.close()


def _sandbox_root():
    """沙盒目录所在的系统临时根（sweep 的扫描范围；测试注入点）。"""
    return tempfile.gettempdir()


def _new_sandbox_dir():
    return tempfile.mkdtemp(prefix=SANDBOX_PREFIX)


def _remove_tree(path):
    """删沙盒目录；删不掉不抛（文件被占等），留给 sweep。"""
    shutil.rmtree(path, ignore_errors=True)


def _dir_expired(path):
    """目录本身的修改时间超过 SWEEP_MAX_AGE_SEC（owner.json 缺失或残缺时的兜底）。"""
    try:
        return (time.time() - os.path.getmtime(path)) > SWEEP_MAX_AGE_SEC
    except OSError:
        return False


def _pid_alive(pid):
    """进程号还活着吗。判不出（异常/值不合法）回 None——sweep 对判不出的不碰。"""
    try:
        return bool(qq_proctree._proc_alive(int(pid)))
    except Exception:
        return None


def _plugin_names():
    """装进沙盒的插件名单＝扫描到的全部插件名（管理台进程里 scan 是只读的；
    与 qq_admin_ui 各插件接口同做法：现场 PluginHost().scan()）。"""
    try:
        import qq_plugins
        return sorted(qq_plugins.PluginHost().scan().keys())
    except Exception:
        return []


def _argv_for(script_name, service, args):
    """命令行形态照 qq_services._spawn：冻结＝主 exe 分身（--service <名>）＋
    参数；脚本＝python.exe＋脚本路径＋参数。"""
    if getattr(sys, "frozen", False):
        return [os.path.abspath(sys.executable), "--service", service] + list(args)
    return [S.PY_EXE, os.path.join(C.SCRIPTS_DIR, script_name)] + list(args)


def _spawn(argv, cwd, log_path, env):
    """Popen 一发一收：stdout/stderr 追加到沙盒 logs 下各自的日志，父进程随即
    关掉自己的日志句柄（子进程已继承）。照 qq_services._spawn 的写法
    （CREATE_NO_WINDOW），但不走它的日志轮转与全局数据目录。"""
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    logf = open(log_path, "a", encoding="utf-8", errors="replace")
    try:
        return subprocess.Popen(argv, cwd=cwd, env=env,
                                stdout=logf, stderr=subprocess.STDOUT,
                                creationflags=S.CREATE_NO_WINDOW)
    finally:
        logf.close()


def _atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _write_owner(sb_dir):
    """owner.json：sweep 靠它判断无主（进程号已不存在）与过期（超 24 小时）。"""
    _atomic_write(os.path.join(sb_dir, "owner.json"), json.dumps(
        {"pid": os.getpid(), "created": int(time.time())}))


def _copy_if_exists(src, dst):
    if os.path.isfile(src):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(src, dst)


def _read_json_file(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 沙盒单例
# ---------------------------------------------------------------------------

class Sandbox(object):
    """一个管理台进程同时最多一套沙盒。start / stop / send / history 之间加锁；
    start 与 stop / shutdown 的流程体再经 _op_lock 串行（stop 会等进行中的
    start 收完尾；shutdown 等不及就直接关作业对象兜底）。"""

    def __init__(self, key_check=None):
        # 「有可用模型密钥」的判断函数占位：由调用方（管理台，B 段）传进来；
        # None＝不做这个检查。A 段冒烟直接赋值打桩。
        self.key_check = key_check
        self._lock = threading.RLock()
        self._op_lock = threading.Lock()
        self._drain_lock = threading.Lock()
        self._state = "stopped"      # stopped | starting | running | error
        self._error = None
        self._dir = ""               # 沙盒数据目录
        self._procs = []             # 拉起顺序＝[mock, daemon, agent]
        self._job = None             # 作业对象句柄（仅内存）
        self._tokens = ("", "")      # (WS 令牌, 控制令牌)——仅内存与沙盒目录
        self._ports = {}             # 端口表——仅内存，不进任何应答
        self._events = []            # 页面事件（用户＋机器人）
        self._cursor = 0             # 已消费的 /sent actions 条数
        self._msg_seq = random.randint(1, 2 ** 30)   # 注入事件 message_id 计数

    # ---- 对页面的接口 ----

    def status(self):
        with self._lock:
            return {"state": self._state, "error": self._error}

    def start(self):
        """启动整套沙盒栈（阻塞到就绪或失败）。已在运行或正在启动时直接返回。"""
        with self._lock:
            if self._state in ("running", "starting"):
                return self.status()
            self._state = "starting"
            self._error = None
        if callable(self.key_check):
            try:
                has_key = bool(self.key_check())
            except Exception:
                has_key = False
            if not has_key:
                with self._lock:
                    self._state = "error"
                    self._error = ERR_NO_KEY
                return self.status()
        self._op_lock.acquire()      # 与 stop / shutdown 串行
        try:
            try:
                self._start_stack()
            except Exception:
                self._abort_start()
                with self._lock:
                    self._state = "error"
                    self._error = ERR_START
        finally:
            self._op_lock.release()
        return self.status()

    def send(self, text):
        """把一句话当作主人发来的私聊注入沙盒栈。"""
        t = str(text or "").strip()
        with self._lock:
            if self._state != "running":
                return {"ok": False, "error": ERR_NOT_RUNNING}
            if not t:
                return {"ok": False, "error": ERR_EMPTY_TEXT}
            api_port = (self._ports or {}).get("mock_api")
            ws_tok = (self._tokens or ("", ""))[0]
            now = int(time.time())
            self._msg_seq += 1          # 在锁里加：两个请求并发时编号不重复
            msg_id = self._msg_seq
        if api_port is None:
            return {"ok": False, "error": ERR_NOT_RUNNING}
        ev = {"time": now, "self_id": FAKE_BOT_QQ,
              "post_type": "message", "message_type": "private",
              "sub_type": "friend", "user_id": int(OWNER_QQ),
              "message": [{"type": "text", "data": {"text": t}}],
              "raw_message": t, "font": 0,
              "sender": {"user_id": int(OWNER_QQ), "nickname": ""},
              "message_id": msg_id}
        try:
            r = _http_json(api_port, "POST", "/inject", {"event": ev},
                           timeout=8,
                           headers={"Authorization": "Bearer %s" % ws_tok})
            if not (isinstance(r, dict) and r.get("injected") is True):
                raise RuntimeError("inject rejected")
        except Exception:
            return {"ok": False, "error": ERR_SEND}
        with self._lock:
            self._events.append({"seq": len(self._events) + 1, "role": "user",
                                 "text": t, "ts": now})
        return {"ok": True}

    def history(self, since=0):
        """页面事件（含本轮拉到的新回复）。用户事件是本进程注入过的；机器人
        事件来自假协议端 /sent 里「发私聊消息」动作的未消费条目。"""
        try:
            since = int(since or 0)
        except (TypeError, ValueError):
            since = 0
        self._drain_sent()
        with self._lock:
            evs = [dict(e) for e in self._events if e["seq"] > since]
            return {"events": evs, "seq": len(self._events)}

    def stop(self):
        """收尾整套沙盒（幂等）。start 正在进行时等它收完再停。"""
        with self._lock:
            st = self._state
            idle = st == "stopped" and not self._procs
        if idle:
            return self.status()
        self._op_lock.acquire()
        try:
            with self._lock:
                if self._state == "stopped" and not self._procs:
                    return self.status()
            return self._teardown(graceful=(st == "running"), total=None)
        finally:
            self._op_lock.release()

    def shutdown(self):
        """退出路径上调用（幂等；最多等 10 秒）。start 正在半路时不再等优雅停：
        直接关作业对象句柄（KILL_ON_JOB_CLOSE 全灭），残留目录交给 sweep。"""
        with self._lock:
            idle = self._state == "stopped" and not self._procs \
                and self._job is None
        if idle:
            return
        if not self._op_lock.acquire(timeout=0.5):
            self._hard_kill()
            return
        try:
            with self._lock:
                st = self._state
            self._teardown(graceful=(st == "running"), total=SHUTDOWN_MAX_SEC)
        finally:
            self._op_lock.release()

    # ---- 启动 ----

    def _start_stack(self):
        sb_dir = _new_sandbox_dir()
        with self._lock:
            self._dir = sb_dir
            self._events = []
            self._cursor = 0
        _write_owner(sb_dir)
        for sub in ("tasks", "backups", "logs"):
            os.makedirs(os.path.join(sb_dir, sub), exist_ok=True)
        ws_tok = secrets.token_hex(32)
        ctl_tok = secrets.token_hex(32)
        with self._lock:
            self._tokens = (ws_tok, ctl_tok)
        # 本进程发过的端口号只在本轮内记着（保证七个互不相同）；进程一起来
        # 端口就被占住，下一轮不必再避让——常驻进程里不清会越积越多
        _USED_PORTS.clear()
        ports = {name: free_port() for name in _PORT_NAMES}
        vals = set(ports.values())
        if len(vals) != len(_PORT_NAMES) or vals & set(PROD_PORTS):
            raise RuntimeError("sandbox port allocation failed")
        with self._lock:
            self._ports = ports
        cfg = self._seed(sb_dir, ports)
        job = _job_create()
        if job is None:
            raise RuntimeError("job object unavailable")
        with self._lock:
            self._job = job
        env = dict(os.environ)
        env["QQBOT_DATA_DIR"] = sb_dir
        specs = (
            ("mock_onebot.py", "mock",
             ["--ws-port", str(ports["mock_ws"]),
              "--api-port", str(ports["mock_api"]), "--token", ws_tok],
             "mock.log"),
            ("qq_daemon.py", "daemon",
             ["--ws-url", "ws://127.0.0.1:%d" % ports["mock_ws"],
              "--ws-token", ws_tok, "--port", str(ports["daemon"]),
              # daemon 的 --media-mode 只认 file / base64：配置里的 auto 要由启动方
              # 按框架算好再传（照 ensure_daemon；原样传 auto 会让 daemon 起不来）
              "--ctl-token", ctl_tok,
              "--media-mode", S.protocol_media_mode(cfg)],
             "daemon.log"),
            ("qq_bot_agent.py", "agent",
             ["--port", str(ports["daemon"]),
              "--admin-port", str(ports["agent_admin"])],
             "agent.log"),
        )
        for script_name, service, args, log_name in specs:
            argv = _argv_for(script_name, service, args)
            proc = _spawn(argv, C.SCRIPTS_DIR,
                          os.path.join(sb_dir, "logs", log_name), env)
            with self._lock:
                self._procs.append(proc)
            if not _job_assign(job, proc):
                raise RuntimeError("job assign failed")
        if not self._wait_ready(time.time() + READY_TIMEOUT_SEC):
            raise RuntimeError("sandbox stack not ready in time")
        with self._lock:
            self._state = "running"

    def _seed(self, sb_dir, ports):
        """种数据目录：生产数据目录只读；东西只写进沙盒目录（清单见模块注释）。"""
        prod = C.DATA_DIR
        ws_tok, ctl_tok = self._tokens
        _atomic_write(os.path.join(sb_dir, "ws_token"), ws_tok)
        _atomic_write(os.path.join(sb_dir, "token"), ctl_tok)
        cfg = copy.deepcopy(C.DEFAULT_CONFIG)
        cfg.update({
            "protocol_backend": "external_ws",
            "onebot_ws_url": "ws://127.0.0.1:%d" % ports["mock_ws"],
            "onebot_ws_preset": "",
            "daemon_port": ports["daemon"],
            "agent_admin_port": ports["agent_admin"],
            "ui_port": ports["ui"],
            "napcat_ws_port": ports["napcat_ws"],
            "llonebot_ws_port": ports["llonebot_ws"],
            "owner_qq": OWNER_QQ,
            "bot_qq": "",
            "task_workspace": os.path.join(sb_dir, "tasks"),
            "backup_dir": os.path.join(sb_dir, "backups"),
            "logs_dir": os.path.join(sb_dir, "logs"),
            "auto_power_on": False,
            "autostart_with_windows": False,
            "device_ctrl_enabled": False,
            "zcode_handoff_enabled": False,
            "zcode_ctx_memory": False,
            "zcode_ctx_sessions": False,
            "zcode_ctx_write": False,
        })
        _atomic_write(os.path.join(sb_dir, "app_config.json"),
                      json.dumps(cfg, ensure_ascii=False, indent=2))
        # 模型与密钥：存在哪个复制哪个，原样
        for name in ("model_chain.json", "model_routes.json", "api_keys.json",
                     "zhipu_api_key"):
            _copy_if_exists(os.path.join(prod, name),
                            os.path.join(sb_dir, name))
        # 人设与风格
        for name in ("persona_routes.json", "memory_stream.jsonl"):
            _copy_if_exists(os.path.join(prod, name),
                            os.path.join(sb_dir, name))
        _copy_if_exists(os.path.join(prod, "personas", "collection.json"),
                        os.path.join(sb_dir, "personas", "collection.json"))
        styles_src = os.path.join(prod, "styles")
        if os.path.isdir(styles_src):
            shutil.copytree(styles_src, os.path.join(sb_dir, "styles"))
        # reply_config：删 voice（里面有密钥）、对外功能键一律 False，其余原样
        src_rc = _read_json_file(os.path.join(prod, "reply_config.json"))
        rc = dict(src_rc) if isinstance(src_rc, dict) else {}
        rc.pop("voice", None)
        for k in REPLY_CONFIG_OFF_KEYS:
            rc[k] = False
        _atomic_write(os.path.join(sb_dir, "reply_config.json"),
                      json.dumps(rc, ensure_ascii=False, indent=2))
        # 插件全关：scan 出来的全部键，不靠默认值（有插件默认是开的）
        names = _plugin_names()
        _atomic_write(os.path.join(sb_dir, "plugins_state.json"),
                      json.dumps({"enabled": {n: False for n in names}},
                                 ensure_ascii=False, indent=2))
        return cfg

    def _wait_ready(self, deadline):
        """就绪顺序：假协议端两端口通 → daemon /health/live → agent
        /health/live → daemon /status 的 ws_connected 为真。"""
        ports = self._ports
        ctl_tok = (self._tokens or ("", ""))[1]
        while time.time() < deadline:
            if not (port_open(ports["mock_ws"]) and port_open(ports["mock_api"])):
                time.sleep(0.3)
                continue
            if not self._probe_live(ports["daemon"], "daemon"):
                time.sleep(0.3)
                continue
            if not self._probe_live(ports["agent_admin"], "agent"):
                time.sleep(0.3)
                continue
            try:
                st = _http_json(ports["daemon"], "GET", "/status", timeout=4,
                                headers={"X-QQBot-Token": ctl_tok})
                if isinstance(st, dict) and st.get("ws_connected") is True:
                    return True
            except Exception:
                pass
            time.sleep(0.3)
        return False

    @staticmethod
    def _probe_live(port, kind):
        try:
            r = _http_json(port, "GET", "/health/live", timeout=4)
        except Exception:
            return False
        return (isinstance(r, dict) and r.get("ok") is True
                and r.get("service") == kind)

    # ---- 取回复 ----

    @staticmethod
    def _segs_text(segs):
        """「发私聊消息」动作的 message 段 → 页面文本：文字段拼文本；image /
        record 出占位；其余段型不出页面。"""
        parts = []
        for s in segs or []:
            if not isinstance(s, dict):
                continue
            t = str(s.get("type") or "")
            if t == "text":
                parts.append(str((s.get("data") or {}).get("text") or ""))
            elif t == "image":
                parts.append("[图片]")
            elif t == "record":
                parts.append("[语音]")
        return "".join(parts)

    def _drain_sent(self):
        """拉一轮假协议端 /sent：上次游标之后的「发私聊消息」动作转成机器人
        事件；别的动作一概不出页面。游标只前进。"""
        with self._drain_lock:
            with self._lock:
                if self._state != "running":
                    return
                api_port = (self._ports or {}).get("mock_api")
                # 假协议端带 --token 启动时控制口三个接口都要同一个令牌
                ws_tok = (self._tokens or ("", ""))[0]
                cursor = self._cursor
            if api_port is None:
                return
            try:
                r = _http_json(api_port, "GET", "/sent", timeout=6,
                               headers={"Authorization": "Bearer %s" % ws_tok})
            except Exception:
                return
            acts = r.get("actions") if isinstance(r, dict) else None
            if not isinstance(acts, list):
                return
            bot_events = []
            if len(acts) > cursor:
                for a in acts[cursor:]:
                    # 动作名从假协议端模块取（那个字面量不许出现在别的文件里）
                    if not mock_onebot.sent_private(a):
                        continue
                    text = self._segs_text((a.get("params") or {}).get("message"))
                    if not text:
                        continue
                    try:
                        ts = int(a.get("ts") or 0)
                    except (TypeError, ValueError):
                        ts = 0
                    bot_events.append({"role": "bot", "text": text,
                                       "ts": ts or int(time.time())})
            with self._lock:
                self._cursor = max(self._cursor, len(acts))
                for e in bot_events:
                    self._events.append({"seq": len(self._events) + 1, **e})

    # ---- 收尾 ----

    def _teardown(self, graceful=True, total=None):
        """收尾顺序（WP-35 派单第 8 条）：优雅停 agent、daemon（带控制令牌，
        各等 3 秒）→ 结束假协议端 → 关作业对象句柄（兜底）→ 等三个进程都退出、
        端口都不通 → 删沙盒目录（删不掉不抛，留给 sweep）。
        total 给了就把整个流程压在这个秒数内（shutdown 用）。"""
        with self._lock:
            procs = list(self._procs)
            job = self._job
            sb_dir = self._dir
            port_vals = list((self._ports or {}).values())
            agent_port = (self._ports or {}).get("agent_admin")
            daemon_port = (self._ports or {}).get("daemon")
            ctl_tok = (self._tokens or ("", ""))[1]
        hard_end = time.time() + (total if total else 30.0)
        try:
            if graceful and len(procs) >= 3:
                try:
                    _http_json(agent_port, "POST", "/admin/shutdown", {},
                               timeout=3,
                               headers={"X-QQBot-Token": ctl_tok})
                except Exception:
                    pass
                self._wait_proc_exit(
                    procs[2], min(time.time() + STOP_GRACE_SEC, hard_end))
                try:
                    _http_json(daemon_port, "POST", "/shutdown", {},
                               timeout=3,
                               headers={"X-QQBot-Token": ctl_tok})
                except Exception:
                    pass
                self._wait_proc_exit(
                    procs[1], min(time.time() + STOP_GRACE_SEC, hard_end))
            # 结束假协议端与其余还活着的
            for p in procs:
                try:
                    if p.poll() is None:
                        p.terminate()
                except Exception:
                    pass
            # 关作业对象句柄（KILL_ON_JOB_CLOSE 兜底全灭）
            if job is not None:
                _job_close(job)
            end = min(time.time() + 10.0, hard_end)
            self._wait_procs_exit(procs, end)
            self._wait_ports_closed(port_vals, end)
            # 删沙盒目录；删不掉不抛（文件被占等），留给 sweep
            if sb_dir:
                try:
                    _remove_tree(sb_dir)
                except Exception:
                    pass
        except Exception:
            with self._lock:
                self._state = "error"
                self._error = ERR_STOP
            return self.status()
        finally:
            with self._lock:
                self._procs = []
                self._job = None
                self._ports = {}
                self._tokens = ("", "")
                self._dir = ""
                if self._state != "error":
                    self._state = "stopped"
                    self._error = None
        return self.status()

    def _abort_start(self):
        """start 半路失败的统一收尾：结束已拉起的、关作业对象、删沙盒目录。"""
        with self._lock:
            procs = list(self._procs)
            job = self._job
            sb_dir = self._dir
            port_vals = list((self._ports or {}).values())
        for p in procs:
            try:
                if p.poll() is None:
                    p.terminate()
            except Exception:
                pass
        if job is not None:
            _job_close(job)
        end = time.time() + 5.0
        self._wait_procs_exit(procs, end)
        self._wait_ports_closed(port_vals, end)
        if sb_dir:
            _remove_tree(sb_dir)
        with self._lock:
            self._procs = []
            self._job = None
            self._ports = {}
            self._tokens = ("", "")
            self._dir = ""
            self._events = []
            self._cursor = 0

    def _hard_kill(self):
        """shutdown 等不及 start 时的兜底：terminate 全部＋关作业对象。"""
        with self._lock:
            procs = list(self._procs)
            job = self._job
        for p in procs:
            try:
                if p.poll() is None:
                    p.terminate()
            except Exception:
                pass
        if job is not None:
            _job_close(job)

    @staticmethod
    def _wait_proc_exit(proc, deadline):
        while proc is not None and time.time() < deadline:
            if proc.poll() is not None:
                return True
            time.sleep(0.1)
        return proc is None or proc.poll() is not None

    @staticmethod
    def _wait_procs_exit(procs, deadline):
        while time.time() < deadline:
            if all(p.poll() is not None for p in procs):
                return True
            time.sleep(0.1)
        return all(p.poll() is not None for p in procs)

    @staticmethod
    def _wait_ports_closed(ports, deadline):
        if not ports:
            return True
        while time.time() < deadline:
            if not any(port_open(p) for p in ports):
                return True
            time.sleep(0.2)
        return not any(port_open(p) for p in ports)


# 模块级单例：一个管理台进程同时最多一套沙盒
SANDBOX = Sandbox()


def sweep():
    """清扫系统临时目录下无主/过期的沙盒目录（管理台启动后在后台线程里调）：
    owner.json 里的进程号已不存在、或目录创建超过 24 小时的 rmtree；
    进程号还活着的不碰；owner.json 读不出、没有或残缺（判不出主人）的，只在
    目录本身超过 24 小时时才删；只按 zcode-qq-bot-sandbox-
    前缀找，不碰别的目录。返回删掉的目录名列表。"""
    root = _sandbox_root()
    removed = []
    try:
        names = os.listdir(root)
    except OSError:
        return removed
    for n in sorted(names):
        if not n.startswith(SANDBOX_PREFIX):
            continue
        p = os.path.join(root, n)
        if not os.path.isdir(p):
            continue
        owner = _read_json_file(os.path.join(p, "owner.json"))
        drop = False
        if isinstance(owner, dict):
            created = owner.get("created")
            try:
                expired = (isinstance(created, (int, float))
                           and (time.time() - float(created)) > SWEEP_MAX_AGE_SEC)
            except Exception:
                expired = False
            alive = _pid_alive(owner.get("pid"))
            if expired:
                drop = True
            elif alive is False:
                drop = True
            elif alive is None:
                # 判不出主人（进程号缺了或非法）：按目录自身的年龄兜底
                drop = _dir_expired(p)
        else:
            drop = _dir_expired(p)
        if drop:
            shutil.rmtree(p, ignore_errors=True)
            if not os.path.isdir(p):
                removed.append(n)
    return removed
