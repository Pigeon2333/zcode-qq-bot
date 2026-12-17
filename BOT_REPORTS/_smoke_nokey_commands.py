# -*- coding: utf-8 -*-
"""WP-28 冒烟：没密钥时内置指令可用（等待分支里处理主人的内置指令并正确确认）。

用法：
  python BOT_REPORTS/_smoke_nokey_commands.py
      对被测 scripts 目录（--scripts，缺省仓库当前版）跑 N1..N14 全部断言。
  python BOT_REPORTS/_smoke_nokey_commands.py --base <基线 scripts 目录>
      先在本进程对被测版跑一遍，再在子进程里对基线副本跑一遍，打印两边红绿
      （RED→GREEN：新能力断言对基线是红的、不变量断言两边都绿）。
  python BOT_REPORTS/_smoke_nokey_commands.py --mutate M1..M16
      在被测目录的临时副本上用「全文唯一精确文本片段替换」改坏一处实现再跑，
      预期名单里的断言 id 必须全红（变异被抓住）才算 PASS。

全部离线：不跑 main()（它会进死循环并起管理接口），直接调 _nokey_owner_tick()；
daemon 用真的 DaemonClient 连到本进程里起在 127.0.0.1 现取空闲端口上的假控制服务
（实现 /inbox、/send、/ack、/status、/quiet，记录收到的每一个请求；可以按用例让它
断连、回坏包）。断言落在「实际发给假服务的请求」上——发了什么、确认了哪个编号。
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
ap.add_argument("--mutate", default="", help="M1..M16：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

SCRIPTS = os.path.abspath(args.scripts)
sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_bot_agent as A  # noqa: E402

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
        self.send_reply = {"ok": True, "queued": 1}
        self.send_reply_raw = None   # 给了就原样回（测「回包不是字典」）
        self.inbox_reply_raw = None  # 给了就原样回（测「返回不是列表」）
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

    def unacked_ids(self):
        with self.lock:
            return [m["id"] for m in self.inbox if m["id"] > self.acked_max]


CTL = FakeCtl()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _reply(self, obj):
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(200)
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
                self._reply(CTL.inbox_reply_raw)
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
        CTL.send_reply = {"ok": True, "queued": 1}
        CTL.send_reply_raw = None
        CTL.inbox_reply_raw = None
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
    src = _src("qq_admin_ui.py")
    m = re.search(r"<script>(.*)</script>", src, re.S)
    return m.group(1) if m else ""


SENTENCE = "主人现在就可以在私聊里发「帮助」查看不需要模型的内置指令。"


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
    c("N1d 确认的编号正是这一条（只确认了 1）",
      len(CTL.acks()) == 1 and CTL.acks()[0]["body"].get("ids") == [1], CTL.acks())
    c("N1e 已处理计数 +1（与限额快速通道一样）", A.RT.processed == p0 + 1,
      (p0, A.RT.processed))
    lg = lines_with("AGENT_OWNER_CMD_NOKEY")
    c("N1f 打了一行 AGENT_OWNER_CMD_NOKEY（带编号、不带完整正文）",
      len(lg) == 1 and "msg_id=1" in lg[0] and "chat=private/%s" % OWNER in lg[0]
      and "cmd=状态" in lg[0], lg)
    c("N1g 收件箱里不再有未确认条目", CTL.unacked_ids() == [], CTL.unacked_ids())
    c("N1h 顺序是先发送后确认", [r["path"] for r in CTL.records if r["path"] in ("/send", "/ack")]
      == ["/send", "/ack"], [r["path"] for r in CTL.records])

    # N2 后面压着一条非主人的触发消息
    fresh()
    CTL.put(1, "状态")
    CTL.put(2, "有人在群里说话", sender=OTHER, chat_type="group", triggered=True)
    tick()
    c("N2 后面的非主人触发消息没被确认、没被发送、还留在收件箱",
      CTL.unacked_ids() == [2] and len(CTL.sent()) == 1, CTL.unacked_ids())

    # N3 水位安全
    fresh()
    CTL.put(1, "有人在群里说话", sender=OTHER, chat_type="group", triggered=True)
    CTL.put(2, "状态")
    c("N3a 主人指令前面压着更小编号的触发条目：本轮不处理", tick() is False)
    c("N3b 没有发送、没有确认、两条都还在",
      not CTL.sent() and not CTL.acks() and CTL.unacked_ids() == [1, 2],
      (len(CTL.sent()), CTL.acks()))
    with CTL.lock:
        CTL.acked_max = 1          # 前面那条被（模拟）确认
    c("N3c 前面那条确认之后，下一轮才处理主人指令", tick() is True
      and CTL.acks() and CTL.acks()[0]["body"].get("ids") == [2], CTL.acks())
    fresh()
    CTL.put(1, "没触发的一条", triggered=False)
    CTL.put(2, "状态")
    c("N3d 前面只有更小编号的非触发条目时不挡路：照常处理并确认 2",
      tick() is True and CTL.acks() and CTL.acks()[0]["body"].get("ids") == [2],
      CTL.acks())

    # N4 遥控开关关着
    fresh()
    CTL.put(1, "状态")
    write_reply_config({"remote_control_enabled": False})
    c("N4 remote_control_enabled 关着：不处理、不确认、不发送",
      tick() is False and not CTL.acks() and not CTL.sent()
      and CTL.unacked_ids() == [1], CTL.unacked_ids())

    # N5 不是内置指令
    fresh()
    CTL.put(1, "今天天气真好")
    c("N5 主人发了一句不是内置指令的话：不确认、不发送",
      tick() is False and not CTL.acks() and not CTL.sent()
      and CTL.unacked_ids() == [1], CTL.unacked_ids())

    # N6 非主人的私聊触发消息
    fresh()
    CTL.put(1, "状态", sender=OTHER)
    c("N6 非主人的私聊触发消息：不处理",
      tick() is False and not CTL.acks() and not CTL.sent(), CTL.unacked_ids())

    # N7 群里的主人消息
    fresh()
    CTL.put(1, "状态", chat_type="group")
    c("N7 群里的主人消息：不处理",
      tick() is False and not CTL.acks() and not CTL.sent(), CTL.unacked_ids())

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
    c("N8e 服务恢复后下一轮照常处理", tick() is True and CTL.acks()[0]["body"].get("ids") == [1])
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
    c("N9d 管道恢复（ok:true）：下一轮发送并确认", tick() is True
      and CTL.acks()[0]["body"].get("ids") == [1] and len(CTL.sent()) == 3, len(CTL.sent()))
    fresh()
    CTL.put(1, "状态")
    CTL.send_reply_raw = [1, 2, 3]       # 旧宿主可能只回真值（不是字典）
    c("N9e 回包不是字典：按成功处理（与限额快速通道的口径一致）", tick() is True
      and CTL.acks()[0]["body"].get("ids") == [1])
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
        c("N9g owner_command 自己抛异常：记 AGENT_OWNER_CMD_FAIL、只执行这一次就确认掉（打 GIVEUP）、不抛",
          tick() is False and _oc_calls[0] == 1
          and len(lines_with("AGENT_OWNER_CMD_FAIL")) == 1 and CTL.acks()
          and CTL.acks()[0]["body"].get("ids") == [1]
          and len(lines_with("AGENT_OWNER_CMD_NOKEY_GIVEUP")) == 1
          and CTL.unacked_ids() == [], (_oc_calls, CTL.acks()))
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

    # N13 回复发出去了但确认没送到：下一轮只补确认、不再回复
    fresh()
    p13 = A.RT.processed
    CTL.put(1, "状态")
    CTL.drop_ack = True
    c("N13a 确认抛异常：打 AGENT_OWNER_CMD_ACK_FAIL，回复只发了一次", tick() is False
      and len(CTL.sent()) == 1 and len(lines_with("AGENT_OWNER_CMD_ACK_FAIL")) == 1
      and CTL.unacked_ids() == [1] and A.RT.processed == p13, CTL.unacked_ids())
    CTL.drop_ack = False
    c("N13b 下一轮只补确认、不再回复一遍", tick() is True and len(CTL.sent()) == 1
      and len(CTL.acks()) == 2 and CTL.unacked_ids() == [], len(CTL.sent()))
    c("N13c 补确认成功的那一轮计入了已处理（只计一次）、「处理了一条」的日志只打在这一轮",
      A.RT.processed == p13 + 1 and len(lines_with("AGENT_OWNER_CMD_NOKEY ")) == 1
      and "msg_id=1" in lines_with("AGENT_OWNER_CMD_NOKEY ")[0])
    fresh()
    CTL.put(1, "状态")
    CTL.drop_ack = True
    tick()
    CTL.drop_ack = False
    with CTL.lock:
        CTL.acked_max = 5       # 那条已经被别的确认带出去了
    CTL.put(7, "帮助")
    c("N13d 要补确认的那条已经不在最前面：记账清掉，新指令照常回复并确认 7",
      tick() is True and len(CTL.sent()) == 2
      and CTL.acks()[-1]["body"].get("ids") == [7], CTL.acks())

    # N16 带本地副作用的指令只执行一次（独立审查的应修项）
    fresh()
    CTL.put(1, "定时 21:30 测试任务一条")
    CTL.drop_send = True
    c("N16a 带本地副作用的指令：发送失败时不确认", tick() is False and not CTL.acks()
      and CTL.unacked_ids() == [1])
    c("N16b 指令只执行了一次（定时任务文件里恰好一条）", cron_count() == 1, cron_count())
    tick()
    tick()
    c("N16c 重试的几轮只补发送、不再执行指令（任务还是一条、两轮各补发一次、共 3 次）",
      cron_count() == 1 and len(CTL.sent()) == 3, (cron_count(), len(CTL.sent())))
    CTL.drop_send = False
    c("N16d 管道恢复后发送并确认（任务仍然一条）",
      tick() is True and CTL.unacked_ids() == [] and cron_count() == 1
      and len(CTL.sent()) == 4, (cron_count(), len(CTL.sent())))

    # N17 确认被拒（回 ok:false）不算成功
    fresh()
    CTL.put(1, "状态")
    CTL.ack_reply = {"ok": False, "error": "管道拒绝了这次确认"}
    p1 = A.RT.processed
    c("N17a 确认回 ok:false 不算成功：不计已处理、回复只发一次、条目还在",
      tick() is False and A.RT.processed == p1 and len(CTL.sent()) == 1
      and CTL.unacked_ids() == [1], (A.RT.processed - p1, len(CTL.sent())))
    c("N17b 记了一行 AGENT_OWNER_CMD_ACK_FAIL", len(lines_with("AGENT_OWNER_CMD_ACK_FAIL")) == 1)
    CTL.ack_reply = {"ok": True}
    c("N17c 下一轮只补确认（不再回复）、这时才计入已处理",
      tick() is True and len(CTL.sent()) == 1 and A.RT.processed == p1 + 1
      and CTL.unacked_ids() == [], (len(CTL.sent()), A.RT.processed - p1))

    # N18 同一条连续失败到上限：确认掉、放弃（不把通道堵死）
    fresh()
    _max0 = A._NOKEY_MAX_TRIES
    A._NOKEY_MAX_TRIES = 3
    try:
        CTL.put(1, "状态")
        CTL.drop_send = True
        rr = [tick() for _ in range(3)]
        c("N18a 连续失败到上限：确认掉、不再重试（打 GIVEUP）、记账清空",
          rr == [False, False, False] and CTL.unacked_ids() == []
          and len(lines_with("AGENT_OWNER_CMD_NOKEY_GIVEUP")) == 1
          and A._NOKEY_PENDING["id"] is None, (rr, CTL.unacked_ids()))
        c("N18b 放弃的那条回复只尝试了 3 次、没有计入已处理",
          len(CTL.sent()) == 3 and not lines_with("AGENT_OWNER_CMD_NOKEY "))
        CTL.drop_send = False
        CTL.put(2, "帮助")
        c("N18c 之后的指令照常处理（通道没有被堵住）",
          tick() is True and CTL.acks()[-1]["body"].get("ids") == [2])
        fresh()
        CTL.put(1, "状态")
        CTL.drop_send = True
        CTL.ack_reply = {"ok": False, "error": "确认被拒"}
        rr = [tick() for _ in range(3)]
        c("N18d 到上限放弃时确认被拒：条目还在、回复只尝试了 3 次、记账留着",
          rr[-1] is False and CTL.unacked_ids() == [1] and len(CTL.sent()) == 3
          and A._NOKEY_PENDING["id"] == 1, (rr, CTL.unacked_ids(), len(CTL.sent())))
        CTL.ack_reply = {"ok": True}
        c("N18e 下一轮只再试确认（不再发送、不重复执行）、成功后记账清空、打 GIVEUP",
          tick() is False and len(CTL.sent()) == 3 and A._NOKEY_PENDING["id"] is None
          and CTL.unacked_ids() == []
          and len(lines_with("AGENT_OWNER_CMD_NOKEY_GIVEUP")) == 1,
          (len(CTL.sent()), CTL.unacked_ids(), lines_with("AGENT_OWNER_CMD_NOKEY_GIVEUP")))
    finally:
        A._NOKEY_MAX_TRIES = _max0

    # N19 记账只认「同号且同一条」消息（独立审查的可留项：管道重启后编号会重排）
    fresh()
    CTL.put(1, "状态")
    CTL.drop_ack = True
    tick()                                  # 回复已发出、确认没送到
    with CTL.lock:                          # 模拟消息管道重启：收件箱与编号清零
        CTL.inbox = []
        CTL.acked_max = 0
    CTL.drop_ack = False
    CTL.put(1, "帮助")                      # 重启后的新消息恰好同号、但不是同一条
    c("N19a 重启后同号的新消息不会被盲确认：当成新指令处理（再回复一次、确认的是它）",
      tick() is True and len(CTL.sent()) == 2
      and CTL.acks()[-1]["body"].get("ids") == [1], len(CTL.sent()))
    fresh()
    CTL.put(1, "状态")
    CTL.drop_ack = True
    tick()
    CTL.drop_ack = False
    c("N19b 同一条消息（同号同文）只补确认、不再回复",
      tick() is True and len(CTL.sent()) == 1)

    # N14 其它内置指令在没密钥时调得动（会去调消息管道管理接口的那一类）
    fresh()
    CTL.put(1, "帮助")
    c("N14a 「帮助」：回复里是主人指令清单、确认了", tick() is True
      and "状态" in str(CTL.sent()[0]["body"].get("texts")) and CTL.acks()[0]["body"].get("ids") == [1])
    fresh()
    CTL.put(1, "安静 5")
    c("N14b 「安静 5」：请求发到了假服务的 /quiet、回复了主人、确认了",
      tick() is True and any(r["path"] == "/quiet" for r in CTL.records)
      and len(CTL.sent()) == 1 and CTL.acks()[0]["body"].get("ids") == [1],
      [r["path"] for r in CTL.records])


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
    c("N11f 一轮处理只看返回列表的第一条（不遍历、不挑主人的）",
        "items[0]" in fsrc and "for " not in fsrc.split('"""', 2)[2])
    c("N11g 确认的是处理过的那一条的编号（不是整批）",
        "daemon.ack([mid])" in fsrc and "inbox_triggered" in fsrc)
    c("N11h 指令执行后先记账再去发送（发送失败时下一轮只补发送、不重复执行）",
      fsrc.index("pend.update(id=mid, key=mkey") < fsrc.index('daemon.send("private"'))
    c("N11i 记账同时认编号与「会话＋原文」（管道重启后编号会重排）",
      "_nokey_msg_key(msg)" in fsrc and 'pend["key"] != mkey' in fsrc)
    c("N11j 取收件箱带 triggered=1（与正常循环同一个接口）",
      '"GET", "/inbox?triggered=1&limit=20"' in src)


# ================================================================ N12 页面
def t_page(c):
    page = page_script()
    c("N12a 提示卡的说明文字里有新加的那一句（恰好一次）", page.count(SENTENCE) == 1,
      page.count(SENTENCE))
    i = page.find("const keyWarn=")
    j = page.find(":'';", i)
    card = page[i:j] if i >= 0 and j > i else ""
    c("N12b 那一句加在说明文字的末尾（说明段的收尾标签紧跟在它后面）",
      (SENTENCE + "</div>'") in card, card[-120:])
    c("N12c 其余文字与结构没动（卡片仍是「还差最后一步」那张、仍只有「去填 Key」一个按钮）",
        "还差最后一步：AI 大脑还没有 API Key" in card and card.count("<button") == 1
        and "不会说话（agent 会一直在线等待，不会算启动失败）" in card)
    # node：真把这张卡渲染出来
    js = ("function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;')"
          ".replace(/>/g,'&gt;').replace(/\"/g,'&quot;');}\n"
          "const c={bot_qq:'100000001'};\nconst hasKey=false;\n"
          + page[i:j + len(":'';")] + "\n"
          "console.log(JSON.stringify({has: keyWarn.indexOf(%s)>=0, "
          "len: keyWarn.length}));\n" % json.dumps(SENTENCE, ensure_ascii=False))
    rr = run_node(js)
    c("N12d node 里渲染出来的卡片含那一句话", bool(rr) and rr.get("has") is True
      and rr.get("len", 0) > 200, rr)
    if args.base:
        try:
            with io.open(os.path.join(args.base, "qq_admin_ui.py"), "r", encoding="utf-8") as f:
                bsrc = f.read().replace("\r\n", "\n")
        except OSError as e:
            c("N12e 读不到基线页面", False, repr(e))
            return
        bm = re.search(r"<script>(.*)</script>", bsrc, re.S)
        bpage = bm.group(1) if bm else ""
        c("N12e 去掉新增的那一句之后与基线页面逐字节相同",
          page.replace(SENTENCE, "") == bpage,
          "" if page.replace(SENTENCE, "") == bpage else "有差异")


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
    "M1": {"files": [("qq_bot_agent.py",
                      "    msg = items[0]\n",
                      "    msg = next((m for m in items if isinstance(m, dict) and is_owner(m)), items[0])  # MUT M1\n")],
           "expect": ["N3a"]},
    "M2": {"files": [("qq_bot_agent.py",
                      '            or not feature_enabled("remote_control_enabled"):\n',
                      '            or False:\n')],
           "expect": ["N4"]},
    "M3": {"files": [("qq_bot_agent.py",
                      '        except Exception as e:\n'
                      '            _nokey_fail("send", e)\n'
                      '            return _nokey_bump(daemon, mid, msg, "send")\n',
                      '        except Exception as e:\n'
                      '            _nokey_fail("send", e)\n'
                      '            return _nokey_giveup(daemon, mid, msg, "send")  # MUT M3\n')],
           "expect": ["N9a"]},
    "M4": {"files": [("qq_bot_agent.py",
                      '    except Exception as e:\n'
                      '        _nokey_fail("inbox", e)\n'
                      '        return False\n',
                      '    except Exception as e:\n'
                      '        return False  # MUT M4\n')],
           "expect": ["N8b"]},
    "M5": {"files": [("qq_bot_agent.py",
                      '        if not handled or not isinstance(reply, str) or not reply.strip():\n'
                      '            return False\n',
                      '        if not handled or not isinstance(reply, str) or not reply.strip():\n'
                      '            daemon.ack([mid])  # MUT M5\n'
                      '            return True\n')],
           "expect": ["N5"]},
    "M6": {"files": [("qq_bot_agent.py",
                      "        while True:\n            time.sleep(1.5)\n            if any_key_usable():\n",
                      "        while True:\n            time.sleep(3)\n            if any_key_usable():\n")],
           "expect": ["N11d"]},
    "M7": {"files": [("qq_bot_agent.py",
                      "    if not pend[\"sent\"]:\n",
                      "    if True:  # MUT M7\n")],
           "expect": ["N13b"]},
    "M8": {"files": [("qq_bot_agent.py",
                      "    if now - _NOKEY_FAIL_LOG_AT[kind] < 60:\n        return\n",
                      "    if False:\n        return\n")],
           "expect": ["N8c"]},
    "M9": {"files": [("qq_bot_agent.py",
                      "    if not is_owner(msg) or msg.get(\"chat_type\") != \"private\" \\\n",
                      "    if False or msg.get(\"chat_type\") != \"private\" \\\n")],
           "expect": ["N6"]},
    "M10": {"files": [("qq_bot_agent.py",
                       'self._request("GET", "/inbox?triggered=1&limit=20")',
                       'self._request("GET", "/inbox?limit=20")  # MUT M10')],
            "expect": ["N3d"]},
    "M11": {"files": [("qq_bot_agent.py",
                       "        pend.update(id=mid, key=mkey, reply=reply, sent=False, tries=0)\n"
                       "    if not pend[\"sent\"]:\n",
                       "    if not pend[\"sent\"]:\n")],
            "expect": ["N16c"]},
    "M12": {"files": [("qq_bot_agent.py",
                       "    if isinstance(r, dict) and not r.get(\"ok\", True):\n"
                       "        # 确认被拒：不能当成成功（否则下一轮会把同一条再回复一遍）\n",
                       "    if False:  # MUT M12\n"
                       "        # 确认被拒：不能当成成功（否则下一轮会把同一条再回复一遍）\n")],
            "expect": ["N17a"]},
    "M13": {"files": [("qq_bot_agent.py",
                       "    if pend[\"id\"] is not None and (pend[\"id\"] != mid or pend[\"key\"] != mkey):\n",
                       "    if pend[\"id\"] is not None and pend[\"id\"] != mid:  # MUT M13\n")],
            "expect": ["N19a"]},
    "M14": {"files": [("qq_bot_agent.py",
                       "            _nokey_fail(\"cmd\", e)\n"
                       "            return _nokey_giveup(daemon, mid, msg, \"cmd\")\n",
                       "            _nokey_fail(\"cmd\", e)\n"
                       "            return False  # MUT M14\n")],
            "expect": ["N9g"]},
    "M15": {"files": [("qq_bot_agent.py",
                       "    if pend[\"id\"] == mid and pend[\"tries\"] >= _NOKEY_MAX_TRIES:\n"
                       "        return _nokey_giveup(daemon, mid, msg, \"tries\")\n",
                       "    if False:  # MUT M15\n"
                       "        return _nokey_giveup(daemon, mid, msg, \"tries\")\n")],
            "expect": ["N18e"]},
    "M16": {"files": [("qq_bot_agent.py",
                       "    if now - _NOKEY_FAIL_LOG_AT[kind] < 60:\n        return\n",
                       "    if now - _NOKEY_FAIL_LOG_AT[kind] < 3600:  # MUT M16\n        return\n")],
            "expect": ["N8c2"]},
}


def main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 M1..M16）" % args.mutate)
            return 2
        dst = os.path.join(_TMP, "mut_%s" % args.mutate)
        shutil.copytree(SCRIPTS, dst, ignore=shutil.ignore_patterns("__pycache__"))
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
