# -*- coding: utf-8 -*-
"""冒烟：健康探测接口（WP-24）——三个服务各两条免令牌路由 /health/live、/health/identity。

钉住的不变量：
  - /health/live 只回 ok/service/pid 三键；/health/identity 成功只回四键（多 proof）；
    应答里不含令牌、数据目录路径、账号信息。
  - 身份证明＝HMAC-SHA256(令牌, "<kind>:<nonce>:<pid>:<数据目录>")，与
    qq_common.service_proof 逐字节一致；nonce 必须是 32 位小写十六进制。
  - 两道闸：Host 必须是回环地址；带 Origin 一律 403。
  - 令牌为空：identity 503 且应答无 proof，live 仍 200。
  - 原有路由鉴权不变（无令牌 / 错令牌仍 401）。
  - 三个 do_GET 源码里 health_response 的调用出现在鉴权调用之前（静态断言）。

场景 H1–H10 对三个服务（daemon / agent / ui）各跑一遍，每条断言一行。
在进程内起真的 CtlServer / AdminServer / UiHandler（127.0.0.1 现取端口），
用 http.client 发请求；全离线，QQBOT_DATA_DIR 在 import 被测模块前指到一次性
临时目录（名字带 qqbot_health_iso_），不连生产端口 3001/39763/39764/39765，
跑完删临时目录、收干净服务线程。

用法：
  python BOT_REPORTS/_smoke_health_routes.py [--scripts <被测 scripts 目录>]
                                            [--base <基线 scripts 目录>]
                                            [--mutate M1..M8]
  缺省对仓库 scripts 跑，全绿退出 0。--base 指向旧代码导出目录时另起子进程对
  旧代码跑同一套断言（应当红：旧代码没有这两条路由），红条数与编号原样转发。
  --mutate 在被测目录的临时副本上用「全文唯一的精确文本片段 → 替换」改坏一处
  实现（出现 0 次或多次都算没应用），再起子进程跑全套，列出哪条断言抓住、
  有没有逃逸。变异副本统一 LF，均为临时产物。
"""
import argparse
import ast
import http.client
import http.server
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测的 scripts 目录（仓库当前版或任意导出副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（git archive 导出副本）；给了才另起子进程对照")
ap.add_argument("--mutate", default="",
                help="M1..M8：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

sys.dont_write_bytecode = True
SCRIPTS = os.path.abspath(args.scripts)
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块前生效：DATA_DIR 等常量在 import 时定死）
_TMP = tempfile.mkdtemp(prefix="qqbot_health_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_daemon as D  # noqa: E402
import qq_bot_agent as A  # noqa: E402
import qq_admin_ui as U  # noqa: E402

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)[:200]) if (extra and not cond) else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)


CTL_TOKEN = "smoke-fake-ctl-token-wp24"
ADM_TOKEN = "smoke-fake-admin-token-wp24"
UIT_TOKEN = "smoke-fake-ui-token-wp24"
TOKEN_OF = {"daemon": CTL_TOKEN, "agent": ADM_TOKEN, "ui": UIT_TOKEN}

NONCE_OK = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
NONCE2 = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
BAD_NONCES = (("短", "abcd1234"),
              ("大写", "A1B2C3D4E5F60718293A4B5C6D7E8F90"),
              ("杂符", "g1" * 16),
              ("缺失", None))

BODIES = []   # /health/* 应答原文（H8 断言用）


def http_get(port, path, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers=dict(headers or {}))
        r = conn.getresponse()
        body = r.read()
        if path.startswith("/health"):
            BODIES.append(body)
        return r.status, body
    finally:
        conn.close()


def jobj(body):
    return json.loads(body.decode("utf-8"))


class FakeCtlDaemon:
    """CtlHandler 需要的最小替身：ctl_token；鉴权失败路径不触及其它方法。"""

    def __init__(self, token):
        self.ctl_token = token
        self.lock = threading.Lock()
        self.quiet_until = 0


def guarded(caseid, fn):
    """单个用例抛异常（如旧代码没有这些名字）记一条 FAIL，不拖垮整套。"""
    try:
        fn()
    except Exception as e:
        chk("%s 执行抛异常" % caseid, False, repr(e)[:200])


# ----------------------------------------------------------------- 用例构造
def case_live(svc, port, kind):
    def run():
        st, body = http_get(port, "/health/live")
        chk("H1.%s live 状态码200" % svc, st == 200, (st, body[:80]))
        obj = jobj(body)
        keys = set(obj) if isinstance(obj, dict) else None
        chk("H1.%s live 恰好三键" % svc,
            keys == {"ok", "service", "pid"}, keys)
        chk("H1.%s live service=%s" % (svc, kind),
            isinstance(obj, dict) and obj.get("service") == kind,
            obj.get("service") if isinstance(obj, dict) else obj)
        chk("H1.%s live pid=服务进程" % svc,
            isinstance(obj, dict) and obj.get("pid") == os.getpid(),
            obj.get("pid") if isinstance(obj, dict) else obj)
    return run


def case_identity(svc, port, kind, token):
    def run():
        st, body = http_get(port, "/health/identity?nonce=" + NONCE_OK)
        chk("H2.%s identity 状态码200" % svc, st == 200, (st, body[:80]))
        obj = jobj(body)
        keys = set(obj) if isinstance(obj, dict) else None
        chk("H2.%s identity 恰好四键" % svc,
            keys == {"ok", "service", "pid", "proof"}, keys)
        want = C.service_proof(token, kind, NONCE_OK,
                               obj.get("pid") if isinstance(obj, dict) else 0)
        chk("H2.%s proof=service_proof(令牌,kind,nonce,pid)" % svc,
            isinstance(obj, dict) and obj.get("proof") == want,
            (obj.get("proof"), want) if isinstance(obj, dict) else obj)
        st2, body2 = http_get(port, "/health/identity?nonce=" + NONCE2)
        obj2 = jobj(body2)
        chk("H2b.%s 不同nonce的proof不同" % svc,
            isinstance(obj, dict) and isinstance(obj2, dict)
            and obj2.get("proof") and obj.get("proof") != obj2.get("proof"),
            "两 nonce 的 proof 相同"
            if isinstance(obj, dict) and obj.get("proof") == obj2.get("proof")
            else obj2.get("proof"))
    return run


def case_bad_nonce(svc, port):
    def run():
        for tag, nz in BAD_NONCES:
            path = "/health/identity" + (("?nonce=" + nz) if nz else "")
            st, body = http_get(port, path)
            ok = st == 400
            try:
                ok = ok and jobj(body).get("ok") is False
            except Exception:
                ok = False
            chk("H3.%s-%s nonce不合法回400" % (svc, tag), ok, (st, body[:80]))
    return run


def case_gate_host(svc, port):
    def run():
        st, body = http_get(port, "/health/live",
                            headers={"Host": "example.test"})
        chk("H4.%s Host非回环403" % svc, st == 403, (st, body[:80]))
        # DNS 重绑定的教科书形态：以回环地址开头的攻击域名（主会话 12-16 补：
        # 独立审查把白名单的全串匹配弱化成前缀匹配后，75 条断言一条没红）
        for tag, host in (("前缀域名", "127.0.0.1.evil.com"),
                          ("localhost前缀域名", "localhost.evil.com"),
                          ("尾点", "127.0.0.1."),
                          ("补零写法", "127.0.0.01")):
            st, body = http_get(port, "/health/live", headers={"Host": host})
            chk("H4b.%s-%s 403" % (svc, tag), st == 403, (st, body[:80]))
    return run


def case_gate_origin(svc, port):
    def run():
        st, body = http_get(port, "/health/live",
                            headers={"Origin": "http://evil.example"})
        chk("H5.%s 带Origin403" % svc, st == 403, (st, body[:80]))
        # 头存在但值为空也算「带」（主会话 12-16 补：实现原先只看值真不真）
        st, body = http_get(port, "/health/live", headers={"Origin": ""})
        chk("H5b.%s Origin头存在但值为空也403" % svc, st == 403, (st, body[:80]))
        st, body = http_get(port, "/health/live", headers={"origin": "null"})
        chk("H5c.%s Origin写成null也403" % svc, st == 403, (st, body[:80]))
    return run


def case_empty_token(svc, port, kind):
    def run():
        st, body = http_get(port, "/health/live")
        ok = st == 200
        try:
            ok = ok and set(jobj(body)) == {"ok", "service", "pid"}
        except Exception:
            ok = False
        chk("H6.%s 空令牌live仍200三键" % svc, ok, (st, body[:80]))
        st, body = http_get(port, "/health/identity?nonce=" + NONCE_OK)
        chk("H6.%s 空令牌identity503" % svc, st == 503, (st, body[:80]))
        try:
            obj = jobj(body)
        except Exception:
            obj = None
        chk("H6.%s 503应答无proof" % svc,
            isinstance(obj, dict) and "proof" not in obj, obj)
    return run


def case_auth_regression(svc, port, path, header):
    def run():
        st, _ = http_get(port, path)
        chk("H7.%s 无令牌%s仍401" % (svc, path), st == 401, st)
        st, _ = http_get(port, path, headers={header: "wrong-" + CTL_TOKEN})
        chk("H7.%s 错令牌%s仍401" % (svc, path), st == 401, st)
    return run


def case_h8():
    blob = b"".join(BODIES).decode("utf-8", "replace")
    low = blob.lower()
    chk("H8 应答不含任何令牌",
        all(t not in blob for t in (CTL_TOKEN, ADM_TOKEN, UIT_TOKEN)),
        [t for t in (CTL_TOKEN, ADM_TOKEN, UIT_TOKEN) if t in blob])
    real = os.path.normcase(os.path.realpath(_TMP))
    # JSON 应答里的反斜杠是转义过的（\\），原样与转义形都要查
    chk("H8 应答不含数据目录路径",
        all(s not in blob for s in (_TMP, real,
                                    real.replace("\\", "\\\\"),
                                    real.replace("\\", "/"))),
        "出现了数据目录路径")
    chk("H8 应答无账号类字段",
        all(w not in low for w in ("user_id", "nickname", "owner_qq", "account")),
        "出现了账号类字段")


def do_get_segment(src_path, cls):
    src = io.open(src_path, "r", encoding="utf-8").read()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls:
            for f in node.body:
                if isinstance(f, ast.FunctionDef) and f.name == "do_GET":
                    return "\n".join(src.splitlines()[f.lineno - 1:f.end_lineno])
    return ""


def case_order(svc, src_path, cls):
    def run():
        seg = do_get_segment(src_path, cls)
        hp = seg.find("health_response(")
        poss = [p for p in (seg.find("_check_token("), seg.find("_authed("))
                if p >= 0]
        auth = min(poss) if poss else -1
        chk("H9.%s health_response调用在鉴权之前" % svc,
            hp >= 0 and auth >= 0 and hp < auth, (hp, auth))
    return run


def case_h10():
    t1 = C.service_proof("fake-h10-token", "daemon", NONCE_OK, 1)
    chk("H10 同输入两次结果相同",
        t1 == C.service_proof("fake-h10-token", "daemon", NONCE_OK, 1))
    chk("H10 不同token结果不同",
        t1 != C.service_proof("fake-h10-token2", "daemon", NONCE_OK, 1))
    chk("H10 不同kind结果不同",
        t1 != C.service_proof("fake-h10-token", "agent", NONCE_OK, 1))
    chk("H10 不同nonce结果不同",
        t1 != C.service_proof("fake-h10-token", "daemon", NONCE2, 1))
    chk("H10 不同pid结果不同",
        t1 != C.service_proof("fake-h10-token", "daemon", NONCE_OK, 2))
    # 数据目录绑进被签正文：不同数据目录的实例证明不可互换（主会话 12-16 补：
    # 独立审查把目录从正文里去掉后，75 条断言一条没红）
    orig_dir = C.DATA_DIR
    try:
        C.DATA_DIR = os.path.join(orig_dir, "另一个数据目录")
        chk("H10 不同数据目录结果不同",
            t1 != C.service_proof("fake-h10-token", "daemon", NONCE_OK, 1))
    finally:
        C.DATA_DIR = orig_dir
    chk("H10 64位小写十六进制", bool(re.fullmatch(r"[0-9a-f]{64}", t1)), t1[:80])


# ----------------------------------------------------------------- 起服务
def start(srvs, srv):
    t = threading.Thread(target=srv.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    srvs.append((srv, t))
    return srv.server_address[1]


def run_suite():
    srvs = []
    restores = []
    try:
        d = D.CtlServer(("127.0.0.1", 0), D.CtlHandler)
        d.daemon = FakeCtlDaemon(CTL_TOKEN)
        a = A.AdminServer(("127.0.0.1", 0), A.AdminHandler)
        u = http.server.ThreadingHTTPServer(("127.0.0.1", 0), U.UiHandler)
        u.daemon_threads = True
        orig_ui_token = U.ui_token
        U.ui_token = lambda: UIT_TOKEN
        A._ADMIN_TOKEN["t"] = ADM_TOKEN
        restores.append(lambda: A._ADMIN_TOKEN.__setitem__("t", ""))
        restores.append(lambda: setattr(U, "ui_token", orig_ui_token))
        dp = start(srvs, d)
        gp = start(srvs, a)
        up = start(srvs, u)

        for svc, port, kind, path, header in (
                ("daemon", dp, "daemon", "/status", "X-QQBot-Token"),
                ("agent", gp, "agent", "/admin/status", "X-QQBot-Token"),
                ("ui", up, "ui", "/api/daemon-status", "X-UI-Token")):
            guarded("H1." + svc, case_live(svc, port, kind))
            guarded("H2." + svc, case_identity(svc, port, kind, TOKEN_OF[svc]))
            guarded("H3." + svc, case_bad_nonce(svc, port))
            guarded("H4." + svc, case_gate_host(svc, port))
            guarded("H5." + svc, case_gate_origin(svc, port))
            guarded("H7." + svc, case_auth_regression(svc, port, path, header))

        # H6：令牌为空。daemon 用空 ctl_token 另起一个实例；agent / ui 临时翻空
        d2 = D.CtlServer(("127.0.0.1", 0), D.CtlHandler)
        d2.daemon = FakeCtlDaemon("")
        guarded("H6.daemon",
                case_empty_token("daemon", start(srvs, d2), "daemon"))
        A._ADMIN_TOKEN["t"] = ""
        try:
            guarded("H6.agent", case_empty_token("agent", gp, "agent"))
        finally:
            A._ADMIN_TOKEN["t"] = ADM_TOKEN
        U.ui_token = lambda: ""
        try:
            guarded("H6.ui", case_empty_token("ui", up, "ui"))
        finally:
            U.ui_token = lambda: UIT_TOKEN

        guarded("H8", case_h8)
        guarded("H9.daemon", case_order(
            "daemon", os.path.join(SCRIPTS, "qq_daemon.py"), "CtlHandler"))
        guarded("H9.agent", case_order(
            "agent", os.path.join(SCRIPTS, "qq_bot_agent.py"), "AdminHandler"))
        guarded("H9.ui", case_order(
            "ui", os.path.join(SCRIPTS, "qq_admin_ui.py"), "UiHandler"))
        guarded("H10", case_h10)
    finally:
        for f in restores:
            try:
                f()
            except Exception:
                pass
        for s, t in srvs:
            try:
                s.shutdown()
            except Exception:
                pass
            try:
                s.server_close()
            except Exception:
                pass


# ----------------------------------------------------------------- 变异
MUTATIONS = {
    "M1": {
        # 去掉 Host / Origin 两道闸
        "files": [("qq_common.py",
                   '    if not local_request_only(headers):\n'
                   '        return (403, {"ok": False, "error": "forbidden"})\n',
                   '    if False:  # MUT M1：去掉 Host / Origin 两道闸\n'
                   '        return (403, {"ok": False, "error": "forbidden"})\n')],
        "expect": ["H4.daemon", "H4.agent", "H4.ui",
                   "H5.daemon", "H5.agent", "H5.ui"],
    },
    "M2": {
        # 证明不绑定 nonce（重放任意 nonce 都拿到同一个 proof）
        "files": [("qq_common.py",
                   '    payload = "%s:%s:%s:%s" % (kind, nonce, pid, directory)\n',
                   '    payload = "%s:%s:%s:%s" % (kind, "0" * 32, pid, directory)'
                   '  # MUT M2：证明不绑定 nonce\n')],
        "expect": ["H2b.daemon", "H2b.agent", "H2b.ui", "H10"],
    },
    "M3": {
        # 去掉 nonce 格式检查
        "files": [("qq_common.py",
                   '    if not re.fullmatch(r"[0-9a-f]{32}", nonce):\n'
                   '        return (400, {"ok": False, "error": "bad nonce"})\n',
                   '    if False:  # MUT M3：去掉 nonce 格式检查\n'
                   '        return (400, {"ok": False, "error": "bad nonce"})\n')],
        "expect": ["H3.daemon-短", "H3.daemon-大写", "H3.daemon-杂符",
                   "H3.daemon-缺失", "H3.agent-短", "H3.agent-大写",
                   "H3.agent-杂符", "H3.agent-缺失",
                   "H3.ui-短", "H3.ui-大写", "H3.ui-杂符", "H3.ui-缺失"],
    },
    "M4": {
        # 把 health_response 挪到鉴权之后（三个 do_GET 各挪一次）
        "files": [
            ("qq_daemon.py",
             '        import qq_common as _C\n'
             '        hr = _C.health_response("daemon", self.path, self.headers,\n'
             '                                self.daemon.ctl_token)\n'
             '        if hr is not None:\n'
             '            return self._reply(hr[0], hr[1])\n'
             '        if not self._check_token():\n'
             '            return self._reply(401, {"ok": False, "error": "token 校验失败"})\n',
             '        if not self._check_token():\n'
             '            return self._reply(401, {"ok": False, "error": "token 校验失败"})\n'
             '        import qq_common as _C\n'
             '        hr = _C.health_response("daemon", self.path, self.headers,\n'
             '                                self.daemon.ctl_token)  # MUT M4：挪到鉴权之后\n'
             '        if hr is not None:\n'
             '            return self._reply(hr[0], hr[1])\n'),
            ("qq_bot_agent.py",
             '        hr = C.health_response("agent", self.path, self.headers,\n'
             '                               _ADMIN_TOKEN.get("t"))\n'
             '        if hr is not None:\n'
             '            return self._reply(hr[0], hr[1])\n'
             '        u = urllib.parse.urlsplit(self.path)\n'
             '        if not self._authed():\n'
             '            return self._reply(401, {"ok": False, "error": "unauthorized"})\n',
             '        u = urllib.parse.urlsplit(self.path)\n'
             '        if not self._authed():\n'
             '            return self._reply(401, {"ok": False, "error": "unauthorized"})\n'
             '        hr = C.health_response("agent", self.path, self.headers,\n'
             '                               _ADMIN_TOKEN.get("t"))  # MUT M4：挪到鉴权之后\n'
             '        if hr is not None:\n'
             '            return self._reply(hr[0], hr[1])\n'),
            ("qq_admin_ui.py",
             '        hr = C.health_response("ui", self.path, self.headers, ui_token())\n'
             '        if hr is not None:\n'
             '            return self._reply(hr[0], hr[1])\n'
             '        u = urllib.parse.urlsplit(self.path)\n'
             '        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}\n'
             '        if u.path == "/" or u.path == "/index.html":\n'
             '            return self._html(str(q.get("tk") or ""),\n'
             '                              inline=str(q.get("inline") or "").lower()\n'
             '                              in ("1", "true"))\n'
             '        if u.path == "/app-icon.png":\n'
             '            p = _app_icon_png()\n'
             '            if not p:\n'
             '                return self._reply(404, {"ok": False, "error": "not found"})\n'
             '            try:\n'
             '                raw = pathlib.Path(p).read_bytes()\n'
             '            except OSError:\n'
             '                return self._reply(404, {"ok": False, "error": "not found"})\n'
             '            return self._reply_bytes("image/png", raw, cache_control="no-store")\n'
             '        if not self._authed(u, q):\n'
             '            return self._reply(401, {"ok": False, "error": "unauthorized"})\n',
             '        u = urllib.parse.urlsplit(self.path)\n'
             '        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}\n'
             '        if u.path == "/" or u.path == "/index.html":\n'
             '            return self._html(str(q.get("tk") or ""),\n'
             '                              inline=str(q.get("inline") or "").lower()\n'
             '                              in ("1", "true"))\n'
             '        if u.path == "/app-icon.png":\n'
             '            p = _app_icon_png()\n'
             '            if not p:\n'
             '                return self._reply(404, {"ok": False, "error": "not found"})\n'
             '            try:\n'
             '                raw = pathlib.Path(p).read_bytes()\n'
             '            except OSError:\n'
             '                return self._reply(404, {"ok": False, "error": "not found"})\n'
             '            return self._reply_bytes("image/png", raw, cache_control="no-store")\n'
             '        if not self._authed(u, q):\n'
             '            return self._reply(401, {"ok": False, "error": "unauthorized"})\n'
             '        hr = C.health_response("ui", self.path, self.headers, ui_token())'
             '  # MUT M4：挪到鉴权之后\n'
             '        if hr is not None:\n'
             '            return self._reply(hr[0], hr[1])\n'),
        ],
        "expect": ["H1.daemon", "H1.agent", "H1.ui",
                   "H9.daemon", "H9.agent", "H9.ui"],
    },
    "M5": {
        # /health/live 多回一个键（数据目录）
        "files": [("qq_common.py",
                   '        return (200, {"ok": True, "service": kind, "pid": pid})\n',
                   '        return (200, {"ok": True, "service": kind, "pid": pid,\n'
                   '                      "data_dir": os.path.normcase('
                   'os.path.realpath(DATA_DIR))})  # MUT M5：多回一个键\n')],
        "expect": ["H1.daemon", "H1.agent", "H1.ui", "H8"],
    },
    "M6": {
        # Origin 闸只看值真不真：空值的 Origin 头被放进来（主会话 12-16 补）
        "files": [("qq_common.py",
                   '    return "Origin" not in headers\n',
                   '    return not headers.get("Origin")  # MUT M6：空值的 Origin 放行\n')],
        "expect": ["H5b.daemon", "H5b.agent", "H5b.ui"],
    },
    "M7": {
        # Host 白名单从全串匹配弱化成前缀匹配：127.0.0.1.evil.com 这类攻击域名被放进来
        "files": [("qq_common.py",
                   '    if not re.fullmatch(r"(?:127\\.0\\.0\\.1|localhost|\\[::1\\])(?::\\d{1,5})?", host):\n',
                   '    if not re.match(r"(?:127\\.0\\.0\\.1|localhost|\\[::1\\])(?::\\d{1,5})?", host):  # MUT M7：前缀匹配\n')],
        "expect": ["H4b.daemon-前缀域名", "H4b.agent-前缀域名", "H4b.ui-前缀域名"],
    },
    "M8": {
        # 数据目录不进被签正文：不同数据目录实例的证明可以互换
        "files": [("qq_common.py",
                   '    payload = "%s:%s:%s:%s" % (kind, nonce, pid, directory)\n',
                   '    payload = "%s:%s:%s:%s" % (kind, nonce, pid, "")  # MUT M8：数据目录不进被签正文\n')],
        # 预期名单里写的是断言 id（FAIL 行的第一个词）：这一组用例的 id 都是 H10
        "expect": ["H10"],
    },
}


def run_child(scripts_dir, timeout=300):
    """在子进程里对另一份 scripts 跑全套断言，回 (PASS 行数, FAIL 名单, 原始输出)。"""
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
    return passes, fails0, (r.stdout or ""), (r.stderr or "")


def _close_module_log_handles():
    """qq_bot_agent 在模块级给 usage_log.jsonl 挂了 FileHandler；句柄开着
    Windows 删不掉临时目录，收尾时先关掉。"""
    lg = getattr(A, "_usage_log", None)
    if lg is None:
        return
    for h in list(lg.handlers):
        try:
            h.close()
        except Exception:
            pass
        try:
            lg.removeHandler(h)
        except Exception:
            pass


def main():
    print("# 被测 scripts：%s" % SCRIPTS)
    print("# 临时隔离目录：%s" % _TMP)
    code = 0
    try:
        code = _main()
    finally:
        _close_module_log_handles()
        shutil.rmtree(_TMP, ignore_errors=True)
        print("# 临时目录已清理: exists=%s" % os.path.exists(_TMP))
    return code


def _main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 M1..M8）" % args.mutate)
            return 2
        dst = os.path.join(_TMP, "mut_%s" % args.mutate)
        shutil.copytree(SCRIPTS, dst,
                        ignore=shutil.ignore_patterns("__pycache__"))
        for fname, old, new in mut["files"]:
            p = os.path.join(dst, fname)
            # 通用换行读写：锚点片段按 \n 匹配；变异副本是临时产物，统一 LF
            s = io.open(p, "r", encoding="utf-8").read()
            n = s.count(old)
            if n != 1:
                # 锚点必须全文唯一：找不到或出现多次都不算「变异已应用」
                print("FAIL 变异%s 应用失败：锚点在 %s 里出现 %d 次（要求恰好 1 次）"
                      % (args.mutate, fname, n))
                return 2
            s = s.replace(old, new, 1)
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(s)
        try:
            passes, fails0, _out, err = run_child(dst)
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
            bpass, bfails, _out, berr = run_child(args.base)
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
