#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""冒烟：沙盒试聊后端栈（WP-35 A 段）。

被测：plugins/qq-bot/scripts/qq_sandbox.py（种配置 / 端口 / 拉起 / 作业对象 /
就绪 / 注入 / 取回复 / 收尾 / sweep / 管理台接口）、mock_onebot.py（带 --token
时控制口三接口要令牌）、qq_app.py（--service mock 分支，静态断言）。

做法：进程内测试。除「mock_onebot 带令牌」这一组（派单第四节点名的唯一例外：
真起一个 mock 子进程，端口现取并逐个断言不等于生产端口，结束时确认子进程退出、
端口全不通）之外，Popen / 端口探测 / HTTP 请求 / 作业对象全部打桩成记录调用
参数的假对象。假的「生产数据目录」与沙盒临时根都放在一次性临时目录
（qqbot_sandbox_iso_ 前缀）里；带守卫跑（PYTHONPATH=prod_port_guard）。

不带 --token 时 mock_onebot 行为不变：由静态断言（Q2：令牌闸只在 token 非空
时生效）与既有冒烟 _smoke_ws_hardening / _smoke_fresh_install（它们不带令牌
真跑它）共同钉住——本冒烟不再起第二个真子进程。

用法：
  python BOT_REPORTS/_smoke_sandbox_stack.py [--base <scripts 导出目录>]
                                            [--mutate M1,M2,…]
  --base 给了就从那个目录导入被测模块（先红验证与变异用）；缺省＝仓库当前版。
  --mutate 只是打进 INFO 行做标记（变异本身由仓库外的跑器对一次性副本应用）。
"""
import argparse
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

ap = argparse.ArgumentParser()
ap.add_argument("--base", default="",
                help="被测 scripts 导出目录；缺省＝本仓库当前版")
ap.add_argument("--mutate", default="",
                help="变异标签（M1..M12），仅打进 INFO 行做标记")
args = ap.parse_args()

SCRIPTS_DIR = os.path.abspath(args.base) if args.base else os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "plugins", "qq-bot", "scripts")
MUT = (args.mutate or "").strip()

sys.dont_write_bytecode = True
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

TMP = tempfile.mkdtemp(prefix="qqbot_sandbox_iso_")
FAKE_PROD = os.path.join(TMP, "prod_data")
SBX_ROOT = os.path.join(TMP, "sbx_root")
os.makedirs(FAKE_PROD)
os.makedirs(SBX_ROOT)

# 数据目录隔离（必须在 import 被测模块之前生效：DATA_DIR 在 import 时定死）
os.environ["QQBOT_DATA_DIR"] = FAKE_PROD
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

sys.path.insert(0, SCRIPTS_DIR)
import qq_common as C  # noqa: E402  被测目录那份

try:
    import qq_sandbox as SB  # noqa: E402
    SB_OK = True
except Exception as _e:      # 先红：实现还没写时所有用例必须红
    SB_OK = False
    SB = None
    SB_IMPORT_ERR = repr(_e)

# 真 free_port 实现（装桩之前留底；P2 用它测实现本身）
REAL_FREE_PORT = SB.free_port if SB_OK else None

try:
    import qq_daemon as D  # noqa: E402  仅「真 mock」组连 WS 用
    D_OK = True
except Exception as _e:
    D_OK = False
    D = None
    D_IMPORT_ERR = repr(_e)

BAN = (3001, 3002, 39763, 39764, 39765, 6099, 9880)

# ---------------------------------------------------------------------------
# 输出（FAIL 详单自动遮长十六进制 / 长数字 / 路径——令牌、端口、目录不上屏）
# ---------------------------------------------------------------------------

RESULTS = []
_PATH_RE = re.compile(r"[A-Za-z]:\\[^\\s:\"']+(?:\\[^\\s:\"']+)*")
_HEX_RE = re.compile(r"[0-9a-fA-F]{20,}")
_NUM_RE = re.compile(r"\d{4,}")


def redact(s):
    s = _PATH_RE.sub("<path>", str(s))
    s = _HEX_RE.sub("<hex>", s)
    s = _NUM_RE.sub("<n>", s)
    return s


def check(cid, desc, ok, detail=""):
    RESULTS.append((cid, bool(ok)))
    print("%s %s %s%s" % ("PASS" if ok else "FAIL", cid, desc,
                          ("| " + redact(detail)) if (detail and not ok) else ""),
          flush=True)
    return bool(ok)


def info(msg):
    print("INFO %s" % redact(msg), flush=True)


# ---------------------------------------------------------------------------
# 硬性前置：数据目录必须已隔离（不满足就整体熔断，一条用例都不跑）
# ---------------------------------------------------------------------------

_data_real = os.path.realpath(C.DATA_DIR).lower()
_head_ok = (_data_real == os.path.realpath(FAKE_PROD).lower()
            and "qq-bot-local" not in _data_real
            and "qqbot_sandbox_iso_" in _data_real)
if not _head_ok:
    print("FAIL HEAD qq_common.DATA_DIR 没被隔离到临时目录: %s" % redact(_data_real),
          flush=True)
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(1)


# ---------------------------------------------------------------------------
# 假的「生产数据目录」
# ---------------------------------------------------------------------------

_REPLY_SRC = {
    "reply_mode": "chat",
    "keywords": ["关键词甲"],
    "chat_probability": 0.3,
    "sticker_rate_enabled": True,
    "web_search_enabled": True,
    "draw_enabled": True,
    "voice": {"provider": "test", "endpoint": "http://127.0.0.1:1",
              "credential": "dummy-credential"},
    "custom_extra": {"kept": True},
    "context_log_enabled": True,
}


def _w(rel, data):
    p = os.path.join(FAKE_PROD, rel)
    parent = os.path.dirname(p)
    if parent:
        os.makedirs(parent, exist_ok=True)
    if isinstance(data, bytes):
        with open(p, "wb") as f:
            f.write(data)
    else:
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(data)


def make_fake_prod():
    _w("app_config.json", json.dumps({
        "protocol_backend": "napcat", "daemon_port": 39763,
        "owner_qq": "20002", "bot_qq": "10000",   # 假号，测试数据
        "onebot_ws_url": "", "auto_power_on": True,
        "close_action": "exit_all",
    }, ensure_ascii=False, indent=2))
    _w("reply_config.json", json.dumps(_REPLY_SRC, ensure_ascii=False, indent=2))
    _w("model_chain.json", json.dumps({"chain": ["m1"]}) + "\n")
    _w("model_routes.json", json.dumps({"reply": "m1"}) + "\n")
    _w("api_keys.json", json.dumps(
        {"k1": {"key": "dummy", "base_url": "http://127.0.0.1:9"}}) + "\n")
    _w("zhipu_api_key", "dummy-key-not-real\n")
    _w(os.path.join("personas", "collection.json"),
       json.dumps({"personas": [{"name": "测试人设"}]}) + "\n")
    _w("persona_routes.json", json.dumps({"routes": {}}) + "\n")
    _w(os.path.join("styles", "current_style.md"), "# 风格\n测试内容\n")
    _w(os.path.join("styles", "evolved.json"), json.dumps({"notes": []}) + "\n")
    _w("memory_stream.jsonl", '{"who": "测试", "fact": "样例"}\n')
    # 只许留在「生产」、绝不允许出现在沙盒目录里的
    _w("private_config.json", json.dumps({"enabled": True}) + "\n")
    _w("mcp.json", json.dumps({"servers": []}) + "\n")
    _w("group_whitelist.json", json.dumps({"groups": []}) + "\n")
    _w("group_reply_modes.json", json.dumps({}) + "\n")
    _w("cron_tasks.json", json.dumps([]) + "\n")
    _w("stickers.json", json.dumps({"items": []}) + "\n")
    _w("gsv_voices.json", json.dumps({"voices": []}) + "\n")
    _w(os.path.join("plugins", "fakeplug", "manifest.json"),
       json.dumps({"name": "fakeplug"}) + "\n")
    _w("usage_log.jsonl", '{"t": 1}\n')
    _w("ui_token", "a" * 32 + "\n")
    _w("ws_token", "b" * 32 + "\n")
    _w("token", "c" * 32 + "\n")


def snapshot(root):
    out = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            with open(p, "rb") as f:
                out[os.path.relpath(p, root).replace("\\", "/")] = f.read()
    return out


make_fake_prod()
SNAP_BEFORE = snapshot(FAKE_PROD)

NO_COPY = ("private_config.json", "mcp.json", "group_whitelist.json",
           "group_reply_modes.json", "cron_tasks.json", "stickers.json",
           "gsv_voices.json", "usage_log.jsonl", "ui_token",
           "plugins/fakeplug/manifest.json")

ALLOWED_SEEDED = {
    "app_config.json", "ws_token", "token", "owner.json", "plugins_state.json",
    "reply_config.json",
    "model_chain.json", "model_routes.json", "api_keys.json", "zhipu_api_key",
    "persona_routes.json", "memory_stream.jsonl",
    "personas/collection.json",
    "styles/current_style.md", "styles/evolved.json",
}
ALLOWED_SEEDED_DIRS = {"tasks", "backups", "logs", "personas", "styles"}


def list_rel_files(root):
    out = set()
    for dirpath, _dns, filenames in os.walk(root):
        for fn in filenames:
            out.add(os.path.relpath(os.path.join(dirpath, fn),
                                    root).replace("\\", "/"))
    return out


def list_rel_dirs(root):
    out = set()
    for dirpath, dirnames, _fns in os.walk(root):
        for dn in dirnames:
            out.add(os.path.relpath(os.path.join(dirpath, dn),
                                    root).replace("\\", "/"))
    return out


# ---------------------------------------------------------------------------
# 打桩：进程 / 端口探测 / HTTP / 作业对象 / 插件扫描 / 目录与清理
# ---------------------------------------------------------------------------

class FakeProc(object):
    _PID = [8000]

    def __init__(self, argv, cwd, env, log_path, tag):
        FakeProc._PID[0] += 1
        self.pid = FakeProc._PID[0]
        self.argv = argv
        self.cwd = cwd
        self.env = env
        self.log_path = log_path
        self.tag = tag
        self.term_calls = 0
        self.kill_calls = 0
        self.exited = False

    def poll(self):
        return 0 if self.exited else None

    def terminate(self):
        self.term_calls += 1
        self.exited = True

    def kill(self):
        self.kill_calls += 1
        self.exited = True

    def wait(self, timeout=None):
        return 0


SPAWNS = []            # FakeProc，按拉起顺序
JOB_CALLS = []         # ("create", ts) / (["assign", tag], ts) / ("close", ts)
JOB_HANDLE = object()  # 假句柄
JOB_CREATE_FAIL = {"on": False}
JOB_ASSIGN_FAIL = {"after": -1}   # 第 N 次（1 基）分配失败；-1＝不失败
HTTP_CALLS = []        # (ts, port, method, path, body, headers)
HTTP_ROUTES = {}       # (port 或 0=任意, method, path) -> fn(body, headers)
REMOVE_CALLS = []      # (ts, path)
REMOVE_FAIL = {"on": False}
PORT_PROBES = []       # port_open 桩被调用的端口序列
PORT_STATE = {"open": set()}
PORT_OPEN_ALL = {"on": False}
FREE_SEQ = {"next": 0, "calls": 0}
FREE_PORTS = [40301, 40302, 40303, 40304, 40305, 40306, 40307]
PLUGIN_NAMES = ["weather", "env_pulse", "member_profiles", "qq_status",
                "fakeplug_default_on"]
PID_ALIVE = {os.getpid(): True}
SENT_ACTIONS = []
INJECT_BODIES = []
INJECT_TOKENS = []
SENT_TOKENS = []        # 取回复（GET /sent）带的 Authorization 头
WIRE_TOKEN = {}         # 假协议端启动参数里的 --token（假控制口按它校验）
STATUS_TOKENS = []
SHUTDOWN_TOKENS = []   # (角色, 令牌头)
LIVE_SEEN = []         # /health/live 到过的端口，按先后

ERR_SEEN = []          # 各用例见到的 error 文案（E3 卫生检查用）


def stub_free_port():
    p = FREE_PORTS[FREE_SEQ["next"] % len(FREE_PORTS)]
    FREE_SEQ["next"] += 1
    FREE_SEQ["calls"] += 1
    return p


def stub_port_open(p):
    PORT_PROBES.append(int(p))
    return PORT_OPEN_ALL["on"] or int(p) in PORT_STATE["open"]


def stub_http_json(port, method, path, body=None, timeout=6, headers=None):
    HTTP_CALLS.append((time.time(), int(port), method, path, body,
                       dict(headers or {})))
    fn = HTTP_ROUTES.get((int(port), method, path)) \
        or HTTP_ROUTES.get((0, method, path))
    if fn is None:
        raise OSError("stub: no route for %s %s" % (method, path))
    return fn(body, headers or {})


def stub_job_create():
    JOB_CALLS.append(("create", time.time()))
    return None if JOB_CREATE_FAIL["on"] else JOB_HANDLE


def stub_job_assign(job, proc):
    n = sum(1 for c, _t in JOB_CALLS if isinstance(c, list)) + 1
    JOB_CALLS.append((["assign", proc.tag], time.time()))
    return JOB_ASSIGN_FAIL["after"] != n


def stub_job_close(job):
    JOB_CALLS.append(("close", time.time()))


_TAG_BY_BASENAME = {"mock_onebot.py": "mock", "qq_daemon.py": "daemon",
                    "qq_bot_agent.py": "agent"}


def fake_spawn(argv, cwd, log_path, env):
    argv = list(argv)
    if "--service" in argv[:3]:
        tag = argv[argv.index("--service") + 1]
    else:
        base = os.path.basename(argv[1])
        tag = _TAG_BY_BASENAME.get(base, os.path.splitext(base)[0])
    p = FakeProc(argv=argv, cwd=cwd, env=env, log_path=log_path, tag=tag)
    if tag == "mock" and "--token" in argv:
        # 假协议端带 --token 启动＝控制口要令牌（与真 mock_onebot 同规矩）
        WIRE_TOKEN["ws"] = argv[argv.index("--token") + 1]
    SPAWNS.append(p)
    return p


def stub_new_sandbox_dir():
    return tempfile.mkdtemp(prefix=SB.SANDBOX_PREFIX, dir=SBX_ROOT)


def stub_remove_tree(path):
    REMOVE_CALLS.append((time.time(), path))
    if REMOVE_FAIL["on"]:
        raise PermissionError(32, "stub: file in use")
    shutil.rmtree(path, ignore_errors=True)


def stub_pid_alive(pid):
    # 与真 _pid_alive 同约定：判不出（进程号缺了、非法）回 None，不回 False
    try:
        return bool(PID_ALIVE.get(int(pid), False))
    except Exception:
        return None


def stub_plugin_names():
    return list(PLUGIN_NAMES)


def _health_by_port(body, headers):
    p = HTTP_CALLS[-1][1]
    if p not in LIVE_SEEN:
        LIVE_SEEN.append(p)
    if len(LIVE_SEEN) > 1 and p == LIVE_SEEN[1]:
        role = "agent"
    else:
        role = "daemon"
    return {"ok": True, "service": role, "pid": 1}


def _status_ok(body, headers):
    STATUS_TOKENS.append(headers.get("X-QQBot-Token") or "")
    return {"ok": True, "ws_connected": True}


def _ctrl_unauthed(headers):
    """假协议端控制口的令牌校验（照真 mock_onebot：带 --token 启动时
    /inject、/sent、/reset 没带对 Authorization 一律回 401 的应答体）。"""
    return (WIRE_TOKEN.get("ws") is not None
            and headers.get("Authorization") != "Bearer %s" % WIRE_TOKEN["ws"])


def _inject_ok(body, headers):
    INJECT_TOKENS.append(headers.get("Authorization") or "")
    if _ctrl_unauthed(headers):
        return {"ok": False, "error": "unauthorized"}
    INJECT_BODIES.append(body)
    return {"ok": True, "injected": True}


def _sent_reader(body, headers):
    SENT_TOKENS.append(headers.get("Authorization") or "")
    if _ctrl_unauthed(headers):
        return {"ok": False, "error": "unauthorized"}
    return {"ok": True, "actions": list(SENT_ACTIONS)}


def _agent_bye(body, headers):
    SHUTDOWN_TOKENS.append(("agent", headers.get("X-QQBot-Token") or ""))
    if len(SPAWNS) >= 3:
        SPAWNS[2].exited = True
    return {"ok": True, "bye": True}


def _daemon_bye(body, headers):
    SHUTDOWN_TOKENS.append(("daemon", headers.get("X-QQBot-Token") or ""))
    if len(SPAWNS) >= 2:
        SPAWNS[1].exited = True
    return {"ok": True, "bye": True}


def install_stubs():
    SB._sandbox_root = lambda: SBX_ROOT
    SB._new_sandbox_dir = stub_new_sandbox_dir
    SB.free_port = stub_free_port
    SB.port_open = stub_port_open
    SB._http_json = stub_http_json
    SB._plugin_names = stub_plugin_names
    SB._spawn = fake_spawn
    SB._job_create = stub_job_create
    SB._job_assign = stub_job_assign
    SB._job_close = stub_job_close
    SB._remove_tree = stub_remove_tree
    SB._pid_alive = stub_pid_alive
    SB.READY_TIMEOUT_SEC = 4.0
    SB.SANDBOX.key_check = lambda: True


def reset_stubs():
    del SPAWNS[:]
    del JOB_CALLS[:]
    del HTTP_CALLS[:]
    del REMOVE_CALLS[:]
    del PORT_PROBES[:]
    del LIVE_SEEN[:]
    del STATUS_TOKENS[:]
    del INJECT_TOKENS[:]
    del SENT_TOKENS[:]
    WIRE_TOKEN.clear()
    del SHUTDOWN_TOKENS[:]
    del SENT_ACTIONS[:]
    del INJECT_BODIES[:]
    PORT_OPEN_ALL["on"] = False
    PORT_STATE["open"].clear()
    FREE_SEQ.update(next=0, calls=0)
    JOB_CREATE_FAIL["on"] = False
    JOB_ASSIGN_FAIL["after"] = -1
    REMOVE_FAIL["on"] = False
    HTTP_ROUTES.clear()


def wire_happy_routes():
    HTTP_ROUTES[(0, "GET", "/health/live")] = _health_by_port
    HTTP_ROUTES[(0, "GET", "/status")] = _status_ok
    HTTP_ROUTES[(0, "POST", "/inject")] = _inject_ok
    HTTP_ROUTES[(0, "GET", "/sent")] = _sent_reader
    HTTP_ROUTES[(0, "POST", "/admin/shutdown")] = _agent_bye
    HTTP_ROUTES[(0, "POST", "/shutdown")] = _daemon_bye


def happy_start():
    reset_stubs()
    wire_happy_routes()
    PORT_OPEN_ALL["on"] = True
    return SB.SANDBOX.start()


def note_status(st):
    try:
        err = (st or {}).get("error")
    except Exception:
        err = None
    if err:
        ERR_SEEN.append(str(err))
    return st


def sandbox_dirs():
    return sorted(os.listdir(SBX_ROOT))


def require_sb(cid, desc):
    if SB_OK:
        return True
    check(cid, desc, False, "qq_sandbox 导入失败: %s" % SB_IMPORT_ERR)
    return False


# ===========================================================================
# 用例
# ===========================================================================

def case_e5_cold():
    cid, desc = "E5", "冷实例：history(0) 与 status() 的形状"
    if not require_sb(cid, desc):
        return
    install_stubs()
    reset_stubs()
    ok = True
    h = SB.SANDBOX.history(0)
    ok &= check("E5a", desc, isinstance(h, dict) and set(h.keys()) == {"events", "seq"}
                and h["events"] == [] and h["seq"] == 0, repr(h))
    st = SB.SANDBOX.status()
    ok &= check("E5b", desc, st == {"state": "stopped", "error": None}, repr(st))
    note_status(st)


def case_e1_status_shape():
    cid, desc = "E1", "status() 形状：恰两键、取值域"
    if not require_sb(cid, desc):
        return
    st = SB.SANDBOX.status()
    ok = set(st.keys()) == {"state", "error"}
    ok &= st.get("state") in ("stopped", "starting", "running", "error")
    check(cid, desc, ok, repr(st))


def case_p2_real_free_port():
    cid, desc = "P2", "真 free_port()：不在生产端口表、连取互不相同"
    if not require_sb(cid, desc):
        return
    if REAL_FREE_PORT is None:
        check(cid, desc, False, "装桩前没留底 free_port")
        return
    got = []
    ok = True
    for _ in range(5):
        p = REAL_FREE_PORT()
        ok &= isinstance(p, int) and p not in BAN
        got.append(p)
    ok &= len(set(got)) == 5
    check(cid, desc, ok, "got=%s" % (got,))


def case_happy_and_seed():
    """一次成功 start，随后 S/P/L/J/R 组都对着这一套断言。"""
    # ---- S 组前置：跑起来 ----
    cid, desc = "S0", "start() 成功：state=running、error=None"
    if not require_sb(cid, desc):
        return
    st = note_status(happy_start())
    ok = isinstance(st, dict) and st.get("state") == "running" \
        and st.get("error") is None
    if not check(cid, desc, ok, "state=%r err=%r spawns=%d" % (
            (st or {}).get("state"), (st or {}).get("error"), len(SPAWNS))):
        return
    sb_dir = SB.SANDBOX._dir

    # ---- S1 沙盒目录文件全集 ----
    files = list_rel_files(sb_dir)
    dirs = list_rel_dirs(sb_dir)
    check("S1", "种配置：沙盒目录里的文件恰为白名单",
          files == ALLOWED_SEEDED, "extra=%s missing=%s" % (
              sorted(files - ALLOWED_SEEDED), sorted(ALLOWED_SEEDED - files)))
    check("S1b", "种配置：目录集合都在白名单内",
          dirs <= ALLOWED_SEEDED_DIRS, "extra=%s" % sorted(dirs - ALLOWED_SEEDED_DIRS))

    # ---- S2 复制清单逐字节一致 ----
    pairs = [("model_chain.json", "model_chain.json"),
             ("model_routes.json", "model_routes.json"),
             ("api_keys.json", "api_keys.json"),
             ("zhipu_api_key", "zhipu_api_key"),
             ("persona_routes.json", "persona_routes.json"),
             ("memory_stream.jsonl", "memory_stream.jsonl"),
             ("personas/collection.json", os.path.join("personas", "collection.json")),
             ("styles/current_style.md", os.path.join("styles", "current_style.md")),
             ("styles/evolved.json", os.path.join("styles", "evolved.json"))]
    bad = []
    for rel, src in pairs:
        a = open(os.path.join(sb_dir, rel), "rb").read()
        b = open(os.path.join(FAKE_PROD, src), "rb").read()
        if a != b:
            bad.append(rel)
    check("S2", "复制清单内容与「生产」源逐字节一致", not bad, "diff=%s" % bad)

    # ---- S3 不复制清单 ----
    present = [rel for rel in NO_COPY
               if os.path.exists(os.path.join(sb_dir, rel))]
    check("S3", "不复制清单一个都不在沙盒目录", not present, "present=%s" % present)

    # ---- S4/S5 app_config ----
    cfg = json.load(open(os.path.join(sb_dir, "app_config.json"), encoding="utf-8"))
    p_ws = int(SPAWNS[0].argv[SPAWNS[0].argv.index("--ws-port") + 1])
    p_api = int(SPAWNS[0].argv[SPAWNS[0].argv.index("--api-port") + 1])
    ok4 = (cfg.get("protocol_backend") == "external_ws"
           and cfg.get("onebot_ws_preset") == ""
           and cfg.get("onebot_ws_url") == "ws://127.0.0.1:%d" % p_ws
           and cfg.get("owner_qq") == "10001" and cfg.get("bot_qq") == ""
           and cfg.get("auto_power_on") is False
           and cfg.get("autostart_with_windows") is False
           and cfg.get("device_ctrl_enabled") is False
           and cfg.get("zcode_handoff_enabled") is False
           and cfg.get("zcode_ctx_memory") is False
           and cfg.get("zcode_ctx_sessions") is False
           and cfg.get("zcode_ctx_write") is False
           and cfg.get("daemon_port") == int(
               SPAWNS[1].argv[SPAWNS[1].argv.index("--port") + 1])
           and cfg.get("daemon_port") == int(
               SPAWNS[2].argv[SPAWNS[2].argv.index("--port") + 1])
           and cfg.get("agent_admin_port") == int(
               SPAWNS[2].argv[SPAWNS[2].argv.index("--admin-port") + 1]))
    check("S4", "app_config 覆盖值逐项正确（含与 argv 互相印证）", ok4,
          json.dumps({k: cfg.get(k) for k in (
              "protocol_backend", "onebot_ws_url", "onebot_ws_preset",
              "daemon_port", "agent_admin_port", "ui_port", "napcat_ws_port",
              "llonebot_ws_port", "owner_qq", "bot_qq")}))
    override_keys = {"protocol_backend", "onebot_ws_url", "onebot_ws_preset",
                     "daemon_port", "agent_admin_port", "ui_port",
                     "napcat_ws_port", "llonebot_ws_port", "owner_qq", "bot_qq",
                     "task_workspace", "backup_dir", "logs_dir",
                     "auto_power_on", "autostart_with_windows",
                     "device_ctrl_enabled", "zcode_handoff_enabled",
                     "zcode_ctx_memory", "zcode_ctx_sessions",
                     "zcode_ctx_write"}
    leak = {k: (cfg.get(k), C.DEFAULT_CONFIG.get(k))
            for k in C.DEFAULT_CONFIG
            if k not in override_keys and cfg.get(k) != C.DEFAULT_CONFIG.get(k)}
    check("S5", "未点名的键＝DEFAULT_CONFIG 原值（生产的值没泄漏进来）",
          not leak, json.dumps(leak, ensure_ascii=False)[:400])

    # ---- S6 目录键与绝对路径 ----
    ok6 = (cfg.get("task_workspace") == os.path.join(sb_dir, "tasks")
           and cfg.get("backup_dir") == os.path.join(sb_dir, "backups")
           and cfg.get("logs_dir") == os.path.join(sb_dir, "logs"))
    absp = {k: v for k, v in cfg.items()
            if isinstance(v, str) and os.path.isabs(v)
            and not v.lower().startswith(os.path.realpath(sb_dir).lower())}
    check("S6", "三个目录键落在沙盒目录下；绝对路径值全部在沙盒目录下",
          ok6 and not absp, "absp=%s" % absp)

    # ---- S7/S8 reply_config ----
    rc = json.load(open(os.path.join(sb_dir, "reply_config.json"),
                        encoding="utf-8"))
    check("S7", "reply_config：voice 整节不在、点名的对外键全是 False",
          "voice" not in rc and all(rc.get(k) is False for k in (
              "sticker_rate_enabled", "web_search_enabled",
              "tool_web_fetch_enabled", "draw_enabled", "task_bridge_enabled",
              "remote_control_enabled", "daily_review_enabled",
              "proactive_groups_enabled", "proactive_private_enabled",
              "nudge_enabled", "nudge_group_enabled",
              "member_profiles_enabled", "env_pulse_enabled",
              "bili_scroll_enabled", "bili_share_enabled",
              "context_log_enabled")),
          json.dumps({k: rc.get(k) for k in rc
                      if k in _REPLY_SRC and rc.get(k) is not False
                      and k != "voice"}, ensure_ascii=False))
    src = dict(_REPLY_SRC)
    src.pop("voice")
    off = set(getattr(SB, "REPLY_CONFIG_OFF_KEYS", ()))
    diff = {k: (src.get(k), rc.get(k)) for k in src
            if k not in off and rc.get(k) != src.get(k)}
    check("S8", "reply_config 其余键与源相同（点名关掉的键除外）", not diff,
          json.dumps(diff, ensure_ascii=False)[:300])

    # ---- S9 plugins_state ----
    ps = json.load(open(os.path.join(sb_dir, "plugins_state.json"),
                        encoding="utf-8"))
    check("S9", "plugins_state：scan 名单每个插件都 False、且恰为名单",
          ps == {"enabled": {n: False for n in PLUGIN_NAMES}}, repr(ps)[:300])

    # ---- S10 令牌与 owner.json ----
    def _file_hex64(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                return bool(re.fullmatch(r"[0-9a-f]{64}", f.read().strip()))
        except OSError:
            return False
    tok_ok = (_file_hex64(os.path.join(sb_dir, "ws_token"))
              and _file_hex64(os.path.join(sb_dir, "token")))
    ws_tok = open(os.path.join(sb_dir, "ws_token"), encoding="utf-8").read().strip()
    own = json.load(open(os.path.join(sb_dir, "owner.json"), encoding="utf-8"))
    ok10 = tok_ok and own.get("pid") == os.getpid() \
        and isinstance(own.get("created"), int) \
        and abs(int(time.time()) - own["created"]) <= 60
    check("S10", "令牌文件是 64 hex（值不上屏）；owner.json pid=本进程、created=秒",
          ok10, "own=%s" % json.dumps(own))
    return sb_dir, ws_tok


def case_s11_s12(sb_dir):
    # ---- S11 生产数据目录逐字节未变 ----
    after = snapshot(FAKE_PROD)
    check("S11", "「生产」数据目录逐字节未变、无新增文件",
          after == SNAP_BEFORE,
          "new=%s changed=%s lost=%s" % (
              sorted(set(after) - set(SNAP_BEFORE))[:6],
              sorted(k for k in after if k in SNAP_BEFORE
                     and after[k] != SNAP_BEFORE[k])[:6],
              sorted(set(SNAP_BEFORE) - set(after))[:6]))
    # ---- S12 排版：indent=2、ensure_ascii=False、原子写无 .tmp 残留 ----
    raw = open(os.path.join(sb_dir, "app_config.json"), encoding="utf-8").read()
    check("S12", "app_config 排版与 qq_common.save_app_config 一致（indent=2、"
                 "非 ASCII 不转义），无 .tmp 残留",
          '"protocol_backend": "external_ws"' in raw and "智谱娘" in raw
          and "\n  \"" in raw
          and not [n for n in os.listdir(sb_dir) if n.endswith(".tmp")],
          raw[:120])


def case_p1_ports(sb_dir):
    cfg = json.load(open(os.path.join(sb_dir, "app_config.json"), encoding="utf-8"))
    p_ws = int(SPAWNS[0].argv[SPAWNS[0].argv.index("--ws-port") + 1])
    p_api = int(SPAWNS[0].argv[SPAWNS[0].argv.index("--api-port") + 1])
    ports = [cfg.get("daemon_port"), cfg.get("agent_admin_port"),
             cfg.get("ui_port"), cfg.get("napcat_ws_port"),
             cfg.get("llonebot_ws_port"), p_ws, p_api]
    check("P1", "七个端口全经 free_port 现取、互不相同、都不是生产端口",
          FREE_SEQ["calls"] == 7 and len(set(ports)) == 7
          and all(isinstance(p, int) and p not in BAN for p in ports),
          "calls=%d ports=%s" % (FREE_SEQ["calls"], ports))


def case_l_spawn(sb_dir, ws_tok):
    ok1 = [p.tag for p in SPAWNS] == ["mock", "daemon", "agent"]
    check("L1", "拉起顺序 mock→daemon→agent、共三个", ok1,
          "tags=%s" % [p.tag for p in SPAWNS])
    if not ok1:
        return
    py_exe = os.path.join(os.path.dirname(sys.executable), "python.exe")
    a0, a1, a2 = (p.argv for p in SPAWNS)
    p_ws = int(a0[a0.index("--ws-port") + 1])
    p_api = int(a0[a0.index("--api-port") + 1])
    p_d = int(a1[a1.index("--port") + 1])
    p_a = int(a2[a2.index("--admin-port") + 1])
    with open(os.path.join(sb_dir, "app_config.json"), encoding="utf-8") as f:
        sb_cfg = json.load(f)
    ok2 = (a0 == [py_exe, os.path.join(C.SCRIPTS_DIR, "mock_onebot.py"),
                  "--ws-port", str(p_ws), "--api-port", str(p_api),
                  "--token", ws_tok]
           and a1 == [py_exe, os.path.join(C.SCRIPTS_DIR, "qq_daemon.py"),
                      "--ws-url", "ws://127.0.0.1:%d" % p_ws,
                      "--ws-token", ws_tok, "--port", str(p_d),
                      "--ctl-token", open(os.path.join(sb_dir, "token"),
                                          encoding="utf-8").read().strip(),
                      "--media-mode", SB.S.protocol_media_mode(sb_cfg)]
           and a2 == [py_exe, os.path.join(C.SCRIPTS_DIR, "qq_bot_agent.py"),
                      "--port", str(p_d), "--admin-port", str(p_a)])
    check("L2", "argv 脚本形态逐项（三条命令行、令牌与文件一致）", ok2,
          "a0=%s a1=%s a2=%s" % (a0, a1, a2))
    # 真进程端到端（2026-12-19）查出的契约错误钉住：daemon 的 --media-mode 只认
    # 它自己参数定义里的那几个值——配置里的 auto 必须由启动方按框架算好再传
    # （原样传 auto 时 daemon 一启动就报参数错误退出，进程内打桩的冒烟抓不到）
    media = a1[a1.index("--media-mode") + 1]
    with open(os.path.join(C.SCRIPTS_DIR, "qq_daemon.py"), encoding="utf-8") as f:
        dsrc = f.read()
    m = re.search(r'add_argument\("--media-mode",\s*choices=\(([^)]*)\)', dsrc)
    choices = tuple(x.strip().strip("\"'") for x in m.group(1).split(",")) if m else ()
    check("L2b", "daemon 的 --media-mode 传的是它参数定义里认的值（不是配置里的 auto）",
          bool(choices) and media in choices and media != "auto"
          and media == SB.S.protocol_media_mode(sb_cfg),
          "media=%r choices=%r" % (media, choices))
    # 全套回归（2026-12-19）查出的：发送路径冒烟 _smoke_plugin_send_path 的 S1d 逐文件钉着
    # 「协议端发消息动作名的字面量只许出现在 qq_daemon.py 与 mock_onebot.py」。沙盒控制器
    # 认私聊回复要经假协议端模块的帮手，不自己写那个名字（不给那道静态闸开例外）
    with open(os.path.join(C.SCRIPTS_DIR, "qq_sandbox.py"), encoding="utf-8") as f:
        ssrc = f.read()
    _send_lit = re.compile(r"send_(?:group|private|discuss)_msg").search(ssrc)
    try:
        import mock_onebot as MK  # noqa: E402  被测目录那份
        helper_ok = (MK.sent_private({"action": "send_private_msg"}) is True
                     and MK.sent_private({"action": "send_group_msg"}) is False
                     and MK.sent_private({"action": "get_login_info"}) is False
                     and MK.sent_private("send_private_msg") is False
                     and MK.sent_private({}) is False)
    except Exception:
        helper_ok = False
    check("L2c", "认私聊回复走假协议端模块的帮手：qq_sandbox.py 里没有发消息动作名的字面量",
          _send_lit is None and "import mock_onebot" in ssrc
          and "mock_onebot.sent_private(" in ssrc and helper_ok,
          "字面量=%s import=%s 帮手=%s" % (bool(_send_lit), "import mock_onebot" in ssrc,
                                       helper_ok))

    # 冻结形态直测 _argv_for
    had = hasattr(sys, "frozen")
    old = getattr(sys, "frozen", None)
    try:
        sys.frozen = True
        fa = SB._argv_for("mock_onebot.py", "mock", ["--ws-port", str(p_ws)])
        sys.frozen = False
        sa = SB._argv_for("mock_onebot.py", "mock", ["--ws-port", str(p_ws)])
    finally:
        if had:
            sys.frozen = old
        elif hasattr(sys, "frozen"):
            delattr(sys, "frozen")
    check("L3", "argv 冻结形态：[exe, --service <名>]＋参数；脚本形态不串",
          fa[:3] == [os.path.abspath(sys.executable), "--service", "mock"]
          and sa[0] == py_exe and sa[1].endswith("mock_onebot.py")
          and "--service" not in sa,
          "fa=%s sa=%s" % (fa[:4], sa[:3]))

    ok4 = True
    for p, name in zip(SPAWNS, ("mock.log", "daemon.log", "agent.log")):
        ok4 &= (p.env.get("QQBOT_DATA_DIR") == sb_dir
                and p.cwd == C.SCRIPTS_DIR
                and os.path.dirname(p.log_path) == os.path.join(sb_dir, "logs")
                and os.path.basename(p.log_path) == name)
    check("L4", "env QQBOT_DATA_DIR＝沙盒目录、cwd＝SCRIPTS_DIR、日志各自在沙盒 logs",
          ok4, "; ".join("%s env=%r cwd=%r log=%r" % (
              p.tag, p.env.get("QQBOT_DATA_DIR"), p.cwd, p.log_path)
              for p in SPAWNS))


def case_j1_job():
    seq = [c for c, _t in JOB_CALLS]
    n_assign = sum(1 for c in seq if isinstance(c, list))
    check("J1", "作业对象：先建、三个子进程按序分配、尚未关闭",
          seq[:1] == ["create"] and n_assign == 3
          and [c[1] for c, _t in JOB_CALLS if isinstance(c, list)]
          == ["mock", "daemon", "agent"]
          and "close" not in seq,
          "job_calls=%s" % [c if isinstance(c, str) else c[1] for c, _t in JOB_CALLS])


def case_r1_ready_order(sb_dir):
    cfg = json.load(open(os.path.join(sb_dir, "app_config.json"), encoding="utf-8"))
    p_ws = int(SPAWNS[0].argv[SPAWNS[0].argv.index("--ws-port") + 1])
    p_api = int(SPAWNS[0].argv[SPAWNS[0].argv.index("--api-port") + 1])
    first_two = PORT_PROBES[:2]
    ok = sorted(first_two) == sorted([p_ws, p_api])
    paths = [(p, m, pa) for _t, p, m, pa, _b, _h in HTTP_CALLS]
    ok &= paths[:3] == [
        (cfg["daemon_port"], "GET", "/health/live"),
        (cfg["agent_admin_port"], "GET", "/health/live"),
        (cfg["daemon_port"], "GET", "/status")]
    ok &= LIVE_SEEN == [cfg["daemon_port"], cfg["agent_admin_port"]]
    check("R1", "就绪顺序：假协议端两端口→daemon live→agent live→daemon /status",
          ok, "probes=%s paths=%s live=%s" % (first_two, paths[:4], LIVE_SEEN))


def case_i_inject_history(ws_tok):
    n0 = len(INJECT_BODIES)
    r = SB.SANDBOX.send("   你好  ")
    check("I1a", "send 成功返回恰 {\"ok\": True}", r == {"ok": True}, repr(r))
    ev = (INJECT_BODIES[-1] or {}).get("event") if len(INJECT_BODIES) > n0 else None
    ok1 = (isinstance(ev, dict)
           and ev.get("post_type") == "message"
           and ev.get("message_type") == "private"
           and ev.get("sub_type") == "friend"
           and ev.get("user_id") == 10001
           and ev.get("message") == [{"type": "text", "data": {"text": "你好"}}]
           and ev.get("raw_message") == "你好"
           and ev.get("sender", {}).get("user_id") == 10001
           and isinstance(ev.get("message_id"), int))
    check("I1b", "注入事件形状：私聊、假号 10001、文本段、message_id 整数", ok1,
          json.dumps(ev, ensure_ascii=False)[:260] if ev else "no inject")
    SB.SANDBOX.send("  再来一句 ")
    ids = [b["event"]["message_id"] for b in INJECT_BODIES if isinstance(b, dict)]
    check("I1c", "message_id 现取且不重复；Authorization 头＝Bearer <ws 令牌>",
          len(ids) == len(INJECT_BODIES) and len(set(ids)) == len(ids)
          and INJECT_TOKENS == ["Bearer %s" % ws_tok] * len(INJECT_TOKENS),
          "ids=%s auth_n=%d" % (ids, len(INJECT_TOKENS)))

    # I2 空白不发
    n1 = len(INJECT_BODIES)
    r2 = SB.SANDBOX.send("   ")
    check("I2a", "去空白后为空：不发、回固定文案",
          r2 == {"ok": False, "error": "发送内容不能是空的"}
          and len(INJECT_BODIES) == n1, repr(r2))
    note_status(r2)

    # I3 /sent 解析
    del SENT_ACTIONS[:]
    SENT_ACTIONS.extend([
        {"ts": 1000, "action": "send_private_msg",
         "params": {"user_id": 10001,
                    "message": [{"type": "text", "data": {"text": "第一条"}}]}},
        {"ts": 1001, "action": "send_group_msg",
         "params": {"group_id": 1,
                    "message": [{"type": "text", "data": {"text": "群消息不该出现"}}]}},
        {"ts": 1002, "action": "send_private_msg",
         "params": {"user_id": 10001,
                    "message": [{"type": "image", "data": {"file": "x"}},
                                {"type": "text", "data": {"text": "第二条"}},
                                {"type": "record", "data": {"file": "y"}}]}},
        {"ts": 1003, "action": "send_private_msg",
         "params": {"user_id": 10001,
                    "message": [{"type": "text", "data": {"text": "第三条"}}]}},
    ])
    h = SB.SANDBOX.history(0)
    bots = [e["text"] for e in h["events"] if e["role"] == "bot"]
    ok3 = (bots == ["第一条", "[图片]第二条[语音]", "第三条"]
           and not any("群消息" in e["text"] for e in h["events"]))
    check("I3", "/sent 解析：文字拼文本、图片/语音出占位、别的动作不出页面",
          ok3, "bots=%s" % bots)

    # I4 游标只前进
    h2 = SB.SANDBOX.history(0)
    bots2 = [e["text"] for e in h2["events"] if e["role"] == "bot"]
    SENT_ACTIONS.append({"ts": 1004, "action": "send_private_msg",
                         "params": {"user_id": 10001,
                                    "message": [{"type": "text",
                                                 "data": {"text": "第四条"}}]}})
    h3 = SB.SANDBOX.history(0)
    bots3 = [e["text"] for e in h3["events"] if e["role"] == "bot"]
    check("I4", "游标只前进：重拉不重发、新动作才出",
          bots2 == ["第一条", "[图片]第二条[语音]", "第三条"]
          and bots3 == bots2 + ["第四条"],
          "bots2=%s bots3=%s" % (bots2, bots3))

    # I5 history 形状与 since
    evs = h3["events"]
    seqs = [e["seq"] for e in evs]
    ok5 = (set(h3.keys()) == {"events", "seq"}
           and all(set(e.keys()) == {"seq", "role", "text", "ts"} for e in evs)
           and seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
           and all(isinstance(s, int) for s in seqs)
           and h3["seq"] == max(seqs)
           and any(e["role"] == "user" and e["text"] == "你好" for e in evs)
           and [e["text"] for e in evs if e["seq"] > seqs[0]]
               == [e["text"] for e in evs][1:])
    check("I5", "history 形状：seq 单调整数、since 过滤、用户事件在内",
          ok5, json.dumps(evs, ensure_ascii=False)[:300])

    # I6 取回复带同一个 WS 令牌头（假协议端控制口要令牌：不带对就取不到）
    check("I6", "取回复（GET /sent）带 Authorization＝Bearer <ws 令牌>",
          len(SENT_TOKENS) >= 2
          and SENT_TOKENS == ["Bearer %s" % ws_tok] * len(SENT_TOKENS),
          "n=%d" % len(SENT_TOKENS))

    # I7 注入被拒：固定文案、不记用户事件
    n_inj = len(INJECT_BODIES)
    n_ev = SB.SANDBOX.history(0)["seq"]
    HTTP_ROUTES[(0, "POST", "/inject")] = lambda body, headers: {
        "ok": False, "error": "unauthorized"}
    r7 = SB.SANDBOX.send("会被拒的一句话")
    note_status(r7)
    HTTP_ROUTES[(0, "POST", "/inject")] = _inject_ok
    check("I7", "注入被拒：回固定文案、不记用户事件",
          r7 == {"ok": False, "error": "沙盒发送失败，请重试"}
          and len(INJECT_BODIES) == n_inj
          and SB.SANDBOX.history(0)["seq"] == n_ev, repr(r7))


def case_t_stop(sb_dir):
    cid, desc = "T1", "stop：优雅停顺序 agent→daemon（带令牌）→结束 mock→关作业对象→删目录"
    t_http_before = len(HTTP_CALLS)
    st = note_status(SB.SANDBOX.stop())
    ok = st.get("state") == "stopped"
    downs = [(i, _ts, p, m, pa) for i, (_ts, p, m, pa, _b, _h)
             in enumerate(HTTP_CALLS) if pa in ("/admin/shutdown", "/shutdown")
             and m == "POST"]
    agent_idx = [i for i, _t, _p, _m, pa in downs if pa == "/admin/shutdown"]
    daemon_idx = [i for i, _t, _p, _m, pa in downs if pa == "/shutdown"]
    ok &= (agent_idx and daemon_idx and agent_idx[0] < daemon_idx[0])
    close_ts = [t for c, t in JOB_CALLS if c == "close"]
    shut_ts = [t for t, _p, _m, pa, _b, _h in HTTP_CALLS
               if pa in ("/admin/shutdown", "/shutdown")]
    ok &= bool(close_ts) and bool(shut_ts) and close_ts[-1] > max(shut_ts)
    ok &= SPAWNS[0].term_calls >= 1 and SPAWNS[1].term_calls == 0 \
        and SPAWNS[2].term_calls == 0
    # 审查 A2：原先断言的是 SB.SANDBOX._dir——stop 走完它已被清成空串、isdir("") 恒假
    # （恒真）；改成断言启动时记下的那个目录确实不在了
    ok &= bool(sb_dir) and not os.path.isdir(sb_dir)
    toks = {t for _role, t in SHUTDOWN_TOKENS}
    ok &= len(toks) == 1 and all(re.fullmatch(r"[0-9a-f]{64}", t) for t in toks)
    ok &= toks and toks == set(STATUS_TOKENS)
    check(cid, desc, ok,
          "st=%r downs=%s close=%s term=%s dirs=%s" % (
              st.get("state"), [(p, pa) for _i, _t, p, _m, pa in downs],
              bool(close_ts), [p.term_calls for p in SPAWNS], sandbox_dirs()))
    check("T1b", "优雅停请求只发一轮", len(downs) == 2,
          "downs=%d (before=%d)" % (len(downs), t_http_before))

    st2 = note_status(SB.SANDBOX.stop())
    check("T2", "重复 stop 幂等", st2 == {"state": "stopped", "error": None}
          and not os.listdir(SBX_ROOT), repr(st2))

    st3 = note_status(SB.SANDBOX.send("在吗"))
    check("T2b", "停止后 send 报「沙盒没有在运行」",
          st3 == {"ok": False, "error": "沙盒没有在运行"}, repr(st3))
    note_status(st3)


def case_w_sweep():
    cid = "W"
    if not require_sb(cid, "sweep 组"):
        return
    reset_stubs()
    now = int(time.time())
    PID_ALIVE.clear()
    PID_ALIVE[os.getpid()] = True

    def mk(name, owner):
        d = os.path.join(SBX_ROOT, name)
        os.makedirs(d, exist_ok=True)
        if owner is not None:
            with open(os.path.join(d, "owner.json"), "w", encoding="utf-8") as f:
                json.dump(owner, f)
        return d

    mk("zcode-qq-bot-sandbox-alive", {"pid": os.getpid(), "created": now})
    mk("zcode-qq-bot-sandbox-dead", {"pid": 999001, "created": now})
    mk("zcode-qq-bot-sandbox-old", {"pid": os.getpid(),
                                    "created": now - 25 * 3600})
    mk("zcode-other-prefix-x", {"pid": 999001, "created": now - 25 * 3600})
    mk("zcode-qq-bot-sandbox-noowner", None)
    d6 = mk("zcode-qq-bot-sandbox-noowner-old", None)
    old_t = now - 25 * 3600
    os.utime(d6, (old_t, old_t))
    d7a = mk("zcode-qq-bot-sandbox-partial", {"foo": 1})
    d7b = mk("zcode-qq-bot-sandbox-partial-old", {"foo": 1})
    os.utime(d7b, (old_t, old_t))
    removed = SB.sweep()
    alive_kept = os.path.isdir(os.path.join(SBX_ROOT, "zcode-qq-bot-sandbox-alive"))
    dead_gone = not os.path.isdir(os.path.join(SBX_ROOT, "zcode-qq-bot-sandbox-dead"))
    old_gone = not os.path.isdir(os.path.join(SBX_ROOT, "zcode-qq-bot-sandbox-old"))
    other_kept = os.path.isdir(os.path.join(SBX_ROOT, "zcode-other-prefix-x"))
    noowner_kept = os.path.isdir(os.path.join(SBX_ROOT, "zcode-qq-bot-sandbox-noowner"))
    check("W1", "sweep：别人的活沙盒不碰", alive_kept and
          "zcode-qq-bot-sandbox-alive" not in removed,
          "removed=%s" % removed)
    check("W2", "sweep：进程号已死的删", dead_gone and
          "zcode-qq-bot-sandbox-dead" in removed, "removed=%s" % removed)
    check("W3", "sweep：超 24 小时的删", old_gone and
          "zcode-qq-bot-sandbox-old" in removed, "removed=%s" % removed)
    check("W4", "sweep：别的前缀不碰", other_kept and
          "zcode-other-prefix-x" not in removed, "removed=%s" % removed)
    check("W5", "sweep：owner.json 读不出/没有的不碰", noowner_kept and
          "zcode-qq-bot-sandbox-noowner" not in removed, "removed=%s" % removed)
    noowner_old_gone = not os.path.isdir(d6)
    check("W6", "sweep：没有 owner.json 但目录本身超 24 小时的删",
          noowner_old_gone and "zcode-qq-bot-sandbox-noowner-old" in removed,
          "removed=%s" % removed)
    check("W7", "sweep：owner.json 残缺（判不出主人）的——新鲜的不碰、目录超 24 小时的删",
          os.path.isdir(d7a) and "zcode-qq-bot-sandbox-partial" not in removed
          and not os.path.isdir(d7b)
          and "zcode-qq-bot-sandbox-partial-old" in removed,
          "removed=%s" % removed)
    for n in ("zcode-qq-bot-sandbox-alive", "zcode-other-prefix-x",
              "zcode-qq-bot-sandbox-noowner", "zcode-qq-bot-sandbox-partial"):
        shutil.rmtree(os.path.join(SBX_ROOT, n), ignore_errors=True)


def case_j2_job_create_fail():
    cid, desc = "J2", "作业对象建不出来：state=error、零拉起、沙盒目录已删"
    if not require_sb(cid, desc):
        return
    reset_stubs()
    JOB_CREATE_FAIL["on"] = True
    st = note_status(SB.SANDBOX.start())
    ok = (st.get("state") == "error" and not SPAWNS and not sandbox_dirs()
          and "close" not in [c for c, _t in JOB_CALLS])
    check(cid, desc, ok, "st=%r spawns=%d dirs=%s" % (st, len(SPAWNS), sandbox_dirs()))
    note_status(st)


def case_j3_assign_fail():
    cid, desc = "J3", "分配失败：已拉起的被结束、目录已删、state=error"
    if not require_sb(cid, desc):
        return
    reset_stubs()
    wire_happy_routes()
    PORT_OPEN_ALL["on"] = True
    JOB_ASSIGN_FAIL["after"] = 3
    st = note_status(SB.SANDBOX.start())
    ok = (st.get("state") == "error"
          and len(SPAWNS) == 3
          and all(p.term_calls >= 1 for p in SPAWNS)
          and "close" in [c for c, _t in JOB_CALLS]
          and not sandbox_dirs())
    check(cid, desc, ok, "st=%r term=%s dirs=%s" % (
        st, [p.term_calls for p in SPAWNS], sandbox_dirs()))
    note_status(st)


def case_r2_ready_timeout():
    cid, desc = "R2", "就绪超时：按失败收尾（停进程、关作业对象、删目录、state=error）"
    if not require_sb(cid, desc):
        return
    reset_stubs()
    PORT_OPEN_ALL["on"] = True        # 端口通、HTTP 永远不通
    SB.READY_TIMEOUT_SEC = 1.0
    st = note_status(SB.SANDBOX.start())
    SB.READY_TIMEOUT_SEC = 4.0
    ok = (st.get("state") == "error"
          and len(SPAWNS) == 3 and all(p.term_calls >= 1 for p in SPAWNS)
          and "close" in [c for c, _t in JOB_CALLS]
          and not sandbox_dirs())
    check(cid, desc, ok, "st=%r term=%s dirs=%s" % (
        st, [p.term_calls for p in SPAWNS], sandbox_dirs()))
    note_status(st)


def case_r3_ws_not_connected():
    cid, desc = "R3", "daemon 的 /status 回 ws_connected=False：不算就绪——走到超时、按失败收尾"
    if not require_sb(cid, desc):
        return
    reset_stubs()
    wire_happy_routes()
    PORT_OPEN_ALL["on"] = True        # 端口全通、健康检查全通，只有 /status 说没连上
    HTTP_ROUTES[(0, "GET", "/status")] = lambda body, headers: {
        "ok": True, "ws_connected": False}
    SB.READY_TIMEOUT_SEC = 1.0
    st = note_status(SB.SANDBOX.start())
    SB.READY_TIMEOUT_SEC = 4.0
    n_status = sum(1 for _t, _p, _m, pa, _b, _h in HTTP_CALLS if pa == "/status")
    ok = (st.get("state") == "error" and st.get("error") == SB.ERR_START
          and n_status >= 1                 # 确实问到了 /status（不是没走到那一步）
          and len(SPAWNS) == 3 and all(p.term_calls >= 1 for p in SPAWNS)
          and "close" in [c for c, _t in JOB_CALLS]
          and not sandbox_dirs())
    check(cid, desc, ok, "st=%r n_status=%d term=%s dirs=%s" % (
        st, n_status, [p.term_calls for p in SPAWNS], sandbox_dirs()))


def case_e2_no_key():
    cid, desc = "E2", "没有可用模型密钥：固定文案、不拉起、无目录残留"
    if not require_sb(cid, desc):
        return
    reset_stubs()
    SB.SANDBOX.key_check = lambda: False
    st = note_status(SB.SANDBOX.start())
    SB.SANDBOX.key_check = lambda: True
    ok = (st == {"state": "error", "error": "没有可用的模型密钥"}
          and not SPAWNS and not sandbox_dirs())
    check(cid, desc, ok, "st=%r dirs=%s" % (st, sandbox_dirs()))


def case_e3_error_hygiene():
    cid, desc = "E3", "error 文案卫生：无长十六进制、无路径、无 4 位以上数字"
    if not require_sb(cid, desc):
        return
    ok = bool(ERR_SEEN)
    bad = []
    for e in ERR_SEEN:
        if (re.search(r"[0-9a-fA-F]{16,}", e) or "\\" in e or "/" in e
                or re.search(r"\d{4,}", e)):
            bad.append(redact(e))
    check(cid, desc, ok and not bad, "seen=%d bad=%s" % (len(ERR_SEEN), bad))


def case_e4_concurrent_start():
    cid, desc = "E4", "并发 start 只起一套"
    if not require_sb(cid, desc):
        return
    reset_stubs()
    wire_happy_routes()
    PORT_OPEN_ALL["on"] = True
    box = []

    def go():
        box.append(note_status(SB.SANDBOX.start()))

    ts = [threading.Thread(target=go) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    ok = len(SPAWNS) == 3 and all(
        b.get("state") in ("running", "starting") for b in box)
    check(cid, desc, ok, "spawns=%d sts=%r" % (
        len(SPAWNS), [b.get("state") for b in box]))
    SB.SANDBOX.stop()
    note_status({"state": "stopped"})


def case_t3_rmtree_fail():
    cid, desc = "T3", "目录删不掉：stop 不抛、state 照常收"
    if not require_sb(cid, desc):
        return
    reset_stubs()
    wire_happy_routes()
    PORT_OPEN_ALL["on"] = True
    note_status(SB.SANDBOX.start())
    d = SB.SANDBOX._dir
    REMOVE_FAIL["on"] = True
    try:
        st = note_status(SB.SANDBOX.stop())
        raised = False
    except Exception as e:                       # 不许走到这里
        st = {"state": "?", "error": repr(e)}
        raised = True
    REMOVE_FAIL["on"] = False
    check(cid, desc, not raised and st.get("state") == "stopped", repr(st))
    # 清掉这个删不掉的残留（stub 期间没真删）
    if d and os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)


def case_t4_shutdown():
    cid, desc = "T4", "shutdown 幂等：连调两次不抛"
    if not require_sb(cid, desc):
        return
    try:
        SB.SANDBOX.shutdown()
        SB.SANDBOX.shutdown()
        ok = True
    except Exception as e:
        ok = False
        note_status({"error": repr(e)})
    check(cid, desc, ok, "")


# ---------------------------------------------------------------------------
# M 组：真 mock_onebot 子进程（派单第四节的唯一例外）
# ---------------------------------------------------------------------------

ALL_PROCS = []


def real_free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        p = int(s.getsockname()[1])
    finally:
        s.close()
    return p


def real_port_open(p):
    try:
        s = socket.create_connection(("127.0.0.1", int(p)), timeout=0.6)
        s.close()
        return True
    except OSError:
        return False


def http_req(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=5)
    try:
        hdrs = dict(headers or {})
        conn.request(method, path,
                     body=json.dumps(body).encode("utf-8") if body is not None else None,
                     headers=hdrs)
        r = conn.getresponse()
        return r.status, r.read().decode("utf-8", "replace")
    finally:
        conn.close()


def case_m_real_mock():
    cid, desc = "M", "真 mock_onebot（--token）：控制口三接口要令牌"
    if not D_OK:
        check("M1", desc, False, "qq_daemon 导入失败: %s" % D_IMPORT_ERR)
        return
    tok = "sandbox-smoke-" + os.urandom(12).hex()
    wp, ap_ = real_free_port(), real_free_port()
    while ap_ == wp or ap_ in BAN or wp in BAN:
        wp, ap_ = real_free_port(), real_free_port()
    ok1 = (wp not in BAN and ap_ not in BAN and wp != ap_)
    check("M1", "真 mock：端口现取且不等于生产端口", ok1,
          "wp=%d api=%d" % (wp, ap_))
    proc = None
    try:
        proc = subprocess.Popen(
            [sys.executable, os.path.join(SCRIPTS_DIR, "mock_onebot.py"),
             "--ws-port", str(wp), "--api-port", str(ap_), "--token", tok],
            cwd=SCRIPTS_DIR, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        ALL_PROCS.append(proc)
        end = time.time() + 10
        while time.time() < end and not real_port_open(wp):
            time.sleep(0.2)
        if not real_port_open(wp):
            check("M2", desc, False, "mock WS 端口 10 秒没就绪 exit=%s" % proc.poll())
            return
        ws = D.WSClient("ws://127.0.0.1:%d" % wp, token=tok, idle_timeout=3)
        try:
            ws.connect()
            conn_ok = ws.connected
            # 无令牌 → 三接口一律 401
            s1, _b1 = http_req(ap_, "GET", "/sent")
            s2, _b2 = http_req(ap_, "POST", "/inject", {"event": {}})
            s3, _b3 = http_req(ap_, "POST", "/reset", {})
            check("M2", "带 --token：/sent、/inject、/reset 无令牌一律 401",
                  conn_ok and (s1, s2, s3) == (401, 401, 401),
                  "conn=%s sts=%r" % (conn_ok, (s1, s2, s3)))
            # 带令牌 → 正常：动作入 /sent、/inject 通、/reset 清空
            auth = {"Authorization": "Bearer %s" % tok}
            s4, b4 = http_req(ap_, "GET", "/sent", headers=auth)
            if conn_ok:
                ws.send_text(json.dumps({"action": "send_private_msg",
                                         "params": {"user_id": 10001,
                                                    "message": [{"type": "text",
                                                                 "data": {"text": "x"}}]}}))
                time.sleep(0.5)
            s5, b5 = http_req(ap_, "GET", "/sent", headers=auth)
            n_actions = len((json.loads(b5) or {}).get("actions") or []) \
                if s5 == 200 else -1
            s6, b6 = http_req(ap_, "POST", "/inject", {"event": {"post_type": "message"}},
                              headers=auth)
            inj_ok = s6 == 200 and (json.loads(b6) or {}).get("injected") is True
            s7, _b7 = http_req(ap_, "POST", "/reset", {}, headers=auth)
            s8, b8 = http_req(ap_, "GET", "/sent", headers=auth)
            n_after = len((json.loads(b8) or {}).get("actions") or []) \
                if s8 == 200 else -1
            check("M3", "带令牌：WS 连上、动作入 /sent、/inject 通、/reset 清空",
                  conn_ok and s4 == 200 and s5 == 200 and n_actions >= 1
                  and inj_ok and s7 == 200 and n_after == 0,
                  "s4=%d s5=%d n=%d s6=%d s7=%d n_after=%d" % (
                      s4, s5, n_actions, s6, s7, n_after))
            s9, _b9 = http_req(ap_, "GET", "/sent",
                               headers={"Authorization": "Bearer wrong-" + tok})
            check("M4", "错令牌也 401", s9 == 401, "st=%d" % s9)
        finally:
            try:
                ws.close()
            except Exception:
                pass
    finally:
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=8)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        gone = proc is not None and proc.poll() is not None
        ports_closed = not real_port_open(wp) and not real_port_open(ap_)
        check("M5", "收尾：子进程都退出、端口都不通", gone and ports_closed,
              "gone=%s wp_open=%s api_open=%s" % (
                  gone, real_port_open(wp), real_port_open(ap_)))


# ---------------------------------------------------------------------------
# Q 组：静态断言
# ---------------------------------------------------------------------------

def case_q_static():
    cid, desc = "Q1", "qq_app 静态：--service mock 分支（import mock_onebot、调 main()）"
    try:
        with open(os.path.join(SCRIPTS_DIR, "qq_app.py"), "r", encoding="utf-8") as f:
            src = f.read()
    except OSError as e:
        check(cid, desc, False, repr(e))
        return
    check(cid, desc, 'which == "mock"' in src and "import mock_onebot" in src
          and "mock_onebot.main()" in src,
          "branch=%s imp=%s main=%s" % ('which == "mock"' in src,
                                        "import mock_onebot" in src,
                                        "mock_onebot.main()" in src))
    try:
        with open(os.path.join(SCRIPTS_DIR, "mock_onebot.py"), "r",
                  encoding="utf-8") as f:
            msrc = f.read()
    except OSError as e:
        check("Q2", "静态", False, repr(e))
        return
    check("Q2", "mock_onebot 静态：控制口令牌闸存在、且不带 --token 时不生效",
          "def _ctrl_authed" in msrc
          and msrc.count("self._ctrl_authed()") == 2
          and "if not outer.token:" in msrc
          and 'return self.headers.get("Authorization") == "Bearer %s" % outer.token' in msrc,
          "gate=%s calls=%d cond=%s cmp=%s" % (
              "def _ctrl_authed" in msrc,
              msrc.count("self._ctrl_authed()"),
              "if not outer.token:" in msrc,
              'return self.headers.get("Authorization") == "Bearer %s" % outer.token' in msrc))


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def _run_case(fn, *args):
    """单用例兜底：用例自己炸了记一条 FAIL，不拖垮整场。"""
    try:
        return fn(*args)
    except BaseException as e:
        check("CRASH", "%s 用例异常" % fn.__name__, False, repr(e))
        return None


def main():
    info("被测 scripts 目录: %s" % SCRIPTS_DIR)
    if MUT:
        info("变异标签: %s" % MUT)
    info("生产端口守卫已挂载: %s" % ("sitecustomize" in sys.modules))
    _run_case(case_e5_cold)
    _run_case(case_e1_status_shape)
    _run_case(case_p2_real_free_port)
    seeded = _run_case(case_happy_and_seed)
    if seeded:
        sb_dir, ws_tok = seeded
        _run_case(case_s11_s12, sb_dir)
        _run_case(case_p1_ports, sb_dir)
        _run_case(case_l_spawn, sb_dir, ws_tok)
        _run_case(case_j1_job)
        _run_case(case_r1_ready_order, sb_dir)
        _run_case(case_i_inject_history, ws_tok)
        _run_case(case_t_stop, sb_dir)
    _run_case(case_w_sweep)
    _run_case(case_j2_job_create_fail)
    _run_case(case_j3_assign_fail)
    _run_case(case_r2_ready_timeout)
    _run_case(case_r3_ws_not_connected)
    _run_case(case_e2_no_key)
    _run_case(case_e3_error_hygiene)
    _run_case(case_e4_concurrent_start)
    _run_case(case_t3_rmtree_fail)
    _run_case(case_t4_shutdown)
    _run_case(case_m_real_mock)
    _run_case(case_q_static)
    fails = [cid for cid, ok in RESULTS if not ok]
    info("共 %d 条断言，绿 %d 红 %d%s" % (
        len(RESULTS), len(RESULTS) - len(fails), len(fails),
        ("，红: " + " ".join(fails)) if fails else ""))
    return 1 if fails else 0


if __name__ == "__main__":
    _rc = 1
    try:
        _rc = main()
    finally:
        for _p in ALL_PROCS:
            try:
                if _p.poll() is None:
                    _p.terminate()
                    _p.wait(timeout=5)
            except Exception:
                pass
        shutil.rmtree(TMP, ignore_errors=True)
        print("INFO 临时目录已删: %s (存在=%s)" % (TMP, os.path.exists(TMP)),
              flush=True)
    sys.exit(_rc)
