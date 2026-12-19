# -*- coding: utf-8 -*-
"""插件权限声明冒烟（PP-1；离线：不联网、不写生产数据目录、不发消息）。

覆盖：
  1 词表自洽：PluginAPI 全部公开方法，除四个隐含允许（log/store/load/setting）外
    每个都恰好归属一个受强制权限 ID；受强制 ID 都有方法；仅告知 ID 不带方法。
  2 parse_permissions：字段缺失 / 合法 / 未知 ID / 类型不对 / 重复 ID。
  3 强制单测（真 PluginAPI + 桩宿主）：声明的方法可调、没声明的抛
    PluginPermissionError 且 DENY 日志同一 (插件,方法) 只打一行；没声明全部放行；
    隐含允许恒放行。
  4 load_all 集成（临时用户插件）：未知 ID → 一行 PLUGIN_PERM_UNKNOWN 警告、已知
    照常强制；类型不对 → 同警告、全部不放行；都不炸加载。
  5 install_from_zip：未知 ID / 类型不对 → 拒绝且错误列出未知项；合法 → 装成功。
  6 预览两步：preview_from_zip 字段与 new_perms；market_preview（打桩 market_list/
    _http_get，zip 用本地造的）落 incoming + 边车；install_previewed 复核 sha256、
    篡改即拒、成功后装进去的清单解析与预览一致；端点 /api/plugins/preview、
    /api/plugins/preview-zip、/api/plugins/market-install（带 preview_file；缺则拒）。
  7 四个内置插件声明真实性（静态）：manifest 实际声明 == 派单声明表；plugin.py 里
    引用到的 api.<方法> 都在 声明的∪隐含允许 里。
  8 四个内置插件真加载真跑钩子：全部启用 → load_all 无 LOAD_FAIL/PERM_DENY →
    run_ticks / inject_all（群聊 + 主人私聊）无异常 → qq_status 的 route 直调可用。
  9 页面源码：新增弹窗片段无厂商/模型名、含边界句与未声明警告句；旧「plugins/
    incoming」文案已消失；/api/plugins 端点透出 permissions（weather 声明齐全、
    未声明插件显示 declared=False）。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录；服务端处理器用
UiHandler.__new__ 直调（不起服务，照 _smoke_uisec 的写法）；市场下载全程打桩，
绝不出网；测试插件 zip 全部本地自造。跑完删临时目录。

用法：python BOT_REPORTS/_smoke_plugin_perms.py
"""
import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time
import zipfile

_TMP = tempfile.mkdtemp(prefix="qqbot_perms_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 虚构主人号（只为 env_pulse 的私聊注入走真采集路径；与真实主人无关）
(pathlib.Path(_TMP) / "app_config.json").write_text(
    json.dumps({"owner_qq": "10001"}), encoding="utf-8")

import qq_plugins as P  # noqa: E402
import qq_admin_ui as U  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码（页面脚本已抽到 assets/ui-page.js）

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra)[:160] if extra else ""))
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
    """进程内直调 UiHandler（照 _smoke_uisec / _smoke_arch 的写法）。"""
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


# ---------- 造测试插件的工具（zip 一律本地自造，不下载市场上的真实插件） ----------
ZIPS = pathlib.Path(_TMP) / "zips"
PERM_TEST_SRC = (
    "# -*- coding: utf-8 -*-\n"
    "_API = None\n"
    "def register(api):\n"
    "    global _API\n"
    "    _API = api\n"
    "    api.inject_context(lambda *a, **k: 'permtest-inject')\n"
)
# 只暂存 api 不注册任何钩子（§4 的坏声明插件用：注册期不该有受强制的调用）
PERM_STASH_SRC = (
    "# -*- coding: utf-8 -*-\n"
    "_API = None\n"
    "def register(api):\n"
    "    global _API\n"
    "    _API = api\n"
)


def make_zip(dir_name, manifest, plugin_src=PERM_TEST_SRC):
    """打包一个单层目录结构的插件 zip（与真实市场包同构）。返回 zip 路径。"""
    base = ZIPS / dir_name
    base.mkdir(parents=True, exist_ok=True)
    (base / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (base / "plugin.py").write_text(plugin_src, encoding="utf-8")
    zp = ZIPS / (dir_name + ".zip")
    with zipfile.ZipFile(zp, "w") as zf:
        zf.write(base / "manifest.json", arcname=dir_name + "/manifest.json")
        zf.write(base / "plugin.py", arcname=dir_name + "/plugin.py")
    return str(zp)


def state_file(enabled_map):
    (pathlib.Path(_TMP) / "plugins_state.json").write_text(
        json.dumps({"enabled": enabled_map, "settings": {}}, ensure_ascii=False),
        encoding="utf-8")


# 桩宿主（真 PluginHost 会写文件，单测用桩；§4/§8 用真 PluginHost + 真加载）
class _StubHost:
    def __init__(self):
        self.hooks = {}
        self.routes = {}
        self.daemon = None
        self.logs = []

    def log(self, m):
        self.logs.append(str(m))

    def data_store(self, n, k, v):
        pass

    def data_load(self, n, k, d=None):
        return d

    def setting(self, n, k, d=None):
        return d


# ============================================================ 0 词表存在性（RED 哨兵）
if not hasattr(P, "PERM_TABLE") or not hasattr(P, "PluginPermissionError") \
        or not hasattr(P, "parse_permissions"):
    print("FAIL 词表常量 PERM_TABLE / PluginPermissionError / parse_permissions 未实现")
    print("FAIL （其余分组全部依赖词表，本轮 RED 到此为止）")
    print("汇总：FAIL 2 项起（RED 阶段）")
    sys.exit(1)

# ============================================================ 1 词表自洽
# （WP-16 D2 起 PluginAPI 带类属性 sandboxed 标记——它是标记不是方法，
#   词表本就只管方法，这里只数可调用成员；owner_qq 是隐含允许的新方法，
#   记在 _EXTRA_METHOD_PERM 里值为 None，同样算有归属）
pub = [n for n in dir(P.PluginAPI) if not n.startswith("_")
       and callable(getattr(P.PluginAPI, n, None))]
uncovered = [m for m in pub
             if m not in P._METHOD_PERM and m not in P.IMPLIED_METHODS
             and m not in P._EXTRA_METHOD_PERM]
chk("1a 词表覆盖全部公开方法（隐含之外的都有归属）", not uncovered, uncovered)
seen = {}
dup = []
for pid, e in P.PERM_TABLE.items():
    if e.get("enforced"):
        for m in e.get("methods", ()):
            if m in seen:
                dup.append((m, seen[m], pid))
            seen[m] = pid
chk("1b 每个受强制方法只属于一个 ID", not dup, dup)
no_method = [pid for pid, e in P.PERM_TABLE.items()
             if e.get("enforced") and not e.get("methods")]
chk("1c 受强制 ID 都至少带一个方法", not no_method, no_method)
with_methods = [pid for pid, e in P.PERM_TABLE.items()
                if not e.get("enforced") and e.get("methods")]
chk("1d 仅告知 ID 不带方法（接口层无法拦）", not with_methods, with_methods)
bad_id = [pid for pid in P.PERM_TABLE
          if not re.fullmatch(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*", pid)]
chk("1e 权限 ID 格式合法", not bad_id, bad_id)
no_desc = [pid for pid, e in P.PERM_TABLE.items() if not str(e.get("desc") or "").strip()]
chk("1f 每个权限都有一句给人看的说明", not no_desc, no_desc)
chk("1g 隐含允许恰为 log/store/load/setting",
    set(P.IMPLIED_METHODS) == {"log", "store", "load", "setting"}, sorted(P.IMPLIED_METHODS))

# ============================================================ 2 parse_permissions
pp = P.parse_permissions({})
chk("2a 字段缺失 → declared=False 全空",
    pp["declared"] is False and not pp["enforced"] and not pp["advisory"]
    and not pp["unknown"] and not pp["invalid"], pp)
pp = P.parse_permissions({"permissions": ["context.inject", "network", "context.inject"]})
chk("2b 合法混合：强制/仅告知分区、重复去重、保持声明序",
    list(pp["enforced"]) == ["context.inject"] and list(pp["advisory"]) == ["network"]
    and pp["declared"] is True, pp)
pp = P.parse_permissions({"permissions": ["hooks.tick", "bogus.id", "nope.perm"]})
chk("2c 未知 ID 进 unknown、已知照常归位",
    list(pp["unknown"]) == ["bogus.id", "nope.perm"]
    and list(pp["enforced"]) == ["hooks.tick"], pp)
for bad in ("hooks.tick", {"permissions": 3}, ["hooks.tick", 3]):
    pp = P.parse_permissions({"permissions": bad})
    if pp["invalid"] is True and not pp["enforced"] and pp["declared"] is True:
        continue
    chk("2d 类型不对 → invalid（%r）" % (bad,), False, pp)
    break
else:
    chk("2d 类型不对（字符串/数字/混入非字符串）→ invalid=True、不放行任何东西", True)

# ============================================================ 3 强制单测（桩宿主）
h = _StubHost()
api = P.PluginAPI(h, "unit_test", perms=P.parse_permissions(
    {"permissions": ["context.inject"]}))
api.inject_context(lambda *a, **k: "x")
chk("3a 声明了的钩子注册放行", h.hooks.get("unit_test", {}).get("inject") is not None)
try:
    api.send("group", "123", "hello")
    chk("3b 未声明 send → 抛 PluginPermissionError", False, "没有抛")
except P.PluginPermissionError:
    chk("3b 未声明 send → 抛 PluginPermissionError", True)
except Exception as e:
    chk("3b 未声明 send → 抛 PluginPermissionError", False, repr(e))
n_deny = sum(1 for line in h.logs if "PLUGIN_PERM_DENY" in line)
chk("3c DENY 日志两次调用只打一行", n_deny == 1, h.logs)
try:
    api.log("hi"); api.store("k", 1); api.load("k"); api.setting("k")
    chk("3d 隐含允许四个恒放行", True)
except P.PluginPermissionError as e:
    chk("3d 隐含允许四个恒放行", False, repr(e))
try:
    api.send("group", "123", "x")
    chk("3e 第二次调用仍抛（不静默放行）", False, "没有抛")
except P.PluginPermissionError:
    chk("3e 第二次调用仍抛（不静默放行）", True)
h2 = _StubHost()
api2 = P.PluginAPI(h2, "unit_undecl", perms=P.parse_permissions({}))
try:
    api2.send("group", "123", "x")
    chk("3f 清单没声明 → 全放行（走到 daemon 缺失的 RuntimeError）", False, "没抛")
except P.PluginPermissionError as e:
    chk("3f 清单没声明 → 全放行", False, repr(e))
except RuntimeError:
    chk("3f 清单没声明 → 全放行（走到 daemon 缺失的 RuntimeError）", True)
api3 = P.PluginAPI(_StubHost(), "unit_default")
try:
    api3.send("group", "123", "x")
    chk("3g 无 perms 参数（旧调用形态）→ 全放行", False, "没抛")
except P.PluginPermissionError as e:
    chk("3g 无 perms 参数（旧调用形态）→ 全放行", False, repr(e))
except RuntimeError:
    chk("3g 无 perms 参数（旧调用形态）→ 全放行", True)
h4 = _StubHost()
api4 = P.PluginAPI(h4, "unit_full", perms=P.parse_permissions(
    {"permissions": ["message.send", "message.react", "presence.set", "voice.read",
                     "hooks.tick", "hooks.message", "context.inject", "http.route"]}))
blocked = []
for m, call in (("route", lambda: api4.route("m", lambda a: {})),
                ("send", lambda: api4.send("group", "1", "x")),
                ("send_image", lambda: api4.send_image("group", "1", "p")),
                ("send_voice", lambda: api4.send_voice("group", "1", "p")),
                ("set_msg_reaction", lambda: api4.set_msg_reaction("1", "2")),
                ("get_voice_file", lambda: api4.get_voice_file("1")),
                ("set_qq_status", lambda: api4.set_qq_status("online")),
                ("set_typing", lambda: api4.set_typing("1")),
                ("on_tick", lambda: api4.on_tick(lambda d: None)),
                ("every", lambda: api4.every(60, lambda d: None)),
                ("inject_context", lambda: api4.inject_context(lambda *a: "")),
                ("on_message", lambda: api4.on_message(lambda m: None)),
                ("on_observe", lambda: api4.on_observe(lambda m: None))):
    try:
        call()
    except P.PluginPermissionError as e:
        blocked.append(m)
    except Exception:
        pass   # daemon 缺失的 RuntimeError 等都算 guard 放行了
chk("3h 全声明时 13 个受强制方法全部过 guard", not blocked, blocked)

# ============================================================ 4 load_all 集成（临时用户插件）
UDIR = pathlib.Path(P.USER_DIR)
UDIR.mkdir(parents=True, exist_ok=True)


def write_user_plugin(name, manifest, src=PERM_TEST_SRC):
    d = UDIR / name
    d.mkdir(parents=True, exist_ok=True)
    manifest = dict(manifest)
    manifest["name"] = name
    (d / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (d / "plugin.py").write_text(src, encoding="utf-8")
    return d


def rm_user_plugin(name):
    shutil.rmtree(UDIR / name, ignore_errors=True)


write_user_plugin("permtest_ok", {"title": "声明齐全",
                                  "permissions": ["context.inject"]})
state_file({"permtest_ok": True})
host = P.PluginHost(log_fn=lambda m: None)
host.load_all()
mod = sys.modules.get("qqplugin_permtest_ok")
api_ok = getattr(mod, "_API", None)
chk("4a 声明齐全的临时插件加载成功", api_ok is not None
    and "permtest_ok" in host._loaded_names, getattr(host, "_loaded_names", None))
try:
    api_ok.send("group", "1", "x")
    chk("4b 通过 load_all 拿到的 api 照常强制（send 未声明 → 抛）", False, "没抛")
except P.PluginPermissionError:
    chk("4b 通过 load_all 拿到的 api 照常强制（send 未声明 → 抛）", True)
except Exception as e:
    chk("4b 通过 load_all 拿到的 api 照常强制（send 未声明 → 抛）", False, repr(e))

write_user_plugin("permtest_unknown", {"title": "带未知 ID",
                                       "permissions": ["message.send", "bogus.id"]},
                  src=PERM_STASH_SRC)
state_file({"permtest_ok": True, "permtest_unknown": True})
logs4 = []
host = P.PluginHost(log_fn=logs4.append)
host.load_all()
n_warn = sum(1 for l in logs4 if "PLUGIN_PERM_UNKNOWN" in l and "permtest_unknown" in l)
chk("4c 未知 ID → 恰一行 PLUGIN_PERM_UNKNOWN 警告", n_warn == 1,
    [l for l in logs4 if "PERM_UNKNOWN" in l])
api_uk = getattr(sys.modules.get("qqplugin_permtest_unknown"), "_API", None)
try:
    api_uk.send("group", "1", "x")
    chk("4d 已知的 message.send 照常放行（RuntimeError=guard 过了）", False, "没抛")
except P.PluginPermissionError as e:
    chk("4d 已知的 message.send 照常放行（RuntimeError=guard 过了）", False, repr(e))
except RuntimeError:
    chk("4d 已知的 message.send 照常放行（RuntimeError=guard 过了）", True)
try:
    api_uk.set_typing("1")
    chk("4e 未声明的 presence.set 仍拦", False, "没抛")
except P.PluginPermissionError:
    chk("4e 未声明的 presence.set 仍拦", True)
except Exception as e:
    chk("4e 未声明的 presence.set 仍拦", False, repr(e))
chk("4f 未知 ID 不炸加载", "permtest_unknown" in host._loaded_names, host._loaded_names)

write_user_plugin("permtest_badtype", {"title": "类型不对",
                                       "permissions": "hooks.tick"},
                  src=PERM_STASH_SRC)
state_file({"permtest_badtype": True})
logs5 = []
host = P.PluginHost(log_fn=logs5.append)
host.load_all()
n_warn = sum(1 for l in logs5 if "PLUGIN_PERM_UNKNOWN" in l and "permtest_badtype" in l)
chk("4g 类型不对 → 一行 PLUGIN_PERM_UNKNOWN 警告", n_warn == 1,
    [l for l in logs5 if "PERM_UNKNOWN" in l])
api_bt = getattr(sys.modules.get("qqplugin_permtest_badtype"), "_API", None)
try:
    api_bt.on_tick(lambda d: None)
    chk("4h 类型不对 → 不放行任何受强制方法", False, "没抛")
except P.PluginPermissionError:
    chk("4h 类型不对 → 不放行任何受强制方法", True)
except Exception as e:
    chk("4h 类型不对 → 不放行任何受强制方法", False, repr(e))
rm_user_plugin("permtest_unknown")
rm_user_plugin("permtest_badtype")
rm_user_plugin("permtest_ok")
sys.modules.pop("qqplugin_permtest_ok", None)
sys.modules.pop("qqplugin_permtest_unknown", None)
sys.modules.pop("qqplugin_permtest_badtype", None)

# ============================================================ 5 install_from_zip 拒绝
z_uk = make_zip("perm_unknown", {"name": "perm_unknown", "title": "未知 ID",
                                 "permissions": ["hooks.tick", "bogus.id"]})
r = P.install_from_zip(z_uk)
chk("5a 未知 ID → 拒绝且错误列出未知项",
    r.get("ok") is False and "bogus.id" in str(r.get("error")), r)
z_bt = make_zip("perm_badtype", {"name": "perm_badtype", "title": "类型不对",
                                 "permissions": "hooks.tick"})
r = P.install_from_zip(z_bt)
chk("5b 类型不对 → 拒绝", r.get("ok") is False
    and "permissions" in str(r.get("error")), r)
chk("5c 被拒的包没有落进用户插件目录",
    not (UDIR / "perm_unknown").exists() and not (UDIR / "perm_badtype").exists())

# ============================================================ 6 预览两步
z_v1 = make_zip("permfull", {"name": "permfull", "title": "测试插件", "version": "1.0.0",
                             "description": "两步制测试用",
                             "permissions": ["hooks.tick", "network"]})
r = P.install_from_zip(z_v1)
chk("6a 合法声明包安装成功", r.get("ok") is True, r)
z_v2 = make_zip("permfull", {"name": "permfull", "title": "测试插件", "version": "2.0.0",
                             "description": "两步制测试用",
                             "permissions": ["hooks.tick", "presence.set", "network"]})
pv = P.preview_from_zip(z_v2)
chk("6b 预览：名称/版本/declared/分区",
    pv.get("ok") is True and pv.get("name") == "permfull"
    and pv.get("version") == "2.0.0" and pv["declared"] is True
    and [e["id"] for e in pv["enforced"]] == ["hooks.tick", "presence.set"]
    and [e["id"] for e in pv["advisory"]] == ["network"], pv)
chk("6c 预览：与已装版本相比新增 presence.set",
    pv.get("new_perms") == ["presence.set"]
    and pv.get("installed_version") == "1.0.0", pv)
z_pl = make_zip("permplain", {"name": "permplain", "title": "没声明权限",
                              "version": "1.0.0"})
pv2 = P.preview_from_zip(z_pl)
chk("6d 没声明字段的预览：declared=False",
    pv2.get("ok") is True and pv2["declared"] is False
    and not pv2["enforced"] and not pv2["advisory"], pv2)
z_uk2 = make_zip("perm_unknown2", {"name": "perm_unknown2", "title": "未知 ID",
                                   "permissions": ["bogus.id"]})
pv3 = P.preview_from_zip(z_uk2)
chk("6e 预览带未知 ID：unknown 列出 + would_reject",
    pv3.get("ok") is True and list(pv3.get("unknown") or []) == ["bogus.id"]
    and "bogus.id" in str(pv3.get("would_reject")), pv3)

# market_preview：打桩下载（zip 字节来自本地文件，绝不出网）
zip_bytes = pathlib.Path(z_v2).read_bytes()
with (patched(P, market_list=lambda url=None, force=False: {
        "ok": True, "plugins": [{"name": "permfull", "version": "2.0.0",
                                 "title": "测试插件", "description": "",
                                 "zip": "https://github.com/x/permfull-2.0.0.zip",
                                 "size": len(zip_bytes), "sha256": ""}]}),
      patched(P, _http_get=lambda url, timeout=20, _hops=0, progress=None: zip_bytes)):
    mpv = P.market_preview("permfull")
chk("6f market_preview：落 incoming + preview_file + 预览字段",
    mpv.get("ok") is True and mpv.get("preview_file")
    and pathlib.Path(P.INCOMING_DIR, mpv["preview_file"]).is_file()
    and [e["id"] for e in mpv["enforced"]] == ["hooks.tick", "presence.set"], mpv)
side = pathlib.Path(P.INCOMING_DIR, mpv["preview_file"] + ".json")
chk("6g 预览落包带 sha256 边车记录",
    side.is_file() and json.loads(side.read_text(encoding="utf-8")).get("sha256"), side)

# 篡改字节 → 安装拒绝（预览的包和装进去的包必须是同一份）
tgt = pathlib.Path(P.INCOMING_DIR, mpv["preview_file"])
tgt.write_bytes(tgt.read_bytes() + b"tampered")
r = P.install_previewed(mpv["preview_file"])
chk("6h 预览包被篡改 → 拒绝安装", r.get("ok") is False, r)
mpv2 = None
with (patched(P, market_list=lambda url=None, force=False: {
        "ok": True, "plugins": [{"name": "permfull", "version": "2.0.0",
                                 "title": "测试插件", "description": "",
                                 "zip": "https://github.com/x/permfull-2.0.0.zip",
                                 "size": len(zip_bytes), "sha256": ""}]}),
      patched(P, _http_get=lambda url, timeout=20, _hops=0, progress=None: zip_bytes)):
    mpv2 = P.market_preview("permfull")
r = P.install_previewed(mpv2["preview_file"])
chk("6i install_previewed：原包安装成功、装后清掉预览包",
    r.get("ok") is True and not pathlib.Path(P.INCOMING_DIR, mpv2["preview_file"]).exists(), r)
mf_installed = json.loads((UDIR / "permfull" / "manifest.json").read_text(encoding="utf-8"))
pp_installed = P.parse_permissions(mf_installed)
chk("6j 装进去的清单解析与预览一致",
    list(pp_installed["enforced"]) == [e["id"] for e in mpv2["enforced"]]
    and list(pp_installed["advisory"]) == [e["id"] for e in mpv2["advisory"]]
    and pp_installed["declared"] == mpv2["declared"], (dict(pp_installed), mpv2.get("enforced")))
r = P.install_from_zip(z_v1)   # 降回 v1：端点两步制（6o）才有「v1→v2」可等
chk("6j2 已装版本降回 v1", r.get("ok") is True, r)
r = P.install_previewed("nonexistent-999.zip")
chk("6k 预览包缺失/过期 → 拒绝并提示重新预览", r.get("ok") is False
    and "预览" in str(r.get("error")), r)

# 端点：preview（打桩）/ preview-zip（带 zip 参数免弹窗）/ market-install
with (patched(P, market_list=lambda url=None, force=False: {
        "ok": True, "plugins": [{"name": "permfull", "version": "2.0.0",
                                 "title": "测试插件", "description": "",
                                 "zip": "https://github.com/x/permfull-2.0.0.zip",
                                 "size": len(zip_bytes), "sha256": ""}]}),
      patched(P, _http_get=lambda url, timeout=20, _hops=0, progress=None: zip_bytes)):
    code, b = ui_call("do_POST", "/api/plugins/preview", {"name": "permfull"})[0]
chk("6l 端点 /api/plugins/preview：200 + 预览字段 + preview_file",
    code == 200 and b.get("ok") is True and b.get("preview_file")
    and [e["id"] for e in b["enforced"]] == ["hooks.tick", "presence.set"], (code, b))
code, b = ui_call("do_POST", "/api/plugins/preview-zip", {"zip": z_pl})[0]
chk("6m 端点 /api/plugins/preview-zip：返回预览与所选路径、declared=False",
    code == 200 and b.get("ok") is True and b.get("zip") == z_pl
    and b.get("declared") is False, (code, b))
code, b = ui_call("do_POST", "/api/plugins/market-install", {"name": "permfull"})[0]
chk("6n 端点 market-install 缺 preview_file → 拒绝（两步制）",
    code == 200 and b.get("ok") is False and "预览" in str(b.get("error")), (code, b))
with (patched(P, market_list=lambda url=None, force=False: {
        "ok": True, "plugins": [{"name": "permfull", "version": "2.0.0",
                                 "title": "测试插件", "description": "",
                                 "zip": "https://github.com/x/permfull-2.0.0.zip",
                                 "size": len(zip_bytes), "sha256": ""}]}),
      patched(P, _http_get=lambda url, timeout=20, _hops=0, progress=None: zip_bytes)):
    code, b = ui_call("do_POST", "/api/plugins/preview", {"name": "permfull"})[0]
pf = b.get("preview_file")
ui_call("do_POST", "/api/plugins/market-install", {"name": "permfull", "preview_file": pf})
deadline = time.time() + 10
ok_upd = False
while time.time() < deadline:
    mfp = UDIR / "permfull" / "manifest.json"
    if mfp.is_file() and json.loads(mfp.read_text(encoding="utf-8")).get("version") == "2.0.0":
        ok_upd = True
        break
    time.sleep(0.2)
chk("6o 端点 market-install 带 preview_file → 后台任务装的就是预览那份 v2", ok_upd)
r = P.uninstall("permfull")
chk("6p 清理测试插件 permfull", r.get("ok") is True, r)
r = P.install_from_zip(z_pl)
chk("6q 装入未声明插件（§9 列表用）", r.get("ok") is True, r)

# ============================================================ 7 内置插件声明真实性（静态）
EXPECT = {
    "weather": (["context.inject"], ["network"]),
    "qq_status": (["http.route", "hooks.tick", "presence.set"], ["files.write"]),
    "member_profiles": (["hooks.tick", "context.inject"],
                        ["model.call", "history.read", "files.write"]),
    "env_pulse": (["context.inject"], ["system.read"]),
}
for name, (enf, adv) in EXPECT.items():
    mf = json.loads((SCRIPTS / "plugins" / name / "manifest.json").read_text(encoding="utf-8"))
    ppb = P.parse_permissions(mf)
    chk("7a %s manifest 声明与派单一致" % name,
        list(ppb["enforced"]) == enf and list(ppb["advisory"]) == adv, dict(ppb))
    src = (SCRIPTS / "plugins" / name / "plugin.py").read_text(encoding="utf-8")
    used = set(re.findall(r"\b(?:api|_API)\.([a-z_][a-z0-9_]*)\s*\(", src))
    allowed = set(P.IMPLIED_METHODS)
    for pid in list(ppb["enforced"]) + list(ppb["advisory"]):
        allowed |= set(P.PERM_TABLE[pid]["methods"])
    # WP-16 D2：六个新方法不进 PERM_TABLE[pid]["methods"]，按 _EXTRA_METHOD_PERM
    # 反查（声明了 model.call 的插件引用 api.call_model 也算在声明内；
    # owner_qq 是 None＝隐含允许，恒在允许集合里）
    declared = set(ppb["enforced"]) | set(ppb["advisory"])
    for _m, _pid in P._EXTRA_METHOD_PERM.items():
        if _pid is None or _pid in declared:
            allowed.add(_m)
    over = used - allowed
    chk("7b %s plugin.py 引用的方法都在声明的∪隐含允许里" % name, not over,
        sorted(over))

# ============================================================ 8 内置插件真加载真跑钩子
# WP-16 D4：内置四个插件的 manifest 标了 "sandbox": true，总开关默认开 →
# 开着时它们会被分到沙箱拨，本节的同进程断言不再成立。加载前把总开关写进
# 临时数据目录的 app_config.json（qq_plugins 走 qq_common.load_app_config()
# 读它，该函数没有缓存、每次现读，直接写文件即可生效）。
(pathlib.Path(_TMP) / "app_config.json").write_text(
    json.dumps({"owner_qq": "10001", "plugin_sandbox_enabled": False}),
    encoding="utf-8")
state_file({n: True for n in EXPECT})
logs8 = []
host = P.PluginHost(log_fn=logs8.append)
# env_pulse 读主人账号走 api.owner_qq()（WP-16 D4），它要宿主注入 owner_qq 能力
# （生产里由 agent 注入）。不注入的话下面 8e 恒过、采集根本没跑到（D4 审查应-1）
host.caps.update(owner_qq=lambda: "10001")
host.load_all()
bad = [l for l in logs8 if "PLUGIN_LOAD_FAIL" in l or "PLUGIN_PERM_DENY" in l
       or "PLUGIN_PERM_UNKNOWN" in l]
chk("8a 四个内置插件加载：无 LOAD_FAIL / PERM_DENY / PERM_UNKNOWN", not bad, bad)
for name in EXPECT:
    if name not in host._loaded_names:
        chk("8b %s 已加载" % name, False, host._loaded_names)
        break
else:
    chk("8b 四个内置插件全部加载", True)
# 注册期就被拦的插件会 PLUGIN_LOAD_FAIL——上面断言已覆盖；这里真跑钩子：
host.run_ticks(None)   # member_profiles 的 every 首拍立即跑（空白名单→空历史→返回）
bad = [l for l in logs8 if "PLUGIN_TICK_FAIL" in l or "PLUGIN_PERM_DENY" in l]
chk("8c run_ticks 全部钩子跑一遍：无 TICK_FAIL / PERM_DENY", not bad, bad)
host.inject_all("group", "20001", sender_id=None)
bad = [l for l in logs8 if "PLUGIN_INJECT_FAIL" in l or "PLUGIN_PERM_DENY" in l]
chk("8d 群聊注入：无 INJECT_FAIL / PERM_DENY", not bad, bad)
r8e = host.inject_all("private", "10001", sender_id="10001", sender_name="测试")
bad = [l for l in logs8 if "PLUGIN_INJECT_FAIL" in l or "PLUGIN_PERM_DENY" in l]
chk("8e 主人私聊注入（env_pulse ctypes 只读采集真跑一遍）：无异常", not bad, bad)
chk("8e2 主人私聊注入里有 env_pulse 的电脑环境块（采集真的跑到了）",
    "主人的电脑环境" in str(r8e or ""), str(r8e or "")[:80])
r = host.routes.get("qq_status", {}).get("statuses", lambda a: {"ok": False})({})
chk("8f qq_status 的 route 直调可用", r.get("ok") is True, r)

# ============================================================ 9 页面源码
ui_src = _ui_page.ui_source(str(SCRIPTS))  # WP-36：单文件形态（已归一 LF）
m = re.search(r"const _PL_PERM_BOUNDARY=.*?(?=\nasync function plUninstall\()",
              ui_src, re.S)
seg = m.group(0) if m else ""
m2 = re.search(r"async function mktInstall\(.*?(?=\n/\* SBX-START|\nasync function |\nfunction )", ui_src, re.S)
seg += m2.group(0) if m2 else ""
m3 = re.search(r"async function plInstall\(.*?(?=\nasync function |\nfunction )", ui_src, re.S)
seg += m3.group(0) if m3 else ""
VENDORS = ("glm", "zhipu", "anthropic", "openai", "claude", "deepseek",
           "kimi", "qwen", "gemini", "gpt")
hits = [v for v in VENDORS if v in seg.lower()]
chk("9a 新弹窗片段无厂商/模型名", seg and not hits, hits)
chk("9b 弹窗含如实边界句", "权限声明只约束插件接口" in seg and "同一进程" in seg)
chk("9c 弹窗含未声明警告句", "这个插件没有声明权限" in seg)
chk("9d 更新增权限标记「比当前版本多要的」", "比当前版本多要的" in seg)
chk("9e 旧「plugins/incoming」文案已修（zip 安装不再提它）",
    "plugins/incoming" not in ui_src)
code, b = ui_call("do_GET", "/api/plugins")[0]
byname = {p["name"]: p for p in (b.get("plugins") or [])}
w = byname.get("weather") or {}
chk("9f /api/plugins 透出 permissions：weather 强制 context.inject、仅告知 network",
    code == 200 and w.get("permissions", {}).get("declared") is True
    and [e["id"] for e in w["permissions"]["enforced"]] == ["context.inject"]
    and [e["id"] for e in w["permissions"]["advisory"]] == ["network"],
    w.get("permissions"))
qs = byname.get("qq_status") or {}
chk("9h /api/plugins：qq_status 仅告知 files.write（直写应用配置，如实呈现）",
    [e["id"] for e in qs.get("permissions", {}).get("advisory", [])] == ["files.write"],
    qs.get("permissions"))
pl = byname.get("permplain") or {}
chk("9g /api/plugins：没声明的插件 declared=False",
    pl.get("permissions", {}).get("declared") is False, pl.get("permissions"))

# ============================================================ 收尾
try:
    shutil.rmtree(_TMP, ignore_errors=True)
except Exception:
    pass
print("汇总：%d 项失败" % len(fails))
sys.exit(1 if fails else 0)
