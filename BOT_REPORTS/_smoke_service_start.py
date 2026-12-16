# -*- coding: utf-8 -*-
"""冒烟：服务启动三条隐患（WP-18，2026-12-09 用户点名要修）。

A  抢端口失败的 daemon / agent 分身立刻以退出码 3 退出（真进程实测，
   先占住端口再以脚本模式拉起，日志行 SERVICE_PORT_BUSY + os._exit(3)）；
B  power_on 在协议端 WS 端口通着时跳过启动前预检、路径上的系统查询
   挂住也不拖住组件启动（_ps_lines / 兼容预检 / 注册表兜底全部打桩）；
   协议端没在跑的路径用例钉住「预检照旧做、启动照旧等」行为不变；
B′ power_on 顺序：组件（daemon/agent）先拉、协议端后启——协议端挂住时
   组件已在前面拉起（daemon 自带断线重连，不该陪扫码等待 150 秒）；
   llonebot 未装时仍在最前面直接 return 不拉组件；
C  ensure_daemon / ensure_agent / ensure_ui 的拉起段进 Windows 命名互斥量
   （跨进程语义由命名互斥量提供，这里用两线程并发验证：只拉起一次、
   锁超时后先查端口再放行、不同组件互不影响）。

全离线隔离：
  - import 被测模块之前把 QQBOT_DATA_DIR 指到一次性临时目录；
  - sys.dont_write_bytecode = True，不写 __pycache__；
  - 不读不写 ~/.zcode-qq-bot 与 ~/.zcode，不联网，不连运行中服务，
    6099（生产 NapCat WebUI）一律打桩答「不通」；
  - 端口一律启动前现取空闲端口（3001/39763/39764/39765 是生产机器人的）；
  - 只结束本测试自己 Popen 的进程（按 PID，进程在不在用 qq_proctree
    .wait_gone 判断，不用 taskkill / tasklist / wmic）；
  - 跑完核对全部子进程退出并删除临时目录。
"""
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
import traceback

sys.dont_write_bytecode = True
ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

TMP = pathlib.Path(tempfile.mkdtemp(prefix="qqbot-smoke-svcstart-"))
os.environ["QQBOT_DATA_DIR"] = str(TMP / "data_main")
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"
import qq_common as QC  # noqa: E402
import qq_services as S  # noqa: E402
import qq_proctree  # noqa: E402

HAS_COMPONENT_LOCK = hasattr(S, "_component_lock")

fails = []
n_pass = 0
_LISTENERS = []          # 本测试打开的全部监听（finally 统一关）
_CHILDREN = []           # 本测试 Popen 的全部子进程（finally 按进程号收尾）
_RELEASES = []           # 挂桩用的放行事件（finally 统一 set）


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:160] if extra else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)
    return cond


# ---------------- 隔离与打桩小工具 ----------------

def new_data(name):
    d = TMP / name
    (d / "logs").mkdir(parents=True, exist_ok=True)
    (d / "token").write_text("p18-ctl-token", encoding="utf-8")
    (d / "ws_token").write_text("p18-local-ws-token", encoding="utf-8")
    QC.DATA_DIR = str(d)
    QC.DATA_ROOT = d
    return d


def fake_qqnt(name, napcat_installed, napcat_adapted, ws_port):
    """带假 QQ.exe 的 QQNT 目录；napcat_installed=NapCat 引导文件在；
    napcat_adapted=versions 布局里当前版本 app 目录有 loadNapCat.js。"""
    d = TMP / name
    (d / "config").mkdir(parents=True, exist_ok=True)
    (d / "QQ.exe").write_bytes(b"")
    (d / "launcher-user.bat").write_bytes(b"")
    conf = {"network": {"websocketServers": [{
        "name": "qqbot", "enable": True, "host": "127.0.0.1",
        "port": ws_port, "messagePostFormat": "array",
        "reportSelfMessage": True, "enableForcePushEvent": True,
        "token": "p18-local-ws-token", "debug": False}],
        "httpServers": [], "httpSseServers": [], "httpClients": [],
        "websocketClients": [], "plugins": []}}
    if napcat_installed:
        (d / "NapCatWinBootMain.exe").write_bytes(b"")
        app = d / "versions" / "9.9.99" / "resources" / "app"
        app.mkdir(parents=True, exist_ok=True)
        (d / "versions" / "config.json").write_text(
            json.dumps({"curVersion": "9.9.99"}), encoding="utf-8")
        if napcat_adapted:
            (app / "loadNapCat.js").write_bytes(b"")
    (d / "config" / "onebot11_10001.json").write_text(
        json.dumps(conf), encoding="utf-8")
    return d


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def open_listener(port):
    ln = socket.socket()
    ln.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ln.bind(("127.0.0.1", int(port)))
    ln.listen(8)
    _LISTENERS.append(ln)
    return ln


def base_cfg(ws_port, daemon_port, admin_port, ui_port, qqnt):
    return {"bot_qq": "10001", "napcat_ws_port": ws_port,
            "daemon_port": daemon_port, "agent_admin_port": admin_port,
            "ui_port": ui_port, "qqnt_dir": str(qqnt), "napcat_mode": ""}


class Patches:
    """场景级打桩：记录原函数，restore() 全量还原。"""

    def __init__(self):
        self._orig = {}

    def set(self, mod, name, value):
        self._orig[(id(mod), name)] = getattr(mod, name, None)
        setattr(mod, name, value)

    def restore(self):
        for (mid, name), fn in self._orig.items():
            for m in (S, QC, subprocess):
                if id(m) == mid:
                    if fn is None:
                        delattr(m, name)
                    else:
                        setattr(m, name, fn)
        self._orig.clear()


def hang_stub(patches, mod, name, event, safe):
    """记录调用并把调用挂住直到 event 放行；放行后返回 safe 占位值，
    绝不转发真实函数（放开的僵尸线程不许摸到真实环境）。"""
    def inner(*a, **k):
        inner.calls += 1
        event.wait(30)
        return safe
    inner.calls = 0
    patches.set(mod, name, inner)
    return inner


def record_stub(patches, mod, name, real=None):
    """记录调用并照常转发（或转发到给定替身）。"""
    fn = real if real is not None else getattr(mod, name)

    def inner(*a, **k):
        inner.calls.append((a, k))
        return fn(*a, **k)
    inner.calls = []
    patches.set(mod, name, inner)
    return inner


def capture_stdout():
    """把 sys.stdout 换成 StringIO，返回（旧句柄, 缓冲）。"""
    old = sys.stdout
    buf = io.StringIO()
    sys.stdout = buf
    return old, buf


class SpawnRecorder:
    """_spawn 打桩：记录 script 并立刻把组件端口开起来（WP-25 前：wait_port
    立即通；WP-25 后：identify_component 立即认出自己人，见 fake_ident）。
    传 seq 时把「spawn:<script>」追加进共享序列（与 start_llonebot 等桩的
    记录合起来验证调用顺序）。"""

    def __init__(self, port_of, delay=0.0, seq=None):
        self.scripts = []
        self._port_of = port_of      # script -> 端口
        self._delay = delay
        self._seq = seq

    def __call__(self, script, args, log_name):
        self.scripts.append(script)
        if self._seq is not None:
            self._seq.append("spawn:" + script)
        if self._delay:
            t = threading.Thread(target=self._open, args=(script,), daemon=True)
            t.start()
        else:
            # 先把端口开好再返回：ensure_* 的等待循环首查即中（不给耗时断言
            # 留 0.3 秒步进轮询的地板）
            self._open(script)
        return _SpawnedProc()

    def _open(self, script):
        if self._delay:
            time.sleep(self._delay)
        try:
            open_listener(self._port_of[script])
        except OSError:
            pass


class _SpawnedProc:
    """_spawn 桩的返回值：WP-25 的 _ensure_component 会对返回值查 poll()——
    桩里的组件一直在跑，poll 恒 None（「已起来」由端口＋身份识别表达）。"""

    pid = 424242

    def poll(self):
        return None


def fake_ident_factory(pc):
    """WP-25 桩：把 identify_component 打成「端口通的就是本数据目录的组件」。
    与旧桩「wait_port 立即通」表达同一个场景（桩拉起的组件成功起来并在服务），
    只是「已在运行」的判定从端口可连换成了身份识别；拉起前端口没人听时照旧
    返回 (None, None)，让 ensure 走到真正的拉起分支。只引用调用时的
    S.port_open（B3 场景里它是打了桩的），不引 PowerShell 查询。"""
    def fake_ident(kind, port, timeout=0.8):
        try:
            if S.port_open(port):
                return ("ours", 424242)
        except Exception:
            pass
        return (None, None)
    pc.set(S, "identify_component", fake_ident)


def wait_thread(t, sec):
    t.join(sec)
    return not t.is_alive()


# =====================================================================
# 静态断言（S 组）
# =====================================================================
SRC_SVC = (SCRIPTS / "qq_services.py").read_text(encoding="utf-8")
SRC_DAEMON = (SCRIPTS / "qq_daemon.py").read_text(encoding="utf-8")
SRC_AGENT = (SCRIPTS / "qq_bot_agent.py").read_text(encoding="utf-8")

chk("S1 daemon 源码含 SERVICE_PORT_BUSY 与 os._exit(3)",
    "SERVICE_PORT_BUSY" in SRC_DAEMON and "os._exit(3)" in SRC_DAEMON)
chk("S2 agent 源码含 SERVICE_PORT_BUSY 与 os._exit(3)",
    "SERVICE_PORT_BUSY" in SRC_AGENT and "os._exit(3)" in SRC_AGENT)
chk("S3 qq_services 含命名互斥量 _component_lock / CreateMutexW / 锁名前缀",
    HAS_COMPONENT_LOCK and "CreateMutexW" in SRC_SVC
    and "ZCodeQQBot::ensure-" in SRC_SVC)
chk("S4 power_on 里预检有「WS 端口通着就跳过」闸门",
    'not port_open(cfg["napcat_ws_port"]):' in SRC_SVC
    and "napcat_compat_check(cfg)" in SRC_SVC)
chk("S5 QQNT 目录解析等待上限常量=8 秒",
    "_QQNT_DIR_QUERY_TIMEOUT = 8" in SRC_SVC)

# =====================================================================
# B 组：power_on 不被系统查询拖住（进程内打桩）
# =====================================================================

# ---- B1：WS 通着 + 系统查询入口全部挂住 → power_on 5 秒内返回 ----
rel_b1 = threading.Event()
_RELEASES.append(rel_b1)
pc = Patches()
try:
    ws, dp, ap, up = (free_port() for _ in range(4))
    open_listener(ws)                       # 协议端 WS 端口「通着」
    data = new_data("b1_data")
    qqnt = fake_qqnt("b1_qqnt", True, True, ws)
    cfg = base_cfg(ws, dp, ap, up, qqnt)
    h_ps = hang_stub(pc, S, "_ps_lines", rel_b1, [])
    h_hosts = hang_stub(pc, S, "qq_update_block_active", rel_b1, False)
    h_ver = hang_stub(pc, QC, "qq_current_version", rel_b1, "")
    h_reg = hang_stub(pc, QC, "detect_qqnt_dir", rel_b1, "")
    r_compat = record_stub(pc, S, "napcat_compat_check")
    ports = {"qq_daemon.py": dp, "qq_bot_agent.py": ap}
    spawn = SpawnRecorder(ports)
    pc.set(S, "_spawn", spawn)
    fake_ident_factory(pc)
    old, buf = capture_stdout()
    t = threading.Thread(target=S.power_on, args=(cfg,), daemon=True)
    t0 = time.perf_counter()
    t.start()
    within = wait_thread(t, 5.0)
    dur = time.perf_counter() - t0
    sys.stdout = old
    # 阈值 5 秒：确定性地板是两次「端口没开」探测各约 1 秒（本机连一个关闭端口要等满
    # 1 秒超时），实测 2.1 秒；这台机器常被别的程序占满 CPU，留 1 秒不到的余量会抖红。
    # 精度由 B1b 的结构断言（四类系统查询入口零调用）保证，这里只防「又被几十秒的等待拖住」
    chk("B1a power_on（WS 通 + 系统查询挂住）5 秒内返回", within,
        "duration=%.2fs" % dur)
    chk("B1b 启动前预检被跳过（兼容预检与四类系统查询入口一次都没调）",
        len(r_compat.calls) == 0 and h_hosts.calls == 0 and h_ver.calls == 0
        and h_reg.calls == 0 and h_ps.calls == 0,
        "compat=%d hosts=%d ver=%d reg=%d ps=%d"
        % (len(r_compat.calls), h_hosts.calls, h_ver.calls, h_reg.calls,
           h_ps.calls))
    chk("B1c 预检没拖住组件：daemon 与 agent 都被拉起",
        spawn.scripts == ["qq_daemon.py", "qq_bot_agent.py"],
        spawn.scripts)
    rel_b1.set()
    wait_thread(t, 10)
finally:
    pc.restore()

# ---- B3：WS 没通（协议端没在跑）→ 预检照旧做、启动照旧等（行为不变）----
pc = Patches()
try:
    ws, dp, ap, up = (free_port() for _ in range(4))
    data = new_data("b3_data")
    qqnt = fake_qqnt("b3_qqnt", True, True, ws)
    cfg = base_cfg(ws, dp, ap, up, qqnt)
    flag = {"ws": False}                    # 假 QQ 被拉起后才「打开」WS
    real_port_open = S.port_open

    def port_open_p18(port, _f=flag, _ws=ws):
        if int(port) == int(_ws):
            return _f["ws"]
        if int(port) == 6099:
            return False                    # 生产 NapCat WebUI 一律答不通
        return real_port_open(port)

    r_compat = record_stub(pc, S, "napcat_compat_check")
    pc.set(S, "port_open", port_open_p18)
    pc.set(S, "qq_update_block_active", lambda: True)

    def fake_qq_popen(cmd, **k):            # 记录 QQ 拉起并「打开」WS
        fake_qq_popen.calls.append(cmd)
        flag["ws"] = True
        class _P:                           # 最小 Popen 替身
            pid = 0
            def poll(self):
                return 0
        return _P()
    fake_qq_popen.calls = []
    pc.set(S, "subprocess", type("M", (), {
        "Popen": staticmethod(fake_qq_popen), "DEVNULL": -3,
        "STDOUT": -2, "PIPE": -1, "CREATE_NO_WINDOW": 0x08000000})())
    ports = {"qq_daemon.py": dp, "qq_bot_agent.py": ap}
    spawn = SpawnRecorder(ports)
    pc.set(S, "_spawn", spawn)
    fake_ident_factory(pc)
    notes = S.power_on(cfg)
    by = {n["component"]: n for n in notes}
    chk("B3a 协议端没在跑时预检照旧做（兼容预检恰好一次）",
        len(r_compat.calls) == 1, len(r_compat.calls))
    chk("B3b 启动照旧等：NapCat 启动被发起并等到 WS 就绪",
        len(fake_qq_popen.calls) == 1
        and by.get("napcat", {}).get("ok") is True
        and "已就绪" in str(by.get("napcat", {}).get("message")),
        by.get("napcat"))
    chk("B3c daemon 与 agent 照旧拉起",
        spawn.scripts == ["qq_daemon.py", "qq_bot_agent.py"],
        spawn.scripts)
finally:
    pc.restore()

# ---- B4：WS 没通 + QQ 刚升级（NapCat 未适配）→ danger 闸门照旧拦 ----
pc = Patches()
try:
    ws, dp, ap, up = (free_port() for _ in range(4))
    data = new_data("b4_data")
    qqnt = fake_qqnt("b4_qqnt", True, False, ws)   # app 目录缺 loadNapCat.js
    cfg = base_cfg(ws, dp, ap, up, qqnt)
    pc.set(S, "qq_update_block_active", lambda: True)
    ports = {"qq_daemon.py": dp, "qq_bot_agent.py": ap}
    spawn = SpawnRecorder(ports)
    pc.set(S, "_spawn", spawn)
    notes = S.power_on(cfg)
    nap = next((n for n in notes if n["component"] == "napcat"), {})
    chk("B4a danger 闸门照旧：QQ 已更新提醒出现，立刻返回、什么都不拉",
        nap.get("ok") is False and "已更新" in str(nap.get("message"))
        and spawn.scripts == [], nap)
finally:
    pc.restore()

# ---- B5：QQNT 目录解析的注册表兜底挂住 → 限时按「不知道」继续 ----
rel_b5 = threading.Event()
_RELEASES.append(rel_b5)
pc = Patches()
try:
    ws, dp, ap, up = (free_port() for _ in range(4))
    open_listener(ws)
    data = new_data("b5_data")
    empty = TMP / "b5_emptydir"
    empty.mkdir(parents=True, exist_ok=True)
    qqnt = fake_qqnt("b5_qqnt", True, True, ws)
    cfg = base_cfg(ws, dp, ap, up, qqnt)
    cfg["qqnt_dir"] = str(empty)            # 配置目录失效 → 走注册表兜底
    h_reg = hang_stub(pc, QC, "detect_qqnt_dir", rel_b5, "")
    pc.set(S, "_QQNT_DIR_QUERY_TIMEOUT", 1)  # 冒烟提速；真实上限由 S5 钉 8
    ports = {"qq_daemon.py": dp, "qq_bot_agent.py": ap}
    spawn = SpawnRecorder(ports)
    pc.set(S, "_spawn", spawn)
    fake_ident_factory(pc)
    old, buf = capture_stdout()
    t = threading.Thread(target=S.power_on, args=(cfg,), daemon=True)
    t.start()
    within = wait_thread(t, 8.0)
    sys.stdout = old
    logged = buf.getvalue()
    chk("B5a 注册表兜底挂住时 power_on 仍在 8 秒内走完（限时不被拖住）",
        within and len(spawn.scripts) == 2,
        "scripts=%s" % spawn.scripts)
    chk("B5b 超时按「不知道」继续 + 日志留痕",
        "QQNT_DIR_TIMEOUT" in logged and "action=continue" in logged,
        [ln for ln in logged.splitlines() if "QQNT_DIR_TIMEOUT" in ln][:2])
    rel_b5.set()
    wait_thread(t, 10)
finally:
    pc.restore()

# ---- B6：组件先拉（B′ 顺序）——协议端挂住时 daemon/agent 已在前面拉起 ----
rel_b6 = threading.Event()
_RELEASES.append(rel_b6)
pc = Patches()
try:
    ws, dp, ap, up = (free_port() for _ in range(4))
    data = new_data("b6_data")
    qqnt = fake_qqnt("b6_qqnt", True, True, ws)   # WS 端口不通（不起监听）
    cfg = base_cfg(ws, dp, ap, up, qqnt)

    def hang_napcat(cfg, **k):                    # 挂住直到测试放行
        hang_napcat.calls += 1
        # 进入瞬间同步记下当时的组件拉起进度（无竞态的顺序证据）
        hang_napcat.spawns_at_entry = list(spawn.scripts)
        rel_b6.wait(30)
        return (True, "stubbed")
    hang_napcat.calls = 0
    hang_napcat.spawns_at_entry = None
    pc.set(S, "start_napcat", hang_napcat)
    pc.set(S, "qq_update_block_active", lambda: True)
    ports = {"qq_daemon.py": dp, "qq_bot_agent.py": ap}
    spawn = SpawnRecorder(ports)
    pc.set(S, "_spawn", spawn)
    fake_ident_factory(pc)
    res = {}
    t = threading.Thread(
        target=lambda: res.setdefault("notes", S.power_on(cfg)), daemon=True)
    t.start()
    deadline = time.time() + 12
    while time.time() < deadline and hang_napcat.calls == 0:
        time.sleep(0.05)
    chk("B6a 进入 start_napcat 时 daemon/agent 已先拉起（组件不排在其后等）",
        hang_napcat.calls == 1
        and hang_napcat.spawns_at_entry == ["qq_daemon.py", "qq_bot_agent.py"],
        "at_entry=%s" % (hang_napcat.spawns_at_entry,))
    rel_b6.set()
    wait_thread(t, 10)
    by = {n["component"]: n for n in res.get("notes", [])}
    chk("B6b 两条组件 note 仍在返回里（文案不变）",
        by.get("daemon", {}).get("ok") is True
        and "已启动" in str(by.get("daemon", {}).get("message"))
        and by.get("agent", {}).get("ok") is True
        and "已启动" in str(by.get("agent", {}).get("message")),
        by.get("daemon"))
finally:
    pc.restore()

# ---- B7：llonebot 未安装 → 直接 return 不拉组件（行为不变）----
pc = Patches()
try:
    ws, dp, ap, up = (free_port() for _ in range(4))
    data = new_data("b7_data")
    qqnt = fake_qqnt("b7_qqnt", False, False, ws)
    cfg = base_cfg(ws, dp, ap, up, qqnt)
    cfg["protocol_backend"] = "llonebot"     # 隔离数据目录里无任何安装物
    r_llob = record_stub(pc, S, "start_llonebot")
    ports = {"qq_daemon.py": dp, "qq_bot_agent.py": ap}
    spawn = SpawnRecorder(ports)
    pc.set(S, "_spawn", spawn)
    notes = S.power_on(cfg)
    ll = next((n for n in notes if n["component"] == "llonebot"), {})
    chk("B7 llonebot 未安装：仍在最前面直接 return，不拉组件也不启动框架",
        spawn.scripts == [] and len(r_llob.calls) == 0
        and ll.get("ok") is False and "未安装" in str(ll.get("message")), ll)
finally:
    pc.restore()

# ---- B8：llonebot 已安装 → 同样先拉组件再启动框架 ----
pc = Patches()
try:
    ws, dp, ap, up = (free_port() for _ in range(4))
    data = new_data("b8_data")
    qqnt = fake_qqnt("b8_qqnt", False, False, ws)
    cfg = base_cfg(ws, dp, ap, up, qqnt)
    cfg["protocol_backend"] = "llonebot"
    llobdir = TMP / "b8_llob"
    llobdir.mkdir(parents=True, exist_ok=True)
    (llobdir / "llonebot.cmd").write_bytes(b"")   # llonebot_installed 判定物
    cfg["llonebot_dir"] = str(llobdir)
    seq = []
    ports = {"qq_daemon.py": dp, "qq_bot_agent.py": ap}
    spawn = SpawnRecorder(ports, seq=seq)

    def fake_start_llonebot(cfg, **k):
        seq.append("start_llonebot")
        return (True, "stubbed")
    pc.set(S, "start_llonebot", fake_start_llonebot)
    pc.set(S, "_spawn", spawn)
    fake_ident_factory(pc)
    notes = S.power_on(cfg)
    by = {n["component"]: n for n in notes}
    chk("B8 llonebot 已安装：先拉 daemon/agent 再启动框架（顺序正确）",
        seq == ["spawn:qq_daemon.py", "spawn:qq_bot_agent.py", "start_llonebot"]
        and by.get("daemon", {}).get("ok") is True
        and by.get("llonebot", {}).get("ok") is True, seq)
finally:
    pc.restore()

# ---- B9：warn 级（不危险）时顺序仍是 预检 → 组件 → start_napcat ----
pc = Patches()
try:
    ws, dp, ap, up = (free_port() for _ in range(4))
    data = new_data("b9_data")
    qqnt = fake_qqnt("b9_qqnt", True, True, ws)   # 适配良好 → 不会 danger
    cfg = base_cfg(ws, dp, ap, up, qqnt)          # WS 端口不通（不起监听）
    real_compat = S.napcat_compat_check
    seq = []

    def compat_rec(cfg2):
        seq.append("preflight")
        return real_compat(cfg2)
    pc.set(S, "napcat_compat_check", compat_rec)
    pc.set(S, "qq_update_block_active", lambda: False)   # hosts 锁未开 → warn

    def fake_start_napcat(cfg, **k):
        seq.append("start_napcat")
        return (True, "stubbed")
    pc.set(S, "start_napcat", fake_start_napcat)
    ports = {"qq_daemon.py": dp, "qq_bot_agent.py": ap}
    spawn = SpawnRecorder(ports, seq=seq)
    pc.set(S, "_spawn", spawn)
    fake_ident_factory(pc)
    notes = S.power_on(cfg)
    by = {n["component"]: n for n in notes}
    has_warn = any(n.get("component") == "napcat" and n.get("ok") is None
                   and not n.get("progress") for n in notes)
    chk("B9 warn 级：顺序仍是 预检 → 组件 → start_napcat，warn 照旧 _emit",
        seq == ["preflight", "spawn:qq_daemon.py", "spawn:qq_bot_agent.py",
                "start_napcat"]
        and has_warn and by.get("daemon", {}).get("ok") is True, seq)
finally:
    pc.restore()

# =====================================================================
# C 组：组件拉起段的跨进程互斥（两线程并发；跨进程语义由命名互斥量提供）
# =====================================================================

# ---- C1：两个线程同时拉起同一组件 → 只 _spawn 一次 ----
pc = Patches()
try:
    ws, dp, ap, up = (free_port() for _ in range(4))
    data = new_data("c1_data")
    qqnt = fake_qqnt("c1_qqnt", False, False, ws)
    cfg = base_cfg(ws, dp, ap, up, qqnt)
    ports = {"qq_daemon.py": dp, "qq_bot_agent.py": ap}
    spawn = SpawnRecorder(ports, delay=1.5)   # 拉起慢（1.5 秒后才开端口）
    pc.set(S, "_spawn", spawn)
    fake_ident_factory(pc)
    msgs = []

    def _starter():
        msgs.append(S.ensure_daemon(cfg))
    t1 = threading.Thread(target=_starter, daemon=True)
    t2 = threading.Thread(target=_starter, daemon=True)
    t1.start()
    time.sleep(0.05)
    t2.start()
    ok1 = wait_thread(t1, 30)
    ok2 = wait_thread(t2, 30)
    chk("C1a 两处并发拉起同一组件只 _spawn 一次",
        ok1 and ok2 and len(spawn.scripts) == 1, spawn.scripts)
    chk("C1b 文案保持现有字符串：一处「已启动」一处「已在运行」",
        sorted(msgs) == ["daemon 已启动", "daemon 已在运行"], msgs)
finally:
    pc.restore()

# ---- C2+C3：锁一直被占超过等待时间 → 先查端口再放行；不同组件互不影响 ----
pc = Patches()
try:
    ws, dp, ap, up = (free_port() for _ in range(4))
    data = new_data("c2_data")
    qqnt = fake_qqnt("c2_qqnt", False, False, ws)
    cfg = base_cfg(ws, dp, ap, up, qqnt)
    if HAS_COMPONENT_LOCK:
        real_lock = S._component_lock
        pc.set(S, "_component_lock",
               lambda name, wait_sec=45: real_lock(name, 1))  # 等待压到 1 秒
        ports = {"qq_daemon.py": dp, "qq_bot_agent.py": ap}
        spawn = SpawnRecorder(ports)
        pc.set(S, "_spawn", spawn)
        fake_ident_factory(pc)
        holder = S._component_lock("daemon", wait_sec=30)
        msgs = {}
        try:
            with holder as got:
                chk("C2a 直接取锁拿到（acquired=True）", bool(got))
                old, buf = capture_stdout()
                res = {}

                def _daemon_starter():
                    res["d"] = S.ensure_daemon(cfg)

                def _agent_starter():
                    res["a"] = S.ensure_agent(cfg)
                t1 = threading.Thread(target=_daemon_starter, daemon=True)
                t2 = threading.Thread(target=_agent_starter, daemon=True)
                t1.start()
                t2.start()
                ok1 = wait_thread(t1, 30)
                ok2 = wait_thread(t2, 30)
        finally:
            sys.stdout = old
            logged = buf.getvalue()
        chk("C2b 锁超时放行：daemon 照常拉起（不是报失败干等）",
            ok1 and res.get("d") == "daemon 已启动", res.get("d"))
        chk("C2c 放行前写了 COMPONENT_LOCK_TIMEOUT 日志行",
            "COMPONENT_LOCK_TIMEOUT name=daemon action=proceed" in logged,
            [ln for ln in logged.splitlines() if "COMPONENT_LOCK_TIMEOUT"
             in ln][:2])
        chk("C3 不同组件的锁互不影响：daemon 锁被占住时 agent 照常拉起",
            ok2 and res.get("a") == "agent 已启动", res.get("a"))
        chk("C2d 两个组件各自只拉起一次",
            sorted(spawn.scripts) == ["qq_bot_agent.py", "qq_daemon.py"],
            spawn.scripts)
    else:
        chk("C2a 直接取锁拿到（acquired=True）", False, "无 _component_lock")
        chk("C2b 锁超时放行：daemon 照常拉起（不是报失败干等）", False,
            "无 _component_lock")
        chk("C2c 放行前写了 COMPONENT_LOCK_TIMEOUT 日志行", False,
            "无 _component_lock")
        chk("C2d 两个组件各自只拉起一次", False, "无 _component_lock")
        chk("C3 不同组件的锁互不影响：daemon 锁被占住时 agent 照常拉起",
            False, "无 _component_lock")
finally:
    pc.restore()

# ---- C4：命名互斥量语义（拿到 / 超时 / 释放后可再取 / 名字互不干扰）----
# 注意：Windows 互斥量按线程递归持有——同线程二次取锁会立刻再入成功，
# 「等锁超时」必须换一个没有持有它的线程来验。
def _try_lock(name, wait_sec, out):
    lk = S._component_lock(name, wait_sec=wait_sec)
    out["got"] = lk.__enter__()
    if out["got"]:
        lk.__exit__(None, None, None)


if HAS_COMPONENT_LOCK:
    lk1 = S._component_lock("smoke-p18-c4", wait_sec=5)
    got1 = lk1.__enter__()
    out2, out3 = {}, {}
    t2 = threading.Thread(target=_try_lock,
                          args=("smoke-p18-c4", 0.5, out2), daemon=True)
    t2.start()
    t2.join(5)
    t3 = threading.Thread(target=_try_lock,
                          args=("smoke-p18-c4-other", 0.5, out3), daemon=True)
    t3.start()
    t3.join(5)
    lk1.__exit__(None, None, None)
    lk4 = S._component_lock("smoke-p18-c4", wait_sec=5)
    got4 = lk4.__enter__()
    lk4.__exit__(None, None, None)
    chk("C4 命名互斥量：独占 / 他线程等待超时 False / 异名不受影响 / 释放后可再取",
        bool(got1) and out2.get("got") is False and bool(out3.get("got"))
        and bool(got4),
        (got1, out2.get("got"), out3.get("got"), got4))
else:
    chk("C4 命名互斥量：独占 / 他线程等待超时 False / 异名不受影响 / 释放后可再取",
        False, "无 _component_lock")

# ---- C5：等锁超时那一刻端口已经通 → 回「已在运行」，不再拉起（三处同型）----
# 派单 C 验收原文「等锁超时后再查一次端口——通了就回『已在运行』」：
# C1 钉拿到锁后的查端口，C2 钉超时后端口没通的放行，本条补「超时那一刻
# 端口已经通着」的组合。锁被主线程握住；端口在 0.5 秒后开起来（模拟先到
# 一方正在拉起）；另一线程以压缩等待（1 秒）调 ensure_*。
pc = Patches()
try:
    ws, dp, ap, up = (free_port() for _ in range(4))
    data = new_data("c5_data")
    qqnt = fake_qqnt("c5_qqnt", False, False, ws)
    cfg = base_cfg(ws, dp, ap, up, qqnt)
    if HAS_COMPONENT_LOCK:
        real_lock = S._component_lock
        pc.set(S, "_component_lock",
               lambda name, wait_sec=45: real_lock(name, 1))   # 等待压到 1 秒
        spawned = []

        def spawn_rec(script, args, log_name):
            spawned.append(script)          # 只记录，不开端口
        pc.set(S, "_spawn", spawn_rec)
        cases = (("a", "daemon", dp, S.ensure_daemon, "daemon 已在运行",
                  "name=daemon"),
                 ("b", "agent", ap, S.ensure_agent, "agent 已在运行",
                  "name=agent"),
                 ("c", "ui", up, S.ensure_ui, "管理台已在运行", "name=ui"))
        for letter, name_, port, fn, want, locktag in cases:
            holder = S._component_lock(name_, wait_sec=30)
            res = {}
            n0 = len(spawned)
            with holder:
                threading.Timer(0.5, lambda p=port: open_listener(p)).start()
                time.sleep(0.05)            # 让「0.5 秒后开端口」从现在起算
                old, buf = capture_stdout()
                t = threading.Thread(
                    target=lambda f=fn: res.setdefault("msg", f(cfg)),
                    daemon=True)
                t.start()
                joined = wait_thread(t, 15)
                sys.stdout = old
                logged = buf.getvalue()
            chk("C5%s 等锁超时那一刻端口已通：%s" % (letter, want),
                joined and res.get("msg") == want, res.get("msg"))
            chk("C5%s 这一轮 _spawn 零调用（该路径按派单不写放行日志，"
                "放行日志由 C2c 钉）" % letter,
                len(spawned) == n0, spawned[n0:])
    else:
        for letter, want in zip("abc", ("daemon 已在运行", "agent 已在运行",
                                        "管理台已在运行")):
            chk("C5%s 等锁超时那一刻端口已通：%s" % (letter, want), False,
                "无 _component_lock")
            chk("C5%s 这一轮 _spawn 零调用（该路径按派单不写放行日志，"
                "放行日志由 C2c 钉）" % letter, False,
                "无 _component_lock")
finally:
    pc.restore()

# =====================================================================
# A 组：真进程——抢端口失败的分身立刻以退出码 3 退出
# =====================================================================

def run_isolated(cmd, data_dir):
    """隔离数据目录 + 输出落盘地拉起真进程；返回 (Popen, 输出文件路径)。"""
    out_path = TMP / ("a_%s_out.log" % abs(hash(tuple(cmd))) )
    f = open(out_path, "w", encoding="utf-8", errors="replace")
    try:
        env = dict(os.environ)
        env["QQBOT_DATA_DIR"] = str(data_dir)
        p = subprocess.Popen(
            [sys.executable] + cmd, cwd=str(SCRIPTS), env=env,
            stdout=f, stderr=subprocess.STDOUT,
            creationflags=0x08000000)       # CREATE_NO_WINDOW
    finally:
        f.close()
    _CHILDREN.append(p)
    return p, out_path


def expect_busy_exit(tag, p, out_path, port, wait_sec=5.0):
    """5 秒内以退出码 3 退出、日志有 SERVICE_PORT_BUSY 行、进程不在。"""
    deadline = time.time() + wait_sec
    while time.time() < deadline and p.poll() is None:
        time.sleep(0.1)
    exited = p.poll() is not None
    rc = p.poll()
    out = ""
    try:
        out = pathlib.Path(out_path).read_text(encoding="utf-8",
                                               errors="replace")
    except OSError:
        pass
    gone = exited and qq_proctree.wait_gone(p.pid, 3.0)
    if not exited:
        p.kill()
        p.wait()
    chk("%s 5 秒内以退出码 3 退出" % tag,
        exited and rc == 3, "rc=%s exited=%s" % (rc, exited))
    chk("%s 日志有 SERVICE_PORT_BUSY port=%d action=exit" % (tag, port),
        "SERVICE_PORT_BUSY port=%d action=exit" % port in out,
        out.strip().splitlines()[-1:] if out.strip() else "无输出")
    chk("%s 进程确实不在了" % tag, bool(gone), "pid=%s" % p.pid)


ws = free_port()
dead = free_port()                          # 没人监听的 WS 地址（不被连接）
data_a = new_data("a_data")
qqnt_a = fake_qqnt("a_qqnt", False, False, ws)

busy = free_port()
ln_busy = open_listener(busy)               # 先占住端口（模拟先到的分身）
try:
    p, outp = run_isolated(
        ["qq_daemon.py", "--port", str(busy),
         "--ws-url", "ws://127.0.0.1:%d" % dead,
         "--ws-token", "x", "--ctl-token", "y"], data_a)
    expect_busy_exit("A1 daemon", p, outp, busy)
finally:
    ln_busy.close()

busy2 = free_port()
ln_busy2 = open_listener(busy2)
try:
    p, outp = run_isolated(
        ["qq_bot_agent.py", "--port", str(free_port()),
         "--admin-port", str(busy2)], data_a)
    expect_busy_exit("A2 agent", p, outp, busy2)
finally:
    ln_busy2.close()

# ---------------- 收尾：核对零残留 ----------------
for rel in _RELEASES:
    rel.set()
time.sleep(0.2)
for ln in _LISTENERS:
    try:
        ln.close()
    except OSError:
        pass
for p in _CHILDREN:                          # 只收自己 Popen 的（按进程号）
    if p.poll() is None:
        p.kill()
    p.wait()
gone_all = all(qq_proctree.wait_gone(p.pid, 5.0) for p in _CHILDREN)
chk("收尾 本测试拉起的全部子进程已退出", gone_all,
    [(p.pid, p.poll()) for p in _CHILDREN])
QC.DATA_DIR = str(TMP / "data_main")
QC.DATA_ROOT = TMP / "data_main"
shutil.rmtree(TMP, ignore_errors=True)
chk("收尾 临时目录已删除", not TMP.exists())

print("PASS/FAIL 汇总：通过 %d 项，失败 %d 项" % (n_pass, len(fails)))
if fails:
    print("失败项：")
    for f in fails:
        print("  - %s" % f)
    sys.exit(1)
