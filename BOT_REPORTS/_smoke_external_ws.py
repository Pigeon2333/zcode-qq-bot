# -*- coding: utf-8 -*-
"""冒烟：外部协议端地址 external_ws（WP-26a）。

钉住的不变量：
  - napcat 与 llonebot 两个后端的一切行为与改动前逐字节相同：protocol_ws_url
    仍返回 ws://127.0.0.1:<端口>；ensure_daemon 参数列表前 8 项不变、只追加
    --media-mode file；令牌仍走 ensure_ws_token；power_on / power_off 的调用
    序列不变；startup_port_error 的协议端端口比较与叫法不变。
  - 所有新行为只在后端为 external_ws 时出现：地址取 onebot_ws_url（空串拒拉
    daemon）、令牌只读 ws_token 现值绝不生成、不采纳 NapCat 配置里的令牌
    （ensure_napcat_config 与管理台 /api/napcat-token-sync 两道都拦）、
    power_on 不做兼容预检不启协议端（等 wait_external_ready）、power_off 不
    停协议端、看门狗不探 6099、/api/qq-compat 回最轻结果。
  - onebot_ws_url_error 前后端共用一份校验：scheme/主机/用户信息/片段/可见
    ASCII/端口；文案不带 URL 原文（查询串里可能有令牌）。
  - daemon：--media-mode 由启动方传入；_media_uri 在 base64 模式把 ≤8 MiB 的
    图片/语音编码成 base64://（超限或 file 模式保持 file:/// 旧拼法）；
    get_image_file 在 base64 模式 download_file 不回本地文件时用应答 URL 自取
    （过 safe_api_host 非公网地址闸）；POST /ws-reconnect 触发 ws.reset()；
    /status 的 ws_url 不带查询串与用户信息（safe_url）。

用例 E1-E20，每条断言一行。变异 M1-M16 用「全文唯一的精确文本片段 → 替换」
在被测目录副本上改坏一处实现（出现 0 次或多次都算没应用），逐个看哪条断言
抓住、有没有逃逸；预期名单按 FAIL 行的第一个词（断言 id）。

隔离：QQBOT_DATA_DIR 在 import 被测模块前指到一次性临时目录（名字带
qqbot_extws_iso_）；端口一律现取空闲端口，绝不碰 3001/39763/39764/39765；
假 HTTP 服务是本冒烟自己起的线程，收尾按句柄关干净；全离线零外联（E13 的
假图片服务只监听 127.0.0.1 现取端口）。
用法：
  python BOT_REPORTS/_smoke_external_ws.py
      [--scripts <被测 scripts 目录>] [--base <基线导出目录>] [--mutate M1..M16]
  --base 另起子进程对旧代码跑同一套断言（应当红），红条数与编号原样转发；
  --mutate 在被测目录的临时副本上改坏一处实现再起子进程跑全套。
"""
import argparse
import base64
import http.client
import http.server
import io
import json
import os
import pathlib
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
                help="M1..M16：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

sys.dont_write_bytecode = True
SCRIPTS = os.path.abspath(args.scripts)
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块前生效：DATA_DIR 等常量在 import 时定死）
_TMP = tempfile.mkdtemp(prefix="qqbot_extws_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_services as S  # noqa: E402
import qq_daemon as D  # noqa: E402
import qq_admin_ui as U  # noqa: E402

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)[:220]) if (extra and not cond) else ""))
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
    return p


def set_main():
    """把 qq_common 的数据根指回主隔离目录（UI/daemon 的常量在 import 时定在
    这里；每个用例开头调它，防止上一个用例的 fresh 目录串味）。"""
    C.DATA_DIR = _TMP
    C.DATA_ROOT = pathlib.Path(_TMP)


def fresh(name):
    """再开一个子隔离目录并指过去（E7/E8 每个 subcase 一套独立 ws_token）。"""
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
    cfg.update(extra)
    return cfg


def fake_qqnt(name):
    """带假 QQ.exe 的 QQNT 目录（qqnt_dir_resolved / _qqnt_dir_capped 只认它）。"""
    d = pathlib.Path(_TMP) / name
    (d / "config").mkdir(parents=True, exist_ok=True)
    (d / "QQ.exe").write_bytes(b"")
    return d


def write_napcat_cfg(qqnt, qq, port, token):
    p = pathlib.Path(qqnt) / "config" / ("onebot11_%s.json" % qq)
    p.write_text(json.dumps({"network": {"websocketServers": [{
        "name": "qqbot", "enable": True, "host": "127.0.0.1",
        "port": port, "token": token}]}}), encoding="utf-8")
    return str(p)


def ws_token_path():
    return pathlib.Path(C.DATA_DIR) / "ws_token"


def read_ws_token():
    try:
        return ws_token_path().read_text(encoding="utf-8")
    except OSError:
        return None


# ---------------- 假 HTTP 服务（E13 的图片源；E12 用真 CtlServer） ----------------
SUITE_SERVERS = []         # (server, thread)


def start_http_server(handler, tag=""):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    SUITE_SERVERS.append((srv, t))
    return srv, srv.server_address[1]


def http_post(port, path, body=b"{}", headers=None, timeout=6):
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        h = {"Content-Type": "application/json"}
        if headers:
            h.update(headers)
        conn.request("POST", path, body=body, headers=h)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        try:
            data = json.loads(raw)
        except ValueError:
            data = {"_raw": raw[:200]}
        return resp.status, data
    finally:
        conn.close()


def ui_call(method, path, bodyq=None, headers=None):
    """进程内直调 UiHandler（照 _smoke_uisec 的写法），不打桩的回调全穿透。"""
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


class SpawnStub:
    """_spawn 打桩：记录参数并抛 OSError（_ensure_component 会接住并返回
    「启动失败」，没有任何进程被拉起）。"""
    def __init__(self):
        self.calls = []

    def __call__(self, script, args_, log_name):
        self.calls.append((script, list(args_), log_name))
        raise OSError("spawn-stubbed（冒烟，不是真进程）")


class FakeWs:
    """ws.reset() 记录器（/ws-reconnect 用例）。"""
    def __init__(self, connected):
        self.connected = connected
        self.resets = 0

    def reset(self):
        self.resets += 1
        self.connected = False


# ---------------- E1-E6：配置键、校验、地址与媒体方式 ----------------

def case_e1():
    set_main()
    p = pathlib.Path(_TMP) / "app_config.json"
    if p.exists():
        p.unlink()
    cfg = C.load_app_config()
    chk("E1-default-wsurl", cfg.get("onebot_ws_url") == "", repr(cfg.get("onebot_ws_url")))
    chk("E1-default-media", cfg.get("onebot_media_mode") == "auto",
        repr(cfg.get("onebot_media_mode")))
    p.write_text(json.dumps({"onebot_ws_url": "ws://203.0.113.7:9000/ws",
                             "onebot_media_mode": "base64"}), encoding="utf-8")
    cfg2 = C.load_app_config()
    chk("E1-load-wsurl", cfg2.get("onebot_ws_url") == "ws://203.0.113.7:9000/ws",
        repr(cfg2.get("onebot_ws_url")))
    chk("E1-load-media", cfg2.get("onebot_media_mode") == "base64",
        repr(cfg2.get("onebot_media_mode")))


def case_e2():
    err = getattr(C, "onebot_ws_url_error", None)
    ok_urls = ["ws://127.0.0.1:3001", "wss://example.com/ws",
               "ws://host/ws?access_token=abc", "ws://host:8080"]
    for i, u in enumerate(ok_urls):
        chk("E2-ok-%d" % i, callable(err) and err(u) == "",
            err(u) if callable(err) else "函数不存在")
    bad = [("scheme", "http://127.0.0.1:3001"), ("scheme2", "ftp://x"),
           ("nohost", "ws://"), ("userinfo", "ws://user:pass@host:3001"),
           ("fragment", "ws://host/p#frag"), ("space", "ws://host/a b"),
           ("nonascii", "ws://host/路径"), ("port", "ws://host:abc"),
           ("port2", "ws://host:99999")]
    for name, u in bad:
        msg = err(u) if callable(err) else ""
        chk("E2-bad-" + name, bool(msg), msg or "没有报错")
        chk("E2-nourl-" + name, bool(msg) and u not in msg, msg)


def case_e3():
    set_main()
    C.save_app_config({"onebot_ws_url": "ws://198.51.100.7:9100",
                       "onebot_media_mode": "base64"})
    cfg = C.load_app_config()
    chk("E3-save-wsurl", cfg.get("onebot_ws_url") == "ws://198.51.100.7:9100",
        repr(cfg.get("onebot_ws_url")))
    chk("E3-save-media", cfg.get("onebot_media_mode") == "base64",
        repr(cfg.get("onebot_media_mode")))
    r = ui_call("do_POST", "/api/app-config", {"onebot_media_mode": "wat"})
    chk("E3-ui-media-reject", bool(r) and r[0][0] == 400, repr(r)[:200])
    r = ui_call("do_POST", "/api/app-config", {"onebot_ws_url": "ws://user:pass@h:1"})
    chk("E3-ui-wsurl-reject", bool(r) and r[0][0] == 400, repr(r)[:200])
    r = ui_call("do_POST", "/api/app-config",
                {"onebot_ws_url": "  ws://192.0.2.9:9200/x?tk=abc  ",
                 "onebot_media_mode": "file"})
    chk("E3-ui-save-ok", bool(r) and r[0][0] == 200, repr(r)[:200])
    cfg = C.load_app_config()
    chk("E3-ui-saved-wsurl",
        cfg.get("onebot_ws_url") == "ws://192.0.2.9:9200/x?tk=abc",
        repr(cfg.get("onebot_ws_url")))
    chk("E3-ui-saved-media", cfg.get("onebot_media_mode") == "file",
        repr(cfg.get("onebot_media_mode")))
    ui_call("do_POST", "/api/app-config", {"onebot_ws_url_typo": "ws://x"})
    cfg = C.load_app_config()
    chk("E3-unknown-key-dropped", "onebot_ws_url_typo" not in cfg)


def case_e4():
    P, Q = free_port(), free_port()
    fn = getattr(S, "protocol_ws_url", None)
    chk("E4-napcat", callable(fn) and fn({"napcat_ws_port": P})
        == "ws://127.0.0.1:%d" % P,
        str(fn({"napcat_ws_port": P}) if callable(fn) else "函数不存在"))
    chk("E4-llob", callable(fn) and fn({"protocol_backend": "llonebot",
                                        "llonebot_ws_port": Q})
        == "ws://127.0.0.1:%d" % Q,
        str(fn({"protocol_backend": "llonebot", "llonebot_ws_port": Q})
            if callable(fn) else "函数不存在"))
    chk("E4-ext", fn({"protocol_backend": "external_ws",
                      "onebot_ws_url": "ws://203.0.113.7:9000/ws"})
        == "ws://203.0.113.7:9000/ws")
    chk("E4-ext-strip", fn({"protocol_backend": "external_ws",
                            "onebot_ws_url": "  ws://192.0.2.9:9200  "})
        == "ws://192.0.2.9:9200")
    chk("E4-ext-empty", fn({"protocol_backend": "external_ws",
                            "onebot_ws_url": ""}) == "")


def case_e5():
    f = getattr(S, "protocol_media_mode", None)
    chk("E5-auto-napcat", callable(f) and f({"onebot_media_mode": "auto"}) == "file",
        str(f({"onebot_media_mode": "auto"}) if callable(f) else "函数不存在"))
    chk("E5-auto-llob", f({"protocol_backend": "llonebot",
                           "onebot_media_mode": "auto"}) == "file")
    chk("E5-auto-ext", f({"protocol_backend": "external_ws",
                          "onebot_media_mode": "auto"}) == "base64")
    for pb in ("napcat", "llonebot", "external_ws"):
        base = {} if pb == "napcat" else {"protocol_backend": pb}
        chk("E5-b64-" + pb, f({**base, "onebot_media_mode": "base64"}) == "base64")
        chk("E5-file-" + pb, f({**base, "onebot_media_mode": "file"}) == "file")
    chk("E5-unknown-ext", f({"protocol_backend": "external_ws",
                             "onebot_media_mode": "wat"}) == "base64")
    chk("E5-unknown-napcat", f({"onebot_media_mode": "wat"}) == "file")


def case_e6():
    e = S.PROTOCOL_BACKENDS.get("external_ws")
    chk("E6-present", isinstance(e, dict), repr(type(e)))
    if not isinstance(e, dict):
        return
    chk("E6-keys", set(e) == set(S.PROTOCOL_BACKENDS["napcat"])
        == set(S.PROTOCOL_BACKENDS["llonebot"]),
        "%s vs %s" % (sorted(e), sorted(S.PROTOCOL_BACKENDS["napcat"])))
    chk("E6-title", e.get("title") == "外部 OneBot（通用）", repr(e.get("title")))
    chk("E6-status", "OneBot v11 正向 WebSocket" in str(e.get("status")),
        repr(e.get("status")))
    chk("E6-maintained", e.get("maintained") is True, repr(e.get("maintained")))
    mech = str(e.get("mechanism") or "")
    chk("E6-mechanism", "不安装" in mech and "不启动" in mech and "不停止" in mech, mech)
    chk("E6-needqq", e.get("need_qq") is False, repr(e.get("need_qq")))
    caps = e.get("capabilities") or {}
    chk("E6-caps", set(caps) == {"notice", "emoji_like", "image_fetch", "group_admin"}
        and all(v is True for v in caps.values()), repr(caps))
    chk("E6-proscons", isinstance(e.get("pros"), list) and len(e["pros"]) >= 2
        and isinstance(e.get("cons"), list) and len(e["cons"]) >= 2,
        "%d/%d" % (len(e.get("pros") or []), len(e.get("cons") or [])))


# ---------------- E7：ensure_daemon（_spawn 打桩，无进程） ----------------

def case_e7():
    stub = SpawnStub()
    orig_spawn = S._spawn
    S._spawn = stub
    try:
        # a) external 无地址：拒绝拉起，且不碰任何进程
        fresh("e7a")
        cfg = base_cfg(protocol_backend="external_ws", onebot_ws_url="")
        msg = S.ensure_daemon(cfg)
        chk("E7a-msg", "请先到「框架管理」页填写外部协议端的地址" in str(msg), msg)
        chk("E7a-nospawn", len(stub.calls) == 0, str(len(stub.calls)))

        # b) external 带地址 + 已有 ws_token：只读现值，带 --media-mode base64
        d = fresh("e7b")
        (pathlib.Path(d) / "ws_token").write_text("external-token-123",
                                                  encoding="utf-8")
        dp = free_port()
        wsurl = "ws://203.0.113.7:9000/ws"
        cfg = base_cfg(dp=dp, protocol_backend="external_ws", onebot_ws_url=wsurl)
        S.ensure_daemon(cfg)
        chk("E7b-spawn-once", len(stub.calls) == 1, str(len(stub.calls)))
        if stub.calls:
            script, args_, _log = stub.calls[-1]
            chk("E7b-script", script == "qq_daemon.py", script)
            chk("E7b-wsurl", args_[args_.index("--ws-url") + 1] == wsurl,
                repr(args_))
            chk("E7b-token",
                args_[args_.index("--ws-token") + 1] == "external-token-123",
                repr(args_))
            chk("E7b-media",
                args_[args_.index("--media-mode") + 1] == "base64", repr(args_))
            ctl = (pathlib.Path(d) / "token").read_text(encoding="utf-8").strip()
            chk("E7b-old8", args_[:8] == ["--ws-url", wsurl, "--ws-token",
                                          "external-token-123",
                                          "--port", str(dp),
                                          "--ctl-token", ctl], repr(args_))
            chk("E7b-media-tail", args_[8:] == ["--media-mode", "base64"],
                repr(args_[8:]))
        chk("E7b-tokenfile-unchanged", read_ws_token() == "external-token-123",
            repr(read_ws_token()))

        # c) external 且 ws_token 文件为空/不存在：保持为空，绝不生成
        d = fresh("e7c")
        cfg = base_cfg(protocol_backend="external_ws",
                       onebot_ws_url="ws://192.0.2.9:9200")
        S.ensure_daemon(cfg)
        chk("E7c-spawned 地址合法、没令牌时照常拉起（没被拒）", len(stub.calls) == 2,
            str(len(stub.calls)))
        if stub.calls:
            args_ = stub.calls[-1][1]
            chk("E7c-token", args_[args_.index("--ws-token") + 1] == "",
                repr(args_))
        chk("E7c-file", not (pathlib.Path(d) / "ws_token").exists(),
            repr(read_ws_token()))

        # d) napcat：参数与改动前逐字节相同，再追加 --media-mode file
        d = fresh("e7d")
        dp, wsp = free_port(), free_port()
        cfg = base_cfg(dp=dp, ws=wsp)
        S.ensure_daemon(cfg)
        chk("E7d-spawned napcat 下照常拉起", len(stub.calls) == 3, str(len(stub.calls)))
        if stub.calls:
            script, args_, _log = stub.calls[-1]
            ctl = (pathlib.Path(d) / "token").read_text(encoding="utf-8").strip()
            tok = (pathlib.Path(d) / "ws_token").read_text(
                encoding="utf-8").strip()
            chk("E7d-token-generated", bool(tok))
            chk("E7d-old8", args_[:8] == ["--ws-url", "ws://127.0.0.1:%d" % wsp,
                                          "--ws-token", tok,
                                          "--port", str(dp),
                                          "--ctl-token", ctl], repr(args_))
            chk("E7d-media", args_[8:] == ["--media-mode", "file"],
                repr(args_[8:]))

        # e) llonebot：同上
        d = fresh("e7e")
        dp, wsp = free_port(), free_port()
        cfg = base_cfg(dp=dp, ws=wsp, protocol_backend="llonebot",
                       llonebot_ws_port=wsp)
        S.ensure_daemon(cfg)
        chk("E7e-spawned llonebot 下照常拉起", len(stub.calls) == 4, str(len(stub.calls)))
        if stub.calls:
            script, args_, _log = stub.calls[-1]
            ctl = (pathlib.Path(d) / "token").read_text(encoding="utf-8").strip()
            tok = (pathlib.Path(d) / "ws_token").read_text(
                encoding="utf-8").strip()
            chk("E7e-old8", args_[:8] == ["--ws-url", "ws://127.0.0.1:%d" % wsp,
                                          "--ws-token", tok,
                                          "--port", str(dp),
                                          "--ctl-token", ctl], repr(args_))
            chk("E7e-media", args_[8:] == ["--media-mode", "file"],
                repr(args_[8:]))
    finally:
        S._spawn = orig_spawn


# ---------------- E8：ensure_napcat_config 的采纳防护 ----------------

def case_e8():
    # external：配置文件还在也绝不采纳、绝不写 ws_token
    d = fresh("e8a")
    qqnt = fake_qqnt("e8a-qqnt")
    (pathlib.Path(d) / "ws_token").write_text("my-external-token",
                                              encoding="utf-8")
    write_napcat_cfg(qqnt, "10001", 30001, "theirs-token-e8")
    cfg = {"bot_qq": "10001", "qqnt_dir": str(qqnt), "napcat_ws_port": 30001,
           "protocol_backend": "external_ws"}
    S.ensure_napcat_config(cfg)
    chk("E8-ext-token", read_ws_token() == "my-external-token",
        repr(read_ws_token()))
    # napcat：照旧采纳（回归）
    d = fresh("e8b")
    qqnt = fake_qqnt("e8b-qqnt")
    (pathlib.Path(d) / "ws_token").write_text("local-token-e8b",
                                              encoding="utf-8")
    write_napcat_cfg(qqnt, "10001", 30001, "theirs-token-e8b")
    cfg = {"bot_qq": "10001", "qqnt_dir": str(qqnt), "napcat_ws_port": 30001}
    ok, msg = S.ensure_napcat_config(cfg)
    chk("E8-napcat-adopted", read_ws_token() == "theirs-token-e8b",
        repr(read_ws_token()))


# ---------------- E9：管理台 /api/napcat-token-sync 的拦截 ----------------

def case_e9():
    set_main()
    ws_tok = ws_token_path()
    qqnt = fake_qqnt("qqnt-e9")
    C.save_app_config({"bot_qq": "10001", "qqnt_dir": str(qqnt),
                       "napcat_ws_port": 30001})
    # external：接口拦截，不调同步、不写 ws_token
    C.save_app_config({"protocol_backend": "external_ws"})
    ws_tok.write_text("external-token-9", encoding="utf-8")
    write_napcat_cfg(qqnt, "10001", 30001, "theirs-token-9")
    r = ui_call("do_POST", "/api/napcat-token-sync", {})
    chk("E9-ext-ok", bool(r) and r[0][0] == 200 and r[0][1].get("ok") is False,
        repr(r)[:200])
    chk("E9-ext-msg", bool(r) and r[0][1].get("msg") == "当前框架不需要同步令牌",
        repr(r)[:200])
    chk("E9-ext-token", ws_tok.read_text(encoding="utf-8") == "external-token-9",
        repr(ws_tok.read_text(encoding="utf-8")))
    # napcat：行为不变（走真 ensure_napcat_config 采纳）
    C.save_app_config({"protocol_backend": "napcat"})
    ws_tok.write_text("local-token-9b", encoding="utf-8")
    write_napcat_cfg(qqnt, "10001", 30001, "theirs-token-9b")
    r = ui_call("do_POST", "/api/napcat-token-sync", {})
    chk("E9-napcat-adopted", bool(r) and r[0][1].get("ok") is True
        and ws_tok.read_text(encoding="utf-8") == "theirs-token-9b",
        repr(r)[:120] + " tok=" + repr(ws_tok.read_text(encoding="utf-8")))


# ---------------- E10/E11：daemon 的媒体方式 ----------------

def case_e10():
    set_main()
    buf = b"\x89PNG\r\n\x1a\n" + os.urandom(64)
    p = pathlib.Path(_TMP) / "e10_img.png"
    p.write_bytes(buf)
    exact = pathlib.Path(_TMP) / "e10_exact.bin"
    exact.write_bytes(b"\x00" * (8 * 1024 * 1024))          # 恰好 8 MiB：还在限额内
    over = pathlib.Path(_TMP) / "e10_over.bin"
    over.write_bytes(b"\x00" * (8 * 1024 * 1024 + 1))        # 超限 1 字节
    d = D.Daemon("ws://127.0.0.1:1", "", {}, ctl_port=0, media_mode="base64")
    uri = d._media_uri(str(p))
    chk("E10-b64-prefix", uri.startswith("base64://"), uri[:40])
    chk("E10-b64-roundtrip",
        base64.b64decode(uri.split("base64://", 1)[1]) == buf)
    chk("E10-boundary", d._media_uri(str(exact)).startswith("base64://"))
    chk("E10-over", d._media_uri(str(over))
        == "file:///" + str(over).replace("\\", "/"),
        d._media_uri(str(over))[:60])
    d2 = D.Daemon("ws://127.0.0.1:1", "", {}, ctl_port=0)     # 默认 file
    chk("E10-filemode", d2._media_uri(str(p))
        == "file:///" + str(p).replace("\\", "/"))
    chk("E10-filemode-bslash", d2._media_uri("C:\\a\\b.png")
        == "file:///C:/a/b.png", d2._media_uri("C:\\a\\b.png"))


def case_e11():
    set_main()
    p = pathlib.Path(_TMP) / "e11_img.png"
    p.write_bytes(b"\x89PNG-e11")
    wav = pathlib.Path(_TMP) / "e11_rec.mp3"
    wav.write_bytes(b"ID3-e11")
    d = D.Daemon("ws://127.0.0.1:1", "", {}, ctl_port=0, media_mode="base64")
    calls = []
    d._call_action = lambda action, params, timeout=None: calls.append(
        (action, params)) or {"message_id": "1"}
    d._send_one({"kind": "image", "chat_type": "group", "chat_id": "g1",
                 "file": str(p), "text": "看图"})
    chk("E11-image-b64", calls and calls[0][1]["message"][0]["data"]["file"]
        .startswith("base64://"),
        repr(calls[0][1]["message"] if calls else calls))
    d._send_one({"kind": "record", "chat_type": "group", "chat_id": "g1",
                 "file": str(wav)})
    chk("E11-record-b64", calls and calls[-1][1]["message"][0]["data"]["file"]
        .startswith("base64://"),
        repr(calls[-1][1]["message"] if calls else calls))
    d2 = D.Daemon("ws://127.0.0.1:1", "", {}, ctl_port=0)     # 默认 file
    calls2 = []
    d2._call_action = lambda action, params, timeout=None: calls2.append(
        (action, params)) or {"message_id": "1"}
    d2._send_one({"kind": "image", "chat_type": "group", "chat_id": "g1",
                  "file": str(p)})
    chk("E11-image-file", calls2 and calls2[0][1]["message"][0]["data"]["file"]
        == "file:///" + str(p).replace("\\", "/"),
        repr(calls2[0][1]["message"] if calls2 else calls2))


# ---------------- E12：POST /ws-reconnect（真 CtlServer 走 HTTP） ----------------

def case_e12():
    tok = "smoke-ctl-token-26a"
    port = free_port()
    d1 = D.Daemon("ws://127.0.0.1:1", "", {}, ctl_port=0, ctl_token=tok)
    d1.ws = FakeWs(True)
    srv = D.CtlServer(("127.0.0.1", port), D.CtlHandler)
    srv.daemon = d1
    t = threading.Thread(target=srv.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    SUITE_SERVERS.append((srv, t))
    time.sleep(0.2)
    code, body = http_post(port, "/ws-reconnect")
    chk("E12-noauth", code == 401, "%s %s" % (code, body))
    chk("E12-noauth-noreset", d1.ws.resets == 0, str(d1.ws.resets))
    code, body = http_post(port, "/ws-reconnect",
                           headers={"X-QQBot-Token": tok})
    chk("E12-auth", code == 200 and body.get("ok") is True
        and body.get("was_connected") is True, "%s %s" % (code, body))
    chk("E12-auth-reset", d1.ws.resets == 1, str(d1.ws.resets))
    d2 = D.Daemon("ws://127.0.0.1:1", "", {}, ctl_port=0, ctl_token=tok)
    d2.ws = FakeWs(False)
    srv.daemon = d2
    code, body = http_post(port, "/ws-reconnect",
                           headers={"X-QQBot-Token": tok})
    chk("E12-idle", code == 200 and body.get("was_connected") is False
        and d2.ws.resets == 0, "%s %s resets=%d" % (code, body, d2.ws.resets))


# ---------------- E13：get_image_file 的自取图回退 ----------------

def case_e13():
    set_main()
    # 本用例有十几次取图，会撞上默认的「每分钟 10 次」限频（限频在读配置之后、
    # 回退分支之前就返回，会把回退分支的断言搅红）——隔离目录里关掉限频
    with open(D.REPLY_CONFIG_PATH, "w", encoding="utf-8") as _f:
        json.dump({"risk_limit_image_fetch": False}, _f)
    served = {"count": 0}
    PNG = b"\x89PNG-fake-image-bytes-26a"

    class ImgHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):
            pass

        def _send(self, body, status=200):
            self.send_response(status)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/img.png":
                served["count"] += 1
                self._send(PNG)
            elif self.path == "/drip":
                # 慢速滴灌：60 字节、每 0.25 秒一个（总共 15 秒），单次读写永远不超时
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", "60")
                self.end_headers()
                try:
                    for _ in range(60):
                        time.sleep(0.25)
                        self.wfile.write(b"x")
                        self.wfile.flush()
                except OSError:
                    pass                  # 客户端放弃后连接断开，线程到这里结束
            elif self.path == "/redir":
                self.send_response(302)
                self.send_header("Location", "/img.png")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/big":
                self._send(b"\x00" * (16 * 1024 * 1024 + 1))

    _srv, img_port = start_http_server(ImgHandler, "img")
    orig_gate = D.safe_api_host
    gate_calls = []
    try:
        d = D.Daemon("ws://127.0.0.1:1", "", {}, ctl_port=0, media_mode="base64")
        d._call_action = lambda action, params, timeout=None: {
            "file": "", "url": "http://127.0.0.1:%d/img.png" % img_port}
        D.safe_api_host = lambda host, **_k: (gate_calls.append(host) or True)
        r = d.get_image_file("http://orig.example.com/a.png")
        chk("E13-ok", r.get("ok") is True, str(r))
        pth = r.get("path")
        chk("E13-content", isinstance(pth, str) and os.path.isfile(pth)
            and open(pth, "rb").read() == PNG, str(r))
        chk("E13-gate", gate_calls == ["127.0.0.1"], str(gate_calls))
        chk("E13-dl", served["count"] == 1, str(served["count"]))
        # 地址闸拒绝
        D.safe_api_host = lambda host, **_k: False
        served["count"] = 0
        r = d.get_image_file("http://orig.example.com/b.png")
        chk("E13-gate-reject", r.get("ok") is False
            and "拒绝" in str(r.get("error")), str(r))
        chk("E13-gate-reject-nodl", served["count"] == 0, str(served["count"]))
        # url 缺失
        D.safe_api_host = lambda host, **_k: False
        served["count"] = 0
        d._call_action = lambda action, params, timeout=None: {"file": ""}
        r = d.get_image_file("http://orig.example.com/c.png")
        chk("E13-nourl 应答里没有 url 时退到原始地址去下；被闸拒绝就如实说、不发请求",
            r.get("ok") is False and "拒绝" in str(r.get("error"))
            and "URL" in str(r.get("error")) and served["count"] == 0, str(r))
        # 协议端只回了它自己机器上的路径（标准实现的 download_file 就是这样）：
        # 退到原始地址自己下（主会话补）
        served["count"] = 0
        gate_calls.clear()
        D.safe_api_host = lambda host, **_k: (gate_calls.append(host) or True)
        d._call_action = lambda action, params, timeout=None: {
            "file": "/remote/box/.config/QQ/xxx.image"}
        r = d.get_image_file("http://127.0.0.1:%d/img.png" % img_port)
        chk("E13-origurl 协议端只回远端路径时按原始地址自己下载",
            r.get("ok") is True, str(r))
        pth = r.get("path")
        chk("E13-origurl-content 下到的内容与图片源一致",
            isinstance(pth, str) and os.path.isfile(pth)
            and open(pth, "rb").read() == PNG, str(r))
        chk("E13-origurl-gate 原始地址也过地址闸", gate_calls == ["127.0.0.1"],
            str(gate_calls))
        chk("E13-origurl-dl 图片源被请求了一次", served["count"] == 1,
            str(served["count"]))
        # 协议端在应答里直接给内容（base64 字段）：不用再下载
        served["count"] = 0
        D.safe_api_host = lambda host, **_k: False      # 即便地址取不到也应当成功
        d._call_action = lambda action, params, timeout=None: {
            "base64": base64.b64encode(PNG).decode("ascii")}
        r = d.get_image_file("http://orig.example.com/e.png")
        pth = r.get("path")
        chk("E13-b64 应答里带 base64 内容时直接落缓存、不发请求",
            r.get("ok") is True and isinstance(pth, str) and os.path.isfile(pth)
            and open(pth, "rb").read() == PNG and served["count"] == 0, str(r))
        d._call_action = lambda action, params, timeout=None: {"base64": "不是base64!!"}
        r = d.get_image_file("http://orig.example.com/f.png")
        chk("E13-b64-bad base64 内容解不出来时如实说",
            r.get("ok") is False and "图片数据" in str(r.get("error")), str(r))
        # 主会话补的三条边界：慢速滴灌（整次下载的总时限）、跳转（不跟随）、超限
        D.safe_api_host = lambda host, **_k: True
        d._call_action = lambda action, params, timeout=None: {"file": "/remote/x.png"}
        saved_to = D._IMG_DOWNLOAD_TIMEOUT
        D._IMG_DOWNLOAD_TIMEOUT = 1
        t0 = time.time()
        r = d.get_image_file("http://127.0.0.1:%d/drip" % img_port)
        dur = time.time() - t0
        D._IMG_DOWNLOAD_TIMEOUT = saved_to
        chk("E13-drip 慢速滴灌按整次下载的总时限放弃（1 秒的时限，8 秒内返回）",
            r.get("ok") is False and "超时" in str(r.get("error")) and dur < 8,
            "%s %.1fs" % (r, dur))
        served["count"] = 0
        r = d.get_image_file("http://127.0.0.1:%d/redir" % img_port)
        chk("E13-redirect 不跟随跳转、也不去取跳转目标",
            r.get("ok") is False and "302" in str(r.get("error"))
            and served["count"] == 0, str(r))
        r = d.get_image_file("http://127.0.0.1:%d/big" % img_port)
        chk("E13-oversize 超过 16 MiB 放弃下载",
            r.get("ok") is False and "16 MiB" in str(r.get("error")), str(r))
        # 主机名里混进空字节：过真闸时解析函数抛的是 TypeError——按失败处理并给出
        # 原因，不把异常漏出去（独立审查 R3）
        D.safe_api_host = orig_gate
        try:
            r = d.get_image_file("http://127.0.0.1\x00.example.com/x.png")
            ok_shape = isinstance(r, dict)
        except Exception as e:
            r, ok_shape = {"error": repr(e)}, False
        chk("E13-nullbyte 主机名里混进空字节时如实失败、不抛异常",
            ok_shape and r.get("ok") is False and "图片" in str(r.get("error")),
            str(r)[:200])
        # QQ 图床的链接：带签名、只在 QQ 内部环境有效——不白跑，直接说明原因
        gate_calls.clear()
        D.safe_api_host = lambda host, **_k: (gate_calls.append(host) or True)
        r = d.get_image_file("https://multimedia.nt.qq.com/download?fileid=1&rkey=abc")
        chk("E13-qqcdn QQ 图床的链接直接说明取不到、不过闸也不发请求",
            r.get("ok") is False and "只在 QQ 内部环境有效" in str(r.get("error"))
            and gate_calls == [], str(r)[:200])
    finally:
        D.safe_api_host = orig_gate
    # file 模式：不走出回退分支，错误文案与从前一致
    served["count"] = 0
    d2 = D.Daemon("ws://127.0.0.1:1", "", {}, ctl_port=0)
    d2._call_action = lambda action, params, timeout=None: {
        "file": "", "url": "http://127.0.0.1:%d/img.png" % img_port}
    r = d2.get_image_file("http://orig.example.com/d.png")
    chk("E13-filemode", r.get("ok") is False
        and r.get("error") == "NapCat 未返回本地文件", str(r))
    chk("E13-filemode-nodl", served["count"] == 0, str(served["count"]))


# ---------------- E14/E15：power_on / power_off 的框架分发 ----------------

def case_e14():
    calls = []

    def rec(name, ret):
        def f(*a, **k):
            calls.append(name)
            return ret
        return f

    names = ("ensure_daemon", "ensure_agent", "wait_external_ready",
             "start_napcat", "start_llonebot", "napcat_compat_check",
             "port_open")
    orig = {n: getattr(S, n) for n in names}
    try:
        S.ensure_daemon = rec("ensure_daemon", "daemon 已启动")
        S.ensure_agent = rec("ensure_agent", "agent 已启动")
        S.wait_external_ready = rec("wait_external_ready",
                                    (True, "外部协议端已连接，机器人登录完成"))
        S.start_napcat = rec("start_napcat", (True, "NapCat 已就绪"))
        S.start_llonebot = rec("start_llonebot", (True, "LLOneBot 已就绪"))
        S.napcat_compat_check = rec("napcat_compat_check", ("ok", ""))
        # port_open 桩只管返回 False 让预检跑起来（不进调用序列）
        S.port_open = lambda *a, **k: False
        # external：不预检、不启协议端，只拉组件 + 等待
        calls.clear()
        notes = []
        cfg = base_cfg(protocol_backend="external_ws",
                       onebot_ws_url="ws://203.0.113.7:9000")
        S.power_on(cfg, on_note=notes.append)
        chk("E14-ext-compat", "napcat_compat_check" not in calls, str(calls))
        chk("E14-ext-nap", "start_napcat" not in calls, str(calls))
        chk("E14-ext-llob", "start_llonebot" not in calls, str(calls))
        chk("E14-ext-comps", "ensure_daemon" in calls and "ensure_agent" in calls,
            str(calls))
        chk("E14-ext-wait", "wait_external_ready" in calls, str(calls))
        ext_notes = [n for n in notes if n.get("component") == "external"]
        chk("E14-ext-note", len(ext_notes) >= 1
            and ext_notes[-1].get("ok") is True, repr(notes)[:300])
        # napcat：调用序列与改动前相同
        calls.clear()
        notes = []
        cfg = base_cfg()
        S.power_on(cfg, on_note=notes.append)
        chk("E14-napcat-order", calls[:4] == ["napcat_compat_check",
                                              "ensure_daemon", "ensure_agent",
                                              "start_napcat"], str(calls))
        nap_notes = [n for n in notes if n.get("component") == "napcat"]
        chk("E14-napcat-note", any(n.get("ok") is True for n in nap_notes),
            repr(notes)[:300])
    finally:
        for n, v in orig.items():
            setattr(S, n, v)


def case_e15():
    calls = []

    def rec(name, ret):
        def f(*a, **k):
            calls.append(name)
            return ret
        return f

    names = ("stop_agent", "stop_daemon", "stop_napcat", "stop_llonebot")
    orig = {n: getattr(S, n) for n in names}
    try:
        for n in names:
            setattr(S, n, rec(n, "stopped-stub"))
        calls.clear()
        S.power_off(base_cfg(protocol_backend="external_ws"),
                    include_napcat=True)
        chk("E15-ext-nonap", "stop_napcat" not in calls, str(calls))
        chk("E15-ext-nollob", "stop_llonebot" not in calls, str(calls))
        chk("E15-ext-comps", "stop_agent" in calls and "stop_daemon" in calls,
            str(calls))
        calls.clear()
        S.power_off(base_cfg(), include_napcat=True)
        chk("E15-napcat-both", calls.count("stop_napcat") == 1
            and calls.count("stop_llonebot") == 1, str(calls))
        calls.clear()
        S.power_off(base_cfg(protocol_backend="llonebot"), include_napcat=True)
        chk("E15-llob-only", calls.count("stop_llonebot") == 1
            and "stop_napcat" not in calls, str(calls))
    finally:
        for n, v in orig.items():
            setattr(S, n, v)


# ---------------- E16：看门狗不探 6099 ----------------

def case_e16():
    set_main()
    rec = []
    orig = U.S.port_open

    def fake(port, *a, **k):
        rec.append(int(port))
        return False

    U.S.port_open = fake
    try:
        dp = free_port()
        C.save_app_config({"watchdog_enabled": True, "watchdog_interval": 120,
                           "protocol_backend": "external_ws", "daemon_port": dp})
        rec.clear()
        U._wd_check_once()
        chk("E16-ext-no6099", 6099 not in rec, str(rec))
        chk("E16-ext-daemon", dp in rec, str(rec))
        C.save_app_config({"protocol_backend": "napcat"})
        rec.clear()
        U._wd_check_once()
        chk("E16-napcat-6099", 6099 in rec, str(rec))
    finally:
        U.S.port_open = orig


# ---------------- E17：startup_port_error 对 external 跳过协议端端口 ----------------

def case_e17():
    P = free_port()
    cfg = base_cfg(dp=P, ws=P, protocol_backend="external_ws",
                   onebot_ws_url="ws://127.0.0.1:%d" % P)
    msg = S.startup_port_error(cfg, "daemon")
    chk("E17-ext-silent", msg == "", msg)
    cfg2 = base_cfg(dp=P, ws=P)
    msg2 = S.startup_port_error(cfg2, "daemon")
    chk("E17-napcat", "重复" in msg2 and "NapCat WS" in msg2, msg2)
    cfg3 = base_cfg(dp=P, ws=P, protocol_backend="llonebot",
                    llonebot_ws_port=P)
    msg3 = S.startup_port_error(cfg3, "daemon")
    chk("E17-llob", "重复" in msg3 and "LLOneBot" in msg3, msg3)


# ---------------- E18：ws_error_phrase 短语与 wait_external_ready 超时路径 ----------------

def case_e18():
    f = getattr(S, "ws_error_phrase", None)
    pairs = [("authentication", "协议端拒绝了连接（令牌不一致）"),
             ("refused", "协议端没有在运行"),
             ("handshake", "握手失败"),
             ("timeout", "连接超时"),
             ("tls", "证书校验失败"),
             ("config", "地址或令牌格式不对"),
             ("connection", "连接中断")]
    for kind, phrase in pairs:
        chk("E18-phrase-" + kind, callable(f) and f(kind) == phrase,
            f(kind) if callable(f) else "函数不存在")
    chk("E18-phrase-unknown", callable(f) and f("whatever") == "")
    chk("E18-phrase-nonstr", callable(f) and f(None) == ""
        and f(123) == "")
    # wait_external_ready：daemon 不在（端口关闭）→ 失败且文案如实说
    wf = getattr(S, "wait_external_ready", None)
    dp = free_port()
    t0 = time.time()
    ok, msg = wf({"daemon_port": dp}, wait_sec=2) if callable(wf) \
        else (None, "函数不存在")
    chk("E18-wait-fail", ok is False, "%s %s" % (ok, msg))
    chk("E18-wait-msg", "daemon" in str(msg), msg)
    chk("E18-wait-duration", time.time() - t0 < 8, "%.1fs" % (time.time() - t0))


# ---------------- E19：看门狗整机恢复在 external 下的结果文案（主会话补） ----------------

def case_e19():
    """scope=full 的恢复在 external 下没有 NapCat 可重启、也没有码可扫：
    成败按 power_on 发出的 component="external" 那条判，文案如实说；
    napcat 后端的判定与文案一个字不变。power_off / power_on / 通知都打桩。"""
    set_main()
    calls = []
    orig = (U.S.power_off, U.S.power_on, U._wd_notify_owner)
    saved = {k: U._wd_state.get(k) for k in ("busy", "last_full", "full_times")}

    def reset_wd():
        U._wd_state["busy"] = False
        U._wd_state["last_full"] = 0.0
        U._wd_state["full_times"] = []

    def fake_off(cfg, include_napcat=True, include_ui=False):
        calls.append(("power_off", include_napcat))
        return []

    U.S.power_off = fake_off
    U._wd_notify_owner = lambda cfg, text: calls.append(("notify", text))
    try:
        C.save_app_config({"protocol_backend": "external_ws"})
        cfg = C.load_app_config()
        U.S.power_on = lambda cfg, on_note=None: calls.append(("power_on",)) or [
            {"component": "daemon", "ok": True, "message": "daemon 已启动"},
            {"component": "external", "ok": True, "message": "外部协议端已连接，机器人登录完成"}]
        reset_wd()
        res = U._wd_recover(cfg, "full")
        chk("E19-ext-result 整机恢复在 external 下按 external 那条判成功、文案不提 NapCat 与扫码",
            res == "WS 半死：已重启组件并重连外部协议端（成功）", res)
        chk("E19-ext-calls 仍是先 power_off（含协议端一段）再 power_on、再通知主人",
            [c[0] for c in calls] == ["power_off", "power_on", "notify"]
            and calls[0][1] is True and calls[2][1].endswith(res), calls)
        calls.clear()
        U.S.power_on = lambda cfg, on_note=None: calls.append(("power_on",)) or [
            {"component": "external", "ok": False, "message": "外部协议端连接未就绪（等了 30 秒）"}]
        reset_wd()
        res2 = U._wd_recover(cfg, "full")
        chk("E19-ext-notready 连接未就绪时如实说不成功",
            res2 == "WS 半死：已重启组件并重连外部协议端（连接未就绪，看启动记录）", res2)
        calls.clear()
        C.save_app_config({"protocol_backend": "napcat"})
        U.S.power_on = lambda cfg, on_note=None: calls.append(("power_on",)) or [
            {"component": "napcat", "ok": True, "message": "NapCat 已就绪"}]
        reset_wd()
        res3 = U._wd_recover(C.load_app_config(), "full")
        chk("E19-napcat-result napcat 后端的判定与文案不变",
            res3 == "WS 半死：已整机重启 NapCat 与组件（成功）", res3)
    finally:
        U.S.power_off, U.S.power_on, U._wd_notify_owner = orig
        U._wd_state.update(saved)
        C.save_app_config({"protocol_backend": "napcat"})


# ---------------- E20：展示地址与启动日志行不带查询串、用户信息（独立审查 R1 / R2 后补） ----------------

def case_e20():
    SECRET = "SECRET-TOKEN-MUST-NOT-LEAK-26a"
    d = D.Daemon("ws://127.0.0.1:1", "", {}, ctl_port=0)
    d.ws = D.WSClient("ws://user:pw@203.0.113.7:9000/ws?access_token=" + SECRET, "")
    st = d.status()
    u = str(st.get("ws_url"))
    chk("E20-status-nosecret /status 的 ws_url 不带查询串与用户信息",
        u == "ws://203.0.113.7:9000/ws" and SECRET not in u and "user:pw" not in u, u)
    chk("E20-status-whole 整个 /status 应答里没有令牌",
        SECRET not in json.dumps(st, ensure_ascii=False), "")
    w = D.WSClient("ws://127.0.0.1:3001", "")
    chk("E20-plain 另两个后端的地址展示值与原值逐字节相同",
        w.safe_url == "ws://127.0.0.1:3001", w.safe_url)
    rec = getattr(D, "_ready_record", None)
    if not callable(rec):
        chk("E20-ready-plain 有 _ready_record（启动日志行的构造）", False, "函数不存在")
        return
    line = json.dumps(rec(4242, 39763, "ws://127.0.0.1:3001"), ensure_ascii=False)
    chk("E20-ready-plain 启动日志行里另两个后端的地址逐字节相同",
        '"ws_url": "ws://127.0.0.1:3001"' in line, line)
    line2 = json.dumps(rec(4242, 39763,
                           "wss://user:pw@example.com/x?access_token=" + SECRET),
                       ensure_ascii=False)
    chk("E20-ready-nosecret 启动日志行里没有查询串、用户信息与令牌",
        SECRET not in line2 and "user:pw" not in line2
        and '"ws_url": "wss://example.com/x"' in line2, line2)
    chk("E20-ready-bad 解析不了的地址在启动日志行里是空串",
        json.loads(json.dumps(rec(1, 2, "不是地址"))).get("ws_url") == "", "")


# ---------------- 收尾与跑器 ----------------

def cleanup():
    for srv, t in list(SUITE_SERVERS):
        try:
            srv.shutdown()
        except Exception:
            pass
        try:
            srv.server_close()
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
    try:
        guarded("E1", case_e1)
        guarded("E2", case_e2)
        guarded("E3", case_e3)
        guarded("E4", case_e4)
        guarded("E5", case_e5)
        guarded("E6", case_e6)
        guarded("E7", case_e7)
        guarded("E8", case_e8)
        guarded("E9", case_e9)
        guarded("E10", case_e10)
        guarded("E11", case_e11)
        guarded("E12", case_e12)
        guarded("E13", case_e13)
        guarded("E14", case_e14)
        guarded("E15", case_e15)
        guarded("E16", case_e16)
        guarded("E17", case_e17)
        guarded("E18", case_e18)
        guarded("E19", case_e19)
        guarded("E20", case_e20)
    finally:
        cleanup()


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


MUTATIONS = {
    "M1": {
        # ensure_napcat_config 去掉外部后端的跳过
        "files": [("qq_services.py",
                   '    if protocol_backend(cfg) == "external_ws":\n'
                   '        # 外部协议端：生成与采纳整段跳过（不比较、不写）——ws_token 里是',
                   '    if False and protocol_backend(cfg) == "external_ws":\n'
                   '        # 外部协议端：生成与采纳整段跳过（不比较、不写）——ws_token 里是')],
        "expect": ["E8-ext-token"],
    },
    "M2": {
        # /api/napcat-token-sync 去掉拦截
        "files": [("qq_admin_ui.py",
                   '            if S.protocol_backend(C.load_app_config()) == "external_ws":',
                   '            if False and S.protocol_backend(C.load_app_config()) == "external_ws":')],
        "expect": ["E9-ext-ok", "E9-ext-msg"],
    },
    "M3": {
        # external_ws 下 ensure_daemon 仍调 ensure_ws_token（生成随机令牌）
        "files": [("qq_services.py",
                   '            ws_token = read_token_file("ws_token")',
                   '            ws_token = ensure_ws_token()')],
        "expect": ["E7c-token", "E7c-file"],
    },
    "M4": {
        # _media_uri 把 8 MiB 上限判断去掉
        "files": [("qq_daemon.py",
                   '                if os.path.getsize(p) <= 8 * 1024 * 1024:',
                   '                if True:')],
        "expect": ["E10-over"],
    },
    "M5": {
        # power_on 在 external_ws 下仍走 napcat 路径（预检 + start_napcat）
        "files": [("qq_services.py",
                   '    if protocol_backend(cfg) == "external_ws":\n'
                   '        dmsg, amsg = ensure_daemon(cfg), ensure_agent(cfg)',
                   '    if False and protocol_backend(cfg) == "external_ws":\n'
                   '        dmsg, amsg = ensure_daemon(cfg), ensure_agent(cfg)')],
        "expect": ["E14-ext-nap", "E14-ext-note"],
    },
    "M6": {
        # protocol_media_mode 的 auto 对 external_ws 返回 file
        "files": [("qq_services.py",
                   '    return "base64" if protocol_backend(cfg) == "external_ws" else "file"',
                   '    return "file" if protocol_backend(cfg) == "external_ws" else "file"')],
        "expect": ["E5-auto-ext", "E7b-media"],
    },
    "M7": {
        # onebot_ws_url_error 允许带用户信息
        "files": [("qq_common.py",
                   '    if p.username is not None or p.password is not None:',
                   '    if False and (p.username is not None or p.password is not None):')],
        "expect": ["E2-bad-userinfo"],
    },
    "M8": {
        # 看门狗整机恢复在 external 下仍按 napcat 那条判、仍说 NapCat 与扫码
        "files": [("qq_admin_ui.py",
                   '            if S.protocol_backend(cfg) == "external_ws":\n'
                   '                # 外部协议端不在本机：整机恢复只重启本程序组件、重连外部地址',
                   '            if False and S.protocol_backend(cfg) == "external_ws":\n'
                   '                # 外部协议端不在本机：整机恢复只重启本程序组件、重连外部地址')],
        "expect": ["E19-ext-result"],
    },
    "M9": {
        # 应答里没有 url 时不再退到原始地址（协议端只回远端路径时取图必然失败）
        "files": [("qq_daemon.py",
                   '            if not u2:\n'
                   '                u2 = u\n',
                   '            if not u2:\n'
                   '                return {"ok": False, "error": "MUT M9"}\n')],
        "expect": ["E13-origurl"],
    },
    "M10": {
        # 不认应答里的 base64 内容
        "files": [("qq_daemon.py",
                   '            if isinstance(b64, str) and b64:',
                   '            if False and isinstance(b64, str) and b64:')],
        "expect": ["E13-b64"],
    },
    "M11": {
        # 去掉整次下载的总时限
        "files": [("qq_daemon.py",
                   '                    if time.time() > deadline:\n'
                   '                        return None, "图片下载超时"',
                   '                    if False and time.time() > deadline:\n'
                   '                        return None, "图片下载超时"')],
        "expect": ["E13-drip"],
    },
    "M12": {
        # 读法改回「等凑满再回」：滴灌时时限判断落不到每一轮上
        "files": [("qq_daemon.py",
                   '                    chunk = resp.read1(65536)',
                   '                    chunk = resp.read(65536)')],
        "expect": ["E13-drip"],
    },
    "M13": {
        # 展示地址把查询串带回来（独立审查的自选变异 RA：改坏后 152 条全绿）
        "files": [("qq_daemon.py",
                   '        return "%s://%s%s" % (p.scheme, netloc, p.path)',
                   '        return "%s://%s%s%s" % (p.scheme, netloc, p.path, '
                   '(("?" + p.query) if p.query else ""))')],
        "expect": ["E20-status-nosecret", "E20-status-whole"],
    },
    "M14": {
        # 启动日志行改回打原始地址（独立审查 R1）
        "files": [("qq_daemon.py",
                   '            "ws_url": WSClient._safe_url_of(ws_url) or "", "data_dir": DATA_DIR}',
                   '            "ws_url": ws_url, "data_dir": DATA_DIR}')],
        "expect": ["E20-ready-nosecret"],
    },
    "M15": {
        # 异常网去掉 TypeError（主机名里混进空字节时解析函数抛的是它）
        "files": [("qq_daemon.py",
                   '        except (OSError, ValueError, TypeError) as e:',
                   '        except (OSError, ValueError) as e:')],
        "expect": ["E13-nullbyte"],
    },
    "M16": {
        # QQ 图床的链接不再直接说明原因（白跑一趟）
        "files": [("qq_daemon.py",
                   '            if "multimedia.nt.qq.com" in u2:\n'
                   '                # QQ 图床的链接带 rkey 签名',
                   '            if False and "multimedia.nt.qq.com" in u2:\n'
                   '                # QQ 图床的链接带 rkey 签名')],
        "expect": ["E13-qqcdn"],
    },
}


def _close_log_handlers():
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


def main():
    print("# 被测 scripts：%s" % SCRIPTS)
    print("# 临时隔离目录：%s" % _TMP)
    code = 0
    try:
        code = _main()
    finally:
        cleanup()
        _close_log_handlers()
        shutil.rmtree(_TMP, ignore_errors=True)
        print("# 临时目录已清理: exists=%s" % os.path.exists(_TMP))
    return code


def _main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 M1..M16）" % args.mutate)
            return 2
        dst = os.path.join(_TMP, "mut_%s" % args.mutate)
        shutil.copytree(SCRIPTS, dst,
                        ignore=shutil.ignore_patterns("__pycache__"))
        for fname, old, new in mut["files"]:
            p = os.path.join(dst, fname)
            # 通用换行读写：锚点片段按 \n 匹配；变异副本是临时产物，统一 LF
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

    run_suite()
    if args.base:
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


if __name__ == "__main__":
    sys.exit(main())
