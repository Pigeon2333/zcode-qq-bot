# -*- coding: utf-8 -*-
r"""市场四插件迁沙箱冒烟（WP-16 D5：humanizer_zh / group_checkin / lark_bridge /
qq_daily_word）。

分组：
  S 组  静态：四个 manifest 都有 "sandbox": true、JSON 合法、permissions 与
        改前相同；其余七个市场插件的 manifest 都没有 sandbox 字段；
        qq_daily_word 的 tick 注册不再把 _fetch 直接交出去（AST＋源码断言）；
        改动文件行尾与改前一致（字节级分类：manifest 分类不变且恰好多一行、
        plugin.py 纯 LF）；四个插件（含 lark_bridge 的 engine.py）不起子进程
        （普查，迁移前结论：没有）；语法全部合法（ast.parse）。
  D 组  qq_daily_word（进程内，不起宿主；假 api；全程把
        http.client.HTTPSConnection 换成假类，绝不联网）：
        ① _fetch_tick 0.5 秒内返回（假连接睡 2 秒）；
        ② 4 秒内临时数据目录出现 daily_word.json，date 是今天、text 取自假数据；
        ③ 上一轮没跑完时再调 _fetch_tick → 不重复起线程（假类只被构造一次）；
        ④ _line 当天读得到文件内容，输出与 改动前基线（提交 d397d8a）导出版对同一份文件逐字节相同；
        ⑤ 假连接抛异常 → 不写文件、log 有 FETCH_FAIL、线程标志复位（还能再试）；
        ⑥ 文件日期不是今天 → _line 返回空串（与改前一致）。
  B 组  真沙箱端到端（真 PluginSandbox＋真 qq_plugin_host.py，脚本模式）：
        四个插件目录复制到临时内置目录、总开关开 → load_all / sandbox_wait
        后四个都 loaded、is_sandbox True；humanizer_zh 的注入与同进程逐字节
        相同（文本留给 R 组比对）；group_checkin 发群消息「签到」→ agent 侧
        data_load 读得到记录、同一个人再发不重复、board / today 两条 route
        可调且返回 dict；lark_bridge 加载成功、无配置时 tick 与 on_message
        都是空操作；run_ticks 快速返回（lark 2 秒内、daily_word 1 秒内——
        同一次计时）、日志无 tick_fail、宿主 state 一直 ready（daily_word 会
        自己在宿主进程里后台试联网一次，断言不依赖联网结果）。
  R 组  总开关关：四个都同进程加载（is_sandbox False、hooks / routes 里有）；
        humanizer_zh 的块与 B 组（沙箱）逐字节相同；group_checkin 再签一人
        可记录（同进程 store/load 与 B 组共用同一份数据文件）；
        qq_daily_word 注入当天文件内容（与 D 组④同一期望串）。
  Z 组  收尾：无残留宿主子进程（Popen.poll() 核对）、临时目录已删。

隔离（照 _smoke_plugin_sandbox_builtin.py / _smoke_market_perms.py）：
import 被测模块之前把 QQBOT_DATA_DIR 指到一次性临时目录（%TEMP%\qqbot_audit
下、p16d5_ 前缀）；插件模块用 importlib.util.spec_from_file_location 按路径
加载；sys.dont_write_bytecode = True；进程内用例全程替换 HTTPSConnection
（绝不联网；真沙箱用例里宿主子进程内 daily_word 的那一次联网是派单允许的，
断言不依赖它）；真沙箱的宿主在 finally 里 sb.stop() 并按 Popen.poll() 等退出
（kill 用被测模块的 qq_plugin_sandbox.kill_tree，不走 taskkill——它在本机
会整段失灵）；跑完删临时目录、仓库里不留 __pycache__。改动前基线用
git archive <改动前基线提交> market 导出到临时目录对比（基线钉在提交 d397d8a，不跟 HEAD 走；仓库 core.autocrlf=true 会把
导出物涂成 CRLF——行尾断言不用导出物，按改前实测的字节分类断言）。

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
OTHER7 = ("hot_brief", "style_learn", "bili_scroll", "qq_chat_import",
          "wx_chat_import", "sing_svc", "bili_sub")
PERMS_BEFORE = {   # 改前实测（与 _smoke_market_perms 的 EXPECT 表一致）
    "humanizer_zh": ["context.inject"],
    "group_checkin": ["hooks.message", "http.route"],
    "lark_bridge": ["hooks.tick", "hooks.message", "message.send",
                    "network", "files.write"],
    "qq_daily_word": ["hooks.tick", "context.inject", "network", "files.write"],
}
# 行尾改前实测：humanizer/group_checkin 纯 LF（10/14 行）、lark/daily 纯 CRLF
# （14/9 行）；加 "sandbox": true 后各 +1 行。plugin.py 改前后都是纯 LF。
EXPECT_LE_MF = {
    "humanizer_zh": ("LF", 11),
    "group_checkin": ("LF", 15),
    "lark_bridge": ("CRLF", 15),
    "qq_daily_word": ("CRLF", 10),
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
    for n in FOUR:
        try:
            mf = json.loads((MARKET / n / "manifest.json").read_text(
                encoding="utf-8"))
        except Exception as e:
            mf = {}
            chk("S-0 %s manifest JSON 合法" % n, False, repr(e))
        chk("S-1 %s manifest JSON 合法且 sandbox=true" % n,
            mf.get("sandbox") is True, mf.get("sandbox"))
        chk("S-2 %s permissions 与改前相同" % n,
            mf.get("permissions") == PERMS_BEFORE[n], mf.get("permissions"))
    other_bad = []
    for n in OTHER7:
        try:
            mf = json.loads((MARKET / n / "manifest.json").read_text(
                encoding="utf-8"))
            if "sandbox" in mf:
                other_bad.append("%s 有 sandbox=%r" % (n, mf.get("sandbox")))
        except Exception as e:
            other_bad.append("%s(读取异常 %r)" % (n, e))
    chk("S-3 其余七个市场插件的 manifest 都没有 sandbox 字段",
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
    for n in FOUR:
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
    chk("S-6 五个改动文件行尾与改前一致（字节级：manifest 分类不变且恰好多"
        "一行；plugin.py 纯 LF）", ok_le, det_le)

    # 起子进程普查：四个插件（含 lark engine.py）没有 subprocess / Popen /
    # os.system / os.popen / close_fds（迁移前普查结论：没有）
    bad = []
    plugin_files = [(n, MARKET / n / "plugin.py") for n in FOUR] + \
                   [("lark_bridge/engine", MARKET / "lark_bridge" / "engine.py")]
    for tag, p in plugin_files:
        s = p.read_text(encoding="utf-8")
        for pat in ("subprocess", "os.system", "os.popen", "Popen",
                    "close_fds"):
            if pat in s:
                bad.append("%s 含 %s" % (tag, pat))
    chk("S-7 四个插件（含 engine.py）都没有起子进程的地方——不存在子进程继承"
        "宿主 stdin / close_fds=False 的调用点", not bad, bad)

    ok_syn, det_syn = True, []
    for n, p in plugin_files:
        try:
            ast.parse(p.read_text(encoding="utf-8"))
        except Exception as e:
            ok_syn = False
            det_syn.append("%s: %r" % (n, e))
    chk("S-8 插件源码语法合法（ast.parse，含 lark engine.py）", ok_syn, det_syn)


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
    # 收尾：别把 D 组的文件留给 B 组断言用（B 组宿主会自己联网写）
    if os.path.isfile(path):
        os.remove(path)


# ============================================================ B 组·真沙箱端到端
L_TIMING_M = {"START_TIMEOUT": 8, "PING_TIMEOUT": 3, "LOAD_TIMEOUT": 8,
              "TICK_TIMEOUT": 3, "ROUTE_TIMEOUT": 5, "MSG_TIMEOUT": 1.2,
              "BACKOFF": (0.4,) * 7, "HEALTHY_RESET": 3600,
              "GIVEUP_CRASHES": 3, "GIVEUP_WINDOW": 30, "STUCK_MSG_TIMEOUTS": 2}

SBX = []          # 本冒烟创建的全部真沙箱（finally 统一停）
LOG = []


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
    for n in FOUR:
        shutil.copytree(str(MARKET / n), os.path.join(builtin, n),
                        ignore=shutil.ignore_patterns("__pycache__"))
    P.BUILTIN_DIR = builtin
    state_file({n: True for n in FOUR})
    # lark_bridge 无配置文件：DATA/lark_config.json 不写 → tick 与 on_message
    # 都是空操作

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
        chk("B-1 四个市场插件全部 is_sandbox 且 sandbox_state 里都 loaded",
            all(h.is_sandbox(n) for n in FOUR)
            and sorted(p["name"] for p in h.sandbox_state()["plugins"])
            == sorted(FOUR)
            and all(p["loaded"] for p in h.sandbox_state()["plugins"]),
            (st, {n: h.is_sandbox(n) for n in FOUR},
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
    finally:
        P.qq_plugin_sandbox.PluginSandbox = real_cls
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
    state_file({n: True for n in FOUR}, settings={})
    fake = FakeDaemonM()
    with patch_https(_NoNetConn):     # 同进程拨：一次网络也不许碰
        h = P.PluginHost(log_fn=LOG.append)
        h.daemon = fake
        h.load_all()     # 总开关关：全部同进程、同步完成
        chk("R-1 总开关关：四个插件都同进程加载（hooks/routes 里有、"
            "is_sandbox=False、无沙箱）",
            h.sandbox is None and not any(h.is_sandbox(n) for n in FOUR)
            and (h.has_hook("humanizer_zh", "inject")
                 and h.has_hook("group_checkin", "on_message")
                 and h.has_route("group_checkin", "board")
                 and h.has_hook("lark_bridge", "tick")
                 and h.has_hook("lark_bridge", "on_message")
                 and h.has_hook("qq_daily_word", "tick")
                 and h.has_hook("qq_daily_word", "inject")),
            (h.sandbox is None, {n: h.is_sandbox(n) for n in FOUR},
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


# ============================================================ 主流程与收尾
def main():
    print("# p16d5 临时目录: %s" % _TMP)
    groups = (("S", group_s), ("D", group_d), ("B", group_b), ("R", group_r))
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
