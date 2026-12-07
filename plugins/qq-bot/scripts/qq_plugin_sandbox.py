#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_plugin_sandbox.py — 插件宿主进程的 agent 侧管理器（WP-16 插件沙箱）

职责（设计 21.2「生命周期」节）：
  - 进程管理：拉起宿主进程（脚本模式 python qq_plugin_host.py /
    frozen ZCodeQQBot.exe --service plugins，照任务沙盒 worker 的
    --parent-pid 看护先例）、崩溃退避重启（1/2/4/8/16/32/60 秒）、
    窗口内反复崩溃就放弃（不再自动重启，等下一次 start()/load()）；
  - RPC 客户端：请求 id、逐方法超时、嵌套的反向请求（宿主→agent 的
    请求由读线程收下、交给小池执行，读线程绝不被阻塞）；
  - 故障策略：tick/route 超时＝宿主卡死 → 杀进程树重启（后代先于宿主；
    不走 taskkill——它依赖 WMI，慢而且会整段失灵，见 list_tree）；
    消息链调用超时只抛异常，ready 下连续多次也杀掉重启。
    杀进程树与关流一律在后台线程里做：调用线程和状态锁只等「摘下会话」
    这一步，不等进程真的结束。

线程安全：agent 里有三个线程会同时调（回复链、定时器、HTTP 处理线程）。

只 import qq_plugin_proto 与标准库。
"""

import os
import queue
import subprocess
import sys
import threading
import time

import qq_plugin_proto as proto

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class SandboxError(Exception):
    """插件沙箱异常基类。"""


class SandboxDown(SandboxError):
    """宿主没在跑 / 正在启动 / 已放弃 / 管道断。"""

    def __init__(self, msg):
        super().__init__(msg)
        self.etype = "down"
        self.msg = str(msg)


class SandboxTimeout(SandboxError):
    """调用超时。"""

    def __init__(self, msg):
        super().__init__(msg)
        self.etype = "timeout"
        self.msg = str(msg)


class SandboxRemote(SandboxError):
    """宿主应答 ok:false（对端异常 / denied / noent 等）。"""

    def __init__(self, etype, msg):
        super().__init__("%s: %s" % (etype, msg))
        self.etype = etype
        self.msg = msg


# ---------------- 进程树（只读快照，不依赖 WMI） ----------------

def list_tree(root_pid):
    """root_pid 及其后代进程的创建时刻：返回 [(进程号, 创建时刻秒), ...]，
    根在首位、父先于子。非 Windows 或取不到快照时返回 [(root_pid, None)]。
    只用只读的进程快照（Toolhelp），不走 taskkill：taskkill 要先加载 WMI
    提供程序，实测 2–5 秒，而且加载失败的那一刻连普通子进程都杀不掉、
    直接返回 1（更新脚本的注释里记着同一个坑，见 qq_update.py）。
    只认「创建时刻不早于父进程」的父子关系：快照里的父进程号可能已被别的
    进程重用，光看它会把无关进程算成后代。
    能找到哪些后代：顺着「父进程号」一路连得上的。父进程刚退出、进程对象还没
    被收割的那一小段时间里它仍在快照里，后代照样连得上、也会被带走；父进程
    对象被收割（最后一个句柄关掉）之后，它的后代就成了找不到的孤儿，不在
    结果里。"""
    root = int(root_pid)
    if os.name != "nt":
        return [(root, None)]
    import ctypes
    from ctypes import wintypes

    class _PE(ctypes.Structure):       # PROCESSENTRY32W
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260)]

    class _FT(ctypes.Structure):       # FILETIME
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snap_fn, first_fn, next_fn = (k32.CreateToolhelp32Snapshot,
                                  k32.Process32FirstW, k32.Process32NextW)
    open_fn, times_fn, close_fn = (k32.OpenProcess, k32.GetProcessTimes,
                                   k32.CloseHandle)
    snap_fn.restype = wintypes.HANDLE
    snap_fn.argtypes = [wintypes.DWORD, wintypes.DWORD]
    first_fn.restype = next_fn.restype = wintypes.BOOL
    first_fn.argtypes = next_fn.argtypes = [wintypes.HANDLE,
                                            ctypes.POINTER(_PE)]
    open_fn.restype = wintypes.HANDLE
    open_fn.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    times_fn.restype = wintypes.BOOL
    times_fn.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(_FT)] * 4
    close_fn.argtypes = [wintypes.HANDLE]

    def _ctime(pid):
        """进程创建时刻（秒）；打不开（已退出 / 没权限）返回 None。"""
        h = open_fn(0x1000, False, pid)     # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            buf = [_FT() for _ in range(4)]
            if not times_fn(h, *[ctypes.byref(b) for b in buf]):
                return None
            return float((buf[0].hi << 32) | buf[0].lo) / 1e7
        finally:
            close_fn(h)

    root_ct = _ctime(root)
    if root_ct is None:
        return [(root, None)]
    snap = snap_fn(0x2, 0)                 # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        return [(root, root_ct)]
    kids = {}
    try:
        pe = _PE()
        pe.dwSize = ctypes.sizeof(_PE)
        more = first_fn(snap, ctypes.byref(pe))
        while more:
            kids.setdefault(int(pe.th32ParentProcessID), []).append(
                int(pe.th32ProcessID))
            more = next_fn(snap, ctypes.byref(pe))
    finally:
        close_fn(snap)
    out = [(root, root_ct)]
    stack = [(root, root_ct)]
    seen = {root}
    while stack:
        parent, pct = stack.pop()
        for pid in kids.get(parent, ()):
            if pid in seen or pid in (0, 4, os.getpid()):
                continue
            seen.add(pid)
            ct = _ctime(pid)
            if ct is None or ct < pct:
                continue    # 打不开，或它比「父进程」创建得还早（父进程号被重用）
            out.append((pid, ct))
            stack.append((pid, ct))
    return out


def kill_tree(root_pid):
    """结束 root_pid 及其后代：后代先于父进程，逐个 os.kill（Windows 上就是
    TerminateProcess）。本进程自己、系统空闲进程与 System 永不在名单里；
    结束不了的（已退出 / 没权限）跳过。返回发出过结束信号的进程号。"""
    try:
        nodes = list_tree(int(root_pid))
    except Exception:
        nodes = [(int(root_pid), None)]
    mine = os.getpid()
    hit = []
    for pid, _ct in reversed(nodes):
        if pid in (0, 4, mine):
            continue
        try:
            os.kill(pid, 9)
        except OSError:
            continue
        hit.append(pid)
    return hit


class PluginSandbox:
    """一个宿主进程对应一个实例（D2 里挂在 PluginHost.sandbox 上）。"""

    # ---- 时间与故障常量（秒）。构造参数 timing=dict 可逐项覆盖，
    #      只接受本类已有的名字（测试缩短用；未知键报 ValueError）。----
    START_TIMEOUT = 30       # 拉起后等首个 ping 应答的上限
    PING_TIMEOUT = 10        # 健康检查
    LOAD_TIMEOUT = 30        # load（加载全部沙箱插件）
    TICK_TIMEOUT = 15        # tick；超时＝宿主卡死 → 杀进程重启
    ROUTE_TIMEOUT = 55       # route（管理台代理本来就是 60 秒）
    MSG_TIMEOUT = 5          # 消息链调用：inject / on_message / observe / call
    BACKOFF = (1, 2, 4, 8, 16, 32, 60)   # 崩溃后退避序列（超出取末位）
    HEALTHY_RESET = 600      # 连续健康这么久，崩溃计数清零
    GIVEUP_CRASHES = 5       # 窗口内崩满这次数 → 放弃（不再自动重启）
    GIVEUP_WINDOW = 600      # 崩溃计数窗口（秒）
    STUCK_MSG_TIMEOUTS = 3   # ready 下连续消息链超时次数 → 杀进程重启
    POOL_SIZE = 3            # 反向请求小池的线程数（并发执行 handler）
    # 单个会话的待写队列上限（宿主不读 stdin 时的积压上限）。按条数限：64 条 ×
    # 单条上限 8 MB 的理论最坏约 512 MB，实际到不了——宿主不读时消息链上的调用
    # 连续 3 次超时（每次 5 秒）就会结束它，队列里最多积几条；定时回调与页面接口
    # 超时即结束。真要再收紧就改成按字节数限幅
    WQ_MAX = 64

    def __init__(self, log_fn=print, parent_pid=None, stderr_path=None,
                 timing=None, cmd=None):
        self.log_fn = log_fn
        self.parent_pid = int(parent_pid if parent_pid is not None
                              else os.getpid())
        self.stderr_path = stderr_path
        self._cmd = list(cmd) if cmd else None
        if timing:
            unknown = [k for k in timing
                       if not hasattr(type(self), k)]
            if unknown:
                raise ValueError("未知的时间常量: %s" % ",".join(unknown))
            for k, v in timing.items():
                setattr(self, k, v)
        # 反向请求处理器（D2 登记 PluginAPI 代理与 daemon 白名单时用）
        self._rev_handlers = {}
        # 宿主通知出口（可整体替换）
        self.on_notify = self._default_notify
        # 拉起成功后的回调（D2：PluginHost._on_sandbox_ready —— 宿主重启后
        # 里面什么插件都没装，agent 要借它重新下发加载）
        self.on_ready = None
        # 状态机：stopped → starting → ready；崩溃 → backoff → starting；
        # 窗口内崩满 → gave_up
        self._state = "stopped"
        self._proc = None
        self._gen = 0            # 会话代号：重启后旧线程/旧应答一律作废
        self._launching = False
        self._stop_seq = 0       # stop() 被调过的次数：拉起流程用它发现「期间被停止」
        self._reader = None
        self._rev_queue = queue.Queue()
        self._pend = {}
        self._pend_lock = threading.Lock()
        self._id = 0
        self._id_lock = threading.Lock()
        self._wq = None                      # 当前会话的待写队列 (proc, data)：每次拉起新建
        self._retired = []                   # 已交给后台结束的会话进程（等它们退出用）
        self._wq_full_last = 0.0             # 待写队列满告警的上次打点（同一分钟最多一行）
        self._life = threading.RLock()       # 状态与进程句柄
        self._crash_times = []
        self._restarts = 0
        self._ready_since = None
        self._started_at = None
        self._last_error = None
        self._stuck = 0
        self._revq_last = 0.0    # 反向排队告警的上次打点（同一分钟最多一行）

    # ---------------- 启动命令与进程参数（照 _worker_cmd 先例） ----------------

    def _host_cmd(self):
        """宿主进程启动命令。cmd= 构造参数可整体覆盖（测试用假宿主脚本）。"""
        if self._cmd:
            return list(self._cmd)
        if getattr(sys, "frozen", False):
            return [os.path.abspath(sys.executable), "--service", "plugins",
                    "--parent-pid", str(self.parent_pid)]
        host_py = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "qq_plugin_host.py")
        return [sys.executable, host_py, "--parent-pid", str(self.parent_pid)]

    def _cwd(self, cmd):
        """宿主进程的 cwd。cmd 由 _launch 算好传入（_host_cmd 只调一次）。"""
        if len(cmd) > 1 and str(cmd[1]).lower().endswith(".py"):
            return os.path.dirname(os.path.abspath(cmd[1]))
        return os.path.dirname(os.path.abspath(__file__))

    def _open_stderr(self):
        """stderr 落文件（追加；超过 5 MB 先改名 .1 再新建）；没给路径就丢弃。"""
        if not self.stderr_path:
            return subprocess.DEVNULL
        try:
            if os.path.isfile(self.stderr_path) and \
                    os.path.getsize(self.stderr_path) > 5 * 1024 * 1024:
                try:
                    os.replace(self.stderr_path, self.stderr_path + ".1")
                except OSError as e:
                    # 轮转失败（如上一宿主的子进程还握着句柄）：不丢日志，
                    # 照旧追加写原文件，绝不回落到 DEVNULL
                    self._log("PLUGIN_SANDBOX_STDERR_ROTATE_FAIL", "%r" % e)
            return open(self.stderr_path, "ab")
        except OSError:
            return subprocess.DEVNULL

    def _log(self, tag, detail):
        try:
            self.log_fn("%s %s" % (tag, detail))
        except Exception:
            pass

    def _default_notify(self, n, a):
        """缺省通知出口：宿主日志打一行；load_fail 等 fail 通知也透传，
        便于排障（不打消息正文，只打插件名与异常说明）。"""
        if n == "log":
            self.log_fn("PLUGIN[%s] %s" % (a.get("p", "?"), a.get("msg", "")))
        elif n in ("load_fail", "tick_fail", "inject_fail", "onmsg_fail",
                   "observe_fail"):
            self.log_fn("PLUGIN[%s] %s %s"
                        % (a.get("p", "?"), n, a.get("msg", "")))

    def register_reverse(self, method, handler):
        """登记反向请求处理器：handler(plugin_name, args) -> result。
        读线程只收发，handler 在两个线程的小池里执行。"""
        self._rev_handlers[method] = handler

    # ---------------- 状态与生命周期 ----------------

    def state(self):
        with self._life:
            pid = None
            if self._proc is not None and self._proc.poll() is None:
                pid = self._proc.pid
            now = time.time()
            crashes = len([t for t in self._crash_times
                           if now - t <= self.GIVEUP_WINDOW])
            return {"state": self._state, "pid": pid, "crashes": crashes,
                    "restarts": self._restarts, "started_at": self._started_at,
                    "last_error": self._last_error}

    def start(self):
        """拉起宿主并等首个 ping（START_TIMEOUT 内应答才算 ready；超时按
        一次崩溃处理）。已在 ready 且进程活着则原样返回。显式调用（含从
        gave_up 恢复）会清空崩溃窗口重新计数。"""
        with self._life:
            if self._launching:
                return
            if self._state == "ready" and self._proc is not None \
                    and self._proc.poll() is None:
                return
            self._crash_times = []
            self._stuck = 0
        self._launch("start")

    def _launch(self, why):
        """拉起＋等 ping。所有入口（显式 start / load、退避后的自动重启）都走
        这里，互斥标志 _launching 在本函数里置位与复位——自动重启与显式
        start 共用同一个互斥，谁先到谁拉起，后到的直接返回（二轮复审必须修-1：
        此前自动重启不置 _launching，与 load()/start() 交错时两个拉起互相
        拆台、后败者被退避守卫吞掉，状态机永久停在 backoff）。
        进入时在锁里做最终裁决（同窗口的另一个入口，复审必须修-3）：
        restart 要求状态仍是 backoff——期间被 stop()（stopped）或崩满
        （gave_up）就放弃，不让停止之后宿主复活、不让「已放弃」被覆盖；
        start 要求状态不是 ready。
        拉起过程中状态被置成 stopped / gave_up 的（stop() 不等拉起结束），
        ping 应答后也不转 ready：把刚起的进程收掉、返回 False。
        Popen 失败：从 starting/ready 态来的按一次崩溃记账转退避；显式
        start（stopped/gave_up 态）把失败交给调用方（load() 会抛 SandboxDown）。"""
        with self._life:
            if self._launching:
                return False        # 已有线程在拉起：不叠加
            if why == "restart":
                if self._state != "backoff":
                    self._log("PLUGIN_SANDBOX_LAUNCH_ABORT",
                              "reason=%s state=%s（拉起前状态已变，放弃）"
                              % (why, self._state))
                    return False
            elif self._state == "ready" and self._proc is not None \
                    and self._proc.poll() is None:
                return True
            self._launching = True
            stop0 = self._stop_seq    # 裁决通过时 stop() 的次数：期间被停止会变
        try:
            return self._launch_locked(why, stop0)
        finally:
            with self._life:
                self._launching = False

    def _launch_locked(self, why, stop0):
        """_launch 的主体（调用方已持有 _launching 这个「拉起中」标记）。
        stop0＝裁决通过时 stop() 被调过的次数；Popen 之后、登记新进程之前
        再核一次——期间被停止就不登记（否则这里会把 stopped 覆盖成
        starting，stop() 返回后宿主复活），把刚起的进程直接收掉。"""
        # 作废可能还在的旧会话（不等旧进程结束：杀进程与关流在后台做）
        self._teardown_channels("新一轮拉起")
        with self._life:
            if self._stop_seq != stop0:
                self._log("PLUGIN_SANDBOX_LAUNCH_ABORT",
                          "reason=%s state=%s（Popen 前已被停止，放弃）"
                          % (why, self._state))
                return False
            stderr_fh = self._open_stderr()
            cmd = self._host_cmd()      # 只算一次：Popen 与 cwd 共用
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=stderr_fh,
                    cwd=self._cwd(cmd),
                    creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
            except OSError as e:
                self._last_error = "拉起失败: %s" % e
                self._log("PLUGIN_SANDBOX_DOWN",
                          "pid=- reason=%s" % self._last_error)
                self._on_crash(self._last_error, launching=True)
                return False
            # 每个会话自己的待写队列与写线程（S3c：阻塞写不落在调用线程）。
            # 不跨会话复用一个写线程：旧会话的写线程若卡在旧管道的写上
            #（孤儿后代握着读端），新会话的请求就永远发不出去
            wq = queue.Queue(maxsize=self.WQ_MAX)
            proc._sbx_wq = wq
            self._wq = wq
            self._proc = proc
            self._state = "starting"
            self._log("PLUGIN_SANDBOX_START",
                      "pid=%d reason=%s" % (proc.pid, why))
            self._spawn_pool()
            threading.Thread(target=self._writer_loop, args=(proc, wq),
                             daemon=True,
                             name="sbx-writer-%x-%d" % (id(self) & 0xFFFF,
                                                        self._gen)).start()
            self._reader = threading.Thread(target=self._read_loop,
                                            args=(proc, self._gen),
                                            daemon=True)
            self._reader.start()
        try:
            self._call("ping", {}, self.START_TIMEOUT, allow_starting=True)
        except SandboxError as e:
            self._last_error = "启动 ping 未应答: %s" % e
            self._on_crash(self._last_error, proc=proc)
            # 兜底（收口审查应当修-1）：状态已是 stopped / gave_up 时 _on_crash 直接
            # 返回、不作废会话。stop() 那条路它自己会把进程收掉；别的途径把状态
            # 置成 gave_up 时刚起的这个进程就没人收了——它还挂在实例上的话在这里收
            drop = None
            with self._life:
                if self._proc is proc:
                    _, drop = self._detach(proc)
            if drop is not None:
                self._log("PLUGIN_SANDBOX_LAUNCH_ABORT",
                          "reason=%s pid=%d state=%s（启动 ping 未应答：收掉刚起的进程）"
                          % (why, proc.pid, self._state))
                self._end_session(drop, "插件宿主会话已更换", "启动 ping 未应答")
            return False
        stale = False
        with self._life:
            if self._proc is not proc:
                return False        # 已被新一轮拉起/停止取代
            if self._state != "starting" or self._stop_seq != stop0:
                # 拉起期间被 stop()（状态已是 stopped / 停止计数变了）/
                # 崩满（gave_up）：不转 ready，把刚起的进程收掉
                #（二轮复审必须修-3：stop() 返回后宿主复活、已放弃被覆盖）
                self._log("PLUGIN_SANDBOX_LAUNCH_ABORT",
                          "reason=%s state=%s（拉起期间状态已变，不转就绪）"
                          % (why, self._state))
                _, drop = self._detach(proc)
                stale = True
        if stale:
            self._end_session(drop, "插件宿主会话已更换", "拉起期间状态已变")
            return False
        with self._life:
            if self._proc is not proc:
                return False        # 等锁期间已被新一轮拉起/停止取代
            self._state = "ready"
            self._ready_since = time.time()
            self._started_at = self._ready_since
            if why != "start":
                self._restarts += 1
            self._log("PLUGIN_SANDBOX_READY", "pid=%d" % proc.pid)
        self._fire_ready()
        return True

    def _fire_ready(self):
        """每次拉起成功（状态置成 ready 之后、_life 锁外面）调一次 on_ready。
        回调抛异常只打一行日志（回调坏了不影响状态机）。跑在拉起它的线程上。"""
        cb = self.on_ready
        if cb is None:
            return
        try:
            cb()
        except Exception as e:
            self._log("PLUGIN_SANDBOX_READY_HOOK_FAIL", "%r" % e)

    def _detach(self, proc=None):
        """【在 _life 锁内调用】把当前会话从实例上摘下来：进程与待写队列取走、
        会话代号加一（旧代号的读线程 / 小池 / 待写消息随之作废），并叫醒空闲
        的旧写线程让它退出。全是不会阻塞的操作。挂起项不在这里结清——由紧跟
        其后的 _end_session 在锁外做。
        proc 不为空且不是当前进程时什么都不摘（返回 (False, None)）：它已被
        别的路径（stop() / 先到的崩溃路径）处理过。
        返回 (是否摘了, 摘下的进程或 None)。"""
        cur = self._proc
        if proc is not None and cur is not proc:
            return False, None
        wq = self._wq
        self._proc = None
        self._wq = None
        self._gen += 1
        if cur is not None:
            # 已经退出的旧进程在这里摘掉（收口审查应当修-2）：Popen 对象握着进程
            # 句柄，列表只增不减的话句柄会随启停次数一直累积；还活着的（正在被
            # 后台结束）留在表里，等调用方核对
            self._retired = [p for p in self._retired if p.poll() is None]
            self._retired.append(cur)
        if wq is not None:
            try:
                wq.put_nowait(None)        # 哨兵：空闲的旧写线程取到就退出
            except queue.Full:
                pass       # 队列满＝写线程正忙着：它写完取下一条时发现会话已结束
        return True, cur

    def _end_session(self, proc, msg, reason):
        """_detach 之后在锁外调用：结清挂起项，把摘下的进程交给后台结束。"""
        self._settle_all_down(msg)
        self._retire(proc, reason)

    def _teardown_channels(self, reason):
        """一次新的拉起前：作废可能还在的旧会话。多数时候没有旧会话（崩溃
        路径在 _on_crash 里已经作废过），有也只是 load() 从退避态显式拉起
        这类情况。不等旧进程结束。"""
        with self._life:
            _, drop = self._detach()
        self._end_session(drop, "插件宿主会话已更换", reason)

    def _retire(self, proc, reason):
        """结束一个已被摘下的会话进程（幂等）：一次性后台线程里先杀进程树，
        再关它的三个标准流。两步都可能很慢甚至不返回，所以调用方一律不等
        ——此前杀进程是同步的：跑在回复链 / 定时器线程上时拖着整条消息链
        （实测多等 2–5 秒），跑在状态锁里时连 state() / stop() 都跟着排队。"""
        if proc is None or getattr(proc, "_sbx_retired", False):
            return
        proc._sbx_retired = True

        def _run():
            self._kill(reason, _proc=proc)
            self._close_streams(proc)

        threading.Thread(target=_run, daemon=True, name="sbx-dispose").start()

    def _close_streams(self, proc):
        """关一个会话的三个标准流。只能在后台线程里调——关 stdin 可能永远
        不返回（二轮复审必须修-2）：宿主留下的孤儿后代若继承了协议管道的
        读端（插件用 close_fds=False / os.system 起的长命子进程）又不读不退，
        卡在那个管道上的写线程就一直握着 BufferedWriter 的内部锁，close()
        就一直等它。孤儿活着期间那个写线程废了，所以每个会话有自己的写线程
        （见 _launch_locked），新会话不受影响。"""
        try:
            # stdin 放最后关：写线程可能正卡在它的 write 上
            for f in (proc.stdout, proc.stderr, proc.stdin):
                try:
                    if f is not None:
                        f.close()
                except Exception:
                    pass
        except Exception as e:
            self._log("PLUGIN_SANDBOX_DISPOSE_FAIL", "%r" % e)

    def _on_crash(self, reason, launching=False, proc=None):
        """记一次崩溃并作废当前会话：转 backoff 并派退避重启线程；窗口内
        崩满即放弃。锁内只做不会阻塞的事——摘下进程与待写队列、会话代号
        加一、结清挂起项、记账；进程的结束交给 _retire 的后台线程。
        proc＝调用方认定的出错进程：只有它还是当前会话的进程时才作废会话
        （不是的话说明已被 stop() / 先到的另一条崩溃路径处理过，这里只按
        状态决定记不记账）；不给 proc 就作废当前会话（如果有）。
        launching=True＝退避中的重启拉起自己失败：backoff 态也走完整记账
        （记崩、顺延退避、再派重启），状态机不会卡死在 backoff；
        stopped/gave_up 态照旧直接返回（显式 start() 的失败交给调用方）。"""
        restart_delay = None
        with self._life:
            if self._state in ("stopped", "gave_up"):
                return          # stop() 之后 / 已放弃：不再叠加
            if self._state == "backoff" and not launching:
                return          # 已在退避：不叠加（重启拉起失败才重入）
            _, drop = self._detach(proc)
            pid = drop.pid if drop is not None else -1
            now = time.time()
            if self._ready_since and now - self._ready_since >= self.HEALTHY_RESET:
                self._crash_times = []      # 连续健康足够久：计数清零
            self._ready_since = None
            self._crash_times.append(now)
            self._crash_times = [t for t in self._crash_times
                                 if now - t <= self.GIVEUP_WINDOW]
            self._last_error = str(reason)
            self._log("PLUGIN_SANDBOX_DOWN",
                      "pid=%s reason=%s crashes=%d/%d"
                      % (pid, reason, len(self._crash_times), self.GIVEUP_CRASHES))
            self._settle_all_down("插件宿主已退出")
            if len(self._crash_times) >= self.GIVEUP_CRASHES:
                self._state = "gave_up"
                self._log("PLUGIN_SANDBOX_GIVEUP",
                          "pid=%s 窗口 %d 秒内崩溃 %d 次，停用自动重启"
                          % (pid, self.GIVEUP_WINDOW, len(self._crash_times)))
            else:
                self._state = "backoff"
                restart_delay = self.BACKOFF[min(len(self._crash_times) - 1,
                                                 len(self.BACKOFF) - 1)]
        self._retire(drop, reason)
        if restart_delay is None:
            return              # 已放弃：不再派重启
        threading.Thread(target=self._restart_after, args=(restart_delay,),
                         daemon=True).start()

    def _restart_after(self, delay):
        time.sleep(delay)
        with self._life:
            if self._state != "backoff" or self._launching:
                return
            self._log("PLUGIN_SANDBOX_RESTART", "退避 %s 秒后重启" % delay)
        # 最终裁决在 _launch 里（锁内）：到这里状态若已被 stop()/崩满改掉，
        # _launch("restart") 直接放弃，不会把 stopped 覆盖回去
        try:
            self._launch("restart")
        except Exception as e:
            # 重启调度线程绝不能悄悄死掉：按 launching=True 记一次崩，续上退避
            self._log("PLUGIN_SANDBOX_RESTART_FAIL", "%r" % e)
            self._on_crash("重启拉起异常: %r" % e, launching=True)

    def stop(self):
        """停止宿主（不再自动重启）。挂起请求全部以 down 结束。
        进行中的拉起（显式或自动重启）看到停止计数变化后不会把新进程登记
        上来。本调用立刻返回、不等旧进程结束：杀进程树与关流在后台做；
        要确认进程已退出的调用方看 _retired 里各进程的 poll()。"""
        with self._life:
            self._state = "stopped"
            self._stop_seq += 1
            _, drop = self._detach()
        self._log("PLUGIN_SANDBOX_STOP",
                  "pid=%s" % (drop.pid if drop is not None else -1,))
        self._end_session(drop, "插件宿主已停止", "已停止")

    # ---------------- RPC 原语 ----------------

    def _call(self, method, args, timeout, allow_starting=False):
        """发请求并等应答：宿主不在 ready 抛 SandboxDown；超时抛
        SandboxTimeout；应答 ok:false 抛 SandboxRemote。返回应答的 r。"""
        with self._life:
            ok_state = self._state == "ready" or \
                (allow_starting and self._state == "starting")
            proc = self._proc
            dead = proc is not None and proc.poll() is not None
        if dead:
            self._host_gone(proc)
        if not ok_state or proc is None or dead:
            raise SandboxDown("插件宿主未运行（state=%s）" % self._state)
        with self._id_lock:
            self._id += 1
            rid = self._id
        entry = {"ev": threading.Event(), "out": None}
        with self._pend_lock:
            self._pend[rid] = entry
        try:
            self._write(proto.make_req(rid, method, args))
            if not entry["ev"].wait(timeout):
                raise SandboxTimeout("调用超时（%.1fs）：%s" % (timeout, method))
        finally:
            with self._pend_lock:
                self._pend.pop(rid, None)
        out = entry["out"]
        if out is not None and out[0] == "ok":
            return out[1]
        if out is not None:
            if out[1] == "down":    # 管道断/宿主退出结清的挂起项
                raise SandboxDown(out[2])
            raise SandboxRemote(out[1], out[2])
        raise SandboxDown("插件宿主已退出：%s" % method)

    def _host_gone(self, proc):
        """调用时发现进程已经退出、状态却还在 ready / starting：说明读线程
        没等到 EOF（宿主留下的孤儿后代握着协议管道的写端，管道不算断）——
        按崩溃处理，让自动重启接管；否则状态机会带着一个已死的进程停在
        ready，每条调用都报未运行却没人重启。"""
        with self._life:
            hit = self._proc is proc and self._state in ("ready", "starting")
        if hit:
            self._on_crash("进程已退出", proc=proc)

    def _write(self, obj, proc=None):
        """校验并把 (proc, data) 交给专职写线程，立刻返回（S3c：调用线程
        不再承担阻塞写——宿主活着但不读 stdin 时，阻塞发生在写线程里，
        调用方的超时照常生效）。仍同步抛出的异常与旧语义一致：enc 失败 →
        SandboxRemote("proto", "结果无法序列化: …")；超过 LINE_MAX →
        SandboxRemote("proto", "请求超过单行上限 …")；目标进程为空、已退出
        或已不是当前会话的进程 → SandboxDown("插件宿主不在运行")；待写
        队列满（宿主不读 stdin）→ SandboxDown。写入后宿主死掉的情况由
        读线程的 EOF 路径以 down 结清挂起项。"""
        try:
            data = proto.enc(obj)
        except (TypeError, ValueError, RecursionError) as e:
            raise SandboxRemote("proto", "结果无法序列化: %s" % e)
        if len(data) > proto.LINE_MAX:
            raise SandboxRemote("proto",
                                "请求超过单行上限 %d 字节" % proto.LINE_MAX)
        with self._life:
            if proc is None:
                proc = self._proc
            current = proc is self._proc
        if not current or proc.poll() is not None or proc.stdin is None:
            raise SandboxDown("插件宿主不在运行")
        wq = getattr(proc, "_sbx_wq", None)
        if wq is None:
            raise SandboxDown("插件宿主不在运行")
        try:
            wq.put_nowait((proc, data))
        except queue.Full:
            # 宿主不读 stdin、积压到了上限：立刻判 down，不让调用方干等超时
            with self._life:
                now = time.time()
                quiet = now - self._wq_full_last < 60
                if not quiet:
                    self._wq_full_last = now
            if not quiet:
                self._log("PLUGIN_SANDBOX_WQ_FULL",
                          "pid=%d 上限 %d 条（宿主不读 stdin）"
                          % (proc.pid, self.WQ_MAX))
            raise SandboxDown("插件宿主积压已满（宿主不读 stdin）")
        return True

    def _writer_loop(self, proc, wq):
        """一个会话一个写线程：所有往这个宿主 stdin 的阻塞写集中在这里
        （S3c）。绝不抛出。会话被摘下之后就退出（取到哨兵，或取到消息时
        会话已不是当前的）；不是发给本会话进程的消息丢弃。写线程若正卡在
        旧管道的写上（孤儿后代握着读端），它就卡在那里被弃掉——新会话有
        自己的写线程，不受影响。"""
        while True:
            item = wq.get()
            if item is None or proc is not self._proc:
                return
            if item[0] is not proc:
                continue        # 不是发给本会话进程的：丢弃
            try:
                proc.stdin.write(item[1])
                proc.stdin.flush()
            except Exception as e:
                self._log("PLUGIN_SANDBOX_WRITE_FAIL", "%r" % e)

    def _settle(self, obj):
        rid = obj.get("id")
        with self._pend_lock:
            entry = self._pend.pop(rid, None)
        if entry is None:
            return      # 迟到的旧应答：会话已作废
        if obj.get("ok") is True:
            entry["out"] = ("ok", obj.get("r"))
        else:
            e = obj.get("e") or {}
            entry["out"] = ("err", e.get("t", "remote"), e.get("m", ""))
        entry["ev"].set()

    def _settle_all_down(self, msg):
        with self._pend_lock:
            entries = list(self._pend.values())
            self._pend.clear()
        for e in entries:
            e["out"] = ("err", "down", msg)
            e["ev"].set()

    # ---------------- 读线程与反向请求小池 ----------------

    def _read_loop(self, proc, gen):
        reader = proto.LineReader()
        stream = proc.stdout
        try:
            while True:
                try:
                    chunk = stream.read1(65536)
                except (OSError, ValueError):
                    chunk = b""
                if not chunk:
                    break       # EOF：进程没了
                for line in reader.feed(chunk):
                    try:
                        obj = proto.dec(line)
                    except proto.ProtoError as e:
                        self._proto_bad(proc, "%s" % e)
                        return
                    k = obj.get("k")
                    if k == "res":
                        self._settle(obj)
                    elif k == "req":
                        # 反向请求交给小池，读线程绝不被阻塞（带入队时刻与
                        # 来源进程：应答只写回读出它的那个 proc，S3c）
                        self._rev_queue.put((gen, proc, obj, time.time()))
                    elif k == "ntf":
                        try:
                            self.on_notify(obj.get("n"), obj.get("a") or {})
                        except Exception:
                            pass
        finally:
            self._on_eof(proc, gen)

    def _proto_bad(self, proc, msg):
        """协议坏行＝通道不可信：结束这个进程；它是当前会话时才按崩溃处理
        （旧会话的读线程迟到的坏行不能连累新会话）。"""
        self._log("PLUGIN_SANDBOX_DOWN", "pid=%d reason=协议错误 %s"
                  % (proc.pid, msg))
        with self._life:
            current = self._proc is proc
        if not current:
            self._retire(proc, "协议错误（旧会话）")
            return
        self._on_crash("协议错误：%s" % msg, proc=proc)

    def _on_eof(self, proc, gen):
        with self._life:
            if self._proc is not proc:
                return          # 旧会话的读线程：进程已被更换，不记崩溃
            if self._state == "stopped":
                self._settle_all_down("插件宿主已停止")
                return
            if self._state == "backoff":
                return          # 已由超时路径记过崩溃
        self._on_crash("管道断开（EOF）", proc=proc)

    def _spawn_pool(self):
        # 池线程按会话代号退出（二轮复审应当修-1）：此前看共享的 _running 标志，
        # 新会话把它置回真之后，旧会话没在那个窗口里轮询到的池线程就永远不退
        # ——每次自动重启泄漏 POOL_SIZE 个线程
        gen = self._gen
        for i in range(self.POOL_SIZE):
            threading.Thread(target=self._pool_loop, args=(gen,),
                             daemon=True, name="sbx-pool-%d-%d" % (gen, i)).start()

    def _pool_loop(self, gen):
        while True:
            try:
                item = self._rev_queue.get(timeout=0.5)
            except queue.Empty:
                if gen != self._gen:
                    return          # 本线程所属的会话已结束
                continue
            if item[0] != gen:
                if item[0] < gen:
                    continue        # 旧会话的请求：作废（没人等它的应答）
                # 新会话的请求：队列是跨会话共用的，别丢——放回去让新会话的
                # 池线程处理，自己退出（本线程的会话已经结束）
                self._rev_queue.put(item)
                return
            try:
                self._pool_one(*item)
            except Exception as e:
                # 池线程绝不能死：任何异常只打一行日志
                self._log("PLUGIN_SANDBOX_POOL_ERR", "%r" % e)

    def _pool_one(self, gen, proc, obj, enqueued_at):
        wait = time.time() - enqueued_at
        if wait > 5:
            with self._life:
                if time.time() - self._revq_last >= 60:
                    self._revq_last = time.time()
                    self._log("PLUGIN_SANDBOX_REV_QUEUE",
                              "method=%s wait=%.1fs"
                              % (obj.get("m", "?"), wait))
        if gen != self._gen:
            return          # 旧会话的请求：作废，不回（回了也无人等）
        method = obj.get("m", "")
        rid = obj.get("id")
        handler = self._rev_handlers.get(method)
        if handler is None:
            self._res_err(rid, "noent", "agent 侧没有登记反向方法 %s"
                          % str(method)[:80], proc)
            return
        try:
            r = handler(obj.get("p"), obj.get("a") or {})
        except SandboxError as e:
            # 基类没有 .etype/.msg：getattr 兜底，别让 AttributeError 杀线程
            self._res_err(rid, getattr(e, "etype", "remote"),
                          getattr(e, "msg", str(e)), proc)
            return
        except Exception as e:
            eo = proto.remote_error(e)
            self._res_err(rid, eo["t"], eo["m"], proc)
            return
        try:
            self._write(proto.make_res_ok(rid, r), proc=proc)
        except SandboxRemote as e:
            # 结果太大 / 无法序列化：回一条 ok:false，宿主进程与池线程都
            # 不受影响（超长 → 宿主按协议错误退出 → 杀重启的路径走不到）
            if "序列化" in e.msg:
                msg = e.msg
            else:
                msg = "结果太大，无法回传（%s）" % e.msg
            self._res_err(rid, "remote", msg, proc)

    def _res_err(self, rid, etype, msg, proc):
        """回一条错误应答。类型字段与说明先各自截短（二轮复审应当修-6）：
        noent / 异常这两条路径此前没有兜底——说明过长或类型字段不是字符串
        时 _write 同步抛出，宿主会一直等到反向应答上限。截短后仍发不出去
        （会话已结束）就只记一行日志，池线程不死。"""
        try:
            t, m = str(etype)[:32], str(msg)[:2000]
        except Exception:
            t, m = "remote", "错误说明不可读"
        try:
            self._write(proto.make_res_err(rid, t, m), proc=proc)
        except SandboxError as e:
            try:
                self._write(proto.make_res_err(
                    rid, "remote", "错误说明无法回传（%s）" % str(e)[:120]),
                    proc=proc)
            except SandboxError as e2:
                self._log("PLUGIN_SANDBOX_RES_FAIL", "%r" % (e2,))

    # ---------------- 进程结束手段 ----------------

    def _kill(self, reason, _proc=None):
        """结束宿主进程树（后代先于宿主，见模块级 kill_tree——不走 taskkill），
        最后确认宿主本身已结束。只在 _retire 的后台线程里调。"""
        with self._life:
            proc = _proc if _proc is not None else self._proc
        if proc is None:
            return
        try:
            if proc.poll() is not None:
                return          # 已经死了：不再打日志、不再补刀
        except OSError:
            pass
        self._log("PLUGIN_SANDBOX_KILL", "pid=%d reason=%s" % (proc.pid, reason))
        kill_tree(proc.pid)
        try:
            if proc.poll() is None:
                proc.kill()
        except OSError:
            pass

    # ---------------- 公开调用面 ----------------

    def ping(self):
        return self._call("ping", {}, self.PING_TIMEOUT)

    def load(self, names, builtin_dir, user_dir, perms=None):
        """加载一批沙箱插件。perms＝插件名 → {"declared":…, "enforced":[…]}
        （注册类方法的权限检查在宿主加载时按它查），原样透传给宿主。
        宿主不在跑（含 gave_up）时先拉起；别的线程正在拉起时等它结束
        （每 0.1 秒看一次，最多 START_TIMEOUT + LOAD_TIMEOUT）再按状态走。
        仍不是 ready 时异常说明带 state 与 last_error（不再出现「未知原因」）。"""
        self.start()
        deadline = time.time() + self.START_TIMEOUT + self.LOAD_TIMEOUT
        while True:
            with self._life:
                launching = self._launching
            if not launching or time.time() >= deadline:
                break
            time.sleep(0.1)
        with self._life:
            if self._state != "ready":
                raise SandboxDown("插件宿主无法启动（state=%s last_error=%s）"
                                  % (self._state,
                                     self._last_error or "无"))
        return self._call("load",
                          {"names": list(names), "builtin_dir": builtin_dir,
                           "user_dir": user_dir, "perms": perms or {}},
                          self.LOAD_TIMEOUT)

    def tick(self, only=None):
        return self._timed_call("tick", {"only": only} if only else {},
                                self.TICK_TIMEOUT, kill_on_timeout=True)

    def route(self, name, method, args):
        return self._timed_call("route",
                                {"name": name, "method": method,
                                 "args": args if args is not None else {}},
                                self.ROUTE_TIMEOUT, kill_on_timeout=True)

    def inject(self, ct, cid, sender_id=None, sender_name=None):
        return self._msg_call("inject", {"ct": ct, "cid": cid,
                                         "sender_id": sender_id,
                                         "sender_name": sender_name})

    def on_message(self, msg):
        return self._msg_call("on_message", {"msg": msg})

    def observe(self, msg):
        return self._msg_call("observe", {"msg": msg})

    def call(self, name, fn, args):
        return self._msg_call("call", {"name": name, "fn": fn, "args": args})

    def _timed_call(self, method, args, timeout, kill_on_timeout):
        """tick / route：超时＝宿主卡死 → 作废会话并记一次崩溃（进程在后台
        结束，不占调用线程）。"""
        try:
            return self._call(method, args, timeout)
        except SandboxTimeout:
            self._log("PLUGIN_SANDBOX_TIMEOUT",
                      "pid=%s method=%s timeout=%s"
                      % (self._safe_pid(), method, timeout))
            if kill_on_timeout:
                self._on_crash("超时：%s" % method)
            raise

    def _msg_call(self, method, args):
        """消息链调用（inject/on_message/observe/call）：超时只抛
        SandboxTimeout 并计数；ready 下连续 STUCK_MSG_TIMEOUTS 次＝宿主
        卡死嫌疑 → 作废会话、后台杀进程重启。计数在成功调用后清零。"""
        try:
            r = self._call(method, args, self.MSG_TIMEOUT)
            self._stuck = 0
            return r
        except SandboxTimeout:
            self._log("PLUGIN_SANDBOX_TIMEOUT",
                      "pid=%s method=%s timeout=%s"
                      % (self._safe_pid(), method, self.MSG_TIMEOUT))
            hit = False
            with self._life:
                if self._state == "ready":
                    self._stuck += 1
                    if self._stuck >= self.STUCK_MSG_TIMEOUTS:
                        self._stuck = 0
                        hit = True
            if hit:
                # 锁外做：作废会话与记账都不阻塞，杀进程在后台线程
                self._on_crash("连续消息链超时")
            raise

    def _safe_pid(self):
        with self._life:
            return self._proc.pid if self._proc else -1
