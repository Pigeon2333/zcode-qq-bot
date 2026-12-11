# -*- coding: utf-8 -*-
"""冒烟：并行派发两处缺陷的修复（2026-12-11 隔离压测查出）。

背景：agent_workers>1 的多会话压测里有两个场景的不变量不成立——
  D 确认接口坏 5 秒：确认没送到（抛异常，或回包不是 ok）时代码不查结果、当成送到了；
    丢了确认的编号靠 _DONE_RECENT 先跳过，TTL 一过被重派、重复回复，期间这些编号
    还占满拉取窗口、新消息停摆。逐个处理路径（默认）没有保险，下一轮就重复。
  E 并发数 3→1 热切换：调度器里还有在途任务时就走了同步路径，同步路径没有
    「在处理集合」的保护，把还在处理／排队的消息又处理一遍，同一会话次序错乱。

修法：确认没送到就记进 _ACK_RETRY，收件循环每轮先补发（带最大编号＝水位），
送到了才解除，补送期间这些编号不重派；超过 _ACK_RETRY_TTL 送不出去才放弃
（照旧按没确认重处理）。并发数改回 1 而调度器没排空时，这一轮不派新消息、
也不走同步路径，等它排空。

接线：真 DaemonClient（真截流逻辑）→ 真 HTTP → 本脚本起的假 daemon 控制口
（收件箱按 id > acked_max 返回、确认是水位；可按计划让确认失败）。process 换成
桩：记编号、可选卡住、然后走真 DaemonClient.ack（与线上的 process 内部确认同一条路）。
驱动＝照 _inbox_loop 的顺序：补发 → 拉收件箱 → 派发。

用例组：
  L1 接线：收件循环里「先补发、再拉收件箱」那一行在（源码级断言）
  P 并行＋确认接口故障：每条只处理一次、水位追平、补发成功有日志
  S 逐个处理＋确认接口故障：每条只处理一次、水位追平
  X 确认一直失败期间发生热切换（组合）：整段编号都欠着时不重派，恢复后一次补送到位
  G 一直送不出去：超过 TTL 放弃、照旧重处理（有界），故障过去后不再重复
  H 并发数 3→1 热切换：在途与排队的消息不重复处理、同会话保序、排空后照常逐个处理

隔离：QQBOT_DATA_DIR 指到一次性临时目录；假 daemon 的端口启动前现取；零联网、
零模型调用。跑完停假 daemon、关调度器、删临时目录。
用法：python BOT_REPORTS/_smoke_parallel_ack_retry.py
      QQBOT_SMOKE_SCRIPTS 可指到另一份源码（对改动前的快照跑 RED）。
"""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = (os.environ.get("QQBOT_SMOKE_SCRIPTS")
               or os.path.join(_REPO, "plugins", "qq-bot", "scripts"))
if not os.path.isdir(SCRIPTS_DIR):
    print("FAIL 环境 被测脚本目录不存在：%r" % SCRIPTS_DIR)
    sys.exit(2)
sys.path.insert(0, os.path.join(_REPO, "plugins", "qq-bot", "scripts"))
sys.path.insert(0, SCRIPTS_DIR)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_ackretry_iso_")
os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402
import qq_common as C  # noqa: E402

print("INFO 被测脚本目录 %s" % os.path.abspath(SCRIPTS_DIR))
fails = []


def chk(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)
        if detail != "":
            print("     实际：%r" % (detail,))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


_t0 = time.time()
time.sleep(0.2)
DRIFT = max(1.0, (time.time() - _t0) / 0.2)      # 机器负载基线（照 _smoke_scheduler）


def WT(sec):
    return max(sec, DRIFT * sec * 8.0)


def wait_until(fn, timeout):
    end = time.time() + WT(timeout)
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.02)
    return fn()


# ---------------- 假 daemon 控制口（真 HTTP） ----------------
class FakeD(object):
    def __init__(self):
        self.lock = threading.Lock()
        self.inbox = []
        self.acked_max = 0
        self.ack_reqs = 0
        self.ack_failed = 0          # 被故障计划拒掉的确认请求数
        self.ack_log = []            # 每次确认请求带的编号
        self.fail_plan = lambda req_no, ids: False   # 返回 True＝这次确认失败

    def load(self, msgs):
        with self.lock:
            self.inbox = [dict(m) for m in msgs]
            self.inbox.sort(key=lambda m: m["id"])

    def add(self, msg):
        with self.lock:
            self.inbox.append(dict(msg))
            self.inbox.sort(key=lambda m: m["id"])

    def pending_ids(self):
        with self.lock:
            return [m["id"] for m in self.inbox if m["id"] > self.acked_max]


FD = FakeD()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n > 0 else b""      # 回包前读完请求体

    def _reply(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._body()
        u = urllib.parse.urlparse(self.path)
        if u.path == "/inbox":
            with FD.lock:
                items = [dict(m) for m in FD.inbox if m["id"] > FD.acked_max]
            self._reply(200, {"ok": True, "items": items[:20]})
        else:
            self._reply(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        raw = self._body()
        u = urllib.parse.urlparse(self.path)
        if u.path != "/ack":
            return self._reply(404, {"ok": False, "error": "not found"})
        try:
            ids = (json.loads(raw.decode("utf-8")) if raw else {}).get("ids") or []
        except ValueError:
            ids = []
        with FD.lock:
            FD.ack_reqs += 1
            FD.ack_log.append(list(ids))
            if FD.fail_plan(FD.ack_reqs, list(ids)):
                FD.ack_failed += 1
                reply = {"ok": False, "error": "模拟的确认接口故障"}
            else:
                valid = [int(i) for i in ids if str(i).isdigit()]
                m = max(valid, default=None)
                if m is not None and m > FD.acked_max:
                    FD.acked_max = m
                while FD.inbox and FD.inbox[0]["id"] <= FD.acked_max:
                    FD.inbox.pop(0)
                reply = {"ok": True, "acked_max": FD.acked_max}
        self._reply(200, reply)


_srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
PORT = _srv.server_address[1]
threading.Thread(target=_srv.serve_forever, daemon=True).start()
DAEMON = A.DaemonClient(PORT, "")     # 真确认客户端：真 HTTP、真截流逻辑

# ---------------- 桩与驱动 ----------------
LOGS = []
_orig_out = A.out
A.out = lambda line: LOGS.append(str(line))
_orig_process = A.process
RECL = []                 # 进入处理的编号（按进入先后）
RECL_LOCK = threading.Lock()
GATES = {}                # 编号 → Event：进了处理先卡在这里
GATE_WAIT = 3.0
DELAY = {}                # 编号 → 处理耗时（秒）


def fake_process(daemon, msg):
    mid = int(msg["id"])
    with RECL_LOCK:
        RECL.append(mid)
    g = GATES.get(mid)
    if g is not None:
        g.wait(GATE_WAIT)
    d = DELAY.get(mid, 0.03)
    if d:
        time.sleep(d)
    daemon.ack([mid])     # 与线上 process 内部的确认同一条路


_pad = [0]


def set_workers(n):
    """把并发数写进隔离数据目录的 app_config.json（垫一个每次都变的字段，
    免得两次写落在同一个时间戳刻度里被当成没变）。"""
    _pad[0] += 1
    C.APP_CONFIG_PATH.write_text(json.dumps({"agent_workers": n, "_pad": _pad[0]}),
                                 encoding="utf-8")


def reset(workers):
    s = A._SCHED.pop("s", None)
    if s is not None:
        try:
            s.close()
        except Exception:
            pass
    A._INFLIGHT.clear()
    A._DONE_RECENT.clear()
    A._DONE_SKIP_LOGGED.clear()
    A._ACK_BARRIER = None
    if hasattr(A, "_ACK_RETRY"):
        with A._ACK_RETRY_LOCK:
            A._ACK_RETRY.update(ids=set(), max=None, since=0.0, fails=0)
    A._DONE_RECENT_TTL = 0.5       # 压测里把它调小：几秒内就能看到「TTL 一过重派」
    with RECL_LOCK:
        del RECL[:]
    del TRACE[:]
    GATES.clear()
    DELAY.clear()
    del LOGS[:]
    with FD.lock:
        FD.acked_max = 0
        FD.ack_reqs = 0
        FD.ack_failed = 0
        FD.inbox = []
        del FD.ack_log[:]
        FD.fail_plan = lambda req_no, ids: False
    A.process = fake_process
    set_workers(workers)


def _sched_snap():
    s = A._SCHED.get("s")
    if s is None:
        return None
    try:
        return {k: (v.get("queued", 0), bool(v.get("running")))
                for k, v in s.snapshot().items()}
    except Exception:
        return "快照取不到"


TRACE = []          # 每一轮的决策轨迹（排查偶发次序用；断言失败时带进「实际」）
T0 = time.time()


def one_round():
    """照 _inbox_loop 的顺序走一轮：补发 → 拉收件箱 → 派发。"""
    flush = getattr(A, "_ack_retry_flush", None)
    if flush is not None:
        flush(DAEMON)
    items = DAEMON.inbox_triggered()
    with RECL_LOCK:
        before = len(RECL)
    A._dispatch_messages(DAEMON, items)
    with RECL_LOCK:
        entered = list(RECL[before:])
    TRACE.append((round(time.time() - T0, 2), [m["id"] for m in items][:8],
                  FD.acked_max, entered, _sched_snap()))


def drive(until, timeout, step=0.05):
    """一轮一轮走到 until() 成立或超时；返回 until 是否成立。"""
    end = time.time() + WT(timeout)
    while time.time() < end:
        one_round()
        if until():
            return True
        time.sleep(step)
    return bool(until())


def quiescent():
    s = A._SCHED.get("s")
    sched_idle = True
    if s is not None:
        try:
            sched_idle = all(v.get("queued", 0) == 0 and not v.get("running")
                             for v in s.snapshot().values())
        except Exception:
            sched_idle = False
    return (not FD.pending_ids()) and not A._INFLIGHT and sched_idle


def counts():
    c = {}
    with RECL_LOCK:
        for x in RECL:
            c[x] = c.get(x, 0) + 1
    return c


def msgs(ids, chat="g1"):
    return [{"id": i, "chat_type": "group", "chat_id": chat, "triggered": True,
             "sender_id": 90000 + i, "text": "t%d" % i} for i in ids]


def has_fix():
    return hasattr(A, "_ack_retry_flush") and hasattr(A, "_sched_idle")


# 接线钉住（独立审查做过变异：把收件循环里那一行补发删掉，冒烟照样全绿——
# 下面的用例都是按同一顺序手工驱动补发的，等价但不是同一处代码）
import inspect  # noqa: E402

try:
    _loop_src = inspect.getsource(A._inbox_loop)
except Exception:
    _loop_src = ""
_i_flush = _loop_src.find("_ack_retry_flush(daemon)")
_i_pull = _loop_src.find("daemon.inbox_triggered()")
chk("L1 收件循环里「先补发、再拉收件箱」的接线在（源码级断言）",
    0 <= _i_flush < _i_pull, (_i_flush, _i_pull))


# ================= P 并行＋确认接口故障 =================
reset(3)
FD.load(msgs(range(1, 13), "g1") + msgs(range(13, 25), "g2")
        + msgs(range(25, 31), "g3") + msgs(range(31, 37), "g4"))
for i in range(1, 37):
    DELAY[i] = 0.02 * (i % 4)
_fail_until = [0.0]


def plan_p(req_no, ids):
    # 头 3 秒内的确认请求一律失败（模拟确认接口坏了一小段）；之后恢复
    return time.time() < _fail_until[0]


_fail_until[0] = time.time() + 3.0
FD.fail_plan = plan_p
ok_p = drive(quiescent, 40)
FD.fail_plan = lambda req_no, ids: False
c = counts()
chk("P1 并行＋确认接口故障：36 条每条只处理一次",
    ok_p and len(c) == 36 and all(v == 1 for v in c.values()),
    (ok_p, len(c), sorted((k, v) for k, v in c.items() if v != 1)[:8]))
chk("P2 结束时水位追平、收件箱清空", FD.acked_max == 36 and FD.pending_ids() == [],
    (FD.acked_max, FD.pending_ids()[:6]))
chk("P3 确认失败被认了出来、之后补发成功（有 RETRY_OK 日志）",
    any(x.startswith("AGENT_ACK_RETRY_OK") for x in LOGS),
    [x[:60] for x in LOGS if "ACK_" in x][:8])
chk("P4 场景成立：确实有确认请求被接口拒过",
    FD.ack_failed >= 3, FD.ack_failed)

# ================= S 逐个处理＋确认接口故障 =================
# 让最后一条（110）的确认失败一次：前面的确认都是逐条直发、带不到它，没人替它把水位盖上
reset(1)
FD.load(msgs(range(101, 111), "g1"))
_seen_last = []


def plan_s(req_no, ids):
    if ids == [110] and not _seen_last:
        _seen_last.append(1)
        return True          # 110 这条的确认失败一次
    return False


FD.fail_plan = plan_s
ok_s = drive(quiescent, 30)
FD.fail_plan = lambda req_no, ids: False
c = counts()
chk("S1 逐个处理＋某条确认失败一次：每条只处理一次",
    ok_s and len(c) == 10 and all(v == 1 for v in c.values()),
    (ok_s, len(c), sorted((k, v) for k, v in c.items() if v != 1)[:8]))
chk("S2 结束时水位追平", FD.acked_max == 110 and FD.pending_ids() == [],
    (FD.acked_max, FD.pending_ids()[:6]))
chk("S3 场景成立：110 的确认被拒过一次", FD.ack_failed == 1, FD.ack_failed)
chk("S4 失败的那次确认后来补送成功（110 被确认了两次）",
    FD.ack_log.count([110]) >= 2, FD.ack_log)

# ================= X 确认一直失败期间发生热切换（组合场景） =================
# 独立审查的变异逃逸指出这一组缺失：切回逐个处理之后，「欠着确认的编号不重派」靠的是
# 屏障放行失败时把整段编号都记进补送名单——只记水位那一个编号是不够的。
# 1 卡住、其余先完成，放行时 1..8 连成一段，这一次放行失败 → 八个编号都该欠着。
if has_fix():
    reset(3)
    FD.load(msgs([1, 2, 3], "gX") + msgs([4, 5, 6], "gY") + msgs([7, 8], "gZ"))
    GATES[1] = threading.Event()
    _x_fail = [True]
    FD.fail_plan = lambda req_no, ids: _x_fail[0]       # 确认一直失败
    one_round()
    _scene = wait_until(lambda: set((2, 3, 4, 5, 6, 7, 8)).issubset(set(counts())), 10)
    GATES[1].set()
    _scene = _scene and wait_until(lambda: counts().get(1) == 1 and A._SCHED.get("s") is not None
                                   and all(v.get("queued", 0) == 0 and not v.get("running")
                                           for v in A._SCHED["s"].snapshot().values()), 10)
    time.sleep(0.2)
    owed_x = [i for i in range(1, 9) if A._ack_retry_owed(str(i))]
    chk("X1 场景成立：八条都处理完、整段放行失败、八个编号都欠着确认",
        _scene and owed_x == list(range(1, 9)), (dict(counts()), owed_x, FD.acked_max))
    set_workers(1)                      # 确认还欠着的时候把并发数改回 1
    for k in range(8):
        one_round()
        time.sleep(0.05)
        if k == 3:
            # 把并行时代留下的保险记录拨过有效期：逐个路径不查那张表，只靠补送名单
            with A._INFLIGHT_LOCK:
                for kk in list(A._DONE_RECENT):
                    A._DONE_RECENT[kk] = time.monotonic() - (A._DONE_RECENT_TTL + 5.0)
    c = counts()
    chk("X2 切回逐个处理后、确认还欠着：八条都没有被再处理（旧调度器已弃置）",
        len(c) == 8 and all(v == 1 for v in c.values()) and A._SCHED.get("s") is None,
        (dict(c), bool(A._SCHED.get("s"))))
    _x_fail[0] = False                  # 确认接口恢复
    ok_x = drive(quiescent, 20)
    c = counts()
    chk("X3 接口恢复后补送一次全部到位、仍然每条只处理一次",
        ok_x and FD.acked_max == 8 and all(v == 1 for v in c.values()),
        (ok_x, FD.acked_max, dict(c)))
else:
    for _n in ("X1 场景成立：八条都处理完、整段放行失败、八个编号都欠着确认",
               "X2 切回逐个处理后、确认还欠着：八条都没有被再处理（旧调度器已弃置）",
               "X3 接口恢复后补送一次全部到位、仍然每条只处理一次"):
        chk(_n, False, "没有补发机制（改动前的代码）")

# ================= G 一直送不出去：超过 TTL 放弃 =================
if has_fix():
    reset(1)
    FD.load(msgs(range(201, 204), "g1"))
    _ttl, A._ACK_RETRY_TTL = A._ACK_RETRY_TTL, 0.3
    _outage = 0.75                       # 故障时长（固定墙钟，不随机器负载放大）
    _outage_until = [time.time() + _outage]
    FD.fail_plan = lambda req_no, ids: time.time() < _outage_until[0]
    try:
        ok_g = drive(quiescent, 30)
    finally:
        A._ACK_RETRY_TTL = _ttl
    FD.fail_plan = lambda req_no, ids: False
    c = counts()
    chk("G1 故障过去后水位追平、收件箱清空", ok_g and FD.acked_max == 203,
        (ok_g, FD.acked_max))
    chk("G2 超过 TTL 的补送被放弃过（有 GIVEUP 日志）",
        any(x.startswith("AGENT_ACK_RETRY_GIVEUP") for x in LOGS),
        [x[:60] for x in LOGS if "ACK_" in x][:8])
    # 每隔一个 TTL 放弃一次、三条各重处理一回：次数 ≈ 故障时长 / TTL，有上界
    _bound = int(_outage / _ttl) + 4
    chk("G3 放弃后的重处理是有界的（每条不超过 %d 次）、不无限重复" % _bound,
        all(2 <= v <= _bound for v in c.values()), (dict(c), _bound))
    _n_before = dict(c)
    time.sleep(0.6)
    for _ in range(3):
        one_round()
        time.sleep(0.05)
    chk("G4 故障结束后不再重复处理", counts() == _n_before, (counts(), _n_before))
else:
    for _n in ("G1 故障过去后水位追平、收件箱清空", "G2 超过 TTL 的补送被放弃过（有 GIVEUP 日志）",
               "G3 放弃后的重处理是有界的、不无限重复",
               "G4 故障结束后不再重复处理"):
        chk(_n, False, "没有补发机制（改动前的代码）")

# ================= H 并发数 3→1 热切换 =================
reset(3)
FD.load(msgs([1, 2, 3], "gA") + msgs([4, 5, 6], "gB"))
GATES[2] = threading.Event()
for i in (1, 4, 5, 6):
    DELAY[i] = 0.05
one_round()
chk("H1 场景成立：低编号 2 卡住时，4/5/6 已在别的会话里处理、3 在它后面排队",
    wait_until(lambda: set((4, 5, 6)).issubset(set(counts())), 10)
    and 3 not in counts() and counts().get(2) == 1,
    (counts(), FD.acked_max, FD.pending_ids()))
with FD.lock:
    _wm_before = FD.acked_max
set_workers(1)                      # 热切换：并发数改回 1
for _ in range(6):                  # 再拉再派几轮
    one_round()
    time.sleep(0.05)
c = counts()
chk("H2 切回逐个处理后：在途与排队的消息没有被同步路径再处理一遍",
    all(v == 1 for v in c.values()) and set(c) <= {1, 2, 4, 5, 6},
    (dict(c), FD.acked_max))
FD.add(msgs([7], "gC")[0])
for _ in range(3):
    one_round()
    time.sleep(0.05)
chk("H3 调度器没排空之前不派新消息（7 还在收件箱里）",
    7 not in counts() and 7 in FD.pending_ids(), (counts(), FD.pending_ids()))
GATES[2].set()
del TRACE[:]
ok_h = drive(quiescent, 30)
c = counts()
order_a = [x for x in RECL if x in (1, 2, 3)]
order_b = [x for x in RECL if x in (4, 5, 6)]
_h_ok = (ok_h and len(c) == 7 and all(v == 1 for v in c.values()) and FD.acked_max == 7
         and order_a == [1, 2, 3] and order_b == [4, 5, 6])
chk("H4 排空之后照常：7 条每条只处理一次、水位追平",
    ok_h and len(c) == 7 and all(v == 1 for v in c.values()) and FD.acked_max == 7,
    (ok_h, dict(c), FD.acked_max))
chk("H5 同一会话里处理次序不乱", order_a == [1, 2, 3] and order_b == [4, 5, 6],
    (order_a, order_b))
if not _h_ok:
    print("     放行之后每一轮的轨迹（时刻、拉到的编号、水位、这一轮进入处理的编号、调度器快照）：")
    for row in TRACE[:30]:
        print("       %r" % (row,))
    print("     相关日志：%s" % [x[:70] for x in LOGS if "SCHED" in x or "ACK_" in x][:12])
chk("H6 旧调度器实例已弃置（改回逐个处理）", A._SCHED.get("s") is None,
    bool(A._SCHED.get("s")))

# ================= 收尾 =================
A.process = _orig_process
A.out = _orig_out
s = A._SCHED.pop("s", None)
if s is not None:
    try:
        s.close()
    except Exception:
        pass
_srv.shutdown()
_srv.server_close()
print()
print("失败 %d 项: %s" % (len(fails), fails) if fails else "全部通过 ✓")
# 先关 agent 的日志句柄再删目录（Windows 下句柄开着目录删不掉，会漏隔离目录）
for _h in list(getattr(A, "_usage_log", None).handlers) if hasattr(A, "_usage_log") else []:
    try:
        _h.close()
    except Exception:
        pass
    A._usage_log.removeHandler(_h)
shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)
if os.path.isdir(_SMOKE_OWN_DATA_DIR):
    print("注意：隔离目录没能删净 %s" % _SMOKE_OWN_DATA_DIR)
else:
    print("隔离目录已删净：%s" % _SMOKE_OWN_DATA_DIR)
sys.exit(1 if fails else 0)
