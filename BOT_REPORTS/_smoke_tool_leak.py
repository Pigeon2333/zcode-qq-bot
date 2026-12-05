# -*- coding: utf-8 -*-
"""冒烟：工具调用行泄漏修补——复读/连贯性重试过工具循环衔接点、parse_reply
动作行兜底、daemon 最后一道网整行剥与行中片段剥（2026-12-05 事故）。

三道网对应派单三件事：
  ① qq_bot_agent：_tool_junction（主路径衔接点抽成函数，复读/语义去重重试与
     连贯性重试的输出先过它再 parse_reply）；parse_reply 新增动作行兜底
     （[TOOL]/[MCP]/[GADMIN]/[CMD] 行整行剥，含 [[SPLIT]] 段内与全角括号变体；
     裸调用行只在工具名已登记时剥）。
  ② qq_daemon._strip_control_marks：行首 [TOOL]/[MCP]/[CMD] 整行剥（rule=ACT_LINE）、
     行中调用片段整段拿掉（rule=ACT_FRAG）、_MARK_LEAK_RE 补 TOOL。
  ③ 旁路「压成单行」两处：_proactive_look_clean / _persona_say 压行前先剥动作行。

用例组：R 复读重试（事故路径）、C 连贯性重试、P parse_reply 兜底、
D daemon 最后一道网、F 循环 final JSON say 里混工具行、Q 旁路压行两处、
Z 零变化。先对未修改代码跑（RED，大部分 FAIL），改完源码再跑（GREEN）。

第二轮（独立审查的 M1、M2 与 S1、S2、S3、S5、S6 修补）追加：
  V 默认路径（v2＋结构化）：「say 留空＋emoji / 表情包＋actions 带调用」不再被
    策略层「有没有说话」的探测当成只挂表情——parse_reply(keep_actions=True)；
    V1d（有 say）、V1e（只挂表情，照旧重问）是对照。
  J 重试输出是 JSON 壳：两条重试的输出先过 _json_shell_to_legacy 还原成旧协议
    文本再过衔接点——工具执行、发出的文字里没有 JSON 壳。
  M 首轮已进过工具循环（msg["_tool_loop_ran"]）之后，复读 / 连贯性重试里的
    工具行只剥不执行（AGENT_TOOL_RETRY_STRIP），同一个调用不重复执行；M3 对照
    ＝首轮没进过循环的事故路径照旧执行。
  W 连贯性重试块进入时摘掉首轮挂的复述确认候选（AGENT_TOOL_CONFIRM_DROP
    why=coherence）：主人没看到复述就不落待确认表。
  P9-P13 / D 组补：行首动作行规则收紧（[TOOL] / [MCP] 标签后「只有空白到行尾」
    或「紧跟 ASCII 工具名」才整行剥，[GADMIN] / [CMD] 仍整行剥）、括号变体扩到
    ［］〔〕﹝﹞、[MCP ] 闭合括号前有空格、markdown 链接与解释格式的句子不整行删；
    daemon 片段规则允许一层嵌套花括号、参数上限 2000、标签后紧跟 ( 不动、
    标签行＋裸调用行两行一起剥（rule=ACT_NEXT），新增规则的日志 head 只含标签。
  no_leak 加强：除 [TOOL] 外再查 [MCP] / [CMD] / [GADMIN] 与全角变体标签、
    已登记工具名的裸调用行、JSON 残片（{" / "query" 开头的行）、JSON 壳（"say": /
    "actions":）。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录（照
_smoke_toolloop_wire.py 的做法）；模型调用（call_glm_with_fallback）按顺序
出场的桩、搜索函数与发群函数传桩（TB.register_builtin）、_tool_loop_run /
qq_tools.tool_loop 在个别用例里换桩——零联网、零真实执行。跑完删临时目录。
用法：python BOT_REPORTS/_smoke_tool_leak.py
      被测脚本目录默认是仓库的 plugins/qq-bot/scripts；设环境变量
      QQBOT_SMOKE_SCRIPTS 可指到另一份源码（如某一版的快照目录），同一份用例
      对快照跑 RED、对工作区跑 GREEN。快照目录里没有的模块（qq_memory 等本次
      修复不涉及的）回落到仓库的 plugins/qq-bot/scripts 取。
"""
import contextlib
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile

# 被测脚本目录（必须在 import 被测模块之前定好）
_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = (os.environ.get("QQBOT_SMOKE_SCRIPTS")
               or os.path.join(_REPO, "plugins", "qq-bot", "scripts"))
if not os.path.isdir(SCRIPTS_DIR):
    print("FAIL 环境 被测脚本目录不存在：%r" % SCRIPTS_DIR)
    sys.exit(2)
# 先放仓库目录兜底、再把（可能是快照的）被测目录插到最前：快照里有的模块从快照取
sys.path.insert(0, os.path.join(_REPO, "plugins", "qq-bot", "scripts"))
sys.path.insert(0, SCRIPTS_DIR)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）
_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_toolleak_iso_")
os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_daemon as D  # noqa: E402
import qq_bot_agent as A  # noqa: E402
import qq_tools as T  # noqa: E402
import qq_tools_builtin as TB  # noqa: E402


def _cleanup_iso_dir():
    """收尾：先关掉 import 时打开的常驻文件句柄（usage 的 FileHandler 锁着
    usage_log.jsonl，不关的话 Windows 下 rmtree 删不掉隔离目录），再删目录。"""
    for _h in list(A._usage_log.handlers):
        try:
            _h.close()
        except Exception:
            pass
        A._usage_log.removeHandler(_h)
    shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)
    if os.path.isdir(_SMOKE_OWN_DATA_DIR):
        print("FAIL 收尾 隔离目录没能删净 %s" % _SMOKE_OWN_DATA_DIR)
        return False
    return True


def _under(path, base):
    p = os.path.normcase(os.path.realpath(os.path.abspath(path)))
    b = os.path.normcase(os.path.realpath(os.path.abspath(base)))
    return p == b or p.startswith(b + os.sep)


# 被测模块必须真的来自指定目录：对错了树，RED / GREEN 都不作数
print("INFO 被测脚本目录 %s" % os.path.abspath(SCRIPTS_DIR))
if not (_under(A.__file__, SCRIPTS_DIR) and _under(D.__file__, SCRIPTS_DIR)):
    print("FAIL 环境 被测模块不是来自指定的脚本目录：agent=%s daemon=%s 期望目录=%s"
          % (A.__file__, D.__file__, os.path.abspath(SCRIPTS_DIR)))
    _cleanup_iso_dir()
    sys.exit(2)

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:200] if extra else ""))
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
A.out = lambda line: ALOG.append(str(line))
A.log_usage = lambda *x, **k: None
A._log_context_dump = lambda *x, **k: None
A.PLUGIN_HOST.on_message_all = lambda msg: None
DLOG = []
D.out = lambda line: DLOG.append(str(line))

RC_PATH = os.path.join(A.DATA_DIR, "reply_config.json")
_RC_PAD = [0]


def write_reply_cfg(obj):
    """写 reply_config（追加数量递增的换行保证 mtime+size 签名必变，热加载才生效）。"""
    _RC_PAD[0] += 1
    pathlib.Path(RC_PATH).write_text(
        json.dumps(obj, ensure_ascii=False, indent=2) + ("\n" * _RC_PAD[0]),
        encoding="utf-8")


def set_cfg(**kw):
    write_reply_cfg(kw)


def alog_of(tag):
    return [l for l in ALOG if tag in l]


def reset_cap():
    with A._CAP["lock"]:
        A._CAP["by_mid"].clear()
        A._CAP["by_url"].clear()
        A._CAP["queue"].clear()
        A._CAP["pending"].clear()
        A._CAP["cool"].clear()
        A._CAP["day"], A._CAP["n"], A._CAP["main_busy"] = "", 0, False


def reset_state():
    """每条用例开跑前清掉会跨用例串扰的内存态：并发闸、待确认表（上一条用例
    落表的复述确认候选）、跨会话复读窗口、表情包频控。"""
    reset_cap()
    with A._TOOL_PENDING_LOCK:
        A._TOOL_PENDING.clear()
    with A._GLOBAL_SENT_LOCK:
        del A._GLOBAL_SENT[:]
    A._sticker_rate.clear()


OWNER_QQ = "10086"
NOT_OWNER = "99999"

# 复读守卫的「同文」牺牲品（去空白后 ≥24 字、与「查到了：测试条目」无共同关键词，
# 否则关键词复读判定会把循环 final 也当复读丢掉）
DUP_TEXT = "今天天气真不错呀，阳光特别好，适合出门走走散散心看看花"
TOOL_LINE = "[TOOL] web_search {\"query\":\"测试\"}"
LOOP_FINAL = "查到了：测试条目"
OFF_RETRY = "换个说法的新回复\n" + TOOL_LINE
HIST = [{"ts": 0.0, "is_bot": True, "sender_name": "bot",
         "sender_id": "bot", "text": DUP_TEXT}]


def base_msg(**kw):
    m = {"id": 1, "ts": 0, "chat_type": "group", "chat_id": "555001",
         "chat_name": "冒烟群", "message_id": "m1", "sender_id": NOT_OWNER,
         "sender_name": "小张", "triggered": True, "trigger_reason": "at",
         "text": "在吗", "at_me": True, "at_users": [], "image_urls": [],
         "has_reply": False, "reply_to": None, "reply_text": "",
         "face_count": 0, "has_record": False, "reply_id": "",
         "record_file": "", "record_url": "", "forward_lines": []}
    m.update(kw)
    return m


def owner_priv(**kw):
    return base_msg(chat_type="private", chat_id=OWNER_QQ, chat_name="主人",
                    sender_id=OWNER_QQ, sender_name="主人", at_me=False,
                    trigger_reason="chat", **kw)


class NullDaemon(object):
    """只提供 process 用到的方法；send 记录文字与参数并如实回报 ok/queued
    （复述确认落表按「真的发送成功」判定，见 _tool_commit_pending）。"""

    def __init__(self, history=None):
        self._history = history or []
        self.acked = []
        self.sent = []
        self.send_kwargs = []
        self.reactions = []

    def history(self, chat_type, chat_id, limit=30):
        h = self._history
        return h[-limit:] if limit else h

    def group_names(self):
        return {}

    def ack(self, ids):
        self.acked += list(ids)

    def send(self, chat_type, chat_id, texts, reply_message_id=None,
             bypass_dedupe=False):
        self.sent.append(list(texts))
        self.send_kwargs.append({"reply_message_id": reply_message_id,
                                 "bypass_dedupe": bypass_dedupe})
        return {"ok": True, "queued": len(texts)}

    def set_msg_reaction(self, mid, emoji, on=True):
        # v2 结构化输出的 emoji 字段会走到这里；记下来、如实回报成功
        self.reactions.append((str(mid), str(emoji)))
        return True, "smoke-stub"

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False, "error": "smoke: no side effects"}
        return _noop


OWNER_PATCH = dict(owner_qq=lambda: OWNER_QQ)

# ---- 桩：调模型按顺序出场；搜索/发群只记录 ----


class ModelChain(object):
    """按顺序出场的模型输出桩；取空再调会抛错（多调也能抓住）。
    calls 记每次调用的路由（查「有没有多一次模型调用」）。"""

    def __init__(self):
        self.outputs = []
        self.calls = []

    def set(self, *outs):
        self.outputs = list(outs)
        self.calls = []

    def __call__(self, messages, text_ctx="", budget_sec=200, **kwargs):
        if not self.outputs:
            raise AssertionError("模型桩输出用尽（多调了一次）")
        self.calls.append(kwargs.get("route"))
        return "mx", self.outputs.pop(0)


CHAIN = ModelChain()
SEARCH_CALLS = []


def _stub_search(q):
    SEARCH_CALLS.append(q)
    return ("测试条目（example.com）", "stub")


SENDGRP_CALLS = []


def _stub_send_group(target, text):
    SENDGRP_CALLS.append((target, text))
    return {"ok": True, "detail": "smoke-stub"}


TB.register_builtin(_stub_search, send_group_fn=_stub_send_group)


def run_case(msg, outputs, extra_agent=None, loop_stub=None, history=None,
             v2=False, json_mode=False):
    """跑真实 process()，模型桩按顺序出场，返回 dm。
    缺省走 v1 非结构化路径；v2=True / json_mode=True 强制打开回复策略 v2 /
    结构化输出（＝线上的默认路径），其余开关照旧强制关。
    history 缺省是带一条机器人同文发言的 HIST（让主回复被字面去重丢掉）；
    传 [] 就是真的空历史。"""
    dm = NullDaemon(history=HIST if history is None else history)
    A.PLUGIN_HOST.daemon = dm
    CHAIN.set(*outputs)
    SEARCH_CALLS[:] = []
    SENDGRP_CALLS[:] = []
    _force = dict(PROMPT_V2_FORCE=True, REPLY_V2_FORCE=v2,
                  REPLY_JSON_FORCE=json_mode,
                  REACT_ONLY_FORCE=False,
                  VCAP_FORCE=False, vision_enabled=lambda: False,
                  chat_anti_interrupt_enabled=lambda: True,
                  lean_ctx_on=lambda: True,
                  _cap_chat_allowed=lambda ct, cid: False,
                  call_glm_with_fallback=CHAIN,
                  call_vision=lambda ms, urls, daemon=None: (_ for _ in ()).throw(
                      AssertionError("同步识图不应被调")),
                  evolve_tick=lambda *a, **k: None,
                  **OWNER_PATCH)
    if extra_agent:
        _force.update(extra_agent)
    _tp = dict(tool_loop=loop_stub) if loop_stub is not None else {}
    with patched(A, **_force), patched(T, **_tp):
        reset_state()
        ALOG.clear()
        try:
            A.process(dm, msg)
        except Exception as exc:   # 不许抛：异常本身就是要抓的失败
            dm.sent = [["EXC:%r" % exc]]
    return dm


# ---- no_leak：发出的文字里不许出现的东西 ----
# 协议标签：[TOOL] / [MCP] / [CMD] / [GADMIN]，半角、全角（［］〔〕﹝﹞【】）、大小写、
# TOOL 后带间隔号或冒号的变体都算
_TAG_LEAK_RE = re.compile(
    r"[\[【［〔﹝]\s*(?:TOOL\s*[·:：]?|MCP|CMD|GADMIN)\s*[\]】］〕﹞]", re.I)
# 裸调用行：一行以已登记的工具名开头、后面跟着 {
_BARE_LEAK_RE = re.compile(
    r"^[ \t]*(?:web_search|send_group|react)[ \t]*\{", re.M)
# JSON 残片：一行以 {" 或 "query" 开头
_JSON_LEAK_RE = re.compile(r"^[ \t]*(?:\{\s*\"|\"\s*query\s*\")", re.M)
# 结构化输出的 JSON 壳
_SHELL_LEAK_RE = re.compile(r"\"\s*(?:say|actions)\s*\"\s*:")


def no_leak(sent):
    """发出的所有文字里：没有协议标签（[TOOL] / [MCP] / [CMD] / [GADMIN] 及全角
    变体）、没有以已登记工具名开头的裸调用行、没有 JSON 残片、没有 JSON 壳。
    返回 (是否干净, 命中项＋文字开头)。"""
    joined = "\n".join(t for ts in sent for t in ts)
    hits = []
    if "[TOOL]" in joined or "[TOOL·]" in joined or _TAG_LEAK_RE.search(joined):
        hits.append("协议标签")
    if (any(l.lstrip().startswith("web_search") for l in joined.split("\n"))
            or _BARE_LEAK_RE.search(joined)):
        hits.append("裸调用行")
    if _JSON_LEAK_RE.search(joined):
        hits.append("JSON残片")
    if _SHELL_LEAK_RE.search(joined):
        hits.append("JSON壳")
    return (not hits), (("命中=" + "/".join(hits) + " | ") if hits else "") + joined[:120]


def no_shell(sent):
    """发出的文字里没有 JSON 壳：没有 { 、"say" 、"actions" 。"""
    joined = "\n".join(t for ts in sent for t in ts)
    hit = [x for x in ("{", '"say"', '"actions"') if x in joined]
    return (not hit), (("命中=" + "/".join(hit) + " | ") if hit else "") + joined[:120]


def shell(say, emoji=None, sticker=None, actions=(), want=3, wait=False):
    """v2 结构化输出的 JSON 壳（线上默认路径的模型输出形态）。"""
    return json.dumps({
        "want": want, "say": list(say), "emoji": emoji, "memory": [],
        "wait": bool(wait), "voice": False, "sticker": sticker,
        "quiet_minutes": None, "actions": list(actions)},
        ensure_ascii=False, separators=(",", ":"))


def has_log(tag, *needles):
    """日志里有一行含 tag（且同时含 needles 里的每个子串）。"""
    return any(tag in l and all(n in l for n in needles) for l in ALOG)


def loop_ran_ok():
    """有 AGENT_TOOL_LOOP 日志且记着 web_search:成功。"""
    return has_log("AGENT_TOOL_LOOP", "web_search:成功")


def loop_detail():
    return alog_of("AGENT_TOOL_LOOP") or ["没有 AGENT_TOOL_LOOP 日志"]


def n_search():
    """桩搜索调用记录（空也打成 []，FAIL 行里看得出是 0 次）。"""
    return repr(SEARCH_CALLS)


def pending_snapshot():
    with A._TOOL_PENDING_LOCK:
        return dict((k, dict(v)) for k, v in A._TOOL_PENDING.items())


def owner_at(**kw):
    """群里被 @ 的主人（直接对话：策略层「直接对话必须回应」的探测生效）。"""
    return base_msg(sender_id=OWNER_QQ, sender_name="主人", trigger_reason="at",
                    at_me=True, **kw)


def bot_hist(text):
    return [{"ts": 0.0, "is_bot": True, "sender_name": "bot",
             "sender_id": "bot", "text": text}]


def log_order(*tags):
    idx = []
    for tag in tags:
        hits = [i for i, l in enumerate(ALOG) if tag in l]
        if not hits:
            return False, ("缺日志 " + tag)
        idx.append(hits[0])
    return (idx == sorted(idx)), str(idx)


# ============ P 组·parse_reply 兜底（直接调 A.parse_reply） ============

r = A.parse_reply("好呀\n[TOOL] web_search {\"query\":\"x\"}\n再见")
chk("P1 正文夹工具行：中间整行剥、前后保留", r[0] == ["好呀\n再见"], r[0])

r = A.parse_reply("好呀[[SPLIT]][TOOL] web_search {\"query\":\"x\"}[[SPLIT]]再见")
chk("P2 SPLIT 段内工具行：剥后只留两段", r[0] == ["好呀", "再见"], r[0])

r = A.parse_reply("好呀\nweb_search {\"query\":\"x\"}")
chk("P3a 裸调用行（工具名已登记）：整行剥", r[0] == ["好呀"], r[0])
r = A.parse_reply("配置示例\nfoo_bar {\"a\":1}")
chk("P3b 裸调用行（工具名没登记）：两行都保留",
    r[0] == ["配置示例\nfoo_bar {\"a\":1}"], r[0])

r = A.parse_reply("好的\n[MCP] demo.tool {\"a\":1}\n再见")
chk("P4a [MCP] 行整行剥、前后正文保留", r[0] == ["好的\n再见"], r[0])
r = A.parse_reply("好的\n[GADMIN] 禁言|群=1|人=x|分钟=5\n再见")
chk("P4b [GADMIN] 行整行剥、前后正文保留", r[0] == ["好的\n再见"], r[0])
r = A.parse_reply("好的\n[CMD] open 记事本\n再见")
chk("P4c [CMD] 行整行剥、前后正文保留", r[0] == ["好的\n再见"], r[0])

r = A.parse_reply("好呀\n【TOOL】 web_search {\"query\":\"x\"}\n再见")
chk("P5a 全角括号变体整行剥", r[0] == ["好呀\n再见"], r[0])
r = A.parse_reply("好呀\n[tool] web_search {\"query\":\"x\"}\n再见")
chk("P5b 小写变体整行剥", r[0] == ["好呀\n再见"], r[0])

r = A.parse_reply("[TOOL] web_search {\"query\":\"x\"}")
chk("P6 整条都是动作行：texts 是空列表不是 None",
    r[0] == [] and r[0] is not None, r[0])

r = A.parse_reply("[笑哭] 哈哈[捂脸]")
chk("P7a 正常表情文字不动", r[0] == ["[笑哭] 哈哈[捂脸]"], r[0])
r = A.parse_reply("【周五】一起吃饭")
chk("P7b 中文括号普通词不动", r[0] == ["【周五】一起吃饭"], r[0])
r = A.parse_reply("[MCP相关的资料](http://example.com)")
chk("P7c 括号内不是纯标签（后跟文字）不动", r[0] == ["[MCP相关的资料](http://example.com)"], r[0])
r = A.parse_reply("这个[MCP]是引用")
chk("P7d 行中间标签不在本兜底范围（归 daemon）", r[0] == ["这个[MCP]是引用"], r[0])

r = A.parse_reply("[回应:63] 好的")
chk("P8a [回应:id] 既有行为不变", r[0] == ["好的"], r[0])
r = A.parse_reply("a[[SPLIT]]b")
chk("P8b SPLIT 既有行为不变", r[0] == ["a", "b"], r[0])
r = A.parse_reply("[画:一只猫] 来了")
chk("P8c [画:] 既有行为不变", r[0] == ["来了"] and r[3] == "一只猫", r[:1] + (r[3],))

# ---- 第二轮：行首动作行规则收紧（独立审查 S3 误伤面 / S6 两端不一致）----
# [TOOL] / [MCP] 标签后「只有空白到行尾」或「紧跟 ASCII 工具名」才整行剥；
# 括号变体扩到 ［］（U+FF3B/U+FF3D）、〔〕（U+3014/U+3015）、﹝﹞（U+FE5D/U+FE5E）

r = A.parse_reply("好的\n[MCP ] demo.tool {\"a\":1}\n再见")
chk("P9 闭合括号前有空格的 [MCP ] 调用行：整行剥、前后正文保留",
    r[0] == ["好的\n再见"], r[0])

r = A.parse_reply("前文\n［TOOL］ web_search {\"q\":\"x\"}\n后文")
chk("P10a 全角方括号 ［TOOL］ 调用行：整行剥、前后正文保留",
    r[0] == ["前文\n后文"], r[0])
r = A.parse_reply("前文\n〔MCP〕 x.y {\"a\":1}\n后文")
chk("P10b 〔MCP〕 调用行：整行剥、前后正文保留", r[0] == ["前文\n后文"], r[0])
r = A.parse_reply("前文\n﹝CMD﹞ open 记事本\n后文")
chk("P10c ﹝CMD﹞ 动作行：整行剥、前后正文保留", r[0] == ["前文\n后文"], r[0])

_EXPLAIN = "[TOOL] 是工具标记，后面跟参数"
r = A.parse_reply(_EXPLAIN)
chk("P11 解释格式的句子（标签后不是工具名）：parse_reply 原行保留、不整行剥",
    r[0] == [_EXPLAIN], repr(r[0]))

_LINK = "[TOOL](http://example.com)"
r = A.parse_reply(_LINK)
chk("P12 markdown 链接 [TOOL](…)：parse_reply 不动（逐字相同）", r[0] == [_LINK], repr(r[0]))

TOOL_X = '[TOOL] web_search {"query":"x"}'
try:
    r = A.parse_reply(TOOL_X, keep_actions=True)
    _ka, _ka_detail = (r[0] == [TOOL_X]), r[0]
except TypeError as _te:      # 没有这个关键字参数＝修复没做，记成一条失败，不让脚本崩
    _ka, _ka_detail = False, ("不接受 keep_actions 参数：%r" % _te)
chk("P13a parse_reply(keep_actions=True)：不剥动作行（与修复前逐字相同）",
    _ka, _ka_detail)
r = A.parse_reply(TOOL_X)
chk("P13b 不传 keep_actions：整条都是动作行 → 剥成 []", r[0] == [], r[0])

# ============ D 组·daemon 最后一道网（直接调 D.Daemon._strip_control_marks） ============

DLOG.clear()
out1 = D.Daemon._strip_control_marks("[TOOL] demo {\"k\":\"v\"}")
_d1 = [l for l in DLOG if "SEND_MARK_STRIP rule=ACT_LINE" in l]
chk("D1a 行首 [TOOL] 调用行整行剥：返回 None", out1 is None, repr(out1))
chk("D1b 日志 rule=ACT_LINE 且 head 只放标签",
    len(_d1) == 1 and _d1[0].rstrip().endswith("head=[TOOL]"), _d1)

out2 = D.Daemon._strip_control_marks("问一下\n[MCP] x.y {\"a\":1}\n好")
chk("D2 行首 [MCP] 行整行剥、前后保留", out2 == "问一下\n好", repr(out2))

out3 = D.Daemon._strip_control_marks("[CMD] open 记事本")
chk("D3 行首 [CMD] 行整行剥：返回 None", out3 is None, repr(out3))

out4 = D.Daemon._strip_control_marks("好了[MCP]行")
chk("D4 行中间标签照旧只剥标签", out4 == "好了行", repr(out4))

out5 = D.Daemon._strip_control_marks("[连线] 在")
chk("D5a [连线] 既有行为不变", out5 == "在", repr(out5))
out5b = D.Daemon._strip_control_marks("好了[SPLIT]先这样")
chk("D5b 行中 [SPLIT] 既有行为不变", out5b == "好了先这样", repr(out5b))
out5c = D.Daemon._strip_control_marks("[重要]明天停课")
chk("D5c 行首其它方括号标签照旧只剥标签", out5c == "明天停课", repr(out5c))

DLOG.clear()
out6 = D.Daemon._strip_control_marks("我先想想 [TOOL] demo {\"k\":\"v\"} 再说")
out6b = D.Daemon._strip_control_marks("查 [MCP] x.y {\"a\":1} 了")
_d6 = [l for l in DLOG if "SEND_MARK_STRIP rule=ACT_FRAG" in l]
chk("D6a 行中调用片段整段拿掉、句子保留", out6 == "我先想想 再说", repr(out6))
chk("D6b 行中 [MCP] 片段整段拿掉（含参数）", out6b == "查 了", repr(out6b))
chk("D6c 日志 rule=ACT_FRAG 且 head 只放标签",
    len(_d6) >= 2 and all(l.rstrip().split("head=")[-1] in ("[TOOL]", "[MCP]")
                          for l in _d6), _d6)

out7 = D.Daemon._strip_control_marks("[TOOL·] demo {\"k\":\"v\"}")
chk("D7 行首间隔号变体整行剥：返回 None", out7 is None, repr(out7))

out8 = D.Daemon._strip_control_marks("这个[TOOL]是引用")
chk("D8 行中不成片段的标签只剥标签", out8 == "这个是引用", repr(out8))

# ---- 第二轮：行首规则收紧、括号变体、片段规则边界、ACT_NEXT、日志隐私 ----
# 新增规则（ACT_*）的日志行都收进 D_NEW_ACT_LOGS，本段末尾一并查隐私


def d_net(text):
    """过一遍 daemon 最后一道网，返回 (结果, 这次的 SEND_MARK_STRIP 日志行)。"""
    DLOG.clear()
    _o = D.Daemon._strip_control_marks(text)
    return _o, [l for l in DLOG if "SEND_MARK_STRIP" in l]


def act_heads(logs):
    """日志行里 head= 后面的内容（只看 ACT_* 规则的行）。"""
    return [l.split("head=", 1)[1].strip() for l in logs
            if "rule=ACT_" in l and "head=" in l]


D_NEW_ACT_LOGS = []


def d_new(text):
    """同 d_net，并把这次 ACT_* 的日志行收进 D_NEW_ACT_LOGS。"""
    _o, _ls = d_net(text)
    D_NEW_ACT_LOGS.extend(l for l in _ls if "rule=ACT_" in l)
    return _o, _ls


out9, _l9 = d_new("[MCP ] demo.tool {\"a\":1}")
chk("D9 闭合括号前有空格的 [MCP ] 调用行：daemon 整行剥（与 agent 一致）、head=[MCP]",
    out9 is None and act_heads(_l9) == ["[MCP]"], (repr(out9), _l9))

out10a, _l10a = d_new("问一下\n［TOOL］ web_search {\"q\":\"x\"}\n好")
chk("D10a 全角方括号 ［TOOL］ 调用行：daemon 整行剥、前后保留",
    out10a == "问一下\n好", repr(out10a))
out10b, _l10b = d_new("〔MCP〕 x.y {\"a\":1}")
chk("D10b 〔MCP〕 调用行：daemon 整行剥 → None", out10b is None, repr(out10b))
out10c, _l10c = d_new("﹝CMD﹞ open 记事本")
chk("D10c ﹝CMD﹞ 动作行：daemon 整行剥 → None", out10c is None, repr(out10c))

out11, _l11 = d_new("[TOOL] 是工具标记，后面跟参数")
chk("D11 解释格式的句子（标签后不是工具名）：daemon 只剥标签、句子保留",
    out11 == "是工具标记，后面跟参数", repr(out11))

out12, _l12 = d_new("[TOOL](http://example.com)")
chk("D12 markdown 链接 [TOOL](…)：daemon 不动（逐字相同）",
    out12 == "[TOOL](http://example.com)", repr(out12))

out13, _l13 = d_new('我先想想 [TOOL] web_search {"query":{"deep":1}} 再说')
chk("D13 行中片段的参数带一层嵌套花括号：片段整段拿掉、句子保留",
    out13 == "我先想想 再说", repr(out13))

out14, _l14 = d_new('我再看看 [TOOL] web_search {"query":"%s"} 就好' % ("长" * 700))
chk("D14 行中片段的参数 700 字：片段整段拿掉、句子其余保留",
    out14 == "我再看看 就好", repr(out14))

out15, _l15 = d_new("[TOOL]\nweb_search {\"query\":\"x\"}")
_next_logs = [l for l in _l15 if "rule=ACT_NEXT" in l]
chk("D15a 标签行后紧跟一行裸调用行：两行一起剥 → None", out15 is None, repr(out15))
chk("D15b 日志 rule=ACT_NEXT 且 head 只含标签",
    bool(_next_logs) and act_heads(_next_logs) == ["[TOOL]"], _l15)

# 第二轮复核 S-c：名字写在下一行、行尾还带一句附注的形态也要两行一起剥
out17, _l17 = d_new("好的\n[TOOL]\nweb_search {\"query\":\"x\"} 这是搜索工具\n再见")
_next_logs17 = [l for l in _l17 if "rule=ACT_NEXT" in l]
chk("D15c 标签行后紧跟裸调用行（行尾带附注）：两行一起剥、前后保留",
    out17 == "好的\n再见", repr(out17))
chk("D15d 日志 rule=ACT_NEXT 且 head 只含标签",
    bool(_next_logs17) and act_heads(_next_logs17) == ["[TOOL]"], _l17)

# 日志隐私：上面这些输入下，新增规则（ACT_*）的 head 只放方括号标签
# （[TOOL] / [MCP] / [CMD]；取不到标签时为空），一个参数字符都不进日志
_ALLOWED_HEADS = ("[TOOL]", "[MCP]", "[CMD]", "")
_PARAM_BITS = ("web_search", "send_group", "query", "deep", "demo.tool", "x.y",
               "记事本", "open", "example.com", "是工具标记", "长长长", '{"a":1}')
_bad_heads = [h for h in act_heads(D_NEW_ACT_LOGS) if h not in _ALLOWED_HEADS]
_leaked = [b for l in D_NEW_ACT_LOGS for b in _PARAM_BITS if b in l]
chk("D16 日志隐私：新增规则（ACT_*）的 head 只出现方括号标签、不出现参数",
    bool(D_NEW_ACT_LOGS) and not _bad_heads and not _leaked,
    "heads=%s 坏head=%s 漏参=%s" % (sorted(set(act_heads(D_NEW_ACT_LOGS))),
                                  _bad_heads, _leaked))

# ============ Q 组·旁路「压成单行」两处 ============

chk("Q1a 接话看图清洗：多行正文夹工具行压行前剥掉",
    A._proactive_look_clean("我看看这张图\n[TOOL] demo {\"k\":\"v\"}") == "我看看这张图",
    A._proactive_look_clean("我看看这张图\n[TOOL] demo {\"k\":\"v\"}"))
chk("Q1b 接话看图清洗：整条只有工具行 → 空串",
    A._proactive_look_clean("[TOOL] demo {\"k\":\"v\"}") == "",
    repr(A._proactive_look_clean("[TOOL] demo {\"k\":\"v\"}")))

_SAY_OUT = [None]


def _say_chain(messages, text_ctx="", budget_sec=200, **kwargs):
    return "mx", _SAY_OUT[0]


def persona_say_with(model_out):
    _SAY_OUT[0] = model_out
    with patched(A, call_glm_with_fallback=_say_chain):
        return A._persona_say("测试任务", "兜底文案")


chk("Q2a 即兴一句话：模型只回工具行 → 回落兜底",
    persona_say_with("[TOOL] demo {\"k\":\"v\"}") == "兜底文案",
    persona_say_with("[TOOL] demo {\"k\":\"v\"}"))
chk("Q2b 即兴一句话：正文夹工具行 → 只留正文",
    persona_say_with("好的呀\n[TOOL] demo {\"k\":\"v\"}") == "好的呀",
    persona_say_with("好的呀\n[TOOL] demo {\"k\":\"v\"}"))

# ============ F 组·循环最终回复是 JSON、say 里混进工具行（主路径） ============

set_cfg(tool_loop_enabled=True)
_F1_JSON = json.dumps({
    "want": 2, "say": ["好的", TOOL_LINE], "emoji": None, "memory": [],
    "wait": False, "voice": False, "sticker": None, "quiet_minutes": None,
    "actions": []}, ensure_ascii=False)


def _loop_stub_json(*a, **k):
    return {"final": _F1_JSON, "actions": [], "rounds": 0,
            "stop": "final", "pending": []}


dm = run_case(owner_priv(id=401, message_id="f1",
                         text="帮我查一下明天天气"),
              ["好的\n" + TOOL_LINE], loop_stub=_loop_stub_json)
chk("F1 循环 final 的 say 里混工具行：只发正文", dm.sent == [["好的"]],
    dm.sent)
chk("F1b 无泄漏兜底", no_leak(dm.sent)[0], no_leak(dm.sent)[1])

# ============ Z 组·零变化 ============

set_cfg(tool_loop_enabled=True)
dm = run_case(owner_priv(id=501, message_id="z1", text="在吗在吗"),
              ["收到啦，我这就去看看"])
chk("Z1 普通主人消息：发出文字与钉住的期望一致",
    dm.sent == [["收到啦，我这就去看看"]], dm.sent)

dm = run_case(owner_priv(id=502, message_id="z2", text="再说一遍"),
              [DUP_TEXT, "晚上想一起去吃点热乎的烧烤吗"])
chk("Z2a 去重重试不带工具行：重试新话照旧发出",
    dm.sent == [["晚上想一起去吃点热乎的烧烤吗"]], dm.sent)
chk("Z2b 日志仍是 DUP_DROP → DUP_RETRY_OK",
    bool(alog_of("AGENT_DUP_DROP")) and bool(alog_of("AGENT_DUP_RETRY_OK")),
    [l[:40] for l in ALOG if "DUP" in l])

# ============ R 组·复读重试（事故路径） ============

# R1：主回复与历史同文被字面去重丢掉 → 重试输出只有一行工具调用 →
# 修复后：过衔接点真执行、循环 final 替换、不漏任何协议行
set_cfg(tool_loop_enabled=True)
dm = run_case(owner_priv(id=101, message_id="r1", text="帮我查一下测试的东西"),
              [DUP_TEXT, TOOL_LINE, LOOP_FINAL])
chk("R1a 桩搜索恰好被调 1 次", len(SEARCH_CALLS) == 1, SEARCH_CALLS)
chk("R1b 搜索参数就是工具行里的关键词", SEARCH_CALLS == ["测试"], SEARCH_CALLS)
chk("R1c 发出的文字是循环 final", dm.sent == [[LOOP_FINAL]], dm.sent)
chk("R1d 发出文字无 [TOOL]、无 web_search 裸调用行", no_leak(dm.sent)[0],
    no_leak(dm.sent)[1])
ok_e, det_e = log_order("AGENT_DUP_DROP", "AGENT_TOOL_LOOP",
                        "AGENT_DUP_RETRY_OK", "AGENT_DONE")
chk("R1e 日志依次 DUP_DROP → TOOL_LOOP(web_search:成功) → DUP_RETRY_OK → DONE",
    ok_e and any("web_search:成功" in l for l in alog_of("AGENT_TOOL_LOOP")),
    det_e + " | " + "; ".join(alog_of("AGENT_TOOL_LOOP"))[:120])

# R2：开关关（tool_loop_enabled=false）→ 只剥不执行
set_cfg(tool_loop_enabled=False)
dm = run_case(owner_priv(id=102, message_id="r2", text="帮我查一下测试的东西"),
              [DUP_TEXT, OFF_RETRY])
chk("R2a 开关关：发出文字是剥掉工具行的重试回复", dm.sent == [["换个说法的新回复"]],
    dm.sent)
chk("R2b 开关关：桩搜索 0 次", len(SEARCH_CALLS) == 0, SEARCH_CALLS)

# R3：非主人（开关开）→ 只剥不执行
set_cfg(tool_loop_enabled=True)
dm = run_case(base_msg(id=103, message_id="r3", text="帮我查一下测试的东西"),
              [DUP_TEXT, OFF_RETRY])
chk("R3a 非主人：发出文字是剥掉工具行的重试回复", dm.sent == [["换个说法的新回复"]],
    dm.sent)
chk("R3b 非主人：桩搜索 0 次", len(SEARCH_CALLS) == 0, SEARCH_CALLS)


# R4：重试只有工具行、循环出错 → 整条不发（AGENT_DUP_SKIP）、无泄漏
def _loop_boom(*a, **k):
    raise RuntimeError("smoke: loop boom")


set_cfg(tool_loop_enabled=True)
dm = run_case(owner_priv(id=104, message_id="r4", text="帮我查一下测试的东西"),
              [DUP_TEXT, TOOL_LINE], extra_agent=dict(_tool_loop_run=_loop_boom))
chk("R4a 循环出错：不发任何文字", dm.sent == [], dm.sent)
chk("R4b 记 AGENT_DUP_SKIP", bool(alog_of("AGENT_DUP_SKIP")),
    [l[:60] for l in ALOG if "SKIP" in l])
chk("R4c 无 [TOOL]、无裸调用外漏", no_leak(dm.sent)[0], no_leak(dm.sent)[1])

# C1：连贯性重试（主回复命中 _COH_META_RE 的机械话）
set_cfg(tool_loop_enabled=True)
dm = run_case(owner_priv(id=201, message_id="c1", text="帮我转一下这段录音"),
              ["作为一个AI语言模型，我无法处理音频文件", TOOL_LINE, LOOP_FINAL])
chk("C1a 桩搜索恰好被调 1 次", len(SEARCH_CALLS) == 1, SEARCH_CALLS)
chk("C1b 发出的文字是循环 final", dm.sent == [[LOOP_FINAL]], dm.sent)
chk("C1c 无 [TOOL]、无裸调用外漏", no_leak(dm.sent)[0], no_leak(dm.sent)[1])
chk("C1d 日志有 COHERENCE_DROP/TOOL_LOOP/DONE 且无 COHERENCE_SKIP",
    bool(alog_of("AGENT_COHERENCE_DROP")) and bool(alog_of("AGENT_TOOL_LOOP"))
    and bool(alog_of("AGENT_DONE")) and not alog_of("AGENT_COHERENCE_SKIP"),
    [l[:48] for l in ALOG if "COHERENCE" in l or "TOOL_LOOP" in l])

# R5：重试停在复述确认（tool_confirm_write=true；发群函数是桩，未确认不执行）
# 放最后跑：落表的待确认会被之后的主人消息拦截清掉，避免串扰别的用例
set_cfg(tool_loop_enabled=True, tool_confirm_write=True)
dm = run_case(owner_priv(id=105, message_id="r5", text="帮我发个消息到群里"),
              [DUP_TEXT, "[TOOL] send_group {\"target\":\"1\",\"text\":\"你好\"}"])
_sent_txt = dm.sent[0][0] if dm.sent else ""
chk("R5a 发出的文字以「我要做：」开头", _sent_txt.startswith("我要做："), _sent_txt[:80])
chk("R5b 发送带 bypass_dedupe=True",
    bool(dm.send_kwargs) and dm.send_kwargs[-1].get("bypass_dedupe") is True,
    dm.send_kwargs)
chk("R5c 处理后待确认表里该会话有记录",
    bool(A._TOOL_PENDING.get("private:%s" % OWNER_QQ)),
    dict((k, bool(v)) for k, v in A._TOOL_PENDING.items()))
chk("R5d 日志有 AGENT_TOOL_CONFIRM_WAIT", bool(alog_of("AGENT_TOOL_CONFIRM_WAIT")),
    alog_of("AGENT_TOOL_CONFIRM_WAIT"))
chk("R5e 桩的发群函数 0 次（还没确认）", len(SENDGRP_CALLS) == 0, SENDGRP_CALLS)

# R6：重试输出同时带正文和工具行 → 工具真执行、发出的是循环 final
set_cfg(tool_loop_enabled=True)
dm = run_case(owner_priv(id=106, message_id="r6", text="帮我查一下测试的东西"),
              [DUP_TEXT, "我先查查看\n" + TOOL_LINE, LOOP_FINAL])
chk("R6a 重试输出同时带正文和工具行：工具真执行（桩搜索 1 次、参数对）",
    SEARCH_CALLS == ["测试"], SEARCH_CALLS)
chk("R6b 发出的是循环 final", dm.sent == [[LOOP_FINAL]], dm.sent)

# C2：连贯性重试撞循环出错 → 不发任何文字、无泄漏
set_cfg(tool_loop_enabled=True)
dm = run_case(owner_priv(id=202, message_id="c2", text="帮我转一下这段录音"),
              ["作为一个AI语言模型，我无法处理音频文件", TOOL_LINE],
              extra_agent=dict(_tool_loop_run=_loop_boom))
chk("C2 连贯性重试撞循环出错：不发任何文字、无泄漏",
    dm.sent == [] and no_leak(dm.sent)[0], dm.sent)

# R7：重试停在复述确认、而复述文案恰好撞复读守卫（历史里有一字不差的机器人
# 发言）→ 复述原样发出并落表，不被守卫丢掉、不触发「换个说法」
set_cfg(tool_loop_enabled=True, tool_confirm_write=True)
_dm7a = run_case(owner_priv(id=107, message_id="r7a", text="帮我发个消息到群里"),
                 [DUP_TEXT, "[TOOL] send_group {\"target\":\"1\",\"text\":\"你好\"}"])
CONF7 = _dm7a.sent[0][0] if _dm7a.sent and _dm7a.sent[0] else ""
dm = run_case(owner_priv(id=108, message_id="r7", text="帮我发个消息到群里"),
              [DUP_TEXT, "[TOOL] send_group {\"target\":\"1\",\"text\":\"你好\"}"],
              history=HIST + [{"ts": 0.0, "is_bot": True, "sender_name": "bot",
                               "sender_id": "bot", "text": CONF7}])
chk("R7a 复述撞复读守卫：复述原样发出（没被丢、没被换说法）",
    bool(CONF7) and dm.sent == [[CONF7]], (CONF7[:30], dm.sent))
chk("R7b 复述没有被丢掉（没有 DUP_SKIP；DUP_RETRY_OK 记的就是「重试拿到复述」这一步）",
    not alog_of("AGENT_DUP_SKIP") and bool(alog_of("AGENT_DUP_RETRY_OK")),
    [l[:48] for l in ALOG if "DUP" in l])
chk("R7c 且照常落表", bool(A._TOOL_PENDING.get("private:%s" % OWNER_QQ)),
    dict((k, bool(v)) for k, v in A._TOOL_PENDING.items()))
chk("R7d 发送带 bypass_dedupe=True",
    bool(dm.send_kwargs) and dm.send_kwargs[-1].get("bypass_dedupe") is True,
    dm.send_kwargs)

# ============ V 组·默认路径（v2＋结构化）：空 say＋表情＋动作 ≠ 只挂表情 ============
# 独立审查 M1（第一版引入的回归）：parse_reply 的动作行兜底把「只有动作行」的回复
# 剥成 []，_generate_reply_v2 里四处「有没有说话」的探测据此把「say 留空＋挂了
# emoji / 表情包＋actions 带工具调用」判成只挂表情——工具不执行、首轮回复被整条
# 替换、多一次模型调用。修复后这四处探测改用 parse_reply(keep_actions=True)。
# 模型桩照线上会出现的顺序：主调用出 JSON 壳 → 循环续调回 final（共 2 次调用；
# 修复前多出来的那次重问会让第 2 个输出被它拿走）。注意：回归流程里重问拿到的那句
# 就是循环 final 这句，发出文字碰巧相同——V1 组在修复前的失败证据是 V1.1 / V1.3 /
# V1.4（工具没执行、记了重问），不是「发出文字」这一条。

set_cfg(tool_loop_enabled=True)
V_NOTE = "好的呀，我看看"     # 只挂表情重问时模型的下一句（对照 V1e 用）


def _no_probe_retry():
    """日志里没有策略层的两次重问（直接对话必回 / 只挂表情），也没有 JSON 重试。"""
    return (not alog_of("AGENT_MUST_REPLY_RETRY")
            and not alog_of("AGENT_REACT_ONLY_RETRY")
            and not alog_of("AGENT_JSON_RETRY"))


def _retry_logs():
    return [l[:72] for l in ALOG if "RETRY" in l]


dm = run_case(owner_priv(id=601, message_id="v1", text="帮我查一下测试的东西"),
              [shell([], emoji=63, actions=[TOOL_LINE]), LOOP_FINAL],
              v2=True, json_mode=True)
chk("V1.1 空say＋emoji＋actions带调用（主人私聊）：桩搜索恰好 1 次、参数是「测试」",
    SEARCH_CALLS == ["测试"], n_search())
chk("V1.2 发出的文字是循环 final", dm.sent == [[LOOP_FINAL]], dm.sent)
chk("V1.3 没有重问（无 AGENT_MUST_REPLY_RETRY / AGENT_REACT_ONLY_RETRY / AGENT_JSON_RETRY）",
    _no_probe_retry(), _retry_logs())
chk("V1.4 有 AGENT_TOOL_LOOP 且 web_search:成功", loop_ran_ok(), loop_detail())
chk("V1.5 模型恰好调用 2 次（主调用＋循环续调，没有多一次重问）",
    len(CHAIN.calls) == 2, CHAIN.calls)

dm = run_case(owner_at(id=602, message_id="v1b", text="帮我查一下测试的东西"),
              [shell([], emoji=63, actions=[TOOL_LINE]), LOOP_FINAL],
              v2=True, json_mode=True)
chk("V1b.1 群里被@的主人（直接对话）同上：桩搜索恰好 1 次、参数是「测试」",
    SEARCH_CALLS == ["测试"], n_search())
chk("V1b.2 发出的文字是循环 final", dm.sent == [[LOOP_FINAL]], dm.sent)
chk("V1b.3 没有 AGENT_MUST_REPLY_RETRY / AGENT_REACT_ONLY_RETRY",
    _no_probe_retry(), _retry_logs())
chk("V1b.4 有 AGENT_TOOL_LOOP 且 web_search:成功", loop_ran_ok(), loop_detail())

dm = run_case(owner_priv(id=603, message_id="v1c", text="帮我查一下测试的东西"),
              [shell([], sticker=12, actions=[TOOL_LINE]), LOOP_FINAL],
              v2=True, json_mode=True)
chk("V1c.1 空say＋表情包（sticker 字段）＋actions带调用：桩搜索恰好 1 次、参数是「测试」",
    SEARCH_CALLS == ["测试"], n_search())
chk("V1c.2 发出的文字是循环 final", dm.sent == [[LOOP_FINAL]], dm.sent)
chk("V1c.3 没有 AGENT_MUST_REPLY_RETRY / AGENT_REACT_ONLY_RETRY",
    _no_probe_retry(), _retry_logs())
chk("V1c.4 有 AGENT_TOOL_LOOP 且 web_search:成功", loop_ran_ok(), loop_detail())

# 对照：say 有文字 → 两版一致，工具执行
dm = run_case(owner_priv(id=604, message_id="v1d", text="帮我查一下测试的东西"),
              [shell(["我查一下"], emoji=63, actions=[TOOL_LINE]), LOOP_FINAL],
              v2=True, json_mode=True)
chk("V1d.1 对照·say 有文字＋actions 带调用：工具执行（桩搜索恰好 1 次、参数是「测试」）",
    SEARCH_CALLS == ["测试"], n_search())
chk("V1d.2 对照·发出的是循环 final", dm.sent == [[LOOP_FINAL]], dm.sent)

# 对照：只有表情、没有动作 → 既有行为不变，照旧重问一句
dm = run_case(owner_priv(id=605, message_id="v1e", text="帮我查一下测试的东西"),
              [shell([], emoji=63), V_NOTE], v2=True, json_mode=True)
chk("V1e.1 对照·只有表情没有动作：照旧触发只挂表情的重问（AGENT_REACT_ONLY_RETRY）",
    bool(alog_of("AGENT_REACT_ONLY_RETRY")), _retry_logs())
chk("V1e.2 对照·发出的是重问后的话、桩搜索 0 次",
    dm.sent == [[V_NOTE]] and SEARCH_CALLS == [], (dm.sent, SEARCH_CALLS))

# ============ J 组·重试输出是 JSON 壳 ============
# 独立审查 S1：v2＋结构化是默认输出形态；复读 / 连贯性重试拿到的输出若是 JSON 壳
# （调用写在 actions 里、包在引号中），parse_calls 认不出——工具不执行、整段 JSON
# 当聊天发出（事故的同一条路径）。修复后两条重试的输出先过 _json_shell_to_legacy
# 还原成旧协议文本再过衔接点。
set_cfg(tool_loop_enabled=True)
META_TEXT = "作为一个AI语言模型，我无法处理音频文件"

dm = run_case(owner_priv(id=701, message_id="j1", text="帮我查一下测试的东西"),
              [shell([DUP_TEXT]), shell([], actions=[TOOL_LINE]), LOOP_FINAL],
              v2=True, json_mode=True)
chk("J1.1 复读重试输出是 JSON 壳（actions 带调用）：工具执行（桩搜索恰好 1 次、参数是「测试」）",
    SEARCH_CALLS == ["测试"], n_search())
chk("J1.2 发出的文字是循环 final", dm.sent == [[LOOP_FINAL]], dm.sent)
chk("J1.3 发出文字里没有 JSON 壳（没有 { 、\"say\" 、\"actions\"）",
    no_shell(dm.sent)[0], no_shell(dm.sent)[1])
chk("J1.4 无泄漏兜底", no_leak(dm.sent)[0], no_leak(dm.sent)[1])
chk("J1.5 确实走的是复读重试（有 AGENT_DUP_DROP / AGENT_DUP_RETRY_OK，没有连贯性丢弃）",
    bool(alog_of("AGENT_DUP_DROP")) and bool(alog_of("AGENT_DUP_RETRY_OK"))
    and not alog_of("AGENT_COHERENCE_DROP"), _retry_logs())

dm = run_case(owner_priv(id=702, message_id="j2", text="帮我转一下这段录音"),
              [shell([META_TEXT], want=2), shell([], actions=[TOOL_LINE]), LOOP_FINAL],
              v2=True, json_mode=True, history=[])
chk("J2.1 连贯性重试输出是 JSON 壳（actions 带调用）：工具执行（桩搜索恰好 1 次、参数是「测试」）",
    SEARCH_CALLS == ["测试"], n_search())
chk("J2.2 发出的文字是循环 final", dm.sent == [[LOOP_FINAL]], dm.sent)
chk("J2.3 发出文字里没有 JSON 壳（没有 { 、\"say\" 、\"actions\"）",
    no_shell(dm.sent)[0], no_shell(dm.sent)[1])
chk("J2.4 无泄漏兜底", no_leak(dm.sent)[0], no_leak(dm.sent)[1])
chk("J2.5 确实走的是连贯性重试（有 AGENT_COHERENCE_DROP、没有 AGENT_DUP_DROP）",
    bool(alog_of("AGENT_COHERENCE_DROP")) and not alog_of("AGENT_DUP_DROP"),
    [l[:56] for l in ALOG if "COHERENCE" in l or "DUP" in l])

# ============ M 组·首轮已进过工具循环：重试里的工具行不重复执行 ============
# 独立审查 M2（第一版引入）：首轮工具已执行、final 又被判复读（或乱码）时，重试里
# 模型再写同一个调用会再执行一次（写类工具＝真实重复动作）。修复后这条消息首轮
# 进过工具循环（msg["_tool_loop_ran"] 为真）时，两条重试里的工具行只剥不执行
# （AGENT_TOOL_RETRY_STRIP）；首轮没进过循环的事故路径照旧执行（M3 对照）。
# M_FINAL_DUP ≥24 字且与历史同文：循环 final 被字面去重丢掉。
# M_FINAL_GIB：同一个 5 字片段出现 3 次（4 字词 ×4＝16 字；×3 只有 12 字、片段最多
# 出现 2 次，够不到判定）：循环 final 命中连贯性守卫的乱码判定。
# M_BODY <12 字、与 M_FINAL_DUP 没有共同关键词：不触发语义去重的模型判定。
set_cfg(tool_loop_enabled=True)
M_FINAL_DUP = "今晚的月色真的很不错，适合早点洗个澡躺在被窝里慢慢睡一觉"
M_FINAL_GIB = "测试条目测试条目测试条目测试条目"
M_BODY = "我再想想别的说法"
_HIST_M = bot_hist(M_FINAL_DUP)


def _strip_logged_once():
    """记了 AGENT_TOOL_RETRY_STRIP，且 AGENT_TOOL_LOOP 仍只有 1 条（重试没有
    二次进循环）。"""
    return bool(alog_of("AGENT_TOOL_RETRY_STRIP")) \
        and len(alog_of("AGENT_TOOL_LOOP")) == 1


def _m_logs():
    return [l[:56] for l in ALOG if "TOOL_" in l or "DUP" in l or "COHERENCE" in l]


# M1a：重试输出只有工具行 → 剥空 → 整条不发（AGENT_DUP_SKIP）
dm = run_case(owner_priv(id=801, message_id="m1a", text="帮我查一下测试的东西"),
              [TOOL_LINE, M_FINAL_DUP, TOOL_LINE, LOOP_FINAL], history=_HIST_M)
chk("M1a.0 确实走了复读重试（循环 final 与历史同文被丢：有 AGENT_DUP_DROP、没有连贯性丢弃）",
    bool(alog_of("AGENT_DUP_DROP")) and not alog_of("AGENT_COHERENCE_DROP"), _m_logs())
chk("M1a.1 首轮已执行、final 被判复读、重试又写同一调用（只有工具行）：桩搜索恰好 1 次",
    SEARCH_CALLS == ["测试"], n_search())
chk("M1a.2 记 AGENT_TOOL_RETRY_STRIP（只剥不执行），AGENT_TOOL_LOOP 仍只有 1 条",
    _strip_logged_once(), _m_logs())
chk("M1a.3 重试输出被剥空：不发任何文字、记 AGENT_DUP_SKIP",
    dm.sent == [] and bool(alog_of("AGENT_DUP_SKIP")), dm.sent)
chk("M1a.4 无泄漏兜底", no_leak(dm.sent)[0], no_leak(dm.sent)[1])

# M1b：同上，重试输出带正文 → 工具行剥掉、正文照发
dm = run_case(owner_priv(id=802, message_id="m1b", text="帮我查一下测试的东西"),
              [TOOL_LINE, M_FINAL_DUP, M_BODY + "\n" + TOOL_LINE, LOOP_FINAL],
              history=_HIST_M)
chk("M1b.0 确实走了复读重试（有 AGENT_DUP_DROP、没有连贯性丢弃）",
    bool(alog_of("AGENT_DUP_DROP")) and not alog_of("AGENT_COHERENCE_DROP"), _m_logs())
chk("M1b.1 重试输出带正文＋同一调用：桩搜索恰好 1 次（没有重复执行）",
    SEARCH_CALLS == ["测试"], n_search())
chk("M1b.2 记 AGENT_TOOL_RETRY_STRIP（只剥不执行），AGENT_TOOL_LOOP 仍只有 1 条",
    _strip_logged_once(), _m_logs())
chk("M1b.3 发出的是重试里的正文（工具行已剥）", dm.sent == [[M_BODY]], dm.sent)
chk("M1b.4 无泄漏兜底", no_leak(dm.sent)[0], no_leak(dm.sent)[1])

# M2：连贯性重试同理（首轮 final 命中乱码判定、重试又写同一调用）
dm = run_case(owner_priv(id=803, message_id="m2", text="帮我查一下测试的东西"),
              [TOOL_LINE, M_FINAL_GIB, TOOL_LINE, LOOP_FINAL], history=[])
chk("M2.0 确实走了连贯性重试（循环 final 命中乱码判定：有 AGENT_COHERENCE_DROP、没有 AGENT_DUP_DROP）",
    bool(alog_of("AGENT_COHERENCE_DROP")) and not alog_of("AGENT_DUP_DROP"), _m_logs())
chk("M2.1 首轮已执行、final 被判乱码、连贯性重试又写同一调用：桩搜索恰好 1 次",
    SEARCH_CALLS == ["测试"], n_search())
chk("M2.2 记 AGENT_TOOL_RETRY_STRIP（只剥不执行），AGENT_TOOL_LOOP 仍只有 1 条",
    _strip_logged_once(), _m_logs())
chk("M2.3 重试输出被剥空：不发任何文字、记 AGENT_COHERENCE_SKIP",
    dm.sent == [] and bool(alog_of("AGENT_COHERENCE_SKIP")), dm.sent)

# M3 对照（事故路径不变）：首轮没带工具行、主回复被去重丢掉、重试写调用 → 照旧执行
dm = run_case(owner_priv(id=804, message_id="m3", text="帮我查一下测试的东西"),
              [DUP_TEXT, TOOL_LINE, LOOP_FINAL])
chk("M3.1 对照·首轮没进过循环：重试里的工具行照旧执行（桩搜索恰好 1 次、参数对）、发出循环 final",
    SEARCH_CALLS == ["测试"] and dm.sent == [[LOOP_FINAL]], (SEARCH_CALLS, dm.sent))
chk("M3.2 对照·没有 AGENT_TOOL_RETRY_STRIP（不是只剥不执行）",
    not alog_of("AGENT_TOOL_RETRY_STRIP"), _m_logs())

# ============ W 组·连贯性重试摘掉首轮挂的复述确认候选 ============
# 独立审查 S5（既有问题）：首轮停在复述确认、复述文案命中乱码判定（参数里同一个词
# 重复）→ 连贯性重试 → 模型回了一句普通文字 → 主人没看到「我要做：…」，待确认表里
# 却武装了写类工具。修复后连贯性重试块进入时先摘掉候选
# （AGENT_TOOL_CONFIRM_DROP why=coherence）。
set_cfg(tool_loop_enabled=True, tool_confirm_write=True)
dm = run_case(owner_priv(id=901, message_id="w1", text="帮我发个消息到群里"),
              ['[TOOL] send_group {"target":"1","text":"测试测试测试测试测试测试"}',
               "好的，我帮你发"], history=[])
_PEND_W = pending_snapshot()


def _w_logs():
    return [l[:64] for l in ALOG if "CONFIRM" in l or "COHERENCE" in l]


chk("W0 确实走了复述确认→连贯性重试（循环 stop=confirm、有 AGENT_COHERENCE_DROP）",
    has_log("AGENT_TOOL_LOOP", "stop=confirm") and bool(alog_of("AGENT_COHERENCE_DROP")),
    _w_logs())
chk("W1 首轮停在复述确认、文案被判乱码、连贯性重试回普通文字：发出的就是那句普通文字",
    dm.sent == [["好的，我帮你发"]], dm.sent)
chk("W2 待确认表为空（主人没看到复述，不落表）", _PEND_W == {}, sorted(_PEND_W))
chk("W3 记 AGENT_TOOL_CONFIRM_DROP 且 why=coherence",
    has_log("AGENT_TOOL_CONFIRM_DROP", "why=coherence"), _w_logs())
chk("W4 发送不带 bypass_dedupe（不是按复述候选发的）",
    bool(dm.send_kwargs) and dm.send_kwargs[-1].get("bypass_dedupe") is False,
    dm.send_kwargs)
chk("W5 桩的发群函数 0 次（没确认就不执行）", SENDGRP_CALLS == [], SENDGRP_CALLS)

# ============ X 组·第二轮复核（W1 重试输出是「等」、S-a 壳只认整段） ============
# W1（第二轮复核）：parse_reply 对 [WAIT] 返回的是字符串 "WAIT"，复读重试块以前
# 直接 `if texts2:`——_dedup_reply 把它逐字符迭代，W / A / I / / T 当四条消息发出
# （缺陷修复前就有；JSON 壳还原把 wait:true 的壳接到这条路径上）。修复后重试输出
# 是「等」＝这轮不回（AGENT_DUP_RETRY_WAIT），与连贯性重试同一判定。
# S-a：_json_shell_to_legacy 只认「整段就是那个对象」——一句话里夹一个壳不当壳。
set_cfg(tool_loop_enabled=True)


def _x_logs():
    return [l[:64] for l in ALOG if "DUP" in l or "TOOL" in l]


dm = run_case(owner_priv(id=951, message_id="x1", text="帮我查一下测试的东西"),
              [shell([DUP_TEXT]), shell([], wait=True)], v2=True, json_mode=True)
chk("X1.1 复读重试输出是 wait:true 的 JSON 壳：不发任何文字（以前发出 W/A/I/T 四条）",
    dm.sent == [], (dm.sent, _x_logs()))
chk("X1.2 记 AGENT_DUP_RETRY_WAIT", bool(alog_of("AGENT_DUP_RETRY_WAIT")), _x_logs())
chk("X1.3 没有把 \"WAIT\" 逐字符发出去（没有单字母消息）",
    not any(len(t) == 1 for ts in dm.sent for t in ts), dm.sent)

dm = run_case(owner_priv(id=952, message_id="x2", text="帮我查一下测试的东西"),
              [shell([DUP_TEXT]), "[WAIT]"], v2=True, json_mode=True)
chk("X1.4 裸 [WAIT]（既有路径）同样不发", dm.sent == [], (dm.sent, _x_logs()))

_shell = A._json_shell_to_legacy
chk("X2.1 壳还原：整段是壳 → 还原成旧协议文本",
    _shell('{"say": ["你好"], "wait": false}') == "你好",
    _shell('{"say": ["你好"], "wait": false}'))
chk("X2.2 壳还原：一句话里夹一个壳 → 原样保留（不丢前后的话）",
    _shell('看看这个：{"say": ["你好"], "wait": false} 要这样写')
    == '看看这个：{"say": ["你好"], "wait": false} 要这样写',
    _shell('看看这个：{"say": ["你好"], "wait": false} 要这样写'))
chk("X2.3 壳还原：普通 JSON 对象（没有 say 列表）→ 原样保留",
    _shell('{"a": 1}') == '{"a": 1}', _shell('{"a": 1}'))
chk("X2.4 壳还原：wait:true 的壳 → \"[WAIT]\"",
    _shell('{"say": [], "wait": true}') == "[WAIT]", _shell('{"say": [], "wait": true}'))

print()
print(("PASS " if not fails else "FAIL ")
      + "汇总 通过=%d 失败=%d%s" % (n_pass, len(fails),
                                   ("： %s" % fails) if fails else ""))
if not _cleanup_iso_dir():
    fails.append("收尾 隔离目录没能删净")
sys.exit(1 if fails else 0)
