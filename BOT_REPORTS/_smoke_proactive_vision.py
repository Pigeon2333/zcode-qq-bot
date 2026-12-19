# -*- coding: utf-8 -*-
"""冒烟：设计 B「主动接话先看图」＋ 设计 A 的设置登记与界面（2026-12-03）。

背景：主动消息「接话」由 _proactive_compose_v2 + call_glm_with_fallback 一次
纯文字调用产生——由头明明是「某人 26 分钟前发的图」，模型却看不到图。设计 B：
判定说发之后，取该会话最近 30 分钟内最新一条非机器人、带图、非转发记录占位的
消息（≤2 张），用 call_vision 再调一次「结合图把接话改好」，用输出替换初稿；
取不到图 / 调用失败 / 输出为空或含跳过标记 → 用初稿（行为同现在）。不加开关，
跟随「看图模式」。

覆盖：
  1 历史里没图 → 不调 call_vision、发出去的文字与初稿一致（第一次调用的
    messages 与 compose 的产物逐字相同——基准比对零差异的前提）。
  2 有图＋看图模式开 → call_vision 恰好一次、urls ≤2、发出的是它返回的文字；
    vm[0] 含「把一句接话改好」且不含「只输出一个 JSON 对象」的输出格式要求；
    vm[1] 与 compose 的 user 内容原样一致。
  3 看图模式关 → 不调。
  4 call_vision 抛异常（含图全部取不到）→ 用初稿，AGENT_PROACTIVE_VISION_FAIL。
  5 输出带 think 块 / 围栏 / 两端引号 → 清洗；输出 [SKIP] / [跳过] → None
    不发（2026-12-04「不是在问你」规则：看过图后判断不该接）；输出 [WAIT] / 空
    → 用初稿；system 里没有「## 本次任务」分隔 → 退路：整份 system＋覆盖说明。
  6 机器人自己的图、转发记录占位行、超过 30 分钟的 → 都跳过；3 张图只带前 2。
  7 设置登记：窗口默认 60、钳 10–600；管理台「等说完协议」卡的 HTML 含
    「等到了就接上后续内容」复选框与时长输入框；/api/reply-config 认这两个键
    （进程内起 UiHandler 于端口 0，照 _smoke_httpspin；令牌打桩）。

隔离：import 被测模块前 QQBOT_DATA_DIR 指到一次性临时目录；全部模型调用
打桩零联网；测试数据全用假 QQ 号；跑完删临时目录。
用法：python BOT_REPORTS/_smoke_proactive_vision.py
"""
import contextlib
import http.client
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_SMOKE_OWN_DATA_DIR = None
if not os.environ.get("QQBOT_DATA_DIR"):
    _SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_proactive_iso_")
    os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402
import qq_admin_ui as U  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码（页面脚本已抽到 assets/ui-page.js）

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:160] if extra else ""))
    if not cond:
        fails.append(name)


@contextlib.contextmanager
def patched(obj, **names):
    old = {}
    for k, v in names.items():
        old[k] = getattr(obj, k)
        setattr(obj, k, v)
    try:
        yield old
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


ALOG = []
A.out = lambda line: ALOG.append(str(line))

_real_ljc = A.load_json_const


def _cfg_ljc(reply_cfg):
    """回复配置用给定字典，其余文件照常读（照 _smoke_arch._cfg_ljc）。"""
    def _f(path, default=None):
        if path == A.REPLY_CONFIG_PATH:
            return dict(reply_cfg)
        return _real_ljc(path, {} if default is None else default)
    return _f


NOW = time.time()
REPLY_OK = ('{"speak": true, "kind": "接话", '
            '"anchor": "小张26分钟前发图并说难道说，无人接", '
            '"say": ["难道说啥呀"]}')
HIST_NO_IMG = [
    {"ts": NOW - 1600, "sender_id": "88001", "sender_name": "小张",
     "is_bot": False, "text": "难道说？", "n_images": 0, "image_urls": []},
    {"ts": NOW - 60, "sender_id": "90002", "sender_name": "BOT",
     "is_bot": True, "text": "在的呢", "n_images": 0, "image_urls": []},
]
HIST_IMG = [
    {"ts": NOW - 1600, "sender_id": "88001", "sender_name": "小张",
     "is_bot": False, "text": "难道说？", "n_images": 0, "image_urls": []},
    {"ts": NOW - 55, "sender_id": "88001", "sender_name": "小张",
     "is_bot": False, "text": "[图片]", "n_images": 2,
     "image_urls": ["https://img.example/p1.jpg", "https://img.example/p2.jpg"]},
]

_real_compose = A._proactive_compose_v2


def run_tick(history, vision_side=None, vision_on=True, cfg=None):
    """跑一遍 _proactive_tick（v2 + reason 模式）。vision_side：None=不许调
    （调了记失败）；Exception=抛出；str=作为 call_vision 的返回文本。
    返回 (sent, first_msgs, vms, logs, compose_msgs)。"""
    sent, used, vms, box = [], [], [], {}

    def _cv(messages_text, image_urls, daemon=None, record=False):
        vms.append({"sys": messages_text[0]["content"],
                    "user": messages_text[1]["content"],
                    "urls": list(image_urls or [])})
        if isinstance(vision_side, Exception):
            raise vision_side
        return "vm-model", str(vision_side)

    def _comp(daemon, ct, cid):
        msgs, persona = _real_compose(daemon, ct, cid)
        box["msgs"] = msgs
        return msgs, persona

    dm = _TickDaemon(history)
    dm.send = lambda ct, cid, texts, reply_message_id=None: \
        sent.append(list(texts))
    A._proactive_state.clear()
    A._proactive_state.update({"groups": {"last_attempt": 0.0, "last_sent": 0.0},
                               "private": {"last_attempt": 0.0, "last_sent": 0.0}})
    A._proactive_send_times.clear()
    ALOG.clear()
    stubs = dict(
        _proactive_targets=lambda dm_, cfg_: [("group", "770001")],
        _proactive_pick=lambda cfg_, kind, pool, now, daemon=None:
            ("group", "770001"),
        _proactive_cap_left=lambda cfg_, now: 1,
        _proactive_state_save=lambda: None,
        _dedup_reply=lambda dm_, m, texts: (list(texts), 0),
        load_json_const=_cfg_ljc(dict(
            {"proactive_groups_enabled": True, "proactive_private_enabled": False,
             "reply_v2": True, "proactive_mode": "reason"}, **(cfg or {}))),
        call_glm_with_fallback=lambda ms, t, budget_sec=200, **kw:
            (used.append([dict(x) for x in ms]) or ("m", REPLY_OK)),
        _proactive_compose_v2=_comp,
        vision_enabled=lambda: vision_on,
        call_vision=_cv)
    with patched(A, out=lambda line: ALOG.append(str(line)),
                 log_usage=lambda *a, **k: None, **stubs):
        A._proactive_tick(dm)
    return sent, (used[0] if used else None), vms, list(ALOG), box.get("msgs")


class _TickDaemon(object):
    """最小 daemon 桩：history/send/status。"""

    def __init__(self, history):
        self._history = history or []
        self.sent = []

    def history(self, chat_type, chat_id, limit=30):
        h = self._history
        return h[-limit:] if limit else h

    def send(self, chat_type, chat_id, texts, reply_message_id=None):
        self.sent.append(list(texts))

    def status(self):
        return {}

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False, "error": "smoke: no side effects"}
        return _noop


# ---------------- 1：历史里没图 → 不调 call_vision、初稿原样 ----------------

sent1, first1, vms1, logs1, comp1 = run_tick(HIST_NO_IMG)
chk("1a 没图：call_vision 零调用", vms1 == [], vms1)
chk("1b 没图：发出的文字＝初稿（判定 JSON 的 say）",
    sent1 == [["难道说啥呀"]], sent1)
chk("1c 没图：第一次调用的 messages 与 compose 产物逐字相同（基准零差异前提）",
    first1 == comp1, "first != compose" if first1 != comp1 else "")
chk("1d 没图：无 PROACTIVE_VISION 日志",
    not any("PROACTIVE_VISION" in l for l in logs1), logs1[-3:])

# ---------------- 2：有图＋看图开 → 改写发出 ----------------

sent2, first2, vms2, logs2, comp2 = run_tick(HIST_IMG, vision_side="这张图说的就是这件事呀")
chk("2a call_vision 恰好一次、urls ≤2",
    len(vms2) == 1 and 1 <= len(vms2[0]["urls"]) <= 2,
    [v["urls"] for v in vms2])
chk("2b 发出的是 call_vision 返回的文字",
    sent2 == [["这张图说的就是这件事呀"]], sent2)
chk("2c vm[0] 含「把一句接话改好」任务段（含由头与初稿）",
    "把一句接话改好" in vms2[0]["sys"] and "难道说啥呀" in vms2[0]["sys"]
    and "难道说" in vms2[0]["sys"], vms2[0]["sys"][-300:])
chk("2d vm[0] 不含 JSON 输出格式要求段（「## 本次任务」之前的部分）",
    "只输出一个 JSON 对象" not in vms2[0]["sys"], vms2[0]["sys"][-200:])
chk("2e vm[1]＝compose 的 user 内容原样", vms2[0]["user"] == comp2[1]["content"])
chk("2f 日志 AGENT_PROACTIVE_REASON 之后 AGENT_PROACTIVE_VISION",
    any("AGENT_PROACTIVE_REASON" in l for l in logs2)
    and any("AGENT_PROACTIVE_VISION " in l and "imgs=" in l for l in logs2),
    logs2[-4:])

# ---------------- 3：看图模式关 → 不调 ----------------

sent3, _f3, vms3, _l3, _c3 = run_tick(HIST_IMG, vision_side="不该被调用",
                                      vision_on=False)
chk("3 看图模式关：不调 call_vision、用初稿",
    vms3 == [] and sent3 == [["难道说啥呀"]], sent3)

# ---------------- 4：call_vision 抛异常 → 初稿 ----------------

sent4, _f4, vms4, logs4, _c4 = run_tick(
    HIST_IMG, vision_side=RuntimeError("视觉调用：图片全部获取失败"))
chk("4 call_vision 抛异常：用初稿、FAIL 日志",
    sent4 == [["难道说啥呀"]]
    and any("AGENT_PROACTIVE_VISION_FAIL" in l for l in logs4),
    logs4[-3:])

# ---------------- 5：清洗 ----------------

sent5a, _f5a, _v5a, _l5a, _c5a = run_tick(
    HIST_IMG, vision_side="<think>先想想</think>```text\n「改好的那句接话」\n```")
chk("5a think 块 / 围栏 / 两端引号都剥掉",
    sent5a == [["改好的那句接话"]], sent5a)
sent5b, _f5b, _v5b, _l5b, _c5b = run_tick(HIST_IMG, vision_side="[SKIP]")
chk("5b 输出 [SKIP] → None 不发、记 VISION_SKIP 与「看过图后判断不该接」",
    sent5b == [] and any("AGENT_PROACTIVE_VISION_SKIP" in l for l in _l5b)
    and any("AGENT_PROACTIVE_SKIP" in l and "看过图后判断不该接" in l for l in _l5b),
    (sent5b, _l5b[-3:]))
sent5c, _f5c, _v5c, _l5c, _c5c = run_tick(HIST_IMG, vision_side="先[跳过]一下")
chk("5c 输出含 [跳过] → None 不发",
    sent5c == [] and any("AGENT_PROACTIVE_VISION_SKIP" in l for l in _l5c), sent5c)
sent5d, _f5d, _v5d, _l5d, _c5d = run_tick(HIST_IMG, vision_side="[WAIT]")
chk("5d 输出 [WAIT] → 用初稿", sent5d == [["难道说啥呀"]], sent5d)
sent5e, _f5e, _v5e, _l5e, _c5e = run_tick(HIST_IMG, vision_side="   ")
chk("5e 输出空白 → 用初稿", sent5e == [["难道说啥呀"]], sent5e)

# 退路：system 里没有「## 本次任务」分隔 → 整份 system＋覆盖说明
MSG_PLAIN = [{"role": "system", "content": "SYS人设与规则（无任务分隔）"},
             {"role": "user", "content": "最近对话"}]


class _FakeHist(object):
    """只带 history 的 daemon 桩（_proactive_look_images 直调用）。"""

    def __init__(self, rows):
        self._rows = rows

    def history(self, chat_type, chat_id, limit=30):
        return self._rows[-limit:] if limit else list(self._rows)


_img_row = {"ts": NOW - 20, "sender_id": "88001", "sender_name": "小张",
            "is_bot": False, "text": "[图片]", "n_images": 1,
            "image_urls": ["https://img.example/1.jpg"]}
vms5f = []
with patched(A, vision_enabled=lambda: True,
             call_vision=lambda mt, urls, daemon=None, record=False:
             vms5f.append((mt[0]["content"], urls)) or ("vm", "改好的话"),
             out=lambda l: None):
    got5f = A._proactive_look_images(_FakeHist([_img_row]), "group",
                                     "770001", MSG_PLAIN, "由头一句",
                                     ["初稿一句"])
chk("5f 无「## 本次任务」分隔：整份 system＋追加覆盖说明（含 JSON 禁令）",
    got5f == ["改好的话"] and len(vms5f) == 1
    and vms5f[0][0].startswith("SYS人设与规则")
    and "不要 JSON" in vms5f[0][0] and "把这句接话改好" in vms5f[0][0],
    (got5f, vms5f[0][0][-160:] if vms5f else "-"))

# ---------------- 6：跳过规则 ----------------

sent6a, _f6a, vms6a, _l6a, _c6a = run_tick(
    [{"ts": NOW - 30, "sender_id": "90001", "sender_name": "BOT",
      "is_bot": True, "text": "我发的图", "n_images": 1,
      "image_urls": ["https://img.example/bot.jpg"]}],
    vision_side="不该被调用")
chk("6a 机器人自己的图：跳过、用初稿",
    vms6a == [] and sent6a == [["难道说啥呀"]], sent6a)
sent6b, _f6b, vms6b, _l6b, _c6b = run_tick(
    [{"ts": NOW - 30, "sender_id": "88001", "sender_name": "小张",
      "is_bot": False, "text": "[合并转发记录，2条]\n张三: 看 [图片1]",
      "n_images": 1, "image_urls": ["https://img.example/fwd.jpg"]}],
    vision_side="不该被调用")
chk("6b 转发记录占位行：跳过、用初稿",
    vms6b == [] and sent6b == [["难道说啥呀"]], sent6b)
sent6c, _f6c, vms6c, _l6c, _c6c = run_tick(
    [{"ts": NOW - 1900, "sender_id": "88001", "sender_name": "小张",
      "is_bot": False, "text": "[图片]", "n_images": 1,
      "image_urls": ["https://img.example/old.jpg"]}],
    vision_side="不该被调用")
chk("6c 超过 30 分钟的图：跳过、用初稿",
    vms6c == [] and sent6c == [["难道说啥呀"]], sent6c)
_v6d = []
_row3 = dict(_img_row, image_urls=["https://img.example/1.jpg",
                                   "https://img.example/2.jpg",
                                   "https://img.example/3.jpg"])
with patched(A, vision_enabled=lambda: True,
             call_vision=lambda mt, urls, daemon=None, record=False:
             _v6d.append(list(urls)) or ("vm", "改好的话"),
             out=lambda l: None):
    A._proactive_look_images(_FakeHist([_row3]), "group", "770001",
                             MSG_PLAIN, "由头", ["初稿"])
chk("6d 3 张图只带前 2 个 urls",
    len(_v6d) == 1 and _v6d[0] == ["https://img.example/1.jpg",
                                   "https://img.example/2.jpg"], _v6d)

# ---------------- 7：设置登记（读默认/钳制）＋界面 HTML＋保存接口 ----------------

_ui_src = _ui_page.ui_source()  # WP-36：单文件形态（已归一 LF）
chk("7a 页面源码含「等到了就接上后续内容」复选框（wait_follow_enabled）",
    "wait_follow_enabled" in _ui_src and "等到了就接上后续内容" in _ui_src)
chk("7b 页面源码含时长输入框（wait_follow_window_sec，10–600）",
    "wait_follow_window_sec" in _ui_src and "10–600" in _ui_src)

# 进程内起 UiHandler（端口 0，令牌打桩，照 _smoke_httpspin）
UI_TOKEN = "smoke-ui-token"
U.ui_token = lambda: UI_TOKEN
ui_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), U.UiHandler)
ui_srv.daemon_threads = True
_ui_t = threading.Thread(target=ui_srv.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True)
_ui_t.start()
UIP = ui_srv.server_address[1]


def ui_call(method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", UIP, timeout=5)
    try:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        conn.request(method, path, body=data,
                     headers={"X-UI-Token": UI_TOKEN,
                              "Content-Type": "application/json"})
        r = conn.getresponse()
        return r.status, json.loads(r.read().decode("utf-8"))
    finally:
        conn.close()


try:
    st, cfg7 = ui_call("GET", "/api/reply-config")
    chk("7c 读默认：开关缺键 → True；窗口缺键 → 60",
        st == 200 and cfg7.get("wait_follow_enabled") is True
        and cfg7.get("wait_follow_window_sec") == 60,
        (st, cfg7.get("wait_follow_enabled"),
         cfg7.get("wait_follow_window_sec")))
    st, r7 = ui_call("POST", "/api/reply-config",
                     {"wait_follow_enabled": False,
                      "wait_follow_window_sec": 5000})
    chk("7d 保存：两个键都认（窗口 5000 钳到 600）",
        st == 200 and r7.get("ok") is True, (st, r7))
    st, cfg7b = ui_call("GET", "/api/reply-config")
    chk("7e 回读：enabled=False、window=600",
        cfg7b.get("wait_follow_enabled") is False
        and cfg7b.get("wait_follow_window_sec") == 600,
        (cfg7b.get("wait_follow_enabled"), cfg7b.get("wait_follow_window_sec")))
    disk7 = json.loads(open(os.path.join(os.environ["QQBOT_DATA_DIR"],
                                         "reply_config.json"),
                            encoding="utf-8").read())
    chk("7f 写进了配置文件",
        disk7.get("wait_follow_enabled") is False
        and disk7.get("wait_follow_window_sec") == 600, disk7)
    st, r7g = ui_call("POST", "/api/reply-config",
                      {"wait_follow_window_sec": "abc"})
    chk("7g 时长坏值 → 400",
        st == 400 and r7g.get("ok") is False, (st, r7g))
finally:
    ui_srv.shutdown()
    ui_srv.server_close()

# ---------------- 收尾 ----------------

if _SMOKE_OWN_DATA_DIR:
    shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)

print("\n== 结果: %s ==" % ("全部通过" if not fails else "失败 %d 项" % len(fails)))
sys.exit(1 if fails else 0)
