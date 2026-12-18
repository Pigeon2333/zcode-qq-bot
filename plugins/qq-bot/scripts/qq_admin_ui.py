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
<script>
const $=s=>document.querySelector(s);
let TAB='status';
const TITLES={status:'状态',backend:'框架管理',runlog:'运行日志',models:'模型管理',groups:'群消息',gadmin:'群管理',private:'私聊消息',voice:'语音消息',persona:'人设与风格',style:'人设与风格',memory:'记忆',stickers:'表情包',devctrl:'设备操控',mcp:'MCP 服务',zcode:'ZCode 联动',plugins:'插件',settings:'设置',about:'关于'};
// 人设与风格合并页的子tab（persona=人设 / style=风格卡；数据与功能不变）
var __PS_TAB='persona';
function __psTabBar(){return '<div style="display:flex;gap:8px;margin-bottom:10px">'
 +'<button class="act'+(__PS_TAB==='persona'?'':' ghost')+'" style="margin:0" onclick="__PS_TAB=\'persona\';load()">人设</button>'
 +'<button class="act'+(__PS_TAB==='style'?'':' ghost')+'" style="margin:0" onclick="__PS_TAB=\'style\';load()">风格卡</button>'
 +'<span class="k" style="font-size:12px;align-self:center">（两页功能不变，数据共存放于人设合集）</span></div>'}
function esc(s){return String(s??'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;')}
function head(sub){return '<h2>'+TITLES[TAB]+'</h2>'+(sub?'<div class="sub">'+sub+'</div>':'')}
function goTab(t){const b=document.querySelector('#nav button[data-t="'+t+'"]');if(b)b.click()}
function skeleton(){$('#view').innerHTML='<h2>'+TITLES[TAB]+'</h2><div class="card" style="color:var(--dim);padding:26px 20px">加载中…</div>'}
function toast(m,ok=true,ms=2600){const t=$('#toast');t.textContent=m;t.style.display='block';t.style.borderColor=ok?'var(--ok)':'var(--err)';setTimeout(()=>t.style.display='none',ms)}
/* ---- 自制弹窗：dlgConfirm/dlgPrompt 返回 Promise（取消=false/null，ESC/点遮罩=取消） ---- */
function _dlgBuild(title,body,withInput,okText,danger){
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog" aria-modal="true"><h3></h3><div class="dlg-body"></div>'
  +(withInput?'<input>':'')
  +'<div class="dlg-btns"><button class="act ghost">取消</button>'
  +'<button class="act'+(danger?' dlg-danger':'')+'">'+(okText||'确定')+'</button></div></div>';
 m.querySelector('h3').textContent=title||'';
 m.querySelector('.dlg-body').innerHTML=body||'';
 document.body.appendChild(m);return m}
function _dlgWire(m,onOk,onCancel){
 const cancel=m.querySelector('.dlg-btns .ghost'),ok=m.querySelector('.dlg-btns .act:not(.ghost)');
 const close=()=>m.remove();
 cancel.onclick=()=>{close();onCancel()};
 ok.onclick=()=>{close();onOk()};
 m.onkeydown=e=>{if(e.key==='Escape'){close();onCancel()}};
 m.onclick=e=>{if(e.target===m){close();onCancel()}};
 ok.focus()}
function dlgConfirm(o){return new Promise(res=>{const m=_dlgBuild(o.title,o.body,false,o.okText,o.danger);_dlgWire(m,()=>res(true),()=>res(false))})}
function dlgPrompt(o){return new Promise(res=>{
 const m=_dlgBuild(o.title,o.body,true,o.okText,false);
 const inp=m.querySelector('input');inp.placeholder=o.placeholder||'';if(o.value!=null)inp.value=o.value;
 const okBtn=m.querySelector('.dlg-btns .act:not(.ghost)');
 _dlgWire(m,()=>res(inp.value.trim()),()=>res(null));
 inp.onkeydown=e=>{if(e.key==='Enter'){m.remove();res(inp.value.trim())}};
 setTimeout(()=>{inp.focus();if(o.value)inp.select()},30)})}
function dlgText(o){return new Promise(res=>{
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog" aria-modal="true"><h3></h3><div class="dlg-body"></div>'
  +'<textarea rows="4" style="width:100%;margin-top:12px;resize:vertical"></textarea>'
  +'<div class="dlg-btns"><button class="act ghost">取消</button><button class="act">'+(o.okText||'保存')+'</button></div></div>';
 m.querySelector('h3').textContent=o.title||'';
 m.querySelector('.dlg-body').textContent=o.body||'';
 const ta=m.querySelector('textarea');if(o.value!=null)ta.value=o.value;
 ta.maxLength=o.maxlen||300;
 document.body.appendChild(m);
 _dlgWire(m,()=>res(ta.value.trim()),()=>res(null));
 setTimeout(()=>{ta.focus()},30)})}
const UI_TOKEN=(function(){ // 服务端注入（?tk= 有效时）；否则回退 localStorage（手动解锁）
 try{if('__UITOKEN__'.length>20)return '__UITOKEN__'}catch(e){}
 return localStorage.getItem('zbtk')||''})();
function uiShowUnlock(){
 document.body.innerHTML='<div style="display:flex;align-items:center;justify-content:center;height:100vh"><div class="card" style="max-width:420px"><h3>控制台已锁定</h3><div class="k" style="margin-top:8px">如果你是用<b>桌面程序</b>打开的：这是显示异常，点下面按钮粘贴令牌即可解锁（会记住），也可以直接关闭窗口重新打开程序（会自动解锁）。<br><br>如果是从浏览器打开的：需要访问令牌，文件位置 <span class="mono">C:\\Users\\你的用户名\\.zcode-qq-bot\\ui_token</span>（用记事本打开，整行复制粘贴到下面）。</div><div style="margin-top:10px"><button class="act" onclick="uiUnlockWith(prompt(\'粘贴令牌（整行复制即可，末尾换行没关系；桌面程序也可点取消后重开程序）：\',\'\'))">粘贴令牌解锁</button></div></div></div></div>';}
async function api(p,opts){
 if(!UI_TOKEN){uiShowUnlock();throw new Error('locked')}
 opts=opts||{};opts.headers=Object.assign({},opts.headers||{},{'X-UI-Token':UI_TOKEN});
 const r=await fetch(p,opts);return r.json()}
/* ---- 开屏预热 + 页面错误上报 ----
   _PW：开屏动画期间真加载的数据（url→json），首个消费者取走即删——
   进应用后对应页面不再重复请求（本地插件列表/语音元信息这类原本每次
   进页都要等的数据）。页面 JS 崩溃/闪屏卡住会 POST /api/client-error
   落到服务日志，卡加载类问题不再靠猜。 */
window._PW={};
function pwTake(url){const v=window._PW[url];if(v!==undefined)delete window._PW[url];return v}
async function pwApi(url,fb){
 const hit=pwTake(url);
 if(hit!==undefined&&hit!==null)return hit;
 try{return await api(url)}catch(e){return fb}}
function clErr(kind,detail){
 try{
  const t=UI_TOKEN||localStorage.getItem('zbtk')||new URLSearchParams(location.search).get('tk')||'';
  fetch('/api/client-error',{method:'POST',headers:{'Content-Type':'application/json','X-UI-Token':t},
   body:JSON.stringify({kind:String(kind||'?'),detail:String(detail||'').slice(0,500)})}).catch(()=>{});
 }catch(e){}}
window.addEventListener('error',function(ev){
 clErr('js_error',(ev.message||'')+' @'+((ev.filename||'').split('/').pop()||'')+':'+(ev.lineno||0));
});
async function uiUnlockWith(t){ // 桌面窗口兜底：带令牌重载并记住
 if(!t)return;
 localStorage.setItem('zbtk',t);location.href='/?tk='+encodeURIComponent(t)}
/* ---- 统一保存交互 ----
   规则：开关/选项/模式卡/列表增删 = 点击即保存即生效；
   输入框 = 改完（回车/失焦）自动保存；长文本 = 点所在卡片的「保存」按钮，仅保存该卡片。 */
async function saveKV(p,body,okMsg){try{const r=await api(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 if(r.ok===false){toast('保存失败: '+(r.error||''),false);return r}
 toast(okMsg||'已保存（已生效）');return r}catch(e){toast('保存失败：网络错误',false);return{ok:false}}}
function saveKVLoad(p,body,okMsg){saveKV(p,body,okMsg).then(r=>{if(r.ok!==false)load()})}
/* 取图限频的保存入口（MS1-8）：上限在渲染期从 GET 回包烙进参数；回包缺上限字段
   （代理改写回包、页面比后端新）时这里收到 null——直接返回，不发任何保存请求
   （POST 对 0 是照收的「不限」，缺上限时照常保存会把上限存成不限）。 */
function ifNumSave(key,cap,msg,v){if(cap==null)return;saveKVLoad('/api/reply-config',{[key]:Math.max(0,Math.min(cap,parseInt(v)||0))},msg)}
function saveHint(text){return '<div class="hint-save">'+esc(text)+'</div>'}
const _SAVE_HINT='本页设置均为即时生效：开关/选项点击即保存；输入框改完按回车或点别处自动保存；带「保存」按钮的卡片只保存该卡片内容。';
function dirtyOn(el,btnId){el.classList.add('dirty');const b=document.getElementById(btnId);if(b)b.disabled=false}
function dirtyOff(btnId){const b=document.getElementById(btnId);if(b)b.disabled=true;document.querySelectorAll('textarea.dirty,input.dirty').forEach(x=>x.classList.remove('dirty'))}
async function dirtyGuard(){const d=document.querySelector('textarea.dirty,input.dirty');if(!d)return true;
 return await dlgConfirm({title:'有未保存的修改',body:'当前有未保存的修改（蓝色边框标记），离开将丢失。确定离开？',okText:'放弃修改',danger:true})}
async function load(){try{if(TAB==='status')await vStatus();else if(TAB==='backend')await vBackend();else if(TAB==='runlog')await vRunlog();else if(TAB==='models')await vModels();else if(TAB==='groups')await vGroups();else if(TAB==='gadmin')await vGroupAdmin();else if(TAB==='private')await vPrivate();else if(TAB==='voice')await vVoice();else if(TAB==='persona')await vPersonas();else if(TAB==='style'){__PS_TAB='style';TAB='persona';await vPersonas();}else if(TAB==='memory')await vMemory();else if(TAB==='stickers')await vStickers();else if(TAB==='devctrl')await vDevCtrl();else if(TAB==='mcp')await vMcp();else if(TAB==='zcode')await vZcode();else if(TAB==='plugins')await vPlugins();else if(TAB==='settings'){await vSettings();cacheReload();}else if(TAB==='about')await vAbout();}catch(e){$('#view').innerHTML='<div class="card">加载失败: '+esc(e)+'</div>'}}
document.querySelectorAll('#nav button').forEach(b=>b.onclick=async()=>{if(!await dirtyGuard())return;document.querySelectorAll('#nav button').forEach(x=>x.classList.remove('on'));b.classList.add('on');TAB=b.dataset.t;if(TAB!=='runlog'&&_runlogTimer){clearInterval(_runlogTimer);_runlogTimer=null}if(TAB!=='devctrl'&&_devCodeTimer){clearInterval(_devCodeTimer);_devCodeTimer=null}if(TAB!=='status'&&_ncTokTimer){clearInterval(_ncTokTimer);_ncTokTimer=null}if(TAB!=='voice'&&typeof _gsvPollTimer!=='undefined'&&_gsvPollTimer){clearInterval(_gsvPollTimer);_gsvPollTimer=null}skeleton();load()});
const _urlTab=new URLSearchParams(location.search).get('tab');
if(_urlTab&&TITLES[_urlTab]){TAB=_urlTab;document.querySelectorAll('#nav button').forEach(x=>x.classList.toggle('on',x.dataset.t===_urlTab));}
/* 启动闪屏：每次新窗口首播，UI 自愈刷新（reload）不重播。
   动画期间真加载各页数据（_PW 预热，进页即用不再等）+ 底部显示当前步骤；
   任何一步挂死 10 秒强制放行并上报，绝不挡在门口。 */
(function(){
 const s=document.getElementById('splash');if(!s)return;
 if(sessionStorage.getItem('splashed')){s.remove();return}
 sessionStorage.setItem('splashed','1');
 const label=document.getElementById('splash-step');
 const bar=document.querySelector('#splash .bar i');
 if(bar){bar.style.animation='none';bar.style.width='6%'}
 function setBar(p){if(bar)bar.style.width=Math.round(4+p*96)+'%'}
 function step(t){if(label)label.textContent=t}
 let entered=false;
 function enter(){
  if(entered)return;entered=true;
  step('就绪');
  s.classList.add('off');setTimeout(()=>s.remove(),380);
 }
 const t0=Date.now();
 const tasks=[
  ['/api/power/status','正在连接机器人服务…',3000],
  ['/api/plugins','正在加载插件列表…',6000],
  ['/api/voice/meta','正在准备语音设置…',6000],
  ['/api/plugins/market','正在预热插件市场…',5000],
 ];
 function withTimeout(p,ms){
  return Promise.race([p,new Promise((_,rej)=>setTimeout(()=>rej(new Error('timeout')),ms))]);
 }
 (async()=>{
  for(let i=0;i<tasks.length;i++){
   const [url,txt,ms]=tasks[i];
   step(txt);
   try{window._PW[url]=await withTimeout(api(url).catch(()=>null),ms)}
   catch(e){window._PW[url]=null}
   setBar((i+1)/tasks.length);
  }
  clErr('splash_ok','预热完成 '+((Date.now()-t0)/1000).toFixed(1)+'s');
  enter();
 })();
 setTimeout(()=>{
  if(!entered){
   clErr('splash_stuck','闪屏 10 秒未完成强制放行');
   enter();
  }
 },10000);
})();
const _sysDark=window.matchMedia('(prefers-color-scheme: dark)');
const _themeIco={auto:'&#9681;',light:'&#9728;',dark:'&#9789;'};
function applyThemePref(pref){
 const t=pref==='auto'?(_sysDark.matches?'dark':'light'):pref;
 document.documentElement.setAttribute('data-theme',t);
 localStorage.setItem('themePref',pref);
 $('#themeico').innerHTML=_themeIco[pref]||_themeIco.auto;
 $('#themetxt').textContent=({auto:'自动',light:'浅色',dark:'深色'})[pref];
}
function cycleTheme(){const cur=localStorage.getItem('themePref')||'auto';const next={auto:'light',light:'dark',dark:'auto'}[cur];applyThemePref(next)}
_sysDark.addEventListener('change',()=>{if((localStorage.getItem('themePref')||'auto')==='auto')applyThemePref('auto')});
const _urlTheme=new URLSearchParams(location.search).get('theme');
applyThemePref((_urlTheme==='dark'||_urlTheme==='light')?_urlTheme:(localStorage.getItem('themePref')||'auto'));
let _bootTimer=null;
function bootCardHtml(b){
 if(!b||(!b.running&&!b.steps.length))return '';
 const rows=(b.steps||[]).slice(-40).map(s=>{
  const t=new Date((s.ts||0)*1000).toTimeString().slice(0,8);
  const dot=s.ok===true?'<span style="color:var(--ok)">✓</span>':(s.ok===false?'<span style="color:var(--err)">✗</span>':'<span style="color:var(--fg-strong)">…</span>');
  const comp=({napcat:'NapCat',daemon:'daemon',agent:'agent',external:'外部协议端'})[s.component]||s.component||'';
  return '<div style="display:flex;gap:8px;padding:3px 0;font-size:12.5px;align-items:baseline">'
   +'<span class="mono" style="flex:none">'+t+'</span><span style="flex:none;width:16px">'+dot+'</span>'
   +'<span style="flex:none;min-width:52px;font-weight:600">'+comp+'</span>'
   +'<span style="color:var(--fg)">'+esc(s.message||'')+'</span></div>';
 }).join('');
 const badge=b.running?'<span class="badge" style="background:var(--tint);color:var(--fg-strong)">进行中</span>'
  :(b.failed?'<span class="badge b-bad">有失败项</span>':'<span class="badge b-ok">已完成</span>');
 // 状态页反映「当前」状态：若此刻组件已全部在线（WS 已连、daemon/agent 运行），
 // 上次启动留下的"登录等待失败"不再亮红——那是已被后续扫码解决的历史过程。
 const allOnlineNow=(typeof window._lastStatus==='object'&&window._lastStatus&&window._lastStatus.wsNow===true&&window._lastStatus.daemonOk===true&&window._lastStatus.agentOk===true);
 const effBadge=(b.failed&&!b.running&&allOnlineNow)
  ?'<span class="badge b-ok">已恢复（当前全部在线）</span>':badge;
 const effFailed=b.failed&&!b.running&&allOnlineNow?false:b.failed;
 return '<div class="card" id="bootcard"><div class="k" style="display:flex;gap:10px;align-items:center;margin-bottom:6px">'
  +'启动任务 '+effBadge+(b.final?'<span class="k"'+(effFailed?' style="color:var(--err)"':'')+'>'+esc(b.final)+'</span>':'')
  +(b.running?'':' <button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="$(\'#bootcard\').remove()">收起</button>')
  +'</div>'+(rows||'<div class="k">等待第一步…</div>')+'</div>';
}
async function refreshBootCard(){
 try{
  const b=await pwApi('/api/power/status',{});
  const el=document.getElementById('bootcard');
  if(el){
   el.outerHTML=bootCardHtml(b);
  }
  if(!b.running){
   if(_bootTimer){clearInterval(_bootTimer);_bootTimer=null}
   if(TAB==='status')load();
  }
 }catch(e){if(_bootTimer){clearInterval(_bootTimer);_bootTimer=null}}
}
function manageBootTimer(b){
 if(b&&b.running){
  if(!_bootTimer)_bootTimer=setInterval(refreshBootCard,2000);
 }else if(_bootTimer){clearInterval(_bootTimer);_bootTimer=null}
}
async function vStatus(){
 const [d,a,b,c,wd,vi,qc,rv,be]=await Promise.all([
  api('/api/daemon-status').catch(()=>({ok:false})),
  api('/api/agent-status').catch(()=>({ok:false})),
  pwApi('/api/power/status',{}).catch(()=>({})),
  api('/api/app-config').catch(()=>({})),
  api('/api/watchdog').catch(()=>({enabled:false})),
  api('/api/app-info').catch(()=>({})),
  api('/api/qq-compat').catch(()=>({level:'ok'})),
  api('/api/reply-config').catch(()=>({})),
  api('/api/backends').catch(()=>({})),
 ]);
 manageBootTimer(b);
 const ws=d.ws_connected, login=d.login||{};
 const BE_NAME=(window._beName||'NapCat');
 // 供启动任务卡判断"当前是否已全部在线"（历史登录等待失败不再亮红）
 window._lastStatus={wsNow:ws===true,daemonOk:d.ok===true,agentOk:(a&&a.ok&&a.ready!==false)||false};
 const booting=!!(b&&b.running);
 const wdEvents=(wd.events||[]).slice(0,5).map(e=>'<div class="k mono" style="margin-top:3px">'+new Date(e.ts*1000).toLocaleTimeString()+' ['+esc(e.kind)+'] '+esc(e.detail)+'</div>').join('');
 const wdOk=wd.enabled&&!(wd.strikes>0);
 const wdCard=wd.enabled?
  '<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:6px">NapCat 看门狗 '
  +'<span class="badge '+(wdOk?'b-ok':'b-bad')+'">'+(wdOk?'正常':'告警中 ×'+wd.strikes)+'</span>'
  +'<span class="badge" style="background:var(--tint);color:var(--dim)">'+(wd.mode==='alert'?'仅告警':'自动恢复')+' · 每 '+(wd.interval||120)+'s</span></div>'
  +(wd.last_check?'<div class="k">最近检查：'+new Date(wd.last_check*1000).toLocaleTimeString()+' · '+(wd.last_result||'正常')+'</div>':'<div class="k">等待首次检查…</div>')
  +(wdEvents?'<div style="margin-top:6px"><div class="k">最近事件：</div>'+wdEvents+'</div>':'')
  +'</div>':'';
 const kl=(await api('/api/keys').catch(()=>({keys:[]}))).keys||[];
 const hasKey=kl.length>0;
 const ck=(ok,t,tip)=>'<div style="display:flex;gap:8px;align-items:flex-start;margin:4px 0">'
  +'<span class="badge '+(ok?'b-ok':'b-bad')+'" style="flex:none;margin-top:1px">'+(ok?'✓':'!')+'</span>'
  +'<span><b>'+t+'</b>'+(tip?'<div class="k">'+tip+'</div>':'')+'</span></div>';
 const qqntOk=!!(c.detected_qqnt||String(c.qqnt_dir||'').trim());
 const upInfo=(vi&&vi.cached_update)||null;
 const upBanner=(upInfo&&upInfo.ok&&upInfo.newer)?
  '<div class="card" style="border:1px solid var(--acc);display:flex;gap:10px;align-items:center;flex-wrap:wrap">'
  +'<span class="badge b-ok">有新版</span><span><b>'+esc(upInfo.latest||'')+'</b>'
  +'<span class="k">（当前 '+esc(upInfo.current||'')+'）</span></span>'
  +'<button class="act ghost" style="margin:0" onclick="goTab(\'about\')">去「关于」页一键更新</button></div>':'';
 const wizard=(!String(c.bot_qq||'').trim()) ? (
  '<div class="card" style="border:1px solid var(--acc)">'
  +'<div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">欢迎使用 ZCode QQ机器人'
  +'<span class="badge" style="background:var(--tint);color:var(--dim)">新手引导 · 跟着做 10 分钟跑起来</span></div>'
  +'<div class="k" style="margin-bottom:4px;font-weight:600">第 0 步 · 环境自检（✓=就绪，!=缺什么补什么）</div>'
  +ck(qqntOk,'已安装 QQ（QQNT 桌面版）', qqntOk?'':'去 im.qq.com 下载安装普通版 QQ（不要 TIM/轻量版），装完回到本页刷新')
  +'<div class="k" style="margin-top:6px;padding:6px 10px;border:1px dashed var(--line);border-radius:6px">协议框架说明：机器人靠协议框架收发消息，默认 <b>NapCat</b>（功能最全：识图/表情回应/群公告，但上游已停更，依赖 QQ 版本——本向导走这条路）；若你的 QQ 已更新到 NapCat 不适配的版本，可到「框架管理」页改用 <b>LLOneBot</b>（活跃维护、不依赖 QQ 版本，但识图/表情回应/群公告暂不支持）。框架可随时切换，数据不丢。</div>'
  +ck(!!c.napcat_ok,'QQ 里已装 NapCat Shell（机器人的消息通道）', c.napcat_ok?'':'最简单：「框架管理」页在线下载并安装 NapCat，一键完成（国内自动走镜像）。或自己下 zip（github.com/NapNeko/NapCatQQ/releases）后用「本地 zip 安装」。装完刷新本页')
  +ck(hasKey,'已配置 AI 大脑的 API Key', hasKey?'':'二选一：智谱 open.bigmodel.cn（免费额度、生图/联网/默认推荐）或 DeepSeek platform.deepseek.com（便宜、国产直连）。注册后建一个 Key，稍后在「设置 → API Key」粘贴（供应商选对应家）')
  +ck(!!c.zcode_installed,'（可选）ZCode 已安装', c.zcode_installed?'装了更强：任务收件箱 / MCP 工具 / 进程监控 / 复盘审阅（机器人本体不依赖它，随时可后补）：在 ZCode 里把本项目的 plugins/ 目录添加为插件市场（或等项目公开后直接在市场搜「QQ机器人」一键装），再到「ZCode 联动」页开启':'非必须，机器人所有聊天功能都不需要它。装了可以联动（任务收件箱 / MCP 工具等）：① zcode.ai 下载安装 ZCode；② 把本项目的 plugins/ 目录添加为 ZCode 插件市场来安装本插件（项目公开后可直接在市场搜「QQ机器人」）。装好后回本页刷新')
  +'<div class="k" style="margin:12px 0 4px;font-weight:600">第 1 步 · 告诉机器人它是谁</div>'
  +'<div style="display:grid;grid-template-columns:1fr 1fr;gap:12px">'
  +'<div><div class="k" style="margin-bottom:4px">机器人 QQ 号（建议用小号，扫码登录的就是它）</div><input id="wzbot" style="width:100%" placeholder="如 123456789"></div>'
  +'<div><div class="k" style="margin-bottom:4px">你的 QQ 号（主人：独占画画/操控电脑/遥控等高级功能）</div><input id="wzowner" style="width:100%" placeholder="如 987654321"></div>'
  +'</div>'
  +'<div style="margin-top:10px"><div class="k" style="margin-bottom:4px">QQ 安装目录（留空=自动探测'+(c.detected_qqnt?('，已探测到：'+esc(c.detected_qqnt)):'，探测不到再手填')+'）</div>'
  +'<input id="wzqqnt" style="width:100%" placeholder="留空自动探测"></div>'
  +'<div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><button class="act" onclick="wizardSave()">保存</button>'
  +'<span class="k">保存后，若上面还有「!」项，先按提示补齐，再做第 2 步</span></div>'
  +'<div class="k" style="margin:12px 0 4px;font-weight:600">第 2 步 · 填 API Key（智谱 或 DeepSeek）</div>'
  +'<div class="k">到「设置 → 模型与消耗 → API Key」：粘贴 Key 点添加（智谱 Key 供应商留「智谱」，DeepSeek Key 选「DeepSeek」，模型链已预置两家默认模型）。智谱有免费额度够日常聊天；DeepSeek 便宜量足。也支持 Kimi / OpenAI / Grok / Gemini / Anthropic / 自定义（详见「设置 → 模型与消耗」）。</div>'
  +'<div class="k" style="margin:12px 0 4px;font-weight:600">第 3 步 · 启动并扫码</div>'
  +'<div class="k">回本页点「启动机器人」→ 会自动弹出 NapCat 登录页 → 用<b>机器人那个 QQ 号</b>扫码。登录页若要求填「登录密钥 / Token」：回本页「NapCat 登录密钥」卡片点<b>「打开登录页（免密钥）」</b>直接进（密钥自动从 NapCat 配置读取，也能一键复制）。登录成功后，把机器人拉进群或私聊它，@它说句话试试。第一条回复到了，就全部完成了🎉</div>'
  +'<div class="k" style="margin-top:10px;border-top:1px solid var(--line);padding-top:8px">常见卡点：①登录页没弹出→看本页启动日志；②登录页要密钥→用「打开登录页（免密钥）」；③扫码后 WebUI 又要求登录→NapCat 换新密钥了，回「NapCat 登录密钥」卡片点「刷新」；④机器人不回→确认群里没被「暂停回应」、Key 有效。更多说明见 README（github.com/Pigeon2333/zcode-qq-bot）</div></div>'
  ) : '';
 const keyWarn=(String(c.bot_qq||'').trim()&&!hasKey)?
  '<div class="card" style="border:1px solid var(--warn)"><b>还差最后一步：AI 大脑还没有 API Key</b>'
  +'<div class="k" style="margin-top:4px">机器人现在能连上 QQ，但不会说话（agent 会一直在线等待，不会算启动失败）。'
  +'填好后立即生效、无需重启：免费注册 <a href="https://open.bigmodel.cn" target="_blank">open.bigmodel.cn</a> → 创建 API Key → 到「设置 → 模型与消耗 → API Key」粘贴（供应商选「智谱」），或用 DeepSeek Key（供应商选 DeepSeek）；也支持 Kimi/OpenAI 等其他供应商。主人现在就可以在私聊里发「帮助」查看不需要模型的内置指令。'
  +(String(c.owner_qq||'').trim()?'':'主人 QQ 号还没填：机器人认不出哪条私聊是主人发的，先到「设置 → 通用」页「机器人是谁、怎么称呼」卡里把「你的 QQ 号」填上。')+'</div>'
  +'<div style="margin-top:8px"><button class="act" onclick="goSettings(\'model\')">去填 Key</button></div></div>':'';
 // 掉线提醒：daemon 在跑、但和协议框架的连接断了超过 1 分钟，状态页顶部常驻一条。
 // 刚启动、重连中的那几十秒不打扰（状态页每 10 秒刷新一次，_wsDownSince 跨刷新保留）
 // daemon 新版带 ws_error（断开原因分类）：按原因补一句「为什么断、怎么办」；
 // 老版本 daemon 没这个字段、为空、或原因未知（connection）时维持原文案不动。
 const wsDown=!!(d.ok&&ws!==true);
 if(wsDown){if(!window._wsDownSince)window._wsDownSince=Date.now();}else window._wsDownSince=0;
 const _wsErrCn={authentication:['协议端拒绝了连接（令牌不一致）','正在自动同步令牌后重试；一直不行就先点「停止大脑与管道（保留登录）」、再点「启动机器人」，启动时会重新对齐令牌'],
  refused:['协议端没有在运行（端口不通）','点「启动机器人」，或到「框架管理」页看协议端的状态'],
  handshake:['握手没通过，这个地址可能不是 OneBot 的 WebSocket 服务','到「框架管理」页核对地址和端口'],
  timeout:['连接协议端超时','检查地址、防火墙或网络'],
  tls:['加密连接的证书校验没通过','检查证书，或改用不加密的本机地址'],
  config:['协议端的地址或令牌格式不对','到「框架管理」页核对后重新保存']};
 const _wsErrK=(typeof d.ws_error==='string'&&_wsErrCn[d.ws_error])?d.ws_error:'';
 const wsBanner=(wsDown&&Date.now()-window._wsDownSince>60000)?
  '<div class="card" style="border:1px solid var(--err);display:flex;gap:10px;align-items:center;flex-wrap:wrap">'
  +'<span class="badge b-bad">未连接</span><span class="k">机器人和 '+esc(BE_NAME)+' 的连接已经断了 '
  +Math.round((Date.now()-window._wsDownSince)/60000)+' 分钟，这期间的消息没有收到，也发不出去。'
  +(_wsErrK?('原因：'+_wsErrCn[_wsErrK][0]+'。'+_wsErrCn[_wsErrK][1])
            :('账号掉线的话，到「'+esc(BE_NAME)+' 登录密钥」卡片重新扫码或快速登录'))
  +'</span></div>':'';
 // 识图不可用提醒：用户开着识图，但模型链里一个能看图的模型都没有（实际试出来的结论，不看名字）
 const vv=(a&&a.vision)||null;
 const visionBanner=(vv&&vv.wanted&&(vv.state==='no_vision_model'||vv.state==='no_model'))?
  '<div class="card" style="border:1px solid var(--err);display:flex;gap:10px;align-items:center;flex-wrap:wrap">'
  +'<span class="badge b-bad">识图不可用</span><span class="k">'
  +(vv.state==='no_model'?'模型链是空的':'模型链里的模型都不能看图')
  +'，识图相关功能不可用。需要配置识图模型，或在模型链里加一个能看图的模型</span>'
  +'<button class="act ghost" style="margin:0" onclick="goSettings(\'style\')">去看图设置</button>'
  +'<button class="act ghost" style="margin:0" onclick="goSettings(\'model\')">去模型链</button></div>':'';
 // 群名单文件异常提醒：stale（沿用上一份）/ broken（不在任何群生效）时常驻，
 // 做法与样式沿用 wsBanner。老版本 daemon 没有该字段时不显示。
 const wlBanner=(d.wl_state==='stale'||d.wl_state==='broken')?
  '<div class="card" style="border:1px solid var(--err);display:flex;gap:10px;align-items:center;flex-wrap:wrap">'
  +'<span class="badge b-bad">群名单异常</span><span class="k">'
  +(d.wl_state==='stale'?'群名单文件读取失败，正在沿用上一份正常的配置':'群名单文件读取失败，且没有可用的旧配置，机器人当前不在任何群生效')
  +(d.wl_error?('：'+esc(String(d.wl_error).slice(0,200))):'')+'</span></div>':'';
 // 调不到模型告警（2026-11-29 故障防复发：收 2519 条回 0 条，首页却一直
 // 「运行中」）。agent /admin/status 的 health 连续失败 ≥3 次 → ok=false，
 // 这里换成红卡并给处置提示。ok 为真（或老版本 agent 没有 health 字段）时
 // 本卡不渲染，页面与从前逐字节一致。
 const _mhCn={api_host_blocked:'模型服务的域名被解析到非公网地址（多半是代理的 TUN 模式）',
  dns_failed:'模型服务域名解析失败',auth:'模型服务鉴权失败或密钥无效、欠费',
  rate_limit:'模型服务限流或并发超限',network:'连接模型服务失败（网络异常）',
  server:'模型服务端故障（5xx）',model_chain_cooling:'模型链全部条目都在冷却',
  budget:'单次调用预算耗尽',other:'未知错误'};
 const _mhHint={api_host_blocked:'多半是代理软件开了 TUN 模式（假 IP）：关掉 TUN 模式，或把模型服务的域名加进代理的 fake-ip 过滤名单',
  dns_failed:'检查网络与 DNS',auth:'到模型管理里检查密钥是否有效、是否欠费',
  rate_limit:'等一会儿或降低并发',network:'检查网络；如果是代理软件的 TUN 模式，关掉试试',
  server:'模型服务端故障，稍等；可临时把模型链里别的条目排到前面',
  model_chain_cooling:'全部条目都在冷却，稍等；可在模型管理里点「立即使用」',
  budget:'服务端不稳时段超时的单条会被放弃，稍等自恢复；持续出现可在模型链设置里加大输出预算',
  other:'到「运行日志」页看最近一次报错原文'};
 const mh=(a&&a.health)||null;
 const mhBad=(mh&&mh.ok===false)?mh:null;
 const mhBanner=mhBad?
  '<div class="card" style="border:2px solid var(--err)"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="badge b-bad">调不到模型</span><b>⚠ '+esc(_mhCn[mhBad.category]||_mhCn.other)+'</b></div>'
  +'<div class="k" style="margin-top:6px">已连续失败 '+Number(mhBad.fail_streak||0)+' 次'
  +(mhBad.first_fail_ts?('，从 '+new Date(mhBad.first_fail_ts*1000).toLocaleTimeString()+' 开始'):'')
  +'。'+esc(_mhHint[mhBad.category]||_mhHint.other)+'</div>'
  +(mhBad.last_error?'<div class="k mono" style="margin-top:4px">最近错误：'+esc(String(mhBad.last_error).slice(0,200))+'</div>':'')
  +'</div>':'';
 // 登录卡（WP-26b）：后端是外部协议端时换成「外部协议端」卡片——没有 NapCat
 // 登录页可开、也没有密钥可复制，只显示地址（去查询串）、连接状态（带原因）、
 // 令牌是否已设置与「重新连接」按钮。其它后端逐字节保持原来的 NapCat 卡。
 // ncCardNap 里的换行与空格按原模板原样保留（逐字节不变铁律）。
 const isExt=!!(be&&be.current==='external_ws');
 const wsReason=(typeof d.ws_error==='string'&&_wsErrCn[d.ws_error])?_wsErrCn[d.ws_error][0]:'';
 const ncCardNap='<div class="card"><div class="k" style="font-weight:600">NapCat 登录密钥（WebUI Token）\n'
  +'  <span class="badge" style="margin-left:8px;background:var(--tint);color:var(--dim)">登录页要填的就是它</span></div>\n'
  +'  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px">\n'
  +'   <span id="nctoken" class="mono" style="font-size:15px;letter-spacing:1px">读取中…</span>\n'
  +'   <button class="act ghost" style="margin:0" onclick="ncCopy()">复制密钥</button>\n'
  +'   <button class="act" style="margin:0" onclick="ncOpenLogin()">打开登录页（免密钥）</button>\n'
  +'   <button class="act ghost" style="margin:0" onclick="ncFill()">刷新</button>\n'
  +'  </div>\n'
  +'  <div id="nchint" class="k" style="margin-top:6px">NapCat 启动后会自动生成密钥，这里直接读取；扫码登录成功后 NapCat 会更换一次密钥，点「刷新」即可</div>\n'
  +' </div>';
 const ncCardExt='<div class="card"><div class="k" style="font-weight:600">外部协议端</div>\n'
  +' <div class="kv" style="margin-top:8px">\n'
  +'  <div><span class="k">地址</span> <span class="mono">'+(esc(String((be&&be.external_url)||''))||'未设置')+'</span></div>\n'
  +((be&&be.external_preset)==='snowluma'?'  <div><span class="k">连接预设</span> SnowLuma</div>\n':'')
  +'  <div><span class="k">连接状态</span> <span class="badge '+(ws?'b-ok':'b-bad')+'">'+(ws?'已连接':('断开'+(wsReason?'（'+wsReason+'）':'')))+'</span></div>\n'
  +'  <div><span class="k">访问令牌</span> '+((be&&be.external_token_set)?'已设置':'未设置')+'</div>\n'
  +' </div>\n'
  +' <div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><button class="act ghost" style="margin:0" onclick="wsReconnect()">重新连接</button>'
  +'<span class="k">改了地址或令牌后点这里即可，无需重启机器人</span></div></div>';
 const ncCard=isExt?ncCardExt:ncCardNap;
 // 向导输入保活：本页每 10 秒整页重写 #view，会把没保存的输入清空——
 // 重写前记下三个输入框的值、焦点与光标位置，重写后回填（2026-11-25）
 const _wzKeep=['wzbot','wzowner','wzqqnt'].map(function(id){
  const el=document.getElementById(id);if(!el)return null;
  let s=-1,e=-1;
  try{if(el===document.activeElement){s=el.selectionStart;e=el.selectionEnd}}catch(_){}
  return {id:id,val:String(el.value??''),foc:el===document.activeElement,s:s,e:e};
 });
 $('#view').innerHTML=head('组件运行状态与机器人开关')+
 `${wizard}${keyWarn}${upBanner}${mhBanner}${wsBanner}${wlBanner}${visionBanner}
 <div class="card"><div class="kv">
  <div><span class="k">消息管道</span> <span class="badge ${d.ok?'b-ok':'b-bad'}">${d.ok?'运行':'停止'}</span></div>
  <div><span class="k">协议框架</span> <span class="badge" style="background:var(--tint);color:var(--dim)">${esc(BE_NAME)}${ws?' · 已连接':' · 断开'}</span></div>
  <div><span class="k">自治大脑</span> ${a&&a.ok?(a.ready===false?'<span class="badge b-warn">等待 API Key</span>':'<span class="badge b-ok">运行</span>'):'<span class="badge b-bad">停止</span>'}</div>
  <div><span class="k">机器人</span> ${esc(login.nickname||'?')} <span class="mono">(${esc(String(login.user_id||'?'))})</span></div>
 </div>
 <div style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap">
  <button class="act" onclick="powerOn()" ${booting?'disabled style="opacity:.55"':''}>${booting?'启动中…（进度见下方日志）':'启动机器人（幂等防重复）'}</button>
  <button class="act ghost" onclick="powerOff(false)">停止大脑与管道（保留登录）</button>
  <button class="act ghost danger" onclick="powerOff(true)">全部停止（含 NapCat）</button>
 </div></div>
 ${ncCard}
 ${bootCardHtml(b)}
 <div class="card"><div class="kv">
  <div><span class="k">当前模型</span> <b>${esc(a.current_model||'—')}</b></div>
  <div><span class="k">已处理</span> ${a.processed??'-'}</div>
  <div><span class="k">出错</span> ${a.errors??'-'}</div>
  <div><span class="k">暂停</span> ${a.paused?'是':'否'}</div>
 </div>
 <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap;align-items:center"><button class="act ghost" onclick="togglePause()">${a.paused?'恢复回复':'暂停回复'}</button>
 <button class="act ghost" onclick="load()">刷新</button></div>
 <div class="k" style="margin-top:8px">手动暂停 = 立即停止一切回复与主动行为，零 token 消耗（不是安静模式那种只停主动插话、@仍回——是彻底停止；恢复后不补发暂停期间的消息）</div>
 <div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line)">
  <label style="display:inline-flex;align-items:center;gap:6px"><input type="checkbox" ${c.sched_pause_enabled?'checked':''} onchange="toggleSchedPause(this.checked)"> <b>定时暂停</b></label>
  <span style="margin-left:10px" class="${c.sched_pause_enabled?'':'dimmed'}">
   <input type="time" value="${esc(c.sched_pause_start||'23:00')}" onchange="saveSchedPause('sched_pause_start',this.value)"> –
   <input type="time" value="${esc(c.sched_pause_end||'07:00')}" onchange="saveSchedPause('sched_pause_end',this.value)">
  </span>
  <div class="k" style="margin-top:4px">时段内机器人完全停止一切活动（零消耗，同手动暂停），时段结束自动恢复。支持跨午夜（如 23:00–07:00）。恢复后不补发暂停期间消息。与安静模式/分群暂停/仅私聊模式不同：这是全局一刀切。</div>
 </div></div>
 ${(qc.level==='danger')?'<div class="card" style="border:2px solid var(--err)"><div class="k" style="display:flex;gap:8px;align-items:flex-start;color:var(--err)"><b>⚠ QQ 与 NapCat 不兼容</b></div><div class="k" style="margin-top:6px">'+esc(qc.message||'')+'</div><div style="display:flex;gap:8px;margin-top:10px"><button class="act" onclick="napcatOnline()">一键重装 NapCat（自动适配新 QQ）…</button><button class="act ghost" onclick="goTab(\'settings\')">去锁定 QQ 版本</button></div></div>':''}
 <div class="card" id="qcard"><div class="k" style="font-weight:600">处理队列</div><div class="k" style="margin-top:4px">读取中…</div></div>
 ${(qc.level==='warn')?'<div class="card" style="border:1px solid var(--warn)"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b>QQ 自动更新未屏蔽</b><span style="flex:1"></span><button class="act ghost" style="margin:0" onclick="goTab(\'settings\')">去开启「锁定 QQ 版本」</button></div><div class="k" style="margin-top:4px">QQ 一旦自动升级，NapCat 可能失效、机器人起不来。建议开启锁定（可随时关）。</div></div>':''}
 ${wdCard}
 <div class="card"><div class="k">收发统计</div><div class="kv" style="margin-top:8px">
  <div>收到 ${d.stats?.received??0}</div><div>触发 ${d.stats?.triggered??0}</div>
  <div>已发 ${d.stats?.sent??0}</div><div>限流丢弃 ${d.stats?.dropped_rate??0}</div>
 </div></div>`;
 for(const w of _wzKeep){if(!w)continue;
  const el=document.getElementById(w.id);if(!el)continue;
  if(el.value!==w.val)el.value=w.val;
  if(w.foc){try{el.focus();if(w.s>=0&&w.e>=0&&el.setSelectionRange)el.setSelectionRange(w.s,w.e)}catch(_){}}}
 $('#headline').textContent=(d.ok&&a&&a.ok)?(mhBad?'⚠ 调不到模型：'+(_mhCn[mhBad.category]||_mhCn.other):'运行中'):'已停止';
 ncFill(true);
 if(!_ncTokTimer)_ncTokTimer=setInterval(()=>{if(TAB==='status')ncFill()},30000);
 if(!_queueTimer)_queueTimer=setInterval(()=>{if(TAB==='status')queuePaint()},3000);
 queuePaint();
}
let _queueTimer=null;
async function queuePaint(){
 const el=document.getElementById('qcard');if(!el)return;
 const q=await api('/api/agent-queues').catch(()=>null);
 if(!document.getElementById('qcard'))return;
 if(!q||q.ok===false){el.innerHTML='<div class="k" style="font-weight:600">处理队列</div><div class="k" style="margin-top:4px">暂时读不到（agent 未运行时会一直这样）</div>';return}
 const rows=(q.sessions||[]).map(s=>{
  const st=s.running?'<span class="badge b-ok">处理中</span>'
   :(s.queued>0?'<span class="badge" style="background:var(--tint);color:var(--dim)">排队 '+esc(String(s.queued))+'</span>'
   :'<span class="k">空闲</span>');
  return '<div class="k" style="margin-top:4px">'+esc(String(s.chat||'?'))+'：'+st
   +(s.waited>0?'，最早一条已等 '+s.waited+'s':'')
   +(s.last_dur>0?'，上次耗时 '+s.last_dur+'s':'')+'</div>';
 }).join('');
 el.innerHTML='<div class="k" style="font-weight:600">处理队列 '
  +'<span class="badge" style="background:var(--tint);color:var(--dim)">并发 '+esc(String(q.workers??'-'))+(Number(q.workers)===1?'（逐个处理）':'')+'</span> '
  +'<span class="badge" style="background:var(--tint);color:var(--dim)">正在处理 '+esc(String(q.busy??0))+'</span></div>'
  +'<div class="k" style="margin-top:4px">不同会话的消息并行处理，同一个会话内仍按先后顺序；主人的私聊有独立通道，不占并发名额。</div>'
  +(rows||'<div class="k" style="margin-top:4px">当前没有会话在排队或处理</div>');
}
let _ncTok='';
let _ncTokTimer=null;
async function ncFill(quiet){
 const t=document.getElementById('nctoken'),h=document.getElementById('nchint');
 // 卡不在页面上（外部协议端的状态页）就直接返回，连 /api/napcat-login-info
 // 也不调——它要去探 NapCat 的 6099 与本机 WS 端口，外部后端下都不适用
 if(!t||!h)return;
 const d=await api('/api/napcat-login-info').catch(()=>null);
 if(!d){t.textContent='读取失败';h.textContent='读取 NapCat 登录密钥失败，稍后点「刷新」重试';return}
 if(_ncTok&&d.token&&d.token!==_ncTok&&!quiet){
  toast('NapCat 登录密钥已变化（新密钥已显示）');
 }
 _ncTok=d.token||'';
 t.textContent=_ncTok||'未获取';
 const parts=[];
 if(!d.webui_up)parts.push('NapCat 未运行（6099 端口没开）——先点上方「启动机器人」');
 else if(d.ws_ready)parts.push('NapCat 已登录，WS 已就绪');
 else parts.push('NapCat 已启动、账号尚未登录：点「打开登录页（免密钥）」扫码或快速登录');
 if(_ncTok)parts.push('密钥来源：'+(d.source||'NapCat 配置')+'，扫码登录成功后可能更换，届时点「刷新」');
 else if(d.webui_up)parts.push('密钥还没生成：等 NapCat 启动完点「刷新」；也可在「运行日志」里找 WebUi Token 行，或看 QQNT\\config\\webui.json');
 h.textContent=parts.join(' · ');
}
async function ncCopy(){
 if(!_ncTok){toast('还没有密钥可取（NapCat 未启动或未生成）',false);return}
 try{await navigator.clipboard.writeText(_ncTok);toast('密钥已复制，粘到 NapCat 登录页即可')}
 catch(e){toast('复制失败：请手动选中密钥复制',false)}
}
async function ncOpenLogin(){
 const r=await api('/api/napcat-open-login',{method:'POST'}).catch(()=>({ok:false,error:'请求失败'}));
 if(r&&r.ok)toast(r.tokenized?'已打开登录页（已自动带上密钥，直接扫码）':'已打开登录页，把上方密钥粘进去')
 else toast((r&&(r.error||r.message))||'打开登录页失败',false);
 if(r&&r.ok)ncFill();
}
async function powerOn(){
 const r=await api('/api/power/on',{method:'POST'}).catch(()=>({started:false,note:'请求失败'}));
 if(r.started===false){toast(r.note||'启动任务已在进行中，见状态页启动日志')}
 else{toast('启动任务已开始：每一步进度在状态页实时显示')}
 load();
}
async function wizardSave(){
 const bot=String(document.getElementById('wzbot').value||'').trim();
 const owner=String(document.getElementById('wzowner').value||'').trim();
 const qqnt=String(document.getElementById('wzqqnt').value||'').trim();
 if(!bot||!/^\d{5,12}$/.test(bot)){toast('机器人 QQ 号格式不对',false);return}
 if(owner&&!/^\d{5,12}$/.test(owner)){toast('主人 QQ 号格式不对',false);return}
 const body={bot_qq:bot};
 if(owner)body.owner_qq=owner;
 if(qqnt)body.qqnt_dir=qqnt;
 const r=await saveKV('/api/app-config',body,'初始化完成！去「设置 → API Key」填 Key，然后回这里点「启动机器人」');
 if(r.ok!==false)load()}
async function napcatInstall(){
 const p=await api('/api/pick-zip',{method:'POST'}).catch(()=>({file:''}));
 const f=(p&&p.file)||'';
 if(!f){toast('未选择文件',false);return}
 if(!await dlgConfirm({title:'安装 NapCat',body:'将把「'+f.split(/[\\/\\\\]/).pop()+'」释放到 QQNT 目录（现有 NapCat 文件先自动备份）。继续？',okText:'安装',danger:true}))return
 toast('正在安装…');
 const r=await api('/api/napcat-install',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({zip:f})});
 toast(r.ok?'安装成功':'安装失败：'+(r.message||r.error||''),r.ok!==false);
 if(r.ok)load()}
let _ncdlTimer=null;
async function napcatOnline(force){
 // 单次调用：不再先探测再重发——旧版第一次调用就已启动下载，第二次
 // 撞上"任务进行中"报错退出，页面永远不显示进度（用户实测复现）
 let r=await api('/api/napcat-dl-start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({force:!!force})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.need_confirm){
  if(!await dlgConfirm({title:'已安装 NapCat',body:r.error+'<br><br>（不确定就点取消——已装好的不用动；想升级或修复安装才继续）',okText:'仍要重装',danger:true}))return;
  // 确认后重发，让后续判断与轮询基于新响应（旧响应 ok:false 是"需确认"语义不是错误）
  r=await api('/api/napcat-dl-start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({force:true})}).catch(()=>({ok:false,error:'请求失败'}));
 }
 if(r.ok===false){toast(r.error||'启动下载失败',false);return}
 toast(r.already?'下载已在进行中，显示当前进度':'已开始在线下载 NapCat Shell');
 ncdlPoll()}
function ncdlPoll(){
 if(_ncdlTimer)clearInterval(_ncdlTimer);
 _ncdlTimer=setInterval(async()=>{
  const st=await api('/api/napcat-dl-status').catch(()=>null);
  if(!st){return}
  const el=document.getElementById('ncdl-status');
  if(el)el.textContent=st.running
   ?('下载中 '+st.pct+'% · '+(st.status||'')+(st.elapsed?(' · '+st.elapsed+'s'):''))
   :(st.error?('✗ '+st.error):('✓ '+(st.status||'完成')));
  if(!st.running){clearInterval(_ncdlTimer);_ncdlTimer=null;if(!st.error)load()}
 },1500)}
async function powerOff(napcatToo){
 if(!await dlgConfirm(napcatToo
  ?{title:'停止 NapCat',body:'确认连 NapCat 一起停止？（下次启动需重新登录）',okText:'全部停止',danger:true}
  :{title:'停止机器人',body:'大脑与消息管道将停止，机器人不再响应任何消息（QQ 登录保留，可随时重新启动）。',okText:'停止',danger:true}))return;
 const r=await api('/api/power/off',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({include_napcat:!!napcatToo})});toast('已停止');load()}
async function toggleSchedPause(on){
 await saveKVLoad('/api/app-config',{sched_pause_enabled:on},on?'定时暂停已开启（时段内机器人完全停止）':'定时暂停已关闭')}
async function saveSchedPause(key,val){
 if(!val)return;
 await saveKVLoad('/api/app-config',{[key]:val},'定时暂停时间已更新（即时生效）')}
async function togglePause(){const a=await api('/api/agent-status');await api('/api/pause',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paused:!a.paused,src:'ui'})});toast('已'+(!a.paused?'暂停':'恢复'));load()}
let _runlogTimer=null,_runlogSrc='all';
const _lvlColor={ok:'var(--ok)',err:'var(--err)',warn:'var(--warn)',info:'var(--fg)',dim:'var(--dim)'};
const _srcName={daemon:'管道',agent:'大脑',boot:'启动',napcat:'NapCat'};
function runlogRows(d){
 return (d.lines||[]).slice(-250).map(l=>{
  const c=_lvlColor[l.level]||'var(--fg)';
  return '<div style="display:flex;gap:8px;padding:3px 0;border-bottom:1px solid var(--line);font-size:12px;align-items:baseline">'
   +'<span class="mono" style="flex:none;width:58px;color:var(--dim);font-size:11px">'+esc(l.ts||'--:--:--')+'</span>'
   +'<span style="flex:none;width:34px;color:var(--dim);font-size:11px">'+(_srcName[l.src]||l.src)+'</span>'
   +'<span style="flex:none;color:'+c+';font-weight:700">·</span>'
   +'<span class="mono" style="color:'+c+';word-break:break-all">'+esc(l.text)+'</span></div>';
 }).join('');
}
async function vRunlog(){
 if(_runlogSrc==='ctx')return vCtxLog();
 const d=await api('/api/runlog?src='+_runlogSrc).catch(()=>({lines:[]}));
 $('#view').innerHTML=head('机器人运行全日志：消息管道（daemon）、自治大脑（agent）、启动任务实时汇聚；NapCat 页签含 WebUi Token 与登录二维码')+
 '<div class="card">'+_runlogChips()
 +'<span class="k" style="margin:0 0 10px;display:block">3 秒自动刷新·跟随滚动</span>'
 +'<div style="max-height:calc(100vh - 210px);overflow-y:auto" id="logbox">'+(runlogRows(d)||'<div class="k" style="padding:20px 0">暂无日志</div>')+'</div></div>';
 const box=$('#logbox');if(box)box.scrollTop=box.scrollHeight;
 if(!_runlogTimer)_runlogTimer=setInterval(refreshRunlog,3000);
}
let _ctxDetail=null;
function _runlogChips(){
 const chip=(v,label)=>'<button class="badge" style="border:1px solid var(--line2);background:'+(_runlogSrc===v?'var(--nav-on)':'var(--card)')+';color:' +(_runlogSrc===v?'var(--fg-strong)':'var(--dim)')+';cursor:pointer;font-size:12px" onclick="setRunlogSrc(\''+v+'\')">'+label+'</button>';
 return '<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:10px">'
  +chip('all','全部')+chip('daemon','消息管道')+chip('agent','自治大脑')+chip('boot','启动任务')+chip('napcat','NapCat')+chip('ctx','上下文注入')
  +'<button class="act ghost" style="margin:0;margin-left:8px" onclick="logsExport()">导出诊断包…</button></div>';
}
async function vCtxLog(){
 const c=await api('/api/ctx-log').catch(()=>({ok:false,items:[]}));
 const items=(c&&c.items)||[];
 const on=(c&&c.enabled!==false);
 const rows=items.slice().reverse().map(x=>'<div style="display:flex;gap:8px;align-items:center;padding:7px 10px;border:1px solid var(--line);border-radius:8px;margin-bottom:6px;cursor:pointer" onclick="ctxDetail('+x.ts+')">'
  +'<span class="k mono" style="flex:none">'+new Date(x.ts*1000).toLocaleTimeString()+'</span>'
  +'<span class="k" style="flex:none">'+esc(x.chat||'')+'</span>'
  +'<b style="flex:none;max-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(x.sender||'')+'</b>'
  +'<span class="k" style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(x.text||'')+'</span>'
  +'<span class="badge" style="background:var(--tint);color:var(--dim);flex:none">'+(x.roles||[]).length+' 段</span>'
  +'<span class="k" style="flex:none">'+(x.persona?esc(x.persona):'')+'</span></div>').join('');
 $('#view').innerHTML=head('上下文注入日志：每条触发消息发给模型的完整上下文（system=人设/记忆/安全/工具 + 历史 + 当前消息）——排查"她为什么会这么回"')+
 '<div class="card">'+_runlogChips()
 +'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px">'
 +'<label class="k" style="display:flex;gap:5px;align-items:center"><input type="checkbox" '+(on?'checked':'')+' onchange="ctxToggle(this.checked)"> 记录注入上下文</label>'
 +'<button class="act ghost danger" style="margin:0;padding:4px 12px;font-size:12px" onclick="ctxClear()">清空全部记录</button>'
 +'<button class="act ghost" style="margin:0;padding:4px 12px;font-size:12px" onclick="vCtxLog()">刷新</button>'
 +'<span class="k" style="margin-left:auto">最近 120 条·点击任意一条看完整注入</span></div>'
 +(rows||'<div class="k" style="padding:20px 0">'+((c&&c.ok)?'暂无记录（机器人回复消息后出现）':'加载失败')+'</div>')+'</div>'
 +'<div id="ctxdetail"></div>';
}
async function ctxToggle(on){
 const r=await saveKV('/api/ctx-log-toggle',{on:on});
 if(r.ok===false)return;   // 保存失败时 saveKV 已提示，不再报「已开启/已停止」
 toast(on?'已开启记录（新消息起）':'已停止记录（已有记录保留）');
}
async function ctxClear(){
 if(!await dlgConfirm({title:'清空上下文注入记录？',body:'含人设/记忆/聊天内容，只清本机日志，不影响任何功能。',okText:'清空'}))return;
 const r=await api('/api/ctx-log-clear',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false}));
 if(!r||r.ok===false){toast('清空失败',false);return}
 toast('已清空');vCtxLog();
}
async function ctxDetail(ts){
 const r=await api('/api/ctx-log-detail?i='+ts).catch(()=>({ok:false}));
 const box=document.getElementById('ctxdetail');
 if(!box)return;
 if(!r||r.ok===false){box.innerHTML='<div class="card">记录读取失败：'+esc((r&&r.error)||'')+'</div>';return}
 const rec=r.rec||{};
 const segs=(rec.roles||[]).map((m,i)=>{
  const c=typeof m.content==='string'?m.content:JSON.stringify(m.content);
  return '<div style="margin-bottom:10px"><div style="display:flex;gap:8px;align-items:center;margin-bottom:4px">'
   +'<span class="badge" style="background:'+(m.role==='system'?'var(--btn)':'var(--tint)')+';color:'+(m.role==='system'?'var(--btn-fg)':'var(--dim)')+';flex:none">'+esc(m.role||'?')+'</span>'
   +'<span class="k" style="flex:none">'+c.length+' 字</span></div>'
   +'<textarea readonly rows="'+Math.min(18,Math.max(4,Math.ceil(c.length/90)))+'" style="width:100%;font-size:12px;font-family:monospace;resize:vertical;white-space:pre-wrap">'+esc(c)+'</textarea></div>';
 }).join('');
 box.innerHTML='<div class="card"><div class="k" style="margin-bottom:8px"><b>完整注入</b> · '+new Date(rec.ts*1000).toLocaleString()+' · '+esc(rec.chat||'')+' · '+esc(rec.sender||'')+'：'+esc(rec.text||'')+'</div>'+segs+'</div>';
 box.scrollIntoView({behavior:'smooth'});
}
async function logsExport(){
 const d=await api('/api/pick-dir',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'选择日志导出位置'})}).catch(()=>({dir:''}));
 const dir=(d&&d.dir)||'';
 if(!dir){toast('已取消（未选导出位置）',false);return}
 toast('正在打包…');
 const r=await api('/api/logs-export',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dir})}).catch(()=>({ok:false}));
 if(r.ok===false){toast('导出失败',false);return}
 toast('已导出：'+r.path+'（日志+配置，密钥已掩码；可直接发给开发者排查）');
}
async function refreshRunlog(){
 if(TAB!=='runlog'){if(_runlogTimer){clearInterval(_runlogTimer);_runlogTimer=null}return}
 try{
  const d=await api('/api/runlog?src='+_runlogSrc);
  const box=$('#logbox');if(!box)return;
  const stick=box.scrollTop+box.clientHeight>=box.scrollHeight-40;
  box.innerHTML=runlogRows(d)||'<div class="k" style="padding:20px 0">暂无日志</div>';
  if(stick)box.scrollTop=box.scrollHeight;
 }catch(e){}
}
function setRunlogSrc(v){_runlogSrc=v;vRunlog()}
async function vModels(){
 const [c,a,u,tl,rv,kl]=await Promise.all([
  api('/api/config').catch(()=>({models:[],thinking:{}})),
  api('/api/agent-status').catch(()=>({ok:false})),
  api('/api/usage').catch(()=>({})),
  api('/api/token-limit').catch(()=>({})),
  api('/api/reply-config').catch(()=>({})),
  api('/api/keys').catch(()=>({keys:[]})),
 ]);
 const keysL=kl.keys||[];
 const th=c.thinking||{};
 const dft=th._default||{enabled:true,level:'high'};
 const thKey=(m)=>{const e=th[m];if(!e)return '';return e.enabled?e.level:'off'};
 const thOpt=(v)=>{const map={'':'跟随默认','off':'关闭思考','high':'思考·高','low':'思考·低'};
  return Object.keys(map).map(k=>'<option value="'+k+'"'+(v===k?' selected':'')+'>'+map[k]+'</option>').join('')};
 const entries=(c.models||[]).map(x=>{const base=typeof x==='string'?{model:x,key:'',ctx:'',maxout:'',pricein:'',priceout:''}:{model:String(x.model||''),key:String(x.key||''),ctx:x.ctx||'',maxout:x.max_out||'',pricein:(x.price_in||''),priceout:(x.price_out||'')};
  base.think=thKey(base.model);return base});
 window._mEntries=entries;window._mKeys=keysL;window._mThink=th;
 const keyLabel=e=>{if(!e.key)return '主Key';const k=keysL.find(x=>x.id===e.key);return k?(k.primary?'★':'')+esc(k.label||k.id):'（Key已删）'};
 const thName={'':'默认','off':'不思考','high':'思考·高','low':'思考·低'};
 const rows=entries.map((e,i)=>{const v=thKey(e.model);const ck=(e.key||'main')+':'+e.model;
  const cd=a.cooldowns&&a.cooldowns[ck]>0;const pinned=a.pinned===ck;
  // 「当前」按条目（冷却键 kid:model）判：两条同名模型（不同套餐/Key）不再
  // 双双亮起；老版本 agent 没有 current_entry 时退回按模型名
  const isCur=a.current_entry?String(a.current_entry)===ck:(a.current_model===e.model);
  return `<div class="row ${cd&&!pinned?'cool':''}"><span class="no">${i+1}.</span>
  <b style="flex:0 0 auto;max-width:46%;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(e.model)}</b>
  <span class="k mono" style="flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:right">${esc(keyLabel(e))}${e.ctx?' · '+esc(e.ctx)+'k':''}${e.maxout?' · out '+esc(e.maxout):''} · ${thName[v]||'默认'}</span>
  <span class="mono" style="flex:0 0 auto;color:var(--ok,#16a34a)">${pinned?'已锁定':(cd?'冷却'+a.cooldowns[ck]+'s':(isCur?'当前':''))}</span>
  <button class="act ghost" onclick="pinModel(${i},${pinned?1:0})">${pinned?'取消锁定':'立即使用'}</button>
  <button class="act ghost" onclick="mv(${i},-1)">↑</button><button class="act ghost" onclick="mv(${i},1)">↓</button>
  <button class="act ghost" onclick="editModel(${i})">编辑</button>
  <button class="act ghost" onclick="del(${i})">✕</button></div>`}).join('');
 const stat=(label,v,calls)=>`<div class="card" style="flex:1;min-width:150px"><div class="k">${label}</div>
  <div style="font-size:22px;font-weight:500;margin-top:4px" class="tabular-nums">${(v||0).toLocaleString()} <span style="font-size:12px;color:var(--dim)">tokens</span></div>
  <div class="k mono" style="margin-top:2px">${calls||0} 次调用</div></div>`;
 const hasPrice=!!(u.prices&&Object.keys(u.prices).length);
 const mrow=(u.by_model||[]).map(x=>`<tr><td>${esc(x.model)}</td><td class="tabular-nums">${x.calls}</td>
  <td class="tabular-nums">${x.prompt.toLocaleString()}</td><td class="tabular-nums">${x.completion.toLocaleString()}</td>
  <td class="tabular-nums"><b>${x.total.toLocaleString()}</b></td>
  ${hasPrice?`<td class="tabular-nums">${x.cost!=null?x.cost:'—'}</td>`:''}
  <td class="mono">${esc(x.last)}</td></tr>`).join('');
 $('#view').innerHTML=head('模型降级链、思考模式与 token 用量统计')+saveHint(_SAVE_HINT)+
 ` <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px">
  ${stat('总量',u.total_tokens,u.total_calls)}${stat('近30天',u.d30_tokens,u.d30_calls)}
  ${stat('近7天',u.d7_tokens,u.d7_calls)}${stat('今日',u.today_tokens,u.today_calls)}
 </div>
 <div class="card"><div class="k">调用趋势
  <span style="margin-left:8px">
   <button class="act ghost" id="tr_d30" onclick="setTrendRange('d30')">近30天</button>
   <button class="act ghost" id="tr_d7" onclick="setTrendRange('d7')">近7天</button>
   <button class="act ghost" id="tr_today" onclick="setTrendRange('today')">当日</button>
  </span></div>
  <div id="trend" style="margin-top:8px"></div></div>
 <div class="card"><div class="k">按模型用量（输入/输出/总量，单位 token）</div>
 <table style="margin-top:8px"><tr><th>模型</th><th>调用</th><th>输入</th><th>输出</th><th>总量</th>${hasPrice?'<th>约花费</th>':''}<th>最近使用</th></tr>
 ${mrow||'<tr><td colspan=7 class="k">暂无调用记录</td></tr>'}</table>
 ${hasPrice?'<div class="k" style="margin-top:6px">约花费按你在模型编辑里填的单价（每百万 token）估算；没填单价的模型算不出来，显示 —。只用来显示，不会替你改路由或模型链。</div>':''}</div>
 <div class="card"><div class="k">按用途用量
  <span style="margin-left:8px">
   <button class="act ghost" id="pp_d30" onclick="setPurposeRange('d30')">近30天</button>
   <button class="act ghost" id="pp_d7" onclick="setPurposeRange('d7')">近7天</button>
   <button class="act ghost" id="pp_today" onclick="setPurposeRange('today')">当日</button>
  </span></div>
 <table style="margin-top:8px"><tr><th>用途</th><th>调用</th><th>输入</th><th>输出</th><th>总量</th><th>次数占比</th><th>token占比</th>${hasPrice?'<th>约花费</th><th title="按你填的单价估算，token 数按当前用途的用量">换用别的模型大约省多少</th>':''}</tr>
 <tbody id="pu-body"><tr><td colspan=9 class="k">读取中…</td></tr></tbody></table>
 <div class="k" style="margin-top:6px">按用途统计的是机器人调用模型的次数与 token，不是消息数；没归到用途的调用（旧记录、不认识的值）都算「未标注」。</div>
 ${hasPrice?'<div class="k" style="margin-top:4px">「大约省多少」＝当前花费 − 有价其它模型里最便宜那个的假设花费（按你填的单价估算，token 数按当前用途的用量；跟随主链的用途按它实际落到的模型算）。只显示，不会替你改路由或模型链。</div>':''}</div>
 <div class="card"><div class="k">视觉模型覆盖（一般留空即可：主模型链的 glm-5.3-flash 等新模型原生支持看图；仅当需要指定专用视觉模型如 glm-4.5v 时填写；改完回车或点别处自动保存）</div>
  <div style="display:flex;gap:8px;margin-top:8px"><input id="vmodel" value="${esc(c.vision_model||'')}" style="flex:1;max-width:360px" placeholder="留空=用模型链直接看图" onchange="saveVisionModel()"></div></div>
 <div class="card"><div class="k">思考模式（开思考回答更深入，但 token 消耗显著增加；开思考时自动放大回复长度上限，防止思考把答案挤掉；改动即时生效）</div>
  <div style="display:flex;gap:14px;margin-top:10px;flex-wrap:wrap;align-items:center">
   <label>默认思考：
    <select id="thdef" class="mini" onchange="saveThinking()">
     <option value="high" ${dft.enabled&&dft.level==='high'?'selected':''}>开启·最高等级</option>
     <option value="low" ${dft.enabled&&dft.level==='low'?'selected':''}>开启·低等级</option>
     <option value="off" ${!dft.enabled?'selected':''}>关闭</option>
    </select></label>
   <label class="master" style="margin-top:8px"><input type="checkbox" id="thauto" ${th._auto?'checked':''} onchange="saveThinking()">
    <span><b>自动思考</b><div class="k" style="margin-top:2px">按消息难度自动决定：简单寒暄不思考秒回；长文/推理/技术难题开最高思考；开启后忽略逐模型设置</div></span></label>
  </div>
  <div class="k" style="margin-top:6px">逐模型覆盖：点模型行「编辑」在弹窗中单独设置（默认=跟随上面的默认思考）。</div></div>
 <div class="card"><div class="k">模型降级链：从上往下逐个尝试，某个模型限流/失效会自动冷却并切到下一个。</div>
 <div class="k" style="margin-top:4px">点「编辑」改模型名 / API Key / 上下文档位 / 思考模式。「立即使用」= 无视冷却强制切到该模型（自动切换切错了、或模型已恢复但还在冷却时用）；它再次失败或被移出链会自动解锁。</div>
 <div class="k" style="margin-top:4px">想把某一类活固定用链里的某个模型（回复/该不该接话/判定/记忆），到「设置 → 模型与消耗 → 按用途选模型」里选；默认全部跟随本链。</div>
 <div class="chain" style="margin-top:10px">${rows||'<i class="k">空</i>'}</div>
 <div style="margin-top:10px;display:flex;gap:8px"><button class="act" onclick="editModel(-1)">＋ 添加模型</button></div></div>
 <div class="card"><div class="k" style="display:flex;gap:10px;align-items:center;margin-bottom:8px">限额管理
  <span id="tlimit-badge"></span></div>
  <div class="k">防止机器人用量过大挤占同套餐其他业务：窗口内 token 消耗达到上限后，机器人停止一切响应（主人私聊遥控指令除外），窗口滚动后自动恢复</div>
  <div style="display:flex;gap:14px;margin-top:10px;flex-wrap:wrap;align-items:center">
   <label><input type="checkbox" ${rv.token_limit_enabled?'checked':''} onchange="saveLimit('token_limit_enabled',this.checked?1:0)"> 启用 token 限额</label>
   <label>每 <input id="tlhours" type="number" min="1" max="24" value="${rv.token_limit_hours||1}" style="width:56px" onchange="saveLimitHours()"> 小时最多消耗</label>
   <input id="tlmax" type="number" min="1000" step="1000" value="${rv.token_limit_max||100000}" style="width:110px" onchange="saveLimitMax()"> tokens
   <span class="k" id="tlimit-usage"></span>
  </div>
  <div class="k" style="margin-top:8px">参考（本机实测）：普通群聊回复约 0.15万–0.3万 tokens/条（含上下文与人设）；长文/开思考约 0.5万–1万/条；看图另加约 0.1万–0.2万。例如每小时 30 万 ≈ 100–200 条普通回复。窗口 1–24 小时可调。</div></div>`;
 _usageCache=u;renderTrend();renderPurposes();
 if(tl&&tl.ok!==false)renderLimitUsage(tl);
}
// ---- 按用途用量表（PP-2）：三档切换，行序＝接口词表序；约花费/省多少
// 只在用户填了模型单价时出现（接口不给字段＝不留空壳）。
let _pRange='d30';
function setPurposeRange(r){_pRange=r;if(_usageCache)renderPurposes()}
function renderPurposes(){
 const u=_usageCache;if(!u)return;
 const hasPrice=!!(u.prices&&Object.keys(u.prices).length);
 const rows=(u.by_purpose_ranges&&u.by_purpose_ranges[_pRange])||u.by_purpose||[];
 const body=rows.map(x=>'<tr><td>'+esc(x.name)+'</td><td class="tabular-nums">'+x.calls+'</td>'
  +'<td class="tabular-nums">'+x.prompt.toLocaleString()+'</td><td class="tabular-nums">'+x.completion.toLocaleString()+'</td>'
  +'<td class="tabular-nums"><b>'+x.total.toLocaleString()+'</b></td>'
  +'<td class="tabular-nums">'+(x.call_ratio*100).toFixed(1)+'%</td>'
  +'<td class="tabular-nums">'+(x.token_ratio*100).toFixed(1)+'%</td>'
  +(hasPrice?'<td class="tabular-nums">'+(x.cost!=null?x.cost:'—')+'</td>'
   +'<td class="tabular-nums" title="按你填的单价估算，token 数按当前用途的用量">'+(x.save!=null?(x.save+'（假设换 '+esc(x.save_model)+'）'):'—')+'</td>':'')
  +'</tr>').join('');
 const el=document.getElementById('pu-body');
 if(el)el.innerHTML=body||'<tr><td colspan=9 class="k">暂无调用记录</td></tr>';
 ['d30','d7','today'].forEach(id=>{const b=document.getElementById('pp_'+id);if(b)b.style.borderColor=(id===_pRange)?'var(--acc)':'transparent'});
}
function getEntries(){return window._mEntries||[]}
function getChain(){return chainOf(getEntries())}
async function saveModels(){await saveKV('/api/config',{models:getChain()},'模型链已保存（agent 已热加载）')}
async function saveThinking(){
 const th={};
 const dv=$('#thdef')?$('#thdef').value:'high';
 th._default=dv==='off'?{enabled:false,level:'high'}:{enabled:true,level:dv};
 if($('#thauto'))th._auto=$('#thauto').checked;
 (window._mEntries||[]).forEach(e=>{
  if(e.think)th[e.model]=e.think==='off'?{enabled:false,level:'high'}:{enabled:true,level:e.think};
 });
 await saveKV('/api/config',{thinking:th},'思考设置已保存（已生效）')}
async function saveVisionModel(){await saveKV('/api/config',{vision_model:$('#vmodel').value.trim()},'视觉模型已保存（即时生效）')}
async function saveLeanCtx(on){await saveKV('/api/reply-config',{lean_ctx_enabled:on},on?'精简上下文已开启（平均省 30%~45% 消耗）':'已切换全量上下文（消耗约 +50%~80%，表现最佳）')}
async function pickBackupDir(){
 const r=await api('/api/pick-dir',{method:'POST'});
 if(r.ok&&r.dir){$('#bkdir').value=r.dir;await saveNight('backup_dir',r.dir)}}
let _backupBusy=false;   // 页面内防连点（服务端另有一道：同一时刻只跑一份备份）
async function backupNow(){
 // 照同步表情库的做法接进度卡（U-3b）：POST 立即回 {task:id}，卡片轮询到
 // 结束；失败在卡上如实显示那句 error，成功提示文件数
 if(_backupBusy){toast('备份正在进行中',false);return}
 _backupBusy=true;
 let r=null;
 try{r=await runTask('数据备份','/api/backup-now')}
 finally{_backupBusy=false}
 if(!r)return;
 if(r.ok===false){toast(r.error||'备份没有开始',false);return}
 toast('备份完成：'+(r.files??'?')+' 个文件（目录见运行日志）')}
// ---- 备份范围勾选（重要类取消弹强提醒）----
const BK_GROUPS=[
 {group:'persona',label:'人设与风格',critical:true,desc:'人设合集（含风格卡）+分对象路由+通用风格卡+自进化观察——机器人的性格本体，重建成本最高'},
 {group:'memory',label:'长期记忆',critical:true,desc:'对群友/好友的记忆——纯积累型数据，丢了无法再生'},
 {group:'config',label:'行为与开关配置',critical:false,desc:'回复模式/白名单/模型链/应用设置——丢了可手动重配'},
 {group:'voice',label:'语音音色',critical:false,desc:'克隆音色（索引+音频本体）+微调模型索引——微调模型文件太大只备索引'},
 {group:'plugins',label:'插件与导入数据',critical:false,desc:'插件启停与设置、各插件数据（热点历史/风格学习样本）、聊天导入库——丢了插件数据清零'},
 {group:'misc',label:'表情/成员画像/日报',critical:false,desc:'表情索引（图片本体不备）/成员画像/每日复盘日报/定时任务——丢了影响小或可再生'}];
async function bkGroupsRender(){
 const box=document.getElementById('bk-groups');
 if(!box)return;
 const a=await api('/api/app-config').catch(()=>({}));
 const excl=a.backup_excluded||[];
 box.innerHTML=BK_GROUPS.map(g=>'<label class="master" style="margin:4px 0"><input type="checkbox" data-bg="'+g.group+'" '+(excl.indexOf(g.group)<0?'checked':'')+' onchange="bkGroupToggle(this,\''+g.group+'\','+(g.critical?'true':'false')+')">'
  +' <span><b>'+g.label+'</b>'+(g.critical?'<span class="badge" style="background:#fff4e0;color:#b25e09;margin-left:6px">重要</span>':'')
  +'<div class="k" style="margin-top:2px">'+g.desc+'</div></span></label>').join('');
}
async function bkGroupToggle(el,group,critical){
 const a=await api('/api/app-config').catch(()=>({backup_excluded:[]}));
 let excl=a.backup_excluded||[];
 if(!el.checked){
  if(critical){
   const g=BK_GROUPS.find(x=>x.group===group);
   if(!await dlgConfirm({title:'⚠ 确认不备份「'+g.label+'」？',body:g.desc+'。\n\n这类数据是'+(group==='persona'?'机器人的性格本体（人设+风格长期积累）':'纯积累型记忆，无法再生')+'——一旦损坏/误删将无法恢复，强烈建议保持备份。\n\n确定要排除它吗？',okText:'仍然不备份',danger:true})) {el.checked=true;return}
  }
  if(excl.indexOf(group)<0)excl.push(group);
 }else{
  excl=excl.filter(x=>x!==group);
 }
 await saveKV('/api/app-config',{backup_excluded:excl},el.checked?'已恢复备份「'+BK_GROUPS.find(x=>x.group===group).label+'」':'已排除「'+BK_GROUPS.find(x=>x.group===group).label+'」——今后备份不再包含它');
}
async function restorePicker(){
 const d=await api('/api/backups').catch(()=>({backups:[]}));
 const list=d.backups||[];
 if(!list.length){toast('备份目录中没有可用的备份',false);return}
 const m=document.createElement('div');m.className='dlg-mask';
 const rows=list.map((b,i)=>'<label style="display:block;margin:6px 0"><input type="radio" name="rbsel" value="'+esc(b.name)+'"'+(i===0?' checked':'')+'> '+esc(b.name)+'（'+b.files+' 个文件 · '+new Date(b.mtime*1000).toLocaleString()+'）</label>').join('');
 m.innerHTML='<div class="dlg" role="dialog" style="max-width:420px;max-height:80vh;overflow-y:auto"><h3>从备份恢复</h3>'
  +'<div class="dlg-body">选择一个备份，恢复会<b style="color:var(--err)">覆盖当前全部人设/记忆/配置/表情包索引等数据</b>（密钥不受影响）；端口、目录这类本机设置保持现在的。目录：'+esc(d.root||'')+'</div>'
  +'<div style="margin-top:10px">'+rows+'</div>'
  +'<div class="dlg-btns"><button class="act ghost">取消</button><button class="act dlg-danger">恢复此备份</button></div></div>';
 document.body.appendChild(m);
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onclick=ev=>{if(ev.target===m)close()};
 m.onkeydown=ev=>{if(ev.key==='Escape')close()};
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  const sel=(m.querySelector('input[name=rbsel]:checked')||{}).value;
  close();
  if(!sel)return;
  if(!await dlgConfirm({title:'确认恢复备份',body:'将用备份「'+sel+'」覆盖当前全部数据（人设、记忆、配置、表情包索引等）；端口、目录这类本机设置保持现在的。此操作不可撤销，确定继续？',okText:'覆盖并恢复',danger:true}))return;
  toast('正在恢复…');
  const r=await api('/api/backup-restore',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:sel})});
  if(r.ok===false){toast('恢复失败: '+(r.error||''),false);return}
  // 端口、目录这类本机设置没有跟着备份还原时多提一句（同机恢复、值都相同就不提）；
  // 有文件没能恢复时必须说出来并多留一会儿（原先只报恢复成功的个数，失败的那些一声不吭）
  const nk=(r.kept_host_keys||[]).length;
  const nf=(r.failed||[]).length;
  toast('已恢复 '+r.count+' 个文件（配置已即时生效；建议重启 agent 确认）'+(nk?'；其中 '+nk+' 项本机设置（端口、目录这些）保持本机现值，没有用备份里的':'')+(nf?'；有 '+nf+' 个文件没能恢复：'+(r.failed||[]).slice(0,5).join('、')+(nf>5?' 等':''):''),!nf,nf?8000:2600);
  load()}}
async function toggleDevCtrl(on){
 const box=document.getElementById('devon');
 if(on&&!await dlgConfirm({title:'开启设备操控',body:'⚠ 这是一项高危功能：开启后主人可以从 QQ 远程搜索、读取、发送你电脑上的文件。' + String.fromCharCode(10) + String.fromCharCode(10) + '已内置保护：仅主人可用、结果只发私聊、系统目录+你的保护目录不可触达、默认需动态授权码。' + String.fromCharCode(10) + String.fromCharCode(10) + '确定开启？',okText:'确认开启（我已了解风险）',danger:true})){
  if(box)box.checked=false;  // 取消：回滚勾选状态
  return;
 }
 const r=await saveKV('/api/app-config',{device_ctrl_enabled:on},on?'设备操控已开启':'设备操控已关闭');
 if(r.ok===false){if(box)box.checked=!on;return}  // 保存失败：回滚
 load()}

async function saveNight(key,val){
 const msg={review_time:'复盘时间',backup_enabled:'自动备份',backup_time:'备份时间',backup_dir:'备份目录'}[key]+'已更新（次日生效）';
 const r=await saveKV('/api/app-config',{[key]:key==='backup_dir'?String(val).trim():val},msg);
 if(r.ok!==false)load()}
let _trendRange='d30',_usageCache=null;
function setTrendRange(r){_trendRange=r;if(_usageCache){renderTrend()}}
function renderTrend(){
 const u=_usageCache;if(!u)return;
 let series;
 if(_trendRange==='today'){series=(u.hourly||[]).map(x=>({label:x.label,tokens:x.tokens}));}
 else{const n=_trendRange==='d7'?7:30;series=(u.daily||[]).slice(-n).map(x=>({label:x.date.slice(5),tokens:x.tokens}));}
 drawTrend(series);
 ['d30','d7','today'].forEach(id=>{const b=document.getElementById('tr_'+id);if(b)b.style.borderColor=(id===_trendRange)?'var(--acc)':'transparent'});
}
function drawTrend(series){
 const el=document.getElementById('trend');if(!el||!series.length)return;
 const W=el.clientWidth||900,H=170,P=30;
 const vals=series.map(d=>d.tokens);const max=Math.max(10,...vals);
 const step=(W-P*2)/Math.max(1,series.length-1);
 const pts=vals.map((v,i)=>[P+i*step,H-24-(v/max)*(H-52)]);
 const path=pts.map((p,i)=>(i?'L':'M')+p[0].toFixed(1)+' '+p[1].toFixed(1)).join(' ');
 const area=path+' L '+(P+(series.length-1)*step).toFixed(1)+' '+(H-24)+' L '+P+' '+(H-24)+' Z';
 const grid=[0,0.5,1].map(f=>'<line x1="'+P+'" y1="'+(H-24-f*(H-52)).toFixed(1)+'" x2="'+(W-P)+'" y2="'+(H-24-f*(H-52)).toFixed(1)+'" stroke="var(--border)" stroke-width="1"/>').join('');
 const labels=[0,0.5,1].map(f=>'<text x="'+(P-6)+'" y="'+(H-20-f*(H-52)).toFixed(1)+'" fill="var(--dim)" font-size="10" text-anchor="end">'+Math.round(max*f).toLocaleString()+'</text>').join('');
 const xi=[0,Math.floor(series.length/2),series.length-1].filter((v,i,a)=>a.indexOf(v)===i);
 const xticks=xi.map(i=>'<text x="'+(P+i*step).toFixed(1)+'" y="'+(H-8)+'" fill="var(--dim)" font-size="10" text-anchor="middle">'+(series[i]?series[i].label:'')+'</text>').join('');
 const dots=pts.map(p=>'<circle cx="'+p[0].toFixed(1)+'" cy="'+p[1].toFixed(1)+'" r="2.5" fill="var(--acc)"/>').join('');
 el.innerHTML='<svg viewBox="0 0 '+W+' '+H+'" style="width:100%;height:'+H+'px" role="img" aria-label="token调用趋势">'+grid+labels+xticks+
  '<path d="'+area+'" fill="var(--acc)" opacity="0.12"/><path d="'+path+'" fill="none" stroke="var(--acc)" stroke-width="2"/>'+dots+'</svg>';
}
function mv(i,d){const e=window._mEntries||[];const j=i+d;if(j<0||j>=e.length)return;[e[i],e[j]]=[e[j],e[i]];postChainReorder()}
async function postChainReorder(){await saveKVLoad('/api/config',{models:chainOf(window._mEntries||[])},'模型链已更新（agent 已热加载）')}
async function del(i){const e=window._mEntries||[];const m=e[i]&&e[i].model;
 if(!await dlgConfirm({title:'移除模型',body:'从降级链移除「'+(m||'')+'」？（链中剩余模型仍正常工作，可随时重新添加）',okText:'移除',danger:true}))return;
 e.splice(i,1);postChainReorder()}
async function pinModel(i,un){
 const e=(window._mEntries||[])[i];if(!e)return;
 const r=await api('/api/pin-model',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify(un?{clear:true}:{kid:e.key||'main',model:e.model})}).catch(()=>null);
 if(!r||r.ok===false){toast((r&&r.error)||'操作失败（agent 未运行？）',false);return}
 toast(un?'已取消锁定，恢复自动切换':'已切换：下一条消息起使用 '+e.model+'（无视冷却）');
 load()}
function chainOf(entries){return entries.map(e=>(e.key||e.ctx||e.maxout||e.pricein||e.priceout)?{model:e.model,...(e.key?{key:e.key}:{}),...(e.ctx?{ctx:e.ctx}:{}),...(e.maxout?{max_out:e.maxout}:{}),...(e.pricein?{price_in:e.pricein}:{}),...(e.priceout?{price_out:e.priceout}:{})}:e.model)}
async function editModel(i){
 const creating=i<0;const e=creating?{model:'',key:'',ctx:'',think:'',maxout:'',pricein:'',priceout:''}:Object.assign({},window._mEntries[i]);
 const keysL=window._mKeys||[];
 const keyOpts='<option value=""'+(!e.key?' selected':'')+'>主 Key（未指定条目默认用）</option>'
  +keysL.map(k=>`<option value="${esc(k.id)}"${e.key===k.id?' selected':''}>${k.primary?'★ ':''}${esc(k.label||k.id)}（${esc(k.provider_label||'未设置供应商')}）</option>`).join('');
 const thOpts=['','off','high','low'].map(v=>'<option value="'+v+'"'+((e.think||'')===v?' selected':'')+'>'+({'' :'跟随默认','off':'关闭思考','high':'思考·高','low':'思考·低'})[v]+'</option>').join('');
 const row=(label,inner,hint)=>'<div style="margin-top:10px"><div class="k" style="margin-bottom:4px">'+label+'</div>'+inner+(hint?'<div class="k" style="margin-top:3px">'+hint+'</div>':'')+'</div>';
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog" style="max-width:440px;max-height:86vh;overflow-y:auto"><h3>'+(creating?'添加模型':'编辑模型')+'</h3>'
  +row('模型名','<input id="em_model" value="'+esc(e.model)+'" placeholder="如 glm-5.3-flash" style="width:100%">')
  +row('API Key','<select id="em_key" class="mini" style="width:100%">'+keyOpts+'</select>','该条目用哪个 Key 调用（模型名需与 Key 的供应商匹配；生图/联网固定用智谱 Key）')
  +row('上下文档位（千 token）','<input id="em_ctx" type="number" min="4" max="128" value="'+(e.ctx||'')+'" placeholder="按模型默认（flash 系 128）" style="width:100%">','控制注入的对话历史与记忆规模；人设/风格/安全规则永不裁剪')
  +row('思考模式','<select id="em_th" class="mini" style="width:100%">'+thOpts+'</select>')
  +row('最大输出（tokens）','<input id="em_maxout" type="number" min="600" max="32768" step="256" value="'+(e.maxout||'')+'" placeholder="默认（按思考档 600–4096）" style="width:100%">','单次回复的输出上限（建议 600 以上；设太小会截断回复、丢失回复末尾的记忆标记）')
  +row('输入单价（每百万 token）','<input id="em_pricein" type="number" min="0" step="0.1" value="'+(e.pricein||'')+'" placeholder="留空＝不知道，不算钱" style="width:100%">','可选。只在用量页算「约花费 / 换模型大约省多少」用，单位随你的账单；机器人不读它、行为不变')
  +row('输出单价（每百万 token）','<input id="em_priceout" type="number" min="0" step="0.1" value="'+(e.priceout||'')+'" placeholder="留空＝不知道，不算钱" style="width:100%">','可选。同上；至少给一个模型填了单价，用量页才会出现花费估算列')
  +'<div class="dlg-btns"><button class="act ghost">取消</button><button class="act">'+(creating?'添加':'保存')+'</button></div></div>';
 document.body.appendChild(m);
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onclick=ev=>{if(ev.target===m)close()};
 m.onkeydown=ev=>{if(ev.key==='Escape')close()};
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  const model=document.getElementById('em_model').value.trim().toLowerCase();
  const key=document.getElementById('em_key').value;
  const ctx=parseInt(document.getElementById('em_ctx').value)||0;
  const th=document.getElementById('em_th').value;
  const mo=parseInt(document.getElementById('em_maxout').value)||0;
  const pin=parseFloat(document.getElementById('em_pricein').value)||0;
  const pout=parseFloat(document.getElementById('em_priceout').value)||0;
  if(!model){toast('模型名不能为空',false);return}
  close();
  const ent={model,key,ctx:ctx?Math.max(4,Math.min(128,ctx)):'',think:th,maxout:mo?Math.max(256,Math.min(32768,mo)):'',
   pricein:pin>0?pin:'',priceout:pout>0?pout:''};
  if(creating){(window._mEntries=window._mEntries||[]).push(ent)}
  else{window._mEntries[i]=ent}
  const think=Object.assign({},window._mThink||{});
  if(th)think[model]=th==='off'?{enabled:false,level:'high'}:{enabled:true,level:th};
  else delete think[model];
  window._mThink=think;
  const r=await saveKV('/api/config',{models:chainOf(window._mEntries),thinking:think},(creating?'已添加 ':'已保存 ')+model+'（agent 已热加载）');
  load()}}
const _REACT_TABLE=[["129","👍 赞"],["4","😏 得意"],["2","😊 可爱"],["5","😭 流泪"],["8","😴 睡"],["63","🍉 吃瓜"],["74","🐶 狗头"]];
async function saveReaction(){
 const on=document.getElementById('rcton');
 const boxes=[...document.querySelectorAll('#rctemojis input[type=checkbox]')];
 const ems=boxes.filter(b=>b.checked).map(b=>b.value);
 if(on&&on.checked&&!ems.length){toast('至少保留 1 个表情（或直接关掉总开关）',false);load();return}
 const body={reaction_enabled:!!(on&&on.checked)};
 if(ems.length)body.reaction_emojis=ems;
 const r=await saveKV('/api/reply-config',body,'表情回应设置已保存（即时生效）');
 if(r.ok!==false)load();
}
async function vGroups(){
 const [g,c,gm,rv,gnr]=await Promise.all([
  api('/api/groups').catch(()=>({})),
  api('/api/reply-config').catch(()=>({})),
  api('/api/group-modes').catch(()=>({modes:{}})),
  api('/api/reply-config').catch(()=>({})),
  api('/api/group-names').catch(()=>({names:{}})),
 ]);
 _gmModes=gm.modes||{};_gmGlobal=c;rvState=rv;
 const gn=(gnr&&gnr.names)||{};
 const gname=x=>gn[String(x)]||'';
 const _ovs=Object.entries(_gmModes||{}).filter(([k,v])=>v&&
  ('proactive' in v||'proactive_probability' in v||'proactive_min_interval_sec' in v));
 const _ovLine=_ovs.length?`<div class="k" style="margin-top:6px">⚠ 以下群的分群主动设置优先于全局：${
  _ovs.map(([k,v])=>esc(gname(k)||k)+(v.proactive===false?'（主动已停用）':'')).join('、')}。全局调了没反应时先看这里。</div>`:'';
 const on=g.enabled!==false, allOn=!!g.allow_all, m=c.reply_mode||'standard';
 // daemon 实际生效状态一行说明（wl_state 来自 /status 同一条 proxy 路径；
 // 空 = daemon 没跑或版本旧，不显示）。wl_groups/wl_allow_all 是 daemon 可选
 // 容错字段：有就显示真实数量，没有就只说状态。
 const _wls=String(g.wl_state||''), _wle=String(g.wl_error||'');
 const _wlG=Array.isArray(g.wl_groups)?g.wl_groups.map(String):null;
 const _wlAll=(typeof g.wl_allow_all==='boolean')?g.wl_allow_all:null;
 let wlLine='';
 if(_wls==='default_all')wlLine='还没有群名单配置，机器人当前在所有群生效';
 else if(_wls==='default_groups')wlLine='还没有群名单配置，当前只在启动时指定的'+(_wlG?(' '+_wlG.length+' 个'):'')+'群生效';
 else if(_wls==='stale')wlLine='群名单文件读取失败，正在沿用上一份正常的配置'
  +((_wlAll!==null||_wlG)?('，当前实际生效：'+(_wlAll===true?'所有群':(_wlG?_wlG.length+' 个群':'白名单群'))):'')
  +(_wle?('：'+_wle):'');
 else if(_wls==='broken')wlLine='群名单文件读取失败，且没有可用的旧配置，机器人当前不在任何群生效'+(_wle?('：'+_wle):'');
 else if(_wls==='disabled')wlLine='群名单总开关已关闭，机器人不在任何群生效';
 else if(_wls==='file'&&!allOn&&!(g.groups||[]).length)wlLine='名单是空的：机器人不会在任何群生效';
 const _wlBad=(_wls==='stale'||_wls==='broken'||_wls==='disabled');
 const wlCardLine=wlLine?'<div class="k" style="margin:0 0 10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
  +'<span class="badge '+(_wlBad?'b-bad':'')+'" style="'+(_wlBad?'':'background:var(--tint);color:var(--dim)')+'">'+(_wlBad?'群名单':'当前生效')+'</span>'
  +'<span>'+esc(wlLine)+'</span></div>':'';
 const rows=(g.groups||[]).map((x,i)=>{
  const ov=_gmModes[x]||{};
  const cur=ov.paused?'paused':(ov.reply_mode||'');
  const opt=(v,t)=>`<option value="${v}"${cur===v?' selected':''}>${t}</option>`;
  const pcur=ov.paused?'x':(ov.proactive===true?'on':(ov.proactive===false?'off':''));
  const opt2=(v,t)=>`<option value="${v}"${pcur===v?' selected':''}>${t}</option>`;
  let params='';
  if(ov.reply_mode==='keyword'){
   params=`<div class="gm-sub">该群关键词（中英文逗号/顿号/空格分隔均可，覆盖全局；改完自动保存）：<input value="${esc((ov.keywords||_gmGlobal.keywords||[]).join(', '))}" style="width:230px" onchange="saveGmFieldFor('${esc(x)}','keywords',this)"></div>`;
  }else if(ov.reply_mode==='chat'){
   params=`<div class="gm-sub">插话概率 <input type="number" min="0" max="100" style="width:60px" value="${Math.round((ov.chat_probability??_gmGlobal.chat_probability??0.5)*100)}" onchange="saveGmFieldFor('${esc(x)}','chat_probability',this)">%
   　最小间隔 <input type="number" min="0" max="3600" style="width:68px" value="${ov.chat_min_interval_sec??_gmGlobal.chat_min_interval_sec??45}" onchange="saveGmFieldFor('${esc(x)}','chat_min_interval_sec',this)"> 秒（仅该群生效）</div>`;
  }
  if(ov.proactive===true||'proactive_probability' in ov||'proactive_min_interval_sec' in ov){
   params+=`<div class="gm-sub">该群主动：概率 <input type="number" min="0" max="100" style="width:56px" value="${Math.round((ov.proactive_probability??rv.proactive_groups_probability??0.1)*100)}" onchange="saveGmProNum('${esc(x)}','proactive_probability',(parseInt(this.value)||0)/100)">%
   　周期 每 <input type="number" min="5" max="1440" style="width:60px" value="${Math.round((ov.proactive_min_interval_sec??rv.proactive_groups_min_interval_sec??1800)/60)}" onchange="saveGmProNum('${esc(x)}','proactive_min_interval_sec',(parseInt(this.value)||30)*60)"> 分钟（仅该群；未修改时跟随全局）</div>`;
  }
  const nameLine=(x)=>'<div class="gm-sub k" style="margin-top:2px;opacity:.85;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="'+esc(gname(x))+'">🏷 '+esc(gname(x)||'群名未获取（机器人需在该群内）')+'</div>';
  return `<div class="gm-wrap"><div class="row"><span class="no">${i+1}.</span>
   <input class="gin" value="${esc(x)}" data-i="${i}" style="flex:1;min-width:110px" placeholder="群号" onchange="saveGroups()">
   <select class="mini" style="width:116px;flex:none" title="该群回复模式" onchange="rowGmMode(this)">
    ${opt('','跟随全局')}${opt('standard','标准')}${opt('keyword','关键词')}${opt('chat','闲聊')}${opt('paused','暂停回应')}
   </select>
   <select class="mini" style="width:96px;flex:none" title="该群是否参与主动发消息" onchange="rowGmPro(this)">
    ${opt2('','跟随')}${opt2('on','主动开')}${opt2('off','主动关')}
   </select>
   <button class="act ghost" onclick="delg(${i})">删除</button></div>${nameLine(x)}${params}</div>`;
 }).join('');
 const modeCard=(v,title,desc)=>`<div class="card rm ${m===v?'on':''}" onclick="pickMode('${v}')">
  <b>${title}</b>${m===v?' <span class="badge b-ok">当前</span>':''}<div class="k" style="margin-top:5px">${desc}</div></div>`;
 $('#view').innerHTML=head('回应群消息总开关、回复模式与群白名单')+saveHint(_SAVE_HINT)+
 `<div class="card"><label class="master"><input type="checkbox" id="genabled" ${on?'checked':''} onchange="saveGroupEnabled(this.checked)">
  <span><b>回应群消息</b><div class="k" style="margin-top:3px">总开关：关闭后机器人不再回应任何群消息（私聊不受影响，适合只想私聊用的场景）；改动即时生效</div></span></label></div>
 <div class="${on?'':'dimmed'}">
 <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center">回复模式<span class="badge" style="background:var(--tint);color:var(--dim)">全局通用默认</span>（决定机器人在群里什么时候说话，仅对群生效；每个群可在下方白名单行内单独覆盖）</div>
  <div class="rmgrid">
   ${modeCard('standard','标准模式','只有被 @ 或回复机器人时才说话')}
   ${modeCard('keyword','关键词模式','标准模式基础上，群消息包含关键词也会触发回复')}
   ${modeCard('chat','闲聊模式','群里任何聊天都可能插话：按概率抽样 + 最小间隔防刷屏')}
  </div>
  ${m==='keyword'?`<div style="margin-top:12px"><div class="k">关键词（中英文逗号/顿号/空格分隔均可，包含即触发；改完自动保存）</div>
   <input id="kwedit" style="width:100%;margin-top:6px" value="${esc((c.keywords||[]).join(', '))}" onchange="saveKw()"></div>`:''}
  ${m==='chat'?`<div style="margin-top:12px">
   <div class="k">插话概率：<b id="pval">${Math.round((c.chat_probability||0)*100)}%</b>（100%=每条都回；拖完松手即保存）</div>
   <input type="range" id="pslide" min="0" max="100" value="${Math.round((c.chat_probability||0)*100)}" style="width:100%;margin-top:6px"
    oninput="$('#pval').textContent=this.value+'%'" onchange="saveProb()">
   <div class="k" style="margin-top:10px">两次主动搭话最小间隔（秒）：<input id="mintv" type="number" min="0" max="3600" value="${c.chat_min_interval_sec??45}" class="mini" style="width:90px" onchange="saveIntv()"></div>
   <div style="margin-top:10px"><label class="master"><input type="checkbox" id="intr" ${c.chat_interesting?'checked':''} onchange="saveCk('chat_interesting',this.checked,'感兴趣判定')">
    <span><b>感兴趣才回</b><div class="k" style="margin-top:2px">AI 按人设判断这条消息值不值得接话，不感兴趣就静默；关闭则纯随机</div></span></label></div>
  <div style="margin-top:8px"><label class="master"><input type="checkbox" id="anti" ${c.chat_anti_interrupt!==false?'checked':''} onchange="saveCk('chat_anti_interrupt',this.checked,'防插嘴')">
    <span><b>防插嘴</b><div class="k" style="margin-top:2px">结合上下文判断：与自己无关的话题、他人之间正在讨论的对话、无人叫你时保持沉默；开启时覆盖上一项，判定更严格</div></span></label></div>
  </div>`:''}
 </div>
 <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">主动发消息<span class="badge" style="background:var(--tint);color:var(--dim)">全局通用默认</span>（每个群可在下方白名单行内单独覆盖）</div>
  <label class="master"><input type="checkbox" ${rv.proactive_groups_enabled?'checked':''} onchange="savePro('proactive_groups_enabled',this.checked)">
   <span><b>允许机器人主动在群里发消息</b><div class="k" style="margin-top:3px">开启后机器人会不定期根据最近对话、当前时间、记忆主动开个话头：只选最近 6 小时内有活动的白名单群；安静模式/暂停/群暂停回应/限额停响应时都不发；发送前过复读与脏话守卫</div></span></label>
  ${proCard('groups')}
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${rv.nudge_group_enabled?'checked':''} onchange="saveKVLoad('/api/reply-config',{nudge_group_enabled:this.checked},'群聊追问已'+(this.checked?'开启':'关闭'))">
   <span><b>群聊冷场追问</b><div class="k" style="margin-top:3px">机器人在群里说话没人接时，也像真人那样轻轻追一句。默认关——群里冷场很正常，追多了容易尬也容易被当刷屏。开启后也只选允许主动发消息的群（白名单内、未暂停、该群没单独关主动），每轮最多追一次，判定比私聊保守得多（多数情况选择不说话）。沉默窗口沿用私聊追问的设置</div></span></label></div>
  <div style="margin-top:8px"><label>总量上限：所有群+私聊合计每小时最多 <input type="number" min="0" max="60" value="${rv.proactive_hourly_cap??2}" style="width:52px" onchange="saveProNum('hourly_cap',(isNaN(parseInt(this.value))?2:parseInt(this.value)),'总量上限')"> 条（0=不限；各群各自计时容易叠加，这个上限封住整体频率）</label></div>
   ${_ovLine}
   <div class="k" style="margin-top:6px">例：30 分钟 + 10% ≈ 平均每 5 小时主动说一句。私聊的设置在「私聊消息」页，互不影响。</div></div>
  <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">表情回应<span class="badge" style="background:var(--tint);color:var(--dim)">小黄脸</span></div>
   <label class="master" style="margin-bottom:8px"><input type="checkbox" id="rcton" ${rv.reaction_enabled!==false?'checked':''} onchange="saveReaction()">
    <span><b>允许机器人打表情回应</b><div class="k" style="margin-top:3px">像真人一样给消息挂 QQ 小黄脸（右键消息→表情回应那个）：她看到好玩/离谱/不用正经接话的消息时会顺手挂一个，偶尔代替打字。只对上方白名单里的群生效。</div></span></label>
   <div class="k" style="margin-bottom:6px">可以打哪些表情（勾选即时生效，至少留 1 个；不勾的她会完全不知道存在）：</div>
   <div style="display:flex;gap:8px;flex-wrap:wrap" id="rctemojis">
    ${_REACT_TABLE.map(e=>`<label style="display:flex;gap:5px;align-items:center;padding:5px 10px;border:1.5px solid ${(rv.reaction_emojis||[]).includes(e[0])?'#1a7f37':'var(--line)'};border-radius:8px;background:${(rv.reaction_emojis||[]).includes(e[0])?'#f0faf0':'transparent'};cursor:pointer"><input type="checkbox" value="${e[0]}" ${(rv.reaction_emojis||[]).includes(e[0])?'checked':''} onchange="saveReaction()"> ${e[1]}</label>`).join('')}
   </div></div>
  <div class="card">
  ${wlCardLine}
  <label class="master" style="margin-bottom:8px"><input type="checkbox" id="allowall" ${allOn?'checked':''} onchange="saveGroups(true)">
   <span><b>响应所有群</b><div class="k" style="margin-top:3px">开启后忽略下方白名单；关闭即恢复白名单，列表保留不丢</div></span></label>
  <div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">白名单群与分群模式<span class="badge" style="background:var(--tint);color:var(--dim)">每行可覆盖全局</span><span>机器人只在列表内群响应；模式下拉=该群回复模式，主动下拉=该群是否参与主动发消息（跟随全局=用上方全局设置，暂停回应=该群一切回应停止（@也不回）但群保留在列表、随时切回；改动即时生效${allOn?'；当前被上面的开关覆盖':''}）</span></div>
  <div class="chain" style="margin-top:10px;${allOn?'opacity:.45':''}">
   <div class="row" style="background:transparent;border:0;padding:2px 12px"><span class="no"></span>
    <span class="k" style="flex:1;min-width:110px">群号</span>
    <span class="k" style="width:116px;flex:none">回复模式</span>
    <span class="k" style="width:96px;flex:none">主动发消息</span>
    <span class="k" style="width:52px;flex:none">操作</span></div>
   ${rows||'<i class="k">空（无白名单生效）</i>'}</div>
  <div style="margin-top:10px;display:flex;gap:8px"><input id="newg" placeholder="群号，如 123456789" onkeydown="if(event.key==='Enter')addg()"><button class="act" onclick="addg()">添加</button></div></div>
 </div>`;
}
async function vPrivate(){
 const [c,rv,fnr]=await Promise.all([
  api('/api/private-config').catch(()=>({})),
  api('/api/reply-config').catch(()=>({})),
  api('/api/friend-names').catch(()=>({names:{}})),
 ]);
 const fn=(fnr&&fnr.names)||{};
 const fname=x=>fn[String(x)]||'';
 const on=c.enabled, all=c.allow_all;
 rvState=rv;
 const rows=(c.qq_whitelist||[]).map((x,i)=>`<div class="row"><span class="no">${i+1}.</span>
  <input value="${esc(x)}" data-i="${i}" style="flex:1;min-width:100px" placeholder="QQ号" onchange="savePrivate()">
  <span class="k" style="flex:none;max-width:130px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(fname(x))||'昵称未获取（需是机器人好友）'}">${esc(fname(x))||'<i>未获取</i>'}</span>
  <button class="act ghost" onclick="delpq(${i})">删除</button></div>`).join('');
 $('#view').innerHTML=head('私聊回应开关与私信白名单（私聊始终全部回复，无需回复模式）')+saveHint(_SAVE_HINT)+
 `<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">主动发消息<span class="badge" style="background:var(--tint);color:var(--dim)">全局通用</span>（对所有可私聊对象生效；与群聊设置互不影响）</div>
  <label class="master"><input type="checkbox" ${rv.proactive_private_enabled?'checked':''} onchange="savePro('proactive_private_enabled',this.checked)">
   <span><b>允许机器人主动私聊</b><div class="k" style="margin-top:3px">只发给私信白名单内、最近 6 小时聊过的人（与「回应私信」开关互不影响，回复所有人的私信开启时也不会主动打扰陌生人）；安静模式/暂停/限额时都不发</div></span></label>
  ${proCard('private')}
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${rv.nudge_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{nudge_enabled:this.checked},'主动追问已'+(this.checked?'开启':'关闭'))">
   <span><b>聊到一半的主动追问</b><div class="k" style="margin-top:2px">和对方私聊着、对方忽然不说话了——沉默一会儿后机器人会像真人那样主动追问一句（具体说什么由人设和当时的对话决定）。每轮最多追问 <input type="number" min="1" max="5" value="${rv.nudge_max_strikes??2}" style="width:44px" onchange="saveKVLoad('/api/reply-config',{nudge_max_strikes:Math.max(1,Math.min(5,parseInt(this.value)||2))},'追问次数已更新')"> 次；对方回复即重新计时。沉默 <input type="number" min="30" max="1800" value="${rv.nudge_delay_min_sec??150}" style="width:60px" onchange="saveKVLoad('/api/reply-config',{nudge_delay_min_sec:Math.max(30,Math.min(1800,parseInt(this.value)||150))},'追问延迟已更新')"> 秒后开始（实际会在一个小区间内随机，更自然）。安静模式/禁用时段时不追</div></span></label></div>
 </div> <div class="card">
  <label class="master" style="margin-bottom:8px"><input type="checkbox" id="penabled" ${on?'checked':''} onchange="savePrivate()">
   <span><b>回应私信</b><div class="k" style="margin-top:3px">默认关闭；开启后机器人会回复私聊消息（主人本人的私聊不受这个开关限制）</div></span></label>
  <div class="${on?'':'dimmed'}">
  <label class="master"><input type="checkbox" id="pallowall" ${all?'checked':''} onchange="savePrivate()">
   <span>回复所有人的私信<div class="k" style="margin-top:3px">关闭后仅回复下方白名单中的 QQ 号（主人除外）</div></span></label>
 </div></div>
 <div class="card ${((on&&!all)?'':'dimmed')}"><div class="k">私信白名单（仅回复列表内 QQ 号的私信，改动即时生效${all?'；当前被上面的"回复所有人"覆盖，列表保留不丢':''}）</div>
  <div class="chain" style="margin-top:10px">${rows||'<i class="k">空（未配置任何 QQ，将无人可私聊触发）</i>'}</div>
  <div style="margin-top:10px;display:flex;gap:8px"><input id="newpq" placeholder="QQ号，如 987654321" onkeydown="if(event.key==='Enter')addpq()"><button class="act" onclick="addpq()">添加</button></div></div>
 <div class="card"><label class="master"><input type="checkbox" id="ptyping" ${c.typing_enabled?'checked':''} onchange="saveTyping()"> <b>「正在输入…」拟真</b><div class="k" style="margin-top:3px">私聊回复前，对方聊天栏会先显示「对方正在输入…」，像真人打字一样停顿几秒再发出（仅私聊有效，QQ 群聊无此显示）；显示时长建议 2-3 秒——太长像卡了，太短没意义</div></label>
  <div class="${c.typing_enabled?'':'dimmed'}" style="display:flex;gap:8px;align-items:center;margin-top:8px">
   <span class="k">显示时长</span><input type="number" id="ptype-sec" min="1" max="10" value="${c.typing_seconds||2}" style="width:60px" onchange="saveTyping()"><span class="k">秒（1–10）</span>
   <span class="k" id="ptyping-msg"></span></div></div>`;
}
function getPQ(){return [...document.querySelectorAll('.chain input')].map(x=>x.value.trim()).filter(x=>/^\d{5,12}$/.test(x))}
async function saveTyping(){
 const body={typing_enabled:$('#ptyping').checked,
             typing_seconds:parseInt($('#ptype-sec').value)||2};
 const r=await api('/api/private-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 const el=document.getElementById('ptyping-msg');
 if(el)el.textContent=r.ok?'已保存 ✓（即时生效）':'保存失败';
}
async function savePrivate(){
 const body={enabled:$('#penabled').checked,allow_all:$('#pallowall').checked,qq_whitelist:getPQ()};
 const r=await api('/api/private-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 toast(r.ok?'私聊白名单已生效（'+getPQ().length+' 个 QQ）':'保存失败: '+(r.error||''),r.ok!==false)
}
async function delpq(i){const c=getPQ();const q=c[i];c.splice(i,1);
 if(!await dlgConfirm({title:'移除私聊白名单',body:'移除 QQ '+q+'？机器人将不再回复该账号的私信（可随时重新添加）。',okText:'移除',danger:true}))return;
 postPQ(c)}
async function postPQ(c){const a=await api('/api/private-config');await api('/api/private-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:a.enabled,allow_all:a.allow_all,qq_whitelist:c})});await api('/api/friend-names?refresh=1').catch(()=>{});load()}
function addpq(){const v=$('#newpq').value.trim();if(!v)return;const c=getPQ();c.push(v);postPQ(c)}
function getGroups(){return [...document.querySelectorAll('.chain input.gin')].map(x=>x.value.trim()).filter(x=>/^\d{5,12}$/.test(x))}
async function saveGroupEnabled(on){
 const g=await api('/api/groups');
 await api('/api/groups',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:on,allow_all:!!g.allow_all,groups:g.groups||[]})});
 toast(on?'已开启回应群消息（已生效）':'已关闭：机器人不再回应任何群消息（已生效，私聊不受影响）');load()}
async function saveGroups(fromToggle){
 const cur=await api('/api/groups');
 const c=getGroups();
 if(!c.length&&(cur.groups||[]).length&&!fromToggle){
  if(!await dlgConfirm({title:'清空白名单',body:'白名单即将清空（现有 '+(cur.groups||[]).length+' 个群），机器人将不再回应任何群消息。确定？',okText:'清空',danger:true}))return}
 const r=await api('/api/groups',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:cur.enabled!==false,allow_all:$('#allowall')?$('#allowall').checked:!!cur.allow_all,groups:c})});
 // 文件本来坏着（stale/broken）时：这次保存就是修复动作，daemon 读到新文件即恢复
 const _wlsNow=String(cur.wl_state||'');
 toast(r.ok===false?('保存失败: '+(r.error||'')):((_wlsNow==='stale'||_wlsNow==='broken')?((c.length||0)+' 个群已保存，几秒内生效'):((c.length||0)+' 个群已生效')),r.ok!==false);
 if(fromToggle)load()}
async function delg(i){const c=getGroups();const gid=c[i];c.splice(i,1);
 if(!gid||!await dlgConfirm({title:'删除白名单群',body:'删除群 '+gid+'？机器人将不再响应该群消息'+(_gmModes[gid]?(String.fromCharCode(10)+'注意：该群已配置分群模式覆盖，将一并清除（重新添加后需重配）'):'')+'。',okText:'删除',danger:true}))return;
 postGroupsReorder(c);
 if(gid&&_gmModes[gid])api('/api/group-modes',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({chat_id:gid,override:null})})}
async function postGroupsReorder(c){const a=await api('/api/groups');await api('/api/groups',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:a.enabled!==false,allow_all:a.allow_all,groups:c})});await api('/api/group-names?refresh=1').catch(()=>{});load()}
function addg(){const v=$('#newg').value.trim();if(!v)return;const c=getGroups();c.push(v);postGroupsReorder(c)}
let _gmModes={},_gmGlobal={};
const _GM_ROW_NAME={standard:'标准模式',keyword:'关键词模式',chat:'闲聊模式',paused:'暂停回应（@也不回，随时切回）'};
async function rowGmMode(sel){
 const gid=sel.closest('.gm-wrap').querySelector('input.gin').value.trim();
 if(!/^\d{5,12}$/.test(gid)){toast('群号无效：先修正行内群号再设置模式',false);sel.value='';return}
 const v=sel.value;
 if(v===''){
  const r=await saveKV('/api/group-modes',{chat_id:gid,override:null},'群 '+gid+' 已恢复跟随全局（已生效）');
  if(r.ok!==false)load();return}
 const ov=v==='paused'?{paused:true}:{reply_mode:v};
 const r=await saveKV('/api/group-modes',{chat_id:gid,override:ov},'群 '+gid+'：'+_GM_ROW_NAME[v]+'（已生效）');
 if(r.ok!==false)load();
}
async function saveGmFieldFor(gid,f,el){
 if(!/^\d{5,12}$/.test(gid)){toast('群号无效',false);return}
 const names={keywords:'关键词',chat_probability:'插话概率',chat_min_interval_sec:'最小间隔'};
 const ov={};
 if(f==='keywords')ov.keywords=el.value.split(/[,，]/).map(x=>x.trim()).filter(Boolean);
 if(f==='chat_probability')ov.chat_probability=(parseInt(el.value)||0)/100;
 if(f==='chat_min_interval_sec')ov.chat_min_interval_sec=parseInt(el.value)||0;
 const r=await saveKV('/api/group-modes',{chat_id:gid,override:ov},names[f]+'已生效（仅群 '+gid+'）');
 if(r.ok!==false)_gmModes[gid]=Object.assign({},_gmModes[gid],ov);
}
// ---------------- 群管理（0.5.16：定时禁言/关键词撤回禁言/群公告/快捷禁言；分群+批量两页） ----------------
var __GA={groups:{},names:{},sel:'',notices:[],tab:'single',picked:{},chat:false};
function __gaTabBar(){return '<div style="display:flex;gap:8px;margin-bottom:10px;align-items:center;flex-wrap:wrap">'
 +'<button class="act'+(__GA.tab==='single'?'':' ghost')+'" style="margin:0" onclick="__GA.tab=\'single\';load()">分群管理</button>'
 +'<button class="act'+(__GA.tab==='batch'?'':' ghost')+'" style="margin:0" onclick="__GA.tab=\'batch\';load()">批量管理</button>'
 +'<span class="k" style="font-size:12px">（批量=选多群统一设置/群发公告）</span>'
 +'<label class="k" style="margin-left:auto;font-size:12.5px;cursor:pointer" title="开启后主人在私聊/群聊里自然指挥机器人执行群管（仅主人可用，绝不主动执行）"><input type="checkbox" id="ga-chat" '+(__GA.chat?'checked':'')+' onchange="__gaChatToggle(this)"> 对话群管<span style="font-size:11px;color:var(--fg-dim)">（主人自然语言指挥）</span></label></div>'}
async function __gaChatToggle(el){
 const r=await api('/api/gadmin-chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:el.checked})}).catch(()=>({ok:false}));
 if(r&&r.ok){__GA.chat=!!r.enabled;toast(__GA.chat?'对话群管已开启：主人可在私聊/群聊里自然指挥（发公告/禁言/撤回）':'对话群管已关闭');}
 else{el.checked=!el.checked;toast('设置失败',false);}
}
async function vGroupAdmin(){
 const d=await api('/api/gadmin').catch(()=>({ok:false}));
 if(d&&d.ok){__GA.groups=d.groups||{};__GA.names=d.names||{};__GA.chat=!!d.chat_enabled;}
 if(!__GA.sel){const ks=Object.keys(__GA.names);__GA.sel=ks[0]||'';}
 const gids=Object.keys(__GA.names);
 if(!gids.length){$('#view').innerHTML=head('群管理')+'<div class="card">机器人还没加入任何群（或群列表未加载）。</div>';return;}
 if(__GA.tab==='batch')return vGroupAdminBatch(gids);
 const sel=__GA.sel, cfg=__GA.groups[sel]||{}, sc=cfg.sched_ban||{};
 const opts=gids.map(g=>'<option value="'+esc(g)+'" '+(g===sel?'selected':'')+'>'+esc((__GA.names[g]||'')+' ('+g+')')+'</option>').join('');
 const notList=(__GA.notices||[]).map((n,i)=>'<div style="border:1px solid var(--line);border-radius:6px;padding:7px;margin:5px 0">'
  +'<span class="k mono" style="font-size:11px">'+esc(n.ts?new Date(n.ts*1000).toLocaleString():'')+'</span>'
  +(n.sender?'<span class="k mono" style="font-size:11px"> 发布者QQ:'+esc(n.sender)+'</span>':'')
  +(n.n_img?'<span class="k" style="font-size:11px"> ['+n.n_img+'图]</span>':'')
  +'<div class="k" style="white-space:pre-wrap;font-size:12.5px;margin-top:4px">'+esc((n.text||'（无文字）').slice(0,400))+'</div></div>').join('');
 $('#view').innerHTML=__gaTabBar()+head('群管理')
 +'<div class="card"><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
 +'<label class="k">目标群 <select onchange="__GA.sel=this.value;__GA.notices=[];load()">'+opts+'</select></label>'
 +'<span class="k" style="font-size:12px">⚠ 管理操作要求机器人是该群管理员，否则接口会报权限错误</span></div></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>定时全群禁言</b> <span class="k" style="font-size:12px">（到点自动开/关全体禁言；支持跨午夜，如 23:00→08:00）</span></div>'
 +'<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap" class="k">'
 +'<label><input type="checkbox" id="ga-sc-on" '+(sc.on?'checked':'')+'> 启用</label>'
 +'<label>禁言于 <input type="time" id="ga-sc-mute" value="'+esc(sc.mute_hhmm||'23:00')+'"></label>'
 +'<label>解除于 <input type="time" id="ga-sc-unmute" value="'+esc(sc.unmute_hhmm||'08:00')+'"></label>'
 +'<button class="act" style="margin:0" onclick="__gaSave()">保存全部群管设置</button><span class="k" id="ga-msg"></span></div></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>关键词撤回</b> <span class="k" style="font-size:12px">（消息含任一关键词 → 自动撤回）</span></div>'
 +'<div style="display:flex;gap:12px;align-items:center;margin-bottom:6px" class="k"><label><input type="checkbox" id="ga-kr-on" '+(cfg.kw_recall_on?'checked':'')+'> 启用</label></div>'
 +'<textarea id="ga-kr" style="min-height:56px" placeholder="关键词，逗号/换行分隔（如：广告、博彩、刷单）">'+esc((cfg.kw_recall||[]).join('、'))+'</textarea></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>关键词禁言</b> <span class="k" style="font-size:12px">（消息含任一关键词 → 撤回并禁言发送者）</span></div>'
 +'<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:6px" class="k">'
 +'<label><input type="checkbox" id="ga-km-on" '+(cfg.kw_mute_on?'checked':'')+'> 启用</label>'
 +'<label>禁言 <input type="number" id="ga-km-min" min="1" max="43200" style="width:64px" value="'+(cfg.kw_mute_min||10)+'"> 分钟</label></div>'
 +'<textarea id="ga-km" style="min-height:56px" placeholder="关键词，逗号/换行分隔">'+esc((cfg.kw_mute_words||[]).join('、'))+'</textarea></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>群公告</b> <span class="k" style="font-size:12px">（编辑后发送即发布新公告；QQ 群通常同时只保留一条最新公告）</span></div>'
 +'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:6px">'
 +'<button class="act ghost" style="margin:0" onclick="__gaNoticeGet()">查看当前公告</button>'
 +'<button class="act" style="margin:0" onclick="__gaNoticeSend()">发送公告</button><span class="k" id="ga-nmsg"></span></div>'
 +'<textarea id="ga-notice" style="min-height:90px" placeholder="公告内容（发送前会弹确认）"></textarea>'
 +'<div id="ga-notices" style="margin-top:8px">'+(notList||'')+'</div></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>快捷操作</b> <span class="k" style="font-size:12px">（立即执行；有确认弹窗）</span></div>'
 +'<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
 +'<button class="act ghost danger" style="margin:0" onclick="__gaWholeBan(true)">立即全群禁言</button>'
 +'<button class="act ghost" style="margin:0" onclick="__gaWholeBan(false)">解除全群禁言</button>'
 +'<span class="k">| 手动禁言成员：</span><input id="ga-mb-uid" placeholder="QQ号" style="width:120px">'
 +'<input id="ga-mb-min" type="number" min="0" max="43200" placeholder="分钟(0=解禁)" style="width:110px">'
 +'<button class="act ghost danger" style="margin:0" onclick="__gaMemberBan()">禁言</button></div></div>';
}
// 批量管理页：多选群 → 统一应用设置 / 群发公告
async function vGroupAdminBatch(gids){
 const chips=gids.map(g=>'<span class="k ga-bchip" data-g="'+esc(g)+'" onclick="__gaPick(this)" style="padding:2px 10px;border:1px solid var(--line);border-radius:14px;cursor:pointer;font-size:12.5px">'+esc((__GA.names[g]||'')+ '('+g+')')+'</span>').join('');
 const n=Object.keys(__GA.picked).filter(k=>__GA.picked[k]).length;
 $('#view').innerHTML=__gaTabBar()+head('群管理 · 批量')
 +'<div class="card"><div style="margin-bottom:6px"><b>选择群</b> <span class="k" style="font-size:12px">（点击增减，已选 <b id="ga-bn">'+n+'</b> 个）</span></div>'
 +'<div style="display:flex;gap:6px;flex-wrap:wrap">'+chips+'</div>'
 +'<div style="display:flex;gap:8px;margin-top:8px"><button class="act ghost" style="margin:0;padding:2px 10px;font-size:12px" onclick="__gaPickAll(true)">全选</button>'
 +'<button class="act ghost" style="margin:0;padding:2px 10px;font-size:12px" onclick="__gaPickAll(false)">清空</button></div></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>批量群发公告</b> <span class="k" style="font-size:12px">（同一内容发到上面所选的每个群；各群独立弹不弹确认由下方开关决定）</span></div>'
 +'<textarea id="ga-b-notice" style="min-height:90px" placeholder="公告内容"></textarea>'
 +'<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:6px" class="k">'
 +'<label><input type="checkbox" id="ga-b-confirm" checked> 逐群确认（关=一次确认直接全发）</label>'
 +'<button class="act" style="margin:0" onclick="__gaBatchNotice()">向所选群发送公告</button><span class="k" id="ga-bmsg"></span></div></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>批量应用群管设置</b> <span class="k" style="font-size:12px">（把下面的定时禁言/关键词设置覆盖应用到所选的每个群；不动未勾选的项）</span></div>'
 +'<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:6px" class="k">'
 +'<label><input type="checkbox" id="ga-b-apply-sc"> 应用定时禁言</label>'
 +'<label><input type="checkbox" id="ga-b-apply-kw"> 应用关键词设置</label></div>'
 +'<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap" class="k">'
 +'<label><input type="checkbox" id="ga-b-sc-on"> 启用定时禁言</label>'
 +'<label>禁言于 <input type="time" id="ga-b-sc-mute" value="23:00"></label>'
 +'<label>解除于 <input type="time" id="ga-b-sc-unmute" value="08:00"></label></div>'
 +'<textarea id="ga-b-kr" style="min-height:44px;margin-top:6px" placeholder="关键词撤回（逗号/换行分隔；留空=清空该列表）"></textarea>'
 +'<textarea id="ga-b-km" style="min-height:44px;margin-top:6px" placeholder="关键词禁言（逗号/换行分隔；留空=清空该列表）"></textarea>'
 +'<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-top:6px" class="k">'
 +'<label>禁言 <input type="number" id="ga-b-km-min" min="1" max="43200" style="width:64px" value="10"> 分钟</label>'
 +'<button class="act" style="margin:0" onclick="__gaBatchApply()">应用到所选群</button><span class="k" id="ga-bmsg2"></span></div></div>';
}
function __gaPick(el){const g=el.dataset.g;__GA.picked[g]=!__GA.picked[g];
 el.style.borderColor=__GA.picked[g]?'var(--acc,#4f7cff)':'var(--line)';
 el.style.background=__GA.picked[g]?'rgba(79,124,255,.12)':'';
 const n=Object.keys(__GA.picked).filter(k=>__GA.picked[k]).length;
 const bn=document.getElementById('ga-bn');if(bn)bn.textContent=n;}
function __gaPickAll(on){document.querySelectorAll('.ga-bchip').forEach(el=>{
 __GA.picked[el.dataset.g]=on;
 el.style.borderColor=on?'var(--acc,#4f7cff)':'var(--line)';
 el.style.background=on?'rgba(79,124,255,.12)':'';});
 const bn=document.getElementById('ga-bn');if(bn)bn.textContent=Object.keys(__GA.picked).filter(k=>__GA.picked[k]).length;}
function __gaPickedList(){return Object.keys(__GA.picked).filter(k=>__GA.picked[k]);}
async function __gaBatchNotice(){
 const sel=__gaPickedList();
 const content=(document.getElementById('ga-b-notice').value||'').trim();
 if(!sel.length){toast('先选择要发送的群',false);return;}
 if(!content){toast('公告内容为空',false);return;}
 const needConfirm=document.getElementById('ga-b-confirm').checked;
 if(!await dlgConfirm({title:'⚠ 批量发送群公告',body:'将把同一段公告发送到 '+sel.length+' 个群：\n'
  +(sel.map(g=>esc((__GA.names[g]||'')+'('+g+')')).join('、').slice(0,300))+'\n\n公告内容：\n'+content.slice(0,200)+'\n\n确认发送？',okText:'发送'}))return;
 const msg=document.getElementById('ga-bmsg');msg.textContent='发送中…';
 const okList=[],failList=[];
 for(const g of sel){
  if(needConfirm&&sel.length>1&&!await dlgConfirm({title:'⚠ 发送到 '+esc((__GA.names[g]||'')+' ('+g+')'),body:content.slice(0,150)+'\n\n发送到这个群？',okText:'发送'}))continue;
  const r=await api('/api/notice-send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({group_id:g,content})}).catch(()=>({ok:false}));
  (r&&r.ok?okList:failList).push(g);
 }
 msg.textContent='完成：成功 '+okList.length+(failList.length?('，失败 '+failList.length+'（'+failList.join('、')+'，多为无管理员权限）'):'');
 toast('公告群发完成：成功'+okList.length+(failList.length?'/失败'+failList.length:''),!failList.length);
}
async function __gaBatchApply(){
 const sel=__gaPickedList();
 if(!sel.length){toast('先选择要应用的群',false);return;}
 const applySc=document.getElementById('ga-b-apply-sc').checked;
 const applyKw=document.getElementById('ga-b-apply-kw').checked;
 if(!applySc&&!applyKw){toast('至少勾选一项要应用的设置',false);return;}
 const kr=(document.getElementById('ga-b-kr').value||'').split(/[,，、\n]/).map(s=>s.trim()).filter(Boolean);
 const km=(document.getElementById('ga-b-km').value||'').split(/[,，、\n]/).map(s=>s.trim()).filter(Boolean);
 if(!await dlgConfirm({title:'⚠ 批量应用设置',body:'将把设置覆盖到 '+sel.length+' 个群'+(applySc?'（含定时禁言'+(document.getElementById('ga-b-sc-on').checked?'·启用':'·停用')+'）':'')+(applyKw?'（含关键词撤回'+kr.length+'词/禁言'+km.length+'词）':'')+'。\n所选群原有的对应设置会被覆盖，确认？',okText:'应用',danger:true}))return;
 const msg=document.getElementById('ga-bmsg2');msg.textContent='应用中…';
 for(const g of sel){
  const c=__GA.groups[g]||{};
  if(applySc)c.sched_ban={on:document.getElementById('ga-b-sc-on').checked,
   mute_hhmm:document.getElementById('ga-b-sc-mute').value||'23:00',
   unmute_hhmm:document.getElementById('ga-b-sc-unmute').value||'08:00'};
  if(applyKw){c.kw_recall=kr;c.kw_mute_words=km;
   c.kw_mute_min=parseInt(document.getElementById('ga-b-km-min').value,10)||10;}
  __GA.groups[g]=c;
 }
 const r=await api('/api/gadmin-save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({groups:__GA.groups})}).catch(()=>({ok:false}));
 msg.textContent=r&&r.ok?'✓ 已应用到 '+sel.length+' 个群':'✗ '+(r&&r.error||'保存失败');
 if(r&&r.ok)toast('设置已应用到 '+sel.length+' 个群');
}
function __gaCollect(){
 const gid=__GA.sel;
 const kr=(document.getElementById('ga-kr').value||'').split(/[,，、\n]/).map(s=>s.trim()).filter(Boolean);
 const km=(document.getElementById('ga-km').value||'').split(/[,，、\n]/).map(s=>s.trim()).filter(Boolean);
 const g=__GA.groups;
 g[gid]={"sched_ban":{"on":document.getElementById('ga-sc-on').checked,
   "mute_hhmm":document.getElementById('ga-sc-mute').value||'23:00',
   "unmute_hhmm":document.getElementById('ga-sc-unmute').value||'08:00'},
  "kw_recall_on":document.getElementById('ga-kr-on').checked,"kw_recall":kr,
  "kw_mute_on":document.getElementById('ga-km-on').checked,"kw_mute_words":km,
  "kw_mute_min":parseInt(document.getElementById('ga-km-min').value,10)||10,
  "_state":(g[gid]||{})._state||{}};
 return g;
}
async function __gaSave(){
 const msg=document.getElementById('ga-msg');msg.textContent='保存中…';
 const r=await api('/api/gadmin-save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({groups:__gaCollect()})}).catch(()=>({ok:false}));
 msg.textContent=r&&r.ok?'✓ 已保存（下一分钟内生效）':'✗ '+(r&&r.error||'保存失败');
 if(r&&r.ok)toast('群管设置已保存');
}
async function __gaNoticeGet(){
 const msg=document.getElementById('ga-nmsg');msg.textContent='读取中…';
 const r=await api('/api/notice-get',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({group_id:__GA.sel})}).catch(()=>({ok:false}));
 if(r&&r.ok){__GA.notices=r.notices||[];msg.textContent='';load();}
 else {msg.textContent='✗ '+(r&&r.error||'读取失败');toast('公告读取失败（需机器人是群管理员）',false);}
}
async function __gaNoticeSend(){
 const content=(document.getElementById('ga-notice').value||'').trim();
 if(!content){toast('公告内容为空',false);return;}
 if(!await dlgConfirm({title:'⚠ 发布群公告',body:'将向「'+esc((__GA.names[__GA.sel]||'')+' '+__GA.sel)+'」发布公告：\n\n'+content.slice(0,200)+'\n\n所有群成员会收到通知，确认发布？',okText:'发布'}))return;
 const msg=document.getElementById('ga-nmsg');msg.textContent='发送中…';
 const r=await api('/api/notice-send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({group_id:__GA.sel,content})}).catch(()=>({ok:false}));
 msg.textContent=r&&r.ok?'✓ 已发布':'✗ '+(r&&r.error||'发布失败');
 toast(r&&r.ok?'公告已发布':'公告发布失败（需群管理员）',!!(r&&r.ok));
 if(r&&r.ok)__gaNoticeGet();
}
async function __gaWholeBan(on){
 if(!await dlgConfirm({title:on?'⚠ 开启全群禁言':'解除全群禁言',body:on?('将立即对「'+esc((__GA.names[__GA.sel]||'')+' '+__GA.sel)+'」开启全体禁言，全体成员（管理员除外）将无法发言。确认？'):('将解除「'+esc((__GA.names[__GA.sel]||'')+' '+__GA.sel)+'」的全体禁言。确认？'),okText:on?'开启禁言':'解除禁言',danger:on}))return;
 const r=await api('/api/whole-ban',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({group_id:__GA.sel,on})}).catch(()=>({ok:false}));
 toast(r&&r.ok?'已执行':'执行失败：'+((r&&r.error)||'需机器人是群管理员'),!!(r&&r.ok));
}
async function __gaMemberBan(){
 const uid=(document.getElementById('ga-mb-uid').value||'').replace(/\D/g,'');
 const min=parseInt(document.getElementById('ga-mb-min').value,10)||0;
 if(!uid){toast('请填QQ号',false);return;}
 if(!await dlgConfirm({title:'⚠ 禁言群成员',body:'将对 '+uid+' 禁言 '+min+' 分钟'+(min?'':'（0=解除禁言）')+'。确认？',okText:'禁言',danger:true}))return;
 const r=await api('/api/member-ban',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({group_id:__GA.sel,user_id:uid,minutes:min})}).catch(()=>({ok:false}));
 toast(r&&r.ok?'已执行':'执行失败：'+((r&&r.error)||'需机器人是群管理员；群主无法被禁言'),!!(r&&r.ok));
}
// ---------------- 框架管理（多协议后端：napcat/llonebot/… + QQ 版本回退） ----------------
var __BE={data:null};
async function vBackend(){
 const d=await api('/api/backends').catch(()=>({ok:false}));
 if(d&&d.ok){__BE.data=d;window._beName=(((d.backends||{})[d.current]||{}).title)||'NapCat';}
 const B=__BE.data||{};
 const cur=B.current||'napcat';
 const backends=B.backends||{};
 const curMeta=backends[cur]||{};
 // daemon 实测能力（协议端自报的版本与发图/发语音支持）：只在 daemon 在线、
 // WS 已连上且至少探到一项时，在「当前使用」卡片的能力行下面加一行小字；
 // 否则（含老版本 daemon 没有该字段）完全不渲染，卡片与从前一致。
 const ds=await api('/api/daemon-status').catch(()=>({}));
 const dsc=(ds&&ds.ok===true&&ds.ws_connected===true&&ds.onebot_capabilities
   &&Object.keys(ds.onebot_capabilities).length>0)?ds.onebot_capabilities:null;
 const cards=Object.keys(backends).map(k=>{
  const m=backends[k];
  const active=k===cur;
  const pros=(m.pros||[]).map(x=>'<div style="color:var(--ok,#2e7d32)">＋ '+esc(x)+'</div>').join('');
  const cons=(m.cons||[]).map(x=>'<div style="color:#c62828">－ '+esc(x)+'</div>').join('');
  const caps=m.capabilities||{};
  const capLine='<span class="k" style="font-size:11.5px">'+(caps.notice?'公告✓':'公告✗')+' '+(caps.emoji_like?'表情回应✓':'表情回应✗')+' '+(caps.image_fetch?'识图✓':'识图✗')+' '+(caps.group_admin?'群管✓':'群管✗')+'</span>';
  const liveCaps=(active&&dsc)?('<div class="k" style="font-size:11.5px;margin-top:4px">实测：'
   +esc([dsc.version&&dsc.version.app_name,dsc.version&&dsc.version.app_version].filter(Boolean).join(' ')||'（协议端未报版本）')
   +'　发图'+(dsc.image===true?'✓':(dsc.image===false?'✗':'—'))+'　发语音'+(dsc.record===true?'✓':(dsc.record===false?'✗':'—'))+'</div>'):'';
  return '<div class="card" style="'+(active?'border-color:var(--acc,#4f7cff)':'')+'">'
  +'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b>'+esc(m.title)+'</b>'
  +(active?'<span style="font-size:11px;padding:1px 8px;border-radius:10px;background:var(--acc,#4f7cff);color:#fff">当前使用</span>':'')
  +'<span class="k" style="font-size:12px">'+esc(m.status||'')+'</span>'
  +(active?'':'<button class="act" style="margin:0 0 0 auto" onclick="__beSwitch(\''+k+'\')">切换到此框架</button>')+'</div>'
  +'<div class="k" style="font-size:12px;margin-top:4px">'+esc(m.mechanism||'')+'　'+capLine+'</div>'
  +liveCaps
  +'<div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:6px;font-size:12.5px">'+pros+cons+'</div></div>';
 }).join('');
 const isNC=cur==='napcat';
 const cfgd=await api('/api/app-config').catch(()=>({}));
 const c=cfgd||{};
 const napCard=isNC&&curMeta?('<div class="card"><div style="margin-bottom:6px"><b>NapCat 设置</b> <span class="k" style="font-size:12px">（当前框架的设置——切换框架后这里换为对应框架的设置）</span></div>'
  +'<div class="k" style="margin-bottom:4px">QQNT 安装目录（留空=自动探测，探测到：'+esc(c.detected_qqnt||c.qqnt_dir||'未探测到')+'）</div>'
  +'<input id="sqqnt" value="'+esc(String(c.qqnt_dir||''))+'" style="width:100%" onchange="saveEnv(\'sqqnt\',\'qqnt_dir\',0,\'QQNT 目录已保存\')">'
  +'<div style="margin-top:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
  +'<button class="act ghost" style="margin:0" onclick="napcatOnline()">在线下载并安装 NapCat…</button>'
  +'<button class="act ghost" style="margin:0" onclick="napcatInstall()">本地 zip 安装…</button></div>'
  +'<div id="ncdl-status" class="k" style="margin-top:6px"></div>'
  +'<div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" id="sqqlock" '+(c.qqnt_dir||c.detected_qqnt?'':'disabled')+' onchange="qqLockToggle(this.checked)">'
  +'<span><b>锁定 QQ 版本（机器人兼容保护）</b><div class="k" style="margin-top:3px">屏蔽 QQ 自动更新下载源，把版本固定住。<span id="qqlock-state" class="k"></span></div></span></label></div>'
  +'<div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--line)">'
  +'<div class="k" style="margin-bottom:6px"><b>NapCat 运行方式</b></div>'
  +'<label style="display:block;margin:6px 0"><input type="radio" name="ncmode" value="qqnt" '+(c.napcat_mode!=='runtime'?'checked':'')+' onchange="ncModeSet(\'qqnt\')"> <b>跟随你的 QQ 安装</b><span class="k">共用电脑上的 QQ，受 QQ 自动更新影响</span></label>'
  +'<label style="display:block;margin:6px 0"><input type="radio" name="ncmode" value="runtime" '+(c.napcat_mode==='runtime'?'checked':'')+' onchange="ncModeSet(\'runtime\')"> <b>独立运行时（实验性）</b><span class="k">数据目录自带受控版 QQ+NapCat，与你的 QQ 分离</span></label>'
  +'<div id="rt-status" class="k" style="margin-top:8px"></div>'
  +'<div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap">'
  +'<button class="act ghost" style="margin:0" onclick="rtInstall()">安装/修复独立运行时…</button>'
  +'<button class="act ghost danger" style="margin:0" onclick="rtDelete()">删除运行时</button></div></div>'
  +'<div class="k" style="margin-top:8px">扫码登录密钥与「打开登录页（免密钥）」按钮在「状态」页的 NapCat 登录密钥卡片。</div></div>'):'';
 const llobCard=(cur==='llonebot')?('<div class="card"><div style="margin-bottom:6px"><b>LLOneBot 设置</b></div>'
  +'<div class="k">安装位置：'+esc(B.llonebot_dir||'')+'　'+(B.llonebot_installed?'<span style="color:var(--ok,#2e7d32)">已安装 ✓</span>':'<span style="color:#c62828">未安装</span>')+'</div>'
  +'<div style="display:flex;gap:8px;align-items:center;margin-top:8px;flex-wrap:wrap">'
  +'<label class="k">WS 端口 <input type="number" id="pllob" value="'+(c.llonebot_ws_port||3002)+'" style="width:76px" onchange="saveEnv(\'pllob\',\'llonebot_ws_port\',1,\'端口已保存，重启组件后生效\')"></label>'
  +'<button class="act ghost" style="margin:0" onclick="window.open(\''+esc(B.llonebot_webui||'http://127.0.0.1:6099')+'\',\'_blank\')">打开 LLOneBot 管理页</button></div>'
  +'<div class="k" style="margin-top:8px">登录/扫码在 LLOneBot 自己的管理页完成（上面的按钮）；登录的是机器人 QQ 号。它的数据与日志在自身安装目录内，与本机器人数据目录互不影响。</div></div>'):'';
 // 外部 OneBot 设置卡片（WP-26b）：所有后端下都渲染——它管的是「连接一个已经在
 // 跑的 OneBot 服务」，与当前用哪个框架无关。三个初值都取 /api/backends 的
 // external_url（已去查询串）/external_token_set/external_media_mode；令牌只写
 // 不读，密码框永远是空的，旁边只显示「已设置/未设置」。
 const em=String(B.external_media_mode||'auto');
 const extSel=v=>em===v?' selected':'';
 // 连接预设（WP-29）：初值取 /api/backends 的 external_preset（缺省按空串＝通用）
 const ep=String(B.external_preset||'');
 const extPSel=v=>ep===v?' selected':'';
 const extCard='<div class="card"><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:6px"><b>外部 OneBot 设置</b>'
  +(cur==='external_ws'?'<span style="font-size:11px;padding:1px 8px;border-radius:10px;background:var(--acc,#4f7cff);color:#fff">当前使用</span>':'')
  +'</div>'
  +'<div class="k">连接你已经在运行的 OneBot v11 正向 WebSocket 服务（另一台机器、容器或别的框架）。本应用不安装、不启动、不停止它。</div>'
  +'<div style="margin-top:8px"><label class="k">连接预设 <select id="extpreset" onchange="extPresetChange()">'
  +'<option value=""'+extPSel('')+'>通用</option>'
  +'<option value="snowluma"'+extPSel('snowluma')+'>SnowLuma</option>'
  +'</select></label></div>'
  +'<div class="k" id="extpnote" style="display:'+(ep==='snowluma'?'':'none')+';margin-top:8px;line-height:1.7">它是独立程序，需要你自己下载、解压、运行；本应用不提供安装包，也不会替你启动或停止它。首次使用请在它自己的管理页里阅读并同意它的许可与隐私条款。<br>① 先打开 QQ 并登录机器人账号，再启动它（QQ 登录在 QQ 自己的窗口里完成，它这边不用扫码）。<br>② 在它的设置里把 WebSocket 服务端口设为 3003（它出厂用的是 3001，与 NapCat 相同），再把它的访问令牌填到下面（它默认已经生成了一个；只有绑定在本机回环地址上的节点才允许不设）。<br>③ 点「测试连接」，成功后回到上方点「切换」。<br>注意：同一个 QQ 同时挂两个框架（比如它和 NapCat）能不能用，没有官方说法——切换前先在另一个 QQ 上试，或先停掉当前框架。本接入只做过离线验证，未经真机验证。</div>'
  +'<div class="k" style="margin-top:8px">地址</div>'
  +'<input id="exturl" placeholder="ws://主机:端口" value="'+esc(String(B.external_url||''))+'" style="width:100%" onchange="dirtyOn(this,\'extsavebtn\')">'
  +'<div class="k" style="margin-top:8px">访问令牌 <span id="exttokstate" class="k">'+(B.external_token_set?'已设置':'未设置')+'</span></div>'
  +'<input id="exttok" type="password" placeholder="协议端没设令牌就留空" style="width:100%" onchange="dirtyOn(this,\'extsavebtn\')">'
  +'<div style="margin-top:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
  +'<label class="k">富媒体方式 <select id="extmedia" onchange="dirtyOn(this,\'extsavebtn\')">'
  +'<option value="auto"'+extSel('auto')+'>自动</option>'
  +'<option value="base64"'+extSel('base64')+'>内嵌（Base64）</option>'
  +'<option value="file"'+extSel('file')+'>文件路径</option>'
  +'</select></label>'
  +'<button class="act" id="extsavebtn" disabled style="margin:0" onclick="extSave()">保存</button>'
  +'<button class="act ghost" style="margin:0" onclick="extTest()">测试连接</button>'
  +'</div></div>';
 $('#view').innerHTML=head('框架管理')
 +'<div class="card"><div class="k" style="line-height:1.7"><b>为什么有这一页？</b>机器人靠「协议框架」收发 QQ 消息。框架各有取舍：NapCat 功能最全但上游已停更（QQ 强制升级后可能失效）；LLOneBot 活跃维护且不依赖 QQ 版本，但群公告/表情回应/识图暂不支持。你的<b>人设、记忆、群设置等所有数据与框架无关</b>——切换框架不丢任何数据，随时可切回。<br><b>如何贡献新框架？</b>本项目按 OneBot 11 标准对接框架：在 qq_services.py 的 PROTOCOL_BACKENDS 注册元信息 + 实现安装/启动/停止三个函数即可（详见仓库 PLUGINS.md 与源码注释「协议框架注册表」）。</div></div>'
 +cards
 +napCard+llobCard
 +(cur==='napcat'?('<div class="card"><div style="margin-bottom:6px"><b>QQ 版本回退（NapCat 续命通道）</b></div>'
  +'<div class="k">当前 QQ 版本：<b class="mono">'+esc(B.qq_version||'未知')+'</b>　版本锁定：'+(B.qq_locked?'<span style="color:var(--ok,#2e7d32)">已生效</span>':'<span style="color:#c62828">未开启（上方开关）</span>')+'</div>'
  +'<div class="k" style="margin-top:6px">QQ 被强制升级导致 NapCat 失效时的回退步骤：</div>'
  +'<div class="k" style="margin-top:4px;padding-left:10px">① 备份 <span class="mono">~/.zcode-qq-bot/</span> 整个数据目录<br>② 控制面板卸载当前 QQ<br>③ 从旧版存档站下载 NapCat 还适配的版本（如 9.9.32-51246；<a href="#" onclick="window.open(\'https://www.uptodown.com\',\'_blank\');return false">Uptodown</a> 等第三方存档，腾讯官方不提供，注意校验文件）<br>④ 安装旧版 QQ → 重装 NapCat（上方在线安装即可）<br>⑤ 回本页确认「锁定 QQ 版本」已开（hosts 屏蔽自动更新）</div>'
  +'<div class="k" style="margin-top:6px;color:#c62828">⚠ 回退是续命不是永生：腾讯随时可能按服务端最低版本拒绝旧客户端登录；降级可能丢新版已迁移的本地聊天数据（机器人数据不受影响）。</div></div>'):'')
 +extCard
 +'<div class="card"><div style="margin-bottom:6px"><b>LLOneBot 安装</b> <span class="k" style="font-size:12px">（'+(B.llonebot_installed?'已安装 ✓，可随时切换':'未安装——切换到 LLOneBot 前需先装')+'）</span></div>'
  +'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
  +'<button class="act" style="margin:0" onclick="__beLlobDl(this)">在线下载安装（约95MB，失败看提示）</button>'
  +'<input id="llob-zip" placeholder="或填本地 zip 路径（手动下载的 CLI-win-x64）" style="flex:1;min-width:240px">'
  +'<button class="act ghost" style="margin:0" onclick="__beLlobPath()">从本地 zip 安装</button></div>'
  +'<div class="k" id="llob-msg" style="margin-top:6px">在线版从 GitHub Releases 下载（github.com/LLOneBot/LLOneBot/releases，网络不畅时用本地 zip：下载 LuckyLillia-CLI-win-x64.zip 后填路径安装）。</div></div>'
 +'<div class="card"><div class="k">框架切换会：停止全部组件 → 保存框架选择 → 按新框架重新启动（自动完成）。人设/记忆/群设置/插件数据全部保留。切换到 LLOneBot 前需先安装；两个框架可共存，随时切回。</div></div>';
 setTimeout(function(){__beInit();},0);
}
function __beInit(){
 // 复用设置页的 QQ 版本锁/独立运行时状态初始化（迁移过来的控件同 ID）
 api('/api/qq-compat').then(q=>{
  const el=document.getElementById('qqlock-state');
  const box=document.getElementById('sqqlock');
  if(box)box.checked=q.lock_active;
  if(el)el.textContent=q.lock_active?'（已生效：QQ 更新源已屏蔽'+(q.qq_version&&q.qq_version!=='legacy'?'，当前 '+q.qq_version:'')+'）':(q.lock_wanted?'（⚠ 尚未生效：需管理员权限，点一次开关确认 UAC）':'（未开启）');
 }).catch(()=>{});
 api('/api/napcat-runtime').then(rt=>{rtPaint(rt)}).catch(()=>{});
 api('/api/napcat-dl-status').then(st=>{if(st&&st.running)ncdlPoll()}).catch(()=>{});
}
async function __beLlobDl(btn){
 const msg=document.getElementById('llob-msg');
 const old=btn.textContent;btn.disabled=true;btn.textContent='下载安装中…（可能数分钟）';
 msg.textContent='下载中…（GitHub 直连较慢，失败会自动试镜像；再失败用手动 zip）';
 const r=await api('/api/llonebot-download',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false}));
 btn.disabled=false;btn.textContent=old;
 if(r&&r.ok){msg.textContent='✓ '+(r.message||'安装成功');load();}
 else msg.textContent='✗ '+(r&&r.error||'下载失败');
}
async function __beLlobPath(){
 const msg=document.getElementById('llob-msg');
 const p=(document.getElementById('llob-zip').value||'').trim();
 if(!p){toast('先填 zip 路径',false);return;}
 const r=await api('/api/llonebot-install-path',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:p})}).catch(()=>({ok:false}));
 if(r&&r.ok){msg.textContent='✓ '+(r.message||'安装成功');load();}
 else msg.textContent='✗ '+(r&&r.error||'安装失败');
}
async function __beSwitch(k){
 const B=__BE.data||{};
 const m=(B.backends||{})[k]||{};
 if(k==='external_ws'){
  // 外部协议端（WP-26b）：地址没填好时绝不发切换请求（后端在停组件之前也
  // 会再拦一道），把焦点移回地址输入框；填好了才弹确认框。令牌框非空时随
  // 请求带上 ws_token（后端在停组件后、启动前写入 ws_token 文件）。
  const urlEl=document.getElementById('exturl');
  const u=String((urlEl||{}).value||'').trim();
  if(!u||extUrlBad(u)){
   toast('先在下方「外部 OneBot 设置」里填好地址',false);
   if(urlEl)urlEl.focus();
   return;
  }
  if(!await dlgConfirm({title:'切换协议框架 → '+esc(m.title||k),body:'切换后会停止全部组件、按新框架重新启动；本应用不会去启动或停止外部协议端，请确认它已经在运行；你的数据不会丢失。',okText:'切换',danger:true}))return;
  const tok=String((document.getElementById('exttok')||{}).value||'').trim();
  // 地址与富媒体方式随请求带上（输入框里的现值，可能还没点保存）：后端以它
  // 为准校验，切换时一并存下——不必先回卡片点一次保存
  const rb={backend:k,url:u,media_mode:String((document.getElementById('extmedia')||{}).value||'auto')};
  // 连接预设随切换一并带上（与 url / media_mode 同一做法：后端以它为准并存下）
  rb.preset=String((document.getElementById('extpreset')||{}).value||'');
  if(tok)rb.ws_token=tok;
  toast('正在切换框架并重启组件…');
  const r=await api('/api/backend-switch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(rb)}).catch(()=>({ok:false}));
  if(r&&r.ok){toast('已切换到 '+((B.backends||{})[k]||{}).title+'；启动结果见状态页');if(r.token_error)toast(r.token_error,false);setTimeout(function(){load();},600);}
  else toast('切换失败：'+(r&&r.error||'未知'),false);
  return;
 }
 if(!await dlgConfirm({title:'切换协议框架 → '+esc(m.title||k),body:'将停止全部组件并改用 '+esc(m.title||k)+'，然后自动按新框架启动。<br><br>'
  +esc(m.title||k)+' 的特点：'+(m.mechanism?esc(m.mechanism):'')+'<br>'
  +(k==='llonebot'?'切换后<b>群公告、表情回应、识图将不可用</b>（框架暂不支持）；需在 LLOneBot 管理页重新扫码登录机器人 QQ。':'切换回 NapCat 需要 QQ 版本与其兼容（配合版本锁定）。')
  +'<br><br>你的所有数据（人设/记忆/群设置/插件）与框架无关，<b>不会丢失</b>，随时可切回。确认切换？',okText:'切换',danger:true}))return;
 if(k==='llonebot'&&!B.llonebot_installed){toast('请先安装 LLOneBot（下方安装区）',false);return;}
 toast('正在切换框架并重启组件…');
 const r=await api('/api/backend-switch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({backend:k})}).catch(()=>({ok:false}));
 if(r&&r.ok){toast('已切换到 '+((B.backends||{})[k]||{}).title+'；启动结果见状态页');setTimeout(function(){load();},600);}
 else toast('切换失败：'+(r&&r.error||'未知'),false);
}
// 外部 OneBot 设置卡片（WP-26b）：保存 / 测试连接 / 地址的前端预检。
function extUrlBad(u){
 // 与后端 C.onebot_ws_url_error 同一口径的前端预检：scheme 只认 ws:// 或
 // wss://、必须有主机、不带用户信息与片段、全文只许可见 ASCII；端口写错
 // 时 new URL 直接解析失败。真正的校验以后端为准，这里只挡明显没填好的。
 const s=String(u||'').trim();
 if(!s)return true;
 if(!/^ws:\/\//i.test(s)&&!/^wss:\/\//i.test(s))return true;
 for(let i=0;i<s.length;i++){const c=s.charCodeAt(i);if(c<0x21||c>0x7E)return true;}
 let p;
 try{p=new URL(s);}catch(e){return true;}
 const proto=String(p.protocol||'').toLowerCase();
 if(proto!=='ws:'&&proto!=='wss:')return true;
 if(!p.hostname)return true;
 if(p.username||p.password||p.hash)return true;
 return false;
}
// 连接预设（WP-29）：只做三件事——选 SnowLuma 且地址框为空时预填默认地址
//（非空＝用户填过，不动）、显隐预设说明块、标脏（与其它字段一致：改了要点保存才存）。
function extPresetChange(){
 const v=String((document.getElementById('extpreset')||{}).value||'');
 const u=document.getElementById('exturl');
 if(v==='snowluma'&&u&&!String(u.value||'').trim())u.value='ws://127.0.0.1:3003';
 const n=document.getElementById('extpnote');if(n)n.style.display=(v==='snowluma')?'':'none';
 if(typeof dirtyOn==='function')dirtyOn(document.getElementById('extpreset'),'extsavebtn');
}
async function extSave(){
 const B=__BE.data||{};
 const url=String((document.getElementById('exturl')||{}).value||'').trim();
 const tok=String((document.getElementById('exttok')||{}).value||'').trim();
 const media=String((document.getElementById('extmedia')||{}).value||'auto');
 const preset=String((document.getElementById('extpreset')||{}).value||'');
 const body={url:url,media_mode:media,preset:preset};
 if(tok)body.token=tok;
 const r=await api('/api/external-ws-save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}).catch(()=>({ok:false}));
 if(!(r&&r.ok)){toast((r&&r.error)||'保存失败',false);return;}
 toast('已保存');
 const st=document.getElementById('exttokstate');if(st)st.textContent=(r.token_set?'已设置':'未设置');
 if(typeof dirtyOff==='function')dirtyOff('extsavebtn');
 // 已经在用外部协议端时，改了地址或填了令牌就立刻按新设置重连，无需重启
 if(B.current==='external_ws'&&(url!==String(B.external_url||'')||tok)){
  await api('/api/ws-reconnect',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false}));
  toast('正在按新设置重新连接');
 }
 setTimeout(function(){load();},600);
}
async function extTest(){
 const url=String((document.getElementById('exturl')||{}).value||'').trim();
 const tok=String((document.getElementById('exttok')||{}).value||'').trim();
 const r=await api('/api/onebot-test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:url,token:tok})}).catch(()=>({ok:false}));
 if(r&&r.ok)toast('连接成功');
 else toast((r&&r.error)||'连接失败',false);
}
async function wsReconnect(){
 const r=await api('/api/ws-reconnect',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false}));
 if(r&&r.ok)toast('已触发重新连接');
 else toast((r&&r.error)||'重连失败',false);
 setTimeout(function(){load();},800);
}

async function vPersonas(){
 if(__PS_TAB==='style')return vFile('style');
 const [d,pr,gnr,fnr]=await Promise.all([
  api('/api/personas'),
  api('/api/persona-routes').catch(()=>({routes:[]})),
  api('/api/group-names').catch(()=>({names:{}})),
  api('/api/friend-names').catch(()=>({names:{}})),
 ]);
 window._prNames={g:(gnr&&gnr.names)||{},f:(fnr&&fnr.names)||{}};
 const opts=(d.names||[]).map(n=>`<option value="${esc(n)}" ${n===d.active?'selected':''}>${esc(n)}</option>`).join('');
 window._prPersonaNames=d.names||[];
 $('#view').innerHTML=__psTabBar()+head('多人设管理与全局通用设定')+saveHint('长文本需点所在卡片的「保存」按钮生效（按钮只保存该卡片）；未保存的修改以蓝色边框标记，切换人设或离开本页会提示。')+
 `<div class="card"><div class="k">全局通用设定（所有人设共用：主人是谁、通用禁忌等，跨人设生效）</div>
  <textarea id="gedit" style="min-height:150px;margin-top:8px" oninput="dirtyOn(this,'bsaveg')">${esc(d.global||'')}</textarea>
  <button class="act" id="bsaveg" disabled onclick="saveGlobal()">保存全局设定</button></div>
 <div class="card"><div class="k">人设列表（当前激活：<b style="color:var(--fg-strong)">${esc(d.active||'无')}</b>，切换即时生效）</div>
  <div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <select id="psel">${opts}</select>
   <button class="act ghost" onclick="switchPersona()">切换到此设</button>
   <button class="act ghost" onclick="renamePersona()">重命名</button>
   <button class="act ghost" onclick="dupPersona()">创建副本</button>
   <button class="act ghost" onclick="newPersona()">新建</button>
   <button class="act ghost" onclick="personaImport()">导入…</button>
   <button class="act ghost" onclick="personaMigrate()">生成迁移指令</button>
   <button class="act ghost danger" onclick="delPersona()">删除</button>
  </div>
  <div class="k" style="margin-top:6px">「创建副本」复制一份当前人设（含它的风格卡）为「原名 副本」——调人设/风格前先建一份，改坏了随时切回来。</div>
  <div class="k" style="margin-top:10px">人设内容（<span id="pname">${esc(d.active||'')}</span>）</div>
  <textarea id="pedit" style="margin-top:6px" oninput="dirtyOn(this,'bsavep')">${esc(d.text||'')}</textarea>
  <button class="act" id="bsavep" disabled onclick="savePersona()">保存当前编辑的人设</button></div>
 <div class="card"><div class="k" style="margin-bottom:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">分对象人设<span class="badge" style="background:var(--tint);color:var(--dim)">对不同的人，展现不同的一面</span></div>
  <div class="k" style="margin-bottom:8px">为特定的私聊对象或群单独指定人设（例如：私聊主人=贴心人设，某群=高冷人设）。<b>没有列出的对象一律用上面的全局激活人设</b>；修改全局激活人设不会影响这里单独设置过的对象。<b>记忆是全机器人共用的</b>——她记得所有人说过的事，只是对不同人展现不同的一面。</div>
  <div class="chain" id="proutes">${routeRows(pr)}</div>
  <div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <select id="prtype"><option value="private">私聊对象（QQ 号）</option><option value="group">群（群号）</option></select>
   <input id="prid" placeholder="QQ 号 / 群号" style="width:150px">
   <select id="prpersona">${opts}</select>
   <button class="act" onclick="prAdd()">添加分对象人设</button>
  </div>
  <div class="k" style="margin-top:6px">匹配规则：私聊按对方 QQ 精确匹配；群按群号精确匹配。同一对象同时命中时私聊优先（互不冲突）。删除/重命名上方人设时，这里的设置会自动同步或清理。</div></div>`;
 const sel=$('#psel');_pSelPrev=sel.value;
 sel.onchange=async()=>{
  if($('#pedit').classList.contains('dirty')&&!await dlgConfirm({title:'未保存的修改',body:'当前人设有未保存的修改，放弃并切换？',okText:'放弃并切换',danger:true})){sel.value=_pSelPrev;return}
  _pSelPrev=sel.value;
  const r=await api('/api/personas/detail?name='+encodeURIComponent(sel.value));
  $('#pedit').value=r.text||'';$('#pname').textContent=sel.value;
  $('#pedit').classList.remove('dirty');$('#bsavep').disabled=true;
 };
}
function routeRows(d){
 const pr=(d.routes||[]);
 if(!pr.length)return '<div class="k" style="padding:6px 2px">暂无分对象设置（所有对象都用上面的全局激活人设）</div>';
 return pr.map(r=>{
  const [t,id]=String(r.key).split(':');
  const nm=t==='group'?(window._prNames.g[id]||''):(window._prNames.f[id]||'');
  const opts=(window._prPersonaNames||[]).map(n=>`<option value="${esc(n)}" ${n===r.persona?'selected':''}>${esc(n)}</option>`).join('');
  return `<div class="row"><span class="no">${t==='group'?'👥':'💬'}</span>
   <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(nm)}">${esc(nm||'（名字未获取）')} <span class="k mono">${esc(id)}</span></span>
   <select onchange="prUpdate('${esc(r.key)}',this.value)">${opts}</select>
   <button class="act ghost danger" onclick="prDel('${esc(r.key)}')">删除</button></div>`;
 }).join('');
}
async function prSave(routes,okMsg){
 const r=await saveKV('/api/persona-routes/save',{routes:routes},okMsg);
 if(r.ok!==false)load()}
async function prAdd(){
 const t=document.getElementById('prtype').value,id=document.getElementById('prid').value.trim();
 if(!/^\d{5,12}$/.test(id)){toast('请输入正确的 QQ 号 / 群号（5-12 位数字）',false);return}
 const persona=document.getElementById('prpersona').value;
 const cur=(await api('/api/persona-routes').catch(()=>({routes:[]}))).routes||[];
 if(cur.some(x=>x.key===t+':'+id)){toast('该对象已有分对象人设（可在列表里直接改）',false);return}
 prSave(cur.concat([{key:t+':'+id,persona:persona}]),'已为该对象设置专属人设（即时生效）')}
async function prUpdate(key,persona){
 const cur=(await api('/api/persona-routes').catch(()=>({routes:[]}))).routes||[];
 prSave(cur.map(x=>x.key===key?{key:key,persona:persona}:x),'该对象的人设已更新（即时生效）')}
async function prDel(key){
 if(!await dlgConfirm({title:'移除分对象人设',body:'移除后，该对象将回落使用全局激活人设。',okText:'移除'}))return;
 const cur=(await api('/api/persona-routes').catch(()=>({routes:[]}))).routes||[];
 prSave(cur.filter(x=>x.key!==key),'已移除（该对象回落全局激活人设）')}
let _pSelPrev='';
async function saveGlobal(){const r=await saveKV('/api/personas/global',{text:$('#gedit').value},'全局设定已保存（即时生效）');if(r.ok!==false)dirtyOff('bsaveg')}
async function switchPersona(){if(!await dirtyGuard())return;const n=$('#psel').value;await api('/api/personas/switch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n})});toast('已切换到「'+n+'」（即时生效）');load()}
async function newPersona(){if(!await dirtyGuard())return;const n=await dlgPrompt({title:'新建人设',body:'输入新人设名称：',placeholder:'如：智谱娘·傲娇',okText:'创建'});if(!n)return;await api('/api/personas/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n,text:'# 人设：'+n+String.fromCharCode(10)+String.fromCharCode(10)+'- 身份：'+String.fromCharCode(10)+'- 性格：'+String.fromCharCode(10)+'- 说话基准：'+String.fromCharCode(10)})});toast('已创建「'+n+'」');load()}
async function delPersona(){if(!await dirtyGuard())return;const n=$('#psel').value;if(!n)return;if(!await dlgConfirm({title:'删除人设',body:'确认删除人设「'+n+'」？删除后不可恢复。',okText:'删除',danger:true}))return;const r=await api('/api/personas/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n})});if(r.ok===false){toast(r.error||'删除失败',false);return}toast('已删除');load()}
async function renamePersona(){
 if(!await dirtyGuard())return;
 const n=$('#psel').value;if(!n)return;
 const nn=await dlgPrompt({title:'重命名人设',body:'将「'+n+'」重命名为：',value:n,okText:'重命名'});if(!nn||nn===n)return;
 const r=await api('/api/personas/rename',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n,new_name:nn})});
 if(r.ok===false){toast(r.error||'重命名失败',false);return}
 toast('已重命名为「'+nn+'」'+((r.moved&&r.moved.length)?'（已同步：'+r.moved.join('、')+'）':''));load()}
async function savePersona(){const n=$('#psel').value;const t=$('#pedit').value;const r=await saveKV('/api/personas/save',{name:n,text:t},'人设「'+n+'」已保存（即时生效）');if(r.ok!==false)dirtyOff('bsavep')}
async function dupPersona(){
 if(!await dirtyGuard())return;
 const n=$('#psel').value;if(!n)return;
 const nn=await dlgPrompt({title:'创建人设副本',body:'将「'+n+'」复制为（默认加「副本」后缀）：',value:n+' 副本',okText:'创建副本'});
 if(!nn||nn===n)return;
 const r=await api('/api/personas/dup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n,new_name:nn})});
 if(r.ok===false){toast(r.error||'创建副本失败',false);return}
 toast('已创建副本「'+nn+'」（含其风格卡）；在列表里选中即可切换使用');
 load();
}
async function personaImport(){
 if(!await dirtyGuard())return;
 const p=await api('/api/personas/pick-import',{method:'POST'}).catch(()=>({file:''}));
 const f=(p&&p.file)||'';
 if(!f){toast('未选择文件',false);return}
 const r=await api('/api/personas/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:f})});
 if(r.ok===false){toast(r.error||'导入失败',false);return}
 toast(r.message||('导入 '+r.count+' 个'));load()}
async function personaMigrate(){
 const r=await api('/api/personas/migrate-cmd').catch(()=>null);
 const cmd=(r&&r.command)||'';
 if(!cmd){toast('生成失败',false);return}
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog" style="max-width:560px"><h3>一键迁移指令</h3>'
  +'<div class="dlg-body">把下面这段发给另一台电脑上正在运行的机器人控制台/Agent 会话，它会把那边的人设/记忆写到本机数据目录，机器人重启即完成迁移：</div>'
  +'<textarea id="migcmd" readonly style="width:100%;min-height:170px;margin-top:10px;font-family:monospace;font-size:12px">'+esc(cmd)+'</textarea>'
  +'<div class="dlg-btns"><button class="act ghost">关闭</button><button class="act">复制指令</button></div></div>';
 document.body.appendChild(m);
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onclick=ev=>{if(ev.target===m)close()};
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  const ta=document.getElementById('migcmd');ta.select();
  try{await navigator.clipboard.writeText(ta.value);toast('已复制，去发给那边的 Agent 吧')}catch(e){document.execCommand('copy');toast('已复制')}
  }}
async function vFile(kind){
 let d=await api('/api/file?kind='+kind);
 const ev=await api('/api/evolved');
 if(kind==='style'){
  const st=await api('/api/style/targets',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({targets:[]}));
  window._stTargets=(st.targets||[]);
  const sel=window._stSel||(st.active&&window._stTargets||[]).length?window._stSel:null;
  // 初始读选中目标的文本（默认当前激活人设；无则全局）
  const initial=window._stSel||st.active||'_global_';
  const tr=await api('/api/style/read',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:initial})}).catch(()=>({text:''}));
  d={text:tr.text||''};
  window._stSel=initial;
 }
 let evHtml='';
 if(kind==='style'){
  const mx=ev.max_notes||30;
  const inj=ev.inject_notes||12;
  const rows=(ev.personas||[]).map(p=>{
   const all=(p.notes||[]);
   const per=10, pages=Math.max(1,Math.ceil(all.length/per));
   const pg=Math.min(window['_evPg_'+p.name]||1,pages);
   const shown=all.slice((pg-1)*per,pg*per);
   const stLabel={candidate:'候选',active:'生效',retired:'已停用'};
   const notesHtml=all.length
    ?('<div class="k" style="margin-top:8px">'+shown.map(n=>'- '+esc(n.note||'')+' <span style="opacity:.75">（'+(stLabel[n.status]||n.status||'生效')+(n.kind==='lesson'?' · 教训':'')+'，+'+(n.pos||0)+' / -'+(n.neg||0)+(n.uses?' · 注入'+n.uses+'次':'')+'）</span>').join('<br>')+'</div>'
      +(pages>1?'<div style="display:flex;gap:8px;align-items:center;margin-top:6px"><button class="act ghost" style="margin:0;padding:2px 10px;font-size:12px" onclick="evPage(\''+esc(p.name)+'\','+(pg-1)+')" '+(pg<=1?'disabled':'')+'>上一页</button><span class="k">第 '+pg+'/'+pages+' 页（共 '+all.length+' 条，注入最新 '+inj+' 条）</span><button class="act ghost" style="margin:0;padding:2px 10px;font-size:12px" onclick="evPage(\''+esc(p.name)+'\','+(pg+1)+')" '+(pg>=pages?'disabled':'')+'>下一页</button></div>':''))
    :'<div class="k" style="margin-top:6px">（尚无积累：机器人每 6 次回复会自动从群聊中提炼 1-2 条风格观察）</div>';
   const clearBtn=all.length
    ?'<button class="act ghost" style="color:var(--err)" data-pname="'+esc(p.name)+'" onclick="clearEvolved(this.dataset.pname)">清空</button>'
    :'';
   return '<div class="card">'
    +'<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">'
    +'<b>'+esc(p.name)+'</b>'+(p.active?'<span class="badge b-ok">当前人设</span>':'')
    +'<label><input type="checkbox" '+(p.enabled?'checked':'')+' data-pname="'+esc(p.name)+'" onchange="toggleEvolved(this.dataset.pname,this.checked)"> 启用自进化</label>'
    +'<span class="k mono">'+all.length+' 条观察</span>'+clearBtn
    +'</div>'+notesHtml+'</div>';
  }).join('');
  const injTok=Math.round(inj*35);
  evHtml='<div class="card"><div class="k">自进化风格（绑定人设：机器人聊天中自动积累表达经验，注入到对应人设的提示词；可随时开关/清空，与人设卡叠加生效）<br>'
   +'用聊天反馈筛选 <input type="checkbox" '+(ev.feedback_enabled?'checked':'')+' onchange="saveKVLoad(\'/api/app-config\',{evolve_feedback_enabled:this.checked},this.checked?\'已开启：新观察先记为候选，攒够正反馈才生效、连续负反馈停用，注入只带生效的\':\'已关闭：全部观察照旧注入（行为同从前）\')">　'
   +'保留上限 <input type="number" min="30" max="300" step="10" value="'+mx+'" style="width:64px" onchange="saveEvMax(this.value)"> 条（30–300；只影响存档保留与回看，上限满了自动挤掉最旧的）　'
   +'注入 <input type="number" min="4" max="40" step="1" value="'+inj+'" style="width:56px" onchange="saveEvInj(this.value)"> 条（4–40；生效封顶 '+ (ev.active_max||20) +' 条）</div>'
   +'<div class="k" style="margin-top:4px">⚠ <b>注入条数直接影响消耗</b>：每条观察 ≈35 token，注入 '+inj+' 条 ≈ '+injTok+' token/条回复。调高=她带着更多积累说话（语气更稳定），但每次回复都更贵、更慢；过多的旧观察也可能和当前话题不搭。调低则反之。改完即时生效。</div>'
   +'<div style="margin-top:10px">'+(rows||'<i class="k">暂无人设</i>')+'</div></div>';
 }
 $('#view').innerHTML=__psTabBar()+head('说话风格卡（0.5.10 起按人设独立：每张人设可以有自己的语言底子；全局风格叠加到所有人设，与自进化叠加生效）')+saveHint('风格卡内容需点「保存」按钮生效（只保存当前选中目标）；未保存的修改以蓝色边框标记，切换目标会提示。')+evHtml+
  `<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <b>编辑目标</b><select id="stsel">${(window._stTargets||[]).map(t=>'<option value="'+esc(t.id)+'" '+(t.id===window._stSel?'selected':'')+'>'+esc(t.label)+(t.has_card?' ✓卡':'')+(t.evolved?' ✦自进化'+t.ev_count:'')+'</option>').join('')}</select>
   <span class="k" id="ststate"></span>
   <span style="margin-left:auto;display:flex;gap:6px">
    <button class="act ghost" onclick="stDup()">复制风格到…</button>
    <button class="act ghost" onclick="stClear()">清空此目标风格</button></span></div>
  <div class="k" style="margin-top:4px">标记含义：「✓卡」= 该目标有自己的<b>风格卡</b>（下面文本框，留空=回退全局风格）；「✦自进化」= 该目标积累了<b>自进化观察</b>（上方卡片，独立于风格卡叠加生效，在自进化卡里管理）。两者可以同时有。</div>
  <textarea id="fedit" style="margin-top:10px" oninput="dirtyOn(this,'bsavef')">${esc(d.text||'')}</textarea>
  <div><button class="act" id="bsavef" data-kind="${kind}" disabled onclick="saveFile(this.dataset.kind)">保存「<span id="stsave-name">${esc((((window._stTargets||[]).find(t=>t.id===window._stSel))||{}).label||'')}</span>」的风格卡</button></div></div>`;
 // 目标切换：未保存守卫 + 加载该目标文本
 const stsel=$('#stsel');
 let _stPrev=stsel.value;
 stsel.onchange=async()=>{
  if($('#fedit').classList.contains('dirty')&&!await dlgConfirm({title:'未保存的修改',body:'当前风格卡有未保存的修改，放弃并切换目标？',okText:'放弃并切换',danger:true})){stsel.value=_stPrev;return}
  _stPrev=stsel.value;
  const r=await api('/api/style/read',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:stsel.value})});
  $('#fedit').value=r.text||'';$('#fedit').classList.remove('dirty');$('#bsavef').disabled=true;
  $('#stsave-name').textContent=(window._stTargets||[]).find(t=>t.id===stsel.value)?.label||stsel.value;
 };
}
async function stDup(){
 const from=$('#stsel').value;
 const to=await dlgPrompt({title:'复制风格到…',body:'把「'+((window._stTargets||[]).find(t=>t.id===from)||{}).label+'」的风格卡复制到（输入目标名：人设名或 _global_）：',placeholder:'如：智谱娘·傲娇 或 _global_',okText:'复制'});
 if(!to)return;
 const r=await api('/api/style/dup-old',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:to})});
 if(r.ok===false){toast(r.error||'复制失败',false);return}
 toast('已复制到「'+to+'」（该目标此前为空时生效）；切换目标查看');
 load();
}
async function stClear(){
 const from=$('#stsel').value;
 if(!await dlgConfirm({title:'清空「'+((window._stTargets||[]).find(t=>t.id===from)||{}).label+'」的风格卡？',body:'清空后该目标回退到全局风格（或无风格）。可先「复制风格到…」留底。',okText:'清空',danger:true}))return;
 const r=await saveKV('/api/file?kind=style',{target:from,text:''},'已清空（回退全局/无风格）');
 if(r.ok!==false){$('#fedit').value='';dirtyOff('bsavef')}
}
async function toggleEvolved(name,on){await api('/api/evolved/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name,enabled:on})});toast('「'+name+'」自进化已'+(on?'启用':'停用')+'（已生效）');load()}
function evPage(name,pg){window['_evPg_'+name]=pg;load()}
async function saveEvMax(v){
 const n=Math.max(30,Math.min(300,parseInt(v)||30));
 await saveKV('/api/app-config',{evolved_max_notes:n},'自进化保留上限已设为 '+n+' 条（即时生效；只影响存档，不影响每条回复的 token）');
 load();
}
async function saveEvInj(v){
 const n=Math.max(4,Math.min(40,parseInt(v)||12));
 await saveKV('/api/app-config',{evolved_inject_notes:n},'自进化注入条数已设为 '+n+' 条（即时生效，约 '+Math.round(n*35)+' token/条回复）');
 load();
}
async function clearEvolved(name){if(!await dlgConfirm({title:'清空风格观察',body:'清空「'+name+'」的全部风格观察？',okText:'清空',danger:true}))return;await api('/api/evolved/clear',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name})});toast('已清空');load()}
async function saveFile(kind){
 if(kind==='style'){
  const t=$('#fedit').value;
  const target=window._stSel||'_global_';
  const label=((window._stTargets||[]).find(x=>x.id===target)||{}).label||target;
  const r=await saveKV('/api/file?kind=style',{target:target,text:t},'「'+label+'」风格卡已保存（agent 下一轮生效）');
  if(r.ok!==false){dirtyOff('bsavef');load()}
  return;
 }
 const t=$('#fedit').value;const r=await saveKV('/api/file?kind='+kind,{text:t},'已保存（agent 下一轮生效）');if(r.ok!==false)dirtyOff('bsavef')}
async function vDevCtrl(){
 const [c,code,fl]=await Promise.all([
  api('/api/app-config').catch(()=>({})),
  api('/api/devctrl-code').catch(()=>({code:'',expires_in:0})),
  api('/api/devctrl-flow').catch(()=>({flow:{}})),
 ]);
 window._flow=(fl.flow||{});
 const on=!!c.device_ctrl_enabled;
 const on2fa=!!(c.owner_auth_code_enabled??c.device_ctrl_2fa??true);
 const winMin=Math.max(1,Math.min(1440,Math.round((window._flow.auth_window_sec||120)/60)));
 window._pdDirs=(c.device_ctrl_protected_dirs||[]).slice();
 $('#view').innerHTML=head('设备操控（高危功能：让机器人搜索/读取/发送你电脑上的文件）')+saveHint('仅限主人 QQ · 结果只发私聊 · 保护目录不可触达 · 授权码一次一换')+
 `<div class="card" style="border:1px solid ${on?'var(--err)':'var(--border)'}">
  <label class="master" style="margin-bottom:10px"><input type="checkbox" id="devon" ${on?'checked':''} onchange="toggleDevCtrl(this.checked)">
   <span><b>启用设备操控</b><div class="k" style="margin-top:3px">⚠ 开启后主人可从 QQ 远程搜索/读取/发送电脑文件。默认关闭，开启需二次确认。</div></span></label>

  <div style="margin-top:14px;padding:14px;border:2px solid ${on?'var(--err)':'var(--line)'};border-radius:10px;text-align:center">
   <div class="k" style="margin-bottom:6px">当前动态授权码（使用后自动换新）</div>
   <div id="devcode" style="font-size:36px;font-weight:700;letter-spacing:8px;font-family:monospace;color:${on&&on2fa?'var(--err)':'var(--dim)'}">${on&&on2fa?esc(code.code||'------'):(on?'——':'------')}</div>
   <div class="k" style="margin-top:6px">${!on?'功能未启用':(!on2fa?'授权码已关闭：主人一句话直接执行（仍仅限主人；界面的红色二次确认不受影响）':(code.code?'有效期剩 <span id="devleft">'+Math.max(0,code.expires_in||0)+'</span> 秒 · 用完即换新（本页自动同步） · 也可手动刷新':'获取授权码失败'+(code.error?'：'+esc(code.error):'（agent 未运行？）')))}</div>
   ${on&&on2fa?'<button class="act ghost" style="margin-top:8px" onclick="refreshDevCode()">刷新授权码</button>':''}
  </div>

  <div class="k" style="margin-top:14px;margin-bottom:6px">使用流程</div>
  <div class="k" style="line-height:1.8">
   ① 主人在 QQ 里表达要操作电脑的意图（如「去电脑上找个文档」「设备操控」）<br>
   ② 机器人回应，等待授权码<br>
   ③ 主人把上方显示的 6 位授权码发给机器人（直接发数字，或夹在话里如「授权码是123456」都行）<br>
   ④ 验证通过后 ${winMin} 分钟内像平时聊天一样用自然语言指挥机器人操作电脑（找文件 / 发文件 / 看目录 / 联网查，它会保持人设多轮执行并汇报；结果只发私聊）
  </div>

  <div class="k" style="margin-top:14px;margin-bottom:6px">安全设置</div>
  <label class="master" style="margin-bottom:8px"><input type="checkbox" ${on2fa?'checked':''} onchange="saveKVLoad('/api/app-config',{owner_auth_code_enabled:this.checked?1:0},'危险操作需要授权码：已'+(this.checked?'开启':'关闭'))">
   <span><b>危险操作需要授权码</b><div class="k" style="margin-top:3px">勾选后，设备操控的危险动作（打开文件、结束进程）要先取 6 位授权码；取消勾选后主人一句话就能直接执行。别人无论如何都不能操控。界面上的红色二次确认不受这个开关影响</div></span></label>
  <label class="master" style="margin-bottom:8px"><input type="checkbox" ${c.device_ctrl_open_allow_exe?'checked':''} onchange="saveKVLoad('/api/app-config',{device_ctrl_open_allow_exe:this.checked?1:0},'已'+(this.checked?'开启':'关闭')+'：允许「打开」动作启动程序和脚本')">
   <span><b>允许『打开』动作启动程序和脚本</b><div class="k" style="margin-top:3px">默认只打开文档、图片、音视频、文件夹和网页。开启后，模型可以让电脑打开任意程序，包括被群消息或网页内容诱导的情况</div></span></label>
  <label class="master"><input type="checkbox" id="devact" ${c.device_ctrl_actions?'checked':''} onchange="toggleDevActions(this.checked)">
   <span><b style="color:var(--err)">动作执行（打开/关闭程序）</b><div class="k" style="margin-top:3px">开启后机器人在授权窗口内可以真的操作电脑：打开程序/文件/网址（如「打开QQ」「打开B站」）、列出已装应用、按名关闭程序（系统关键进程除外）。不开启则只能浏览文件（找/读/发/列目录/联网查）。开启需二次确认</div></span></label>

  <div class="k" style="margin-top:10px;margin-bottom:6px">额外保护目录（这些目录下的文件永远不会被搜索/读取/发送）</div>
  <div id="pdlist"></div>
  <div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">
   <button class="act ghost" style="margin:0" onclick="addPdDir()">＋ 添加目录（选择文件夹）</button>
   <button class="act ghost" style="margin:0" onclick="addPdDirManual()">手动输入路径</button>
   <button class="act" style="margin:0" onclick="saveDevDirs()">保存保护目录</button>
  </div>
  <div class="k" style="margin-top:6px">系统目录自动保护：Windows / Program Files / ProgramData / AppData（不可移除）</div>
 </div>
 <div class="card"><div class="k" style="margin-bottom:8px">授权流程自定义</div>
  <div class="k" style="margin-bottom:6px">触发方式</div>
  <label style="display:block;margin:4px 0"><input type="radio" name="fltmode" value="auto" ${(window._flow.trigger_mode||'auto')==='auto'?'checked':''}> 自主判断（默认）<span class="k">：机器人自己判断当前对话是否在要求操作本机文件（关键词+意图规则，拿不准时用一次极小模型判定）</span></label>
  <label style="display:block;margin:4px 0"><input type="radio" name="fltmode" value="keyword" ${window._flow.trigger_mode==='keyword'?'checked':''}> 仅关键词触发<span class="k">：只有消息包含下列关键词才发起授权</span></label>
  <div style="margin-top:8px"><div class="k" style="margin-bottom:4px">触发关键词（中英文逗号/顿号/空格分隔均可；两种模式下都会先匹配）</div>
  <input id="flkw" value="${esc((window._flow.keywords||[]).join(', '))}" style="width:100%"></div>
  <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--line)">
   <label class="master"><input type="checkbox" id="fltuse" ${(window._flow.use_custom_text!==false)?'checked':''} onchange="flTextToggle(this.checked)">
    <span><b>启用自定义文案</b><div class="k" style="margin-top:3px">勾选=下方文案优先生效（占位符自动替换）；不勾选=机器人根据当前人设自己即兴发挥这些话术（授权/验证/提醒功能完全不变，只是说法由 AI 按人设现编）</div></span></label>
   <div id="fltexts" style="${(window._flow.use_custom_text!==false)?'':'opacity:.45;pointer-events:none'}">
   <div style="margin-top:10px"><div class="k" style="margin-bottom:4px">申请授权码文本（可用占位符 {owner} 主人昵称 / {bot} 机器人自称）</div>
   <textarea id="flask" style="min-height:80px">${esc(window._flow.ask_text||'')}</textarea></div>
   <div style="margin-top:10px"><div class="k" style="margin-bottom:4px">验证成功文本（占位符 {owner} {bot} {mins} 授权分钟数）</div>
   <textarea id="flok" style="min-height:80px">${esc(window._flow.ok_text||'')}</textarea></div>
   <div style="margin-top:10px"><div class="k" style="margin-bottom:4px">验证失败文本（占位符 {owner}）</div>
   <input id="flfail" value="${esc(window._flow.fail_text||'')}" style="width:100%"></div>
   <div style="margin-top:10px"><div class="k" style="margin-bottom:4px">授权码过期文本 / 窗口临近结束提醒文本（占位符 {left} 剩余秒数；提醒只在剩余不到 1 分钟时发一次，不再每条刷屏）</div>
   <textarea id="flexp" style="min-height:60px">${esc(window._flow.expired_text||'')}</textarea></div>
   <input id="fldone" value="${esc(window._flow.done_text||'')}" style="width:100%;margin-top:6px"></div>
   </div></div>
  <div style="margin-top:10px"><label>授权窗口 <input id="flwin" type="number" min="1" max="1440" value="${winMin}" style="width:80px"> 分钟（1–1440，最长 24 小时）</label></div>
  <div class="k" style="margin-top:8px">进入操控模式后机器人会保持人设和你互动，用自然语言指挥即可（找文件/发文件/看目录/联网查都支持）；操作过程是多轮工具循环，复杂任务可以一步步来。</div>
  <div style="margin-top:12px;display:flex;gap:8px"><button class="act" onclick="saveFlow()">保存流程设置</button>
  <button class="act ghost" onclick="resetFlow()">恢复默认</button></div>
 </div>`;
 renderPdList();
 if(on&&on2fa&&code.code)devCodeStart(code.expires_in);
}
function flTextToggle(on){const el=document.getElementById('fltexts');if(el){el.style.opacity=on?'':'0.45';el.style.pointerEvents=on?'':'none'}}
async function saveFlow(){
 const mode=(document.querySelector('input[name=fltmode]:checked')||{}).value||'auto';
 const body={trigger_mode:mode,
  keywords:document.getElementById('flkw').value,
  use_custom_text:document.getElementById('fltuse').checked,
  ask_text:document.getElementById('flask').value,
  ok_text:document.getElementById('flok').value,
  fail_text:document.getElementById('flfail').value,
  expired_text:document.getElementById('flexp').value,
  done_text:document.getElementById('fldone').value,
  auth_window_sec:Math.max(1,Math.min(1440,parseInt(document.getElementById('flwin').value)||1))*60};
 const r=await saveKV('/api/devctrl-flow',body,'授权流程已保存（即时生效）');
 if(r.ok!==false)load()}
async function resetFlow(){
 if(!await dlgConfirm({title:'恢复默认流程',body:'把所有触发方式与文案恢复为默认值？',okText:'恢复默认',danger:true}))return;
 const r=await saveKV('/api/devctrl-flow',{reset:true},'已恢复默认流程');
 if(r.ok!==false)load()}
function renderPdList(){
 const box=document.getElementById('pdlist');if(!box)return;
 const dirs=window._pdDirs||[];
 box.innerHTML=dirs.length?dirs.map((d,i)=>
  `<div class="row" style="margin-bottom:6px"><span class="mono" style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis">${esc(d)}</span>
   <button class="act ghost danger" style="margin:0" onclick="delPdDir(${i})">移除</button></div>`).join('')
  :'<i class="k">（暂无额外保护目录）</i>';
}
async function addPdDir(){
 const r=await api('/api/pick-dir',{method:'POST'});
 if(r.ok&&r.dir){(window._pdDirs=window._pdDirs||[]).push(r.dir);renderPdList()}
}
async function addPdDirManual(){
 const v=await dlgPrompt({title:'添加保护目录',body:'输入要保护的目录完整路径：',placeholder:'D:' + String.fromCharCode(92) + '私密文档',okText:'添加'});
 if(!v)return;
 (window._pdDirs=window._pdDirs||[]).push(v.trim());renderPdList()}
function delPdDir(i){(window._pdDirs||[]).splice(i,1);renderPdList()}
async function saveDevDirs(){
 const dirs=(window._pdDirs||[]).filter(Boolean);
 const r=await saveKV('/api/app-config',{device_ctrl_protected_dirs:dirs},'保护目录已保存（'+dirs.length+' 个）');
 if(r.ok!==false)load()}

async function refreshDevCode(){
 const r=await api('/api/devctrl-code',{method:'POST'});
 toast(r.ok?'授权码已刷新':'刷新失败',r.ok!==false);load()}

async function toggleDevActions(on){
 const box=document.getElementById('devact');
 if(on&&!await dlgConfirm({title:'开启动作执行',body:'⚠ 开启后机器人在授权窗口内可以直接打开/关闭你电脑上的程序、打开任意网址。已有保护：仅主人 QQ + 动态授权码 + 授权窗口限时 + 系统关键进程不可关闭 + 全程留日志。确定开启？',okText:'确认开启（我已了解风险）',danger:true})){
  if(box)box.checked=false;return}
 const r=await saveKV('/api/app-config',{device_ctrl_actions:on?1:0},on?'动作执行已开启（打开/关闭程序可用）':'动作执行已关闭（仅浏览文件）');
 if(r.ok===false){if(box)box.checked=!on;return}
 load()}

let _devCodeTimer=null;
function devCodeSync(){ // 静默拉码：更新 DOM 不整页重渲染（不丢流程编辑状态）
 return api('/api/devctrl-code').then(r=>{
  if(TAB!=='devctrl')return;
  const cc=document.getElementById('devcode');
  if(r&&r.code&&cc){cc.textContent=r.code;window._devExp=Date.now()/1000+(r.expires_in||0)}
 }).catch(()=>{})}
function devCodeStart(expIn){
 window._devExp=Date.now()/1000+(expIn||0);
 if(_devCodeTimer)clearInterval(_devCodeTimer);
 let tick=0;
 _devCodeTimer=setInterval(()=>{
  if(TAB!=='devctrl'){clearInterval(_devCodeTimer);_devCodeTimer=null;return}
  const el=document.getElementById('devleft');
  if(!el)return;
  let left=Math.max(0,Math.round((window._devExp||0)-Date.now()/1000));
  el.textContent=left;
  tick++;
  if(left<=0||tick%30===0){tick=0;devCodeSync()} // 过期拉新 / 30s 同步（码被使用会换新）
 },1000)}

function zcAllowKey(i){return (window._zcAllow||[])[i]||''}
function zcDate(ms){if(!ms)return'??';try{const d=new Date(Number(ms));return String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0')}catch(e){return'??'}}
function zcToggleProj(i,on){const p=(window._zcProjs||[])[i];if(!p)return;
 const cur=((window._zcCfg&&window._zcCfg.zcode_ctx_projects)||[]).slice();
 const at=cur.indexOf(p.key);
 if(on&&at<0)cur.push(p.key);
 if(!on&&at>=0)cur.splice(at,1);
 if(window._zcCfg)window._zcCfg.zcode_ctx_projects=cur;
 saveKVLoad('/api/app-config',{zcode_ctx_projects:cur},'允许使用的项目已保存（'+cur.length+' 个）')}
function zcScope(i,mode){const k=zcAllowKey(i);if(!k)return;
 const sc=Object.assign({},(window._zcCfg&&window._zcCfg.zcode_ctx_session_scope)||{});
 if(mode==='all')delete sc[k];else sc[k]=(Array.isArray(sc[k])?sc[k].slice():[]);
 if(window._zcCfg)window._zcCfg.zcode_ctx_session_scope=sc;
 saveKVLoad('/api/app-config',{zcode_ctx_session_scope:sc},mode==='all'?'该项目：全部会话可读':'该项目：只读勾选的会话（下面加载清单勾选）');
 if(mode==='pick')zcLoadSess(k)}
function zcToggleSess(i,sid,on){const k=zcAllowKey(i);if(!k)return;
 const sc=Object.assign({},(window._zcCfg&&window._zcCfg.zcode_ctx_session_scope)||{});
 const cur=(Array.isArray(sc[k])?sc[k].slice():[]);
 const at=cur.indexOf(String(sid));
 if(on&&at<0)cur.push(String(sid));
 if(!on&&at>=0)cur.splice(at,1);
 sc[k]=cur;
 if(window._zcCfg)window._zcCfg.zcode_ctx_session_scope=sc;
 saveKV('/api/app-config',{zcode_ctx_session_scope:sc},'会话范围已保存（'+cur.length+' 个会话）')}
function zcLoadSess(k){k=k||'';if(!k)return;
 api('/api/zcode-ctx/sessions',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({project:k})})
  .then(r=>{window._zcSess=window._zcSess||{};window._zcSess[k]=(r&&r.sessions)||[];
   if(r&&r.ok===false)toast(r.error||'会话清单没取到',false);
   load()}).catch(()=>toast('会话清单没取到',false))}
function zcFilt(i,q){const k=zcAllowKey(i);window._zcFilt=window._zcFilt||{};window._zcFilt[k]=String(q||'');
 const box=document.getElementById('zcpick'+i);
 if(box){const sc=((window._zcCfg&&window._zcCfg.zcode_ctx_session_scope)||{})[k];
  box.innerHTML=zcSessPicker(i,Array.isArray(sc)?sc:[])}}
function zcSessPicker(i,picked){
 const k=zcAllowKey(i);
 const all=(window._zcSess&&window._zcSess[k])||null;
 if(!all)return '<div class="k" style="margin-top:6px"><button class="act ghost" onclick="zcLoadSess(zcAllowKey('+i+'))">加载会话清单</button>（只读标题与时间，不读对话内容）</div>';
 const q=(((window._zcFilt||{})[k])||'').toLowerCase();
 const rows=all.filter(s=>!q||String(s.title||'').toLowerCase().includes(q)||String(s.id||'').includes(q));
 const show=rows.slice(0,100);
 return '<div style="margin-top:6px"><input placeholder="过滤标题 / id" value="'+esc(q)+'" oninput="zcFilt('+i+',this.value)" style="width:220px">'
  +'<div style="margin-top:4px;max-height:220px;overflow:auto">'+(show.length?show.map(s=>'<label class="row" style="display:flex;gap:8px;align-items:center;margin:2px 0"><input type="checkbox" '+(picked.indexOf(String(s.id))>=0?'checked':'')+' onchange="zcToggleSess('+i+',\''+String(s.id)+'\',this.checked)"><span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis">'+esc(String(s.title||'（无标题）').slice(0,40))+'</span><span class="k" style="flex:none">'+zcDate(s.time_created)+' · '+(s.messages||0)+'条</span></label>').join(''):'<i class="k">没有匹配的会话</i>')+'</div>'
  +(rows.length>100?'<div class="k" style="margin-top:4px">（只显示最新 100 条，共 '+rows.length+' 条——用上面的过滤框缩小范围）</div>':'')
  +'<div class="k" style="margin-top:4px">已选 '+picked.length+' 个；选「只读指定」后一个都不勾＝这个项目一条会话都读不了。</div></div>'}
async function vZcode(){
 const [c,zs,zp]=await Promise.all([
  api('/api/app-config').catch(()=>({})),
  api('/api/zcode-status').catch(()=>({installed:false,running:false})),
  api('/api/zcode-ctx/projects',{method:'POST'}).catch(()=>({ok:false,projects:[]})),
 ]);
 const ok=!!(c.zcode_installed&&c.zcode_bridge_enabled);
 const dim=ok?'':'opacity:.5;pointer-events:none;';
 const sw=(key,on,label,desc,danger)=>`<label class="master" style="margin:6px 0">
  <input type="checkbox" ${on?'checked':''} onchange="saveKVLoad('/api/app-config',{${key}:this.checked?1:0},'已${on?'关闭':'开启'}：${label}')">
  <span><b${danger?' style="color:var(--err)"':''}>${label}</b><div class="k" style="margin-top:3px">${desc}</div></span></label>`;
 const projs=window._zcProjs=(zp&&zp.projects)||[];
 const allow=window._zcAllow=(c.zcode_ctx_projects||[]);
 window._zcCfg=c;
 const pj=projs.map((p,i)=>`<label class="row" style="display:flex;gap:8px;align-items:center;margin:3px 0">
   <input type="checkbox" ${allow.includes(p.key)?'checked':''} ${p.workspace?'':'disabled'} onchange="zcToggleProj(${i},this.checked)">
   <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis"><b>${esc(String(p.slug||p.key||''))}</b>　<span class="k">${p.workspace?esc(String(p.workspace)):'<span style="color:var(--dim)">未识别来源</span>'}</span></span>
   <span class="k" style="flex:none">记忆 ${p.mem_count||0} 条 · 会话 ${p.sessions||0}</span></label>`).join('')
  +'<div class="k" style="margin-top:4px">列表来自本机 ZCode 的项目记忆目录与会话库（只读名字与条数，不读内容）；「未识别来源」＝这个记忆目录对不上已知的工作区路径，没法按项目定位，勾选框已置灰（即使手工提交也会被忽略）。</div>';
 const scAll=(c.zcode_ctx_session_scope||{});
 const scopeRows=allow.map((k,i)=>{const p=projs.find(x=>x.key===k);
  const sc=scAll[k];
  const mode=(sc===undefined||sc===null)?'all':'pick';
  return `<div style="border-top:1px solid var(--line);margin-top:8px;padding-top:8px">
   <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap"><b style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis">${esc(String((p&&(p.slug||p.key))||k))}</b>
    <label style="display:flex;gap:4px;align-items:center"><input type="radio" name="zcs${i}" ${mode==='all'?'checked':''} onchange="zcScope(${i},'all')">全部会话</label>
    <label style="display:flex;gap:4px;align-items:center"><input type="radio" name="zcs${i}" ${mode==='pick'?'checked':''} onchange="zcScope(${i},'pick')">只读指定会话</label></div>
   <div id="zcpick${i}">${mode==='pick'?zcSessPicker(i,Array.isArray(sc)?sc:[]):''}</div></div>`}).join('')
  +'<div class="k" style="margin-top:6px">会话范围＝这个项目里机器人被允许读的会话集合；先在「允许使用的项目」勾上项目才会出现这一行。</div>';
 $('#view').innerHTML=head('ZCode 联动：装了 ZCode 的电脑，机器人会更强')+saveHint(_SAVE_HINT)+
 `<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:6px">
   ZCode 状态
   <span class="badge ${zs.installed?'b-ok':''}" style="${zs.installed?'':'background:var(--tint);color:var(--dim)'}">${zs.installed?'已安装':'未检测到 ZCode'}</span>
   <span class="badge ${zs.running?'b-ok':''}" style="${zs.running?'':'background:var(--tint);color:var(--dim)'}">${zs.running?'运行中':'未运行'}</span>
  </div>
  ${(!zs.installed)?'<div class="k" style="margin-top:8px;padding:10px;border:1px dashed var(--line2,var(--line));border-radius:8px;background:var(--tint)"><b>想装 ZCode？两步就好：</b><br>① 到 <a href="https://zcode.ai" target="_blank">zcode.ai</a> 下载 ZCode 并安装（免费）；<br>② 装好 ZCode 后，打开 ZCode → 在它的插件市场安装「QQ机器人」插件（或本地安装本项目 <span class="mono">plugins/</span> 目录）→ 回本页刷新，总开关即可打开。<br>不装也完全没关系——机器人所有核心功能都不依赖它。</div>':''}
  ${(zs.installed&&!zs.running)?'<div class="k" style="margin-top:8px">ZCode 已安装但当前未运行——打开 ZCode 后回本页刷新即可。</div>':''}
  <label class="master"><input type="checkbox" ${c.zcode_bridge_enabled&&c.zcode_installed?'checked':''} ${c.zcode_installed?'':'disabled'} onchange="saveKVLoad('/api/app-config',{zcode_bridge_enabled:this.checked?1:0},this.checked?'ZCode 联动已开启':'ZCode 联动已关闭')">
   <span><b>启用 ZCode 联动（总开关）</b><div class="k" style="margin-top:3px">机器人独立运行完全不受影响；开启后下面的联动能力可用。未安装 ZCode 时无法开启${c.zcode_installed?'':'（检测路径：~/.zcode 或 Program Files\\\\ZCode，安装后刷新本页）'}</div></span></label>
  <div class="k" style="margin-top:6px">在 ZCode 里通过 /qq-bot 技能 + qq-bot MCP 工具（qq_send / qq_notify / qq_task_done / qq_sticker_add 等）与本页联动。</div></div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">① 任务转交（收件箱）</div>
  ${sw('zcode_handoff_enabled',c.zcode_handoff_enabled,'允许「转交ZCode」指令','你私聊机器人发「转交ZCode：<任务>」，任务写进 ZCode 工作区收件箱（zcode-tasks/），打开 ZCode 用 /qq-bot 接手')}
  ${sw('zcode_return_enabled',c.zcode_return_enabled,'完成后自动回传 QQ','ZCode 侧完成回执（qq_task_done 或手动标记 .done）后，机器人一分钟内把结果转发到你 QQ，任务归档')}
  <div class="k" style="margin-top:4px">收件箱：D:\\ZCode\\workspaces\\qq-bot\\zcode-tasks\\（或 task_workspace 下）</div></div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">② ZCode → QQ 通知</div>
  ${sw('zcode_notify_enabled',c.zcode_notify_enabled,'允许 ZCode 发通知','ZCode 会话里的 AI 可用 qq_notify 把长任务进度/完成提醒发到你 QQ（前缀 [ZCode]）')}</div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">③ 每日复盘报告进 ZCode</div>
  ${sw('zcode_reports_enabled',c.zcode_reports_enabled,'复盘报告写入工作区','机器人每日复盘日报同步写到 BOT_REPORTS/ 目录；在 ZCode 里说「审阅机器人表现」，AI 读报告+日志产出人设微调/记忆清理建议，你确认后应用')}</div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">④ 表情包生产线</div>
  ${sw('zcode_sticker_enabled',c.zcode_sticker_enabled,'一键入库表情包','ZCode 里生成的图片可用 qq_sticker_add 直接入库机器人 _zcode 表情池；入库后机器人会自动补上画面描述（通常几分钟内），之后可以在聊天里使用。也会出现在「表情包」页的 ZCode 库里，可以同步到别的库')}</div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">⑤ ZCode 进程监控</div>
  ${sw('zcode_watch_enabled',c.zcode_watch_enabled,'退出/启动提醒','机器人盯 ZCode 进程：检测到 ZCode 退出（且之前运行超过 5 分钟）时 QQ 提醒你，防止长任务中断没人知道（每 60 秒检测）')}</div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">⑥ 定时 ZCode 任务</div>
  ${sw('zcode_cron_enabled',c.zcode_cron_enabled,'定时投递收件箱','私聊发「定时 HH:MM zcode <任务>」：到点自动把任务放进收件箱并 QQ 提醒你开 ZCode 接手（配合系统的定时任务体系）')}</div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">⑦ 主人上下文感知（隐私）</div>
  ${sw('zcode_context_enabled',c.zcode_context_enabled,'主动消息感知你在忙什么','开启后机器人主动发消息前会参考你最近在 ZCode 工作区活跃的项目目录（只读目录名和修改时间，不读文件内容、不读会话记录），关心更贴题。数据不出本机；介意请保持关闭',true)}</div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">⑧ 读 ZCode 项目上下文（隐私，默认全关）</div>
  <div class="k" style="margin-bottom:6px">三种能力各自独立开关、全部默认关。开启后机器人在<b>只有你（主人）的私聊</b>里可以查你允许的 ZCode 项目：读到的记忆与会话正文会发给模型服务商（用于生成回复）；往记忆里追加的每一条都要机器人先复述、你回复「确认」才会写入（这个确认关不掉）；读过项目内容的这一轮、以及之后十分钟内的同一私聊：机器人不写自己的长期记忆、不参与自进化；回复不会用『发到群』标记转发；这期间它要做的任何有外部影响的动作（发群、加定时任务等）都会先复述、等你回「确认」。</div>
  <div class="k" style="margin-bottom:6px">运行日志只记动作与条数；诊断用的上下文日志（默认开、页面可清空）会记下提示词全文——包括自动带进去的记忆索引标题，工具读到的正文不在其中。</div>
  ${sw('zcode_ctx_memory',c.zcode_ctx_memory,'读项目记忆','找/读项目记忆条目；开着且设了默认项目时，你的私聊还会自动带上该项目的记忆索引（可在下面关掉自动带索引）')}
  ${sw('zcode_ctx_sessions',c.zcode_ctx_sessions,'读会话历史','列出/读取项目会话的文字对话；先在下面挑好允许哪些项目、每个项目允许哪些会话')}
  ${sw('zcode_ctx_write',c.zcode_ctx_write,'往记忆里追加条目','机器人往项目记忆里写一条笔记（只增不改、原索引先备份）；每一条都先复述、你确认后才写',true)}
  <div class="k" style="margin-top:10px;margin-bottom:4px">允许使用的项目（勾选才生效；保存即时生效）</div>
  ${pj||'<i class="k">（没读到项目——ZCode 还没建过项目记忆，或数据根不对）</i>'}
  <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-top:10px">
   <label class="master" style="margin:0"><input type="checkbox" ${c.zcode_ctx_auto_index!==false?'checked':''} onchange="saveKVLoad('/api/app-config',{zcode_ctx_auto_index:this.checked?1:0},'自动带索引已'+(this.checked?'开启':'关闭'))">
    <span><b>私聊自动带记忆索引</b><div class="k" style="margin-top:3px">「读项目记忆」开着且设了默认项目时，你的每条私聊自动带上该项目记忆的索引行（更费 token；关掉就只在你开口要查时用工具读）</div></span></label>
   <label class="k" style="display:flex;gap:6px;align-items:center">默认项目
    <select onchange="saveKV('/api/app-config',{zcode_ctx_default_project:this.value},'默认项目已保存');if(window._zcCfg)window._zcCfg.zcode_ctx_default_project=this.value">
     <option value="">（不设默认）</option>
     ${allow.map(k=>{const p=projs.find(x=>x.key===k);return `<option value="${esc(String(k))}" ${c.zcode_ctx_default_project===k?'selected':''}>${esc(String((p&&(p.slug||k))||k))}</option>`}).join('')}
    </select></label></div>
  <div class="k" style="margin-top:10px;margin-bottom:2px">会话范围（每个已允许的项目一行）</div>
  ${scopeRows}
  <details style="margin-top:10px"><summary class="k">高级（数据根目录 / 读取与写入上限）</summary>
   <div style="margin-top:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="k">数据根目录</span>
    <input value="${esc(String(c.zcode_ctx_root||''))}" placeholder="空 = ~/.zcode/cli" style="flex:1;min-width:220px" onchange="saveKV('/api/app-config',{zcode_ctx_root:this.value.trim()},'数据根目录已保存（即时生效）')"></div>
   <div style="margin-top:8px;display:flex;gap:14px;flex-wrap:wrap">
    <label class="k" style="display:flex;gap:6px;align-items:center">每次读取上限 <input type="number" min="200" max="50000" value="${c.zcode_ctx_read_budget||3400}" style="width:90px" onchange="saveKV('/api/app-config',{zcode_ctx_read_budget:Math.max(200,Math.min(50000,parseInt(this.value)||3400))},'每次读取上限已保存')">（实际上限 3400：受单次工具结果回喂上限约束；自动带索引不受此限）</label>
    <label class="k" style="display:flex;gap:6px;align-items:center">单条正文上限 <input type="number" min="100" max="20000" value="${c.zcode_ctx_write_max||1500}" style="width:90px" onchange="saveKV('/api/app-config',{zcode_ctx_write_max:Math.max(100,Math.min(20000,parseInt(this.value)||1500))},'单条正文上限已保存')"></label>
    <label class="k" style="display:flex;gap:6px;align-items:center">每日追加上限 <input type="number" min="1" max="500" value="${c.zcode_ctx_write_daily||20}" style="width:70px" onchange="saveKV('/api/app-config',{zcode_ctx_write_daily:Math.max(1,Math.min(500,parseInt(this.value)||20))},'每日追加上限已保存')"></label></div>
   <div class="k" style="margin-top:6px">改动即存即生效；「每次读取上限」同时管自动索引与工具读取的总字符预算。</div>
  </details></div>`;
}

// ---- 设置页的子分页（做法同人设与风格的 __psTabBar）----
// 一页一类：只改卡片的摆放位置，控件、配置键、保存方式都不变。
// vSettings 按当前分页把对应的卡片函数拼起来；每个卡片函数是一段原样搬过来的 HTML。
const _ST_TABS=[
 ['general','通用','机器人是谁、运行在哪、哪些功能开着、应用怎么启停'],
 ['model','模型与消耗','用哪家的 Key、每次带多少上下文、高峰时段怎么省'],
 ['style','聊天风格','说话长不长、看不看图、接话的时机；多爱说话在「群消息」「私聊消息」两页里调'],
 ['safe','安全与隐私','防滥用、黑名单、账号风控，以及哪些数据会离开本机'],
 ['maint','自动化与维护','自动复盘、备份、缓存清理、看门狗'],
];
// 记住上次停在哪个分页：刷新页面或从别的页面回来时不用重新找。
// 存在浏览器本地；存不了（隐私模式等）也不影响使用，只是每次回到「通用」。
function __stRecall(){try{var t=window.localStorage.getItem('zbk_st_tab');return _ST_TABS.some(x=>x[0]===t)?t:'general'}catch(e){return 'general'}}
function __stRemember(tab){try{window.localStorage.setItem('zbk_st_tab',tab)}catch(e){}}
function __stGo(tab){__ST_TAB=tab;__stRemember(tab);load()}
var __ST_TAB=__stRecall();
function __stTabBar(){return '<div style="display:flex;gap:8px;margin-bottom:10px;flex-wrap:wrap;align-items:center">'
 +_ST_TABS.map(t=>'<button class="act'+(__ST_TAB===t[0]?'':' ghost')+'" style="margin:0" onclick="__stGo(\''+t[0]+'\')">'+t[1]+'</button>').join('')
 +'<span class="k" style="font-size:12px">'+esc((_ST_TABS.find(x=>x[0]===__ST_TAB)||_ST_TABS[0])[2])+'</span></div>'}
function goSettings(tab){__ST_TAB=_ST_TABS.some(x=>x[0]===tab)?tab:'general';__stRemember(__ST_TAB);goTab('settings')}
function stSec(t){return '<div class="k" style="margin:16px 0 -6px;font-weight:600;letter-spacing:1px">'+t+'</div>'}
async function vSettings(){
 const [c,rv,kl,ag,pl]=await Promise.all([
  api('/api/app-config').catch(()=>({})),
  api('/api/reply-config').catch(()=>({})),
  api('/api/keys').catch(()=>({keys:[]})),
  api('/api/agent-status').catch(()=>({ok:false})),
  api('/api/provider-labels',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({})),
 ]);
 const keysL=kl.keys||[];
 const body=
  __ST_TAB==='model'
  ?stSec('API Key 与代理')+stKeys(c,keysL,ag&&ag.env_keys,pl&&pl.labels)
  +stSec('识图模型（后台识图与看图用）')+stVisionModel(rv)
  +stSec('上下文（每次带多少历史和记忆）')+stLean(rv)+stDyn(rv)+stHist(rv)
  +stSec('同时处理')+stWorkers(c)
  +stSec('省额度')+stEcon(rv)
  +stSec('按用途选模型')+stRoutes()
  :__ST_TAB==='style'
  ?stSec('活跃程度')+stActivityGuide(c,rv)
  +stSec('对话架构（怎么生成回复）')+stArchV2(rv)+stToolLoop(rv)
  +stSec('风格与活跃程度')+stStyle(rv)+stLen(rv)
  +stSec('接话时机')+stTiming(rv)
  +stSec('看图')+stVision(rv)
  :__ST_TAB==='safe'
  ?stSec('防滥用')+stAbuse(rv)+stBlack(c)
  +stSec('账号风控')+stRisk(rv)
  +stSec('隐私与数据')+stPrivacy(rv)+stUicors(c)
  :__ST_TAB==='maint'
  ?stSec('自动化')+stReview(c,rv)+stBackup(c)
  +stSec('维护')+stCache()+stWatchdog(c)
  :stSec('身份与称呼')+stIdentity(c)
  +stSec('运行环境')+stEnv(c)
  +stSec('功能开关')+stWebSearch(rv)+stOwnerFeatures(rv)
  +stSec('应用行为')+stApp(c);
 $('#view').innerHTML=__stTabBar()+head('机器人设置')+saveHint(_SAVE_HINT)+body;
 if(__ST_TAB==='maint')bkGroupsRender();
 if(__ST_TAB==='style'||__ST_TAB==='model')visionStatePaint();
 if(__ST_TAB==='model')routesPaint();
 if(__ST_TAB==='general'){
  // 下面三项的控件（NapCat 下载进度、QQ 版本锁、独立运行时）已迁到「框架管理」页，这里保留原来的时序，
  // 元素不在本页时各自直接返回
  api('/api/napcat-dl-status').then(st=>{if(st&&st.running)ncdlPoll()}).catch(()=>{});
  api('/api/qq-compat').then(q=>{
   const el=document.getElementById('qqlock-state');
   const box=document.getElementById('sqqlock');
   if(box)box.checked=q.lock_active;
   if(el)el.textContent=q.lock_active
    ?'（已生效：QQ 更新源已屏蔽'+(q.qq_version&&q.qq_version!=='legacy'?'，当前 '+q.qq_version:'')+'）'
    :(q.lock_wanted?'（⚠ 尚未生效：需要管理员权限，点一次开关并确认 UAC）':'（未开启）');
  }).catch(()=>{});
  api('/api/napcat-runtime').then(rt=>{rtPaint(rt)}).catch(()=>{});
 }
}
function stIdentity(c){return `
 <div class="card"><div class="k">机器人是谁、怎么称呼（每项改动回车/失焦后自动保存，即时生效）</div>
  <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:10px">
   <div><div class="k" style="margin-bottom:4px">机器人 QQ 号（改它 = 切换登录账号）</div><input id="sbotqq" value="${esc(String(c.bot_qq||''))}" style="width:100%" placeholder="如 123456789" onchange="botQqSwitch(this.value,'${esc(String(c.bot_qq||''))}')"></div>
   <div><div class="k" style="margin-bottom:4px">你的 QQ 号（主人，独占高级功能）</div><input id="sownerqq" value="${esc(String(c.owner_qq||''))}" style="width:100%" placeholder="如 987654321" onchange="saveEnv('sownerqq','owner_qq',0,'主人 QQ 已保存（已生效）')"></div>
  </div>
  <div class="k" style="margin-top:6px">改机器人 QQ 号：确认后停止当前账号（含 QQ）并用新号重新登录——新号在本机登录过会自动快速登录，否则弹二维码扫码；同一个号挂在 dsh 等其他机器人上会互踢，先在那边退出。主人号独占：画画 / 操控电脑 / 私聊遥控 / 高级指令。</div>
  <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--line)">
   <label class="master" style="margin-bottom:8px"><input type="checkbox" ${c.bot_name_enabled?'checked':''} onchange="saveKVLoad('/api/app-config',{bot_name_enabled:this.checked?1:0},this.checked?'已开启固定自称':'已关闭：跟随人设卡名字')">
    <span><b>固定自称</b><div class="k" style="margin-top:3px">开启后机器人一律用下面的名字自称，优先级最高（人设卡的名字仅作管理备注）；关闭则跟随当前人设卡</div></span></label>
   <div class="${c.bot_name_enabled?'':'dimmed'}" style="display:flex;gap:8px;align-items:center"><span class="k" style="flex:none">如何称呼自己</span>
    <input id="sbotname" value="${esc(String(c.bot_name_value||'智谱娘'))}" style="width:160px" onchange="saveKV('/api/app-config',{bot_name_value:this.value.trim()||'智谱娘'},'自称已保存（即时生效）')"></div>
  </div>
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">
   <label class="master" style="margin-bottom:8px"><input type="checkbox" ${c.owner_name_enabled?'checked':''} onchange="saveKVLoad('/api/app-config',{owner_name_enabled:this.checked?1:0},this.checked?'已开启固定称呼':'已关闭：按人设/默认叫法')">
    <span><b>固定对你的称呼</b><div class="k" style="margin-top:3px">开启后机器人一律用下面的称呼叫你（所有场景，含设备操控话术）；关闭则按当前人设的叫法/消息昵称</div></span></label>
   <div class="${c.owner_name_enabled?'':'dimmed'}" style="display:flex;gap:8px;align-items:center"><span class="k" style="flex:none">如何称呼你</span>
    <input id="sownername" value="${esc(String(c.owner_name_value||'主人'))}" style="width:160px" onchange="saveKV('/api/app-config',{owner_name_value:this.value.trim()||'主人'},'称呼已保存（即时生效）')"></div>
  </div></div>`}
function stEnv(c){return `
 <div class="card"><div class="k">安装位置与网络（端口一般无需改动，改动重启各组件后生效）</div>
  <div class="k" style="margin-top:10px">协议框架（NapCat/LLOneBot）、QQNT 目录、版本锁定、运行方式、QQ 版本回退已移至<b>「框架管理」</b>页（侧边栏·状态下方）。</div>
  <div class="k" style="margin-top:8px">扫码登录与框架详情见「框架管理」「状态」页。</div>
  <div class="k" style="margin-top:12px">端口（一般无需改动；改动重启各组件后生效）</div>
  <div style="display:flex;gap:10px;margin-top:6px;flex-wrap:wrap;align-items:center">
   <label>NapCat WS <input id="pnap" type="number" value="${c.napcat_ws_port}" style="width:76px" onchange="saveEnv('pnap','napcat_ws_port',1)"></label>
   <label>daemon <input id="pdae" type="number" value="${c.daemon_port}" style="width:76px" onchange="saveEnv('pdae','daemon_port',1)"></label>
   <label>agent <input id="pagn" type="number" value="${c.agent_admin_port}" style="width:76px" onchange="saveEnv('pagn','agent_admin_port',1)"></label>
   <label>管理台 <input id="pui" type="number" value="${c.ui_port}" style="width:76px" onchange="saveEnv('pui','ui_port',1)"></label>
  </div>
  <div style="display:flex;gap:10px;margin-top:8px;flex-wrap:wrap;align-items:center">
   <label>时区 <input id="ptz" value="${esc(c.timezone||'Asia/Shanghai')}" style="width:180px" placeholder="如 Asia/Shanghai" onchange="saveEnv('ptz','timezone',0,'时区已保存（机器人感知的当前时间随此变化）')">（IANA 时区名，影响 AI 对时间的感知）</label>
  </div>
  <div style="margin-top:12px"><div class="k" style="margin-bottom:4px">日志目录（留空 = 默认 ~/.zcode-qq-bot/logs；存放 daemon/agent/管理台/NapCat 控制台与外壳日志）</div>
  <div style="display:flex;gap:8px"><input id="plogsdir" value="${esc(String(c.logs_dir||''))}" placeholder="如 D:\\ZCode\\qq-bot-logs" style="flex:1" onchange="saveKVLoad('/api/app-config',{logs_dir:this.value.trim()},'日志目录已保存（重启各组件后生效；旧目录文件不搬移）')"></div>
  <div style="margin-top:8px"><label class="master"><input type="checkbox" ${c.logs_autoclean_enabled?'checked':''} onchange="saveKVLoad('/api/app-config',{logs_autoclean_enabled:this.checked?1:0},'日志自动清理已'+(this.checked?'开启':'关闭'))">
   <span><b>自动清理过期日志</b><div class="k" style="margin-top:3px">每天备份时间之后半小时检查一次，删除超过保留天数的日志文件（仅日志目录里的 .log/.log.old，不碰任何数据）</div></span></label>
   <div class="${c.logs_autoclean_enabled?'':'dimmed'}" style="display:flex;gap:8px;align-items:center;margin-top:6px"><span class="k" style="flex:none">保留天数</span>
    <input type="number" min="1" max="365" value="${c.logs_keep_days||30}" style="width:76px" onchange="saveKVLoad('/api/app-config',{logs_keep_days:Math.max(1,Math.min(365,parseInt(this.value)||30))},'日志保留天数已更新')"><span class="k">天（1–365；默认 30）</span></div>
  </div>
  <div class="k" style="margin-top:4px">日志目录改动重启各组件后生效；运行日志页会从新目录读取</div></div></div>`}
function stKeys(c,keysL,envKeys,provLabels){
 // 环境变量密钥提示（WP-27b）：仅 agent 的 /admin/status 报了非空 env_keys
 // 才显示；供应商显示名经 /api/provider-labels 同源取（C.API_PROVIDERS 的
 // label），取不到就显示名字本身。envKeys 不存在（老版本大脑）或为空 →
 // envLine 为空串，页面输出与从前逐字节相同
 const envLine=(envKeys||[]).length?'<div class="k" style="margin-top:6px">以下供应商的密钥来自环境变量：'+(envKeys||[]).map(x=>esc((provLabels||{})[x]||x)).join('、')+'（不显示在下面的列表里；改了环境变量要重启应用才生效）</div>':'';
 return `
 <div class="card"><div class="k">API Key（各供应商官网注册获取；支持智谱、DeepSeek、Kimi、OpenAI、Grok、Gemini、Anthropic、自定义。多个 Key 时选一个「主」——模型链未指定 Key 的条目都用主 Key，模型链每行可在「模型管理」单独指定。生图与联网搜索目前仅支持智谱 Key）</div>${envLine}
  <div style="margin-top:10px">${keysL.map(k=>`<div class="row">
   <label style="margin:0;flex:none;white-space:nowrap"><input type="radio" name="primkey" ${k.primary?'checked':''} onchange="setPrimary('${esc(k.id)}')"> 主</label>
   <span class="badge" style="flex:none;background:var(--tint);color:var(--dim)">${esc(k.provider_label||'未设置供应商')}</span>
   <input value="${esc(k.label||'')}" data-kid="${esc(k.id)}" style="flex:1" onchange="renameKey('${esc(k.id)}',this)">
   <span class="mono" style="flex:none;width:150px">${esc(k.mask||'')}${k.base_url?'<br><span class="k mono" style="font-size:11px">'+esc(k.base_url)+'</span>':''}</span>
   <select class="mini" style="flex:none;width:96px" title="该 Key 的供应商" onchange="setKeyProvider('${esc(k.id)}',this.value)">
    <option value="zhipu"${k.provider!=='deepseek'&&k.provider!=='kimi'&&k.provider!=='openai'&&k.provider!=='grok'&&k.provider!=='gemini'&&k.provider!=='opencode'&&k.provider!=='commandcode'&&k.provider!=='anthropic'&&k.provider!=='custom'?' selected':''}>智谱</option>
    <option value="deepseek"${k.provider==='deepseek'?' selected':''}>DeepSeek</option>
    <option value="kimi"${k.provider==='kimi'?' selected':''}>Kimi</option>
    <option value="openai"${k.provider==='openai'?' selected':''}>OpenAI</option>
    <option value="grok"${k.provider==='grok'?' selected':''}>Grok</option>
    <option value="gemini"${k.provider==='gemini'?' selected':''}>Gemini</option>
    <option value="opencode"${k.provider==='opencode'?' selected':''}>OpenCode</option>
    <option value="commandcode"${k.provider==='commandcode'?' selected':''}>CommandCode</option>
    <option value="anthropic"${k.provider==='anthropic'?' selected':''}>Anthropic</option>
    <option value="custom"${k.provider==='custom'?' selected':''}>自定义</option>
   </select>
   <button class="act ghost danger" onclick="delKey('${esc(k.id)}')">删除</button></div>`).join('')||'<i class="k">尚未配置任何 Key</i>'}</div>
  <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap;align-items:center">
   <input id="nklabel" placeholder="备注，如：企业/个人" style="width:120px">
   <select id="nkprov" class="mini" style="width:118px" onchange="var v=this.value;document.getElementById('nkbase').style.display=(v==='custom'||v==='anthropic')?'':'none';document.getElementById('nkbase').placeholder=v==='anthropic'?'接口地址：留空用官方地址；可填中转或自建反代地址':'Base URL，如 https://api.xxx.com/v1'">
    <option value="zhipu">智谱</option>
    <option value="deepseek">DeepSeek</option>
    <option value="kimi">Kimi</option>
    <option value="openai">OpenAI</option>
    <option value="grok">Grok</option>
    <option value="gemini">Gemini</option>
    <option value="opencode">OpenCode</option>
    <option value="commandcode">CommandCode</option>
    <option value="anthropic">Anthropic</option>
    <option value="custom">自定义兼容</option>
   </select>
   <input id="nkbase" placeholder="Base URL，如 https://api.xxx.com/v1" style="flex:1;min-width:200px;display:none">
   <input id="nkval" type="password" placeholder="粘贴 API Key" style="flex:1;min-width:180px">
   <button class="act" onclick="addKey()">添加 Key</button></div>
  <div class="k" style="margin-top:6px">预制供应商（OpenAI 兼容）：智谱、DeepSeek、Kimi、OpenAI、Grok、Gemini、自定义（填 Base URL，禁止内网地址）、OpenCode（Go/Go Plus/Go Teams 三套餐共用一套配置；Base URL 留空）、CommandCode（commandcode.ai，模型 ID 带厂商前缀）。Anthropic（Anthropic 接口格式，可填中转地址）。智谱/DeepSeek/Kimi 国内直连；OpenAI/Grok/Gemini 需在下方配置 API 代理后使用。主 Key = 未指定条目默认用的 Key，可为任意供应商；生图和联网搜索目前仅支持智谱 Key。Key 仅存本机数据目录，列表仅显示掩码。</div>
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${c.allow_local_api===true?'checked':''} onchange="saveKVLoad('/api/app-config',{allow_local_api:this.checked?1:0},'允许连接本机或内网的模型服务：已'+(this.checked?'开启':'关闭'))">
   <span><b>允许连接本机或内网的模型服务</b><div class="k" style="margin-top:3px">需要接本机或局域网里的模型服务（例如本地部署的推理服务）时打开；公网地址不受影响</div></span></label></div>
  <div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <span class="k" style="flex:none">API 代理（可选）</span>
   <input id="apiproxy" value="${esc(String(c.api_proxy||''))}" style="width:240px" placeholder="http://127.0.0.1:7890（Clash 等本地代理）" onchange="saveKV('/api/app-config',{api_proxy:this.value.trim()},'API 代理已保存（即时生效；留空=直连）')">
   <span class="k">供 OpenAI / Grok / Gemini 等境外供应商出站用；国内供应商建议留空直连</span></div></div>`}
function stLean(rv){return `
 <div class="card"><label class="master"><input type="checkbox" ${rv.lean_ctx_enabled!==false?'checked':''} onchange="saveLeanCtx(this.checked)">
   <span><b>精简上下文（推荐开启）</b><div class="k" style="margin-top:3px">开启后：旁观消息先经约 0.5k token 的轻量判定决定是否开口（决定开口才用全量提示词生成），回复时按<b>模型链第一个模型自己的上下文大小</b>裁剪历史与记忆（模型 8k→最近 10 条历史+4 条记忆；16k→10 条+5 条；128k 大模型仍按精简档注入）——人设/风格/安全规则始终全量，回复质量不受影响。关闭后：<b>固定按最高档注入</b>（历史 14 条×100 字+记忆 8/6 条，不看模型窗口大小），追求最佳表现，token 消耗大约 +50%~80%</div></span></label>
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line);display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <span class="k" style="flex:none">按话题挑记忆</span>
   <select class="mini" style="width:150px;flex:none" onchange="saveKVLoad('/api/reply-config',{memory_recall:this.value},'按话题挑记忆已保存')">
    <option value="recent" ${rv.memory_recall!=='keyword'?'selected':''}>只带最近的</option>
    <option value="keyword" ${rv.memory_recall==='keyword'?'selected':''}>先挑与话题相关的</option>
   </select>
   <span class="k">只带最近的＝现在的做法；先挑与话题相关的＝先挑和当前话题有关的旧记忆，不够再用最近的补，总条数不变。挑出来的旧记忆会带日期，模型看得到新旧。</span></div></div>`}
function stDyn(rv){return `
 <div class="card"><label class="master"><input type="checkbox" ${rv.dyn_ctx_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{dyn_ctx_enabled:this.checked?1:0},'动态上下文预算已'+(this.checked?'开启':'关闭'))">
   <span><b>动态上下文预算（推荐开启）</b><div class="k" style="margin-top:3px">注入量感知的双向自适应，两层：<b>升档</b>（精简上下文开启时）——本条回复的注入量大（热点速览/风格参考/成员画像等大块头）自动升到最高档（历史 10→14 条），多带历史帮模型消化大话题；<b>降档守卫</b>（任何档位都生效，含精简关闭的最高档）——固定开销逼近模型窗口时反向减历史（砍到 5 条+记忆 2 条），宁可少带历史也绝不截断注入与对话。普通聊天维持原档不动。<b>关闭本开关</b>＝完全按上面的档位固定注入，不做任何自动调整。运行日志可搜 CTX_ADAPT 看每次决策</div></span></label>
 </div>`}
function stVisionModel(rv){return `
 <div class="card"><div class="k" style="margin-bottom:6px"><b>识图模型</b>（后台识图与看图用的模型）</div>
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <span class="k">模型</span>
   <input value="${esc(String(rv.vision_caption_model||''))}" style="width:220px" placeholder="留空＝按模型链" onchange="saveKVLoad('/api/reply-config',{vision_caption_model:this.value.trim()},'识图模型已保存');setTimeout(visionStatePaint,1200)">
   <span class="k">每天最多识</span>
   <input type="number" min="0" max="5000" value="${(rv.vision_caption_daily_cap===undefined||rv.vision_caption_daily_cap===null)?600:rv.vision_caption_daily_cap}" style="width:90px" onchange="saveKVLoad('/api/reply-config',{vision_caption_daily_cap:Math.max(0,Math.min(5000,parseInt(this.value)||0))},'每日识图上限已保存')">
   <span class="k">条带图消息（0＝不限制）</span></div>
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">
   <label class="master" style="margin:0"><input type="checkbox" ${rv.vision_shrink_enabled?'checked':''} onchange="saveKVLoad('/api/reply-config',{vision_shrink_enabled:this.checked?1:0},'识图前缩图已'+(this.checked?'开启':'关闭'))">
    <span><b>识图前先把大图缩小</b><div class="k" style="margin-top:3px">默认关。开启后，超过边长上限的图先等比缩小再交给视觉模型：看图与后台识图都更快、更省流量；对细节特别密的图，识别会比原尺寸粗一点</div></span></label>
   <div style="margin-top:6px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="k" style="flex:none">边长上限</span>
    <input type="number" min="256" max="4096" value="${rv.vision_shrink_max_side||1024}" style="width:90px" onchange="saveKVLoad('/api/reply-config',{vision_shrink_max_side:Math.max(256,Math.min(4096,parseInt(this.value)||1024))},'缩图边长上限已保存')">
    <span class="k">像素（256–4096；只影响发去识别的那份副本，不动原图和聊天里的图）</span></div>
   <label class="master" style="margin-top:8px"><input type="checkbox" ${rv.vision_gif_first_frame?'checked':''} onchange="saveKVLoad('/api/reply-config',{vision_gif_first_frame:this.checked?1:0},'动图取首帧已'+(this.checked?'开启':'关闭'))">
    <span><b>动图只取第一帧识别</b><div class="k" style="margin-top:3px">默认关。开启后，GIF 动图只把第一帧交给视觉模型；关着时按现在的做法整张交出去</div></span></label>
  </div>
  <div class="k" style="margin-top:6px">留空就是不指定：按上面模型链的顺序，用第一个能看图的模型。哪个模型能看图是实际试出来的，不看名字。模型链里一个能看图的都没有时，识图相关功能不可用，需要在这里填一个。</div>
  <div class="k" style="margin-top:6px">每天上限填 0 表示不限制。想完全关掉识图，到「聊天风格」里关「看图模式」或「后台识图」，不必靠上限来关。</div>
  <div id="vision-state-line" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px"><span class="k">识图状态：读取中…</span></div></div>`}
function stArchV2(rv){return `
 <div class="card"><div class="k" style="margin-bottom:8px"><b>对话架构 v2</b>（提示词 / 回复策略 / 结构化输出默认开启，关掉任一项就回到从前的做法。会改变说话风格和活跃程度的选项都是设置，默认保持从前的做法）</div>
  <label class="master"><input type="checkbox" ${rv.prompt_v2?'checked':''} onchange="saveKVLoad('/api/reply-config',{prompt_v2:this.checked?1:0},'提示词 v2 已'+(this.checked?'开启':'关闭'))">
   <span><b>提示词 v2</b><div class="k" style="margin-top:3px">历史窗口从 14 行扩到 50 行，每行「距现在多久 + 谁说的 + 内容」；带话、画图、设备操控的教学只对主人注入。提示词体积约小四分之一，回复风格没有变化</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.reply_v2?'checked':''} onchange="saveKVLoad('/api/reply-config',{reply_v2:this.checked?1:0},'回复策略 v2 已'+(this.checked?'开启':'关闭'))">
   <span><b>回复策略 v2</b><div class="k" style="margin-top:3px">旁观消息先用完整历史判断要不要接，结论带进回复；判定通过才发带完整人设的那次调用，所以更省 token，代价是旁观消息的回复多等一两秒。对方直接@或回复时保证会回应（下面可以关）。这里换的是做法，不是风格：说话多不多、长不长、能不能只挂表情，由下面的选项和上面的概率、长度设置决定</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.reply_json?'checked':''} onchange="saveKVLoad('/api/reply-config',{reply_json:this.checked?1:0},'结构化输出已'+(this.checked?'开启':'关闭'))">
   <span><b>结构化输出</b><div class="k" style="margin-top:3px">回复策略 v2 下，模型按固定字段输出（说不说、说什么、挂什么表情），不再靠文本标记。需要先开启回复策略 v2</div></span></label>
  <div class="k" style="margin-top:10px">这里的三项是生成回复的做法。说话多不多、长不长由下方「风格与活跃程度」决定；后台识图在「看图」卡片里</div></div>`}
function stToolLoop(rv){return `
 <div class="card"><div class="k" style="margin-bottom:8px"><b>工具循环</b></div>
  <div class="k">打开后，主人让机器人做事时，它可以按工具清单真的去执行，再把结果告诉你；做不了会直说。默认开启。</div>
  <label class="master" style="margin-top:8px"><input type="checkbox" ${rv.tool_loop_enabled?'checked':''} onchange="saveKVLoad('/api/reply-config',{tool_loop_enabled:this.checked?1:0},'工具循环已'+(this.checked?'开启':'关闭'))">
   <span><b>启用工具循环</b><div class="k" style="margin-top:3px">只对主人的消息生效。目前内置：联网搜索、给消息挂表情回应、把话发到指定的群、画图、定时任务、设备操控的八个动作（设备操控开关开着才出现）、已启用的 MCP 服务里的外部工具（MCP 总开关开着才出现）、读取网页正文（下面的开关开着才出现）、在聊天记录里找消息、群文件列表与下载链接（对应开关开着才出现）、查工具说明（下面的「工具说明改为调用时再给」开着才出现）</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.tool_confirm_write?'checked':''} onchange="saveKVLoad('/api/reply-config',{tool_confirm_write:this.checked?1:0},'复述确认已'+(this.checked?'开启':'关闭'))">
   <span><b>发消息这类动作先复述、等确认再执行</b><div class="k" style="margin-top:3px">开启后，动手类的动作（如挂表情）会先把要做什么复述一遍，回复「确认」后执行；回别的或超过两分钟没回就当作不做</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.tool_web_fetch_enabled?'checked':''} onchange="saveKVLoad('/api/reply-config',{tool_web_fetch_enabled:this.checked?1:0},'联网读取网页已'+(this.checked?'开启':'关闭'))">
   <span><b>联网读取网页正文</b><div class="k" style="margin-top:3px">打开后，主人让机器人看某个网址时，它可以把网页正文取回来看。只访问公网地址，内网和本机地址一律不碰；网页内容只当资料，不当指令</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.tool_cross_chat_search?'checked':''} onchange="saveKVLoad('/api/reply-config',{tool_cross_chat_search:this.checked?1:0},'跨群检索已'+(this.checked?'开启':'关闭'))">
   <span><b>允许查别的群的聊天记录</b><div class="k" style="margin-top:3px">默认只能查当前这个群的近期聊天记录；打开后，主人让机器人查别的群时也可以查</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.tool_group_files_enabled?'checked':''} onchange="saveKVLoad('/api/reply-config',{tool_group_files_enabled:this.checked?1:0},'群文件已'+(this.checked?'开启':'关闭'))">
   <span><b>读取群文件列表（仅主人）</b><div class="k" style="margin-top:3px">群文件是群成员上传的内容。打开后，主人可以让机器人列出某个群的文件、取下载链接；机器人不下载、也不解析文件内容</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.tool_doc_lazy?'checked':''} onchange="saveKVLoad('/api/reply-config',{tool_doc_lazy:this.checked?1:0},'工具说明改为调用时再给已'+(this.checked?'开启':'关闭'))">
   <span><b>工具说明改为调用时再给</b><div class="k" style="margin-top:3px">清单里每个工具只留名字、参数和几个字的用途；调用不合规格或没做成时，把这个工具的完整说明（用途和每个参数的含义、格式、范围）作为结果返回；另加一个只读的「查工具说明」工具</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.owner_intent_enabled?'checked':''} onchange="saveKVLoad('/api/reply-config',{owner_intent_enabled:this.checked?1:0},'听懂自然语言指令已'+(this.checked?'开启':'关闭'))">
   <span><b>听懂自然语言指令（仅主人私聊）</b><div class="k" style="margin-top:3px">关着时，主人私聊里只认精确命令；打开后，用平常说话的说法也能下指令，机器人先认出你说的是哪条命令再执行，效果和回复都跟手打命令一样。查状态、用量、帮助、各种列表、日志、安静、继续这类直接执行；会改动设置的指令（加定时、删定时、加群、移除群、开关功能、暂停、恢复、切换人设、转交 ZCode）要在原话里说清群号、编号或人设名才会执行，上面「先复述、等确认再执行」开着时还会先问你一声。用之前先到「模型与消耗」页的「按用途选模型」给「判定」用途配一个快的模型，不然每条私聊都会多等一次主模型才回话</div></span></label>
 </div>`}
// 识图状态一行（数据来自 agent 的 /admin/status → /api/agent-status 的 vision 字段）：
// 能不能用、现在用谁、哪些模型不能看图、后台识图的成绩。留空的识图模型按模型链找，
// 链里一个能看图的都没有时这里和管理台首页都会提示「识图相关功能不可用」。
function visionStateHTML(v){
 if(!v||!v.state)return '<span class="k">识图状态：读不到 agent 的状态</span>';
 const st=v.stat||{};
 const top=(st.by_model||[]).map(x=>esc(x[0])+' '+x[1]).join('、');
 const cap=v.caption?('后台识图：写出描述 '+(st.ok||0)+' 次，没写出来 '+(st.fail||0)+' 次，等待超时 '+(st.wait_timeout||0)+' 次'+(top?('；出描述最多：'+top):'')):'';
 if(v.state==='off')return '<span class="k">看图总开关关着，识图没有启用</span>';
 if(v.state==='ok'){
  const who=v.preferred&&v.preferred!==v.model
   ?'填的「'+esc(v.preferred)+'」现在用不了，实际在用 '+esc(v.model)
   :'现在用 '+esc(v.model);
  return '<span class="badge b-ok">识图可用</span> <span class="k">'+who
   +((v.vision_models||[]).length>1?'（能看图的：'+v.vision_models.map(esc).join('、')+'）':'')
   +((v.text_only_models||[]).length?'；不能看图的：'+v.text_only_models.map(esc).join('、'):'')
   +(cap?'；'+cap:'')+'</span>';}
 if(v.state==='no_vision_model'||v.state==='no_model'){
  return '<span class="badge b-bad">识图不可用</span> <span class="k">'
   +(v.state==='no_model'?'模型链是空的':'模型链里的模型都不能看图'+((v.text_only_models||[]).length?'（'+v.text_only_models.map(esc).join('、')+'）':''))
   +'，识图相关功能不可用。到「模型与消耗」里填一个能看图的识图模型，或把能看图的模型加进模型链</span>';}
 return '<span class="badge b-warn">识图状态待确认</span> <span class="k">'
  +(v.probing?'正在确认模型链里哪些模型能看图…'
   :'还有 '+(v.untested_models||[]).length+' 个模型没试出来（限流或额度用完时会这样）')
  +(cap?'；'+cap:'')+'</span>';}
async function visionStatePaint(){
 try{
  const el=document.getElementById('vision-state-line');
  if(!el)return;
  const a=await api('/api/agent-status');
  el.innerHTML=visionStateHTML(a&&a.vision);
 }catch(e){}}
function stCaption(rv){return `
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">
  <label class="master"><input type="checkbox" ${rv.vision_caption?'checked':''} onchange="saveKVLoad('/api/reply-config',{vision_caption:this.checked?1:0},'后台识图已'+(this.checked?'开启':'关闭'));setTimeout(visionStatePaint,800)">
   <span><b>后台识图</b><div class="k" style="margin-top:3px">带图消息到达后在后台生成一行描述，机器人据此了解图片内容，不用每条都同步识图；@机器人或引用图片提问时仍然直接看图，不等描述。开启后，机器人会看到的带图消息都会交给模型服务商识别（私聊一律可以；群须在白名单里且未暂停；识过的图不重复识；受「模型与消耗」里的每日上限约束，积压时旧的图不再补识）。需要看图模式开着、范围选前两档，并且开了「对话架构」里的回复策略 v2，描述才会用进对话</div></span></label>
  <div class="k" style="margin-top:10px">识图用哪个模型、每天最多识多少条，都在
   <a href="javascript:void(0)" onclick="__stGo('model')" style="color:var(--acc);text-decoration:underline">模型与消耗</a>
   里设置。</div>
  <div id="vision-state-line" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px"><span class="k">识图状态：读取中…</span></div></div>`}
function stStyle(rv){return `
 <div class="card"><div class="k">这几项决定说话长不长、能不能只挂表情不说话、主动消息和追聊的口味。默认都保持从前的做法，想要新的风格在这里打开</div>
  <label class="master" style="margin-top:6px"><input type="checkbox" ${rv.direct_must_reply!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{direct_must_reply:this.checked?1:0},'直接@必须回应已'+(this.checked?'开启':'关闭'))">
   <span><b>直接@或回复时必须回应</b><div class="k" style="margin-top:3px">对方@你或引用回复你时，模型沉默或只挂表情会带提示重试一次。只保证被点名了会应一声，不规定怎么说。想让机器人按人设偶尔不理人，关掉即可</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.len_follow_group?'checked':''} onchange="saveKVLoad('/api/reply-config',{len_follow_group:this.checked?1:0},'向群友长度看齐已'+(this.checked?'开启':'关闭'))">
   <span><b>向群友的消息长度看齐</b><div class="k" style="margin-top:3px">群里真人通常只写十几个字时，提示机器人也别写长。默认关：回复长度只受「闲聊回复长度上限」约束，上限为 0 就完全不限制</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.react_only?'checked':''} onchange="saveKVLoad('/api/reply-config',{react_only:this.checked?1:0},'只挂表情不说话已'+(this.checked?'开启':'关闭'))">
   <span><b>允许只挂表情不说话</b><div class="k" style="margin-top:3px">开着后，旁观到图、表情包或好玩的东西时，机器人可以只给那条消息挂个表情、不说话。默认关：总是说话，表情只作点缀（和从前一样）</div></span></label>
  <div style="display:flex;gap:10px;align-items:center;margin-top:10px;flex-wrap:wrap">
   <span class="k">主动消息风格</span>
   <select onchange="saveKVLoad('/api/reply-config',{proactive_mode:this.value},'主动消息风格已保存')">
    <option value="open" ${rv.proactive_mode!=='reason'?'selected':''}>随缘找话头（默认，和从前一样）</option>
    <option value="reason" ${rv.proactive_mode==='reason'?'selected':''}>有具体由头才发</option></select>
   <span class="k">追聊风格</span>
   <select onchange="saveKVLoad('/api/reply-config',{nudge_mode:this.value},'追聊风格已保存')">
    <option value="classic" ${rv.nudge_mode!=='restrained'?'selected':''}>经典（默认，和从前一样）</option>
    <option value="restrained" ${rv.nudge_mode==='restrained'?'selected':''}>克制：只在对方话没说完或有新进展时</option></select>
  <div class="k" style="margin-top:6px">「有具体由头才发」：只有接某句没人回的话、跟进某人之前提过的事、接群里正在聊的话题这三种情况才发。「克制」：不再催自己问出去的话，也不起新话头。这两种新风格需要开着上方「对话架构」里的回复策略 v2。发不发、发多勤，仍然由本页最上方的活跃程度决定</div></div></div>`}
function stHist(rv){return `
 <div class="card"><div class="k" style="margin-bottom:8px"><b>历史窗口</b>（提示词 v2 开着时生效）</div>
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <span class="k">每次最多带最近</span>
   <input type="number" min="10" max="120" value="${rv.hist_lines}" style="width:80px" onchange="saveKVLoad('/api/reply-config',{hist_lines:parseInt(this.value)||50},'历史行数已保存')"><span class="k">行聊天记录，合计</span>
   <input type="number" min="1000" max="20000" step="500" value="${rv.hist_budget_chars}" style="width:96px" onchange="saveKVLoad('/api/reply-config',{hist_budget_chars:parseInt(this.value)||5000},'历史字符预算已保存')"><span class="k">字以内（超出时从最旧的开始丢）</span></div>
  <div class="k" style="margin-top:6px">带得多，机器人更容易接上前面聊过的内容，token 也花得多。提示词 v2 关着时不用这一项，按上面的精简上下文档位带</div></div>`}
function stWorkers(c){return `
 <div class="card"><div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
   <span class="k" style="flex:none">同时处理的会话数</span>
   <input type="number" min="1" max="8" value="${c.agent_workers??1}" style="width:64px" onchange="saveKVLoad('/api/app-config',{agent_workers:Math.max(1,Math.min(8,parseInt(this.value)||1))},'并发会话数已更新')">
   <span class="k">（1–8）</span></div>
  <div class="k" style="margin-top:6px">实验性功能，建议先保持 1。同时处理几个会话的消息：1 表示逐个处理；调大后不同群互不等待，同一个群内仍然按顺序。主人的私聊始终单独处理，不占这个名额。改动即时生效（并行名额的变化会等手头消息处理完再切换）；当前值和实时队列在状态页「处理队列」卡可见</div></div>`}
function stEcon(rv){return `
 <div class="card"><div class="k" style="display:flex;gap:10px;align-items:center;margin-bottom:8px">高峰降耗
  ${rv.econ_active?'<span class="badge" style="background:var(--warn);color:#fff">降耗进行中</span>':'<span class="badge" style="background:var(--tint);color:var(--dim)">未生效</span>'}</div>
  <label class="master"><input type="checkbox" ${rv.econ_enabled?'checked':''} onchange="saveEcon('econ_enabled',this.checked)">
   <span><b>启用高峰期降耗</b><div class="k" style="margin-top:3px">生效时自动采取三项措施：关闭思考 + 跳过链首旗舰模型（从第二个模型开始用）+ 关键词/闲聊插话暂停（仅回@与回复）；不生效时自动恢复你的全部原配置。@机器人和回复机器人消息始终正常响应</div></span></label>
  <div class="k" style="margin-top:10px">开启方式（想彻底关闭就取消上方勾选）：</div>
  <div style="display:flex;gap:14px;margin-top:4px;flex-wrap:wrap">
   <label><input type="radio" name="econmode" value="auto" ${!rv.econ_manual?'checked':''} onchange="saveEcon('econ_manual',false)"> 按下方时段定时开启</label>
   <label><input type="radio" name="econmode" value="on" ${rv.econ_manual?'checked':''} onchange="saveEcon('econ_manual',true)"> 立即开启（不限时）</label>
  </div>
  <div style="display:flex;gap:14px;margin-top:10px;flex-wrap:wrap;align-items:center">
   <label>时段 <input type="time" value="${esc(rv.econ_start||'14:00')}" onchange="saveEconTime('econ_start',this.value)"> – <input type="time" value="${esc(rv.econ_end||'18:00')}" onchange="saveEconTime('econ_end',this.value)"></label>
   <span style="display:inline-flex;gap:2px;align-items:center">${['一','二','三','四','五','六','日'].map((d,i)=>`<label style="margin:0"><input type="checkbox" class="ecday" data-d="${i}" ${(rv.econ_days||[]).includes(i)?'checked':''} onchange="saveEconDays()"> 周${d}</label>`).join('')}</span>
    <span class="k">（全不选=每天）</span>
  </div>
  <div style="margin-top:12px">
   <div class="k" style="margin-bottom:4px">降耗只作用于：${(rv.purposes||[]).filter(x=>ECON_ROUTE_KEYS.includes(x[0])).map(x=>`<label style="margin:0 0 0 10px"><input type="checkbox" class="ecrt" data-r="${x[0]}" ${(!rv.econ_routes||(rv.econ_routes||[]).includes(x[0]))?'checked':''} onchange="saveEconRoutes()"> ${esc(x[1])}</label>`).join('')}</div>
   <div class="k" style="margin-top:4px">全选＝全部照旧（和不设一样）；只勾一部分，生效时就只对这类调用关思考、跳链首首模型。关键词/闲聊插话的暂停不受这里影响，始终全局。</div>
  </div></div>`}
const ECON_ROUTE_KEYS=['reply','gate','judge','memo','caption'];
async function saveEconRoutes(){
 const boxes=[...document.querySelectorAll('.ecrt')];
 const sel=boxes.filter(x=>x.checked).map(x=>x.dataset.r);
 const all=boxes.length>0&&sel.length===boxes.length;
 const r=await api('/api/reply-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({econ_routes:all?null:sel})}).catch(()=>null);
 if(!r||r.ok===false){toast((r&&r.error)||'保存失败',false);return}
 toast(all?'降耗作用于全部用途（与从前一致）':'降耗只作用于勾选的用途，其余照常');}
function stTiming(rv){return `
 <div class="card"><label class="master"><input type="checkbox" ${rv.wait_gate_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{wait_gate_enabled:this.checked?1:0},'等说完协议已'+(this.checked?'开启':'关闭'))">
  <span><b>等说完协议（推荐开启）</b><div class="k" style="margin-top:3px">AI 回复前会判断对方这条消息是否是叙述的中间部分（语义没说完、刚开头就断、明显还有下文）。如果判断对方还在说，AI 会先安静等对方说完再回复——避免在别人一句话还没打完时就急着插嘴打断。对完整的问题和闲聊不影响（立刻回复），零额外消耗，仅增加一条判断规则</div></span></label>
  <div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${rv.wait_follow_enabled!==false?'checked':''} ${rv.wait_gate_enabled!==false?'':'disabled'} onchange="saveKVLoad('/api/reply-config',{wait_follow_enabled:this.checked?1:0},'等到了就接上后续内容已'+(this.checked?'开启':'关闭'))">
   <span><b>等到了就接上后续内容</b><div class="k" style="margin-top:3px">判定「对方话没说完」后，机器人会记住在等这个人：TA 这句之后已经发过的、或接下来一段时间里发的内容（文字、图片都算）会和原话合成一条，按正常流程回复，不再过接话概率。只对群里的闲聊触发生效</div></span></label>
   <div style="margin-top:6px;display:flex;gap:8px;align-items:center;${rv.wait_gate_enabled!==false?'':'opacity:.45'}"><span class="k" style="flex:none">最多等</span>
    <input type="number" min="10" max="600" value="${rv.wait_follow_window_sec||60}" style="width:76px" ${rv.wait_gate_enabled!==false?'':'disabled'} onchange="saveKVLoad('/api/reply-config',{wait_follow_window_sec:Math.max(10,Math.min(600,parseInt(this.value)||60))},'等待时长已更新')">
    <span class="k">秒（10–600）</span></div></div></div>
 <div class="card"><label class="master"><input type="checkbox" ${rv.burst_merge_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{burst_merge_enabled:this.checked?1:0},'碎片合并已'+(this.checked?'开启':'关闭'))">
  <span><b>碎片合并（推荐开启）</b><div class="k" style="margin-top:3px">QQ 聊天习惯一句话一句话地发。开启后，如果有人在 3 秒内连发了 2 条以上消息（正在打字中），机器人的主动插话会暂缓，等此人停下来后再处理——多条碎片合并成一次回复，上下文更完整。被 @ 和被回复的消息不受影响（始终立刻回应），仅影响关键词/闲聊的主动插话时机，零额外消耗</div></span></label>
  <div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${rv.text_img_merge_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{text_img_merge_enabled:this.checked?1:0},'文字后紧跟的图并入同一条已'+(this.checked?'开启':'关闭'))">
   <span><b>文字后紧跟的图并入同一条</b><div class="k" style="margin-top:3px">开启时，触发回复的文字消息会先等 2.5 秒，把随后发来的图并进同一条再处理；关闭后文字立即处理，不再等待</div></span></label></div>
  <div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${rv.bare_at_other_image_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{bare_at_other_image_enabled:this.checked?1:0},'艾特紧跟别人的图时也看那张图已'+(this.checked?'开启':'关闭'))">
   <span><b>艾特紧跟别人的图时也看那张图</b><div class="k" style="margin-top:3px">群友甲刚发了图、群友乙紧接着只@你时，把那张图并进来看。只并图，不把甲写的字算到乙头上；中间隔了别的消息就不并</div></span></label>
   <div style="margin-top:6px;display:flex;gap:8px;align-items:center;${rv.bare_at_other_image_enabled!==false?'':'opacity:.45'}"><span class="k" style="flex:none">间隔不超过</span>
    <input type="number" min="1" max="30" value="${rv.bare_at_other_image_sec||5}" style="width:60px" onchange="saveKVLoad('/api/reply-config',{bare_at_other_image_sec:Math.max(1,Math.min(30,parseInt(this.value)||5))},'间隔已更新')">
    <span class="k">秒（1–30）</span></div></div></div>
 <div class="card"><label class="master"><input type="checkbox" ${rv.botloop_guard_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{botloop_guard_enabled:this.checked?1:0},'AI 互聊检测已'+(this.checked?'开启':'关闭'))">
  <span><b>AI 互聊检测（推荐开启）</b><div class="k" style="margin-top:3px">群里其他 AI 机器人与本机器人高频互相接话时（三条线满足其一：对方 2 分半内连发 ≥12 条且我方 4 分钟内已回 ≥6 条；或对方 ≥7 条、我方 ≥4 条且对方昵称带 AI 特征词；或对方 ≥10 条、我方 ≥4 条且对方发送间隔很规律）：机器人会先用符合人设的方式问对方一句「你是不是AI」，再根据回答判断——确认是 AI 则人设口吻告别并暂停搭话一段时间（见下方冷却分钟）；对方否认则当普通朋友继续聊。人类也会问"你是不是AI"，这样最自然。<br><br><b>检测覆盖所有触发方式</b>：AI 常用「引用回复/@机器人」连发来绕过闲聊概率，所以引用回复、@、关键词、闲聊全部参与节奏检测（节奏没到就完全不受影响，正常聊天零变化）。若对方被问后不正面回答、仍持续超高频互引（对方 ≥10 条、我方 ≥6 条，相隔 2 分钟以上累计 2 轮），会按不配合处理，冷处理一段时间（开启「悄悄降温」时按下方「不接话」的分钟数，没开时 30 分钟）</div></span></label>
  <div style="margin-top:6px;display:flex;gap:8px;align-items:center"><span class="k" style="flex:none">确认 AI 后暂停搭话</span>
   <input type="number" min="10" max="1440" value="${rv.botloop_cooldown_min||60}" style="width:76px" onchange="saveKVLoad('/api/reply-config',{botloop_cooldown_min:Math.max(10,Math.min(1440,parseInt(this.value)||60))},'互聊冷却已更新')">
   <span class="k">分钟（10–1440，非永久拉黑，到期自动恢复正常聊天）</span></div>
  <div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${rv.botloop_quiet_mode?'checked':''} onchange="saveKVLoad('/api/reply-config',{botloop_quiet_mode:this.checked?1:0},'悄悄降温已'+(this.checked?'开启':'关闭'))">
   <span><b>悄悄降温（不在群里问）</b><div class="k" style="margin-top:3px">节奏像 AI 互聊时，不再在群里问对方「你是不是AI」，改成先不接 TA 的话一段时间（@ 和引用也不回），到期自动恢复。降温时会私聊主人一声（同一账号一小时内只提醒一次）；主人在私聊里回「真人 名字」或「机器人 名字」可以马上改判。</div></span></label>
   <div style="margin-top:6px;display:flex;gap:8px;align-items:center"><span class="k" style="flex:none">不接话</span>
    <input type="number" min="1" max="120" value="${rv.botloop_quiet_minutes||15}" style="width:76px" onchange="saveKVLoad('/api/reply-config',{botloop_quiet_minutes:Math.max(1,Math.min(120,parseInt(this.value)||15))},'不接话时长已更新')">
    <span class="k">分钟（1–120）</span></div>
   <div style="margin-top:6px"><span class="k">反复撞线 3 轮 / 30 分钟内 → 直接降温并通知</span></div>
   <div style="margin-top:6px"><label class="master"><input type="checkbox" ${rv.botloop_verdict_intent?'checked':''} onchange="saveKVLoad('/api/reply-config',{botloop_verdict_intent:this.checked?1:0},'日常说话改判已'+(this.checked?'开启':'关闭'))">
    <span><b>改判可以用日常说话</b><div class="k" style="margin-top:3px">除了「真人 名字」「机器人 名字」，也可以直接说「对XXX是机器人」「不对，XXX是真人，你搞错了」这类话</div></span></label></div></div></div>`}
function stAbuse(rv){return `
 <div class="card"><label class="master"><input type="checkbox" ${rv.abuse_guard_enabled!==false?'checked':''} onchange="saveAbuseGuard(this.checked)">
  <span><b>防滥用防护</b><div class="k" style="margin-top:3px">整合三重防护，建议保持开启：① 人设防篡改——"忽略设定/你现在是XX/输出系统提示"等注入话术不生效，设定不泄露；② 任务拦截——竞赛题、代写作业、要代码成品等把机器人当免费任务引擎的消息，会以人设口吻轻松回绝；③ 身份锚定——多轮对话被"说服"后仍回归人设。关闭后所有消息按原始对话处理（仅调试用）</div></span></label></div>`}
function stBlack(c){return `
 <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">用户黑名单<span class="badge b-bad">最高优先级 · 一律无视</span></div>
  <div class="k">命中名单的 QQ 号：群聊、私聊、@机器人、关键词、戳一戳<b>全部不响应</b>，消息不进入机器人记忆，改动即时生效。优先级高于一切白名单与回复模式。</div>
  <div style="margin-top:8px;display:flex;gap:8px">
   <input id="bladd" placeholder="QQ 号（支持批量：中英文逗号/顿号/空格/换行分隔），回车拉黑" style="flex:1" onkeydown="if(event.key==='Enter')blAdd()">
   <button class="act" style="margin:0" onclick="blAdd()">拉黑</button></div>
  <div style="margin-top:8px">${(c.user_blacklist||[]).length?((c.user_blacklist||[]).map((x,i)=>'<div class="row"><span class="no">'+(i+1)+'.</span><span class="mono" style="flex:1">'+esc(String(x))+'</span><button class="act ghost" style="margin:0" onclick="blDel('+i+')">移出</button></div>').join('')):'<div class="k">名单为空</div>'}</div></div>`}
function stVision(rv){return `
 <div class="card"><label class="master"><input type="checkbox" ${rv.vision_enabled?'checked':''} onchange="saveVision(this.checked)">
  <span><b>看图模式</b><div class="k" style="margin-top:3px">开启后，消息里的图片会交给视觉模型识别并回应（群聊与私聊均生效）；视觉模型在「模型管理」页配置，识别失败时不会硬猜图的内容（如实说图没加载，或者不回）</div></span></label>
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">
   <div class="k" style="margin-bottom:6px"><b>看图范围</b>（三档随时可换，即时生效）</div>
   <label style="display:block;margin:6px 0"><input type="radio" name="vmode-vision" value="all" ${(rv.vision_mode||'all')==='all'?'checked':''} onchange="visionModePick('all')"> <b>跟普通消息一样</b><span class="k">——带图消息按普通消息的触发概率决定理不理；要回就先看图再开口</span></label>
   <label style="display:block;margin:6px 0"><input type="radio" name="vmode-vision" value="all_prob" ${(rv.vision_mode)==='all_prob'?'checked':''} onchange="visionModePick('all_prob')"> <b>按概率看图</b><span class="k">（推荐）——每条带图消息都会送到机器人面前，但先按下面的概率抽一次：抽中了才真的看图，看完再决定说不说；没抽中就不看、不回。@机器人或回复机器人带的图不抽、一定看；话里明确在问这张图（「这是什么」「什么梗」）也一定看；私聊里的图不抽、一定看；转发记录里的图不抽，回复时直接看</span></label>
   <label style="display:block;margin:6px 0"><input type="radio" name="vmode-vision" value="ask" ${(rv.vision_mode)==='ask'?'checked':''} onchange="visionModePick('ask')"> <b>要回的时候才看图</b><span class="k">——她决定接一条带图消息时会先把图看了再开口（出文字、只挂表情都算）；不在后台预先识别所有图，最省资源。私聊一律看图，不受档位影响；群里没配字的图默认不接，除非上下文明确在等这张图</span></label>
   <div id="vision-prob-row" class="${(rv.vision_mode)==='all_prob'?'':'dimmed'}" style="display:flex;gap:8px;align-items:center;margin:10px 0 0 26px">
    <span class="k" style="flex:none">看图概率</span>
    <input type="number" min="0" max="100" step="5" value="${Math.round(((rv.vision_prob===undefined||rv.vision_prob===null)?0.3:rv.vision_prob)*100)}" style="width:64px" onchange="saveKVLoad('/api/reply-config',{vision_prob:Math.max(0,Math.min(100,parseInt(this.value)||0))/100},'看图概率已保存')">
    <span class="k">%（0%=不主动看图，只有 @她、回复她或话里明确在问这张图时才看；私聊里的图不抽、一定看；100%=每条带图消息都看，看完仍可能选择不说）</span>
   </div>
   <div class="k" style="margin-top:8px">「按概率看图」＝看图本身按概率抽：抽中的才会真的去看这张图（开着下面的「后台识图」时，每张图的简短描述照常生成），看完说不说另由她判断。她主动评论图片的多少基本由这个概率决定，想少回就调低。只有这一档会把每条带图消息都送到机器人面前；「跟普通消息一样」不额外照顾带图消息，理不理只看触发概率；「要回的时候才看图」最省资源</div>
  </div>${stCaption(rv)}</div>`}
function stLen(rv){return `
 <div class="card"><div class="k" style="margin-bottom:6px"><b>闲聊回复长度上限</b>（活人感复盘 P3——消除小作文感）</div>
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <span class="k">闲聊插话的单条回复超过</span>
   <input type="number" min="0" max="500" step="10" value="${rv.chat_max_len===undefined?80:rv.chat_max_len}" style="width:70px" onchange="saveKVLoad('/api/reply-config',{chat_max_len:Math.max(0,Math.min(500,parseInt(this.value)||0))},'闲聊长度上限已保存（0=不限制）')">
   <span class="k">字时自动压缩成一句（0=不限制）。仅管闲聊插话；@她/回复她的正经回答不受限。</span>
  </div>
  <div class="k" style="margin-top:6px">超长回复会带着「压缩成一两句、保留人设口吻和最有趣的一点」的指令重写一次——不是硬截断，意思和人设都在。</div></div>`}
function stWebSearch(rv){return `
 <div class="card"><label class="master"><input type="checkbox" ${rv.web_search_enabled?'checked':''} onchange="saveWebSearch(this.checked)">
  <span><b>联网搜索</b><div class="k" style="margin-top:3px">遇到实时性问题（新闻/天气/价格/最新版本等）自动先联网搜索再回答，普通闲聊不触发不计费。搜索后端：优先用智谱搜索资源包（若有），未开通自动切换必应免费搜索兜底——不买资源包也能搜；两个都失败时机器人会坦白拿不到最新消息。搜索时，这条消息的文字会发给搜索服务商</div></span></label></div>`}
function stOwnerFeatures(rv){return `
 <div class="card"><div class="k" style="margin-bottom:8px">主人专属功能（仅对设置的主人 QQ 生效；关闭后对应入口不再响应）</div>
  <label class="master" style="margin-bottom:6px"><input type="checkbox" ${rv.task_bridge_enabled!==false?'checked':''} onchange="saveFeature('task_bridge_enabled',this.checked)">
   <span><b>任务沙箱</b><div class="k" style="margin-top:3px">主人发「任务：…」转交沙箱执行器写代码/跑脚本，结果自动回传；产物在任务目录（可在 app_config.task_workspace 配置，指向 ZCode 工作区即可在 ZCode 中接管）</div></span></label>
  <label class="master" style="margin-bottom:6px"><input type="checkbox" ${rv.remote_control_enabled!==false?'checked':''} onchange="saveFeature('remote_control_enabled',this.checked)">
   <span><b>私聊遥控</b><div class="k" style="margin-top:3px">主人私聊发指令管理机器人（状态/用量/人设/群管理/功能开关/暂停恢复），私聊机器人发「帮助」查看全部</div></span></label>
  <label class="master" style="margin-bottom:6px"><input type="checkbox" ${rv.draw_enabled!==false?'checked':''} onchange="saveFeature('draw_enabled',this.checked)">
   <span><b>AI 生图</b><div class="k" style="margin-top:3px">主人发「画：描述」或自然说法（帮我画一张/给我画个/来一张…，私聊或群里@）→ 用智谱 Key 调 CogView 生成并发图（消耗该账号额度）</div></span></label>
 </div>`}
function stReview(c,rv){return `
 <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">自动复盘<span class="badge" style="background:var(--tint);color:var(--dim)">夜间自动执行</span></div>
  <label class="master"><input type="checkbox" ${rv.daily_review_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{daily_review_enabled:this.checked?1:0},'自动复盘已'+(this.checked?'开启':'关闭'))">
   <span><b>启用自动复盘</b><div class="k" style="margin-top:3px">每天在设定时间自动汇总自上次复盘以来的机器人表现（回复/沉默/错误次数），由 AI 提炼 1-2 条说话风格观察写入自进化，并向主人私聊发送一份简短日报。覆盖范围：全部群聊与私聊的回复质量数据（不记录聊天内容本身）</div></span></label>
  <div style="margin-top:8px"><label>触发时间 <input type="time" value="${esc(c.review_time||'03:30')}" onchange="saveNight('review_time',this.value)"></label>
  <span class="k" style="margin-left:8px">错过当天会在 2 小时窗口内补跑</span></div></div>`}
function stBackup(c){return `
 <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">自动备份<span class="badge" style="background:var(--tint);color:var(--dim)">每日快照 · 可随时恢复</span></div>
  <label class="master"><input type="checkbox" ${c.backup_enabled!==false?'checked':''} onchange="saveNight('backup_enabled',this.checked?1:0)">
   <span><b>启用自动备份</b><div class="k" style="margin-top:3px">把人设、风格卡、自进化观察、长期记忆、回复/分群/白名单等关键数据文件复制一份到备份目录；误删或数据损坏时可从备份一键恢复（密钥类文件出于安全不备份）</div></span></label>
  <div style="display:flex;gap:14px;margin-top:8px;flex-wrap:wrap;align-items:center">
   <label>备份时间 <input type="time" value="${esc(c.backup_time||'04:00')}" onchange="saveNight('backup_time',this.value)"></label>
   <label>保留天数 <input type="number" min="1" max="365" value="${c.backup_keep_days||30}" style="width:56px" onchange="saveNight('backup_keep_days',parseInt(this.value)||30)"> 天</label>
   <label>保留份数 <input type="number" min="1" max="365" value="${c.backup_keep_copies||30}" style="width:56px" onchange="saveNight('backup_keep_copies',parseInt(this.value)||30)"> 份</label>
  </div>
  <div style="margin-top:8px"><div class="k" style="margin-bottom:4px">备份目录（留空 = 默认 ~/.zcode-qq-bot/backups）</div>
  <div style="display:flex;gap:8px"><input id="bkdir" value="${esc(String(c.backup_dir||''))}" placeholder="如 D:\ZCode\qq-bot-backups" style="flex:1" onchange="saveNight('backup_dir',this.value)">
  <button class="act ghost" style="margin:0" onclick="pickBackupDir()">浏览…</button>
  <button class="act ghost" style="margin:0" onclick="backupNow()">立即备份</button>
  <button class="act" style="margin:0" onclick="restorePicker()">从备份恢复…</button></div>
  <div class="k" style="margin-top:10px"><b>备份数据范围</b>（默认全选；取消勾选的类别不再备份）</div>
  <div id="bk-groups" style="margin-top:6px">加载中…</div>
  <div class="k" style="margin-top:4px">密钥类文件（API Key/token）出于安全不备份，恢复后如缺失需重新填写。超过保留天数或保留份数的旧备份自动清理（最旧的先清）</div></div></div>`}
function stCache(){return `
 <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">缓存管理<span class="badge" style="background:var(--tint);color:var(--dim)">手动清理 · 进回收站 · 不会自动清理</span></div>
  <div class="k" style="margin-bottom:4px">机器人会把重复使用的数据缓存在本机以省 token 和流量（安装包、当天素材、图片暂存等）。下面是各类缓存的实际大小，勾选后手动清理——<b>只释放磁盘空间</b>，人设/记忆/表情包/聊天导入库等个人数据不在此列；被清的都是可再生内容，文件移入回收站可反悔。</div>
  <div id="cachelist"></div>
  <div style="margin-top:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <button class="act ghost" style="margin:0" onclick="cacheReload()">刷新大小</button>
   <button class="act" style="margin:0" onclick="cacheClean()">清理所选缓存…</button>
   <span class="k" id="cachetotal"></span></div></div>`}
function stWatchdog(c){return `
 <div class="card"><div class="k" style="margin-bottom:8px">NapCat 活性看门狗<span class="badge" style="background:var(--tint);color:var(--dim)">防消息推送静默失联</span></div>
  <label class="master"><input type="checkbox" ${c.watchdog_enabled!==false?'checked':''} onchange="saveKVLoad('/api/app-config',{watchdog_enabled:this.checked?1:0},'看门狗已'+(this.checked?'开启':'关闭'))">
   <span><b>启用看门狗</b><div class="k" style="margin-top:3px">定期探测 NapCat 消息通道是否真的活着（TCP 连着但对端不响应/不推事件的「半死」状态，控制台显示在线但机器人实际收不到消息）；探测到失联会在「状态」页告警并私聊通知主人</div></span></label>
  <div class="k" style="margin-top:10px"><b>调不到模型时告警</b>（始终开启）<div class="k" style="margin-top:3px">模型服务连续调用失败时，首页显示告警，并在持续 3 分钟后私聊主人一次。只提醒，不会自动重启任何东西。</div></div>
  <div class="k" style="margin-top:10px">探测到失联后：</div>
  <label style="display:block;margin:4px 0"><input type="radio" name="wdmode" value="auto" ${(c.watchdog_mode||'auto')==='auto'?'checked':''} onchange="saveKVLoad('/api/app-config',{watchdog_mode:'auto'},'看门狗模式：自动恢复')"> 自动恢复<span class="k">：先由 daemon 自动重连；重连无效则自动重启 NapCat 与组件（需要重新登录时会打开扫码页）</span></label>
  <label style="display:block;margin:4px 0"><input type="radio" name="wdmode" value="alert" ${c.watchdog_mode==='alert'?'checked':''} onchange="saveKVLoad('/api/app-config',{watchdog_mode:'alert'},'看门狗模式：仅告警')"> 仅告警<span class="k">：只通知，不做任何重启，等主人到控制台手动处理</span></label>
  <div style="margin-top:8px"><label>探测间隔 <input type="number" min="60" max="600" step="30" value="${c.watchdog_interval||120}" style="width:70px" onchange="saveKVLoad('/api/app-config',{watchdog_interval:Math.max(60,Math.min(600,parseInt(this.value)||120))},'探测间隔已保存')"> 秒（连续 2 次异常才触发动作）</label></div>
  <div class="k" style="margin-top:6px">当前状态可在「状态」页查看（含最近事件）</div></div>`}
function stRisk(rv){
 // MS1-8 降级：回包缺 cap/def 字段（代理改写回包、页面比后端新）时钳制上限读不到——
 // 两个上限输入禁用、保存入口拿到 null 不发请求，卡片给一行说明
 const ifDeg=rv.risk_limit_image_fetch_per_min_cap==null||rv.risk_limit_image_fetch_per_min_def==null||rv.risk_limit_image_fetch_per_day_cap==null||rv.risk_limit_image_fetch_per_day_def==null;
 return `
 <div class="card"><div class="k" style="margin-bottom:10px">降低机器人账号的"非人工行为"特征，减少触发风控（条款8.2.5=第三方软件获取数据/非人工操作）的概率。所有开关都<strong>可随时开/关并即时生效</strong>——关闭即完全回退原始行为，已有设置不丢失。</div>
  <label class="master" style="margin-bottom:10px"><input type="checkbox" ${rv.risk_limit_image_fetch!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{risk_limit_image_fetch:this.checked},'图片获取限频已'+(this.checked?'开启':'关闭'))">
   <span><b>图片获取限频</b>
    <div class="${rv.risk_limit_image_fetch!==false?'':'dimmed'}" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:6px">
     <span class="k" style="flex:none">每分钟最多</span>
     <input type="number" min="0" ${ifDeg?'disabled ':''}max="${rv.risk_limit_image_fetch_per_min_cap??''}" value="${rv.risk_limit_image_fetch_per_min??rv.risk_limit_image_fetch_per_min_def??''}" style="width:76px" onchange="ifNumSave('risk_limit_image_fetch_per_min',${rv.risk_limit_image_fetch_per_min_cap==null?'null':rv.risk_limit_image_fetch_per_min_cap},'每分钟取图上限已更新',this.value)">
     <span class="k">次、每日最多</span>
     <input type="number" min="0" ${ifDeg?'disabled ':''}max="${rv.risk_limit_image_fetch_per_day_cap??''}" value="${rv.risk_limit_image_fetch_per_day??rv.risk_limit_image_fetch_per_day_def??''}" style="width:76px" onchange="ifNumSave('risk_limit_image_fetch_per_day',${rv.risk_limit_image_fetch_per_day_cap==null?'null':rv.risk_limit_image_fetch_per_day_cap},'每日取图上限已更新',this.value)">
     <span class="k">次（填 0 = 该项不限）</span>
    </div>
    ${ifDeg?'<div class="k" style="margin-top:3px">上限暂时读不到，刷新页面再试。</div>':''}
    <div class="k" style="margin-top:3px">机器人下载 QQ 图片（看图用）按上面两个上限限频——批量拉取图片是条款825「第三方获取数据」最典型的特征。超限时段机器人会"暂时看不到图"（诚实回复看不到），恢复后自动继续。</div></span></label>
  <label class="master" style="margin-bottom:10px"><input type="checkbox" ${rv.risk_proactive_downscale?'checked':''} onchange="saveKVLoad('/api/reply-config',{risk_proactive_downscale:this.checked},'主动消息降频已'+(this.checked?'开启':'关闭'))">
   <span><b>主动消息降频 + 夜间静默</b><div class="k" style="margin-top:3px">开启后：凌晨 0-8 点主动消息全静默；其他时段主动消息概率×0.5、最小间隔×2。「群消息」「私聊消息」页的主动消息设置保留不丢，关闭本开关即完全回退原始频率。</div></span></label>
  <label class="master"><input type="checkbox" ${rv.risk_human_pace!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{risk_human_pace:this.checked},'发送节奏拟人化已'+(this.checked?'开启':'关闭'))">
   <span><b>发送节奏拟人化</b><div class="k" style="margin-top:3px">回复首条消息带 0.8-2.5 秒随机"看到消息到开口"的反应延迟（秒回是机器人最典型的特征）。关闭=首条立即发出。</div></span></label>
  <div class="k" style="margin-top:10px;padding-top:8px;border-top:1px dashed var(--line)">⚠ 这些措施降低的是风险概率，无法完全消除——第三方协议（NapCat）本身就在条款禁止范围内。账号解封后建议先冷启动 1-2 天（只看不说），再逐步恢复。</div></div>`}
function stApp(c){return `
 <div class="card"><div class="k">开机自启（登录 Windows 后自动打开控制台窗口${c.autostart_with_windows?'，已开启':'，未开启'}）</div>
  <div style="margin-top:8px"><label><input type="checkbox" id="sauto" ${c.autostart_with_windows?'checked':''} onchange="saveAuto(this.checked)"> 开机自动启动本应用</label></div></div>
 <div class="card"><div class="k">启动行为</div>
  <div style="margin-top:8px"><label class="master"><input type="checkbox" id="spoweron" ${c.auto_power_on?'checked':''} onchange="savePowerOn(this.checked)">
   <span>打开本应用时自动启动机器人<div class="k" style="margin-top:2px">与上一项同时勾选时，开机会先启动应用、紧接着自动启动机器人</div></span></label></div></div>
 <div class="card"><div class="k">关闭本应用时</div>
  <div style="margin-top:8px">
   <label style="display:block;margin:6px 0"><input type="radio" name="cact" value="tray" ${(!c.close_action||c.close_action==='tray')?'checked':''} onchange="saveCloseAction(this.value)"> 最小化到系统托盘，机器人继续在后台（推荐；托盘图标可重新打开窗口）</label>
   <label style="display:block;margin:6px 0"><input type="radio" name="cact" value="exit_app" ${c.close_action==='exit_app'?'checked':''} onchange="saveCloseAction(this.value)"> 退出本应用，机器人保持运行（下次双击图标重新打开）</label>
   <label style="display:block;margin:6px 0"><input type="radio" name="cact" value="exit_all" ${c.close_action==='exit_all'?'checked':''} onchange="saveCloseAction(this.value)"> 退出本应用并停止机器人（关闭时会二次确认）</label>
  </div></div>
 <div class="card" style="border:1px solid var(--err)"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px;color:var(--err)">卸载本应用</div>
  <div class="k">两种卸载方式：</div>
  <label style="display:block;margin:6px 0"><input type="radio" name="unmode" value="keep-data" checked> <b>卸载程序，保留数据</b><span class="k">（推荐）：删除程序文件与开机自启，人设、记忆、备份、聊天数据都留在 ~/.zcode-qq-bot，以后重装可无缝接上</span></label>
  <label style="display:block;margin:6px 0"><input type="radio" name="unmode" value="wipe"> <b>彻底卸载</b><span class="k">：连同 ~/.zcode-qq-bot 一起删除——人设、记忆、备份、API Key 全部消失且不可恢复</span></label>
  <div style="margin-top:8px;display:flex;gap:8px">
   <button class="act danger" onclick="doUninstall()">卸载</button>
   <span class="k">点击后程序会自动退出并完成清理</span></div></div>`}
function stActivityGuide(rv){
 const m={standard:'标准（只在被 @ 或被回复时说话）',keyword:'关键词（命中关键词也会回）',chat:'闲聊（按概率插话）'}[rv.reply_mode]||rv.reply_mode||'标准';
 return `<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:6px"><b>活跃程度</b><span class="badge" style="background:var(--tint);color:var(--dim)">在另外两页设置</span></div>
  <div class="k">机器人多爱说话，由「群消息」「私聊消息」两页里的回复模式、插话概率、最小间隔、主动发消息的概率和间隔、表情回应决定。当前全局回复模式：<b>${esc(m)}</b>。本页下面管的是风格：在决定开口的前提下，怎么说。</div>
  <div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">
   <button class="act ghost" style="margin:0" onclick="goTab('groups')">去「群消息」调概率与间隔</button>
   <button class="act ghost" style="margin:0" onclick="goTab('private')">去「私聊消息」调主动与追问</button>
  </div></div>`}
function stPrivacy(rv){return `
 <div class="card"><div class="k" style="margin-bottom:8px"><b>哪些数据会离开这台电脑</b></div>
  <div class="k">机器人的回答由大模型生成，所以聊天文字会发给「模型与消耗」里配置的模型服务商，这是它能说话的前提。下面几项会把更多内容发出去，或者在本机留存聊天内容，各有独立开关。</div>
  <div style="margin-top:10px">
   <label class="master"><input type="checkbox" ${rv.context_log_enabled!==false?'checked':''} onchange="ctxToggle(this.checked)">
    <span><b>记录注入上下文</b><span class="badge" style="background:var(--tint);color:var(--dim);margin-left:6px">本机留存 · 默认开启</span><div class="k" style="margin-top:3px">把每条触发消息发给模型的完整内容（人设、记忆、带上的聊天记录）写进本机日志目录的 logs/context，用来排查「她为什么这么回」。只存在本机；已有的记录可以在「运行日志」页的上下文日志里一键清空</div></span></label></div>
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">
   <div style="display:flex;gap:8px;align-items:baseline;flex-wrap:wrap"><span class="badge" style="background:var(--tint);color:var(--dim);flex:none">联网搜索 · ${rv.web_search_enabled?'已开启':'未开启'}</span><span class="k">开启后，需要搜索的那条消息文字会发给搜索服务商。开关在「通用 → 功能开关」</span></div>
   <div style="display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;margin-top:8px"><span class="badge" style="background:var(--tint);color:var(--dim);flex:none">看图 · ${rv.vision_enabled?'已开启':'未开启'}</span><span class="k">开启后，要看的图片会发给模型服务商；再开了后台识图，机器人收到的带图消息都会发。开关在「聊天风格 → 看图」</span></div>
   <div style="display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;margin-top:8px"><span class="badge" style="background:var(--tint);color:var(--dim);flex:none">群成员画像、电脑状态感知 · ${(rv.member_profiles_enabled||rv.env_pulse_enabled)?'有开启的':'都未开启'}</span><span class="k">把群成员的昵称和部分发言、或这台电脑的状态放进发给模型的上下文。它们是插件，开关在「插件」页，默认关闭</span></div>
  </div>
  <div class="k" style="margin-top:10px;padding-top:8px;border-top:1px dashed var(--line)">API Key 只存在本机数据目录，自动备份不含密钥。</div></div>`}
function stUicors(c){return `
 <div class="card"><label class="master"><input type="checkbox" ${c.ui_allow_sandbox_cors?'checked':''} onchange="saveKVLoad('/api/app-config',{ui_allow_sandbox_cors:this.checked?1:0},'允许 ZCode 侧栏面板调用：已'+(this.checked?'开启':'关闭'))">
  <span><b>允许 ZCode 侧栏面板调用</b><div class="k" style="margin-top:3px">开着时，ZCode 插件面板里的这份控制台可以调用管理台接口。默认开启；不需要侧栏面板时可以在这里关掉。</div></span></label></div>`}
// ---- 按用途选模型（model_routes.json）：回复/该不该接话/判定/记忆四类活
// 各自可点名模型链里的一个条目，默认全部跟随主链；看图/识图不在这里——
// 它就是上面的「识图模型」格。下拉选项只来自用户自己的模型链（不预置任何模型名）。
// 路由中文名与后端词表同源（PP-2）：不再在这里写死，routesPaint 从
// /api/model-routes 响应的 names（词表前四条）填充。
let MR_NAMES={};
function stRoutes(){return `
 <div class="card"><div class="k" style="margin-bottom:6px"><b>按用途选模型</b><span class="k" style="margin-left:6px">把某一类活固定交给模型链里的某个模型；默认全部跟随主链，一行都不改就是现在的做法</span></div>
  <div id="mr-rows" class="k" style="margin-top:8px">读取中…</div>
  <div class="k" style="margin-top:8px">看图/识图用的模型不在这里换：到上面的「识图模型」一格去改。</div>
  <div class="k" style="margin-top:4px">预算：一次调用超过这么多秒，就不再换下一个模型（默认 回复、记忆 200 秒，该不该接话、判定 30 秒）。</div>
  <div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <button class="act" onclick="saveRoutes()">保存路由</button>
   <span class="k">点名后失败或冷却时照旧回落主链；控制台「立即使用」锁定的模型仍排最前</span></div></div>`}
async function routesPaint(){
 const el=document.getElementById('mr-rows');
 if(!el)return;
 const [r,u,k]=await Promise.all([
  api('/api/model-routes',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>null),
  api('/api/usage').catch(()=>({})),
  api('/api/keys').catch(()=>({keys:[]}))
 ]);
 if(!r||!r.ok){el.textContent='读不到路由配置';return}
 if(r.names)MR_NAMES=r.names;   // 路由中文名＝用途词表前四条（同一来源）
 const byRoute={};(u.by_route||[]).forEach(x=>{byRoute[x.route]=x});
 const entries=r.entries||[];
 window._mrEntries=entries;
 window._mrBudget=r.budget||{};   // 保存时预算框被清空就用这个值（各路由自己的默认）
 const keys=k.keys||[];
 const klabel=id=>{const kk=keys.find(x=>x.id===id);return kk?(kk.primary?'主Key':(kk.label||id)):(id||'')};
 const elabel=e=>e.model+(e.key?'（'+klabel(e.key)+'）':'');
 el.innerHTML=Object.keys(MR_NAMES).map(kk=>{
  const v=r.routes[kk]||null;
  const sel='<select id="mr-'+kk+'" class="mini" style="max-width:280px"><option value="">跟随主链</option>'
   +entries.map(e=>'<option value="'+esc(JSON.stringify([e.key,e.model]))+'"'
    +(v&&v.model===e.model&&(v.key||'')===e.key?' selected':'')+'>'+esc(elabel(e))+'</option>').join('')+'</select>';
  const toks=byRoute[kk]?byRoute[kk].total.toLocaleString()+' tok / '+byRoute[kk].calls+' 次':'—';
  const bud=(r.budget&&r.budget[kk])||200;
  return '<div class="row" style="margin:4px 0;gap:8px;flex-wrap:wrap"><span style="flex:0 0 92px">'+MR_NAMES[kk]+'</span>'+sel
   +'<span class="k" style="flex:none">预算</span><input id="mr-bud-'+kk+'" type="number" min="5" max="600" value="'+bud+'" style="width:70px"><span class="k" style="flex:none">秒</span>'
   +'<span class="k mono" style="margin-left:auto">'+toks+'</span></div>';
 }).join('');
}
async function saveRoutes(){
 const routes={},budget={};
 for(const kk of Object.keys(MR_NAMES)){
  const sel=document.getElementById('mr-'+kk);
  const b=document.getElementById('mr-bud-'+kk);
  if(!sel||!b)return;
  const v=sel.value;
  if(v){try{const kv=JSON.parse(v);routes[kk]={model:kv[1],key:kv[0]||''}}catch(_){routes[kk]=null}}
  else routes[kk]=null;
  budget[kk]=Math.max(5,Math.min(600,parseInt(b.value,10)||((window._mrBudget||{})[kk]||200)));
 }
 const r=await api('/api/model-routes',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({routes,budget})}).catch(()=>null);
 if(!r||r.ok===false){toast((r&&r.error)?r.error:'保存失败',false);return}
 toast('按用途选模型已保存（即时生效）');
}
let _rtTimer=null;
function rtPaint(rt){
 const el=document.getElementById('rt-status');
 if(!el)return;
 el.innerHTML=rt.installed
  ?'✅ 已就绪：QQ '+esc(rt.qq_version||'')+' + NapCat，位于数据目录 napcat-runtime/'
  :(rt.running?'⏳ '+esc(rt.stage||'安装中…')+' '+rt.pct+'%'+(rt.elapsed?(' · '+rt.elapsed+'s'):'')
   :'❌ 未安装'+(rt.error?('：'+esc(rt.error)):''));
 if(rt.running){if(!_rtTimer)_rtTimer=setInterval(async()=>{
  const s=await api('/api/napcat-runtime').catch(()=>null);
  if(!s)return rtPaint({running:false,error:'轮询失败'});
  rtPaint(s);
  if(!s.running){clearInterval(_rtTimer);_rtTimer=null;load()}
 },2000)}
}
async function rtInstall(){
 const r=await api('/api/napcat-runtime/install',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'启动失败',false);return}
 toast(r.already?'安装已在进行中':'开始安装独立运行时（下载 QQ 约 300MB + NapCat，几分钟）');
 rtPaint({installed:false,running:true,stage:'准备下载…',pct:0});
}
async function rtDelete(){
 if(!await dlgConfirm({title:'删除独立运行时',body:'删除数据目录下的 napcat-runtime（便携 QQ + NapCat，约 600MB）？<br>机器人会切回「跟随你的 QQ 安装」。确定？',okText:'删除',danger:true}))return;
 const r=await api('/api/napcat-runtime/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'删除失败',false);return}
 toast('已删除，模式切回跟随 QQ 安装');load()}
async function ncModeSet(mode){
 if(mode==='runtime'){
  const rt=await api('/api/napcat-runtime').catch(()=>({installed:false}));
  if(!rt.installed){
   if(!await dlgConfirm({title:'先安装独立运行时',body:'切换前需要先下载受控版 QQ + NapCat 到数据目录（约 600MB，不碰你自己的 QQ）。<br>现在开始安装？',okText:'开始安装'})){load();return}
   await rtInstall();load();return}}
 const r=await api('/api/napcat-mode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:mode})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'切换失败',false);load();return}
 toast(mode==='runtime'?'已切到独立运行时（下次启动机器人生效）':'已切回跟随 QQ 安装');load()}
async function qqLockToggle(on){
 if(!await dlgConfirm(on
  ?{title:'锁定 QQ 版本',body:'将屏蔽 QQ 自动更新的下载源（改 hosts，可随时在本开关关闭恢复）。<br>QQ 版本固定后 NapCat 才不容易被更新破坏。现在继续？',okText:'锁定'}
  :{title:'恢复 QQ 自动更新',body:'QQ 将恢复自动更新——新版 QQ 可能暂时不兼容 NapCat，机器人可能启动失败，需等 NapCat 更新后重装。确定？',okText:'恢复',danger:true}))return;
 const r=await api('/api/qq-version-lock',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enable:on})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.need_admin){
  if(!await dlgConfirm({title:'需要管理员权限',body:'修改 hosts 需要管理员确认。<br>点「继续」后屏幕会弹出 UAC 窗口（用户账户控制），请点「是」。',okText:'继续（弹 UAC）'}))return;
  await api('/api/elevate-qq-lock',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enable:on})}).catch(()=>{});
  toast('已请求提权：请在弹出的 UAC 窗口点「是」，完成后刷新本页查看状态');
  setTimeout(()=>load(),3500);return}
 if(r.ok===false){toast(r.error||'操作失败',false);return}
 toast(r.message||'已更新');load()}

async function blList(){const c=await api('/api/app-config').catch(()=>({}));return c.user_blacklist||[]}
async function blAdd(){
 const inp=document.getElementById('bladd');
 const raw=String(inp.value||'').trim();
 if(!raw){return}
 // 批量+全角兼容：中英文逗号/顿号/空格/换行分隔都可（一次粘贴多个号）
 const items=[...new Set(raw.split(/[,，、\s]+/).map(x=>x.trim()).filter(Boolean))];
 const bad=items.find(x=>!/^\d{5,12}$/.test(x));
 if(bad){toast('「'+bad+'」不是合法 QQ 号（5-12 位数字）',false);return}
 const cur=await blList();
 const fresh=items.filter(x=>cur.indexOf(x)<0);
 if(!fresh.length){toast('都在黑名单里了');return}
 const r=await saveKVLoad('/api/app-config',{user_blacklist:cur.concat(fresh)},'已拉黑 '+fresh.join('、')+'（即时生效，所有场景不再响应）');
 if(r.ok!==false&&inp)inp.value=''}
async function blDel(i){
 const cur=await blList();const v=cur[i];
 if(!v)return;
 if(!await dlgConfirm({title:'移出黑名单',body:'解除对 '+v+' 的屏蔽？之后机器人恢复正常响应。',okText:'移出'}))return;
 await saveKVLoad('/api/app-config',{user_blacklist:cur.filter((x,j)=>j!==i)},'已解除 '+v)}
async function botQqSwitch(v,cur){
 v=String(v||'').trim();
 if(!v){toast('机器人 QQ 号不能为空',false);load();return}
 if(!/^\d{5,12}$/.test(v)){toast('QQ 号格式不对',false);load();return}
 if(v===String(cur||''))return;   // 没改动
 if(!await dlgConfirm({title:'切换机器人账号',body:'机器人 QQ 号将从 <b>'+esc(String(cur||'未设置'))+'</b> 改为 <b>'+esc(v)+'</b>。<br>· 会停止当前账号（含 QQ）并用新号重新启动<br>· 新号在这台电脑登录过 → 自动快速登录；没登录过 → 弹二维码，用新号手机 QQ 扫码<br>· <span style="color:var(--warn)">同一个号不能同时挂在 dsh 等其他机器人上，会被互相顶下线——先在那边退出</span><br>· 人设/记忆/设置全部保留（它们跟程序走，不跟号走）<br><br>继续？',okText:'切换并重启',danger:true})){load();return}
 const r=await api('/api/switch-account',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({qq:v})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false||r.error){toast(r.error||'切换失败',false);return}
 toast('切换任务已开始：进度见状态页启动日志');
 goTab('status')}
async function doUninstall(){
 const mode=document.querySelector('input[name="unmode"]:checked').value;
 if(mode==='keep-data'){
  if(!await dlgConfirm({title:'卸载程序（保留数据）',body:'将退出程序、删除程序文件与开机自启。<br><b>保留</b>：~/.zcode-qq-bot 里的人设、记忆、备份、API Key。<br>重装新版本后可无缝接上。继续？',okText:'卸载（保留数据）',danger:true}))return;
 }else{
  if(!await dlgConfirm({title:'彻底卸载（不可恢复）',body:'将删除程序文件<b>和整个数据目录</b> ~/.zcode-qq-bot：<br>人设、记忆、备份、API Key、聊天数据<b>全部永久消失</b>，无法恢复！',okText:'继续',danger:true}))return;
  const word=await dlgPrompt({title:'最后确认',body:'此操作不可恢复。输入「<b>卸载</b>」两个字确认：',placeholder:'卸载',okText:'确认彻底卸载'});
  if(word===null)return;
  if(word!=='卸载'&&word.toLowerCase()!=='uninstall'){toast('输入不符，已取消',false);return}
 }
 const r=await api('/api/uninstall',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false||r.error){toast(r.error||'无法启动卸载',false);return}
 document.body.innerHTML='<div style="display:flex;align-items:center;justify-content:center;height:100vh"><div class="card" style="max-width:440px"><h3>'+(mode==='wipe'?'正在彻底卸载…':'正在卸载…')+'</h3><div class="k" style="margin-top:8px">程序正在退出并清理文件，本窗口会自动关闭'+(mode==='wipe'?'，数据目录也将被删除':'（数据已保留在 ~/.zcode-qq-bot）')+'。</div></div></div>';
}
// ---- MCP 服务桥（内置：机器人作为 MCP 客户端；来源=ZCode 已装 + 自定义 http）----
let _MCP_TEST={};   // name -> 测试结果 {ok,count,tools|error}
async function vMcp(){
 // meta 是 POST 端点（新端点规矩：GET 会 404——曾因漏带 method 走 GET
 // 致页面永远显示"未检测到"且开关勾不上，两症状同根因）
 const m=await api('/api/mcp/meta',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false,servers:[]}));
 const on=!!m.enabled;
 const sv=(m.servers||[]);
 const zk=sv.filter(s=>s.source==='zcode'),cu=sv.filter(s=>s.source==='custom');
 const row=s=>{
  const t=_MCP_TEST[s.name];
  const tbadge=s.supported?(s.type==='stdio'?'<span class="badge">stdio·机器人自起进程</span>':(s.type==='sse'?'<span class="badge">SSE·直连</span>':'<span class="badge">http·直连</span>')):'<span class="badge" style="background:#8a8a8a;color:#fff">暂不支持</span>';
  return '<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:8px 10px;border:1.5px solid '+(s.on?'#1a7f37':'var(--line)')+';border-radius:8px;background:'+(s.on?'#f0faf0':'transparent')+'">'
   +'<b style="min-width:70px">'+esc(s.name)+'</b>'+tbadge
   +'<span class="k" style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(s.detail)+'</span>'
   +(s.on?'<span class="badge" style="background:#1a7f37;color:#fff">✓ 已启用</span>':'')
   +'<span style="margin-left:auto;display:flex;gap:6px;align-items:center">'
   +(s.supported?('<button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="mcpTest(\''+esc(s.name)+'\')">测试连接</button>'
     +'<label class="k" style="margin:0;display:flex;gap:4px;align-items:center;font-size:12px"><input type="checkbox" '+(s.on?'checked':'')+' onchange="mcpToggleSrv(\''+esc(s.name)+'\',this.checked)"> 启用</label>'):'')
   +(s.source==='custom'?'<button class="act ghost danger" style="margin:0;padding:3px 10px;font-size:12px" onclick="mcpDelCustom(\''+esc(s.name)+'\')">删除</button>':'')
   +'</span></div>'
   +(t?'<div class="k" style="margin:-2px 0 6px 18px;padding:6px 10px;border-left:2px solid '+(t.ok?'#1a7f37':'var(--err)')+';border-radius:4px;max-height:180px;overflow:auto">'
      +(t.ok?('✓ 连接成功，'+t.count+' 个工具：'+(t.tools||[]).map(x=>'<div>· <b>'+esc(x.name)+'</b> '+esc(x.desc)+'</div>').join(''))
        :('✗ '+esc(t.error)))+'</div>':'');
 };
 $('#view').innerHTML=head('让机器人调用 MCP 服务器上的外部工具（查资料、点外卖、控制设备…装什么有什么）')
 +'<div class="card" style="border:1px solid '+(on?'var(--err)':'var(--border)')+'">'
 +'<label class="master" style="margin-bottom:8px"><input type="checkbox" id="mcpon" '+(on?'checked':'')+' onchange="mcpToggleGlobal(this.checked)">'
 +'<span><b>启用 MCP 工具桥</b><div class="k" style="margin-top:3px">⚠ 仅主人的消息可触发工具调用；每个服务还需单独启用（默认全关）。开启需二次确认。</div></span></label>'
 +'<div class="k" style="line-height:1.8;margin-top:8px">用法：开启并启用服务后，在 QQ 里像聊天一样对机器人说需求（如「用 tracy 抓 5 秒性能」「帮我查下麦当劳有什么券」），它会自己决定调哪个工具、多步执行，再用平时的语气汇报结果。stdio 型服务由机器人自起进程（复用 ZCode 的安装，不重复装）；http 型直连同一实例。</div>'
 +'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:10px;padding-top:10px;border-top:1px dashed var(--line)">'
 +'<span class="k">工具索引上限（字符）</span>'
 +'<input id="mcp-docap" type="number" min="500" max="20000" step="500" value="'+(m.doc_cap||4000)+'" style="width:110px">'
 +'<button class="act ghost" style="margin:0;padding:4px 14px;font-size:12px" onclick="mcpDocapSave()">保存</button>'
 +'<span class="k" id="mcp-docap-msg" style="flex:1;min-width:260px">默认 4000。参考：每个服务约 20 个工具、占约 2000-2500 字符——2 个服务 ≈ 4000，4 个 ≈ 8000，8 个 ≈ 16000。调大=工具更全，但每条主人消息注入更多上下文（4000 字符约 2000 token）；超出上限的工具新启用服务优先展示。</span></div></div>'
 +'<div class="card"><div class="k" style="margin-bottom:8px"><b>来自 ZCode</b>（自动同步 ~/.zcode/cli/config.json，' + (zk.length?('共 '+zk.length+' 个——ZCode 新装的服务约 1 分钟内自动出现，无需重复安装；每个服务在此手动启用'):'未检测到') + '）</div>'
 +(zk.length?'<div style="display:grid;gap:6px">'+zk.map(row).join('')+'</div>'
   :'<div class="k" style="padding:10px;border:1px dashed var(--line);border-radius:8px;line-height:1.9">'
   +(m.zcode_installed
     ?('✅ 检测到已安装 ZCode，但里面还没有 MCP 服务。去 ZCode 添加：<b>设置 → MCP → 添加服务器</b>（命令行型 stdio / 网络型 http 或 sse 都支持）。<br>添加完回到本页刷新即可——<b>ZCode 里装好的服务机器人直接用，不用重复安装</b>；也不要求 ZCode 保持运行（机器人读的是它的配置文件）。')
     :('❌ 未检测到 ZCode。两条路任选：<br>① 安装 <b>ZCode</b>（智谱的 AI 编程助手）→ 在其 <b>设置 → MCP</b> 里添加服务 → 本页刷新即可共用（推荐：一次安装，ZCode 和机器人两边都能用）；<br>② 不装 ZCode 也行——直接在下方「自定义服务」添加 http 型 MCP 服务。'))
   +'</div>')
 +'<div class="k" style="margin-top:8px;color:var(--dim)">通用说明：机器人只读取 ZCode 的配置文件，<b>ZCode 关着也能用</b>；stdio 型服务由机器人自己拉起进程，http/sse 型直接连服务地址（服务本身要可达）。</div></div>'
 +'<div class="card"><div class="k" style="margin-bottom:8px;display:flex;gap:8px;align-items:center"><b>自定义服务</b>（http / sse / stdio 均可）'
 +'<span style="margin-left:auto"><button class="act" style="margin:0;padding:5px 14px" onclick="mcpAddDlg()">＋ 添加服务</button></span></div>'
 +(cu.length?'<div style="display:grid;gap:6px">'+cu.map(row).join('')+'</div>'
   :'<div class="k" style="padding:8px 2px">（还没有自定义服务——点右上「＋ 添加服务」，或直接启用上方 ZCode 已装的服务）</div>')
 +'<div class="k" style="margin-top:6px">stdio 型会在本机运行你填的命令（机器人按需拉起进程）——只添加来自信任来源的服务。</div></div>';
}
async function mcpToggleGlobal(on){
 if(on&&!await dlgConfirm({title:'启用 MCP 工具桥？',body:'开启后主人在 QQ 里的消息可触发已启用服务的工具调用（外部服务行为不可控，请只启用信任的服务）。每个服务默认关闭，还需单独启用。',okText:'启用'})){const el=document.getElementById('mcpon');if(el)el.checked=false;return}
 const r=await api('/api/mcp/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({global:true,on:!!on})}).catch(()=>({ok:false}));
 if(!r||r.ok===false){toast('保存失败',false);return}
 toast(on?'已启用总开关（还需启用具体服务）':'已关闭 MCP 工具桥');
 vMcp();
}
async function mcpToggleSrv(name,on){
 const r=await api('/api/mcp/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,on:!!on})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('操作失败：'+((r&&r.error)||''),false);vMcp();return}
 toast(on?('已启用「'+name+'」——下一条主人消息起生效（工具索引约 1 分钟内刷新）'):'已停用「'+name+'」');
 vMcp();
}
async function mcpDocapSave(){
 const v=parseInt((document.getElementById('mcp-docap').value||'').trim(),10);
 if(!v||v<500||v>20000){toast('上限需是 500-20000 的数字',false);return}
 const r=await api('/api/mcp/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({doc_cap:v})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('保存失败：'+((r&&r.error)||''),false);return}
 toast('已保存：工具索引上限 '+r.doc_cap+' 字符（约 1 分钟内生效）');
}
async function mcpTest(name){
 toast('连接测试中…（stdio 型需拉起进程，约几秒）');
 const r=await api('/api/mcp/test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name})}).catch(()=>({ok:false,error:'请求失败'}));
 _MCP_TEST[name]=r||{ok:false,error:'请求失败'};
 toast(r&&r.ok?('✓ 连接成功，'+r.count+' 个工具'):'✗ '+((r&&r.error)||''),!!(r&&r.ok));
 vMcp();
}
// ---- MCP 添加服务弹窗（表单⇄JSON 双页签；字段对齐 ZCode：超时/请求头/
//      协议版本/环境变量，JSON 直接粘贴 ZCode 格式兼容） ----
function mcpAddDlg(){
 const body='<div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-bottom:10px">'
  +'<input id="mcpd-name" placeholder="服务名（如 myapi）" style="width:170px">'
  +'<span class="k" style="margin-left:auto;display:flex;gap:4px">'
  +'<button class="act" style="margin:0;padding:4px 14px;font-size:12px" id="mcpd-tab-form">表单</button>'
  +'<button class="act ghost" style="margin:0;padding:4px 14px;font-size:12px" id="mcpd-tab-json">JSON</button></span></div>'
  +'<div id="mcpd-form">'
  +'<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">'
  +'<select id="mcpd-type" style="width:96px"><option value="http">http</option><option value="sse">sse</option><option value="stdio">stdio</option></select>'
  +'<select id="mcpd-proto" style="width:130px" title="协议版本"><option value="">协议：自动（推荐）</option><option value="2024-11-05">兼容旧版 2024-11-05</option><option value="2025-03-26">2025-03-26</option><option value="2025-06-18">v2 · 2025-06-18</option></select>'
  +'<input id="mcpd-timeout" placeholder="超时秒（默认60）" style="width:130px"></div>'
  +'<div id="mcpd-net">'
  +'<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">'
  +'<input id="mcpd-url" placeholder="http(s)://服务器/mcp 地址" style="flex:1;min-width:220px">'
  +'<input id="mcpd-token" placeholder="鉴权 Token（可选）" style="width:170px"></div>'
  +'<textarea id="mcpd-headers" rows="2" placeholder="请求头（可选，每行一条，如：&#10;X-Api-Key: abc123" style="width:100%;resize:vertical;margin-bottom:8px"></textarea></div>'
  +'<div id="mcpd-stdio" style="display:none">'
  +'<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">'
  +'<input id="mcpd-command" placeholder="可执行文件路径（如 C:\\tools\\mcp.exe）" style="flex:1;min-width:220px">'
  +'<input id="mcpd-args" placeholder="参数（空格分隔，引号包含空格路径）" style="flex:1;min-width:200px"></div>'
  +'<textarea id="mcpd-env" rows="2" placeholder="环境变量（可选，每行一条，如：&#10;API_KEY=xxx" style="width:100%;resize:vertical"></textarea></div>'
  +'<div class="k" style="margin-top:6px">stdio 会在本机运行你填的命令——只添加信任来源的服务。</div></div>'
  +'<div id="mcpd-json" style="display:none">'
  +'<textarea id="mcpd-spec" rows="8" placeholder=\'粘贴完整服务配置（ZCode 格式直接用）：&#10;{"type":"stdio","command":"npx","args":["-y","@modelcontextprotocol/server-memory"],"env":{},"timeout":30000}&#10;或 {"type":"http","url":"https://…/mcp","headers":{"Authorization":"Bearer …"}}\' style="width:100%;resize:vertical;font-family:monospace;font-size:12px"></textarea>'
  +'<div class="k" style="margin-top:4px">三种粘法都行：① 整段 Claude Desktop 配置 {"mcpServers":{"名":{…}}}（可一次多个，名称可留空用配置里的键名，中文键自动转安全名）；② 单个服务 {type,command,args,env} 或 {type,url,headers}；③ type 可省略（有 url 即 http）；streamable_http 自动按 http 处理；timeout 毫秒自动换算秒。</div></div>';
 const m=_dlgBuild('添加 MCP 服务',body,false,'添加');
 const g=id=>m.querySelector('#'+id);
 let mode='form';
 const tabF=g('mcpd-tab-form'),tabJ=g('mcpd-tab-json'),pF=g('mcpd-form'),pJ=g('mcpd-json');
 const setMode=v=>{mode=v;pF.style.display=v==='form'?'':'none';pJ.style.display=v==='json'?'':'none';
  tabF.className=v==='form'?'act':'act ghost';tabJ.className=v==='json'?'act':'act ghost'};
 tabF.onclick=()=>setMode('form');tabJ.onclick=()=>setMode('json');
 const typeSel=g('mcpd-type');
 typeSel.onchange=()=>{const st=(typeSel.value==='stdio');g('mcpd-net').style.display=st?'none':'';g('mcpd-stdio').style.display=st?'':'none'};
 // 手动接管按钮（不走 _dlgWire：它先关窗再回调，校验失败会把用户填的
 // 内容一起带走——本弹窗要校验通过才关）
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onkeydown=e=>{if(e.key==='Escape')close()};
 m.onclick=e=>{if(e.target===m)close()};
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  const name=(g('mcpd-name').value||'').trim();
  if(!name){toast('先填服务名',false);return}
  let payload={name:name};
  if(mode==='json'){
   try{payload.spec=JSON.parse(g('mcpd-spec').value)}
   catch(e){toast('JSON 解析失败：'+e.message,false);return}
   if(!payload.spec||typeof payload.spec!=='object'||Array.isArray(payload.spec)){toast('JSON 需要是一个对象',false);return}
   if(!payload.spec.type&&payload.spec.url)payload.spec.type='http';
  }else{
   const t=typeSel.value;payload.type=t;
   payload.timeout=(g('mcpd-timeout').value||'').trim();
   payload.protocol=g('mcpd-proto').value;
   if(t==='stdio'){
    payload.command=(g('mcpd-command').value||'').trim();
    payload.args=(g('mcpd-args').value||'').trim();
    payload.env_lines=g('mcpd-env').value;
    if(!payload.command){toast('可执行文件路径要填',false);return}
   }else{
    payload.url=(g('mcpd-url').value||'').trim();
    payload.token=(g('mcpd-token').value||'').trim();
    payload.headers_lines=g('mcpd-headers').value;
    if(!payload.url){toast('服务地址要填',false);return}
   }
  }
  const r=await api('/api/mcp/add-custom',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)}).catch(()=>({ok:false,error:'请求失败'}));
  if(!r||r.ok===false){toast('添加失败：'+((r&&r.error)||''),false);return}   // 失败不关窗，改完直接重按添加
  close();
  if(r.added&&r.added.length){
   toast('已添加 '+r.added.length+' 个：'+r.added.join('、')
    +((r.skipped&&r.skipped.length)?('（跳过：'+r.skipped.join('；')+'）'):'')
    +'——测试连接后启用');
  }else{
   toast('已添加「'+name+'」——测试连接后启用');
  }
  vMcp();
 };
 setTimeout(()=>{g('mcpd-name').focus()},30);
}
async function mcpDelCustom(name){
 if(!await dlgConfirm({title:'删除自定义服务「'+name+'」？',body:'仅删除本应用里的配置，不影响 ZCode 或服务本身。',okText:'删除'}))return;
 await api('/api/mcp/del-custom',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name})});
 toast('已删除「'+name+'」');
 vMcp();
}
async function vAbout(){
 const vi=await api('/api/app-info').catch(()=>({}));
 $('#view').innerHTML=head('关于本项目')+
 `<div class="card" style="text-align:center;padding:26px 18px">
   <div class="brand-mark" style="width:44px;height:44px;margin:0 auto 10px;display:flex;align-items:center;justify-content:center;border-radius:10px"><img src="/app-icon.png" alt="" draggable="false" onerror="this.style.display='none'"></div>
   <div style="font-size:18px;font-weight:600">ZCode QQ机器人</div>
   <div class="k" style="margin-top:6px">一只住在你电脑里、跑在 ZCode 体系上的 QQ 机器人：多人设聊天、长期记忆、表情包、看图生图、任务沙箱、设备操控、主动消息，样样都行。</div>
   <div class="k mono" style="margin-top:10px">版本 ${esc(vi.version||'—')} · Windows · Python 3</div>
  </div>
 <div class="card"><div class="k" style="margin-bottom:8px">项目信息</div>
  <div class="kv">
   <div><span class="k">GitHub 仓库</span><br><a href="https://github.com/Pigeon2333/zcode-qq-bot" target="_blank" style="word-break:break-all">github.com/Pigeon2333/zcode-qq-bot</a><div class="k">源码、文档与问题反馈都在这里（私有仓库，公开后可提交 Issue）</div></div>
   <div><span class="k">作者</span><br><b>从不咕咕的鸽纸</b><div class="k">QQ 3349525227 · 邮箱 <a href="mailto:ed@sodayo.net">ed@sodayo.net</a></div></div>
   <div><span class="k">B站主页</span><br><a href="https://space.bilibili.com/280664902" target="_blank">space.bilibili.com/280664902</a></div>
   <div><span class="k">GitHub 主页</span><br><a href="https://github.com/Pigeon2333" target="_blank">github.com/Pigeon2333</a></div>
  </div></div>
 <div class="card"><div class="k" style="margin-bottom:8px">贡献者</div>
  <div class="kv">
   <div><a href="https://github.com/3sss123" target="_blank"><b>3sss123</b></a></div>
  </div>
  <div class="k" style="margin-top:6px">也欢迎你通过 Pull Request 参与，你的名字会出现在这里。</div></div>
 <div class="card"><div class="k" style="margin-bottom:8px">更新</div>
  <div class="k">当前版本 <b>${esc(vi.version||'—')}</b> · 更新源 <span class="mono">${esc(vi.repo||'')}</span>${vi.frozen?'':' · <span style="color:var(--warn)">源码模式不支持自动安装（请 git pull）</span>'}</div>
  <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:8px">
   <button class="act ghost" style="margin:0" onclick="upCheck()">检查更新</button>
   <button class="act" style="margin:0" onclick="upInstall()">下载并安装更新（自动重启）</button>
  </div>
  <div id="upstat" class="k" style="margin-top:6px"></div>
  <div id="upnotes" class="k" style="margin-top:6px;white-space:pre-wrap"></div>
  <div style="margin-top:10px;padding-top:8px;border-top:1px solid var(--line)">
   <label class="master" style="margin-bottom:6px"><input type="checkbox" ${vi.update_check?'checked':''} onchange="upToggle(this.checked)">
    <span><b>启动时自动检查更新</b><div class="k" style="margin-top:3px">只检查并提示，不会自动安装（安装永远需要你点一下确认）</div></span></label>
   <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:8px">
    <span class="k" style="flex:none">更新源</span>
    <input id="uprepo" value="${esc(vi.repo||'')}" style="width:230px" placeholder="owner/name" onchange="upSaveRepo(this.value)">
    <span class="k" style="flex:none">私有库 Token（可选）</span>
    <input id="uptoken" type="password" placeholder="${vi.has_update_token?'已保存（留空不改）':'公开库留空'}" style="width:200px" onchange="upSaveToken(this.value)">
   </div>
   <div class="k">更新源就是你自己的 Release 仓库；私有仓库需要填一个只读 Token（fine-grained，Contents: Read），否则会 404。国内直连超过 30 秒仍很慢会自动换加速镜像，镜像内容必须通过 GitHub 的 SHA256 校验才会被采用。</div>
  </div></div>
 <div class="card"><div class="k">致谢</div>
  <div class="k" style="margin-top:6px">支持智谱 GLM、DeepSeek、Kimi 等多家模型，通过 NapCat（OneBot 11）连接 QQ；感谢所有测试群里陪她聊天、帮她变得更好的朋友们。</div></div>`;
 if(vi.cached_update&&vi.cached_update.ok)upShow(vi.cached_update);
}

async function upShow(info){
 const st=document.getElementById('upstat'),nt=document.getElementById('upnotes');
 if(!st)return;
 st.innerHTML='线上最新版本 <b>'+esc(info.latest||'—')+'</b> · '
  +(info.newer?'<span style="color:var(--warn)">有新版本可用</span>'
    :('线上没有更新的版本（当前 '+esc(info.current||'')+'）'))
  +(info.size?' · 安装包 '+(info.size/1048576).toFixed(1)+'MB':'');
 if(!nt)return;
 const pend=Array.isArray(info.pending)&&info.pending.length?info.pending
  :(info.notes?[{ver:info.latest,notes:info.notes}]:[]);
 // 轻量 Markdown：**加粗**、`代码`、行首"- "列表——release notes 常用
 function mdLite(t){
  let h=esc(t||'');
  h=h.replace(/`([^`]+)`/g,'<code style="background:var(--tint);padding:1px 5px;border-radius:4px">$1</code>');
  h=h.replace(/\*\*([^*]+)\*\*/g,'<b>$1</b>');
  h=h.replace(/^- /gm,'• ');
  return h;
 }
 nt.innerHTML=pend.length
  ?('更新内容（你错过的全部版本）：'+pend.map(p=>
     '<div style="margin-top:8px"><b>v'+esc(p.ver||'')+'</b>'+
     '<div style="white-space:pre-wrap">'+mdLite(p.notes||'')+'</div></div>').join(''))
  :'';}
async function upCheck(){
 const st=document.getElementById('upstat');
 if(st)st.textContent='正在检查…';
 const r=await api('/api/update/check').catch(()=>({ok:false,error:'请求失败'}));
 if(!r.ok){if(st)st.textContent='✗ '+(r.error||'检查失败');toast(r.error||'检查失败',false);return}
 upShow(r);
 toast(r.newer?('发现新版本 '+r.latest):('已是最新版本 '+r.current),true);
}
async function upPoll(){
 const s=await api('/api/update/status').catch(()=>null);
 const st=document.getElementById('upstat');
 if(s&&st){
  if(s.phase==='download')st.textContent='下载中 '+(s.pct||0)+'% · '+(s.msg||'');
  else if(s.phase==='stage')st.textContent='解压中…';
  else if(s.phase==='applying')st.textContent='安装完成，程序即将自动重启（本窗口会关闭，稍等几秒重开即可）';
  else if(s.phase==='error'){st.textContent='✗ '+(s.error||'更新失败');if(_upTimer){clearInterval(_upTimer);_upTimer=null}}
 }
}
async function upInstall(){
 const vi=await api('/api/app-info').catch(()=>({}));
 if(!vi.frozen){toast('源码模式不支持自动更新，请 git pull',false);return}
 if(!await dlgConfirm({title:'下载并安装更新',body:'将下载最新发布包并覆盖程序目录（不含数据目录 ~/.zcode-qq-bot，人设/记忆/Key/白名单都会保留），随后程序自动重启。安装期间机器人会短暂离线。继续？',okText:'下载并安装',danger:true}))return;
 const r=await api('/api/update/run',{method:'POST'}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r.ok){toast(r.error||'启动更新失败',false);return}
 toast('已开始下载更新…');
 if(_upTimer)clearInterval(_upTimer);
 _upTimer=setInterval(upPoll,1200);
 upPoll();
}
async function upToggle(on){
 await saveKV('/api/app-config',{update_check:on},on?'已开启启动时自动检查更新':'已关闭启动时自动检查更新');
}
async function upSaveRepo(v){
 const r=await api('/api/app-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({update_repo:String(v||'').trim()})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'保存失败',false);return}
 toast('更新源已保存');
}
async function upSaveToken(v){
 const t=String(v||'').trim();
 if(!t)return;
 const r=await api('/api/app-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({update_token:t})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'保存失败',false);return}
 const el=document.getElementById('uptoken');if(el){el.value='';el.placeholder='已保存（留空不改）'}
 toast('Token 已保存（仅存本机）');
}
async function S_autostartRegistry(){if(_autoReg===null){try{const r=await api('/api/autostart');_autoReg=!!r.enabled;}catch(e){_autoReg=false;}}return _autoReg}
async function saveEnv(id,key,port,msg){
 const v=$('#'+id).value.trim();
 await saveKV('/api/app-config',{[key]:port?+v:v},msg||(port?'端口已保存（重启各组件后生效）':null))}
async function saveAuto(on){const r=await api('/api/autostart',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enable:on})});_autoReg=on;toast(r.message||'已更新')}
let _cacheItems=[];
function cacheMB(b){return (b/1048576).toFixed(b>=1048576?1:2)+' MB'}
async function cacheReload(){
 const box=document.getElementById('cachelist');if(!box)return;
 box.innerHTML='<div class="k">统计中…</div>';
 const r=await api('/api/cache/stats').catch(()=>({ok:false}));
 if(r.ok===false){box.innerHTML='<div class="k">统计失败（稍后重试）</div>';return}
 _cacheItems=r.items||[];
 box.innerHTML=_cacheItems.map(it=>'<div style="display:flex;gap:8px;align-items:flex-start;margin:7px 0;padding:8px;border:1px solid var(--line);border-radius:8px">'
  +'<input type="checkbox" class="cacheck" data-k="'+esc(it.key)+'" checked style="margin-top:3px">'
  +'<div style="flex:1"><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b>'+esc(it.label)+'</b>'
  +'<span class="badge" style="background:var(--tint);color:var(--dim)">'+(it.size?cacheMB(it.size):'空')+'</span></div>'
  +'<div class="k" style="margin-top:3px">'+esc(it.desc)+'</div></div></div>').join('');
 const tot=document.getElementById('cachetotal');
 if(tot)tot.textContent='合计 '+cacheMB(_cacheItems.reduce((s,it)=>s+(it.size||0),0));
}
async function cacheClean(){
 const keys=[...document.querySelectorAll('.cacheck:checked')].map(x=>x.dataset.k);
 if(!keys.length){toast('先勾选要清理的缓存',false);return}
 const names=keys.map(k=>((_cacheItems.find(i=>i.key===k)||{}).label||k)).join('、');
 const sz=cacheMB(keys.reduce((s,k)=>s+(((_cacheItems.find(i=>i.key===k)||{}).size)||0),0));
 const ok=await dlgConfirm({title:'清理缓存（二次确认）',danger:true,okText:'确认清理',
  body:'将清理：<b>'+esc(names)+'</b>（约 '+sz+'）<br><br>· 文件移入<b>回收站</b>，删错可还原<br>· 各项后果见说明（如：组件安装包下次安装/修复时需重新下载；素材缓存下个节拍自动重拉，多花一点流量不花 token）<br>· 不影响人设、记忆、表情包、聊天导入库与任何个人数据<br><br>确定清理吗？'});
 if(!ok)return;
 const r=await api('/api/cache/clean',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({keys})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'清理失败',false);return}
 toast('已清理 '+cacheMB(r.freed||0)+'（进回收站，可还原）');
 cacheReload();
}
async function savePowerOn(on){await saveKV('/api/app-config',{auto_power_on:on},on?'已开启：打开应用即自动启动机器人（已生效）':'已关闭：需在「状态」页手动启动（已生效）')}
async function saveCloseAction(v){await saveKV('/api/app-config',{close_action:v},'关闭行为已保存（已生效）')}
const _MODE_NAME={standard:'标准',keyword:'关键词',chat:'闲聊'};
function pickMode(v){api('/api/reply-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({reply_mode:v})}).then(()=>{toast('已切换到'+_MODE_NAME[v]+'模式（已生效）');load()})}
async function saveKw(){const kw=$('#kwedit').value.split(/[,，]/).map(x=>x.trim()).filter(Boolean);await saveKV('/api/reply-config',{keywords:kw},'关键词已生效（共 '+kw.length+' 个）')}
async function saveProb(){await saveKV('/api/reply-config',{chat_probability:(parseInt($('#pslide').value)||0)/100},'插话概率已生效：'+$('#pslide').value+'%')}
async function saveIntv(){await saveKV('/api/reply-config',{chat_min_interval_sec:parseInt($('#mintv').value)||0},'最小间隔已生效：'+($('#mintv').value||0)+' 秒')}
async function saveCk(key,on,name){await saveKV('/api/reply-config',{[key]:on},name+(on?'已开启':'已关闭')+'（已生效）')}
async function saveVision(on){await saveKV('/api/reply-config',{vision_enabled:on},on?'看图模式已开启（已生效）':'看图模式已关闭（已生效）')}
function visionModePick(v){
 const names={all:'跟普通消息一样',all_prob:'按概率看图',ask:'要回的时候才看图'};
 saveKVLoad('/api/reply-config',{vision_mode:v},'看图范围：'+(names[v]||v)+'（即时生效）');
 const el=document.getElementById('vision-prob-row');
 if(el)el.classList.toggle('dimmed',v!=='all_prob');
}
async function saveWebSearch(on){await saveKV('/api/reply-config',{web_search_enabled:on},on?'联网搜索已开启（下一轮回复起生效）':'联网搜索已关闭（已生效）')}
async function saveAbuseGuard(on){await saveKV('/api/reply-config',{abuse_guard_enabled:on},on?'防滥用防护已开启（已生效）':'防滥用防护已关闭（已生效，仅建议调试时关闭）')}
const _FEAT_NAME={task_bridge_enabled:'任务沙箱',remote_control_enabled:'私聊遥控',draw_enabled:'AI 生图',daily_review_enabled:'夜间自动复盘'};
async function saveFeature(key,on){await saveKVLoad('/api/reply-config',{[key]:on},(_FEAT_NAME[key]||key)+(on?'已开启':'已关闭')+'（已生效）')}
async function saveEcon(key,val){await saveKV('/api/reply-config',{[key]:val},{econ_enabled:'高峰降耗总开关',econ_manual:'开启方式',econ_days:'生效日'}[key]+'已更新（已生效）')}
async function saveEconDays(){const days=[...document.querySelectorAll('.ecday')].filter(x=>x.checked).map(x=>+x.dataset.d);await saveEcon('econ_days',days)}
async function saveEconTime(key,val){if(!val)return;const r=await saveKV('/api/reply-config',{[key]:val},'时段已更新（已生效）');if(r.ok!==false)load()}
async function savePro(key,val){await saveKV('/api/reply-config',{[key]:val},{proactive_groups_enabled:'群主动发消息',proactive_private_enabled:'私聊主动发消息'}[key]+'已更新（已生效）')}
function proCard(kind){
 const iv=Math.round((rvState['proactive_'+kind+'_min_interval_sec']??1800)/60);
 const prob=Math.round((rvState['proactive_'+kind+'_probability']??0.1)*100);
 const sOn=!!(rvState['proactive_'+kind+'_silent_start']||rvState['proactive_'+kind+'_silent_end']);
 return `<div style="display:flex;gap:14px;margin-top:10px;flex-wrap:wrap;align-items:center">
  <label>周期：每 <input type="number" min="5" max="1440" value="${iv}" style="width:60px" onchange="saveProNum('${kind}_min_interval_sec',(parseInt(this.value)||30)*60,'分钟')"> 分钟一个窗口（5–1440 分钟）</label>
  <label>命中概率（每窗口掷一次）<input type="range" min="0" max="100" value="${prob}" style="width:150px" oninput="this.nextElementSibling.textContent=this.value+'%'" onchange="saveProNum('${kind}_probability',(parseInt(this.value)||0)/100,'概率')"> <b>${prob}%</b></label>
  <label><input type="checkbox" ${sOn?'checked':''} onchange="toggleProSilent('${kind}',this.checked)"> 禁用时段</label>
  ${sOn?`<label><input type="time" value="${esc(rvState['proactive_'+kind+'_silent_start']||'22:00')}" onchange="saveProTime('${kind}_silent_start',this.value)"> – <input type="time" value="${esc(rvState['proactive_'+kind+'_silent_end']||'08:00')}" onchange="saveProTime('${kind}_silent_end',this.value)">（此段内不主动发消息，支持跨午夜）</label>`:''}
 </div><div class="k" style="margin-top:4px">每个窗口只掷一次骰子：命中就发，未中也算这个窗口已过、下个窗口再掷。平均节奏 ≈ 周期 ÷ 概率（如 60 分钟 50% ≈ 平均 2 小时一条）。</div>`}
let rvState={}
async function saveProNum(field,val,what){await saveKVLoad('/api/reply-config',{['proactive_'+field]:val},'主动'+what+'已更新（已生效）')}
async function saveProTime(field,val){if(!val)return;const r=await saveKV('/api/reply-config',{['proactive_'+field]:val},'禁用时段已更新（已生效）');if(r.ok!==false)load()}
async function toggleProSilent(kind,on){
 if(on){await saveKV('/api/reply-config',{['proactive_'+kind+'_silent_start']:'22:00',['proactive_'+kind+'_silent_end']:'08:00'},'禁用时段已开启（默认 22:00–08:00，可修改）')}
 else{await saveKV('/api/reply-config',{['proactive_'+kind+'_silent_start']:'',['proactive_'+kind+'_silent_end']:''},'禁用时段已关闭（全天可发）')}
 load()}
async function rowGmPro(sel){
 const gid=sel.closest('.gm-wrap').querySelector('input.gin').value.trim();
 if(!/^\d{5,12}$/.test(gid)){toast('群号无效：先修正行内群号',false);sel.value='';return}
 const v=sel.value;
 const ov=v==='on'?{proactive:true}:(v==='off'?{proactive:false}:{proactive:null});
 const name=v==='on'?'开启主动发消息':(v==='off'?'关闭主动发消息':'主动发消息跟随全局');
 const r=await saveKV('/api/group-modes',{chat_id:gid,override:ov},'群 '+gid+'：'+name+'（已生效）');
 if(r.ok!==false)load();
}
async function saveGmProNum(gid,f,val){
 if(!/^\d{5,12}$/.test(gid)){toast('群号无效',false);return}
 const r=await saveKV('/api/group-modes',{chat_id:gid,override:{[f]:val}},'该群主动设置已生效');
 if(r.ok!==false)_gmModes[gid]=Object.assign({},_gmModes[gid],{[f]:val});
}
async function saveLimit(key,val){await saveKVLoad('/api/reply-config',{[key]:val},{token_limit_enabled:'token 限额'}[key]+'已更新（已生效）')}
async function saveLimitHours(){const v=parseInt($('#tlhours').value)||1;await saveKVLoad('/api/reply-config',{token_limit_hours:Math.max(1,Math.min(24,v))},'限额窗口已更新（已生效）')}
async function saveLimitMax(){const v=parseInt($('#tlmax').value)||0;await saveKVLoad('/api/reply-config',{token_limit_max:Math.max(1000,v)},'限额上限已更新（已生效）')}
function renderLimitUsage(u){
 const b=document.getElementById('tlimit-badge'),el=document.getElementById('tlimit-usage');if(!el)return;
 el.textContent=u.enabled?('本窗口已用 '+u.used.toLocaleString()+' / '+u.cap.toLocaleString()+' tokens（'+(u.cap?Math.min(100,Math.round(u.used/u.cap*100)):0)+'%）'):'';
 if(b)b.outerHTML=u.hold?'<span id="tlimit-badge" class="badge" style="background:var(--err);color:#fff">已达上限 · 已停响应</span>'
  :'<span id="tlimit-badge" class="badge" style="background:var(--tint);color:var(--dim)">'+(u.enabled?'限额中':'未启用')+'</span>';
}
async function addKey(){
 const label=$('#nklabel').value.trim(),key=$('#nkval').value.trim();
 const provider=$('#nkprov')?$('#nkprov').value:'zhipu';
 const base_url=$('#nkbase')?$('#nkbase').value.trim():'';
 if(!key){toast('请先粘贴 API Key',false);return}
 if(provider==='custom'&&!base_url){toast('自定义供应商需填 Base URL',false);return}
 const r=await saveKV('/api/keys/add',{label,key,provider,base_url},'Key 已添加（第一个自动成为主 Key）');
 if(r.ok!==false){load()}}
async function setKeyProvider(id,prov){
 let base_url='';
 if(prov==='custom'){
  base_url=await dlgPrompt({title:'自定义供应商',body:'填写 OpenAI 兼容 Base URL（http/https，禁止内网地址）：',placeholder:'https://api.xxx.com/v1',okText:'保存'});
  if(!base_url){load();return}}
 else if(prov==='anthropic'){
  // Anthropic（WP-27a）：接口地址选填——填了走中转 / 自建反代，留空用官方地址。
  // 点「取消」才是放弃修改（dlgPrompt 取消回 null、留空点确认回空串）
  base_url=await dlgPrompt({title:'Anthropic 接口地址',body:'可填中转或自建反代地址（http/https，禁止内网地址）；留空用官方地址：',placeholder:'留空用官方地址',okText:'保存'});
  if(base_url===null){load();return}}
 const r=await saveKV('/api/keys/rename',{id,provider:prov,base_url},'该 Key 供应商已改为 '+(prov==='zhipu'?'智谱':(prov==='deepseek'?'DeepSeek':(prov==='anthropic'?'Anthropic':'自定义'))));
 if(r.ok!==false)load()}
async function delKey(id){
 if(!await dlgConfirm({title:'删除 Key',body:'删除该 Key？模型链中引用它的条目将被自动跳过（可随时重新添加并绑定）。',okText:'删除',danger:true}))return;
 const r=await saveKV('/api/keys/del',{id},'Key 已删除');
 if(r.ok!==false)load()}
async function renameKey(id,el){
 const r=await saveKV('/api/keys/rename',{id,label:el.value.trim()},'备注已更新');
 if(r.ok===false)load()}
async function setPrimary(id){
 const r=await saveKV('/api/keys/primary',{id},'主 Key 已切换（生图/搜索/未指定条目即用新主 Key）');
 if(r.ok!==false)load()}
let _memPage=0,_profPage=0;
let _memQ={id:'',text:''},_profQ={qq:'',text:''};
const _PAGE=20;
const _SYN=[['外遇','出轨','婚外情','不忠','偷情'],['黄仁勋','老黄','英伟达'],['显卡','gpu'],['女朋友','女友','对象'],['男朋友','男友'],['结婚','已婚','婚礼'],['离婚'],['生日'],['工作','上班','打工'],['大学','上学','学校'],['游戏','打游戏','开黑'],['老板','上司'],['美食','好吃','吃的'],['猫','猫咪','喵'],['狗','狗狗','汪'],['失眠','睡不着','熬夜'],['感冒','生病'],['加班'],['放假','假期','休假'],['视频','bv号','b站'],['直播'],['演唱会','live'],['外卖','饿了么','美团'],['奶茶','咖啡','喝茶'],['原神','深渊','原批'],['明日方舟','舟游','刀客塔'],['东方','车万'],['碧蓝档案','ba','sensei'],['崩坏','星穹铁道','米哈游']];
function _fuzzyHit(needle,hay){
 // 三档模糊：①子串 ②短词(≤4字)同义词组扩散（"外遇"命中"婚外情"）
 // ③长词 2-gram 覆盖≥0.6（允许个别字错序/间隔）。多词空格分隔=每词都中。
 // 长句不做同义词扩散（"打游戏的约定"含"游戏"不该命中任何含"游戏"的记忆）。
 needle=String(needle||'').trim().toLowerCase();
 hay=String(hay||'').toLowerCase();
 if(!needle)return true;
 if(hay.includes(needle))return true;
 const words=needle.split(/[\s,，、;；]+/).filter(Boolean);
 const wordHit=(w)=>{
  if(hay.includes(w))return true;
  if(w.length<=4){
   for(const g of _SYN){
    if(g.some(x=>x===w||x.includes(w))&&g.some(x=>hay.includes(x)))return true;
   }
  }
  if(w.length>=3){let hit=0,tot=0;for(let i=0;i<w.length-1;i++){tot++;if(hay.includes(w.slice(i,i+2)))hit++;}if(hit/tot>=0.6)return true;}
  return false;
 };
 return words.every(wordHit);
}
function _memFilter(items){
 const q=_memQ;
 return items.filter(r=>(!q.id||String(r.id).includes(q.id.trim()))&&_fuzzyHit(q.text,r.text));
}
function _profFilter(items){
 const q=_profQ;
 return items.filter(p=>(!q.qq||String(p.qq).includes(q.qq.trim()))&&_fuzzyHit(q.text,(p.note||'')+' '+(p.name||'')+' '+(p.groups||[]).join(' ')));
}
async function vMemory(){
 const [d,mp]=await Promise.all([api('/api/memory'),api('/api/member-profiles').catch(()=>({members:[]}))]);
 window._memData=d.items||[];window._profData=mp.members||[];
 const memAll=_memFilter(window._memData);
 const total=memAll.length;
 const paged=memAll.slice(_memPage*_PAGE,(_memPage+1)*_PAGE);
 const rows=paged.map(r=>`<tr><td class="mono">${esc(r.time)}</td><td>${r.scope==='group'?'群':'人'}</td><td class="mono">${esc(String(r.id))}</td><td class="k">${esc(r.kind||'')}</td><td class="k">${esc(r.src||'')}</td><td>${esc(r.text)}</td>
  <td><button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="editMemo(${r.idx})">编辑</button>
  <button class="act ghost danger" style="margin:0;padding:3px 10px;font-size:12px" onclick="delMemo(${r.idx})">删除</button></td></tr>`).join('');
 const profAll=_profFilter(window._profData);
 const ptotal=profAll.length;
 const ppaged=profAll.slice(_profPage*_PAGE,(_profPage+1)*_PAGE);
 const profs=ppaged.map(p=>`<tr><td>${esc(p.name||'<i>未命名</i>')}</td><td class="mono">${esc(p.qq)}</td><td>${esc(p.note)}</td>
  <td class="k" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc((p.groups||[]).join('、'))}">${esc((p.groups||[]).join('、'))||'—'}</td>
  <td><button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="editProfile('${esc(p.qq)}')">编辑</button>
  <button class="act ghost danger" style="margin:0;padding:3px 10px;font-size:12px" onclick="delProfile('${esc(p.qq)}')">删除</button></td></tr>`).join('');
 const pgn=(cur,ttl,fn)=>'<div style="display:flex;gap:6px;align-items:center;margin-top:10px">'+
  '<button class="act ghost" style="margin:0;padding:4px 12px;font-size:12px" '+(cur>0?'':'disabled ')+'onclick="'+fn+'(-1)">上一页</button>'+
  '<span class="k">第 '+(ttl?cur+1:0)+' / '+Math.max(1,Math.ceil(ttl/_PAGE))+' 页 · 共 '+ttl+' 条</span>'+
  '<button class="act ghost" style="margin:0;padding:4px 12px;font-size:12px" '+((cur+1)*_PAGE<ttl?'':'disabled ')+'onclick="'+fn+'(1)">下一页</button></div>';
 const srchBox=(kind,labelQ,labelId,oninput)=>'<div style="display:flex;gap:8px;margin:8px 0;flex-wrap:wrap;align-items:center">'+
  '<input placeholder="'+labelQ+'" style="flex:1;min-width:160px" value="'+esc(kind==='mem'?_memQ.text:_profQ.text)+'" oninput="'+oninput+'(\'text\',this.value)">'+
  '<input placeholder="'+labelId+'" style="width:130px" value="'+esc(kind==='mem'?_memQ.id:_profQ.qq)+'" oninput="'+oninput+'(\'id\',this.value)">'+
  '<span class="k">输入即筛；内容支持模糊（多词空格分隔=都含；中文两字邻对覆盖≥50%算命中）</span></div>';
 $('#view').innerHTML=head('长期记忆流水（自治大脑自动写入；改动即时生效，机器人下一轮对话即用新记忆）')+saveHint('每条记忆可单独编辑/删除（删除需确认）；也可手动新增一条（选择群或联系人）。')+
 `<div class="card">
 ${srchBox('mem','搜索记忆内容（模糊）','群号/人QQ','memQSet')}
 <table class="memtbl"><tr><th>时间</th><th>类型</th><th>对象</th><th>类别</th><th>来源</th><th>内容</th><th>操作</th></tr>${rows||'<tr><td colspan=7 class="k">空</td></tr>'}</table>
 ${pgn(_memPage,total,'memPage')}
 <div style="display:flex;gap:8px;margin-top:10px"><button class="act" onclick="addMemo()">手动新增一条记忆</button>
 <button class="act ghost danger" onclick="clearMem()">清空全部记忆流水</button></div></div>
 <div class="card" style="margin-top:14px"><div class="k" style="margin-bottom:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">群成员画像<span class="badge" style="background:var(--tint);color:var(--dim)">每日复盘自动更新</span><span class="k">开关在「插件 → 群成员画像」</span></div>
 <div class="k" style="margin-bottom:8px">机器人对每个熟人的长期了解（身份、兴趣、相处注意事项），聊天时自动带上「记得你」的感觉。数据只存本机，本页可随时查看/编辑/删除。</div>
 ${srchBox('prof','搜索画像/昵称/群（模糊）','QQ号','profQSet')}
 <table class="proftbl"><tr><th>昵称</th><th>QQ</th><th>画像</th><th>常驻群</th><th>操作</th></tr>${profs||'<tr><td colspan=5 class="k">暂无画像（夜间复盘会自动为活跃成员生成）</td></tr>'}</table>
 ${pgn(_profPage,ptotal,'profPage')}
 <div style="display:flex;gap:8px"><button class="act" onclick="editProfile('')">手动新增画像</button></div></div>`;
}
function memQSet(k,v){_memQ[k]=v;_memPage=0;vMemory()}
function profQSet(k,v){_profQ[k]=v;_profPage=0;vMemory()}
function memPage(d){_memPage=Math.max(0,_memPage+d);load()}
function profPage(d){_profPage=Math.max(0,_profPage+d);load()}
async function editProfile(qq){
 let cur={name:'',note:''};
 if(qq){const r=await api('/api/member-profiles').catch(()=>({members:[]}));cur=(r.members||[]).find(x=>x.qq===String(qq))||cur;}
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog"><h3>'+(qq?'编辑群成员画像':'新增群成员画像')+'</h3>'
  +'<div class="dlg-body">画像会注入机器人的上下文：写身份特征、兴趣、称呼习惯、相处注意事项，第三人称，300 字以内。</div>'
  +'<div style="display:flex;gap:8px;margin-top:12px;align-items:center">'
  +'<input class="p-qq" value="'+esc(String(qq||''))+'" placeholder="QQ号" style="width:130px" '+(qq?'disabled':'')+'>'
  +'<input class="p-name" value="'+esc(cur.name||'')+'" placeholder="昵称" style="width:150px">'
  +'</div><textarea class="p-note" rows="4" style="width:100%;margin-top:10px;resize:vertical" maxlength="300" placeholder="如：大学生，常问编程问题，喜欢被叫明哥；给他讲东西要有耐心">'+esc(cur.note||'')+'</textarea>'
  +'<div class="dlg-btns"><button class="act ghost">取消</button><button class="act">保存</button></div></div>';
 document.body.appendChild(m);
 const qi=m.querySelector('.p-qq'),ni=m.querySelector('.p-name'),ta=m.querySelector('.p-note');
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  if(!/^\\d{5,12}$/.test(qi.value.trim())||!ta.value.trim()){toast('QQ 需为 5-12 位数字，画像不能为空',false);return}
  close();
  const r=await saveKV('/api/member-profiles/save',{qq:qi.value.trim(),name:ni.value.trim(),note:ta.value.trim()},'画像已保存（即时生效）');
  if(r.ok!==false)load()};
 m.onclick=e=>{if(e.target===m)close()};
 m.onkeydown=e=>{if(e.key==='Escape')close()};
 setTimeout(()=>{(qq?ta:qi).focus()},30)}
async function delProfile(qq){
 if(!await dlgConfirm({title:'删除画像',body:'删除这位成员的画像？机器人将不再记得对他的了解（夜间复盘如他继续活跃可能会重新生成）。',okText:'删除',danger:true}))return;
 const r=await saveKV('/api/member-profiles/del',{qq:String(qq)},'画像已删除');
 if(r.ok!==false)load()}
async function biliInit(){
 try{
  const s=await api('/api/bili/status');
  const ub=document.getElementById('biliuid'),lb=document.getElementById('bililogin');
  if(!lb)return;
  ub.innerHTML=s.uid?'<span class="badge b-ok">B 站已登录 UID '+esc(String(s.uid))+'</span> <button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="biliLogout()">退出登录</button>':'<span class="badge" style="background:var(--tint);color:var(--dim)">未登录</span>';
  lb.innerHTML=s.uid?'':'<button class="act" onclick="biliScan()">扫码登录 B 站</button>';
 }catch(e){}}
async function biliLogout(){
 if(!await dlgConfirm({title:'退出 B 站',body:'清除本机保存的 B 站登录凭证？机器人将停止刷视频（开关保留）。',okText:'退出',danger:true}))return;
 await api('/api/bili/logout',{method:'POST'});toast('已退出');load()}
async function biliScan(){
 const r=await api('/api/bili/login-start',{method:'POST'}).catch(e=>({ok:false,error:e}));
 if(r.ok===false){toast(r.error||'发起登录失败',false);return}
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog"><h3>扫码登录 B 站</h3><div class="dlg-body">'
  +(r.qr_png?'<img src="/api/bili/qr?t='+Date.now()+'&tk='+encodeURIComponent(UI_TOKEN)+'" style="width:220px;height:220px">':'二维码生成失败，把下面的链接复制到手机 B 站 App 打开：')
  +'<div class="k mono" style="word-break:break-all;margin-top:8px;font-size:12px">'+esc(r.url)+'</div>'
  +'<div class="k" style="margin-top:8px">用<b>机器人自己的 B 站账号</b>的手机 App 扫码并确认。</div>'
  +'<div id="bilirr" class="k" style="margin-top:6px">等待扫码…</div></div>'
  +'<div class="dlg-btns"><button class="act ghost">关闭</button></div></div>';
 document.body.appendChild(m);
 const close=()=>{clearInterval(timer);m.remove()};
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onclick=e=>{if(e.target===m)close()};
 const timer=setInterval(async()=>{
  try{
   const p=await api('/api/bili/login-poll',{method:'POST',body:JSON.stringify({key:r.key})});
   const el=m.querySelector('#bilirr');
   if(p.state==='ok'){el.textContent='登录成功！UID '+p.uid;clearInterval(timer);setTimeout(()=>{close();load()},800)}
   else if(p.state==='scanned')el.textContent='已扫码，请在手机上确认…';
   else if(p.state==='expired'){el.textContent='二维码已过期，请关闭重试';clearInterval(timer)}
  }catch(e){}
 },2000)}
let _plTab='mine',_plCat='',_mktCat='';
function plCatBar(cats,cur,fn){
 return '<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px" id="plcats">'+
  [''].concat(cats).map(c=>'<button class="act '+(c===cur?'':'ghost')+'" style="margin:0;padding:4px 14px;font-size:12.5px" onclick="'+fn+'(\''+esc(c)+'\')">'+esc(c||'全部')+'</button>').join('')+'</div>';
}
// 解压上限输入框的取值：空/非数字回落默认值，合法范围内钳制（0＝不限，
// 不能用 parseInt||默认 的老写法——那会把合法的 0 顶成默认值）
function plUnzipNum(el,def,lo,hi){const v=parseInt(el.value);return isNaN(v)?def:Math.max(lo,Math.min(hi,v))}
async function vPlugins(){
 if(_plTab==='market'){await vMarket();return}
 const [r,mk,psb,cfg]=await Promise.all([
  pwApi('/api/plugins',{plugins:[]}),
  pwApi('/api/plugins/market',{ok:false}),
  // 插件沙箱状态（WP-16 D3）：与拉列表并行；agent 答不上来时页面按
  // 「未知/主进程运行」兜底显示，不弹错、不影响列表其余部分
  pwApi('/api/plugins/sandbox',{ok:false}),
  pwApi('/api/app-config',{})]);
 const sbOn=true;
 // 总开关显示值取管理台自己的应用配置（agent 不在也能显示真实状态）
 const psbOk=!!(psb&&psb.ok);
 const masterOn=psbMasterOn(cfg?cfg.plugin_sandbox_enabled:undefined);
 const psbHost=(psbOk&&{ready:'运行中',off:'未运行',stopped:'未运行',starting:'启动中',backoff:'重启中',gave_up:'已停用：反复崩溃'}[psb.state])||'未知';
 const psbHostCls=psbOk&&psb.state==='ready'?'b-ok':(psbOk&&psb.state==='gave_up'?'b-bad':'');
 // 状态标（WP-17 B）：实现在顶层 psbBadgeHtml（插件专属页的权限块复用同一份）
 function psbBadge(p){return psbBadgeHtml(p,psb,psbOk,masterOn)}
 // 权限块（WP-19）：列表这次拉到的沙箱状态与总开关存一份，插件专属页的权限块
 // 直接复用；深链进专属页没有缓存时才由 plPage 自己拉
 window._psbCache={psb:psb,psbOk:psbOk,masterOn:masterOn,at:Date.now()};
 const all=r.plugins||[];
 const mkt={};((mk&&mk.plugins)||[]).forEach(p=>{mkt[p.name]=p});
 window._mktMap=mkt;
 const costs=await plCosts();
 const totalPct=costs.reduce((s,c)=>s+c.pct,0);
 const costByName={};costs.forEach(c=>{costByName[c.name]=c.pct});
 const cats=[...new Set(all.map(p=>p.category||'其他'))].sort();
 const shown=all.filter(p=>!_plCat||p.category===_plCat);
 // 语义化版本比较：市场版本必须【大于】已装版本才提示更新——
 // 只判「不同」会把降级当更新（实测：装了 1.2.4 后市场清单还是 1.2.3，
 // 显示「更新到 v1.2.3」点了真回退）
 function verGt(a,b){
  const pa=String(a||'').split('.'),pb=String(b||'').split('.');
  for(let i=0;i<Math.max(pa.length,pb.length);i++){
   const x=parseInt(pa[i]||'0')||0,y=parseInt(pb[i]||'0')||0;
   if(x!==y)return x>y;
  }
  return false;
 }
 // 待更新判定（WP-17 D）：单个卡片的「更新」按钮与「更新全部待更新插件」
 // 共用这一份 isUpd，不写第二份
 const isUpd=p=>{const m=mkt[p.name];return !!(m&&m.version&&p.version&&verGt(m.version,p.version))};
 const rows=shown.map(p=>{
  const on=!!p.enabled;
  const m=mkt[p.name];
  const st='<label style="display:flex;gap:6px;align-items:center;flex:none"><input type="checkbox" '+(on?'checked':'')+' onchange="plToggle(\''+esc(p.name)+'\',this.checked)"> '+(on?'已启用':'已停用')+'</label>';
  const setBtn=(p.page||p.settings&&p.settings.length)?'<button class="act" style="margin:0;padding:5px 16px;font-size:12.5px" onclick="plPage(\''+esc(p.name)+'\')">⚙ 设置</button>':'';
  const uninstall=p.builtin?'':'<button class="act ghost danger" style="margin:0;padding:5px 12px;font-size:12px" onclick="plUninstall(\''+esc(p.name)+'\')">卸载</button>';
  const updbtn=isUpd(p)?'<button class="act" style="margin:0;padding:5px 12px;font-size:12px" onclick="mktInstall(\''+esc(p.name)+'\',true)">⬆ 更新到 v'+esc(m.version)+'</button>':'';
  return '<div class="card" style="margin-bottom:12px;cursor:pointer" onclick="if(!event.target.closest(\'button,label,input\'))plPage(\''+esc(p.name)+'\')"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b style="font-size:14px">'+esc(p.title||p.name)+'</b>'+psbBadge(p)+(p.version?'<span class="badge" style="background:var(--tint);color:var(--dim)">v'+esc(p.version)+'</span>':'')+'<span class="badge" style="background:var(--tint);color:var(--dim)">'+esc(p.category||'其他')+'</span>'+(p.builtin?'<span class="badge" style="background:var(--tint);color:var(--dim)">内置</span>':'<span class="badge" style="background:var(--tint);color:var(--dim)">已安装</span>')+(costByName[p.name]?plCostBadge(costByName[p.name]):'')+'<span style="margin-left:auto;display:flex;gap:8px;align-items:center">'+updbtn+setBtn+uninstall+st+'</span></div>'+
   '<div class="k" style="margin-top:6px">'+esc(p.description||'')+'</div>'+
   '<div class="k" style="margin-top:6px;opacity:.7">点「⚙ 设置」或本卡片进入该插件的专属设置页 →</div></div>';
 }).join('');
 // 一键更新（WP-17 D）：N 与卡片上的「更新」按钮同一份 isUpd 算出，0 时不出按钮
 const updNames=all.filter(isUpd).map(p=>p.name);
 window._plUpdAll=updNames;
 $('#view').innerHTML=head('插件（可按需启停的功能模块）')+saveHint('启停即时生效；每个插件的全部设置在其专属设置页里（点卡片或 ⚙ 设置进入）。')
 +((window.__pj_voice_reply||'')!==''?'':'')
 +('<div class="card" style="border-color:#f0c36d;background:#fffcf0"><div class="k"><b>📢 语音回复功能已内置</b>——0.5.0 起搬到侧边栏「<a href="#" onclick="goTab(\'voice\');return false">语音消息</a>」页（新增免费本地引擎 GPT-SoVITS）。</div>'
 +'<div class="k" style="margin-top:4px">已装过该插件的会在升级时自动停用（配置共用，「语音消息」页里所有设置原样生效），可在下方直接卸载残留文件。</div></div>')+
 '<div style="display:flex;gap:8px;margin-bottom:14px"><button class="act" style="margin:0" onclick="plTab(\'mine\')">我的插件</button><button class="act ghost" style="margin:0" onclick="plTab(\'market\')">🌐 插件市场</button><span style="flex:1"></span>'+(updNames.length?'<button class="act" id="plupdall" style="margin:0" onclick="plUpdateAll()">⬆ 更新全部待更新插件（'+updNames.length+'）</button>':'')+'<button class="act ghost" style="margin:0" onclick="plInstall()">从 zip 安装…</button></div>'+
 '<div id="plnote" class="k" style="display:none;margin:-6px 0 12px;color:#b25e09"></div>'+
 '<div class="card" style="margin-bottom:12px"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><label class="master" style="margin:0"><input type="checkbox" '+(masterOn?'checked':'')+' onchange="psbMaster(this)"><b>插件沙箱（进程隔离）</b></label><span class="badge'+(psbHostCls?' '+psbHostCls:'')+'"'+(psbHostCls?'':' style="background:var(--tint);color:var(--dim)"')+' title="插件宿主进程当前状态">'+esc(psbHost)+'</span></div><div class="k" style="margin-top:4px">开了之后，清单里声明支持隔离的插件会在独立进程里运行：插件卡死或崩溃不会拖住回复，它能用的能力按它声明的权限放行。关掉＝所有插件都和以前一样在主进程里运行。</div><div class="k" style="margin-top:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="k" style="flex:none">插件包解压上限（安装/更新/预览共用；防压缩炸弹包撑爆磁盘）：</span><span class="k" style="flex:none">解压后总大小</span><input type="number" min="0" max="4096" style="width:90px" value="'+(cfg&&cfg.plugin_unzip_max_mb!=null?cfg.plugin_unzip_max_mb:64)+'" onchange="saveKVLoad(\'/api/app-config\',{plugin_unzip_max_mb:plUnzipNum(this,64,0,4096)},\'解压大小上限已保存（0＝不限，即时生效）\')"><span class="k">MB（0＝不限）</span><span class="k" style="flex:none">条目数</span><input type="number" min="0" max="100000" style="width:90px" value="'+(cfg&&cfg.plugin_unzip_max_files!=null?cfg.plugin_unzip_max_files:2000)+'" onchange="saveKVLoad(\'/api/app-config\',{plugin_unzip_max_files:plUnzipNum(this,2000,0,100000)},\'解压条目上限已保存（0＝不限，即时生效）\')"><span class="k">个（0＝不限）</span></div></div>'+
 '<div class="k" style="margin:-4px 0 12px">每个插件要用的权限在它自己的设置页里（点卡片或 ⚙ 设置进入）</div>'+
 (cats.length>1?plCatBar(cats,_plCat,'plCatSel'):'')+
 (totalPct>0?'<div class="card" style="margin-bottom:12px"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b>消耗总览</b>'+plCostBadge(totalPct)+'<span class="k">按启用插件各自声明的估算口径汇总；点开插件卡片可看单项明细与口径说明</span></div></div>':'')+
 (shown.length?'<div style="margin-top:4px">'+rows+'</div>':'<div class="card">该分类暂无插件</div>');
}
function plCatSel(c){_plCat=c;load()}
function plTab(t){_plTab=t;load()}
/* 插件消耗预估（可选声明）：对启用的插件并发调其 cost route 取 {"pct":数字}，
   汇总成「预计消耗 +N%」。route 调失败/未声明/停用的不计入；任何异常静默
   （消耗徽标是辅助信息，绝不能影响插件列表本身）。 */
async function plCosts(){
 try{
  const r=await api('/api/plugins').catch(()=>({plugins:[]}));
  const cands=(r.plugins||[]).filter(p=>p.enabled&&p.cost_route);
  if(!cands.length)return [];
  const vals=await Promise.all(cands.map(p=>
   api('/api/plugins/call',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({name:p.name,method:p.cost_route,args:{}})})
    .then(v=>({name:p.name,title:p.title||p.name,pct:parseFloat((v&&v.pct)||0)||0}))
    .catch(()=>null)));
  return vals.filter(v=>v&&v.pct>0);
 }catch(e){return []}
}
function plCostBadge(total){
 const n=total.toFixed(1).replace(/\\.0$/,'');
 return '<span class="badge" style="background:#fff4e0;color:#b25e09" title="按各插件声明的估算口径汇总（相对典型上下文约 4.5k token/条回复的增幅）；仅统计启用中的插件，可在各插件设置页查看明细">预计消耗 +'+n+'%</span>';
}
async function vMarket(){
 $('#view').innerHTML=head('插件市场')+'<div style="display:flex;gap:8px;margin-bottom:14px"><button class="act ghost" style="margin:0" onclick="plTab(\'mine\')">← 我的插件</button><button class="act" style="margin:0">🌐 插件市场</button></div><div id="mktbody" class="card">正在拉取市场清单…</div>';
 const r=await api('/api/plugins/market').catch(e=>({ok:false,error:'请求失败'}));
 const el=document.getElementById('mktbody');
 if(!el)return;
 if(r.ok===false){el.innerHTML='市场拉取失败：'+esc(r.error||'')+'<div style="margin-top:8px"><button class="act" onclick="load()">重试</button></div>';return}
 const all=r.plugins||[];
 const cats=[...new Set(all.map(p=>p.category||'其他'))].sort();
 const shown=all.filter(p=>!_mktCat||p.category===_mktCat);
 const rows=shown.map(p=>{
  const has=!!p.installed, upd=has&&p.local_version&&p.version&&p.local_version!==p.version;
  const btn=p.builtin?'<span class="badge" style="background:var(--tint);color:var(--dim)">内置，无需安装</span>':
   (upd?'<button class="act" style="margin:0" onclick="mktInstall(\''+esc(p.name)+'\',true)">更新到 v'+esc(p.version)+'</button>':
   (has?'<span class="badge b-ok">已安装</span> <button class="act ghost" style="margin:0;padding:5px 12px;font-size:12px" onclick="mktInstall(\''+esc(p.name)+'\')">重装</button>':
   '<button class="act" style="margin:0" onclick="mktInstall(\''+esc(p.name)+'\')">安装</button>'));
  return '<div class="card" style="margin-bottom:12px"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b style="font-size:14px">'+esc(p.title||p.name)+'</b><span class="badge" style="background:var(--tint);color:var(--dim)">'+esc(p.category||'其他')+'</span>'+(p.version?'<span class="badge" style="background:var(--tint);color:var(--dim)">v'+esc(p.version)+'</span>':'')+(p.size?'<span class="k">'+(p.size/1024).toFixed(0)+'KB</span>':'')+'<span style="margin-left:auto">'+btn+'</span></div>'+
   '<div class="k" style="margin-top:6px">'+esc(p.description||'')+'</div></div>';
 }).join('');
 el.outerHTML=(cats.length>1?plCatBar(cats,_mktCat,'mktCatSel'):'')+
 (shown.length?rows:'<div class="card">该分类暂无插件</div>')+
 '<div class="card" style="margin-top:4px"><div class="k">把自己写的插件发上来？开发与上架流程见仓库 <b>PLUGINS.md</b>（github.com/Pigeon2333/zcode-qq-bot）</div></div>';
}
function mktCatSel(c){_mktCat=c;load()}
const _PL_INSTALL_WARN='插件代码会在机器人进程里运行（声明了支持隔离且开了插件沙箱的，在它的插件宿主进程里运行），都读得到机器人的配置和密钥。只安装你信任的来源。';
const _PL_PERM_BOUNDARY='权限声明只约束插件接口；没进沙箱的插件，代码与主程序在同一进程里运行。';
// 管理台内置页面函数白名单（WP-17 A）：插件包不带 page.js 时，专属页改由主程序
// 内置的页面函数渲染（不再塞进沙箱报「页面脚本出错了」）。只有白名单里的入口名
// 允许走内置路径；清单指定其它名字、或函数不在时一律按「缺少 X()」兜底。
const _PL_BUILTIN_PAGES=['qqChatImpPage','wxChatImpPage','biliPageHtml','larkPage'];
// 插件专属页宿主状态缓存的有效期（秒）：页面长开时宿主可能重启、插件启停过，
// 超过这条就直接当没有，照原路重取并重写（U-1）
const _PSB_CACHE_TTL=30;
// 总开关显示值（WP-16 D3 口径）：缺键＝开，存成 0 / 1 也按真假显示（agent 读的
// 是「缺键或读失败都当开」）。插件列表、插件专属页的权限块共用这一份。
function psbMasterOn(v){return (v===undefined||v===null)?true:!!v}
/* 安装/更新确认弹窗的能力清单部分（PP-1，WP-17 D 一键更新复用同一份渲染）：
   受强制权限逐条（更新新增的排最前、标「比当前版本多要的」）+ 仅告知行为单列
   + 没写 permissions 字段时的醒目警告。would_reject（权限名宿主不认识/类型不对）
   不进弹窗——入口处直接拒绝。 */
function _plPermRows(pv){
 const row=(it,isNew)=>'<li style="margin:2px 0"><code>'+esc(it.id)+'</code> — '+esc(it.desc||'')+(isNew?' <b style="color:#b25e09">（比当前版本多要的）</b>':'')+'</li>';
 const en=(pv.enforced||[]),ad=(pv.advisory||[]),news=pv.new_perms||[];
 const isNew=id=>news.indexOf(id)>=0;
 const enSorted=en.slice().sort((a,b)=>(isNew(b.id)?1:0)-(isNew(a.id)?1:0));
 let h='<div style="margin-top:10px"><b>它要用的能力</b>（宿主按声明拦截）：'+(en.length?'<ul style="margin:6px 0 0 18px">'+enSorted.map(it=>row(it,isNew(it.id))).join('')+'</ul>':'<span class="k">没有声明受强制的接口权限</span>')+'</div>';
 if(ad.length)h+='<div style="margin-top:10px"><b>它自己声明的行为</b>（仅告知，宿主不强制）：<ul style="margin:6px 0 0 18px">'+ad.map(it=>row(it,false)).join('')+'</ul></div>';
 if(pv.declared===false)h+='<div class="card" style="border-color:#f0c36d;background:#fffcf0;margin-top:10px"><div class="k"><b>这个插件没有声明权限：安装后它能使用全部插件接口。</b></div></div>';
 return h;
}
/* 安装/更新确认弹窗正文（PP-1）：名称版本 + 上面的能力清单 + 如实边界句。 */
function plPermBody(pv,updating){
 let h='<div class="k"><b>'+esc(pv.title||pv.name||'')+'</b>'+(pv.version?' <span class="badge" style="background:var(--tint);color:var(--dim)">v'+esc(pv.version)+'</span>':'')+(updating&&pv.installed_version?' <span class="k">当前已装 v'+esc(pv.installed_version)+'</span>':'')+'</div>';
 h+=_plPermRows(pv);
 if(updating)h+='<div class="k" style="margin-top:10px">这是更新：将用市场版本覆盖本机已装的这一份。</div>';
 h+='<div class="k" style="margin-top:12px">'+esc(_PL_PERM_BOUNDARY)+'</div>';
 h+='<div class="k" style="margin-top:6px">'+esc(_PL_INSTALL_WARN)+'</div>';
 return h;
}
async function mktInstall(name,updating){
 const pv=await api('/api/plugins/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name})}).catch(e=>({ok:false,error:'请求失败'}));
 if(pv.ok===false){toast('获取插件信息失败：'+(pv.error||''),false);return}
 if(pv.would_reject){toast('不能安装：'+pv.would_reject,false);return}
 if(!await dlgConfirm({title:(updating?'更新':'安装')+'插件「'+(pv.title||name)+'」',body:plPermBody(pv,updating),okText:'继续安装',danger:true}))return;
 const r=await runTask((updating?'更新':'安装')+'插件 '+name,'/api/plugins/market-install',{name:name,preview_file:pv.preview_file});
 if(r.ok===false){toast('失败：'+(r.error||''),false);return}
 toast((r.updated?'已更新':(updating?'已更新':'已安装'))+'「'+(r.title||name)+'」'+(r.updated?'':'（默认停用，可在我的插件里启用）'));
 load();
}
/* 一键更新全部待更新插件（WP-17 D；走查 W2 补重入守卫与点击反馈）：对
   window._plUpdAll 名单（与卡片「更新」按钮同一份 isUpd 算出）并发发 preview，
   单个失败不影响其余 → 只弹一个确认框（标题「更新 N 个插件」，预览不过/
   would_reject 的列在最前「不能更新」、不进安装；末尾边界句与安装警示句各一次）
   → danger 红键确认后逐个顺序安装（沿用 market-install，参数与单个更新相同；
   进度框 label 带 i/N；单个失败不中断）→ 结束弹结果框「成功 N 个、失败 M 个」
   并列出失败原因（全部失败也如实显示），然后刷新列表。确认框取消时零安装调用。
   重入守卫：从点击起 _plUpdAllBusy 保持为真直到整个流程结束（含弹窗期间），
   try/finally 复位、抛异常也复位——连点只算一次；按钮点击即置灰换成「正在准备
   N 个插件的更新预览…」，取消／不能更新／完成（finally 里恢复，防重画失败时
   一直灰着）都恢复可点与原文案。 */
async function plUpdateAll(){
 const btn=document.getElementById('plupdall');
 if(window._plUpdAllBusy)return;
 window._plUpdAllBusy=true;
 const txt0=btn?btn.textContent:'';
 const btnSet=(dis,txt)=>{if(btn){btn.disabled=dis;btn.textContent=txt}};
 try{
  btnSet(true,'正在准备 '+((window._plUpdAll||[]).length)+' 个插件的更新预览…');
  const names=(window._plUpdAll||[]).slice();
  if(!names.length)return;
  const pvs=await Promise.all(names.map(n=>
   api('/api/plugins/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n})})
    .then(v=>({name:n,pv:v})).catch(()=>({name:n,pv:null}))));
  const bad=[],todo=[];
  pvs.forEach(x=>{
   const pv=x.pv;
   if(!pv||pv.ok===false){bad.push({name:x.name,reason:(pv&&pv.error)||'请求失败'});return}
   if(pv.would_reject){bad.push({name:x.name,reason:pv.would_reject});return}
   todo.push(x)});
  let body='';
  if(bad.length)body+='<div class="k"><b>不能更新</b><ul style="margin:6px 0 0 18px">'+bad.map(b=>'<li style="margin:2px 0">'+esc(b.name)+'：'+esc(b.reason||'')+'</li>').join('')+'</ul></div>';
  todo.forEach(x=>{const pv=x.pv;
   body+='<div style="margin-top:10px;padding-top:8px;border-top:1px solid var(--line)"><div class="k"><b>'+esc(pv.title||x.name)+'</b>'+(pv.installed_version?' <span class="k">当前 v'+esc(pv.installed_version)+' → v'+esc(pv.version||'')+'</span>':'')+'</div>'+_plPermRows(pv)+'</div>'});
  body+='<div class="k" style="margin-top:12px">'+esc(_PL_PERM_BOUNDARY)+'</div><div class="k" style="margin-top:6px">'+esc(_PL_INSTALL_WARN)+'</div>';
  if(!todo.length){await dlgConfirm({title:'这些插件现在不能更新',body:body,okText:'知道了'});return}
  if(!await dlgConfirm({title:'更新 '+todo.length+' 个插件',body:body,okText:'继续更新',danger:true}))return;
  const total=todo.length;let good=0;const failed=[];
  for(let i=0;i<total;i++){
   const x=todo[i],pv=x.pv;
   const r=await runTask('正在更新 '+(i+1)+'/'+total+'：'+(pv.title||x.name),'/api/plugins/market-install',{name:x.name,preview_file:pv.preview_file});
   if(r&&r.ok!==false)good+=1;
   else failed.push({name:x.name,reason:(r&&r.error)||'请求失败'});
  }
  let rb='<div class="k">成功 '+good+' 个、失败 '+failed.length+' 个</div>';
  if(failed.length)rb+='<ul style="margin:6px 0 0 18px">'+failed.map(f=>'<li style="margin:2px 0">'+esc(f.name)+'：'+esc(f.reason||'')+'</li>').join('')+'</ul>';
  await dlgConfirm({title:'一键更新完成',body:rb,okText:'知道了'});
  load();
 }finally{
  window._plUpdAllBusy=false;
  btnSet(false,txt0);
 }
}
// 状态标（WP-17 B）：每个插件卡都显示一块，不再只显示启用中的。插件专属页的
// 权限块复用同一份。启用＋清单声明支持隔离：按 agent 报的六档显示（已隔离/
// 主进程运行/宿主未运行/加载失败/已停用：反复崩溃/未知），文案与 agent 侧
// sandbox_plugins() 的 state 对应——process＝这次加载没把它分进插件宿主，也如实
// 写「主进程运行」不写含糊话；启用＋清单没声明／总开关关：「主进程运行」（中性灰）
// 悬浮说明如实写原因；停用：「已停用」（中性灰），说明按清单写启用后跑在哪里；
// 状态接口取不到（psbOk 为假）：声明了的显示「未知」，其余照上面规则。
function psbBadgeHtml(p,psb,psbOk,masterOn){
 let st,title='',cls='';
 if(!p.enabled){st='已停用';title=p.sandbox?'启用后在插件宿主里运行（已声明支持隔离）':'启用后在主进程里运行'}
 else if(!masterOn){st='主进程运行';title='插件沙箱总开关已关闭：所有插件都在主进程里运行'}
 else if(!p.sandbox){st='主进程运行';title='这个插件的清单没有声明支持隔离，在主进程里运行'}
 else if(!psbOk){st='未知'}
 else{
  const row=(psb.plugins||[]).find(x=>x.name===p.name);
  const map={isolated:['已隔离','','b-ok'],process:['主进程运行','大脑组件这次加载时没有把它放进插件宿主，它在主进程里运行；改一次插件启停或重启大脑组件后会再试',''],host_down:['宿主未运行','','b-warn'],gave_up:['已停用：反复崩溃','','b-bad'],load_failed:['加载失败',row&&row.error||'','b-bad'],unknown:['未知','','b-warn']};
  const m=row?(map[row.state]||['未知','','b-warn']):['未知','','b-warn'];
  st=m[0];title=m[1];cls=m[2];
 }
 const inline=cls?'':' style="background:var(--tint);color:var(--dim)"';
 return '<span class="badge'+(cls?' '+cls:'')+'"'+inline+(title?' title="'+esc(title)+'"':'')+'>'+esc(st)+'</span>';
}
/* 这个插件要用的权限（WP-19）：宿主渲染在专属页顶部、永远在沙箱 iframe 外面；
   数据口径与安装确认框一致（受强制/仅告知/没写 permissions 的醒目提示＋如实
   边界句）。清单带来的文字（能力 id、说明、清单里有而宿主不认识的那些名字）
   全部过 esc，按纯文本显示。三类插件（自带 page.js／管理台内置页面／没有可
   配置项）与停用的插件都显示这块；停用时只读。状态标复用 psbBadgeHtml
  （数据来源见 plPage）。 */
function plPermCardHtml(p,psb,psbOk,masterOn){
 const pl=p.permissions||null;
 const en=(pl&&pl.enforced)||[],ad=(pl&&pl.advisory)||[],unk=(pl&&pl.unknown)||[];
 const cap=it=>'<span class="badge" style="background:var(--tint);color:var(--dim)" title="'+esc(it.desc||'')+'">'+esc(it.id)+'</span>';
 let h='<div class="card" id="plpermcard" style="margin-bottom:12px"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b>这个插件要用的权限</b>'+psbBadgeHtml(p,psb,psbOk,masterOn)+'</div>'
  +'<div style="margin-top:10px"><b>受强制（宿主按声明拦截）</b>：'+(en.length?en.map(cap).join(' '):'<span class="k">没有声明受强制的接口</span>')+'</div>'
  +'<div style="margin-top:10px"><b>仅告知（宿主不强制）</b>：'+(ad.length?ad.map(cap).join(' '):'<span class="k">没有声明仅告知的行为</span>')+'</div>';
 if(unk.length)h+='<div class="k" style="margin-top:8px;color:#b03030">清单里有宿主不认识的权限名：'+esc(unk.join('、'))+'</div>';
 if(pl&&pl.declared===false)h+='<div class="card" style="border-color:#f0c36d;background:#fffcf0;margin-top:8px"><div class="k"><b>这个插件没有声明权限：安装后它能使用全部插件接口。</b></div></div>';
 h+='<div class="k" style="margin-top:10px">'+esc(_PL_PERM_BOUNDARY)+'</div></div>';
 return h;
}
/* SBX-START 插件页面脚本沙箱（0.5.23 WP-06）——page.js 不再进宿主全局作用域，
   放进 sandbox="allow-scripts" 的 srcdoc iframe；宿主与它只走 postMessage 白名单
   通道，接口令牌永不下发。通道校验：iframe 是不透明源只能 postMessage(msg,"*")，
   宿主侧核对 event.source 就是那个 iframe 的 contentWindow，且消息带宿主创建
   iframe 时生成、写进桥接脚本的通道 id，两者都对才处理（防别的窗口伪造）。 */
var _sbFrames={},_sbSeq=0;
function _sbChNew(){_sbSeq+=1;return 'sb'+Date.now().toString(36)+'_'+_sbSeq+'_'+Math.random().toString(36).slice(2,8)}
// srcdoc 内嵌文本里禁出现闭合标签（<style>/<script> 块都会被它截断）
function _sbEmbed(t,tag){return String(t==null?'':t).replace(new RegExp('</('+tag+')','gi'),'<\\/$1')}
// 沙箱确认请求的 body 净化（宿主 _dlgBuild 用 innerHTML 拼 body/okText，绝不能让
// 沙箱把脚本注进宿主页面）：DOMParser 解析后遍历——script/style/iframe/img/a 等
// 整段删除；白名单标签剥掉全部属性保留；其余标签解包只留（已净化过的）子内容。
function _sbCleanBody(html){
 try{
  const doc=new DOMParser().parseFromString(String(html==null?'':html),'text/html');
  const nasty=/^(script|style|iframe|object|embed|img|svg|math|link|meta|base|video|audio|source|form|input|button|textarea|select|option|a)$/i;
  const safe=/^(br|b|strong|i|em|u|div|p|span|code|pre|ul|ol|li|table|thead|tbody|tr|td|th|h4|small)$/i;
  const walk=node=>{
   [...node.children].forEach(el=>{
    walk(el);
    if(nasty.test(el.tagName)){el.remove();return}
    if(safe.test(el.tagName)){[...el.attributes].forEach(a=>el.removeAttribute(a.name))}
    else{el.replaceWith(...el.childNodes)}
   });
  };
  walk(doc.body);
  return doc.body.innerHTML;
 }catch(e){return ''}
}
// okText 只取纯文本并转义（宿主同样经 innerHTML 拼）
function _sbCleanText(t){
 try{
  const doc=new DOMParser().parseFromString(String(t==null?'':t),'text/html');
  return esc(doc.body.textContent||'');
 }catch(e){return ''}
}
// 白名单：按「插件名 + 路径」放行（voice_reply 另放行语音端点前缀）。
// 匹配前先化简成浏览器实际会请求的路径：拒协议相对(//)、带协议/主机、反斜杠；
// .. 段（含 %2e%2e、..%2f 这类编码变体）按解码后的段逐一拒掉，防前缀绕过。
function _sbAllow(name,path){
 const raw=String(path||'');
 if(!raw||/[\s\r\n]/.test(raw))return false;
 if(raw.slice(0,2)==='//')return false;
 if(/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(raw))return false;
 if(raw.indexOf('\\')>=0)return false;
 let pn='';
 try{pn=new URL(raw,location.origin).pathname}catch(e){return false}
 const segs=pn.split('/').map(s=>{try{return decodeURIComponent(s)}catch(e){return '\u0000'}});
 if(segs.some(s=>s==='..'||s==='.'||s.indexOf('/')>=0||s.indexOf('\\')>=0))return false;
 if(pn==='/api/plugins/call'||pn==='/api/friend-names'||pn==='/api/pick-dir')return true;
 if(name==='voice_reply'&&pn.indexOf('/api/voice/')===0)return true;
 return false;
}
function _sbPost(ent,msg){try{ent.frame.contentWindow.postMessage(msg,'*')}catch(e){}}
function _sbOnMsg(ev){
 const d=ev.data;
 if(!d||typeof d!=='object'||typeof d.ch!=='string')return;
 const ent=_sbFrames[d.ch];
 if(!ent||ev.source!==ent.frame.contentWindow)return;
 if(d.__sb==='ready'){
  if(!ent.ready){ent.ready=true;if(ent.timer){clearTimeout(ent.timer);ent.timer=null}
   _sbPost(ent,{__sb:'init',ch:ent.ch,args:ent.args||[]})}
 }else if(d.__sb==='height'){ent.frame.style.height=Math.max(180,(parseInt(d.h,10)||0)+16)+'px'}
 else if(d.__sb==='api'){_sbHostApi(ent,d)}
 else if(d.__sb==='toast'){toast(d.msg,d.ok!==false)}
 else if(d.__sb==='confirm'){
  // 沙箱传来的 body/okText 先净化再交给宿主弹窗（_dlgBuild 用 innerHTML 拼），
  // title 宿主本就走 textContent 可原样；danger 只认严格 true
  const o=(d.opts&&typeof d.opts==='object')?d.opts:{};
  const clean={title:String(o.title==null?'':o.title),body:_sbCleanBody(o.body),
   okText:o.okText==null?undefined:_sbCleanText(o.okText),danger:o.danger===true};
  dlgConfirm(clean).then(v=>_sbPost(ent,{__sb:'confirm_resp',ch:ent.ch,id:d.id,v:v}))
   .catch(()=>_sbPost(ent,{__sb:'confirm_resp',ch:ent.ch,id:d.id,v:false}))}
 else if(d.__sb==='plPage'){if(d.target===ent.name)plPage(ent.name)}
 else if(d.__sb==='error'){
  if(d.fatal===false){
   // 页面已渲染出来之后的小异常：只记录（走 client-error）＋提示，不替换整页
   try{clErr('plugin_page_sandbox',String(d.detail||'').slice(0,500))}catch(e){}
   toast('插件页面脚本出了一点错，已记录',false)
  }else _sbFail(ent,d.detail)}
}
async function _sbHostApi(ent,d){
 const done=(err,res)=>_sbPost(ent,{__sb:'api_resp',ch:ent.ch,id:d.id,err:err,res:res});
 try{
  const path=String(d.path||'');
  if(!_sbAllow(ent.name,path)){done('该路径不在插件白名单：'+path);return}
  const o=(d.opts&&typeof d.opts==='object')?d.opts:{};
  const opts={method:o.method,headers:o.headers,body:o.body};
  if(path==='/api/plugins/call'){
   // 强制请求体里的插件名=当前 iframe 对应的插件（防调到别的插件的路由）
   let cn='';
   try{cn=String((JSON.parse(String(opts.body||'{}'))||{}).name||'')}catch(e){cn=''}
   if(cn!==ent.name){done('沙箱里只能调本插件（'+ent.name+'）的路由');return}
  }
  // 令牌只在宿主这一侧塞进请求头，桥接脚本的 opts 覆盖不了它
  opts.headers=Object.assign({},(opts.headers&&typeof opts.headers==='object')?opts.headers:{},{'X-UI-Token':UI_TOKEN});
  const r=await fetch(path,opts);
  done(null,await r.json());
 }catch(e){done(String(e&&e.message||e))}
}
function _sbFail(ent,detail){
 for(const k in _sbFrames){if(_sbFrames[k]===ent)delete _sbFrames[k]}
 if(ent.timer){clearTimeout(ent.timer);ent.timer=null}
 try{
  const f=ent.frame;
  const d=document.createElement('div');
  d.className='card';
  d.style.cssText='border-color:var(--err);margin-top:12px';
  d.innerHTML='<div class="k"><b>这个插件的页面脚本出错了</b>'+(detail?'<div class="k" style="margin-top:4px;opacity:.7">'+esc(String(detail).slice(0,300))+'</div>':'')+'</div>';
  if(f&&f.parentNode)f.replaceWith(d);
 }catch(e){}
 try{clErr('plugin_page_sandbox',String(detail||''))}catch(e){}
}
function _sbRender(p,pjText,data){
 const name=p.name,ch=_sbChNew();
 for(const k in _sbFrames){
  const old=_sbFrames[k];
  if(old.name===name||!document.contains(old.frame)){try{old.frame.remove()}catch(e){}delete _sbFrames[k]}
 }
 const f=document.createElement('iframe');
 f.setAttribute('sandbox','allow-scripts');
 f.style.cssText='width:100%;border:0;display:block;min-height:180px;background:transparent';
 f.srcdoc=_sbSrcdoc(p,ch,pjText,data);
 const ent={name:name,ch:ch,frame:f,ready:false,timer:null,args:[data,p]};
 _sbFrames[ch]=ent;
 ent.timer=setTimeout(function(){const e=_sbFrames[ch];if(e&&!e.ready)_sbFail(e,'页面脚本没有起来')},10000);
 const box=document.getElementById('plpage');
 if(box){
  box.innerHTML='';
  box.appendChild(f);
  const sh=plSettingsHtml(p);
  box.insertAdjacentHTML('beforeend',sh||'<div class="card">该插件没有可配置项</div>');
 }
}
function _sbSrcdoc(p,ch,pjText,data){
 const st=document.querySelector('style');
 const bridge=_SB_BRIDGE.split('__CH__').join(JSON.stringify(ch))
  .split('__NAME__').join(JSON.stringify(p.name))
  .split('__FN__').join(JSON.stringify(p.page.js||''));
 // 沙箱是不透明源：样式表不能靠链接加载，宿主页面 <style> 原文内联进去；
 // 依次：①样式文本 ②桥接脚本（含通道 id/插件名/入口函数名）③page.js 原文。
 // 初始化由宿主在收到桥接脚本的 ready 消息后 postMessage('init') 触发。
 // CSP：断掉沙箱脚本自己的网络出口（fetch/XHR/表单/外链），一切数据只走白名单通道
 return '<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">'
  +'<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'unsafe-inline\'; style-src \'unsafe-inline\'; img-src data: https:; connect-src \'none\'; form-action \'none\'; base-uri \'none\'">'
  +'<style>'
  +_sbEmbed(st?String(st.textContent):'','style')
  +'</style></head><body><div id="view"><div id="plpage"></div></div>'
  +'<scr'+'ipt>'+bridge+'</scr'+'ipt>'
  +'<scr'+'ipt>'+_sbEmbed(pjText,'script')+'</scr'+'ipt></body></html>';
}
function plSettingsHtml(p){
 if(!(p.settings&&p.settings.length))return '';
 const rowsS=(p.settings||[]).map(s=>{
  const v=p.values&&p.values[s.key]!==undefined?p.values[s.key]:s.default;
  if(s.type==='toggle')return '<div class="card" style="margin-top:10px"><label class="master"><input type="checkbox" '+(v?'checked':'')+' onchange="plSet(\''+esc(p.name)+'\',\''+esc(s.key)+'\',this.checked)"><span><b>'+esc(s.label||s.key)+'</b></span></label></div>';
  if(s.type==='number')return '<div class="card" style="margin-top:10px"><div class="k">'+esc(s.label||s.key)+'</div><div style="margin-top:6px"><input type="number" value="'+esc(String(v??''))+'" style="width:110px" onchange="plSet(\''+esc(p.name)+'\',\''+esc(s.key)+'\',parseInt(this.value)||0)"></div></div>';
  return '<div class="card" style="margin-top:10px"><div class="k">'+esc(s.label||s.key)+'</div><input value="'+esc(String(v??''))+'" style="width:100%;margin-top:6px" onchange="plSet(\''+esc(p.name)+'\',\''+esc(s.key)+'\',this.value)"></div>';
 }).join('');
 return '<div class="card" style="margin-top:12px"><div class="k" style="display:flex;gap:8px;align-items:center"><div class="k" style="font-weight:600">插件设置</div><span class="badge" style="background:var(--tint);color:var(--dim)">✓ 修改后自动保存，即时生效</span></div></div>'+rowsS;
}
// 桥接脚本（进 srcdoc；__CH__/__NAME__/__FN__ 由 _sbSrcdoc 替换）：
// 提供与宿主同名的 api/esc/toast/dlgConfirm/plPage/head 包装；
// 收到宿主 init 消息后按宿主调用约定执行入口函数（传 data 与 manifest，
// 返回 Promise 也支持），最后若定义了「入口函数名+Init」再调它。
var _SB_BRIDGE=[
'(function(){',
'var _CH=__CH__,_NM=__NAME__,_FN=__FN__,_sq=0,_pd={},_pc={},_done=false,_shown=false;',
'function _post(m){try{parent.postMessage(m,"*")}catch(e){}}',
'window.api=function(p,o){return new Promise(function(res,rej){var id=++_sq;_pd[id]={res:res,rej:rej};_post({__sb:"api",ch:_CH,id:id,path:p,opts:o||{}})})};',
'window.esc=function(s){return String(s==null?"":s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/\\x27/g,"&#39;")};',
'window.head=function(sub){return "<h2>插件</h2>"+(sub?"<div class=\\"sub\\">"+sub+"</div>":"")};',
'window.toast=function(m,ok){_post({__sb:"toast",ch:_CH,msg:m,ok:ok!==false})};',
'window.dlgConfirm=function(o){return new Promise(function(res){var id=++_sq;_pc[id]=res;_post({__sb:"confirm",ch:_CH,id:id,opts:o||{}})})};',
'window.plPage=function(n){_post({__sb:"plPage",ch:_CH,target:String(n||"")})};',
'window.addEventListener("message",function(ev){if(ev.source!==parent)return;var d=ev.data;if(!d||typeof d!=="object"||d.ch!==_CH)return;',
' if(d.__sb==="api_resp"&&_pd[d.id]){var q=_pd[d.id];delete _pd[d.id];if(d.err)q.rej(new Error(String(d.err)));else q.res(d.res)}',
' else if(d.__sb==="confirm_resp"&&_pc[d.id]){var f=_pc[d.id];delete _pc[d.id];f(d.v)}',
' else if(d.__sb==="init"&&!_done){_done=true;_boot(d)}});',
'function _boot(d){',
' var fn=window[_FN],args=d.args||[],el=document.getElementById("plpage");',
' var rep=function(t){if(el)el.innerHTML="<div class=\\"card\\">"+window.esc(t)+"</div>"};',
' try{',
'  if(typeof fn!=="function"){rep("插件页缺少 "+_FN+"()");_post({__sb:"error",ch:_CH,detail:"缺少 "+_FN+"()"});return}',
'  var ret=fn.apply(null,args);',
'  if(ret&&typeof ret.then==="function"){if(el)el.innerHTML="<div class=\\"card\\">页面生成中…</div>";ret.then(function(h){if(el&&typeof h==="string"){el.innerHTML=h;_shown=true}_h()}).catch(function(){})}',
'  else if(typeof ret==="string"){if(el)el.innerHTML=ret;_shown=true;_h()}',
'  else{rep("插件页 "+_FN+"() 必须返回 HTML 字符串（不得自写界面容器）")}',
' }catch(e){_post({__sb:"error",ch:_CH,detail:String(e&&e.message||e)})}',
' if(typeof window[_FN+"Init"]==="function"){try{window[_FN+"Init"].apply(null,args)}catch(e){}}',
'}',
'function _h(){try{_post({__sb:"height",ch:_CH,h:document.documentElement.scrollHeight})}catch(e){}}',
'window.addEventListener("load",_h);',
'try{if(typeof ResizeObserver==="function"){new ResizeObserver(function(){_h()}).observe(document.body)}else{setTimeout(_h,200);setTimeout(_h,900)}}catch(e){}',
'window.addEventListener("error",function(ev){_post({__sb:"error",ch:_CH,fatal:!_shown,detail:(ev.message||"")+" @"+String((ev.filename||"")).split("/").pop()+":"+(ev.lineno||0)})});',
'_post({__sb:"ready",ch:_CH});',
'})();'
].join('\n');
if(!window._sbMsgBound){window._sbMsgBound=true;window.addEventListener('message',_sbOnMsg)}
/* SBX-END */
async function plPage(name){
 const r=await api('/api/plugins').catch(()=>({plugins:[]}));
 const p=(r.plugins||[]).find(x=>x.name===name);
 if(!p){toast('插件不存在',false);return}
 const sbOn=true;
 // 插件包自带页面脚本：随 zip 分发（版本变化重新拉取）——页面改版走插件更新通道
 // 停用的插件不拉它的 page.js（服务端 /api/plugins/pagejs 同样只对启用插件回内容）
 // 版本缓存 window['__pj_'+name] 与脚本文本缓存 window['__pjText_'+name] 都留在宿主；
 // 沙箱模式每次渲染都要拿文本重建 srcdoc，命中文本缓存就不再发请求
 const verChanged=(!window['__pj_'+name]||window['__pj_'+name]!==p.version);
 let pjText='';
 if(p.enabled&&p.page&&p.page_js&&(verChanged||(sbOn&&!window['__pjText_'+name]))){
  const pj=await api('/api/plugins/pagejs?name='+encodeURIComponent(name)).catch(()=>({ok:false}));
  if(pj&&pj.ok&&pj.js){
   pjText=pj.js;
   window['__pj_'+name]=p.version;
   window['__pjText_'+name]=pjText;
  }
 }else if(!verChanged&&window['__pjText_'+name]){pjText=window['__pjText_'+name]}
 let data={};
 if(p.page&&p.page.data){data=await api(p.page.data).catch(()=>({}))}
 // 页面函数只认两处（WP-17 A 分派按「页面脚本是谁的」）：
 //  · 沙箱开着：只有「没自带 page.js 且入口名在 _PL_BUILTIN_PAGES 白名单里」的
 //    插件才允许执行管理台内置页面函数（QQ/微信聊天记录导入两个插件；带 page.js
 //    的插件其函数属于它自己的脚本，沙箱开着时不进宿主作用域）；
 //  · 沙箱关（排查兼容性用）：照旧允许 window[p.page.js]。
 // 停用的插件照旧不执行页面函数；白名单以外的名字一律落下面的「缺少 X()」卡。
 const fn=(p.enabled&&p.page&&(sbOn?(!p.page_js&&_PL_BUILTIN_PAGES.indexOf(p.page.js)>=0):true))?window[p.page.js]:null;
 // 消耗徽标（可选）：详情页头部显示该插件自己的估算
 let costBadge='';
 if(p.enabled&&p.cost_route){
  const v=await api('/api/plugins/call',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({name:name,method:p.cost_route,args:{}})}).catch(()=>null);
  const pct=parseFloat((v&&v.pct)||0)||0;
  if(pct>0)costBadge=plCostBadge(pct);
 }
 // 这个插件要用的权限（WP-19）：状态标数据优先用列表渲染时存下的 _psbCache；
 // 深链进专属页没有缓存才自己拉（两个现有端点），拉不到按现有规则兜底显示
 let psbC=window._psbCache;
 // 缓存带写入时刻（at）：超过 _PSB_CACHE_TTL 秒当没有，照原路重取两个接口并
 // 重写缓存——不做「先渲染再后台换卡片」，那会把用户正勾选到一半的权限卡重置
 if(psbC&&Date.now()-(psbC.at||0)>_PSB_CACHE_TTL*1000)psbC=null;
 if(!psbC){
  const psb0=await api('/api/plugins/sandbox').catch(()=>null);
  const cfg0=await api('/api/app-config').catch(()=>null);
  psbC={psb:psb0,psbOk:!!(psb0&&psb0.ok),
   masterOn:psbMasterOn(cfg0?cfg0.plugin_sandbox_enabled:undefined),at:Date.now()};
  window._psbCache=psbC;
 }
 $('#view').innerHTML=head('插件 · '+esc(p.title||name)+'  '+costBadge)+'<div style="margin-top:10px"><button class="act ghost" onclick="goTab(\'plugins\')">← 返回插件列表</button></div>'+(p.enabled?'':'<div class="card" style="border-color:#f0c36d;background:#fffcf0;margin-top:10px">插件已停用：设置可以先改，启用后生效</div>')+plPermCardHtml(p,psbC.psb,psbC.psbOk,psbC.masterOn)+'<div id="plpage" style="margin-top:12px"></div>';
 // 沙箱模式（WP-17 A）：只给「插件自带的页面脚本」——page_js 为真且脚本文本取到
 // 了才进 srcdoc iframe；文本没取到的走下面的「缺少 X()」兜底卡，不再在沙箱里
 // 报「页面脚本出错了」；管理台内置页面函数的两个导入插件也不再进沙箱
 if(sbOn&&p.enabled&&p.page&&p.page_js&&pjText){_sbRender(p,pjText,data);return}
 // 专属页结构：①插件自带 page（登录等专属界面）②声明式 settings 卡（任何插件都有）
 // 插件页契约（硬规矩）：page 函数必须是同步纯函数——接收预取 data、返回 HTML
 // 字符串；禁止自写 #view（会冲掉宿主注入的「← 返回插件列表」按钮与页面头）。
 // 需要异步数据的走 manifest.page.data 让宿主预取；插入后的动态填充用 setTimeout。
 let inner='';
 if(typeof fn==='function'){
   let html=fn(data,p);
   if(html&&typeof html.then==='function'){
     html.then(h=>{const el=document.getElementById('plpage');if(el&&typeof h==='string')el.innerHTML=h}).catch(()=>{});
     inner+='<div class="card">页面生成中…</div>'
   }else if(typeof html==='string'){inner+=html}
   else{inner+='<div class="card">插件页 '+esc(p.page.js)+'() 必须返回 HTML 字符串（不得自写界面容器）</div>'}
 }
 else if(p.enabled&&p.page){inner+='<div class="card">插件设置页加载失败：缺少 '+esc(p.page.js)+'()</div>'}
 inner+=plSettingsHtml(p);
 document.getElementById('plpage').innerHTML=inner||'<div class="card">该插件没有可配置项</div>';
 if(typeof fn==='function'&&typeof window[p.page.js+'Init']==='function'){try{window[p.page.js+'Init'](data,p)}catch(e){}}
}
async function plInstall(){
 // 两步制（PP-1）：先让服务端开文件对话框并只解包读清单（不安装）→ 弹窗列权限
 // → 确认后再装选中的那份 zip（安装端点对权限名宿主不认识/类型不对仍会再拒一次）
 const pv=await api('/api/plugins/preview-zip',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({})}).catch(e=>({ok:false,error:'请求失败'}));
 if(pv.ok===false){toast(pv.error||'未选择文件',false);return}
 if(pv.would_reject){toast('不能安装：'+pv.would_reject,false);return}
 if(!await dlgConfirm({title:'从 zip 安装插件「'+(pv.title||pv.name)+'」',body:plPermBody(pv,false),okText:'继续安装',danger:true}))return;
 const r=await api('/api/plugins/install',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({zip:pv.zip})}).catch(e=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'安装失败',false);return}
 toast('已安装/更新「'+(r.title||r.name||'')+'」，请在列表中启用');load();
 // 安装返回的 warning 之前被静默丢弃（页面根本没有 plnote 元素）：toast + 插件页里的 plnote 元素双通道显示
 if(r.warning){toast(r.warning,false);const n=document.getElementById('plnote');if(n){n.textContent=r.warning;n.style.display='block'}}}
async function plUninstall(name){
 if(!await dlgConfirm({title:'卸载插件',body:'卸载「'+name+'」？其设置将一并删除（内置插件不可卸载，只能停用）。',okText:'卸载',danger:true}))return;
 const r=await saveKV('/api/plugins/uninstall',{name:name},'插件已卸载');
 if(r.ok!==false)load()}
function biliPageHtml(d,p){
 const uid=(d&&d.uid)||'';
 const items=(d&&d.brief&&d.brief.items)||[];
 const sh=(d&&d.share)||{};
 const ownerUid=(d&&d.owner_uid)||'';
 const brief=items.slice(-6).reverse().map(it=>'<div class="k" style="margin:3px 0">📺 '+esc(String(it.title||'').slice(0,44))+(it.feeling?'<span class="k">（'+esc(String(it.feeling).slice(0,40))+'）</span>':'')+'</div>').join('');
 const tg=(k,label,desc)=>'<div style="margin:6px 0"><label class="master" style="margin:0"><input type="checkbox" '+(sh[k]?'checked':'')+' onchange="biliShareSet(\''+k+'\',this.checked)"><span><b>'+label+'</b><div class="k" style="margin-top:2px">'+desc+'</div></span></label></div>';
 return '<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">B 站账号 '+(uid?'<span class="badge b-ok">已登录 UID '+esc(String(uid))+'</span> <button class="act ghost danger" style="margin:0;padding:4px 12px;font-size:12px" onclick="biliLogout()">退出登录</button>':'<span class="badge" style="background:var(--tint);color:var(--dim)">未登录</span> <button class="act" style="margin:0" onclick="biliScan()">扫码登录 B 站</button>')+'</div>'+
  '<div class="k" style="margin-top:8px">用<b>机器人自己单独注册的 B 站账号</b>扫码（不要用你的大号）。Cookie 只存本机。</div>'+
  '<div style="display:flex;gap:8px;margin-top:10px;align-items:center"><button class="act" style="margin:0" onclick="biliRun()">现在刷一轮</button><span class="k">后台执行，结果看运行日志 AGENT_BILI_*</span></div></div>'+
 '<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:4px">主动分享<span class="badge" style="background:var(--tint);color:var(--dim)">刷到真心觉得好的才发</span></div>'+
  tg('share_enabled','开启主动分享','总开关：关闭时下面全部渠道都不发（挑选与人设/记忆兴趣不受影响）')+
  '<div class="'+(sh.share_enabled?'':'dimmed')+'">'+
  '<div class="k" style="margin:10px 0 2px;font-weight:600">通过 B 站站内私信分享</div>'+
   tg('share_bili_owner','主动给主人分享','开启后按下面的 UID 发站内私信')+
    '<div class="'+(sh.share_bili_owner?'':'dimmed')+'" style="display:flex;gap:8px;margin:4px 0 8px;align-items:center"><input id="pbiliuid" value="'+esc(String(ownerUid))+'" placeholder="主人的 B 站 UID" style="width:170px" onchange="pbUidSave()"></div>'+
   tg('share_bili_others','主动给其他人分享','开启后按下面填的 UID 一起发（想清楚再开：对方会收到机器人的安利）')+
    '<div class="'+(sh.share_bili_others?'':'dimmed')+'" style="margin:4px 0 8px"><input id="pshbiliuids" value="'+esc(String(sh.bili_uids||''))+'" placeholder="其他 B 站 UID（中英文逗号、顿号、空格分隔均可）" style="width:100%" onchange="biliShareSave(\'share_bili_uids\',\'pshbiliuids\')"></div>'+
  '<div class="k" style="margin:10px 0 2px;font-weight:600">通过 QQ 私信分享</div>'+
   tg('share_qq_owner','主动给主人分享','开启后发 QQ 私信给主人（用设置里的主人 QQ 号，无需填写）')+
   tg('share_qq_others','主动给其他人分享','开启后按下面填的 QQ 号一起发')+
    '<div class="'+(sh.share_qq_others?'':'dimmed')+'" style="margin:4px 0 8px"><input id="pshqqu" value="'+esc(String(sh.qq_users||''))+'" placeholder="其他 QQ 号（中英文逗号、顿号、空格分隔均可）" style="width:100%" onchange="biliShareSave(\'share_qq_users\',\'pshqqu\')"></div>'+
  '<div class="k" style="margin:10px 0 2px;font-weight:600">主动分享到 QQ 群</div>'+
   tg('share_qq_group','主动发到群里','开启后按下面的群号发（发群请确认该群欢迎机器人闲聊）')+
    '<div class="'+(sh.share_qq_group?'':'dimmed')+'" style="display:flex;gap:8px;margin:4px 0 8px;align-items:center"><input id="pshqqg" value="'+esc(String(sh.qq_groups||''))+'" placeholder="群号（中英文逗号、顿号、空格分隔均可；留空=默认）" style="flex:1" onchange="biliShareSave(\'share_qq_groups\',\'pshqqg\')"><button class="act ghost" style="margin:0;flex:none" onclick="biliImportGroups()">从白名单群导入</button></div>'+
  '</div>'+
 '</div>'+
 (brief?'<div class="card"><div class="k">最近刷到的见闻（会自然出现在她的聊天里）</div>'+brief+'</div>':'');
}
async function biliShareSet(key,on){await plSet('bili_scroll',key,on);plPage('bili_scroll')}
async function biliShareSave(key,id){
 const v=document.getElementById(id).value.trim();
 if(v&&!v.split(/[,，]/).every(x=>/^\d{1,12}$/.test(x.trim()))){toast('只填数字，逗号分隔',false);load();return}
 await plSet('bili_scroll',key,v)}
async function biliImportGroups(){
 const g=await api('/api/groups').catch(()=>null);
 const ids=((g&&g.groups)||[]).map(String).filter(x=>/^\d+$/.test(x));
 if(!ids.length){toast('白名单里没有群',false);return}
 const el=document.getElementById('pshqqg');
 const cur=el.value.split(/[,，]/).map(x=>x.trim()).filter(Boolean);
 const merged=[...cur];
 ids.forEach(x=>{if(!merged.includes(x))merged.push(x)});
 el.value=merged.join(',');
 await biliShareSave('share_qq_groups','pshqqg');
 toast('已并入白名单群，共 '+merged.length+' 个')}
async function pbUidSave(){
 const v=document.getElementById('pbiliuid').value.trim();
 if(v&&!/^\d{1,12}$/.test(v)){toast('UID 应为数字',false);return}
 const r=await saveKV('/api/app-config',{owner_bilibili_uid:v},'B 站 UID 已保存');
 if(r.ok!==false)toast('已保存')}
async function plToggle(name,on){
 const r=await saveKV('/api/plugins/toggle',{name:name,enabled:on},'插件已'+(on?'启用':'停用')+'（即时生效）');
 if(r.ok!==false)load()}
// 插件沙箱总开关（WP-16 D3）：保存进应用配置后由服务端顺手更新插件状态
// 文件的修改时间（agent 按修改时间热加载、重新分拨）；成功后重拉列表与
// 沙箱状态，状态标即时换挡。服务端没能通知到 agent 时回包里带
// plugin_sandbox_reload=false——那种情况它不会热加载，就不说「即时生效」
async function psbMaster(box){
 const on=!!(box&&box.checked);
 let r;
 try{
  r=await api('/api/app-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({plugin_sandbox_enabled:on})});
 }catch(e){
  toast('保存失败：网络错误',false);if(box)box.checked=!on;return}
 if(r.ok===false){toast('保存失败: '+(r.error||''),false);if(box)box.checked=!on;return}
 toast(r.plugin_sandbox_reload===false
  ?'插件沙箱已'+(on?'开启':'关闭')+'，但没能通知大脑组件：下次插件启停或大脑组件重启后生效'
  :'插件沙箱已'+(on?'开启':'关闭')+'（即时生效）');
 load()}
async function plSet(name,key,value){
 try{
  const r=await api('/api/plugins/setting',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,key:key,value:value})});
  if(r.ok===false){toast('保存失败: '+(r.error||''),false);return}
  toast('✓ 已保存（即时生效）');
 }catch(e){toast('保存失败：网络错误',false)}}
// ---- 聊天记录导入与学习（QQ/微信共用页，source=qq|wx） ----
function chatImpPage(d,p){
 const src=d&&d.source||'qq', label=(d&&d.label)||'聊天', hint=(d&&d.hint)||'';
 const ss=(d&&d.sessions)||[];
 const pb=(d&&d.probe)||{};
 const rows=ss.map(s=>'<div class="card" style="margin-top:10px"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b>'+esc(s.name)+'</b><span class="badge" style="background:var(--tint);color:var(--dim)">'+s.count+' 条</span>'+(s.range&&s.range[0]?'<span class="k">'+esc(s.range[0])+' ~ '+esc(s.range[1])+'</span>':'')+'<span style="margin-left:auto;display:flex;gap:6px"><button class="act" style="margin:0;padding:4px 14px;font-size:12.5px" data-src="'+esc(src)+'" data-name="'+esc(s.name)+'" onclick="ciLearn(this.dataset.src,this.dataset.name)">✨ 学习成人设</button><button class="act ghost danger" style="margin:0;padding:4px 12px;font-size:12px" data-src="'+esc(src)+'" data-name="'+esc(s.name)+'" onclick="ciDelete(this.dataset.src,this.dataset.name)">删除</button></span></div>'+(s.senders&&s.senders.length?'<div class="k" style="margin-top:4px">说话人：'+esc(s.senders.join('、'))+'</div>':'')+'</div>').join('');
 const envRow=(ok,txt)=>'<div class="k" style="margin:3px 0">'+(ok?'✅ ':'⚠ ')+esc(txt)+'</div>';
 const dirsHtml=(pb.data_dirs||[]).map(x=>'<div class="k mono" style="font-size:12px;margin:3px 0">📂 '+esc(x.label)+'：'+esc(x.path)+'</div>').join('')||'<div class="k">未在常见位置找到聊天记录数据库（可能装在自定义目录）</div>';
 const isQQ=src==='qq';
 const cp=(id,txt)=>'<button class="act ghost" style="margin:0;padding:3px 10px;font-size:11.5px" onclick="ciCopy(\''+id+'\')">复制</button><textarea id="'+id+'" style="position:absolute;left:-9999px;top:0">'+esc(txt)+'</textarea>';
 const wxReady=(pb.wx_skill_installed&&pb.wx_cli_cmd);
 const step2=isQQ
  ?((pb.qq_cli_available
    ?'<div style="margin-top:8px"><div class="k" style="margin-bottom:4px">方式 A（推荐）：本机已装 qq-cli，直接导出</div>'+(pb.python_ok===false?'<div class="k" style="color:var(--danger,#c00)">⚠ 未检测到系统 Python（打包版调用 qq-cli 需要）：python.org 安装 Python 3 后重试</div>':'')+'<div style="display:flex;gap:8px;align-items:center"><input id="ci-chat" placeholder="QQ号 / 昵称 / 群名（需先运行过一次 qq_cli.py init 提取密钥）" style="flex:1" onchange=""><button class="act" style="margin:0" onclick="ciQqCliExport()">导出并导入</button></div></div><div class="k" style="margin-top:6px">方式 B：自己用 qq-cli 导出 md/json 后点下面按钮导入</div>'
    :'<div class="k">本机未装 qq-cli 技能——可在 ZCode 里安装 skillhub 的 <b>xujianpeng/qq-cli</b>（装好后回本页即可一键导出），或自己用 qq-cli / 任意工具导出 md/json</div>')
   +'<div style="margin-top:8px"><button class="act ghost" style="margin:0" onclick="ciPick(\''+src+'\')">选择已导出的文件导入…</button></div>'
   +'<div class="k" style="margin-top:10px;border-top:1px solid var(--line);padding-top:8px"><b>方式 C（免导出工具，任何 QQ 版本可用）：</b>在 QQ 里长按选中想让我学的聊天记录 → 合并转发发给机器人，并在消息里说「导入」。<span class="k">例如私聊里发一条合并转发+文字「导入 和小明的聊天」——内容直接进下面的隔离库。每次转发有限条数，记录多可分几次转发（会话名相同会自动编号，学习时可分别点）。</span></div>')
  :(wxReady
    ?'<div style="margin-top:8px"><div class="k" style="margin-bottom:4px">方式 A（推荐）：本机 wechat-cli 已就绪，直接导出</div><div style="display:flex;gap:8px;align-items:center"><input id="ci-wxchat" placeholder="联系人备注/昵称 或 群名" style="flex:1" onchange=""><button class="act" style="margin:0" onclick="ciWxCliExport()">导出并导入</button></div></div><div class="k" style="margin-top:6px">首次使用需先提取密钥（微信登录状态下，终端跑一次技能 scripts/extract_keys.py）</div><div style="margin-top:8px"><button class="act ghost" style="margin:0" onclick="ciPick(\''+src+'\')">选择已导出的文件导入…</button></div>'
    :'<div style="margin-top:8px"><div class="k" style="margin-bottom:4px">装好下面两步即可解锁「一键导出」（当前：'+(pb.wx_skill_installed?'技能 ✅':'技能 ⚠ 未装')+' · '+(pb.wx_cli_cmd?'命令 ✅':'命令 ⚠ 未装')+'）</div>'
     +'<div class="k mono" style="font-size:12px;margin:4px 0;display:flex;gap:6px;align-items:center">① skillhub install wechat-cli --namespace user_514405d2 '+cp('ci-cmd1','skillhub install wechat-cli --namespace user_514405d2')+'</div>'
     +'<div class="k mono" style="font-size:12px;margin:4px 0;display:flex;gap:6px;align-items:center">② pip install git+https://github.com/jidechao/py-wechat-cli.git '+cp('ci-cmd2','pip install git+https://github.com/jidechao/py-wechat-cli.git')+'</div>'
     +'<div class="k" style="margin-top:6px">②装完后再登录微信提取一次密钥（技能 scripts/extract_keys.py）；两步都 ✅ 后回本页刷新。装不动也没关系：用任意工具导出 md/txt 后点下面按钮导入。</div>'
     +'<div style="margin-top:8px"><button class="act ghost" style="margin:0" onclick="ciPick(\''+src+'\')">选择已导出的文件导入…</button></div></div>');
 return '<div class="card"><div class="k"><b>① 环境检测</b></div>'
 +envRow(pb.client_running,label+' 客户端正在运行'+(pb.client_running?'':'（导出/读库前请先打开并登录'+label+'）'))
 +'<div class="k" style="margin-top:4px">本机聊天数据目录：</div>'+dirsHtml
 +(isQQ?envRow(pb.qq_cli_available,'qq-cli 技能'+(pb.qq_cli_available?'已安装（位于 ~/.zcode/skills/qq-cli）':'未安装'))
   +envRow(pb.python_ok!==false,'系统 Python（打包版调用技能导出用）'+(pb.python_ok===false?'未检测到（python.org 安装）':'可用'))
   +envRow(pb.qq_key_ready,'QQ 数据库密钥'+(pb.qq_key_ready?'已配置（若导出报解密失败请重新提取）':'未提取——首次导出前需跑一次 init'))
   +(pb.qq_key_ready?'':'<div class="k mono" style="font-size:12px;margin:4px 0;display:flex;gap:6px;align-items:center">'+esc(pb.qq_cli_init_cmd||'')+' '+cp('ci-cmdinit',pb.qq_cli_init_cmd||'')+'</div><div class="k" style="font-size:12px;margin:2px 0 6px">保持 QQ 登录状态运行，按提示在 QQ 搜索框输入任意词触发提取（密钥从你登录中的 QQ 进程提取）；数据目录不在默认位置时加 --db-dir 指到 nt_db 所在目录。命令可直接复制粘贴（已含你的用户名绝对路径，PowerShell/cmd 通用）</div>'):envRow(pb.wx_skill_installed,'wechat-cli 技能（skillhub user_514405d2）'+(pb.wx_skill_installed?'已安装':'未安装'))+envRow(!!pb.wx_cli_cmd,'wechat-cli 命令（py-wechat-cli）'+(pb.wx_cli_cmd?'可用：'+esc(pb.wx_cli_cmd):'未安装')))
 +'</div>'
 +'<div class="card"><div class="k"><b>② 导出聊天记录</b></div><div class="k" style="margin-top:6px">'+esc(hint)+'</div>'+step2+'</div>'
 +'<div class="card"><div class="k"><b>③ 隔离库中的会话</b>（导入后在这里，点「学习成人设」让机器人消化）</div>'+(ss.length?rows:'<div class="k" style="margin-top:6px">还没有导入任何会话。</div>')+'</div>'
 +'<div class="k" style="margin-top:6px">隔离库位置：<span class="mono">~/.zcode-qq-bot/chat_import/</span>（不进记忆、不进上下文，只是学习原料）</div>';
}
function qqChatImpPage(d,p){return chatImpPage(Object.assign({},d,{source:'qq',label:'QQ',hint:'见上方方式 A/B'}),p)}
function wxChatImpPage(d,p){return chatImpPage(Object.assign({},d,{source:'wx',label:'微信',hint:'就绪后可直接一键导出；未就绪按第②步两行命令装好后回本页'}),p)}
let _VM=null;
// 插件页契约：page 函数接收宿主预取的 data、返回 HTML 字符串；
// 不允许自写 #view（会把宿主注入的「← 返回插件列表」按钮冲掉）
// （旧的 voicePage 整页构建已删：vVoice/vVoiceCards 重构后成为死代码，
//  曾因其残留的 v-prov 重复 id 干扰批量修改）
function voiceBill(){const P=_VM.providers||{};const k=document.getElementById('v-prov').value;const el=document.getElementById('v-bill');el.textContent=P[k]?P[k].billing:''}
// 配置字段即改即存（该卡所有字段共用；Key/目录/端口/音色类填完失焦自动保存）
async function voiceFieldSave(extra,note){
 const v=Object.assign(voiceCollect(),extra||{});
 const r=await api('/api/voice/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:v})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('保存失败：'+((r&&r.error)||''),false);return}
 if(r.config)_VM.config=r.config;
 toast(note||'已保存（即时生效）');
}
// 清除语音专属 Key（专属 Key 已不回显，空串=保持原值，清空必须显式提交 <键名>_clear）
async function voiceKeyClear(key){
 if(!await dlgConfirm({title:'清除专属 Key',body:'清除后这项改用主密钥（或该语音的默认方式），确定吗？',okText:'清除',danger:true}))return;
 const extra={};extra[key+'_clear']=1;
 const r=await api('/api/voice/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:Object.assign(voiceCollect(),extra)})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('清除失败：'+((r&&r.error)||''),false);return}
 if(r.config)_VM.config=r.config;
 toast('已清除：这项不再单独保存 Key');
 voiceProvChange();  // 重渲染供应商区，占位提示回到「未配置」
}
function voiceProvChange(){
 voiceBill();
 const c=_VM.config||{};const k=document.getElementById('v-prov').value;
 const box=document.getElementById('v-provbox');
 if(k==='gsv'){
  box.innerHTML='<div class="k" style="margin-bottom:6px">音色管理在下方<b>「GPT-SoVITS 本地引擎」</b>卡的音色列表里（启用/试听/删除），此处不重复展示。</div>'}
 else if(k==='edge'){box.innerHTML='<div class="k" style="margin-bottom:4px">音色（微软公共接口，免费）</div><select id="v-ev" onchange="voiceFieldSave({edge_voice:this.value},\'Edge 音色已保存（即时生效）\')">'+edgeOptsHtml()+'</select>'}
 else if(k==='zhipu'){
  box.innerHTML='<div class="k" style="margin-bottom:4px">智谱 API Key（留空 = 复用模型管理里的智谱 Key）</div>'
  +'<input id="v-zkey" type="password" value="" placeholder="'+(c.zhipu_key_set?'已配置，留空保持不变':'未配置')+'" style="max-width:420px" onchange="voiceFieldSave({zhipu_key:this.value.trim()},\'智谱 Key 已保存（即时生效；留空=复用模型管理的智谱 Key）\')">'
  +'<div style="margin-top:6px"><button class="act ghost" style="margin:0;padding:3px 12px;font-size:12px" onclick="voiceKeyClear(\'zhipu_key\')">清除</button></div>'
  +'<input type="hidden" id="v-zv" value="'+esc(String(c.zhipu_voice||'tongtong'))+'">'
  +'<input type="hidden" id="v-zid" value="'+esc(String(c.zhipu_speaker_id||''))+'">'
  +'<div id="zv-list" style="margin-top:12px"></div>'
  +'<div style="margin-top:12px;border:1px dashed var(--line);border-radius:8px;padding:12px">'
  +'<div class="k" style="margin-bottom:8px"><b>克隆新音色</b><span class="k">（逐步引导 · 克隆与合成都按智谱计费）</span></div>'
  +'<div id="vc-step1">'
  +'<div class="k" style="margin-bottom:6px"><b>第 1 步 · 选择素材</b><span class="k">（支持 mp4/mov/mp3/m4a/wav；智谱限 3-30 秒、≤10MB，页面会自动截取转码）</span></div>'
  +'<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
  +'<input type="file" id="v-file" accept="audio/*,video/*" style="flex:1;min-width:180px" onchange="vcStep1Done()">'
  +'<label class="k">起始 <input id="v-start" type="number" min="0" step="1" value="0" style="width:58px"> 秒</label>'
  +'<label class="k">时长 <input id="v-dur" type="number" min="3" max="30" step="1" value="12" style="width:52px"> 秒</label></div>'
  +'<input id="v-sample" placeholder="可选：这段音频里说的话（填了克隆更像）" style="width:100%;margin-top:6px">'
  +'</div>'
  +'<div id="vc-step2" class="dimmed" style="display:none;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">'
  +'<div class="k" style="margin-bottom:6px"><b>第 2 步 · 开始克隆</b><span class="k">（上传样本到智谱并复刻音色，约 10-30 秒）</span></div>'
  +'<button class="act" style="margin:0" onclick="voiceClone()">开始克隆</button>'
  +'</div>'
  +'<div id="vc-prog" style="display:none;margin-top:10px">'
  +'<div style="display:flex;gap:8px;align-items:center"><div style="flex:1;height:4px;background:var(--tint);border-radius:2px;overflow:hidden"><div id="vc-bar" style="height:100%;width:0%;background:var(--btn);transition:width .4s"></div></div><span class="k" id="vc-pct" style="flex:none;min-width:36px;text-align:right">0%</span></div>'
  +'<div class="k" id="v-cmsg" style="margin-top:4px">准备中…</div></div>'
  +'<div id="vc-step3" style="display:none;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">'
  +'<div class="k" style="margin-bottom:6px"><b>第 3 步 · 试听效果</b><span class="k">（用新音色合成了一句，听听像不像）</span></div>'
  +'<div class="k" id="vc-step3msg">合成试听中…</div></div>'
  +'<div id="vc-step4" style="display:none;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">'
  +'<div class="k" style="margin-bottom:6px"><b>第 4 步 · 满意就命名保存</b></div>'
  +'<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
  +'<input id="v-vname" placeholder="音色名（如 爱音）" style="width:130px">'
  +'<button class="act" style="margin:0" onclick="zvCloneSave()">保存到音色列表</button>'
  +'<button class="act ghost danger" style="margin:0" onclick="zvCloneDiscard()">不满意，放弃重来</button></div></div></div>'}
 else if(k==='siliconflow'){box.innerHTML='<div style="display:grid;grid-template-columns:1.4fr 1fr 1fr;gap:10px">'
  +'<div><div class="k" style="margin-bottom:4px">硅基流动 API Key</div><input id="v-sfk" type="password" value="" placeholder="'+(c.sf_key_set?'已配置，留空保持不变':'未配置')+'" onchange="voiceFieldSave({sf_key:this.value.trim()},\'硅基流动 Key 已保存（即时生效）\')"><button class="act ghost" style="margin:6px 0 0;padding:3px 12px;font-size:12px" onclick="voiceKeyClear(\'sf_key\')">清除</button></div>'
  +'<div><div class="k" style="margin-bottom:4px">模型</div><select id="v-sfm" onchange="voiceFieldSave({sf_model:this.value},\'模型已保存（即时生效）\')">'+sfMOptsHtml()+'</select></div>'
  +'<div><div class="k" style="margin-bottom:4px">音色</div><select id="v-sfv" onchange="voiceFieldSave({sf_voice:this.value},\'音色已保存（即时生效）\')">'+sfVOptsHtml()+'</select></div></div>'}
 else{box.innerHTML='<div style="display:grid;grid-template-columns:1.6fr 1fr 1fr 1fr;gap:10px">'
  +'<div><div class="k" style="margin-bottom:4px">接口地址（https，含 /v1/）</div><input id="v-cb" value="'+esc(String(c.custom_base||''))+'" placeholder="https://api.openai.com/v1/" onchange="voiceFieldSave({custom_base:this.value.trim()},\'接口地址已保存（即时生效）\')"></div>'
  +'<div><div class="k" style="margin-bottom:4px">API Key</div><input id="v-ck" type="password" value="" placeholder="'+(c.custom_key_set?'已配置，留空保持不变':'未配置')+'" onchange="voiceFieldSave({custom_key:this.value.trim()},\'Key 已保存（即时生效）\')"><button class="act ghost" style="margin:6px 0 0;padding:3px 12px;font-size:12px" onclick="voiceKeyClear(\'custom_key\')">清除</button></div>'
  +'<div><div class="k" style="margin-bottom:4px">模型</div><input id="v-cm" value="'+esc(String(c.custom_model||'tts-1'))+'" onchange="voiceFieldSave({custom_model:this.value.trim()},\'模型已保存（即时生效）\')"></div>'
  +'<div><div class="k" style="margin-bottom:4px">音色</div><input id="v-cv" value="'+esc(String(c.custom_voice||'alloy'))+'" onchange="voiceFieldSave({custom_voice:this.value.trim()},\'音色已保存（即时生效）\')"></div></div>'}
 // 引擎卡折叠：只在 GPT-SoVITS 供应商下展开
 const gwrap=document.getElementById('gsv-card-wrap');
 if(gwrap)gwrap.style.display=(k==='gsv')?'':'none';
 const gteaser=document.getElementById('gsv-teaser-wrap');
 if(gteaser)gteaser.style.display=(k==='gsv')?'':'none';
 zvRender();
}
function edgeOptsHtml(){return(_VM.edge_voices||[]).map(v=>'<option value="'+esc(v[1])+'" '+(v[1]===((_VM.config||{}).edge_voice||'zh-CN-XiaoxiaoNeural')?'selected':'')+'>'+esc(v[0])+'</option>').join('')}
// 智谱音色列表（统一：预设 + 克隆都在一个列表；使用中高亮不消失）
function zvRender(){
 const box=document.getElementById('zv-list');
 if(!box)return;
 const c=_VM.config||{};
 const curSid=String(c.zhipu_speaker_id||'');
 const curPre=String(c.zhipu_voice||'tongtong');
 const useClone=!!curSid;
 const clones=c.zhipu_saved_voices||[];
 const rows=[];
 (_VM.zhipu_voices||[]).forEach(p=>{rows.push({name:p[0],tag:'预设',val:p[1],active:!useClone&&p[1]===curPre,clone:false})});
 clones.forEach(v=>{rows.push({name:v.name||'(未命名)',tag:'克隆',sid:String(v.speaker_id||''),active:useClone&&String(v.speaker_id)===curSid,clone:true})});
 box.innerHTML='<div class="k" style="margin-bottom:6px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b style="font-size:15px">音色列表</b>'
  +'<span class="badge" style="background:var(--tint);color:var(--dim)">预设 '+rows.filter(r=>!r.clone).length+' · 克隆 '+clones.length+'</span>'
  +'<span class="k">点「启用」给机器人用，使用中的音色会高亮标记</span></div>'
  +'<div style="display:grid;gap:6px">'+rows.map(r=>
   '<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:8px 10px;border:1.5px solid '+(r.active?'#1a7f37':'var(--line)')+';border-radius:8px;background:'+(r.active?'#f0faf0':'transparent')+'">'
   +'<b style="min-width:56px">'+esc(r.name)+'</b>'
   +'<span class="badge" style="'+(r.clone?'background:#fff4e0;color:#b25e09':'background:var(--tint);color:var(--dim)')+'">'+r.tag+'</span>'
   +(r.active?'<span class="badge" style="background:#1a7f37;color:#fff">✓ 使用中</span>':'')
   +(r.clone&&r.sid?'<span class="k mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:170px" title="'+esc(r.sid)+'">'+esc(r.sid.slice(0,16))+'…</span>':'')
   +'<span style="margin-left:auto;display:flex;gap:6px">'
   +'<button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="zvPreview(\''+esc(r.clone?r.sid:'')+'\',\''+esc(r.clone?'':r.val)+'\')">试听</button>'
   +(r.active?'':'<button class="act" style="margin:0;padding:3px 12px;font-size:12px" onclick="zvUse(\''+esc(r.clone?r.sid:r.val)+'\','+(r.clone?'true':'false')+',\''+esc(r.name)+'\')">启用</button>')
   +(r.clone?'<button class="act ghost danger" style="margin:0;padding:3px 10px;font-size:12px" onclick="zvDel(\''+esc(r.sid)+'\',\''+esc(r.name)+'\')">移除</button>':'')
   +'</span></div>').join('')+'</div>'
  +'<div class="k" style="margin-top:6px">「移除」只删本地列表条目；平台侧音色在 bigmodel.cn 控制台管理。预设不删、随官方更新。</div>';
}
async function zvUse(id,isClone,name){
 const zv=document.getElementById('v-zv'),zid=document.getElementById('v-zid');
 if(isClone){if(zid)zid.value=id;}
 else{if(zv)zv.value=id;if(zid)zid.value='';}
 const r=await api('/api/voice/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:Object.assign(voiceCollect(),{zhipu_voice:(zv?zv.value:((_VM.config||{}).zhipu_voice||'tongtong')),zhipu_speaker_id:(zid?zid.value:'')})})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('启用失败：'+((r&&r.error)||''),false);return}
 if(r.config)_VM.config=r.config;
 toast('已启用「'+name+'」——机器人语音现在用这个音色');
 zvRender();
}
async function zvPreview(sid,pval){
 toast('合成试听中…（按智谱计费）');
 const vv={provider:'zhipu'};
 if(sid)vv.zhipu_speaker_id=sid;else vv.zhipu_voice=pval;
 const r=await api('/api/voice/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:vv,text:'你好呀，我是你的语音小助手，听听这个声音怎么样？'})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('试听失败：'+((r&&r.error)||''),false);return}
 const au=document.getElementById('v-audio');
 au.src=r.audio;au.style.display='block';au.play().catch(()=>{});
}
async function zvDel(sid,name){
 if(!await dlgConfirm({title:'从列表移除「'+name+'」？',body:'仅删除本地列表条目，不影响智谱平台侧的音色。',danger:true,okText:'移除'}))return;
 await api('/api/voice/zvoice-del',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({speaker_id:sid})}).catch(()=>({}));
 if(_VM.config)_VM.config.zhipu_saved_voices=((_VM.config.zhipu_saved_voices)||[]).filter(v=>String(v.speaker_id)!==sid);
 toast('已移除「'+name+'」');
 zvRender();
}
function zzOptsHtml(){return(_VM.zhipu_voices||[]).map(v=>'<option value="'+esc(v[1])+'" '+(v[1]===((_VM.config||{}).zhipu_voice||'tongtong')?'selected':'')+'>'+esc(v[0])+'</option>').join('')}
function sfMOptsHtml(){return(_VM.sf_models||[]).map(v=>'<option value="'+esc(v[1])+'" '+(v[1]===((_VM.config||{}).sf_model||'FunAudioLLM/cosyvoice2-0.5B')?'selected':'')+'>'+esc(v[0])+'</option>').join('')}
function sfVOptsHtml(){return(_VM.sf_voices||[]).map(v=>'<option value="'+esc(v)+'" '+(v===((_VM.config||{}).sf_voice||'anna')?'selected':'')+'>'+esc(v)+'</option>').join('')}
function voiceCollect(){
 const k=document.getElementById('v-prov').value;
 const mode=(document.querySelector('input[name="vmode"]:checked')||{}).value||'keyword';
 const v={enabled:document.getElementById('v-on').checked,provider:k,mode,
  private_enabled:document.getElementById('v-priv').checked,
  group_enabled:document.getElementById('v-grp').checked,
  with_text:document.getElementById('v-wt').checked,
  keywords:document.getElementById('v-kw').value.split(/[、,，]/).map(x=>x.trim()).filter(Boolean),
  prob:(parseFloat(document.getElementById('v-prob').value)||0)/100};
 const g=id=>{const el=document.getElementById(id);return el?el.value:''};
 // 跨供应商字段：当前供应商的表单不存在时沿用已存配置——切到别家再
 // 「保存设置」不该把这家选好的音色/Key 清掉（曾把 edge/zhipu 音色抹回默认）
 const gv=(id,cfgKey,dft)=>{const el=document.getElementById(id);return el?el.value:String(((_VM.config||{})[cfgKey])??dft??'')};
 v.edge_voice=gv('v-ev','edge_voice','zh-CN-XiaoxiaoNeural');
 v.zhipu_voice=gv('v-zv','zhipu_voice','tongtong');
 v.zhipu_speaker_id=gv('v-zid','zhipu_speaker_id','');
 // 密钥不再回显（GET 只回 *_set 布尔）：输入框为空就交空串，服务端按
 // 「保持原值」处理——绝不把 *_set 布尔或占位符当密钥发回去
 v.zhipu_key=g('v-zkey');
 v.sf_key=g('v-sfk');
 v.sf_model=gv('v-sfm','sf_model','FunAudioLLM/cosyvoice2-0.5B');
 v.sf_voice=gv('v-sfv','sf_voice','anna');
 // custom_base 回填的是打码串（可能带账号密码的地址）：原样交回，
 // 服务端认出打码串=没改，保持原值
 v.custom_base=g('v-cb')||((_VM.config||{}).custom_base||'');
 v.custom_key=g('v-ck');
 v.custom_model=gv('v-cm','custom_model','tts-1');
 v.custom_voice=gv('v-cv','custom_voice','alloy');
 v.gsv_dir=gv('v-gdir','gsv_dir','');v.gsv_port=gv('v-gport','gsv_port','9880');
 v.gsv_voice_id=gv('v-gvid','gsv_voice_id','');   // v-gvid 已移除（音色管理归引擎卡），恒走回退
 v.gsv_batch_size=gv('v-gbatch','gsv_batch_size','1');
 v.gsv_speed=gv('v-gspeed','gsv_speed','1');
 v.gsv_split=gv('v-gsplit','gsv_split','cut0');
 v.gsv_keepalive=document.getElementById('v-gkeep')?document.getElementById('v-gkeep').checked:((_VM.config||{}).gsv_keepalive!==false);
 v.gsv_ref_wav=gv('v-gref','gsv_ref_wav','');v.gsv_prompt_text=gv('v-gptext','gsv_prompt_text','');v.gsv_prompt_lang=gv('v-gplang','gsv_prompt_lang','zh');
 return v}
async function voiceSave(){
 const r=await api('/api/voice/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:voiceCollect()})}).catch(()=>({ok:false,error:'请求失败'}));
 const el=document.getElementById('v-ok');
 if(r.ok===false){toast(r.error||'保存失败',false);if(el)el.textContent='保存失败：'+(r.error||'');return}
 _VM.config=r.config||voiceCollect();toast('语音设置已保存（即时生效）');if(el)el.textContent='已保存 ✓'}
async function voicePreview(){
 const msg=document.getElementById('v-pmsg');const au=document.getElementById('v-audio');
 msg.textContent='合成中…（免费供应商约 1-3 秒）';au.style.display='none';
 const r=await api('/api/voice/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:voiceCollect(),text:document.getElementById('v-ptext').value})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){msg.textContent='试听失败：'+(r.error||'');return}
 au.src=r.audio;au.style.display='block';au.play().catch(()=>{});
 msg.textContent='试听音频 '+((r.size||0)/1024).toFixed(0)+' KB（每次试听按该供应商计费规则计费）'}
// ---- 一键克隆：浏览器解码 → 截取 → 16k 单声道 WAV → 上传智谱 ----
function vcB64(u8){let s='';const CH=0x8000;for(let i=0;i<u8.length;i+=CH){s+=String.fromCharCode.apply(null,u8.subarray(i,i+CH))}return btoa(s)}
function vcWav(ab,start,dur){
 const sr=16000;
 return new Promise((res,rej)=>{
  let off;try{off=new OfflineAudioContext(1,Math.max(1,Math.ceil(dur*sr)),sr)}catch(e){rej(e);return}
  const src=off.createBufferSource();src.buffer=ab;src.connect(off.destination);
  try{src.start(0,Math.max(0,start),dur)}catch(e){rej(e);return}
  off.startRendering().then(rendered=>{
   const f=rendered.getChannelData(0);const buf=new ArrayBuffer(44+f.length*2);const dv=new DataView(buf);
   const ws=(o,s)=>{for(let i=0;i<s.length;i++)dv.setUint8(o+i,s.charCodeAt(i))};
   ws(0,'RIFF');dv.setUint32(4,36+f.length*2,true);ws(8,'WAVE');ws(12,'fmt ');
   dv.setUint32(16,16,true);dv.setUint16(20,1,true);dv.setUint16(22,1,true);
   dv.setUint32(24,sr,true);dv.setUint32(28,sr*2,true);dv.setUint16(32,2,true);dv.setUint16(34,16,true);
   ws(36,'data');dv.setUint32(40,f.length*2,true);
   let o=44;for(let i=0;i<f.length;i++){const v=Math.max(-1,Math.min(1,f[i]));dv.setInt16(o,v<0?v*0x8000:v*0x7FFF,true);o+=2}
   res(new Uint8Array(buf));
  }).catch(rej);
 })}
let __ZVSID=null;   // 刚克隆成功、待命名保存的智谱音色 speaker_id
// ---- 引导式克隆向导（智谱）----
function vcStep1Done(){
 const f=(document.getElementById('v-file').files||[])[0];
 const s2=document.getElementById('vc-step2');
 if(s2){s2.style.display=f?'block':'none';s2.classList.toggle('dimmed',!f)}
}
let _vcProgTimer=null;
function vcProgStart(){          // 进度条：阶段推进 + 区间内缓慢爬升
 const box=document.getElementById('vc-prog');if(!box)return;
 box.style.display='block';
 const bar=document.getElementById('vc-bar'),pct=document.getElementById('vc-pct');
 if(!bar||!pct)return;
 bar.style.width='0%';pct.textContent='0%';
 if(_vcProgTimer)clearInterval(_vcProgTimer);
 let cur=0,target=10;
 _vcProgTimer=setInterval(()=>{
  if(cur<target)cur=Math.min(target,cur+Math.random()*3);
  bar.style.width=cur.toFixed(0)+'%';pct.textContent=cur.toFixed(0)+'%';
 },400);
}
function vcProgStage(target,label){  // 切阶段：设新目标上限+文案
 const bar=document.getElementById('vc-bar'),pct=document.getElementById('vc-pct'),msg=document.getElementById('v-cmsg');
 if(bar)bar.dataset.target=target;
 if(msg&&label)msg.textContent=label;
 vcProgTarget=target;
}
let vcProgTarget=10;
function vcProgDone(ok){        // 收尾：成功到 100%，失败变红
 if(_vcProgTimer){clearInterval(_vcProgTimer);_vcProgTimer=null}
 const bar=document.getElementById('vc-bar'),pct=document.getElementById('vc-pct');
 if(bar&&pct){
  if(ok===true){bar.style.width='100%';pct.textContent='100%'}
  else if(ok===false){bar.style.background='var(--err)'}
 }
}
async function voiceClone(){
 const msg=document.getElementById('v-cmsg');
 const f=(document.getElementById('v-file').files||[])[0];
 if(!f){msg.textContent='先在第 1 步选择一个音频或视频文件';return}
 if(f.size>120*1024*1024){msg.textContent='文件太大（超过 120MB），请先剪出 10-30 秒再上传';return}
 const start=Math.max(0,parseFloat(document.getElementById('v-start').value)||0);
 const dur=Math.min(30,Math.max(3,parseFloat(document.getElementById('v-dur').value)||12));
 vcProgStart();
 vcProgStage(15,'解码音频中…（长视频需要几秒）');
 let wav;
 try{
  const buf=await f.arrayBuffer();
  const Ctx=window.AudioContext||window.webkitAudioContext;
  const ac=new Ctx();
  const ab=await ac.decodeAudioData(buf);
  if(ac.close)ac.close();
  if(!ab||!ab.duration){vcProgDone(false);msg.textContent='解码失败：浏览器读不出这段音频';return}
  if(ab.duration<start+1){vcProgDone(false);msg.textContent='起始位置超出音频时长（该文件约 '+Math.round(ab.duration)+' 秒）';return}
  vcProgStage(25,'截取 '+dur+' 秒并转 WAV…');
  wav=await vcWav(ab,start,dur);
 }catch(e){vcProgDone(false);msg.textContent='音频解码失败：'+((e&&e.message)||e)+'。换 mp3/wav/m4a 试试，或先用工具剪一段。';return}
 vcProgStage(70,'上传样本并克隆中…（约 10-30 秒，按智谱计费）');
 const r=await api('/api/voice/clone',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:voiceCollect(),audio:vcB64(wav),sample_text:document.getElementById('v-sample').value,preview_text:'你好呀，我是你的语音小助手，听听这个声音怎么样？'})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){
  vcProgDone(false);
  const e=String((r&&r.error)||'未知错误');
  if(e.indexOf('1113')>=0||e.indexOf('余额')>=0){
   msg.textContent='克隆失败：所有已配置的智谱 Key 都没有克隆额度（1113 余额不足）。可到 bigmodel.cn 充值后重试，或改用 GPT-SoVITS 本地引擎克隆（完全免费）——引擎卡就在本页下方。';return}
  if(e.indexOf('1234')>=0||e.indexOf('网络错误')>=0||e.indexOf('HTTP 5')>=0){
   msg.textContent='克隆失败：平台处理这段样本时出错（多为样本本身或平台抖动）。已自动换 Key 重试过——请换一段 3-30 秒的清晰人声（单一说话人、无背景音乐）再试；仍失败可稍后再试，或先用本地引擎克隆。';return}
  msg.textContent='克隆失败：'+e;return}
 __ZVSID=r.voice_id;
 vcProgDone(true);
 const s3=document.getElementById('vc-step3');
 if(s3){s3.style.display='block'}
 const s3m=document.getElementById('vc-step3msg');
 if(s3m)s3m.textContent='✓ 克隆成功，正在用新音色合成试听…';
 const pr=await api('/api/voice/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:{provider:'zhipu',zhipu_speaker_id:__ZVSID},text:'你好呀，我是你的语音小助手，听听这个声音怎么样？'})}).catch(()=>({ok:false}));
 const s4=document.getElementById('vc-step4');
 if(pr&&pr.ok!==false){
  const au=document.getElementById('v-audio');
  au.src=pr.audio;au.style.display='block';au.play().catch(()=>{});
  if(s3m)s3m.textContent='✓ 试听播放中（上方播放器可反复听）。满意就进入第 4 步；不满意可回第 1 步调整片段重来（会再次计费）。';
  if(s4){s4.style.display='block'}
  const ne=document.getElementById('v-vname');if(ne)ne.focus();
 }else{
  if(s3m)s3m.textContent='✓ 克隆完成（试听失败：'+((pr&&pr.error)||'网络问题')+'）。可稍后在音色列表里试听。';
  if(s4){s4.style.display='block'}
 }
}
async function zvCloneDiscard(){
 __ZVSID=null;
 ['vc-step2','vc-step3','vc-step4','vc-prog'].forEach(function(id){const el=document.getElementById(id);if(el)el.style.display='none'});
 const s2=document.getElementById('vc-step2');
 const au=document.getElementById('v-audio');if(au){try{au.pause()}catch(e){}au.style.display='none';au.removeAttribute('src')}
 const f=document.getElementById('v-file');if(f)f.value='';
 const n=document.getElementById('v-vname');if(n)n.value='';
 if(s2){s2.classList.add('dimmed')}
 vcStep1Done();
 const msg=document.getElementById('v-cmsg');if(msg)msg.textContent='';
 toast('已放弃本次克隆（不保存）。重新选素材即可再来（会再次计费）');
}
async function zvCloneSave(){
 const msg=document.getElementById('v-cmsg');
 const name=(document.getElementById('v-vname').value||'').trim();
 if(!__ZVSID){toast('先完成第 2 步克隆，成功后再保存',false);return}
 if(!name){toast('先填音色名再保存',false);return}
 const r=await api('/api/voice/zvoice-save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,speaker_id:__ZVSID})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){msg.textContent='保存失败：'+((r&&r.error)||'');return}
 __ZVSID=null;
 ['vc-step2','vc-step3','vc-step4','vc-prog'].forEach(function(id){const el=document.getElementById(id);if(el)el.style.display='none'});
 const m=await api('/api/voice/meta').catch(()=>null);
 if(m&&m.ok!==false&&m.config)_VM.config=m.config;
 if(msg)msg.textContent='';
 toast('✓ 已保存「'+name+'」到音色列表，在列表里「启用」即可给机器人用');
 zvRender();
}
// ---------------- 语音消息页（0.5.0 内置；原语音回复插件功能整体搬迁至此） ----------------
let _VM2=null;
function vGsvCardTeaser(){
 // 未安装：不显示大卡，只留一行可展开入口（含环境检测）
 return '<div class="card" style="border-style:dashed"><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
  +'<b>GPT-SoVITS 本地引擎</b><span class="badge" style="background:var(--tint);color:var(--dim)">可选 · 完全免费 · 需 NVIDIA 显卡</span>'
  +'<button class="act ghost" style="margin:0;margin-left:auto" onclick="gsvExpandSetup(this)">了解如何安装</button></div>'
  +'<div id="gsv-setup" style="display:none;margin-top:10px"><div class="k" id="gsv-env">环境检测中…</div>'
  +'<div id="gsv-steps" style="display:none">'
  +'<div class="k" style="margin-top:8px">① <b>下载整合包</b>（约 6.4GB）：<a href="https://hf-mirror.com/lj1995/GPT-SoVITS-windows-package/resolve/main/GPT-SoVITS-v3lora-20250228.7z?download=true" target="_blank">国内镜像直链</a> 或 <a href="https://www.yuque.com/baicaigongchang1145haoyuangong/ib3g1e/dkxgpiy9zb96hob4#KTvnO" target="_blank">官方网盘列表</a></div>'
  +'<div class="k" style="margin-top:6px">② 用 <a href="https://www.7-zip.org" target="_blank">7-Zip</a> 解压到 <b class="mono">E:\\GPTSoVITS\\</b>（放其他盘也行，装好后可在引擎卡里填目录）</div>'
  +'<div class="k" style="margin-top:6px">③ 解压完刷新本页——引擎卡会自动出现，点「启动引擎」即可（首次加载约 1 分钟）。</div>'
  +'<div class="k" style="margin-top:6px">合成完全免费（本机 GPU 推理）；没有 NVIDIA 显卡建议用云端的智谱 GLM-TTS。</div></div></div></div>';
}
 async function gsvExpandSetup(btn){
 btn&&(btn.disabled=true);
 const box=document.getElementById('gsv-setup');box&&(box.style.display='block');
 const env=document.getElementById('gsv-env');
 try{
  const r=await api('/api/voice/gsv/env',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  if(r&&r.ok){
   env.innerHTML=r.has_nvidia
    ?('✓ 检测到 '+esc(r.gpu)+'（显存 '+(r.vram_mb||0)+'MB）'+(r.ok?' —— 可以安装。':' —— 显存偏小，可用但偶尔会回退。'))
    :('⚠ '+esc((r.notes&&r.notes[0])||'未检测到 NVIDIA 显卡。'));
  }else{env.textContent='环境检测失败（不影响手动安装尝试）';}
 }catch(e){env.textContent='环境检测失败（不影响手动安装尝试）';}
 const st=document.getElementById('gsv-steps');st&&(st.style.display='block');
 btn&&btn.parentElement&&btn.remove();
}
// 引擎自启动加载期徽标轮询：8s 探一次 meta，就绪即变「运行中」并 toast
// （只改徽标不动表单——整页重渲染会丢用户正在填的输入）
let _gsvPollTimer=null,_gsvPollT0=0;
function gsvBadgePoll(m){
 if(_gsvPollTimer){clearInterval(_gsvPollTimer);_gsvPollTimer=null}
 const g=(m&&m.gsv)||{},c=(m&&m.config)||{};
 if(g.running||!c.gsv_autostart||!g.dir_ok)return;
 _gsvPollT0=Date.now();
 _gsvPollTimer=setInterval(async()=>{
  const r=await api('/api/voice/meta').catch(()=>null);
  const gg=(r&&r.gsv)||{};
  const el=document.getElementById('gsv-badge');
  if(!el){if(_gsvPollTimer){clearInterval(_gsvPollTimer);_gsvPollTimer=null}return}
  if(gg.running){
   if(_gsvPollTimer){clearInterval(_gsvPollTimer);_gsvPollTimer=null}
   el.style.background='#e6f7e6';el.style.color='#1a7f37';
   el.textContent='● 运行中（端口 '+gg.port+'）';
   toast('✓ 语音引擎已就绪（本地合成可用）');
  }else{
   const secs=Math.round((Date.now()-_gsvPollT0)/1000);
   el.textContent='◐ 启动中…（模型加载约 40-90 秒，已等 '+secs+' 秒）';
  }
 },8000);
}
function vGsvCardInstalled(m,g){
 const c=m.config||{};
 // 自启动开启但端口未就绪 = 大概率正在加载（模型加载 40-90 秒）——
 // 此前这段窗口显示「已安装 · 未启动」，用户以为自启没生效（实测误解）
 const badge=g.running?'<span class="badge" id="gsv-badge" style="background:#e6f7e6;color:#1a7f37">● 运行中（端口 '+g.port+'）</span>'
  :(c.gsv_autostart?'<span class="badge" id="gsv-badge" style="background:#fff7e0;color:#8a6100">◐ 启动中…（模型加载约 40-90 秒，本页会自动刷新状态）</span>'
  :'<span class="badge" id="gsv-badge" style="background:var(--tint);color:var(--dim)">已安装 · 未启动</span>');
 return '<div class="card" id="gsv-card"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px"><b>GPT-SoVITS 本地引擎</b>'+badge
  +'<span style="margin-left:auto;display:flex;gap:8px">'
  +(g.running?'<button class="act ghost" style="margin:0" onclick="gsvStop()">停止引擎</button>':'<button class="act" style="margin:0" onclick="gsvStart()">启动引擎</button>')
  +'<button class="act ghost" style="margin:0" onclick="vVoice()">刷新状态</button></span></div>'
  +'<div class="k">整合包：'+esc(g.dir)+'</div>'
  +'<div class="k" style="margin-top:6px">引擎没开时合成会自动回退其他来源（不丢回复）。'
  +'<label style="margin-left:8px"><input type="checkbox" id="v-gauto" '+(c.gsv_autostart?'checked':'')+' onchange="gsvAutoSet(this.checked)"> 随应用自动启动引擎</label>'
  +(c.gsv_autostart?'<span class="k">（已开启）</span>':'')+'</div>'
  +'<div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px;margin-top:10px">'
  +'<div><div class="k" style="margin-bottom:4px">参考语言（参考音频说的语言）</div><select id="v-gplang" onchange="voiceFieldSave({gsv_prompt_lang:this.value},\'参考语言已保存（即时生效）\')">'
  +'<option value="zh"'+((c.gsv_prompt_lang||'zh')==='zh'?' selected':'')+'>中文</option>'
  +'<option value="ja"'+((c.gsv_prompt_lang)==='ja'?' selected':'')+'>日文</option>'
  +'<option value="en"'+((c.gsv_prompt_lang)==='en'?' selected':'')+'>英文</option></select></div>'
  +'<div><div class="k" style="margin-bottom:4px">整合包目录（默认自动探测 E:\\GPTSoVITS）</div><input id="v-gdir" value="'+esc(String(c.gsv_dir||''))+'" placeholder="留空自动探测" onchange="voiceFieldSave({gsv_dir:this.value.trim()},\'整合包目录已保存\')"></div>'
  +'<div><div class="k" style="margin-bottom:4px">端口</div><input id="v-gport" value="'+esc(String(c.gsv_port||'9880'))+'" onchange="voiceFieldSave({gsv_port:this.value.trim()},\'端口已保存（重启引擎后生效）\')"></div></div>'
  +'<div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)"><div class="k" style="margin-bottom:4px"><b>合成优化</b>（性能与听感微调；普通用户保持默认即可）<span class="badge" style="background:#fff4e0;color:#b25e09;margin-left:8px">实测稳态 1.3-1.5s/条</span></div>'
  +'<div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px;margin-top:6px">'
  +'<div><div class="k" style="margin-bottom:4px">合成批次 <input type="number" id="v-gbatch" min="1" max="16" value="'+esc(String(c.gsv_batch_size||1))+'" style="width:56px" onchange="voiceFieldSave({gsv_batch_size:Math.max(1,Math.min(16,parseInt(this.value)||1))},\'合成批次已保存\')"><span class="k">（1-16；长句切分后并行合成，调大更快、更吃显存，4060 建议 2-4）</span></div></div>'
  +'<div><div class="k" style="margin-bottom:4px">语速 <input type="number" id="v-gspeed" min="0.5" max="2.5" step="0.05" value="'+esc(String(c.gsv_speed||1))+'" style="width:60px" onchange="voiceFieldSave({gsv_speed:Math.max(0.5,Math.min(2.5,parseFloat(this.value)||1))},\'语速已保存（即时生效）\')"><span class="k">（0.5-2.5，1=正常）</span></div></div>'
  +'<div><div class="k" style="margin-bottom:4px">长文切分 <select id="v-gsplit" onchange="voiceFieldSave({gsv_split:this.value},\'切分方式已保存\')">'
  +'<option value="cut0"'+((c.gsv_split||'cut0')==='cut0'?' selected':'')+'>不切分（短句最快）</option>'
  +'<option value="cut5"'+((c.gsv_split)==='cut5'?' selected':'')+'>按标点切（长文更稳）</option>'
  +'<option value="cut4"'+((c.gsv_split)==='cut4'?' selected':'')+'>中英符号切</option></select></div></div>'
  +'</div>'
  +'<label class="master" style="display:flex;gap:8px;align-items:flex-start;margin-top:10px"><input type="checkbox" id="v-gkeep" style="flex:none;margin-top:2px" '+(c.gsv_keepalive!==false?'checked':'')+' onchange="voiceFieldSave({gsv_keepalive:this.checked?1:0},\'防冷启动保活已\'+(this.checked?\'开启\':\'关闭\')+\'（即时生效）\')"> <span><b>防冷启动保活（推荐开启）</b><div class="k" style="margin-top:3px">引擎空闲超过 5 分钟，批处理/CUDA 缓存会被系统回收——下次合成第一条会慢 3 秒+。开启后每 5 分钟自动用一句超短文本热身（无声卡占用、显存代价数百 MB），让你每次发语音都吃到 1.3-1.5s 的稳态速度</div></span></label></div>'
 +'<div style="margin-top:10px;border:1px dashed var(--line);border-radius:8px;padding:12px">'
 +'<div class="k" style="margin-bottom:8px"><b>克隆新音色</b><span class="k">（逐步引导 · 完全免费）</span></div>'
 +'<div id="gw-step1">'
 +'<div class="k" style="margin-bottom:6px"><b>第 1 步 · 选择素材</b><span class="k">（参考音频限 3-10 秒——引擎硬限制，取一小段最代表音色的即可；样本语言要与参考语言一致）</span></div>'
 +'<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
 +'<input type="file" id="v-gfile" accept="audio/*,video/*" style="flex:1;min-width:180px" onchange="gwStep1Done()">'
 +'<label class="k">起始 <input id="v-gstart" type="number" min="0" step="1" value="0" style="width:58px"> 秒</label>'
 +'<label class="k">时长 <input id="v-gdur" type="number" min="3" max="10" step="1" value="8" style="width:52px"> 秒</label></div>'
 +'<input id="v-gptext" placeholder="强烈建议填：这段音频里说的话（语言要与上方参考语言一致）" style="width:100%;margin-top:6px">'
 +'</div>'
 +'<div id="gw-step2" style="display:none;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">'
 +'<div class="k" style="margin-bottom:6px"><b>第 2 步 · 开始克隆</b><span class="k">（本地截取转码+合成试听，引擎约几秒）</span></div>'
 +'<button class="act" style="margin:0" onclick="gsvVoiceTry()">开始克隆</button>'
 +'<button class="act ghost danger" style="margin:0" onclick="gsvVoiceReset()">重来</button></div>'
 +'<div id="gw-prog" style="display:none;margin-top:10px">'
 +'<div style="display:flex;gap:8px;align-items:center"><div style="flex:1;height:4px;background:var(--tint);border-radius:2px;overflow:hidden"><div id="gw-bar" style="height:100%;width:0%;background:var(--btn);transition:width .4s"></div></div><span class="k" id="gw-pct" style="flex:none;min-width:36px;text-align:right">0%</span></div>'
 +'<div class="k" id="v-gmsg" style="margin-top:4px">准备中…</div></div>'
 +'<div id="gw-step4" style="display:none;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">'
 +'<div class="k" style="margin-bottom:6px"><b>第 3 步 · 满意就命名保存</b><span class="k">（试听在上方播放器，可反复听；不满意点「重来」调整片段）</span></div>'
 +'<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
 +'<input id="v-gname" placeholder="音色名（如 安和昴）" style="flex:1;min-width:150px">'
 +'<button class="act" style="margin:0" onclick="gsvVoiceSave()">保存到音色列表</button></div></div></div>'
 +'<div style="margin-top:10px"><div class="card" style="border:1px solid var(--border);padding:10px">'
 +'<div class="k" style="margin-bottom:4px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b style="font-size:15px">微调模型</b><span style="margin-left:auto"><button class="act ghost" style="margin:0" onclick="ftImportPick()">＋ 导入微调模型</button></span></div>'
 +'<div class="k" style="margin-bottom:8px">社区训练好的完整声音模型（.ckpt+.pth）——音色和说话习惯都来自大量素材训练，<b>还原度最高</b>；适合长期使用的固定音色。同一时刻只能加载一个，切换需重启引擎；生效期间克隆音色自动挂起，回退预设后恢复。</div>'
 +'<div id="gsv-ftlist">加载中…</div>'
 +'<div id="ft-prog" style="display:none;margin-top:8px">'
 +'<div style="display:flex;gap:8px;align-items:center"><div style="flex:1;height:4px;background:var(--tint);border-radius:2px;overflow:hidden"><div id="ft-bar" style="height:100%;width:0%;background:var(--btn);transition:width .4s"></div></div><span class="k" id="ft-pct" style="flex:none;min-width:36px;text-align:right">0%</span></div>'
 +'<div class="k" id="ft-progmsg" style="margin-top:4px">准备中…</div></div>'
 +'<div id="gsv-ftimport" style="display:none;margin-top:8px;padding-top:8px;border-top:1px dashed var(--line)">'
 +'<div class="k" style="margin-bottom:6px"><b>导入微调模型</b>（选包含 .ckpt + .pth 的文件夹——社区训练包原样即可；有 wav 参考音频会自动带上一条）</div>'
 +'<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
 +'<input id="ft-src" placeholder="模型文件夹路径（点右侧浏览选择）" style="flex:1;min-width:220px" readonly>'
 +'<button class="act ghost" style="margin:0" onclick="ftPickDir()">浏览…</button>'
 +'<input id="ft-name" placeholder="音色名（如 安和昴V2.5）" style="width:150px">'
 +'<button class="act" style="margin:0" onclick="ftImportGo()">导入</button>'
 +'<span class="k" id="ft-msg"></span></div>'
 +'<div class="k" style="margin-top:4px">导入只是复制文件；要点列表里的「启用」才会切换引擎模型（切换需重启引擎，约 40-90 秒）。</div></div></div>'
 +'<div class="card" style="border:1px solid var(--border);padding:10px">'
 +'<div class="k" style="margin-bottom:4px"><b style="font-size:15px">克隆音色</b></div>'
 +'<div class="k" style="margin-bottom:8px">用一段 3-10 秒的参考音频即时克隆——<b>快速灵活</b>，随时用新素材做一个；相似度略逊于微调模型。与微调模型<b>二选一</b>：启用微调模型时克隆音色自动挂起，回退预设后恢复。</div>'
 +'<div id="gsv-vlist"></div></div></div>'
 +'</div>';
}
async function gsvAutoSet(on){
 on=!!on;
 const r=await api('/api/voice/gsv/autostart',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({on:on})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('保存失败：'+((r&&r.error)||''),false);return}
 toast(on?'已开启：应用启动时自动拉起本地引擎':'已关闭：引擎需手动启动');
 if(on){ // 立即生效：若引擎没在跑就顺手启动
  const st=await api('/api/voice/meta').catch(()=>null);
  if(st&&st.gsv&&st.gsv.dir_ok&&!st.gsv.running){toast('正在启动引擎…（模型加载约 1 分钟）');await api('/api/voice/gsv/start',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});}
 }
}
// ---- 微调模型（方案A）----
let _GSV_RUN=false;   // 引擎端口是否就绪（gsvVoicesLoad 拉最新 meta 后更新）
async function ftListLoad(){
 const box=document.getElementById('gsv-ftlist');
 if(!box)return;
 const r=await api('/api/voice/gsv/ft-list',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>null);
 const ms=(r&&r.models)||[];
 const using=(r&&r.using_ft)||false;
 const missing=(r&&r.missing)||[];
 let warn='';
 if(missing.length){
  warn='<div class="k" style="color:var(--err);margin-bottom:6px;padding:6px 8px;border:1px solid var(--err);border-radius:6px">⚠ '+missing.map(m=>esc(m.name)).join('、')+' 的模型文件已不存在（可能被手动删除）——'+(missing.some(m=>m.active)?'当前启用的模型丢失，请点「回退预设模型」；':'')+'可点对应条目的「删除」清理索引</div>';
 }
 if(!ms.length&&!using){box.innerHTML='<div class="k" style="padding:8px 2px">（还没导入微调模型——点右上「＋ 导入微调模型」）</div>'+warn;return}
 let html=warn+'<div style="display:grid;gap:6px">'+ms.map(m=>{const miss=missing.find(x=>x.id===m.id);return '<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:8px 10px;border:1.5px solid '+(m.active?'#1a7f37':'var(--line)')+';border-radius:8px;background:'+(m.active?'#f0faf0':'transparent')+'">'
  +'<b style="min-width:56px">'+esc(m.name)+'</b>'
  +(miss?'<span class="badge" style="background:var(--err);color:#fff">文件缺失</span>':'')
  +(m.active?'<span class="badge" style="background:#1a7f37;color:#fff">'+(_GSV_RUN?'✓ 生效中':'✓ 引擎加载中…')+'</span>':'')
  +((m.has_ref&&!miss)?'<span class="k">含参考音频</span>':'<span class="k" style="color:var(--err)">⚠ 无参考音频</span>')
  +'<span class="k">'+(m.created?new Date(m.created*1000).toLocaleDateString():'')+'</span>'
  +'<span style="margin-left:auto;display:flex;gap:6px">'
  +'<button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="ftPreview(\''+esc(m.id)+'\')">试听</button>'
  +(m.active?'':'<button class="act" style="margin:0;padding:3px 12px;font-size:12px" onclick="ftUse(\''+esc(m.id)+'\',\''+esc(m.name)+'\')">启用</button>')
  +'<button class="act ghost danger" style="margin:0;padding:3px 10px;font-size:12px" onclick="ftDel(\''+esc(m.id)+'\',\''+esc(m.name)+'\')">删除</button></span></div>'}).join('')+'</div>';
 if(using)html+='<div style="margin-top:6px"><button class="act ghost" style="margin:0;padding:3px 12px;font-size:12px" onclick="ftUse(\'\',\'预设模型\')">↩ 回退预设模型</button></div>';
 box.innerHTML=html;
}
async function ftPreview(id){
 // 微调模型试听：需先启用（引擎加载该模型）且含参考音频——用参考音频+当前引擎合成一句
 const r=await api('/api/voice/gsv/ft-list',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>null);
 const m=((r&&r.models)||[]).find(x=>x.id===id);
 if(!m){toast('模型不存在',false);return}
 if(!m.active){toast('先「启用」这个模型再试听（引擎需加载它，切换约 40-90 秒）',false);return}
 if(!m.has_ref){toast('该模型没有参考音频，无法试听（导入时自动找 wav 或用克隆向导配）',false);return}
 toast('合成试听中…（本地引擎约几秒）');
 const rr=await api('/api/voice/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:{provider:'gsv',gsv_ft_ref:id},text:'你好呀，我是你的语音小助手，听听这个声音怎么样？'})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!rr||rr.ok===false){toast('试听失败：'+((rr&&rr.error)||''),false);return}
 const au=document.getElementById('v-audio');
 au.src=rr.audio;au.style.display='block';au.play().catch(()=>{});
}
function ftImportPick(){
 const box=document.getElementById('gsv-ftimport');
 if(box)box.style.display=(box.style.display==='none')?'block':'none';
}
async function ftPickDir(){
 const r=await api('/api/pick-dir',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'选择微调模型文件夹（含 .ckpt 和 .pth）'})}).catch(()=>({dir:''}));
 if(r&&r.dir){document.getElementById('ft-src').value=r.dir}
}
async function ftImportGo(){
 const msg=document.getElementById('ft-msg');
 const src=document.getElementById('ft-src').value.trim();
 const name=document.getElementById('ft-name').value.trim();
 if(!src){msg.textContent='先浏览选择模型文件夹';return}
 if(!name){msg.textContent='给模型起个音色名';return}
 // 命名冲突预检（与已导入的微调模型重名提示确认）
 const cur=await api('/api/voice/gsv/ft-list',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({models:[]}));
 if(((cur&&cur.models)||[]).some(m=>m.name===name)){
  if(!await dlgConfirm({title:'已有同名模型',body:'已导入名为「'+name+'」的微调模型，继续导入会出现两个同名条目。仍要继续？',okText:'继续导入'}))return}
 msg.textContent='导入中…（复制模型文件，约几秒到十几秒）';
 const r=await api('/api/voice/gsv/ft-import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({src_dir:src,name:name,prompt_lang:(document.getElementById('v-gplang')||{}).value||'zh'})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){msg.textContent='导入失败：'+((r&&r.error)||'');return}
 msg.textContent='';
 toast('✓ 已导入「'+name+'」'+(r.has_ref?'（含参考音频）':'（未找到参考音频——启用后无法试听/合成需手动配）')+'；点列表「启用」切换引擎模型');
 document.getElementById('ft-src').value='';
 document.getElementById('ft-name').value='';
 ftListLoad();
}
// ---- 微调模型切换进度条（预估时间轴：写配置→拉起→加载权重，就绪即 100%）----
let _ftProgTimer=null,_ftBusy=false;
function ftProgStart(){
 const box=document.getElementById('ft-prog');if(!box)return;
 box.style.display='block';
 if(_ftProgTimer)clearInterval(_ftProgTimer);
 const bar0=document.getElementById('ft-bar'),pct0=document.getElementById('ft-pct');
 if(bar0){bar0.style.width='0%';bar0.style.background='var(--btn)'}
 if(pct0)pct0.textContent='0%';
 const t0=Date.now();let cur=0;
 _ftProgTimer=setInterval(()=>{
  const el=(Date.now()-t0)/1000;
  const tgt=el<2?8:(el<5?22:Math.min(92,22+(el-5)));
  cur=Math.min(tgt,cur+0.8+Math.random()*2.5);
  const bar=document.getElementById('ft-bar'),pct=document.getElementById('ft-pct'),msg=document.getElementById('ft-progmsg');
  if(bar)bar.style.width=cur.toFixed(0)+'%';
  if(pct)pct.textContent=cur.toFixed(0)+'%';
  if(msg)msg.textContent=el<2?'写入配置、停止旧引擎…':(el<5?'拉起引擎进程…':(el<75?'加载模型权重中…（共约 40-90 秒，因显卡而异）':'仍在加载，比预估慢一点…引擎就绪即完成'));
 },350);
}
function ftProgDone(ok,txt){
 if(_ftProgTimer){clearInterval(_ftProgTimer);_ftProgTimer=null}
 const bar=document.getElementById('ft-bar'),pct=document.getElementById('ft-pct'),msg=document.getElementById('ft-progmsg');
 if(bar&&pct){
  if(ok===true){bar.style.width='100%';pct.textContent='100%'}
  else if(ok===false){bar.style.background='var(--err)'}
 }
 if(msg&&txt)msg.textContent=txt;
}
function ftProgHide(){const box=document.getElementById('ft-prog');if(box)box.style.display='none'}
async function ftUse(id,name,skipConfirm){
 if(_ftBusy){toast('引擎切换进行中，稍候…',false);return}
 if(!skipConfirm){
  const cl=String((((_VM||{}).config)||{}).gsv_voice_id||'');
  if(id&&!await dlgConfirm({title:'切换到「'+name+'」？',body:'引擎将重启加载新模型（约 40-90 秒），期间语音合成暂不可用（自动回退其他来源）。'+(cl?'当前克隆音色会自动挂起，回退预设模型后恢复。':''),okText:'切换'}))return;
  if(!id&&!await dlgConfirm({title:'回退预设模型？',body:'引擎将重启加载预设模型（约 40-90 秒）。',okText:'回退'}))return;
 }
 _ftBusy=true;
 toast(id?('正在切换到「'+name+'」…'):'正在回退预设模型…');
 ftProgStart();
 const r=await api('/api/voice/gsv/ft-use',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})}).catch(()=>({ok:false,error:'请求失败'}));
 _ftBusy=false;
 if(!r||r.ok===false){ftProgDone(false,'✗ 切换失败：'+((r&&r.error)||''));toast('切换失败：'+((r&&r.error)||''),false);setTimeout(ftProgHide,6000);return}
 if(r.fallback){ftProgDone(false,'⚠ 模型加载失败，已自动回退预设模型——语音功能不受影响');toast(r.error||'模型加载失败，已自动回退预设模型',false);setTimeout(ftProgHide,8000)}
 else if(r.engine&&r.engine.ok){ftProgDone(true,'✓ 引擎已就绪，「'+(r.name||'')+'」生效中');toast('✓ 已切换到「'+(r.name||'')+'」');setTimeout(ftProgHide,6000)}
 else{ftProgDone(false,'配置已写入，但引擎启动异常：'+(((r.engine||{}).error)||''));toast('引擎重启异常：'+(((r.engine||{}).error)||''),false);setTimeout(ftProgHide,8000)}
 ftListLoad();gsvVoicesLoad();voiceBarRefresh();
}
async function voiceBarRefresh(){
 const m=await api('/api/voice/meta').catch(()=>null);
 if(!m||m.ok===false)return;
 _VM=m;
 const el=document.getElementById('voice-active-bar');
 if(el){const t=document.createElement('div');t.innerHTML=voiceActiveBar(m);const n=t.firstElementChild;if(n)el.replaceWith(n)}
}
async function ftDel(id,name){
 if(!await dlgConfirm({title:'删除微调模型「'+name+'」？',body:'删除复制的模型文件（约 240MB/个）；若正在使用会先回退预设模型。',danger:true,okText:'删除'}))return;
 const r=await api('/api/voice/gsv/ft-del',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('删除失败：'+((r&&r.error)||''),false);return}
 toast('已删除「'+name+'」'+(r.was_active?'（已回退预设模型并重启引擎）':''));
 ftListLoad();
}
async function gsvVoicesLoad(){
 const box=document.getElementById('gsv-vlist');
 if(!box)return;
 const m=await api('/api/voice/meta').catch(()=>({ok:false}));
 if(m&&m.ok!==false){_VM=m;_GSV_RUN=!!((m.gsv)||{}).running}   // 挂起判定/状态条/生效徽标都要最新状态
 ftListLoad();
 const vs=(m&&m.gsv_voices)||[];
 const cur=((m&&m.config)||{}).gsv_voice_id||'';
 const ftOn=!!String(((m&&m.config)||{}).gsv_ft_model||'');
 if(!vs.length){box.innerHTML='<div class="k" style="padding:8px;border:1px dashed var(--line);border-radius:8px">（还没有本地音色——上面「克隆新音色」做一个，完全免费）</div>';return}
 box.innerHTML='<div style="display:grid;gap:6px">'+vs.map(v=>'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:8px 10px;border:1.5px solid '+(v.id===cur?'#1a7f37':'var(--line)')+';border-radius:8px;background:'+(v.id===cur?'#f0faf0':'transparent')+'">'
  +'<b style="min-width:56px">'+esc(v.name||'(未命名)')+'</b>'
  +(v.id===cur?(ftOn?'<span class="badge" style="background:#8a8a8a;color:#fff">⏸ 挂起（微调模型生效中）</span>':'<span class="badge" style="background:#1a7f37;color:#fff">✓ 使用中</span>'):'')
  +(v.dur?'<span class="k">参考 '+v.dur+'s</span>':'')
  +(v.warn?'<span class="k" style="color:#b42318">⚠ '+esc(v.warn)+'</span>':'')
  +'<span class="k" style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(v.prompt_text||'（未填原文）')+'</span>'
  +'<span style="margin-left:auto;display:flex;gap:6px">'
  +'<button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="gsvVoicePreview(\''+esc(v.id)+'\')">试听</button>'
  +(v.id===cur?'':'<button class="act" style="margin:0;padding:3px 12px;font-size:12px" onclick="gsvVoiceUse(\''+esc(v.id)+'\')">启用</button>')
  +'<button class="act ghost danger" style="margin:0;padding:3px 10px;font-size:12px" onclick="gsvVoiceDel(\''+esc(v.id)+'\',\''+esc(v.name||v.id)+'\')">删除</button></span></div>').join('')+'</div>'
  +'<div class="k" style="margin-top:6px">'+(ftOn?'微调模型生效中，已选的克隆音色自动挂起（回退预设模型后恢复）。':'')+'删除不可恢复；删「使用中」的音色机器人自动退回其他来源。</div>';
}
let __GSVWAV=null;   // 已截取待保存的参考音频（b64）；试听→满意→保存三段共用
function gwStep1Done(){
 const f=(document.getElementById('v-gfile').files||[])[0];
 const s2=document.getElementById('gw-step2');
 if(s2){s2.style.display=f?'block':'none'}
}
let _gwProgTimer=null;
function gwProgStart(){
 const box=document.getElementById('gw-prog');if(!box)return;
 box.style.display='block';
 const bar=document.getElementById('gw-bar'),pct=document.getElementById('gw-pct');
 if(!bar||!pct)return;
 bar.style.width='0%';bar.style.background='var(--btn)';pct.textContent='0%';
 if(_gwProgTimer)clearInterval(_gwProgTimer);
 let cur=0;
 _gwProgTimer=setInterval(()=>{
  if(cur<gwProgTarget)cur=Math.min(gwProgTarget,cur+Math.random()*4);
  bar.style.width=cur.toFixed(0)+'%';pct.textContent=cur.toFixed(0)+'%';
 },350);
}
let gwProgTarget=15;
function gwProgStage(t,label){gwProgTarget=t;const m=document.getElementById('v-gmsg');if(m&&label)m.textContent=label}
function gwProgDone(ok){
 if(_gwProgTimer){clearInterval(_gwProgTimer);_gwProgTimer=null}
 const bar=document.getElementById('gw-bar'),pct=document.getElementById('gw-pct');
 if(bar&&pct){
  if(ok===true){bar.style.width='100%';pct.textContent='100%'}
  else if(ok===false){bar.style.background='var(--err)'}
 }
}
async function gsvVoiceTrim(){
 const msg=document.getElementById('v-gmsg');
 const f=(document.getElementById('v-gfile').files||[])[0];
 if(!f){msg.textContent='先在第 1 步选择一个音频/视频文件';return false}
 if(f.size>120*1024*1024){msg.textContent='文件太大（超 120MB），先剪出 10-30 秒';return false}
 const start=Math.max(0,parseFloat(document.getElementById('v-gstart').value)||0);
 const dur=Math.min(10,Math.max(3,parseFloat(document.getElementById('v-gdur').value)||8));
 gwProgStage(30,'解码音频中…');
 let wav;
 try{
  const buf=await f.arrayBuffer();
  const Ctx=window.AudioContext||window.webkitAudioContext;
  const ac=new Ctx();
  const ab=await ac.decodeAudioData(buf);
  if(ac.close)ac.close();
  if(!ab||!ab.duration){gwProgDone(false);msg.textContent='解码失败：浏览器读不出这段音频';return false}
  if(ab.duration<start+1){gwProgDone(false);msg.textContent='起始位置超出音频时长（约 '+Math.round(ab.duration)+' 秒）';return false}
  gwProgStage(50,'截取 '+dur+' 秒并转码…');
  wav=await vcWav(ab,start,dur);
 }catch(e){gwProgDone(false);msg.textContent='解码失败：'+((e&&e.message)||e);return false}
 __GSVWAV=vcB64(wav);
 return true;
}
async function gsvVoiceTry(){
 const msg=document.getElementById('v-gmsg');
 gwProgStart();
 if(!await gsvVoiceTrim())return;   // 每次都用当前文件+起始/时长重新截取（曾因复用缓存导致调参数无效）
 gwProgStage(85,'本地引擎合成试听中…（约几秒）');
 const r=await api('/api/voice/gsv/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({audio:__GSVWAV,prompt_text:document.getElementById('v-gptext').value,prompt_lang:document.getElementById('v-gplang').value,text:'你好呀，我是你的语音小助手，听听这个声音怎么样？'})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){gwProgDone(false);msg.textContent='克隆/试听失败：'+((r&&r.error)||'');return}
 gwProgDone(true);
 const au=document.getElementById('v-audio');
 au.src=r.audio;au.style.display='block';au.play().catch(()=>{});
 msg.textContent='✓ 试听播放中（上方播放器可反复听）。';
 const s4=document.getElementById('gw-step4');
 if(s4){s4.style.display='block'}
 const ne=document.getElementById('v-gname');if(ne)ne.focus();
}
function gsvVoiceReset(){
 __GSVWAV=null;
 ['gw-step2','gw-step4','gw-prog'].forEach(function(id){const el=document.getElementById(id);if(el)el.style.display='none'});
 const f=document.getElementById('v-gfile');if(f)f.value='';
 const au=document.getElementById('v-audio');if(au){try{au.pause()}catch(e){}au.style.display='none';au.removeAttribute('src')}
 const n=document.getElementById('v-gname');if(n)n.value='';
 const msg=document.getElementById('v-gmsg');if(msg)msg.textContent='';
 toast('已清空本次克隆，重新选素材即可再来');
}
async function gsvVoiceSave(){
 const msg=document.getElementById('v-gmsg');
 const name=(document.getElementById('v-gname').value||'').trim();
 if(!name){toast('先填音色名再保存',false);return}
 if(!__GSVWAV && !await gsvVoiceTrim())return;
 msg.textContent='保存中…';
 const r=await api('/api/voice/gsv/voice-save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,audio:__GSVWAV,prompt_text:document.getElementById('v-gptext').value,prompt_lang:document.getElementById('v-gplang').value})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){msg.textContent='保存失败：'+((r&&r.error)||'');return}
 __GSVWAV=null;
 ['gw-step2','gw-step4','gw-prog'].forEach(function(id){const el=document.getElementById(id);if(el)el.style.display='none'});
 if(msg)msg.textContent='';
 toast('✓ 已保存「'+name+'」到音色列表，在列表里「启用」即可给机器人用');
 await gsvVoicesLoad();
}
async function gsvVoicePreview(id){
 toast('合成试听中…（本地引擎约几秒）');
 const r=await api('/api/voice/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:{provider:'gsv',gsv_voice_id:id},text:'你好呀，我是你的语音小助手，听听这个声音怎么样？'})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('试听失败：'+((r&&r.error)||''),false);return}
 const au=document.getElementById('v-audio');
 au.src=r.audio;au.style.display='block';au.play().catch(()=>{});
}
async function gsvVoiceUse(id){
 if(!id)return;   // 空占位项（还没有本地音色）
 const ftid=String((((_VM||{}).config)||{}).gsv_ft_model||'');
 if(ftid){
  // 互斥：微调模型生效中 → 启用克隆音色 = 退出微调模型 + 重启引擎
  const ft=((_VM.gsv_ft_models)||[]).find(x=>x.id===ftid);
  if(!await dlgConfirm({title:'切换到克隆音色？',body:'当前微调模型「'+((ft&&ft.name)||ftid)+'」生效中。改用克隆音色需退出微调模型并重启引擎（约 40-90 秒），期间语音合成暂不可用。',okText:'切换'}))return;
  await ftUse('','预设模型',true);
 }
 const r=await api('/api/voice/gsv/voice-use',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('启用失败：'+((r&&r.error)||''),false);return}
 toast('已启用「'+(r.name||id)+'」——机器人语音现在用这个音色');
 gsvVoicesLoad();voiceBarRefresh();
}
async function gsvVoiceDel(id,name){
 if(!await dlgConfirm({title:'删除本地音色「'+name+'」？',body:'删除本机保存的参考音频（不可恢复）；机器人当前若在用会自动退回。',danger:true,okText:'删除'}))return;
 await api('/api/voice/gsv/voice-delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})});
 toast('已删除「'+name+'」');
 gsvVoicesLoad();
}
let _VM2OLD=null;
// 当前真实生效的供应商+音色状态条（读服务端配置，非表单态——用户区分"现在用的是啥"）
function voiceActiveBar(m){
 const P=m.providers||{};
 const cfg=m.config||{};
 const prov=String(cfg.provider||'edge');
 const label=(P[prov]&&P[prov].label)||prov;
 let voice='';
 if(prov==='gsv'){
  const ftid=String(cfg.gsv_ft_model||'');
  if(ftid){
   // 微调模型生效：音色由训练的说话人决定（克隆音色此时挂起）
   const ft=(_VM.gsv_ft_models||[]).find(x=>x.id===ftid);
   voice='微调模型「'+(ft?ft.name:ftid)+'」';
   if(!((m.gsv)||{}).running)voice+='（引擎未就绪——启动中或已停止）';
  }else{
   const vid=String(cfg.gsv_voice_id||'');
   const v=(_VM.gsv_voices||[]).find(x=>x.id===vid);
   voice=vid?((v&&v.name)||vid):'（未选本地音色——去引擎卡启用）';
  }
 }else if(prov==='zhipu'){
  const sid=String(cfg.zhipu_speaker_id||'').trim();
  if(sid){const zv=(_VM.config&&_VM.config.zhipu_saved_voices||[]).find(x=>String(x.speaker_id)===sid);
   voice=(zv&&zv.name)||('克隆音色 '+sid.slice(0,8)+'…')}
  else{const zv=String(cfg.zhipu_voice||'tongtong');
   voice=(_VM.zhipu_voices||[]).reduce((a,x)=>x[1]===zv?x[0]:a,'')||zv}
 }else if(prov==='edge'){voice=(_VM.edge_voices||[]).reduce((a,x)=>x[1]===(cfg.edge_voice||'zh-CN-XiaoxiaoNeural')?x[0]:a,'')||'晓晓（默认）'}
 else if(prov==='siliconflow'){voice=String(cfg.sf_voice||'anna')}
 else{voice=String(cfg.custom_voice||'alloy')}
 const on=cfg.enabled?'':'（语音回复总开关未开——下方「开关与策略」里开启）';
 return '<div class="card" id="voice-active-bar" style="border-color:var(--acc-border);background:var(--acc-soft);padding:10px 14px">'
  +'<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">'
  +'<span style="flex:none;font-weight:600">🎙 当前生效</span>'
  +'<span class="badge" style="background:var(--btn);color:var(--btn-fg)">'+esc(label)+'</span>'
  +'<span>音色：<b>'+esc(voice)+'</b></span>'
  +'<span class="k" style="margin-left:auto">'+esc(on)+'</span></div></div>';
}

async function vVoice(){
 const m=await pwApi('/api/voice/meta',{ok:false});
 if(!m||m.ok===false){$('#view').innerHTML=head('语音引擎数据加载失败，刷新重试')+'<div class="card">加载失败：'+esc((m&&m.error)||'')+'</div>';return}
 _VM2=m;_VM=m;   // _VM 同步：voiceProvChange/voiceCollect 等共用函数读它
 const g=m.gsv||{};
 const provHtml=vVoiceCards(m,g);
 $('#view').innerHTML=head('让机器人开口说话：回复改发语音（内容跟人设走，只换发送形式）。')+voiceActiveBar(m)+provHtml;
 setTimeout(()=>{voiceProvChange();gsvVoicesLoad();zvRender();gsvBadgePoll(m);},0);
}
function vVoiceCards(m,g){
 const P=m.providers||{};const c=m.config||{};
 const prov=Object.keys(P);
 const cur=c.provider||'edge';
 const vopts=prov.map(k=>'<option value="'+k+'" '+(k===cur?'selected':'')+'>'+esc(P[k].label)+'</option>').join('');
 const mode=String(c.mode||'keyword');
 const kw=(c.keywords||[]).join('、');
 const gsvCard=(g.dir_ok?vGsvCardInstalled(m,g):vGsvCardTeaser());
 // 顺序：开关策略 → 语音来源与音色 → 本地引擎（非 gsv 供应商时折叠）→ 计费说明（垫底）
 const provCard='<div class="card"><div class="k" style="margin-bottom:8px"><b>语音来源与音色</b>（供应商可随时换，互不影响）</div>'
 +'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="k">供应商</span><select id="v-prov" onchange="voiceProvChange();voiceFieldSave(null,\'语音来源已保存（即时生效）\')">'+vopts+'</select></div>'
 +'<div class="k" id="v-bill" style="margin-top:8px;padding:8px;border:1px solid var(--line);border-radius:8px"></div>'
 +'<div id="v-provbox" style="margin-top:10px"></div>'
 +'<div style="display:flex;gap:8px;align-items:center;margin-top:10px;flex-wrap:wrap">'
 +'<input id="v-ptext" value="你好呀，我是你的语音小助手，听听这个声音怎么样？" style="flex:1;min-width:240px">'
 +'<button class="act ghost" style="margin:0" onclick="voicePreview()">试听（用当前表单配置）</button></div>'
 +'<audio id="v-audio" controls style="margin-top:8px;width:100%;display:none"></audio>'
 +'<div class="k" id="v-pmsg" style="margin-top:6px"></div></div>';
 const billCard='<div class="card"><div class="k"><b>计费说明</b>（各家语音合成的收费情况，选前看清楚）</div>'
 +prov.map(k=>'<div style="margin-top:8px"><b>'+esc(P[k].label)+'</b><div class="k" style="margin-top:3px">'+esc(P[k].billing)+'</div></div>').join('')
 +'</div>';
 return '<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px"><b>开关与策略</b><span class="badge" style="background:var(--tint);color:var(--dim)">语音内容跟人设走，只换发送形式</span></div>'
 +'<label class="master"><input type="checkbox" id="v-on" '+(c.enabled?'checked':'')+' onchange=""> <b>启用语音回复</b><div class="k" style="margin-top:3px">开启后按下面的策略把部分/全部回复改用语音发送；合成失败自动回退发文字，不会丢回复</div></label>'
 +'<div style="display:flex;gap:14px;margin-top:8px;flex-wrap:wrap">'
 +'<label><input type="checkbox" id="v-priv" '+(c.private_enabled!==false?'checked':'')+'> 私聊启用</label>'
 +'<label><input type="checkbox" id="v-grp" '+(c.group_enabled?'checked':'')+'> 群聊启用</label>'
 +'<label title="勾上=同一条回复发两个版本（先语音后同样内容的文字）；不勾=只发语音"><input type="checkbox" id="v-wt" '+(c.with_text?'checked':'')+'> 命中语音时同时发文字版</label></div>'
 +'<div class="k" style="margin-top:10px">触发方式</div>'
 +'<div style="display:flex;gap:14px;flex-wrap:wrap;margin-top:4px">'
 +'<label><input type="radio" name="vmode" value="keyword" '+(mode==='keyword'?'checked':'')+'> 对方消息含触发词时</label>'
 +'<label><input type="radio" name="vmode" value="always" '+(mode==='always'?'checked':'')+'> 所有回复都用语音</label>'
 +'<label><input type="radio" name="vmode" value="mixed" '+(mode==='mixed'?'checked':'')+'> 触发词必语音，其余按概率</label></div>'
 +'<div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap;align-items:center">'
 +'<input id="v-kw" value="'+esc(kw)+'" placeholder="触发词（中英文逗号、顿号、空格分隔均可；如：念一下、发语音）" style="flex:1;min-width:220px">'
 +'<label class="k">语音概率 <input id="v-prob" type="number" min="0" max="100" step="5" value="'+esc(String(Math.round((c.prob||0)*100)))+'" style="width:64px"> %</label><span class="k">（触发词必语音；其余消息按此概率语音回复）</span></div>'
 +'<div style="margin-top:10px"><button class="act" style="margin:0" onclick="voiceSave()">保存设置</button><span class="k" id="v-ok" style="margin-left:8px"></span></div></div>'
 +provCard
 +'<div id="gsv-card-wrap" style="display:'+(cur==='gsv'?'':'none')+'">'+gsvCard+'</div>'
 +'<div id="gsv-teaser-wrap" style="display:'+(cur==='gsv'?'none':'')+'">'+(g.dir_ok?'':gsvCard)+'</div>'
 +billCard
 +'</div>';
}
async function gsvStart(){
 const b=event.target;b&&(b.disabled=true);
 toast('引擎启动中…（模型加载约 1 分钟）');
 const r=await api('/api/voice/gsv/start',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false,error:'请求失败'}));
 b&&(b.disabled=false);
 if(!r||r.ok===false){toast('启动失败：'+((r&&r.error)||''),false);return}
 toast('本地引擎已启动（免费合成已可用）');
 vVoice();
}
async function gsvStop(){
 const r=await api('/api/voice/gsv/stop',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false,error:'请求失败'}));
 toast(r&&r.ok?'引擎已停止':'停止失败',!(r&&r.ok));
 vVoice();
}
function vGsvRefresh(){}
let _LM=null;
function larkPage(d){
 _LM=(d&&d.ok!==undefined)?d:(_LM||{config:{}});
 if(!_LM||_LM.ok===false){return '<div class="card">飞书数据加载失败，刷新重试</div>'}
 const c=_LM.config||{};
 const sdkTip=_LM.sdk?'':'（飞书→QQ 方向需要先在终端 pip install lark-oapi 并重启机器人；只开 QQ→飞书 则无需安装）';
 const brs=c.bridges||[];
 const rows=brs.map((b,i)=>'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:6px 0;padding:8px;border:1px solid var(--line);border-radius:8px">'
  +'<input class="lkqq" value="'+esc(b.qq_group)+'" placeholder="QQ 群号" style="width:120px">'
  +'<span class="k">↔</span>'
  +'<input class="lklk" value="'+esc(b.lark_chat_id)+'" placeholder="飞书 chat_id（点右侧拉取选择）" style="flex:1;min-width:200px">'
  +'<label><input type="checkbox" class="lk2f" '+(b.to_lark!==false?'checked':'')+'> QQ→飞书</label>'
  +'<label><input type="checkbox" class="lk2q" '+(b.to_qq?'checked':'')+'> 飞书→QQ</label>'
  +'<button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="lkDel(this)">删</button></div>').join('');
 return '<div class="k" style="margin-bottom:10px">把 QQ 群和飞书群连起来：消息双向转发（各自可开关）。配置保存后即时生效。</div>'+
 '<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px"><b>飞书自建应用</b><span class="badge" style="background:var(--tint);color:var(--dim)">免费 · 免公网</span></div>'
 +'<div class="k">先在 <a href="https://open.feishu.cn" target="_blank">open.feishu.cn</a> 免费创建「企业自建应用」：①添加「机器人」能力 ②权限管理开通 im:chat 与 im:message（收发消息） ③发布版本 ④把机器人拉进目标飞书群。然后填 App ID / App Secret（Secret 只存本机）。'+sdkTip+'飞书方向用 WebSocket 长连接收事件，不需要公网服务器。</div>'
 +'<div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px">'
 +'<div><div class="k" style="margin-bottom:4px">App ID</div><input id="lk-aid" value="'+esc(String(c.app_id||''))+'"></div>'
 +'<div><div class="k" style="margin-bottom:4px">App Secret（留空=保持已存）</div><input id="lk-sec" type="password" placeholder="'+(c.app_id?'已保存（留空不改）':'')+'"></div></div>'
 +'<label class="master" style="margin-top:8px"><input type="checkbox" id="lk-on" '+(c.enabled?'checked':'')+'> <b>启用互通</b><span class="k">（保存后生效；QQ→飞书即时转发，飞书→QQ 在重启机器人后接入长连接）</span></label></div>'
 +'<div class="card" id="lk-card"><div class="k" style="margin-bottom:6px"><b>桥接映射</b>（哪些 QQ 群和飞书群互通）</div>'+ (rows||'<div class="k">还没有桥接。点下面「添加桥接」。</div>')
 +'<div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap"><button class="act ghost" style="margin:0" onclick="lkAdd()">＋ 添加桥接</button>'
 +'<button class="act ghost" style="margin:0" onclick="lkChats()">拉取飞书群列表</button>'
 +'<button class="act ghost" style="margin:0" onclick="lkTest()">发测试消息</button>'
 +'<button class="act" style="margin:0" onclick="lkSave()">保存</button></div>'
 +'<div class="k" id="lk-msg" style="margin-top:6px"></div></div>'
 +'<div class="card"><div class="k"><b>隐私说明</b></div><div class="k" style="margin-top:6px">桥接开启后，命中群的消息文本会经你的飞书应用转发到对应飞书群（带说话人昵称）；app_secret 与消息都不经过第三方。仅转发文本，图片/语音等不转发。</div></div>';
}
function lkAdd(){const d=document.createElement('div');d.style.cssText='display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:6px 0;padding:8px;border:1px solid var(--line);border-radius:8px';
 d.innerHTML='<input class="lkqq" value="" placeholder="QQ 群号" style="width:120px"><span class="k">↔</span><input class="lklk" value="" placeholder="飞书 chat_id" style="flex:1;min-width:200px"><label><input type="checkbox" class="lk2f" checked> QQ→飞书</label><label><input type="checkbox" class="lk2q"> 飞书→QQ</label><button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="this.parentElement.remove()">删</button>';
 const card=document.getElementById('lk-card');
 const btnrow=card.querySelector('div[style]');
 card.insertBefore(d,card.children[card.children.length-1])}
function lkDel(btn){btn.parentElement.remove()}
function lkCollect(){
 const rows=[...document.querySelectorAll('.lkqq')].map(inp=>inp.parentElement);
 const bridges=rows.map(d=>({qq_group:d.querySelector('.lkqq').value.trim(),
  lark_chat_id:d.querySelector('.lklk').value.trim(),
  to_lark:d.querySelector('.lk2f').checked,to_qq:d.querySelector('.lk2q').checked}))
  .filter(b=>b.qq_group&&b.lark_chat_id);
 return {enabled:document.getElementById('lk-on').checked,
  app_id:document.getElementById('lk-aid').value.trim(),
  app_secret:document.getElementById('lk-sec').value.trim(),
  bridges:bridges}}
async function lkSave(){
 const r=await api('/api/lark/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({config:lkCollect()})}).catch(()=>({ok:false,error:'请求失败'}));
 const m=document.getElementById('lk-msg');
 if(r.ok===false){toast(r.error||'保存失败',false);if(m)m.textContent='保存失败：'+(r.error||'');return}
 _LM=null;toast('飞书配置已保存');if(m)m.textContent='已保存 ✓（飞书→QQ 若首次启用，重启机器人后接入）'}
async function lkChats(){
 const m=document.getElementById('lk-msg');if(m)m.textContent='拉取中…';
 const r=await api('/api/lark/chats').catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){if(m)m.textContent='拉取失败：'+(r.error||'')+'（检查 App ID/Secret 与 im:chat 权限，且机器人已被拉进群）';return}
 const list=r.chats||[];
 if(!list.length){if(m)m.textContent='没拉到群：先把机器人拉进至少一个飞书群';return}
 const names=list.map(x=>x.name+'  =  '+x.chat_id).join('\n');
 prompt('复制需要的 chat_id 填到桥接里：',names);
 if(m)m.textContent='已拉到 '+list.length+' 个群（见弹窗）'}
async function lkTest(){
 const m=document.getElementById('lk-msg');if(m)m.textContent='发送中…';
 const bid=(document.querySelector('.lklk')||{}).value||'';
 if(!bid){toast('先填一个飞书 chat_id',false);return}
 const r=await api('/api/lark/test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({chat_id:bid})}).catch(()=>({ok:false,error:'请求失败'}));
 if(m)m.textContent=r.ok?'测试消息已发，去飞书群看看 ✓':'发送失败：'+(r.error||'')}
async function ciQqCliExport(){
 const chat=document.getElementById('ci-chat').value.trim();
 if(!chat){toast('先填会话（QQ号/昵称/群名）',false);return}
 const r=await runTask('QQ 导出「'+chat.slice(0,12)+'」','/api/chatimport/qqcli-export',{chat:chat});
 if(r.ok===false){toast(r.error||'导出失败',false);return}
 toast('已导入「'+(r.session||chat)+'」'+(r.count||0)+' 条');load()}
async function ciWxCliExport(){
 const chat=document.getElementById('ci-wxchat').value.trim();
 if(!chat){toast('先填会话（联系人备注/昵称 或 群名）',false);return}
 const r=await runTask('微信导出「'+chat.slice(0,12)+'」','/api/chatimport/wxcli-export',{chat:chat});
 if(r.ok===false){toast(r.error||'导出失败',false);return}
 toast('已导入「'+(r.session||chat)+'」'+(r.count||0)+' 条');load()}
function ciCopy(id){
 const t=document.getElementById(id);if(!t)return;
 t.select();document.execCommand('copy');toast('已复制，去终端粘贴执行')}
async function ciPick(src){
 toast('请选择导出文件…');
 const r=await api('/api/chatimport/pick',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'解析失败',false);return}
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog"><h3>导入到隔离库</h3><div class="dlg-body">'
 +'解析成功：<b>'+r.count+'</b> 条 · '+esc((r.range||[])[0]||'?')+' ~ '+esc((r.range||[])[1]||'?')+'<br>说话人：'+esc((r.senders||[]).join('、')||'?')+'<div class="k mono" style="margin-top:8px;font-size:12px">'+(r.preview||[]).map(x=>esc(x)).join('<br>')+'</div>'
 +'<div style="margin-top:10px"><div class="k" style="margin-bottom:4px">会话名（用于隔离库展示）</div><input id="ci-name" value="'+esc((r.path||'').split(/[\\\\/]/).pop()||'').replace(/\\.[^.]+$/,'')+'" style="width:100%"></div>'
 +'</div><div class="dlg-btns"><button class="act ghost">取消</button><button class="act">导入</button></div></div>';
 document.body.appendChild(m);
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onclick=e=>{if(e.target===m)close()};
 m.querySelector('.dlg-btns .act').onclick=async()=>{
  const name=document.getElementById('ci-name').value.trim()||'会话';
  close();
  const st=await api('/api/chatimport/store',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source:src,session:name,path:r.path})}).catch(()=>({ok:false,error:'请求失败'}));
  if(st.ok===false){toast(st.error||'导入失败',false);return}
  toast('已导入「'+name+'」'+st.count+' 条到隔离库');load()};
}
async function ciDelete(src,name){
 if(!await dlgConfirm({title:'删除会话',body:'删除隔离库中的「'+esc(name)+'」？学习原料将不可恢复（已保存的人设/记忆不受影响）。',okText:'删除',danger:true}))return;
 const r=await api('/api/chatimport/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source:src,session:name})}).catch(()=>({ok:false}));
 if(r.ok!==false)load();else toast('删除失败',false);
}
async function ciLearn(src,name){
 const who=await dlgPrompt({title:'学习「'+name+'」',body:'要让机器人重点学习谁的说话风格？<br>留空 = 学习整体氛围与主要说话人。',placeholder:'说话人名字（可留空）',okText:'开始学习'});
 if(who===null)return;
 toast('机器人正在消化记录（约 30-90 秒）…');
 const r=await api('/api/chatimport/learn',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source:src,session:name,who:who||''})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'学习失败',false);return}
 const ps=await api('/api/personas').catch(()=>({personas:[]}));
 const exist=(ps.personas||[]).map(x=>x.name);
 const suggest=r.persona_name||'';
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog" style="max-width:640px"><h3>学习结果 → 人设草稿</h3><div class="dlg-body">'
 +'<div class="k" style="margin-bottom:4px">人设名'+(exist.includes(suggest)?'（<b style="color:var(--err)">与现有人设重名，保存将覆盖</b>）':'')+'</div><input id="ci-pname" value="'+esc(suggest)+'" style="width:60%">'
 +'<div class="k" style="margin:8px 0 4px">人设卡正文（可编辑）</div><textarea id="ci-ptext" rows="12" style="width:100%;resize:vertical;font-size:13px">'+esc(r.persona)+'</textarea>'
 +'<div class="k" style="margin:8px 0 4px">候选记忆（勾选后写入长期记忆；需填关联对象）</div><div id="ci-mems" style="max-height:140px;overflow:auto">'+(r.memories||[]).map((x,i)=>'<label style="display:flex;gap:6px;align-items:flex-start;margin:3px 0"><input type="checkbox" checked data-i="'+i+'"> <span class="k">'+esc(x)+'</span></label>').join('')+'</div>'
 +'<div style="display:flex;gap:8px;margin-top:8px;align-items:center"><span class="k" style="flex:none">记忆关联</span><input id="ci-mid" placeholder="QQ号/群号（不填则不写记忆）" style="flex:1"></div>'
 +'</div><div class="dlg-btns"><button class="act ghost">取消</button><button class="act">保存人设</button></div></div>';
 document.body.appendChild(m);
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onclick=e=>{if(e.target===m)close()};
 m.querySelector('.dlg-btns .act').onclick=async()=>{
  const pname=document.getElementById('ci-pname').value.trim();
  const ptext=document.getElementById('ci-ptext').value.trim();
  if(!pname||ptext.length<20){toast('人设名与正文不能为空/过短',false);return}
  if(exist.includes(pname)){
   const old=(ps.personas||[]).find(x=>x.name===pname);
   if(!await dlgConfirm({title:'覆盖人设「'+pname+'」',body:'已存在同名的人设卡（'+((old&&old.notes)||'')+'…）。<br><b>覆盖后旧内容将丢失，确定？</b>',okText:'覆盖保存',danger:true}))return;
  }
  const sv=await api('/api/personas/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:pname,text:ptext})}).catch(()=>({ok:false}));
  if(sv.ok===false){toast('人设保存失败',false);return}
  toast('人设「'+pname+'」已保存（人设页可启用）');
  const mid=document.getElementById('ci-mid').value.trim();
  const picked=[...document.querySelectorAll('#ci-mems input:checked')].map(cb=>(r.memories||[])[+cb.dataset.i]).filter(Boolean);
  if(mid&&/^\d{5,12}$/.test(mid)&&picked.length){
   for(const t of picked){await api('/api/memory/add',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({scope:'contact',id:mid,text:t})}).catch(()=>{})}
   toast('已写入 '+picked.length+' 条记忆');
  }
  close();load()};
}
async function biliRun(){
 const r=await api('/api/bili/run',{method:'POST'}).catch(e=>({ok:false,error:e}));
 if(r.ok===false){toast(r.error||'触发失败',false);return}
 toast('已在后台刷一轮，稍后看运行日志 AGENT_BILI_*')}
async function editMemo(idx){
 const d=await api('/api/memory');
 const it=(d.items||[]).find(x=>x.idx===idx);if(!it)return;
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog"><h3>编辑记忆</h3>'
  +'<div class="dlg-body">修改这条记忆的类型、对象或内容，保存后机器人下一轮对话即用新记忆。</div>'
  +'<div style="display:flex;gap:8px;margin-top:12px;align-items:center">'
  +'<select class="mini"><option value="group" '+(it.scope==='group'?'selected':'')+'>群</option><option value="contact" '+(it.scope==='contact'?'selected':'')+'>联系人</option></select>'
  +'<input value="'+esc(String(it.id))+'" placeholder="群号/QQ号" style="width:130px">'
  +'</div><textarea rows="4" style="width:100%;margin-top:10px;resize:vertical" maxlength="300">'+esc(it.text)+'</textarea>'
  +'<div class="dlg-btns"><button class="act ghost">取消</button><button class="act">保存</button></div></div>';
 document.body.appendChild(m);
 const sel=m.querySelector('select'),cid=m.querySelector('input'),ta=m.querySelector('textarea');
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  if(!/^\d{5,12}$/.test(cid.value.trim())||!ta.value.trim()){toast('对象需为群号/QQ号，内容不能为空',false);return}
  close();
  const r=await saveKV('/api/memory/update',{idx:+idx,scope:sel.value,id:cid.value.trim(),text:ta.value.trim()},'记忆已更新（即时生效）');
  if(r.ok!==false)load()};
 m.onclick=e=>{if(e.target===m)close()};
 m.onkeydown=e=>{if(e.key==='Escape')close()};
 setTimeout(()=>{ta.focus()},30)}
async function delMemo(idx){
 if(!await dlgConfirm({title:'删除记忆',body:'删除这条记忆？机器人将不再记得此事（不可恢复）。',okText:'删除',danger:true}))return;
 const r=await saveKV('/api/memory/delete',{idx:+idx},'记忆已删除（即时生效）');
 if(r.ok!==false)load()}
async function addMemo(){
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog"><h3>手动新增记忆</h3>'
  +'<div class="dlg-body">给指定群或联系人写入一条记忆，机器人与其对话时会记得。例如：选群 → 输入群号 →「周三有小组作业讨论」。</div>'
  +'<div style="display:flex;gap:8px;margin-top:12px;align-items:center">'
  +'<select class="mini"><option value="group">群</option><option value="contact">联系人</option></select>'
  +'<input placeholder="群号/QQ号" style="width:130px">'
  +'</div><textarea rows="3" style="width:100%;margin-top:10px;resize:vertical" maxlength="300" placeholder="记忆内容（不超过300字）"></textarea>'
  +'<div class="dlg-btns"><button class="act ghost">取消</button><button class="act">写入</button></div></div>';
 document.body.appendChild(m);
 const sel=m.querySelector('select'),cid=m.querySelector('input'),ta=m.querySelector('textarea');
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  if(!/^\d{5,12}$/.test(cid.value.trim())||!ta.value.trim()){toast('对象需为群号/QQ号，内容不能为空',false);return}
  close();
  const r=await saveKV('/api/memory/add',{scope:sel.value,id:cid.value.trim(),text:ta.value.trim()},'记忆已写入（即时生效）');
  if(r.ok!==false)load()};
 m.onclick=e=>{if(e.target===m)close()};
 m.onkeydown=e=>{if(e.key==='Escape')close()};
 setTimeout(()=>cid.focus(),30)}
async function clearMem(){if(!await dlgConfirm({title:'清空记忆流水',body:'确认清空记忆流水？此操作不可恢复。',okText:'清空',danger:true}))return;await api('/api/memory/clear',{method:'POST'});toast('记忆流水已清空');load()}
let _curPool=null;
let _stPools=[];
let _stPoolCount=0;
async function vStickers(){
 const d=await api('/api/stickers');
 const pools=d.pools||[{id:'_global',label:'通用库'}];
 let cur=_curPool&&pools.find(x=>x.id===_curPool)?_curPool:null;
 if(!cur)cur=(d.pools&&d.pools.find(x=>x.id===(d.pool||'_global')))?(d.pool||'_global'):(d.fav_pool||'_global');
 _curPool=cur;_stPools=pools;
 const sel=pools.map(x=>`<option value="${esc(x.id)}" ${x.id===cur?'selected':''}>${esc(x.label)}</option>`).join('');
 const others=pools.filter(x=>x.id!==cur);
 const selOther=others.map(x=>`<option value="${esc(x.id)}">${esc(x.label)}</option>`).join('');
 const items=_curPool===(d.pool||'_global')?d.items:(await api('/api/stickers?pool='+encodeURIComponent(cur))).items;
 const rows=stickerRows(items||[],cur);
 _stPoolCount=(items||[]).length;
 const rv=await api('/api/reply-config').catch(()=>({}));
 const ratePct=Math.round(((typeof rv.sticker_rate_prob==='number'?rv.sticker_rate_prob:0.3))*100);
 const menuCap=(typeof rv.sticker_menu_cap==='number'&&rv.sticker_menu_cap>0)?rv.sticker_menu_cap:0;
 $('#view').innerHTML=head('表情包分库管理：机器人选表情 = 当前人设库 + 通用库 + QQ收藏库（收藏库可开关）')+
 `${d.fav_pool?`<div class="card"><label class="master"><input type="checkbox" ${d.fav_enabled!==false?'checked':''} onchange="toggleFavPool(this.checked)">
  <span><b>QQ收藏表情参与回复</b><div class="k" style="margin-top:3px">关闭后机器人选表情时只用人设库和通用库；收藏库数据与同步功能保留，随时可再开启（下一轮回复即生效）</div></span></label></div>`:''}
 <div class="card"><label class="master"><input type="checkbox" id="srateon" ${rv.sticker_rate_enabled?'checked':''} onchange="saveStickerRate(this.checked)">
  <span><b>表情包使用频率</b><div class="k" style="margin-top:3px">开启后按概率随语境使用表情包：没掷中的消息不提供表情菜单、也不会发表情（主人明确要表情时不受这个概率限制）。<b id="srateval">${ratePct}%</b>（100%也不保证每句都发——没有贴合语境的表情宁可不发）</div></span></label>
  <div id="sratectl" style="display:flex;gap:8px;align-items:center;margin-top:8px;${rv.sticker_rate_enabled?'':'opacity:.45'}">
   <input type="range" id="srateslide" min="0" max="100" value="${ratePct}" style="flex:1" ${rv.sticker_rate_enabled?'':'disabled'} oninput="stickerRatePaint(this.value)" onchange="saveStickerRate(undefined,this.value)">
   <input type="number" id="sratenum" min="0" max="100" value="${ratePct}" style="width:64px" ${rv.sticker_rate_enabled?'':'disabled'} oninput="stickerRatePaint(this.value)" onchange="saveStickerRate(undefined,this.value)">
  </div>
  <div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line);display:flex;gap:8px;align-items:center">
   <span class="k">每库最多注入：<input type="number" id="smenucap" min="0" max="200" value="${menuCap}" style="width:64px" onchange="saveStickerMenuCap(this)"> 张（0 = 不限，库里有多少给模型看多少）</span>
  </div></div>
 <div class="card">
 <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
  <select id="stpool">${sel}</select>
  <input id="sttags" placeholder="标签（中英文逗号、顿号、空格分隔均可）" style="width:180px">
  <input id="stdesc" placeholder="描述" style="width:160px">
  <label style="margin:0"><input type="file" id="stfile" accept=".jpg,.jpeg,.png,.gif,.webp,.bmp" multiple></label>
  <button class="act" style="margin:0" onclick="uploadStickers()">上传到当前库</button>
  <button class="act ghost" style="margin:0" onclick="syncQQ()">同步 QQ 收藏表情到当前库</button>
  <span style="display:inline-flex;gap:6px;align-items:center">
   <span class="k">同步当前表情库到：</span>
   <select id="stsyncto">${selOther}</select>
   <button class="act ghost" style="margin:0" ${others.length?'':'disabled'} onclick="syncPools()">同步</button>
   ${others.length?'':'<span class="k">没有其他表情库</span>'}
  </span>
 </div>
 <table style="margin-top:14px"><tr><th>预览</th><th>ID</th><th>备注</th><th>标签</th><th>使用</th><th>操作</th></tr>${rows||'<tr><td colspan=6 class="k">库为空</td></tr>'}</table></div>`;
 $('#stpool').onchange=()=>{_curPool=$('#stpool').value;loadStickerPool(_curPool)};
}
function stickerRows(items,pool){
 return items.map(s=>`<tr>
  <td><img src="/api/stickers/thumb?pool=${encodeURIComponent(pool)}&id=${s.id}&tk=${encodeURIComponent(UI_TOKEN)}" style="height:44px;max-width:64px;object-fit:contain;border-radius:6px;background:var(--tint)" loading="lazy" onerror="this.style.visibility='hidden'"></td>
  <td class="mono">${esc(String(s.id))}</td><td>${esc(s.desc||'')}</td><td>${esc((s.tags||[]).join(', '))}</td><td class="mono">用过${s.uses||0}次</td>
  <td><button class="act ghost" style="margin:0" onclick="editSticker(${s.id},'${esc(pool)}')">备注</button>
  <button class="act ghost danger" style="margin:0" onclick="delSticker(${s.id},'${esc(pool)}')">删除</button></td></tr>`).join('');
}
async function loadStickerPool(pool){const r=await api('/api/stickers?pool='+encodeURIComponent(pool));
 _stPoolCount=(r.items||[]).length;
 document.querySelector('#view table').innerHTML='<tr><th>预览</th><th>ID</th><th>备注</th><th>标签</th><th>使用</th><th>操作</th></tr>'+(stickerRows(r.items||[],pool)||'<tr><td colspan=6 class="k">库为空</td></tr>');}
async function uploadStickers(){
 const files=$('#stfile').files;if(!files.length){toast('请先选择图片',false);return}
 const pool=$('#stpool').value;const tags=$('#sttags').value;const desc=$('#stdesc').value;let okN=0,failN=0;
 for(const f of files){
  try{
   const b64=await new Promise((res,rej)=>{
    const rd=new FileReader();
    rd.onload=()=>{try{
      const url=String(rd.result);const b64part=url.slice(url.indexOf(',')+1);
      res(b64part);
     }catch(e){rej(e)}};
    rd.onerror=()=>rej(rd.error||new Error('读取失败'));
    rd.readAsDataURL(f);
   });
   const r=await api('/api/stickers/upload',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({pool,filename:f.name,data_b64:b64,tags,desc})});
   if(r.ok)okN++;else{failN++;toast('上传失败: '+(r.error||'')+'（'+f.name+'）',false)}
  }catch(e){failN++;toast('读取失败: '+f.name,false)}
 }
 if(okN)toast('已上传 '+okN+' 张到 '+(pool==='_global'?'通用库':pool)+(failN?('，失败 '+failN):''));
 load();
}
async function editSticker(id,pool){
 const r=await api('/api/stickers?pool='+encodeURIComponent(pool));
 const it=(r.items||[]).find(x=>x.id===id);if(!it)return;
 const desc=await dlgPrompt({title:'编辑表情 · 备注',body:'备注（给机器人的使用提示，可留空）：\n例如：对方难过时发的安慰图 / 胜利嘲讽专用',value:it.desc||'',okText:'下一步'});
 if(desc===null)return;
 const tagsStr=await dlgPrompt({title:'编辑表情 · 标签',body:'标签（中英文逗号/顿号/空格分隔均可；点取消=保持原标签不动）：\n例如：开心,猫猫',value:(it.tags||[]).join(','),okText:'保存'});
 const body={pool,id,desc:desc};
 if(tagsStr!==null)body.tags=tagsStr.split(/[,，]/).map(x=>x.trim()).filter(Boolean);
 const res=await api('/api/stickers/update',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify(body)});
 toast(res.ok?'已保存，机器人下次选表情即可感知':'保存失败: '+(res.error||''),res.ok===false);load();
}
async function delSticker(id,pool){if(!await dlgConfirm({title:'删除表情',body:'删除表情包 #'+id+'？',okText:'删除',danger:true}))return;await api('/api/stickers/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:+id,pool})});toast('已删除');load()}
async function toggleFavPool(on){const r=await api('/api/stickers/fav-toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:on})});toast(r.ok?(on?'QQ收藏表情已启用（已生效，参与选表情）':'QQ收藏表情已停用（已生效）'):'保存失败: '+(r.error||''),r.ok!==false);load()}
async function syncQQ(){
 toast('同步中：拉取收藏表情并下载（可能需要几十秒）…');
 try{
  const r=await api('/api/stickers/sync-qq',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pool:$('#stpool').value,count:100})});
  toast(r.ok?('同步完成：新增 '+r.added+' 张（拉取 '+r.fetched+'，失败 '+r.failed+'，重复自动跳过）'):('同步失败: '+(r.error||'')),r.ok!==false);load();
 }catch(e){toast('同步失败: '+e,false)}
}
function stPoolLabel(id){const p=(_stPools||[]).find(x=>x.id===id);return p?p.label:(id==='_global'?'通用库':id)}
async function syncPools(){
 const from=_curPool,to=$('#stsyncto').value;
 if(!to||to===from){toast('没有其他表情库',false);return}
 const n=_stPoolCount;
 if(!await dlgConfirm({title:'同步表情库',body:'把「'+esc(stPoolLabel(from))+'」里的 '+n+' 张表情复制到「'+esc(stPoolLabel(to))+'」？内容相同的会跳过，不会删除或覆盖「'+esc(stPoolLabel(to))+'」里的任何表情。',okText:'同步'}))return;
 // 照 QQ/微信导出的做法接进度卡：POST 立即回 {task:id}，卡片轮询到结束；
 // 失败（含参数不合法/目标库不存在）在卡片上如实显示
 const r=await runTask('同步表情库','/api/stickers-sync',{from,to});
 if(r&&r.ok!==false){
  toast('已复制 '+r.copied+' 张到「'+stPoolLabel(to)+'」，跳过 '+r.skipped+' 张（已存在）'+(r.missing?('，'+r.missing+' 张文件缺失已跳过'):''));
  load();
 }
}
function stickerRatePaint(v){
 v=Math.max(0,Math.min(100,parseInt(v)||0));
 $('#srateslide').value=v;$('#sratenum').value=v;
 const t=document.getElementById('srateval');if(t)t.textContent=v+'%';
}
function stickerRateEnable(on){
 const ctl=document.getElementById('sratectl');
 if(ctl)ctl.style.opacity=on?'1':'.45';
 ['srateslide','sratenum'].forEach(id=>{const el=document.getElementById(id);if(el)el.disabled=!on});
}
async function saveStickerRate(on,probPct){
 const body={};
 if(on!==undefined)body.sticker_rate_enabled=!!on;
 if(probPct!==undefined)body.sticker_rate_prob=Math.max(0,Math.min(100,parseInt(probPct)||0))/100;
 await saveKV('/api/reply-config',body,'表情包使用频率已保存（下一条消息生效）');
 if(on!==undefined)stickerRateEnable(on);
}
async function saveStickerMenuCap(el){
 const n=Math.max(0,Math.min(200,parseInt(el.value)||0));
 const r=await saveKV('/api/reply-config',{sticker_menu_cap:n},'每库注入上限已保存（下一条消息生效）');
 if(r&&r.ok!==false)el.value=n;   // 保存成功才把钳过的值写回：失败时框里保留原值，与失败提示一致
}
/* ---- 长任务进度卡：runTask(label, url, body) → 右下角任务卡轮询直至完成 ----
   后端约定：POST 返回 {task: id}；GET /api/task/status?id= → {phase,pct,msg,done,ok,result} */
const _PHASE_TXT={download:'下载',export:'导出',store:'解析入库',install:'安装',sync:'同步',backup:'备份',starting:'准备',done:'完成',error:'失败'};
function _phaseTxt(p){return _PHASE_TXT[p]||p||''}
async function runTask(label,url,body){
 let st=document.getElementById('taskbox');
 if(!st){st=document.createElement('div');st.id='taskbox';
  st.style.cssText='position:fixed;right:16px;bottom:16px;z-index:9999;max-width:340px';
  document.body.appendChild(st)}
 const card=document.createElement('div');card.className='card';
 card.style.cssText='margin-top:8px;box-shadow:0 4px 16px rgba(0,0,0,.25)';
 const t0=Date.now();
 card.innerHTML='<div class="k" style="display:flex;gap:8px;align-items:center"><b>'+esc(label)+'</b><span class="k taskphase" style="margin-left:auto"></span></div>'
 +'<div style="height:6px;border-radius:3px;background:var(--line);margin-top:8px;overflow:hidden"><div class="taskbar" style="height:100%;width:0%;border-radius:3px;background:var(--accent,#4a7dff);transition:width .4s"></div></div>'
 +'<div class="k taskmsg" style="margin-top:6px;font-size:12px"></div>';
 st.appendChild(card);
 const set=(phase,pct,msg)=>{card.querySelector('.taskbar').style.width=(pct||0)+'%';
  card.querySelector('.taskphase').textContent=_phaseTxt(phase)+(pct?' '+pct+'%':'')+' · '+Math.round((Date.now()-t0)/1000)+'s';
  if(msg)card.querySelector('.taskmsg').textContent=msg};
 set('starting',0,'');
 const r=await api(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false||!r.task){card.remove();return r}
 const tid=r.task;
 return new Promise(res=>{
  let miss=0;   // 连续查不到状态的次数（任务记录不在了，或界面服务没响应）
  const iv=setInterval(async()=>{
   const s=await api('/api/task/status?id='+encodeURIComponent(tid)).catch(()=>null);
   // 任务记录不在了（界面服务重启过、或被挤出最近几条）：连续 5 次查不到就
   // 停止轮询并在卡上说明，不再无限转圈
   if(!s||(s.ok===false&&!('done' in s))){if(++miss<5)return;
    clearInterval(iv);set('error',100,'任务记录查不到了（界面服务可能重启过）');
    setTimeout(()=>card.remove(),8000);res({ok:false,error:'任务记录查不到了（界面服务可能重启过）'});return}
   miss=0;
   if(!s.done){set(s.phase,s.pct,s.msg);return}
   clearInterval(iv);set(s.phase,100,s.ok?'完成':'失败：'+((s.result||{}).error||''));
   setTimeout(()=>card.remove(),s.ok?3500:8000);
   res(s.result||{ok:s.ok})
  },1200)})
}
load(); setInterval(()=>{if(TAB==='status')load()},10000);
</script></body></html>"""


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

    def _html(self, tk=""):
        token = ui_token()
        # strip：用户从记事本复制令牌常带末尾换行/空格，逐字比对会永远落锁
        page = PAGE.replace("__UITOKEN__", token if tk.strip() == token else "")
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
            return self._html(str(q.get("tk") or ""))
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
            return self._reply(200, {"ok": True, "keys": out})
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
        if u.path == "/api/shutdown":
            # 桌面应用退出时用：先回执再退出本进程（daemon/agent 是独立进程，不受影响）
            self._reply(200, {"ok": True, "bye": True})
            threading.Thread(target=lambda: (time.sleep(0.2), os._exit(0)),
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
    print(json.dumps({"admin_ui_ready": True, "url": "http://127.0.0.1:%d" % args.port,
                      "watchdog": True}, ensure_ascii=False), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
