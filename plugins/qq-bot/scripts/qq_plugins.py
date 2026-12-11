#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_plugins.py — 插件宿主（插件化第一阶段）

插件形态：
  <目录>/<插件名>/
    manifest.json  必需：{"name","title","description","default_enabled",
                          "settings":[{"key","type":"toggle|number|text",
                                       "label","default","min","max"}]}
    plugin.py      可选：def register(api): 在里面用 api 注册钩子

目录两处（同名时用户级覆盖内置）：
  内置：<scripts>/plugins/   （随应用发布，用户级目录可覆盖其启停）
  用户：<DATA_DIR>/plugins/  （用户自装；内置/用户插件都可停用）

钩子（v1 最小集，后续按需扩展）：
  api.on_tick(fn)            fn(daemon) —— 主循环每轮调用（窗口制节拍请自行限频）
  api.inject_context(fn)     fn(chat_type, chat_id) -> str —— 返回注入聊天的感知块（空串=零成本）

启停与设置持久化：<DATA_DIR>/plugins_state.json：
  {"enabled": {"<名>": bool}, "settings": {"<名>": {key: value}}}
安全约定：插件与宿主同进程同权限——只加载本机数据目录与应用内置的插件，
不提供任何远程加载；新钩子务必保持"禁用即零成本"。
"""

import importlib.util
import json
import os
import pathlib
import queue
import sys
import threading
import time

# 沙箱接线（WP-16 D2）：协议表与 agent 侧沙箱管理器。两者只依赖标准库与
# qq_plugin_proto，不引入任何宿主 qq_* 模块，UI 进程 import 本模块同样安全。
import qq_plugin_proto
import qq_plugin_sandbox

DATA_DIR = os.environ.get("QQBOT_DATA_DIR") or os.path.join(
    os.path.expanduser("~"), ".zcode-qq-bot")
STATE_PATH = os.path.join(DATA_DIR, "plugins_state.json")
BUILTIN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugins")
USER_DIR = os.path.join(DATA_DIR, "plugins")
# 市场安装「预览 → 确认 → 再装」两步制的落包目录：预览时把下载到的 zip 落这里
# （带 sha256 边车记录），用户确认后安装的就是这份字节；过期的预览包自动清理
INCOMING_DIR = os.path.join(DATA_DIR, "plugins_incoming")
_INCOMING_TTL = 6 * 3600


class PluginPermissionError(PermissionError):
    """插件调用了清单里未声明的受强制接口。"""


# ---------------- 权限词表（固定；新方法必须先归类再发布） ----------------
# 受强制的八种：没声明就调用 → PluginPermissionError（接口层拦截）。
# 仅告知的五种：接口层无法拦（插件可自己 import 宿主模块/联网/读写文件），
#   装前在弹窗里单列提示「未经强制」。隐含允许：log/store/load/setting 不用声明。
PERM_TABLE = {
    "message.send":   {"methods": ("send", "send_image", "send_voice"),
                       "desc": "以机器人的身份发消息、图片、语音", "enforced": True},
    "message.react":  {"methods": ("set_msg_reaction",),
                       "desc": "给消息贴表情回应", "enforced": True},
    "presence.set":   {"methods": ("set_typing", "set_qq_status"),
                       "desc": "改机器人的在线状态、「正在输入」", "enforced": True},
    "voice.read":     {"methods": ("get_voice_file",),
                       "desc": "取出聊天里的语音文件", "enforced": True},
    "hooks.tick":     {"methods": ("on_tick", "every"),
                       "desc": "在后台定时运行", "enforced": True},
    "hooks.message":  {"methods": ("on_message", "on_observe"),
                       "desc": "读取聊天消息（含没人 @ 机器人的消息）", "enforced": True},
    "context.inject": {"methods": ("inject_context",),
                       "desc": "往机器人的提示词里加内容", "enforced": True},
    "http.route":     {"methods": ("route",),
                       "desc": "在管理台里提供自己的页面和接口", "enforced": True},
    "persona.read":   {"methods": ("persona_info",),
                       "desc": "读取机器人的人设名单与当前人设名", "enforced": True},
    "network":        {"methods": (), "desc": "自己联网（如调用第三方服务）",
                       "enforced": False},
    "system.read":    {"methods": (), "desc": "读取系统信息（如电脑状态）",
                       "enforced": False},
    "model.call":     {"methods": (), "desc": "直接调用模型", "enforced": False},
    "history.read":   {"methods": (), "desc": "读取聊天记录", "enforced": False},
    "files.write":    {"methods": (), "desc": "写数据目录里的文件", "enforced": False},
}
IMPLIED_METHODS = ("log", "store", "load", "setting")   # 只碰插件自己的存储与设置
_METHOD_PERM = {m: pid for pid, e in PERM_TABLE.items() if e["enforced"]
                for m in e["methods"]}
# 新方法（WP-16 D2 六个＋P-2b 的 persona_info；表与 qq_plugin_proto.API_PERMS
# 一致）：同进程下也要声明才能用（清单完全没写 permissions 的旧插件照旧全
# 放行——_guard 只在 declared=True 时查表）。owner_qq 是 None＝隐含允许
# （_guard 不拦它，方法体也不调 _guard）。persona_info 同时在 PERM_TABLE 的
# persona.read 方法组里，两处映射同值，update 是幂等的。
_EXTRA_METHOD_PERM = {"owner_qq": None, "call_model": "model.call",
                      "history": "history.read", "group_names": "history.read",
                      "search_web": "network",
                      "enabled_groups": "history.read",
                      "persona_info": "persona.read"}
# update 时滤掉 None：owner_qq 隐含允许、没有 _guard 调用点，让它进
# _METHOD_PERM 会让「_guard 调用点与映射一致且全部受强制」的既有静态检查
# （_smoke_market_perms B0，本单不可改）失真。
_METHOD_PERM.update({k: v for k, v in _EXTRA_METHOD_PERM.items()
                     if v is not None})
_PERM_DENY_LOGGED = set()   # {(插件名, 方法名)}：同一插件同一方法只打一行 DENY 日志


# ---- 受强制动作类方法的共同实现（同进程 PluginAPI 与沙箱反向执行器共用；
#      第一参数是 daemon。函数体从 PluginAPI 原方法原样搬，行为一字不变） ----

def _api_send(daemon, chat_type, chat_id, texts):
    if daemon is None:
        raise RuntimeError("发送通道未就绪（agent 尚未连接 daemon）")
    if chat_type not in ("group", "private"):
        raise ValueError("chat_type 必须是 group/private")
    if not isinstance(texts, list):
        texts = [texts]
    # 2026-11-12 修复：这里曾是 daemon.send_texts（服务端 Daemon 类的
    # 方法名），而 _host.daemon 是 agent 侧 DaemonClient（HTTP 客户端，
    # 方法名 send）——插件 api.send 自 0.4.0 起从未工作过（bili_sub
    # 实测 AttributeError 暴露）。两种方法名都试，老宿主兼容。
    fn = getattr(daemon, "send", None) or getattr(daemon, "send_texts")
    return fn(chat_type, str(chat_id), texts)


def _api_send_image(daemon, chat_type, chat_id, file_path, caption=None):
    if daemon is None:
        raise RuntimeError("发送通道未就绪")
    if chat_type not in ("group", "private"):
        raise ValueError("chat_type 必须是 group/private")
    return daemon.send_image(chat_type, str(chat_id), file_path, caption=caption)


def _api_send_voice(daemon, chat_type, chat_id, file_path, text=""):
    if daemon is None:
        raise RuntimeError("发送通道未就绪")
    if chat_type not in ("group", "private"):
        raise ValueError("chat_type 必须是 group/private")
    return daemon.send_record(chat_type, str(chat_id), file_path,
                              text=str(text or ""))


def _api_set_msg_reaction(daemon, message_id, emoji_id, on=True):
    fn = getattr(daemon, "set_msg_reaction", None) if daemon else None
    if fn is None:
        return {"ok": False, "error": "需要 0.5.14 及以上版本的应用"}
    ok, detail = fn(str(message_id or ""), str(emoji_id or ""), bool(on))
    return {"ok": bool(ok), "detail": detail}


def _api_get_voice_file(daemon, message_id):
    fn = getattr(daemon, "get_voice_file", None) if daemon else None
    if fn is None:
        return {"ok": False, "error": "需要 0.5.14 及以上版本的应用"}
    return fn(str(message_id or ""))


def _api_set_qq_status(daemon, kind):
    fn = getattr(daemon, "set_qq_status", None) if daemon else None
    if fn is None:
        return {"ok": False, "error": "需要 0.5.11 及以上版本的应用"}
    r = fn(str(kind))
    return {"ok": bool(r.get("ok")), "error": str(r.get("detail") or "")[:120]}


def _api_set_typing(daemon, user_id, on=True):
    fn = getattr(daemon, "set_typing", None) if daemon else None
    if fn is None:
        return {"ok": False, "error": "需要 0.5.11 及以上版本的应用"}
    r = fn(str(user_id), bool(on))
    return {"ok": bool(r.get("ok")), "error": str(r.get("detail") or "")[:120]}


def parse_permissions(manifest):
    """解析 manifest 的 permissions 字段（字符串列表）。
    返回 {"declared", "enforced", "advisory", "unknown", "invalid"}：
    - 字段缺失 → declared=False、全空（旧插件向后兼容：全部放行）；
    - 字段不是字符串列表 → invalid=True、全空（安装/更新拒绝；加载时警告并忽略）；
    - 词表以外的 ID 进 unknown（安装/更新拒绝；加载时警告、忽略未知、已知照常强制——
      不因一个拼写错误把插件变成全权）。enforced/advisory 保持声明序并去重。"""
    raw = manifest.get("permissions") if isinstance(manifest, dict) else None
    empty = {"declared": False, "enforced": (), "advisory": (), "unknown": (),
             "invalid": False}
    if raw is None:
        return empty
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        return {"declared": True, "enforced": (), "advisory": (), "unknown": (),
                "invalid": True}
    enforced, advisory, unknown = [], [], []
    for item in raw:
        pid = str(item).strip()
        e = PERM_TABLE.get(pid)
        if e is None:
            if pid not in unknown:
                unknown.append(pid)
        elif e["enforced"]:
            if pid not in enforced:
                enforced.append(pid)
        else:
            if pid not in advisory:
                advisory.append(pid)
    return {"declared": True, "enforced": tuple(enforced),
            "advisory": tuple(advisory), "unknown": tuple(unknown),
            "invalid": False}


def _perm_desc(pid):
    return str(PERM_TABLE.get(pid, {}).get("desc") or pid)


class PluginAPI:
    """发给每个插件 register(api) 的注册句柄。"""

    sandboxed = False    # 插件用 getattr(api, "sandboxed", False) 判断自己在不在沙箱里

    def __init__(self, host, name, perms=None):
        self._host = host
        self.name = name
        self._perms = perms or None   # parse_permissions 的结果；None=旧调用形态全放行
        self._windows = {}

    def _guard(self, method):
        """按清单声明拦受强制接口：声明了才放行。隐含允许（log/store/load/
        setting）与清单没声明 permissions 的插件（向后兼容）一律放行。
        advisory 也算「声明了」：model.call / history.read / network 这三个
        新强制 ID 在 PERM_TABLE 里是仅告知（parse 后落 advisory），同进程
        与沙箱（qq_plugin_proto.perm_allowed）都用「声明了就用得了」判——
        13 个旧方法的 pid 全在 enforced 类，advisory 与 enforced 不相交，
        此项对它们没有影响。"""
        pp = self._perms
        if not isinstance(pp, dict) or not pp.get("declared"):
            return
        pid = _METHOD_PERM.get(method)
        if pid is None or pid in pp.get("enforced", ()) \
                or pid in (pp.get("advisory") or ()):
            return
        if (self.name, method) not in _PERM_DENY_LOGGED:
            _PERM_DENY_LOGGED.add((self.name, method))
            self._host.log("PLUGIN_PERM_DENY name=%s method=%s perm=%s"
                           % (self.name, method, pid))
        raise PluginPermissionError(
            "插件 %s 未声明权限 %s（manifest permissions），禁止调用 api.%s()"
            % (self.name, pid, method))

    def route(self, method, fn):
        """注册自定义端点：插件的 page.js 可 POST /api/plugins/call
        {name, method, args} 调到这里（经 UI → agent 转发，JSON in/out）。
        第三方插件的完整能力闭环：数据/接口全在插件包里，不依赖宿主改版。"""
        self._guard("route")
        self._host.routes.setdefault(self.name, {})[str(method)[:40]] = fn

    def store(self, key, value):
        """插件私有存储：写 DATA_DIR/plugins_data/<name>.json 的一个键。
        与设置面板的 setting 无关——存业务数据（榜单/缓存/状态机）。"""
        self._host.data_store(self.name, key, value)

    def load(self, key, default=None):
        """读私有存储的一个键（不存在返回 default）。"""
        return self._host.data_load(self.name, key, default)

    def send(self, chat_type, chat_id, texts):
        """以机器人身份发文字消息（走 daemon 发送队列：限流+打字延迟+防重复）。
        chat_type: "group"/"private"；texts: str 或 [str]。"""
        self._guard("send")
        return _api_send(self._host.daemon, chat_type, chat_id, texts)

    def send_image(self, chat_type, chat_id, file_path, caption=None):
        """以机器人身份发图片（文件须在数据目录约定子目录：cache/images、
        images、stickers）。"""
        self._guard("send_image")
        return _api_send_image(self._host.daemon, chat_type, chat_id,
                               file_path, caption=caption)

    def send_voice(self, chat_type, chat_id, file_path, text=""):
        """以机器人身份发语音（文件须在数据目录 cache/tts 之下）。
        text = 这条语音说的话（可选，写进会话历史，模型才知道自己说了什么）。"""
        self._guard("send_voice")
        return _api_send_voice(self._host.daemon, chat_type, chat_id,
                               file_path, text=text)

    def set_msg_reaction(self, message_id, emoji_id, on=True):
        """给一条消息打/撤表情回应（0.5.14+ 宿主）。
        message_id=OneBot 消息 id；emoji_id=QQ 系统表情编号字符串
        （129=赞 4=得意 2=可爱 5=流泪 8=睡 63=吃瓜 74=狗头…）。"""
        self._guard("set_msg_reaction")
        return _api_set_msg_reaction(self._host.daemon, message_id,
                                     emoji_id, on=on)

    def get_voice_file(self, message_id):
        """把一条消息里的语音转成 mp3 落到数据目录，返回 {ok, path}。
        需要 0.5.14+ 宿主（旧版返回可读错误）。翻唱/语音理解类插件的数据入口。
        转码由 NapCat 完成，插件无需自己解 silk/amr。"""
        self._guard("get_voice_file")
        return _api_get_voice_file(self._host.daemon, message_id)

    def set_qq_status(self, kind):
        """设置机器人 QQ 在线状态（0.5.11+ 宿主）。
        kind：online 在线 / away 离开 / busy 忙碌 / dnd 请勿打扰 / qme Q我吧 /
        invisible 隐身；扩展状态 sleep 睡觉中 / study 学习中 / work 搬砖中 /
        fish 摸鱼中 / song 听歌中 / drama 追剧中 / stayup 熬夜中 / emo emo中 /
        love 恋爱中 / boring 无聊中 / energy 元气满满 / lucky 好运锦鲤。"""
        self._guard("set_qq_status")
        return _api_set_qq_status(self._host.daemon, kind)

    def set_typing(self, user_id, on=True):
        """在对方（私聊）聊天栏显示/取消「正在输入…」（0.5.11+ 宿主）。"""
        self._guard("set_typing")
        return _api_set_typing(self._host.daemon, user_id, on=on)

    def on_tick(self, fn):
        self._guard("on_tick")
        self._host.hooks.setdefault(self.name, {})["tick"] = fn

    def inject_context(self, fn):
        self._guard("inject_context")
        self._host.hooks.setdefault(self.name, {})["inject"] = fn

    def on_message(self, fn):
        """注册消息观察器：fn(msg) 收到即将处理的消息 dict
        （chat_type/chat_id/sender_id/sender_name/text 等字段）。
        只读观察——不要在里面对该消息发回复；耗时拉取自行开线程。"""
        self._guard("on_message")
        self._host.hooks.setdefault(self.name, {})["on_message"] = fn

    def on_observe(self, fn):
        """注册全量观察器：fn(msg) 收到**每一条**群/私聊消息（含未触发、
        非白名单群的）——旁观类插件（如语气风格学习）的数据源。
        msg 为精简 dict（seq/ts/chat_type/chat_id/chat_name/sender_id/
        sender_name/text≤120 字/triggered）。只读，禁止回复。"""
        self._guard("on_observe")
        self._host.hooks.setdefault(self.name, {})["observe"] = fn

    def setting(self, key, default=None):
        return self._host.setting(self.name, key, default)

    def log(self, msg):
        self._host.log("PLUGIN[%s] %s" % (self.name, msg))

    def every(self, minutes, fn):
        """窗口节流的 tick：minutes 分钟最多跑一次（挂到宿主的统一节拍上）。
        用法：api.every(180, my_round) —— my_round(daemon) 每 3 小时至多执行一次。
        agent 重启后首个 tick 立即执行一次（冷启动即跑），之后按窗口。"""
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

    # ---- 21.2 新增的六个方法（同进程形态；签名与宿主 RemotePluginAPI 逐个
    #      一致，实现走宿主能力 cap_*。沙箱里的同名方法发反向请求，由 agent
    #      侧执行器调同一批 cap_*） ----

    def owner_qq(self):
        """主人 QQ 号（21.2 新增；隐含允许——不必声明，_guard 不拦它）。"""
        return self._host.cap_owner_qq()

    def call_model(self, messages, route="plugin", budget_sec=None):
        """调用模型链（21.2 新增；需要权限 model.call）。"""
        self._guard("call_model")
        return self._host.cap_call_model(messages, route=route,
                                         budget_sec=budget_sec)

    def history(self, chat_type, chat_id, limit=30):
        """读会话历史（21.2 新增；需要权限 history.read）。"""
        self._guard("history")
        return self._host.cap_history(chat_type, chat_id, limit=limit)

    def group_names(self):
        """群名表（21.2 新增；需要权限 history.read）。"""
        self._guard("group_names")
        return self._host.cap_group_names()

    def search_web(self, query):
        """联网搜索（21.2 新增；需要权限 network）。"""
        self._guard("search_web")
        return self._host.cap_search_web(query)

    def enabled_groups(self):
        """机器人启用的群号列表（str）；需要权限 history.read。"""
        self._guard("enabled_groups")
        return self._host.cap_enabled_groups()

    def persona_info(self):
        """人设名单与当前人设名（P-2b 新增；需要权限 persona.read）。
        只回名字，不回人设卡内容。"""
        self._guard("persona_info")
        return self._host.cap_persona_info()


_ACTIVE_HOST = None   # agent 进程里最近一次 load_all 的宿主（plugin-call 端点用）


def _sandbox_enabled():
    """插件进程隔离总开关（WP-16）：读 app_config 的
    "plugin_sandbox_enabled"；缺键或读失败都当开（默认形态）。"""
    try:
        import qq_common as C
        return bool(C.load_app_config().get("plugin_sandbox_enabled", True))
    except Exception:
        return True


class PluginHost:
    # call_model 单次预算的协议上界（秒）。这是协议时限，不是产品限额：
    # 宿主等反向应答的上限是 120 秒（qq_plugin_host.HOST_REVERSE_TIMEOUT），
    # agent 侧的处理器必须在这之前结束，否则占着小池线程白跑。
    _CAP_MODEL_BUDGET_MAX = 110

    def __init__(self, log_fn=None):
        self.hooks = {}          # name -> {"tick": fn, "inject": fn}
        self.routes = {}         # name -> {method: fn}  插件自定义端点
        self.manifests = {}      # name -> manifest dict
        self.daemon = None       # agent 连接的 DaemonClient（api.send 走它）
        self._log_fn = log_fn or (lambda m: print(m, flush=True))
        self._state_mtime = 0.0
        self._state_cache = {}
        self._loaded_names = set()
        # ---- 以下为 WP-16 D2 新增（只给沙箱接线的新代码用） ----
        # agent 注入的宿主能力回调（同进程新方法与沙箱反向执行器共用）
        self.caps = {"model": None, "search": None, "owner_qq": None,
                     "groups": None}
        self.sandbox = None      # 惰性创建的 PluginSandbox
        # 进程内开关（评测 / 工具进程用，agent 不动它）：置 True 后 load_all 一律
        # 同进程加载、不拉宿主——沙箱那一拨的加载是异步的（只交名单就返回、宿主
        # 在后台起），短命进程里既拿不到确定的加载时机，又会留下一个握着隔离
        # 目录里日志文件的宿主子进程（评测跑完自删会失败）
        self.process_only = False
        self._pp = {}            # 插件名 → parse_permissions 结果（两拨都记）
        self._sb_list = []       # 最近一次分拨到沙箱的名单 [{"name","pp"}]
        self._sb_hooks = {}      # 名 → {"tick","inject","on_message","observe"} 子集
        self._sb_routes = {}     # 名 → 已登记的 route 方法名集合
        self._sb_observers = 0
        self._sb_loaded = set()  # 最近一次沙箱加载的成败名单
        self._sb_failed = {}
        self._sb_q = queue.Queue(maxsize=1)   # 交给工作线程的最新名单 (提交代次, 名单)
        self._sb_thread = None   # 常驻工作线程（第一次有沙箱插件时才起；daemon）
        self._sb_idle = threading.Event()     # 工作线程空下来时置位
        self._sb_submit_lock = threading.Lock()   # 串行化「清队列＋放名单」（只放最新一份）
        self._sb_seq = 0        # 提交代次：每提交一份名单加一（_sb_idle 按它核对）
        self._sb_skip_last = {}     # PLUGIN_SANDBOX_SKIP 的上次打点（按方法，60 秒内不重复）

    # ---- 插件私有存储（plugins_data/<name>.json；agent 进程读写） ----
    _DATA_LOCK = threading.RLock()

    @staticmethod
    def _data_path(name):
        import qq_common as C
        d = pathlib.Path(C.DATA_DIR) / "plugins_data"
        d.mkdir(parents=True, exist_ok=True)
        # 净化（不是校验！_safe_name 是布尔校验器，曾被误用成文件名
        # → 所有插件数据全写进 True.json，hot_brief/style_learn 混写）
        import re as _re
        safe = _re.sub(r"[^A-Za-z0-9_-]", "_", str(name or "").strip())[:40]
        return d / ("%s.json" % (safe or "unknown"))

    def data_store(self, name, key, value):
        with PluginHost._DATA_LOCK:
            p = self._data_path(name)
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                d = {}
            d[str(key)[:64]] = value
            p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    def data_load(self, name, key, default=None):
        with PluginHost._DATA_LOCK:
            try:
                d = json.loads(self._data_path(name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return default
            return d.get(str(key)[:64], default)

    def log(self, msg):
        try:
            self._log_fn(msg)
        except Exception:
            pass

    # ---- 宿主能力（caps 里的回调由 agent 注入；同进程新方法与沙箱反向
    #      执行器都调它们。caps 对应项是 None → RuntimeError） ----

    def cap_owner_qq(self):
        """主人 QQ 号（str）。"""
        fn = self.caps.get("owner_qq")
        if fn is None:
            raise RuntimeError("宿主未提供 owner_qq 能力")
        return str(fn() or "")

    def cap_call_model(self, messages, route="plugin", budget_sec=None):
        """调用模型链，返回回复文本（str）。route 只接受 "plugin"——按用途
        选模型是用户的路由设置，插件不能借这里换别的用途。预算上界见
        _CAP_MODEL_BUDGET_MAX（协议时限）；调用方给的就地夹到上界，没给的
        由注入的回调解析该路由默认预算后同样夹到上界（默认预算只有它够得着）。"""
        if route != "plugin":
            raise ValueError("route 只接受 \"plugin\"（按用途选模型是用户的路由"
                             "设置，插件不能借这里换别的用途）")
        fn = self.caps.get("model")
        if fn is None:
            raise RuntimeError("宿主未提供 model 能力")
        budget = (None if budget_sec is None
                  else min(float(budget_sec), self._CAP_MODEL_BUDGET_MAX))
        return fn(messages, route, budget)

    def cap_history(self, chat_type, chat_id, limit=30):
        """读会话历史（走 daemon 的 /history）。limit 夹在 1..500：这是协议
        单行上限 8 MB 的保护，不是产品限额。"""
        if self.daemon is None:
            raise RuntimeError("历史通道未就绪（agent 尚未连接 daemon）")
        try:
            n = int(limit)
        except (TypeError, ValueError):
            n = 30
        n = max(1, min(500, n))
        return self.daemon.history(chat_type, str(chat_id), n)

    def cap_group_names(self):
        """群名表 {str(群号): str(群名)}。键统一转字符串：反向结果要过
        JSON，整数键过一遍 JSON 会变字符串，这里先归一再返回。"""
        if self.daemon is None:
            raise RuntimeError("历史通道未就绪（agent 尚未连接 daemon）")
        d = self.daemon.group_names()
        return {str(k): str(v) for k, v in dict(d or {}).items()}

    def cap_enabled_groups(self):
        """机器人启用的群号列表 [str, …]（没配置时是空列表；结果不是列表
        就当空列表）。"""
        fn = self.caps.get("groups")
        if fn is None:
            raise RuntimeError("宿主未提供 groups 能力")
        r = fn()
        return [str(g) for g in r] if isinstance(r, list) else []

    def cap_persona_info(self):
        """人设名单与当前人设名（P-2b 新增；只回名字，不回人设卡内容）。
        数据来源与 qq_style_store._load_coll() 相同（DATA_DIR/personas/
        collection.json）：跳过 _ 开头的键、跳过内容为空的人设，_active 是
        当前人设名（没有就是空串）；读不到/坏 JSON 时按空名单＋空当前人设
        处理（与插件迁移前的异常分支一致）。qq_common 函数内延迟 import：
        本模块在界面进程也被 import，顶层不许挂宿主 qq_* 模块。"""
        import qq_common as C
        try:
            d = json.loads((pathlib.Path(C.DATA_DIR) / "personas"
                            / "collection.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            d = {}
        data = d if isinstance(d, dict) else {}
        names = sorted(str(k) for k in data.keys()
                       if not str(k).startswith("_")
                       and str(data.get(k) or "").strip())
        return {"ok": True, "personas": names,
                "active": str(data.get("_active", "") or "")}

    def cap_search_web(self, query):
        """联网搜索，返回结果文本（str；没结果是空串）。"""
        fn = self.caps.get("search")
        if fn is None:
            raise RuntimeError("宿主未提供 search 能力")
        r = fn(str(query))
        return r if isinstance(r, str) else ""

    # ---- 状态（启停 + 设置） ----

    def _state(self):
        try:
            mt = os.path.getmtime(STATE_PATH)
        except OSError:
            mt = 0.0
        if mt != self._state_mtime or not self._state_cache:
            try:
                d = json.loads(pathlib.Path(STATE_PATH).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                d = {}
            self._state_cache = d if isinstance(d, dict) else {}
            self._state_mtime = mt
        return self._state_cache

    def enabled(self, name, default_enabled):
        st = self._state().get("enabled")
        if isinstance(st, dict) and name in st:
            return bool(st.get(name))
        return bool(default_enabled)

    def setting(self, name, key, default=None):
        st = self._state().get("settings") or {}
        vals = st.get(name) if isinstance(st, dict) else None
        if isinstance(vals, dict) and key in vals:
            return vals[key]
        for m in (self.manifests.get(name) or {}).get("settings") or []:
            if isinstance(m, dict) and m.get("key") == key:
                return m.get("default", default)
        return default

    # ---- 扫描与加载 ----

    def _dirs(self):
        return [(BUILTIN_DIR, True), (USER_DIR, False)]

    def scan(self):
        """扫描两处目录，返回 {name: (manifest, plugin_dir, builtin)}。"""
        found = {}
        for base, builtin in self._dirs():
            try:
                names = sorted(os.listdir(base))
            except OSError:
                continue
            for n in names:
                mpath = os.path.join(base, n, "manifest.json")
                mf = _read_json(mpath)
                if not isinstance(mf, dict) or not mf.get("name"):
                    continue
                name = str(mf["name"])
                if not _safe_name(name):
                    continue
                found[name] = (mf, os.path.join(base, n), builtin)
        return found

    def load_all(self):
        """扫描并加载所有启用插件的钩子。重复调用安全（先卸载再装）。
        WP-16 D2 起按清单分两拨：标了 "sandbox": true 且总开关开的进沙箱
        拨（交给常驻工作线程加载，本调用立即返回，不占调用线程——拉起宿主
        最多等 30 秒、加载最多等 30 秒，不能卡着回复主链）；其余同进程拨，
        逻辑一字不动。"""
        global _ACTIVE_HOST
        _ACTIVE_HOST = self
        self.hooks = {}
        self.routes = {}       # 热重载后旧 route 注册失效，重新收集
        self.manifests = {}
        self._pp = {}          # 插件名 → permissions 解析（两拨都记）
        loaded, skipped, migrated = [], [], []
        sb_list = []
        scanned = self.scan()
        # 目录集合 + 关键文件 mtime 签名（装/卸载与代码更新都触发热重载）
        self._scan_sig = self._sig_of(scanned)
        self._migrate_deprecated(scanned, migrated)
        for name, (mf, pdir, builtin) in scanned.items():
            mf = dict(mf)
            mf.setdefault("title", name)
            mf.setdefault("description", "")
            mf.setdefault("default_enabled", False)
            mf.setdefault("settings", [])
            mf["builtin"] = builtin
            # 权限声明解析：未知 ID / 类型不对 → 一行警告，不炸加载；
            # 已知的照常强制（不因一个拼写错误把插件变成全权）
            pp = parse_permissions(mf)
            mf["_perm"] = pp
            self._pp[name] = pp
            if pp["unknown"]:
                self.log("PLUGIN_PERM_UNKNOWN name=%s ids=%s（已忽略未知项，已知的照常强制）"
                         % (name, ",".join(pp["unknown"])))
            elif pp["invalid"]:
                self.log("PLUGIN_PERM_UNKNOWN name=%s ids=<permissions 字段类型不对，"
                         "已整段忽略>" % name)
            self.manifests[name] = mf
            if not self.enabled(name, mf["default_enabled"]):
                skipped.append(name)
                continue
            pyp = os.path.join(pdir, "plugin.py")
            if not os.path.isfile(pyp):
                continue  # 纯声明型（仅设置卡）也允许
            # 沙箱拨判定：标了 sandbox 且总开关开 → 不进同进程加载
            # （process_only＝评测 / 工具进程要求只同进程加载，见 __init__）
            if mf.get("sandbox") is True and not self.process_only \
                    and _sandbox_enabled():
                sb_list.append({"name": name, "pp": pp})
                continue
            try:
                mod_name = "qqplugin_%s" % name
                spec = importlib.util.spec_from_file_location(mod_name, pyp)
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)
                reg = getattr(mod, "register", None)
                if callable(reg):
                    reg(PluginAPI(self, name, perms=pp))
                loaded.append(name)
            except Exception as e:
                self.log("PLUGIN_LOAD_FAIL %s %r" % (name, e))
        self._sb_list = sb_list
        self._sandbox_submit(sb_list)
        self._loaded_names = set(loaded)
        if migrated:
            self.log("PLUGINS_MIGRATED deprecated→builtin: %s" % ",".join(migrated))
        self.log("PLUGINS loaded=%s disabled=%s" % (",".join(loaded) or "-", ",".join(skipped) or "-"))

    # 已被应用内置取代的插件（0.5.0 语音内置）：升级后自动停用，
    # 配置 reply_config.voice 共用不丢；插件文件保留可随时手动删
    _DEPRECATED_BUILTIN = ("voice_reply",)

    def _migrate_deprecated(self, scanned, migrated):
        st = self._state()
        changed = False
        for name in self._DEPRECATED_BUILTIN:
            if name not in scanned:
                continue
            if (st.get("enabled") or {}).get(name) is not False:
                st.setdefault("enabled", {})[name] = False
                changed = True
                migrated.append(name)
        if changed:
            try:
                pathlib.Path(STATE_PATH).write_text(
                    json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
                self._state_mtime = os.path.getmtime(STATE_PATH)
            except OSError:
                pass

    # ---- 沙箱那一拨（WP-16 D2）：加载不占调用线程 ----
    #
    # load_all() 可能跑在定时器线程上、拿着 agent 的 _PLUGIN_LOCK（回复主链
    # 要等这把锁），而拉起宿主最多等 30 秒、加载最多等 30 秒——所以这两步
    # 放到常驻工作线程上做，调用线程把名单交给队列就返回。

    def _sandbox_submit(self, sb_list, clear=True):
        """把最新名单交给常驻工作线程（非阻塞；load_all 与 _on_sandbox_ready
        都调它）。① clear=True（load_all：名单可能变了）时立刻清空 _sb_hooks /
        _sb_routes / _sb_observers——旧名单里的插件不再被分发，包括刚被停用的；
        clear=False（_on_sandbox_ready：名单没变、只是宿主换了进程）时保留
        上一次加载成功的表：宿主不在 ready 的那段时间里，调用会被沙箱立刻
        以「未运行」拒绝，call_route 给得出明确的原因，而不是「没有这条
        路由」（清空的话最后一次重载一旦撞上崩溃，表就停在空的状态）；
        ② 需要就起工作线程（只起一次）；③ 把最新名单放进 _sb_q（先把积压
        的旧名单取走再放——只有最新一份会被处理）；④ 清掉 _sb_idle。
        ③④ 与工作线程收尾时的置位在同一把锁里、按提交代次核对（D2 审查必-2：
        此前清标志在锁外、工作线程处理完就无条件置位——它处理完上一份时，
        如果新一份刚放进去还没开始处理，等待方就会在「最新名单还没生效」
        的时候被放行）。"""
        if clear:
            self._sb_hooks = {}
            self._sb_routes = {}
            self._sb_observers = 0
        if self._sb_thread is None and (sb_list or self.sandbox is not None):
            self._sb_thread = threading.Thread(target=self._sb_worker,
                                               daemon=True)
            self._sb_thread.start()
        with self._sb_submit_lock:
            self._sb_seq += 1
            self._sb_idle.clear()
            try:
                while True:
                    self._sb_q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._sb_q.put_nowait((self._sb_seq, list(sb_list)))
            except queue.Full:
                # 提交已互斥、队列 maxsize=1 且刚清空，理论到不了；兜底不抛。
                # 这一份没排上队，_sb_idle 不会为它置位——等待方按超时处理
                self.log("PLUGIN_SANDBOX_SUBMIT_DROP")

    def _sb_worker(self):
        """常驻工作线程：取名单 → 加载 → 置 _sb_idle。整段绝不向调用线程
        抛任何东西。只有「处理的就是最新提交的那一份」才置空闲。"""
        while True:
            seq, sb_list = self._sb_q.get()
            while True:     # 积压的旧名单作废，只处理最新一份
                try:
                    seq, sb_list = self._sb_q.get_nowait()
                except queue.Empty:
                    break
            try:
                self._sandbox_load(sb_list)
            except Exception as e:
                self.log("PLUGIN_SANDBOX_LOAD_FAIL %r" % e)
            finally:
                with self._sb_submit_lock:
                    if seq == self._sb_seq:
                        self._sb_idle.set()

    def sandbox_wait(self, timeout=None):
        """等工作线程空下来（测试与收尾用；正式路径不要调）。
        工作线程没起过就直接返回 True。"""
        if self._sb_thread is None:
            return True
        return self._sb_idle.wait(timeout)

    def _sandbox_load(self, sb_list):
        """真正加载沙箱那一拨（只在工作线程上跑，所以不需要锁）。
        成败名单先拼好新对象再整体赋值（回复链线程在读它们）。"""
        if not sb_list:
            # 名单空了（全部停用/关掉开关）：沙箱在跑就停，不留宿主进程
            self._sb_loaded = set()
            self._sb_failed = {}
            if self.sandbox is not None:
                try:
                    self.sandbox.stop()
                except Exception:
                    pass
            return
        sb = self._ensure_sandbox()
        names = [e["name"] for e in sb_list]
        perms = {e["name"]: {"declared": bool((e.get("pp") or {}).get("declared")),
                             "enforced": list((e.get("pp") or {}).get("enforced") or ())}
                 for e in sb_list}
        try:
            res = sb.load(names, BUILTIN_DIR, USER_DIR, perms)
        except qq_plugin_sandbox.SandboxDown as e:
            # 这一拨沙箱插件本次全部没加载（同进程那拨不受影响）
            self.log("PLUGIN_SANDBOX_SKIP method=load reason=%s error=%s"
                     % (sb.state().get("state"), e))
            self._sb_loaded = set()
            self._sb_failed = {}
            return
        except qq_plugin_sandbox.SandboxTimeout as e:
            self.log("PLUGIN_SANDBOX_LOAD_FAIL %r" % e)
            self._sb_loaded = set()
            self._sb_failed = {}
            return
        results = (res or {}).get("results") or {}
        loaded, failed = set(), {}
        hooks, routes = {}, {}
        for name in names:
            r = results.get(name) or {}
            if r.get("ok"):
                loaded.add(name)
                hooks[name] = set(r.get("hooks") or [])
                routes[name] = set(r.get("routes") or [])
            else:
                failed[name] = str(r.get("error") or "加载失败")
                self.log("PLUGIN_LOAD_FAIL %s %s" % (name, failed[name]))
        self._sb_hooks = hooks
        self._sb_routes = routes
        self._sb_observers = int((res or {}).get("observers") or 0)
        self._sb_loaded = loaded
        self._sb_failed = failed
        self.log("PLUGINS_SANDBOX loaded=%s failed=%s state=%s"
                 % (",".join(n for n in names if n in loaded) or "-",
                    ",".join(n for n in names if n in failed) or "-",
                    sb.state().get("state")))

    def _ensure_sandbox(self):
        """第一次有沙箱插件时才创建 PluginSandbox，登记全部反向处理器并挂
        on_ready（宿主崩溃自动重启后借它把插件装回去）。"""
        if self.sandbox is not None:
            return self.sandbox
        import qq_common as C
        log_dir = C.logs_dir()
        try:
            os.makedirs(log_dir, exist_ok=True)
        except OSError:
            pass
        sb = qq_plugin_sandbox.PluginSandbox(
            log_fn=self.log,
            stderr_path=os.path.join(log_dir, "plugin_host.log"))
        self._register_reverse_handlers(sb)
        sb.on_ready = self._on_sandbox_ready
        self.sandbox = sb
        return sb

    def _on_sandbox_ready(self):
        """PluginSandbox 每次拉起成功后调（跑在拉起它的线程上）。当前线程
        就是工作线程时直接返回——这次拉起是工作线程自己的 sandbox.load()
        发起的，它随后会加载；否则（崩溃自动重启）把插件装回去（名单没变，
        不清钩子表：见 _sandbox_submit）。整段 try/except 只记日志。"""
        try:
            if threading.current_thread() is self._sb_thread:
                return
            self._sandbox_submit(list(self._sb_list), clear=False)
        except Exception as e:
            self.log("PLUGIN_SANDBOX_READY_HOOK_FAIL %r" % e)

    def _sb_ready(self):
        """沙箱此刻能不能收调用（宿主在 ready 态）。只读，不抛。"""
        try:
            return self.sandbox is not None and \
                self.sandbox.state().get("state") == "ready"
        except Exception:
            return False

    def _sb_skip(self, method):
        """沙箱没接住这次分发（宿主不在 ready）：记一行 SKIP。同一个方法
        60 秒内只记一行——宿主退避 / 放弃期间观察泵每 3 秒就来一次，逐条记
        会把日志刷满（D2 审查应-3）。"""
        now = time.time()
        last = self._sb_skip_last.get(method)
        if last is not None and now - last < 60:
            return
        self._sb_skip_last[method] = now
        try:
            state = self.sandbox.state().get("state")
        except Exception:
            state = "?"
        self.log("PLUGIN_SANDBOX_SKIP method=%s state=%s" % (method, state))

    # ---- 反向执行器（登记给 sandbox.register_reverse；在 agent 的小池线程
    #      里跑，绝不去拿 agent 的 _PLUGIN_LOCK） ----
    #
    # 信任边界：反向请求带的插件名是宿主进程打的、未经认证的声明（同一个
    # 宿主进程里的插件蓄意伪造得了——共用宿主进程模型的既定取舍）。按它查
    # 清单做权限检查是防呆、不是防恶意。
    # 两条约束：① 每个处理器都必须有界——daemon 客户端自带超时（普通 15 秒、
    # 发图/发语音 90 秒）、search_web 最多约 40 秒、call_model 被夹在
    # _CAP_MODEL_BUDGET_MAX 内，这里不再引入任何没有超时的等待；
    # ② 回给宿主的结果必须 JSON 无损——dict 的键一律是字符串（整数键过一遍
    # JSON 会变字符串），group_names 在 cap 里就已归一。

    def _perm_deny_log(self, name, method, pid, reason=None):
        """PLUGIN_PERM_DENY 一行（同一插件同一方法只打一行，沿用
        _PERM_DENY_LOGGED 去重；reason 用于 unknown_plugin 之类）。"""
        if (name, method) in _PERM_DENY_LOGGED:
            return
        _PERM_DENY_LOGGED.add((name, method))
        self.log("PLUGIN_PERM_DENY name=%s method=%s perm=%s%s"
                 % (name, method, pid if pid is not None else "-",
                    (" reason=%s" % reason) if reason else ""))

    def _denied(self, name, method, pid):
        """构造 denied 异常（文案与 PluginAPI._guard 一致；宿主侧会把它
        落成 SandboxDenied＝PermissionError 子类，插件两种模式都接得住）。"""
        return qq_plugin_sandbox.SandboxRemote(
            "denied", "插件 %s 未声明权限 %s（manifest permissions），"
                      "禁止调用 api.%s()" % (name, pid, method))

    def _known_sandbox_plugin(self, name):
        """插件名是否在当前沙箱名单里（宿主打的名字未经认证：不在名单里的
        一律拒绝）。"""
        return any(e.get("name") == name for e in self._sb_list)

    def _register_reverse_handlers(self, sb):
        """API_PERMS 的每个方法名与 daemon.* 各登记一个入口（方法名用
        闭包绑死）。"""
        for method in qq_plugin_proto.API_PERMS:
            sb.register_reverse(
                method, (lambda m: lambda p, a:
                         self._reverse_api(p, m, a or {}))(method))
        for dname in qq_plugin_proto.DAEMON_ALLOW:
            sb.register_reverse(
                "daemon." + dname, (lambda d: lambda p, a:
                                    self._reverse_daemon(p, d, a or {}))(dname))

    def _reverse_api(self, p, method, args):
        """PluginAPI 动作类方法的反向执行入口。"""
        pid = qq_plugin_proto.API_PERMS.get(method)
        if not self._known_sandbox_plugin(p):
            self._perm_deny_log(p, method, pid, reason="unknown_plugin")
            raise qq_plugin_sandbox.SandboxRemote(
                "denied", "插件 %s 不在沙箱名单里，禁止调用 api.%s()" % (p, method))
        pp = self._pp.get(p)
        if not qq_plugin_proto.perm_allowed(pp, pid):
            self._perm_deny_log(p, method, pid)
            raise self._denied(p, method, pid)
        if method == "send":
            return _api_send(self.daemon, args.get("chat_type"),
                             args.get("chat_id"), args.get("texts"))
        if method == "send_image":
            return _api_send_image(self.daemon, args.get("chat_type"),
                                   args.get("chat_id"), args.get("file_path"),
                                   caption=args.get("caption"))
        if method == "send_voice":
            return _api_send_voice(self.daemon, args.get("chat_type"),
                                   args.get("chat_id"), args.get("file_path"),
                                   text=args.get("text"))
        if method == "set_msg_reaction":
            return _api_set_msg_reaction(self.daemon, args.get("message_id"),
                                         args.get("emoji_id"),
                                         on=args.get("on", True))
        if method == "get_voice_file":
            return _api_get_voice_file(self.daemon, args.get("message_id"))
        if method == "set_qq_status":
            return _api_set_qq_status(self.daemon, args.get("kind"))
        if method == "set_typing":
            return _api_set_typing(self.daemon, args.get("user_id"),
                                   on=args.get("on", True))
        if method == "store":
            return self.data_store(p, args.get("key"), args.get("value"))
        if method == "load":
            return self.data_load(p, args.get("key"), args.get("default"))
        if method == "setting":
            return self.setting(p, args.get("key"), args.get("default"))
        if method == "log":
            return self.log("PLUGIN[%s] %s" % (p, args.get("msg")))
        if method == "owner_qq":
            return self.cap_owner_qq()
        if method == "call_model":
            return self.cap_call_model(args.get("messages"),
                                       route=args.get("route") or "plugin",
                                       budget_sec=args.get("budget_sec"))
        if method == "history":
            return self.cap_history(args.get("chat_type"), args.get("chat_id"),
                                    limit=args.get("limit", 30))
        if method == "group_names":
            return self.cap_group_names()
        if method == "search_web":
            return self.cap_search_web(args.get("query"))
        if method == "enabled_groups":
            return self.cap_enabled_groups()
        if method == "persona_info":
            return self.cap_persona_info()
        raise qq_plugin_sandbox.SandboxRemote(
            "noent", "agent 侧没有实现反向方法 %s" % method)

    def _reverse_daemon(self, p, dname, args):
        """daemon 代理（tick 参数上的白名单方法）的反向执行入口。实参只取
        宿主 _DaemonProxy._PARAMS[dname] 里有的键（防插件进程乱塞关键字
        参数）；send_voice 当作 send_record 的别名。"""
        pid = qq_plugin_proto.DAEMON_ALLOW.get(dname)
        if not self._known_sandbox_plugin(p):
            self._perm_deny_log(p, "daemon." + dname, pid,
                                reason="unknown_plugin")
            raise qq_plugin_sandbox.SandboxRemote(
                "denied", "插件 %s 不在沙箱名单里，禁止调用 daemon.%s()"
                          % (p, dname))
        if not qq_plugin_proto.perm_allowed(self._pp.get(p), pid):
            self._perm_deny_log(p, "daemon." + dname, pid)
            raise qq_plugin_sandbox.SandboxRemote(
                "denied", "插件 %s 未声明权限 %s（manifest permissions），"
                          "禁止调用 daemon.%s()" % (p, pid, dname))
        if self.daemon is None:
            raise RuntimeError("发送通道未就绪（agent 尚未连接 daemon）")
        import qq_plugin_host as _phost
        keys = _phost._DaemonProxy._PARAMS.get(dname, ())
        kwargs = {k: v for k, v in args.items() if k in keys}
        fn = getattr(self.daemon, "send_record" if dname == "send_voice"
                     else dname)
        return fn(**kwargs)

    # ---- 给 agent 的新接口（全部带 try/except，不向调用点抛沙箱异常） ----

    def is_sandbox(self, name):
        """插件当前是否分拨在沙箱里。"""
        return self._known_sandbox_plugin(name)

    def has_hook(self, name, kind):
        """插件有没有登记某类钩子（同进程或沙箱）。"""
        try:
            return bool(self.hooks.get(name, {}).get(kind)) or \
                kind in (self._sb_hooks.get(name) or ())
        except Exception:
            return False

    def has_route(self, name, method):
        """插件有没有登记某条 route（同进程或沙箱）。"""
        try:
            return bool((self.routes.get(name) or {}).get(method)) or \
                method in (self._sb_routes.get(name) or ())
        except Exception:
            return False

    def call_route(self, name, method, args):
        """调用插件的 route 处理器。没登记返回 None；登记了返回处理器结果
        （dict 原样，其它类型包成 {"ok": True, "data": 结果}）；处理器抛异常
        或沙箱异常返回 {"ok": False, "error": "…"}（说明截 300 字）。"""
        fn = (self.routes.get(name) or {}).get(method)
        if fn is not None:
            try:
                r = fn(args if isinstance(args, dict) else {})
            except Exception as e:
                return {"ok": False, "error": repr(e)[:300]}
            return r if isinstance(r, dict) else {"ok": True, "data": r}
        if method in (self._sb_routes.get(name) or ()) and \
                self.sandbox is not None:
            try:
                r = self.sandbox.route(name, method,
                                       args if isinstance(args, dict) else {})
            except qq_plugin_sandbox.SandboxDown:
                return {"ok": False,
                        "error": "插件宿主未运行：%s"
                                 % self.sandbox.state().get("state")}
            except qq_plugin_sandbox.SandboxError as e:
                return {"ok": False, "error": str(e)[:300]}
            return r if isinstance(r, dict) else {"ok": True, "data": r}
        return None

    def run_tick_now(self, name, daemon):
        """手动触发一轮 tick（/admin/bili-run 用）：起一个 daemon 线程跑，
        不占调用线程。没登记 tick 返回 False。"""
        fn = self.hooks.get(name, {}).get("tick")
        if callable(fn):
            def _run_same():
                try:
                    fn(daemon)
                except Exception as e:
                    self.log("PLUGIN_TICK_FAIL %s %r" % (name, e))
            threading.Thread(target=_run_same, daemon=True).start()
            return True
        if "tick" in (self._sb_hooks.get(name) or ()) and \
                self.sandbox is not None:
            def _run_sb():
                try:
                    self.sandbox.tick(only=name)
                except Exception as e:
                    self.log("PLUGIN_TICK_FAIL %s %r" % (name, e))
            threading.Thread(target=_run_sb, daemon=True).start()
            return True
        return False

    def call_function(self, name, fn, args=None, default=None):
        """直调沙箱插件模块里的函数（weather 桥用）。只对沙箱插件有意义：
        同进程插件、任何异常都返回 default。"""
        try:
            if not self.is_sandbox(name) or self.sandbox is None:
                return default
            return self.sandbox.call(name, fn, args if args is not None else {})
        except Exception:
            return default

    def sandbox_state(self):
        """只读状态（D3 的管理台端点会用，本单先把接口备好）：总开关、
        沙箱状态机、沙箱插件成败名单（按 _sb_list 顺序）、同进程已加载名单。"""
        enabled = _sandbox_enabled()
        if self.sandbox is None:
            return {"enabled": enabled, "state": "off", "plugins": [],
                    "process": sorted(self._loaded_names)}
        try:
            st = dict(self.sandbox.state())
        except Exception:
            st = {"state": "off", "pid": None, "crashes": 0, "restarts": 0,
                  "started_at": None, "last_error": None}
        plugins = []
        for e in self._sb_list:
            n = e.get("name")
            plugins.append({"name": n, "loaded": n in self._sb_loaded,
                            "error": str(self._sb_failed.get(n, ""))})
        out = {"enabled": enabled}
        out.update(st)
        out["plugins"] = plugins
        out["process"] = sorted(self._loaded_names)
        return out

    def sandbox_plugins(self):
        """给管理台用的每插件一行（只读；WP-16 D3）。数据全部来自内存成员
        （manifests / enabled / _sb_list / _sb_loaded / _sb_failed / 宿主状态），
        不调 ping / load、不新开任何会阻塞的调用。state 判定顺序（命中即停）：
        ① 总开关关 / 清单没标 sandbox / 本次 load_all 没分到沙箱拨 → "process"
        ② 宿主 gave_up → "gave_up"（优先于加载成败：反复崩溃的宿主不该把
           插件显示成「加载失败」）
        ③ 宿主不在 ready（off / stopped / starting / backoff）→ "host_down"
           （同理，宿主没起来时不算「加载失败」）
        ④ ready 且名字在失败名单 → "load_failed"（error 给详情，截 200 字）
        ⑤ ready 且名字在已加载名单 → "isolated"
        ⑥ 其余（ready 但这一批还在加载、名单里还没有它）→ "unknown"
        页面把六种 state 显示成：已隔离 / 未隔离 / 宿主未运行 / 已停用：反复
        崩溃 / 加载失败 / 未知。"""
        try:
            st = self.sandbox.state().get("state") \
                if self.sandbox is not None else "off"
        except Exception:
            st = "off"
        master = _sandbox_enabled()
        sb_names = {e.get("name") for e in self._sb_list}
        rows = []
        for name, mf in self.manifests.items():
            sb_flag = mf.get("sandbox") is True
            enabled = self.enabled(name, bool(mf.get("default_enabled", False)))
            # 总开关关是独立的一档判定（不依赖 _sb_list 是否恰好已清空）
            in_sb = master and sb_flag and enabled and name in sb_names
            if not in_sb:
                state, error = "process", ""
            elif st == "gave_up":
                state, error = "gave_up", ""
            elif st != "ready":
                state, error = "host_down", ""
            elif name in self._sb_failed:
                state, error = "load_failed", \
                    str(self._sb_failed.get(name, ""))[:200]
            elif name in self._sb_loaded:
                state, error = "isolated", ""
            else:
                state, error = "unknown", ""
            rows.append({"name": name,
                         "title": str(mf.get("title") or name),
                         "sandbox": sb_flag,
                         "mode": "sandbox" if state != "process" else "process",
                         "enabled": enabled,
                         "state": state,
                         "error": error})
        return rows

    # ---- 运行时钩子 ----

    def run_ticks(self, daemon):
        """主循环每轮调用：启停状态变化自动热生效（mtime 检查，代价极低）。"""
        try:
            self.load_all_if_changed()
        except Exception as e:
            self.log("PLUGIN_HOTLOAD_FAIL %r" % e)
        for name in list(self.hooks.keys()):
            fn = self.hooks[name].get("tick")
            if not fn:
                continue
            try:
                fn(daemon)
            except Exception as e:
                self.log("PLUGIN_TICK_FAIL %s %r" % (name, e))
        if any("tick" in h for h in self._sb_hooks.values()) and \
                self.sandbox is not None:
            try:
                self.sandbox.tick()
            except qq_plugin_sandbox.SandboxDown:
                self._sb_skip("tick")
            except qq_plugin_sandbox.SandboxError as e:
                self.log("PLUGIN_TICK_FAIL sandbox %s" % e)

    def inject_all(self, chat_type, chat_id, sender_id=None, sender_name=None):
        """汇总所有启用插件的上下文注入块（同进程拨＋沙箱拨，按扫描顺序拼接）。
        sender_id/name 可选：有发言者上下文时传入（member_profiles 等插件用）；
        不支持 kwarg 的旧式注入函数按 (ct, cid) 调用（兼容）。"""
        out = {}
        for name in list(self.hooks.keys()):
            fn = self.hooks[name].get("inject")
            if not fn:
                continue
            try:
                try:
                    s = str(fn(chat_type, chat_id, sender_id=sender_id,
                               sender_name=sender_name) or "")
                except TypeError:
                    s = str(fn(chat_type, chat_id) or "")
                if s.strip():
                    out[name] = s.strip()
            except Exception as e:
                self.log("PLUGIN_INJECT_FAIL %s %r" % (name, e))
        sb_texts = {}
        if any("inject" in h for h in self._sb_hooks.values()) and \
                self.sandbox is not None:
            # sandbox.inject 内部已有 5 秒超时，这里不再包一层等待
            try:
                r = self.sandbox.inject(chat_type, chat_id,
                                        sender_id=sender_id,
                                        sender_name=sender_name)
                sb_texts = (r or {}).get("texts") or {}
            except qq_plugin_sandbox.SandboxDown:
                self._sb_skip("inject")
            except qq_plugin_sandbox.SandboxError as e:
                self.log("PLUGIN_INJECT_FAIL sandbox %s" % e)
        # 按扫描顺序（＝self.manifests 的键序）拼接两边的结果；
        # 只有同进程拨时键序与旧实现（hooks 插入序）一致，输出逐字节相同
        merged = []
        for name in self.manifests:
            t = out.get(name)
            if t is None:
                t = sb_texts.get(name)
            if t:
                merged.append(t)
        return "\n".join(merged)

    def on_message_all(self, msg):
        """把即将处理的消息广播给所有声明了 on_message 的插件（只读观察）。
        在 build_messages 前调用——插件可以借机预取资料（如视频卡片）供
        自己的 inject_context 输出。单个插件异常不影响其他插件。"""
        for name in list(self.hooks.keys()):
            fn = self.hooks[name].get("on_message")
            if not fn:
                continue
            try:
                fn(msg)
            except Exception as e:
                self.log("PLUGIN_ONMSG_FAIL %s %r" % (name, e))
        if any("on_message" in h for h in self._sb_hooks.values()) and \
                self.sandbox is not None:
            # 跨进程只能走 JSON：交副本（default=str 兜住非 JSON 值），
            # 不把 agent 的原 dict 对象交出去
            try:
                copy = json.loads(json.dumps(msg, default=str))
                self.sandbox.on_message(copy)
            except qq_plugin_sandbox.SandboxDown:
                self._sb_skip("on_message")
            except qq_plugin_sandbox.SandboxError as e:
                self.log("PLUGIN_ONMSG_FAIL sandbox %s" % e)

    def has_observers(self):
        """是否有插件注册了全量观察（没有则 agent 跳过 /observe 拉取，零开销）。
        沙箱那一拨只在宿主 ready 时才算有——宿主退避 / 放弃期间拉来的观察消息
        没人接得住，agent 不必白拉（D2 审查应-3）。"""
        return any(h.get("observe") for h in self.hooks.values()) or \
            (self._sb_observers > 0 and self._sb_ready())

    def observe_all(self, msg):
        """把全量观察消息广播给声明了 on_observe 的插件（只读；单个异常不影响）。"""
        for name in list(self.hooks.keys()):
            fn = self.hooks[name].get("observe")
            if not fn:
                continue
            try:
                fn(msg)
            except Exception as e:
                self.log("PLUGIN_OBSERVE_FAIL %s %r" % (name, e))
        if self._sb_observers > 0 and self.sandbox is not None:
            try:
                copy = json.loads(json.dumps(msg, default=str))
                self.sandbox.observe(copy)
            except qq_plugin_sandbox.SandboxDown:
                self._sb_skip("observe")
            except qq_plugin_sandbox.SandboxError as e:
                self.log("PLUGIN_OBSERVE_FAIL sandbox %s" % e)

    def load_all_if_changed(self):
        """热加载触发：state 文件变化 OR 插件目录集合变化（新装/卸载插件文件
        不写 state——之前是盲区：市场装完必须重启 agent 才生效）。"""
        mt = _state_mtime()
        if mt != self._state_mtime:
            self.load_all()
            return
        try:
            sig = self._sig_of(self.scan())
        except Exception:
            return
        if sig != getattr(self, "_scan_sig", None):
            self.load_all()

    def _sig_of(self, scanned):
        """热加载签名：目录集合 + 每插件 plugin.py/manifest.json 的 mtime
        （市场更新覆盖插件文件后自动热重载，无需重启组件）。"""
        sig = []
        for name, (_mf, pdir, _b) in scanned.items():
            stamps = [name]
            for fn in ("plugin.py", "manifest.json"):
                p = os.path.join(pdir, fn)
                try:
                    stamps.append(os.path.getmtime(p))
                except OSError:
                    stamps.append(0)
            sig.append(tuple(stamps))
        return sorted(sig)


def _state_mtime():
    try:
        return os.path.getmtime(STATE_PATH)
    except OSError:
        return 0.0


def _read_json(path):
    try:
        return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _safe_name(name):
    import re as _re
    return bool(_re.fullmatch(r"[a-z0-9_]{2,32}", str(name)))


def _unzip_limits():
    """解压上限（plugin_unzip_max_mb / plugin_unzip_max_files，见 qq_common）。
    每次调用现读 app_config（改了立即生效）；坏值/越界值钳回合法范围。
    返回 (max_mb, max_files)；0 ＝ 不限。"""
    def _clamp(v, lo, hi, default):
        try:
            v = int(v)
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, v))
    try:
        import qq_common as C
        cfg = C.load_app_config()
    except Exception:
        return (64, 2000)
    return (_clamp(cfg.get("plugin_unzip_max_mb"), 0, 4096, 64),
            _clamp(cfg.get("plugin_unzip_max_files"), 0, 100000, 2000))


# ---------------- 安装 / 卸载 / 预览 ----------------

def _unzip_to_temp(zip_path, tmp):
    """zip 安全解包（zip 内路径逐条校验：禁绝对路径/../盘符、只允许安全字符集）
    + 解压上限（条目数 / 声明的解压后总字节，超限在解任何文件之前拒绝）
    + 定位 manifest（根或单层子目录）。安装与预览共用；错误串是对外文案，别改。
    返回 (错误串或 None, manifest 所在目录)。"""
    import re as _re
    import zipfile
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        # 两道上限先于任何 extract：zipfile 解单条目最多产出声明的字节数
        # （读满即停），按 info.file_size 合计判就是实际上界。
        max_mb, max_files = _unzip_limits()
        if max_files and len(infos) > max_files:
            return ("插件包里的条目数超过上限（上限 %d，这个包有 %d 条）。"
                    "确属正常插件的话，可以在插件页的设置里调高上限。"
                    % (max_files, len(infos)), None)
        if max_mb:
            total = sum(i.file_size for i in infos)
            if total > max_mb * 1024 * 1024:
                return ("插件包解压后超过上限（上限 %d MB，这个包解压后约 %d MB）。"
                        "确属正常插件的话，可以在插件页的设置里调高上限。"
                        % (max_mb, -(-total // (1024 * 1024))), None)
        for info in infos:
            n = info.filename.replace("\\", "/")
            if not n or n.startswith("/") or ".." in n.split("/") \
                    or ":" in n or not _re.fullmatch(
                        r"[A-Za-z0-9_][A-Za-z0-9._\- /]*", n):
                return ("包内路径非法: %s" % n[:60], None)
            target = (tmp / n).resolve()
            if not str(target).startswith(str(tmp.resolve())):
                return ("路径越界", None)
            zf.extract(info, tmp)
    base = tmp
    if not (base / "manifest.json").is_file():
        subs = [d for d in base.iterdir() if d.is_dir()]
        if len(subs) == 1 and (subs[0] / "manifest.json").is_file():
            base = subs[0]
        else:
            return ("包里找不到 manifest.json（文件应直接放在 zip 根下，或把整个插件文件夹打成一个子目录）", None)
    return (None, base)


def install_from_zip(zip_path):
    """从 zip 安装/更新一个用户插件。返回 {"ok":bool,...}。
    安全约束：zip 内路径逐条校验（禁绝对路径/../、只允许安全文件名字符集），
    必须恰好含一个 manifest.json（在根或单层子目录），name 合法且与目标目录一致；
    manifest.permissions 有未知 ID 或类型不对 → 拒绝安装（装之前弹窗预览也会先告诉用户）。"""
    zp = pathlib.Path(str(zip_path))
    if not zp.is_file() or zp.suffix.lower() != ".zip":
        return {"ok": False, "error": "不是 zip 文件"}
    import shutil as _sh
    import tempfile
    import zipfile
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="plugin-ins-"))
    try:
        err, base = _unzip_to_temp(zp, tmp)
        if err:
            return {"ok": False, "error": err}
        mf = _read_json(base / "manifest.json")
        if not isinstance(mf, dict) or not mf.get("name") or not _safe_name(mf["name"]):
            return {"ok": False, "error": "manifest.name 非法（小写字母/数字/下划线，2-32 位）"}
        # 权限声明：未知 ID / 类型不对 → 安装拒绝（错误里列出未知的那几个）
        pp = parse_permissions(mf)
        if pp["invalid"]:
            return {"ok": False, "error": "manifest.permissions 字段类型不对"
                    "（应为字符串列表），已拒绝安装"}
        if pp["unknown"]:
            return {"ok": False, "error": "manifest.permissions 含未知权限: %s，"
                    "已拒绝安装" % ", ".join(pp["unknown"])}
        # 与内置同名 = 插件级更新：装到用户目录覆盖内置（内置文件本体不动，
        # 随应用发版仍是基线；用户目录优先级更高，卸载用户目录即回到内置版本）
        builtin_same = os.path.isdir(os.path.join(BUILTIN_DIR, str(mf["name"])))
        dest = pathlib.Path(USER_DIR) / str(mf["name"])
        updated = dest.is_dir()
        if dest.exists():
            _sh.rmtree(dest, ignore_errors=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        _sh.copytree(base, dest)
        note = ("已更新插件到 v%s" % str(mf.get("version") or "?")
                if updated else
                ("已安装 v%s（覆盖内置基线；卸载即回到内置版本）" % str(mf.get("version") or "?")
                 if builtin_same else "已安装（默认停用，请在列表中启用）"))
        return {"ok": True, "name": mf["name"],
                "title": str(mf.get("title") or mf["name"]),
                "version": str(mf.get("version") or ""),
                "updated": updated, "overridden_builtin": builtin_same,
                "note": note}
    except zipfile.BadZipFile:
        return {"ok": False, "error": "zip 包损坏"}
    except (RuntimeError, NotImplementedError):
        # 加密条目（zipfile 抛 RuntimeError）、条目用了不支持的压缩方法或
        # 版本（NotImplementedError）：同当包损坏拒收，不让内部异常穿到界面。
        return {"ok": False, "error": "zip 包损坏"}
    except OSError as e:
        return {"ok": False, "error": repr(e)}
    finally:
        _sh.rmtree(tmp, ignore_errors=True)


# ---------------- 安装前预览（只解包读清单，不安装） ----------------

def preview_from_zip(zip_path):
    """安装/更新前的「先看清楚」：只解包读清单，不安装、不写用户插件目录。
    返回 {ok, name, title, version, description, declared, invalid, unknown,
    enforced:[{id,desc}], advisory:[{id,desc}], new_perms:[id], installed_version,
    would_reject}；would_reject 非空 = 按安装规则这个包会被拒（此时也如实告诉用户）。"""
    zp = pathlib.Path(str(zip_path))
    if not zp.is_file() or zp.suffix.lower() != ".zip":
        return {"ok": False, "error": "不是 zip 文件"}
    import tempfile
    import zipfile
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="plugin-pv-"))
    try:
        err, base = _unzip_to_temp(zp, tmp)
        if err:
            return {"ok": False, "error": err}
        mf = _read_json(base / "manifest.json")
        if not isinstance(mf, dict) or not mf.get("name") or not _safe_name(mf["name"]):
            return {"ok": False, "error": "manifest.name 非法（小写字母/数字/下划线，2-32 位）"}
        pp = parse_permissions(mf)
        would = ""
        if pp["invalid"]:
            would = "manifest.permissions 字段类型不对（应为字符串列表）"
        elif pp["unknown"]:
            would = "manifest.permissions 含未知权限: %s" % ", ".join(pp["unknown"])
        # 与当前已安装的同名插件对比：受强制的权限里多了哪些（更新时最该看的）
        cur = _read_json(pathlib.Path(USER_DIR) / str(mf["name"]) / "manifest.json")
        installed_version = ""
        new_perms = []
        if isinstance(cur, dict) and cur.get("name"):
            cur_pp = parse_permissions(cur)
            installed_version = str(cur.get("version") or "")
            old = set(cur_pp["enforced"])
            new_perms = [pid for pid in pp["enforced"] if pid not in old]
        return {"ok": True, "name": str(mf["name"]),
                "title": str(mf.get("title") or mf["name"]),
                "version": str(mf.get("version") or ""),
                "description": str(mf.get("description") or ""),
                "declared": pp["declared"], "invalid": pp["invalid"],
                "unknown": list(pp["unknown"]),
                "enforced": [{"id": pid, "desc": _perm_desc(pid)}
                             for pid in pp["enforced"]],
                "advisory": [{"id": pid, "desc": _perm_desc(pid)}
                             for pid in pp["advisory"]],
                "new_perms": new_perms,
                "installed_version": installed_version,
                "would_reject": would}
    except zipfile.BadZipFile:
        return {"ok": False, "error": "zip 包损坏"}
    except (RuntimeError, NotImplementedError):
        # 同 install_from_zip：加密条目/未知压缩方法当包损坏拒收。
        return {"ok": False, "error": "zip 包损坏"}
    except OSError as e:
        return {"ok": False, "error": repr(e)}
    finally:
        import shutil as _sh
        _sh.rmtree(tmp, ignore_errors=True)


def _prune_incoming():
    """清掉 plugins_incoming 里过期的预览包与边车（只动这个目录里超时的
    .zip/.json，别的不碰）。"""
    try:
        now = time.time()
        d = pathlib.Path(INCOMING_DIR)
        if not d.is_dir():
            return
        for p in sorted(d.iterdir()):
            if not p.is_file() or p.suffix.lower() not in (".zip", ".json"):
                continue
            try:
                if now - p.stat().st_mtime > _INCOMING_TTL:
                    p.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        pass


def market_preview(name, url=None):
    """市场包预览两步制的第一步：下载 zip 落到 plugins_incoming（不安装），
    只解包读清单。条目带 sha256 时下载即校验；落盘后记 sha256 边车，安装阶段
    用同一份文件并复核。返回 preview dict + preview_file（纯文件名）。"""
    name = str(name or "").strip()
    if not _safe_name(name):
        return {"ok": False, "error": "插件名非法"}
    ml = market_list(url)
    if not ml.get("ok"):
        return ml
    item = next((p for p in ml["plugins"] if p["name"] == name), None)
    if not item:
        return {"ok": False, "error": "市场里没有这个插件"}
    last_err = None
    for cand in (item["zip"],) + tuple(m + item["zip"] for m in _ZIP_PROXY_PREFIXES):
        try:
            data = _http_get(cand, timeout=60)
            import hashlib as _h
            got = _h.sha256(data).hexdigest()
            want = str(item.get("sha256") or "")
            if want and got != want:
                return {"ok": False, "error": "插件包校验失败：sha256 与市场清单不一致，"
                        "已放弃预览"}
            _prune_incoming()
            pathlib.Path(INCOMING_DIR).mkdir(parents=True, exist_ok=True)
            fname = "%s-%d.zip" % (name, int(time.time()))
            fpath = pathlib.Path(INCOMING_DIR) / fname
            fpath.write_bytes(data)
            (pathlib.Path(INCOMING_DIR) / (fname + ".json")).write_text(
                json.dumps({"name": name, "sha256": got, "ts": time.time()},
                           ensure_ascii=False), encoding="utf-8")
            pv = preview_from_zip(str(fpath))
            if not pv.get("ok"):
                fpath.unlink(missing_ok=True)   # 预览失败不留下解不开的包
                (pathlib.Path(INCOMING_DIR) / (fname + ".json")).unlink(missing_ok=True)
                return pv
            pv["preview_file"] = fname
            pv["market_version"] = item["version"]
            return pv
        except Exception as e:
            last_err = e
    return {"ok": False, "error": "下载失败：%s" % last_err}


def install_previewed(preview_file):
    """市场安装两步制的第二步：安装此前预览落盘的那一份包。先复核文件字节
    与预览记录一致（sha256 对照边车），再走 install_from_zip（权限/路径/name
    全套校验再来一遍）；成功后清掉这份预览包与边车。保证「预览的包 = 装进去的包」。"""
    fname = pathlib.Path(str(preview_file or "")).name   # 剥掉任何路径成分
    if not fname.endswith(".zip") or fname.startswith("."):
        return {"ok": False, "error": "预览包名非法"}
    fpath = pathlib.Path(INCOMING_DIR) / fname
    meta_p = pathlib.Path(INCOMING_DIR) / (fname + ".json")
    meta = _read_json(str(meta_p)) if meta_p.is_file() else None
    if not fpath.is_file() or not isinstance(meta, dict):
        return {"ok": False, "error": "预览包不存在或已过期，请重新预览"}
    import hashlib as _h
    try:
        got = _h.sha256(fpath.read_bytes()).hexdigest()
    except OSError as e:
        return {"ok": False, "error": repr(e)}
    if got != str(meta.get("sha256") or ""):
        return {"ok": False, "error": "预览包与预览记录不一致，已放弃安装"}
    res = install_from_zip(str(fpath))
    if res.get("ok"):
        fpath.unlink(missing_ok=True)
        meta_p.unlink(missing_ok=True)
    return res


def uninstall(name):
    """卸载用户级插件（内置不可卸载）；同时清掉它的启停与设置。"""
    name = str(name or "")
    if not _safe_name(name):
        return {"ok": False, "error": "插件名非法"}
    dest = pathlib.Path(USER_DIR) / name
    if not dest.is_dir():
        return {"ok": False, "error": "插件不存在或不是用户安装的（内置插件不可卸载）"}
    import shutil as _sh
    _sh.rmtree(dest, ignore_errors=True)
    # 清状态
    try:
        st = _read_json(STATE_PATH) or {}
        changed = False
        if isinstance(st.get("enabled"), dict) and name in st["enabled"]:
            st["enabled"].pop(name)
            changed = True
        if isinstance(st.get("settings"), dict) and name in st["settings"]:
            st["settings"].pop(name)
            changed = True
        if changed:
            pathlib.Path(STATE_PATH).write_text(
                json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    except (OSError, ValueError):
        pass
    return {"ok": True, "name": name}


# ---------------- 插件市场 ----------------

# 官方市场清单：主仓库（已开源）release 资产里的 market.json。
# zip 同 release 资产走 github.com 域（本机直连验证过），镜像兜底 gh-proxy。
# 市场清单文件名带版本：release 资产 CDN 缓存≈永久，clobber 同名文件更新后
# 用户拿到的仍是旧字节——清单内容有变必须换新文件名（market-v3、v4…）
DEFAULT_MARKET_URL = ("https://github.com/Pigeon2333/zcode-qq-bot/"
                      "releases/download/plugins/market-v34.json")
_MARKET_MIRRORS = ("https://gh-proxy.com/" + DEFAULT_MARKET_URL,)
# 插件包下载的兜底：对「插件包地址」加代理前缀（不能复用 _MARKET_MIRRORS——
# 那是市场清单 URL 的代理，拿来下插件包会把 market-vNN.json 当 zip 装）
_ZIP_PROXY_PREFIXES = ("https://gh-proxy.com/",)


def _http_get(url, timeout=20, _hops=0, progress=None):
    """https GET 白名单域（github.com / gh-proxy / raw / release-assets）；
    自动跟随白名单内的 302（release 资产都会 302 到 release-assets 域）。
    progress(done_bytes, total_bytes) 供下载进度展示（total 未知时为 0）。"""
    import http.client
    import urllib.parse
    u = urllib.parse.urlsplit(url)
    host = u.hostname or ""
    if host not in ("github.com", "raw.githubusercontent.com",
                    "objects.githubusercontent.com", "release-assets.githubusercontent.com",
                    "gh-proxy.com", "ghfast.top"):
        raise ValueError("market host not allowed: %s" % host)
    conn = http.client.HTTPSConnection(host, timeout=timeout)
    conn.request("GET", u.path + ("?" + u.query if u.query else ""),
                 headers={"User-Agent": "ZCodeQQBot/1.0"})
    r = conn.getresponse()
    if r.status in (301, 302, 303, 307) and _hops < 3:
        loc = r.getheader("Location") or ""
        r.read()
        conn.close()
        if loc:
            return _http_get(loc, timeout, _hops + 1, progress)
    total = int(r.getheader("Content-Length") or 0)
    chunks = []
    got = 0
    while True:
        b = r.read(65536)
        if not b:
            break
        chunks.append(b)
        got += len(b)
        if progress:
            try:
                progress(got, total)
            except Exception:
                pass
    conn.close()
    if r.status != 200:
        raise RuntimeError("HTTP %s" % r.status)
    return b"".join(chunks)


_MARKET_CACHE = {"ts": 0.0, "data": None}   # 5 分钟缓存（GitHub 拉取 20s+，每次进页面都等太慢）
_MARKET_CACHE_TTL = 300


def market_list(url=None, force=False):
    """拉市场清单：[{"name","version","title","description","zip","size"}]。
    5 分钟内存缓存：首次拉取后缓存，后续秒回；force=True 跳过缓存（安装/更新后用）。"""
    u = url or DEFAULT_MARKET_URL
    if not force and not url and _MARKET_CACHE["data"] \
            and time.time() - _MARKET_CACHE["ts"] < _MARKET_CACHE_TTL:
        return _MARKET_CACHE["data"]
    last_err = None
    for cand in (u,) + tuple(m for m in _MARKET_MIRRORS if m != u):
        try:
            data = _http_get(cand, timeout=30)
            d = json.loads(data.decode("utf-8", "replace"))
            items = d.get("plugins") if isinstance(d, dict) else d
            out = []
            for it in (items or []):
                if not isinstance(it, dict) or not it.get("name") \
                        or not it.get("zip") or not _safe_name(str(it["name"])):
                    continue
                out.append({"name": str(it["name"]),
                            "version": str(it.get("version") or ""),
                            "category": str(it.get("category") or "其他"),
                            "title": str(it.get("title") or it["name"]),
                            "description": str(it.get("description") or ""),
                            "zip": str(it["zip"]),
                            "size": int(it.get("size") or 0),
                            "sha256": str(it.get("sha256") or "").lower()})
            res = {"ok": True, "plugins": out}
            if not url:
                _MARKET_CACHE["ts"] = time.time()
                _MARKET_CACHE["data"] = res
            return res
        except Exception as e:
            last_err = e
    # 全部失败时回落缓存（哪怕过期也比报错好）
    if _MARKET_CACHE["data"]:
        return _MARKET_CACHE["data"]
    return {"ok": False, "error": "市场清单拉取失败：%s" % last_err}


def market_install(name, url=None, progress=None):
    """从市场下载并安装/更新一个插件（sha256 可选校验）。
    progress(phase, pct, msg) 供进度展示。"""
    ml = market_list(url, force=True)   # 安装时跳过缓存（拿最新版本号）
    if not ml.get("ok"):
        return ml
    item = next((p for p in ml["plugins"] if p["name"] == str(name)), None)
    if not item:
        return {"ok": False, "error": "市场里没有这个插件"}
    last_err = None
    for cand in (item["zip"],) + tuple(m + item["zip"] for m in _ZIP_PROXY_PREFIXES):
        fd = None
        try:
            if progress:
                progress("download", 3, "下载 %s（%.1f KB）"
                         % (item["title"] or name, (item.get("size") or 0) / 1024.0))
            def _dl_prog(g, t):
                progress("download",
                         max(3, int(g * 90 / t)) if t else 40,
                         "下载中 %.0f/%s KB"
                         % (g / 1024.0, ("%.0f" % (t / 1024.0)) if t else "?"))
            data = _http_get(cand, timeout=60,
                             progress=_dl_prog if progress else None)
            # 完整性：清单条目带 sha256 时强制校验（当前清单尚未带哈希；发布
            # 流程补上后自动生效）。此前 docstring 写「可选校验」但没有任何校验代码
            _want = str(item.get("sha256") or "")
            if _want:
                import hashlib as _h
                if _h.sha256(data).hexdigest() != _want:
                    return {"ok": False, "error": "插件包校验失败：sha256 与市场清单不一致，已放弃安装"}
            if progress:
                progress("install", 95, "安装中…")
            import os as _os
            import tempfile as _tf
            fd, tmpname = _tf.mkstemp(suffix=".zip")
            _os.close(fd)  # Windows：先关句柄再交给 zip 读，否则 WinError 32
            pathlib.Path(tmpname).write_bytes(data)
            try:
                res = install_from_zip(tmpname)
                if res.get("ok"):
                    res["market_version"] = item["version"]
                return res
            finally:
                pathlib.Path(tmpname).unlink(missing_ok=True)
        except Exception as e:
            last_err = e
    return {"ok": False, "error": "下载失败：%s" % last_err}
