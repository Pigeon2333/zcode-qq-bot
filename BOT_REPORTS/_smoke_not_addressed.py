# -*- coding: utf-8 -*-
"""冒烟：「不是在问机器人就别接」四处判断（2026-12-04）。

背景：有人在群里连发两张图和一句「你是？」（问的是自己刚发的图），机器人一分钟后
走「主动接话」路径，判定说「接」，再由「接话先看图」看着配图上的「你是？」把接话
改成了自我介绍发出去。用户裁决：只改提示词，不加开关。规则＝别人用「你」说的话，
只有在机器人最近在这个群发过言、或被 @／被回复／被叫到名字时才算对机器人说的。

覆盖（对应施工单「测试」1–13）：
  1  _bot_presence_age：没机器人消息→None；有→秒数；机器人消息后面还有别人的
     消息仍取机器人那条；坏 ts→0；空/None 历史→None。
  2  _bot_presence_fact：None／<60 秒／≥60 秒三种文本；who 传名字→第三人称。
  3  _proactive_compose_v2 群聊：system 含规则句（插在「寒暄」与「拿不准」之间）、
     user 含「【你的处境】你最近没在这个群发过话」；机器人 2 分钟前发过→
     「你上一条消息发在2分钟前」。
  4  compose_v2 私聊：system 无规则句、user 无「你的处境」，且与规则常量置空
     （关掉本功能）时逐字相同。
  5  _proactive_compose 旧版：群聊含规则句与事实句；私聊不含。
  6  _PROACTIVE_LOOK_TASK / _FALLBACK：三个占位能格式化（不抛 TypeError），
     结果含「图上的字」「只输出 [SKIP]」「你的处境」。
  7  _proactive_look_images（桩 call_vision）：[SKIP]/[跳过]→None＋
     AGENT_PROACTIVE_VISION_SKIP；空串/[WAIT]→原初稿；普通文字→清洗后的那句；
     私聊目标任务文本含「这是私聊」。
  8  _proactive_tick：look_images 返回 None→不调 send、日志「看过图后判断不该接」；
     返回改稿→照发。
  9  _gate_system：group=True 含规则段（段内人设名 4 次）、presence 追加
     「（处境：…。）」；group=False 无规则段且与改前拼法逐字相同。
  10 _reply_gate_v2：群聊 system 含规则句与「（处境：「人设名」」；缺
     _bot_last_age 时自己取历史（limit=hist_lines_v2()+2）、挂了就复用不取；
     私聊都不含、不取历史。
  11 _interrupt_gate：群聊 system 含规则句与「（处境：」；私聊不含。
  12 _build_messages_impl：群聊 chat_random 的 system 含 _ANTI_NOT_ASKED 与
     「（你的处境：」；群聊 at 不含；私聊 chat_random 不含；非 v2 路径群聊
     chat_random 也含（自己取历史）。
  13 回归保护：chat_random＋群聊＋anti 关 interesting 开→system 含
     「多半不是在问你」与「（你的处境：」。
  P3-A 轮（2026-12-04）：0j–0o「你们」「迷你」不算在叫人（_you_addressed，
  同句混合仍算、机器人刚发过言仍不注入、历史行分支）；3e／10f 用「你们…」
  历史核主动判定 v2 与旁观判定：提示词与不注入时逐字相同。

隔离：import 被测模块前 QQBOT_DATA_DIR 指到一次性临时目录；全部模型调用
打桩零联网；测试数据全用虚构名字与假 QQ 号；跑完删临时目录。
用法：python BOT_REPORTS/_smoke_not_addressed.py
"""
import contextlib
import os
import shutil
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_SMOKE_OWN_DATA_DIR = None
if not os.environ.get("QQBOT_DATA_DIR"):
    _SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_notaddr_iso_")
    os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:160] if extra else ""))
    if not cond:
        fails.append(name)


@contextlib.contextmanager
def patched(obj, **names):
    old = {k: getattr(obj, k) for k in names}
    for k, v in names.items():
        setattr(obj, k, v)
    try:
        yield old
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


_real_ljc = A.load_json_const


def _cfg_ljc(reply_cfg):
    """回复配置用给定字典，其余文件照常读（只读）。"""
    def _f(path, default=None):
        if path == A.REPLY_CONFIG_PATH:
            return dict(reply_cfg)
        return _real_ljc(path, {} if default is None else default)
    return _f


LOG = []


def _cap_out(line):
    LOG.append(str(line))


class NullDaemon(object):
    def __init__(self, history=None):
        self._history = history or []
        self.hist_calls = []

    def history(self, chat_type, chat_id, limit=30):
        self.hist_calls.append(limit)
        h = self._history
        return h[-limit:] if limit else h

    def group_names(self):
        return {}

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False, "error": "smoke: no side effects"}
        return _noop


class TickDM(NullDaemon):
    def __init__(self, history=None):
        super().__init__(history)
        self.sent = []

    def send(self, chat_type, chat_id, texts, reply_message_id=None):
        self.sent.append(list(texts))

    def status(self):
        return {}


def group_msg(text, trig="chat_random", sender_id="10001", sender_name="小张",
              chat_type="group", chat_id="555001", **kw):
    m = {"id": 7001, "chat_type": chat_type, "chat_id": chat_id,
         "chat_name": "冒烟群", "sender_id": sender_id,
         "sender_name": sender_name, "text": text, "trigger_reason": trig,
         "message_id": 7001, "image_urls": [], "at_me": trig == "at",
         "at_users": [], "has_reply": False, "reply_to": None,
         "reply_text": "", "face_count": 0}
    m.update(kw)
    return m


_TZ = {"iso": "2026-12-04 12:00:00", "weekday": "周五",
       "clock12": "中午12点00分", "clock24": "12:00", "hour": 12}
_C_FIXED = types.SimpleNamespace(tz_now_info=lambda: dict(_TZ))
# 「chat_interesting 独立分支」插进「如果与你无关…」之前的那句（与源码逐字一致）
_ANTI_SENTENCE = ("对方用「你」说的话，如果你最近没在跟对方说话、也没人 @你或回复你，"
                  "多半不是在问你——那就不接。")


# ================= 0：_not_asked_inject（2026-12-04 第三轮有条件注入） =================

_t0 = time.time()


def _hr(off, text="x", is_bot=False):
    return {"ts": _t0 - off, "is_bot": is_bot, "text": text}


chk("0a 最近别人的话有「你」＋机器人没说话→注入",
    A._not_asked_inject([_hr(50, "你是谁")], now_ts=_t0) == (True, None))
chk("0b 没有「你」→不注入（空历史同）",
    A._not_asked_inject([_hr(50, "看看这图")], now_ts=_t0) == (False, None)
    and A._not_asked_inject([], now_ts=_t0) == (False, None))
chk("0c 有「你」但机器人 2 分钟前说过话→不注入",
    A._not_asked_inject([_hr(120, "我说过话", True), _hr(30, "你是谁")],
                        now_ts=_t0) == (False, 120))
chk("0d 机器人 6 分钟前说过话＋有「你」→注入",
    A._not_asked_inject([_hr(360, "我说过话", True), _hr(30, "你是谁")],
                        now_ts=_t0) == (True, 360))
chk("0e extra_text（当前这条）有「你」→注入",
    A._not_asked_inject([_hr(50, "看看这图")], extra_text="你是？",
                        now_ts=_t0) == (True, None))
chk("0f 「你」只在第 7 条（更旧那条）→不注入（只扫最近 6 条；history 旧→新排列）",
    A._not_asked_inject([_hr(140, "你是谁"), _hr(120, "f"), _hr(100, "e"),
                         _hr(80, "d"), _hr(60, "c"), _hr(40, "b"), _hr(20, "a")],
                        now_ts=_t0) == (False, None))
chk("0g 「你」只在 30 分钟以前→不注入",
    A._not_asked_inject([_hr(1900, "你是谁")], now_ts=_t0) == (False, None))
chk("0h 「你」只在机器人自己的话里（最新一条）→不注入（且因 30 秒前发过言短路，返回年龄 30）",
    A._not_asked_inject([_hr(140, "a"), _hr(120, "b"), _hr(100, "c"),
                         _hr(80, "d"), _hr(60, "e"), _hr(40, "f"),
                         _hr(30, "你是谁", True)], now_ts=_t0) == (False, 30))
chk("0i 坏 ts 不抛（跳过时长检查、按文本继续判）",
    A._not_asked_inject([{"ts": "x", "is_bot": False, "text": " hello "},
                         _hr(20, "你是谁")], now_ts=_t0) == (True, None))

# ---- P3-A 轮（2026-12-04）：「你们」「迷你」不算在叫人（_you_addressed）----

chk("0j _you_addressed 直判：「你们…」「迷你款」不算；「迷你你是谁」同句混合算；空/None 不算",
    A._you_addressed("你们看这个视频了吗") is False
    and A._you_addressed("你们谁有充电线") is False
    and A._you_addressed("这个迷你款不错") is False
    and A._you_addressed("迷你你是谁") is True
    and A._you_addressed("你们说这事怎么办，你是？") is True
    and A._you_addressed("你是？") is True
    and A._you_addressed("") is False and A._you_addressed(None) is False)
chk("0k 注入条件不误伤（当前条）：「你们」「迷你」各自单独出现→不注入",
    A._not_asked_inject([_hr(50, "看看这图")], extra_text="你们看这个视频了吗",
                        now_ts=_t0) == (False, None)
    and A._not_asked_inject([_hr(50, "看看这图")], extra_text="你们谁有充电线",
                            now_ts=_t0) == (False, None)
    and A._not_asked_inject([_hr(50, "看看这图")], extra_text="这个迷你款不错",
                            now_ts=_t0) == (False, None))
chk("0l 注入条件不放松（当前条）：「你是？」「你在吗」「@某人 你几岁了」→注入",
    A._not_asked_inject([_hr(50, "看看这图")], extra_text="你是？",
                        now_ts=_t0) == (True, None)
    and A._not_asked_inject([_hr(50, "看看这图")], extra_text="你在吗",
                            now_ts=_t0) == (True, None)
    and A._not_asked_inject([_hr(50, "看看这图")], extra_text="@某人 你几岁了",
                            now_ts=_t0) == (True, None))
chk("0m 同句混合仍注入：「迷你你是谁」「你们说这事怎么办，你是？」",
    A._not_asked_inject([_hr(50, "看看这图")], extra_text="迷你你是谁",
                        now_ts=_t0) == (True, None)
    and A._not_asked_inject([_hr(50, "看看这图")],
                            extra_text="你们说这事怎么办，你是？",
                            now_ts=_t0) == (True, None))
chk("0n 机器人 5 分钟内发过言：当前条有「你」仍不注入（既有行为不变）",
    A._not_asked_inject([_hr(120, "我说过话", True)], extra_text="你是？",
                        now_ts=_t0) == (False, 120))
chk("0o 历史行分支（当前条为空）：最近第 2 条别人的话「你们…」→不注入；「你是？」→注入",
    A._not_asked_inject([_hr(40, "你们看这个视频了吗"), _hr(20, "接着说")],
                        now_ts=_t0) == (False, None)
    and A._not_asked_inject([_hr(40, "你是？"), _hr(20, "接着说")],
                            now_ts=_t0) == (True, None))

# ================= 1：_bot_presence_age =================

_now = time.time()
chk("1a 没有机器人消息→None",
    A._bot_presence_age([{"ts": _now - 30, "is_bot": False}]) is None)
chk("1a' 空/None 历史→None",
    A._bot_presence_age([]) is None and A._bot_presence_age(None) is None)
chk("1b 有机器人消息→秒数", A._bot_presence_age([{"ts": _now - 125, "is_bot": True}], _now) == 125)
chk("1c 机器人消息后面还有别人的→仍取机器人那条",
    A._bot_presence_age([{"ts": _now - 200, "is_bot": True},
                         {"ts": _now - 100, "is_bot": False},
                         {"ts": _now - 10, "is_bot": False}], _now) == 200)
chk("1d 坏 ts→0", A._bot_presence_age([{"is_bot": True, "ts": "x"}], _now) == 0)

# ================= 2：_bot_presence_fact =================

chk("2a None→没发过话",
    A._bot_presence_fact(None) == "你最近没在这个群发过话（上面的记录里没有你的消息）",
    A._bot_presence_fact(None))
chk("2b <60 秒→刚刚才发过话", A._bot_presence_fact(30) == "你刚刚才发过话")
chk("2c ≥60 秒→上一条消息发在2分钟前",
    A._bot_presence_fact(120) == "你上一条消息发在2分钟前")
chk("2d who=名字→第三人称（None）",
    A._bot_presence_fact(None, who="「小测」")
    == "「小测」最近没在这个群发过话（上面的记录里没有它的消息）")
chk("2e who=名字→第三人称（≥60）",
    A._bot_presence_fact(3600, who="「小测」") == "「小测」上一条消息发在1小时前")

# ================= 3/4：_proactive_compose_v2 =================

HIST_NO_BOT = [{"ts": time.time() - 100, "sender_id": "88001",
                "sender_name": "小张", "is_bot": False, "text": "你是？",
                "n_images": 0, "image_urls": []}]


def comp_v2(history, chat_type="group", chat_id="555001"):
    """固定时钟跑 v2 主动判定（compose 只用 C.tz_now_info 取时间）。"""
    with patched(A, C=_C_FIXED):
        return A._proactive_compose_v2(NullDaemon(history=history),
                                       chat_type, chat_id)


msgs_g, _pn = comp_v2(HIST_NO_BOT)
sys_g, usr_g = msgs_g[0]["content"], msgs_g[1]["content"]
chk("3a 群聊 system 含规则句，且插在「寒暄」与「拿不准」之间",
    (A._YOU_RULE_PROACTIVE + "\n拿不准就不发") in sys_g
    and sys_g.index("深夜或清早的寒暄。") < sys_g.index(A._YOU_RULE_PROACTIVE)
    < sys_g.index("拿不准就不发"), sys_g[sys_g.index("不算由头"):][:80])
chk("3b 群聊 user 含【你的处境】没发过话",
    "\n【你的处境】你最近没在这个群发过话（上面的记录里没有你的消息）。" in usr_g,
    usr_g[:80])

HIST_BOT2M = [{"ts": time.time() - 125, "sender_id": "90002",
               "sender_name": "BOT", "is_bot": True, "text": "我刚说过一句",
               "n_images": 0, "image_urls": []}] + HIST_NO_BOT
msgs_g2, _pn2 = comp_v2(HIST_BOT2M)
with patched(A, C=_C_FIXED, _YOU_RULE_PROACTIVE=""):
    msgs_g2b, _ = A._proactive_compose_v2(NullDaemon(history=HIST_BOT2M),
                                          "group", "555001")
chk("3c 机器人 2 分钟前发过话→不注入：无规则段、无处境行，与关掉重拼逐字相同",
    msgs_g2 == msgs_g2b
    and A._YOU_RULE_PROACTIVE not in msgs_g2[0]["content"]
    and "【你的处境】" not in msgs_g2[1]["content"],
    msgs_g2[1]["content"][:80])

msgs_p, _pn3 = comp_v2(HIST_NO_BOT, "contact", "88001")
chk("4a 私聊 system 无规则句", A._YOU_RULE_PROACTIVE not in msgs_p[0]["content"])
chk("4b 私聊 user 无「你的处境」", "你的处境" not in msgs_p[1]["content"])
with patched(A, C=_C_FIXED, _YOU_RULE_PROACTIVE=""):
    msgs_p2, _pn4 = A._proactive_compose_v2(NullDaemon(history=HIST_NO_BOT),
                                            "contact", "88001")
chk("4c 私聊与「关掉本功能」（规则常量置空重拼）逐字相同", msgs_p == msgs_p2)

HIST_BOT6M = [{"ts": time.time() - 360, "sender_id": "90002",
               "sender_name": "BOT", "is_bot": True, "text": "我刚说过一句",
               "n_images": 0, "image_urls": []}] + HIST_NO_BOT
msgs_g3, _pn5 = comp_v2(HIST_BOT6M)
chk("3d 机器人 6 分钟前发过话＋最近的话带「你」→仍注入，处境为「6分钟前」",
    (A._YOU_RULE_PROACTIVE + "\n拿不准就不发") in msgs_g3[0]["content"]
    and "\n【你的处境】你上一条消息发在6分钟前。" in msgs_g3[1]["content"],
    msgs_g3[1]["content"][:80])

HIST_NIMEN = [{"ts": time.time() - 100, "sender_id": "88001",
               "sender_name": "小张", "is_bot": False,
               "text": "你们看这个视频了吗", "n_images": 0, "image_urls": []}]
msgs_g4, _pn6 = comp_v2(HIST_NIMEN)
with patched(A, C=_C_FIXED,
             _not_asked_inject=lambda *a, **k: (False, None)):
    msgs_g4b, _ = A._proactive_compose_v2(NullDaemon(history=HIST_NIMEN),
                                          "group", "555001")
chk("3e 「你们…」历史→不注入：与不注入时（同历史强制关注入重拼）逐字相同、无规则段无处境行",
    msgs_g4 == msgs_g4b
    and A._YOU_RULE_PROACTIVE not in msgs_g4[0]["content"]
    and "【你的处境】" not in msgs_g4[1]["content"],
    msgs_g4[1]["content"][:80])

# ================= 5：_proactive_compose 旧版 =================

with patched(A, C=_C_FIXED):
    msgs_o, _ = A._proactive_compose(NullDaemon(history=HIST_NO_BOT),
                                     "group", "555001")
sys_o, usr_o = msgs_o[0]["content"], msgs_o[1]["content"]
chk("5a 旧版群聊 system 末尾含规则句",
    ("只输出 [SKIP]。\n" + A._YOU_RULE_PROACTIVE) in sys_o, sys_o[-80:])
chk("5b 旧版群聊 user 含【你的处境】",
    "\n【你的处境】你最近没在这个群发过话（上面的记录里没有你的消息）。" in usr_o)
with patched(A, C=_C_FIXED):
    msgs_op, _ = A._proactive_compose(NullDaemon(history=HIST_NO_BOT),
                                      "contact", "88001")
chk("5c 旧版私聊无规则句、无「你的处境」",
    A._YOU_RULE_PROACTIVE not in msgs_op[0]["content"]
    and "你的处境" not in msgs_op[1]["content"])
with patched(A, C=_C_FIXED):
    msgs_o2, _ = A._proactive_compose(NullDaemon(history=HIST_BOT2M),
                                      "group", "555001")
with patched(A, C=_C_FIXED, _YOU_RULE_PROACTIVE=""):
    msgs_o2b, _ = A._proactive_compose(NullDaemon(history=HIST_BOT2M),
                                       "group", "555001")
chk("5d 旧版机器人 2 分钟前发过话→不注入：与关掉重拼逐字相同",
    msgs_o2 == msgs_o2b
    and A._YOU_RULE_PROACTIVE not in msgs_o2[0]["content"]
    and "【你的处境】" not in msgs_o2[1]["content"])

# ================= 6：看图任务常量三占位 =================

t1 = A._PROACTIVE_LOOK_TASK % ("由头一句", "初稿一句", "你刚刚才发过话")
chk("6a LOOK_TASK 三占位可格式化且含「图上的字」「只输出 [SKIP]」「你的处境」",
    "图上的字" in t1 and "只输出 [SKIP]" in t1 and "你的处境" in t1)
t2 = A._PROACTIVE_LOOK_TASK_FALLBACK % ("由头一句", "初稿一句", "你刚刚才发过话")
chk("6b FALLBACK 同上", "图上的字" in t2 and "只输出 [SKIP]" in t2
    and "你的处境" in t2)

# ================= 7：_proactive_look_images =================

IMG_ROW = {"ts": time.time() - 20, "sender_id": "88001",
           "sender_name": "小张", "is_bot": False, "text": "[图片]",
           "n_images": 1, "image_urls": ["https://img.example/1.jpg"]}
MSG_PLAIN = [{"role": "system", "content": "SYS人设与规则（无任务分隔）"},
             {"role": "user", "content": "最近对话"}]


class FakeHist(object):
    def __init__(self, rows):
        self._rows = rows

    def history(self, chat_type, chat_id, limit=30):
        return self._rows[-limit:] if limit else list(self._rows)


def look(side, chat_type="group", rows=None):
    """直接调 _proactive_look_images（call_vision 桩记录任务文本）。"""
    vms = []
    LOG.clear()
    _stubs = dict(vision_enabled=lambda: True, out=_cap_out,
                  call_vision=lambda mt, urls, daemon=None, record=False:
                      vms.append(mt[0]["content"]) or ("vm", side))
    if hasattr(A, "_img_to_datauri"):
        _stubs["_img_to_datauri"] = lambda u: "data:image/png;base64,AAAA"
    with patched(A, **_stubs):
        got = A._proactive_look_images(FakeHist(rows or [IMG_ROW]), chat_type,
                                       "770001", MSG_PLAIN, "由头一句", ["初稿一句"])
    return got, (vms[0] if vms else ""), list(LOG)


got7a, _vm7a, log7a = look("[SKIP]")
chk("7a 输出 [SKIP]→None＋AGENT_PROACTIVE_VISION_SKIP",
    got7a is None and any("AGENT_PROACTIVE_VISION_SKIP" in l for l in log7a),
    log7a)
got7b, _vm7b, log7b = look("先[跳过]一下")
chk("7b 输出 [跳过]→None", got7b is None
    and any("AGENT_PROACTIVE_VISION_SKIP" in l for l in log7b), log7b)
got7c, _vm7c, _l7c = look("   ")
chk("7c 输出空白→原初稿", got7c == ["初稿一句"], got7c)
got7d, _vm7d, _l7d = look("[WAIT]")
chk("7d 输出 [WAIT]→原初稿", got7d == ["初稿一句"], got7d)
got7e, _vm7e, _l7e = look("<think>想想</think>「改好的那句接话」")
chk("7e 普通文字→清洗后的那句", got7e == ["改好的那句接话"], got7e)
got7f, vm7f, _l7f = look("改好的话", "contact")
chk("7f 私聊目标：任务文本含「（你的处境：这是私聊，对方的话都是对你说的。）」整句",
    got7f == ["改好的话"]
    and "（你的处境：这是私聊，对方的话都是对你说的。）" in vm7f, vm7f[-120:])
got7g, vm7g, _l7g = look("改好的话", "group")
chk("7g 群聊目标：任务文本含「你的处境」事实（这份历史里没有机器人消息）",
    "（你的处境：你最近没在这个群发过话" in vm7g, vm7g[:160])

# ================= 8：_proactive_tick 的 None 分支 =================

REPLY_OK = ('{"speak": true, "kind": "接话", '
            '"anchor": "小张26分钟前发图问你是谁，无人接", '
            '"say": ["难道说啥呀"]}')
V8 = {}


def run_tick(look_ret):
    """v2+reason 模式跑一遍 tick；look_images 桩返回 look_ret。"""
    sent, LOGS = [], []
    dm = TickDM(HIST_NO_BOT)
    A._proactive_state.clear()
    A._proactive_state.update({"groups": {"last_attempt": 0.0, "last_sent": 0.0},
                               "private": {"last_attempt": 0.0, "last_sent": 0.0}})
    A._proactive_send_times.clear()
    LOG.clear()
    with patched(A, out=_cap_out,
                 log_usage=lambda *a, **k: None,
                 _proactive_targets=lambda dm_, cfg_: [("group", "770001")],
                 _proactive_pick=lambda cfg_, kind, pool, now, daemon=None:
                     ("group", "770001"),
                 _proactive_cap_left=lambda cfg_, now: 1,
                 _proactive_state_save=lambda: None,
                 _dedup_reply=lambda dm_, m, texts: (list(texts), 0),
                 load_json_const=_cfg_ljc(dict(
                     {"proactive_groups_enabled": True,
                      "proactive_private_enabled": False, "reply_v2": True,
                      "proactive_mode": "reason"})),
                 call_glm_with_fallback=lambda ms, t, budget_sec=200, **kw:
                     ("m", REPLY_OK),
                 _proactive_compose_v2=lambda dm_, ct, cid:
                     ([{"role": "system", "content": "S"},
                       {"role": "user", "content": "U"}], "小测"),
                 _proactive_look_images=lambda *a, **k: look_ret):
        A._proactive_tick(dm)
    return dm.sent, [x for x in LOG if x.startswith("AGENT_PROACTIVE")]


sent8a, logs8a = run_tick(None)
chk("8a look→None：不调 send、日志「看过图后判断不该接」",
    sent8a == [] and any("AGENT_PROACTIVE_SKIP" in l and "看过图后判断不该接" in l
                         for l in logs8a), (sent8a, logs8a))
sent8b, logs8b = run_tick(["改好的话"])
chk("8b look→改稿：照发（对照）",
    sent8b == [["改好的话"]] and not any("看过图后判断不该接" in l for l in logs8b),
    (sent8b, logs8b))

# ================= 9：_gate_system =================

with patched(A, _react_allowed=lambda: False, react_only_on=lambda: False):
    P = "小测"
    rule_p = A._GATE_V2_NOT_ASKED % (P, P, P, P)
    g = A._gate_system(P)
    chk("9a group=True 含规则段（段内人设名出现 4 次）",
        rule_p in g and rule_p.count(P) == 4)
    g_priv = A._gate_system(P, group=False)
    chk("9b group=False 不含规则段", rule_p not in g_priv)
    chk("9c group=False 与改前拼法逐字相同",
        g_priv == ((A._GATE_V2_HEAD % (P, P)) + (A._GATE_V2_TAIL % "N 或 Y")),
        repr(g_priv)[:100])
    g_pres = A._gate_system(P, presence="你刚刚才发过话")
    chk("9d presence 非空→末尾追加「（处境：…。）」",
        g_pres.endswith("\n（处境：你刚刚才发过话。）"), g_pres[-60:])

# ================= 10：_reply_gate_v2 =================

HIST_GATE = [{"ts": time.time() - 300, "sender_id": "90002",
              "sender_name": "BOT", "is_bot": True, "text": "我说过一句"},
             {"ts": time.time() - 10, "sender_id": "88001",
              "sender_name": "小张", "is_bot": False, "text": "你是？"}]
HIST_NOY = [{"ts": time.time() - 300, "sender_id": "90002",
             "sender_name": "BOT", "is_bot": True, "text": "我说过一句"},
            {"ts": time.time() - 10, "sender_id": "88001",
             "sender_name": "小张", "is_bot": False, "text": "看看这个"}]


def gate_v2(msg, persona="小测", dm=None, last_age=None, not_asked=None):
    rec = {"sys": []}

    def _cg(ms, t="", budget_sec=200, **kw):
        rec["sys"].append(ms[0]["content"])
        return "gm", "Y"

    dm = dm or NullDaemon(history=HIST_GATE)
    if last_age is not None:
        msg["_bot_last_age"] = last_age
    if not_asked is not None:
        msg["_not_asked"] = not_asked
    with patched(A, call_glm_with_fallback=_cg, vision_enabled=lambda: False,
                 gate_v2_lean_history_on=lambda: False, out=_cap_out,
                 _react_allowed=lambda: False, react_only_on=lambda: False):
        verdict = A._reply_gate_v2(dm, msg,
                                   [{"role": "system", "content": "S"},
                                    {"role": "user", "content": "U"}], persona)
    return verdict, rec["sys"][0] if rec["sys"] else "", dm


_gv, sys10a, dm10a = gate_v2(group_msg("你是？"))
chk("10a 注入（当前这条带「你」）：system 含规则句与「（处境：「小测」」（自己取了历史）",
    (A._GATE_V2_NOT_ASKED % ("小测", "小测", "小测", "小测")) in sys10a
    and "（处境：「小测」上一条消息发在5分钟前。）" in sys10a
    and dm10a.hist_calls == [A.hist_lines_v2() + 2],
    (dm10a.hist_calls, sys10a[-160:]))
_gv2, sys10b, dm10b = gate_v2(group_msg("你是？"), last_age=45, not_asked=True)
chk("10b 挂了 _not_asked=True＋_bot_last_age→复用、不再取历史",
    "（处境：「小测」刚刚才发过话。）" in sys10b and dm10b.hist_calls == [],
    (dm10b.hist_calls, sys10b[-120:]))
_gv3, sys10c, dm10c = gate_v2(group_msg("在吗", chat_type="contact",
                                        chat_id="88001"))
chk("10c 私聊：无规则句、无「（处境：」、不取历史",
    (A._GATE_V2_NOT_ASKED % ("小测", "小测", "小测", "小测")) not in sys10c
    and "（处境：" not in sys10c and dm10c.hist_calls == [],
    (dm10c.hist_calls, sys10c[:100]))
_gv4, sys10d, dm10d = gate_v2(group_msg("看看这图"), not_asked=False)
chk("10d 不注入（挂 _not_asked=False）：group=False 拼法与 22ebe2c 逐字相同、不取历史",
    sys10d == ((A._GATE_V2_HEAD % ("小测", "小测"))
               + (A._GATE_V2_TAIL % "N 或 Y"))
    and dm10d.hist_calls == [],
    (dm10d.hist_calls, sys10d[:100]))
_gv5, sys10e, dm10e = gate_v2(group_msg("看看这图"),
                              dm=NullDaemon(history=HIST_NOY))
chk("10e 键不存在＋历史无「你」：自算一次（取 hist_lines+2 条）、注入关、拼法与 22ebe2c 相同",
    sys10e == ((A._GATE_V2_HEAD % ("小测", "小测"))
               + (A._GATE_V2_TAIL % "N 或 Y"))
    and dm10e.hist_calls == [A.hist_lines_v2() + 2],
    (dm10e.hist_calls, sys10e[:100]))
_gv6, sys10f, dm10f = gate_v2(group_msg("你们看这个视频了吗"),
                              dm=NullDaemon(history=HIST_NIMEN))
chk("10f 「你们…」当前条与历史→不注入：与改前不注入拼法逐字相同、无「（处境：」",
    sys10f == ((A._GATE_V2_HEAD % ("小测", "小测"))
               + (A._GATE_V2_TAIL % "N 或 Y"))
    and "（处境：" not in sys10f
    and dm10f.hist_calls == [A.hist_lines_v2() + 2],
    (dm10f.hist_calls, sys10f[:100]))

# ================= 11：_interrupt_gate =================


def intr(msg, persona="小测", dm=None):
    rec = []

    def _cg(ms, t="", budget_sec=200, **kw):
        rec.append(ms[0]["content"])
        return "gm", "Y"

    dm = dm or NullDaemon(history=HIST_GATE)
    with patched(A, call_glm_with_fallback=_cg, vision_enabled=lambda: False,
                 vision_mode=lambda: "ask", out=_cap_out):
        A._interrupt_gate(dm, msg, persona)
    return rec[0] if rec else ""


sys11a = intr(group_msg("你是？"))
chk("11a 旧闸门群聊：system 含规则句与「（处境：」",
    (A._GATE_V2_NOT_ASKED % ("小测", "小测", "小测", "小测")) in sys11a
    and "（处境：「小测」上一条消息发在5分钟前。）" in sys11a
    and sys11a.index("（处境：") < sys11a.index("宁可 N。"),
    sys11a[-200:])
sys11b = intr(group_msg("在吗", chat_type="contact", chat_id="88001"))
chk("11b 旧闸门私聊：无规则句、无「（处境：」",
    "另有一种容易看错的情况" not in sys11b and "（处境：" not in sys11b)
sys11c = intr(group_msg("看看这图"), dm=NullDaemon(history=HIST_NOY))
chk("11c 旧闸门不注入（当前条与最近的话都无「你」）：无规则段、无处境句、原句完整",
    (A._GATE_V2_NOT_ASKED % ("小测", "小测", "小测", "小测")) not in sys11c
    and "（处境：" not in sys11c
    and "宁可 N。只输出 Y 或 N，不要其他任何字。" in sys11c, sys11c[-120:])

# ================= 12/13：_build_messages_impl 防插嘴段 =================


def build(msg, history=None, cfg=None, v2=True):
    kw = {"PROMPT_V2_FORCE": v2, "load_json_const": _cfg_ljc(cfg or {}),
          "REPLY_V2_FORCE": v2, "REPLY_JSON_FORCE": v2}
    hs = HIST_GATE if history is None else history
    with patched(A, **kw):
        A._TOPIC_LAST.clear()
        return A.build_messages(NullDaemon(history=hs), msg, ctx_k=32)


m12a = group_msg("你是？")
msgs12a, _ = build(m12a)
sys12a = msgs12a[0]["content"]
chk("12a 群聊 chat_random（anti 默认开）：system 含 _ANTI_NOT_ASKED 与「（你的处境：」（机器人 5 分钟前发过话）",
    A._ANTI_NOT_ASKED in sys12a
    and "（你的处境：你上一条消息发在5分钟前" in sys12a, sys12a[:120])
chk("12a' 注入与否挂到 msg['_not_asked']（当前这条带「你」→True）",
    m12a.get("_not_asked") is True and m12a.get("_bot_last_age") == 300)
msgs12b, _ = build(group_msg("看这个", trig="at"))
sys12b = msgs12b[0]["content"]
chk("12b 群聊 at 触发：system 不含这两段",
    A._ANTI_NOT_ASKED not in sys12b and "（你的处境：" not in sys12b)
msgs12c, _ = build(group_msg("在吗", chat_type="contact", chat_id="88001"))
sys12c = msgs12c[0]["content"]
chk("12c 私聊 chat_random：system 不含这两段",
    A._ANTI_NOT_ASKED not in sys12c and "（你的处境：" not in sys12c)
msgs12d, _ = build(group_msg("你是？"), v2=False)
sys12d = msgs12d[0]["content"]
chk("12d 非 v2 路径群聊 chat_random：同样含规则与事实（自己取历史）",
    A._ANTI_NOT_ASKED in sys12d and "（你的处境：" in sys12d)
m12e = group_msg("看看这图")
msgs12e, _ = build(m12e, history=HIST_NOY)
sys12e = msgs12e[0]["content"]
chk("12e 不注入（当前条与最近的话都无「你」）：system 无新增三段、原锚点相邻、msg 挂 _not_asked=False",
    A._ANTI_NOT_ASKED not in sys12e
    and "多半不是在问你——那就不接" not in sys12e
    and "（你的处境：" not in sys12e
    and "- 话题与你无关，你本来不会想说这句话\n- 是其他两个人" in sys12e
    and m12e.get("_not_asked") is False)
msgs13, _ = build(group_msg("你是？"),
                  cfg={"chat_anti_interrupt": False, "chat_interesting": True})
sys13 = msgs13[0]["content"]
chk("13 anti 关 interesting 开：system 含「多半不是在问你」与「（你的处境：」",
    "多半不是在问你" in sys13 and "（你的处境：" in sys13
    and _ANTI_SENTENCE in sys13, sys13[:120])
m13b = group_msg("看看这图")
msgs13b, _ = build(m13b, history=HIST_NOY,
                   cfg={"chat_anti_interrupt": False, "chat_interesting": True})
sys13b = msgs13b[0]["content"]
chk("13b interesting 分支不注入：原句锚点相邻、无新增句、无处境句、msg 挂 _not_asked=False",
    "就正常回复；如果与你无关、接不上话、或没必要掺和，只输出 [SKIP]" in sys13b
    and _ANTI_SENTENCE not in sys13b
    and "（你的处境：" not in sys13b
    and m13b.get("_not_asked") is False, sys13b[:120])

# ================= 收尾 =================

if _SMOKE_OWN_DATA_DIR:
    shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)

print("\n== 结果: %s ==" % ("全部通过" if not fails else "失败 %d 项" % len(fails)))
sys.exit(1 if fails else 0)
