# -*- coding: utf-8 -*-
"""冒烟：WP-22 协议状态上报（连接错误分类、协议端能力探测、发图/发语音前判能力）。

覆盖：
  A ws_error_kind 分类表（3.2）
  B _on_ws_status：断开分类 + 清能力表 / connected 清错 / last_error 为 None 时保持
  C _query_capabilities：三项正常 / 单项抛异常 / 返回非字典 / 探测期间连接换人（两处）
  D _probe_loop 探活成功后的能力补探（每条连接上限 5 次）
  E send_image / send_record / _send_one 发送前判能力
  F status() 新增 ws_error / onebot_capabilities，原有字段一个不少
  G qq_tts.send_voice：能力预检 + {"ok": false} 不算发送成功
  H 看门狗 _wd_check_once 的 WS 未连接 detail 文案
  I 状态页掉线横幅与框架管理页实测能力行（node 沙箱跑页面脚本，api() 打桩）
  J 发图 / 发语音的入口拒绝经控制端口回 ok:false，大脑侧拿到的是应答而不是异常
    （起真实的控制端口服务，回环地址、临时端口；大脑侧模块只装载一次）

用法：
  python BOT_REPORTS/_smoke_ws_status.py [--scripts <被测 scripts 目录>] [--base <基线目录>]
  默认被测＝仓库 plugins/qq-bot/scripts；--base 给 git archive 导出的基线 scripts 目录时
  另做两件事：整套断言对基线再跑一遍（新断言应当红，行首标 [base]），并把「与旧页面
  逐字节相同」的横幅/框架卡片做成两边渲染对照（I5/I7c；不带 --base 时用写死的旧横幅
  常量做静态对照，I2/I3）。--mutate M1..M12 在被测目录的临时副本上改坏一处实现，验证
  对应断言能抓住（详见 MUTATIONS）。

全部离线：不连任何服务端口；数据目录隔离（QQBOT_DATA_DIR 指到一次性目录，
名字带 qqbot_wsstatus_iso_，跑完删）。页面脚本在 node 沙箱里跑（做法照
_smoke_uifix2.py：JS 文本运行时落到临时目录再跑；node 不在时打 FAIL 不静默跳过）。
"""
import argparse
import http.client
import importlib.util
import io
import json
import logging
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time

_TMP = tempfile.mkdtemp(prefix="qqbot_wsstatus_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测 scripts 目录（仓库当前版或任意导出/变异副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（git archive 导出副本）；给了才跑基线红绿与逐字节对照")
ap.add_argument("--mutate", default="", help="M1..M12：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

SCRIPTS = os.path.abspath(args.scripts)
sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_daemon as D  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_tts as TTS  # noqa: E402
import qq_admin_ui as U  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

LOGS = []


def _collect_out(line):
    LOGS.append(line)


D.out = _collect_out  # daemon 的 AGENT_LOG 收进列表，不混进 PASS/FAIL 输出

passed = 0
fails = []


def chk(name, cond, extra=""):
    global passed
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra))[:200] if (extra and not cond) else ""))
    if cond:
        passed += 1
    else:
        fails.append(name)


def skip(name, why=""):
    print("SKIP " + name + ((" | " + why) if why else ""))


def load_bundle(src_dir, tag):
    """把另一份 scripts 以独立模块名装进来（qq_common/qq_services 等共享
    sys.modules 里已加载的那份——本单不改那些文件，两边内容一致）。"""
    mods = {}
    for name in ("qq_daemon", "qq_tts", "qq_admin_ui"):
        path = os.path.join(os.path.abspath(src_dir), name + ".py")
        if not os.path.isfile(path):
            raise SystemExit("%s 目录里找不到 %s" % (src_dir, name))
        spec = importlib.util.spec_from_file_location("%s_%s" % (name, tag), path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["%s_%s" % (name, tag)] = mod
        spec.loader.exec_module(mod)
        mods[name] = mod
    mods["qq_daemon"].out = _collect_out  # 基线/变异副本的日志同样只收不发
    return {"D": mods["qq_daemon"], "TTS": mods["qq_tts"],
            "U": mods["qq_admin_ui"], "dir": os.path.abspath(src_dir)}


_MISSING = object()


class patched(object):
    """临时替换对象属性（缺席属性用哨兵记录，退出时恢复/补删）。"""

    def __init__(self, obj, **names):
        self.obj = obj
        self.names = names
        self.old = {}

    def __enter__(self):
        for k, v in self.names.items():
            self.old[k] = getattr(self.obj, k, _MISSING)
            setattr(self.obj, k, v)
        return self

    def __exit__(self, *exc):
        for k, v in self.old.items():
            if v is _MISSING:
                try:
                    delattr(self.obj, k)
                except AttributeError:
                    pass
            else:
                setattr(self.obj, k, v)
        return False


class StubWS(object):
    """假 WS 客户端：只带 _on_ws_status / _query_capabilities 读的属性。"""

    def __init__(self, last_error=None, connected=True):
        self.last_error = last_error
        self.sock = object()
        self.connected = connected


def fresh_daemon(bnd):
    return bnd["D"].Daemon(ws_url="", token="", cfg={}, ctl_port=0)


def make_action_stub(raise_actions=()):
    """_call_action 替身：记录调用，按动作给固定应答（离线，不出网）。"""
    calls = []

    def act(action, params, timeout=None):
        calls.append(action)
        if action in raise_actions:
            raise RuntimeError("smoke stub: %s 不可用" % action)
        if action == "get_login_info":
            return {"user_id": 10001, "nickname": "冒烟号"}
        if action == "get_version_info":
            return {"app_name": "MockCat", "app_version": "1.2.3",
                    "protocol_version": "v11", "extra": "不取的键"}
        if action == "can_send_image":
            return {"yes": True}
        if action == "can_send_record":
            return {"yes": False}
        return {"message_id": "m1"}

    return act, calls


class _FakeSSLError(ssl.SSLError):
    def __init__(self):
        pass


def _cert_verify_error():
    """真实类型 ssl.SSLCertVerificationError 的实例（它同时是 SSLError 与 ValueError
    的子类）。各 Python 版本的构造签名不同：三种参数、两种参数逐个试。"""
    cls = getattr(ssl, "SSLCertVerificationError", None)
    if cls is None:
        return None
    for a in ((1, 20, "unable to get local issuer certificate"),
              (1, "unable to get local issuer certificate")):
        try:
            return cls(*a)
        except TypeError:
            continue
    return None


# ---------------------------------------------------------------------------
# A ws_error_kind（3.2 分类表，每类一条）
# ---------------------------------------------------------------------------
def t_a(bnd, chk):
    Dm = bnd["D"]
    fk = getattr(Dm, "ws_error_kind", None)
    chk("A1 None→None", bool(fk) and fk(None) is None)
    chk("A2 ValueError→config", bool(fk) and fk(ValueError("ws_url 必须是 ws:// 或 wss://")) == "config")
    chk("A3 401拒绝→authentication", bool(fk) and fk(RuntimeError("WS 握手被拒绝: 401")) == "authentication")
    chk("A4 403拒绝→authentication", bool(fk) and fk(RuntimeError("WS 握手被拒绝: 403")) == "authentication")
    chk("A5 SSLError→tls", bool(fk) and fk(_FakeSSLError()) == "tls")
    chk("A6 连接被拒→refused", bool(fk) and fk(ConnectionRefusedError(10061, "因目标计算机积极拒绝，无法连接。")) == "refused")
    chk("A7 超时→timeout", bool(fk) and fk(socket.timeout("timed out")) == "timeout")
    chk("A8 WS握手失败→handshake", bool(fk) and fk(RuntimeError("WS 握手响应头无效")) == "handshake")
    chk("A9 握手失败(无WS前缀)→handshake", bool(fk) and fk(RuntimeError("握手响应过大")) == "handshake")
    chk("A10 stopping→None", bool(fk) and fk(RuntimeError("stopping")) is None)
    chk("A11 其它断开→connection", bool(fk) and fk(RuntimeError("连接断开")) == "connection")
    # 证书校验失败同时是 ValueError 的子类：tls 的判断必须排在 config 前面
    cve = _cert_verify_error()
    chk("A12 证书校验失败→tls（它也是 ValueError 的子类，不能被 config 截胡）",
        bool(fk) and cve is not None and isinstance(cve, ValueError)
        and isinstance(cve, ssl.SSLError) and fk(cve) == "tls",
        "kind=%r" % (fk(cve) if (fk and cve is not None) else None,))
    chk("A13 SSLError 的其它子类→tls",
        bool(fk) and fk(ssl.SSLEOFError(8, "EOF occurred in violation of protocol")) == "tls")
    # 连上以后的两种读超时：WSClient 把它们包成带固定文案的 ConnectionError
    chk("A14 连上后心跳超时→timeout",
        bool(fk) and fk(ConnectionError("OneBot WebSocket 心跳超时")) == "timeout")
    chk("A15 分帧中途超时→timeout",
        bool(fk) and fk(ConnectionError("WS 在分帧中途超时")) == "timeout")
    chk("A16 其它 ConnectionError 仍是 connection",
        bool(fk) and fk(ConnectionError("远程主机强迫关闭了一个现有的连接")) == "connection")


# ---------------------------------------------------------------------------
# B _on_ws_status（3.3）
# ---------------------------------------------------------------------------
def t_b(bnd, chk):
    Dm = bnd["D"]
    d = fresh_daemon(bnd)
    d.ws = StubWS(last_error=ConnectionRefusedError(10061, "x"))
    with d.lock:
        d.onebot_capabilities = {"image": True, "record": True}
    d._on_ws_status("disconnected", "[Errno 10061] 连不上")
    chk("B1 断开(连接被拒)：ws_error=refused 且能力表被清空",
        getattr(d, "ws_error", "__缺__") == "refused" and d.onebot_capabilities == {},
        "ws_error=%r caps=%r" % (getattr(d, "ws_error", "__缺__"), d.onebot_capabilities))
    d2 = fresh_daemon(bnd)
    d2.ws = StubWS()
    d2._call_action, _calls2 = make_action_stub(
        raise_actions=("get_version_info", "can_send_image", "can_send_record"))
    # 先污染再连上：不先置一个故障类别，「清回 None」的断言恒真
    with d2.lock:
        d2.ws_error = "refused"
        d2._caps_probes = 5
    d2._on_ws_status("connected", "ws://127.0.0.1:59999")
    chk("B2 connected：ws_error 清回 None", getattr(d2, "ws_error", "__缺__") is None,
        "ws_error=%r" % (getattr(d2, "ws_error", "__缺__"),))
    chk("B2b connected：这条连接的补探计数清零",
        getattr(d2, "_caps_probes", "__缺__") == 0,
        "_caps_probes=%r" % (getattr(d2, "_caps_probes", "__缺__"),))
    d3 = fresh_daemon(bnd)
    d3.ws = StubWS(last_error=ConnectionRefusedError(10061, "x"))
    d3._on_ws_status("disconnected", "x")
    before = getattr(d3, "ws_error", "__缺__")
    d3.ws = StubWS(last_error=None)
    d3._on_ws_status("disconnected", "拿不到原因")
    chk("B3 last_error 为 None 的断开：ws_error 保持原值",
        before == "refused" and getattr(d3, "ws_error", "__缺__") == "refused"
        and d3.onebot_capabilities == {})
    d3.ws = StubWS(last_error=ConnectionError("stopping"))
    d3._on_ws_status("disconnected", "stopping")
    chk("B4 主动停止(stopping)：ws_error 不算故障、保持原值",
        getattr(d3, "ws_error", "__缺__") == "refused")


# ---------------------------------------------------------------------------
# C _query_capabilities（3.4）
# ---------------------------------------------------------------------------
def t_c(bnd, chk):
    Dm = bnd["D"]
    if not hasattr(Dm.Daemon, "_query_capabilities"):
        chk("C1 三项正常全记录", False, "旧代码没有 _query_capabilities")
        chk("C2 单项抛异常不记该项", False, "旧代码没有 _query_capabilities")
        chk("C3 返回非字典不记", False, "旧代码没有 _query_capabilities")
        chk("C4 探测中连接换人不写入", False, "旧代码没有 _query_capabilities")
        chk("C5 末项后换连接不写入", False, "旧代码没有 _query_capabilities")
        return
    d = fresh_daemon(bnd)
    d.ws = StubWS()
    connection = d.ws.sock
    d._call_action, _ = make_action_stub()
    d._query_capabilities(connection)
    caps = dict(d.onebot_capabilities)
    chk("C1 三项正常：三个键都在且 version 只含三个键",
        caps.get("image") is True and caps.get("record") is False
        and caps.get("version") == {"app_name": "MockCat", "app_version": "1.2.3",
                                    "protocol_version": "v11"},
        repr(caps))
    d2 = fresh_daemon(bnd)
    d2.ws = StubWS()
    conn2 = d2.ws.sock
    stub2, _ = make_action_stub(raise_actions=("can_send_image",))
    d2._call_action = stub2
    d2._query_capabilities(conn2)
    caps2 = dict(d2.onebot_capabilities)
    chk("C2 can_send_image 抛异常：无 image 键、其余在",
        "image" not in caps2 and caps2.get("version") and "record" in caps2, repr(caps2))
    d3 = fresh_daemon(bnd)
    d3.ws = StubWS()
    conn3 = d3.ws.sock
    calls3 = []

    def act3(action, params, timeout=None):
        calls3.append(action)
        if action == "get_version_info":
            return {"app_name": "MockCat"}
        if action == "can_send_image":
            return {"yes": True}
        if action == "can_send_record":
            return "不是字典"
        return {}

    d3._call_action = act3
    d3._query_capabilities(conn3)
    caps3 = dict(d3.onebot_capabilities)
    chk("C3 返回非字典：不记该项、继续下一项",
        caps3.get("version") and caps3.get("image") is True and "record" not in caps3
        and len(calls3) == 3, repr(caps3))
    d4 = fresh_daemon(bnd)
    d4.ws = StubWS()
    conn4 = d4.ws.sock
    with d4.lock:
        d4.onebot_capabilities = {"image": True}
    state4 = {"n": 0}

    def act4(action, params, timeout=None):
        state4["n"] += 1
        if state4["n"] == 1:
            d4.ws = StubWS()  # 探测中途连接换人（重连成功）
        return {"app_name": "MockCat"}

    d4._call_action = act4
    d4._query_capabilities(conn4)
    chk("C4 探测中途连接换人：不写入（提前放弃）",
        dict(d4.onebot_capabilities) == {"image": True},
        repr(d4.onebot_capabilities))
    d5 = fresh_daemon(bnd)
    d5.ws = StubWS()
    conn5 = d5.ws.sock
    with d5.lock:
        d5.onebot_capabilities = {"image": True}
    state5 = {"n": 0}

    def act5(action, params, timeout=None):
        state5["n"] += 1
        if state5["n"] == 3:
            d5.ws = StubWS()  # 末一项应答之后、写回之前连接换人
        return {"yes": True}

    d5._call_action = act5
    d5._query_capabilities(conn5)
    chk("C5 末项之后换连接：写回前的核对拦住，不写入",
        dict(d5.onebot_capabilities) == {"image": True},
        repr(d5.onebot_capabilities))


# ---------------------------------------------------------------------------
# D _probe_loop 补探（3.5）
# ---------------------------------------------------------------------------
def t_d(bnd, chk):
    real_sleep = time.sleep

    def caps_of(dd):
        return getattr(dd, "onebot_capabilities", None)

    def run_rounds(d, wait_evt=None, extra_ready=None, max_sleeps=80):
        """把 _probe_loop 跑起来：time.sleep 换成计数桩（探测在每轮 9×sleep 之后）。
        等待条件：wait_evt+extra_ready 满足（补探写回完成）或 sleep 次数到上限，
        然后才置 stop——避免在补探线程写回前就把 stop_flag 立起来让它提前放弃。"""
        sleeps = {"n": 0}

        def fake_sleep(sec):
            sleeps["n"] += 1
            return None

        d._ws_recv_watchdog = lambda: None
        d._sched_ban_tick = lambda: None
        th = threading.Thread(target=d._probe_loop, daemon=True)
        time.sleep = fake_sleep
        try:
            th.start()
            deadline = time.time() + 20
            while time.time() < deadline and th.is_alive():
                if sleeps["n"] >= max_sleeps:
                    break
                if wait_evt is not None and wait_evt.is_set() \
                        and (extra_ready is None or extra_ready()):
                    break
                real_sleep(0.01)
            d.stop_flag.set()
            th.join(10)
        finally:
            time.sleep = real_sleep
        return sleeps["n"]

    d = fresh_daemon(bnd)
    d.ws = StubWS()
    caps_done = threading.Event()

    def act1(action, params, timeout=None):
        if action == "get_login_info":
            return {"user_id": 1, "nickname": "n"}
        if action == "get_version_info":
            return {"app_name": "MockCat", "app_version": "9.9"}
        if action == "can_send_image":
            return {"yes": True}
        if action == "can_send_record":
            caps_done.set()
            return {"yes": True}
        return {}

    d._call_action = act1
    run_rounds(d, wait_evt=caps_done,
               extra_ready=lambda: bool(caps_of(d)))
    chk("D1 探活成功且能力表为空：触发一次补探并写入",
        caps_done.is_set() and bool(caps_of(d))
        and getattr(d, "_caps_probes", -1) == 1
        and (caps_of(d) or {}).get("image") is True,
        "caps=%r probes=%r" % (caps_of(d), getattr(d, "_caps_probes", -1)))
    d2 = fresh_daemon(bnd)
    d2.ws = StubWS()
    if hasattr(d2, "_caps_probes"):
        d2._caps_probes = 5
    calls2 = []

    def act2(action, params, timeout=None):
        calls2.append(action)
        return {"user_id": 1, "nickname": "n"}

    d2._call_action = act2
    run_rounds(d2)
    chk("D2 补探次数到 5：不再触发",
        ("can_send_image" not in calls2 and "get_version_info" not in calls2
         and getattr(d2, "_caps_probes", -1) == 5),
        "calls=%r" % (calls2,))
    d3 = fresh_daemon(bnd)
    d3.ws = StubWS()
    with d3.lock:
        d3.onebot_capabilities = {"record": True}
    calls3 = []

    def act3(action, params, timeout=None):
        calls3.append(action)
        return {"user_id": 1, "nickname": "n"}

    d3._call_action = act3
    run_rounds(d3)
    chk("D3 已有实测能力：不补探",
        "can_send_image" not in calls3 and "get_version_info" not in calls3,
        "calls=%r" % (calls3,))


# ---------------------------------------------------------------------------
# E 发送前判能力（3.6）
# ---------------------------------------------------------------------------
def t_e(bnd, chk):
    img = os.path.join(D.DATA_DIR, "cache", "images", "ws_smoke.png")
    os.makedirs(os.path.dirname(img), exist_ok=True)
    with open(img, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\nfake")
    voice = os.path.join(D.DATA_DIR, "cache", "tts", "ws_smoke.mp3")
    os.makedirs(os.path.dirname(voice), exist_ok=True)
    with open(voice, "wb") as f:
        f.write(b"ID3fake")

    d = fresh_daemon(bnd)
    with d.lock:
        d.onebot_capabilities = {"image": False}
    try:
        d.send_image("group", "555001", img)
        raised = False
    except RuntimeError as e:
        raised = ("当前协议端不支持发送图片" in str(e))
    chk("E1 image=False：send_image 立刻拒绝", raised and len(d.send_queue) == 0,
        "queue=%d" % len(d.send_queue))

    d1r = fresh_daemon(bnd)
    with d1r.lock:
        d1r.onebot_capabilities = {"record": False}
    try:
        d1r.send_record("group", "555001", voice, text="这段话足够长去重无所谓")
        raised_r = False
    except RuntimeError as e:
        raised_r = ("当前协议端不支持发送语音" in str(e))
    chk("E2 record=False：send_record 立刻拒绝", raised_r and len(d1r.send_queue) == 0,
        "queue=%d" % len(d1r.send_queue))

    d2 = fresh_daemon(bnd)
    d2.ws = StubWS()
    sent = threading.Event()

    def act_ok(action, params, timeout=None):
        sent.set()
        return {"message_id": "m1"}

    d2._call_action = act_ok
    ret = d2.send_image("group", "555001", img)
    drained = sent.wait(10)
    chk("E3 能力未知：照旧入队并真实外发",
        ret.get("queued") == 1 and drained and len(d2.send_queue) == 0,
        "ret=%r drained=%s" % (ret, drained))

    if not hasattr(bnd["D"].Daemon, "_send_one") :
        chk("E4 _send_one image=False 拒绝", False)
        chk("E5 _send_one record=False 拒绝", False)
        return
    d4 = fresh_daemon(bnd)
    with d4.lock:
        d4.onebot_capabilities = {"image": False}
    n_calls = []

    def act4(action, params, timeout=None):
        n_calls.append(action)
        return {"message_id": "m2"}

    d4._call_action = act4
    try:
        d4._send_one({"chat_type": "group", "chat_id": "555001", "kind": "image",
                      "file": img, "text": ""})
        raised4 = False
    except RuntimeError as e:
        raised4 = ("当前协议端不支持发送图片" in str(e))
    chk("E4 _send_one image=False：出队时拒绝且不外发",
        raised4 and not n_calls, "calls=%r" % (n_calls,))

    d5 = fresh_daemon(bnd)
    with d5.lock:
        d5.onebot_capabilities = {"record": False}
    calls5 = []

    def act5(action, params, timeout=None):
        calls5.append(action)
        return {"message_id": "m3"}

    d5._call_action = act5
    try:
        d5._send_one({"chat_type": "group", "chat_id": "555001", "kind": "record",
                      "file": voice, "text": ""})
        raised5 = False
    except RuntimeError as e:
        raised5 = ("当前协议端不支持发送语音" in str(e))
    chk("E5 _send_one record=False：出队时拒绝且不外发",
        raised5 and not calls5, "calls=%r" % (calls5,))

    d6 = fresh_daemon(bnd)
    d6.ws = StubWS()
    calls6 = []

    def act6(action, params, timeout=None):
        calls6.append(action)
        return {"message_id": "m4"}

    d6._call_action = act6
    d6._send_one({"chat_type": "group", "chat_id": "555001", "kind": "image",
                  "file": img, "text": ""})
    d6._send_one({"chat_type": "group", "chat_id": "555001", "kind": "record",
                  "file": voice, "text": ""})
    chk("E6/E7 能力未知：_send_one 照旧外发（image、record 各一次）",
        calls6.count("send_group_msg") == 2, "calls=%r" % (calls6,))


# ---------------------------------------------------------------------------
# F status() 字段（3.7）
# ---------------------------------------------------------------------------
OLD_STATUS_FIELDS = ["running", "pid", "uptime", "ws_url", "ws_connected",
                     "ws_last_ok", "ws_alive", "login", "inbox_pending", "stats",
                     "wl_state", "wl_error", "wl_groups", "wl_allow_all", "data_dir"]


def t_f(bnd, chk):
    d = fresh_daemon(bnd)
    s = d.status()
    keys = set(s.keys())
    chk("F1 status 有 ws_error 与 onebot_capabilities",
        "ws_error" in keys and "onebot_capabilities" in keys,
        "keys=%r" % sorted(keys))
    chk("F2 字段集合＝原有 15 个一个不少＋新增 2 个",
        keys == set(OLD_STATUS_FIELDS) | {"ws_error", "onebot_capabilities"},
        "多=%r 少=%r" % (sorted(keys - set(OLD_STATUS_FIELDS) - {"ws_error", "onebot_capabilities"}),
                        sorted(set(OLD_STATUS_FIELDS) - keys)))
    with d.lock:
        d.ws_error = "refused"
        d.onebot_capabilities = {"image": False, "record": True}
    s2 = d.status()
    chk("F3 字段值反映内部状态（onebot_capabilities 是拷贝）",
        s2.get("ws_error") == "refused"
        and s2.get("onebot_capabilities") == {"image": False, "record": True}
        and s2.get("onebot_capabilities") is not d.onebot_capabilities)


# ---------------------------------------------------------------------------
# G qq_tts.send_voice（四）
# ---------------------------------------------------------------------------
class FakeSender(object):
    def __init__(self, status_ret=None, send_ret=None, status_raises=False,
                 with_status=True):
        self._status_ret = status_ret
        self._send_ret = send_ret
        self._status_raises = status_raises
        self.send_calls = 0
        if with_status:
            def status():
                if self._status_raises:
                    raise RuntimeError("status 打桩异常")
                return self._status_ret
            self.status = status

    def send_record(self, chat_type, chat_id, path, text=None):
        self.send_calls += 1
        return self._send_ret


def t_g(bnd, chk):
    Tm = bnd["TTS"]
    fake_mp3 = os.path.join(_TMP, "ws_smoke_out.mp3")
    syn_n = {"n": 0}

    def fake_syn(text, cfg):
        syn_n["n"] += 1
        return fake_mp3

    with patched(Tm, synthesize=fake_syn):
        s1 = FakeSender(status_ret={"ok": True, "onebot_capabilities": {"record": False}},
                        send_ret={"ok": True, "queued": 1})
        r1 = Tm.send_voice(s1, "group", "555001", ["第一段话"])
        chk("G1 实测不支持语音：不合成不发送、返回 False",
            r1 is False and syn_n["n"] == 0 and s1.send_calls == 0,
            "ret=%r syn=%d send=%d" % (r1, syn_n["n"], s1.send_calls))
        syn_n["n"] = 0
        s2 = FakeSender(status_ret={}, send_ret={"ok": False, "error": "被拒"})
        r2 = Tm.send_voice(s2, "group", "555001", ["第一段话"])
        chk("G2 send_record 返回 ok:false：不算发成功（返回 False）",
            r2 is False and syn_n["n"] == 1 and s2.send_calls == 1,
            "ret=%r syn=%d send=%d" % (r2, syn_n["n"], s2.send_calls))
        s3 = FakeSender(status_ret={}, send_ret={"ok": True, "queued": 1})
        r3 = Tm.send_voice(s3, "group", "555001", ["第一段话"])
        chk("G3 send_record 返回 ok:true：算发成功（返回 True）",
            r3 is True and s3.send_calls == 1, "ret=%r" % (r3,))
        s4 = FakeSender(with_status=False, send_ret={"ok": True, "queued": 1})
        r4 = Tm.send_voice(s4, "group", "555001", ["第一段话"])
        chk("G4 sender 没有 status 方法：照旧合成发送、不报错",
            r4 is True and syn_n["n"] >= 1 and s4.send_calls == 1,
            "ret=%r" % (r4,))
        s5 = FakeSender(status_raises=True, send_ret={"ok": True, "queued": 1})
        r5 = Tm.send_voice(s5, "group", "555001", ["第一段话"])
        chk("G5 status 抛异常：当作未知、照旧合成发送",
            r5 is True and s5.send_calls == 1, "ret=%r" % (r5,))


# ---------------------------------------------------------------------------
# H 看门狗 detail 文案（5.2）
# ---------------------------------------------------------------------------
def wd_detail(bnd, r_stub):
    """把 _wd_check_once 全部外部依赖打桩，只留 /status 返回内容这一变量。"""
    Um = bnd["U"]
    caught = {"recover": None}

    def no_recover(cfg):
        caught["recover"] = "调用了"
        return "不应发生"

    with patched(Um, proxy_get=lambda *a, **k: r_stub), \
            patched(Um, _wd_model_health=lambda cfg: None), \
            patched(Um, _wd_recover=no_recover), \
            patched(Um, _wd_notify_owner=lambda *a, **k: None), \
            patched(Um.S, port_open=lambda port: True), \
            patched(Um.C, load_app_config=lambda: {"watchdog_enabled": True,
                                                   "watchdog_mode": "alert"}):
        Um._wd_state["strikes"] = 0
        healthy, detail = Um._wd_check_once()
    return healthy, detail, caught["recover"]


def t_h(bnd, chk):
    h1, d1, rec1 = wd_detail(bnd, {"ok": True, "ws_connected": False, "ws_error": "refused"})
    chk("H1 ws_error=refused：detail 带短语「协议端没有在运行」",
        d1 == "WS 未连接（协议端没有在运行；daemon 会自动重连）" and h1 is False
        and rec1 is None, "detail=%r recover=%r" % (d1, rec1))
    h2, d2, _ = wd_detail(bnd, {"ok": True, "ws_connected": False})
    chk("H2 无 ws_error：detail 与旧字符串逐字节相同",
        d2 == "WS 未连接（daemon 会自动重连）", "detail=%r" % (d2,))
    h3, d3, _ = wd_detail(bnd, {"ok": True, "ws_connected": False, "ws_error": "connection"})
    chk("H3 ws_error=connection：detail 与旧字符串逐字节相同",
        d3 == "WS 未连接（daemon 会自动重连）", "detail=%r" % (d3,))
    h4, d4, _ = wd_detail(bnd, {"ok": True, "ws_connected": False, "ws_error": "authentication"})
    chk("H4 ws_error=authentication：detail 带短语「令牌不一致」",
        d4 == "WS 未连接（令牌不一致；daemon 会自动重连）", "detail=%r" % (d4,))


# ---------------------------------------------------------------------------
# I 状态页横幅 + 框架管理页实测行（node 沙箱）
# ---------------------------------------------------------------------------
HARNESS_JS = r"""
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const RealDate = Date;
let NOWMS = 1700000000000;
const DateShim = function(...a){ return new RealDate(...a); };
DateShim.now = () => NOWMS;
DateShim.prototype = RealDate.prototype;
const view = { html: '', set innerHTML(v){ this.html = String(v); }, get innerHTML(){ return this.html; } };
let FIX = {};
const sandbox = {
  TAB: 'status',
  Date: DateShim,
  window: {},
  document: { getElementById: function(){ return null; },
    querySelector: function(){ return null; }, querySelectorAll: function(){ return []; } },
  $: function(sel){ return (sel === '#view') ? view : {textContent: '', style: {}}; },
  api: function(p){ return Promise.resolve(JSON.parse(JSON.stringify(FIX[p] || {}))); },
  pwApi: function(p){ return Promise.resolve(JSON.parse(JSON.stringify(FIX[p] || {}))); },
  bootCardHtml: function(){ return '<div class="card" id="bootcard">BOOT</div>'; },
  manageBootTimer: function(){},
  ncFill: function(){},
  queuePaint: function(){},
  setInterval: function(){ return 0; },
  clearInterval: function(){},
};
const names = Object.keys(sandbox);
const mod = new Function(...names, input.helpers + '\n' + input.be_var + '\n'
  + input.vstatus + '\n' + input.vbackend +
  '\nreturn {vStatus: vStatus, vBackend: vBackend};')(...Object.values(sandbox));
function bannerOf(html){
  const i = html.indexOf('连接已经断了');
  if (i < 0) return '';
  const start = html.lastIndexOf('<div class="card"', i);
  const end = html.indexOf('</div>', i);
  if (start < 0 || end < 0) return 'EXTRACT_ERR';
  return html.slice(start, end + 6);
}
const baseStatus = { ok: true, ws_connected: true,
  login: {nickname: 'n', user_id: '1'}, stats: {} };
function baseFix(){ return {
  '/api/daemon-status': baseStatus, '/api/agent-status': {ok: true, ready: true},
  '/api/power/status': {}, '/api/app-config': {bot_qq: '', sched_pause_enabled: false},
  '/api/watchdog': {enabled: false}, '/api/app-info': {},
  '/api/qq-compat': {level: 'ok'}, '/api/keys': {keys: [{id: 'k'}]},
  '/api/backends': {ok: true, current: 'napcat',
    backends: {
      napcat: {title: 'NapCat', status: '运行中', mechanism: '反向 WebSocket',
        capabilities: {notice: true, emoji_like: true, image_fetch: true, group_admin: true},
        pros: ['功能最全'], cons: ['上游停更']},
      llonebot: {title: 'LLOneBot', status: '未安装', mechanism: '反向 WebSocket',
        capabilities: {}, pros: ['活跃维护'], cons: ['识图暂不支持']},
    }},
}; }
async function bannerFor(dsPatch){
  FIX = baseFix();
  FIX['/api/daemon-status'] = Object.assign({}, baseStatus, {ws_connected: false}, dsPatch || {});
  sandbox.window._wsDownSince = 0;
  NOWMS = 1700000000000;
  await mod.vStatus();          // 第一遍：记下掉线起点
  NOWMS += 120000;              // 掉线满 2 分钟，横幅出现
  await mod.vStatus();
  return bannerOf(view.html);
}
async function backendFor(ds){
  FIX = baseFix();
  FIX['/api/daemon-status'] = ds;
  await mod.vBackend();
  return view.html;
}
const out = {status: {}, backend: {}};
(async () => {
  for (const k of ['refused','connection','authentication','handshake','timeout','tls','config']){
    out.status[k] = await bannerFor({ws_error: k});
  }
  out.status.none = await bannerFor({});
  const caps = {version: {app_name: 'Mock<b>Cat', app_version: '1.2.3'},
    image: true, record: false};
  out.backend.caps = await backendFor({ok: true, ws_connected: true, onebot_capabilities: caps});
  out.backend.caps_false = await backendFor({ok: true, ws_connected: true,
    onebot_capabilities: {image: false, record: false}});
  out.backend.off = await backendFor({});
  out.backend.disc = await backendFor({ok: true, ws_connected: false,
    onebot_capabilities: {image: true}});
  out.backend.nocaps = await backendFor({ok: true, ws_connected: true, onebot_capabilities: {}});
  out.backend.caps_unknown = await backendFor({ok: true, ws_connected: true,
    onebot_capabilities: {version: {app_name: 'MockCat'}}});
  process.stdout.write(JSON.stringify(out));
})().catch(e => { process.stdout.write(JSON.stringify({fatal: String(e && e.stack || e)})); });
"""

# 旧版（WP-22 之前）横幅在同样输入（掉线满 2 分钟、BE_NAME=NapCat）下的完整 HTML。
# 「与现在逐字节相同」的静态对照常量：不带 --base 时 I2/I3 用它对照。
ORIG_BANNER = ('<div class="card" style="border:1px solid var(--err);display:flex;gap:10px;'
               'align-items:center;flex-wrap:wrap"><span class="badge b-bad">未连接</span>'
               '<span class="k">机器人和 NapCat 的连接已经断了 2 分钟，这期间的消息没有收到，'
               '也发不出去。账号掉线的话，到「NapCat 登录密钥」卡片重新扫码或快速登录</span></div>')

WS_ERR_TEXTS = {
    "authentication": ("协议端拒绝了连接（令牌不一致）",
                       "正在自动同步令牌后重试；一直不行就先点「停止大脑与管道（保留登录）」、再点「启动机器人」，启动时会重新对齐令牌"),
    "refused": ("协议端没有在运行（端口不通）",
                "点「启动机器人」，或到「框架管理」页看协议端的状态"),
    "handshake": ("握手没通过，这个地址可能不是 OneBot 的 WebSocket 服务",
                  "到「框架管理」页核对地址和端口"),
    "timeout": ("连接协议端超时", "检查地址、防火墙或网络"),
    "tls": ("加密连接的证书校验没通过", "检查证书，或改用不加密的本机地址"),
    "config": ("协议端的地址或令牌格式不对", "到「框架管理」页核对后重新保存"),
}


def page_blocks(ui_path):
    # 通用换行读取（\r\n→\n）：锚点按行首/行尾匹配，node 拿到的也是 LF。
    # WP-36：工作区那份是「外链标签」形态——经 _ui_page 取「单文件形态」再抠；
    # 基线目录下没有 assets/ui-page.js 时原样返回，照旧能比。
    src = _ui_page.ui_source(os.path.dirname(ui_path))
    m = re.search(r"<script>(.*)</script>", src, re.S)
    if not m:
        raise SystemExit("页面里找不到 <script> 块：%s" % ui_path)
    page = m.group(1)

    def line(pat):
        mm = re.search(pat, page, re.M)
        if not mm:
            raise SystemExit("页面脚本里找不到：%s" % pat)
        return mm.group(0)

    def block(a_pat, b_pat):
        a = re.search(a_pat, page, re.M)
        b = re.search(b_pat, page, re.M)
        if not a or not b or b.start() < a.start():
            raise SystemExit("区块定位失败：%s" % a_pat)
        return page[a.start():b.start()].rstrip() + "\n"

    helpers = "\n".join(line(p) for p in (
        r"^const TITLES=\{.*$", r"^function esc\(s\)\{.*$", r"^function head\(sub\)\{.*$",
        r"^let _ncTok='';$", r"^let _ncTokTimer=null;$", r"^let _queueTimer=null;$"))
    return {"helpers": helpers,
            "be_var": line(r"^var __BE=\{data:null\};$"),
            "vstatus": block(r"^async function vStatus\(\)\{", r"^let _queueTimer=null;$"),
            "vbackend": block(r"^async function vBackend\(\)\{", r"^function __beInit\(\)\{$")}


def run_node_harness(blocks):
    if not shutil.which("node"):
        return {"fatal": "node 不在 PATH"}
    jf = os.path.join(_TMP, "wsstatus_harness.js")
    with open(jf, "w", encoding="utf-8", newline="\n") as f:
        f.write(HARNESS_JS)
    inp = os.path.join(_TMP, "wsstatus_harness_in.json")
    with open(inp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(blocks, f, ensure_ascii=False)
    try:
        r = subprocess.run(["node", jf, inp], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120)
    except subprocess.TimeoutExpired:
        return {"fatal": "node 超时"}
    out = (r.stdout or "").strip()
    if not out:
        return {"fatal": "node 无输出: " + (r.stderr or "")[:300]}
    try:
        return json.loads(out.splitlines()[-1])
    except ValueError:
        return {"fatal": "node 输出不是 JSON: " + out[:300]}


def t_i(bnd, chk, base_dir=""):
    nr = run_node_harness(page_blocks(os.path.join(bnd["dir"], "qq_admin_ui.py")))
    if "fatal" in nr:
        chk("I0 页面脚本能跑起来（node 沙箱）", False, nr["fatal"])
        return
    st = nr["status"]
    be = nr["backend"]
    b_ref = st.get("refused", "")
    chk("I1 ws_error=refused：横幅给原因与处置、不再引导重新扫码",
        "协议端没有在运行（端口不通）" in b_ref
        and "点「启动机器人」，或到「框架管理」页看协议端的状态" in b_ref
        and "重新扫码" not in b_ref, repr(b_ref)[:200])
    chk("I2 无 ws_error：横幅与旧版逐字节相同（对照写死的旧常量）",
        st.get("none") == ORIG_BANNER, repr(st.get("none"))[:200])
    chk("I3 ws_error=connection：横幅与旧版逐字节相同（对照写死的旧常量）",
        st.get("connection") == ORIG_BANNER, repr(st.get("connection"))[:200])
    for k, (reason, fix) in WS_ERR_TEXTS.items():
        b = st.get(k, "")
        chk("I4-%s 横幅原因句与处置句" % k, reason in b and fix in b, repr(b)[:200])
    b_caps = be.get("caps", "")
    chk("I6 实测行：程序名/版本经 esc、发图/发语音按协议端自报显示",
        "实测：Mock&lt;b&gt;Cat 1.2.3" in b_caps and "发图✓" in b_caps
        and "发语音✗" in b_caps and "<b>Cat" not in b_caps, repr(b_caps)[:200])
    chk("I7 daemon 离线：框架卡片不渲染实测行",
        "实测：" not in be.get("off", ""), repr(be.get("off", ""))[:120])
    chk("I8a ws_connected=false：不渲染实测行", "实测：" not in be.get("disc", ""))
    chk("I8b onebot_capabilities 为空：不渲染实测行", "实测：" not in be.get("nocaps", ""))
    b_cf = be.get("caps_false", "")
    chk("I8c 协议端自报都不支持：发图✗ 发语音✗",
        "发图✗" in b_cf and "发语音✗" in b_cf, repr(b_cf)[:120])
    b_unk = be.get("caps_unknown", "")
    chk("I8d 协议端没报发图/发语音能力（只探到版本）：显示「—」，不报成支持",
        "实测：MockCat" in b_unk and "发图—" in b_unk and "发语音—" in b_unk
        and "发图✓" not in b_unk and "发语音✓" not in b_unk, repr(b_unk)[:160])
    b_auth = st.get("authentication", "")
    chk("I8e 令牌不一致的处置句只提真实存在的按钮（界面上没有手动同步令牌的操作）",
        "重新同步令牌" not in b_auth
        and "「停止大脑与管道（保留登录）」" in b_auth and "「启动机器人」" in b_auth,
        repr(b_auth)[:200])
    if base_dir:
        nr0 = run_node_harness(page_blocks(os.path.join(base_dir, "qq_admin_ui.py")))
        if "fatal" in nr0:
            chk("I5 基线页面能跑起来", False, nr0["fatal"])
            return
        st0 = nr0["status"]
        chk("I5a 无 ws_error：与基线页面渲染的横幅逐字节相同",
            st["none"] == st0.get("none") and st["none"] != "", repr(st0.get("none"))[:200])
        chk("I5b ws_error=connection：与基线页面渲染的横幅逐字节相同",
            st["connection"] == st0.get("connection"), repr(st0.get("connection"))[:200])
        chk("I7c daemon 离线时框架管理页与基线逐字节相同",
            be["off"] == nr0["backend"]["off"],
            "len=%d vs %d" % (len(be["off"]), len(nr0["backend"]["off"])))


# ---------------------------------------------------------------------------
# J 入口拒绝经控制端口到大脑侧（3.6 的「立刻以 ok:false 回绝」）
# ---------------------------------------------------------------------------
_AGENT = None


def _agent_module():
    """大脑侧模块（只装载一次；本单不改它，各份 bundle 共用同一份）。装载前把用户
    目录指到隔离目录：它导入时会连带装载插件宿主。"""
    global _AGENT
    if _AGENT is None:
        home = os.path.join(_TMP, "home")
        os.makedirs(home, exist_ok=True)
        os.environ["USERPROFILE"] = home
        os.environ["HOME"] = home
        import qq_bot_agent  # noqa: E402
        qq_bot_agent.out = _collect_out  # 大脑的日志同样只收不发
        _AGENT = qq_bot_agent
    return _AGENT


def _release_agent_log():
    """大脑模块的 usage 日志句柄不关，Windows 下隔离目录删不掉。"""
    lg = logging.getLogger("usage")
    for h in list(lg.handlers):
        try:
            h.close()
        except Exception:
            pass
        lg.removeHandler(h)


def _ctl_post(port, token, path, body):
    """直接向控制端口发一次 POST，返回 (状态码, JSON 体)。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("POST", path, body=json.dumps(body).encode("utf-8"),
                     headers={"Content-Type": "application/json",
                              "X-QQBot-Token": token})
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            data = {"_raw": raw[:200]}
        return resp.status, data
    finally:
        conn.close()


def t_j(bnd, chk):
    Dm = bnd["D"]
    img = os.path.join(Dm.DATA_DIR, "cache", "images", "ws_smoke.png")
    os.makedirs(os.path.dirname(img), exist_ok=True)
    with open(img, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\nfake")
    voice = os.path.join(Dm.DATA_DIR, "cache", "tts", "ws_smoke.mp3")
    os.makedirs(os.path.dirname(voice), exist_ok=True)
    with open(voice, "wb") as f:
        f.write(b"ID3fake")
    d = fresh_daemon(bnd)
    d.ctl_token = "ws-smoke-ctl-token"
    with d.lock:
        d.onebot_capabilities = {"image": False, "record": False}
    # 协议端出口打桩：旧代码（没有入口判断）会把任务出队并「发成功」，
    # 新代码根本走不到这里
    sent = []

    def act(action, params, timeout=None):
        sent.append(action)
        return {"message_id": "m9"}

    d._call_action = act
    srv = Dm.CtlServer(("127.0.0.1", 0), Dm.CtlHandler)
    srv.daemon = d
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.05}, daemon=True).start()
    port = srv.server_address[1]
    msg = {"chat_type": "group", "chat_id": "555001"}
    try:
        code_i, body_i = _ctl_post(port, d.ctl_token, "/send-image", dict(
            msg, file=img, caption="", wait=False, allow_any=False))
        time.sleep(0.2)
        chk("J1 /send-image 入口拒绝：回 400、ok 为假、说明带原因、没有入队外发",
            code_i == 400 and isinstance(body_i, dict) and body_i.get("ok") is False
            and "不支持发送图片" in str(body_i.get("error", "")) and not sent,
            "code=%r body=%.120r sent=%r" % (code_i, body_i, sent))
        code_r, body_r = _ctl_post(port, d.ctl_token, "/send-record", dict(
            msg, file=voice, text="这段话足够长去重无所谓"))
        time.sleep(0.2)
        chk("J2 /send-record 入口拒绝：回 400、ok 为假、说明带原因、没有入队外发",
            code_r == 400 and isinstance(body_r, dict) and body_r.get("ok") is False
            and "不支持发送语音" in str(body_r.get("error", "")) and not sent,
            "code=%r body=%.120r sent=%r" % (code_r, body_r, sent))

        # 大脑侧：daemon 的 raise 到不了这里——路由把它包成 ok:false 的应答
        try:
            A = _agent_module()
        except Exception as e:
            for name in ("J3 大脑侧发图：拿到的是 ok 为假的应答，不是异常",
                         "J4 画图流程：发图被拒时告知用户「图画好了但发不出去」",
                         "J5 表情包：发图被拒时不抛异常（后面的记忆入库不会被跳过）"):
                chk(name, False, "大脑模块装载失败：%s" % repr(e)[:160])
            return
        client = A.DaemonClient(port, d.ctl_token)
        try:
            r = client.send_image(msg["chat_type"], msg["chat_id"], img, wait=True)
            err = ""
        except Exception as e:
            r, err = None, repr(e)
        chk("J3 大脑侧发图：拿到的是 ok 为假的应答，不是异常",
            not err and isinstance(r, dict) and r.get("ok") is False
            and "不支持发送图片" in str(r.get("error", "")),
            ("err=%r r=%.120r" % (err, r))[:200])
        texts = []
        client.send = lambda ct, cid, xs, **kw: texts.extend(xs) or {"ok": True}
        with patched(A, generate_image=lambda prompt: img):
            A._draw_execute(client, msg, "一只猫")
            deadline = time.time() + 15
            while time.time() < deadline and not any(
                    "图画好了但发不出去" in t for t in texts):
                time.sleep(0.05)
        chk("J4 画图流程：发图被拒时告知用户「图画好了但发不出去」",
            any(("图画好了但发不出去" in t and "不支持发送图片" in t) for t in texts),
            repr(texts)[:200])
        used = []
        with patched(A, sticker_lookup=lambda sid, active_persona="": (img, "池", sid),
                     _sticker_uses_hit=lambda pairs: used.extend(pairs)):
            try:
                pairs = A._send_stickers(client, msg, [7, 8], "", [])
                err5 = ""
            except Exception as e:
                pairs, err5 = [], repr(e)
        chk("J5 表情包：发图被拒时不抛异常（后面的记忆入库不会被跳过）",
            not err5 and len(pairs) == 2 and len(used) == 2, err5[:200])
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 变异（六、M1-M12）：在被测目录的临时副本上改坏一处，验证断言能抓住
# ---------------------------------------------------------------------------
MUTATIONS = {
    "M1": {
        "files": [("qq_daemon.py", "re",
                   r"def ws_error_kind\(exc\):.*?(?=\n\n# ------)",
                   'def ws_error_kind(exc):\n    return "connection"')],
        # H1/I1 不在此列：它们桩的是 /status 的 ws_error 取值，不经 ws_error_kind
        "expect": ["A6", "B1", "B3"],
    },
    "M2": {
        "files": [("qq_daemon.py", "sub",
                   "                # 断开即视为能力未知：连不上就谈不上支不支持发图/发语音\n"
                   "                self.onebot_capabilities = {}",
                   "                # 断开即视为能力未知：连不上就谈不上支不支持发图/发语音\n"
                   "                pass  # MUT M2：断开不清能力表")],
        "expect": ["B1"],
    },
    "M3": {
        "files": [("qq_daemon.py", "sub",
                   '                    # 兜住能力探到之前就已入队的任务：出队时再判一次\n'
                   '                    raise RuntimeError("当前协议端不支持发送图片")',
                   "                    pass  # MUT M3"),
                  ("qq_daemon.py", "sub",
                   "            with self.lock:\n"
                   "                if self.onebot_capabilities.get(\"record\") is False:\n"
                   "                    raise RuntimeError(\"当前协议端不支持发送语音\")",
                   "            with self.lock:\n"
                   "                pass  # MUT M3")],
        "expect": ["E4", "E5"],
    },
    "M4": {
        "files": [("qq_tts.py", "sub",
                   '            if isinstance(res, dict) and res.get("ok"):',
                   "            if res:  # MUT M4")],
        "expect": ["G2"],
    },
    "M5": {
        "files": [("qq_admin_ui.py", "sub",
                   '            if _we_cn:\n'
                   '                detail = "WS 未连接（%s；daemon 会自动重连）" % _we_cn',
                   "            if False:  # MUT M5\n"
                   '                detail = "WS 未连接（%s；daemon 会自动重连）" % _we_cn')],
        "expect": ["H1", "H4"],
    },
    "M6": {
        "files": [("qq_daemon.py", "sub",
                   "            if self.stop_flag.is_set() or not self.ws.connected \\\n"
                   "                    or self.ws.sock is not connection:\n"
                   "                return  # 这条连接已作废：继续探测没有意义",
                   "            if False:\n"
                   "                pass  # MUT M6"),
                  ("qq_daemon.py", "sub",
                   "            if self.ws.sock is connection and self.ws.connected:\n"
                   "                self.onebot_capabilities = data",
                   "            self.onebot_capabilities = data  # MUT M6")],
        "expect": ["C4", "C5"],
    },
    "M7": {
        # tls 的判断挪回 config 之后：证书校验失败被归成「地址或令牌格式不对」
        "files": [("qq_daemon.py", "sub",
                   "    if isinstance(exc, ssl.SSLError):\n"
                   "        return \"tls\"\n"
                   "    if isinstance(exc, ValueError):\n"
                   "        return \"config\"\n",
                   "    if isinstance(exc, ValueError):\n"
                   "        return \"config\"\n"
                   "    if isinstance(exc, ssl.SSLError):\n"
                   "        return \"tls\"\n")],
        "expect": ["A12"],
    },
    "M8": {
        # 去掉「连上以后的两种读超时算 timeout」：退回 connection，界面不解释原因
        "files": [("qq_daemon.py", "sub",
                   "    if s in (\"OneBot WebSocket 心跳超时\", \"WS 在分帧中途超时\"):\n"
                   "        # 连上以后对端不再应答、或一帧收到一半停住：WSClient 把这两种读超时包成\n"
                   "        # 带固定文案的 ConnectionError，界面按「超时」解释\n"
                   "        return \"timeout\"\n",
                   "    pass  # MUT M8\n")],
        "expect": ["A14", "A15"],
    },
    "M9": {
        # 去掉 send_image 入口的能力判断：应答变回 ok:true。出队时的兜底判断还在，
        # 所以大脑侧（J3、J4）照样拿得到 ok 为假的应答——那两条由 M10 守
        "files": [("qq_daemon.py", "sub",
                   "            if self.onebot_capabilities.get(\"image\") is False:\n"
                   "                # 能力已实测为不支持：入队前就回绝，不让调用方等一个注定失败的发送\n"
                   "                raise RuntimeError(\"当前协议端不支持发送图片\")",
                   "            pass  # MUT M9")],
        "expect": ["E1", "J1"],
    },
    "M10": {
        # 入口与出队两处判断都去掉：图片被「发成功」，画图流程不再告知用户
        "files": [("qq_daemon.py", "sub",
                   "            if self.onebot_capabilities.get(\"image\") is False:\n"
                   "                # 能力已实测为不支持：入队前就回绝，不让调用方等一个注定失败的发送\n"
                   "                raise RuntimeError(\"当前协议端不支持发送图片\")",
                   "            pass  # MUT M10"),
                  ("qq_daemon.py", "sub",
                   "                    # 兜住能力探到之前就已入队的任务：出队时再判一次\n"
                   "                    raise RuntimeError(\"当前协议端不支持发送图片\")",
                   "                    pass  # MUT M10")],
        "expect": ["E1", "E4", "J1", "J3", "J4"],
    },
    "M11": {
        # 连上时不清旧的故障类别（独立审查的变异 R1：B2 恒真的写法下它逃逸过）
        "files": [("qq_daemon.py", "sub",
                   "            with self.lock:\n"
                   "                self.ws_error = None\n"
                   "                self._caps_probes = 0  # 新连接重新计补探次数\n",
                   "            with self.lock:\n"
                   "                self._caps_probes = 0  # 新连接重新计补探次数\n")],
        "expect": ["B2"],
    },
    "M12": {
        # 连上时不清补探计数：每条连接最多 5 次会变成整个进程一共 5 次
        "files": [("qq_daemon.py", "sub",
                   "                self.ws_error = None\n"
                   "                self._caps_probes = 0  # 新连接重新计补探次数\n",
                   "                self.ws_error = None\n")],
        "expect": ["B2b"],
    },
}


def run_suite(bnd, tag="", base_dir=""):
    """对一份 bundle 跑 A-I 全部断言，返回 [(name, cond, extra)]。"""
    results = []

    def chk(name, cond, extra=""):
        results.append((tag, name, cond, extra))

    t_a(bnd, chk)
    t_b(bnd, chk)
    t_c(bnd, chk)
    t_d(bnd, chk)
    t_e(bnd, chk)
    t_f(bnd, chk)
    t_g(bnd, chk)
    t_h(bnd, chk)
    t_i(bnd, chk, base_dir=base_dir)
    t_j(bnd, chk)
    return results


def main():
    global passed
    main_bnd = {"D": D, "TTS": TTS, "U": U, "dir": SCRIPTS}

    if args.mutate:
        mut = MUTATIONS[args.mutate]
        dst = os.path.join(_TMP, "mut_%s" % args.mutate)
        shutil.copytree(SCRIPTS, dst)
        for fname, kind, a, b in mut["files"]:
            p = os.path.join(dst, fname)
            # 通用换行读写：锚点片段按 \n 匹配；变异副本是临时产物，统一 LF
            if fname == "qq_admin_ui.py":
                # WP-36：先把副本那份转成单文件形态再改（页面脚本里的锚点
                # 与后续 page_blocks 的抽取都还认得）
                s = _ui_page.ui_source(dst)
            else:
                s = io.open(p, "r", encoding="utf-8").read()
            if kind == "sub":
                if a not in s:
                    print("FAIL 变异%s 应用失败：找不到目标片段（%s）" % (args.mutate, fname))
                    return 2
                s = s.replace(a, b, 1)
            else:
                s2 = re.sub(a, b, s, count=1, flags=re.S)
                if s2 == s:
                    print("FAIL 变异%s 应用失败：正则没命中（%s）" % (args.mutate, fname))
                    return 2
                s = s2
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(s)
        mb = load_bundle(dst, "mut%s" % args.mutate)
        results = run_suite(mb, tag="[M%s]" % args.mutate)
        red = [name for (_t, name, cond, _e) in results if not cond]
        caught = [x for x in mut["expect"] if any(name.startswith(x) for name in red)]
        missed = [x for x in mut["expect"] if x not in caught]
        print("REDLIST 变异%s：%.400s" % (args.mutate, "；".join(red)))
        print("PASS 变异%s 被捕获（%s）；红条数=%d"
              % (args.mutate, ",".join(caught) or "无", len(red))
              if not missed else
              "FAIL 变异%s 逃逸：%s（红条数=%d：%.100s）"
              % (args.mutate, ",".join(missed), len(red), ",".join(red)))
        return 0 if not missed else 1

    results = run_suite(main_bnd, tag="", base_dir=args.base)
    for _tag, name, cond, extra in results:
        print(("PASS " if cond else "FAIL ") + name
              + ((" | " + str(extra))[:200] if (extra and not cond) else ""))
        if cond:
            passed += 1
        else:
            fails.append(name)

    if args.base:
        bb = load_bundle(args.base, "wsbase")
        bresults = run_suite(bb, tag="[base]")
        red = [(name, extra) for (_t, name, cond, extra) in bresults if not cond]
        for name, extra in red:
            print("FAIL[base] %s%s" % (name, (" | " + str(extra))[:160] if extra else ""))
        green = len(bresults) - len(red)
        print("SUMMARY 基线(旧代码)：红 %d 条 / 共 %d 条；新代码：PASS %d / FAIL %d"
              % (len(red), len(bresults), passed, len(fails)))
    else:
        print("SUMMARY PASS %d / FAIL %d" % (passed, len(fails)))
    return 0 if not fails else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        _release_agent_log()
        shutil.rmtree(_TMP, ignore_errors=True)
    sys.exit(code)
