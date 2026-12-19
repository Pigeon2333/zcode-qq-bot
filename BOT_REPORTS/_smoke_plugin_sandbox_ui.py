# -*- coding: utf-8 -*-
r"""插件沙箱·管理台开关与状态标冒烟（WP-16 D3；离线：不联网、不碰生产数据目录）。

覆盖：
  U 组·服务端：/api/app-config 的 POST 对 plugin_sandbox_enabled 的四种输入
    （True / False / 缺键 / 非法值）落到磁盘与回读；「只认 True/False/1/0」；
    保存成功后状态文件存在→只更新修改时间、内容逐字节不变，不存在→落 "{}"；
    不含这个键的保存不触碰状态文件；其余键不受影响；GET /api/plugins 每项带
    sandbox 布尔（用户级临时插件标了 / 没标各一例）；GET /api/plugins/sandbox
    的 proxy_get 桩成功 / 失败两态各回什么。
  P 组·页面：总开关复选框与固定说明文案、宿主状态小标词（运行中/未运行/
    启动中/重启中/已停用：反复崩溃/未知）、状态标全量显示（WP-17 B：启用五档＋
    清单没声明的「主进程运行」＋总开关关＋停用的「已停用」，各带悬浮说明；
    「未隔离」写法不再出现）、悬浮说明
    title、「加载失败」的 title 取 agent 的 error；psbMaster 的保存路径与
    服务端 os.utime 触碰调用都在；没能通知到 agent 时回包带
    plugin_sandbox_reload=false、页面不说「即时生效」；保存失败复选框回弹；
    总开关显示值缺键＝开；旧的「插件代码与主程序在同一进程里运行」改准；
    新增文案段落无厂商/模型名；python BOT_REPORTS/_ui_jscheck.py 通过。
  A 组·agent 端点：AdminHandler.__new__ 塞假 rfile / headers 直调 do_GET
    （鉴权用桩）——/admin/plugins/sandbox 结构齐全（enabled / state / plugins，
    plugins 每项 name / mode / enabled / state / error，last_error 截 200 字）；
    未鉴权 401；PLUGIN_HOST.sandbox_plugins 抛异常回 {"ok": False} 而非 500。
  S 组·sandbox_plugins 的状态映射（不起进程，直接摆 PluginHost 的成员）：
    isolated / host_down / gave_up / load_failed / process / unknown 各一例；
    总开关关时全是 process；判定顺序两例——宿主 gave_up 且插件在失败名单
    → gave_up、宿主 backoff 且插件上批加载成功 → host_down；error 截 200 字；
    停用的沙箱插件 → process。
  D 组·文档：PLUGINS.md「插件沙箱（进程隔离）」一节要点逐条字符串断言；
    旧的「需重启大脑组件」与「一层插件目录在根」两句不再以原样出现。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到 %TEMP%\qqbot_audit\ 下的一次性
临时目录（前缀 p16d3_）；UI 端点用 UiHandler.__new__ 直调、不起服务、不碰真机；
agent 端点用 AdminHandler.__new__ 直调；sys.dont_write_bytecode = True；全程
不联网；跑完删临时目录。

用法：python BOT_REPORTS/_smoke_plugin_sandbox_ui.py
"""
import contextlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

_AUDIT_BASE = pathlib.Path(tempfile.gettempdir()) / "qqbot_audit"
_AUDIT_BASE.mkdir(exist_ok=True)
_TMP = tempfile.mkdtemp(prefix="p16d3_", dir=str(_AUDIT_BASE))
os.environ["QQBOT_DATA_DIR"] = _TMP

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_plugins as P          # noqa: E402
import qq_admin_ui as U         # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码（页面脚本已抽到 assets/ui-page.js）
import qq_bot_agent as A        # noqa: E402

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:160] if extra else ""))
    if not cond:
        fails.append(name)


_MISSING = object()


@contextlib.contextmanager
def patched(obj, **names):
    """临时替换模块属性（缺席属性用哨兵记录，退出时补删）。照 _smoke_uisec。"""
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


def ui_call(method, path, bodyq=None, headers=None):
    """进程内直调 UiHandler（照 _smoke_uisec / _smoke_plugin_perms 的写法）。"""
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    data = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    hh = {"Content-Length": str(len(data))}
    if headers:
        hh.update(headers)
    h.headers = hh
    h.rfile = io.BytesIO(data)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


def agent_call(path, authed=True, plugin_host=None):
    """AdminHandler.__new__ 直调 do_GET：假 headers / rfile，鉴权用桩。"""
    h = A.AdminHandler.__new__(A.AdminHandler)
    h.path = path
    h.headers = {}
    h.rfile = io.BytesIO(b"")
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda: authed
    old = A.PLUGIN_HOST
    if plugin_host is not None:
        A.PLUGIN_HOST = plugin_host
    try:
        h.do_GET()
    finally:
        A.PLUGIN_HOST = old
    return replies


TMPD = pathlib.Path(_TMP)


def app_cfg():
    try:
        return json.loads((TMPD / "app_config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# 预置一个无关键，验证「其余键不受影响」（假号，与任何真实账号无关）
(TMPD / "app_config.json").write_text(json.dumps({"owner_qq": "10001"}),
                                      encoding="utf-8")

# ============================================================ U 组·服务端
# 四种输入：True / False / 缺键 / 非法值（另带 1 / 0 两个数字形）
code, b = ui_call("do_POST", "/api/app-config",
                  {"plugin_sandbox_enabled": True})[0]
chk("U1 POST True：ok 且落盘 True",
    code == 200 and b.get("ok") is True
    and app_cfg().get("plugin_sandbox_enabled") is True, b.get("error"))
code, b = ui_call("do_POST", "/api/app-config",
                  {"plugin_sandbox_enabled": False})[0]
chk("U2 POST False：ok 且落盘 False",
    code == 200 and b.get("ok") is True
    and app_cfg().get("plugin_sandbox_enabled") is False, b.get("error"))
code, b = ui_call("do_POST", "/api/app-config", {"plugin_sandbox_enabled": 1})[0]
chk("U3 POST 1：一律转成 bool 落盘 True",
    code == 200 and app_cfg().get("plugin_sandbox_enabled") is True)
code, b = ui_call("do_POST", "/api/app-config", {"plugin_sandbox_enabled": 0})[0]
chk("U4 POST 0：一律转成 bool 落盘 False",
    code == 200 and app_cfg().get("plugin_sandbox_enabled") is False)
code, b = ui_call("do_POST", "/api/app-config", {"weather_city": "99999"})[0]
chk("U5 缺键：键不动、其余键正常保存",
    code == 200 and b.get("ok") is True
    and app_cfg().get("plugin_sandbox_enabled") is False
    and app_cfg().get("weather_city") == "99999", b.get("error"))
for bad in ("yes", 2, 1.0):
    code, b = ui_call("do_POST", "/api/app-config",
                      {"plugin_sandbox_enabled": bad})[0]
    chk("U6 非法值 %r：键保持原值" % (bad,),
        code == 200 and app_cfg().get("plugin_sandbox_enabled") is False)
chk("U7 其余键不受影响：owner_qq 原样保留",
    app_cfg().get("owner_qq") == "10001")

# 状态文件触碰：存在 → 只更新修改时间、内容逐字节不变
st_path = TMPD / "plugins_state.json"
st_before = json.dumps({"enabled": {"weather": True},
                        "settings": {"a": [1, 2]}}, ensure_ascii=False)
st_path.write_text(st_before, encoding="utf-8")
past = time.time() - 30
os.utime(st_path, (past, past))
code, b = ui_call("do_POST", "/api/app-config",
                  {"plugin_sandbox_enabled": True})[0]
chk("U8 保存含开关键：状态文件内容逐字节不变",
    code == 200 and st_path.read_text(encoding="utf-8") == st_before)
chk("U9 状态文件修改时间变新", st_path.stat().st_mtime > past,
    st_path.stat().st_mtime - past)
# 不含这个键的保存：不触碰状态文件
os.utime(st_path, (past, past))
code, b = ui_call("do_POST", "/api/app-config", {"weather_city": "99998"})[0]
chk("U10 不含开关键的保存：修改时间不变",
    code == 200 and st_path.stat().st_mtime <= past + 1,
    st_path.stat().st_mtime - past)
# 状态文件不存在：落 "{}"
st_path.unlink()
code, b = ui_call("do_POST", "/api/app-config",
                  {"plugin_sandbox_enabled": True})[0]
chk("U11 状态文件不存在：落 {}",
    code == 200 and st_path.exists()
    and st_path.read_text(encoding="utf-8") == "{}")
# 没能通知到 agent（触碰失败）：回包如实带 plugin_sandbox_reload=False，配置
# 本身照常保存——页面据此不说「即时生效」（审查必-1）


def _boom(*_a, **_k):
    raise OSError("冒烟用：触碰失败")


st_path.write_text("{}", encoding="utf-8")
with patched(os, utime=_boom):
    code, b = ui_call("do_POST", "/api/app-config",
                      {"plugin_sandbox_enabled": False})[0]
chk("U12a 触碰失败：回包 plugin_sandbox_reload=False、配置照常保存",
    code == 200 and b.get("ok") is True
    and b.get("plugin_sandbox_reload") is False
    and app_cfg().get("plugin_sandbox_enabled") is False,
    b.get("plugin_sandbox_reload"))
code, b = ui_call("do_POST", "/api/app-config",
                  {"plugin_sandbox_enabled": True})[0]
chk("U12b 触碰成功：回包 plugin_sandbox_reload=True",
    code == 200 and b.get("plugin_sandbox_reload") is True,
    b.get("plugin_sandbox_reload"))
code, b = ui_call("do_POST", "/api/app-config", {"weather_city": "99997"})[0]
chk("U12c 不含开关键的保存：回包不带 plugin_sandbox_reload",
    "plugin_sandbox_reload" not in (b or {}), b)

# GET /api/plugins：每项带 sandbox 布尔（用户级临时插件标了 / 没标各一例）
udir = TMPD / "plugins"
(udir / "sb_user_yes").mkdir(parents=True, exist_ok=True)
(udir / "sb_user_yes" / "manifest.json").write_text(json.dumps(
    {"name": "sb_user_yes", "title": "标了沙箱的用户插件",
     "description": "", "default_enabled": False, "sandbox": True}),
    encoding="utf-8")
(udir / "sb_user_no").mkdir(parents=True, exist_ok=True)
(udir / "sb_user_no" / "manifest.json").write_text(json.dumps(
    {"name": "sb_user_no", "title": "没标沙箱的用户插件",
     "description": "", "default_enabled": False}),
    encoding="utf-8")
code, b = ui_call("do_GET", "/api/plugins")[0]
rows = {p.get("name"): p for p in (b.get("plugins") or [])}
chk("U12 /api/plugins 每项带 sandbox 布尔",
    code == 200 and rows
    and all(isinstance(p.get("sandbox"), bool)
            for p in (b.get("plugins") or [])))
chk("U13 标了 sandbox 的用户插件 sandbox=True",
    (rows.get("sb_user_yes") or {}).get("sandbox") is True)
chk("U14 没标的用户插件 sandbox=False",
    (rows.get("sb_user_no") or {}).get("sandbox") is False)

# GET /api/plugins/sandbox：proxy_get 桩成功 / 失败两态（不真连 agent）
with patched(U, proxy_get=lambda host, port, path, token="", timeout=2.5:
             {"ok": True, "enabled": True, "state": "ready",
              "plugins": [{"name": "sb_user_yes"}]}):
    code, b = ui_call("do_GET", "/api/plugins/sandbox")[0]
chk("U15 代理成功：原样透传",
    code == 200 and b.get("ok") is True and b.get("state") == "ready"
    and b.get("plugins") == [{"name": "sb_user_yes"}], b)
with patched(U, proxy_get=lambda *a, **k: {"ok": False, "error": "agent 未应答"}):
    code, b = ui_call("do_GET", "/api/plugins/sandbox")[0]
chk("U16 代理失败：ok=False 带 error（仍 200）",
    code == 200 and b.get("ok") is False and b.get("error"), b)

# ============================================================ P 组·页面
ui_src = _ui_page.ui_source(str(SCRIPTS))  # WP-36：单文件形态（已归一 LF）
ui_norm = ui_src.replace("\r\n", "\n")

i0 = ui_norm.find("const [r,mk,psb,cfg]=await Promise.all([")
i1 = ui_norm.find("const all=r.plugins||[];")
seg_a = ui_norm[i0:i1] if 0 <= i0 < i1 else ""
k0 = ui_norm.find("function psbBadgeHtml(")
k1 = ui_norm.find("/* SBX-START")
seg_badge = ui_norm[k0:k1] if 0 <= k0 < k1 else ""
line_master = next((ln for ln in ui_norm.splitlines()
                    if "插件沙箱（进程隔离）</b>" in ln), "")
line_row = next((ln for ln in ui_norm.splitlines()
                 if "psbBadge(p)+" in ln), "")
j0 = ui_norm.find("async function psbMaster")
j1 = ui_norm.find("async function plSet", j0)
seg_m = ui_norm[j0:j1] if 0 <= j0 < j1 else ""

FIXED = ("开了之后，清单里声明支持隔离的插件会在独立进程里运行：插件卡死或崩溃"
         "不会拖住回复，它能用的能力按它声明的权限放行。关掉＝所有插件都和以前"
         "一样在主进程里运行。")
NO_TITLE = "这个插件的清单没有声明支持隔离，在主进程里运行"
OFF_TITLE = "插件沙箱总开关已关闭：所有插件都在主进程里运行"
chk("P1 总开关复选框与固定说明文案在总开关卡上",
    bool(line_master) and "插件沙箱（进程隔离）" in line_master
    and FIXED in line_master
    and 'onchange="psbMaster(this)"' in line_master)
chk("P2 页面加载与列表并行拉 /api/plugins/sandbox",
    "pwApi('/api/plugins/sandbox'" in seg_a and "Promise.all" in ui_norm)
for w in ("运行中", "未运行", "启动中", "重启中", "已停用：反复崩溃", "未知"):
    chk("P3 宿主状态小标词「%s」" % w, w in seg_a)
for w in ("已隔离", "主进程运行", "宿主未运行", "已停用：反复崩溃",
          "加载失败", "未知", "已停用"):
    chk("P4 状态标文案「%s」" % w, w in seg_badge)
chk("P5 「主进程运行」（清单没声明）的悬浮说明 title", NO_TITLE in seg_badge)
chk("P5b 总开关关优先于「没声明」：两档各用各的说明，不再有旧 procTitle 拼接",
    "if(!masterOn)" in seg_badge and OFF_TITLE in seg_badge
    and "if(!p.sandbox)" in seg_badge and "procTitle" not in seg_badge)
chk("P6 「加载失败」的 title 取 agent 的 error", "row&&row.error" in seg_badge)
chk("P7 停用的插件显示「已停用」，说明按清单分两样（WP-17 B）",
    "'已停用'" in seg_badge and "启用后在插件宿主里运行（已声明支持隔离）" in seg_badge
    and "启用后在主进程里运行" in seg_badge
    and "return ''" not in seg_badge)
chk("P8 agent 答不上来：声明了隔离的 → 未知（总开关关／没声明的先判）",
    "else if(!psbOk){st='未知'}" in seg_badge)
chk("P9 agent 答得上来但名单里没有 → 未知",
    seg_badge.count("['未知','','b-warn']") >= 2)
chk("P10 插件行名字旁边调用状态标", "psbBadge(p)+" in line_row)
chk("P11 psbMaster：POST /api/app-config 带 plugin_sandbox_enabled",
    "JSON.stringify({plugin_sandbox_enabled:on})" in seg_m
    and "/api/app-config" in seg_m)
chk("P12 psbMaster：两档提示文案与保存成功后重拉",
    "插件沙箱已'+(on?'开启':'关闭')+'（即时生效）" in seg_m
    and seg_m.rstrip().endswith("load()}"))
chk("P12b 没能通知到 agent 时不说「即时生效」（审查必-1）",
    "r.plugin_sandbox_reload===false" in seg_m
    and "没能通知大脑组件" in seg_m)
chk("P12c 保存失败时复选框回弹（审查应-2）",
    seg_m.count("box.checked=!on") >= 2 and "psbMaster(this)" in line_master)
chk("P13 服务端触碰状态文件的调用在（os.utime / 兜底写 {}）",
    "os.utime(_qp.STATE_PATH, None)" in ui_norm
    and "write_const(_qp.STATE_PATH, \"{}\")" in ui_norm)
chk("P16 总开关显示值：缺键＝开，非布尔的存储值按真假显示（helper 两处共用）",
    "function psbMasterOn(v){return (v===undefined||v===null)?true:!!v}" in ui_norm
    and "psbMasterOn(cfg?cfg.plugin_sandbox_enabled:undefined)" in seg_a
    and "cfg.plugin_sandbox_enabled===false" not in seg_a)
OLD_BOUNDARY = "权限声明只约束插件接口；插件代码与主程序在同一进程里运行"
NEW_BOUNDARY = "权限声明只约束插件接口；没进沙箱的插件，代码与主程序在同一进程里运行"
chk("P17 旧边界句在开了沙箱后不准：常量改准，弹窗与「权限管理」页共用这一份",
    OLD_BOUNDARY not in ui_norm and NEW_BOUNDARY in ui_norm
    and ui_norm.count("esc(_PL_PERM_BOUNDARY)") >= 2)
chk("P17b 安装警示句仍含「在机器人进程里运行」「只安装你信任的来源」并补了宿主进程的说法",
    "插件代码会在机器人进程里运行" in ui_norm
    and "只安装你信任的来源" in ui_norm
    and "在它的插件宿主进程里运行" in ui_norm)
VENDORS = ("glm", "zhipu", "anthropic", "openai", "claude", "deepseek",
           "kimi", "qwen", "gemini", "gpt")
new_segs = seg_a + seg_badge + line_master + line_row + seg_m
hits = [v for v in VENDORS if v in new_segs.lower()]
chk("P14 新增文案段落无厂商/模型名", bool(new_segs) and not hits, hits)
node_ok = shutil.which("node") is not None
if node_ok:
    r = subprocess.run([sys.executable, "BOT_REPORTS/_ui_jscheck.py"],
                       cwd=str(ROOT), capture_output=True, text=True,
                       timeout=180)
    chk("P15 python BOT_REPORTS/_ui_jscheck.py 通过", r.returncode == 0,
        (r.stdout or "")[-160:] + (r.stderr or "")[-160:])
else:
    chk("P15 python BOT_REPORTS/_ui_jscheck.py 通过", False, "node 不可用")

# ============================================================ A 组·agent 端点
class _StubHost:
    """给 /admin/plugins/sandbox 用的假宿主（只读端点；可选让它抛）。"""

    def __init__(self, rows=None, boom=False):
        self._rows = rows or []
        self._boom = boom

    def sandbox_state(self):
        return {"enabled": True, "state": "ready", "pid": 4321, "crashes": 1,
                "restarts": 2, "started_at": 1000.0, "last_error": "x" * 300,
                "plugins": []}

    def sandbox_plugins(self):
        if self._boom:
            raise RuntimeError("boom")
        return self._rows


ROWS = [{"name": "sb_one", "title": "沙箱一", "sandbox": True,
         "mode": "sandbox", "enabled": True, "state": "isolated", "error": ""}]
code, b = agent_call("/admin/plugins/sandbox",
                     plugin_host=_StubHost(rows=ROWS))[0]
chk("A1 已鉴权：结构齐全",
    code == 200 and b.get("ok") is True and b.get("enabled") is True
    and b.get("state") == "ready" and "plugins" in b, b)
chk("A2 宿主状态字段齐全",
    b.get("pid") == 4321 and b.get("crashes") == 1
    and b.get("restarts") == 2 and b.get("started_at") == 1000.0)
chk("A3 last_error 截 200 字", len(b.get("last_error") or "") == 200)
pl = (b.get("plugins") or [{}])[0]
chk("A4 plugins 每项有 name / mode / enabled / state / error",
    all(k in pl for k in ("name", "mode", "enabled", "state", "error")), pl)
code, b = agent_call("/admin/plugins/sandbox", authed=False,
                     plugin_host=_StubHost(rows=ROWS))[0]
chk("A5 未鉴权 401", code == 401 and b.get("ok") is False)
code, b = agent_call("/admin/plugins/sandbox",
                     plugin_host=_StubHost(boom=True))[0]
chk("A6 sandbox_plugins 抛异常：ok=False 而非 500",
    code == 200 and b.get("ok") is False and b.get("error"), b)

# ============================================================ S 组·状态映射
class _FakeSb:
    """假宿主状态机（不起进程）。"""

    def __init__(self, st):
        self._st = st

    def state(self):
        return {"state": self._st, "pid": 4321, "crashes": 0, "restarts": 0,
                "started_at": None, "last_error": None}


def sb_host(sb_state, loaded=(), failed=None):
    host = P.PluginHost()
    host.manifests = {
        "sb_one": {"name": "sb_one", "title": "沙箱一", "sandbox": True,
                   "default_enabled": True},
        "sb_two": {"name": "sb_two", "title": "沙箱二", "sandbox": True,
                   "default_enabled": True},
        "plain":  {"name": "plain", "title": "普通插件",
                   "default_enabled": True},
    }
    host._sb_list = [{"name": "sb_one", "pp": {}}, {"name": "sb_two", "pp": {}}]
    host._sb_loaded = set(loaded)
    host._sb_failed = failed or {}
    if sb_state is not None:
        host.sandbox = _FakeSb(sb_state)
    return host


def byname(host):
    return {r["name"]: r for r in host.sandbox_plugins()}


r = byname(sb_host("ready", loaded=("sb_one",),
                   failed={"sb_two": "插件加载失败详情"}))
chk("S1 isolated：沙箱拨＋已加载＋宿主 ready",
    r["sb_one"]["state"] == "isolated" and r["sb_one"]["mode"] == "sandbox"
    and r["sb_one"]["sandbox"] is True and r["sb_one"]["error"] == "", r["sb_one"])
chk("S2 load_failed：ready 且在失败名单，error 给详情",
    r["sb_two"]["state"] == "load_failed"
    and r["sb_two"]["error"] == "插件加载失败详情", r["sb_two"])
chk("S3 process：同进程拨（清单没标 sandbox）",
    r["plain"]["state"] == "process" and r["plain"]["mode"] == "process"
    and r["plain"]["sandbox"] is False, r["plain"])
r = byname(sb_host("backoff", loaded=("sb_one",)))
chk("S4 host_down：宿主 backoff（上批加载过也算未运行）",
    r["sb_one"]["state"] == "host_down", r["sb_one"])
r = byname(sb_host(None))
chk("S5 host_down：宿主从没起过（sandbox=None → off）",
    r["sb_one"]["state"] == "host_down", r["sb_one"])
r = byname(sb_host("gave_up", failed={"sb_two": "不该显示成加载失败"}))
chk("S6 gave_up 压过失败名单（判定顺序）",
    r["sb_two"]["state"] == "gave_up", r["sb_two"])
r = byname(sb_host("ready"))
chk("S7 unknown：宿主 ready 但这一批还在加载、名单里还没有它",
    r["sb_one"]["state"] == "unknown", r["sb_one"])
big = "详" * 300
r = byname(sb_host("ready", failed={"sb_two": big}))
chk("S8 load_failed 的 error 截 200 字",
    r["sb_two"]["state"] == "load_failed" and len(r["sb_two"]["error"]) == 200)
# 停用的沙箱插件 → process、enabled False
(TMPD / "plugins_state.json").write_text(
    json.dumps({"enabled": {"sb_one": False}}, ensure_ascii=False),
    encoding="utf-8")
r = byname(sb_host("ready", loaded=("sb_one",)))
chk("S9 停用的沙箱插件：process、enabled=False",
    r["sb_one"]["state"] == "process" and r["sb_one"]["mode"] == "process"
    and r["sb_one"]["enabled"] is False, r["sb_one"])
# 总开关关：全是 process（放在最后，写掉 app_config.json 不影响前面的用例）
(TMPD / "app_config.json").write_text(
    json.dumps({"plugin_sandbox_enabled": False}), encoding="utf-8")
rows = sb_host("ready", loaded=("sb_one",)).sandbox_plugins()
chk("S10 总开关关：所有插件都是 process",
    all(x["state"] == "process" and x["mode"] == "process" for x in rows),
    [(x["name"], x["state"]) for x in rows])

# ============================================================ D 组·文档
doc = (ROOT / "PLUGINS.md").read_text(encoding="utf-8").replace("\r\n", "\n")
s0 = doc.find("### 插件沙箱（进程隔离）")
s1 = doc.find("## 二、环境与安全红线")
seg = doc[s0:s1] if 0 <= s0 < s1 else ""
chk("D1 有「插件沙箱（进程隔离）」一节（权限声明之后、红线之前）",
    0 <= s0 < s1)
chk("D2 怎么加入：\"sandbox\": true", '"sandbox": true' in seg)
chk("D3 六个新方法名都在",
    all(m in seg for m in ("owner_qq", "call_model", "history", "group_names",
                           "search_web", "enabled_groups")))
chk("D4 daemon 白名单方法齐全",
    all(m in seg for m in ("history", "send", "send_image", "send_voice",
                           "send_record", "set_msg_reaction", "get_voice_file",
                           "set_qq_status", "set_typing", "group_names")))
chk("D5 钩子超时数字 5 / 15 / 55",
    all(x in seg for x in ("5 秒", "15 秒", "55 秒")))
chk("D6 调用上界 110 / 120 秒", "110 秒" in seg and "120 秒" in seg)
chk("D7 route 只接受 \"plugin\"", '"plugin"' in seg)
chk("D8 api.sandboxed 与写法示例",
    "api.sandboxed" in seg and 'getattr(api, "sandboxed", False)' in seg)
chk("D9 真拦截三类与 PermissionError",
    "model.call" in seg and "history.read" in seg and "network" in seg
    and "PermissionError" in seg)
chk("D10 必须声明权限：不写 permissions 用不了受强制接口",
    "permissions" in seg and "整个插件加载失败" in seg)
chk("D11 禁 import 宿主模块与 qq_common 边界",
    "qq_common" in seg and "ImportError" in seg and "护栏不是围墙" in seg)
chk("D12 退避与停用、恢复途径",
    all(x in seg for x in ("1、2、4、8、16、32、60 秒", "5 次停用", "恢复途径")))
chk("D13 .etype / .msg 判断远程异常", ".etype" in seg and ".msg" in seg)
chk("D14 跨进程的值：元组回来是列表", "回来的是列表" in seg)
chk("D15 起子进程：subprocess.DEVNULL 与孤儿",
    "subprocess.DEVNULL" in seg and "孤儿" in seg)
chk("D16 owner_qq 与「主人」出现在同一段",
    any("主人" in ln for ln in seg.splitlines() if "owner_qq" in ln))
chk("D17 信任边界原话",
    "未经认证的声明" in seg and "不是操作系统级沙箱" in seg
    and "只装你信得过的插件" in seg)
chk("D18 怎么回退：总开关", "总开关" in seg and "关掉＝所有插件回主进程" in seg)
chk("D19 怎么自测：指向 E 组写法", "_smoke_plugin_sandbox_rpc.py" in seg)
chk("D20 旧句「需重启大脑组件」已消失", "需重启大脑组件" not in doc)
chk("D21 旧句「一层插件目录在根」已消失", "一层插件目录在根" not in doc)
chk("D22 zip 结构改为文件在根", "my_plugin.zip\n├── manifest.json" in doc)
chk("D23 热加载说法与代码一致", "自动热加载" in doc)
VENDORS_D = ("glm", "zhipu", "anthropic", "openai", "claude", "deepseek",
             "kimi", "qwen", "gemini", "gpt")
hits_d = [v for v in VENDORS_D if v in seg.lower()]
chk("D24 新一节无厂商/模型名", not hits_d, hits_d)

# ============================================================ 收尾
def _cleanup():
    """删自己建的隔离目录。agent 一 import 就给 usage_log.jsonl 挂了文件句柄，
    进程活着时 Windows 删不掉——先关掉它（照 _smoke_at_names 的写法）。
    删不掉就如实报告（不谎报 cleaned）。"""
    import logging
    for h in list(logging.getLogger("usage").handlers):
        try:
            h.close()
        except Exception:
            pass
        logging.getLogger("usage").removeHandler(h)
    shutil.rmtree(_TMP, ignore_errors=True)
    return not os.path.isdir(_TMP)


print("汇总：%d 项失败" % len(fails))
if not fails:
    # 全绿才清自建的临时目录（FAIL 时保留现场供排查）
    if _cleanup():
        print("cleaned: %s" % _TMP)
    else:
        print("CLEANUP_FAIL 临时目录没删掉（进程退出后可手工删）：%s" % _TMP)
        sys.exit(2)
sys.exit(1 if fails else 0)
