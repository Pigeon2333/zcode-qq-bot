# -*- coding: utf-8 -*-
"""_smoke_ui_page_split.py — WP-36 页面脚本抽离冒烟（外链版页面 / 脚本文件端点 / 整页内联版）。

覆盖（派单第二节第 9 条 S1-S10）：
  S1 外链版页面锁定态：GET / 与 /?tk=<错> 恰好一处 <script、就是外链标签、
     ?tk= 后是空串、__UITOKEN__ 不残留、没有页面逻辑。
  S2 外链版带对令牌：?tk= 里是 URL 编码后的令牌；其余与锁定态逐字节相同（只差一处）；
     配一个含非字母数字字符的令牌文件（S2c）——编码这步不做就红（对应变异 M4）。
  S3 脚本文件端点：正文＝文件内容把两处 __UITOKEN__ 换成 URL 编码的令牌（逐字节，
     含特殊令牌的 S3d——多编码一次就红，对应变异 M3）；Content-Type 与 Cache-Control；
     无占位符残留。
  S4 脚本端点不带/带错 tk：两处占位符换成空串，其余逐字节同文件。
  S5 整页内联版：带 --base <搬移前的 scripts 目录> 时与基线 .py 里的 PAGE 做同样的
     令牌替换后逐字节比较（锁定/对令牌两种状态都比）；不带 --base 时做结构断言
     （恰好一个内联脚本块、块内容＝文件内容（令牌已替换）、以 </script></body></html>
     收尾、不含外链标签）。
  S6 面板：qq_mcp_server 源码里取页请求行带 &inline=1（钉字符串，S6a）；内联版含令牌、
     不含 qq_mcp_server.PANEL_TOKEN_MARK（_read_panel 的核验条件）。
  S7 资源与打包：_page_js_path() 源码态指向 plugins/qq-bot/assets/ui-page.js 且存在；
     dev/build-exe.bat 含 --add-data "%CD%\\plugins\\qq-bot\\assets;assets"。
  S8 静态：ui-page.js 里 __UITOKEN__ 恰好两处、function cycleTheme( 有定义；
     ui_source(...) 与真实源码只差那一个标签。
  S9 跨域：新路由经 _reply_bytes 调 _cors_apply()（源码钉，S9a/S9b）；带沙箱 Origin
     实测 /ui-page.js 与 / 的跨域头一致（S9c）、无 Origin 时零跨域头（S9d）。
     （对应变异 M7：路由改成手动发响应、不调 _cors_apply()。）
  S10 兜底：把读脚本文件的 _page_js_text 打桩成返回空串 → /ui-page.js 与内联版都回
     500 JSON {"ok": false, "error": "page script missing"}、各记一行 UI_PAGE_JS_MISSING；
     外链版页面照常 200。（对应变异 M6：兜底改成回 200。）

变异 --mutate M1..M8：把实现逐个改坏（对副本做精确文本替换、断言对应断言变红）：
  M1 内联分支不做令牌替换 → S5；M2 脚本端点不替换占位符 → S3/S4；
  M3 脚本端点把令牌多编码了一次 → S3d；M4 外链版不对令牌做 URL 编码 → S2c；
  M5 取页地址去掉 inline=1（qq_mcp_server.py）→ S6a；M6 缺文件时不回 500 → S10；
  M7 新路由不调 _cors_apply() → S9；M8 Content-Type 写错 → S3b。

隔离与安全：进程内直调 UiHandler（照 _smoke_uisec 的 ui_call / _smoke_ui_icon 的
raw_get 写法，不起服务、不连任何端口）；QQBOT_DATA_DIR 指到一次性目录（名字带 iso，
跑完删）；开工前现取一个空闲端口并断言不等于生产端口；断言 qq_common.DATA_DIR 不在
生产目录下；不调任何启停函数；不发任何出站请求。
用法：
  PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8 python BOT_REPORTS/_smoke_ui_page_split.py
  … --base <搬移前的 scripts 目录>      （S5 加基线逐字节对照）
  … --mutate M1                         （单个变异，须全绿状态下跑）
"""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import socket
import sys
import tempfile
import urllib.parse

_TMP = tempfile.mkdtemp(prefix="qqbot_uipage_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
JS_PATH = ROOT / "plugins" / "qq-bot" / "assets" / "ui-page.js"
BAT_PATH = ROOT / "dev" / "build-exe.bat"
MCP_PATH = ROOT / "plugins" / "qq-bot" / "scripts" / "qq_mcp_server.py"

sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_admin_ui as U  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_common as C  # noqa: E402
import _ui_page  # noqa: E402

PROD_PORTS = (3001, 3002, 39763, 39764, 39765, 6099, 9880)

# 特殊令牌（测试夹具，非真实令牌）：≥24 位、含 quote() 会转义的 ":" 与 "/"，
# 不含 "+&=%#?"（查询串往返会被改写）。锁定/对令牌判定用文件里那份原值，
# 断言落进页面/脚本的是编码后的形态。
SPECIAL_TOK = "wp36-TEST-NOT-REAL:tok/en/1234567890"

TAG = '<script src="/ui-page.js?tk=__UITOKEN__"></script>'
JS_RAW = JS_PATH.read_text(encoding="utf-8")   # read_text 已把行尾归一成 LF（与运行时 _page_js_text 同一机制）
TOK0 = U.ui_token()                            # 隔离目录下生成的令牌（不打印）


def _q(s):
    return urllib.parse.quote(s, safe="")


# ---------------- 硬性前置 ----------------
_s = socket.socket()
_s.bind(("127.0.0.1", 0))
PICKED_PORT = _s.getsockname()[1]
_s.close()
assert PICKED_PORT not in PROD_PORTS, "现取端口撞上生产端口：%d" % PICKED_PORT

_DD = os.path.abspath(C.DATA_DIR)
assert _DD.startswith(os.path.abspath(_TMP)), "DATA_DIR 不在临时目录下：%s" % _DD
assert "qq-bot-local" not in _DD and ".zcode-qq-bot" not in _DD, "DATA_DIR 指向生产目录"

print("PASS A1 现取空闲端口 %d 不等于生产端口（直调不监听端口，按硬性前置断言）"
      % PICKED_PORT)
print("PASS A2 qq_common.DATA_DIR 在一次性目录下、不在生产目录下")


# ---------------- 基础设施 ----------------
def raw_get(mod, path, headers=None):
    """进程内直调真 UiHandler.do_GET（不打桩 _reply/_reply_bytes/_authed/_html），
    从 wfile 解析真实 HTTP 响应（照 _smoke_ui_icon 的写法）。"""
    h = mod.UiHandler.__new__(mod.UiHandler)
    h.path = path
    h.command = "GET"
    h.request_version = "HTTP/1.1"
    h.requestline = "GET %s HTTP/1.1" % path
    h.client_address = ("127.0.0.1", 0)
    h.headers = dict(headers or {})
    h.rfile = io.BytesIO(b"")
    h.wfile = io.BytesIO()
    h.do_GET()
    raw = h.wfile.getvalue()
    sep = raw.find(b"\r\n\r\n")
    if sep < 0:
        return 0, {}, raw
    head_lines = raw[:sep].decode("iso-8859-1").split("\r\n")
    parts = head_lines[0].split(" ", 2)
    status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
    hdrs = {}
    for line in head_lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    return status, hdrs, raw[sep + 4:]


_MISSING = object()


@contextlib.contextmanager
def patched(obj, **names):
    """临时替换模块属性（缺席属性用哨兵记录，退出时补删）——供 S10 与变异副本用。"""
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


@contextlib.contextmanager
def token_file(value):
    """临时把 ui_token 文件换成 value，退出时恢复 TOK0（S2c/S3d 用）。"""
    p = pathlib.Path(U.UI_TOKEN_PATH)
    p.write_text(value, encoding="utf-8")
    try:
        yield
    finally:
        p.write_text(TOK0, encoding="utf-8")


class Rec(object):
    """收集断言结果：立即按行打印（行首 PASS/FAIL），供回归计数与变异红名单。"""

    def __init__(self):
        self.items = []

    def __call__(self, name, ok, extra=""):
        line = ("PASS " if ok else "FAIL ") + name
        if extra and not ok:
            line += " | " + str(extra)[:240]
        print(line)
        self.items.append((name, bool(ok)))


def _guard(fn, rec, label):
    try:
        fn()
    except Exception as e:  # 崩了记整段红，不让一个段炸掉整个冒烟
        rec(label, False, "整段异常 %r" % e)


# ---------------- S1-S10 ----------------
def s1(mod, rec):
    """外链版页面：锁定态（不带 tk / 带错的 tk）。"""
    _ = mod.ui_token()
    for label, path in (("S1a", "/"), ("S1b", "/?tk=definitely-wrong-token")):
        st, hd, body = raw_get(mod, path)
        html = body.decode("utf-8", "replace")
        ok = (st == 200
              and hd.get("content-type") == "text/html; charset=utf-8"
              and hd.get("cache-control") == "no-cache, no-store, must-revalidate"
              and html.count("<script") == 1
              and '<script src="/ui-page.js?tk="></script>' in html
              and "__UITOKEN__" not in html
              and "function esc(" not in html
              and "const UI_TOKEN" not in html)
        rec(label + " 外链版锁定态：200、一处外链标签且 tk= 为空、无占位符无页面逻辑、头不变",
            ok, (st, hd.get("content-type"), html.count("<script")))


def s2(mod, rec):
    """外链版：带对令牌 → ?tk= 里是 URL 编码后的令牌；其余与锁定态只差一处。"""
    tok = mod.ui_token()
    st1, _h1, b1 = raw_get(mod, "/")
    st2, _h2, b2 = raw_get(mod, "/?tk=" + _q(tok))
    lock = b1.decode("utf-8", "replace")
    ok_html = b2.decode("utf-8", "replace")
    enc = _q(tok)
    rec("S2a 外链版对令牌：标签里是编码后的令牌", st2 == 200
        and ('<script src="/ui-page.js?tk=' + enc + '"></script>') in ok_html,
        (st2, ok_html[-200:]))
    rec("S2b 其余与锁定态逐字节相同（只差 ?tk= 那一处）",
        st1 == 200 and ok_html == lock.replace("/ui-page.js?tk=",
                                               "/ui-page.js?tk=" + enc),
        "len=%d/%d" % (len(ok_html), len(lock)))
    # 独立审查 R3：tk 带首尾空白——页面侧去空白后判对（与脚本端点同一规则，变异 M12 抓这里）
    st4, _h4, b4 = raw_get(mod, "/?tk=%20" + enc + "%20")
    rec("S2d tk 带首尾空白：页面侧去空白后判对、与不带空白时逐字节相同",
        st4 == 200 and b4 == b2, (st4, len(b4), len(b2)))
    # S2c：含非字母数字字符的令牌——外链版必须做 URL 编码（变异 M4 抓这里）
    try:
        with token_file(SPECIAL_TOK):
            st3, _h3, b3 = raw_get(mod, "/?tk=" + _q(SPECIAL_TOK))
            sp = b3.decode("utf-8", "replace")
            rec("S2c 特殊令牌：?tk= 落的是编码值而非原值",
                st3 == 200
                and ('?tk=' + _q(SPECIAL_TOK) + '"></script>') in sp
                and ('?tk=' + SPECIAL_TOK + '"></script>') not in sp,
                (st3, sp[-160:]))
    finally:
        pathlib.Path(mod.UI_TOKEN_PATH).write_text(TOK0, encoding="utf-8")


def s3(mod, rec):
    """脚本文件端点：正文＝文件内容把两处占位符换成编码后的令牌；头正确。"""
    tok = mod.ui_token()
    st, hd, body = raw_get(mod, "/ui-page.js?tk=" + _q(tok))
    txt = body.decode("utf-8", "replace")
    rec("S3a /ui-page.js?tk=<对>：200 且正文与「文件内容+编码令牌替换」逐字节相同、无占位符",
        st == 200
        and txt == JS_RAW.replace("__UITOKEN__", _q(tok))
        and "__UITOKEN__" not in txt,
        (st, len(txt), txt[:60]))
    rec("S3b Content-Type: application/javascript; charset=utf-8",
        hd.get("content-type") == "application/javascript; charset=utf-8",
        hd.get("content-type"))
    rec("S3c Cache-Control: no-cache, no-store, must-revalidate",
        hd.get("cache-control") == "no-cache, no-store, must-revalidate",
        hd.get("cache-control"))
    try:
        with token_file(SPECIAL_TOK):
            st2, _h2, b2 = raw_get(mod, "/ui-page.js?tk=" + _q(SPECIAL_TOK))
            txt2 = b2.decode("utf-8", "replace")
            rec("S3d 特殊令牌：替换值恰为编码一次的令牌（多编码一次即红）",
                st2 == 200 and txt2 == JS_RAW.replace("__UITOKEN__", _q(SPECIAL_TOK)),
                (st2, txt2[:60]))
    finally:
        pathlib.Path(mod.UI_TOKEN_PATH).write_text(TOK0, encoding="utf-8")


def s4(mod, rec):
    """脚本端点不带/带错 tk：两处占位符换成空串，其余逐字节同文件。"""
    for label, path in (("S4a", "/ui-page.js"), ("S4b", "/ui-page.js?tk=wrong")):
        st, hd, body = raw_get(mod, path)
        txt = body.decode("utf-8", "replace")
        rec(label + " /ui-page.js 锁定态：两处占位符换成空串、其余逐字节同文件",
            st == 200
            and txt == JS_RAW.replace("__UITOKEN__", "")
            and "__UITOKEN__" not in txt
            and hd.get("content-type") == "application/javascript; charset=utf-8",
            (st, txt[:60]))
    # 独立审查 R3：tk 带首尾空白——脚本端点也去空白后判对（变异 M11 抓这里）
    tok = mod.ui_token()
    st, _hd, body = raw_get(mod, "/ui-page.js?tk=%20" + _q(tok) + "%20")
    rec("S4c /ui-page.js tk 带首尾空白：去空白后判对、正文与不带空白时逐字节相同",
        st == 200 and body.decode("utf-8", "replace")
        == JS_RAW.replace("__UITOKEN__", _q(tok)), (st,))


def s5(mod, rec, base_dir=""):
    """整页内联版：--base 给基线 scripts 目录时逐字节对照；否则结构断言。
    独立审查（2026-12-19）之后：带基线时对原始响应字节比（响应侧不归一——
    行尾回归不许被归一吃掉）；结构分支断言响应里没有 \\r；另加特殊令牌态
    （内联分支必须落原始令牌、不得 URL 编码——变异 M9 抓这里）。"""
    tok = mod.ui_token()
    states = (("对令牌", "/?tk=" + _q(tok) + "&inline=1", tok),
              ("锁定态", "/?tk=wrong&inline=1", ""))
    base_page = None
    if base_dir:
        bsrc = (pathlib.Path(base_dir) / "qq_admin_ui.py").read_text(encoding="utf-8")
        bsrc = bsrc.replace("\r\n", "\n")
        m = re.search(r'PAGE = r"""(.*?)"""', bsrc, re.S)
        rec("S5x 基线 .py 里能取到 PAGE 原文", bool(m), base_dir)
        if not m:
            return
        base_page = m.group(1)
    for label, path, val in states:
        st, hd, body = raw_get(mod, path)
        if base_page is not None:
            expected = base_page.replace("__UITOKEN__", val).encode("utf-8")
            rec("S5-" + label + "（--base）内联版的原始响应字节与基线 PAGE 做同样令牌替换后逐字节相同",
                st == 200 and body == expected,
                (st, len(body), len(expected)))
        else:
            t = body.decode("utf-8", "replace")
            i = t.find("<script>")
            j = t.rfind("</script>")
            block = t[i + len("<script>"):j] if (0 <= i < j) else ""
            inner = block[1:] if block[:1] == "\n" else block
            rec("S5-" + label + " 结构：一个内联块、块内容＝文件内容（令牌已替换）、"
                "行尾是 LF（响应里没有 \\r）、以 </script></body></html> 收尾、不含外链标签",
                st == 200
                and "\r" not in t
                and t.count("</script>") == 1
                and "<script src=" not in t
                and t.endswith("</script></body></html>")
                and inner == JS_RAW.replace("__UITOKEN__", val),
                (st, t.count("\r"), t.count("</script>"), "<script src=" in t, len(inner)))
    # 特殊令牌态：内联分支落的是令牌文件里那份原始令牌（不 URL 编码）
    try:
        with token_file(SPECIAL_TOK):
            st, _hd, body = raw_get(mod, "/?tk=" + _q(SPECIAL_TOK) + "&inline=1")
            t = body.decode("utf-8", "replace")
            i = t.find("<script>")
            j = t.rfind("</script>")
            block = t[i + len("<script>"):j] if (0 <= i < j) else ""
            inner = block[1:] if block[:1] == "\n" else block
            want = JS_RAW.replace("__UITOKEN__", SPECIAL_TOK)
            if base_page is not None:
                exp_b = base_page.replace("__UITOKEN__", SPECIAL_TOK).encode("utf-8")
                rec("S5-特殊令牌（--base）内联版的原始响应字节与基线 PAGE 逐字节相同",
                    st == 200 and body == exp_b, (st, len(body), len(exp_b)))
            rec("S5-特殊令牌 内联块里是原始令牌（没有 URL 编码）、没有占位符、没有 \\r",
                st == 200 and inner == want
                and _q(SPECIAL_TOK) not in inner and "__UITOKEN__" not in t
                and "\r" not in t,
                (st, inner == want, _q(SPECIAL_TOK) in inner, "\r" in t))
    finally:
        pathlib.Path(mod.UI_TOKEN_PATH).write_text(TOK0, encoding="utf-8")


def s6(mod, rec, mcp_src=None):
    """面板：qq_mcp_server 取页请求行带 &inline=1；内联版含令牌、无占位符标记。"""
    src = mcp_src if mcp_src is not None else MCP_PATH.read_text(encoding="utf-8")
    pin = '/?tk=" + urllib.parse.quote(token, safe="") + "&inline=1'
    rec("S6a qq_mcp_server._fetch_panel 请求行钉字符串（带 &inline=1）", pin in src,
        src[:0] or "钉串未命中")
    st, _hd, body = raw_get(mod, "/?tk=" + _q(mod.ui_token()) + "&inline=1")
    t = body.decode("utf-8", "replace")
    try:
        import qq_mcp_server as M  # 自包含、无模块级副作用
        mark = M.PANEL_TOKEN_MARK
    except Exception:
        mark = "__UITOKEN__"
    rec("S6b 内联版含令牌、不含 PANEL_TOKEN_MARK（_read_panel 核验条件成立）",
        st == 200 and mod.ui_token() in t and mark not in t,
        (st, mod.ui_token() in t, mark in t))
    st2, _h2, b2 = raw_get(mod, "/?tk=wrong&inline=1")
    t2 = b2.decode("utf-8", "replace")
    rec("S6c 内联版锁定态不含令牌", st2 == 200 and mod.ui_token() not in t2,
        (st2, mod.ui_token() in t2))


def s7(mod, rec):
    """资源与打包：_page_js_path() 源码态定位；build-exe.bat 带整目录 add-data。"""
    fn = getattr(mod, "_page_js_path", None)
    want = str(JS_PATH)
    if not callable(fn):
        rec("S7a _page_js_path() 存在且指向 assets/ui-page.js", False,
            "没有 _page_js_path 函数")
    else:
        p = fn()
        rec("S7a _page_js_path() 存在且指向 assets/ui-page.js",
            os.path.abspath(p or "") == os.path.abspath(want) and os.path.isfile(p),
            (p, want))
    try:
        bat = BAT_PATH.read_text(encoding="utf-8", errors="replace")
        rec("S7b dev/build-exe.bat 含 assets 整目录 --add-data",
            '--add-data "%CD%\\plugins\\qq-bot\\assets;assets"' in bat, "钉串未命中")
    except OSError as e:
        rec("S7b dev/build-exe.bat 含 assets 整目录 --add-data", False, repr(e))


def s8(mod, rec):
    """静态：ui-page.js 两处占位符、cycleTheme 全局函数；ui_source 与真实源码只差一个标签。"""
    jsn = _ui_page.page_js()
    rec("S8a ui-page.js 里 __UITOKEN__ 恰好两处", jsn.count("__UITOKEN__") == 2,
        jsn.count("__UITOKEN__"))
    rec("S8b function cycleTheme( 有定义（HTML 的 onclick 依赖这个全局函数）",
        "function cycleTheme(" in jsn, "未找到")
    real = _ui_page.ui_source_real()
    single = _ui_page.ui_source()
    splice = "<script>\n" + jsn + "</script>"
    m_greedy = re.search(r"<script>(.*)</script>", single, re.S)
    m_lazy = re.search(r"<script>(.*?)</script>", single, re.S)
    rec("S8c 内联形态无外链标签残留；贪婪/非贪婪正则抠出的内联块都＝page_js()"
        "（含 <script> 后的换行，与搬移前形状一致）",
        TAG not in single
        and bool(m_greedy) and bool(m_lazy)
        and m_greedy.group(1) == "\n" + jsn and m_lazy.group(1) == "\n" + jsn,
        (TAG in single, bool(m_greedy), bool(m_lazy)))
    rec("S8d ui_source(...) 与真实源码只差那一个标签（互换回去逐字节相同）",
        single != real and real == single.replace(splice, TAG),
        "互换不一致")


def s9(mod, rec):
    """跨域：新路由调 _cors_apply()（源码钉 + 沙箱 Origin 实测与 / 一致）。
    源码钉读被测模块自己的文件（变异副本才测得到）。"""
    src = pathlib.Path(mod.__file__).read_text(encoding="utf-8").replace("\r\n", "\n")
    i_route = src.find('if u.path == "/ui-page.js":')
    i_auth = src.find("if not self._authed(u, q):")
    rec("S9a 新路由存在且排在鉴权类路由之前",
        i_route >= 0 and i_auth >= 0 and i_route < i_auth,
        (i_route, i_auth))
    rec("S9b 新路由经 _reply_bytes 出口（其内部统一调 _cors_apply()）",
        '_reply_bytes("application/javascript; charset=utf-8"' in src, "钉串未命中")
    origin = "zcode-sandbox://plugin-" + "ab12cd34" * 8
    try:
        C.save_app_config({"ui_allow_sandbox_cors": True})
        st, hd, _b = raw_get(mod, "/ui-page.js", headers={"Origin": origin})
        st2, hd2, _b2 = raw_get(mod, "/", headers={"Origin": origin})
        rec("S9c 带沙箱 Origin：/ui-page.js 与 / 的跨域头一致（ACAO+Vary 都有）",
            st == 200 and st2 == 200
            and hd.get("access-control-allow-origin") == origin
            and hd2.get("access-control-allow-origin") == origin
            and hd.get("vary") == "Origin" and hd2.get("vary") == "Origin",
            (st, st2, hd.get("access-control-allow-origin"),
             hd2.get("access-control-allow-origin")))
        st3, hd3, _b3 = raw_get(mod, "/ui-page.js")
        rec("S9d 不带 Origin：/ui-page.js 零跨域头",
            st3 == 200 and "access-control-allow-origin" not in hd3
            and "vary" not in hd3, (st3, sorted(hd3)))
    finally:
        C.save_app_config({"ui_allow_sandbox_cors": False})


def s10(mod, rec):
    """兜底：读脚本文件的函数打桩成空串 → 两条路都 500 JSON + UI_PAGE_JS_MISSING；外链版照常。"""
    buf = io.StringIO()
    with patched(mod, _page_js_text=lambda: ""):
        with contextlib.redirect_stdout(buf):
            st1, _h1, b1 = raw_get(mod, "/ui-page.js?tk=" + _q(mod.ui_token()))
            st2, _h2, b2 = raw_get(mod, "/?tk=" + _q(mod.ui_token()) + "&inline=1")
            st3, _h3, b3 = raw_get(mod, "/")
    want = {"ok": False, "error": "page script missing"}
    got1 = {}
    got2 = {}
    try:
        got1 = json.loads(b1.decode("utf-8", "replace"))
    except ValueError:
        pass
    try:
        got2 = json.loads(b2.decode("utf-8", "replace"))
    except ValueError:
        pass
    rec("S10a 脚本文件读不到：/ui-page.js 回 500 JSON page script missing",
        st1 == 500 and got1 == want, (st1, got1))
    rec("S10b 脚本文件读不到：内联版回 500 JSON（面板走「管理台没在运行」兜底）",
        st2 == 500 and got2 == want, (st2, got2))
    rec("S10c 两个 500 各记一行 UI_PAGE_JS_MISSING",
        buf.getvalue().count("UI_PAGE_JS_MISSING") == 2,
        buf.getvalue()[:120])
    rec("S10d 脚本缺失时外链版页面照常 200", st3 == 200, (st3,))


SECTIONS = (("S1", s1), ("S2", s2), ("S3", s3), ("S4", s4), ("S5", s5),
            ("S6", s6), ("S7", s7), ("S8", s8), ("S9", s9), ("S10", s10))


def run_all(mod, rec, base_dir="", mcp_src=None):
    def do(label, fn, **kw):
        def call():
            fn(mod, rec, **kw)
        _guard(call, rec, label)

    for label, fn in SECTIONS:
        if label == "S5":
            do(label, fn, base_dir=base_dir)
        elif label == "S6":
            do(label, fn, mcp_src=mcp_src)
        else:
            do(label, fn)


# ---------------- 变异（对临时副本做精确文本替换，不在仓库工作区改） ----------------
MUT_DIR = pathlib.Path(_TMP) / "mut"
ENDPOINT_REPL = ('            text = text.replace("__UITOKEN__",\n'
                 '                                urllib.parse.quote(\n'
                 '                                    token if str(q.get("tk") or "").strip() == token\n'
                 '                                    else "", safe=""))')
MUT = {
    "M1": {"file": "ui", "expect": ["S5"],
           "old": '            page = page.replace("__UITOKEN__", token if tk.strip() == token else "")',
           "new": '            pass  # MUT M1 内联分支不做令牌替换'},
    "M2": {"file": "ui", "expect": ["S3a", "S4a"],
           "old": ENDPOINT_REPL,
           "new": '            text = text  # MUT M2 脚本端点不替换占位符'},
    "M3": {"file": "ui", "expect": ["S3d"],
           "old": ENDPOINT_REPL,
           "new": ('            text = text.replace("__UITOKEN__",\n'
                   '                                urllib.parse.quote(urllib.parse.quote(\n'
                   '                                    token if str(q.get("tk") or "").strip() == token\n'
                   '                                    else "", safe=""), safe=""))  # MUT M3 多编码一次')},
    "M4": {"file": "ui", "expect": ["S2c"],
           "old": ('            page = PAGE.replace("__UITOKEN__",\n'
                   '                                urllib.parse.quote(\n'
                   '                                    token if tk.strip() == token else "", safe=""))'),
           "new": ('            page = PAGE.replace("__UITOKEN__",\n'
                   '                                token if tk.strip() == token else "")  # MUT M4 不做 URL 编码')},
    "M5": {"file": "mcp", "expect": ["S6a"],
           "old": 'conn.request("GET", "/?tk=" + urllib.parse.quote(token, safe="") + "&inline=1")',
           "new": 'conn.request("GET", "/?tk=" + urllib.parse.quote(token, safe=""))  # MUT M5 丢了 inline=1'},
    "M6": {"file": "ui", "expect": ["S10a", "S10b"],
           "old": '        return self._reply(500, {"ok": False, "error": "page script missing"})',
           "new": '        return self._reply(200, {"ok": True})  # MUT M6 缺文件不回 500'},
    "M7": {"file": "ui", "expect": ["S9b", "S9c"],
           "old": ('            return self._reply_bytes("application/javascript; charset=utf-8",\n'
                   '                                     text.encode("utf-8"),\n'
                   '                                     cache_control="no-cache, no-store, must-revalidate")'),
           "new": ('            self.send_response(200)\n'
                   '            self.send_header("Content-Type", "application/javascript; charset=utf-8")\n'
                   '            self.send_header("Content-Length", str(len(text.encode("utf-8"))))\n'
                   '            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")\n'
                   '            self.end_headers()\n'
                   '            self.wfile.write(text.encode("utf-8"))  # MUT M7 不调 _cors_apply\n'
                   '            return')},
    "M8": {"file": "ui", "expect": ["S3b"],
           "old": '_reply_bytes("application/javascript; charset=utf-8"',
           "new": '_reply_bytes("text/html; charset=utf-8"'},
    # 独立审查（2026-12-19）自选变异里逃逸的四个，钉成正式变异
    "M9": {"file": "ui", "expect": ["S5-特殊令牌"],
           "old": '            page = page.replace("__UITOKEN__", token if tk.strip() == token else "")',
           "new": ('            page = page.replace("__UITOKEN__", urllib.parse.quote(\n'
                   '                token if tk.strip() == token else "", safe=""))  # MUT M9 内联分支把令牌编码了')},
    "M10": {"file": "ui", "expect": ["S5-对令牌", "S5-锁定态"],
            "old": '_UI_PAGE_EOL = "\\r\\n" if "\\r\\n" in PAGE else "\\n"',
            "new": '_UI_PAGE_EOL = "\\r\\n"  # MUT M10 行尾写死'},
    "M11": {"file": "ui", "expect": ["S4c"],
            "old": '                                    token if str(q.get("tk") or "").strip() == token\n',
            "new": '                                    token if str(q.get("tk") or "") == token  # MUT M11 脚本端点不去空白\n'},
    "M12": {"file": "ui", "expect": ["S2d"],
            "old": '                                    token if tk.strip() == token else "", safe=""))',
            "new": '                                    token if tk == token else "", safe=""))  # MUT M12 页面侧不去空白'},
}


def load_admin(src_dir, tag):
    """从指定 scripts 目录 import 一份 qq_admin_ui（变异副本；数据目录沿用 _TMP）。"""
    name = "qq_admin_ui_wp36_" + tag
    spec = importlib.util.spec_from_file_location(name,
                                                  pathlib.Path(src_dir) / "qq_admin_ui.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def run_mutation(key, rec):
    """对临时副本应用变异 → 全量跑 S1-S10 → 断言预期名单变红。"""
    spec = MUT[key]
    src_path = (SCRIPTS / "qq_admin_ui.py") if spec["file"] == "ui" else MCP_PATH
    src = src_path.read_text(encoding="utf-8")
    n = src.count(spec["old"])
    if n != 1:
        rec("MUT-" + key, False, "锚点未唯一命中（出现 %d 次）" % n)
        return
    mutated = src.replace(spec["old"], spec["new"], 1)
    mcp_src = None
    mod = U
    if spec["file"] == "ui":
        # 变异副本按生产形状摆：<layout>/scripts/qq_admin_ui.py +
        # <layout>/assets/ui-page.js（_page_js_path 照源码态定位能找到）
        layout = MUT_DIR / ("layout_" + key)
        (layout / "scripts").mkdir(parents=True, exist_ok=True)
        (layout / "assets").mkdir(parents=True, exist_ok=True)
        (layout / "scripts" / "qq_admin_ui.py").write_text(mutated, encoding="utf-8")
        shutil.copyfile(JS_PATH, layout / "assets" / "ui-page.js")
        mod = load_admin(layout / "scripts", "mut" + key)
    else:
        mcp_src = mutated
    sub = Rec()
    run_all(mod, sub, mcp_src=mcp_src)
    reds = [name for name, ok in sub.items if not ok]
    missing = [e for e in spec["expect"]
               if not any(r.startswith(e) for r in reds)]
    extra = [r for r in reds
             if not any(r.startswith(e) for e in spec["expect"])]
    rec("MUT-" + key + " 被抓住（%s）" % (",".join(spec["expect"])),
        not missing,
        ("未抓住：%s" % missing) if missing else
        (("计划外变红：%s" % extra) if extra else ""))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="",
                    help="搬移前的 scripts 目录（含旧版 qq_admin_ui.py）；带上 S5 才做逐字节对照")
    ap.add_argument("--mutate", default="",
                    help="M1..M12：对临时副本应用单个变异并断言对应断言变红")
    args = ap.parse_args()

    rec = Rec()
    if args.mutate:
        if args.mutate not in MUT:
            print("FAIL 未知变异：%s" % args.mutate)
            sys.exit(2)
        run_mutation(args.mutate, rec)
    else:
        run_all(U, rec, base_dir=args.base)

    n_fail = sum(1 for _n, ok in rec.items if not ok)
    if n_fail:
        print("FAIL 汇总：失败 %d 项 / 共 %d 项" % (n_fail, len(rec.items)))
        sys.exit(1)
    print("PASS 汇总：全部 %d 项通过" % len(rec.items))


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
