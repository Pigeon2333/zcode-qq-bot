# -*- coding: utf-8 -*-
"""冒烟：更新器下载「多久没收到字节就放弃直连」（Z-6）。

背景：_https 的读循环原用 resp.read(262144)——要攒够 256KB 才回调一次
on_chunk，直连中途卡住只能等 60 秒读超时才抛异常，改走镜像要 64 秒后。
改动：STALL_SEC=15；_https 给 stall 时先 connect() 再 sock.settimeout(stall)
再 request（连接握手超时不变）；读循环改 read1(262144)——来一点就回调，
「30 秒不足 4MB」的过慢判断能及时触发；_fetch_to 传 stall=STALL_SEC。

全离线：QQBOT_DATA_DIR 在 import 被测模块前指到系统临时目录；
http.client.HTTPSConnection 全程打桩（不连任何真实网络，不碰生产端口
39763/39764/39765，不读写 ~/.zcode-qq-bot）；跑完删临时目录。

场景（对应派单五条，①③各拆两条）：
  T1  _https(stall=15)：先 connect()、再 sock.settimeout(15)、然后 request
  T2  重定向递归把 stall 原样传下去（第二个连接同样先 connect/settimeout）
  T3  stall 不给时不调 connect()、不碰 sock（行为与改动前逐字一致）
  T4  download() 直连读超时 → 自动改走第一个镜像（gh-proxy.com）并成功，
      返回 zip 路径正确、内容字节正确
  T5  直连 + 全部镜像都失败 → 抛出的错误列表以「直连失败：」开头
  T6  STALL_SEC 存在且 ≤ 20
  T7  写 sink 的循环用 read1：假响应 read 一调用就抛、read1 正常返回，
      _fetch_to 下载成功且 read 零调用

用法：python BOT_REPORTS/_smoke_updatestall.py
"""
import hashlib
import http.client as _hc
import os
import pathlib
import shutil
import socket
import sys
import tempfile

TMP = pathlib.Path(tempfile.mkdtemp(prefix="qqbot_updatestall_iso_"))
os.environ["QQBOT_DATA_DIR"] = str(TMP / "data")   # 必须在 import qq 模块之前

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "plugins" / "qq-bot" / "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_update as U  # noqa: E402
import qq_common as C  # noqa: E402

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    if cond:
        n_pass += 1
        print("PASS " + name)
    else:
        fails.append(name)
        tail = (" | " + str(extra)) if extra else ""
        print("FAIL " + name + tail)


# ------------------------------------------------------- 假连接/假响应
class _FakeSock:
    def __init__(self, conn):
        self._conn = conn

    def settimeout(self, v):
        self._conn.events.append("settimeout:%s" % v)


class FakeResponse:
    """sink 用 read 时一律抛 AssertionError（钉住改用 read1）；read1 正常。"""

    def __init__(self, status=200, headers=None, chunks=None, body=b"",
                 read1_exc=None):
        self.status = status
        self._headers = list(headers or [])
        self._chunks = list(chunks) if chunks is not None else None
        self._body = body
        self._pos = 0
        self.read_calls = 0
        self.read1_calls = 0
        self.read1_exc = read1_exc

    def getheader(self, name, default=None):
        for k, v in self._headers:
            if k.lower() == name.lower():
                return v
        return default

    def getheaders(self):
        return list(self._headers)

    def _bump(self, n):
        if self._chunks is not None:
            if not self._chunks:
                return b""
            return self._chunks.pop(0)
        if n is None or n < 0:
            out = self._body[self._pos:]
        else:
            out = self._body[self._pos:self._pos + n]
        self._pos += len(out)
        return out

    def read(self, n=-1):
        self.read_calls += 1
        raise AssertionError("下载循环调用了 read 而不是 read1（Z-6）")

    def read1(self, n=-1):
        self.read1_calls += 1
        if self.read1_exc is not None:
            raise self.read1_exc
        return self._bump(n)


class PlainResponse(FakeResponse):
    """非 sink（JSON/文本）用的响应：read 正常返回，不抛。"""

    def read(self, n=-1):
        self.read_calls += 1
        return self._bump(n)


class FakeConn:
    conns = []      # 按建连顺序记录所有连接对象
    script = {}     # host -> {"responses": [FakeResponse, ...]}（队列跨连接共享）

    def __init__(self, host, timeout=None, context=None):
        self.host = host
        self.timeout = timeout
        self.events = []           # "connect" / "settimeout:<v>" / "request" / ...
        self.sock = _FakeSock(self)
        entry = FakeConn.script.get(host)
        if entry is None:
            raise RuntimeError("打桩未覆盖的连接目标: %r" % host)
        self._entry = entry
        FakeConn.conns.append(self)

    def connect(self):
        self.events.append("connect")

    def request(self, method, path, headers=None):
        self.events.append("request")

    def getresponse(self):
        self.events.append("getresponse")
        seq = self._entry.get("responses") or []
        if not seq:
            raise RuntimeError("打桩脚本耗尽: %r" % self.host)
        return seq.pop(0)

    def close(self):
        self.events.append("close")


_ORIG_HTTPS = _hc.HTTPSConnection
_hc.HTTPSConnection = FakeConn

try:
    # ---------- T6 STALL_SEC 存在且 <= 20 ----------
    chk("T6 STALL_SEC 存在、是正整数且 <= 20",
        hasattr(U, "STALL_SEC") and isinstance(U.STALL_SEC, int)
        and 0 < U.STALL_SEC <= 20,
        getattr(U, "STALL_SEC", "<缺>"))

    # ---------- T1 _https(stall=…) 先 connect 再 settimeout 再 request ----------
    FakeConn.conns = []
    FakeConn.script = {"api.github.com": {"responses": [
        PlainResponse(200, body=b'{"ok": 1}'),
    ]}}
    t1 = None
    try:
        t1 = U._https("api.github.com", "/repos/x/y/releases/latest",
                      allow={"api.github.com"}, stall=15)
    except TypeError as e:
        chk("T1 stall=15：connect → sock.settimeout(15) → request 顺序",
            False, "_https 还不支持 stall：%r" % (e,))
        chk("T1a 返回值不变（200 + 响应体）", False, "前置失败")
    else:
        ev = FakeConn.conns[-1].events
        chk("T1 stall=15：connect → sock.settimeout(15) → request 顺序",
            ev[:3] == ["connect", "settimeout:15", "request"], ev)
        chk("T1a 返回值不变（200 + 响应体）",
            t1[0] == 200 and t1[2] == b'{"ok": 1}', (t1[0], t1[2]))

    # ---------- T2 重定向递归把 stall 原样传下去 ----------
    FakeConn.conns = []
    FakeConn.script = {"api.github.com": {"responses": [
        PlainResponse(302, headers=[("Location",
                                     "https://api.github.com/real")]),
        PlainResponse(200, body=b'{"ok": 2}'),
    ]}}
    try:
        U._https("api.github.com", "/redirect",
                 allow={"api.github.com"}, stall=15)
    except TypeError as e:
        chk("T2 跳转前的连接也带 stall（connect/settimeout/request）",
            False, "_https 还不支持 stall：%r" % (e,))
        chk("T2a 递归后的新连接 stall 原样传下去", False, "前置失败")
    else:
        ev0 = FakeConn.conns[0].events if len(FakeConn.conns) > 1 else ["<只有1个连接>"]
        ev1 = FakeConn.conns[-1].events
        chk("T2 跳转前的连接也带 stall（connect/settimeout/request）",
            len(FakeConn.conns) == 2 and ev0[:3] == ["connect",
                                                     "settimeout:15", "request"],
            (len(FakeConn.conns), ev0))
        chk("T2a 递归后的新连接 stall 原样传下去",
            ev1[:3] == ["connect", "settimeout:15", "request"], ev1)

    # ---------- T3 stall 不给时不调 connect()、不碰 sock ----------
    FakeConn.conns = []
    FakeConn.script = {"api.github.com": {"responses": [
        PlainResponse(200, body=b'{"ok": 3}'),
    ]}}
    st, _h, body = U._https("api.github.com", "/plain",
                            allow={"api.github.com"})
    ev = FakeConn.conns[-1].events
    chk("T3 无 stall：直接 request，零 connect、零 settimeout",
        st == 200 and "connect" not in ev and "settimeout" not in ev
        and ev[0] == "request", ev)

    # ---------- T4 download：直连读超时 → 第一个镜像接管成功 ----------
    zip_bytes = b"PK-zip-bytes-0.5.24"
    want_sha = hashlib.sha256(zip_bytes).hexdigest()
    info = {"ok": True, "latest": "0.5.24", "size": len(zip_bytes),
            "sha256": want_sha,
            "asset_api": "https://api.github.com/repos/o/r/assets/1",
            "browser_url": "https://github.com/o/r/releases/download"
                           "/v0.5.24/app-win-x64.zip"}
    FakeConn.conns = []
    FakeConn.script = {
        "github.com": {"responses": [
            FakeResponse(200, headers=[("Content-Length",
                                        str(len(zip_bytes)))],
                         read1_exc=socket.timeout("读超时（直连卡住）")),
        ]},
        "gh-proxy.com": {"responses": [
            FakeResponse(200, headers=[("Content-Length",
                                        str(len(zip_bytes)))],
                         chunks=[zip_bytes[:3], zip_bytes[3:]]),
        ]},
    }
    ud = C.DATA_ROOT / "updates"
    dest = None
    try:
        dest = U.download(info, cfg={"update_mirror": "auto"})
    except Exception as e:
        chk("T4 直连读超时后改走第一个镜像（gh-proxy.com）并成功",
            False, "download 抛异常：%r" % (e,))
        chk("T4a 返回的 zip 路径正确、part 已替走、STATE.zip 同步",
            False, "前置失败")
    else:
        hosts = [c.host for c in FakeConn.conns]
        chk("T4 直连读超时后改走第一个镜像（gh-proxy.com）并成功",
            dest is not None and dest.read_bytes() == zip_bytes
            and hosts == ["github.com", "gh-proxy.com"],
            (hosts, str(dest)))
        chk("T4a 返回的 zip 路径正确、part 已替走、STATE.zip 同步",
            str(dest).replace("\\", "/").endswith("updates/update-0.5.24.zip")
            and not (ud / "update-0.5.24.part").exists()
            and U.status().get("zip") == str(dest),
            (str(dest), U.status().get("zip")))

    # ---------- T5 直连 + 全部镜像都失败 → 错误列表以「直连失败：」开头 ----------
    FakeConn.conns = []
    FakeConn.script = {
        "github.com": {"responses": [
            FakeResponse(200, headers=[("Content-Length", "9")],
                         read1_exc=socket.timeout("读超时（直连卡住）")),
        ]},
        "gh-proxy.com": {"responses": [
            FakeResponse(200, headers=[("Content-Length", "9")],
                         read1_exc=RuntimeError("镜像1挂了")),
        ]},
        "ghfast.top": {"responses": [
            FakeResponse(200, headers=[("Content-Length", "9")],
                         read1_exc=RuntimeError("镜像2挂了")),
        ]},
    }
    msg = ""
    try:
        U.download(info, cfg={"update_mirror": "auto"})
        chk("T5 全部失败时抛 RuntimeError", False, "没有抛异常")
    except RuntimeError as e:
        msg = str(e)
    chk("T5 错误列表第一项是直连失败、其后两个镜像失败",
        msg.startswith("直连失败：")
        and "镜像 https://gh-proxy.com/ 失败" in msg
        and "镜像 https://ghfast.top/ 失败" in msg, msg)

    # ---------- T7 写 sink 的循环用 read1（read 一调用就抛） ----------
    FakeConn.conns = []
    FakeConn.script = {"github.com": {"responses": [
        FakeResponse(200, headers=[("Content-Length", "4")],
                     chunks=[b"xx", b"yy"]),
    ]}}
    part = TMP / "part" / "t7.zip.part"
    part.parent.mkdir(parents=True, exist_ok=True)
    resp = FakeResponse(200, headers=[("Content-Length", "4")],
                        chunks=[b"xx", b"yy"])
    FakeConn.conns = []
    FakeConn.script = {"github.com": {"responses": [resp]}}
    size = None
    try:
        size = U._fetch_to("https://github.com/x.zip", "", part, 4,
                           allow={"github.com"}, tag="t7")
    except Exception as e:
        chk("T7 read1 循环：下载成功、字节逐片写齐、read 零调用、read1 读到 EOF",
            False, "_fetch_to 抛异常：%r" % (e,))
    else:
        chk("T7 read1 循环：下载成功、字节逐片写齐、read 零调用、read1 读到 EOF",
            size == 4 and part.read_bytes() == b"xxyy"
            and resp.read_calls == 0 and resp.read1_calls == 3,
            (size, resp.read_calls, resp.read1_calls))
finally:
    _hc.HTTPSConnection = _ORIG_HTTPS
    for _p in TMP.rglob("*"):
        try:
            if _p.is_file():
                os.chmod(_p, 0o666)
        except OSError:
            pass
    shutil.rmtree(TMP, ignore_errors=True)
    print("# 临时目录已清理: exists=%s" % TMP.exists())

print()
print("%d 项通过，%d 项失败" % (n_pass, len(fails)))
sys.exit(1 if fails else 0)
