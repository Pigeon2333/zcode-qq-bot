# -*- coding: utf-8 -*-
"""冒烟：工具参数写成多行 JSON 的口子（2026-12-06）。

模型偶尔把调用参数写成多行（[TOOL] / [MCP] 行只写了 "{"，键值在后面几行）。
parse_calls 只认一行：这一行被判「参数不是合法 JSON」不执行，参数残片留在
正文里——循环关着或非主人时直接当聊天发出；循环开着时调用永远不成功。

修法：qq_tools.fold_multiline_calls 在解析之前把没闭合的调用行与后面的续行
并成一行（parse_calls 开头先过它）；qq_bot_agent._tool_junction 里的 reply
也先并一次（[MCP] 改写、只剥不执行、parse_reply 都只认单行）。

用例组：
  M 直接调 qq_tools：fold_multiline_calls 与 parse_calls（标准多行、嵌套、
    字符串里的花括号、CRLF、永不闭合的行数上限、正文截停、零变化、[MCP]、
    字数上限）。
  J 经 process() 的衔接点：循环开/关、主人/非主人、复读重试的事故路径、
    [MCP] 多行、循环内部第二轮的多行调用。
  Z 零变化：照抄 _smoke_tool_leak.py 的 R1（单行调用的事故路径）与 Z1，
    修复之后必须仍然成立。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录（照
_smoke_tool_leak.py 的做法）；调模型的函数按顺序出场桩、搜索函数与发群函数
换桩（TB.register_builtin）——零联网、零真实执行。支持环境变量
QQBOT_SMOKE_SCRIPTS 指定被测目录（不设就是 plugins/qq-bot/scripts），
同一份用例对快照跑 RED、对工作区跑 GREEN。跑完删临时目录。
用法：python BOT_REPORTS/_smoke_tool_multiline.py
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
_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_ml_iso_")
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

# 复读守卫的「同文」牺牲品（与「查到了：测试条目」无共同关键词，
# 否则关键词复读判定会把循环 final 也当复读丢掉）
DUP_TEXT = "今天天气真不错呀，阳光特别好，适合出门走走散散心看看花"
TOOL_LINE = "[TOOL] web_search {\"query\":\"测试\"}"
LOOP_FINAL = "查到了：测试条目"
BODY_LINE = "好的，我来查一下"
# 多行调用（事故形态）：[TOOL] 行只有 "{"，键值与 } 在后面几行
MULTI_FIRST = '[TOOL] web_search {\n  "query": "测试"\n}\n' + BODY_LINE
MCP_MULTI = '[MCP] demo.tool {\n  "a": 1\n}\n' + BODY_LINE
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
    """只提供 process 用到的方法；send 记录文字与参数并如实回报 ok/queued。"""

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


class MsgChain(ModelChain):
    """还会记录每次收到的 messages（J6 用：查回喂里有没有解析错误的话）。"""

    def __init__(self):
        ModelChain.__init__(self)
        self.msgs = []

    def set(self, *outs):
        ModelChain.set(self, *outs)
        self.msgs = []

    def __call__(self, messages, text_ctx="", budget_sec=200, **kwargs):
        if not self.outputs:
            raise AssertionError("模型桩输出用尽（多调了一次）")
        self.msgs.append([dict(m) for m in (messages or [])])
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


def run_case(msg, outputs, extra_agent=None, loop_stub=None, history=None):
    """跑真实 process()，模型桩按顺序出场，返回 dm。
    history 缺省是带一条机器人同文发言的 HIST（让主回复被字面去重丢掉）；
    传 [] 就是真的空历史。"""
    dm = NullDaemon(history=HIST if history is None else history)
    A.PLUGIN_HOST.daemon = dm
    CHAIN.set(*outputs)
    SEARCH_CALLS[:] = []
    SENDGRP_CALLS[:] = []
    _force = dict(PROMPT_V2_FORCE=True, REPLY_V2_FORCE=False,
                  REPLY_JSON_FORCE=False,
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
            dm.sent = [["进程异常:%r" % exc]]
    return dm


# ---- no_leak：发出的文字里不许出现的东西（照 _smoke_tool_leak.py） ----
_TAG_LEAK_RE = re.compile(
    r"[\[【［〔﹝]\s*(?:TOOL\s*[·:：]?|MCP|CMD|GADMIN)\s*[\]】］〕﹞]", re.I)
_BARE_LEAK_RE = re.compile(
    r"^[ \t]*(?:web_search|send_group|react)[ \t]*\{", re.M)
_JSON_LEAK_RE = re.compile(r"^[ \t]*(?:\{\s*\"|\"\s*query\s*\")", re.M)
_SHELL_LEAK_RE = re.compile(r"\"\s*(?:say|actions)\s*\"\s*:")


def no_leak(sent):
    """发出的所有文字里：没有协议标签、没有以已登记工具名开头的裸调用行、
    没有 JSON 残片、没有 JSON 壳。返回 (是否干净, 命中项＋文字开头)。"""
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


def no_frag(sent):
    """多行参数残片：没有以 ASCII 双引号开头的行、没有单独一行 } 或 ]。"""
    joined = "\n".join(t for ts in sent for t in ts)
    hits = []
    for ln in joined.split("\n"):
        s = ln.strip()
        if s.startswith('"') or s in ("}", "]"):
            hits.append(s[:20])
    return (not hits), (("残片=" + "/".join(hits) + " | ") if hits else joined[:80])


def has_log(tag, *needles):
    """日志里有一行含 tag（且同时含 needles 里的每个子串）。"""
    return any(tag in l and all(n in l for n in needles) for l in ALOG)


def log_order(*tags):
    idx = []
    for tag in tags:
        hits = [i for i, l in enumerate(ALOG) if tag in l]
        if not hits:
            return False, ("缺日志 " + tag)
        idx.append(hits[0])
    return (idx == sorted(idx)), str(idx)


# ============================ M 组·直接调 qq_tools ============================

def mcase(name, fn):
    """跑一个 M 组用例；被测目录没有 fold_multiline_calls（基线）时记一条
    FAIL、不让脚本中断。"""
    if not hasattr(T, "fold_multiline_calls"):
        chk(name, False, "被测目录没有 fold_multiline_calls（基线，RED 预期）")
        return
    try:
        fn()
    except Exception as exc:
        chk(name, False, "用例运行异常 %r" % exc)


def _m1():
    t = '[TOOL] web_search {\n  "query": "测试"\n}\n正文'
    folded = T.fold_multiline_calls(t)
    chk("M1a fold 并成一行", folded == '[TOOL] web_search { "query": "测试" }\n正文',
        repr(folded))
    calls, rest = T.parse_calls(t)
    chk("M1b 恰 1 个调用、无 error", len(calls) == 1 and calls[0]["error"] is None,
        repr(calls))
    chk("M1c args 正确、rest 只剩正文、续行不留在 rest",
        calls and calls[0]["args"] == {"query": "测试"} and rest == "正文",
        repr((calls[0]["args"] if calls else None), ) + " rest=" + repr(rest))


def _m2():
    t1 = '[TOOL] web_search {\n  "query": "x", "n": 1\n}\n尾'
    c1, r1 = T.parse_calls(t1)
    chk("M2a 键值同一行的多行：args 正确",
        len(c1) == 1 and c1[0]["args"] == {"query": "x", "n": 1}
        and c1[0]["error"] is None and r1 == "尾", repr(c1) + " rest=" + repr(r1))
    t2 = '[TOOL] web_search {\n  "a": {\n    "b": [1, 2]\n  }\n}\n尾'
    c2, r2 = T.parse_calls(t2)
    chk("M2b 嵌套对象的多行：args 正确",
        len(c2) == 1 and c2[0]["args"] == {"a": {"b": [1, 2]}}
        and c2[0]["error"] is None and r2 == "尾", repr(c2) + " rest=" + repr(r2))


def _m3():
    t1 = '[TOOL] web_search {\n  "query": "a {b} c"\n}\n尾'
    c1, r1 = T.parse_calls(t1)
    chk("M3a 字符串里有成对花括号：深度不串行、args 完整",
        len(c1) == 1 and c1[0]["args"] == {"query": "a {b} c"}
        and c1[0]["error"] is None and r1 == "尾", repr(c1) + " rest=" + repr(r1))
    t2 = '[TOOL] web_search {\n  "query": "x }y"\n}\n尾'
    c2, r2 = T.parse_calls(t2)
    chk("M3b 字符串里有落单 }：不被当结构、收尾行照样并进",
        len(c2) == 1 and c2[0]["args"] == {"query": "x }y"}
        and c2[0]["error"] is None and r2 == "尾", repr(c2) + " rest=" + repr(r2))


def _m4():
    t = '[TOOL] web_search {\r\n  "query": "测试"\r\n}\r\n正文'
    folded = T.fold_multiline_calls(t)
    chk("M4a CRLF：并成一行且不带 \\r",
        folded == '[TOOL] web_search { "query": "测试" }\n正文', repr(folded))
    calls, rest = T.parse_calls(t)
    chk("M4b CRLF：解析正确、raw 与 rest 都不带 \\r",
        len(calls) == 1 and calls[0]["args"] == {"query": "测试"}
        and calls[0]["error"] is None and rest == "正文"
        and "\r" not in calls[0]["raw"] and "\r" not in rest,
        repr(calls) + " rest=" + repr(rest))


def _m5():
    t = '[TOOL] web_search {' + "\n" + "\n".join(['  "k": 1,'] * 60)
    calls, rest = T.parse_calls(t)
    # 2026-12-06 独立审查后改期望：到上限仍未闭合时，紧跟的续行只可能是这条
    # 写坏了的调用的尾巴——丢弃，不留在 rest 里（以前留在 rest，会当残片发出）
    chk("M5a 只并入上限行数：上限后的续行丢弃，rest 里没有键值行",
        len(calls) == 1 and rest.count('"k"') == 0 and rest.strip() == "",
        repr(rest[:80]))
    chk("M5b 永不闭合：并入行解析报「参数不是合法 JSON」",
        calls and calls[0]["error"] and "参数不是合法 JSON" in calls[0]["error"],
        repr(calls[0]["error"] if calls else None))
    if hasattr(T, "_MULTILINE_MAX_LINES"):
        chk("M5c 并入行数等于 _MULTILINE_MAX_LINES",
            calls[0]["raw"].count('"k"') == T._MULTILINE_MAX_LINES,
            "raw里%d个 上限=%d" % (calls[0]["raw"].count('"k"'),
                                  T._MULTILINE_MAX_LINES))
    else:
        chk("M5c 并入行数等于 _MULTILINE_MAX_LINES", False,
            "被测目录没有 _MULTILINE_MAX_LINES")


def _m10():
    # 幂等：主链路上这段文本会被并入两遍（衔接点一遍、parse_calls 一遍），
    # 两遍的结果必须与一遍相同（独立审查 A1：以前第二遍会再并 40 行）
    if not hasattr(T, "fold_multiline_calls"):
        chk("M10a 截停后再并入一遍：结果不变", False, "被测目录没有 fold_multiline_calls")
        return
    capped = '[TOOL] web_search {' + "\n" + "\n".join(['  "k": 1,'] * 60) + "\n正文"
    once = T.fold_multiline_calls(capped)
    twice = T.fold_multiline_calls(once)
    chk("M10a 截停后再并入一遍：结果不变（幂等）", once == twice and once.endswith("\n正文"),
        "一遍=%r 二遍=%r" % (once[-40:], twice[-40:]))
    chk("M10b 截停后两遍并入的 raw 仍只含上限行数、rest 只有正文",
        T.parse_calls(once)[0][0]["raw"].count('"k"') == T._MULTILINE_MAX_LINES
        and T.parse_calls(once)[1] == "正文", repr(T.parse_calls(once)[1][:60]))
    longc = '[TOOL] web_search {' + "\n" + "\n".join(
        ['  "k": "' + "x" * 142 + '",'] * 50) + "\n正文"
    chk("M10c 字数上限截停同样幂等",
        T.fold_multiline_calls(T.fold_multiline_calls(longc)) == T.fold_multiline_calls(longc)
        and T.parse_calls(longc)[1] == "正文", repr(T.parse_calls(longc)[1][:60]))
    # 上限之后跟的是中文正文：正文保留（只丢续行）
    mixed = '[TOOL] web_search {' + "\n" + "\n".join(['  "k": 1,'] * 60) + "\n这是正文"
    chk("M10d 截停后只丢续行：后面的中文正文保留",
        T.parse_calls(mixed)[1] == "这是正文", repr(T.parse_calls(mixed)[1][:60]))


def _m6():
    t = '[TOOL] web_search {\n  "query": "x"\n正文一句话'
    calls, rest = T.parse_calls(t)
    chk("M6a 中文正文行不并进参数、rest 里有它",
        rest == "正文一句话" and '"query"' not in rest, repr(rest))
    chk("M6b 没闭合的调用照旧报参数错",
        len(calls) == 1 and calls[0]["error"], repr(calls))


def _m7():
    cases = [
        ("单行调用", '[TOOL] web_search {"query":"x"}\n正文'),
        ("不含 { 的文本", "今天天气不错\n出门走走"),
        ("普通多行聊天", "你看这个示例：\n第一行说明\n第二行说明"),
        ("代码块里的花括号（行首不是 [TOOL]）",
         '代码示例：\n{\n  "a": 1\n}\n完'),
        ("CRLF 无调用（零变化含 \\r）", "你好\r\n再见"),
        ("[TOOL] 行没有 {", "[TOOL] web_search 无参数\n正文"),
    ]
    for i, (label, t) in enumerate(cases):
        folded = T.fold_multiline_calls(t)
        chk("M7%c 零变化·%s" % (chr(ord("a") + i), label), folded == t,
            "入=" + repr(t) + " 出=" + repr(folded))


def _m8():
    t = '[MCP] demo.tool {\n  "a": 1\n}\n尾'
    folded = T.fold_multiline_calls(t)
    chk("M8a [MCP] 多行并成一行",
        folded == '[MCP] demo.tool { "a": 1 }\n尾', repr(folded))
    calls, rest = T.parse_calls(t)
    chk("M8b parse_calls 不认 [MCP]：0 调用、并入行留在 rest",
        calls == [] and rest == '[MCP] demo.tool { "a": 1 }\n尾', repr(rest))


def _m9():
    t1 = '[TOOL] web_search {"query":"' + "x" * 5000 + '"}'
    folded1 = T.fold_multiline_calls(t1)
    chk("M9a 单行 5000 字参数：fold 不动（逐字相同）", folded1 == t1,
        "长度 入=%d 出=%d" % (len(t1), len(folded1)))
    c1, _ = T.parse_calls(t1)
    chk("M9b 单行 5000 字参数：照旧单行解析成功",
        len(c1) == 1 and c1[0]["error"] is None
        and c1[0]["args"]["query"] == "x" * 5000,
        repr(c1[0]["error"] if c1 else None))
    # 多行并入后超过 4000 字：续行 strip 后每行 150 字（行首两格缩进会被
    # strip 掉），头行 19 字；并入 26 行后 19+151*26=3945 ≤ 4000，第 27 行
    # 会到 4096 > 4000 → 不并入（40 行的行数上限还没到，字数上限先触发）
    cont = '  "k": "' + "x" * 142 + '",'
    t2 = '[TOOL] web_search {' + "\n" + "\n".join([cont] * 50)
    calls, rest = T.parse_calls(t2)
    # 2026-12-06 独立审查后改期望：字数上限截停后，剩下的续行同样丢弃
    chk("M9c 超出字数上限的那行不并入：其后的续行丢弃，rest 里没有键值行",
        len(calls) == 1 and rest.count('"k"') == 0,
        "rest=%d个 raw=%s 上限=%s" % (rest.count('"k"'),
                                      len(calls[0]["raw"]) if calls else "?",
                                      getattr(T, "_MULTILINE_MAX_CHARS", "?")))
    chk("M9d 并入行长不超过上限",
        len(calls[0]["raw"]) <= T._MULTILINE_MAX_CHARS,
        "raw长度=%d" % len(calls[0]["raw"]))
    chk("M9e 字数截停之前并入的行数在 20–30 之间（26 行左右先于 40 行上限触发）",
        20 <= calls[0]["raw"].count('"k"') <= 30, "raw里%d个" % calls[0]["raw"].count('"k"'))


mcase("M1 标准多行调用并入解析", _m1)
mcase("M2 键值同行 / 嵌套对象的多行", _m2)
mcase("M3 字符串值里有花括号", _m3)
mcase("M4 CRLF 文本", _m4)
mcase("M5 永不闭合：行数上限", _m5)
mcase("M6 续行后面是中文正文", _m6)
mcase("M7 零变化", _m7)
mcase("M8 [MCP] 多行", _m8)
mcase("M9 超长参数：行内 5000 字不动 / 并入超 4000 停", _m9)
mcase("M10 截停后幂等：再并入一遍结果不变", _m10)

# ======================= J 组·经 process() 的衔接点 =======================

# J1 工具循环开＋主人＋首轮多行调用 → 循环续调给最终回复
set_cfg(tool_loop_enabled=True)
dm = run_case(owner_priv(id=301, message_id="j1", text="帮我查一下测试的东西"),
              [MULTI_FIRST, LOOP_FINAL])
chk("J1a 桩搜索恰好 1 次", len(SEARCH_CALLS) == 1, repr(SEARCH_CALLS))
chk("J1b 搜索参数就是多行参数里的值", SEARCH_CALLS == ["测试"], repr(SEARCH_CALLS))
chk("J1c 发出的文字是循环 final", dm.sent == [[LOOP_FINAL]], repr(dm.sent))
chk("J1d 发出文字无参数残片", no_frag(dm.sent)[0], no_frag(dm.sent)[1])
chk("J1e 无 [TOOL]、无裸调用行、无 JSON 残片", no_leak(dm.sent)[0], no_leak(dm.sent)[1])

# J2 工具循环关＋主人 → 只剥不执行、无残片
set_cfg(tool_loop_enabled=False)
dm = run_case(owner_priv(id=302, message_id="j2", text="帮我查一下测试的东西"),
              [MULTI_FIRST])
chk("J2a 桩搜索 0 次", len(SEARCH_CALLS) == 0, repr(SEARCH_CALLS))
chk("J2b 发出文字无参数残片", no_frag(dm.sent)[0], no_frag(dm.sent)[1])
chk("J2c 发出的要么整条不发、要么只剩正文",
    dm.sent == [] or dm.sent == [[BODY_LINE]], repr(dm.sent))
chk("J2d 无协议标签与 JSON 残片", no_leak(dm.sent)[0], no_leak(dm.sent)[1])

# J3 非主人＋循环开 → 只剥不执行、无残片
set_cfg(tool_loop_enabled=True)
dm = run_case(base_msg(id=303, message_id="j3", text="帮我查一下测试的东西"),
              [MULTI_FIRST])
chk("J3a 桩搜索 0 次", len(SEARCH_CALLS) == 0, repr(SEARCH_CALLS))
chk("J3b 发出文字无参数残片", no_frag(dm.sent)[0], no_frag(dm.sent)[1])
chk("J3c 发出的要么整条不发、要么只剩正文",
    dm.sent == [] or dm.sent == [[BODY_LINE]], repr(dm.sent))

# J4 复读重试的输出是多行调用（事故路径）：重试过衔接点真执行
set_cfg(tool_loop_enabled=True)
dm = run_case(owner_priv(id=304, message_id="j4", text="帮我查一下测试的东西"),
              [DUP_TEXT, MULTI_FIRST, LOOP_FINAL])
chk("J4a 桩搜索恰好 1 次", len(SEARCH_CALLS) == 1, repr(SEARCH_CALLS))
chk("J4b 搜索参数正确", SEARCH_CALLS == ["测试"], repr(SEARCH_CALLS))
chk("J4c 发出的文字是循环 final", dm.sent == [[LOOP_FINAL]], repr(dm.sent))
chk("J4d 发出文字无参数残片", no_frag(dm.sent)[0], no_frag(dm.sent)[1])

# J5 [MCP] 多行＋循环关：标签行与续行都不进聊天
set_cfg(tool_loop_enabled=False)
dm = run_case(owner_priv(id=305, message_id="j5", text="帮我查一下测试的东西"),
              [MCP_MULTI])
chk("J5a 桩搜索 0 次", len(SEARCH_CALLS) == 0, repr(SEARCH_CALLS))
chk("J5b 发出文字无参数残片（含 [MCP] 标签）",
    no_frag(dm.sent)[0] and no_leak(dm.sent)[0],
    no_frag(dm.sent)[1] + " | " + no_leak(dm.sent)[1])
chk("J5c 发出的要么整条不发、要么只剩正文",
    dm.sent == [] or dm.sent == [[BODY_LINE]], repr(dm.sent))

# J6 循环内部：首轮单行调用、第二轮又写多行调用 → 第二个调用也执行、
# 回喂里没有「参数不是合法 JSON」
MSGC = MsgChain()
MSGC.set('[TOOL] web_search {"query":"甲"}',
         '[TOOL] web_search {\n  "query": "乙"\n}',
         LOOP_FINAL)
set_cfg(tool_loop_enabled=True)
dm = run_case(owner_priv(id=306, message_id="j6", text="帮我查两样东西"),
              [], extra_agent=dict(call_glm_with_fallback=MSGC))
chk("J6a 两次搜索都执行、参数都对", SEARCH_CALLS == ["甲", "乙"],
    repr(SEARCH_CALLS))
bad_rounds = [i for i, ms in enumerate(MSGC.msgs)
              if any("参数不是合法 JSON" in str(m.get("content")) for m in ms)]
chk("J6b 桩模型收到的 messages 里没有「参数不是合法 JSON」",
    not bad_rounds, "出现于第 %s 次调用的 messages" % bad_rounds)
chk("J6c 发出的文字是循环 final", dm.sent == [[LOOP_FINAL]], repr(dm.sent))

# J7 / J8（独立审查 A6）：到上限仍未闭合的多行调用经 process()
CAPPED_CALL = '[TOOL] web_search {' + "\n" + "\n".join(['  "k": 1,'] * 60)

# J7 工具循环关＋主人：只剥不执行——残片与尾巴都不进聊天，只发正文
set_cfg(tool_loop_enabled=False)
dm = run_case(owner_priv(id=761, message_id="j7", text="帮我查一下测试的东西"),
              [CAPPED_CALL + "\n好的，我来查一下"], history=[])
chk("J7a 截停的多行调用（循环关）：搜索 0 次", SEARCH_CALLS == [], SEARCH_CALLS)
chk("J7b 发出的只有正文：没有键值残片、没有单行 }",
    dm.sent == [["好的，我来查一下"]], dm.sent)
chk("J7c 无泄漏兜底", no_leak(dm.sent)[0], no_leak(dm.sent)[1])

# J8 工具循环开＋主人：截停的调用解析失败不执行，模型第二轮给最终回复
set_cfg(tool_loop_enabled=True)
dm = run_case(owner_priv(id=762, message_id="j8", text="帮我查一下测试的东西"),
              [CAPPED_CALL, LOOP_FINAL], history=[])
chk("J8a 截停的多行调用（循环开）：解析失败不执行、搜索 0 次",
    SEARCH_CALLS == [], SEARCH_CALLS)
chk("J8b 循环跑了一轮、没有任何动作",
    any("AGENT_TOOL_LOOP" in l and "actions=-" in l for l in ALOG),
    [l[:70] for l in ALOG if "AGENT_TOOL_LOOP" in l])
chk("J8c 发出的是循环 final、没有残片", dm.sent == [[LOOP_FINAL]], dm.sent)

# ============ D 组·daemon 最后一道网（旁路发送只经过它） ============


def _dstrip(s):
    DLOG.clear()
    return D.Daemon._strip_control_marks(s)


out = _dstrip('[TOOL] web_search {\n  "query": "x"\n}\n正文')
chk("D1 多行调用经 daemon 最后一道网：只留正文", out == "正文", repr(out))
out = _dstrip('[MCP] demo.tool {\n  "a": 1\n}\n正文')
chk("D2 [MCP] 多行经 daemon 最后一道网：只留正文", out == "正文", repr(out))
out = _dstrip(CAPPED_CALL + "\n正文")
chk("D3 截停的多行调用经 daemon 最后一道网：只留正文（尾巴不漏）",
    out == "正文", repr(out))
out = _dstrip('你好\n"引用"开头的一行\n再见')
chk("D4 普通聊天里以引号开头的行：daemon 不动",
    out == '你好\n"引用"开头的一行\n再见', repr(out))
heads_bad = [l for l in DLOG if "rule=ACT_" in l
             and not re.search(r"head=(\[[A-Z]+\])?\s*$", l)]
chk("D5 新增规则的日志 head 只含方括号标签", not heads_bad,
    [l[:90] for l in heads_bad[:3]])

# ============ Z 组·零变化（照抄 _smoke_tool_leak.py 的 R1 / Z1） ============

set_cfg(tool_loop_enabled=True)
dm = run_case(owner_priv(id=501, message_id="z1", text="在吗在吗"),
              ["收到啦，我这就去看看"])
chk("Z1 普通主人消息：发出文字与钉住的期望一致",
    dm.sent == [["收到啦，我这就去看看"]], dm.sent)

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

print()
print(("PASS " if not fails else "FAIL ")
      + "汇总 通过=%d 失败=%d%s" % (n_pass, len(fails),
                                   ("： %s" % fails) if fails else ""))
if not _cleanup_iso_dir():
    fails.append("收尾 隔离目录没能删净")
sys.exit(1 if fails else 0)
