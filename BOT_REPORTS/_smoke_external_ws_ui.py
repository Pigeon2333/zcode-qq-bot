# -*- coding: utf-8 -*-
"""冒烟：外部协议端地址的界面部分（WP-26b）。

钉住的不变量：
  - 框架管理页：所有后端下都渲染「外部 OneBot 设置」卡片；napcat / llonebot
    后端下，去掉这一张卡片后其余 HTML 与改动前逐字节相同（--base 对照）。
  - 状态页：只在 current 为 external_ws 时把「NapCat 登录密钥」卡换成「外部
    协议端」卡（地址去查询串、连接状态带原因、令牌只报已设置/未设置、重新
    连接）；napcat 后端下整页 HTML 与改动前逐字节相同；启动任务卡对
    component="external" 的 note 能显示（映射为「外部协议端」），其它
    component 的渲染不动。
  - /api/backends 多 external_url（去查询串）/external_token_set/external_
    media_mode 三键，现有键不动；令牌任何应答、日志、页面都不出现。
  - /api/external-ws-save：三项要么全存要么全不存；令牌只在当前后端是
    external_ws 时写 ws_token 文件；media_mode 只认 auto/base64/file；
    令牌只允许可见 ASCII。
  - /api/onebot-test：只握手、总时限 8 秒、结束一律 close()；应答分类与
    短语来自 WP-26a 的 ws_error_kind / ws_error_phrase；不写文件。
  - /api/ws-reconnect：转发 daemon；daemon 不在线回「消息管道没有在运行」。
  - /api/backend-switch 切 external_ws：地址不合规在停任何组件之前拒绝；
    ws_token 在「停组件 → 保存配置」之后、「按新框架启动」之前写入；另两个
    后端的请求与调用次序与改动前完全相同（body 带 ws_token 也不写令牌）。

硬性前置（2026-12-16 事故后立，第一次跑就带齐）：
  - S.power_off / S.power_on 打桩成记录器，S.ensure_daemon / ensure_agent /
    _spawn / stop_napcat / stop_llonebot / start_napcat / start_llonebot
    打桩成一调用就抛错的记录器——一个真进程都不拉、一个协议端进程都不碰；
  - 配置里的四个端口一律现取空闲端口，逐个断言不等于 3001/3002/39763/
    39764/39765；
  - import 被测模块后、跑任何用例前断言 C.DATA_DIR 不在生产目录下。

页面脚本在 node 沙箱里跑（照 _smoke_uifix2.py 的做法；JS 文本运行时落到
一次性临时目录再跑，不依赖仓库外路径）。逐字节对照那类断言只有带
--base 才跑；不带基线时另有静态断言守同一批不变量。

用法：
  python BOT_REPORTS/_smoke_external_ws_ui.py
      [--scripts <被测 scripts 目录>] [--base <基线导出目录>] [--mutate M1..M9]
  --base 另起子进程对旧代码跑同一套断言（应当红），红条数与编号原样转发；
  --mutate 在被测目录的临时副本上用「全文唯一的精确文本片段 → 替换」改坏
  一处实现再起子进程跑全套，按 FAIL 行第一个词（断言 id）核对预期名单。
"""
import argparse
import base64
import difflib
import hashlib
import http.client
import io
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测的 scripts 目录（仓库当前版或任意导出副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（git archive 导出副本）；给了才另起子进程对照")
ap.add_argument("--mutate", default="",
                help="M1..M9：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

sys.dont_write_bytecode = True
SCRIPTS = os.path.abspath(args.scripts)
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块前生效：DATA_DIR 等常量在 import 时定死）
_TMP = tempfile.mkdtemp(prefix="qqbot_extwsui_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_services as S  # noqa: E402
import qq_admin_ui as U  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

PROD_PORTS = {3001, 3002, 39763, 39764, 39765}
PROD_DIRS = (r"C:\Users\HP\.zcode-qq-bot", r"D:\ZCode\qq-bot-local")

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)[:260]) if (extra and not cond) else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)
    return cond


def guarded(caseid, fn):
    """单个用例抛异常记一条 FAIL，不拖垮整套（旧代码没有新函数名时走这里）。"""
    try:
        fn()
    except Exception as e:
        chk("%s-error 用例执行抛异常" % caseid, False, repr(e)[:200])


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    assert p not in PROD_PORTS, "现取端口撞上生产端口 %d" % p
    return p


def set_main():
    """把 qq_common 的数据根指回主隔离目录。"""
    C.DATA_DIR = _TMP
    C.DATA_ROOT = pathlib.Path(_TMP)


def fresh(name):
    """再开一个子隔离目录并指过去（每个用例一套独立配置与 ws_token）。"""
    d = os.path.join(_TMP, name)
    os.makedirs(d, exist_ok=True)
    C.DATA_DIR = d
    C.DATA_ROOT = pathlib.Path(d)
    return d


def base_cfg(dp=None, ap_=None, up=None, ws=None, **extra):
    cfg = {"daemon_port": dp if dp is not None else free_port(),
           "agent_admin_port": ap_ if ap_ is not None else free_port(),
           "ui_port": up if up is not None else free_port(),
           "napcat_ws_port": ws if ws is not None else free_port()}
    for k, v in cfg.items():
        assert v not in PROD_PORTS, "%s 撞上生产端口" % k
    cfg.update(extra)
    return cfg


def ui_call(method, path, bodyq=None, headers=None):
    """进程内直调 UiHandler（照 _smoke_external_ws.py 的写法），不打桩的回调
    全穿透。"""
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    data = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    hh = {"Content-Length": str(len(data))}
    if headers:
        hh.update(headers)
    h.headers = hh
    h.rfile = io.BytesIO(data)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


def ws_token_path():
    return pathlib.Path(C.DATA_DIR) / "ws_token"


def read_ws_token():
    try:
        return ws_token_path().read_text(encoding="utf-8")
    except OSError:
        return None


def disk_cfg():
    """读磁盘上的 app_config.json（save/load 都走 import 时定死的
    APP_CONFIG_PATH＝隔离根目录，fresh() 子目录只影响 C.DATA_ROOT 的令牌等）"""
    try:
        return json.loads(pathlib.Path(C.APP_CONFIG_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ---------------- 硬性前置：启停函数一律打桩 ----------------

class StopRec:
    """power_off / power_on 打桩成记录器：只记录，绝不碰任何进程。"""
    def __init__(self, label):
        self.label = label
        self.calls = []

    def __call__(self, *a, **k):
        self.calls.append((a, k))
        return []

    def clear(self):
        self.calls = []


class NoCall:
    """ensure_* / start_* / stop_* / _spawn 打桩：记录后直接抛 OSError，
    谁真的走到它谁就把用例弄红——一个真进程都不许拉。"""
    def __init__(self, label):
        self.label = label
        self.calls = []

    def __call__(self, *a, **k):
        self.calls.append((a, k))
        raise OSError("冒烟桩：禁止真实调用 %s（不是真进程）" % self.label)


_POWEROFF = StopRec("power_off")
_POWERON = StopRec("power_on")
_STUBBED = {}


def install_stubs():
    old = {}
    for name, rec in (("power_off", _POWEROFF), ("power_on", _POWERON),
                      ("ensure_daemon", NoCall("ensure_daemon")),
                      ("ensure_agent", NoCall("ensure_agent")),
                      ("ensure_ui", NoCall("ensure_ui")),
                      ("_spawn", NoCall("_spawn")),
                      ("stop_napcat", NoCall("stop_napcat")),
                      ("stop_llonebot", NoCall("stop_llonebot")),
                      ("start_napcat", NoCall("start_napcat")),
                      ("start_llonebot", NoCall("start_llonebot"))):
        old[name] = getattr(S, name, None)
        setattr(S, name, rec)
        _STUBBED[name] = rec
    return old


def restore_stubs(old):
    for name, fn in old.items():
        if fn is None:
            try:
                delattr(S, name)
            except AttributeError:
                pass
        else:
            setattr(S, name, fn)


def run_node(js_path, input_path, timeout=180):
    return subprocess.run(["node", str(js_path), str(input_path)],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


# ---------------- U1：/api/backends 的三个新键 ----------------

def case_u1():
    set_main()
    p = pathlib.Path(_TMP) / "u1_app_config.json"
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9000/ws?access_token=sekret",
                               onebot_media_mode="base64"))
    r = ui_call("do_GET", "/api/backends")
    ok = bool(r) and r[0][0] == 200 and isinstance(r[0][1], dict)
    chk("U1-get 200 且是 dict", ok, repr(r)[:200])
    if not ok:
        return
    b = r[0][1]
    old_keys = {"ok", "current", "backends", "llonebot_installed", "llonebot_dir",
                "llonebot_webui", "qq_version", "qq_locked", "napcat_installed",
                "version_lock_cfg"}
    # WP-29：/api/backends 在 WP-26b 三键之外再多回一个 external_preset
    # （连接预设）——本条只随新键更新，其余键一个不动
    chk("U1-keys 现有键一个不动、恰好多出四个新键",
        old_keys <= set(b) and set(b) - old_keys == {"external_url",
                                                     "external_token_set",
                                                     "external_media_mode",
                                                     "external_preset"},
        repr(sorted(set(b) - old_keys)))
    chk("U1-exturl external_url 去掉了查询串",
        b.get("external_url") == "ws://203.0.113.7:9000/ws", repr(b.get("external_url")))
    chk("U1-tokenset 没有 ws_token 文件时报未设置", b.get("external_token_set") is False,
        repr(b.get("external_token_set")))
    chk("U1-media 富媒体方式原样返回", b.get("external_media_mode") == "base64",
        repr(b.get("external_media_mode")))
    chk("U1-current napcat 后端下 current 不变", b.get("current") == "napcat",
        repr(b.get("current")))
    chk("U1-nosecret 应答里没有查询串里的令牌", "sekret" not in json.dumps(b), "")
    # 空地址＝空串
    set_main()
    C.save_app_config(base_cfg(protocol_backend="napcat", onebot_ws_url=""))
    b2 = ui_call("do_GET", "/api/backends")[0][1]
    chk("U1-emptyurl 空地址就是空串", b2.get("external_url") == "",
        repr(b2.get("external_url")))
    # external_ws 当前
    set_main()
    C.save_app_config(base_cfg(protocol_backend="external_ws",
                               onebot_ws_url="ws://192.0.2.9:9200"))
    b3 = ui_call("do_GET", "/api/backends")[0][1]
    chk("U1-extcurrent external_ws 后端下 current 正确", b3.get("current") == "external_ws",
        repr(b3.get("current")))
    chk("U1-registry 注册表里有 external_ws 条目",
        "external_ws" in (b.get("backends") or {}), "")
    # 令牌文件内容不是合法 UTF-8（手工改坏）：照常应答、当作未设置、应答里不带
    # 文件的原始字节（独立审查 R2）
    bad = pathlib.Path(C.DATA_DIR) / "ws_token"
    bad.write_bytes(b"\xff\xfe\x00bad-u1")
    r, txt = None, ""
    try:
        r = ui_call("do_GET", "/api/backends")
        txt = json.dumps(r, ensure_ascii=True)
    except Exception as e:
        r, txt = None, repr(e)
    finally:
        bad.unlink()
    chk("U1-badtok 令牌文件不是合法 UTF-8 时照常应答、当作未设置、不回原始字节",
        bool(r) and r[0][0] == 200 and r[0][1].get("external_token_set") is False
        and "bad-u1" not in txt, txt[:240])


# ---------------- U2：/api/external-ws-save 三项合法 ----------------

def case_u2():
    d = fresh("u2")
    C.save_app_config(base_cfg(protocol_backend="external_ws",
                               onebot_ws_url="ws://10.0.0.1:1",
                               onebot_media_mode="auto"))
    url = "ws://203.0.113.7:9000/ws?access_token=sekret"
    r = ui_call("do_POST", "/api/external-ws-save",
                {"url": "  " + url + "  ", "token": "tok vis-123",
                 "media_mode": "base64"})
    ok = bool(r) and r[0][0] == 200 and r[0][1].get("ok") is True
    chk("U2-ok 200 ok", ok, repr(r)[:240])
    if not ok:
        return
    b = r[0][1]
    chk("U2-tokenset token_set 为真", b.get("token_set") is True, repr(b))
    chk("U2-url 应答 url 去掉查询串", b.get("url") == "ws://203.0.113.7:9000/ws",
        repr(b.get("url")))
    cfg = disk_cfg()
    chk("U2-disk-url 磁盘配置存的是去空白后的原地址（含查询串）",
        cfg.get("onebot_ws_url") == url, repr(cfg.get("onebot_ws_url")))
    chk("U2-disk-media 富媒体方式落盘", cfg.get("onebot_media_mode") == "base64",
        repr(cfg.get("onebot_media_mode")))
    tok = read_ws_token()
    chk("U2-tokenfile ws_token 文件内容与输入相同", tok == "tok vis-123", repr(tok))
    whole = json.dumps(r)
    chk("U2-nosecret 应答里没有令牌也没有查询串令牌",
        "tok vis-123" not in whole and "sekret" not in whole, "")
    chk("U2-dir 落盘都在临时目录内", str(pathlib.Path(d).resolve())
        in str(ws_token_path().resolve()), str(ws_token_path()))


# ---------------- U3：/api/external-ws-save 的拒绝与不动 ----------------

def case_u3():
    # a) 地址不合规
    d = fresh("u3a")
    C.save_app_config(base_cfg(protocol_backend="external_ws",
                               onebot_ws_url="ws://10.0.0.1:1",
                               onebot_media_mode="auto"))
    ws_token_path().write_text("keep-a", encoding="utf-8")
    r = ui_call("do_POST", "/api/external-ws-save",
                {"url": "ws://user:pass@h:1", "media_mode": "file"})
    chk("U3-badurl-ok 拒绝且带文案",
        bool(r) and r[0][1].get("ok") is False and bool(r[0][1].get("error")),
        repr(r)[:240])
    cfg = disk_cfg()
    chk("U3-badurl-nosave 地址、富媒体、令牌都没动",
        cfg.get("onebot_ws_url") == "ws://10.0.0.1:1"
        and cfg.get("onebot_media_mode") == "auto"
        and read_ws_token() == "keep-a", repr(cfg))

    # b) 富媒体方式非法
    d = fresh("u3b")
    C.save_app_config(base_cfg(protocol_backend="external_ws",
                               onebot_ws_url="ws://10.0.0.1:2",
                               onebot_media_mode="auto"))
    r = ui_call("do_POST", "/api/external-ws-save",
                {"url": "ws://203.0.113.7:9000", "media_mode": "weird"})
    chk("U3-media-ok 报那句文案",
        bool(r) and r[0][1].get("ok") is False
        and r[0][1].get("error") == "富媒体方式只能是 自动 / 内嵌 / 文件路径",
        repr(r)[:240])
    cfg = disk_cfg()
    chk("U3-media-nosave 三项都没存",
        cfg.get("onebot_ws_url") == "ws://10.0.0.1:2"
        and cfg.get("onebot_media_mode") == "auto", repr(cfg))

    # c) 后端不是 external_ws 时带令牌：三项都没存
    d = fresh("u3c")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://10.0.0.1:3",
                               onebot_media_mode="file"))
    ws_token_path().write_text("keep-c", encoding="utf-8")
    r = ui_call("do_POST", "/api/external-ws-save",
                {"url": "ws://203.0.113.7:9000", "token": "tk1",
                 "media_mode": "base64"})
    chk("U3-naptok-ok 报「先切换到外部 OneBot 再填访问令牌」",
        bool(r) and r[0][1].get("ok") is False
        and r[0][1].get("error") == "先切换到外部 OneBot 再填访问令牌",
        repr(r)[:240])
    cfg = disk_cfg()
    chk("U3-naptok-nosave 地址与富媒体方式都没存、令牌没写",
        cfg.get("onebot_ws_url") == "ws://10.0.0.1:3"
        and cfg.get("onebot_media_mode") == "file"
        and read_ws_token() == "keep-c", repr(cfg))

    # d) 令牌含非可见 ASCII
    d = fresh("u3d")
    C.save_app_config(base_cfg(protocol_backend="external_ws",
                               onebot_ws_url="ws://10.0.0.1:4",
                               onebot_media_mode="auto"))
    ws_token_path().write_text("keep-d", encoding="utf-8")
    r = ui_call("do_POST", "/api/external-ws-save",
                {"url": "ws://203.0.113.7:9000", "token": "tok\u00e9x",
                 "media_mode": "base64"})
    chk("U3-ascii-ok 非 ASCII 令牌被拒",
        bool(r) and r[0][1].get("ok") is False and bool(r[0][1].get("error")),
        repr(r)[:240])
    cfg = disk_cfg()
    chk("U3-ascii-nosave 三项都没存",
        cfg.get("onebot_ws_url") == "ws://10.0.0.1:4"
        and read_ws_token() == "keep-d", repr(cfg))

    # e) 请求体没有 token 键 / token 是空串：不动令牌
    d = fresh("u3e")
    C.save_app_config(base_cfg(protocol_backend="external_ws",
                               onebot_ws_url="ws://10.0.0.1:5",
                               onebot_media_mode="auto"))
    ws_token_path().write_text("keep-e", encoding="utf-8")
    r1 = ui_call("do_POST", "/api/external-ws-save",
                 {"url": "ws://203.0.113.7:9001", "media_mode": "file"})
    t1 = read_ws_token()
    cfg1 = disk_cfg()
    r2 = ui_call("do_POST", "/api/external-ws-save",
                 {"url": "ws://203.0.113.7:9002", "token": ""})
    t2 = read_ws_token()
    chk("U3-notok-keep 没有 token 键时令牌原样、其余照存",
        bool(r1) and r1[0][1].get("ok") is True and t1 == "keep-e"
        and cfg1.get("onebot_ws_url") == "ws://203.0.113.7:9001",
        (t1, repr(cfg1.get("onebot_ws_url"))))
    chk("U3-emptytok-keep 空串令牌＝没填，令牌原样",
        bool(r2) and r2[0][1].get("ok") is True and t2 == "keep-e"
        and r2[0][1].get("token_set") is True, repr(r2)[:200])


# ---------------- U4：/api/onebot-test（真假 WS 服务端） ----------------

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_U4_SERVERS = []


def accept_of(key):
    return base64.b64encode(
        hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")


class FakeWS:
    """一次性假 WS 服务端（照 _smoke_ws_hardening.py 的 FakeWS 收窄）：读完
    握手请求头，按 mode 回 101 或 401；expect_token 给了就校验 Authorization，
    不对回 401。记下收到的请求头供断言用。"""
    def __init__(self, mode="ok", expect_token=None):
        self.mode = mode
        self.expect_token = expect_token
        self.got_head = b""
        self.done = threading.Event()
        self.port = None
        self.lsrv = None
        self.conn = None
        self.thread = None
        _U4_SERVERS.append(self)

    def start(self):
        self.lsrv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.lsrv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.lsrv.bind(("127.0.0.1", 0))
        self.lsrv.listen(1)
        self.port = self.lsrv.getsockname()[1]
        assert self.port not in PROD_PORTS
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _authz(self):
        head = self.got_head.decode("latin-1")
        for line in head.split("\r\n"):
            if line.lower().startswith("authorization:"):
                return line.split(":", 1)[1].strip()
        return ""

    def _run(self):
        try:
            self.lsrv.settimeout(10)
            conn, _ = self.lsrv.accept()
        except OSError:
            self.done.set()
            return
        self.conn = conn
        conn.settimeout(0.2)
        try:
            req = b""
            while b"\r\n\r\n" not in req:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                req += chunk
            self.got_head = req.split(b"\r\n\r\n", 1)[0]
            bad = self.mode == "status_401" or (
                self.expect_token is not None
                and self._authz() != "Bearer " + self.expect_token)
            if bad:
                conn.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
            else:
                key = ""
                for line in self.got_head.decode("latin-1").split("\r\n"):
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                conn.sendall(("HTTP/1.1 101 Switching Protocols\r\n"
                              "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                              "Sec-WebSocket-Accept: %s\r\n\r\n"
                              % accept_of(key)).encode("ascii"))
            buf = b""
            while not self.done.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
        except OSError:
            pass
        finally:
            self.done.set()
            for s in (self.conn, self.lsrv):
                try:
                    if s:
                        s.close()
                except OSError:
                    pass

    def stop(self):
        self.done.set()
        for s in (self.conn, self.lsrv):
            try:
                if s:
                    s.close()
                if s is self.lsrv:
                    self.lsrv = None
            except OSError:
                pass
        if self.thread:
            self.thread.join(2)


def case_u4():
    fresh("u4")
    # a) 握手成功（带一个真令牌：成功应答里不得出现它）
    srv = FakeWS()
    srv.start()
    try:
        r = ui_call("do_POST", "/api/onebot-test",
                    {"url": "ws://127.0.0.1:%d" % srv.port, "token": "tk-a"})
        chk("U4-ok 握手成功回 ok",
            bool(r) and r[0][0] == 200 and r[0][1].get("ok") is True, repr(r)[:240])
        chk("U4-ok-notok 成功应答里没有令牌",
            bool(r) and "tk-a" not in json.dumps(r[0][1]), json.dumps(r[0][1]))
    finally:
        srv.stop()

    # b) 401：error_kind=authentication 与对应短语
    srv = FakeWS(mode="status_401")
    srv.start()
    try:
        r = ui_call("do_POST", "/api/onebot-test",
                    {"url": "ws://127.0.0.1:%d" % srv.port, "token": "tk-b"})
        b = r[0][1] if r else {}
        chk("U4-401-kind 分类是 authentication",
            b.get("ok") is False and b.get("error_kind") == "authentication",
            repr(b))
        chk("U4-401-phrase 原因是 WP-26a 的那句",
            b.get("error") == "协议端拒绝了连接（令牌不一致）", repr(b.get("error")))
        chk("U4-401-notok 应答里没有令牌", "tk-b" not in json.dumps(b), json.dumps(b))
    finally:
        srv.stop()

    # c) 端口不通：refused
    port = free_port()
    r = ui_call("do_POST", "/api/onebot-test",
                {"url": "ws://127.0.0.1:%d" % port, "token": ""})
    b = r[0][1] if r else {}
    chk("U4-refused-kind 分类是 refused",
        b.get("ok") is False and b.get("error_kind") == "refused", repr(b))
    chk("U4-refused-phrase 原因是「协议端没有在运行」",
        b.get("error") == "协议端没有在运行", repr(b.get("error")))

    # d) 地址不合规：config（不起任何连接）
    r = ui_call("do_POST", "/api/onebot-test",
                {"url": "http://127.0.0.1:1", "token": ""})
    b = r[0][1] if r else {}
    chk("U4-config-kind 分类是 config 且带文案",
        b.get("ok") is False and b.get("error_kind") == "config"
        and bool(b.get("error")), repr(b))

    # e) 令牌核对：假服务端收到的 Authorization 就是我们给的令牌；
    #    令牌不匹配时服务端回 401；应答里没有令牌
    srv = FakeWS(expect_token="srv-tok")
    srv.start()
    try:
        r = ui_call("do_POST", "/api/onebot-test",
                    {"url": "ws://127.0.0.1:%d" % srv.port, "token": "srv-tok"})
        chk("U4-tokheader 服务端收到的请求头带我们给的令牌",
            bool(r) and r[0][1].get("ok") is True
            and srv.got_head and b"Authorization: Bearer srv-tok" in srv.got_head,
            repr(srv.got_head[:200]))
        chk("U4-tokheader-ok 应答 ok", bool(r) and r[0][1].get("ok") is True,
            repr(r)[:160])
    finally:
        srv.stop()
    srv = FakeWS(expect_token="srv-tok")
    srv.start()
    try:
        r = ui_call("do_POST", "/api/onebot-test",
                    {"url": "ws://127.0.0.1:%d" % srv.port, "token": "wrong-tk"})
        b = r[0][1] if r else {}
        chk("U4-wrong-401 令牌错被服务端拒成 authentication",
            b.get("ok") is False and b.get("error_kind") == "authentication", repr(b))
        chk("U4-wrong-sent 服务端收到的确实是我们发的那串（错的）令牌",
            b"Authorization: Bearer wrong-tk" in srv.got_head,
            repr(srv.got_head[:200]))
        chk("U4-wrong-reply-notok 应答里没有令牌",
            "wrong-tk" not in json.dumps(b) and "srv-tok" not in json.dumps(b),
            json.dumps(b))
    finally:
        srv.stop()


# ---------------- U5：/api/ws-reconnect ----------------

def case_u5():
    d = fresh("u5")
    cfg = base_cfg(protocol_backend="external_ws",
                   onebot_ws_url="ws://203.0.113.7:9000")
    C.save_app_config(cfg)
    # 路由读的是模块 import 时定死的 TOKEN_PATH（隔离根目录下的 token 文件）
    pathlib.Path(U.TOKEN_PATH).write_text("ctl-tok-5", encoding="utf-8")
    seen = []
    orig_proxy = U.proxy_post
    U.proxy_post = lambda host, port, path, body, token="", timeout=30: (
        seen.append((host, port, path, body, token)),
        {"ok": True, "was_connected": False})[1]
    try:
        r = ui_call("do_POST", "/api/ws-reconnect", {})
    finally:
        U.proxy_post = orig_proxy
    chk("U5-ok daemon 在线（桩）→ ok",
        bool(r) and r[0][0] == 200 and r[0][1].get("ok") is True, repr(r)[:200])
    chk("U5-fwd 转发到了 daemon 的 /ws-reconnect（端口与控制令牌都对）",
        len(seen) == 1 and seen[0][2] == "/ws-reconnect"
        and seen[0][1] == int(cfg["daemon_port"])
        and seen[0][4] == "ctl-tok-5", repr(seen))
    U.proxy_post = lambda *a, **k: {"ok": False, "error": "x"}
    try:
        r = ui_call("do_POST", "/api/ws-reconnect", {})
    finally:
        U.proxy_post = orig_proxy
    chk("U5-offline daemon 不在线回那句文案",
        bool(r) and r[0][1].get("ok") is False
        and r[0][1].get("error") == "消息管道没有在运行", repr(r)[:200])


# ---------------- U6：/api/backend-switch 切 external_ws ----------------

def case_u6():
    # a) 地址不合规：不停任何组件、配置不动
    d = fresh("u6a")
    C.save_app_config(base_cfg(protocol_backend="napcat", onebot_ws_url=""))
    _POWEROFF.clear()
    _POWERON.clear()
    r = ui_call("do_POST", "/api/backend-switch", {"backend": "external_ws"})
    chk("U6-badaddr-ok 拒绝且是那句文案",
        bool(r) and r[0][1].get("ok") is False
        and r[0][1].get("error") == "先在「外部 OneBot 设置」里填好地址",
        repr(r)[:240])
    chk("U6-badaddr-nostop 没有调 power_off / power_on",
        len(_POWEROFF.calls) == 0 and len(_POWERON.calls) == 0,
        "%d/%d" % (len(_POWEROFF.calls), len(_POWERON.calls)))
    chk("U6-badaddr-cfg 配置没改", disk_cfg().get("protocol_backend") == "napcat",
        repr(disk_cfg().get("protocol_backend")))
    # 地址写得不合规（非空）同样拒绝
    C.save_app_config({"onebot_ws_url": "http://x"})
    r = ui_call("do_POST", "/api/backend-switch", {"backend": "external_ws"})
    chk("U6-badaddr2-ok 非空但不合规的地址同样拒绝",
        bool(r) and r[0][1].get("ok") is False
        and len(_POWEROFF.calls) == 0, repr(r)[:160])

    # b) 地址合规 + ws_token：power_off → 保存配置 → 写令牌 → power_on
    d = fresh("u6b")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9000"))
    _POWEROFF.clear()
    _POWERON.clear()
    events = []
    orig_save = C.save_app_config
    orig_wtok = S.write_token_file

    def rec_save(c):
        orig_save(c)
        events.append("save")

    def rec_wtok(name, value):
        orig_wtok(name, value)
        events.append("token")

    C.save_app_config = rec_save
    S.write_token_file = rec_wtok
    try:
        r = ui_call("do_POST", "/api/backend-switch",
                    {"backend": "external_ws", "ws_token": " tk-sw-1 "})
    finally:
        C.save_app_config = orig_save
        S.write_token_file = orig_wtok
    chk("U6-ok 切换成功", bool(r) and r[0][1].get("ok") is True, repr(r)[:200])
    chk("U6-order 调用次序 power_off → 保存配置 → 写令牌 → power_on",
        events == ["save", "token"]
        and len(_POWEROFF.calls) == 1 and len(_POWERON.calls) == 1,
        repr(events))
    chk("U6-switched 磁盘 protocol_backend 已切",
        disk_cfg().get("protocol_backend") == "external_ws",
        repr(disk_cfg().get("protocol_backend")))
    chk("U6-tokenfile ws_token 文件写入的是去空白后的令牌",
        read_ws_token() == "tk-sw-1", repr(read_ws_token()))

    # c) 不带 ws_token：不动令牌
    d = fresh("u6c")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9001"))
    ws_token_path().write_text("keep-u6c", encoding="utf-8")
    _POWEROFF.clear()
    _POWERON.clear()
    r = ui_call("do_POST", "/api/backend-switch", {"backend": "external_ws"})
    chk("U6-notok-ok 不带 ws_token 也照常切",
        bool(r) and r[0][1].get("ok") is True, repr(r)[:160])
    chk("U6-notok-keep 令牌文件原样",
        read_ws_token() == "keep-u6c", repr(read_ws_token()))
    chk("U6-notok-order 次序不变（没有写令牌一步）",
        len(_POWEROFF.calls) == 1 and len(_POWERON.calls) == 1,
        repr((len(_POWEROFF.calls), len(_POWERON.calls))))

    # d) ws_token 含非可见 ASCII：在停组件之前拒绝
    d = fresh("u6d")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9002"))
    _POWEROFF.clear()
    _POWERON.clear()
    r = ui_call("do_POST", "/api/backend-switch",
                {"backend": "external_ws", "ws_token": "bad\u00e9tok"})
    chk("U6-badtok-ok 字符校验不过就拒绝",
        bool(r) and r[0][0] == 400 and r[0][1].get("ok") is False, repr(r)[:200])
    chk("U6-badtok-nostop 拒绝发生在停组件之前",
        len(_POWEROFF.calls) == 0 and len(_POWERON.calls) == 0
        and disk_cfg().get("protocol_backend") == "napcat",
        repr((len(_POWEROFF.calls), disk_cfg().get("protocol_backend"))))
    chk("U6-nospawn 全程没碰 _spawn",
        len(_STUBBED["_spawn"].calls) == 0, "")

    # e)（主会话补）请求体带 url / media_mode——页面上「填了地址、还没点保存就
    # 点切换」是常见走法：带了就以请求里的为准，切换时一并存下
    d = fresh("u6e")
    C.save_app_config(base_cfg(protocol_backend="napcat", onebot_ws_url=""))
    _POWEROFF.clear()
    _POWERON.clear()
    r = ui_call("do_POST", "/api/backend-switch",
                {"backend": "external_ws", "url": "ws://192.0.2.9:9300/ws",
                 "media_mode": "base64"})
    chk("U6-bodyurl-ok 配置里没地址、请求体带了合规地址：照常切",
        bool(r) and r[0][1].get("ok") is True and len(_POWEROFF.calls) == 1,
        repr(r)[:200])
    c = disk_cfg()
    chk("U6-bodyurl-saved 请求体里的地址与富媒体方式随切换一起存下",
        c.get("protocol_backend") == "external_ws"
        and c.get("onebot_ws_url") == "ws://192.0.2.9:9300/ws"
        and c.get("onebot_media_mode") == "base64",
        repr((c.get("protocol_backend"), c.get("onebot_media_mode"))))
    # f) 请求体带了不合规的地址：以请求体为准，停组件之前拒绝，配置不动
    d = fresh("u6f")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9003"))
    _POWEROFF.clear()
    _POWERON.clear()
    r = ui_call("do_POST", "/api/backend-switch",
                {"backend": "external_ws", "url": "ws://user:pw@h:1"})
    chk("U6-bodyurl-bad 请求体里的地址不合规：拒绝、不停组件、配置不动",
        bool(r) and r[0][1].get("ok") is False and len(_POWEROFF.calls) == 0
        and disk_cfg().get("protocol_backend") == "napcat"
        and disk_cfg().get("onebot_ws_url") == "ws://203.0.113.7:9003",
        repr(r)[:200])
    r = ui_call("do_POST", "/api/backend-switch",
                {"backend": "external_ws", "media_mode": "wat"})
    chk("U6-bodymm-bad 请求体里的富媒体方式非法：停组件之前拒绝",
        bool(r) and r[0][0] == 400 and len(_POWEROFF.calls) == 0, repr(r)[:200])
    # g) 不带这两个键时与原来相同（配置里的地址原样保留）
    d = fresh("u6g")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9004"))
    _POWEROFF.clear()
    _POWERON.clear()
    r = ui_call("do_POST", "/api/backend-switch", {"backend": "external_ws"})
    chk("U6-nobody 不带 url / media_mode 时与原来相同",
        bool(r) and r[0][1].get("ok") is True and len(_POWEROFF.calls) == 1
        and disk_cfg().get("onebot_ws_url") == "ws://203.0.113.7:9004",
        repr(r)[:200])

    # h)（主会话补，独立审查 W1）令牌没写成：不让整机停在「已停」——照常按新
    # 框架启动，应答回 ok 并带上失败原因（不是 500）
    d = fresh("u6h")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9005"))
    _POWEROFF.clear()
    _POWERON.clear()
    orig_wtok = S.write_token_file

    def bad_wtok(name, value):
        raise OSError("disk full（冒烟桩）")

    S.write_token_file = bad_wtok
    try:
        r = ui_call("do_POST", "/api/backend-switch",
                    {"backend": "external_ws", "ws_token": "tk-u6h"})
    except Exception as e:
        # 实现没接住异常时这里会走到：记成这一条断言的红，而不是整组用例的异常
        r = [(500, {"ok": False, "error": repr(e)})]
    finally:
        S.write_token_file = orig_wtok
    chk("U6-tokerr 令牌没写成时仍照常启动、应答回 ok 且带失败原因",
        bool(r) and r[0][0] == 200 and r[0][1].get("ok") is True
        and r[0][1].get("token_error") == "访问令牌写入失败（数据目录不可写？）"
        and len(_POWERON.calls) == 1
        and disk_cfg().get("protocol_backend") == "external_ws", repr(r)[:240])


# ---------------- U7：切到 llonebot / napcat 与改动前相同 ----------------

def case_u7():
    # a) llonebot 未安装：与现在完全相同的 200 ok:false，不停组件
    d = fresh("u7a")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9000"))
    _POWEROFF.clear()
    _POWERON.clear()
    orig_inst = S.llonebot_installed
    S.llonebot_installed = lambda cfg: False
    try:
        r = ui_call("do_POST", "/api/backend-switch", {"backend": "llonebot"})
    finally:
        S.llonebot_installed = orig_inst
    chk("U7-llob-noinst 未安装照旧拒绝、不停组件",
        bool(r) and r[0][1].get("ok") is False
        and r[0][1].get("error") == "LLOneBot 未安装：先在下方安装"
        and len(_POWEROFF.calls) == 0, repr(r)[:240])

    # b) llonebot 已安装：次序 power_off → 保存配置 → power_on；
    #    body 带 ws_token 也不写令牌文件
    d = fresh("u7b")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9000"))
    ws_token_path().write_text("keep-u7b", encoding="utf-8")
    _POWEROFF.clear()
    _POWERON.clear()
    events = []
    orig_save = C.save_app_config
    orig_wtok = S.write_token_file
    orig_inst = S.llonebot_installed

    def rec_save(c):
        orig_save(c)
        events.append("save")

    def rec_wtok(name, value):
        orig_wtok(name, value)
        events.append("token")

    S.llonebot_installed = lambda cfg: True
    C.save_app_config = rec_save
    S.write_token_file = rec_wtok
    try:
        r = ui_call("do_POST", "/api/backend-switch",
                    {"backend": "llonebot", "ws_token": "should-be-ignored"})
    finally:
        C.save_app_config = orig_save
        S.write_token_file = orig_wtok
        S.llonebot_installed = orig_inst
    chk("U7-llob-ok 切换成功", bool(r) and r[0][1].get("ok") is True, repr(r)[:160])
    chk("U7-llob-order 次序与改动前相同（power_off → 保存 → power_on，无写令牌）",
        events == ["save"] and len(_POWEROFF.calls) == 1 and len(_POWERON.calls) == 1,
        repr(events))
    chk("U7-llob-cfg 配置切成 llonebot",
        disk_cfg().get("protocol_backend") == "llonebot",
        repr(disk_cfg().get("protocol_backend")))
    chk("U7-llob-tokkeep body 里的 ws_token 被忽略、令牌文件原样",
        read_ws_token() == "keep-u7b", repr(read_ws_token()))

    # c) 切回 napcat：同样次序
    d = fresh("u7c")
    C.save_app_config(base_cfg(protocol_backend="external_ws",
                               onebot_ws_url="ws://203.0.113.7:9000"))
    _POWEROFF.clear()
    _POWERON.clear()
    events = []
    orig_save = C.save_app_config
    orig_wtok = S.write_token_file

    def rec_save2(c):
        orig_save(c)
        events.append("save")

    def rec_wtok2(name, value):
        orig_wtok(name, value)
        events.append("token")

    C.save_app_config = rec_save2
    S.write_token_file = rec_wtok2
    try:
        r = ui_call("do_POST", "/api/backend-switch", {"backend": "napcat"})
    finally:
        C.save_app_config = orig_save
        S.write_token_file = orig_wtok
    chk("U7-nap-ok 切换成功", bool(r) and r[0][1].get("ok") is True, repr(r)[:160])
    chk("U7-nap-order 次序不变",
        events == ["save"] and len(_POWEROFF.calls) == 1 and len(_POWERON.calls) == 1,
        repr(events))
    chk("U7-nap-cfg 配置切成 napcat",
        disk_cfg().get("protocol_backend") == "napcat",
        repr(disk_cfg().get("protocol_backend")))
    chk("U7-nap-include power_off 仍带 include_napcat=True",
        _POWEROFF.calls and _POWEROFF.calls[0][1].get("include_napcat") is True,
        repr(_POWEROFF.calls[:1]))


# ---------------- 页面脚本（node 沙箱） ----------------

SRC_PATH = pathlib.Path(SCRIPTS) / "qq_admin_ui.py"


def page_script():
    # WP-36：工作区那份是「外链标签」形态，经 _ui_page 取单文件形态再抠
    m = re.search(r"<script>(.*?)</script>",
                  _ui_page.ui_source(str(SCRIPTS)), re.S)
    if not m:
        raise SystemExit("页面脚本里找不到 <script> 块")
    return m.group(1)


def grab_line(script, pattern):
    m = re.search(pattern, script, re.M)
    if not m:
        raise SystemExit("页面脚本里找不到：%s" % pattern)
    return m.group(0)


def grab_block(script, start_pat, end_pat):
    a = re.search(start_pat, script, re.M)
    b = re.search(end_pat, script, re.M)
    if not a or not b or b.start() < a.start():
        raise SystemExit("区块定位失败：%s" % start_pat)
    return script[a.start():b.start()].rstrip() + "\n"


HARNESS = r"""
const input = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
const els = {};
const KNOWN = ['exturl','exttok','extmedia','exttokstate','extsavebtn',
  'nctoken','nchint','qcard','wzbot','wzowner','wzqqnt'];
let focusedId = null;
const log = { api: [], dlg: [], toasts: [] };
let FIX = {};
function mkEl(id){
  return { id: id, value: '', textContent: '', innerHTML: '', disabled: false,
    focusCalls: 0,
    focus: function(){ focusedId = id; this.focusCalls++; },
    setSelectionRange: function(){},
    classList: { add: function(){}, remove: function(){} } };
}
const view = { html: '',
  set innerHTML(v){ this.html = String(v);
    for (const id of KNOWN){
      if (this.html.indexOf('id="' + id + '"') >= 0){
        if (!els[id]) els[id] = mkEl(id);
      } else delete els[id]; } },
  get innerHTML(){ return this.html; } };
const sandbox = {
  TAB: 'status',
  UI_TOKEN: 'tk',
  window: {},
  localStorage: { setItem: function(){}, getItem: function(){ return null } },
  document: {
    getElementById: function(id){ return els[id] || null; },
    querySelector: function(){ return null; },
    querySelectorAll: function(){ return []; },
    addEventListener: function(){},
    get activeElement(){ return focusedId ? (els[focusedId] || null) : null; },
  },
  navigator: { clipboard: { writeText: function(){ return Promise.resolve(); } } },
  location: { search: '' },
  $: function(sel){ if (sel === '#view') return view;
    return (sel && sel.charAt(0) === '#') ? { textContent: '', style: {} } : null; },
  api: function(p, opts){
    log.api.push({ path: p, opts: opts ? JSON.parse(JSON.stringify(opts)) : null });
    return Promise.resolve(JSON.parse(JSON.stringify(FIX[p] || {}))); },
  pwApi: function(p, fb){ return sandbox.api(p).catch(function(){ return fb; }); },
  dlgConfirm: function(o){ log.dlg.push(o); return Promise.resolve(true); },
  toast: function(m, ok){ log.toasts.push(String(m)); },
  setInterval: function(){ return 0; },
  clearInterval: function(){},
  setTimeout: function(){ return 0; },
};
const names = Object.keys(sandbox);
const mod = new Function(...names, input.helpers + '\n' + input.code +
  '\nreturn { vBackend: typeof vBackend==="function"?vBackend:null,' +
  ' vStatus: typeof vStatus==="function"?vStatus:null,' +
  ' __beSwitch: typeof __beSwitch==="function"?__beSwitch:null,' +
  ' extSave: typeof extSave==="function"?extSave:null,' +
  ' extTest: typeof extTest==="function"?extTest:null,' +
  ' extUrlBad: typeof extUrlBad==="function"?extUrlBad:null,' +
  ' wsReconnect: typeof wsReconnect==="function"?wsReconnect:null };')(...Object.values(sandbox));
const out = {};
const EXT_BE = { ok: true, current: 'external_ws',
  backends: { napcat: { title: 'NapCat', status: 's', mechanism: 'm', pros: [], cons: [], capabilities: {} },
              llonebot: { title: 'LLOneBot', status: 's', mechanism: 'm', pros: [], cons: [], capabilities: {} },
              external_ws: { title: '外部 OneBot（通用）', status: 's', mechanism: '只连地址', pros: [], cons: [], capabilities: {} } },
  llonebot_installed: true, llonebot_dir: 'D:\\x', llonebot_webui: 'http://127.0.0.1:6099',
  qq_version: '9.9.9', qq_locked: true, napcat_installed: true, version_lock_cfg: true,
  external_url: 'ws://203.0.113.7:9000/ws', external_token_set: true,
  external_media_mode: 'base64' };
function baseFix(){
  return {
    '/api/daemon-status': { ok: true, ws_connected: true,
      login: { nickname: 'n', user_id: '1' }, stats: {} },
    '/api/agent-status': { ok: true, ready: true, current_model: 'm',
      processed: 1, errors: 0, paused: false },
    '/api/power/status': { running: false, steps: [], failed: false, final: '' },
    '/api/app-config': { bot_qq: '123', sched_pause_enabled: false },
    '/api/watchdog': { enabled: false, events: [] },
    '/api/app-info': {},
    '/api/qq-compat': { level: 'ok' },
    '/api/reply-config': {},
    '/api/keys': { keys: [{ id: 'k' }] },
    '/api/backends': Object.assign({}, EXT_BE, { current: 'napcat',
      external_url: '', external_token_set: false, external_media_mode: 'auto' }),
    '/api/agent-queues': { ok: false },
    '/api/napcat-login-info': { ok: true, token: 'nc-tok', webui_up: true, ws_ready: true },
  };
}
function resetLog(){ log.api.length = 0; log.dlg.length = 0; log.toasts.length = 0;
  for (const id of KNOWN){ if (els[id]) els[id].focusCalls = 0; } }
function snap(){ return { api: JSON.parse(JSON.stringify(log.api)),
  dlg: JSON.parse(JSON.stringify(log.dlg)), toasts: log.toasts.slice() }; }
async function renderBackend(fix){
  for (const k of Object.keys(els)) delete els[k];
  FIX = Object.assign(baseFix(), fix || {}); sandbox.TAB = 'backend';
  await mod.vBackend(); return view.html;
}
async function renderStatus(fix){
  for (const k of Object.keys(els)) delete els[k];
  FIX = Object.assign(baseFix(), fix || {}); sandbox.TAB = 'status';
  await mod.vStatus(); return view.html;
}
async function each(name, fn){
  try { out[name] = await fn(); }
  catch (e) { out[name] = { error: String(e && e.stack || e) }; }
}
(async () => {
  await each('be_napcat', async () => await renderBackend({}));
  await each('be_llob', async () => await renderBackend({
    '/api/backends': Object.assign({}, EXT_BE, { current: 'llonebot',
      external_url: '', external_token_set: false, external_media_mode: 'auto' }) }));
  await each('be_ext', async () => await renderBackend({
    '/api/backends': EXT_BE }));
  await each('sw_empty', async () => {
    await renderBackend({ '/api/backends': EXT_BE });
    els.exturl.value = '';
    resetLog();
    await mod.__beSwitch('external_ws');
    return Object.assign(snap(), { focus: els.exturl.focusCalls });
  });
  await each('sw_bad', async () => {
    await renderBackend({ '/api/backends': EXT_BE });
    els.exturl.value = 'http://x';
    resetLog();
    await mod.__beSwitch('external_ws');
    return Object.assign(snap(), { focus: els.exturl.focusCalls });
  });
  await each('sw_ok_notok', async () => {
    await renderBackend({ '/api/backends': EXT_BE });
    els.exturl.value = 'ws://203.0.113.7:9000';
    els.exttok.value = '';
    els.extmedia.value = 'file';
    resetLog();
    await mod.__beSwitch('external_ws');
    return snap();
  });
  await each('sw_ok_tok', async () => {
    await renderBackend({ '/api/backends': EXT_BE });
    els.exturl.value = 'ws://203.0.113.7:9000';
    els.exttok.value = 'tk-ui-1';
    resetLog();
    await mod.__beSwitch('external_ws');
    return snap();
  });
  await each('sw_ok_tokerr', async () => {
    await renderBackend({ '/api/backends': EXT_BE,
      '/api/backend-switch': { ok: true, token_error: '访问令牌写入失败（数据目录不可写？）' } });
    els.exturl.value = 'ws://203.0.113.7:9000';
    els.exttok.value = 'tk-ui-1';
    resetLog();
    await mod.__beSwitch('external_ws');
    return snap();
  });
  await each('save_flow', async () => {
    await renderBackend({ '/api/backends': EXT_BE,
      '/api/external-ws-save': { ok: true, token_set: true,
        url: 'ws://192.0.2.9:9200' } });
    els.exturl.value = 'ws://192.0.2.9:9200';
    els.exttok.value = ' tk2 ';
    els.extmedia.value = 'base64';
    resetLog();
    await mod.extSave();
    return snap();
  });
  await each('test_flow', async () => {
    await renderBackend({ '/api/backends': EXT_BE });
    els.exturl.value = 'ws://h:1';
    els.exttok.value = 'tk3';
    resetLog();
    await mod.extTest();
    return snap();
  });
  await each('st_napcat', async () => await renderStatus({}));
  await each('st_llob', async () => await renderStatus({
    '/api/backends': Object.assign({}, EXT_BE, { current: 'llonebot',
      external_url: '', external_token_set: false, external_media_mode: 'auto' }) }));
  await each('st_ext', async () => await renderStatus({
    '/api/backends': EXT_BE,
    '/api/daemon-status': { ok: true, ws_connected: false, ws_error: 'authentication',
      login: {}, stats: {} } }));
  await each('st_ext_ok', async () => await renderStatus({
    '/api/backends': EXT_BE,
    '/api/daemon-status': { ok: true, ws_connected: true, login: { nickname: 'n', user_id: '1' }, stats: {} } }));
  await each('st_boot', async () => await renderStatus({
    '/api/power/status': { running: false, failed: false, final: 'done',
      steps: [ { ts: 0, ok: true, component: 'external', message: '外部协议端已就绪' },
               { ts: 1, ok: true, component: 'daemon', message: '管道已启动' } ] } }));
  await each('reconnect_flow', async () => {
    await renderStatus({ '/api/backends': EXT_BE });
    resetLog();
    await mod.wsReconnect();
    return snap();
  });
  process.stdout.write(JSON.stringify(out));
})().catch(e => { process.stdout.write(JSON.stringify({ fatal: String(e && e.stack || e) })); });
"""


def run_page_child(timeout=240):
    """对当前被测 scripts 目录跑页面沙箱，回 (out dict, stderr)。"""
    work = pathlib.Path(_TMP) / ("uipage_%d" % int(time.time() * 1000))
    work.mkdir(parents=True, exist_ok=True)
    script = page_script()
    helpers = "\n".join(grab_line(script, p) for p in (
        r"^const TITLES=\{.*\};?$", r"^function esc\(s\)\{.*\}$",
        r"^function head\(sub\)\{.*\}$"))
    code = grab_block(script, r"^let _bootTimer=null;$",
                      r"^async function vPersonas\(\)\{")
    jf = work / "extwsui_harness.js"
    jf.write_text(HARNESS, encoding="utf-8")
    inp = work / "extwsui_input.json"
    inp.write_text(json.dumps({"helpers": helpers, "code": code},
                              ensure_ascii=False), encoding="utf-8")
    r = run_node(jf, inp, timeout=timeout)
    shutil.rmtree(str(work), ignore_errors=True)
    if r.returncode != 0:
        return {"fatal": (r.stderr or "")[:800]}, r.stderr or ""
    try:
        return json.loads(r.stdout), r.stderr or ""
    except ValueError:
        return {"fatal": ("no json: " + r.stdout[:300])}, r.stderr or ""


def insertion_diff(new, old):
    """假设 new 是在 old 里插入了一块：回 (是否纯插入, 插入块)。
    WP-29 起改用 difflib 的 opcodes 判定：只许 equal / insert（出现 replace
    或 delete 即不算纯插入）。原先的「首尾公共前后缀」近似算法在插入块尾部
    与插入点后原有文本同形时会后缀过匹配、把纯插入误判成非纯插入（新卡片的
    说明块后面紧跟着与从前相同的「地址」行）。被它喂的断言不变：新页面＝
    旧页面＋纯插入。"""
    sm = difflib.SequenceMatcher(None, old, new, autojunk=False)
    inserted = []
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if tag != "insert":
            return False, ""
        inserted.append(new[j1:j2])
    return True, "".join(inserted)


def case_u8_u10(pg):
    if pg.get("fatal"):
        chk("U8 页面沙箱能跑起来", False, str(pg["fatal"])[:500])
        return
    chk("U8 页面沙箱能跑起来", True)
    be_n = pg.get("be_napcat") or ""
    be_l = pg.get("be_llob") or ""
    be_e = pg.get("be_ext") or ""
    chk("U8-nap-card napcat 页里出现「外部 OneBot 设置」卡片",
        "外部 OneBot 设置" in be_n, "")
    chk("U8-llob-card llonebot 页里同样出现", "外部 OneBot 设置" in be_l, "")
    chk("U8-once 卡片恰好一张", be_n.count("外部 OneBot 设置") == 1
        and be_l.count("外部 OneBot 设置") == 1, "")
    chk("U8-place 在 LLOneBot 安装卡片之前",
        "外部 OneBot 设置" in be_n and "LLOneBot 安装" in be_n
        and be_n.index("外部 OneBot 设置") < be_n.index("LLOneBot 安装"), "")
    chk("U8-fields 地址/令牌/富媒体三个输入都在",
        'id="exturl"' in be_n and 'type="password"' in be_n
        and 'id="extmedia"' in be_n, "")
    chk("U8-static 三种后端下卡片都在（不靠基线的静态守卫）",
        "外部 OneBot 设置" in be_n and "外部 OneBot 设置" in be_l
        and "外部 OneBot 设置" in be_e, "")

    # U9：external_ws 当前
    chk("U9-badge 卡片带「当前使用」标记（框架卡与外部卡各一枚）",
        be_e.count("当前使用") == 2, str(be_e.count("当前使用")))
    chk("U9-url-init 地址初值来自 /api/backends 的 external_url",
        'value="ws://203.0.113.7:9000/ws"' in be_e, "")
    m_sel = re.search(r'id="extmedia"(.*?)</select>', be_e, re.S)
    opts = re.findall(r'<option value="([a-z0-9]+)"( selected)?>', m_sel.group(1)) if m_sel else []
    chk("U9-media-opts 下拉恰好三个选项 auto/base64/file",
        [o[0] for o in opts] == ["auto", "base64", "file"], repr(opts))
    chk("U9-media-sel 初值选中 external_media_mode",
        bool(opts) and opts[1][1] == " selected" and opts[0][1] == ""
        and opts[2][1] == "", repr(opts))
    chk("U9-tokstate 令牌状态显示「已设置」",
        'id="exttokstate"' in be_e and "已设置" in be_e, "")
    chk("U9-ph 占位文案齐",
        'placeholder="ws://主机:端口"' in be_e
        and 'placeholder="协议端没设令牌就留空"' in be_e, "")

    # U10：__beSwitch('external_ws')
    sw = pg.get("sw_empty") or {}
    api_paths = [c["path"] for c in (sw.get("api") or [])]
    chk("U10-empty 地址为空：不弹确认框、不发切换请求、焦点回地址框",
        len(sw.get("dlg") or []) == 0
        and "/api/backend-switch" not in api_paths
        and (sw.get("focus") or 0) >= 1, repr(sw)[:300])
    chk("U10-empty-toast 有「先在下方「外部 OneBot 设置」里填好地址」提示",
        any("先在下方「外部 OneBot 设置」里填好地址" in t for t in (sw.get("toasts") or [])),
        repr(sw.get("toasts")))
    sw = pg.get("sw_bad") or {}
    api_paths = [c["path"] for c in (sw.get("api") or [])]
    chk("U10-bad 地址不合规：同样不弹框、不发请求、焦点回地址框",
        len(sw.get("dlg") or []) == 0 and "/api/backend-switch" not in api_paths
        and (sw.get("focus") or 0) >= 1, repr(sw)[:300])
    sw = pg.get("sw_ok_notok") or {}
    posts = [c for c in (sw.get("api") or []) if c["path"] == "/api/backend-switch"]
    body = {}
    if posts and posts[0].get("opts") and posts[0]["opts"].get("body"):
        body = json.loads(posts[0]["opts"]["body"])
    chk("U10-ok-dlg 地址合规：弹危险色确认框",
        len(sw.get("dlg") or []) == 1 and (sw.get("dlg") or [{}])[0].get("danger") is True,
        repr(sw.get("dlg"))[:200])
    chk("U10-ok-body 请求体带 backend，令牌非空才带 ws_token（空时不带）",
        body.get("backend") == "external_ws" and "ws_token" not in body, repr(body))
    chk("U10-ok-body-url 输入框里的地址与富媒体方式随切换请求带上（可能还没点保存）",
        body.get("url") == "ws://203.0.113.7:9000" and body.get("media_mode") == "file",
        repr(body))
    sw = pg.get("sw_ok_tok") or {}
    posts = [c for c in (sw.get("api") or []) if c["path"] == "/api/backend-switch"]
    body = {}
    if posts and posts[0].get("opts") and posts[0]["opts"].get("body"):
        body = json.loads(posts[0]["opts"]["body"])
    chk("U10-tok-body 令牌非空时请求体带 ws_token",
        body.get("backend") == "external_ws" and body.get("ws_token") == "tk-ui-1",
        repr(body))
    sw = pg.get("sw_ok_tokerr") or {}
    chk("U10-tokerr-toast 切换成功但令牌没写成：照常提示已切换，并把失败原因单独提示",
        "访问令牌写入失败（数据目录不可写？）" in (sw.get("toasts") or [])
        and any(t.startswith("已切换到") for t in (sw.get("toasts") or [])),
        repr(sw.get("toasts")))

    # 保存 / 测试连接（页面侧的请求形状）
    sf = pg.get("save_flow") or {}
    posts = [c for c in (sf.get("api") or []) if c["path"] == "/api/external-ws-save"]
    body = {}
    if posts:
        body = json.loads((posts[0].get("opts") or {}).get("body") or "{}")
    chk("U10-save-body 保存把三个现值发出去（令牌去空白）",
        body.get("url") == "ws://192.0.2.9:9200" and body.get("token") == "tk2"
        and body.get("media_mode") == "base64", repr(body))
    chk("U10-save-reconn 已是 external_ws 且地址变了：补发 /api/ws-reconnect",
        "/api/ws-reconnect" in [c["path"] for c in (sf.get("api") or [])],
        repr([c["path"] for c in (sf.get("api") or [])]))
    chk("U10-save-toast toast「已保存」与「正在按新设置重新连接」",
        "已保存" in (sf.get("toasts") or [])
        and "正在按新设置重新连接" in (sf.get("toasts") or []),
        repr(sf.get("toasts")))
    tf = pg.get("test_flow") or {}
    posts = [c for c in (tf.get("api") or []) if c["path"] == "/api/onebot-test"]
    body = {}
    if posts:
        body = json.loads((posts[0].get("opts") or {}).get("body") or "{}")
    chk("U10-test-body 测试连接用输入框现值（没保存的也发）",
        body.get("url") == "ws://h:1" and body.get("token") == "tk3", repr(body))

    rf = pg.get("reconnect_flow") or {}
    chk("U10-reconn 重新连接按钮 POST /api/ws-reconnect",
        [c["path"] for c in (rf.get("api") or [])] == ["/api/ws-reconnect"],
        repr(rf.get("api")))


def case_u11(pg):
    st_n = pg.get("st_napcat") or ""
    st_e = pg.get("st_ext") or ""
    st_eo = pg.get("st_ext_ok") or ""
    st_b = pg.get("st_boot") or ""
    chk("U11-ext-nonc external 下不出现「NapCat 登录密钥」卡",
        "NapCat 登录密钥" not in st_e, "")
    chk("U11-ext-card 出现「外部协议端」卡与地址",
        ">外部协议端</div>" in st_e and "ws://203.0.113.7:9000/ws" in st_e, "")
    chk("U11-ext-reconn 出现「重新连接」按钮",
        "重新连接" in st_e and "wsReconnect()" in st_e, "")
    chk("U11-ext-reconnbtn 出现「重新连接」按钮",
        "重新连接" in st_e, "")
    chk("U11-ext-reason 断开时带 ws_error 原因句",
        "协议端拒绝了连接（令牌不一致）" in st_e and "断开" in st_e, "")
    chk("U11-ext-tok 令牌状态「已设置」", "已设置" in st_e, "")
    chk("U11-ext-ok 连上时显示「已连接」", "已连接" in st_eo, "")
    chk("U11-nap-has-nc napcat 下保留登录密钥卡",
        "NapCat 登录密钥（WebUI Token）" in st_n
        and 'id="nctoken"' in st_n, "")
    chk("U11-nap-noext napcat 下没有外部协议端卡",
        ">外部协议端</div>" not in st_n and "重新连接" not in st_n, "")
    chk("U11-boot external 的启动 note 显示成「外部协议端」且文案原样",
        "外部协议端" in st_b and "外部协议端已就绪" in st_b, "")
    chk("U11-boot-others 其它 component 的渲染不动",
        "NapCat" in st_b or "daemon" in st_b, "daemon" in st_b)


def case_u11_byte(pg_new, pg_old):
    if pg_old.get("fatal"):
        chk("U11-nap-byte 基线页面沙箱能跑", False, str(pg_old["fatal"])[:300])
        return
    st_new = pg_new.get("st_napcat") or ""
    st_old = pg_old.get("st_napcat") or ""
    chk("U11-nap-byte napcat 后端下状态页与旧代码逐字节相同",
        st_new == st_old,
        "len %d vs %d" % (len(st_new), len(st_old)))
    st_ln = pg_new.get("st_llob") or ""
    st_lo = pg_old.get("st_llob") or ""
    chk("U11-llob-byte llonebot 后端下状态页与旧代码逐字节相同",
        st_ln == st_lo,
        "len %d vs %d" % (len(st_ln), len(st_lo)))
    be_new = pg_new.get("be_napcat") or ""
    be_old = pg_old.get("be_napcat") or ""
    ok, mid = insertion_diff(be_new, be_old)
    # WP-29：外部卡片在基线里已存在，本单的页面差异只剩「连接预设」下拉与
    # 预设说明块两段插入——插入块标记随之更新（原 WP-26b 标记「外部 OneBot
    # 设置」已不在插入块里）
    chk("U8-nap-byte napcat 页相对旧页面只有连接预设片段的纯插入",
        ok and 'id="extpreset"' in mid and 'id="extpnote"' in mid,
        repr(mid)[:220])
    ok2, mid2 = insertion_diff(pg_new.get("be_llob") or "", pg_old.get("be_llob") or "")
    chk("U8-llob-byte llonebot 页相对旧页面只有连接预设片段的纯插入",
        ok2 and 'id="extpreset"' in mid2 and 'id="extpnote"' in mid2,
        repr(mid2)[:220])


def case_u12():
    script = page_script()
    work = pathlib.Path(_TMP) / "u12js"
    work.mkdir(parents=True, exist_ok=True)
    jf = work / "page_block.js"
    jf.write_text(script, encoding="utf-8")
    r = subprocess.run(["node", "--check", str(jf)], capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    shutil.rmtree(str(work), ignore_errors=True)
    chk("U12-jscheck 页面脚本整段过 node --check", r.returncode == 0,
        (r.stderr or "")[:400])


# ---------------- 收尾与跑器 ----------------

def cleanup():
    for srv in list(_U4_SERVERS):
        try:
            srv.stop()
        except Exception:
            pass
    try:
        import logging
        for lg in [logging.getLogger()] + list(
                logging.Logger.manager.loggerDict.values()):
            for h in list(getattr(lg, "handlers", []) or []):
                try:
                    h.close()
                except Exception:
                    pass
                try:
                    lg.removeHandler(h)
                except Exception:
                    pass
    except Exception:
        pass


def run_suite():
    print("# 被测 scripts：%s" % SCRIPTS)
    print("# 临时隔离目录：%s" % _TMP)
    # 硬性前置（在跑任何用例之前）：数据目录不在生产目录下
    dd = str(pathlib.Path(C.DATA_DIR).resolve())
    hit = [p for p in PROD_DIRS if dd.startswith(p)]
    chk("U0-iso-data 数据目录在临时目录且不在生产目录下",
        not hit and "qqbot_extwsui_iso_" in os.path.basename(_TMP.rstrip("\\/")) and
        dd.startswith(str(pathlib.Path(_TMP).resolve())),
        dd + (" 撞生产目录！" if hit else ""))
    if hit:
        print("FAIL 数据目录撞生产目录，立即中止：%s" % dd)
        return 2
    chk("U0-stubs 启停函数已全部打桩（power_off/power_on 记录、其余一碰就抛）",
        callable(_STUBBED.get("power_off")) and callable(_STUBBED.get("_spawn")), "")
    guarded("U1", case_u1)
    guarded("U2", case_u2)
    guarded("U3", case_u3)
    guarded("U4", case_u4)
    guarded("U5", case_u5)
    guarded("U6", case_u6)
    guarded("U7", case_u7)
    guarded("U12", case_u12)
    pg, pg_err = run_page_child()
    guarded("U8", lambda: case_u8_u10(pg))
    guarded("U11", lambda: case_u11(pg))
    return 0


def run_child(scripts_dir, timeout=900):
    """在子进程里对另一份 scripts 跑全套断言，回 (PASS 行数, FAIL 名单, stderr)。"""
    r = subprocess.run([sys.executable, os.path.abspath(__file__),
                        "--scripts", scripts_dir],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout,
                       env=os.environ.copy())
    passes, fails0 = 0, []
    for ln in (r.stdout or "").splitlines():
        if ln.startswith("PASS "):
            passes += 1
        elif ln.startswith("FAIL "):
            fails0.append(ln[5:])
    return passes, fails0, (r.stderr or "")


def byte_compare_with_base(base_dir):
    """基线只在页面沙箱上有意义：同一输入下跑两份页面，逐字节对照。
    Python 路由那部分的红绿由 run_child 的整套对照给出。"""
    pg_new, _ = run_page_child()
    pg_old = run_page_child_at(base_dir)
    guarded("U11B", lambda: case_u11_byte(pg_new, pg_old))


def run_page_child_at(scripts_dir, timeout=240):
    """在子进程里对指定 scripts 目录只跑页面沙箱（同一份 harness）。"""
    work = pathlib.Path(_TMP) / ("uipage_base_%d" % int(time.time() * 1000))
    work.mkdir(parents=True, exist_ok=True)
    script = _ui_page.ui_source(str(scripts_dir))  # WP-36：单文件形态再抠
    m = re.search(r"<script>(.*?)</script>", script, re.S)
    ps = m.group(1) if m else ""
    helpers = "\n".join(grab_line(ps, p) for p in (
        r"^const TITLES=\{.*\};?$", r"^function esc\(s\)\{.*\}$",
        r"^function head\(sub\)\{.*\}$")) if ps else ""
    code = grab_block(ps, r"^let _bootTimer=null;$",
                      r"^async function vPersonas\(\)\{") if ps else ""
    jf = work / "extwsui_harness.js"
    jf.write_text(HARNESS, encoding="utf-8")
    inp = work / "extwsui_input.json"
    inp.write_text(json.dumps({"helpers": helpers, "code": code},
                              ensure_ascii=False), encoding="utf-8")
    r = run_node(jf, inp, timeout=timeout)
    shutil.rmtree(str(work), ignore_errors=True)
    if r.returncode != 0:
        return {"fatal": (r.stderr or "")[:800]}
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"fatal": ("no json: " + r.stdout[:300])}


MUTATIONS = {
    "M1": {
        # external-ws-save 在后端不是 external_ws 时也写令牌
        "files": [("qq_admin_ui.py",
                   '                if S.protocol_backend(cfg) != "external_ws":',
                   '                if False and S.protocol_backend(cfg) != "external_ws":')],
        "expect": ["U3-naptok-ok", "U3-naptok-nosave"],
    },
    "M2": {
        # onebot-test 的成功应答里带上令牌
        "files": [("qq_admin_ui.py",
                   '            if box.get("ok"):\n'
                   '                return self._reply(200, {"ok": True})',
                   '            if box.get("ok"):\n'
                   '                return self._reply(200, {"ok": True, "token": tok})')],
        "expect": ["U4-ok-notok"],
    },
    "M3": {
        # backend-switch 地址不合规时仍然停组件
        "files": [("qq_admin_ui.py",
                   '                if not _u or C.onebot_ws_url_error(_u):\n'
                   '                    return self._reply(\n'
                   '                        200, {"ok": False,\n'
                   '                              "error": "先在「外部 OneBot 设置」里填好地址"})',
                   '                if False and (not _u or C.onebot_ws_url_error(_u)):\n'
                   '                    return self._reply(\n'
                   '                        200, {"ok": False,\n'
                   '                              "error": "先在「外部 OneBot 设置」里填好地址"})')],
        "expect": ["U6-badaddr-nostop", "U6-badaddr-ok", "U6-badaddr-cfg"],
    },
    "M4": {
        # 状态页在 napcat 后端下也不渲染登录密钥卡片
        "files": [("qq_admin_ui.py",
                   'const ncCard=isExt?ncCardExt:ncCardNap;',
                   'const ncCard=ncCardExt;')],
        "expect": ["U11-nap-has-nc", "U11-nap-noext"],
    },
    "M5": {
        # 富媒体方式接受任意值
        "files": [("qq_admin_ui.py",
                   '                if mm not in ("auto", "base64", "file"):',
                   '                if False and mm not in ("auto", "base64", "file"):')],
        "expect": ["U3-media-ok", "U3-media-nosave"],
    },
    "M6": {
        # 切换接口不再认请求体里的地址（「填了地址没点保存就点切换」又会落空）
        "files": [("qq_admin_ui.py",
                   '                if "url" in body:\n'
                   '                    # 页面上「填了地址、还没点保存就点切换」是常见走法：带了',
                   '                if False and "url" in body:\n'
                   '                    # 页面上「填了地址、还没点保存就点切换」是常见走法：带了')],
        "expect": ["U6-bodyurl-ok"],
    },
    "M7": {
        # 页面切换请求不再带输入框里的地址与富媒体方式
        "files": [("qq_admin_ui.py",
                   "  const rb={backend:k,url:u,media_mode:String((document.getElementById('extmedia')||{}).value||'auto')};",
                   "  const rb={backend:k};")],
        "expect": ["U10-ok-body-url"],
    },
    "M8": {
        # 切换时写令牌失败的异常又不接了（独立审查 W1：整机停在「已停」、用户只见 500）
        "files": [("qq_admin_ui.py",
                   '                try:\n'
                   '                    S.write_token_file("ws_token", switch_token)\n'
                   '                except OSError:',
                   '                if True:\n'
                   '                    S.write_token_file("ws_token", switch_token)\n'
                   '                else:')],
        "expect": ["U6-tokerr"],
    },
    "M9": {
        # 令牌文件不是合法 UTF-8 时 read_token_file 又会抛出去（独立审查 R2）
        "files": [("qq_services.py",
                   '    except (OSError, ValueError):\n        return ""\n\n\ndef ensure_ui_token():',
                   '    except OSError:\n        return ""\n\n\ndef ensure_ui_token():')],
        "expect": ["U1-badtok"],
    },
}


def _main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 M1..M9）" % args.mutate)
            return 2
        dst = os.path.join(_TMP, "mut_%s" % args.mutate)
        shutil.copytree(SCRIPTS, dst,
                        ignore=shutil.ignore_patterns("__pycache__"))
        for fname, old, new in mut["files"]:
            p = os.path.join(dst, fname)
            # 通用换行读写：锚点片段按 \n 匹配；变异副本是临时产物，统一 LF
            if fname == "qq_admin_ui.py":
                # WP-36：先把副本那份转成单文件形态再改（子进程的页面抽取靠它）
                s = _ui_page.ui_source(dst)
            else:
                with open(p, "r", encoding="utf-8") as f:
                    s = f.read()
            n = s.count(old)
            if n != 1:
                print("FAIL 变异%s 应用失败：锚点在 %s 里出现 %d 次（要求恰好 1 次）"
                      % (args.mutate, fname, n))
                return 2
            s = s.replace(old, new, 1)
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(s)
        try:
            passes, fails0, err = run_child(dst)
        except subprocess.TimeoutExpired:
            print("FAIL 变异%s 子进程超时" % args.mutate)
            return 2
        if not passes and not fails0:
            print("FAIL 变异%s 子进程没产出断言行：%s" % (args.mutate, err[-300:]))
            return 2
        red_ids = {f.split(" ", 1)[0] for f in fails0}
        caught = [e for e in mut["expect"] if e in red_ids]
        missed = [e for e in mut["expect"] if e not in caught]
        print("REDLIST 变异%s：%s" % (args.mutate, "；".join(fails0)[:600]))
        if missed:
            print("FAIL 变异%s 逃逸：%s（红条数=%d）"
                  % (args.mutate, "，".join(missed), len(fails0)))
            return 1
        print("PASS 变异%s 被捕获（%s）；红条数=%d"
              % (args.mutate, "，".join(caught), len(fails0)))
        return 0

    code = run_suite()
    if code:
        return code
    if args.base:
        # 页面逐字节对照（同一 harness、同一输入，分别渲染新旧行为）
        try:
            byte_compare_with_base(args.base)
        except Exception as e:
            chk("U8/U11 基线页面对照抛异常", False, repr(e)[:200])
        try:
            bpass, bfails, berr = run_child(args.base)
        except subprocess.TimeoutExpired:
            print("FAIL 基线子进程超时")
            bpass, bfails = 0, ["基线子进程超时"]
        if not bpass and not bfails:
            print("FAIL 基线子进程没产出断言行：%s" % berr[-300:])
            bfails = ["基线子进程没产出断言行"]
        for f in bfails:
            print("FAIL[base] %.240s" % f)
        print("SUMMARY 基线(旧代码)：红 %d 条 / 共 %d 条；新代码：PASS %d / FAIL %d"
              % (len(bfails), len(bfails) + bpass, n_pass, len(fails)))
        if not bfails:
            print("FAIL 基线对旧代码没有红条：新断言分辨不出新旧实现")
            return 1
    else:
        print("SUMMARY PASS %d / FAIL %d" % (n_pass, len(fails)))
    return 0 if not fails else 1


def main():
    old = install_stubs()
    print("# 临时隔离目录：%s" % _TMP)
    code = 0
    try:
        code = _main()
    finally:
        restore_stubs(old)
        cleanup()
        shutil.rmtree(_TMP, ignore_errors=True)
        print("# 临时目录已清理: exists=%s" % os.path.exists(_TMP))
    return code


if __name__ == "__main__":
    sys.exit(main())
