# -*- coding: utf-8 -*-
"""随包市场 11 插件权限声明冒烟（MP-1；离线：不联网、不碰生产数据目录、不发消息）。

覆盖（派单 market_perms 之二）：
  A 清单合法性：11 个 market/<name>/manifest.json 都带 permissions 字段；
    parse_permissions 结果 invalid=False、unknown 为空；每个 id 都在 PERM_TABLE；
    版本号 = 派单定的新补丁号；强制/仅告知分区与底稿 5.12 表逐条一致（防多写）。
  B 静态比对：ast 扫每个插件 plugin.py / engine.py / svc_server.py（如有），
    按 register 的形参名 + 模块级别名收集 api.<方法> 调用；方法名→受强制 id 的
    映射以 qq_plugins.py 里 _guard 的调用点为准（自校验与 _METHOD_PERM 一致）；
    断言「实际调用的受强制方法对应的 id」⊆ 声明；api._host 与 daemon. 直用打印
    出来供人工核对，出现 .send(/.send_image(/.send_record( 时要求 message.send。
  C 动态加载：11 个插件复制进临时用户插件目录、plugins_state.json 全部启用、
    四个内置停用 → 真 PluginHost.load_all() 无 LOAD_FAIL/PERM_DENY/PERM_UNKNOWN；
    记录型假 daemon 跑 run_ticks(None)、inject_all(group/private)、
    on_message_all、observe_all；注册的每个 route 处理器以 {} 最小参数直调；
    http.client.HTTP(S)Connection 换成记录并抛错的桩（顺带记录被调域名佐证
    network 声明）；call_glm_with_fallback / search_web 打桩。
    断言全程日志与异常里没有 PluginPermissionError / PERM_DENY。
  D 零变化：四个内置插件的声明与既有 _smoke_plugin_perms.py §7 的结论一致
    （声明表逐项相等 + 引用方法 ⊆ 声明 ∪ 隐含允许）。

隔离：import 被测模块之前把 QQBOT_DATA_DIR、USERPROFILE、HOME 都指到一次性
临时目录（bili_scroll 的状态文件写死 expanduser("~")/.zcode-qq-bot，不改
USERPROFILE/HOME 真跑 tick 会碰生产目录，绝对不允许）；qq_bot_agent 先在隔离
环境实测 import 无副作用（不起线程、不联网、只写临时目录内文件）后按真模块
加载，仅打桩 call_glm_with_fallback / search_web。跑完删临时目录并恢复环境变量。
网络全程打桩绝不出去。含中文输出不截断。

用法：python BOT_REPORTS/_smoke_market_perms.py
"""
import contextlib
import ast
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time

_TMP = tempfile.mkdtemp(prefix="qqbot_mkt_iso_")
_HOME = os.path.join(_TMP, "home")
os.makedirs(_HOME, exist_ok=True)
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["USERPROFILE"] = _HOME
os.environ["HOME"] = _HOME
# 不在仓库目录留 __pycache__：环境变量 PYTHONDONTWRITEBYTECODE 只在解释器启动时
# 生效，进程内再设是空操作（独立审查 2026-12-06 指出）；管用的是这个属性
sys.dont_write_bytecode = True
_OLD_ENV = {k: os.environ.get(k) for k in ("QQBOT_DATA_DIR", "USERPROFILE", "HOME")}

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
MARKET = ROOT / "market"
sys.path.insert(0, str(SCRIPTS))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 虚构主人号（假号：bili_scroll 判「主人指令」、宿主 owner 采集都用它）
(pathlib.Path(_TMP) / "app_config.json").write_text(
    json.dumps({"owner_qq": "10001"}), encoding="utf-8")

import qq_plugins as P  # noqa: E402

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:200] if extra else ""))
    if not cond:
        fails.append(name)


_MISSING = object()


@contextlib.contextmanager
def patched(obj, **names):
    old = {k: getattr(obj, k, _MISSING) for k in names}
    for k, v in names.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is _MISSING:
                try:
                    delattr(obj, k)
                except AttributeError:
                    pass
            else:
                setattr(obj, k, v)


# 派单定的 11 个插件：新补丁版本号 + 应声明权限（底稿 5.12 汇总表）
EXPECT = {
    "hot_brief":      {"version": "1.5.2", "enforced": ["hooks.tick", "http.route", "context.inject"],
                       "advisory": ["network", "model.call", "files.write"]},
    "style_learn":    {"version": "1.0.3", "enforced": ["hooks.tick", "hooks.message", "context.inject", "http.route", "persona.read"],
                       "advisory": ["model.call", "history.read"]},
    "qq_daily_word":  {"version": "1.0.3", "enforced": ["hooks.tick", "context.inject"],
                       "advisory": ["network", "files.write"]},
    "humanizer_zh":   {"version": "1.0.1", "enforced": ["context.inject"],
                       "advisory": []},
    "bili_scroll":    {"version": "1.3.1", "enforced": ["hooks.tick", "hooks.message", "context.inject", "message.send"],
                       "advisory": ["network", "model.call", "history.read", "files.write"]},
    "qq_chat_import": {"version": "1.1.1", "enforced": [], "advisory": []},
    "wx_chat_import": {"version": "1.1.1", "enforced": [], "advisory": []},
    "lark_bridge":    {"version": "1.1.3", "enforced": ["hooks.tick", "hooks.message", "message.send"],
                       "advisory": ["network", "files.write"]},
    "group_checkin":  {"version": "1.0.1", "enforced": ["hooks.message", "http.route"],
                       "advisory": []},
    "sing_svc":       {"version": "1.0.2", "enforced": ["hooks.message", "http.route", "message.send", "voice.read"],
                       "advisory": ["network", "files.write"]},
    "bili_sub":       {"version": "1.1.1", "enforced": ["hooks.tick", "http.route", "message.send"],
                       "advisory": ["network", "files.write"]},
}
NAMES = list(EXPECT)

# ============================================================ A 清单合法性
mfs = {}
for name in NAMES:
    mf_path = MARKET / name / "manifest.json"
    if not mf_path.is_file():
        chk("A0 %s/manifest.json 存在" % name, False, "缺文件")
        continue
    try:
        mf = json.loads(mf_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        chk("A0 %s/manifest.json 可解析" % name, False, repr(e))
        continue
    mfs[name] = mf
    chk("A1 %s 带 permissions 字段" % name, "permissions" in mf,
        "缺 permissions（旧包）" if "permissions" not in mf else "")
    pp = P.parse_permissions(mf)
    chk("A2 %s parse_permissions：invalid=False、unknown 空" % name,
        pp["declared"] is True and pp["invalid"] is False and not pp["unknown"], dict(pp))
    all_ids = list(pp["enforced"]) + list(pp["advisory"])
    chk("A3 %s 每个 id 都在 PERM_TABLE" % name,
        all(pid in P.PERM_TABLE for pid in all_ids), all_ids)
    exp = EXPECT[name]
    chk("A4 %s 版本升到 %s" % (name, exp["version"]),
        str(mf.get("version")) == exp["version"], mf.get("version"))
    chk("A5 %s 声明与派单表一致（enforced=%s advisory=%s）"
        % (name, exp["enforced"], exp["advisory"]),
        list(pp["enforced"]) == exp["enforced"]
        and list(pp["advisory"]) == exp["advisory"],
        {"enforced": list(pp["enforced"]), "advisory": list(pp["advisory"])})

# ============================================================ B 静态比对
# 方法名→受强制 id 的映射以 qq_plugins.py 里 _guard 的调用点为准：
gp_src = (SCRIPTS / "qq_plugins.py").read_text(encoding="utf-8")
guard_calls = re.findall(r'self\._guard\("([a-z_]+)"\)', gp_src)
guard_ok = (set(guard_calls) == set(P._METHOD_PERM)
            and all(P._METHOD_PERM[m] for m in guard_calls))
chk("B0 _guard 调用点方法集与 _METHOD_PERM 一致（映射以 _guard 为准）", guard_ok,
    {"guard_methods": sorted(set(guard_calls)),
     "table_methods": sorted(P._METHOD_PERM)})

ENFORCED_BY_METHOD = dict(P._METHOD_PERM)   # 方法名 → 受强制 id（以 _guard 调用点为准）


def scan_api_surface(py_path):
    """ast 扫一个 .py：register 形参名 + 其别名（含 global 赋值）→
    api.<方法> 调用集、api._host 直用集。无 register 的文件返回 None。"""
    tree = ast.parse(py_path.read_text(encoding="utf-8"))
    reg = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "register":
            reg = node
            break
    if reg is None or not reg.args.args:
        return None
    param = reg.args.args[0].arg
    api_names = {param}
    # 别名：任何把 param（或别名）赋给别的名字的语句（_api = api、global _api …）
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if isinstance(node.value, ast.Name) and node.value.id in api_names:
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        api_names.add(t.id)
    methods, host_uses = set(), set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        v = node.func.value
        if isinstance(v, ast.Name) and v.id in api_names:
            methods.add(node.func.attr)
        elif isinstance(v, ast.Attribute) and v.attr == "_host" \
                and isinstance(v.value, ast.Name) and v.value.id in api_names:
            host_uses.add(node.func.attr)   # api._host.<x>(...) 直用
    return methods, host_uses


DAEMON_SENDERS = ("send", "send_image", "send_record")
for name in NAMES:
    pdir = MARKET / name
    if not pdir.is_dir():
        continue
    files = [p for p in sorted(pdir.glob("*.py"))
             if p.name in ("plugin.py", "engine.py", "svc_server.py")]
    used_enforced, host_uses_all, scanned = set(), [], []
    for f in files:
        r = scan_api_surface(f)
        if r is not None:
            methods, host_uses = r
            used_enforced |= {m for m in methods if m in ENFORCED_BY_METHOD}
            for m in methods:
                if m not in ENFORCED_BY_METHOD and m not in P.IMPLIED_METHODS:
                    # 非受强制也非隐含的 api 方法（词表扩张时要回来看）
                    host_uses.append("api.%s(" % m)
            host_uses_all += ["%s: api._host.%s(" % (f.name, x) for x in host_uses]
            scanned.append("%s(register)" % f.name)
    # 声明集合取 manifest 实际声明（A5 已另行钉住它 == 派单表）
    mf_now = mfs.get(name)
    pp_now = P.parse_permissions(mf_now) if isinstance(mf_now, dict) else \
        {"declared": False, "enforced": (), "advisory": (), "unknown": (),
         "invalid": False}
    declared_enf = set(pp_now["enforced"])
    # P-2a：api.search_web / api.call_model 的 pid（network / model.call）在
    # PERM_TABLE 里是仅告知，声明落 advisory；_guard 的语义是「advisory 也
    # 算声明了」（同进程与沙箱同判），所以这里按 enforced∪advisory 收
    declared_all = declared_enf | set(pp_now["advisory"])
    missing = {m: ENFORCED_BY_METHOD[m] for m in used_enforced
               if ENFORCED_BY_METHOD[m] not in declared_all}
    chk("B1 %s 实际调用的受强制方法 id ⊆ 声明（扫 %s；advisory 也算声明，"
        "与 _guard 语义一致）"
        % (name, ",".join(scanned) or "-"), not missing,
        missing or sorted(used_enforced))
    # daemon / _host 直用（guard 管不到的路径，打印供人工核对）
    daemon_calls = []
    for f in files:
        src = f.read_text(encoding="utf-8")
        for m in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*|[Dd]aemon[A-Za-z0-9_]*)"
                             r"\.(send|send_image|send_record)\s*\(", src):
            recv = m.group(1)
            if "daemon" in recv.lower() or recv.startswith("_D"):
                daemon_calls.append("%s: %s.%s(" % (f.name, recv, m.group(2)))
        # getattr(daemon, "send") / getattr(daemon, "send", None) 这种形态（兼容回退
        # 分支里常见）也要认
        for m in re.finditer(r"getattr\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*"
                             r"[\"'](send|send_image|send_record)[\"'](?:\s*,[^)]*)?\)",
                             src):
            if "daemon" in m.group(1).lower():
                daemon_calls.append("%s: getattr(%s, %s)" % (f.name, m.group(1), m.group(2)))
    need_ms = bool(daemon_calls)
    if need_ms:
        chk("B2 %s 直用 daemon 发送（%s）→ 声明里有 message.send"
            % (name, "; ".join(daemon_calls)),
            "message.send" in declared_enf)
    else:
        print("INFO B2 %s 无 daemon 直调发送" % name)
    if host_uses_all:
        print("INFO B3 %s api._host 直用：%s" % (name, "; ".join(host_uses_all)))

# 全部 daemon./api._host 直用清单（人工核对用）
print("INFO B4 各插件 daemon 直调汇总（guard 外路径，靠 message.send 如实声明）：")
for name in NAMES:
    pdir = MARKET / name
    if not pdir.is_dir():
        continue
    for f in sorted(pdir.glob("*.py")):
        if f.name not in ("plugin.py", "engine.py", "svc_server.py"):
            continue
        src = f.read_text(encoding="utf-8")
        for m in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*?)\.((?:send|send_image|"
                             r"send_record|group_names|set_msg_reaction|get_voice_file|"
                             r"set_qq_status|set_typing))\s*\(", src):
            recv = m.group(1)
            if "daemon" in recv.lower() or recv in ("_DAEMON", "daemon"):
                print("INFO B4   %s/%s: %s.%s(" % (name, f.name, recv, m.group(2)))
        for m in re.finditer(r"getattr\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*"
                             r"[\"'](send|send_image|send_record|group_names|set_msg_reaction|"
                             r"get_voice_file|set_qq_status|set_typing)[\"'](?:\s*,[^)]*)?\)",
                             src):
            if "daemon" in m.group(1).lower():
                print("INFO B4   %s/%s: getattr(%s, %s)" % (name, f.name, m.group(1), m.group(2)))

# ============================================================ C 动态加载
import http.client  # noqa: E402
import qq_bot_agent as A  # noqa: E402  （隔离 import 已实测无副作用）

NET_HOSTS = []


class _NoNetConn:
    """记录并抛错的 http.client 连接桩（绝不出网）。"""

    def __init__(self, host, port=None, timeout=None, **kw):
        NET_HOSTS.append(str(host))

    def request(self, *a, **kw):
        raise OSError("stub-network %s" % (NET_HOSTS[-1] if NET_HOSTS else "?"))

    def getresponse(self):
        raise OSError("stub-network")

    def close(self):
        pass


class _FakeDaemon:
    """记录型假 daemon（形态照 DaemonClient 的方法面）。"""

    def __init__(self):
        self.calls = []

    def _rec(self, method, *a, **kw):
        self.calls.append((method,) + tuple(str(x)[:30] for x in a))
        return {"ok": True}

    def send(self, *a, **kw):
        return self._rec("send", *a, **kw)

    def send_image(self, *a, **kw):
        return self._rec("send_image", *a, **kw)

    def send_record(self, *a, **kw):
        return self._rec("send_record", *a, **kw)

    def set_msg_reaction(self, *a, **kw):
        return self._rec("set_msg_reaction", *a, **kw)

    def get_voice_file(self, *a, **kw):
        return self._rec("get_voice_file", *a, **kw)

    def set_qq_status(self, *a, **kw):
        return self._rec("set_qq_status", *a, **kw)

    def set_typing(self, *a, **kw):
        return self._rec("set_typing", *a, **kw)

    def group_names(self, *a, **kw):
        return self._rec("group_names", *a, **kw) or {}


UDIR = pathlib.Path(P.USER_DIR)
UDIR.mkdir(parents=True, exist_ok=True)
for name in NAMES:
    src = MARKET / name
    dst = UDIR / name
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    if src.is_dir():
        shutil.copytree(src, dst,
                        ignore=shutil.ignore_patterns("__pycache__"))

# 四个内置停用（本冒烟只跑市场 11 个；内置由既有 _smoke_plugin_perms 管）
state = {"enabled": {n: True for n in NAMES},
         "settings": {}}
for b in ("weather", "qq_status", "member_profiles", "env_pulse"):
    state["enabled"][b] = False
(pathlib.Path(P.STATE_PATH)).write_text(
    json.dumps(state, ensure_ascii=False), encoding="utf-8")

logs = []
daemon = _FakeDaemon()
with patched(A, call_glm_with_fallback=lambda msgs, s, **k: (None, ""),
             search_web=lambda q, **k: ("", "")), \
     patched(http.client, HTTPConnection=_NoNetConn,
             HTTPSConnection=_NoNetConn):
    host = P.PluginHost(log_fn=logs.append)
    # D5 起四个市场插件标了 sandbox，不置 process_only 这里会拉起真宿主（沙箱拨异步加载、宿主握着隔离目录里的日志文件删不掉临时目录）；本冒烟要的是同进程同步加载
    host.process_only = True
    host.daemon = daemon
    host.load_all()
    bad = [l for l in logs if "PLUGIN_LOAD_FAIL" in l or "PLUGIN_PERM_DENY" in l
           or "PLUGIN_PERM_UNKNOWN" in l]
    chk("C1 11 个插件 load_all：无 LOAD_FAIL / PERM_DENY / PERM_UNKNOWN", not bad, bad)
    missing = [n for n in NAMES if n not in host._loaded_names]
    chk("C2 11 个插件全部加载成功", not missing, missing or host._loaded_names)

    def no_bad_logs(tag, *words):
        hits = [l for l in logs if any(w in l for w in words)]
        chk(tag, not hits, hits[:4])

    host.run_ticks(None)
    no_bad_logs("C3 run_ticks：无 TICK_FAIL / PERM_DENY",
                "PLUGIN_TICK_FAIL", "PLUGIN_PERM_DENY")
    host.inject_all("group", "555001", sender_id=None)
    no_bad_logs("C4a 群聊注入：无 INJECT_FAIL / PERM_DENY",
                "PLUGIN_INJECT_FAIL", "PLUGIN_PERM_DENY")
    host.inject_all("private", "10001", sender_id="10001", sender_name="测试")
    no_bad_logs("C4b 主人私聊注入：无 INJECT_FAIL / PERM_DENY",
                "PLUGIN_INJECT_FAIL", "PLUGIN_PERM_DENY")
    msg = {"chat_type": "group", "chat_id": "555001", "sender_id": "555001",
           "sender_name": "甲", "text": "签到", "ts": 0, "seq": 1, "triggered": True}
    host.on_message_all(msg)
    no_bad_logs("C5a on_message 广播：无 ONMSG_FAIL / PERM_DENY",
                "PLUGIN_ONMSG_FAIL", "PLUGIN_PERM_DENY")
    host.observe_all(dict(msg, text="今天天气不错"))
    no_bad_logs("C5b observe 广播：无 OBSERVE_FAIL / PERM_DENY",
                "PLUGIN_OBSERVE_FAIL", "PLUGIN_PERM_DENY")

    # route 处理器最小参数直调（异常分类记录；只有权限错误才算失败）
    route_errs, perm_errs = [], []
    n_routes = 0
    for pname in sorted(host.routes):
        for rname, fn in host.routes[pname].items():
            n_routes += 1
            try:
                fn({})
            except P.PluginPermissionError as e:
                perm_errs.append("%s/%s: %s" % (pname, rname, e))
            except Exception as e:
                route_errs.append("%s/%s: %r" % (pname, rname, e))
    chk("C6 route 直调 %d 个：无 PluginPermissionError" % n_routes,
        not perm_errs, perm_errs)
    if route_errs:
        print("INFO C6 直调非权限异常（网络桩/参数不足，逐条供核对）：")
        for l in route_errs:
            print("INFO C6   " + l)
    # P-2a：hot_brief 1.5.2 起定时回调与 refresh_now 只起后台任务——撤网络桩
    # （退出 with）之前等它的后台线程跑完，免得线程在桩撤掉后碰真网络
    _hb = sys.modules.get("qqplugin_hot_brief")
    if _hb is not None and getattr(_hb, "_JOB", None) is not None:
        _deadline = time.time() + 30
        while _hb._JOB.get("running") and time.time() < _deadline:
            time.sleep(0.1)
        print("INFO C6b hot_brief 后台任务已收尾（running=%s，last=%s）"
              % (_hb._JOB.get("running"), _hb._JOB.get("last")))
    no_bad_logs("C7 全程日志无 PERM_DENY / PluginPermissionError",
                "PLUGIN_PERM_DENY", "PluginPermissionError")

# 网络桩记录到的域名（佐证 network 声明）。以前这里是一条恒真的断言（独立审查
# 2026-12-06 指出）；现在真核两件事：确实拦到了请求，且每个被拦的主机名都在某个
# 插件的源码里字面出现过——桩只可能拦到插件代码自己要连的主机
_hosts = sorted(set(NET_HOSTS))
_src_all = [f.read_text(encoding="utf-8") for _n in NAMES for f in sorted((MARKET / _n).glob("*.py"))
            if f.name in ("plugin.py", "engine.py", "svc_server.py")] if MARKET else []
_stray = [h for h in _hosts if not any(h in s for s in _src_all)]
chk("C8 网络桩：拦到了请求，且被拦主机都在插件源码里出现过",
    bool(_hosts) and not _stray and all(h.strip() == h and h for h in _hosts),
    "被拦=%s 源码里找不到的=%s" % (_hosts, _stray))
print("INFO C8 被拦域名 = %s" % _hosts)
print("INFO C8 假 daemon 收到的调用 = %s" % daemon.calls)

# 没能动态触达的调用（线程回调 / 需特定触发条件），逐条列明，靠 B 静态兜底：
print("INFO C9 未动态触达的调用清单（结构上不可达/需特定条件；静态比对 B 已覆盖）：")
for line in (
    "bili_scroll: tick 分享链 _share/_compose_share_text/_pick（需 share_enabled "
    "开+登录+模型返回）；_hot_lines 线程（需消息含B站热词）；_resolve_b23/_video_card "
    "（需消息带 B 站链接）；qq_bilibili.send_insite_dm（需登录）",
    "bili_sub: _poll_worker 线程（需已有订阅+水位）；_api_send_text 的 daemon 兼容"
    "回退分支（需 api.send 缺 AttributeError）；_dl_img/send_image（需动态带图）",
    "lark_bridge: start_ws_bridge 的 ws handler 与 _DAEMON.send（需 lark-oapi SDK+"
    "飞书配置）；_try_send（需桥配置+群消息命中）",
    "sing_svc: _do_convert 全链（需引用语音消息触发）；engine_start/setup_run/"
    "model_import 的下载与子进程（需整合包/模型包）",
    "hot_brief: _refine 的模型调用（需热榜抓取成功）；_search_text 的 search_web"
    "（需配置关键词）",
    "style_learn: _distill 模型蒸馏线程（需样本攒到 learn_min）",
    "qq_chat_import/wx_chat_import: engine 的全部功能函数（运行时仅宿主端点调用，"
    "插件侧无入口）",
):
    print("INFO C9   " + line)

# ============================================================ D 零变化（内置四插件）
EXPECT_BUILTIN = {
    "weather": (["context.inject"], ["network"]),
    "qq_status": (["http.route", "hooks.tick", "presence.set"], ["files.write"]),
    "member_profiles": (["hooks.tick", "context.inject"],
                        ["model.call", "history.read", "files.write"]),
    "env_pulse": (["context.inject"], ["system.read"]),
}
for bname, (enf, adv) in EXPECT_BUILTIN.items():
    mf = json.loads((SCRIPTS / "plugins" / bname / "manifest.json")
                    .read_text(encoding="utf-8"))
    ppb = P.parse_permissions(mf)
    chk("D1 内置 %s 声明与既有结论一致" % bname,
        list(ppb["enforced"]) == enf and list(ppb["advisory"]) == adv, dict(ppb))
    src = (SCRIPTS / "plugins" / bname / "plugin.py").read_text(encoding="utf-8")
    used = set(re.findall(r"\b(?:api|_API)\.([a-z_][a-z0-9_]*)\s*\(", src))
    allowed = set(P.IMPLIED_METHODS)
    for pid in list(ppb["enforced"]) + list(ppb["advisory"]):
        allowed |= set(P.PERM_TABLE[pid]["methods"])
    # WP-16：六个新接口不在 PERM_TABLE[权限]["methods"] 里，按 _EXTRA_METHOD_PERM
    # 反查（值是 None＝不用声明；否则声明的强制或仅告知权限里有它就允许）——
    # 与 _smoke_plugin_perms 第 7b 节同一套。内置插件迁入沙箱后真的引用了
    # call_model / enabled_groups / owner_qq，不补这段这两项就会变红
    for m, pid2 in getattr(P, "_EXTRA_METHOD_PERM", {}).items():
        if pid2 is None or pid2 in list(ppb["enforced"]) + list(ppb["advisory"]):
            allowed.add(m)
    chk("D2 内置 %s 引用方法 ⊆ 声明 ∪ 隐含允许" % bname, used <= allowed,
        sorted(used - allowed))

# ============================================================ 收尾
for mod_name in list(sys.modules):
    if mod_name.startswith("qqplugin_"):
        sys.modules.pop(mod_name, None)
# agent 的 usage_log 句柄不关，Windows 下隔离目录删不掉、每跑一次在系统临时目录里
# 留一个（2026-12-08 清理时已经积了 14 个）——先关句柄再删
_lg = getattr(sys.modules.get("qq_bot_agent"), "_usage_log", None)
if _lg is not None:
    for _h in list(_lg.handlers):
        try:
            _h.close()
        except Exception:
            pass
        _lg.removeHandler(_h)
shutil.rmtree(_TMP, ignore_errors=True)
for k, v in _OLD_ENV.items():
    if v is None:
        os.environ.pop(k, None)
    else:
        os.environ[k] = v
print("汇总：%d 项失败" % len(fails))
sys.exit(1 if fails else 0)
