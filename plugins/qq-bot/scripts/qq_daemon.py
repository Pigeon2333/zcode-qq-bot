#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_daemon.py — QQ 机器人守护进程（OneBot v11 连接器，零文件写入设计）

职责：
  1. 作为 WebSocket 客户端连接 OneBot v11 实现端（NapCat / LLOneBot 的正向 WS 端口）
  2. 接收 QQ 消息事件 -> 触发过滤 -> 写入内存收件箱(inbox)与内存历史
  3. 提供本地 HTTP 控制接口（仅绑定 127.0.0.1）：收件箱读取/确认、发消息、历史查询
  4. 结构化事件同步打印到 stdout（AGENT_EVENT: {json}），由启动方重定向落盘
  5. 纯 Python 标准库；WS 协议(RFC 6455)内置实现；本进程自身不写任何文件

设计说明：
  - 持久化职责分离：记忆/人设/风格卡/表情包仓库/消息日志落盘均由 ZCode agent
    （技能层）与 qqctl.py 承担；daemon 只维护进程生命周期内的内存状态，
    因此本文件不包含任何文件写入操作，天然无路径穿越与数据破坏面。
  - 发送图片仅接受位于约定数据目录（~/.zcode-qq-bot 下 cache/images、stickers）
    内的图片文件（resolve_media_file 白名单校验，防本机进程借接口外传任意文件）。
  - WS 客户端按 RFC 6455 校验握手：状态行 101、Upgrade/Connection 头、
    Sec-WebSocket-Accept（SHA-1 派生值，防握手降级与跨协议劫持）；入口对 URL 路径
    与令牌做可打印 ASCII 白名单，防换行混进握手请求行；帧层校验服务端帧不带掩码、
    不带扩展位，控制帧必须短小完整，心跳超时与分帧中途断流一律按断线重连处理。

用法：python qq_daemon.py [--ws-url ws://127.0.0.1:3001] [--port 39763] [--token xxx]
"""

import argparse
import base64
import errno
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import urllib.parse
import uuid
from collections import defaultdict, deque

from qq_common import IMG_FETCH_PER_DAY, IMG_FETCH_PER_MIN, econ_active, load_app_config, safe_api_host

DATA_DIR = os.environ.get("QQBOT_DATA_DIR") or os.path.join(
    os.path.expanduser("~"), ".zcode-qq-bot")
DATA_ROOT = os.path.realpath(DATA_DIR)
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
MEDIA_SUBDIRS = ("cache/images", "images", "stickers")  # 允许发送的图片所在数据目录子集（images=AI生成图）
AUDIO_SUBDIRS = ("cache/tts",)  # 允许发送的语音文件（TTS 引擎输出目录）
AUDIO_EXTS = {".mp3", ".wav", ".silk", ".amr", ".m4a"}
# 取图 / 收图的几个底层上限（2026-12-10 起集中在这里，取值与从前一致）。每分钟 /
# 每日的取图次数是设置项的默认值，在 qq_common.IMG_FETCH_PER_MIN / _PER_DAY
_WS_FRAME_MAX_BYTES = 16 * 1024 * 1024    # 协议端 WebSocket 单帧上限（超过按断线处理）
_IMG_DOWNLOAD_TIMEOUT = 25                # 借协议端下载一张图的超时（秒）
_IMG_CACHE_MAX_BYTES = 200 * 1024 * 1024  # 消息图片暂存目录的环形上限（超过按修改时间删最老的一批）
# 收件去重（WP-23）：真实 WS 路径上同一条消息事件到达两次时只处理一次（协议端
# 重投、同一条事件被推两遍——机器人会回两遍）。两个数是协议层的保险，不改变
# 机器人在正常情况下的任何表现（只挡重复到达的同一条事件），所以不是设置项。
_MSG_DEDUP_WINDOW = 300   # 同一条事件第二次到达仍被挡住的时间窗口（秒）；覆盖
#   协议端重启后短消息号从头再发、几分钟内新消息撞上重启前旧号的时段
_MSG_DEDUP_MAX = 4096     # 去重表条目上限，超限或过期删最老的一条，挡极端刷屏下的内存增长
# 图文合并·历史回捞的续接/指代词：触发的纯文字条自身无图时，命中这些词
# 说明对话正围着一张最近的图转（图在更早几条里），回看 5 分钟内最近带图
# 消息并入视觉输入。刻意不含"什么/啥"这类过于泛化的词，防误配；也刻意
# 不含"然后/它"——普通连接词/代词绝大多数句子都有，会把 180 秒内任何
# 人发的图都并进来。
_IMG_HIST_RE = re.compile(
    r"继续|重试|再来|接着|下一?[张个步]|这[张个]|那个"
    r"|图|照片|截图|看看|看下|咋样|怎么样")
GROUP_WHITELIST_PATH = os.path.realpath(os.path.join(DATA_DIR, "group_whitelist.json"))
PRIVATE_CONFIG_PATH = os.path.realpath(os.path.join(DATA_DIR, "private_config.json"))

DEFAULT_PRIVATE_CONFIG = {
    "enabled": False,        # 是否回应私信（默认关闭）
    "allow_all": True,       # 开启后：True=回复所有人；False=仅白名单
    "qq_whitelist": [],      # 私信白名单 QQ 号
    "typing_enabled": False,  # 私聊回复前显示「对方正在输入…」（拟真）
    "typing_seconds": 2,     # 显示时长秒（1-10）
}


def load_private_config_file():
    """读取私聊配置（模块级常量路径，由管理 UI 维护，daemon 只读）。

    文件不存在或格式异常时返回默认值（enabled=False，安全侧默认）。
    """
    try:
        with open(PRIVATE_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return dict(DEFAULT_PRIVATE_CONFIG)
    if not isinstance(data, dict):
        return dict(DEFAULT_PRIVATE_CONFIG)
    cfg = dict(DEFAULT_PRIVATE_CONFIG)
    cfg["enabled"] = bool(data.get("enabled", False))
    cfg["allow_all"] = bool(data.get("allow_all", True))
    wl = data.get("qq_whitelist")
    if isinstance(wl, list):
        cfg["qq_whitelist"] = [str(q).strip() for q in wl
                               if str(q).strip().isdigit()][:100]
    cfg["typing_enabled"] = bool(data.get("typing_enabled", False))
    try:
        cfg["typing_seconds"] = max(1, min(10, int(data.get("typing_seconds") or 2)))
    except (TypeError, ValueError):
        cfg["typing_seconds"] = 2
    return cfg
REPLY_CONFIG_PATH = os.path.realpath(os.path.join(DATA_DIR, "reply_config.json"))
# 群管模块配置（UI 维护）：{"groups": {gid: {sched_ban{on,mute_hhmm,unmute_hhmm},
# kw_recall_on, kw_recall[], kw_mute_on, kw_mute_words[], kw_mute_min, _state{}}}}
GROUP_ADMIN_PATH = os.path.realpath(os.path.join(DATA_DIR, "group_admin.json"))
GROUP_MODES_PATH = os.path.realpath(os.path.join(DATA_DIR, "group_reply_modes.json"))
# AI 互聊判定落盘（agent verify 结论的长期记忆）：{qq: {"kind": "human"|"bot", "ts": unix秒}}
# human 有效期 30 天、bot 7 天（见 BOTLOOP_VERDICT_TTL）；预判跳过是弱证据，不落盘。
BOTLOOP_VERDICTS_PATH = os.path.realpath(
    os.path.join(DATA_DIR, "botloop_verdicts.json"))
BOTLOOP_VERDICT_TTL = {"human": 30 * 86400, "bot": 7 * 86400}

_print_lock = threading.Lock()

DEFAULT_REPLY_CONFIG = {
    "reply_mode": "standard",       # standard | keyword | chat
    "keywords": [],                  # keyword 模式的关键词
    "chat_probability": 0.15,        # chat 模式：每条群消息的回复概率 0~1
    "chat_interesting": True,        # chat 模式：agent 按人设做感兴趣判定
    "chat_min_interval_sec": 45,     # chat 模式：两次主动搭话最小间隔
    # 悄悄降温（WP-02）：闸门要读的两个键（缺文件/坏值都落默认；
    # 反复撞线轮数/时间窗 2026-12-02 起固定为 3/30，不再读配置）
    "botloop_quiet_mode": False,     # 悄悄降温开关（默认关＝从前行为）
    "botloop_quiet_minutes": 15,     # 降温时长（钳 1–120）
}


def load_reply_config_file():
    """读取回复模式配置（模块级常量路径，由管理 UI 维护，daemon 只读）。"""
    try:
        with open(REPLY_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return dict(DEFAULT_REPLY_CONFIG)
    if not isinstance(data, dict):
        return dict(DEFAULT_REPLY_CONFIG)
    cfg = dict(DEFAULT_REPLY_CONFIG)
    mode = data.get("reply_mode")
    if mode in ("standard", "keyword", "chat"):
        cfg["reply_mode"] = mode
    kw = data.get("keywords")
    if isinstance(kw, list):
        cfg["keywords"] = [str(k).strip() for k in kw if str(k).strip()][:50]
    try:
        p = float(data.get("chat_probability", cfg["chat_probability"]))
        cfg["chat_probability"] = min(1.0, max(0.0, p))
    except (TypeError, ValueError):
        pass
    cfg["chat_interesting"] = bool(data.get("chat_interesting", True))
    try:
        sec = int(data.get("chat_min_interval_sec", cfg["chat_min_interval_sec"]))
        cfg["chat_min_interval_sec"] = max(0, min(sec, 3600))
    except (TypeError, ValueError):
        pass
    # 高峰降耗字段原样透传（判定在 qq_common.econ_active；后两项为旧字段兼容）
    # vision_enabled/vision_mode 必须透传：_decide_trigger 的纯图绕过
    # （all_prob 档）读这里——漏透传则绕过条件恒 False，纯图消息永远
    # 只能靠闲聊掷点进 agent（2026-11-11 实测：纯图 reason="" 直接落空）
    # risk_limit_image_fetch（及 per_min / per_day 上限）/ risk_human_pace 同理：
    # 管理台把风控设置写进 reply_config.json，_reply_config() 走本函数白名单
    # 透传，漏透传则用户改设置永不生效
    for k in ("econ_enabled", "econ_manual", "econ_start", "econ_end",
              "econ_days", "econ_workdays_only", "econ_mode_override",
              "econ_routes",
              "wait_gate_enabled", "burst_merge_enabled", "botloop_guard_enabled",
              "botloop_quiet_mode",
              "wait_follow_enabled",
              "text_img_merge_enabled",
              "bare_at_other_image_enabled",
              "vision_enabled", "vision_mode",
              "risk_limit_image_fetch",
              "risk_limit_image_fetch_per_min",
              "risk_limit_image_fetch_per_day",
              "risk_human_pace"):
        if k in data:
            cfg[k] = data[k]
    # 悄悄降温时长（WP-02）：daemon 闸门要读的键，坏值按默认
    # （反复撞线轮数/时间窗 2026-12-02 起固定为 3/30，不再读配置）
    # 等到了就接上后续内容（2026-12-03）：等待窗口秒数，坏值按默认
    # 艾特紧跟别人的图（WP-31，2026-12-17）：间隔秒数，钳 1–30，坏值按默认
    for _bk, _lo, _hi in (("botloop_quiet_minutes", 1, 120),
                          ("wait_follow_window_sec", 10, 600),
                          ("bare_at_other_image_sec", 1, 30)):
        _dv = {"botloop_quiet_minutes": 15,
               "wait_follow_window_sec": 60,
               "bare_at_other_image_sec": 5}[_bk]
        try:
            cfg[_bk] = max(_lo, min(_hi, int(data.get(_bk, _dv))))
        except (TypeError, ValueError):
            cfg[_bk] = _dv
    return cfg


def _img_fetch_limit(cfg, key, default, hi):
    """读取取图限频上限（0–hi 整数；0 = 该项不限；缺键/坏值/负数落默认；超上限按上限）。"""
    raw = cfg.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return default
    if v < 0:
        return default
    return min(v, hi)


def load_group_whitelist_file():
    """读取群白名单文件（模块级常量路径，由管理 UI 维护，daemon 只读）。

    返回 (entry, state, error)：state "ok"=正常读取；"missing"=文件不存在
    （从没配置过）；"bad"=文件存在但读不出来（非法 JSON/结构不对，error
    为一句原因）。entry 仅在 "ok" 时非 None，形如
    {"enabled": bool, "allow_all": bool, "groups": [...]}。
    """
    try:
        with open(GROUP_WHITELIST_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None, "missing", ""
    except (OSError, ValueError) as e:
        return None, "bad", "白名单文件读不出来: %s" % e
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        return None, "bad", "白名单文件结构不对（需为含 groups 列表的对象）"
    return {
        "enabled": bool(data.get("enabled", True)),
        "allow_all": bool(data.get("allow_all", False)),
        "groups": [str(g).strip() for g in data["groups"] if str(g).strip()],
    }, "ok", ""


def _fs_now():
    """file_sig 判「刚写完」窗口用的当前时间（秒）。
    独立成函数只为测试可打桩（把「现在」拨到文件修改时刻附近造窗口内/外，
    不依赖文件系统的时间戳分辨率）。"""
    return time.time()


_FILE_SIG_FRESH_SEC = 0.1   # 「刚写完不信签名」窗口宽度（约 100 毫秒）
_FILE_SIG_LOCK = threading.Lock()
_FILE_SIG_SEQ = {}          # 各路径在窗口内已发签名的递增序号


def file_sig(path):
    """配置文件变更签名（mtime_ns + size；文件不存在返回 None）。
    供各配置热加载做秒级失效：管理 UI 一保存，下一条消息即用新配置。

    「刚写完不信签名」窗口：文件的修改时间在最近约 100 毫秒内时，返回的
    签名追加一维每次调用递增的序号——同一文件、同样字节数、同一时间戳
    刻度内连写两次，第二次写完调用方也能判「变了」并重读（Windows 时间
    戳刻度粒度会吞掉同刻度内的连续写，2026-11-29 回归偶发红的根因）。
    窗口之外返回值与旧实现完全一致（稳定的两元组）。代价：文件刚写完的
    约 100 毫秒内调用方会多判一两次「变了」→ 多重读一次刚写的内容，无害。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    k = str(path)
    base = (st.st_mtime_ns, st.st_size)
    age = _fs_now() - st.st_mtime
    if not (0 <= age < _FILE_SIG_FRESH_SEC):
        with _FILE_SIG_LOCK:
            _FILE_SIG_SEQ.pop(k, None)   # 出窗即清，字典不随时间增长
        return base
    with _FILE_SIG_LOCK:
        n = _FILE_SIG_SEQ.get(k, 0) + 1
        _FILE_SIG_SEQ[k] = n
    return base + (n,)


def out(line):
    """线程安全地打印结构化行（stdout 由启动方重定向到日志文件）。
    行首带 [MM-DD HH:MM:SS] 时间戳（日期不能省：日志多天累积，无日期的
    历史行会和今天的混排，把已修复的旧故障当成现行——agent 侧已同步）。"""
    with _print_lock:
        print("[%s] %s" % (time.strftime("%m-%d %H:%M:%S"), line), flush=True)


def now_ts():
    return int(time.time())


def rand_int(lo, hi):
    """非加密场景随机数（打字延迟等）；敏感值一律使用 uuid4。"""
    if hi <= lo:
        return lo
    return lo + uuid.uuid4().int % (hi - lo + 1)


def resolve_media_file(file_path):
    """校验待发送的本地图片：扩展名白名单 + 必须位于数据目录约定子目录内。"""
    p = os.path.realpath(os.path.abspath(os.path.expanduser(str(file_path))))
    ext = os.path.splitext(p)[1].lower()
    if ext not in IMAGE_EXTS:
        raise ValueError("仅支持图片文件（%s），当前: %s" % (", ".join(sorted(IMAGE_EXTS)), ext))
    allowed = [os.path.realpath(os.path.join(DATA_DIR, sub)) for sub in MEDIA_SUBDIRS]
    if not any(p.startswith(r.rstrip("\\/") + os.sep) for r in allowed):
        raise ValueError("图片必须位于 %s 之下，拒绝访问: %s" % (", ".join(MEDIA_SUBDIRS), p))
    if not os.path.isfile(p):
        raise FileNotFoundError("文件不存在: %s" % p)
    return p


# ---------------------------------------------------------------------------
# WebSocket 客户端（RFC 6455 子集：text 帧 + ping/pong/close，客户端帧必掩码）
# ---------------------------------------------------------------------------

class WSClient:
    def __init__(self, url, token="", on_event=None, on_status=None,
                 idle_timeout=120, token_file=None, on_401=None):
        self.url = url
        # 展示用的安全地址（scheme://host[:port]+路径，不含查询串与用户信息）：
        # /status 会经管理台原样转给页面，外部协议端的地址可能把访问令牌写在
        # 查询串里（?access_token=…）——展示值一律取这里，不取 self.url 原值。
        # 连接入口校验通过后在 connect() 里重算；解析不了时为 ""（宁可不显示）。
        self._safe_url = self._safe_url_of(url)
        self.token = token
        # token 热加载：NapCat 换 token 后外部同步进 ws_token 文件，
        # 每次握手前重读，无需重启 daemon
        self.token_file = token_file
        self.on_401 = on_401
        self.on_event = on_event or (lambda ev: None)
        self.on_status = on_status or (lambda st, detail: None)
        self.idle_timeout = idle_timeout
        self.sock = None
        self.connected = False
        self.last_error = None  # 最近一次断开的异常对象（_on_ws_status 分类用）
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._initial_buf = b""

    def refresh_token(self):
        if not self.token_file:
            return
        try:
            with open(self.token_file, "r", encoding="utf-8") as f:
                t = f.read().strip()
            if t:
                self.token = t
        except OSError:
            pass

    @staticmethod
    def _safe_url_of(url):
        """从 url 算展示用的安全地址：scheme://host[:port]+路径，不含查询串、
        不含用户信息。解析不了（无 scheme / 无主机 / 端口非法）返回 None，
        调用方按空串展示——绝不把带令牌的原文回传给页面。"""
        try:
            p = urllib.parse.urlsplit(str(url or ""))
            port = p.port
        except ValueError:
            return None
        if not p.scheme or not p.hostname:
            return None
        host = "[%s]" % p.hostname if ":" in p.hostname else p.hostname
        netloc = host if port is None else "%s:%d" % (host, port)
        return "%s://%s%s" % (p.scheme, netloc, p.path)

    @property
    def safe_url(self):
        """展示地址（status 的 ws_url 字段取这里）：无查询串、无用户信息。"""
        return self._safe_url or ""

    def connect(self):
        self.refresh_token()
        p = urllib.parse.urlsplit(self.url)
        if p.scheme not in ("ws", "wss"):
            raise ValueError("ws_url 必须是 ws:// 或 wss://")
        if p.username is not None or p.password is not None or p.fragment:
            raise ValueError("OneBot WebSocket URL 不允许携带用户信息或片段")
        host = p.hostname or "127.0.0.1"
        port = p.port or (443 if p.scheme == "wss" else 80)
        # 请求行与令牌都要拼进握手请求头，混进空格/换行/非 ASCII 会注入或打散
        # HTTP 头：入口先做字符白名单。查询串可能带 access_token，异常文案一律
        # 不回显 URL 与令牌内容。
        path = p.path or "/"
        if p.query:
            path += "?" + p.query
        if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in path):
            raise ValueError("OneBot WebSocket URL 路径含有空格或非 ASCII 字符，需要先做 URL 编码")
        if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in self.token):
            raise ValueError("OneBot WebSocket 令牌只允许可打印 ASCII 字符")
        # 入口校验都通过：重算展示用的安全地址（构造时可能还没有合法值）
        self._safe_url = self._safe_url_of(self.url)
        raw = socket.create_connection((host, port), timeout=10)
        try:
            if p.scheme == "wss":
                ctx = ssl.create_default_context()
                raw = ctx.wrap_socket(raw, server_hostname=host)
            leftover = self._handshake(raw, p, host, port)
        except BaseException:
            # 失败路径先关底层 socket 再把异常交给上层重连（原先握手失败不关，
            # socket 泄漏到下一轮）
            try:
                raw.close()
            except OSError:
                pass
            raise
        if self._stop.is_set():
            try:
                raw.close()
            except OSError:
                pass
            raise ConnectionError("stopping")
        self.sock = raw
        self.connected = True
        self.last_error = None  # 连上了：上一次断开的原因不再算数
        self._initial_buf = leftover
        # detail 只到 host:port：路径与查询串（可能带 token）不进日志与回调
        self.on_status("connected", "%s://%s:%d" % (p.scheme, host, port))

    def _handshake(self, raw, p, host, port):
        """发握手请求并按 RFC 6455 校验响应，返回头部之后的剩余字节。"""
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = p.path or "/"
        if p.query:
            path += "?" + p.query
        headers = [
            "GET %s HTTP/1.1" % path,
            "Host: %s:%d" % (("[%s]" % host) if ":" in host else host, port),
            "Upgrade: websocket",
            "Connection: Upgrade",
            "Sec-WebSocket-Key: %s" % key,
            "Sec-WebSocket-Version: 13",
        ]
        if self.token:
            headers.append("Authorization: Bearer %s" % self.token)
        raw.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = raw.recv(4096)
            if not chunk:
                raise ConnectionError("握手阶段连接断开")
            resp += chunk
            if len(resp) > 65536:
                raise ConnectionError("握手响应过大")
        head, _, leftover = resp.partition(b"\r\n\r\n")
        status_line, *header_lines = head.decode("latin-1").split("\r\n")
        parts = status_line.split()
        if len(parts) < 2 or parts[0] != "HTTP/1.1" or parts[1] != "101":
            # 只回三位状态码，不把对端状态行原文放进异常
            code = parts[1] if len(parts) > 1 and parts[1].isdigit() else "invalid"
            raise ConnectionError("WS 握手被拒绝: %s" % code)
        resp_headers = {}
        for line in header_lines:
            name, sep, value = line.partition(":")
            if not sep:
                raise ConnectionError("WS 握手响应头无效")
            resp_headers.setdefault(name.lower(), []).append(value.strip())
        for name, expected in (("Upgrade", "websocket"), ("Connection", "upgrade")):
            values = [part.strip().lower()
                      for item in resp_headers.get(name.lower(), [])
                      for part in item.split(",")]
            if expected not in values:
                raise ConnectionError("WS 握手响应缺少 %s 头" % name)
        expected_accept = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if resp_headers.get("sec-websocket-accept") != [expected_accept]:
            raise ConnectionError("WS 握手响应 Sec-WebSocket-Accept 无效")
        return leftover

    def _read_exact(self, n):
        buf = bytearray(self._initial_buf[:n])
        self._initial_buf = self._initial_buf[n:]
        while len(buf) < n:
            try:
                chunk = self.sock.recv(n - len(buf))
            except socket.timeout as exc:
                if buf:
                    # 半帧中途断流不能当空闲：帧界已错位，继续读只会错到别处
                    raise ConnectionError("WS 在分帧中途超时") from exc
                raise
            if not chunk:
                raise ConnectionError("连接断开")
            buf.extend(chunk)
        return bytes(buf)

    def _recv_frame(self):
        b1, b2 = self._read_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if b1 & 0x70 or masked or opcode not in (0, 1, 2, 8, 9, 10):
            # RFC 6455：服务端→客户端的帧不掩码、不用扩展、opcode 只许
            # 数据帧(0/1/2)与控制帧(8/9/10)——违反即协议错位，立即断线
            raise ConnectionError("WS 服务端帧无效")
        if opcode >= 8 and (not fin or length > 125):
            raise ConnectionError("WS 控制帧无效")
        if length == 126:
            length = int.from_bytes(self._read_exact(2), "big")
        elif length == 127:
            length = int.from_bytes(self._read_exact(8), "big")
        if length > _WS_FRAME_MAX_BYTES:
            raise ConnectionError("帧过大(%d)" % length)
        payload = self._read_exact(length) if length else b""
        return fin, opcode, payload

    def _send_frame(self, opcode, payload):
        if not self.connected or not self.sock:
            raise ConnectionError("未连接")
        mask = os.urandom(4)
        length = len(payload)
        if length < 126:
            header = bytes([0x80 | opcode, 0x80 | length])
        elif length < 65536:
            header = bytes([0x80 | opcode, 0x80 | 126]) + length.to_bytes(2, "big")
        else:
            header = bytes([0x80 | opcode, 0x80 | 127]) + length.to_bytes(8, "big")
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._send_lock:
            self.sock.sendall(header + mask + masked)

    def send_text(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def send_pong(self, payload=b""):
        self._send_frame(0xA, payload)

    def send_ping(self):
        self._send_frame(0x9, b"hb")

    def recv_message(self):
        """聚合分片返回一条消息（text），自动应答 ping。空闲满 idle_timeout 发一次
        ping 并转入「在等回应」；再空闲一轮仍一帧未到即心跳超时，按断线重连。"""
        parts = []
        total = 0
        awaiting_pong = False
        while True:
            if self._stop.is_set():
                raise ConnectionError("stopping")
            if not self.sock:
                raise ConnectionError("socket 已复位，走重连")
            self.sock.settimeout(max(1.0, self.idle_timeout))
            try:
                fin, opcode, payload = self._recv_frame()
            except socket.timeout:
                if awaiting_pong:
                    raise ConnectionError("OneBot WebSocket 心跳超时")
                self.send_ping()
                awaiting_pong = True
                continue
            awaiting_pong = False    # 任何一帧到达都算对端活着，清掉「在等回应」
            if opcode == 0x8:
                raise ConnectionError("对端关闭连接")
            if opcode == 0x9:
                self.send_pong(payload)
                continue
            if opcode == 0xA:
                continue
            if opcode != 0x0:
                if parts:
                    raise ConnectionError("WS 收到未结束分片中的新消息")
                parts = [payload]
                total = len(payload)
            else:
                if not parts:
                    raise ConnectionError("WS 收到缺少起始帧的分片")
                parts.append(payload)
                total += len(payload)
            if total > _WS_FRAME_MAX_BYTES:
                raise ConnectionError("WS 消息过大")
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        self._stop.set()
        try:
            # 只有真连着才发 close 帧（码 1000）：原先先把 connected 置假，
            # _send_frame 直接拒发，close 帧从来没出去过
            if self.connected and self.sock:
                self._send_frame(0x8, (1000).to_bytes(2, "big"))
        except (OSError, AttributeError):
            # AttributeError：另一线程刚好 reset() 把 sock 置空——这次 close 帧
            # 发不出去就算了（连接本来就在断）
            pass
        self.reset()

    def reset(self):
        """硬复位：断开当前 socket（不置 _stop），让 run_forever 走重连。
        用于「半死连接」：TCP 在但对端既不响应动作也不推事件。"""
        try:
            if self.sock:
                self.sock.close()
        except OSError:
            pass
        self.sock = None   # 置空，避免后续对已关 socket 操作（10038 风暴）
        self.connected = False

    def run_forever(self):
        """阻塞式：连接 -> 收事件 -> 断线自动重连（指数退避，上限 60s）。
        循环体任何一处抛异常都不允许带崩接收线程（L7）：动作超时清理回包表
        与回包到达撞上时，查询回包表会抛 KeyError——旧实现直接把线程带崩，
        进程和端口都还在，看起来活着却永远收不到消息。连接层故障仍走
        外层重连（连接关闭按现有逻辑处理，不记 WS_RX_ERROR）。"""
        backoff = 1
        while not self._stop.is_set():
            try:
                self.connect()
                backoff = 1
                while not self._stop.is_set():
                    try:
                        text = self.recv_message()
                    except (ConnectionError, OSError, ValueError, ssl.SSLError):
                        raise    # 连接层故障 → 外层按现有逻辑重连
                    except Exception as e:
                        # recv 侧其余异常同样是连接已坏（如 reset() 竞态把
                        # sock 置 None 后的 AttributeError）：记一条后包装成
                        # 连接错误交给既有重连路径——线程不退、也不原地空转
                        out("AGENT_LOG {\"msg\": \"WS_RX_ERROR\", \"detail\": %s}"
                            % json.dumps(repr(e)[:120]))
                        raise ConnectionError("recv_broken: %s" % e)
                    try:
                        ev = json.loads(text)
                    except ValueError:
                        out("AGENT_LOG {\"msg\": \"non_json_frame\"}")
                        continue
                    except Exception as e:
                        # 解析侧其余异常（如超深嵌套的 RecursionError）只弃这一帧
                        out("AGENT_LOG {\"msg\": \"WS_RX_ERROR\", \"detail\": %s}"
                            % json.dumps(repr(e)[:120]))
                        continue
                    try:
                        self.on_event(ev)
                    except Exception as e:
                        # 分发抛任何异常都不允许带崩接收线程（L7）：记日志后
                        # 继续收下一帧
                        out("AGENT_LOG {\"msg\": \"WS_RX_ERROR\", \"detail\": %s}"
                            % json.dumps(repr(e)[:120]))
                        continue
            except (ConnectionError, OSError, ValueError, ssl.SSLError) as e:
                self.connected = False
                self.last_error = e  # 原样留给状态回调分类（文案只从类名来，不带地址）
                self.on_status("disconnected", str(e))
                if self._stop.is_set():
                    break
                out("AGENT_LOG {\"msg\": \"ws_disconnected\", \"detail\": %s}" % json.dumps(str(e), ensure_ascii=False))
                # 精确匹配整句文案：子串包含会把 4401 这类状态码也当成令牌不一致
                if str(e).endswith("握手被拒绝: 401") and self.on_401:
                    # NapCat 侧 token 与我们不一致（重登/WebUI 改配置后常见）：
                    # 请管理台跑一次 token 同步（采纳 NapCat 的新值），下次重连即通
                    try:
                        self.on_401()
                    except Exception:
                        pass
                if self._stop.wait(backoff):
                    break
                backoff = min(backoff * 2, 60)
            finally:
                self.connected = False
                try:
                    if self.sock:
                        self.sock.close()
                except OSError:
                    pass


def ws_error_kind(exc):
    """连接层异常 → 断开原因分类（/status 的 ws_error 字段）。

    分类供两处消费：管理台状态页的掉线横幅（qq_admin_ui vStatus 的 _wsErrCn 表）
    与看门狗 detail 短语（_wd_check_once）——界面上每句原因都来自这里的某个
    取值，对应关系如下：
      config         入口校验拒绝（ws_url/ws_token 格式不对，connect 抛 ValueError）
                     → 界面说「协议端的地址或令牌格式不对」
      authentication 握手被 401/403 拒 → 界面说「令牌不一致」
      tls            证书校验失败（ssl.SSLError）→ 界面说「证书校验没通过」
      refused        端口不通（协议端没在跑）→ 界面说「协议端没有在运行」
      timeout        连接或读取超时 → 界面说「连接协议端超时」
      handshake      其余握手失败 → 界面说「这个地址可能不是 OneBot 的 WebSocket 服务」
      connection     其余断开 → 界面维持「未连接」原文案，不解释原因
    返回 None 表示不算故障：主动停止（"stopping"）或拿不到异常对象，界面不换文案。
    """
    if exc is None:
        return None
    # tls 必须排在 config 前面：证书校验失败（SSLCertVerificationError）同时是
    # SSLError 和 ValueError 的子类，先判 ValueError 会把它归成「地址或令牌格式不对」
    if isinstance(exc, ssl.SSLError):
        return "tls"
    if isinstance(exc, ValueError):
        return "config"
    s = str(exc)
    if s.startswith(("WS 握手被拒绝: 401", "WS 握手被拒绝: 403")):
        return "authentication"
    if isinstance(exc, ConnectionRefusedError):
        return "refused"
    if isinstance(exc, socket.timeout):
        return "timeout"
    if s in ("OneBot WebSocket 心跳超时", "WS 在分帧中途超时"):
        # 连上以后对端不再应答、或一帧收到一半停住：WSClient 把这两种读超时包成
        # 带固定文案的 ConnectionError，界面按「超时」解释
        return "timeout"
    if s.startswith(("WS 握手", "握手")):
        return "handshake"
    if s == "stopping":
        return None
    return "connection"


# ---------------------------------------------------------------------------
# OneBot 消息段解析
# ---------------------------------------------------------------------------

import re  # noqa: E402

CQ_CODE_RE = re.compile(r"\[CQ:(?P<type>[a-zA-Z0-9_.-]+)(?P<params>[^\]]*)\]")


def parse_cq_params(s):
    out = {}
    for kv in re.findall(r",([A-Za-z0-9_.-]+)=((?:[^,\\]|\\.)*)", "," + s):
        out[kv[0]] = kv[1].replace("\\,", ",").replace("\\\\", "\\").replace("&amp;", "&")
    return out


def segments_of(message):
    """OneBot message 字段兼容 array / CQ 码字符串两种形态。"""
    if isinstance(message, list):
        return message
    if isinstance(message, str):
        segs = []
        pos = 0
        for m in CQ_CODE_RE.finditer(message):
            if m.start() > pos:
                segs.append({"type": "text", "data": {"text": message[pos:m.start()]}})
            segs.append({"type": m.group("type"), "data": parse_cq_params(m.group("params"))})
            pos = m.end()
        if pos < len(message):
            segs.append({"type": "text", "data": {"text": message[pos:]}})
        return segs
    return []


def _flatten_forward_subs(subs, mark_images=False, img_base=0):
    """把合并转发的内部消息列表（完整消息对象）展平：返回 (行, 图片URL)。
    兼容三种来源：转发段内联 content / get_forward_msg 的 data.messages /
    老形态 dict.message、dict.content、裸 list。每条限 120 字、最多 30 条。
    mark_images=True 时，有 url 的图占位写成 [图片n]（n = img_base + 这张图
    在返回 imgs 里的序号，1 起）——与本条消息 image_urls 的下标对应，识图
    映射注靠它指明「附上的图是记录里的第几张」；没有 url 的图仍写 [图片]、
    不编号。默认不加标记（结果与不带标记的旧版逐字一致）。"""
    lines, imgs = [], []
    if not isinstance(subs, list):
        return lines, imgs
    for sm in subs[:30]:
        if not isinstance(sm, dict):
            continue
        sender = sm.get("sender") or {}
        name = str(sender.get("card") or sender.get("nickname")
                   or sender.get("user_id") or "?")
        segs = sm.get("message")
        if segs is None:
            segs = sm.get("content")
        if isinstance(segs, str):
            segs = [{"type": "text", "data": {"text": segs}}]
        parts = []
        for seg in (segs or []):
            if not isinstance(seg, dict):
                continue
            t = str(seg.get("type") or "")
            d = seg.get("data") or {}
            if t == "text":
                parts.append(str(d.get("text") or "").strip())
            elif t == "image":
                u = str(d.get("url") or "")
                if u:
                    imgs.append(u)
                    parts.append("[图片%d]" % (img_base + len(imgs))
                                 if mark_images else "[图片]")
                else:
                    parts.append("[图片]")
            elif t == "file":
                fn = str(d.get("file") or d.get("name") or "").strip()
                parts.append("[文件]" + ((" " + fn) if fn else ""))
            elif t == "forward":
                parts.append("[嵌套合并转发]")
            elif t == "record":
                parts.append("[语音]")
            elif t == "face":
                parts.append("[表情]")
        txt = " ".join(p for p in parts if p)[:120]
        if txt:
            lines.append("%s: %s" % (name, txt))
    return lines, imgs


# 合并转发记录展平文字的统一前缀：大脑侧（qq_bot_agent）按它识别转发记录，
# 邻近图并入/历史回捞也按它排除记录内部的图——改动前缀必须两处同步。
_FWD_TEXT_PREFIX = "[合并转发记录"


def _forward_flattened_text(lines):
    """展平结果 → 文本块（带条数头，总长限 1200）。"""
    return (_FWD_TEXT_PREFIX + "，%d条]\n%s" % (len(lines), "\n".join(lines)))[:1200]


# 经典 QQ 表情 id→名称（OneBot face 段；社区通用表，0-66 为公认核心段，
# 后段各家有出入，认不出就落到 [QQ表情#id] 占位——用户实测：表情内容全丢
# 会让模型以为对方"发了个图没看清内容"）
_QQ_FACE_NAMES = [
    "微笑", "撇嘴", "色", "发呆", "得意", "流泪", "害羞", "闭嘴", "睡", "大哭",
    "尴尬", "发怒", "调皮", "呲牙", "惊讶", "难过", "酷", "冷汗", "抓狂", "吐",
    "偷笑", "可爱", "白眼", "傲慢", "饥饿", "困", "惊恐", "流汗", "憨笑", "悠闲",
    "奋斗", "咒骂", "疑问", "嘘", "晕", "折磨", "衰", "骷髅", "敲打", "再见",
    "擦汗", "抠鼻", "拇指", "委屈", "快哭了", "阴险", "亲亲", "吓", "可怜",
    "菜刀", "西瓜", "啤酒", "篮球", "乒乓", "咖啡", "饭", "猪头", "玫瑰",
    "凋谢", "嘴唇", "爱心", "心碎", "蛋糕", "音乐", "太阳", "月亮", "赞",
    "握手", "胜利", "抱拳", "勾引", "拳头", "差劲",
]


def extract_message_info(segments, self_id, chat_ctx=("", "")):
    info = {
        "text": "",
        "at_me": False,
        "at_users": [],
        "image_urls": [],
        "has_reply": False,
        "reply_id": None,
        "face_count": 0,
        "record": False,
    }
    texts = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        t = seg.get("type")
        d = seg.get("data") or {}
        if t == "text":
            texts.append(str(d.get("text", "")))
        elif t == "at":
            qq = str(d.get("qq", ""))
            info["at_users"].append(qq)
            if self_id is not None and qq == str(self_id):
                info["at_me"] = True
            else:
                # @其他人：渲染进文本（2026-11-13 实测：纯@消息 text 空，
                # 历史显示空行被模型评论"怎么发了个空白"；渲染后模型也能
                # 看出这句是对谁说的，不对别人的 @ 对话插嘴）。@机器人
                # 本身不进文本（at_me 已标记，保持裸@检测的空文本约定）
                _nm = str(d.get("name") or "").strip()
                texts.append(("@%s" % _nm) if _nm else ("@QQ:%s" % qq))
                # 被@的其它人（2026-12-07）：QQ 号与渲染用的名字各记一份——
                # 名字为空＝这一段渲染成了「@QQ:号码」，_resolve_at_names
                # 会用群成员列表把它换成群名片/昵称
                info.setdefault("at_other_qq", []).append(qq)
                info.setdefault("at_other_name", []).append(_nm)
        elif t == "image":
            info["image_urls"].append(str(d.get("url") or ""))
        elif t == "forward":
            # 合并转发。新版 NapCat 的转发段自带 content=完整消息对象列表
            # （sender+message），可直接展平（无需再调 get_forward_msg）；
            # 只有 id 时（无 content 或老版本）记入 forward_ids 由拉取路径处理。
            fc = d.get("content")
            if isinstance(fc, list) and fc:
                ls, im = _flatten_forward_subs(fc)
                if ls:
                    # 进 text 的那份带 [图片n] 标记（n=图在 image_urls 里的序号，
                    # 识图时的映射注靠它对上号）；forward_lines 仍用不带标记的
                    # 行（「合并转发导入」按它取原文）
                    lsm, _im2 = _flatten_forward_subs(
                        fc, mark_images=True, img_base=len(info["image_urls"]))
                    texts.append(_forward_flattened_text(lsm))
                    info["image_urls"].extend(im)
                    info["forward_inline"] = True  # 已展平，无需再拉
                    # 完整展平行（不截断）供「合并转发导入」用；text 里是 1200 字截断版
                    info.setdefault("forward_lines", []).extend(ls)
                else:
                    # 老形态：content 是 [{"text": ...}] 简单文本
                    got = False
                    for fs in fc:
                        if isinstance(fs, dict):
                            ft = str(fs.get("text") or "").strip()
                            if ft:
                                texts.append("[转发] " + ft[:60])
                                got = True
                    if got:
                        info["forward_inline"] = True
            fid = str(d.get("id") or "")
            if fid:
                info.setdefault("forward_ids", []).append(fid)
        elif t == "reply":
            info["has_reply"] = True
            # 被引用消息可能带图片（NapCat 的 reply 段 content 里含 CQ 码）
            rc = str(d.get("content") or "")
            import re as _re_img
            _img_re = _re_img.compile(r"url=([^,\]]+)")
            _cq_re = _re_img.compile(r"CQ:[a-zA-Z_]+\[[^\]]*\]")
            for mu in _img_re.findall(rc):
                info["image_urls"].append(mu.strip())
            info["reply_text"] = _cq_re.sub("", rc).strip()[:120]
            info["reply_id"] = str(d.get("id", ""))
        elif t == "face":
            info["face_count"] += 1
            # QQ 经典表情转文字：优先实现自带文本，其次查表，最后占位
            # （此前只计数、内容全丢——模型以为对方发了张看不清的图）
            ft = str(d.get("text") or "").strip()
            if not ft:
                try:
                    fid = int(str(d.get("id", "")).strip() or -1)
                    ft = "[%s]" % _QQ_FACE_NAMES[fid] \
                        if 0 <= fid < len(_QQ_FACE_NAMES) else ""
                except (TypeError, ValueError):
                    ft = ""
                if not ft:
                    # 未知 id 降级为通用 [表情]——不带编号（2026-11-13 实测：
                    # [QQ表情#265] 占位进历史后被模型当输出格式模仿，
                    # [QQ表情#63] 原样进了群）。表内照旧转文字。
                    ft = "[表情]"
            elif not ft.startswith("["):
                ft = "[%s]" % ft.strip("[]")
            texts.append(ft)
        elif t == "mface":
            # 商城表情包/动图：本质是图——给视觉通道看 + 文字打标记
            mu = str(d.get("url") or "")
            if mu:
                info["image_urls"].append(mu)
            texts.append("[表情包]")
        elif t == "json":
            # QQ 小程序/链接卡片（B站分享、音乐、各类小程序）——此前没有
            # 分支直接整段丢弃，机器人完全"看不见"这类消息（用户实测
            # B站分享视频无反应）。解析内层卡片 JSON 提取标题/描述/跳转
            # 链接拼成可读文字；B站卡片的链接含 BV 号（bili 插件也能吃上）。
            try:
                inner = json.loads(str(d.get("data") or "{}"))
                title = desc = jump = ""
                meta = inner.get("meta") or {}
                for _k, mv in (meta.items() if isinstance(meta, dict) else []):
                    if not isinstance(mv, dict):
                        continue
                    title = title or str(mv.get("title") or "")
                    desc = desc or str(mv.get("desc") or "")
                    jump = jump or str(mv.get("jump_url") or mv.get("jumpUrl")
                                       or mv.get("qqdocurl") or "")
                brief = "[分享] " + "——".join(
                    x for x in (title[:60], desc[:80]) if x)
                if jump:
                    brief += "（链接：%s）" % jump[:160]
                if brief.strip("[] 分享——（）链接："):
                    texts.append(brief)
            except (ValueError, TypeError):
                texts.append("[卡片消息]")
        elif t == "record":
            info["record"] = True
            # 语音段带 file（NapCat 文件标识）与 url（可直接下载）——
            # 唱歌翻唱类插件需要拿到用户唱的原始音频（此前只立 flag 全丢）
            info["record_file"] = str(d.get("file") or "")[:300]
            info["record_url"] = str(d.get("url") or "")[:500]
        elif t in ("video", "file", "contact", "location", "xml", "markdown",
                   "share", "dice", "rps", "coin", "poke", "basketball",
                   "inline_keyboard", "touch"):
            # 已知但不解析的段：给模型可读标记（此前静默丢弃→模型以为
            # 对方发了条空消息，用户实测"看不到QQ空间动态"即此类）
            label = {"video": "[视频]", "file": "[文件]", "contact": "[名片]",
                     "location": "[位置]", "xml": "[XML卡片]",
                     "markdown": "[Markdown卡片]", "share": "[链接分享]",
                     "dice": "[骰子]", "rps": "[猜拳]", "coin": "[金币]",
                     "poke": "[戳一戳]", "basketball": "[篮球]",
                     "inline_keyboard": "[按钮]", "touch": "[触屏]"}[t]
            texts.append(label)
            info.setdefault("unknown_segs", []).append(
                {"type": t, "keys": sorted(str(k) for k in d.keys())[:8]})
        elif t not in ("text", "at", "image", "forward", "reply", "face",
                       "mface", "json"):
            # 完全未知的段类型：标记+留键名（QQ 空间动态转发等新形态靠这个
            # 现形——不再静默丢弃）
            texts.append("[消息类型:%s]" % str(t)[:20])
            info.setdefault("unknown_segs", []).append(
                {"type": str(t)[:20], "keys": sorted(str(k) for k in d.keys())[:8]})
            out("DAEMON_UNKNOWN_SEG type=%s keys=%s chat=%s/%s"
                % (str(t)[:20], ",".join(sorted(str(k) for k in d.keys()))[:80],
                   chat_ctx[0], chat_ctx[1]))
    info["text"] = "".join(texts).strip()
    return info


# 安抚性短词（整条消息恰好是这些词 = 对上一条说话人的安慰/亲昵回应；
# 群友互相"摸摸"被机器人当成对自己说的根源——2026-11-13 实测连回两次）。
# 整词匹配：带其他内容的句子不走此规则，正常判定。
_COMFORT_RE = re.compile(
    r"(?:摸摸|摸了摸|摸头|抱抱|抱一个|抱住|抱抱你|拍拍|拍一拍|贴贴|蹭蹭|揉揉"
    r"|rua|mua|么么|亲亲|不哭|别哭|摸摸头|抱抱宝|安慰一下)")

# ---------------------------------------------------------------------------
# 守护进程主体（纯内存状态）
# ---------------------------------------------------------------------------

class Daemon:
    def __init__(self, ws_url, token="", cfg=None, ctl_port=39763, ctl_token="",
                 media_mode="file"):
        self.cfg = cfg or {}
        self.ctl_port = int(ctl_port)
        self.ctl_token = str(ctl_token)
        # 发图片/语音给协议端的方式："file"（本机路径，与从前一致）或
        # "base64"（内容编码进消息；外部协议端读不到本机路径时用）。
        # 由启动方按框架算好经 --media-mode 传入，daemon 不自己读后端设置。
        self.media_mode = "base64" if str(media_mode or "").strip() == "base64" else "file"
        self.start_time = now_ts()
        self.lock = threading.RLock()
        self.seq = 0
        self.inbox = deque(maxlen=500)
        self.acked_max = -1
        self.msg_id_index = {}
        # 收件去重表（WP-23，真实 WS 路径专用）：键 (self_id, message_type,
        #   群号或用户号, message_id, 事件 time) → monotonic ts。直接调
        #   _dispatch_ws_event / _handle_message_event / _ingest_message 与
        #   /test/inject 默认旁路都不经过它；重连不清（跨重连的重投也要挡），
        #   大小靠 _MSG_DEDUP_WINDOW / _MSG_DEDUP_MAX 控制。
        self._ws_dedup = {}
        self.rate_window = {}
        self.send_queue = deque()
        self._drain_lock = threading.Lock()
        self.mem_history = defaultdict(lambda: deque(maxlen=800))
        self._observe = []       # 观察队列（全量消息环形；/observe 端点按 seq 增量拉）
        self._obs_seq = 0
        self.login = {"user_id": None, "nickname": ""}
        self._wl_cache = None
        self._wl_sig = object()  # 首次必加载（与 None/任何 sig 不等）
        self._wl_last_good = None  # 最近一次从文件成功读到的白名单（文件坏了沿用）
        self._wl_bad_sig = None    # 已打过 WL_FILE_BAD 的坏文件签名（每签名只打一次）
        self._wl_state = ""        # /status 的 wl_state（首次 _group_whitelist 时填充）
        self._wl_error = ""        # /status 的 wl_error
        self._rc_cfg = dict(DEFAULT_REPLY_CONFIG)
        self._rc_sig = object()
        self._gm_cache = {}
        self._gm_sig = object()
        self._pc_cache = dict(DEFAULT_PRIVATE_CONFIG)
        self._pc_sig = object()
        self._nearby_img = {}     # 会话+发送者 → 90s 内发的图（图文拆两条合并用）
        # 图文合并·向后捞：会话+发送者 → 等待后续配图的被触发文字条 ts
        # （期间到达的图压住自身触发，并入该文字条一次性消费，防双回复）
        self._fwd_pending = {}
        self._ga_cfg = {}
        self._ga_sig = None
        # 裸@补内容：会话+发送者 → {"ts","cancel"}（只@没写正文的等待项；
        # 3s 内 TA 补发的正文/图并入裸@，带正文的@补发则取消裸@防双回）
        self._at_pending = {}
        # 等到了就接上后续内容（2026-12-03）：会话+发送者 →
        # {"until": 到期时间戳, "sender_id", "anchor": 裁剪过的原话条目}
        # ——agent 判「对方话没说完」时布防；TA 接下来 reason="" 的群消息
        # 并进原话改判 wait_follow（一次性）；过期项在下次布防时顺手清
        self._wait_follow = {}
        self._img_fetch_window = {"m": []}   # 图片获取限频：分钟窗口时间戳
        self._img_fetch_day = {"d": "", "n": 0}   # 图片获取限频：当日计数
        self._last_chat_ts = {}   # chat_id → 上次闲聊插话 ts（全局单值时
        #  跨群互相抢占：A 群刚插话会把 B 群的间隔也重置——分群各自计时）
        self.pending_echoes = {}
        self.stop_flag = threading.Event()
        self.stats = {"received": 0, "triggered": 0, "sent": 0, "dropped_rate": 0}
        self.quiet_until = 0.0  # 安静模式截止时间戳（0=关闭；@/回复不受影响）
        self._botloop = {}      # AI 互聊状态机：chat|id|sender → {phase, ts/until}
        self._botloop_rounds = {}   # 反复撞线计数（WP-02）：chat|id|sender →
        #   {"times": [每轮上升沿的时间戳], "prev": 上次 hit 布尔}；仅内存态
        self._verdicts = {}     # AI 互聊判定落盘缓存：qq → {"kind", "ts"}（botloop_verdicts.json）
        self._verdicts_sig = -1         # 落盘文件签名（mtime+size）；-1=未读过（含「无文件」也要走一次）
        self._verdicts_bad_sig = None   # 已记过 LOAD_EMPTY 的坏文件（按签名前两维算，每份只记一次）
        self._verdicts_refresh()        # 启动时读一次；之后每次评估前按签名热加载
        self._owner_sig = -1            # 主人 QQ（app_config.owner_qq）热加载签名；-1=未读过
        self._owner_qq_val = ""
        self._peer_talk = {}    # 群友对话中标记：chat_id → 最后一次群友间@/引用的时间
        self._out_dedup = {}    # 出站去重："chat_key\norm_text" → ts（防任何机制重发同文）
        self.ws_last_ok = time.time()  # 动作通道最近一次成功响应
        self.ws_error = None           # 最近一次 WS 断开原因分类（ws_error_kind；连上时清回 None）
        self.onebot_capabilities = {}  # 协议端实测能力（_query_capabilities；断开即清空）
        self._caps_probes = 0          # 当前这条连接已补探能力的次数（上限 5，连接建立时清零）
        self._group_names = None       # {group_id: group_name} 缓存
        self._group_names_ts = 0.0
        self._friend_names = None      # {qq: nickname} 缓存
        self._friend_names_ts = 0.0
        # 群成员显示名缓存 {群号: (时间戳, {qq: 显示名})}——@了别的群友时把
        # 「@QQ:号码」换成名字用（2026-12-07 用户反馈：NapCat 的 at 段不带
        # name，机器人只看到一串号码，看不懂「帮我@某某」）
        self._at_name_cache = {}
        import qq_common as _qc
        self.ws = WSClient(
            ws_url, token,
            on_event=self._on_ws_event,
            on_status=self._on_ws_status,
            idle_timeout=int(self.cfg.get("ws_idle_timeout", 120)),
            token_file=os.path.join(_qc.DATA_DIR, "ws_token"),
            on_401=self._sync_ws_token,
        )
        self._tok_sync_ts = 0.0  # 401 → 请求管理台同步 token 的节流
        self._ws_recv_thread = None  # WS 接收线程（start_recv_thread 登记供巡检）

    # ---------- WS 分发 ----------

    def _dispatch_ws_event(self, ev):
        if isinstance(ev, dict) and ev.get("echo") and "retcode" in ev \
                and str(ev["echo"]) in self.pending_echoes:
            got, holder = self.pending_echoes[str(ev["echo"])]
            holder["resp"] = ev
            got.set()
            return
        if not isinstance(ev, dict):
            return
        post_type = ev.get("post_type")
        if post_type == "notice":
            self._handle_notice_event(ev)
            return
        if post_type in ("meta_event", "request"):
            return
        try:
            if post_type == "message_sent":
                self._record_outgoing_echo(ev)
            elif post_type == "message":
                self._handle_message_event(ev)
        except Exception as e:
            out("AGENT_LOG {\"msg\": \"event_error\", \"detail\": %s}" % json.dumps(repr(e)))

    def _on_ws_event(self, ev):
        """WSClient.on_event 的新入口（WP-23）：先做收件去重，通过再分发。
        去重只挂在真实 WS 路径上——进程内直接调 _dispatch_ws_event 的冒烟、
        评测工具与 /test/inject 默认旁路都不受影响。"""
        try:
            accept = self._accept_message_id(ev)
        except Exception as e:
            # 去重自己出错时宁可放过：当作没见过，照旧分发（丢一条真消息比
            # 多处理一条重复的更糟）。只记异常类名，不带事件内容
            out("AGENT_LOG {\"msg\": \"dedup_error\", \"detail\": %s}"
                % json.dumps(type(e).__name__))
            accept = True
        # 分发自身的异常照旧交给接收循环兜底（run_forever 记 WS_RX_ERROR 后
        # 继续收下一帧）——这里不再包一层，日志标签与改动前一致
        if accept:
            self._dispatch_ws_event(ev)

    def _accept_message_id(self, ev):
        """收件去重（WP-23）：只对 post_type=="message" 且 message_id 非空的
        事件生效；notice / message_sent / meta_event / request / 带 echo 的
        回包一律直接放行。键含事件 time——协议端重启后短消息号会从头再发，
        几分钟内新消息可能撞上重启前的旧号；新消息 time 不同，不会被当成
        重复丢掉。被挡下时不计入 stats（它不是新收到的消息）。"""
        if not isinstance(ev, dict) or ev.get("post_type") != "message" \
                or ev.get("echo"):
            return True
        message_id = ev.get("message_id")
        if not isinstance(message_id, (int, str)) or message_id == "":
            return True
        key = (str(ev.get("self_id") or ""), str(ev.get("message_type") or ""),
               str(ev.get("group_id") or ev.get("user_id") or ""),
               str(message_id), ev.get("time"))
        now = time.monotonic()
        dropped = False
        with self.lock:
            entries = self._ws_dedup
            while entries:
                oldest = next(iter(entries))
                if len(entries) < _MSG_DEDUP_MAX and now - entries[oldest] < _MSG_DEDUP_WINDOW:
                    break
                del entries[oldest]
            if key in entries:
                dropped = True
            else:
                entries[key] = now
        if dropped:
            # 锁外打日志：不带会话号、消息号、发送者、内容
            out("AGENT_LOG {\"msg\": \"msg_dropped\", \"reason\": \"duplicate\"}")
        return not dropped

    def _on_ws_status(self, st, detail):
        out("AGENT_LOG {\"msg\": \"ws_%s\", \"detail\": %s}" % (st, json.dumps(str(detail), ensure_ascii=False)))
        if st == "connected":
            with self.lock:
                self.ws_error = None
                self._caps_probes = 0  # 新连接重新计补探次数
            self.ws_last_ok = time.time()  # 新连接先记活，探活随后接管
            threading.Thread(target=self._query_login, daemon=True).start()
            threading.Thread(target=self._query_capabilities,
                             args=(self.ws.sock,), daemon=True).start()
        elif st == "disconnected":
            err = getattr(self.ws, "last_error", None)
            kind = ws_error_kind(err)
            with self.lock:
                if kind is not None:
                    self.ws_error = kind
                # 断开即视为能力未知：连不上就谈不上支不支持发图/发语音
                self.onebot_capabilities = {}
            if kind is not None:
                # 只记异常类名不记原文：原文可能带地址（ws_disconnected 已记过截断版）
                out("AGENT_LOG {\"msg\": \"ws_error\", \"kind\": %s}"
                    % json.dumps(type(err).__name__))

    def _sync_ws_token(self):
        """WS 401 时请管理台同步 token（采纳 NapCat 侧新值写回 ws_token）。
        daemon 自身零文件写：只发本机 HTTP；60s 节流；管理台不在线则静默。"""
        if time.time() - self._tok_sync_ts < 60:
            return
        self._tok_sync_ts = time.time()
        try:
            import http.client as _hc
            import qq_common as _qc
            tok = ""
            try:
                with open(os.path.join(_qc.DATA_DIR, "ui_token"), "r",
                          encoding="utf-8") as f:
                    tok = f.read().strip()
            except OSError:
                pass
            ui_port = int(self.cfg.get("ui_port") or 39765)
            conn = _hc.HTTPConnection("127.0.0.1", ui_port, timeout=6)
            conn.request("POST", "/api/napcat-token-sync", body=b"{}",
                         headers={"Content-Type": "application/json",
                                  "X-UI-Token": tok})
            resp = json.loads(conn.getresponse().read().decode("utf-8"))
            conn.close()
            out("AGENT_LOG {\"msg\": \"ws_token_sync\", \"detail\": %s}"
                % json.dumps(str(resp.get("msg") or resp), ensure_ascii=False))
        except Exception as e:
            out("AGENT_LOG {\"msg\": \"ws_token_sync_fail\", \"detail\": %s}"
                % json.dumps(repr(e), ensure_ascii=False))

    def _query_login(self):
        for _ in range(5):
            if self.stop_flag.is_set():
                return
            try:
                data = self._call_action("get_login_info", {}, timeout=8)
                with self.lock:
                    self.login = {"user_id": data.get("user_id"), "nickname": data.get("nickname", "")}
                out("AGENT_LOG {\"msg\": \"login\", \"nickname\": %s, \"user_id\": %s}"
                    % (json.dumps(self.login["nickname"], ensure_ascii=False), self.login["user_id"]))
                self._auto_status("online")
                threading.Thread(target=lambda: self.group_names(force=True),
                                 daemon=True).start()  # 启动登录后预取群名
                threading.Thread(target=lambda: self.friend_names(force=True),
                                 daemon=True).start()  # 预取好友昵称
                return
            except Exception:
                time.sleep(2)

    def _query_capabilities(self, connection):
        """连接建立后探测协议端能力（版本/发图/发语音），结果进
        onebot_capabilities：/status 展示 + 发送前判能力（不支持就立刻回绝，
        不再入队后在后台失败）。每项 3s 超时；一项抛异常或返回不是字典 →
        不记、继续下一项；探测期间连接换人则放弃写入。日志只记结果，
        不带任何账号信息。"""
        data = {}
        for action, field in (("get_version_info", "version"),
                              ("can_send_image", "image"),
                              ("can_send_record", "record")):
            if self.stop_flag.is_set() or not self.ws.connected \
                    or self.ws.sock is not connection:
                return  # 这条连接已作废：继续探测没有意义
            try:
                result = self._call_action(action, {}, timeout=3)
                if not isinstance(result, dict):
                    continue
                if field == "version":
                    # 只取展示要用的三个键；空值不记（页面上没有可显示的内容）
                    data[field] = {k: str(result[k])[:100]
                                   for k in ("app_name", "app_version",
                                             "protocol_version")
                                   if result.get(k)}
                elif isinstance(result.get("yes"), bool):
                    data[field] = result["yes"]
            except Exception:
                continue
        with self.lock:
            if self.ws.sock is connection and self.ws.connected:
                self.onebot_capabilities = data
        out("AGENT_LOG {\"msg\": \"onebot_caps\", \"detail\": %s}"
            % json.dumps(data, ensure_ascii=False))

    # ---------- 收消息 ----------

    def _handle_notice_event(self, ev):
        """notice 事件：戳一戳（poke）→ 入 inbox 触发 agent 回应。"""
        if ev.get("notice_type") != "notify" or ev.get("sub_type") != "poke":
            return
        target_id = str(ev.get("target_id") or "")
        self_id = str(ev.get("self_id") or "")
        if target_id != self_id:
            return  # 只响应戳自己的
        user_id = ev.get("user_id") or ev.get("user_id")
        if user_id is None:
            return
        if str(user_id) in self._user_blacklist():
            return  # 黑名单：连戳一戳也不理
        chat_type = "group" if ev.get("group_id") else "private"
        chat_id = ev.get("group_id") or user_id
        chat_name = str(ev.get("group_name") or chat_id)
        sender_name = str((ev.get("sender") or {}).get("nickname") or user_id)
        triggered, reason = True, "poke"
        with self.lock:
            self.seq += 1
            item = {
                "id": self.seq, "ts": ev.get("time") or now_ts(),
                "chat_type": chat_type, "chat_id": chat_id, "chat_name": chat_name,
                "message_id": "poke_%d" % self.seq,
                "sender_id": user_id, "sender_name": sender_name,
                "triggered": triggered, "trigger_reason": reason,
                "text": "[戳了一戳]", "at_me": True, "at_users": [],
                "image_urls": [], "has_reply": False, "reply_to": None,
                "reply_text": "", "face_count": 0, "has_record": False,
            }
            self.inbox.append(item)
            self.stats["received"] += 1
            if triggered:
                self.stats["triggered"] += 1
        out("AGENT_EVENT " + json.dumps(item, ensure_ascii=False))

    def _handle_message_event(self, ev):
        chat_type = "group" if ev.get("message_type") == "group" else "private"
        sender = ev.get("sender") or {}
        user_id = sender.get("user_id") or ev.get("user_id")
        group_id = ev.get("group_id")
        self_id = ev.get("self_id") or self.login.get("user_id")
        if user_id is None or str(user_id) == str(self_id):
            return
        if str(user_id) in self._user_blacklist():
            return

        if chat_type == "group":
            if not self._group_allowed(group_id):
                return
            chat_id = group_id
            chat_name = str(ev.get("group_name") or group_id)
            sender_name = str(sender.get("card") or sender.get("nickname") or user_id)
        else:
            pc = self._private_config()
            # 主人本人的私聊不受「回应私信」开关与白名单限制（2026-12-17 用户定）；
            # 黑名单在最前面、优先级最高，主人进了黑名单照样丢
            if not self._is_owner_qq(user_id):
                if not pc["enabled"]:
                    return
                if not pc["allow_all"] and str(user_id) not in pc["qq_whitelist"]:
                    return
            chat_id = user_id
            chat_name = str(sender.get("nickname") or user_id)
            sender_name = chat_name

        info = extract_message_info(segments_of(ev.get("message")), self_id,
                                     (str(ev.get("chat_type") or ""),
                                      str(ev.get("chat_id") or "")))
        # 被@且@了别的群友：把文本里的「@QQ:号码」换成群名片/昵称（机器人要
        # 知道被@的是谁才看得懂「帮我@某某」）。没@机器人的消息一律不换。
        # 本群的成员名单缓存是热的就直接换（纯计算）；是冷的则要调接口拉名单
        # ——那必须在工作线程里做（回包靠 ws 收线程分发，在收线程上同步等
        # ＝死等到超时），所以这条消息改走 _ingest_with_at_names：见下面
        # _ingest_message 调用处。
        _at_names_async = False
        if chat_type == "group" and self._needs_at_names(info):
            _table = self._at_name_table(group_id)
            if _table is None:
                _at_names_async = True
            else:
                self._resolve_at_names(info, _table)
        # QQ 发"图+文字"常被拆成两条消息（先文字条无图/先图条无字）——
        # 用户实测"这个真想买了"+遮光罩图：文字条无图走纯文本链，"这个"
        # 被上文食物顶替或瞎猜"图没加载"。合并（双向）：
        # - 图在前：同发送者 90s 内先发的图，回捞并入本条（下方 elif）；
        # - 图在后：被触发的纯文字条延迟 2.5s 入箱，等随后到的配图并入
        #   （_ingest_message 的 _fwd_defer + _fwd_deferred_push）。
        _ck = "%s_%s_%s" % (chat_type, chat_id or group_id, user_id)
        _now = ev.get("time") or now_ts()
        _txt = info.get("text") or ""
        if info.get("image_urls") and not info.get("forward_inline"):
            # 本条带图 → 记缓存，供之后的纯文字条回捞
            # 转发记录（已就地展平，forward_inline）的 image_urls 是记录内部的
            # 图，不是发送者发给机器人的图——不记缓存，免得并进之后他的纯文字条
            # （只带 id 的转发走 worker 线程补拉，本段执行时还没有图，天然不进缓存）
            # 若该会话+发送者有等待配图的被触发文字条（先打字后配图），
            # 压住本图自身的主动触发——它将并入那条文字一次性回复；
            # @/回复机器人的图不压（用户点名要立刻看的就是这张）
            with self.lock:
                _pend_ts = self._fwd_pending.get(_ck)
                if _pend_ts and _now - _pend_ts <= 6:
                    info["_fwd_merge_hold"] = True
                self._nearby_img[_ck] = {
                    "ts": _now, "urls": info["image_urls"][:2], "n": 0}
        elif _txt.strip() and not info.get("forward_inline") \
                and not info.get("forward_ids"):
            # 纯文字条 → 捞 180s 内同发送者的图并入（"这个/它"类指代即指此图）。
            # 转发消息两种形态（就地展平的记录 / 只带 id 待补拉的卡片）都不进
            # 这一支：记录文字非空会命中 elif，把发送者刚发的照片整组替换进
            # image_urls——而记录 text 里的 [图片n] 是按记录自己的图编的号，
            # 序号必须与 image_urls 严格对应，并入照片会让识图附错图、映射注
            # 对不上号（2026-12-01 随「记录有选择地看」修的漏网口子）。
            # 2026-11-17 修复：此前缓存"一次性消费"（并入即 pop）——用户发图后
            # 连发"继续"（未触发/失败）把缓存吞掉，再发"重试"触发时已无图可并，
            # 机器人对着明显存在的图说"没看到图"（用户实测截图实锤）。改为
            # 只并入不删除：未触发文字并图只进历史占位（无视觉成本），触发
            # 文字并图才是要的视觉输入；缓存靠 TTL 自然过期，误配旧图的风险
            # 窗口从 90s 翻倍到 180s，属可接受代价（漏图比配错图观感更差）。
            with self.lock:
                _cached = self._nearby_img.get(_ck)
                if _cached and _now - _cached.get("ts", 0) <= 180:
                    _cached["n"] = int(_cached.get("n", 0)) + 1
                    _consume = _cached["n"] >= 3   # 最多并给 3 条文字，防 TTL 内反复带旧图识图
                    if _consume:
                        self._nearby_img.pop(_ck, None)
            if _cached and _now - _cached.get("ts", 0) <= 180:
                info["image_urls"] = list(_cached["urls"])
                info["merged_nearby_image"] = True
        if info.get("forward_ids") and not info.get("forward_inline"):
            # 合并转发只带卡片 id：去拉取内部消息。get_forward_msg 要等 WS
            # 回包，而回包处理就跑在当前这条 WS 事件线程上——同步等会死锁到
            # 超时，必须换线程拉，拉完再入库（该消息会晚几秒到达大脑）。
            threading.Thread(
                target=self._ingest_with_forward, daemon=True,
                args=(ev, chat_type, chat_id, chat_name, user_id,
                      sender_name, info)).start()
            return
        if _at_names_async:
            # 换 @ 的名字要先拉本群成员名单（缓存冷）：换线程拉、换完再入库。
            # 这条消息会晚几百毫秒入箱——它本身有「延迟 2.5 秒入箱」的窗口，
            # 落在这个窗口里
            threading.Thread(
                target=self._ingest_with_at_names, daemon=True,
                args=(ev, chat_type, chat_id, chat_name, user_id,
                      sender_name, info)).start()
            return
        self._ingest_message(ev, chat_type, chat_id, chat_name, user_id,
                             sender_name, info)

    def _ingest_with_forward(self, ev, chat_type, chat_id, chat_name,
                             user_id, sender_name, info):
        """合并转发消息的入库路径（在工作线程里跑）：先拉内容再走常规入库。"""
        try:
            self._enrich_forward(info)
        except Exception as e:
            out("AGENT_LOG {\"msg\": \"forward_fetch_fail\", \"detail\": %s}"
                % json.dumps(repr(e)))
        self._ingest_message(ev, chat_type, chat_id, chat_name, user_id,
                             sender_name, info)

    def _enrich_forward(self, info):
        """把合并转发的内部消息展平进 info：文本进 text（人名标注），内部
        图片 URL 进 image_urls（沿用既有识图通道）。拉不到至少留个卡片标记，
        让模型知道"这里有个打不开的转发"而不是什么都看不到。
        进 text 的是带 [图片n] 标记的行（n=图在 image_urls 里的序号，与就地
        展平路径的 text 形态一致）；forward_lines 仍是不带标记的行。"""
        lines, imgs, lines_marked = [], [], []
        for fid in (info.get("forward_ids") or [])[:2]:
            try:
                ls, im, lsm = self._fetch_forward_content(
                    fid, img_base=len(info["image_urls"]) + len(imgs))
                lines.extend(ls)
                imgs.extend(im)
                lines_marked.extend(lsm)
                # 完整展平行（不截断，不带图片序号标记）供「合并转发导入」用
                info.setdefault("forward_lines", []).extend(ls)
            except Exception as e:
                out("AGENT_LOG {\"msg\": \"forward_fetch_fail\", \"id\": %s,"
                    " \"detail\": %s}"
                    % (json.dumps(str(fid)[:24]), json.dumps(repr(e)[:120])))
        prefix = info["text"] + "\n" if info["text"] else ""
        if lines:
            info["text"] = (prefix + _forward_flattened_text(lines_marked))[:1200]
            info["image_urls"].extend(imgs)
        else:
            info["text"] = prefix + "[合并转发消息（内容拉取失败，只有卡片）]"

    def _fetch_forward_content(self, fid, img_base=0):
        """get_forward_msg 拉取合并转发内容：返回 (行列表, 图片URL列表,
        带图片序号标记的行列表)。NapCat 各版本返回形态不一，逐一兼容（实测
        本机 NapCat 为 data.messages；另有 list / dict.message / dict.content
        形态）。标记行的 [图片n] 与本条消息 image_urls 的序号对应（img_base
        =此前已有的图片数）。"""
        data = self._call_action("get_forward_msg", {"id": str(fid)},
                                 timeout=8)
        subs = data if isinstance(data, list) else (
            data.get("messages") or data.get("message") or data.get("content")
            if isinstance(data, dict) else None)
        ls, im = _flatten_forward_subs(subs)
        lsm, _ = _flatten_forward_subs(subs, mark_images=True, img_base=img_base)
        return ls, im, lsm

    def _ingest_message(self, ev, chat_type, chat_id, chat_name,
                        user_id, sender_name, info):
        # 群管：关键词撤回/禁言（在任何触发判定之前——被撤的消息不该再被回应）。
        # 命中撤回关键词：本条到此为止——不触发、不入收件箱、不进内存历史、
        # 不进观察队列（内容违反群规已被撤，不该留在机器人上下文被事后复述）。
        # 只命中禁言关键词：撤回不发生，本条照常走完全流程。
        try:
            _kw_recalled = bool(self._gadmin_keyword_check(
                chat_type, chat_id, info, ev.get("message_id")))
        except Exception:
            _kw_recalled = False
        if _kw_recalled:
            return
        # 发言人身份必须进 info：AI 互聊节奏检测与「碎片合并」都按发言人统计条数。
        # 此前 info 没有该字段，两处 info.get("sender_id","") 恒为空 → 静默失效。
        info["sender_id"] = user_id
        triggered, reason = self._decide_trigger(chat_type, info, chat_id)
        # 并入待定文字的图（_fwd_merge_hold）：压掉自身主动触发，防同一张图
        # 走两条路各回一次（文字合并回复 + 图自己识图回复）；@/回复机器人
        # 的强触发已在 _decide_trigger 前置放行，不在此压制
        if info.pop("_fwd_merge_hold", False) and \
                reason not in ("at", "reply_to_bot"):
            triggered, reason = False, "img_fwd_merged"
        # 等到了就接上后续内容（2026-12-03）：此前 agent 判「对方话没说完」
        # 时为这个人布过防——TA 这条没被任何原因拦下的群消息（reason==""）
        # 把原话并进来、改判 wait_follow 走正常回复（不再过接话概率）。
        # 布防一次性（合并即撤）；安静/@别人/回复别人/群友对话中/连发中等
        # reason 非空的一律不覆盖、布防保留；私聊、别的发送者、别的群不受影响。
        # 本条是转发记录（就地展平 / 只带卡片 / 补拉后文字带前缀）或语音时不
        # 并（R1）：记录文字是记录内部行、image_urls 是记录内部的图，并进
        # 合成条目映射会错（同下方邻近图并入的两处既有豁免）；布防保留，
        # 让它按原路径走。
        _wf_hist_text = None
        if not triggered and reason == "" and chat_type == "group" \
                and not info.get("record") and not info.get("forward_ids") \
                and not info.get("forward_inline") \
                and not str(info.get("text") or "").startswith(_FWD_TEXT_PREFIX):
            _wf_ck = "%s_%s_%s" % (chat_type, chat_id, user_id)
            _wf_now = time.time()
            with self.lock:
                _wf = self._wait_follow.get(_wf_ck)
                if _wf is None or \
                        str(_wf.get("sender_id")) != str(user_id):
                    _wf = None            # 别的发送者发的：不动 TA 的布防
                elif _wf_now > float(_wf.get("until") or 0):
                    # 已过期：顺手丢弃（死条目，下次布防时也会清）
                    self._wait_follow.pop(_wf_ck, None)
                    _wf = None
                else:
                    # 一次性消费在锁内完成（R2）：同一键并发到达只会有一条并上
                    self._wait_follow.pop(_wf_ck, None)
            if _wf is not None:
                _wf_a = _wf.get("anchor") or {}
                # 历史推合并前的原文字（R4）：原话本来就在历史里，把合并后的
                # 长句再推一遍等于原话出现两遍；图用合并后的（item 自带）
                _wf_hist_text = info.get("text") or (
                    "[图片]" if info.get("image_urls")
                    else ("[表情]" if info.get("face_count") else ""))
                _wf_parts = []
                if self._wf_line_has_text(_wf_a.get("text")):
                    _wf_parts.append(str(_wf_a.get("text")))
                if self._wf_line_has_text(info.get("text")):
                    _wf_parts.append(str(info.get("text")))
                if _wf_parts:
                    info["text"] = "\n".join(_wf_parts)
                _wf_urls = []
                for _src in (_wf_a, info):
                    for _u in (_src.get("image_urls") or []):
                        if _u and _u not in _wf_urls:
                            _wf_urls.append(_u)
                if _wf_urls:
                    info["image_urls"] = _wf_urls[:6]
                if _wf_a.get("image_urls"):
                    info["merged_nearby_image"] = True
                info["wait_follow"] = True
                info["wait_follow_parts"] = 1
                triggered, reason = True, "wait_follow"
                # 像 chat_random 一样记该群接话冷却（R3）：否则同一群紧接着
                # 的消息还能再掷一次骰，出现双回
                with self.lock:
                    self._last_chat_ts[str(chat_id)] = time.time()
        # 裸@补内容（用户两连报：只@没写正文时机器人对着空气问"你发的是啥"，
        # 还被空文本占位符误导成"对方发了图"——真正想说的内容在 TA 刚发的
        # 前/后一条消息里）。裸@推迟 3s 入箱：届时取同发送者 120s 内最后一条
        # 实质消息，文字作 bare_at_prev 提示、图并入视觉输入——前发后发都覆盖。
        # @本身带正文（"@智谱娘 看这个"）或引用消息不走此路。
        _at_ck = "%s_%s_%s" % (chat_type, chat_id, user_id)
        _at_now = now_ts()
        with self.lock:
            _at_pend = self._at_pending.get(_at_ck)
        _at_fresh = bool(_at_pend and _at_now - _at_pend["ts"] <= 8)
        _at_bare = (triggered and reason == "at"
                    and not (info["text"] or "").strip()
                    and not info["image_urls"] and not info["has_reply"])
        _at_defer_ok = False
        if _at_bare and _at_fresh:
            # 连续裸@：前一个还在等配文，这个丢弃（防对同一内容回两次）
            triggered, reason = False, "bare_at_dup"
        elif _at_bare:
            with self.lock:
                self._at_pending[_at_ck] = {"ts": _at_now, "cancel": False}
            _at_defer_ok = True
        elif _at_fresh and triggered and \
                reason not in ("at", "reply_to_bot"):
            # 裸@等待期 TA 补发了正文/图：那就是被@的那条——压掉自身主动
            # 触发（内容照常入史，延迟中的裸@会捞到它）
            triggered, reason = False, "at_followup_merged"
        elif _at_fresh and reason == "at" and \
                ((info["text"] or "").strip() or info["image_urls"]):
            # 补发的是带正文的@：裸@作废（延迟项丢弃），由本条直接回
            with self.lock:
                self._at_pending[_at_ck]["cancel"] = True
        # 图文合并·向后捞（双向化的另一头）：被触发的纯文字条自身无图时，
        # 同发送者的配图常在 1-3 秒后才到（先打字后配图——2026-11-11 实测
        # 「腾讯云搞活动了」触发回复"图看不到"，图 1 秒后才到，而回捞只会
        # 往回找合不上）。推迟 2.5s 入收件箱，期间到的图并入本条视觉输入；
        # 该图自己的触发已被上面的 hold 压制，不会双回复。带图/引用/语音
        # 消息不走（各自已有图或有自己的延迟补查路径）。
        # 图文合并·历史回捞：触发的纯文字条无图、但文字是"继续/重试/这图"
        # 类续接或指代时，图往往在更早几条里（发图未触发被跳过/概率跳过/
        # 已被并进历史条目——2026-11-17 用户实测：发图后连发"继续""重试"，
        # 机器人说看不到图，观感极差）。从内存历史捞同会话 5 分钟内最近的
        # 带图消息并入本条视觉输入：优先同发送者，退而求其次任何人（群里
        # "这图"常指别人发的）。带图/引用消息不走（各自已有并图路径）。
        if triggered and not info["image_urls"] and not info["has_reply"] \
                and _IMG_HIST_RE.search(info["text"] or ""):
            _hk = "%s_%s" % (chat_type, chat_id)
            _hnow = time.time()
            with self.lock:
                _hrecs = list(self.mem_history.get(_hk, []))
            _pick_same = _pick_any = None
            for _rec in reversed(_hrecs):
                if _rec.get("ts", 0) < _hnow - 300:
                    break
                if _rec.get("is_bot") or not _rec.get("image_urls"):
                    continue
                if str(_rec.get("text") or "").startswith(_FWD_TEXT_PREFIX):
                    # 转发记录行：image_urls 是记录内部的图，不是 TA 发给机器人的图
                    continue
                if _pick_any is None:
                    _pick_any = _rec
                if _pick_same is None \
                        and str(_rec.get("sender_id")) == str(user_id):
                    _pick_same = _rec
            _hpick = _pick_same or _pick_any
            if _hpick:
                for mu in (_hpick.get("image_urls") or [])[:2]:
                    if mu and mu not in info["image_urls"]:
                        info["image_urls"].append(mu)
                info["merged_nearby_image"] = True
                out("DAEMON_IMG_HIST_MERGE chat=%s/%s user=%s (+%d图自历史回捞)"
                    % (chat_type, chat_id, user_id, len(info["image_urls"])))
        _fwd_ck = "%s_%s_%s" % (chat_type, chat_id, user_id)
        _fwd_ts = ev.get("time") or now_ts()
        # text_img_merge_enabled 开关（reply_config，缺键视为 True）：关时被
        # 触发的纯文字条不再登记 _fwd_pending 延迟等配图，立即走即时路径入箱；
        # 随后到的图因 pending 表里没有本条，不会被压触发，按普通图片消息各自
        # 处理。运行中从开切到关不影响已挂起的条——_fwd_deferred_push 照旧
        # 走完 2.5s 并图流程（不查开关），不丢不重。
        _fwd_defer = (triggered and not info["image_urls"]
                      and (info["text"] or "").strip()
                      and not info["has_reply"] and not info["record"]
                      and self._reply_config().get("text_img_merge_enabled",
                                                   True))
        if _fwd_defer:
            with self.lock:
                self._fwd_pending[_fwd_ck] = _fwd_ts

        with self.lock:
            self.seq += 1
            # 回复目标上下文：被回复的消息若还在内存历史里，取摘要给 agent 判定用
            reply_to = None
            rt_fetch_id = ""      # 需要后台补查被引原文的消息 id
            if info["has_reply"] and info["reply_id"]:
                for rec in reversed(self.mem_history.get(
                        "%s_%s" % (chat_type, chat_id), [])):
                    if str(rec.get("message_id")) == str(info["reply_id"]):
                        reply_to = {"sender_name": rec.get("sender_name"),
                                    "text": str(rec.get("text") or "")[:60],
                                    "is_bot": bool(rec.get("is_bot"))}
                        # 被引用消息带图 → 并进当前消息视觉输入
                        # 被引的是转发记录行（展平前缀，Z-8）时不并：记录里的
                        # 图是记录内部的图，不是被引用的那张图；摘要照常给
                        if not str(rec.get("text") or "").startswith(_FWD_TEXT_PREFIX):
                            for mu in (rec.get("image_urls") or [])[:2]:
                                if mu and mu not in info["image_urls"]:
                                    info["image_urls"].append(mu)
                        break
                # 兜底①：NapCat 的 reply 段常不带 content 预览、本地历史又只
                # 覆盖最近消息——引用较早/跨天的消息时 reply_text 为空，
                # 模型就"看不到"被引内容（用户实测：引用翻旧账它装瞎）。
                # 注意：事件处理跑在 ws 收线程上，这里绝不能同步 _call_action
                # ——echo 回包要靠同一根线程分发，同步等=死等 15s 超时
                # （首版就栽在这里：修复不生效还拖慢整条消息管线）。
                # 改为标记，item 组装完丢后台线程补查后再入收件箱。
                if not info.get("reply_text") or not reply_to:
                    rt_fetch_id = info["reply_id"]
            item = {
                "id": self.seq,
                "ts": ev.get("time") or now_ts(),
                "chat_type": chat_type,
                "chat_id": chat_id,
                "chat_name": chat_name,
                "message_id": str(ev.get("message_id") or ""),
                "sender_id": user_id,
                "sender_name": sender_name,
                "triggered": triggered,
                "trigger_reason": reason,
                "text": info["text"] or ("[图片]" if info["image_urls"]
                                         else ("[语音]" if info["record"]
                                               else ("[表情]" if info["face_count"]
                                                     else ""))),
                "at_me": info["at_me"],
                "at_users": info["at_users"][:5],
                "at_names": (info.get("at_names") or [])[:5],
                # 被@的其它人（QQ 号，不含机器人自己）：agent 据此拼「@你和某某」，
                # 不用再猜哪个是机器人
                "at_others": [str(q) for q in (info.get("at_other_qq") or [])][:5],
                "image_urls": info["image_urls"][:6],
                "merged_nearby_image": bool(info.get("merged_nearby_image")),
                "has_reply": info["has_reply"],
                "reply_to": reply_to,
                "reply_text": info.get("reply_text", ""),
                "face_count": info["face_count"],
                "has_record": info["record"],
                "reply_id": info.get("reply_id", ""),
                "record_file": info.get("record_file", ""),
                "record_url": info.get("record_url", ""),
                "forward_lines": info.get("forward_lines") or [],
            }
            if info.get("base_trigger"):
                # 被互聊闸门覆盖成 botloop_probe 前的本来触发原因（M1 返工 1）：
                # agent 发问前预判放行后按它走正常处理；没被覆盖的消息不带这个键。
                item["base_trigger"] = info["base_trigger"]
            if info.get("botloop_quiet_src"):
                # 「反复撞线 / 不配合升级」走悄悄降温+通知时的来源标记（WP-02）：
                # agent 在 AGENT_BOTLOOP_QUIET 日志里记 source=repeat|uncooperative
                item["botloop_quiet_src"] = info["botloop_quiet_src"]
            if info.get("wait_follow"):
                # 等到了就接上后续内容：原话并进本条后的标记（trigger_reason
                # 已是 wait_follow；agent 按 chat_random 同等待遇处理）
                item["wait_follow"] = True
                item["wait_follow_parts"] = int(info.get("wait_follow_parts") or 1)
            if rt_fetch_id:
                # 后台线程补查被引原文（get_msg）→ 补进 item 再入收件箱；
                # 本地 NapCat 毫秒级，agent 轮询周期（1-2s）内几乎总能赶上。
                def _enrich_reply(it, mid):
                    try:
                        g = self._call_action("get_msg",
                                              {"message_id": mid}, timeout=5)
                        if isinstance(g, dict):
                            segs = g.get("message") or []
                            img_urls = []
                            if isinstance(segs, str):
                                txt = re.sub(r"CQ:[a-zA-Z_]+\[[^\]]*\]", "",
                                             segs).strip()
                                # CQ 码形态：抓被引用消息里的图片 url
                                for mu in re.findall(r"url=([^,\]]+)", segs):
                                    mu = mu.strip()
                                    if mu.startswith("http") and mu not in img_urls:
                                        img_urls.append(mu)
                            else:
                                # array 形态：文字在 data.text（曾误用段级
                                # s.get("text")——恒为空，兜底文字从未工作）
                                txt = " ".join(
                                    str((s.get("data") or {}).get("text") or "")
                                    for s in segs if isinstance(s, dict)
                                    and s.get("type") == "text").strip()
                                # array 形态：抓 image 段 url（被引用消息带
                                # 图——用户实测引用图机器人"看不到"）
                                for s in segs:
                                    if isinstance(s, dict) and s.get("type") == "image":
                                        du = s.get("data") or {}
                                        mu = str(du.get("url") or "")
                                        if mu.startswith("http") and mu not in img_urls:
                                            img_urls.append(mu)
                            # 被引的是转发记录卡片（Z-8；get_msg 拿到的是原始
                            # 卡片，没有展平文字可比前缀，以 forward 段为准）：
                            # 记录里的图是记录内部的图，不并进当前消息视觉输入
                            if (isinstance(segs, str) and "CQ:forward" in segs) \
                                    or (isinstance(segs, list) and any(
                                        isinstance(s, dict)
                                        and s.get("type") == "forward"
                                        for s in segs)):
                                img_urls = []
                            if txt:
                                it["reply_text"] = txt[:120]
                            if img_urls:
                                # 并进当前消息视觉输入（走 NapCat 图片链，
                                # 视觉分支 base64 直传照常工作）
                                it.setdefault("image_urls", [])
                                for mu in img_urls[:2]:
                                    if mu not in it["image_urls"]:
                                        it["image_urls"].append(mu)
                                it["reply_has_image"] = True
                            if not it.get("reply_to"):
                                sn = ((g.get("sender") or {}).get("nickname")
                                      or g.get("sender_name") or "")
                                it["reply_to"] = {
                                    "sender_name": sn, "text": txt[:60],
                                    "is_bot": str((g.get("sender") or {}).get(
                                        "user_id") or g.get("user_id") or "")
                                    == str(self.login.get("user_id") or "")}
                    except Exception:
                        pass
                    finally:
                        # 补查耗时期间 agent 可能已确认更高 id（收件箱按
                        # id>acked_max 拉取）：入箱前按 _fwd_deferred_push 同一
                        # 规则重编号，否则本条被永久跳过
                        with self.lock:
                            if self.acked_max >= it["id"]:
                                # 新 id 必须越过 acked_max 本身（同 _fwd_deferred_push）
                                self.seq = max(self.seq, self.acked_max) + 1
                                it["id"] = self.seq
                            self.inbox.append(it)
                threading.Thread(target=_enrich_reply,
                                 args=(item, rt_fetch_id),
                                 daemon=True).start()
            else:
                if _fwd_defer:
                    # 推迟入箱等配图（见 _fwd_deferred_push）；期间 agent 可能
                    # 已确认更高 id——推送线程会按需重编号防丢
                    threading.Thread(target=self._fwd_deferred_push,
                                     args=(item, _fwd_ck, _fwd_ts),
                                     daemon=True).start()
                elif _at_defer_ok:
                    # 裸@推迟入箱等前后文（见 _at_deferred_push）
                    threading.Thread(target=self._at_deferred_push,
                                     args=(item, _at_ck),
                                     daemon=True).start()
                else:
                    self.inbox.append(item)
            self.stats["received"] += 1
            if triggered:
                self.stats["triggered"] += 1
            self._mem_push(item, ev.get("message_id"), is_bot=False,
                           text=_wf_hist_text)
        if info.get("wait_follow"):
            # 等到了就接上后续内容：本条已并入原话（布防已撤）。item 组装完
            # 再打日志，id 用此刻的最终编号（延迟推送线程内仍可能因 acked_max
            # 追平而重编号，与其它延迟入箱路径同一口径）
            out("DAEMON_WAIT_FOLLOW_LIVE id=%s chat=%s/%s img=%d"
                % (item["id"], chat_type, chat_id,
                   len(item.get("image_urls") or [])))
        # 观察队列：全量消息（含未触发/非白名单群）供插件旁观学习
        # （on_observe 钩子的数据源；环形上限防内存膨胀，agent 按 seq 拉取）
        with self.lock:
            self._obs_seq += 1
            self._observe.append({
                "seq": self._obs_seq,
                "ts": item.get("ts") or time.time(),
                "chat_type": item.get("chat_type"),
                "chat_id": item.get("chat_id"),
                "chat_name": str(item.get("chat_name") or ""),
                "sender_id": item.get("sender_id"),
                "sender_name": str(item.get("sender_name") or ""),
                "text": str(item.get("text") or "")[:120],
                "triggered": bool(item.get("triggered")),
                # 后台识图按消息编号存描述，要这两项。只在 agent 内部用：外发给
                # 插件观察钩子之前由 agent 摘掉，插件看到的记录与从前一致
                "message_id": str(item.get("message_id") or ""),
                "image_urls": [str(u) for u in (item.get("image_urls") or [])[:4] if u],
            })
            if len(self._observe) > 2000:
                del self._observe[:len(self._observe) - 2000]
        out("AGENT_EVENT " + json.dumps(item, ensure_ascii=False))

    def _fwd_deferred_push(self, it, ck, text_ts):
        """图文合并·延迟入箱（独立线程）：睡 2.5s 后看同发送者的图——
        ① 图晚到/同秒到（ts >= text_ts，QQ 同发图文两条 time 同秒是常态，
        严格 > 会漏并——"帮我搞定这几个人"识别失败实锤）；② 90s 内先发的图
        （用户先贴图再 @机器人聊它，ts >= text_ts - 90）。两种都并入本条
        视觉输入再进收件箱（缓存一次性消费）。收件箱按 id>acked_max 拉取，
        延迟期间若 agent 已确认到更高 id，重新编号防止本条被永久跳过。"""
        time.sleep(2.5)
        got = []
        with self.lock:
            c = self._nearby_img.get(ck)
            if c and (c.get("ts", 0) >= text_ts
                      or c.get("ts", 0) >= text_ts - 90):
                got = list(c.get("urls") or [])[:2]
                self._nearby_img.pop(ck, None)
            self._fwd_pending.pop(ck, None)
            if self.acked_max >= it["id"]:
                # 新 id 必须越过 acked_max 本身（冒烟实测：仅 seq+=1 在
                # seq 落后于 acked_max 时仍会被跳过）
                self.seq = max(self.seq, self.acked_max) + 1
                it["id"] = self.seq
            if got:
                it["image_urls"] = got
                it["merged_nearby_image"] = True
            self.inbox.append(it)
        if got:
            out("DAEMON_FWD_IMG_MERGE id=%s chat=%s/%s (+%d图并入文字条)"
                % (it["id"], it["chat_type"], it["chat_id"], len(got)))

    def _prev_substantive(self, chat_type, chat_id, user_id, within=120):
        """同发送者 within 秒内最后一条有实质内容的消息（裸@补内容用）。
        跳过机器人自己的消息、合并转发记录行与空占位（纯@/表情/语音/无图的
        图占位）；历史按时间追加，倒序扫到超窗即止。带转发记录的行只算
        TA 自己写在记录前面的那段字、不带图。"""
        key = "%s_%s" % (chat_type, chat_id)
        now = time.time()
        with self.lock:
            hist = list(self.mem_history.get(key, []))
        for rec in reversed(hist):
            if rec.get("ts", 0) < now - within:
                return None
            if rec.get("is_bot") or \
                    str(rec.get("sender_id") or "") != str(user_id):
                continue
            txt = str(rec.get("text") or "").strip()
            imgs = rec.get("image_urls")
            _fi = txt.find(_FWD_TEXT_PREFIX)
            if _fi >= 0:
                # 合并转发记录不算实质内容（2026-12-10）：展平后的记录行是
                # 记录内部的话、image_urls 是记录内部的图——并进裸@会把记录里
                # 的话和图当成 TA 刚说的（同历史回捞 / 等到了就接上的既有豁免）。
                # 「自己的字 + 转发记录」的复合行（两处写入点都把 TA 自己的字放在
                # 展平文字前面）只取记录之前 TA 自己的那段字；图不取——分不清
                # 哪张是 TA 自己发的、哪张是记录里的。历史里的那一条不改动。
                txt, imgs = txt[:_fi].strip(), None
                rec = dict(rec, text=txt, image_urls=[])
            has_img = bool(imgs)
            if not has_img and (not txt or txt in ("[表情]", "[语音]", "[图片]")
                                or txt.startswith("@")):
                continue
            return rec
        return None

    def _bare_at_other_image(self):
        """艾特紧跟别人的图（WP-31）：读 (开关, 间隔秒)。缺键＝开、5 秒；只有
        布尔假才算关；间隔钳 1–30、坏值回 5（读取时再钳一次，不依赖写盘的一方）。"""
        rc = self._reply_config()
        try:
            sec = max(1, min(30, int(rc.get("bare_at_other_image_sec", 5))))
        except (TypeError, ValueError):
            sec = 5
        return rc.get("bare_at_other_image_enabled", True) is not False, sec

    def _prev_other_image(self, chat_type, chat_id, at_sender, at_ts, within,
                          at_mid=""):
        """艾特紧跟别人的图（WP-31）：这条@之前紧挨着的那条群消息是另一位群友
        发的带图消息时，回那条历史记录；否则回 None。

        「紧挨着」＝倒着看历史，跳过这条@之后才入史的、机器人自己的消息与这条@
        自己的记录（按消息编号认），碰到的第一条群消息就是它——中间隔了任何
        别的群消息就不并（不越过它去找更早的图）。合并转发记录里的图不取
        （分不清哪张是记录里的，同 _prev_substantive 的处理）。"""
        key = "%s_%s" % (chat_type, chat_id)
        with self.lock:
            hist = list(self.mem_history.get(key, []))
        for rec in reversed(hist):
            rts = rec.get("ts", 0)
            if rts > at_ts or rec.get("is_bot"):
                continue
            if at_mid and str(rec.get("message_id") or "") == str(at_mid):
                continue
            if _FWD_TEXT_PREFIX in str(rec.get("text") or ""):
                return None
            if str(rec.get("sender_id") or "") == str(at_sender):
                return None
            imgs = rec.get("image_urls") or []
            if not imgs or at_ts - rts > within:
                return None
            return rec
        return None

    def _at_deferred_push(self, it, ck):
        """裸@延迟入箱（独立线程）：睡 3s 后取同发送者 120s 内最后一条实质
        消息补进本条——TA 先发内容再@、或先@再补内容都覆盖（等待期补发的
        内容自身触发已被压掉，入史后在这里被捞到）。带正文的@补发会把
        cancel 置位：本条直接丢弃，由那条自己回，绝不对同一内容回两次。

        同发送者规则没捞到东西时，再看一条窄规则（WP-31，2026-12-17 用户定；
        开关默认开——这是用户逐项点头的例外，与「涉及群友数据的功能默认关」
        的常设规矩不同）：这条@之前紧挨着的那条群消息是另一位群友发的、带图、
        距这条@不超过 N 秒 → 把那张图并进本条让模型看图回应，只并图不并字
        （见 _prev_other_image）。"""
        time.sleep(3.0)
        prev = other = None
        _oai_ag = 0
        with self.lock:
            pend = self._at_pending.get(ck)
            self._at_pending.pop(ck, None)
            if pend and pend.get("cancel"):
                return
            prev = self._prev_substantive(it["chat_type"], it["chat_id"],
                                          it.get("sender_id"), within=120)
            if not prev:
                try:
                    _oai_on, _oai_sec = self._bare_at_other_image()
                    if _oai_on:
                        _at_ts = it.get("ts") or 0
                        other = self._prev_other_image(
                            it["chat_type"], it["chat_id"], it.get("sender_id"),
                            _at_ts, within=_oai_sec,
                            at_mid=str(it.get("message_id") or ""))
                        if other:
                            _oai_ag = max(0, int(_at_ts - other.get("ts", 0)))
                except Exception as e:
                    # 新规则出任何岔子都不能让这条@丢掉：退回不并，照旧入箱
                    other = None
                    out("DAEMON_BARE_AT_OTHER_ERR %r" % (e,))
            if self.acked_max >= it["id"]:
                # 延迟期间 agent 可能已确认更高 id——重编号防本条被永久跳过
                self.seq = max(self.seq, self.acked_max) + 1
                it["id"] = self.seq
        if prev:
            pt = str(prev.get("text") or "").strip()
            it["bare_at_prev"] = {"text": pt[:120], "ts": prev.get("ts", 0)}
            it.setdefault("image_urls", [])
            for mu in (prev.get("image_urls") or [])[:2]:
                if mu and mu not in it["image_urls"]:
                    it["image_urls"].append(mu)
            out("DAEMON_BARE_AT_MERGE id=%s chat=%s/%s prev=%.40s img=%d"
                % (it["id"], it["chat_type"], it["chat_id"],
                   pt.replace("\n", " "), len(it["image_urls"])))
        elif other:
            it["bare_at_prev"] = {"text": "", "ts": other.get("ts", 0),
                                  "sender_name": str(other.get("sender_name") or "")[:40],
                                  "other": True, "ago": _oai_ag}
            it.setdefault("image_urls", [])
            for mu in (other.get("image_urls") or [])[:2]:
                if mu and mu not in it["image_urls"]:
                    it["image_urls"].append(mu)
            out("DAEMON_BARE_AT_OTHER_IMG id=%s chat=%s/%s ago=%s img=%d"
                % (it["id"], it["chat_type"], it["chat_id"], _oai_ag,
                   len(it["image_urls"])))
        self.inbox.append(it)

    # ---------- 等到了就接上后续内容（wait_follow，2026-12-03） ----------

    @staticmethod
    def _wf_line_has_text(t):
        """这段文字算「有话」：非空、不是三种占位行、不是转发记录展平行。
        （判定后续记录有没有内容、以及拼接合成条目文字时共用。）"""
        t = str(t or "")
        return bool(t.strip()) and t not in ("[图片]", "[表情]", "[语音]") \
            and not t.startswith(_FWD_TEXT_PREFIX)

    def _wait_follow_emit(self, chat_type, chat_id, anchor, picked):
        """回头找命中：把原话与各条后续记录合成一条直接入箱（不布防、
        不写 mem_history——历史里本来就有那几条原消息）。"""
        it = dict(anchor)
        with self.lock:
            # 收件箱按 id>acked_max 拉取：新 id 必须越过 acked_max 本身
            # （照 _fwd_deferred_push 的重编号写法，否则本条被永久跳过）
            self.seq = max(self.seq, self.acked_max) + 1
            it["id"] = self.seq
        last = picked[-1]
        it["ts"] = last.get("ts")
        it["message_id"] = str(last.get("message_id") or "")
        # 文字：原话在前，各条后续按顺序用 \n 连（纯占位行不连）
        parts = []
        if self._wf_line_has_text(anchor.get("text")):
            parts.append(str(anchor.get("text")))
        for rec in picked:
            if self._wf_line_has_text(rec.get("text")):
                parts.append(str(rec.get("text")))
        it["text"] = "\n".join(parts)
        # 图：原话的图＋各条后续的图，去重，最多 6 个
        urls = []
        for src in [anchor] + picked:
            for u in (src.get("image_urls") or []):
                if u and u not in urls:
                    urls.append(u)
        it["image_urls"] = urls[:6]
        if any(rec.get("image_urls") for rec in picked):
            it["merged_nearby_image"] = True
        it["triggered"] = True
        it["trigger_reason"] = "wait_follow"
        it["wait_follow"] = True
        it["wait_follow_parts"] = len(picked)
        it.pop("base_trigger", None)
        it.pop("botloop_quiet_src", None)
        with self.lock:
            self.inbox.append(it)
            self.stats["triggered"] += 1
            # 像 chat_random 一样记该群接话冷却（R3）：合成条目已回复，
            # 同一群紧接着的消息不该再掷一次骰（防双回）
            self._last_chat_ts[str(chat_id)] = time.time()
        out("DAEMON_WAIT_FOLLOW_BACK id=%s chat=%s/%s parts=%d img=%d"
            % (it["id"], chat_type, chat_id, len(picked), len(it["image_urls"])))

    def wait_follow_handle(self, chat_type, chat_id, sender_id, anchor):
        """POST /wait-follow 的处理体（agent 判「对方话没说完」时登记原话）。
        ① 回头找：内存历史里同一发送者、原话之后、窗口内、triggered 为假、
        有内容的记录——找到就合成一条直接入箱，不布防；
        ② 没找到才布防（同键覆盖），过期项顺手清掉。
        开关关：什么都不做（回 on=false）。"""
        rc = self._reply_config()
        if rc.get("wait_follow_enabled", True) is False:
            return {"ok": True, "on": False}
        win = int(rc.get("wait_follow_window_sec", 60))
        now = time.time()
        anchor = anchor if isinstance(anchor, dict) else {}
        ck = "%s_%s_%s" % (chat_type, chat_id, sender_id)
        hk = "%s_%s" % (chat_type, chat_id)
        anchor_ts = float(anchor.get("ts") or 0)
        anchor_mid = str(anchor.get("message_id") or "")
        with self.lock:
            hist = list(self.mem_history.get(hk, []))
        picked = []
        for rec in hist:
            ts = float(rec.get("ts") or 0)
            if ts < anchor_ts:          # 原话之后（同秒也算）
                continue
            if now - ts > win:          # 窗口外
                continue
            if rec.get("is_bot") or \
                    str(rec.get("sender_id") or "") != str(sender_id):
                continue
            if anchor_mid and str(rec.get("message_id") or "") == anchor_mid:
                continue                # 原话自己
            if str(rec.get("text") or "").startswith(_FWD_TEXT_PREFIX):
                # 转发记录行整条不挑（R1）：image_urls 是记录内部的图，
                # 当普通图并进合成条目映射会错（同 L1067-1080 两处既有豁免）
                continue
            if rec.get("triggered") is not False:
                continue                # 缺这个键的旧记录一律不挑
            if not (rec.get("image_urls")
                    or self._wf_line_has_text(rec.get("text"))):
                continue                # 没内容（空占位不算）
            picked.append(rec)
        if picked:
            self._wait_follow_emit(chat_type, chat_id, anchor, picked)
            return {"ok": True, "picked": len(picked)}
        with self.lock:
            # 过期项顺手清掉
            for k in [k for k, v in self._wait_follow.items()
                      if now > float(v.get("until") or 0)]:
                self._wait_follow.pop(k, None)
            self._wait_follow[ck] = {"until": now + win,
                                     "sender_id": sender_id,
                                     "anchor": anchor}
        out("DAEMON_WAIT_FOLLOW_ARM chat=%s/%s win=%ds"
            % (chat_type, chat_id, win))
        return {"ok": True, "picked": 0}

    def _mem_push(self, item, message_id, is_bot, text=None, n_images=0):
        # 同一 message_id 只入历史一次：机器人自发消息会经历「发送成功入史」
        # 和 NapCat message_sent 回显入史两条路径，不去重会把"你"的话记两遍，
        # 模型容易把其中一条误读成对方说的（复读/自己接自己话的根因）。
        mid = str(message_id or "")
        if mid and mid in self.msg_id_index:
            # 占位升级：回显先到时 record/图片只有「[语音]/空」占位文本，
            # 之后带真实文本的写入（_send_one 传了语音说的内容）应覆盖占位——
            # 否则模型看不到自己语音说了什么（跨会话复读的根因之一）
            if is_bot and text:
                hist = self.mem_history.get(
                    "%s_%s" % (item.get("chat_type"), item.get("chat_id")))
                if hist:
                    for rec in reversed(hist):
                        if str(rec.get("message_id")) == mid:
                            old = str(rec.get("text") or "")
                            if old in ("", "[语音]", "[图片]", "[表情包]"):
                                rec["text"] = text
                                if n_images and not rec.get("n_images"):
                                    rec["n_images"] = n_images
                            break
            return
        rec = {
            "ts": item.get("ts") or now_ts(),
            "message_id": mid,
            "sender_id": item.get("sender_id"),
            "sender_name": ("BOT" if is_bot else item.get("sender_name")),
            "is_bot": is_bot,
            "text": text if text is not None else item.get("text", ""),
            "n_images": n_images,
            # 这条消息当时有没有触发回复（2026-12-03 起记录）：「等到了就接上
            # 后续内容」回头找时只认 triggered 为假的记录——触发过的消息已经
            # 被回过，不能再并进后续
            "triggered": bool(item.get("triggered")),
            # 存前 2 张图 URL：之后有人引用这条消息时，被引原图可以
            # 补进视觉输入（历史路径此前只有 n_images 计数，图拿不到）。
            # 上限 600：QQ 图床链接带 rkey 签名，普遍 300 字符以上——此前截到
            # 200 等于把签名截掉，取图一律 Bad Request（线上历史 105 条里 97 条
            # 是截断的，「引用一张图来问」时原图基本取不到）
            "image_urls": [str(u)[:600]
                           for u in (item.get("image_urls") or [])[:2]],
        }
        self.mem_history["%s_%s" % (item.get("chat_type"), item.get("chat_id"))].append(rec)
        if message_id:
            self.msg_id_index[str(message_id)] = is_bot
            if len(self.msg_id_index) > 4000:
                for k in list(self.msg_id_index.keys())[:2000]:
                    del self.msg_id_index[k]

    def _group_whitelist(self):
        """群白名单热加载（mtime 秒级失效）：来源 group_whitelist.json（管理 UI 维护），
        返回生效条目 {"enabled","allow_all","groups"}。本进程只读不写。
        文件不存在（从没配置过）：回退启动参数 --groups——有值只对这些群生效，
        没有值 allow_all=True（所有群生效），即新装用户的默认行为。
        文件存在但读不出来：沿用本进程上一份成功读到的内容；第一份就坏则
        保守处理（allow_all=False、groups=[]，不在任何群生效）。
        文件修好后 sig 变化，下一条消息即用新内容。
        顺带维护 self._wl_state / self._wl_error 供 /status 展示（S20）。"""
        sig = file_sig(GROUP_WHITELIST_PATH)
        if sig != self._wl_sig:
            entry, lst, err = load_group_whitelist_file()
            state, error = "file", ""
            if lst == "missing":
                groups = [str(x) for x in self.cfg.get("group_whitelist", [])]
                entry = {"enabled": True,
                         "allow_all": not groups,
                         "groups": groups}
                state = "default_all" if not groups else "default_groups"
            elif lst == "bad":
                error = err
                if self._wl_last_good is not None:
                    entry = self._wl_last_good
                    state = "stale"
                else:
                    entry = {"enabled": True, "allow_all": False, "groups": []}
                    state = "broken"
                # 每个文件签名只报一次，不随每条消息刷屏。file_sig 在「刚写完」
                # 窗口内会带一维每次递增的序号（Z-35），同一份坏文件连着几次调用
                # 签名都不同——去重按稳定的前两维（mtime_ns + size）算
                if sig[:2] != self._wl_bad_sig:
                    self._wl_bad_sig = sig[:2]
                    out("AGENT_LOG {\"msg\": \"WL_FILE_BAD\", \"detail\": %s}"
                        % json.dumps(err, ensure_ascii=False))
            else:
                self._wl_last_good = entry
            if not entry.get("enabled", True):
                state = "disabled"   # 总开关关着：如实上报，wl_error 另说文件健康
            with self.lock:
                self._wl_cache = entry
                self._wl_sig = sig
                self._wl_state = state
                self._wl_error = error
        return self._wl_cache

    def _group_allowed(self, group_id):
        entry = self._group_whitelist()
        if not entry.get("enabled", True):
            return False
        bl = [str(x) for x in self.cfg.get("group_blacklist", [])]
        g = str(group_id)
        if g in bl:
            return False
        if entry.get("allow_all"):
            return True
        # 名单模式：只有列表里的群放行；列表为空 = 不在任何群生效
        # （旧实现空列表落到"放行"，管理台"清空即闭嘴"的承诺落空——S20）
        return g in entry.get("groups", [])

    def _private_config(self):
        """私聊配置热加载（mtime 秒级失效，来源 private_config.json，daemon 只读）。"""
        sig = file_sig(PRIVATE_CONFIG_PATH)
        if sig != self._pc_sig:
            with self.lock:
                self._pc_cache = load_private_config_file()
                self._pc_sig = sig
        return self._pc_cache

    def _user_blacklist(self):
        """用户黑名单热加载（来源 app_config.json 的 user_blacklist，管理台维护）。

        黑名单优先级最高：命中即丢弃——不进收件箱、不进记忆历史、不触发任何
        回复模式（群聊/私聊/@/关键词/戳一戳全部无效）。
        """
        import qq_common as _C
        try:
            sig = file_sig(str(_C.APP_CONFIG_PATH))
        except Exception:
            sig = None
        if getattr(self, "_bl_sig", "_") != sig:
            try:
                bl = [str(x) for x in (_C.load_app_config().get(
                    "user_blacklist") or [])]
            except Exception:
                bl = []
            with self.lock:
                self._bl_cache = set(bl)
                self._bl_sig = sig
        return self._bl_cache

    def _reply_config(self):
        """回复模式配置热加载（mtime 秒级失效，来源 reply_config.json，daemon 只读）。"""
        sig = file_sig(REPLY_CONFIG_PATH)
        if sig != self._rc_sig:
            with self.lock:
                self._rc_cfg = load_reply_config_file()
                self._rc_sig = sig
        return self._rc_cfg

    def _group_modes(self):
        """分群回复模式覆盖热加载（mtime 秒级失效，来源 group_reply_modes.json）。"""
        sig = file_sig(GROUP_MODES_PATH)
        if sig != self._gm_sig:
            modes = {}
            try:
                with open(GROUP_MODES_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    for gid, ov in data.items():
                        if isinstance(ov, dict):
                            modes[str(gid)] = ov
            except (OSError, ValueError):
                modes = {}
            with self.lock:
                self._gm_cache = modes
                self._gm_sig = sig
        return self._gm_cache

    def _reply_config_for(self, chat_type, chat_id):
        """按会话取生效配置：全局默认 + 群级覆盖合并（字段级，未覆盖项回落全局）。"""
        cfg = dict(self._reply_config())
        if chat_type != "group":
            return cfg
        ov = self._group_modes().get(str(chat_id))
        if not isinstance(ov, dict):
            return cfg
        if ov.get("paused"):
            cfg["paused"] = True
        mode = ov.get("reply_mode")
        if mode in ("standard", "keyword", "chat"):
            cfg["reply_mode"] = mode
        if isinstance(ov.get("keywords"), list):
            cfg["keywords"] = [str(k).strip() for k in ov["keywords"]
                               if str(k).strip()][:50]
        try:
            cfg["chat_probability"] = min(1.0, max(
                0.0, float(ov.get("chat_probability", cfg["chat_probability"]))))
        except (TypeError, ValueError):
            pass
        try:
            cfg["chat_min_interval_sec"] = max(0, min(
                3600, int(ov.get("chat_min_interval_sec",
                                 cfg["chat_min_interval_sec"]))))
        except (TypeError, ValueError):
            pass
        return cfg

    def _is_bursting(self, chat_type, chat_id, sender_id, gap=3.0):
        """碎片合并判定：此人 gap 秒内在同一会话连发了 2+ 条消息（还在打字中）。
        开启 burst_merge 后，主动触发（关键词/闲聊）在连发期间暂缓处理。"""
        if not self._reply_config().get("burst_merge_enabled", True):
            return False
        key = "%s_%s" % (chat_type, chat_id)
        with self.lock:
            dq = self.mem_history.get(key, deque())
            ts_list = [r.get("ts", 0) for r in list(dq)[-6:]
                       if str(r.get("sender_id")) == str(sender_id)
                       and not r.get("is_bot")]
        if not ts_list:
            return False
        now = time.time()
        if len(ts_list) == 1:
            # 差一修复（2026-11-25）：判定发生在当前消息入史之前——历史里
            # 只有 1 条同人消息时，正是此人「第 2 条消息到达」的瞬间。只要
            # 它与上一条间隔 < gap 也算连发（此前要求 ≥2 条，同一个人的
            # 第 2 条消息永远判定不到，碎片合并对两人对话从未生效）。
            return now - ts_list[-1] < gap
        # 最后一条距今 < gap 且倒数第二条距今 < gap*3 → 连发中
        return (now - ts_list[-1] < gap) and (now - ts_list[-2] < gap * 3)

    def send_file(self, chat_type, chat_id, file_path, allow_any=False):
        """发送文件到私聊/群（NapCat upload_private_file/upload_group_file）。
        安全（P1 修复）：默认只允许数据目录内的文件；allow_any=True 仅限
        设备操控通道（agent 侧已做主人鉴权+保护目录校验后才传）——与
        send_image 的 allow_any 同一设计。扩展名黑名单挡可执行文件外传。"""
        import urllib.parse as _up
        p = os.path.realpath(os.path.abspath(os.path.expanduser(str(file_path))))
        if not allow_any:
            data_root = os.path.realpath(DATA_DIR)
            if not p.startswith(data_root.rstrip("\\/") + os.sep):
                raise ValueError(
                    "文件发送默认仅限数据目录 %s 之内（设备操控通道除外）: %s"
                    % (data_root, p))
        _bad_ext = (".exe", ".bat", ".cmd", ".ps1", ".msi", ".scr", ".com",
                    ".pif", ".vbs", ".js", ".jse", ".wsf", ".lnk")
        if os.path.splitext(p)[1].lower() in _bad_ext:
            raise ValueError("拒绝发送可执行/脚本文件: %s" % os.path.basename(p))
        if not os.path.isfile(p):
            raise FileNotFoundError("文件不存在: %s" % p)
        if chat_type == "private":
            action, params = "upload_private_file", {
                "user_id": int(chat_id), "file": p,
                "name": os.path.basename(p)}
        else:
            action, params = "upload_group_file", {
                "group_id": int(chat_id), "file": p,
                "name": os.path.basename(p)}
        data = self._call_action(action, params, timeout=120)
        return {"ok": True, "data": data}

    _AI_NAME_RE = re.compile(
        r"(?i)(?<![a-z0-9])(ai|a\.i|bot|gpt|deepseek|claude|gemini|glm|kimi|qwen"
        r"|通义|千问|文心|豆包|智谱|moonshot|llm|大模型|人工智能|机器人|assistant)(?![a-z0-9])")

    # ---------- AI 互聊·判定落盘（botloop_verdicts.json） ----------

    def _verdicts_refresh(self):
        """按文件签名热加载判定表：签名没变直接返回（stat 很便宜）；
        文件不存在或解析失败 → 当空表（记一行日志，不影响消息处理）。"""
        sig = file_sig(BOTLOOP_VERDICTS_PATH)
        if sig == self._verdicts_sig:
            return
        self._verdicts_sig = sig
        data = None
        try:
            with open(BOTLOOP_VERDICTS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            # 只在文件（按稳定的前两维算）换了的时候记一行：file_sig 在「刚写完」
            # 窗口内带递增序号（Z-35），同一份坏文件连着几次调用签名都不同
            if sig is not None and sig[:2] != self._verdicts_bad_sig:
                self._verdicts_bad_sig = sig[:2]
                out("BOTLOOP_VERDICT_LOAD_EMPTY sig=%r（当空表）" % (sig,))
            data = {}
        table = {}
        for k, v in (data or {}).items():
            try:
                if isinstance(v, dict) and v.get("kind") in BOTLOOP_VERDICT_TTL:
                    table[str(k)] = {"kind": str(v.get("kind")),
                                     "ts": float(v.get("ts") or 0)}
            except (TypeError, ValueError):
                continue        # 单条坏了丢单条，不让整表加载炸进消息处理
        with self.lock:
            self._verdicts = table

    def _verdict_of(self, sender_id):
        """发送者当前生效的判定（"human"/"bot"），过期/无记录返回 None。"""
        self._verdicts_refresh()
        with self.lock:
            v = self._verdicts.get(str(sender_id or ""))
        if not v:
            return None
        ttl = BOTLOOP_VERDICT_TTL.get(v.get("kind"), 0)
        if ttl and time.time() - float(v.get("ts") or 0) <= ttl:
            return v.get("kind")
        return None

    def _verdict_save(self, sender_id, kind):
        """写入一条判定（读-改-写整表，tmp+os.replace 原子替换）。
        失败只记 BOTLOOP_VERDICT_SAVE_FAIL，绝不把异常抛进消息处理。"""
        try:
            self._verdicts_refresh()
            with self.lock:
                table = dict(self._verdicts)
            table[str(sender_id or "")] = {"kind": str(kind), "ts": time.time()}
            text = json.dumps(table, ensure_ascii=False, indent=2)
            import pathlib
            p = pathlib.Path(BOTLOOP_VERDICTS_PATH)
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            last = None
            for attempt in range(6):
                try:
                    os.replace(str(tmp), str(p))
                    break
                except PermissionError as e:
                    last = e
                    time.sleep(0.08 * (attempt + 1))
            else:
                # 兜底：就地覆盖（同 qq_common.save_app_config 的做法）；再失败才记日志
                p.write_text(text, encoding="utf-8")
            self._verdicts_sig = file_sig(BOTLOOP_VERDICTS_PATH)
            with self.lock:
                self._verdicts = table
        except Exception as e:
            out("BOTLOOP_VERDICT_SAVE_FAIL %r" % e)

    def _is_owner_qq(self, sender_id):
        """发送者是否主人（app_config.owner_qq，与 agent 侧 owner_qq() 同源）。
        热加载按文件签名失效（同 _reply_config 的做法，每条消息只 stat 一次）。"""
        import qq_common as _C
        sig = file_sig(str(_C.APP_CONFIG_PATH))
        if sig != self._owner_sig:
            try:
                self._owner_qq_val = str(
                    load_app_config().get("owner_qq") or "").strip()
            except Exception:
                self._owner_qq_val = ""
            self._owner_sig = sig
        oq = self._owner_qq_val
        return bool(oq) and str(sender_id or "") == oq

    def _botloop_hit(self, chat_type, chat_id, sender_id,
                     sender_name="", min_partner=7, min_mine=4):
        """AI 互聊检测（多信号，用户实测两次放宽：回复快的真人会被误判——
        曾把 100 秒连发 8 条倾诉的真人判成 AI）。三条触发线满足其一才试探，
        "回得快/连发多条"本身不再是充分条件：
          ① 硬量：partner ≥12 且 mine ≥6——真 AI 互刷是分钟级高速乒乓，
            人类倾诉/抢话（8-10 条/150s）不该触发
          ② 昵称线：partner ≥7 且 mine ≥4 且群昵称带 AI 特征词（仅辅助，不定论）
          ③ 节奏线：partner ≥10 且 mine ≥4 且发送间隔机械规律
            （≥4 个间隔的变异系数 <0.30；人类打字忽快忽慢，AI 接近匀速）
        cleared 后的「不配合」升级门槛更高（10/6），避免真人被问一次就被静默。"""
        cfg = self._reply_config()
        if not cfg.get("botloop_guard_enabled", True):
            return False
        # 主人永不试探；30 天内 verify 判成真人的也不试探（长期记忆）——
        # 两者都在计数之前短路：不命中、也不计数。
        if self._is_owner_qq(sender_id) or self._verdict_of(sender_id) == "human":
            return False
        key = "%s_%s" % (chat_type, chat_id)
        now = now_ts()
        with self.lock:
            recs = list(self.mem_history.get(key, []) or [])
        pts = sorted(r.get("ts", 0) for r in recs
                     if str(r.get("sender_id")) == str(sender_id)
                     and not r.get("is_bot") and now - r.get("ts", 0) <= 150)
        mine = sum(1 for r in recs if r.get("is_bot") and now - r.get("ts", 0) <= 240)
        partner = len(pts)
        if partner >= 12 and mine >= 6:
            return True
        if partner >= min_partner and mine >= min_mine \
                and sender_name and self._AI_NAME_RE.search(str(sender_name)):
            return True
        if partner >= max(min_partner, 10) and mine >= min_mine and len(pts) >= 4:
            gaps = [b - a for a, b in zip(pts, pts[1:])]
            mean = sum(gaps) / len(gaps)
            if mean > 0:
                var = sum((g - mean) ** 2 for g in gaps) / len(gaps)
                if (var ** 0.5) / mean < 0.30:
                    return True
        return False

    def _botloop_gate(self, chat_type, chat_id, sender_id, sender_name="",
                      info=None):
        """互聊检测状态机（所有群触发路径共用门，含 @ / 引用回复）：
        None=不拦截；返回 (True,"botloop_probe")=让 agent 发人设化试探；
        (True,"botloop_verify")=试探已发出（asked）后对方的第一条消息，交给
        agent 判定（判定期间后续消息静默）；
        (False,"botloop")=静默：confirmed 冷却中 / quiet 降温中 / probe 命中
        但 agent 还没发问（300 秒内，等预判与试探生成）/ 发问后判定进行中；
        (True,"botloop_quiet")=反复撞线或不配合升级触发「悄悄降温+通知」
        （WP-02，只在 botloop_quiet_mode 打开时出现；来源记进
        info["botloop_quiet_src"]=repeat|uncooperative）。
        cleared 相=问过一次但不是 AI（或没正面回答），1 小时内不再试探、正常聊；
        带 human_pending 的 cleared 要等这 1 小时平安到期才落盘 human（期间
        又撞升级线则按不配合处理、不落 human）。
        状态仅存内存（重启即清，重新试探一轮即可）。"""
        if not self._reply_config().get("botloop_guard_enabled", True):
            return None
        # 主人永不试探：任何相态（probe/verify/confirmed/cleared）都不进
        if self._is_owner_qq(sender_id):
            return None
        bkey = "%s|%s|%s" % (chat_type, chat_id, sender_id)
        now = time.time()
        st = self._botloop.get(bkey)
        # 反复撞线硬信号（WP-02）：只在悄悄降温开关打开时计数（开关关时不多算，
        # 走原路径）。hit_now 在此算一次，函数末尾直接复用（同一批历史，结果
        # 一致）；「一轮撞线」＝hit 从 False 变 True 的上升沿，连续为 True 只算
        # 一轮；每个发送者只留时间窗内的轮次
        _quiet_on = self._reply_config().get("botloop_quiet_mode", False) is True
        hit_now = False
        if _quiet_on:
            hit_now = self._botloop_hit(chat_type, chat_id, sender_id, sender_name)
            _rc = self._botloop_rounds.get(bkey)
            if _rc is None:
                _rc = {"times": [], "prev": False}
                self._botloop_rounds[bkey] = _rc
            _win = self._botloop_repeat_window_v() * 60
            _rc["times"] = [t for t in _rc["times"] if t >= now - _win]
            if hit_now and not _rc["prev"]:
                _rc["times"].append(now)
            _rc["prev"] = bool(hit_now)
            if len(_rc["times"]) >= self._botloop_repeat_hits_v() \
                    and (st or {}).get("phase") not in ("quiet", "confirmed"):
                _nrounds = len(_rc["times"])
                if info is not None:
                    info["botloop_quiet_src"] = "repeat"
                self.botloop_report(chat_type, chat_id, sender_id, False,
                                    quiet=True,
                                    quiet_min=self._botloop_quiet_minutes_v())
                _rc["times"] = []    # 触发后清零，quiet 结束重新计
                out("AGENT_LOG {\"msg\": \"botloop_repeat\", \"chat\": %s, "
                    "\"sender\": %s, \"rounds\": %d, \"window_min\": %d}"
                    % (json.dumps(str(chat_id)), json.dumps(str(sender_id)),
                       _nrounds, self._botloop_repeat_window_v()))
                return True, "botloop_quiet"
        if st:
            ph = st.get("phase")
            if ph == "confirmed":
                if now < st.get("until", 0):
                    return False, "botloop"
                del self._botloop[bkey]          # 冷却结束，恢复正常
            elif ph == "quiet":
                # 悄悄降温：与 confirmed 同样的完全静默；到期直接删状态
                # （不转 cleared），后半段的正常逻辑照走
                if now < st.get("until", 0):
                    return False, "botloop"
                del self._botloop[bkey]
            elif ph == "probe":
                if not st.get("asked"):
                    # 命中后 agent 还要做模型预判、生成试探（开关开还要私聊
                    # 主人），这几秒里对方再说话不是「回答」——先静默等结果
                    if now - st.get("ts", 0) <= 300:
                        return False, "botloop"
                    # 300 秒还没发问＝agent 一直没发（生成失败等），不问了
                    self._botloop[bkey] = {"phase": "cleared", "ts": now}
                    out("AGENT_LOG {\"msg\": \"botloop_probe_nosend\", "
                        "\"chat\": %s, \"sender\": %s}"
                        % (json.dumps(str(chat_id)), json.dumps(str(sender_id))))
                    return None
                if now - st.get("asked", 0) <= 600:  # 发问后 10 分钟内等回答
                    if st.get("verifying"):
                        return False, "botloop"   # 上一条还在判定，先静默
                    st["verifying"] = True   # 只把发问后第一条消息送去判定
                    return True, "botloop_verify"
                # 试探无回应：不是高频互聊，1 小时内不再问，正常聊
                self._botloop[bkey] = {"phase": "cleared", "ts": now}
                return None
            elif ph == "cleared":
                if now - st.get("ts", 0) <= 3600:
                    # 刚问过：正常聊，但若对方完全无视提问、又持续高频互引
                    # （相隔 >2 分钟算新的一轮），累计 2 轮即冷处理 30 分钟——
                    # AI 不会正面回答「你是不是AI」却会继续刷，真人被问通常会回应。
                    if self._botloop_hit(chat_type, chat_id, sender_id, sender_name,
                                         10, 6) \
                            and now - st.get("last_hit", 0) > 120:
                        st["last_hit"] = now
                        st["hits"] = int(st.get("hits", 0)) + 1
                        if st["hits"] >= 2:
                            if _quiet_on:
                                # 悄悄降温开关打开（WP-02）：不配合也走「降温+通知」，
                                # 不再进 confirmed；开关关时照旧 confirmed 30 分钟
                                if info is not None:
                                    info["botloop_quiet_src"] = "uncooperative"
                                self.botloop_report(chat_type, chat_id, sender_id,
                                                    False, quiet=True,
                                                    quiet_min=self._botloop_quiet_minutes_v())
                                return True, "botloop_quiet"
                            self._botloop[bkey] = {"phase": "confirmed",
                                                   "until": now + 1800}
                            out("AGENT_LOG {\"msg\": \"botloop_uncooperative\", "
                                "\"chat\": %s, \"sender\": %s}"
                                % (json.dumps(str(chat_id)),
                                   json.dumps(str(sender_id))))
                            return False, "botloop"
                    return None                  # 刚问过，正常放行
                if st.get("human_pending"):
                    # 「否认是 AI」的一方观察期满（这 1 小时没再撞升级线），
                    # 现在才落盘 human 30 天；期间升级成 confirmed 的走不到这
                    self._verdict_save(sender_id, "human")
                    out("AGENT_LOG {\"msg\": \"botloop_verdict_human\", "
                        "\"chat\": %s, \"sender\": %s}"
                        % (json.dumps(str(chat_id)), json.dumps(str(sender_id))))
                del self._botloop[bkey]
        # 开关打开时复用开头算好的 hit_now（同一批历史，结果一致）；这里补查
        # 一次判定文件：cleared 到期刚落盘 human 的情形 hit_now 是落盘前算的，
        # 不能把刚标过的真人再送进试探（_botloop_hit 末尾现算时自带这道闸）
        if ((hit_now if _quiet_on
             else self._botloop_hit(chat_type, chat_id, sender_id, sender_name))
                and self._verdict_of(sender_id) != "human"):
            # 7 天内 verify 判成 AI 的长期记忆：跳过试探，直接进 confirmed 冷却
            # （冷却时长与 botloop_report 同源：botloop_cooldown_min，钳在 10~1440）
            if self._verdict_of(sender_id) == "bot":
                try:
                    mins = max(10, min(1440, int(self._reply_config().get(
                        "botloop_cooldown_min", 60) or 60)))
                except (TypeError, ValueError):
                    mins = 60
                self._botloop[bkey] = {"phase": "confirmed",
                                       "until": now + mins * 60}
                out("AGENT_LOG {\"msg\": \"botloop_verdict_bot\", \"chat\": %s, "
                    "\"sender\": %s, \"cooldown_min\": %d}"
                    % (json.dumps(str(chat_id)), json.dumps(str(sender_id)), mins))
                return False, "botloop"
            self._botloop[bkey] = {"phase": "probe", "ts": now}
            out("AGENT_LOG {\"msg\": \"botloop_probe\", \"chat\": %s, \"sender\": %s}"
                % (json.dumps(str(chat_id)), json.dumps(str(sender_id))))
            return True, "botloop_probe"
        return None

    def botloop_report(self, chat_type, chat_id, sender_id,
                       confirmed, cooldown_min=60, precheck=False,
                       quiet=False, quiet_min=15,
                       asked=False, probation=False):
        """agent 判定回执：confirmed=True → 该发送者进入冷却（非永久）并落盘
        bot 判定（7 天内再命中直接冷却，不再试探）；
        False → 记为"问过但不是 AI"，1 小时内不再试探、正常聊天
        （不能直接清状态：高频还在，清了会立刻再次命中、反复问"你是不是AI"），
        并落盘 human 判定（30 天内不再试探）；precheck=True 是发问前预判
        跳过的弱证据，只进 cleared 1 小时，不落盘。
        asked=True：试探真的发出去了——只给 probe 相补记 asked 时间戳
        （相不是 probe 就是空操作），不改相、不落盘；此后对方的下一条消息
        闸门才当「回答」放行判定。
        probation=True：verify 判"像真人"的缓期落盘——只进 cleared 1 小时并带
        human_pending，这 1 小时里没再撞升级线，闸门到期时才落盘 human。
        quiet=True：「悄悄降温」——不落任何判定，直接静默 quiet_min 分钟
        （钳 1–120），到期后闸门删状态恢复正常。"""
        bkey = "%s|%s|%s" % (chat_type, chat_id, sender_id)
        if quiet:
            try:
                mins = int(quiet_min) if quiet_min is not None else 15
            except (TypeError, ValueError):
                mins = 15
            mins = max(1, min(120, mins))
            with self.lock:
                self._botloop[bkey] = {"phase": "quiet",
                                       "until": time.time() + mins * 60}
            out("AGENT_LOG {\"msg\": \"botloop_quiet\", \"chat\": %s, "
                "\"sender\": %s, \"quiet_min\": %d}"
                % (json.dumps(str(chat_id)), json.dumps(str(sender_id)), mins))
            return {"ok": True}
        with self.lock:
            if asked:
                st = self._botloop.get(bkey)
                if st and st.get("phase") == "probe":
                    st["asked"] = time.time()
                return {"ok": True}
            if confirmed:
                try:
                    mins = max(10, min(1440, int(cooldown_min or 60)))
                except (TypeError, ValueError):
                    mins = 60
                self._botloop[bkey] = {"phase": "confirmed",
                                       "until": time.time() + mins * 60}
            else:
                _new = {"phase": "cleared", "ts": time.time()}
                if probation:
                    _new["human_pending"] = True
                self._botloop[bkey] = _new
        if confirmed:
            self._verdict_save(sender_id, "bot")
        elif not precheck and not probation:
            self._verdict_save(sender_id, "human")
        out("AGENT_LOG {\"msg\": \"botloop_report\", \"sender\": %s, \"confirmed\": %s}"
            % (json.dumps(str(sender_id)), json.dumps(bool(confirmed))))
        return {"ok": True}

    def _peer_talk_window(self):
        """群友对话抑制窗口（秒），配置 peer_talk_window_sec，默认 90。"""
        try:
            return max(0, int(self._reply_config().get("peer_talk_window_sec", 90)))
        except (TypeError, ValueError):
            return 90

    def _botloop_quiet_minutes_v(self):
        """悄悄降温时长（分钟），钳 1–120，默认 15（WP-02 反复撞线触发用）。"""
        try:
            return max(1, min(120, int(self._reply_config().get(
                "botloop_quiet_minutes", 15))))
        except (TypeError, ValueError):
            return 15

    def _botloop_repeat_hits_v(self):
        """反复撞线轮数上限，2026-12-02 起固定为 3（用户定）；旧键不再读。"""
        return 3

    def _botloop_repeat_window_v(self):
        """反复撞线时间窗（分钟），2026-12-02 起固定为 30（用户定）；旧键不再读。"""
        return 30

    def _mark_peer_talk(self, chat_type, chat_id):
        """记录「群友正在互相对话」：该会话 90 秒内的裸消息不做闲聊插话。
        状态仅存内存。"""
        with self.lock:
            self._peer_talk["%s_%s" % (chat_type, chat_id)] = time.time()

    def _decide_trigger(self, chat_type, info, chat_id=""):
        if chat_type == "private":
            return True, "private"
        cfg = self._reply_config_for(chat_type, chat_id)
        # 分群「暂停回应」：该群一切回应停止（@/回复也不触发），群仍留在白名单
        if cfg.get("paused"):
            return False, "group_paused"
        # AI 互聊检测：放在所有触发路径之前——另一个 AI 会用「引用回复/@机器人」
        # 绕过闲聊概率，只挂在 chat_random 上时形同虚设（实测两个 AI 互引聊了 5 分钟）。
        # 节奏未命中时返回 None，对正常聊天零影响。
        gate = self._botloop_gate(chat_type, chat_id, info.get("sender_id", ""),
                                  info.get("sender_name", ""), info=info)
        if gate:
            # 命中闸门时照常算一遍「没有这道闸门时本来的触发」（M1 返工 1）：
            # agent 发问前预判放行（precheck=False）时按它走正常处理路径，
            # @/引用机器人的消息不能石沉大海。只在覆盖成 botloop_probe 且
            # 本来就会触发时记入 info["base_trigger"]。
            _base_t, _base_r = self._decide_trigger_normal(chat_type, info,
                                                           chat_id, cfg)
            if gate[1] == "botloop_probe" and _base_t:
                info["base_trigger"] = _base_r
            return gate
        return self._decide_trigger_normal(chat_type, info, chat_id, cfg)

    def _decide_trigger_normal(self, chat_type, info, chat_id="", cfg=None):
        """闸门之后的常规触发判定（原 _decide_trigger 的后半段，行为不变）。"""
        if cfg is None:
            cfg = self._reply_config_for(chat_type, chat_id)
        if info["at_me"] and self.cfg.get("mention_trigger", True):
            return True, "at"
        if info["has_reply"] and self.cfg.get("reply_to_bot_trigger", True):
            rid = info["reply_id"]
            if rid and self.msg_id_index.get(str(rid)):
                return True, "reply_to_bot"
        # 安静模式：@/回复机器人不受影响，其余群触发（关键词/闲聊）全部静默
        with self.lock:
            quiet_until = self.quiet_until
        if quiet_until and time.time() < quiet_until:
            return False, "quiet"
        # 结构性防插嘴：消息明确指向他人时，主动插话一律不触发
        # （@我/回复我的消息在上面已放行；走到这里说明没@我也没回复我）
        if info["at_users"] and not info["at_me"]:
            self._mark_peer_talk(chat_type, chat_id)
            return False, "at_other"
        if info["has_reply"]:
            self._mark_peer_talk(chat_type, chat_id)
            return False, "reply_other"
        # 群友对话进行中抑制（用户实测：引用+@别的群友后的裸短消息「没」
        # 「告诉我」还会被闲聊抽样抽中，机器人对着别人的对话接话）——
        # 近 90 秒内出现过群友间 @/引用 时，关键词/闲聊主动插话一律跳过；
        # @我/回复我不受影响（上面已放行）
        now2 = time.time()
        with self.lock:
            pt_ts = self._peer_talk.get("%s_%s" % (chat_type, chat_id), 0.0)
        if now2 - pt_ts < self._peer_talk_window():
            return False, "peer_talk"
        # 安抚性短词定向判定（2026-11-13 实测：群友互相"摸摸"安慰被当
        # 成对机器人说，连回两次）：摸摸/抱抱这类词是对「上一条消息的
        # 说话人」的回应——上一条不是机器人（是群友在互相安慰）就不触发；
        # 紧跟机器人自己的话（人设说了难过的事被群友摸摸）→ 是对机器人
        # 说的，放行。@/回复路径在上面已放行，不受影响。
        _txt_c = str(info["text"] or "").strip().rstrip("~～!！。.")
        if chat_type == "group" and _COMFORT_RE.fullmatch(_txt_c):
            _key_h = "%s_%s" % (chat_type, chat_id)
            with self.lock:
                _hist = self.mem_history.get(_key_h, deque())
                _last_spoke_to = None
                for _r in reversed(list(_hist)[-8:]):
                    if _r.get("ts", 0) < time.time() - 300:
                        break
                    _last_spoke_to = _r
                    break
            if not (_last_spoke_to and _last_spoke_to.get("is_bot")):
                return False, "comfort_peer"
        # 同文短消息复读防双回（同场景另一半）：同发送者 3 分钟内已发过
        # 一模一样的短消息、且机器人回过那条 → 这条不再掷骰（实测：两次
        # "摸摸"间隔 66s 越过 45s 闲聊冷却各自掷中，连回两次）。
        if chat_type == "group" and len(_txt_c) <= 12 and _txt_c:
            _key_h = "%s_%s" % (chat_type, chat_id)
            with self.lock:
                _hist2 = list(self.mem_history.get(_key_h, []))[-12:]
            for _i in range(len(_hist2) - 1, -1, -1):
                _r = _hist2[_i]
                if time.time() - _r.get("ts", 0) > 180:
                    break
                if str(_r.get("sender_id") or "") == str(info.get("sender_id", "")) \
                        and str(_r.get("text") or "").strip() == _txt_c:
                    # 找到同文前条：其后有 bot 回复 → 本条跳过
                    if any(h.get("is_bot") for h in _hist2[_i + 1:]):
                        return False, "repeat_dup"
                    break
        # 碎片合并：此人还在连发中，主动插话暂缓（@/回复不受影响；
        # 等此人静默 gap 秒后下一条自然走正常触发，上下文也更完整）
        # 带图消息豁免：连发中的「图+配文」正是话题主体（2026-11-11 实测
        # 合并了配图的「不限老用户」死于 burst_wait，机器人对刚发的图视而
        # 不见）。豁免只放行到后续判定——all_prob 掷点/纯图降级照常管着。
        if self._is_bursting(chat_type, chat_id, info.get("sender_id", "")) \
                and not info.get("image_urls"):
            return False, "burst_wait"
        # 看图模式 all_prob：带图消息绕过闲聊概率直接送达 agent，由 agent 先按
        # vision_prob 掷点、掷中才看图（2026-11-25 起骰子在识图之前掷）；
        # 暂停/安静/互聊/别人对话/连发中等防护都在上面已拦，此处只放行普通裸图
        if info.get("image_urls"):
            rc = self._reply_config()
            if rc.get("vision_enabled") and \
                    str(rc.get("vision_mode") or "all") == "all_prob":
                return True, "chat_random"
        mode = cfg["reply_mode"]
        # 高峰降耗生效时：关键词/闲聊主动插话全部压制为标准模式（@/回复不受影响）
        if mode in ("keyword", "chat") and econ_active(self._reply_config()):
            mode = "standard"
        text = info["text"]
        if mode in ("keyword", "chat") and text:
            for w in cfg["keywords"]:
                if w and w in text:
                    return True, "keyword"
        if mode == "chat" and chat_type == "group":
            now = time.time()
            with self.lock:
                gap = now - self._last_chat_ts.get(str(chat_id), 0.0)
            if gap >= cfg["chat_min_interval_sec"]:
                if rand_int(0, 9999) < int(cfg["chat_probability"] * 10000):
                    with self.lock:
                        # 分群计时（全局单值时 A 群插话会重置 B 群间隔）；
                        # 触发后立即记录——同一话题热区群友 3 秒连发几条时
                        # 不会每条都掷点（用户实测"翻译话题重复回复"）。
                        # 但下一条若是 @/回复机器人（强触发），到 agent 后
                        # 照常回复，不受此影响。
                        self._last_chat_ts[str(chat_id)] = now
                    return True, "chat_random"
        return False, ""

    # ---------- 历史查询（内存） ----------

    def history(self, chat_type, chat_id, limit=30):
        with self.lock:
            recs = list(self.mem_history.get("%s_%s" % (chat_type, chat_id), []))
        recs.reverse()
        return recs[:max(1, min(int(limit), 200))]

    def recent_chats(self, within=6 * 3600):
        """最近有消息往来的会话（主动发消息选目标用）；within 秒内。"""
        now = time.time()
        best = {}
        with self.lock:
            for key, dq in self.mem_history.items():
                if not dq:
                    continue
                last = dq[-1]
                if now - last.get("ts", 0) > within:
                    continue
                ct, _, cid = key.partition("_")
                prev = best.get((ct, cid))
                if prev is None or last.get("ts", 0) > prev:
                    best[(ct, cid)] = last.get("ts", 0)
        return [{"chat_type": ct, "chat_id": cid, "ts": ts}
                for (ct, cid), ts in sorted(best.items(), key=lambda x: -x[1])]

    # ---------- OneBot 动作调用 ----------

    # ---------- QQ 在线状态 ----------

    # QQ 在线状态全集（NapCat set_online_status；官方文档状态列表）
    # 基础状态 = status；扩展状态 = status 10 + ext_status（睡觉中/搬砖中…）
    QQ_STATUS_KINDS = {
        "online":    {"status": 10, "ext_status": 0,    "battery_status": 0},
        "away":      {"status": 30, "ext_status": 0,    "battery_status": 0},
        "busy":      {"status": 50, "ext_status": 0,    "battery_status": 0},
        "dnd":       {"status": 70, "ext_status": 0,    "battery_status": 0},
        "qme":       {"status": 60, "ext_status": 0,    "battery_status": 0},
        "invisible": {"status": 40, "ext_status": 0,    "battery_status": 0},
        "sleep":     {"status": 10, "ext_status": 1016, "battery_status": 0},
        "study":     {"status": 10, "ext_status": 1018, "battery_status": 0},
        "work":      {"status": 10, "ext_status": 2023, "battery_status": 0},
        "fish":      {"status": 10, "ext_status": 1300, "battery_status": 0},
        "song":      {"status": 10, "ext_status": 1028, "battery_status": 0},
        "drama":     {"status": 10, "ext_status": 1021, "battery_status": 0},
        "stayup":    {"status": 10, "ext_status": 1032, "battery_status": 0},
        "emo":       {"status": 10, "ext_status": 1401, "battery_status": 0},
        "love":      {"status": 10, "ext_status": 1051, "battery_status": 0},
        "boring":    {"status": 10, "ext_status": 1060, "battery_status": 0},
        "energy":    {"status": 10, "ext_status": 1058, "battery_status": 0},
        "lucky":     {"status": 10, "ext_status": 1071, "battery_status": 0},
    }

    def set_qq_status(self, kind):
        """设置机器人 QQ 在线状态（NapCat set_online_status）。
        kind: QQ_STATUS_KINDS 的键（online/away/busy/dnd/qme/invisible +
        扩展状态 sleep/study/work/fish/song/drama/stayup/emo/love/boring/
        energy/lucky）。返回 (ok, detail)。"""
        params = self.QQ_STATUS_KINDS.get(str(kind or ""))
        if not params:
            return False, "kind 非法（可用：%s）" % "、".join(sorted(self.QQ_STATUS_KINDS))
        try:
            self._call_action("set_online_status", params, timeout=6)
            out("AGENT_LOG {\"msg\": \"qq_status\", \"kind\": %s}" % json.dumps(kind))
            return True, "set_online_status"
        except Exception as e:
            detail = repr(e)[:120]
            out("AGENT_LOG {\"msg\": \"qq_status_fail\", \"kind\": %s, \"detail\": %s}"
                % (json.dumps(kind), json.dumps(detail, ensure_ascii=False)))
            return False, detail

    def set_msg_reaction(self, message_id, emoji_id, on=True):
        """给一条消息打/撤表情回应（NapCat 扩展动作 set_msg_emoji_like；
        2026-11 实弹验证：打→get_emoji_likes 可见→撤，全通）。
        message_id 为 OneBot 消息 id；emoji_id 为 QQ 系统表情编号字符串
        （129=赞 4=得意 2=可爱 5=流泪 8=睡 63=吃瓜 74=狗头…）。
        返回 (ok, detail)。"""
        try:
            self._call_action("set_msg_emoji_like", {
                "message_id": int(message_id),
                "emoji_id": str(emoji_id),
                "set": bool(on),
            }, timeout=8)
            out("AGENT_LOG {\"msg\": \"msg_reaction\", \"mid\": %s, \"emoji\": %s, \"on\": %s}"
                % (json.dumps(str(message_id)), json.dumps(str(emoji_id)), json.dumps(bool(on))))
            return True, "ok"
        except Exception as e:
            detail = repr(e)[:120]
            out("AGENT_LOG {\"msg\": \"msg_reaction_fail\", \"mid\": %s, \"detail\": %s}"
                % (json.dumps(str(message_id)), json.dumps(detail, ensure_ascii=False)))
            return False, detail

    def get_image_file(self, url):
        """QQ 图（multimedia.nt.qq.com.cn 带 rkey）外部 HTTP 一律 400
        （-5503，签名只认 QQ 内部环境）——借 NapCat 的 download_file
        （内部凭证；get_image 对该 URL 形态实测 file not found）下载后
        复制进 DATA_DIR/cache/images/（=缓存管理「消息图片暂存」分类，
        UI 可清）并做 200MB 环形上限。
        风控优化（条款825=第三方获取数据，download_file 是典型特征）：
        限频开关开时默认每分钟最多 10 次、每日最多 150 次（可通过 reply_config
        的 risk_limit_image_fetch_per_min / risk_limit_image_fetch_per_day 调整，
        0 = 该项不限），超限返回跳过标记（调用方视觉降级为纯文本，不硬拉）。
        **缓存优先**（2026-11-17 实测"一张图都看不到"：all_prob 全量识图
        模式下日限 60 上午就耗尽；同一 URL 命中缓存直接返回——不计数、
        不发 download_file，引用/回捞/裸@合并的重复图零成本）。"""
        u = str(url or "").strip()
        if not u.startswith("http"):
            return {"ok": False, "error": "url 非法"}
        # ① 缓存命中：直接返回（限频计数与下载都不发生）
        import hashlib as _hl
        dst_dir = os.path.join(DATA_DIR, "cache", "images")
        try:
            import glob as _glob
            _prefix = os.path.join(
                dst_dir, _hl.sha256(u.encode("utf-8")).hexdigest()[:24])
            for _hit in _glob.glob(_prefix + "*"):
                if os.path.isfile(_hit):
                    return {"ok": True, "path": _hit}
        except OSError:
            pass
        # 限频开关与上限来自 reply_config.json（管理台风控分区），热加载；
        # 缓存命中不走这里，零计数零下载
        cfg = self._reply_config()
        if cfg.get("risk_limit_image_fetch", True):
            lim_min = _img_fetch_limit(
                cfg, "risk_limit_image_fetch_per_min", *IMG_FETCH_PER_MIN)
            lim_day = _img_fetch_limit(
                cfg, "risk_limit_image_fetch_per_day", *IMG_FETCH_PER_DAY)
            now = time.time()
            with self.lock:
                win = self._img_fetch_window.setdefault("m", [])
                win[:] = [t for t in win if now - t < 60]
                day_key = time.strftime("%Y%m%d")
                if self._img_fetch_day.get("d") != day_key:
                    self._img_fetch_day = {"d": day_key, "n": 0}
                if lim_min > 0 and len(win) >= lim_min:
                    return {"ok": False,
                            "error": "图片获取限频（每分钟 %d 次上限）" % lim_min}
                if lim_day > 0 and self._img_fetch_day["n"] >= lim_day:
                    return {"ok": False,
                            "error": "图片获取限频（今日 %d 次上限）" % lim_day}
                win.append(now)
                self._img_fetch_day["n"] += 1
        try:
            r = self._call_action("download_file", {"url": u}, timeout=_IMG_DOWNLOAD_TIMEOUT)
        except Exception as e:
            return {"ok": False, "error": "下载失败：%s" % e}
        src = str((r or {}).get("file") or "")
        if src and os.path.isfile(src):
            try:
                import hashlib as _hl
                import shutil as _sh
                dst_dir = os.path.join(DATA_DIR, "cache", "images")
                os.makedirs(dst_dir, exist_ok=True)
                dst = os.path.join(
                    dst_dir, _hl.sha256(u.encode("utf-8")).hexdigest()[:24]
                    + os.path.splitext(src)[1].lower()[:5] or ".img")
                if not os.path.isfile(dst):
                    _sh.copyfile(src, dst)
                # 环形上限：超了按 mtime 删最老（每下载一次最多清一轮）
                try:
                    items = [(os.path.getmtime(os.path.join(dst_dir, f)),
                              os.path.join(dst_dir, f), f)
                             for f in os.listdir(dst_dir)
                             if os.path.isfile(os.path.join(dst_dir, f))]
                    total = sum(os.path.getsize(p) for _m, p, _f in items)
                    if total > _IMG_CACHE_MAX_BYTES:
                        for _m, p, _f in sorted(items)[:-int(len(items) * 0.3)]:
                            try:
                                os.remove(p)
                            except OSError:
                                pass
                except OSError:
                    pass
                return {"ok": True, "path": dst}
            except OSError as e:
                return {"ok": False, "error": "复制进缓存失败：%s" % e}
        # 外部协议端（base64 富媒体模式）：download_file 不回本地文件时，用
        # 应答里的 URL 自己下载进同一个缓存目录（OneBot 11 的 download_file
        # 允许回路径或 URL；url 字段优先，file 字段本身是 http(s) 地址时也认）。
        # 超时、上限、安全闸与文件名规则沿用现有的；file 模式保持原样不走出
        # 这条回退（老协议端的老行为一个字不变）。getattr 兜底：没有
        # media_mode 属性的旧式对象（既有冒烟的桩）一律按 file 模式。
        if getattr(self, "media_mode", "file") == "base64":
            # 有的协议端在 download_file 的应答里直接给内容（base64 字段）
            b64 = (r or {}).get("base64")
            if isinstance(b64, str) and b64:
                try:
                    data = base64.b64decode(b64, validate=True)
                except (ValueError, TypeError):
                    data = b""
                if not data or len(data) > _WS_FRAME_MAX_BYTES:
                    return {"ok": False,
                            "error": "协议端返回的图片数据为空或超过 16 MiB 上限"}
                return self._cache_image_bytes(u, data, u)
            # 没有内容：找一个自己能下载的地址——应答里的 url（OneBot 11 的
            # download_file 允许回路径或 URL）、file 字段本身是 http(s) 地址时
            # 也认；都没有（协议端只回了它自己机器上的路径——标准实现就是
            # 这样）就退到原始图片地址：QQ 自己的图片地址带签名、只在 QQ 内部
            # 环境有效，多半取不到；公网图（转发网页图片、表情包站之类）可以。
            u2 = str((r or {}).get("url") or "").strip()
            if not u2 and src.startswith(("http://", "https://")):
                u2 = src
            if not u2:
                u2 = u
            if "multimedia.nt.qq.com" in u2:
                # QQ 图床的链接带 rkey 签名，只在 QQ 内部环境有效，从外面取必然
                # 被拒——不白跑这一趟，直接说明原因（与识图侧同一处判断）
                return {"ok": False,
                        "error": "QQ 图床的链接只在 QQ 内部环境有效，外部协议端下取不到这张图"}
            data, err = self._self_download_image(u2)
            if data is None:
                return {"ok": False, "error": err}
            return self._cache_image_bytes(u, data, u2)
        return {"ok": False, "error": "NapCat 未返回本地文件"}

    def _self_download_image(self, u):
        """自己下载一张图（外部协议端没给本地文件、也没在应答里给内容时）。
        过 safe_api_host 非公网地址闸（与管理台 / agent / TTS 的出站下载同一
        道闸）；整次下载不超过 _IMG_DOWNLOAD_TIMEOUT，超过 _WS_FRAME_MAX_BYTES
        视为超限；不跟随跳转。返回 (字节, "") 或 (None, 失败原因)。"""
        import http.client
        try:
            pu = urllib.parse.urlsplit(u)
            if pu.scheme not in ("http", "https") or not pu.hostname:
                return None, "图片 URL 不是 http(s) 地址"
            # 一律严格、只许公网，不跟随「本地模型网关」开关（WP-27c）：那个开关
            # 的说明文字写的是「模型服务」，不能借它放开内网取图——群里的图片地址
            # 指向内网时，机器人会替发图的人去请求内网服务
            if not safe_api_host(pu.hostname, allow_local=False):
                return None, "图片 URL 的主机被安全策略拒绝（只允许公网地址）"
            port = pu.port or (443 if pu.scheme == "https" else 80)
            if pu.scheme == "https":
                conn = http.client.HTTPSConnection(
                    pu.hostname, port, timeout=_IMG_DOWNLOAD_TIMEOUT,
                    context=ssl.create_default_context())
            else:
                conn = http.client.HTTPConnection(
                    pu.hostname, port, timeout=_IMG_DOWNLOAD_TIMEOUT)
            try:
                path = pu.path or "/"
                if pu.query:
                    path += "?" + pu.query
                conn.request("GET", path)
                resp = conn.getresponse()
                if resp.status != 200:
                    return None, "图片下载失败（HTTP %d）" % resp.status
                chunks, total = [], 0
                # 整次下载的总时限：套接字超时只管单次读写，挡不住「每次给一点、
                # 一直不断」的慢速滴灌把线程占住。read1 有多少读多少、不等凑满，
                # 时限的判断才能落到每一轮上
                deadline = time.time() + _IMG_DOWNLOAD_TIMEOUT
                while True:
                    chunk = resp.read1(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _WS_FRAME_MAX_BYTES:
                        return None, "图片超过 16 MiB 上限，已放弃下载"
                    if time.time() > deadline:
                        return None, "图片下载超时"
                    chunks.append(chunk)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
        except socket.timeout:
            return None, "图片下载超时"
        except (OSError, ValueError, TypeError) as e:
            # TypeError：主机名里混进空字节一类不可编码的字符时，解析函数抛的是它
            return None, "图片下载失败：%s" % e
        return b"".join(chunks), ""

    def _cache_image_bytes(self, url, data, src_url):
        """把自取的图片字节落进现有的缓存目录（文件名规则沿用现有的：
        URL 哈希前 24 位 + 扩展名；环形上限同现有缓存）。"""
        try:
            import hashlib as _hl
            dst_dir = os.path.join(DATA_DIR, "cache", "images")
            os.makedirs(dst_dir, exist_ok=True)
            p = urllib.parse.urlsplit(src_url).path
            ext = os.path.splitext(p)[1].lower()
            if not re.fullmatch(r"\.[a-z0-9]{1,4}", ext):
                ext = ".img"
            dst = os.path.join(
                dst_dir, _hl.sha256(url.encode("utf-8")).hexdigest()[:24] + ext)
            if not os.path.isfile(dst):
                with open(dst, "wb") as f:
                    f.write(data)
            try:
                items = [(os.path.getmtime(os.path.join(dst_dir, f)),
                          os.path.join(dst_dir, f), f)
                         for f in os.listdir(dst_dir)
                         if os.path.isfile(os.path.join(dst_dir, f))]
                total = sum(os.path.getsize(p2) for _m, p2, _f in items)
                if total > _IMG_CACHE_MAX_BYTES:
                    for _m, p2, _f in sorted(items)[:-int(len(items) * 0.3)]:
                        try:
                            os.remove(p2)
                        except OSError:
                            pass
            except OSError:
                pass
            return {"ok": True, "path": dst}
        except OSError as e:
            return {"ok": False, "error": "复制进缓存失败：%s" % e}

    def set_typing(self, user_id, on=True):
        """在对方聊天栏显示/取消「对方正在输入…」（NapCat set_input_status；
        仅私聊会话有效，群聊无此显示）。on=False 取消。返回 (ok, detail)。"""
        try:
            self._call_action("set_input_status",
                              {"user_id": str(user_id),
                               "event_type": 1 if on else 0}, timeout=6)
            return True, "set_input_status"
        except Exception as e:
            return False, repr(e)[:120]

    def _auto_status(self, kind):
        """开关开启时异步设置状态（登录成功→在线；退出前→离开）。"""
        try:
            if not load_app_config().get("qq_status_auto"):
                return
            threading.Thread(target=lambda: self.set_qq_status(kind),
                             daemon=True).start()
        except Exception:
            pass

    def _call_action(self, action, params, timeout=None):
        echo = "e" + uuid.uuid4().hex[:12]
        got = threading.Event()
        holder = {}
        self.pending_echoes[echo] = (got, holder)
        try:
            self.ws.send_text(json.dumps(
                {"action": action, "params": params, "echo": echo}, ensure_ascii=False))
            if not got.wait(timeout or 15):
                raise TimeoutError("OneBot 动作超时: %s" % action)
            resp = holder.get("resp") or {}
            if resp.get("retcode") not in (0, 1):
                raise RuntimeError("OneBot 动作失败 %s: %s" % (action, resp.get("wording") or resp.get("msg")))
            return resp.get("data") or {}
        finally:
            self.pending_echoes.pop(echo, None)

    # ---------- 发送 ----------

    def get_voice_file(self, message_id):
        """把任意一条消息里的语音转成 mp3 落到数据目录，返回本地路径。
        链路：get_msg 取消息段 → record 段 file 标识 → OneBot get_record
        转码（NapCat 自带 silk/amr 解码，比我们自己解靠谱）→ 拷进
        cache/records/。翻唱/听写类插件的数据入口（0.5.14+ 宿主能力）。"""
        rid = str(message_id or "").strip()
        if not rid:
            return {"ok": False, "error": "缺 message_id"}
        try:
            g = self._call_action("get_msg", {"message_id": rid}, timeout=10)
        except Exception as e:
            return {"ok": False, "error": "get_msg 失败：%s" % e}
        segs = (g or {}).get("message") or []
        rec_file = ""
        if isinstance(segs, str):
            m = re.search(r"file=([^,\]]+)", segs)
            rec_file = m.group(1) if m else ""
        else:
            for s in segs:
                if isinstance(s, dict) and s.get("type") == "record":
                    rec_file = str(((s.get("data") or {}).get("file")) or "")
                    if not rec_file:
                        rec_file = str((s.get("data") or {}).get("file") or "")
                    break
        if not rec_file:
            return {"ok": False, "error": "这条消息里没有语音"}
        try:
            r = self._call_action(
                "get_record", {"file": rec_file, "out_format": "mp3"}, timeout=30)
        except Exception as e:
            return {"ok": False, "error": "get_record 失败：%s" % e}
        src = str((r or {}).get("file") or (r or {}).get("path") or "")
        if src and os.path.isfile(src):
            import shutil
            dst_dir = os.path.join(DATA_DIR, "cache", "records")
            os.makedirs(dst_dir, exist_ok=True)
            dst = os.path.join(dst_dir, "rec_%s.mp3" % rid[-14:].replace("\\", "_"))
            shutil.copyfile(src, dst)
            return {"ok": True, "path": dst}
        return {"ok": False,
                "error": "语音转码失败（NapCat get_record 未返回文件；"
                         "确认 NapCat 版本支持 get_record）"}

    def send_record(self, chat_type, chat_id, file_path, text=""):
        """发送语音文件（mp3/wav/silk；NapCat 收到后自动转 QQ 语音格式）。
        文件必须位于数据目录 cache/tts 之下（TTS 引擎输出目录）。
        text = 这条语音实际说的话，写入会话历史用。只发语音（不带文字版）时
        如果不记这句话，历史里只剩「[语音]」——模型看不到自己说过什么，
        去重守卫失效、追聊 nudge 以为上一轮没回答，会反复生成同一段内容。"""
        p = os.path.realpath(os.path.abspath(str(file_path)))
        ext = os.path.splitext(p)[1].lower()
        if ext not in AUDIO_EXTS:
            raise ValueError("仅支持音频文件（%s），当前: %s" % (", ".join(sorted(AUDIO_EXTS)), ext))
        allowed = [os.path.realpath(os.path.join(DATA_DIR, sub)) for sub in AUDIO_SUBDIRS]
        if not any(p.startswith(r.rstrip("\\/") + os.sep) for r in allowed):
            raise ValueError("语音文件必须位于 %s 之下" % ", ".join(AUDIO_SUBDIRS))
        if not os.path.isfile(p):
            raise FileNotFoundError("文件不存在: %s" % p)
        with self.lock:
            if self.onebot_capabilities.get("record") is False:
                # 能力已实测为不支持：入队前就回绝，不让调用方等一个注定失败的发送
                raise RuntimeError("当前协议端不支持发送语音")
        chat_key = "%s_%s" % (chat_type, chat_id)
        if not self._rate_ok(chat_key):
            raise RuntimeError("触发每分钟限流，请稍后再发")
        if not self._out_dup_ok(chat_key + ":voice", text):
            out("SEND_DUP_DROP chat=%s kind=record text=%.40s" % (chat_key, text))
            return {"queued": 0, "dedup": True}
        job = {"chat_type": chat_type, "chat_id": chat_id, "kind": "record",
               "file": p, "text": str(text or "")[:2000], "delay": 0}
        self.send_queue.append(job)
        threading.Thread(target=self._drain_send_queue, daemon=True).start()
        return {"queued": 1}

    def _rate_ok(self, chat_key):
        now = time.time()
        with self.lock:
            ts_list = self.rate_window.setdefault(chat_key, [])
            ts_list[:] = [t for t in ts_list if now - t < 60]
            if len(ts_list) >= int(self.cfg.get("rate_limit_per_min", 20)):
                self.stats["dropped_rate"] += 1
                return False
            ts_list.append(now)
            return True

    def _out_dup_ok(self, chat_key, text):
        """出站同文去重（保险层）：同一会话 300 秒内发过完全相同的文本（去空白
        后 ≥10 字）→ 拒发。任何机制（队列重放/双重确认/上层 bug）导致的重复
        都在这道闸拦下；正常对话不会在 5 分钟内逐字重复一条长文。"""
        norm = re.sub(r"\s+", "", str(text or ""))
        if len(norm) < 10:
            return True
        key = chat_key + "\n" + norm
        now = time.time()
        with self.lock:
            ts = self._out_dedup.get(key, 0.0)
            if now - ts < 300:
                return False
            self._out_dedup[key] = now
            if len(self._out_dedup) > 800:
                for kk in list(self._out_dedup.keys())[:400]:
                    del self._out_dedup[kk]
        return True

    def send_texts(self, chat_type, chat_id, texts, reply_message_id=None,
                   bypass_dedupe=False):
        if not isinstance(texts, list) or not texts:
            raise ValueError("texts 必须是非空数组")
        chat_key = "%s_%s" % (chat_type, chat_id)
        if not self._rate_ok(chat_key):
            raise RuntimeError("触发每分钟限流，请稍后再发")
        lo, hi = [int(x) for x in self.cfg.get("typing_delay_ms", [600, 2000])]
        # 风控优化·发送节奏拟人化总开关（默认开）：条间随机延迟；关闭=回退旧行为
        # （2026-11-11 事故：这里曾写成裸 cfg → NameError → 部署后所有文字发送
        # 全灭且两层日志都不记（send_failed 只记队列线程内异常）。该异常在入队前
        # 抛出，由 HTTP 层把 ok:false 回给 agent，而 agent 不检查返回值——双重静默）
        risk_pace = self._reply_config().get("risk_human_pace", True)
        reply_to = str(reply_message_id).strip() if reply_message_id else ""
        n = 0
        for i, t in enumerate(texts[:8]):
            t = str(t)
            # bypass_dedupe：这段文字不做出站同文去重（只给复述确认的复述用
            # ——复述必须原样送达主人，2026-12-05 修补）。
            if not bypass_dedupe and not self._out_dup_ok(chat_key, t):
                out("SEND_DUP_DROP chat=%s text=%.40s" % (chat_key, t))
                continue
            if i == 0:
                # 风控优化·拟人化：首条也带 0.8-2.5s 反应延迟（秒回是机器人
                # 最典型特征）；带引用回复时不延迟（语义上紧跟被引用消息）
                delay = rand_int(8, 25) / 10.0 if (risk_pace and not reply_to) else 0
            else:
                # 拟人打字节奏：条间延迟 = 基础随机 + 本条字数因子
                # （打长一点的消息本来就要多打一会儿），上限 6s
                delay = (rand_int(lo, max(hi, lo)) + min(len(t), 200) * 15) / 1000.0
                delay = min(delay, 6.0)
            self.send_queue.append({
                "chat_type": chat_type, "chat_id": chat_id, "kind": "text",
                "text": t,
                # 引用仅挂在第一条消息上（多条连发只引用一次，符合真人习惯）
                "reply_to": reply_to if (i == 0 and reply_to) else "",
                "delay": delay,
            })
            n += 1
        threading.Thread(target=self._drain_send_queue, daemon=True).start()
        return {"queued": n}

    def send_image(self, chat_type, chat_id, file_path, caption=None, wait=False,
                   allow_any=False):
        if allow_any:
            # 设备操控通道：owner 已授权且保护目录在 agent 侧校验，
            # 允许任意本机可读文件；仅做存在性与基本解析
            ap = os.path.abspath(str(file_path))
            if not os.path.isfile(ap):
                raise ValueError("文件不存在: %s" % ap)
            p = ap
        else:
            p = resolve_media_file(file_path)
        with self.lock:
            if self.onebot_capabilities.get("image") is False:
                # 能力已实测为不支持：入队前就回绝，不让调用方等一个注定失败的发送
                raise RuntimeError("当前协议端不支持发送图片")
        chat_key = "%s_%s" % (chat_type, chat_id)
        if not self._rate_ok(chat_key):
            raise RuntimeError("触发每分钟限流，请稍后再发")
        job = {"chat_type": chat_type, "chat_id": chat_id, "kind": "image",
               "file": p, "text": caption or "", "delay": 0}
        ev = threading.Event() if wait else None
        if wait:
            job["done"] = ev
            job["result"] = {"ok": False, "error": "发送超时未回执"}
        self.send_queue.append(job)
        threading.Thread(target=self._drain_send_queue, daemon=True).start()
        if not wait:
            return {"queued": 1}
        # 同步等待真实回执（超时类失败自动重试一次）
        for attempt in range(2):
            if ev.wait(40):
                res = job.get("result") or {}
                if res.get("ok") or attempt == 1:
                    return res
                err = str(res.get("error", ""))
                out("AGENT_LOG {\"msg\": \"send_image_retry\", \"detail\": %s}"
                    % json.dumps(err[:120]))
                job2 = dict(job)
                ev2 = threading.Event()
                job2["done"] = ev2
                job2["result"] = {"ok": False, "error": "发送超时未回执"}
                self.send_queue.append(job2)
                job = job2
                ev = ev2
                threading.Thread(target=self._drain_send_queue, daemon=True).start()
            else:
                return {"ok": False, "error": "等待发送回执超时（40s）"}
        return job.get("result") or {"ok": False, "error": "发送失败"}

    def _drain_send_queue(self):
        with self._drain_lock:
            while self.send_queue:
                job = self.send_queue.popleft()
                if job.get("delay"):
                    time.sleep(job["delay"])
                try:
                    self._send_one(job)
                    if job.get("done") is not None:
                        job["result"] = {"ok": True}
                except Exception as e:
                    out("AGENT_LOG {\"msg\": \"send_failed\", \"detail\": %s}" % json.dumps(repr(e)))
                    if job.get("done") is not None:
                        job["result"] = {"ok": False, "error": repr(e)[:200]}
                finally:
                    if job.get("done") is not None:
                        job["done"].set()

    # 出站控制标记拦截器：模型内部协议词（拆分/安静/跳过/等待/工具/记忆等）
    # 偶尔以变体形态（单括号、混空格）残留进正文——用户方案：应用层统一
    # 剔除标记本身保留正文（不拦整条）。这里是所有发送路径的最后一道网
    # （正常回复/追聊/主动消息/插件/devctrl/MCP 全都走 _send_one）。
    _MARK_LEAK_RE = re.compile(
        r"\[{1,2}\s*(?:SPLIT|QUIET(?::\d{1,3})?|SKIP|WAIT|CMD|MCP"
        r"|语音|连线|STICKER[:：]?\s*\d{0,4}|STICKER"
        r"|回应[:：]?\s*\d{0,4})\s*\]{1,2}"
        r"|\[{1,2}\s*TOOL\s*\]{1,2}(?!\()"
        r"|\[\s*GADMIN\s*\][^\[\]\n]{0,300}"
        r"|\[\s*(?:画|DRAW)\s*[:：][^\]]{0,2000}\]"
        r"|\[\s*发到群\s*[:：][^\]\n]{0,300}\]"
        r"|\[\s*记忆(\s*@)?[^\]\n]{0,60}\]"
        r"|\[\s*忘\s*[:：][^\]\n]{0,60}\]", re.I)

    # 动作行整行剥 / 行中调用片段（2026-12-05 线上事故：复读重试的输出是一行
    # 「[TOOL] web_search {…}」，agent 侧没剥，到这里只被 _LEAD_BRACKET_RE 剥掉
    # 行首的 [TOOL] 标签，剩下的「web_search {…}」当聊天发了出去）。
    # [TOOL] / [MCP] / [CMD] 是「标签后面跟着给系统看的参数」的动作行，只剥
    # 标签＝把参数当聊天发出去。四条规则，按下面的顺序跑：
    #   ACT_NEXT  行首的 [TOOL] / [MCP] 标签行后紧跟一行以「名字 {…}」开头的裸调用行
    #             （名字写在下一行的形态；行尾带附注也算）：两行一起剥
    #   ACT_LINE  行首的 [TOOL] / [MCP]：标签后只有空白到行尾、或紧跟 ASCII 工具名
    #             时整行剥（连换行）；[CMD]（ACT_CMD）不看名字、整行剥
    #   ACT_FRAG  行中间夹带的调用片段（标签＋名字＋参数）整段拿掉、句子其余部分
    #             保留；参数允许一层嵌套花括号、2000 字以内
    # agent 侧 qq_bot_agent._ACT_NAMED_RE / _ACT_TAGGED_RE 是同一套行首规则，
    # 两边要一起改。大小写都认；TOOL 后面可以跟间隔号或冒号；开闭括号的变体
    # （半角、全角、方头【】、龟甲〔〕、小括号变体﹝﹞）都认。标签后面直接是别的
    # 文字——解释格式时写的「[TOOL] 是工具标记」、链接文字恰好是 [TOOL] 的
    # markdown 链接——不按动作行处理，裸标签由 _MARK_LEAK_RE 剥（与从前一致）。
    # 剥完整条都没了返回 None，_send_one 照旧丢弃。日志的 head 只放方括号
    # 标签、不放参数（工具参数可能带路径、查询词），取法见 _act_tag。
    _BR_OPEN = u"[\\[【［〔﹝]"
    _BR_CLOSE = u"[\\]】］〕﹞]"
    _ACT_NEXT_RE = re.compile(
        u"^[ \\t]*%s\\s*(?:TOOL\\s*[·:：]?|MCP)\\s*%s[ \\t\\r]*\\n"
        u"[ \\t]*[A-Za-z_][A-Za-z0-9_\\-.]*[ \\t]*\\{[^\\n]*\\}[^\\n]*\\n?"
        % (_BR_OPEN, _BR_CLOSE), re.I | re.M)
    _ACT_LINE_RE = re.compile(
        u"^[ \\t]*%s\\s*(?:TOOL\\s*[·:：]?|MCP)\\s*%s"
        u"(?=[ \\t\\r]*(?:\\n|$)|[ \\t\\r]*[A-Za-z_][A-Za-z0-9_\\-.]*)[^\\n]*\\n?"
        % (_BR_OPEN, _BR_CLOSE), re.I | re.M)
    _ACT_CMD_RE = re.compile(
        u"^[ \\t]*%s\\s*CMD\\s*%s[^\\n]*\\n?" % (_BR_OPEN, _BR_CLOSE), re.I | re.M)
    _ACT_FRAG_RE = re.compile(
        u"%s\\s*(?:TOOL\\s*[·:：]?|MCP)\\s*%s(?!\\()\\s*"
        u"(?:[A-Za-z0-9_\\-.]{2,64}\\s*(?:\\{(?:[^{}\\n]|\\{[^{}\\n]*\\}){0,2000}\\})?)?"
        % (_BR_OPEN, _BR_CLOSE), re.I)

    # 行首 [] 元数据前缀（用户指令 2026-11-12：拦截所有以 [] 开头的会话
    # 内容——正常口语不以 [ 开头，这是模型模仿历史行/系统标记格式的泄漏，
    # 实测 [时:23:24]/[21:05]/[回应:63] 三种形态）。反复剥多组前缀；
    # markdown 链接 [文本](url) 例外（] 后紧跟 ( 不剥）。
    _LEAD_BRACKET_RE = re.compile(r"^\s*\[[^\[\]]{1,32}\](?!\()\s*")
    # 空/纯空白括号（原为 _strip_control_marks 里的内联模式，提为常量供
    # SEND_MARK_STRIP 日志取"被剥部分"用，剥除行为不变）
    _EMPTY_BRACKET_RE = re.compile(r"\[\s*\]|【\s*】|（\s*）|\(\s*\)")
    # 句首元指令句剥离（2026-11-15 实测：追聊输出"分析过程不外显，仅直接
    # 给出最终回复。宝宝别打字啦…"——模型把提示词指令综合成元指令当正文
    # 开头）。特征词正常人聊天永远不会说；只剥首个完整句，剥完空则丢弃。
    _META_CMD_RE = re.compile(
        r"^[^\n。！？]{0,16}(?:不外显|仅直接给出|只直接给出|直接给出最终"
        r"|禁止出现|绝不出现|不要出现(?!哦|呀|啊))[^\n。！？]{0,24}[。！？]\s*")
    # 入站占位被复读（2026-11-13 实测 [QQ表情#63] 原样进群）：daemon 给
    # 模型的占位（[QQ表情#x]/[消息类型:x]/[表情包] 等）模型偶尔照抄进
    # 正文——句中也要剥（这几种形态正常口语不会主动打出来）
    _PLACEHOLDER_RE = re.compile(
        r"\[\s*(?:QQ表情#\w{1,8}|消息类型[:：][^\[\]]{1,20}|表情包|语音|图片|视频|文件|骰子|猜拳)\s*\]")
    # 模型把「思考/策略」写进正文（2026-11-19 戳一戳实测：回复以
    # "被戳就回应，短句娇嗔。yinkui戳我。" 开头——这是模型自己拟的行动
    # 策略，不是要说的话）。白名单式：句首短句且命中策略词 + 句号 +
    # 后文还有正文，才剥。正常话不含这些词。
    # 2026-12-11 收窄：关键词去掉「戳我」——它会把「咦，怎么光戳我？」这类正常
    # 回复的首句整句吞掉（824 条评测回复里 4 次命中全是这种误伤，真泄漏 0 次）。
    # 原始泄漏靠「就回应 / 娇嗔 / 短句」仍能命中。与 agent 那份逐字相同。
    _STRATEGY_LEAD_RE = re.compile(
        r"^[^\n。！？]{0,26}?"
        r"(?:就回应|要回应|就回他|就回她|娇嗔|短句|撒娇|卖萌|怼回去|直接回"
        r"|简单回|说了句|回答他|回复他|回应一下)"
        r"[^\n。！？]{0,26}?(?:。|！|？)[ \t\n]*(?=\S)")

    @classmethod
    def _act_tag(cls, matched):
        """日志用：从命中的动作行 / 调用片段里只取方括号里的协议词，规整成
        「[TOOL]」「[MCP]」这样的写法——标签后面的参数一个字都不进日志。"""
        m = re.search(u"%s\\s*([A-Za-z]+)" % cls._BR_OPEN, str(matched or ""))
        return ("[%s]" % m.group(1).upper()) if m else ""

    @classmethod
    def _strip_control_marks(cls, text):
        """剔除残留控制标记（剥完空了返回 None=跳过该条）。
        每条规则实际改动文本时记一行 SEND_MARK_STRIP 日志（只观察剥了什么，
        不改行为：剥什么、剥多少、剥的顺序与从前完全一致）。
        2026-12-05 起最前面多四步（标签行＋裸调用行两行剥、动作行整行剥、
        [CMD] 整行剥、行中调用片段整段剥，见 _ACT_NEXT_RE 上方说明）——只对
        [TOOL] / [MCP] / [CMD] 生效，其余标记的处理与顺序不变。
        2026-12-06 起最前面先把「参数写成多行」的工具调用并成一行（与 agent 侧
        同一份规则，qq_tools.fold_multiline_calls）：不经过 agent 衔接点的旁路
        发送（追聊 / 主动消息 / 日报 / 插件直发）里，头行会被下面的规则整行剥，
        后面的参数残片却会原样发出。并入失败不影响发送（照旧只按单行规则剥）。"""
        t0 = str(text or "")
        try:
            import qq_tools as _qt
            t0 = _qt.fold_multiline_calls(t0)
        except Exception:
            pass
        tb = t0
        t = cls._ACT_NEXT_RE.sub("", t0)
        if t != tb:
            _m = cls._ACT_NEXT_RE.search(tb)
            out("SEND_MARK_STRIP rule=ACT_NEXT before=%d after=%d head=%s"
                % (len(tb), len(t), cls._act_tag(_m.group(0) if _m else "")))
        tb = t
        t = cls._ACT_LINE_RE.sub("", t)
        if t != tb:
            _m = cls._ACT_LINE_RE.search(tb)
            out("SEND_MARK_STRIP rule=ACT_LINE before=%d after=%d head=%s"
                % (len(tb), len(t), cls._act_tag(_m.group(0) if _m else "")))
        tb = t
        t = cls._ACT_CMD_RE.sub("", t)
        if t != tb:
            _m = cls._ACT_CMD_RE.search(tb)
            out("SEND_MARK_STRIP rule=ACT_CMD before=%d after=%d head=%s"
                % (len(tb), len(t), cls._act_tag(_m.group(0) if _m else "")))
        tb = t
        t = cls._ACT_FRAG_RE.sub("", t)
        if t != tb:
            _m = cls._ACT_FRAG_RE.search(tb)
            out("SEND_MARK_STRIP rule=ACT_FRAG before=%d after=%d head=%s"
                % (len(tb), len(t), cls._act_tag(_m.group(0) if _m else "")))
        tb = t
        t = cls._MARK_LEAK_RE.sub("", t)
        if t != tb:
            _m = cls._MARK_LEAK_RE.search(tb)
            out("SEND_MARK_STRIP rule=MARK_LEAK before=%d after=%d head=%s"
                % (len(tb), len(t), (_m.group(0) if _m else "")[:24]))
        tb = t
        t = cls._PLACEHOLDER_RE.sub("", t)
        if t != tb:
            _m = cls._PLACEHOLDER_RE.search(tb)
            out("SEND_MARK_STRIP rule=PLACEHOLDER before=%d after=%d head=%s"
                % (len(tb), len(t), (_m.group(0) if _m else "")[:24]))
        tb = t
        t = cls._META_CMD_RE.sub("", t, count=1)   # 句首元指令句（只剥第一句）
        if t != tb:
            _m = cls._META_CMD_RE.search(tb)
            out("SEND_MARK_STRIP rule=META_CMD before=%d after=%d head=%s"
                % (len(tb), len(t), (_m.group(0) if _m else "")[:24]))
        # 句首「行动策略」句（模型把思考写进正文；见 _STRATEGY_LEAD_RE 注释）
        tb = t
        _sl_head = ""
        for _ in range(2):      # 最多剥两句（偶发连写两条策略）
            _m2 = cls._STRATEGY_LEAD_RE.match(t)
            if not _m2:
                break
            if not _sl_head:
                _sl_head = _m2.group(0)
            t = t[_m2.end():]
        if t != tb:
            out("SEND_MARK_STRIP rule=STRATEGY_LEAD before=%d after=%d head=%s"
                % (len(tb), len(t), _sl_head[:24]))
        # 空/纯空白方括号（模型输出 "[]又戳！" 这类残留）
        tb = t
        t = cls._EMPTY_BRACKET_RE.sub("", t)
        if t != tb:
            _m = cls._EMPTY_BRACKET_RE.search(tb)
            out("SEND_MARK_STRIP rule=EMPTY_BRACKET before=%d after=%d head=%s"
                % (len(tb), len(t), (_m.group(0) if _m else "")[:24]))
        # 行首 [] 前缀改为**逐行**剥（2026-11-16 实测：模型两行输出，第一行
        # 行首时间被剥、第二行行首 [10:59] 漏网——此前 ^ 只匹配整条开头，
        # 换行后的行首不在射程。每行连环剥，剥完的空行丢弃）
        tb = t
        _lb_head = ""
        cleaned = []
        for ln in t.split("\n"):
            for _ in range(6):      # 单行内连环剥（上限防病态输入）
                m = cls._LEAD_BRACKET_RE.match(ln)
                if not m:
                    break
                if not _lb_head:
                    _lb_head = m.group(0)
                ln = ln[m.end():]
            if ln.strip():
                cleaned.append(ln)
        t = "\n".join(cleaned)
        if t != tb:
            out("SEND_MARK_STRIP rule=LEAD_BRACKET before=%d after=%d head=%s"
                % (len(tb), len(t), _lb_head[:24]))
        t = re.sub(r"[ \t]{2,}", " ", t).strip(" \n，。,.")
        return (t or None)

    def _media_uri(self, path):
        """图片/语音消息段的 file 字段。
        file 模式（默认）：返回 "file:///" + 路径（与从前逐字节相同）。
        base64 模式：文件不超过 8 MiB 时读出字节返回 "base64://" + base64
        （协议端不在本机时读不到本机路径；8 MiB 编码后约 11 MiB，撞不到
        16 MiB 单帧上限）；超过 8 MiB 或读不到文件时退回 file:/// 形态。"""
        p = str(path)
        if self.media_mode == "base64":
            try:
                if os.path.getsize(p) <= 8 * 1024 * 1024:
                    with open(p, "rb") as f:
                        return "base64://" + base64.b64encode(f.read()).decode("ascii")
            except OSError:
                pass
        return "file:///" + p.replace("\\", "/")

    def _send_one(self, job):
        chat_type, chat_id = job["chat_type"], job["chat_id"]
        # 拦截器兜底：agent 侧各标记都有泄漏剥离，但追聊/主动/插件/MCP 等
        # 路径不完全走 parse_reply——这里统一再剥一遍（图片/语音的附字也剥）
        if job.get("text") and isinstance(job["text"], str):
            _clean = self._strip_control_marks(job["text"])
            if _clean is None and job["kind"] == "text":
                out("SEND_MARK_ONLY_DROP chat=%s/%s（整条只剩控制标记，丢弃）"
                    % (chat_type, chat_id))
                return
            job["text"] = _clean if _clean is not None else ""
        # 私聊文字回复前显示「对方正在输入…」（拟真；仅文字，语音/图片不发）
        if chat_type == "private" and job["kind"] == "text":
            try:
                pc = self._private_config()
                if pc.get("typing_enabled"):
                    secs = max(1, min(10, int(pc.get("typing_seconds") or 2)))
                    ok_t, _d = self.set_typing(chat_id, True)
                    if ok_t:
                        out("TYPING_INDICATOR user=%s wait=%ds" % (chat_id, secs))
                        time.sleep(secs)
                        self.set_typing(chat_id, False)
            except Exception:
                pass
        segs = []
        if job.get("reply_to"):
            segs.append({"type": "reply", "data": {"id": job["reply_to"]}})
        if job["kind"] == "image":
            with self.lock:
                if self.onebot_capabilities.get("image") is False:
                    # 兜住能力探到之前就已入队的任务：出队时再判一次
                    raise RuntimeError("当前协议端不支持发送图片")
            segs.append({"type": "image", "data": {"file": self._media_uri(job["file"])}})
            if job.get("text"):
                segs.append({"type": "text", "data": {"text": job["text"]}})
        elif job["kind"] == "record":
            with self.lock:
                if self.onebot_capabilities.get("record") is False:
                    raise RuntimeError("当前协议端不支持发送语音")
            segs.append({"type": "record", "data": {"file": self._media_uri(job["file"])}})
        else:
            segs.append({"type": "text", "data": {"text": job["text"]}})
        if chat_type == "group":
            action, params = "send_group_msg", {"group_id": chat_id, "message": segs}
        else:
            action, params = "send_private_msg", {"user_id": chat_id, "message": segs}
        data = self._call_action(action, params)
        mid = str((data or {}).get("message_id", ""))
        with self.lock:
            self._mem_push(
                {"chat_type": chat_type, "chat_id": chat_id,
                 "sender_id": self.login.get("user_id"), "ts": now_ts()},
                mid, is_bot=True, text=job.get("text") or
                ("[语音]" if job["kind"] == "record" else "[图片]"),
                n_images=1 if job["kind"] == "image" else 0)
            self.stats["sent"] += 1

    def _record_outgoing_echo(self, ev):
        chat_type = "group" if ev.get("message_type") == "group" else "private"
        chat_id = ev.get("group_id") or ev.get("user_id")
        if chat_id is None:
            return
        info = extract_message_info(segments_of(ev.get("message")), None)
        with self.lock:
            self._mem_push(
                {"chat_type": chat_type, "chat_id": chat_id,
                 "sender_id": self.login.get("user_id"), "ts": ev.get("time") or now_ts()},
                ev.get("message_id"), is_bot=True,
                text=info["text"], n_images=len(info["image_urls"]))

    # ---------- 收件箱 ----------

    def inbox_get(self, only_triggered=False, limit=50):
        with self.lock:
            items = [it for it in self.inbox if it["id"] > self.acked_max]
            if only_triggered:
                items = [it for it in items if it["triggered"]]
            return items[:max(1, min(int(limit), 200))]

    def inbox_ack(self, ids):
        with self.lock:
            valid = [int(i) for i in ids if str(i).isdigit()]
            m = max(valid, default=None)
            if m is not None and m > self.acked_max:
                self.acked_max = m
            while self.inbox and self.inbox[0]["id"] <= self.acked_max:
                self.inbox.popleft()
        return {"acked_max": self.acked_max}

    def inbox_remove(self, ids):
        """从收件箱里精确移除给定编号的条目——不是水位：不碰 acked_max，别的条目一律留着。
        只给「大脑停在等待分支、此刻没有别的处理者在跑」的时候用（没密钥期间处理主人的
        内置指令）。返回 {"ok": True, "removed": [...], "missing": [...]}。"""
        want = []
        for i in (ids or []):
            if str(i).isdigit() and int(i) > 0 and int(i) not in want:
                want.append(int(i))
        removed, missing = [], []
        with self.lock:
            for i in want:
                _k = next((k for k, it in enumerate(self.inbox)
                           if it["id"] == i), None)
                if _k is None:
                    missing.append(i)
                else:
                    del self.inbox[_k]
                    removed.append(i)
        if removed:
            out("INBOX_REMOVE ids=%s" % ",".join(str(i) for i in removed))
        return {"ok": True, "removed": removed, "missing": missing}

    def status(self):
        last_ok = self.ws_last_ok
        entry = self._group_whitelist()  # 首次访问触发加载（sig 缓存，之后只是 stat）
        with self.lock:
            ws_error = self.ws_error
            caps = dict(self.onebot_capabilities)
        return {
            "running": True,
            "pid": os.getpid(),
            "uptime": now_ts() - self.start_time,
            # 展示地址（safe_url）：scheme://host[:port]+路径，不含查询串与
            # 用户信息——外部协议端的地址可能把访问令牌写在查询串里，/status
            # 会经管理台原样转给页面。另两个框架的地址没有查询串，结果不变。
            "ws_url": self.ws.safe_url,
            "ws_connected": self.ws.connected,
            "ws_last_ok": last_ok,
            # 动作通道探活：120s 内无成功响应 = 半死（探活独立于消息流量）
            "ws_alive": bool(last_ok) and (now_ts() - last_ok) < 120,
            # 最近一次断开原因分类（ws_error_kind）：连上时清回 None，界面据此换文案
            "ws_error": ws_error,
            "login": self.login,
            # 协议端实测能力（版本/发图/发语音）；断开或未探到时为空
            "onebot_capabilities": caps,
            "inbox_pending": len(self.inbox),
            "stats": self.stats,
            # 群白名单状态（S20）：file 正常读文件 / default_all 没有配置文件、
            # 所有群生效 / default_groups 没有配置文件、用启动参数 --groups 的
            # 群列表 / stale 文件坏了、在用上一份 / broken 文件坏了、没有上一份 /
            # disabled 总开关关着。wl_error 出问题时给一句原因，正常为空串。
            "wl_state": self._wl_state,
            "wl_error": self._wl_error,
            # 群名单真实生效状态（管理台显示用）：取值即 _group_whitelist 当前
            # 返回条目里的 groups / allow_all（disabled 总开关关时也如实报条目）
            "wl_groups": list(entry.get("groups", [])),
            "wl_allow_all": bool(entry.get("allow_all")),
            "data_dir": DATA_DIR,
        }

    def friend_names(self, force=False):
        """QQ号→昵称映射（get_friend_list；缓存常驻，启动登录后预取）。"""
        with self.lock:
            if self._friend_names is not None and not force:
                return self._friend_names
        try:
            data = self._call_action("get_friend_list", {}, timeout=12)
            names = {}
            for f in data if isinstance(data, list) else []:
                if isinstance(f, dict) and f.get("user_id"):
                    names[str(f["user_id"])] = str(
                        f.get("nickname") or f.get("remark") or "")
            with self.lock:
                self._friend_names = names
                self._friend_names_ts = time.time()
            out("AGENT_LOG {\"msg\": \"friend_list\", \"count\": %d}" % len(names))
            return names
        except Exception as e:
            out("AGENT_LOG {\"msg\": \"friend_list_fail\", \"detail\": %s}"
                % json.dumps(repr(e)[:120]))
            with self.lock:
                return self._friend_names or {}

    def group_names(self, force=False):
        """群号→群名映射（get_group_list；缓存常驻，启动登录后预取、
        新增白名单群时 force 刷新；失败返回旧值或空）。"""
        with self.lock:
            if self._group_names is not None and not force:
                return self._group_names
        try:
            data = self._call_action("get_group_list", {}, timeout=12)
            names = {}
            for g in data if isinstance(data, list) else []:
                if isinstance(g, dict) and g.get("group_id"):
                    names[str(g["group_id"])] = str(g.get("group_name") or "")
            with self.lock:
                self._group_names = names
                self._group_names_ts = time.time()
            out("AGENT_LOG {\"msg\": \"group_list\", \"count\": %d}" % len(names))
            return names
        except Exception as e:
            out("AGENT_LOG {\"msg\": \"group_list_fail\", \"detail\": %s}"
                % json.dumps(repr(e)[:120]))
            with self.lock:
                return self._group_names or {}

    def start_recv_thread(self):
        """拉起 WS 接收线程并登记（main 首拉与巡检兜底重拉共用同一入口）。"""
        t = threading.Thread(target=self.ws.run_forever, daemon=True, name="ws-recv")
        with self.lock:
            self._ws_recv_thread = t
        t.start()
        return t

    def _ws_recv_needs_restart(self):
        """WS 接收线程兜底巡检的判定（可单测）：daemon 没在停止而接收线程
        已经死了 → 需要重拉。尚未启动过（None）不算——首拉由 main 负责。"""
        if self.stop_flag.is_set():
            return False
        t = self._ws_recv_thread
        return t is not None and not t.is_alive()

    def _ws_recv_watchdog(self):
        """巡检兜底（L7）：接收线程意外退出而 daemon 仍在运行 → 重拉。
        线程带崩后进程和端口都还在，看起来活着却永远收不到消息。"""
        if not self._ws_recv_needs_restart():
            return
        out("AGENT_LOG {\"msg\": \"WS_RX_RESTART\"}")
        try:
            self.start_recv_thread()
        except Exception as e:
            out("AGENT_LOG {\"msg\": \"WS_RX_RESTART_FAIL\", \"detail\": %s}"
                % json.dumps(repr(e)[:120]))

    def _probe_loop(self):
        """动作通道探活（45s 一次）：get_login_info 探测 NapCat 是否仍响应。
        连续 2 次失败且连接显示在线 = 半死连接 → 硬复位 socket 触发重连。
        复位至少间隔 120s（防止对刚重连好的新连接反复拆线）。
        兼职跑群管定时禁言检查（限频 60s，跨午夜窗口支持 23:00→08:00）；
        顺带每 5s 巡检 WS 接收线程是否意外退出（L7 兜底）。"""
        fails = 0
        last_reset = 0.0
        last_sched = 0.0
        while not self.stop_flag.is_set():
            # 一次性 sleep(45) 拆成 5s 一段：每段先巡检接收线程（_ws_recv_watchdog），
            # 线程带崩不用等满一个探活周期才被发现
            for _ in range(9):
                if self.stop_flag.is_set():
                    break
                self._ws_recv_watchdog()
                time.sleep(5)
            if self.stop_flag.is_set() or not self.ws.connected:
                fails = 0
                continue
            try:
                self._call_action("get_login_info", {}, timeout=8)
                self.ws_last_ok = time.time()
                fails = 0
                # 登录晚于连接时的能力补探：探活通了、能力表还空 → 再探一次。
                # 每条连接最多 5 次（_on_ws_status connected 时清零计数），
                # 防止协议端不支持这几个动作时每 45 秒空转三发。
                with self.lock:
                    do_probe = False
                    if self.ws.connected and not self.onebot_capabilities \
                            and self._caps_probes < 5:
                        self._caps_probes += 1
                        connection = self.ws.sock
                        do_probe = True
                if do_probe:
                    threading.Thread(target=self._query_capabilities,
                                     args=(connection,), daemon=True).start()
            except Exception as e:
                fails += 1
                out("AGENT_LOG {\"msg\": \"ws_probe_fail\", \"detail\": %s, \"fails\": %d}"
                    % (json.dumps(repr(e)[:120]), fails))
                if fails >= 2 and time.time() - last_reset > 120:
                    last_reset = time.time()
                    out("AGENT_LOG {\"msg\": \"ws_probe_reset\", \"detail\": \"半死连接，硬复位重连\"}")
                    try:
                        self.ws.reset()
                    except Exception:
                        pass
                    fails = 0
            # ---- 群管：定时全群禁言 ----
            now = time.time()
            if now - last_sched >= 60:
                last_sched = now
                try:
                    self._sched_ban_tick()
                except Exception as e:
                    out("AGENT_LOG {\"msg\": \"sched_ban_err\", \"detail\": %s}"
                        % json.dumps(repr(e)[:120]))

    def _group_admin_cfg(self):
        """群管配置热加载（group_admin.json；结构见本文件头部 GROUP_ADMIN_PATH
        定义处的注释——UI 群管理页维护，daemon 只往组内 _state 写执行日期）。"""
        sig = file_sig(GROUP_ADMIN_PATH)
        if sig != self._ga_sig:
            data = {}
            try:
                with open(GROUP_ADMIN_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    data = {}
            except (OSError, ValueError):
                data = {}
            with self.lock:
                self._ga_cfg = data
                self._ga_sig = sig
        return self._ga_cfg

    def _group_admin_save(self, data):
        with self.lock:
            self._ga_cfg = data
            self._ga_sig = file_sig(GROUP_ADMIN_PATH)
        import pathlib
        pathlib.Path(GROUP_ADMIN_PATH).write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        # 写后重取签名（write 改 mtime，避免下一读误判变更）
        self._ga_sig = file_sig(GROUP_ADMIN_PATH)

    def _sched_ban_tick(self):
        """定时全群禁言到点触发。状态记在配置文件 _state（重启不重复触发）：
        muted_date/unmuted_date=当日已执行过该动作的日期。支持跨午夜窗口
        （mute 23:00 > unmute 08:00：禁言时段=[mute,24:00)∪[00:00,unmute)）。"""
        cfg_all = self._group_admin_cfg()
        today = time.strftime("%Y-%m-%d")
        hhmm = time.strftime("%H:%M")
        changed = False
        for gid, cfg in (cfg_all.get("groups") or {}).items():
            sched = cfg.get("sched_ban") or {}
            if not sched.get("on"):
                continue
            try:
                m_t = str(sched.get("mute_hhmm") or "23:00")
                u_t = str(sched.get("unmute_hhmm") or "08:00")
                m_h, m_m = [int(x) for x in m_t.split(":")[:2]]
                u_h, u_m = [int(x) for x in u_t.split(":")[:2]]
            except (TypeError, ValueError):
                continue
            cur = time.localtime()
            cur_min = cur.tm_hour * 60 + cur.tm_min
            cross = (m_h * 60 + m_m) > (u_h * 60 + u_m)   # 跨午夜窗口
            state = cfg.setdefault("_state", {})
            gid_i = int(gid)
            try:
                if cross:
                    # 到禁言点（今天还没禁过）→ 禁
                    if cur_min >= m_h * 60 + m_m and state.get("muted_date") != today:
                        self._call_action("set_group_whole_ban",
                                          {"group_id": gid_i, "enable": True}, timeout=10)
                        state["muted_date"] = today
                        state.pop("unmuted_date", None)
                        changed = True
                        out("GROUP_ADMIN sched_mute group=%s at=%s" % (gid, m_t))
                    # 到解禁点 → 解。跨午夜窗口里禁言发生在今天之前：必须是
                    # 「今天已过解禁时刻」且「上一次禁言还没被解除」。此前条件
                    # 写成 cur_min < 解禁时刻，一过零点就立刻解禁（23:30 禁、
                    # 07:30 解的配置实际只禁到 0 点）
                    elif cur_min >= u_h * 60 + u_m and state.get("unmuted_date") != today \
                            and state.get("muted_date") and state["muted_date"] < today \
                            and (not state.get("unmuted_date")
                                 or state["unmuted_date"] < state["muted_date"]):
                        self._call_action("set_group_whole_ban",
                                          {"group_id": gid_i, "enable": False}, timeout=10)
                        state["unmuted_date"] = today
                        changed = True
                        out("GROUP_ADMIN sched_unmute group=%s at=%s" % (gid, u_t))
                else:
                    # 同日窗口 [mute, unmute)
                    if m_h * 60 + m_m <= cur_min < u_h * 60 + u_m \
                            and state.get("muted_date") != today:
                        self._call_action("set_group_whole_ban",
                                          {"group_id": gid_i, "enable": True}, timeout=10)
                        state["muted_date"] = today
                        changed = True
                        out("GROUP_ADMIN sched_mute group=%s at=%s" % (gid, m_t))
                    elif cur_min >= u_h * 60 + u_m and state.get("unmuted_date") != today:
                        self._call_action("set_group_whole_ban",
                                          {"group_id": gid_i, "enable": False}, timeout=10)
                        state["unmuted_date"] = today
                        changed = True
                        out("GROUP_ADMIN sched_unmute group=%s at=%s" % (gid, u_t))
            except Exception as e:
                out("AGENT_LOG {\"msg\": \"sched_ban_fail\", \"group\": %s, \"detail\": %s}"
                    % (json.dumps(str(gid)), json.dumps(repr(e)[:100])))
        if changed:
            self._group_admin_save(cfg_all)

    def _resolve_member(self, group_id, who):
        """群成员解析：who=QQ号直用；名字→get_group_member_list 按 群名片
        /昵称 精确→前缀→包含 匹配。返回 (qq, 显示名) 或 (None, 原因)。
        同一档命中多个不同 QQ 视为歧义：返回 (None, 提示语)，调用方据此
        不执行任何动作、只回一句让主人说全名或直接给 QQ 号。"""
        w = str(who or "").strip()
        if not w:
            return None, "没说是谁"
        if w.isdigit() and len(w) >= 5:
            return w, w
        try:
            data = self._call_action("get_group_member_list",
                                     {"group_id": int(group_id)}, timeout=12)
        except Exception as e:
            return None, "拉群成员列表失败：%s" % repr(e)[:80]
        exact, prefix, fuzzy = [], [], []   # 各档命中 (qq, 显示名)，按成员顺序
        def _tier_add(tier, qq, disp):
            if qq and all(h[0] != qq for h in tier):
                tier.append((qq, disp))
        # 全量扫描（不提前停）：精确命中也可能不止一个人，必须都数进来
        for m in (data if isinstance(data, list) else []):
            card = str(m.get("card") or "").strip()
            nick = str(m.get("nickname") or "").strip()
            qq = str(m.get("user_id") or "")
            for nm in (card, nick):
                if not nm:
                    continue
                if nm == w:
                    _tier_add(exact, qq, card or nick)
                    break
                if nm.startswith(w):
                    _tier_add(prefix, qq, card or nick)
                if w in nm:
                    _tier_add(fuzzy, qq, card or nick)
        # 档位优先级不变（精确→前缀→包含）；某档唯一才执行，多个人命中
        # 同档 = 歧义，绝不挑第一个执行
        for tier in (exact, prefix, fuzzy):
            if len(tier) > 1:
                return None, ("「%s」不止一个人匹配：%s。请说全名或直接给 QQ 号"
                              % (w[:20], "、".join(h[1] for h in tier[:5])))
            if tier:
                return tier[0]
        return None, "群里没找到叫「%s」的人（可让我按QQ号来）" % w[:20]

    _AT_NAME_TTL = 600          # 群成员显示名缓存有效期（秒）
    _AT_NAME_RETRY = 60         # 拉取失败后的退避（秒）

    def _at_name_table(self, group_id):
        """群成员 QQ号→显示名表（群名片优先、昵称其次）——**只查缓存**。
        缓存新鲜返回 {qq: 显示名}；没有或过期返回 None。不调任何接口：
        这个函数可以在 ws 收线程上调。
        返回 {} 表示「缓存里有、但一个人都没解析出来」；调用方据此直接按
        「@QQ:号码」处理。"""
        gid = str(group_id or "")
        if not gid:
            return None
        with self.lock:
            ent = self._at_name_cache.get(gid)
        if not ent:
            return None
        age = time.time() - ent[0]
        if age >= self._AT_NAME_TTL:
            return None
        if age >= self._AT_NAME_TTL - self._AT_NAME_RETRY:
            return None             # 上次拉取失败的退避条目：当没有
        return ent[1]

    def _fetch_at_names(self, group_id):
        """调 get_group_member_list 填充缓存，返回表；失败返回 None。
        **只能在后台线程里调**：NapCat 的回包由 ws 收线程分发，在收线程上
        同步等它＝死等到超时（2026-12-07 本单首版就栽在这里：名字换不出来、
        还每条消息卡住整条收件管线 8 秒）。失败也记一条退避条目，别让每条
        带 @ 的消息都去敲接口。"""
        gid = str(group_id or "")
        if not gid:
            return None
        try:
            data = self._call_action("get_group_member_list",
                                     {"group_id": int(gid)}, timeout=8)
        except Exception:
            with self.lock:
                self._at_name_cache[gid] = (
                    time.time() - (self._AT_NAME_TTL - self._AT_NAME_RETRY), {})
            return None
        names = {}
        for m in (data if isinstance(data, list) else []):
            if not isinstance(m, dict) or not m.get("user_id"):
                continue
            disp = str(m.get("card") or m.get("nickname") or "").strip()
            if disp:
                names[str(m["user_id"])] = disp[:24]
        with self.lock:
            self._at_name_cache[gid] = (time.time(), names)
            # 条目数设个上限：长期运行、接触过的群很多时不无界增长
            if len(self._at_name_cache) > 500:
                for k in sorted(self._at_name_cache,
                                key=lambda k: self._at_name_cache[k][0])[:100]:
                    self._at_name_cache.pop(k, None)
        return names

    def _needs_at_names(self, info):
        """这条消息是否需要换 @ 的名字：群聊、@了机器人、且 @ 的其它人里有
        渲染成「@QQ:号码」的（at 段不带 name 的）。没 @ 机器人的消息一律不换
        ——那是群友之间的对话，机器人不该去读群名片（范围只落在被@的消息上）。"""
        if not info.get("at_me"):
            return False
        names = info.get("at_other_name") or []
        return any(not str(n or "").strip() for n in names)

    def _resolve_at_names(self, info, table):
        """把这条消息里被@的「其它群友」从 QQ 号换成显示名（纯计算，不调接口）。
        extract_message_info 已记下 at_other_qq / at_other_name（渲染用的名字，
        at 段不带 name 时为空、文本里是「@QQ:号码」）。这里只给缺名字的人在
        table 里查并替换文本里的占位；at 段自带 name 的原样保留。
        占位替换带号码边界（后面不能再是数字）：两个号码互为前缀时
        （10086 与 10086666），短的不会命中长的——否则第二个人会被渲染成
        「甲乙丙666」这种错名。
        info["at_names"]：被@的其它人的显示名，**与 at_others（QQ 号）逐位对应、
        按 @ 的顺序**——查不到名字的那一位留空串；一个名字都没有时不设。
        触发判定照旧用 info["at_users"]（QQ 号），这里不动它。
        任何异常都吞掉：这条消息照旧按「@QQ:号码」处理。"""
        try:
            qqs = [str(q) for q in (info.get("at_other_qq") or [])]
            if not qqs:
                return info
            names = [str(n or "") for n in (info.get("at_other_name") or [])]
            names += [""] * (len(qqs) - len(names))       # 长度对齐（防御）
            names = names[:len(qqs)]
            table = table if isinstance(table, dict) else {}
            names = [nm or str(table.get(q, "") or "") for q, nm in zip(qqs, names)]
            text = str(info.get("text") or "")
            for q, nm in zip(qqs, names):
                if nm:
                    text = re.sub(r"@QQ:%s(?!\d)" % re.escape(q),
                                  "@" + nm.replace("\\", "\\\\"), text)
            info["text"] = text
            if any(names):
                info["at_names"] = names[:5]
        except Exception:
            pass
        return info

    def _ingest_with_at_names(self, ev, chat_type, chat_id, chat_name,
                              user_id, sender_name, info):
        """被@且@了别的群友、而本群的成员名单缓存是冷的：在工作线程里拉名单、
        换名字、再走常规入库（照合并转发的 _ingest_with_forward 先例）。
        拉不到就按「@QQ:号码」入库——行为与换名字这个功能上线之前相同。"""
        try:
            self._resolve_at_names(info, self._fetch_at_names(chat_id))
        except Exception as e:
            out("AGENT_LOG {\"msg\": \"at_names_fetch_fail\", \"detail\": %s}"
                % json.dumps(repr(e)[:120]))
        self._ingest_message(ev, chat_type, chat_id, chat_name, user_id,
                             sender_name, info)

    def _gadmin_human_err(self, e):
        """群管接口错误 → 人话（2026-11-13 用户实测：解禁管理员报
        cannot ban admin 被原样甩给主人）。按 NapCat 错误文本分类翻译，
        认不出也绝不输出 RuntimeError 原文。"""
        t = str(e)
        if "cannot ban owner" in t or "群主" in t:
            return "TA是群主——群主的禁言我动不了，得TA自己来"
        if "cannot ban admin" in t:
            return "TA也是管理员，同级管不了同级——这事儿得群主出手"
        if "无权限" in t or "not admin" in t or "403" in t or "权限不足" in t:
            return "我在这个群还没有管理员权限，办不动这个"
        if "not found" in t or "不存在" in t:
            return "QQ那边说找不到这个目标（人或群可能不对）"
        t = t.replace("RuntimeError(", "").replace("OneBot 动作失败", "").strip(") '\"")
        return "QQ那边没让这次操作成功（%s）" % t[:60]

    def gadmin_exec(self, body):
        """自然语言群管执行入口（agent 转发；[GADMIN] 标记解析结果）。
        op: ban 禁言 / unban 解禁 / whole 全体禁言 / notice 公告 / recall 撤回。
        返回 {ok, detail}——detail 是给模型回话用的人话。"""
        b = body if isinstance(body, dict) else {}
        op = str(b.get("op") or "").strip()
        gid = str(b.get("group_id") or "").strip()
        if not gid.isdigit():
            return {"ok": False, "detail": "群号不对"}
        gid_i = int(gid)
        try:
            if op in ("ban", "unban"):
                qq, name = self._resolve_member(gid, b.get("who"))
                if not qq:
                    return {"ok": False, "detail": name}
                mins = 0
                if op == "ban":
                    try:
                        mins = max(1, min(43200, int(b.get("minutes") or 10)))
                    except (TypeError, ValueError):
                        mins = 10
                self._call_action("set_group_ban",
                                  {"group_id": gid_i, "user_id": int(qq),
                                   "duration": mins * 60}, timeout=15)
                out("GADMIN_EXEC %s group=%s who=%s(%s) min=%s"
                    % (op, gid, qq, name, mins))
                return {"ok": True, "detail": ("已把 %s 禁言 %d 分钟"
                                               % (name, mins)) if op == "ban" else
                                              ("已解除 %s 的禁言" % name)}
            if op == "whole":
                on = bool(b.get("on"))
                self._call_action("set_group_whole_ban",
                                  {"group_id": gid_i, "enable": on}, timeout=15)
                out("GADMIN_EXEC whole group=%s on=%s" % (gid, on))
                return {"ok": True, "detail": ("已开启 %s 全体禁言" % gid) if on
                        else ("已解除 %s 全体禁言" % gid)}
            if op == "notice":
                content = str(b.get("content") or "").strip()
                if not content:
                    return {"ok": False, "detail": "公告内容是空的"}
                self._call_action("_send_group_notice",
                                  {"group_id": gid_i, "content": content[:2000]},
                                  timeout=15)
                out("GADMIN_EXEC notice group=%s len=%d" % (gid, len(content)))
                return {"ok": True, "detail": "公告已经发到群里了"}
            if op == "recall":
                qq, name = self._resolve_member(gid, b.get("who"))
                if not qq:
                    return {"ok": False, "detail": name}
                try:
                    n = max(1, min(10, int(b.get("count") or 1)))
                except (TypeError, ValueError):
                    n = 1
                key = "group_%s" % gid
                with self.lock:
                    hist = list(self.mem_history.get(key, []))
                mids = []
                for rec in reversed(hist):
                    if len(mids) >= n:
                        break
                    if str(rec.get("sender_id") or "") == qq and \
                            rec.get("message_id") and not rec.get("is_bot"):
                        mids.append(str(rec["message_id"]))
                if not mids:
                    return {"ok": False, "detail":
                            "%s 最近没有能撤回的消息（只支持撤回近期消息）" % name}
                okn = 0
                for mid in mids:
                    try:
                        self._call_action("delete_msg",
                                          {"message_id": mid}, timeout=10)
                        okn += 1
                    except Exception:
                        pass
                out("GADMIN_EXEC recall group=%s who=%s(%s) %d/%d"
                    % (gid, qq, name, okn, len(mids)))
                return {"ok": True, "detail": "已撤回 %s 的 %d 条消息"
                        % (name, okn)}
            return {"ok": False, "detail": "不支持的操作：%s" % op[:20]}
        except Exception as e:
            out("AGENT_LOG {\"msg\": \"gadmin_exec_fail\", \"op\": %s, \"detail\": %s}"
                % (json.dumps(op), json.dumps(repr(e)[:120])))
            return {"ok": False, "detail": self._gadmin_human_err(e)}

    # ---------- 群文件（只读：列表 + 下载链接；agent 转发用） ----------

    @staticmethod
    def _gfile_gid(value):
        """群号校验：5–12 位数字组成的字符串（int 也收，转成字符串）。
        返回 (字符串群号, None) 或 (None, 一句拒绝原因)。
        校验后以字符串传出：NapCat 三个群文件动作的 group_id 参数
        定义就是字符串（传数字它也能预处理收下，但不规范）。"""
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        # [0-9] 而非 \d：Python 的 \d 匹配全角数字（Unicode Nd），全角群号
        # 会被 int() 悄悄转成一个错号发出去——必须按 ASCII 数字拒绝。
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{5,12}", value):
            return None, "群号必须是 5-12 位数字"
        return value, None

    @staticmethod
    def _gfile_sane_str(value, what):
        """群文件接口的字符串参数校验：必须是 str、≤200 字、不含换行。
        不做规整（file_id 是 NapCat 重编码值，取链接要原样回传）。
        返回 (原值, None) 或 (None, 一句拒绝原因)。"""
        if not isinstance(value, str):
            return None, "%s 必须是字符串" % what
        if len(value) > 200:
            return None, "%s 超过 200 字上限" % what
        if "\n" in value or "\r" in value:
            return None, "%s 不能包含换行" % what
        return value, None

    def group_files(self, group_id, folder_id="", file_count=None):
        """列出群文件（只读；NapCat get_group_root_files /
        get_group_files_by_folder）。动作参数定义：group_id（字符串，
        必填）、folder_id（可选，空 = 根目录）、file_count（可选，一次
        最多列多少个文件，NapCat 默认 50）。file_count=None 时不带这个
        键；给了必须是 1–200 的 int（bool 不算），透传为数字。
        成功返回 {ok, data=接口 data 原样}；失败 {ok:False, detail:人话}。"""
        gid, err = self._gfile_gid(group_id)
        if err:
            return {"ok": False, "detail": err}
        params = {"group_id": gid}
        if folder_id:
            folder_id, err = self._gfile_sane_str(folder_id, "folder_id")
            if err:
                return {"ok": False, "detail": err}
            action = "get_group_files_by_folder"
            params["folder_id"] = folder_id
        else:
            action = "get_group_root_files"
        if file_count is not None:
            if (isinstance(file_count, bool) or not isinstance(file_count, int)
                    or not 1 <= file_count <= 200):
                return {"ok": False, "detail": "file_count 必须是 1-200 的整数"}
            params["file_count"] = file_count
        try:
            data = self._call_action(action, params, timeout=15)
        except Exception as e:
            out("AGENT_LOG {\"msg\": \"group_files_fail\", \"action\": %s, \"detail\": %s}"
                % (json.dumps(action), json.dumps(repr(e)[:120])))
            return {"ok": False, "detail": "群文件列表没取到（QQ那边没让这次查询成功）"}
        return {"ok": True, "data": data}

    def group_file_url(self, group_id, file_id):
        """取群文件下载链接（只读；NapCat get_group_file_url）。
        该动作参数定义只有 group_id（字符串）与 file_id（字符串），
        不收 busid；file_id 用 files[] 里 NapCat 重编码过的值原样回传。
        成功返回 {ok, data=接口 data 原样}；失败 {ok:False, detail:人话}。"""
        gid, err = self._gfile_gid(group_id)
        if err:
            return {"ok": False, "detail": err}
        file_id, err = self._gfile_sane_str(file_id, "file_id")
        if err:
            return {"ok": False, "detail": err}
        try:
            data = self._call_action("get_group_file_url",
                                     {"group_id": gid, "file_id": file_id},
                                     timeout=15)
        except Exception as e:
            out("AGENT_LOG {\"msg\": \"group_file_url_fail\", \"detail\": %s}"
                % json.dumps(repr(e)[:120]))
            return {"ok": False, "detail": "下载链接没取到（QQ那边没让这次查询成功）"}
        return {"ok": True, "data": data}

    def _gadmin_keyword_check(self, chat_type, chat_id, info, message_id):
        """关键词撤回/禁言（群管模块；白名单群消息逐条检查）。
        在 ws 收线程上调用——撤回/禁言动作丢后台线程执行（同步 _call_action
        死锁教训同 _enrich_reply）。机器人自己与触发的命令消息不查。
        返回 True=本条命中撤回关键词（消息正被后台撤回），调用方应就此止步
        不再回应；False=照常处理（含只命中禁言关键词的情况）。"""
        if chat_type != "group" or not message_id:
            return False
        if str(info.get("sender_id") or "") == str(self.login.get("user_id") or ""):
            return False
        cfg = ((self._group_admin_cfg().get("groups") or {}).get(str(chat_id)) or {})
        text = str(info.get("text") or "")
        if not text:
            return False

        def _hit(words):
            for w in words or []:
                w = str(w).strip()
                if w and w in text:
                    return w
            return None

        recall_kw = _hit(cfg.get("kw_recall")) if cfg.get("kw_recall_on") else None
        mute_kw = _hit(cfg.get("kw_mute_words")) if cfg.get("kw_mute_on") else None
        if not recall_kw and not mute_kw:
            return False
        mid = str(message_id)
        gid = int(chat_id)

        def _do():
            try:
                if recall_kw:
                    self._call_action("delete_msg", {"message_id": mid}, timeout=10)
                    out("GROUP_ADMIN recall group=%s kw=%.20s mid=%s"
                        % (gid, recall_kw, mid))
            except Exception as e:
                out("AGENT_LOG {\"msg\": \"gadmin_recall_fail\", \"detail\": %s}"
                    % json.dumps(repr(e)[:100]))
            try:
                if mute_kw:
                    mins = max(1, min(43200, int(cfg.get("kw_mute_min") or 10)))
                    uid = int(info.get("sender_id") or 0)
                    self._call_action("set_group_ban",
                                      {"group_id": gid, "user_id": uid,
                                       "duration": mins * 60}, timeout=10)
                    out("GROUP_ADMIN mute group=%s uid=%s %dmin kw=%.20s"
                        % (gid, uid, mins, mute_kw))
            except Exception as e:
                out("AGENT_LOG {\"msg\": \"gadmin_mute_fail\", \"detail\": %s}"
                    % json.dumps(repr(e)[:100]))

        threading.Thread(target=_do, daemon=True).start()
        return bool(recall_kw)


# ---------------------------------------------------------------------------
# HTTP 控制服务（仅绑定 127.0.0.1）
# ---------------------------------------------------------------------------

class CtlHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def handle_one_request(self):
        # 兜底：调用方（UI/agent）中途断开是常态（页面刷新/轮询取消），
        # BaseHTTPRequestHandler 默认把 WinError 10053 打成整段 traceback
        # 灌进日志——用户看到"报错"其实是无害的连接中断（曾因此误判故障）。
        try:
            super().handle_one_request()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            pass
        else:
            return
        # 异常后必须关连接：连接已断（或请求没走完、状态未知），若
        # close_connection 仍为 False，handle() 会在这条死连接上再次
        # readline——立刻再抛、再被这里吞掉，线程无限空转（生产旧进程
        # 曾积 160 个这类空转线程后对外停止响应）。异常一律不回包：连接已经坏了。
        self.close_connection = True

    @property
    def daemon(self):
        return self.server.daemon

    def _reply(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_token(self):
        """控制接口鉴权：令牌缺失一律拒绝（fail-closed）；有值则必须与
        X-QQBot-Token 一致。此前是 `not token or ...`——令牌文件缺失时全开。"""
        token = str(self.daemon.ctl_token or "").strip()
        got = str(self.headers.get("X-QQBot-Token", "") or "").strip()
        if not token or not got:
            return False
        try:
            return hmac.compare_digest(got, token)
        except TypeError:
            return False

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            raise ValueError("请求体不是合法 JSON")

    def do_GET(self):
        # 健康探测两条免令牌路由（WP-24）：在鉴权之前最先接走；令牌与
        # _check_token 同一份（self.daemon.ctl_token）
        import qq_common as _C
        hr = _C.health_response("daemon", self.path, self.headers,
                                self.daemon.ctl_token)
        if hr is not None:
            return self._reply(hr[0], hr[1])
        if not self._check_token():
            return self._reply(401, {"ok": False, "error": "token 校验失败"})
        u = urllib.parse.urlsplit(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if u.path == "/status":
                st = self.daemon.status()
                with self.daemon.lock:
                    st["quiet_until"] = self.daemon.quiet_until
                return self._reply(200, {"ok": True, **st})
            if u.path == "/group-admin":
                # 群管配置（UI 加载）：groups 配置体 + 白名单群名映射
                cfg = self.daemon._group_admin_cfg()
                return self._reply(200, {
                    "ok": True,
                    "chat_enabled": bool(cfg.get("chat_enabled")),
                    "groups": cfg.get("groups") or {},
                    "names": self.daemon.group_names()})
            if u.path == "/inbox":
                items = self.daemon.inbox_get(
                    only_triggered=q.get("triggered") in ("1", "true"),
                    limit=int(q.get("limit", 50)))
                return self._reply(200, {"ok": True, "items": items})
            if u.path == "/recent-chats":
                return self._reply(200, {"ok": True,
                                         "chats": self.daemon.recent_chats()})
            if u.path == "/group-list":
                return self._reply(200, {"ok": True,
                                         "names": self.daemon.group_names(
                                             force=q.get("refresh") in ("1", "true"))})
            if u.path == "/friend-list":
                return self._reply(200, {"ok": True,
                                         "names": self.daemon.friend_names(
                                             force=q.get("refresh") in ("1", "true"))})
            if u.path == "/history":
                recs = self.daemon.history(
                    q.get("chat_type", "group"), q.get("chat_id", ""),
                    limit=int(q.get("limit", 30)))
                return self._reply(200, {"ok": True, "items": recs})
            if u.path == "/observe":
                # 观察队列增量拉取（插件旁观学习用）：since 之后的消息按 seq 返回
                try:
                    since = int(q.get("since", 0))
                except (TypeError, ValueError):
                    since = 0
                with self.daemon.lock:
                    items = [dict(x) for x in self.daemon._observe if x["seq"] > since]
                    cur_seq = self.daemon._obs_seq
                return self._reply(200, {"ok": True, "seq": cur_seq,
                                         "items": items[:400]})
            return self._reply(404, {"ok": False, "error": "unknown path %s" % u.path})
        except Exception as e:
            return self._reply(400, {"ok": False, "error": repr(e)})

    def do_POST(self):
        if not self._check_token():
            return self._reply(401, {"ok": False, "error": "token 校验失败"})
        u = urllib.parse.urlsplit(self.path)
        try:
            body = self._body()
            d = self.daemon
            if u.path == "/ack":
                return self._reply(200, {"ok": True, **d.inbox_ack(body.get("ids", []))})
            if u.path == "/inbox/remove":
                # 按条移除（WP-30，等待分支专用）：不是水位、不碰 acked_max；
                # 请求体里一个合法编号都没有 → ok 假（与 /ack 的回包风格一致）
                ids = body.get("ids", [])
                if not [i for i in (ids or []) if str(i).isdigit() and int(i) > 0]:
                    return self._reply(200, {"ok": False, "error": "ids 要是正整数列表"})
                return self._reply(200, {"ok": True, **d.inbox_remove(ids)})
            if u.path == "/record-file":
                # 语音转文件（插件能力）：{message_id} → {ok, path=mp3 本地路径}
                return self._reply(200, d.get_voice_file(str(body.get("message_id") or "")))
            if u.path == "/msg-reaction":
                # 表情回应（agent [回应:id] 标记与插件用）：{message_id, emoji_id, on}
                ok, detail = d.set_msg_reaction(
                    str(body.get("message_id") or ""),
                    str(body.get("emoji_id") or ""),
                    bool(body.get("on", True)))
                return self._reply(200, {"ok": ok, "detail": detail})
            if u.path == "/image-file":
                # QQ 图本地化（视觉调用 base64 直传的数据源）：{url} → {ok, path}
                return self._reply(200, d.get_image_file(str(body.get("url") or "")))
            # ---------------- 群管模块（UI 转发；机器人需为目标群管理员） ----------------
            if u.path == "/gadmin-chat":
                # 自然语言群管总开关（UI）：{enabled: bool}（默认关；边界=仅主人）
                cfg_all = d._group_admin_cfg()
                cfg_all["chat_enabled"] = bool(body.get("enabled"))
                d._group_admin_save(cfg_all)
                out("AGENT_LOG {\"msg\": \"gadmin_chat\", \"enabled\": %s}"
                    % ("true" if cfg_all["chat_enabled"] else "false"))
                return self._reply(200, {"ok": True,
                                         "enabled": cfg_all["chat_enabled"]})
            if u.path == "/gadmin-exec":
                # 自然语言群管执行（agent [GADMIN] 标记；调用方已校验主人）
                # {op, group_id, who(名字或QQ), minutes, count, content, on}
                return self._reply(200, d.gadmin_exec(body))
            # ---------------- 群文件只读接口（agent 转发） ----------------
            if u.path == "/group-files":
                # 群文件列表：{group_id, folder_id?, file_count?}
                # （folder_id 空 = 根目录；file_count 一次最多列多少个）
                if not isinstance(body, dict) or not body.get("group_id"):
                    return self._reply(400, {"ok": False,
                                             "error": "需要 group_id（folder_id、file_count 可选）"})
                return self._reply(200, d.group_files(body.get("group_id"),
                                                      body.get("folder_id") or "",
                                                      body.get("file_count")))
            if u.path == "/group-file-url":
                # 群文件下载链接：{group_id, file_id}（动作不收 busid，多传忽略）
                if not isinstance(body, dict):
                    return self._reply(400, {"ok": False,
                                             "error": "请求体必须是 JSON 对象"})
                missing = [k for k in ("group_id", "file_id")
                           if not body.get(k)]
                if missing:
                    return self._reply(400, {"ok": False,
                                             "error": "缺少必填项：%s" % "、".join(missing)})
                return self._reply(200, d.group_file_url(body.get("group_id"),
                                                         body.get("file_id")))
            # ---------------- 群管模块（UI 转发；机器人需为目标群管理员） ----------------
            if u.path == "/group-admin/save":
                # {groups: {gid: cfg}} 整表保存（UI 编辑态直写，_state 保留）
                groups = body.get("groups")
                if not isinstance(groups, dict):
                    return self._reply(400, {"ok": False, "error": "groups 结构非法"})
                clean = {}
                # 在现有整份配置上改 groups：对话群管开关（chat_enabled）住在
                # 同一个文件的根键，此前整表只写 groups，在群管页点一次保存
                # 就把对话群管静默关掉了
                old_all = d._group_admin_cfg()
                if not isinstance(old_all, dict):
                    old_all = {}
                for gid, cfg in groups.items():
                    if not str(gid).isdigit() or not isinstance(cfg, dict):
                        continue
                    old_state = (((old_all.get("groups") or {})
                                  .get(str(gid)) or {}).get("_state")) or {}
                    sched = cfg.get("sched_ban") or {}
                    clean[str(gid)] = {
                        "sched_ban": {
                            "on": bool(sched.get("on")),
                            "mute_hhmm": str(sched.get("mute_hhmm") or "23:00")[:5],
                            "unmute_hhmm": str(sched.get("unmute_hhmm") or "08:00")[:5],
                        },
                        "kw_recall_on": bool(cfg.get("kw_recall_on")),
                        "kw_recall": [str(w).strip() for w in (cfg.get("kw_recall") or [])
                                      if str(w).strip()][:50],
                        "kw_mute_on": bool(cfg.get("kw_mute_on")),
                        "kw_mute_words": [str(w).strip() for w in (cfg.get("kw_mute_words") or [])
                                          if str(w).strip()][:50],
                        "kw_mute_min": max(1, min(43200, int(cfg.get("kw_mute_min") or 10))),
                        "_state": old_state,
                    }
                new_all = dict(old_all)
                new_all["groups"] = clean
                d._group_admin_save(new_all)
                return self._reply(200, {"ok": True, "count": len(clean),
                                         "chat_enabled": bool(new_all.get("chat_enabled"))})
            if u.path == "/notice-send":
                gid = str(body.get("group_id") or "")
                content = str(body.get("content") or "").strip()
                if not gid.isdigit() or not content:
                    return self._reply(400, {"ok": False, "error": "group_id/content 非法"})
                try:
                    d._call_action("_send_group_notice",
                                   {"group_id": int(gid), "content": content[:2000]},
                                   timeout=15)
                    return self._reply(200, {"ok": True})
                except Exception as e:
                    return self._reply(200, {"ok": False, "error": repr(e)[:200]})
            if u.path == "/notice-get":
                gid = str(body.get("group_id") or "")
                if not gid.isdigit():
                    return self._reply(400, {"ok": False, "error": "group_id 非法"})
                try:
                    data = d._call_action("_get_group_notice",
                                          {"group_id": int(gid)}, timeout=15)
                    notices = []
                    for n in (data if isinstance(data, list) else [])[:20]:
                        # NapCat 公告结构（实测）：正文在 message.text（无独立
                        # 标题字段），publish_time/sender_id 平铺，可带附图
                        msg = (n or {}).get("message") or {}
                        notices.append({
                            "title": "",
                            "text": str(msg.get("text") or "").replace(
                                "&#10;", "\n")[:600],
                            "ts": (n or {}).get("publish_time") or 0,
                            "sender": str((n or {}).get("sender_id") or ""),
                            "n_img": len(msg.get("images") or [])})
                    return self._reply(200, {"ok": True, "notices": notices})
                except Exception as e:
                    return self._reply(200, {"ok": False, "error": repr(e)[:200]})
            if u.path == "/whole-ban":
                gid = str(body.get("group_id") or "")
                if not gid.isdigit():
                    return self._reply(400, {"ok": False, "error": "group_id 非法"})
                try:
                    d._call_action("set_group_whole_ban",
                                   {"group_id": int(gid),
                                    "enable": bool(body.get("on"))}, timeout=15)
                    return self._reply(200, {"ok": True})
                except Exception as e:
                    return self._reply(200, {"ok": False, "error": repr(e)[:200]})
            if u.path == "/member-ban":
                gid = str(body.get("group_id") or "")
                uid = str(body.get("user_id") or "")
                try:
                    minutes = max(0, min(43200, int(body.get("minutes") or 0)))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "minutes 非法"})
                if not gid.isdigit() or not uid.isdigit():
                    return self._reply(400, {"ok": False, "error": "group_id/user_id 非法"})
                try:
                    d._call_action("set_group_ban",
                                   {"group_id": int(gid), "user_id": int(uid),
                                    "duration": minutes * 60}, timeout=15)
                    return self._reply(200, {"ok": True})
                except Exception as e:
                    return self._reply(200, {"ok": False, "error": repr(e)[:200]})
            if u.path == "/quiet":
                # 安静模式：{minutes: 0} 取消；正数=持续 N 分钟（@/回复仍响应）
                try:
                    minutes = max(0.0, min(float(body.get("minutes", 0)), 720.0))
                except (TypeError, ValueError):
                    return self._reply(400, {"ok": False, "error": "minutes 非法"})
                with d.lock:
                    if minutes > 0:
                        d.quiet_until = time.time() + minutes * 60
                    else:
                        d.quiet_until = 0.0
                    until = d.quiet_until
                out("AGENT_LOG {\"msg\": \"quiet\", \"until\": %s}" % until)
                return self._reply(200, {"ok": True, "quiet_until": until})
            if u.path == "/qq-status":
                kind = str(body.get("kind") or "").strip()
                ok, detail = d.set_qq_status(kind)
                return self._reply(200, {"ok": ok, "kind": kind, "detail": detail})
            if u.path == "/typing":
                # 「对方正在输入…」指示器（仅私聊；event_type 1=输入中 0=取消）
                uid = str(body.get("user_id") or "").strip()
                if not uid.isdigit() or len(uid) < 5:
                    return self._reply(400, {"ok": False, "error": "user_id 非法"})
                ok, detail = d.set_typing(uid, bool(body.get("on", True)))
                return self._reply(200, {"ok": ok, "detail": detail})
            if u.path == "/botloop":
                # agent 判定回执：确认 AI → 冷却+落盘 bot；否认 → 落盘 human；
                # precheck=True → 发问前预判跳过（弱证据，只清 1 小时不落盘）；
                # quiet=True → 悄悄降温（静默 quiet_min 分钟，不落盘）；
                # asked=True → 试探已发出，给 probe 相补记时间戳；
                # probation=True → verify 判"像真人"，cleared 1 小时缓期落盘
                return self._reply(200, d.botloop_report(
                    body.get("chat_type") or "group",
                    str(body.get("chat_id") or ""),
                    str(body.get("sender_id") or ""),
                    bool(body.get("confirmed")),
                    body.get("cooldown_min"),
                    bool(body.get("precheck")),
                    bool(body.get("quiet")),
                    body.get("quiet_min"),
                    bool(body.get("asked")),
                    bool(body.get("probation"))))
            if u.path == "/send":
                res = d.send_texts(body["chat_type"], body["chat_id"], body["texts"],
                                   reply_message_id=body.get("reply_message_id"),
                                   bypass_dedupe=bool(body.get("bypass_dedupe")))
                return self._reply(200, {"ok": True, **res})
            if u.path == "/send-image":
                res = d.send_image(body["chat_type"], body["chat_id"],
                                   body["file"], body.get("caption"),
                                   wait=bool(body.get("wait")),
                                   allow_any=bool(body.get("allow_any")))
                return self._reply(200, {"ok": True, **res})
            if u.path == "/send-record":
                res = d.send_record(body["chat_type"], body["chat_id"],
                                    body["file"], body.get("text") or "")
                return self._reply(200, {"ok": True, **res})
            if u.path == "/send-file":
                res = d.send_file(body["chat_type"], body["chat_id"],
                                  body["file"],
                                  allow_any=bool(body.get("allow_any")))
                return self._reply(200, {"ok": True, **res})
            if u.path == "/ws-reconnect":
                # 改完地址或令牌后触发一次重连（不必重启机器人）：连着就
                # reset()（接收循环会自动重连），没连着就空操作
                was = bool(d.ws.connected)
                if was:
                    d.ws.reset()
                return self._reply(200, {"ok": True, "was_connected": was})
            if u.path == "/test/inject":
                # 默认旁路不去重（保持原有行为）；"dedupe": true 走真实 WS
                # 路径（先收件去重再分发），给测试用的入口
                if body.get("dedupe"):
                    d._on_ws_event(body["event"])
                else:
                    d._dispatch_ws_event(body["event"])
                return self._reply(200, {"ok": True, "injected": True})
            if u.path == "/wait-follow":
                # 等到了就接上后续内容（2026-12-03）：agent 判「对方话没说完」
                # 时登记原话——回头找 TA 已发的后续合成一条入箱，没找到才布防
                ct = str(body.get("chat_type") or "")
                cid = str(body.get("chat_id") or "")
                sid = str(body.get("sender_id") or "")
                if ct != "group" or not cid or not sid:
                    return self._reply(400, {"ok": False, "error":
                        "wait-follow 需要 group 会话与非空 chat_id/sender_id"})
                return self._reply(200, d.wait_follow_handle(
                    ct, cid, sid, body.get("anchor")))
            if u.path == "/shutdown":
                self._reply(200, {"ok": True, "bye": True})
                threading.Thread(target=self._delayed_stop, daemon=True).start()
                return
            return self._reply(404, {"ok": False, "error": "unknown path %s" % u.path})
        except Exception as e:
            return self._reply(400, {"ok": False, "error": repr(e)})

    def _delayed_stop(self):
        time.sleep(0.3)
        # 退出前尽力把状态切到离开（开关开启时；同步短超时，不阻塞退出）
        try:
            if load_app_config().get("qq_status_auto") and self.ws.connected:
                self.set_qq_status("away")
        except Exception:
            pass
        self.server.daemon.stop_flag.set()
        self.server.daemon.ws.close()
        threading.Thread(target=lambda: (time.sleep(0.8), os._exit(0)), daemon=True).start()


class CtlServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    # 不用 SO_REUSEADDR：Windows 上它是「强占」语义——两个进程可同时 bind
    # 同一端口（新旧实例并存、请求被随机路由到其中一个，前端表现为保存
    # 「网络错误」）。改独占绑定：第二个实例启动即失败，问题立刻可见。
    allow_reuse_address = False

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET,
                                   socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def _ready_record(pid, ctl_port, ws_url):
    """启动就绪时打给日志的那一行（daemon_ready）。地址只打展示用的安全形式
    （scheme://host[:port]＋路径，不含查询串与用户信息）：外部协议端的地址
    可能把访问令牌写在查询串里，而这行日志在管理台的运行日志页上看得到。"""
    return {"daemon_ready": True, "pid": pid, "ctl_port": ctl_port,
            "ws_url": WSClient._safe_url_of(ws_url) or "", "data_dir": DATA_DIR}


def main():
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="qq-bot OneBot v11 daemon")
    ap.add_argument("--ws-url", default="ws://127.0.0.1:3001")
    ap.add_argument("--ws-token", default="")
    ap.add_argument("--port", type=int, default=39763)
    ap.add_argument("--ctl-token", default="")
    # 发图片/语音给协议端的方式：file=本机路径（默认，与从前一致）；
    # base64=内容编码进消息（外部协议端读不到本机路径时由启动方传入）
    ap.add_argument("--media-mode", choices=("file", "base64"), default="file")
    ap.add_argument("--wake-words", default="", help="逗号分隔的唤醒词")
    ap.add_argument("--groups", default="", help="群号白名单，逗号分隔；空=全部")
    ap.add_argument("--no-private", action="store_true")
    args = ap.parse_args()

    cfg = {
        "wake_words": [w.strip() for w in args.wake_words.split(",") if w.strip()],
        "group_whitelist": [g.strip() for g in args.groups.split(",") if g.strip()],
        "private_always": not args.no_private,
    }

    d = Daemon(args.ws_url, args.ws_token, cfg, ctl_port=args.port,
               ctl_token=args.ctl_token, media_mode=args.media_mode)
    # 控制端口被占（两处同时拉起同一组件、抢端口失败的分身）：立刻以退出码
    # 3 退出，绝不做没端口的僵尸进程（此前只打回溯、进程一直挂着）。
    try:
        ctl = CtlServer(("127.0.0.1", args.port), CtlHandler)
    except OSError as e:
        if getattr(e, "winerror", None) == 10048 or e.errno == errno.EADDRINUSE:
            out("SERVICE_PORT_BUSY port=%d action=exit" % args.port)
            os._exit(3)   # 此时尚无任何线程/子进程在跑，退出不留东西
        raise
    ctl.daemon = d
    out(json.dumps(_ready_record(os.getpid(), args.port, args.ws_url),
                   ensure_ascii=False))
    d.start_recv_thread()
    threading.Thread(target=d._probe_loop, daemon=True).start()
    try:
        while not d.stop_flag.is_set():
            ctl.handle_request()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        ctl.server_close()
        d.ws.close()
        out("AGENT_LOG {\"msg\": \"daemon_exit\"}")


if __name__ == "__main__":
    main()
