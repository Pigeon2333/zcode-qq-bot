#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_plugin_host.py — 插件宿主进程（WP-16 插件沙箱，设计 21.2）

由 agent（qq_plugin_sandbox.PluginSandbox）拉起的独立进程：
  脚本模式  python qq_plugin_host.py --parent-pid <agent pid>
  frozen    ZCodeQQBot.exe --service plugins --parent-pid <agent pid>
            （qq_app._run_service 的 plugins 分支进入本模块 main()）

职责：
  - 加载沙箱插件（importlib 直载 plugin.py、调 register(api)），钩子与
    路由在本进程登记（不走 qq_plugins——护栏禁止插件 import 它）；
  - 执行 agent 发来的请求（HOST_METHODS 八个），一个调度线程按到达顺序
    逐个执行——语义等同同进程模式的 _PLUGIN_LOCK；
  - 插件经 RemotePluginAPI 调宿主能力 → 反向请求（带插件名 "p"）发给
    agent，同步等应答（agent 侧先过权限检查再执行）；
  - import 护栏：除 qq_common 外禁止直接 import 宿主的 qq_* 模块。

stdin / stdout 是协议通道（一行一条 JSON，qq_plugin_proto）；sys.stdout
整个重绑到 stderr——插件的 print 绝不会写进协议通道，协议写入口只有
带锁的 _send()。只 import qq_plugin_proto 与标准库。
"""

import argparse
import importlib.util
import os
import queue
import re
import secrets
import sys
import threading
import time

import qq_plugin_proto as proto

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# 宿主等 agent 反向应答的上限（秒）。agent 侧对每个调用有自己的超时
# （tick 15 / route 55 等，超时会强杀宿主），这里设宽一档只是兜底：
# 不让一个无人应答的反向调用把调度线程永久挂死。
HOST_REVERSE_TIMEOUT = 120

# 插件名的合法性（照 qq_plugins._safe_name：防路径拼接，宿主侧再防一手）
_SAFE_NAME = re.compile(r"[a-z0-9_]{2,32}")

# 协议写入口（main() 里初始化；唯一的 stdout 写通道）
_PROTO_OUT = None
_SEND_LOCK = threading.Lock()


class SandboxRemoteError(Exception):
    """反向请求被 agent 拒绝 / 失败：.etype 错误类型、.msg 说明。"""

    def __init__(self, etype, msg):
        super().__init__("%s: %s" % (etype, msg))
        self.etype = etype
        self.msg = msg


class SandboxDenied(SandboxRemoteError, PermissionError):
    """权限没声明（e.t == "denied"）。同时是 PermissionError：沙箱里的
    插件 import 不到任何异常类名，只能靠内建异常类来接——插件写
    `except PermissionError` 在同进程（qq_plugins.PluginPermissionError
    就是 PermissionError 的子类）与沙箱里都接得住。"""


class _Noent(Exception):
    """内部：请求的方法 / 插件不存在（应答 e.t=noent）。"""


# ---------------- 协议写入口 ----------------

def _open_proto_out():
    """复制原始 stdout（fd 1）为无缓冲二进制流；拿不到 fd 时退回
    sys.stdout（text 模式写前编码）。返回 (stream, binary, duped)：
    duped=True 表示协议口是复制出来的 fd（调用方随后把 fd 1 改指
    stderr）；duped=False 表示协议口就是 fd 1 本身（不能动 fd 1）。"""
    try:
        return open(os.dup(1), "wb", buffering=0), True, True
    except (OSError, AttributeError, ValueError):
        buf = getattr(sys.stdout, "buffer", None)
        if buf is not None:
            return buf, True, False
        return sys.stdout, False, False


def _clip(text, limit):
    """兜底说明 / 日志文案的截断（尾部补省略号）。"""
    text = str(text)
    return text if len(text) <= limit else text[:limit] + "…"


def _send_raw(data):
    """把已编码好的一行写进协议通道（锁内）。返回是否写出。"""
    with _SEND_LOCK:
        pair = _PROTO_OUT
        if pair is None:
            return False
        stream, binary = pair
        try:
            stream.write(data if binary
                         else data.decode("utf-8"))
            stream.flush()
        except (OSError, ValueError):
            return False    # 通道断开：读线程会看到 EOF 并退出进程
    return True


def _send_fallback(obj, note):
    """原消息超过单行上限 / 内容不能序列化：按消息类型兜底，兜底消息
    自己都是小行（不可能再超限）。返回 False（原消息没有原样发出）。
      res → 改发一条小的 remote 错误应答，调用方不用干等；
      ntf → 丢弃原通知，打一行短的 host log（msg 截 120 字）；
      req → reverse_call 已预检、不该到这里：兜底不写原请求，打 log。"""
    k = obj.get("k")
    if k == "res":
        fb = proto.make_res_err(obj.get("id"), "remote", note)
    elif k == "ntf":
        fb = proto.make_ntf("log", {"p": "host", "msg": _clip(
            "PLUGIN_HOST_NTF_TOO_LARGE n=%s %s" % (obj.get("n", "?"), note),
            120)})
    else:
        fb = proto.make_ntf("log", {"p": "host", "msg": _clip(
            "PLUGIN_HOST_REQ_TOO_LARGE m=%s %s" % (obj.get("m", "?"), note),
            120)})
    try:
        return _send_raw(proto.enc(fb))
    except Exception:
        return False


def _send(obj):
    """协议通道唯一的写入口（带锁；enc 末尾自带换行）。返回 True＝原消息
    已发出。单行超过 LINE_MAX 或内容不能序列化时按消息类型兜底（S3b，
    与 agent 侧 _write 对称）：res 改发错误应答、ntf 丢弃并打 log、
    req 由 reverse_call 预检拦截。"""
    try:
        data = proto.enc(obj)
    except (TypeError, ValueError, RecursionError) as e:
        return _send_fallback(obj, "结果无法序列化: %s" % _clip(e, 200))
    if len(data) > proto.LINE_MAX:
        return _send_fallback(
            obj, "结果太大，无法回传（超过单行上限 %d 字节）" % proto.LINE_MAX)
    return _send_raw(data)


# ---------------- 父进程看护（照 qq_task_worker._watch_parent） ----------------

def _watch_parent(ppid):
    """父进程（agent）退出/被强杀时立即退出，避免宿主成为孤儿。
    用进程句柄 WaitForSingleObject 而不是轮询 PID：即时、且不存在 PID
    复用误判。非 Windows 或没传 --parent-pid 时不启用。"""
    if os.name != "nt" or not ppid:
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                    wintypes.DWORD]
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x00100000, False, int(ppid))  # SYNCHRONIZE
        if not h:
            os._exit(0)     # 父进程已经不在了
        try:
            k32.WaitForSingleObject(h, 0xFFFFFFFF)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return
    os._exit(0)


# ---------------- import 护栏 ----------------

class _GuardFinder:
    """sys.meta_path 最前面的护栏（必须排在 PyInstaller 冻结导入器之前，
    否则冻结包里的 qq_* 模块会先被 FrozenImporter 命中）：名字 qq_ 开头
    且不在 allow 里的模块（含 qq_xxx.sub）一律拒绝。"""

    def __init__(self, allow):
        self._allow = frozenset(allow)

    def find_spec(self, fullname, path=None, target=None):
        top = fullname.split(".", 1)[0]
        if top.startswith("qq_") and top not in self._allow:
            raise ImportError(
                "插件沙箱：不能直接依赖宿主内部模块 %s；请改用 "
                "register(api) 给的 api 接口" % fullname)
        return None     # 其余放行，交给后续 finder


def install_import_guard(allow=("qq_common",)):
    """把护栏插到 sys.meta_path 最前面（幂等：已装则先摘再插）。"""
    for existing in list(sys.meta_path):
        if isinstance(existing, _GuardFinder):
            sys.meta_path.remove(existing)
    sys.meta_path.insert(0, _GuardFinder(allow))


# ---------------- daemon 代理（tick 回调收到的参数） ----------------

class _DaemonProxy:
    """只暴露 DAEMON_ALLOW 白名单里的方法；调用即发反向请求（方法名前缀
    daemon.，带插件名 "p"），同步等 agent 应答。位置参数按方法签名映射成
    具名参数（与 DaemonClient 同名方法的形参一致）。"""

    _PARAMS = {
        "history":          ("chat_type", "chat_id", "limit"),
        "send":             ("chat_type", "chat_id", "texts"),
        "send_image":       ("chat_type", "chat_id", "file_path", "caption"),
        "send_voice":       ("chat_type", "chat_id", "file_path", "text"),
        "send_record":      ("chat_type", "chat_id", "file_path", "text"),
        "set_msg_reaction": ("message_id", "emoji_id", "on"),
        "get_voice_file":   ("message_id",),
        "set_qq_status":    ("kind",),
        "set_typing":       ("user_id", "on"),
        "group_names":      (),
    }

    def __init__(self, api):
        self._api = api

    def __getattr__(self, name):
        if name not in proto.DAEMON_ALLOW:
            raise AttributeError(
                "daemon 代理没有方法 %s（不在白名单 DAEMON_ALLOW 里）" % name)
        names = self._PARAMS[name]

        def _call(*args, **kw):
            a = dict(zip(names, args))
            a.update(kw)
            return self._api._rpc("daemon." + name, **a)
        return _call


# ---------------- 发给插件的注册句柄 ----------------

class RemotePluginAPI:
    """发给每个沙箱插件 register(api) 的注册句柄（宿主进程内）。
    注册类方法本地登记（不发 RPC）；动作类方法发反向请求给 agent（带
    插件名 "p"），同步等应答。签名与 qq_plugins.PluginAPI 的同名方法
    一致。不提供 _host 属性——插件拿不到宿主对象（访问即 AttributeError）。
    """

    sandboxed = True     # 插件用 getattr(api, "sandboxed", False) 判断自己在不在沙箱里

    def __init__(self, worker, name, pp=None):
        self._worker = worker
        self.name = name
        self._pp = pp     # 清单 permissions 解析结果（{"declared","enforced",…}）
        self._windows = {}

    def _rpc(self, method, **args):
        """动作类方法的公共路径：反向请求 → 同步等应答。ok=false 时抛
        SandboxRemoteError（.etype/.msg）。"""
        return self._worker.reverse_call(method, self.name, args)

    def _guard(self, method):
        """注册类方法的本地权限检查（注册在宿主进程完成、不经过 agent，
        所以沙箱里注册钩子的权限检查放在这里）。宿主查 REGISTER_PERMS 表，
        判定函数与 agent 侧共用（proto.perm_allowed）。"""
        if not proto.perm_allowed(self._pp, proto.REGISTER_PERMS.get(method)):
            raise SandboxDenied(
                "denied", "插件 %s 未声明权限 %s（manifest permissions），"
                          "禁止调用 api.%s()" % (self.name,
                                                 proto.REGISTER_PERMS.get(method),
                                                 method))

    # ---- 注册类（本地登记） ----

    def on_tick(self, fn):
        """注册 tick 回调：fn(daemon) 每轮定时器调（daemon 是白名单代理）。
        窗口制节拍请用 every(minutes, fn) 自行限频。"""
        self._guard("on_tick")
        self._worker.hooks.setdefault(self.name, {})["tick"] = fn

    def every(self, minutes, fn):
        """窗口节流的 tick：minutes 分钟最多跑一次。用法
        api.on_tick(api.every(180, my_round))。宿主重新加载后首拍立即执行，
        之后按窗口（语义同 qq_plugins.PluginAPI.every）。"""
        self._guard("every")
        state = {"last": 0.0}

        def _wrapped(daemon):
            now = time.time()
            if now - state["last"] < max(1, float(minutes)) * 60:
                return
            state["last"] = now
            try:
                fn(daemon)
            except Exception as e:
                self.log("EVERY_FAIL %r" % e)
        return _wrapped

    def inject_context(self, fn):
        """注册上下文注入：fn(ct, cid, sender_id=None, sender_name=None) -> str
        （旧式 fn(ct, cid) 两参签名也兼容）。返回空串＝本次不注入。"""
        self._guard("inject_context")
        self._worker.hooks.setdefault(self.name, {})["inject"] = fn

    def on_message(self, fn):
        """注册消息观察器：fn(msg) 收到即将处理的消息 dict。只读观察——
        不要在里面对该消息发回复；耗时拉取自行开线程。"""
        self._guard("on_message")
        self._worker.hooks.setdefault(self.name, {})["on_message"] = fn

    def on_observe(self, fn):
        """注册全量观察器：fn(msg) 收到每一条群/私聊消息（含未触发的）。
        msg 为精简 dict。只读，禁止回复。"""
        self._guard("on_observe")
        self._worker.hooks.setdefault(self.name, {})["observe"] = fn

    def route(self, method, fn):
        """注册自定义端点：agent 侧 /admin/plugin-call 会把
        {name, method, args} 转发到这里（JSON in/out）。"""
        self._guard("route")
        self._worker.routes.setdefault(self.name, {})[str(method)[:40]] = fn

    # ---- 动作类（反向请求；签名＝qq_plugins.PluginAPI 同名方法） ----

    def send(self, chat_type, chat_id, texts):
        """以机器人身份发文字消息。chat_type: "group"/"private"；
        texts: str 或 [str]。"""
        return self._rpc("send", chat_type=chat_type, chat_id=chat_id,
                         texts=texts)

    def send_image(self, chat_type, chat_id, file_path, caption=None):
        """以机器人身份发图片（路径校验在 agent 侧做）。"""
        return self._rpc("send_image", chat_type=chat_type, chat_id=chat_id,
                         file_path=file_path, caption=caption)

    def send_voice(self, chat_type, chat_id, file_path, text=""):
        """以机器人身份发语音（文件须在数据目录 cache/tts 之下）。"""
        return self._rpc("send_voice", chat_type=chat_type, chat_id=chat_id,
                         file_path=file_path, text=str(text or ""))

    def set_msg_reaction(self, message_id, emoji_id, on=True):
        """给一条消息打/撤表情回应。"""
        return self._rpc("set_msg_reaction", message_id=message_id,
                         emoji_id=emoji_id, on=on)

    def get_voice_file(self, message_id):
        """把一条消息里的语音转成 mp3，返回 {ok, path}。"""
        return self._rpc("get_voice_file", message_id=message_id)

    def set_qq_status(self, kind):
        """设置机器人 QQ 在线状态。"""
        return self._rpc("set_qq_status", kind=kind)

    def set_typing(self, user_id, on=True):
        """显示/取消「正在输入…」。"""
        return self._rpc("set_typing", user_id=user_id, on=on)

    def store(self, key, value):
        """插件私有存储：写插件名下的一个键（文件读写都在 agent 侧）。"""
        return self._rpc("store", key=key, value=value)

    def load(self, key, default=None):
        """读私有存储的一个键（不存在返回 default）。"""
        return self._rpc("load", key=key, default=default)

    def setting(self, key, default=None):
        """读插件设置（plugins_state.json 的值 → manifest 默认 → default）。"""
        return self._rpc("setting", key=key, default=default)

    def log(self, msg):
        """打一行运行日志（agent 侧加 PLUGIN[名] 前缀）。"""
        return self._rpc("log", msg=msg)

    def owner_qq(self):
        """主人 QQ 号（21.2 新增；隐含允许）。"""
        return self._rpc("owner_qq")

    def call_model(self, messages, route="plugin", budget_sec=None):
        """调用模型链（21.2 新增；需要权限 model.call）。"""
        return self._rpc("call_model", messages=messages, route=route,
                         budget_sec=budget_sec)

    def history(self, chat_type, chat_id, limit=30):
        """读会话历史（21.2 新增；需要权限 history.read）。"""
        return self._rpc("history", chat_type=chat_type, chat_id=chat_id,
                         limit=limit)

    def group_names(self):
        """群名表（21.2 新增；需要权限 history.read）。"""
        return self._rpc("group_names")

    def search_web(self, query):
        """联网搜索（21.2 新增；需要权限 network）。"""
        return self._rpc("search_web", query=query)

    def enabled_groups(self):
        """机器人启用的群号列表（str）；需要权限 history.read。"""
        return self._rpc("enabled_groups")

    def persona_info(self):
        """人设名单与当前人设名（P-2b 新增；需要权限 persona.read）。
        只回名字，不回人设卡内容。权限在 agent 侧反向执行器按 API_PERMS 强制
        （与其他动作类方法一致）。"""
        return self._rpc("persona_info")


# ---------------- 宿主进程主体 ----------------

class PluginWorker:
    """协议收发、插件登记与加载、请求调度（单线程顺序执行）。"""

    def __init__(self):
        self.queue = queue.Queue()
        self.apis = {}         # 名 → RemotePluginAPI（按加载顺序）
        self.modules = {}      # 名 → 插件模块（call 用）
        self.hooks = {}        # 名 → {"tick","inject","on_message","observe"}
        self.routes = {}       # 名 → {method: fn}
        self._order = []       # 加载顺序的插件名
        self._rev_lock = threading.Lock()
        # 反向请求 id：随机起点、本方向独立递增——每个新进程的编号段几乎
        # 不可能与旧进程重叠（旧会话迟到的应答即便写错管道也对不上号）
        self._rev_next = 1 + 2 * secrets.randbelow(1 << 30)
        self._rev_pending = {}  # id → {"ev": Event, "out": None}

    # ---- 反向请求（宿主 → agent，同步等应答） ----

    def reverse_call(self, method, plugin, args,
                     timeout=HOST_REVERSE_TIMEOUT):
        with self._rev_lock:
            rid = self._rev_next
            self._rev_next += 1
            entry = {"ev": threading.Event(), "out": None}
            self._rev_pending[rid] = entry
        req = proto.make_req(rid, method, args, plugin=plugin)
        try:
            data = proto.enc(req)
        except (TypeError, ValueError, RecursionError) as e:
            with self._rev_lock:
                self._rev_pending.pop(rid, None)
            raise SandboxRemoteError("proto", "参数无法序列化: %s" % e)
        if len(data) > proto.LINE_MAX:
            # 超大反向请求在本地拦下（从挂起表弹掉），不等 120 秒超时
            with self._rev_lock:
                self._rev_pending.pop(rid, None)
            raise SandboxRemoteError(
                "proto", "参数太大，无法发送（超过单行上限 %d 字节）"
                % proto.LINE_MAX)
        _send(req)
        if not entry["ev"].wait(timeout):
            with self._rev_lock:
                self._rev_pending.pop(rid, None)
            raise SandboxRemoteError(
                "timeout", "宿主等 agent 应答超时（%ds）：%s"
                % (int(timeout), method))
        out = entry["out"]
        if out is not None and out[0] == "ok":
            return out[1]
        if out is not None:
            if out[1] == "denied":
                # 权限没声明：抛 SandboxDenied（同时是 PermissionError），
                # 插件写 except PermissionError 在两种模式下都接得住
                raise SandboxDenied(out[1], out[2])
            raise SandboxRemoteError(out[1], out[2])
        raise SandboxRemoteError("down", "agent 应答丢失：%s" % method)

    def _rev_settle(self, obj):
        rid = obj.get("id")
        with self._rev_lock:
            entry = self._rev_pending.pop(rid, None)
        if entry is None:
            return      # 旧会话/超时后的迟到应答：作废
        if obj.get("ok") is True:
            entry["out"] = ("ok", obj.get("r"))
        else:
            e = obj.get("e") or {}
            entry["out"] = ("err", e.get("t", "remote"), e.get("m", ""))
        entry["ev"].set()

    # ---- 读线程（stdin → 调度队列；EOF 即退出进程） ----

    def read_loop(self):
        reader = proto.LineReader()
        stream = getattr(sys.stdin, "buffer", None) if sys.stdin else None
        if stream is None:
            time.sleep(0.2)
            os._exit(0)     # 没有 stdin＝没有协议通道，直接退
        while True:
            try:
                chunk = stream.read1(65536)
            except (OSError, ValueError, AttributeError):
                chunk = b""
            if not chunk:
                break       # EOF：agent 没了/关了通道 → 退出进程
            for line in reader.feed(chunk):
                try:
                    obj = proto.dec(line)
                except proto.ProtoError as e:
                    self._ntf_log("host", "协议错误，宿主退出：%s" % e)
                    os._exit(1)     # 协议坏＝通道不可信，视同宿主故障
                k = obj.get("k")
                if k == "req":
                    self.queue.put(obj)
                elif k == "res":
                    self._rev_settle(obj)
                # ntf：agent→宿主的通知（本版无），忽略
        os._exit(0)

    # ---- 调度线程（按到达顺序逐个执行；绝不并发） ----

    def sched_loop(self):
        while True:
            obj = self.queue.get()
            if obj is None:
                continue
            try:
                self._handle(obj)
            except Exception as e:      # 兜底：调度线程绝不死
                try:
                    eo = proto.remote_error(e)
                    self._ntf_log("host", "调度兜底异常：%s" % eo["m"])
                    _send(proto.make_res_err(obj.get("id"), eo["t"], eo["m"]))
                except Exception as e2:
                    # 兜底里再抛（异常说明取不出来等）：打一行后继续循环，
                    # 调度线程绝不能悄悄死掉
                    try:
                        self._ntf_log("host", "调度兜底二次异常 %r" % e2)
                    except Exception:
                        pass

    def _handle(self, obj):
        rid = obj.get("id")
        m = obj.get("m", "")
        a = obj.get("a") or {}
        try:
            r = self._dispatch(m, a)
        except _Noent as e:
            _send(proto.make_res_err(rid, "noent", str(e)))
            return
        except Exception as e:
            eo = proto.remote_error(e)      # 处理器异常 → ok:false remote
            _send(proto.make_res_err(rid, eo["t"], eo["m"]))
            return
        _send(proto.make_res_ok(rid, r))

    def _dispatch(self, m, a):
        if m == "ping":
            return {"pid": os.getpid(), "ready": True,
                    "loaded": list(self._order)}
        if m == "load":
            return self._load_plugins(a.get("names") or [],
                                      a.get("builtin_dir"), a.get("user_dir"),
                                      a.get("perms"))
        if m == "tick":
            return self._run_ticks(a.get("only"))
        if m == "inject":
            return self._run_inject(a.get("ct"), a.get("cid"),
                                    a.get("sender_id"), a.get("sender_name"))
        if m == "on_message":
            return self._run_broadcast("on_message", a.get("msg"),
                                       "onmsg_fail")
        if m == "observe":
            return self._run_broadcast("observe", a.get("msg"), "observe_fail")
        if m == "route":
            return self._run_route(a.get("name"), a.get("method"),
                                   a.get("args"))
        if m == "call":
            return self._run_call(a.get("name"), a.get("fn"), a.get("args"))
        raise _Noent("未知方法 %s" % m)

    # ---- 通知出口 ----

    def _ntf(self, n, a):
        _send(proto.make_ntf(n, a))

    def _ntf_log(self, p, msg):
        """宿主自己要打的日志一律走这条（p＝插件名或 "host"）。"""
        self._ntf("log", {"p": str(p), "msg": str(msg)})

    # ---- 插件加载（自己实现，不走 qq_plugins） ----

    def _load_plugins(self, names, builtin_dir, user_dir, perms=None):
        """load 请求：先清空全部钩子与路由表，再按 names 顺序加载；每个
        名字先找 user_dir/<name>/ 再找 builtin_dir/<name>/（user 优先）。
        perms＝插件名 → permissions 解析结果（注册类方法的权限检查按它查，
        proto.REGISTER_PERMS）。没有 plugin.py 的算加载成功（纯声明型）；
        单个异常（含护栏的 ImportError、注册期权限拒绝）只记这一个插件
        失败并发 load_fail 通知。结果里每个加载成功的插件带 hooks / routes
        两项（它登记的钩子种类与 route 方法名；agent 侧据此回答
        「某插件有没有某钩子 / 某路由」）。"""
        self.apis = {}
        self.modules = {}
        self.hooks = {}
        self.routes = {}
        self._order = []
        results = {}
        for name in names:
            ok, err, hooks, rts = self._load_one(
                name, builtin_dir, user_dir,
                (perms or {}).get(name))
            results[str(name)] = {"ok": ok, "error": err,
                                  "hooks": hooks, "routes": rts}
        observers = sum(1 for h in self.hooks.values() if h.get("observe"))
        return {"results": results, "observers": observers}

    def _load_one(self, name, builtin_dir, user_dir, pp=None):
        if not isinstance(name, str) or not _SAFE_NAME.fullmatch(name):
            msg = "插件名不合法：%r（须匹配 [a-z0-9_]{2,32}）" % (name,)
            self._ntf_log("host", "PLUGIN_LOAD_FAIL %s" % msg)
            return False, msg, [], []
        pdir = None
        for base in (user_dir, builtin_dir):        # user 优先
            if base and os.path.isdir(os.path.join(str(base), name)):
                pdir = os.path.join(str(base), name)
                break
        if pdir is None:
            msg = "找不到插件目录 %s（user=%s builtin=%s）" % (
                name, user_dir, builtin_dir)
            self._ntf("load_fail", {"p": name, "msg": msg})
            return False, msg, [], []
        api = RemotePluginAPI(self, name, pp)
        pyp = os.path.join(pdir, "plugin.py")
        if not os.path.isfile(pyp):
            self.apis[name] = api               # 纯声明型：登记即可
            self._order.append(name)
            return True, None, [], []
        mod_name = "qqplugin_%s" % name
        try:
            spec = importlib.util.spec_from_file_location(mod_name, pyp)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)
            reg = getattr(mod, "register", None)
            if callable(reg):
                reg(api)
            self.modules[name] = mod
            self.apis[name] = api
            self._order.append(name)
            h = self.hooks.get(name, {})
            hooks = [k for k in ("tick", "inject", "on_message", "observe")
                     if h.get(k)]
            return True, None, hooks, list(self.routes.get(name, {}))
        except Exception as e:
            err = "%s: %s" % (type(e).__name__, e)
            # 半注册状态的钩子一并清掉，别留下半死的插件
            self.modules.pop(name, None)
            self.apis.pop(name, None)
            self.hooks.pop(name, None)
            self.routes.pop(name, None)
            sys.modules.pop(mod_name, None)
            self._ntf("load_fail", {"p": name, "msg": err})
            return False, err, [], []

    # ---- 各方法的执行体 ----

    def _run_ticks(self, only):
        """按加载顺序跑 tick 回调（参数＝daemon 白名单代理）；单个回调
        抛异常只记 tick_fail 通知，继续跑其余。"""
        for name in list(self._order):
            if only and name != only:
                continue
            fn = self.hooks.get(name, {}).get("tick")
            if not fn:
                continue
            try:
                fn(_DaemonProxy(self.apis[name]))
            except Exception as e:
                self._ntf("tick_fail", {"p": name,
                                        "msg": "%s: %s" % (type(e).__name__, e)})
        return {}

    def _run_inject(self, ct, cid, sender_id=None, sender_name=None):
        """汇总注入块：{名: 文本}（空串不列）。旧式两参注入函数按
        (ct, cid) 兜底调用（兼容）；单个插件异常记 inject_fail 后跳过。"""
        texts = {}
        for name in list(self._order):
            fn = self.hooks.get(name, {}).get("inject")
            if not fn:
                continue
            try:
                try:
                    s = str(fn(ct, cid, sender_id=sender_id,
                               sender_name=sender_name) or "")
                except TypeError:
                    s = str(fn(ct, cid) or "")
                if s.strip():
                    texts[name] = s.strip()
            except Exception as e:
                self._ntf("inject_fail", {"p": name,
                                          "msg": "%s: %s" % (type(e).__name__, e)})
        return {"texts": texts}

    def _run_broadcast(self, hook_name, msg, fail_ntf):
        """on_message / observe 的共同路径：逐个调，异常记通知后继续。"""
        for name in list(self._order):
            fn = self.hooks.get(name, {}).get(hook_name)
            if not fn:
                continue
            try:
                fn(msg)
            except Exception as e:
                self._ntf(fail_ntf, {"p": name,
                                     "msg": "%s: %s" % (type(e).__name__, e)})
        return {}

    def _run_route(self, name, method, args):
        fn = self.routes.get(name, {}).get(str(method or "")[:40])
        if fn is None:
            raise _Noent("插件 %s 没有登记 route %s" % (name, method))
        return fn(args if isinstance(args, dict) else {})

    def _run_call(self, name, fn_name, args):
        mod = self.modules.get(name)
        if mod is None:
            raise _Noent("插件 %s 未加载（没有可调用的模块函数）" % name)
        fn = getattr(mod, str(fn_name or ""), None)
        if fn is None or not callable(fn):
            raise _Noent("插件 %s 模块里没有函数 %s" % (name, fn_name))
        if isinstance(args, dict):
            return fn(**args)
        if isinstance(args, (list, tuple)):
            return fn(*args)
        return fn()


def main():
    ap = argparse.ArgumentParser(description="插件宿主进程（插件沙箱）")
    ap.add_argument("--parent-pid", type=int, default=0,
                    help="父进程 PID；父进程退出时本进程自动退出（防孤儿）")
    args = ap.parse_args()
    global _PROTO_OUT
    # 先取协议写入口（复制 fd 1）；复制成功就把 fd 1 本身改指 stderr，
    # 再把 sys.stdout 整个重绑到 stderr：插件的 print、sys.__stdout__
    # 与任何 C 层直写 fd 1 的输出都只进 stderr，协议通道里只有 _send
    # 写的 JSON 行——否则插件一行垃圾就能触发崩溃重启，蓄意还能伪造
    # 反向请求。回退分支（协议口就是 fd 1 本身）不能动 fd 1。
    stream, binary, duped = _open_proto_out()
    _PROTO_OUT = (stream, binary)
    if duped:
        try:
            os.dup2(2, 1)
        except OSError:
            try:
                fd = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(fd, 1)
                finally:
                    os.close(fd)
            except OSError as e:
                print("PLUGIN_HOST_FD1_REDIRECT_FAIL %r" % e,
                      file=sys.stderr, flush=True)
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream and hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    sys.stdout = sys.stderr
    if args.parent_pid:
        threading.Thread(target=_watch_parent, args=(args.parent_pid,),
                         daemon=True).start()
    install_import_guard(allow=("qq_common",))
    w = PluginWorker()
    threading.Thread(target=w.sched_loop, daemon=True).start()
    w.read_loop()       # 主线程当读线程；EOF → read_loop 里 os._exit
    os._exit(0)


if __name__ == "__main__":
    main()
