"""qq_admin_ui.py — QQ 机器人管理 UI（本机 Web 界面）

浏览器打开 http://127.0.0.1:39765 ：
  - 状态：daemon / agent / NapCat 连接、账号、统计、模型链降级状态
  - 模型：降级链排序编辑、暂停/恢复机器人
  - 人设/风格卡：在线编辑 personas/current.md 与 styles/current_style.md
  - 记忆：memory_stream.jsonl 浏览与清空
  - 表情包：仓库清单

安全模型：仅绑定 127.0.0.1；所有读写文件路径均为模块级常量；
不做鉴权（回环绑定 + 本机单用户场景），勿将端口暴露到局域网。

用法：python qq_admin_ui.py [--port 39765] [--daemon-port 39763] [--agent-port 39764]
"""

import argparse
import errno
import hmac
import http.client
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import qq_common as C
import qq_evolved
import qq_memory
import qq_proctree
import qq_sandbox
import qq_services as S

DATA_DIR = C.DATA_DIR
TOKEN_PATH = os.path.join(DATA_DIR, "token")
API_KEY_PATH = os.path.join(DATA_DIR, "zhipu_api_key")
MODEL_CHAIN_PATH = os.path.join(DATA_DIR, "model_chain.json")
MODEL_ROUTES_PATH = os.path.join(DATA_DIR, "model_routes.json")
GROUPS_PATH = os.path.join(DATA_DIR, "group_whitelist.json")
GROUP_MODES_PATH = os.path.join(DATA_DIR, "group_reply_modes.json")
PRIVATE_CONFIG_PATH = os.path.join(DATA_DIR, "private_config.json")
REPLY_CONFIG_PATH = os.path.join(DATA_DIR, "reply_config.json")
PERSONA_COLLECTION_PATH = os.path.join(DATA_DIR, "personas", "collection.json")
STYLE_PATH = os.path.join(DATA_DIR, "styles", "current_style.md")
MEMORY_STREAM_PATH = os.path.join(DATA_DIR, "memory_stream.jsonl")
KEYS_PATH = os.path.join(DATA_DIR, "api_keys.json")
SANDBOX_STATE_PATH = os.path.join(DATA_DIR, "sandbox_state.json")
STICKERS_PATH = os.path.join(DATA_DIR, "stickers.json")
STICKER_USES_PATH = os.path.join(DATA_DIR, "sticker_uses.json")
EVOLVED_PATH = os.path.join(DATA_DIR, "styles", "evolved.json")
PERSONA_ROUTES_PATH = os.path.join(DATA_DIR, "persona_routes.json")
MEMBER_PROFILES_PATH = os.path.join(DATA_DIR, "member_profiles.json")


def _mp_write(members):
    d = load_json_const(MEMBER_PROFILES_PATH, {})
    if not isinstance(d, dict):
        d = {}
    d["members"] = members
    write_const(MEMBER_PROFILES_PATH, json.dumps(d, ensure_ascii=False, indent=2))
STICKERS_ROOT = pathlib.Path(os.path.join(DATA_DIR, "stickers"))
WS_TOKEN_PATH = os.path.join(DATA_DIR, "ws_token")
UI_TOKEN_PATH = os.path.join(DATA_DIR, "ui_token")


def _app_icon_png():
    """返回应用图标 PNG 路径（只读定位，不创建、不复制任何文件）。
    定位顺序同 qq_app._asset_dir()：打包后 sys._MEIPASS（或 exe 目录）/assets/icon.png；
    源码运行时 C.SCRIPTS_DIR 上级/assets/icon.png；均缺失时回退 C.DATA_DIR/assets/app_icon.png；
    仍找不到返回空串。"""
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", None) or os.path.dirname(
            os.path.abspath(sys.executable))
        asset_dir = os.path.join(base, "assets")
    else:
        asset_dir = os.path.join(os.path.dirname(C.SCRIPTS_DIR), "assets")
    for p in (os.path.join(asset_dir, "icon.png"),
              os.path.join(C.DATA_DIR, "assets", "app_icon.png")):
        if os.path.isfile(p):
            return p
    return ""


def _page_js_path():
    """返回管理台页面脚本 ui-page.js 的路径（只读定位，不创建、不复制任何文件）。
    定位顺序同 _app_icon_png()：打包后 sys._MEIPASS（或 exe 目录）/assets/ui-page.js；
    源码运行时 C.SCRIPTS_DIR 上级/assets/ui-page.js；找不到返回空串。"""
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", None) or os.path.dirname(
            os.path.abspath(sys.executable))
        p = os.path.join(base, "assets", "ui-page.js")
    else:
        p = os.path.join(os.path.dirname(C.SCRIPTS_DIR), "assets", "ui-page.js")
    return p if os.path.isfile(p) else ""


def _page_js_text():
    """读页面脚本文本（UTF-8）。路径/文件缺失或读失败返回空串，
    调用方（/ui-page.js 与整页内联版）据此回 500 JSON（UI_PAGE_JS_MISSING）。"""
    p = _page_js_path()
    if not p:
        return ""
    try:
        return pathlib.Path(p).read_text(encoding="utf-8")
    except OSError:
        return ""


def ui_token():
    """管理台访问令牌：首次读取时生成（32 位十六进制）。
    窗口由 qq_app 携带 ?tk= 打开；浏览器直开需手动解锁（防本机网页 CSRF 打本地接口）。
    读取失败（OSError）不重新生成——一次读失败就换令牌会让所有已打开页面全部失效；
    只有「文件不存在」和「内容损坏（不足 24 位）」才生成并覆盖。"""
    import secrets as _secrets
    try:
        t = pathlib.Path(UI_TOKEN_PATH).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        t = ""
    # 其余 OSError（权限/占用等）原样往上抛，绝不覆盖已有令牌
    if len(t) >= 24:
        return t
    t = _secrets.token_hex(16)
    pathlib.Path(DATA_DIR).mkdir(parents=True, exist_ok=True)
    pathlib.Path(UI_TOKEN_PATH).write_text(t, encoding="utf-8")
    return t


# ---- 管理台安全辅助：密钥不回传页面（GET 打码）+ 请求体上限 ----

def _secret_set(v):
    """「已配置」判断：原值去掉首尾空白后非空。GET 只回布尔，不回原值。"""
    return bool(str(v or "").strip())


_URL_CRED_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*://)[^/@]*@")


def _mask_url_cred(u):
    """URL 打码：仅把 ://用户:密码@ 一段换成 //***@，其余原样；无凭据原样返回。"""
    return _URL_CRED_RE.sub(r"\1***@", str(u or ""), count=1)


def _voice_cfg_public(v):
    """语音配置的对外副本（GET /api/voice/meta、保存后的回包都用它）：
    三个 Key 只回 <键名>_set 布尔；接口地址打码；其余原样。"""
    d = dict(v or {})
    for k in ("zhipu_key", "sf_key", "custom_key"):
        d[k + "_set"] = _secret_set(d.get(k))
        d.pop(k, None)
    d["custom_base"] = _mask_url_cred(d.get("custom_base"))
    return d


def _sticker_pool_ok(pool):
    """表情包库名（用作子目录名）：禁路径分隔符/Windows 保留字符/控制字符/../
    首尾点空格与单独的点；汉字、字母、数字、空格、下划线、短横线、emoji 放行。
    例外："_zcode"（ZCode 工具 qq_sticker_add 的入库池）放行；其余 "_" 开头
    的名字照旧拒绝（那是元数据键的命名空间，如 _settings）。"""
    p = str(pool or "")
    if not p or len(p) > 40 or p == "." or (p.startswith("_") and p != "_zcode"):
        return False
    if any(c in p for c in '/\\:*?"<>|'):
        return False
    if any(ord(c) < 32 or 0x7F <= ord(c) <= 0x9F for c in p):
        return False
    if ".." in p or p[0] in ". " or p[-1] in ". ":
        return False
    return True


# 请求体上限：现有合法请求体最大是表情包上传（8MB 图 → base64 约 10.7MB，
# 外加 JSON 包装），取其上、默认 64MB。超过直接 413。
_MAX_BODY_BYTES = 64 * 1024 * 1024
# 取公网网页内容的默认上限（U-3b 提常量）：_http_get_public 未指定 max_bytes
# 时单次下载最多读这么多字节（识图取图等调用另有自己的上限，不走这里）
_PUBLIC_FETCH_MAX_BYTES = 8 * 1024 * 1024
# 表情包上传单张图片上限（U-3b 提常量）：base64 解码后的原始字节数
_STICKER_UPLOAD_MAX_BYTES = 8 * 1024 * 1024
# /api/reply-config 里带合法范围的那几个键（qq_common.ARCH_V2_RANGES）在报错文案里的
# 叫法，与设置页上的叫法一致；新增范围键时在这里补一条，没补的按键名报
_ARCH_V2_RANGE_NAMES = {"hist_lines": "历史行数", "hist_budget_chars": "历史字符预算",
                        "vision_shrink_max_side": "缩图边长"}


class _BodyError(Exception):
    """请求体非法（超大/坏 JSON/非对象）：由 do_POST 捕获转 _reply。"""

    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code
        self.msg = msg

DEFAULT_UI_PORT = 39765
DEFAULT_DAEMON_PORT = 39763
DEFAULT_AGENT_PORT = 39764

PORTS = {"daemon": DEFAULT_DAEMON_PORT, "agent": DEFAULT_AGENT_PORT}


def _agent_port():
    """agent 管理口实际端口：配置优先（自定义端口场景代理打错机的根因）。"""
    try:
        return int(C.load_app_config().get("agent_admin_port",
                                           PORTS["agent"]))
    except (TypeError, ValueError):
        return PORTS["agent"]


def _daemon_port():
    try:
        return int(C.load_app_config().get("daemon_port", PORTS["daemon"]))
    except (TypeError, ValueError):
        return PORTS["daemon"]

# 最近一次「启动机器人」任务的实时状态（内存态，UI 进程内）
# 必须 RLock：启动 worker 在 with _boot_lock 块内调 _boot_state_persist()
# （persist 自己也要拿锁）——普通 Lock 不可重入 → 启动一结束就自死锁且
# 永久持锁，power/status、runlog 全挂（0.1.15 状态页打不开的根因）
_boot_lock = threading.RLock()
_boot_state = {"running": False, "done": False, "failed": False,
               "started_at": 0.0, "final": "", "steps": []}

def _boot_state_persist():
    """把最近一次启动任务结果写盘——UI 重启后状态页仍能看到失败原因。"""
    try:
        with _boot_lock:
            data = {"failed": _boot_state["failed"], "final": _boot_state["final"],
                    "done": _boot_state["done"], "running": False,
                    "steps": _boot_state["steps"][-40:], "ts": time.time()}
        write_const(os.path.join(DATA_DIR, "boot_state.json"),
                    json.dumps(data, ensure_ascii=False))
    except Exception:
        pass


def _boot_state_resolve_if_recovered():
    """上次启动若因「账号未登录」失败、而此刻 WS 已连上（扫码完成后
    daemon 自动重连成功），把启动记录标记为已恢复——运行日志/状态页的
    「启动失败」红字不再残留吓人（历史过程行保留，仅终态改为已恢复）。"""
    with _boot_lock:
        if not _boot_state["failed"] or _boot_state["running"]:
            return
        if "未登录" not in str(_boot_state.get("final") or ""):
            return
        _boot_state["failed"] = False
        _boot_state["final"] = "已恢复：登录成功，组件全部在线（此前启动时的登录等待失败已解决）"
        _boot_state["steps"] = (_boot_state.get("steps") or [])[-40:] + [{
            "ts": time.time(), "component": "napcat",
            "ok": True, "message": "检测到 WS 已连接——账号登录成功，启动失败标记自动解除"}]
        _boot_state_persist()


def _boot_state_load():
    """UI 刚启动、内存态为空时，从盘上恢复最近一次启动结果。"""
    try:
        d = json.loads(read_const(os.path.join(DATA_DIR, "boot_state.json"), "{}"))
        if isinstance(d, dict) and d.get("final"):
            with _boot_lock:
                if not _boot_state["steps"] and not _boot_state["running"]:
                    _boot_state.update({"steps": d.get("steps") or [],
                                        "failed": bool(d.get("failed")),
                                        "done": bool(d.get("done")),
                                        "final": str(d.get("final"))[:200],
                                        "running": False})
    except Exception:
        pass


# NapCat 活性看门狗（UI 进程内运行：能调 power_off/on 做整机恢复而不自杀）
_wd_lock = threading.Lock()
_wd_state = {"events": [], "strikes": 0, "last_check": 0.0, "busy": False,
             "last_result": "", "last_comp": 0.0, "last_full": 0.0,
             "full_times": []}

# 最近一次「检查更新」结果（内存缓存；只在用户点检查或自动检查时刷新）
_update_lock = threading.Lock()
_update_cache = {}


def _wd_event(kind, detail):
    with _wd_lock:
        _wd_state["events"].insert(0, {"ts": time.time(), "kind": kind,
                                       "detail": str(detail)[:200]})
        del _wd_state["events"][20:]


def _wd_notify_owner(cfg, text):
    """尽力把看门狗事件私聊告知主人（daemon 可用才会成功，失败忽略）。"""
    owner = str(cfg.get("owner_qq") or "").strip()
    if not owner:
        return
    try:
        token = read_const(TOKEN_PATH)
        conn = http.client.HTTPConnection("127.0.0.1", _daemon_port(), timeout=8)
        body = json.dumps({"chat_type": "private", "chat_id": owner,
                           "texts": [text]}, ensure_ascii=False).encode("utf-8")
        conn.request("POST", "/send", body, {"Content-Type": "application/json",
                                             "X-QQBot-Token": token})
        conn.getresponse().read()
        conn.close()
    except Exception:
        pass


def _wd_recover(cfg, scope="components"):
    """自动恢复。scope:
      components = 只补启没在跑的本程序组件（绝不动 QQ/NapCat，避免反复登录触发风控）
      full       = 整机电源周期（NapCat+daemon+agent）——仅用于 WS 半死（TCP 在但不推事件）
    带冷却：components 5 分钟内不重复；full 15 分钟内不重复且每小时最多 3 次。
    """
    now = time.time()
    with _wd_lock:
        if _wd_state["busy"]:
            return "上一次恢复仍在进行"
        if scope == "full":
            if now - _wd_state.get("last_full", 0) < 900:
                return "整机恢复冷却中，跳过"
            recent = [t for t in _wd_state.get("full_times", []) if now - t < 3600]
            if len(recent) >= 3:
                _wd_state["last_result"] = "整机恢复过于频繁（1 小时 3 次），已暂停自动恢复，请人工检查"
                return _wd_state["last_result"]
        elif now - _wd_state.get("last_comp", 0) < 300:
            return "补启冷却中，跳过"
        _wd_state["busy"] = True
    try:
        if scope == "full":
            S.power_off(cfg, include_napcat=True)
            time.sleep(2)
            notes = S.power_on(cfg)
            if S.protocol_backend(cfg) == "external_ws":
                # 外部协议端不在本机：整机恢复只重启本程序组件、重连外部地址
                #（没有 NapCat 可重启，也没有码可扫）——按 power_on 发出的
                # component="external" 那条结果判成功
                ok = any(n.get("component") == "external" and n.get("ok")
                         for n in notes)
                result = "WS 半死：已重启组件并重连外部协议端" + (
                    "（成功）" if ok else "（连接未就绪，看启动记录）")
            else:
                ok = any(n.get("component") == "napcat" and n.get("ok") for n in notes)
                result = "WS 半死：已整机重启 NapCat 与组件" + ("（成功）" if ok else "（WS 未就绪，可能需扫码）")
            with _wd_lock:
                _wd_state["last_full"] = time.time()
                _wd_state["full_times"] = recent + [time.time()]
            _wd_notify_owner(cfg, "看门狗：" + result)
        else:
            parts = []
            if not S.port_open(_daemon_port()):
                parts.append(S.ensure_daemon(cfg))
            if not S.port_open(_agent_port()):
                parts.append(S.ensure_agent(cfg))
            result = "已补启组件（未动 QQ）：" + ("；".join(p for p in parts if p) or "无需补启")
            with _wd_lock:
                _wd_state["last_comp"] = time.time()
        _wd_event("recover", result)
        return result
    finally:
        with _wd_lock:
            _wd_state["busy"] = False


# 「调不到模型」的中文一句话与处置提示。与状态页红卡的 _mhCn/_mhHint 键一致
# 同义：页面文案在 JS 侧拼，私聊文案在 Python 侧拼，改一边记得对齐另一边。
_MH_CN = {
    "api_host_blocked": "模型服务的域名被解析到非公网地址（多半是代理的 TUN 模式）",
    "dns_failed": "模型服务域名解析失败",
    "auth": "模型服务鉴权失败或密钥无效、欠费",
    "rate_limit": "模型服务限流或并发超限",
    "network": "连接模型服务失败（网络异常）",
    "server": "模型服务端故障（5xx）",
    "model_chain_cooling": "模型链全部条目都在冷却",
    "budget": "单次调用预算耗尽",
    "other": "未知错误",
}
_MH_HINT = {
    "api_host_blocked": "多半是代理软件开了 TUN 模式（假 IP）：关掉 TUN 模式，或把模型服务的域名加进代理的 fake-ip 过滤名单",
    "dns_failed": "检查网络与 DNS",
    "auth": "到模型管理里检查密钥是否有效、是否欠费",
    "rate_limit": "等一会儿或降低并发",
    "network": "检查网络；如果是代理软件的 TUN 模式，关掉试试",
    "server": "模型服务端故障，稍等；可临时把模型链里别的条目排到前面",
    "model_chain_cooling": "全部条目都在冷却，稍等；可在模型管理里点「立即使用」",
    "budget": "服务端不稳时段超时的单条会被放弃，稍等自恢复；持续出现可在模型链设置里加大输出预算",
    "other": "到「运行日志」页看最近一次报错原文",
}

# 同一次故障只报一次的记忆（按 first_fail_ts 认故障；ok 恢复即清除）
_mh_alert_lock = threading.Lock()
_mh_alert_state = {"alerted_ts": None, "recovered": False}


def _wd_model_health(cfg):
    """巡检末尾追加的一步：agent 还调不调得到模型（2026-11-29 故障防复发——
    组件巡检只看「在不在跑、WS 通不通」，看不见「调不调得到模型」：域名被
    代理 TUN 模式解析成假 IP，收到 2519 条回 0 条，十几小时无人知晓）。

    health.ok 为假且 first_fail_ts 距今 ≥180 秒 → 私聊主人一次；同一次故障
    按 first_fail_ts 记忆只报一次，ok 恢复后清除，报过警的再补一声「已恢复」。
    只告警：不进 _wd_recover、不动 strikes——调不到模型是网络或密钥的问题，
    重启机器人没用，重启 NapCat 还可能再触发风控。
    agent 不可达（状态未知）时本轮不判定。"""
    r = proxy_get("127.0.0.1", _agent_port(), "/admin/status",
                  read_const(TOKEN_PATH), timeout=4)
    if not r.get("ok"):
        return
    h = r.get("health") or {}
    notify = None
    with _mh_alert_lock:
        if h.get("ok"):
            if _mh_alert_state["alerted_ts"] is not None:
                notify = "recovered"
            _mh_alert_state["alerted_ts"] = None
            _mh_alert_state["recovered"] = False
        else:
            ff = h.get("first_fail_ts")
            try:
                ff = float(ff)
            except (TypeError, ValueError):
                return
            if time.time() - ff >= 180 and _mh_alert_state["alerted_ts"] != ff:
                _mh_alert_state["alerted_ts"] = ff
                _mh_alert_state["recovered"] = False
                notify = "fail"
    if notify == "fail":
        cat = str(h.get("category") or "other")
        _wd_notify_owner(
            cfg, "看门狗：机器人调不到模型（%s），收到消息也回不了。%s"
            % (_MH_CN.get(cat, _MH_CN["other"]), _MH_HINT.get(cat, _MH_HINT["other"])))
    elif notify == "recovered":
        _wd_notify_owner(cfg, "看门狗：机器人已恢复调用模型。")


def _wd_check_once():
    """单次健康检查。返回 (healthy, detail)。连续异常累计 strikes，达阈值动作。

    分级：只有 daemon 活着但动作通道没响应（WS 半死）才值得重启 QQ；
    daemon 不在跑/没连上，最多补启组件，绝不为此重启 NapCat。
    """
    cfg = C.load_app_config()
    if not cfg.get("watchdog_enabled"):
        return True, "disabled"
    with _boot_lock:
        if _boot_state["running"]:
            return True, "boot-in-progress"
    daemon_up = S.port_open(_daemon_port())
    if S.protocol_backend(cfg) == "external_ws":
        napcat_up = False  # 外部协议端不在本机：没有 6099 可探测，也不该把组件拉起来
    else:
        napcat_up = S.port_open(6099)
    if not daemon_up and not napcat_up:
        with _wd_lock:  # 用户主动停止的全部组件：不算故障
            _wd_state["strikes"] = 0
        return True, "all-stopped"
    healthy, detail, scope = True, "", "components"
    if daemon_up:
        r = proxy_get("127.0.0.1", _daemon_port(), "/status",
                      read_const(TOKEN_PATH), timeout=4)
        if not r.get("ok"):
            healthy, detail = False, "daemon /status 异常"
        elif not r.get("ws_connected"):
            healthy, detail = False, "WS 未连接（daemon 会自动重连）"
            # daemon 新版带 ws_error（断开原因分类）时给一句短语，告警里能看出
            # 是协议端没在跑还是令牌不对；没有该字段或属普通断线（connection）
            # 时维持原文案。只改文案：恢复动作、分级、strikes 一律不动。
            _we = r.get("ws_error")
            _we_cn = {"authentication": "令牌不一致", "refused": "协议端没有在运行",
                      "handshake": "握手失败", "timeout": "连接超时",
                      "tls": "证书校验失败", "config": "地址或令牌格式不对"}.get(_we) \
                if isinstance(_we, str) else None
            if _we_cn:
                detail = "WS 未连接（%s；daemon 会自动重连）" % _we_cn
        elif r.get("ws_alive") is False:  # 老版本 daemon 无此字段时不误报
            healthy, detail = False, "WS 半死（动作通道无响应）"
            scope = "full"
        if r.get("ws_connected"):
            _boot_state_resolve_if_recovered()
    else:
        healthy, detail = False, "daemon 未运行（NapCat 仍在线）"
    if healthy:
        with _wd_lock:
            _wd_state["last_check"] = time.time()
            _wd_state["strikes"] = 0
            _wd_state["last_result"] = "正常"
        # 组件全正常也要看「调不调得到模型」（2026-11-29 故障正是这种形态）
        _wd_model_health(cfg)
        return True, "ok"
    with _wd_lock:
        _wd_state["last_check"] = time.time()
        _wd_state["strikes"] += 1
        strikes = _wd_state["strikes"]
    _wd_event("alert", "第 %d 次探测异常：%s" % (strikes, detail))
    if strikes >= 2:
        mode = str(cfg.get("watchdog_mode") or "auto")
        if mode == "auto":
            result = _wd_recover(cfg, scope)
            with _wd_lock:
                _wd_state["strikes"] = 0
                _wd_state["last_result"] = result
            _wd_model_health(cfg)
            return False, result
        _wd_notify_owner(cfg, "看门狗：检测到机器人推送异常（%s）。当前为仅告警模式，请到控制台手动重启。" % detail)
        with _wd_lock:
            _wd_state["last_result"] = "告警：%s" % detail
    _wd_model_health(cfg)
    return healthy, detail


def _svc_out(line):
    """UI 服务进程的结构化日志（stdout 由启动方重定向到服务日志文件）。
    注意：qq_admin_ui 不 import qq_daemon（那边是 daemon 进程的东西）——
    _gsv_autostart 曾误调 daemon 的 out() → NameError 被双层 except 吞掉，
    自启动线程无声死亡（配置开着也从没真正拉起过引擎）。"""
    print("[%s] %s" % (time.strftime("%H:%M:%S"), line), flush=True)


def _gsv_autostart():
    """应用启动时可选拉起本地语音引擎（voice.gsv_autostart，默认关）。
    模型加载阻塞最多 2 分钟，独立线程不拖慢 UI 服务。"""
    time.sleep(8)
    try:
        import qq_tts as _T
        cfg = _T.voice_cfg()
        if not cfg.get("gsv_autostart"):
            return
        st = _T.gsv_status(cfg, ours=False)
        if st.get("running"):
            return
        _svc_out("GSV_AUTOSTART launching engine…")
        r = _T.gsv_start(cfg)
        _svc_out("GSV_AUTOSTART %s"
                 % ("ok" if r.get("ok") else "fail: %s" % r.get("error", "")))
    except Exception as e:
        try:
            _svc_out("GSV_AUTOSTART error %r" % e)
        except Exception:
            pass


def _auto_update_check():
    """启动后后台检查一次新版本（只提示，不安装）。"""
    time.sleep(20)
    try:
        cfg = C.load_app_config()
        if not cfg.get("update_check", True):
            return
        import qq_update as U
        info = U.check(cfg)
        if info.get("ok"):
            with _update_lock:
                _update_cache.clear()
                _update_cache.update(info)
            if info.get("newer"):
                _wd_event("info", "发现新版本 %s（「关于」页可一键更新）" % info.get("latest"))
    except Exception:
        pass


def _watchdog_loop():
    while True:
        try:
            cfg = C.load_app_config()
            interval = int(cfg.get("watchdog_interval") or 120)
            interval = max(60, min(600, interval))
        except Exception:
            interval = 120
        time.sleep(interval)
        try:
            _wd_check_once()
        except Exception:
            pass


PAGE = r"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<title>ZCode QQ机器人</title>
<link rel="icon" type="image/png" href="/app-icon.png">
<style>
:root{
--bg:#fafafa;--side:#f5f5f5;--card:#ffffff;--fg:#404040;--dim:#737373;--line:#0a0a0a1a;--line2:#0a0a0a33;
--btn:#0a0a0a;--btn-hover:#262626;--btn-fg:#fafafa;
--nav-on:#e5e5e5;--fg-strong:#0a0a0a;
--acc:#0ea5e9;--acc-strong:#0284c7;--acc-soft:#f0f9ff;--acc-border:#7dd3fc;
--ok:#16a34a;--ok-bg:#f0fdf4;--err:#dc2626;--err-bg:#fef2f2;
--warn:#a16207;--input:#ffffff;--input-focused:#fafafa;--tint:#f5f5f5;--shadow:none;--border:#0a0a0a1a;
}
[data-theme="dark"]{
--bg:#171717;--side:#0a0a0a;--card:#262626;--fg:#e5e5e5;--dim:#a3a3a3;--line:#fafafa1a;--line2:#fafafa4d;
--btn:#fafafa;--btn-hover:#e5e5e5;--btn-fg:#0a0a0a;
--nav-on:#3f3f3f;--fg-strong:#fafafa;
--acc:#38bdf8;--acc-strong:#38bdf8;--acc-soft:#0c2a3d;--acc-border:#155e75;
--ok:#4ade80;--ok-bg:#052e16;--err:#f87171;--err-bg:#450a0a;
--warn:#facc15;--input:#262626;--input-focused:#171717;--tint:#2f2f2f;--shadow:none;--border:#fafafa1a;
}
*{box-sizing:border-box;margin:0}
html,body{height:100%}
body{background:var(--bg);color:var(--fg);font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI","Microsoft YaHei",system-ui,sans-serif;font-size:14px;-webkit-font-smoothing:antialiased}
#app{display:flex;min-height:100vh}
#side{width:212px;flex:none;background:var(--side);border-right:1px solid var(--line);padding:20px 14px;display:flex;flex-direction:column;gap:6px;position:sticky;top:0;height:100vh;overflow-y:auto}
.brand{display:flex;gap:10px;align-items:center;padding:2px 8px 16px}
.brand-mark{width:30px;height:30px;flex:none;border-radius:8px;background:var(--btn);display:flex;align-items:center;justify-content:center}
.brand-mark img{width:100%;height:100%;object-fit:contain;display:block;border-radius:inherit}
.brand b{font-size:14.5px;letter-spacing:.2px;display:block}
.brand .k{font-size:11px;margin-top:1px}
#nav{display:flex;flex-direction:column;gap:2px}
#nav button{display:flex;align-items:center;gap:9px;background:none;color:var(--dim);border:0;padding:9px 12px;border-radius:8px;cursor:pointer;font-size:13.5px;text-align:left;font-family:inherit;transition:color .15s,background .15s}
#nav button:hover{color:var(--fg);background:var(--tint)}
#nav button.on{color:var(--fg-strong);background:var(--nav-on);font-weight:600}
#nav button::before{content:"";width:5px;height:5px;border-radius:50%;background:currentColor;opacity:.45;flex:none}
#nav button.on::before{opacity:1}
.side-foot{margin-top:auto;padding:8px;display:flex;flex-direction:column;gap:8px}
#themebtn{display:flex;align-items:center;justify-content:center;gap:7px;background:none;border:1px solid var(--line2);color:var(--dim);border-radius:8px;padding:7px 10px;cursor:pointer;font-size:12.5px;font-family:inherit}
#themebtn:hover{color:var(--fg);border-color:var(--dim)}
#themebtn svg{width:14px;height:14px;flex:none}
#main{flex:1;min-width:0;padding:26px 34px 48px;max-width:1100px}
h2{font-size:19px;font-weight:600;margin-bottom:4px;letter-spacing:.2px}
.sub{color:var(--dim);font-size:12.5px;margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin-bottom:14px;box-shadow:var(--shadow)}
.card .k{margin-bottom:4px}
.kv{display:flex;gap:22px;flex-wrap:wrap;font-size:13px}
.kv>div{min-width:150px}
.k{color:var(--dim);font-size:12.5px}
.badge{padding:2.5px 10px;border-radius:20px;font-size:12px;display:inline-block}
.b-ok{background:var(--ok-bg);color:var(--ok)}.b-bad{background:var(--err-bg);color:var(--err)}.b-warn{background:var(--warn-bg,var(--tint));color:var(--warn)}
textarea{width:100%;min-height:260px;background:var(--input);color:var(--fg);border:1px solid var(--line2);border-radius:8px;padding:10px;font-family:Consolas,monospace;font-size:13px;resize:vertical}
textarea:focus,input:focus,select:focus{outline:2px solid var(--line2);border-color:var(--fg-strong)}
input,select{background:var(--input);color:var(--fg);border:1px solid var(--line2);border-radius:7px;padding:6px 10px;font-family:inherit;font-size:13.5px}
input:focus{background:var(--input-focused)}
/* checkbox 自绘（appearance:none）：box-sizing:border-box 全局下显式 content-box +
   清掉通用 input 的 padding 继承，保证任何上下文里都是精确正方形 */
input[type=checkbox]{appearance:none;-webkit-appearance:none;box-sizing:content-box;width:16px;height:16px;padding:0;border:1.5px solid #cbd5e1;border-radius:4px;background:var(--input);vertical-align:-3px;cursor:pointer;position:relative;flex:none;margin:0;outline:none}
input[type=checkbox]:hover{border-color:var(--btn)}
input[type=checkbox]:checked{background:var(--btn);border-color:var(--btn)}
input[type=checkbox]:checked::after{content:"";position:absolute;inset:0;margin:auto;width:4px;height:8px;border:solid #fff;border-width:0 2px 2px 0;transform:rotate(45deg)}
input[type=checkbox]:disabled{opacity:.5;cursor:not-allowed}
input[type=radio]{accent-color:var(--btn);width:15px;height:15px;vertical-align:-2px}
input[type=range]{accent-color:var(--btn);padding:0;border:0;background:none}
button.act{background:var(--btn);color:var(--btn-fg);border:0;padding:8px 18px;border-radius:7px;cursor:pointer;margin-top:8px;font-family:inherit;font-size:13.5px;transition:background .15s}
button.act:hover{background:var(--btn-hover)}
button.act:not(.ghost):active{transform:translateY(1px)}
button.ghost{background:none;border:1px solid var(--line2);color:var(--fg)}
button.ghost:hover{background:var(--tint);background-color:var(--tint)}
button.ghost.danger{color:var(--err)}
label{color:var(--fg);display:inline-flex;align-items:center;gap:6px}
.chain{display:flex;flex-direction:column;gap:6px;max-width:680px}
.chain .row{display:flex;gap:8px;align-items:center;background:var(--tint);border:1px solid transparent;padding:7px 12px;border-radius:8px}
.chain .row .no{color:var(--dim);width:22px;font-size:12.5px}
.chain .row.cool{opacity:.45}
/* 行内按钮/状态不被长摘要压缩；摘要超长用省略号，避免「编辑」竖排 */
.chain .row button.act{flex:0 0 auto;white-space:nowrap;margin-top:0}
.chain .row .mono{white-space:nowrap}
table{width:100%;border-collapse:collapse;font-size:13px}
td,th{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left}
th{color:var(--dim);font-weight:normal;font-size:12.5px}
tr:last-child td{border-bottom:0}
/* 记忆表：固定列宽防长文本撑爆，内容列强制换行（宽度按最宽真实内容校准） */
table.memtbl{table-layout:fixed}
table.memtbl th:nth-child(1){width:112px}
table.memtbl th:nth-child(2){width:52px}
table.memtbl th:nth-child(3){width:112px}
table.memtbl th:nth-child(5){width:144px}
table.memtbl td:nth-child(4){word-break:break-word;white-space:pre-wrap}
table.memtbl td:nth-child(5){white-space:nowrap}
/* 画像表：列宽与流水表不同（昵称窄、画像正文宽），独立 class 防错配 */
table.proftbl{table-layout:fixed}
table.proftbl th:nth-child(1){width:110px}
table.proftbl th:nth-child(2){width:112px}
table.proftbl th:nth-child(4){width:110px}
table.proftbl th:nth-child(5){width:144px}
table.proftbl td:nth-child(3){word-break:break-word}
table.proftbl td:nth-child(4),table.proftbl td:nth-child(5){white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#toast{position:fixed;right:20px;bottom:20px;background:var(--card);border:1px solid var(--ok);color:var(--fg);padding:11px 18px;border-radius:10px;display:none;box-shadow:var(--shadow);font-size:13.5px;z-index:9999}
/* toast 必须盖过 .dlg-mask(200)/#splash(300)：弹窗里校验失败的提示曾被
   压在模糊层下面看不见（用户实测）——与 #taskbox 同层 9999 */
.mono{font-family:Consolas,monospace;font-size:12px;color:var(--dim)}
.tabular-nums{font-variant-numeric:tabular-nums}
.rmgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:10px}
.rm{border:1px solid var(--line2)!important;border-radius:10px!important;padding:13px 15px!important;cursor:pointer;transition:border-color .15s,background .15s;margin-bottom:0!important}
.rm:hover{background:var(--tint)!important}
.rm.on{border-color:var(--fg-strong)!important;background:var(--tint)!important}
.rm b{font-size:13.5px}
.rm.on b{color:var(--fg-strong)}
.master{display:flex;align-items:flex-start;gap:10px}
.master input[type=checkbox]{margin-top:2px}
/* 未保存修改提示：输入框蓝色描边；保存按钮无修改时置灰 */
input.dirty,textarea.dirty{border-color:var(--acc)!important;box-shadow:0 0 0 1px var(--acc)}
button.act:disabled{opacity:.45;cursor:default}
button.act:disabled:hover{background:var(--btn)}
.hint-save{color:var(--dim);font-size:12px;margin:-10px 0 14px;display:flex;gap:6px;align-items:center}
.hint-save::before{content:'';width:6px;height:6px;border-radius:50%;background:var(--ok);flex:none}
/* 启动闪屏（ZCode 风格品牌动画；watchdog 刷新不重播） */
#splash{position:fixed;inset:0;background:var(--bg);z-index:300;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:20px;transition:opacity .35s}
#splash.off{opacity:0;pointer-events:none}
#splash .mark{width:76px;height:76px;border-radius:17px;background:var(--btn);color:var(--btn-fg);display:flex;align-items:center;justify-content:center;animation:spIn .5s cubic-bezier(.2,.9,.3,1.25)}
#splash .mark img{width:100%;height:100%;object-fit:contain;display:block;border-radius:inherit}
#splash .nm{color:var(--fg);font-size:15px;letter-spacing:.5px;animation:spFade .45s .18s both}
#splash .bar{width:180px;height:3px;background:var(--tint);border-radius:2px;overflow:hidden;animation:spFade .45s .25s both}
#splash .bar i{display:block;height:100%;background:var(--btn);width:0;animation:spBar .75s .2s ease-out forwards}
@keyframes spIn{from{opacity:0;transform:scale(.55)}to{opacity:1;transform:scale(1)}}
@keyframes spFade{from{opacity:0;transform:translateY(5px)}to{opacity:1;transform:none}}
@keyframes spBar{to{width:100%}}
/* 自制弹窗（替代浏览器原生 confirm/prompt，双主题自适应） */
.dlg-mask{position:fixed;inset:0;background:color-mix(in srgb,var(--fg) 22%,transparent);backdrop-filter:blur(2px);z-index:200;display:flex;align-items:center;justify-content:center;padding:24px}
.dlg{background:var(--card);border:1px solid var(--line2);border-radius:12px;width:100%;max-width:400px;padding:20px 20px 16px;animation:dlgIn .16s ease}
@keyframes dlgIn{from{opacity:0;transform:translateY(10px) scale(.98)}to{opacity:1;transform:none}}
.dlg h3{margin:0 0 8px;font-size:15px;font-weight:600;color:var(--fg-strong,var(--fg))}
.dlg .dlg-body{color:var(--dim);font-size:13px;line-height:1.6;white-space:pre-line;word-break:break-word}
.dlg input{width:100%;margin-top:12px}
.dlg .dlg-btns{display:flex;gap:8px;justify-content:flex-end;margin-top:18px}
.dlg .dlg-btns .act{margin:0}
button.act.dlg-danger{background:var(--err);color:#fff}
[data-theme="dark"] button.act.dlg-danger{color:#450a0a}
button.act.dlg-danger:hover{background:var(--err);opacity:.88}
/* 白名单行内分群模式：wrap 含主行 + 参数子行 */
.gm-wrap{display:flex;flex-direction:column}
.gm-sub{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:4px 0 10px 34px;color:var(--dim);font-size:12.5px}
.dimmed{opacity:.45;pointer-events:none}
select.mini,input.mini{padding:4px 8px;font-size:12.5px}
@media (max-width:860px){#app{flex-direction:column}#side{width:100%;height:auto;position:static;flex-direction:row;align-items:center;overflow-x:auto;padding:10px 12px}#nav{flex-direction:row;flex-wrap:nowrap}#nav button{white-space:nowrap}.brand{padding:0 10px 0 4px}.side-foot{margin:0 0 0 auto}#main{padding:18px 16px 40px}.rmgrid{grid-template-columns:1fr}}
</style></head><body>
<div id="app">
<aside id="side">
 <div class="brand"><span class="brand-mark"><img src="/app-icon.png" alt="" draggable="false" onerror="this.style.display='none'"></span><div><b>ZCode QQ机器人</b><span class="k" id="headline">控制台</span></div></div>
 <nav id="nav">
  <button data-t="status" class="on">状态</button>
  <button data-t="backend">框架管理</button>
  <button data-t="runlog">运行日志</button>
  <button data-t="models">模型管理</button>
  <button data-t="sandbox">沙盒试聊</button>
  <button data-t="groups">群消息</button>
  <button data-t="gadmin">群管理</button>
  <button data-t="private">私聊消息</button>
  <button data-t="voice">语音消息</button>
  <button data-t="persona">人设与风格</button>
  <button data-t="memory">记忆</button>
  <button data-t="stickers">表情包</button>
 <button data-t="devctrl">设备操控</button>
  <button data-t="mcp">MCP 服务</button>
  <button data-t="zcode">ZCode 联动</button>
  <button data-t="plugins">插件</button>
  <button data-t="settings">设置</button>
  <button data-t="about">关于</button>
 </nav>
 <div class="side-foot">
  <button id="themebtn" onclick="cycleTheme()" title="切换外观：自动跟随系统 / 浅色 / 深色"><span id="themeico"></span><span id="themetxt">自动</span></button>
 </div>
</aside>
<main id="main">
<div id="view"></div>
</main>
</div>
<div id="toast"></div>
<div id="splash"><div class="mark"><img src="/app-icon.png" alt="" draggable="false" onerror="this.style.display='none'"></div><div class="nm">ZCode QQ机器人</div><div class="bar"><i></i></div><div class="k" id="splash-step" style="font-size:12.5px;letter-spacing:.3px;min-height:18px"></div></div>
<script src="/ui-page.js?tk=__UITOKEN__"></script></body></html>"""

# 页面脚本（WP-36 起）独立在 assets/ui-page.js：PAGE 里只剩外链标签这一处，
# 脚本内容经 GET /ui-page.js 注入令牌后随页加载；?inline=1 时由 _html 拼回
# 内联形态（侧栏面板取页用，与搬移前逐字节相同）。两个标签常量都写成拼接，
# 让这对 script 标签的字面量在源码里只出现在 PAGE 那一处：
# BOT_REPORTS/_ui_page.py 的 ui_source(...) 靠「全文只此一处」把标签换回内联
# 脚本块，供既有冒烟取单文件形态（内联块是源码里唯一一对 script 标签，
# 贪婪/非贪婪正则抠出来的都是页面脚本本身，别在注释里写完整的标签字面量）。
_UI_PAGE_TAG = ('<script src="/ui-page.js?tk=__UITOKEN__"></'
                'script>')
_UI_PAGE_CLOSE = ('</scr'
                  'ipt>')
_UI_PAGE_EOL = "\r\n" if "\r\n" in PAGE else "\n"


def _tail_lines(path, n=250):
    """读日志文件尾部 n 行（忽略读取异常，返回字符串行列表）。"""
    p = pathlib.Path(path)
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            return [ln.rstrip("\n") for ln in f.readlines()[-n:] if ln.strip()]
    except OSError:
        return []


_LINE_TS = re.compile(r"^\[(?:\d{2}-\d{2} )?(\d{2}:\d{2}:\d{2})\]\s?")


def _split_ts(ln):
    """剥离日志行首 [HH:MM:SS] 时间戳（旧日志无前缀返回空串）。"""
    m = _LINE_TS.match(ln)
    return (m.group(1), ln[m.end():]) if m else ("", ln)


def _parse_daemon_line(ln):
    """daemon.log 单行 → 展示记录 dict；AGENT_* 前缀做轻量摘要。"""
    ts, ln = _split_ts(ln)
    if ln.startswith("AGENT_EVENT "):
        try:
            ev = json.loads(ln[len("AGENT_EVENT "):])
            if not ts:
                ts = time.strftime("%H:%M:%S", time.localtime(float(ev.get("ts", 0) or 0)))
            chat = ("群%s" % ev.get("chat_id")) if ev.get("chat_type") == "group" \
                else ("私聊%s" % ev.get("chat_id"))
            trig = ev.get("trigger_reason")
            tag = "触发:%s" % trig if ev.get("triggered") else "旁观"
            text = str(ev.get("text", ""))[:48]
            return {"src": "daemon", "level": "info" if ev.get("triggered") else "dim",
                    "ts": ts,
                    "text": "[%s] %s：%s（%s）" % (chat,
                                                  ev.get("sender_name", "?"), text, tag)}
        except ValueError:
            pass
        return {"src": "daemon", "level": "dim", "ts": ts, "text": ln}
    if ln.startswith("AGENT_LOG "):
        try:
            rec = json.loads(ln[len("AGENT_LOG "):])
            msg = str(rec.get("msg", ""))
            detail = str(rec.get("detail", ""))[:80]
            if msg == "ws_connected":
                return {"src": "daemon", "level": "ok", "ts": ts, "text": "WS 已连接：%s" % detail}
            if msg == "ws_disconnected":
                return {"src": "daemon", "level": "warn", "ts": ts, "text": "WS 断开（自动重连中）：%s" % detail}
            if msg == "login":
                return {"src": "daemon", "level": "ok", "ts": ts,
                        "text": "已登录：%s(%s)" % (rec.get("nickname", "?"), rec.get("user_id", "?"))}
            return {"src": "daemon", "level": "dim", "ts": ts, "text": msg + (" " + detail if detail else "")}
        except ValueError:
            pass
    if "Traceback" in ln:
        return {"src": "daemon", "level": "err", "ts": ts, "text": "异常堆栈（详见 daemon.log）"}
    return {"src": "daemon", "level": "dim", "ts": ts, "text": ln[:200]}


def _parse_agent_lines(lines):
    """agent.log 行列表 → 展示记录列表；Python 堆栈连续段折叠为一条。"""
    out, i, n = [], 0, len(lines)
    while i < n:
        ts, ln = _split_ts(lines[i])
        if ln.startswith("Traceback"):
            j = i + 1
            cause = ""
            while j < n and (lines[j].startswith("  ") or lines[j].startswith("\t")
                             or lines[j].startswith("File ")):
                if ": " in lines[j] and not lines[j].lstrip().startswith("File"):
                    cause = lines[j].strip()
                j += 1
            out.append({"src": "agent", "level": "err", "ts": ts,
                        "text": "异常：" + (cause or "堆栈见 agent.log")[:120]})
            i = j
            continue
        if ln.startswith("AGENT_DONE "):
            out.append({"src": "agent", "level": "ok", "ts": ts, "text": "回复完成 " + ln[11:140]})
        elif ln.startswith("AGENT_SKIP "):
            out.append({"src": "agent", "level": "dim", "ts": ts, "text": "静默跳过 " + ln[11:140]})
        elif ln.startswith("AGENT_READY "):
            out.append({"src": "agent", "level": "info", "ts": ts, "text": "大脑就绪 " + ln[12:140]})
        elif ln.startswith("AGENT_MODEL_FAIL"):
            out.append({"src": "agent", "level": "warn", "ts": ts, "text": "模型失败 " + ln[17:150]})
        elif ln.startswith("AGENT_VISION_FAIL"):
            out.append({"src": "agent", "level": "warn", "ts": ts, "text": "视觉失败 " + ln[18:150]})
        elif ln.startswith("AGENT_ERROR "):
            out.append({"src": "agent", "level": "err", "ts": ts, "text": "处理失败 " + ln[12:150]})
        elif ln.startswith("AGENT_EVOLVE "):
            out.append({"src": "agent", "level": "info", "ts": ts, "text": ln[:140]})
        elif ln.startswith("AGENT_LOOP_ERROR"):
            out.append({"src": "agent", "level": "err", "ts": ts, "text": ln[:140]})
        elif ln.startswith("AGENT_SHUTDOWN"):
            out.append({"src": "agent", "level": "warn", "ts": ts, "text": "大脑已停止"})
        else:
            out.append({"src": "agent", "level": "dim", "ts": ts, "text": ln[:140]})
        i += 1
    return out


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _parse_napcat_lines(lines):
    """NapCat 控制台输出 → 运行日志条目（去 ANSI 色码；保留密钥与二维码原文）。"""
    out = []
    for ln in lines:
        s = _ANSI_RE.sub("", ln).rstrip()
        if not s:
            continue
        m = re.match(r"^(?:\d{2}-\d{2} )?(\d{2}:\d{2}:\d{2})\s+\[(\w+)\]\s*(.*)$", s)
        if m:
            lvl = {"error": "err", "warn": "warn"}.get(m.group(2), "info")
            out.append({"src": "napcat", "level": lvl,
                        "ts": m.group(1), "text": m.group(3)[:400]})
        else:
            out.append({"src": "napcat", "level": "info", "ts": "",
                        "text": s[:400]})
    return out


def collect_runlog(src="all", tail=250):
    """聚合 daemon/agent/NapCat 日志与启动任务步骤 → 展示记录列表（正序）。"""
    items = []
    if src in ("all", "daemon"):
        items += [_parse_daemon_line(ln) for ln in
                  _tail_lines(os.path.join(C.logs_dir(), "daemon.log"), tail)]
    if src in ("all", "agent"):
        items += _parse_agent_lines(
            _tail_lines(os.path.join(C.logs_dir(), "agent.log"), tail))
    if src == "napcat":
        items += _parse_napcat_lines(_tail_lines(
            str(S.napcat_console_log()), tail))
    if src in ("all", "boot"):
        _boot_state_load()
        with _boot_lock:
            steps = list(_boot_state["steps"])
            meta = {"running": _boot_state["running"], "failed": _boot_state["failed"],
                    "final": _boot_state["final"]}
        for s in steps:
            items.append({"src": "boot", "level": "info",
                          "ts": time.strftime("%H:%M:%S", time.localtime(float(s.get("ts", 0) or 0))),
                          "text": "[%s] %s" % (s.get("component", "?"), s.get("message", ""))})
        if meta["final"]:
            items.append({"src": "boot", "level": "err" if meta["failed"] else "info",
                          "ts": time.strftime("%H:%M:%S"),
                          "text": "启动任务：%s" % meta["final"]})
    return items


def read_const(path, default=""):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return default


def load_json_const(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_const(path, text):
    """写模块级常量路径文件（本文件所有写入路径均为常量）。
    首次保存时父目录可能尚不存在（如 styles/ 在第一次存风格卡前不会建）
    → 先自建目录，否则 tmp.write_text 直接抛 FileNotFoundError，旧版表现为
    前端"保存失败：网络错误"；tmp 带进程号，避免固定名被杀软反复盯上。
    os.replace 可能撞上 agent/daemon 进程的瞬时读句柄（Windows 读句柄不共享
    删除权）→ PermissionError；重试若干次后就地写兜底，避免保存必现失败。"""
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name("%s.ui.%d.tmp" % (p.name, os.getpid()))
    tmp.write_text(text, encoding="utf-8")
    for i in range(6):
        try:
            os.replace(str(tmp), str(p))
            return
        except PermissionError:
            time.sleep(0.05 * (i + 1))
    try:
        p.write_text(text, encoding="utf-8")
        tmp.unlink()
    except OSError:
        raise


# ---------------------------------------------------------------------------
# 沙盒试聊（WP-35 B 段）：/api/sandbox/* 端点的帮手、tried 标记、退出与启动
# 流程的挂接点。沙盒栈本体在 qq_sandbox（A 段）；这里只做接线与应答包装，
# 应答里不带端口、令牌、路径。
# ---------------------------------------------------------------------------

def _keys_payload():
    """/api/keys 的应答体（原来内联在 handler 里的密钥清单逻辑抽成函数）：
    「有可用密钥」的判断（_has_model_key）与沙盒 start 的 key_check 都用它，
    进程内调用、不走 HTTP。"""
    data = load_json_const(KEYS_PATH, {})
    keys = data.get("keys") if isinstance(data.get("keys"), list) else []
    primary = str(data.get("primary", "")).strip()
    # 一次性迁移：尚无备用 Key 且旧主 Key 文件存在 → 收编为 k1 并设主
    if not keys:
        legacy = ""
        try:
            with open(os.path.join(C.DATA_DIR, "zhipu_api_key"),
                      "r", encoding="utf-8") as f:
                legacy = f.read().strip()
        except OSError:
            pass
        if legacy:
            keys = [{"id": "k1", "label": "默认", "key": legacy}]
            primary = "k1"
            write_const(KEYS_PATH, json.dumps(
                {"keys": keys, "primary": primary},
                ensure_ascii=False, indent=2))
    out = []
    for e in keys:
        if isinstance(e, dict) and e.get("id"):
            k = str(e.get("key", ""))
            prov = str(e.get("provider") or "zhipu")
            out.append({"id": e["id"], "label": str(e.get("label", "")),
                        "mask": (k[:6] + "…" + k[-4:]) if len(k) > 14 else "…",
                        "primary": e["id"] == primary,
                        "provider": prov,
                        "provider_label": C.API_PROVIDERS.get(
                            prov, {}).get("label", "自定义"),
                        "base_url": str(e.get("base_url", ""))[:120]
                        if prov in ("custom", "anthropic") else ""})
    return {"ok": True, "keys": out}


def _has_model_key():
    """「有可用密钥」＝/api/keys 里 keys 列表非空（与页面引导卡第①步、
    沙盒 start 的判断同一个函数）。"""
    try:
        keys = _keys_payload().get("keys")
    except Exception:
        return False
    return isinstance(keys, list) and len(keys) > 0


def _sandbox_state_tried():
    """引导卡第③步的「试聊过」标记（第一次成功开始试聊时写；文件只有这一个键）。"""
    d = load_json_const(SANDBOX_STATE_PATH, {})
    return isinstance(d, dict) and d.get("tried") is True


def _sandbox_state_mark_tried():
    try:
        write_const(SANDBOX_STATE_PATH, json.dumps({"tried": True},
                                                   ensure_ascii=False))
    except OSError:
        pass


def _sandbox_status_payload():
    """沙盒状态＋tried（引导卡用）。state/error 来自 qq_sandbox.SANDBOX.status()。"""
    st = qq_sandbox.SANDBOX.status()
    return {"ok": True, "state": str((st or {}).get("state") or "stopped"),
            "error": (st or {}).get("error"),
            "tried": _sandbox_state_tried()}


def _sandbox_start_job():
    """后台线程：阻塞式启动沙盒栈（最长约 60 秒）；成功即写 tried。"""
    try:
        st = qq_sandbox.SANDBOX.start()
    except Exception:
        return
    if isinstance(st, dict) and st.get("state") == "running":
        _sandbox_state_mark_tried()


def _sandbox_stop_job():
    try:
        qq_sandbox.SANDBOX.stop()
    except Exception:
        pass


def _sandbox_shutdown_quiet():
    """退出路径上的沙盒收尾（幂等；SANDBOX.shutdown 自己兜底限时）。"""
    try:
        qq_sandbox.SANDBOX.shutdown()
    except Exception:
        pass


def _sandbox_sweep_quiet():
    """启动流程后台线程：清扫无主/过期的沙盒目录。"""
    try:
        qq_sandbox.sweep()
    except Exception:
        pass


# 「有可用模型密钥」的判断接到沙盒上（模块导入时接好，一次即可）
qq_sandbox.SANDBOX.key_check = _has_model_key


# 按用途选模型（model_routes.json）：四条路由 reply/gate/judge/memo，
# null/缺键/文件不存在＝跟随主链；预算是每条路由 5–600 的秒数。
# caption（识图）不在这里——它就是「识图模型」那一格设置。
MODEL_ROUTE_NAMES = ("reply", "gate", "judge", "memo")
MODEL_ROUTE_BUDGET_DEFAULTS = {"reply": 200, "gate": 30, "judge": 30, "memo": 200}

# 用途词表（PP-2）：用量按用途聚合与页面显示共用这一份（顺序即按用途表的
# 行序）。前四条的中文名与路由卡下拉同一来源（路由卡的 MR_NAMES 由本表经
# /api/model-routes 注入，不另写一份）；caption=识图、task=任务、plugin=插件；
# 空串与旧记录里不认识的值＝「未标注」（PURPOSE_UNSET，兜底放最后）。
PURPOSE_CATALOG = (
    ("reply", "回复"), ("gate", "该不该接话"), ("judge", "判定"),
    ("memo", "记忆"), ("caption", "识图"), ("task", "任务"), ("plugin", "插件"))
PURPOSE_UNSET = "未标注"
PURPOSE_CODES = frozenset(code for code, _n in PURPOSE_CATALOG)
PURPOSE_NAME = dict(PURPOSE_CATALOG)
# 高峰降耗按路由（reply_config.econ_routes）：名单值域＝四条路由＋识图，
# 判定本体在 qq_common.ECON_ROUTES / econ_route_allowed（daemon 与 agent 共用）。

_PRICE_MAX = 100000.0   # 单价上限（每百万 token；防手滑多打几位数）


def _model_prices():
    """模型链条目上用户填的可选单价 {model: (price_in, price_out)}（每百万
    token，单位随用户账单）。没填价的条目不入表；同名条目取第一个填了的。"""
    prices = {}
    try:
        cfg = load_json_const(MODEL_CHAIN_PATH, {})
        models = cfg.get("models") if isinstance(cfg, dict) else None
        for m in models or []:
            if not isinstance(m, dict):
                continue
            name = str(m.get("model", "")).strip()
            if not name or name in prices:
                continue
            try:
                pi = float(m.get("price_in", 0) or 0)
                po = float(m.get("price_out", 0) or 0)
            except (TypeError, ValueError):
                continue
            if (pi > 0 or po > 0) and pi <= _PRICE_MAX and po <= _PRICE_MAX:
                prices[name] = (max(0.0, pi), max(0.0, po))
    except Exception:
        return {}
    return prices


def _usage_cost(prices, model, p_tok, c_tok):
    """一次聚合的约花费（没填价的模型返回 None＝算不出来）：
    (输入 token×输入单价 + 输出 token×输出单价) / 1e6。"""
    ent = prices.get(model)
    if not ent:
        return None
    return round((p_tok * ent[0] + c_tok * ent[1]) / 1e6, 6)


def _price_field(v):
    """价目字段规范化：正数且在上限内返回 float，其余（留空/坏值/负数/0）
    返回 0＝不落键（留空表示不知道这个模型的单价）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    if not (f > 0) or f > _PRICE_MAX or f != f:
        return 0.0
    return round(f, 6)


def _model_routes_read():
    """读 model_routes.json 并规范化（与 agent 侧同一套回退规则）。"""
    d = load_json_const(MODEL_ROUTES_PATH, {})
    rin = d.get("routes") if isinstance(d, dict) and isinstance(d.get("routes"), dict) else {}
    routes = {}
    for k in MODEL_ROUTE_NAMES:
        v = rin.get(k)
        if isinstance(v, dict):
            m = str(v.get("model", "")).strip()
            kid = str(v.get("key", "")).strip()
            routes[k] = {"model": m, "key": kid} if m else None
        else:
            routes[k] = None
    bin_ = d.get("budget") if isinstance(d, dict) and isinstance(d.get("budget"), dict) else {}
    budget = {}
    for k in MODEL_ROUTE_NAMES:
        try:
            v = int(bin_.get(k))
        except (TypeError, ValueError):
            v = MODEL_ROUTE_BUDGET_DEFAULTS[k]
        budget[k] = max(5, min(600, v))
    return {"routes": routes, "budget": budget}


def _model_chain_entries():
    """模型链条目清单（下拉选项只来自这里）：[{model, key}]，链里写成字符串
    的条目 key 为空串；超过 8 条的截断与 agent 侧 _chain_candidates 一致。"""
    cfg = load_json_const(MODEL_CHAIN_PATH, {})
    models = cfg.get("models")
    if not isinstance(models, list):
        return []
    out = []
    for e in models[:8]:
        if isinstance(e, dict):
            m = str(e.get("model", "")).strip()
            kid = str(e.get("key", "")).strip()
        else:
            m, kid = str(e).strip(), ""
        if m:
            out.append({"model": m, "key": kid})
    return out


def _sticker_pool_items(data, pool):
    """取指定库条目；兼容旧版 {"items":[...]} 扁平结构（视为通用库）。"""
    if not isinstance(data, dict):
        return []
    if pool == "_global" and isinstance(data.get("items"), list) and "_global" not in data:
        return data["items"]
    entry = data.get(pool)
    if isinstance(entry, dict):
        return entry.get("items", [])
    return []


def _sticker_uses_all():
    """sticker_uses.json：{"<池>": {"<id>": 次数}}（agent 发送段写）。
    文件不存在 / 坏 JSON / 结构不对 → 当作空（{}）。"""
    d = load_json_const(STICKER_USES_PATH, {})
    return d if isinstance(d, dict) else {}


def _sticker_pool_next_id(data, pool):
    """目标池的下一个可用 id：池里登记了整数 next_id 就用；没有（如 ZCode 工具
    直接建的 _zcode 池）从「现有最大整数 id + 1」起，一个条目都没有才是 1。"""
    entry = data.get(pool) if isinstance(data, dict) else None
    if isinstance(entry, dict) and isinstance(entry.get("next_id"), int) \
            and not isinstance(entry.get("next_id"), bool):
        return entry["next_id"]
    max_id = 0
    for it in _sticker_pool_items(data, pool):
        if isinstance(it, dict) and isinstance(it.get("id"), int) \
                and not isinstance(it.get("id"), bool):
            max_id = max(max_id, it["id"])
    return max(max_id + 1, 1)


def _sticker_id_ok(v):
    """条目 id 必须是整数（bool 不算）——与 agent / mcp 的补号同口径。"""
    return isinstance(v, int) and not isinstance(v, bool)


def _sticker_backfill_ids(data):
    """给缺整数 id 的老条目确定性补号并落盘（与 agent._sticker_backfill_ids、
    qq_mcp_server._zc_pool_backfill_ids 同一规则：对每个 items 是 list 的池，
    起点 = max(池 next_id（非整数忽略）, 现有最大整数 id+1, 1)，按列表顺序
    发号；最后回写 next_id。有变化才写；写失败不影响这次显示（内存里的号
    已经够缩略图/删除/改备注用）。"""
    changed = False
    if not isinstance(data, dict):
        return False
    for pool, pd in data.items():
        if not isinstance(pd, dict) or not isinstance(pd.get("items"), list):
            continue
        nxt = pd.get("next_id")
        if not _sticker_id_ok(nxt):
            nxt = None
        max_id = 0
        for it in pd["items"]:
            if isinstance(it, dict) and _sticker_id_ok(it.get("id")):
                max_id = max(max_id, it["id"])
        cur = max(nxt if nxt is not None else 1, max_id + 1, 1)
        for it in pd["items"]:
            if isinstance(it, dict) and not _sticker_id_ok(it.get("id")):
                it["id"] = cur
                cur += 1
                changed = True
        if not _sticker_id_ok(pd.get("next_id")) or cur != pd["next_id"]:
            pd["next_id"] = cur
            changed = True
    if changed:
        try:
            write_const(STICKERS_PATH,
                        json.dumps(data, ensure_ascii=False, indent=2))
        except OSError:
            pass    # 尽力而为：下次读入口再试
    return changed


def _sticker_persona_pool_names():
    """人设库清单：personas/collection.json 顶层键里不以下划线开头的。
    表情包页的下拉与同步端的目标校验都只从这里来（两处同源，才不会再出现
    「下拉里有、后台不认」）。"""
    personas = load_json_const(PERSONA_COLLECTION_PATH, {})
    if not isinstance(personas, dict):
        return []
    return [str(n) for n in personas.keys() if not str(n).startswith("_")]


def _sniff_image_ext(raw):
    """按魔数识别图片扩展名（QQ 表情 URL 无扩展名）。"""
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if raw[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    if raw[:2] == b"BM":
        return ".bmp"
    return ""


def _assert_public_host(host, port):
    """字面量 + DNS 解析后逐地址复核公网（防内网/rebinding）。
    通过后返回 (host, ip)：ip 是校验时解析到的公网地址——连接必须钉住它，
    不能再按域名建连（按域名连会二次解析，DNS 重绑定可以钻校验与连接之间的空子）。"""
    import ipaddress
    import socket
    h = str(host or "").strip().rstrip(".").lower()
    if not h or h == "localhost" or h.endswith(".local") or h.endswith(".internal"):
        raise ValueError("blocked host: %r" % h)
    try:
        addr = ipaddress.ip_address(h)
        if not addr.is_global:
            raise ValueError("blocked non-global ip: %s" % h)
        return h, str(addr)
    except ValueError as e:
        if "blocked" in str(e):
            raise
    infos = socket.getaddrinfo(h, int(port), socket.AF_UNSPEC, socket.SOCK_STREAM)
    for info in infos:
        ip = info[4][0]
        if not ipaddress.ip_address(ip).is_global:
            raise ValueError("host %s 解析到非公网地址 %s" % (h, ip))
    return h, infos[0][4][0]


def _http_get_public(url, timeout, max_bytes=_PUBLIC_FETCH_MAX_BYTES):
    """下载公网 URL：仅 http/https；host 校验后用校验时拿到的那个 IP 直连
    （Host 头与 TLS server_hostname 仍用原域名；不跟随自动重定向，
    逐跳重新校验并重新钉住；https 走系统证书校验；明文 http 允许）。"""
    import ssl
    current = str(url)
    for _ in range(4):
        p = urllib.parse.urlsplit(current)
        if p.scheme not in ("http", "https"):
            raise ValueError("bad scheme")
        port = p.port or (443 if p.scheme == "https" else 80)
        host, ip = _assert_public_host(p.hostname, port)
        path = p.path or "/"
        if p.query:
            path += "?" + p.query
        # 钉住校验过的 IP 建连：https 先裸连再按原域名包 TLS（证书/SNI 用原域名），
        # 然后把 socket 交给 http.client（sock 已就位就不会再走 connect 二次解析）
        raw = socket.create_connection((ip, port), timeout=timeout)
        if p.scheme == "https":
            sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
            conn = http.client.HTTPSConnection(host, port, timeout=timeout)
            conn.sock = sock
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
            conn.sock = raw
        try:
            # Host 头与 http.client 自拼规则一致：默认端口（80/443）不带端口，
            # 非默认端口带 host:port（否则按 Host 找不到站点）
            host_hdr = host if port == (443 if p.scheme == "https" else 80) \
                else "%s:%d" % (host, port)
            conn.request("GET", path, headers={"User-Agent": "Mozilla/5.0 qq-bot",
                                               "Host": host_hdr})
            resp = conn.getresponse()
            if 300 <= resp.status < 400:
                loc = resp.headers.get("Location")
                resp.read()
                if not loc:
                    raise ValueError("redirect without location")
                current = urllib.parse.urljoin(current, loc)
                continue
            if resp.status != 200:
                raise ValueError("http_%d" % resp.status)
            return resp.read(max_bytes)
        finally:
            conn.close()
    raise ValueError("too many redirects")


def _sticker_thumb_bytes(pool, sid):
    """按 pool+id 读表情包缩略图文件（路径组件校验 + 归属 stickers 根目录）。
    返回 (content_type, bytes) 或抛 ValueError。"""
    data = load_json_const(STICKERS_PATH, {})
    entry = data.get(pool) if isinstance(data, dict) else None
    if not isinstance(entry, dict):
        raise ValueError("库不存在")
    name = ""
    for it in entry.get("items", []):
        if it.get("id") == sid:
            name = str(it.get("file", ""))
            break
    if not name:
        raise ValueError("条目不存在")
    import re as _re
    _BAD_SEG = _re.compile(r'[/:*?"<>|\x00]')
    parts = [q for q in name.replace("\\", "/").split("/") if q]
    if not parts or any(len(q) > 80 or _BAD_SEG.search(q) or q in (".", "..") for q in parts):
        raise ValueError("文件名非法")
    ext = os.path.splitext(parts[-1])[1].lower()
    ctype = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
             ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}.get(ext)
    if not ctype:
        raise ValueError("非图片类型")
    root = os.path.realpath(str(STICKERS_ROOT))
    path = os.path.realpath(os.path.join(root, *parts))
    if not path.startswith(root + os.sep):
        raise ValueError("路径越界")
    raw = pathlib.Path(path).read_bytes()
    return ctype, raw


def _napcat_action(action, params, timeout_sec=25):
    """连 NapCat WS 调用一次 action 并等待 echo 响应（复用 daemon 的 WS 客户端）。"""
    import threading as _th
    import qq_daemon as QD
    token = read_const(WS_TOKEN_PATH)
    box = {}

    def cb(ev):
        if isinstance(ev, dict) and ev.get("echo") == "ui_sync":
            box["resp"] = ev

    ws = QD.WSClient("ws://127.0.0.1:%d" % C.load_app_config()["napcat_ws_port"],
                     token, on_event=cb)
    _th.Thread(target=ws.run_forever, daemon=True).start()
    try:
        deadline = time.time() + 10
        while not ws.connected and time.time() < deadline:
            time.sleep(0.3)
        if not ws.connected:
            raise RuntimeError("NapCat WS 未连接（机器人未启动？）")
        ws.send_text(json.dumps({"action": action, "params": params,
                                 "echo": "ui_sync"}, ensure_ascii=False))
        deadline = time.time() + timeout_sec
        while "resp" not in box and time.time() < deadline:
            time.sleep(0.3)
        if "resp" not in box:
            raise TimeoutError("NapCat 响应超时")
        return box["resp"]
    finally:
        ws.close()


def sync_qq_favorite_stickers(pool, count):
    """拉取当前登录 QQ 的收藏表情 URL 并下载入库（按 URL 去重）。"""
    import hashlib
    import qq_daemon as QD
    resp = _napcat_action("fetch_custom_face", {"count": int(count)})
    if resp.get("retcode") not in (0, 1):
        raise RuntimeError("fetch_custom_face 失败: %s" % resp.get("wording"))
    urls = resp.get("data") or []
    if not isinstance(urls, list):
        raise RuntimeError("返回结构异常")
    data = load_json_const(STICKERS_PATH, {})
    if not isinstance(data, dict):
        data = {}
    entry = data.get(pool)
    if not isinstance(entry, dict):
        entry = {"next_id": 1, "items": []}
        data[pool] = entry
    known_urls = {str(it.get("url", "")) for it in entry.get("items", [])}
    added, failed = 0, 0
    subdir = pathlib.Path(STICKERS_ROOT) if pool == "_global" \
        else pathlib.Path(STICKERS_ROOT) / pool
    subdir.mkdir(parents=True, exist_ok=True)
    for url in urls:
        url = str(url)
        if url in known_urls:
            continue
        try:
            raw = _http_get_public(url, timeout=15)
            ext = _sniff_image_ext(raw) or ".gif"
            name = "f_%s%s" % (hashlib.md5(url.encode()).hexdigest()[:12], ext)
            (subdir / name).write_bytes(raw)
            sid = int(entry.get("next_id", 1))
            entry["next_id"] = sid + 1
            entry["items"].append({
                "id": sid,
                "file": (name if pool == "_global" else pool + "/" + name),
                "pool": "" if pool == "_global" else pool,
                "tags": ["QQ收藏"], "desc": "QQ收藏表情", "uses": 0,
                "url": url, "added": int(time.time())})
            known_urls.add(url)
            added += 1
        except Exception:
            failed += 1
    write_const(STICKERS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
    return added, failed, len(urls)


def stickers_sync_pools(src_pool, dst_pool, on_progress=None):
    """把源库的表情复制到目标库（2026-12-02 用户裁决：同步=合并——已有的
    跳过，不删不覆盖）。返回 (copied, skipped, missing)；参数不合法抛
    ValueError（端点转 400）。on_progress(done, total)：逐张循环里按
    「已处理 / 总数」回调（进度卡的进度条用；回调异常不打断同步本身）。
    - 校验：from 必须是 stickers.json 顶层的池；to 是 stickers.json 顶层的池、
      "_global"（不存在或为空时自动建，立刻落条目）、或人设库名（
      personas/collection.json 顶层键，与下拉同源 _sticker_persona_pool_names；
      没条目时按 upload 同结构自动建，但只在真的复制了至少一张才落条目——
      源库为空或文件全缺失时不留空壳库）；其它未知名字仍抛「目标库不存在」。
      "_settings" 不是池；from == to 拒绝；池名沿用 upload 的同一把尺
      （_sticker_pool_ok）。
    - 去重：目标池里已有「文件内容 sha256 相同」的条目 → skipped。
    - 复制：新文件落在目标池自己的落盘规则上（_global 在根目录、其余在
      <池名>/ 子目录；文件名照 upload 用 st_<uuid>，收藏池照 sync-qq 用
      内容寻名 f_<md5>）；新条目 id 取目标池 next_id 并自增，tags/desc 照抄，
      uses: 0，added=当前时间戳（与 upload 同格式）。写回用 write_const，
      重复同步第二次 copied 必为 0（幂等）。"""
    import hashlib
    src_pool = str(src_pool or "").strip()
    dst_pool = str(dst_pool or "").strip()
    if not src_pool or not dst_pool:
        raise ValueError("要指定源库和目标库")
    if src_pool == dst_pool:
        raise ValueError("源库和目标库不能相同")
    if src_pool == "_settings" or dst_pool == "_settings":
        raise ValueError("_settings 不是表情库")
    for p in (src_pool, dst_pool):
        if p != "_global" and not _sticker_pool_ok(p):
            raise ValueError("库名非法：不能用 / \\ : * ? \" < > | 和 ..")
    data = load_json_const(STICKERS_PATH, {})
    if not isinstance(data, dict):
        data = {}
    src_items = _sticker_pool_items(data, src_pool)
    if not isinstance(data.get(src_pool), dict) and not src_items:
        raise ValueError("源库不存在")
    dst_entry = data.get(dst_pool)
    persona_auto = False
    if dst_pool != "_global" and not isinstance(dst_entry, dict):
        if dst_pool in _sticker_persona_pool_names() or dst_pool == "_zcode":
            # 没建过的人设库 / ZCode 库：按 upload 同结构自动建；空复制不落盘
            # （见函数尾）
            persona_auto = True
        else:
            raise ValueError("目标库不存在")
    if not isinstance(dst_entry, dict):
        # 不存在或为空的 _global（含旧扁平结构）：自动建，旧 items 原样保留
        dst_entry = {"next_id": _sticker_pool_next_id(data, dst_pool),
                     "items": _sticker_pool_items(data, dst_pool)}
        if not persona_auto:
            data[dst_pool] = dst_entry
    if not _sticker_id_ok(dst_entry.get("next_id")):
        # 池存在但没有有效 next_id（U2-3）：先过管理台既有的补号逻辑（确定性
        # 发号并回写 next_id），否则下面 sid 从 1 起会跟现有条目重号。
        # next_id 有效的正常池不进这里，行为不变。
        _sticker_backfill_ids(data)
    root = pathlib.Path(STICKERS_ROOT)

    def _pool_file(it):
        rel = str(it.get("file", "") or "")
        if not rel:
            return None
        p = (root / rel).resolve()
        if not str(p).startswith(str(root.resolve()) + os.sep) or not p.is_file():
            return None
        return p

    def _digest(p):
        return hashlib.sha256(p.read_bytes()).hexdigest()

    dst_hashes = set()
    for it in dst_entry.get("items", []):
        if not isinstance(it, dict):
            continue
        fp = _pool_file(it)
        if fp is None:
            continue
        try:
            dst_hashes.add(_digest(fp))
        except OSError:
            continue
    copied = skipped = missing = 0
    _total = max(len(src_items), 1)

    def _report(done):
        if on_progress:
            try:
                on_progress(min(done, _total), _total)
            except Exception:
                pass    # 进度回调的异常绝不打断同步本身

    for _idx, it in enumerate(src_items):
        if _idx:
            _report(_idx)   # 上一张已处理完，先把它的进度报出去
        if not isinstance(it, dict):
            continue
        src_fp = _pool_file(it)
        if src_fp is None:
            missing += 1
            continue
        try:
            raw = src_fp.read_bytes()
        except OSError:
            missing += 1
            continue
        digest = hashlib.sha256(raw).hexdigest()
        if digest in dst_hashes:
            skipped += 1
            continue
        ext = src_fp.suffix.lower() or ".png"
        if dst_pool.startswith("fav_"):
            name = "f_%s%s" % (hashlib.md5(raw).hexdigest()[:12], ext)
        else:
            name = "st_%s%s" % (uuid.uuid4().hex[:12], ext)
        subdir = root if dst_pool == "_global" else root / dst_pool
        subdir.mkdir(parents=True, exist_ok=True)
        (subdir / name).write_bytes(raw)
        sid = int(dst_entry.get("next_id", 1) or 1)
        dst_entry["next_id"] = sid + 1
        dst_entry["items"].append({
            "id": sid,
            "file": (name if dst_pool == "_global" else dst_pool + "/" + name),
            "pool": "" if dst_pool == "_global" else dst_pool,
            # tags/desc 原样照抄：入库/编辑时已各自校验过（update 允许备注
            # 200 字、标签 15 个），同步是库间复制、不做入口截断——截断会把
            # 模型选表情依赖的备注悄悄改短
            "tags": [str(t) for t in (it.get("tags") or [])],
            "desc": str(it.get("desc", "") or ""),
            "uses": 0, "added": int(time.time())})
        dst_hashes.add(digest)
        copied += 1
    _report(len(src_items))     # 收尾：全部处理完报满格（循环中途异常到不了这）
    if persona_auto:
        if not copied:
            # 空复制（源库为空 / 文件全缺失）：不把空壳人设库写进
            # stickers.json——上面没动过 data，这里直接返回即逐字节不变
            return copied, skipped, missing
        data[dst_pool] = dst_entry
    write_const(STICKERS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
    return copied, skipped, missing


def proxy_get(host, port, path, token="", timeout=2.5):
    headers = {"Accept": "application/json"}
    if token:
        headers["X-QQBot-Token"] = token
    conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return {"ok": False, "error": repr(e)}
    finally:
        conn.close()


def proxy_post(host, port, path, body, token="", timeout=30):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-QQBot-Token"] = token
    conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
    try:
        conn.request("POST", path, body=json.dumps(body).encode("utf-8"),
                     headers=headers)
        resp = conn.getresponse()
        return json.loads(resp.read().decode("utf-8"))
    except ConnectionRefusedError:
        # 机器人服务没起来（用户截图反馈：原始报错看不懂）——给人话
        return {"ok": False,
                "error": "机器人服务未启动：请到「状态」页点「启动机器人」后再试"}
    except Exception as e:
        return {"ok": False, "error": repr(e)}
    finally:
        conn.close()


def _ext_url_display(url):
    """外部协议端地址的展示形式（WP-26b）：scheme://host[:port]+路径，去掉
    查询串与用户信息——查询串里可能带访问令牌，绝不原样回显。与 daemon 的
    WSClient._safe_url_of（WP-26a R1）同一份逻辑，这里直接调它；解析不了回
    空串，宁可不显示也不回带令牌的原文。"""
    try:
        import qq_daemon as QD
    except Exception:
        return ""
    return QD.WSClient._safe_url_of(str(url or "").strip()) or ""


def _ext_preset_of(cfg):
    """外部协议端的连接预设（WP-29）：配置里的 onebot_ws_preset 只认 ""
    （通用）与 "snowluma"（SnowLuma），别的值一律按通用（""）回——存盘入口
    已归一化，这里再兜一道，展示与存盘口径一致。"""
    v = str((cfg or {}).get("onebot_ws_preset") or "").strip().lower()
    return v if v == "snowluma" else ""


# ---- ZCode 沙箱来源跨域（设置键 ui_allow_sandbox_cors，默认开；跨域仍只放行沙箱来源）----
# 侧栏试验插件（qq-bot-sidebar-test）把管理台页面本身当插件页返回，页面脚本
# 要从 ZCode 沙箱来源跨域调本机管理台接口。开关开着且请求带 Origin 时按
# 「ZCode 插件沙箱来源」形态放行：scheme 恰为 zcode-sandbox、host 为
# plugin- 后面全是十六进制字符。其余来源（http/https/null/空/shell 壳/别的
# scheme）一律不放行。鉴权与该开关无关：带令牌的请求照旧必须过 _authed。
_SANDBOX_SCHEME = "zcode-sandbox://"
_SANDBOX_HEX = frozenset("0123456789abcdef")


class UiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _cors_origin(self):
        """开关开着且 Origin 是 ZCode 插件沙箱来源 → 返回该 Origin（要回跨域头）；
        其余（开关关、来源不符、没带 Origin）一律 None——一个跨域头都不加。
        开关只认布尔 true（app_config.json 里手写 1 不算开）。
        来源匹配：scheme 前缀逐字小写（浏览器发出去的 scheme 恒为小写，对它做
        大小写不敏感放行没有安全收益）；host 形如 plugin-<十六进制>，十六进制
        字母大小写都算（宿主实际发哪种大小写未核实，两种都认）。"""
        if C.load_app_config().get("ui_allow_sandbox_cors") is not True:
            return None
        origin = str(self.headers.get("Origin") or "").strip()
        if not origin.startswith(_SANDBOX_SCHEME):
            return None
        host = origin[len(_SANDBOX_SCHEME):].lower()
        if not host.startswith("plugin-"):
            return None
        rest = host[len("plugin-"):]
        if rest and all(c in _SANDBOX_HEX for c in rest):
            return origin
        return None

    def _cors_apply(self):
        """实际请求的响应出口（_reply / _reply_bytes / _html）统一走这里：
        条件满足才加两个跨域头，否则什么都不加（与从前逐字节一致）。"""
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def do_OPTIONS(self):
        # 跨域预检：只在开关开着且来源是 ZCode 插件沙箱时放行（204+四个头，
        # 不带 Allow-Credentials——鉴权走请求头令牌，不走 cookie）。
        # 预检不鉴权、不读请求体。其余情况与未知路径同款 404、零跨域头。
        origin = self._cors_origin()
        if not origin:
            return self._reply(404, {"ok": False, "error": "not found"})
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-UI-Token")
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def _reply(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._cors_apply()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _reply_bytes(self, content_type, raw, cache_control="no-cache"):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", cache_control)
        self._cors_apply()
        self.end_headers()
        self.wfile.write(raw)

    def _page_js_missing(self):
        """页面脚本文件缺失（/ui-page.js 与整页内联版共用）：回 500 JSON——
        侧栏面板对非 200 走「管理台没在运行」的提示页，是想要的兜底；并往
        ui.log 记一行程序可读的标记。"""
        print("UI_PAGE_JS_MISSING action=500", flush=True)
        return self._reply(500, {"ok": False, "error": "page script missing"})

    def _html(self, tk="", inline=False):
        token = ui_token()
        # strip：用户从记事本复制令牌常带末尾换行/空格，逐字比对会永远落锁
        if inline:
            # 整页内联版（侧栏面板取页用）：把外链标签换回内联脚本块（换行用
            # PAGE 自己的行尾，脚本文件保留它自己的行尾），再做与搬移前完全
            # 相同的一次全替换（原始令牌、不做 URL 编码）——产出与搬移前的
            # 页面逐字节相同（面板对沙箱里跑外链脚本没有验证过，用户 12-18 定）。
            js = _page_js_text()
            if not js:
                return self._page_js_missing()
            page = PAGE.replace(_UI_PAGE_TAG,
                                "<script>" + _UI_PAGE_EOL + js + _UI_PAGE_CLOSE)
            page = page.replace("__UITOKEN__", token if tk.strip() == token else "")
        else:
            # 令牌现在落在外链地址 ?tk= 里，必须做 URL 编码（令牌文件里已有的
            # 内容没有字符表限制；通常生成的是十六进制、编码后不变）
            page = PAGE.replace("__UITOKEN__",
                                urllib.parse.quote(
                                    token if tk.strip() == token else "", safe=""))
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self._cors_apply()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self, u, q):
        """API 鉴权：X-UI-Token 头或 ?tk= 与令牌一致。页面本身始终可加载（锁定态）。"""
        want = ui_token().strip()
        # strip：粘贴的令牌/URL 参数可能带首尾空白（记事本复制常见），容错比对；
        # 恒时比较（compare_digest）：避免逐字符比对漏出计时侧信道
        got = (self.headers.get("X-UI-Token", "") or str(q.get("tk") or "")).strip()
        return hmac.compare_digest(got.encode("utf-8"), want.encode("utf-8"))

    def handle_one_request(self):
        # 兜底：任何 handler 异常都返回 JSON 而不是让连接挂断——
        # 否则前端只能显示无信息的「网络错误」，真实原因被埋没
        try:
            super().handle_one_request()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass  # 连接类异常：对方已断，无从回包
        except Exception as e:
            try:
                self._reply(500, {"ok": False, "error": "%r" % e})
            except Exception:
                pass
        else:
            return
        # 走到结尾一律关连接：请求没正常走完，连接可能已断或响应写了一半，
        # 若 close_connection 仍为 False，handle() 会在这条连接上继续读下一个
        # 请求——死连接上立刻再抛、再吞，线程无限空转（生产旧进程曾积
        # 160 个这类空转线程后对外停止响应）。
        self.close_connection = True

    def _body(self):
        """读 JSON 请求体：超上限 413、坏 JSON 400、非对象 400（原来静默当空对象）。
        由 do_POST 捕获 _BodyError 后统一回给页面。"""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0:
            return {}
        if n > _MAX_BODY_BYTES:
            raise _BodyError(413, "请求体超过上限（%d MB）"
                             % (_MAX_BODY_BYTES // (1024 * 1024)))
        raw = self.rfile.read(n)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise _BodyError(400, "请求体不是合法 JSON")
        if not isinstance(obj, dict):
            raise _BodyError(400, "请求体应为 JSON 对象")
        return obj

    def do_GET(self):
        # 健康探测两条免令牌路由（WP-24）：最先接走（页面/图标路由与鉴权之前）；
        # 令牌与 _authed 同一份（ui_token()）
        hr = C.health_response("ui", self.path, self.headers, ui_token())
        if hr is not None:
            return self._reply(hr[0], hr[1])
        u = urllib.parse.urlsplit(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path == "/" or u.path == "/index.html":
            return self._html(str(q.get("tk") or ""),
                              inline=str(q.get("inline") or "").lower()
                              in ("1", "true"))
        if u.path == "/ui-page.js":
            # 页面脚本（免令牌路由，紧挨 / 且排在鉴权类之前：页面本身始终可
            # 加载，锁定态照旧；令牌经 ?tk= 注入，判定规则与页面 ?tk= 相同）
            text = _page_js_text()
            if not text:
                return self._page_js_missing()
            token = ui_token()
            text = text.replace("__UITOKEN__",
                                urllib.parse.quote(
                                    token if str(q.get("tk") or "").strip() == token
                                    else "", safe=""))
            return self._reply_bytes("application/javascript; charset=utf-8",
                                     text.encode("utf-8"),
                                     cache_control="no-cache, no-store, must-revalidate")
        if u.path == "/app-icon.png":
            p = _app_icon_png()
            if not p:
                return self._reply(404, {"ok": False, "error": "not found"})
            try:
                raw = pathlib.Path(p).read_bytes()
            except OSError:
                return self._reply(404, {"ok": False, "error": "not found"})
            return self._reply_bytes("image/png", raw, cache_control="no-store")
        if not self._authed(u, q):
            return self._reply(401, {"ok": False, "error": "unauthorized"})
        if u.path == "/api/daemon-status":
            return self._reply(200, proxy_get("127.0.0.1", _daemon_port(), "/status",
                                              read_const(TOKEN_PATH)))
        if u.path == "/api/agent-status":
            r = proxy_get("127.0.0.1", _agent_port(), "/admin/status",
                          read_const(TOKEN_PATH))
            return self._reply(200, r if r.get("ok") else {"ok": False})
        if u.path == "/api/agent-queues":
            # 处理队列（agent 的 /admin/queues 只读透传；会话号已由 agent 打码）
            r = proxy_get("127.0.0.1", _agent_port(), "/admin/queues",
                          read_const(TOKEN_PATH))
            return self._reply(200, r if r.get("ok") else
                               {"ok": False, "workers": 0, "busy": 0,
                                "sessions": []})
        if u.path == "/api/plugins/sandbox":
            # 插件沙箱只读状态（WP-16 D3；agent 的 /admin/plugins/sandbox 只读
            # 透传）：总开关、宿主状态、每个插件一行。agent 答不上来时回
            # ok=False，页面按「未知 / 未隔离」兜底显示、不影响插件列表本身
            r = proxy_get("127.0.0.1", _agent_port(),
                          "/admin/plugins/sandbox",
                          read_const(TOKEN_PATH), timeout=3)
            return self._reply(200, r if r.get("ok") else
                               {"ok": False,
                                "error": str(r.get("error") or "agent 未应答")[:200]})
        if u.path == "/api/power/status":
            _boot_state_load()
            with _boot_lock:
                snap = {"running": _boot_state["running"], "done": _boot_state["done"],
                        "failed": _boot_state["failed"], "final": _boot_state["final"],
                        "started_at": _boot_state["started_at"],
                        "steps": list(_boot_state["steps"])}
            return self._reply(200, {"ok": True, **snap})
        if u.path == "/api/group-modes":
            data = load_json_const(GROUP_MODES_PATH, {})
            modes = {str(k): v for k, v in data.items() if isinstance(v, dict)} \
                if isinstance(data, dict) else {}
            return self._reply(200, {"ok": True, "modes": modes})
        if u.path == "/api/keys":
            # 密钥清单（逻辑抽成 _keys_payload：沙盒的「有可用密钥」判断同源共用）
            return self._reply(200, _keys_payload())
        if u.path == "/api/app-info":
            cfg = C.load_app_config()
            with _update_lock:
                cached = dict(_update_cache) if _update_cache else None
            return self._reply(200, {
                "ok": True, "version": C.APP_VERSION,
                "frozen": bool(getattr(sys, "frozen", False)),
                "repo": cfg.get("update_repo") or C.DEFAULT_UPDATE_REPO,
                "update_check": bool(cfg.get("update_check", True)),
                "has_update_token": bool(str(cfg.get("update_token") or "").strip()),
                "cached_update": cached})
        if u.path == "/api/update/check":
            import qq_update as _U
            info = _U.check(C.load_app_config())
            if info.get("ok"):
                with _update_lock:
                    _update_cache.clear()
                    _update_cache.update(info)
            return self._reply(200, info)
        if u.path == "/api/update/status":
            import qq_update as _U
            return self._reply(200, {"ok": True, **_U.status()})
        if u.path == "/api/napcat-dl-status":
            import qq_napcat_dl as _ND
            return self._reply(200, {"ok": True, **_ND.status()})
        if u.path == "/api/qq-compat":
            cfg_c = C.load_app_config()
            # 外部协议端不在本机、不依赖 QQ：不读 QQ 目录、不做任何探测，
            # 直接回与「正常」等价的最轻结果（带 note 说明不适用）
            if S.protocol_backend(cfg_c) == "external_ws":
                return self._reply(200, {
                    "ok": True, "level": "ok", "message": "",
                    "qq_version": "", "lock_active": False,
                    "lock_wanted": bool(cfg_c.get("qq_version_lock", True)),
                    "napcat_mode": str(cfg_c.get("napcat_mode") or "qqnt"),
                    "note": "当前框架不依赖本机 QQ，无需做 QQ 版本兼容检查"})
            lvl, msg = S.napcat_compat_check()
            return self._reply(200, {"ok": True, "level": lvl, "message": msg,
                                     "qq_version": C.qq_current_version(),
                                     "lock_active": S.qq_update_block_active(),
                                     "lock_wanted": bool(cfg_c.get(
                                         "qq_version_lock", True)),
                                     "napcat_mode": str(cfg_c.get("napcat_mode") or "qqnt")})
        if u.path == "/api/napcat-runtime":
            import qq_napcat_runtime as _RT
            cfg_c = C.load_app_config()
            return self._reply(200, {"ok": True,
                                     "mode": str(cfg_c.get("napcat_mode") or "qqnt"),
                                     **_RT.status()})
        if u.path == "/api/napcat-login-info":
            cfg = C.load_app_config()
            cfg_dir = S.napcat_config_dir(cfg)
            tok = S.napcat_webui_token(cfg)
            src = ""
            if tok:
                src = ("NapCat 配置 webui.json" if cfg_dir and os.path.isfile(
                    os.path.join(cfg_dir, "webui.json")) else "NapCat 控制台日志")
            base = "http://127.0.0.1:6099/webui"
            return self._reply(200, {
                "ok": True,
                "webui_up": S.port_open(6099),
                "ws_ready": S.port_open(int(cfg.get("napcat_ws_port") or 3001)),
                "token": tok, "source": src,
                "url": (base + "?token=" + urllib.parse.quote(tok, safe=""))
                if tok else base})
        if u.path == "/api/runlog":
            src = q.get("src", "all")
            if src not in ("all", "daemon", "agent", "boot", "napcat"):
                src = "all"
            return self._reply(200, {"ok": True, "src": src,
                                     "lines": collect_runlog(src, tail=250)})
        if u.path == "/api/ctx-log":
            # 上下文注入日志（每条触发消息的完整 messages；排查"她怎么想出这话的"）
            import glob as _glob
            ctx_dir = os.path.join(DATA_DIR, "logs", "context")
            files = sorted(_glob.glob(os.path.join(ctx_dir, "ctx_*.jsonl")),
                           reverse=True)[:3]
            items = []
            for fp in files:
                try:
                    with open(fp, "r", encoding="utf-8") as f:
                        for ln in f.readlines()[-120:]:
                            try:
                                items.append(json.loads(ln))
                            except ValueError:
                                continue
                except OSError:
                    continue
            items = items[-120:]
            rc = load_json_const(REPLY_CONFIG_PATH, {})
            return self._reply(200, {"ok": True, "items": items,
                                     "enabled": rc.get("context_log_enabled", True)})
        if u.path == "/api/ctx-log-detail":
            # 单条上下文全文（?i=<ts>）
            import glob as _glob
            want_ts = str(q.get("i") or "")
            ctx_dir = os.path.join(DATA_DIR, "logs", "context")
            for fp in sorted(_glob.glob(os.path.join(ctx_dir, "ctx_*.jsonl")),
                             reverse=True)[:3]:
                try:
                    with open(fp, "r", encoding="utf-8") as f:
                        for ln in f:
                            try:
                                rec = json.loads(ln)
                            except ValueError:
                                continue
                            if str(rec.get("ts")) == want_ts:
                                return self._reply(200, {"ok": True, "rec": rec})
                except OSError:
                    continue
            return self._reply(200, {"ok": False, "error": "记录不存在或已滚动清理"})
        if u.path == "/api/config":
            cfg = load_json_const(MODEL_CHAIN_PATH, {"models": [], "paused": False})
            return self._reply(200, {"ok": True, "models": cfg.get("models", []),
                                     "vision_model": cfg.get("vision_model", ""),
                                     "thinking": cfg.get("thinking", {})})
        if u.path == "/api/groups":
            data = load_json_const(GROUPS_PATH, {})
            # 生效状态以 daemon 实际在用的为准：/status 的 wl_state 与 ws_connected
            # 走同一条 proxy 路径。文件不存在时 daemon 回退启动参数（没给=所有群
            # 生效；给了=只在那几个群），页面不再按空文件硬编 allow_all/groups。
            # 老版本 daemon 没有 wl_groups/wl_allow_all 字段时不影响本接口。
            wl_state, wl_error = "", ""
            wl_groups, wl_allow_all = None, None
            st = proxy_get("127.0.0.1", _daemon_port(), "/status",
                           read_const(TOKEN_PATH))
            if st.get("ok"):
                wl_state = str(st.get("wl_state") or "")
                wl_error = str(st.get("wl_error") or "")[:200]
                if isinstance(st.get("wl_groups"), list):
                    wl_groups = [str(x) for x in st["wl_groups"]]
                if isinstance(st.get("wl_allow_all"), bool):
                    wl_allow_all = st["wl_allow_all"]
            if not os.path.isfile(GROUPS_PATH):
                if wl_state == "default_all":
                    data = {"enabled": True, "allow_all": True, "groups": []}
                elif wl_state == "default_groups":
                    data = {"enabled": True,
                            "allow_all": bool(wl_allow_all) if wl_allow_all is not None else False,
                            "groups": wl_groups if wl_groups is not None else []}
                # daemon 没跑或状态未知：维持读文件的默认（等价旧行为）
            return self._reply(200, {"ok": True,
                                     "enabled": bool(data.get("enabled", True)),
                                     "allow_all": bool(data.get("allow_all", False)),
                                     "groups": data.get("groups", []),
                                     "wl_state": wl_state, "wl_error": wl_error})
        if u.path == "/api/private-config":
            data = load_json_const(PRIVATE_CONFIG_PATH, {})
            return self._reply(200, {"ok": True,
                                     "enabled": bool(data.get("enabled", False)),
                                     "allow_all": bool(data.get("allow_all", True)),
                                     "qq_whitelist": data.get("qq_whitelist", []),
                                     "typing_enabled": bool(data.get("typing_enabled", False)),
                                     "typing_seconds": max(1, min(10, int(data.get("typing_seconds") or 2)))})
        if u.path == "/api/personas":
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            active = str(data.get("_active", ""))
            names = [k for k in data.keys() if not k.startswith("_")]
            return self._reply(200, {"ok": True, "active": active, "names": names,
                                     "global": str(data.get("_global", "")),
                                     "text": str(data.get(active, ""))})
        if u.path == "/api/personas/detail":
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            name = q.get("name", "")
            if not name or name.startswith("_") or name not in data:
                return self._reply(400, {"ok": False, "error": "人设不存在"})
            return self._reply(200, {"ok": True, "name": name, "text": str(data.get(name, ""))})
        if u.path == "/api/personas/migrate-cmd":
            import qq_persona_io as _PIO
            return self._reply(200, {"ok": True, "command": _PIO.migrate_command()})
        if u.path == "/api/evolved":
            data = load_json_const(EVOLVED_PATH, {})
            personas = load_json_const(PERSONA_COLLECTION_PATH, {})
            active = str(personas.get("_active", "")) if isinstance(personas, dict) else ""
            rows = []
            if isinstance(personas, dict):
                for name in personas.keys():
                    if str(name).startswith("_"):
                        continue
                    entry = data.get(name) if isinstance(data, dict) else None
                    notes = []
                    if isinstance(entry, dict):
                        for i, n in enumerate(entry.get("notes", [])):
                            # 读时兜底（qq_evolved.normalize）：旧 {ts,note} 条目
                            # 补 kind/status/score/uses/feedback 的缺省值
                            if not (isinstance(n, dict) and str(n.get("note", "")).strip()):
                                continue
                            e = qq_evolved.normalize(n, i)
                            notes.append({"note": e["note"], "kind": e["kind"],
                                          "status": e["status"], "score": e["score"],
                                          "uses": e["uses"], "evidence": e["evidence"],
                                          "pos": e["feedback"]["pos"],
                                          "neg": e["feedback"]["neg"]})
                    rows.append({"name": str(name), "active": name == active,
                                 "enabled": bool(entry.get("enabled", True)) if isinstance(entry, dict) else True,
                                 "notes": notes})
            cfg2 = C.load_app_config()
            try:
                maxn = max(30, min(300, int(cfg2.get("evolved_max_notes") or 30)))
            except (TypeError, ValueError):
                maxn = 30
            try:
                inj = max(4, min(40, int(cfg2.get("evolved_inject_notes") or 12)))
            except (TypeError, ValueError):
                inj = 12
            try:
                amax = max(20, min(100, int(cfg2.get("evolved_active_max") or 20)))
            except (TypeError, ValueError):
                amax = 20
            return self._reply(200, {"ok": True, "personas": rows,
                                     "max_notes": maxn,
                                     "inject_notes": inj,
                                     "feedback_enabled": bool(cfg2.get("evolve_feedback_enabled")),
                                     "active_max": amax})
        if u.path == "/api/file":
            kind = q.get("kind")
            if kind == "persona":
                data = load_json_const(PERSONA_COLLECTION_PATH, {})
                return self._reply(200, {"ok": True, "text": str(data.get(str(data.get("_active", "")), ""))})
            if kind == "style":
                return self._reply(200, {"ok": True, "text": read_const(STYLE_PATH)})
            return self._reply(400, {"ok": False, "error": "kind 必须是 persona|style"})
        if u.path == "/api/memory":
            items = []
            try:
                with open(MEMORY_STREAM_PATH, "r", encoding="utf-8") as f:
                    for i, ln in enumerate(f):
                        try:
                            r = json.loads(ln)
                        except ValueError:
                            continue
                        r = qq_memory.normalize(r, i)  # 旧条目补 kind/src/conf/hits/mid
                        r["idx"] = i  # 文件全局行号（编辑/删除定位用）
                        r["time"] = time.strftime(
                            "%m-%d %H:%M", time.localtime(r.get("ts", 0)))
                        items.append(r)
            except OSError:
                pass
            return self._reply(200, {"ok": True, "items": items[-100:]})
        if u.path == "/api/member-profiles":
            try:
                d = load_json_const(MEMBER_PROFILES_PATH, {})
            except Exception:
                d = {}
            members = d.get("members") if isinstance(d, dict) else {}
            rows = []
            for qq, m in (members or {}).items():
                if not isinstance(m, dict):
                    continue
                rows.append({"qq": str(qq), "name": str(m.get("name") or ""),
                             "note": str(m.get("note") or ""),
                             "groups": [str(g) for g in (m.get("groups") or [])],
                             "updated": int(m.get("updated") or 0)})
            rows.sort(key=lambda x: (-x["updated"], x["qq"]))
            return self._reply(200, {"ok": True, "members": rows})
        if u.path == "/api/plugins/market":
            try:
                import qq_plugins as _qp
                ml = _qp.market_list()
                if not ml.get("ok"):
                    return self._reply(200, ml)
                host = _qp.PluginHost()
                local = host.scan()  # {name: (manifest, dir, builtin)}
                for it in ml["plugins"]:
                    loc = local.get(it["name"])
                    it["installed"] = bool(loc)
                    it["builtin"] = bool(loc and loc[2])
                    if loc:
                        it["local_version"] = str((loc[0] or {}).get("version") or "")
                return self._reply(200, ml)
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/plugins":
            import qq_plugins as _qp
            host = _qp.PluginHost()
            out = []
            for name, (mf, pdir, builtin) in sorted(host.scan().items()):
                mf = dict(mf) if isinstance(mf, dict) else {}
                st = host._state()
                en_map = st.get("enabled") if isinstance(st.get("enabled"), dict) else {}
                set_map = (st.get("settings") or {}).get(name) if isinstance(st.get("settings"), dict) else {}
                defaults = {s.get("key"): s.get("default")
                            for s in (mf.get("settings") or []) if isinstance(s, dict)}
                values = dict(defaults)
                if isinstance(set_map, dict):
                    values.update(set_map)
                # 权限声明（PP-1）：解析后的强制/仅告知/未知随端点下发（desc 一并
                # 下发，前端不维护第二份词表）；没声明的 declared=False
                pp = _qp.parse_permissions(mf)
                out.append({"name": name, "title": str(mf.get("title") or name),
                            "category": str(mf.get("category") or "其他"),
                            "description": str(mf.get("description") or ""),
                            "version": str(mf.get("version") or ""),
                            "builtin": builtin,
                            # 清单是否声明支持隔离（WP-16 D3）：页面用它决定
                            # agent 答不上来时状态标显示「未知」还是「未隔离」
                            "sandbox": mf.get("sandbox") is True,
                            "default_enabled": bool(mf.get("default_enabled", False)),
                            "enabled": host.enabled(name, bool(mf.get("default_enabled", False))),
                            "settings": mf.get("settings") or [],
                            "values": values,
                            "page": mf.get("page") or None,
                            "page_js": os.path.isfile(os.path.join(str(pdir), "page.js")),
                            # 消耗预估（可选）：manifest 声明 cost_estimate.route
                            # → 前端对启用插件调该 route 取 {"pct": 数字}
                            "cost_route": (mf.get("cost_estimate") or {}).get("route") or "",
                            "permissions": {
                                "declared": pp["declared"],
                                "enforced": [{"id": i, "desc": _qp.PERM_TABLE[i]["desc"]}
                                             for i in pp["enforced"]],
                                "advisory": [{"id": i, "desc": _qp.PERM_TABLE[i]["desc"]}
                                             for i in pp["advisory"]],
                                "unknown": list(pp["unknown"])}})
            return self._reply(200, {"ok": True, "plugins": out})
        if u.path == "/api/daily-summaries":
            # 分天存储的日报+热点历史（daily_summaries/<date>.json）
            sdir = pathlib.Path(DATA_DIR) / "daily_summaries"
            date = str(q.get("date") or "").strip()
            if date:
                p = sdir / (date[:10] + ".json")
                if not p.is_file():
                    return self._reply(404, {"ok": False, "error": "该日无记录"})
                try:
                    return self._reply(200, json.loads(
                        p.read_text(encoding="utf-8")))
                except (OSError, ValueError) as e:
                    return self._reply(200, {"ok": False, "error": str(e)[:120]})
            out = []
            if sdir.is_dir():
                for f in sorted(sdir.glob("*.json"), reverse=True):
                    try:
                        d = json.loads(f.read_text(encoding="utf-8"))
                        out.append({"date": d.get("date") or f.stem[:10],
                                    "report": str(d.get("report") or "")[:80],
                                    "hot": str(d.get("hot") or "")[:60],
                                    "stats": d.get("stats") or {}})
                    except (OSError, ValueError):
                        continue
            return self._reply(200, {"ok": True, "days": out[:90]})
        if u.path == "/api/plugins/pagejs":
            # 插件包自带页面脚本（随插件 zip 分发，更新插件即更新页面）；
            # 停用的插件不回脚本内容（与页面侧不注入同一道闸，双保险）
            import qq_plugins as _qp
            name = str(q.get("name") or "").strip()
            if not _qp._safe_name(name):
                return self._reply(400, {"ok": False, "error": "插件名非法"})
            host = _qp.PluginHost()
            for nm, (mf, pdir, _b) in host.scan().items():
                if nm == name:
                    mf = mf if isinstance(mf, dict) else {}
                    if not host.enabled(name, bool(mf.get("default_enabled", False))):
                        return self._reply(200, {"ok": True, "js": "",
                                                 "disabled": True})
                    pj = os.path.join(str(pdir), "page.js")
                    if os.path.isfile(pj):
                        try:
                            return self._reply(200, {"ok": True, "js":
                                pathlib.Path(pj).read_text(encoding="utf-8")[:200000]})
                        except OSError as e:
                            return self._reply(200, {"ok": False, "error": repr(e)})
                    return self._reply(200, {"ok": False, "error": "该插件不带 page.js"})
            return self._reply(404, {"ok": False, "error": "插件不存在"})
        if u.path == "/api/persona-routes":
            d = load_json_const(PERSONA_ROUTES_PATH, {})
            routes = (d.get("routes") or []) if isinstance(d, dict) else []
            return self._reply(200, {"ok": True,
                                     "routes": [r for r in routes if isinstance(r, dict)],
                                     "active": str(load_json_const(
                                         PERSONA_COLLECTION_PATH, {}).get("_active", ""))})
        if u.path == "/api/bili/status":
            try:
                import qq_bilibili as _qb
                import qq_plugins as _qp
                cfg0 = C.load_app_config()
                ph = _qp.PluginHost()
                def _ps(k, dv):
                    return ph.setting("bili_scroll", k, dv)
                return self._reply(200, {"ok": True,
                                         "uid": _qb.logged_in_uid(),
                                         "owner_uid": str(cfg0.get("owner_bilibili_uid") or ""),
                                         "brief": _qb.brief_load(),
                                         "share": {"share_enabled": bool(_ps("share_enabled", False)),
                                                   "share_bili_owner": bool(_ps("share_bili_owner", _ps("share_bili_dm", False))),
                                                   "share_bili_others": bool(_ps("share_bili_others", False)),
                                                   "share_bili_uids": str(_ps("share_bili_uids", "") or ""),
                                                   "share_qq_owner": bool(_ps("share_qq_owner", _ps("share_qq", False))),
                                                   "share_qq_others": bool(_ps("share_qq_others", False)),
                                                   "share_qq_users": str(_ps("share_qq_users", "") or ""),
                                                   "share_qq_group": bool(_ps("share_qq_group", False)),
                                                   "share_qq_groups": str(_ps("share_qq_groups", "") or "")}})
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/chatimport/status":
            # 聊天记录隔离库状态（qq/wx 两源共用端点；会话仅存 DATA_DIR）
            import qq_chatimport as _CI
            src = q.get("source", "qq")
            return self._reply(200, {"ok": True, "source": src,
                                     "label": _CI.SOURCES.get(src, {}).get("label", ""),
                                     "hint": _CI.SOURCES.get(src, {}).get("hint", ""),
                                     "probe": _CI.probe(src),
                                     "sessions": _CI.sessions(src)})
        if u.path == "/api/bili/qr":
            p = pathlib.Path(os.path.join(C.DATA_DIR, "bilibili_qr.png"))
            if p.exists():
                return self._reply_bytes("image/png", p.read_bytes())
            return self._reply(404, {"ok": False, "error": "二维码不存在"})
        if u.path == "/api/stickers/thumb":
            try:
                ctype, raw = _sticker_thumb_bytes(q.get("pool", "_global"),
                                                  int(q.get("id", "0")))
                return self._reply_bytes(ctype, raw)
            except Exception as e:
                body = json.dumps({"ok": False, "error": repr(e)}).encode("utf-8")
                return self._reply_bytes("application/json", body)
        if u.path == "/api/stickers":
            pool = q.get("pool", "_global")
            data = load_json_const(STICKERS_PATH, {})
            # 读条目的入口先过确定性补号（缺 id 的老条目，尤其 _zcode 池）：
            # 补号并尽力落盘，之后缩略图/改备注/删除按 id 都能用
            _sticker_backfill_ids(data)
            items = _sticker_pool_items(data, pool)
            # 用过次数（读时叠加，不改 stickers.json）：stickers.json 里的
            # uses ＋ sticker_uses.json 里 池→id 的计数（agent 发送段写）
            pool_uses = _sticker_uses_all().get(pool)
            if not isinstance(pool_uses, dict):
                pool_uses = {}
            for it in items:
                if not isinstance(it, dict):
                    continue
                try:
                    it["uses"] = int(it.get("uses", 0) or 0) \
                        + int(pool_uses.get(str(it.get("id")), 0))
                except (TypeError, ValueError):
                    pass
            bot_qq = str(C.load_app_config().get("bot_qq") or "").strip()
            fav_pool = ("fav_" + bot_qq) if bot_qq else ""
            fav_present = bool(fav_pool) and isinstance(data.get(fav_pool), dict) \
                and data[fav_pool].get("items")
            pools = [{"id": "_global", "label": "通用库"}]
            for n in _sticker_persona_pool_names():
                pools.append({"id": n, "label": "%s（人设库）" % n})
            if fav_present:
                pools.append({"id": fav_pool,
                              "label": "%s的收藏表情（QQ收藏）" % bot_qq, "fav": True})
            if isinstance(data.get("_zcode"), dict) and data["_zcode"].get("items"):
                pools.append({"id": "_zcode", "label": "ZCode"})
            settings = data.get("_settings") if isinstance(data.get("_settings"), dict) else {}
            return self._reply(200, {"ok": True, "pool": pool, "items": items,
                                     "pools": pools, "fav_pool": fav_pool if fav_present else "",
                                     "fav_enabled": bool(settings.get("fav_enabled", True)),
                                     "bot_qq": bot_qq})
        if u.path == "/api/app-config":
            cfg = C.load_app_config()
            # 密钥不回传页面（状态页每 10 秒拉一次，原值不该进 DOM）：
            # GitHub 令牌只回「是否已配置」；出站代理可能带账号密码 → 打码
            raw_token = str(cfg.pop("update_token", "") or "")
            cfg["update_token_set"] = _secret_set(raw_token)
            cfg["api_proxy"] = _mask_url_cred(cfg.get("api_proxy"))
            # 系统探测（注册表 / isdir / napcat 检查）走进程内短缓存：状态页
            # 10 秒轮询、保存后全量重拉，TTL 内复用上次结果；写路径由
            # _appcfg_probe_reset() 立刻失效（见各 POST 分支）。load_app_config
            # 不缓存——保存后必须回新值。独立端点 /api/autostart 仍直查注册表。
            cfg["detected_qqnt"] = _appcfg_probe("detected_qqnt",
                                                 C.detect_qqnt_dir)
            cfg["autostart_with_windows"] = _appcfg_probe(
                "autostart_with_windows", S.autostart_enabled)
            cfg["zcode_installed"] = _appcfg_probe("zcode_installed",
                                                   C.zcode_installed)

            def _napcat_ok(cfg=cfg):
                qqnt = C.qqnt_dir_resolved(cfg)
                return bool(qqnt and os.path.isfile(
                    os.path.join(qqnt, "launcher-user.bat")))
            cfg["napcat_ok"] = _appcfg_probe("napcat_ok", _napcat_ok)
            return self._reply(200, {"ok": True, **cfg})
        if u.path == "/api/apikey-status":
            key = read_const(API_KEY_PATH)
            mask = (key[:6] + "..." + key[-4:]) if len(key) >= 12 else ("已设置" if key else "")
            return self._reply(200, {"ok": True, "set": bool(key), "mask": mask})
        if u.path == "/api/autostart":
            return self._reply(200, {"ok": True, "enabled": S.autostart_enabled()})
        if u.path == "/api/cache/stats":
            return self._reply(200, S.cache_stats())
        if u.path == "/api/task/status":
            tid = str(q.get("id") or "")
            with _TASKS_LOCK:
                t = _TASKS.get(tid)
                t = dict(t) if t else None
            if not t:
                return self._reply(404, {"ok": False, "error": "任务不存在"})
            return self._reply(200, t)
        if u.path == "/api/voice/meta":
            # 语音回复元数据：供应商（含计费说明）+ 预设音色表 + 本地引擎状态
            # config 里的 Key 不回原值（*_set 布尔），接口地址打码（_voice_cfg_public）
            import qq_tts as _T
            import qq_gsv_ft as _F
            return self._reply(200, {
                "ok": True,
                "providers": {k: {"label": v["label"], "billing": v["billing"]}
                              for k, v in _T.PROVIDERS.items()},
                "edge_voices": _T.EDGE_VOICES,
                "zhipu_voices": _T.ZHIPU_VOICES,
                "sf_models": _T.SF_MODELS,
                "sf_voices": _T.SF_VOICES,
                "config": _voice_cfg_public(_T.voice_cfg()),
                "gsv": _T.gsv_status(_T.voice_cfg()),
                "gsv_voices": _T.gsv_voice_list(),
                "gsv_ft_models": [{"id": str(mid), "name": str(m.get("name") or mid)}
                                  for mid, m in (_F.load_index() or {}).items()],
            })
        if u.path == "/api/lark/meta":
            # 飞书互通：配置 + SDK 可用性
            import qq_lark as _L
            c = _L.cfg()
            c = dict(c)
            c.pop("app_secret", None)
            return self._reply(200, {"ok": True, "config": c,
                                     "sdk": _L.sdk_available()})
        if u.path == "/api/lark/chats":
            # 拉取机器人所在的飞书群（设置页下拉）
            import qq_lark as _L
            try:
                return self._reply(200, {"ok": True, "chats": _L.list_chats()})
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:200]})
        if u.path == "/api/usage":
            usage_path = pathlib.Path(os.path.join(DATA_DIR, "usage_log.jsonl"))
            now = time.time()
            bounds = {"d30": now - 30 * 86400, "d7": now - 7 * 86400}
            today_start = time.mktime(time.strptime(
                time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
            totals = {"total_tokens": 0, "total_calls": 0,
                      "d30_tokens": 0, "d30_calls": 0,
                      "d7_tokens": 0, "d7_calls": 0,
                      "today_tokens": 0, "today_calls": 0}
            daily = {}
            hourly = {}
            by_model = {}
            by_route = {}
            # 按用途聚合（PP-2）：code 维度全量桶 + 三档桶 + 路由×模型细分
            # （估算「跟随主链按实际落到的模型算」用的就是这份细分）。
            by_purpose = {}
            purpose_rng = {"d30": {}, "d7": {}, "today": {}}
            route_model = {}
            try:
                for ln in usage_path.read_text(encoding="utf-8").splitlines():
                    try:
                        r = json.loads(ln)
                    except ValueError:
                        continue
                    ts = float(r.get("ts", 0) or 0)
                    mt = int(r.get("total_tokens", 0) or 0)
                    mp = int(r.get("prompt_tokens", 0) or 0)
                    mc = int(r.get("completion_tokens", 0) or 0)
                    model = str(r.get("model", "?"))
                    totals["total_tokens"] += mt
                    totals["total_calls"] += 1
                    in_d30 = ts >= bounds["d30"]
                    in_d7 = ts >= bounds["d7"]
                    in_today = ts >= today_start
                    if in_d30:
                        totals["d30_tokens"] += mt
                        totals["d30_calls"] += 1
                        day = time.strftime("%Y-%m-%d", time.localtime(ts))
                        de = daily.setdefault(day, {"date": day, "tokens": 0, "calls": 0})
                        de["tokens"] += mt
                        de["calls"] += 1
                    if in_d7:
                        totals["d7_tokens"] += mt
                        totals["d7_calls"] += 1
                    if in_today:
                        totals["today_tokens"] += mt
                        totals["today_calls"] += 1
                        hour = time.strftime("%H:00", time.localtime(ts))
                        he = hourly.setdefault(hour, {"hour": hour, "tokens": 0, "calls": 0})
                        he["tokens"] += mt
                        he["calls"] += 1
                    e = by_model.setdefault(model, {"model": model, "calls": 0,
                                                    "prompt": 0, "completion": 0,
                                                    "total": 0, "_last": 0})
                    e["calls"] += 1
                    e["prompt"] += mp
                    e["completion"] += mc
                    e["total"] += mt
                    e["_last"] = max(e["_last"], ts)
                    # 按用途归一：空串/缺字段/旧记录里不认识的值一律归
                    # 「未标注」；认识的值（含新值 task/plugin）键保持路由名
                    # 原样（by_route 的既有键就是路由名，路由卡按它索引）
                    code = str(r.get("route") or "").strip()
                    if code not in PURPOSE_CODES:
                        code = ""
                    rt = code if code else PURPOSE_UNSET
                    er = by_route.setdefault(rt, {"route": rt, "calls": 0,
                                                  "prompt": 0, "completion": 0,
                                                  "total": 0})
                    er["calls"] += 1
                    er["prompt"] += mp
                    er["completion"] += mc
                    er["total"] += mt
                    pa = by_purpose.setdefault(code, [0, 0, 0, 0])
                    pa[0] += 1
                    pa[1] += mp
                    pa[2] += mc
                    pa[3] += mt
                    for rng, hit in (("d30", in_d30), ("d7", in_d7),
                                     ("today", in_today)):
                        if hit:
                            pe = purpose_rng[rng].setdefault(code, [0, 0, 0, 0])
                            pe[0] += 1
                            pe[1] += mp
                            pe[2] += mc
                            pe[3] += mt
                    rm = route_model.setdefault((code, model), [0, 0, 0, 0])
                    rm[0] += 1
                    rm[1] += mp
                    rm[2] += mc
                    rm[3] += mt
            except OSError:
                pass
            prices = _model_prices()
            rows = []
            for e in sorted(by_model.values(), key=lambda x: -x["total"]):
                row = {"model": e["model"], "calls": e["calls"],
                       "prompt": e["prompt"], "completion": e["completion"],
                       "total": e["total"],
                       "last": time.strftime("%m-%d %H:%M",
                                             time.localtime(e["_last"])) if e["_last"] else "-"}
                # 约花费（PP-2）：用户给该模型填了单价才有这一项（只显示）
                if prices:
                    cost = _usage_cost(prices, e["model"], e["prompt"],
                                       e["completion"])
                    if cost is not None:
                        row["cost"] = cost
                rows.append(row)
            route_rows = [{"route": e["route"], "calls": e["calls"],
                           "prompt": e["prompt"], "completion": e["completion"],
                           "total": e["total"]}
                          for e in sorted(by_route.values(), key=lambda x: -x["total"])]

            def purpose_rows(agg, tot_calls, tot_tokens):
                """按词表顺序输出按用途行（没数据的用途不给行）；
                call/token 占比分母＝对应范围的合计；约花费与「换用别的模型
                大约省多少」按该用途实际落到的模型算（只显示，不改任何设置）。
                省多少＝当前花费 − 有价其它模型里假设花费最小者的差，为正才给。"""
                out = []
                for code, name in list(PURPOSE_CATALOG) + [("", PURPOSE_UNSET)]:
                    a = agg.get(code)
                    if not a:
                        continue
                    row = {"code": code, "name": name, "calls": a[0],
                           "prompt": a[1], "completion": a[2], "total": a[3],
                           "call_ratio": round(a[0] / tot_calls, 6) if tot_calls else 0.0,
                           "token_ratio": round(a[3] / tot_tokens, 6) if tot_tokens else 0.0}
                    if prices:
                        used = {m for (cd, m) in route_model if cd == code}
                        cost_cur = 0.0
                        any_priced = False
                        for (cd, m), rm in route_model.items():
                            if cd != code:
                                continue
                            c = _usage_cost(prices, m, rm[1], rm[2])
                            if c is not None:
                                cost_cur += c
                                any_priced = True
                        if any_priced:
                            row["cost"] = round(cost_cur, 6)
                            alts = [(m, (a[1] * pi + a[2] * po) / 1e6)
                                    for m, (pi, po) in prices.items()
                                    if m not in used]
                            if alts:
                                m_best, alt = min(alts, key=lambda x: x[1])
                                save = round(cost_cur - alt, 6)
                                if save > 0:
                                    row["save"] = save
                                    row["save_model"] = m_best
                    out.append(row)
                return out

            purpose_all = purpose_rows(by_purpose, totals["total_calls"],
                                       totals["total_tokens"])
            purpose_ranges = {
                rng: purpose_rows(purpose_rng[rng],
                                  totals["%s_calls" % rng],
                                  totals["%s_tokens" % rng])
                for rng in ("d30", "d7", "today")}
            # 近30天逐日序列（无数据日补零，供趋势曲线）
            daily_rows = []
            for i in range(29, -1, -1):
                day = time.strftime("%Y-%m-%d", time.localtime(now - i * 86400))
                de = daily.get(day, {"date": day, "tokens": 0, "calls": 0})
                daily_rows.append({"date": day, "tokens": de["tokens"], "calls": de["calls"]})
            now_hour = int(time.strftime("%H", time.localtime(now)))
            hourly_rows = []
            for h in range(0, now_hour + 1):
                key = "%02d:00" % h
                he = hourly.get(key, {"hour": key, "tokens": 0, "calls": 0})
                hourly_rows.append({"label": key, "tokens": he["tokens"], "calls": he["calls"]})
            body = {"ok": True, **totals, "by_model": rows,
                    "by_route": route_rows,
                    # 用途词表（后端与页面共用这一份）与按用途表（含三档）
                    "purposes": [list(x) for x in PURPOSE_CATALOG]
                                + [["", PURPOSE_UNSET]],
                    "by_purpose": purpose_all,
                    "by_purpose_ranges": purpose_ranges,
                    "daily": daily_rows, "hourly": hourly_rows}
            if prices:
                body["prices"] = {m: list(v) for m, v in prices.items()}
            return self._reply(200, body)
        if u.path == "/api/reply-config":
            data = load_json_const(REPLY_CONFIG_PATH, {})
            try:
                _vp = min(1.0, max(0.0, float(data.get("vision_prob", 0.3))))
            except (TypeError, ValueError):
                _vp = 0.3
            # 表情包使用频率（缺键/坏值 → 默认 0.3）
            try:
                _srp = min(1.0, max(0.0, float(data.get("sticker_rate_prob", 0.3))))
            except (TypeError, ValueError):
                _srp = 0.3
            # 每库最多注入张数（缺键/坏值/布尔 → 0＝不限；钳 0–200）
            _smc_raw = data.get("sticker_menu_cap", 0)
            try:
                _smc = 0 if isinstance(_smc_raw, bool) \
                    else min(200, max(0, int(_smc_raw)))
            except (TypeError, ValueError):
                _smc = 0
            # 取图限频上限（用户可设）：缺键/坏值 → 默认（0 = 该项不限）。
            # 默认值与上限取 qq_common 那一份（daemon 兜底用的也是它，别各抄一遍）
            try:
                _rif_m = max(0, min(C.IMG_FETCH_PER_MIN[1], int(data.get(
                    "risk_limit_image_fetch_per_min", C.IMG_FETCH_PER_MIN[0]))))
            except (TypeError, ValueError):
                _rif_m = C.IMG_FETCH_PER_MIN[0]
            try:
                _rif_d = max(0, min(C.IMG_FETCH_PER_DAY[1], int(data.get(
                    "risk_limit_image_fetch_per_day", C.IMG_FETCH_PER_DAY[0]))))
            except (TypeError, ValueError):
                _rif_d = C.IMG_FETCH_PER_DAY[0]
            # 等到了就接上后续内容（2026-12-03）：开关只有明确 False 才算关
            # （与 daemon/agent 同一口径）；等待窗口秒数缺键/坏值 → 60，钳 10–600
            try:
                _wfw = max(10, min(600, int(data.get("wait_follow_window_sec", 60))))
            except (TypeError, ValueError):
                _wfw = 60
            # 艾特紧跟别人的图（WP-31，2026-12-17）：间隔秒数缺键/坏值 → 5，钳 1–30
            # （开关同一个口径：只有明确 False 才算关，与 daemon 一致）
            try:
                _oais = max(1, min(30, int(data.get("bare_at_other_image_sec", 5))))
            except (TypeError, ValueError):
                _oais = 5
            # 识图缩图边长（U-3b）：默认与合法范围都引 qq_common 的 ARCH_V2 表
            # （A-4 登记），管理台不再抄一份
            _vslo, _vshi = C.ARCH_V2_RANGES["vision_shrink_max_side"]
            return self._reply(200, {"ok": True,
                                     "reply_mode": data.get("reply_mode", "standard"),
                                     "keywords": data.get("keywords", []),
                                     "chat_probability": data.get("chat_probability", 0.15),
                                     "chat_interesting": data.get("chat_interesting", True),
                                     "chat_min_interval_sec": data.get("chat_min_interval_sec", 45),
                                     "vision_enabled": data.get("vision_enabled", False),
                                     "vision_mode": str(data.get("vision_mode") or "all")[:8],
                                     "vision_prob": _vp,
                                     "chat_max_len": data.get("chat_max_len", 80),
                                     "risk_limit_image_fetch": data.get("risk_limit_image_fetch", True),
                                     "risk_limit_image_fetch_per_min": _rif_m,
                                     "risk_limit_image_fetch_per_day": _rif_d,
                                     # 页面取图限频输入的 max/显示兜底/onchange 钳制从
                                     # 这几个字段渲染（MS1-8 同源）：上限与默认值引
                                     # qq_common 同一份，页面不再写第二个数
                                     "risk_limit_image_fetch_per_min_cap": C.IMG_FETCH_PER_MIN[1],
                                     "risk_limit_image_fetch_per_min_def": C.IMG_FETCH_PER_MIN[0],
                                     "risk_limit_image_fetch_per_day_cap": C.IMG_FETCH_PER_DAY[1],
                                     "risk_limit_image_fetch_per_day_def": C.IMG_FETCH_PER_DAY[0],
                                     "risk_proactive_downscale": data.get("risk_proactive_downscale", False),
                                     "risk_human_pace": data.get("risk_human_pace", True),
                                     "chat_anti_interrupt": data.get("chat_anti_interrupt", True),
                                     "web_search_enabled": data.get("web_search_enabled", False),
                                     "reaction_enabled": data.get("reaction_enabled", True),
                                     "reaction_emojis": data.get("reaction_emojis") or list(C.REACT_EMOJI_IDS),
                                     "sticker_rate_enabled": data.get("sticker_rate_enabled", False),
                                     "sticker_rate_prob": _srp,
                                     "sticker_menu_cap": _smc,
                                     "abuse_guard_enabled": data.get("abuse_guard_enabled", True),
                                     "task_bridge_enabled": data.get("task_bridge_enabled", True),
                                     "remote_control_enabled": data.get("remote_control_enabled", True),
                                     "draw_enabled": data.get("draw_enabled", True),
                                     "daily_review_enabled": data.get("daily_review_enabled", True),
                                     "econ_enabled": data.get("econ_enabled", False),
                                     "econ_manual": bool(data.get("econ_manual", False)),
                                     "econ_start": data.get("econ_start", "14:00"),
                                     "econ_end": data.get("econ_end", "18:00"),
                                     "econ_days": data.get("econ_days", [0, 1, 2, 3, 4]),
                                     # 降耗按路由（PP-2）：缺键/坏值＝None＝全部
                                     #（页面据此全选）；词表一并给出（复选框与
                                     # 按用途表共用同一份 PURPOSE_CATALOG）
                                     "econ_routes": (data.get("econ_routes")
                                                     if isinstance(data.get("econ_routes"), list)
                                                     else None),
                                     "purposes": [list(x) for x in PURPOSE_CATALOG],
                                     "econ_active": C.econ_active(data),
                                     "proactive_groups_enabled": data.get("proactive_groups_enabled", False),
                                     "proactive_private_enabled": data.get("proactive_private_enabled", False),
                                     "proactive_groups_probability": data.get("proactive_groups_probability",
                                                                               data.get("proactive_probability", 0.1)),
                                     "proactive_private_probability": data.get("proactive_private_probability",
                                                                                data.get("proactive_probability", 0.1)),
                                     "proactive_groups_min_interval_sec": data.get("proactive_groups_min_interval_sec",
                                                                                   data.get("proactive_min_interval_sec", 1800)),
                                     "proactive_private_min_interval_sec": data.get("proactive_private_min_interval_sec",
                                                                                    data.get("proactive_min_interval_sec", 1800)),
                                     "proactive_groups_silent_start": data.get("proactive_groups_silent_start", "22:00"),
                                     "proactive_groups_silent_end": data.get("proactive_groups_silent_end", "08:00"),
                                     "proactive_hourly_cap": data.get("proactive_hourly_cap", 2),
                                     "nudge_enabled": bool(data.get("nudge_enabled", True)),
                                     "nudge_group_enabled": bool(data.get("nudge_group_enabled", False)),
                                     "nudge_delay_min_sec": data.get("nudge_delay_min_sec", 150),
                                     "nudge_delay_max_sec": data.get("nudge_delay_max_sec", 300),
                                     "nudge_max_strikes": data.get("nudge_max_strikes", 2),
                                     "env_pulse_enabled": bool(data.get("env_pulse_enabled", False)),
                                     "member_profiles_enabled": bool(data.get("member_profiles_enabled", False)),
                                     "bili_scroll_enabled": bool(data.get("bili_scroll_enabled", False)),
                                     "bili_share_enabled": bool(data.get("bili_share_enabled", False)),
                                     "bili_scroll_window_min": data.get("bili_scroll_window_min", 180),
                                     "bili_scroll_keywords": str(data.get("bili_scroll_keywords", "")),
                                     "lean_ctx_enabled": data.get("lean_ctx_enabled", True),
                                     "dyn_ctx_enabled": data.get("dyn_ctx_enabled", True),
                                     # 按话题挑记忆（WP-12）：没写过的键（或值非法）
                                     # 按 recent 显示＝从前的做法
                                     "memory_recall": (str(data.get("memory_recall") or "")
                                                       if str(data.get("memory_recall") or "")
                                                       in ("recent", "keyword") else "recent"),
                                     # 上下文日志的开关：设置页「隐私与数据」卡要显示当前状态
                                     # （写入仍走 /api/ctx-log-toggle，运行日志页那个开关是同一个）
                                     "context_log_enabled": bool(data.get("context_log_enabled", True)),
                                     # 对话架构 v2：没在配置里写过的键取 agent 的默认值，页面显示的
                                     # 就是实际生效的
                                     "prompt_v2": bool(data.get("prompt_v2", C.ARCH_V2_DEFAULTS["prompt_v2"])),
                                     "reply_v2": bool(data.get("reply_v2", C.ARCH_V2_DEFAULTS["reply_v2"])),
                                     "reply_json": bool(data.get("reply_json", C.ARCH_V2_DEFAULTS["reply_json"])),
                                     "vision_caption": bool(data.get("vision_caption",
                                                                      C.ARCH_V2_DEFAULTS["vision_caption"])),
                                     "vision_caption_model": str(data.get("vision_caption_model")
                                                                 or C.ARCH_V2_DEFAULTS["vision_caption_model"]),
                                     "vision_caption_daily_cap": data.get(
                                         "vision_caption_daily_cap",
                                         C.ARCH_V2_DEFAULTS["vision_caption_daily_cap"]),
                                     # U-3a 识图前缩图 / 动图取首帧：默认与合法范围
                                     # 都引 qq_common 的 ARCH_V2 表（U-3b 改，A-4
                                     # 已登记），不再抄一份字面默认
                                     "vision_shrink_enabled": bool(data.get(
                                         "vision_shrink_enabled",
                                         C.ARCH_V2_DEFAULTS["vision_shrink_enabled"])),
                                     "vision_shrink_max_side": max(_vslo, min(
                                         _vshi, data.get("vision_shrink_max_side")
                                         if isinstance(data.get("vision_shrink_max_side"), int)
                                         and not isinstance(data.get("vision_shrink_max_side"), bool)
                                         else C.ARCH_V2_DEFAULTS["vision_shrink_max_side"])),
                                     "vision_gif_first_frame": bool(data.get(
                                         "vision_gif_first_frame",
                                         C.ARCH_V2_DEFAULTS["vision_gif_first_frame"])),
                                     # 会改变机器人表现的几项：没写过的键取默认值（=从前的做法，
                                     # 「直接@必须回应」除外）
                                     "direct_must_reply": bool(data.get(
                                         "direct_must_reply", C.ARCH_V2_DEFAULTS["direct_must_reply"])),
                                     "len_follow_group": bool(data.get(
                                         "len_follow_group", C.ARCH_V2_DEFAULTS["len_follow_group"])),
                                     "react_only": bool(data.get("react_only", C.ARCH_V2_DEFAULTS["react_only"])),
                                     "proactive_mode": (str(data.get("proactive_mode") or "")
                                                        if str(data.get("proactive_mode") or "")
                                                        in C.ARCH_V2_MODES["proactive_mode"]
                                                        else C.ARCH_V2_DEFAULTS["proactive_mode"]),
                                     "nudge_mode": (str(data.get("nudge_mode") or "")
                                                    if str(data.get("nudge_mode") or "")
                                                    in C.ARCH_V2_MODES["nudge_mode"]
                                                    else C.ARCH_V2_DEFAULTS["nudge_mode"]),
                                     "hist_lines": data.get("hist_lines", C.ARCH_V2_DEFAULTS["hist_lines"]),
                                     "hist_budget_chars": data.get(
                                         "hist_budget_chars", C.ARCH_V2_DEFAULTS["hist_budget_chars"]),
                                     "wait_gate_enabled": data.get("wait_gate_enabled", True),
                                     "burst_merge_enabled": data.get("burst_merge_enabled", True),
                                     "text_img_merge_enabled": data.get("text_img_merge_enabled", True),
                                     "wait_follow_enabled": data.get("wait_follow_enabled") is not False,
                                     "wait_follow_window_sec": _wfw,
                                     "bare_at_other_image_enabled": data.get("bare_at_other_image_enabled") is not False,
                                     "bare_at_other_image_sec": _oais,
                                     "botloop_guard_enabled": data.get("botloop_guard_enabled", True),
                                     "botloop_cooldown_min": data.get("botloop_cooldown_min", 60),
                                     "botloop_quiet_mode": data.get("botloop_quiet_mode", False),
                                     "botloop_quiet_minutes": data.get("botloop_quiet_minutes", 15),
                                     "botloop_verdict_intent": data.get("botloop_verdict_intent", False),
                                     # 统一工具循环（WP-07 A2a，2026-12-03 裁决默认开）：
                                     # 读不到、坏值按默认＝开，只有布尔 false 才算关
                                     # （与机器人侧 _tool_loop_on 一致）
                                     "tool_loop_enabled": data.get("tool_loop_enabled") is not False,
                                     # 复述确认（默认关）：不是布尔 true 的一律当关
                                     "tool_confirm_write": data.get("tool_confirm_write") is True,
                                     # D 批两个工具开关（默认关）：读取容错，
                                     # 不是布尔 true 的一律当关
                                     "tool_web_fetch_enabled": data.get("tool_web_fetch_enabled") is True,
                                     "tool_cross_chat_search": data.get("tool_cross_chat_search") is True,
                                     "tool_group_files_enabled": data.get("tool_group_files_enabled") is True,
                                     # 精简清单（lazydoc）：读取容错，
                                     # 不是布尔 true 的一律当关
                                     "tool_doc_lazy": data.get("tool_doc_lazy") is True,
                                     # 主人自然语言指令（C2b）：读取容错，不是布尔 true 的一律当关
                                     "owner_intent_enabled": data.get("owner_intent_enabled") is True,
                                     "proactive_private_silent_start": data.get("proactive_private_silent_start", "22:00"),
                                     "proactive_private_silent_end": data.get("proactive_private_silent_end", "08:00"),
                                     "token_limit_enabled": data.get("token_limit_enabled", False),
                                     "token_limit_hours": data.get("token_limit_hours", 1),
                                     "token_limit_max": data.get("token_limit_max", 100000)})
        if u.path == "/api/token-limit":
            cfg = load_json_const(REPLY_CONFIG_PATH, {})
            enabled = bool(cfg.get("token_limit_enabled"))
            try:
                hours = max(1, min(24, int(cfg.get("token_limit_hours", 1))))
                cap = int(cfg.get("token_limit_max", 0))
            except (TypeError, ValueError):
                hours, cap = 1, 0
            cutoff = time.time() - hours * 3600
            used = 0
            try:
                with open(os.path.join(C.DATA_DIR, "usage_log.jsonl"),
                          "r", encoding="utf-8") as f:
                    for ln in f:
                        try:
                            r = json.loads(ln)
                        except ValueError:
                            continue
                        if r.get("ts", 0) >= cutoff:
                            used += int(r.get("total_tokens", 0) or 0)
            except OSError:
                pass
            return self._reply(200, {"ok": True, "enabled": enabled, "used": used,
                                     "cap": cap, "hours": hours,
                                     "hold": bool(enabled and cap > 0 and used >= cap)})
        if u.path == "/api/group-names":
            r = proxy_get("127.0.0.1", _daemon_port(),
                          "/group-list" + ("?refresh=1" if q.get("refresh") else ""),
                          read_const(TOKEN_PATH), timeout=15)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/friend-names":
            r = proxy_get("127.0.0.1", _daemon_port(),
                          "/friend-list" + ("?refresh=1" if q.get("refresh") else ""),
                          read_const(TOKEN_PATH), timeout=15)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/gadmin":
            # 群管模块：配置加载（daemon /group-admin 转发）
            r = proxy_get("127.0.0.1", _daemon_port(), "/group-admin",
                          read_const(TOKEN_PATH), timeout=15)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/gadmin-chat":
            # 自然语言群管开关状态
            r = proxy_get("127.0.0.1", _daemon_port(), "/group-admin",
                          read_const(TOKEN_PATH), timeout=15)
            on = bool(isinstance(r, dict) and r.get("chat_enabled"))
            return self._reply(200, {"ok": True, "enabled": on})
        if u.path == "/api/backends":
            # 框架管理页元信息：注册表 + 当前框架 + 安装状态 + QQ 版本现场
            cfg = C.load_app_config()
            qqnt = C.qqnt_dir_resolved(cfg)
            qq_ver = C.qq_current_version(qqnt) if qqnt else ""
            napcat_on = bool(qqnt and os.path.isfile(
                os.path.join(qqnt, "NapCatWinBootMain.exe")))
            return self._reply(200, {
                "ok": True,
                "current": S.protocol_backend(cfg),
                "backends": S.PROTOCOL_BACKENDS,
                "llonebot_installed": S.llonebot_installed(cfg),
                "llonebot_dir": S.llonebot_dir(cfg),
                "llonebot_webui": S.llonebot_webui_url(cfg),
                "qq_version": str(qq_ver or ""),
                "qq_locked": S.qq_update_block_active(),
                "napcat_installed": napcat_on,
                "version_lock_cfg": bool(cfg.get("qq_version_lock", True)),
                # 外部协议端（WP-26b）：框架管理页新卡片与状态页「外部协议端」
                # 卡片的三个取值都从这一份回包来。地址只回去掉查询串的展示
                # 形式；令牌只报是否已设置，绝不回显
                "external_url": _ext_url_display(cfg.get("onebot_ws_url")),
                "external_token_set": bool(S.read_token_file("ws_token")),
                "external_media_mode": str(cfg.get("onebot_media_mode") or "auto"),
                "external_preset": _ext_preset_of(cfg)})
        if u.path == "/api/zcode-status":
            running = qq_proctree.is_running("ZCode.exe")
            cfg = C.load_app_config()
            return self._reply(200, {"ok": True,
                                     "installed": C.zcode_installed(),
                                     "running": running,
                                     "bridge": bool(cfg.get("zcode_bridge_enabled"))})
        if u.path == "/api/watchdog":
            cfg = C.load_app_config()
            with _wd_lock:
                snap = {"events": list(_wd_state["events"]),
                        "strikes": _wd_state["strikes"],
                        "last_check": _wd_state["last_check"],
                        "last_result": _wd_state["last_result"],
                        "busy": _wd_state["busy"]}
            return self._reply(200, {"ok": True,
                                     "enabled": bool(cfg.get("watchdog_enabled")),
                                     "mode": str(cfg.get("watchdog_mode") or "auto"),
                                     "interval": int(cfg.get("watchdog_interval") or 120),
                                     **snap})
        if u.path == "/api/backups":
            cfg = C.load_app_config()
            root = pathlib.Path(str(cfg.get("backup_dir") or "").strip()
                                or os.path.join(DATA_DIR, "backups"))
            items = []
            try:
                for sub in sorted(root.iterdir(), reverse=True):
                    if not sub.is_dir():
                        continue
                    n = sum(1 for f in C.backup_files_for(cfg)
                            if ((sub / os.path.basename(f)).is_file()
                                or (sub / os.path.basename(f)).is_dir()))
                    if n:
                        items.append({"name": sub.name, "files": n,
                                      "mtime": sub.stat().st_mtime})
            except OSError:
                pass
            return self._reply(200, {"ok": True, "backups": items,
                                     "root": str(root)})
        if u.path == "/api/devctrl-flow":
            import qq_bot_agent as _A
            return self._reply(200, {"ok": True, "flow": _A.devctrl_flow(),
                                     "defaults": _A._DEFAULT_FLOW})
        if u.path == "/api/devctrl-code":
            # 码的唯一有效来源在 agent 进程：UI 只做代理，绝不本地生成。
            r = proxy_get("127.0.0.1", _agent_port(), "/admin/devctrl-code",
                          read_const(TOKEN_PATH))
            if not r.get("ok"):
                return self._reply(200, {"ok": False, "code": "", "expires_in": 0,
                                         "error": r.get("error", "agent 未运行")})
            return self._reply(200, r)
        return self._reply(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if not self._authed(u, q):
            return self._reply(401, {"ok": False, "error": "unauthorized"})
        try:
            body = self._body()
        except _BodyError as e:
            return self._reply(e.code, {"ok": False, "error": e.msg})
        # ---- 只读小端点 ----
        if u.path == "/api/provider-labels":
            # 供应商显示名表（WP-27b；密钥页「来自环境变量」提示同源取数：
            # label 取自 C.API_PROVIDERS，不在页面里写死）。只读、无副作用、
            # 不含任何密钥
            return self._reply(200, {"ok": True, "labels": {
                str(k): str((v or {}).get("label") or k)
                for k, v in C.API_PROVIDERS.items()}})
        # ---- 框架管理（多协议后端）----
        if u.path == "/api/backend-switch":
            # 切换协议框架：停全部组件（两个协议端都停防残留）→ 改配置 →
            # 自动按新框架启动。用户数据/人设/记忆在 DATA_DIR 与框架无关。
            # cfg 在本函数后面别的路由分支才赋值——这里必须自己加载（此前漏了，
            # 三个框架管理接口一调用就 UnboundLocalError）
            cfg = C.load_app_config()
            pb = str(body.get("backend") or "").strip()
            if pb not in S.PROTOCOL_BACKENDS:
                return self._reply(400, {"ok": False, "error": "未知框架"})
            if pb == "llonebot" and not S.llonebot_installed(cfg):
                return self._reply(200, {"ok": False,
                                         "error": "LLOneBot 未安装：先在下方安装"})
            switch_token = ""
            switch_url = None        # 请求体带了 url（页面把输入框里的现值随请求带上）时才不是 None
            switch_mm = None
            switch_preset = None     # 请求体带了 preset（连接预设，WP-29）时才不是 None
            if pb == "external_ws":
                # 外部协议端（WP-26b）：地址校验必须加在停组件之前——
                # external_ws 已在注册表里，走到这里就意味着马上要停组件；
                # 地址没填好时一个组件都不许动。请求体带非空 ws_token 时先过
                # 字符校验（同样在停组件之前拒绝）。
                _u = str(cfg.get("onebot_ws_url") or "").strip()
                if "url" in body:
                    # 页面上「填了地址、还没点保存就点切换」是常见走法：带了
                    # 就以请求里的为准，切换时一并存下（不必先去点保存）
                    _u = str(body.get("url") or "").strip()
                if not _u or C.onebot_ws_url_error(_u):
                    return self._reply(
                        200, {"ok": False,
                              "error": "先在「外部 OneBot 设置」里填好地址"})
                if "media_mode" in body:
                    switch_mm = str(body.get("media_mode") or "").strip().lower()
                    if switch_mm not in ("auto", "base64", "file"):
                        return self._reply(
                            400, {"ok": False,
                                  "error": "富媒体方式只支持 auto / base64 / file"})
                if "preset" in body:
                    # 连接预设（WP-29）：同样在停组件之前校验——非法值时一个
                    # 组件都不许动、配置一字不改
                    switch_preset = str(body.get("preset") or "").strip().lower()
                    if switch_preset not in ("", "snowluma"):
                        return self._reply(
                            400, {"ok": False,
                                  "error": "连接预设只能是 通用 / SnowLuma"})
                _t = str(body.get("ws_token") or "").strip()
                if _t and any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in _t):
                    return self._reply(
                        400, {"ok": False,
                              "error": "OneBot WebSocket 令牌只允许可打印 ASCII 字符"})
                switch_token = _t
                switch_url = _u
            S.power_off(cfg, include_napcat=True)
            cfg["protocol_backend"] = pb
            if switch_url is not None:
                cfg["onebot_ws_url"] = switch_url
            if switch_mm is not None:
                cfg["onebot_media_mode"] = switch_mm
            if switch_preset is not None:
                cfg["onebot_ws_preset"] = switch_preset
            C.save_app_config(cfg)
            token_err = ""
            if switch_token:
                # 令牌在「停组件 → 保存配置」之后、「按新框架启动」之前写入
                # ws_token 文件（单一令牌源不变，daemon 启动时读现值）。
                # 没写成也不让整机停在「已停」：照常按新框架启动（用的是原来
                # 的令牌，多半连不上），把失败如实带回给页面
                try:
                    S.write_token_file("ws_token", switch_token)
                except OSError:
                    token_err = "访问令牌写入失败（数据目录不可写？）"
            notes = S.power_on(cfg)
            resp = {"ok": True, "backend": pb, "notes": notes}
            if token_err:
                resp["token_error"] = token_err
            return self._reply(200, resp)
        if u.path == "/api/external-ws-save":
            # 外部 OneBot 设置卡片的保存入口（WP-26b）。三项要么全存要么全不
            # 存：地址与富媒体方式存 app_config（两键 WP-26a 已登记进
            # DEFAULT_CONFIG），令牌只在当前后端是 external_ws 时写 ws_token
            # 文件。令牌只写不读：应答与日志都不回显令牌；地址只回去掉查询串
            # 的展示形式。token 键缺席或空串＝没填，不动令牌。
            cfg = C.load_app_config()
            url = str(body.get("url") or "").strip()
            if url:
                err = C.onebot_ws_url_error(url)
                if err:
                    return self._reply(200, {"ok": False, "error": err})
            mm = None
            if "media_mode" in body:
                mm = str(body.get("media_mode") or "").strip().lower()
                if mm not in ("auto", "base64", "file"):
                    return self._reply(
                        200, {"ok": False,
                              "error": "富媒体方式只能是 自动 / 内嵌 / 文件路径"})
            preset = None
            if "preset" in body:
                # 连接预设（WP-29）：同一条「全存或全不存」——校验放在写令牌
                # 与存配置之前，非法值时地址、富媒体方式、令牌一样都不许动
                preset = str(body.get("preset") or "").strip().lower()
                if preset not in ("", "snowluma"):
                    return self._reply(
                        200, {"ok": False,
                              "error": "连接预设只能是 通用 / SnowLuma"})
            tok = str(body.get("token") or "").strip()
            if tok:
                if S.protocol_backend(cfg) != "external_ws":
                    return self._reply(
                        200, {"ok": False,
                              "error": "先切换到外部 OneBot 再填访问令牌"})
                if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in tok):
                    return self._reply(
                        200, {"ok": False,
                              "error": "OneBot WebSocket 令牌只允许可打印 ASCII 字符"})
            if tok:
                # 先写令牌再存配置：写失败时配置保持原样（三项全不存）
                try:
                    S.write_token_file("ws_token", tok)
                except OSError:
                    return self._reply(
                        200, {"ok": False,
                              "error": "访问令牌写入失败（数据目录不可写？）"})
            cfg["onebot_ws_url"] = url
            if mm is not None:
                cfg["onebot_media_mode"] = mm
            if preset is not None:
                cfg["onebot_ws_preset"] = preset
            C.save_app_config(cfg)
            return self._reply(200, {
                "ok": True,
                "token_set": bool(S.read_token_file("ws_token")),
                "url": _ext_url_display(url),
                "preset": str(cfg.get("onebot_ws_preset") or "")})
        if u.path == "/api/onebot-test":
            # 测试连接（WP-26b）：用表单里的现值（没保存的也可以）与外部协议
            # 端握一次手——只握手、不发任何动作、总时限 8 秒、结束一律 close()。
            # 不写任何文件；应答与日志里都没有地址查询串与令牌。失败原因用
            # WP-26a 的错误分类表（ws_error_kind）与界面短语（ws_error_phrase）。
            import qq_daemon as QD
            url = str(body.get("url") or "").strip()
            tok = str(body.get("token") or "").strip()
            err = C.onebot_ws_url_error(url)
            if err:
                return self._reply(200, {"ok": False, "error_kind": "config",
                                         "error": err})
            box = {}
            done = threading.Event()
            ws = QD.WSClient(url, tok, on_status=lambda st, detail: None)

            def _probe():
                try:
                    ws.connect()      # 只握手：connect 返回即 connected
                    box["ok"] = True
                except BaseException as e:
                    box["exc"] = e
                finally:
                    try:
                        ws.close()
                    except Exception:
                        pass
                    done.set()

            threading.Thread(target=_probe, daemon=True).start()
            if not done.wait(8.0):
                try:
                    ws.close()
                except Exception:
                    pass
                return self._reply(200, {"ok": False, "error_kind": "timeout",
                                         "error": S.ws_error_phrase("timeout")})
            if box.get("ok"):
                return self._reply(200, {"ok": True})
            kind = QD.ws_error_kind(box.get("exc")) or "handshake"
            return self._reply(200, {"ok": False, "error_kind": kind,
                                     "error": S.ws_error_phrase(kind)})
        if u.path == "/api/ws-reconnect":
            # 通知 daemon 按当前设置重连外部协议端（改地址/令牌后无需重启组件；
            # daemon 端 POST /ws-reconnect 是 WP-26a 加的带控制令牌路由）
            r = proxy_post("127.0.0.1", _daemon_port(), "/ws-reconnect", {},
                           token=read_const(TOKEN_PATH))
            if isinstance(r, dict) and r.get("ok"):
                return self._reply(200, {"ok": True})
            return self._reply(200, {"ok": False, "error": "消息管道没有在运行"})
        if u.path == "/api/llonebot-install-path":
            # 从本地 zip 安装（在线下载被卡时的手动路径）
            cfg = C.load_app_config()
            p = str(body.get("path") or "").strip()
            if not p.lower().endswith(".zip") or not os.path.isfile(p):
                return self._reply(200, {"ok": False, "error": "zip 文件不存在"})
            msg = S.llonebot_install_zip(cfg, p)
            return self._reply(200, {"ok": ("失败" not in msg), "message": msg})
        if u.path == "/api/llonebot-download":
            # 在线下载 LLOneBot release 并安装。http.client 域名白名单逐跳
            # 跟随（302→objects.githubusercontent.com），数据进内存一次写盘
            import http.client as _hc
            import urllib.parse as _up
            zdst = pathlib.Path(C.DATA_DIR) / "llob.zip"
            cfg = C.load_app_config()
            _DL_HOSTS_OK = ("github.com", "gh-proxy.com")
            # 完整性：钉死官方 release 资产（v8.3.2 的 CLI-win-x64.zip）的大小与
            # sha256（取自 GitHub API 的 digest）。经第三方代理下载时这是唯一的
            # 防篡改手段；上游换包需同步更新这两个常量，否则一律放弃安装
            _LLOB_SIZE = 95713510
            _LLOB_SHA256 = "3b29f2bdaafbbb1e0e494e42d81da7566aeb16114e9eb42a5d168c59dbcadcb7"

            def _dl(start_url):
                cur = start_url
                for _hop in range(5):
                    pp = _up.urlsplit(cur)
                    host = pp.hostname or ""
                    if host not in _DL_HOSTS_OK and not (
                            host.endswith(".githubusercontent.com")
                            or host.endswith(".github.com")):
                        return False, "跳到了不认识的域名：" + host
                    conn = _hc.HTTPSConnection(host, timeout=180)
                    try:
                        conn.request("GET", pp.path + (("?" + pp.query)
                                                       if pp.query else ""),
                                     headers={"User-Agent": "zcode-qq-bot"})
                        r = conn.getresponse()
                        if r.status in (301, 302, 303, 307, 308):
                            loc = r.getheader("Location") or ""
                            r.read()
                            if not loc:
                                return False, "重定向无目标"
                            cur = loc if "://" in loc else \
                                "https://" + host + loc
                            continue
                        if r.status != 200:
                            r.read()
                            return False, "HTTP %d" % r.status
                        buf = bytearray()
                        while True:
                            chunk = r.read(1 << 17)
                            if not chunk:
                                break
                            buf.extend(chunk)
                            if len(buf) > _LLOB_SIZE:
                                # 超过钉死的官方大小：立即中止，不把任意大的内容读进内存
                                return False, "文件大小与官方 release 不符（已中止）"
                        import hashlib as _hl
                        if len(buf) != _LLOB_SIZE or \
                                _hl.sha256(bytes(buf)).hexdigest() != _LLOB_SHA256:
                            return False, "文件与官方 release 的大小或 sha256 不一致（已放弃）"
                        zdst.write_bytes(bytes(buf))
                        return True, ""
                    except Exception as e:
                        return False, repr(e)[:100]
                    finally:
                        conn.close()
                return False, "重定向超过 5 跳"

            base = ("https://github.com/LLOneBot/LLOneBot/releases/download/"
                    "v8.3.2/LuckyLillia-CLI-win-x64.zip")
            ok, err = _dl(base)
            if not ok:
                ok, err = _dl("https://gh-proxy.com/" + base)
            if not ok:
                try:
                    zdst.unlink()
                except OSError:
                    pass
                return self._reply(200, {"ok": False,
                                         "error": "下载失败：%s。请到 GitHub "
                                                  "Releases 手动下载 CLI-win-x64 "
                                                  "zip 后用「从本地 zip 安装」" % err})
            msg = S.llonebot_install_zip(cfg, str(zdst))
            try:
                zdst.unlink()
            except OSError:
                pass
            return self._reply(200, {"ok": ("失败" not in msg), "message": msg})
        # ---- 群管模块（daemon ctl 转发；机器人需为目标群管理员）----
        if u.path == "/api/gadmin-save":
            r = proxy_post("127.0.0.1", _daemon_port(), "/group-admin/save",
                           body, read_const(TOKEN_PATH), timeout=20)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/notice-send":
            r = proxy_post("127.0.0.1", _daemon_port(), "/notice-send",
                           body, read_const(TOKEN_PATH), timeout=20)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/gadmin-chat":
            # 自然语言群管开关设置（daemon /gadmin-chat）
            r = proxy_post("127.0.0.1", _daemon_port(), "/gadmin-chat",
                           body, read_const(TOKEN_PATH), timeout=15)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/notice-get":
            r = proxy_post("127.0.0.1", _daemon_port(), "/notice-get",
                           body, read_const(TOKEN_PATH), timeout=20)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/whole-ban":
            r = proxy_post("127.0.0.1", _daemon_port(), "/whole-ban",
                           body, read_const(TOKEN_PATH), timeout=20)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        if u.path == "/api/member-ban":
            r = proxy_post("127.0.0.1", _daemon_port(), "/member-ban",
                           body, read_const(TOKEN_PATH), timeout=20)
            return self._reply(200, r if isinstance(r, dict) else {"ok": False})
        # ---- MCP 服务桥（内置；来源=ZCode 已装服务 + 自定义 http）----
        if u.path == "/api/mcp/meta":
            import qq_mcp as _M
            cfg = _M.mcp_cfg()
            servers = []
            for s in _M.all_servers():
                spec = s["spec"]
                if s["type"] == "stdio":
                    detail = os.path.basename(str(spec.get("command") or ""))[:80]
                else:
                    detail = str(spec.get("url") or "")[:120]
                servers.append({
                    "name": s["name"], "source": s["source"], "type": s["type"],
                    "detail": detail,
                    "supported": s["type"] in ("stdio", "http", "sse"),
                    "on": _M.server_on(s["name"]) if s["type"] in ("stdio", "http", "sse") else False})
            zk_n = len([s for s in servers if s["source"] == "zcode"])
            return self._reply(200, {"ok": True, "enabled": bool(cfg.get("enabled")),
                                     "servers": servers,
                                     "doc_cap": _M.doc_cap_cfg(),
                                     "zcode_installed": bool(C.zcode_installed()),
                                     "zcode_config_found": os.path.isfile(_M.ZCODE_CONFIG),
                                     "zcode_mcp_count": zk_n})
        if u.path == "/api/mcp/toggle":
            import qq_mcp as _M
            cfg = _M.mcp_cfg()
            if body.get("global"):
                cfg["enabled"] = bool(body.get("on"))
            else:
                name = str(body.get("name") or "")[:48]
                if not any(s["name"] == name for s in _M.all_servers()):
                    return self._reply(200, {"ok": False, "error": "服务器不存在"})
                ent = dict(cfg["servers"].get(name) or {})
                ent["on"] = bool(body.get("on"))
                cfg["servers"][name] = ent
                if not ent["on"]:
                    _M.reset_client(name)   # 关闭即杀常驻子进程
            _M.save_mcp_cfg(cfg)
            return self._reply(200, {"ok": True})
        if u.path == "/api/mcp/settings":
            # MCP 桥杂项设置：doc_cap = 工具索引总长度上限（字符）
            import qq_mcp as _M
            cfg = _M.mcp_cfg()
            try:
                v = int(body.get("doc_cap"))
                cfg["doc_cap"] = max(500, min(20000, v))
            except (TypeError, ValueError):
                return self._reply(200, {"ok": False, "error": "上限需是 500-20000 的数字"})
            _M.save_mcp_cfg(cfg)
            return self._reply(200, {"ok": True, "doc_cap": cfg["doc_cap"]})
        if u.path == "/api/mcp/test":
            import qq_mcp as _M
            return self._reply(200, _M.test_server(str(body.get("name") or "")[:48]))
        if u.path == "/api/mcp/add-custom":
            # 表单模式：type/url/token/command/args + 高级字段（headers_lines
            # 每行 "Header: 值"、env_lines 每行 KEY=VALUE、timeout 秒、protocol）
            # JSON 模式：body.spec = 完整服务对象（ZCode 格式直接粘贴兼容：
            # {type,command,args,env,url,headers,timeout(ms 自动换算),protocol}）
            # stdio = 在本机运行用户指定的命令，UI 提示只添加信任来源。
            import re as _re
            import qq_mcp as _M

            def _norm_extras(ent):
                # timeout：秒；>1000 视为毫秒换算（ZCode 存 ms）；限 5-600
                if ent.get("timeout") is not None:
                    try:
                        t = float(ent["timeout"])
                        if t > 1000:
                            t /= 1000.0
                        t = max(5, min(600, int(t)))
                        ent["timeout"] = t
                    except (TypeError, ValueError):
                        ent.pop("timeout", None)
                # protocol：YYYY-MM-DD 形态才收（其余丢弃走默认）
                if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}",
                                      str(ent.get("protocol") or "")):
                    ent.pop("protocol", None)
                return ent

            def _parse_lines_kv(txt, sep_re):
                d = {}
                for ln in str(txt or "").splitlines():
                    ln = ln.strip()
                    if not ln or ln.startswith("#"):
                        continue
                    m = _re.match(sep_re, ln)
                    if m:
                        d[m.group(1).strip()[:64]] = m.group(2).strip()[:300]
                return d

            def _build_ent(sp):
                """单个服务对象 → (ent, err)。type 缺省但有 url 按 http；
                streamable_http 等别名经 norm_type 归一。"""
                if not isinstance(sp, dict):
                    return None, "配置需要是对象"
                t = _M.norm_type(sp.get("type")) or (
                    "http" if str(sp.get("url") or "").strip() else "")
                if not t:
                    return None, ("不支持的传输类型 %r（支持 http（含 streamable_http）/ sse / stdio）"
                                  % str(sp.get("type") or "")[:40])
                ent = {"type": t}
                if t == "stdio":
                    cmd = str(sp.get("command") or "").strip()[:200]
                    if not cmd:
                        return None, "stdio 服务缺 command"
                    ent["command"] = cmd
                    a = sp.get("args")
                    if isinstance(a, list):
                        ent["args"] = [str(x)[:200] for x in a][:32]
                    elif isinstance(a, str) and a.strip():
                        ent["args"] = [p.strip('"') for p in _re.findall(
                            r'"[^"]*"|\S+', a.strip())][:32]
                    else:
                        ent["args"] = []
                    if isinstance(sp.get("env"), dict):
                        ent["env"] = {str(k)[:64]: str(v)[:300]
                                      for k, v in list(sp["env"].items())[:32]}
                else:
                    url = str(sp.get("url") or "").strip()[:300]
                    if not (url.startswith("http://") or url.startswith("https://")):
                        return None, "url 需以 http(s):// 开头"
                    ent["url"] = url
                    if isinstance(sp.get("headers"), dict):
                        ent["headers"] = {str(k)[:64]: str(v)[:300]
                                          for k, v in list(sp["headers"].items())[:24]}
                if sp.get("timeout") is not None:
                    ent["timeout"] = sp["timeout"]
                if sp.get("protocol"):
                    ent["protocol"] = sp["protocol"]
                return _norm_extras(ent), ""

            def _dup(nm):
                return any(s["name"] == nm for s in _M.all_servers())

            def _safe_name(k):
                """服务名必须 ASCII（进 [MCP] 动作行协议）；中文键名转安全名。"""
                s = "".join(ch for ch in str(k)
                            if ch.isascii() and (ch.isalnum() or ch in "-_.")) \
                    .strip("-_.")[:24]
                import hashlib as _hl
                base = s if _re.fullmatch(r"[A-Za-z0-9_\-.]{1,24}", s) \
                    else ("mcp" + _hl.md5(str(k).encode("utf-8")).hexdigest()[:6])
                nm, n = base, 2
                while _dup(nm):
                    nm = "%s-%d" % (base, n)
                    n += 1
                return nm

            cfg = _M.mcp_cfg()
            spec_obj = body.get("spec")
            inner = spec_obj.get("mcpServers") if isinstance(spec_obj, dict) else None
            if isinstance(inner, dict) and inner:
                # ---- mcpServers 包装（Claude Desktop 配置整段粘贴，可一次多个）----
                items = [(k, v) for k, v in inner.items()
                         if isinstance(v, dict)][:12]
                if not items:
                    return self._reply(200, {"ok": False,
                                             "error": "mcpServers 里没有有效的服务配置"})
                typed = str(body.get("name") or "").strip()[:32]
                added, skipped = [], []
                for k, v in items:
                    nm = typed if (len(items) == 1 and typed) else _safe_name(k)
                    if not _re.fullmatch(r"[A-Za-z0-9_\-.]{1,32}", nm):
                        skipped.append("%s：名称非法" % k); continue
                    if _dup(nm):
                        skipped.append("%s：与现有服务重名" % nm); continue
                    ent, err = _build_ent(v)
                    if err:
                        skipped.append("%s：%s" % (str(k)[:24], err)); continue
                    cfg["custom"][nm] = ent
                    added.append(nm)
                if not added:
                    return self._reply(200, {"ok": False,
                                             "error": ("；".join(skipped)[:300]
                                                       or "没有可添加的服务")})
                _M.save_mcp_cfg(cfg)
                return self._reply(200, {"ok": True, "added": added,
                                         "skipped": skipped[:6]})
            name = str(body.get("name") or "").strip()[:32]
            if not _re.fullmatch(r"[A-Za-z0-9_\-.]{1,32}", name):
                return self._reply(200, {"ok": False,
                                         "error": "名称仅限 1-32 位字母/数字/-_."})
            if _dup(name):
                return self._reply(200, {"ok": False, "error": "与现有服务重名"})
            if isinstance(spec_obj, dict):
                # ---- 单服务 JSON ----
                ent, err = _build_ent(spec_obj)
                if err:
                    return self._reply(200, {"ok": False, "error": err})
            else:
                # ---- 表单模式 ----
                stype = _M.norm_type(body.get("type") or "http")
                if not stype:
                    return self._reply(200, {"ok": False,
                                             "error": "类型仅支持 http（含 streamable_http）/ sse / stdio"})
                ent = {"type": stype}
                if stype == "stdio":
                    command = str(body.get("command") or "").strip()[:200]
                    if not command:
                        return self._reply(200, {"ok": False,
                                                 "error": "stdio 服务需要可执行文件路径"})
                    ent["command"] = command
                    ent["args"] = [p.strip('"') for p in _re.findall(
                        r'"[^"]*"|\S+', str(body.get("args") or "").strip()[:600])][:32]
                    env = _parse_lines_kv(body.get("env_lines"), r"([^=]+?)\s*=\s*(.*)")
                    if env:
                        ent["env"] = env
                else:
                    url = str(body.get("url") or "").strip()[:300]
                    if not (url.startswith("http://") or url.startswith("https://")):
                        return self._reply(200, {"ok": False,
                                                 "error": "url 需以 http(s):// 开头"})
                    ent["url"] = url
                    hdrs = _parse_lines_kv(body.get("headers_lines"),
                                           r"([^:]+?)\s*:\s*(.*)")
                    token = str(body.get("token") or "").strip()[:200]
                    if token:
                        hdrs["Authorization"] = "Bearer " + token
                    if hdrs:
                        ent["headers"] = hdrs
                if str(body.get("timeout") or "").strip():
                    ent["timeout"] = body.get("timeout")
                if body.get("protocol"):
                    ent["protocol"] = body.get("protocol")
                ent = _norm_extras(ent)
            cfg["custom"][name] = ent
            _M.save_mcp_cfg(cfg)
            return self._reply(200, {"ok": True})
        if u.path == "/api/mcp/del-custom":
            import qq_mcp as _M
            name = str(body.get("name") or "")[:48]
            cfg = _M.mcp_cfg()
            if name in (cfg.get("custom") or {}):
                cfg["custom"].pop(name, None)
                _M.reset_client(name)
                _M.save_mcp_cfg(cfg)
                return self._reply(200, {"ok": True})
            return self._reply(200, {"ok": False, "error": "只能删除自定义服务"})
        if u.path == "/api/ctx-log-clear":
            # 清空全部上下文日志（写空文件而非删目录——agent 侧还在追加写）
            import glob as _glob
            import pathlib as _pl
            ctx_dir = os.path.join(DATA_DIR, "logs", "context")
            n = 0
            for fp in _glob.glob(os.path.join(ctx_dir, "ctx_*.jsonl")):
                try:
                    _pl.Path(fp).write_text("", encoding="utf-8")
                    n += 1
                except OSError:
                    pass
            return self._reply(200, {"ok": True, "cleared": n})
        if u.path == "/api/ctx-log-toggle":
            data = load_json_const(REPLY_CONFIG_PATH, {})
            data["context_log_enabled"] = bool(body.get("on"))
            # write_const 只收字符串。这里曾直接传字典，保存一律 500，开关从没真正生效过
            write_const(REPLY_CONFIG_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True,
                                     "enabled": data["context_log_enabled"]})
        # ---- 沙盒试聊（WP-35）：五个端点全 POST、走上面的 X-UI-Token 鉴权；
        # 启动/收尾都丢后台线程（最长约 60–70 秒），接口立即返回当前状态，
        # 页面按状态轮询；应答不带端口、令牌、路径 ----
        if u.path == "/api/sandbox/status":
            return self._reply(200, _sandbox_status_payload())
        if u.path == "/api/sandbox/start":
            cur = _sandbox_status_payload()
            if cur.get("state") in ("running", "starting"):
                return self._reply(200, cur)
            threading.Thread(target=_sandbox_start_job, daemon=True).start()
            return self._reply(200, {"ok": True, "state": "starting",
                                     "error": None,
                                     "tried": cur.get("tried") is True})
        if u.path == "/api/sandbox/send":
            text = str(body.get("text") or "").strip()
            if not text:
                # 去空白后为空的不发（文案用 A 段同一句常量，不另造）
                return self._reply(200, {"ok": False,
                                         "error": qq_sandbox.ERR_EMPTY_TEXT})
            if len(text) > 300:
                # 长度上限照管理台别处输入框的现行做法（/api/memory：1-300 字）
                return self._reply(400, {"ok": False,
                                         "error": "发送内容太长（最多 300 字）"})
            return self._reply(200, dict(qq_sandbox.SANDBOX.send(text)))
        if u.path == "/api/sandbox/history":
            try:
                since = int(body.get("since") or 0)
            except (TypeError, ValueError):
                since = 0
            h = qq_sandbox.SANDBOX.history(since)
            return self._reply(200, {"ok": True,
                                     "events": (h or {}).get("events") or [],
                                     "seq": (h or {}).get("seq") or 0})
        if u.path == "/api/sandbox/stop":
            cur = _sandbox_status_payload()
            if cur.get("state") != "stopped":
                # 收尾可能要等正在进行的启动收完尾：同样丢后台线程
                threading.Thread(target=_sandbox_stop_job, daemon=True).start()
            return self._reply(200, cur)
        if u.path == "/api/shutdown":
            # 桌面应用退出时用：先回执再退出本进程（daemon/agent 是独立进程，不受影响）
            self._reply(200, {"ok": True, "bye": True})
            threading.Thread(target=lambda: (time.sleep(0.2),
                                             _sandbox_shutdown_quiet(),
                                             os._exit(0)),
                             daemon=True).start()
            return
        if u.path == "/api/zcode-ctx/projects":
            # 读 ZCode 项目上下文（PP-3b）：列可配的项目（不读任何记忆/会话
            # 内容）。list_projects 不走开关（模块设计如此，它会把本机所有
            # 工作区的绝对路径列出来）——所以只能被这个带令牌鉴权的管理台
            # 端点调用；agent 与工具路径不 import 不调用它。
            import qq_zcode_ctx as _ZC
            cfg = C.load_app_config()
            try:
                root = _ZC.resolve_policy(cfg)["root"]
                items = _ZC.list_projects(root, log_fn=None)
            except _ZC.CtxDenied as e:
                return self._reply(200, {"ok": False, "error": str(e)})
            except Exception:
                # 第 1 轮修补 G：兜底不带原始异常文本（可能含路径）
                return self._reply(200, {"ok": False, "error": "内部错误：项目清单暂时读不了"})
            return self._reply(200, {"ok": True, "projects": items})
        if u.path == "/api/zcode-ctx/sessions":
            # 供管理台挑「会话范围」：列某项目的顶层会话（id/标题/创建时间/
            # 消息数，无正文）。用模块的 admin_sessions_list——模块里唯一不
            # 带 zcode_ctx_sessions 开关的列会话入口（主人得先挑会话才能开
            # 开关），项目仍必须在允许清单里；agent 与工具路径永远不用它。
            import qq_zcode_ctx as _ZC
            cfg = C.load_app_config()
            proj = body.get("project")
            try:
                rows = _ZC.admin_sessions_list(lambda: cfg, proj, log_fn=None)
            except _ZC.CtxDenied as e:
                return self._reply(200, {"ok": False, "error": str(e)})
            except Exception:
                # 第 1 轮修补 G：兜底不带原始异常文本（可能含路径）
                return self._reply(200, {"ok": False,
                                         "error": "内部错误：会话清单暂时读不了"})
            if isinstance(rows, dict) and not rows.get("ok"):
                return self._reply(200, {"ok": False,
                                         "error": str(rows.get("error") or "会话库暂时读不了")})
            return self._reply(200, {"ok": True, "sessions": rows})
        if u.path == "/api/pick-dir":
            _title = str(body.get("title") or "选择目录")[:40]
            def _pick():
                try:
                    import tkinter as tk
                    from tkinter import filedialog
                    root = tk.Tk()
                    root.withdraw()
                    root.attributes("-topmost", True)
                    d = filedialog.askdirectory(title=_title)
                    root.destroy()
                    return d or ""
                except Exception:
                    return ""
            import threading as _th
            box = {}
            t = _th.Thread(target=lambda: box.update(d=_pick()), daemon=True)
            t.start()
            t.join(timeout=120)
            return self._reply(200, {"ok": True, "dir": box.get("d", "")})
        if u.path == "/api/pick-zip":
            def _pickz():
                try:
                    import tkinter as tk
                    from tkinter import filedialog
                    root = tk.Tk()
                    root.withdraw()
                    root.attributes("-topmost", True)
                    f = filedialog.askopenfilename(
                        title="选择 NapCat Shell 压缩包",
                        filetypes=[("zip 压缩包", "*.zip")])
                    root.destroy()
                    return f or ""
                except Exception:
                    return ""
            import threading as _th
            boxz = {}
            tz = _th.Thread(target=lambda: boxz.update(f=_pickz()), daemon=True)
            tz.start()
            tz.join(timeout=120)
            return self._reply(200, {"ok": True, "file": boxz.get("f", "")})
        if u.path == "/api/update/run":
            import qq_update as _U
            cfg = C.load_app_config()
            if not bool(getattr(sys, "frozen", False)):
                return self._reply(200, {"ok": False, "error":
                    "源码模式不支持自动更新（请 git pull）；发布版才有此功能"})
            info = _U.check(cfg)
            if not info.get("ok"):
                return self._reply(200, {"ok": False, "error": info.get("error") or "检查失败"})
            if not info.get("newer"):
                return self._reply(200, {"ok": False, "error":
                    "已是最新版本 %s" % info.get("current")})
            threading.Thread(target=_U.run_update, args=(cfg,), daemon=True).start()
            return self._reply(200, {"ok": True, "latest": info.get("latest")})
        if u.path == "/api/napcat-open-login":
            cfg = C.load_app_config()
            if not S.port_open(6099):
                return self._reply(200, {"ok": False, "error":
                    "NapCat 还没启动（6099 端口未监听）：先点「启动机器人」，等它拉起 QQ + NapCat 后再试"})
            url = S.napcat_webui_url(cfg)
            try:
                import webbrowser
                webbrowser.open(url)
            except Exception:
                return self._reply(200, {"ok": False, "error": "打开浏览器失败",
                                         "url": url})
            return self._reply(200, {"ok": True, "url": url,
                                     "tokenized": "?token=" in url})
        if u.path == "/api/napcat-install":
            zpath = str(body.get("zip") or "").strip()
            if not zpath or not os.path.isfile(zpath):
                return self._reply(400, {"ok": False, "error": "先选择 zip 文件"})
            ok, msg = S.install_napcat_zip(C.load_app_config(), zpath)
            _appcfg_probe_reset()   # NapCat 刚装进 QQNT 目录，napcat_ok 重探
            return self._reply(200, {"ok": ok, "message": msg})
        if u.path == "/api/napcat-dl-start":
            import qq_napcat_dl as _ND
            return self._reply(200, _ND.start(
                C.load_app_config(), force=bool(body.get("force"))))
        if u.path == "/api/personas/pick-import":
            def _pickp():
                try:
                    import tkinter as tk
                    from tkinter import filedialog
                    root = tk.Tk()
                    root.withdraw()
                    root.attributes("-topmost", True)
                    f = filedialog.askopenfilename(
                        title="选择人设导出文件",
                        filetypes=[("人设文件", "*.json *.md *.txt"),
                                   ("所有文件", "*.*")])
                    root.destroy()
                    return f or ""
                except Exception:
                    return ""
            import threading as _th
            boxp = {}
            tp = _th.Thread(target=lambda: boxp.update(f=_pickp()), daemon=True)
            tp.start()
            tp.join(timeout=120)
            return self._reply(200, {"ok": True, "file": boxp.get("f", "")})
        if u.path == "/api/personas/import":
            import qq_persona_io as _PIO
            cnt, msg = _PIO.do_import(str(body.get("path") or ""))
            if not cnt:
                return self._reply(400, {"ok": False, "error": msg})
            return self._reply(200, {"ok": True, "count": cnt, "message": msg})
        if u.path == "/api/logs-export":
            # 导出诊断包：三源日志尾部 + 关键配置（脱敏）打包 zip；
            # 目录由前端先弹资源管理器目录选择框传入（未传则回落数据目录）
            import zipfile
            # 模型调用健康度快照（agent /admin/status 的 health）一并带走：
            # 排查「收到消息却不回」时先看机器人在不在抱怨调不到模型
            _mh = proxy_get("127.0.0.1", _agent_port(), "/admin/status",
                            read_const(TOKEN_PATH), timeout=4)
            _mh = _mh.get("health") if isinstance(_mh, dict) else None
            ddir = pathlib.Path(C.DATA_DIR)
            logs_dir = pathlib.Path(C.logs_dir())
            out_dir = pathlib.Path(str(body.get("dir") or "").strip() or str(ddir))
            if not out_dir.is_dir():
                return self._reply(400, {"ok": False,
                                         "error": "导出目录不存在：%s" % out_dir})
            out = out_dir / ("qqbot-diag-%s.zip" % time.strftime("%Y%m%d-%H%M%S"))
            out.resolve().relative_to(out_dir.resolve())  # 目标必须落在所选目录内
            def _mask(text):
                # 掩码所有疑似密钥/令牌的长 token，以及配置里明确是凭据的字段
                text = re.sub(r"[A-Za-z0-9]{24,}",
                              lambda m: m.group(0)[:6] + "…MASKED", text)
                return re.sub(
                    r'("(?:update_token|api_key|token|key|zhipu_api_key)"\s*:\s*")[^"]{6,}"',
                    r'\1MASKED"', text)
            with zipfile.ZipFile(str(out), "w", zipfile.ZIP_DEFLATED) as z:
                for name in ("daemon.log", "agent.log", "ui.log"):
                    lp = logs_dir / name
                    if lp.is_file():
                        try:
                            tail = lp.read_text(encoding="utf-8",
                                                errors="replace").splitlines()[-800:]
                            z.writestr(name, _mask("\n".join(tail)))
                        except OSError:
                            pass
                cfgs = {"app_config.json": ddir / "app_config.json",
                        "reply_config.json": ddir / "reply_config.json",
                        "group_whitelist.json": ddir / "group_whitelist.json",
                        "model_chain.json": ddir / "model_chain.json",
                        "model_routes.json": ddir / "model_routes.json"}
                for name, p in cfgs.items():
                    if p.is_file():
                        try:
                            z.writestr("config-" + name, _mask(p.read_text(
                                encoding="utf-8", errors="replace")))
                        except OSError:
                            pass
                if _mh:
                    z.writestr("agent-health.json",
                               _mask(json.dumps(_mh, ensure_ascii=False, indent=2)))
                z.writestr("说明.txt",
                           "诊断包由 ZCode QQ机器人 导出（日志各取末800行；配置中密钥已掩码）。\n"
                           "agent-health.json=模型调用健康度快照（在不在抱怨调不到模型）。\n"
                           "时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"))
            try:  # 导出后直接打开资源管理器定位到文件（免得用户找不到）
                os.startfile(str(out_dir))  # noqa: Windows 仅 UI 进程使用
            except Exception:
                pass
            return self._reply(200, {"ok": True, "path": str(out)})
        if u.path == "/api/devctrl-code":
            # 刷新 = 让 agent 立刻作废旧码并换新（代理请求）
            r = proxy_get("127.0.0.1", _agent_port(), "/admin/devctrl-code?refresh=1",
                          read_const(TOKEN_PATH))
            if not r.get("ok"):
                return self._reply(200, {"ok": False, "code": "", "expires_in": 0,
                                         "error": r.get("error", "agent 未运行")})
            return self._reply(200, r)
        if u.path == "/api/backup-now":
            # 立即备份 job 化（照表情库同步，U-3b）：POST 立即回 {task: id}，
            # 进度卡轮询；_backup_data 在任务线程里跑并逐项上报进度，成败按
            # 它的返回值如实显示——失败卡上是那句 error（不含路径），不再
            # 永远回 ok=True
            import qq_bot_agent as _A   # 先导入、再拿名额：导入抛异常时不会占着闸
            # （闸夹在「拿到名额」与「进 try」之间的话，抛一次之后永远 409）

            if not _BACKUP_JOB_LOCK.acquire(blocking=False):
                return self._reply(409, {"ok": False,
                                         "error": "已有一份备份正在进行，等它结束再试"})
            def _job(tid):
                try:
                    def _prog(pct, msg):
                        task_update(tid, phase="backup", pct=pct, msg=msg)
                    res = _A._backup_data(on_progress=_prog)
                    if not res.get("ok"):
                        # 失败：落 error 阶段，卡片显示 _backup_data 给的那句话
                        raise RuntimeError(str(res.get("error") or "备份失败"))
                    return res
                finally:
                    _BACKUP_JOB_LOCK.release()   # 成功、失败、异常都把名额还回去

            started = False
            try:
                tid = task_start("数据备份", _job)
                started = True
            finally:
                if not started:
                    _BACKUP_JOB_LOCK.release()
            return self._reply(200, {"ok": True, "task": tid})
        if u.path == "/api/qq-status":
            # 代理 daemon 的 QQ 在线状态设置（set_online_status NapCat 动作）
            kind = "away" if str(body.get("kind")) == "away" else "online"
            conn = http.client.HTTPConnection("127.0.0.1", _daemon_port(), timeout=12)
            try:
                payload = json.dumps({"kind": kind}).encode("utf-8")
                conn.request("POST", "/qq-status", body=payload, headers={
                    "Content-Type": "application/json",
                    "X-QQBot-Token": read_const(TOKEN_PATH)})
                r = json.loads(conn.getresponse().read().decode("utf-8"))
            finally:
                conn.close()
            return self._reply(200, r)
        if u.path == "/api/backup-restore":
            name = str(body.get("name") or "").strip()
            if not name or any(c in name for c in '\\/:*?"<>|') or name in (".", ".."):
                return self._reply(400, {"ok": False, "error": "备份名非法"})
            cfg = C.load_app_config()
            root = pathlib.Path(str(cfg.get("backup_dir") or "").strip()
                                or os.path.join(DATA_DIR, "backups"))
            src_dir = root / name
            if not src_dir.is_dir():
                return self._reply(400, {"ok": False, "error": "备份不存在: %s" % name})
            restored, missing, overlay = [], [], []
            kept_keys = []     # 保留本机现值的宿主设置（WP-33，只有 app_config.json 会填）

            def _rm_restore_path(p):
                if p.is_dir() and not p.is_symlink():
                    shutil.rmtree(str(p), ignore_errors=True)
                else:
                    try:
                        p.unlink()
                    except OSError:
                        pass

            for rel in C.backup_files_for(cfg):
                src = src_dir / os.path.basename(rel)
                dst = pathlib.Path(os.path.join(DATA_DIR, rel))
                if src.is_dir():
                    # 目录恢复（gsv_voices/、plugins_data/ 等）：三步换名——
                    # 先把 src 拷到同级 <dst>.restore.tmp；成功后 dst→.bak、
                    # tmp→dst，全成才删 bak。任何一步失败都把原目录保持原样
                    # （旧写法先 rmtree 再 copytree，失败即两边全空——2026-11-25 改）
                    tmp = dst.with_name(dst.name + ".restore.tmp")
                    bak = dst.with_name(dst.name + ".restore.bak")
                    _rm_restore_path(tmp)
                    try:
                        shutil.copytree(str(src), str(tmp))
                    except OSError:
                        _rm_restore_path(tmp)  # 半截拷贝也清掉
                        missing.append(rel)
                        continue
                    swapped = True
                    if dst.exists() or dst.is_symlink():
                        try:
                            _rm_restore_path(bak)
                            os.replace(str(dst), str(bak))
                        except OSError:
                            swapped = False  # dst 被占用改不了名（Windows 常见）
                    if swapped:
                        try:
                            os.replace(str(tmp), str(dst))
                        except OSError:
                            try:
                                os.replace(str(bak), str(dst))
                            except OSError:
                                pass  # 换不回就留着 bak（原数据在里面），不删
                            _rm_restore_path(tmp)
                            missing.append(rel)
                            continue
                        _rm_restore_path(bak)
                        restored.append(rel)
                        continue
                    # dst 改名失败：退回覆盖式复制（不删多余文件），返回里标注 overlay
                    try:
                        shutil.copytree(str(src), str(dst), dirs_exist_ok=True)
                        restored.append(rel)
                        overlay.append(rel)
                    except OSError:
                        missing.append(rel)
                    _rm_restore_path(tmp)
                    continue
                if not src.is_file():
                    continue
                kept = []
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    text = src.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    # 二进制/编码异常文件直接字节复制
                    try:
                        shutil.copyfile(str(src), str(dst))
                        restored.append(rel)
                    except OSError:
                        missing.append(rel)
                    continue
                if os.path.basename(rel) == "app_config.json":
                    # 宿主相关设置保留本机现值（WP-33）：端口、目录、协议框架、开机
                    # 自启这些跟这台电脑绑定，不用备份里的；其余键照旧取备份里的。
                    # 合并出任何岔子：这一项不恢复（本机配置原样）并记入 failed——
                    # 既不能拿备份里的宿主设置去盖本机的，也不能让后面的文件跟着不恢复
                    try:
                        text, kept = C.restore_app_config_text(text)
                    except Exception:
                        missing.append(rel)
                        continue
                tmp = dst.with_suffix(dst.suffix + ".restore.tmp")
                last = None
                for attempt in range(6):
                    try:
                        tmp.write_text(text, encoding="utf-8")
                        os.replace(str(tmp), str(dst))
                        last = None
                        break
                    except PermissionError as e:
                        last = e
                        time.sleep(0.08 * (attempt + 1))
                if last is not None:
                    try:
                        dst.write_text(text, encoding="utf-8")
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        missing.append(rel)
                        continue
                kept_keys = kept     # 真写进去了才算（上面几条没写成的路径都不记）
                restored.append(rel)
            return self._reply(200, {"ok": True, "restored": restored,
                                     "failed": missing, "overlay": overlay,
                                     "count": len(restored),
                                     "kept_host_keys": kept_keys})
        if u.path == "/api/config":
            cfg = load_json_const(MODEL_CHAIN_PATH, {})
            if "models" in body:
                models = body.get("models")
                def _entry_ok(x):
                    if isinstance(x, str):
                        return bool(x.strip())
                    return isinstance(x, dict) and bool(str(x.get("model", "")).strip())
                if not isinstance(models, list) or not models or \
                        not all(_entry_ok(m) for m in models[:8]):
                    return self._reply(400, {"ok": False, "error": "models 必须是非空数组(<=8)：模型名或{model,key}"})
                # 智谱模型名大小写敏感，统一转小写防止手滑（大写名会被平台报套餐失效）
                norm = []
                for m in models:
                    if isinstance(m, dict):
                        kid = str(m.get("key", "")).strip()[:40]
                        try:
                            ctx = max(4, min(128, int(m.get("ctx", 0))))
                        except (TypeError, ValueError):
                            ctx = 0
                        try:
                            mo = max(256, min(32768, int(m.get("max_out", 0))))
                        except (TypeError, ValueError):
                            mo = 0
                        # 可选单价（PP-2）：每百万 token，单位随用户账单；留空/坏值
                        # /非正数一律不落键（默认形态与从前逐字节一致）
                        pi = _price_field(m.get("price_in"))
                        po = _price_field(m.get("price_out"))
                        norm.append({"model": str(m["model"]).strip().lower(),
                                     **({"key": kid} if kid else {}),
                                     **({"ctx": ctx} if ctx else {}),
                                     **({"max_out": mo} if mo else {}),
                                     **({"price_in": pi} if pi else {}),
                                     **({"price_out": po} if po else {})})
                    else:
                        norm.append(str(m).strip().lower())
                cfg["models"] = norm
            if "vision_model" in body:
                vm = str(body.get("vision_model", "")).strip()
                if len(vm) > 60:
                    return self._reply(400, {"ok": False, "error": "视觉模型名过长"})
                cfg["vision_model"] = vm
            if "thinking" in body:
                th = body.get("thinking")
                if not isinstance(th, dict) or len(th) > 20:
                    return self._reply(400, {"ok": False, "error": "thinking 结构非法"})
                clean = {}
                for k, v in th.items():
                    if k == "_auto":
                        clean["_auto"] = bool(v)
                    elif k == "_default" and isinstance(v, dict):
                        clean["_default"] = {"enabled": bool(v.get("enabled", True)),
                                             "level": str(v.get("level", "high"))[:10]}
                    elif isinstance(k, str) and len(k) <= 60 and isinstance(v, dict):
                        clean[k.lower()] = {"enabled": bool(v.get("enabled", True)),
                                            "level": str(v.get("level", "high"))[:10]}
                cfg["thinking"] = clean
            write_const(MODEL_CHAIN_PATH, json.dumps(cfg, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/model-routes":
            # 按用途选模型：空请求体＝读取；带 routes/budget＝校验并保存
            # （原子写 model_routes.json，机器人每次调用时自己读，无需重启）。
            entries = _model_chain_entries()
            if "routes" not in body and "budget" not in body:
                cur = _model_routes_read()
                return self._reply(200, {"ok": True, "routes": cur["routes"],
                                         "budget": cur["budget"], "entries": entries,
                                         # 路由中文名＝用途词表前四条（同源，PP-2）
                                         "names": {k: PURPOSE_NAME[k]
                                                   for k in MODEL_ROUTE_NAMES}})
            routes_in = body.get("routes")
            budget_in = body.get("budget")
            if not isinstance(routes_in, dict):
                return self._reply(400, {"ok": False,
                                         "error": "routes 必须是一个对象：每个用途填空（跟随主链）或模型链里的一个条目"})
            if not isinstance(budget_in, dict):
                return self._reply(400, {"ok": False,
                                         "error": "budget 必须是一个对象：每个用途一项预算秒数（5–600）"})
            name_cn = {"reply": "回复", "gate": "该不该接话", "judge": "判定", "memo": "记忆"}
            for k in routes_in:
                if k not in MODEL_ROUTE_NAMES:
                    return self._reply(400, {"ok": False,
                                             "error": "「%s」不是有效的用途（只支持 reply/gate/judge/memo）" % k})
            for k in budget_in:
                if k not in MODEL_ROUTE_NAMES:
                    return self._reply(400, {"ok": False,
                                             "error": "「%s」不是有效的用途（只支持 reply/gate/judge/memo）" % k})
            chain_set = {(e["model"], e["key"]) for e in entries}
            norm_routes = {}
            for k in MODEL_ROUTE_NAMES:
                v = routes_in.get(k)
                if v is None:
                    norm_routes[k] = None
                elif isinstance(v, dict):
                    m = str(v.get("model", "")).strip()
                    kid = str(v.get("key", "")).strip()
                    if not m:
                        return self._reply(400, {"ok": False,
                                                 "error": "「%s」的模型名是空的：选模型链里的一个条目，或改回跟随主链" % name_cn[k]})
                    if (m, kid) not in chain_set:
                        return self._reply(400, {"ok": False,
                                                 "error": "「%s」选的模型不在模型链里：先到模型链添加它，再回来选" % name_cn[k]})
                    norm_routes[k] = {"model": m, **({"key": kid} if kid else {})}
                else:
                    return self._reply(400, {"ok": False,
                                             "error": "「%s」的值只能是空（跟随主链）或模型链里的一个条目" % name_cn[k]})
            norm_budget = {}
            for k in MODEL_ROUTE_NAMES:
                v = budget_in.get(k, MODEL_ROUTE_BUDGET_DEFAULTS[k])
                if isinstance(v, bool):
                    return self._reply(400, {"ok": False,
                                             "error": "「%s」的预算要是 5–600 的秒数" % name_cn[k]})
                try:
                    iv = int(v)
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False,
                                             "error": "「%s」的预算要是 5–600 的秒数" % name_cn[k]})
                if not (5 <= iv <= 600):
                    return self._reply(400, {"ok": False,
                                             "error": "「%s」的预算 %d 超出范围（5–600 秒）" % (name_cn[k], iv)})
                norm_budget[k] = iv
            write_const(MODEL_ROUTES_PATH, json.dumps(
                {"routes": norm_routes, "budget": norm_budget},
                ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True, "routes": norm_routes,
                                     "budget": norm_budget, "entries": entries})
        if u.path == "/api/groups":
            groups = body.get("groups")
            if not isinstance(groups, list) or len(groups) > 50 or \
                    not all(isinstance(g, str) and g.strip().isdigit() for g in groups):
                return self._reply(400, {"ok": False, "error": "groups 必须是群号字符串数组(<=50)"})
            cur = load_json_const(GROUPS_PATH, {})
            write_const(GROUPS_PATH, json.dumps(
                {"enabled": bool(body.get("enabled", cur.get("enabled", True))),
                 "allow_all": bool(body.get("allow_all", False)),
                 "groups": [g.strip() for g in groups]}, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/group-modes":
            gid = str(body.get("chat_id", "")).strip()
            if not gid.isdigit() or len(gid) > 12:
                return self._reply(400, {"ok": False, "error": "群号非法"})
            data = load_json_const(GROUP_MODES_PATH, {})
            if not isinstance(data, dict):
                data = {}
            ov = body.get("override")
            if ov is None:
                data.pop(gid, None)
                write_const(GROUP_MODES_PATH, json.dumps(
                    data, ensure_ascii=False, indent=2))
                return self._reply(200, {"ok": True, "cleared": True})
            if not isinstance(ov, dict):
                return self._reply(400, {"ok": False, "error": "override 必须是对象或 null"})
            # 字段级 merge：前端可只传改动的字段，未传字段保留该群已保存的覆盖
            clean = dict(data.get(gid, {})) if isinstance(data.get(gid), dict) else {}
            if "reply_mode" in ov:
                if ov["reply_mode"] not in ("standard", "keyword", "chat"):
                    return self._reply(400, {"ok": False, "error": "reply_mode 非法"})
                clean["reply_mode"] = ov["reply_mode"]
            if "keywords" in ov:
                kw = ov["keywords"]
                if not isinstance(kw, list) or len(kw) > 50 or \
                        not all(isinstance(k, str) and k.strip() for k in kw):
                    return self._reply(400, {"ok": False, "error": "keywords 非法"})
                clean["keywords"] = [k.strip() for k in kw][:50]
            if "chat_probability" in ov:
                try:
                    clean["chat_probability"] = min(1.0, max(
                        0.0, float(ov["chat_probability"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "chat_probability 非法"})
            if "chat_min_interval_sec" in ov:
                try:
                    clean["chat_min_interval_sec"] = max(0, min(
                        3600, int(ov["chat_min_interval_sec"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "interval 非法"})
            if "paused" in ov:
                clean["paused"] = bool(ov["paused"])
            if "proactive" in ov:
                # None=清除覆盖（跟随全局）；True/False=该群强制开/关主动发消息
                if ov["proactive"] is None:
                    clean.pop("proactive", None)
                    clean.pop("proactive_probability", None)
                    clean.pop("proactive_min_interval_sec", None)
                else:
                    clean["proactive"] = bool(ov["proactive"])
            if "proactive_probability" in ov:
                try:
                    clean["proactive_probability"] = min(1.0, max(0.0, float(ov["proactive_probability"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "概率非法"})
            if "proactive_min_interval_sec" in ov:
                try:
                    clean["proactive_min_interval_sec"] = max(300, min(86400, int(ov["proactive_min_interval_sec"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "间隔非法"})
            # 模式与暂停互斥（按本次请求判定）：请求设了模式即解除暂停，请求暂停即丢弃模式
            if "reply_mode" in ov:
                clean.pop("paused", None)
            if ov.get("paused"):
                clean.pop("reply_mode", None)
                clean.pop("proactive", None)
            if not clean:
                data.pop(gid, None)
            else:
                data[gid] = clean
            write_const(GROUP_MODES_PATH, json.dumps(
                data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True, "saved": clean})
        if u.path == "/api/private-config":
            # 合并式保存（曾整文件覆盖——typing 键被白名单保存抹掉的坑）
            cur = load_json_const(PRIVATE_CONFIG_PATH, {})
            wl = body.get("qq_whitelist")
            if "qq_whitelist" in body:
                if not isinstance(wl, list) or len(wl) > 100 or                     not all(isinstance(q, str) and q.strip().isdigit() for q in wl):
                    return self._reply(400, {"ok": False, "error": "qq_whitelist 必须是QQ号字符串数组(<=100)"})
                cur["qq_whitelist"] = [q.strip() for q in wl]
            if "enabled" in body:
                cur["enabled"] = bool(body.get("enabled"))
            if "allow_all" in body:
                cur["allow_all"] = bool(body.get("allow_all"))
            if "typing_enabled" in body:
                cur["typing_enabled"] = bool(body.get("typing_enabled"))
            if "typing_seconds" in body:
                try:
                    cur["typing_seconds"] = max(1, min(10, int(body.get("typing_seconds") or 2)))
                except (TypeError, ValueError):
                    cur["typing_seconds"] = 2
            write_const(PRIVATE_CONFIG_PATH, json.dumps(cur, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/reply-config":
            data = load_json_const(REPLY_CONFIG_PATH, {})
            if "reaction_enabled" in body:
                data["reaction_enabled"] = bool(body["reaction_enabled"])
            if "reaction_emojis" in body:
                ems = body["reaction_emojis"]
                if isinstance(ems, list):
                    data["reaction_emojis"] = [str(e) for e in ems
                                               if str(e) in C.REACT_EMOJI_IDS][:len(C.REACT_EMOJI_IDS)]
            if "reply_mode" in body:
                if body["reply_mode"] not in ("standard", "keyword", "chat"):
                    return self._reply(400, {"ok": False, "error": "reply_mode 非法"})
                data["reply_mode"] = body["reply_mode"]
            if "keywords" in body:
                kw = body["keywords"]
                if not isinstance(kw, list) or len(kw) > 50 or \
                        not all(isinstance(k, str) and k.strip() and len(k) <= 30 for k in kw):
                    return self._reply(400, {"ok": False, "error": "keywords 必须是非空字符串数组(<=50)"})
                data["keywords"] = [k.strip() for k in kw]
            if "chat_probability" in body:
                try:
                    data["chat_probability"] = min(1.0, max(0.0, float(body["chat_probability"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "chat_probability 必须是数字"})
            if "sticker_rate_enabled" in body:
                data["sticker_rate_enabled"] = bool(body["sticker_rate_enabled"])
            if "sticker_rate_prob" in body:
                try:
                    data["sticker_rate_prob"] = min(1.0, max(0.0, float(body["sticker_rate_prob"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "sticker_rate_prob 必须是数字"})
            if "sticker_menu_cap" in body:
                try:
                    data["sticker_menu_cap"] = min(200, max(
                        0, int(body["sticker_menu_cap"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "sticker_menu_cap 必须是整数"})
            # 等到了就接上后续内容（2026-12-03）：开关存布尔；时长存整数
            # （坏值回 400），int() 后钳 10–600
            if "wait_follow_enabled" in body:
                data["wait_follow_enabled"] = bool(body["wait_follow_enabled"])
            if "wait_follow_window_sec" in body:
                try:
                    data["wait_follow_window_sec"] = min(600, max(
                        10, int(body["wait_follow_window_sec"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "wait_follow_window_sec 必须是整数"})
            # 艾特紧跟别人的图（WP-31，2026-12-17）：开关存布尔（页面送 1/0）；
            # 间隔存整数（坏值回 400、不落盘），int() 后钳 1–30
            if "bare_at_other_image_enabled" in body:
                data["bare_at_other_image_enabled"] = bool(body["bare_at_other_image_enabled"])
            if "bare_at_other_image_sec" in body:
                try:
                    data["bare_at_other_image_sec"] = min(30, max(
                        1, int(body["bare_at_other_image_sec"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "bare_at_other_image_sec 必须是整数"})
            if "chat_interesting" in body:
                data["chat_interesting"] = bool(body["chat_interesting"])
            if "vision_enabled" in body:
                data["vision_enabled"] = bool(body["vision_enabled"])
            if "vision_mode" in body:
                data["vision_mode"] = str(body["vision_mode"] or "all")[:8]
            if "vision_prob" in body:
                try:
                    data["vision_prob"] = min(1.0, max(0.0, float(body["vision_prob"])))
                except (TypeError, ValueError):
                    pass
            if "chat_max_len" in body:
                try:
                    data["chat_max_len"] = max(0, min(500, int(body["chat_max_len"])))
                except (TypeError, ValueError):
                    pass
            if "risk_limit_image_fetch" in body:
                data["risk_limit_image_fetch"] = bool(body["risk_limit_image_fetch"])
            # 取图限频上限：int() 后钳到范围，坏值 → 默认（0 = 该项不限）；
            # 默认值与上限同 GET，取 qq_common 那一份
            if "risk_limit_image_fetch_per_min" in body:
                try:
                    data["risk_limit_image_fetch_per_min"] = max(0, min(
                        C.IMG_FETCH_PER_MIN[1], int(body["risk_limit_image_fetch_per_min"])))
                except (TypeError, ValueError):
                    data["risk_limit_image_fetch_per_min"] = C.IMG_FETCH_PER_MIN[0]
            if "risk_limit_image_fetch_per_day" in body:
                try:
                    data["risk_limit_image_fetch_per_day"] = max(0, min(
                        C.IMG_FETCH_PER_DAY[1], int(body["risk_limit_image_fetch_per_day"])))
                except (TypeError, ValueError):
                    data["risk_limit_image_fetch_per_day"] = C.IMG_FETCH_PER_DAY[0]
            if "risk_proactive_downscale" in body:
                data["risk_proactive_downscale"] = bool(body["risk_proactive_downscale"])
            if "risk_human_pace" in body:
                data["risk_human_pace"] = bool(body["risk_human_pace"])
            if "web_search_enabled" in body:
                data["web_search_enabled"] = bool(body["web_search_enabled"])
            if "abuse_guard_enabled" in body:
                data["abuse_guard_enabled"] = bool(body["abuse_guard_enabled"])
            for _feat in ("task_bridge_enabled", "remote_control_enabled",
                          "draw_enabled", "daily_review_enabled"):
                if _feat in body:
                    data[_feat] = bool(body[_feat])
            if "chat_anti_interrupt" in body:
                data["chat_anti_interrupt"] = bool(body["chat_anti_interrupt"])
            if "chat_min_interval_sec" in body:
                try:
                    data["chat_min_interval_sec"] = max(0, min(3600, int(body["chat_min_interval_sec"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "chat_min_interval_sec 必须是整数"})
            if "econ_enabled" in body:
                data["econ_enabled"] = bool(body["econ_enabled"])
                if not data["econ_enabled"]:
                    data["econ_manual"] = False
            if "econ_manual" in body:
                data["econ_manual"] = bool(body["econ_manual"])
            for _ek in ("econ_start", "econ_end"):
                if _ek in body:
                    v = str(body[_ek]).strip()
                    if not re.match(r"^([01]?\d|2[0-3]):[0-5]\d$", v):
                        return self._reply(400, {"ok": False, "error": "%s 应为 HH:MM" % _ek})
                    data[_ek] = v
            if "econ_days" in body:
                days = body["econ_days"]
                if not isinstance(days, list) or len(days) > 7 or \
                        not all(isinstance(d, int) and 0 <= d <= 6 for d in days):
                    return self._reply(400, {"ok": False, "error": "econ_days 应为 0-6 的星期数组"})
                data["econ_days"] = sorted(set(days))
            if "econ_routes" in body:
                # 降耗按路由（PP-2）：null＝删键（缺键＝全部，与从前一致）；
                # 列表＝只降名单内的路由（值域＝四条路由＋识图，去重保序）
                er = body["econ_routes"]
                if er is None:
                    data.pop("econ_routes", None)
                elif not isinstance(er, list) or \
                        not all(isinstance(x, str) and x in C.ECON_ROUTES for x in er):
                    return self._reply(400, {"ok": False, "error":
                                             "econ_routes 应为路由名数组（%s）或 null（全部）"
                                             % "/".join(C.ECON_ROUTES)})
                else:
                    seen = []
                    for x in er:
                        if x not in seen:
                            seen.append(x)
                    data["econ_routes"] = seen
            # 新模型落库时清掉旧三态/仅工作日字段
            for _old in ("econ_workdays_only", "econ_mode_override"):
                data.pop(_old, None)
            if "token_limit_enabled" in body:
                data["token_limit_enabled"] = bool(body["token_limit_enabled"])
            if "token_limit_hours" in body:
                try:
                    data["token_limit_hours"] = max(1, min(24, int(body["token_limit_hours"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "窗口应为 1-24 小时"})
            if "token_limit_max" in body:
                try:
                    data["token_limit_max"] = max(1000, min(2000000000, int(body["token_limit_max"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "上限应为 tokens 整数（≥1000）"})
            if "proactive_groups_enabled" in body:
                data["proactive_groups_enabled"] = bool(body["proactive_groups_enabled"])
            if "lean_ctx_enabled" in body:
                data["lean_ctx_enabled"] = bool(body["lean_ctx_enabled"])
            if "dyn_ctx_enabled" in body:
                data["dyn_ctx_enabled"] = bool(body["dyn_ctx_enabled"])
            # 按话题挑记忆（WP-12）：只接受 recent / keyword 两个值，
            # 别的值按 recent 存
            if "memory_recall" in body:
                _mr = str(body["memory_recall"] or "")
                data["memory_recall"] = _mr if _mr in ("recent", "keyword") else "recent"
            # 对话架构 v2 的四个开关 + 识图模型 / 每日上限
            for _v2 in C.ARCH_V2_BOOL_KEYS:
                if _v2 in body:
                    data[_v2] = bool(body[_v2])
            # 风格选项：枚举值不合法的回到默认，整数带上限
            for _mk, _allowed in C.ARCH_V2_MODES.items():
                if _mk in body:
                    _mv = str(body[_mk] or "")
                    data[_mk] = _mv if _mv in _allowed else C.ARCH_V2_DEFAULTS[_mk]
            for _ik, (_lo, _hi) in C.ARCH_V2_RANGES.items():
                if _ik in body:
                    try:
                        data[_ik] = max(_lo, min(_hi, int(body[_ik])))
                    except (TypeError, ValueError):
                        # 文案跟着键走（以前写死「历史窗口」，别的范围键填错时也对不上）
                        return self._reply(400, {"ok": False, "error": "%s应为 %d-%d 的整数" % (
                            _ARCH_V2_RANGE_NAMES.get(_ik, "「%s」" % _ik), _lo, _hi)})
            if "vision_caption_model" in body:
                # 留空就是空：不指定识图模型，按模型链的顺序找能看图的模型。
                # 以前留空会被换成某个厂商的型号（2026-11-25 改）
                _vcm = re.sub(r"[\s\"'{}\\]", "", str(body["vision_caption_model"] or ""))[:60]
                data["vision_caption_model"] = _vcm
            if "vision_caption_daily_cap" in body:
                try:
                    data["vision_caption_daily_cap"] = max(0, min(
                        5000, int(body["vision_caption_daily_cap"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "每日识图上限应为 0-5000 的整数"})
            # 识图前缩图 / 动图取首帧三个键（U-3b 起不再单列分支）：布尔两个
            # 在上面 ARCH_V2_BOOL_KEYS 循环、缩图边长在 ARCH_V2_RANGES 循环里
            # 统一登记与钳值，默认也引同一份表（A-4 登记）
            if "wait_gate_enabled" in body:
                data["wait_gate_enabled"] = bool(body["wait_gate_enabled"])
            if "burst_merge_enabled" in body:
                data["burst_merge_enabled"] = bool(body["burst_merge_enabled"])
            if "text_img_merge_enabled" in body:
                data["text_img_merge_enabled"] = bool(body["text_img_merge_enabled"])
            if "botloop_guard_enabled" in body:
                data["botloop_guard_enabled"] = bool(body["botloop_guard_enabled"])
            if "botloop_cooldown_min" in body:
                try:
                    data["botloop_cooldown_min"] = max(10, min(1440, int(body["botloop_cooldown_min"])))
                except (TypeError, ValueError):
                    pass
            if "botloop_quiet_mode" in body:
                data["botloop_quiet_mode"] = bool(body["botloop_quiet_mode"])
            if "botloop_quiet_minutes" in body:
                try:
                    data["botloop_quiet_minutes"] = max(1, min(120, int(body["botloop_quiet_minutes"])))
                except (TypeError, ValueError):
                    data["botloop_quiet_minutes"] = 15
            if "botloop_verdict_intent" in body:
                data["botloop_verdict_intent"] = bool(body["botloop_verdict_intent"])
            # 统一工具循环（WP-07 A2a）：逐键白名单登记（tool_loop_enabled 自 2026-12-03 起默认开，其余默认关）
            if "tool_loop_enabled" in body:
                data["tool_loop_enabled"] = bool(body["tool_loop_enabled"])
            if "tool_confirm_write" in body:
                data["tool_confirm_write"] = bool(body["tool_confirm_write"])
            # D 批两个工具开关：白名单登记，保存布尔值
            if "tool_web_fetch_enabled" in body:
                data["tool_web_fetch_enabled"] = bool(body["tool_web_fetch_enabled"])
            if "tool_cross_chat_search" in body:
                data["tool_cross_chat_search"] = bool(body["tool_cross_chat_search"])
            if "tool_group_files_enabled" in body:
                data["tool_group_files_enabled"] = bool(body["tool_group_files_enabled"])
            # 精简清单（lazydoc）：白名单登记，保存布尔值
            if "tool_doc_lazy" in body:
                data["tool_doc_lazy"] = bool(body["tool_doc_lazy"])
            # 主人自然语言指令（C2b）：白名单登记，保存布尔值
            if "owner_intent_enabled" in body:
                data["owner_intent_enabled"] = bool(body["owner_intent_enabled"])
            if "proactive_private_enabled" in body:
                data["proactive_private_enabled"] = bool(body["proactive_private_enabled"])
            for _nk in ("nudge_delay_min_sec", "nudge_delay_max_sec"):
                if _nk in body:
                    try:
                        data[_nk] = max(30, min(1800, int(body[_nk])))
                    except (TypeError, ValueError):
                        return self._reply(400, {"ok": False, "error": _nk + " 应为 30-1800 秒"})
            if "nudge_max_strikes" in body:
                try:
                    data["nudge_max_strikes"] = max(1, min(5, int(body["nudge_max_strikes"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "追问次数应为 1-5"})
            if "proactive_hourly_cap" in body:
                try:
                    data["proactive_hourly_cap"] = max(0, min(60, int(body["proactive_hourly_cap"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "总量上限应为 0-60 整数（0=不限）"})
            for _pk in ("env_pulse_enabled", "member_profiles_enabled",
                        "bili_scroll_enabled", "bili_share_enabled",
                        "nudge_enabled", "nudge_group_enabled"):
                if _pk in body:
                    data[_pk] = bool(body[_pk])
            if "bili_scroll_window_min" in body:
                try:
                    data["bili_scroll_window_min"] = max(30, min(1440, int(body["bili_scroll_window_min"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "周期应为 30-1440 分钟"})
            if "bili_scroll_keywords" in body:
                data["bili_scroll_keywords"] = str(body["bili_scroll_keywords"])[:120]
            for _pk in ("proactive_groups_probability", "proactive_private_probability"):
                if _pk in body:
                    try:
                        data[_pk] = min(1.0, max(0.0, float(body[_pk])))
                    except (TypeError, ValueError):
                        return self._reply(400, {"ok": False, "error": "概率应为 0-1 数字"})
            for _pk in ("proactive_groups_min_interval_sec", "proactive_private_min_interval_sec"):
                if _pk in body:
                    try:
                        data[_pk] = max(300, min(86400, int(body[_pk])))
                    except (TypeError, ValueError):
                        return self._reply(400, {"ok": False, "error": "间隔应为 300-86400 秒"})
            for _pk in ("proactive_groups_silent_start", "proactive_groups_silent_end",
                        "proactive_private_silent_start", "proactive_private_silent_end"):
                if _pk in body:
                    v = str(body[_pk]).strip()
                    if v and not re.match(r"^([01]?\d|2[0-3]):[0-5]\d$", v):
                        return self._reply(400, {"ok": False, "error": "%s 应为 HH:MM 或空" % _pk})
                    data[_pk] = v
            for _old in ("proactive_probability", "proactive_min_interval_sec"):
                data.pop(_old, None)
            write_const(REPLY_CONFIG_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/personas/save":
            name = str(body.get("name", "")).strip()
            text = str(body.get("text", ""))[:20000]
            if not name or name.startswith("_") or len(name) > 40 or "\n" in name:
                return self._reply(400, {"ok": False, "error": "人设名非法（禁下划线开头，<=40字，不含换行）"})
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            data[name] = text
            write_const(PERSONA_COLLECTION_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/persona-routes/save":
            routes = body.get("routes")
            if not isinstance(routes, list) or len(routes) > 100:
                return self._reply(400, {"ok": False, "error": "routes 应为 <=100 条的数组"})
            coll = load_json_const(PERSONA_COLLECTION_PATH, {})
            cleaned = []
            seen = set()
            for r in routes:
                if not isinstance(r, dict):
                    continue
                key = str(r.get("key", "")).strip()
                persona = str(r.get("persona", "")).strip()
                if key not in ("group:", "private:"):
                    m = re.match(r"^(group|private):(\d{5,12})$", key)
                    if not m:
                        return self._reply(400, {"ok": False,
                                                 "error": "路由 key 非法: %s" % key[:40]})
                if key.startswith("_") or persona.startswith("_"):
                    return self._reply(400, {"ok": False, "error": "键/人设名非法"})
                if persona not in coll:
                    return self._reply(400, {"ok": False,
                                             "error": "人设不存在: %s" % persona[:40]})
                if key in seen:
                    continue
                seen.add(key)
                cleaned.append({"key": key, "persona": persona})
            try:
                write_const(PERSONA_ROUTES_PATH, json.dumps(
                    {"routes": cleaned}, ensure_ascii=False, indent=2))
                return self._reply(200, {"ok": True, "count": len(cleaned)})
            except OSError as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/personas/rename":
            import re as _re
            _bad_seg = _re.compile(r'[/:*?"<>|\x00]')
            name = str(body.get("name", "")).strip()
            new_name = str(body.get("new_name", "")).strip()
            bad = _bad_seg.search(new_name) if new_name else True
            if (not name or not new_name or bad or new_name.startswith("_")
                    or len(new_name) > 40 or "\n" in new_name):
                return self._reply(400, {"ok": False,
                                         "error": "新人设名非法（禁下划线开头/特殊字符，<=40字）"})
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            if name not in data or name.startswith("_"):
                return self._reply(400, {"ok": False, "error": "人设不存在"})
            if new_name in data:
                return self._reply(400, {"ok": False, "error": "已存在同名人设"})
            new_coll = {}
            for k, v in data.items():
                if k == name:
                    new_coll[new_name] = v
                elif k == "_active":
                    new_coll[k] = new_name if v == name else v
                else:
                    new_coll[k] = v
            write_const(PERSONA_COLLECTION_PATH,
                        json.dumps(new_coll, ensure_ascii=False, indent=2))
            moved = []
            ev = load_json_const(EVOLVED_PATH, {})
            if isinstance(ev, dict) and name in ev:
                new_ev = {}
                for k, v in ev.items():
                    new_ev[new_name if k == name else k] = v
                write_const(EVOLVED_PATH, json.dumps(new_ev, ensure_ascii=False, indent=2))
                moved.append("自进化风格")
            st = load_json_const(STICKERS_PATH, {})
            if isinstance(st, dict) and isinstance(st.get(name), dict):
                new_st = {}
                for k, v in st.items():
                    new_st[new_name if k == name else k] = v
                entry = new_st[new_name]
                for it in entry.get("items", []):
                    f = str(it.get("file", ""))
                    if f.startswith(name + "/"):
                        it["file"] = new_name + f[len(name):]
                old_dir = STICKERS_ROOT / name
                if old_dir.is_dir():
                    try:
                        os.rename(str(old_dir), str(STICKERS_ROOT / new_name))
                    except OSError:
                        pass
                write_const(STICKERS_PATH, json.dumps(new_st, ensure_ascii=False, indent=2))
                moved.append("专属表情库")
            # 分对象人设路由同步改名
            rd = load_json_const(PERSONA_ROUTES_PATH, {})
            rr = rd.get("routes") if isinstance(rd, dict) else []
            hit = False
            for r in (rr or []):
                if isinstance(r, dict) and r.get("persona") == name:
                    r["persona"] = new_name
                    hit = True
            if hit:
                write_const(PERSONA_ROUTES_PATH, json.dumps(
                    {"routes": rr}, ensure_ascii=False, indent=2))
                moved.append("分对象人设路由")
            return self._reply(200, {"ok": True, "renamed": new_name,
                                     "moved": moved})
        if u.path == "/api/personas/switch":
            name = str(body.get("name", "")).strip()
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            if not name or name not in data:
                return self._reply(400, {"ok": False, "error": "人设不存在"})
            data["_active"] = name
            write_const(PERSONA_COLLECTION_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True, "active": name})
        if u.path == "/api/personas/delete":
            name = str(body.get("name", "")).strip()
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            if name.startswith("_"):
                return self._reply(400, {"ok": False, "error": "不能删除保留项"})
            if name not in data:
                return self._reply(400, {"ok": False, "error": "人设不存在"})
            if str(data.get("_active", "")) == name:
                return self._reply(400, {"ok": False, "error": "该人设正在使用，请先切换到其他设"})
            del data[name]
            write_const(PERSONA_COLLECTION_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            # 分对象人设清理：删掉指向该人设的路由，防悬空（这些对象自动回落全局激活人设）
            try:
                rd = load_json_const(PERSONA_ROUTES_PATH, {})
                routes = rd.get("routes") if isinstance(rd, dict) else []
                kept = [r for r in (routes or [])
                        if not (isinstance(r, dict) and r.get("persona") == name)]
                if len(kept) != len(routes or []):
                    write_const(PERSONA_ROUTES_PATH, json.dumps(
                        {"routes": kept}, ensure_ascii=False, indent=2))
            except OSError:
                pass
            return self._reply(200, {"ok": True})
        if u.path == "/api/app-config":
            cfg_in = body
            cleaned = {}
            _zc_ctx_note = ""   # 第 1 轮修补 D：未识别来源的键被忽略时给响应带的说明
            if "bot_qq" in cfg_in:
                v = str(cfg_in["bot_qq"]).strip()
                if v and not v.isdigit():
                    return self._reply(400, {"ok": False, "error": "机器人 QQ 必须是数字"})
                cleaned["bot_qq"] = v
            for k in ("bot_name_enabled", "owner_name_enabled"):
                if k in cfg_in:
                    cleaned[k] = bool(cfg_in[k])
            for k in ("bot_name_value", "owner_name_value"):
                if k in cfg_in:
                    cleaned[k] = str(cfg_in[k]).strip()[:12]
            if "owner_qq" in cfg_in:
                ov = str(cfg_in["owner_qq"]).strip()
                if ov and not ov.isdigit():
                    return self._reply(400, {"ok": False, "error": "主人 QQ 必须是数字"})
                cleaned["owner_qq"] = ov
            if "qqnt_dir" in cfg_in:
                cleaned["qqnt_dir"] = str(cfg_in["qqnt_dir"]).strip()
            if "protocol_backend" in cfg_in:
                pb = str(cfg_in["protocol_backend"]).strip()
                if pb not in ("napcat", "llonebot"):
                    return self._reply(400, {"ok": False, "error": "未知的协议框架"})
                cleaned["protocol_backend"] = pb
            if "llonebot_dir" in cfg_in:
                cleaned["llonebot_dir"] = str(cfg_in["llonebot_dir"]).strip()
            # 外部协议端（WP-26a）：地址与富媒体方式两键。地址空串＝还没配，
            # 非空过 qq_common.onebot_ws_url_error 的前后端共用校验（错误文案
            # 不带 URL 原文——查询串里可能有访问令牌）；富媒体方式只认三个值
            if "onebot_ws_url" in cfg_in:
                _ou = str(cfg_in["onebot_ws_url"]).strip()
                _ou_err = C.onebot_ws_url_error(_ou)
                if _ou_err:
                    return self._reply(400, {"ok": False, "error": _ou_err})
                cleaned["onebot_ws_url"] = _ou
            if "onebot_media_mode" in cfg_in:
                _om = str(cfg_in["onebot_media_mode"]).strip().lower()
                if _om not in ("auto", "base64", "file"):
                    return self._reply(
                        400, {"ok": False,
                              "error": "富媒体方式只支持 auto / base64 / file"})
                cleaned["onebot_media_mode"] = _om
            for k in ("napcat_ws_port", "llonebot_ws_port", "daemon_port",
                      "agent_admin_port", "ui_port"):
                if k in cfg_in:
                    try:
                        port = int(cfg_in[k])
                        if not (1024 <= port <= 65535):
                            raise ValueError
                        cleaned[k] = port
                    except (TypeError, ValueError):
                        return self._reply(400, {"ok": False, "error": "%s 必须是 1024-65535" % k})
            if "device_ctrl_enabled" in cfg_in:
                cleaned["device_ctrl_enabled"] = bool(cfg_in["device_ctrl_enabled"])
            if "device_ctrl_2fa" in cfg_in:
                cleaned["device_ctrl_2fa"] = bool(cfg_in["device_ctrl_2fa"])
            if "owner_auth_code_enabled" in cfg_in:
                cleaned["owner_auth_code_enabled"] = bool(cfg_in["owner_auth_code_enabled"])
            # 自进化（WP-13）：反馈总开关＋生效封顶；顺带修复既有缺陷——
            # 「保留上限 / 注入条数」两个键此前不在白名单里，自进化卡上那两个
            # 输入框保存的值一直被静默丢弃（取整、钳范围、坏值回默认）
            if "evolve_feedback_enabled" in cfg_in:
                cleaned["evolve_feedback_enabled"] = bool(cfg_in["evolve_feedback_enabled"])
            if "evolved_max_notes" in cfg_in:
                try:
                    cleaned["evolved_max_notes"] = max(30, min(300, int(cfg_in["evolved_max_notes"])))
                except (TypeError, ValueError):
                    cleaned["evolved_max_notes"] = 30
            if "evolved_inject_notes" in cfg_in:
                try:
                    cleaned["evolved_inject_notes"] = max(4, min(40, int(cfg_in["evolved_inject_notes"])))
                except (TypeError, ValueError):
                    cleaned["evolved_inject_notes"] = 12
            if "evolved_active_max" in cfg_in:
                try:
                    cleaned["evolved_active_max"] = max(20, min(100, int(cfg_in["evolved_active_max"])))
                except (TypeError, ValueError):
                    cleaned["evolved_active_max"] = 20
            if "device_ctrl_protected_dirs" in cfg_in:
                dirs = cfg_in["device_ctrl_protected_dirs"]
                if not isinstance(dirs, list) or len(dirs) > 20:
                    return self._reply(400, {"ok": False, "error": "保护目录列表非法"})
                cleaned["device_ctrl_protected_dirs"] = [
                    str(x).strip()[:260] for x in dirs if str(x).strip()]
            if "timezone" in cfg_in:
                cleaned["timezone"] = str(cfg_in["timezone"]).strip()[:50]
            if "owner_bilibili_uid" in cfg_in:
                uid = str(cfg_in["owner_bilibili_uid"]).strip()
                cleaned["owner_bilibili_uid"] = uid if uid.isdigit() and len(uid) <= 12 else ""
            for k in ("review_time", "backup_time"):
                if k in cfg_in:
                    v = str(cfg_in[k]).strip()
                    cleaned[k] = v if len(v) == 5 and v[2] == ":" and v[:2].isdigit() and v[3:].isdigit() else ""
            for k in ("backup_enabled", "sched_pause_enabled", "watchdog_enabled",
                      "qq_version_lock", "qq_status_auto", "zcode_bridge_enabled",
                      "zcode_handoff_enabled", "zcode_return_enabled",
                      "zcode_notify_enabled", "zcode_reports_enabled",
                      "zcode_sticker_enabled", "zcode_watch_enabled",
                      "zcode_cron_enabled", "zcode_context_enabled",
                      "zcode_ctx_memory", "zcode_ctx_sessions",
                      "zcode_ctx_write", "zcode_ctx_auto_index",
                      "ui_allow_sandbox_cors",
                      "device_ctrl_actions", "device_ctrl_open_allow_exe"):
                if k in cfg_in:
                    cleaned[k] = bool(cfg_in[k])
            # 读 ZCode 项目上下文（PP-3b）：清单 / 每项目会话范围 / 默认项目 /
            # 数据根 / 三个数值。范围值只认 null（全部）或会话 id 列表，其它
            # 形状 400（模块侧对非法值的语义是「一个不放行」，页面不该发出来）
            if "zcode_ctx_projects" in cfg_in:
                pr = cfg_in["zcode_ctx_projects"]
                if not isinstance(pr, list) or len(pr) > 50:
                    return self._reply(400, {"ok": False, "error": "项目清单非法（应为路径列表，最多 50 个）"})
                cleaned_pr = [str(x).strip()[:260] for x in pr if str(x).strip()]
                # 第 1 轮修补 D：未识别来源的目录（list_projects 里对不上工作区
                # 路径、workspace=None 的键）不可用——收到就忽略，并在响应里
                # 说明（不静默）。list_projects 读不了时放行原值（模块侧另有
                # 白名单校验，这里只是管理台侧的提示性过滤）。
                if cleaned_pr:
                    try:
                        import qq_zcode_ctx as _ZC2
                        _root2 = _ZC2.resolve_policy(C.load_app_config())["root"]
                        _orphan = {p.get("key") for p in _ZC2.list_projects(_root2)
                                   if not p.get("workspace")}
                        _kept = [x for x in cleaned_pr if x not in _orphan]
                        if len(_kept) != len(cleaned_pr):
                            _zc_ctx_note = (
                                "忽略了 %d 个「未识别来源」的项目（对不上已知工作区"
                                "路径，不能按项目定位）：%s"
                                % (len(cleaned_pr) - len(_kept),
                                   "、".join(cleaned_pr[i] for i, x in
                                             enumerate(cleaned_pr) if x in _orphan)[:200]))
                        cleaned_pr = _kept
                    except Exception:
                        pass
                cleaned["zcode_ctx_projects"] = cleaned_pr
            if "zcode_ctx_session_scope" in cfg_in:
                sc = cfg_in["zcode_ctx_session_scope"]
                if not isinstance(sc, dict) or len(sc) > 50:
                    return self._reply(400, {"ok": False, "error": "会话范围非法（应为项目键到 null 或列表的映射）"})
                sc_out = {}
                for pk, pv in sc.items():
                    k_s = str(pk).strip()[:260]
                    if not k_s:
                        continue
                    if pv is None:
                        sc_out[k_s] = None
                    elif isinstance(pv, list):
                        sc_out[k_s] = [str(x).strip()[:80] for x in pv
                                       if str(x).strip()][:500]
                    else:
                        return self._reply(400, {"ok": False, "error": "会话范围的值应为 null（全部）或会话 id 列表"})
                cleaned["zcode_ctx_session_scope"] = sc_out
            if "zcode_ctx_default_project" in cfg_in:
                cleaned["zcode_ctx_default_project"] = \
                    str(cfg_in["zcode_ctx_default_project"]).strip()[:260]
            if "zcode_ctx_root" in cfg_in:
                cleaned["zcode_ctx_root"] = str(cfg_in["zcode_ctx_root"]).strip()[:260]
            for k, lo, hi, dft in (("zcode_ctx_read_budget", 200, 50000, 3400),
                                   ("zcode_ctx_write_max", 100, 20000, 1500),
                                   ("zcode_ctx_write_daily", 1, 500, 20)):
                if k in cfg_in:
                    try:
                        cleaned[k] = max(lo, min(hi, int(cfg_in[k])))
                    except (TypeError, ValueError):
                        cleaned[k] = dft
            if "backup_dir" in cfg_in:
                cleaned["backup_dir"] = str(cfg_in["backup_dir"]).strip()[:260]
            if "logs_dir" in cfg_in:
                cleaned["logs_dir"] = str(cfg_in["logs_dir"]).strip()[:260]
            if "logs_autoclean_enabled" in cfg_in:
                cleaned["logs_autoclean_enabled"] = bool(cfg_in["logs_autoclean_enabled"])
            if "logs_keep_days" in cfg_in:
                try:
                    cleaned["logs_keep_days"] = max(1, min(365, int(cfg_in["logs_keep_days"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "日志保留天数应为 1-365 整数"})
            if "agent_workers" in cfg_in:
                try:
                    cleaned["agent_workers"] = max(1, min(8, int(cfg_in["agent_workers"])))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "并发会话数应为 1-8 整数"})
            if "api_proxy" in cfg_in:
                px = str(cfg_in["api_proxy"]).strip()[:120]
                if px and px == _mask_url_cred(
                        str(C.load_app_config().get("api_proxy") or "")):
                    pass  # 打码串原样提交 = 用户没改（页面已不回原值），保持原值不写
                elif px:
                    if "//" not in px:
                        px = "http://" + px
                    up = urllib.parse.urlsplit(px)
                    if up.scheme not in ("http", "https") or not up.hostname:
                        return self._reply(400, {"ok": False, "error": "代理格式应为 host:port 或 http://host:port"})
                    cleaned["api_proxy"] = px
                else:
                    cleaned["api_proxy"] = ""  # 留空 = 直连（清空，语义不变）
            if "allow_local_api" in cfg_in:
                # 允许连接本机或内网的模型服务（WP-27c）：只认 True/False/0/1（照
                # plugin_sandbox_enabled 的写法）。不用多数布尔键的 bool(...)：
                # 那会把字符串 "true" 转成真存进配置，等于绕过了「人工打开」——
                # 这个开关只认布尔 True（qq_common.local_api_allowed）。别的值不动
                # 这个键；键不在请求体里就不动它
                _v = cfg_in["allow_local_api"]
                if isinstance(_v, bool) or (isinstance(_v, int)
                                            and not isinstance(_v, bool)
                                            and _v in (0, 1)):
                    cleaned["allow_local_api"] = bool(_v)
            for k in ("backup_keep_days", "backup_keep_copies"):
                if k in cfg_in:
                    try:
                        cleaned[k] = max(1, min(365, int(cfg_in[k])))
                    except (TypeError, ValueError):
                        pass
            if "backup_excluded" in cfg_in:
                valid = {g["group"] for g in C.BACKUP_GROUPS}
                cleaned["backup_excluded"] = [str(x) for x in
                                              (cfg_in["backup_excluded"] or [])
                                              if str(x) in valid][:len(valid)]
            if "update_check" in cfg_in:
                cleaned["update_check"] = bool(cfg_in["update_check"])
            if "update_repo" in cfg_in:
                rp = str(cfg_in["update_repo"]).strip()[:120]
                if rp and (rp.count("/") != 1 or any(c in rp for c in " \t\\?#")):
                    return self._reply(400, {"ok": False, "error": "更新源格式应为 owner/name"})
                cleaned["update_repo"] = rp or C.DEFAULT_UPDATE_REPO
            if "update_token" in cfg_in:
                tv = str(cfg_in["update_token"]).strip()
                if tv != "***":  # 占位符 = 用户没改（页面已不回原值），保持原值不写
                    if len(tv) > 300 or any(c.isspace() for c in tv):
                        return self._reply(400, {"ok": False, "error": "GitHub Token 格式异常"})
                    cleaned["update_token"] = tv
            if "update_skip_version" in cfg_in:
                cleaned["update_skip_version"] = str(
                    cfg_in["update_skip_version"]).strip()[:20]
            if "update_mirror" in cfg_in:
                mv = str(cfg_in["update_mirror"]).strip()[:160] or "auto"
                if mv not in ("auto", "off"):
                    if not mv.startswith("https://"):
                        return self._reply(400, {"ok": False,
                                                 "error": "加速镜像必须是 https:// 开头"})
                    if not mv.endswith("/"):
                        mv += "/"
                cleaned["update_mirror"] = mv
            if "user_blacklist" in cfg_in:
                bl = cfg_in["user_blacklist"]
                if not isinstance(bl, list) or len(bl) > 200:
                    return self._reply(400, {"ok": False, "error": "黑名单列表非法（最多 200 个）"})
                out_bl, seen = [], set()
                for x in bl:
                    v = str(x).strip()
                    if not v:
                        continue
                    if not v.isdigit() or not (5 <= len(v) <= 12):
                        return self._reply(400, {"ok": False, "error": "黑名单里的 %r 不是合法 QQ 号" % v[:14]})
                    if v not in seen:
                        seen.add(v)
                        out_bl.append(v)
                cleaned["user_blacklist"] = out_bl
            if "weather_city" in cfg_in:
                wc = re.sub(r"[\r\n\t]", "", str(cfg_in["weather_city"]).strip())[:30]
                cleaned["weather_city"] = wc
            for k in ("sched_pause_start", "sched_pause_end"):
                if k in cfg_in:
                    v = str(cfg_in[k]).strip()
                    cleaned[k] = v if len(v) == 5 and v[2] == ":" and v[:2].isdigit() and v[3:].isdigit() else ""
            if "watchdog_mode" in cfg_in:
                cleaned["watchdog_mode"] = "alert" if str(cfg_in["watchdog_mode"]) == "alert" else "auto"
            if "watchdog_interval" in cfg_in:
                try:
                    cleaned["watchdog_interval"] = max(60, min(600, int(cfg_in["watchdog_interval"])))
                except (TypeError, ValueError):
                    pass
            if "plugin_unzip_max_mb" in cfg_in:
                # 插件包解压后总大小上限（MB），0＝不限；坏值不动这个键（与
                # watchdog_interval 同一惯例），越界钳回合法范围（P-1 定的尺子）
                try:
                    cleaned["plugin_unzip_max_mb"] = max(0, min(
                        4096, int(cfg_in["plugin_unzip_max_mb"])))
                except (TypeError, ValueError):
                    pass
            if "plugin_unzip_max_files" in cfg_in:
                # 插件包条目数上限（文件＋目录都算），0＝不限
                try:
                    cleaned["plugin_unzip_max_files"] = max(0, min(
                        100000, int(cfg_in["plugin_unzip_max_files"])))
                except (TypeError, ValueError):
                    pass
            if "plugin_sandbox_enabled" in cfg_in:
                # 插件沙箱总开关（WP-16 D3）：一律转成 bool，只认 True/False/1/0
                #（其它值不动这个键）；键不在请求体里就不动它
                _v = cfg_in["plugin_sandbox_enabled"]
                if isinstance(_v, bool) or (isinstance(_v, int)
                                            and not isinstance(_v, bool)
                                            and _v in (0, 1)):
                    cleaned["plugin_sandbox_enabled"] = bool(_v)
            if "auto_power_on" in cfg_in:
                cleaned["auto_power_on"] = bool(cfg_in["auto_power_on"])
            if "close_action" in cfg_in:
                if cfg_in["close_action"] not in ("tray", "exit_app", "exit_all"):
                    return self._reply(400, {"ok": False, "error": "close_action 非法"})
                cleaned["close_action"] = cfg_in["close_action"]
            merged = C.save_app_config(cleaned)
            _appcfg_probe_reset()   # qqnt_dir 等键影响探测值，立刻失效重探
            _sb_reload = True
            if "plugin_sandbox_enabled" in cleaned:
                # 让 agent 的热加载感知到开关变了（qq_plugins.load_all_if_changed
                # 按状态文件的修改时间判断）：文件已存在只更新修改时间——不读出
                # 再写回，避免和同一瞬间的插件启停互相覆盖；不存在才落一份空状态
                #（与「启停插件」那条路径同一写法）
                try:
                    import qq_plugins as _qp
                    if os.path.isfile(_qp.STATE_PATH):
                        os.utime(_qp.STATE_PATH, None)
                    else:
                        write_const(_qp.STATE_PATH, "{}")
                except OSError:
                    # 没能通知到 agent（它就不会热加载）：如实回给页面，页面不写
                    # 「即时生效」——说了而实际没触发等于说假话
                    _sb_reload = False
            # 回包同样不回密钥原值（与 GET 同一套打码规则）
            pub = dict(merged)
            pub.pop("update_token", None)
            pub["update_token_set"] = _secret_set(merged.get("update_token"))
            pub["api_proxy"] = _mask_url_cred(merged.get("api_proxy"))
            if "plugin_sandbox_enabled" in cleaned:
                pub["plugin_sandbox_reload"] = _sb_reload
            if _zc_ctx_note:
                pub["note"] = _zc_ctx_note   # 第 1 轮修补 D：忽略了未识别来源的键
            return self._reply(200, {"ok": True, **pub})
        if u.path == "/api/apikey":
            key = str(body.get("key", "")).strip()
            if not key or len(key) > 200 or any(c.isspace() for c in key):
                return self._reply(400, {"ok": False, "error": "key 格式异常"})
            (pathlib.Path(API_KEY_PATH)).write_text(key, encoding="utf-8")
            return self._reply(200, {"ok": True})
        if u.path == "/api/autostart":
            enable = bool(body.get("enable"))
            ok, msg = S.set_autostart(enable)
            _appcfg_probe_reset()   # 开机自启刚改过，探测缓存立刻失效
            return self._reply(200 if ok else 400, {"ok": ok, "message": msg,
                                                    "enabled": enable})
        if u.path == "/api/switch-account":
            new_qq = str(body.get("qq") or "").strip()
            if not new_qq.isdigit() or not (5 <= len(new_qq) <= 12):
                return self._reply(400, {"ok": False, "error": "QQ 号格式不对"})
            with _boot_lock:
                if _boot_state["running"]:
                    return self._reply(200, {"ok": False, "started": False,
                                             "error": "有启动/切换任务正在进行，稍后再试"})
            cfg = C.load_app_config()
            old_qq = str(cfg.get("bot_qq") or "").strip()
            if new_qq == old_qq:
                return self._reply(200, {"ok": False,
                                         "error": "和当前登录的机器人 QQ 相同，无需切换"})
            C.save_app_config({"bot_qq": new_qq})
            with _boot_lock:
                _boot_state.update({"running": True, "done": False, "failed": False,
                                    "started_at": time.time(), "steps": [],
                                    "final": ""})

            def _run_switch():
                try:
                    def on_note(step):
                        with _boot_lock:
                            _boot_state["steps"].append(
                                {"ts": time.time(), **{k: step.get(k) for k in
                                 ("component", "ok", "message", "progress")}})
                    on_note({"component": "switch", "ok": None,
                             "message": "已保存新机器人 QQ %s，正在停止旧账号 %s…"
                                        % (new_qq, old_qq or "?")})
                    for note in S.power_off(cfg, include_napcat=True):
                        on_note({"component": "napcat", "ok": None,
                                 "message": "停止：%s" % note.get("message", "")})
                    time.sleep(2)
                    on_note({"component": "switch", "ok": None,
                             "message": "正在用新账号 %s 启动（本机登录过则快速登录，否则弹二维码扫码）…" % new_qq})
                    S.power_on(C.load_app_config(), on_note=on_note)
                    with _boot_lock:
                        _boot_state["done"] = True
                        hard_fail = [s for s in _boot_state["steps"]
                                     if s.get("ok") is False and not s.get("progress")]
                        _boot_state["failed"] = bool(hard_fail)
                        _boot_state["final"] = ("账号切换完成（存在失败项，看下方日志）"
                                                if hard_fail else
                                                "账号切换完成：现在登录的是 %s" % new_qq)
                    on_note({"component": "switch", "ok": True,
                             "message": "新账号登录后 NapCat 会更换登录密钥——"
                                        "本页「NapCat 登录密钥」卡片自动读取实时值，"
                                        "无需手动处理"})
                except Exception as e:
                    with _boot_lock:
                        _boot_state["done"] = True
                        _boot_state["failed"] = True
                        _boot_state["final"] = "切换异常：%r" % e
                finally:
                    with _boot_lock:
                        _boot_state["running"] = False

            threading.Thread(target=_run_switch, daemon=True).start()
            return self._reply(200, {"ok": True, "started": True, "qq": new_qq})
        if u.path == "/api/uninstall":
            mode = str(body.get("mode") or "")
            if mode not in ("keep-data", "wipe"):
                return self._reply(400, {"ok": False, "error": "mode 非法"})
            if not getattr(sys, "frozen", False):
                return self._reply(200, {"ok": False, "error":
                    "源码模式没有可卸载的安装目录：删除仓库目录与 ~/.zcode-qq-bot 即可"})
            # 先写卸载 bat（chcp 65001 + utf-8 无 BOM，写法参照 qq_update.write_installer）：
            # 旧实现用 ascii 编码，路径含中文直接抛异常，而自启已经先被摘掉——
            # 现在写成功才动自启；写失败不动自启，返回 500 和原因
            import tempfile
            app_dir = os.path.dirname(os.path.abspath(sys.executable))
            bat = pathlib.Path(tempfile.gettempdir()) / "uninstall-qqbot.bat"
            lines = [
                "@echo off",
                "chcp 65001 >nul",
                "ping -n 4 127.0.0.1 >nul",
                "taskkill /IM ZCodeQQBot.exe /F >nul 2>&1",
                "ping -n 3 127.0.0.1 >nul",
                'rmdir /s /q "%s" >nul 2>&1' % app_dir,
            ]
            if mode == "wipe":
                lines.append('rmdir /s /q "%s" >nul 2>&1' % C.DATA_DIR)
            lines.append('del /q "%~f0"')
            try:
                bat.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
            except OSError as e:
                return self._reply(500, {"ok": False, "error": "卸载脚本写失败: %s" % e})
            # bat 落地成功再摘开机自启（注册表操作在服务端做，比 bat 里删更稳）
            try:
                S.set_autostart(False)
            except Exception:
                pass
            _appcfg_probe_reset()   # 自启已摘，探测缓存立刻失效
            subprocess.Popen(["cmd", "/c", str(bat)], cwd=str(bat.parent),
                             creationflags=0x00000008 | 0x00000200,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL)
            return self._reply(200, {"ok": True, "mode": mode,
                                     "app_dir": app_dir,
                                     "data_dir": C.DATA_DIR if mode == "wipe" else ""})
        if u.path == "/api/napcat-runtime/install":
            import qq_napcat_runtime as _RT
            return self._reply(200, _RT.install())
        if u.path == "/api/napcat-runtime/delete":
            # 危险确认在浏览器端完成（与其他 danger 操作一致）
            import qq_napcat_runtime as _RT
            r = _RT.delete()
            if r.get("ok"):
                data = load_json_const(C.APP_CONFIG_PATH, {})
                data["napcat_mode"] = "qqnt"
                write_const(C.APP_CONFIG_PATH, json.dumps(
                    data, ensure_ascii=False, indent=2))
                _appcfg_probe_reset()   # 运行时目录与 napcat_mode 都变了，立刻重探
            return self._reply(200 if r.get("ok") else 400, r)
        if u.path == "/api/napcat-mode":
            mode = str(body.get("mode") or "").strip()
            if mode not in ("qqnt", "runtime"):
                return self._reply(400, {"ok": False, "error": "mode 非法"})
            if mode == "runtime":
                import qq_napcat_runtime as _RT
                if not _RT.is_installed():
                    return self._reply(200, {"ok": False, "need_install": True})
            data = load_json_const(C.APP_CONFIG_PATH, {})
            data["napcat_mode"] = mode
            write_const(C.APP_CONFIG_PATH, json.dumps(
                data, ensure_ascii=False, indent=2))
            _appcfg_probe_reset()   # napcat_mode 直写绕过 save_app_config，也要立刻重探
            return self._reply(200, {"ok": True, "mode": mode})
        if u.path == "/api/elevate-qq-lock":
            # 提权代理：写临时执行器 → Start-Process -Verb RunAs（用户 UAC 确认）
            # → 以管理员重跑本端点完成 hosts 修改
            enable = bool(body.get("enable"))
            import tempfile as _tf
            sf = pathlib.Path(_tf.gettempdir()) / "zcode_qqlock_elev.py"
            sf.write_text(
                "# -*- coding: utf-8 -*-\n"
                "import http.client, json, pathlib\n"
                "uit = pathlib.Path.home().joinpath('.zcode-qq-bot', 'ui_token')"
                ".read_text(encoding='utf-8').strip()\n"
                "port = %d\n"
                "c = http.client.HTTPConnection('127.0.0.1', port, timeout=15)\n"
                "c.request('POST', '/api/qq-version-lock', json.dumps("
                "{'enable': %s}).encode(), {'Content-Type': 'application/json',"
                " 'X-UI-Token': uit})\n"
                "c.getresponse().read(); c.close()\n"
                % (int(C.load_app_config().get("ui_port", DEFAULT_UI_PORT)),
                   "true" if enable else "false"),
                encoding="utf-8")
            try:
                import subprocess as _sp
                _sp.run(["powershell", "-NoProfile", "-Command",
                         # 必须把刚写好的脚本路径作为参数带上——此前只启动了
                         # python.exe 本体，提权后什么也没执行却返回成功
                         "Start-Process -FilePath '%s' -ArgumentList '%s' "
                         "-Verb RunAs -WindowStyle Hidden"
                         % (str(sys.executable).replace("'", "''"),
                            str(sf).replace("'", "''"))],
                        capture_output=True, timeout=10)
                return self._reply(200, {"ok": True})
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)[:120]})
        if u.path == "/api/qq-version-lock":
            enable = bool(body.get("enable"))
            # 同步意图到配置（预检 warn 判定读它）
            data = load_json_const(C.APP_CONFIG_PATH, {})
            data["qq_version_lock"] = enable
            write_const(C.APP_CONFIG_PATH, json.dumps(
                data, ensure_ascii=False, indent=2))
            ok, msg = S.set_qq_update_block(enable)
            if msg == "NEED_ADMIN":
                # 未提权：弹确认后由用户点 UAC，脚本自身以管理员重跑本端点
                return self._reply(200, {"ok": False, "need_admin": True,
                                         "target_state": enable})
            return self._reply(200, {"ok": ok, "message": msg,
                                     "lock_active": S.qq_update_block_active()})
        if u.path == "/api/power/on":
            with _boot_lock:
                if _boot_state["running"]:
                    return self._reply(200, {"ok": True, "started": False,
                                             "note": "启动任务已在进行中，见状态页启动日志"})
            # 防重复启动：NapCat/daemon/agent 全部在线时不再执行任何启动动作。
            # daemon / agent 用组件身份证明（WP-25）判「是本实例的组件」，不再把
            # 「端口能连」当成「已在运行」；协议端是 NapCat/LLOneBot 的 WS 服务，
            # 仍按端口通不通判。
            cfg = C.load_app_config()
            if (S.port_open(S.protocol_ws_port(cfg))
                    and S.identify_component("daemon",
                                             cfg["daemon_port"])[0] == "ours"
                    and S.identify_component(
                        "agent", cfg["agent_admin_port"])[0] == "ours"):
                return self._reply(200, {"ok": True, "started": False,
                                         "note": "机器人已在运行，无需重复启动"})
            with _boot_lock:
                _boot_state.update({"running": True, "done": False, "failed": False,
                                    "started_at": time.time(), "steps": [],
                                    "final": ""})
                state = dict(_boot_state)

            def _run():
                try:
                    def on_note(step):
                        with _boot_lock:
                            _boot_state["steps"].append(
                                {"ts": time.time(), **{k: step.get(k) for k in
                                 ("component", "ok", "message", "progress")}})
                    S.power_on(C.load_app_config(), on_note=on_note)
                    with _boot_lock:
                        _boot_state["done"] = True
                        hard_fail = [s for s in _boot_state["steps"]
                                     if s.get("ok") is False and not s.get("progress")]
                        _boot_state["failed"] = bool(hard_fail)
                        if hard_fail:
                            # 结论直接携带失败原因（取前两条，去重），不再只说「存在失败项」
                            seen, msgs = set(), []
                            for s in hard_fail:
                                m = str(s.get("message") or "").strip()
                                if m and m not in seen:
                                    seen.add(m)
                                    msgs.append(m)
                            summary = "；".join(m[:90] for m in msgs[:2])
                            if len(msgs) > 2:
                                summary += "（共 %d 项，详见下方日志）" % len(msgs)
                            _boot_state["final"] = "启动失败：" + summary
                        else:
                            _boot_state["final"] = "启动完成"
                        _boot_state_persist()
                except Exception as e:
                    with _boot_lock:
                        _boot_state["done"] = True
                        _boot_state["failed"] = True
                        _boot_state["final"] = "启动异常：%r" % e
                        _boot_state_persist()
                finally:
                    with _boot_lock:
                        _boot_state["running"] = False

            threading.Thread(target=_run, daemon=True).start()
            return self._reply(200, {"ok": True, "started": True})
        if u.path == "/api/power/off":
            cfg = C.load_app_config()
            notes = S.power_off(cfg, include_napcat=bool(body.get("include_napcat")))
            with _boot_lock:
                _boot_state["steps"].append({
                    "ts": time.time(), "component": "power", "ok": True,
                    "message": "手动停止：" + "；".join(
                        "%s %s" % (n.get("component", "?"), n.get("message", ""))
                        for n in notes)[:160]})
                _boot_state.update({"running": False, "done": True, "failed": False,
                                    "final": "已手动停止"})
            return self._reply(200, {"ok": True, "notes": notes})
        if u.path == "/api/stickers/upload":
            import base64
            import uuid as _uuid
            pool = str(body.get("pool", "_global")).strip()
            if pool != "_global" and not _sticker_pool_ok(pool):
                return self._reply(400, {"ok": False,
                                         "error": "库名非法：不能用 / \\ : * ? \" < > | 和 .."})
            filename = str(body.get("filename", "img.jpg"))
            ext = os.path.splitext(filename)[1].lower()
            if ext not in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"):
                return self._reply(400, {"ok": False, "error": "仅支持图片格式"})
            try:
                raw = base64.b64decode(str(body.get("data_b64", "")), validate=False)
            except (ValueError, TypeError):
                return self._reply(400, {"ok": False, "error": "数据解码失败"})
            if not raw or len(raw) > _STICKER_UPLOAD_MAX_BYTES:
                return self._reply(400, {"ok": False, "error": "图片为空或超过 8MB"})
            subdir = pathlib.Path(STICKERS_ROOT) if pool == "_global" \
                else pathlib.Path(STICKERS_ROOT) / pool
            subdir.mkdir(parents=True, exist_ok=True)
            name = "st_%s%s" % (_uuid.uuid4().hex[:12], ext)
            (subdir / name).write_bytes(raw)
            data = load_json_const(STICKERS_PATH, {})
            if not isinstance(data, dict):
                data = {}
            entry = data.get(pool)
            if not isinstance(entry, dict):
                entry = {"next_id": 1, "items": []}
                data[pool] = entry
            sid = int(entry.get("next_id", 1))
            entry["next_id"] = sid + 1
            entry["items"].append({
                "id": sid,
                "file": (name if pool == "_global" else pool + "/" + name),
                "pool": "" if pool == "_global" else pool,
                "tags": [t.strip() for t in str(body.get("tags", "")).split(",") if t.strip()][:10],
                "desc": str(body.get("desc", ""))[:100], "uses": 0,
                "added": int(time.time())})
            write_const(STICKERS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True, "id": sid})
        if u.path == "/api/stickers/fav-toggle":
            data = load_json_const(STICKERS_PATH, {})
            if not isinstance(data, dict):
                data = {}
            settings = data.get("_settings")
            if not isinstance(settings, dict):
                settings = {}
                data["_settings"] = settings
            settings["fav_enabled"] = bool(body.get("enabled", True))
            write_const(STICKERS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True,
                                     "fav_enabled": settings["fav_enabled"]})
        if u.path == "/api/stickers/sync-qq":
            # 池名来自请求体（远端只回图片 URL，文件名自生成），与 upload 同一把尺
            pool = str(body.get("pool", "_global")).strip() or "_global"
            if pool != "_global" and not _sticker_pool_ok(pool):
                return self._reply(400, {"ok": False,
                                         "error": "库名非法：不能用 / \\ : * ? \" < > | 和 .."})
            try:
                count = max(1, min(int(body.get("count", 100)), 300))
            except (TypeError, ValueError):
                count = 100
            try:
                added, failed, total = sync_qq_favorite_stickers(pool, count)
                return self._reply(200, {"ok": True, "added": added,
                                         "failed": failed, "fetched": total})
            except Exception as e:
                return self._reply(400, {"ok": False, "error": repr(e)})
        if u.path == "/api/stickers-sync":
            # 同步当前表情库到指定表情库（合并：已有的跳过，不删不覆盖）。
            # job 化（照 QQ/微信导出）：POST 立即回 {task: id}，进度卡轮询；
            # 参数不合法、源/目标库不存在等失败在任务卡上如实显示（不 400）
            src = body.get("from")
            dst = body.get("to")

            def _job(tid):
                def _prog(done, total):
                    task_update(tid, phase="sync",
                                pct=int(done * 100 / total) if total else None,
                                msg="已处理 %d/%d 张" % (done, total))
                copied, skipped, missing = stickers_sync_pools(
                    src, dst, on_progress=_prog)
                return {"ok": True, "copied": copied, "skipped": skipped,
                        "missing": missing}
            return self._reply(200, {"ok": True,
                                     "task": task_start("同步表情库", _job)})
        if u.path == "/api/stickers/update":
            pool = str(body.get("pool", "_global")).strip() or "_global"
            sid = body.get("id")
            data = load_json_const(STICKERS_PATH, {})
            entry = data.get(pool) if isinstance(data, dict) else None
            if not isinstance(entry, dict):
                return self._reply(400, {"ok": False, "error": "库不存在"})
            for it in entry.get("items", []):
                if it.get("id") == sid:
                    if "desc" in body:
                        it["desc"] = str(body.get("desc", ""))[:200]
                    if "tags" in body:
                        tg = body.get("tags")
                        if isinstance(tg, list):
                            it["tags"] = [str(t).strip() for t in tg if str(t).strip()][:15]
                    write_const(STICKERS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
                    return self._reply(200, {"ok": True})
            return self._reply(400, {"ok": False, "error": "条目不存在"})
        if u.path == "/api/stickers/delete":
            pool = str(body.get("pool", "_global")).strip() or "_global"
            sid = body.get("id")
            data = load_json_const(STICKERS_PATH, {})
            entry = data.get(pool) if isinstance(data, dict) else None
            if not isinstance(entry, dict):
                return self._reply(400, {"ok": False, "error": "库不存在"})
            for i, it in enumerate(entry.get("items", [])):
                if it.get("id") == sid:
                    entry["items"].pop(i)
                    try:
                        (pathlib.Path(STICKERS_ROOT) / str(it.get("file", "x"))).unlink()
                    except OSError:
                        pass
                    write_const(STICKERS_PATH, json.dumps(data, ensure_ascii=False, indent=2))
                    return self._reply(200, {"ok": True})
            return self._reply(400, {"ok": False, "error": "条目不存在"})
        if u.path == "/api/personas/global":
            data = load_json_const(PERSONA_COLLECTION_PATH, {})
            data["_global"] = str(body.get("text", ""))[:20000]
            write_const(PERSONA_COLLECTION_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/cache/clean":
            # 缓存清理（回收站）；keys 由 UI 二次确认后传入
            keys = body.get("keys") or []
            if not isinstance(keys, list) or len(keys) > 10:
                return self._reply(400, {"ok": False, "error": "参数非法"})
            return self._reply(200, S.cache_clean(keys))
        if u.path == "/api/voice/config":
            # 保存语音回复配置（reply_config.voice）
            import qq_tts as _T
            v = body.get("voice")
            if not isinstance(v, dict):
                return self._reply(400, {"ok": False, "error": "参数非法"})
            _cur = _T.voice_cfg()
            # 密钥不回传页面后，表单拿不到原值：空串 / 占位符 "***" / 没带键
            # 都表示保持原值（不覆盖）；只有显式填了新值才写。
            # 显式清除走 <键名>_clear=1（如 zhipu_key_clear）：写成空串退回
            # 「复用主 Key」；清除标志只作用于本次保存，不落盘
            _keys_in = {}
            for _k in ("zhipu_key", "sf_key", "custom_key"):
                if v.get(_k + "_clear"):
                    _keys_in[_k] = ""
                    continue
                _sv = str(v.get(_k) or "")
                _keys_in[_k] = _sv[:128] if (_sv.strip() and _sv.strip() != "***") \
                    else str(_cur.get(_k) or "")[:128]
            _cb_cur = str(_cur.get("custom_base") or "")
            _cb_in = str(v.get("custom_base") or "")[:200]
            if _cb_in == _mask_url_cred(_cb_cur):
                _cb_in = _cb_cur[:200]  # 提交打码串 = 用户没改，保持原值（空串=清空，语义不变）
            clean = {
                "enabled": bool(v.get("enabled")),
                "provider": str(v.get("provider") or "edge")[:16],
                "mode": str(v.get("mode") or "keyword")[:12],
                "group_enabled": bool(v.get("group_enabled")),
                "private_enabled": bool(v.get("private_enabled", True)),
                "with_text": bool(v.get("with_text")),
                "keywords": [str(x).strip()[:20] for x in (v.get("keywords") or [])
                             if str(x).strip()][:8],
                "prob": min(1.0, max(0.0, float(v.get("prob") or 0))),
                "edge_voice": str(v.get("edge_voice") or "zh-CN-XiaoxiaoNeural")[:48],
                "zhipu_voice": str(v.get("zhipu_voice") or "")[:48],
                "zhipu_speaker_id": str(v.get("zhipu_speaker_id") or "")[:64],
                "zhipu_key": _keys_in["zhipu_key"],
                "sf_key": _keys_in["sf_key"],
                "sf_model": str(v.get("sf_model") or "FunAudioLLM/cosyvoice2-0.5B")[:64],
                "sf_voice": str(v.get("sf_voice") or "anna")[:64],
                "custom_base": _cb_in,
                "custom_key": _keys_in["custom_key"],
                "custom_model": str(v.get("custom_model") or "tts-1")[:64],
                "custom_voice": str(v.get("custom_voice") or "alloy")[:64],
                # GPT-SoVITS 本地引擎
                "gsv_dir": str(v.get("gsv_dir") or "")[:200],
                "gsv_port": str(v.get("gsv_port") or "")[:8],
                "gsv_voice_id": str(v.get("gsv_voice_id") or "")[:24],
                "gsv_ref_wav": str(v.get("gsv_ref_wav") or "")[:300],
                "gsv_prompt_text": str(v.get("gsv_prompt_text") or "")[:300],
                "gsv_prompt_lang": str(v.get("gsv_prompt_lang") or "zh")[:8],
                "gsv_autostart": bool(v.get("gsv_autostart")),
                "gsv_ft_model": str(v.get("gsv_ft_model") or "")[:16],
                # 合成优化（引擎参数；均 clamp 到安全范围）
                "gsv_batch_size": max(1, min(16, (lambda x: int(x) if str(x or "").strip().isdigit() else 1)(v.get("gsv_batch_size")))),
                "gsv_split": (str(v.get("gsv_split") or "cut0") if str(v.get("gsv_split") or "") in ("cut0", "cut4", "cut5") else "cut0"),
                "gsv_keepalive": bool(v.get("gsv_keepalive", True)),
                "gsv_speed": 1.0,  # 下方统一 clamp（float 解析放 dict 外更清晰）
                # 智谱克隆音色列表（name + speaker_id）
                "zhipu_saved_voices": [
                    {"name": str(x.get("name") or "")[:40],
                     "speaker_id": str(x.get("speaker_id") or "")[:64]}
                    for x in (v.get("zhipu_saved_voices") or [])[:12]
                    if isinstance(x, dict) and str(x.get("speaker_id") or "").strip()][:12],
            }
            # 表单只采自己页面的字段：POST 未携带的既有键原样保留
            # （gsv_autostart / zhipu_saved_voices 由专用端点维护——曾因整体
            # 替换被「保存设置」抹回 False/空，自启动失效、克隆音色列表清空）
            try:
                clean["gsv_speed"] = min(2.5, max(0.5, float(clean.get("gsv_speed") or _cur.get("gsv_speed") or 1.0)))
            except (TypeError, ValueError):
                clean["gsv_speed"] = 1.0
            for _k, _val in _cur.items():
                if _k not in clean:
                    clean[_k] = _val
            if "gsv_autostart" not in v:
                clean["gsv_autostart"] = bool(_cur.get("gsv_autostart"))
            if "zhipu_saved_voices" not in v:
                clean["zhipu_saved_voices"] = _cur.get("zhipu_saved_voices") or []
            _T.save_voice_cfg(clean)
            return self._reply(200, {"ok": True,
                                     "config": _voice_cfg_public(_T.voice_cfg())})
        if u.path == "/api/voice/preview":
            # 试听：用当前表单配置合成一句，返回 data URI（<audio> 直接播）
            import base64
            import qq_tts as _T
            v = body.get("voice") or {}
            if not isinstance(v, dict):
                return self._reply(400, {"ok": False, "error": "参数非法"})
            text = str(body.get("text") or "你好呀，这是语音试听。")[:120]
            cfg = dict(_T.voice_cfg())
            cfg.update({k: v[k] for k in (
                "provider", "edge_voice", "zhipu_voice", "zhipu_speaker_id",
                "zhipu_key", "sf_key", "sf_model", "sf_voice",
                "custom_base", "custom_key", "custom_model", "custom_voice",
                "gsv_voice_id", "gsv_ref_wav", "gsv_prompt_text",
                "gsv_prompt_lang", "gsv_port", "gsv_dir") if k in v})
            # 试听显式指定了克隆音色/手动 ref → 挂起微调模型优先级
            # （否则 gsv_tts 的 ft 优先会压过所点 ref，放出微调模型的声音——
            # 预览必须「点谁听谁」；不带音色键的试听保持真实生效配置）
            if "gsv_voice_id" in v or "gsv_ref_wav" in v:
                cfg["gsv_ft_model"] = ""
            # 微调模型试听：gsv_ft_ref = 模型 id → 用该模型自带 ref.wav 作参考
            ft_ref = str(v.get("gsv_ft_ref") or "").strip()
            if ft_ref:
                import qq_gsv_ft as _F
                idx = _F.load_index().get(ft_ref)
                if not idx:
                    return self._reply(200, {"ok": False, "error": "微调模型不存在"})
                if not str(_T.voice_cfg().get("gsv_ft_model") or "") == ft_ref:
                    return self._reply(200, {"ok": False,
                        "error": "该模型未启用（引擎加载的才能合成）——先点「启用」"})
                ref = str(idx.get("ref") or "")
                if not ref or not os.path.isfile(ref):
                    return self._reply(200, {"ok": False, "error": "该模型没有参考音频"})
                cfg["gsv_ref_wav"] = ref
                cfg["gsv_voice_id"] = ""
                cfg["gsv_prompt_text"] = str(idx.get("prompt_text") or "")
                cfg["gsv_prompt_lang"] = str(idx.get("prompt_lang") or "zh")
            try:
                p = _T.synthesize(text, cfg)
                import pathlib as _pl
                data = _pl.Path(p).read_bytes()
                try:
                    p.unlink()
                except OSError:
                    pass
                # 检测格式返回正确 MIME（WAV vs MP3）
                is_wav = data[:4] == b"RIFF"
                mime = "audio/wav" if is_wav else "audio/mpeg"
                return self._reply(200, {"ok": True, "size": len(data),
                    "audio": "data:%s;base64," % mime + base64.b64encode(data).decode()})
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:300]})
        if u.path == "/api/voice/gsv/env":
            import qq_tts as _T
            return self._reply(200, {"ok": True, **_T.gsv_env_check()})
        if u.path == "/api/voice/gsv/ft-list":
            import qq_gsv_ft as _F
            import qq_tts as _T
            return self._reply(200, {"ok": True,
                                     **_F.ft_model_list(_T.voice_cfg()),
                                     **_F.ft_health_check(_T.voice_cfg())})
        if u.path == "/api/voice/gsv/ft-import":
            # 导入微调模型（src_dir 由前端 /api/pick-dir 选出，模型复制进
            # 引擎 ft_models 受控子树；ref 可显式指定或自动挑 3-10s 一条）
            import qq_gsv_ft as _F
            import qq_tts as _T
            r = _F.ft_model_import(
                _T.voice_cfg(),
                str(body.get("name") or ""),
                str(body.get("src_dir") or ""),
                ref_wav=str(body.get("ref_wav") or "") or None,
                prompt_text=str(body.get("prompt_text") or ""),
                prompt_lang=str(body.get("prompt_lang") or "zh"))
            return self._reply(200, r)
        if u.path == "/api/voice/gsv/ft-use":
            import qq_gsv_ft as _F
            import qq_tts as _T
            r = _F.ft_model_use(_T.voice_cfg(), str(body.get("id") or ""))
            return self._reply(200, r)
        if u.path == "/api/voice/gsv/ft-del":
            import qq_gsv_ft as _F
            import qq_tts as _T
            r = _F.ft_model_del(_T.voice_cfg(), str(body.get("id") or ""))
            return self._reply(200, r)
        if u.path == "/api/voice/gsv/start":
            import qq_tts as _T
            return self._reply(200, _T.gsv_start(_T.voice_cfg()))
        if u.path == "/api/voice/gsv/stop":
            import qq_tts as _T
            return self._reply(200, _T.gsv_stop())
        if u.path == "/api/voice/gsv/voice-save":
            # 本地音色库：保存（页面已截好 16k WAV，base64 传来）
            import base64 as _b64
            import qq_tts as _T
            raw = str(body.get("audio") or "")
            if not raw or len(raw) > 20 * 1024 * 1024:
                return self._reply(200, {"ok": False, "error": "音频为空或过大"})
            try:
                wav = _b64.b64decode(raw.split(",", 1)[-1])
            except Exception:
                return self._reply(200, {"ok": False, "error": "音频解码失败"})
            try:
                vid = _T.gsv_voice_save(
                    str(body.get("name") or ""), wav,
                    str(body.get("prompt_text") or "")[:300],
                    str(body.get("prompt_lang") or "zh")[:8])
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:300]})
            return self._reply(200, {"ok": True, "voice_id": vid})
        if u.path == "/api/voice/gsv/voice-delete":
            import qq_tts as _T
            ok = _T.gsv_voice_delete(str(body.get("id") or ""))
            if ok:
                return self._reply(200, {"ok": True})
            return self._reply(200, {"ok": False, "error": "音色不存在"})
        if u.path == "/api/voice/gsv/voice-use":
            # 启用一个本地音色（写 voice cfg 的 gsv_voice_id）
            import qq_tts as _T
            vid = str(body.get("id") or "").strip()
            v = _T.gsv_voice_get(vid) if vid else None
            if not v:
                return self._reply(200, {"ok": False, "error": "音色不存在"})
            cfg = dict(_T.voice_cfg())
            cfg["gsv_voice_id"] = vid
            _T.save_voice_cfg(cfg)
            return self._reply(200, {"ok": True, "name": v.get("name")})
        if u.path == "/api/voice/gsv/autostart":
            import qq_tts as _T
            cfg = dict(_T.voice_cfg())
            cfg["gsv_autostart"] = bool(body.get("on"))
            _T.save_voice_cfg(cfg)
            return self._reply(200, {"ok": True, "gsv_autostart": bool(cfg["gsv_autostart"])})
        if u.path == "/api/voice/gsv/preview":
            # 克隆试听：用页面截好的临时参考音频合成（不进音色库，满意再保存）
            import base64 as _b64
            import qq_tts as _T
            raw = str(body.get("audio") or "")
            if not raw or len(raw) > 20 * 1024 * 1024:
                return self._reply(200, {"ok": False, "error": "音频为空或过大"})
            try:
                wav = _b64.b64decode(raw.split(",", 1)[-1])
            except Exception:
                return self._reply(200, {"ok": False, "error": "音频解码失败"})
            try:
                data = _T.gsv_preview_bytes(
                    str(body.get("text") or "你好呀，我是你的语音小助手，听听这个声音怎么样？"),
                    wav,
                    str(body.get("prompt_text") or "")[:300],
                    str(body.get("prompt_lang") or "zh")[:8],
                    _T.voice_cfg())
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:300]})
            return self._reply(200, {"ok": True, "size": len(data),
                "audio": "data:audio/wav;base64," + _b64.b64encode(data).decode()})
        if u.path == "/api/voice/clone":
            # 克隆：设置页在浏览器里截好 3-30 秒 WAV（base64）传上来，
            # 上传智谱 → /voice/clone → 返回 speaker_id。统一克隆流程
            # （上传→克隆→试听→命名保存）里名字留到「保存」步再起——
            # voice_name 缺省时平台会用默认名，本地列表不入列（等 zvoice-save）
            import base64 as _b64
            import qq_tts as _T
            v = body.get("voice") if isinstance(body.get("voice"), dict) else {}
            name = str(body.get("voice_name") or "").strip()[:40] or "我的克隆音色"
            raw = str(body.get("audio") or "")
            if not raw or len(raw) > 20 * 1024 * 1024:
                return self._reply(200, {"ok": False, "error": "音频为空或过大（上限约 15MB）"})
            try:
                wav = _b64.b64decode(raw.split(",", 1)[-1])
            except Exception:
                return self._reply(200, {"ok": False, "error": "音频数据解码失败"})
            cfg = dict(_T.voice_cfg())
            if v.get("zhipu_key"):
                cfg["zhipu_key"] = str(v["zhipu_key"])[:128]
            try:
                vid, ofid, used = _T.clone_zhipu_voice(
                    _T.zhipu_keys(cfg), wav, name,
                    str(body.get("sample_text") or "")[:300],
                    str(body.get("preview_text") or "")[:120])
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:300]})
            # 仅当调用方显式传了名字（旧流程兼容）才自动入列；新流程由
            # 「保存到音色列表」走 zvoice-save，列表条目用用户起的名字
            if str(body.get("voice_name") or "").strip():
                try:
                    cfg2 = dict(_T.voice_cfg())
                    lst = [x for x in (cfg2.get("zhipu_saved_voices") or [])
                           if str(x.get("speaker_id")) != vid]
                    lst.insert(0, {"name": used, "speaker_id": vid})
                    cfg2["zhipu_saved_voices"] = lst[:12]
                    _T.save_voice_cfg(cfg2)
                except Exception:
                    pass
            return self._reply(200, {"ok": True, "voice_id": vid,
                                     "voice_name_used": used,
                                     "output_file_id": ofid})
        if u.path == "/api/client-error":
            # 页面 JS 错误/闪屏卡住上报：只落服务日志（stdout→日志文件），
            # 让「卡加载/白屏」类问题有第一现场，不再靠猜
            print("[CLIENT_ERR] %s %s" % (str(body.get("kind") or "?")[:30],
                                          str(body.get("detail") or "")[:400]),
                  flush=True)
            return self._reply(200, {"ok": True})
        if u.path == "/api/voice/zvoice-save":
            # 保存克隆音色到列表（统一克隆流程第 ④ 步：试听满意后命名保存）
            import qq_tts as _T
            sid = str(body.get("speaker_id") or "").strip()[:64]
            name = str(body.get("name") or "").strip()[:40]
            if not sid:
                return self._reply(200, {"ok": False, "error": "缺少 speaker_id（先完成克隆）"})
            if not name:
                return self._reply(200, {"ok": False, "error": "先给这个音色起个名字"})
            cfg = dict(_T.voice_cfg())
            lst = [x for x in (cfg.get("zhipu_saved_voices") or [])
                   if str(x.get("speaker_id")) != sid]
            lst.insert(0, {"name": name, "speaker_id": sid})
            cfg["zhipu_saved_voices"] = lst[:12]
            _T.save_voice_cfg(cfg)
            return self._reply(200, {"ok": True, "name": name})
        if u.path == "/api/voice/zvoice-del":
            # 删除智谱克隆音色列表条目（仅本地记录，不动平台侧音色）
            import qq_tts as _T
            sid = str(body.get("speaker_id") or "").strip()
            cfg = dict(_T.voice_cfg())
            lst = [x for x in (cfg.get("zhipu_saved_voices") or [])
                   if str(x.get("speaker_id")) != sid]
            cfg["zhipu_saved_voices"] = lst
            _T.save_voice_cfg(cfg)
            return self._reply(200, {"ok": True})
        if u.path == "/api/voice/voices":
            # 复刻音色列表（管理/删除用）
            import qq_tts as _T
            cfg = dict(_T.voice_cfg())
            try:
                voices = _T.list_zhipu_voices(_T.zhipu_key(cfg))
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:300]})
            return self._reply(200, {"ok": True, "voices": voices,
                "current": str(_T.voice_cfg().get("zhipu_speaker_id") or "")})
        if u.path == "/api/voice/voice-delete":
            # 删除复刻音色（danger：前端已二次确认）；删的是当前使用的则顺手清空配置
            import qq_tts as _T
            vid = str(body.get("voice_id") or "").strip()
            if not vid:
                return self._reply(200, {"ok": False, "error": "缺少音色 ID"})
            cfg = dict(_T.voice_cfg())
            try:
                did, _ts = _T.delete_zhipu_voice(_T.zhipu_key(cfg), vid)
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:300]})
            if str(cfg.get("zhipu_speaker_id") or "").strip() == did:
                cfg["zhipu_speaker_id"] = ""
                _T.save_voice_cfg(cfg)
            return self._reply(200, {"ok": True, "voice": did,
                "cleared_current": True})
        if u.path == "/api/lark/config":
            # 保存飞书配置（app_secret 单独保存，不回显）
            import qq_lark as _L
            v = body.get("config")
            if not isinstance(v, dict):
                return self._reply(400, {"ok": False, "error": "参数非法"})
            old = _L.cfg()
            clean = {
                "enabled": bool(v.get("enabled")),
                "app_id": str(v.get("app_id") or "").strip()[:64],
                "bridges": [],
            }
            for b in (v.get("bridges") or [])[:10]:
                if not isinstance(b, dict):
                    continue
                qq_g = str(b.get("qq_group") or "").strip()[:24]
                lk = str(b.get("lark_chat_id") or "").strip()[:64]
                if qq_g and lk:
                    clean["bridges"].append({
                        "qq_group": qq_g, "lark_chat_id": lk,
                        "to_lark": bool(b.get("to_lark", True)),
                        "to_qq": bool(b.get("to_qq", False)),
                    })
            secret = str(v.get("app_secret") or "").strip()[:128]
            clean["app_secret"] = secret if secret else str(old.get("app_secret") or "")
            _L.save_cfg(clean)
            _L._TOKEN["value"] = ""
            return self._reply(200, {"ok": True})
        if u.path == "/api/lark/test":
            # 向指定飞书群发测试消息（验证配置）
            import qq_lark as _L
            try:
                _L.send_text(str(body.get("chat_id") or ""), "✅ ZCode QQ机器人·飞书互通测试成功")
                return self._reply(200, {"ok": True})
            except Exception as e:
                return self._reply(200, {"ok": False, "error": str(e)[:200]})
        if u.path == "/api/pause":
            paused = bool(body.get("paused"))
            # 来源由调用方自报（ui=状态页按钮 / remote=主人遥控指令）。暂停后机器人
            # 一言不发，查「谁暂停的」全靠这行日志；对端地址用来区分浏览器和 agent 内部调用
            _src = str(body.get("src") or "unknown")[:20]
            _peer = "%s:%s" % self.client_address[:2]
            _svc_out("UI_PAUSE paused=%s src=%s from=%s" % (paused, _src, _peer))
            cfg = load_json_const(MODEL_CHAIN_PATH, {})
            cfg["paused"] = paused
            write_const(MODEL_CHAIN_PATH, json.dumps(cfg, ensure_ascii=False, indent=2))
            try:
                conn = http.client.HTTPConnection("127.0.0.1", _agent_port(), timeout=5)
                payload = json.dumps({"paused": paused, "src": _src}).encode("utf-8")
                conn.request("POST", "/admin/pause", body=payload,
                             headers={"Content-Type": "application/json",
                                      "X-QQBot-Token": read_const(TOKEN_PATH)})
                conn.getresponse().read()
                conn.close()
            except OSError:
                pass
            return self._reply(200, {"ok": True, "paused": paused})
        if u.path == "/api/napcat-token-sync":
            # daemon WS 401 自愈：读 NapCat 当前 token，与 ws_token 不一致则采纳。
            # 外部协议端（external_ws）必须拦：ws_token 里是用户填的外部令牌，
            # 这条同步任何一次走到都会把它覆盖成 NapCat 配置里的值，daemon
            # 从此永远 401——401 自愈请求的是本接口，所以必须在这里拦。
            if S.protocol_backend(C.load_app_config()) == "external_ws":
                return self._reply(200, {"ok": False,
                                         "msg": "当前框架不需要同步令牌"})
            ok, msg = S.ensure_napcat_config(C.load_app_config())
            return self._reply(200, {"ok": bool(ok), "msg": msg})
        if u.path == "/api/pin-model":
            # 转发 agent /admin/pin-model（立即使用/取消锁定），原样回传其响应
            try:
                conn = http.client.HTTPConnection("127.0.0.1", _agent_port(), timeout=5)
                payload = json.dumps(body).encode("utf-8")
                conn.request("POST", "/admin/pin-model", body=payload,
                             headers={"Content-Type": "application/json",
                                      "X-QQBot-Token": read_const(TOKEN_PATH)})
                r = json.loads(conn.getresponse().read().decode("utf-8"))
                conn.close()
                return self._reply(200, r)
            except (OSError, ValueError) as e:
                return self._reply(200, {"ok": False,
                                         "error": "agent 不可达（未运行？）%r" % e})
        if u.path == "/api/evolved/toggle":
            name = str(body.get("name", "")).strip()
            data = load_json_const(EVOLVED_PATH, {})
            if not isinstance(data, dict):
                data = {}
            entry = data.get(name)
            if not isinstance(entry, dict):
                entry = {"enabled": True, "notes": []}
                data[name] = entry
            entry["enabled"] = bool(body.get("enabled", True))
            write_const(EVOLVED_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/evolved/clear":
            name = str(body.get("name", "")).strip()
            data = load_json_const(EVOLVED_PATH, {})
            if isinstance(data, dict) and isinstance(data.get(name), dict):
                data[name]["notes"] = []
                write_const(EVOLVED_PATH, json.dumps(data, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/file":
            kind = body.get("_kind") or urllib.parse.parse_qs(u.query).get("kind", [""])[0]
            text = str(body.get("text", ""))[:20000]
            if kind == "persona":
                # 单文件人设是早期遗留路径（原代码引用的 PERSONA_PATH 已不存在，
                # 运行到这里必然 NameError）。人设走人设集合接口保存
                return self._reply(400, {"ok": False,
                                         "error": "人设请在「人设与风格」页保存"})
            elif kind == "style":
                # 0.5.10：风格卡按人设存储（target=人设名或 _global_）
                import qq_style_store as _SS
                _SS.set_style(str(body.get("target") or "_global_"), text)
            else:
                return self._reply(400, {"ok": False, "error": "kind 必须是 persona|style"})
            return self._reply(200, {"ok": True})
        if u.path == "/api/style/targets":
            # 风格目标列表 + 各目标当前文本（风格卡页用）
            # has_own = 有风格内容（专属风格卡 **或** 自进化观察）——用户视角
            # 这页统称"风格"，有 30 条自进化却无 ✓ 会被理解为"没风格"
            import qq_style_store as _SS
            coll = _SS._load_coll()
            ev_data = load_json_const(EVOLVED_PATH, {})
            targets = []
            for t, label in _SS.style_targets(coll):
                if t == "_global_":
                    txt = _SS.global_style()
                    has_ev = any(
                        isinstance(v, dict) and v.get("notes")
                        for v in (ev_data.values() if isinstance(ev_data, dict) else []))
                    ev_n = sum(len(v.get("notes") or []) for v in
                               (ev_data.values() if isinstance(ev_data, dict) else [])
                               if isinstance(v, dict))
                else:
                    v = _SS.persona_style(t)
                    txt = v if v is not None else ""
                    entry = ev_data.get(t) if isinstance(ev_data, dict) else None
                    has_ev = bool(isinstance(entry, dict) and entry.get("notes"))
                    ev_n = len(entry.get("notes") or []) if isinstance(entry, dict) else 0
                targets.append({"id": t, "label": label,
                                "has_own": bool(str(txt or "").strip()) or has_ev,
                                "has_card": bool(str(txt or "").strip()),
                                "evolved": has_ev, "ev_count": ev_n})
            return self._reply(200, {"ok": True, "targets": targets,
                                     "active": str(coll.get("_active", "") or "")})
        if u.path == "/api/style/read":
            import qq_style_store as _SS
            t = str(body.get("target") or "_global_")
            if t == "_global_":
                txt = _SS.global_style()
            else:
                v = _SS.persona_style(t)
                txt = v if v is not None else ""
            return self._reply(200, {"ok": True, "text": str(txt or "")})
        if u.path == "/api/style/dup-old":
            # 把旧全局风格文件初始化到某目标（老用户首次分目标保存的引导）
            import qq_style_store as _SS
            t = str(body.get("target") or "").strip()
            if not t:
                return self._reply(400, {"ok": False, "error": "缺少 target"})
            _SS.duplicate_style(t)
            return self._reply(200, {"ok": True})
        if u.path == "/api/personas/dup":
            # 创建人设副本（含其 per-persona 风格）——污染可快速切回
            import qq_style_store as _SS
            ok2, err = _SS.duplicate_persona(str(body.get("name") or ""),
                                             str(body.get("new_name") or ""))
            if not ok2:
                return self._reply(400, {"ok": False, "error": err})
            return self._reply(200, {"ok": True})
        if u.path in ("/api/keys/add", "/api/keys/del", "/api/keys/rename",
                      "/api/keys/primary"):
            data = load_json_const(KEYS_PATH, {})
            keys = data.get("keys") if isinstance(data.get("keys"), list) else []
            primary = str(data.get("primary", "")).strip()
            if u.path == "/api/keys/add":
                key = str(body.get("key", "")).strip()
                label = str(body.get("label", "")).strip()[:20]
                provider = str(body.get("provider") or "zhipu").strip().lower()
                base_url = str(body.get("base_url") or "").strip()[:300]
                if provider not in ("zhipu", "deepseek", "kimi", "openai",
                                    "grok", "gemini", "opencode", "commandcode",
                                    "anthropic", "custom"):
                    return self._reply(400, {"ok": False, "error": "供应商非法"})
                if provider == "custom":
                    u2 = urllib.parse.urlsplit(base_url)
                    if u2.scheme not in ("http", "https") or not u2.hostname:
                        return self._reply(400, {"ok": False, "error": "自定义供应商需填 Base URL（http/https）"})
                    if not C.safe_api_host(u2.hostname):
                        return self._reply(400, {"ok": False, "error": "Base URL 主机被拒绝（禁止内网/环回地址）"})
                elif provider == "anthropic" and base_url:
                    # Anthropic（WP-27a）：接口地址选填（留空用官方地址）；
                    # 填了就按 custom 同一套校验（协议、主机名、地址闸）。
                    u2 = urllib.parse.urlsplit(base_url)
                    if u2.scheme not in ("http", "https") or not u2.hostname:
                        return self._reply(400, {"ok": False, "error": "接口地址非法（需 http/https）"})
                    if not C.safe_api_host(u2.hostname):
                        return self._reply(400, {"ok": False, "error": "接口地址主机被拒绝（禁止内网/环回地址）"})
                if len(key) < 20 or len(key) > 200 or any(c.isspace() for c in key):
                    return self._reply(400, {"ok": False, "error": "Key 格式非法（20-200字符，无空白）"})
                if len(keys) >= 10:
                    return self._reply(400, {"ok": False, "error": "Key 最多 10 个"})
                nid = "k%d" % (max([int(e["id"][1:]) for e in keys
                                    if isinstance(e, dict) and str(e.get("id", "")).startswith("k")
                                    and str(e["id"])[1:].isdigit()] or [0]) + 1)
                ent = {"id": nid, "label": label or ("Key " + nid[1:]), "key": key,
                       "provider": provider}
                if provider == "custom" or (provider == "anthropic" and base_url):
                    ent["base_url"] = base_url
                keys.append(ent)
                if not primary:
                    primary = nid  # 第一个 Key 自动成为主 Key
            elif u.path == "/api/keys/primary":
                kid = str(body.get("id", "")).strip()
                if not any(isinstance(e, dict) and e.get("id") == kid for e in keys):
                    return self._reply(400, {"ok": False, "error": "Key 不存在"})
                primary = kid
            else:
                kid = str(body.get("id", "")).strip()
                hit = [e for e in keys if isinstance(e, dict) and e.get("id") == kid]
                if not hit:
                    return self._reply(400, {"ok": False, "error": "Key 不存在"})
                if u.path == "/api/keys/del":
                    keys.remove(hit[0])
                    if primary == kid:
                        primary = keys[0]["id"] if keys and isinstance(keys[0], dict) else ""
                else:
                    nl = str(body.get("label", "")).strip()[:20]
                    if nl:
                        hit[0]["label"] = nl
                    if "provider" in body:
                        prov = str(body.get("provider") or "zhipu").strip().lower()
                        if prov not in ("zhipu", "deepseek", "kimi", "openai",
                                        "grok", "gemini", "opencode", "commandcode",
                                        "anthropic", "custom"):
                            return self._reply(400, {"ok": False, "error": "供应商非法"})
                        if prov == "custom":
                            b = str(body.get("base_url") or "").strip()[:300]
                            u3 = urllib.parse.urlsplit(b)
                            if u3.scheme not in ("http", "https") or not u3.hostname \
                                    or not C.safe_api_host(u3.hostname):
                                return self._reply(400, {"ok": False, "error": "自定义供应商 Base URL 非法（需 http/https 公网主机）"})
                            hit[0]["base_url"] = b
                        elif prov == "anthropic":
                            # Anthropic（WP-27a）：接口地址选填——填了按 custom
                            # 同一套校验并保存；没填回落官方地址（清掉旧的）。
                            b = str(body.get("base_url") or "").strip()[:300]
                            if b:
                                u3 = urllib.parse.urlsplit(b)
                                if u3.scheme not in ("http", "https") or not u3.hostname \
                                        or not C.safe_api_host(u3.hostname):
                                    return self._reply(400, {"ok": False, "error": "接口地址非法（需 http/https 公网主机）"})
                                hit[0]["base_url"] = b
                            else:
                                hit[0].pop("base_url", None)
                        else:
                            hit[0].pop("base_url", None)
                        hit[0]["provider"] = prov
            write_const(KEYS_PATH, json.dumps(
                {"keys": keys, "primary": primary}, ensure_ascii=False, indent=2))
            return self._reply(200, {"ok": True})
        if u.path == "/api/plugins/call":
            # 插件自定义端点统一入口：转发到 agent 进程里插件注册的
            # api.route() 处理器——第三方插件的能力闭环（UI 纯代理）
            name = str(body.get("name") or "").strip()
            method = str(body.get("method") or "").strip()
            if not name or not method:
                return self._reply(400, {"ok": False, "error": "缺少 name/method"})
            args = body.get("args") if isinstance(body.get("args"), dict) else {}
            res = proxy_post("127.0.0.1", _agent_port(), "/admin/plugin-call",
                             {"name": name, "method": method, "args": args},
                             token=read_const(TOKEN_PATH), timeout=60)
            return self._reply(200, res)
        if u.path == "/api/devctrl-flow":
            import qq_bot_agent as _A
            patch = {}
            if body.get("reset"):
                patch = dict(_A._DEFAULT_FLOW)
            else:
                if "trigger_mode" in body:
                    if body["trigger_mode"] not in ("auto", "keyword"):
                        return self._reply(400, {"ok": False, "error": "trigger_mode 非法"})
                    patch["trigger_mode"] = body["trigger_mode"]
                if "use_custom_text" in body:
                    patch["use_custom_text"] = bool(body["use_custom_text"])
                if "keywords" in body:
                    kw = body["keywords"]
                    if isinstance(kw, str):
                        kw = [x.strip() for x in kw.replace("，", ",").split(",") if x.strip()]
                    if not isinstance(kw, list) or len(kw) > 20:
                        return self._reply(400, {"ok": False, "error": "关键词列表非法"})
                    patch["keywords"] = [str(x).strip()[:20] for x in kw if str(x).strip()]
                for f in ("ask_text", "ok_text", "fail_text", "expired_text", "done_text"):
                    if f in body:
                        v = str(body[f])
                        if len(v) > 1000:
                            return self._reply(400, {"ok": False, "error": "%s 过长（<=1000字）" % f})
                        patch[f] = v
                if "auth_window_sec" in body:
                    try:
                        patch["auth_window_sec"] = max(60, min(86400, int(body["auth_window_sec"])))
                    except (TypeError, ValueError):
                        return self._reply(400, {"ok": False, "error": "授权窗口应为 1-1440 分钟（60-86400 秒）"})
            saved = _A.save_devctrl_flow(patch)
            return self._reply(200, {"ok": True, "flow": saved})
        if u.path == "/api/memory/clear":
            # 清空也走 qq_memory（WP-11）：与 agent 写入同一把模块锁 + 原子重写
            qq_memory.rewrite(MEMORY_STREAM_PATH, [])
            return self._reply(200, {"ok": True})
        if u.path == "/api/plugins/preview":
            # 两步制第一步（PP-1）：下载市场包到 plugins_incoming（不安装），
            # 只解包读清单——返回名称/版本/权限声明/与已装版本相比新增的权限。
            # 下载同步进行（UI 是多线程服务，只占这一个请求线程）
            name = str(body.get("name", "")).strip()
            if not name:
                return self._reply(200, {"ok": False, "error": "缺少插件名"})
            try:
                import qq_plugins as _qp
                return self._reply(200, _qp.market_preview(name))
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/plugins/preview-zip":
            # 本地 zip 预览（PP-1）：tkinter 选文件（或请求体直接带 zip 路径）
            # → 只解包读清单不安装；返回预览 + 所选路径，确认后安装走
            # /api/plugins/install（安装时权限校验会原样再来一遍）
            zipf = body.get("zip") if isinstance(body, dict) else None
            if not zipf:
                zipf = _pick_zip_file()
                if not zipf:
                    return self._reply(200, {"ok": False, "error": "未选择文件"})
            try:
                import qq_plugins as _qp
                res = _qp.preview_from_zip(zipf)
                if res.get("ok"):
                    res["zip"] = str(zipf)
                return self._reply(200, res)
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/plugins/market-install":
            # 两步制第二步（PP-1）：只装「预览确认过的那份包」——preview_file
            # 指向预览端点落盘的 zip（附 sha256 边车，安装前复核字节一致）。
            # 缺预览直接拒：预览的包和装进去的包必须是同一份
            name = str(body.get("name", "")).strip()
            preview_file = str(body.get("preview_file") or "").strip()
            if not name or not preview_file:
                return self._reply(200, {"ok": False,
                                         "error": "缺少预览包（请先预览确认再安装）"})

            def _job(tid):
                import qq_plugins as _qp

                def _prog(phase, pct, msg):
                    task_update(tid, phase=phase, pct=pct, msg=msg)
                return _qp.install_previewed(preview_file)
            return self._reply(200, {"ok": True,
                                     "task": task_start("安装插件", _job)})
        if u.path == "/api/plugins/install":
            # 文件对话框选 zip → 安全解压校验 → 装到用户插件目录（同名=更新覆盖；
            # 未知权限/类型不对在这里仍会再拒一次，与预览同一套规则）
            zipf = body.get("zip") if isinstance(body, dict) else None
            if not zipf:
                zipf = _pick_zip_file()
                if not zipf:
                    return self._reply(200, {"ok": False, "error": "未选择文件"})
            try:
                import qq_plugins as _qp
                res = _qp.install_from_zip(zipf)
                if res.get("ok"):
                    return self._reply(200, res)
                return self._reply(400, res)
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/plugins/uninstall":
            name = str(body.get("name", "")).strip()
            try:
                import qq_plugins as _qp
                res = _qp.uninstall(name)
                return self._reply(200 if res.get("ok") else 400, res)
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/chatimport/qqcli-export":
            # 用本机 qq-cli 技能导出指定会话并入库（job 化，前端轮询进度）
            import qq_chatimport as _CI
            chat = str(body.get("chat") or "")

            def _job(tid):
                def _prog(phase, pct, msg):
                    task_update(tid, phase=phase, pct=pct, msg=msg)
                return _CI.qq_cli_export(chat, on_progress=_prog)
            return self._reply(200, {"ok": True,
                                     "task": task_start("QQ 导出「%s」" % chat[:16], _job)})
        if u.path == "/api/chatimport/wxcli-export":
            # 用本机 wechat-cli 技能导出指定会话并入库（job 化）
            import qq_chatimport as _CI
            chat = str(body.get("chat") or "")

            def _job(tid):
                def _prog(phase, pct, msg):
                    task_update(tid, phase=phase, pct=pct, msg=msg)
                return _CI.wx_cli_export(chat, on_progress=_prog)
            return self._reply(200, {"ok": True,
                                     "task": task_start("微信导出「%s」" % chat[:16], _job)})
        if u.path == "/api/chatimport/pick":
            # 文件对话框选导出文件 → 只解析预览（不落盘）
            import threading as _th
            import qq_chatimport as _CI
            boxf = {}
            def _pickf():
                try:
                    import tkinter as tk
                    from tkinter import filedialog
                    root = tk.Tk()
                    root.withdraw()
                    root.attributes("-topmost", True)
                    f = filedialog.askopenfilename(
                        title="选择聊天记录导出文件",
                        filetypes=[("聊天记录", "*.md *.txt *.json"),
                                   ("所有文件", "*.*")])
                    root.destroy()
                    boxf["f"] = f or ""
                except Exception:
                    boxf["f"] = ""
            _t0 = _th.Thread(target=_pickf, daemon=True)
            _t0.start()
            _t0.join(timeout=180)
            fpath = str(boxf.get("f") or "")
            if not fpath:
                return self._reply(200, {"ok": False, "error": "未选择文件"})
            r = _CI.parse_file(fpath)
            r["path"] = fpath
            r["preview"] = [("%s %s: %s" % (time.strftime(
                "%m-%d %H:%M", time.localtime(m.get("ts") or 0)) if m.get("ts") else "?",
                m.get("sender", "?"), str(m.get("text", ""))[:60]))
                for m in (r.get("messages") or [])[:5]]
            r.pop("messages", None)
            return self._reply(200, r)
        if u.path == "/api/chatimport/store":
            # 解析并落隔离库（DATA_DIR/chat_import/<source>/<会话>/）
            import qq_chatimport as _CI
            src = str(body.get("source") or "qq")
            session = str(body.get("session") or "").strip()
            fpath = str(body.get("path") or "")
            if not session:
                session = pathlib.Path(fpath).stem if fpath else ""
            if not session:
                return self._reply(400, {"ok": False, "error": "缺少会话名"})
            try:
                r = _CI.store(src, session, fpath)
            except ValueError as e:
                # store() 对非法来源 / 越出数据目录的落盘路径抛 ValueError，
                # 不接住就是 500（2026-11-25 补）
                return self._reply(400, {"ok": False, "error": str(e)[:200]})
            if r.get("ok"):
                r["sessions"] = _CI.sessions(src)
            return self._reply(200 if r.get("ok") else 400, r)
        if u.path == "/api/chatimport/delete":
            import qq_chatimport as _CI
            r = _CI.delete(str(body.get("source") or "qq"),
                           str(body.get("session") or ""))
            if r.get("ok"):
                r["sessions"] = _CI.sessions(str(body.get("source") or "qq"))
            return self._reply(200 if r.get("ok") else 400, r)
        if u.path == "/api/chatimport/learn":
            # 代理 agent 学习（LLM 消化隔离库采样 → 人设草稿）
            try:
                conn = http.client.HTTPConnection(
                    "127.0.0.1", _agent_port(), timeout=180)
                conn.request("POST", "/admin/chatimport-learn",
                             json.dumps({"source": str(body.get("source") or "qq"),
                                         "session": str(body.get("session") or ""),
                                         "who": str(body.get("who") or "")}).encode("utf-8"),
                             {"Content-Type": "application/json",
                              "X-QQBot-Token": read_const(TOKEN_PATH)})
                raw = conn.getresponse().read().decode("utf-8", "replace")
                conn.close()
                return self._reply(200, json.loads(raw))
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/bili/login-start":
            try:
                import qq_bilibili as _qb
                return self._reply(200, _qb.login_start())
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/bili/login-poll":
            try:
                import qq_bilibili as _qb
                return self._reply(200, _qb.login_poll(str(body.get("key", ""))))
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/bili/logout":
            try:
                p = pathlib.Path(os.path.join(C.DATA_DIR, "bilibili_cookies.json"))
                if p.exists():
                    p.unlink()
                return self._reply(200, {"ok": True})
            except OSError as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/bili/run":
            try:
                conn = http.client.HTTPConnection("127.0.0.1", _agent_port(), timeout=8)
                conn.request("POST", "/admin/bili-run", body=b"{}",
                             headers={"Content-Type": "application/json",
                                      "X-QQBot-Token": read_const(TOKEN_PATH)})
                r = conn.getresponse().read().decode("utf-8", "replace")
                conn.close()
                return self._reply(200, json.loads(r))
            except Exception as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path in ("/api/plugins/toggle", "/api/plugins/setting"):
            import qq_plugins as _qp
            name = str(body.get("name", "")).strip()
            if not name or name not in _qp.PluginHost().scan():
                return self._reply(400, {"ok": False, "error": "插件不存在"})
            st = _qp.PluginHost()._state()
            data = dict(st) if isinstance(st, dict) else {}
            if u.path == "/api/plugins/toggle":
                en = data.setdefault("enabled", {})
                if not isinstance(en, dict):
                    en = {}
                    data["enabled"] = en
                en[name] = bool(body.get("enabled"))
            else:
                sets = data.setdefault("settings", {})
                if not isinstance(sets, dict):
                    sets = {}
                    data["settings"] = sets
                vals = sets.setdefault(name, {})
                if not isinstance(vals, dict):
                    vals = {}
                    sets[name] = vals
                vals[str(body.get("key", ""))[:40]] = body.get("value")
            try:
                write_const(_qp.STATE_PATH, json.dumps(data, ensure_ascii=False, indent=2))
                return self._reply(200, {"ok": True})
            except OSError as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/member-profiles/save":
            qq = str(body.get("qq", "")).strip()
            name = str(body.get("name", "")).strip()[:40]
            note = str(body.get("note", "")).strip()[:300]
            if not qq.isdigit() or len(qq) < 5 or len(qq) > 12:
                return self._reply(400, {"ok": False, "error": "QQ 号需为 5-12 位数字"})
            try:
                d = load_json_const(MEMBER_PROFILES_PATH, {})
                members = d.get("members") if isinstance(d.get("members"), dict) else {}
                old = members.get(qq) or {}
                members[qq] = {"name": name or str(old.get("name") or ""),
                               "note": note, "groups": old.get("groups") or [],
                               "updated": int(time.time())}
                _mp_write(members)
                return self._reply(200, {"ok": True})
            except OSError as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path == "/api/member-profiles/del":
            qq = str(body.get("qq", "")).strip()
            try:
                d = load_json_const(MEMBER_PROFILES_PATH, {})
                members = d.get("members") if isinstance(d.get("members"), dict) else {}
                if qq in members:
                    members.pop(qq)
                    _mp_write(members)
                return self._reply(200, {"ok": True})
            except OSError as e:
                return self._reply(500, {"ok": False, "error": repr(e)})
        if u.path in ("/api/memory/update", "/api/memory/delete",
                      "/api/memory/add"):
            def _lines():
                try:
                    with open(MEMORY_STREAM_PATH, "r", encoding="utf-8") as f:
                        return f.readlines()
                except OSError:
                    return []

            def _flush(lines):
                # 写入收口 qq_memory（WP-11）：原子重写 + 与 agent 同一把模块锁
                # （旧实现自写 tmp+replace，不与 agent 互斥，并发下会丢行）
                qq_memory.rewrite_lines(MEMORY_STREAM_PATH, lines)

            try:
                if u.path == "/api/memory/update":
                    idx = int(body.get("idx", -1))
                    text = str(body.get("text", "")).strip()
                    if idx < 0 or not text or len(text) > 300:
                        return self._reply(400, {"ok": False,
                                                 "error": "idx/text 非法（1-300字）"})
                    lines = _lines()
                    if idx >= len(lines):
                        return self._reply(400, {"ok": False, "error": "记忆行不存在"})
                    rec = json.loads(lines[idx])
                    rec["text"] = text
                    # 类型/对象可选一并修改（校验同新增）
                    if "scope" in body or "id" in body:
                        scope = body.get("scope", rec.get("scope"))
                        cid = str(body.get("id", rec.get("id", ""))).strip()
                        if scope not in ("group", "contact") or \
                                not cid.isdigit() or len(cid) > 12:
                            return self._reply(400, {"ok": False,
                                                     "error": "scope/id 非法"})
                        rec["scope"] = scope
                        rec["id"] = cid
                    lines[idx] = json.dumps(rec, ensure_ascii=False) + "\n"
                    _flush(lines)
                elif u.path == "/api/memory/delete":
                    idx = int(body.get("idx", -1))
                    lines = _lines()
                    if idx < 0 or idx >= len(lines):
                        return self._reply(400, {"ok": False, "error": "记忆行不存在"})
                    del lines[idx]
                    _flush(lines)
                else:  # add
                    scope = body.get("scope")
                    cid = str(body.get("id", "")).strip()
                    text = str(body.get("text", "")).strip()
                    if scope not in ("group", "contact") or \
                            not cid.isdigit() or len(cid) > 12 or \
                            not text or len(text) > 300:
                        return self._reply(400, {"ok": False,
                                                 "error": "scope/id/text 非法（1-300字）"})
                    # 走 qq_memory：原子追加（不再整文件重写），新条目带全字段
                    qq_memory.append(MEMORY_STREAM_PATH,
                                     qq_memory.make_record(scope, cid, text))
                return self._reply(200, {"ok": True})
            except (ValueError, OSError) as e:
                return self._reply(400, {"ok": False, "error": repr(e)})
        return self._reply(404, {"ok": False, "error": "not found"})


def _watch_parent(ppid):
    """父进程（桌面窗口）消失时自动结束控制台，避免无窗口/无托盘的残留进程。

    只对「由 qq_app 启动并传入 --parent-pid」生效；浏览器/命令行单独启动不受影响。
    """
    if os.name != "nt" or not ppid:
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x00100000, False, int(ppid))  # SYNCHRONIZE
        if not h:
            os._exit(0)  # 父进程已退出
        try:
            k32.WaitForSingleObject(h, 0xFFFFFFFF)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return
    os._exit(0)


# ---------------------------------------------------------------------------
# GET /api/app-config 的系统探测缓存（U-1）：detected_qqnt / autostart_with_windows
# / zcode_installed / napcat_ok 四个派生值带取值时刻缓存，TTL 内复用——状态页
# 10 秒轮询加保存后全量重拉，最坏一次请求里注册表查两遍，没必要每次都打系统接口。
# 失效点（本进程的写路径收尾处调 _appcfg_probe_reset）：POST /api/autostart、
# 卸载流程的 set_autostart(False)、POST /api/app-config、NapCat zip 安装。
# load_app_config() 本身不缓存，照常每次读盘。
_APPCFG_PROBE_TTL = 5.0
_APPCFG_PROBE_CACHE = {}       # 键名 -> (值, 取值时刻)
_APPCFG_PROBE_LOCK = threading.Lock()
# 代际号（U1-2）：探测 fn 在锁外跑，reset 可能在半路发生——写回前核对代际，
# 旧结果不回填（否则旧值顶着新时间戳在缓存里活满一个 TTL）
_APPCFG_PROBE_GEN = 0


def _appcfg_probe(key, fn):
    """取一个探测值：缓存未过期直接用；过期或没有才调 fn 现算并记账。"""
    now = time.time()
    with _APPCFG_PROBE_LOCK:
        hit = _APPCFG_PROBE_CACHE.get(key)
        if hit and now - hit[1] < _APPCFG_PROBE_TTL:
            return hit[0]
        gen = _APPCFG_PROBE_GEN
    val = fn()
    with _APPCFG_PROBE_LOCK:
        if gen == _APPCFG_PROBE_GEN:
            _APPCFG_PROBE_CACHE[key] = (val, time.time())
    return val


def _appcfg_probe_reset():
    """会改探测值的写路径之后立刻调：清缓存、递增代际号，下次 GET 强制重探；
    已经在锁外跑着的旧探测，写回时发现代际变了就不落缓存。"""
    global _APPCFG_PROBE_GEN
    with _APPCFG_PROBE_LOCK:
        _APPCFG_PROBE_GEN += 1
        _APPCFG_PROBE_CACHE.clear()


# ---------------------------------------------------------------------------
# 长任务进度系统：导出/插件安装等耗时操作 job 化，前端轮询 /api/task/status
# ---------------------------------------------------------------------------
_TASKS = {}
_TASKS_LOCK = threading.Lock()
# 「立即备份」同一时刻只跑一份（界面进程内）：连点两次会让两个任务线程同时写
# 同一个备份目录，后到的那个必然失败（2026-12-10 独立审查实证）。agent 进程自己
# 的每日备份不经这道闸——两个进程之间的竞争是现状，没有共享锁
_BACKUP_JOB_LOCK = threading.Lock()


def task_start(label, fn):
    """后台跑 fn(tid)；fn 内用 task_update(tid, phase/pct/msg) 汇报进度，
    返回值作为最终 result（dict）。返回 task_id。"""
    tid = uuid.uuid4().hex[:12]
    with _TASKS_LOCK:
        _TASKS[tid] = {"label": str(label)[:60], "phase": "starting", "pct": 0,
                       "msg": "", "done": False, "ok": None, "result": None,
                       "ts": time.time()}
        if len(_TASKS) > 40:      # 只留最近 40 个任务记录
            for k in sorted(_TASKS, key=lambda x: _TASKS[x]["ts"])[:-40]:
                _TASKS.pop(k, None)

    def _run():
        try:
            res = fn(tid) or {}
            with _TASKS_LOCK:
                _TASKS[tid].update(done=True, ok=bool(res.get("ok", True)),
                                   result=res, phase="done", pct=100)
        except Exception as e:
            with _TASKS_LOCK:
                _TASKS[tid].update(done=True, ok=False,
                                   result={"ok": False, "error": str(e)[:300]},
                                   phase="error")
        except BaseException as e:
            # SystemExit / KeyboardInterrupt 这类也不能让任务卡永远转下去：先照
            # 失败记录收尾（K3），这两类记完照旧再抛出去，其余记完不外抛
            with _TASKS_LOCK:
                _TASKS[tid].update(done=True, ok=False,
                                   result={"ok": False,
                                           "error": ("%s: %s" % (type(e).__name__, e))[:300]},
                                   phase="error")
            if isinstance(e, (SystemExit, KeyboardInterrupt)):
                raise
    threading.Thread(target=_run, daemon=True).start()
    return tid


def task_update(tid, phase=None, pct=None, msg=None):
    with _TASKS_LOCK:
        t = _TASKS.get(tid)
        if not t:
            return
        if phase is not None:
            t["phase"] = str(phase)[:40]
        if pct is not None:
            t["pct"] = max(0, min(100, int(pct)))
        if msg is not None:
            t["msg"] = str(msg)[:160]


def _pick_zip_file():
    """tkinter 文件对话框选插件 zip（后台线程跑，最长等 180 秒，主线程阻塞等
    用户选择——zip 安装/预览两个入口共用）。返回所选路径或空串。"""
    import threading as _th
    boxz = {}

    def _pick():
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            f = filedialog.askopenfilename(
                title="选择插件 zip 包",
                filetypes=[("zip 压缩包", "*.zip")])
            root.destroy()
            boxz["f"] = f or ""
        except Exception:
            boxz["f"] = ""
    _t0 = _th.Thread(target=_pick, daemon=True)
    _t0.start()
    _t0.join(timeout=180)
    return boxz.get("f", "")


def main():
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="qq-bot admin UI")
    ap.add_argument("--port", type=int, default=DEFAULT_UI_PORT)
    ap.add_argument("--daemon-port", type=int, default=DEFAULT_DAEMON_PORT)
    ap.add_argument("--agent-port", type=int, default=DEFAULT_AGENT_PORT)
    ap.add_argument("--parent-pid", type=int, default=0,
                    help="父进程 PID；父进程退出时本进程自动退出（桌面应用用）")
    args = ap.parse_args()
    PORTS["daemon"] = args.daemon_port
    PORTS["agent"] = args.agent_port

    class UiServer(ThreadingHTTPServer):
        daemon_threads = True
        # Windows 上 SO_REUSEADDR 是「强占」语义：两个进程（如升级残留的旧版
        # UI 孤儿 + 新版 UI）可同时 bind 同一端口，请求被随机路由到其中一个
        # ——页面从新进程加载、保存 POST 却打到旧进程，前端必现「网络错误」。
        # 独占绑定：第二个实例启动即失败，冲突在日志里立刻可见。
        allow_reuse_address = False

        def server_bind(self):
            if os.name == "nt":
                self.socket.setsockopt(socket.SOL_SOCKET,
                                       socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    try:
        srv = UiServer(("127.0.0.1", args.port), UiHandler)
    except OSError as e:
        # 分身抢端口（WP-17 E，与 daemon/agent 的两处同口径）：绑定失败多半是
        # 旧实例还在或另一个分身正在起——先往日志（qq_services 起管理台时把本
        # 进程 stdout/stderr 重定向进 logs/ui.log）写一行程序可读的标记，再照原样
        # 写给用户看的排查提示（ui.log 里唯一能看懂「管理台为什么没起来」的一句话，
        # 普通日志文字即可），然后以退出码 3 退出，不挂着当第二个管理台。
        # 其它异常照旧抛（保留原回溯）。
        if getattr(e, "winerror", None) == 10048 or e.errno == errno.EADDRINUSE:
            print("SERVICE_PORT_BUSY port=%d action=exit" % args.port, flush=True)
            print("端口 %d 被占用（多半是旧版本残留进程仍在运行）：%r。请在任务管理器结束所有 "
                  "ZCodeQQBot.exe 后重开。" % (args.port, e), flush=True)
            os._exit(3)
        raise
    ui_token()  # 启动即生成令牌文件（不等首个请求；配合 qq_app 的 ensure_ui_token）
    if args.parent_pid:
        threading.Thread(target=_watch_parent, args=(args.parent_pid,),
                         daemon=True).start()
    threading.Thread(target=_watchdog_loop, daemon=True).start()
    threading.Thread(target=_auto_update_check, daemon=True).start()
    threading.Thread(target=_gsv_autostart, daemon=True).start()
    threading.Thread(target=_sandbox_sweep_quiet, daemon=True).start()
    print(json.dumps({"admin_ui_ready": True, "url": "http://127.0.0.1:%d" % args.port,
                      "watchdog": True}, ensure_ascii=False), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
