# -*- coding: utf-8 -*-
"""冒烟：qq_mcp_server 插件侧栏面板（ui.surfaces → resources）离线回归。
覆盖：initialize 协议版本回显与 capabilities.resources、tools/list 逐字节
一致（内嵌固定字符串：旧 12 工具字节不动 + 2026-12-10 追加的 qq_pause）、
resources/list 与插件清单一致、
resources/read 全部出口（正常页 / 机器人没运行 / 配置或令牌缺失 / 跨域没开
404·501·超时 / 令牌不对锁定页）、令牌只出现在服务端替换位。
隔离：QQBOT_DATA_DIR 指临时目录（import 前设置）；假管理台是只起在
127.0.0.1 临时端口的最小 HTTP 服务；不联网、不连真实端口（39763/4/5）；
假令牌运行时生成，只写进临时目录的隔离文件，不打印、测完删目录。"""
import http.client
import http.server
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(BASE, "plugins", "qq-bot", "scripts")
TMP = tempfile.mkdtemp(prefix="smoke_panel_")
OLD_DATA_DIR_ENV = os.environ.get("QQBOT_DATA_DIR")
# 必须 import 前设置：qq_mcp_server 在 import 时读它
os.environ["QQBOT_DATA_DIR"] = TMP
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_mcp_server as S   # noqa: E402
S.DATA_DIR = TMP            # 双保险：模块属性也指向临时目录

TOK = uuid.uuid4().hex + uuid.uuid4().hex      # 假令牌 64 hex（仿沙箱 host 形态）
TOK2 = uuid.uuid4().hex + uuid.uuid4().hex     # 另一把假令牌（锁定态用例）
fails = []
passed = 0


def chk(name, cond):
    global passed
    print(("PASS " if cond else "FAIL ") + name)
    if cond:
        passed += 1
    else:
        fails.append(name)


def set_app_cfg(cfg):
    Path(os.path.join(TMP, "app_config.json")).write_text(
        json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


def set_ui_token(tok):
    Path(os.path.join(TMP, "ui_token")).write_text(tok, encoding="utf-8")


def del_data_file(name):
    try:
        os.remove(os.path.join(TMP, name))
    except OSError:
        pass


def rpc(method, params=None):
    req = {"jsonrpc": "2.0", "id": 9, "method": method}
    if params is not None:
        req["params"] = params
    return S.handle(req)


def read_panel(uri=S.PANEL_URI):
    return rpc("resources/read", {"uri": uri})


# 旧版（改动前）qq_mcp_server 的 tools/list 输出固定串：由 git HEAD 版本驱动
# 导出（json.dumps(ensure_ascii=False)）。钉住：原有 12 个工具一个字节不许动；
# 2026-12-10 A-6 在末尾追加第 13 个工具 qq_pause（串已同步）。
PINNED_TOOLS_LIST = '''{"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "qq_status", "description": "查看 QQ 机器人运行状态（daemon/agent/登录/统计）", "inputSchema": {"type": "object", "properties": {}}}, {"name": "qq_logs", "description": "看机器人运行日志（最近 n 条，默认40）", "inputSchema": {"type": "object", "properties": {"n": {"type": "number", "description": "条数 5-200"}}}}, {"name": "qq_send", "description": "让机器人发一条 QQ 消息（群或私聊）；ok=true 只表示已入队；delivered=true 才表示已发出", "inputSchema": {"type": "object", "required": ["chat_type", "chat_id", "text"], "properties": {"chat_type": {"type": "string", "enum": ["group", "private"]}, "chat_id": {"type": "string", "description": "群号或QQ号"}, "text": {"type": "string"}}}}, {"name": "qq_notify", "description": "向机器人主人 QQ 发一条通知（长任务完成/重要事件）", "inputSchema": {"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}}}, {"name": "qq_inject", "description": "注入测试消息（不经过真实 QQ，调试人设/触发用）", "inputSchema": {"type": "object", "required": ["chat_type", "chat_id", "text"], "properties": {"chat_type": {"type": "string", "enum": ["group", "private"]}, "chat_id": {"type": "string"}, "user_id": {"type": "number", "description": "发送者QQ（默认主人）"}, "name": {"type": "string", "description": "发送者昵称"}, "text": {"type": "string"}}}}, {"name": "qq_config_get", "description": "读机器人回复配置（kind=app 读应用配置）", "inputSchema": {"type": "object", "properties": {"kind": {"type": "string", "enum": ["reply", "app"]}}}}, {"name": "qq_config_set", "description": "改机器人回复配置单项（key/value）", "inputSchema": {"type": "object", "required": ["key", "value"], "properties": {"key": {"type": "string"}, "value": {}}}}, {"name": "qq_memory_add", "description": "给机器人加一条长期记忆", "inputSchema": {"type": "object", "required": ["scope", "id", "text"], "properties": {"scope": {"type": "string", "enum": ["group", "contact"]}, "id": {"type": "string"}, "text": {"type": "string"}}}}, {"name": "qq_persona_list", "description": "列出机器人的人设与当前激活项", "inputSchema": {"type": "object", "properties": {}}}, {"name": "qq_persona_switch", "description": "切换机器人人设", "inputSchema": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}}, {"name": "qq_task_done", "description": "回执 ZCode 收件箱任务完成（结果会自动转发主人QQ）；不传 task_file 自动取最早待办", "inputSchema": {"type": "object", "properties": {"task_file": {"type": "string", "description": "zcode-tasks 里的文件名"}, "result": {"type": "string", "description": "结果说明/成果摘要"}}}}, {"name": "qq_sticker_add", "description": "把本地图片入库为机器人表情包（_zcode 池，自动生成描述）", "inputSchema": {"type": "object", "required": ["path"], "properties": {"path": {"type": "string", "description": "图片绝对路径"}, "desc": {"type": "string", "description": "可选备注（视觉描述会自动补）"}}}}, {"name": "qq_pause", "description": "暂停或恢复机器人的回复（暂停后群聊和私聊都不回；恢复要用本工具或管理台的暂停按钮，聊天里说「恢复」不管用）", "inputSchema": {"type": "object", "properties": {"action": {"type": "string", "enum": ["pause", "resume", "toggle"], "description": "pause=暂停 resume=恢复 toggle=按当前状态取反（缺省）"}}}}]}}'''

# 假管理台页面：占位符 3 处（属性 / 文本 / 脚本字符串），结构仿真页面头部
FAKE_PAGE = """<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<title>fake console</title></head>
<body>
<div id="app" data-tk="__UITOKEN__">__UITOKEN__</div>
<script>var tk='__UITOKEN__';</script>
</body></html>
"""


class _FakeAdmin(http.server.BaseHTTPRequestHandler):
    """最小假管理台：GET /?tk= 按令牌对错替换占位符；OPTIONS 按 state["cors"]
    回 204（开关开）/ 404（开关关）/ 501（旧版无 OPTIONS）/ 超时（睡 4 秒
    > 客户端 3 秒超时）。记录每次请求的方法、路径与头，供断言令牌去向。"""
    state = {"token": "", "cors": "on"}
    hits = []

    def log_message(self, *a):
        pass

    def _record(self, extra=None):
        row = {"method": self.command, "path": self.path,
               "x_ui_token": self.headers.get("X-UI-Token"),
               "origin": self.headers.get("Origin"),
               "acrm": self.headers.get("Access-Control-Request-Method"),
               "acrh": self.headers.get("Access-Control-Request-Headers")}
        if extra:
            row.update(extra)
        _FakeAdmin.hits.append(row)

    def do_GET(self):
        self._record()
        path = urllib.parse.urlsplit(self.path).path
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        got = (q.get("tk") or [""])[0]
        tk = _FakeAdmin.state["token"] if got.strip() == _FakeAdmin.state["token"] else ""
        body = FAKE_PAGE.replace("__UITOKEN__", tk).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        mode = _FakeAdmin.state["cors"]
        self._record({"mode": mode})
        if mode == "timeout":
            time.sleep(4.0)   # 客户端 3 秒超时 → 按没打开处理
        if mode == "on":
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin",
                             str(self.headers.get("Origin") or ""))
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-UI-Token")
            self.send_header("Access-Control-Max-Age", "600")
            self.end_headers()
            return
        if mode == "404":
            body = b'{"ok": false, "error": "not found"}'
            self.send_response(404)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b"Unsupported method (OPTIONS)"   # 501：旧版管理台没有 do_OPTIONS
        self.send_response(501)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def fetch_raw_page(port, token):
    """测试自己向假管理台取一次原始页（服务端已替换占位符），供逐字节比对。"""
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=5)
    try:
        conn.request("GET", "/?tk=" + urllib.parse.quote(token, safe=""))
        resp = conn.getresponse()
        return resp.read().decode("utf-8")
    finally:
        conn.close()


# ============ A. initialize ============
r = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
chk("A1 协议版本回显客户端的日期形版本", r["result"]["protocolVersion"] == "2025-06-18")
r = rpc("initialize", {"protocolVersion": "not-a-date"})
chk("A2 非日期形版本 → 固定 2025-11-25", r["result"]["protocolVersion"] == "2025-11-25")
r = rpc("initialize")
chk("A3 不带 protocolVersion → 固定 2025-11-25", r["result"]["protocolVersion"] == "2025-11-25")
caps = r["result"]["capabilities"]
chk("A4 capabilities 声明 resources 且保留 tools",
    "resources" in caps and "tools" in caps)

# ============ B. tools/list 与改动前逐字节一致 ============
# 固定串由旧版以 id=1 驱动导出，这里也用 id=1 发请求，整帧逐字节比对。
# 2026-12-10 A-6 起新增第 13 个工具 qq_pause（追加在末尾，前 12 个字节不动）。
out = json.dumps(S.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                 ensure_ascii=False)
chk("B1 tools/list 输出与固定串逐字节一致（旧 12 工具字节不动 + qq_pause）",
    out == PINNED_TOOLS_LIST)
chk("B2 工具数量 13（旧 12 + qq_pause）",
    len(rpc("tools/list")["result"]["tools"]) == 13)

# ============ C. 清单一致性 ============
plugin = json.loads(Path(os.path.join(
    BASE, "plugins", "qq-bot", ".zcode-plugin", "plugin.json")).read_text(encoding="utf-8"))
market = json.loads(Path(os.path.join(
    BASE, "plugins", "marketplace.json")).read_text(encoding="utf-8"))
mcp_json = json.loads(Path(os.path.join(
    BASE, "plugins", "qq-bot", ".mcp.json")).read_text(encoding="utf-8"))
mkt_item = [p for p in market.get("plugins", []) if p.get("name") == "qq-bot"]
surfaces = (plugin.get("ui") or {}).get("surfaces") or []
chk("C1 清单 JSON 合法、版本 0.2.1、ui.surfaces 恰一个面板",
    plugin.get("version") == "0.2.1" and len(surfaces) == 1)
chk("C2 市场清单 qq-bot 版本与清单版本一致",
    len(mkt_item) == 1 and mkt_item[0].get("version") == plugin.get("version"))
chk("C3 面板 id=admin、availability=session",
    surfaces[0].get("id") == "admin" and surfaces[0].get("availability") == "session")
chk("C4 surfaces[0].server 与 .mcp.json 服务名一致",
    surfaces[0].get("server") in (mcp_json.get("mcpServers") or {}))
chk("C5 resourceUri 形状与面板常量一致",
    surfaces[0].get("resourceUri") == "ui://qq-bot/panel.html" == S.PANEL_URI)
rl = rpc("resources/list")
res0 = (rl["result"]["resources"] or [{}])[0]
chk("C6 resources/list 声明的地址与清单一致、MIME 为 mcp-app profile",
    res0.get("uri") == surfaces[0].get("resourceUri")
    and res0.get("mimeType") == "text/html;profile=mcp-app" == S.PANEL_MIME)
chk("C7 resources/list 响应不含假令牌", TOK not in json.dumps(rl, ensure_ascii=False))
init_result = rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]
chk("C8 serverInfo.name=qq-bot 且 version 与清单版本一致（qq_mcp_server 侧需同步清单版本）",
    init_result["serverInfo"]["name"] == plugin.get("name")
    and init_result["serverInfo"]["version"] == plugin.get("version"))

# ============ 起假管理台 ============
_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeAdmin)
_srv.daemon_threads = True
FAKE_PORT = _srv.server_address[1]
_thd = threading.Thread(target=_srv.serve_forever, daemon=True)
_thd.start()
_s = socket.socket()
_s.bind(("127.0.0.1", 0))
DEAD_PORT = _s.getsockname()[1]
_s.close()

try:
    _FakeAdmin.state.update(token=TOK, cors="on")
    set_app_cfg({"ui_port": FAKE_PORT})
    set_ui_token(TOK)

    # ============ D. 正常页（开关开 + 管理台在运行 + 令牌被接受） ============
    _FakeAdmin.hits = []
    r = read_panel()
    content = (r["result"]["contents"] or [{}])[0]
    text = content.get("text") or ""
    meta = content.get("_meta") or {}
    chk("D1 返回 mimeType 为 mcp-app profile", content.get("mimeType") == S.PANEL_MIME)
    m = re.search(r'<meta charset="utf-8">\n<base href="http://127\.0\.0\.1:(\d+)/">', text)
    chk("D2 <base> 紧跟 <meta charset 行且指向假管理台端口",
        m is not None and int(m.group(1)) == FAKE_PORT)
    hs = S._PANEL_HANDSHAKE
    chk("D3 握手脚本注入在 </body> 之前", 0 <= text.rfind(hs) < text.rfind("</body>"))
    chk("D4 握手脚本带 try/catch（zcode.ready 包在 try 里）",
        "try {" in hs and "catch" in hs and "zc.ready()" in hs)
    chk("D5 占位符已全部替换、页面无 iframe",
        "__UITOKEN__" not in text and "<iframe" not in text)
    csp = ((meta.get("ui") or {}).get("csp") or {})
    origin = "http://127.0.0.1:%d" % FAKE_PORT
    chk("D6 _meta 三项声明都是管理台来源",
        csp.get("connectDomains") == [origin]
        and csp.get("baseUriDomains") == [origin]
        and csp.get("resourceDomains") == [origin])
    base_line = '<base href="http://127.0.0.1:%d/">' % FAKE_PORT
    stripped = text.replace("\n" + base_line, "", 1).replace(hs, "", 1)
    gets = [h for h in _FakeAdmin.hits if h["method"] == "GET"]
    page_gets = [h for h in gets if "tk=" in h["path"]]
    probe_gets = [h for h in gets if "tk=" not in h["path"]]
    opts = [h for h in _FakeAdmin.hits if h["method"] == "OPTIONS"]
    chk("D10 取页恰好一次且令牌只在那次的查询参数里（无令牌头）；探活恰一次",
        len(page_gets) == 1 and page_gets[0]["x_ui_token"] is None
        and len(probe_gets) == 1)
    chk("D11 跨域探测不带令牌：无 X-UI-Token 头、路径无 tk",
        len(opts) == 1 and opts[0]["x_ui_token"] is None
        and "tk=" not in opts[0]["path"])
    # 测试自己再向假管理台取一次原始页（在 hits 断言之后，别污染计数）
    raw = fetch_raw_page(FAKE_PORT, TOK)
    chk("D7 去掉注入两段后与假管理台原始响应逐字节一致（令牌只在服务端替换位）",
        stripped == raw)
    chk("D8 注入的 base 行与握手段不含假令牌",
        TOK not in base_line and TOK not in hs)
    chk("D9 _meta 与资源地址不含假令牌",
        TOK not in json.dumps(meta, ensure_ascii=False) and TOK not in S.PANEL_URI)

    # ============ E. 令牌不对（管理台不认 → 占位符被换成空串的锁定页） ============
    set_ui_token(TOK2)   # 假管理台只认 TOK → TOK2 被拒，页面回锁定态
    r = read_panel()
    text = (r["result"]["contents"] or [{}])[0].get("text") or ""
    chk("E1 令牌不被接受 → 「管理台令牌不对」提示页（带握手与重试）",
        S.PANEL_BADTK_TITLE in text and S.PANEL_BADTK_TEXT in text
        and "location.reload()" in text and hs in text)
    chk("E2 提示页不含任何令牌值", TOK2 not in text and TOK not in text)
    set_ui_token(TOK)

    # ============ F. 机器人没在运行 ============
    set_app_cfg({"ui_port": DEAD_PORT})
    r = read_panel()
    text = (r["result"]["contents"] or [{}])[0].get("text") or ""
    chk("F1 管理台端口连不上 → 「机器人没在运行」提示页（带握手与重试）",
        S.PANEL_STOP_TITLE in text and S.PANEL_STOP_TEXT in text
        and "location.reload()" in text and hs in text and TOK not in text)

    # ============ G. 配置读不到或令牌缺失 ============
    del_data_file("ui_token")
    r = read_panel()
    text = (r["result"]["contents"] or [{}])[0].get("text") or ""
    chk("G1 ui_token 缺失 → 「管理台配置读取失败」提示页",
        S.PANEL_BADCFG_TITLE in text and S.PANEL_BADCFG_TEXT in text
        and "location.reload()" in text and TOK not in text)
    del_data_file("app_config.json")
    r = read_panel()
    text = (r["result"]["contents"] or [{}])[0].get("text") or ""
    chk("G2 app_config.json 损坏（且无令牌）→ 配置失败提示页（不探默认端口）",
        S.PANEL_BADCFG_TITLE in text and TOK not in text)
    set_app_cfg({"ui_port": "abc"})
    set_ui_token(TOK)
    r = read_panel()
    text = (r["result"]["contents"] or [{}])[0].get("text") or ""
    chk("G3 ui_port 不是数字 → 配置失败提示页",
        S.PANEL_BADCFG_TITLE in text and TOK not in text)
    set_app_cfg({"ui_port": FAKE_PORT})

    # ============ H. 跨域没打开（404 / 501 / 超时） ============
    set_ui_token(TOK)
    for mode, label in (("404", "开关关着回 404"), ("501", "旧版管理台回 501"),
                        ("timeout", "探测超时")):
        _FakeAdmin.state["cors"] = mode
        r = read_panel()
        text = (r["result"]["contents"] or [{}])[0].get("text") or ""
        chk("H_%s %s → 「还没打开允许侧栏面板调用」提示页" % (mode, label),
            S.PANEL_CORSA_TITLE in text and S.PANEL_CORSA_TEXT in text
            and "location.reload()" in text and hs in text
            and TOK not in text and "__UITOKEN__" not in text)
    _FakeAdmin.state["cors"] = "on"
    opt = [h for h in _FakeAdmin.hits if h["method"] == "OPTIONS"]
    chk("H4 探测请求形态：/api/app-config + 沙箱来源 + 预检头（无令牌）",
        opt and all(
            h["path"] == "/api/app-config"
            and h["origin"] == S.PANEL_ORIGIN_STUB
            and h["acrm"] == "GET" and h["acrh"] == "x-ui-token"
            and h["x_ui_token"] is None for h in opt))
    chk("H5 探测用来源 = zcode-sandbox://plugin- + 64 个十六进制 0",
        S.PANEL_ORIGIN_STUB == "zcode-sandbox://plugin-" + "0" * 64)

    # ============ I. 未知资源 → JSON-RPC error ============
    r = read_panel("ui://qq-bot/other.html")
    chk("I1 未知 uri → error 响应（-32002）",
        "error" in r and r["error"].get("code") == -32002)
finally:
    _srv.shutdown()
    _srv.server_close()
    _thd.join(5)

print()
print("%d 项通过，%d 项失败" % (passed, len(fails)))
if OLD_DATA_DIR_ENV is not None:
    os.environ["QQBOT_DATA_DIR"] = OLD_DATA_DIR_ENV
else:
    os.environ.pop("QQBOT_DATA_DIR", None)
shutil.rmtree(TMP, ignore_errors=True)   # 清理本脚本自建的临时目录（精确路径）
sys.exit(1 if fails else 0)
