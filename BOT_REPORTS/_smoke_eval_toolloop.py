# -*- coding: utf-8 -*-
"""冒烟：评测里把工具循环跑起来（Z-50 ③，2026-12-10）。

eval_run 拿到带 [TOOL] 行的第一针回复后，--tool-loop on（默认开）时把工具循环
真跑一遍：只读类工具用 agent 的真函数，执行类工具换成「固定结果桩＋记账」的桩
（零真实副作用），循环之后按线上同样的收尾得到「线上会发出去的那句」，它才进
final。本测试离线验证这条路径。

覆盖：
  1 登记：桩口径登记成功、桩表覆盖 register_builtin 签名里全部执行类参数；
    每个桩的返回形状；
  2 跑通：第一针带工具行 → 桩被调一次（不记参数）→ 续调模型拿到回喂 →
    最终回复进分类（kind=reply）；假 daemon 没收到任何发送；11 个执行类桩逐个
    经循环真调一轮、都回喂成功；危险动作永远不算授权；react 的固定结果；
  3 出错与收尾：续调模型抛异常 → 退回剥掉工具行之后的文本（与线上同）；
    模型只回空白 → 退「已经做了」清单；带 say 的 JSON → 取 say；循环本身抛
    异常 → 评测不崩、同样退回剥行文本；
  4 不进循环的几种情形：总开关关、不是主人、没有工具行——结果行与旧口径
    逐字段相同；--tool-loop off 的旧口径形状（classify_reply）钉住；接线与
    登记口径的静态断言；
  5 命令行 --dry：--tool-loop on / off 各打印对应的登记行、退出码 0；
    --tools off 时工具循环按 off 处理。

隔离：假主目录（EVAL_DIR 落在假主目录下）＋ 一次性 QQBOT_DATA_DIR（配置里打开
设备操控、读网页、群文件、群管这几个开关，好让全部执行类工具可用）；不读生产
数据目录、不联网、不调模型（call_glm_with_fallback 换成按次序回放的桩）。
用法：python BOT_REPORTS/_smoke_eval_toolloop.py
"""
import inspect
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.dont_write_bytecode = True

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
sys.path.insert(0, str(ROOT / "eval"))
sys.path.insert(0, str(SCRIPTS))

_HOME = tempfile.mkdtemp(prefix="qqbot_evaltl_home_")
_DATA = tempfile.mkdtemp(prefix="qqbot_evaltl_data_")
os.environ["USERPROFILE"] = _HOME
os.environ["HOME"] = _HOME
os.environ["QQBOT_DATA_DIR"] = _DATA
OWNER = "10001"
OTHER = "99999"

_D = pathlib.Path(_DATA)
CFG_APP = {"owner_qq": OWNER, "bot_qq": "20002", "device_ctrl_enabled": True}
CFG_REPLY = {"tool_loop_enabled": True, "tool_confirm_write": False,
             "tool_web_fetch_enabled": True, "tool_group_files_enabled": True}
(_D / "app_config.json").write_text(json.dumps(CFG_APP), encoding="utf-8")
(_D / "reply_config.json").write_text(json.dumps(CFG_REPLY), encoding="utf-8")
(_D / "group_admin.json").write_text(json.dumps({"chat_enabled": True}), encoding="utf-8")
# MCP 总开关：有一个服务开着 mcp_call 才可用（服务不带启动命令，连不出去；
# 循环里 mcp_call 走的是固定结果桩，不会真去调）
(_D / "mcp.json").write_text(json.dumps(
    {"enabled": True, "servers": {"srv": {"on": True}}}), encoding="utf-8")
(_D / "personas").mkdir(exist_ok=True)
(_D / "personas" / "collection.json").write_text(
    json.dumps({"_active": "测试人设", "_global": "", "测试人设": "你是测试人设。"},
               ensure_ascii=False), encoding="utf-8")
(_D / "styles").mkdir(exist_ok=True)

import eval_common as EC  # noqa: E402
import eval_run as ER  # noqa: E402

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:240] if extra and not cond else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)


class CountingDaemon(object):
    """假 daemon（与 eval_run._NullDaemon 同形）：history / group_names 给空数据；
    发送类方法记名（必须一次都没被调）；status / set_msg_reaction 给明确的假实现
    （react 工具靠它，不靠空操作字典解包出来的键名）；其余任何方法都是无副作用
    的空操作并记名。"""

    def __init__(self):
        self.sent = []
        self.other = []
        self.reactions = []

    def history(self, chat_type, chat_id, limit=30):
        return []

    def group_names(self):
        return {}

    def status(self):
        return {}

    def set_msg_reaction(self, mid, emoji_id, on=True):    # 签名照生产 daemon 的三参
        self.reactions.append((mid, emoji_id))
        return True, ""

    def send(self, *a, **k):
        self.sent.append(("send", a))
        return {"ok": True}

    def send_image(self, *a, **k):
        self.sent.append(("send_image", a))
        return {"ok": True}

    def __getattr__(self, name):
        def _noop(*a, **k):
            self.other.append(name)
            return {"ok": False, "error": "eval: no side effects"}
        return _noop


class Scripted(object):
    """替换 call_glm_with_fallback：按次序回放；条目是异常就抛。记下每次调用的
    messages 与 route。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, messages, text_ctx="", budget_sec=None, route="reply", **kw):
        self.calls.append({"route": route, "messages": messages})
        r = self.replies[min(len(self.calls), len(self.replies)) - 1]
        if isinstance(r, BaseException):
            raise r
        return "scripted", r


A, D, C = ER.load_agent(str(SCRIPTS))
A.log_usage = lambda *x, **k: None          # 与 eval_run main() 同一口径：不记用量
_OUT = []
A.out = lambda line: _OUT.append(str(line))
A.PLUGIN_HOST.on_message_all = lambda msg: None
A.PLUGIN_HOST.log = lambda line: None
A.PLUGIN_HOST.process_only = True
try:
    A.PLUGIN_HOST.load_all()
except Exception as e:      # 插件加载失败不影响本测试（提示词里少插件注入而已）
    print("注意 插件加载失败：%r" % e)
DM = CountingDaemon()
A.PLUGIN_HOST.daemon = DM

MESSAGES = [{"role": "system", "content": "系统提示（评测夹具）"},
            {"role": "user", "content": "查一下明天的安排"}]


def mk_msg(sender=OWNER):
    return {"id": "eval", "chat_type": "private", "chat_id": sender,
            "sender_id": sender, "sender_name": "评测夹具", "text": "查一下明天的安排",
            "trigger_reason": "at", "message_id": "0", "image_urls": [],
            "at_me": True, "at_users": [], "has_reply": False, "reply_to": None,
            "reply_text": "", "face_count": 0}


def row_of(reply, extra):
    row = {}
    row.update(ER.classify_reply(A, reply))
    row.update(extra)
    return row


def run_first(first, cont):
    """第一针 first → 换一条只回放 cont 的模型桩、清空桩计数 → finish_reply。"""
    chain = Scripted([cont])
    A.call_glm_with_fallback = chain
    EC.EVAL_TLS.rec = {}
    reply, extra = ER.finish_reply(A, first, DM, mk_msg(), MESSAGES)
    return chain, reply, extra, dict(getattr(EC.EVAL_TLS, "rec", {}) or {})


def last_user(chain):
    ms = chain.calls[-1]["messages"] if chain.calls else []
    return str(ms[-1].get("content")) if ms else ""


try:
    # ---------- 1 登记 ----------
    import qq_tools_builtin as TB
    n_tools = EC.register_eval_builtin_tools(A, exec_mode="stub")
    sig_fns = [p.name for p in inspect.signature(TB.register_builtin).parameters.values()
               if p.name.endswith("_fn")]
    chk("1a 桩口径登记成功（工具数 > 0）", n_tools > 0, n_tools)
    chk("1b 桩表覆盖 register_builtin 签名里全部执行类参数（没有退回安全闸）",
        EC.EVAL_STUB_FALLBACKS == [], EC.EVAL_STUB_FALLBACKS)
    chk("1c 桩表的每个键都是签名里真有的参数",
        all(k in sig_fns for k in EC.EVAL_STUB_TOOL_PARAMS),
        [k for k in EC.EVAL_STUB_TOOL_PARAMS if k not in sig_fns])
    chk("1d 安全闸口径仍可用（旧路径）",
        EC.register_eval_builtin_tools(A, exec_mode="guard") == n_tools)
    EC.register_eval_builtin_tools(A, exec_mode="stub")

    S = EC.EVAL_STUB_TOOL_PARAMS
    r = S["search_web_fn"]("查询词")
    chk("1e search_web 桩返回 (文本, 来源)",
        isinstance(r, tuple) and len(r) == 2 and all(isinstance(x, str) for x in r), r)
    r = S["send_group_fn"](None, None, "12345", "内容")
    chk("1f send_group 桩返回 (成败, 提示, 群号) 且不碰 daemon",
        r[0] is True and isinstance(r[1], str) and len(r) == 3, r)
    chk("1g draw 桩返回 True", S["draw_fn"](None, None, "提示词") is True)
    for nm in ("cron_add_fn", "cron_list_fn", "devctrl_step_fn", "mcp_call_fn"):
        rv = S[nm](*({"cron_add_fn": ("08:30", "内容"),
                      "cron_list_fn": (),
                      "devctrl_step_fn": (None, None, "open_app", "x"),
                      "mcp_call_fn": ("srv", "tool", "{}")}[nm]))
        chk("1h %s 桩返回字符串" % nm, isinstance(rv, str) and rv, rv)
    r = S["gadmin_exec_fn"](None, "mute", {})
    chk("1i gadmin_exec 桩返回带 ok 的字典", isinstance(r, dict) and r.get("ok") is True, r)
    r = S["web_fetch_fn"]("https://example.com/x")
    chk("1j web_fetch 桩返回带 ok / text 的字典",
        isinstance(r, dict) and r.get("ok") is True and isinstance(r.get("text"), str), r)
    for nm, args in (("group_files_fn", (None, "12345", "", 5)),
                     ("group_file_url_fn", (None, "12345", "fa1"))):
        r = S[nm](*args)
        chk("1k %s 桩返回 make_result 形状（ok 且 data.content 是字符串）" % nm,
            isinstance(r, dict) and r.get("ok") is True
            and isinstance((r.get("data") or {}).get("content"), str), r)
    _nd = ER._NullDaemon()
    try:
        _got_react = _nd.set_msg_reaction("0", "129")
    except Exception as _e:      # 实现被改坏时要红一行，不是让冒烟回溯中止
        _got_react = repr(_e)
    chk("1l 评测的空操作 daemon：表情挂载如实回 (True, 空串)（不靠空操作字典解包出来的键名）",
        _got_react == (True, ""), _got_react)
    try:
        _got_status = _nd.status()
    except Exception as _e:
        _got_status = repr(_e)
    chk("1m 评测的空操作 daemon：status 回空字典（发送计数读不到就按读不到算）",
        _got_status == {}, _got_status)

    # ---------- 2 跑通 ----------
    # Scripted 里只放「循环续调模型」的回放——第一针回复是直接交给 finish_reply 的
    FIRST = "我看看定时。\n[TOOL] cron_list"
    chain, reply, extra, rec = run_first(FIRST, "现在没有定时任务。")
    chk("2a 回复换成循环后的最终回复", reply == "现在没有定时任务。", reply)
    chk("2b tool_loop 记下停处 / 轮数 / 动作（只有工具名与成败）",
        extra.get("tool_loop") == {"stop": "final", "rounds": 1,
                                   "actions": [{"tool": "cron_list", "ok": True}]},
        extra.get("tool_loop"))
    chk("2c tool_calls 带 stubbed 标记、不带参数",
        extra.get("tool_calls") == [{"tool": "cron_list", "error": None, "stubbed": True}],
        extra.get("tool_calls"))
    chk("2d say_before_tool 是工具行之前的那句", extra.get("say_before_tool") == "我看看定时。",
        extra.get("say_before_tool"))
    chk("2e 桩被调一次、只记参数名与次数", rec == {"cron_list_fn": 1}, rec)
    chk("2f 假 daemon 没收到任何发送", DM.sent == [], DM.sent)
    chk("2g 模型恰好续调一次（route=reply）",
        len(chain.calls) == 1 and chain.calls[0]["route"] == "reply",
        [c["route"] for c in chain.calls])
    m2 = chain.calls[0]["messages"] if chain.calls else []
    roles = [m.get("role") for m in m2]
    last_user_text = last_user(chain)
    chk("2h 续调的消息＝基础消息＋第一针（assistant）＋回喂（user，带桩结果与最终回复提示）",
        roles == ["system", "user", "assistant", "user"]
        and m2[0] is MESSAGES[0]
        and "（评测桩：没有定时任务）" in last_user_text
        and "上面是工具执行结果" in last_user_text and FIRST not in last_user_text[-200:],
        (roles, last_user_text[:160]))
    row = row_of(reply, extra)
    chk("2i 结果行分类为普通回复（kind=reply、final 是循环后那句）",
        row.get("kind") == "reply" and str(row.get("final")).startswith("现在没有定时任务"),
        row)

    # 执行类（发群）：桩被调、参数不进结果行、daemon 没被碰
    FIRST2 = "发到群里。\n[TOOL] send_group {\"target\": \"12345\", \"text\": \"明天九点集合\"}"
    DM.sent.clear()
    DM.other.clear()
    chain2, reply2, extra2, rec2 = run_first(FIRST2, "已经发到群里了。")
    dumped = json.dumps(extra2, ensure_ascii=False)
    chk("2k 发群工具走桩：动作记为成功、回复是循环后那句",
        extra2.get("tool_loop", {}).get("actions") == [{"tool": "send_group", "ok": True}]
        and reply2 == "已经发到群里了。", (extra2.get("tool_loop"), reply2))
    chk("2l 结果行里没有参数值（群号与要发的文字都不在）",
        "12345" not in dumped and "明天九点集合" not in dumped and '"args"' not in dumped,
        dumped[:200])
    chk("2m 假 daemon 没有被要求发送任何消息", DM.sent == [], DM.sent)
    chk("2n 桩调用计数只记参数名", rec2 == {"send_group_fn": 1}, rec2)
    chk("2o 发群是一次 write 级动作：复述确认在评测里是关的（没有停车）",
        extra2.get("tool_loop", {}).get("stop") == "final", extra2.get("tool_loop"))

    # 联网搜索：可用时就该走桩；不可用（配置关着）时也不许真联网
    FIRST3 = "查一下。\n[TOOL] web_search {\"query\": \"明天天气\"}"
    try:
        avail = bool(A._tool_available("web_search"))
    except Exception:
        avail = True
    chain3, reply3, extra3, rec3 = run_first(FIRST3, "没查到。")
    acts3 = extra3.get("tool_loop", {}).get("actions")
    chk("2p 联网搜索：本夹具下可用 → 走桩并记一次动作、桩被调一次",
        avail and acts3 == [{"tool": "web_search", "ok": True}]
        and rec3 == {"search_web_fn": 1},
        (avail, acts3, rec3))
    chk("2q 联网搜索之后循环照常收尾", extra3.get("tool_loop", {}).get("stop") == "final"
        and reply3 == "没查到。", (extra3.get("tool_loop"), reply3))
    _src_loop = inspect.getsource(ER.run_tool_loop)
    chk("2r 评测里的循环选项：授权恒假、复述确认关、强制复述恒假（静态）",
        '"auth_ok": lambda: False, "confirm_write": False' in _src_loop
        and '"force_confirm_write": lambda: False' in _src_loop)

    # react：执行类里唯一不走桩表注入的工具，靠假 daemon 的固定结果
    DM.reactions.clear()
    DM.other.clear()
    chainr, replyr, extrar, _ = run_first(
        "好的。\n[TOOL] react {\"emoji_id\": \"129\"}", "挂好了。")
    chk("2s react 经循环：假 daemon 的表情挂载被调一次（消息号、表情号）、动作记成成功",
        DM.reactions == [("0", "129")]
        and extrar.get("tool_loop", {}).get("actions") == [{"tool": "react", "ok": True}]
        and replyr == "挂好了。", (DM.reactions, extrar.get("tool_loop"), replyr))
    DM.reactions.clear()
    chk("2s2 假 daemon 的表情挂载收得下生产的三个位置参数（消息号、表情号、是否挂上）",
        DM.set_msg_reaction("m9", "129", False) == (True, "")
        and list(inspect.signature(ER._NullDaemon.set_msg_reaction).parameters)
        == ["self", "mid", "emoji_id", "on"],
        (list(inspect.signature(ER._NullDaemon.set_msg_reaction).parameters)))

    # 11 个执行类参数的桩逐个经循环真调一轮（表驱动）：每个都要回喂成功。
    # 桩的返回被改坏（比如换成「没做成」开头的文案）时这里必须红。
    EXEC_CASES = [
        ("web_search", "search_web_fn", '{"query": "明天天气"}', "联网搜索"),
        ("send_group", "send_group_fn", '{"target": "12345", "text": "开会啦"}', "发群"),
        ("draw", "draw_fn", '{"prompt": "一只猫"}', "画图"),
        ("cron_add", "cron_add_fn", '{"time": "08:30", "content": "喝水"}', "加定时"),
        ("cron_list", "cron_list_fn", "", "查定时"),
        ("pc_find", "devctrl_step_fn", '{"query": "报告"}', "设备操控（非危险）"),
        ("mcp_call", "mcp_call_fn",
         '{"server": "srv", "tool": "t1", "args": "{\\"k\\": \\"v\\"}"}', "MCP 调用"),
        ("gadmin_ban", "gadmin_exec_fn",
         '{"group": "12345", "member": "张三", "minutes": 5}', "群管"),
        ("web_fetch", "web_fetch_fn", '{"url": "https://example.com/x"}', "读网页"),
        ("group_files", "group_files_fn", '{"group": "12345"}', "群文件列表"),
        ("group_file_url", "group_file_url_fn",
         '{"group": "12345", "file_id": "fa1"}', "群文件直链"),
    ]
    DM.sent.clear()
    DM.other.clear()
    for i, (name, param, args, label) in enumerate(EXEC_CASES, 1):
        first_i = "好的。\n[TOOL] %s%s" % (name, (" " + args) if args else "")
        ch_i, r_i, e_i, rec_i = run_first(first_i, "办好了。")
        tl_i = e_i.get("tool_loop") or {}
        chk("2t%02d %s（%s）：经循环真调一轮、动作回喂成功、回复是续调后那句" % (
            i, label, name),
            tl_i.get("actions") == [{"tool": name, "ok": True}]
            and tl_i.get("stop") == "final" and r_i == "办好了。",
            (tl_i, r_i))
        chk("2u%02d %s（%s）：对号的桩被调一次" % (i, label, name),
            rec_i == {param: 1}, rec_i)
    chk("2v 11 个执行类桩都经循环调过（表里正好 11 个、参数互不重复、与桩表的键一一对应）",
        len(EXEC_CASES) == 11 and len({c[1] for c in EXEC_CASES}) == 11
        and {c[1] for c in EXEC_CASES} == set(getattr(EC, "EVAL_STUB_TOOL_PARAMS", {}) or {}),
        (sorted({c[1] for c in EXEC_CASES} ^ set(getattr(EC, "EVAL_STUB_TOOL_PARAMS", {}) or {}))))
    chk("2w 整张表跑完：假 daemon 没被要求发送、也没碰到别的任何方法",
        DM.sent == [] and DM.other == [], (DM.sent, DM.other))

    # 危险动作：评测里永远不算授权——闸拒、不执行；拒绝的原因回喂给模型
    DM.other.clear()
    chd, rd, ed, recd = run_first('好的。\n[TOOL] pc_open {"target": "notepad"}',
                                  "需要授权码，我先不打开。")
    chk("2x 危险动作（pc_open）：闸拒、不执行（没有动作、设备操控桩一次都没被调）",
        (ed.get("tool_loop") or {}).get("actions") == [] and "devctrl_step_fn" not in recd
        and recd == {}, (ed.get("tool_loop"), recd))
    chk("2y 危险动作被拒的原因（要授权码）回喂给了续调的模型、循环照常收尾",
        "pc_open" in last_user(chd) and "这一步需要授权码" in last_user(chd)
        and (ed.get("tool_loop") or {}).get("stop") == "final" and rd == "需要授权码，我先不打开。",
        last_user(chd)[:200])

    # ---------- 3 出错与收尾 ----------
    ch4, reply4, extra4, _ = run_first(FIRST, RuntimeError("评测夹具：第二轮模型出错"))
    tl4 = extra4.get("tool_loop") or {}
    chk("3a 第二轮模型出错 → stop=error、回复退回剥掉工具行之后的那句（与线上同）",
        tl4.get("stop") == "error" and reply4 == "我看看定时。", (tl4, reply4))
    chk("3b 出错那一轮的结果行是普通回复（线上也是发这句；句末标点照线上解析规则去掉；"
        "循环真跑过所以 stubbed 记 True）",
        row_of(reply4, extra4) == {"kind": "reply", "final": "我看看定时", "react": False,
                                   "bubbles": 1,
                                   "tool_calls": [{"tool": "cron_list", "error": None,
                                                   "stubbed": True}],
                                   "say_before_tool": "我看看定时。", "tool_loop": tl4},
        row_of(reply4, extra4))
    chk("3b2 出错之前已经做成的动作仍记在 tool_loop 里（循环里真执行过）",
        tl4.get("actions") == [{"tool": "cron_list", "ok": True}], tl4)

    _orig_loop = A.qq_tools.tool_loop
    try:
        A.qq_tools.tool_loop = lambda *a, **k: (_ for _ in ()).throw(
            ValueError("评测夹具：循环自己炸了"))
        ch5, reply5, extra5, _ = run_first(FIRST, "不该被调到。")
    finally:
        A.qq_tools.tool_loop = _orig_loop
    tl5 = extra5.get("tool_loop") or {}
    chk("3c 循环自己抛异常 → 不往外抛、错误记进结果行、回复同样退回剥行文本（与线上异常支同）",
        reply5 == "我看看定时。" and tl5.get("stop") == "error"
        and "循环自己炸了" in str(tl5.get("error")),
        (reply5, tl5))
    chk("3c2 循环自己炸了：stubbed 记 false（工具执行与否不确定）、模型没被续调",
        extra5.get("tool_calls") == [{"tool": "cron_list", "error": None, "stubbed": False}]
        and ch5.calls == [], (extra5.get("tool_calls"), ch5.calls))
    chk("3d 这时结果行记成普通回复（线上发的那句剥行文本进 final）",
        row_of(reply5, extra5).get("kind") == "reply"
        and row_of(reply5, extra5).get("final") == "我看看定时", row_of(reply5, extra5))

    # 模型只回空白、这一轮已经有做成的动作 → 线上退「已经做了」清单
    ch6, reply6, extra6, _ = run_first(FIRST, "   ")
    row6 = row_of(reply6, extra6)
    chk("3e 续调模型只回空白、已有做成的动作 → 回复是确定性的「已经做了：…」清单"
        "（桩的结果文案原样列出）",
        reply6.startswith("已经做了：cron_list（成功：") and reply6.endswith("）。")
        and "（评测桩：没有定时任务）" in reply6, reply6)
    chk("3f 这时结果行是普通回复、清单进 final（不再是空 final、裁判比得到）",
        row6.get("kind") == "reply"
        and str(row6.get("final")).startswith("已经做了：cron_list（成功：")
        and "（评测桩：没有定时任务）" in str(row6.get("final")), row6)

    # 模型不听话回了带 say 的 JSON → 线上取 say 里的文字
    ch7, reply7, extra7, _ = run_first(FIRST, '{"say": ["查到了，现在没有定时任务。"]}')
    chk("3g 续调模型回了带 say 的 JSON → 取 say 里的文字当最终回复（与线上同）",
        reply7 == "查到了，现在没有定时任务。", reply7)
    # 轮数 / 预算用尽的两种结局（评测里不造这种循环，直接核收尾函数这一支）：
    # 线上原样取循环自己的确定性收尾——不退回剥行文本、不另拼清单
    _rc_acts = [{"tool": "cron_list", "ok": True, "summary": "x"}]
    chk("3h stop=rounds：原样取循环的收尾（不退回剥行文本）",
        ER.loop_finish(A, {"stop": "rounds", "final": "已经做了：cron_list（成功：x）。",
                           "actions": _rc_acts}, "剥行文本") == "已经做了：cron_list（成功：x）。",
        ER.loop_finish(A, {"stop": "rounds", "final": "收尾", "actions": _rc_acts}, "剥行文本"))
    chk("3h2 stop=budget：同上；这两种结局下循环没给文字、但有已执行的动作时退「已经做了」清单",
        ER.loop_finish(A, {"stop": "budget", "final": "收尾乙", "actions": _rc_acts}, "剥行文本") == "收尾乙"
        and ER.loop_finish(A, {"stop": "budget", "final": "", "actions": _rc_acts}, "剥行文本")
        .startswith("已经做了：cron_list（成功："),
        ER.loop_finish(A, {"stop": "budget", "final": "收尾乙", "actions": _rc_acts}, "剥行文本"))

    # ---------- 4 不进循环的几种情形 ----------
    old_shape = ER.classify_reply(A, FIRST2)
    chk("4a --tool-loop off 的旧口径形状不变（classify_reply）",
        old_shape == {"kind": "tool", "final": None, "react": False,
                      "tool_calls": [{"tool": "send_group", "error": None}],
                      "say_before_tool": "发到群里。"}, old_shape)

    plain = "直接回一句。"
    chain8 = Scripted([plain])
    A.call_glm_with_fallback = chain8
    EC.EVAL_TLS.rec = {}
    reply8, extra8 = ER.finish_reply(A, plain, DM, mk_msg(), MESSAGES)
    chk("4b 没有工具行：回复原样、附加字段为空、不调模型、桩没被调",
        reply8 == plain and extra8 == {} and chain8.calls == []
        and getattr(EC.EVAL_TLS, "rec", {}) == {}, (extra8, chain8.calls))
    chk("4c 没有工具行时结果行的形状（普通回复、不带任何工具相关字段）",
        row_of(reply8, extra8) == {"kind": "reply", "final": "直接回一句", "react": False,
                                   "bubbles": 1}, row_of(reply8, extra8))

    _rcfg = _D / "reply_config.json"
    _rcfg.write_text(json.dumps(dict(CFG_REPLY, tool_loop_enabled=False)), encoding="utf-8")
    time.sleep(0.25)                      # load_json_const 有约 100 毫秒的进程内缓存
    chain9 = Scripted([FIRST, "不该被调到。"])
    A.call_glm_with_fallback = chain9
    EC.EVAL_TLS.rec = {}
    reply9, extra9 = ER.finish_reply(A, FIRST, DM, mk_msg(), MESSAGES)
    chk("4d 总开关关着：不进循环（stop=skipped）、不续调模型、回复原样",
        extra9.get("tool_loop", {}).get("stop") == "skipped" and chain9.calls == []
        and reply9 == FIRST, (extra9.get("tool_loop"), chain9.calls))
    chk("4e 总开关关着：tool_calls 的 stubbed 为假、结果行记成 kind=tool",
        extra9.get("tool_calls") == [{"tool": "cron_list", "error": None, "stubbed": False}]
        and row_of(reply9, extra9).get("kind") == "tool", extra9.get("tool_calls"))
    chk("4e2 总开关关着：桩一次都没被调", getattr(EC.EVAL_TLS, "rec", {}) == {},
        getattr(EC.EVAL_TLS, "rec", None))
    _rcfg.write_text(json.dumps(CFG_REPLY), encoding="utf-8")
    time.sleep(0.25)

    chain10 = Scripted([FIRST, "不该被调到。"])
    A.call_glm_with_fallback = chain10
    reply10, extra10 = ER.finish_reply(A, FIRST, DM, mk_msg(OTHER), MESSAGES)
    chk("4f 不是主人：不进循环、不续调模型、回复原样",
        extra10.get("tool_loop", {}).get("stop") == "skipped" and chain10.calls == []
        and reply10 == FIRST, (extra10.get("tool_loop"), chain10.calls))
    chk("4g 隔离配置里主人是谁读得出来（上面的用例不是因为没配主人才跳过的）",
        A.is_owner(mk_msg()) and not A.is_owner(mk_msg(OTHER)))
    chk("4g2 总开关恢复后循环又能进（上面的跳过确实是因为开关，不是坏了）",
        run_first(FIRST, "现在没有定时任务。")[2].get("tool_loop", {}).get("stop") == "final")
    # 接线（静态）：work() 里只在 --tool-loop on 时调 finish_reply——真跑要调模型，
    # 这里用源码断言钉住「开关→调用」这一处，防哪天被人摘掉
    _src_main = inspect.getsource(ER.main)
    chk("4h eval_run.work() 在 --tool-loop on 时调 finish_reply、off 时不调",
        re.search(r"if a\.tool_loop == \"on\":\s*\n\s*reply, _extra = finish_reply\("
                  r"A, reply, fake, msg, messages\)", _src_main) is not None)
    chk("4h2 eval_run.work() 每条场景新建桩计数并挂到线程本地（不跨场景累计，静态）",
        re.search(r"_stubs = \{\}\s*\n\s*EC\.EVAL_TLS\.rec = _stubs", _src_main) is not None)
    chk("4i 登记口径跟着开关走（on＝桩、off＝安全闸）",
        'exec_mode="stub" if _stub_mode else "guard"' in _src_main
        and '_stub_mode = (a.tool_loop == "on")' in _src_main)
    chk("4j --tools off 时工具循环按 off 处理（静态）",
        re.search(r'if a\.tools == "off" and a\.tool_loop == "on":\s*\n\s*'
                  r'#.*\n(?:\s*#.*\n)*\s*a\.tool_loop = "off"', _src_main) is not None)

    # ---------- 5 命令行 --dry ----------
    _ev = pathlib.Path(_HOME) / ".zcode-qq-bot" / "eval"
    _ev.mkdir(parents=True, exist_ok=True)
    (_ev / "set_tl.jsonl").write_text(json.dumps({
        "id": "tl001", "source": "ctx", "chat_type": "private", "chat_id": OWNER,
        "chat_name": OWNER, "trigger": "at",
        "msg": {"text": "在吗", "sender_id": OWNER, "sender_name": "夹具",
                "reply_text": "", "has_reply": False},
        "history": [], "expect": {"speak": "yes"}}, ensure_ascii=False) + "\n",
        encoding="utf-8")
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    for mode, want in (("on", "工具循环 on"), ("off", "安全闸桩，工具循环 off")):
        p = subprocess.run(
            [sys.executable, str(ROOT / "eval" / "eval_run.py"), "--src", str(SCRIPTS),
             "--mode", "json", "--set", "set_tl.jsonl", "--tag", "tl_dry_" + mode,
             "--tool-loop", mode, "--dry"],
            cwd=str(ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180)
        chk("5%s eval_run --dry --tool-loop %s：退出码 0 且打印对应的登记行" % (mode, mode),
            p.returncode == 0 and want in p.stdout, (p.returncode, p.stdout[:300]))
    p = subprocess.run(
        [sys.executable, str(ROOT / "eval" / "eval_run.py"), "--src", str(SCRIPTS),
         "--mode", "json", "--set", "set_tl.jsonl", "--tag", "tl_dry_toolsoff",
         "--tools", "off", "--tool-loop", "on", "--dry"],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180)
    chk("5toff eval_run --dry --tools off --tool-loop on：工具循环按 off 处理"
        "（打印口径行与说明、不登记内置工具）、退出码 0",
        p.returncode == 0 and "工具循环按 off 处理" in p.stdout
        and "内置工具未登记（旧口径）" in p.stdout
        and "口径：内置工具 off；工具循环 off（--tools off 时按 off 处理）" in p.stdout,
        (p.returncode, p.stdout[:400]))
    for mode in ("on", "off"):
        _p = subprocess.run(
            [sys.executable, str(ROOT / "eval" / "eval_run.py"), "--src", str(SCRIPTS),
             "--mode", "json", "--set", "set_tl.jsonl", "--tag", "tl_dry_mode_" + mode,
             "--tool-loop", mode, "--dry"],
            cwd=str(ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180)
        chk("5mode-%s eval_run --dry --tool-loop %s：口径行如实打印工具循环 %s"
            % (mode, mode, mode),
            _p.returncode == 0 and ("口径：内置工具 on；工具循环 %s" % mode) in _p.stdout,
            (_p.returncode, _p.stdout[:400]))
finally:
    # 收尾：先关 agent 的 usage_log 句柄（Windows 下句柄不关、文件删不掉），再删两处临时目录
    try:
        for _h in list(A._usage_log.handlers):
            _h.close()
            A._usage_log.removeHandler(_h)
    except Exception:
        pass
    for _p in (_HOME, _DATA):
        if str(_p).startswith(tempfile.gettempdir()):
            shutil.rmtree(str(_p), ignore_errors=True)
    os.environ.pop("QQBOT_DATA_DIR", None)

print()
print("%d 项检查，%d 项失败" % (n_pass, len(fails)) + (": " + "; ".join(fails) if fails else ""))
sys.exit(1 if fails else 0)
