# -*- coding: utf-8 -*-
"""管理台页头与启动画面应用图标冒烟（离线、隔离临时数据目录、跑完自删）。

覆盖（对应派单 F：管理台两处文字标志「Z/」改成 /app-icon.png）：
  a. GET /app-icon.png → 200、Content-Type: image/png、Cache-Control: no-store、
     正文与 plugins/qq-bot/assets/icon.png 逐字节相同（比 SHA256）；
  b. 不带令牌也能取到（公开静态资源），同期无令牌访问 /api/app-info 仍 401；
  c. GET / 页面源码：侧栏 .brand-mark 与启动画面 #splash .mark 均含
     <img src="/app-icon.png" ... onerror="this.style.display='none'">；
     不再有 content:"Z/" 与 <div class="mark">Z/</div>；
  d. 路径穿越与查询串：GET /app-icon.png/../x 不匹配该分支（无令牌 401、带令牌 404）；
     GET /app-icon.png?x=1 照常返回 200 图片；
  e. 文件缺失与回退定位：图标缺失回 404；源码路径缺图时回退 DATA_DIR/assets/app_icon.png，
     且只读不创建文件。

隔离方式：import 被测模块前把 QQBOT_DATA_DIR 指到 tempfile.mkdtemp()；跑完 finally 删除。
用法：PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8 python BOT_REPORTS/_smoke_ui_icon.py
"""
import contextlib
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
ICON_PNG = ROOT / "plugins" / "qq-bot" / "assets" / "icon.png"

sys.path.insert(0, str(SCRIPTS))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_TMP = tempfile.mkdtemp(prefix="qqbot_ui_icon_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
pathlib.Path(_TMP, "app_config.json").write_text(
    json.dumps({"owner_qq": "10086"}), encoding="utf-8")

import qq_admin_ui as U  # noqa: E402
import qq_common as C  # noqa: E402

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:200] if extra else ""))
    if not cond:
        fails.append(name)


def section(label):
    def deco(fn):
        def wrap():
            try:
                fn()
            except Exception as e:
                chk(label, False, repr(e))
        return wrap
    return deco


@contextlib.contextmanager
def patched(obj, **names):
    old = {k: getattr(obj, k) for k in names}
    for k, v in names.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


def raw_get(path, headers=None):
    """走真 UiHandler.do_GET（不打桩 _reply/_reply_bytes/_authed），从 wfile 解析真实 HTTP 响应。"""
    h = U.UiHandler.__new__(U.UiHandler)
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
    body = raw[sep + 4:]
    return status, hdrs, body


def sha256(b):
    return hashlib.sha256(b).hexdigest()


@section("a GET /app-icon.png 响应与字节一致")
def t_icon_ok():
    expected = ICON_PNG.read_bytes()
    exp_hash = sha256(expected)
    code, hdrs, body = raw_get("/app-icon.png")
    chk("a1 GET /app-icon.png 状态码 200", code == 200, code)
    chk("a2 Content-Type 为 image/png",
        hdrs.get("content-type") == "image/png", hdrs.get("content-type"))
    chk("a3 Cache-Control 为 no-store",
        hdrs.get("cache-control") == "no-store", hdrs.get("cache-control"))
    chk("a4 Content-Length 与正文长度一致",
        hdrs.get("content-length") == str(len(body)) and len(body) == len(expected),
        (hdrs.get("content-length"), len(body), len(expected)))
    chk("a5 正文与 assets/icon.png 逐字节相同（SHA256）",
        sha256(body) == exp_hash, (sha256(body)[:16], exp_hash[:16]))


@section("b 公开静态资源免令牌")
def t_no_token():
    # 先确保隔离目录下已初始化令牌文件，且请求不带任何令牌头或 ?tk=
    _ = U.ui_token()
    code_icon, hdrs_icon, body_icon = raw_get("/app-icon.png", headers={})
    code_api, _, _ = raw_get("/api/app-info", headers={})
    chk("b1 不带令牌 GET /app-icon.png → 200 image/png",
        code_icon == 200 and hdrs_icon.get("content-type") == "image/png"
        and len(body_icon) > 0,
        (code_icon, hdrs_icon.get("content-type"), len(body_icon)))
    chk("b2 对照：同样不带令牌 GET /api/app-info → 401（鉴权未绕过）",
        code_api == 401, code_api)


@section("c 页面源码断言")
def t_page_html():
    # WP-36 起页面脚本在 /ui-page.js：这一节取整页内联版（与搬移前的页面逐字节相同）
    code, hdrs, body = raw_get("/?inline=1")
    html = body.decode("utf-8", errors="replace")
    chk("c1 GET /?inline=1（整页内联版）→ 200 HTML",
        code == 200 and "text/html" in hdrs.get("content-type", ""),
        (code, hdrs.get("content-type")))
    chk("c2 侧栏 .brand-mark 内为 <img src=\"/app-icon.png\" 且带 onerror 隐藏",
        '<span class="brand-mark"><img src="/app-icon.png"' in html
        and 'onerror="this.style.display=\'none\'"' in html)
    chk("c3 启动画面 #splash .mark 内为 <img src=\"/app-icon.png\"",
        '<div id="splash"><div class="mark"><img src="/app-icon.png"' in html)
    chk("c4 不再包含 content:\"Z/\" 与 <div class=\"mark\">Z/</div>",
        'content:"Z/"' not in html and '<div class="mark">Z/</div>' not in html)
    chk("c5 CSS 保留 .brand-mark img 与 #splash .mark img 样式规则",
        ".brand-mark img{" in html and "#splash .mark img{" in html)
    chk("c6 <head> 包含页面图标 <link rel=\"icon\" type=\"image/png\" href=\"/app-icon.png\">",
        '<link rel="icon" type="image/png" href="/app-icon.png">' in html)
    m_about = re.search(r"async function vAbout\(\)\{.*?\n\}", html, re.S)
    about_src = m_about.group(0) if m_about else ""
    chk("c7 关于页 vAbout() 的 .brand-mark 含 <img src=\"/app-icon.png\" 且无 font-size:22px",
        bool(about_src)
        and 'class="brand-mark"' in about_src
        and '<img src="/app-icon.png"' in about_src
        and 'font-size:22px' not in about_src)
    empty_bm = re.search(r'<[^>]*class="brand-mark"[^>]*>\s*</', html)
    chk("c8 全页面源码不存在空的 .brand-mark 或 <div class=\"mark\">Z/</div>",
        '<span class="brand-mark"></span>' not in html
        and empty_bm is None
        and '<div class="mark">Z/</div>' not in html,
        empty_bm.group(0) if empty_bm else "")


@section("d 路径穿越与查询串")
def t_traversal_and_query():
    expected_hash = sha256(ICON_PNG.read_bytes())
    # 无令牌访问穿越路径：不进 /app-icon.png 分支 → 落入鉴权返回 401
    c_noauth, h_noauth, _ = raw_get("/app-icon.png/../x")
    chk("d1 无令牌 GET /app-icon.png/../x 不进图标分支（401 且非 image/png）",
        c_noauth == 401 and h_noauth.get("content-type") != "image/png",
        (c_noauth, h_noauth.get("content-type")))
    # 带合法令牌访问穿越路径：仍不进图标分支 → 落入末尾 404
    tok = U.ui_token()
    c_auth, h_auth, _ = raw_get("/app-icon.png/../x", headers={"X-UI-Token": tok})
    chk("d2 带令牌 GET /app-icon.png/../x 不进图标分支（404 且非 image/png）",
        c_auth == 404 and h_auth.get("content-type") != "image/png",
        (c_auth, h_auth.get("content-type")))
    # 带查询串：u.path 仍为 /app-icon.png，照常返回图片
    c_q, h_q, b_q = raw_get("/app-icon.png?x=1")
    chk("d3 GET /app-icon.png?x=1 照常返回 200 image/png（SHA256 相同）",
        c_q == 200 and h_q.get("content-type") == "image/png"
        and h_q.get("cache-control") == "no-store"
        and sha256(b_q) == expected_hash,
        (c_q, h_q.get("content-type"), h_q.get("cache-control")))


@section("e 文件缺失与回退定位")
def t_fallback_and_404():
    empty_scripts = os.path.join(_TMP, "fake_plugin", "scripts")
    os.makedirs(empty_scripts, exist_ok=True)
    with patched(C, SCRIPTS_DIR=empty_scripts):
        p_missing = U._app_icon_png()
        chk("e1 两处皆缺时 _app_icon_png() 返回空串且不建目录",
            p_missing == "" and not os.path.exists(os.path.join(_TMP, "assets")),
            p_missing)
        code404, hdr404, _ = raw_get("/app-icon.png")
        chk("e2 图标缺失时 GET /app-icon.png 返回 404",
            code404 == 404 and hdr404.get("content-type") != "image/png",
            (code404, hdr404.get("content-type")))

        # 放入回退图 DATA_DIR/assets/app_icon.png
        fb_dir = pathlib.Path(_TMP) / "assets"
        fb_dir.mkdir(parents=True, exist_ok=True)
        fb_bytes = b"\x89PNG\r\n\x1a\nFAKEFALLBACK"
        fb_file = fb_dir / "app_icon.png"
        fb_file.write_bytes(fb_bytes)
        p_fb = U._app_icon_png()
        chk("e3 回退命中 DATA_DIR/assets/app_icon.png",
            os.path.abspath(p_fb) == os.path.abspath(str(fb_file)), p_fb)
        c_fb, h_fb, b_fb = raw_get("/app-icon.png")
        chk("e4 回退命中时 GET /app-icon.png 返回回退图字节与 no-store",
            c_fb == 200 and h_fb.get("content-type") == "image/png"
            and h_fb.get("cache-control") == "no-store" and b_fb == fb_bytes,
            (c_fb, h_fb.get("content-type"), h_fb.get("cache-control"), len(b_fb)))


def main():
    try:
        t_icon_ok()
        t_no_token()
        t_page_html()
        t_traversal_and_query()
        t_fallback_and_404()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    if fails:
        print("FAIL 汇总：失败 %d 项" % len(fails))
        sys.exit(1)
    print("PASS 汇总：全部通过")
    sys.exit(0)


if __name__ == "__main__":
    main()
