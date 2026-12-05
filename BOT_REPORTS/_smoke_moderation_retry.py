# -*- coding: utf-8 -*-
"""冒烟：模型服务内容审核拒绝的兜底——去掉热点段、同一候选再试一次（2026-12-03）。

规格：派单 A1–A4（识图 call_vision 与纯文字 call_glm_with_fallback 两条链都加；
每条消息最多去一次热点；首次被拒的那次尝试在文字链不记健康度、不冷却；
不是审核拒绝、或系统提示里没有热点段：行为与原先逐字一致）。用例与规格对应：

  a  is_moderation_reject 真值表（400＋敏感 / 400＋不安全 / 400＋别的 /
     500＋敏感 / 非 dict）                                          [A1]
  b  strip_hot_brief：画像块+热点段+### 日期小节+紧跟的 ## 说话去AI味原则
     → 恰好只去掉热点段；热点段后是空行；热点段在末尾；没有热点段 → 空串；
     只有标题行（去掉不足 20 字符）→ 空串                            [A1]
  c  call_vision：第 1 个候选第 1 次审核拒绝 → 去热点段、同一候选再试一次，
     第二次同一模型、系统提示无热点段、user 内容原样；NOHOT 行；正常返回 [A2]
  d  call_vision：第 1 个候选两次都被拒 → 第 2 个候选拿到去掉热点段的系统
     提示；不无限重试（每个候选最多两次）                            [A2]
  e  call_vision：非审核类 400（content.type 那种）不重试（原有行为）  [A2]
  f  call_glm_with_fallback：第 1 次审核拒绝、第 2 次 200 → log_usage 记
     一次、是这个模型；MH.record_failure 未被触发；传入的 messages 不被
     改动；系统提示里没有热点段时不重试（每个候选一次、照旧冷却）      [A3]
  g  call_glm_with_fallback：两次被拒 → 落到下一个候选、带去掉热点段的
     messages                                                        [A3]
  h  回归守卫：没有审核拒绝时，传给 glm_chat 的 messages 与传入的是同一
     个对象、逐字相同                                                [A3]

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录（照
_smoke_vision_look.py 的做法）；全部模型调用打桩，零联网、不起服务。
用法：python BOT_REPORTS/_smoke_moderation_retry.py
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
    _SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_modrt_iso_")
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
    """候选循环用到的 RT 面：pinned / cooldowns / cooldown / set_current。"""

    def __init__(self):
        self.pinned = None
        self.cooldowns = {}
        self.current = None

    def cooldown(self, k, sec=0):
        self.cooldowns[k] = time.time() + max(0, sec)

    def set_current(self, m, kid=None):
        self.current = m


class _MHFake(object):
    """健康度面：record_failure / record_success 只计数。"""

    def __init__(self):
        self.failures = []
        self.successes = 0

    def record_failure(self, exc=None, status=None, text=None):
        self.failures.append({"status": status, "text": text,
                              "exc": repr(exc) if exc else None})

    def record_success(self):
        self.successes += 1


# 仿真系统提示：画像块 + 热点段（## 近几天热点速览 + ### 日期小节）+ 紧跟的下一节
SYS_HOT = (
    "你是群友「小智」，说话口语化。\n"
    "## 群成员画像\n"
    "- 张三：爱聊美食\n"
    "\n\n## 近几天热点速览（按日分组的新闻/热搜摘要——包括昨天前天的旧闻）\n"
    "### 12-02（今日）\n"
    "- 某明星官宣结婚\n"
    "- 某新片票房破纪录\n"
    "### 12-01（更早）\n"
    "- 某地开通新地铁\n"
    "## 说话去AI味原则（必须遵守）\n"
    "像真人聊天，不要客服腔。")
REJECT_DATA = {"error": {"message": "系统检测到输入或生成内容可能包含"
                                    "不安全或敏感内容，请调整后重试"}}

# ---------------- a：is_moderation_reject 真值表 ----------------

chk("a1 400＋「不安全或敏感内容」→ True",
    A.is_moderation_reject(400, REJECT_DATA) is True)
chk("a2 400＋只写「敏感」→ True",
    A.is_moderation_reject(400, {"error": {"message": "可能包含敏感内容"}}) is True)
chk("a3 400＋只写「不安全」→ True",
    A.is_moderation_reject(400, {"error": {"message": "包含不安全内容"}}) is True)
chk("a4 400＋别的报错 → False",
    A.is_moderation_reject(400, {"error": {"message": "参数 max_tokens 取值范围错误"}})
    is False)
chk("a5 500＋敏感 → False",
    A.is_moderation_reject(500, REJECT_DATA) is False)
chk("a6 非 dict → False", A.is_moderation_reject(400, "敏感") is False)
chk("a7 非 400 的其它码 → False",
    A.is_moderation_reject(429, REJECT_DATA) is False
    and A.is_moderation_reject(503, REJECT_DATA) is False)

# ---------------- b：strip_hot_brief 四种形态 ----------------

_b_out = A.strip_hot_brief(SYS_HOT)
chk("b1 常规形态：恰好只去掉热点段（逐字比对）",
    _b_out == ("你是群友「小智」，说话口语化。\n"
               "## 群成员画像\n"
               "- 张三：爱聊美食\n"
               "\n\n"
               "## 说话去AI味原则（必须遵守）\n"
               "像真人聊天，不要客服腔。"), repr(_b_out)[:120])
chk("b1' 去掉后不含热点字样、保留画像与原则段",
    "热点速览" not in _b_out and "群成员画像" in _b_out
    and "说话去AI味原则" in _b_out, _b_out[:80])

SYS_BLANK = ("人设段。\n"
             "## 近几天热点速览（摘要）\n"
             "### 12-02\n"
             "- 条目甲\n"
             "- 条目乙\n"
             "\n"
             "## 下一段\n"
             "正文。")
_b2 = A.strip_hot_brief(SYS_BLANK)
chk("b2 热点段后是空行：去掉到空行为止、空行与后续段保留",
    "热点速览" not in _b2 and "条目甲" not in _b2 and "条目乙" not in _b2
    and _b2 == "人设段。\n\n## 下一段\n正文。", repr(_b2)[:120])

SYS_TAIL = ("人设段。\n"
            "## 近几天热点速览（摘要）\n"
            "### 12-02\n"
            "- 条目甲\n"
            "- 条目乙")
_b3 = A.strip_hot_brief(SYS_TAIL)
chk("b3 热点段在末尾：整段去掉、前面保留",
    _b3 == "人设段。", repr(_b3))

chk("b4 没有热点段 → 空串", A.strip_hot_brief("只有人设，没有热点。") == "")
chk("b4' 只有标题行（去掉不足 20 字符）→ 空串",
    A.strip_hot_brief("人设。\n## 近几天热点速览\n## 下一节\n正文") == "")
chk("b4'' 非字符串 → 空串", A.strip_hot_brief(None) == ""
    and A.strip_hot_brief(123) == "")

# ---------------- c：call_vision 去热点段重试（同一候选） ----------------


def run_vision(attempt_fn, cands):
    """call_vision 统一打桩面：本地化恒成功、模型链桩、RT/日志/用量全记录。"""
    rec = {"attempts": [], "log": [], "usage": [], "raised": None,
           "ret": None}

    def _out(line):
        rec["log"].append(str(line))

    def _attempt(m, kv, vmsgs, th, mt):
        rec["attempts"].append({"m": m, "kv": kv, "sys": vmsgs[0]["content"],
                                "user": vmsgs[1]["content"]})
        return attempt_fn(m, len(rec["attempts"]))

    with patched(A, out=_out, log_usage=lambda m, u, k, route=None:
                 rec["usage"].append((m, route)),
                 RT=_RTFake(), glm_chat=lambda *a, **k: (_ for _ in ()).throw(
                     AssertionError("离线冒烟不应直接调 glm_chat")),
                 vision_model=lambda: "vm-x",
                 _vision_candidates=lambda pref: list(cands),
                 resolve_thinking=lambda m, t="", route="reply": ({}, 600),
                 _img_to_datauri=lambda u, daemon=None:
                 "data:image/png;base64,AAA",
                 _vision_attempt=_attempt):
        try:
            rec["ret"] = A.call_vision(
                [{"role": "system", "content": SYS_HOT},
                 {"role": "user", "content": "BODY"}],
                ["https://img.example/x.jpg"])
        except Exception as e:
            rec["raised"] = e
    return rec


CANDS2 = [("k1", "KEY1", "vm-a", 0, 0), ("k2", "KEY2", "vm-b", 0, 0)]


def _attempt_c(m, n):
    if n == 1:
        return (400, REJECT_DATA)
    return (200, {"choices": [{"message": {"content": "看到了"},
                               "finish_reason": "stop"}]})


rec_c = run_vision(_attempt_c, CANDS2)
chk("c1 审核拒绝后同一候选再试一次（两次都是 vm-a）",
    len(rec_c["attempts"]) == 2
    and rec_c["attempts"][0]["m"] == "vm-a"
    and rec_c["attempts"][1]["m"] == "vm-a", rec_c["attempts"] and
    [(x["m"], x["kv"]) for x in rec_c["attempts"]])
chk("c2 第二次的系统提示没有热点段、其余段落还在",
    "热点速览" not in rec_c["attempts"][1]["sys"]
    and "群成员画像" in rec_c["attempts"][1]["sys"]
    and "说话去AI味原则" in rec_c["attempts"][1]["sys"],
    rec_c["attempts"][1]["sys"][:80])
chk("c2' 第一次的系统提示原本带着热点段（对照）",
    "热点速览" in rec_c["attempts"][0]["sys"])
chk("c3 user 内容原样（两次一致、正文开头不变）",
    rec_c["attempts"][0]["user"] == rec_c["attempts"][1]["user"]
    and rec_c["attempts"][1]["user"][0]["text"].startswith("BODY"))
chk("c4 out 收到 AGENT_VISION_NOHOT 行（含模型名）",
    any(l.startswith("AGENT_VISION_NOHOT") and "model=vm-a" in l
        and "审核拒绝" in l for l in rec_c["log"]), rec_c["log"])
chk("c5 正常返回（模型、正文）",
    rec_c["raised"] is None and rec_c["ret"] == ("vm-a", "看到了"),
    repr(rec_c["ret"]))
chk("c5' 成功按原分支记用量",
    rec_c["usage"] == [("vm-a", "caption")], rec_c["usage"])

# ---------------- d：第一个候选两次被拒 → 第二个候选带去热点段的提示 ----------------


def _attempt_d(m, n):
    return (400, REJECT_DATA)   # 永远审核拒绝


rec_d = run_vision(_attempt_d, CANDS2)
_d_per_model = {}
for _x in rec_d["attempts"]:
    _d_per_model[_x["m"]] = _d_per_model.get(_x["m"], 0) + 1
chk("d1 每个候选最多两次（vm-a 两次、vm-b 一次，共三次）",
    _d_per_model == {"vm-a": 2, "vm-b": 1}, _d_per_model)
chk("d2 第二个候选拿到的是去掉热点段的系统提示",
    "热点速览" not in rec_d["attempts"][2]["sys"]
    and "群成员画像" in rec_d["attempts"][2]["sys"],
    rec_d["attempts"][2]["sys"][:80])
chk("d2' 去热点段只做一次（NOHOT 只打一行）",
    sum(1 for l in rec_d["log"] if "AGENT_VISION_NOHOT" in l) == 1,
    rec_d["log"])
chk("d3 两个候选都失败 → 抛 RuntimeError（原有收口）",
    isinstance(rec_d["raised"], RuntimeError)
    and "模型链全部不可用" in str(rec_d["raised"]), repr(rec_d["raised"]))

# ---------------- e：非审核类 400（content.type）不重试 ----------------


def _attempt_e(m, n):
    return (400, {"error": {"message": "content.type 参数取值范围错误"}})


rec_e = run_vision(_attempt_e, [("k1", "KEY1", "vm-e-only", 0, 0)])
chk("e1 content.type 400 只试一次、不重试",
    len(rec_e["attempts"]) == 1, len(rec_e["attempts"]))
chk("e1' 无 NOHOT 行、有 AGENT_VISION_SKIP（原有行为）",
    not any("NOHOT" in l for l in rec_e["log"])
    and any("AGENT_VISION_SKIP" in l for l in rec_e["log"]), rec_e["log"])
chk("e2 全部候选失败 → 抛 RuntimeError",
    isinstance(rec_e["raised"], RuntimeError), repr(rec_e["raised"]))

# ---------------- f：call_glm_with_fallback 去热点段重试 ----------------


def run_glm(glm_fn, msgs, budget=30):
    """call_glm_with_fallback 统一打桩面：链、路由、健康度、用量全记录。"""
    rec = {"calls": [], "log": [], "usage": [], "raised": None, "ret": None}
    mh = _MHFake()
    rec["mh"] = mh

    def _out(line):
        rec["log"].append(str(line))

    def _glm(model, messages, timeout=40, extra_body=None, key=None):
        rec["calls"].append({"model": model, "msgs": messages, "key": key})
        return glm_fn(model, len(rec["calls"]))

    with patched(A, out=_out,
                 MH=mh, RT=_RTFake(),
                 glm_chat=_glm,
                 log_usage=lambda m, u, k, route=None:
                 rec["usage"].append((m, route)),
                 resolve_thinking=lambda m, t="", route="reply": ({}, 600),
                 _chain_candidates=lambda: [("k1", "KEY1", "m-a", 0, 0),
                                            ("k2", "KEY2", "m-b", 0, 0)],
                 _route_named=lambda route, cands: None,
                 econ_on=lambda: False):
        try:
            rec["ret"] = A.call_glm_with_fallback(msgs, "", budget_sec=budget,
                                                  route="reply")
        except Exception as e:
            rec["raised"] = e
    return rec


def _glm_f(model, n):
    if n == 1:
        return (400, REJECT_DATA)
    return (200, {"choices": [{"message": {"content": "正文"},
                               "finish_reason": "stop"}],
                  "usage": {"total_tokens": 9}})


msgs_f = [{"role": "system", "content": SYS_HOT},
          {"role": "user", "content": "hi"}]
rec_f = run_glm(_glm_f, msgs_f)
chk("f1 第一次拒绝后同一候选重试（两次都是 m-a）",
    [c["model"] for c in rec_f["calls"]] == ["m-a", "m-a"],
    [c["model"] for c in rec_f["calls"]])
chk("f2 第二次的 messages 系统提示没有热点段、其余段还在",
    "热点速览" not in rec_f["calls"][1]["msgs"][0]["content"]
    and "群成员画像" in rec_f["calls"][1]["msgs"][0]["content"],
    rec_f["calls"][1]["msgs"][0]["content"][:80])
chk("f3 成功返回、log_usage 记一次且是这个模型",
    rec_f["raised"] is None and rec_f["ret"] == ("m-a", "正文")
    and rec_f["usage"] == [("m-a", "reply")], (rec_f["ret"], rec_f["usage"]))
chk("f4 首次被拒不记健康度（record_failure 零调用、success 一次）",
    rec_f["mh"].failures == [] and rec_f["mh"].successes == 1,
    (rec_f["mh"].failures, rec_f["mh"].successes))
chk("f5 NOHOT 行打了一次（含 route）",
    sum(1 for l in rec_f["log"]
        if l.startswith("AGENT_MODEL_NOHOT") and "route=reply" in l) == 1,
    rec_f["log"])
chk("f6 调用方的 messages 不被改动（原对象、原内容）",
    rec_f["calls"][0]["msgs"] is msgs_f
    and msgs_f[0]["content"] == SYS_HOT
    and "热点速览" in msgs_f[0]["content"], msgs_f[0]["content"][:60])

# f'：系统提示里没有热点段 → 不重试，照旧逐候选失败
_SYS_PLAIN = "只有人设，没有热点段。"
msgs_f2 = [{"role": "system", "content": _SYS_PLAIN},
           {"role": "user", "content": "hi"}]
rec_f2 = run_glm(lambda m, n: (400, REJECT_DATA), msgs_f2)
chk("f7 无热点段：不重试（每个候选一次，共两次）",
    [c["model"] for c in rec_f2["calls"]] == ["m-a", "m-b"],
    [c["model"] for c in rec_f2["calls"]])
chk("f7' 无 NOHOT 行；逐候选记健康度、收口抛错",
    not any("NOHOT" in l for l in rec_f2["log"])
    and len(rec_f2["mh"].failures) >= 2
    and isinstance(rec_f2["raised"], RuntimeError),
    (rec_f2["mh"].failures, repr(rec_f2["raised"])))

# ---------------- g：两次被拒 → 落到下一个候选、带去热点段的 messages ----------------

rec_g = run_glm(lambda m, n: (400, REJECT_DATA), msgs_f)
chk("g1 两次被拒 → 第一个候选试两次、落到第二个候选",
    [c["model"] for c in rec_g["calls"]] == ["m-a", "m-a", "m-b"],
    [c["model"] for c in rec_g["calls"]])
chk("g2 第二个候选带的是去掉热点段的 messages",
    "热点速览" not in rec_g["calls"][2]["msgs"][0]["content"]
    and "群成员画像" in rec_g["calls"][2]["msgs"][0]["content"],
    rec_g["calls"][2]["msgs"][0]["content"][:80])
chk("g2' 第二个候选不再重试（去热点段只做一次）",
    sum(1 for l in rec_g["log"] if "AGENT_MODEL_NOHOT" in l) == 1,
    rec_g["log"])
chk("g3 全部失败 → 抛 RuntimeError（原有收口）",
    isinstance(rec_g["raised"], RuntimeError)
    and "模型链全部不可用" in str(rec_g["raised"]), repr(rec_g["raised"]))

# ---------------- h：回归守卫（无审核拒绝时 messages 逐字不变） ----------------

msgs_h = [{"role": "system", "content": "普通系统提示。"},
          {"role": "user", "content": "hello"}]
rec_h = run_glm(lambda m, n: (200, {"choices": [
    {"message": {"content": "ok"}, "finish_reason": "stop"}]}), msgs_h)
chk("h1 无审核拒绝：传给 glm_chat 的 messages 与传入的是同一个对象",
    rec_h["calls"] and rec_h["calls"][0]["msgs"] is msgs_h, id(msgs_h))
chk("h1' 内容逐字相同、正常返回",
    rec_h["calls"][0]["msgs"] == msgs_h
    and rec_h["ret"] == ("m-a", "ok"), (rec_h["ret"],))

# ---------------- 收尾 ----------------

if _SMOKE_OWN_DATA_DIR:
    shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)

print("\n== 结果: %s ==" % ("全部通过" if not fails else "失败 %d 项" % len(fails)))
sys.exit(1 if fails else 0)
