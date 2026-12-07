# -*- coding: utf-8 -*-
"""插件沙箱接线冒烟（WP-16 D2：PluginHost 分拨 / 分发面 / 权限执行器 /
agent 调用点 / 总开关）。

分组：
  T 组  表的一致性：qq_plugins._METHOD_PERM 与 qq_plugin_proto.API_PERMS /
        REGISTER_PERMS 逐项相等；两表并集＝PluginAPI 全部公开方法；
        DAEMON_ALLOW 在 DaemonClient 上真实存在且 _DaemonProxy._PARAMS 是
        形参名前缀；perm_allowed 真值表；sandboxed 标记；SandboxDenied
        双亲；总开关默认值。
  S 组  分拨（不起进程，假沙箱）：标记分拨、总开关关＝全部同进程、
        一个都没标时输出与 HEAD 导出版逐字节一致、沙箱加载不占调用线程。
  A 组  agent 调用点：ast 静态检查＋AdminHandler 假 rfile 直调
        /admin/plugin-call 与 /admin/bili-run、weather 桥三形态。
  R 组  回退：总开关关时同一条链同进程跑通（六个新方法、权限同样生效、
        api.sandboxed 为 False）。
  E 组  真沙箱端到端（真 PluginSandbox＋真 qq_plugin_host.py 子进程）：
        分拨加载 / 钩子与路由登记 / 注入与消息 / tick 走 daemon 代理 /
        反向 setting/store/load/log / 六个新方法经 cap_*。
  P 组  权限：没声明 message.send 的 api.send 拒绝、没声明 permissions 的
        插件加载失败、daemon.history 没声明 history.read 拒绝、不在沙箱
        名单里的插件名直接 denied。
  L 组  生命周期：杀宿主自动重启并装回、反复崩溃到 gave_up 后分发面跳过、
        load_all 恢复、名单变空后沙箱停止无残留。

隔离（照 _smoke_plugin_perms.py 的做法）：import 被测模块前把 QQBOT_DATA_DIR
指到一次性临时目录（%TEMP%\\qqbot_audit 下、p16d2_ 前缀）；qq_plugins 的
BUILTIN_DIR / USER_DIR / STATE_PATH / DATA_DIR 换成临时目录里的路径；测试插件
全部现写在临时目录；不联网；不读生产数据。每个子进程在 finally 里杀干净；
跑完删临时目录、仓库里不留 __pycache__。用法：
  python BOT_REPORTS/_smoke_plugin_sandbox_host.py
"""
import contextlib
import io
import inspect
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

# ---- 隔离先行：被测模块 import 之前把数据目录与字节码环境定死 ----
_AUDIT = os.path.join(os.environ.get("TEMP") or tempfile.gettempdir(),
                      "qqbot_audit")
os.makedirs(_AUDIT, exist_ok=True)
_TMP = tempfile.mkdtemp(prefix="p16d2_smoke_", dir=_AUDIT)
os.environ["QQBOT_DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"
sys.dont_write_bytecode = True

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "plugins" / "qq-bot" / "scripts"
HOST_PY = SCRIPTS / "qq_plugin_host.py"
sys.path.insert(0, str(SCRIPTS))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

DATA = os.path.join(_TMP, "data")

import qq_plugins as P             # noqa: E402
import qq_plugin_proto as PP       # noqa: E402
import qq_plugin_sandbox as SB     # noqa: E402
import qq_plugin_host as PH        # noqa: E402
import qq_common as C              # noqa: E402

# qq_plugins 的四个路径常量换成临时目录里的（隔离双保险）
P.DATA_DIR = DATA
P.STATE_PATH = os.path.join(DATA, "plugins_state.json")
P.BUILTIN_DIR = os.path.join(DATA, "plugins_builtin_empty")
P.USER_DIR = os.path.join(DATA, "plugins_user")
os.makedirs(P.BUILTIN_DIR, exist_ok=True)

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:200] if extra and not cond else ""))
    if not cond:
        fails.append(name)


def wait_until(fn, timeout=10.0, interval=0.05):
    """轮询到 fn() 为真为止；超时返回最后一次的值。"""
    deadline = time.time() + timeout
    r = fn()
    while not r and time.time() < deadline:
        time.sleep(interval)
        r = fn()
    return r


def kill_tree(pid):
    """结束一个进程及其后代：用被测模块自己的实现（不走 taskkill——它依赖
    WMI，在这台机器上会整段失灵，测试里直接调它会让用例随环境变红）。"""
    try:
        SB.kill_tree(int(pid))
    except Exception:
        pass


def _list_host_children(parent_pid):
    """列出命令行含 qq_plugin_host.py 且 --parent-pid 指向本进程的活进程
    （兜底用：停机窗口里重启线程可能刚 Popen 出一个未登记的宿主）。
    返回进程号列表；列举本身失败返回 None（D2 审查必-3：此前用 text=True
    取输出，系统代码页的中文报错行解码失败时直接抛异常，兜底清理恒当成
    「没有残留」；现在按字节取、显式解码，并把「没取到」与「没有」分开）。
    只认 python.exe：筛选条件那段文字就在这条 PowerShell 自己的命令行里，
    不限映像名的话它每轮都会把自己列出来（查到时它已退出，看着像「有个
    杀不掉的宿主」，其实每轮的号都不一样）。
    列举失败先重试：这条查询走 WMI，机器忙时会整段瞬断（2026-12-07 两单并行
    施工时见过一次：PowerShell 直接报错退出）；三次都失败才算没取到。"""
    for _attempt in range(3):
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'python.exe' "
                 "-and $_.CommandLine "
                 "-like '*qq_plugin_host.py*--parent-pid*%d*' } | "
                 "ForEach-Object { $_.ProcessId }" % int(parent_pid)],
                capture_output=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            r = None
        if r is not None and r.returncode == 0:
            out = (r.stdout or b"").decode("ascii", "replace")
            return [int(ln.strip()) for ln in out.splitlines() if ln.strip().isdigit()]
        time.sleep(0.7)
    return None


def _proc_exit_code(pid):
    """进程的退出码；还在运行返回 259（STILL_ACTIVE）；打不开返回 None。
    不走 tasklist（它依赖 WMI）。"""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                           ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return None
        try:
            code = wintypes.DWORD()
            return (code.value
                    if k32.GetExitCodeProcess(h, ctypes.byref(code)) else None)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


LOG = []
SBX = []            # 本冒烟创建的全部真沙箱（finally 统一 stop）
EXTRA_PROCS = []    # 直接 Popen 的子进程（HEAD 导出对比、L 组的宿主由沙箱管）


# ---------------- 测试插件源码与清单 ----------------

A_PY = ('# -*- coding: utf-8 -*-\n'
        'def register(api):\n'
        '    api.inject_context(lambda ct, cid, sender_id=None, sender_name=None:'
        ' "pa-inject")\n')

SB_OK_PY = '''# -*- coding: utf-8 -*-
# E/R 组两用插件：同一份源码在沙箱与同进程两种模式下都要能跑。
def register(api):
    api.store("sandboxed", api.sandboxed)

    def _tick(daemon):
        rows = daemon.history("group", "99999", 5)
        r = daemon.send("group", "99999", texts=["sandbox-tick-send"])
        api.store("tick_hist_n", len(rows))
        api.store("tick_send_ok", bool(r.get("ok")))
        api.log("TICK ran")
    api.on_tick(api.every(1, _tick))

    def _inject(ct, cid, sender_id=None, sender_name=None):
        api.store("inject_seen", str(cid))
        prev = api.load("inject_seen")
        api.log("INJECT ran greet=%s prev=%s" % (api.setting("greet", "hi"), prev))
        return "sbok-inject"
    api.inject_context(_inject)

    def _onmsg(msg):
        api.store("last_msg", str(msg.get("text")))
    api.on_message(_onmsg)

    def _observe(msg):
        api.store("last_observe", str(msg.get("text")))
    api.on_observe(_observe)

    def _route(args):
        out = {}
        try:
            r = api.send("group", "99999", texts=["route-send"])
            out["send_ok"] = bool(r.get("ok"))
        except Exception as e:
            out["send_ok"] = False
            out["send_etype"] = getattr(e, "etype", type(e).__name__)
        out["owner"] = str(api.owner_qq())
        out["hist_n"] = len(api.history("group", "99999", 7))
        out["groups"] = api.group_names()
        out["search"] = str(api.search_web("sandbag"))
        out["model"] = str(api.call_model(
            [{"role": "user", "content": "hi"}], route="plugin", budget_sec=500))
        out["enabled"] = list(api.enabled_groups())
        return out
    api.route("do", _route)
'''

SB_NOMSG_PY = '''# -*- coding: utf-8 -*-
# P 组：声明里没有 message.send，也没声明 history.read。
def register(api):
    def _probe(args):
        out = {}
        try:
            api.send("group", "99999", texts=["x"])
            out["send_ok"] = True
        except Exception as e:
            out["send_ok"] = False
            out["send_is_perm"] = isinstance(e, PermissionError)
            out["send_etype"] = getattr(e, "etype", "")
        return out
    api.route("probe", _probe)

    def _tick(daemon):
        try:
            daemon.history("group", "99999", 3)
            api.store("hist_is_perm", False)
        except Exception as e:
            api.store("hist_is_perm", isinstance(e, PermissionError))
            api.store("hist_etype", getattr(e, "etype", ""))
    api.on_tick(_tick)
'''

SB_NODECL_PY = '''# -*- coding: utf-8 -*-
# P 组：清单不写 permissions，register 里就调受强制接口 → 加载必须失败。
def register(api):
    api.on_observe(lambda msg: None)
'''

SB_NOCM_PY = '''# -*- coding: utf-8 -*-
# R 组：同进程、声明里没有 model.call → api.call_model 必须被 _guard 拦下。
def register(api):
    api.store("sandboxed", api.sandboxed)

    def _probe(args):
        try:
            api.call_model([{"role": "user", "content": "hi"}])
            return {"caught": None}
        except PermissionError as e:
            return {"caught": type(e).__name__,
                    "is_perm": True}
    api.route("probe", _probe)
'''

A1_PY = '''# -*- coding: utf-8 -*-
# S 组对比用（两个版本的宿主跑同一份插件，比输出逐字节一致）
SEEN = []
TICKS = []


def register(api):
    def _inj(ct, cid, sender_id=None, sender_name=None):
        return "a1-inject:" + str(cid)
    api.inject_context(_inj)

    def _msg(m):
        SEEN.append("a1:" + str(m.get("text")))
    api.on_message(_msg)

    def _tick(d):
        TICKS.append("a1")
    api.on_tick(_tick)
'''

A2_PY = '''# -*- coding: utf-8 -*-
SEEN = []
TICKS = []


def register(api):
    def _inj(ct, cid, sender_id=None, sender_name=None):
        return "a2-inject:" + str(cid)
    api.inject_context(_inj)

    def _msg(m):
        SEEN.append("a2:" + str(m.get("text")))
    api.on_message(_msg)

    def _obs(m):
        SEEN.append("a2obs:" + str(m.get("text")))
    api.on_observe(_obs)
'''

B_PY = ('# -*- coding: utf-8 -*-\n'
        'def register(api):\n'
        '    api.on_tick(lambda d: None)\n')

MF_SB_OK = {"name": "sb_ok", "title": "沙箱端到端", "default_enabled": False,
            "settings": [{"key": "greet", "type": "text", "label": "问候",
                          "default": "hi"}],
            "sandbox": True,
            "permissions": ["hooks.tick", "hooks.message", "context.inject",
                            "http.route", "message.send", "history.read",
                            "model.call", "network"]}
MF_SB_NOMSG = {"name": "sb_nomsg", "title": "缺 message.send",
               "default_enabled": False, "sandbox": True,
               "permissions": ["hooks.tick", "http.route"]}
MF_SB_NODECL = {"name": "sb_nodecl", "title": "不声明 permissions",
                "default_enabled": False, "sandbox": True}
MF_SB_NOCM = {"name": "sb_nocm", "title": "缺 model.call（同进程权限）",
              "default_enabled": False, "sandbox": True,
              "permissions": ["hooks.tick", "hooks.message", "context.inject",
                              "http.route", "message.send", "history.read",
                              "network"]}


# ---------------- 工具 ----------------

def write_plugin(name, manifest, src):
    d = os.path.join(P.USER_DIR, name)
    os.makedirs(d, exist_ok=True)
    mf = dict(manifest)
    mf["name"] = name
    with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(mf, f, ensure_ascii=False, indent=2)
    with open(os.path.join(d, "plugin.py"), "w", encoding="utf-8",
              newline="\n") as f:
        f.write(src)


def clean_user_dir():
    shutil.rmtree(P.USER_DIR, ignore_errors=True)
    os.makedirs(P.USER_DIR, exist_ok=True)
    # 插件私有数据也一并清掉：断言只看本组写入的值，不读上一组的残留
    shutil.rmtree(os.path.join(DATA, "plugins_data"), ignore_errors=True)
    for m in list(sys.modules):
        if m.startswith("qqplugin_"):
            sys.modules.pop(m, None)


def state_file(enabled_map):
    os.makedirs(DATA, exist_ok=True)
    with open(P.STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"enabled": enabled_map, "settings": {}}, f,
                  ensure_ascii=False)


def set_switch(on):
    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, "app_config.json"), "w", encoding="utf-8") as f:
        json.dump({"plugin_sandbox_enabled": bool(on)}, f, ensure_ascii=False)


class _FakeDaemon:
    """假 daemon：记录调用；返回 JSON 可序列化的固定值。"""

    def __init__(self):
        self.history_calls = []
        self.send_calls = []
        self.group_calls = []

    def history(self, chat_type, chat_id, limit=20):
        self.history_calls.append((chat_type, str(chat_id), limit))
        return [{"role": "user", "content": "m1"},
                {"role": "assistant", "content": "m2"}]

    def send(self, chat_type, chat_id, texts, reply_message_id=None, **kw):
        self.send_calls.append((chat_type, str(chat_id), list(texts)))
        return {"ok": True}

    def send_record(self, chat_type, chat_id, file_path, text=""):
        return {"ok": True}

    def group_names(self):
        self.group_calls.append(1)
        return {"555001": "群A", "555002": "群B"}


def add_caps(host, model_seen):
    """宿主能力桩：model 记录 (route, budget) 并回固定文本；其余固定值。"""
    host.caps.update(
        model=lambda messages, route, budget_sec:
            (model_seen.append((route, budget_sec)), "model-reply")[1],
        search=lambda q: "search-hit:" + str(q),
        owner_qq=lambda: "10086",
        groups=lambda: ["555001", "555002"])


@contextlib.contextmanager
def fake_sandbox_cls():
    """把 qq_plugin_sandbox.PluginSandbox 换成记录型假类（S 组不起进程）。"""

    class _FakeSB:
        # 类级开关：load 卡住不返回（S1f / S4）。卡住用的信号是每个实例自己的
        # （block_ev）——做成类级槽位的话，晚到的别的工作线程一加载就把槽位
        # 覆盖了，测试放行的是别人的信号
        block_load = False

        def __init__(self, log_fn=None, stderr_path=None, **kw):
            self.log_fn = log_fn
            self.loads = []
            self.block_ev = None      # 这次卡住 load 用的信号
            self.stops = 0
            self.on_ready = None
            self._handlers = {}
            type(self).instances.append(self)

        instances = []

        def register_reverse(self, m, h):
            self._handlers[m] = h

        def load(self, names, builtin_dir, user_dir, perms=None):
            ev = None
            if _FakeSB.block_load:
                # 先换上这次要卡的信号、再记「收到了加载」：反过来的话测试在
                # 两者之间看到 loads 变长，去放行时放行的还是上一次的信号
                ev = threading.Event()
                self.block_ev = ev
            self.loads.append({"names": list(names),
                               "builtin_dir": builtin_dir,
                               "user_dir": user_dir, "perms": perms})
            if ev is not None:
                ev.wait()
            return {"results": {n: {"ok": True, "error": None,
                                    "hooks": [], "routes": []}
                                for n in names},
                    "observers": 0}

        def stop(self):
            self.stops += 1

        def state(self):
            return {"state": "stopped", "pid": None, "crashes": 0,
                    "restarts": 0, "started_at": None, "last_error": None}

        def tick(self, only=None):
            return {}

        def inject(self, *a, **k):
            return {"texts": {}}

        def on_message(self, msg):
            return {}

        def observe(self, msg):
            return {}

        def route(self, *a, **k):
            return {}

        def call(self, *a, **k):
            return None

        def ping(self):
            return {"pid": None, "ready": True, "loaded": []}

    _FakeSB.instances = []
    old = P.qq_plugin_sandbox.PluginSandbox
    P.qq_plugin_sandbox.PluginSandbox = _FakeSB
    try:
        yield _FakeSB
    finally:
        _FakeSB.block_load = False
        # 放行还卡着的 load：别把这些工作线程漏给后面的用例
        for inst in _FakeSB.instances:
            ev = getattr(inst, "block_ev", None)
            if ev is not None:
                ev.set()
        P.qq_plugin_sandbox.PluginSandbox = old


_AGENT = []


def agent():
    """惰性 import qq_bot_agent（A 组 / T 组的 DaemonClient 检查用）。"""
    if not _AGENT:
        import qq_bot_agent as A
        _AGENT.append(A)
    return _AGENT[0]


# ---------------- T 组·表的一致性 ----------------

def group_t():
    # T-1 _METHOD_PERM 与两张 proto 表逐项相等（perm id 相同）
    bad = []
    for m, pid in P._METHOD_PERM.items():
        want = PP.REGISTER_PERMS.get(m, PP.API_PERMS.get(m, "<缺>"))
        if pid != want:
            bad.append((m, pid, want))
    chk("T-1a _METHOD_PERM 每项在 proto 表里有相同 perm id", not bad, bad[:4])
    miss_a = [(m, pid) for m, pid in PP.API_PERMS.items()
              if pid is not None and P._METHOD_PERM.get(m) != pid]
    chk("T-1b API_PERMS 的受强制方法都在 _METHOD_PERM（同 id）", not miss_a,
        miss_a[:4])
    miss_r = [(m, pid) for m, pid in PP.REGISTER_PERMS.items()
              if P._METHOD_PERM.get(m) != pid]
    chk("T-1c REGISTER_PERMS 全部在 _METHOD_PERM（同 id）", not miss_r, miss_r[:4])

    # T-2 API_PERMS ∪ REGISTER_PERMS 的键 ＝ PluginAPI 全部公开方法（ast 取）
    src = (SCRIPTS / "qq_plugins.py").read_text(encoding="utf-8")
    import ast as _ast
    tree = _ast.parse(src, "qq_plugins.py")
    pub = set()
    for node in _ast.walk(tree):
        if isinstance(node, _ast.ClassDef) and node.name == "PluginAPI":
            pub = {n.name for n in node.body
                   if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef))
                   and not n.name.startswith("_")}
            break
    union = set(PP.API_PERMS) | set(PP.REGISTER_PERMS)
    chk("T-2a 两表并集＝PluginAPI 全部公开方法", union == pub,
        {"仅表有": sorted(union - pub), "仅类有": sorted(pub - union)})

    # T-3 DAEMON_ALLOW 在 DaemonClient 上真实存在且 _PARAMS 是形参名前缀
    try:
        A = agent()
        bad = []
        for name in PP.DAEMON_ALLOW:
            target = "send_record" if name == "send_voice" else name
            fn = getattr(A.DaemonClient, target, None)
            if fn is None or not callable(fn):
                bad.append((name, "DaemonClient 没有方法 " + target))
                continue
            names = [p.name for p in
                     inspect.signature(fn).parameters.values()][1:]  # 去 self
            params = list(PH._DaemonProxy._PARAMS.get(name, ()))
            if names[:len(params)] != params:
                bad.append((name, params, names))
        chk("T-3 DAEMON_ALLOW 每个名字真实存在且 _PARAMS 是形参前缀"
            "（send_voice 按 send_record 对）", not bad, bad[:3])
    except Exception as e:
        chk("T-3 DAEMON_ALLOW 对照 DaemonClient", False, "agent import 失败 %r" % e)

    # T-4 perm_allowed 真值表
    pa = PP.perm_allowed
    cases = [
        ("pid=None 隐含放行（pp=None）", pa(None, None) is True),
        ("pid=None 隐含放行（未声明）", pa({"declared": False}, None) is True),
        ("pp=None → 拒", pa(None, "model.call") is False),
        ("pp 非 dict → 拒", pa("x", "model.call") is False),
        ("declared=False → 拒", pa({"declared": False}, "model.call") is False),
        ("声明含 pid（enforced）→ 放行",
         pa({"declared": True, "enforced": ["model.call"]}, "model.call") is True),
        ("声明含 pid（advisory，仅告知 ID 声明后照常算数）→ 放行",
         pa({"declared": True, "enforced": (), "advisory": ["model.call"]},
            "model.call") is True),
        ("声明不含 pid → 拒",
         pa({"declared": True, "enforced": ()}, "model.call") is False),
        ("声明了别的 → 拒",
         pa({"declared": True, "enforced": ["history.read"]}, "model.call") is False),
        ("没声明 → 拒（沙箱规则，与同进程的旧规则故意不同）",
         pa({"declared": False, "enforced": ["model.call"]}, "model.call") is False),
    ]
    bad = [label for label, ok in cases if not ok]
    chk("T-4 perm_allowed 真值表（含没声明→拒、pid=None→放行）", not bad, bad)

    # T-5 sandboxed 标记与 SandboxDenied 双亲
    chk("T-5a RemotePluginAPI.sandboxed 为 True",
        getattr(PH.RemotePluginAPI, "sandboxed", None) is True)
    chk("T-5b PluginAPI.sandboxed 为 False",
        getattr(P.PluginAPI, "sandboxed", None) is False)
    chk("T-5c SandboxDenied 同时是 SandboxRemoteError 与 PermissionError",
        issubclass(PH.SandboxDenied, PH.SandboxRemoteError)
        and issubclass(PH.SandboxDenied, PermissionError))

    # T-6 总开关登记与默认值
    v = C.DEFAULT_CONFIG.get("plugin_sandbox_enabled", "<缺>")
    chk("T-6 DEFAULT_CONFIG 登记了 plugin_sandbox_enabled 且默认 True", v is True, v)


# ---------------- S 组·分拨（不起进程） ----------------

def group_s():
    # S1 标记分拨：pa（不标）、pb（标 sandbox）、pc（标但停用）
    # （派单里写 a/b/c——插件名须过 _safe_name 的 2-32 位，用两字母名）
    clean_user_dir()
    write_plugin("pa", {"name": "pa", "title": "同进程对照",
                        "default_enabled": False}, A_PY)
    write_plugin("pb", {"name": "pb", "title": "标沙箱",
                        "default_enabled": False,
                        "sandbox": True, "permissions": ["hooks.tick"]}, B_PY)
    write_plugin("pc", {"name": "pc", "title": "标沙箱但停用",
                        "default_enabled": False, "sandbox": True}, B_PY)
    state_file({"pa": True, "pb": True, "pc": False})
    set_switch(True)
    with fake_sandbox_cls() as FS:
        h = P.PluginHost(log_fn=LOG.append)
        h.load_all()
        h.sandbox_wait(10)
        chk("S1a pa 同进程加载（模块在 sys.modules、hooks 有它）",
            "qqplugin_pa" in sys.modules
            and bool(h.hooks.get("pa", {}).get("inject")))
        chk("S1b pb/pc 没进同进程",
            "qqplugin_pb" not in sys.modules and "qqplugin_pc" not in sys.modules
            and "pb" not in h.hooks and "pc" not in h.hooks,
            sorted(h.hooks))
        inst = FS.instances
        chk("S1c 假沙箱被创建且恰一次", len(inst) == 1, len(inst))
        loads = inst[0].loads if inst else []
        ok_names = bool(loads) and loads[0]["names"] == ["pb"]
        want_perms = {"pb": {"declared": True, "enforced": ["hooks.tick"]}}
        ok_perms = bool(loads) and loads[0]["perms"] == want_perms
        chk("S1d load 收到的名单只有 pb", ok_names,
            [x["names"] for x in loads])
        chk("S1e perms 与清单一致（declared/enforced）", ok_perms,
            [x["perms"] for x in loads])

        # S1f 沙箱的加载不占调用线程：假沙箱的 load 永不返回，
        # load_all() 仍在一秒内返回、同进程插件照常可用
        FS.block_load = True
        h2 = P.PluginHost(log_fn=LOG.append)
        try:
            t0 = time.time()
            h2.load_all()
            dt = time.time() - t0
            chk("S1f load_all() 在假沙箱永不返回时仍一秒内返回", dt < 1.0,
                "%.2fs" % dt)
            # 等工作线程真的卡进 load 里再往下走：机器负载高时它可能晚到后面的
            # 用例才开始加载，撞上那边换过的假类（S4 曾经就是这样被搅乱的）
            stuck = wait_until(lambda: getattr(h2, "sandbox", None) is not None
                               and len(h2.sandbox.loads) == 1
                               and h2.sandbox.block_ev is not None, 10)
            chk("S1f2 假沙箱的 load 确实被卡住（工作线程已进到 load 里）",
                bool(stuck), getattr(h2, "sandbox", None))
            chk("S1g 加载被卡住时同进程插件照常可用",
                bool(h2.hooks.get("pa", {}).get("inject"))
                and h2.inject_all("group", "1") == "pa-inject")
        finally:
            FS.block_load = False
            sb2 = getattr(h2, "sandbox", None)
            if sb2 is not None and sb2.block_ev is not None:
                sb2.block_ev.set()        # 放行：不把这个工作线程漏给后面的用例
            h2.sandbox_wait(10)

    # S4 提交与空闲标志（D2 审查必-2）：工作线程卡在上一份名单的 load 里时
    # 又提交了新的一份——放行上一份之后工作线程接着处理新的一份，这期间
    # 空闲标志不能提前置位（修前：处理完上一份就无条件置位，等待方在最新
    # 名单还没生效时就被放行）
    with fake_sandbox_cls() as FS:
        FS.block_load = True
        h4 = P.PluginHost(log_fn=LOG.append)
        lst = [{"name": "pb", "pp": {"declared": True,
                                     "enforced": ["hooks.tick"]}}]
        h4._sandbox_submit(list(lst))       # 第一份：工作线程卡在它的 load 里
        w1 = wait_until(lambda: getattr(h4, "sandbox", None) is not None
                        and len(h4.sandbox.loads) == 1
                        and h4.sandbox.block_ev is not None, 10)
        w2 = w3 = False
        if w1:
            h4._sandbox_submit(list(lst))   # 第二份：第一份还没处理完就提交
            w2 = wait_until(lambda: h4._sb_q.qsize() == 1, 5)
            h4.sandbox.block_ev.set()       # 放行第一份
            w3 = wait_until(lambda: len(h4.sandbox.loads) == 2, 10)   # 已在处理第二份
        pre = (w1, w2, w3)
        if not all(pre):
            import traceback as _tb
            frames = sys._current_frames()
            for th in threading.enumerate():
                tgt = getattr(th, "_target", None)
                if tgt is not None and getattr(tgt, "__name__", "") == "_sb_worker":
                    fr = frames.get(th.ident)
                    host = getattr(tgt, "__self__", None)
                    sbx = getattr(host, "sandbox", None)
                    print("# S4 工作线程：是 h4 的=%s seq=%r 加载次数=%s" % (
                        host is h4, getattr(host, "_sb_seq", None),
                        len(getattr(sbx, "loads", []))))
                    print("#   栈：" + "".join(_tb.format_stack(fr)[-3:]))
        chk("S4 前提：第一份卡在 load 里、第二份已排队、放行第一份后已在处理第二份",
            all(pre), pre)
        premature = h4.sandbox_wait(0.8)
        chk("S4a 工作线程还在处理最新一份名单时 sandbox_wait 不放行",
            premature is False, premature)
        if w1:
            h4.sandbox.block_ev.set()       # 放行第二份
        done = h4.sandbox_wait(15)
        chk("S4b 最新一份处理完之后 sandbox_wait 放行", done is True,
            {"seq": h4._sb_seq, "qsize": h4._sb_q.qsize(),
             "idle": h4._sb_idle.is_set(),
             "loads": len(h4.sandbox.loads) if h4.sandbox is not None else None,
             "ev_set": bool(h4.sandbox is not None
                            and h4.sandbox.block_ev is not None
                            and h4.sandbox.block_ev.is_set())})
        FS.block_load = False

    # S2 总开关关：pa、pb 都同进程，假沙箱没被创建（pc 照旧停用）
    set_switch(False)
    with fake_sandbox_cls() as FS:
        h3 = P.PluginHost(log_fn=LOG.append)
        h3.load_all()
        chk("S2a 总开关关：pb 也同进程加载（tick 注册过 guard）",
            "qqplugin_pb" in sys.modules
            and bool(h3.hooks.get("pb", {}).get("tick")))
        chk("S2b 总开关关：假沙箱没被创建", len(FS.instances) == 0,
            len(FS.instances))
        chk("S2c 总开关关：pc 照旧停用",
            "pc" not in h3.hooks and "qqplugin_pc" not in sys.modules)
    set_switch(True)

    # S3 一个都没标：输出与 HEAD 导出版逐字节一致
    clean_user_dir()
    write_plugin("a1", {"name": "a1", "title": "对比1",
                        "default_enabled": False}, A1_PY)
    write_plugin("a2", {"name": "a2", "title": "对比2",
                        "default_enabled": False}, A2_PY)
    plug_dir = P.USER_DIR
    data_a = os.path.join(_TMP, "s3_data_a")
    data_b = os.path.join(_TMP, "s3_data_b")
    for d in (data_a, data_b):
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "plugins_state.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"enabled": {"a1": True, "a2": True}, "settings": {}},
                      f, ensure_ascii=False)
    runner = os.path.join(_TMP, "p16d2_s3_runner.py")
    with open(runner, "w", encoding="utf-8", newline="\n") as f:
        f.write(RUNNER_SRC)
    new_res = _run_runner_capture(runner, str(SCRIPTS), plug_dir, data_a)
    chk("S3a 当前版本 runner 跑通（两个插件都加载）",
        new_res is not None and sorted(new_res.get("loaded", [])) == ["a1", "a2"],
        new_res)

    head_dir = os.path.join(_TMP, "p16d2_head")
    ok_export = _export_head(head_dir)
    if not ok_export:
        chk("S3b git archive HEAD 导出成功", False, "git archive 失败")
        return
    head_scripts = os.path.join(head_dir, "plugins", "qq-bot", "scripts")
    head_res = _run_runner_capture(runner, head_scripts, plug_dir, data_b)
    chk("S3c HEAD 导出版 runner 跑通", head_res is not None, head_res)
    if new_res is not None and head_res is not None:
        same = all(json.dumps(new_res.get(k), ensure_ascii=False, sort_keys=True)
                   == json.dumps(head_res.get(k), ensure_ascii=False, sort_keys=True)
                   for k in ("inject", "msgs", "ticks", "loaded"))
        chk("S3d 无标记插件时 inject/on_message/run_ticks 输出与 HEAD 导出版"
            "逐字节一致", same,
            {k: (new_res.get(k), head_res.get(k))
             for k in ("inject", "msgs", "ticks", "loaded")
             if json.dumps(new_res.get(k), ensure_ascii=False, sort_keys=True)
             != json.dumps(head_res.get(k), ensure_ascii=False, sort_keys=True)})


RUNNER_SRC = '''# -*- coding: utf-8 -*-
"""S3 对比用 runner：对给定 scripts 目录加载同一批无标记插件并打印输出。"""
import json
import os
import sys

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True
scripts_dir, plug_dir, data_dir = sys.argv[1], sys.argv[2], sys.argv[3]
os.environ["QQBOT_DATA_DIR"] = data_dir
sys.path.insert(0, scripts_dir)
import qq_plugins as P

P.DATA_DIR = data_dir
P.STATE_PATH = os.path.join(data_dir, "plugins_state.json")
P.BUILTIN_DIR = os.path.join(data_dir, "builtin_empty")
P.USER_DIR = plug_dir
os.makedirs(P.BUILTIN_DIR, exist_ok=True)

logs = []
host = P.PluginHost(log_fn=logs.append)
host.load_all()
inj = host.inject_all("group", "99999", sender_id="10086", sender_name="对比")
m1 = {"text": "对比消息一", "chat_type": "group", "chat_id": "99999"}
host.on_message_all(m1)
host.observe_all(m1)
host.run_ticks(None)
m1 = sys.modules["qqplugin_a1"]
m2 = sys.modules["qqplugin_a2"]
print("RESULT " + json.dumps(
    {"inject": inj, "loaded": sorted(host._loaded_names),
     "msgs": list(m1.SEEN) + list(m2.SEEN), "ticks": list(m1.TICKS)},
    ensure_ascii=False))
'''


def _run_runner_capture(runner, scripts_dir, plug_dir, data_dir):
    """跑对比 runner（子进程，隔离 env），返回 RESULT dict 或 None。"""
    env = dict(os.environ)
    env["QQBOT_DATA_DIR"] = data_dir
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        r = subprocess.run(
            [sys.executable, runner, scripts_dir, plug_dir, data_dir],
            capture_output=True, timeout=120, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as e:
        print("FAIL S3 runner 子进程异常 %r" % e)
        return None
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        if line.startswith("RESULT "):
            try:
                return json.loads(line[len("RESULT "):])
            except ValueError:
                return None
    return None


def _export_head(dest):
    """git archive HEAD plugins/qq-bot/scripts 导出到 dest（只读 git）。"""
    try:
        r = subprocess.run(
            ["git", "archive", "HEAD", "plugins/qq-bot/scripts"],
            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=60)
        if r.returncode != 0 or not r.stdout:
            print("FAIL S3 git archive 失败: %s"
                  % r.stderr.decode("utf-8", "replace")[:160])
            return False
        os.makedirs(dest, exist_ok=True)
        tf = tarfile.open(fileobj=io.BytesIO(r.stdout))
        try:
            tf.extractall(dest)     # Python 3.12+ 默认 data 过滤
        except TypeError:
            tf.extractall(dest)
        tf.close()
        return os.path.isdir(os.path.join(
            dest, "plugins", "qq-bot", "scripts"))
    except (OSError, subprocess.SubprocessError, tarfile.TarError) as e:
        print("FAIL S3 导出异常 %r" % e)
        return False


# ---------------- A 组·agent 调用点 ----------------

def group_a():
    src = (SCRIPTS / "qq_bot_agent.py").read_text(encoding="utf-8")

    def seg(start, end):
        i = src.index(start)
        return src[i:src.index(end, i)]

    seg_pc = seg('"/admin/plugin-call"', '"/admin/pause"')
    chk("A-1a plugin-call 段落不再伸进 _ACTIVE_HOST.routes",
        "_ACTIVE_HOST.routes" not in seg_pc)
    chk("A-1b plugin-call 段落改走 call_route", "call_route" in seg_pc)
    seg_br = seg('"/admin/bili-run"', '"/admin/chatimport-learn"')
    chk("A-2 bili-run 段落用 has_hook 与 run_tick_now",
        "has_hook" in seg_br and "run_tick_now" in seg_br)
    import ast as _ast
    tree = _ast.parse(src, "qq_bot_agent.py")
    wseg = ""
    for node in _ast.walk(tree):
        if isinstance(node, _ast.FunctionDef) \
                and node.name == "_weather_proactive_bridge":
            wseg = "\n".join(src.splitlines()[node.lineno - 1:node.end_lineno])
            break
    chk("A-3 weather 桥用 is_sandbox 与 call_function",
        "is_sandbox" in wseg and "call_function" in wseg)
    i_host = src.index("PLUGIN_HOST = _qp.PluginHost")
    chk("A-4 PLUGIN_HOST 构造之后有 caps.update（宿主能力注入）",
        "PLUGIN_HOST.caps.update" in src[i_host:])

    # 真调：AdminHandler 假 rfile 直调（不起服务）
    try:
        A = agent()
    except Exception as e:
        chk("A-5 qq_bot_agent 可导入", False, repr(e))
        return
    chk("A-5 qq_bot_agent 可导入（隔离数据目录）", True)

    def agent_call(path, body):
        h = A.AdminHandler.__new__(A.AdminHandler)
        h.path = path
        data = json.dumps(body).encode("utf-8")
        h.headers = {"Content-Length": str(len(data))}
        h.rfile = io.BytesIO(data)
        replies = []
        h._reply = lambda code, obj: replies.append((code, obj))
        h._authed = lambda: True
        h.do_POST()
        return replies[0]

    code, obj = agent_call("/admin/plugin-call",
                           {"name": "smoke_p", "method": "ping2",
                            "args": {"k": 1}})
    chk("A-6a plugin-call：没登记 → 原 404 文案",
        code == 404 and "插件未注册该方法" in str(obj.get("error")), (code, obj))
    A.PLUGIN_HOST.routes["smoke_p"] = {
        "ping2": lambda args: {"pong": args.get("k")}}
    try:
        code, obj = agent_call("/admin/plugin-call",
                               {"name": "smoke_p", "method": "ping2",
                                "args": {"k": 1}})
        chk("A-6b plugin-call：call_route 拿到处理器结果 200",
            code == 200 and obj == {"pong": 1}, (code, obj))
        A.PLUGIN_HOST.routes["smoke_p"]["ping2"] = lambda args: 7
        code, obj = agent_call("/admin/plugin-call",
                               {"name": "smoke_p", "method": "ping2", "args": {}})
        chk("A-6c 非 dict 返回包成 {ok, data}",
            code == 200 and obj == {"ok": True, "data": 7}, (code, obj))
        def _boom(args):
            raise RuntimeError("处理器炸了")
        A.PLUGIN_HOST.routes["smoke_p"]["ping2"] = _boom
        code, obj = agent_call("/admin/plugin-call",
                               {"name": "smoke_p", "method": "ping2", "args": {}})
        chk("A-6d 处理器异常 → 200 {ok:False, error}",
            code == 200 and obj.get("ok") is False
            and "处理器炸了" in str(obj.get("error")), (code, obj))
    finally:
        A.PLUGIN_HOST.routes.pop("smoke_p", None)

    code, obj = agent_call("/admin/bili-run", {})
    chk("A-7a bili-run：真宿主没有 bili_scroll → 原「未启用」文案",
        code == 200 and obj.get("ok") is False
        and "B 站刷视频插件未启用" in str(obj.get("error")), (code, obj))

    # 假宿主（没有新方法）不抛 AttributeError，走「未启用」分支
    saved = A.PLUGIN_HOST
    A.PLUGIN_HOST = object()
    try:
        code, obj = agent_call("/admin/bili-run", {})
        chk("A-7b bili-run：假宿主没有 has_hook → 仍回「插件未启用」",
            code == 200 and obj.get("ok") is False
            and "未启用" in str(obj.get("error")), (code, obj))
        code, obj = agent_call("/admin/plugin-call",
                               {"name": "x", "method": "y", "args": {}})
        chk("A-7c plugin-call：假宿主没有 call_route → 404",
            code == 404, (code, obj))
    finally:
        A.PLUGIN_HOST = saved

    # weather 桥三形态
    class _WStub:
        def __init__(self, sb, ret=None):
            self._sb = sb
            self._ret = ret
            self.calls = []
            self.hooks = {}

        def is_sandbox(self, name):
            return self._sb

        def call_function(self, name, fn, default=None):
            self.calls.append((name, fn, default))
            return self._ret

    stub = _WStub(True, "wx-line")
    saved = A.PLUGIN_HOST
    A.PLUGIN_HOST = stub
    try:
        r = A._weather_proactive_bridge()
        chk("A-8a weather 桥：沙箱形态走 call_function", r == "wx-line"
            and stub.calls == [("weather", "context_line", "")], (r, stub.calls))
        A.PLUGIN_HOST = _WStub(False)
        chk("A-8b weather 桥：非沙箱且没登记 → 空串",
            A._weather_proactive_bridge() == "")
        A.PLUGIN_HOST = object()
        chk("A-8c weather 桥：假宿主（什么都没有）→ 空串不抛",
            A._weather_proactive_bridge() == "")
    finally:
        A.PLUGIN_HOST = saved


# ---------------- R 组·回退（总开关关＝全部同进程） ----------------

def group_r():
    set_switch(False)
    clean_user_dir()
    write_plugin("sb_ok", MF_SB_OK, SB_OK_PY)
    write_plugin("sb_nocm", MF_SB_NOCM, SB_NOCM_PY)
    state_file({"sb_ok": True, "sb_nocm": True})
    fake = _FakeDaemon()
    model_seen = []
    h = P.PluginHost(log_fn=LOG.append)
    h.daemon = fake
    add_caps(h, model_seen)
    h.load_all()        # 全部同进程：同步完成，不需要 sandbox_wait
    chk("R-1a 总开关关：没创建沙箱", h.sandbox is None and h._sb_list == [])
    chk("R-1b 插件看到的 api.sandboxed 是 False",
        h.data_load("sb_ok", "sandboxed") is False
        and h.data_load("sb_nocm", "sandboxed") is False,
        (h.data_load("sb_ok", "sandboxed"), h.data_load("sb_nocm", "sandboxed")))
    inj = h.inject_all("group", "99999", sender_id="10086", sender_name="回退")
    chk("R-2 同进程注入照常（含 sb_ok 文本）", "sbok-inject" in inj, inj)
    h.run_ticks(fake)
    chk("R-3 同进程 tick 走 daemon 参数（history/send 都到 fake）",
        fake.history_calls == [("group", "99999", 5)]
        and ["sandbox-tick-send"] in [c[2] for c in fake.send_calls]
        and h.data_load("sb_ok", "tick_hist_n") == 2
        and h.data_load("sb_ok", "tick_send_ok") is True,
        (fake.history_calls, fake.send_calls))
    r = h.call_route("sb_ok", "do", {})
    ok = (isinstance(r, dict) and r.get("send_ok") is True
          and r.get("owner") == "10086" and r.get("hist_n") == 2
          and r.get("groups") == {"555001": "群A", "555002": "群B"}
          and r.get("search") == "search-hit:sandbag"
          and r.get("model") == "model-reply"
          and r.get("enabled") == ["555001", "555002"])
    chk("R-4 同进程下六个新方法全通（route 一条链拿到全部结果）", ok, r)
    chk("R-5 call_model 的 route 是 plugin、预算夹到 110",
        model_seen == [("plugin", 110)], model_seen)
    try:
        h.cap_call_model([{"role": "user", "content": "hi"}], route="reply")
        guard = "未拦"
    except ValueError:
        guard = "ValueError"
    chk("R-4b cap_call_model 的 route 只接受 plugin（直调 cap 即抛 ValueError）",
        guard == "ValueError", guard)
    r2 = h.call_route("sb_nocm", "probe", {})
    chk("R-6 同进程权限同样生效（没声明 model.call → PluginPermissionError）",
        isinstance(r2, dict) and r2.get("caught") == "PluginPermissionError"
        and r2.get("is_perm") is True, r2)
    set_switch(True)


# ---------------- E 组·真沙箱端到端 ----------------

def group_e():
    clean_user_dir()
    write_plugin("pa", {"name": "pa", "title": "同进程对照",
                       "default_enabled": False}, A_PY)
    write_plugin("sb_ok", MF_SB_OK, SB_OK_PY)
    state_file({"pa": True, "sb_ok": True})
    fake = _FakeDaemon()
    model_seen = []
    h = P.PluginHost(log_fn=LOG.append)
    h.daemon = fake
    add_caps(h, model_seen)
    h.load_all()
    sb = None
    try:
        h.sandbox_wait(20)
        sb = h.sandbox
        SBX.append(sb)
        chk("E-0 沙箱已创建", sb is not None)
        chk("E-0b 拉起命令＝脚本模式 qq_plugin_host.py --parent-pid",
            sb._host_cmd() == [sys.executable, str(HOST_PY), "--parent-pid",
                               str(os.getpid())], sb._host_cmd())
        chk("E-1a 宿主 ready", wait_until(
            lambda: sb.state()["state"] == "ready", 25), sb.state())
        h.sandbox_wait(20)      # on_ready 触发的装回完成
        p = sb.ping()
        chk("E-1b ping 的 loaded 含 sb_ok", "sb_ok" in (p.get("loaded") or []),
            p)
        chk("E-2 has_hook 三个钩子都登记",
            h.has_hook("sb_ok", "tick") and h.has_hook("sb_ok", "inject")
            and h.has_hook("sb_ok", "on_message"))
        chk("E-2b has_route 登记", h.has_route("sb_ok", "do"))
        inj = h.inject_all("group", "99999", sender_id="10086",
                           sender_name="冒烟")
        chk("E-3a inject_all 按扫描顺序拼两边（a 在前 sb_ok 在后）",
            inj == "pa-inject\nsbok-inject", inj)
        h.run_ticks(fake)
        chk("E-4a run_ticks：daemon.history 经代理到达（参数正确）",
            wait_until(lambda: fake.history_calls == [("group", "99999", 5)],
                       8), fake.history_calls)
        chk("E-4b daemon.send 到达且来自 tick",
            wait_until(lambda: ["sandbox-tick-send"] in
                       [c[2] for c in fake.send_calls], 8), fake.send_calls)
        chk("E-4c tick 的反向结果写回了 store",
            wait_until(lambda: h.data_load("sb_ok", "tick_hist_n") == 2
                       and h.data_load("sb_ok", "tick_send_ok") is True, 8),
            (h.data_load("sb_ok", "tick_hist_n"),
             h.data_load("sb_ok", "tick_send_ok")))
        r = h.call_route("sb_ok", "do", {})
        clauses = {
            "dict": isinstance(r, dict),
            "send_ok": isinstance(r, dict) and r.get("send_ok") is True,
            "owner": isinstance(r, dict) and r.get("owner") == "10086",
            "hist_n": isinstance(r, dict) and r.get("hist_n") == 2,
            "groups": isinstance(r, dict)
                      and r.get("groups") == {"555001": "群A", "555002": "群B"},
            "search": isinstance(r, dict)
                      and r.get("search") == "search-hit:sandbag",
            "model": isinstance(r, dict) and r.get("model") == "model-reply",
            "enabled": isinstance(r, dict)
                       and r.get("enabled") == ["555001", "555002"],
        }
        chk("E-5 route 一条链：send/owner/history/group_names/search/"
            "call_model/enabled_groups 全通", all(clauses.values()),
            {k: v for k, v in clauses.items() if not v})
        chk("E-5b call_model 的 route=plugin、预算夹到 110",
            model_seen == [("plugin", 110)], model_seen)
        chk("E-6a api.setting / api.load 经反向真的读到了（注入日志含默认值）",
            wait_until(lambda: any("INJECT ran greet=hi prev=" in x
                                   for x in LOG), 8),
            [x for x in LOG if "INJECT ran" in x][:2])
        ok_log = wait_until(lambda: any(
            x.startswith("PLUGIN[sb_ok] ") for x in LOG), 8)
        chk("E-6b api.log 的行以 PLUGIN[sb_ok] 开头", ok_log,
            [x for x in LOG if "PLUGIN[" in x][:4])
        h.on_message_all({"text": "沙箱消息样例", "chat_type": "group",
                          "chat_id": "99999", "sender_id": "10086",
                          "sender_name": "冒烟"})
        chk("E-7a on_message_all 后 sb_ok 收到消息（写了 store）",
            wait_until(lambda: h.data_load("sb_ok", "last_msg")
                       == "沙箱消息样例", 8),
            h.data_load("sb_ok", "last_msg"))
        h.observe_all({"text": "旁观样例", "chat_type": "group",
                       "chat_id": "99999", "sender_id": "10086",
                       "sender_name": "冒烟"})
        chk("E-7b observe_all 后 sb_ok 收到旁观（写了 store）",
            wait_until(lambda: h.data_load("sb_ok", "last_observe")
                       == "旁观样例", 8),
            h.data_load("sb_ok", "last_observe"))
        chk("E-8 store 后同进程侧 data_load 读得到（同一份数据目录）",
            h.data_load("sb_ok", "inject_seen") == "99999"
            and h.data_load("sb_ok", "sandboxed") is True,
            h.data_load("sb_ok", "sandboxed"))
        st = h.sandbox_state()
        chk("E-9 sandbox_state 形状（state/plugins/process）",
            st.get("enabled") is True and st.get("state") == "ready"
            and [x["name"] for x in st.get("plugins", [])] == ["sb_ok"]
            and x_loaded(st) and "pa" in st.get("process", []), st)
    finally:
        if sb is not None:
            try:
                sb.stop()
            except Exception:
                pass


def x_loaded(st):
    pl = st.get("plugins") or []
    return bool(pl) and pl[0].get("loaded") is True


# ---------------- P 组·权限 ----------------

def group_p():
    clean_user_dir()
    write_plugin("sb_nomsg", MF_SB_NOMSG, SB_NOMSG_PY)
    write_plugin("sb_nodecl", MF_SB_NODECL, SB_NODECL_PY)
    state_file({"sb_nomsg": True, "sb_nodecl": True})
    fake = _FakeDaemon()
    h = P.PluginHost(log_fn=LOG.append)
    h.daemon = fake
    h.load_all()
    sb = None
    try:
        h.sandbox_wait(20)
        sb = h.sandbox
        SBX.append(sb)
        wait_until(lambda: sb.state()["state"] == "ready", 25)
        h.sandbox_wait(20)
        st = h.sandbox_state()
        by = {x["name"]: x for x in st.get("plugins", [])}
        chk("P-1a sb_nodecl（不声明 permissions）加载失败",
            by.get("sb_nodecl", {}).get("loaded") is False
            and "未声明权限 hooks.message" in by.get("sb_nodecl", {}).get("error", ""),
            by)
        chk("P-1b 同批的 sb_nomsg 照常加载",
            by.get("sb_nomsg", {}).get("loaded") is True, by)
        p = sb.ping()
        chk("P-1c ping 的 loaded 只有 sb_nomsg",
            p.get("loaded") == ["sb_nomsg"], p)
        r = h.call_route("sb_nomsg", "probe", {})
        chk("P-2 api.send 没声明 message.send → denied 且是 PermissionError",
            isinstance(r, dict) and r.get("send_ok") is False
            and r.get("send_is_perm") is True
            and r.get("send_etype") == "denied", r)
        chk("P-3 假 daemon 的 send 没被调", fake.send_calls == [],
            fake.send_calls)
        n_deny = sum(1 for x in LOG if x.startswith(
            "PLUGIN_PERM_DENY name=sb_nomsg method=send "))
        chk("P-4 日志有 PLUGIN_PERM_DENY（同插件同方法只一行）", n_deny == 1,
            [x for x in LOG if "PERM_DENY" in x][:4])
        h.run_ticks(fake)
        chk("P-5 daemon.history 没声明 history.read → denied",
            wait_until(lambda: h.data_load("sb_nomsg", "hist_is_perm") is True
                       and h.data_load("sb_nomsg", "hist_etype") == "denied", 8),
            (h.data_load("sb_nomsg", "hist_is_perm"),
             h.data_load("sb_nomsg", "hist_etype")))
        chk("P-6 假 daemon 的 history 没被调", fake.history_calls == [],
            fake.history_calls)
        chk("P-7 日志有 daemon.history 的 DENY 行",
            any(x.startswith("PLUGIN_PERM_DENY name=sb_nomsg method=daemon.history ")
                for x in LOG), [x for x in LOG if "daemon.history" in x][:3])
        # 直接调 agent 侧执行器：不在沙箱名单里的插件名 → denied
        handler = sb._rev_handlers.get("send")
        err = None
        try:
            handler("ghost_x", {"chat_type": "group", "chat_id": "1",
                                "texts": ["x"]})
        except SB.SandboxError as e:
            err = e
        chk("P-8 执行器对名单外的插件名直接 denied（SandboxRemote）",
            isinstance(err, SB.SandboxRemote) and err.etype == "denied", repr(err))
        chk("P-9 unknown_plugin 的 DENY 日志带 reason",
            any("reason=unknown_plugin" in x for x in LOG),
            [x for x in LOG if "unknown_plugin" in x][:2])
    finally:
        if sb is not None:
            try:
                sb.stop()
            except Exception:
                pass


# ---------------- L 组·生命周期 ----------------

L_TIMING = {"START_TIMEOUT": 8, "PING_TIMEOUT": 3, "LOAD_TIMEOUT": 8,
            "TICK_TIMEOUT": 3, "ROUTE_TIMEOUT": 3, "MSG_TIMEOUT": 1.2,
            "BACKOFF": (0.4,) * 7, "HEALTHY_RESET": 3600,
            "GIVEUP_CRASHES": 3, "GIVEUP_WINDOW": 30, "STUCK_MSG_TIMEOUTS": 2}


def group_l():
    clean_user_dir()
    write_plugin("pa", {"name": "pa", "title": "同进程对照",
                       "default_enabled": False}, A_PY)
    write_plugin("sb_ok", MF_SB_OK, SB_OK_PY)
    state_file({"pa": True, "sb_ok": True})

    real_cls = P.qq_plugin_sandbox.PluginSandbox

    class _TimedSB(real_cls):
        """注入缩短的 timing 与显式 cmd（真宿主子进程）。"""

        def __init__(self, *a, **k):
            k.setdefault("timing", dict(L_TIMING))
            k.setdefault("cmd", [sys.executable, str(HOST_PY), "--parent-pid",
                                 str(os.getpid())])
            super().__init__(*a, **k)

    P.qq_plugin_sandbox.PluginSandbox = _TimedSB
    h = P.PluginHost(log_fn=LOG.append)
    h.daemon = _FakeDaemon()
    add_caps(h, [])
    sb = None
    try:
        h.load_all()
        h.sandbox_wait(20)
        sb = h.sandbox
        SBX.append(sb)
        chk("L-0 首次加载 ready",
            wait_until(lambda: sb.state()["state"] == "ready", 25), sb.state())
        h.sandbox_wait(20)
        old_pid = sb.state().get("pid")
        chk("L-0b 有宿主进程", bool(old_pid), sb.state())

        # 1) 杀掉宿主 → 自动重启 → 插件被重新装回（不经 load_all）
        kill_tree(old_pid)
        def _reloaded():
            st = sb.state()
            if st.get("state") != "ready" or st.get("pid") in (None, old_pid):
                return False
            try:
                return "sb_ok" in (sb.ping().get("loaded") or [])
            except SB.SandboxError:
                return False
        chk("L-1a 杀掉后自动重启（换了进程）", wait_until(_reloaded, 30),
            sb.state())
        h.sandbox_wait(20)
        chk("L-1b 重启后插件被装回（has_hook 与 ping 都有 sb_ok）",
            h.has_hook("sb_ok", "tick")
            and "sb_ok" in (sb.ping().get("loaded") or []), sb.state())
        inj = h.inject_all("group", "99999", sender_id="10086",
                           sender_name="重启")
        chk("L-1c inject_all 又拿得到 sb_ok 文本", "sbok-inject" in inj, inj)

        # 2) 反复崩满 → gave_up：分发面跳过、call_route 失败、同进程照常
        gave_up = wait_until(lambda: sb.state()["state"] == "gave_up"
                             or _kill_when_ready(sb), 40)
        chk("L-2a 快速崩满 → gave_up", sb.state()["state"] == "gave_up",
            sb.state())
        h.run_ticks(h.daemon)
        chk("L-2b gave_up 后分发面打 PLUGIN_SANDBOX_SKIP method=tick",
            any("PLUGIN_SANDBOX_SKIP method=tick" in x for x in LOG),
            [x for x in LOG if "PLUGIN_SANDBOX_SKIP" in x][-3:])
        r = h.call_route("sb_ok", "do", {})
        chk("L-2c gave_up 后 call_route 返回 {ok:False, 宿主未运行}",
            isinstance(r, dict) and r.get("ok") is False
            and "插件宿主未运行" in str(r.get("error")), r)
        inj2 = h.inject_all("group", "99999", sender_id="10086",
                            sender_name="放弃")
        chk("L-2d 同进程插件 a 照常工作（沙箱文本缺席）",
            "pa-inject" in inj2 and "sbok-inject" not in inj2, inj2)

        # 3) 再调一次 load_all() 恢复
        h.load_all()
        h.sandbox_wait(20)
        chk("L-3a load_all 后恢复 ready",
            wait_until(lambda: sb.state()["state"] == "ready", 25), sb.state())
        h.sandbox_wait(20)
        inj3 = h.inject_all("group", "99999", sender_id="10086",
                            sender_name="恢复")
        chk("L-3b 恢复后 sb_ok 文本回来了", "sbok-inject" in inj3, inj3)

        # 4) 名单变空（停用 sb_ok）→ 沙箱停止、无残留进程
        state_file({"pa": True, "sb_ok": False})
        h.load_all()
        h.sandbox_wait(10)
        ok_stop = wait_until(lambda: sb.state()["state"] == "stopped"
                             and sb.state().get("pid") is None, 10)
        chk("L-4a 名单空 → 沙箱 stop（state=stopped、pid=None）", ok_stop,
            sb.state())
        chk("L-4b 分发表清空（不再向沙箱分发）",
            h._sb_hooks == {} and h._sb_list == [],
            (h._sb_hooks, h._sb_list))
        chk("L-4c 无残留宿主进程",
            sb._proc is None or sb._proc.poll() is not None)
    finally:
        P.qq_plugin_sandbox.PluginSandbox = real_cls
        if sb is not None:
            try:
                sb.stop()
            except Exception:
                pass


def _kill_when_ready(sb):
    """gave_up 用：ready 就杀一次；返回是否已进入 gave_up。"""
    st = sb.state()
    if st["state"] == "gave_up":
        return True
    if st["state"] == "ready" and st.get("pid"):
        kill_tree(st["pid"])
    return False


# ---------------- 主流程 ----------------

def main():
    setup_note = "p16d2 临时目录: %s" % _TMP
    print("# " + setup_note)
    try:
        for fn in (group_t, group_s, group_a, group_r, group_e, group_p,
                   group_l):
            try:
                fn()
            except Exception as e:
                import traceback
                chk("%s 组未完成" % fn.__name__.replace("group_", "").upper(),
                    False, "异常 %r" % e)
                traceback.print_exc()
    finally:
        # 收尾：先停沙箱，再补刀直接起的子进程；核对无残留；删临时目录
        for sb in SBX:
            try:
                sb.stop()
            except Exception:
                pass
        # 杀进程在后台线程里做：等它们做完再核对残留、再删临时目录
        wait_until(lambda: all(p.poll() is not None
                               for sb in SBX
                               for p in getattr(sb, "_retired", [])),
                   timeout=30, interval=0.1)
        for p in EXTRA_PROCS:
            try:
                if p.poll() is None:
                    kill_tree(p.pid)
            except Exception:
                pass
        # 兜底清理自己的孩子：停机窗口里重启线程可能刚 Popen 出一个未登记
        # 的宿主（检查 state==backoff 与真正拉起之间没有再核对），按
        # 「--parent-pid＝本冒烟 pid」精确清掉，否则它握着 stderr 的继承
        # 句柄、临时目录要等它退出才删得掉。列举失败也算没清干净（D2 审查
        # 必-3：不能把「没取到」当成「没有残留」悄悄放过）
        left = None
        list_failed = False
        try:
            for _ in range(10):
                pids = _list_host_children(os.getpid())
                if pids is None:
                    # 没取到≠没有残留：照实报失败，不猜（也不能把这句说明
                    # 当成进程号列表去迭代——2026-12-07 就这样报过错不对题的错）
                    list_failed = True
                    break
                if not pids:
                    left = None
                    break
                for pid in pids:
                    kill_tree(pid)
                time.sleep(0.3)
                left = pids
            if list_failed:
                left = ("列举宿主进程失败（重试后 PowerShell 仍没返回结果；"
                        "没取到不算没有残留）")
            elif left:
                # 还留在进程表里的逐个看退出码：已经结束、只是在等挂起的读写
                # 收尾的进程会继续留在进程表里几秒，不算残留
                info = []
                for pid in left:
                    code = _proc_exit_code(pid)
                    try:
                        os.kill(int(pid), 9)
                        res = "再次发出了结束信号"
                    except OSError as e:
                        res = "结束信号发不出去 winerror=%s" % (
                            getattr(e, "winerror", None),)
                    info.append((pid, code, res))
                time.sleep(1.0)
                still = _list_host_children(os.getpid())
                if still == []:
                    print("# Z-0 说明：下列宿主进程在补刀后才慢慢退出（进程号, 退出码, "
                          "处置）：%s" % (info,))
                    left = None
                else:
                    left = ("仍在进程表里：%s；之后仍在：%s（进程号, 退出码；"
                            "259＝还在运行，None＝打不开）" % (info, still))
        except Exception as e:
            left = "异常 %r" % (e,)
        chk("Z-0 兜底清理：本冒烟名下没有残留的宿主进程", not left, left)
        time.sleep(0.3)
        residue = []
        for sb in SBX:
            for proc in [getattr(sb, "_proc", None)] + \
                    list(getattr(sb, "_retired", [])):
                try:
                    if proc is not None and proc.poll() is None:
                        residue.append(proc.pid)
                except OSError:
                    residue.append(getattr(proc, "pid", "?"))
        chk("Z-1 全部宿主子进程无残留", not residue, residue)
        # 关掉本进程握着的句柄，否则 Windows 删不掉临时目录：
        #   usage_log.jsonl（qq_bot_agent import 时打开的 logging FileHandler）
        #   plugin_host.log（Popen.__init__ 把传入的 stderr 文件对象存在
        #   proc.stderr 上；stop() 只关 stdin/stdout，且 _reader 线程的
        #   args=(proc, gen) 会一直引用已停止的 Popen——父进程侧的 stderr
        #   句柄要在这里显式关，D1 骨架的这个句柄保持行为已在终报单列）
        for sb in SBX:
            procs = []
            proc = getattr(sb, "_proc", None)
            if proc is not None:
                procs.append(proc)
            rd = getattr(sb, "_reader", None)
            for a in getattr(rd, "_args", ()) or ():
                if hasattr(a, "stderr"):
                    procs.append(a)
            for proc in procs:
                try:
                    if getattr(proc, "stderr", None) is not None:
                        proc.stderr.close()
                except Exception:
                    pass
        for mod_name in ("qq_bot_agent",):
            mod = sys.modules.get(mod_name)
            lg = getattr(mod, "_usage_log", None)
            if lg is not None:
                for h in list(lg.handlers):
                    try:
                        h.close()
                    except Exception:
                        pass
                    try:
                        lg.removeHandler(h)
                    except Exception:
                        pass
        # rmtree 带重试：子进程刚死时句柄释放有延迟（Windows 常见）
        for _attempt in range(4):
            try:
                shutil.rmtree(_TMP)
                break
            except OSError:
                time.sleep(0.5)
        else:
            # 删不净：先把仍挂着的宿主进程号打出来，再把仍握着临时目录里
            # 文件的打开对象与引用者类型打出来（诊断用）
            print("RMTREE_FAIL 本冒烟名下仍活着的宿主进程号：%s"
                  % (_list_host_children(os.getpid()),))
            import gc as _gc
            for o in _gc.get_objects():
                nm = getattr(o, "name", None)
                if isinstance(nm, str) and nm.startswith(_TMP):
                    try:
                        refs = _gc.get_referrers(o)
                        kinds = []
                        for rf in refs[:8]:
                            kinds.append(type(rf).__name__ + ":"
                                         + str(getattr(rf, "__qualname__",
                                                       getattr(rf, "__name__", ""))[:60]))
                        print("OPEN-FILE-DIAG %s referrers=%s"
                              % (os.path.relpath(nm, _TMP), kinds))
                    except Exception:
                        pass
            shutil.rmtree(_TMP, ignore_errors=True)
    total = len(fails)
    print("汇总：%d 项失败" % total)
    sys.exit(1 if total else 0)


if __name__ == "__main__":
    main()
