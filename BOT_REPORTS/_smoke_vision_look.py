# -*- coding: utf-8 -*-
"""冒烟：三档统一「要回的时候先看图」+ 转发记录有选择地看图（2026-12-01）。

规格：派单 S1–S9（用户 2026-12-01 裁决：机器人只要决定回复一条带图消息，
就必须先看图再回——不分识图档位；转发记录里的图有选择地看——最多 4 张、
跳过 GIF 表情；私聊一律看图）。每个用例钉的规格条目在行内注明：

  1  ask+关键词+图 → 同步识图、识图后走策略层（_generate_reply_v2 带 vision
     被调一次）、有 AGENT_VISION_GO                                        [S1]
  2  ask+闲聊抽样+图、识图成功 → 走带图策略层（回复来自 _generate_reply_v2）   [S1]
  3  ask+闲聊抽样+图、识图抛异常 → ack、AGENT_VISION_FAIL_SKIP、不发、不调文本链 [S4]
  4  ask+关键词+图、识图抛异常 → 走文本链，用户内容带更正注                    [S4]
  5  ask+@+图 → 识图（对照，行为不变）                                        [S1]
  6  私聊+图，ask 档 → 识图                                                   [S2]
  7  私聊+图，all_prob、vision_prob=0 → 仍识图、无 AGENT_VISION_ZERO_SKIP     [S2]
  8  群聊+闲聊抽样+图，all_prob、vision_prob=0 → ZERO_SKIP 后沉默（对照不变）  [S2]
  9  识图总开关关 + ask+@+图 → 不调识图、走文本链（对照）                      [S1]
  10 已有 _vcap → 不调同步识图（对照）                                        [S1]
  11 转发记录+ask+闲聊抽样+闸门判 Y → call_vision(record=True)；识图请求里
     GIF 跳过、最多 4 张、映射注序号一致、无「原图你看不到」旧话               [S3/S5/S6]
  12 记录 6 图第 1–2 张 GIF → 附 3–6，映射注 [图片3]…[图片6]、无「其余看不到」  [S5]
  13 记录 7 图全非 GIF → 附前 4，映射注带「其余标 [图片n] 的地方原图你看不到」   [S5]
  14 记录全是 GIF → _VisionNothing → 走文本链、无更正注                        [S3]
  14c 记录候选 [GIF, 取不到的图] → 抛 RuntimeError（非 _VisionNothing——有图
      没加载必须如实说）；process 层：ask+闲聊抽样 → FAIL_SKIP 沉默；@ → 文本链
      带更正注                                                                [S3/S5]
  15 记录没有图 → 不调识图、不注入记录系统注                                   [S6]
  16 记录+闲聊抽样+取图全失败 → 沉默（FAIL_SKIP）；记录+@+取图全失败 → 文本链带更正注 [S4]
  17 daemon：_flatten_forward_subs 默认不变 / mark_images 编号 / 无 url 图不编号 /
     extract_message_info 图片段在前时编号接续、forward_lines 不带标记、text 带标记 /
     补拉路径 text 形态一致 / 纯文字回捞不卷转发消息（记录自己的图不被照片替换，
     只带 id 的记录不并入缓存照片；对照：普通纯文字条照旧并入）               [S6]
  18 _img_ref_check：「群里智谱娘看得懂吗」→ 真；转发记录 → 假；原有正例不变    [S7/S6]
  19 all_prob+记录+关键词 → 不掷骰、识图被调用；all_prob+记录+闲聊抽样 → 同样
     不掷骰（S2 明文「转发记录不掷骰」；主会话裁决确认按 S2 落）               [S2]

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录（照
_smoke_fwdimg.py 的做法）；全部模型调用打桩，零联网、不起服务。
用法：python BOT_REPORTS/_smoke_vision_look.py
"""
import contextlib
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）
_SMOKE_OWN_DATA_DIR = None
if not os.environ.get("QQBOT_DATA_DIR"):
    _SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_vlook_iso_")
    os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_daemon as D  # noqa: E402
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
    """call_vision 用到的 RT 面：cooldowns / cooldown / set_current。"""

    def __init__(self):
        self.cooldowns = {}
        self.current = None

    def cooldown(self, k, sec=0):
        self.cooldowns[k] = time.time() + max(0, sec)

    def set_current(self, m, kid=None):
        self.current = m


class NullDaemon(object):
    """agent 侧桩：只带 process 会用到的方法，其余 no-op。"""

    def __init__(self, history=None):
        self._history = list(history or [])
        self.acked = []
        self.sent = []

    def history(self, chat_type, chat_id, limit=30):
        return self._history[-limit:] if limit else list(self._history)

    def ack(self, ids):
        self.acked += list(ids)

    def send(self, chat_type, chat_id, texts, reply_message_id=None):
        self.sent.append(list(texts))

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


def private_msg(text, mid, sender="888", msg_id=8001, **kw):
    m = {"id": msg_id, "chat_type": "private", "chat_id": "priv_" + sender,
         "chat_name": "", "sender_id": sender, "sender_name": "老王",
         "text": text, "trigger_reason": "private", "message_id": mid,
         "image_urls": [], "at_me": False, "at_users": [], "has_reply": False,
         "reply_to": None, "reply_text": "", "face_count": 0}
    m.update(kw)
    return m


def run_case(msg, mode="ask", prob=0.0, vision_raise=None, caption=False,
             v2=True, anti=False, gate="Y", vision_on=True):
    """统一的 process() 打桩面：识图/速写/纯文字链全记录，模型零真实调用。
    vision_raise：给识图桩注入的异常（None=成功返回）；caption：后台识图开关
    （ask 档生产上恒为关）；anti=True 时挂 v2 判定桩（返回 gate）。
    2026-12-03 起识图成功后回复走 _generate_reply_v2 策略层（vision=…）：
    不再桩掉 _generate_reply_v2（真身才知道怎么带图、怎么记 _vision_state），
    打桩面改为 call_vision + call_glm_with_fallback；识图桩返回合法 JSON
    （say=["识图回复"]，真身的结构化解析照常吃掉）；「不走纯文字链」改用
    glm 调用次数钉（rec["glm"]）。"""
    rec = {"vcalls": [], "caps": [], "glm": [], "contents": []}

    def _cv(messages, image_urls, daemon=None, record=False):
        rec["vcalls"].append({"urls": list(image_urls or []), "record": record,
                              "content": messages[1]["content"]})
        if vision_raise is not None:
            raise vision_raise
        return "vm", ('{"want":2,"say":["识图回复"],"emoji":null,"memory":[],'
                      '"wait":false,"voice":false,"sticker":null,'
                      '"quiet_minutes":null,"actions":[]}')

    def _bm(daemon, m, ctx_k=32):
        msgs = [{"role": "system", "content": "SYS"},
                {"role": "user", "content": "BODY"}]
        rec["contents"].append(msgs[1]["content"])
        return msgs, "P"

    def _cg(messages, *a, **k):
        rec["glm"].append([dict(x) for x in messages])
        return "m2", "纯文本回复"

    def _ce(chat_type, chat_id, mid, urls, front=False, allowed=None):
        rec["caps"].append((mid, list(urls or []), front))

    stubs = dict(build_messages=_bm, call_vision=_cv,
                 call_glm_with_fallback=_cg, _caption_enqueue=_ce,
                 _caption_get=lambda *a, **k: None,
                 reply_v2_on=lambda: v2,
                 vision_enabled=lambda: vision_on,
                 vision_mode=lambda: mode,
                 vision_caption_on=lambda: caption,
                 vision_prob=lambda: prob,
                 chat_anti_interrupt_enabled=lambda: anti,
                 lean_ctx_on=lambda: True,
                 owner_qq=lambda: "10086")
    if anti:
        stubs["_reply_gate_v2"] = \
            lambda daemon, m, messages, persona: gate
        stubs["_interrupt_gate"] = lambda daemon, m, persona: False
    dm = NullDaemon()
    with patched(A, out=lambda line: ALOG.append(str(line)),
                 log_usage=lambda *a, **k: None,
                 _log_context_dump=lambda *a, **k: None):
        A.PLUGIN_HOST.on_message_all = lambda msg: None
        A.PLUGIN_HOST.daemon = dm
        with patched(A, **stubs):
            n0 = len(ALOG)
            A.process(dm, msg)
            rec["log"] = ALOG[n0:]
    rec["dm"] = dm
    return rec


def run_call_vision_rec(urls):
    """走真实 call_vision(record=True)：本地化桩按 url 里的 .gif 给 GIF 数据
    URI，模型链桩返回固定文本，带回视觉请求的 user 内容（抛异常时存 raised）。"""
    rec = {"attempts": [], "raised": None}

    def _uri(u, daemon=None, prep=True):
        # prep 形参：真实 _img_to_datauri 自 A-4 起多了 prep 关键字（转发记录
        # 路径传 prep=False），桩签名跟着真实签名走
        if "fail" in u:
            return None   # 取不到的图（本地化失败）
        return ("data:image/gif;base64,RRR" if ".gif" in u
                else "data:image/png;base64,AAA")

    def _attempt(m, kv, vmsgs, th, mt):
        rec["attempts"].append(vmsgs)
        return (200, {"choices": [{"message": {"content": "看到了"}}]})

    def _no_glm(*a, **k):
        raise AssertionError("离线冒烟不应直接调 glm_chat")

    with patched(A, out=lambda line: ALOG.append(str(line)),
                 log_usage=lambda *a, **k: None, RT=_RTFake(),
                 glm_chat=_no_glm,
                 vision_model=lambda: "vm-x",
                 _vision_candidates=lambda pref: [("k1", "KEY", "vm-x", 0, 0)],
                 resolve_thinking=lambda m, t="", route="reply": (False, 64),
                 _img_to_datauri=_uri, _vision_attempt=_attempt):
        try:
            m, text = A.call_vision(
                [{"role": "system", "content": "SYS"},
                 {"role": "user", "content": "BODY"}], list(urls), record=True)
            rec["text"], rec["model"] = text, m
        except Exception as e:
            rec["raised"] = e
    return rec


_mids = iter(range(7100, 7900))

# ---------------- 1：ask + 关键词 + 图 → 同步识图（S1） ----------------

msg1 = group_msg("这张图好笑", "kw%d" % next(_mids), trig="keyword",
                 image_urls=["https://img.example/k1.jpg"])
r1 = run_case(msg1, mode="ask")
chk("1a ask+关键词：识图被调一次、带原图、record=False",
    len(r1["vcalls"]) == 1 and r1["vcalls"][0]["urls"] == ["https://img.example/k1.jpg"]
    and r1["vcalls"][0]["record"] is False, r1["vcalls"])
chk("1b 识图后走策略层：识图一次、纯文字链零调用、回复发出",
    len(r1["vcalls"]) == 1 and len(r1["glm"]) == 0
    and r1["dm"].sent
    and any("识图回复" in t for t in r1["dm"].sent[-1]), r1["dm"].sent)
chk("1c 日志有 AGENT_VISION_GO（trigger=keyword imgs=1 record=0）",
    any("AGENT_VISION_GO" in l and "trigger=keyword" in l
        and "imgs=1 record=0" in l for l in r1["log"]), r1["log"])
chk("1d 消息被 ack 收尾", msg1["id"] in r1["dm"].acked, r1["dm"].acked)

# ---------------- 2：ask + 闲聊抽样 + 图、识图成功（S1） ----------------

msg2 = group_msg("大伙看看", "cr%d" % next(_mids),
                 image_urls=["https://img.example/c1.jpg"])
r2 = run_case(msg2, mode="ask")
chk("2 ask+闲聊抽样：识图成功 → 走带图策略层（识图一次、纯文字链零调用）、回复发出",
    len(r2["vcalls"]) == 1 and len(r2["glm"]) == 0
    and any("识图回复" in t for t in r2["dm"].sent[-1]),
    (r2["vcalls"], r2["dm"].sent))

# ---------------- 3：ask + 闲聊抽样 + 图、识图抛异常（S4） ----------------

msg3 = group_msg("哈哈哈", "cf%d" % next(_mids),
                 image_urls=["https://img.example/f1.jpg"])
r3 = run_case(msg3, mode="ask",
              vision_raise=RuntimeError("视觉调用：图片全部获取失败"))
chk("3a 识图失败：ack、AGENT_VISION_FAIL_SKIP、不发送",
    msg3["id"] in r3["dm"].acked and r3["dm"].sent == []
    and any("AGENT_VISION_FAIL_SKIP" in l and "ask 档看图失败" in l
            for l in r3["log"]), r3["log"])
chk("3b 不调文本链", len(r3["glm"]) == 0, r3["glm"])

# ---------------- 4：ask + 关键词 + 图、识图抛异常（S4） ----------------

msg4 = group_msg("这张图什么情况", "kf%d" % next(_mids), trig="keyword",
                 image_urls=["https://img.example/f2.jpg"])
r4 = run_case(msg4, mode="ask",
              vision_raise=RuntimeError("视觉调用：图片全部获取失败"))
chk("4a 走文本链（纯文字链被调、回复来自它）",
    len(r4["glm"]) >= 1 and any("纯文本回复" in t for t in r4["dm"].sent[-1]),
    r4["dm"].sent)
chk("4b 用户内容里有更正注",
    "系统注·重要更正" in r4["glm"][0][1]["content"],
    r4["glm"][0][1]["content"][-120:])
chk("4c 有 FALLBACK 日志、无 FAIL_SKIP",
    any("AGENT_VISION_FALLBACK" in l for l in r4["log"])
    and not any("AGENT_VISION_FAIL_SKIP" in l for l in r4["log"]), r4["log"])

# ---------------- 5：ask + @ + 图 → 识图（对照） ----------------

msg5 = group_msg("看看这个", "at%d" % next(_mids), trig="at", at_me=True,
                 image_urls=["https://img.example/a1.jpg"])
r5 = run_case(msg5, mode="ask")
chk("5 ask+@：照常识图、走带图策略层（对照，识图行为不变）",
    len(r5["vcalls"]) == 1 and len(r5["glm"]) == 0, r5["vcalls"])

# ---------------- 6：私聊 + 图，ask 档 → 识图（S2） ----------------

msg6 = private_msg("哈哈哈", "pv%d" % next(_mids),
                   image_urls=["https://img.example/p1.jpg"])
r6 = run_case(msg6, mode="ask")
chk("6 私聊+图（ask）：识图、走带图策略层",
    len(r6["vcalls"]) == 1 and len(r6["glm"]) == 0, r6["vcalls"])

# ---------------- 7：私聊 + 图，all_prob、prob=0 → 仍识图（S2） ----------------

msg7 = private_msg("发张图", "pz%d" % next(_mids),
                   image_urls=["https://img.example/p2.jpg"])
r7 = run_case(msg7, mode="all_prob", prob=0.0)
chk("7 私聊（all_prob prob=0）：仍识图、无 ZERO_SKIP",
    len(r7["vcalls"]) == 1
    and not any("AGENT_VISION_ZERO_SKIP" in l for l in r7["log"]),
    (r7["vcalls"], r7["log"]))

# ---------------- 8：群聊 + 闲聊抽样，all_prob、prob=0 → 沉默（对照） ----------------

msg8 = group_msg("无聊", "gz%d" % next(_mids),
                 image_urls=["https://img.example/z9.jpg"])
r8 = run_case(msg8, mode="all_prob", prob=0.0, caption=False)
chk("8 群聊闲聊抽样（all_prob prob=0）：ZERO_SKIP 后沉默（对照，行为不变）",
    len(r8["vcalls"]) == 0 and r8["dm"].sent == []
    and any("AGENT_VISION_ZERO_SKIP" in l for l in r8["log"]), r8["log"])

# ---------------- 9：识图总开关关 + ask + @ + 图 → 文本链（对照） ----------------

msg9 = group_msg("看看这个", "off%d" % next(_mids), trig="at", at_me=True,
                 image_urls=["https://img.example/o1.jpg"])
r9 = run_case(msg9, mode="ask", vision_on=False)
chk("9 总开关关：不调识图、走文本链（对照）",
    len(r9["vcalls"]) == 0 and len(r9["glm"]) >= 1, r9["vcalls"])

# ---------------- 10：已有 _vcap → 不调同步识图（对照） ----------------

msg10 = group_msg("大伙看看", "vc%d" % next(_mids),
                  image_urls=["https://img.example/v1.jpg"])
msg10["_vcap"] = "后台速写内容"
r10 = run_case(msg10, mode="ask")
chk("10 已有 _vcap：不再同步识图、走文本链（对照）",
    len(r10["vcalls"]) == 0 and len(r10["glm"]) >= 1, r10["vcalls"])

# ---------------- 11–16：转发记录（S3/S4/S5/S6） ----------------

REC_TEXT = ("[合并转发记录，3条]\n张三: 看这个 [图片1]\n李四: 哈哈 [图片2] "
            "[图片3]\n王五: 冲 [图片4] [图片5]")


def record_msg(n_imgs, gif_imgs=(), mid=None, trig="chat_random"):
    """构造一条转发记录消息：n_imgs 张图，gif_imgs（1 起的图序号）里的当 GIF。"""
    urls = ["https://img.example/r%d%s.jpg" % (i, ".gif" if i in gif_imgs else "")
            for i in range(1, n_imgs + 1)]
    return group_msg(REC_TEXT, mid or ("fw%d" % next(_mids)), trig=trig,
                     image_urls=urls)


# 11：ask + 闲聊抽样 + 闸门判 Y → call_vision 带 record=True、闸门照跑、回复来自识图
msg11 = record_msg(5, gif_imgs=(2,))
r11 = run_case(msg11, mode="ask", anti=True, gate="Y")
chk("11a 记录（闸门 Y）：call_vision 带 record=True、识图后走策略层（不走纯文字链）",
    len(r11["vcalls"]) == 1 and r11["vcalls"][0]["record"] is True
    and len(r11["glm"]) == 0
    and any("识图回复" in t for t in r11["dm"].sent[-1]),
    (r11["vcalls"], r11["dm"].sent))
chk("11b 闸门判了 Y、日志有 GO record=1",
    any("AGENT_GATE_V2" in l and "verdict=Y" in l for l in r11["log"])
    and any("AGENT_VISION_GO" in l and "record=1" in l for l in r11["log"]),
    r11["log"])

# 11'–13：真实 call_vision(record=True) 的附图与映射注
_v5 = ["https://img.example/v1.jpg", "https://img.example/v2.gif",
       "https://img.example/v3.jpg", "https://img.example/v4.jpg",
       "https://img.example/v5.jpg"]
rec11 = run_call_vision_rec(_v5)
_u11 = rec11["attempts"][0][1]["content"]
_parts11 = [p for p in _u11 if p.get("type") == "image_url"]
chk("11c 5 图 1 GIF：只附 4 个图片段、不含 GIF 段",
    len(_parts11) == 4 and not any("data:image/gif" in p["image_url"]["url"]
                                   for p in _parts11), len(_parts11))
chk("11d 映射注列出 [图片1]、[图片3]、[图片4]、[图片5]（跳过 GIF 不算「看不到」）",
    "下方附的 4 张图按顺序是记录里的 [图片1]、[图片3]、[图片4]、[图片5]；" in _u11[0]["text"]
    and "原图你看不到" not in _u11[0]["text"], _u11[0]["text"][-180:])

_v6 = (["https://img.example/w1.gif", "https://img.example/w2.gif"]
       + ["https://img.example/w%d.jpg" % i for i in range(3, 7)])
rec12 = run_call_vision_rec(_v6)
_u12 = rec12["attempts"][0][1]["content"]
chk("12 记录 6 图前 2 张 GIF：附第 3–6 张、没有缺图说明",
    "下方附的 4 张图按顺序是记录里的 [图片3]、[图片4]、[图片5]、[图片6]；" in _u12[0]["text"]
    and "其余标 [图片n]" not in _u12[0]["text"]
    and "原图你看不到" not in _u12[0]["text"], _u12[0]["text"][-180:])

_v7 = ["https://img.example/x%d.jpg" % i for i in range(1, 8)]
rec13 = run_call_vision_rec(_v7)
_u13 = rec13["attempts"][0][1]["content"]
_parts13 = [p for p in _u13 if p.get("type") == "image_url"]
chk("13a 记录 7 图全非 GIF：附前 4 张",
    len(_parts13) == 4
    and "[图片1]、[图片2]、[图片3]、[图片4]；" in _u13[0]["text"], len(_parts13))
chk("13b 映射注带「其余标 [图片n] 的地方原图你看不到」",
    "记录里其余标 [图片n] 的地方原图你看不到" in _u13[0]["text"],
    _u13[0]["text"][-180:])

# 14：记录全是 GIF → 抛 _VisionNothing（直接调）→ process 层走文本链、无更正注
rec14 = run_call_vision_rec(["https://img.example/g1.gif",
                             "https://img.example/g2.gif"])
chk("14a 全是 GIF：call_vision 抛 _VisionNothing、模型链零调用",
    rec14["raised"] is not None and isinstance(rec14["raised"], A._VisionNothing)
    and rec14["attempts"] == [] and "text" not in rec14,
    repr(rec14["raised"]))
msg14 = record_msg(2, gif_imgs=(1, 2))
r14 = run_case(msg14, mode="ask",
               vision_raise=A._VisionNothing("转发记录里的图全是 GIF 表情"))
chk("14b _VisionNothing → 走文本链、无更正注、回复照发",
    len(r14["glm"]) >= 1
    and "系统注·重要更正" not in r14["glm"][0][1]["content"]
    and any("纯文本回复" in t for t in r14["dm"].sent[-1])
    and msg14["id"] in r14["dm"].acked, r14["dm"].sent)

# 14c：候选 [GIF, 取不到的图] → 混有取不到的非 GIF 图 = 失败（不是「没图可带」）；
# 有图没加载必须带着更正注如实说，不能当 _VisionNothing 悄悄按文字回
rec14c = run_call_vision_rec(["https://img.example/g9.gif",
                              "https://img.example/broken-fail.jpg"])
chk("14c-1 混有取不到的非 GIF 图：抛 RuntimeError 而非 _VisionNothing",
    isinstance(rec14c["raised"], RuntimeError)
    and not isinstance(rec14c["raised"], A._VisionNothing)
    and rec14c["attempts"] == [], repr(rec14c["raised"]))
msg14c_a = group_msg(REC_TEXT, "fm%d" % next(_mids),
                     image_urls=["https://img.example/g9.gif",
                                 "https://img.example/broken-fail.jpg"])
r14c_a = run_case(msg14c_a, mode="ask",
                  vision_raise=RuntimeError("视觉调用：图片全部获取失败"))
chk("14c-2 混合记录（ask+闲聊抽样）识图失败：FAIL_SKIP 沉默",
    msg14c_a["id"] in r14c_a["dm"].acked and r14c_a["dm"].sent == []
    and any("AGENT_VISION_FAIL_SKIP" in l and "ask 档看图失败" in l
            for l in r14c_a["log"]), r14c_a["log"])
msg14c_b = group_msg(REC_TEXT, "fm%d" % next(_mids), trig="at", at_me=True,
                     image_urls=["https://img.example/g9.gif",
                                 "https://img.example/broken-fail.jpg"])
r14c_b = run_case(msg14c_b, mode="ask",
                  vision_raise=RuntimeError("视觉调用：图片全部获取失败"))
chk("14c-3 混合记录（@）识图失败：文本链带更正注",
    len(r14c_b["glm"]) >= 1
    and "系统注·重要更正" in r14c_b["glm"][0][1]["content"]
    and any("纯文本回复" in t for t in r14c_b["dm"].sent[-1]), r14c_b["dm"].sent)

# 15：记录没有图 → 不调识图、不注入记录系统注
msg15 = group_msg("[合并转发记录，3条]\n张三: 纯文字 [表情]\n李四: 好",
                  "fn%d" % next(_mids))
r15 = run_case(msg15, mode="ask")
chk("15 记录无图：不调识图、不带记录系统注",
    len(r15["vcalls"]) == 0 and len(r15["glm"]) >= 1
    and r15["glm"][0][1]["content"] == "BODY", r15["vcalls"])

# 16：记录 + 闲聊抽样 + 取图全失败 → 沉默；记录 + @ + 取图全失败 → 文本链带更正注
msg16a = record_msg(3)
r16a = run_case(msg16a, mode="ask",
                vision_raise=RuntimeError("视觉调用：图片全部获取失败"))
chk("16a 记录+闲聊抽样+取图全失败：FAIL_SKIP 沉默",
    msg16a["id"] in r16a["dm"].acked and r16a["dm"].sent == []
    and any("AGENT_VISION_FAIL_SKIP" in l for l in r16a["log"]), r16a["log"])
msg16b = record_msg(3, trig="at")
msg16b["at_me"] = True
r16b = run_case(msg16b, mode="ask",
                vision_raise=RuntimeError("视觉调用：图片全部获取失败"))
chk("16b 记录+@+取图全失败：文本链带更正注",
    len(r16b["glm"]) >= 1
    and "系统注·重要更正" in r16b["glm"][0][1]["content"]
    and any("纯文本回复" in t for t in r16b["dm"].sent[-1]), r16b["dm"].sent)

# ---------------- 17：daemon 展平标记（S6） ----------------

SUBS3 = [
    {"sender": {"user_id": 111, "nickname": "张三"},
     "message": [{"type": "text", "data": {"text": "看这个"}},
                 {"type": "image", "data": {"url": "https://img.example/1.jpg"}}]},
    {"sender": {"user_id": 222, "nickname": "李四"},
     "message": [{"type": "image", "data": {}},
                 {"type": "image", "data": {"url": "https://img.example/2.jpg"}},
                 {"type": "text", "data": {"text": "冲"}}]},
]

# 17a 默认调用结果不变（无标记）
ls0, im0 = D._flatten_forward_subs(SUBS3)
chk("17a 默认展平：占位仍是不带编号的 [图片]、imgs 顺序一致",
    "[图片]" in " ".join(ls0) and "[图片1]" not in " ".join(ls0)
    and im0 == ["https://img.example/1.jpg", "https://img.example/2.jpg"],
    (ls0, im0))

# 17b mark_images=True：有 url 的图编号（img_base 起算）、无 url 的仍写 [图片]
ls1, im1 = D._flatten_forward_subs(SUBS3, mark_images=True, img_base=3)
chk("17b 带标记展平：img_base=3 时占位为 [图片4]/[图片]/[图片5]",
    ls1[0].endswith("看这个 [图片4]") and "[图片] [图片5] 冲" in ls1[1]
    and im1 == im0, (ls1, im1))

# 17c extract_message_info：图片段在转发段之前 → 编号接续已有图片数
ev_segs = [{"type": "image", "data": {"url": "https://img.example/pre.jpg"}},
           {"type": "forward", "data": {"content": SUBS3}}]
info_c = D.extract_message_info(ev_segs, 1234567)
chk("17c 图片段在前：编号从已有图片数之后开始（[图片2]/[图片3]）",
    "[图片2]" in info_c["text"] and "[图片3]" in info_c["text"]
    and "[图片1]" not in info_c["text"]
    and info_c["image_urls"] == ["https://img.example/pre.jpg",
                                 "https://img.example/1.jpg",
                                 "https://img.example/2.jpg"],
    (info_c["text"][:80], info_c["image_urls"]))
chk("17c' forward_lines 不带标记、text 带标记",
    "[图片]" in "\n".join(info_c["forward_lines"])
    and "[图片2]" in info_c["text"]
    and not any("[图片2]" in l or "[图片3]" in l for l in info_c["forward_lines"]),
    (info_c["forward_lines"], info_c["text"][:80]))

# 17d 补拉路径（_enrich_forward）：text 带标记、形态与就地展平一致
D.out = lambda line: None
d17 = D.Daemon(ws_url="", token="", cfg={}, ctl_port=0)
d17._call_action = lambda action, params, timeout=None: {"messages": SUBS3}
info_e = {"text": "", "image_urls": ["https://img.example/pre.jpg"],
          "forward_ids": ["fwid1"]}
d17._enrich_forward(info_e)
chk("17d 补拉路径：text 带 [图片n]（img_base 接续已有图片数）、形态一致",
    "[图片2]" in info_e["text"] and "[图片3]" in info_e["text"]
    and "[图片1]" not in info_e["text"]
    and info_e["text"].startswith(D._FWD_TEXT_PREFIX)
    and info_e["image_urls"] == ["https://img.example/pre.jpg",
                                 "https://img.example/1.jpg",
                                 "https://img.example/2.jpg"],
    (info_e["text"][:80], info_e["image_urls"]))
chk("17d' 补拉路径 forward_lines 不带标记（与默认展平逐字一致）",
    info_e["forward_lines"] == ls0
    and not any("[图片2]" in l or "[图片3]" in l for l in info_e["forward_lines"]),
    info_e["forward_lines"])

# 17e/f/g：纯文字条回捞同发送者的图，不得卷进转发消息（两种形态都算）——
# 记录 text 里的 [图片n] 与 image_urls 序号必须严格对应（照 _smoke_fwdimg B 组桩法）
GID17, OWNER17, BOT17 = "555001", 3349525227, 1234567
CK17 = "group_%s_%s" % (GID17, OWNER17)


def ev17(segs, ts=None):
    return {"message_type": "group", "group_id": GID17, "self_id": BOT17,
            "time": ts or time.time(),
            "message_id": "m17_%d" % next(_mids),
            "sender": {"user_id": OWNER17, "nickname": "鸽纸"},
            "message": segs}


def poll17(d, pred, timeout=6.0):
    end = time.time() + timeout
    while time.time() < end:
        for it in reversed(d.inbox):
            if pred(it):
                return it
        time.sleep(0.1)
    return None


SUBS17 = [
    {"sender": {"user_id": 111, "nickname": "张三"},
     "message": [{"type": "text", "data": {"text": "看这个"}},
                 {"type": "image", "data": {"url": "https://img.example/r1.jpg"}}]},
    {"sender": {"user_id": 222, "nickname": "李四"},
     "message": [{"type": "image", "data": {"url": "https://img.example/r2.jpg"}},
                 {"type": "text", "data": {"text": "冲"}}]},
]
PHOTO17 = "https://img.example/photo17.jpg"

# ① 就地展平的记录：发送者刚发过照片 → 记录自己的图不被照片整组替换
d17b = D.Daemon(ws_url="", token="", cfg={}, ctl_port=0)
d17b._handle_message_event(ev17(
    [{"type": "image", "data": {"url": PHOTO17}}], ts=time.time() - 10))
d17b._handle_message_event(ev17(
    [{"type": "forward", "data": {"content": SUBS17}}]))
fw17a = [x for x in d17b.inbox
         if str(x.get("text") or "").startswith("[合并转发记录")]
chk("17e 带图的就地展平记录：image_urls 仍是记录自己的图、无 merged 标记",
    bool(fw17a) and fw17a[-1].get("image_urls") ==
    ["https://img.example/r1.jpg", "https://img.example/r2.jpg"]
    and not fw17a[-1].get("merged_nearby_image")
    and "[图片1]" in fw17a[-1].get("text") and "[图片2]" in fw17a[-1].get("text"),
    (fw17a[-1].get("image_urls") if fw17a else None,))

# ② 只带 id 的记录（带文字说明）：照片不排在前面，补拉图从 [图片1] 起编号
d17c = D.Daemon(ws_url="", token="", cfg={}, ctl_port=0)
d17c._handle_message_event(ev17(
    [{"type": "image", "data": {"url": PHOTO17}}], ts=time.time() - 10))
d17c._call_action = lambda action, params, timeout=None: {"messages": SUBS17}
d17c._handle_message_event(ev17(
    [{"type": "text", "data": {"text": "看看这个转发"}},
     {"type": "forward", "data": {"id": "fx17"}}]))
fw17b = poll17(d17c, lambda it: "[合并转发记录" in str(it.get("text") or ""))
chk("17f 只带 id 的记录（带文字）：缓存照片不并入、补拉图编号从 [图片1] 起",
    bool(fw17b) and fw17b.get("image_urls") ==
    ["https://img.example/r1.jpg", "https://img.example/r2.jpg"]
    and not fw17b.get("merged_nearby_image")
    and "[图片1]" in fw17b.get("text") and PHOTO17 not in str(fw17b.get("image_urls")),
    (fw17b.get("image_urls") if fw17b else None,))

# ③ 对照：普通纯文字条照旧并入缓存的照片（行为不变）
d17d = D.Daemon(ws_url="", token="", cfg={}, ctl_port=0)
d17d._handle_message_event(ev17(
    [{"type": "image", "data": {"url": PHOTO17}}], ts=time.time() - 10))
d17d._handle_message_event(ev17([{"type": "text", "data": {"text": "继续"}}]))
txt17 = [x for x in d17d.inbox if x.get("text") == "继续"]
chk("17g 对照：普通纯文字条照旧并入缓存照片（行为不变）",
    bool(txt17) and txt17[-1].get("image_urls") == [PHOTO17]
    and txt17[-1].get("merged_nearby_image") is True,
    (txt17[-1].get("image_urls") if txt17 else None,))

# ---------------- 18：「话里提到图」判定（S7/S6） ----------------

chk("18a 「群里智谱娘看得懂吗」判为提到图（S7 新问法）",
    A._img_ref_check(group_msg("群里智谱娘看得懂吗", "r1")) is True)
chk("18b 「这你都看不到吗」也命中（问看不看得到的一族）",
    A._img_ref_check(group_msg("这你都看不到吗", "r2")) is True)
chk("18c 转发记录仍判否（不让记录跳过骰子）",
    A._img_ref_check(dict(group_msg("这是什么", "r3"), _fwd_record=True)) is False)
chk("18d 原有正例不变（这是什么 / 看这张图）",
    A._img_ref_check(group_msg("这是什么", "r4")) is True
    and A._img_ref_check(group_msg("看这张图", "r5")) is True)

# ---------------- 19：all_prob + 记录 → 不掷骰（S2；见文件头 19 条说明） ----------------

msg19a = record_msg(3, trig="keyword")
r19a = run_case(msg19a, mode="all_prob", prob=0.0, caption=False)
chk("19a all_prob+记录+关键词：不掷骰、识图被调用（record=True）",
    len(r19a["vcalls"]) == 1 and r19a["vcalls"][0]["record"] is True
    and not any("AGENT_VISION_ZERO_SKIP" in l or "AGENT_VISION_PROB_SKIP" in l
                for l in r19a["log"]), (r19a["vcalls"], r19a["log"]))
msg19b = record_msg(3, trig="chat_random")
r19b = run_case(msg19b, mode="all_prob", prob=0.0, caption=False)
chk("19b all_prob+记录+闲聊抽样：同样不掷骰（S2「转发记录不掷骰」）、识图被调用",
    len(r19b["vcalls"]) == 1 and r19b["vcalls"][0]["record"] is True
    and not any("AGENT_VISION_ZERO_SKIP" in l or "AGENT_VISION_PROB_SKIP" in l
                for l in r19b["log"]), (r19b["vcalls"], r19b["log"]))

# ---------------- 收尾 ----------------

if _SMOKE_OWN_DATA_DIR:
    shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)

print("\n== 结果: %s ==" % ("全部通过" if not fails else "失败 %d 项" % len(fails)))
sys.exit(1 if fails else 0)
