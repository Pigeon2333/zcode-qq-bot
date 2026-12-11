# -*- coding: utf-8 -*-
"""P-3 第三方插件的发送没有旁路——把探针 B_market_sandbox §三的核查结论钉成回归冒烟。

被钉住的结论（派单 P-3）：文字、图片附字、语音附字的所有发送入口（插件 api.send /
api.send_image / api.send_voice 的同进程与沙箱反向两条、agent 侧主动消息 /
MCP 工具 qq_send）最终都汇到 daemon 的发送队列，由 Daemon._send_one 在入口统一过
Daemon._strip_control_marks；真正发给协议端的 send_group_msg / send_private_msg
全 daemon 只有 _send_one 里两处；市场插件没有一个直连协议端。

协议端出口清单（本冒烟头注释自己找全的一遍；运行时 S1 会重新收集并打 INFO 行核对）：
  daemon 连协议端（NapCat/OneBot）只有一条路：OneBot WS 帧。
    qq_daemon.py 里对 WS 客户端的属性调用 `.send_text(` 全文件只有
    Daemon._call_action 里一处——所有 OneBot 动作必经 _call_action。
  _call_action 调用点用到的动作名（send_file 的 upload_* 由 action 变量给出）：
    get_login_info / get_forward_msg / get_msg / upload_private_file /
    upload_group_file（send_file，发文件不涉聊天文字）/ set_online_status /
    set_msg_emoji_like（表情回应，无文字）/ download_file / set_input_status /
    get_record / set_group_whole_ban / set_group_ban / _send_group_notice（群公告，
    管理台与群管用，非聊天消息）/ delete_msg / get_friend_list / get_group_list /
    get_group_member_list / get_group_files_by_folder / get_group_root_files /
    get_group_file_url / send_group_msg / send_private_msg
  其中聊天消息动作 send_group_msg / send_private_msg 全 daemon 只有 _send_one 里
  两处（群/私聊分支）；send_texts/send_image/send_record 只是队列条目的 kind，
  最终都由 _send_one 组段发出。
  scripts/ 其它文件没有第二处协议端动作名：只有 qq_daemon.py 与 mock_onebot.py
  （离线冒烟用的假 NapCat，只收不发）含这两个动作名字面量。

断言分组（对应派单 ①-⑥ 与市场侧那条）：
  S0/S1 静态① 协议端出口（消息类动作字面量、_call_action 动作、WS 帧出口）
        全部落在 Daemon._send_one / _call_action；scripts 其它文件无第二处。
  S2    静态② _send_one 里 _strip_control_marks 调用在两个发送调用点之前，
        清洗后的变量才是发出去的 job["text"]；整条只剩标记时 SEND_MARK_ONLY_DROP 丢弃。
  S3    静态③ api.send / api.send_image / api.send_voice 的同进程实现
        （qq_plugins._api_send*）与沙箱反向执行器（RemotePluginAPI / _DaemonProxy /
        PluginHost._reverse_api / _reverse_daemon）指向同一批 daemon 方法，
        没有第二套实现；daemon send 族直接引用只允许在这几处。
  S5    静态 MCP：qq_mcp_server 的 t_qq_send / t_qq_notify 走 daemon /send 同一入口。
  M1    市场侧静态：market/ 全部插件源码无协议端端口（3001）或 OneBot 动作名
        （send_group_msg / send_private_msg）的直接调用。
  D0    动态③ 同进程 PluginAPI 与沙箱反向处理器落到同一个 daemon 的同一批方法。
  D1    动态④ 经 send_texts（api.send 到达 daemon 的入口）送「插件会发的那种文字」
        （夹一行工具调用行、一句方括号标记话）→ 协议出口收到的都没有、正常文字都在；
        整条只剩标记 → 不产生任何协议发送。
  D2    动态⑤ 图片附字、语音附字同样被清洗（图/语音段照发）。
  D3    动态⑥ agent 侧 DaemonClient.send → POST /send 真路径（一次性 CtlServer +
        真 CtlHandler，读出请求体核对）与 D1 到达的是同一个入口；插件 api.send 经
        DaemonClient 走的也是同一个入口。

隔离与安全：QQBOT_DATA_DIR 指一次性临时目录（目录名带 p3 前缀，跑完删），
不碰生产数据目录；全程不联网；⑥ 的控制端口由系统分配临时回环端口并断言不在
3001/39763/39764/39765；sys.dont_write_bytecode + 环境变量，仓库不留 __pycache__。
用法：
  python BOT_REPORTS/_smoke_plugin_send_path.py
      测仓库工作区（默认；跑器不带参数调用时全部断言照跑）。
  python BOT_REPORTS/_smoke_plugin_send_path.py --scripts <导出>/plugins/qq-bot/scripts --market <导出>/market
      测 git archive 导出的基线副本（钉现状；两组断言不管有没有给参数都全跑）。
"""
import argparse
import ast
import atexit
import itertools
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import threading
import time

_AP = argparse.ArgumentParser(description="P-3 发送路径冒烟")
_AP.add_argument("--scripts", default="", help="被测 scripts 目录（默认仓库内）")
_AP.add_argument("--market", default="", help="被测 market 目录（默认仓库内）")
ARGS = _AP.parse_args()

_HERE = pathlib.Path(__file__).resolve().parent
_REPO = _HERE.parent
SCRIPTS = pathlib.Path(ARGS.scripts).resolve() if ARGS.scripts.strip() \
    else (_REPO / "plugins" / "qq-bot" / "scripts")
MARKET = pathlib.Path(ARGS.market).resolve() if ARGS.market.strip() \
    else (_REPO / "market")

_TMP = tempfile.mkdtemp(prefix="qqbot_p3_iso_")
_HOME = os.path.join(_TMP, "home")
os.makedirs(_HOME, exist_ok=True)
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["USERPROFILE"] = _HOME
os.environ["HOME"] = _HOME
sys.dont_write_bytecode = True
_OLD_ENV = {k: os.environ.get(k) for k in ("QQBOT_DATA_DIR", "USERPROFILE", "HOME")}

sys.path.insert(0, str(SCRIPTS))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 虚构主人号（只存在于临时目录的 app_config.json）
pathlib.Path(_TMP, "app_config.json").write_text(
    json.dumps({"owner_qq": "10001"}), encoding="utf-8")

import qq_bot_agent as A  # noqa: E402
import qq_daemon as D  # noqa: E402
import qq_plugin_proto as PROTO  # noqa: E402
import qq_plugins as P  # noqa: E402


def _cleanup_iso():
    """临时目录收尾（atexit 注册：中途崩掉也不留目录）。agent 的 usage_log
    句柄不关，Windows 下隔离目录删不掉——先关句柄再删（照 _smoke_market_perms）。"""
    _lg = getattr(sys.modules.get("qq_bot_agent"), "_usage_log", None)
    if _lg is not None:
        for _h in list(_lg.handlers):
            try:
                _h.close()
            except Exception:
                pass
            _lg.removeHandler(_h)     # 没有句柄时循环不进，别在循环外引用 _h
    shutil.rmtree(_TMP, ignore_errors=True)


atexit.register(_cleanup_iso)

fails = []
n_pass = 0
LOGS = []


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:220] if extra else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)


def info(name, detail=""):
    print("INFO " + name + ((" | " + str(detail)[:600]) if detail else ""))


# daemon 日志收进内存（照 _smoke_daemonfix 的做法）
D.out = lambda line: LOGS.append(line)

SEND_ACTIONS = {"send_group_msg", "send_private_msg"}
SEND_ACTION_RE = re.compile(r"send_(?:group|private|discuss)_msg")
SEND_FAMILY = {"send", "send_texts", "send_image", "send_record", "send_voice"}
PROD_PORTS = (3001, 39763, 39764, 39765)

# ---------------------------------------------------------------- 语法树工具


def _enclosing(tree):
    """每个节点 → 所在 (类名, 函数名)；模块级与类外为空串。"""
    enc = {}

    def walk(node, cls, fn):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, ast.ClassDef):
                walk(ch, ch.name, fn)
            elif isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(ch, cls, ch.name)
            else:
                enc[ch] = (cls, fn)
                walk(ch, cls, fn)
    walk(tree, "", "")
    return enc


def _const_str(x):
    return x.value if isinstance(x, ast.Constant) and isinstance(x.value, str) \
        else None


def _attr_call(node, name):
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
        and node.func.attr == name


def _daemonish(node):
    """接收者是不是 daemon 对象（形参名 daemon / self.daemon / self._host.daemon）。"""
    if isinstance(node, ast.Name):
        return node.id == "daemon"
    if isinstance(node, ast.Attribute):
        return node.attr == "daemon" or _daemonish(node.value)
    return False


SRC = {}
TREE = {}
for _fname in ("qq_daemon.py", "qq_plugins.py", "qq_plugin_host.py",
               "qq_plugin_proto.py", "qq_mcp_server.py"):
    try:
        _txt = (SCRIPTS / _fname).read_text(encoding="utf-8")
        SRC[_fname] = _txt
        TREE[_fname] = ast.parse(_txt)
    except (OSError, SyntaxError, ValueError) as e:
        SRC[_fname] = ""
        TREE[_fname] = None
ENC = {k: (_enclosing(v) if v is not None else {}) for k, v in TREE.items()}

for _fname in TREE:
    chk("S0 %s 可读且语法树解析成功" % _fname, TREE[_fname] is not None,
        "被测目录=%s" % SCRIPTS)

# ============================================================ S1 静态①
DT = TREE["qq_daemon.py"]
DE = ENC["qq_daemon.py"]
_one = None
if DT is not None:
    # ① 消息动作字面量全 daemon 只出现在 _send_one
    _lit_sites = []
    for _n in ast.walk(DT):
        if isinstance(_n, ast.Constant) and isinstance(_n.value, str) \
                and SEND_ACTION_RE.fullmatch(_n.value):
            _lit_sites.append((_n.value, DE.get(_n, ("?", "?"))))
    _bad = [(v, "%s.%s" % c_f) for v, c_f in _lit_sites
            if c_f != ("Daemon", "_send_one")]
    chk("S1a send_group_msg/send_private_msg 字面量全 daemon 只在 Daemon._send_one",
        bool(_lit_sites) and not _bad,
        "共%d处 坏=%s" % (len(_lit_sites), sorted(set(_bad))))

    # WS 帧出口唯一：.send_text( 调用只在 Daemon._call_action
    _st_sites = [DE.get(_n, ("?", "?")) for _n in ast.walk(DT)
                 if _attr_call(_n, "send_text")]
    chk("S1b WS 帧出口 .send_text( 全文件只在 Daemon._call_action 一处",
        len(_st_sites) == 1 and _st_sites[0] == ("Daemon", "_call_action"),
        sorted(set(_st_sites)))

    # _call_action 动作名收集：消息类动作不允许出现在 _send_one 之外
    _act_sites = {}
    for _n in ast.walk(DT):
        if _attr_call(_n, "_call_action"):
            _acts = set()
            for _a in _n.args:
                _s = _const_str(_a)
                if _s:
                    _acts.add(_s)
                elif isinstance(_a, ast.Constant) and isinstance(_a.value, int):
                    _acts.add(str(_a.value))
            _act_sites.setdefault(DE.get(_n, ("?", "?")), set()).update(_acts)
    info("S1 协议端出口清单（函数 → OneBot 动作名）",
         json.dumps({"%s.%s" % k: sorted(v) for k, v in sorted(_act_sites.items())},
                    ensure_ascii=False))
    _bad2 = [("%s.%s" % k, sorted(v & SEND_ACTIONS)) for k, v in _act_sites.items()
             if (v & SEND_ACTIONS) and k != ("Daemon", "_send_one")]
    chk("S1c _call_action 的消息类动作只从 _send_one 发出", not _bad2, _bad2)

    # scripts/ 其它文件不得出现协议端动作名（mock_onebot.py 是离线假 NapCat，只收不发）
    _others = []
    for _p in sorted(SCRIPTS.rglob("*.py")):
        _rel = _p.relative_to(SCRIPTS).as_posix()
        if _rel in ("qq_daemon.py", "mock_onebot.py") \
                or "__pycache__" in _rel or ".mimosa" in _rel:
            continue
        try:
            _t = ast.parse(_p.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            _others.append(_rel + "（解析失败）")
            continue
        for _n in ast.walk(_t):
            if isinstance(_n, ast.Constant) and isinstance(_n.value, str) \
                    and SEND_ACTION_RE.search(_n.value):
                _others.append("%s: %r" % (_rel, _n.value[:40]))
                break
    chk("S1d scripts/ 其它文件无协议端动作名字面量（mock_onebot 除外）", not _others,
        _others[:4])

    for _cls in ast.walk(DT):
        if isinstance(_cls, ast.ClassDef) and _cls.name == "Daemon":
            for _m in _cls.body:
                if isinstance(_m, ast.FunctionDef) and _m.name == "_send_one":
                    _one = _m
chk("S1e Daemon._send_one 存在", _one is not None)

# ============================================================ S2 静态②
if _one is not None:
    _strip_calls = [_n for _n in ast.walk(_one)
                    if _attr_call(_n, "_strip_control_marks")]
    _arg_ok = bool(_strip_calls) and len(_strip_calls[0].args) == 1 \
        and isinstance(_strip_calls[0].args[0], ast.Subscript) \
        and isinstance(_strip_calls[0].args[0].value, ast.Name) \
        and _strip_calls[0].args[0].value.id == "job"
    chk("S2a _send_one 入口对 job[\"text\"] 调用 _strip_control_marks",
        len(_strip_calls) == 1 and _arg_ok,
        ast.dump(_strip_calls[0].args[0])[:80] if _strip_calls else "无调用")

    _ca_in_one = [_n for _n in ast.walk(_one) if _attr_call(_n, "_call_action")]
    _send_lits = [_n.lineno for _n in ast.walk(_one)
                  if isinstance(_n, ast.Constant) and isinstance(_n.value, str)
                  and SEND_ACTION_RE.fullmatch(_n.value)]
    chk("S2b 清洗调用在 _call_action 与两个动作名调用点之前",
        bool(_strip_calls) and bool(_ca_in_one) and bool(_send_lits)
        and _strip_calls[0].lineno < min(_c.lineno for _c in _ca_in_one)
        and _strip_calls[0].lineno < min(_send_lits),
        "strip=%s call=%s lit=%s" % (
            _strip_calls[0].lineno if _strip_calls else "-",
            min(_c.lineno for _c in _ca_in_one) if _ca_in_one else "-",
            min(_send_lits) if _send_lits else "-"))

    # 清洗后的变量才是发出去的：存在 job["text"] = <含清洗结果变量> 的三元式
    _reassign = []
    for _n in ast.walk(_one):
        if isinstance(_n, ast.Assign):
            for _t in _n.targets:
                if isinstance(_t, ast.Subscript) and isinstance(_t.value, ast.Name) \
                        and _t.value.id == "job" and isinstance(_t.slice, ast.Constant) \
                        and _t.slice.value == "text":
                    _reassign.append(_n)
    _clean_vars = set()
    for _n in ast.walk(_one):
        if isinstance(_n, ast.Assign) and _n.targets \
                and isinstance(_n.targets[0], ast.Name) \
                and _attr_call(_n.value, "_strip_control_marks"):
            _clean_vars.add(_n.targets[0].id)
    _ok3 = False
    for _a in _reassign:
        if isinstance(_a.value, ast.IfExp):
            _names = {_n.id for _n in ast.walk(_a.value) if isinstance(_n, ast.Name)}
            if _names & _clean_vars:
                _ok3 = True
    chk("S2c 发出去的 job[\"text\"] 是清洗结果（None 时置空）", _ok3,
        "重赋值=%d 清洗变量=%s" % (len(_reassign), sorted(_clean_vars)))

    _drop_lit = any(isinstance(_n, ast.Constant) and isinstance(_n.value, str)
                    and "SEND_MARK_ONLY_DROP" in _n.value
                    for _n in ast.walk(_one))
    _returns = [_n for _n in ast.walk(_one)
                if isinstance(_n, ast.Return) and _n.value is None]
    chk("S2d 整条只剩控制标记时丢弃（SEND_MARK_ONLY_DROP + 提前 return）",
        _drop_lit and len(_returns) == 1,
        "drop字面量=%s return数=%d" % (_drop_lit, len(_returns)))

# ============================================================ S3 静态③
PT = TREE["qq_plugins.py"]
PE = ENC["qq_plugins.py"]
if PT is not None:
    _mod_funcs = {n.name: n for n in PT.body if isinstance(n, ast.FunctionDef)}

    def _family_refs(func):
        """函数体内对 daemon 对象的 send 族引用（getattr 常量/变体名 + 属性调用）。"""
        refs = set()
        for _n in ast.walk(func):
            if isinstance(_n, ast.Call) and isinstance(_n.func, ast.Name) \
                    and _n.func.id == "getattr" and _n.args \
                    and _daemonish(_n.args[0]) and len(_n.args) > 1:
                for _c in ast.walk(_n.args[1]):
                    _s = _const_str(_c)
                    if _s in SEND_FAMILY:
                        refs.add(_s)
            elif isinstance(_n, ast.Call) and isinstance(_n.func, ast.Attribute) \
                    and _n.func.attr in SEND_FAMILY and _daemonish(_n.func.value):
                refs.add(_n.func.attr)
        return refs

    chk("S3a 模块级 _api_send/_api_send_image/_api_send_voice 存在",
        all(k in _mod_funcs for k in ("_api_send", "_api_send_image", "_api_send_voice")),
        sorted(k for k in _mod_funcs if k.startswith("_api_")))

    _exp = {"_api_send": {"send", "send_texts"},
            "_api_send_image": {"send_image"},
            "_api_send_voice": {"send_record"}}
    for _fn, _want in _exp.items():
        _got = _family_refs(_mod_funcs[_fn])
        chk("S3b %s 指向的 daemon 方法 = %s（无第二套）" % (_fn, sorted(_want)),
            _got == _want, sorted(_got))

    _all_funcs = []
    for _cls in PT.body:
        if isinstance(_cls, ast.ClassDef):
            for _m in _cls.body:
                if isinstance(_m, ast.FunctionDef):
                    _all_funcs.append((_cls.name, _m.name, _m))
    # daemon send 族直接引用：模块级全部函数 + 全部类方法都扫，允许的只有
    # _api_send*（共享实现本体）与 PluginHost._reverse_daemon（白名单转发）
    _direct = []
    for _fname, _fn in _mod_funcs.items():
        _refs = _family_refs(_fn)
        if _refs:
            _direct.append((("", _fname), _refs))
    for _c, _f, _m in _all_funcs:
        _refs = _family_refs(_m)
        if _refs:
            _direct.append(((_c, _f), _refs))
    _allowed = {("", "_api_send"), ("", "_api_send_image"), ("", "_api_send_voice"),
                ("PluginHost", "_reverse_daemon")}
    _bad3 = ["%s.%s: %s" % (k[0], k[1], sorted(v))
             for k, v in sorted(_direct, key=lambda x: (x[0][0], x[0][1]))
             if k not in _allowed]
    chk("S3c daemon send 族直接引用只在 _api_send* 与 PluginHost._reverse_daemon",
        not _bad3, _bad3[:3])
    _rd = [v for k, v in _direct if k == ("PluginHost", "_reverse_daemon")]
    chk("S3d _reverse_daemon 只按白名单方法名转发（send_voice→send_record 别名）",
        bool(_rd) and _rd[0] <= {"send_record", "send_voice"}, _rd)

    _callers = {k: [] for k in ("_api_send", "_api_send_image", "_api_send_voice")}
    for _c, _f, _m in _all_funcs:
        for _n in ast.walk(_m):
            if isinstance(_n, ast.Call) and isinstance(_n.func, ast.Name) \
                    and _n.func.id in _callers:
                _callers[_n.func.id].append("%s.%s" % (_c, _f))
    _want_callers = {"_api_send": {"PluginAPI.send", "PluginHost._reverse_api"},
                     "_api_send_image": {"PluginAPI.send_image",
                                         "PluginHost._reverse_api"},
                     "_api_send_voice": {"PluginAPI.send_voice",
                                         "PluginHost._reverse_api"}}
    chk("S3e _api_send* 的全部调用点 = PluginAPI.send/send_image/send_voice 与 "
        "PluginHost._reverse_api",
        all(set(v) == _want_callers[k] for k, v in _callers.items()),
        {k: sorted(set(v)) for k, v in _callers.items()})

HT = TREE["qq_plugin_host.py"]
if HT is not None:
    _classes = {n.name: n for n in HT.body if isinstance(n, ast.ClassDef)}
    chk("S3f qq_plugin_host 有 RemotePluginAPI 与 _DaemonProxy",
        {"RemotePluginAPI", "_DaemonProxy"} <= set(_classes), sorted(_classes))
    if {"RemotePluginAPI", "_DaemonProxy"} <= set(_classes):
        _rpa = _classes["RemotePluginAPI"]
        _bad4 = []
        for _m in _rpa.body:
            if not isinstance(_m, ast.FunctionDef):
                continue
            for _n in ast.walk(_m):
                if isinstance(_n, ast.Call) and isinstance(_n.func, ast.Attribute) \
                        and _n.func.attr in SEND_FAMILY and _daemonish(_n.func.value):
                    _bad4.append(("RemotePluginAPI." + _m.name, _n.func.attr))
                if isinstance(_n, ast.Call) and isinstance(_n.func, ast.Name) \
                        and _n.func.id == "getattr" and _n.args \
                        and _daemonish(_n.args[0]):
                    _bad4.append(("RemotePluginAPI." + _m.name, "getattr(daemon)"))
        chk("S3g RemotePluginAPI 没有第二套实现（只做反向 RPC，不直接调 daemon）",
            not _bad4, _bad4[:4])
        for _mname, _rpc_name in (("send", "send"), ("send_image", "send_image"),
                                  ("send_voice", "send_voice")):
            _m = next((m for m in _rpa.body if isinstance(m, ast.FunctionDef)
                       and m.name == _mname), None)
            _calls = list(ast.walk(_m)) if _m else []
            _calls = [n for n in _calls if isinstance(n, ast.Call)]
            _rpcs = [n for n in _calls if _attr_call(n, "_rpc")]
            _names = {_const_str(n.args[0]) for n in _rpcs if n.args}
            chk("S3h RemotePluginAPI.%s 只做 _rpc(%r)，无第二套实现" % (_mname, _rpc_name),
                _m is not None and len(_rpcs) == 1 and _names == {_rpc_name},
                "rpc=%s rpc调用数=%d" % (sorted(_names), len(_rpcs)))
        _rda = _classes["_DaemonProxy"]
        _gattr = next((m for m in _rda.body if isinstance(m, ast.FunctionDef)
                       and m.name == "__getattr__"), None)
        _ga_src = ast.get_source_segment(SRC["qq_plugin_host.py"], _gattr) or "" \
            if _gattr else ""
        chk("S3i _DaemonProxy 只做 daemon.<DAEMON_ALLOW 白名单方法> 的反向转发",
            _gattr is not None and "DAEMON_ALLOW" in _ga_src
            and '"daemon."' in _ga_src)

chk("S3j API_PERMS 的 send/send_image/send_voice 全部映射 message.send",
    all(PROTO.API_PERMS.get(k) == "message.send"
        for k in ("send", "send_image", "send_voice")))
chk("S3k DAEMON_ALLOW 的 send/send_image/send_voice/send_record 全部映射 message.send",
    all(PROTO.DAEMON_ALLOW.get(k) == "message.send"
        for k in ("send", "send_image", "send_voice", "send_record")))

# ============================================================ S5 静态 MCP
MT = TREE["qq_mcp_server.py"]
ME = ENC["qq_mcp_server.py"]
if MT is not None:
    _fnames = set()
    for _n in ast.walk(MT):
        if isinstance(_n, ast.Constant) and _n.value == "/send":
            _fnames.add(ME.get(_n, ("?", "?"))[1])
    chk("S5 MCP 工具 t_qq_send / t_qq_notify 走 daemon /send 同一入口",
        {"t_qq_send", "t_qq_notify"} <= _fnames, sorted(_fnames))

# ============================================================ M1 市场侧
_BAD_M = []
_M_FILES = 0
if MARKET.is_dir():
    for _pdir in sorted(MARKET.iterdir()):
        if not _pdir.is_dir():
            continue
        for _p in sorted(_pdir.rglob("*.py")):
            if "__pycache__" in _p.parts:
                continue
            _rel = _p.relative_to(MARKET).as_posix()
            _M_FILES += 1
            try:
                _t = ast.parse(_p.read_text(encoding="utf-8"))
            except (OSError, SyntaxError, ValueError) as e:
                _BAD_M.append("%s 解析失败 %r" % (_rel, e))
                continue
            for _n in ast.walk(_t):
                if isinstance(_n, ast.Constant):
                    if isinstance(_n.value, int) and not isinstance(_n.value, bool) \
                            and _n.value == 3001:
                        _BAD_M.append("%s:%d 整数 3001" % (_rel, _n.lineno))
                    elif isinstance(_n.value, str) and re.search(
                            r"(?<!\d)3001(?!\d)|send_group_msg|send_private_msg",
                            _n.value, re.I):
                        _BAD_M.append("%s:%d %r" % (_rel, _n.lineno, _n.value[:60]))
                elif isinstance(_n, ast.Attribute) and _n.attr in SEND_ACTIONS:
                    _BAD_M.append("%s:%d 属性 .%s"
                                  % (_rel, getattr(_n, "lineno", 0), _n.attr))
    chk("M1 market/ 全部插件源码（%d 个 .py）无协议端端口 3001 / OneBot 动作名直连"
        % _M_FILES, _M_FILES > 0 and not _BAD_M, _BAD_M[:4])
else:
    chk("M1 market/ 目录存在", False, str(MARKET))

# ============================================================ 动态夹具
ACTS = []
_MID_SEQ = itertools.count(1)   # 桩回执的 message_id 必须唯一：_mem_push 按
                               # message_id 去重，重号会让后发的附字入不了史


def _rec_action(action, params, timeout=None):
    ACTS.append((action, params))
    return {"message_id": "mid%d" % next(_MID_SEQ)}


def _mk_daemon():
    """离线 daemon 实例（照 _smoke_daemonfix 的 fresh 写法）：不连 WS、
    控制端口 0（不起服务）、拟人节奏关、打字指示关、协议出口换记录桩。"""
    d = D.Daemon(ws_url="", token="", cfg={"typing_delay_ms": [0, 0]}, ctl_port=0)
    d.login = {"user_id": "10000", "nickname": "测试号"}
    d._reply_config = lambda: {"risk_human_pace": False}
    d._private_config = lambda: {"typing_enabled": False}
    d._call_action = _rec_action
    return d


def _wait_for(lst, n, timeout=15):
    dl = time.monotonic() + timeout
    while time.monotonic() < dl and len(lst) < n:
        time.sleep(0.02)
    return len(lst)


def _text_of(params):
    segs = (params or {}).get("message") or []
    return "".join(str((s.get("data") or {}).get("text") or "")
                   for s in segs if s.get("type") == "text")


# ============================================================ D0 动态③
class _RecDaemon:
    """记录型假 daemon：只登记方法名（证明两条路径都落到同一批方法）。"""

    def __init__(self):
        self.calls = []

    def _rec(self, name, *a, **k):
        self.calls.append(name)
        return {"ok": True}

    def send(self, *a, **k):
        return self._rec("send", *a, **k)

    def send_image(self, *a, **k):
        return self._rec("send_image", *a, **k)

    def send_record(self, *a, **k):
        return self._rec("send_record", *a, **k)


_logs3 = []
fd = _RecDaemon()
host = P.PluginHost(log_fn=_logs3.append)
host.daemon = fd
_pp3 = {"declared": True, "enforced": ["message.send"]}
host._sb_list = [{"name": "p3_sbx"}]
host._pp["p3_sbx"] = dict(_pp3)


class _FakeSb:
    def __init__(self):
        self.h = {}

    def register_reverse(self, name, fn):
        self.h[name] = fn


sb = _FakeSb()
host._register_reverse_handlers(sb)

api = P.PluginAPI(host, "p3_sbx", perms=dict(_pp3))
api.send("group", "g1", "同进程文字")
api.send_image("group", "g1", "x.png", caption="同进程图")
api.send_voice("group", "g1", "x.mp3", text="同进程语音")

_VARGS = {"chat_type": "group", "chat_id": "g1", "file_path": "x.mp3"}
for _meth, _args in (
        ("send", {"chat_type": "group", "chat_id": "g1", "texts": ["反向文字"]}),
        ("daemon.send", {"chat_type": "group", "chat_id": "g1", "texts": ["反向d文字"]}),
        ("send_image", {"chat_type": "group", "chat_id": "g1", "file_path": "x.png",
                        "caption": "反向图"}),
        ("daemon.send_image", {"chat_type": "group", "chat_id": "g1",
                               "file_path": "x.png", "caption": "反向d图"}),
        ("send_voice", dict(_VARGS, text="反向语音")),
        ("daemon.send_voice", dict(_VARGS, text="反向d语音")),
        ("daemon.send_record", dict(_VARGS, text="反向d记录"))):
    sb.h[_meth](p="p3_sbx", a=_args)

_expect = ["send", "send_image", "send_record",
           "send", "send", "send_image", "send_image",
           "send_record", "send_record", "send_record"]
chk("D0 同进程 PluginAPI 与沙箱反向（api.* 与 daemon.*）落到同一 daemon 的同一批方法",
    fd.calls == _expect, fd.calls)

# ============================================================ D1 动态④
d = _mk_daemon()
TXT_MAIN = ("今日B站更新：新版PV\n[TOOL] web_search {\"q\":\"bili\"}\n"
            "[SPLIT]先这样吧\n记得三连")
del ACTS[:]
d.send_texts("group", "555001", [TXT_MAIN])
_wait_for(ACTS, 1)
chk("D1a 经 send_texts（api.send 到达 daemon 的入口）发送走协议出口 send_group_msg",
    len(ACTS) == 1 and ACTS[0][0] == "send_group_msg",
    ACTS[0][0] if ACTS else "无动作")
_out1 = _text_of(ACTS[0][1]) if ACTS else ""
chk("D1b 正常文字都还在", "今日B站更新：新版PV" in _out1 and "先这样吧" in _out1
    and "记得三连" in _out1, repr(_out1))
chk("D1c 工具调用行与方括号标记都没有",
    "web_search" not in _out1 and "[TOOL]" not in _out1 and "SPLIT" not in _out1
    and "{" not in _out1 and "q" not in _out1, repr(_out1))

del LOGS[:]
del ACTS[:]
d.send_texts("group", "555001", ["[TOOL] web_search {\"q\":\"x\"}"])
time.sleep(1.5)
_drop = [l for l in LOGS if "SEND_MARK_ONLY_DROP" in l]
chk("D1d 整条只剩控制标记：不产生任何协议发送（SEND_MARK_ONLY_DROP 丢弃）",
    not ACTS and bool(_drop), (ACTS[:1], _drop[:1]))

# ============================================================ D2 动态⑤
IMG = pathlib.Path(_TMP) / "cache" / "images" / "p3.jpg"
IMG.parent.mkdir(parents=True, exist_ok=True)
IMG.write_bytes(b"\x89PNG\r\n\x1a\np3")
del ACTS[:]
d.send_image("group", "555001", str(IMG), caption="看这张 [TOOL] web_search {\"q\":\"x\"} 图")
_wait_for(ACTS, 1)
_segs = (ACTS[0][1].get("message") or []) if ACTS else []
_out5 = _text_of(ACTS[0][1]) if ACTS else ""
chk("D2a 图片段照发（清洗不丢图）",
    len(ACTS) == 1 and ACTS[0][0] == "send_group_msg"
    and any(s.get("type") == "image" for s in _segs),
    ACTS[0][0] if ACTS else "无动作")
chk("D2b 图片附字清洗：正常字在、工具行不在",
    "看这张" in _out5 and "图" in _out5 and "web_search" not in _out5
    and "[TOOL]" not in _out5 and "{" not in _out5, repr(_out5))

REC = pathlib.Path(_TMP) / "cache" / "tts" / "p3.mp3"
REC.parent.mkdir(parents=True, exist_ok=True)
REC.write_bytes(b"ID3p3")
del ACTS[:]
d.send_record("group", "555001", str(REC),
              text="语音好了 [MCP] qq_send {\"t\":\"hi\"} 请收下")
_wait_for(ACTS, 1)
_segs = (ACTS[0][1].get("message") or []) if ACTS else []
chk("D2c 语音段照发、附字不进协议消息（record 段无 text 段）",
    len(ACTS) == 1 and ACTS[0][0] == "send_group_msg"
    and any(s.get("type") == "record" for s in _segs)
    and not any(s.get("type") == "text" for s in _segs),
    ACTS[0][0] if ACTS else "无动作")
_bot_texts = [str(e.get("text") or "") for _dq in d.mem_history.values()
              for e in _dq if e.get("is_bot")]
chk("D2d 语音附字被清洗后才进会话历史",
    any("语音好了" in t and "请收下" in t for t in _bot_texts)
    and not any(("MCP" in t or "qq_send" in t) for t in _bot_texts),
    _bot_texts[-2:])

# ============================================================ D3 动态⑥
REQ = []
ACTS2 = []


class _SpyHandler(D.CtlHandler):
    """真 CtlHandler 子类：读请求体时留一份（路径 + 解析后的 JSON）。"""

    def _body(self):
        b = super()._body()
        REQ.append((self.command, self.path, b))
        return b


def _rec_action2(action, params, timeout=None):
    ACTS2.append((action, params))
    return {"message_id": "m%d" % next(_MID_SEQ)}


d2 = _mk_daemon()
d2._call_action = _rec_action2
_TOK = "p3-smoke-token"
d2.ctl_token = _TOK
srv = None
try:
    srv = D.CtlServer(("127.0.0.1", 0), _SpyHandler)
    srv.daemon = d2
    _port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.2)
    chk("D3a 一次性控制端口由系统分配、不在禁连清单（3001/39763/39764/39765）",
        _port > 0 and _port not in PROD_PORTS, _port)

    client = A.DaemonClient(_port, _TOK)
    TXT6 = "图画好了 [MCP] x.y {\"a\":1} 拿去"
    del ACTS2[:]
    del REQ[:]
    r6 = client.send("group", "555002", [TXT6])
    _wait_for(ACTS2, 1)
    chk("D3b 请求体：POST /send，chat_type/chat_id/texts 与 client.send 传参一致",
        len(REQ) == 1 and REQ[0][0] == "POST" and REQ[0][1] == "/send"
        and REQ[0][2] == {"chat_type": "group", "chat_id": "555002", "texts": [TXT6]},
        (REQ[0][0], REQ[0][1]) if REQ else "无请求")
    _out6 = _text_of(ACTS2[0][1]) if ACTS2 else ""
    chk("D3c agent 侧真路径到达同一入口、同样被清洗（返回 ok 且协议出口 send_group_msg）",
        isinstance(r6, dict) and r6.get("ok") is True and len(ACTS2) == 1
        and ACTS2[0][0] == "send_group_msg" and _out6 == "图画好了 拿去",
        (r6.get("ok") if isinstance(r6, dict) else r6, repr(_out6)))

    # 插件 api.send 也经 DaemonClient 走同一个 HTTP 入口
    host2 = P.PluginHost(log_fn=lambda m: None)
    host2.daemon = client
    api2 = P.PluginAPI(host2, "p3_http",
                       perms={"declared": True, "enforced": ["message.send"]})
    TXT7 = "插件文本 [TOOL] web_search {\"q\":\"z\"} 结尾"
    del ACTS2[:]
    del REQ[:]
    api2.send("group", "555002", [TXT7])
    _wait_for(ACTS2, 1)
    chk("D3d 插件 api.send → DaemonClient → POST /send（与 agent 同一个 HTTP 入口）",
        len(REQ) == 1 and REQ[0][0] == "POST" and REQ[0][1] == "/send"
        and REQ[0][2].get("texts") == [TXT7],
        (REQ[0][0], REQ[0][1]) if REQ else "无请求")
    _out7 = _text_of(ACTS2[0][1]) if ACTS2 else ""
    chk("D3e 插件文本同样在 _send_one 被清洗",
        len(ACTS2) == 1 and "插件文本" in _out7 and "结尾" in _out7
        and "web_search" not in _out7 and "{" not in _out7, repr(_out7))
finally:
    if srv is not None:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass

# ============================================================ 收尾
_cleanup_iso()
for k, v in _OLD_ENV.items():
    if v is None:
        os.environ.pop(k, None)
    else:
        os.environ[k] = v
print("汇总：%d 项失败 / %d 项通过" % (len(fails), n_pass))
sys.exit(1 if fails else 0)
