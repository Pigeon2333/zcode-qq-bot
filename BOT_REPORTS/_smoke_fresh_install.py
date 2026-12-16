# -*- coding: utf-8 -*-
"""冒烟：全新安装路径——控制令牌文件要有人建（2026-12-11 读代码查出）。

数据目录是空的时候，`token`（控制令牌：daemon 的控制口、管理台、agent、qqctl
都拿它当 X-QQBot-Token）以前没有任何代码创建：qq_services.ensure_daemon 只读它，
没有就返回「daemon 未启动：缺少控制 token（首次请用控制台初始化）」——而那条
「控制台初始化」早就不存在了。新用户装完桌面应用、向导填完点「启动机器人」，
daemon 必然起不来。本机没暴露是因为这个文件是桌面应用之前手工建的。
ui_token（ensure_ui_token）与 ws_token（ensure_ws_token）都有人建，这次给控制令牌
补上同一个做法：ensure_ctl_token——缺了或为空就生成 32 位十六进制、原子写入。

用例组：F1-F6 ensure_ctl_token 的四种盘上状态、写不成、不是合法文本的旧文件，
以及两处同时生成时只有一方建得成（对方先建成／不支持硬链接／六个进程真并发，
每方拿到的都必须与盘上一致——独立审查指出的并发窗口）；F7-F9 ensure_daemon
在空数据目录上不再卡在令牌（打桩 _spawn，看传给 daemon 的两个令牌）；F10 静态
钉住；F11 真拉起：空数据目录＋现取空闲端口＋假协议端（scripts/mock_onebot.py），
用真 ensure_daemon 起 daemon，带生成的令牌查 /status、ws 连上假协议端。

隔离：QQBOT_DATA_DIR 指到一次性临时目录；端口一律启动前现取（绑 0 号端口读回），
每个端口参数都显式给（daemon 的 --port、假协议端的两个端口），绝不碰
3001 / 39763 / 39764 / 39765；不拉起 QQ / NapCat（daemon 自己不拉协议端）。
跑完停掉自己起的进程、删临时目录。零联网、零模型调用。
用法：python BOT_REPORTS/_smoke_fresh_install.py
      QQBOT_SMOKE_SCRIPTS 可指到另一份源码（对改动前的快照跑 RED）。
"""
import atexit
import inspect
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import time

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = (os.environ.get("QQBOT_SMOKE_SCRIPTS")
               or os.path.join(_REPO, "plugins", "qq-bot", "scripts"))
if not os.path.isdir(SCRIPTS_DIR):
    print("FAIL 环境 被测脚本目录不存在：%r" % SCRIPTS_DIR)
    sys.exit(2)
sys.path.insert(0, os.path.join(_REPO, "plugins", "qq-bot", "scripts"))
sys.path.insert(0, SCRIPTS_DIR)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_freshinstall_iso_")
os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_common as C  # noqa: E402
import qq_services as S  # noqa: E402

print("INFO 被测脚本目录 %s" % os.path.abspath(SCRIPTS_DIR))
fails = []
_proc = []          # 自己起的子进程（收尾用）


def chk(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)
        if detail != "":
            print("     实际：%r" % (detail,))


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


def wait_port(port, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if port_open(port):
            return True
        time.sleep(0.25)
    return False


# ---- F1-F6: ensure_ctl_token 的四种盘上状态与原子写 ----
_tdir = tempfile.mkdtemp(prefix="qqbot_fresh_tokens_")
_tp = os.path.join(_tdir, "token")
_has = hasattr(S, "ensure_ctl_token")
chk("F1 有 ensure_ctl_token 这个函数", _has)
if _has:
    t1 = S.ensure_ctl_token(_tp)
    with open(_tp, "r", encoding="utf-8") as f:
        disk1 = f.read()
    chk("F1b 文件不存在 → 生成 32 位十六进制并落盘",
        isinstance(t1, str) and len(t1) == 32
        and all(c in "0123456789abcdef" for c in t1) and disk1 == t1, (t1, disk1))
    chk("F2 再调一次原样返回、文件不变",
        S.ensure_ctl_token(_tp) == t1 and open(_tp, "r", encoding="utf-8").read() == t1)
    with open(_tp, "w", encoding="utf-8") as f:
        f.write("   \n")
    t3 = S.ensure_ctl_token(_tp)
    chk("F3 内容是空白 → 当作没有、重新生成",
        isinstance(t3, str) and len(t3) == 32 and t3 != "", t3)
    with open(_tp, "w", encoding="utf-8") as f:
        f.write("existing-token-value\n")
    t4 = S.ensure_ctl_token(_tp)
    chk("F4 已有内容 → 原样返回（去掉首尾空白）、不改写文件",
        t4 == "existing-token-value"
        and open(_tp, "r", encoding="utf-8").read() == "existing-token-value\n", t4)
    chk("F5 目录里只有 token 一个文件（原子写不留临时文件）",
        os.listdir(_tdir) == ["token"], os.listdir(_tdir))
    chk("F6 不带参数时落在数据目录的 token 文件",
        callable(S.ensure_ctl_token)
        and str(inspect.signature(S.ensure_ctl_token).parameters.get(
            "path", None).default) == "None")

    # ---- 并发生成：两处同时拉 daemon 时不能各拿到不同的令牌 ----
    with open(_tp, "wb") as f:
        f.write(b"\xff\xfe\x00zz")          # 不是合法 UTF-8 的旧文件
    t5 = S.ensure_ctl_token(_tp)
    chk("F6b 旧文件不是合法文本 → 当作没有、重新生成",
        isinstance(t5, str) and len(t5) == 32
        and open(_tp, "r", encoding="utf-8").read() == t5, t5)
    _blocker = os.path.join(_tdir, "blocker")
    with open(_blocker, "w") as f:
        f.write("x")
    t6 = S.ensure_ctl_token(os.path.join(_blocker, "token"))   # 上级是个普通文件
    chk("F6c 写不成（上级目录建不出来）→ 返回空串、不抛", t6 == "", t6)
    os.unlink(_tp)
    _real_link = os.link
    _other = "competitor" + "0" * 23 + "ff"

    def _link_other_first(src, dst):
        # 模拟「另一方抢先建成了目标」：对方先写好目标，再告诉我们目标已存在
        with open(dst, "w", encoding="utf-8") as f:
            f.write(_other + "\n")
        raise FileExistsError(17, "File exists", dst, 183)

    os.link = _link_other_first
    try:
        t7 = S.ensure_ctl_token(_tp)
    finally:
        os.link = _real_link
    chk("F6d 并发时对方先建成 → 沿用对方写的令牌、不覆盖",
        t7 == _other and open(_tp, "r", encoding="utf-8").read() == _other + "\n", (t7,))

    def _link_unsupported(src, dst):
        raise OSError(1, "Operation not permitted", dst, 5)

    os.unlink(_tp)
    os.link = _link_unsupported
    try:
        t8 = S.ensure_ctl_token(_tp)
    finally:
        os.link = _real_link
    chk("F6e 文件系统不支持硬链接 → 退回整份替换、照样建得成",
        isinstance(t8, str) and len(t8) == 32
        and open(_tp, "r", encoding="utf-8").read() == t8, t8)
    chk("F6f 以上几步之后目录里只有该有的文件（没有临时文件）",
        sorted(os.listdir(_tdir)) == ["blocker", "token"], sorted(os.listdir(_tdir)))
    # 真多进程同时生成：六个进程各调一次，返回值与盘上内容必须完全一致
    os.unlink(_tp)
    _procs = []
    try:
        _code = ("import sys; sys.path.insert(0, sys.argv[1]); import qq_services as S; "
                 "sys.stdout.write(S.ensure_ctl_token(sys.argv[2]))")
        for _ in range(6):
            _procs.append(subprocess.Popen(
                [sys.executable, "-c", _code, SCRIPTS_DIR, _tp],
                env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)))
        _outs = [pr.communicate(timeout=40)[0].decode("utf-8", "replace").strip()
                 for pr in _procs]
    finally:
        for pr in _procs:
            try:
                if pr.poll() is None:
                    pr.kill()
            except Exception:
                pass
    _disk = open(_tp, "r", encoding="utf-8").read()
    chk("F6g 六个进程同时生成：每个进程拿到的与盘上写的完全一致",
        len(set(_outs)) == 1 and _outs[0] == _disk and len(_disk) == 32,
        (len(set(_outs)), len(_disk)))
    chk("F6h 多进程之后目录里仍然只有该有的文件",
        sorted(os.listdir(_tdir)) == ["blocker", "token"], os.listdir(_tdir))
shutil.rmtree(_tdir, ignore_errors=True)

# ---- F7-F9: ensure_daemon 在空数据目录上不再卡在令牌 ----
_dp, _wp, _ap = free_port(), free_port(), free_port()
_cfg = {"daemon_port": _dp, "napcat_ws_port": _wp, "agent_admin_port": _ap}
for _n in ("token", "ws_token", "ui_token"):
    _p = pathlib.Path(C.DATA_ROOT) / _n
    if _p.exists():
        _p.unlink()
_spawn_calls = []
_orig_spawn, _orig_wait, _orig_open = S._spawn, S.wait_port, S.port_open
_orig_ident = getattr(S, "identify_component", None)


class _FakeUpProc:
    """_spawn 桩的返回值：WP-25 的 _ensure_component 会对返回值查 poll()——
    桩里的「daemon」一直在跑，poll 恒 None。"""

    pid = 424242

    def poll(self):
        return None


_up = {"serving": False}


def _spawn_rec(script, args, log_name):
    _spawn_calls.append((script, list(args)))
    _up["serving"] = True            # 拉起后桩里的「daemon」把端口服务起来
    return _FakeUpProc()


def _port_open_rec(port):
    # 拉起前端口没人听（F7 场景：空数据目录＋空闲端口）；拉起后端口「通了」。
    # 与旧桩 port_open=False + wait_port=True 表达同一个场景（daemon 成功起来），
    # 只是「通」的时间点从 wait_port 挪到了 _spawn 之后（WP-25 的流程）。
    return bool(_up["serving"]) and int(port) == int(_cfg["daemon_port"])


def _ident_rec(kind, port, timeout=0.8):
    # 拉起后端口上的组件自证是「本数据目录的」——旧实现等价于 wait_port=True
    if _up["serving"] and kind == "daemon" and int(port) == int(_cfg["daemon_port"]):
        return ("ours", 424242)
    return (None, None)


S._spawn = _spawn_rec
S.wait_port = lambda port, timeout_sec, step=1.5: True
S.port_open = _port_open_rec
if _orig_ident is not None:
    S.identify_component = _ident_rec
try:
    _msg = S.ensure_daemon(dict(_cfg))
    _tok = S.read_token_file("token") if hasattr(S, "read_token_file") else ""
    _ws = S.read_token_file("ws_token") if hasattr(S, "read_token_file") else ""
    chk("F7 空数据目录上 ensure_daemon 不再卡在控制令牌", _msg == "daemon 已启动", _msg)
    _args = _spawn_calls[0][1] if _spawn_calls else []
    chk("F7b 传给 daemon 的 --ctl-token 是刚生成的控制令牌",
        "--ctl-token" in _args and _args[_args.index("--ctl-token") + 1] == _tok
        and len(_tok) == 32, (_args[:2], len(_tok)))
    chk("F7c 传给 daemon 的 --ws-token 是协议端令牌（与控制令牌不同）",
        "--ws-token" in _args and _args[_args.index("--ws-token") + 1] == _ws
        and len(_ws) == 32 and _ws != _tok, len(_ws))
    chk("F7d --port 是给定的空闲端口、不是生产端口",
         "--port" in _args and _args[_args.index("--port") + 1] == str(_dp)
         and _dp not in (3001, 39763, 39764, 39765), _dp)
    chk("F7e 两个令牌文件都落了盘",
        os.path.isfile(str(pathlib.Path(C.DATA_ROOT) / "token"))
        and os.path.isfile(str(pathlib.Path(C.DATA_ROOT) / "ws_token")))
    # 生成失败：文案不再指向不存在的「控制台初始化」，也不去拉 daemon
    if _has:
        _orig_ens = S.ensure_ctl_token
        S.ensure_ctl_token = lambda path=None: ""
        _spawn_calls.clear()
        _up["serving"] = False    # F8 是新的拉起尝试：端口重新回到没人听的状态
        _msg2 = S.ensure_daemon(dict(_cfg))
        chk("F8 令牌生成失败 → 报未启动、不拉 daemon、不再提「控制台初始化」",
            ("未启动" in _msg2) and ("控制台初始化" not in _msg2)
            and not _spawn_calls, (_msg2, _spawn_calls))
        S.ensure_ctl_token = _orig_ens
finally:
    S._spawn, S.wait_port, S.port_open = _orig_spawn, _orig_wait, _orig_open
    if _orig_ident is not None:
        S.identify_component = _orig_ident

# ---- F10: 静态钉住 ----
_src = inspect.getsource(S.ensure_daemon)
chk("F10a ensure_daemon 的源码里没有「缺少控制 token」那条老路",
    "缺少控制 token" not in _src and "控制台初始化" not in _src)
chk("F10b ensure_daemon 调的是 ensure_ctl_token", "ensure_ctl_token(" in _src)

# ---- F11: 真拉起（空数据目录＋现取端口＋假协议端） ----
if _has:
    for _n in ("token", "ws_token", "ui_token"):
        _p = pathlib.Path(C.DATA_ROOT) / _n
        if _p.exists():
            _p.unlink()
    _mp = free_port()
    _mock = None
    try:
        _logf = open(os.path.join(_SMOKE_OWN_DATA_DIR, "mock.log"), "w", encoding="utf-8")
        _mock = subprocess.Popen(
            [sys.executable, os.path.join(SCRIPTS_DIR, "mock_onebot.py"),
             "--ws-port", str(_wp), "--api-port", str(_mp)],
            cwd=_SMOKE_OWN_DATA_DIR, stdout=_logf, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        _proc.append(_mock)
        chk("F11 假协议端起来了（现取的空闲端口）", wait_port(_wp, 15), _wp)
        _t0 = time.time()
        _msg3 = S.ensure_daemon(dict(_cfg))
        chk("F11a 真 ensure_daemon：空数据目录上 daemon 已启动",
            _msg3 == "daemon 已启动", (_msg3, round(time.time() - _t0, 1)))
        if _msg3 == "daemon 已启动":
            _tok3 = S.read_token_file("token")
            _conn_ok, _ws_ok = False, False
            import http.client
            _end = time.time() + 20
            while time.time() < _end:
                try:
                    _c = http.client.HTTPConnection("127.0.0.1", _dp, timeout=4)
                    _c.request("GET", "/status", headers={"X-QQBot-Token": _tok3})
                    _r = _c.getresponse()
                    _body = _r.read().decode("utf-8", "replace")
                    _c.close()
                    if _r.status == 200:
                        _conn_ok = True
                        _ws_ok = json.loads(_body).get("ws_connected") is True
                        if _ws_ok:
                            break
                except Exception:
                    pass
                time.sleep(0.5)
            chk("F11b 带刚生成的控制令牌查 /status 得到 200", _conn_ok)
            chk("F11c daemon 用生成的协议端令牌连上了假协议端（ws_connected）", _ws_ok)
            _stop = S.stop_daemon(dict(_cfg))
            chk("F11d 用同一个令牌停掉 daemon", "已停止" in _stop or "已强制结束" in _stop,
                _stop)
            chk("F11e 端口已释放", not port_open(_dp))
    finally:
        if _mock is not None:
            try:
                _mock.terminate()
                _mock.wait(timeout=8)
            except Exception:
                try:
                    _mock.kill()
                except Exception:
                    pass
        try:
            _logf.close()
        except Exception:
            pass
else:
    for _n in ("F11 假协议端起来了（现取的空闲端口）",):
        chk(_n, False, "没有 ensure_ctl_token，真拉起一组不跑")


def _cleanup():
    for _p in list(_proc):
        try:
            if _p.poll() is None:
                _p.kill()
        except Exception:
            pass
    try:
        S.stop_daemon(dict(_cfg))
    except Exception:
        pass
    shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)


atexit.register(_cleanup)
print()
print("失败 %d 项: %s" % (len(fails), fails) if fails else "全部通过 ✓")
_cleanup()
if os.path.isdir(_SMOKE_OWN_DATA_DIR):
    print("注意：隔离目录没能删净 %s" % _SMOKE_OWN_DATA_DIR)
else:
    print("隔离目录已删净：%s" % _SMOKE_OWN_DATA_DIR)
sys.exit(1 if fails else 0)
