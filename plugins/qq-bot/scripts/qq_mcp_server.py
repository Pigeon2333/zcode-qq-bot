#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_mcp_server.py — ZCode 插件的 MCP 服务器（stdio / JSON-RPC 2.0）

让 ZCode 会话里的 AI 以结构化工具操控 QQ 机器人：
  qq_status / qq_logs / qq_send / qq_notify / qq_inject
  qq_config_get / qq_config_set / qq_memory_add
  qq_persona_list / qq_persona_switch / qq_task_done / qq_sticker_add
  qq_pause
另声明 ZCode 侧栏面板资源 ui://qq-bot/panel.html（内容 = 管理台页面本身）。

安全模型：
  - 仅与本机回环的 daemon/agent/管理台通信，token 来自 ~/.zcode-qq-bot/token
  - 通知（qq_notify）受 总开关+zcode_notify_enabled 门控
  - 素材入库受 zcode_sticker_enabled 门控；其余为只读或已有自身权限体系
  - 控制类工具 qq_pause 走管理台令牌鉴权（X-UI-Token，写管理台 /api/pause）
"""

import base64
import http.client
import json
import os
import pathlib
import re
import sys
import time
import urllib.parse
import uuid

# 自包含：不 import qq_common —— 插件缓存/marketplace 复制本文件时曾漏带依赖模块，
# import 即 ModuleNotFoundError → MCP「进程启动失败 / Connection closed」。
DATA_DIR = os.environ.get("QQBOT_DATA_DIR") or os.path.join(
    os.path.expanduser("~"), ".zcode-qq-bot")
TOOLS = []
# 表情包入库（qq_sticker_add）单图大小上限；超过拒收入库，取值不变
_STICKER_ADD_MAX_BYTES = 8 * 1024 * 1024


def _load_cfg():
    """读 app_config.json（不存在/坏 JSON 返回空 dict，调用处都有默认值兜底）。"""
    try:
        data = json.loads(pathlib.Path(
            os.path.join(DATA_DIR, "app_config.json")).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _zcode_installed():
    try:
        markers = [
            os.path.join(os.path.expanduser("~"), ".zcode"),
            r"D:\Program Files\ZCode\resources",
            r"C:\Program Files\ZCode\resources",
        ]
        return any(os.path.isdir(m) for m in markers)
    except OSError:
        return False


def _token():
    try:
        return open(os.path.join(DATA_DIR, "token"), "r", encoding="utf-8").read().strip()
    except OSError:
        return ""


def _ports():
    cfg = _load_cfg()
    return int(cfg.get("daemon_port") or 39763), int(cfg.get("agent_admin_port") or 39764), \
        int(cfg.get("ui_port") or 39765)


def _req(port, method, path, body=None, timeout=30):
    tok = _token()
    headers = {"Content-Type": "application/json"}
    if tok:
        headers["X-QQBot-Token"] = tok
    # 管理台端口需要 UI 访问令牌（发布版起全量鉴权）
    _d, _a, ui_port = _ports()
    if int(port) == int(ui_port):
        try:
            headers["X-UI-Token"] = open(
                os.path.join(DATA_DIR, "ui_token"), "r", encoding="utf-8").read().strip()
        except OSError:
            pass
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    conn.request(method, path, body=payload, headers=headers)
    raw = conn.getresponse().read().decode("utf-8", "replace")
    conn.close()
    try:
        return json.loads(raw)
    except ValueError:
        return {"ok": False, "error": raw[:200]}


def _zcode_on(key):
    cfg = _load_cfg()
    return bool(cfg.get("zcode_bridge_enabled")) and _zcode_installed() and bool(cfg.get(key))


def _owner():
    return str(_load_cfg().get("owner_qq") or "").strip()


def _inbox_dir():
    """ZCode 收件箱目录：环境变量 QQBOT_TASK_INBOX → app_config.json 的
    task_inbox_dir（可选键）→ DATA_DIR/tasks/zcode-tasks。"""
    env = str(os.environ.get("QQBOT_TASK_INBOX") or "").strip()
    if env:
        return env
    cfg_dir = str(_load_cfg().get("task_inbox_dir") or "").strip()
    if cfg_dir:
        return cfg_dir
    return os.path.join(DATA_DIR, "tasks", "zcode-tasks")


# ---------------- 发送前预检与回执 ----------------

def _daemon_up(timeout=3.0):
    """发消息类工具的预检：daemon 控制端口能否连通。连不上就不调 /send。"""
    try:
        _d, _ag, _u = _ports()
        conn = http.client.HTTPConnection("127.0.0.1", int(_d), timeout=timeout)
    except Exception:
        return False
    try:
        conn.request("GET", "/status")
        conn.getresponse().read()
        return True
    except Exception:
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _stats_sent():
    """读 daemon /status 的 stats.sent；拿不到返回 None。"""
    try:
        _d, _ag, _u = _ports()
        d = _req(_d, "GET", "/status")
        s = (d.get("stats") or {}).get("sent")
        if isinstance(s, (int, float)) and not isinstance(s, bool):
            return int(s)
    except Exception:
        pass
    return None


# ---------------- 凭据打码 ----------------

_SECRET_KEY_RE = re.compile(r"key|token|secret|password|passwd|auth", re.I)
# 字符串值里的凭据片段：token=xxxx / "token": "xxxx" / Authorization: Bearer xxxx
_SECRET_FRAG_RES = [
    (re.compile(r"(?<![A-Za-z])((?:token|secret|password|passwd|auth|key)"
                r"[\w-]*\s*=\s*)\S+", re.I), r"\1***"),
    (re.compile(r'("[^"]*(?:token|secret|password|passwd|auth|key)[^"]*"'
                r'\s*:\s*)"[^"]*"', re.I), r'\1"***"'),
    (re.compile(r"(authorization\s*:\s*bearer\s+)\S+", re.I), r"\1***"),
]


def _mask_str(s):
    for rex, rep in _SECRET_FRAG_RES:
        s = rex.sub(rep, s)
    return s


def _mask_secrets(obj):
    """递归打码（纯函数，不改输入）：键名含 key/token/secret/password/passwd/
    auth（不分大小写）的字符串值 → "***"（空串保持空串）；字符串值里形如
    token=xxxx、Authorization: Bearer xxxx、"token": "xxxx" 的片段值 → ***。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(v, str) and v:
                out[k] = "***" if _SECRET_KEY_RE.search(str(k)) else _mask_str(v)
            else:
                out[k] = _mask_secrets(v)
        return out
    if isinstance(obj, list):
        return [_mask_secrets(x) for x in obj]
    if isinstance(obj, str):
        return _mask_str(obj)
    return obj


# ---------------- 工具实现 ----------------

def t_qq_status(a):
    _d, ag, _u = _ports()
    d = _req(_d, "GET", "/status")
    g = _req(ag, "GET", "/admin/status")
    return {"ok": True, "daemon": {
        "running": d.get("ok"), "ws_connected": d.get("ws_connected"),
        "login": d.get("login"), "stats": d.get("stats")},
        "agent": {"paused": g.get("paused"), "current_model": g.get("current_model"),
                  "processed": g.get("processed"), "errors": g.get("errors"),
                  "cooldowns": g.get("cooldowns")}}


def t_qq_logs(a):
    n = max(5, min(200, int(a.get("n") or 40)))
    _d, ag, ui = _ports()
    r = _req(ui, "GET", "/api/runlog?src=all")
    lines = (r.get("lines") or [])[-n:]
    return {"ok": True,
            "lines": [_mask_secrets(str(x.get("text", x)))[:200] for x in lines]}


def t_qq_send(a):
    if not _daemon_up():
        return {"ok": False, "error": "机器人服务没有运行（daemon 控制端口连不上）"}
    _d, _ag, _u = _ports()
    base = _stats_sent()          # 调用前基线；拿不到 → delivered="unknown"
    r = _req(_d, "POST", "/send", {
        "chat_type": "group" if a.get("chat_type") == "group" else "private",
        "chat_id": str(a.get("chat_id") or ""), "texts": [str(a.get("text") or "")[:2000]]})
    # 回执增强：ok=true 只代表入队。daemon 返回 queued 后轮询 stats.sent，
    # 每 0.5s 一次最多 8s，确认真的发出（只新增 delivered / waited_sec 字段）。
    try:
        queued_n = int(r.get("queued"))
    except (TypeError, ValueError, AttributeError):
        return r                  # 非 dict 响应或没有 queued：原样返回
    if queued_n < 1:
        return r
    t0 = time.time()
    delivered, waited = "unknown", 0.0
    if base is not None:
        target = base + queued_n
        deadline = time.time() + 8.0
        delivered = False
        while True:
            cur = _stats_sent()
            if cur is not None and cur >= target:
                delivered = True
                break
            if time.time() >= deadline:
                break
            time.sleep(0.5)
        waited = round(time.time() - t0, 1)
    if isinstance(r, dict):
        r["delivered"] = delivered
        r["waited_sec"] = waited
    return r


def t_qq_notify(a):
    if not _zcode_on("zcode_notify_enabled"):
        return {"ok": False, "error": "机器人「ZCode 联动 → 通知」未开启（控制台 ZCode 联动页）"}
    owner = _owner()
    if not owner:
        return {"ok": False, "error": "未设置主人 QQ"}
    if not _daemon_up():
        return {"ok": False, "error": "机器人服务没有运行（daemon 控制端口连不上）"}
    _d, _ag, _u = _ports()
    return _req(_d, "POST", "/send", {
        "chat_type": "private", "chat_id": owner,
        "texts": ["[ZCode] " + str(a.get("text") or "")[:1500]]})


def t_qq_inject(a):
    _d, _ag, _u = _ports()
    ct = "group" if a.get("chat_type") == "group" else "private"
    ev = {"post_type": "message", "message_type": ct, "time": int(time.time()),
          "self_id": int(_load_cfg().get("bot_qq") or 0),
          "message_id": "mcp" + uuid.uuid4().hex[:8],
          "sender": {"user_id": int(a.get("user_id") or _owner() or 0),
                     "nickname": a.get("name") or "MCP测试"},
          "message": [{"type": "text", "data": {"text": str(a.get("text") or "")[:1000]}}]}
    if ct == "group":
        ev["group_id"] = int(a.get("chat_id") or 0)
        ev["raw_message"] = ev["message"][0]["data"]["text"]
    else:
        ev["user_id"] = int(a.get("chat_id") or _owner() or 0)
        ev["raw_message"] = ev["message"][0]["data"]["text"]
    return _req(_d, "POST", "/test/inject", {"event": ev})


def t_qq_config_get(a):
    _d, _ag, ui = _ports()
    if a.get("kind") == "app":
        cfg = _load_cfg()
        return {"ok": True, "config": _mask_secrets(
            {k: v for k, v in cfg.items() if "key" not in k.lower()})}
    r = _req(ui, "GET", "/api/reply-config")
    r.pop("ok", None)
    return {"ok": True, "config": _mask_secrets(r)}


def t_qq_config_set(a):
    _d, _ag, ui = _ports()
    return _req(ui, "POST", "/api/reply-config",
                {str(a.get("key")): a.get("value"), "_from": "mcp"})


def t_qq_memory_add(a):
    _d, _ag, ui = _ports()
    return _req(ui, "POST", "/api/memory/add", {
        "scope": "contact" if a.get("scope") == "contact" else "group",
        "id": str(a.get("id") or ""), "text": str(a.get("text") or "")[:300]})


def t_qq_persona_list(a):
    _d, _ag, ui = _ports()
    return _req(ui, "GET", "/api/personas")


def t_qq_persona_switch(a):
    _d, _ag, ui = _ports()
    return _req(ui, "POST", "/api/personas/switch", {"name": str(a.get("name") or "")})


def t_qq_task_done(a):
    """收件箱任务完成回执：写 .result.md 并把原任务改 .done.md（机器人会自动转发主人）。"""
    f = str(a.get("task_file") or "").strip()
    if not f:
        # 未指定则取最早的未完成任务
        d = _inbox_dir()
        try:
            pend = sorted(x for x in os.listdir(d) if x.endswith(".md")
                          and not x.endswith((".done.md", ".result.md")))
            f = pend[0] if pend else ""
        except OSError:
            f = ""
        if not f:
            return {"ok": False, "error": "收件箱没有待回执任务"}
    d = _inbox_dir()
    base = os.path.basename(f)
    stem = base[:-3] if base.endswith(".md") else base
    if not os.path.isfile(os.path.join(d, base)):
        return {"ok": False, "error": "任务文件不存在: %s" % base}
    import pathlib
    try:
        pathlib.Path(os.path.join(d, stem + ".result.md")).write_text(
            str(a.get("result") or "（已完成）")[:4000], encoding="utf-8")
        os.replace(os.path.join(d, base), os.path.join(d, stem + ".done.md"))
        return {"ok": True, "task": stem,
                "note": "已标记完成；机器人会在一分钟内把结果转发到主人 QQ"}
    except OSError as e:
        return {"ok": False, "error": repr(e)}


def _zc_entry_id_ok(v):
    """表情条目 id 必须是整数（bool 不算）——与机器人侧
    qq_bot_agent._sticker_entry_id_ok 同口径。"""
    return isinstance(v, int) and not isinstance(v, bool)


def _zc_pool_backfill_ids(pool):
    """给 _zcode 池缺整数 id 的老条目确定性补号（与机器人侧
    qq_bot_agent._sticker_backfill_ids 同一规则：两个进程各自算、结果相同，
    先后落盘也拿到同一个号）：nxt = max(池 next_id（非整数忽略）, 现有最大
    整数 id+1, 1)，按列表顺序给每个 id 不是整数的条目 id=nxt 再自增，最后
    回写 next_id。"""
    items = pool.get("items") if isinstance(pool, dict) else None
    if not isinstance(items, list):
        return False
    nxt = pool.get("next_id")
    if not _zc_entry_id_ok(nxt):
        nxt = None
    max_id = 0
    for it in items:
        if isinstance(it, dict) and _zc_entry_id_ok(it.get("id")):
            max_id = max(max_id, it["id"])
    cur = max(nxt if nxt is not None else 1, max_id + 1, 1)
    changed = False
    for it in items:
        if isinstance(it, dict) and not _zc_entry_id_ok(it.get("id")):
            it["id"] = cur
            cur += 1
            changed = True
    if not _zc_entry_id_ok(pool.get("next_id")) or cur != pool.get("next_id"):
        pool["next_id"] = cur
        changed = True
    return changed


def t_qq_sticker_add(a):
    """表情包入库：复制图片到 stickers/_zcode 池并登记（视觉描述由机器人自动补）。"""
    if not _zcode_on("zcode_sticker_enabled"):
        return {"ok": False, "error": "机器人「ZCode 联动 → 表情包入库」未开启"}
    src = str(a.get("path") or "").strip()
    if not os.path.isfile(src):
        return {"ok": False, "error": "文件不存在: %s" % src}
    if os.path.getsize(src) > _STICKER_ADD_MAX_BYTES:
        return {"ok": False, "error": "图片超过 %dMB"
                % (_STICKER_ADD_MAX_BYTES // (1024 * 1024))}
    import shutil
    pool_dir = os.path.join(DATA_DIR, "stickers", "_zcode")
    name = "zc_" + time.strftime("%m%d%H%M%S") + "_" + uuid.uuid4().hex[:6] \
        + os.path.splitext(src)[1].lower()
    dst = os.path.join(pool_dir, name)
    # 先读、先验池文件，验过才拷图：池文件存在但结构不对（根不是 dict、
    # _zcode 池不是 dict——含 JSON null，setdefault 不替换已有键，null 放行
    # 会在登记处照旧炸、items 不是 list）→ 报「表情池文件格式不对」并拒绝
    # 入库，盘上什么文件都不动——从前是先拷图后登记，登记处一炸图就成了
    # 孤儿文件。坏 JSON 维持从前的兜底（按 {} 起步重建池）。
    sp = os.path.join(DATA_DIR, "stickers.json")
    if os.path.isfile(sp):
        try:
            data = json.loads(open(sp, "r", encoding="utf-8").read() or "{}")
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            return {"ok": False, "error": "表情池文件格式不对"}
        # _zcode 键存在但不是 dict（含 JSON null）→ 同样按格式不对拒绝；
        # 键不存在才走「新建」
        if "_zcode" in data:
            pool = data["_zcode"]
            if not isinstance(pool, dict):
                return {"ok": False, "error": "表情池文件格式不对"}
            if "items" in pool and not isinstance(pool["items"], list):
                return {"ok": False, "error": "表情池文件格式不对"}
    else:
        data = {}
    os.makedirs(pool_dir, exist_ok=True)
    shutil.copyfile(src, dst)
    try:
        # 登记 stickers.json（_zcode 池，desc 留空 → 机器人启动时自动视觉描述）
        pool = data.setdefault("_zcode", {"desc": "ZCode 生产素材", "items": []})
        if "items" not in pool or not isinstance(pool["items"], list):
            pool["items"] = []
        # 早先入库的老条目没有 id：先按与机器人侧相同的规则确定性补号，再给新
        # 条目发号（= next_id），号不冲突——这样 _zcode 条目才能进聊天的表情菜单/查找
        _zc_pool_backfill_ids(pool)
        nid = pool.get("next_id")
        if not _zc_entry_id_ok(nid):
            nid = 1
        pool["items"].append({"id": nid, "file": "_zcode/" + name, "pool": "_zcode",
                              "desc": str(a.get("desc") or ""), "tags": ["ZCode"],
                              "uses": 0, "added": int(time.time())})
        pool["next_id"] = nid + 1
        import pathlib
        tmp = sp + ".mcp.tmp"
        pathlib.Path(tmp).write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
        os.replace(tmp, sp)
    except Exception:
        # 登记/保存失败：把刚拷进去的那张图删掉（尽力删）再抛，不留孤儿文件
        try:
            os.remove(dst)
        except OSError:
            pass
        raise
    return {"ok": True, "file": "_zcode/" + name,
            "note": "已入库 _zcode 池；视觉描述稍后自动生成"}


def _paused_read():
    """当前暂停状态：存 model_chain.json 顶层 paused 键（管理台 /api/pause
    写、agent 启动时照旧生效的那份）。文件读不到 / 坏 JSON 按未暂停——
    toggle 拿这个状态取反。直接读盘不走 HTTP：机器人暂停时往往正是
    agent/daemon 不正常的时刻，resume 不能依赖它们活着。"""
    try:
        cfg = json.loads(pathlib.Path(
            os.path.join(DATA_DIR, "model_chain.json")).read_text(encoding="utf-8"))
        return bool(cfg.get("paused")) if isinstance(cfg, dict) else False
    except (OSError, ValueError):
        return False


def t_qq_pause(a):
    """暂停或恢复机器人的回复（暂停后群聊和私聊都不回；恢复要用本工具或管理台的
    暂停按钮，聊天里说「恢复」不管用——暂停期间收件循环不拉箱，主人的私聊遥控
    也到不了机器人）。
    action：pause / resume / toggle（缺省 toggle）；toggle 先读当前暂停状态
    再取反。写走管理台 /api/pause（UI 令牌鉴权；管理台负责通知 agent）。"""
    act = str(a.get("action") or "toggle").strip().lower()
    if act not in ("pause", "resume", "toggle"):
        return {"ok": False, "error": "action 只支持 pause / resume / toggle"}
    if act == "pause":
        target = True
    elif act == "resume":
        target = False
    else:
        target = not _paused_read()
    _d, _ag, ui = _ports()
    try:
        r = _req(ui, "POST", "/api/pause", {"paused": target, "src": "mcp"})
    except OSError:
        return {"ok": False, "error": "机器人服务没有运行"}
    if not isinstance(r, dict) or not r.get("ok"):
        return {"ok": False, "error": "暂停操作没有成功，请到管理台状态页重试"}
    # 回包带 paused 键才用回显；没带按目标状态回报（管理台回 ok 不带 paused
    # 时误报成 False 会让人以为没暂停成）
    return {"ok": True, "paused": bool(r.get("paused", target))}


TOOL_DEFS = [
    {"name": "qq_status", "description": "查看 QQ 机器人运行状态（daemon/agent/登录/统计）",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "qq_logs", "description": "看机器人运行日志（最近 n 条，默认40）",
     "inputSchema": {"type": "object", "properties": {
         "n": {"type": "number", "description": "条数 5-200"}}}},
    {"name": "qq_send", "description": "让机器人发一条 QQ 消息（群或私聊）；ok=true 只表示已入队；delivered=true 才表示已发出",
     "inputSchema": {"type": "object", "required": ["chat_type", "chat_id", "text"],
         "properties": {"chat_type": {"type": "string", "enum": ["group", "private"]},
                        "chat_id": {"type": "string", "description": "群号或QQ号"},
                        "text": {"type": "string"}}}},
    {"name": "qq_notify", "description": "向机器人主人 QQ 发一条通知（长任务完成/重要事件）",
     "inputSchema": {"type": "object", "required": ["text"],
         "properties": {"text": {"type": "string"}}}},
    {"name": "qq_inject", "description": "注入测试消息（不经过真实 QQ，调试人设/触发用）",
     "inputSchema": {"type": "object", "required": ["chat_type", "chat_id", "text"],
         "properties": {"chat_type": {"type": "string", "enum": ["group", "private"]},
                        "chat_id": {"type": "string"},
                        "user_id": {"type": "number", "description": "发送者QQ（默认主人）"},
                        "name": {"type": "string", "description": "发送者昵称"},
                        "text": {"type": "string"}}}},
    {"name": "qq_config_get", "description": "读机器人回复配置（kind=app 读应用配置）",
     "inputSchema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": ["reply", "app"]}}}},
    {"name": "qq_config_set", "description": "改机器人回复配置单项（key/value）",
     "inputSchema": {"type": "object", "required": ["key", "value"],
         "properties": {"key": {"type": "string"}, "value": {}}}},
    {"name": "qq_memory_add", "description": "给机器人加一条长期记忆",
     "inputSchema": {"type": "object", "required": ["scope", "id", "text"],
         "properties": {"scope": {"type": "string", "enum": ["group", "contact"]},
                        "id": {"type": "string"}, "text": {"type": "string"}}}},
    {"name": "qq_persona_list", "description": "列出机器人的人设与当前激活项",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "qq_persona_switch", "description": "切换机器人人设",
     "inputSchema": {"type": "object", "required": ["name"],
         "properties": {"name": {"type": "string"}}}},
    {"name": "qq_task_done", "description": "回执 ZCode 收件箱任务完成（结果会自动转发主人QQ）；不传 task_file 自动取最早待办",
     "inputSchema": {"type": "object", "properties": {
         "task_file": {"type": "string", "description": "zcode-tasks 里的文件名"},
         "result": {"type": "string", "description": "结果说明/成果摘要"}}}},
    {"name": "qq_sticker_add", "description": "把本地图片入库为机器人表情包（_zcode 池，自动生成描述）",
     "inputSchema": {"type": "object", "required": ["path"],
         "properties": {"path": {"type": "string", "description": "图片绝对路径"},
                        "desc": {"type": "string", "description": "可选备注（视觉描述会自动补）"}}}},
    {"name": "qq_pause", "description": "暂停或恢复机器人的回复（暂停后群聊和私聊都不回；恢复要用本工具或管理台的暂停按钮，聊天里说「恢复」不管用）",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["pause", "resume", "toggle"],
                    "description": "pause=暂停 resume=恢复 toggle=按当前状态取反（缺省）"}}}},
]
TOOL_MAP = {t["name"]: fn for t, fn in zip(
    TOOL_DEFS, [t_qq_status, t_qq_logs, t_qq_send, t_qq_notify, t_qq_inject,
                t_qq_config_get, t_qq_config_set, t_qq_memory_add,
                t_qq_persona_list, t_qq_persona_switch, t_qq_task_done,
                t_qq_sticker_add, t_qq_pause])}


# ---------------- 插件侧栏面板（ui.surfaces → resources） ----------------

# ZCode 侧栏面板：宿主从本服务读 ui://qq-bot/panel.html，拿到的是管理台页面
# 本身（本机回环取回、内存里三处最小处理后原样返回）：
#   1. <meta charset 行后注入 <base href=管理台来源/>——页面里的相对路径
#      （/api/...）全部解析到管理台来源；
#   2. </body> 前注入宿主握手脚本（window.zcode.ready()，管理台页面不带）；
#   3. 核实管理台把 __UITOKEN__ 换成了带去的令牌（没换 = 锁定态页面，改回
#      「令牌不对」提示页）。
# 页面脚本从沙箱来源跨域调管理台接口：需要桌面应用 设置 → 安全 里的「允许
# ZCode 侧栏面板调用」开关（ui_allow_sandbox_cors，默认开；被关过要到那里再打开）。
# 令牌只在内存与取页面那一次本机回环请求里：不进日志、不进提示文字、不进
# 资源地址与 _meta（返回的 HTML 里带着服务端注入的令牌，与桌面应用窗口拿到
# 的是同一份页面）。
PANEL_URI = "ui://qq-bot/panel.html"
PANEL_MIME = "text/html;profile=mcp-app"
PANEL_PROTOCOL_VERSION = "2025-11-25"  # 宿主内置 MCP SDK 的日期形版本
_DATE_VERSION_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PANEL_TOKEN_MARK = "__UITOKEN__"       # 管理台页面里的令牌占位符
PANEL_PROBE_TIMEOUT = 1.5              # 管理台探活超时（秒）
PANEL_CORS_TIMEOUT = 3.0               # 跨域探测超时（秒），超时按没打开处理
PANEL_FETCH_TIMEOUT = 8.0              # 取管理台页面超时（秒）
PANEL_ORIGIN_STUB = "zcode-sandbox://plugin-" + "0" * 64  # 跨域探测用沙箱来源


def _ui_token():
    """读管理台界面访问令牌（ui_token 文件；写法与 _token() 同款）。"""
    try:
        return open(os.path.join(DATA_DIR, "ui_token"), "r", encoding="utf-8").read().strip()
    except OSError:
        return ""


def _probe_admin(port, timeout=PANEL_PROBE_TIMEOUT):
    """探管理台：能建立连接并拿到任意 HTTP 响应（含 401/404）就算在运行。"""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    except Exception:
        return False
    try:
        conn.request("GET", "/")
        conn.getresponse().read()
        return True
    except Exception:
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _sandbox_cors_open(port):
    """探「允许 ZCode 侧栏面板调用」开关：向 /api/app-config 发一次不带令牌的
    OPTIONS 预检（Origin 用 ZCode 插件沙箱形态的来源）。204 且带跨域应答头
    → 开关开着；旧版管理台回 501、开关关着回 404、超时或连不上 → 都算没打开。"""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port),
                                          timeout=PANEL_CORS_TIMEOUT)
    except Exception:
        return False
    try:
        conn.request("OPTIONS", "/api/app-config", headers={
            "Origin": PANEL_ORIGIN_STUB,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "x-ui-token"})
        resp = conn.getresponse()
        resp.read()
        return resp.status == 204 and bool(resp.getheader("Access-Control-Allow-Origin"))
    except Exception:
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _panel_target():
    """面板取页目标：管理台端口（复用 _ports / _load_cfg）与界面令牌。
    配置坏（端口不是 1-65535 的数）或令牌缺失 → None（调用处回配置提示页）。"""
    try:
        _d, _ag, port = _ports()
        port = int(port)
    except (TypeError, ValueError):
        return None
    if not 1 <= port <= 65535:
        return None
    token = _ui_token()
    if not token:
        return None
    return port, token


def _fetch_panel(port, token):
    """从管理台取整页（GET /?tk=<令牌>&inline=1，唯一一次带令牌的本机回环请求）。
    要的是整页内联版（?inline=1）：管理台 WP-36 起把页面脚本抽成了外链
    assets/ui-page.js，沙箱对外链脚本没有验证过；内联版与抽离前逐字节相同
    （用户 2026-12-18 定）。返回 (ok, html)：连接失败 / 非 200 → (False, "")。"""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port),
                                          timeout=PANEL_FETCH_TIMEOUT)
    except Exception:
        return False, ""
    try:
        conn.request("GET", "/?tk=" + urllib.parse.quote(token, safe="") + "&inline=1")
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            return False, ""
        return True, body.decode("utf-8", "replace")
    except Exception:
        return False, ""
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _with_base(html, port):
    """处理一：<meta charset 行之后注入 <base href=管理台来源/>，页面里的
    相对路径（/api/...）全部解析到管理台来源。找不到 charset 行（不该发生）
    时退回 <head> 之后；再找不到就接在最前面。"""
    tag = '<base href="http://127.0.0.1:%d/">' % int(port)
    m = re.search(r"^[^\n]*<meta charset[^>]*>", html, re.I | re.M)
    if not m:
        m = re.search(r"<head[^>]*>", html, re.I)
    if m:
        end = m.end()
        return html[:end] + "\n" + tag + html[end:]
    return tag + "\n" + html


# MCP Apps（SEP-1865）握手的两个常量（本文件自包含、不 import qq_common）：
# appInfo.version —— 发版时与 qq_common.APP_VERSION 同步改，冒烟
# _smoke_panel_handshake.py 会核两者相等，不同步就红。
PANEL_APP_VERSION = "0.5.30"
# ui/initialize 请求的 id：取宿主不大可能撞上的整数（宿主自己的请求编号通常
# 从小往大数）；宿主应答（带 result）与我方请求（带 method）在 JSON-RPC 里
# 本来就分得开，即使同号也不会混淆。
_PANEL_APP_INIT_ID = 29173

_PANEL_HANDSHAKE = (
    "<script>\n"
    "/* 宿主握手三段，前两段各自独立 try/catch，一段出错不影响其余：\n"
    "   1 ZCode 面板协议：window.zcode.ready()，否则宿主不显示这一页；\n"
    "   2 仅在框架里（window.parent && window.parent !== window）做 MCP Apps\n"
    "     （SEP-1865）初始化握手：监听 message，收到宿主对 ui/initialize 的\n"
    "     应答后只发一次 ui/notifications/initialized，随后发一次\n"
    "     ui/initialize（本机无标准原文，消息形状按对方实现照录）；\n"
    "   3 同一监听里回宿主的 ping：带 id 的回空 result，其余一律不理。\n"
    "   所有 postMessage 的 targetOrigin 都用 '*'：握手消息只有 JSON-RPC 控制\n"
    "   信息（协议版本、名字、版本号、空能力表与空结果），不含令牌、不含任何\n"
    "   用户数据（界面令牌是服务端注入页面的，与握手无关）；沙箱里的框架拿不\n"
    "   到可靠的父页面来源，写死来源反而会让握手静默失败。 */\n"
    "(function(){\n"
    "  try {\n"
    "    var zc = window.zcode;\n"
    "    if (zc && typeof zc.ready === 'function') { zc.ready(); }\n"
    "  } catch (err) { }\n"
    "  try {\n"
    "    if (window.parent && window.parent !== window) {\n"
    "      var inited = false;\n"
    "      window.addEventListener('message', function(ev) {\n"
    "        try {\n"
    "          var d = ev && ev.data;\n"
    "          if (!d || typeof d !== 'object' || ev.source !== window.parent) { return; }\n"
    "          if (d.jsonrpc !== '2.0') { return; }\n"
    "          if (d.id === @@INIT_ID@@ && d.result) {\n"
    "            if (inited) { return; }\n"
    "            inited = true;\n"
    "            window.parent.postMessage({jsonrpc: '2.0', method: 'ui/notifications/initialized', params: {}}, '*');\n"
    "          } else if (d.method === 'ping' && d.id !== undefined) {\n"
    "            window.parent.postMessage({jsonrpc: '2.0', id: d.id, result: {}}, '*');\n"
    "          }\n"
    "        } catch (err3) { }\n"
    "      });\n"
    "      window.parent.postMessage({\n"
    "        jsonrpc: '2.0', id: @@INIT_ID@@, method: 'ui/initialize',\n"
    "        params: {protocolVersion: '2025-03-26', appInfo: {name: 'qq-bot', version: '@@VERSION@@'}, appCapabilities: {}}\n"
    "      }, '*');\n"
    "    }\n"
    "  } catch (err2) { }\n"
    "})();\n"
    "</script>\n"
).replace("@@INIT_ID@@", str(_PANEL_APP_INIT_ID)).replace("@@VERSION@@", PANEL_APP_VERSION)


def _with_handshake(html):
    """处理二：</body> 之前注入握手脚本（管理台页面自己不带握手）。取最后一次
    出现的 </body>（页面脚本里若出现该字面量也不受影响）。"""
    i = html.rfind("</body>")
    if i < 0:
        return html + "\n" + _PANEL_HANDSHAKE
    return html[:i] + _PANEL_HANDSHAKE + html[i:]


# ---------------- 静态提示页（不含令牌、不含动态内容） ----------------

_PANEL_PAGE_TMPL = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>QQ 机器人</title>
<style>
  body { margin: 0; height: 100vh; display: flex; align-items: center; justify-content: center;
         background: #f6f6f6; color: #333; font-family: system-ui, sans-serif; }
  main { text-align: center; padding: 24px; }
  h1 { font-size: 16px; margin: 0 0 12px; }
  p { font-size: 13px; margin: 0 0 20px; }
  button { font-size: 13px; padding: 6px 18px; }
</style>
</head>
<body>
<main>
  <h1>__TITLE__</h1>
  <p>__TEXT__</p>
  <button type="button" onclick="location.reload()">重试</button>
</main>
__HANDSHAKE__</body>
</html>
"""

PANEL_STOP_TITLE = "机器人没在运行"
PANEL_STOP_TEXT = "请在桌面应用里启动后点重试。"
PANEL_BADCFG_TITLE = "管理台配置读取失败"
PANEL_BADCFG_TEXT = "端口或令牌配置缺失、损坏，处理后点重试。"
PANEL_CORSA_TITLE = "管理台还没打开「允许 ZCode 侧栏面板调用」"
PANEL_CORSA_TEXT = "到桌面应用的 设置 → 安全 里勾上，再点重试。"
PANEL_BADTK_TITLE = "管理台令牌不对"
PANEL_BADTK_TEXT = "面板带的界面令牌没被管理台接受，重启机器人后点重试。"


def _panel_notice(title, text):
    """提示页 = 标题 + 一句能照着做的指引 + 重试按钮 + 宿主握手脚本（与正常
    页注入的是同一份 _PANEL_HANDSHAKE）。用 replace 不用 % 格式化：模板
    （CSS 等）以后出现百分号也不会炸。"""
    return (_PANEL_PAGE_TMPL
            .replace("__TITLE__", title)
            .replace("__TEXT__", text)
            .replace("__HANDSHAKE__", _PANEL_HANDSHAKE))


def _panel_meta(port):
    """资源 _meta：声明要连 / 要做基底 / 要加载资源的来源（裸 origin，不带
    路径与查询）。页面本身就是管理台页：跨域调接口用 connectDomains，
    <base> 的来源用 baseUriDomains，页面的脚本样式资源用 resourceDomains。"""
    origin = "http://127.0.0.1:%d" % int(port)
    return {"ui": {"csp": {"connectDomains": [origin], "baseUriDomains": [origin],
                           "resourceDomains": [origin]}}}


def _panel_port_hint():
    """resources/list 用：读不到端口就按默认值（真正生效的声明在
    resources/read 内容的 _meta 里，这份只是提示）。"""
    try:
        _d, _ag, port = _ports()
        port = int(port)
        if 1 <= port <= 65535:
            return port
    except (TypeError, ValueError):
        pass
    return 39765


def _read_panel(uri):
    """resources/read 实现：返回内容 dict 或 JSON-RPC error dict，不抛异常。
    流程：读端口与令牌 → 探管理台在运行 → 探跨域开关 → 取页面 → 核验令牌
    → 注入 <base> 与握手 → 带 _meta 返回。"""
    if uri != PANEL_URI:
        return {"code": -32002, "message": "resource not found: %s" % uri}
    target = _panel_target()
    if target is None:
        text = _panel_notice(PANEL_BADCFG_TITLE, PANEL_BADCFG_TEXT)
        return {"contents": [{"uri": uri, "mimeType": PANEL_MIME, "text": text}]}
    port, token = target
    if not _probe_admin(port):
        text = _panel_notice(PANEL_STOP_TITLE, PANEL_STOP_TEXT)
        return {"contents": [{"uri": uri, "mimeType": PANEL_MIME, "text": text}]}
    if not _sandbox_cors_open(port):
        text = _panel_notice(PANEL_CORSA_TITLE, PANEL_CORSA_TEXT)
        return {"contents": [{"uri": uri, "mimeType": PANEL_MIME, "text": text}]}
    ok, html = _fetch_panel(port, token)
    if not ok:
        text = _panel_notice(PANEL_STOP_TITLE, PANEL_STOP_TEXT)
        return {"contents": [{"uri": uri, "mimeType": PANEL_MIME, "text": text}]}
    # 处理三：占位符还在、或令牌没出现在页面里（管理台不认令牌时占位符被换成
    # 空串 = 锁定态页面）→ 不当正常页面返回，改回令牌不对提示页。
    if PANEL_TOKEN_MARK in html or token not in html:
        text = _panel_notice(PANEL_BADTK_TITLE, PANEL_BADTK_TEXT)
        return {"contents": [{"uri": uri, "mimeType": PANEL_MIME, "text": text}]}
    html = _with_base(html, port)
    html = _with_handshake(html)
    return {"contents": [{"uri": uri, "mimeType": PANEL_MIME, "text": html,
                          "_meta": _panel_meta(port)}]}


# ---------------- MCP stdio 协议 ----------------

def handle(req):
    method = req.get("method")
    rid = req.get("id")
    if method == "initialize":
        # 协议版本：客户端带日期形版本就回显它，否则按宿主内置 SDK 的日期形版本
        asked = str((req.get("params") or {}).get("protocolVersion") or "")
        version = asked if _DATE_VERSION_RE.match(asked) else PANEL_PROTOCOL_VERSION
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "qq-bot", "version": "0.2.1"}}}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None  # 通知无响应
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOL_DEFS}}
    if method == "tools/call":
        name = (req.get("params") or {}).get("name")
        args = (req.get("params") or {}).get("arguments") or {}
        fn = TOOL_MAP.get(name)
        if not fn:
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": "未知工具: %s" % name}],
                "isError": True}}
        try:
            r = fn(args)
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": json.dumps(r, ensure_ascii=False)[:4000]}],
                "isError": bool(r.get("ok") is False)}}
        except Exception as e:
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": "工具执行异常: %r" % e}],
                "isError": True}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"resources": [
            {"uri": PANEL_URI, "name": "panel.html", "mimeType": PANEL_MIME,
             "_meta": _panel_meta(_panel_port_hint())}]}}
    if method == "resources/read":
        uri = (req.get("params") or {}).get("uri")
        r = _read_panel(uri if isinstance(uri, str) else "")
        if "contents" in r:
            return {"jsonrpc": "2.0", "id": rid, "result": r}
        return {"jsonrpc": "2.0", "id": rid, "error": r}
    if rid is not None:
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32601, "message": "method not found: %s" % method}}
    return None


def main():
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        try:
            resp = handle(req)
        except Exception as e:  # 协议层兜底：绝不让服务器进程崩溃
            resp = {"jsonrpc": "2.0", "id": req.get("id"),
                    "error": {"code": -32603, "message": repr(e)}}
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
