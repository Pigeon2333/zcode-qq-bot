#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_plugin_proto.py — 插件沙箱 RPC 线路协议（agent 侧与宿主进程共用）

一行一条消息、UTF-8、JSON（json.dumps: ensure_ascii=False、紧凑分隔符）：
  请求   {"k":"req","id":N,"m":"方法","a":{具名参数}}
  应答   {"k":"res","id":N,"ok":true,"r":…}
         {"k":"res","id":N,"ok":false,"e":{"t":"类型","m":"说明"}}
  通知   {"k":"ntf","n":"名字","a":{…}}（不等回）
反向请求（宿主→agent，即 agent 收到的 req）多带一个字段 "p":"<插件名>"。

通道是子进程的 stdin / stdout（不开端口；管道断＝对方没了）。id 按方向
各自递增；宿主重启后旧 id 一律作废，挂起的请求全部以 down 结束。

本模块是纯函数与常量，两边共用：不 import 任何 qq_* 模块，只用标准库。
"""

import json

# 单行上限：一行 JSON 超过 8 MB 按协议错误处理（视同宿主故障）
LINE_MAX = 8 * 1024 * 1024

# 错误类型（res.ok=false 的 e.t 取值）：
#   timeout 调用超时 / denied 权限没声明 / noent 方法或插件不存在 /
#   remote  对端异常（异常类名＋说明） / down  宿主没在跑或正在启动 /
#   proto   协议错误
ERR_TYPES = ("timeout", "denied", "noent", "remote", "down", "proto")

# ---- 共用的三张表（D2 接线用，本单先定义好） ----

# 动作类方法 → 受强制权限 ID（None＝隐含允许）。键覆盖 PluginAPI 的全部
# 动作类方法＋21.2 新增的六个（owner_qq/call_model/history/group_names/
# search_web/enabled_groups）＋P-2b 的 persona_info。注册类方法（on_tick/
# every/inject_context/on_message/on_observe/route）不在此表——它们留在
# 宿主进程本地登记，不产生反向请求（受强制权限在 REGISTER_PERMS）。
API_PERMS = {
    "send":             "message.send",
    "send_image":       "message.send",
    "send_voice":       "message.send",
    "set_msg_reaction": "message.react",
    "get_voice_file":   "voice.read",
    "set_qq_status":    "presence.set",
    "set_typing":       "presence.set",
    "store":            None,
    "load":             None,
    "setting":          None,
    "log":              None,
    "owner_qq":         None,
    "call_model":       "model.call",
    "history":          "history.read",
    "group_names":      "history.read",
    "search_web":       "network",
    "enabled_groups":   "history.read",
    "persona_info":     "persona.read",
}

# 注册类方法 → 受强制权限 ID。注册在宿主进程本地完成、不经过 agent，
# 所以沙箱里注册钩子的权限检查放在宿主加载时做（qq_plugin_host 按
# 本表查 perm_allowed；同进程模式由 qq_plugins.PluginAPI._guard 查
# 自己的 _METHOD_PERM，两边按同一份清单对齐）。
REGISTER_PERMS = {
    "on_tick":         "hooks.tick",
    "every":           "hooks.tick",
    "inject_context":  "context.inject",
    "on_message":      "hooks.message",
    "on_observe":      "hooks.message",
    "route":           "http.route",
}


def perm_allowed(pp, pid):
    """统一放行判定（两个进程共用）：pid 为 None → True（隐含允许）；
    pp 不是 dict 或没声明 permissions → False；否则 → pid 在声明集合里。
    「声明集合」＝enforced ∪ advisory：model.call / history.read / network
    在 PERM_TABLE 里是仅告知（parse_permissions 之后落 advisory），沙箱经
    反向执行器强制它们时按「声明了就用得了」判——enforced 与 advisory
    两集合不相交（一个 ID 只落一边），其余方法的行为不受影响。
    注意：沙箱规则是「标了 sandbox 的插件必须声明 permissions，没声明＝
    什么都没声明（连注册钩子都不行）」，同进程的旧规则是「没声明全放行」
    ——两种模式在这一点上故意不同（设计 21.5 第 1 条）。"""
    if pid is None:
        return True
    if not isinstance(pp, dict) or not pp.get("declared"):
        return False
    return pid in (pp.get("enforced") or ()) or \
        pid in (pp.get("advisory") or ())

# daemon 代理（宿主里 tick 回调收到的参数）的方法白名单 → 权限 ID。
# 白名单之外的方法一律 AttributeError，插件拿不到全量 daemon。
DAEMON_ALLOW = {
    "history":          "history.read",
    "send":             "message.send",
    "send_image":       "message.send",
    "send_voice":       "message.send",
    "send_record":      "message.send",
    "set_msg_reaction": "message.react",
    "get_voice_file":   "voice.read",
    "set_qq_status":    "presence.set",
    "set_typing":       "presence.set",
    "group_names":      "history.read",
}

# agent→宿主 请求的全部方法名（宿主调度分发表；缺一个就是实现漏了）
HOST_METHODS = ("ping", "load", "tick", "inject", "on_message", "observe",
                "route", "call")

# 反向说明字段截断长度（remote 的 m；异常文本可能很长，不该占满管道）
_REMOTE_MSG_MAX = 500


class ProtoError(Exception):
    """协议错误：坏 JSON、缺字段、未知 k、超长行。视同宿主故障。"""


def enc(obj):
    """dict → 一行字节（末尾带 b"\\n"；UTF-8、ensure_ascii=False、紧凑）。"""
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
            .encode("utf-8") + b"\n")


def _need_id(obj):
    v = obj.get("id")
    if isinstance(v, bool) or not isinstance(v, int):
        raise ProtoError("消息缺整数 id（k=%r）" % (obj.get("k"),))


def dec(line):
    """一行字节 → dict。不合法（非 UTF-8 / 坏 JSON / 缺字段 / 未知 k）
    抛 ProtoError，由调用方决定是否视同宿主故障。"""
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ProtoError("一行不是 UTF-8：%s" % e)
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError) as e:
        # 超深嵌套会让 json.loads 抛 RecursionError：同样按协议错误处理
        #（调用方只见 ProtoError，宿主读线程才能干净退出而非裸死）
        raise ProtoError("坏 JSON：%s" % e)
    if not isinstance(obj, dict):
        raise ProtoError("消息不是 JSON 对象")
    k = obj.get("k")
    if k == "req":
        _need_id(obj)
        if not isinstance(obj.get("m"), str) or not obj["m"]:
            raise ProtoError("req 缺方法名 m")
        if not isinstance(obj.get("a", {}), dict):
            raise ProtoError("req 的参数 a 不是对象")
    elif k == "res":
        _need_id(obj)
        if not isinstance(obj.get("ok"), bool):
            raise ProtoError("res 缺布尔 ok")
        if obj["ok"] is False:
            e = obj.get("e")
            if not (isinstance(e, dict) and isinstance(e.get("t"), str)):
                raise ProtoError("res 失败应答缺错误对象 e{t,m}")
    elif k == "ntf":
        if not isinstance(obj.get("n"), str) or not obj["n"]:
            raise ProtoError("ntf 缺名字 n")
        if not isinstance(obj.get("a", {}), dict):
            raise ProtoError("ntf 的参数 a 不是对象")
    else:
        raise ProtoError("未知消息类型 k=%r" % (k,))
    return obj


def make_req(id_, m, a, plugin=None):
    """构造请求；plugin 非 None 时带 "p"（反向请求：宿主→agent）。"""
    obj = {"k": "req", "id": int(id_), "m": str(m),
           "a": a if a is not None else {}}
    if plugin is not None:
        obj["p"] = plugin
    return obj


def make_res_ok(id_, r):
    return {"k": "res", "id": int(id_), "ok": True, "r": r}


def make_res_err(id_, t, m):
    return {"k": "res", "id": int(id_), "ok": False,
            "e": {"t": str(t), "m": str(m)}}


def make_ntf(n, a):
    return {"k": "ntf", "n": str(n), "a": a if a is not None else {}}


def remote_error(exc):
    """异常 → 错误对象（t=remote；m=「异常类名: 说明」，说明截 500 字）。
    __str__ / __repr__ 自己会抛的异常也安全：取说明的每一步都兜底，
    实在读不出来就用固定文案，本函数绝不二次抛。"""
    try:
        msg = str(exc)
    except Exception:
        msg = ""
    if not msg:
        try:
            msg = repr(exc)
        except Exception:
            msg = "<异常说明不可读>"
    return {"t": "remote",
            "m": "%s: %s" % (type(exc).__name__, msg[:_REMOTE_MSG_MAX])}


class LineReader:
    """把字节流切成一行一条：按 b"\\n" 切、去掉行尾 b"\\r"，半包留到下次。
    单行（含没等到换行的半包）超过 LINE_MAX 抛 ProtoError。"""

    def __init__(self):
        self._buf = bytearray()

    def feed(self, chunk):
        """喂进一段新收到的字节，返回其中完整的行（list[bytes]，不含 \\n）。"""
        if not chunk:
            return []
        self._buf.extend(chunk)
        out = []
        while True:
            i = self._buf.find(b"\n")
            if i < 0:
                break
            line = bytes(self._buf[:i])
            del self._buf[:i + 1]
            if len(line) > LINE_MAX:
                raise ProtoError("单行超过上限 %d 字节" % LINE_MAX)
            out.append(line[:-1] if line.endswith(b"\r") else line)
        if len(self._buf) > LINE_MAX:
            raise ProtoError("单行超过上限 %d 字节" % LINE_MAX)
        return out
