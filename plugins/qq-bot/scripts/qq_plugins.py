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
import sys
import threading
import time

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
_PERM_DENY_LOGGED = set()   # {(插件名, 方法名)}：同一插件同一方法只打一行 DENY 日志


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

    def __init__(self, host, name, perms=None):
        self._host = host
        self.name = name
        self._perms = perms or None   # parse_permissions 的结果；None=旧调用形态全放行
        self._windows = {}

    def _guard(self, method):
        """按清单声明拦受强制接口：声明了才放行。隐含允许（log/store/load/
        setting）与清单没声明 permissions 的插件（向后兼容）一律放行。"""
        pp = self._perms
        if not isinstance(pp, dict) or not pp.get("declared"):
            return
        pid = _METHOD_PERM.get(method)
        if pid is None or pid in pp.get("enforced", ()):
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
        daemon = self._host.daemon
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

    def send_image(self, chat_type, chat_id, file_path, caption=None):
        """以机器人身份发图片（文件须在数据目录约定子目录：cache/images、
        images、stickers）。"""
        self._guard("send_image")
        daemon = self._host.daemon
        if daemon is None:
            raise RuntimeError("发送通道未就绪")
        if chat_type not in ("group", "private"):
            raise ValueError("chat_type 必须是 group/private")
        return daemon.send_image(chat_type, str(chat_id), file_path, caption=caption)

    def send_voice(self, chat_type, chat_id, file_path, text=""):
        """以机器人身份发语音（文件须在数据目录 cache/tts 之下）。
        text = 这条语音说的话（可选，写进会话历史，模型才知道自己说了什么）。"""
        self._guard("send_voice")
        daemon = self._host.daemon
        if daemon is None:
            raise RuntimeError("发送通道未就绪")
        if chat_type not in ("group", "private"):
            raise ValueError("chat_type 必须是 group/private")
        return daemon.send_record(chat_type, str(chat_id), file_path,
                                  text=str(text or ""))

    def set_msg_reaction(self, message_id, emoji_id, on=True):
        """给一条消息打/撤表情回应（0.5.14+ 宿主）。
        message_id=OneBot 消息 id；emoji_id=QQ 系统表情编号字符串
        （129=赞 4=得意 2=可爱 5=流泪 8=睡 63=吃瓜 74=狗头…）。"""
        self._guard("set_msg_reaction")
        daemon = self._host.daemon
        fn = getattr(daemon, "set_msg_reaction", None) if daemon else None
        if fn is None:
            return {"ok": False, "error": "需要 0.5.14 及以上版本的应用"}
        ok, detail = fn(str(message_id or ""), str(emoji_id or ""), bool(on))
        return {"ok": bool(ok), "detail": detail}

    def get_voice_file(self, message_id):
        """把一条消息里的语音转成 mp3 落到数据目录，返回 {ok, path}。
        需要 0.5.14+ 宿主（旧版返回可读错误）。翻唱/语音理解类插件的数据入口。
        转码由 NapCat 完成，插件无需自己解 silk/amr。"""
        self._guard("get_voice_file")
        daemon = self._host.daemon
        fn = getattr(daemon, "get_voice_file", None) if daemon else None
        if fn is None:
            return {"ok": False, "error": "需要 0.5.14 及以上版本的应用"}
        return fn(str(message_id or ""))

    def set_qq_status(self, kind):
        """设置机器人 QQ 在线状态（0.5.11+ 宿主）。
        kind：online 在线 / away 离开 / busy 忙碌 / dnd 请勿打扰 / qme Q我吧 /
        invisible 隐身；扩展状态 sleep 睡觉中 / study 学习中 / work 搬砖中 /
        fish 摸鱼中 / song 听歌中 / drama 追剧中 / stayup 熬夜中 / emo emo中 /
        love 恋爱中 / boring 无聊中 / energy 元气满满 / lucky 好运锦鲤。"""
        self._guard("set_qq_status")
        daemon = self._host.daemon
        fn = getattr(daemon, "set_qq_status", None) if daemon else None
        if fn is None:
            return {"ok": False, "error": "需要 0.5.11 及以上版本的应用"}
        r = fn(str(kind))
        return {"ok": bool(r.get("ok")), "error": str(r.get("detail") or "")[:120]}

    def set_typing(self, user_id, on=True):
        """在对方（私聊）聊天栏显示/取消「正在输入…」（0.5.11+ 宿主）。"""
        self._guard("set_typing")
        daemon = self._host.daemon
        fn = getattr(daemon, "set_typing", None) if daemon else None
        if fn is None:
            return {"ok": False, "error": "需要 0.5.11 及以上版本的应用"}
        r = fn(str(user_id), bool(on))
        return {"ok": bool(r.get("ok")), "error": str(r.get("detail") or "")[:120]}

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


_ACTIVE_HOST = None   # agent 进程里最近一次 load_all 的宿主（plugin-call 端点用）


class PluginHost:
    def __init__(self, log_fn=None):
        self.hooks = {}          # name -> {"tick": fn, "inject": fn}
        self.routes = {}         # name -> {method: fn}  插件自定义端点
        self.manifests = {}      # name -> manifest dict
        self.daemon = None       # agent 连接的 DaemonClient（api.send 走它）
        self._log_fn = log_fn or (lambda m: print(m, flush=True))
        self._state_mtime = 0.0
        self._state_cache = {}
        self._loaded_names = set()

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
        """扫描并加载所有启用插件的钩子。重复调用安全（先卸载再装）。"""
        global _ACTIVE_HOST
        _ACTIVE_HOST = self
        self.hooks = {}
        self.routes = {}       # 热重载后旧 route 注册失效，重新收集
        self.manifests = {}
        loaded, skipped, migrated = [], [], []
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

    def inject_all(self, chat_type, chat_id, sender_id=None, sender_name=None):
        """汇总所有启用插件的上下文注入块。
        sender_id/name 可选：有发言者上下文时传入（member_profiles 等插件用）；
        不支持 kwarg 的旧式注入函数按 (ct, cid) 调用（兼容）。"""
        out = []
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
                    out.append(s.strip())
            except Exception as e:
                self.log("PLUGIN_INJECT_FAIL %s %r" % (name, e))
        return "\n".join(out)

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

    def has_observers(self):
        """是否有插件注册了全量观察（没有则 agent 跳过 /observe 拉取，零开销）。"""
        return any(h.get("observe") for h in self.hooks.values())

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


# ---------------- 安装 / 卸载 / 预览 ----------------

def _unzip_to_temp(zip_path, tmp):
    """zip 安全解包（zip 内路径逐条校验：禁绝对路径/../盘符、只允许安全字符集）
    + 定位 manifest（根或单层子目录）。安装与预览共用；错误串是对外文案，别改。
    返回 (错误串或 None, manifest 所在目录)。"""
    import re as _re
    import zipfile
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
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
            return ("包里找不到 manifest.json（应为一个插件文件夹打包）", None)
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
                      "releases/download/plugins/market-v33.json")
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
