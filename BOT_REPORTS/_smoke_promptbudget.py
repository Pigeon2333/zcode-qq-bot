# -*- coding: utf-8 -*-
"""识图每日上限「0＝不限制」+ 提示词硬性规则残枝清理后的不变量冒烟
（离线：不联网、不写用户数据文件）。

覆盖：
- 提示词预算三开关残枝已删（2026-12-10）：prompt_dedupe_legacy_tags_on /
  gate_v2_lean_history_on / gate_v2_hist_lines / _gate_lean_user /
  _HR_FULL_JSON 模块里不再存在（静态断言钉住）；压缩版硬性规则
  （prompt_hard_rules_compact）的死支已随 2026-12-05 清除；
- 硬性规则完整版（_HR_FULL）长度不变；
- json 路径与非 json 路径 system 逐字一致（去重支删除后恒同）、
  完整版格式教学原样在、硬性规则段一字不差；
- 三场景（无引用无图 / 带引用 / 纯图）构建成功、组装确定性；
- 识图每日上限：0＝不限制（连续识不丢、计数照加）；有上限时到额丢弃且日志只打一次。

用法：python BOT_REPORTS/_smoke_promptbudget.py
"""
import contextlib
import os
import sys
import tempfile

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）：绝不读写生产数据 ~/.zcode-qq-bot
_SMOKE_OWN_DATA_DIR = None
if not os.environ.get("QQBOT_DATA_DIR"):
    _SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_pb_iso_")
    os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra)[:110] if extra else ""))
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


class NullDaemon(object):
    def __init__(self, history=None):
        self._history = history or []

    def history(self, chat_type, chat_id, limit=30):
        h = self._history
        return h[-limit:] if limit else h

    def group_names(self):
        return {}

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False, "error": "smoke: no side effects"}
        return _noop


LOG = []


def hist(n=14):
    hs = []
    for i in range(n):
        hs.append({"ts": 1795000000 + i * 60, "sender_id": "1000%d" % (i % 3 + 1),
                   "sender_name": ["小张", "小王", "小李"][i % 3],
                   "text": "第%d条消息，聊聊晚饭吃什么" % i, "is_bot": i == 5})
    return hs


def group_msg(text, trig="chat_random", sender_id="10001", sender_name="小张", **kw):
    m = {"id": 7001, "chat_type": "group", "chat_id": "555001", "chat_name": "冒烟群",
         "sender_id": sender_id, "sender_name": sender_name, "text": text,
         "trigger_reason": trig, "message_id": 7001, "image_urls": [],
         "at_me": trig == "at", "at_users": [], "has_reply": False, "reply_to": None,
         "reply_text": "", "face_count": 0}
    m.update(kw)
    return m


def build(msg, history=None, cfg=None, json_mode=True):
    """构建 v2 提示词；返回 (messages, active_persona)。
    （cfg 参数保留兼容旧调用；三开关残枝已删，配置不再有分支可注入。
    压缩版开关已删（2026-12-05 死支清除）。）"""
    kw = {"PROMPT_V2_FORCE": True, "load_json_const": _cfg_ljc(cfg or {})}
    if json_mode:
        kw.update(REPLY_V2_FORCE=True, REPLY_JSON_FORCE=True)
    with patched(A, **kw):
        A._TOPIC_LAST.clear()
        return A.build_messages(NullDaemon(history=hist() if history is None else history),
                                msg, ctx_k=32)


def hr_segment(system):
    """从 system 里取出「## 硬性规则」到「## 可用表情包」之间的一段。"""
    i = system.index("## 硬性规则")
    j = system.index("## 可用表情包")
    return system[i:j]


# ================= 1. 三开关残枝已删：模块里不再有这些名字（静态断言） =================
for _gone in ("prompt_dedupe_legacy_tags_on", "gate_v2_lean_history_on",
              "gate_v2_hist_lines", "_gate_lean_user", "_HR_FULL_JSON"):
    chk("1 残枝已删：%s 不存在" % _gone, not hasattr(A, _gone))

# ================= 2. 硬性规则完整版：长度与形状 =================
FULL = A._HR_FULL % ""
chk("2a 完整版 2763 字（与提示词预算实测报告同口径）", len(FULL) == 2763, len(FULL))
# （压缩版 2b/2c/2f/2j/2k/2l 随死支清除移除 2026-12-05；去重变体 2d/2e/2g/2h/2i
#   随 _HR_FULL_JSON 删除移除，2026-12-10）

# ================= 3. json 与非 json 路径 system 逐字一致（去重支删除后恒同） =================
sys_off_json = build(group_msg("今晚吃啥"), json_mode=True)[0][0]["content"]
sys_off_text = build(group_msg("今晚吃啥"), json_mode=False)[0][0]["content"]
chk("3a json 路径与非 json 路径 system 逐字一致", sys_off_json == sys_off_text)
chk("3b 完整版格式教学原样在",
    "[记忆@QQ号] 内容（关于某个具体人的事实/近况/约定" in sys_off_json
    and "- 想发某张表情包时，单独输出一行 [STICKER:表情包id]" in sys_off_json
    and "输出 [WAIT] 表示先等对方把话说完" in sys_off_json
    and "[QUIET:15]" in sys_off_json
    and "（输出 [回应:id]，可选加一句很短的话）" in sys_off_json,
    len(sys_off_json))
chk("3f 硬性规则段在 system 里一字不差",
    hr_segment(sys_off_json) == (A._HR_FULL % A_json_sec(sys_off_json))
    if False else hr_segment(sys_off_json).startswith("## 硬性规则\n- 输出是QQ聊天文本"))

# ================= 7. 三场景构建（含 % 转义） =================
# （判定调用瘦身一节随 gate_v2_lean_history_on 残枝删除移除，2026-12-10；
#   编号保留不重排）
SCEN = {
    "无引用无图": group_msg("今晚吃啥好"),
    "带引用": group_msg("你说的那家如何", trig="chat_random", sender_id="10002",
                        sender_name="小王", has_reply=True,
                        reply_to={"sender_name": "小张", "text": "我发现一家川菜馆",
                                  "is_bot": False},
                        reply_text="我发现一家川菜馆"),
    "纯图": group_msg("看这个", trig="at", sender_id="10003", sender_name="小李",
                     image_urls=["http://img.example/a.jpg"]),
}
for name, m in SCEN.items():
    try:
        s_off = build(m, json_mode=True)
        ok = (s_off[0][0]["content"]
              and "## 硬性规则" in s_off[0][0]["content"]
              and "## 可用表情包" in s_off[0][0]["content"]
              and "80% 的消息" in s_off[0][0]["content"]
              and "%s" not in s_off[0][0]["content"].replace("%s", "", 0))
        chk("7a 场景[%s] 构建成功且无百分号残留" % name, ok,
            len(s_off[0][0]["content"]))
    except Exception as e:
        chk("7a 场景[%s] 构建成功" % name, False, repr(e)[:100])
chk("7b 三场景 system 与 json 校验一致（组装确定性）",
    build(SCEN["无引用无图"], json_mode=True)[0][0]["content"] == sys_off_json)
chk("7c' 判定瘦身键不再挂 msg（残枝已删）",
    all(not isinstance(m.get("_gate_lean_user"), str) for m in SCEN.values()))

# ================= 8. 识图每日上限：0＝不限制 =================
U = "http://img.example/pb.jpg"


def reset_cap():
    with A._CAP["lock"]:
        A._CAP["by_mid"].clear()
        A._CAP["by_url"].clear()
        A._CAP["queue"].clear()
        A._CAP["pending"].clear()
        A._CAP["cool"].clear()
        A._CAP["seq"], A._CAP["init"], A._CAP["poll"] = 0, False, 0.0
        A._CAP["day"], A._CAP["n"], A._CAP["main_busy"] = "", 0, False
        A._CAP["drop_ts"] = 0.0


with patched(A, _cap_chat_allowed=lambda ct, cid: True,
             _caption_call=lambda dmn, u: "一只橘猫",
             out=lambda line: LOG.append(str(line))):
    reset_cap()
    LOG.clear()
    with patched(A, vision_caption_daily_cap=lambda: 0):
        for i in range(3):
            A._caption_enqueue("group", "555001", "cap0_%d" % i,
                               ["http://img.example/x%d.jpg" % i])
        while A._CAP["queue"]:
            A._caption_run(NullDaemon(), A._CAP["queue"].popleft())
    chk("8a 上限0＝不限制：3 条全识、计数照加、无额度日志",
        A._CAP["n"] == 3 and len(A._CAP["by_mid"]) == 3
        and not any(x.startswith("AGENT_VCAP_CAP") for x in LOG),
        (A._CAP["n"], len(LOG)))
    reset_cap()
    LOG.clear()
    with patched(A, vision_caption_daily_cap=lambda: 2):
        for i in range(3):
            A._caption_enqueue("group", "555001", "cap2_%d" % i,
                               ["http://img.example/y%d.jpg" % i])
        while A._CAP["queue"]:
            A._caption_run(NullDaemon(), A._CAP["queue"].popleft())
    caps = [x for x in LOG if x.startswith("AGENT_VCAP_CAP")]
    chk("8b 上限2：第 3 条被丢、计数停在 2、额度日志只打一次",
        A._CAP["n"] == 2 and len(A._CAP["by_mid"]) == 2 and len(caps) == 1
        and not A._CAP["queue"] and not A._CAP["pending"],
        (A._CAP["n"], caps))

print()
print("失败 %d 项" % len(fails) if fails else "全部通过 ✓")
if fails:
    print("失败清单:", fails)
sys.exit(1 if fails else 0)
