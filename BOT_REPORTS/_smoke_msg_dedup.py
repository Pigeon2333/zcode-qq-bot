# -*- coding: utf-8 -*-
"""冒烟：WP-23 收件去重（真实 WS 路径上按消息号去重；直接调用与注入接口保持原样）。

场景：同一条消息事件经真实 WS 连接到达两次（协议端重投、同一条事件被推两遍）时，
机器人只处理一次；去重只挂在 WSClient.on_event 的新入口 _on_ws_event 上——
进程内直接调 _dispatch_ws_event / _handle_message_event / _ingest_message 的
冒烟、评测工具与 /test/inject 默认旁路一概不去重。

用例（派单 A-K）：
  A 同一事件经 _on_ws_event 两次 → 处理一次；msg_dropped 恰一行、reason=duplicate、
    行内不含会话号 / 消息号 / 内容 / 发送者；被挡下不计 stats
  B message_id 相同、time 不同 → 两次都处理（协议端重启撞号不加 time 会误杀新消息）
  C message_id 与 time 相同、会话不同（不同群 / 不同私聊用户 / 不同 self_id 的账号）→ 两次都处理
  D message_id 缺失 / 空串 → 两次都处理
  E message_id 不同 → 两次都处理
  F notice / message_sent / 带 echo 的回包 / meta_event / request 各两次 → 都分发两次
  G 注入接口：起真的 CtlServer——默认旁路同一事件两次都处理；"dedupe": true 时
    第二次被挡
  H 窗口常量改小后过期事件再进来被处理；上限改小后表不超上限、最老条目被挤掉后
    最早事件再进来被处理
  I 直接调 _dispatch_ws_event / _handle_message_event 各两次 → 都处理两次（旧路径不变）
  J 重连（_on_ws_status("connected")）后窗口内同一条事件仍被挡（表常驻）
  K 异常边界：去重自己出错 → 宁可放过（不外抛、事件照旧分发、只记一条带异常类名的
    dedup_error）；分发自身抛出的异常 → 照旧往外抛给接收循环（标签不变，见 L2）
  L 真实接收路径（run_forever ＋ 默认接线，逐帧投喂）：同一事件连来两帧只处理一帧；
    分发抛异常时接收循环照旧兜底（记 WS_RX_ERROR）并继续收下一帧；去重出错时照常分发

用法：
  python BOT_REPORTS/_smoke_msg_dedup.py [--scripts <被测 scripts 目录>]
                                         [--base <基线 scripts 目录>]
                                         [--mutate M1..M10]
  默认被测＝仓库 plugins/qq-bot/scripts。--base 给 git archive 导出的基线 scripts
  目录时整套断言对基线再跑一遍（新断言应当红，行首标 [base]）。--mutate 在被测
  目录的临时副本上用「全文唯一的精确文本替换」改坏一处实现，验证对应断言能抓住
  （详见 MUTATIONS）。

全部离线：不连任何服务端口；数据目录隔离（QQBOT_DATA_DIR 在 import 被测模块前
指到一次性目录，名字带 qqbot_dedup_iso_，跑完删）。样例全部是假号与虚构内容。
"""
import argparse
import http.client
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time

_TMP = tempfile.mkdtemp(prefix="qqbot_dedup_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP          # 必须在 import 被测模块前设置
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测 scripts 目录（仓库当前版或任意导出/变异副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（git archive 导出副本）；给了才跑基线红绿对照")
ap.add_argument("--mutate", default="", help="M1..M10：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

SCRIPTS = os.path.abspath(args.scripts)
sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_daemon as D  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）

LOGS = []


def _collect_out(line):
    LOGS.append(line)


D.out = _collect_out  # daemon 的 AGENT_LOG 收进列表，不混进 PASS/FAIL 输出

passed = 0
fails = []


def fresh_daemon(bnd):
    """进程内新 Daemon（照 _smoke_daemonfix.py 的 fresh()）：不连 WS、不起控制口。"""
    return bnd["D"].Daemon(ws_url="", token="", cfg={}, ctl_port=0)


def _missing(chk, name, what):
    chk(name, False, "%s 不存在（旧代码没有这个接口）" % what)


def msg_ev(mid=1001, t=1700000000, group="555001", user=None, sender="小张",
           text="dupcheck-content", self_id="10000"):
    """构造一条群聊 message 事件（全部虚构号与虚构内容）。group=None 时是私聊。"""
    ev = {"post_type": "message", "self_id": self_id, "time": t,
          "message_id": mid, "sender": {"user_id": "777", "nickname": sender},
          "message": text, "raw_message": text}
    if group is not None:
        ev["message_type"] = "group"
        ev["group_id"] = group
    else:
        ev["message_type"] = "private"
        ev["user_id"] = user
    return ev


class CountingEvent(object):
    """可计数的假 Event：钉住 echo 回包被分发的次数。"""

    def __init__(self):
        self.n = 0
        self._e = threading.Event()

    def set(self):
        self.n += 1
        self._e.set()

    def wait(self, t=None):
        return self._e.wait(t)

    def is_set(self):
        return self._e.is_set()


def t_a(bnd, chk):
    """A 同一事件两次 → 处理一次；msg_dropped 恰一行且不带任何事件细节；不记 stats。"""
    d = fresh_daemon(bnd)
    on_ws = getattr(d, "_on_ws_event", None)
    if on_ws is None:
        _missing(chk, "A1 重复事件被挡：处理一次", "_on_ws_event")
        _missing(chk, "A2 msg_dropped 恰一行且 reason=duplicate", "_on_ws_event")
        _missing(chk, "A3 该行不含会话号/消息号/内容/发送者", "_on_ws_event")
        _missing(chk, "A4 被挡下不计入 stats", "_on_ws_event")
        return
    seen = []
    d._handle_message_event = lambda ev: seen.append(ev)
    ev = msg_ev()
    on_ws(ev)
    on_ws(ev)
    chk("A1 重复事件被挡：处理一次", len(seen) == 1, "seen=%d" % len(seen))
    del LOGS[:]
    d2 = fresh_daemon(bnd)
    seen2 = []
    d2._handle_message_event = lambda ev: seen2.append(ev)
    on_ws2 = d2._on_ws_event
    on_ws2(ev)
    on_ws2(ev)
    drops = [l for l in LOGS if '"msg": "msg_dropped"' in l]
    ok2 = len(drops) == 1 and '"reason": "duplicate"' in drops[0]
    chk("A2 msg_dropped 恰一行且 reason=duplicate", ok2,
        "%d 行：%s" % (len(drops), drops[:1]))
    if drops:
        line = drops[0]
        clean = ("555001" not in line and "1001" not in line
                 and "dupcheck" not in line and "777" not in line
                 and "小张" not in line)
        chk("A3 该行不含会话号/消息号/内容/发送者", clean, line[:160])
    else:
        chk("A3 该行不含会话号/消息号/内容/发送者", False, "没有 msg_dropped 行可查")
    # A4 被挡下不计 stats：直接调 _accept_message_id，第二次挡下前后 stats 不动
    acc = getattr(d, "_accept_message_id", None)
    if acc is None:
        _missing(chk, "A4 被挡下不计入 stats", "_accept_message_id")
        return
    ev4 = msg_ev(mid=1004, t=1700000004)
    acc(ev4)
    before = dict(d.stats)
    del LOGS[:]
    acc(ev4)
    chk("A4 被挡下不计入 stats", d.stats == before and acc(ev4) is False,
        "%r -> %r" % (before, d.stats))


def t_b(bnd, chk):
    """B message_id 相同、time 不同 → 两次都处理。"""
    d = fresh_daemon(bnd)
    on_ws = getattr(d, "_on_ws_event", None)
    if on_ws is None:
        _missing(chk, "B1 同消息号不同 time 两次都处理", "_on_ws_event")
        return
    seen = []
    d._handle_message_event = lambda ev: seen.append(ev)
    on_ws(msg_ev(mid=2001, t=1700000000))
    on_ws(msg_ev(mid=2001, t=1700000300))
    chk("B1 同消息号不同 time 两次都处理", len(seen) == 2, "seen=%d" % len(seen))


def t_c(bnd, chk):
    """C message_id 与 time 相同、会话不同 → 两次都处理。"""
    d = fresh_daemon(bnd)
    on_ws = getattr(d, "_on_ws_event", None)
    if on_ws is None:
        _missing(chk, "C1 同号同 time 不同群两次都处理", "_on_ws_event")
        _missing(chk, "C2 同号同 time 不同私聊用户两次都处理", "_on_ws_event")
        _missing(chk, "C3 同号同 time 不同 self_id（另一个账号）两次都处理", "_on_ws_event")
        return
    seen = []
    d._handle_message_event = lambda ev: seen.append(ev)
    on_ws(msg_ev(mid=3001, t=1700000000, group="555001"))
    on_ws(msg_ev(mid=3001, t=1700000000, group="555002"))
    chk("C1 同号同 time 不同群两次都处理", len(seen) == 2, "seen=%d" % len(seen))
    del seen[:]
    on_ws(msg_ev(mid=3002, t=1700000000, group=None, user="881"))
    on_ws(msg_ev(mid=3002, t=1700000000, group=None, user="882"))
    chk("C2 同号同 time 不同私聊用户两次都处理", len(seen) == 2, "seen=%d" % len(seen))
    # 键里的 self_id 也要有人守（独立审查的变异 X4 逃逸过）：换了账号、消息号与
    # 时间恰好相同的两条事件不能被当成同一条
    del seen[:]
    on_ws(msg_ev(mid=3003, t=1700000000, self_id="10000"))
    on_ws(msg_ev(mid=3003, t=1700000000, self_id="20000"))
    chk("C3 同号同 time 不同 self_id（另一个账号）两次都处理",
        len(seen) == 2, "seen=%d" % len(seen))


def t_d(bnd, chk):
    """D message_id 缺失 / 空串 → 两次都处理（直接接受）。"""
    d = fresh_daemon(bnd)
    on_ws = getattr(d, "_on_ws_event", None)
    if on_ws is None:
        _missing(chk, "D1 message_id 缺失两次都处理", "_on_ws_event")
        _missing(chk, "D2 message_id 空串两次都处理", "_on_ws_event")
        return
    seen = []
    d._handle_message_event = lambda ev: seen.append(ev)
    ev = msg_ev()
    del ev["message_id"]
    on_ws(ev)
    on_ws(ev)
    chk("D1 message_id 缺失两次都处理", len(seen) == 2, "seen=%d" % len(seen))
    del seen[:]
    ev2 = msg_ev(mid="")
    on_ws(ev2)
    on_ws(ev2)
    chk("D2 message_id 空串两次都处理", len(seen) == 2, "seen=%d" % len(seen))


def t_e(bnd, chk):
    """E message_id 不同 → 两次都处理。"""
    d = fresh_daemon(bnd)
    on_ws = getattr(d, "_on_ws_event", None)
    if on_ws is None:
        _missing(chk, "E1 不同消息号两次都处理", "_on_ws_event")
        return
    seen = []
    d._handle_message_event = lambda ev: seen.append(ev)
    on_ws(msg_ev(mid=4001, t=1700000000))
    on_ws(msg_ev(mid=4002, t=1700000000))
    chk("E1 不同消息号两次都处理", len(seen) == 2, "seen=%d" % len(seen))


def t_f(bnd, chk):
    """F notice / message_sent / echo 回包 / meta_event / request 各两次 → 都分发两次。"""
    d = fresh_daemon(bnd)
    on_ws = getattr(d, "_on_ws_event", None)
    if on_ws is None:
        for name in ("F1 notice 两次都分发", "F2 message_sent 两次都分发",
                     "F3 echo 回包两次都分发", "F4 meta_event 两次都分发",
                     "F5 request 两次都分发"):
            _missing(chk, name, "_on_ws_event")
        return
    # 构造的每个非 message 事件都带上 message_id 与 time：去重只认 post_type
    # == "message"，就算这些类型罕见地带了消息号也不能被误挡（M4 抓这条）
    base = {"self_id": "10000", "time": 1700000000, "message_id": 800001}
    notices = []
    d._handle_notice_event = lambda ev: notices.append(ev)
    on_ws(dict(base, post_type="notice", notice_type="group_increase",
               group_id="555003"))
    on_ws(dict(base, post_type="notice", notice_type="group_increase",
               group_id="555003"))
    chk("F1 notice 两次都分发", len(notices) == 2, "seen=%d" % len(notices))
    sent = []
    d._record_outgoing_echo = lambda ev: sent.append(ev)
    on_ws(dict(base, post_type="message_sent", message_id=800002,
               user_id="881"))
    on_ws(dict(base, post_type="message_sent", message_id=800002,
               user_id="881"))
    chk("F2 message_sent 两次都分发", len(sent) == 2, "seen=%d" % len(sent))
    got = CountingEvent()
    d.pending_echoes["ec1"] = (got, {"resp": None})
    on_ws(dict(base, post_type="message", echo="ec1", retcode=0))
    on_ws(dict(base, post_type="message", echo="ec1", retcode=0))
    chk("F3 echo 回包两次都分发", got.n == 2, "set=%d" % got.n)
    dispatched = []
    d._dispatch_ws_event = lambda ev: dispatched.append(ev)
    on_ws(dict(base, post_type="meta_event", meta_event_type="heartbeat"))
    on_ws(dict(base, post_type="meta_event", meta_event_type="heartbeat"))
    chk("F4 meta_event 两次都分发", len(dispatched) == 2,
        "seen=%d" % len(dispatched))
    del dispatched[:]
    on_ws(dict(base, post_type="request", request_type="friend"))
    on_ws(dict(base, post_type="request", request_type="friend"))
    chk("F5 request 两次都分发", len(dispatched) == 2,
        "seen=%d" % len(dispatched))


def _ctl_post(port, token, path, body):
    """向控制端口发一次 POST，返回 (状态码, JSON 体)。"""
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


def t_g(bnd, chk):
    """G 注入接口：默认旁路不去重；"dedupe": true 时第二次被挡（真 CtlServer）。"""
    Dm = bnd["D"]
    d = fresh_daemon(bnd)
    d.ctl_token = "dedup-smoke-ctl-token"
    seen = []
    d._handle_message_event = lambda ev: seen.append(ev)
    srv = Dm.CtlServer(("127.0.0.1", 0), Dm.CtlHandler)
    srv.daemon = d
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.05}, daemon=True).start()
    port = srv.server_address[1]
    ev = msg_ev(mid=777001, t=1700000000, group="555900")
    try:
        code1, body1 = _ctl_post(port, d.ctl_token, "/test/inject", {"event": ev})
        code2, body2 = _ctl_post(port, d.ctl_token, "/test/inject", {"event": ev})
        chk("G1 注入默认旁路：同一事件两次都处理",
            code1 == 200 and code2 == 200 and len(seen) == 2,
            "codes=%r seen=%d" % ((code1, code2), len(seen)))
        # dedupe:true 换一个全新实例（旁路块已把该消息号处理过两次，同一个
        # 实例再测 dedupe 会混入旁路的键）
        d2 = fresh_daemon(bnd)
        d2.ctl_token = d.ctl_token
        seen2 = []
        d2._handle_message_event = lambda ev: seen2.append(ev)
        srv.daemon = d2
        del LOGS[:]
        code3, _ = _ctl_post(port, d.ctl_token, "/test/inject",
                             {"event": ev, "dedupe": True})
        code4, _ = _ctl_post(port, d.ctl_token, "/test/inject",
                             {"event": ev, "dedupe": True})
        time.sleep(0.1)
        drops = [l for l in LOGS if '"msg": "msg_dropped"' in l]
        chk("G2 注入 dedupe:true：第二次被挡且记 msg_dropped",
            code3 == 200 and code4 == 200 and len(seen2) == 1
            and len(drops) == 1 and '"reason": "duplicate"' in drops[0],
            "codes=%r seen=%d drops=%d" % ((code3, code4), len(seen2), len(drops)))
    finally:
        srv.shutdown()
        srv.server_close()


def t_h(bnd, chk):
    """H 窗口改小后过期事件再进来被处理；上限改小后表不超上限、最老的被挤掉。"""
    Dm = bnd["D"]
    d = fresh_daemon(bnd)
    on_ws = getattr(d, "_on_ws_event", None)
    orig_win = getattr(Dm, "_MSG_DEDUP_WINDOW", None)
    orig_max = getattr(Dm, "_MSG_DEDUP_MAX", None)
    if on_ws is None or orig_win is None or orig_max is None:
        _missing(chk, "H1 窗口改小后过期事件再次进来被处理",
                 "_on_ws_event/_MSG_DEDUP_WINDOW")
        _missing(chk, "H2 上限改小后表不超过上限", "_MSG_DEDUP_MAX")
        _missing(chk, "H3 超限挤掉最老后最早事件再次进来被处理", "_MSG_DEDUP_MAX")
        return
    seen = []
    d._handle_message_event = lambda ev: seen.append(ev)
    # 窗口 0.5 秒 / 等待 1 秒：两边都留足余量，极慢的机器上前后两次调用也不会
    # 被窗口隔开（独立审查的可留 C3）
    Dm._MSG_DEDUP_WINDOW = 0.5
    try:
        ev = msg_ev(mid=5001, t=1700000000)
        on_ws(ev)
        on_ws(ev)
        first_round = len(seen)        # 窗口内：第二次被挡 → 1
        time.sleep(1.0)
        on_ws(ev)
        chk("H1 窗口改小后过期事件再次进来被处理",
            first_round == 1 and len(seen) == 2,
            "窗口内 seen=%d 过期后 seen=%d" % (first_round, len(seen)))
    finally:
        Dm._MSG_DEDUP_WINDOW = orig_win
    # 上限：改小到 3，喂 4 条不同消息号 → 表最多 3 条；再喂最早的 → 被处理
    Dm._MSG_DEDUP_MAX = 3
    try:
        d2 = fresh_daemon(bnd)
        seen2 = []
        d2._handle_message_event = lambda ev: seen2.append(ev)
        on_ws2 = d2._on_ws_event
        evs = [msg_ev(mid=6001 + i, t=1700000000 + i) for i in range(4)]
        for e in evs:
            on_ws2(e)
        size_after = len(d2._ws_dedup)
        chk("H2 上限改小后表不超过上限", size_after == 3, "size=%d" % size_after)
        on_ws2(evs[0])
        chk("H3 超限挤掉最老后最早事件再次进来被处理", len(seen2) == 5,
            "seen=%d（4 条首喂 + 最早那条再进来）" % len(seen2))
    finally:
        Dm._MSG_DEDUP_MAX = orig_max


def t_i(bnd, chk):
    """I 直接调旧入口 → 行为不变（不去重、处理两次）。"""
    d = fresh_daemon(bnd)
    seen = []
    d._handle_message_event = lambda ev: seen.append(ev)
    ev = msg_ev(mid=9001, t=1700000000)
    d._dispatch_ws_event(ev)
    d._dispatch_ws_event(ev)
    chk("I1 直接调 _dispatch_ws_event 两次 → 处理两次", len(seen) == 2,
        "seen=%d" % len(seen))
    d2 = fresh_daemon(bnd)
    seen2 = []
    d2._handle_message_event = lambda ev: seen2.append(ev)
    d2._handle_message_event(ev)
    d2._handle_message_event(ev)
    chk("I2 直接调 _handle_message_event 两次 → 处理两次", len(seen2) == 2,
        "seen=%d" % len(seen2))


def t_j(bnd, chk):
    """J 重连（connected）后窗口内同一条事件仍被挡（表常驻、重连不清）。"""
    d = fresh_daemon(bnd)
    on_ws = getattr(d, "_on_ws_event", None)
    if on_ws is None:
        _missing(chk, "J1 重连后窗口内同一条事件仍被挡", "_on_ws_event")
        return
    # connected 分支会起探活线程：换成桩，不真探（离线）
    d._query_login = lambda: None
    d._query_capabilities = lambda *a, **k: None
    del LOGS[:]   # 前面用例记下的 msg_dropped 不算数
    seen = []
    d._handle_message_event = lambda ev: seen.append(ev)
    ev = msg_ev(mid=9501, t=1700000000)
    on_ws(ev)
    d._on_ws_status("connected", "smoke-reconnect")
    time.sleep(0.2)   # 等两个桩线程结束
    on_ws(ev)
    drops = [l for l in LOGS if '"msg": "msg_dropped"' in l]
    chk("J1 重连后窗口内同一条事件仍被挡", len(seen) == 1 and len(drops) == 1,
        "seen=%d drops=%d" % (len(seen), len(drops)))


def t_k(bnd, chk):
    """K 异常边界：去重自己出错 → 宁可放过；分发自身的异常 → 照旧交给接收循环。"""
    del LOGS[:]   # 前面用例的日志不算数
    d = fresh_daemon(bnd)
    on_ws = getattr(d, "_on_ws_event", None)
    if on_ws is None:
        _missing(chk, "K1 分发桩抛异常：照旧往外抛给接收循环", "_on_ws_event")
        _missing(chk, "K2 去重桩抛异常：不外抛且事件照旧分发", "_on_ws_event")
        _missing(chk, "K3 dedup_error 恰一行、只带异常类名", "_on_ws_event")
        return

    def boom(ev):
        raise RuntimeError("dedup-smoke-boom")

    d._dispatch_ws_event = boom
    raised = ""
    try:
        on_ws(msg_ev(mid=9601, t=1700000000))
    except Exception as e:  # 设计如此：分发的异常不在这一层吃掉，原样交给接收循环
        raised = repr(e)
    chk("K1 分发桩抛异常：照旧往外抛给接收循环（run_forever 兜底，见 L2）",
        "dedup-smoke-boom" in raised, "raised=%r" % raised)
    del LOGS[:]   # 只数 K2 / K3 自己的
    d2 = fresh_daemon(bnd)

    def acc_boom(ev):
        raise RuntimeError("dedup-smoke-boom-acc")

    d2._accept_message_id = acc_boom
    seen2 = []
    d2._dispatch_ws_event = lambda ev: seen2.append(ev)
    ev2 = msg_ev(mid=9602, t=1700000000)
    ok2, err2 = True, ""
    try:
        d2._on_ws_event(ev2)
    except Exception as e:
        ok2, err2 = False, repr(e)
    chk("K2 去重桩抛异常：不外抛且事件照旧分发（宁可放过）",
        ok2 and seen2 == [ev2], "raised=%s seen=%d" % (err2, len(seen2)))
    errs = [l for l in LOGS if '"msg": "dedup_error"' in l]
    chk("K3 dedup_error 恰一行、只带异常类名",
        len(errs) == 1 and "RuntimeError" in errs[0]
        and "dedup-smoke-boom-acc" not in errs[0] and "9602" not in errs[0]
        and "555001" not in errs[0], errs[:1])


def drive(ws, frames):
    """同步驱动 run_forever（做法照 _smoke_daemonfix.py 的 drive）：走默认接线
    （on_event=self._on_ws_event），逐帧投喂，投完模拟连接关闭。"""
    ws.connect = lambda: None
    step = {"i": 0}

    def fake_recv():
        i = step["i"]
        step["i"] += 1
        if i < len(frames):
            return frames[i]
        ws._stop.set()
        raise ConnectionError("closed")

    ws.recv_message = fake_recv
    ws.run_forever()


def t_l(bnd, chk):
    """L 真实接收路径：run_forever ＋ 默认接线，逐帧投喂。"""
    if getattr(fresh_daemon(bnd), "_on_ws_event", None) is None:
        _missing(chk, "L1 真实接收路径：同一事件连来两帧只处理一帧", "_on_ws_event")
        _missing(chk, "L2 分发抛异常：接收循环照旧兜底并继续收下一帧", "_on_ws_event")
        _missing(chk, "L3 去重自己出错：真实接收路径上照常分发", "_on_ws_event")
        return

    def prep():
        # connected 回调会起探活线程：换成桩，不真探（离线）
        dd = fresh_daemon(bnd)
        dd._query_login = lambda: None
        dd._query_capabilities = lambda *a, **k: None
        return dd

    a = msg_ev(mid=9701, t=1700000000)
    b = msg_ev(mid=9702, t=1700000000)
    d = prep()
    seen = []
    d._handle_message_event = lambda ev: seen.append(ev["message_id"])
    del LOGS[:]
    drive(d.ws, [json.dumps(a), json.dumps(a), json.dumps(b)])
    drops = [l for l in LOGS if '"msg": "msg_dropped"' in l]
    chk("L1 真实接收路径：同一事件连来两帧只处理一帧，下一帧照常处理",
        seen == [9701, 9702] and len(drops) == 1,
        "seen=%r drops=%d" % (seen, len(drops)))

    d2 = prep()
    seen2 = []
    orig2 = d2._dispatch_ws_event

    def dispatch2(ev):
        if ev.get("message_id") == 9811:
            raise RuntimeError("dedup-smoke-dispatch-boom")
        return orig2(ev)

    d2._dispatch_ws_event = dispatch2
    d2._handle_message_event = lambda ev: seen2.append(ev["message_id"])
    del LOGS[:]
    x = msg_ev(mid=9811, t=1700000000)
    drive(d2.ws, [json.dumps(x), json.dumps(b)])
    rx = [l for l in LOGS if '"msg": "WS_RX_ERROR"' in l]
    ee = [l for l in LOGS if '"msg": "event_error"' in l]
    chk("L2 分发抛异常：接收循环照旧兜底（记 WS_RX_ERROR）并继续收下一帧",
        seen2 == [9702] and len(rx) == 1 and not ee,
        "seen=%r WS_RX_ERROR=%d event_error=%d" % (seen2, len(rx), len(ee)))

    d3 = prep()
    acc3 = d3._accept_message_id

    def acc_boom3(ev):
        if ev.get("message_id") == 9911:
            raise TypeError("unhashable type: 'list'")
        return acc3(ev)

    d3._accept_message_id = acc_boom3
    seen3 = []
    d3._handle_message_event = lambda ev: seen3.append(ev["message_id"])
    del LOGS[:]
    y = msg_ev(mid=9911, t=1700000000)
    drive(d3.ws, [json.dumps(y), json.dumps(y), json.dumps(b)])
    de = [l for l in LOGS if '"msg": "dedup_error"' in l]
    chk("L3 去重自己出错：真实接收路径上照常分发、循环不退",
        seen3 == [9911, 9911, 9702] and len(de) == 2
        and not [l for l in LOGS if '"msg": "WS_RX_ERROR"' in l],
        "seen=%r dedup_error=%d" % (seen3, len(de)))


def run_suite(bnd, tag=""):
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
    t_i(bnd, chk)
    t_j(bnd, chk)
    t_k(bnd, chk)
    t_l(bnd, chk)
    return results


# ---------------------------------------------------------------------------
# 变异（M1-M9）：在被测目录的临时副本上用「全文唯一的精确文本替换」改坏一处，
# 验证对应断言能抓住。锚点按 \n 匹配（副本读入时统一转 \n，写回统一 LF）。
# ---------------------------------------------------------------------------
MUTATIONS = {
    "M1": {
        # 去重恒通过：_on_ws_event 不再调 _accept_message_id（既不挡、也不记 msg_dropped）
        "files": [("qq_daemon.py", "sub",
                   "            accept = self._accept_message_id(ev)",
                   "            accept = True  # MUT M1")],
        "expect": ["A1", "A2", "A3", "G2", "J1", "L1"],
        # A4 不在此列：它直接调 _accept_message_id，不经 _on_ws_event
    },
    "M2": {
        # 键里去掉 time：协议端重启后短消息号从头再发时，新消息会被当成重复丢掉
        "files": [("qq_daemon.py", "sub",
                   '               str(message_id), ev.get("time"))',
                   '               str(message_id))  # MUT M2')],
        "expect": ["B1"],
    },
    "M3": {
        # 键里去掉会话：不同群 / 不同私聊用户撞同一消息号会被误杀
        "files": [("qq_daemon.py", "sub",
                   "        key = (str(ev.get(\"self_id\") or \"\"), str(ev.get(\"message_type\") or \"\"),\n"
                   "               str(ev.get(\"group_id\") or ev.get(\"user_id\") or \"\"),\n"
                   "               str(message_id), ev.get(\"time\"))",
                   "        key = (str(ev.get(\"self_id\") or \"\"), str(ev.get(\"message_type\") or \"\"),\n"
                   "               \"\",  # MUT M3\n"
                   "               str(message_id), ev.get(\"time\"))")],
        "expect": ["C1", "C2"],
    },
    "M4": {
        # notice 也去重：post_type / echo 过滤被拆掉——F 组的非 message 事件都
        # 带了 message_id，第二次会全部被挡
        "files": [("qq_daemon.py", "sub",
                   "        if not isinstance(ev, dict) or ev.get(\"post_type\") != \"message\" \\\n"
                   "                or ev.get(\"echo\"):\n"
                   "            return True",
                   "        if not isinstance(ev, dict):  # MUT M4\n"
                   "            return True")],
        "expect": ["F1", "F2", "F3", "F4", "F5"],
    },
    "M5": {
        # 注入默认也去重：/test/inject 不再旁路
        "files": [("qq_daemon.py", "sub",
                   "                if body.get(\"dedupe\"):\n"
                   "                    d._on_ws_event(body[\"event\"])\n"
                   "                else:\n"
                   "                    d._dispatch_ws_event(body[\"event\"])",
                   "                d._on_ws_event(body[\"event\"])  # MUT M5")],
        "expect": ["G1"],
    },
    "M6": {
        # msg_dropped 那行带上事件原文：日志泄露会话号 / 消息号 / 内容
        "files": [("qq_daemon.py", "sub",
                   '            out("AGENT_LOG {\\"msg\\": \\"msg_dropped\\", \\"reason\\": \\"duplicate\\"}")',
                   '            out("AGENT_LOG {\\"msg\\": \\"msg_dropped\\", \\"reason\\": \\"duplicate\\", "\n'
                   '                "\\"event\\": %s}" % json.dumps(ev, ensure_ascii=False))  # MUT M6')],
        "expect": ["A3"],
    },
    "M7": {
        # 去重自己出错时把事件丢掉（不再宁可放过）
        "files": [("qq_daemon.py", "sub",
                   "                % json.dumps(type(e).__name__))\n"
                   "            accept = True",
                   "                % json.dumps(type(e).__name__))\n"
                   "            accept = False  # MUT M7")],
        "expect": ["K2", "L3"],
    },
    "M8": {
        # 把分发也包进这一层的异常兜底：分发的异常不再到接收循环，日志标签变了
        "files": [("qq_daemon.py", "sub",
                   "        if accept:\n"
                   "            self._dispatch_ws_event(ev)",
                   "        if accept:\n"
                   "            try:\n"
                   "                self._dispatch_ws_event(ev)\n"
                   "            except Exception:\n"
                   "                out(\"AGENT_LOG {\\\"msg\\\": \\\"event_error\\\"}\")  # MUT M8")],
        "expect": ["K1", "L2"],
    },
    "M9": {
        # 接线没换：真实 WS 路径仍然直通 _dispatch_ws_event，去重形同虚设
        "files": [("qq_daemon.py", "sub",
                   "            on_event=self._on_ws_event,",
                   "            on_event=self._dispatch_ws_event,  # MUT M9")],
        "expect": ["L1"],
    },
    "M10": {
        # 键里去掉 self_id：换账号后恰好同号同时间的两条事件会被当成同一条
        "files": [("qq_daemon.py", "sub",
                   "        key = (str(ev.get(\"self_id\") or \"\"), str(ev.get(\"message_type\") or \"\"),\n",
                   "        key = (\"\",  # MUT M10\n"
                   "               str(ev.get(\"message_type\") or \"\"),\n")],
        "expect": ["C3"],
    },
}


def load_bundle(src_dir, tag):
    """把另一份 scripts 以独立模块名装进来（qq_common 等共享 sys.modules 里
    已加载的那份——本单不改那些文件，两边内容一致）。"""
    path = os.path.join(os.path.abspath(src_dir), "qq_daemon.py")
    if not os.path.isfile(path):
        raise SystemExit("%s 目录里找不到 qq_daemon.py" % src_dir)
    spec = importlib.util.spec_from_file_location("qq_daemon_%s" % tag, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["qq_daemon_%s" % tag] = mod
    spec.loader.exec_module(mod)
    mod.out = _collect_out  # 基线/变异副本的日志同样只收不发
    return {"D": mod, "dir": os.path.abspath(src_dir)}


def apply_mutations(mkey):
    """把被测 scripts 复制到临时目录并对副本应用变异，返回副本目录。"""
    mut = MUTATIONS[mkey]
    dst = os.path.join(_TMP, "mut_%s" % mkey)
    shutil.copytree(SCRIPTS, dst)
    for fname, kind, a, b in mut["files"]:
        p = os.path.join(dst, fname)
        # 通用换行读写：锚点按 \n 匹配；副本是临时产物，统一 LF
        s = io.open(p, "r", encoding="utf-8").read()
        if s.count(a) != 1:
            print("FAIL 变异%s 应用失败：锚点在 %s 里出现 %d 次（要求全文唯一）"
                  % (mkey, fname, s.count(a)))
            return None
        s = s.replace(a, b, 1)
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(s)
    return dst


def main():
    global passed
    main_bnd = {"D": D, "dir": SCRIPTS}

    if args.mutate:
        if args.mutate not in MUTATIONS:
            print("FAIL 未知变异名：%s（可选 M1..M10）" % args.mutate)
            return 2
        dst = apply_mutations(args.mutate)
        if dst is None:
            return 2
        mb = load_bundle(dst, "mut%s" % args.mutate)
        results = run_suite(mb, tag="[M%s]" % args.mutate)
        red = [name for (_t, name, cond, _e) in results if not cond]
        mut = MUTATIONS[args.mutate]
        caught = [x for x in mut["expect"]
                  if any(name.startswith(x) for name in red)]
        missed = [x for x in mut["expect"] if x not in caught]
        print("REDLIST 变异%s：%.400s" % (args.mutate, "；".join(red)))
        if missed:
            print("FAIL 变异%s 逃逸：%s（红条数=%d：%.100s）"
                  % (args.mutate, ",".join(missed), len(red), ",".join(red)))
            return 1
        print("PASS 变异%s 被捕获（%s）；红条数=%d"
              % (args.mutate, ",".join(caught) or "无", len(red)))
        return 0

    results = run_suite(main_bnd, tag="")
    for _tag, name, cond, extra in results:
        print(("PASS " if cond else "FAIL ") + name
              + ((" | " + str(extra))[:200] if (extra and not cond) else ""))
        if cond:
            passed += 1
        else:
            fails.append(name)

    if args.base:
        bb = load_bundle(args.base, "dedupbase")
        bresults = run_suite(bb, tag="[base]")
        red = [(name, extra) for (_t, name, cond, extra) in bresults if not cond]
        for name, extra in red:
            print("FAIL[base] %s%s" % (name, (" | " + str(extra))[:160] if extra else ""))
        green = len(bresults) - len(red)
        print("SUMMARY 基线(旧代码)：红 %d 条 / 共 %d 条；新代码：PASS %d / FAIL %d"
              % (len(red), len(bresults), passed, len(fails)))
        return 0 if (not fails and red) else 1
    print("SUMMARY PASS %d / FAIL %d" % (passed, len(fails)))
    return 0 if not fails else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
        print("# 临时目录已清理: exists=%s" % os.path.exists(_TMP))
    sys.exit(code)
