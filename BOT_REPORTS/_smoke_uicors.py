# -*- coding: utf-8 -*-
"""_smoke_uicors.py — 管理台「允许 ZCode 侧栏面板调用」跨域支持冒烟。

隔离：QQBOT_DATA_DIR 指向 tempfile.mkdtemp()（import 被测模块之前），在
临时端口起一个真管理台实例（ThreadingHTTPServer + UiHandler，只监听
127.0.0.1，绝不碰生产端口 39765）；令牌用 ui_token() 本地生成，不打印。
跑完停服务、核对端口无人监听、删临时目录。

覆盖（对应侧栏嵌入第二单·甲；2026-12-01 起开关默认开，关态用例先显式存 False）：
  1 开关关（显式存 False）：OPTIONS /api/... 404 且无任何 Access-Control-* 头；
    普通请求（带合法沙箱 Origin）无跨域头。
  2 开关开：合法 Origin 的预检 204、四个头齐全、不带 Allow-Credentials；
    实际请求（带正确令牌）200 且带 ACAO=该 Origin 与 Vary: Origin；
    不带令牌的实际请求 401 且同样带跨域头（_reply 出口）；页面出口（_html）
    与字节出口（_reply_bytes）也带。
  3 开关开但 Origin 不对（http / https / null / shell 壳 / 非十六进制 / 空）：
    预检 404、实际请求零跨域头。
  4 开关开、请求不带 Origin（桌面应用窗口的直接访问）：响应与开关关时
    逐字节一致（仅归一化 Date 头）。
  5 设置读存：键在 qq_common.DEFAULT_CONFIG 登记（默认 True：缺键读出开）；
    显式存 False 读回关；手写进 app_config.json 管理台读得到；走管理台保存
    接口改它，落盘再回读一致；「只认布尔 true」——手写 1 / "true" 不算开。
  6 来源判定细节：大写十六进制、空 plugin-、带路径/端口、无 Origin 头等。

用法：PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8 python BOT_REPORTS/_smoke_uicors.py
"""
import http.client
import json
import os
import pathlib
import re
import shutil
import socket
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

_TMP = tempfile.mkdtemp(prefix="qqbot_uicors_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_admin_ui as U  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_common as C    # noqa: E402

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra)[:220] if extra else ""))
    if not cond:
        fails.append(name)


ORIGIN_OK = "zcode-sandbox://plugin-" + "ab12cd34" * 8   # plugin- + 64 位十六进制
ORIGIN_UPPER = "zcode-sandbox://plugin-" + "AB12CD34" * 8
ORIGIN_BAD = [
    "http://evil.example",
    "https://zcode-sandbox",
    "null",
    "zcode-sandbox://shell-abc",
    "zcode-sandbox://plugin-zz",        # 非十六进制
    "",                                 # 空串
]
PROD_PORT = 39765

srv = ThreadingHTTPServer(("127.0.0.1", 0), U.UiHandler)
srv.daemon_threads = True
PORT = srv.server_address[1]
_worker = threading.Thread(target=srv.serve_forever, daemon=True)


def req(method, path, headers=None, body=None):
    """对临时实例发一个请求，回 (status, {小写头名: 值}, 响应体 bytes)。"""
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        data = r.read()
        hdrs = {}
        for k, v in r.getheaders():
            hdrs.setdefault(k.lower(), v)
        return r.status, hdrs, data
    finally:
        conn.close()


def raw_get(path, token, origin=None):
    """裸 socket 发 GET，回完整原始响应 bytes（Date 头归一化成 Date: X）。"""
    s = socket.create_connection(("127.0.0.1", PORT), timeout=10)
    try:
        lines = ["GET %s HTTP/1.1" % path, "Host: 127.0.0.1:%d" % PORT,
                 "X-UI-Token: %s" % token, "Connection: close"]
        if origin is not None:
            lines.append("Origin: %s" % origin)
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
        buf = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return re.sub(rb"Date: [^\r\n]*", b"Date: X", buf)
    finally:
        s.close()


def cors_keys(hdrs):
    return sorted(k for k in hdrs if k.startswith("access-control-"))


def t_switch_off(tok):
    chk("1a 实例起在临时端口且不碰生产端口", 1024 <= PORT <= 65535 and PORT != PROD_PORT, PORT)
    # 2026-12-01 起默认开：关态用例先显式存 False，其余检查不变
    C.save_app_config({"ui_allow_sandbox_cors": False})
    st, h, _ = req("OPTIONS", "/api/daemon-status",
                   {"Origin": ORIGIN_OK,
                    "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": "x-ui-token"})
    chk("1b 开关关：预检 OPTIONS 回 404", st == 404, st)
    chk("1c 开关关：预检响应无任何 Access-Control-* 头", cors_keys(h) == [], sorted(h))
    st, h, _ = req("GET", "/api/app-config", {"Origin": ORIGIN_OK, "X-UI-Token": tok})
    chk("1d 开关关：普通请求 200 且无跨域头（连 Vary 都不加）",
        st == 200 and "access-control-allow-origin" not in h and "vary" not in h,
        (st, cors_keys(h)))
    st, h, _ = req("GET", "/", {"Origin": ORIGIN_OK})
    chk("1e 开关关：页面请求同样零跨域头", st == 200 and cors_keys(h) == [], (st, cors_keys(h)))


def t_preflight(tok):
    st, h, body = req("OPTIONS", "/api/daemon-status",
                      {"Origin": ORIGIN_OK,
                       "Access-Control-Request-Method": "GET",
                       "Access-Control-Request-Headers": "x-ui-token"})
    chk("2a 开关开：合法沙箱 Origin 预检回 204", st == 204, st)
    chk("2b 预检四个头齐全且值正确",
        h.get("access-control-allow-origin") == ORIGIN_OK
        and h.get("access-control-allow-methods") == "GET, POST, OPTIONS"
        and h.get("access-control-allow-headers") == "Content-Type, X-UI-Token"
        and h.get("access-control-max-age") == "600", {k: h.get(k) for k in sorted(h)})
    chk("2c 预检不带 Access-Control-Allow-Credentials",
        "access-control-allow-credentials" not in h, sorted(h))
    chk("2d 预检无响应体", body == b"", body[:60])
    chk("2e 预检不鉴权（没带令牌也放行）", True)
    st, h, _ = req("OPTIONS", "/api/app-config", {"Origin": ORIGIN_OK})
    chk("2f 任意路径的预检同样 204（预检不看具体路由）", st == 204, st)


def t_actual(tok):
    st, h, _ = req("GET", "/api/app-config", {"Origin": ORIGIN_OK, "X-UI-Token": tok})
    chk("2g 实际请求 200 且 ACAO=该 Origin、Vary: Origin",
        st == 200 and h.get("access-control-allow-origin") == ORIGIN_OK
        and h.get("vary") == "Origin", (st, h.get("access-control-allow-origin"), h.get("vary")))
    st, h, _ = req("GET", "/api/app-config", {"Origin": ORIGIN_OK})
    chk("2h 不带令牌的实际请求 401 且同样带跨域头（错误路径也带）",
        st == 401 and h.get("access-control-allow-origin") == ORIGIN_OK
        and h.get("vary") == "Origin", (st, cors_keys(h)))
    st, h, _ = req("GET", "/?tk=wrong-token", {"Origin": ORIGIN_OK})
    chk("2i 页面出口（_html）：跨域头在、页面 200", st == 200
        and h.get("access-control-allow-origin") == ORIGIN_OK, (st, cors_keys(h)))


def t_reply_bytes_exit(tok):
    # _reply_bytes 出口：直调处理器（本进程内），核对它发的头
    origin = ORIGIN_OK
    h = U.UiHandler.__new__(U.UiHandler)
    h.headers = {"Origin": origin, "X-UI-Token": tok}
    out = {"status": None, "headers": [], "ended": False}

    def send_response(code):
        out["status"] = code

    def send_header(k, v):
        out["headers"].append((k.lower(), v))

    def end_headers():
        out["ended"] = True

    h.send_response = send_response
    h.send_header = send_header
    h.end_headers = end_headers
    h.wfile = type("W", (), {"write": staticmethod(lambda b: None)})()
    try:
        h._reply_bytes("image/png", b"\x89PNG-fake")
        ok = (out["status"] == 200
              and ("access-control-allow-origin", origin) in out["headers"]
              and ("vary", "Origin") in out["headers"])
        chk("2j 字节出口（_reply_bytes）：带 ACAO 与 Vary", ok, out["headers"])
    except Exception as e:  # pragma: no cover
        chk("2j 字节出口（_reply_bytes）：带 ACAO 与 Vary", False, repr(e))


def t_bad_origins(tok):
    ok = True
    for o in ORIGIN_BAD:
        st, h, _ = req("OPTIONS", "/api/daemon-status",
                       {"Origin": o,
                        "Access-Control-Request-Method": "GET"})
        if st != 404 or cors_keys(h):
            chk("3a 预检应 404 且零跨域头：%r" % o, False, (st, cors_keys(h)))
            ok = False
            break
    if ok:
        chk("3a 开关开、Origin 不对（http/https/null/shell/非十六进制/空）：预检全 404 且零跨域头", True)
    ok = True
    for o in ORIGIN_BAD:
        st, h, _ = req("GET", "/api/app-config", {"Origin": o, "X-UI-Token": tok})
        if st != 200 or "access-control-allow-origin" in h or "vary" in h:
            chk("3b 实际请求应零跨域头：%r" % o, False, (st, cors_keys(h)))
            ok = False
            break
    if ok:
        chk("3b 开关开、Origin 不对：实际请求全部零跨域头", True)


def t_no_origin_byte_identical(tok):
    # 不带 Origin：开关开与开关关逐字节一致（响应体不能依赖开关 → 用 apikey-status）
    C.save_app_config({"ui_allow_sandbox_cors": False})
    raw_off = raw_get("/api/apikey-status", tok)
    C.save_app_config({"ui_allow_sandbox_cors": True})
    raw_on = raw_get("/api/apikey-status", tok)
    chk("4a 开关开、不带 Origin：响应与开关关逐字节一致（仅 Date 归一化）",
        raw_off == raw_on, (len(raw_off), len(raw_on)))
    raw_ref = raw_get("/api/apikey-status", tok, ORIGIN_OK)
    chk("4b 对照组：带合法 Origin 时确实多了跨域头（说明 4a 的比较有牙齿）",
        raw_ref != raw_on and b"access-control-allow-origin" in raw_ref.lower(),
        len(raw_ref))


def t_settings_read_save(tok):
    # 新默认（2026-12-01 起）：app_config.json 缺键 → 读出 True（默认开，
    # 没显式配过这个键的安装升级后直接允许；跨域仍只放行沙箱来源）
    cfg_path = pathlib.Path(_TMP) / "app_config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg.pop("ui_allow_sandbox_cors", None)
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    st, h, body = req("GET", "/api/app-config", {"X-UI-Token": tok})
    chk("5a 缺键读出新默认 True（默认开）",
        st == 200 and json.loads(body).get("ui_allow_sandbox_cors") is True,
        json.loads(body).get("ui_allow_sandbox_cors"))
    chk("5b 键在 qq_common.DEFAULT_CONFIG 里且默认 True",
        "ui_allow_sandbox_cors" in C.DEFAULT_CONFIG
        and C.DEFAULT_CONFIG.get("ui_allow_sandbox_cors") is True,
        C.DEFAULT_CONFIG.get("ui_allow_sandbox_cors"))
    # 显式关：存 False 读回 False（原 5a 的关态断言保留）
    C.save_app_config({"ui_allow_sandbox_cors": False})
    st, h, body = req("GET", "/api/app-config", {"X-UI-Token": tok})
    chk("5a-2 显式存 False 读回 False",
        st == 200 and json.loads(body).get("ui_allow_sandbox_cors") is False,
        json.loads(body).get("ui_allow_sandbox_cors"))

    # 手写进 app_config.json → 管理台读得到（读登记）
    cfg_path = pathlib.Path(_TMP) / "app_config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["ui_allow_sandbox_cors"] = True
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    st, h, body = req("GET", "/api/app-config", {"X-UI-Token": tok})
    chk("5c 手写进 app_config.json 的键管理台读得到",
        st == 200 and json.loads(body).get("ui_allow_sandbox_cors") is True, "")

    # 走管理台保存接口改它 → 落盘再回读一致
    st, h, _ = req("POST", "/api/app-config", {"X-UI-Token": tok,
                                               "Content-Type": "application/json"},
                   body=json.dumps({"ui_allow_sandbox_cors": False}).encode("utf-8"))
    disk = json.loads(cfg_path.read_text(encoding="utf-8"))
    chk("5d 保存接口写 False：落盘与回读一致",
        st == 200 and disk.get("ui_allow_sandbox_cors") is False, (st, disk.get("ui_allow_sandbox_cors")))
    st, h, _ = req("POST", "/api/app-config", {"X-UI-Token": tok,
                                               "Content-Type": "application/json"},
                   body=json.dumps({"ui_allow_sandbox_cors": True}).encode("utf-8"))
    disk = json.loads(cfg_path.read_text(encoding="utf-8"))
    chk("5e 保存接口写 True：落盘与回读一致",
        st == 200 and disk.get("ui_allow_sandbox_cors") is True, (st, disk.get("ui_allow_sandbox_cors")))


def t_bool_true_only():
    h = U.UiHandler.__new__(U.UiHandler)
    h.headers = {"Origin": ORIGIN_OK}
    C.save_app_config({"ui_allow_sandbox_cors": True})
    chk("6a 开关开 + 合法 Origin：判定放行（回该 Origin）",
        h._cors_origin() == ORIGIN_OK, h._cors_origin())
    C.save_app_config({"ui_allow_sandbox_cors": False})
    chk("6b 开关关：合法 Origin 也不放行", h._cors_origin() is None, h._cors_origin())
    C.save_app_config({"ui_allow_sandbox_cors": True})
    # 手写的 1 / "true" 不算开（只认布尔 true）
    cfg_path = pathlib.Path(_TMP) / "app_config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    for v in (1, "true"):
        cfg["ui_allow_sandbox_cors"] = v
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        chk("6c 手写 %r 不算开（只认布尔 true）" % v, h._cors_origin() is None,
            h._cors_origin())
    cfg["ui_allow_sandbox_cors"] = True
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    # 来源形态细节
    cases = [
        (ORIGIN_OK, ORIGIN_OK),
        (ORIGIN_UPPER, ORIGIN_UPPER),                      # 大写十六进制也算
        ("zcode-sandbox://plugin-" + "0" * 64, "zcode-sandbox://plugin-" + "0" * 64),
        ("zcode-sandbox://plugin-", None),                  # 空尾
        ("zcode-sandbox://plugin-abc/path", None),          # 带路径
        ("zcode-sandbox://plugin-abc:443", None),           # 带端口
        ("zcode-sandbox://plugin-abc@x", None),             # userinfo
        ("zcode-sandbox://shell-abc", None),                # 壳来源
        ("ZCODE-SANDBOX://plugin-ab12cd34", None),          # scheme 前缀大写不放行（浏览器发出去的恒为小写）
        ("Zcode-Sandbox://plugin-ab12cd34", None),
        ("app://plugin-ab12cd34", None),
    ]
    ok = True
    for origin, want in cases:
        h.headers = {"Origin": origin}
        got = h._cors_origin()
        if got != want:
            chk("6d 来源判定 %s" % origin, False, "got %r want %r" % (got, want))
            ok = False
            break
    if ok:
        chk("6d 来源判定：大写十六进制放行；空尾/路径/端口/userinfo/shell/异 scheme 全拒", True)
    h.headers = {}
    chk("6e 没带 Origin 头：判 None（零跨域头）", h._cors_origin() is None, "")


def t_page_static():
    import re as _re
    import _ui_page  # WP-36：单文件形态（设置页文案在页面脚本里）
    src = _ui_page.ui_source(str(SCRIPTS))
    script = _re.search(r"<script>(.*?)</script>", src, _re.S).group(1)
    chk("7a 设置页有该开关复选框（标题+说明+saveKVLoad 通道）",
        "允许 ZCode 侧栏面板调用" in script
        and "ZCode 插件面板里的这份控制台可以调用管理台接口" in script
        and "默认开启；不需要侧栏面板时可以在这里关掉" in script
        and "{ui_allow_sandbox_cors:this.checked?1:0}" in script, "")
    chk("7b 服务端只在三个出口与 do_OPTIONS 加跨域头（无散落的 Access-Control 发送点）",
        src.count('send_header("Access-Control-Allow-Origin"') == 2
        and src.count("self._cors_apply()") == 3, "")
    # 该复选框实际住在「安全与隐私」标签页（['safe','安全与隐私',…]）；钉住两份
    # README 里给用户的路径写的是实际页名，旧写法（设置 → 安全 / Security）绝迹
    zh = (ROOT / "README.md").read_text(encoding="utf-8")
    en = (ROOT / "README_EN.md").read_text(encoding="utf-8")
    chk("7c 两份 README 的设置路径写实际标签页名（安全与隐私 / Security & privacy）",
        "设置 → 安全与隐私" in zh and "设置 → 安全 里" not in zh
        and "Settings → Security & privacy" in en
        and "Settings → Security in" not in en, "")


def main():
    _worker.start()
    tok = U.ui_token()
    try:
        chk("0 隔离生效：数据目录在临时目录、令牌只在内存/临时目录",
            str(pathlib.Path(U.DATA_DIR).resolve()).startswith(
                str(pathlib.Path(_TMP).resolve())) and len(tok) >= 24, U.DATA_DIR)
        t_switch_off(tok)
        t_no_origin_byte_identical(tok)   # 先在关态取基线
        C.save_app_config({"ui_allow_sandbox_cors": True})
        t_preflight(tok)
        t_actual(tok)
        t_reply_bytes_exit(tok)
        t_bad_origins(tok)
        t_settings_read_save(tok)
        C.save_app_config({"ui_allow_sandbox_cors": True})
        t_bool_true_only()
        t_page_static()
    finally:
        srv.shutdown()
        srv.server_close()
        gone = False
        try:
            s = socket.create_connection(("127.0.0.1", PORT), timeout=2)
            s.close()
        except OSError:
            gone = True
        print("端口 %d 关闭核对：%s" % (PORT, "无人监听" if gone else "仍有人监听！"))
        shutil.rmtree(_TMP, ignore_errors=True)
    print()
    print("失败 %d 项" % len(fails) if fails else "全部通过")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
