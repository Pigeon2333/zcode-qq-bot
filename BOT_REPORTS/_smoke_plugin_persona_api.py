# -*- coding: utf-8 -*-
r"""persona.read 权限与 api.persona_info() 冒烟（P-2b；离线：不联网、不碰生产数据目录）。

覆盖（派单 P-2b）：
  S 组  静态：PERM_TABLE 有 persona.read（受强制、方法 persona_info、说明原文）；
        _EXTRA_METHOD_PERM / qq_plugin_proto.API_PERMS 两张表同步；
        _guard 调用点集合与 _METHOD_PERM 一致（_smoke_market_perms B0 同款）；
        qq_plugin_host.RemotePluginAPI 有 persona_info（走同一个 _rpc）；
        agent 侧 _reverse_api 有 persona_info 分支（cap_persona_info）；
        PLUGINS.md 词表与插件接口清单各有 persona.read / persona_info；
        style_learn manifest：sandbox=true、1.0.3、permissions 含 history.read
        与 persona.read、无未知权限；plugin.py 不再 import 任何 qq_ 开头模块
        （含函数内延迟 import）、没有 api._host / daemon. / group_whitelist
        直用、没有 call_glm_with_fallback 残留；不起子进程。
  P 组  进程内（真 PluginAPI、真权限检查；数据目录＝临时目录；人设库是临时
        文件，造 2 个有内容人设＋1 个空内容人设＋_active＋_style 键）：
        声明 persona.read 能读——名单按名称排序、空内容不出现、active 正确、
        回包不含任何人设卡内容；声明 permissions 但没有 persona.read →
        PluginPermissionError；清单没写 permissions 的旧形态 → 照旧放行；
        文件缺失 / 坏 JSON → 空名单＋空 active；process_only 宿主真加载
        style_learn：persona_names 路由可调、_inject 在 scope=persona 下按
        active 判断（命中注入、不命中空串）。
  B 组  真宿主端到端（真 PluginSandbox＋真 qq_plugin_host.py，脚本模式；
        宿主子进程经 PYTHONPATH 注入 sitecustomize 断网；模型/群名/名单全是
        桩，虚构文本）：style_learn 与一个未声明 persona.read 的最小插件都
        进沙箱、都 loaded；persona_names 路由经沙箱反向 RPC 拿到名单与
        active（且不含卡片内容）；wl_groups / wl_sync / status 路由经
        enabled_groups + group_names 可用（群名来自 daemon 桩）；未声明的
        最小插件调 persona_info → 被拒（error 带 persona.read）；样本攒够后
        learn_now 在插件自己的线程里经反向 RPC 调 call_model 与 group_names
        → records 落盘带模型桩标记、gname 来自 daemon 桩、learn_state 记时。
  R 组  总开关关：两个插件都回主进程照常——persona_names 同进程可调、
        learn_now 同进程整链跑通（call_model 线程）、未声明的最小插件同进程
        被拒（PluginPermissionError 子类、error 带 persona.read）。
  Z 组  收尾：无残留宿主子进程（Popen.poll() 核对）、临时目录已删。

隔离：import 被测模块之前把 QQBOT_DATA_DIR 指到一次性临时目录（%TEMP%\
qqbot_audit 下、p2b_ 前缀），并断言 qq_common.DATA_DIR 就落在临时目录；
人设库造在临时目录 DATA/personas/collection.json；真沙箱的宿主子进程一次
网都不出（直连类被启动钩子换掉）；模型/搜索/群名全是桩。跑完删临时目录、
仓库里不留 __pycache__。默认路径不依赖 git 命令与任何写死的提交；「对迁移
前基线是红的」的对照按派单做法把本文件复制进 git archive 导出树另跑
（导出树里 S/P/B 组的 persona 断言与 sandbox 断言应红）。

用法：python BOT_REPORTS/_smoke_plugin_persona_api.py
"""
import ast
import contextlib
import http.client
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import importlib.util

# ---- 隔离先行：被测模块 import 之前把数据目录与字节码环境定死 ----
_AUDIT = os.path.join(os.environ.get("TEMP") or tempfile.gettempdir(),
                      "qqbot_audit")
os.makedirs(_AUDIT, exist_ok=True)
_TMP = tempfile.mkdtemp(prefix="p2b_api_", dir=_AUDIT)
DATA = os.path.join(_TMP, "data")
os.environ["QQBOT_DATA_DIR"] = DATA
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"
sys.dont_write_bytecode = True
_OLD_ENV = {k: os.environ.get(k) for k in ("QQBOT_DATA_DIR",)}

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "plugins" / "qq-bot" / "scripts"
HOST_PY = SCRIPTS / "qq_plugin_host.py"
MARKET = REPO / "market"
sys.path.insert(0, str(SCRIPTS))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import qq_plugins as P             # noqa: E402
import qq_plugin_proto as PR       # noqa: E402
import qq_plugin_sandbox as SB     # noqa: E402

# qq_plugins 的路径常量换成临时目录里的（隔离双保险）
P.DATA_DIR = DATA
P.STATE_PATH = os.path.join(DATA, "plugins_state.json")
P.BUILTIN_DIR = os.path.join(DATA, "plugins_builtin")
P.USER_DIR = os.path.join(DATA, "plugins_user")
os.makedirs(P.BUILTIN_DIR, exist_ok=True)
os.makedirs(P.USER_DIR, exist_ok=True)

fails = []
LOG = []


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


# ---- 临时人设库（虚构内容；「空壳」内容为空白＝按口径不得出现） ----
PERSONAS_FILE = os.path.join(DATA, "personas", "collection.json")
# 插入序故意与排序序相反（「阿」U+963F > 「小」U+5C0F）：实现里去掉排序的话
# 名单就成了 [阿测, 小铃]，断言必红（2026-12-10 独立审查：两序相同时逃逸）
PERSONAS_DATA = {
    "阿测": "阿测的性格卡内容（虚构测试文本B）",
    "小铃": "小铃的性格卡内容（虚构测试文本A）",
    "空壳": "   ",
    "_active": "小铃",
    "_style:小铃": "风格卡内容（虚构测试文本C）",
}
# 口径与 cap_persona_info / 迁移前 _persona_names 相同：跳过 _ 开头键、跳过
# 空内容；按名称排序（「小」U+5C0F < 「阿」U+963F）
PERSONAS_WANT = ["小铃", "阿测"]
ACTIVE_WANT = "小铃"
CARD_MARKS = ("性格卡内容", "风格卡内容")


def write_personas(data):
    os.makedirs(os.path.dirname(PERSONAS_FILE), exist_ok=True)
    with open(PERSONAS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def no_card_text(obj):
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return not any(m in s for m in CARD_MARKS)


# ---- 插件目录准备：style_learn 复制进临时内置目录；最小插件进临时用户目录 ----
def setup_plugin_dirs():
    dst = os.path.join(P.BUILTIN_DIR, "style_learn")
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(str(MARKET / "style_learn"), dst,
                    ignore=shutil.ignore_patterns("__pycache__"))
    mini = os.path.join(P.USER_DIR, "p2b_noperm")
    shutil.rmtree(mini, ignore_errors=True)
    os.makedirs(mini, exist_ok=True)
    with open(os.path.join(mini, "manifest.json"), "w",
              encoding="utf-8") as f:
        json.dump({"name": "p2b_noperm", "version": "1.0.0",
                   "permissions": ["http.route"], "sandbox": True,
                   "default_enabled": True}, f, ensure_ascii=False)
    with open(os.path.join(mini, "plugin.py"), "w",
              encoding="utf-8") as f:
        f.write("# -*- coding: utf-8 -*-\n"
                "def register(api):\n"
                "    api.route(\"try_persona\", "
                "lambda args: api.persona_info())\n")


def set_app_config(**kw):
    os.makedirs(DATA, exist_ok=True)
    cfg = {"owner_qq": "10086"}
    cfg.update(kw)
    with open(os.path.join(DATA, "app_config.json"), "w",
              encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)


def state_file(enabled_names):
    os.makedirs(DATA, exist_ok=True)
    with open(P.STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"enabled": {n: True for n in enabled_names},
                   "settings": {}}, f, ensure_ascii=False)


# ============================================================ S 组·静态
def group_s():
    e = P.PERM_TABLE.get("persona.read")
    chk("S-1 PERM_TABLE 有 persona.read：受强制、方法 persona_info、说明原文",
        e == {"methods": ("persona_info",),
              "desc": "读取机器人的人设名单与当前人设名", "enforced": True}, e)
    chk("S-2 _EXTRA_METHOD_PERM 与 proto.API_PERMS 都把 persona_info 归到 "
        "persona.read",
        P._EXTRA_METHOD_PERM.get("persona_info") == "persona.read"
        and PR.API_PERMS.get("persona_info") == "persona.read",
        (P._EXTRA_METHOD_PERM.get("persona_info"),
         PR.API_PERMS.get("persona_info")))
    gp_src = (SCRIPTS / "qq_plugins.py").read_text(encoding="utf-8")
    import re as _re
    guard_calls = _re.findall(r'self\._guard\("([a-z_]+)"\)', gp_src)
    ok_b0 = (set(guard_calls) == set(P._METHOD_PERM)
             and all(P._METHOD_PERM[m] for m in guard_calls))
    chk("S-3 _guard 调用点方法集与 _METHOD_PERM 一致（persona_info 进表且真拦）",
        ok_b0 and "persona_info" in set(guard_calls),
        {"guard_methods": sorted(set(guard_calls)),
         "table_methods": sorted(P._METHOD_PERM)})
    host_src = (SCRIPTS / "qq_plugin_host.py").read_text(encoding="utf-8")
    chk("S-4 RemotePluginAPI 有 persona_info（走同一个 _rpc）",
        "def persona_info(self):" in host_src
        and 'self._rpc("persona_info")' in host_src, "-")
    chk("S-5 agent 侧反向执行器有 persona_info 分支（cap_persona_info）",
        'if method == "persona_info":' in gp_src
        and "def cap_persona_info(self):" in gp_src, "-")
    md = (REPO / "PLUGINS.md").read_text(encoding="utf-8")
    chk("S-6 PLUGINS.md 词表有 persona.read 行、接口清单有 persona_info 行",
        "| `persona.read` | persona_info |" in md
        and "`api.persona_info()`" in md, "-")
    mf = {}
    mf_ok = True
    try:
        mf = json.loads((MARKET / "style_learn" / "manifest.json")
                        .read_text(encoding="utf-8"))
    except Exception as ex:
        mf_ok = False
        chk("S-7 style_learn manifest JSON 合法", False, repr(ex))
    chk("S-7 style_learn manifest JSON 合法", mf_ok, "-")
    pp = P.parse_permissions(mf)
    chk("S-8 style_learn manifest：sandbox=true、1.0.3、permissions 含 "
        "history.read 与 persona.read、无未知权限",
        mf.get("sandbox") is True and mf.get("version") == "1.0.3"
        and "history.read" in (mf.get("permissions") or [])
        and "persona.read" in (mf.get("permissions") or [])
        and pp["declared"] and not pp["unknown"] and not pp["invalid"],
        {"version": mf.get("version"), "sandbox": mf.get("sandbox"),
         "perms": mf.get("permissions"), "pp": dict(pp)})
    src = (MARKET / "style_learn" / "plugin.py").read_text(encoding="utf-8")
    imps = set()
    try:
        tree = ast.parse(src)
        for nd in ast.walk(tree):
            if isinstance(nd, ast.Import):
                for a in nd.names:
                    imps.add(a.name.split(".")[0])
            elif isinstance(nd, ast.ImportFrom):
                if nd.module:
                    imps.add(nd.module.split(".")[0])
    except SyntaxError as ex:
        chk("S-9 style_learn plugin.py 可解析", False, repr(ex))
    qq_bad = sorted(m for m in imps if m.startswith("qq_"))
    chk("S-9 style_learn 不再 import 任何 qq_ 开头的宿主模块（含函数内延迟 "
        "import；qq_bot_agent / qq_style_store 也不许）",
        bool(imps) and not qq_bad, {"imports": sorted(imps), "bad": qq_bad})
    chk("S-10 style_learn 没有 api._host / daemon. / group_whitelist 直用，"
        "没有 call_glm_with_fallback 残留",
        "_host" not in src and "daemon." not in src
        and "group_whitelist" not in src
        and "call_glm_with_fallback" not in src, "-")
    for pat in ("subprocess", "os.system", "os.popen", "Popen", "close_fds"):
        if pat in src:
            chk("S-11 style_learn 不起子进程（迁移前普查：没有）", False, pat)
            break
    else:
        chk("S-11 style_learn 不起子进程（迁移前普查：没有）", True)


# ============================================================ P 组·进程内
class FakeDaemonP:
    """记录型假 daemon（形态照 DaemonClient 的方法面）。"""

    def __init__(self):
        self.calls = []

    def group_names(self):
        self.calls.append(("group_names",))
        # 多回一个不在白名单里的群：daemon 认识的群 ⊇ 白名单群。「哪些群在学习」
        # 必须取自 enabled_groups——实现若换成取 group_names()，这里就会多出
        # 555009，断言变红（2026-12-10 独立审查：两个来源相同时逃逸）
        return {"555001": "测试群", "555009": "不在白名单的群"}


def group_p():
    import qq_common as C
    chk("P-0 隔离生效：qq_common.DATA_DIR 落在临时目录",
        str(C.DATA_DIR) == str(pathlib.Path(DATA)),
        (str(C.DATA_DIR), DATA))
    write_personas(PERSONAS_DATA)
    fake = FakeDaemonP()

    # 真权限检查：声明 persona.read 能读；声明了 permissions 但没有它 → 拒
    h1 = P.PluginHost(log_fn=LOG.append)
    api_no = P.PluginAPI(h1, "p2b_direct",
                         perms=P.parse_permissions(
                             {"permissions": ["http.route"]}))
    raised = None
    try:
        api_no.persona_info()
    except P.PluginPermissionError as ex:
        raised = ex
    except Exception as ex:
        raised = ex
    chk("P-1 没声明 persona.read → PluginPermissionError（文案带 persona.read）",
        isinstance(raised, P.PluginPermissionError)
        and "persona.read" in str(raised), repr(raised))
    # 旧宿主（迁移前基线）没有 persona_info 方法：P-2～P-6 是新断言，按
    # 「基线形态」记红；P-7～P-11 是行为对齐断言，基线上也真实可跑
    if not hasattr(P.PluginAPI, "persona_info"):
        for t in ("P-2 声明 persona.read 能读：名单排序正确、空内容不出现、"
                  "active 正确",
                  "P-3 回包不回人设卡内容",
                  "P-4 清单没写 permissions 的旧形态照旧放行（向后兼容口径不变）",
                  "P-5 人设库文件缺失 → ok=True、空名单、active 空串",
                  "P-6 人设库坏 JSON → ok=True、空名单、active 空串"):
            chk(t, False, "基线形态：PluginAPI 没有 persona_info 方法")
    else:
        api_yes = P.PluginAPI(h1, "p2b_direct",
                              perms=P.parse_permissions(
                                  {"permissions": ["http.route",
                                                   "persona.read"]}))
        r = api_yes.persona_info()
        chk("P-2 声明 persona.read 能读：名单排序正确、空内容不出现、active 正确",
            r == {"ok": True, "personas": PERSONAS_WANT,
                  "active": ACTIVE_WANT}, r)
        chk("P-3 回包不回人设卡内容", no_card_text(r), r)
        api_old = P.PluginAPI(h1, "p2b_direct", perms=None)
        r_old = api_old.persona_info()
        chk("P-4 清单没写 permissions 的旧形态照旧放行（向后兼容口径不变）",
            isinstance(r_old, dict) and r_old.get("ok") is True, r_old)

        # 文件缺失 / 坏 JSON → 空名单＋空 active（与插件迁移前的异常分支一致）
        os.remove(PERSONAS_FILE)
        r_miss = api_yes.persona_info()
        chk("P-5 人设库文件缺失 → ok=True、空名单、active 空串", r_miss == {
            "ok": True, "personas": [], "active": ""}, r_miss)
        with open(PERSONAS_FILE, "w", encoding="utf-8") as f:
            f.write("这不是JSON{{{")
        r_bad = api_yes.persona_info()
        chk("P-6 人设库坏 JSON → ok=True、空名单、active 空串",
            r_bad == {"ok": True, "personas": [], "active": ""}, r_bad)
    write_personas(PERSONAS_DATA)

    # process_only 宿主真加载 style_learn：persona_names 路由与 _inject
    h2 = P.PluginHost(log_fn=LOG.append)
    h2.process_only = True
    h2.daemon = fake
    state_file(["style_learn"])
    h2.load_all()
    chk("P-7 style_learn 同进程加载成功且 persona_names 路由在",
        "style_learn" in h2._loaded_names
        and h2.has_route("style_learn", "persona_names"),
        (sorted(h2._loaded_names), sorted(h2.routes.get("style_learn", {}))))
    r2 = h2.call_route("style_learn", "persona_names", {})
    chk("P-8 persona_names 路由（同进程）：名单/active 正确、不含卡片内容",
        r2 == {"ok": True, "personas": PERSONAS_WANT, "active": ACTIVE_WANT}
        and no_card_text(r2), r2)

    # _inject scope=persona：按 api.persona_info()["active"] 判断
    h2.data_store("style_learn", "records",
                  [{"id": "555001", "gid": "555001", "gname": "",
                    "traits": "- 桩特征一：短句为主\n- 桩特征二：多用语气词",
                    "samples": 2, "created": 0, "updated": 0}])
    h2.data_store("style_learn", "cfg",
                  {"enabled": True, "inject_on": True, "mode": "all",
                   "members": [], "blacklist": [], "groups": ["555001"],
                   "learn_min": 60, "scope": "persona", "personas": ["小铃"]})
    fn = (h2.hooks.get("style_learn") or {}).get("inject")
    out = fn("group", "555001") if fn else None
    chk("P-9 _inject scope=persona：active 在勾选名单 → 注入 traits",
        isinstance(out, str) and "桩特征一" in out, (out or "")[:60])
    write_personas(dict(PERSONAS_DATA, _active="别人"))
    out2 = fn("group", "555001") if fn else "?"
    chk("P-10 _inject scope=persona：当前人设不在勾选名单 → 空串",
        out2 == "", (out2 or "")[:60])
    write_personas(PERSONAS_DATA)
    h2.data_store("style_learn", "cfg",
                  dict(h2.data_load("style_learn", "cfg") or {},
                       personas=["阿测"]))
    out3 = fn("group", "555001") if fn else "?"
    chk("P-11 _inject scope=persona：勾选了别人但 active 没换 → 空串",
        out3 == "", (out3 or "")[:60])
    # 收尾：别把 P 组的 cfg/records 带进后面的组
    h2.data_store("style_learn", "cfg", {})
    h2.data_store("style_learn", "records", [])


# ============================================================ B 组·真宿主端到端
L_TIMING = {"START_TIMEOUT": 8, "PING_TIMEOUT": 3, "LOAD_TIMEOUT": 8,
            "TICK_TIMEOUT": 3, "ROUTE_TIMEOUT": 5, "MSG_TIMEOUT": 1.2,
            "BACKOFF": (0.4,) * 7, "HEALTHY_RESET": 3600,
            "GIVEUP_CRASHES": 3, "GIVEUP_WINDOW": 30, "STUCK_MSG_TIMEOUTS": 2}

SBX = []
SAMPLE_TEXTS = [
    "今天这波操作真的离谱", "刚看完那部片子后劲很大", "晚上吃什么好呢",
    "这游戏更新完更卡了", "路上堵了四十分钟", "新歌循环一整天了",
    "周末打算去爬个山", "这家店排队排到马路上了", "猫把杯子又推下去了",
    "下班顺路买了点菜", "天气一热人就懒", "这剧越看越上头",
]


class _NoNetConn:
    """进程内兜底桩：真沙箱里插件跑在子进程（子进程由 sitecustomize 断网）；
    同进程路径若意外触网，这里当场失败，一次 socket 都不建。"""

    def __init__(self, host, port=None, timeout=None, **kw):
        self.host = str(host)

    def request(self, *a, **kw):
        raise OSError("冒烟隔离：不允许联网（%s）" % self.host)

    def getresponse(self):
        raise OSError("冒烟隔离：不允许联网")

    def close(self):
        pass


@contextlib.contextmanager
def patch_https(cls):
    old = http.client.HTTPSConnection
    http.client.HTTPSConnection = cls
    try:
        yield
    finally:
        http.client.HTTPSConnection = old


def _stub_model(messages, route="plugin", budget_sec=None):
    """模型桩：回 3 行干净清单（带「模型桩」标记，证明 traits 出自桩）。"""
    user = ""
    for m in (messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            user += str(m.get("content") or "")
    return ("- 模型桩特征一：短句为主，原料%d字\n"
            "- 模型桩特征二：常用语气词收尾\n"
            "- 模型桩特征三：话题切换很快") % len(user)


def group_b():
    set_app_config(plugin_sandbox_enabled=True)
    state_file(["style_learn", "p2b_noperm"])

    real_cls = SB.PluginSandbox

    class _TimedSB(real_cls):
        def __init__(self, *a, **k):
            k.setdefault("timing", dict(L_TIMING))
            k.setdefault("cmd", [sys.executable, str(HOST_PY), "--parent-pid",
                                 str(os.getpid())])
            super().__init__(*a, **k)

    SB.PluginSandbox = _TimedSB

    # 宿主子进程断网总闸：PYTHONPATH 塞 sitecustomize，启动即把直连类换掉
    nonet_dir = os.path.join(_TMP, "noNet")
    os.makedirs(nonet_dir, exist_ok=True)
    sc_src = (
        "import http.client as _hc\n"
        "class _NoNetConn(object):\n"
        "    def __init__(self, host, port=None, timeout=None, **kw):\n"
        "        self.host = str(host)\n"
        "    def request(self, *a, **kw):\n"
        "        raise OSError('smoke-no-net ' + self.host)\n"
        "    def getresponse(self):\n"
        "        raise OSError('smoke-no-net')\n"
        "    def close(self):\n"
        "        pass\n"
        "_hc.HTTPSConnection = _NoNetConn\n"
        "_hc.HTTPConnection = _NoNetConn\n"
    )
    (pathlib.Path(nonet_dir) / "sitecustomize.py").write_text(
        sc_src, encoding="utf-8")
    old_pp = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = nonet_dir + \
        ((os.pathsep + old_pp) if old_pp else "")

    fake = FakeDaemonP()
    MODEL_CALLS = []
    h = P.PluginHost(log_fn=LOG.append)
    h.daemon = fake

    def _cap_model(messages, route="plugin", budget_sec=None):
        MODEL_CALLS.append(str(route))
        return _stub_model(messages, route, budget_sec)

    h.caps["model"] = _cap_model
    h.caps["groups"] = lambda: ["555001"]
    # B 组前置：干净的 cfg / records / learn_state
    h.data_store("style_learn", "cfg",
                 {"enabled": True, "inject_on": True, "mode": "all",
                  "members": [], "blacklist": [], "groups": ["555001"],
                  "learn_min": 20, "scope": "all", "personas": []})
    h.data_store("style_learn", "records", [])
    h.data_store("style_learn", "learn_state", {})
    write_personas(PERSONAS_DATA)
    sb = None
    try:
        h.load_all()
        h.sandbox_wait(20)
        sb = h.sandbox
        if sb is not None:
            SBX.append(sb)      # 登记在册：收尾的停进程 / 无残留核对靠这张表
        chk("B-0 沙箱已创建且 ready",
            sb is not None and wait_until(
                lambda: sb.state()["state"] == "ready", 25), sb.state())
        if sb is None:
            return
        chk("B-1 style_learn 与未声明 persona.read 的最小插件都进沙箱且 loaded",
            h.is_sandbox("style_learn") and h.is_sandbox("p2b_noperm")
            and all(p["loaded"] for p in h.sandbox_state()["plugins"]),
            {n: h.is_sandbox(n) for n in ("style_learn", "p2b_noperm")})
        if not (h.is_sandbox("style_learn") and h.is_sandbox("p2b_noperm")):
            for t in ("B-2 persona_names 经沙箱反向 RPC 可读",
                      "B-3 wl_groups / wl_sync / status 经 enabled_groups + "
                      "group_names 可用",
                      "B-4 未声明 persona.read 的插件调 persona_info 被拒",
                      "B-5 learn_now 在插件自己的线程里调 call_model 能通",
                      "B-6 蒸馏结果 records 落盘（traits 带模型桩标记）",
                      "B-7 gname 来自 daemon 桩、learn_state 记时"):
                chk(t, False, "基线形态：插件未进沙箱")
            return

        # persona_names：沙箱 → 反向 RPC → agent 侧 cap_persona_info
        pn = h.call_route("style_learn", "persona_names", {})
        chk("B-2 persona_names 经沙箱反向 RPC：名单/active 正确、不含卡片内容",
            isinstance(pn, dict)
            and pn == {"ok": True, "personas": PERSONAS_WANT,
                       "active": ACTIVE_WANT}
            and no_card_text(pn), pn)

        # 白名单联动三件套：enabled_groups（caps 桩）+ group_names（daemon 桩）
        wg = h.call_route("style_learn", "wl_groups", {})
        chk("B-3a wl_groups 经沙箱：群来自 enabled_groups、群名来自 daemon 桩",
            wg == {"ok": True, "groups": [{"id": "555001", "name": "测试群"}]},
            wg)
        ws = h.call_route("style_learn", "wl_sync", {"replace": True})
        chk("B-3b wl_sync 经沙箱：从 enabled_groups 同步进学习群"
            "（daemon 认识、但不在白名单里的群不进）",
            isinstance(ws, dict) and ws.get("ok") is True
            and ws.get("groups") == ["555001"], ws)
        st = h.call_route("style_learn", "status", {})
        ok_st = (isinstance(st, dict) and st.get("ok") is True
                 and len(st.get("groups") or []) == 1
                 and st["groups"][0].get("gname") == "测试群")
        chk("B-3c status 经沙箱：_gname 走 api.group_names（群名来自桩）",
            ok_st, st)

        # 未声明 persona.read 的最小插件：调用即被 agent 侧执行器拒绝
        dn = h.call_route("p2b_noperm", "try_persona", {})
        chk("B-4 未声明 persona.read → 沙箱路径被拒（error 带 persona.read）",
            isinstance(dn, dict) and dn.get("ok") is False
            and "persona.read" in str(dn.get("error") or ""), dn)

        # learn_now：插件自己的线程里 call_model（反向 RPC）＋ group_names
        for i, text in enumerate(SAMPLE_TEXTS):
            h.observe_all({"chat_type": "group", "chat_id": "555001",
                           "sender_id": "77700%02d" % (i % 3),
                           "sender_name": "测试甲", "text": text,
                           "ts": i, "seq": i + 1, "triggered": False})
        ln = h.call_route("style_learn", "learn_now", {"gid": "555001"})
        chk("B-5 learn_now 立即返回 started（线程在插件侧起）",
            isinstance(ln, dict) and ln.get("ok") is True
            and ln.get("started") is True and ln.get("samples") == len(SAMPLE_TEXTS),
            ln)

        def _distilled():
            recs = h.data_load("style_learn", "records") or []
            return bool(recs) and str(recs[0].get("gid")) == "555001"

        chk("B-6 蒸馏线程跑完：records 落盘、traits 带模型桩标记",
            wait_until(_distilled, 20, 0.25)
            and "模型桩" in str((h.data_load("style_learn", "records")
                                 or [{}])[0].get("traits") or ""),
            h.data_load("style_learn", "records"))
        recs = h.data_load("style_learn", "records") or []
        lstate = h.data_load("style_learn", "learn_state") or {}
        chk("B-7 gname 来自 daemon 桩（线程里 group_names 反向 RPC 能通）、"
            "learn_state 记时",
            bool(recs) and recs[0].get("gname") == "测试群"
            and float((lstate.get("555001") or {}).get("ts") or 0) > 0,
            {"gname": (recs[0] or {}).get("gname") if recs else None,
             "learn_state": lstate})
        chk("B-8 模型走 caps 桩（call_model 反向 RPC 被执行器收到）",
            bool(MODEL_CALLS), MODEL_CALLS)
        crashes0 = sb.state().get("crashes")
        chk("B-9 全程宿主无崩溃（crashes 不增、state ready）",
            sb.state().get("state") == "ready"
            and sb.state().get("crashes") == crashes0, sb.state())
    finally:
        SB.PluginSandbox = real_cls
        if old_pp is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = old_pp
        if sb is not None:
            try:
                sb.stop()
            except Exception:
                pass


# ============================================================ R 组·总开关关
def group_r():
    set_app_config(plugin_sandbox_enabled=False)
    state_file(["style_learn", "p2b_noperm"])
    write_personas(PERSONAS_DATA)
    fake = FakeDaemonP()
    MODEL_CALLS = []

    def _cap_model(messages, route="plugin", budget_sec=None):
        MODEL_CALLS.append(str(route))
        return _stub_model(messages, route, budget_sec)

    with patch_https(_NoNetConn):
        h = P.PluginHost(log_fn=LOG.append)
        h.daemon = fake
        h.caps["model"] = _cap_model
        h.caps["groups"] = lambda: ["555001"]
        h.data_store("style_learn", "cfg",
                     {"enabled": True, "inject_on": True, "mode": "all",
                      "members": [], "blacklist": [], "groups": ["555001"],
                      "learn_min": 20, "scope": "all", "personas": []})
        h.data_store("style_learn", "records", [])
        h.data_store("style_learn", "learn_state", {})
        h.load_all()     # 总开关关：全部同进程、同步完成
        chk("R-1 总开关关：两个插件都同进程加载（is_sandbox=False、路由在）",
            h.sandbox is None and not h.is_sandbox("style_learn")
            and not h.is_sandbox("p2b_noperm")
            and h.has_route("style_learn", "persona_names")
            and h.has_route("p2b_noperm", "try_persona")
            and h.has_hook("style_learn", "observe")
            and h.has_hook("style_learn", "tick")
            and h.has_hook("style_learn", "inject"),
            (h.sandbox is None, sorted(h.routes.get("style_learn", {}))))
        pn = h.call_route("style_learn", "persona_names", {})
        chk("R-2 persona_names 同进程照常：名单/active 正确、不含卡片内容",
            pn == {"ok": True, "personas": PERSONAS_WANT,
                   "active": ACTIVE_WANT} and no_card_text(pn), pn)
        dn = h.call_route("p2b_noperm", "try_persona", {})
        chk("R-3 未声明 persona.read 同进程也被拒（PluginPermissionError、"
            "error 带 persona.read）",
            isinstance(dn, dict) and dn.get("ok") is False
            and "persona.read" in str(dn.get("error") or ""), dn)
        # 迁移前基线的蒸馏走宿主内部模块（真模型链）——为绝不碰真模型，
        # 基线形态下跳过实跑、按红计；迁移后这里全程走 caps 桩
        sl_src = (MARKET / "style_learn" / "plugin.py").read_text(
            encoding="utf-8")
        if "call_glm_with_fallback" in sl_src:
            chk("R-4 总开关关：learn_now 整链同进程跑通（call_model 线程、"
                "traits 带模型桩标记、gname 来自 daemon 桩）",
                False, "基线形态：蒸馏走宿主内部模块，为不碰真模型跳过实跑")
            return
        for i, text in enumerate(SAMPLE_TEXTS):
            h.observe_all({"chat_type": "group", "chat_id": "555001",
                           "sender_id": "77700%02d" % (i % 3),
                           "sender_name": "测试甲", "text": text,
                           "ts": i, "seq": i + 1, "triggered": False})
        ln = h.call_route("style_learn", "learn_now", {"gid": "555001"})

        def _distilled():
            recs = h.data_load("style_learn", "records") or []
            return bool(recs) and str(recs[0].get("gid")) == "555001"

        recs = h.data_load("style_learn", "records") or [] \
            if wait_until(_distilled, 20, 0.25) else []
        chk("R-4 总开关关：learn_now 整链同进程跑通（call_model 线程、traits "
            "带模型桩标记、gname 来自 daemon 桩）",
            isinstance(ln, dict) and ln.get("started") is True
            and bool(recs) and "模型桩" in str(recs[0].get("traits") or "")
            and recs[0].get("gname") == "测试群"
            and bool(MODEL_CALLS),
            {"ln": ln, "gname": (recs[0] or {}).get("gname") if recs else None,
             "model_calls": bool(MODEL_CALLS)})


# ============================================================ 主流程与收尾
def main():
    print("# p2b 临时目录: %s" % _TMP)
    setup_plugin_dirs()
    groups = (("S", group_s), ("P", group_p), ("B", group_b), ("R", group_r))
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
        chk("Z-0 本轮建过的沙箱都登记在册（下面的无残留核对不是空转）",
            len(SBX) >= 1, len(SBX))
        chk("Z-1 全部宿主子进程无残留（Popen.poll() 核对）", not residue, residue)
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
    for k, v in _OLD_ENV.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    total = len(fails)
    print("汇总：%d 项失败" % total)
    sys.exit(1 if total else 0)


if __name__ == "__main__":
    main()
