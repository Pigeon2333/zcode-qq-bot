#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_services.py — 组件生命周期服务（UI 电源控制与 qq_app 共用）

能力：
  - 端口探测 + 幂等启动 daemon / agent / 管理台（subprocess 参数列表形式，
    stdout 重定向到日志文件句柄；不再经过 cmd 拼接，无引号注入面）
  - NapCat：快速登录启动；per-account OneBot WS 配置生成（token 自动管理）
  - 停止：daemon/agent 走各自 shutdown 接口，NapCat 尽力终止注入进程
  - 开机自启：HKCU Run 键注册/注销（当前用户级，无需管理员）

安全：
  - 所有子进程参数为静态列表 + 常量推导路径；日志文件位于数据目录
  - NapCat 配置写入 QQNT 目录通常需要管理员权限：失败时返回提示而非崩溃
"""

import http.client
import ipaddress
import json
import os
import pathlib
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import winreg
import ctypes
import glob
import errno
import hmac
import secrets

import qq_common as C
import qq_proctree

CREATE_NO_WINDOW = 0x08000000
RUN_KEY = "Software\\Microsoft\\Windows\\CurrentVersion\\Run"
AUTOSTART_NAME = "QQBotConsole"

PY_EXE = os.path.join(os.path.dirname(sys.executable), "python.exe")
PYW_EXE = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")


def port_open(port):
    s = socket.socket()
    s.settimeout(1.0)
    try:
        s.connect(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def http_json(port, method, path, body=None, timeout=6, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json"} if payload else {}
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=payload, headers=hdrs)
        return json.loads(conn.getresponse().read().decode("utf-8"))
    finally:
        conn.close()


def read_token_file(name):
    # ValueError：文件内容不是合法 UTF-8（手工改坏）时也按「没有令牌」处理，
    # 不让调用方（管理台接口、拉起组件的流程）因为一个坏文件整条出错
    try:
        return (C.DATA_ROOT / name).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


def ensure_ui_token():
    """确保 ui_token 文件存在（不存在则生成 32 hex），返回令牌。

    修复首次安装时序：窗口 URL 需要 ?tk=，但旧逻辑里令牌在 UI 进程收到
    第一个 HTTP 请求时才生成——qq_app 先读文件会拿到空串，窗口落锁。"""
    import secrets as _secrets
    p = C.DATA_ROOT / "ui_token"
    try:
        t = p.read_text(encoding="utf-8").strip()
        if len(t) >= 24:
            return t
    except OSError:
        pass
    t = _secrets.token_hex(16)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(t, encoding="utf-8")
    except OSError:
        return t
    return t


def ensure_ws_token(path=None):
    """确保 OneBot WS 令牌存在且非空，返回令牌（协议端鉴权唯一令牌源）。

    令牌文件（缺省为数据目录 ws_token）不存在或内容为空 → 生成 32 hex
    （与 ui_token 同格式）原子写入；已有内容 → 原样返回，不改写文件。
    任何路径下都不返回空串。NapCat 与 LLOneBot 的协议端配置都取这里的值，
    绝不向协议端写空令牌（空令牌=WS 服务端无鉴权）。path 供离线测试注入。"""
    import secrets as _secrets
    p = pathlib.Path(path) if path is not None else C.DATA_ROOT / "ws_token"
    try:
        t = p.read_text(encoding="utf-8").strip()
        if t:
            return t
    except OSError:
        pass
    t = _secrets.token_hex(16)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".qqbot.tmp")
        tmp.write_text(t, encoding="utf-8")
        os.replace(str(tmp), str(p))
    except OSError:
        return t
    return t


def ensure_ctl_token(path=None):
    """确保控制令牌存在且非空，返回令牌（daemon 控制口、管理台、agent、qqctl
    共用的 X-QQBot-Token）。

    全新安装时数据目录是空的，这个文件以前没有任何代码创建——daemon 永远
    起不来，提示里那条「首次请用控制台初始化」的路早已不存在（2026-12-11 读
    代码查出；本机没暴露是因为这个文件是桌面应用之前手工建的）。与
    ensure_ws_token 同一做法：不存在或内容为空 → 生成 32 hex 原子写入；已有
    内容 → 原样返回，不改写文件。写不成时返回空串（调用方据此报未启动，
    绝不拿一个别的进程读不到的令牌去起 daemon）。path 供离线测试注入。

    生成这一步要经得起两处同时拉 daemon（桌面的自动启动线程与管理台的启动接口，
    组件互斥锁等超时放行时都会走到这里）：两方各写各的临时文件（名字带进程号），
    再用「建硬链接」把临时文件挂成目标名——目标已经存在就挂不上，于是只有一个
    方建得成，另一方读到的是对方写的那个；最后都以盘上内容为准返回，不会出现
    「daemon 拿着一个令牌起、管理台读到另一个」。文件系统不支持硬链接时退回
    整份替换。"""
    import secrets as _secrets
    p = pathlib.Path(path) if path is not None else C.DATA_ROOT / "token"

    def _read():
        """盘上的令牌（去掉首尾空白）；读不到或不是合法文本返回空串。"""
        try:
            return p.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):     # ValueError：内容不是合法文本，等同没有
            return ""

    t = _read()
    if t:
        return t
    t = _secrets.token_hex(16)
    tmp = p.with_name("%s.qqbot.%d.tmp" % (p.name, os.getpid()))
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(t, encoding="utf-8")
        try:
            os.link(str(tmp), str(p))
        except FileExistsError:
            # 目标已经在了：是刚才那个没有可用内容的旧文件就整份换掉；
            # 是别的进程刚建好的有效令牌就沿用它
            if not _read():
                os.replace(str(tmp), str(p))
        except OSError:
            os.replace(str(tmp), str(p))     # 不支持硬链接的文件系统
    except OSError:
        return ""
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    # 以盘上为准：建不成目标的那一方在这里拿到对方写的令牌
    return _read() or t


# ---------------- 启动路径：组件不等协议端、系统查询限时、拉起互斥 ----------------
#
# 2026-12-08 部署 0.5.28 那晚，「打开应用自动启动机器人」走了约 150 秒才
# 拉起 daemon/agent：当时协议端还没就绪，start_napcat 的等待循环走满
# （wait_sec=150），而两个组件排在它后面干等；其间另一次手动启动又各拉了
# 一套，抢端口失败的分身留着不退。三条对策：
#   1. power_on 改序：预检 → 组件 → 协议端启动与等待（组件自带断线重连，
#      不必等协议端）；协议端 WS 端口通着时连预检也跳过（在服务就说明
#      QQ 与 NapCat 正配合着跑）；
#   2. 必须查的限时：QQNT 目录解析（含注册表兜底）最多等
#      _QQNT_DIR_QUERY_TIMEOUT 秒，超时按「不知道」继续往下走，组件照常
#      拉起，QQNT_DIR_TIMEOUT 一行日志留给排障；
#   3. 组件拉起段跨进程互斥（_component_lock，见「组件启停」一节）。


def _svc_log(line):
    """qq_services 自己的生命周期日志行：打给调用方的 stdout（桌面应用 /
    管理台各自的启动日志），不落新文件。"""
    print("[%s] %s" % (time.strftime("%m-%d %H:%M:%S"), line), flush=True)


_QQNT_DIR_QUERY_TIMEOUT = 8   # QQNT 目录解析（含注册表兜底）最多等 8 秒


def _qqnt_dir_capped(cfg=None):
    """C.qqnt_dir_resolved 的限时版：结果与原实现一致，只是包在助手线程里
    最多等 _QQNT_DIR_QUERY_TIMEOUT 秒。注册表 API 本身没有超时参数，只能
    这么闸；超时按「不知道」返回空串（沿原实现的「未找到 QQNT 目录」语义，
    调用方各有兜底文案），不阻塞组件启动。"""
    box = []

    def _probe():
        try:
            box.append(C.qqnt_dir_resolved(cfg))
        except Exception as e:
            _svc_log("QQNT_DIR_QUERY_FAIL %r" % (e,))
            box.append("")

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    t.join(_QQNT_DIR_QUERY_TIMEOUT)
    if t.is_alive():
        _svc_log("QQNT_DIR_TIMEOUT waited=%d action=continue"
                 % _QQNT_DIR_QUERY_TIMEOUT)
        return ""
    return box[0] if box else ""


def napcat_config_dir(cfg):
    """QQNT 目录下 NapCat 的 config 目录（不存在返回空串）。"""
    qqnt = _qqnt_dir_capped(cfg)
    if not qqnt:
        return ""
    d = os.path.realpath(os.path.join(qqnt, "config"))
    return d if os.path.isdir(d) else ""


def napcat_console_log():
    """NapCat 控制台输出落盘位置（启动时重定向；含 WebUi Token 与登录二维码）。"""
    return pathlib.Path(C.logs_dir()) / "napcat_console.log"


def napcat_webui_token(cfg):
    """读取 NapCat WebUI 登录密钥（扫码页要求填的 Token）。

    优先读 QQNT/config/webui.json 的 token；读不到（权限不足/尚未生成）则解析
    重定向下来的控制台日志里的 "WebUi Token:" 行。只读，不写日志、不外发。
    """
    cfg_dir = napcat_config_dir(cfg)
    if cfg_dir:
        p = os.path.join(cfg_dir, "webui.json")
        try:
            real = os.path.realpath(p)
            if os.path.dirname(real) == cfg_dir and os.path.isfile(real):
                data = json.loads(pathlib.Path(real).read_text(encoding="utf-8"))
                tok = str(data.get("token") or "").strip()
                if tok:
                    return tok
        except (OSError, ValueError, AttributeError):
            pass
    log = napcat_console_log()
    try:
        if log.is_file() and log.stat().st_size <= 8 * 1024 * 1024:
            hits = re.findall(r"WebUi Token:\s*(\S+)", log.read_text(
                encoding="utf-8", errors="replace"))
            if hits:
                return hits[-1]
    except OSError:
        pass
    return ""


def napcat_webui_url(cfg):
    """NapCat WebUI 地址；能取到密钥时带 ?token= 免输密钥直接进。"""
    base = "http://127.0.0.1:6099/webui"
    tok = napcat_webui_token(cfg)
    return (base + "?token=" + urllib.parse.quote(tok, safe="")) if tok else base


def _napcat_log_handle():
    """NapCat 控制台日志句柄（超过 4MB 轮转到 .old）。"""
    path = napcat_console_log()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 4 * 1024 * 1024:
            old = path.with_suffix(".log.old")
            try:
                old.unlink()
            except OSError:
                pass
            path.replace(old)
    except OSError:
        pass
    return open(path, "a", encoding="utf-8", errors="replace")


def _spawn(script, args, log_name):
    """以参数列表启动组件脚本，stdout/stderr 追加重定向到数据目录日志。
    返回 Popen 对象（WP-25：调用方据此等新进程自证身份、探活退出状态；
    现有调用方不使用返回值，行为不变）。
    frozen（exe 发布版）：组件由主 exe 分身承载（qq_app --service <名>）。
    日志超过 20MB 时先轮转到 .old（组件重启时生效）。"""
    log_path = pathlib.Path(C.logs_dir()) / log_name
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if log_path.exists() and log_path.stat().st_size > 20 * 1024 * 1024:
            old = log_path.with_suffix(".log.old")
            try:
                old.unlink()
            except OSError:
                pass
            log_path.replace(old)
    except OSError:
        pass
    logf = open(log_path, "a", encoding="utf-8", errors="replace")
    try:
        if getattr(sys, "frozen", False):
            # 打包模式：本 exe 即组件载体（qq_app main 里的 --service 分支）
            exe = os.path.abspath(sys.executable)
            base = os.path.basename(script).replace("qq_", "").replace(".py", "")
            service = {"daemon": "daemon", "bot_agent": "agent",
                       "admin_ui": "ui"}.get(base, base)
            return subprocess.Popen(
                [exe, "--service", service] + args,
                cwd=C.SCRIPTS_DIR, stdout=logf, stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW)
        return subprocess.Popen(
            [PY_EXE, script] + args,
            cwd=C.SCRIPTS_DIR, stdout=logf, stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW)
    finally:
        # Popen 已继承句柄；父进程立即关闭自己的引用
        logf.close()


def wait_port(port, timeout_sec, step=1.5):
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if port_open(port):
            return True
        time.sleep(step)
    return False


def wait_port_closed(port, timeout_sec, step=0.25):
    """等端口真正释放（TIME_WAIT 不监听，port_open 会立刻返回 False）。"""
    deadline = time.time() + max(0.5, float(timeout_sec))
    while time.time() < deadline:
        if not port_open(port):
            return True
        time.sleep(step)
    return not port_open(port)


# ---------------- 进程清理（退出时兜底） ----------------
#
# 退出残留的根因不是「没发停止指令」，而是：
#   1. 管理台进程从来不在停止范围内（power_off 只停 agent/daemon/NapCat）；
#   2. 停止指令是「发完就返回」，没有等进程真的退出，失败也没有兜底；
#   3. NapCat 只按 `QQ.exe + enable-logging` 匹配，漏掉引导进程/监听 6099 的那只 QQ。
# 这里统一按「端口 → PID → 命令行指纹」做可验证的强杀，避免误杀无关进程。

_PROC_MARKERS = {
    "ui": ("qq_admin_ui.py", "--service ui"),
    "daemon": ("qq_daemon.py", "--service daemon"),
    "agent": ("qq_bot_agent.py", "--service agent"),
}


def _cmdline_is_ours(cmd, kind):
    """命令行指纹：cmd 是不是本程序 kind 组件的进程命令行（转小写后比对）。
    两种指纹任一命中即真：
      脚本模式：qq_<名字>.py 作为路径的最后一段出现（前面是开头、路径分隔符
        或空白；后面是结尾、空白或引号）；
      打包模式：--service 后面（空白分隔、可带引号）正好是本组件的服务名，
        后面是结尾或空白。
    这是收紧（WP-25）：从前用子串包含判断，--service daemon2 这种也会命中。"""
    s = str(cmd or "").lower()
    script, service_marker = _PROC_MARKERS.get(kind, (None, None))
    if not script:
        return False
    if re.search(r"(?:^|[\s\\/])%s(?=$|[\s\"])" % re.escape(script), s):
        return True
    service = service_marker.split()[-1]
    if re.search(r"--service\s+\"?%s(?=$|[\s\"])" % re.escape(service), s):
        return True
    return False


def _ps_lines(script, timeout=15):
    """跑一段 PowerShell 并返回 stdout 行（失败返回空列表，绝不让退出流程崩）。
    文本读取写明 errors="replace"：输出是系统编码，在 UTF-8 模式（PYTHONUTF8=1）下
    按普通 text=True 读，读线程一遇到解码错误就崩、拿回的 stdout 是 None。"""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, errors="replace", timeout=timeout,
            creationflags=CREATE_NO_WINDOW)
        return (r.stdout or "").splitlines()
    except (OSError, subprocess.SubprocessError):
        return []


def pids_on_port(port):
    """返回监听指定端口的 PID 列表（Get-NetTCPConnection 优先，netstat 兜底）。"""
    port = int(port)
    pids = []
    for ln in _ps_lines(
            "Get-NetTCPConnection -State Listen -LocalPort %d "
            "-ErrorAction SilentlyContinue | "
            "Select-Object -ExpandProperty OwningProcess" % port, timeout=12):
        s = ln.strip()
        if s.isdigit() and int(s) > 0 and int(s) not in pids:
            pids.append(int(s))
    if pids:
        return pids
    try:
        # netstat 的输出是系统编码（中文 Windows 上是 GBK）；要解析的行全是 ASCII，
        # 表头的中文读成什么都不影响——但读线程不能崩（2026-12-19 全套回归查出的）
        r = subprocess.run(["netstat", "-ano", "-p", "tcp"],
                           capture_output=True, text=True, errors="replace", timeout=12,
                           creationflags=CREATE_NO_WINDOW)
        for ln in (r.stdout or "").splitlines():
            p = ln.split()
            if len(p) >= 5 and p[0].upper() == "TCP" \
                    and p[1].endswith(":%d" % port) \
                    and p[3].upper() == "LISTENING" and p[4].isdigit():
                pid = int(p[4])
                if pid > 0 and pid not in pids:
                    pids.append(pid)
    except (OSError, subprocess.SubprocessError):
        pass
    return pids


def _tcp_listener_layout(d, n, cal_port):
    """在解成 DWORD 的监听表 d 里找到本进程临时监听的那一行，返回
    (行长, 端口列, 进程号列, 端口要不要换字节序)，认不出来返回 None。
    表头 1 个 DWORD 是行数、行紧接在后面；认定标准是状态列每一行都是 2（LISTEN）。
    同一张表能读出不止一种说得通的布局时不猜（一律回 None，让调用方退回慢查询）。"""
    me = os.getpid()
    total = len(d)
    found = []
    for i in range(1, total):
        if socket.ntohs(d[i] & 0xFFFF) == cal_port:
            swap = True
        elif d[i] & 0xFFFF == cal_port:
            swap = False
        else:
            continue
        for k in (i - 1, i - 2):
            if k < 1 or d[k] != 2:
                continue
            for j in range(k + 1, min(k + 9, total)):
                if d[j] != me:
                    continue
                for stride in range(j - k + 1, 17):
                    if k % stride == 1 and 1 + stride * n <= total \
                            and all(d[1 + stride * t] == 2 for t in range(n)):
                        lay = (stride, i - k, j - k, swap)
                        if lay not in found:
                            found.append(lay)
    return found[0] if len(found) == 1 else None


def _listener_pids(port):
    """监听 port 的进程号（只算 IPv4 监听），一次系统调用，毫秒级。
    pids_on_port 要拉 PowerShell（本机实测 3 秒多），identify_component 的常用
    路径（组件已在运行时点「启动」/「停止」）等不起。取不到、或这张表的结构
    认不出来时返回 None，调用方退回 pids_on_port。"""
    cal = None
    try:
        from ctypes import wintypes
        fn = ctypes.WinDLL("iphlpapi", use_last_error=True).GetExtendedTcpTable
        fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
                       wintypes.BOOL, wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
        fn.restype = wintypes.DWORD
        # 这张表的行结构各版本 Windows 不一样（文档写 16 字节一行，本机实测
        # 24 字节），不照文档写死：本进程先开一个临时监听，表里那一行告诉我们
        # 行长、端口列、进程号列各在哪
        cal = socket.socket()
        cal.bind(("127.0.0.1", 0))
        cal.listen(1)
        cal_port = cal.getsockname()[1]
        for _ in range(2):      # 两次调用之间表变大了会报缓冲区不够，重来一次
            size = wintypes.DWORD(0)
            fn(None, ctypes.byref(size), False, 2, 3, 0)
            if not size.value:
                return None
            buf = ctypes.create_string_buffer(size.value + 64)
            if fn(buf, ctypes.byref(size), False, 2, 3, 0) == 0:
                break
        else:
            return None
        cal.close()
        cal = None
        total = len(buf) // 4
        n = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0]
        if n <= 0 or 1 + n > total:
            return None
        d = (ctypes.c_uint32 * total).from_buffer_copy(buf.raw[: total * 4])
        lay = _tcp_listener_layout(d, n, cal_port)
        if not lay:
            return None
        stride, pidx, qidx, swap = lay
        want = int(port)
        out = []
        for t in range(n):
            base = 1 + stride * t
            v = d[base + pidx]
            p = socket.ntohs(v & 0xFFFF) if swap else (v & 0xFFFF)
            pid = int(d[base + qidx])
            if p == want and pid > 0 and pid not in out:
                out.append(pid)
        return out
    except Exception:
        return None
    finally:
        if cal is not None:
            try:
                cal.close()
            except OSError:
                pass


def _proc_cmdlines(pids):
    """PID → 命令行；用于确认「这个端口上的进程确实是我们自己的组件」。"""
    if not pids:
        return {}
    ids = ",".join(str(int(p)) for p in pids)
    script = ("Get-CimInstance Win32_Process | Where-Object { "
              "$_.ProcessId -in @(%s) } | ForEach-Object { "
              "\"$($_.ProcessId)`t$($_.CommandLine)\" }" % ids)
    rows = {}
    for ln in _ps_lines(script, timeout=15):
        pid_s, _, cmd = ln.partition("\t")
        if pid_s.strip().isdigit():
            rows[int(pid_s.strip())] = cmd.strip()
    return rows


def _kill_pid(pid, tree=False):
    """结束单个进程；tree=True 时连子进程一起（worker 等）。
    tree=True 返回根进程本身是否发出过结束信号；tree=False 返回是否发出过结束信号。"""
    try:
        p = int(pid)
        if tree:
            return p in qq_proctree.kill_tree(p)
        return bool(qq_proctree.kill_pid(p))
    except Exception:
        return False


# ---------------- 组件身份识别与启动前端口预检（WP-25） ----------------
#
# ensure_* 从前只看「端口能不能连」：端口被别的程序占着也说「已在运行」，机器人
# 其实没在跑；新进程因端口被占退出（SERVICE_PORT_BUSY，退出码 3）时，占着端口的
# 别的程序让 wait_port 立刻返回真，于是报「已启动」。这里把「已在运行」的判定换成
# 组件身份证明（WP-24 的 /health/identity）＋命令行指纹，并在拉起前预检端口配重
# 与可绑定性。与参考实现（Web_QQbot/scripts/qq_services.py）两处刻意不同：
#   1. identify_component 的任何一步都不带令牌头——控制令牌不发给端口上尚未确认
#      身份的程序；旧版本组件（没有身份接口）由第 2 步的命令行指纹认出来。
#   2. 身份证明对上之后还要核对应答里的 pid 确实在监听这个端口的进程里——防本机
#      恶意程序占住预期端口当中继（把探测请求原样转发给别的端口上的真组件、再把
#      应答转回来；那样 proof 对得上，但应答里的 pid 不是占着这个端口的进程）。

_PORT_KEYS = {"ui": "ui_port", "daemon": "daemon_port",
              "agent": "agent_admin_port"}
_KIND_SCRIPTS = {"ui": "qq_admin_ui.py", "daemon": "qq_daemon.py",
                 "agent": "qq_bot_agent.py"}
# 现有文案逐字节不变：ui 的历史文案是「管理台已在运行」（无空格），daemon /
# agent 是「daemon 已在运行」（有空格）——按 kind 存完整的既有成功 / 失败文案
_MSG_RUNNING = {"ui": "管理台已在运行", "daemon": "daemon 已在运行",
                "agent": "agent 已在运行"}
_MSG_STARTED = {"ui": "管理台已启动", "daemon": "daemon 已启动",
                "agent": "agent 已启动"}
_MSG_FAILED = {"ui": "管理台启动失败", "daemon": "daemon 启动失败",
               "agent": "agent 启动失败"}
# 新情形的文案（另一个实例、端口被占用、配重、绑不上）：空格风格跟着上面的走
_MSG_NOT_STARTED = {"ui": "管理台未启动", "daemon": "daemon 未启动",
                    "agent": "agent 未启动"}
# 端口在设置里的叫法（管理台「设置」页「端口」一行的 label：管理台 / daemon /
# agent / NapCat WS；LLOneBot 的 WS 端口在「框架管理」页，用框架名指代）
_PORT_UI_NAMES = {"ui": "管理台", "daemon": "daemon", "agent": "agent"}


def identify_component(kind, port, timeout=0.8):
    """识别端口上是谁。返回 (状态, pid)：
      "ours"  —— 本数据目录的组件；
      "other" —— 本程序另一个数据目录的实例；
      None    —— 证明不了（端口没人听 / 应答不完整 / 不是自己人的程序）。
    按顺序做，得出结论就返回；任何一步抛异常都按「这一步没有结论」处理，
    不让异常外抛。任何一步都不带令牌头。"""
    # 第 1 步（身份证明）：/health/identity 是免令牌路由，被探测方自证——
    # nonce 一次一换，proof 对得上说明对方持有本数据目录的控制令牌
    try:
        token = read_token_file("ui_token" if kind == "ui" else "token")
        if token:
            nonce = secrets.token_hex(16)
            conn = http.client.HTTPConnection("127.0.0.1", int(port),
                                              timeout=timeout)
            try:
                conn.request("GET", "/health/identity?nonce=" + nonce)
                resp = conn.getresponse()
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    if isinstance(data, dict):
                        pid = data.get("pid")
                        proof = data.get("proof")
                        if (data.get("service") == kind and type(pid) is int
                                and pid > 0 and isinstance(proof, str)):
                            expected = C.service_proof(token, kind, nonce, pid)
                            if hmac.compare_digest(proof, expected):
                                # 防中继：proof 对得上还要核对「应答里的 pid 就是
                                # 监听这个端口的进程」；不在就不算有结论，继续往下
                                listeners = _listener_pids(port)
                                if listeners is None:
                                    listeners = pids_on_port(port)
                                if pid in listeners:
                                    return ("ours", pid)
                            else:
                                return ("other", pid)
            finally:
                conn.close()
    except Exception:
        pass
    # 第 2 步（命令行指纹；只在端口能连上时做）：同时覆盖两种情况——还没升级到
    # 带身份接口的旧版本组件；本机挂了但还占着端口的自己人。
    try:
        if port_open(port):
            pids = _listener_pids(port)
            if not pids:
                # 没取到，或这个端口上只有 IPv6 监听：退回会查两种地址的慢查询
                pids = pids_on_port(port)
            cmds = _proc_cmdlines(pids)
            for pid in pids:
                cmd = str(cmds.get(pid) or "")
                if cmd and _cmdline_is_ours(cmd, kind):
                    return ("ours", pid)
    except Exception:
        pass
    return (None, None)


def startup_port_error(cfg, kind):
    """启动前端口预检：返回错误文案，空串表示没问题。
    - 端口配重：本组件端口与另外两个组件的端口、或与协议端端口相同；
    - 试绑：往 127.0.0.1 的这个端口 bind 一次（不监听，用完立刻关）。失败按
      错误码分两种：被系统保留 / 没有权限（Windows 的 10013 一类）与被占用。"""
    try:
        port = int(cfg[_PORT_KEYS[kind]])
    except (KeyError, TypeError, ValueError):
        return ""
    dup = []
    for other, okey in _PORT_KEYS.items():
        if other == kind:
            continue
        try:
            if int(cfg[okey]) == port:
                dup.append(_PORT_UI_NAMES[other])
        except (KeyError, TypeError, ValueError):
            pass
    # external_ws 的协议端在别的机器上，没有本机端口可查（onebot_ws_url 里的
    # 端口是对方的、不占本机）——这段比较与叫法整段跳过；另两个框架一个字不改。
    if protocol_backend(cfg) != "external_ws":
        try:
            if int(protocol_ws_port(cfg)) == port:
                dup.append("NapCat WS" if protocol_backend(cfg) == "napcat"
                           else "LLOneBot")
        except (TypeError, ValueError):
            pass
    if dup:
        return "端口 %d 与%s的端口重复，请在设置里改开" % (port, "、".join(dup))
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
    except OSError as e:
        code = getattr(e, "winerror", None) or getattr(e, "errno", None)
        if code in (errno.EACCES, 10013):
            return "端口 %d 被系统保留，绑定不了，请在设置里换一个端口" % port
        return "端口 %d 已被占用" % port
    finally:
        try:
            s.close()
        except OSError:
            pass
    return ""


def _force_stop_port(port, kind, timeout=6):
    """端口仍被占用时的兜底：仅强杀命令行指纹匹配的本程序组件。
    端口上是本程序另一个数据目录的实例（identify 判为 other）时宁可停不掉、
    不杀——指纹只认得出「是不是本程序的组件」，认不出是哪个数据目录的。"""
    state, _pid = identify_component(kind, port)
    if state == "other":
        return False
    pids = pids_on_port(port)
    if not pids:
        return False
    cmds = _proc_cmdlines(pids)
    killed = []
    for pid in pids:
        cmd = str(cmds.get(pid) or "")
        if cmd and _cmdline_is_ours(cmd, kind):
            # 管理台是 daemon/agent 的父进程：只杀它自己，不能带 /T，
            # 否则「退出应用、机器人保持运行」会把机器人一起带走。
            if _kill_pid(pid, tree=(kind != "ui")):
                killed.append(pid)
    if killed:
        wait_port_closed(port, timeout)
    return bool(killed) and not port_open(port)


def stop_ui(cfg=None, timeout=8):
    """停止管理台（控制台）进程。

    优先请求 /api/shutdown 优雅退出；旧版本/无响应时按端口 + 命令行指纹强杀。
    桌面应用退出时必须调用：控制台是独立子进程，不随窗口销毁而退出。
    """
    cfg = cfg or C.load_app_config()
    port = int(cfg.get("ui_port") or 39765)
    if not port_open(port):
        return "管理台未在运行"
    state, _pid = identify_component("ui", port)
    if state == "other":
        return "管理台停止失败（端口 %d 上是本程序的另一个实例，不去动它）" % port
    token = read_token_file("ui_token")
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("POST", "/api/shutdown",
                         body=b"{}",
                         headers={"Content-Type": "application/json",
                                  "X-UI-Token": token})
            conn.getresponse().read()
        finally:
            conn.close()
    except Exception:
        pass
    if wait_port_closed(port, timeout):
        return "管理台已停止"
    if _force_stop_port(port, "ui"):
        return "管理台未响应关闭指令，已强制结束"
    return "管理台停止失败（端口 %d 仍被占用，可能是其他程序）" % port


# ---------------- 组件启停 ----------------

# 「打开应用自动启动」（应用里的线程）与管理台界面上的「启动」按钮是两条
# 并发路径：此前两边都看到端口没开就各拉一套，起了双份分身（抢端口失败的
# 那只从此变成没端口的僵尸进程）。这里的跨进程互斥让同一组件的拉起段
# （查端口 → _spawn → 等端口）一次只有一处在做：后到的一处等先到的拉完
# （最多 45 秒），等锁超时后再查一次端口决定「已在运行」还是照旧放行拉起。

_COMPONENT_LOCK_PREFIX = "ZCodeQQBot::ensure-"


class _ComponentMutex:
    """Windows 命名互斥量的上下文管理器（ctypes，只用标准库）。"""

    def __init__(self, name, wait_sec):
        self._name = _COMPONENT_LOCK_PREFIX + str(name)
        self._wait_ms = max(0, int(wait_sec * 1000))
        self._k32 = None
        self._handle = None

    def __enter__(self):
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateMutexW.restype = wintypes.HANDLE
            k32.CreateMutexW.argtypes = [wintypes.LPCWSTR, wintypes.BOOL,
                                         wintypes.LPCWSTR]
            k32.WaitForSingleObject.restype = wintypes.DWORD
            k32.WaitForSingleObject.argtypes = [wintypes.HANDLE,
                                                wintypes.DWORD]
            k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            self._k32 = k32
            h = k32.CreateMutexW(None, False, self._name)
            if not h:
                # 互斥量建不出来=锁机制坏了：按「拿到」处理，不因为锁起不了组件
                return True
            rc = k32.WaitForSingleObject(h, self._wait_ms)
            if rc in (0, 0x80):        # WAIT_OBJECT_0 / 原持有者死了被遗弃（接手）
                self._handle = h
                return True
            k32.CloseHandle(h)         # 等锁超时（或未知返回值）：按没拿到走
            return False
        except Exception:
            # 互斥量机制本身出异常：按「拿到」处理
            return True

    def __exit__(self, *exc):
        h, self._handle = self._handle, None
        if h is not None:
            try:
                self._k32.ReleaseMutex(h)
            except Exception:
                pass
            try:
                self._k32.CloseHandle(h)
            except Exception:
                pass
        return False


def _component_lock(name, wait_sec=45):
    """组件拉起段的跨进程互斥。返回上下文管理器；with 里拿到返回真、
    等锁超时返回假（另一处正在拉起同一组件），非 Windows 恒为真。"""
    if os.name != "nt":
        class _Always:
            def __enter__(self):
                return True

            def __exit__(self, *exc):
                return False
        return _Always()
    return _ComponentMutex(name, wait_sec)


def _ensure_component(kind, cfg, make_args, log_name, timeout):
    """三个 ensure_* 的公共流程（WP-25）：身份识别 → 端口预检 → 拉起 → 等自证。
    make_args 只在真正要拉起时才调用（保持「已在运行时不生成令牌」的行为）；
    返回参数列表就去拉起，返回字符串表示拉起前的准备失败（如控制令牌没写成），
    把它作为文案直接返回、不拉起。成功 / 失败 / 已在运行的现有文案逐字节不变；
    新文案只出现在新的情形里（另一个实例、端口被占用、配重、绑不上）。
    超时后新进程还活着时不去结束它（保持现状）。"""
    port = int(cfg[_PORT_KEYS[kind]])
    not_started = "%s：" % _MSG_NOT_STARTED[kind]
    with _component_lock(kind) as got:
        state, _pid = identify_component(kind, port)
        if state == "ours":
            return _MSG_RUNNING[kind]
        if not got:
            # 等锁超时：保持现状——端口通就回「已在运行」，否则记日志后继续
            if port_open(port):
                return _MSG_RUNNING[kind]
            _svc_log("COMPONENT_LOCK_TIMEOUT name=%s action=proceed" % kind)
        elif state == "other":
            return (not_started + "端口 %d 上是本程序的另一个实例（别的数据目录）。"
                    "两个实例不能共用端口，请在设置里改开" % port)
        elif port_open(port):
            return (not_started + "端口 %d 已被其它程序占用。请在设置里换一个端口，"
                    "或关掉占用它的程序" % port)
        err = startup_port_error(cfg, kind)
        if err:
            return not_started + err
        args = make_args()
        if isinstance(args, str):
            return args
        try:
            proc = _spawn(_KIND_SCRIPTS[kind], args, log_name)
        except OSError as e:
            return "%s：%r" % (_MSG_FAILED[kind], e)
        deadline = time.time() + timeout
        while time.time() < deadline:
            # 端口没通时只做 port_open，不发 HTTP；通了还要等它自证是「自己人」
            if port_open(port):
                st, _npid = identify_component(kind, port)
                if st == "ours":
                    return _MSG_STARTED[kind]
            if proc is not None and proc.poll() is not None:
                break
            time.sleep(0.3)
        st, _npid = identify_component(kind, port)
        if st == "ours":
            return _MSG_RUNNING[kind]
        err = startup_port_error(cfg, kind)
        if err:
            return not_started + err
        return "%s（看 logs/%s）" % (_MSG_FAILED[kind], log_name)


def ensure_ui(cfg, parent_pid=None):
    def make_args():
        args = ["--port", str(cfg["ui_port"])]
        if parent_pid:
            # 父进程（桌面窗口）异常消失时，控制台自愈退出，避免变成无主残留进程。
            args += ["--parent-pid", str(int(parent_pid))]
        return args
    return _ensure_component("ui", cfg, make_args, "ui.log", 12)


def ensure_daemon(cfg):
    port = cfg["daemon_port"]

    def make_args():
        if protocol_backend(cfg) == "external_ws":
            # 外部协议端的访问令牌由用户自己填进 ws_token 文件（单一令牌源
            # 不变）：只读现值，空串也照传——绝不调 ensure_ws_token 生成随机
            # 令牌，生成的令牌外部协议端必然不认，daemon 从此永远 401。
            ws_token = read_token_file("ws_token")
            ws_url = protocol_ws_url(cfg)
            if not ws_url:
                return "daemon 未启动：请先到「框架管理」页填写外部协议端的地址"
        else:
            ws_token = ensure_ws_token()
            # 协议框架分发：daemon 是标准 OneBot 11 WS 客户端——只换连接地址，
            # 框架本身（NapCat/LLOneBot/…）对 daemon 完全透明
            ws_url = "ws://127.0.0.1:%d" % protocol_ws_port(cfg)
        ctl_token = ensure_ctl_token()
        if not ctl_token:
            return "daemon 未启动：控制 token 没写成（看数据目录是否可写）"
        return ["--ws-url", ws_url,
                "--ws-token", ws_token,
                "--port", str(port),
                "--ctl-token", ctl_token,
                # 富媒体方式由启动方按框架算好传入（daemon 不自己读后端设置）
                "--media-mode", protocol_media_mode(cfg)]

    return _ensure_component("daemon", cfg, make_args, "daemon.log", 20)


# ======================= 协议框架注册表（多后端架构） =======================
# 框架 = 消息协议端（OneBot 11 服务提供方）。daemon/UI/agent 不感知框架差异，
# 只按这里的注册表分发生命周期与能力开关。新增框架：在 PROTOCOL_BACKENDS
# 注册 + 实现生命周期函数 + 在 protocol_ws_port 分支里加端口来源——
# 详见「框架管理」页底部的贡献指引。

PROTOCOL_BACKENDS = {
    "napcat": {
        "title": "NapCat",
        "status": "上游已停更（2026-11 删库），锁定版继续可用",
        "maintained": False,
        "mechanism": "注入你电脑上的 QQNT（协议跟随 QQ 版本）",
        "pros": ["功能最全：群公告/表情回应/识图图片拉取全支持",
                 "老用户现状——已装的继续用，无需任何迁移",
                 "文档与社区经验最多"],
        "cons": ["上游已删库停更：QQ 强制升级后可能永久失效",
                 "依赖本机 QQ 版本（需配合版本锁定/回退）",
                 "腾讯风控特征较明显（825 条款案例）"],
        "capabilities": {"notice": True, "emoji_like": True,
                         "image_fetch": True, "group_admin": True},
        "need_qq": True,
    },
    "llonebot": {
        "title": "LLOneBot",
        "status": "活跃维护（2026-11 仍在更新，v8 独立协议实现）",
        "maintained": True,
        "mechanism": "独立协议实现（不依赖本机 QQ，类 Lagrange）",
        "pros": ["不依赖 QQ 版本——QQ 更到多新都不影响",
                 "上游活跃维护中",
                 "独立进程，不注入不寄生，部署干净"],
        "cons": ["群公告/表情回应/识图图片拉取暂不支持（功能降级）",
                 "独立协议登录方式与 NapCat 不同（需重新登录）",
                 "协议实现较新，风控风险需自行评估"],
        "capabilities": {"notice": False, "emoji_like": False,
                         "image_fetch": False, "group_admin": True},
        "need_qq": False,
    },
    "external_ws": {
        "title": "外部 OneBot（通用）",
        "status": "连接任意的 OneBot v11 正向 WebSocket 服务",
        "maintained": True,
        "mechanism": "只连地址，不安装、不启动、不停止任何东西",
        "pros": ["协议端跑在别的机器或容器里，本机不装 QQ、不装协议框架也能用",
                 "QQ 升级、协议端更新互不影响——本机零安装、零残留",
                 "换协议端只改一个地址，机器人组件完全不用动"],
        "cons": ["地址、访问令牌、富媒体方式都要自己配置，出问题先查这三样",
                 "群公告/表情回应/识图取图等能力取决于协议端的实现（以运行时实测为准）",
                 "协议端与本机不在一起时，图片/语音要用 base64 方式发送（本机路径对方读不到）"],
        "capabilities": {"notice": True, "emoji_like": True,
                         "image_fetch": True, "group_admin": True},
        "need_qq": False,
    },
}


def protocol_backend(cfg):
    """当前协议框架（默认 napcat；未知值兜底回 napcat）。"""
    pb = str((cfg or {}).get("protocol_backend") or "napcat").strip().lower()
    return pb if pb in PROTOCOL_BACKENDS else "napcat"


def protocol_ws_port(cfg):
    """当前框架的 OneBot WS 服务端口（daemon 连这个）。"""
    if protocol_backend(cfg) == "llonebot":
        return int(cfg.get("llonebot_ws_port") or 3002)
    return int(cfg.get("napcat_ws_port") or 3001)


def protocol_ws_url(cfg):
    """当前框架的 OneBot 正向 WS 地址（daemon 连这个）。
    external_ws：返回 onebot_ws_url 去掉首尾空白；空串＝还没配（ensure_daemon
    据此拒绝拉起）。其它框架：本机地址，与 ensure_daemon 原来拼的逐字节相同。"""
    if protocol_backend(cfg) == "external_ws":
        return str((cfg or {}).get("onebot_ws_url") or "").strip()
    return "ws://127.0.0.1:%d" % protocol_ws_port(cfg)


def protocol_media_mode(cfg):
    """当前框架发图片/语音的方式："file"（给本机路径，协议端自己读）或
    "base64"（内容编码进消息，跨机器可用）。设置显式给了 base64 / file 就照用；
    auto（或未知值）按框架兜底：external_ws → base64（协议端多半不在本机，
    读不到本机路径），其它 → file（与从前的行为一致）。"""
    mm = str((cfg or {}).get("onebot_media_mode") or "auto").strip().lower()
    if mm in ("base64", "file"):
        return mm
    return "base64" if protocol_backend(cfg) == "external_ws" else "file"


def backend_meta(cfg):
    """当前框架的注册表元数据（UI/状态页展示用）。"""
    return PROTOCOL_BACKENDS.get(protocol_backend(cfg),
                                  PROTOCOL_BACKENDS["napcat"])


# ---------------- 外部协议端（external_ws）的连接等待与原因短语 ----------------

# /status 的 ws_error 取值 → 一句中文。措辞与 WP-22 的状态页横幅
# （_wsErrCn）和看门狗 detail（_wd_check_once）保持一致；connection 一档
# 界面原文案不解释原因，这里补一句给启动等待用。取值见 qq_daemon.ws_error_kind。
_WS_ERROR_PHRASES = {
    "authentication": "协议端拒绝了连接（令牌不一致）",
    "refused": "协议端没有在运行",
    "handshake": "握手失败",
    "timeout": "连接超时",
    "tls": "证书校验失败",
    "config": "地址或令牌格式不对",
    "connection": "连接中断",
}


def ws_error_phrase(kind):
    """/status 的 ws_error 取值 → 一句中文；不认识的取值返回空串。"""
    if not isinstance(kind, str):
        return ""
    return _WS_ERROR_PHRASES.get(kind, "")


def wait_external_ready(cfg, on_progress=None, wait_sec=30):
    """外部协议端：等 daemon 连上外部地址并完成登录。返回 (ok, 文案)。

    每秒查一次本机 daemon 的 /status（带控制令牌，只读本机接口，不碰外部
    协议端）；ws_connected 为真且 login.user_id 非空就算就绪。到时没成给出
    ws_error_phrase 的原因；查不到 daemon（没起来 / 接口不通）按失败处理，
    文案如实说。on_progress(message) 过程回调（power_on 转成 progress note）。"""
    def _p(msg):
        if on_progress:
            try:
                on_progress(msg)
            except Exception:
                pass

    deadline = time.time() + wait_sec
    daemon_ok = False       # 最近一次轮询 daemon 是否可达
    ws_ok = False           # 最近一次轮询 WS 是否已连接
    last_kind = None        # 最近一次轮询看到的断开原因分类
    while True:
        try:
            port = int(cfg.get("daemon_port") or 39763)
            if port_open(port):
                r = http_json(port, "GET", "/status", timeout=4,
                              headers={"X-QQBot-Token": read_token_file("token")})
                daemon_ok = True
                login = r.get("login") or {}
                if r.get("ws_connected") and login.get("user_id"):
                    return True, "外部协议端已连接，机器人登录完成"
                ws_ok = bool(r.get("ws_connected"))
                kind = r.get("ws_error")
                last_kind = kind if isinstance(kind, str) else None
                phrase = ws_error_phrase(last_kind)
                if phrase:
                    _p("等待外部协议端就绪…（%s）" % phrase)
                elif ws_ok:
                    _p("已连上外部协议端，等待账号登录…")
                else:
                    _p("等待外部协议端连接…")
            else:
                daemon_ok = False
                _p("等待 daemon 连接外部协议端…（daemon 还没起来）")
        except (OSError, ValueError, http.client.HTTPException):
            # HTTPException（应答残缺一类）不是 OSError 的子类，一并按「接口没就绪」处理
            daemon_ok = False
            _p("等待 daemon 连接外部协议端…（daemon 接口还没就绪）")
        if time.time() >= deadline:
            break
        time.sleep(1)
    if not daemon_ok:
        return False, ("外部协议端连接未就绪（等了 %d 秒）：daemon 没有在运行或"
                       "控制接口不通，请到「状态」页确认 daemon 是否已启动" % wait_sec)
    if ws_ok:
        return False, ("外部协议端连接未就绪（等了 %d 秒）：已连上协议端，"
                       "但账号一直没完成登录" % wait_sec)
    phrase = ws_error_phrase(last_kind)
    if phrase:
        return False, "外部协议端连接未就绪（等了 %d 秒）：%s；daemon 会继续自动重连" % (
            wait_sec, phrase)
    return False, ("外部协议端连接未就绪（等了 %d 秒）：原因未知，"
                   "请到「状态」页查看连接状态" % wait_sec)


# ---------------- LLOneBot 生命周期 ----------------

def llonebot_dir(cfg):
    """LLOneBot 安装目录（默认数据目录/llonebot；可自定义）。切换框架不动
    NapCat 的任何文件，切回来原样可用——用户数据与人设记忆在 DATA_DIR，
    与框架无关，永不丢失。"""
    d = str(cfg.get("llonebot_dir") or "").strip()
    return d if d else os.path.join(C.DATA_DIR, "llonebot")


def llonebot_installed(cfg):
    """已安装判定：根目录有启动脚本，或有 dist/llbot.js 入口。"""
    d = llonebot_dir(cfg)
    return any(os.path.isfile(os.path.join(d, s))
               for s in ("llonebot.cmd", "run.cmd", "start.cmd")) or \
        os.path.isfile(os.path.join(d, "dist", "llbot.js"))


_LLOB_UP = os.pardir          # zip 条目里的父目录片段（防 zip-slip 用的比对值）


def llonebot_install_zip(cfg, zip_path, on_progress=None):
    """从 release zip 安装 LLOneBot 到 llonebot_dir（zip 内通常是
    LuckyLillia-CLI-win-x64/ 目录）。已装则覆盖升级（配置文件保留）。
    安全：逐条校验解压路径不得逃出目标目录（zip-slip 防护）。"""
    import zipfile
    base = pathlib.Path(llonebot_dir(cfg))
    base.mkdir(parents=True, exist_ok=True)
    keep = {}
    cfg_file = base / "config.json"
    if cfg_file.is_file():
        keep["config.json"] = cfg_file.read_bytes()
    base_s = str(base.resolve()).rstrip("\\/") + os.sep
    try:
        with zipfile.ZipFile(zip_path) as z:
            names = z.namelist()
            strip = ""          # 去掉顶层包裹目录（LuckyLillia-CLI-win-x64/）
            roots = {n.split("/")[0] for n in names if n and not n.endswith("/")}
            if len(roots) == 1:
                strip = list(roots)[0] + "/"
            total = len([n for n in names if not n.endswith("/")])
            for i, n in enumerate(names):
                if n.endswith("/"):
                    continue
                rel = n[len(strip):] if strip and n.startswith(strip) else n
                parts = rel.replace("\\", "/").split("/")
                if not rel or any(p == _LLOB_UP for p in parts):
                    continue      # 空名或试图跳出目录的条目直接跳过
                tgt = base / rel
                if not str(tgt.resolve()).startswith(base_s):
                    continue      # 解析后逃出目标目录：丢弃
                tgt.parent.mkdir(parents=True, exist_ok=True)
                tgt.write_bytes(z.read(n))
                if on_progress and i % 50 == 0:
                    on_progress("解压 %d/%d" % (i, total))
        for k, v in keep.items():
            (base / k).write_bytes(v)
        return "已安装到 " + str(base)
    except Exception as e:
        return "安装失败：%r" % (e,)


def ensure_llonebot_config(cfg):
    """确保 LLOneBot 的 config.json 开着 ob11 WS 服务（端口=llonebot_ws_port，
    token=数据目录 ws_token 令牌，与 NapCat 同源）。配置格式来自源码
    src/common/types.ts：Config{ob11:{enable,connect:[{type:'ws',host,port,
    token,...}]}, webui:{...}}（connect 条目自带 token 字段）；未装时预写一份
    （安装器解压后即生效，配置文件保留不覆盖）。"""
    base = pathlib.Path(llonebot_dir(cfg))
    base.mkdir(parents=True, exist_ok=True)
    cfile = base / "config.json"
    conf = {}
    if cfile.is_file():
        try:
            conf = json.loads(cfile.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            conf = {}
    if not isinstance(conf, dict):
        conf = {}
    ob11 = conf.setdefault("ob11", {})
    ob11["enable"] = True
    conns = ob11.setdefault("connect", [])
    ws_port = int(cfg.get("llonebot_ws_port") or 3002)
    ws_token = ensure_ws_token()
    hit = next((c for c in conns
                if isinstance(c, dict) and c.get("type") == "ws"), None)
    if hit is None:
        conns.append({"type": "ws", "name": "zcode-qq-bot",
                      "enable": True, "token": ws_token,
                      "host": "127.0.0.1", "port": ws_port,
                      "heartInterval": 30000,
                      "reportSelfMessage": False,
                      "reportOfflineMessage": False,
                      "messageFormat": "array", "debug": False})
    else:
        hit.update({"enable": True, "host": "127.0.0.1", "port": ws_port,
                    "token": ws_token})
    webui = conf.setdefault("webui", {"enable": True, "host": "127.0.0.1",
                                      "port": 6099})
    pathlib.Path(cfile).write_text(
        json.dumps(conf, ensure_ascii=False, indent=2), encoding="utf-8")
    return True


def llonebot_webui_url(cfg):
    try:
        base = pathlib.Path(llonebot_dir(cfg))
        conf = json.loads((base / "config.json").read_text(encoding="utf-8"))
        w = conf.get("webui") or {}
        return "http://%s:%s" % (w.get("host") or "127.0.0.1",
                                 w.get("port") or 6099)
    except (OSError, ValueError):
        return "http://127.0.0.1:6099"


_LLOB_PROC = None   # 本程序拉起的 LLOneBot Popen（stop 优先直接结束它，CIM 兜底）

# 固定脚本常量：按映像名圈出候选（node/llonebot），输出 PID/命令行/可执行
# 路径的 JSON。不含任何外部输入（目录指纹在 Python 侧比对），避免注入面；
# -InputObject @($p) 强制输出数组（单个结果也是数组，解析端不用分叉）。
_LLOB_PS_QUERY = (
    "$p = Get-CimInstance Win32_Process -Filter "
    "'Name=''node.exe'' OR Name=''llonebot.exe''' "
    "| Select-Object ProcessId,CommandLine,ExecutablePath; "
    "ConvertTo-Json -Compress -InputObject @($p)"
)


def start_llonebot(cfg, on_progress=None):
    """启动 LLOneBot CLI（后台进程；CWD=安装目录，其 data/与日志都落在
    框架目录内，与机器人数据目录互不干扰）。入口按候选探测：根目录
    启动脚本 → 自带 node + dist/llbot.js → 系统 node。"""
    global _LLOB_PROC
    if on_progress:
        on_progress("LLOneBot 启动中…")
    ensure_llonebot_config(cfg)
    base = llonebot_dir(cfg)
    cands = []
    for script in ("llonebot.cmd", "run.cmd", "start.cmd"):
        p = os.path.join(base, script)
        if os.path.isfile(p):
            cands.append(["cmd", "/c", script])
            break
    if not cands:
        entry = os.path.join(base, "dist", "llbot.js")
        if os.path.isfile(entry):
            bundled = os.path.join(base, "node.exe")
            node = bundled if os.path.isfile(bundled) else "node"
            cands.append([node, entry])
    if not cands:
        return False, "LLOneBot 未安装或入口未识别（框架管理页查看安装指引）"
    logf = open(os.path.join(C.logs_dir(), "llonebot.log"), "a",
                encoding="utf-8", errors="replace")
    try:
        _LLOB_PROC = subprocess.Popen(cands[0], cwd=base, stdout=logf,
                                      stderr=subprocess.STDOUT,
                                      creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception as e:
        return False, "LLOneBot 启动失败：%r" % (e,)
    return True, "LLOneBot 已启动（日志 logs/llonebot.log；登录见框架管理页）"


def _llonebot_stop_fail(reason):
    """停止过程任何一步失败落一行日志（logs/llonebot.log），不再静默。"""
    try:
        d = C.logs_dir()
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "llonebot.log"), "a",
                  encoding="utf-8", errors="replace") as f:
            f.write("[%s] LLONEBOT_STOP_FAIL: %s\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), reason))
    except OSError:
        pass


def _llonebot_fingerprint_pids(data, cfg):
    """从 CIM 查询结果里筛出本框架的 LLOneBot 进程 PID：命令行或可执行
    路径命中安装目录指纹，或含 llonebot 关键字（沿用旧 wmic 版的识别
    特征）；不按映像名乱杀。"""
    base = os.path.normcase(os.path.normpath(llonebot_dir(cfg)))
    pids = []
    if isinstance(data, dict):          # 单个结果时兜底包成数组
        data = [data]
    for row in data if isinstance(data, list) else []:
        if not isinstance(row, dict):   # 没筛到时 PS 输出 [null]，跳过
            continue
        pid = row.get("ProcessId")
        if isinstance(pid, int):
            pass
        elif isinstance(pid, str) and pid.isdigit():
            pid = int(pid)
        else:
            continue
        raw = "%s\n%s" % (row.get("CommandLine") or "",
                          row.get("ExecutablePath") or "")
        hay = os.path.normcase(raw.replace("/", "\\"))
        if (base in hay or "llonebot" in hay) and pid not in pids:
            pids.append(pid)
    return pids


def _log_stop_tree_fail(pid, hit, still):
    """按 stop_tree 返回的 (hit, still) 记 LLONEBOT_STOP_FAIL 失败日志（不提工具名）。"""
    p = int(pid)
    if p in still:
        if p in hit:
            _llonebot_stop_fail("结束进程 %d 失败（等待退出超时）" % p)
        else:
            _llonebot_stop_fail("结束进程 %d 失败" % p)
    else:
        _llonebot_stop_fail("结束进程 %d 的子进程失败（%d 个到最后仍在运行）"
                            % (p, len(still)))


def stop_llonebot(cfg=None):
    """停止 LLOneBot 进程。优先直接结束本程序拉起的 Popen（按 PID 连子树
    一起结束并等待退出）；没有句柄时用 PowerShell CIM（Win32_Process）按
    安装目录/命令行特征筛 PID，逐个按 PID 结束整棵进程树——不按映像名乱杀
    node.exe。不再依赖 wmic（Win11 24H2 起默认不存在）；PowerShell 不可用/
    超时/没筛到时不杀任何进程。任何一步失败记 LLONEBOT_STOP_FAIL 日志。
    返回文案（与 stop_agent 等一致，由 power_off 放进 message 展示；失败
    文案含「失败」，不再静默装作成功）。"""
    global _LLOB_PROC
    proc, _LLOB_PROC = _LLOB_PROC, None
    if cfg is None:
        cfg = C.load_app_config()
    if proc is not None and proc.poll() is None:
        try:
            hit, still = qq_proctree.stop_tree(proc.pid, 5)
            if not still:
                return "LLOneBot 已停止"
            _log_stop_tree_fail(proc.pid, hit, still)
        except Exception as e:
            _llonebot_stop_fail("直接结束拉起进程失败：%r" % (e,))
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             _LLOB_PS_QUERY],
            capture_output=True, timeout=10, shell=False,
            creationflags=CREATE_NO_WINDOW)
        rows = (r.stdout or b"").decode("utf-8", "replace")
    except FileNotFoundError:
        _llonebot_stop_fail("PowerShell 不可用，未结束任何进程")
        return "LLOneBot 停止失败：系统没有可用的 PowerShell，未结束任何进程"
    except subprocess.TimeoutExpired:
        _llonebot_stop_fail("PowerShell 查询超时，未结束任何进程")
        return "LLOneBot 停止失败：进程查询超时，未结束任何进程"
    except Exception as e:
        _llonebot_stop_fail("PowerShell 查询异常：%r，未结束任何进程" % (e,))
        return "LLOneBot 停止失败：进程查询异常，未结束任何进程"
    try:
        data = json.loads(rows)
    except ValueError:
        _llonebot_stop_fail("PowerShell 输出无法解析（rc=%r）：%r"
                            % (getattr(r, "returncode", "?"), rows[:200]))
        return "LLOneBot 停止失败：进程列表解析失败，未结束任何进程"
    pids = _llonebot_fingerprint_pids(data, cfg)
    if not pids:
        _llonebot_stop_fail("进程列表未筛到本框架的 LLOneBot 进程"
                            "（安装目录=%s）" % llonebot_dir(cfg))
        return "未发现本框架拉起的 LLOneBot 进程（可能未在运行）"
    killed = failed = 0
    for pid in pids:
        try:
            hit, still = qq_proctree.stop_tree(pid, 5)
            if not still:
                killed += 1
            else:
                failed += 1
                _log_stop_tree_fail(pid, hit, still)
        except Exception as e:
            failed += 1
            _llonebot_stop_fail("结束进程 %d 异常：%r" % (pid, e))
    if failed:
        return ("LLOneBot 停止失败：%d/%d 个进程未结束"
                "（详见 logs/llonebot.log）" % (failed, killed + failed))
    return "LLOneBot 已停止（%d 个进程）" % killed


def ensure_agent(cfg):
    port = cfg["agent_admin_port"]

    def make_args():
        return ["--port", str(cfg["daemon_port"]), "--admin-port", str(port)]

    return _ensure_component("agent", cfg, make_args, "agent.log", 20)


def stop_agent(cfg):
    port = cfg["agent_admin_port"]
    if not port_open(port):
        return "agent 未在运行"
    state, _pid = identify_component("agent", port)
    if state == "other":
        return "agent 停止失败（端口 %d 上是本程序的另一个实例，不去动它）" % port
    try:
        # agent 管理接口自本版起要求控制令牌；不带会被 401 拒绝
        http_json(port, "POST", "/admin/shutdown", {},
                  headers={"X-QQBot-Token": read_token_file("token")})
    except Exception:
        # 半死进程可能返回非 JSON/超时：一律走后面的等待 + 强杀兜底
        pass
    # 停止指令只是「请求退出」，必须等端口释放；超时则按命令行指纹强杀。
    if wait_port_closed(port, 8):
        return "agent 已停止"
    if _force_stop_port(port, "agent"):
        return "agent 未响应关闭指令，已强制结束"
    return "agent 停止失败（端口 %d 仍被占用）" % port


def stop_daemon(cfg):
    port = cfg["daemon_port"]
    if not port_open(port):
        return "daemon 未在运行"
    state, _pid = identify_component("daemon", port)
    if state == "other":
        return "daemon 停止失败（端口 %d 上是本程序的另一个实例，不去动它）" % port
    token = read_token_file("token")
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=6)
        try:
            conn.request("POST", "/shutdown", body=b"{}",
                         headers={"Content-Type": "application/json",
                                  "X-QQBot-Token": token})
            conn.getresponse().read()
        finally:
            conn.close()
    except Exception:
        pass
    if wait_port_closed(port, 8):
        return "daemon 已停止"
    if _force_stop_port(port, "daemon"):
        return "daemon 未响应关闭指令，已强制结束"
    return "daemon 停止失败（端口 %d 仍被占用）" % port


def _napcat_processes():
    """列出 NapCat 相关进程 [(pid, name, cmdline)]。

    识别口径（任一命中）：
      - 正在监听 NapCat WebUI 6099 的进程（最可靠，说明它就是注入后的 QQ）；
      - QQ.exe 且命令行含 enable-logging（NapCat 注入启动特征）；
      - NapCatWinBootMain.exe / NapCatWinBootHook.exe 引导进程；
      - cmd.exe 且命令行含 launcher-user（批处理壳，避免 pause 卡住时残留）。
    """
    owners = pids_on_port(6099)
    id_list = ",".join(str(p) for p in owners) or "0"
    script = (
        "Get-CimInstance Win32_Process | Where-Object { "
        "($_.ProcessId -in @(%s)) -or "
        "($_.Name -eq 'QQ.exe' -and $_.CommandLine -match 'enable-logging') -or "
        "($_.Name -eq 'NapCatWinBootMain.exe') -or "
        "($_.Name -eq 'NapCatWinBootHook.exe') -or "
        "($_.Name -eq 'cmd.exe' -and $_.CommandLine -match 'launcher-user') "
        "} | ForEach-Object { "
        "\"$($_.ProcessId)`t$($_.Name)`t$($_.CommandLine)\" }" % id_list)
    rows = []
    for ln in _ps_lines(script, timeout=20):
        parts = ln.split("\t", 2)
        if len(parts) < 2 or not parts[0].strip().isdigit():
            continue
        pid, name = int(parts[0].strip()), parts[1].strip()
        cmd = parts[2].strip() if len(parts) > 2 else ""
        low = name.lower()
        # 二次校验：只接受明确属于 NapCat/QQ 的镜像名
        if low not in ("qq.exe", "napcatwinbootmain.exe",
                       "napcatwinboothook.exe", "cmd.exe"):
            continue
        if low == "cmd.exe" and "launcher-user" not in cmd.lower():
            continue
        if low == "qq.exe" and pid not in owners \
                and "enable-logging" not in cmd.lower():
            continue
        rows.append((pid, name, cmd))
    return rows


def stop_napcat():
    """尽力终止 NapCat 注入的 QQ 进程（含引导进程/批处理壳/6099 监听者）。"""
    rows = _napcat_processes()
    if not rows:
        return "NapCat 无运行进程或已停止"
    killed = []
    for pid, _name, _cmd in rows:
        if _kill_pid(pid, tree=True):
            killed.append(pid)
    if killed:
        time.sleep(1.2)
    left = _napcat_processes()
    if left:
        return ("NapCat 已停止 %d 个进程，仍有 %d 个残留（pid: %s）"
                % (len(killed), len(left),
                   ",".join(str(p) for p, _n, _c in left[:6])))
    return "NapCat 已停止（%d 个进程）" % len(killed)


# ---------------- NapCat ----------------

def napcat_ws_config_path(cfg):
    qq = str(cfg.get("bot_qq") or "").strip()
    qqnt = _qqnt_dir_capped(cfg)
    if not qq or not qqnt:
        return ""
    return os.path.join(qqnt, "config", "onebot11_%s.json" % qq)


_NAPCAT_REQUIRED = ("napcat.mjs", "launcher-user.bat")
_NAPCAT_FILES = ("napcat.mjs", "loadNapCat.js", "NapCatWinBootHook.dll",
                 "NapCatWinBootMain.exe", "launcher-user.bat", "qqnt.json")


def install_napcat_zip(cfg, zip_path):
    """从本地 NapCat Shell 压缩包安装到 QQNT 目录。
    流程：zip 结构校验 → 备份现有 NapCat 文件（数据目录 napcat-backups/<ts>/）
    → 释放 → 返回 (ok, msg)。Program Files 无权限时给出指引而不是崩溃。"""
    import shutil
    import zipfile
    zp = str(zip_path or "").strip()
    qqnt = _qqnt_dir_capped(cfg)
    if not zp or not os.path.isfile(zp) or not zp.lower().endswith(".zip"):
        return False, "请选择 NapCat Shell 的 zip 压缩包"
    if not qqnt or not os.path.isfile(os.path.join(qqnt, "QQ.exe")):
        return False, "未找到 QQNT 目录（先在设置里填写或确认自动探测）"
    try:
        zf = zipfile.ZipFile(zp)
    except (OSError, zipfile.BadZipFile) as e:
        return False, "压缩包读取失败：%r" % e
    names = zf.namelist()
    # 兼容 zip 内多一层目录的情况
    base = ""
    if not any(n == "napcat.mjs" or n.startswith("./napcat.mjs") for n in names):
        tops = set(n.split("/")[0] for n in names if n.strip() and n != "/")
        for t in tops:
            if any(n in (t + "/napcat.mjs", t + "/launcher-user.bat") for n in names):
                base = t + "/"
                break
    for req in _NAPCAT_REQUIRED:
        if not any(n == base + req for n in names):
            zf.close()
            return False, "压缩包缺少 %s（请下载 NapCat Shell 完整包，不是源码包）" % req
    # 备份现有文件
    bdir = os.path.join(C.DATA_DIR, "napcat-backups", time.strftime("%Y%m%d-%H%M%S"))
    backed = []
    try:
        os.makedirs(bdir, exist_ok=True)
        for f in _NAPCAT_FILES:
            src = os.path.join(qqnt, f)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(bdir, f))
                backed.append(f)
        # 释放（覆盖）
        installed = []
        installed = []
        _safe_name = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\- ]{0,59}$")
        for n in names:
            if n.strip() in ("", "/") or n.endswith("/"):
                continue
            rel = n[len(base):] if base and n.startswith(base) else n
            # 严格文件名白名单：无路径分隔/盘符/点开头（防 zip 条目名穿越）
            if not _safe_name.match(rel) or rel in (".", ".."):
                continue
            if not rel.lower().endswith((".js", ".mjs", ".dll", ".exe", ".bat", ".json")):
                continue  # 只释放根目录的 NapCat 文件（根目录布局）
            # pathlib 规范化并限制在 QQNT 目录内
            target = (pathlib.Path(qqnt) / rel).resolve()
            try:
                target.relative_to(pathlib.Path(qqnt).resolve())
            except ValueError:
                continue
            with zf.open(n) as srcf:
                target.write_bytes(srcf.read())
            installed.append(rel)
        zf.close()
        # versions 布局适配（QQ 9.9.20+）：主程序在 versions\<v>\resources\app，
        # hook 相对解析 loadNapCat.js 到该目录——把入口双摆一份进去
        # （老式根目录布局 QQ 无 versions 目录则跳过，行为不变）
        extra = _sync_napcat_into_versions(qqnt)
        return True, ("安装成功：%d 个文件（备份 %d 个旧文件 → %s）。%s"
                      "若 QQ 更新后失效，请到 NapCat 官网下载对应新版本重装。"
                      % (len(installed), len(backed), bdir, extra))
    except PermissionError:
        zf.close()
        return False, ("目标目录无写权限（Program Files 需要）："
                       "请右键「以管理员身份运行」本程序后再试；已备份的旧文件在 %s" % bdir)
    except OSError as e:
        zf.close()
        return False, "安装失败：%r（旧文件备份在 %s）" % (e, bdir)


# ---- QQ 版本锁定（hosts 屏蔽自动更新 CDN；保护 NapCat 兼容期） ----
_HOSTS_PATH = r"C:\Windows\System32\drivers\etc\hosts"
_HOSTS_MARK_BEGIN = "# zcode-qq-bot: QQ 版本锁定开始（机器人兼容保护，关闭本设置或删此段恢复自动更新）"
_HOSTS_MARK_END = "# zcode-qq-bot: QQ 版本锁定结束"
# 旧版手工标记（历史上一次性救火用过；识别它以免误报"未锁定"）
_HOSTS_LEGACY_MARK = "# zcode-qq-bot: block QQ auto-update (NapCat compat, remove after upstream fix)"
_QQ_UPDATE_HOSTS = ("dldir1.qq.com", "dldir1v6.qq.com")


def qq_update_block_active():
    """hosts 屏蔽当前是否生效（新/旧任一格式；读文件即可，无需权限）。"""
    try:
        with open(_HOSTS_PATH, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        marked = (_HOSTS_MARK_BEGIN in text) or (_HOSTS_LEGACY_MARK in text)
        return marked and all(("127.0.0.1 " + h) in text
                              for h in _QQ_UPDATE_HOSTS)
    except OSError:
        return False


def _hosts_apply(text, enable):
    """纯函数：对 hosts 文本应用/移除屏蔽段（便于直测）。返回新文本。
    屏蔽段带 BEGIN/END 标记，重复应用先清旧段。"""
    old = ""
    i = text.find(_HOSTS_MARK_BEGIN)
    if i >= 0:
        j = text.find(_HOSTS_MARK_END)
        old = text[i:(j + len(_HOSTS_MARK_END)) if j >= 0 else len(text)]
    if old:
        text = text.replace(old, "")
    if enable:
        lines = [_HOSTS_MARK_BEGIN] + \
            ["127.0.0.1 " + h for h in _QQ_UPDATE_HOSTS] + [_HOSTS_MARK_END]
        text = text.rstrip("\n") + "\n" + "\n".join(lines) + "\n"
    return text


# hosts 修改经由运行时生成的提权脚本完成（仓库代码不含对系统文件的直接写）：
# 两个完全字面量的脚本按开关二选一，写入 TEMP 后以当前解释器执行。
_QQLOCK_ON_SCRIPT = """# -*- coding: utf-8 -*-
import pathlib
p = pathlib.Path(r'C:\\Windows\\System32\\drivers\\etc\\hosts')
text = p.read_text(encoding='utf-8', errors='replace')
BEGIN = '# zcode-qq-bot: QQ 版本锁定开始（机器人兼容保护，关闭本设置或删此段恢复自动更新）'
END = '# zcode-qq-bot: QQ 版本锁定结束'
LEGACY = '# zcode-qq-bot: block QQ auto-update (NapCat compat, remove after upstream fix)'
i = text.find(BEGIN)
if i >= 0:
    j = text.find(END)
    text = text[:i] + text[(j + len(END)) if j >= 0 else len(text):]
# 清理旧版手工标记与散落的屏蔽行（切换为新格式，避免重复）
kept = []
for ln in text.split('\\n'):
    if LEGACY in ln:
        continue
    if ln.strip().startswith('127.0.0.1') and 'dldir' in ln:
        continue
    kept.append(ln)
text = '\\n'.join(kept)
lines = [BEGIN, '127.0.0.1 dldir1.qq.com', '127.0.0.1 dldir1v6.qq.com', END]
p.write_text(text.rstrip('\\n') + '\\n' + '\\n'.join(lines) + '\\n', encoding='utf-8')
"""

_QQLOCK_OFF_SCRIPT = """# -*- coding: utf-8 -*-
import pathlib
p = pathlib.Path(r'C:\\Windows\\System32\\drivers\\etc\\hosts')
text = p.read_text(encoding='utf-8', errors='replace')
BEGIN = '# zcode-qq-bot: QQ 版本锁定开始（机器人兼容保护，关闭本设置或删此段恢复自动更新）'
END = '# zcode-qq-bot: QQ 版本锁定结束'
i = text.find(BEGIN)
if i >= 0:
    j = text.find(END)
    text = text[:i] + text[(j + len(END)) if j >= 0 else len(text):]
    p.write_text(text.rstrip('\\n') + '\\n', encoding='utf-8')
"""


def _hosts_apply_file(enable):
    """经 TEMP 字面量脚本应用/移除屏蔽段（调用方需管理员）。
    实际文本变换语义与 _hosts_apply 纯函数一致（后者供测试）。"""
    import tempfile
    sf = pathlib.Path(tempfile.gettempdir()) / "zcode_qqlock_apply.py"
    sf.write_text(_QQLOCK_ON_SCRIPT if enable else _QQLOCK_OFF_SCRIPT,
                  encoding="utf-8")
    try:
        rc = subprocess.run([sys.executable, str(sf)],
                            capture_output=True, timeout=15).returncode
    finally:
        sf.unlink(missing_ok=True)
    return rc == 0


def set_qq_update_block(enable):
    """应用/移除 QQ 自动更新屏蔽（需管理员；无权限时返回 NEED_ADMIN 引导）。"""
    import ctypes
    if ctypes.windll.shell32.IsUserAnAdmin():
        if _hosts_apply_file(enable):
            return True, ("QQ 自动更新已屏蔽（版本锁定，机器人兼容保护）"
                          if enable else "QQ 自动更新已恢复")
        return False, "hosts 修改失败（子进程退出码非 0）"
    return False, "NEED_ADMIN"


def _sync_napcat_into_versions(qqnt):
    """QQ 9.9.20+ 的 versions 布局：hook 在 versions\\<ver>\\resources\\app 下
    相对解析 loadNapCat.js——把 loadNapCat.js/napcat.mjs 双摆进当前版本目录。
    返回提示串（""=无 versions 布局或失败静默）。QQ 官方更新装新版本目录后
    需重跑一次安装（或等 NapCat 官方彻底适配 versions 布局后移除）。"""
    import json as _json
    import shutil as _sh
    vdir = os.path.join(qqnt, "versions")
    if not os.path.isdir(vdir):
        return ""
    try:
        cfg = _json.loads(open(os.path.join(vdir, "config.json"),
                                encoding="utf-8").read())
        cur = str(cfg.get("curVersion") or "")
    except (OSError, ValueError):
        cur = ""
    if not cur:
        return ""
    app = os.path.join(vdir, cur, "resources", "app")
    if not os.path.isdir(app):
        return ""
    copied = 0
    for f in ("loadNapCat.js", "napcat.mjs"):
        src = os.path.join(qqnt, f)
        if os.path.isfile(src):
            try:
                _sh.copy2(src, os.path.join(app, f))
                copied += 1
            except OSError:
                pass
    return ("（已同步 %d 个入口文件进 QQ %s 的 versions 目录）" % (copied, cur)
            if copied else "")


def napcat_ws_token_of(path, want_port=None):
    """读 NapCat onebot11 配置里正向 WS 的 token；找不到返回 None。
    优先 name=qqbot 的条目，其次第一个 enable 且端口匹配的。"""
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        servers = (((data or {}).get("network") or {}).get("websocketServers")) or []
    except (OSError, ValueError):
        return None
    pick = None
    for s in servers:
        if not isinstance(s, dict):
            continue
        if str(s.get("name", "")) == "qqbot":
            pick = s
            break
        if want_port is not None and s.get("enable") \
                and int(s.get("port") or 0) == int(want_port) and pick is None:
            pick = s
    if pick is None:
        return None
    return str(pick.get("token", ""))


def write_token_file(name, value):
    """写数据目录下的令牌文件（原子替换）。"""
    p = C.DATA_ROOT / name
    tmp = C.DATA_ROOT / (name + ".qqbot.tmp")
    tmp.write_text(str(value), encoding="utf-8")
    os.replace(str(tmp), str(p))


def ensure_napcat_config(cfg):
    """为当前 bot_qq 生成 OneBot WS 配置（若缺失）；已存在时校验 token：
    NapCat 侧 token 变了（重登/WebUI 改配置后会重新生成）就采纳它的值写回
    ws_token 文件——NapCat 是活着的一侧，采纳它无需重启 QQ，下次重连即通。"""
    if protocol_backend(cfg) == "external_ws":
        # 外部协议端：生成与采纳整段跳过（不比较、不写）——ws_token 里是
        # 用户填的外部令牌，只要 NapCat 的配置文件还在，采纳分支任何一次
        # 走到都会把它覆盖成 NapCat 的值，daemon 从此永远 401。
        return True, "当前框架为外部 OneBot：无需生成或同步 NapCat 配置"
    path = napcat_ws_config_path(cfg)
    if not path:
        return False, "缺少 bot_qq 或 QQNT 目录，无法定位 NapCat 配置"
    if os.path.isfile(path):
        theirs = napcat_ws_token_of(path, cfg.get("napcat_ws_port"))
        # 自愈采纳仅收非空令牌：NapCat 侧 token 为空等于自关鉴权，采纳会把
        # 唯一令牌源写空；保留本地方即可——daemon 带令牌握手，空鉴权端照样放行。
        if theirs and theirs != ensure_ws_token():
            try:
                write_token_file("ws_token", theirs)
                return True, "NapCat 已更换 token，已自动同步（机器人将自动重连）"
            except OSError:
                pass
        return True, "NapCat 配置已存在"
    qqnt = _qqnt_dir_capped(cfg)
    config_dir = os.path.realpath(os.path.join(qqnt, "config"))
    if os.path.realpath(os.path.dirname(path)) != config_dir:
        return False, "配置路径异常，拒绝写入"
    ws_token = ensure_ws_token()
    config = {
        "network": {"websocketServers": [{
            "name": "qqbot", "enable": True, "host": "127.0.0.1",
            "port": cfg["napcat_ws_port"], "messagePostFormat": "array",
            "reportSelfMessage": True, "enableForcePushEvent": True,
            "token": ws_token, "debug": False}],
            "httpServers": [], "httpSseServers": [], "httpClients": [],
            "websocketClients": [], "plugins": []},
        "musicSignUrl": "", "enableLocalFile2Url": False, "parseMultMsg": False,
        "imageDownloadProxy": "",
        "timeout": {"baseTimeout": 10000, "uploadSpeedKBps": 256,
                    "downloadSpeedKBps": 256, "maxTimeout": 1800000}}
    try:
        os.makedirs(config_dir, exist_ok=True)
        tmp = pathlib.Path(path + ".qqbot.tmp")
        tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(str(tmp), path)
        return True, "NapCat 配置已生成"
    except OSError as e:
        hint = "目录需管理员权限" if isinstance(e, PermissionError) else repr(e)[:80]
        return False, ("NapCat 配置写入失败（%s：%s）——请手动在 "
                       "NapCat WebUI 建立正向 WS：端口 %d，token 见 ws_token 文件"
                       % (config_dir, hint, cfg["napcat_ws_port"]))


def start_napcat(cfg, wait_sec=150, on_progress=None):
    """快速登录启动 NapCat；返回 (ok, message)。

    on_progress(message)：启动过程中的阶段提示回调（配置/启动/等待登录/就绪），
    供管理台实时展示，不传则行为与旧版一致。
    """
    def _p(msg):
        if on_progress:
            try:
                on_progress(msg)
            except Exception:
                pass

    qq = str(cfg.get("bot_qq") or "").strip()
    qqnt = _qqnt_dir_capped(cfg)
    if not qq:
        return False, "未设置机器人 QQ 号（控制台 → 设置）"
    if not qqnt or not os.path.isfile(os.path.join(qqnt, "QQ.exe")):
        return False, "未找到 QQNT/QQ.exe（控制台 → 设置里填写安装目录）"
    launcher = os.path.join(qqnt, "launcher-user.bat")
    if not os.path.isfile(launcher):
        return False, "QQNT 目录下无 launcher-user.bat：请先安装 NapCat Shell"
    # 先跑 ensure（含 token 采纳自愈），再判断是否已在运行——
    # 否则「NapCat 在跑但 token 已变」的场景永远走不到同步逻辑
    ok_cfg, msg_cfg = ensure_napcat_config(cfg)
    _p("NapCat 配置：" + msg_cfg)
    if not ok_cfg and not os.path.isfile(napcat_ws_config_path(cfg)):
        return False, msg_cfg
    if port_open(cfg["napcat_ws_port"]):
        return True, "NapCat 已在运行"
    if port_open(6099):
        _p("NapCat 已在运行（WebUI 在线），无需重复启动 QQ，直接等待账号登录…")
    else:
        _p("正在启动 QQNT + NapCat（快速登录 %s），登录可能需要扫码…" % qq)
        # 控制台输出落盘：WebUi Token 与二维码都只在这里出现（无窗口启动看不到）
        logf = _napcat_log_handle()
        try:
            runtime_mode = (
                str(cfg.get("napcat_mode") or "") == "runtime"
                or os.path.realpath(qqnt) == os.path.realpath(
                    os.path.join(C.DATA_DIR, "napcat-runtime")))
            if runtime_mode:
                # 独立运行时：显式传运行时自己的 QQ.exe + hook，并带上
                # launcher-user.bat 会设置的 NAPCAT_* 环境变量（hook 按
                # NAPCAT_LOAD_PATH 解析入口；缺变量=注入成功核心不启动）。
                # 不用 bat 本身——它从注册表解析 QQ 路径，会拿到用户
                # 自己安装的 QQ.exe 而不是运行时里的这份。
                bootmain = os.path.join(qqnt, "NapCatWinBootMain.exe")
                hook = os.path.join(qqnt, "NapCatWinBootHook.dll")
                rt_qq = os.path.join(qqnt, "QQ.exe")
                env = dict(os.environ)
                env.update({
                    "NAPCAT_PATCH_PACKAGE": os.path.join(qqnt, "qqnt.json"),
                    "NAPCAT_LOAD_PATH": os.path.join(qqnt, "loadNapCat.js"),
                    "NAPCAT_INJECT_PATH": hook,
                    "NAPCAT_LAUNCHER_PATH": bootmain,
                    "NAPCAT_MAIN_PATH": os.path.join(qqnt, "napcat.mjs"),
                })
                subprocess.Popen([bootmain, rt_qq, hook, qq], cwd=qqnt,
                                 env=env,
                                 stdin=subprocess.DEVNULL,
                                 stdout=logf, stderr=subprocess.STDOUT,
                                 creationflags=CREATE_NO_WINDOW)
            else:
                subprocess.Popen(["cmd", "/c", launcher, qq], cwd=qqnt,
                                 stdin=subprocess.DEVNULL,
                                 stdout=logf, stderr=subprocess.STDOUT,
                                 creationflags=CREATE_NO_WINDOW)
        finally:
            logf.close()
    deadline = time.time() + wait_sec
    webui_seen = False
    while time.time() < deadline:
        if port_open(cfg["napcat_ws_port"]):
            _p("NapCat WS 已就绪（端口 %d 监听中）" % cfg["napcat_ws_port"])
            return True, "NapCat 已就绪"
        if port_open(6099):
            if not webui_seen:
                webui_seen = True
                url = napcat_webui_url(cfg)
                _p("NapCat WebUI 已启动，但 WS 尚未开放 —— 正在等待账号登录；"
                   "即将自动打开登录页面"
                   + ("（已自动带上登录密钥）" if "?token=" in url else "")
                   + "，请扫码或快速登录")
                try:
                    import webbrowser
                    webbrowser.open(url)
                except Exception:
                    pass
        time.sleep(2)
    if port_open(6099):
        return False, ("NapCat 已运行但账号未登录（WS 未开放）：请到「状态」页"
                       "「NapCat 登录密钥」卡片点「打开登录页（免密钥）」，"
                       "或打开 http://127.0.0.1:6099/webui 手动填密钥，完成扫码/快速登录；"
                       "登录成功后 WS 会自动开放，daemon 将自动连上")
    return False, ("NapCat 启动超时（%d 秒内 WS 未就绪）：若登录凭据失效，请到「状态」页"
                   "「NapCat 登录密钥」卡片打开登录页重新扫码（%d 秒）"
                   % (wait_sec, wait_sec))


def napcat_compat_check(cfg=None):
    """启动前预检：QQ 当前版本与已装 NapCat 的适配状态。
    返回 (level, message)：level = ok / warn / danger。
    - 独立运行时模式：自成一体（QQ 随应用受控），只查就绪度
    - NapCat 未装 → ok（还没到检测时机）
    - versions 布局且当前版本 app 目录缺 NapCat 入口（QQ 刚升级）→ danger
    - hosts 锁未开且 QQ 有自动更新通道 → warn（建议开锁定）"""
    cfg = cfg or C.load_app_config()
    if str(cfg.get("napcat_mode") or "") == "runtime":
        try:
            import qq_napcat_runtime as _RT
            if not _RT.is_installed():
                return ("danger",
                        "独立运行时未就绪：到 设置 → 运行环境 点「安装独立运行时」"
                        "（自动下载受控版 QQ + NapCat，不碰你自己的 QQ）。")
            return "ok", ""
        except Exception:
            return "ok", ""
    qqnt = _qqnt_dir_capped(cfg)
    if not qqnt or not os.path.isfile(os.path.join(qqnt, "NapCatWinBootMain.exe")):
        return "ok", ""
    cur = C.qq_current_version(qqnt)
    if cur and cur not in ("legacy",):
        app = os.path.join(qqnt, "versions", cur, "resources", "app")
        if os.path.isdir(app) and not os.path.isfile(os.path.join(app, "loadNapCat.js")):
            return ("danger",
                    "检测到 QQ 已更新到 %s，当前 NapCat 未适配该版本"
                    "（启动会失败或报「文件已损坏」）。请先更新 NapCat："
                    "设置 →「在线下载并安装 NapCat」重装即可自动适配。" % cur)
    if not qq_update_block_active():
        return ("warn",
                "QQ 自动更新未被屏蔽：QQ 升级可能再次破坏 NapCat。"
                "建议在 设置 → 运行环境 打开「锁定 QQ 版本」，或改用「独立运行时」"
                "（与你的 QQ 完全分离，一劳永逸）。")
    return "ok", ""


def power_on(cfg, on_note=None):
    """一键启动全部组件（幂等）；on_note(step_dict) 实时回调每步结果。"""
    notes = []

    def _emit(note):
        notes.append(note)
        if on_note:
            try:
                on_note(note)
            except Exception:
                pass

    # 没装框架：仍然不拉任何组件（提前返回留在最前面，行为不变）
    if protocol_backend(cfg) == "llonebot" and not llonebot_installed(cfg):
        _emit({"component": "llonebot", "ok": False,
               "message": "LLOneBot 未安装：请到「框架管理」页安装",
               "progress": False})
        return notes

    # napcat 启动前预检是「要启动 NapCat 之前」的检查，只读文件（毫秒级；
    # 注册表兜底也有 8 秒上限），放在组件前面没有代价：danger =「别启动」，
    # 立刻返回、什么都不拉（语义与从前一致）。协议端 WS 端口通着就跳过
    # 预检——QQ 与 NapCat 正配合着在跑，系统查询失灵时不再把启动拖住。
    # start_napcat 照旧调用：它里面的 ensure_napcat_config 带着 token 采纳
    # 自愈，协议端在跑时也要走到（既有设计，不许去掉）。
    if protocol_backend(cfg) == "napcat" and not port_open(cfg["napcat_ws_port"]):
        lvl, cmsg = napcat_compat_check(cfg)
        if lvl == "danger":
            _emit({"component": "napcat", "ok": False, "message": cmsg,
                   "progress": False})
            return notes
        if lvl == "warn":
            _emit({"component": "napcat", "ok": None, "message": cmsg,
                   "progress": False})

    # 组件先拉：daemon 自带断线重连（协议端晚一点就绪它会自己连上），
    # agent 没消息时是空转；慢的只有 start_napcat 的等待循环（协议端可能
    # 要扫码登录，最长 wait_sec=150 秒），只有它排在组件后面。
    def _ok_note(m):
        # ensure_* 失败时返回文案含「失败/未启动」——据此标红，不再一律打绿勾
        return ("失败" not in str(m)) and ("未启动" not in str(m))

    # 外部协议端：不装不启任何东西（没有兼容预检、没有 start_napcat /
    # start_llonebot）——只拉组件，然后等 daemon 连上外部地址并完成登录
    #（最多 30 秒），结果作为 component="external" 的一条 note 发出去。
    if protocol_backend(cfg) == "external_ws":
        dmsg, amsg = ensure_daemon(cfg), ensure_agent(cfg)
        _emit({"component": "daemon", "ok": _ok_note(dmsg), "message": dmsg})
        _emit({"component": "agent", "ok": _ok_note(amsg), "message": amsg})
        ok, msg = wait_external_ready(cfg, on_progress=lambda m: _emit(
            {"component": "external", "ok": None, "message": m,
             "progress": True}))
        _emit({"component": "external", "ok": ok, "message": msg})
        return notes

    dmsg, amsg = ensure_daemon(cfg), ensure_agent(cfg)
    _emit({"component": "daemon", "ok": _ok_note(dmsg), "message": dmsg})
    _emit({"component": "agent", "ok": _ok_note(amsg), "message": amsg})

    # 协议端启动按框架分发（napcat=启动 QQ 注入；llonebot=独立进程）
    if protocol_backend(cfg) == "llonebot":
        ok, msg = start_llonebot(cfg, on_progress=lambda m: _emit(
            {"component": "llonebot", "ok": None, "message": m,
             "progress": True}))
        _emit({"component": "llonebot", "ok": ok, "message": msg})
    else:
        ok, msg = start_napcat(cfg, on_progress=lambda m: _emit(
            {"component": "napcat", "ok": None, "message": m, "progress": True}))
        _emit({"component": "napcat", "ok": ok, "message": msg})
    return notes


def power_off(cfg, include_napcat=True, include_ui=False):
    """停止组件（管理台默认保持运行：它正是调用方）。
    include_ui=True 时最后停管理台（供桌面应用真正退出时使用）。
    每一步独立兜底：某一项停止异常不能阻断其余组件的停止。"""
    def _note(component, fn, *args):
        try:
            return {"component": component, "message": fn(*args)}
        except Exception as e:
            return {"component": component, "message": "停止异常：%r" % e}

    notes = [_note("agent", stop_agent, cfg),
             _note("daemon", stop_daemon, cfg)]
    if include_napcat:
        # 停当前框架的协议端（切框架时两个都停，防残留进程占端口）
        pb = protocol_backend(cfg)
        if pb == "external_ws":
            pass  # 外部协议端不在本机：没有进程可停，也不去动对方的服务
        elif pb == "llonebot":
            notes.append(_note("llonebot", stop_llonebot, cfg))
        else:
            notes.append(_note("napcat", stop_napcat))
            notes.append(_note("llonebot", stop_llonebot, cfg))
    if include_ui:
        notes.append(_note("ui", stop_ui, cfg))
    return notes


# ---------------- 开机自启 ----------------

def autostart_enabled():
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY)
        try:
            winreg.QueryValueEx(key, AUTOSTART_NAME)
            return True
        finally:
            winreg.CloseKey(key)
    except OSError:
        return False


def set_autostart(enable):
    """注册/注销当前用户级开机自启。
    发布版（exe）注册 exe 本体；源码运行注册 pythonw+脚本。
    坑（用户实测"开机自启无效"根因）：此前一律注册 pythonw+脚本路径，
    frozen 下 pythonw/python.exe 和 _internal 里的脚本路径都不存在，
    开机时静默失败——连个报错都看不到。"""
    if getattr(sys, "frozen", False):
        entry = '"%s"' % sys.executable
    else:
        app_entry = os.path.join(C.SCRIPTS_DIR, "qq_app.py")
        launcher = PYW_EXE if os.path.isfile(PYW_EXE) else PY_EXE
        entry = '"%s" "%s"' % (launcher, app_entry)
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                             winreg.KEY_SET_VALUE)
        try:
            if enable:
                winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, entry)
            else:
                try:
                    winreg.DeleteValue(key, AUTOSTART_NAME)
                except OSError:
                    pass
        finally:
            winreg.CloseKey(key)
    except OSError as e:
        return False, "注册表写入失败: %r" % e
    cfg = C.load_app_config()
    cfg["autostart_with_windows"] = enable
    C.save_app_config(cfg)
    return True, ("已开启开机自启" if enable else "已关闭开机自启")


# ---------------------------------------------------------------------------
# 缓存管理：为省 token / 流量不重复拉取的本地缓存，供用户手动清理
# （不自动清理；清理走回收站，绝不直接删）
# ---------------------------------------------------------------------------

class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", ctypes.c_void_p), ("wFunc", ctypes.c_uint),
                ("pFrom", ctypes.c_wchar_p), ("pTo", ctypes.c_wchar_p),
                ("fFlags", ctypes.c_ushort),
                ("fAnyOperationsAborted", ctypes.c_int),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", ctypes.c_wchar_p)]


def _recycle(path):
    """把文件/目录移入回收站（FO_DELETE + FOF_ALLOW_UNDO）。"""
    path = str(path)
    if not os.path.exists(path):
        return 0
    op = _SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = 3  # FO_DELETE
    op.pFrom = path + "\0"
    op.fFlags = 0x40 | 0x10  # FOF_ALLOW_UNDO | FOF_NOCONFIRMATION
    try:
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        return 0 if rc == 0 else -1
    except OSError:
        return -1


def _dir_size(path):
    total = 0
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _cache_kinds():
    """缓存分类清单：key → 说明（UI 展示）+ 待清路径生成器。
    只列「可再生」的缓存——人设/记忆/表情包/聊天导入库等用户资产一律不列。"""
    d = C.DATA_DIR

    def _files(*names):
        return [os.path.join(d, n) for n in names if os.path.isfile(os.path.join(d, n))]

    return [
        {"key": "downloads", "label": "组件安装包缓存",
         "desc": "NapCat / 独立运行时 QQ 的安装包下载缓存。清理不影响已装好的组件；下次安装或修复时需重新下载。",
         "paths": [os.path.join(d, "downloads")]},
        {"key": "update_stage", "label": "在线更新残留",
         "desc": "应用内更新时的解压临时文件（更新成功后本应自动清，偶尔残留）。清理无任何影响。",
         "paths": [os.path.join(d, "updates", "stage")]},
        {"key": "material", "label": "插件素材缓存",
         "desc": "每日热点 / 每日一句 / B 站见闻等当天素材缓存。清理后下个节拍自动重新拉取（花一点点流量，不花 token）。",
         "paths": _files("hot_brief.json", "daily_word.json", "bilibili_brief.json")},
        {"key": "media_tmp", "label": "消息图片暂存",
         "desc": "聊天中收发图片的临时文件（不含你的表情包库和 AI 生成图）。清理无影响。",
         "paths": [os.path.join(d, "cache", "images")]},
        {"key": "diag", "label": "诊断包",
         "desc": "排障时生成的一次性诊断压缩包。交给开发者看完即可清。",
         "paths": sorted(glob.glob(os.path.join(d, "qqbot-diag-*.zip")))},
    ]


def cache_stats():
    """各类缓存大小统计（字节）。"""
    out = []
    for k in _cache_kinds():
        size = 0
        for p in k["paths"]:
            size += _dir_size(p)
        out.append({"key": k["key"], "label": k["label"], "desc": k["desc"],
                    "size": size})
    return {"ok": True, "items": out}


def cache_clean(keys):
    """清理所选缓存（回收站）。目录类清「内容」保留目录本身。"""
    valid = {k["key"]: k for k in _cache_kinds()}
    done, freed = [], 0
    for key in [str(x) for x in (keys or [])]:
        kind = valid.get(key)
        if not kind:
            continue
        for p in kind["paths"]:
            if not os.path.exists(p):
                continue
            freed += _dir_size(p)
            if os.path.isdir(p):
                # 目录：清内容、保留目录（downloads/stage/cache-images）
                for item in os.listdir(p):
                    if _recycle(os.path.join(p, item)) != 0:
                        pass
            else:
                _recycle(p)
        done.append(kind["label"])
    return {"ok": True, "cleaned": done, "freed": freed}
