# -*- coding: utf-8 -*-
"""冒烟：艾特紧跟在别人发的带图消息之后时，也把那张图并进来看（WP-31，2026-12-17 用户反馈）。

用户场景：群友甲发了一张图，1 秒后群友乙只 @机器人（没写正文）。机器人回「光不说话，
叫我有事？」——「裸@补内容」（2026-11-11）只并入**同一个人** 120 秒内的前一条实质消息，
别人发的图不并。这一单加一条窄规则（开关默认开，用户 2026-12-17 明确裁决）：这条@
之前紧挨着的那条群消息是另一位群友发的、带图、距这条@不超过 N 秒（默认 5，可设 1–30）
→ 把那张图（至多 2 张）并进本条；只并图不并字；提示词里写明这张图是别人 N 秒前发的。
同发送者规则命中时照旧走原来的（不叠加）；合并转发记录里的图不取；机器人自己的消息
不算「紧挨着的那条」；中间隔了任何别的群消息就不并。

用例：
  O1  甲发图 1 秒后乙裸@ → 并入 1 张图、bare_at_prev 标了别人发的且带甲的群名片、
      日志恰好一行 DAEMON_BARE_AT_OTHER_IMG（不含名字与正文）、3 秒延迟还在
  O2  隔 6 秒（窗口 5）不并；恰好 5 秒并
  O3  中间隔了丙的一句话 → 不并
  O4  乙自己 10 秒前发过一条有字的消息 → 走原规则（并入乙自己的那条文字），不叠加
  O5  机器人自己刚发了图 → 不并
  O6  开关关 → 不并；秒数可设、超界钳 1–30、坏值按 5；存的不是布尔假 → 仍按开
  O7  甲发的是合并转发记录（或「自己的字＋转发记录」）→ 不并
  O8  甲发的是「图＋字」→ 只并图，甲写的字不进 @这条的任何文字字段
  O9  同发送者规则与基线逐项相同（--base：同一批情形喂给两边，收件箱条目逐字节相等）
  O10 大脑：O1 的条目进 build_messages，【现在】行写明「不是 TA 发的」、甲的名字与秒数；
      去掉「别人发的」标记后走原有分支，与基线逐字节相同；其它形态逐字节相同；
      表情回应快路径的条件按原文钉住（本情形带图，走不到）
  O11 界面与接口：POST /api/reply-config 两个键的清洗；缺键时 GET 回默认（开、5）；
      设置页「接话时机」里有这两个控件
  O12 紧挨着的是乙自己的占位（表情）→ 不并（不越过它去找更早的别人的图）
  O13 @之后才入史的别人的图 → 不并
  O14 甲那条有两张图 → 两张都并、不重复；@这条的其它字段与不并时相同；
      甲那条有三张图 → 只并前两张（并入这一步自己也截到 2 张——历史记录在源头另有
      一道截断，两层防护坏一层时这两条会红）
  O15 新规则自己出岔子（找图 / 读开关那一步抛异常）→ 裸@照旧入箱、不并、留一行错误日志

全部离线：不调模型、不连任何生产端口。数据目录 QQBOT_DATA_DIR 指一次性 qqbot_atimg_iso_
（跑完删）；临时 app_config.json 里五个端口全部现取并断言不等于生产端口；qq_services 的
启停函数只要被加载就全部打桩（本冒烟不调任何启停函数、不起任何组件进程；Daemon 用
ws_url="" / ctl_port=0，不连 WS、不起控制口）。裸@的 3 秒延迟不真睡：替掉 qq_daemon
模块里的 time.sleep（延迟入箱的逻辑照跑、线程照起，用 join 等它跑完）。

用法：
  python BOT_REPORTS/_smoke_bare_at_other_image.py
  python BOT_REPORTS/_smoke_bare_at_other_image.py --base <基线 scripts 目录>
  python BOT_REPORTS/_smoke_bare_at_other_image.py --mutate M2..M17
变异 M2–M17 逐个记被哪条断言抓住。派单里列的「去掉『别人发的』判断」（原 M1）标成
等价变异、不在必抓清单里：在「碰到第一条就定生死」的写法下它是冗余防线——同发送者
自己带图的消息早被原规则捞走，不带图的走到「没有图」那一步照样不并；跑它是为了
证明去掉它一条都不红。「等价」只在常态下成立（独立审查 WP-31 的可留 2）：原规则判
同发送者用的是本机时钟的 120 秒窗口，事件时钟要是比本机慢两分钟以上，同发送者自己
发的图会被判成超窗、走到新规则——那时这道判断就是真防线。
样例全部是假号与虚构群名/人名。
"""
import argparse
import copy
import importlib.util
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

_TMP = tempfile.mkdtemp(prefix="qqbot_atimg_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测 scripts 目录（仓库当前版或任意导出/变异副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（git archive 导出副本）；给了才跑基线对照")
ap.add_argument("--mutate", default="", help="M2..M16：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

SCRIPTS = os.path.abspath(args.scripts)
sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_daemon as D  # noqa: E402
import qq_bot_agent as A  # noqa: E402
import qq_admin_ui as U  # noqa: E402

# qq_services 若因 import 链被带上，把启停函数全部打桩（一个真进程都不许拉）
_S = sys.modules.get("qq_services")


def _forbidden(*_a, **_k):
    raise AssertionError("冒烟不许调用组件启停函数")


if _S is not None:
    for _n in ("power_off", "power_on", "ensure_daemon", "ensure_agent", "ensure_ui",
               "ensure_all", "stop_daemon", "stop_agent", "stop_ui", "stop_all",
               "start_daemon", "start_agent", "start_ui", "_spawn",
               "stop_napcat", "stop_llonebot", "_wd_recover"):
        if hasattr(_S, _n):
            setattr(_S, _n, _forbidden)

LOGS = []
SLEEPS = []
D.out = lambda line: LOGS.append(line)   # daemon 的日志收进列表，不混进 PASS/FAIL

# ------------------------------------------------- 硬性前置的自证（不碰启停）
_DATA_ABS = os.path.abspath(C.DATA_DIR)
assert "qq-bot-local" not in _DATA_ABS and ".zcode-qq-bot" not in _DATA_ABS, \
    "隔离失败：数据目录落在了生产目录 %s" % _DATA_ABS
_PROD_PORTS = (3001, 3002, 39763, 39764, 39765, 6099, 9880)

GID = "700000001"          # 群（假号）
BOT_QQ = "700000100"       # 机器人（假号）
JIA, YI, BING = "700000101", "700000102", "700000103"   # 群友甲 / 乙 / 丙（假号）
IMG1, IMG2, IMG3 = ("https://example.invalid/a%d.jpg" % i for i in (1, 2, 3))
IMG_BOT = "https://example.invalid/bot.jpg"


def _write_app_config():
    """五个端口现取并断言不等于生产端口，写进临时 app_config.json。"""
    ports = {}
    for k in ("daemon_port", "agent_admin_port", "ui_port", "napcat_ws_port",
              "llonebot_ws_port"):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        ports[k] = s.getsockname()[1]
        s.close()
    for k, p in ports.items():
        assert p not in _PROD_PORTS, "隔离失败：%s 现取到了生产端口 %s" % (k, p)
    cfg = dict(C.DEFAULT_CONFIG)
    cfg.update(ports)
    cfg["bot_qq"] = BOT_QQ
    with io.open(os.path.join(_TMP, "app_config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    return ports


PORTS = _write_app_config()


class _TimeShim(object):
    """替掉 qq_daemon 模块里的 time：sleep 不真睡（延迟入箱的逻辑照跑），其余照原样。"""

    def __init__(self, real):
        self._real = real

    def sleep(self, sec):
        SLEEPS.append(sec)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _ThreadShim(object):
    """记下 qq_daemon 起的线程，好用 join 等它跑完。"""

    def __init__(self, real):
        self._real = real
        self.spawned = []

    def Thread(self, *a, **k):
        t = self._real.Thread(*a, **k)
        self.spawned.append(t)
        return t

    def __getattr__(self, name):
        return getattr(self._real, name)


def load_copy(src_dir, name, fname):
    """把另一份 qq_daemon.py / qq_bot_agent.py 以别名装进来（qq_common 等共享
    sys.modules 里已加载的那一份）。"""
    path = os.path.join(os.path.abspath(src_dir), fname)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _shim(mod):
    mod.time = _TimeShim(time)
    mod.threading = _ThreadShim(threading)
    mod.out = lambda line: LOGS.append(line)


_shim(D)
D0 = A0 = None
if args.base:
    D0 = load_copy(args.base, "qq_daemon_base_wp31", "qq_daemon.py")
    A0 = load_copy(args.base, "qq_bot_agent_base_wp31", "qq_bot_agent.py")
    _shim(D0)
for _m in (A, A0):
    if _m is None:
        continue
    _m.PROMPT_V2_FORCE = True     # 断言按 v2 提示词写
    _m.REPLY_JSON_FORCE = False
    try:
        _m.log_usage = lambda *a, **k: None
    except Exception:
        pass

_RID = [0]
_ATID = [0]


def rec(ts, sender, name, text="", imgs=None, is_bot=False):
    """聊天历史里的一条记录（字段与 daemon 入史的形态一致）。"""
    _RID[0] += 1
    return {"ts": ts, "message_id": "r%d" % _RID[0], "sender_id": sender,
            "sender_name": name, "is_bot": is_bot, "text": text,
            "n_images": len(imgs or []), "triggered": False,
            "image_urls": list(imgs or [])}


def _info(text="", sender=YI):
    """消息管道解出来的消息信息（裸@：没有正文、没有图）。"""
    return {"text": text, "at_me": True, "has_reply": False, "reply_id": "",
            "reply_text": "", "at_users": [], "image_urls": [], "face_count": 0,
            "sender_id": sender, "record": False, "forward_ids": [],
            "forward_inline": None}


def set_reply_config(rc):
    """临时数据目录里的 reply_config.json：None＝删掉（全部走默认），否则写进去。"""
    p = D.REPLY_CONFIG_PATH
    if rc is None:
        try:
            os.remove(p)
        except OSError:
            pass
        return
    with io.open(p, "w", encoding="utf-8") as f:
        json.dump(rc, f, ensure_ascii=False)


def run_at(mod, hist_fn, rc=None, at_ts=None, at_mid=None, patch=None):
    """造一个真的 Daemon 对象、灌历史、让「乙」发一条裸@，等延迟入箱线程跑完。
    回 (daemon, 触发原因为 at 的收件箱条目, 这条@的时间戳, 日志)。
    patch＝造好对象之后、喂事件之前对它动一手的钩子（只给 O15 用）。"""
    set_reply_config(rc)
    del LOGS[:]
    mod.threading.spawned = []
    d = mod.Daemon(ws_url="", token="", cfg={}, ctl_port=0)
    if patch is not None:
        patch(d)
    now = int(time.time()) if at_ts is None else at_ts
    hist = d.mem_history["group_%s" % GID]
    for r in hist_fn(now):
        hist.append(r)
    if at_mid is None:
        _ATID[0] += 1
        at_mid = "at%d" % _ATID[0]
    ev = {"time": now, "message_id": at_mid}
    d._ingest_message(ev, "group", GID, "冒烟测试群", YI, "群友乙", _info())
    for t in list(mod.threading.spawned):
        t.join(15)
    items = [it for it in d.inbox
             if it.get("triggered") and it.get("trigger_reason") == "at"]
    return d, items, now, list(LOGS)


def one(items):
    return items[0] if len(items) == 1 else None


def merged_lines(logs):
    return [ln for ln in logs if ln.startswith("DAEMON_BARE_AT_OTHER_IMG ")]


def no_merge(a, logs):
    return bool(a) and not a.get("image_urls") and not a.get("bare_at_prev") \
        and not merged_lines(logs)


def img1_1s_ago(n):
    return [rec(n - 1, JIA, "群友甲", "[图片]", [IMG1])]


# ---------------------------------------------------------------- O1 主场景
def t_o1(chk):
    d, items, now, logs = run_at(D, img1_1s_ago)
    a = one(items)
    chk("O1a 裸@入箱且触发（at）",
        bool(a) and a.get("triggered") is True and a.get("trigger_reason") == "at")
    chk("O1b 并入了甲的那张图", bool(a) and a.get("image_urls") == [IMG1])
    bap = (a or {}).get("bare_at_prev") or {}
    chk("O1c bare_at_prev：标了别人发的、带甲的群名片、不带字",
        bap.get("other") is True and bap.get("sender_name") == "群友甲"
        and bap.get("text") == "")
    chk("O1d 秒数是整数 1、ts 是甲那条的时间",
        bap.get("ago") == 1 and isinstance(bap.get("ago"), int)
        and bap.get("ts") == now - 1)
    lines = merged_lines(logs)
    chk("O1e 日志恰好一行 DAEMON_BARE_AT_OTHER_IMG", len(lines) == 1)
    chk("O1f 日志不含名字与正文、含秒数与张数",
        bool(lines) and "群友甲" not in lines[0] and "图片" not in lines[0]
        and re.search(r" ago=1 img=1$", lines[0]) is not None
        and ("chat=group/%s" % GID) in lines[0])
    chk("O1g 同发送者规则没命中（没有 DAEMON_BARE_AT_MERGE）",
        not any(ln.startswith("DAEMON_BARE_AT_MERGE") for ln in logs))
    chk("O1h 3 秒延迟还在（延迟入箱前那一下 sleep(3.0) 被调用过）",
        SLEEPS.count(3.0) >= 1)
    chk("O1i @这条的正文没被改动（空）、发送者仍是乙、@标记还在",
        bool(a) and a.get("text") == "" and str(a.get("sender_id")) == YI
        and a.get("sender_name") == "群友乙" and a.get("at_me") is True)
    chk("O1j 聊天历史里甲那条没被改动（补内容只读历史）",
        d.mem_history["group_%s" % GID][0]["image_urls"] == [IMG1]
        and d.mem_history["group_%s" % GID][0]["text"] == "[图片]")


# ---------------------------------------------------------------- O2 窗口
def t_o2(chk):
    _d, items, _n, logs = run_at(D, lambda n: [rec(n - 6, JIA, "群友甲", "[图片]", [IMG1])])
    a = one(items)
    chk("O2a 隔 6 秒（窗口 5）不并", no_merge(a, logs))
    chk("O2b 不并时照旧入箱（裸@原样往下走）", bool(a))
    _d, items, _n, logs = run_at(D, lambda n: [rec(n - 5, JIA, "群友甲", "[图片]", [IMG1])])
    a = one(items)
    chk("O2c 恰好 5 秒（等于窗口）并", bool(a) and a.get("image_urls") == [IMG1]
        and (a.get("bare_at_prev") or {}).get("ago") == 5 and len(merged_lines(logs)) == 1)


# ---------------------------------------------------------------- O3 隔了消息
def t_o3(chk):
    _d, items, _n, logs = run_at(D, lambda n: [
        rec(n - 3, JIA, "群友甲", "[图片]", [IMG1]),
        rec(n - 2, BING, "群友丙", "哈哈哈")])
    chk("O3 中间隔了丙的一句话 → 不并（不越过它找更早的图）",
        no_merge(one(items), logs))
    # 中间那条是别人的带图消息：只看紧挨着的那条（也并——它就是紧挨着的那条）
    _d, items, _n, logs = run_at(D, lambda n: [
        rec(n - 4, JIA, "群友甲", "[图片]", [IMG3]),
        rec(n - 1, BING, "群友丙", "[图片]", [IMG1, IMG2])])
    a = one(items)
    chk("O3b 紧挨着的是丙的带图消息 → 并丙的（不并甲的）",
        bool(a) and a.get("image_urls") == [IMG1, IMG2]
        and (a.get("bare_at_prev") or {}).get("sender_name") == "群友丙")


# ---------------------------------------------------------------- O4 不叠加
def t_o4(chk):
    _d, items, _n, logs = run_at(D, lambda n: [
        rec(n - 10, YI, "群友乙", "帮我看看这个"),
        rec(n - 1, JIA, "群友甲", "[图片]", [IMG1])])
    a = one(items)
    bap = (a or {}).get("bare_at_prev") or {}
    chk("O4a 乙自己有前一条 → 走原规则（并入乙自己的那条文字）",
        bap.get("text") == "帮我看看这个" and not bap.get("other"))
    chk("O4b 新规则不叠加（甲的图不并、没有别人发的日志）",
        bool(a) and a.get("image_urls") == [] and not merged_lines(logs))
    chk("O4c 原规则的日志还在",
        any(ln.startswith("DAEMON_BARE_AT_MERGE") for ln in logs))


# ---------------------------------------------------------------- O5 机器人自己的图
def t_o5(chk):
    _d, items, _n, logs = run_at(D, lambda n: [
        rec(n - 1, BOT_QQ, "BOT", "[图片]", [IMG_BOT], is_bot=True)])
    chk("O5 机器人自己刚发了图 → 不并", no_merge(one(items), logs))
    # 机器人插在中间不算「隔了消息」：甲的图 → 机器人一句话 → 乙@ → 仍并甲的图
    _d, items, _n, logs = run_at(D, lambda n: [
        rec(n - 2, JIA, "群友甲", "[图片]", [IMG1]),
        rec(n - 1, BOT_QQ, "BOT", "我来啦", [], is_bot=True)])
    a = one(items)
    chk("O5b 机器人自己的消息不算隔断（甲图 → 机器人一句 → 乙@ → 并甲的图）",
        bool(a) and a.get("image_urls") == [IMG1]
        and (a.get("bare_at_prev") or {}).get("sender_name") == "群友甲")


# ---------------------------------------------------------------- O6 开关与秒数
def t_o6(chk):
    _d, items, _n, logs = run_at(D, img1_1s_ago,
                                 rc={"bare_at_other_image_enabled": False})
    chk("O6a 开关关 → O1 的场景不并", no_merge(one(items), logs))
    gap6 = lambda n: [rec(n - 6, JIA, "群友甲", "[图片]", [IMG1])]  # noqa: E731
    _d, items, _n, logs = run_at(D, gap6, rc={"bare_at_other_image_sec": 10})
    a = one(items)
    chk("O6b 秒数设 10 → 隔 6 秒也并", bool(a) and a.get("image_urls") == [IMG1]
        and (a.get("bare_at_prev") or {}).get("ago") == 6)
    gap40 = lambda n: [rec(n - 40, JIA, "群友甲", "[图片]", [IMG1])]  # noqa: E731
    _d, items, _n, logs = run_at(D, gap40, rc={"bare_at_other_image_sec": 999})
    chk("O6c 秒数超界（999）按 30：隔 40 秒不并", no_merge(one(items), logs))
    _d, items, _n, logs = run_at(D, gap6, rc={"bare_at_other_image_sec": 999})
    chk("O6c2 秒数超界（999）按 30：隔 6 秒并", bool(one(items)) and len(merged_lines(logs)) == 1)
    _d, items, _n, logs = run_at(D, gap6, rc={"bare_at_other_image_sec": "abc"})
    chk("O6d 秒数坏值按 5：隔 6 秒不并", no_merge(one(items), logs))
    _d, items, _n, logs = run_at(D, lambda n: [rec(n - 4, JIA, "群友甲", "[图片]", [IMG1])],
                                 rc={"bare_at_other_image_sec": "abc"})
    chk("O6d2 秒数坏值按 5：隔 4 秒并", len(merged_lines(logs)) == 1)
    gap2 = lambda n: [rec(n - 2, JIA, "群友甲", "[图片]", [IMG1])]  # noqa: E731
    _d, items, _n, logs = run_at(D, gap2, rc={"bare_at_other_image_sec": 0})
    chk("O6e 秒数 0 按 1：隔 2 秒不并", no_merge(one(items), logs))
    _d, items, _n, logs = run_at(D, img1_1s_ago, rc={"bare_at_other_image_sec": 0})
    chk("O6e2 秒数 0 按 1：隔 1 秒并", len(merged_lines(logs)) == 1)
    _d, items, _n, logs = run_at(D, img1_1s_ago, rc={"bare_at_other_image_enabled": 0})
    chk("O6f 存的不是布尔假（整数 0）→ 仍按开", len(merged_lines(logs)) == 1)


# ---------------------------------------------------------------- O7 转发记录
def t_o7(chk):
    fwd = D._forward_flattened_text(["甲: [图片]", "乙: 看这个"])
    _d, items, _n, logs = run_at(D, lambda n: [
        rec(n - 1, JIA, "群友甲", fwd, [IMG1, IMG2])])
    chk("O7 甲发的是合并转发记录 → 不并（记录里的图不取）",
        no_merge(one(items), logs))
    _d, items, _n, logs = run_at(D, lambda n: [
        rec(n - 1, JIA, "群友甲", "看这个\n" + fwd, [IMG1])])
    chk("O7b 「自己的字＋转发记录」的复合行 → 不并", no_merge(one(items), logs))


# ---------------------------------------------------------------- O8 图＋字
def t_o8(chk):
    _d, items, _n, logs = run_at(D, lambda n: [
        rec(n - 1, JIA, "群友甲", "看这个梗", [IMG1])])
    a = one(items)
    bap = (a or {}).get("bare_at_prev") or {}
    chk("O8a 图＋字：图并了", bool(a) and a.get("image_urls") == [IMG1])
    chk("O8b 只并图：@这条的 text 仍是空、bare_at_prev.text 为空",
        bool(a) and a.get("text") == "" and bap.get("text") == "")
    chk("O8c 甲写的字没进 @这条的任何字段",
        bool(a) and "看这个梗" not in json.dumps(a, ensure_ascii=False))
    chk("O8d 聊天历史里甲那条的字还在（没被改坏）",
        _d.mem_history["group_%s" % GID][0]["text"] == "看这个梗")


# ---------------------------------------------------------------- O9 与基线逐项相同
_SAMES = [
    ("同发送者的前一条有字", lambda n: [rec(n - 2, YI, "群友乙", "你用过吗")]),
    ("同发送者的前一条是纯图", lambda n: [rec(n - 3, YI, "群友乙", "[图片]", [IMG1])]),
    ("前后都没有内容", lambda n: []),
    ("同发送者的前一条是转发记录", lambda n: [
        rec(n - 3, YI, "群友乙", D._forward_flattened_text(["甲: [图片]", "乙: 看这个"]),
             [IMG1, IMG2])]),
    ("同发送者 120 秒外的话", lambda n: [rec(n - 200, YI, "群友乙", "太久远")]),
    ("别人的话夹在中间（没有图）", lambda n: [
        rec(n - 30, YI, "群友乙", "我之前说的"),
        rec(n - 2, BING, "群友丙", "插一句")]),
]


def t_o9(chk):
    if D0 is None:
        return
    for name, fn in _SAMES:
        at_ts = int(time.time())
        _d1, i1, _n1, _l1 = run_at(D, fn, at_ts=at_ts, at_mid="at_same")
        _d0, i0, _n0, _l0 = run_at(D0, fn, at_ts=at_ts, at_mid="at_same")
        s1 = json.dumps(i1, ensure_ascii=False, sort_keys=True)
        s0 = json.dumps(i0, ensure_ascii=False, sort_keys=True)
        diff = ""
        if s1 != s0 and len(i1) == 1 and len(i0) == 1:
            diff = "不同的键：%s" % sorted(k for k in set(i1[0]) | set(i0[0])
                                         if i1[0].get(k) != i0[0].get(k))
        chk("O9 同发送者规则与基线逐项相同：%s" % name, bool(i1) and s1 == s0,
            diff or ("新=%s" % s1[:160]))


# ---------------------------------------------------------------- O10 大脑
class _ND(object):
    """最小假 daemon：history 给定值，其余无副作用空操作。"""

    def __init__(self, hist=None):
        self._h = list(hist or [])

    def history(self, chat_type, chat_id, limit=30):
        return list(self._h)

    def group_names(self):
        return {}

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False, "error": "smoke: no side effects"}
        return _noop


def now_line(block):
    i = block.rfind("【现在】")
    return block[i:].split("\n", 1)[0] if i >= 0 else ""


def _build(agent, m, hist):
    msgs, persona = agent.build_messages(_ND(hist), copy.deepcopy(m))
    return (json.dumps(msgs, ensure_ascii=False, sort_keys=True),
            json.dumps(persona, ensure_ascii=False, sort_keys=True))


def _same_build(m, hist):
    """两边逐字节比较；相对时间的标签按调用时刻算，跨秒的偶发差异重试两次。"""
    for _ in range(3):
        a = _build(A, m, hist)
        b = _build(A0, m, hist)
        if a == b:
            return True
        time.sleep(0.05)
    return False


def _src(fname):
    if fname == "qq_admin_ui.py":
        # WP-36：工作区/副本目录经 _ui_page 取单文件形态再抠
        # （副本目录旁要有 assets/ui-page.js——变异引擎里已摆一份）
        import _ui_page
        return _ui_page.ui_source(SCRIPTS)
    with io.open(os.path.join(SCRIPTS, fname), "r", encoding="utf-8") as f:
        return f.read().replace("\r\n", "\n")


B_FAST_PATH = '    if _bare_at_msg and not msg.get("image_urls") and not _bare_at_prev_txt:'
B_VISION_GO = '    _vision_go = bool(vision_enabled() and msg.get("image_urls")'
B_NEW_BRANCH = '        elif _bap.get("other") and msg.get("image_urls"):'
NOW_NEW = "只@了你、没写正文；下面这张图是群友「群友甲」1 秒前发的（不是 TA 发的）"


def t_o10(chk):
    at_ts = int(time.time())
    _d, items, _n, _lg = run_at(D, img1_1s_ago, at_ts=at_ts)
    m = copy.deepcopy(one(items) or {})
    hist = [rec(at_ts - 7200, BING, "群友丙", "两小时前的旧话")] + img1_1s_ago(at_ts)
    msgs, _p = A.build_messages(_ND(hist), copy.deepcopy(m))
    nl = now_line(str(msgs[-1]["content"]))
    chk("O10a 【现在】行写明这张图不是发@的人发的", "不是 TA 发的" in nl, nl[:200])
    chk("O10b 【现在】行带甲的群名片与秒数",
        NOW_NEW in nl, nl[:200])
    chk("O10c 指路看图回应、拿不准就问",
        "想让你看这张图" in nl and "问 TA 想让你看哪里" in nl, nl[:200])
    chk("O10d 原有的裸@提示一句都没出现",
        "TA 刚发的上一条消息是" not in nl and "已并进本条" not in nl
        and "前后也没有 TA 刚发的消息" not in nl, nl[:200])
    chk("O10e 引导仍是发@的那个人（乙）",
        "群友乙 @你说：" in nl, nl[:200])

    def _now_of(hist_fn):
        _dd, ii, _nn, _ll = run_at(D, hist_fn)
        mm = copy.deepcopy(one(ii) or {})
        _hist = [rec(at_ts - 7200, BING, "群友丙", "两小时前的旧话")] + hist_fn(at_ts)
        r, _q = A.build_messages(_ND(_hist), copy.deepcopy(mm))
        return mm, now_line(str(r[-1]["content"]))

    _m8, nl8 = _now_of(lambda n: [rec(n - 1, JIA, "群友甲", "看这个梗", [IMG1])])
    chk("O10f 甲写的字不进【现在】行（不算到乙头上）",
        "看这个梗" not in nl8 and "不是 TA 发的" in nl8, nl8[:200])
    _m2, nl2 = _now_of(lambda n: [rec(n - 1, JIA, "群友甲", "[图片]", [IMG1, IMG2])])
    chk("O10g 两张图时说「这几张图」", "下面这几张图是群友「群友甲」1 秒前发的" in nl2
        and "想让你看这几张图" in nl2, nl2[:200])

    # 其它形态：与基线逐字节相同
    m_noother = copy.deepcopy(m)
    m_noother["bare_at_prev"] = {k: v for k, v in (m.get("bare_at_prev") or {}).items()
                                 if k not in ("other", "ago")}
    m_text = copy.deepcopy(m)
    m_text["bare_at_prev"] = {"text": "帮我看看", "ts": at_ts - 9}
    m_text["image_urls"] = []
    m_none = copy.deepcopy(m)
    m_none.pop("bare_at_prev", None)
    m_none["image_urls"] = []
    m_at_text = copy.deepcopy(m_none)
    m_at_text["text"] = "在吗"
    m_plain = copy.deepcopy(m_none)
    m_plain.update(text="今天有人去钓鱼吗", at_me=False, trigger_reason="chat_random")
    shapes = [("同发送者带图（原有分支）", m_noother), ("同发送者有字", m_text),
              ("前后都没有", m_none), ("带正文的@", m_at_text), ("没@的普通消息", m_plain)]
    src = _src("qq_bot_agent.py")
    chk("O10i 表情回应快路径的条件按原文钉住（本情形带图，走不到）",
        src.count(B_FAST_PATH) == 1)
    chk("O10j 新分支的条件是「别人发的＋本条带图」", src.count(B_NEW_BRANCH) == 1)
    chk("O10k 看图的条件按原文钉住", src.count(B_VISION_GO) == 1)
    r, _q = A.build_messages(_ND(hist), copy.deepcopy(m_noother))
    nl_s = now_line(str(r[-1]["content"]))
    chk("O10l 同发送者带图（原有分支）的说法一字未变",
        "TA 刚发的内容已并进本条（见下方图片）" in nl_s
        and "不是 TA 发的" not in nl_s, nl_s[:200])
    if A0 is None:
        return
    for name, mm in shapes:
        chk("O10h 其它形态逐字节与基线相同：%s" % name, _same_build(mm, hist))


# ---------------------------------------------------------------- O11 界面与接口
def ui_call(method, path, bodyq=None):
    """进程内直调 UiHandler（照 _smoke_uifix2 的写法），不打桩的回调全穿透。"""
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    raw = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    h.headers = {"Content-Length": str(len(raw))}
    h.rfile = io.BytesIO(raw)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


def _disk_rc():
    try:
        with io.open(D.REPLY_CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def t_o11(chk):
    set_reply_config(None)
    r = ui_call("do_GET", "/api/reply-config")
    body = r[0][1] if r else {}
    chk("O11a 缺键时 GET 回默认（开、5）",
        bool(r) and r[0][0] == 200 and body.get("bare_at_other_image_enabled") is True
        and body.get("bare_at_other_image_sec") == 5)
    for val, want in ((True, True), (False, False), (1, True), (0, False),
                      ("yes", True), (None, False), ([], False)):
        set_reply_config(None)
        r = ui_call("do_POST", "/api/reply-config", {"bare_at_other_image_enabled": val})
        got = _disk_rc().get("bare_at_other_image_enabled")
        chk("O11b 开关清洗：存 %r → %s" % (val, want),
            bool(r) and r[0][0] == 200 and got is want, "盘上=%r 回包=%r" % (got, r[:1]))
    for val, want in ((10, 10), (0, 1), (99, 30), ("7", 7), (5.9, 5)):
        r = ui_call("do_POST", "/api/reply-config", {"bare_at_other_image_sec": val})
        got = _disk_rc().get("bare_at_other_image_sec")
        chk("O11c 秒数清洗：存 %r → %s（HTTP 200）" % (val, want),
            bool(r) and r[0][0] == 200 and got == want
            and isinstance(got, int) and not isinstance(got, bool),
            "盘上=%r 回包=%r" % (got, r[:1]))
    for val in ("abc", None, "5.5", [5], {"s": 5}):
        # 坏值：回 400，并且盘上原来的值不动
        set_reply_config({"bare_at_other_image_sec": 3})
        r = ui_call("do_POST", "/api/reply-config", {"bare_at_other_image_sec": val})
        got = _disk_rc().get("bare_at_other_image_sec")
        chk("O11c 秒数坏值：存 %r → 回 400、盘上仍是 3" % (val,),
            bool(r) and r[0][0] == 400 and r[0][1].get("ok") is False and got == 3,
            "盘上=%r 回包=%r" % (got, r[:1]))
    ui_call("do_POST", "/api/reply-config", {"bare_at_other_image_sec": 12})
    r = ui_call("do_GET", "/api/reply-config")
    chk("O11d GET 回的是盘上的值（12）",
        bool(r) and r[0][1].get("bare_at_other_image_sec") == 12)
    set_reply_config({"bare_at_other_image_sec": 777})
    r = ui_call("do_GET", "/api/reply-config")
    chk("O11e 盘上是超界值时 GET 也钳到 30",
        bool(r) and r[0][1].get("bare_at_other_image_sec") == 30)
    ui = _src("qq_admin_ui.py")
    i1, i2 = ui.find("function stTiming(rv)"), ui.find("function stAbuse(rv)")
    card = ui[i1:i2] if 0 <= i1 < i2 else ""
    chk("O11f 设置页有开关（缺键＝开）",
        "${rv.bare_at_other_image_enabled!==false?'checked':''}" in card)
    chk("O11g 设置页有秒数输入（1–30，缺键 5）",
        'min="1" max="30" value="${rv.bare_at_other_image_sec||5}"' in card)
    chk("O11h 两个控件都在「接话时机」那一段里（开关：勾选态、保存键、置灰条件三处；秒数：初值、保存键两处）",
        card.count("bare_at_other_image_enabled") == 3
        and card.count("bare_at_other_image_sec") == 2, "次数=%d/%d" % (
            card.count("bare_at_other_image_enabled"), card.count("bare_at_other_image_sec")))
    chk("O11i 开关保存走 /api/reply-config、存的是 1/0",
        "saveKVLoad('/api/reply-config',{bare_at_other_image_enabled:this.checked?1:0}" in card)
    chk("O11j 文案说清了只并图、隔了别的消息就不并",
        "艾特紧跟别人的图时也看那张图" in card and "只并图" in card and "隔了别的消息就不并" in card)


# ---------------------------------------------------------------- O12–O14
def t_o12(chk):
    _d, items, _n, logs = run_at(D, lambda n: [
        rec(n - 3, JIA, "群友甲", "[图片]", [IMG1]),
        rec(n - 2, YI, "群友乙", "[表情]")])
    chk("O12 紧挨着的是乙自己的占位（表情）→ 不并（不越过它）",
        no_merge(one(items), logs))


def t_o13(chk):
    _d, items, _n, logs = run_at(D, lambda n: [
        rec(n - 30, JIA, "群友甲", "刚拍的", []),
        rec(n + 5, BING, "群友丙", "[图片]", [IMG3])])
    chk("O13 @之后才入史的别人的图 → 不并", no_merge(one(items), logs))


def t_o14(chk):
    at = int(time.time())
    _d, items, _n, logs = run_at(D, lambda n: [
        rec(n - 1, JIA, "群友甲", "[图片]", [IMG1, IMG2])], at_ts=at, at_mid="at_same")
    a = one(items)
    chk("O14a 两张图都并、不重复", bool(a) and a.get("image_urls") == [IMG1, IMG2])
    _d2, items2, _n2, _logs2 = run_at(D, lambda n: [
        rec(n - 6, JIA, "群友甲", "[图片]", [IMG1, IMG2])], at_ts=at, at_mid="at_same")
    b = one(items2) or {}
    chk("O14b 并与不并两种结果只差 image_urls 与 bare_at_prev 两个字段",
        bool(a) and bool(b) and
        {k: v for k, v in a.items() if k not in ("image_urls", "bare_at_prev")}
        == {k: v for k, v in b.items() if k not in ("image_urls", "bare_at_prev")},
        "不同的键：%s" % sorted(k for k in set(a) | set(b)
                               if a.get(k) != b.get(k)))
    # 「至多 2 张」：历史记录在入史时另有源头截断，这里直接往历史里灌一条三张图的
    # 记录，证明并入这一步自己也截到 2 张（独立审查 WP-31 的可留 1）
    _d3, items3, _n3, logs3 = run_at(D, lambda n: [
        rec(n - 1, JIA, "群友甲", "[图片]", [IMG1, IMG2, IMG3])], at_ts=at, at_mid="at_same")
    c3 = one(items3) or {}
    chk("O14c 甲那条有三张图 → 只并前两张",
        bool(c3) and c3.get("image_urls") == [IMG1, IMG2], c3.get("image_urls"))
    chk("O14d 日志里的张数是 2",
        len(merged_lines(logs3)) == 1 and "img=2" in merged_lines(logs3)[0],
        merged_lines(logs3))


# ---------------------------------------------------------------- O15 新规则出岔子不丢@
def _boom(*_a, **_k):
    raise RuntimeError("冒烟：故意让新规则出错")


def t_o15(chk):
    for name, attr in (("找图那一步", "_prev_other_image"), ("读开关那一步", "_bare_at_other_image")):
        _d, items, _n, logs = run_at(
            D, img1_1s_ago, patch=lambda d, _a=attr: setattr(d, _a, _boom))
        a = one(items)
        chk("O15 %s抛异常 → 裸@照旧入箱、不并、留一行错误日志" % name,
            no_merge(a, logs)
            and sum(1 for ln in logs if ln.startswith("DAEMON_BARE_AT_OTHER_ERR ")) == 1)


CASES = [t_o1, t_o2, t_o3, t_o4, t_o5, t_o6, t_o7, t_o8, t_o9, t_o10, t_o11,
         t_o12, t_o13, t_o14, t_o15]


def run_suite():
    results = []

    def chk(name, cond, extra=""):
        results.append((name, bool(cond), str(extra)))

    for fn in CASES:
        try:
            fn(chk)
        except Exception as e:  # 单个用例崩了不拖垮整套
            chk("%s 用例执行抛异常" % fn.__name__, False, repr(e)[:300])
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
        elif ln.startswith("FAIL ") or ln.startswith("FAIL[base] "):
            fails.append(ln[5:])
    return passes, fails, (r.stdout or ""), (r.stderr or "")


MUTATIONS = {
    # 【等价变异，不在必抓清单里】去掉「别人发的」判断：在「碰到第一条就定生死」的
    # 写法下它是冗余防线——同发送者自己带图的消息早被原规则捞走（走不到这里），
    # 不带图的走到「没有图」那一步照样不并。跑它是为了证明「去掉它行为不变」。
    # 「等价」只在常态下成立：事件时钟比本机慢两分钟以上时，原规则的 120 秒窗口会把
    # 同发送者自己的图判成超窗、走到新规则，这道判断就是真防线（独立审查 WP-31 可留 2）。
    "M1": {"files": [("qq_daemon.py",
                      "            if str(rec.get(\"sender_id\") or \"\") == str(at_sender):\n"
                      "                return None\n"
                      "            imgs = rec.get(\"image_urls\") or []\n",
                      "            if False and str(rec.get(\"sender_id\") or \"\") == str(at_sender):  # MUT M1\n"
                      "                return None\n"
                      "            imgs = rec.get(\"image_urls\") or []\n")],
           "expect": [], "equiv": True},
    # 越过中间的消息找更早的图 → O3 红
    "M2": {"files": [("qq_daemon.py",
                      "            if not imgs or at_ts - rts > within:\n"
                      "                return None\n",
                      "            if not imgs or at_ts - rts > within:\n"
                      "                continue  # MUT M2\n")],
           "expect": ["O3"]},
    # 忽略秒数窗口 → O2a 红
    "M3": {"files": [("qq_daemon.py",
                      "            if not imgs or at_ts - rts > within:\n",
                      "            if not imgs:  # MUT M3\n")],
           "expect": ["O2a"]},
    # 忽略开关 → O6a 红
    "M4": {"files": [("qq_daemon.py",
                      "                    _oai_on, _oai_sec = self._bare_at_other_image()\n"
                      "                    if _oai_on:\n",
                      "                    _oai_on, _oai_sec = self._bare_at_other_image()\n"
                      "                    if True:  # MUT M4\n")],
           "expect": ["O6a"]},
    # 并入转发记录里的图 → O7 红
    "M5": {"files": [("qq_daemon.py",
                      "            if _FWD_TEXT_PREFIX in str(rec.get(\"text\") or \"\"):\n"
                      "                return None\n"
                      "            if str(rec.get(\"sender_id\") or \"\") == str(at_sender):\n",
                      "            if False and _FWD_TEXT_PREFIX in str(rec.get(\"text\") or \"\"):  # MUT M5\n"
                      "                return None\n"
                      "            if str(rec.get(\"sender_id\") or \"\") == str(at_sender):\n")],
           "expect": ["O7"]},
    # 把那位群友写的字也并进 bare_at_prev → O1c / O8b 红
    "M6": {"files": [("qq_daemon.py",
                      "            it[\"bare_at_prev\"] = {\"text\": \"\", \"ts\": other.get(\"ts\", 0),\n",
                      "            it[\"bare_at_prev\"] = {\"text\": str(other.get(\"text\") or \"\")[:120],  # MUT M6\n"
                      "                                  \"ts\": other.get(\"ts\", 0),\n")],
           "expect": ["O1c", "O8b"]},
    # 提示词分支条件写宽了（同发送者带图也走新提示）→ O10l 红
    "M7": {"files": [("qq_bot_agent.py",
                      "        elif _bap.get(\"other\") and msg.get(\"image_urls\"):\n",
                      "        elif _bap and msg.get(\"image_urls\"):  # MUT M7\n")],
           "expect": ["O10l"]},
    # 机器人自己的图也并 → O5 红
    "M8": {"files": [("qq_daemon.py",
                      "            if rts > at_ts or rec.get(\"is_bot\"):\n"
                      "                continue\n",
                      "            if rts > at_ts:  # MUT M8\n"
                      "                continue\n")],
           "expect": ["O5"]},
    # 界面保存时不钳秒数 → O11c 红
    "M9": {"files": [("qq_admin_ui.py",
                      "                    data[\"bare_at_other_image_sec\"] = min(30, max(\n"
                      "                        1, int(body[\"bare_at_other_image_sec\"])))\n",
                      "                    data[\"bare_at_other_image_sec\"] = int(body[\"bare_at_other_image_sec\"])  # MUT M9\n")],
           "expect": ["O11c"]},
    # 消息管道两处钳值一起去掉（读配置时与读值时）→ O6c / O6e2 红
    "M10": {"files": [("qq_daemon.py",
                       "                          (\"bare_at_other_image_sec\", 1, 30)):\n",
                       "                          (\"bare_at_other_image_sec\", 0, 10**9)):  # MUT M10\n"),
                      ("qq_daemon.py",
                       "            sec = max(1, min(30, int(rc.get(\"bare_at_other_image_sec\", 5))))\n",
                       "            sec = int(rc.get(\"bare_at_other_image_sec\", 5))  # MUT M10\n")],
            "expect": ["O6c", "O6e2"]},
    # @之后才入史的图也算「紧挨着之前」→ O13 红
    "M11": {"files": [("qq_daemon.py",
                       "            if rts > at_ts or rec.get(\"is_bot\"):\n"
                       "                continue\n",
                       "            if rec.get(\"is_bot\"):  # MUT M11\n"
                       "                continue\n")],
            "expect": ["O13"]},
    # 不跳过这条@自己的记录 → O1b 红
    "M12": {"files": [("qq_daemon.py",
                       "            if at_mid and str(rec.get(\"message_id\") or \"\") == str(at_mid):\n",
                       "            if False and at_mid and str(rec.get(\"message_id\") or \"\") == str(at_mid):  # MUT M12\n")],
            "expect": ["O1b"]},
    # 界面保存开关时不转布尔 → O11b 红
    "M13": {"files": [("qq_admin_ui.py",
                       "                data[\"bare_at_other_image_enabled\"] = bool(body[\"bare_at_other_image_enabled\"])\n",
                       "                data[\"bare_at_other_image_enabled\"] = body[\"bare_at_other_image_enabled\"]  # MUT M13\n")],
            "expect": ["O11b"]},
    # 界面读不到键时默认值不对（缺键算关）→ O11a 红
    "M14": {"files": [("qq_admin_ui.py",
                       "                                     \"bare_at_other_image_enabled\": data.get(\"bare_at_other_image_enabled\") is not False,\n",
                       "                                     \"bare_at_other_image_enabled\": data.get(\"bare_at_other_image_enabled\") is True,  # MUT M14\n")],
            "expect": ["O11a"]},
    # 秒数不传给大脑（提示里永远是 0 秒前）→ O1d / O10b 红
    "M15": {"files": [("qq_daemon.py",
                       "                                  \"other\": True, \"ago\": _oai_ag}\n",
                       "                                  \"other\": True, \"ago\": 0}  # MUT M15\n")],
            "expect": ["O1d", "O10b"]},
    # 新规则出岔子时不兜底（异常冒出去，这条@就丢了）→ O15 红
    "M16": {"files": [("qq_daemon.py",
                       "                except Exception as e:\n"
                       "                    # 新规则出任何岔子都不能让这条@丢掉：退回不并，照旧入箱\n"
                       "                    other = None\n",
                       "                except Exception as e:\n"
                       "                    raise  # MUT M16\n"
                       "                    other = None\n")],
            "expect": ["O15"]},
    # 并入这一步不截到 2 张（只剩源头那一道截断）→ O14c / O14d 红
    "M17": {"files": [("qq_daemon.py",
                       "            for mu in (other.get(\"image_urls\") or [])[:2]:\n",
                       "            for mu in (other.get(\"image_urls\") or []):  # MUT M17\n")],
            "expect": ["O14c", "O14d"]},
}


def main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 %s）" % (args.mutate, ",".join(sorted(MUTATIONS))))
            return 2
        dst = os.path.join(_TMP, "mut_%s" % args.mutate)
        shutil.copytree(SCRIPTS, dst, ignore=shutil.ignore_patterns("__pycache__"))
        # WP-36：副本目录旁摆一份 assets/ui-page.js，子进程的 _src() 经
        # _ui_page.ui_source(副本目录) 还能把页面脚本拼回来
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
        if mut.get("equiv"):
            # 等价变异：要求一条都不红（红了说明它其实不是等价的，回来改说明）
            print("REDLIST 变异%s：%s" % (args.mutate, "；".join(fails)[:600]))
            if fails:
                print("FAIL 变异%s 标成等价、却红了 %d 条：%s"
                      % (args.mutate, len(fails), "，".join(fails)[:300]))
                return 1
            print("PASS 变异%s 等价（红条数=0；见 MUTATIONS 里的说明）" % args.mutate)
            return 0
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
              + ((" | " + extra[:300]) if (extra and not cond) else ""))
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
        shutil.rmtree(_TMP, ignore_errors=True)
    sys.exit(code)
