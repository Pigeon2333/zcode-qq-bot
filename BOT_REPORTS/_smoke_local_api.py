# -*- coding: utf-8 -*-
"""WP-27c 冒烟：本地模型网关开关（默认关）。

盖住的东西：
  - qq_common.api_host_check / safe_api_host 的关键字参数 allow_local（只能按
    关键字传）、设置键 allow_local_api（DEFAULT_CONFIG 默认 False、
    local_api_allowed 只认布尔 True、白名单 LOCAL_API_NETWORKS）；
  - 模型调用（glm_chat）、语音合成、管理台两个密钥接口跟着开关走；
  - 取图那条路（qq_daemon._self_download_image）不跟开关走；
  - 模型设置页的开关与 POST /api/app-config 的保存分支。

用法：
  python BOT_REPORTS/_smoke_local_api.py
      对被测 scripts 目录（--scripts，缺省仓库当前版）跑 L0..L12 全部断言。
  python BOT_REPORTS/_smoke_local_api.py --base <基线 scripts 目录>
      另做三件要旧代码才能做的事：L1a / L1s（开关关着时新函数的四元组与布尔
      和旧函数逐项相同）、L1x（异常原样穿出）、L9c（页面脚本与旧页面去掉新增
      的那一段后逐字节相同；五个分页在 node 里渲染出的 HTML 逐字节对照），再在
      子进程里对基线副本跑一遍打印红绿（RED→GREEN：新能力断言对旧代码是红的、
      不变量两边都绿）。
  python BOT_REPORTS/_smoke_local_api.py --mutate M1..M9
      在被测目录的临时副本上用「全文唯一精确文本片段替换」改坏一处实现再跑，
      预期名单里的断言必须全红（变异被抓住）才算 PASS。

全部离线：解析一律打桩（socket.gethostbyname 换成查表 + 本地换算，不发任何
请求）；唯一的 HTTP 服务端是本进程里起在 127.0.0.1 现取空闲端口上的假服务
（L5 的假模型服务、L11 数请求数的假图片源），端口逐个断言不等于生产端口；
出站绊线照 _smoke_anthropic_adapter.py 的 install_tripwire()（任何 http.client
连接只要目标不是回环地址就在建连之前抛错），语音合成那一条的建连整体打桩。
数据目录 QQBOT_DATA_DIR 指一次性 qqbot_localapi_iso_*（跑完删）。不碰任何
启停函数、不起管理台 / 管道 / 大脑 / 协议端进程（管理台用例进程内直调
UiHandler，不绑端口）。密钥全是 sk-fake-… 假值，供应商环境变量先清空、
finally 还原。
"""
import argparse
import difflib
import http.client
import io
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_TMP = tempfile.mkdtemp(prefix="qqbot_localapi_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测 scripts 目录（仓库当前版或任意导出/变异副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（git archive 导出副本）；给了才跑旧代码对照")
ap.add_argument("--mutate", default="", help="M1..M9：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

SCRIPTS = os.path.abspath(args.scripts)
sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_bot_agent as A  # noqa: E402
import qq_admin_ui as U  # noqa: E402
import qq_daemon as D  # noqa: E402
import qq_tts as T  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

# 测试期间大脑的日志一律吞掉，不污染 PASS/FAIL 行
A.out = lambda *a, **k: None

# ------------------------------------------------- 硬性前置的自证（不碰启停）
# 本冒烟不起任何组件进程、不调 power_on/off/ensure_*/stop_*/_wd_*；唯一的端口
# 是下面假 HTTP 服务端现取的空闲端口。这里仍按规矩断言数据目录不在生产目录下。
_DATA_ABS = os.path.abspath(C.DATA_DIR)
assert os.path.abspath(_TMP) == _DATA_ABS, "隔离失败：数据目录不在临时目录里 %s" % _DATA_ABS
assert "qq-bot-local" not in _DATA_ABS and ".zcode-qq-bot" not in _DATA_ABS, \
    "隔离失败：数据目录落在了生产目录 %s" % _DATA_ABS
_PROD_PORTS = (3001, 3002, 39763, 39764, 39765)

# ---------------------------------------------------------------- 环境变量卫生
# 本机可能本来就设着供应商密钥环境变量：进程内先全部清掉、finally 还原
_ENV_NAMES = ("ZHIPU_API_KEY", "DEEPSEEK_API_KEY", "KIMI_API_KEY",
              "MOONSHOT_API_KEY", "OPENAI_API_KEY", "XAI_API_KEY",
              "GROK_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
              "OPENCODE_API_KEY", "COMMANDCODE_API_KEY", "ANTHROPIC_API_KEY")
_ENV_SAVED = {}


def env_clear_all():
    for n in _ENV_NAMES:
        _ENV_SAVED[n] = os.environ.get(n)
        os.environ.pop(n, None)


def env_restore():
    for n, v in _ENV_SAVED.items():
        if v is None:
            os.environ.pop(n, None)
        else:
            os.environ[n] = v


# ---------------------------------------------------------------- 解析打桩
# 查表 + 数字形式的 IPv4 本地换算（inet_aton，不发请求）；其余一律解析失败。
# 与主会话的只读探针（事实表的出处）同一套桩。
_REAL_GETHOSTBYNAME = socket.gethostbyname
_DNS_RES = {"pub.example.com": "93.184.216.34",
            "lan.example.com": "192.168.1.20",
            "localhost": "127.0.0.1"}
_DNS = {"n": 0, "names": []}


def _stub_gethostbyname(h):
    _DNS["n"] += 1
    _DNS["names"].append(h)
    if h in _DNS_RES:
        return _DNS_RES[h]
    try:
        return socket.inet_ntoa(socket.inet_aton(h))
    except OSError:
        raise socket.gaierror(11001, "stub: 不解析")


def dns_install():
    socket.gethostbyname = _stub_gethostbyname
    _DNS["n"] = 0
    _DNS["names"] = []


def dns_reset():
    _DNS["n"] = 0
    del _DNS["names"][:]


# 「现行函数对各输入的真实返回值」——派单「先读」里那张表（主会话 2026-12-16
# 21:05 用只读探针对 caf6dc7 实测）。预期值一律照这张表写，不照想象：
#   169.254.x.x / 0.0.0.0 都是 private（判定顺序 loopback→private→reserved→
#   link_local→multicast→unspecified，先被 private 截住）；100.64.0.1 现行闸
#   本来就放行；IPv6 字面量与 *.localhost 落 dns_failed；localhost / *.local
#   在做任何解析之前就回 bad_host。
_DNS_FAILED = object()      # 占位：(False, "dns_failed", None, 非空错误原文)

TABLE = [
    ("", (False, "bad_host", None, "")),
    ("localhost", (False, "bad_host", None, "")),
    ("localhost.", (False, "bad_host", None, "")),
    ("LOCALHOST", (False, "bad_host", None, "")),
    ("a.local", (False, "bad_host", None, "")),
    ("a.local.", (False, "bad_host", None, "")),
    ("127.0.0.1", (False, "loopback", "127.0.0.1", "")),
    ("127.1", (False, "loopback", "127.0.0.1", "")),
    ("0177.0.0.1", (False, "loopback", "127.0.0.1", "")),
    ("0x7f.0.0.1", (False, "loopback", "127.0.0.1", "")),
    ("2130706433", (False, "loopback", "127.0.0.1", "")),
    ("10.1.2.3", (False, "private", "10.1.2.3", "")),
    ("172.16.5.5", (False, "private", "172.16.5.5", "")),
    ("172.31.255.254", (False, "private", "172.31.255.254", "")),
    ("192.168.1.1", (False, "private", "192.168.1.1", "")),
    ("198.18.0.5", (False, "private", "198.18.0.5", "")),
    ("198.51.100.1", (False, "private", "198.51.100.1", "")),
    ("169.254.1.1", (False, "private", "169.254.1.1", "")),
    ("169.254.169.254", (False, "private", "169.254.169.254", "")),
    ("0.0.0.0", (False, "private", "0.0.0.0", "")),
    ("224.0.0.1", (False, "multicast", "224.0.0.1", "")),
    ("172.32.0.1", (True, "", "172.32.0.1", "")),
    ("172.15.0.1", (True, "", "172.15.0.1", "")),
    ("192.169.0.1", (True, "", "192.169.0.1", "")),
    ("8.8.8.8", (True, "", "8.8.8.8", "")),
    ("100.64.0.1", (True, "", "100.64.0.1", "")),
    ("::1", _DNS_FAILED),
    ("fd00::1", _DNS_FAILED),
    ("fe80::1", _DNS_FAILED),
    ("[::1]", _DNS_FAILED),
    ("::ffff:127.0.0.1", _DNS_FAILED),
    ("::2", _DNS_FAILED),
    ("fe00::1", _DNS_FAILED),
    ("::ffff:192.168.1.5", _DNS_FAILED),
    ("foo.localhost", _DNS_FAILED),
    ("pub.example.com", (True, "", "93.184.216.34", "")),
    ("lan.example.com", (False, "private", "192.168.1.20", "")),
    ("nx.example.com", _DNS_FAILED),
]
_BY_HOST = dict(TABLE)


def _exp_txt(exp):
    if exp is _DNS_FAILED:
        return "(False, dns_failed, None, 非空错误原文)"
    return repr(exp)


def _match(got, exp):
    """四元组逐项相同（连类型一起比：True 不等于 1）。"""
    if not isinstance(got, tuple) or len(got) != 4:
        return False
    if exp is _DNS_FAILED:
        return (got[0] is False and got[1] == "dns_failed" and got[2] is None
                and isinstance(got[3], str) and got[3] != "")
    return all(type(x) is type(y) for x, y in zip(got, exp)) and got == exp


def _call(fn, h, **kw):
    """统一记一次调用的结果：("ok", 四元组) 或 ("exc", 异常类型名, 文本)。"""
    try:
        return ("ok", fn(h, **kw))
    except Exception as e:  # noqa: BLE001  —— 两边抛的是不是同一种异常本身就是要比的
        return ("exc", type(e).__name__, str(e))


# ---------------------------------------------------------------- 文件帮手
def _invalidate(path):
    A._JSON_CACHE["sig"].pop(path, None)
    A._JSON_CACHE["val"].pop(path, None)


def put_json(path, obj):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    _invalidate(path)


def del_path(path):
    try:
        os.remove(path)
    except OSError:
        pass
    _invalidate(path)


def _cfg_path():
    return os.path.join(C.DATA_DIR, "app_config.json")


_DEL = object()       # 哨兵：删掉配置文件（默认态，配置里没有这个键）


def write_switch(value):
    """直接往隔离目录的 app_config.json 写开关（等同手改文件，不走 POST）。
    _DEL＝删掉配置文件；别的值原样写成 JSON（None 写成 null、1 写成数字……
    用来验「值不是布尔一律按关」）。"""
    if value is _DEL:
        try:
            os.remove(_cfg_path())
        except OSError:
            pass
        return
    with open(_cfg_path(), "w", encoding="utf-8", newline="\n") as f:
        json.dump({"allow_local_api": value}, f)


def disk_switch():
    try:
        with open(_cfg_path(), "r", encoding="utf-8") as f:
            return json.loads(f.read()).get("allow_local_api", "<缺键>")
    except (OSError, ValueError):
        return "<无文件>"


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def has(fn_name):
    return callable(getattr(C, fn_name, None))


FAKE_CUS_KEY = "sk-fake-custom-key-000000000000"
FAKE_ZPU_KEY = "sk-fake-zhipu-key-000000000000"
FAKE_TTS_KEY = "sk-fake-tts-key-00000000000000"
CUS_KID = "k_cu"
LAN_BASE = "http://192.168.1.5:11434/v1"


# ---------------------------------------------------------------- 假服务端
class _FakeHandler(BaseHTTPRequestHandler):
    def _serve(self):
        ln = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(ln) if ln else b""  # 先读完请求体再回包
        self.server.records.append(
            {"method": self.command, "path": self.path, "body": body,
             "headers": {k.lower(): v for k, v in self.headers.items()}})
        status, ctype, payload = self.server.responses.get(self.path, self.server.default)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_POST = _serve
    do_GET = _serve

    def log_message(self, *a):  # 静默访问日志
        pass


class FakeServer(ThreadingHTTPServer):
    daemon_threads = True


def start_fake(responses, default):
    srv = FakeServer(("127.0.0.1", 0), _FakeHandler)
    port = srv.server_address[1]
    assert port not in _PROD_PORTS, "假服务端抢到了生产端口 %d" % port
    srv.responses = responses
    srv.default = default
    srv.records = []
    threading.Thread(target=srv.serve_forever, daemon=True, args=()).start()
    return srv, port


def stop_fake(srv):
    srv.shutdown()
    srv.server_close()


def openai_ok(text):
    """OpenAI 形状的最小 200 应答。"""
    return (200, "application/json", json.dumps(
        {"id": "cmpl-x", "object": "chat.completion", "created": 1,
         "model": "m", "choices": [{"index": 0,
                                    "message": {"role": "assistant",
                                                "content": text},
                                    "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 1, "completion_tokens": 2,
                   "total_tokens": 3}}).encode("utf-8"))


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16   # 假图片源回的字节（内容不重要）
TUN_BASE = "http://198.18.0.5"              # 代理软件 TUN 模式的假地址段


def put_chain(port):
    """隔离目录里放密钥池（custom 条目指向当前假模型服务端）与模型链。"""
    put_json(A.API_KEYS_PATH, {"primary": CUS_KID, "keys": [
        {"id": CUS_KID, "label": "cus", "key": FAKE_CUS_KEY,
         "provider": "custom", "base_url": "http://127.0.0.1:%d/v1" % port}]})
    put_json(A.MODEL_CHAIN_PATH, {"models": [{"model": "mc-model", "key": CUS_KID}]})
    A.RT.cooldowns.clear()
    A.RT.pinned = ""


# ---------------------------------------------------------------- UiHandler 直调
def ui_call(method, path, bodyq=None):
    """进程内直调 UiHandler（照 _smoke_routes.py 的写法；不绑端口）。"""
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    raw = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    h.headers = {"Content-Length": str(len(raw))}
    h.rfile = io.BytesIO(raw)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


def keys_on_disk():
    try:
        with open(U.KEYS_PATH, "r", encoding="utf-8") as f:
            data = json.loads(f.read())
    except (OSError, ValueError):
        return []
    return data.get("keys") if isinstance(data, dict) else []


def _page_script_of(path):
    """qq_admin_ui.py 的内嵌页面脚本（通用换行读，CRLF 归成 \n）。
    WP-36：工作区那份是「外链标签」形态，经 _ui_page 取单文件形态再抠
    （基线目录没有 assets/ui-page.js 时原样返回，照旧能比）。"""
    m = re.search(r"<script>(.*)</script>", _ui_page.ui_source(os.path.dirname(path)), re.S)
    return m.group(1) if m else ""


def _page_script():
    return _page_script_of(os.path.join(SCRIPTS, "qq_admin_ui.py"))


# ---------------------------------------------------------------- 结果与跳过
_results = []


def chk(name, cond, extra=""):
    _results.append((name, bool(cond), str(extra)[:260]))


def skip(name):
    print("SKIP " + name)


# ================================================================ L0 出站绊线
_LOOP_HOSTS = ("127.0.0.1", "localhost", "::1")
_TRIPWIRE = {"hosts": [], "orig": None}


def install_tripwire():
    """出站绊线（照 _smoke_anthropic_adapter.py）：本冒烟一个字节都不许出本机——
    任何 http.client 连接只要目标不是回环地址，就在建立连接之前抛错。HTTPSConnection
    的 connect 最终也调到这里（它 super().connect()），所以 http / https 都管住。
    这也是第二道防线：地址闸被改坏时，非回环的请求照样在发出之前被拦下。"""
    orig = http.client.HTTPConnection.connect

    def guarded(self, *a, **k):
        host = str(getattr(self, "host", ""))
        _TRIPWIRE["hosts"].append(host)
        if host not in _LOOP_HOSTS:
            raise OSError("冒烟绊线：拒绝连接非回环地址 %r" % host)
        return orig(self, *a, **k)

    http.client.HTTPConnection.connect = guarded
    _TRIPWIRE["orig"] = orig
    _TRIPWIRE["hosts"] = []


def restore_tripwire():
    if _TRIPWIRE["orig"] is not None:
        http.client.HTTPConnection.connect = _TRIPWIRE["orig"]
        _TRIPWIRE["orig"] = None


def t_l0(c):
    """绊线自己要真的拦得住（非恒真）：对一个文档保留地址发起连接，应当在建立
    连接之前就被绊线抛错拦下——一个包都不会发出去。"""
    n0 = len(_TRIPWIRE["hosts"])
    conn = http.client.HTTPConnection("192.0.2.1", 9, timeout=1)
    try:
        conn.connect()
        c("L0a 出站绊线拦得住非回环地址", False, "没有被绊线拦下")
    except OSError as e:
        c("L0a 出站绊线拦得住非回环地址", "冒烟绊线" in str(e), repr(e)[:120])
    finally:
        try:
            conn.close()
        except Exception:
            pass
        # 这一次是绊线自己的试金石，不算进「用例期间的连接目标」
        del _TRIPWIRE["hosts"][n0:]


# ================================================================ 旧代码（--base）
def _load_alias(path, name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


C0 = None            # --base 导出的旧 qq_common（别名装进来；同一套隔离数据目录）
OLD_SCRIPT = None    # --base 导出的旧页面脚本（通用换行读成 \n）
if args.base:
    _b = os.path.abspath(args.base)
    if os.path.isfile(os.path.join(_b, "qq_common.py")):
        C0 = _load_alias(os.path.join(_b, "qq_common.py"), "qq_common_base_wp27c")
    _old_ui = os.path.join(_b, "qq_admin_ui.py")
    if os.path.isfile(_old_ui):
        OLD_SCRIPT = _page_script_of(_old_ui)


def _strict_eq(a, b):
    """两个四元组逐项相同（连类型一起比：True 不等于 1、"" 不等于 None）。"""
    return (isinstance(a, tuple) and isinstance(b, tuple) and len(a) == len(b) == 4
            and all(type(x) is type(y) for x, y in zip(a, b)) and a == b)


def _batch(fn):
    """对事实表的每个输入跑一遍；全部相符回 []，否则回不符清单；抛异常回文本。"""
    bad = []
    for h, exp in TABLE:
        try:
            got = fn(h)
        except Exception as e:  # noqa: BLE001
            return "对 %r 抛异常 %r" % (h, e)
        if not _match(got, exp):
            bad.append((h, repr(got)))
    return bad


def _sample_hosts():
    """固定种子的 200 个 IPv4 点分地址（遍历整个地址空间：公网 / 私网 / 回环 /
    链路本地 / 组播 / 保留都会采到）。解析桩对数字形式本地换算，不发请求。"""
    rng = random.Random(27)
    return ["%d.%d.%d.%d" % (rng.randrange(256), rng.randrange(256),
                             rng.randrange(256), rng.randrange(256))
            for _ in range(200)]


# ================================================================ L1 开关关着
def t_l1(c):
    write_switch(_DEL)          # 默认态：配置里没有这个键
    if C0 is None:
        skip("L1a / L1s / L1x 开关关着时与旧函数逐项相同（未提供 --base，不跑；"
             "L1b 的事实表与 L1c / L1d 不靠基线）")
    else:
        hosts = ([h for h, _ in TABLE] + _sample_hosts()
                 + ["localhost.", "a.local.", "LOCALHOST.", "127.0.0.2", "0", "1.2.3"])
        bad = [h for h in hosts if _call(C.api_host_check, h) != _call(C0.api_host_check, h)]
        c("L1a 开关关着（配置里没有这个键）：%d 个输入的四元组与旧函数逐项相同" % len(hosts),
          not bad, bad[:8])
        bad = [h for h in hosts if _call(C.safe_api_host, h) != _call(C0.safe_api_host, h)]
        c("L1s 开关关着：%d 个输入的 safe_api_host 布尔与旧函数逐项相同" % len(hosts),
          not bad, bad[:8])
        # 异常原样穿出：主机名里混进空字节时解析函数抛的不是 OSError，闸不接、
        # 原样穿出（取图那边靠 TypeError 兜住它）；新旧两边抛的必须一模一样
        r1 = _call(C.api_host_check, "127.0.0.1\x00.example.com")
        r2 = _call(C0.api_host_check, "127.0.0.1\x00.example.com")
        c("L1x 开关关着：非 OSError 的异常照旧原样穿出（空字节主机名两边抛的"
          "异常类型与文本相同）", r1 == r2 and r1[0] == "exc", (r1, r2))
        # 对照：开关打开时新函数确实与旧函数不同——L1a / L1s 的逐项比较不是空转
        write_switch(True)
        diff = [h for h in ("127.0.0.1", "192.168.1.5", "localhost", "::1")
                if _call(C.api_host_check, h) != _call(C0.api_host_check, h)]
        write_switch(_DEL)
        c("L1y 对照：开关打开时四个本机地址新旧函数的结果确实不同（L1a / L1s 的比较不是空转）",
          len(diff) == 4, diff)
    for i, (h, exp) in enumerate(TABLE):
        got = C.api_host_check(h)
        c("L1b.%02d 开关关着：%r 应回 %s" % (i, h, _exp_txt(exp)), _match(got, exp), repr(got))
    # 同一批输入各跑一遍 allow_local=False（取图那条路靠它保住）
    write_switch(_DEL)
    r = _batch(lambda h: C.api_host_check(h, allow_local=False))
    c("L1c 开关关着 + allow_local=False：%d 个输入的结果逐项相同" % len(TABLE), r == [], r)
    # 开关关着时「一律严格」与「跟随开关」结果本来就一样，分不出 allow_local=False
    # 有没有被当成跟随开关——所以开着开关再跑同一批
    write_switch(True)
    r = _batch(lambda h: C.api_host_check(h, allow_local=False))
    c("L1d 开关打开 + allow_local=False：结果仍然逐项相同（不跟随开关）", r == [], r)
    bad = []
    for h, exp in TABLE:
        want = False if exp is _DNS_FAILED else exp[0]
        try:
            if C.safe_api_host(h, allow_local=False) is not want:
                bad.append((h, exp))
        except Exception as e:  # noqa: BLE001
            bad = "对 %r 抛异常 %r" % (h, e)
            break
    c("L1e 开关打开 + safe_api_host(allow_local=False)：布尔与事实表一致", bad == [], bad)
    write_switch(_DEL)


# ================================================================ L2 开关打开：放行
ALLOWED = [("127.0.0.1", "127.0.0.1"), ("127.255.255.254", "127.255.255.254"),
           ("10.0.0.1", "10.0.0.1"), ("10.255.255.255", "10.255.255.255"),
           ("172.16.0.1", "172.16.0.1"), ("172.31.255.254", "172.31.255.254"),
           ("192.168.0.1", "192.168.0.1"), ("192.168.255.255", "192.168.255.255"),
           ("::1", "::1"), ("fc00::1", "fc00::1"), ("fd12:3456::1", "fd12:3456::1"),
           ("127.1", "127.0.0.1"), ("localhost", "127.0.0.1"),
           ("lan.example.com", "192.168.1.20")]
_WANT_NETS = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
              "::1", "fc00::/7")


def t_l2(c):
    nets = getattr(C, "LOCAL_API_NETWORKS", None)
    c("L2.nets 白名单常量就是这六段（不含 198.18.0.0/15、100.64.0.0/10 等）",
      tuple(nets or ()) == _WANT_NETS, nets)
    write_switch(True)
    for h, ip in ALLOWED:
        got = C.api_host_check(h)
        c("L2[%s] 开关打开：放行，四元组是 (True, \"\", %s, \"\")" % (h, ip),
          _match(got, (True, "", ip, "")), repr(got))
    bad = [h for h, _ in ALLOWED if C.safe_api_host(h) is not True]
    c("L2.safe 开关打开：safe_api_host 对上面每个输入都回 True（布尔包装不变）", not bad, bad)
    # localhost 是唯一要补一次解析的情形：解析恰好一次，结果落在白名单才算
    try:
        dns_reset()
        got = C.api_host_check("localhost")
        c("L2[localhost-dns] 开关打开：localhost 补解析恰好一次",
          _match(got, (True, "", "127.0.0.1", "")) and _DNS["names"] == ["localhost"],
          (repr(got), _DNS["names"]))
        _DNS_RES["localhost"] = "203.0.113.9"      # 解析到白名单之外 → 仍按原结论拒绝
        got = C.api_host_check("localhost")
        c("L2[localhost-out] 开关打开：localhost 解析到白名单之外的地址 → 仍按原结论拒绝",
          _strict_eq(got, (False, "bad_host", None, "")), repr(got))
        _DNS_RES["localhost"] = "192.168.1.8"      # 落在白名单里的别的私网地址 → 放行
        got = C.api_host_check("localhost")
        c("L2[localhost-lan] 开关打开：localhost 解析到白名单里的私网地址 → 放行并带那个地址",
          _strict_eq(got, (True, "", "192.168.1.8", "")), repr(got))
        del _DNS_RES["localhost"]                  # 解析不出来 → 仍然拒绝
        got = C.api_host_check("localhost")
        c("L2[localhost-nxdomain] 开关打开：localhost 解析不出来 → 仍按原结论拒绝",
          _strict_eq(got, (False, "bad_host", None, "")), repr(got))
    finally:
        _DNS_RES["localhost"] = "127.0.0.1"
    write_switch(_DEL)


# ================================================================ L3 开关打开：仍然拒绝
STILL = ["198.18.0.5", "198.51.100.1", "169.254.1.1", "169.254.169.254", "0.0.0.0",
         "224.0.0.1", "fe80::1", "::ffff:127.0.0.1", "::2", "fe00::1",
         "::ffff:192.168.1.5", "[::1]", "a.local", "foo.localhost", "nx.example.com"]
PUB_BOTH = ["172.32.0.1", "172.15.0.1", "192.169.0.1", "100.64.0.1"]


def t_l3(c):
    write_switch(_DEL)
    off = dict((h, C.api_host_check(h)) for h in STILL + PUB_BOTH)
    write_switch(True)
    for h in STILL:
        on = C.api_host_check(h)
        exp = _BY_HOST[h]
        c("L3[%s] 开关打开：仍拒绝，四元组与开关关着时逐项相同（%s）" % (h, _exp_txt(exp)),
          _match(on, exp) and _strict_eq(on, off[h]), "开=%r 关=%r" % (on, off[h]))
    for h in PUB_BOTH:
        on = C.api_host_check(h)
        why = ("100.64.0.0/10：现行闸本来就放行，本单不动" if h == "100.64.0.1"
               else "白名单段之外的公网地址")
        c("L3.pub[%s] 公网地址：开关开与关都放行（%s）" % (h, why),
          _match(on, (True, "", h, "")) and _strict_eq(on, off[h]), "开=%r 关=%r" % (on, off[h]))
    # 解析次数：a.local 不做解析；原流程解析失败的名称不去补解析
    dns_reset()
    C.api_host_check("a.local")
    c("L3.dns[a.local] 开关打开：a.local 不做任何解析（原结论 bad_host 原样返回）",
      _DNS["names"] == [], _DNS["names"])
    dns_reset()
    C.api_host_check("foo.localhost")
    c("L3.dns[foo.localhost] 开关打开：原流程解析失败后不去补解析（恰好解析 1 次）",
      _DNS["names"] == ["foo.localhost"], _DNS["names"])
    dns_reset()
    C.api_host_check("nx.example.com")
    c("L3.dns[nx.example.com] 开关打开：解析不出来的域名不去补解析（恰好解析 1 次）",
      _DNS["names"] == ["nx.example.com"], _DNS["names"])
    write_switch(_DEL)


# ================================================================ L4 glm_chat：TUN 假地址
def _l4_once(c, tag):
    try:
        A.glm_chat("mc-model", [{"role": "user", "content": "hi"}],
                   key={"key": FAKE_CUS_KEY, "provider": "custom", "base_url": TUN_BASE})
        e = None
    except Exception as ex:  # noqa: BLE001  闸被改坏时会走到建连、被出站绊线拦下
        e = ex
    msg = str(e) if e is not None else "(没抛)"
    is_runtime = isinstance(e, RuntimeError)
    c("L4.%s.raise 地址是 %s：glm_chat 抛「API 主机被拒绝」" % (tag, TUN_BASE),
      is_runtime and "API 主机被拒绝" in msg, msg[:200])
    c("L4.%s.tun 文案带「TUN 模式」那句、带解析到的地址（resolved_ip 也在）" % tag,
      is_runtime and "TUN 模式" in msg and "198.18.0.5" in msg
      and getattr(e, "resolved_ip", None) == "198.18.0.5", msg[:200])
    c("L4.%s.cat _model_fail_category 判成 api_host_blocked" % tag,
      is_runtime and A._model_fail_category(exc=e) == "api_host_blocked",
      A._model_fail_category(exc=e) if e is not None else "(没抛)")


def t_l4(c):
    n0 = len(_TRIPWIRE["hosts"])
    write_switch(_DEL)
    _l4_once(c, "off")
    write_switch(True)
    _l4_once(c, "on")
    write_switch(_DEL)
    c("L4.noconn 两种状态下都没有发起任何连接（闸在建连之前就拒了）",
      len(_TRIPWIRE["hosts"]) == n0, _TRIPWIRE["hosts"][n0:])


# ================================================================ L5 glm_chat 端到端
def t_l5(c):
    srv, port = start_fake({"/v1/chat/completions": openai_ok("本地假服务正文")},
                           (500, "application/json", b"{}"))
    try:
        put_chain(port)
        msgs = [{"role": "system", "content": "你是助手"},
                {"role": "user", "content": "hi"}]
        write_switch(_DEL)
        try:
            A.call_glm_with_fallback(msgs, route="reply")
            e = None
        except RuntimeError as ex:
            e = ex
        msg = str(e) if e is not None else "(没抛)"
        c("L5.off.raise 开关关：custom 地址是回环 → call_glm_with_fallback 抛「API 主机被拒绝」",
          e is not None and "API 主机被拒绝" in msg and "127.0.0.1" in msg, msg[:200])
        c("L5.off.noconn 开关关：假模型服务一个请求都没收到", len(srv.records) == 0,
          len(srv.records))
        write_switch(True)
        err = None
        try:
            model, text = A.call_glm_with_fallback(msgs, route="reply")
        except Exception as ex:  # noqa: BLE001  旧代码上这里照样抛「主机被拒绝」
            model, text, err = None, None, repr(ex)[:160]
        recs = list(srv.records)
        c("L5.on.req 开关开：请求真的到了假模型服务（/v1/chat/completions，带假密钥的 Bearer）",
          err is None and len(recs) == 1 and recs[0]["path"] == "/v1/chat/completions"
          and recs[0]["headers"].get("authorization") == "Bearer " + FAKE_CUS_KEY,
          (err, [r["path"] for r in recs]))
        c("L5.on.text 开关开：call_glm_with_fallback 拿到假服务的正文",
          err is None and model == "mc-model" and text == "本地假服务正文", (err, model, text))
    finally:
        stop_fake(srv)
        write_switch(_DEL)
        del_path(A.MODEL_CHAIN_PATH)
        del_path(A.API_KEYS_PATH)


# ================================================================ L6 语音合成与管理台密钥接口
TTS = {}


class _FakeResp(object):
    status = 200

    def read(self):
        return b"\xff\xfbFAKEMP3"


class _FakeHTTPSConn(object):
    """语音合成那一条的建连桩：只记下目标与请求，不真发。"""

    def __init__(self, host, port=None, timeout=None, **kw):
        TTS["conn"] = (host, port, timeout)

    def request(self, method, path, body=None, headers=None):
        TTS["req"] = [method, path]

    def getresponse(self):
        return _FakeResp()

    def close(self):
        TTS["closed"] = True


def _tts():
    return T._post_audio_speech("https://192.168.1.5:11434/v1", FAKE_TTS_KEY,
                                "m", "v", "你好", timeout=5)


def _brief(rows):
    """密钥条目只留 id / 供应商 / 地址（不带密钥值）。"""
    return [(k.get("id"), k.get("provider"), k.get("base_url")) for k in rows]


def t_l6(c):
    del_path(U.KEYS_PATH)
    # 先放一个不走地址闸的条目，给 rename 用
    ui_call("do_POST", "/api/keys/add",
            {"label": "z1", "key": FAKE_ZPU_KEY, "provider": "zhipu", "base_url": ""})
    rows = keys_on_disk()
    kid = rows[0]["id"] if rows else ""
    add_body = {"label": "c1", "key": FAKE_CUS_KEY, "provider": "custom",
                "base_url": LAN_BASE}
    # ---- 开关关（地址闸不打桩，直接靠 IP 字面量判定）
    write_switch(_DEL)
    r1 = ui_call("do_POST", "/api/keys/add", add_body)
    c("L6.off.add 开关关：/api/keys/add 对内网地址回「Base URL 主机被拒绝…」且不保存",
      bool(r1) and r1[0][0] == 400
      and "Base URL 主机被拒绝" in str(r1[-1][1].get("error", ""))
      and len(keys_on_disk()) == 1, (r1, _brief(keys_on_disk())))
    r2 = ui_call("do_POST", "/api/keys/rename",
                 {"id": kid, "provider": "custom", "base_url": LAN_BASE})
    hit = [k for k in keys_on_disk() if k.get("id") == kid]
    c("L6.off.rename 开关关：/api/keys/rename 改成内网地址被拒"
      "（「自定义供应商 Base URL 非法…」）、条目不变",
      bool(r2) and r2[0][0] == 400 and "Base URL 非法" in str(r2[-1][1].get("error", ""))
      and bool(hit) and hit[0].get("provider") == "zhipu" and "base_url" not in hit[0],
      (r2, _brief(hit)))
    TTS.clear()
    try:
        data, e = _tts(), None
    except Exception as ex:  # noqa: BLE001
        data, e = None, ex
    c("L6.off.tts 开关关：语音合成对内网地址抛「接口地址主机被拒绝」，没有建连",
      e is not None and "主机被拒绝" in str(e) and "conn" not in TTS,
      (repr(e) if e else data, TTS))
    # ---- 开关开
    write_switch(True)
    r3 = ui_call("do_POST", "/api/keys/add", add_body)
    cus = [k for k in keys_on_disk() if k.get("provider") == "custom"]
    c("L6.on.add 开关开：/api/keys/add 接受并保存内网地址",
      bool(r3) and r3[-1][1].get("ok") is True and len(cus) == 1
      and cus[0].get("base_url") == LAN_BASE, (r3, _brief(cus)))
    r4 = ui_call("do_POST", "/api/keys/rename",
                 {"id": kid, "provider": "custom", "base_url": LAN_BASE})
    hit = [k for k in keys_on_disk() if k.get("id") == kid]
    c("L6.on.rename 开关开：/api/keys/rename 接受并保存内网地址",
      bool(r4) and r4[-1][1].get("ok") is True and bool(hit)
      and hit[0].get("provider") == "custom" and hit[0].get("base_url") == LAN_BASE,
      (r4, _brief(hit)))
    real_conn = http.client.HTTPSConnection
    TTS.clear()
    http.client.HTTPSConnection = _FakeHTTPSConn   # 建连打桩，不真发
    try:
        try:
            data, e = _tts(), None
        except Exception as ex:  # noqa: BLE001
            data, e = None, ex
    finally:
        http.client.HTTPSConnection = real_conn
    c("L6.on.tts 开关开：语音合成的地址闸放行、开始建连（建连打桩：目标 "
      "192.168.1.5:11434、路径 /v1/audio/speech；一个包都没发）",
      e is None and data == b"\xff\xfbFAKEMP3"
      and TTS.get("conn") == ("192.168.1.5", 11434, 5)
      and TTS.get("req", [None, None])[1] == "/v1/audio/speech",
      (repr(e) if e else data, TTS))
    write_switch(_DEL)
    del_path(U.KEYS_PATH)


# ================================================================ L7 读配置失败按关
def _allowed_safe():
    try:
        return C.local_api_allowed()
    except Exception as e:  # noqa: BLE001
        return "EXC:" + repr(e)[:80]


_LOOP = (False, "loopback", "127.0.0.1", "")


def t_l7(c):
    real = C.load_app_config

    def boom():
        raise RuntimeError("配置读不了")

    C.load_app_config = boom
    try:
        write_switch(True)      # 即便文件里写着开：读配置抛异常也按关
        a = _allowed_safe()
        c("L7.a 读配置抛异常 → local_api_allowed() 为假（文件里写着开也一样）",
          a is False, repr(a))
        got = C.api_host_check("127.0.0.1")
        c("L7.b 读配置抛异常 → 127.0.0.1 仍被拒（loopback）", _match(got, _LOOP), repr(got))
    finally:
        C.load_app_config = real
    for val, tag in (("true", "str-true"), (1, "int-1"), (None, "null"),
                     ("True", "str-True"), ([True], "list")):
        write_switch(val)
        a = _allowed_safe()
        got = C.api_host_check("127.0.0.1")
        c("L7.val[%s] 配置值是 %r（不是布尔）→ local_api_allowed() 为假、"
          "127.0.0.1 仍被拒" % (tag, val), a is False and _match(got, _LOOP),
          (repr(a), repr(got)))
    C.load_app_config = lambda: ["配置不是字典"]
    try:
        a = _allowed_safe()
    finally:
        C.load_app_config = real
    c("L7.notdict 配置不是字典 → local_api_allowed() 为假", a is False, repr(a))
    write_switch(_DEL)


# ================================================================ L8 登记与保存
def t_l8(c):
    write_switch(_DEL)
    c("L8.a DEFAULT_CONFIG 里有 allow_local_api 且默认为假",
      C.DEFAULT_CONFIG.get("allow_local_api", "<缺键>") is False,
      repr(C.DEFAULT_CONFIG.get("allow_local_api", "<缺键>")))
    c("L8.b 配置里没有这个键时 load_app_config() 读回的也是假",
      C.load_app_config().get("allow_local_api", "<缺键>") is False,
      repr(C.load_app_config().get("allow_local_api", "<缺键>")))
    r = ui_call("do_POST", "/api/app-config", {"allow_local_api": True})[0]
    c("L8.c POST /api/app-config 保存 true：200、落盘是 true、开关为开",
      r[0] == 200 and disk_switch() is True and _allowed_safe() is True,
      (r[0], disk_switch()))
    r = ui_call("do_POST", "/api/app-config", {"allow_local_api": False})[0]
    c("L8.d POST /api/app-config 保存 false：200、落盘是 false、开关为关",
      r[0] == 200 and disk_switch() is False and _allowed_safe() is False,
      (r[0], disk_switch()))
    r = ui_call("do_POST", "/api/app-config", {"allow_local_api": "true"})[0]
    got = C.api_host_check("127.0.0.1")
    c("L8.e 传字符串 \"true\" 不被当成真：落盘不是 true、127.0.0.1 仍被拒",
      r[0] == 200 and disk_switch() is not True and _match(got, _LOOP),
      (r[0], disk_switch(), repr(got)))
    r = ui_call("do_POST", "/api/app-config", {"allow_local_api": 1})[0]
    ok1 = r[0] == 200 and disk_switch() is True
    r = ui_call("do_POST", "/api/app-config", {"allow_local_api": 0})[0]
    c("L8.f 页面写法 this.checked?1:0：发 1 存成 true、发 0 存成 false",
      ok1 and r[0] == 200 and disk_switch() is False, (ok1, r[0], disk_switch()))
    write_switch(_DEL)


# ================================================================ L9 页面
VENDORS = ("智谱", "GLM", "glm", "DeepSeek", "deepseek", "OpenAI", "openai",
           "Kimi", "kimi", "Gemini", "gemini", "Grok", "grok", "moonshot",
           "Moonshot", "zhipu", "Zhipu", "Ollama", "ollama", "vLLM", "vllm",
           "OneAPI", "oneapi", "建议你")
LABEL = "允许连接本机或内网的模型服务"
DESC = "需要接本机或局域网里的模型服务（例如本地部署的推理服务）时打开；公网地址不受影响"
_TAB_NAMES = {"general": "通用", "model": "模型与消耗", "style": "聊天风格",
              "safe": "安全与隐私", "maint": "自动化与维护"}


def _stKeys_src(script):
    """stKeys 卡片函数的源码（函数体里有注释行，不按「){return 同一行」找；
    取到下一个顶层 function 定义为止）。"""
    m = re.search(r"function stKeys\(c,keysL,envKeys,provLabels\)\{.*?(?=\nfunction )",
                  script, re.S)
    return m.group(0) if m else ""


def _block(src):
    """新增的那一段（开关的 label 整块）；不在就回空串。"""
    m = re.search(r'<label class="master"><input type="checkbox" '
                  r'\$\{c\.allow_local_api===true\?\'checked\':\'\'\}[^>]*>'
                  r'\s*<span><b>.*?</span></label>', src, re.S)
    return m.group(0) if m else ""


def _grab(script, pattern):
    m = re.search(pattern, script, re.M)
    return m.group(0) if m else ""


# 设置页五个分页在 node 里渲染用的固定回包（照 _smoke_settings_tabs.py；模型名用假名）
C_FIX = {
    "bot_qq": "100000001", "owner_qq": "100000002", "bot_name_enabled": True,
    "bot_name_value": "测试", "owner_name_enabled": False, "owner_name_value": "",
    "napcat_ws_port": 3001, "daemon_port": 1, "agent_admin_port": 2, "ui_port": 3,
    "timezone": "Asia/Shanghai", "logs_dir": "", "logs_keep_days": 30, "api_proxy": "",
    "user_blacklist": ["100000003"], "review_time": "03:30", "backup_time": "04:00",
    "backup_keep_days": 30, "backup_keep_copies": 30, "backup_dir": "",
    "watchdog_interval": 120, "autostart_with_windows": False, "auto_power_on": False,
    "close_action": "tray",
}
RV_FIX = {
    "reply_mode": "chat", "prompt_v2": True, "reply_v2": True, "reply_json": True,
    "vision_caption": True, "vision_caption_model": "", "vision_caption_daily_cap": 600,
    "direct_must_reply": True, "len_follow_group": True, "react_only": True,
    "proactive_mode": "reason", "nudge_mode": "restrained", "hist_lines": 50,
    "hist_budget_chars": 5000, "econ_enabled": True, "econ_active": True,
    "econ_manual": False, "econ_start": "14:00", "econ_end": "18:00",
    "econ_days": [0, 1, 2, 3, 4], "wait_gate_enabled": True, "burst_merge_enabled": True,
    "botloop_guard_enabled": True, "botloop_cooldown_min": 60, "abuse_guard_enabled": True,
    "vision_enabled": True, "vision_mode": "all_prob", "vision_prob": 0.3,
    "chat_max_len": 80, "web_search_enabled": True, "task_bridge_enabled": True,
    "remote_control_enabled": True, "draw_enabled": True, "daily_review_enabled": True,
    "lean_ctx_enabled": True, "dyn_ctx_enabled": True, "risk_limit_image_fetch": True,
    "risk_limit_image_fetch_per_min": 1, "risk_limit_image_fetch_per_day": 150,
    "risk_proactive_downscale": False, "risk_human_pace": True,
    "context_log_enabled": True, "member_profiles_enabled": False,
    "env_pulse_enabled": False,
}
KEYS_FIX = {"keys": [{"id": "k1", "label": "测试", "mask": "sk-***",
                      "provider": "zhipu", "primary": True}]}
_FIX = {"/api/app-config": C_FIX, "/api/reply-config": RV_FIX, "/api/keys": KEYS_FIX,
        "/api/agent-status": {"ok": False}, "/api/provider-labels": {"labels": {}}}

_JS = r"""
// 入参走文件：Windows 的命令行有长度上限，装不下整段页面脚本
const input = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
const settings = input.settings, helpers = input.helpers, fix = input.fix, tabs = input.tabs;
const view = {innerHTML: ''};
const store = {data: {}};
const fakeLS = {
  getItem: function (k) { return (k in store.data) ? store.data[k] : null; },
  setItem: function (k, v) { store.data[k] = String(v); },
};
const sandbox = {
  TAB: 'settings',
  window: {localStorage: fakeLS},
  document: {getElementById: () => null, querySelector: () => null, querySelectorAll: () => []},
  $: () => view,
  api: p => Promise.resolve(JSON.parse(JSON.stringify(fix[p] || {}))),
  goTab: () => {}, load: () => {}, bkGroupsRender: () => {}, ncdlPoll: () => {}, rtPaint: () => {},
};
const names = Object.keys(sandbox);
const mod = new Function(...names, helpers + '\n' + settings +
  '\nreturn {vSettings: vSettings, stKeys: stKeys, goSettings: goSettings};')(...Object.values(sandbox));
const c = fix['/api/app-config'];
(async () => {
  const out = {tabs: {}, stKeys: [
    String(mod.stKeys(c, [])),
    String(mod.stKeys(Object.assign({}, c, {allow_local_api: true}), [])),
    String(mod.stKeys(Object.assign({}, c, {allow_local_api: 1}), [])),
    String(mod.stKeys(Object.assign({}, c, {allow_local_api: 'true'}), []))]};
  for (const t of tabs) {
    mod.goSettings(t);
    await mod.vSettings();
    out.tabs[t] = view.innerHTML;
  }
  process.stdout.write(JSON.stringify(out));
})().catch(e => { process.stdout.write(JSON.stringify({error: String(e && e.stack || e)})); });
"""


def run_node_page(script, tag):
    """把页面脚本里的设置页部分在 node 里真渲染：五个分页的整页 HTML 与 stKeys
    卡的四种配置态。node 不在时回 __error（调用方记 FAIL，不静默跳过）。"""
    node = shutil.which("node")
    if not node:
        return {"__error": "找不到 node"}
    helpers = "\n".join(_grab(script, p) for p in (
        r"^function esc\(s\)\{.*\}$", r"^function head\(sub\)\{.*\}$",
        r"^function saveHint\(text\)\{.*\}$", r"^const _SAVE_HINT=.*$",
        r"^const TITLES=\{.*\};?$"))
    a = script.find("// ---- 设置页的子分页")
    b = script.find("let _rtTimer=null;")
    settings = script[a:b] if (a >= 0 and b > a) else ""
    if not helpers or not settings:
        return {"__error": "页面脚本抽取失败（helpers=%d settings=%d）" % (len(helpers), len(settings))}
    work = os.path.join(_TMP, "node_" + tag)
    os.makedirs(work, exist_ok=True)
    jf, inf = os.path.join(work, "check.js"), os.path.join(work, "input.json")
    with open(jf, "w", encoding="utf-8", newline="\n") as f:
        f.write(_JS)
    with open(inf, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"settings": settings, "helpers": helpers, "fix": _FIX,
                   "tabs": list(_TAB_NAMES)}, f, ensure_ascii=False)
    try:
        r = subprocess.run(["node", jf, inf], capture_output=True, text=True,
                           encoding="utf-8", timeout=120)
    except subprocess.TimeoutExpired:
        return {"__error": "node 超时"}
    if r.returncode != 0 or not r.stdout.strip():
        return {"__error": "exit=%d %s" % (r.returncode, (r.stderr or r.stdout or "")[:600])}
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"__error": ("输出不是 JSON：" + r.stdout)[:600]}


def _one_insert(old, new):
    """new 是不是 old 加上恰好一段连续插入？回 (是否, 那一段, 其余差异有没有)。"""
    al, bl = old.splitlines(keepends=True), new.splitlines(keepends=True)
    ops = difflib.SequenceMatcher(None, al, bl, autojunk=False).get_opcodes()
    ins = [o for o in ops if o[0] == "insert"]
    others = [o for o in ops if o[0] not in ("equal", "insert")]
    if len(ins) != 1 or others:
        return False, "", [o[0] for o in ops if o[0] != "equal"]
    i3, i4 = ins[0][3], ins[0][4]
    seg = "".join(bl[i3:i4])
    return True, seg, "".join(bl[:i3] + bl[i4:]) == "".join(al)


def _sw_checked(html):
    """这个开关的 input 在不在、勾没勾（只认 onchange 里带 allow_local_api 的那个）。"""
    m = re.search(r'<input type="checkbox"\s*(checked\s+)?onchange="saveKVLoad\(\'/api/app-config\','
                  r'\{allow_local_api:', html)
    return (m is not None), bool(m and m.group(1))


def t_l9(c):
    script = _page_script()
    ks = _stKeys_src(script)
    blk = _block(ks)
    c("L9a.page 模型设置页（「API Key 与代理」卡）里有这个开关，标签原样",
      bool(blk) and ("<b>%s</b>" % LABEL) in blk, ks[-300:] if not blk else "")
    c("L9a.desc 说明句原样（派单给的句子）", bool(blk) and (">%s</div>" % DESC) in blk,
      blk[:260])
    c("L9a.copy 新增文案里没有厂商 / 模型名 / 产品名，也没有说教式的「建议你」",
      bool(blk) and not any(v in blk for v in VENDORS), blk[:260])
    n = len(re.findall(r"allow_local_api:", script))
    c("L9a.save 保存入口恰好一处：saveKVLoad → /api/app-config，键名 allow_local_api",
      n == 1 and "saveKVLoad('/api/app-config',{allow_local_api:this.checked?1:0}," in blk, n)
    c("L9a.toast toast 走本页开关的写法（「…已开启 / …已关闭」，随勾选状态变）",
      "已'+(this.checked?'开启':'关闭'))\"" in blk, blk[:300])
    res = run_node_page(script, "new")
    if "__error" in res:
        c("L9b.node node 渲染模型设置页跑通", False, res["__error"])
        return
    c("L9b.node node 渲染模型设置页跑通", True)
    htmls = res.get("stKeys") or []
    if len(htmls) != 4:
        c("L9b.node stKeys 卡四种配置态都渲染出来了", False, len(htmls))
        return
    c("L9b.node stKeys 卡四种配置态都渲染出来了", True)
    has0, on0 = _sw_checked(htmls[0])
    c("L9b.default 默认（配置里没有这个键）：开关在、不勾选；整张卡没有任何 checked",
      has0 and not on0 and len(re.findall(r'type="checkbox" checked', htmls[0])) == 0,
      (has0, on0, re.findall(r'type="checkbox"[^>]*>', htmls[0])))
    has1, on1 = _sw_checked(htmls[1])
    c("L9b.true 配置里是 true：开关勾选（恰好一处 checked）",
      has1 and on1 and len(re.findall(r'type="checkbox" checked', htmls[1])) == 1, (has1, on1))
    bad = []
    for i, tag in ((2, "整数 1"), (3, '字符串 "true"')):
        has, on = _sw_checked(htmls[i])
        if not has or on:
            bad.append((tag, has, on))
    c("L9b.strict 配置里是整数 1 或字符串 \"true\"（后端只认布尔 True）：显示为不勾选",
      not bad, bad)
    if OLD_SCRIPT is None:
        skip("L9c 页面脚本 / 五个分页 HTML 与旧页面逐字节对照（未提供 --base，不跑）")
        return
    # 源码：与旧页面相比恰好一处整段插入，去掉它之后逐字节相同
    ok, seg, rest_same = _one_insert(OLD_SCRIPT, script)
    c("L9c.src 页面脚本与旧页面相比恰好一处整段插入，去掉它之后逐字节相同；"
      "插的就是这个开关", ok and rest_same and LABEL in seg, (ok, rest_same, seg[:120]))
    old = run_node_page(OLD_SCRIPT, "old")
    if "__error" in old:
        c("L9c.node node 渲染旧页面跑通", False, old["__error"])
        return
    c("L9c.node node 渲染旧页面跑通", True)
    for t in ("general", "style", "safe", "maint"):
        c("L9c.tab[%s] 分页「%s」渲染出的 HTML 与旧页面逐字节相同" % (t, _TAB_NAMES[t]),
          res["tabs"].get(t) == old["tabs"].get(t), "新 %d 字 / 旧 %d 字" % (
              len(res["tabs"].get(t) or ""), len(old["tabs"].get(t) or "")))
    ok, seg, rest_same = _one_insert(old["tabs"].get("model") or "", res["tabs"].get("model") or "")
    c("L9c.tab[model] 分页「模型」的 HTML 去掉新增的那一段后与旧页面逐字节相同；"
      "插的就是这个开关", ok and rest_same and LABEL in seg and DESC in seg,
      (ok, rest_same, seg[:160]))


# ================================================================ L10 公网路径不多读配置
def t_l10(c):
    write_switch(_DEL)
    real = C.load_app_config
    calls = [0]

    def counting():
        calls[0] += 1
        return real()

    C.load_app_config = counting
    try:
        got = C.api_host_check("pub.example.com")
        n1 = calls[0]
        c("L10.a 解析到公网地址的域名：api_host_check 通过，期间一次配置都没读（计数 0）",
          _match(got, (True, "", "93.184.216.34", "")) and n1 == 0, (repr(got), n1))
        got = C.api_host_check("8.8.8.8")
        n2 = calls[0]
        c("L10.a2 公网 IP 字面量：同上（计数仍是 0）",
          _match(got, (True, "", "8.8.8.8", "")) and n2 == 0, (repr(got), n2))
        ok = C.safe_api_host("pub.example.com")
        c("L10.a3 safe_api_host 对公网地址：通过且一次配置都没读",
          ok is True and calls[0] == 0, (ok, calls[0]))
        err = None
        try:
            g1 = C.api_host_check("127.0.0.1", allow_local=False)
            n3 = calls[0]
            g2 = C.api_host_check("127.0.0.1", allow_local=True)
            n4 = calls[0]
        except Exception as ex:  # noqa: BLE001
            g1 = g2 = None
            n3 = n4 = -1
            err = repr(ex)
        c("L10.b allow_local=False / True 显式给了就不读配置（计数不增），结论各自成立",
          err is None and n3 == 0 and n4 == 0
          and _match(g1, _LOOP) and _match(g2, (True, "", "127.0.0.1", "")),
          (err, g1, g2, n3, n4))
        # 对照：跟随开关且结论不通过的地址确实读了配置——上面的 0 不是计数器空转
        C.api_host_check("127.0.0.1")
        c("L10.c 对照：跟随开关且被拒的地址读了恰好一次配置", calls[0] == 1, calls[0])
    finally:
        C.load_app_config = real


# ================================================================ L11 取图不跟开关走
def t_l11(c):
    write_switch(True)
    c("L11.on 对照：同一进程里开关确实开着（safe_api_host(\"127.0.0.1\") 为真）",
      C.safe_api_host("127.0.0.1") is True, C.safe_api_host("127.0.0.1"))
    fn = getattr(D.Daemon, "_self_download_image", None)
    srv, port = start_fake({}, (200, "image/png", PNG))
    try:
        rows = []
        for tag, url in (("loop", "http://127.0.0.1:%d/x.png" % port),
                         ("lan", "http://192.168.1.5/x.png")):
            try:
                r = fn(None, url) if fn else ("没有 _self_download_image", "")
            except Exception as ex:  # noqa: BLE001
                r = ("EXC", repr(ex))
            rows.append((tag, r))
            c("L11.%s 开关打开：取图对%s地址仍回「…只允许公网地址」"
              % (tag, "回环" if tag == "loop" else "内网"),
              isinstance(r, tuple) and len(r) == 2 and r[0] is None
              and "只允许公网地址" in str(r[1]), r)
        c("L11.noconn 回环上的假图片源一个请求都没收到（一次连接都没发起）",
          len(srv.records) == 0, len(srv.records))
        c("L11.nolan 没有任何发往 192.168.x.x 的建连尝试",
          "192.168.1.5" not in _TRIPWIRE["hosts"],
          [h for h in _TRIPWIRE["hosts"] if h not in _LOOP_HOSTS][:5])
        # 对照：直接请求一次假图片源，证明这个计数器数得到请求（上面的 0 不是空转）
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/x.png")
            resp = conn.getresponse()
            resp.read()
        finally:
            conn.close()
        c("L11.counter 对照：直接请求一次假图片源能被数到（上面的 0 不是空转）",
          len(srv.records) == 1, len(srv.records))
    finally:
        stop_fake(srv)
        write_switch(_DEL)


# ================================================================ L12 只能按关键字传
def t_l12(c):
    write_switch(True)
    try:
        C.api_host_check("127.0.0.1", True)
        e1 = None
    except TypeError as ex:
        e1 = ex
    c("L12.a api_host_check(\"127.0.0.1\", True) 抛 TypeError（位置参数只有一个）",
      e1 is not None, repr(e1))
    try:
        C.safe_api_host("127.0.0.1", False)
        e2 = None
    except TypeError as ex:
        e2 = ex
    c("L12.b safe_api_host(\"127.0.0.1\", False) 抛 TypeError", e2 is not None, repr(e2))
    import inspect
    try:
        kinds = [inspect.signature(f).parameters["allow_local"].kind
                 for f in (C.api_host_check, C.safe_api_host)]
    except Exception as ex:  # noqa: BLE001
        kinds = ["EXC:" + repr(ex)]
    c("L12.c 两个函数的 allow_local 都是只能按关键字传的参数（签名层面）",
      kinds == [inspect.Parameter.KEYWORD_ONLY] * 2, [str(k) for k in kinds])
    write_switch(_DEL)


CASES = [t_l0, t_l1, t_l2, t_l3, t_l4, t_l5, t_l6, t_l7, t_l8, t_l9, t_l10, t_l11, t_l12]


def run_suite():
    env_clear_all()
    dns_install()
    install_tripwire()
    try:
        for fn in CASES:
            try:
                fn(chk)
            except Exception as e:  # noqa: BLE001  单个用例崩了不拖垮整套
                chk("%s 用例执行抛异常" % getattr(fn, "__name__", "case"), False, repr(e)[:200])
        hosts = _TRIPWIRE["hosts"]
        chk("L0z 全程的连接目标都是回环地址（有回环请求、没有任何非回环目标）",
            len(hosts) >= 1 and all(h in _LOOP_HOSTS for h in hosts),
            "连接 %d 次；非回环目标：%r" % (len(hosts), sorted(
                set(h for h in hosts if h not in _LOOP_HOSTS))[:5]))
    finally:
        restore_tripwire()
        socket.gethostbyname = _REAL_GETHOSTBYNAME
        env_restore()
    return _results


def run_child(scripts_dir, timeout=300):
    """在子进程里对另一份 scripts 跑全套断言，回 (PASS 行数, FAIL 名单, 输出, 错误)。"""
    r = subprocess.run([sys.executable, os.path.abspath(__file__),
                        "--scripts", scripts_dir],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout,
                       env=os.environ.copy())
    passes, fails = 0, []
    for ln in (r.stdout or "").splitlines():
        if ln.startswith("PASS "):
            passes += 1
        elif ln.startswith("FAIL "):
            fails.append(ln[5:])
    return passes, fails, (r.stdout or ""), (r.stderr or "")


# ---------------------------------------------------------------- 变异
# 「全文唯一的精确文本片段 → 替换」（出现 0 次或多次都算没应用）；预期名单按
# FAIL 行的第一个词（断言 id）匹配，带「.」的按前缀算（L1b 命中任一条即算）
MUTATIONS = {
    "M1": {
        # 白名单里混进代理假地址段
        "files": [("qq_common.py",
                   '"192.168.0.0/16", "::1", "fc00::/7")',
                   '"192.168.0.0/16", "198.18.0.0/15", "::1", "fc00::/7")')],
        "expect": ["L2.nets", "L3[198.18.0.5]", "L4.on"],
    },
    "M2": {
        # 读配置失败按开处理
        "files": [("qq_common.py",
                   "    except Exception:\n        return False\n"
                   "    return isinstance(cfg, dict) and cfg.get(\"allow_local_api\") is True",
                   "    except Exception:\n        return True  # MUT M2\n"
                   "    return isinstance(cfg, dict) and cfg.get(\"allow_local_api\") is True")],
        "expect": ["L7.a"],
    },
    "M3": {
        # 开关关着时也进「明确指向本地」的判定（本机地址被放行）
        "files": [("qq_common.py",
                   "    if allow_local is not True and not local_api_allowed():",
                   "    if False and allow_local is not True and not local_api_allowed():  # MUT M3")],
        "expect": ["L1b", "L5.off"],
    },
    "M4": {
        # 开关打开后跳过「是不是明确指向本地」的判断：被拒的一律放行
        "files": [("qq_common.py",
                   "    target = _local_api_target(h, res)\n    if target:",
                   "    target = h or _local_api_target(h, res)  # MUT M4\n    if target:")],
        "expect": ["L3[198.18.0.5]", "L3[a.local]"],
    },
    "M5": {
        # 默认值改成真
        "files": [("qq_common.py",
                   '"allow_local_api": False,',
                   '"allow_local_api": True,  # MUT M5')],
        "expect": ["L8.a", "L1b"],
    },
    "M6": {
        # 值等于字符串 "true" 也算开
        "files": [("qq_common.py",
                   'cfg.get("allow_local_api") is True',
                   'cfg.get("allow_local_api") in (True, "true", 1)  # MUT M6')],
        "expect": ["L7.val[str-true]"],
    },
    "M7": {
        # 取图那一处改回跟随开关
        "files": [("qq_daemon.py",
                   "safe_api_host(pu.hostname, allow_local=False):",
                   "safe_api_host(pu.hostname):  # MUT M7")],
        "expect": ["L11.loop", "L11.lan"],
    },
    "M8": {
        # allow_local=False 被当成跟随开关
        "files": [("qq_common.py",
                   "    if allow_local is False:\n        return result\n",
                   "    if False:  # MUT M8\n        return result\n")],
        "expect": ["L1d", "L11.loop"],
    },
    "M9": {
        # 去掉 *：allow_local 可以按位置传
        "files": [("qq_common.py",
                   "def api_host_check(host, *, allow_local=None):",
                   "def api_host_check(host, allow_local=None):  # MUT M9"),
                  ("qq_common.py",
                   "def safe_api_host(host, *, allow_local=None):",
                   "def safe_api_host(host, allow_local=None):  # MUT M9")],
        "expect": ["L12.a", "L12.b", "L12.c"],
    },
}


def _hit(expect, red_ids):
    return [e for e in expect if any(r == e or r.startswith(e + ".") for r in red_ids)]


def main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 M1..M9）" % args.mutate)
            return 2
        dst = os.path.join(_TMP, "mut_%s" % args.mutate)
        shutil.copytree(SCRIPTS, dst, ignore=shutil.ignore_patterns("__pycache__"))
        for fname, old, new in mut["files"]:
            p = os.path.join(dst, fname)
            # 通用换行读写：锚点片段按 \n 匹配；变异副本是临时产物，统一 LF
            with io.open(p, "r", encoding="utf-8") as f:
                s = f.read()
            n = s.count(old)
            if n != 1:
                # 锚点必须全文唯一：找不到或出现多次都不算「变异已应用」
                print("FAIL 变异%s 应用失败：锚点在 %s 里出现 %d 次（要求恰好 1 次）"
                      % (args.mutate, fname, n))
                return 2
            s = s.replace(old, new, 1)
            with io.open(p, "w", encoding="utf-8", newline="") as f:
                f.write(s)
            # 变异副本必须还是合法 Python：锚点带少了半截（漏了行尾冒号之类）
            # 会把副本改成语法错误，子进程一行断言都产不出——在这里就明说
            import ast as _ast
            try:
                _ast.parse(s, filename=fname)
            except SyntaxError as ex:
                print("FAIL 变异%s 应用后语法不通：%s 第 %s 行 %s"
                      % (args.mutate, fname, ex.lineno, ex.msg))
                return 2
        try:
            passes, fails, _out, err = run_child(dst)
        except subprocess.TimeoutExpired:
            print("FAIL 变异%s 子进程超时" % args.mutate)
            return 2
        if not passes and not fails:
            print("FAIL 变异%s 子进程没产出断言行：%s" % (args.mutate, err[-300:]))
            return 2
        red_ids = {f.split(" ", 1)[0] for f in fails}
        caught = _hit(mut["expect"], red_ids)
        missed = [e for e in mut["expect"] if e not in caught]
        print("REDLIST 变异%s（红条数=%d）：%s" % (args.mutate, len(fails), "；".join(fails)))
        if missed:
            print("FAIL 变异%s 逃逸：%s（红条数=%d）"
                  % (args.mutate, "，".join(missed), len(fails)))
            return 1
        print("PASS 变异%s 被捕获（%s）；红条数=%d"
              % (args.mutate, "，".join(caught), len(fails)))
        return 0

    results = run_suite()
    passed, fails = 0, []
    for name, cond, extra in results:
        print(("PASS " if cond else "FAIL ") + name
              + ((" | " + extra) if (extra and not cond) else ""))
        if cond:
            passed += 1
        else:
            fails.append(name)

    if args.base:
        try:
            bpass, bfails, _bout, berr = run_child(args.base)
        except subprocess.TimeoutExpired:
            print("FAIL 基线子进程超时")
            bpass, bfails = 0, ["基线子进程超时"]
        if not bpass and not bfails:
            print("FAIL 基线子进程没产出断言行：%s" % berr[-300:])
            bfails = ["基线子进程没产出断言行"]
        for f in bfails:
            print("FAIL[base] %.200s" % f)
        print("SUMMARY 基线(旧代码)：红 %d 条 / 共 %d 条；新代码：PASS %d / FAIL %d"
              % (len(bfails), len(bfails) + bpass, passed, len(fails)))
    else:
        print("SUMMARY PASS %d / FAIL %d" % (passed, len(fails)))
    return 0 if not fails else 1


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        env_restore()
        # 收尾先把 agent 在 import 时挂上的 usage_log FileHandler 关掉
        # （句柄在本进程手里，不关 rmtree 删不动 usage_log.jsonl）
        import logging as _logging
        for _lg in [_logging.getLogger()] + list(
                _logging.Logger.manager.loggerDict.values()):
            for _h in list(getattr(_lg, "handlers", []) or []):
                try:
                    _h.close()
                except Exception:
                    pass
                try:
                    _lg.removeHandler(_h)
                except Exception:
                    pass
        shutil.rmtree(_TMP, ignore_errors=True)
    sys.exit(code)
