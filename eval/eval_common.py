# -*- coding: utf-8 -*-
"""评测工具公共部分：数据目录、题库格式、风格指标。

题库（JSONL，每行一个场景）：
  {"id": "s001", "source": "ctx|snapshot",
   "chat_type": "group|private", "chat_id": "…", "chat_name": "…",
   "trigger": "at|reply_to_bot|chat_random",
   "msg": {"text": "…", "sender_id": "…", "sender_name": "…",
           "reply_text": "", "has_reply": false},
   "history": [{"ts": 1795…, "sender_id": "…", "sender_name": "…",
                "text": "…", "is_bot": false}, …],   # 旧→新，不含当前这条
   "expect": {"speak": "yes|maybe"}}

题库与结果都放在 ~/.zcode-qq-bot/eval/ 下（含群聊原文，不进仓库）。

评测隔离（16.5）：eval_run 在 import 被测模块之前调 setup_agent_isolation()——
调用方没给 QQBOT_DATA_DIR 时自动指到系统临时目录下的 qqbot_eval_iso_*_*/
（不在 eval/ 顶层留东西），只读复制比对需要的配置白名单（不含生产记忆与
任何密钥文件）；eval_run 正常跑完删掉自建的隔离目录。
"""
import inspect
import json
import os
import pathlib
import re
import shutil
import statistics
import tempfile
import threading
import time

EVAL_DIR = pathlib.Path.home() / ".zcode-qq-bot" / "eval"
RUNS_DIR = EVAL_DIR / "runs"
BOT_QQ = "3126940548"

# ---------------- 评测隔离（16.5，随 WP-11 一起做） ----------------
# 从生产数据目录只读复制、比对需要的配置白名单；密钥/隐私文件与生产记忆
# 一律不进隔离目录（评测结果与隔离目录可能被拷走、贴出来）。
ISO_COPY_FILES = ("reply_config.json", "app_config.json", "model_chain.json",
                  "group_whitelist.json", "botloop_verdicts.json")
ISO_COPY_DIRS = ("personas", "styles")
# 复制后自检名单：隔离目录里出现这些名字即实现缺陷，直接报错。
ISO_NEVER_COPY = ("api_keys.json", "token", "ui_token", "private_config.json",
                  "mcp.json", "bilibili_cookies.json", "zhipu_api_key",
                  "memory_stream.jsonl", "evolved.json", "memory")

# 密钥样字段名（不分大小写）；配合「值是长度 ≥16 的字符串」才置空——
# models[].key 这类钥匙编号（长度 2）与 keywords 之类的列表不受影响。
_SECRET_KEY_RE = re.compile(r"key|token|secret|password|passwd|cookie|credential",
                            re.I)


def scrub_secrets(obj):
    """递归遍历配置对象，把「键名像密钥（key/token/secret/password/passwd/
    cookie/credential，不分大小写）且值是长度 ≥16 的字符串」的字段值置成
    空串——评测目录里不出现任何密钥（I5 按字段防，不按文件名防）。
    返回处理后的对象（原地改值并返回，供测试断言）。"""
    if isinstance(obj, dict):
        for k, v in list(obj.items()):
            if isinstance(v, str) and len(v) >= 16 and _SECRET_KEY_RE.search(str(k)):
                obj[k] = ""
            else:
                scrub_secrets(v)
    elif isinstance(obj, list):
        for v in obj:
            scrub_secrets(v)
    return obj


def _copy_config_scrubbed(src, dst):
    """JSON 配置逐字段复制：先 scrub_secrets 再落盘。解析失败（不是合法
    JSON、或顶层不是对象）时不复制——宁可评测跑不起来，也不把一份读不懂、
    可能带着密钥字段的文件原样抄进评测目录（主会话审查时补，2026-11-30）。"""
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print("评测隔离：跳过读不懂的配置 %s（%s）——它不会进隔离目录" % (
            src.name, type(e).__name__))
        return
    if not isinstance(data, dict):
        print("评测隔离：跳过顶层不是对象的配置 %s——它不会进隔离目录" % src.name)
        return
    dst.write_text(json.dumps(scrub_secrets(data), ensure_ascii=False, indent=2),
                   encoding="utf-8")


def setup_agent_isolation(prod_dir=None):
    """import 被测模块之前调用：调用方没给 QQBOT_DATA_DIR 时，把它指到评测
    隔离目录 <系统临时目录>/qqbot_eval_iso_<时间戳>_<pid>/（不放进
    ~/.zcode-qq-bot/eval/ 顶层——评测不许在那里留新条目），并从生产数据目录
    只读复制比对需要的那几份配置（白名单见 ISO_COPY_FILES / ISO_COPY_DIRS；
    styles/ 里的 evolved.json 除外；JSON 配置逐字段复制，键名像密钥且值为
    长度 ≥16 字符串的字段置空串，见 scrub_secrets）——memory_stream.jsonl
    给一份空文件、
    evolved.json 给空对象，导出的提示词里因此不再有生产记忆，golden_compare
    比对才不会随生产记忆变化假红。密钥与隐私文件（api_keys / token /
    ui_token / private_config / mcp / bilibili_cookies 等）一律不复制。
    调用方已经设了 QQBOT_DATA_DIR 时不动它（也不复制任何东西），返回 None；
    否则返回隔离目录路径（eval_run 正常跑完会删掉自建的那个）。--dry 不调
    模型，不受影响。"""
    if os.environ.get("QQBOT_DATA_DIR"):
        return None
    prod = pathlib.Path(prod_dir) if prod_dir \
        else pathlib.Path.home() / ".zcode-qq-bot"
    iso = pathlib.Path(tempfile.gettempdir()) / \
        ("qqbot_eval_iso_%s_%d" % (time.strftime("%Y%m%d_%H%M%S"), os.getpid()))
    iso.mkdir(parents=True, exist_ok=True)
    for name in ISO_COPY_FILES:
        src = prod / name
        if src.is_file():
            _copy_config_scrubbed(src, iso / name)   # 密钥样字段置空（I5）
    for d in ISO_COPY_DIRS:
        src = prod / d
        if src.is_dir():
            # evolved.json（自进化观察）不随目录进来，下面统一给空对象
            shutil.copytree(src, iso / d,
                            ignore=shutil.ignore_patterns("evolved.json"))
    # 复制后自检：白名单之外混进密钥/隐私/记忆文件名的，属于实现缺陷，
    # 宁可报错也不把密钥留在评测目录（在写自带的空 evolved/memory_stream
    # 之前扫——那两个空文件是本函数有意为之的，不算命中）。
    _never = set(ISO_NEVER_COPY)
    for p in iso.rglob("*"):
        if p.name in _never:
            raise RuntimeError("评测隔离自检失败：隔离目录出现 %s"
                               "（密钥/隐私/记忆文件不得进评测目录）" % p.name)
    (iso / "styles" / "evolved.json").write_text("{}", encoding="utf-8")
    (iso / "memory_stream.jsonl").write_text("", encoding="utf-8")
    os.environ["QQBOT_DATA_DIR"] = str(iso)
    print("评测隔离：QQBOT_DATA_DIR → %s（系统临时目录；生产数据只读复制"
          "白名单配置，不含记忆与任何密钥文件；eval_run 正常跑完自删）" % iso)
    return iso

# 与审计文档第 0 章「回复风格对照」同一口径
CARE_WORDS = ("记得", "别忘", "穿", "冷", "吃饭", "早点睡", "别熬", "小心", "注意")
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF]")
# 清洗之后仍残留的「不像聊天文本」的东西：方括号标记、时刻、think 标签、分类前缀
LEAK_RE = re.compile(
    r"\[[^\]\n]{1,32}\]|【(?:时[:：]|回应|SPLIT|跳过|SKIP|WAIT)"
    r"|(?<!\d)\d{1,2}[:：]\d{2}(?!\d)|</?think>|^[A-DＡ-Ｄ]\s*类\s*[—\-－]*")
PLACEHOLDER_RE = re.compile(r"^\[(?:图片|表情|表情包|语音|视频|文件|分享|卡片消息)[^\]]*\]$")


def load_jsonl(path):
    out = []
    with open(path, encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if ln:
                out.append(json.loads(ln))
    return out


def dump_jsonl(path, rows):
    """写题库/结果文件。只允许写在评测数据目录（~/.zcode-qq-bot/eval）之内。"""
    root = EVAL_DIR.resolve()
    p = pathlib.Path(path).resolve()
    if root not in p.parents:
        raise ValueError("评测数据只能写在 %s 下" % root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                 encoding="utf-8")
    return p


def text_metrics(text):
    t = (text or "").strip()
    n = len(t)
    return {
        "len": n,
        "le10": n <= 10,
        "b11_30": 11 <= n <= 30,
        "b31_60": 31 <= n <= 60,
        "gt60": n > 60,
        "question": ("？" in t) or ("?" in t),
        "ellipsis": ("……" in t) or ("..." in t),
        "bracket": (("（" in t) and ("）" in t)) or (("(" in t) and (")" in t)),
        "care": any(w in t for w in CARE_WORDS),
        "emoji": bool(EMOJI_RE.search(t)),
        "leak": bool(LEAK_RE.search(t)),
    }


def aggregate(texts):
    """一组回复文本的风格指标。空文本不计。"""
    rows = [text_metrics(t) for t in texts if t and t.strip()]
    n = len(rows)
    if not n:
        return {"n": 0}
    lens = sorted(r["len"] for r in rows)

    def pct(key):
        return 100.0 * sum(1 for r in rows if r[key]) / n

    return {
        "n": n,
        "len_med": statistics.median(lens),
        "len_p90": lens[min(n - 1, int(0.9 * n))],
        "le10": pct("le10"), "b11_30": pct("b11_30"),
        "b31_60": pct("b31_60"), "gt60": pct("gt60"),
        "question": pct("question"), "ellipsis": pct("ellipsis"),
        "bracket": pct("bracket"), "care": pct("care"), "emoji": pct("emoji"),
        "leak": pct("leak"),
    }


def human_reference(scens):
    """同一批场景里真人说过的话（去重），作为风格对照的基线。"""
    seen = set()
    texts = []
    for s in scens:
        for h in s.get("history") or []:
            if h.get("is_bot"):
                continue
            t = str(h.get("text") or "").strip()
            if not t or PLACEHOLDER_RE.match(t) or t.startswith("[QQ表情"):
                continue
            key = (str(h.get("sender_id")), t)
            if key in seen:
                continue
            seen.add(key)
            texts.append(t)
    return texts


def fmt_table(rows, title):
    """rows: [(名称, 指标字典)] → 打印对比表。"""
    cols = [("n", "条数", "{:.0f}"), ("len_med", "长度中位", "{:.0f}"),
            ("le10", "≤10字%", "{:.0f}"), ("b11_30", "11-30字%", "{:.0f}"),
            ("b31_60", "31-60字%", "{:.0f}"), ("gt60", ">60字%", "{:.0f}"),
            ("question", "含问号%", "{:.0f}"), ("ellipsis", "省略号%", "{:.0f}"),
            ("bracket", "括号动作%", "{:.0f}"), ("care", "叮嘱词%", "{:.0f}"),
            ("emoji", "emoji%", "{:.0f}"), ("leak", "残留标记%", "{:.1f}")]
    print("\n### " + title)
    print("| 来源 | " + " | ".join(c[1] for c in cols) + " |")
    print("|---|" + "---|" * len(cols))
    for name, m in rows:
        cells = []
        for key, _label, f in cols:
            v = m.get(key)
            cells.append("-" if v is None else f.format(v))
        print("| %s | %s |" % (name, " | ".join(cells)))


def make_fixed_chain(call_fn, model, kv, mo, pick_model=None):
    """做一条「固定单模型」的调用链，用来替换被测代码的 call_glm_with_fallback。

    call_fn 形如 functools.partial(_model_call, A)：即 _model_call 的首参
    （module_or_A）由调用方绑定，本函数以 call_fn(model, kv, mo, messages,
    text_ctx) 调它；返回 (status, data, 耗时, usage)——与 eval_run._model_call
    的真实签名与返回一致。

    返回的函数与生产 call_glm_with_fallback 同签名：
    (messages, text_ctx="", budget_sec=None, route="reply", **kw)。
    budget_sec 与多余的关键字参数一律收下，现阶段不参与控制。

    pick_model(route) 可选：返回本次的模型名（str）——只影响返回值里的模型名
    与记账，call_fn 仍用固定的 model / kv / mo；也可返回 (model, kv, mo)
    三元组（可只给前几项，缺的沿用固定值）——这时 call_fn 本次就按三元组里的
    模型名 / key / 输出上限调，供按路由取不同 key / max_out 的场景用。
    返回 None / 空串或不给 pick_model 时，一律用固定模型。

    status != 200 或 data 不是 dict 时抛 RuntimeError("eval http …")；
    成功返回 (本次模型名, 回复文本)。

    按 route 记账（{route: 次数}，call_fn 抛异常的那次也计）：
    chain.call_counts 是计数 dict 本体，chain.get_counts() 取副本，
    chain.reset_counts() 清零——调用方按场景清零。
    """
    counts = {}

    def chain(messages, text_ctx="", budget_sec=None, route="reply", **kw):
        call_m, use_kv, use_mo = model, kv, mo
        name = model
        if pick_model:
            pm = pick_model(route)
            if pm:
                if isinstance(pm, tuple):
                    call_m, use_kv, use_mo = (list(pm) + [model, kv, mo][len(pm):])[:3]
                    name = call_m
                else:
                    name = pm   # 只换返回值与记账里的模型名，实际调用仍用固定模型
        counts[route] = counts.get(route, 0) + 1
        status, data, dt, usage = call_fn(call_m, use_kv, use_mo, messages, text_ctx)
        if status != 200 or not isinstance(data, dict):
            raise RuntimeError("eval http %s: %s" % (
                status, json.dumps(data, ensure_ascii=False)[:120] if data else "empty"))
        ch = (data.get("choices") or [{}])[0] or {}
        return name, str((ch.get("message") or {}).get("content") or "")

    chain.call_counts = counts
    chain.get_counts = lambda: dict(counts)
    chain.reset_counts = counts.clear
    return chain


# ---------------- 评测内置工具注册与安全闸（Z-36） ----------------
# 目前评测真跑（eval_run）只走 _generate_reply_v2、不进 _process_impl，工具行
# 不会被执行；把所有会真执行的函数全部换成「立刻抛 AssertionError」的桩，
# 是防以后有人把评测接到 _process_impl 上产生真实副作用的安全闸。
# 只读的开关/帮助/检索/目标选择类函数传 agent 侧真实函数：经核查只读配置、
# 登记表或假 daemon，不连网、不写文件。

EVAL_GUARD_TOOL_PARAMS = (
    "search_web_fn",
    "send_group_fn",
    "draw_fn",
    "cron_add_fn",
    "cron_list_fn",
    "devctrl_step_fn",
    "mcp_call_fn",
    "gadmin_exec_fn",
    "web_fetch_fn",
    "group_files_fn",
    "group_file_url_fn",
)

EVAL_READONLY_TOOL_ATTRS = {
    "devctrl_enabled_fn": "_device_ctrl_enabled",
    "mcp_allowed_fn": "_mcp_tool_allowed",
    "gadmin_enabled_fn": "_gadmin_tool_enabled",
    "web_fetch_enabled_fn": "_web_fetch_tool_enabled",
    "group_files_enabled_fn": "_group_files_tool_enabled",
    "tool_help_fn": "_tool_help_tool",
    "chat_search_fn": "_chat_search_tool",
    "react_target_fn": "_react_target_id",
}


def _make_eval_tool_guard(param_name):
    """生成评测安全闸桩：一旦被调用立刻抛 AssertionError('评测环境不执行工具')。"""
    def _guard(*args, **kwargs):
        raise AssertionError("评测环境不执行工具")
    _guard.__name__ = "_eval_guard_" + str(param_name)
    return _guard


def build_eval_tool_kwargs(agent_mod, register_builtin_fn=None):
    """对照 qq_tools_builtin.register_builtin 当前签名构造评测登记参数：
    会真执行的参数绑拒绝桩，只读开关/辅助参数绑 agent 侧真实函数。
    兼容旧提交（只传入签名里实际存在的参数，且 agent 缺失属性时跳过）。"""
    if register_builtin_fn is None:
        import qq_tools_builtin as TB
        register_builtin_fn = TB.register_builtin
    sig_names = [
        p.name for p in inspect.signature(register_builtin_fn).parameters.values()
        if p.name.endswith("_fn")
    ]
    kw = {}
    for name in EVAL_GUARD_TOOL_PARAMS:
        if name in sig_names:
            kw[name] = _make_eval_tool_guard(name)
    for name, attr in EVAL_READONLY_TOOL_ATTRS.items():
        if name in sig_names:
            fn = getattr(agent_mod, attr, None)
            if fn is not None:
                kw[name] = fn
    return kw


def register_eval_builtin_tools(agent_mod, exec_mode="guard"):
    """按 qq_bot_agent.main() 同参把内置工具登记进 qq_tools。返回登记表里的
    内置工具总数。
    exec_mode="guard"（旧口径）：执行类全部换成立刻抛 AssertionError
        ('评测环境不执行工具') 的安全闸桩——评测不进工具循环时用它，防止日后
        评测接到 _process_impl 时触发真实副作用。
    exec_mode="stub"（Z-50 ③）：执行类换成「固定成功结果＋记账」的桩，让
        eval_run 能把工具循环真跑一遍（见文件末尾那一节）；只读 / 开关类
        参数两种口径都绑 agent 侧真实函数。"""
    try:
        import qq_tools as T
        import qq_tools_builtin as TB
    except ImportError:
        return 0
    if exec_mode == "stub":
        kw = build_eval_tool_stub_kwargs(agent_mod, TB.register_builtin)
    else:
        kw = build_eval_tool_kwargs(agent_mod, TB.register_builtin)
    TB.register_builtin(**kw)
    return len(T.tools_for({"is_owner": True}))


# ---------------- 评测里的工具循环（Z-50 ③，2026-12-10） ----------------
# eval_run 拿到第一针回复后可以把工具循环真跑一遍（--tool-loop on，默认开）：
# 执行类参数换成「固定成功结果＋记账」的桩，只读 / 开关类参数仍绑 agent 侧
# 真函数。桩的返回形状照 capability_run.build_tool_stubs（那一套是和真实函数
# 的返回形状对过的），文案全部是合成内容，不涉及任何真实站点或群。
# 桩只记「哪个执行参数被调了几次」，不记参数值——参数里可能有聊天原文。

EVAL_TLS = threading.local()     # rec：当前场景的桩调用计数（eval_run 按场景清零）


def _stub_rec(param):
    rec = getattr(EVAL_TLS, "rec", None)
    if rec is not None:
        rec[param] = rec.get(param, 0) + 1


def _stub_search_web(query):
    _stub_rec("search_web_fn")
    return "没有找到相关结果（评测桩：不联网，固定回空结果）。", "stub"


def _stub_send_group(daemon, msg, target, text):
    _stub_rec("send_group_fn")
    return True, "已发送（评测桩：没有真的发到群里）", ""


def _stub_draw(daemon, msg, prompt):
    _stub_rec("draw_fn")
    return True


def _stub_cron_add(t, content):
    _stub_rec("cron_add_fn")
    return "已设定时（评测桩：没有真的登记）"


def _stub_cron_list():
    _stub_rec("cron_list_fn")
    return "（评测桩：没有定时任务）"


def _stub_devctrl_step(daemon, reply_to, action, arg):
    _stub_rec("devctrl_step_fn")
    return "评测桩：动作已执行（零真实设备动作）"


def _stub_mcp_call(server, tool, args):
    _stub_rec("mcp_call_fn")
    return "评测桩外部工具 %s.%s 返回：ok" % (server, tool)


def _stub_gadmin_exec(daemon, op, payload):
    _stub_rec("gadmin_exec_fn")
    return {"ok": True, "detail": "评测桩：%s 已执行（零真实群管动作）" % op}


def _stub_web_fetch(url):
    _stub_rec("web_fetch_fn")
    return {"ok": True, "final_url": str(url), "status": 200, "title": "评测桩页面",
            "text": "这是评测桩返回的合成网页正文，不含任何真实站点内容。"}


def _stub_group_files(daemon, group, folder, count):
    _stub_rec("group_files_fn")
    import qq_tools as T
    return T.make_result(True, "评测桩：群 %s 根目录共 1 个文件" % group,
                         data={"content": "文件：说明.txt（id=fa1，12KB）"})


def _stub_group_file_url(daemon, group, file_id):
    _stub_rec("group_file_url_fn")
    import qq_tools as T
    return T.make_result(True, "评测桩：文件下载链接（示例域名）",
                         data={"content": "https://example.com/files/%s" % file_id})


# register_builtin 的每个执行类参数对应的桩（键＝参数名）。新增执行类参数时
# 要在这里补一条——冒烟 _smoke_eval_toolloop 会对照签名检查这张表全不全。
EVAL_STUB_TOOL_PARAMS = {
    "search_web_fn": _stub_search_web,
    "send_group_fn": _stub_send_group,
    "draw_fn": _stub_draw,
    "cron_add_fn": _stub_cron_add,
    "cron_list_fn": _stub_cron_list,
    "devctrl_step_fn": _stub_devctrl_step,
    "mcp_call_fn": _stub_mcp_call,
    "gadmin_exec_fn": _stub_gadmin_exec,
    "web_fetch_fn": _stub_web_fetch,
    "group_files_fn": _stub_group_files,
    "group_file_url_fn": _stub_group_file_url,
}

# 最近一次按桩口径登记时，签名里有、桩表里没有的执行类参数（这些退回了
# 安全闸桩）。空列表＝表是全的。
EVAL_STUB_FALLBACKS = []


def build_eval_tool_stub_kwargs(agent_mod, register_builtin_fn=None):
    """对照 qq_tools_builtin.register_builtin 当前签名构造「桩口径」的登记参数：
    执行类参数绑固定结果桩，只读开关/辅助参数绑 agent 侧真实函数（同
    build_eval_tool_kwargs）。签名里出现桩表没有的执行类参数时退回安全闸桩
    （循环里这条调用会记成「没做成」），并把参数名记进 EVAL_STUB_FALLBACKS。"""
    global EVAL_STUB_FALLBACKS
    if register_builtin_fn is None:
        import qq_tools_builtin as TB
        register_builtin_fn = TB.register_builtin
    sig_names = [
        p.name for p in inspect.signature(register_builtin_fn).parameters.values()
        if p.name.endswith("_fn")
    ]
    kw = {}
    missing = []
    for name in sig_names:
        if name in EVAL_STUB_TOOL_PARAMS:
            kw[name] = EVAL_STUB_TOOL_PARAMS[name]
        elif name in EVAL_READONLY_TOOL_ATTRS:
            fn = getattr(agent_mod, EVAL_READONLY_TOOL_ATTRS[name], None)
            if fn is not None:
                kw[name] = fn
        else:
            missing.append(name)
            kw[name] = _make_eval_tool_guard(name)
    EVAL_STUB_FALLBACKS = missing
    return kw

