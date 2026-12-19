# -*- coding: utf-8 -*-
"""WP-28/WP-30 冒烟：没密钥时内置指令可用（等待分支处理主人的内置指令）。
WP-30 起确认语义改成按条移除：扫整个收件箱窗口、一轮至多处理一条、
用 POST /inbox/remove 按条移除（不再用水位 /ack）。

用法：
  python BOT_REPORTS/_smoke_nokey_commands.py
      对被测 scripts 目录（--scripts，缺省仓库当前版）跑 N1..N28 全部断言。
  python BOT_REPORTS/_smoke_nokey_commands.py --base <基线 scripts 目录>
      先在本进程对被测版跑一遍，再在子进程里对基线副本跑一遍，打印两边红绿
      （RED→GREEN：新能力断言对基线是红的、不变量断言两边都绿）。
  python BOT_REPORTS/_smoke_nokey_commands.py --mutate M1..M29
      在被测目录的临时副本上用「全文唯一精确文本片段替换」改坏一处实现再跑，
      预期名单里的断言 id 必须全红（变异被抓住）才算 PASS。

全部离线：不跑 main()（它会进死循环并起管理接口），直接调 _nokey_owner_tick()
与 _nokey_flush()；daemon 用真的 DaemonClient 连到本进程里起在 127.0.0.1 现取
空闲端口上的假控制服务（实现 /inbox、/send、/ack、/inbox/remove、/status、
/quiet，记录收到的每一个请求；可以按用例让它断连、回坏包、回指定的 HTTP 状态码、
逼 missing/ok 假）。
断言落在「实际发给假服务的请求」上——发了什么、移除了哪个编号、水位动没动。
N30 / N31 是独立审查应修项的回归：取收件箱「没取到」的那一轮不作废记账（否则已执行
的指令会被再执行一次）；收尾移除前先核对（消息管道重启后同号的可能是别人的新消息）。
数据目录 QQBOT_DATA_DIR 指一次性 qqbot_nokey_iso_*（跑完删）；临时 app_config.json
里 daemon_port / agent_admin_port / ui_port / napcat_ws_port 四个端口全部现取并断言
不等于生产端口（内置指令里「状态」会去连配置里的 daemon_port 与 ui_port）；看门狗关。
不调任何启停函数、不起管理台 / 消息管道 / 大脑进程。本单没有模型请求。
"""
import argparse
import io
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

_TMP = tempfile.mkdtemp(prefix="qqbot_nokey_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测 scripts 目录（仓库当前版或任意导出/变异副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（git archive 导出副本）；给了才跑基线对照")
ap.add_argument("--mutate", default="", help="M1..M23：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

SCRIPTS = os.path.abspath(args.scripts)
sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_bot_agent as A  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

# 测试期间大脑的日志收进 LOGS（断言日志行用），不污染 PASS/FAIL 行
LOGS = []
A.out = lambda line, *a, **k: LOGS.append(str(line))

# ------------------------------------------------- 硬性前置的自证（不碰启停）
# 本冒烟不起任何组件进程、不调 power_on/off/ensure_*/stop_*/_wd_*。
_DATA_ABS = os.path.abspath(C.DATA_DIR)
assert "qq-bot-local" not in _DATA_ABS and ".zcode-qq-bot" not in _DATA_ABS, \
    "隔离失败：数据目录落在了生产目录 %s" % _DATA_ABS
_PROD_PORTS = (3001, 3002, 39763, 39764, 39765)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    assert p not in _PROD_PORTS, "现取端口撞上了生产端口 %d" % p
    return p


CFG_PORTS = {"daemon_port": free_port(), "agent_admin_port": free_port(),
             "ui_port": free_port(), "napcat_ws_port": free_port()}
assert len(set(CFG_PORTS.values())) == 4, "四个端口没有取到互不相同的值"
assert not (set(CFG_PORTS.values()) & set(_PROD_PORTS)), "端口撞上生产"
OWNER = "100000002"
OTHER = "100000003"


def write_app_config(extra=None):
    cfg = {"owner_qq": OWNER, "bot_qq": "100000001", "watchdog_enabled": False,
           "update_check": False, "auto_power_on": False, "backup_enabled": False}
    cfg.update(CFG_PORTS)
    cfg.update(extra or {})
    with open(os.path.join(C.DATA_DIR, "app_config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f)


def write_reply_config(obj):
    with open(A.REPLY_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    A._JSON_CACHE["sig"].pop(A.REPLY_CONFIG_PATH, None)
    A._JSON_CACHE["val"].pop(A.REPLY_CONFIG_PATH, None)


def drop_keys():
    for p in (A.API_KEYS_PATH, A.MODEL_CHAIN_PATH):
        try:
            os.remove(p)
        except OSError:
            pass
        A._JSON_CACHE["sig"].pop(p, None)
        A._JSON_CACHE["val"].pop(p, None)


_ENV_NAMES = tuple(sorted({v for v in (getattr(C, "PROVIDER_KEY_ENV", {}) or {}).values()
                           if isinstance(v, str)})) or ("ZHIPU_API_KEY",)
_ENV_SAVED = {}


def env_clear_all():
    for n in _ENV_NAMES:
        _ENV_SAVED[n] = os.environ.get(n)
        os.environ.pop(n, None)


def env_restore():
    for n, v in _ENV_SAVED.items():
        if v is None:
            os.environ.pop(n, None)
        else:
            os.environ[n] = v


write_app_config()
write_reply_config({"remote_control_enabled": True})
drop_keys()

# ---------------------------------------------------------------- 假控制服务
class FakeCtl(object):
    """假的消息管道控制服务：一份收件箱、一个确认水位、全部请求的记录；
    按用例改它的开关让它断连或回坏包。"""

    def __init__(self):
        self.inbox = []          # [{"id": int, "triggered": bool, ...消息字段}]
        self.acked_max = 0       # 确认是水位语义（与真 daemon 一致）
        self.records = []        # [{"method":…, "path":…, "body":…}]
        self.drop_inbox = False  # GET /inbox 不回包直接断开
        self.drop_send = False   # POST /send 不回包直接断开
        self.drop_ack = False    # POST /ack 不回包直接断开
        self.drop_remove = False    # POST /inbox/remove 不回包直接断开
        self.remove_reply = {"ok": True}   # 改成 ok 假＝被拒：条目不动（与真管道一致）
        self.remove_reply_raw = None       # 给了就原样回（测「回包形状不对」）
        self.remove_force_missing = False  # 逼回包 missing（条目已不在——被别处处理掉）
        self.send_reply = {"ok": True, "queued": 1}
        self.send_reply_raw = None   # 给了就原样回（测「回包不是字典」）
        self.inbox_reply_raw = None  # 给了就原样回（测「返回不是列表」）
        self.inbox_reply_code = 200  # 配合 inbox_reply_raw：回包的 HTTP 状态码（测 401）
        self.ack_reply = {"ok": True}
        self.lock = threading.Lock()

    def put(self, mid, text, sender=OWNER, chat_type="private", triggered=True):
        with self.lock:
            self.inbox.append({"id": mid, "text": text, "sender_id": sender,
                               "chat_type": chat_type, "chat_id": sender,
                               "triggered": triggered})
            self.inbox.sort(key=lambda m: m["id"])

    def sent(self):
        with self.lock:
            return [r for r in self.records if r["path"] == "/send"]

    def acks(self):
        with self.lock:
            return [r for r in self.records if r["path"] == "/ack"]

    def removes(self):
        with self.lock:
            return [r for r in self.records if r["path"] == "/inbox/remove"]

    def unacked_ids(self):
        with self.lock:
            return [m["id"] for m in self.inbox if m["id"] > self.acked_max]


CTL = FakeCtl()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _reply(self, obj, code=200):
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _drop(self):
        self.close_connection = True   # 不回包直接断开

    def do_GET(self):
        u = urlsplit(self.path)
        if u.path == "/inbox":
            if CTL.drop_inbox:
                self._drop()
                return
            if CTL.inbox_reply_raw is not None:
                self._reply(CTL.inbox_reply_raw, CTL.inbox_reply_code)
                return
            # 与真 daemon 的 /inbox 一致：只有带 triggered=1（或 true）才只回触发的条目；
            # limit 不给按 50、上限 200
            q = parse_qs(u.query)
            only_trig = (q.get("triggered", [""])[0] in ("1", "true"))
            try:
                limit = int(q.get("limit", ["50"])[0])
            except ValueError:
                limit = 50
            with CTL.lock:
                items = [dict(m) for m in CTL.inbox
                         if m["id"] > CTL.acked_max
                         and (m.get("triggered") or not only_trig)]
                CTL.records.append({"method": "GET", "path": "/inbox", "body": None,
                                    "query": u.query})
            self._reply({"ok": True, "items": items[:max(1, min(limit, 200))]})
            return
        if u.path == "/status":
            with CTL.lock:
                CTL.records.append({"method": "GET", "path": "/status", "body": None})
            self._reply({"ok": True, "ws_connected": True,
                         "login": {"nickname": "测试号", "user_id": "100000001"},
                         "stats": {"received": 5, "triggered": 1, "sent": 1}})
            return
        with CTL.lock:
            CTL.records.append({"method": "GET", "path": u.path, "body": None})
        self._reply({"ok": False, "error": "假服务没有这个接口"})

    def do_POST(self):
        ln = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(ln) if ln else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            body = {"__raw__": raw.decode("utf-8", "replace")}
        u = urlsplit(self.path)
        with CTL.lock:
            CTL.records.append({"method": "POST", "path": u.path, "body": body})
        if u.path == "/send":
            if CTL.drop_send:
                self._drop()
                return
            if CTL.send_reply_raw is not None:
                self._reply(CTL.send_reply_raw)
                return
            self._reply(CTL.send_reply)
            return
        if u.path == "/ack":
            if CTL.drop_ack:
                self._drop()
                return
            ids = [int(i) for i in ((body or {}).get("ids") or []) if str(i).isdigit()]
            if CTL.ack_reply.get("ok", True):     # 确认被拒时水位不动（与真管道一致）
                with CTL.lock:
                    CTL.acked_max = max([CTL.acked_max] + ids)
            self._reply(CTL.ack_reply)
            return
        if u.path == "/inbox/remove":
            # 按条移除（WP-30）：与 /ack 同一道进入；被拒 / 逼 missing 时条目不动
            if CTL.drop_remove:
                self._drop()
                return
            if CTL.remove_reply_raw is not None:
                self._reply(CTL.remove_reply_raw)
                return
            ids = [int(i) for i in ((body or {}).get("ids") or []) if str(i).isdigit()]
            if not CTL.remove_reply.get("ok", True):
                self._reply(CTL.remove_reply)
                return
            if CTL.remove_force_missing:
                self._reply({"ok": True, "removed": [], "missing": ids})
                return
            removed, missing = [], []
            with CTL.lock:
                for i in ids:
                    k = next((k for k, m in enumerate(CTL.inbox)
                              if m["id"] == i), None)
                    if k is None:
                        missing.append(i)
                    else:
                        del CTL.inbox[k]
                        removed.append(i)
            self._reply({"ok": True, "removed": removed, "missing": missing})
            return
        self._reply({"ok": False, "error": "假服务没有这个接口"})


class _Srv(ThreadingHTTPServer):
    daemon_threads = True


_srv = _Srv(("127.0.0.1", 0), _Handler)
_srv_port = _srv.server_address[1]
assert _srv_port not in _PROD_PORTS, "假服务抢到了生产端口 %d" % _srv_port
threading.Thread(target=_srv.serve_forever, daemon=True).start()
# 「状态」指令还会经 _ui_api 去连配置里的 ui_port——在现取的 ui_port 上也起一个假服务
# （立刻回「没有这个接口」），既不落到生产端口，也不用等连接被拒的那两秒
_ui_srv = _Srv(("127.0.0.1", CFG_PORTS["ui_port"]), _Handler)
threading.Thread(target=_ui_srv.serve_forever, daemon=True).start()
# 「状态」指令自己会去连配置里的 daemon_port——指到假服务上，绝不落到生产端口
CFG_PORTS["daemon_port"] = _srv_port
write_app_config()
DAEMON = A.DaemonClient(_srv_port, "smoke-token")


# ---------------------------------------------------------------- 帮手
def fresh():
    """每个用例开头：清空收件箱、确认水位、请求记录、日志与等待分支的记账。"""
    with CTL.lock:
        CTL.inbox = []
        CTL.acked_max = 0
        CTL.records = []
        CTL.drop_inbox = CTL.drop_send = CTL.drop_ack = False
        CTL.drop_remove = False
        CTL.remove_reply = {"ok": True}
        CTL.remove_reply_raw = None
        CTL.remove_force_missing = False
        CTL.send_reply = {"ok": True, "queued": 1}
        CTL.send_reply_raw = None
        CTL.inbox_reply_raw = None
        CTL.inbox_reply_code = 200
        CTL.ack_reply = {"ok": True}
    del LOGS[:]
    A._nokey_pending_clear()
    for k in A._NOKEY_FAIL_LOG_AT:
        A._NOKEY_FAIL_LOG_AT[k] = 0.0
    write_reply_config({"remote_control_enabled": True})
    drop_keys()
    for p in (A.CRON_TASKS_PATH,):
        try:
            os.remove(p)
        except OSError:
            pass
        A._JSON_CACHE["sig"].pop(p, None)
        A._JSON_CACHE["val"].pop(p, None)


def cron_count():
    """定时任务文件里有几条任务（「定时」指令每执行一次就追加一条）。"""
    try:
        with open(A.CRON_TASKS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return len([x for x in (data.get("tasks") or []) if isinstance(x, dict)])
    except (OSError, ValueError, AttributeError):
        return 0


def tick():
    return A._nokey_owner_tick(DAEMON)


def run_rounds(n=3):
    """照等待分支的循环体跑几轮（不跑 main()）：有密钥就返回 ready，否则调一轮。"""
    for _ in range(n):
        if A.any_key_usable():
            return "ready"
        tick()
    return "waiting"


def lines_with(tag):
    return [x for x in LOGS if x.startswith(tag)]


def _src(name):
    with io.open(os.path.join(SCRIPTS, name), "r", encoding="utf-8") as f:
        return f.read().replace("\r\n", "\n")


def page_script():
    # WP-36：工作区/副本目录经 _ui_page 取单文件形态再抠（副本目录旁要有
    # assets/ui-page.js——变异引擎里已摆一份）
    src = _ui_page.ui_source(SCRIPTS)
    m = re.search(r"<script>(.*)</script>", src, re.S)
    return m.group(1) if m else ""


SENTENCE = "主人现在就可以在私聊里发「帮助」查看不需要模型的内置指令。"
OWNER_HINT = ("主人 QQ 号还没填：机器人认不出哪条私聊是主人发的，"
              "先到「设置 → 通用」页「机器人是谁、怎么称呼」卡里把「你的 QQ 号」填上。")


def _need(c, tid):
    if not hasattr(A, "_nokey_owner_tick"):
        c("%s 旧代码没有 _nokey_owner_tick（等待分支不收件）" % tid, False)
        return True
    return False


# ================================================================ N1–N10 行为
def t_behaviour(c):
    if _need(c, "N1"):
        return
    # N1 主人私聊发「状态」
    fresh()
    CTL.put(1, "状态")
    p0 = A.RT.processed
    c("N1a 主人私聊发「状态」：这一轮处理了一条", tick() is True)
    st = CTL.sent()
    c("N1b 发送了一条私聊回复（发给主人、只有一条）",
      len(st) == 1 and st[0]["body"].get("chat_type") == "private"
      and str(st[0]["body"].get("chat_id")) == OWNER
      and len(st[0]["body"].get("texts") or []) == 1, st)
    txt = str(((st[0]["body"].get("texts") or [""])[0]) if st else "")
    c("N1c 回复是「状态」的内容（管道 / WS 两行都在，说明走的是内置指令本体）",
      "管道：运行" in txt and "WS：已连接" in txt, txt[:80])
    c("N1d 移除的编号正是这一条（按条移除、只移除了 1）",
      len(CTL.removes()) == 1 and CTL.removes()[0]["body"].get("ids") == [1],
      CTL.removes())
    c("N1d2 /ack 一次都没被调用（等待分支不再碰水位）", not CTL.acks(), CTL.acks())
    c("N1e 已处理计数 +1（与限额快速通道一样）", A.RT.processed == p0 + 1,
      (p0, A.RT.processed))
    lg = lines_with("AGENT_OWNER_CMD_NOKEY")
    c("N1f 打了一行 AGENT_OWNER_CMD_NOKEY（带编号、不带完整正文）",
      len(lg) == 1 and "msg_id=1" in lg[0] and "chat=private/%s" % OWNER in lg[0]
      and "cmd=状态" in lg[0], lg)
    c("N1g 收件箱里不再有未确认条目", CTL.unacked_ids() == [], CTL.unacked_ids())
    c("N1h 顺序是先发送后按条移除",
      [r["path"] for r in CTL.records if r["path"] in ("/send", "/inbox/remove")]
      == ["/send", "/inbox/remove"], [r["path"] for r in CTL.records])

    # N2 后面压着一条非主人的触发消息
    fresh()
    CTL.put(1, "状态")
    CTL.put(2, "有人在群里说话", sender=OTHER, chat_type="group", triggered=True)
    tick()
    c("N2 后面的非主人触发消息没被确认、没被发送、还留在收件箱",
      CTL.unacked_ids() == [2] and len(CTL.sent()) == 1, CTL.unacked_ids())

    # N3 扫整个窗口（WP-30）：主人指令前面的消息不再挡路
    fresh()
    CTL.put(1, "有人在群里说话", sender=OTHER, chat_type="group", triggered=True)
    CTL.put(2, "状态")
    c("N3a 主人指令前面压着非主人的触发条目：指令照常处理", tick() is True)
    c("N3b 前面那条非主人的没被动：没发送、没移除、还在收件箱、水位没动",
      CTL.unacked_ids() == [1] and not CTL.acks() and len(CTL.sent()) == 1,
      (CTL.unacked_ids(), len(CTL.sent())))
    c("N3c 移除的正是指令那条（按条移除、不带前面的）",
      len(CTL.removes()) == 1 and CTL.removes()[0]["body"].get("ids") == [2],
      CTL.removes())
    fresh()
    CTL.put(1, "没触发的一条", triggered=False)
    CTL.put(2, "状态")
    c("N3d 前面只有更小编号的非触发条目时不挡路：照常处理并移除 2",
      tick() is True and CTL.removes()
      and CTL.removes()[0]["body"].get("ids") == [2], CTL.removes())

    # N4 遥控开关关着
    fresh()
    CTL.put(1, "状态")
    write_reply_config({"remote_control_enabled": False})
    c("N4 remote_control_enabled 关着：不处理、不移除、不发送",
      tick() is False and not CTL.acks() and not CTL.removes() and not CTL.sent()
      and CTL.unacked_ids() == [1], CTL.unacked_ids())

    # N5 不是内置指令
    fresh()
    CTL.put(1, "今天天气真好")
    c("N5 主人发了一句不是内置指令的话：不移除、不发送",
      tick() is False and not CTL.acks() and not CTL.removes() and not CTL.sent()
      and CTL.unacked_ids() == [1], CTL.unacked_ids())

    # N6 非主人的私聊触发消息
    fresh()
    CTL.put(1, "状态", sender=OTHER)
    c("N6 非主人的私聊触发消息：不处理",
      tick() is False and not CTL.acks() and not CTL.removes() and not CTL.sent(),
      CTL.unacked_ids())

    # N7 群里的主人消息
    fresh()
    CTL.put(1, "状态", chat_type="group")
    c("N7 群里的主人消息：不处理",
      tick() is False and not CTL.acks() and not CTL.removes() and not CTL.sent(),
      CTL.unacked_ids())

    # N8 取收件箱抛异常
    fresh()
    CTL.put(1, "状态")
    CTL.drop_inbox = True
    c("N8a 取收件箱抛异常：这一轮安静返回 False、不抛出去", tick() is False)
    lg = lines_with("AGENT_NOKEY_INBOX_FAIL")
    c("N8b 记了一行 AGENT_NOKEY_INBOX_FAIL", len(lg) == 1, lg)
    tick()
    tick()
    c("N8c 一分钟内重复失败不刷屏（还是一行）", len(lines_with("AGENT_NOKEY_INBOX_FAIL")) == 1)
    A._NOKEY_FAIL_LOG_AT["inbox"] = time.time() - 61      # 把上一回写日志的时刻拨回一分钟以前
    tick()
    c("N8c2 窗口过期之后同类失败会再记一行（限频只管一分钟，不是一直吞）",
      len(lines_with("AGENT_NOKEY_INBOX_FAIL")) == 2, len(lines_with("AGENT_NOKEY_INBOX_FAIL")))
    c("N8d 失败的那一轮什么都没发、没确认", not CTL.acks() and not CTL.sent())
    CTL.drop_inbox = False
    c("N8e 服务恢复后下一轮照常处理", tick() is True
      and CTL.removes()[0]["body"].get("ids") == [1])
    fresh()
    CTL.put(1, "状态")
    CTL.inbox_reply_raw = {"ok": True, "items": "不是列表"}
    c("N8f 收件箱返回的不是列表：按空处理、不抛、记一行日志",
      tick() is False and not CTL.sent() and len(lines_with("AGENT_NOKEY_INBOX_FAIL")) == 1)
    CTL.inbox_reply_raw = {"ok": True, "items": [{"text": "缺编号的坏条目"}, "状态"]}
    c("N8g 条目缺编号或不是字典：按空处理、不抛", tick() is False and not CTL.sent())

    # N9 发送失败不确认
    fresh()
    CTL.put(1, "状态")
    CTL.drop_send = True
    c("N9a daemon.send 抛异常：打 AGENT_OWNER_CMD_FAIL、不确认", tick() is False
      and len(lines_with("AGENT_OWNER_CMD_FAIL")) == 1 and not CTL.acks()
      and CTL.unacked_ids() == [1], (lines_with("AGENT_OWNER_CMD_FAIL"), CTL.acks()))
    CTL.drop_send = False
    CTL.send_reply = {"ok": False, "error": "消息管道拒绝了"}
    del LOGS[:]
    A._NOKEY_FAIL_LOG_AT["send"] = 0.0      # 失败日志限频：这里要看这一轮自己的那一行
    c("N9b daemon.send 回 ok:false：打 AGENT_OWNER_CMD_FAIL、不确认", tick() is False
      and len(lines_with("AGENT_OWNER_CMD_FAIL")) == 1 and not CTL.acks()
      and CTL.unacked_ids() == [1], lines_with("AGENT_OWNER_CMD_FAIL"))
    c("N9c 没有打「处理了一条」的那行日志", not lines_with("AGENT_OWNER_CMD_NOKEY"))
    CTL.send_reply = {"ok": True, "queued": 1}
    del LOGS[:]
    c("N9d 管道恢复（ok:true）：下一轮发送并移除", tick() is True
      and CTL.removes()[0]["body"].get("ids") == [1] and len(CTL.sent()) == 3,
      len(CTL.sent()))
    fresh()
    CTL.put(1, "状态")
    CTL.send_reply_raw = [1, 2, 3]       # 旧宿主可能只回真值（不是字典）
    c("N9e 回包不是字典：按成功处理（与限额快速通道的口径一致）", tick() is True
      and CTL.removes()[0]["body"].get("ids") == [1])
    fresh()
    CTL.put(1, "状态")
    _orig_oc = A.owner_command
    _oc_calls = [0]

    def _boom(msg, daemon=None):
        _oc_calls[0] += 1
        raise RuntimeError("boom")

    try:
        A.owner_command = lambda msg, daemon=None: (True, "   ")
        c("N9f 指令命中但回复是空白：不发送、不确认", tick() is False
          and not CTL.sent() and not CTL.acks())
        A.owner_command = _boom
        c("N9g owner_command 自己抛异常：记 AGENT_OWNER_CMD_FAIL、只执行这一次就按条移除掉（打 GIVEUP）、不抛",
          tick() is False and _oc_calls[0] == 1
          and len(lines_with("AGENT_OWNER_CMD_FAIL")) == 1
          and len(CTL.removes()) == 1 and CTL.removes()[0]["body"].get("ids") == [1]
          and not CTL.acks()
          and len(lines_with("AGENT_OWNER_CMD_NOKEY_GIVEUP")) == 1
          and CTL.unacked_ids() == [], (_oc_calls, CTL.removes()))
        c("N9h 下一轮不会再执行它（收件箱里已经没有它）", tick() is False and _oc_calls[0] == 1)
    finally:
        A.owner_command = _orig_oc

    # N10 有密钥了
    fresh()
    CTL.put(1, "状态")
    with open(A.API_KEYS_PATH, "w", encoding="utf-8") as f:
        json.dump({"primary": "k1", "keys": [
            {"id": "k1", "label": "z", "key": "sk-fake-key-0000000000000000",
             "provider": "zhipu", "base_url": ""}]}, f)
    drop_cache = A._JSON_CACHE
    drop_cache["sig"].pop(A.API_KEYS_PATH, None)
    drop_cache["val"].pop(A.API_KEYS_PATH, None)
    c("N10a 配好密钥后 any_key_usable() 为真", A.any_key_usable() is True)
    c("N10b 循环体在密钥配好后退出等待（不再收件）", run_rounds(3) == "ready"
      and not CTL.sent() and not CTL.acks())
    drop_keys()

    # N13 回复发出去了但移除没送到：下一轮只补移除、不再回复（WP-30 改写）
    fresh()
    p13 = A.RT.processed
    CTL.put(1, "状态")
    CTL.drop_remove = True
    c("N13a 移除抛异常：打 AGENT_OWNER_CMD_ACK_FAIL，回复只发了一次、不计数",
      tick() is False and len(CTL.sent()) == 1
      and len(lines_with("AGENT_OWNER_CMD_ACK_FAIL")) == 1
      and CTL.unacked_ids() == [1] and A.RT.processed == p13, CTL.unacked_ids())
    CTL.drop_remove = False
    c("N13b 下一轮只补移除、不再回复一遍、指令不再执行", tick() is True
      and len(CTL.sent()) == 1 and len(CTL.removes()) == 2
      and CTL.unacked_ids() == [], len(CTL.sent()))
    c("N13c 补移除成功的那一轮计入了已处理（只计一次）、「处理了一条」的日志只打在这一轮",
      A.RT.processed == p13 + 1 and len(lines_with("AGENT_OWNER_CMD_NOKEY ")) == 1
      and "msg_id=1" in lines_with("AGENT_OWNER_CMD_NOKEY ")[0])

    # N16 带本地副作用的指令只执行一次（独立审查的应修项）
    fresh()
    CTL.put(1, "定时 21:30 测试任务一条")
    CTL.drop_send = True
    c("N16a 带本地副作用的指令：发送失败时不移除", tick() is False and not CTL.removes()
      and CTL.unacked_ids() == [1])
    c("N16b 指令只执行了一次（定时任务文件里恰好一条）", cron_count() == 1, cron_count())
    tick()
    tick()
    c("N16c 重试的几轮只补发送、不再执行指令（任务还是一条、两轮各补发一次、共 3 次）",
      cron_count() == 1 and len(CTL.sent()) == 3, (cron_count(), len(CTL.sent())))
    CTL.drop_send = False
    c("N16d 管道恢复后发送并按条移除（任务仍然一条）",
      tick() is True and CTL.unacked_ids() == [] and cron_count() == 1
      and len(CTL.sent()) == 4 and CTL.removes()[-1]["body"].get("ids") == [1],
      (cron_count(), len(CTL.sent())))

    # N17 移除被拒（回 ok:false）不算完成（WP-30 改写）
    fresh()
    CTL.put(1, "状态")
    CTL.remove_reply = {"ok": False, "error": "管道拒绝了这次移除"}
    p1 = A.RT.processed
    c("N17a 移除回 ok:false 不算完成：不计已处理、回复只发一次、条目还在、记账保留",
      tick() is False and A.RT.processed == p1 and len(CTL.sent()) == 1
      and CTL.unacked_ids() == [1] and A._NOKEY_PENDING["id"] == 1,
      (A.RT.processed - p1, len(CTL.sent())))
    c("N17b 记了一行 AGENT_OWNER_CMD_ACK_FAIL", len(lines_with("AGENT_OWNER_CMD_ACK_FAIL")) == 1)
    CTL.remove_reply = {"ok": True}
    c("N17c 下一轮只补移除（不再回复、指令不再执行）：指令总共执行一次、回复一次",
      tick() is True and len(CTL.sent()) == 1 and A.RT.processed == p1 + 1
      and CTL.unacked_ids() == [] and len(CTL.removes()) == 2,
      (len(CTL.sent()), A.RT.processed - p1, len(CTL.removes())))

    # N18 同一条连续失败到上限：按条移除掉、放弃（WP-30：放弃也走按条移除）
    fresh()
    _max0 = A._NOKEY_MAX_TRIES
    A._NOKEY_MAX_TRIES = 3
    try:
        CTL.put(1, "今天天气真好")          # 主人的普通话：不命中指令、留在收件箱
        CTL.put(2, "状态")
        CTL.drop_send = True
        rr = [tick() for _ in range(3)]
        c("N18a 连续失败到上限：按条移除掉、不再重试（打 GIVEUP）、记账清空",
          rr == [False, False, False] and CTL.unacked_ids() == [1]
          and len(lines_with("AGENT_OWNER_CMD_NOKEY_GIVEUP")) == 1
          and A._NOKEY_PENDING["id"] is None, (rr, CTL.unacked_ids()))
        c("N18b 放弃那条的回复只尝试了 3 次、没有计入已处理；放弃用的是按条移除、只移除它自己",
          len(CTL.sent()) == 3 and not lines_with("AGENT_OWNER_CMD_NOKEY ")
          and len(CTL.removes()) == 1 and CTL.removes()[0]["body"].get("ids") == [2]
          and not CTL.acks(), (len(CTL.sent()), CTL.removes()))
        CTL.drop_send = False
        CTL.put(3, "帮助")
        c("N18c 之后的指令照常处理（通道没有被堵住）、前面的普通话还在",
          tick() is True and CTL.unacked_ids() == [1]
          and CTL.removes()[-1]["body"].get("ids") == [3], CTL.unacked_ids())
        fresh()
        CTL.put(1, "状态")
        CTL.drop_send = True
        CTL.remove_reply = {"ok": False, "error": "移除被拒"}
        rr = [tick() for _ in range(3)]
        c("N18d 到上限放弃时移除被拒：条目还在、回复只尝试了 3 次、记账留着",
          rr[-1] is False and CTL.unacked_ids() == [1] and len(CTL.sent()) == 3
          and A._NOKEY_PENDING["id"] == 1, (rr, CTL.unacked_ids(), len(CTL.sent())))
        CTL.remove_reply = {"ok": True}
        c("N18e 下一轮只再试移除（不再发送、不重复执行）、成功后记账清空、打 GIVEUP",
          tick() is False and len(CTL.sent()) == 3 and A._NOKEY_PENDING["id"] is None
          and CTL.unacked_ids() == []
          and len(lines_with("AGENT_OWNER_CMD_NOKEY_GIVEUP")) == 1,
          (len(CTL.sent()), CTL.unacked_ids(), lines_with("AGENT_OWNER_CMD_NOKEY_GIVEUP")))
    finally:
        A._NOKEY_MAX_TRIES = _max0

    # N19 记账只认「同号且同一条」消息（独立审查的可留项：管道重启后编号会重排）
    fresh()
    CTL.put(1, "状态")
    CTL.drop_remove = True
    tick()                                  # 回复已发出、移除没送到
    with CTL.lock:                          # 模拟消息管道重启：收件箱与编号清零
        CTL.inbox = []
        CTL.acked_max = 0
    CTL.drop_remove = False
    CTL.put(1, "帮助")                      # 重启后的新消息恰好同号、但不是同一条
    c("N19a 重启后同号的新消息不会被盲移除：当成新指令处理（再回复一次、移除的是它）",
      tick() is True and len(CTL.sent()) == 2
      and CTL.removes()[-1]["body"].get("ids") == [1], len(CTL.sent()))
    fresh()
    CTL.put(1, "状态")
    CTL.drop_remove = True
    tick()
    CTL.drop_remove = False
    c("N19b 同一条消息（同号同文）只补移除、不再回复",
      tick() is True and len(CTL.sent()) == 1)

    # N20 主人的普通话在前、主人的「状态」在后（WP-30：扫整个窗口，普通话不挡路）
    fresh()
    CTL.put(1, "今天天气真好")
    CTL.put(2, "状态")
    c("N20a 普通话在前不挡路：这一轮把「状态」处理了（回复一次）",
      tick() is True and len(CTL.sent()) == 1)
    c("N20b 移除的正是「状态」那条；普通话还在收件箱、水位没动",
      len(CTL.removes()) == 1 and CTL.removes()[0]["body"].get("ids") == [2]
      and CTL.unacked_ids() == [1] and not CTL.acks(),
      (CTL.removes(), CTL.unacked_ids(), CTL.acks()))

    # N22 移除回包 missing（条目已经不在——被别处处理掉）→ 当完成（WP-30）
    fresh()
    CTL.put(1, "状态")
    CTL.remove_force_missing = True
    c("N22a 移除回 missing：当完成（清记账、计已处理、打 NOKEY 且带 gone=1）",
      tick() is True and A._NOKEY_PENDING["id"] is None
      and len(lines_with("AGENT_OWNER_CMD_NOKEY ")) == 1
      and "msg_id=1" in lines_with("AGENT_OWNER_CMD_NOKEY ")[0]
      and "gone=1" in lines_with("AGENT_OWNER_CMD_NOKEY ")[0], LOGS[-3:])
    c("N22b missing 不再回复一遍（回复只有一次）", len(CTL.sent()) == 1, len(CTL.sent()))

    # N24 两条主人指令排着 → 一轮一条、两轮各执行各回复一次（WP-30）
    fresh()
    CTL.put(1, "状态")
    CTL.put(2, "帮助")
    c("N24a 第一轮只处理第一条（回复一次、移除 1）", tick() is True
      and len(CTL.sent()) == 1 and CTL.removes()[0]["body"].get("ids") == [1])
    c("N24b 第二轮才处理第二条（共两次回复、移除 2、收件箱清空）", tick() is True
      and len(CTL.sent()) == 2 and CTL.removes()[-1]["body"].get("ids") == [2]
      and CTL.unacked_ids() == [], (len(CTL.sent()), CTL.unacked_ids()))

    # N26 记账的那条在窗口里找不到了（被别处确认掉）→ 记账作废；不去移除别的条目
    fresh()
    CTL.put(1, "状态")
    CTL.drop_remove = True
    tick()                          # 回复已发出、移除没送到（记账压着 1）
    with CTL.lock:                  # 模拟「被别处确认掉」：收件箱清空
        CTL.inbox = []
        CTL.acked_max = 0
    CTL.drop_remove = False
    n_rec = len(CTL.records)
    c("N26a 窗口里找不到记账那条：记账作废（这一轮安静结束）",
      tick() is False and A._NOKEY_PENDING["id"] is None, A._NOKEY_PENDING["id"])
    c("N26b 这一轮没发送、没移除任何条目",
      not [r for r in CTL.records[n_rec:]
           if r["path"] in ("/send", "/inbox/remove")],
      [r["path"] for r in CTL.records[n_rec:]])
    n_rem = len(CTL.removes())
    CTL.put(2, "帮助")
    c("N26c 下一轮新指令照常处理，且只移除它自己",
      tick() is True and len(CTL.sent()) == 2
      and [r["body"].get("ids") for r in CTL.removes()[n_rem:]] == [[2]]
      and A._NOKEY_PENDING["id"] is None,
      (len(CTL.sent()), [r["body"].get("ids") for r in CTL.removes()[n_rem:]]))

    # N27 移除回包形状不对（既不在 removed 也不在 missing）→ 当失败（WP-30）
    fresh()
    CTL.put(1, "状态")
    CTL.remove_reply_raw = {"ok": True, "removed": [], "missing": []}
    p27 = A.RT.processed
    c("N27a 形状不对当失败：记账保留、记 ACK_FAIL、不算已处理",
      tick() is False and A._NOKEY_PENDING["id"] == 1
      and len(lines_with("AGENT_OWNER_CMD_ACK_FAIL")) == 1
      and A.RT.processed == p27 and CTL.unacked_ids() == [1],
      (A._NOKEY_PENDING["id"], A.RT.processed - p27))
    CTL.remove_reply_raw = None
    c("N27b 下一轮只补移除、完成", tick() is True and CTL.unacked_ids() == [])

    # N28 离开等待分支前的收尾（WP-30 4.4：正常循环起来前把没走完的一条做完）
    fresh()
    n_rec = len(CTL.records)
    A._nokey_flush(DAEMON)
    c("N28a 记账为空时收尾什么都不做（没发送、没移除、没日志）",
      not [r for r in CTL.records[n_rec:]
           if r["path"] in ("/send", "/inbox/remove")]
      and not lines_with("AGENT_NOKEY_FLUSH_FAIL")
      and not lines_with("AGENT_OWNER_CMD_NOKEY_FLUSH"))
    _oc0 = A.owner_command
    _oc_n = [0]

    def _count_oc(msg, daemon=None):
        _oc_n[0] += 1
        return True, "测试回执一条"

    try:
        A.owner_command = _count_oc
        CTL.put(1, "定时 21:30 测试任务一条")
        CTL.drop_send = True
        tick()                       # 执行一次（stub 计数）、发送失败、记账 sent=False
        c("N28b 指令执行了一次、发送失败不移除（条目还在）",
          _oc_n[0] == 1 and CTL.unacked_ids() == [1],
          (_oc_n[0], CTL.unacked_ids()))
        A._nokey_flush(DAEMON)       # 密钥配好跳出前的收尾（发送仍不通）
        c("N28c 收尾补发一次（仍失败只记日志、不重试）然后按条移除：条目不在了、记账清了",
          CTL.unacked_ids() == [] and A._NOKEY_PENDING["id"] is None
          and len(lines_with("AGENT_OWNER_CMD_NOKEY_FLUSH")) == 1
          and "msg_id=1" in lines_with("AGENT_OWNER_CMD_NOKEY_FLUSH")[0]
          and "sent=0" in lines_with("AGENT_OWNER_CMD_NOKEY_FLUSH")[0],
          (CTL.unacked_ids(), lines_with("AGENT_OWNER_CMD_NOKEY_FLUSH")))
        c("N28d 收尾没有再执行指令（owner_command 只调了那一次）",
          _oc_n[0] == 1, _oc_n[0])
        fresh()
        A.owner_command = _count_oc
        CTL.put(1, "状态")
        CTL.drop_remove = True
        tick()                       # 发送成功、移除失败（记账 sent=True 压着 1）
        A._nokey_flush(DAEMON)       # 移除还是不通
        c("N28e 移除也没成功：记 AGENT_NOKEY_FLUSH_FAIL、记账留着（残余风险如实可见）",
          len(lines_with("AGENT_NOKEY_FLUSH_FAIL")) == 1
          and A._NOKEY_PENDING["id"] == 1 and CTL.unacked_ids() == [1],
          (lines_with("AGENT_NOKEY_FLUSH_FAIL"), CTL.unacked_ids()))
    finally:
        A.owner_command = _oc0

    # N14 其它内置指令在没密钥时调得动（会去调消息管道管理接口的那一类）
    fresh()
    CTL.put(1, "帮助")
    c("N14a 「帮助」：回复里是主人指令清单、按条移除了", tick() is True
      and "状态" in str(CTL.sent()[0]["body"].get("texts"))
      and CTL.removes()[0]["body"].get("ids") == [1])
    fresh()
    CTL.put(1, "安静 5")
    c("N14b 「安静 5」：请求发到了假服务的 /quiet、回复了主人、按条移除了",
      tick() is True and any(r["path"] == "/quiet" for r in CTL.records)
      and len(CTL.sent()) == 1 and CTL.removes()[0]["body"].get("ids") == [1],
      [r["path"] for r in CTL.records])

    # N29 静态：等待分支的收尾调用与「收尾绝不调 owner_command」
    _src_agent = _src("qq_bot_agent.py")
    m29 = re.search(r"_admin_up = True\n(.*?)\n    RT\.reload_chain\(\)", _src_agent, re.S)
    loop29 = m29.group(1) if m29 else ""
    c("N29a 等待分支：密钥可用后、打 AGENT_READY 前调一次 _nokey_flush",
      loop29.count("_nokey_flush(daemon)") == 1
      and loop29.index("if any_key_usable():") < loop29.index("_nokey_flush(daemon)")
      and loop29.index("_nokey_flush(daemon)") < loop29.index('out("AGENT_READY'),
      loop29[:200])
    if not _need(c, "N29"):
        import inspect
        f29 = inspect.getsource(A._nokey_flush).split('"""', 2)[2]   # 去掉 docstring
        c("N29b 收尾里绝不再调 owner_command（指令只执行一次的保证）",
          "owner_command" not in f29)

    # N30 取收件箱「没取到」（回包不是 ok / 401 / 缺 items）的那一轮不作废记账
    #（独立审查的应修项：原先没取到被折成空表 → 对账找不到记账那条 → 记账作废 →
    # 还留在收件箱里的指令被当新指令再执行一次）
    if not _need(c, "N30"):
        _oc0 = A.owner_command
        _oc_n = [0]

        def _count_oc(msg, daemon=None):
            _oc_n[0] += 1
            return True, "测试回执一条"

        try:
            for _tag, _raw, _code in (
                    ("ok:false", {"ok": False, "error": "管道一时没答上来"}, 200),
                    ("401", {"ok": False, "error": "unauthorized"}, 401),
                    ("缺 items", {"ok": True}, 200)):
                fresh()
                _oc_n[0] = 0
                A.owner_command = _count_oc
                CTL.put(1, "状态")
                CTL.drop_send = True
                tick()                  # 执行一次、发送失败（记账 sent=False 压着 1）
                _n_sent = len(CTL.sent())
                CTL.inbox_reply_raw = _raw
                CTL.inbox_reply_code = _code
                A._NOKEY_FAIL_LOG_AT["inbox"] = 0.0
                c("N30a[%s] 回复没送出去时取数失败：这一轮安静返回、记账不作废、不再执行指令"
                  % _tag,
                  tick() is False and A._NOKEY_PENDING["id"] == 1 and _oc_n[0] == 1
                  and A._NOKEY_PENDING["sent"] is False, (A._NOKEY_PENDING["id"], _oc_n[0]))
                c("N30b[%s] 这一轮没发送、没移除、记了一行取数失败" % _tag,
                  len(CTL.sent()) == _n_sent and not CTL.removes()
                  and len(lines_with("AGENT_NOKEY_INBOX_FAIL")) == 1,
                  (len(CTL.sent()), CTL.removes(), lines_with("AGENT_NOKEY_INBOX_FAIL")))
                CTL.inbox_reply_raw = None
                CTL.inbox_reply_code = 200
                CTL.drop_send = False
                c("N30c[%s] 服务恢复后下一轮只补发送并按条移除：指令总共执行一次" % _tag,
                  tick() is True and _oc_n[0] == 1 and len(CTL.sent()) == _n_sent + 1
                  and CTL.removes()[-1]["body"].get("ids") == [1]
                  and A._NOKEY_PENDING["id"] is None and CTL.unacked_ids() == [],
                  (_oc_n[0], len(CTL.sent()), CTL.removes()))
            # 回复已经送出去、移除一直没成功的记账：取数失败的那一轮同样不作废
            fresh()
            _oc_n[0] = 0
            A.owner_command = _count_oc
            CTL.put(1, "状态")
            CTL.drop_remove = True
            tick()                      # 回复已发出、移除没送到（记账 sent=True 压着 1）
            _n_sent = len(CTL.sent())
            _n_rem = len(CTL.removes())
            CTL.inbox_reply_raw = {"ok": False, "error": "管道一时没答上来"}
            c("N30d 回复已送出时取数失败：记账不作废、这一轮没发送、没再试移除",
              tick() is False and A._NOKEY_PENDING["id"] == 1 and _oc_n[0] == 1
              and len(CTL.sent()) == _n_sent and len(CTL.removes()) == _n_rem,
              (A._NOKEY_PENDING["id"], _oc_n[0], len(CTL.sent()), len(CTL.removes())))
            CTL.inbox_reply_raw = None
            CTL.drop_remove = False
            c("N30e 服务恢复后只补移除：不再回复、指令不再执行",
              tick() is True and _oc_n[0] == 1 and len(CTL.sent()) == _n_sent
              and CTL.removes()[-1]["body"].get("ids") == [1] and CTL.unacked_ids() == [],
              (_oc_n[0], len(CTL.sent()), CTL.removes()))
            # 没有记账时取数失败：什么都不做；恢复后照常处理（只执行一次）
            fresh()
            _oc_n[0] = 0
            A.owner_command = _count_oc
            CTL.put(1, "状态")
            CTL.inbox_reply_raw = [1, 2, 3]      # 回包不是字典
            c("N30f 没有记账时回包不是字典：安静返回、不发送", tick() is False and not CTL.sent())
            CTL.inbox_reply_raw = {"ok": True}
            c("N30g 没有记账时回包缺 items：安静返回、不发送", tick() is False and not CTL.sent())
            CTL.inbox_reply_raw = None
            c("N30h 服务恢复后照常处理（只执行一次）",
              tick() is True and _oc_n[0] == 1 and len(CTL.sent()) == 1, _oc_n[0])
        finally:
            A.owner_command = _oc0

    # N31 收尾移除前先对账（独立审查的应修项：消息管道重启后编号会重排，同号的可能是
    # 别人的新消息——不核对就盲移除，会静默丢掉一条无关消息）
    if not _need(c, "N31"):
        fresh()
        CTL.put(1, "状态")
        CTL.drop_remove = True
        tick()                          # 回复已发出、移除没送到（记账 sent=True 压着 1）
        with CTL.lock:                  # 模拟消息管道重启：收件箱与编号清零
            CTL.inbox = []
            CTL.acked_max = 0
        CTL.drop_remove = False
        CTL.put(1, "别人的新消息", sender=OTHER, chat_type="group")   # 重启后同号的另一条
        _n_sent = len(CTL.sent())
        _n_rem = len(CTL.removes())
        A._nokey_flush(DAEMON)
        _lg31 = lines_with("AGENT_OWNER_CMD_NOKEY_FLUSH")
        c("N31a 重启后同号的是别人的新消息：收尾不移除它（条目还在）、记账清了",
          CTL.unacked_ids() == [1] and A._NOKEY_PENDING["id"] is None,
          (CTL.unacked_ids(), A._NOKEY_PENDING["id"]))
        c("N31b 没有发出移除请求、没有再发送；日志标明「同号的另一条」、不打失败日志",
          len(CTL.removes()) == _n_rem and len(CTL.sent()) == _n_sent and len(_lg31) == 1
          and "msg_id=1" in _lg31[0] and "sent=1" in _lg31[0] and "other=1" in _lg31[0]
          and not lines_with("AGENT_NOKEY_FLUSH_FAIL"),
          (CTL.removes()[_n_rem:], _lg31, lines_with("AGENT_NOKEY_FLUSH_FAIL")))
        fresh()
        CTL.put(1, "状态")
        CTL.drop_remove = True
        tick()
        with CTL.lock:                  # 重启后没有新消息：记账那条确实不在了
            CTL.inbox = []
            CTL.acked_max = 0
        CTL.drop_remove = False
        _n_rem = len(CTL.removes())
        A._nokey_flush(DAEMON)
        _lg31 = lines_with("AGENT_OWNER_CMD_NOKEY_FLUSH")
        c("N31c 重启后窗口里没有它：收尾当作已经不在（不发移除请求、记账清了、日志带 gone=1）",
          len(CTL.removes()) == _n_rem and A._NOKEY_PENDING["id"] is None
          and len(_lg31) == 1 and "gone=1" in _lg31[0]
          and not lines_with("AGENT_NOKEY_FLUSH_FAIL"),
          (len(CTL.removes()), A._NOKEY_PENDING["id"], _lg31))
        fresh()
        CTL.put(1, "状态")
        CTL.drop_send = True
        tick()                          # 执行一次、发送失败（记账 sent=False 压着 1）
        with CTL.lock:
            CTL.inbox = []
            CTL.acked_max = 0
        CTL.drop_send = False
        CTL.put(1, "别人的新消息", sender=OTHER, chat_type="group")
        _n_sent = len(CTL.sent())
        A._nokey_flush(DAEMON)
        _lg31 = lines_with("AGENT_OWNER_CMD_NOKEY_FLUSH")
        c("N31d 回复还没送出时重启、同号的是别人的新消息：收尾补发一次给主人、不移除它、记账清了",
          len(CTL.sent()) == _n_sent + 1 and CTL.unacked_ids() == [1]
          and A._NOKEY_PENDING["id"] is None
          and str(CTL.sent()[-1]["body"].get("chat_id")) == OWNER
          and len(_lg31) == 1 and "sent=1" in _lg31[0] and "other=1" in _lg31[0],
          (len(CTL.sent()), CTL.unacked_ids(), _lg31))
        for _tag, _raw, _drop in (("回包不是 ok", {"ok": False, "error": "管道一时没答上来"}, False),
                                  ("断连", None, True)):
            fresh()                      # 两种形态各起各的现场
            CTL.put(1, "状态")
            CTL.drop_remove = True
            tick()                       # 回复已发出、移除没送到（记账 sent=True 压着 1）
            _n_rem = len(CTL.removes())
            CTL.inbox_reply_raw = _raw
            CTL.drop_inbox = _drop
            A._nokey_flush(DAEMON)
            c("N31e[%s] 收尾时取数失败：不盲移除（没有移除请求）、记账留着、记一行失败日志"
              % _tag,
              len(CTL.removes()) == _n_rem and A._NOKEY_PENDING["id"] == 1
              and CTL.unacked_ids() == [1]
              and len(lines_with("AGENT_NOKEY_FLUSH_FAIL")) == 1
              and not lines_with("AGENT_OWNER_CMD_NOKEY_FLUSH"),
              (len(CTL.removes()), A._NOKEY_PENDING["id"],
               lines_with("AGENT_NOKEY_FLUSH_FAIL")))
        fresh()
        CTL.put(1, "状态")
        CTL.drop_remove = True
        tick()
        CTL.drop_remove = False
        _n_sent = len(CTL.sent())
        _n_rem = len(CTL.removes())
        A._nokey_flush(DAEMON)
        _lg31 = lines_with("AGENT_OWNER_CMD_NOKEY_FLUSH")
        c("N31f 记账那条还在、是同一条：收尾按条移除它（只移除这一条、不再发送、记账清了）",
          len(CTL.removes()) == _n_rem + 1 and CTL.removes()[-1]["body"].get("ids") == [1]
          and len(CTL.sent()) == _n_sent and CTL.unacked_ids() == []
          and A._NOKEY_PENDING["id"] is None and len(_lg31) == 1
          and "gone=" not in _lg31[0] and "other=" not in _lg31[0],
          (CTL.removes()[_n_rem:], _lg31))


# ================================================================ N11 源码
FAST_LANE_PINS = [
    'if owner and msg["chat_type"] == "private" \\\n'
    '                and feature_enabled("remote_control_enabled"):',
    "                daemon.ack([msg[\"id\"]])\n"
    "                RT.count_processed()\n"
    "                out(\"AGENT_OWNER_CMD msg_id=%s chat=private/%s cmd=%.30s\"",
]


def t_source(c):
    src = _src("qq_bot_agent.py")
    for i, pin in enumerate(FAST_LANE_PINS):
        c("N11%c 限额快速通道那一段的源码没有变（钉住第 %d 段）" % (chr(97 + i), i + 1),
          pin in src)
    c("N11c 等待分支那行日志含「内置指令可用」",
      "AGENT_WAIT missing api key — 等待在控制台配置 API Key（进程保持在线），内置指令可用" in src)
    m = re.search(r"_admin_up = True\n(.*?)\n    RT\.reload_chain\(\)", src, re.S)
    loop = m.group(1) if m else ""
    c("N11d 等待分支的循环每轮先看密钥、再调一轮处理、一轮 1.5 秒",
      "while True:" in loop and "time.sleep(1.5)" in loop
      and "if any_key_usable():" in loop and "break" in loop
      and loop.count("_nokey_owner_tick(daemon)") == 1
      and loop.index("if any_key_usable():") < loop.index("_nokey_owner_tick(daemon)"))
    c("N11e 等待分支里对那一轮的处理包在 try 里（出错不许让进程退出）",
      re.search(r"try:\n\s+_nokey_owner_tick\(daemon\)\n\s+except Exception as e:\n"
                r'\s+_nokey_fail\("tick", e\)', loop) is not None, loop[:200])
    if _need(c, "N11"):
        return
    import inspect
    fsrc = inspect.getsource(A._nokey_owner_tick)
    c("N11f 扫整个窗口、一轮至多处理一条（处理完一条就返回）",
      "for msg in items:" in fsrc and fsrc.count("return True") == 1
      and "continue" in fsrc,
      (fsrc.count("return True"), "for msg in items:" in fsrc))
    c("N11g 完成判定用按条移除；这一轮、放弃、收尾三处都不再碰水位 ack",
      "daemon.inbox_remove([mid])" in fsrc
      and "daemon.ack(" not in fsrc
      and "daemon.ack(" not in inspect.getsource(A._nokey_giveup)
      and "daemon.ack(" not in inspect.getsource(A._nokey_flush))
    c("N11h 指令执行后先记账再去发送（发送失败时下一轮只补发送、不重复执行）",
      fsrc.index("pend.update(id=mid, key=mkey") < fsrc.index('daemon.send("private"'))
    c("N11i 记账同时认编号与「会话＋原文」（管道重启后编号会重排）",
      "_nokey_msg_key(msg)" in fsrc and '_nokey_msg_key(_pm) != pend["key"]' in fsrc)
    c("N11j 取收件箱带 triggered=1（与正常循环同一个接口）",
      '"GET", "/inbox?triggered=1&limit=20"' in src)
    c("N11k 记账对账发生在「窗口为空就返回」之前（空窗口也对账）",
      fsrc.index("if not items:") > fsrc.index("_nokey_pending_clear()")
      and fsrc.index("if not items:") > fsrc.index("_pm is None"))
    if not hasattr(A.DaemonClient, "inbox_triggered_or_none"):
        c("N11l 旧代码没有分得清「真的空」与「没取到」的取法", False)
        c("N11m 旧代码的收尾移除前不核对", False)
        return
    c("N11l 等待分支用的是分得清「真的空」与「没取到」的取法（同样带 triggered=1），"
      "「没取到就返回」在对账之前",
      "daemon.inbox_triggered_or_none()" in fsrc and "if items is None:" in fsrc
      and fsrc.index("if items is None:") < fsrc.index("_pm is None")
      and "/inbox?triggered=1&limit=20"
      in inspect.getsource(A.DaemonClient.inbox_triggered_or_none))
    f29s = inspect.getsource(A._nokey_flush).split('"""', 2)[2]   # 去掉 docstring
    c("N11m 收尾移除前先核对记账那条还在窗口里且会话＋原文一致（核对在移除之前）",
      '_nokey_msg_key(_pm) != pend["key"]' in f29s
      and f29s.index('_nokey_msg_key(_pm) != pend["key"]') < f29s.index("daemon.inbox_remove(["),
      f29s[:200])
    c("N11n 正常循环用的 inbox_triggered 一个字没变（等待分支另用分得清失败的取法）",
      '    def inbox_triggered(self):\n'
      '        r = self._request("GET", "/inbox?triggered=1&limit=20")\n'
      '        return r.get("items", []) if r.get("ok") else []\n' in src
      and "    def inbox_triggered_or_none(self):\n" in src)


# ================================================================ N12 页面
def t_page(c):
    page = page_script()
    c("N12a 提示卡的说明文字里有 WP-28 那一句（恰好一次）", page.count(SENTENCE) == 1,
      page.count(SENTENCE))
    c("N12a2 主人号没填时的补句在页面脚本里（恰好一次）", page.count(OWNER_HINT) == 1,
      page.count(OWNER_HINT))
    i = page.find("const keyWarn=")
    j = page.find(":'';", i)
    card = page[i:j] if i >= 0 and j > i else ""
    c("N12b 那一句加在说明文字的末尾、后面紧跟「主人号没填才出现」的条件补句",
      (SENTENCE + "'\n  +(String(c.owner_qq||'').trim()?'':'" + OWNER_HINT
       + "')+'</div>'") in card, card[-200:])
    c("N12c 其余文字与结构没动（卡片仍是「还差最后一步」那张、仍只有「去填 Key」一个按钮）",
        "还差最后一步：AI 大脑还没有 API Key" in card and card.count("<button") == 1
        and "不会说话（agent 会一直在线等待，不会算启动失败）" in card)
    # node：真把这张卡渲染出来（主人号没填 / 已填两种情形）
    _pre = ("function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;')"
            ".replace(/>/g,'&gt;').replace(/\"/g,'&quot;');}\n"
            "const hasKey=false;\n")
    js = (_pre + "const c={bot_qq:'100000001',owner_qq:''};\n"
          + page[i:j + len(":'';")] + "\n"
          "console.log(JSON.stringify({has: keyWarn.indexOf(%s)>=0, "
          "hint: keyWarn.indexOf(%s)>=0, len: keyWarn.length}));\n"
          % (json.dumps(SENTENCE, ensure_ascii=False),
             json.dumps(OWNER_HINT, ensure_ascii=False)))
    rr = run_node(js)
    c("N12d 主人号没填：node 渲染出来的卡片含那一句、也含补句",
      bool(rr) and rr.get("has") is True and rr.get("hint") is True
      and rr.get("len", 0) > 200, rr)
    js2 = (_pre + "const c={bot_qq:'100000001',owner_qq:'100000002'};\n"
           + page[i:j + len(":'';")] + "\n"
           "console.log(JSON.stringify({has: keyWarn.indexOf(%s)>=0, "
           "hint: keyWarn.indexOf(%s)>=0}));\n"
           % (json.dumps(SENTENCE, ensure_ascii=False),
              json.dumps(OWNER_HINT, ensure_ascii=False)))
    rr2 = run_node(js2)
    c("N12e 主人号已填：补句不出现（那一句仍在）",
      bool(rr2) and rr2.get("has") is True and rr2.get("hint") is False, rr2)
    if args.base:
        try:
            # WP-36：基线（搬移前形态）没有 assets/ui-page.js，ui_source 原样返回
            bsrc = _ui_page.ui_source(args.base)
        except OSError as e:
            c("N12f 读不到基线页面", False, repr(e))
            return
        bm = re.search(r"<script>(.*)</script>", bsrc, re.S)
        bpage = bm.group(1) if bm else ""
        _ins = (SENTENCE + "'\n  +(String(c.owner_qq||'').trim()?'':'" + OWNER_HINT
                + "')+'</div>'")
        back = (page.replace(_ins, SENTENCE + "</div>'")
                .replace("（主人本人的私聊不受这个开关限制）", "")
                .replace("（主人除外）", ""))
        c("N12f 把三处新增还原之后与基线页面逐字节相同", back == bpage,
          "" if back == bpage else "有差异")


def run_node(js_text):
    """跑一小段 JS（照 _smoke_plugin_page_dispatch.py 的 run_node 做法：落到一次性
    临时文件再跑）；node 不在或出错回 None。"""
    import shutil as _sh
    node = _sh.which("node")
    if not node:
        return None
    p = os.path.join(_TMP, "_nokey_page_check.js")
    with io.open(p, "w", encoding="utf-8") as f:
        f.write(js_text)
    try:
        r = subprocess.run([node, p], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60,
                           env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        return json.loads((r.stdout or "").strip().splitlines()[-1])
    except Exception:
        return None
    finally:
        try:
            os.remove(p)
        except OSError:
            pass


# ================================================================ N15 隔离自证
def t_safety(c):
    c("N15a 临时配置里四个端口都不是生产端口",
      not (set(CFG_PORTS.values()) & set(_PROD_PORTS)), CFG_PORTS)
    cfg = C.load_app_config()
    c("N15b 生效的配置里 daemon_port / ui_port / agent_admin_port / 协议端口就是现取的那四个",
      all(int(cfg.get(k) or -1) == v for k, v in CFG_PORTS.items()),
      {k: cfg.get(k) for k in CFG_PORTS})
    c("N15c 用的客户端连的是假服务（不是生产端口）", DAEMON.port == _srv_port
      and _srv_port not in _PROD_PORTS)
    c("N15d 数据目录不在生产目录下",
      ".zcode-qq-bot" not in _DATA_ABS and "qq-bot-local" not in _DATA_ABS)


CASES = [t_behaviour, t_source, t_page, t_safety]


def run_suite():
    results = []

    def chk(name, cond, extra=""):
        results.append((name, bool(cond), str(extra)))

    env_clear_all()
    try:
        for fn in CASES:
            try:
                fn(chk)
            except Exception as e:  # 单个用例崩了不拖垮整套
                chk("%s 用例执行抛异常" % fn.__name__, False, repr(e)[:300])
    finally:
        env_restore()
    return results


def run_child(scripts_dir, timeout=300):
    r = subprocess.run([sys.executable, os.path.abspath(__file__),
                        "--scripts", scripts_dir],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout, env=os.environ.copy())
    passes, fails = 0, []
    for ln in (r.stdout or "").splitlines():
        if ln.startswith("PASS "):
            passes += 1
        elif ln.startswith("FAIL "):
            fails.append(ln[5:])
    return passes, fails, (r.stdout or ""), (r.stderr or "")


# ---------------------------------------------------------------- 变异
MUTATIONS = {
    # M1（WP-30 重定）：主路径的按条移除换回水位 ack
    "M1": {"files": [("qq_bot_agent.py",
                      "        try:\n"
                      "            r = daemon.inbox_remove([mid])\n"
                      "        except Exception as e:\n"
                      "            _nokey_fail(\"ack\", e)\n"
                      "            return False\n"
                      "        ok_r, gone_r = _nokey_remove_done(r, mid)\n",
                      "        try:\n"
                      "            r = daemon.ack([mid])  # MUT M1\n"
                      "        except Exception as e:\n"
                      "            _nokey_fail(\"ack\", e)\n"
                      "            return False\n"
                      "        ok_r, gone_r = _nokey_remove_done(r, mid)\n")],
           "expect": ["N20"]},
    "M2": {"files": [("qq_bot_agent.py",
                      '                    or not feature_enabled("remote_control_enabled"):\n',
                      '                    or False:\n')],
           "expect": ["N4"]},
    "M3": {"files": [("qq_bot_agent.py",
                      '            except Exception as e:\n'
                      '                _nokey_fail("send", e)\n'
                      '                return _nokey_bump(daemon, mid, msg, "send")\n',
                      '            except Exception as e:\n'
                      '                _nokey_fail("send", e)\n'
                      '                return _nokey_giveup(daemon, mid, msg, "send")  # MUT M3\n')],
           "expect": ["N9a"]},
    "M4": {"files": [("qq_bot_agent.py",
                      '    except Exception as e:\n'
                      '        _nokey_fail("inbox", e)\n'
                      '        return False\n',
                      '    except Exception as e:\n'
                      '        return False  # MUT M4\n')],
           "expect": ["N8b"]},
    "M5": {"files": [("qq_bot_agent.py",
                      '            if not handled or not isinstance(reply, str) or not reply.strip():\n'
                      '                # 没命中或回复空白：不处理、不移除、不记账——留在收件箱里，\n'
                      '                # 密钥配好后由正常循环照旧处理\n'
                      '                continue\n',
                      '            if not handled or not isinstance(reply, str) or not reply.strip():\n'
                      '                daemon.inbox_remove([mid])  # MUT M5\n'
                      '                return True\n')],
           "expect": ["N5"]},
    "M6": {"files": [("qq_bot_agent.py",
                      "        while True:\n            time.sleep(1.5)\n            if any_key_usable():\n",
                      "        while True:\n            time.sleep(3)\n            if any_key_usable():\n")],
           "expect": ["N11d"]},
    "M7": {"files": [("qq_bot_agent.py",
                      "        if not pend[\"sent\"]:\n",
                      "        if True:  # MUT M7\n")],
           "expect": ["N13b"]},
    "M8": {"files": [("qq_bot_agent.py",
                      "    if now - _NOKEY_FAIL_LOG_AT[kind] < 60:\n        return\n",
                      "    if False:\n        return\n")],
           "expect": ["N8c"]},
    "M9": {"files": [("qq_bot_agent.py",
                      "            if not is_owner(msg) or msg.get(\"chat_type\") != \"private\" \\\n",
                      "            if False or msg.get(\"chat_type\") != \"private\" \\\n")],
           "expect": ["N6"]},
    # M10（WP-30 重定；修订后指等待分支专用的那个取法）：取收件箱不带 triggered=1
    #（非触发条目也进窗口）——由钉接口参数的 N11l 抓；N3d 不再红（扫整个窗口之后
    # 非触发条目本来就不挡路）。正常循环用的 inbox_triggered 另由 N11n 整段钉住
    "M10": {"files": [("qq_bot_agent.py",
                       '        r = self._request("GET", "/inbox?triggered=1&limit=20")\n'
                       '        if not isinstance(r, dict) or not r.get("ok"):\n',
                       '        r = self._request("GET", "/inbox?limit=20")  # MUT M10\n'
                       '        if not isinstance(r, dict) or not r.get("ok"):\n')],
            "expect": ["N11l"]},
    # M11（WP-30 重定）：执行完指令不记账就去发送
    "M11": {"files": [("qq_bot_agent.py",
                       "            pend.update(id=mid, key=mkey, chat=msg.get(\"chat_id\"),\n"
                       "                        reply=reply, sent=False, tries=0)\n",
                       "            pass  # MUT M11\n")],
            "expect": ["N1a", "N1d"]},
    # M12（WP-30 重定）：放弃路径的移除被拒也当成功
    "M12": {"files": [("qq_bot_agent.py",
                       "    ok_r, gone_r = _nokey_remove_done(r, mid)\n"
                       "    if not ok_r:\n"
                       "        _nokey_fail(\"ack\", gone_r)\n"
                       "        return False\n"
                       "    _nokey_pending_clear()\n"
                       "    out(\"AGENT_OWNER_CMD_NOKEY_GIVEUP msg_id=%s why=%s cmd=%.30s\"\n",
                       "    ok_r, gone_r = _nokey_remove_done(r, mid)\n"
                       "    if False:  # MUT M12\n"
                       "        _nokey_fail(\"ack\", gone_r)\n"
                       "        return False\n"
                       "    _nokey_pending_clear()\n"
                       "    out(\"AGENT_OWNER_CMD_NOKEY_GIVEUP msg_id=%s why=%s cmd=%.30s\"\n")],
            "expect": ["N18d"]},
    "M13": {"files": [("qq_bot_agent.py",
                       '        if _pm is None or _nokey_msg_key(_pm) != pend["key"]:\n',
                       '        if _pm is None:  # MUT M13\n')],
            "expect": ["N19a"]},
    "M14": {"files": [("qq_bot_agent.py",
                       '                # 指令自己出错了：与限额快速通道的口径一致——只执行这一次，移除掉\n'
                       '                _nokey_fail("cmd", e)\n'
                       '                return _nokey_giveup(daemon, mid, msg, "cmd")\n',
                       '                # 指令自己出错了：与限额快速通道的口径一致——只执行这一次，移除掉\n'
                       '                _nokey_fail("cmd", e)\n'
                       '                return False  # MUT M14\n')],
            "expect": ["N9g"]},
    "M15": {"files": [("qq_bot_agent.py",
                       '        elif pend["tries"] >= _NOKEY_MAX_TRIES:\n'
                       '            return _nokey_giveup(daemon, mid, msg, "tries")\n',
                       '        elif False:  # MUT M15\n'
                       '            return _nokey_giveup(daemon, mid, msg, "tries")\n')],
            "expect": ["N18e"]},
    "M16": {"files": [("qq_bot_agent.py",
                       "    if now - _NOKEY_FAIL_LOG_AT[kind] < 60:\n        return\n",
                       "    if now - _NOKEY_FAIL_LOG_AT[kind] < 3600:  # MUT M16\n        return\n")],
            "expect": ["N8c2"]},
    # ---- WP-30 新增 ----
    # M17：移除回包 ok:false 也当成完成（原先写成 `if False:` 是等价变异——后面的
    # 「两处都不在 → 没完成」照样把它拦下，2026-12-17 主会话跑变异时查出并改写）
    "M17": {"files": [("qq_bot_agent.py",
                       "    if not isinstance(r, dict) or not r.get(\"ok\", True):\n"
                       "        return False, ((r.get(\"error\") if isinstance(r, dict) else None)\n"
                       "                       or \"ok:false\")\n",
                       "    if not isinstance(r, dict) or not r.get(\"ok\", True):\n"
                       "        return True, False  # MUT M17\n")],
            "expect": ["N17a"]},
    "M18": {"files": [("qq_bot_agent.py",
                       "            _nokey_fail(\"ack\", gone_r)\n"
                       "            return False\n"
                       "        _nokey_pending_clear()\n"
                       "        RT.count_processed()\n",
                       "            _nokey_fail(\"ack\", gone_r)\n"
                       "            return False\n"
                       "        if gone_r:  # MUT M18\n"
                       "            daemon.send(\"private\", msg.get(\"chat_id\"), [pend[\"reply\"]])\n"
                       "        _nokey_pending_clear()\n"
                       "        RT.count_processed()\n")],
            "expect": ["N22b"]},
    "M19": {"files": [("qq_bot_agent.py",
                       '               str(msg.get("text") or "")))\n        return True\n',
                       '               str(msg.get("text") or "")))\n        continue  # MUT M19\n')],
            "expect": ["N24a"]},
    "M20": {"files": [("qq_bot_agent.py",
                       '    if pend["id"] is not None:\n        _pm = next(',
                       '    if False:  # MUT M20\n        _pm = next(')],
            "expect": ["N26a"]},
    "M21": {"files": [("qq_bot_agent.py",
                       '    if mid in (r.get("missing") or []):\n        return True, True\n',
                       '    if mid in (r.get("missing") or []):\n'
                       '        return False, "回包里没有这一条"  # MUT M21\n')],
            "expect": ["N22a"]},
    "M22": {"files": [("qq_bot_agent.py",
                       '    pend = _NOKEY_PENDING\n    if pend["id"] is None:\n        return\n'
                       '    sent = 1 if pend["sent"] else 0\n',
                       '    pend = _NOKEY_PENDING\n    if pend["id"] is None:\n        return\n'
                       '    owner_command({"id": 0, "chat_type": "private",\n'
                       '                   "chat_id": pend["chat"], "sender_id": pend["chat"],\n'
                       '                   "text": "状态"}, daemon)  # MUT M22\n'
                       '    sent = 1 if pend["sent"] else 0\n')],
            "expect": ["N28d"]},
    "M23": {"files": [("qq_bot_agent.py",
                       "                try:\n"
                       "                    _nokey_flush(daemon)\n"
                       "                except Exception as e:\n"
                       '                    _nokey_fail("tick", e)\n'
                       '                out("AGENT_READY api key configured")\n',
                       '                out("AGENT_READY api key configured")  # MUT M23\n')],
            "expect": ["N29a"]},
    # ---- WP-30 修订（独立审查的应修 R1 / R2）----
    # M24：等待分支又用回分不清「真的空」与「没取到」的取法
    "M24": {"files": [("qq_bot_agent.py",
                       "        items = daemon.inbox_triggered_or_none()\n"
                       "    except Exception as e:\n"
                       "        _nokey_fail(\"inbox\", e)\n",
                       "        items = daemon.inbox_triggered()  # MUT M24\n"
                       "    except Exception as e:\n"
                       "        _nokey_fail(\"inbox\", e)\n")],
            "expect": ["N30a"]},
    # M25：没取到仍折成空表
    "M25": {"files": [("qq_bot_agent.py",
                       "        if not isinstance(r, dict) or not r.get(\"ok\"):\n"
                       "            return None\n",
                       "        if not isinstance(r, dict) or not r.get(\"ok\"):\n"
                       "            return []  # MUT M25\n")],
            "expect": ["N30a"]},
    # M26：回包缺 items 当成真的空
    "M26": {"files": [("qq_bot_agent.py",
                       "        items = r.get(\"items\")\n"
                       "        return items if isinstance(items, list) else None\n",
                       "        return r.get(\"items\", [])  # MUT M26\n")],
            "expect": ["N30a"]},
    # M27：收尾里「记账那条不在窗口里 → 当已经不在（日志 gone=1）」这一支失效——落进下一支、
    # 日志变成 other=1（仍不发移除请求）；由钉 gone=1 的 N31c 抓
    "M27": {"files": [("qq_bot_agent.py",
                       "    if _pm is None:\n"
                       "        mark = \" gone=1\"",
                       "    if False:  # MUT M27\n"
                       "        mark = \" gone=1\"")],
            "expect": ["N31c"]},
    # M28：收尾取数失败时不保留记账、把记账清掉（条目可能还在，正常循环会再执行一次）
    "M28": {"files": [("qq_bot_agent.py",
                       "        out(\"AGENT_NOKEY_FLUSH_FAIL msg_id=%s 收件箱没取到\" % (pend[\"id\"],))\n"
                       "        return\n",
                       "        _nokey_pending_clear()  # MUT M28\n"
                       "        return\n")],
            "expect": ["N31e"]},
    # M29：收尾核对只看编号、不看会话＋原文（同号的另一条消息照样移除）
    "M29": {"files": [("qq_bot_agent.py",
                       "    elif _nokey_msg_key(_pm) != pend[\"key\"]:\n",
                       "    elif False:  # MUT M29\n")],
            "expect": ["N31a"]},
}


def main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 M1..M29）" % args.mutate)
            return 2
        dst = os.path.join(_TMP, "mut_%s" % args.mutate)
        shutil.copytree(SCRIPTS, dst, ignore=shutil.ignore_patterns("__pycache__"))
        # WP-36：副本目录旁摆一份 assets/ui-page.js，子进程 page_script()
        # 经 _ui_page.ui_source(副本目录) 还能把页面脚本拼回来
        _mut_assets = os.path.join(_TMP, "assets")
        os.makedirs(_mut_assets, exist_ok=True)
        shutil.copyfile(os.path.join(REPO, "plugins", "qq-bot", "assets", "ui-page.js"),
                        os.path.join(_mut_assets, "ui-page.js"))
        for fname, old, new in mut["files"]:
            p = os.path.join(dst, fname)
            with io.open(p, "r", encoding="utf-8") as f:
                s = f.read().replace("\r\n", "\n")
            n = s.count(old)
            if n != 1:
                print("FAIL 变异%s 应用失败：锚点在 %s 里出现 %d 次（要求恰好 1 次）"
                      % (args.mutate, fname, n))
                return 2
            s = s.replace(old, new, 1)
            with io.open(p, "w", encoding="utf-8", newline="") as f:
                f.write(s)
            import ast as _ast
            try:
                _ast.parse(s, filename=fname)
            except SyntaxError as ex:
                print("FAIL 变异%s 应用后语法不通：%s 第 %s 行 %s"
                      % (args.mutate, fname, ex.lineno, ex.msg))
                return 2
        try:
            passes, fails, _out, err = run_child(dst)
        except subprocess.TimeoutExpired:
            print("FAIL 变异%s 子进程超时" % args.mutate)
            return 2
        if not passes and not fails:
            print("FAIL 变异%s 子进程没产出断言行：%s" % (args.mutate, err[-300:]))
            return 2
        red_ids = {f.split(" ", 1)[0] for f in fails}
        caught = [e for e in mut["expect"] if any(x == e or x.startswith(e)
                                                   for x in red_ids)]
        missed = [e for e in mut["expect"] if e not in caught]
        print("REDLIST 变异%s：%s" % (args.mutate, "；".join(fails)[:600]))
        if missed:
            print("FAIL 变异%s 逃逸：%s（红条数=%d）"
                  % (args.mutate, "，".join(missed), len(fails)))
            return 1
        print("PASS 变异%s 被捕获（%s）；红条数=%d"
              % (args.mutate, "，".join(caught), len(fails)))
        return 0

    results = run_suite()
    passed, fails = 0, []
    for name, cond, extra in results:
        print(("PASS " if cond else "FAIL ") + name
              + ((" | " + extra[:200]) if (extra and not cond) else ""))
        if cond:
            passed += 1
        else:
            fails.append(name)
    if args.base:
        try:
            bpass, bfails, _bout, berr = run_child(args.base)
        except subprocess.TimeoutExpired:
            print("FAIL 基线子进程超时")
            bpass, bfails = 0, ["基线子进程超时"]
        if not bpass and not bfails:
            print("FAIL 基线子进程没产出断言行：%s" % berr[-300:])
            bfails = ["基线子进程没产出断言行"]
        for f in bfails:
            print("FAIL[base] %.200s" % f)
        print("SUMMARY 基线(旧代码)：红 %d 条 / 共 %d 条；新代码：PASS %d / FAIL %d"
              % (len(bfails), len(bfails) + bpass, passed, len(fails)))
    else:
        print("SUMMARY PASS %d / FAIL %d" % (passed, len(fails)))
    return 0 if not fails else 1


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        env_restore()
        # 收尾：先把 import 时挂上的文件句柄关掉（usage_log 的 FileHandler 不关，
        # rmtree 删不动 usage_log.jsonl）
        import logging as _logging
        for _lg in [_logging.getLogger()] + list(
                _logging.Logger.manager.loggerDict.values()):
            for _h in list(getattr(_lg, "handlers", []) or []):
                try:
                    _h.close()
                except Exception:
                    pass
                try:
                    _lg.removeHandler(_h)
                except Exception:
                    pass
        _srv.shutdown()
        _srv.server_close()
        _ui_srv.shutdown()
        _ui_srv.server_close()
        shutil.rmtree(_TMP, ignore_errors=True)
    sys.exit(code)
