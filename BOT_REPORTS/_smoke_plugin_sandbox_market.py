# -*- coding: utf-8 -*-
r"""市场六插件迁沙箱冒烟（WP-16 D5 四插件＋P-2a hot_brief＋P-2b style_learn）。

分组：
  S 组  静态：六个 manifest 都有 "sandbox": true、JSON 合法、permissions 与
        改前相同（style_learn 除外——P-2b 补 history.read 与 persona.read，
        另有 S-2b 专项断言）；其余五个市场插件的 manifest 都没有 sandbox 字段；
        qq_daily_word 的 tick 注册不再把 _fetch 直接交出去（AST＋源码断言）；
        hot_brief 不再 import 任何 qq_ 开头宿主模块（含函数内延迟 import）、
        没有 api._host 直用、register/_auto_check 只起后台任务不交同步重活；
        style_learn 不再 import 任何 qq_ 开头宿主模块、没有 api._host /
        daemon. / group_whitelist 直用；改动文件行尾与改前一致（字节级：
        manifest 分类不变且恰好多一行、daily_word/style_learn plugin.py 纯
        LF、hot_brief plugin.py/page.js 纯 CRLF）；
        六个插件（含 lark_bridge 的 engine.py）不起子进程
        （普查，迁移前结论：没有）；语法全部合法（ast.parse）。
  D 组  qq_daily_word（进程内，不起宿主；假 api；全程把
        http.client.HTTPSConnection 换成假类，绝不联网）：
        ① _fetch_tick 0.5 秒内返回（假连接睡 2 秒）；
        ② 4 秒内临时数据目录出现 daily_word.json，date 是今天、text 取自假数据；
        ③ 上一轮没跑完时再调 _fetch_tick → 不重复起线程（假类只被构造一次）；
        ④ _line 当天读得到文件内容，输出与 改动前基线（提交 d397d8a）导出版对同一份文件逐字节相同；
        ⑤ 假连接抛异常 → 不写文件、log 有 FETCH_FAIL、线程标志复位（还能再试）；
        ⑥ 文件日期不是今天 → _line 返回空串（与改前一致）。
  HB 组 hot_brief（进程内，假 api；search_web / call_model 是计数桩，
        HTTPSConnection 换成即抛的假类）：
        ① 模块有后台任务接口（_JOB/_start_refresh/两个路由处理器）；
        ② register 路由表有 refresh_now/refresh_status；refresh_status 初始
        running=False、last=null；③ 到点 tick 0.5 秒内返回且起了任务
        （模型桩睡 2 秒）、last_auto_day 已记今天；④ 任务在跑时 refresh_now
        回「正在刷新」不重复起；⑤ 跑完 running 复位、last.ok=True、速览与
        历史文件落盘、两个 api 桩都被调过；⑥ 标志复位后能再起任务、状态
        流转收口字段齐；⑦ 来源全炸＋无关键词 → last.ok=False 带原因、不写
        文件。
  B 组  真沙箱端到端（真 PluginSandbox＋真 qq_plugin_host.py，脚本模式）：
        六个插件目录复制到临时内置目录、总开关开 → load_all / sandbox_wait
        后六个都 loaded、is_sandbox True；humanizer_zh 的注入与同进程逐字节
        相同（文本留给 R 组比对）；group_checkin 发群消息「签到」→ agent 侧
        data_load 读得到记录、同一个人再发不重复、board / today 两条 route
        可调且返回 dict；lark_bridge 加载成功、无配置时 tick 与 on_message
        都是空操作；run_ticks 快速返回（lark 2 秒内、daily_word 1 秒内——
        同一次计时）、日志无 tick_fail、宿主 state 一直 ready；
        hot_brief：PYTHONPATH 塞 sitecustomize 把宿主子进程的直连类换掉
        （request 即抛、主机名记入 blocked_hosts.log）→ 到点 tick 起的后台
        任务跑完、refresh_status.last 出现、联网与模型走 caps 桩（search/
        model 被调）、速览文件含模型桩标记、refresh_now 立即返回、再触发
        一轮跑完 ts 前进、状态形状正确、被拦主机名都在预期清单内（零出网）；
        style_learn 的 persona_names 路由经沙箱反向 RPC 能通（临时目录没有
        人设库 → ok=True、空名单、active 空串；persona.read 的完整专项在
        _smoke_plugin_persona_api.py）。
  R 组  总开关关：六个都同进程加载（is_sandbox False、hooks / routes 里有）；
        humanizer_zh 的块与 B 组（沙箱）逐字节相同；group_checkin 再签一人
        可记录（同进程 store/load 与 B 组共用同一份数据文件）；
        qq_daily_word 注入当天文件内容（与 D 组④同一期望串）；
        hot_brief 的 refresh_now 同进程起后台任务、整链跑完 last.ok=True、
        caps 桩被调、速览文件含模型桩标记。
  Z 组  收尾：无残留宿主子进程（Popen.poll() 核对）、临时目录已删。

隔离（照 _smoke_plugin_sandbox_builtin.py / _smoke_market_perms.py）：
import 被测模块之前把 QQBOT_DATA_DIR 指到一次性临时目录（%TEMP%\qqbot_audit
下、p16d5_ 前缀）；插件模块用 importlib.util.spec_from_file_location 按路径
加载；sys.dont_write_bytecode = True；进程内用例全程替换 HTTPSConnection
（绝不联网；真沙箱用例里宿主子进程经 PYTHONPATH 注入的 sitecustomize 把
直连类换掉，也一次网都不出）；真沙箱的宿主在 finally 里 sb.stop() 并按
Popen.poll() 等退出（kill 用被测模块的 qq_plugin_sandbox.kill_tree，不走
taskkill——它在本机会整段失灵）；跑完删临时目录、仓库里不留 __pycache__。
改动前基线用 git archive <改动前基线提交> market 导出到临时目录对比（四插件
基线钉在提交 d397d8a，不跟 HEAD 走；hot_brief 的红绿对照用派单基线提交
6958dec 的导出树跑本文件；仓库 core.autocrlf=true 会把导出物涂成 CRLF——
行尾断言不用导出物，按改前实测的字节分类断言）。

用法：python BOT_REPORTS/_smoke_plugin_sandbox_market.py
"""
import ast
import contextlib
import http.client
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
_TMP = tempfile.mkdtemp(prefix="p16d5_smoke_", dir=_AUDIT)
os.environ["QQBOT_DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"
sys.dont_write_bytecode = True

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "plugins" / "qq-bot" / "scripts"
HOST_PY = SCRIPTS / "qq_plugin_host.py"
MARKET = REPO / "market"
sys.path.insert(0, str(SCRIPTS))
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

DATA = os.path.join(_TMP, "data")
HEAD_MARKET = os.path.join(_TMP, "head", "market")
FOUR = ("humanizer_zh", "group_checkin", "lark_bridge", "qq_daily_word")
FIVE = FOUR + ("hot_brief",)   # P-2a：hot_brief 1.5.2 迁入沙箱（第五个）
SIX = FIVE + ("style_learn",)  # P-2b：style_learn 1.0.3 迁入沙箱（第六个）
OTHER5 = ("bili_scroll", "qq_chat_import",
          "wx_chat_import", "sing_svc", "bili_sub")
PERMS_BEFORE = {   # 改前实测（与 _smoke_market_perms 的 EXPECT 表一致）
    "humanizer_zh": ["context.inject"],
    "group_checkin": ["hooks.message", "http.route"],
    "lark_bridge": ["hooks.tick", "hooks.message", "message.send",
                    "network", "files.write"],
    "qq_daily_word": ["hooks.tick", "context.inject", "network", "files.write"],
    "hot_brief": ["hooks.tick", "http.route", "context.inject",
                  "network", "model.call", "files.write"],
}
# P-2b：style_learn 的权限不是「与改前相同」——persona_info 新接口把
# history.read 与 persona.read 补进清单（版本 1.0.2 → 1.0.3，见 S-2b）
PERMS_STYLE_LEARN = ["hooks.tick", "hooks.message", "context.inject",
                     "http.route", "model.call", "history.read",
                     "persona.read"]
# 行尾改前实测：humanizer/group_checkin 纯 LF（10/14 行）、lark/daily 纯 CRLF
# （14/9 行）；加 "sandbox": true 后各 +1 行。hot_brief 清单改前 CRLF 18 行。
# style_learn 清单改前纯 LF 18 行，改后 19 行。plugin.py：daily_word /
# style_learn 改前后纯 LF；hot_brief 改前后纯 CRLF。
EXPECT_LE_MF = {
    "humanizer_zh": ("LF", 11),
    "group_checkin": ("LF", 15),
    "lark_bridge": ("CRLF", 15),
    "qq_daily_word": ("CRLF", 10),
    "hot_brief": ("CRLF", 19),
    "style_learn": ("LF", 19),
}

# 改动前基线钉在迁移之前的那个提交，不跟着 HEAD 走（提交之后 HEAD 就是迁移后的
# 代码，对比的是自己、等于白测；D4 的冒烟入库当晚就这样红过）。以后有意改了
# 这四个插件的行为，把这里的提交号往前挪或改掉对应断言。
BASELINE_COMMIT = "d397d8a"
# 基线导出（只导出 market）：改动前基线（D 组④ _line 逐字节对比用）
r_arch = subprocess.run(
    ["git", "--no-optional-locks", "archive", BASELINE_COMMIT, "market"],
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


def load_plugin_mod(mod_name, py_path):
    """按路径加载插件模块（不碰真实插件目录的 import 缓存语义）。"""
    spec = importlib.util.spec_from_file_location(mod_name, str(py_path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def head_mod_path(name, fname="plugin.py"):
    """改动前基线（提交 d397d8a）导出版插件文件路径（导出失败返回 None）。"""
    p = pathlib.Path(HEAD_MARKET) / name / fname
    return p if p.is_file() else None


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


def write_word_file(text, date=None):
    """写一份每日一句数据文件（虚构文案；date 缺省＝今天）。"""
    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, "daily_word.json"), "w",
              encoding="utf-8") as f:
        json.dump({"date": date or time.strftime("%Y-%m-%d"), "text": text},
                  f, ensure_ascii=False)


class _NoNetConn:
    """进程内用例的 http.client 连接桩：记录并抛错，绝不出网。"""

    def __init__(self, host, port=None, timeout=None, **kw):
        self.host = str(host)

    def request(self, *a, **kw):
        raise OSError("冒烟隔离：进程内用例不允许联网（%s）" % self.host)

    def getresponse(self):
        raise OSError("冒烟隔离：进程内用例不允许联网")

    def close(self):
        pass


@contextlib.contextmanager
def patch_https(cls):
    """临时替换 http.client.HTTPSConnection（进程内用例的联网总闸）。"""
    old = http.client.HTTPSConnection
    http.client.HTTPSConnection = cls
    try:
        yield
    finally:
        http.client.HTTPSConnection = old


# ============================================================ S 组·静态
def group_s():
    for n in SIX:
        try:
            mf = json.loads((MARKET / n / "manifest.json").read_text(
                encoding="utf-8"))
        except Exception as e:
            mf = {}
            chk("S-0 %s manifest JSON 合法" % n, False, repr(e))
        chk("S-1 %s manifest JSON 合法且 sandbox=true" % n,
            mf.get("sandbox") is True, mf.get("sandbox"))
        if n in PERMS_BEFORE:
            chk("S-2 %s permissions 与改前相同" % n,
                mf.get("permissions") == PERMS_BEFORE[n],
                mf.get("permissions"))
    # P-2b：style_learn 权限＝改前 5 项＋history.read＋persona.read（对应新
    # 接口 persona_info），版本 1.0.2 → 1.0.3
    mf_sl = {}
    try:
        mf_sl = json.loads((MARKET / "style_learn" / "manifest.json")
                           .read_text(encoding="utf-8"))
    except Exception as e:
        chk("S-2b style_learn manifest JSON 合法", False, repr(e))
    perms_sl = mf_sl.get("permissions") or []
    chk("S-2b style_learn（P-2b）permissions＝改前＋history.read＋"
        "persona.read、版本 1.0.3",
        mf_sl.get("version") == "1.0.3" and perms_sl == PERMS_STYLE_LEARN,
        {"version": mf_sl.get("version"), "perms": perms_sl})
    other_bad = []
    for n in OTHER5:
        try:
            mf = json.loads((MARKET / n / "manifest.json").read_text(
                encoding="utf-8"))
            if "sandbox" in mf:
                other_bad.append("%s 有 sandbox=%r" % (n, mf.get("sandbox")))
        except Exception as e:
            other_bad.append("%s(读取异常 %r)" % (n, e))
    chk("S-3 其余五个市场插件的 manifest 都没有 sandbox 字段",
        not other_bad, other_bad)

    # qq_daily_word 的 tick 注册不再把 _fetch 直接交出去：
    # AST 断言 register 里 on_tick(every(120, lambda d: …)) 交出的调用名
    src = (MARKET / "qq_daily_word" / "plugin.py").read_text(encoding="utf-8")
    ok_t, det_t = False, "register 里找不到 on_tick(every(…, lambda …))"
    try:
        t = ast.parse(src)
        for nd in ast.walk(t):
            if not (isinstance(nd, ast.FunctionDef)
                    and nd.name == "register"):
                continue
            for c in ast.walk(nd):
                if not (isinstance(c, ast.Call)
                        and isinstance(c.func, ast.Attribute)
                        and c.func.attr == "on_tick" and c.args):
                    continue
                arg = c.args[0]
                if not (isinstance(arg, ast.Call)
                        and isinstance(arg.func, ast.Attribute)
                        and arg.func.attr == "every" and len(arg.args) > 1):
                    continue
                lam = arg.args[1]
                if not isinstance(lam, ast.Lambda):
                    continue
                names = [x.func.id for x in ast.walk(lam)
                         if isinstance(x, ast.Call)
                         and isinstance(x.func, ast.Name)]
                det_t = names
                if names == ["_fetch_tick"]:
                    ok_t = True
    except SyntaxError as e:
        det_t = repr(e)
    chk("S-4 tick 注册交出的是 _fetch_tick（不再直接交 _fetch）", ok_t, det_t)
    # register 函数体源码段里不得再出现 _fetch 的直接交付（_fetch 本身的定义
    # 与 _fetch_job 里的调用是合法的，只看 register）
    reg_seg = ""
    for nd in ast.walk(ast.parse(src)):
        if isinstance(nd, ast.FunctionDef) and nd.name == "register":
            reg_seg = ast.get_source_segment(src, nd) or ""
    no_direct = "_fetch(" not in reg_seg.replace("_fetch_tick(", "")
    chk("S-5 register 里不再有 api.on_tick(api.every(120, lambda d: _fetch(api)))",
        no_direct, reg_seg[:120])

    # 行尾字节级：manifest 分类不变且恰好多一行；plugin.py 纯 LF
    def le_stats(b):
        crlf = b.count(b"\r\n")
        lf = b.count(b"\n")
        return ("CRLF" if crlf == lf and crlf > 0
                else ("LF" if crlf == 0 else "MIXED")), crlf, lf

    ok_le, det_le = True, []
    for n in SIX:
        sc, _cc, lc = le_stats((MARKET / n / "manifest.json").read_bytes())
        es, el = EXPECT_LE_MF[n]
        if sc != es or lc != el:
            ok_le = False
            det_le.append("%s/manifest.json: %s %d 行（期望 %s %d 行）"
                          % (n, sc, lc, es, el))
    pysc, _cc2, _lc2 = le_stats(
        (MARKET / "qq_daily_word" / "plugin.py").read_bytes())
    if pysc != "LF":
        ok_le = False
        det_le.append("qq_daily_word/plugin.py: %s（期望 LF）" % pysc)
    slsc, _cc4, _lc4 = le_stats(
        (MARKET / "style_learn" / "plugin.py").read_bytes())
    if slsc != "LF":
        ok_le = False
        det_le.append("style_learn/plugin.py: %s（期望 LF）" % slsc)
    for rel in ("hot_brief/plugin.py", "hot_brief/page.js"):
        sc, _cc3, _lc3 = le_stats((MARKET / rel).read_bytes())
        if sc != "CRLF":
            ok_le = False
            det_le.append("%s: %s（期望 CRLF）" % (rel, sc))
    chk("S-6 改动文件行尾与改前一致（字节级：manifest 分类不变且恰好多"
        "一行；daily_word/style_learn plugin.py 纯 LF、hot_brief "
        "plugin.py/page.js 纯 CRLF）",
        ok_le, det_le)

    # 起子进程普查：六个插件（含 lark engine.py）没有 subprocess / Popen /
    # os.system / os.popen / close_fds（迁移前普查结论：没有）
    bad = []
    plugin_files = [(n, MARKET / n / "plugin.py") for n in SIX] + \
                   [("lark_bridge/engine", MARKET / "lark_bridge" / "engine.py")]
    for tag, p in plugin_files:
        s = p.read_text(encoding="utf-8")
        for pat in ("subprocess", "os.system", "os.popen", "Popen",
                    "close_fds"):
            if pat in s:
                bad.append("%s 含 %s" % (tag, pat))
    chk("S-7 六个插件（含 engine.py）都没有起子进程的地方——不存在子进程继承"
        "宿主 stdin / close_fds=False 的调用点", not bad, bad)

    ok_syn, det_syn = True, []
    for n, p in plugin_files:
        try:
            ast.parse(p.read_text(encoding="utf-8"))
        except Exception as e:
            ok_syn = False
            det_syn.append("%s: %r" % (n, e))
    chk("S-8 插件源码语法合法（ast.parse，含 lark engine.py）", ok_syn, det_syn)

    # ---- P-2a：hot_brief 迁沙箱专项静态断言 ----
    hb_src = (MARKET / "hot_brief" / "plugin.py").read_text(encoding="utf-8")
    hb_imports = set()
    try:
        hb_tree = ast.parse(hb_src)
        for nd in ast.walk(hb_tree):
            if isinstance(nd, ast.Import):
                for a in nd.names:
                    hb_imports.add(a.name.split(".")[0])
            elif isinstance(nd, ast.ImportFrom):
                if nd.module:
                    hb_imports.add(nd.module.split(".")[0])
    except SyntaxError as e:
        chk("S-9 hot_brief plugin.py 可解析", False, repr(e))
    qq_bad = sorted(m for m in hb_imports
                    if m.startswith("qq_") and m != "qq_common")
    chk("S-9 hot_brief 不再 import 任何 qq_ 开头的宿主模块（含函数内延迟"
        " import；qq_bot_agent 也不许）", hb_imports and not qq_bad,
        {"imports": sorted(hb_imports), "bad": qq_bad})
    chk("S-10 hot_brief 没有 api._host / 宿主内部对象直用",
        "_host" not in hb_src and "daemon." not in hb_src, "-")
    seg = {}
    for nd in ast.walk(ast.parse(hb_src)):
        if isinstance(nd, ast.FunctionDef) and nd.name in ("register",
                                                           "_auto_check"):
            seg[nd.name] = ast.get_source_segment(hb_src, nd) or ""
    reg = seg.get("register", "")
    auto = seg.get("_auto_check", "")
    chk("S-11 register：refresh_now 交给 _route_refresh_now、新增 refresh_status"
        " 路由、不再把 _refresh 直接交给路由",
        "_route_refresh_now(api)" in reg and "refresh_status" in reg
        and "_refresh(api)" not in reg.replace("_route_refresh_now(api)", ""),
        reg[:200] or "register 未解析到")
    chk("S-12 _auto_check：到点只起后台任务（_start_refresh），不再同步跑"
        " _refresh",
        "_start_refresh(api)" in auto
        and "_refresh(api)" not in auto.replace("_start_refresh(api)", ""),
        auto[:200] or "_auto_check 未解析到")

    # ---- P-2b：style_learn 迁沙箱专项静态断言 ----
    sl_src = (MARKET / "style_learn" / "plugin.py").read_text(
        encoding="utf-8")
    sl_imports = set()
    try:
        sl_tree = ast.parse(sl_src)
        for nd in ast.walk(sl_tree):
            if isinstance(nd, ast.Import):
                for a in nd.names:
                    sl_imports.add(a.name.split(".")[0])
            elif isinstance(nd, ast.ImportFrom):
                if nd.module:
                    sl_imports.add(nd.module.split(".")[0])
    except SyntaxError as e:
        chk("S-13 style_learn plugin.py 可解析", False, repr(e))
    sl_qq_bad = sorted(m for m in sl_imports
                       if m.startswith("qq_") and m != "qq_common")
    chk("S-13 style_learn 不再 import 任何 qq_ 开头的宿主模块（含函数内延迟"
        " import；qq_bot_agent / qq_style_store 也不许）",
        bool(sl_imports) and not sl_qq_bad,
        {"imports": sorted(sl_imports), "bad": sl_qq_bad})
    chk("S-14 style_learn 没有 api._host / daemon. / group_whitelist 直用，"
        "没有 call_glm_with_fallback 残留",
        "_host" not in sl_src and "daemon." not in sl_src
        and "group_whitelist" not in sl_src
        and "call_glm_with_fallback" not in sl_src, "-")
    chk("S-15 style_learn 蒸馏与线程里走 api（call_model / group_names / "
        "persona_info / enabled_groups 都在源码里）",
        all(t in sl_src for t in ("api.call_model(", "api.group_names()",
                                  "api.persona_info()",
                                  "api.enabled_groups()")), "-")


# ============================================================ D 组·qq_daily_word 进程内
class FakeApiD:
    """假 api：log 记录（D 组进程内用例用）。"""

    def __init__(self):
        self.logs = []

    def log(self, msg):
        self.logs.append(str(msg))


class _FakeResp:
    def __init__(self, payload):
        self._p = payload

    def read(self):
        return json.dumps(self._p, ensure_ascii=False).encode("utf-8")

    def close(self):
        pass


WORD_TEXT = "测试句子：山把云顶出一个小缺口"
WORD_FROM = "虚构出处"
WORD_LINE = WORD_TEXT + "——" + WORD_FROM


class FakeSlowConn:
    """睡 2 秒后返回固定 JSON 的假 HTTPSConnection（D 组①—③）。"""

    count = 0

    def __init__(self, host, port=None, timeout=None, **kw):
        FakeSlowConn.count += 1

    def request(self, *a, **kw):
        time.sleep(2.0)

    def getresponse(self):
        return _FakeResp({"hitokoto": WORD_TEXT, "from": WORD_FROM})

    def close(self):
        pass


class FakeBoomConn:
    """request 即抛 OSError 的假 HTTPSConnection（D 组⑤）。"""

    count = 0

    def __init__(self, host, port=None, timeout=None, **kw):
        FakeBoomConn.count += 1

    def request(self, *a, **kw):
        raise OSError("boom（虚构故障）")

    def getresponse(self):
        raise OSError("boom（虚构故障）")

    def close(self):
        pass


def group_d():
    mod = load_plugin_mod("p16d5_daily_w", MARKET / "qq_daily_word" / "plugin.py")
    hm = head_mod_path("qq_daily_word")
    head = load_plugin_mod("p16d5_daily_head", hm) if hm else None
    if head is None:
        chk("D-4 基线可用（基线导出含 market）", False, "导出失败")
    fake = FakeApiD()
    path = os.path.join(DATA, "daily_word.json")

    # ①③②：_fetch_tick 立即返回；没跑完时再调不重复起线程；稍后文件出现
    try:
        mod._JOB
        has_new_api = True
    except AttributeError:
        has_new_api = False
    if not has_new_api:
        chk("D-0 模块有 _fetch_tick / _JOB / _JOB_LOCK", False,
            "改动前形态：没有 _fetch_tick")
    with patch_https(FakeSlowConn):
        # 「今天」以发起取句那一刻为准：后台线程写文件与下面读之间跨了零点的话，
        # 新的一天也算对（否则零点前后几秒里会假红——审查应-1）
        day0 = time.strftime("%Y-%m-%d")
        try:
            t0 = time.time()
            mod._fetch_tick(fake)
            dt = time.time() - t0
            chk("D-1 _fetch_tick 0.5 秒内返回（假连接睡 2 秒，回调不等联网）",
                has_new_api and dt < 0.5, "%.2fs" % dt)
            mod._fetch_tick(fake)      # 上一轮还没跑完
            chk("D-3 上一轮没跑完时再调 → 不重复起线程（假连接只被构造一次）",
                FakeSlowConn.count == 1, FakeSlowConn.count)
            appeared = wait_until(lambda: os.path.isfile(path), 4)
            ok_file = False
            if appeared:
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        d = json.load(f)
                    ok_file = (d.get("date") in (day0, time.strftime("%Y-%m-%d"))
                               and d.get("text") == WORD_LINE)
                except Exception as e:
                    ok_file = False
                    fake.logs.append("readback %r" % e)
            chk("D-2 4 秒内出现 daily_word.json，date 是今天、text 取自假数据",
                appeared and ok_file,
                (appeared, open(path, encoding="utf-8").read()[:120]
                 if appeared else "-"))
            wait_until(lambda: not mod._JOB["running"], 6)
            # ⑤：假连接抛异常 → 不写文件、log 有 FETCH_FAIL、标志复位
            if os.path.isfile(path):
                os.remove(path)
            logs_before = len(fake.logs)
            with patch_https(FakeBoomConn):
                mod._fetch_tick(fake)
                wait_until(lambda: not mod._JOB["running"], 5)
            no_file = not os.path.isfile(path)
            fail_logged = any("FETCH_FAIL" in l for l in fake.logs[logs_before:])
            chk("D-5 假连接抛异常：不写文件、log 有 FETCH_FAIL、线程标志复位",
                no_file and fail_logged and mod._JOB["running"] is False,
                (no_file, fail_logged, mod._JOB["running"]))
            c_before = FakeBoomConn.count
            with patch_https(FakeBoomConn):
                mod._fetch_tick(fake)      # 下一次 tick 还能再试
                wait_until(lambda: not mod._JOB["running"], 5)
            retried = FakeBoomConn.count > c_before
            chk("D-5b 标志复位后下一次 tick 能再次起线程", retried,
                (c_before, FakeBoomConn.count))
        except Exception as e:
            chk("D-? D 组异常", False, repr(e))
        finally:
            wait_until(lambda: not getattr(
                getattr(mod, "_JOB", None), "running", False), 6)

    # ④：_line 当天读得到内容，输出与 改动前基线（提交 d397d8a）导出版逐字节相同
    if head is not None:
        write_word_file("虚构句子：傍晚的风把晾着的衬衫吹成一面旗")
        mine = mod._line(None, None)
        theirs = head._line(None, None)
        chk("D-4 _line 当天输出与 改动前基线（提交 d397d8a）导出版逐字节相同（同一份文件）",
            isinstance(mine, str) and mine != "" and mine == theirs,
            (len(mine or ""), len(theirs or "")))
        # ⑥：日期不是今天 → 空串（与改前一致）
        write_word_file("虚构句子：昨天的话", date="2020-01-01")
        mine6 = mod._line(None, None)
        theirs6 = head._line(None, None)
        chk("D-6 文件日期不是今天 → _line 返回空串（与改前一致）",
            mine6 == "" and theirs6 == "", (mine6[:40], theirs6[:40]))
    # 收尾：别把 D 组的文件留给 B 组断言用（B 组宿主会自己写一份）
    if os.path.isfile(path):
        os.remove(path)


# ============================================================ HB 组·hot_brief 进程内
HB_STUB_SEARCH = "虚构搜索结果：热点甲要点、热点乙要点"


def _hb_stub_model(messages, route="plugin", budget_sec=None):
    """模型桩：回 3 行干净清单（带标记，用于证明最终文本出自桩）。"""
    user = ""
    for m in (messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            user = str(m.get("content") or "")
    return ("- 模型桩提炼%d字原料：虚构热点事件一：测试要点\n"
            "- 虚构热点事件二：要点乙\n"
            "- 虚构热点事件三：要点丙") % len(user)


class FakeApiHB:
    """hot_brief 进程内用例的假 api：load/store 走内存 dict；search_web 与
    call_model 是计数桩（证明联网与模型走 api，而不是宿主内部模块）。"""

    def __init__(self, search_fn=None, model_fn=None):
        self.routes = {}
        self.hooks = []
        self.injects = []
        self.logs = []
        self.store_d = {}
        self.search_calls = []
        self.model_calls = []
        self._search_fn = search_fn
        self._model_fn = model_fn

    def on_tick(self, fn):
        self.hooks.append(fn)

    def every(self, _n, fn):
        return fn

    def route(self, name, fn):
        self.routes[name] = fn

    def inject_context(self, fn):
        self.injects.append(fn)

    def log(self, msg):
        self.logs.append(str(msg))

    def load(self, key, default=None):
        return self.store_d.get(str(key), default)

    def store(self, key, val):
        self.store_d[str(key)] = val

    def search_web(self, q):
        self.search_calls.append(str(q))
        if self._search_fn is not None:
            return self._search_fn(str(q))
        return HB_STUB_SEARCH

    def call_model(self, messages, route="plugin", budget_sec=None):
        self.model_calls.append(str(route))
        if self._model_fn is not None:
            return self._model_fn(messages)
        return _hb_stub_model(messages)


def _hb_brief_path():
    return os.path.join(DATA, "hot_brief.json")


def _hb_hist_today():
    return os.path.join(DATA, "hot_history",
                        time.strftime("%Y-%m-%d") + ".json")


def _hb_cleanup_files():
    for p in (_hb_brief_path(), _hb_hist_today()):
        try:
            os.remove(p)
        except OSError:
            pass


def _hb_read_brief():
    d = {}
    if os.path.isfile(_hb_brief_path()):
        try:
            with open(_hb_brief_path(), "r", encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
    return d


def group_hb():
    mod = load_plugin_mod("p2a_hot_brief", MARKET / "hot_brief" / "plugin.py")
    need = ("_JOB", "_JOB_LOCK", "_start_refresh", "_refresh_job",
            "_route_refresh_now", "_route_refresh_status")
    missing = [n for n in need if not hasattr(mod, n)]
    chk("H-0 模块有后台任务接口（_JOB/_JOB_LOCK/_start_refresh/_refresh_job/"
        "两个路由处理器）", not missing, "缺：" + ";".join(missing))
    if missing:
        chk("H-x hot_brief 进程内后续用例（基线应红：无接口可跑，整组按红计）",
            False, "改动前形态")
        _hb_cleanup_files()
        return
    _hb_cleanup_files()
    # H-1：register 路由表里有 refresh_now / refresh_status，tick 与注入都注册
    fake = FakeApiHB()
    mod.register(fake)
    chk("H-1 register：refresh_now/refresh_status 路由＋on_tick＋注入都在",
        "refresh_now" in fake.routes and "refresh_status" in fake.routes
        and bool(fake.hooks) and bool(fake.injects), sorted(fake.routes))
    st = fake.routes["refresh_status"]({})
    chk("H-2 refresh_status 初始态：ok=True、running=False、last=None",
        st == {"ok": True, "running": False, "last": None}, st)
    # H-3～H-10：到点 tick 立即返回＋起任务；跑时再触发＝「正在刷新」；
    # 跑完标志复位、last.ok=True、文件落盘、search/model 桩都被调
    with mod._JOB_LOCK:
        mod._JOB.update(running=False, last=None)

    def slow_model(messages, route="plugin", budget_sec=None):
        time.sleep(2.0)
        return _hb_stub_model(messages)

    fake2 = FakeApiHB(model_fn=slow_model)
    fake2.store_d["query"] = "虚构关键词"
    fake2.store_d["auto_hh"] = 0        # 0:00 后必中：到点判断 deterministically 触发
    fake2.store_d["auto_mm"] = 0
    mod.register(fake2)                 # 让 hooks/routes 绑到 fake2
    with patch_https(_NoNetConn):      # 直抓（微博/百度）在进程内全被拦
        try:
            t0 = time.time()
            fake2.hooks[0](None)        # 到点检查（last_auto_day 空 → 必触发）
            dt = time.time() - t0
            chk("H-3 到点 tick 0.5 秒内返回（模型桩睡 2 秒，回调不等重活）",
                dt < 0.5, "%.2fs" % dt)
            chk("H-3b tick 起了任务：running=True、last_auto_day 已记今天",
                mod._JOB["running"] is True
                and fake2.store_d.get("last_auto_day")
                == time.strftime("%Y-%m-%d"),
                (dict(mod._JOB), fake2.store_d.get("last_auto_day")))
            r = fake2.routes["refresh_now"]({})
            chk("H-4 任务在跑时 refresh_now → 「正在刷新」且不重复起",
                r.get("ok") is False and r.get("running") is True
                and "正在刷新" in str(r.get("error") or ""), r)
            ok_done = wait_until(lambda: (not mod._JOB["running"])
                                 and mod._JOB["last"], 15)
            last = dict(mod._JOB.get("last") or {})
            chk("H-5 任务结束：running 复位、last.ok=True、无 error",
                ok_done and last.get("ok") is True
                and last.get("error") is None,
                {"done": ok_done, "last": last})
            chk("H-6 search_web / call_model 桩都被调过（联网与模型走 api）",
                len(fake2.search_calls) >= 1 and len(fake2.model_calls) >= 1,
                (fake2.search_calls, fake2.model_calls))
            d = _hb_read_brief()
            chk("H-7 速览文件落盘：date=今天、text 含模型桩标记",
                d.get("date") == time.strftime("%Y-%m-%d")
                and "模型桩提炼" in str(d.get("text") or ""),
                {"date": d.get("date"),
                 "text_head": str(d.get("text") or "")[:80]})
            chk("H-8 历史存档落盘（hot_history/今天.json）",
                os.path.isfile(_hb_hist_today()), _hb_hist_today())
            r2 = fake2.routes["refresh_now"]({})
            chk("H-9 标志复位后 refresh_now 能再起任务：ok=True、started=True",
                r2.get("ok") is True and r2.get("started") is True, r2)
            wait_until(lambda: not mod._JOB["running"], 15)
            st2 = fake2.routes["refresh_status"]({})
            last2 = st2.get("last") or {}
            chk("H-10 状态流转收口：running=False、last.ok=True、"
                "last 字段恰为 ts/ok/error",
                st2.get("running") is False and last2.get("ok") is True
                and set(last2) == {"ts", "ok", "error"}, st2)
        except Exception as e:
            chk("H-? HB 组异常", False, repr(e))
        finally:
            wait_until(lambda: not getattr(
                getattr(mod, "_JOB", None), "running", False), 15)
    # H-11/H-12：失败路径（来源全炸＋无关键词）→ last.ok=False 带原因、不写文件
    mod2 = load_plugin_mod("p2a_hot_brief_fail",
                           MARKET / "hot_brief" / "plugin.py")
    _hb_cleanup_files()
    fake3 = FakeApiHB()
    with patch_https(_NoNetConn):
        try:
            mod2._start_refresh(fake3)
            wait_until(lambda: not mod2._JOB["running"], 10)
            last3 = dict(mod2._JOB.get("last") or {})
            chk("H-11 来源全炸且无关键词：last.ok=False、error 带抓取失败原因、"
                "running 复位",
                last3.get("ok") is False
                and "热榜抓取失败" in str(last3.get("error") or "")
                and mod2._JOB["running"] is False, last3)
            chk("H-12 失败路径不写速览文件",
                not os.path.isfile(_hb_brief_path()), _hb_brief_path())
        except Exception as e:
            chk("H-? HB 失败路径异常", False, repr(e))
    _hb_cleanup_files()      # 别把文件留给 B 组的「出现」断言


# ============================================================ B 组·真沙箱端到端
L_TIMING_M = {"START_TIMEOUT": 8, "PING_TIMEOUT": 3, "LOAD_TIMEOUT": 8,
              "TICK_TIMEOUT": 3, "ROUTE_TIMEOUT": 5, "MSG_TIMEOUT": 1.2,
              "BACKOFF": (0.4,) * 7, "HEALTHY_RESET": 3600,
              "GIVEUP_CRASHES": 3, "GIVEUP_WINDOW": 30, "STUCK_MSG_TIMEOUTS": 2}

SBX = []          # 本冒烟创建的全部真沙箱（finally 统一停）
LOG = []
HB_CAP_CALLS = []   # B 组宿主 caps 桩的调用记录（search/model）


class FakeDaemonM:
    """记录型假 daemon（形态照 DaemonClient 的方法面；四个市场插件正常
    路径都不该调到它）。"""

    def __init__(self):
        self.calls = []

    def history(self, chat_type, chat_id, limit=20):
        self.calls.append(("history", str(chat_type), str(chat_id)))
        return []

    def send(self, chat_type, chat_id, texts, reply_message_id=None, **kw):
        self.calls.append(("send", str(chat_type), str(chat_id)))
        return {"ok": True}

    def group_names(self):
        return {"555001": "测试群"}

    def set_qq_status(self, kind):
        self.calls.append(("set_qq_status", str(kind)))
        return {"ok": True}


def group_b():
    set_app_config(plugin_sandbox_enabled=True)
    builtin = os.path.join(DATA, "plugins_builtin")
    shutil.rmtree(builtin, ignore_errors=True)
    os.makedirs(builtin, exist_ok=True)
    for n in SIX:
        shutil.copytree(str(MARKET / n), os.path.join(builtin, n),
                        ignore=shutil.ignore_patterns("__pycache__"))
    P.BUILTIN_DIR = builtin
    state_file({n: True for n in SIX})
    # lark_bridge 无配置文件：DATA/lark_config.json 不写 → tick 与 on_message
    # 都是空操作

    # P-2a 宿主子进程断网总闸：PYTHONPATH 塞一个 sitecustomize，宿主进程
    # 一启动就把直连类换掉（request 即抛，一次 socket 都不建）。被拦主机名
    # 记进 blocked_hosts.log，B-14 断言它们都在预期清单内。
    nonet_dir = os.path.join(_TMP, "noNet")
    os.makedirs(nonet_dir, exist_ok=True)
    blocked_log = os.path.join(nonet_dir, "blocked_hosts.log")
    try:
        os.remove(blocked_log)
    except OSError:
        pass
    sc_src = (
        "import http.client as _hc\n"
        "try:\n"
        "    _logf = open(%s, 'a', encoding='utf-8')\n"
        "except Exception:\n"
        "    _logf = None\n"
        "class _NoNetConn(object):\n"
        "    def __init__(self, host, port=None, timeout=None, **kw):\n"
        "        self.host = str(host)\n"
        "        if _logf is not None:\n"
        "            try:\n"
        "                _logf.write(self.host + '\\n')\n"
        "                _logf.flush()\n"
        "            except Exception:\n"
        "                pass\n"
        "    def request(self, *a, **kw):\n"
        "        raise OSError('smoke-no-net ' + self.host)\n"
        "    def getresponse(self):\n"
        "        raise OSError('smoke-no-net')\n"
        "    def close(self):\n"
        "        pass\n"
        "_hc.HTTPSConnection = _NoNetConn\n"
        "_hc.HTTPConnection = _NoNetConn\n"
    ) % repr(blocked_log)
    (pathlib.Path(nonet_dir) / "sitecustomize.py").write_text(
        sc_src, encoding="utf-8")
    old_pp = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = nonet_dir + \
        ((os.pathsep + old_pp) if old_pp else "")

    real_cls = P.qq_plugin_sandbox.PluginSandbox

    class _TimedSB(real_cls):
        def __init__(self, *a, **k):
            k.setdefault("timing", dict(L_TIMING_M))
            k.setdefault("cmd", [sys.executable, str(HOST_PY), "--parent-pid",
                                 str(os.getpid())])
            super().__init__(*a, **k)

    P.qq_plugin_sandbox.PluginSandbox = _TimedSB
    fake = FakeDaemonM()
    h = P.PluginHost(log_fn=LOG.append)
    h.daemon = fake
    # P-2a：hot_brief 的联网与模型走 api → 沙箱反向 RPC → 宿主 caps；
    # 桩记下调用（B-9 断言），搜索/提炼全是虚构文本（不联网、不调真模型）
    HB_CAP_CALLS.clear()

    def _hb_cap_search(q):
        HB_CAP_CALLS.append((time.time(), "search", str(q)[:60]))
        return HB_STUB_SEARCH

    def _hb_cap_model(messages, route="plugin", budget_sec=None):
        HB_CAP_CALLS.append((time.time(), "model", str(route)))
        return _hb_stub_model(messages)

    h.caps["search"] = _hb_cap_search
    h.caps["model"] = _hb_cap_model
    # hot_brief 设置：关键词让搜索链路被走到；auto_hh/mm=0 让到点检查
    # deterministically 触发（不依赖挂钟是否过了 03:00）
    h.data_store("hot_brief", "query", "虚构关键词")
    h.data_store("hot_brief", "auto_hh", 0)
    h.data_store("hot_brief", "auto_mm", 0)
    _hb_cleanup_files()
    sb = None
    humanizer_sb_text = None
    checkin_day = ""
    try:
        h.load_all()
        h.sandbox_wait(20)
        sb = h.sandbox
        if sb is not None:
            SBX.append(sb)
        chk("B-0 沙箱已创建", sb is not None,
            None if sb is None else sb.state())
        if sb is None:
            return
        chk("B-0b 宿主 ready", wait_until(
            lambda: sb.state()["state"] == "ready", 25), sb.state())
        h.sandbox_wait(20)
        st = sb.state()
        chk("B-1 六个市场插件全部 is_sandbox 且 sandbox_state 里都 loaded",
            all(h.is_sandbox(n) for n in SIX)
            and sorted(p["name"] for p in h.sandbox_state()["plugins"])
            == sorted(SIX)
            and all(p["loaded"] for p in h.sandbox_state()["plugins"]),
            (st, {n: h.is_sandbox(n) for n in SIX},
             h.sandbox_state().get("plugins")))

        # humanizer_zh：沙箱注入（文本留给 R 组与同进程比对）
        texts = sb.inject("group", "555001", sender_id="777001",
                          sender_name="测试甲").get("texts") or {}
        humanizer_sb_text = (texts.get("humanizer_zh") or "").strip()
        chk("B-2 沙箱注入里有 humanizer_zh 的块",
            humanizer_sb_text != "", len(humanizer_sb_text))

        # group_checkin：签到一次记录、再发不重复、两条 route 可调
        msg = {"chat_type": "group", "chat_id": "555001", "sender_id": "777001",
               "sender_name": "测试甲", "text": "签到", "ts": 0, "seq": 1,
               "triggered": True}
        h.on_message_all(dict(msg))
        lst = h.data_load("group_checkin", "today_list") or []
        chk("B-3 群消息「签到」→ agent 侧 data_load 读得到记录",
            any(x.get("id") == "777001" for x in lst), lst)
        h.on_message_all(dict(msg))   # 同一个人再发
        lst2 = h.data_load("group_checkin", "today_list") or []
        chk("B-4 同一个人再发 → 不重复（today_list 仍是 1 条）",
            len(lst2) == 1 and lst2[0].get("id") == "777001", lst2)
        # 记下这次签到算在哪一天：R 组（同进程）靠它判断中间有没有跨零点
        checkin_day = str(h.data_load("group_checkin", "day") or "")
        rb = h.call_route("group_checkin", "board", {})
        rt = h.call_route("group_checkin", "today", {})
        ok_b = (isinstance(rb, dict) and rb.get("ok") is True
                and isinstance(rt, dict) and rt.get("ok") is True)
        days_ok = False
        if isinstance(rb, dict) and rb.get("board"):
            days_ok = rb["board"][0].get("days") == 1 \
                and rb["board"][0].get("name") == "测试甲"
        chk("B-5 board / today 两条 route 可调、返回 dict 且内容正确",
            ok_b and days_ok, (rb, rt))

        # run_ticks：lark 空操作 2 秒内、daily_word 起后台线程 1 秒内——
        # 同一次计时；无 tick_fail；宿主 state 一直 ready
        crashes0 = sb.state().get("crashes")
        pid0 = sb.state().get("pid")
        t0 = time.time()
        # P-2a 安全闸：run_ticks 包网络桩。改动后五个插件都在宿主子进程里
        # 跑 tick（子进程由 sitecustomize 断网）；但总开关关/基线态下
        # hot_brief 同进程加载，其 tick 会同步联网——桩让这类调用当场失败，
        # 一次 socket 都不建。沙箱模式不受影响（沙箱插件的钩子在子进程里）。
        with patch_https(_NoNetConn):
            h.run_ticks(fake)
        dt = time.time() - t0
        st4 = sb.state()
        no_tf = not any(("tick_fail" in l) or ("PLUGIN_TICK_FAIL" in l)
                        for l in LOG)
        chk("B-6 run_ticks 1 秒内返回（lark 2 秒内、daily_word 1 秒内——同一次"
            "计时）、日志无 tick_fail",
            dt < 1.0 and no_tf, "%.2fs tick_fail=%s" % (dt, not no_tf))
        chk("B-7 run_ticks 后宿主 state 一直 ready、crashes 不增、pid 不变",
            st4.get("state") == "ready" and st4.get("crashes") == crashes0
            and st4.get("pid") == pid0, st4)

        # ---- P-2a：hot_brief 真宿主链路（tick 起任务 / refresh_now /
        #      refresh_status；网络与模型全走 caps 桩，宿主子进程零出网）----
        hb_skip = ("B-8 到点 tick 起了后台任务且跑完",
                   "B-9 联网与模型走 api 桩（caps 被调）",
                   "B-10 速览写进临时数据目录（含模型桩标记）",
                   "B-11 refresh_now 立即返回（started 或忙时「正在刷新」）",
                   "B-12 refresh_now 那轮跑完：last 更新且 ok=True",
                   "B-13 refresh_status 形状（ok/running/last=ts/ok/error）",
                   "B-14 宿主子进程零出网（直连尝试全被启动钩子拦下）")
        if h.is_sandbox("hot_brief"):
            # 到点 tick（B-6 的 run_ticks 里）应已起后台任务：等它跑完并在
            # refresh_status 里显形。轮询间隔 0.25 秒、窗口 60 秒（窗口内
            # 拿不到就是真红）
            got0 = {}
            _hb_deadline = time.time() + 60
            while time.time() < _hb_deadline:
                got0 = h.call_route("hot_brief", "refresh_status", {}) or {}
                if got0.get("last"):
                    break
                time.sleep(0.25)
            last0 = dict(got0.get("last") or {})
            chk("B-8 到点 tick 起了后台任务且跑完：refresh_status.last 出现、"
                "ok=True", bool(last0) and last0.get("ok") is True,
                last0 or ("60 秒内 last 未显形；status=%s crashes=%s caps=%s"
                          % (json.dumps(got0), sb.state().get("crashes"),
                             [(round(t - (_hb_deadline - 60), 2), k)
                              for (t, k, _q) in HB_CAP_CALLS])))
            kinds = sorted({c[1] for c in HB_CAP_CALLS})
            chk("B-9 联网与模型走 api 桩（caps 被调：search+model）",
                "search" in kinds and "model" in kinds,
                [(round(c[0] - (HB_CAP_CALLS[0][0] if HB_CAP_CALLS
                                else time.time()), 2), c[1])
                 for c in HB_CAP_CALLS])
            d0 = _hb_read_brief()
            chk("B-10 速览写进临时数据目录（date=今天、含模型桩标记）",
                d0.get("date") == time.strftime("%Y-%m-%d")
                and "模型桩提炼" in str(d0.get("text") or ""),
                {"date": d0.get("date"),
                 "head": str(d0.get("text") or "")[:60]})
            ts_prev = float(last0.get("ts") or 0.0)
            rn = h.call_route("hot_brief", "refresh_now", {})
            ok_rn = (isinstance(rn, dict) and (
                (rn.get("ok") is True and rn.get("started") is True)
                or (rn.get("ok") is False and rn.get("running") is True
                    and "正在刷新" in str(rn.get("error") or ""))))
            chk("B-11 refresh_now 立即返回（started=True 或忙时回「正在刷新」）",
                ok_rn, rn)
            last1 = {}

            def _hb_newer():
                s1 = h.call_route("hot_brief", "refresh_status", {}) or {}
                l1 = s1.get("last") or {}
                if (not s1.get("running")) and float(l1.get("ts") or 0) > ts_prev:
                    last1.clear()
                    last1.update(l1)
                    return True
                return False

            chk("B-12 refresh_now 那轮跑完：last 更新（ts 前进）且 ok=True",
                wait_until(_hb_newer, 40, 0.25) and last1.get("ok") is True,
                last1)
            st_shape = h.call_route("hot_brief", "refresh_status", {}) or {}
            lb = st_shape.get("last") or {}
            chk("B-13 refresh_status 形状：ok=True、running 是 bool、"
                "last 字段恰为 ts/ok/error",
                st_shape.get("ok") is True
                and isinstance(st_shape.get("running"), bool)
                and set(lb) == {"ts", "ok", "error"}, st_shape)
            blocked = []
            try:
                with open(blocked_log, "r", encoding="utf-8") as f:
                    blocked = sorted({ln.strip() for ln in f if ln.strip()})
            except OSError:
                pass
            allow = {"weibo.com", "top.baidu.com", "v1.hitokoto.cn"}
            chk("B-14 宿主子进程零出网（直连尝试全被启动钩子拦下，主机名都在"
                "预期清单内）",
                all(b in allow for b in blocked), blocked)
            print("INFO B-14 被拦主机 = %s" % blocked)
        else:
            for t in hb_skip:
                chk(t, False, "基线形态：hot_brief 未进沙箱，真宿主链路跳过"
                              "（基线会同步联网，不能真跑）")

        # ---- P-2b：style_learn 真宿主链路（persona_names 经沙箱反向 RPC）。
        #      完整专项（名单内容/线程内 call_model/权限拒绝）在
        #      _smoke_plugin_persona_api.py，这里只钉「第六个插件的反向通道
        #      能通」；本冒烟的数据目录没有人设库 → 空名单＋空 active。----
        if h.is_sandbox("style_learn"):
            pn = h.call_route("style_learn", "persona_names", {})
            chk("B-15 style_learn persona_names 经沙箱反向 RPC 能通（本冒烟"
                "没人设库 → ok=True、空名单、active 空串）",
                isinstance(pn, dict) and pn.get("ok") is True
                and pn.get("personas") == [] and pn.get("active") == "", pn)
        else:
            chk("B-15 style_learn persona_names 经沙箱反向 RPC 能通", False,
                "基线形态：style_learn 未进沙箱")
    finally:
        P.qq_plugin_sandbox.PluginSandbox = real_cls
        if old_pp is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = old_pp
        if sb is not None:
            try:
                sb.stop()
            except Exception:
                pass
    group_b.humanizer_sb_text = humanizer_sb_text
    group_b.checkin_day = checkin_day


group_b.humanizer_sb_text = None
group_b.checkin_day = ""


# ============================================================ R 组·总开关关
def group_r():
    set_app_config(plugin_sandbox_enabled=False)
    state_file({n: True for n in SIX}, settings={})
    fake = FakeDaemonM()
    with patch_https(_NoNetConn):     # 同进程拨：一次网络也不许碰
        h = P.PluginHost(log_fn=LOG.append)
        h.daemon = fake
        # P-2a：hot_brief 同进程也一样走 api（caps 桩），记调用供 R-7 断言
        R_CAP_CALLS = []

        def _r_cap_search(q):
            R_CAP_CALLS.append(("search", str(q)[:60]))
            return HB_STUB_SEARCH

        def _r_cap_model(messages, route="plugin", budget_sec=None):
            R_CAP_CALLS.append(("model", str(route)))
            return _hb_stub_model(messages)

        h.caps["search"] = _r_cap_search
        h.caps["model"] = _r_cap_model
        h.data_store("hot_brief", "query", "虚构关键词")
        h.load_all()     # 总开关关：全部同进程、同步完成
        chk("R-1 总开关关：六个插件都同进程加载（hooks/routes 里有、"
            "is_sandbox=False、无沙箱）",
            h.sandbox is None and not any(h.is_sandbox(n) for n in SIX)
            and (h.has_hook("humanizer_zh", "inject")
                 and h.has_hook("group_checkin", "on_message")
                 and h.has_route("group_checkin", "board")
                 and h.has_hook("lark_bridge", "tick")
                 and h.has_hook("lark_bridge", "on_message")
                 and h.has_hook("qq_daily_word", "tick")
                 and h.has_hook("qq_daily_word", "inject")
                 and h.has_hook("hot_brief", "tick")
                 and h.has_hook("hot_brief", "inject")
                 and h.has_route("hot_brief", "refresh_now")
                 and h.has_route("hot_brief", "refresh_status")
                 and h.has_hook("style_learn", "observe")
                 and h.has_hook("style_learn", "tick")
                 and h.has_hook("style_learn", "inject")
                 and h.has_route("style_learn", "persona_names")),
            (h.sandbox is None, {n: h.is_sandbox(n) for n in SIX},
             sorted(h.hooks.keys())))
        fn = (h.hooks.get("humanizer_zh") or {}).get("inject")
        same_txt = ""
        if fn is not None:
            try:
                same_txt = str(fn("group", "555001", sender_id="777001",
                                  sender_name="测试甲") or "").strip()
            except TypeError:
                same_txt = str(fn("group", "555001") or "").strip()
        base_txt = group_b.humanizer_sb_text
        chk("R-2 humanizer_zh 的块与 B 组（沙箱）逐字节相同",
            bool(base_txt) and same_txt == base_txt,
            (len(base_txt or ""), len(same_txt)))
        msg2 = {"chat_type": "group", "chat_id": "555001",
                "sender_id": "777002", "sender_name": "测试乙", "text": "打卡",
                "ts": 1, "seq": 2, "triggered": True}
        # 签到记录按「天」存：B 组（宿主里）到这里（同进程）之间跨了零点的话，插件会
        # 按新的一天清空记录——那种情况下正确的结果是只剩今天这一条（审查应-1）
        crossed = bool(group_b.checkin_day) and \
            group_b.checkin_day != time.strftime("%Y-%m-%d")
        h.on_message_all(dict(msg2))
        lst = h.data_load("group_checkin", "today_list") or []
        want_ids = ["777002"] if crossed else ["777001", "777002"]
        chk("R-3 同进程下第二个人打卡 → 记录追加（与 B 组共用同一份数据文件%s）"
            % ("；已跨零点，按新的一天算" if crossed else ""),
            [x.get("id") for x in lst] == want_ids, lst)
        rb = h.call_route("group_checkin", "board", {})
        # 看板是跨天不清空的累计表：不管有没有跨零点，都是两个人各 1 天
        chk("R-4 board route 同进程可调、两人各 1 天",
            isinstance(rb, dict) and rb.get("ok") is True
            and len(rb.get("board") or []) == 2
            and all(row.get("days") == 1 for row in rb.get("board") or []),
            rb)
        write_word_file("虚构句子：傍晚的风把晾着的衬衫吹成一面旗")
        dinj = (h.hooks.get("qq_daily_word") or {}).get("inject")
        got = dinj("group", "555001") if dinj else None
        chk("R-5 qq_daily_word 同进程注入当天文件内容（与 D 组④同一期望串）",
            isinstance(got, str) and "傍晚的风把晾着的衬衫吹成一面旗" in got,
            (got or "")[:80])
        # ---- P-2a：hot_brief 总开关关＝回主进程照常工作 ----
        if (h.has_route("hot_brief", "refresh_now")
                and h.has_route("hot_brief", "refresh_status")):
            _hb_cleanup_files()
            r6 = h.call_route("hot_brief", "refresh_now", {})
            chk("R-6 总开关关：refresh_now 同进程起后台任务（started=True）",
                isinstance(r6, dict) and r6.get("ok") is True
                and r6.get("started") is True, r6)
            r6_last = {}

            def _r6_done():
                s6 = h.call_route("hot_brief", "refresh_status", {}) or {}
                l6 = s6.get("last") or {}
                if (not s6.get("running")) and l6:
                    r6_last.clear()
                    r6_last.update(l6)
                    return True
                return False

            ok6 = wait_until(_r6_done, 20, 0.25)
            d6 = _hb_read_brief()
            chk("R-7 总开关关：刷新整链在主进程跑完（last.ok=True、caps 桩被调、"
                "速览文件含模型桩标记）",
                ok6 and r6_last.get("ok") is True
                and any(c[0] == "model" for c in R_CAP_CALLS)
                and "模型桩提炼" in str(d6.get("text") or ""),
                {"last": r6_last,
                 "caps": sorted({c[0] for c in R_CAP_CALLS}),
                 "head": str(d6.get("text") or "")[:60]})
        else:
            chk("R-6 总开关关：refresh_now 同进程起后台任务（started=True）",
                False, "基线形态：无 refresh_status 路由（期望红）")
            chk("R-7 总开关关：刷新整链在主进程跑完", False,
                "基线形态：无 refresh_status 路由（期望红）")


# ============================================================ 主流程与收尾
def main():
    print("# p16d5 临时目录: %s" % _TMP)
    groups = (("S", group_s), ("D", group_d), ("HB", group_hb),
              ("B", group_b), ("R", group_r))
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
        # P-2a：基线态下 hot_brief 同进程加载会 import qq_bot_agent，它的
        # usage_log 句柄不关 Windows 删不掉临时目录（照 _smoke_market_perms
        # 的收尾做法）；改动后本冒烟不 import 它，此段为空操作
        _lga = getattr(sys.modules.get("qq_bot_agent"), "_usage_log", None)
        if _lga is not None:
            for _h2 in list(_lga.handlers):
                try:
                    _h2.close()
                except Exception:
                    pass
                _lga.removeHandler(_h2)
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
