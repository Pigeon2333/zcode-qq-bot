# -*- coding: utf-8 -*-
"""冒烟：Z-25 带图消息收尾日志 AGENT_IMG_END + Z-28 工具循环下跳过关键词
自动搜索 + Z-29 表情回应挂靠目标 + Z-35 load_json_const 100ms 新鲜窗口。

每个用例钉的规格条目在行内注明：

  Z-25（B1，process 包装层）
  1  keyword+图 识图成功 → 恰一条 AGENT_IMG_END：trigger=keyword imgs=1
     record=0 looked=1 outcome=text，rt 两位小数（msg_id/chat 齐全）
  2  识图总开关关+图+@ → 走文本链 → looked=0 outcome=text（收尾行恰一条）
  3  反闸门判 N+图 → 沉默 → outcome=silent looked=0，不发送、已 ack
  4  all_prob prob=0 群闲聊+图 → ZERO_SKIP → outcome=silent looked=0
  5  v2 只挂表情（带图）→ outcome=reaction，表情挂触发消息
  6  _process_impl 抛异常 → outcome=error 且异常原样重抛（同一对象），
     收尾行仍恰一条
  7  不带图消息 → 零条 AGENT_IMG_END（包装直通）
  8  转发记录+图+@ → record=1 looked=1 outcome=text
  8b 发送段抛异常 → outcome=error（AGENT_ERROR 行照旧）
  8c 走到最终收尾但文字全被复读断路器丢掉、什么都没发 → outcome=silent
     （AGENT_DONE 带 no_reply）——走到发送收尾 ≠ 回了
  8d 裸@带图+视觉失败+表情回应启用 → outcome=reaction looked=1
  8e 裸@带图+视觉失败+表情回应未启用（AGENT_BARE_AT_SKIP）→ outcome=silent
  Z-28（B2）
  9  工具循环开+主人+命中搜索关键词 → search_web 零调用、无 AGENT_SEARCH
  10 对照：工具循环关+主人 → search_web 恰一次、有 AGENT_SEARCH
  11 对照：工具循环开+非主人 → search_web 恰一次
  Z-29（B3，用户裁决：有引用优先挂被引用那条，无引用挂触发那条）
  12 引用回复+模型输出 [回应:4] → set_msg_reaction 收到 reply_id，
     日志 AGENT_REACTION mid=reply_id
  13 对照：无引用 → 收到触发消息的 message_id
  14 has_reply=True 但 reply_id="" → 退回触发消息的 message_id
  15 react 工具（工厂注入 _react_target_id）：有引用 → reply_id；
     无引用 → message_id
  16 经 register_builtin 注册后 get_tool("react").run 行为一致（接线证明）
  Z-35（B4，load_json_const 新鲜窗口；打桩 time.time 不依赖文件系统时间分辨率）
  17 同样字节数+同一 mtime 连写两次，打桩 now=mtime+50ms → 立刻读拿到新值，
     json.load 计数增加（真的读盘）
  18 窗口内连读两次 → 每次都读盘（不信缓存）
  19 窗口外（真实时间）→ 命中缓存不读盘（计数不增）；同签名新写入也读不到
     （与旧行为完全一致）

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录（照
_smoke_vision_look.py 的做法）；全部模型调用打桩，零联网、不起服务。
用法：python BOT_REPORTS/_smoke_imgend.py
"""
import contextlib
import os
import re
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）
_SMOKE_OWN_DATA_DIR = None
if not os.environ.get("QQBOT_DATA_DIR"):
    _SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_imgend_iso_")
    os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402
import qq_tools_builtin as T  # noqa: E402
import qq_tools  # noqa: E402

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

_IMG_END_RE = re.compile(
    r"AGENT_IMG_END msg_id=(\S+) chat=(\S+)/(\S+) trigger=(\S+) "
    r"imgs=(\d+) record=(\d) looked=(\d) outcome=(\w+) rt=(\d+\.\d{2})$")


def img_ends(log):
    """从日志里取 AGENT_IMG_END 行，解析成字典。"""
    rows = []
    for l in log:
        m = _IMG_END_RE.match(l)
        if m:
            rows.append(dict(zip(
                ("msg_id", "chat_type", "chat_id", "trigger", "imgs",
                 "record", "looked", "outcome", "rt"), m.groups())))
    return rows


class NullDaemon(object):
    """agent 侧桩：只带 process 会用到的方法，其余 no-op。
    send_boom=True 时 send 抛异常（发送段 error 用例）。"""

    def __init__(self, history=None, send_boom=False):
        self._history = list(history or [])
        self.acked = []
        self.sent = []
        self.reactions = []
        self._send_boom = send_boom

    def history(self, chat_type, chat_id, limit=30):
        return self._history[-limit:] if limit else list(self._history)

    def ack(self, ids):
        self.acked += list(ids)

    def send(self, chat_type, chat_id, texts, reply_message_id=None):
        if self._send_boom:
            raise RuntimeError("smoke-send-boom")
        self.sent.append(list(texts))

    def set_msg_reaction(self, message_id, emoji_id, on=True):
        self.reactions.append((str(message_id), str(emoji_id), bool(on)))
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


OWNER_QQ = "10086"

_REC_TEXT = "[合并转发记录，2条]\n张三: 看这个 [图片1]\n李四: 好家伙 [图片2]"


def run_case(msg, mode="ask", prob=0.0, vision_on=True, vision_raise=None,
             v2=True, v2_reply="测试回复", anti=False, gate="Y",
             tool_loop=None, search_fn=None, build_raise=None,
             send_boom=False, gdf_empty=False):
    """统一的 process() 打桩面（照 _smoke_vision_look.run_case，补本单要的
    主人路径/工具循环/搜索打桩）。tool_loop=None 不打桩（读隔离空配置=关）；
    search_fn 打桩 search_web（返回 (文本, backend)）；build_raise 让
    build_messages 抛异常（Z-25 error 用例）。send_boom=True 时桩 daemon 的
    send 抛异常（发送段 error 用例）；gdf_empty=True 时跨会话复读断路器
    把文字全部丢掉（走到最终收尾却什么都没发的用例）。
    2026-12-03 起识图成功后回复走 _generate_reply_v2 策略层（vision=…）：
    不再桩掉 _generate_reply_v2（真身才知道怎么带图、怎么记 _vision_state），
    打桩面改为 call_vision + call_glm_with_fallback（纯文字链）；识图桩返回
    合法 JSON（say=["识图回复"]，真身的结构化解析照常吃掉）；rec["v2msgs"]
    改记纯文字链收到的 messages（第 10 组看的是文字链系统提示里的搜索结果）。"""
    rec = {"vcalls": [], "v2msgs": [], "contents": [], "search": []}

    def _cv(messages, image_urls, daemon=None, record=False):
        rec["vcalls"].append({"urls": list(image_urls or []), "record": record})
        if vision_raise is not None:
            raise vision_raise
        return "vm", ('{"want":2,"say":["识图回复"],"emoji":null,"memory":[],'
                      '"wait":false,"voice":false,"sticker":null,'
                      '"quiet_minutes":null,"actions":[]}')

    def _bm(daemon, m, ctx_k=32):
        if build_raise is not None:
            raise build_raise
        msgs = [{"role": "system", "content": "SYS"},
                {"role": "user", "content": "BODY"}]
        rec["contents"].append(msgs[0]["content"])
        return msgs, "P"

    def _glm(messages, *a, **k):
        rec["v2msgs"].append([dict(x) for x in messages])
        return "m2", v2_reply

    stubs = dict(build_messages=_bm, call_vision=_cv,
                 call_glm_with_fallback=_glm,
                 _caption_enqueue=lambda *a, **k: None,
                 _caption_get=lambda *a, **k: None,
                 reply_v2_on=lambda: v2,
                 web_search_enabled=lambda: True,
                 vision_enabled=lambda: vision_on,
                 vision_mode=lambda: mode,
                 vision_caption_on=lambda: False,
                 vision_prob=lambda: prob,
                 chat_anti_interrupt_enabled=lambda: anti,
                 lean_ctx_on=lambda: True,
                 owner_qq=lambda: OWNER_QQ,
                 # 主人路径的旁支全部关死（离线零副作用）
                 _tool_confirm_intercept=lambda m: None,
                 _handle_devctrl=lambda d, m: False,
                 _handle_draw=lambda d, m: False,
                 _intent_command=lambda d, m: False,
                 _log_context_dump=lambda *a, **k: None)
    if tool_loop is not None:
        stubs["_tool_loop_on"] = lambda: tool_loop
    if search_fn is not None:
        def _sw(query):
            rec["search"].append(str(query))
            return "搜索到的资料。", "stub"
        stubs["search_web"] = _sw
    else:
        def _no_search(*a, **k):
            raise AssertionError("离线冒烟不应真调 search_web")
        stubs["search_web"] = _no_search
    if anti:
        stubs["_reply_gate_v2"] = \
            lambda daemon, m, messages, persona: gate
        stubs["_interrupt_gate"] = lambda daemon, m, persona: False
    if gdf_empty:
        stubs["_global_dup_filter"] = lambda texts, m: []
    dm = NullDaemon(send_boom=send_boom)
    with patched(A, out=lambda line: ALOG.append(str(line)),
                 log_usage=lambda *a, **k: None):
        A.PLUGIN_HOST.on_message_all = lambda msg: None
        A.PLUGIN_HOST.daemon = dm
        with patched(A, **stubs):
            n0 = len(ALOG)
            try:
                A.process(dm, msg)
                rec["raised"] = None
            except Exception as e:
                rec["raised"] = e
            rec["log"] = ALOG[n0:]
    rec["dm"] = dm
    return rec


_mids = iter(range(900100, 909900))

# ================ Z-25：带图消息收尾日志 ================

# 1：keyword+图 识图成功 → 恰一条收尾行、字段齐全
msg1 = group_msg("这张图好笑", "90000101", trig="keyword",
                 image_urls=["https://img.example/k1.jpg"])
r1 = run_case(msg1, mode="ask")
rows1 = img_ends(r1["log"])
chk("1a keyword+图：恰一条 AGENT_IMG_END、outcome=text looked=1",
    len(rows1) == 1 and rows1[0]["outcome"] == "text"
    and rows1[0]["looked"] == "1", rows1)
chk("1b 字段齐全：msg_id/chat/trigger/imgs/record/rt 两位小数",
    rows1 and rows1[0]["msg_id"] == "7001" and rows1[0]["chat_type"] == "group"
    and rows1[0]["chat_id"] == "555001" and rows1[0]["trigger"] == "keyword"
    and rows1[0]["imgs"] == "1" and rows1[0]["record"] == "0"
    and re.match(r"^\d+\.\d{2}$", rows1[0]["rt"]) is not None, rows1)
chk("1c 回复真的发出（识图回复）",
    any("识图回复" in t for t in r1["dm"].sent), r1["dm"].sent)

# 2：识图总开关关+图+@ → 走文本链 → looked=0 outcome=text
msg2 = group_msg("看看这个", "90000102", trig="at", at_me=True,
                 image_urls=["https://img.example/o1.jpg"])
r2 = run_case(msg2, mode="ask", vision_on=False)
rows2 = img_ends(r2["log"])
chk("2 识图关+图+@：looked=0 outcome=text、恰一条",
    len(rows2) == 1 and rows2[0]["outcome"] == "text"
    and rows2[0]["looked"] == "0" and rows2[0]["trigger"] == "at", rows2)

# 3：反闸门判 N+图 → 沉默 → outcome=silent
msg3 = group_msg("大伙看看", "90000103",
                 image_urls=["https://img.example/g1.jpg"])
r3 = run_case(msg3, mode="ask", anti=True, gate="N")
rows3 = img_ends(r3["log"])
chk("3a 闸门判 N：outcome=silent looked=0、不发送、已 ack",
    len(rows3) == 1 and rows3[0]["outcome"] == "silent"
    and rows3[0]["looked"] == "0" and r3["dm"].sent == []
    and msg3["id"] in r3["dm"].acked, (rows3, r3["dm"].acked))
chk("3b 有 AGENT_GATE_V2 verdict=N 日志",
    any("AGENT_GATE_V2" in l and "verdict=N" in l for l in r3["log"]),
    r3["log"])

# 4：all_prob prob=0 群闲聊+图 → ZERO_SKIP 沉默
msg4 = group_msg("无聊", "90000104",
                 image_urls=["https://img.example/z1.jpg"])
r4 = run_case(msg4, mode="all_prob", prob=0.0)
rows4 = img_ends(r4["log"])
chk("4 all_prob prob=0：ZERO_SKIP 后 outcome=silent looked=0",
    len(rows4) == 1 and rows4[0]["outcome"] == "silent"
    and rows4[0]["looked"] == "0"
    and any("AGENT_VISION_ZERO_SKIP" in l for l in r4["log"]),
    (rows4, r4["log"]))

# 5：v2 只挂表情（带图、识图关）→ outcome=reaction、挂触发消息
msg5 = group_msg("看看这个", "90000105", trig="at", at_me=True,
                 image_urls=["https://img.example/rj1.jpg"])
r5 = run_case(msg5, mode="ask", vision_on=False, v2_reply="[回应:129]")
rows5 = img_ends(r5["log"])
chk("5a v2 只挂表情：outcome=reaction、恰一条",
    len(rows5) == 1 and rows5[0]["outcome"] == "reaction", rows5)
chk("5b 表情挂在触发消息上、正文不发",
    r5["dm"].reactions == [("90000105", "129", True)]
    and r5["dm"].sent == [], (r5["dm"].reactions, r5["dm"].sent))

# 6：_process_impl 抛异常 → outcome=error 且异常原样重抛
msg6 = group_msg("看看这个", "90000106", trig="at", at_me=True,
                 image_urls=["https://img.example/e1.jpg"])
boom = RuntimeError("boom-build")
r6 = run_case(msg6, mode="ask", build_raise=boom)
rows6 = img_ends(r6["log"])
chk("6a build_messages 抛异常：outcome=error、恰一条收尾行",
    len(rows6) == 1 and rows6[0]["outcome"] == "error", rows6)
chk("6b 异常原样重抛（同一对象，不吞）",
    r6["raised"] is boom, repr(r6["raised"]))

# 7：不带图消息 → 零条收尾行
msg7 = group_msg("今天天气不错", "90000107")
r7 = run_case(msg7)
chk("7 不带图：零条 AGENT_IMG_END、回复照常",
    img_ends(r7["log"]) == [] and r7["dm"].sent, r7["log"])

# 8：转发记录+图+@ → record=1 looked=1 outcome=text
msg8 = group_msg(_REC_TEXT, "90000108", trig="at", at_me=True,
                 image_urls=["https://img.example/f1.jpg",
                             "https://img.example/f2.jpg"])
r8 = run_case(msg8, mode="ask")
rows8 = img_ends(r8["log"])
chk("8 转发记录：record=1 looked=1 outcome=text、imgs=2",
    len(rows8) == 1 and rows8[0]["record"] == "1"
    and rows8[0]["looked"] == "1" and rows8[0]["outcome"] == "text"
    and rows8[0]["imgs"] == "2", rows8)

# 8b–8e（审查发回补钉）：outcome 不能记错——走到发送收尾 ≠ 回了
# 8b：发送段抛异常 → error（不是 text）
msg8b = group_msg("这张图好笑", "90000108b", trig="keyword",
                  image_urls=["https://img.example/k1b.jpg"])
r8b = run_case(msg8b, mode="ask", send_boom=True)
rows8b = img_ends(r8b["log"])
chk("8b 发送段抛异常：outcome=error、既有 AGENT_ERROR 行照旧",
    len(rows8b) == 1 and rows8b[0]["outcome"] == "error"
    and any("AGENT_ERROR" in l and "send_failed" in l for l in r8b["log"]),
    (rows8b, [l for l in r8b["log"] if "AGENT_ERROR" in l]))

# 8c：走到最终收尾、但文字全被复读断路器丢掉 → 什么都没发 → silent
msg8c = group_msg("这张图好笑", "90000108c", trig="keyword",
                  image_urls=["https://img.example/k1c.jpg"])
r8c = run_case(msg8c, mode="ask", gdf_empty=True)
rows8c = img_ends(r8c["log"])
_done8c = [l for l in r8c["log"] if "AGENT_DONE" in l and "no_reply" in l]
chk("8c 走到最终收尾但什么都没发：outcome=silent（AGENT_DONE 带 no_reply）",
    len(rows8c) == 1 and rows8c[0]["outcome"] == "silent" and len(_done8c) == 1
    and r8c["dm"].sent == [], (rows8c, _done8c))

# 8d：裸@带图 + 视觉失败 + 表情回应启用 → reaction、looked=1
msg8d = group_msg("", "90000108d", trig="at", at_me=True,
                  image_urls=["https://img.example/bd.jpg"])
r8d = run_case(msg8d, mode="ask", vision_raise=RuntimeError("smoke-vision-boom"))
rows8d = img_ends(r8d["log"])
chk("8d 裸@带图+视觉失败+表情启用：outcome=reaction looked=1、表情已挂",
    len(rows8d) == 1 and rows8d[0]["outcome"] == "reaction"
    and rows8d[0]["looked"] == "1" and len(r8d["dm"].reactions) == 1
    and any("裸@图看不了→表情回应" in l for l in r8d["log"]),
    (rows8d, r8d["dm"].reactions))

# 8e：裸@带图 + 视觉失败 + 表情回应未启用 → silent（AGENT_BARE_AT_SKIP）
_rc_path = A.REPLY_CONFIG_PATH
_old_rc = None
if os.path.isfile(_rc_path):
    _old_rc = open(_rc_path, "rb").read()
with open(_rc_path, "w", encoding="utf-8") as _f:
    _f.write('{"reaction_enabled": false}')
try:
    msg8e = group_msg("", "90000108e", trig="at", at_me=True,
                      image_urls=["https://img.example/be.jpg"])
    r8e = run_case(msg8e, mode="ask", vision_raise=RuntimeError("smoke-vision-boom"))
finally:
    A._JSON_CACHE["sig"].pop(_rc_path, None)
    A._JSON_CACHE["val"].pop(_rc_path, None)
    if _old_rc is None:
        try:
            os.remove(_rc_path)
        except OSError:
            pass
    else:
        with open(_rc_path, "wb") as _f:
            _f.write(_old_rc)
    A._JSON_CACHE["sig"].pop(_rc_path, None)
    A._JSON_CACHE["val"].pop(_rc_path, None)
rows8e = img_ends(r8e["log"])
chk("8e 裸@带图+视觉失败+表情未启用：outcome=silent（AGENT_BARE_AT_SKIP）",
    len(rows8e) == 1 and rows8e[0]["outcome"] == "silent"
    and r8e["dm"].reactions == []
    and any("AGENT_BARE_AT_SKIP" in l for l in r8e["log"]),
    (rows8e, [l for l in r8e["log"] if "BARE_AT" in l]))


# ================ Z-28：工具循环下跳过关键词自动搜索 ================

# 9：工具循环开+主人+命中搜索词 → search_web 零调用
msg9 = group_msg("帮我查一下今天的天气", "90000109", trig="at", at_me=True,
                 sender=OWNER_QQ)
r9 = run_case(msg9, tool_loop=True, search_fn=None)
chk("9 工具循环开+主人：search_web 零调用、无 AGENT_SEARCH",
    r9["search"] == [] and not any("AGENT_SEARCH" in l for l in r9["log"]),
    (r9["search"], [l for l in r9["log"] if "SEARCH" in l]))

# 10：对照：工具循环关+主人 → 照旧搜一次
msg10 = group_msg("帮我查一下今天的天气", "90000110", trig="at", at_me=True,
                  sender=OWNER_QQ)
r10 = run_case(msg10, tool_loop=False, search_fn=True)
chk("10 对照（循环关+主人）：search_web 恰一次、有 AGENT_SEARCH、注入 system",
    len(r10["search"]) == 1
    and any("AGENT_SEARCH" in l and "backend=stub" in l for l in r10["log"])
    and "联网搜索结果" in r10["v2msgs"][0][0]["content"],
    (r10["search"], [l for l in r10["log"] if "SEARCH" in l]))

# 11：对照：工具循环开+非主人 → 照旧搜一次
msg11 = group_msg("帮我查一下今天的天气", "90000111", trig="at", at_me=True,
                  sender="777")
r11 = run_case(msg11, tool_loop=True, search_fn=True)
chk("11 对照（循环开+非主人）：search_web 恰一次",
    len(r11["search"]) == 1
    and any("AGENT_SEARCH" in l for l in r11["log"]), r11["search"])

# ================ Z-29：表情回应挂靠目标 ================

# 12：引用回复+[回应:4] → 挂 reply_id
msg12 = group_msg("给这条点赞", "90000112", trig="reply_to_bot", at_me=True,
                  has_reply=True, reply_id="556600111")
r12 = run_case(msg12, v2_reply="[回应:4]")
chk("12a 引用回复：set_msg_reaction 收到 reply_id、日志 mid 一致",
    r12["dm"].reactions == [("556600111", "4", True)]
    and any("AGENT_REACTION mid=556600111 emoji=4 ok=True" in l
            for l in r12["log"]), (r12["dm"].reactions, r12["log"]))
chk("12b 只挂表情时正文不发（v2 reaction-only）",
    r12["dm"].sent == [], r12["dm"].sent)

# 13：无引用对照 → 挂触发消息的 message_id
msg13 = group_msg("赞一个", "90000113", trig="at", at_me=True)
r13 = run_case(msg13, v2_reply="[回应:4]")
chk("13 无引用对照：挂触发消息的 message_id",
    r13["dm"].reactions == [("90000113", "4", True)],
    r13["dm"].reactions)

# 14：has_reply=True 但 reply_id="" → 退回触发消息的 message_id
msg14 = group_msg("给这条点赞", "90000114", trig="reply_to_bot", at_me=True,
                  has_reply=True, reply_id="")
r14 = run_case(msg14, v2_reply="[回应:4]")
chk("14 reply_id 空：退回触发消息的 message_id",
    r14["dm"].reactions == [("90000114", "4", True)],
    r14["dm"].reactions)

# 15：react 工具（工厂注入 _react_target_id）：一份目标选择两处共用
_fake_dm = NullDaemon()
_run = T._react_run(A._react_target_id)
_mq = group_msg("给这条点赞", "90000115", has_reply=True, reply_id="556600222")
_res15a = _run(_fake_dm, _mq, {"emoji_id": "4"})
_mn = group_msg("赞一个", "90000116")
_res15b = _run(_fake_dm, _mn, {"emoji_id": "4"})
chk("15 react 工具：有引用→reply_id、无引用→message_id、结果 ok",
    _fake_dm.reactions == [("556600222", "4", True),
                           ("90000116", "4", True)]
    and _res15a.get("ok") is True and _res15b.get("ok") is True,
    (_fake_dm.reactions, _res15a))

# 16：register_builtin 接线后 get_tool("react") 行为一致（幂等登记）
try:
    T.register_builtin(A.search_web, react_target_fn=A._react_target_id)
    _tool = qq_tools_tool = None
    _tool = qq_tools.get_tool("react")
    _w_dm = NullDaemon()
    _w_msg = group_msg("给这条点赞", "90000117", has_reply=True,
                       reply_id="556600333")
    _w_res = _tool["run"](_w_dm, _w_msg, {"emoji_id": "4"})
    chk("16 登记表里的 react 工具：挂靠目标走 _react_target_id",
        _tool is not None and callable(_tool.get("run"))
        and _w_dm.reactions == [("556600333", "4", True)]
        and _w_res.get("ok") is True, (_w_dm.reactions, _w_res))
except Exception as _te:
    chk("16 登记表里的 react 工具：挂靠目标走 _react_target_id", False,
        repr(_te))

# ================ Z-35：load_json_const 100ms 新鲜窗口 ================

_probe = os.path.join(_SMOKE_OWN_DATA_DIR or tempfile.mkdtemp(
    prefix="qqbot_imgend_z35_"), "z35_probe.json")
_real_json_load = A.json.load
_jlc = {"n": 0}


def _counting_json_load(f):
    _jlc["n"] += 1
    return _real_json_load(f)


with patched(A.json, load=_counting_json_load):
    # 写 v1 → 首读（必然读盘、建缓存）
    with open(_probe, "w", encoding="utf-8") as f:
        f.write('{"k":"aaaa"}')
    st0 = os.stat(_probe)
    _mt = st0.st_mtime
    _sig = (st0.st_mtime_ns, st0.st_size)
    v1 = A.load_json_const(_probe, None)
    _n1 = _jlc["n"]
    # 写 v2：同样 13 字节，utime 把 mtime 拨回 v1 的（=同一签名，Z-35 场景）
    with open(_probe, "w", encoding="utf-8") as f:
        f.write('{"k":"bbbb"}')
    os.utime(_probe, ns=(_sig[0], _sig[0]))
    st0b = os.stat(_probe)
    chk("17a 造场景成立：两次写签名相同（mtime_ns+size）",
        (st0b.st_mtime_ns, st0b.st_size) == _sig, (st0b.st_mtime_ns, _sig))

    # 17：窗口内（mtime+50ms）→ 不信缓存，立刻读到新值
    with patched(A.time, time=lambda: _mt + 0.05):
        v2 = A.load_json_const(_probe, None)
        _n2 = _jlc["n"]
    chk("17 窗口内：第二次写入后立刻读拿到新值、真的读盘",
        isinstance(v2, dict) and v2.get("k") == "bbbb" and _n2 == _n1 + 1,
        (v2, _n1, _n2))

    # 18：窗口内连读两次 → 每次都读盘（不信缓存）
    with patched(A.time, time=lambda: _mt + 0.05):
        v2b = A.load_json_const(_probe, None)
        _n3 = _jlc["n"]
        v2c = A.load_json_const(_probe, None)
        _n4 = _jlc["n"]
    chk("18 窗口内连读：每次都读盘（计数 +2）、值一致",
        _n4 == _n3 + 1 and v2b == v2c == {"k": "bbbb"}, (_n3, _n4))

    # 19：窗口外（真实时间，睡过 100ms 窗口）→ 命中缓存不读盘；
    # 同签名新写入也读不到（旧行为）
    time.sleep(0.15)
    v2d = A.load_json_const(_probe, None)
    _n5 = _jlc["n"]
    with open(_probe, "w", encoding="utf-8") as f:
        f.write('{"k":"cccc"}')
    os.utime(_probe, ns=(_sig[0], _sig[0]))
    time.sleep(0.15)
    v3 = A.load_json_const(_probe, None)
    _n6 = _jlc["n"]
    chk("19 窗口外：命中缓存不读盘、行为与从前完全一致（同签名读不到新值）",
        v2d == {"k": "bbbb"} and _n5 == _n4
        and v3 == {"k": "bbbb"} and _n6 == _n5,
        (v2d, v3, _n4, _n5, _n6))

# ---------------- 收尾 ----------------

if _SMOKE_OWN_DATA_DIR:
    shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)

print("\n== 结果: %s ==" % ("全部通过" if not fails else "失败 %d 项" % len(fails)))
sys.exit(1 if fails else 0)
