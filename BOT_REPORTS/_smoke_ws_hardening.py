#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""冒烟：WSClient 协议连接层加固（WP-21，RFC 6455 握手/帧校验 + 假协议端同步）。

被测：plugins/qq-bot/scripts/qq_daemon.py 的 class WSClient（握手入口校验、
Sec-WebSocket-Accept 校验、半帧超时、帧校验、分片规则、心跳超时、close 先发帧）
与 scripts/mock_onebot.py（标准 Accept、--token、动作应答表）。

用法：
  python BOT_REPORTS/_smoke_ws_hardening.py [--base <导出的旧 scripts 目录>]
  --base 给了就从那个目录导入 qq_daemon / mock_onebot（并跑该目录的 mock 子进程），
  用来验证新断言对旧代码是红的；缺省＝仓库当前版（回归跑器的默认路径）。

做法：A-E 组用线程里可编排的假 WebSocket 服务端（bind(0) 现取端口、listen 完才
返回；回包前读完握手请求；指定握手怎么回、随后发哪些原始字节、结尾停住还是关）；
F 组真拉起 mock_onebot.py 子进程（一次性端口）。D 组入口校验不联网，直接断言
ValueError。全部只用临时目录（qqbot_ws_iso_ 前缀）与本机回环端口，结束时收线程、
收进程、删临时目录。
"""
import argparse
import base64
import hashlib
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
ap.add_argument("--base", default="",
                help="旧代码 scripts 导出目录；给了就导入那个目录的 qq_daemon/mock_onebot")
args = ap.parse_args()

SCRIPTS_DIR = os.path.abspath(args.base) if args.base else os.path.join(
    REPO, "plugins", "qq-bot", "scripts")

sys.dont_write_bytecode = True
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 前生效：DATA_DIR 等模块常量在 import 时定死）
_TMP = tempfile.mkdtemp(prefix="qqbot_ws_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

sys.path.insert(0, SCRIPTS_DIR)
import qq_daemon as D  # noqa: E402

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

ALL_SERVERS = []   # 兜底清理用：本脚本起过的所有 FakeWS
ALL_PROCS = []     # 兜底清理用：本脚本起过的所有 mock_onebot 子进程


# ---------- 输出 ----------

RESULTS = []


def check(case_id, desc, ok, detail=""):
    RESULTS.append((case_id, bool(ok)))
    print("%s %s %s%s" % ("PASS" if ok else "FAIL", case_id, desc,
                          ("| " + detail) if (detail and not ok) else ""),
          flush=True)
    return bool(ok)


def info(msg):
    print("INFO %s" % msg, flush=True)


# ---------- 端口与等待 ----------

def dead_port():
    """现取一个当前空闲的端口（bind 后立刻释放，测试里它应当连不上）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_port(port, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=0.5)
            s.close()
            return True
        except OSError:
            time.sleep(0.2)
    return False


def ws_url(port, path="/"):
    return "ws://127.0.0.1:%d%s" % (port, path)


# ---------- WS 帧工具（服务端视角） ----------

def ws_frame(opcode, payload=b"", fin=True, rsv=0, masked=False):
    """造一帧发往客户端的字节（服务端→客户端默认不掩码）。"""
    b1 = (0x80 if fin else 0) | ((rsv & 0x7) << 4) | opcode
    mbit = 0x80 if masked else 0
    n = len(payload)
    if n < 126:
        header = bytes([b1, mbit | n])
    elif n < 65536:
        header = bytes([b1, mbit | 126]) + n.to_bytes(2, "big")
    else:
        header = bytes([b1, mbit | 127]) + n.to_bytes(8, "big")
    if masked:
        mask = os.urandom(4)
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        header += mask
    return header + payload


def try_parse_frame(buf):
    """尽力解析一帧客户端帧（客户端→服务端必掩码）；不完整返回 None。"""
    if len(buf) < 2:
        return None
    opcode = buf[0] & 0x0F
    masked = bool(buf[1] & 0x80)
    length = buf[1] & 0x7F
    off = 2
    if length == 126:
        if len(buf) < off + 2:
            return None
        length = int.from_bytes(buf[off:off + 2], "big")
        off += 2
    elif length == 127:
        if len(buf) < off + 8:
            return None
        length = int.from_bytes(buf[off:off + 8], "big")
        off += 8
    mlen = 4 if masked else 0
    if len(buf) < off + mlen + length:
        return None
    mask = buf[off:off + mlen]
    off += mlen
    payload = buf[off:off + length]
    if masked:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload, buf[off + length:]


def accept_of(key):
    return base64.b64encode(
        hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")


# ---------- 可编排的假 WebSocket 服务端 ----------

class FakeWS:
    """线程里起一个假 WS 服务端：指定握手怎么回、随后发哪些原始字节、结尾停住
    还是关连接。回包前先读完握手请求；之后持续收帧并记录（含回调）。"""

    def __init__(self, mode="ok", after=b"", hold=True, on_frame=None, ipv6=False):
        self.mode = mode          # ok/bad_accept/no_upgrade/no_connection/no_colon/status_401
        self.after = after
        self.hold = hold
        self.on_frame = on_frame  # fn(conn, opcode, payload)
        self.ipv6 = ipv6
        self.got_head = b""
        self.frames = []          # [(opcode, payload)] 解掩码后
        self.eof = threading.Event()   # 客户端一侧把连接关了（读到 EOF）
        self.port = None
        self.lsrv = None
        self.conn = None
        self.thread = None
        self.done = threading.Event()
        ALL_SERVERS.append(self)

    def start(self):
        fam = socket.AF_INET6 if self.ipv6 else socket.AF_INET
        addr = "::1" if self.ipv6 else "127.0.0.1"
        self.lsrv = socket.socket(fam, socket.SOCK_STREAM)
        self.lsrv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.lsrv.bind((addr, 0))
        self.lsrv.listen(1)
        self.port = self.lsrv.getsockname()[1]
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()   # listen 已完成，端口已在等连接

    def _run(self):
        try:
            self.lsrv.settimeout(15)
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
                    self.eof.set()
                    return
                req += chunk
            self.got_head = req.split(b"\r\n\r\n", 1)[0]
            resp = self._resp()
            if resp:
                conn.sendall(resp)
            if self.after:
                conn.sendall(self.after)
            if not self.hold:
                conn.close()
                self.done.set()
                return
            buf = b""
            while not self.done.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    self.eof.set()
                    break
                buf = self._drain(conn, buf + chunk)
        except OSError:
            pass
        finally:
            self.done.set()
            try:
                conn.close()
            except OSError:
                pass
            try:
                self.lsrv.close()
            except OSError:
                pass

    def _drain(self, conn, buf):
        while True:
            frame = try_parse_frame(buf)
            if frame is None:
                return buf
            opcode, payload, buf = frame
            self.frames.append((opcode, payload))
            if self.on_frame:
                try:
                    self.on_frame(conn, opcode, payload)
                except OSError:
                    pass

    def _resp(self):
        head = self.got_head.decode("latin-1")

        def header(name):
            for line in head.split("\r\n"):
                if line.lower().startswith(name + ":"):
                    return line.split(":", 1)[1].strip()
            return ""
        key = header("sec-websocket-key")
        if self.mode == "status_401":
            return b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n"
        if self.mode == "ok":
            return ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                    "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n"
                    % accept_of(key)).encode("ascii")
        if self.mode == "bad_accept":
            return ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                    "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n"
                    % accept_of("wrong-" + key)).encode("ascii")
        if self.mode == "no_upgrade":
            return ("HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\n"
                    "Sec-WebSocket-Accept: %s\r\n\r\n"
                    % accept_of(key)).encode("ascii")
        if self.mode == "no_connection":
            return ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                    "Sec-WebSocket-Accept: %s\r\n\r\n"
                    % accept_of(key)).encode("ascii")
        if self.mode == "no_colon":
            return ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                    "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n"
                    "X Bad Header Line\r\n\r\n"
                    % accept_of(key)).encode("ascii")
        if self.mode == "dup_accept":
            # 一假一真两行 Sec-WebSocket-Accept（真的那行在后）：必须拒绝
            return ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                    "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n"
                    "Sec-WebSocket-Accept: %s\r\n\r\n"
                    % (accept_of("wrong-" + key), accept_of(key))).encode("ascii")
        if self.mode == "status_4401":
            return b"HTTP/1.1 4401 Denied\r\nContent-Length: 0\r\n\r\n"
        if self.mode == "empty_status":
            return b"\r\n\r\n"      # 没有状态行
        return b""

    def stop(self):
        self.done.set()
        for s in (self.conn, self.lsrv):
            try:
                if s:
                    s.close()
            except OSError:
                pass
        if self.thread:
            self.thread.join(2)


# ---------- 客户端帮手 ----------

def close_ws(ws):
    if ws is not None:
        try:
            ws.close()
        except OSError:
            pass


def recv_with_deadline(ws, seconds):
    """线程里跑 recv_message，seconds 内没结果就返回空 box（线程还在等）。"""
    box = {}

    def target():
        try:
            box["msg"] = ws.recv_message()
        except BaseException as e:
            box["exc"] = e
    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(seconds)
    return box, t


def connect_error_of(ws):
    """跑 connect()，返回 (异常或 None)。"""
    try:
        ws.connect()
        return None
    except BaseException as e:
        return e


# ---------- 用例登记 ----------

CASES = []


def case(cid, desc):
    def deco(fn):
        CASES.append((cid, desc, fn))
        return fn
    return deco


# ----- A. 握手 -----

@case("A1", "标准握手成功：connected 为真、on_status 收到 connected 且 detail 只到 host:port")
def a1(cid, desc):
    srv = FakeWS("ok")
    ws = None
    try:
        srv.start()
        statuses = []
        ws = D.WSClient(ws_url(srv.port), on_status=lambda s, d: statuses.append((s, d)))
        ws.connect()
        want = "ws://127.0.0.1:%d" % srv.port
        ok = ws.connected and statuses and statuses[0] == ("connected", want)
        check(cid, desc, ok, "connected=%s statuses=%r" % (ws.connected, statuses))
    finally:
        close_ws(ws)
        srv.stop()


@case("A2", "Accept 不对 -> ConnectionError 含「Sec-WebSocket-Accept 无效」")
def a2(cid, desc):
    srv = FakeWS("bad_accept")
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port))
        err = connect_error_of(ws)
        ok = (isinstance(err, ConnectionError)
              and "Sec-WebSocket-Accept 无效" in str(err))
        check(cid, desc, ok, "err=%r" % (err,))
    finally:
        close_ws(ws)
        srv.stop()


@case("A3", "缺 Upgrade 头 / 缺 Connection 头 -> 各报一条「缺少 … 头」")
def a3(cid, desc):
    for sub, mode, frag in (("A3a", "no_upgrade", "Upgrade"),
                            ("A3b", "no_connection", "Connection")):
        srv = FakeWS(mode)
        ws = None
        try:
            srv.start()
            ws = D.WSClient(ws_url(srv.port))
            err = connect_error_of(ws)
            ok = (isinstance(err, ConnectionError)
                  and ("缺少 %s 头" % frag) in str(err))
            check(sub, "缺 %s 头 -> 报「缺少 %s 头」" % (frag, frag), ok,
                  "err=%r" % (err,))
        finally:
            close_ws(ws)
            srv.stop()


@case("A4", "头部有一行没有冒号 -> 「握手响应头无效」")
def a4(cid, desc):
    srv = FakeWS("no_colon")
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port))
        err = connect_error_of(ws)
        ok = isinstance(err, ConnectionError) and "握手响应头无效" in str(err)
        check(cid, desc, ok, "err=%r" % (err,))
    finally:
        close_ws(ws)
        srv.stop()


@case("A5", "回 401 -> 文案以「WS 握手被拒绝: 401」开头；喂给 run_forever 后 on_401 被调")
def a5(cid, desc):
    srv = FakeWS("status_401")
    try:
        srv.start()
        # 只走 run_forever（它自己会连）：断线文案从 on_status("disconnected") 捕获，
        # on_401 桩里置 _stop 让循环在一轮内退出
        statuses = []
        called = []

        def on_401():
            called.append(1)
            ws._stop.set()
        ws = D.WSClient(ws_url(srv.port),
                        on_status=lambda s, d: statuses.append((s, d)),
                        on_401=on_401)
        t = threading.Thread(target=ws.run_forever, daemon=True)
        t.start()
        t.join(10)
        disc = [d for s, d in statuses if s == "disconnected"]
        part1 = bool(disc) and disc[0].startswith("WS 握手被拒绝: 401")
        part2 = bool(called) and not t.is_alive()
        check(cid, desc, part1 and part2,
              "part1=%s part2=%s disc=%r" % (part1, part2, disc[:1]))
    finally:
        srv.stop()


@case("A6", "握手失败后底层 socket 已关（服务端读到 EOF）")
def a6(cid, desc):
    srv = FakeWS("bad_accept")
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port))
        err = connect_error_of(ws)
        eof = srv.eof.wait(5)
        check(cid, desc, err is not None and eof,
              "err=%r eof=%s" % (err, eof))
    finally:
        close_ws(ws)
        srv.stop()


@case("A7", "握手响应之后紧跟的数据不丢：_read_exact 只取要的字节数、其余留在缓冲里")
def a7(cid, desc):
    # 不连网：直接往握手后的缓冲里放「半帧头 + 载荷」，验证按需切片。
    # 旧实现把缓冲整段返回，首帧与握手响应同一段到达时解包就崩（B4 时红时绿）
    ws = D.WSClient("ws://127.0.0.1:1/")
    ws._initial_buf = b"\x81\x05ab" + b"cde"
    try:
        got = ws._read_exact(2)
        rest = ws._read_exact(5)
        ok = got == b"\x81\x05" and rest == b"abcde" and ws._initial_buf == b""
        check(cid, desc, ok, "got=%r rest=%r left=%r" % (got, rest, ws._initial_buf))
    except Exception as e:
        check(cid, desc, False, "exc=%r" % (e,))


# ----- B. 帧校验 -----

@case("B1", "对端帧带掩码 -> 「WS 服务端帧无效」")
def b1(cid, desc):
    srv = FakeWS("ok", after=ws_frame(0x1, b"hello", masked=True))
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port))
        ws.connect()
        box, _t = recv_with_deadline(ws, 5)
        err = box.get("exc")
        ok = isinstance(err, ConnectionError) and "WS 服务端帧无效" in str(err)
        check(cid, desc, ok, "err=%r" % (err,))
    finally:
        close_ws(ws)
        srv.stop()


@case("B2", "RSV 位置位 -> 「WS 服务端帧无效」")
def b2(cid, desc):
    srv = FakeWS("ok", after=ws_frame(0x1, b"hello", rsv=1))
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port))
        ws.connect()
        box, _t = recv_with_deadline(ws, 5)
        err = box.get("exc")
        ok = isinstance(err, ConnectionError) and "WS 服务端帧无效" in str(err)
        check(cid, desc, ok, "err=%r" % (err,))
    finally:
        close_ws(ws)
        srv.stop()


@case("B3", "FIN=0 的 ping / 载荷 126 字节的 pong -> 「WS 控制帧无效」")
def b3(cid, desc):
    for sub, frame in (("B3a", ws_frame(0x9, b"hb", fin=False)),
                       ("B3b", ws_frame(0xA, b"x" * 126, fin=True))):
        srv = FakeWS("ok", after=frame)
        ws = None
        try:
            srv.start()
            ws = D.WSClient(ws_url(srv.port))
            ws.connect()
            box, _t = recv_with_deadline(ws, 5)
            err = box.get("exc")
            ok = isinstance(err, ConnectionError) and "WS 控制帧无效" in str(err)
            check(sub, "控制帧不合规 -> 报「WS 控制帧无效」", ok, "err=%r" % (err,))
        finally:
            close_ws(ws)
            srv.stop()


@case("B4", "正常分片（两片）拼成一条消息")
def b4(cid, desc):
    after = (ws_frame(0x1, b'{"a":', fin=False)
             + ws_frame(0x0, b'1}', fin=True))
    srv = FakeWS("ok", after=after)
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port))
        ws.connect()
        box, _t = recv_with_deadline(ws, 5)
        ok = box.get("msg") == '{"a":1}'
        check(cid, desc, ok, "msg=%r err=%r" % (box.get("msg"), box.get("exc")))
    finally:
        close_ws(ws)
        srv.stop()


@case("B5", "未结束分片中来了新起始帧 / 没有起始帧就来了续帧 -> 两条")
def b5(cid, desc):
    for sub, after in (("B5a", ws_frame(0x1, b"part", fin=False)
                        + ws_frame(0x1, b"next", fin=True)),
                       ("B5b", ws_frame(0x0, b"orphan", fin=True))):
        srv = FakeWS("ok", after=after)
        ws = None
        try:
            srv.start()
            ws = D.WSClient(ws_url(srv.port))
            ws.connect()
            box, _t = recv_with_deadline(ws, 5)
            err = box.get("exc")
            want = ("WS 收到未结束分片中的新消息" if sub == "B5a"
                    else "WS 收到缺少起始帧的分片")
            ok = isinstance(err, ConnectionError) and want in str(err)
            check(sub, want, ok, "err=%r" % (err,))
        finally:
            close_ws(ws)
            srv.stop()


@case("B6", "单帧超上限（临时改小 _WS_FRAME_MAX_BYTES）-> 「帧过大」")
def b6(cid, desc):
    old = D._WS_FRAME_MAX_BYTES
    srv = FakeWS("ok", after=ws_frame(0x1, b"a" * 32))
    ws = None
    try:
        srv.start()
        D._WS_FRAME_MAX_BYTES = 16
        ws = D.WSClient(ws_url(srv.port))
        ws.connect()
        box, _t = recv_with_deadline(ws, 5)
        err = box.get("exc")
        ok = isinstance(err, ConnectionError) and "帧过大" in str(err)
        check(cid, desc, ok, "err=%r" % (err,))
    finally:
        D._WS_FRAME_MAX_BYTES = old
        close_ws(ws)
        srv.stop()


@case("B7", "分片累计超上限 -> 「WS 消息过大」")
def b7(cid, desc):
    old = D._WS_FRAME_MAX_BYTES
    after = (ws_frame(0x1, b"12345", fin=False)
             + ws_frame(0x0, b"67890", fin=True))
    srv = FakeWS("ok", after=after)
    ws = None
    try:
        srv.start()
        D._WS_FRAME_MAX_BYTES = 8
        ws = D.WSClient(ws_url(srv.port))
        ws.connect()
        box, _t = recv_with_deadline(ws, 5)
        err = box.get("exc")
        ok = isinstance(err, ConnectionError) and "WS 消息过大" in str(err)
        check(cid, desc, ok, "err=%r" % (err,))
    finally:
        D._WS_FRAME_MAX_BYTES = old
        close_ws(ws)
        srv.stop()


@case("B8", "_WS_FRAME_MAX_BYTES 真实值仍是 16*1024*1024（静态断言）")
def b8(cid, desc):
    check(cid, desc, D._WS_FRAME_MAX_BYTES == 16 * 1024 * 1024,
          "实际=%r" % (D._WS_FRAME_MAX_BYTES,))


# ----- C. 超时与心跳 -----

@case("C1", "发了 ping、之后一帧都不回 -> 「OneBot WebSocket 心跳超时」")
def c1(cid, desc):
    srv = FakeWS("ok")   # 不回任何帧
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port), idle_timeout=1)
        ws.connect()
        box, t = recv_with_deadline(ws, 10)
        err = box.get("exc")
        ok = isinstance(err, ConnectionError) and "OneBot WebSocket 心跳超时" in str(err)
        check(cid, desc, ok, "err=%r" % (err,))
    finally:
        close_ws(ws)
        srv.stop()


@case("C2", "发了 ping、对端回 pong 之后又有帧 -> 不抛，正常收到消息")
def c2(cid, desc):
    sent = [False]

    def hook(conn, op, payload):
        if op == 0x9 and not sent[0]:
            sent[0] = True
            conn.sendall(ws_frame(0xA, b"") + ws_frame(0x1, b'"hello"'))
    srv = FakeWS("ok", on_frame=hook)
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port), idle_timeout=1)
        ws.connect()
        box, _t = recv_with_deadline(ws, 10)
        ok = box.get("msg") == '"hello"'
        check(cid, desc, ok, "msg=%r err=%r" % (box.get("msg"), box.get("exc")))
    finally:
        close_ws(ws)
        srv.stop()


@case("C3", "对端发了半帧后停住 -> 「WS 在分帧中途超时」（不是无限等）")
def c3(cid, desc):
    # 头声明 5 字节载荷、只发 2 字节：读满头后缓冲里还剩半截载荷
    srv = FakeWS("ok", after=b"\x81\x05ab")
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port), idle_timeout=1)
        ws.connect()
        box, _t = recv_with_deadline(ws, 10)
        err = box.get("exc")
        ok = isinstance(err, ConnectionError) and "WS 在分帧中途超时" in str(err)
        check(cid, desc, ok, "err=%r" % (err,))
    finally:
        close_ws(ws)
        srv.stop()


@case("C4", "空闲但没在等回应时只发 ping 不抛（服务端能看到 b\"hb\" 的 ping 帧）")
def c4(cid, desc):
    srv = FakeWS("ok")   # 不回帧，观察客户端是否只发 ping
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port), idle_timeout=1)
        ws.connect()
        box, t = recv_with_deadline(ws, 0)   # 只起线程不等待
        seen = False
        deadline = time.time() + 6
        while time.time() < deadline:
            if any(op == 0x9 and pl == b"hb" for op, pl in srv.frames):
                seen = True
                break
            time.sleep(0.1)
        time.sleep(0.2)   # 再等一小会儿，确认此刻没有异常抛出（下一轮超时才会心跳超时）
        ok = seen and t.is_alive() and not box.get("exc")
        check(cid, desc, ok, "seen=%s alive=%s exc=%r frames=%r"
              % (seen, t.is_alive(), box.get("exc"), srv.frames[:4]))
    finally:
        if ws is not None:
            ws._stop.set()   # 放行 recv 线程
        close_ws(ws)
        srv.stop()


@case("C6", "对端每次只回 pong、不推任何消息 -> 持续存活（不误判心跳超时）")
def c6(cid, desc):
    def hook(conn, op, payload):
        if op == 0x9:
            conn.sendall(ws_frame(0xA, payload))
    srv = FakeWS("ok", on_frame=hook)
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port), idle_timeout=1)
        ws.connect()
        box, t = recv_with_deadline(ws, 0)   # 只起线程不等待
        # 等到对端收到第 3 个 ping 为止（最多 8 秒，给慢机器留余量）：
        # 至少走满 2 轮「发 ping → 收 pong → 再空闲」
        deadline = time.time() + 8
        while time.time() < deadline and t.is_alive() and not box.get("exc") \
                and len([1 for op, _pl in srv.frames if op == 0x9]) < 3:
            time.sleep(0.1)
        pings = len([1 for op, _pl in srv.frames if op == 0x9])
        alive = t.is_alive() and not box.get("exc")
        # 任何一个 pong 被漏清「在等回应」，下一个空闲周期就会抛心跳超时
        ok = alive and pings >= 2
        check(cid, desc, ok, "alive=%s pings=%d exc=%r" % (alive, pings, box.get("exc")))
    finally:
        if ws is not None:
            ws._stop.set()
        close_ws(ws)
        srv.stop()


@case("C5", "握手成功时已经要求停止 -> 抛 stopping、不算连上、不发 connected、底层连接已关")
def c5(cid, desc):
    srv = FakeWS("ok")
    ws = None
    try:
        srv.start()
        statuses = []
        ws = D.WSClient(ws_url(srv.port), on_status=lambda s, d: statuses.append((s, d)))
        ws._stop.set()       # 握手之前就要求停止（另一线程调了 close()）
        err = connect_error_of(ws)
        eof = srv.eof.wait(5)
        ok = (isinstance(err, ConnectionError) and str(err) == "stopping"
              and not ws.connected and ws.sock is None and not statuses and eof)
        check(cid, desc, ok, "err=%r connected=%s sock=%s statuses=%r eof=%s"
              % (err, ws.connected, ws.sock is None, statuses, eof))
    finally:
        close_ws(ws)
        srv.stop()


@case("A8", "握手响应带两行 Sec-WebSocket-Accept（一假一真）-> 拒绝")
def a8(cid, desc):
    srv = FakeWS("dup_accept")
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port))
        err = connect_error_of(ws)
        ok = (isinstance(err, ConnectionError)
              and "Sec-WebSocket-Accept 无效" in str(err) and not ws.connected)
        check(cid, desc, ok, "err=%r connected=%s" % (err, ws.connected))
    finally:
        close_ws(ws)
        srv.stop()


@case("A9", "回 4401 -> 文案是「WS 握手被拒绝: 4401」且不触发 on_401（状态码里含 401 不算令牌问题）")
def a9(cid, desc):
    srv = FakeWS("status_4401")
    disc = []
    try:
        srv.start()
        statuses = []
        ws = None

        def on_status(s, d):
            statuses.append((s, d))
            if s == "disconnected":
                ws._stop.set()     # 真握手只看第一轮：断开就收，不再重连
        ws = D.WSClient(ws_url(srv.port), on_status=on_status)
        t = threading.Thread(target=ws.run_forever, daemon=True)
        t.start()
        t.join(10)
        disc = [d for s, d in statuses if s == "disconnected"]
        part1 = bool(disc) and disc[0] == "WS 握手被拒绝: 4401" and not t.is_alive()
    finally:
        srv.stop()

    # 令牌同步的判断排在断开回调之后——上面那一轮在回调里就置了停止，走不到判断。
    # 这里把 connect 换成桩、同步驱动 run_forever，直接看 on_401 有没有被调
    def drive(refused_text):
        called = []
        w = D.WSClient("ws://127.0.0.1:1/", on_401=lambda: called.append(1))
        n = [0]

        def fake_connect():
            n[0] += 1
            if n[0] == 1:
                raise ConnectionError(refused_text)
            w._stop.set()       # 第二轮：置停后断开，走完一轮既有重连后退出
            raise ConnectionError("closed-for-test")
        w.connect = fake_connect
        w.run_forever()
        return bool(called)

    part2 = drive("WS 握手被拒绝: 4401") is False   # 状态码里含 401：不算令牌问题
    part3 = drive("WS 握手被拒绝: 401") is True     # 真的 401：要触发
    check(cid, desc, part1 and part2 and part3,
          "part1=%s part2(4401不触发)=%s part3(401触发)=%s disc=%r"
          % (part1, part2, part3, disc[:1]))


@case("A10", "握手响应没有状态行 -> 收敛成 ConnectionError「WS 握手被拒绝: invalid」（不是 IndexError）")
def a10(cid, desc):
    srv = FakeWS("empty_status")
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port))
        try:
            ws.connect()
            err = None
        except BaseException as e:
            err = e
        ok = (isinstance(err, ConnectionError)
              and "WS 握手被拒绝: invalid" in str(err))
        check(cid, desc, ok, "err=%r" % (err,))
    finally:
        close_ws(ws)
        srv.stop()


# ----- D. 入口校验 -----

def expect_valueerror(cid, desc, url, token="", secret=""):
    ws = D.WSClient(url, token=token)
    try:
        ws.connect()
        check(cid, desc, False, "没有抛 ValueError（connect 正常返回了）")
    except ValueError as e:
        ok = (not secret) or (secret not in str(e))
        check(cid, desc, ok, "文案带敏感内容: %r" % (e,))
    except BaseException as e:
        check(cid, desc, False, "抛了 %r 而不是 ValueError" % (e,))


@case("D1", "scheme 不对 -> ValueError")
def d1(cid, desc):
    expect_valueerror(cid, desc, "http://127.0.0.1:%d/" % dead_port())


@case("D2", "带用户信息 -> ValueError")
def d2(cid, desc):
    expect_valueerror(cid, desc, "ws://user:pass@127.0.0.1:%d/" % dead_port())


@case("D3", "带片段 -> ValueError")
def d3(cid, desc):
    expect_valueerror(cid, desc, "ws://127.0.0.1:%d/p#frag" % dead_port())


@case("D4", "路径含空格 -> ValueError")
def d4(cid, desc):
    expect_valueerror(cid, desc, "ws://127.0.0.1:%d/a b" % dead_port())


@case("D5", "路径含非 ASCII -> ValueError")
def d5(cid, desc):
    expect_valueerror(cid, desc, "ws://127.0.0.1:%d/路径" % dead_port())


@case("D6", "令牌含换行 -> ValueError，且文案不回显令牌")
def d6(cid, desc):
    expect_valueerror(cid, desc, "ws://127.0.0.1:%d/" % dead_port(),
                      token="abc\ndef", secret="abc")


@case("D7", "令牌含非 ASCII -> ValueError，且文案不回显令牌")
def d7(cid, desc):
    expect_valueerror(cid, desc, "ws://127.0.0.1:%d/" % dead_port(),
                      token="令牌甲", secret="令牌甲")


@case("D8", "令牌含空格但其余可打印 ASCII -> 允许，服务端收到原样 Authorization")
def d8(cid, desc):
    srv = FakeWS("ok")
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port), token="a b c")
        ws.connect()
        head = srv.got_head.decode("latin-1")
        ok = ws.connected and ("Authorization: Bearer a b c" in head)
        check(cid, desc, ok, "head=%r" % head[:300])
    finally:
        close_ws(ws)
        srv.stop()


@case("D9", "IPv6 字面量：ws://[::1]:端口 时服务端收到 Host: [::1]:端口")
def d9(cid, desc):
    srv = FakeWS("ok", ipv6=True)
    ws = None
    try:
        try:
            srv.start()
        except OSError as e:
            check(cid, desc, False, "本机 IPv6 回环不可用（bind ::1 失败: %r）" % (e,))
            return
        ws = D.WSClient("ws://[::1]:%d/" % srv.port)
        try:
            ws.connect()
        except BaseException as e:
            check(cid, desc, False, "IPv6 连接失败: %r" % (e,))
            return
        head = srv.got_head.decode("latin-1")
        ok = ("Host: [::1]:%d" % srv.port) in head
        check(cid, desc, ok, "head=%r" % head[:300])
    finally:
        close_ws(ws)
        srv.stop()


# ----- E. close -----

@case("E1", "连上后 close()：服务端收到 close 帧（0x8、码 1000），客户端 connected 为假")
def e1(cid, desc):
    srv = FakeWS("ok")
    ws = None
    try:
        srv.start()
        ws = D.WSClient(ws_url(srv.port))
        ws.connect()
        ws.close()
        want = (0x8, b"\x03\xe8")
        deadline = time.time() + 5
        while time.time() < deadline and want not in srv.frames:
            time.sleep(0.05)
        ok = (want in srv.frames) and (ws.connected is False)
        check(cid, desc, ok, "frames=%r connected=%s"
              % (srv.frames[:6], ws.connected))
    finally:
        close_ws(ws)
        srv.stop()


@case("E2", "从没连接过的实例 close() 不抛")
def e2(cid, desc):
    ws = D.WSClient("ws://127.0.0.1:%d/" % dead_port())
    try:
        ws.close()
        check(cid, desc, True)
    except BaseException as e:
        check(cid, desc, False, "close 抛了 %r" % (e,))


@case("E3", "close() 发 close 帧时连接被另一线程复位（AttributeError）-> 不抛，复位照常完成")
def e3(cid, desc):
    class _Sock(object):
        def close(self):
            pass
    ws = D.WSClient("ws://127.0.0.1:1/")
    ws.sock = _Sock()
    ws.connected = True

    def boom(opcode, payload):
        # 模拟「检查完还在连着、真要发时 sock 已被 reset() 置空」
        raise AttributeError("'NoneType' object has no attribute 'sendall'")
    ws._send_frame = boom
    try:
        ws.close()
        ok = ws.sock is None and ws.connected is False and ws._stop.is_set()
        check(cid, desc, ok, "sock=%s connected=%s" % (ws.sock, ws.connected))
    except BaseException as e:
        check(cid, desc, False, "exc=%r" % (e,))


# ----- F. 假协议端实测 -----

def start_mock(ws_port, api_port, token=None):
    """拉起 mock_onebot.py 子进程（被测 scripts 目录里那份），等 WS 端口就绪。"""
    exe = [sys.executable, os.path.join(SCRIPTS_DIR, "mock_onebot.py"),
           "--ws-port", str(ws_port), "--api-port", str(api_port)]
    if token:
        exe += ["--token", token]
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(exe, env=env, cwd=SCRIPTS_DIR,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ALL_PROCS.append(proc)
    up = wait_port(ws_port, 10)
    return proc, up


@case("F1", "真 mock_onebot（一次性端口）：WSClient 标准握手能连上")
def f1(cid, desc):
    wp, ap_ = dead_port(), dead_port()
    proc, up = start_mock(wp, ap_)
    ws = None
    try:
        if not up:
            check(cid, desc, False, "mock WS 端口 10 秒内没就绪（exit=%s）"
                  % (proc.poll(),))
            return
        ws = D.WSClient(ws_url(wp), token="anything", idle_timeout=2)
        ws.connect()
        check(cid, desc, ws.connected, "connected=%s" % ws.connected)
    finally:
        close_ws(ws)


@case("F2", "调 get_login_info 得到沙盒账号 {user_id:10000, nickname:mock}")
def f2(cid, desc):
    wp, ap_ = dead_port(), dead_port()
    proc, up = start_mock(wp, ap_)
    ws = None
    try:
        if not up:
            check(cid, desc, False, "mock WS 端口没就绪（exit=%s）" % (proc.poll(),))
            return
        ws = D.WSClient(ws_url(wp), idle_timeout=2)
        ws.connect()
        ws.send_text(json.dumps({"action": "get_login_info", "params": {},
                                 "echo": "e1"}, ensure_ascii=False))
        box, _t = recv_with_deadline(ws, 8)
        msg = box.get("msg")
        data = None
        if msg:
            try:
                data = json.loads(msg).get("data")
            except ValueError:
                pass
        ok = data == {"user_id": 10000, "nickname": "mock"}
        check(cid, desc, ok, "msg=%r" % (msg,))
    finally:
        close_ws(ws)


@case("F3", "mock 带 --token、客户端令牌错 -> 「WS 握手被拒绝: 401」")
def f3(cid, desc):
    wp, ap_ = dead_port(), dead_port()
    proc, up = start_mock(wp, ap_, token="s3cret")
    ws = None
    try:
        if not up:
            check(cid, desc, False,
                  "带 --token 的 mock 没起来（exit=%s；旧 mock 不认这个参数）"
                  % (proc.poll(),))
            return
        ws = D.WSClient(ws_url(wp), token="wrong", idle_timeout=2)
        err = connect_error_of(ws)
        ok = isinstance(err, ConnectionError) and str(err).startswith("WS 握手被拒绝: 401")
        check(cid, desc, ok, "err=%r" % (err,))
    finally:
        close_ws(ws)


@case("F4", "mock 不带 --token 时不校验令牌（现状保持）")
def f4(cid, desc):
    wp, ap_ = dead_port(), dead_port()
    proc, up = start_mock(wp, ap_)
    ws = None
    try:
        if not up:
            check(cid, desc, False, "mock WS 端口没就绪（exit=%s）" % (proc.poll(),))
            return
        ws = D.WSClient(ws_url(wp), token="whatever-token", idle_timeout=2)
        ws.connect()
        check(cid, desc, ws.connected, "connected=%s" % ws.connected)
    finally:
        close_ws(ws)


# ---------- 主流程 ----------

def main():
    info("被测 scripts 目录: %s" % SCRIPTS_DIR)
    for cid, desc, fn in CASES:
        try:
            fn(cid, desc)
        except BaseException as e:
            check(cid, desc, False, "用例异常: %r" % (e,))
    fails = [cid for cid, ok in RESULTS if not ok]
    info("共 %d 条断言，绿 %d 红 %d%s" % (len(RESULTS), len(RESULTS) - len(fails),
                                         len(fails),
                                         ("，红: " + " ".join(fails)) if fails else ""))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    try:
        main()
    finally:
        # 兜底收尾：服务端、子进程、临时目录
        for s in ALL_SERVERS:
            try:
                s.stop()
            except Exception:
                pass
        for p in ALL_PROCS:
            try:
                p.terminate()
                p.wait(5)
            except Exception:
                pass
        gone = [p for p in ALL_PROCS if p.poll() is not None]
        info("mock 子进程已收：%d/%d" % (len(gone), len(ALL_PROCS)))
        shutil.rmtree(_TMP, ignore_errors=True)
        info("临时目录已删: %s (存在=%s)" % (_TMP, os.path.exists(_TMP)))
