# -*- coding: utf-8 -*-
"""冒烟：工具循环总开关（reply_config.tool_loop_enabled）默认开（2026-12-03 裁决）。

覆盖：
  a. 缺键（文件缺失 / 空 dict）→ A._tool_loop_on() 为 True；
  b. 显式 False → False；显式 True → True；
  c. 坏值 "abc" / 1 / 0 / None / "false" → 一律 True；
  d. GET /api/reply-config（真 UiHandler.do_GET）：缺键回 True，写 False 回 False，坏值回 True；
  e. POST /api/reply-config（真 UiHandler.do_POST）：传 0 落盘 False、读为关；传 1 落盘 True、读为开；
  f. 界面源码：stToolLoop 含「默认开启。」、不含「默认关闭。」；复选框仍由 rv.tool_loop_enabled 控制；
  g. 提示词层面：主人消息、缺键 → build_messages system 含 "[TOOL]" 用法说明；显式 False → 不含；
  h. 默认开在两处旧入口的后果：h1 _handle_devctrl 关键词旧入口不触发；h2 旧 [GADMIN] 标记交工具循环（AGENT_GADMIN_VIA_TOOL）且旧分发不执行。

离线、不联网、隔离临时数据目录（import 前设置 QQBOT_DATA_DIR）、跑完自删。
用法：PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8 python BOT_REPORTS/_smoke_toolloop_default.py
"""
import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 隔离临时数据目录（必须在 import 被测模块之前生效）
_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_toolloop_default_iso_")
os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402
import qq_admin_ui as U  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码（页面脚本已抽到 assets/ui-page.js）

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:200] if extra else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)


@contextlib.contextmanager
def patched(obj, **names):
    old = {k: getattr(obj, k) for k in names}
    for k, v in names.items():
        setattr(obj, k, v)
    try:
        yield old
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


RC_PATH = os.path.join(A.DATA_DIR, "reply_config.json")
_RC_PAD = [0]


def remove_reply_cfg():
    try:
        os.remove(RC_PATH)
    except OSError:
        pass


def write_reply_cfg(obj):
    """写 reply_config（递增换行保证 mtime+size 签名必变）。"""
    _RC_PAD[0] += 1
    pathlib.Path(RC_PATH).write_text(
        json.dumps(obj, ensure_ascii=False, indent=2) + ("\n" * _RC_PAD[0]),
        encoding="utf-8")


def ui_call(method, path, body=None):
    """进程内直调真实 UiHandler.do_GET / do_POST，不起 HTTP 服务。"""
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    h.headers = {"Content-Length": str(len(raw))}
    h.rfile = io.BytesIO(raw)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


class NullDaemon(object):
    def history(self, chat_type, chat_id, limit=30):
        return []

    def group_names(self):
        return {}

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False, "error": "smoke: no side effects"}
        return _noop


OWNER_QQ = "10086"


def owner_priv():
    return {
        "id": 1, "ts": 0, "chat_type": "private", "chat_id": OWNER_QQ,
        "chat_name": "主人", "message_id": "m1", "sender_id": OWNER_QQ,
        "sender_name": "主人", "triggered": True, "trigger_reason": "chat",
        "text": "帮我查一下", "at_me": False, "at_users": [], "image_urls": [],
        "has_reply": False, "reply_to": None, "reply_text": "",
        "face_count": 0, "has_record": False, "reply_id": "",
        "record_file": "", "record_url": "", "forward_lines": [],
    }


def main():
    A.out = lambda line: None
    A.log_usage = lambda *x, **k: None
    A._log_context_dump = lambda *x, **k: None
    A.PLUGIN_HOST.on_message_all = lambda msg: None

    # ---- a. 缺键 → _tool_loop_on() 为 True ----
    remove_reply_cfg()
    chk("D1a 配置文件缺失：_tool_loop_on() 为 True", A._tool_loop_on() is True, A._tool_loop_on())
    write_reply_cfg({})
    chk("D1b 配置文件缺键({})：_tool_loop_on() 为 True", A._tool_loop_on() is True, A._tool_loop_on())

    # ---- b. 显式 False → False；显式 True → True ----
    write_reply_cfg({"tool_loop_enabled": False})
    chk("D2a 显式 False：_tool_loop_on() 为 False", A._tool_loop_on() is False, A._tool_loop_on())
    write_reply_cfg({"tool_loop_enabled": True})
    chk("D2b 显式 True：_tool_loop_on() 为 True", A._tool_loop_on() is True, A._tool_loop_on())

    # ---- c. 坏值一律按默认＝True ----
    for idx, bad in enumerate(("abc", 1, 0, None, "false"), 1):
        write_reply_cfg({"tool_loop_enabled": bad})
        got = A._tool_loop_on()
        chk("D3_%d 坏值 %r：_tool_loop_on() 为 True" % (idx, bad), got is True, got)

    # ---- d. GET /api/reply-config（真 UiHandler.do_GET）----
    remove_reply_cfg()
    r_miss = ui_call("do_GET", "/api/reply-config")
    chk("D4a GET 文件缺失缺键：回 tool_loop_enabled=True",
        len(r_miss) == 1 and r_miss[0][0] == 200
        and r_miss[0][1].get("tool_loop_enabled") is True, r_miss)
    write_reply_cfg({})
    r_empty = ui_call("do_GET", "/api/reply-config")
    chk("D4b GET 空 dict 缺键：回 tool_loop_enabled=True",
        len(r_empty) == 1 and r_empty[0][0] == 200
        and r_empty[0][1].get("tool_loop_enabled") is True, r_empty)
    write_reply_cfg({"tool_loop_enabled": False})
    r_false = ui_call("do_GET", "/api/reply-config")
    chk("D4c GET 显式 False：回 tool_loop_enabled=False",
        len(r_false) == 1 and r_false[0][0] == 200
        and r_false[0][1].get("tool_loop_enabled") is False, r_false)
    for idx, bad in enumerate(("abc", 1, 0, None, "false"), 1):
        write_reply_cfg({"tool_loop_enabled": bad})
        r_bad = ui_call("do_GET", "/api/reply-config")
        val = r_bad[0][1].get("tool_loop_enabled") if r_bad else None
        chk("D4d_%d GET 坏值 %r：回 tool_loop_enabled=True" % (idx, bad),
            val is True, val)

    # ---- e. POST /api/reply-config（真 UiHandler.do_POST）----
    remove_reply_cfg()
    p0 = ui_call("do_POST", "/api/reply-config", {"tool_loop_enabled": 0})
    disk0 = json.loads(pathlib.Path(RC_PATH).read_text(encoding="utf-8"))
    g0 = ui_call("do_GET", "/api/reply-config")
    chk("D5a POST 传 0：ok=True、落盘 False、GET 回 False、_tool_loop_on()=False",
        p0 and p0[0][0] == 200 and p0[0][1].get("ok") is True
        and disk0.get("tool_loop_enabled") is False
        and g0[0][1].get("tool_loop_enabled") is False
        and A._tool_loop_on() is False,
        (p0, disk0.get("tool_loop_enabled"), A._tool_loop_on()))

    p1 = ui_call("do_POST", "/api/reply-config", {"tool_loop_enabled": 1})
    disk1 = json.loads(pathlib.Path(RC_PATH).read_text(encoding="utf-8"))
    g1 = ui_call("do_GET", "/api/reply-config")
    chk("D5b POST 传 1：ok=True、落盘 True、GET 回 True、_tool_loop_on()=True",
        p1 and p1[0][0] == 200 and p1[0][1].get("ok") is True
        and disk1.get("tool_loop_enabled") is True
        and g1[0][1].get("tool_loop_enabled") is True
        and A._tool_loop_on() is True,
        (p1, disk1.get("tool_loop_enabled"), A._tool_loop_on()))

    # ---- f. 界面源码：stToolLoop 文案与复选框绑定 ----
    ui_src = _ui_page.ui_source()  # WP-36：单文件形态（已归一 LF）
    m_fn = re.search(r"function stToolLoop\(rv\)\{.*?\n\s*</div>`\}", ui_src, re.S)
    fn_body = m_fn.group(0) if m_fn else ""
    chk("D6a 界面源码 stToolLoop 含「默认开启。」且不含「默认关闭。」",
        bool(fn_body) and ("默认开启。" in fn_body) and ("默认关闭。" not in fn_body),
        fn_body[:240])
    chk("D6b 界面源码 stToolLoop 复选框仍由 rv.tool_loop_enabled 控制",
        bool(fn_body)
        and "${rv.tool_loop_enabled?'checked':''}" in fn_body
        and "saveKVLoad('/api/reply-config',{tool_loop_enabled:this.checked?1:0}" in fn_body,
        fn_body[:360])

    # ---- g. 提示词层面：主人消息缺键含 [TOOL] 用法说明；显式 False 不含 ----
    daemon = NullDaemon()
    usage_note = A._TOOL_USAGE_NOTE
    for v2 in (False, True):
        remove_reply_cfg()
        with patched(A, PROMPT_V2_FORCE=v2, owner_qq=lambda: OWNER_QQ):
            msgs_def, _ = A.build_messages(daemon, owner_priv(), ctx_k=32)
        sys_def = msgs_def[0]["content"]
        chk("D7a v%d 主人消息+缺键：system 含 [TOOL] 用法说明" % v2,
            "[TOOL]" in sys_def and usage_note in sys_def,
            "has_TOOL=%s" % ("[TOOL]" in sys_def))

        write_reply_cfg({"tool_loop_enabled": False})
        with patched(A, PROMPT_V2_FORCE=v2, owner_qq=lambda: OWNER_QQ):
            msgs_off, _ = A.build_messages(daemon, owner_priv(), ctx_k=32)
        sys_off = msgs_off[0]["content"]
        chk("D7b v%d 主人消息+显式 False：system 不含 [TOOL] 用法说明" % v2,
            "[TOOL]" not in sys_off and usage_note not in sys_off,
            "has_TOOL=%s" % ("[TOOL]" in sys_off))

    # ---- h. 默认开在两处旧入口的后果（真函数 + 隔离目录）----
    # h1：缺键、设备操控开、主人私聊发「设备操控」、二次验证关 → 不进旧入口
    remove_reply_cfg()
    _old_auth_until = A._DEVCTRL_AUTH.get("ok_until", 0.0)
    _old_ask_until = A._DEVCTRL_ASK.get("until", 0.0)
    try:
        A._DEVCTRL_AUTH["ok_until"] = 0.0
        A._DEVCTRL_ASK["until"] = 0.0
        dm_h1 = NullDaemon()
        sent_h1, loops_h1 = [], []
        dm_h1.send = lambda ct, cid, texts, reply_message_id=None: sent_h1.append(list(texts))
        msg_h1 = owner_priv()
        msg_h1["text"] = "设备操控"
        with patched(A, _device_ctrl_enabled=lambda: True,
                     owner_qq=lambda: OWNER_QQ,
                     cfg_2fa_on=lambda: False,
                     devctrl_agent_loop=lambda d, m, r, f: loops_h1.append(str(m.get("text")))):
            handled_h1 = A._handle_devctrl(dm_h1, msg_h1)
        ok_until_h1 = A._DEVCTRL_AUTH["ok_until"]
    finally:
        A._DEVCTRL_AUTH["ok_until"] = _old_auth_until
        A._DEVCTRL_ASK["until"] = _old_ask_until
    chk("D8a(h1) 缺键+设备操控开+主人私聊「设备操控」+二次验证关：_handle_devctrl 返回 False、不写授权窗口、不发消息",
        handled_h1 is False and ok_until_h1 == 0.0 and sent_h1 == [] and loops_h1 == [],
        (handled_h1, ok_until_h1, sent_h1, loops_h1))

    # h2：缺键、主人消息、对话群管开、模型回复带旧 [GADMIN] 标记 → AGENT_GADMIN_VIA_TOOL、旧分发不执行
    remove_reply_cfg()
    dm_h2 = NullDaemon()
    sent_h2, execs_h2, logs_h2 = [], [], []
    dm_h2.send = lambda ct, cid, texts, reply_message_id=None: sent_h2.append(list(texts))
    dm_h2.ack = lambda ids: None
    dm_h2.gadmin_exec = lambda *a, **k: (execs_h2.append(a) or {"ok": True, "detail": "办好了"})
    _old_host_dm = getattr(A.PLUGIN_HOST, "daemon", None)
    A.PLUGIN_HOST.daemon = dm_h2
    msg_h2 = owner_priv()
    msg_h2.update({
        "id": 902, "chat_type": "group", "chat_id": "555001", "chat_name": "冒烟群",
        "message_id": "h2", "text": "帮我把小明禁言5分钟", "at_me": True,
        "trigger_reason": "at",
    })
    reply_h2 = "好的，马上处理[GADMIN] 禁言|群=555001|人=小明|分钟=5"
    try:
        with patched(A, out=lambda line: logs_h2.append(str(line)),
                     PROMPT_V2_FORCE=True, REPLY_V2_FORCE=False,
                     REPLY_JSON_FORCE=False, REACT_ONLY_FORCE=False,
                     call_glm_with_fallback=lambda ms, t="", budget_sec=200, **kwargs: ("mx", reply_h2),
                     vision_enabled=lambda: False,
                     chat_anti_interrupt_enabled=lambda: True,
                     lean_ctx_on=lambda: True,
                     _cap_chat_allowed=lambda ct, cid: False,
                     owner_qq=lambda: OWNER_QQ,
                     _gadmin_chat_enabled=lambda: True):
            A.process(dm_h2, msg_h2)
    finally:
        A.PLUGIN_HOST.daemon = _old_host_dm
    glogs_h2 = [x for x in logs_h2 if x.startswith("AGENT_GADMIN")]
    chk("D8b(h2) 缺键+主人+群管开+旧 [GADMIN] 标记：日志有 AGENT_GADMIN_VIA_TOOL、旧分发未执行",
        any("AGENT_GADMIN_VIA_TOOL" in x for x in glogs_h2) and execs_h2 == [],
        (glogs_h2, execs_h2, sent_h2))

    print("SUMMARY: %d passed, %d failed" % (n_pass, len(fails)))
    return 1 if fails else 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        for _h in list(A._usage_log.handlers):
            try:
                _h.close()
            except Exception:
                pass
            A._usage_log.removeHandler(_h)
        shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)
    sys.exit(rc)
