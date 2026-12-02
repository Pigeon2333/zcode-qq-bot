# -*- coding: utf-8 -*-
"""冒烟：互聊试探先看图（botloop_probe 分支接视觉，2026-12-01 用户原则——
只要决定回复一条带图消息，就必须先看图再回；试探此前不看图就开口）。

覆盖（派单 A4/A5）：
  PV1  带图+识图开+无 _vcap → call_vision 恰一次、参数正确（messages 同一对象、
       原图 urls、daemon、record 按 _fwd_record）、试探文字来自识图回复、
       文本链零调用、AGENT_VISION_GO（trigger=botloop_probe）、asked 照旧。
  PV1b 识图回复混控制标记 → 照旧过 parse_reply 清洗再发送。
  PV2  识图抛异常 → AGENT_VISION_FALLBACK、文本链被调、更正注在
       messages[1] 末尾（逐字节）、试探照发（试探问的是对方是不是 AI，
       不依赖图的内容）、asked 照旧。
  PV3  _VisionNothing（转发记录全是 GIF 表情）→ 文本链、无更正注、不算失败。
  PV4  识图回复为空 → 走文本链、无 FALLBACK（空回复不是异常）。
  PV5  已有 _vcap → 不调识图。
  PV6  识图总开关关 → 不调识图。
  PV7  不带图 → 不调识图。
  PV8  识图回复含 [SKIP] → 不发送、daemon 记 precheck=True、
       AGENT_BOTLOOP_PROBE_NOSND。
  PV9  更正注抽函数前后逐字节一致：_vision_fail_note 拼出的 messages[1]
       与旧内联代码逐字节相同；非字符串 content 不动、不外抛。
  PV10 转发记录试探：_fwd_record 就地判定 → call_vision(record=True)、
       GO 日志 record=1。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录；模型调用
（预判/识图/文本链）全部打桩，零联网、不起服务、不写 ~/.zcode-qq-bot。
用法：python BOT_REPORTS/_smoke_botloop_probe_vision.py
"""
import contextlib
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）
_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_probe_vis_iso_")
os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:160] if extra else ""))
    if cond:
        n_pass += 1
    else:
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


class NullDaemon(object):
    """agent 侧桩：只带 probe 分支会用到的方法，其余 no-op。"""

    def __init__(self, history=None):
        self._history = list(history or [])
        self.acked = []
        self.sent = []
        self.reports = []

    def history(self, chat_type, chat_id, limit=30):
        return self._history[-limit:] if limit else list(self._history)

    def ack(self, ids):
        self.acked += list(ids)

    def send(self, chat_type, chat_id, texts, reply_message_id=None):
        self.sent.append(list(texts))

    def botloop_report(self, chat_type, chat_id, sender_id, confirmed,
                       cooldown_min, **kw):
        self.reports.append({"chat_type": chat_type, "chat_id": chat_id,
                             "sender_id": sender_id, "confirmed": confirmed,
                             "cooldown_min": cooldown_min, "kw": kw})

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False, "error": "smoke: no side effects"}
        return _noop


def group_msg(text, mid, trig="botloop_probe", sender="777", msg_id=7001, **kw):
    m = {"id": msg_id, "chat_type": "group", "chat_id": "555001",
         "chat_name": "冒烟群", "sender_id": sender, "sender_name": "小张",
         "text": text, "trigger_reason": trig, "message_id": mid,
         "image_urls": [], "at_me": False, "at_users": [], "has_reply": False,
         "reply_to": None, "reply_text": "", "face_count": 0}
    m.update(kw)
    return m


def run_probe(msg, vision_reply="识图回复", vision_raise=None,
              glm_reply="文本回复", vision_on=True):
    """probe 分支统一打桩面：预判/识图/文本链全记录，模型零真实调用。"""
    rec = {"vcalls": [], "gcalls": [], "bodies": []}

    def _cv(messages, image_urls, daemon=None, record=False):
        rec["vcalls"].append({"messages": messages, "urls": list(image_urls or []),
                              "daemon": daemon, "record": record})
        if vision_raise is not None:
            raise vision_raise
        return "vm", vision_reply

    def _glm(messages, text_ctx="", budget_sec=200, **kw):
        rec["gcalls"].append(messages)
        rec["bodies"].append(messages[1]["content"])
        return "m", glm_reply

    stubs = dict(
        _botloop_precheck=lambda rows: True,
        build_messages=lambda d, m, ctx_k=32:
            ([{"role": "system", "content": "SYS"},
              {"role": "user", "content": "BODY"}], "p"),
        call_vision=_cv, call_glm_with_fallback=_glm,
        vision_enabled=lambda: vision_on,
        vision_mode=lambda: "ask",
        owner_qq=lambda: "10086",
        owner_command=lambda m, d: (False, ""),
        out=lambda line: ALOG.append(str(line)),
        log_usage=lambda *a, **k: None,
        _log_context_dump=lambda *a, **k: None)
    dm = NullDaemon()
    with patched(A, **stubs):
        A.PLUGIN_HOST.on_message_all = lambda msg: None
        A.PLUGIN_HOST.daemon = dm
        n0 = len(ALOG)
        A.process(dm, msg)
        rec["log"] = ALOG[n0:]
    rec["dm"] = dm
    return rec


_IMGS = ["https://img.example/pv1.jpg"]

# ---------------- PV1：带图+识图开+无 _vcap → 先看图再试探 ----------------

m1 = group_msg("你是AI吧", "kw1", image_urls=list(_IMGS))
r1 = run_probe(m1)
chk("PV1a call_vision 恰一次、参数正确（同一 messages、原图 urls、daemon、record=False）",
    len(r1["vcalls"]) == 1
    and r1["vcalls"][0]["urls"] == _IMGS
    and r1["vcalls"][0]["daemon"] is r1["dm"]
    and r1["vcalls"][0]["record"] is False
    and r1["vcalls"][0]["messages"][1]["content"] == "BODY",
    r1["vcalls"])
chk("PV1b 试探文字来自识图回复、文本链零调用",
    r1["dm"].sent == [["识图回复"]] and len(r1["gcalls"]) == 0,
    (r1["dm"].sent, r1["gcalls"]))
chk("PV1c AGENT_VISION_GO（trigger=botloop_probe imgs=1 record=0）",
    any(l.startswith("AGENT_VISION_GO msg_id=7001")
        and "trigger=botloop_probe" in l and "imgs=1 record=0" in l
        for l in r1["log"]), r1["log"])
chk("PV1d asked 照旧：report(asked=True)（cooldown 默认 60）",
    len(r1["dm"].reports) == 1 and r1["dm"].reports[0]["kw"].get("asked") is True
    and r1["dm"].reports[0]["cooldown_min"] == 60
    and r1["dm"].acked == [7001], r1["dm"].reports)

# PV1b：识图回复混控制标记 → 照旧过 parse_reply 清洗（标记放句尾——紧跟在
# [记忆@QQ] 后面的字会被当成记忆内容收走，这是 parse_reply 的既有语义）
m1b = group_msg("你是AI吧", "kw1b", msg_id=7002, image_urls=list(_IMGS))
r1b = run_probe(m1b, vision_reply="你是不是AI呀？[记忆@10086] 对方疑似程序[STICKER:3]")
chk("PV1b 控制标记被 parse_reply 剥掉再发送",
    r1b["dm"].sent == [["你是不是AI呀？"]], r1b["dm"].sent)

# ---------------- PV2：识图抛异常 → FALLBACK + 文本链 + 更正注 + 试探照发 ----------------

m2 = group_msg("你是AI吧", "kw2", msg_id=7101, image_urls=list(_IMGS))
r2 = run_probe(m2, vision_raise=RuntimeError("视觉调用：图片全部获取失败"))
chk("PV2a AGENT_VISION_FALLBACK、文本链被调一次、试探照发（文本回复）",
    any(l.startswith("AGENT_VISION_FALLBACK") for l in r2["log"])
    and len(r2["gcalls"]) == 1
    and r2["dm"].sent == [["文本回复"]], (r2["log"], r2["dm"].sent))
chk("PV2b 更正注在 messages[1] 末尾（BODY + 更正注，逐字节）",
    r2["bodies"][0] == "BODY" + A._VISION_FAIL_NOTE_TAIL,
    repr(r2["bodies"][0][-60:]))
chk("PV2c asked 照旧（试探已发出）",
    r2["dm"].reports and r2["dm"].reports[0]["kw"].get("asked") is True,
    r2["dm"].reports)

# ---------------- PV3：_VisionNothing → 文本链、无更正注 ----------------

m3 = group_msg("你是AI吧", "kw3", msg_id=7102, image_urls=list(_IMGS))
r3 = run_probe(m3, vision_raise=A._VisionNothing("转发记录里的图全是 GIF 表情"))
chk("PV3 _VisionNothing：文本链被调、无更正注、试探照发、无 FALLBACK",
    len(r3["gcalls"]) == 1 and r3["dm"].sent == [["文本回复"]]
    and "系统注·重要更正" not in r3["bodies"][0]
    and not any("AGENT_VISION_FALLBACK" in l for l in r3["log"]),
    (r3["dm"].sent, r3["bodies"]))

# ---------------- PV4：识图回复为空 → 走文本链、无 FALLBACK ----------------

m4 = group_msg("你是AI吧", "kw4", msg_id=7103, image_urls=list(_IMGS))
r4 = run_probe(m4, vision_reply="   ")
chk("PV4 识图回复为空：走文本链、无 FALLBACK（空回复不是异常）",
    len(r4["vcalls"]) == 1 and len(r4["gcalls"]) == 1
    and r4["dm"].sent == [["文本回复"]]
    and not any("AGENT_VISION_FALLBACK" in l for l in r4["log"]),
    (r4["dm"].sent, r4["log"]))

# ---------------- PV5/PV6/PV7：不调识图的三种情形 ----------------

m5 = group_msg("你是AI吧", "kw5", msg_id=7104, image_urls=list(_IMGS))
m5["_vcap"] = "后台速写内容"
r5 = run_probe(m5)
chk("PV5 已有 _vcap：不调识图、走文本链、无 AGENT_VISION_GO",
    len(r5["vcalls"]) == 0 and len(r5["gcalls"]) == 1
    and not any(l.startswith("AGENT_VISION_GO") for l in r5["log"]),
    (r5["vcalls"], r5["dm"].sent))
m6 = group_msg("你是AI吧", "kw6", msg_id=7105, image_urls=list(_IMGS))
r6 = run_probe(m6, vision_on=False)
chk("PV6 识图总开关关：不调识图、走文本链",
    len(r6["vcalls"]) == 0 and len(r6["gcalls"]) == 1, r6["vcalls"])
m7 = group_msg("你是AI吧", "kw7", msg_id=7106)
r7 = run_probe(m7)
chk("PV7 不带图：不调识图、走文本链、无 AGENT_VISION_GO",
    len(r7["vcalls"]) == 0 and len(r7["gcalls"]) == 1
    and not any(l.startswith("AGENT_VISION_GO") for l in r7["log"]),
    r7["vcalls"])

# ---------------- PV8：识图回复含 [SKIP] → 不发、走 NOSND ----------------

m8 = group_msg("你是AI吧", "kw8", msg_id=7107, image_urls=list(_IMGS))
r8 = run_probe(m8, vision_reply="先不聊了这个 [SKIP]")
chk("PV8 [SKIP]：零发送、report 走 precheck=True、有 PROBE_NOSND、消息已 ack",
    r8["dm"].sent == []
    and r8["dm"].reports and r8["dm"].reports[0]["kw"].get("precheck") is True
    and any("AGENT_BOTLOOP_PROBE_NOSND msg_id=7107" in l for l in r8["log"])
    and r8["dm"].acked == [7107],
    (r8["dm"].sent, r8["dm"].reports, r8["log"]))

# ---------------- PV9：更正注抽函数前后逐字节一致 ----------------

msgs_note = [{"role": "system", "content": "SYS"},
             {"role": "user", "content": "BODY"}]
A._vision_fail_note(msgs_note)
chk("PV9a _vision_fail_note 拼出的 user 内容与旧内联实现逐字节一致",
    msgs_note[1]["content"] == "BODY" + A._VISION_FAIL_NOTE_TAIL,
    repr(msgs_note[1]["content"][:40]))
m9 = [{"role": "system", "content": "SYS"},
      {"role": "user", "content": ["non-str"]}]
A._vision_fail_note(m9)
chk("PV9b content 非字符串：不动、不外抛",
    m9[1]["content"] == ["non-str"])

# ---------------- PV10：转发记录试探 → record=True ----------------

REC_TEXT = "[合并转发记录，2条]\n张三: 哈 [图片1]\n李四: 冲 [图片2]"
m10 = group_msg(REC_TEXT, "kw10", msg_id=7108,
                image_urls=["https://img.example/f1.jpg",
                            "https://img.example/f2.gif"])
r10 = run_probe(m10)
chk("PV10 转发记录试探：_fwd_record 就地判定、call_vision(record=True)、GO 带 record=1",
    len(r10["vcalls"]) == 1 and r10["vcalls"][0]["record"] is True
    and any(l.startswith("AGENT_VISION_GO")
            and "imgs=2 record=1" in l for l in r10["log"]),
    (r10["vcalls"][0]["record"], r10["log"]))

# ================= 收尾 =================

print("=" * 60)
print("共 %d 项：PASS %d，FAIL %d" % (n_pass + len(fails), n_pass, len(fails)))
if fails:
    print("失败项：", fails)
# 先关日志句柄（Windows 下打开的文件删不掉），再删隔离目录
for _h in list(A._usage_log.handlers):
    try:
        _h.close()
    except Exception:
        pass
    A._usage_log.removeHandler(_h)
shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)
if os.path.isdir(_SMOKE_OWN_DATA_DIR):
    print("注意：隔离目录没能删净 %s" % _SMOKE_OWN_DATA_DIR)
else:
    print("隔离目录已删净（os.path.isdir=False）：%s" % _SMOKE_OWN_DATA_DIR)
sys.exit(1 if fails else 0)
