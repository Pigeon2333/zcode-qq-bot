# -*- coding: utf-8 -*-
r"""内置四插件迁沙箱冒烟（WP-16 D4：weather / qq_status / member_profiles / env_pulse）。

分组：
  S 组  静态：四个 manifest 都有 "sandbox": true 且 JSON 合法；weather /
        member_profiles / env_pulse 不再 import qq_bot_agent（env_pulse 的
        老宿主兼容退路必须包在「api 没有 owner_qq 属性」的分支里）；
        member_profiles 不再出现 GROUP_WL_PATH 与 call_glm_with_fallback；
        四个文件行尾与改动前一致（字节级分类：纯 LF / 纯 CRLF）；四个插件
        里每处 subprocess.run / Popen 都带 stdin=…，os.system / os.popen /
        close_fds=False 不出现（迁移前普查：四个插件都没有起子进程的地方，
        本断言恒过）。另钉主会话的修补：weather 的 register 在沙箱里调用
        _kick_refresh（S-12）；两处起线程失败要复位「正在跑」标志
        （S-13 / S-14）；member_profiles 的 _save 经 os.replace 原子替换（S-15）。
  W 组  weather 不阻塞（进程内，不起宿主）：假 api + 假 _https_json（睡
        1.5 秒），首次注入 0.5 秒内返回空串；后台刷新完成后文案与 _line()
        拼出来的一致；过期 2 小时先用旧文案并发起刷新、4 小时返回空串；
        _kick_refresh 一分钟只发起一次；sandboxed=False 时照旧等待；两种
        模式下 context_line() 与 _context_block() 行为一致。
  M 组  member_profiles（进程内）：_block 输出与 改动前基线（提交 88041ca）导出版逐字节相同；
        _review_tick 0.5 秒内返回、10 秒内画像文件多出一个成员、call_model
        收到的 route 与消息列表和改动前 call_glm_with_fallback 收到的一致、
        history 只问白名单里的群；上一轮没跑完时再调不再起线程；_save
        成功后不留 .tmp、替换一直被拒时不抛异常且旧画像原样保留（M-8）。
  E 组  env_pulse（进程内）：主人私聊出块（与 改动前基线（提交 88041ca）导出版逐字节相同）、
        别人与群聊都是空串且群聊不问 owner_qq。
  Q 组  qq_status（进程内）：api._host 访问即抛 AttributeError → host_ok
        True；daemon 有 set_qq_status → True；daemon 是 None → False。
  B 组  真沙箱端到端（真 PluginSandbox＋真 qq_plugin_host.py，脚本模式）：
        四个插件复制到临时内置目录，BUILTIN_DIR / USER_DIR / STATE_PATH 指
        临时目录，总开关开 → 全部 is_sandbox 且 loaded；主人私聊注入里有
        env_pulse 与 member_profiles 的块（member_profiles 的块与同进程模式
        逐字节相同）；qq_status 三条 route（load_cfg host_ok=True / set_now
        调到假 daemon / save_cfg 写进临时 app_config.json）；weather 注入
        2 秒内返回、state 一直 ready、crashes 不增；run_ticks 后 member_profiles
        的 call_model 桩被调到、tick 调用 1 秒内返回；杀掉宿主自动重启后
        四个插件被重新装回。
  R 组  总开关关：四个插件全部同进程加载（hooks 里有、is_sandbox False）；
        另钉「只同进程加载」开关 process_only（评测 / 工具进程用）：总开关
        开着也不拉宿主（R-5）。
        env_pulse / member_profiles / qq_status 输出与 B 组相同；weather 走
        等待路径（sandboxed False；无城市配置 → 一次网络也不碰）。
  Z 组  收尾：无残留宿主进程、临时目录已删。

隔离（照 _smoke_plugin_perms.py / _smoke_plugin_sandbox_host.py 的做法）：
import 被测模块之前把 QQBOT_DATA_DIR 指到一次性临时目录（%TEMP%\qqbot_audit
下、p16d4_ 前缀）；插件模块用 importlib.util.spec_from_file_location 按路径
加载；sys.dont_write_bytecode = True；进程内用例全部打桩（weather 的
_https_json 一律替换掉，绝不联网）；真沙箱用例的宿主子进程在 finally 里
杀干净（kill 用被测模块的 qq_plugin_sandbox.kill_tree，不走 taskkill）；
跑完删临时目录、仓库里不留 __pycache__。改动前基线用
git archive <改动前基线提交> plugins/qq-bot/scripts/plugins 导出到临时目录对比（基线钉在提交 88041ca，不跟 HEAD 走）。

用法：python BOT_REPORTS/_smoke_plugin_sandbox_builtin.py
"""
import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import importlib.util

# ---- 隔离先行：被测模块 import 之前把数据目录与字节码环境定死 ----
_AUDIT = os.path.join(os.environ.get("TEMP") or tempfile.gettempdir(),
                      "qqbot_audit")
os.makedirs(_AUDIT, exist_ok=True)
_TMP = tempfile.mkdtemp(prefix="p16d4_smoke_", dir=_AUDIT)
os.environ["QQBOT_DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"
sys.dont_write_bytecode = True

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "plugins" / "qq-bot" / "scripts"
HOST_PY = SCRIPTS / "qq_plugin_host.py"
PLUGDIR = SCRIPTS / "plugins"
sys.path.insert(0, str(SCRIPTS))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

DATA = os.path.join(_TMP, "data")
# 改动前基线钉在迁移之前的那个提交，不跟着 HEAD 走：提交之后再拿 HEAD 当基线，
# 对比的就是 D4 自己——M① 的模型调用对照会直接变红（旧代码已是新写法，不再调
# 模型），其余对比则恒过、等于白测（2026-12-08 入库当晚就红过）。以后要是有人
# 有意改了这四个插件的行为，把这里的提交号往前挪或改掉对应断言。
BASELINE_COMMIT = "88041ca"
HEAD_PLUGINS = os.path.join(_TMP, "head", "plugins", "qq-bot", "scripts",
                            "plugins")
FOUR = ("weather", "qq_status", "member_profiles", "env_pulse")

# 基线导出（只导出 plugins 目录）：改动前基线（行尾对比、M① / E 逐字节对比）。
# 找不到这个提交（比如浅克隆）时下面 M-1 / E-1 会红并写明原因，不悄悄跳过。
r_arch = subprocess.run(
    ["git", "--no-optional-locks", "archive", BASELINE_COMMIT,
     "plugins/qq-bot/scripts/plugins"],
    cwd=str(REPO), capture_output=True)
if r_arch.returncode == 0:
    with tarfile.open(fileobj=io.BytesIO(r_arch.stdout)) as tf:
        tf.extractall(os.path.join(_TMP, "head"), filter="data")

import qq_plugins as P             # noqa: E402
import qq_plugin_sandbox as SB     # noqa: E402

# qq_plugins 的路径常量换成临时目录里的（隔离双保险）
P.DATA_DIR = DATA
P.STATE_PATH = os.path.join(DATA, "plugins_state.json")
P.BUILTIN_DIR = os.path.join(DATA, "plugins_builtin_empty")
P.USER_DIR = os.path.join(DATA, "plugins_user")
os.makedirs(P.BUILTIN_DIR, exist_ok=True)
os.makedirs(P.USER_DIR, exist_ok=True)

# ---- 假 qq_bot_agent 全程预置在 sys.modules 里 ----
# 用途一：M 组里跑 改动前基线（提交 88041ca）导出版的 member_profiles._review（旧代码要 import 它、
# 读群白名单并调 call_glm_with_fallback）；用途二：E 组里 改动前基线（提交 88041ca）导出版的
# env_pulse._owner_qq() 旧签名（无参）会 import 它。必须预置的另一个原因：
# 真 qq_bot_agent 一被 import 就会打开 usage_log.jsonl 的 FileHandler，句柄
# 不关 Windows 删不掉临时目录（隔离铁律：绝不真导入它）。
_FAKE_AGENT = types.ModuleType("qq_bot_agent")
_FAKE_AGENT.GROUP_WL_PATH = os.path.join(DATA, "group_wl.json")
_FAKE_AGENT.OLD_CALLS = []


def _fake_load_json_const(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _fake_cgwf(messages, fallback="", route="plugin"):
    _FAKE_AGENT.OLD_CALLS.append(json.loads(json.dumps(messages)))
    return (None, M_JSON)


_FAKE_AGENT.load_json_const = _fake_load_json_const
_FAKE_AGENT.call_glm_with_fallback = _fake_cgwf
_FAKE_AGENT.owner_qq = lambda: "10086"
sys.modules["qq_bot_agent"] = _FAKE_AGENT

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
    """结束一个进程及其后代：用被测模块自己的实现（taskkill 在本机会整段
    失灵，测试里直接调它会让用例随环境变红）。"""
    try:
        SB.kill_tree(int(pid))
    except Exception:
        pass


def load_plugin_mod(mod_name, py_path):
    """按路径加载插件模块（不碰真实插件目录的 import 缓存语义）。"""
    spec = importlib.util.spec_from_file_location(mod_name, str(py_path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def wt(name):
    """工作区插件的 plugin.py 路径。"""
    return PLUGDIR / name / "plugin.py"


def head(name):
    """改动前基线（提交 88041ca）导出版插件的 plugin.py 路径（导出失败返回 None）。"""
    p = pathlib.Path(HEAD_PLUGINS) / name / "plugin.py"
    return p if p.is_file() else None


def write_data_file(rel, obj):
    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, rel), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def set_app_config(**kw):
    os.makedirs(DATA, exist_ok=True)
    cfg = {"owner_qq": "10086"}
    cfg.update(kw)
    with open(os.path.join(DATA, "app_config.json"), "w",
              encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)


def state_file(enabled_map, settings=None):
    os.makedirs(DATA, exist_ok=True)
    with open(P.STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"enabled": enabled_map, "settings": settings or {}}, f,
                  ensure_ascii=False)


# 固定画像样本（假号、虚构昵称与画像）
PROFILES_FIXTURE = {"members": {
    "10086": {"name": "测试主人", "note": "喜欢简洁直接的回答",
              "groups": ["555001"], "updated": 1700000000},
    "777001": {"name": "测试甲", "note": "群里的摄影担当，周末常组织外拍",
               "groups": ["555001"], "updated": 1700000000},
    "777002": {"name": "测试乙", "note": "刚加入的新人，在自我介绍",
               "groups": [], "updated": 1700000000},
}}
PROFILES_JSON_TEXT = json.dumps(PROFILES_FIXTURE, ensure_ascii=False, indent=2)


def reset_profiles():
    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, "member_profiles.json"), "w",
              encoding="utf-8", newline="\n") as f:
        f.write(PROFILES_JSON_TEXT)


# ============================================================ S 组·静态
def group_s():
    for n in FOUR:
        try:
            mf = json.loads((PLUGDIR / n / "manifest.json").read_text(
                encoding="utf-8"))
            ok = mf.get("sandbox") is True
        except Exception as e:
            mf, ok = {}, False
            chk("S-? %s manifest 读取异常" % n, False, repr(e))
        chk("S-%s manifest JSON 合法且 sandbox=true" % n, ok, mf.get("sandbox"))
    srcs = {n: wt(n).read_text(encoding="utf-8") for n in FOUR}

    def has_agent_import(src):
        return re.search(r"^\s*import\s+qq_bot_agent\b", src, re.M) is not None

    chk("S-5 weather 不再 import qq_bot_agent", not has_agent_import(srcs["weather"]))
    chk("S-6 member_profiles 不再 import qq_bot_agent",
        not has_agent_import(srcs["member_profiles"]))
    # env_pulse：仅允许一处，且必须包在「api 没有 owner_qq 属性」的分支里
    tree = __import__("ast").parse(srcs["env_pulse"])
    imports = [nd for nd in __import__("ast").walk(tree)
               if isinstance(nd, __import__("ast").Import)
               and any(a.name == "qq_bot_agent" for a in nd.names)]
    ok7 = False
    if len(imports) == 1:
        # 找包含它的 If 节点：父链上最近的 If，test 必须是 hasattr(api,…owner_qq…)
        parent = {}
        for nd in __import__("ast").walk(tree):
            for ch in __import__("ast").iter_child_nodes(nd):
                parent[ch] = nd
        cur = imports[0]
        while cur in parent:
            cur = parent[cur]
            if isinstance(cur, __import__("ast").If):
                t = cur.test
                names = [c.attr if isinstance(c, __import__("ast").Attribute)
                         else getattr(c, "id", "")
                         for c in __import__("ast").walk(t)
                         if isinstance(c, (__import__("ast").Attribute,
                                           __import__("ast").Name))]
                consts = [str(c.value) for c in __import__("ast").walk(t)
                          if isinstance(c, __import__("ast").Constant)]
                ok7 = "hasattr" in names and "owner_qq" in consts
                break
    chk("S-7 env_pulse 的 qq_bot_agent 退路包在 hasattr(api, \"owner_qq\") 分支里",
        ok7, len(imports))
    chk("S-8 member_profiles 不再出现 GROUP_WL_PATH / call_glm_with_fallback",
        "GROUP_WL_PATH" not in srcs["member_profiles"]
        and "call_glm_with_fallback" not in srcs["member_profiles"])

    # 行尾字节级：仓库 core.autocrlf=true，git archive 会把 blob 的 LF 涂抹成
    # CRLF，不能拿导出物当行尾基线——这里按改前实测的字节分类断言：
    # 四个 plugin.py 纯 LF（一个 \r 都没有）；manifest 三个纯 CRLF 且恰好多出
    # "sandbox": true 这一行（15/15/17 → 16/16/18），qq_status 的纯 LF 且 14 → 15。
    def le_stats(b):
        crlf = b.count(b"\r\n")
        lf = b.count(b"\n")
        return ("CRLF" if crlf == lf and crlf > 0
                else ("LF" if crlf == 0 else "MIXED")), crlf, lf

    EXPECT_LE = {  # (plugin, kind) → (期望分类, 期望 \n 行数)
        ("weather", "py"): ("LF", None),
        ("weather", "mf"): ("CRLF", 16),
        ("qq_status", "py"): ("LF", None),
        ("qq_status", "mf"): ("LF", 15),
        ("member_profiles", "py"): ("LF", None),
        ("member_profiles", "mf"): ("CRLF", 16),
        ("env_pulse", "py"): ("LF", None),
        ("env_pulse", "mf"): ("CRLF", 18),
    }
    ok9, det9 = True, []
    for n in FOUR:
        for kind, path in (("py", wt(n)),
                           ("mf", PLUGDIR / n / "manifest.json")):
            sc, cc, lc = le_stats(path.read_bytes())
            es, el = EXPECT_LE[(n, kind)]
            if sc != es or (el is not None and lc != el):
                ok9 = False
                det9.append("%s/%s: %s %d 行（期望 %s %s）"
                            % (n, kind, sc, lc, es, el))
    chk("S-9 四个插件八个文件行尾与改前一致（字节级：py 纯 LF、manifest"
        " 分类不变且恰好多一行）", ok9, det9)

    # 起子进程普查：没有 subprocess / Popen / os.system / os.popen / close_fds
    bad = []
    for n in FOUR:
        s = srcs[n]
        for pat in ("subprocess", "os.system", "os.popen", "Popen",
                    "close_fds"):
            if pat in s:
                bad.append("%s 含 %s" % (n, pat))
    chk("S-10 四个插件都没有起子进程的地方（普查结果：没有）"
        "——stdin 断言恒过，无需要补 DEVNULL 的调用点", not bad, bad)
    chk("S-10b 说明：普查未发现 subprocess.run / Popen / os.system / os.popen，"
        "四个插件均为 ctypes+stdlib 直读或 http.client / 文件直写", True)

    ok_syn, det_syn = True, []
    for n in FOUR:
        try:
            __import__("ast").parse(srcs[n])
            __import__("ast").parse((PLUGDIR / n / "manifest.json").read_text(
                encoding="utf-8"))
        except Exception as e:
            ok_syn = False
            det_syn.append("%s: %r" % (n, e))
    chk("S-11 四个 plugin.py 与 manifest 语法合法（ast.parse）", ok_syn, det_syn)

    # ---- 主会话修补的钉子（D4 审查应-2 / 应-3 与小项）----
    ast = __import__("ast")
    t_mp = ast.parse(srcs["member_profiles"])
    t_wt = ast.parse(srcs["weather"])

    def _funcs(tree, name):
        return [nd for nd in ast.walk(tree)
                if isinstance(nd, ast.FunctionDef) and nd.name == name]

    def _attr_calls(root, attr):
        return [nd for nd in ast.walk(root)
                if isinstance(nd, ast.Call) and isinstance(nd.func, ast.Attribute)
                and nd.func.attr == attr]

    def _inside_try(tree, node):
        for tr in [x for x in ast.walk(tree) if isinstance(x, ast.Try)]:
            for desc in ast.walk(tr):
                if desc is node:
                    return tr
        return None

    def _assigns_false(tr, key):
        for h in tr.handlers:
            for nd in ast.walk(h):
                if isinstance(nd, ast.Assign) and any(
                        isinstance(t, ast.Subscript)
                        and isinstance(t.slice, ast.Constant)
                        and t.slice.value == key for t in nd.targets) \
                        and isinstance(nd.value, ast.Constant) \
                        and nd.value.value is False:
                    return True
        return False

    # 应-2：weather 的 register 在沙箱里要后台预取一次（没有专断言，改坏不红）
    ok12, det12 = False, "register 里找不到"
    for fn in _funcs(t_wt, "register"):
        for ifs in [x for x in ast.walk(fn) if isinstance(x, ast.If)]:
            if any(isinstance(nd, ast.Call) and isinstance(nd.func, ast.Name)
                   and nd.func.id == "_sandboxed" for nd in ast.walk(ifs.test)) \
                    and any(isinstance(nd, ast.Call)
                            and isinstance(nd.func, ast.Name)
                            and nd.func.id == "_kick_refresh"
                            for nd in ast.walk(ifs)):
                ok12 = True
    chk("S-12 weather 的 register 在沙箱里调用 _kick_refresh（后台预取）", ok12, det12)

    # 小项：两处起线程失败要复位「正在跑」标志
    ok13, det13 = False, []
    fns = _funcs(t_wt, "_kick_refresh")
    starts = _attr_calls(fns[0], "start") if fns else []
    if len(starts) == 1:
        tr = _inside_try(t_wt, starts[0])
        ok13 = tr is not None and _assigns_false(tr, "running")
    chk("S-13 weather 起线程失败时复位 _REFRESH[\"running\"]", ok13, len(starts))
    ok14 = False
    fns = _funcs(t_mp, "_review_tick")
    starts = _attr_calls(fns[0], "start") if fns else []
    if len(starts) == 1:
        tr = _inside_try(t_mp, starts[0])
        ok14 = tr is not None and _assigns_false(tr, "running")
    chk("S-14 member_profiles 起线程失败时复位 _JOB[\"running\"]", ok14, len(starts))

    # 应-3：_save 原子替换（临时文件＋os.replace），不再直接覆盖写
    ok15, det15 = False, "找不到 _save"
    fns = _funcs(t_mp, "_save")
    if fns:
        replaces = [c for c in _attr_calls(fns[0], "replace")
                    if isinstance(c.func.value, ast.Name) and c.func.value.id == "os"]
        ok15 = (len(replaces) == 1 and 'PROFILES_PATH + ".tmp"' in srcs["member_profiles"]
                and "pathlib.Path(PROFILES_PATH).write_text" not in srcs["member_profiles"])
        det15 = "os.replace 调用 %d 处" % len(replaces)
    chk("S-15 member_profiles 的 _save 经 os.replace 原子替换、不再直接覆盖写", ok15, det15)


# ============================================================ W 组·weather 不阻塞
CITY = "春之城"
BLOCK_HEAD = "\n\n## 当前天气（所在地实况，可自然引用，不必每次都提）\n- %s"

FAKE_GEO = {"results": [{"latitude": 31.0, "longitude": 121.0}]}
FAKE_WX = {"current_weather": {"weathercode": 61, "temperature": 21.5,
                               "windspeed": 9.4}}


class FakeApiW:
    def __init__(self, sandboxed=True):
        self.sandboxed = sandboxed
        self.logs = []

    def setting(self, key, default=None):
        return CITY if key == "city" else default

    def log(self, msg):
        self.logs.append(str(msg))


def group_w():
    mod = load_plugin_mod("p16d4_weather_w", wt("weather"))
    if not all(hasattr(mod, a) for a in ("_SNAP", "_REFRESH", "_line_fast",
                                         "_kick_refresh", "_sandboxed")):
        chk("W-0 模块带沙箱路径的新成员（_SNAP/_REFRESH/_line_fast/_kick_refresh）",
            False, [a for a in ("_SNAP", "_REFRESH", "_line_fast",
                                "_kick_refresh") if not hasattr(mod, a)])
        return
    chk("W-0 模块带沙箱路径的新成员（_SNAP/_REFRESH/_line_fast/_kick_refresh）", True)

    def reset_state():
        mod._CACHE.update(city="", geo=None, geo_ts=0.0, text="", text_ts=0.0)
        mod._SNAP["v"] = None
        mod._REFRESH["running"] = False
        mod._REFRESH["started"] = 0.0

    def fake_https(host, path, timeout=8):
        time.sleep(1.5)
        return FAKE_GEO if "geocoding" in host else FAKE_WX

    api_sb = FakeApiW(sandboxed=True)
    mod._API = api_sb
    mod._https_json = fake_https

    # ① 首次注入：无缓存、不等待 → 0.5 秒内返回空串
    reset_state()
    t0 = time.time()
    s1 = mod._context_block()
    dt = time.time() - t0
    chk("W-1 沙箱模式首次注入 0.5 秒内返回空串（不等待）",
        s1 == "" and dt < 0.5, "%.2fs %r" % (dt, s1[:40]))

    # ② 等后台刷新完成 → 文案与同进程模式 _line() 拼出来的一致
    got_snap = wait_until(lambda: mod._SNAP["v"] is not None, 5)
    expected = mod._line()
    s2 = mod._context_block()
    chk("W-2 后台刷新完成后注入文案与 _line() 的一致",
        got_snap and s2 != "" and s2 == BLOCK_HEAD % expected,
        (mod._SNAP["v"], s2[:60], expected[:40]))

    # ③ 快照 2 小时前 → 立刻返回旧文案并再次发起刷新；4 小时前 → 空串
    mod._REFRESH["running"] = False
    mod._REFRESH["started"] = 0.0
    old_text = "旧文案 %s" % expected
    mod._SNAP["v"] = (CITY, old_text, time.time() - 7200)
    t0 = time.time()
    s3 = mod._context_block()
    dt3 = time.time() - t0
    refreshed = wait_until(
        lambda: mod._SNAP["v"] is not None and mod._SNAP["v"][1] != old_text, 6)
    chk("W-3a 过期 2 小时：立刻返回旧文案（过期先用旧的）并发起了刷新",
        s3 == BLOCK_HEAD % old_text and dt3 < 0.5 and refreshed,
        "%.2fs %r refreshed=%s" % (dt3, s3[:40], refreshed))
    mod._REFRESH["running"] = False
    mod._REFRESH["started"] = 0.0
    mod._SNAP["v"] = (CITY, old_text, time.time() - 14400)
    t0 = time.time()
    s4 = mod._context_block()
    dt4 = time.time() - t0
    chk("W-3b 过期 4 小时：返回空串", s4 == "" and dt4 < 0.5,
        "%.2fs %r" % (dt4, s4[:40]))

    # ④ _https_json 永远抛异常：一分钟内只发起一次
    def raiser(host, path, timeout=8):
        raise OSError("冒烟：网络不可用")

    calls = []
    orig_job = mod._refresh_job

    def counting_job():
        calls.append(1)
        orig_job()

    mod._https_json = raiser
    mod._refresh_job = counting_job
    try:
        mod._CACHE.update(text="", text_ts=0.0)   # 清缓存：刷新必须真去敲网络（撞 raiser）
        mod._REFRESH["running"] = False
        mod._REFRESH["started"] = 0.0
        mod._SNAP["v"] = (CITY, old_text, time.time() - 7200)
        for _ in range(5):
            mod._kick_refresh()
        wait_until(lambda: len(calls) >= 1, 2)
        time.sleep(0.3)
        chk("W-4 网络恒失败时连续 5 次 _kick_refresh 只发起 1 次（60 秒节流）",
            len(calls) == 1, len(calls))
    finally:
        mod._refresh_job = orig_job
        mod._https_json = fake_https

    # ⑤ sandboxed=False：_context_block 等 _line() 跑完（≥1.4 秒）并返回文案
    reset_state()
    api_same = FakeApiW(sandboxed=False)
    mod._API = api_same
    t0 = time.time()
    s5 = mod._context_block()
    dt5 = time.time() - t0
    chk("W-5 同进程模式照旧等待（≥1.4 秒）并返回文案——行为不变",
        s5 != "" and dt5 >= 1.4, "%.2fs %r" % (dt5, s5[:40]))

    # ⑥ context_line()：沙箱模式不等待、同进程模式等待
    mod._REFRESH["running"] = False
    mod._REFRESH["started"] = 0.0
    mod._SNAP["v"] = (CITY, s5, time.time())
    mod._API = FakeApiW(sandboxed=True)
    t0 = time.time()
    cl_fast = mod.context_line()
    dtf = time.time() - t0
    chk("W-6a 沙箱模式 context_line() 不等待（<0.5 秒）",
        cl_fast.startswith("（你所在地【%s】现在的天气：" % CITY) and dtf < 0.5,
        "%.2fs %r" % (dtf, cl_fast[:40]))
    mod._CACHE.update(text="", text_ts=0.0)
    mod._SNAP["v"] = None
    mod._API = api_same
    t0 = time.time()
    cl_wait = mod.context_line()
    dtw = time.time() - t0
    chk("W-6b 同进程模式 context_line() 等待（≥1.4 秒）",
        cl_wait.startswith("（你所在地【%s】现在的天气：" % CITY) and dtw >= 1.4,
        "%.2fs %r" % (dtw, cl_wait[:40]))


# ============================================================ M 组·member_profiles
M_JSON = '{"777009": {"name": "测试丙", "note": "冒烟样例：群里最热心的人"}}'


class FakeApiM:
    """member_profiles 的假 api：enabled_groups / call_model / setting / log。"""

    def __init__(self, slow=0.0):
        self.slow = slow
        self.calls = []      # (messages, route)
        self.logs = []
        self.settings = []

    def enabled_groups(self):
        return ["555001"]

    def call_model(self, messages, route="plugin", budget_sec=None):
        self.calls.append((json.loads(json.dumps(messages)), route))
        if self.slow:
            time.sleep(self.slow)
        return M_JSON

    def setting(self, key, default=None):
        self.settings.append((key, default))
        return default

    def log(self, msg):
        self.logs.append(str(msg))


class FakeDaemonM:
    """假 daemon：history 记录并返回固定几条（虚构昵称与发言）。"""

    def __init__(self):
        self.hist_calls = []

    def history(self, chat_type, chat_id, limit=30):
        self.hist_calls.append((str(chat_type), str(chat_id), int(limit)))
        return [
            {"sender_id": "777001", "sender_name": "测试甲",
             "text": "今天外拍的照片修完了", "is_bot": False},
            {"sender_id": "777002", "sender_name": "测试乙",
             "text": "周末一起爬山吗", "is_bot": False},
            {"sender_id": "10086", "sender_name": "测试主人",
             "text": "大家记得多喝水", "is_bot": False},
        ]


def group_m():
    mod_new = load_plugin_mod("p16d4_member_new", wt("member_profiles"))
    hp = head("member_profiles")
    if hp is None:
        chk("M-1 改动前基线（提交 88041ca）导出版存在（git archive）", False, HEAD_PLUGINS)
        return
    mod_old = load_plugin_mod("p16d4_member_old", hp)

    # ① _block 输出与改动前逐字节相同（同一份画像文件）
    reset_profiles()
    combos = [("group", "555001", "777001", "测试甲"),
              ("private", "10086", "10086", "测试主人"),
              ("group", "555001", "10086", "测试主人"),
              ("group", "555002", "777002", "测试乙")]
    ok1, det1 = True, []
    for ct, cid, sid, sname in combos:
        a = mod_old._block(ct, cid, sender_id=sid, sender_name=sname)
        b = mod_new._block(ct, cid, sender_id=sid, sender_name=sname)
        if a != b:
            ok1 = False
            det1.append((ct, cid, repr(a)[:60], repr(b)[:60]))
    nonempty = mod_new._block("private", "10086", sender_id="10086",
                              sender_name="测试主人") != ""
    chk("M-1 _block 输出与 改动前基线（提交 88041ca）导出版逐字节相同（4 组场景）",
        ok1 and nonempty, det1)

    # ② 定时回调只起后台线程；模型调用走 api.call_model
    if not hasattr(mod_new, "_review_tick"):
        chk("M-0 模块带 _review_tick（定时回调壳）", False)
        return
    chk("M-0 模块带 _review_tick（定时回调壳）", True)

    write_data_file("group_wl.json", {"groups": ["555001"]})
    _FAKE_AGENT.OLD_CALLS.clear()
    old_calls = _FAKE_AGENT.OLD_CALLS

    d_old, d_new = FakeDaemonM(), FakeDaemonM()
    api = FakeApiM()
    mod_new._API = api
    mod_old._API = None

    reset_profiles()
    mod_old._review(d_old)
    old_file = pathlib.Path(os.path.join(DATA, "member_profiles.json")
                            ).read_bytes()
    reset_profiles()
    t0 = time.time()
    mod_new._review_tick(d_new)
    dt = time.time() - t0
    updated = wait_until(
        lambda: _has_member(os.path.join(DATA, "member_profiles.json"),
                            "777009"), 10)
    new_file = pathlib.Path(os.path.join(DATA, "member_profiles.json")
                            ).read_bytes() if updated else b""
    msgs = api.calls[0][0] if api.calls else None
    route = api.calls[0][1] if api.calls else None
    chk("M-2a _review_tick 0.5 秒内返回（只起线程不等结果）", dt < 0.5,
        "%.3fs" % dt)
    chk("M-2b 10 秒内画像文件多出一个成员，且结果与改动前的落盘逐字节相同",
        updated and new_file == old_file,
        "updated=%s same=%s" % (updated, new_file == old_file))
    chk("M-2c call_model 收到 route=plugin、消息列表与改动前 call_glm_with_fallback 收到的一致",
        route == "plugin" and msgs is not None and len(old_calls) == 1
        and msgs == old_calls[0],
        (route, len(old_calls),
         None if msgs is None else json.dumps(msgs, ensure_ascii=False)[:120]))
    hist_ids = {c[1] for c in d_new.hist_calls}
    chk("M-2d history 只被问过白名单里的群（enabled_groups 的群）",
        hist_ids and hist_ids <= {"555001"}
        and all(c[2] == 40 for c in d_new.hist_calls), d_new.hist_calls)

    # ③ 上一轮还没跑完时再调 → 不再起线程
    api_slow = FakeApiM(slow=1.2)
    mod_new._API = api_slow
    mod_new._JOB["running"] = False
    mod_new._review_tick(d_new)
    mod_new._review_tick(d_new)
    done = wait_until(lambda: mod_new._JOB["running"] is False
                      and len(api_slow.calls) >= 1, 8)
    time.sleep(0.4)
    chk("M-3 上一轮未完成时重复 _review_tick 不再起线程（call_model 只调一次）",
        done and len(api_slow.calls) == 1, len(api_slow.calls))

    # ④ _save 原子替换（D4 审查应-3）：成功后不留临时文件；替换一直被拒时
    #    不抛异常、旧画像原样保留、临时文件删掉
    reset_profiles()
    prof = pathlib.Path(os.path.join(DATA, "member_profiles.json"))
    before = prof.read_bytes()
    tmp = pathlib.Path(str(prof) + ".tmp")
    mod_new._save({"777009": {"name": "测试丙", "note": "原子替换",
                              "groups": ["555001"], "updated": 1700000000}})
    after = prof.read_bytes()
    chk("M-8a _save 成功：内容换成新画像、不留 .tmp",
        after != before and _has_member(str(prof), "777009")
        and not tmp.exists(), (after != before, tmp.exists()))
    real_replace = os.replace

    def _deny(_a, _b):
        raise PermissionError(5, "冒烟用：替换被拒")

    os.replace = _deny
    try:
        mod_new._save({})
    finally:
        os.replace = real_replace
    chk("M-8b 替换一直被拒：不抛异常、旧画像原样保留、临时文件已删",
        prof.read_bytes() == after and not tmp.exists(),
        (prof.read_bytes() == after, tmp.exists()))


def _has_member(path, qq):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return qq in (json.load(f).get("members") or {})
    except Exception:
        return False


# ============================================================ E 组·env_pulse
class FakeApiE:
    def __init__(self):
        self.owner_calls = []
        self.logs = []

    def owner_qq(self):
        self.owner_calls.append(1)
        return "10086"

    def setting(self, key, default=None):
        return True

    def log(self, msg):
        self.logs.append(str(msg))


def group_e():
    mod_new = load_plugin_mod("p16d4_env_new", wt("env_pulse"))
    hp = head("env_pulse")
    if hp is None:
        chk("E-1 改动前基线（提交 88041ca）导出版存在（git archive）", False, HEAD_PLUGINS)
        return
    mod_old = load_plugin_mod("p16d4_env_old", hp)
    fixed = [("fx", lambda: "固定采集项一"), ("fy", lambda: "固定采集项二")]
    mod_old._ITEMS = list(fixed)
    mod_new._ITEMS = list(fixed)
    api_old, api_new = FakeApiE(), FakeApiE()

    a = mod_old._line("private", "10086", api_old)
    b = mod_new._line("private", "10086", api_new)
    chk("E-1 主人私聊出块：与 改动前基线（提交 88041ca）导出版逐字节相同",
        a == b and a.startswith("\n\n## 主人的电脑环境")
        and "固定采集项一" in a and "固定采集项二" in a,
        (repr(a)[:80], repr(b)[:80]))
    b2 = mod_new._line("private", "99999", api_new)
    chk("E-2 别人的私聊返回空串", b2 == "", repr(b2)[:60])
    n0 = len(api_new.owner_calls)
    b3 = mod_new._line("group", "555001", api_new)
    chk("E-3 群聊返回空串且不问 owner_qq",
        b3 == "" and len(api_new.owner_calls) == n0,
        (repr(b3)[:60], len(api_new.owner_calls) - n0))


# ============================================================ Q 组·qq_status
class HostRaise:
    """_host 一访问就抛 AttributeError（沙箱里的 api 就是这样）。"""

    @property
    def _host(self):
        raise AttributeError("沙箱 api 没有 _host")


class HostDaemon:
    def __init__(self, daemon):
        self.daemon = daemon

    @property
    def _host(self):
        return self


class DaemonStub:
    def set_qq_status(self, kind):
        return {"ok": True}


class FakeApiQ:
    def __init__(self, host):
        self._h = host
        self.loads = []

    @property
    def _host(self):
        return self._h._host

    def load(self, key, default=None):
        self.loads.append(key)
        return None

    def log(self, msg):
        pass


def group_q():
    mod = load_plugin_mod("p16d4_qstatus_q", wt("qq_status"))
    try:
        r = mod._load_cfg(FakeApiQ(HostRaise()))
        ok = isinstance(r, dict) and r.get("ok") is True and \
            r.get("host_ok") is True
    except Exception as e:
        r, ok = repr(e), False
    chk("Q-1 api._host 访问即抛 AttributeError → host_ok=True（沙箱一定提供该方法）",
        ok, r)
    r2 = mod._load_cfg(FakeApiQ(HostDaemon(DaemonStub())))
    chk("Q-2 daemon 有 set_qq_status → host_ok=True",
        isinstance(r2, dict) and r2.get("host_ok") is True, r2)
    r3 = mod._load_cfg(FakeApiQ(HostDaemon(None)))
    chk("Q-3 daemon 是 None → host_ok=False",
        isinstance(r3, dict) and r3.get("host_ok") is False, r3)


# ============================================================ B 组·真沙箱端到端
L_TIMING = {"START_TIMEOUT": 8, "PING_TIMEOUT": 3, "LOAD_TIMEOUT": 8,
            "TICK_TIMEOUT": 3, "ROUTE_TIMEOUT": 3, "MSG_TIMEOUT": 1.2,
            "BACKOFF": (0.4,) * 7, "HEALTHY_RESET": 3600,
            "GIVEUP_CRASHES": 3, "GIVEUP_WINDOW": 30, "STUCK_MSG_TIMEOUTS": 2}

SBX = []          # 本冒烟创建的全部真沙箱（finally 统一停）
LOG = []


class FakeDaemonB:
    def __init__(self):
        self.hist_calls = []
        self.status_calls = []

    def history(self, chat_type, chat_id, limit=20):
        self.hist_calls.append((str(chat_type), str(chat_id), int(limit)))
        return [{"sender_id": "777001", "sender_name": "测试甲",
                 "text": "今天外拍的照片修完了", "is_bot": False}]

    def send(self, chat_type, chat_id, texts, reply_message_id=None, **kw):
        return {"ok": True}

    def group_names(self):
        return {"555001": "测试群"}

    def set_qq_status(self, kind):
        self.status_calls.append(str(kind))
        return {"ok": True}


def add_caps(host, model_seen):
    host.caps.update(
        model=lambda messages, route, budget_sec:
            (model_seen.append((route, budget_sec)), M_JSON)[1],
        owner_qq=lambda: "10086",
        groups=lambda: ["555001"])


def _no_net_https(host, path, timeout=8):
    raise OSError("冒烟隔离：同进程兜底不允许联网")


def group_b():
    set_app_config(plugin_sandbox_enabled=True)
    builtin = os.path.join(DATA, "plugins_builtin")
    shutil.rmtree(builtin, ignore_errors=True)
    os.makedirs(builtin, exist_ok=True)
    for n in FOUR:
        shutil.copytree(str(PLUGDIR / n), os.path.join(builtin, n),
                        ignore=shutil.ignore_patterns("__pycache__"))
    P.BUILTIN_DIR = builtin
    state_file({n: True for n in FOUR},
               settings={"weather": {"city": CITY}})   # 沙箱天气后台去取
    reset_profiles()

    real_cls = P.qq_plugin_sandbox.PluginSandbox

    class _TimedSB(real_cls):
        def __init__(self, *a, **k):
            k.setdefault("timing", dict(L_TIMING))
            k.setdefault("cmd", [sys.executable, str(HOST_PY), "--parent-pid",
                                 str(os.getpid())])
            super().__init__(*a, **k)

    P.qq_plugin_sandbox.PluginSandbox = _TimedSB
    fake = FakeDaemonB()
    model_seen = []
    h = P.PluginHost(log_fn=LOG.append)
    h.daemon = fake
    add_caps(h, model_seen)
    sb = None
    b3_load_cfg = None
    b2_member_text = None
    try:
        h.load_all()
        h.sandbox_wait(20)
        sb = h.sandbox
        if sb is not None:
            SBX.append(sb)
            # 同进程兜底（只会在沙箱没起来 / 改动前的形态出现）：掐断网络与
            # 模型调用，保证「不联网」的硬性规定在任何形态下都成立
            wmod = sys.modules.get("qqplugin_weather")
            if wmod is not None:
                wmod._https_json = _no_net_https
            mmod = sys.modules.get("qqplugin_member_profiles")
            if mmod is not None:
                mmod._review = lambda daemon: None
        chk("B-0 沙箱已创建", sb is not None,
            None if sb is None else sb.state())
        if sb is None:
            return
        st = sb.state()
        chk("B-0b 宿主 ready", wait_until(
            lambda: sb.state()["state"] == "ready", 25), sb.state())
        h.sandbox_wait(20)
        chk("B-1 四个内置插件全部 is_sandbox 且 sandbox_state 里都 loaded",
            all(h.is_sandbox(n) for n in FOUR)
            and sorted(p["name"] for p in h.sandbox_state()["plugins"])
            == sorted(FOUR)
            and all(p["loaded"] for p in h.sandbox_state()["plugins"]),
            (st, {n: h.is_sandbox(n) for n in FOUR},
             h.sandbox_state().get("plugins")))

        # ② 主人私聊注入
        inj = h.inject_all("private", "10086", sender_id="10086",
                           sender_name="测试主人")
        texts = sb.inject("private", "10086", sender_id="10086",
                          sender_name="测试主人").get("texts") or {}
        b2_member_text = (texts.get("member_profiles") or "").strip()
        chk("B-2a inject_all 里有 env_pulse 的块与 member_profiles 的块",
            "## 主人的电脑环境" in inj and "## 群成员画像" in inj,
            inj[:160])
        chk("B-2b member_profiles 的块与同进程模式逐字节相同（待 R 组比对）",
            b2_member_text != "", len(b2_member_text))

        # ③ qq_status 三条 route
        r1 = h.call_route("qq_status", "load_cfg", {})
        b3_load_cfg = json.dumps(r1, ensure_ascii=False, sort_keys=True)
        chk("B-3a load_cfg ok 且 host_ok=True",
            isinstance(r1, dict) and r1.get("ok") is True
            and (r1.get("cfg") or {}).get("auto_enabled") is False
            and r1.get("host_ok") is True, r1)
        r2 = h.call_route("qq_status", "set_now", {"kind": "sleep"})
        chk("B-3b set_now 调到假 daemon 且 kind 正确",
            isinstance(r2, dict) and r2.get("ok") is True
            and fake.status_calls == ["sleep"], (r2, fake.status_calls))
        r3 = h.call_route("qq_status", "save_cfg",
                          {"auto_enabled": True, "schedule_enabled": False,
                           "manual_enabled": True,
                           "rules": [{"t": "07:30", "kind": "online"}]})
        saved = False
        try:
            with open(os.path.join(DATA, "app_config.json"), "r",
                      encoding="utf-8") as f:
                saved = json.load(f).get("qq_status_auto") is True
        except Exception:
            pass
        chk("B-3c save_cfg 把 qq_status_auto 写进临时目录的 app_config.json",
            isinstance(r3, dict) and r3.get("ok") is True and saved, r3)

        # ④ weather 注入不等
        crashes0 = sb.state().get("crashes")
        pid0 = sb.state().get("pid")
        t0 = time.time()
        inj2 = h.inject_all("group", "555001", sender_id="777001",
                            sender_name="测试甲")
        dt = time.time() - t0
        st4 = sb.state()
        chk("B-4 注入 2 秒内返回（weather 后台去取，断言只是不等）；state 一直 ready、crashes 不增",
            dt < 2.0 and st4.get("state") == "ready"
            and st4.get("crashes") == crashes0 and st4.get("pid") == pid0,
            "%.2fs state=%s" % (dt, st4))

        # ⑤ run_ticks：member_profiles 的 call_model 桩被调到，tick 本身快速返回
        t0 = time.time()
        h.run_ticks(fake)
        dt = time.time() - t0
        model_hit = wait_until(lambda: len(model_seen) > 0, 15)
        chk("B-5 run_ticks 1 秒内返回；后台线程发起的 call_model 到达桩（route=plugin）",
            dt < 1.0 and model_hit
            and all(rr == "plugin" for rr, _bb in model_seen),
            "%.2fs model_seen=%s" % (dt, model_seen))

        # ⑥ 杀宿主 → 自动重启 → 四个插件被重新装回
        old_pid = sb.state().get("pid")
        kill_tree(old_pid)

        def _reloaded():
            s = sb.state()
            if s.get("state") != "ready" or s.get("pid") in (None, old_pid):
                return False
            try:
                loaded = set(sb.ping().get("loaded") or [])
            except SB.SandboxError:
                return False
            return all(n in loaded for n in FOUR)
        chk("B-6 杀掉宿主后自动重启，四个插件被重新装回",
            wait_until(_reloaded, 30), sb.state())
    finally:
        P.qq_plugin_sandbox.PluginSandbox = real_cls
        if sb is not None:
            try:
                sb.stop()
            except Exception:
                pass
    # 把 B 组的比对基线挂在函数属性上（R 组取用）
    group_b.b2_member_text = b2_member_text
    group_b.b3_load_cfg = b3_load_cfg


group_b.b2_member_text = None
group_b.b3_load_cfg = None


# ============================================================ R 组·总开关关
def group_r():
    set_app_config(plugin_sandbox_enabled=False)
    state_file({n: True for n in FOUR}, settings={})   # 无城市 → weather 不触网
    reset_profiles()
    # qq_status 私有数据回到 B 组③序列之前的状态
    qsd = os.path.join(DATA, "plugins_data")
    for fn in ("qq_status.json",):
        p = os.path.join(qsd, fn)
        if os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass
    fake = FakeDaemonB()
    h = P.PluginHost(log_fn=LOG.append)
    h.daemon = fake
    add_caps(h, [])
    h.load_all()     # 全部同进程：同步完成
    chk("R-1 总开关关：四个插件都在同进程（hooks 里有、is_sandbox=False、无沙箱）",
        h.sandbox is None and all(h.has_hook(n, "inject") or
                                  h.has_hook(n, "tick") or
                                  h.has_route(n, "load_cfg") for n in FOUR)
        and not any(h.is_sandbox(n) for n in FOUR),
        (h.sandbox is None, {n: h.is_sandbox(n) for n in FOUR},
         sorted(h.hooks.keys())))
    inj = h.inject_all("private", "10086", sender_id="10086",
                       sender_name="测试主人")
    chk("R-2a 同进程注入里有 env_pulse 的块与 member_profiles 的块",
        "## 主人的电脑环境" in inj and "## 群成员画像" in inj, inj[:160])
    base_txt = group_b.b2_member_text
    fn = (h.hooks.get("member_profiles") or {}).get("inject")
    same_txt = (fn("private", "10086", sender_id="10086",
                   sender_name="测试主人") or "").strip() if fn else ""
    chk("R-2b member_profiles 的块与 B 组（沙箱）逐字节相同",
        bool(base_txt) and same_txt == base_txt,
        (len(base_txt or ""), len(same_txt)))
    r1 = h.call_route("qq_status", "load_cfg", {})
    chk("R-3a load_cfg 与 B 组（沙箱）结果一致（含 host_ok=True）",
        json.dumps(r1, ensure_ascii=False, sort_keys=True)
        == group_b.b3_load_cfg,
        (group_b.b3_load_cfg, json.dumps(r1, ensure_ascii=False,
                                         sort_keys=True)))
    r2 = h.call_route("qq_status", "set_now", {"kind": "sleep"})
    chk("R-3b set_now 调到假 daemon 且 kind 正确",
        isinstance(r2, dict) and r2.get("ok") is True
        and fake.status_calls == ["sleep"], (r2, fake.status_calls))
    r3 = h.call_route("qq_status", "save_cfg",
                      {"auto_enabled": True, "schedule_enabled": False,
                       "manual_enabled": True,
                       "rules": [{"t": "07:30", "kind": "online"}]})
    saved = False
    try:
        with open(os.path.join(DATA, "app_config.json"), "r",
                  encoding="utf-8") as f:
            saved = json.load(f).get("qq_status_auto") is True
    except Exception:
        pass
    chk("R-3c save_cfg 同样把 qq_status_auto 写进 app_config.json",
        isinstance(r3, dict) and r3.get("ok") is True and saved, r3)
    wmod = sys.modules.get("qqplugin_weather")
    if wmod is None or not hasattr(wmod, "_sandboxed"):
        chk("R-4 weather 走等待路径（同进程模块 sandboxed=False）", False,
            "qqplugin_weather 不在 sys.modules 或缺 _sandboxed")
    else:
        chk("R-4 weather 走等待路径：同进程模块 sandboxed=False；无城市配置 →"
            " 一次网络也不碰",
            wmod._sandboxed() is False and wmod._city() == "",
            (wmod._sandboxed(), wmod._city()))

    # 评测 / 工具进程的「只同进程加载」开关（PluginHost.process_only）：总开关开着
    # 也不拉宿主。全量回归里评测冒烟曾因为 load_all 拉起真宿主、宿主握着隔离目录
    # 里的日志文件而删不掉目录（2026-12-08）
    set_app_config(plugin_sandbox_enabled=True)
    h2 = P.PluginHost(log_fn=LOG.append)
    h2.daemon = fake
    add_caps(h2, [])
    h2.process_only = True
    h2.load_all()
    time.sleep(1.5)   # 留出「万一真去拉宿主」的时间（B 组里宿主 1 秒内就 ready）
    chk("R-5 process_only：总开关开着也全部同进程、不建沙箱",
        h2.sandbox is None and h2._sb_list == [] and h2._sb_thread is None
        and not any(h2.is_sandbox(n) for n in FOUR)
        and all(h2.has_hook(n, "inject") or h2.has_hook(n, "tick")
                or h2.has_route(n, "load_cfg") for n in FOUR),
        (h2.sandbox is None, h2._sb_list, h2._sb_thread is not None,
         {n: h2.is_sandbox(n) for n in FOUR}))
    chk("R-5b 默认不设 process_only（agent 进程照常走沙箱）",
        P.PluginHost(log_fn=LOG.append).process_only is False)


# ============================================================ 主流程与收尾
def _proc_exit_code(pid):
    """进程退出码；还在运行返回 259；打不开返回 None。"""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,
                                           ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        hh = k32.OpenProcess(0x1000, False, int(pid))
        if not hh:
            return None
        try:
            code = wintypes.DWORD()
            return (code.value if k32.GetExitCodeProcess(hh, ctypes.byref(code))
                    else None)
        finally:
            k32.CloseHandle(hh)
    except Exception:
        return None


def main():
    print("# p16d4 临时目录: %s" % _TMP)
    groups = (("S", group_s), ("W", group_w), ("M", group_m), ("E", group_e),
              ("Q", group_q), ("B", group_b), ("R", group_r))
    try:
        for tag, fn in groups:
            print("# ---- %s 组 ----" % tag)
            try:
                fn()
            except Exception as e:
                import traceback
                chk("%s 组未完成" % tag, False, "异常 %r" % e)
                traceback.print_exc()
    finally:
        # 收尾：停沙箱 → 等子进程退干净（按 Popen.poll()）→ 关句柄 → 删临时目录
        for sb in SBX:
            try:
                sb.stop()
            except Exception:
                pass
        wait_until(lambda: all(p.poll() is not None
                               for s2 in SBX
                               for p in ([getattr(s2, "_proc", None)] +
                                         list(getattr(s2, "_retired", [])))
                               if p is not None),
                   timeout=20, interval=0.1)
        residue = []
        for sb in SBX:
            for proc in ([getattr(sb, "_proc", None)] +
                         list(getattr(sb, "_retired", []))):
                try:
                    if proc is not None and proc.poll() is None:
                        residue.append(proc.pid)
                except OSError:
                    residue.append(getattr(proc, "pid", "?"))
        chk("Z-1 全部宿主子进程无残留（Popen.poll() 核对）", not residue, residue)
        # 关掉本进程握着的句柄，否则 Windows 删不掉临时目录
        for sb in SBX:
            procs = []
            proc = getattr(sb, "_proc", None)
            if proc is not None:
                procs.append(proc)
            rd = getattr(sb, "_reader", None)
            for a2 in getattr(rd, "_args", ()) or ():
                if hasattr(a2, "stderr"):
                    procs.append(a2)
            for proc in procs:
                try:
                    if getattr(proc, "stderr", None) is not None:
                        proc.stderr.close()
                except Exception:
                    pass
        # 兜底：真 qq_bot_agent 万一被间接导入，关掉它的日志句柄再删目录
        mod_qba = sys.modules.get("qq_bot_agent")
        lg = getattr(mod_qba, "_usage_log", None)
        if lg is not None and hasattr(mod_qba, "__file__") \
                and "qq_bot_agent" in str(getattr(mod_qba, "__file__", "")):
            for h in list(lg.handlers):
                try:
                    h.close()
                    lg.removeHandler(h)
                except Exception:
                    pass
        removed = False
        for _attempt in range(4):
            try:
                shutil.rmtree(_TMP)
                removed = True
                break
            except OSError:
                time.sleep(0.5)
        if not removed:
            left = []
            for root, dirs, files in os.walk(_TMP):
                for f in files:
                    left.append(os.path.relpath(os.path.join(root, f), _TMP))
            shutil.rmtree(_TMP, ignore_errors=True)
            removed = not os.path.isdir(_TMP)
            if not removed:
                chk("Z-2 临时目录已删", False, "残留: %s" % left[:8])
        else:
            chk("Z-2 临时目录已删", True)
    total = len(fails)
    print("汇总：%d 项失败" % total)
    sys.exit(1 if total else 0)


if __name__ == "__main__":
    main()
