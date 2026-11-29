# -*- coding: utf-8 -*-
"""冒烟：call_tool 的「服务器.工具」整串拆分容错。

背景：工具索引行写成 - 服务器名.工具名 — 说明，模型常把整串填进 mcp_call
的 server 参数（生产里服务器不存在 → 调用失败）。call_tool 现在会在能唯一
对上时帮它拆开：前半是已启用的服务器、后缀与 tool 一致（或没给 tool）；
其余情况照旧报错，不放宽任何别的校验。

全部用假的客户端注册表 + 临时 mcp.json：不联网、不起真实 MCP 服务、
不读写 ~/.zcode-qq-bot（QQBOT_DATA_DIR 在 import 前就指向临时目录）。
"""
import io
import contextlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(BASE, "plugins", "qq-bot", "scripts")
TMP = tempfile.mkdtemp(prefix="smoke_mcp_split_")
# 必须 import 前设置：qq_common 在 import 时读它
os.environ["QQBOT_DATA_DIR"] = TMP
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_mcp as M         # noqa: E402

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
    Path(M.MCP_JSON).write_text(json.dumps(cfg, ensure_ascii=False),
                                encoding="utf-8")
    M._cfg_cache["data"] = None
    M._cfg_cache["ts"] = 0


class _FakeClient:
    """假客户端：只记录 (server, tool, args) 并回一句标记文本，不发任何请求。"""

    def __init__(self, name):
        self.name = name

    def call(self, tool, args, timeout=None):
        CALLS.append((self.name, str(tool), dict(args or {})))
        return "ok:%s:%s" % (self.name, tool)


CALLS = []
_EXIST = set()          # 「存在且传输合法」的服务器名（get_client 能找到的）
_FAKE_CLIENTS = {}


def fake_get_client(name):
    """替身 get_client：只在 _EXIST 里的名字给假客户端，其余返回 None。
    不看 on 开关——与真 get_client 一致（启用与否由 server_on 管）。"""
    c = _FAKE_CLIENTS.get(name)
    if c is None and name in _EXIST:
        c = _FakeClient(name)
        _FAKE_CLIENTS[name] = c
    return c


def run_capture(server, tool):
    """调 call_tool 并同时抓 stdout（拆分会记一行日志），返回 (结果, 日志)。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        r = M.call_tool(server, tool, {"marker": "SECRET_ARG_VALUE"})
    return r, buf.getvalue()


_GC = M.get_client
M.get_client = fake_get_client
try:
    # ============ A. 能对上 → 拆开调用 ============
    _EXIST.clear()
    _EXIST.add("a")     # 只有「a」存在；「a.tool1」不是服务器名
    _FAKE_CLIENTS.clear()
    del CALLS[:]
    set_mcp_json({"enabled": True, "servers": {"a": {"on": True}}})

    r1, lg1 = run_capture("a.tool1", "tool1")
    chk("A1 server=a.tool1&tool=tool1 → 调到 a 的 tool1",
        r1 == "ok:a:tool1" and CALLS == [("a", "tool1", {"marker": "SECRET_ARG_VALUE"})])
    chk("A2 拆分记一行日志（含 MCP_SERVER_SPLIT），不含参数值",
        "MCP_SERVER_SPLIT" in lg1 and "a" in lg1
        and "SECRET_ARG_VALUE" not in lg1)

    r2, _ = run_capture("a.tool1", "")
    chk("A3 server=a.tool1&tool 为空串 → 同样调到 a 的 tool1",
        r2 == "ok:a:tool1" and CALLS[-1][0] == "a" and CALLS[-1][1] == "tool1")
    r3, _ = run_capture("a.tool1", None)
    chk("A4 server=a.tool1&tool=None → 同样调到 a 的 tool1",
        r3 == "ok:a:tool1" and CALLS[-1][0] == "a" and CALLS[-1][1] == "tool1")

    # 第一个点号拆开：后缀是「b.tool1」，与 tool 不一致 → 不猜，照旧报错
    try:
        run_capture("a.b.tool1", "tool1")
        raised = False
    except M.McpError as e:
        raised = "服务器不存在或未启用：a.b.tool1" in str(e)
    chk("A5 多点号按第一个拆：后缀 b.tool1 与 tool 不一致 → 照旧抛原错",
        raised and len(CALLS) == 3)

    # ============ B. 对不上 → 照旧抛原错，不放宽 ============
    _FAKE_CLIENTS.clear()
    del CALLS[:]
    set_mcp_json({"enabled": True,
                  "servers": {"a": {"on": False}, "other": {"on": True}}})

    try:
        run_capture("a.tool1", "tool2")
        raised = False
    except M.McpError as e:
        raised = "服务器不存在或未启用：a.tool1" in str(e)
    chk("B1 tool 与后缀不一致（tool2）→ 照旧抛，报的是整串原名",
        raised and not CALLS)

    lg2 = ""
    try:
        _, lg2 = run_capture("a.tool1", "tool2")
    except M.McpError:
        pass
    chk("B2 失败路径不记拆分日志", "MCP_SERVER_SPLIT" not in lg2)

    try:
        run_capture("a.b", "b")
        raised = False
    except M.McpError as e:
        raised = "服务器不存在或未启用：a.b" in str(e)
    chk("B3 前半 a 存在但没启用 → 照旧抛（on 开关照样查）",
        raised and not CALLS)

    try:
        run_capture("ghost.x", "x")
        raised = False
    except M.McpError as e:
        raised = "服务器不存在或未启用：ghost.x" in str(e)
    chk("B4 前半根本不存在 → 照旧抛", raised and not CALLS)

    # ============ C. server 本身就是服务器名 → 永远原样，不拆 ============
    _FAKE_CLIENTS.clear()
    del CALLS[:]
    set_mcp_json({"enabled": True,
                  "servers": {"a": {"on": True}, "a.tool1": {"on": True}}})
    _EXIST.clear()
    _EXIST.update(("a", "a.tool1"))

    r4, lg4 = run_capture("a.tool1", "tool1")
    chk("C1 恰有服务器叫 a.tool1 → 原样调它，不拆到 a",
        r4 == "ok:a.tool1:tool1" and CALLS == [("a.tool1", "tool1",
                                                {"marker": "SECRET_ARG_VALUE"})])
    chk("C2 原样调用不记拆分日志", "MCP_SERVER_SPLIT" not in lg4)

    # ============ D. 总开关关 → 照旧抛「MCP 未启用」，不拆 ============
    del CALLS[:]
    set_mcp_json({"enabled": False, "servers": {"a": {"on": True}}})
    try:
        run_capture("a.tool1", "tool1")
        raised = False
    except M.McpError as e:
        raised = "MCP 未启用" in str(e)
    chk("D1 总开关关 → 照旧抛 MCP 未启用，不做拆分",
        raised and not CALLS)

    # ============ E. server 没有点 → 与从前完全一致 ============
    _FAKE_CLIENTS.clear()
    del CALLS[:]
    set_mcp_json({"enabled": True, "servers": {"a": {"on": True}}})

    r5, _ = run_capture("a", "tool1")
    chk("E1 无点号正常调用", r5 == "ok:a:tool1"
        and CALLS[-1] == ("a", "tool1", {"marker": "SECRET_ARG_VALUE"}))
    r6, _ = run_capture("a", "")
    chk("E2 无点号且 tool 为空 → 照旧原样透传（调的是空工具名）",
        r6 == "ok:a:" and CALLS[-1][1] == "")

    # ============ F. 索引行格式不变（钉住 - a.tool1 — … 的形状） ============
    class _IdxClient:
        def tools(self):
            return [{"name": "tool1", "description": "t1 的说明",
                     "inputSchema": {"required": ["x"]}}]

    _ets = M.enabled_tool_servers
    M.enabled_tool_servers = lambda: [("a", {})]
    M.get_client = lambda name: _IdxClient()
    try:
        rows, errors = M.tool_index()
    finally:
        M.enabled_tool_servers = _ets
        M.get_client = fake_get_client
    chk("F1 tool_index 行格式仍是「- 服务器.工具 — 说明（必填参数：…）」",
        rows == ["- a.tool1 — t1 的说明（必填参数：x）"] and errors == [])
finally:
    M.get_client = _GC

print()
print("%d 项通过，%d 项失败" % (passed, len(fails)))
shutil.rmtree(TMP, ignore_errors=True)   # 清理本脚本自建的临时目录（精确路径）
sys.exit(1 if fails else 0)
