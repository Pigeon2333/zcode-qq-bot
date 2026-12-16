# -*- coding: utf-8 -*-
"""冒烟：组件身份证明（客户端）与启动前端口预检（WP-25）。

钉住的不变量：
  - identify_component(kind, port) 三态：ours / other / None。第 1 步身份证明走
    免令牌路由 /health/identity（nonce 一次一换，proof=qq_common.service_proof），
    proof 对得上还要核对「应答 pid 在监听这个端口的进程里」（防本机中继）；
    第 2 步命令行指纹（脚本名 / --service 服务名，精确到路径最后一段）认出
    旧版本组件与本机挂了但占着端口的自己人。
  - identify_component 从头到尾不发令牌：探测请求里从来没有 X-QQBot-Token /
    X-UI-Token，两把令牌的值也不出现在任何请求里（P3b）。
  - ensure_* 不再把「端口可连」当成「已在运行」：被不相干程序占用报
    「已被其它程序占用」；端口上是另一个数据目录的实例报「另一个实例」且
    stop/_force_stop 都不去动它；端口配重与绑不上在拉起前就报；
    等新进程自证身份而不是只等端口通。
  - 现有成功 / 失败 / 已在运行文案逐字节不变（新文案只出现在新的情形里）。
  - 组件已在运行这条常用路径走快速端口查询（系统监听表，毫秒级），不退回
    PowerShell 慢查询（P6-againfast）；快速查询的结果与慢查询一致、表的行结构
    靠自校准认出来（P14）。
  - POST /api/power/on：协议端端口通 + daemon/agent 身份是 ours 才回
    「机器人已在运行，无需重复启动」。

用例 P1-P14（含 P3b、P6b），每条断言一行。变异 M1-M13 用「全文唯一的精确
文本片段 → 替换」在被测目录副本上改坏一处实现（出现 0 次或多次都算没应用），
逐个看哪条断言抓住、有没有逃逸；预期名单按 FAIL 行的第一个词（断言 id）。

隔离：QQBOT_DATA_DIR 在 import 被测模块前指到一次性临时目录（名字带
qqbot_identity_iso_）；端口一律现取空闲端口，绝不碰 3001/39763/39764/39765；
假组件一律是本冒烟自己起的子进程 / 线程（收尾按 Popen 句柄收干净，进程存活
用 poll / qq_proctree，不用 taskkill / tasklist）；全离线零外联。
用法：
  python BOT_REPORTS/_smoke_component_identity.py
      [--scripts <被测 scripts 目录>] [--base <基线导出目录>] [--mutate M1..M13]
  --base 另起子进程对旧代码跑同一套断言（应当红），红条数与编号原样转发；
  --mutate 在被测目录的临时副本上改坏一处实现再起子进程跑全套。
"""
import argparse
import base64
import http.client
import http.server
import json
import os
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
                help="M1..M13：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

sys.dont_write_bytecode = True
SCRIPTS = os.path.abspath(args.scripts)
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块前生效：DATA_DIR 等常量在 import 时定死）
_TMP = tempfile.mkdtemp(prefix="qqbot_identity_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_services as S  # noqa: E402

# 假令牌（明显是假的字符串；P3b 断言它们绝不出现在任何请求里）
CTL_TOKEN = "smoke-fake-ctl-token-wp25"
UI_TOKEN = "smoke-fake-ui-token-wp25"
OTHER_TOKEN = "smoke-fake-OTHER-datadir-token-wp25"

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


def port_open(port):
    try:
        s = socket.create_connection(("127.0.0.1", int(port)), timeout=0.6)
        s.close()
        return True
    except OSError:
        return False


def wait_until(fn, timeout, step=0.25):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(step)
    return bool(fn())


def base_cfg(dp=None, ap_=None, up=None, ws=None, **extra):
    cfg = {"daemon_port": dp if dp is not None else free_port(),
           "agent_admin_port": ap_ if ap_ is not None else free_port(),
           "ui_port": up if up is not None else free_port(),
           "napcat_ws_port": ws if ws is not None else free_port()}
    cfg.update(extra)
    return cfg


# ---------------- 假 HTTP 服务（记录收到的全部请求头，P3b 用） ----------------
FAKE_RECORDS = []          # {"tag","method","path","headers"(小写键)}
SUITE_SERVERS = []         # (ThreadingHTTPServer, thread)
SUITE_PROCS = []           # 自己 Popen 的子进程
SUITE_SOCKS = []           # 占位用 socket
SUITE_EXTRAS = []          # 带 close() 的其它物件（中继等）
P3_LOG = os.path.join(_TMP, "p3_headers.jsonl")
P5_LOG = os.path.join(_TMP, "p5_headers.jsonl")


class _FakeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def _record(self):
        FAKE_RECORDS.append({
            "tag": getattr(self.server, "fake_tag", "?"),
            "method": self.command, "path": self.path,
            "headers": {str(k).lower(): str(v)
                        for k, v in self.headers.items()}})

    def _answer(self):
        if getattr(self.server, "fake_mode", "json200") == "json200":
            body = json.dumps({"hello": "world"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self):
        self._record()
        self._answer()

    def do_POST(self):
        # 回包前读完请求体（通用规矩）
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
        except Exception:
            pass
        self._record()
        self._answer()


def _start_fake_server(tag, mode, port=0):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", int(port)), _FakeHandler)
    srv.daemon_threads = True
    srv.fake_tag = tag
    srv.fake_mode = mode
    t = threading.Thread(target=srv.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    SUITE_SERVERS.append((srv, t))
    return srv, srv.server_address[1]


def _relayed(tag, mode):
    return _start_fake_server(tag, mode)


# ---------------- 假组件子进程（命令行最后一段是本组件的脚本名） ----------------
# 用法：python -c <CHILD_CODE> <port> <mode> <headerlog> <datadir> <scripts> qq_daemon.py
# （最后一段 qq_daemon.py 只是让命令行指纹命中；代码本身不引用这个名字）
# 注意：_proc_cmdlines 按 PowerShell 输出逐行解析，命令行里的换行会把内容截断——
# 所以 -c 的代码必须是单行，多行的真身用 base64 解码后 exec。
_CHILD_INNER = '''
import base64, json, os, socket, sys, threading, time
PORT = int(sys.argv[1]); MODE = sys.argv[2]; LOGP = sys.argv[3]
os.environ["QQBOT_DATA_DIR"] = sys.argv[4]
sys.path.insert(0, sys.argv[5])
import qq_common as C

lock = threading.Lock()

def log_req(method, path, hdrs):
    with lock:
        with open(LOGP, "a", encoding="utf-8") as f:
            f.write(json.dumps({"method": method, "path": path,
                                "headers": {str(k).lower(): str(v)
                                            for k, v in hdrs.items()},
                                "pid": os.getpid()},
                               ensure_ascii=False) + "\\n")

def handle(conn):
    try:
        conn.settimeout(3)
        buf = b""
        while b"\\r\\n\\r\\n" not in buf and len(buf) < 65536:
            chunk = conn.recv(4096)
            if not chunk:
                return
            buf += chunk
        head = buf.split(b"\\r\\n\\r\\n", 1)[0].decode("iso-8859-1", "replace")
        lines = head.split("\\r\\n")
        parts = (lines[0] if lines else "").split(" ")
        method = parts[0] if parts else ""
        path = parts[1] if len(parts) > 1 else ""
        hdrs = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdrs[k.strip()] = v.strip()
        log_req(method, path, hdrs)
        if MODE == "old":
            conn.sendall(b"HTTP/1.0 404 Not Found\\r\\nContent-Length: 0\\r\\n\\r\\n")
        elif path.startswith("/health/identity"):
            q = path.split("?", 1)[1] if "?" in path else ""
            nonce = ""
            for kv in q.split("&"):
                if kv.startswith("nonce="):
                    nonce = kv[6:]
            tok = (C.DATA_ROOT / "token").read_text(encoding="utf-8").strip()
            pid = os.getpid()
            proof = C.service_proof(tok, "daemon", nonce, pid)
            body = json.dumps({"ok": True, "service": "daemon", "pid": pid,
                               "proof": proof}).encode("utf-8")
            conn.sendall(b"HTTP/1.0 200 OK\\r\\nContent-Type: application/json\\r\\n"
                         + b"Content-Length: " + str(len(body)).encode()
                         + b"\\r\\n\\r\\n" + body)
        else:
            conn.sendall(b"HTTP/1.0 404 Not Found\\r\\nContent-Length: 0\\r\\n\\r\\n")
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass

s = None
for _ in range(40):
    try:
        s = socket.socket()
        s.bind(("127.0.0.1", PORT))
        break
    except OSError:
        try:
            s.close()
        except Exception:
            pass
        s = None
        time.sleep(0.25)
if s is None:
    sys.exit(3)
s.listen(8)
try:
    while True:
        conn, _ = s.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()
except Exception:
    pass
'''
CHILD_CODE = ("import base64,sys;exec(base64.b64decode('%s').decode('utf-8'))"
              % base64.b64encode(_CHILD_INNER.encode("utf-8")).decode("ascii"))


def start_fake_component(mode, datadir, logpath):
    """起一个命令行指纹是自己人的假组件子进程；返回 (Popen, port)。"""
    port = free_port()
    p = subprocess.Popen(
        [sys.executable, "-c", CHILD_CODE, str(port), mode, logpath,
         datadir, SCRIPTS, "qq_daemon.py"],
        cwd=_TMP, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=dict(os.environ), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    SUITE_PROCS.append(p)
    ok = wait_until(lambda: port_open(port), 10)
    return p, port, ok


# ---------------- 防中继用例的假中继：原样转发 HTTP（Host 不改） ----------------
class _Relay:
    def __init__(self, target_port):
        self.target = int(target_port)
        self.stop = threading.Event()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(8)
        self.threads = []
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        SUITE_EXTRAS.append(self)

    def _run(self):
        while not self.stop.is_set():
            try:
                self.sock.settimeout(0.3)
                try:
                    conn, _ = self.sock.accept()
                except (socket.timeout, OSError):
                    continue
                t = threading.Thread(target=self._pipe, args=(conn,), daemon=True)
                self.threads.append(t)
                t.start()
            except Exception:
                if self.stop.is_set():
                    break

    def _pipe(self, conn):
        up = None
        try:
            conn.settimeout(5)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            up = socket.create_connection(("127.0.0.1", self.target), timeout=5)
            up.sendall(buf)                      # 原样转发（Host 不改）
            up.settimeout(5)
            while True:
                chunk = up.recv(65536)
                if not chunk:
                    break
                conn.sendall(chunk)
        except Exception:
            pass
        finally:
            for c in (conn, up):
                if c is not None:
                    try:
                        c.close()
                    except Exception:
                        pass

    def close(self):
        self.stop.set()
        try:
            self.sock.close()
        except Exception:
            pass


class _FakeProc:
    """_spawn 桩的返回值：poll 恒为给定值；记录有没有被 terminate / kill。"""

    def __init__(self, poll_value):
        self.pid = 999001
        self._poll = poll_value
        self.terminated = False
        self.killed = False

    def poll(self):
        return self._poll

    def terminate(self):
        self.terminated = True
        return None

    def kill(self):
        self.killed = True
        return None


def read_header_log(path):
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln:
                    rows.append(json.loads(ln))
    except OSError:
        pass
    return rows


# =========================== 用例 ===========================

def _ident(kind, port):
    """identify_component 的安全包装：旧代码没有这个函数时返回哨兵，
    让同一用例里后面的 ensure / stop 阶段照样跑（对旧代码红得更完整）。"""
    try:
        return S.identify_component(kind, port)
    except Exception as e:
        return ("EXC:" + repr(e), None)


def case_p1():
    st, pid = _ident("daemon", free_port())
    chk("P1-none 空端口上 identify_component 是 (None, None)",
        st is None and pid is None, (st, pid))


def case_p2():
    srv, p2 = _relayed("P2", "json200")     # 不相干的 HTTP 服务：200 回点别的
    try:
        st, pid = _ident("daemon", p2)
        chk("P2-identity 不相干 HTTP 服务判不出自己人",
            st is None and pid is None, (st, pid))
        calls = []

        def spawn_rec(script, args_, log_name):
            calls.append(script)
            return _FakeProc(0)
        orig_spawn = S._spawn
        S._spawn = spawn_rec
        try:
            msg = S.ensure_daemon(base_cfg(dp=p2))
        finally:
            S._spawn = orig_spawn
        chk("P2-ensure ensure_daemon 报已被其它程序占用",
            "已被其它程序占用" in str(msg), msg)
        chk("P2-nospawn 端口被不相干程序占用时不拉起", not calls, calls)
    finally:
        pass


def case_p3():
    other = os.path.join(_TMP, "other_datadir")
    os.makedirs(other, exist_ok=True)
    with open(os.path.join(other, "token"), "w", encoding="utf-8") as f:
        f.write(OTHER_TOKEN)
    proc, p3, up = start_fake_component("identity", other, P3_LOG)
    try:
        if not chk("P3-up 假的另一个实例起来了（现取端口）", up, p3):
            return
        st, pid = _ident("daemon", p3)
        chk("P3-identity 别的数据目录的实例判为 other", st == "other", (st, pid))
        chk("P3-pid pid 是应答者进程号", pid == proc.pid, (pid, proc.pid))
        msg = S.ensure_daemon(base_cfg(dp=p3))
        chk("P3-ensure ensure_daemon 报另一个实例",
            "另一个实例" in str(msg), msg)
        # 先强杀兜底、后停止：顺序反了的话，「不杀另一个实例」的断言会被
        # 前面停止路径的副作用掩盖（另一个实例已被杀、空端口也返回 False）
        fr = S._force_stop_port(p3, "daemon")
        chk("P3-forcestop _force_stop_port 对另一个实例返回 False", fr is False, fr)
        chk("P3-alive 另一个实例还活着",
            proc.poll() is None and port_open(p3), proc.poll())
        smsg = S.stop_daemon(base_cfg(dp=p3))
        chk("P3-stop stop_daemon 不去动它",
            "不去动它" in str(smsg), smsg)
        chk("P3-stillalive 停止尝试后另一个实例仍然活着",
            proc.poll() is None and port_open(p3), proc.poll())
    finally:
        pass


def case_p4():
    srv, p4 = _relayed("P4", "notfound404")  # 旧版本组件：identity 回 404；
    try:                                     # 服务在测试主进程里（指纹不是自己人）
        st, pid = _ident("daemon", p4)
        chk("P4-identity 旧版组件+非自己人指纹判 None",
            st is None and pid is None, (st, pid))
        calls = []

        def spawn_rec(script, args_, log_name):
            calls.append(script)
            return _FakeProc(0)
        orig_spawn = S._spawn
        S._spawn = spawn_rec
        try:
            msg = S.ensure_daemon(base_cfg(dp=p4))
        finally:
            S._spawn = orig_spawn
        chk("P4-ensure ensure_daemon 报已被其它程序占用",
            "已被其它程序占用" in str(msg), msg)
        chk("P4-nospawn 不拉起", not calls, calls)
    finally:
        pass


def case_p5():
    mydir = os.path.join(_TMP, "p5_datadir")
    os.makedirs(mydir, exist_ok=True)
    proc, p5, up = start_fake_component("old", mydir, P5_LOG)
    try:
        if not chk("P5-up 指纹是自己人的占端口子进程起来了（现取端口）", up, p5):
            return
        st, pid = _ident("daemon", p5)
        chk("P5-identity 命令行指纹认出占着端口的自己人", st == "ours", (st, pid))
        chk("P5-pid pid 是占端口子进程", pid == proc.pid, (pid, proc.pid))
        calls = []

        def spawn_rec(script, args_, log_name):
            calls.append(script)
            return _FakeProc(0)
        orig_spawn = S._spawn
        S._spawn = spawn_rec
        try:
            msg = S.ensure_daemon(base_cfg(dp=p5))
        finally:
            S._spawn = orig_spawn
        chk("P5-ensure ensure_daemon 回「daemon 已在运行」",
            msg == "daemon 已在运行", msg)
        chk("P5-nospawn 没有再拉一个", not calls, calls)
    finally:
        pass


def case_p3b():
    bad_keys = ("x-qqbot-token", "x-ui-token")
    offenders = []
    blobs = []
    for row in FAKE_RECORDS:
        blob = json.dumps(row, ensure_ascii=False).lower()
        blobs.append(blob)
        for k in bad_keys:
            if k in row.get("headers", {}):
                offenders.append((row.get("tag"), k, row.get("path")))
    child_rows = {}
    for fp, tag in ((P3_LOG, "P3子进程"), (P5_LOG, "P5子进程")):
        rows = read_header_log(fp)
        child_rows[tag] = len(rows)
        for row in rows:
            blob = json.dumps(row, ensure_ascii=False).lower()
            blobs.append(blob)
            for k in bad_keys:
                if k in row.get("headers", {}):
                    offenders.append((tag, k, row.get("path")))
    # 非恒真守卫：假服务确实记录到了探测请求（否则上面两条是空转）
    chk("P3b-records 假服务确实记录到了探测请求",
        len(FAKE_RECORDS) >= 2 and child_rows.get("P3子进程", 0) >= 1
        and child_rows.get("P5子进程", 0) >= 1,
        (len(FAKE_RECORDS), child_rows))
    chk("P3b-notokens 探测请求从不携带令牌头", not offenders, offenders[:6])
    leaked = [v for v in (CTL_TOKEN, UI_TOKEN)
              if v.lower() in " ".join(blobs)]
    chk("P3b-tokenvalue 两把令牌的值不出现在任何请求里", not leaked, leaked)


def case_p6():
    """真拉起并保持 daemon 在跑（P6b 要接着用）；停止断言在 case_p6_stop。"""
    dp6 = free_port()
    cfg6 = base_cfg(dp=dp6)
    calls = []
    real_spawn = S._spawn

    def spawn_rec(script, args_, log_name):
        calls.append(script)
        return real_spawn(script, args_, log_name)   # 记录后照常真拉起
    orig_spawn = S._spawn
    S._spawn = spawn_rec
    t0 = time.time()
    ok = {"up": False}
    try:
        msg = S.ensure_daemon(cfg6)
        chk("P6-start 真 ensure_daemon：daemon 已启动", msg == "daemon 已启动",
            (msg, round(time.time() - t0, 1)))
        st, pid = _ident("daemon", dp6)
        pids = S.pids_on_port(dp6)
        chk("P6-identity identify 是 ours 且 pid 是新进程",
            st == "ours" and pid in pids and pid != os.getpid(), (st, pid, pids))
        t1 = time.time()
        msg2 = S.ensure_daemon(cfg6)
        dur2 = time.time() - t1
        chk("P6-again 再 ensure 回已在运行", msg2 == "daemon 已在运行", msg2)
        # 组件已在运行是常用路径：必须走快速的身份识别（退回 PowerShell 查监听进程要 3 秒多）
        chk("P6-againfast 再 ensure 在 3 秒内返回（没退回慢查询）", dur2 < 3.0,
            round(dur2, 2))
        ok["up"] = port_open(dp6)
    finally:
        S._spawn = orig_spawn
        if not ok["up"] and port_open(dp6):
            # 用例中途抛异常时把真拉起的 daemon 收掉，不让它变成无主残留
            try:
                S._force_stop_port(dp6, "daemon")
            except Exception:
                pass
    if not ok["up"]:
        return None, None
    return dp6, cfg6


def case_p6_stop(dp6, cfg6):
    try:
        smsg = S.stop_daemon(cfg6)
        chk("P6-stop stop_daemon 含已停止",
            "已停止" in str(smsg) or "已强制结束" in str(smsg), smsg)
        chk("P6-closed 停止后端口已释放", not port_open(dp6), dp6)
    finally:
        if port_open(dp6):
            try:
                S._force_stop_port(dp6, "daemon")
            except Exception:
                pass
        time.sleep(0.3)


def case_p6b(dp6):
    if dp6 is None or not port_open(dp6):
        chk("P6b-notours 中继不算自己人（真 daemon 不在，用例跳过前提）",
            False, "P6 的 daemon 没在跑")
        return
    relay = _Relay(dp6)
    try:
        st, pid = _ident("daemon", relay.port)
        chk("P6b-notours 中继端口上 identify 不是 ours", st != "ours", (st, pid))
        calls = []

        def spawn_rec(script, args_, log_name):
            calls.append(script)
            return _FakeProc(0)
        orig_spawn = S._spawn
        S._spawn = spawn_rec
        try:
            msg = S.ensure_daemon(base_cfg(dp=relay.port))
        finally:
            S._spawn = orig_spawn
        chk("P6b-ensure ensure_daemon 对中继端口不回已在运行",
            "已在运行" not in str(msg), msg)
        chk("P6b-nospawn 中继端口上不拉起", not calls, calls)
    finally:
        relay.close()


def case_p7():
    dup_ui = free_port()
    calls = []

    def spawn_rec(script, args_, log_name):
        calls.append(script)
        return _FakeProc(0)
    orig_spawn = S._spawn
    orig_wait = getattr(S, "wait_port", None)
    S._spawn = spawn_rec
    if orig_wait is not None:
        S.wait_port = lambda port, timeout_sec, step=1.5: False
    try:
        cfg = base_cfg(dp=dup_ui, up=dup_ui)
        msg = S.ensure_daemon(cfg)
        chk("P7-dup daemon 与管理台端口重复报重复",
            "重复" in str(msg) and "未启动" in str(msg), msg)
        chk("P7-nospawn 配重时不拉起", not calls, calls)
        calls.clear()
        ws = free_port()
        cfg2 = base_cfg(dp=ws, ws=ws)
        msg2 = S.ensure_daemon(cfg2)
        chk("P7b-dup 与协议端端口重复同样报重复",
            "重复" in str(msg2) and "未启动" in str(msg2), msg2)
        chk("P7b-nospawn 配重(协议端)时不拉起", not calls, calls)
    finally:
        S._spawn = orig_spawn
        if orig_wait is not None:
            S.wait_port = orig_wait


def case_p8():
    p8 = free_port()
    holder = socket.socket()
    holder.bind(("127.0.0.1", p8))     # bind 了但没监听
    SUITE_SOCKS.append(holder)
    try:
        calls = []

        def spawn_rec(script, args_, log_name):
            calls.append(script)
            return _FakeProc(0)
        orig_spawn = S._spawn
        orig_wait = getattr(S, "wait_port", None)
        S._spawn = spawn_rec
        if orig_wait is not None:
            S.wait_port = lambda port, timeout_sec, step=1.5: False
        try:
            chk("P8-pre port_open 为假、bind 会失败",
                (not port_open(p8)) and not _can_bind(p8), p8)
            msg = S.ensure_daemon(base_cfg(dp=p8))
            chk("P8-occupied 绑不上的端口报已被占用",
                "已被占用" in str(msg) and "未启动" in str(msg), msg)
            chk("P8-nospawn 绑不上时不拉起", not calls, calls)
        finally:
            S._spawn = orig_spawn
            if orig_wait is not None:
                S.wait_port = orig_wait
    finally:
        try:
            holder.close()
        except OSError:
            pass


def _can_bind(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def case_p9():
    cfg9 = base_cfg()
    calls = []

    def spawn_rec(script, args_, log_name):
        calls.append(script)
        return _FakeProc(3)            # 新进程立刻退出（退出码 3）
    orig_spawn = S._spawn
    orig_wait = getattr(S, "wait_port", None)
    S._spawn = spawn_rec
    if orig_wait is not None:
        S.wait_port = lambda port, timeout_sec, step=1.5: False
    t0 = time.time()
    try:
        msg = S.ensure_daemon(cfg9)
        dur = time.time() - t0
        chk("P9-fast 新进程立刻退出时很快返回（不等 20 秒超时）",
            dur < 10.0, round(dur, 2))
        chk("P9-msg 报启动失败", "启动失败" in str(msg), (msg, round(dur, 2)))
    finally:
        S._spawn = orig_spawn
        if orig_wait is not None:
            S.wait_port = orig_wait


def case_p9b():
    """端口在拉起之后被不相干程序占了、新进程又死了：不许报「已启动」。"""
    p9b = free_port()
    holder = {"srv": None}

    def spawn_rec(script, args_, log_name):
        # 拉起之后端口才被占：此刻在 127.0.0.1:p9b 起一个不相干 HTTP 服务
        holder["srv"], _ = _start_fake_server("P9b", "json200", p9b)
        return _FakeProc(3)            # 新进程立刻退出
    orig_spawn = S._spawn
    S._spawn = spawn_rec
    try:
        msg = S.ensure_daemon(base_cfg(dp=p9b))
        chk("P9b-notstarted 端口被别人占了但新进程死了：不报已启动",
            ("已启动" not in str(msg)) and ("已被占用" in str(msg)), msg)
    finally:
        S._spawn = orig_spawn
        if holder["srv"] is not None:
            try:
                holder["srv"].shutdown()
                holder["srv"].server_close()
            except Exception:
                pass


def case_p10():
    cfg10 = base_cfg()
    fp = _FakeProc(None)               # 活着但一直起不来
    calls = []

    def spawn_rec(script, args_, log_name):
        calls.append(script)
        return fp
    orig_spawn = S._spawn
    real_ensure = getattr(S, "_ensure_component", None)
    S._spawn = spawn_rec
    if real_ensure is not None:
        S._ensure_component = lambda kind, c, ma, ln, to: real_ensure(
            kind, c, ma, ln, 1.2)      # 把 timeout 改小
    t0 = time.time()
    try:
        msg = S.ensure_daemon(cfg10)
        dur = time.time() - t0
        chk("P10-msg 活着但起不来：报启动失败（看 logs/daemon.log）",
            msg == "daemon 启动失败（看 logs/daemon.log）", (msg, round(dur, 2)))
        chk("P10-noterminate 没有对假进程调用 terminate / kill",
            not fp.terminated and not fp.killed and fp.poll() is None,
            (fp.terminated, fp.killed))
    finally:
        S._spawn = orig_spawn
        if real_ensure is not None:
            S._ensure_component = real_ensure


def case_p11():
    f = S._cmdline_is_ours
    pos_script = [
        "python qq_daemon.py --port 1",
        "python D:\\x\\qq_daemon.py --port 1",
        "python /opt/x/qq_daemon.py",
        'python -c "print(1)" qq_daemon.py',
        'py -3 "d:\\x\\qq_daemon.py"',
        "python qq_daemon.py",
    ]
    neg_script = [
        "python qq_daemon.py.bak --port 1",
        "python xqq_daemon.py",
        "python qq_daemon",
        "python D:\\x\\qq_daemon.py.old",
        "python qq_admin_ui.py --port 1",
        "copy qq_daemon.py.bak somewhere",
        "",
    ]
    pos_pack = [
        "qq_app.exe --service daemon --port 1",
        'qq_app.exe --service "daemon"',
        "d:\\app\\qq_app.exe --service daemon",
        "qq_app.exe --service daemon",
    ]
    neg_pack = [
        "qq_app.exe --service daemon2 --port 1",
        "qq_app.exe --service worker",
        "qq_app.exe --service agent",
        "qq_app.exe --servicedaemon",
        "qq_app.exe --service daemonx",
    ]
    chk("P11-script 脚本模式正例",
        all(f(c, "daemon") for c in pos_script),
        [c for c in pos_script if not f(c, "daemon")])
    chk("P11-scriptneg 脚本模式反例",
        all(not f(c, "daemon") for c in neg_script),
        [c for c in neg_script if f(c, "daemon")])
    chk("P11-pack 打包模式正例",
        all(f(c, "daemon") for c in pos_pack),
        [c for c in pos_pack if not f(c, "daemon")])
    chk("P11-packneg 打包模式反例",
        all(not f(c, "daemon") for c in neg_pack),
        [c for c in neg_pack if f(c, "daemon")])
    chk("P11-xkind 组件名互不误认",
        f("python qq_admin_ui.py", "ui")
        and not f("python qq_admin_ui.py", "daemon")
        and f("qq_app.exe --service agent", "agent")
        and not f("qq_app.exe --service agent", "daemon"),
        None)


def case_p12():
    p = free_port()
    cfg = base_cfg(dp=p, up=p)
    msg = S.startup_port_error(cfg, "daemon")
    chk("P12-ui daemon 与 ui 重复时叫「管理台」",
        "重复" in msg and "管理台" in msg, msg)
    cfg2 = base_cfg(dp=p, up=p)
    msg2 = S.startup_port_error(cfg2, "ui")
    chk("P12-daemon ui 与 daemon 重复时叫「daemon」",
        "重复" in msg2 and "daemon" in msg2, msg2)
    cfg3 = base_cfg(dp=p, ap_=p)
    msg3 = S.startup_port_error(cfg3, "daemon")
    chk("P12-agent daemon 与 agent 重复时叫「agent」",
        "重复" in msg3 and "agent" in msg3, msg3)
    ws = free_port()
    cfg4 = base_cfg(dp=ws, ws=ws)
    msg4 = S.startup_port_error(cfg4, "daemon")
    chk("P12-napcat 与协议端(NapCat)重复时叫「NapCat WS」",
        "重复" in msg4 and "NapCat WS" in msg4, msg4)
    cfg5 = base_cfg(dp=ws, ws=ws, protocol_backend="llonebot",
                    llonebot_ws_port=ws)
    msg5 = S.startup_port_error(cfg5, "daemon")
    chk("P12-llob 与协议端(LLOneBot)重复时叫「LLOneBot」",
        "重复" in msg5 and "LLOneBot" in msg5, msg5)


def case_p13():
    import qq_admin_ui as U
    proto_fake = free_port()
    cfg13 = base_cfg(dp=free_port(), ap_=free_port(),
                     ws=proto_fake, up=free_port())
    power_calls = []
    saved = {}

    def patch(mod, name, val):
        saved[(id(mod), name)] = getattr(mod, name, None)
        setattr(mod, name, val)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), U.UiHandler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    SUITE_SERVERS.append((srv, t))
    up = srv.server_address[1]

    def post_power_on():
        conn = http.client.HTTPConnection("127.0.0.1", up, timeout=8)
        try:
            conn.request("POST", "/api/power/on", body=b"{}",
                         headers={"Content-Type": "application/json",
                                  "X-UI-Token": UI_TOKEN})
            r = conn.getresponse()
            return r.status, r.read().decode("utf-8", "replace")
        finally:
            conn.close()

    ident_map = {"daemon": ("ours", 4321), "agent": ("ours", 4322)}

    def fake_ident(kind, port, timeout=0.8):
        return ident_map.get(kind, (None, None))

    try:
        patch(C, "load_app_config", lambda: dict(cfg13))
        patch(U, "ui_token", lambda: UI_TOKEN)
        patch(S, "protocol_ws_port", lambda cfg: proto_fake)
        patch(S, "port_open", lambda p: int(p) == int(proto_fake))
        patch(S, "identify_component", fake_ident)
        patch(S, "power_on",
              lambda cfg, on_note=None: power_calls.append(cfg) or [])

        st, body = post_power_on()
        obj = {}
        try:
            obj = json.loads(body)
        except Exception:
            pass
        chk("P13-idle 三个都成立回「机器人已在运行，无需重复启动」",
            obj.get("note") == "机器人已在运行，无需重复启动"
            and obj.get("started") is False, (st, body[:160]))
        chk("P13-nospawnonidle 此时不动启动流程", not power_calls, power_calls)

        # daemon 端口被别的程序占着（身份不是 ours）→ 不再回那句话，照常走启动流程
        ident_map["daemon"] = ("other", 4321)
        power_calls.clear()
        st2, body2 = post_power_on()
        obj2 = {}
        try:
            obj2 = json.loads(body2)
        except Exception:
            pass
        chk("P13-occupied-started daemon 被占时不再回无需重复启动、照常进入启动流程",
            obj2.get("started") is True and "无需重复启动" not in body2,
            (st2, body2[:160]))
        ok = wait_until(lambda: bool(power_calls), 8, 0.1)
        chk("P13-occupied-poweron 启动流程被调用", ok and bool(power_calls),
            power_calls[:2])
        wait_until(lambda: not U._boot_state.get("running"), 5, 0.1)
    finally:
        for (mid, name), fn in saved.items():
            for m in (C, U, S):
                if id(m) == mid and fn is not None:
                    setattr(m, name, fn)


def case_p14():
    """快速端口查询（identify 第 1 步防中继核对用的）：结果与慢查询一致、快得多；
    表的行结构靠自校准认出来——文档写的结构与本机实测的结构都要认得，认不出回 None。"""
    f = getattr(S, "_listener_pids", None)
    lay_f = getattr(S, "_tcp_listener_layout", None)
    if f is None or lay_f is None:
        chk("P14-exist 有 _listener_pids / _tcp_listener_layout", False,
            "没有 _listener_pids")
        return
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    SUITE_SOCKS.append(s)
    p = s.getsockname()[1]
    try:
        got = f(p)
        chk("P14-own 自己监听的端口查得到、且只有本进程", got == [os.getpid()], got)
        slow = S.pids_on_port(p)
        chk("P14-slowfast 与慢查询结果一致", got == slow, (got, slow))
    finally:
        try:
            s.close()
        except OSError:
            pass
    time.sleep(0.2)
    none = f(p)
    chk("P14-none 没人听的端口回空列表（不是 None）", none == [], none)
    t0 = time.time()
    for _ in range(20):
        f(p)
    dur = time.time() - t0
    chk("P14-fast 连查 20 次在 5 秒内（慢查询一次就要 3 秒多）", dur < 5.0,
        round(dur, 2))
    # 行结构自校准（合成表：表头 1 个 DWORD 是行数，行从第 1 个 DWORD 起）
    me = os.getpid()
    cal = socket.ntohs(44444 & 0xFFFF)      # 表里按网络字节序存的 44444
    p139, p445 = socket.ntohs(139), socket.ntohs(445)
    doc = [3, 2, 0, cal, me, 2, 0, p139, 4, 2, 0, p445, 4]
    lay_doc = lay_f(doc, 3, 44444)
    chk("P14-layout-doc 认得文档写的结构（16 字节一行，pid 在第 4 列）",
        lay_doc == (4, 2, 3, True), lay_doc)
    wide = [3, 2, 0, cal, 0, 0, me, 2, 0, p139, 0, 0, 4, 2, 0, p445, 0, 0, 4]
    lay_wide = lay_f(wide, 3, 44444)
    chk("P14-layout-wide 认得本机实测的结构（24 字节一行，pid 在第 6 列）",
        lay_wide == (6, 2, 5, True), lay_wide)
    bad = list(wide)
    bad[7] = 5                               # 第二行的状态不是 LISTEN
    chk("P14-layout-bad 状态列对不上时认不出（回 None）",
        lay_f(bad, 3, 44444) is None, lay_f(bad, 3, 44444))
    bad2 = list(wide)
    bad2[6] = me + 1                         # 校准那行里没有本进程 pid
    chk("P14-layout-nopid 那一行里找不到本进程 pid 时认不出（回 None）",
        lay_f(bad2, 3, 44444) is None, lay_f(bad2, 3, 44444))
    decoy = list(wide)
    decoy[2] = 44444                         # 校准行的地址列里藏着主机序的同一个端口
    chk("P14-layout-decoy 同一张表读出两种说得通的布局时不猜（回 None）",
        lay_f(decoy, 3, 44444) is None, lay_f(decoy, 3, 44444))


def run_suite():
    print("# 被测 scripts：%s" % SCRIPTS)
    print("# 临时隔离目录：%s" % _TMP)
    # 假令牌落盘（identify 第 1 步要读；P3b 断言它们不出现在任何请求里）
    for name, val in (("token", CTL_TOKEN), ("ui_token", UI_TOKEN)):
        with open(os.path.join(C.DATA_ROOT, name), "w", encoding="utf-8") as f:
            f.write(val)
    has_ident = hasattr(S, "identify_component")
    dp6 = None
    try:
        guarded("P1", case_p1)
        guarded("P2", case_p2)
        guarded("P3", case_p3)
        guarded("P4", case_p4)
        guarded("P5", case_p5)
        if has_ident:
            guarded("P3b", case_p3b)
        else:
            chk("P3b-error 用例执行抛异常", False, "旧代码没有 identify_component")
        r6 = {"dp": None, "cfg": None}

        def _p6():
            r6["dp"], r6["cfg"] = case_p6()
        guarded("P6", _p6)
        dp6, cfg6 = r6["dp"], r6["cfg"]
        if dp6 is not None and port_open(dp6):
            guarded("P6b", lambda: case_p6b(dp6))   # 接着 P6：daemon 还在跑
        else:
            chk("P6b-notours 中继不算自己人（真 daemon 不在，前提不成立）",
                False, "P6 的 daemon 没在跑")
        if dp6 is not None:
            guarded("P6stop", lambda: case_p6_stop(dp6, cfg6))
        guarded("P7", case_p7)
        guarded("P8", case_p8)
        guarded("P9", case_p9)
        guarded("P9b", case_p9b)
        guarded("P10", case_p10)
        guarded("P11", case_p11)
        guarded("P12", case_p12)
        guarded("P13", case_p13)
        guarded("P14", case_p14)
    finally:
        cleanup()


def cleanup():
    for p in list(SUITE_PROCS):
        try:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except Exception:
                    p.kill()
                    p.wait(timeout=5)
        except Exception:
            pass
    for srv, t in list(SUITE_SERVERS):
        try:
            srv.shutdown()
        except Exception:
            pass
        try:
            srv.server_close()
        except Exception:
            pass
    for s in list(SUITE_SOCKS):
        try:
            s.close()
        except OSError:
            pass
    for obj in list(SUITE_EXTRAS):
        try:
            obj.close()
        except Exception:
            pass


# ---------------- 变异（全文唯一的精确文本片段 → 替换） ----------------
MUTATIONS = {
    "M1": {
        # 身份证明不校验（有 proof 就当自己人）
        "files": [("qq_services.py",
                   'if hmac.compare_digest(proof, expected):',
                   'if True:  # MUT M1：身份证明不校验，有 proof 就当自己人')],
        "expect": ["P3-identity", "P3-ensure", "P3-forcestop"],
    },
    "M2": {
        # 去掉第 2 步命令行指纹
        "files": [("qq_services.py",
                   '    try:\n'
                   '        if port_open(port):\n'
                   '            pids = _listener_pids(port)',
                   '    try:\n'
                   '        if False:  # MUT M2：去掉第 2 步指纹\n'
                   '            pids = _listener_pids(port)')],
        "expect": ["P5-identity", "P5-ensure"],
    },
    "M3": {
        # _cmdline_is_ours 恒为假
        "files": [("qq_services.py",
                   '    s = str(cmd or "").lower()',
                   '    return False  # MUT M3：_cmdline_is_ours 恒为假\n'
                   '    s = str(cmd or "").lower()')],
        "expect": ["P5-identity", "P5-ensure", "P11-script", "P11-pack"],
    },
    "M4": {
        # 去掉 startup_port_error（永远返回没问题）
        "files": [("qq_services.py",
                   '    try:\n'
                   '        port = int(cfg[_PORT_KEYS[kind]])',
                   '    try:\n'
                   '        return ""  # MUT M4：去掉 startup_port_error\n'
                   '        port = int(cfg[_PORT_KEYS[kind]])')],
        "expect": ["P7-dup", "P7-nospawn", "P7b-dup", "P7b-nospawn",
                   "P8-occupied", "P8-nospawn"],
    },
    "M5": {
        # 第 7 步改回只等端口通（端口通了就算已启动）
        "files": [("qq_services.py",
                   '            if port_open(port):\n'
                   '                st, _npid = identify_component(kind, port)\n'
                   '                if st == "ours":\n'
                   '                    return _MSG_STARTED[kind]',
                   '            if port_open(port):\n'
                   '                return _MSG_STARTED[kind]  # MUT M5：只等端口通')],
        "expect": ["P9b-notstarted"],
    },
    "M6": {
        # 去掉 _force_stop_port 开头对 "other" 的拒绝（会去杀另一个数据目录的实例）
        "files": [("qq_services.py",
                   '    state, _pid = identify_component(kind, port)\n'
                   '    if state == "other":\n'
                   '        return False',
                   '    state, _pid = identify_component(kind, port)'
                   '  # MUT M6：不再拒绝另一个实例')],
        "expect": ["P3-forcestop", "P3-alive"],
    },
    "M7": {
        # _cmdline_is_ours 改回子串包含（--service daemon2、qq_daemon.py.bak 也命中）
        "files": [("qq_services.py",
                   '    if re.search(r"(?:^|[\\s\\\\/])%s(?=$|[\\s\\"])"'
                   ' % re.escape(script), s):\n'
                   '        return True\n'
                   '    service = service_marker.split()[-1]\n'
                   '    if re.search(r"--service\\s+\\"?%s(?=$|[\\s\\"])"'
                   ' % re.escape(service), s):\n'
                   '        return True\n'
                   '    return False',
                   '    if script in s:\n'
                   '        return True  # MUT M7：改回子串包含\n'
                   '    service = service_marker.split()[-1]\n'
                   '    return ("--service " + service) in s')],
        "expect": ["P11-scriptneg", "P11-packneg"],
    },
    "M8": {
        # identify_component 第 1 步带上了令牌头（把令牌发给未知程序）
        "files": [("qq_services.py",
                   'conn.request("GET", "/health/identity?nonce=" + nonce)',
                   'conn.request("GET", "/health/identity?nonce=" + nonce,\n'
                   '                             headers={"X-QQBot-Token": token})'
                   '  # MUT M8：带上令牌头')],
        "expect": ["P3b-notokens"],
    },
    "M9": {
        # 第 2 步改成「带令牌调一次原有的只读接口」（参考实现兼容旧版的做法）
        "files": [("qq_services.py",
                   '    try:\n'
                   '        if port_open(port):\n'
                   '            pids = _listener_pids(port)\n'
                   '            if not pids:\n'
                   '                # 没取到，或这个端口上只有 IPv6 监听：退回会查两种'
                   '地址的慢查询\n'
                   '                pids = pids_on_port(port)\n'
                   '            cmds = _proc_cmdlines(pids)\n'
                   '            for pid in pids:\n'
                   '                cmd = str(cmds.get(pid) or "")\n'
                   '                if cmd and _cmdline_is_ours(cmd, kind):\n'
                   '                    return ("ours", pid)\n'
                   '    except Exception:\n'
                   '        pass',
                   '    try:\n'
                   '        if port_open(port):\n'
                   '            _tok = read_token_file("ui_token" if kind == "ui"'
                   ' else "token")\n'
                   '            d = http_json(int(port), "GET", "/status",\n'
                   '                          headers={"X-QQBot-Token": _tok})'
                   '  # MUT M9：带令牌调旧只读接口\n'
                   '            if isinstance(d, dict) and d.get("ok"):\n'
                   '                return ("ours", 0)\n'
                   '    except Exception:\n'
                   '        pass')],
        "expect": ["P3b-notokens", "P5-identity", "P5-ensure"],
    },
    "M10": {
        # 去掉「应答 pid 要在端口监听进程里」的核对（中继可以冒充自己人）
        "files": [("qq_services.py",
                   '                                if pid in listeners:\n'
                   '                                    return ("ours", pid)',
                   '                                if True:  # MUT M10：去掉 pid 在端口'
                   '监听进程里的核对\n'
                   '                                    return ("ours", pid)')],
        "expect": ["P6b-notours", "P6b-ensure"],
    },
    "M11": {
        # 快速查询坏了、回空列表（谁都没在监听）：第 1 步认不出自己人，只能靠第 2 步的
        # 慢查询（PowerShell 查监听进程 + 查命令行）兜着——行为还对，但常用路径变慢
        "files": [("qq_services.py",
                   '    cal = None\n'
                   '    try:\n'
                   '        from ctypes import wintypes\n'
                   '        fn = ctypes.WinDLL("iphlpapi", use_last_error=True)'
                   '.GetExtendedTcpTable',
                   '    return []  # MUT M11：快速查询恒回空\n'
                   '    cal = None\n'
                   '    try:\n'
                   '        from ctypes import wintypes\n'
                   '        fn = ctypes.WinDLL("iphlpapi", use_last_error=True)'
                   '.GetExtendedTcpTable')],
        "expect": ["P14-own", "P14-slowfast", "P6-againfast"],
    },
    "M12": {
        # 快速查询取不到（回 None）、第 2 步又没有退回慢查询：指纹这一步就废了
        "files": [("qq_services.py",
                   '    cal = None\n'
                   '    try:\n'
                   '        from ctypes import wintypes\n'
                   '        fn = ctypes.WinDLL("iphlpapi", use_last_error=True)'
                   '.GetExtendedTcpTable',
                   '    return None  # MUT M12：快速查询恒回 None\n'
                   '    cal = None\n'
                   '    try:\n'
                   '        from ctypes import wintypes\n'
                   '        fn = ctypes.WinDLL("iphlpapi", use_last_error=True)'
                   '.GetExtendedTcpTable'),
                  ("qq_services.py",
                   '            pids = _listener_pids(port)\n'
                   '            if not pids:\n',
                   '            pids = _listener_pids(port)\n'
                   '            if False:  # MUT M12：不退回慢查询\n')],
        "expect": ["P5-identity", "P5-ensure"],
    },
    "M13": {
        # 布局定位改回「读到第一种说得通的就用」（独立审查指出：地址列里藏着同一个
        # 端口时会读错列——真表里到不了，但认不出时应当回 None 而不是猜）
        "files": [("qq_services.py",
                   '    return found[0] if len(found) == 1 else None',
                   '    return found[0] if found else None  # MUT M13：读到第一种就用')],
        "expect": ["P14-layout-decoy"],
    },
}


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


def _close_log_handlers():
    """收尾关掉可能被导入链挂上的日志句柄（Windows 上开着删不掉临时目录）。"""
    try:
        import logging
        cands = [logging.getLogger()]
        cands += list(logging.Logger.manager.loggerDict.values())
        for lg in cands:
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
        _close_log_handlers()
        shutil.rmtree(_TMP, ignore_errors=True)
        print("# 临时目录已清理: exists=%s" % os.path.exists(_TMP))
    return code


def _main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 M1..M13）" % args.mutate)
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
                # 锚点必须全文唯一：找不到或出现多次都不算「变异已应用」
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
