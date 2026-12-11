# -*- coding: utf-8 -*-
"""冒烟：qq_mcp / qq_mcp_server 离线回归。
覆盖：总开关闸门（mcp_allowed/tool_index/call_tool）、SSE POST 鉴权头、
收件箱目录三级解析、发送预检+投递回执（假 daemon，端口 0）、凭据打码、
qq_pause 暂停/恢复（假管理台：pause/resume/toggle/缺省/非法 action/当前
状态取不到/管理台连不上，2026-12-10 A-6 起）。
不连 ws、不碰真实端口（39763/4/5）、不读写 ~/.zcode-qq-bot（QQBOT_DATA_DIR
在 import 前就指向临时目录）。"""
import ast
import http.client
import http.server
import json
import os
import queue
import shutil
import socket
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(BASE, "plugins", "qq-bot", "scripts")
TMP = tempfile.mkdtemp(prefix="smoke_mcp_")
# 必须 import 前设置：qq_mcp_server / qq_common 都在 import 时读它
os.environ["QQBOT_DATA_DIR"] = TMP
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_mcp as M          # noqa: E402
import qq_mcp_server as S   # noqa: E402
S.DATA_DIR = TMP            # 双保险：模块属性也指向临时目录

TOK = uuid.uuid4().hex[:12]          # 运行时生成的假令牌（不写凭据字面量）
OLD_INBOX_ENV = os.environ.get("QQBOT_TASK_INBOX")
fails = []
passed = 0


def chk(name, cond):
    global passed
    print(("PASS " if cond else "FAIL ") + name)
    if cond:
        passed += 1
    else:
        fails.append(name)


def set_mcp_json(cfg):
    """把 mcp.json 指到临时文件并清掉进程内缓存。"""
    M.MCP_JSON = os.path.join(TMP, "mcp.json")
    Path(M.MCP_JSON).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    M._cfg_cache["data"] = None
    M._cfg_cache["ts"] = 0


def set_app_cfg(cfg):
    Path(os.path.join(TMP, "app_config.json")).write_text(
        json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


# ============ A. qq_mcp 总开关闸门 ============
chk("A1 mcp_allowed 纯函数: enabled=false+服务on → False",
    M.mcp_allowed({"enabled": False, "servers": {"a": {"on": True}}}) is False)
chk("A2 mcp_allowed 纯函数: enabled=true+全部off → False",
    M.mcp_allowed({"enabled": True, "servers": {"a": {"on": False}}}) is False)
chk("A3 mcp_allowed 纯函数: enabled=true+某服务on → True",
    M.mcp_allowed({"enabled": True, "servers": {"a": {"on": True}}}) is True)
chk("A4 mcp_allowed 纯函数: 缺 servers 键 → False",
    M.mcp_allowed({"enabled": True}) is False)

set_mcp_json({"enabled": False, "servers": {"a": {"on": True}}})
chk("A5 enabled=false+某服务on: mcp_allowed()=False", M.mcp_allowed() is False)
rows, errors = M.tool_index()
chk("A6 enabled=false+某服务on: tool_index 返回空结果",
    rows == [] and errors == [])
try:
    M.call_tool("a", "t", {})
    rejected = False
except M.McpError:
    rejected = True
chk("A7 enabled=false+某服务on: call_tool 抛 McpError 拒绝", rejected)

set_mcp_json({"enabled": True, "servers": {}})
chk("A8 enabled=true+无服务on: mcp_allowed()=False", M.mcp_allowed() is False)
rows2, errors2 = M.tool_index()
chk("A9 enabled=true+无服务on: tool_index 返回空结果",
    rows2 == [] and errors2 == [])
try:
    M.call_tool("a", "t", {})
    rejected2 = False
except M.McpError:
    rejected2 = True
chk("A10 enabled=true+无服务on: call_tool 抛 McpError 拒绝", rejected2)

set_mcp_json({"enabled": True, "servers": {"a": {"on": True}}})
chk("A11 enabled=true+某服务on: mcp_allowed()=True", M.mcp_allowed() is True)


class _StubClient:
    def tools(self):
        return [{"name": "do_thing", "description": "  does  stuff ",
                 "inputSchema": {"required": ["a"]}}]


_ets, _gc = M.enabled_tool_servers, M.get_client
M.enabled_tool_servers = lambda: [("fake", {})]
M.get_client = lambda name: _StubClient()
try:
    rows3, errors3 = M.tool_index()
finally:
    M.enabled_tool_servers, M.get_client = _ets, _gc
chk("A12 enabled=true+某服务on: tool_index 照常出索引行",
    len(rows3) == 1 and "fake.do_thing" in rows3[0] and "必填参数：a" in rows3[0]
    and errors3 == [])

# ============ B. SSE 传输 POST 带配置鉴权头 ============
class _CapConn:
    captured = {}

    def __init__(self, host, port, timeout=None):
        _CapConn.captured = {"host": host, "port": port}

    def request(self, method, path, body=None, headers=None):
        _CapConn.captured.update({"method": method, "path": path,
                                  "headers": dict(headers or {})})

    def getresponse(self):
        return type("R", (), {"read": lambda s, *a: b"",
                              "getheader": lambda s, k, d=None: None})()

    def close(self):
        pass


cli = M.McpClient("sse1", {"type": "sse", "url": "http://127.0.0.1:9/sse",
                           "headers": {"Authorization": "Bearer " + TOK,
                                       "X-Tag": "t1"}})
cli._sse_alive = True
cli._sse_post = "http://127.0.0.1:9/message?sid=abc"
cli._sse_q = queue.Queue()
cli._sse_q.put({"id": 1, "result": {}})
_orig_conn = http.client.HTTPConnection
http.client.HTTPConnection = _CapConn
try:
    cli._sse_rw({"jsonrpc": "2.0", "id": 1, "method": "x"}, 2, want_id=1)
finally:
    http.client.HTTPConnection = _orig_conn
cap = _CapConn.captured
chk("B1 SSE POST 方法与路径正确",
    cap.get("method") == "POST" and cap.get("path") == "/message?sid=abc")
chk("B2 SSE POST 头带配置的鉴权头 Authorization",
    cap.get("headers", {}).get("Authorization") == "Bearer " + TOK)
chk("B3 SSE POST 头带配置的全部 headers（X-Tag）+ Content-Type/Length",
    cap.get("headers", {}).get("X-Tag") == "t1"
    and cap.get("headers", {}).get("Content-Type") == "application/json"
    and "Content-Length" in cap.get("headers", {}))

# ============ C. 收件箱目录解析 ============
inbox_a = os.path.join(TMP, "inbox_env")
inbox_b = os.path.join(TMP, "inbox_cfg")
try:
    os.environ["QQBOT_TASK_INBOX"] = inbox_a
    chk("C1 QQBOT_TASK_INBOX 非空 → 用环境变量", S._inbox_dir() == inbox_a)
finally:
    os.environ.pop("QQBOT_TASK_INBOX", None)
set_app_cfg({"task_inbox_dir": inbox_b})
chk("C2 无环境变量、app_config.json 有 task_inbox_dir → 用配置",
    S._inbox_dir() == inbox_b)
set_app_cfg({})
chk("C3 两者都没有 → DATA_DIR/tasks/zcode-tasks",
    S._inbox_dir() == os.path.join(S.DATA_DIR, "tasks", "zcode-tasks"))
src_server = Path(os.path.join(SCRIPTS, "qq_mcp_server.py")).read_text(
    encoding="utf-8")
chk("C4 源码不再有开发机硬编码路径 qq-bot\\zcode-tasks",
    "D:\\ZCode\\workspaces\\qq-bot" not in src_server)

# ============ D. 发送预检 + 投递回执（假 daemon，端口 0） ============
class _FakeDaemon(http.server.BaseHTTPRequestHandler):
    state = {"sent": 100, "inc": True, "broken_status": False}
    errors = []

    def log_message(self, *a):
        pass

    def handle_error(self, request, client_address):
        _FakeDaemon.errors.append("handler error")

    def _reply(self, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")   # 不留 keep-alive 悬连
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/status":
            if _FakeDaemon.state["broken_status"]:
                body = b"<html>not json</html>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self._reply({"ok": True, "ws_connected": True,
                             "stats": {"sent": _FakeDaemon.state["sent"]}})
        else:
            self._reply({"ok": False, "error": "no such path"})

    def do_POST(self):
        # 先把请求体读完再回包：请求头和请求体分两个包到达时，不读就关连接会让
        # 接收缓冲区留着未读数据，Windows 关闭时发 RST，客户端读响应就变成
        # 10053（机器越慢越容易复现）
        _n = int(self.headers.get("Content-Length") or 0)
        if _n > 0:
            self.rfile.read(_n)
        if self.path == "/send":
            if _FakeDaemon.state["inc"]:
                _FakeDaemon.state["sent"] += 1
            self._reply({"ok": True, "queued": 1})
        else:
            self._reply({"ok": False, "error": "no such path"})


_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeDaemon)
_srv.daemon_threads = True
FAKE_PORT = _srv.server_address[1]
_thd = threading.Thread(target=_srv.serve_forever, daemon=True)
_thd.start()
# 一个确定没有监听的端口（bind 后立刻关掉）
_s = socket.socket()
_s.bind(("127.0.0.1", 0))
DEAD_PORT = _s.getsockname()[1]
_s.close()

try:
    # D1: daemon 连不上 → ok=false 中文原因，不去调 /send
    set_app_cfg({"daemon_port": DEAD_PORT})
    r = S.t_qq_send({"chat_type": "group", "chat_id": "123", "text": "hi"})
    chk("D1 daemon 连不上: ok=false 且报「机器人服务没有运行」，无 queued",
        r.get("ok") is False and "机器人服务没有运行" in str(r.get("error"))
        and "queued" not in r)

    # D2: queued=1 且 stats.sent 增加 → delivered=true，原字段保留
    _FakeDaemon.state.update(sent=100, inc=True, broken_status=False)
    set_app_cfg({"daemon_port": FAKE_PORT})
    r2 = S.t_qq_send({"chat_type": "group", "chat_id": "123", "text": "hi"})
    chk("D2 sent 增加: delivered=true 且 ok/queued 原字段含义不变",
        r2.get("delivered") is True and r2.get("ok") is True
        and r2.get("queued") == 1 and isinstance(r2.get("waited_sec"), float)
        and r2["waited_sec"] <= 2)

    # D3: queued=1 但 sent 一直不变 → delivered=false，waited_sec 约 8
    _FakeDaemon.state.update(sent=100, inc=False)
    r3 = S.t_qq_send({"chat_type": "private", "chat_id": "1", "text": "x"})
    chk("D3 sent 不变: delivered=false 且 waited_sec 约 8",
        r3.get("delivered") is False and 7.0 <= r3.get("waited_sec", 0) <= 10.0)

    # D4: 调用前拿不到 stats.sent（/status 返回非 JSON）→ delivered="unknown"
    _FakeDaemon.state.update(sent=100, inc=True, broken_status=True)
    r4 = S.t_qq_send({"chat_type": "group", "chat_id": "123", "text": "hi"})
    chk("D4 拿不到基线: delivered='unknown' 且不空等（waited_sec≈0）",
        r4.get("delivered") == "unknown" and r4.get("waited_sec", 9) <= 1.0
        and r4.get("queued") == 1)

    # D5: qq_notify 预检：daemon 连不上 → ok=false，不调 /send
    set_app_cfg({"daemon_port": DEAD_PORT, "zcode_bridge_enabled": True,
                 "zcode_notify_enabled": True, "owner_qq": "10001"})
    _zi = S._zcode_installed
    S._zcode_installed = lambda: True
    try:
        r5 = S.t_qq_notify({"text": "n"})
    finally:
        S._zcode_installed = _zi
    chk("D5 qq_notify daemon 连不上: ok=false 报「机器人服务没有运行」",
        r5.get("ok") is False and "机器人服务没有运行" in str(r5.get("error")))

    # ============ E. 凭据打码 ============
    set_app_cfg({"daemon_port": FAKE_PORT})
    m1 = S._mask_secrets({"api_token": TOK, "name": "x",
                          "note": "token=" + TOK + " tail"})
    chk("E1 键名含 token → ***；普通键不变；值里 token=xxx 打码",
        m1["api_token"] == "***" and m1["name"] == "x"
        and m1["note"] == "token=*** tail")
    m2 = S._mask_secrets({"api_key": ""})
    chk("E2 空串凭据字段保持空串", m2["api_key"] == "")
    m3 = S._mask_secrets({"AccessToken": TOK, "items": [{"Secret": TOK}],
                          "auth_header": "Bearer " + TOK})
    chk("E3 大小写不敏感 + 嵌套 list + auth 键",
        m3["AccessToken"] == "***" and m3["items"][0]["Secret"] == "***"
        and m3["auth_header"] == "***")
    m4 = S._mask_secrets({"cfg": '"token": "' + TOK + '", ok'})
    chk("E4 字符串里 \"token\": \"xxx\" 片段打码",
        m4["cfg"] == '"token": "***", ok')
    src_obj = {"api_token": TOK}
    S._mask_secrets(src_obj)
    chk("E5 纯函数：不改输入", src_obj["api_token"] == TOK)

    # t_qq_logs：打桩数据源，检查每行都过打码
    _req_orig = S._req
    S._req = lambda *a, **k: {"ok": True, "lines": [
        {"text": "Authorization: Bearer " + TOK}, {"text": "plain log line"}]}
    try:
        lg = S.t_qq_logs({"n": 40})
    finally:
        S._req = _req_orig
    chk("E6 qq_logs 每行都打码（Bearer 值 → ***，普通行不动）",
        lg["lines"][0] == "Authorization: Bearer ***"
        and lg["lines"][1] == "plain log line")

    # t_qq_config_get app 分支：既有 key 过滤保留，token/password 打码
    _lc = S._load_cfg
    S._load_cfg = lambda: {"api_token": TOK, "password": TOK,
                           "nickname": "x", "db_key": TOK}
    try:
        cg = S.t_qq_config_get({"kind": "app"})
    finally:
        S._load_cfg = _lc
    chk("E7 config_get(app): token/password 打码、db_key 仍被既有过滤丢掉、普通键保留",
        cg["config"].get("api_token") == "***"
        and cg["config"].get("password") == "***"
        and cg["config"].get("nickname") == "x"
        and "db_key" not in cg["config"])

    # t_qq_config_get reply 分支：整包过打码
    S._req = lambda *a, **k: {"ok": True, "tmpl": "Authorization: Bearer " + TOK,
                              "name": "y"}
    try:
        cg2 = S.t_qq_config_get({"kind": "reply"})
    finally:
        S._req = _req_orig
    chk("E8 config_get(reply): 值里 Bearer 片段打码、普通键保留",
        cg2["config"].get("tmpl") == "Authorization: Bearer ***"
        and cg2["config"].get("name") == "y" and cg2.get("ok") is True)
finally:
    _srv.shutdown()
    _srv.server_close()
    _thd.join(2)

# ============ E2. qq_pause：暂停/恢复（假管理台，端口 0） ============
class _FakeAdmin(http.server.BaseHTTPRequestHandler):
    state = {"broken": False,          # broken=True 时回非 JSON 页面
             "omit_paused": False,     # True 时回 ok 但不带 paused 键（A2-F4）
             "echo_paused": None}      # 非 None 时按这个值回显 paused（验「带 paused 用回显」）
    reqs = []                     # (path, body_dict) 记录
    hdrs = []                     # 与 reqs 逐条对应的请求头 dict（A2-F3）
    errors = []

    def log_message(self, *a):
        pass

    def handle_error(self, request, client_address):
        _FakeAdmin.errors.append("handler error")

    def _reply(self, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        # 先读完请求体再回包（同 D 段的假 daemon：不读就关会 RST）
        _n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(_n) if _n > 0 else b""
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            body = {}
        _FakeAdmin.reqs.append((self.path, body))
        _FakeAdmin.hdrs.append(dict(self.headers))
        if _FakeAdmin.state["broken"]:
            bad = b"<html>not json</html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(bad)))
            self.end_headers()
            self.wfile.write(bad)
            return
        if _FakeAdmin.state["omit_paused"]:
            self._reply({"ok": True})
            return
        echo = _FakeAdmin.state["echo_paused"]
        if echo is None:
            echo = bool(body.get("paused"))
        self._reply({"ok": True, "paused": echo})


_ui_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeAdmin)
_ui_srv.daemon_threads = True
FAKE_UI_PORT = _ui_srv.server_address[1]
_ui_thd = threading.Thread(target=_ui_srv.serve_forever, daemon=True)
_ui_thd.start()
_mc = os.path.join(TMP, "model_chain.json")
UI_TOK = uuid.uuid4().hex[:12]   # 运行时生成的假界面令牌：写进临时 ui_token，
# 客户端 _req 命中管理台端口时读它带 X-UI-Token（A2-F3 验的就是这个头）
Path(os.path.join(TMP, "ui_token")).write_text(UI_TOK, encoding="utf-8")

try:
    def _mc_write(cfg):
        Path(_mc).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    set_app_cfg({"daemon_port": DEAD_PORT, "agent_admin_port": DEAD_PORT,
                 "ui_port": FAKE_UI_PORT})
    _mc_write({"models": [], "paused": False})
    _FakeAdmin.reqs.clear()
    _FakeAdmin.hdrs.clear()
    r1 = S.t_qq_pause({"action": "pause"})
    chk("P1 action=pause: 请求体 {paused:true, src:mcp}、回 ok=true paused=true",
        r1 == {"ok": True, "paused": True} and _FakeAdmin.reqs == [
            ("/api/pause", {"paused": True, "src": "mcp"})])
    r2 = S.t_qq_pause({"action": "resume"})
    chk("P2 action=resume: 请求体 paused=false、回 paused=false",
        r2 == {"ok": True, "paused": False}
        and _FakeAdmin.reqs[-1][1] == {"paused": False, "src": "mcp"})
    _mc_write({"models": [], "paused": True})
    r3 = S.t_qq_pause({"action": "toggle"})
    chk("P3 toggle 当前 paused=true: 取反成 false", r3 == {"ok": True, "paused": False}
        and _FakeAdmin.reqs[-1][1]["paused"] is False)
    _mc_write({"models": [], "paused": False})
    r4 = S.t_qq_pause({"action": "toggle"})
    chk("P4 toggle 当前 paused=false: 取反成 true", r4 == {"ok": True, "paused": True}
        and _FakeAdmin.reqs[-1][1]["paused"] is True)
    r5 = S.t_qq_pause({})
    chk("P5 缺 action: 默认 toggle（当前 false → 请求 paused=true）",
        r5.get("ok") is True and r5.get("paused") is True
        and _FakeAdmin.reqs[-1][1]["paused"] is True)
    _n_before = len(_FakeAdmin.reqs)
    r6 = S.t_qq_pause({"action": "restart"})
    chk("P6 action 非法: ok=false、不发请求",
        r6.get("ok") is False and len(_FakeAdmin.reqs) == _n_before)
    Path(_mc).write_text("{ broken json", encoding="utf-8")
    r7 = S.t_qq_pause({"action": "toggle"})
    chk("P7 当前状态取不到（坏 JSON）: 按未暂停 toggle → paused=true",
        r7 == {"ok": True, "paused": True})
    _FakeAdmin.state["broken"] = True
    try:
        r8 = S.t_qq_pause({"action": "pause"})
    finally:
        _FakeAdmin.state["broken"] = False
    chk("P8 回非 JSON: ok=false、固定中文文案（不回传服务端原始内容）",
        r8.get("ok") is False and "暂停操作没有成功" in str(r8.get("error"))
        and "html" not in str(r8.get("error")).lower())
    _FakeAdmin.state["omit_paused"] = True
    try:
        r9 = S.t_qq_pause({"action": "pause"})
    finally:
        _FakeAdmin.state["omit_paused"] = False
    chk("P9 ok 回包不带 paused 键: 按目标状态回报（pause → paused=true，不误报 False）",
        r9 == {"ok": True, "paused": True})
    _FakeAdmin.state["echo_paused"] = True   # resume 目标 false、管理台回显 true
    try:
        r10 = S.t_qq_pause({"action": "resume"})
    finally:
        _FakeAdmin.state["echo_paused"] = None
    chk("P10 ok 回包带 paused 键: 用回显（回显 true ≠ 目标 false → 报 true）",
        r10 == {"ok": True, "paused": True})
    set_app_cfg({"daemon_port": DEAD_PORT, "agent_admin_port": DEAD_PORT,
                 "ui_port": DEAD_PORT})
    r11 = S.t_qq_pause({"action": "pause"})
    chk("P11 管理台连不上: ok=false「机器人服务没有运行」",
        r11.get("ok") is False and "机器人服务没有运行" in str(r11.get("error")))
    defs = {t["name"]: t for t in S.TOOL_DEFS}
    chk("P12 TOOL_DEFS 登记 qq_pause：描述写清暂停语义（私聊也不回）与怎么恢复",
        "qq_pause" in defs and "暂停或恢复机器人的回复" in defs["qq_pause"]["description"]
        and "暂停后群聊和私聊都不回" in defs["qq_pause"]["description"]
        and "聊天里说「恢复」不管用" in defs["qq_pause"]["description"]
        and S.TOOL_MAP.get("qq_pause") is S.t_qq_pause)
    pause_tok = [h.get("X-UI-Token")
                 for (p, _b), h in zip(_FakeAdmin.reqs, _FakeAdmin.hdrs)
                 if p == "/api/pause"]
    chk("P13 /api/pause 请求带 X-UI-Token 且值与配置的 ui_token 一致（A2-F3）",
        bool(pause_tok) and all(t == UI_TOK for t in pause_tok))
finally:
    _ui_srv.shutdown()
    _ui_srv.server_close()
    _ui_thd.join(2)

# ============ E3. qq_sticker_add 入库健壮性（A1-1：先验后拷、失败删图） ============
_img_bytes = b"\x89PNG\r\n\x1a\nfake-image-bytes-for-smoke"
_img_src = os.path.join(TMP, "src_img.png")
Path(_img_src).write_bytes(_img_bytes)
_pool_dir = os.path.join(TMP, "stickers", "_zcode")
_sp = os.path.join(TMP, "stickers.json")
_zi3 = S._zcode_installed
S._zcode_installed = lambda: True   # _zcode_on 需要装了 ZCode 才放行
set_app_cfg({"zcode_bridge_enabled": True, "zcode_sticker_enabled": True})
try:
    def _pool_files():
        try:
            return sorted(os.listdir(_pool_dir))
        except OSError:
            return []

    def _add():
        return S.t_qq_sticker_add({"path": _img_src})

    # S1: 池文件不存在 → 行为与从前一致：入库成功、图已拷贝、登记一条带整数 id
    if os.path.isfile(_sp):
        os.remove(_sp)
    before = _pool_files()
    r = _add()
    dst1 = os.path.join(_pool_dir, os.path.basename(r.get("file") or ""))
    ok1 = (r.get("ok") is True and str(r.get("file") or "").startswith("_zcode/")
           and os.path.isfile(dst1) and Path(dst1).read_bytes() == _img_bytes
           and len(_pool_files()) == len(before) + 1)
    try:
        pool1 = json.loads(Path(_sp).read_text(encoding="utf-8")).get("_zcode") or {}
    except (OSError, ValueError):
        pool1 = {}
    chk("S1 池文件不存在: ok=true、图已拷进 _zcode、登记一条 file 匹配且 id 为整数",
        ok1 and len(pool1.get("items") or []) == 1
        and pool1["items"][0].get("file") == r.get("file")
        and isinstance(pool1["items"][0].get("id"), int))

    # S2: 池文件存在且结构正常 → 追加新条目，原条目与别的池一字不动
    Path(_sp).write_text(json.dumps(
        {"other": {"items": [{"id": 1, "file": "other/a.png"}]},
         "_zcode": {"desc": "ZCode 生产素材",
                    "items": [{"id": 1, "file": "_zcode/old1.png"},
                              {"id": 2, "file": "_zcode/old2.png"}],
                    "next_id": 5}}, ensure_ascii=False), encoding="utf-8")
    before = _pool_files()
    r = _add()
    dst2 = os.path.join(_pool_dir, os.path.basename(r.get("file") or ""))
    try:
        data2 = json.loads(Path(_sp).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data2 = {}
    pool2 = data2.get("_zcode") or {}
    items2 = pool2.get("items") or []
    ok2 = (r.get("ok") is True and os.path.isfile(dst2)
           and Path(dst2).read_bytes() == _img_bytes
           and len(_pool_files()) == len(before) + 1
           and len(items2) == 3
           and [it.get("id") for it in items2[:2]] == [1, 2]
           and items2[-1].get("id") == 5 and pool2.get("next_id") == 6
           and items2[-1].get("file") == r.get("file")
           and data2.get("other") == {"items": [{"id": 1, "file": "other/a.png"}]})
    chk("S2 池文件正常: ok=true、追加 id=5、原条目/next_id/其他池不动、图已拷贝", ok2)

    # S3/S4/S5: 池文件结构不对 → 拒绝入库（报「表情池文件格式不对」）、
    # 图一张都不拷、盘上的池文件一字未改（A1-1）
    for tag, raw, note in (
            ("S3", b"[1, 2]", "根不是 dict（JSON 数组）"),
            ("S4", b'{"_zcode": [1]}', "_zcode 池不是 dict"),
            ("S5", b'{"_zcode": {"desc": "x", "items": 42}}', "items 不是 list")):
        Path(_sp).write_bytes(raw)
        raw_before = Path(_sp).read_bytes()
        before = _pool_files()
        raised = False
        try:
            r = _add()
        except Exception:
            raised = True
        raw_after = Path(_sp).read_bytes()
        chk("%s 池文件结构不对（%s）: 拒绝「表情池文件格式不对」、图未拷贝、池文件字节未动"
            % (tag, note),
            (not raised and r.get("ok") is False
             and "表情池文件格式不对" in str(r.get("error")))
            and _pool_files() == before and raw_after == raw_before)

    # S6: 登记后保存失败（stickers.json.mcp.tmp 被占成目录 → 写临时文件必炸）
    # → 报错且刚拷进池目录的那张图已被删掉，不留孤儿文件（A1-1）
    Path(_sp).write_text(json.dumps(
        {"_zcode": {"items": [{"id": 1, "file": "_zcode/old1.png"}]}},
        ensure_ascii=False), encoding="utf-8")
    _tmp_dir = _sp + ".mcp.tmp"
    os.makedirs(_tmp_dir)                     # 占住临时文件路径，逼 write_text 失败
    try:
        before = _pool_files()
        raised6 = False
        try:
            _add()
        except Exception:
            raised6 = True
        chk("S6 保存失败: 报错且刚拷的图已删掉（池目录一张不多）",
            raised6 and _pool_files() == before)
    finally:
        os.rmdir(_tmp_dir)                    # 精确路径清掉占位目录

    # S7: _zcode 是 JSON null（键存在但值不是 dict）→ 与其它结构不对同罪
    # （setdefault 不替换已有键，null 放行会在登记处照旧炸，2026-12-11 审查补）
    Path(_sp).write_bytes(b'{"_zcode": null}')
    raw_before = Path(_sp).read_bytes()
    before = _pool_files()
    raised7 = False
    try:
        r = _add()
    except Exception:
        raised7 = True
    chk("S7 _zcode 为 JSON null（键存在但不是 dict）: 拒绝「表情池文件格式不对」、图未拷贝、池文件字节未动",
        (not raised7 and r.get("ok") is False
         and "表情池文件格式不对" in str(r.get("error")))
        and _pool_files() == before and Path(_sp).read_bytes() == raw_before)
finally:
    S._zcode_installed = _zi3

# ============ F. 不变量 ============
# 用 AST 判定（注释里写着「不 import qq_common」的原因说明，不能拿子串搜）
_tree = ast.parse(src_server)
_imports_qc = [n for n in ast.walk(_tree)
               if (isinstance(n, ast.Import)
                   and any(a.name == "qq_common" for a in n.names))
               or (isinstance(n, ast.ImportFrom) and n.module == "qq_common")]
chk("F1 qq_mcp_server.py 不 import qq_common", not _imports_qc)
defs = {t["name"]: t["description"] for t in S.TOOL_DEFS}
chk("F2 TOOL_DEFS qq_send 描述带投递语义说明",
    "ok=true 只表示已入队" in defs.get("qq_send", "")
    and "delivered=true 才表示已发出" in defs.get("qq_send", ""))
chk("F3 假 daemon 线程已收尾", not _thd.is_alive())
chk("F4 假 daemon 服务端无处理错误", not _FakeDaemon.errors)
chk("F5 假管理台线程已收尾、无处理错误", not _ui_thd.is_alive()
    and not _FakeAdmin.errors)

print()
print("%d 项通过，%d 项失败" % (passed, len(fails)))
if OLD_INBOX_ENV is not None:
    os.environ["QQBOT_TASK_INBOX"] = OLD_INBOX_ENV
else:
    os.environ.pop("QQBOT_TASK_INBOX", None)
shutil.rmtree(TMP, ignore_errors=True)   # 清理本脚本自建的临时目录（精确路径）
sys.exit(1 if fails else 0)
