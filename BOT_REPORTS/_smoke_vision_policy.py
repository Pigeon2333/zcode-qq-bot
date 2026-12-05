# -*- coding: utf-8 -*-
"""冒烟：纯图判定规则 + 看图分寸 + 带图回复走策略层（2026-12-03）。

规格：派单 B1–B2、C1–C5 与「测试」清单 1–10。用例与规格对应：

  1  _img_only_msg：[图片]/[图片2]/[图片1] [图片2]/空串（带图）→ 真；
     看这个 [图片] → 假；不带图 → 假                                  [C1]
  2  _gate_system(p, img_only=False) 与常量拼接逐字相同（2026-12-04 起
     group=True 默认在 TAIL 前多插 _GATE_V2_NOT_ASKED 一段）；img_only=True
     含 _GATE_V2_IMGONLY、位置在 E 与 TAIL 之间；E 不可用时无「输出 E」  [C2]
  3  _reply_gate_v2：ask＋纯图 → 带规则；ask＋配字带图 / all＋纯图 /
     all_prob＋纯图 → 不带                                            [C3]
  4  _generate_reply_v2(vision=…) 结构化输出开：gate=E → call_vision 的
     系统提示 = 原系统提示 + json_rule_text + _GATE_E_NOTE_JSON（逐字）；
     返回带 [回应:…] 无正文；状态 ok；纯文字链零调用；gate=Y + say → 正文 [B1]
  5  _vision_state：_VisionNothing → (None,None)/"nothing"；RuntimeError →
     (None,None)/"fail"/_vision_err 有值                              [B1]
  6  看图模式长度压缩重试也走 call_vision（带图）；重试抛异常 → 保留第一次
     回复、不抛出                                                     [B1]
  7  _process_impl 集成：v2 开 + 判定 E + 图 → 只挂表情不发文字；判定 Y +
     say → 发文字；_VisionNothing → 文字链 _generate_reply_v2 被调一次且
     不带 vision；看图失败 + chat_random + ask → FAIL_SKIP 沉默；看图失败
     + at → 落文字链且 messages 带 _VISION_FAIL_NOTE_TAIL              [B2]
  8  call_vision：非记录路径 user 文本以新 _ground 结尾（含「别看图说话」）；
     记录路径的注含 _VISION_TACT；模块源码无「回复要体现你真的看懂了图」  [C4]
  9  vision=None 守卫：gate=Y 时传给 call_glm_with_fallback 的系统提示 =
     原系统提示 + JSON 规则 + _GATE_Y_NOTE，无任何多余文字              [B1]
  10 页面：qq_admin_ui 源码含新加的那句；_ui_jscheck.py 通过           [C5]

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录（照
_smoke_vision_look.py 的做法）；全部模型调用打桩，零联网、不起服务。
用法：python BOT_REPORTS/_smoke_vision_policy.py
"""
import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）
_SMOKE_OWN_DATA_DIR = None
if not os.environ.get("QQBOT_DATA_DIR"):
    _SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_vpol_iso_")
    os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:150] if extra else ""))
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


ALOG = []


class _RTFake(object):
    def __init__(self):
        self.pinned = None
        self.cooldowns = {}
        self.current = None

    def cooldown(self, k, sec=0):
        self.cooldowns[k] = time.time() + max(0, sec)

    def set_current(self, m, kid=None):
        self.current = m


class NullDaemon(object):
    def __init__(self, history=None):
        self._history = list(history or [])
        self.acked = []
        self.sent = []
        self.reactions = []

    def history(self, chat_type, chat_id, limit=30):
        return self._history[-limit:] if limit else list(self._history)

    def ack(self, ids):
        self.acked += list(ids)

    def send(self, chat_type, chat_id, texts, reply_message_id=None):
        self.sent.append(list(texts))

    def set_msg_reaction(self, mid, emoji, first=False):
        self.reactions.append((mid, emoji))
        return True, "ok"

    _seq = 0
    _items = []

    def observe(self, since=0):
        return (self._seq, self._items)

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False, "error": "smoke: no side effects"}
        return _noop


def group_msg(text, mid, trig="chat_random", sender="777", msg_id=7001, **kw):
    m = {"id": msg_id, "chat_type": "group", "chat_id": "555001",
         "chat_name": "冒烟群", "sender_id": sender, "sender_name": "小张",
         "text": text, "trigger_reason": trig, "message_id": mid,
         "image_urls": [], "at_me": False, "at_users": [], "has_reply": False,
         "reply_to": None, "reply_text": "", "face_count": 0}
    m.update(kw)
    return m


# ---------------- 1：_img_only_msg ----------------

chk("1a [图片]（带图）→ 真",
    A._img_only_msg(group_msg("[图片]", 7001, image_urls=["u"])) is True)
chk("1b [图片2] → 真",
    A._img_only_msg(group_msg("[图片2]", 7002, image_urls=["u"])) is True)
chk("1c [图片1] [图片2] → 真",
    A._img_only_msg(group_msg("[图片1] [图片2]", 7003, image_urls=["u"])) is True)
chk("1d 空文字（带图）→ 真",
    A._img_only_msg(group_msg("", 7004, image_urls=["u"])) is True)
chk("1e 看这个 [图片] → 假",
    A._img_only_msg(group_msg("看这个 [图片]", 7005, image_urls=["u"])) is False)
chk("1f 不带图 → 假",
    A._img_only_msg(group_msg("[图片]", 7006)) is False)

# ---------------- 2：_gate_system 拼接 ----------------

with patched(A, _react_allowed=lambda: True, react_only_on=lambda: True):
    P = "小智"
    g_off = A._gate_system(P, img_only=False)
    # 「不是在问你」规则（2026-12-04）：group=True（默认）在 TAIL 之前多插
    # _GATE_V2_NOT_ASKED 一段——期望拼接跟着加这一段
    g_e_expect = ((A._GATE_V2_HEAD % (P, P)) + A._GATE_V2_E
                  + (A._GATE_V2_NOT_ASKED % (P, P, P, P))
                  + (A._GATE_V2_TAIL % "N、E 或 Y"))
    chk("2a img_only=False 与常量拼接逐字相同（E 可用，含群聊规则段）",
        g_off == g_e_expect, repr(g_off)[:100])
    g_on = A._gate_system(P, img_only=True)
    g_on_expect = (g_e_expect[:len((A._GATE_V2_HEAD % (P, P)) + A._GATE_V2_E)]
                   + (A._GATE_V2_IMGONLY % "，只想表示看到了输出 E")
                   + (A._GATE_V2_NOT_ASKED % (P, P, P, P))
                   + (A._GATE_V2_TAIL % "N、E 或 Y"))
    chk("2b img_only=True 逐字等于 HEAD+E+IMGONLY(%E)+规则段+TAIL",
        g_on == g_on_expect, repr(g_on)[:100])
    chk("2c IMGONLY 的文本位置在 E 与 TAIL 之间",
        g_on.index("不用说话，回个表情就够") < g_on.index("没配字的图默认不接")
        < g_on.index("Y：接话"))
    chk("2d E 可用时 IMGONLY 里带「只想表示看到了输出 E」",
        "只想表示看到了输出 E" in g_on)
with patched(A, _react_allowed=lambda: True, react_only_on=lambda: False):
    g_no_e = A._gate_system(P, img_only=True)
    chk("2e E 不可用：无 E 行、IMGONLY 那句里没有「输出 E」",
        "回个表情就够" not in g_no_e and "输出 E" not in g_no_e
        and "没配字的图默认不接" in g_no_e
        and (A._GATE_V2_IMGONLY % "") in g_no_e, repr(g_no_e)[:100])
    chk("2e' img_only=False 仍与 E 不可用形态逐字相同",
        A._gate_system(P) == ((A._GATE_V2_HEAD % (P, P))
                              + (A._GATE_V2_NOT_ASKED % (P, P, P, P))
                              + (A._GATE_V2_TAIL % "N 或 Y")))

# ---------------- 3：_reply_gate_v2 按 ask＋纯图传规则 ----------------


def run_gate(msg, mode):
    """打桩 call_glm_with_fallback 收集判定请求里的系统提示。"""
    rec = {"sys": []}

    def _cg(messages, text_ctx="", budget_sec=None, route="reply"):
        rec["sys"].append(messages[0]["content"])
        return "gm", "Y"

    with patched(A, call_glm_with_fallback=_cg,
                 vision_enabled=lambda: True, vision_mode=lambda: mode,
                 gate_v2_lean_history_on=lambda: False,
                 out=lambda l: None):
        A._reply_gate_v2(NullDaemon(), msg, [{"role": "system", "content": "S"},
                                             {"role": "user", "content": "U"}], "P")
    return rec


m_imgonly = group_msg("[图片]", 7101, image_urls=["u"])
chk("3a ask＋纯图：判定提示词带「默认不接」规则",
    "没配字的图默认不接" in run_gate(m_imgonly, "ask")["sys"][0])
m_captioned = group_msg("看这个 [图片]", 7102, image_urls=["u"])
chk("3b ask＋配字带图：不带规则",
    "没配字的图默认不接" not in run_gate(m_captioned, "ask")["sys"][0])
chk("3c all＋纯图：不带规则",
    "没配字的图默认不接" not in run_gate(m_imgonly, "all")["sys"][0])
chk("3d all_prob＋纯图：不带规则",
    "没配字的图默认不接" not in run_gate(m_imgonly, "all_prob")["sys"][0])

# ---------------- 4/5/6/9 共用：_generate_reply_v2 直接打桩面 ----------------

JSON_E = ('{"want":1,"say":[],"emoji":128077,"memory":[],"wait":false,'
          '"voice":false,"sticker":null,"quiet_minutes":null,"actions":[]}')


def gen_v2(msg, gate, vision, cv_side, chat_max=0):
    """真实 _generate_reply_v2：call_vision 桩按调用序号出牌（函数或异常），
    call_glm_with_fallback 桩记录请求并返回固定 JSON（由各用例断言零调用）。
    time 替身零耗时并计数（R1：看图首调失败应 sleep 零次）。"""
    rec = {"vmsgs": [], "glm_msgs": [], "raised": None, "ret": None, "n": 0,
           "sleeps": 0}
    _slp = types.SimpleNamespace(n=0)

    def _t_sleep(_s):
        _slp.n += 1

    def _cv(messages, image_urls, daemon=None, record=False):
        rec["n"] += 1
        rec["vmsgs"].append({"sys": messages[0]["content"],
                             "user": messages[1]["content"],
                             "urls": list(image_urls or []), "record": record})
        side = cv_side(rec["n"])
        if isinstance(side, Exception):
            raise side
        return "vm", side

    def _cg(messages, *a, **k):
        rec["glm_msgs"].append([dict(m) for m in messages])
        return "gm", JSON_Y

    with patched(A, reply_json_on=lambda: True,
                 chat_max_len=lambda: chat_max,
                 _react_allowed=lambda: True, react_only_on=lambda: True,
                 call_vision=_cv, call_glm_with_fallback=_cg,
                 time=types.SimpleNamespace(sleep=_t_sleep, time=time.time),
                 out=lambda l: ALOG.append(str(l))):
        try:
            rec["ret"] = A._generate_reply_v2(NullDaemon(), msg,
                                              [{"role": "system", "content": "SYS"},
                                               {"role": "user", "content": "BODY"}],
                                              gate=gate, **({"vision": vision}
                                                            if vision is not None
                                                            else {}))
        except Exception as e:
            rec["raised"] = e
        rec["sleeps"] = _slp.n
        # 期望系统提示必须在同一打桩面里算（json_rule_text 跟着开关走）
        rec["expect_rule"] = A.json_rule_text(msg)
    return rec


# 4：gate=E，结构化输出，call_vision 返回 want=1 的 JSON
msg4 = group_msg("看这个", 7201, image_urls=["u"])
rec4 = gen_v2(msg4, "E", (["u"], False), lambda n: JSON_E)
chk("4a 系统提示 = SYS + json_rule_text(msg) + _GATE_E_NOTE_JSON（逐字相等）",
    rec4["vmsgs"] and rec4["vmsgs"][0]["sys"]
    == "SYS" + rec4["expect_rule"] + A._GATE_E_NOTE_JSON,
    repr(rec4["vmsgs"][-1]["sys"][-60:]) if rec4["vmsgs"] else "no call")
chk("4b 带图（urls/record 原样传入 call_vision）",
    rec4["vmsgs"][0]["urls"] == ["u"] and rec4["vmsgs"][0]["record"] is False)
chk("4c 返回解析成旧协议：带 [回应:128077]、没有正文",
    rec4["raised"] is None and rec4["ret"] == ("vm", "[回应:128077]"),
    repr(rec4["ret"]))
chk("4d 状态 ok；纯文字链零调用",
    msg4["_vision_state"] == "ok" and rec4["glm_msgs"] == []
    and "_vision_err" not in msg4)

# 4'：gate=Y + say 一句 → 返回正文
JSON_Y = ('{"want":2,"say":["这颜色跟假的一样"],"emoji":null,"memory":[],'
          '"wait":false,"voice":false,"sticker":null,"quiet_minutes":null,'
          '"actions":[]}')
msg4b = group_msg("看这个", 7202, image_urls=["u"])
rec4b = gen_v2(msg4b, "Y", (["u"], False), lambda n: JSON_Y)
chk("4e gate=Y：系统提示 = SYS + JSON 规则 + _GATE_Y_NOTE（逐字）",
    rec4b["vmsgs"][0]["sys"]
    == "SYS" + rec4b["expect_rule"] + A._GATE_Y_NOTE)
chk("4f gate=Y + say → 返回正文、状态 ok",
    rec4b["ret"] == ("vm", "这颜色跟假的一样") and msg4b["_vision_state"] == "ok",
    repr(rec4b["ret"]))

# ---------------- 5：_vision_state（nothing / fail） ----------------

msg5a = group_msg("[合并转发记录]", 7301, image_urls=["u"],
                  **{"_fwd_record": True})
rec5a = gen_v2(msg5a, "", (["u"], True),
               lambda n: A._VisionNothing("全是 GIF"))
chk("5a _VisionNothing → (None, None)、状态 nothing",
    rec5a["raised"] is None and rec5a["ret"] == (None, None)
    and msg5a["_vision_state"] == "nothing", (rec5a["ret"], msg5a.get("_vision_state")))
msg5b = group_msg("看这个", 7302, image_urls=["u"])
rec5b = gen_v2(msg5b, "", (["u"], False),
               lambda n: RuntimeError("视觉调用：图片全部获取失败"))
chk("5b RuntimeError → (None, None)、状态 fail、_vision_err 有值",
    rec5b["raised"] is None and rec5b["ret"] == (None, None)
    and msg5b["_vision_state"] == "fail"
    and "视觉调用：图片全部获取失败" in str(msg5b.get("_vision_err") or ""),
    (rec5b["ret"], msg5b.get("_vision_err")))
chk("5c 首调看图失败：call_vision 恰好被调 1 次、time.sleep 零调用（旧直通路径行为）",
    rec5b["n"] == 1 and rec5b["sleeps"] == 0,
    (rec5b["n"], rec5b["sleeps"]))

# ---------------- 6：看图模式下长度压缩重试仍走 call_vision ----------------

LONG_SAY = "这段话故意写得特别长" * 12   # 132 字，远超 60 上限
JSON_LONG = ('{"want":2,"say":["%s"],"emoji":null,"memory":[],"wait":false,'
             '"voice":false,"sticker":null,"quiet_minutes":null,"actions":[]}'
             % LONG_SAY)
JSON_SHORT = ('{"want":2,"say":["短句"],"emoji":null,"memory":[],"wait":false,'
              '"voice":false,"sticker":null,"quiet_minutes":null,"actions":[]}')
msg6 = group_msg("看看", 7401, image_urls=["u"])
rec6 = gen_v2(msg6, "", (["u"], False), lambda n: JSON_LONG if n == 1 else JSON_SHORT,
              chat_max=60)
chk("6a 压缩重试也走 call_vision（两次都带图）、纯文字链零调用",
    rec6["n"] == 2 and all(v["urls"] == ["u"] for v in rec6["vmsgs"])
    and rec6["glm_msgs"] == [], (rec6["n"], rec6["glm_msgs"]))
chk("6b 压缩后的回复生效",
    rec6["ret"] == ("vm", "短句") and msg6["_vision_state"] == "ok",
    repr(rec6["ret"]))
msg6b = group_msg("看看", 7402, image_urls=["u"])
rec6b = gen_v2(msg6b, "", (["u"], False),
               lambda n: JSON_LONG if n == 1
               else RuntimeError("视觉调用：模型链全部不可用"),
               chat_max=60)
chk("6c 压缩重试抛异常 → 保留第一次回复、不抛出",
    rec6b["raised"] is None and rec6b["ret"] == ("vm", LONG_SAY)
    and msg6b["_vision_state"] == "ok", repr(rec6b["ret"]))

# ---------------- 9：vision=None 守卫 ----------------

msg9 = group_msg("在吗", 7501, trig="at")
rec9 = gen_v2(msg9, "Y", None, lambda n: JSON_Y)
chk("9 gate=Y 不带 vision：系统提示 = SYS + JSON 规则 + _GATE_Y_NOTE，无多余文字",
    len(rec9["glm_msgs"]) == 1
    and rec9["glm_msgs"][0][0]["content"]
    == "SYS" + rec9["expect_rule"] + A._GATE_Y_NOTE,
    repr(rec9["glm_msgs"][0][0]["content"][-60:]) if rec9["glm_msgs"] else "no call")
chk("9' vision=None 时 call_vision 零调用",
    rec9["vmsgs"] == [] and rec9["raised"] is None
    and rec9["ret"] == ("gm", "这颜色跟假的一样"), repr(rec9["ret"]))

# ---------------- 7：_process_impl 集成 ----------------


def run_case(msg, gate, cv_side):
    """process() 统一打桩面（照 _smoke_vision_look.run_case，_generate_reply_v2
    真身参与）：call_vision 桩按序出牌；call_glm_with_fallback 桩记录请求并
    返回固定文本（文字链「不带 vision」由 call_vision 调用次数钉住）。"""
    rec = {"vcalls": [], "caps": [], "contents": [], "glm": []}

    def _cv(messages, image_urls, daemon=None, record=False):
        rec["vcalls"].append({"urls": list(image_urls or []), "record": record,
                              "content": messages[1]["content"]})
        side = cv_side(len(rec["vcalls"]))
        if isinstance(side, Exception):
            raise side
        return "vm", side

    def _bm(daemon, m, ctx_k=32):
        msgs = [{"role": "system", "content": "SYS"},
                {"role": "user", "content": "BODY"}]
        rec["contents"].append(msgs[1]["content"])
        return msgs, "P"

    def _cg(messages, *a, **k):
        rec["glm"].append([dict(m) for m in messages])
        return "gm", ('{"want":2,"say":["纯文本回复"],"emoji":null,"memory":[],'
                      '"wait":false,"voice":false,"sticker":null,'
                      '"quiet_minutes":null,"actions":[]}')

    def _ce(chat_type, chat_id, mid, urls, front=False, allowed=None):
        rec["caps"].append((mid, list(urls or []), front))

    stubs = dict(build_messages=_bm, call_vision=_cv,
                 call_glm_with_fallback=_cg,
                 _caption_enqueue=_ce,
                 _caption_get=lambda *a, **k: None,
                 reply_v2_on=lambda: True,
                 reply_json_on=lambda: True,
                 vision_enabled=lambda: True,
                 vision_mode=lambda: "ask",
                 vision_caption_on=lambda: False,
                 vision_prob=lambda: 0.0,
                 chat_anti_interrupt_enabled=lambda: True,
                 lean_ctx_on=lambda: True,
                 chat_max_len=lambda: 0,
                 _react_allowed=lambda: True,
                 react_only_on=lambda: True,
                 web_search_enabled=lambda: False,
                 owner_qq=lambda: "10086",
                 reaction_allowed=lambda: (True, ["129"]),
                 _reply_gate_v2=lambda daemon, m, messages, persona: gate,
                 _log_context_dump=lambda *a, **k: None)
    dm = NullDaemon()
    with patched(A, out=lambda line: ALOG.append(str(line)),
                 log_usage=lambda *a, **k: None):
        A.PLUGIN_HOST.on_message_all = lambda msg: None
        A.PLUGIN_HOST.daemon = dm
        with patched(A, **stubs):
            n0 = len(ALOG)
            A.process(dm, msg)
            rec["log"] = ALOG[n0:]
    rec["dm"] = dm
    return rec


def _v2_recorder(daemon, m, messages, gate="", vision=None):
    ALOG.append("_V2_CALL vision=%s" % ("None" if vision is None else "SET"))
    ALOG.append("_V2_CONTENT " + str(messages[1]["content"])[-220:])
    return "m2", "纯文本回复"


# 7a：v2 开 + 判定 E + 图 → 只挂表情、不发文字（表情用白名单里的 129——
# 生产正则只认 1–4 位 id，128077 这类六位数本就不当表情标记）
JSON_E129 = ('{"want":1,"say":[],"emoji":129,"memory":[],"wait":false,'
             '"voice":false,"sticker":null,"quiet_minutes":null,"actions":[]}')
msg7a = group_msg("[图片]", 7601, image_urls=["u"], msg_id=7601)
r7a = run_case(msg7a, "E", lambda n: JSON_E129)
chk("7a 判定 E：只挂表情不发文字（reaction-only 出口）",
    r7a["dm"].sent == [] and msg7a.get("_img_out") == "reaction"
    and msg7a.get("_vision_state") is None,
    (r7a["dm"].sent, msg7a.get("_img_out"), r7a["dm"].reactions))
chk("7a' 表情回应挂到了触发消息上",
    r7a["dm"].reactions and str(r7a["dm"].reactions[0][1]) == "129",
    r7a["dm"].reactions)

# 7b：判定 Y + say 一句 → 发文字
msg7b = group_msg("[图片]", 7602, image_urls=["u"], msg_id=7602)
r7b = run_case(msg7b, "Y", lambda n: JSON_Y)
chk("7b 判定 Y + say：文字发出、看过图（call_vision 带 record=False）",
    any("这颜色跟假的一样" in t for tl in r7b["dm"].sent for t in tl)
    and len(r7b["vcalls"]) == 1 and r7b["vcalls"][0]["record"] is False,
    (r7b["dm"].sent, r7b["vcalls"]))

# 7c：_VisionNothing → 不算失败、走文字链（_generate_reply_v2 真身第二次
# 调用不带 vision：call_vision 仍只有识图那一次，文字链走 call_glm_with_fallback）
msg7c = group_msg("[图片]", 7603, image_urls=["u"], msg_id=7603)
r7c = run_case(msg7c, "Y", lambda n: A._VisionNothing("全是 GIF"))
chk("7c _VisionNothing：不算失败、走文字链、识图只调一次（重试不带图）",
    len(r7c["vcalls"]) == 1 and len(r7c["glm"]) == 1
    and any("纯文本回复" in t for tl in r7c["dm"].sent for t in tl)
    and not any("AGENT_VISION_FAIL_SKIP" in l for l in r7c["log"])
    and not any("系统注·重要更正" in c for tl in r7c["glm"] for c in
                [m["content"] for m in tl if m.get("role") == "user"]),
    (r7c["vcalls"], [x["content"] for x in r7c["glm"][0]]) if r7c["glm"] else "-")

# 7d：看图失败 + chat_random + ask → FAIL_SKIP 沉默
msg7d = group_msg("哈哈哈", 7604, image_urls=["u"], msg_id=7604)
r7d = run_case(msg7d, "Y",
               lambda n: RuntimeError("视觉调用：图片全部获取失败"))
chk("7d 看图失败（ask+闲聊抽样）：FAIL_SKIP、不发文字",
    r7d["dm"].sent == [] and msg7d["id"] in r7d["dm"].acked
    and any("AGENT_VISION_FAIL_SKIP" in l and "ask 档看图失败" in l
            for l in r7d["log"]), r7d["log"])

# 7e：看图失败 + at → 落文字链、messages 带更正注、文字链不带 vision
msg7e = group_msg("看看这个", "7605", trig="at", at_me=True,
                  image_urls=["u"], msg_id=7605)
r7e = run_case(msg7e, "Y",
               lambda n: RuntimeError("视觉调用：图片全部获取失败"))
chk("7e 看图失败+at：识图只调一次（无外层重试）、文字链走纯文字链（不带 vision）",
    len(r7e["vcalls"]) == 1 and len(r7e["glm"]) == 1,
    (len(r7e["vcalls"]), len(r7e["glm"])))
chk("7e' 落文字链的 messages 带更正注（_VISION_FAIL_NOTE_TAIL）",
    any(m.get("role") == "user" and A._VISION_FAIL_NOTE_TAIL in str(m.get("content"))
        for m in r7e["glm"][0]),
    [str(m.get("content"))[-80:] for m in r7e["glm"][0]] if r7e["glm"] else "-")
chk("7e'' 更正注语义：如实说图没加载",
    any(m.get("role") == "user" and "系统注·重要更正" in str(m.get("content"))
        and "没有传到你这边" in str(m.get("content")) for m in r7e["glm"][0]))
chk("7e''' _vision_state/_vision_err 用完即清（R2）",
    "_vision_state" not in msg7e and "_vision_err" not in msg7e,
    (msg7e.get("_vision_state"), msg7e.get("_vision_err")))

# ---------------- 8：call_vision 的随图系统注 ----------------


def run_cv_real(urls, record=False):
    """走真实 call_vision：本地化桩恒成功、模型桩 200，带回视觉请求。"""
    rec = {"attempts": [], "raised": None, "ret": None}

    def _attempt(m, kv, vmsgs, th, mt):
        rec["attempts"].append(vmsgs)
        return (200, {"choices": [{"message": {"content": "看到了"}}]})

    with patched(A, out=lambda l: None, log_usage=lambda *a, **k: None,
                 RT=_RTFake(),
                 glm_chat=lambda *a, **k: (_ for _ in ()).throw(
                     AssertionError("离线冒烟不应直接调 glm_chat")),
                 vision_model=lambda: "vm-x",
                 _vision_candidates=lambda pref: [("k1", "KEY", "vm-x", 0, 0)],
                 resolve_thinking=lambda m, t="", route="reply": ({}, 600),
                 _img_to_datauri=lambda u, daemon=None:
                 "data:image/png;base64,AAA",
                 _vision_attempt=_attempt):
        try:
            rec["ret"] = A.call_vision(
                [{"role": "system", "content": "SYS"},
                 {"role": "user", "content": "BODY"}], list(urls), record=record)
        except Exception as e:
            rec["raised"] = e
    return rec


rec8 = run_cv_real(["https://img.example/a.jpg"])
_u8 = rec8["attempts"][0][1]["content"][0]["text"]
chk("8a 非记录路径：user 文本以新 _ground 结尾（TACT+右括号收尾）",
    _u8.startswith("BODY") and _u8.endswith(A._VISION_TACT + "）")
    and "别看图说话" in _u8 and "先看懂图再回" in _u8
    and "想买这个\"指的是遮光罩" in _u8, _u8[-80:])
chk("8a' 旧句「回复要体现你真的看懂了图」不再出现",
    "回复要体现你真的看懂了图" not in _u8)
REC_TEXT8 = "[合并转发记录，2条]\n张三: 看这个 [图片1]\n李四: 好 [图片2]"
rec8b = run_cv_real(["https://img.example/r1.jpg",
                     "https://img.example/r2.jpg"], record=True)
_u8b = rec8b["attempts"][0][1]["content"][0]["text"]
chk("8b 记录路径：映射注 + TACT 收尾",
    "（系统注：下方附的 2 张图按顺序是记录里的 [图片1]、[图片2]；" in _u8b
    and _u8b.endswith(A._VISION_TACT + "）") and "别看图说话" in _u8b,
    _u8b[-80:])
_src8 = open(os.path.join("plugins", "qq-bot", "scripts", "qq_bot_agent.py"),
             encoding="utf-8").read()
chk("8c 模块源码里不再有「回复要体现你真的看懂了图」",
    "回复要体现你真的看懂了图" not in _src8)

# ---------------- 10：管理台页面 ----------------

_ui10 = open(os.path.join("plugins", "qq-bot", "scripts", "qq_admin_ui.py"),
             encoding="utf-8").read()
chk("10a 页面源码含新加的那句（ask 档说明）",
    "群里没配字的图默认不接，除非上下文明确在等这张图" in _ui10)
_r10 = subprocess.run([sys.executable, "BOT_REPORTS/_ui_jscheck.py"],
                      capture_output=True, text=True,
                      env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1",
                               PYTHONIOENCODING="utf-8"))
chk("10b _ui_jscheck.py 通过（node --check 全部 script 块）",
    _r10.returncode == 0, _r10.stdout.strip().splitlines()[-1:]
    if _r10.stdout.strip() else repr(_r10.stderr[:120]))

# ---------------- 收尾 ----------------

if _SMOKE_OWN_DATA_DIR:
    shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)

print("\n== 结果: %s ==" % ("全部通过" if not fails else "失败 %d 项" % len(fails)))
sys.exit(1 if fails else 0)
