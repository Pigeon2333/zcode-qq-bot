# -*- coding: utf-8 -*-
"""冒烟：PP-3b「读 ZCode 项目上下文」接线（设置/页面端点/工具/自动索引/内容隔离）。

全程合成：ZCode 根与 SQLite 库照 _smoke_zcode_ctx.py 的造法建在系统临时目录；
机器人数据目录用 QQBOT_DATA_DIR 指到一次性临时目录（import 之前生效）——
不碰真实的 ~/.zcode、不读不写 ~/.zcode-qq-bot/、不联网、不启停进程、不发消息；
测试数据全部虚构。跑完 atexit 清掉临时目录。

场景（对齐派单 §7 验收清单）：
  A 设置：11 个键全部登记在位（默认值逐键断言）；管理台保存→磁盘回读一致→
      GET 回读一致；联动总开关关着时三个能力开关视同关（总开关约定）
  B 工具清单：开关关 / 群聊 / 非主人 → 清单里没有 zcode_*；主人私聊且开关开
      → 有；三个开关各自独立（只开 memory 时 sess/write 不进清单）
  C 运行层：群聊 / 非主人私聊直接调运行函数 → 拒绝且模块没被调（桩证明）；
      句柄不在允许范围 → 拒绝；开关关 → 如实拒绝文案
  D 强制确认：tool_confirm_write 关着时 zcode_mem_add 仍然先复述（confirm="always"）；
      主人确认后续跑执行恰好一次；别的 write 级工具 confirm_write 关着时直接执行（不变）
  E 自动带索引：主人/私聊/memory/auto_index/默认项目五个条件各缺一次 →
      提示词与全关基线逐字节相同（归一化时间与实时行后）；全满足 → 含索引行
      与句柄行、索引部分 ≤ 预算；预算极小时只留放得下的行并如实注明截断
  F 内容隔离：一轮里调过 zcode_* 工具 → 本轮 [记忆] 不入库、自进化 tick 与
      接续观察都不登记、画像文件不动；主人看到的回复照常发送（对照：不带
      zcode 工具的普通轮 [记忆] 照常入库——证明测试本身能探测到写入）
  G 端点：POST 可用（projects / sessions，sessions 端点在开关关着时也能用）；
      GET 404；无令牌 / 错令牌 401；不在允许范围的项目拒绝
  H 模块小补丁：关键词命中后的值部去空格并接 ≥20 位命中；普通英文长句不误伤；
      恰好 8000 分片的完整会话 truncated=False（8001 行才 True）
  I 日志卫生：全程收集的日志行不含任何测试正文（记忆正文 / 会话正文）
  J README：新增小节存在、写明三个开关默认关与只在主人私聊；不出现厂商/模型名

用法：PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8 python BOT_REPORTS/_smoke_zcode_wire.py
"""
import atexit
import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# ---------------- 合成环境（系统临时目录；import 被测模块之前生效） ----------------

BASE = tempfile.mkdtemp(prefix="zcode_ctx_wire_smoke_")
ROOT = os.path.join(BASE, "cli")                 # 合成 ZCode 根（=<zcode_ctx_root>）
BOT_DATA = os.path.join(BASE, "botdata")         # 机器人数据目录（QQBOT_DATA_DIR）
os.environ["QQBOT_DATA_DIR"] = BOT_DATA
os.makedirs(os.path.join(ROOT, "db"))
os.makedirs(BOT_DATA)
atexit.register(lambda: shutil.rmtree(BASE, ignore_errors=True))

import qq_common as C  # noqa: E402
import qq_zcode_ctx as ZC  # noqa: E402

PROJ_ROOT = os.path.join(ROOT, "memories", "projects")

# 项目 alpha：有记忆（索引 + 条目）与两个顶层会话
WS_ALPHA = os.path.join(BASE, "ws-alpha")
os.makedirs(WS_ALPHA)
KEY_ALPHA = ZC._norm_win_path(WS_ALPHA)
HDL_ALPHA = ZC._mem_dir_name(KEY_ALPHA)          # 句柄（模型看到的项目名）
MEM_ALPHA = os.path.join(PROJ_ROOT, HDL_ALPHA, "memory")
os.makedirs(MEM_ALPHA)

# 哨兵（全部虚构；I 组日志卫生对它们断言）
IDX_LINE = "- [Deploy Checklist](deploy-checklist.md) — 部署清单要求先跑冒烟（索引行）"
IDX_LINE2 = "- [Rollback Drill](rollback-drill.md) — 回滚演练记录（第二条索引行）"
ENTRY_BODY = "部署清单要求先跑冒烟再回滚，回滚脚本每周演练一次。"
SESS_TEXT = "合成会话正文：数据库迁移已完成。"
SENTINELS = [IDX_LINE, IDX_LINE2, ENTRY_BODY, SESS_TEXT,
             "部署清单要求先跑冒烟", "回滚脚本每周演练", "数据库迁移已完成",
             "回滚演练记录"]

with open(os.path.join(MEM_ALPHA, "MEMORY.md"), "w", encoding="utf-8",
          newline="") as f:
    f.write("# Alpha\n\n" + IDX_LINE + "\n" + IDX_LINE2 + "\n")
with open(os.path.join(MEM_ALPHA, "deploy-checklist.md"), "w", encoding="utf-8",
          newline="") as f:
    f.write("---\nname: Deploy Checklist\ndescription: 部署步骤索引\n"
            "metadata:\n  type: project\n---\n\n" + ENTRY_BODY + "\n")
# A 组用：超过旧回喂上限（2000 字）的长条目（纯占位正文，不是哨兵）。
# 长度刻意取 3240：3300 工具预算内装得下它、再叠一条短条目就超——钉「部分
# 成功＋模块截断说明」的路径（cost = len(body)+len(desc)+16）。
_BIG_FILL = "这是一句用来撑长度的占位正文。" * 216       # 15 字 × 216 = 3240
with open(os.path.join(MEM_ALPHA, "big-note.md"), "w", encoding="utf-8",
          newline="") as f:
    f.write("---\nname: Big Note\ndescription: 长条目\n---\n\n" + _BIG_FILL + "\n")

# 对不上推导的孤立目录（管理台应显示「未识别来源」）
os.makedirs(os.path.join(PROJ_ROOT, "orphan-0123456789abcdef", "memory"))

# 合成会话库
DB_PATH = os.path.join(ROOT, "db", "db.sqlite")
conn = sqlite3.connect(DB_PATH)
conn.executescript("""
CREATE TABLE session (
    id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT, title TEXT,
    time_created INTEGER, time_deleted INTEGER);
CREATE TABLE message (
    id TEXT PRIMARY KEY, session_id TEXT, sequence INTEGER,
    time_created INTEGER, data TEXT);
CREATE TABLE part (
    id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, sequence INTEGER,
    time_created INTEGER, data TEXT);
""")
conn.executemany("INSERT INTO session VALUES (?,?,?,?,?,?)", [
    ("sess_top1", None, WS_ALPHA, "顶层会话一", 1000, None),
    ("sess_top2", None, WS_ALPHA, "顶层会话二", 2000, None),
    ("sess_child", "sess_top1", WS_ALPHA, "子会话", 1500, None),
])
conn.executemany("INSERT INTO message VALUES (?,?,?,?,?)", [
    ("m1", "sess_top1", 1, 100, json.dumps({"role": "user"})),
    ("m2", "sess_top1", 2, 200, json.dumps({"role": "assistant"})),
    ("m3", "sess_top2", 1, 300, json.dumps({"role": "user"})),
])
conn.executemany("INSERT INTO part VALUES (?,?,?,?,?,?)", [
    ("p1", "sess_top1", "m1", 1, 0, json.dumps({"type": "text", "text": SESS_TEXT},
                                               ensure_ascii=False)),
    ("p2", "sess_top1", "m2", 1, 0, json.dumps({"type": "text",
                                                "text": "合成回复句子，占位。"},
                                               ensure_ascii=False)),
    ("p3", "sess_top2", "m3", 1, 0, json.dumps({"type": "text",
                                                "text": "另一会话占位句。"},
                                               ensure_ascii=False)),
])
# H4 用：恰好 8000 个 text 分片的会话（完整）与 8001 分片的会话（超一行）
conn.executemany("INSERT INTO session VALUES (?,?,?,?,?,?)", [
    ("sess_exact", None, WS_ALPHA, "恰好八千分片", 3000, None),
    ("sess_over", None, WS_ALPHA, "超一行分片", 3100, None),
])
big_msg, big_part = [], []


def _bulk(sess, n_msg, extra_one=False):
    n_part = 0
    for i in range(1, n_msg + 1):
        mid = "%s_m%d" % (sess, i)
        big_msg.append((mid, sess, i, 3000 + i,
                        json.dumps({"role": "user" if i % 2 else "assistant"})))
        for j in (1, 2):
            big_part.append(("%s_p%d_%d" % (sess, i, j), sess, mid, j, 0,
                             json.dumps({"type": "text", "text": "占位%d" % i})))
            n_part += 1
    if extra_one:
        mid = "%s_mx" % sess
        big_msg.append((mid, sess, n_msg + 1, 3000 + n_msg + 1,
                        json.dumps({"role": "user"})))
        big_part.append(("%s_px" % sess, sess, mid, 1, 0,
                         json.dumps({"type": "text", "text": "多出来的一行"})))
        n_part += 1
    return n_part


n_exact = _bulk("sess_exact", 4000)                     # 4000×2 = 8000 恰好
n_over = _bulk("sess_over", 4000, extra_one=True)       # 8001
conn.executemany("INSERT INTO message VALUES (?,?,?,?,?)", big_msg)
conn.executemany("INSERT INTO part VALUES (?,?,?,?,?,?)", big_part)
conn.commit()
conn.close()

# 不在允许范围的项目（句柄攻击 / 范围外拒绝用）
KEY_OUTSIDE = ZC._norm_win_path(os.path.join(BASE, "ws-outside"))
HDL_OUTSIDE = ZC._mem_dir_name(KEY_OUTSIDE)

# ---------------- 被测模块 ----------------

import qq_admin_ui as U  # noqa: E402
import qq_bot_agent as A  # noqa: E402
import qq_daemon as D  # noqa: E402
import _ui_page  # noqa: E402  WP-36：页面脚本抽到 assets/ui-page.js 后，
# 断言页面文案用「单文件形态」源码（从前 U.PAGE 的值本身就含整段页面脚本）

def _page_src():
    return _ui_page.ui_source()
import qq_evolved  # noqa: E402
import qq_memory  # noqa: E402
import qq_tools as T  # noqa: E402
import qq_tools_builtin as TB  # noqa: E402

fails = []
n_pass = [0]


def chk(name, cond, extra=""):
    n_pass[0] += 1
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:220] if extra else ""))
    if not cond:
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


# app_config / reply_config 都写在隔离数据目录里，load 每次现读（无缓存）

AC_PATH = pathlib.Path(BOT_DATA) / "app_config.json"
_RC_PAD = [0]
RC_PATH = pathlib.Path(BOT_DATA) / "reply_config.json"


def write_app_cfg(obj):
    """把键合并进 app_config.json（照管理台保存的语义：只在 DEFAULT 键内覆盖）。"""
    cur = {}
    if AC_PATH.exists():
        try:
            cur = json.loads(AC_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cur = {}
    cur.update({k: v for k, v in obj.items() if k in C.DEFAULT_CONFIG})
    AC_PATH.write_text(json.dumps(cur, ensure_ascii=False, indent=2),
                       encoding="utf-8")


def write_reply_cfg(obj):
    _RC_PAD[0] += 1
    RC_PATH.write_text(json.dumps(obj, ensure_ascii=False, indent=2)
                       + ("\n" * _RC_PAD[0]), encoding="utf-8")


def app_cfg(**kw):
    """三个能力 + 总开关 + 允许清单的常用底座；kw 覆盖任意键。"""
    base = {"owner_qq": OWNER_QQ,
            "zcode_bridge_enabled": True,
            "zcode_ctx_root": ROOT,
            "zcode_ctx_projects": [KEY_ALPHA],
            "zcode_ctx_default_project": KEY_ALPHA}
    base.update(kw)
    write_app_cfg(base)


OWNER_QQ = "10086"
GRP_ID = "555001"
NOT_OWNER = "99999"

ALOG = []
A.out = lambda line: ALOG.append(str(line))
D.out = lambda line: None
A.log_usage = lambda *a, **k: None
A._log_context_dump = lambda *a, **k: None
A.PLUGIN_HOST.on_message_all = lambda msg: None


def alog_of(tag):
    return [l for l in ALOG if tag in l]


def base_msg(**kw):
    m = {"id": 1, "ts": 0, "chat_type": "group", "chat_id": GRP_ID,
         "chat_name": "冒烟群", "message_id": "m1", "sender_id": NOT_OWNER,
         "sender_name": "小张", "triggered": True, "trigger_reason": "at",
         "text": "在吗", "at_me": True, "at_users": [], "image_urls": [],
         "has_reply": False, "reply_to": None, "reply_text": "",
         "face_count": 0, "has_record": False, "reply_id": "",
         "record_file": "", "record_url": "", "forward_lines": []}
    m.update(kw)
    return m


def owner_priv(**kw):
    return base_msg(chat_type="private", chat_id=OWNER_QQ, chat_name="主人",
                    sender_id=OWNER_QQ, sender_name="主人", at_me=False,
                    trigger_reason="chat", **kw)


class RunDaemon(object):
    """send/history 打桩；其余一切 noop。"""

    def __init__(self, history=None):
        self._history = history or []
        self.acked = []
        self.sent = []
        self.sent_to = []

    def history(self, chat_type, chat_id, limit=30):
        h = self._history
        return h[-limit:] if limit else h

    def group_names(self):
        return {}

    def ack(self, ids):
        self.acked += list(ids)

    def send(self, chat_type, chat_id, texts, reply_message_id=None,
             bypass_dedupe=False):
        self.sent.append(list(texts))
        self.sent_to.append((chat_type, chat_id))
        return {"ok": True, "queued": 1}

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False, "error": "smoke: no side effects"}
        return _noop


# 提示词归一化（照 eval/golden_compare.py 的口径：时间行 / 实时行 / 历史时间）
_TIME_RE = re.compile(r"【当前真实时间：[^】]*】")
_LIVE_RE = re.compile(r"(?m)^- (?:已开机|CPU 占用|内存占用|前台窗口|C盘剩余|电池)[^\n]*$")
_HIST_T_RE = re.compile(r"(?m)^- (?:刚刚|\d+分钟前|\d+小时前|昨天|\d+天前|\d\d:\d\d) ")


def norm_prompt(s):
    s = _TIME_RE.sub("【当前真实时间：T】", s)
    s = _LIVE_RE.sub("- 【实时状态】", s)
    return _HIST_T_RE.sub("- <时间> ", s)


def build_sys(dm, msg):
    """build_messages 的 system 段（build_messages 返回 (messages, active)）。"""
    msgs, _active = A.build_messages(dm, msg)
    return msgs[0]["content"]


# 登记五个工具（幂等，可重复调）
A._zcode_tools_register()

# =========================== A 设置登记 ===========================

print("-- A 设置登记 --")

_A_KEYS = {
    "zcode_ctx_memory": False, "zcode_ctx_sessions": False,
    "zcode_ctx_write": False, "zcode_ctx_auto_index": True,
    "zcode_ctx_projects": [], "zcode_ctx_session_scope": {},
    "zcode_ctx_default_project": "", "zcode_ctx_root": "",
    "zcode_ctx_read_budget": 3400, "zcode_ctx_write_max": 1500,
    "zcode_ctx_write_daily": 20,
}


def a_defaults():
    bad = {k: C.DEFAULT_CONFIG.get(k) for k in _A_KEYS
           if C.DEFAULT_CONFIG.get(k) != _A_KEYS[k]}
    chk("A1 十一个键全部登记在位、默认值正确（三开关默认关）",
        not bad, bad)


def a_save_readback():
    app_cfg(zcode_ctx_memory=True, zcode_ctx_auto_index=False,
            zcode_ctx_read_budget=1234, zcode_ctx_write_daily=7)
    body = {"zcode_ctx_sessions": True, "zcode_ctx_write": True,
            "zcode_ctx_auto_index": True, "zcode_ctx_projects": [KEY_ALPHA],
            "zcode_ctx_session_scope": {KEY_ALPHA: ["sess_top1"]},
            "zcode_ctx_default_project": KEY_ALPHA, "zcode_ctx_root": ROOT,
            "zcode_ctx_read_budget": 2000, "zcode_ctx_write_max": 800,
            "zcode_ctx_write_daily": 5}
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = "/api/app-config"
    raw = json.dumps(body).encode("utf-8")
    h.headers = {"Content-Length": str(len(raw))}
    h.rfile = io.BytesIO(raw)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    h.do_POST()
    chk("A2a 管理台 POST /api/app-config 保存成功", replies
        and replies[0][0] == 200 and replies[0][1].get("ok") is True,
        replies[:1])
    disk = json.loads(AC_PATH.read_text(encoding="utf-8"))
    got = {k: disk.get(k) for k in body}
    chk("A2b 磁盘回读与保存一致（开关/清单/范围/数值逐键）", got == body,
        {"saved": body, "disk": got})
    h2 = U.UiHandler.__new__(U.UiHandler)
    h2.path = "/api/app-config"
    h2.headers = {}
    replies2 = []
    h2._reply = lambda code, obj: replies2.append((code, obj))
    h2._authed = lambda u, q: True
    h2.do_GET()
    back = replies2[0][1] if replies2 else {}
    got2 = {k: back.get(k) for k in body}
    chk("A3 GET /api/app-config 回读与保存一致", got2 == body,
        {"want": body, "got": got2})
    # 非法值被拒：会话范围的值既不是 null 也不是列表
    r_bad = None
    h3 = U.UiHandler.__new__(U.UiHandler)
    h3.path = "/api/app-config"
    raw3 = json.dumps({"zcode_ctx_session_scope": {KEY_ALPHA: "x"}}).encode("utf-8")
    h3.headers = {"Content-Length": str(len(raw3))}
    h3.rfile = io.BytesIO(raw3)
    h3._reply = lambda code, obj: replies.append((code, obj))
    h3._authed = lambda u, q: True
    h3.do_POST()
    r_bad = replies[-1] if replies else None
    chk("A2c 会话范围的非法值被拒（400，不是静默改写）",
        r_bad is not None and r_bad[0] == 400, r_bad)


def a_master_gate():
    app_cfg(zcode_bridge_enabled=False, zcode_ctx_memory=True,
            zcode_ctx_sessions=True, zcode_ctx_write=True)
    cfg = A._zcode_ctx_cfg()
    chk("A4 联动总开关关着：三个能力开关视同关（cfg getter 同一条路）",
        cfg.get("zcode_ctx_memory") is not True
        and cfg.get("zcode_ctx_sessions") is not True
        and cfg.get("zcode_ctx_write") is not True,
        {k: cfg.get(k) for k in ("zcode_ctx_memory", "zcode_ctx_sessions",
                                 "zcode_ctx_write")})
    app_cfg(zcode_bridge_enabled=True)
    cfg2 = A._zcode_ctx_cfg()
    chk("A4b 总开关开着：三个开关原样透传",
        cfg2.get("zcode_ctx_memory") is True
        and cfg2.get("zcode_ctx_sessions") is True
        and cfg2.get("zcode_ctx_write") is True)


# =========================== B 工具清单 ===========================

print("-- B 工具清单 --")

_ZC_NAMES = ("zcode_mem_find", "zcode_mem_read", "zcode_sess_list",
             "zcode_sess_read", "zcode_mem_add")


def _zc_in(specs):
    return [s.get("name") for s in specs if str(s.get("name")).startswith("zcode_")]


def b_listing():
    app_cfg(zcode_ctx_memory=False, zcode_ctx_sessions=False,
            zcode_ctx_write=False, zcode_ctx_projects=[KEY_ALPHA],
            zcode_ctx_default_project=KEY_ALPHA)
    msg = owner_priv()
    chk("B1 三开关全关：主人私聊清单里没有 zcode_*", _zc_in(A._owner_tool_specs(msg)) == [],
        _zc_in(A._owner_tool_specs(msg)))
    app_cfg(zcode_ctx_memory=True, zcode_ctx_sessions=True, zcode_ctx_write=True)
    got = _zc_in(A._owner_tool_specs(owner_priv()))
    chk("B2 主人私聊且开关开：五个工具都在清单里", sorted(got) == sorted(_ZC_NAMES), got)
    chk("B2b 循环里的 specs 同样可见（_zc_tool_visible）",
        all(A._zc_tool_visible(n, owner_priv()) for n in _ZC_NAMES),
        [n for n in _ZC_NAMES if not A._zc_tool_visible(n, owner_priv())])
    chk("B3 主人的群聊消息：清单里没有 zcode_*（不让模型在群里看见）",
        _zc_in(A._owner_tool_specs(owner_grp_msg())) == [],
        _zc_in(A._owner_tool_specs(owner_grp_msg())))
    chk("B4 非主人私聊：清单里没有 zcode_*（scope=owner + 会话过滤双保险）",
        _zc_in(A._owner_tool_specs(base_msg(chat_type="private",
                                            chat_id=NOT_OWNER, sender_id=NOT_OWNER,
                                            sender_name="路人", trigger_reason="chat"))) == [])
    app_cfg(zcode_ctx_memory=True, zcode_ctx_sessions=False, zcode_ctx_write=False)
    got2 = _zc_in(A._owner_tool_specs(owner_priv()))
    chk("B5 只开 memory：find/read 在、sess/write 不在（独立开关）",
        sorted(got2) == ["zcode_mem_find", "zcode_mem_read"], got2)


def owner_grp_msg():
    return base_msg(sender_id=OWNER_QQ, sender_name="主人")


# =========================== C 运行层 ===========================

print("-- C 运行层 --")

_MODULE_CALLS = []


def _stub_module():
    """把模块三个读函数换成计数桩：运行层不该调模块时计数不增。"""
    def _rec(*a, **k):
        _MODULE_CALLS.append((a, k))
        return []
    return patched(ZC, memory_lookup=_rec, memory_index=_rec,
                   sessions_list=_rec)


def c_run_layer():
    app_cfg(zcode_ctx_memory=True, zcode_ctx_sessions=True, zcode_ctx_write=True)
    grp = owner_grp_msg()
    with _stub_module():
        r = T.run_tool(T.get_tool("zcode_mem_find"),
                       {"query": "部署"}, {"is_owner": True, "daemon": None,
                                           "msg": grp}, {})
    chk("C1 群聊里直接调运行函数：拒绝", r.get("ok") is False, r.get("summary"))
    chk("C1b 群聊拒绝时模块没被调（桩证明）", _MODULE_CALLS == [],
        [str(c)[:80] for c in _MODULE_CALLS])
    _MODULE_CALLS.clear()
    nope = base_msg(chat_type="private", chat_id=NOT_OWNER,
                    sender_id=NOT_OWNER, sender_name="路人",
                    trigger_reason="chat")
    with _stub_module():
        r2 = T.run_tool(T.get_tool("zcode_mem_find"),
                        {"query": "部署"}, {"is_owner": False, "daemon": None,
                                            "msg": nope}, {})
    chk("C2 非主人私聊：拒绝", r2.get("ok") is False, r2.get("summary"))
    chk("C2b 非主人拒绝时模块没被调", _MODULE_CALLS == [])
    _MODULE_CALLS.clear()
    with _stub_module():
        r3 = T.run_tool(T.get_tool("zcode_mem_find"),
                        {"project": HDL_OUTSIDE, "query": "部署"},
                        {"is_owner": True, "daemon": None,
                         "msg": owner_priv()}, {})
    chk("C3 句柄不在允许清单：拒绝", r3.get("ok") is False, r3.get("summary"))
    chk("C3b 范围外拒绝时模块没被调", _MODULE_CALLS == [])
    _MODULE_CALLS.clear()
    r4 = T.run_tool(T.get_tool("zcode_mem_find"), {"query": "部署"},
                    {"is_owner": True, "daemon": None, "msg": owner_priv()}, {})
    chk("C4 主人私聊 + memory 开：找到合成条目（标题回给模型，无正文）",
        r4.get("ok") is True and "Deploy Checklist" in r4.get("summary", "")
        and ENTRY_BODY not in r4.get("summary", ""), r4.get("summary"))
    app_cfg(zcode_ctx_memory=True, zcode_ctx_sessions=False)
    r5 = T.run_tool(T.get_tool("zcode_sess_list"), {"project": HDL_ALPHA},
                    {"is_owner": True, "daemon": None, "msg": owner_priv()}, {})
    chk("C5 sessions 开关关：如实拒绝（「没开」），不调用模块",
        r5.get("ok") is False and "没开" in str(r5.get("summary")), r5.get("summary"))


# =========================== D 强制确认 ===========================

print("-- D 强制确认 --")


def d_confirm():
    app_cfg(zcode_ctx_write=True, zcode_ctx_memory=True, zcode_ctx_sessions=True)
    spec = T.get_tool("zcode_mem_add")
    chk("D1 登记表里带强制确认标记（confirm=always）",
        spec is not None and spec.get("confirm") == "always",
        spec and spec.get("confirm"))
    ctx = {"is_owner": True, "daemon": None, "msg": owner_priv()}
    dec, _reason = T.gate(spec, ctx, {"confirm_write": False})
    chk("D2 tool_confirm_write 关着：zcode_mem_add 仍先复述（decision=confirm）",
        dec == "confirm", dec)
    if T.get_tool("zz_probe_write") is None:
        T.register({
            "name": "zz_probe_write",
            "desc": "冒烟用 write 级工具（无强制确认标记）",
            "params": [{"name": "x", "type": "str", "required": True,
                        "desc": "占位"}],
            "risk": "write", "scope": "owner",
            "returns": "结果",
            "run": lambda d, m, a: "做了",
        })
    dec2, _r2 = T.gate(T.get_tool("zz_probe_write"), ctx,
                       {"confirm_write": False})
    chk("D3 别的 write 级工具 confirm_write 关着仍直接执行（行为不变）",
        dec2 == "run", dec2)
    # 循环级：write 关着也要确认 → 停在 confirm；确认后续跑执行恰好一次
    write_cfg = {"zcode_ctx_root": ROOT, "zcode_ctx_write": True,
                 "zcode_ctx_projects": [KEY_ALPHA]}
    executed = []

    def _run_stub(daemon, msg, args):
        executed.append(dict(args))
        return "已追加"

    with patched(T, _REG=dict(T._REG)):

        class _FakeSpec(dict):
            pass

        fs = _FakeSpec({"name": "zcode_mem_add", "desc": "追加一条",
                        "params": spec["params"], "risk": "write",
                        "scope": "owner", "returns": "结果", "run": _run_stub,
                        "confirm": "always"})
        T._REG["zcode_mem_add"] = fs
        first = ("[TOOL] zcode_mem_add {\"project\": \"%s\", \"name\": \"wire 冒烟条目\","
                 " \"description\": \"接线冒烟\", \"body\": \"确认后写入。\"}" % HDL_ALPHA)
        res = T.tool_loop(lambda hist: "收到。", [T.get_tool("zcode_mem_add")],
                          first, ctx, {"confirm_write": False})
        chk("D4 confirm_write 关着：循环停在复述确认（stop=confirm）",
            res.get("stop") == "confirm" and res.get("pending")
            and executed == [], (res.get("stop"), executed))
        pend = res.get("pending") or []
        res2 = T.tool_loop(lambda hist: "写好了。",
                           [T.get_tool("zcode_mem_add")],
                           res.get("final") or first, ctx,
                           {"confirm_write": False},
                           resume=pend, resume_done=res.get("actions") or [])
        chk("D5 确认后续跑：执行恰好一次（确认过了，不再要确认）",
            len(executed) == 1 and res2.get("stop") == "final",
            (len(executed), res2.get("stop")))
    # 真实写入一遍（走真 spec）：确认语义不变，模块真落盘
    r = T.run_tool(T.get_tool("zcode_mem_add"),
                   {"project": HDL_ALPHA, "name": "wire smoke note",
                    "description": "接线冒烟直跑", "body": "直跑写入正文。"},
                   ctx, {"confirm_write": False, "resume_confirmed": True})
    chk("D6 resume_confirmed=true（确认后闸照过）真实执行：条目落盘",
        r.get("ok") is True and "wire-smoke-note" in str(r.get("summary")),
        r.get("summary"))


# =========================== E 自动带索引 ===========================

print("-- E 自动带索引 --")


def e_auto_index():
    dm = RunDaemon()
    base_cfg = dict(owner_qq=OWNER_QQ, zcode_bridge_enabled=True,
                    zcode_ctx_root=ROOT, zcode_ctx_projects=[KEY_ALPHA],
                    zcode_ctx_default_project=KEY_ALPHA,
                    zcode_ctx_read_budget=6000)
    non_owner = base_msg(chat_type="private", chat_id=NOT_OWNER,
                         sender_id=NOT_OWNER, sender_name="路人",
                         trigger_reason="chat")

    def sys_with(kw, msg, auto):
        write_app_cfg(dict(base_cfg, **kw, zcode_ctx_auto_index=auto))
        return norm_prompt(build_sys(dm, msg))

    # 成对比较：同一份配置、同一个 msg，只切 auto_index。任何注入条件不满足
    # 时，块函数返回空串 → 两份提示词逐字节相同；工具清单不受 auto_index 影响
    # （可见性只看三个能力开关），所以对内不再有别的差异源。
    cases = [
        ("E1 群聊（其余全满足）", dict(zcode_ctx_memory=True), owner_grp_msg()),
        ("E2 非主人私聊", dict(zcode_ctx_memory=True), non_owner),
        ("E3 memory 关", dict(zcode_ctx_memory=False), owner_priv()),
        ("E5 默认项目不在允许范围",
         dict(zcode_ctx_memory=True, zcode_ctx_default_project=KEY_OUTSIDE),
         owner_priv()),
    ]
    for name, kw, msg in cases:
        on = sys_with(kw, msg, True)
        off = sys_with(kw, msg, False)
        chk(name + "：注入条件缺 → 与同配置关掉自动索引逐字节相同", on == off,
            "len on=%d off=%d" % (len(on), len(off)) if on != off else "")
        write_app_cfg(dict(base_cfg, **kw, zcode_ctx_auto_index=True))
        chk(name + "b：块函数直接返回空串",
            A._zcode_ctx_auto_index_block(msg) == "",
            A._zcode_ctx_auto_index_block(msg)[:120])
    # E4 auto_index 关：块函数空串、提示词里没有索引哨兵（注入路径只有这一块）
    write_app_cfg(dict(base_cfg, zcode_ctx_memory=True, zcode_ctx_auto_index=False))
    sys_auto_off = norm_prompt(build_sys(dm, owner_priv()))
    chk("E4 auto_index 关：块函数空串、提示词无索引哨兵",
        A._zcode_ctx_auto_index_block(owner_priv()) == ""
        and IDX_LINE not in sys_auto_off, "")
    # 全满足：与关掉时恰好多出注入块；含索引行与句柄行
    full_on = sys_with(dict(zcode_ctx_memory=True), owner_priv(), True)
    blk = A._zcode_ctx_auto_index_block(owner_priv())   # 此刻配置仍是 auto=开
    full_off = sys_with(dict(zcode_ctx_memory=True), owner_priv(), False)
    chk("E6 全满足：提示词含索引行（哨兵）与项目句柄",
        IDX_LINE in full_on and HDL_ALPHA in full_on, "")
    chk("E6b 与关掉自动索引的差恰好＝注入块（长度差＝块长）",
        full_on != full_off and len(full_on) - len(full_off) == len(blk) and blk,
        (len(full_on), len(full_off), len(blk)))
    chk("E7 注入块带隐私边界文案（只在这次私聊用、不进长期记忆、不在群聊提）",
        ("私聊" in blk and "长期记忆" in blk and "群聊" in blk), "")
    # 预算两档：恰好装一行（第二条放不下 → 如实注明截断）／一行都装不下
    # （整段不注入，与关掉时相同）
    b1 = len(IDX_LINE) + 1
    write_app_cfg(dict(base_cfg, zcode_ctx_memory=True,
                       zcode_ctx_auto_index=True,
                       zcode_ctx_read_budget=b1))
    sys_b1 = norm_prompt(build_sys(dm, owner_priv()))
    chk("E8 预算恰好装第一行：注入该行并如实注明「只取了一部分」",
        IDX_LINE in sys_b1 and "只取了一部分" in sys_b1, "")
    write_app_cfg(dict(base_cfg, zcode_ctx_memory=True,
                       zcode_ctx_auto_index=True,
                       zcode_ctx_read_budget=30))
    sys_b60 = norm_prompt(build_sys(dm, owner_priv()))
    write_app_cfg(dict(base_cfg, zcode_ctx_memory=True,
                       zcode_ctx_read_budget=30, zcode_ctx_auto_index=False))
    sys_b60_off = norm_prompt(build_sys(dm, owner_priv()))
    chk("E8b 预算 30（一行都放不下）：不注入，提示词与关掉时逐字节相同",
        sys_b60 == sys_b60_off, "len=%d/%d %r" % (
            len(sys_b60), len(sys_b60_off),
            next((sys_b60[max(0, i - 60):i + 120] for i in range(min(len(sys_b60), len(sys_b60_off)))
                  if sys_b60[i] != sys_b60_off[i]), "")))
    write_app_cfg(dict(base_cfg, zcode_ctx_memory=True,
                       zcode_ctx_auto_index=True,
                       zcode_ctx_read_budget=6000))
    chk("E9 默认 6000 档：注入块总长 ≤ 预算＋头部开销",
        len(blk) <= 6000 + 600, len(blk))


# =========================== F 内容隔离 ===========================

print("-- F 内容隔离 --")

MEM_STREAM = pathlib.Path(A.MEMORY_STREAM_PATH)
EVOLVED = pathlib.Path(A.EVOLVED_PATH)
PROFILES = pathlib.Path(BOT_DATA) / "member_profiles.json"

PROMPT_FORCE = dict(PROMPT_V2_FORCE=True, REPLY_V2_FORCE=False,
                    REPLY_JSON_FORCE=False, REACT_ONLY_FORCE=False,
                    VCAP_FORCE=False, vision_enabled=lambda: False,
                    web_search_enabled=lambda: False,
                    chat_anti_interrupt_enabled=lambda: True,
                    lean_ctx_on=lambda: True,
                    _cap_chat_allowed=lambda ct, cid: False,
                    owner_qq=lambda: OWNER_QQ)


def make_chain(outputs):
    calls = []

    def _chain(messages, text_ctx="", budget_sec=200, **kwargs):
        calls.append([dict(m) for m in messages])
        item = outputs.pop(0)
        if isinstance(item, Exception):
            raise item
        return "mx", item

    return _chain, calls


def snap_stream():
    if MEM_STREAM.exists():
        return MEM_STREAM.read_text(encoding="utf-8")
    return ""


def run_round(msg, outputs, dm, force_extra=None):
    chain, calls = make_chain(list(outputs))
    _force = dict(PROMPT_FORCE)
    _force.update(force_extra or {})
    _force["call_glm_with_fallback"] = chain
    A.RT.processed_since_evolve = 0
    mark = len(ALOG)
    with patched(A, **_force):
        try:
            A.process(dm, msg)
        except Exception as exc:  # noqa: BLE001
            dm.sent = [["EXC:%r" % exc]]
    return calls, ALOG[mark:]


def f_isolation():
    write_reply_cfg({"tool_loop_enabled": True, "tool_confirm_write": False})
    app_cfg(zcode_ctx_memory=True, zcode_ctx_auto_index=False)
    # F0 对照要求「无隔离」底座：清掉前面 C/D 组真实 run fn（进门即开窗）
    # 留下的会话级隔离窗（E2/E4b，第 2 轮修补）
    if getattr(A, "_ZC_ISOLATE_UNTIL", None):
        A._ZC_ISOLATE_UNTIL.clear()
    # 激活一个测试人设（F4/F5 的自进化 tick 排程要有 active_persona 才会跑）
    pdir = pathlib.Path(BOT_DATA, "personas")
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "collection.json").write_text(json.dumps(
        {"_active": "冒烟人设", "冒烟人设": "你是测试人设。"},
        ensure_ascii=False), encoding="utf-8")
    # 预置一条 active 观察（接续观察登记要求「本次注入了条目」才发生）
    A.evolved_append("冒烟人设", ["冒烟预置风格观察句子"])
    # F0 对照：不带 zcode 工具的普通轮，[记忆] 照常入库
    before = snap_stream()
    dm0 = RunDaemon()
    m0 = owner_priv(id="f0", message_id="f0", text="帮我记一下口味")
    _, _ = run_round(m0, ["好的。[记忆] 口味记录哨兵句子"], dm0)
    after = snap_stream()
    chk("F0 对照：普通轮 [记忆] 照常入库（证明测试能探测写入）",
        ("口味记录哨兵句子" in after) and after != before,
        after[-120:] if after else "（空）")
    # F1 zcode 轮：[TOOL] zcode_mem_read → 最终回复带 [记忆] 哨兵
    before1 = snap_stream()
    evolved_before = EVOLVED.read_text(encoding="utf-8") if EVOLVED.exists() else ""
    profiles_before = PROFILES.read_text(encoding="utf-8") if PROFILES.exists() else ""
    dm1 = RunDaemon()
    m1 = owner_priv(id="f1", message_id="f1", text="看看部署清单")
    calls1, log1 = run_round(m1, [
        "[TOOL] zcode_mem_read {\"project\": \"%s\", \"names\": \"deploy-checklist.md\"}" % HDL_ALPHA,
        "查到了。[记忆] 部署清单要求先跑冒烟"], dm1)
    after1 = snap_stream()
    chk("F1 工具真执行了（模型被调 2 次：主调用 + 循环续写）", len(calls1) == 2,
        [len(c) for c in calls1])
    chk("F1b zcode 轮的 [记忆] 没有入库（长期记忆文件与跑前一致）",
        after1 == before1, after1[-160:] if after1 else "（空）")
    chk("F1c 主人看到的回复照常发送（含那句 [记忆] 正文被剥标记后发送）",
        dm1.sent and any("查到了" in t for ts in dm1.sent for t in ts),
        dm1.sent[:1])
    chk("F1d 有不含内容的隔离日志（AGENT_ZCODE_CTX isolate）",
        any("AGENT_ZCODE_CTX" in l and "isolate" in l for l in log1),
        [l for l in log1 if "AGENT_ZCODE_CTX" in l][:2])
    evolved_after = EVOLVED.read_text(encoding="utf-8") if EVOLVED.exists() else ""
    profiles_after = PROFILES.read_text(encoding="utf-8") if PROFILES.exists() else ""
    chk("F1e 自进化文件没变", evolved_after == evolved_before, "")
    chk("F1f 画像文件没动", profiles_after == profiles_before, "")
    # F2/F3 自进化 tick 与接续观察：zcode 轮不登记；普通轮登记（对照）
    evolved_rec, rec_event = [], threading.Event()

    def _rec_tick(_d, _m, _p):
        evolved_rec.append(1)
        rec_event.set()

    watch_rec, watch_event = [], threading.Event()

    def _rec_watch(*a, **k):
        watch_rec.append(1)
        watch_event.set()

    app_cfg(zcode_ctx_memory=True, zcode_ctx_auto_index=False)
    dm2 = RunDaemon()
    m2 = owner_priv(id="f2", message_id="f2", text="看看部署清单")
    run_round(m2, [
        "[TOOL] zcode_mem_find {\"query\": \"部署\"}",
        "查到了。"], dm2,
        force_extra={"_EVOLVE_EVERY": 1, "evolve_tick": _rec_tick,
                     "_evolve_watch_register": _rec_watch,
                     "_evolve_feedback_on": lambda: True})
    chk("F2 zcode 轮：自进化 tick 不触发", not rec_event.wait(0.6),
        evolved_rec)
    chk("F3 zcode 轮：接续观察不登记", not watch_event.wait(0.3), watch_rec)
    dm3 = RunDaemon()
    m3 = owner_priv(id="f3", message_id="f3", text="普通聊天一句")
    # F4/F5 是「无隔离」对照：清掉 F2 轮留下的会话级隔离窗（E2，第 1 轮修补）
    if getattr(A, "_ZC_ISOLATE_UNTIL", None):
        A._ZC_ISOLATE_UNTIL.clear()
    run_round(m3, ["好的。"], dm3,
              force_extra={"_EVOLVE_EVERY": 1, "evolve_tick": _rec_tick,
                           "_evolve_watch_register": _rec_watch,
                           "_evolve_feedback_on": lambda: True})
    chk("F4 对照：普通轮自进化 tick 照常触发", rec_event.wait(2.0), evolved_rec)
    chk("F5 对照：普通轮接续观察照常登记", watch_event.wait(2.0), watch_rec)


# =========================== K 第 1 轮发回修补（A–G） ===========================

print("-- K 第 1 轮发回修补（A–G） --")


def _feed_of(spec_name, content, feed_max=None):
    """tool_loop 单调用：让指定探针工具带回 content，返回模型看到的回喂全文。"""
    seen = []
    mk = T.make_result

    def _run(d, m, a):
        return mk(True, "见内容", data={"content": content})

    base = dict(T.get_tool(spec_name) or {})
    base["run"] = _run
    if feed_max is not None:
        base["feed_max"] = feed_max
    with patched(T, _REG=dict(T._REG)):
        T._REG[spec_name] = base
        T.tool_loop(lambda h: (seen.append(h[-1]["content"]), "好")[1],
                    [T.get_tool(spec_name)],
                    "[TOOL] %s {}" % spec_name,
                    {"is_owner": True, "daemon": None, "msg": owner_priv()}, {})
    return seen[0] if seen else ""


def k_round2():
    app_cfg(zcode_ctx_memory=True, zcode_ctx_sessions=True, zcode_ctx_write=True,
            zcode_ctx_read_budget=6000, zcode_ctx_auto_index=False)
    ctx = {"is_owner": True, "daemon": None, "msg": owner_priv()}

    # ---- A：feed_max 字段与回喂上限 ----
    if T.get_tool("zz_probe_feed") is None:
        T.register({"name": "zz_probe_feed", "desc": "冒烟 feed_max 探针（带标记）",
                    "params": [], "risk": "read", "scope": "owner",
                    "returns": "内容", "run": lambda d, m, a: "x",
                    "feed_max": 3400})
    if T.get_tool("zz_probe_feed2") is None:
        T.register({"name": "zz_probe_feed2", "desc": "冒烟 feed_max 对照（无标记）",
                    "params": [], "risk": "read", "scope": "owner",
                    "returns": "内容", "run": lambda d, m, a: "x"})
    chk("K-A1 register 存 feed_max；>4000 / 非整数被拒",
        (T.get_tool("zz_probe_feed") or {}).get("feed_max") == 3400
        and _raises_valueerror(lambda: T.register(
            {"name": "zz_probe_bad1", "desc": "x", "params": [], "risk": "read",
             "scope": "owner", "returns": "x", "run": lambda d, m, a: "x",
             "feed_max": 5000}))
        and _raises_valueerror(lambda: T.register(
            {"name": "zz_probe_bad2", "desc": "x", "params": [], "risk": "read",
             "scope": "owner", "returns": "x", "run": lambda d, m, a: "x",
             "feed_max": "x"})))
    big = "甲" * 3400
    fb = _feed_of("zz_probe_feed", big)
    chk("K-A2 feed_max=3400：3400 字内容不被通道截断（无「内容过长」注）",
        big in fb and "内容过长" not in fb, len(fb))
    fb2 = _feed_of("zz_probe_feed2", "乙" * 2500)
    chk("K-A3 无标记工具：2000 截断行为与改前逐字一致（2500 只出前 2000＋注）",
        ("乙" * 2000) in fb2 and ("乙" * 2001) not in fb2
        and "内容过长" in fb2, len(fb2))
    r = T.run_tool(T.get_tool("zcode_mem_read"),
                   {"project": HDL_ALPHA,
                    "names": "big-note.md,deploy-checklist.md"}, ctx, {})
    got = ""
    if isinstance(r, dict) and r.get("data"):
        got = str((r["data"] or {}).get("content") or "")
    chk("K-A4 配置 6000 时 zcode 读工具实际返回 ≤3400、超旧上限 2000、带模块截断说明",
        r.get("ok") is True and len(got) <= 3400 and len(got) > 2000
        and "只取了一部分" in got, len(got))
    chk("K-A5 _zc_tool_budget：6000 配置下 ≤3400（旧值 1900 已抬）",
        A._zc_tool_budget() <= 3400, A._zc_tool_budget())
    chk("K-A6 页面写明实际上限 3400", "实际上限 3400" in _page_src(), "")

    # ---- B：清单 1200 字上限外必可见 ----
    def fn(*a, **k):
        return "x"
    TB.register_builtin(fn, send_group_fn=fn, draw_fn=fn, cron_add_fn=fn,
                        cron_list_fn=fn, devctrl_step_fn=fn,
                        devctrl_enabled_fn=fn, mcp_call_fn=fn,
                        mcp_allowed_fn=fn, gadmin_exec_fn=fn,
                        gadmin_enabled_fn=fn, web_fetch_fn=fn,
                        web_fetch_enabled_fn=fn, chat_search_fn=fn,
                        group_files_fn=fn, group_file_url_fn=fn,
                        group_files_enabled_fn=fn, tool_help_fn=fn,
                        react_target_fn=fn)
    with patched(A, _device_ctrl_enabled=lambda: True,
                 _mcp_tool_allowed=lambda: True,
                 _gadmin_tool_enabled=lambda: True,
                 _web_fetch_tool_enabled=lambda: True,
                 _group_files_tool_enabled=lambda: True,
                 _tool_doc_lazy_on=lambda: False):
        app_cfg(zcode_ctx_memory=False, zcode_ctx_sessions=False,
                zcode_ctx_write=False)
        doc_off = A._tool_doc_block(owner_priv())
        app_cfg(zcode_ctx_memory=True, zcode_ctx_sessions=True,
                zcode_ctx_write=True)
        doc_on = A._tool_doc_block(owner_priv())
    chk("K-B1 全家族打开＋主人私聊＋三开关开：五个 zcode 行齐全",
        all(n in doc_on for n in _ZC_NAMES),
        [n for n in _ZC_NAMES if n not in doc_on])
    _cut = doc_off.rfind(A._TOOL_USAGE_NOTE) - 3   # 去掉尾部的 "\n  "
    chk("K-B2 既有工具的行与 zcode 关着时逐字节相同（doc_on 以同一前缀开头）",
        _cut > 0 and doc_on.startswith(doc_off[:_cut]), _cut)
    chk("K-B3 共用隐私提示恰好一行", doc_on.count("属于主人隐私") == 1, "")
    chk("K-B4 紧凑行式（短用途＋必填参数，不带完整 desc）",
        "zcode_mem_find(query): 找项目记忆" in doc_on
        and "只回标题与描述" not in doc_on, "")

    # ---- C：project 全部可省 ----
    r = T.run_tool(T.get_tool("zcode_sess_list"), {}, ctx, {})
    chk("K-C1 sess_list 省略 project＝默认项目", r.get("ok") is True,
        r.get("summary"))
    r = T.run_tool(T.get_tool("zcode_mem_read"),
                   {"names": "deploy-checklist.md"}, ctx, {})
    chk("K-C2 mem_read 省略 project＝默认项目", r.get("ok") is True,
        r.get("summary"))
    app_cfg(zcode_ctx_default_project=KEY_OUTSIDE)
    r = T.run_tool(T.get_tool("zcode_sess_list"), {}, ctx, {})
    chk("K-C3 默认项目不在允许范围：拒绝（不放行）", r.get("ok") is False,
        r.get("summary"))
    app_cfg(zcode_ctx_default_project=KEY_ALPHA)

    # ---- D：未识别来源不可勾 ----
    r = ui_call("do_POST", "/api/app-config",
                {"zcode_ctx_projects": [KEY_ALPHA, "orphan-0123456789abcdef"]})
    disk = json.loads(AC_PATH.read_text(encoding="utf-8"))
    chk("K-D 未识别来源的键被后端忽略", disk.get("zcode_ctx_projects") == [KEY_ALPHA],
        disk.get("zcode_ctx_projects"))
    chk("K-Db 响应说明（note 带「未识别来源」，不静默）",
        "未识别来源" in str(r[0][1].get("note") or "") if r else False, r[:1])
    chk("K-Dc 页面对未识别来源的勾选框置灰", "p.workspace?'':'disabled'" in _page_src(), "")

    # ---- E1：zcode 轮 [发到群] 不执行 ----
    write_reply_cfg({"tool_loop_enabled": True, "tool_confirm_write": False})
    dm5 = RunDaemon()
    m5 = owner_priv(id="k5", message_id="k5", text="查一下再帮我在群里说一声")
    calls5, log5 = run_round(m5, [
        "[TOOL] zcode_mem_find {\"query\": \"部署\"}",
        "查到了。[发到群: 555001|给群里带句话]"], dm5)
    chk("K-E1 zcode 轮带 [发到群]：不往任何群发",
        not any(ct == "group" for ct, _cid in dm5.sent_to), dm5.sent_to)
    chk("K-E1b 日志记了原因（AGENT_ZCODE_CTX sendgrp=skipped）",
        any("AGENT_ZCODE_CTX" in l and "sendgrp=skipped" in l for l in log5),
        [l for l in log5 if "sendgrp" in l][:2])
    chk("K-E1c 主人的回复照常发送", any("查到了" in t for ts in dm5.sent
                                        for t in ts), dm5.sent[:1])

    # ---- E2：10 分钟会话级隔离 ----
    dm6 = RunDaemon()
    m6 = owner_priv(id="k6", message_id="k6", text="普通一句")
    before6 = snap_stream()
    _, log6 = run_round(m6, ["好的。[记忆] 窗口内哨兵句"], dm6)
    chk("K-E2 窗口内（无 zcode 工具的轮）[记忆] 不入库", snap_stream() == before6,
        snap_stream()[-80:] if snap_stream() else "（空）")
    chk("K-E2b 有隔离说明日志", any("AGENT_ZCODE_CTX" in l and "memo=skipped" in l
                                    for l in log6), log6[-3:])
    with A._ZC_ISOLATE_LOCK:
        A._ZC_ISOLATE_UNTIL[("private", OWNER_QQ)] = time.monotonic() - 1.0
    dm7 = RunDaemon()
    m7 = owner_priv(id="k7", message_id="k7", text="再普通一句")
    run_round(m7, ["好的。[记忆] 窗口过期哨兵句"], dm7)
    chk("K-E2c 窗口过期恢复正常写入（没有把功能关死）",
        "窗口过期哨兵句" in snap_stream(), "")

    # ---- F/G：文案与异常 ----
    with patched(ZC, list_projects=_raise_boom):
        r = ui_call("do_POST", "/api/zcode-ctx/projects")
    err = str(r[0][1].get("error") or "") if r else ""
    chk("K-G1 端点异常收成固定文案（不带原始异常文本）",
        r and r[0][1].get("ok") is False and "boom" not in err
        and "RuntimeError" not in err, err)
    app_cfg(zcode_ctx_read_budget=30)
    r = T.run_tool(T.get_tool("zcode_mem_read"),
                   {"project": HDL_ALPHA, "names": "deploy-checklist.md"},
                   ctx, {})
    chk("K-G2 预算装不下 →「预算内装不下」如实文案（死分支已清）",
        r.get("ok") is False and "装不下" in str(r.get("summary")), r.get("summary"))
    r = T.run_tool(T.get_tool("zcode_mem_read"),
                   {"project": HDL_ALPHA, "names": "nope-note.md"}, ctx, {})
    chk("K-G2b 不存在的条目 →「没读到」文案", "没读到" in str(r.get("summary")),
        r.get("summary"))
    app_cfg(zcode_ctx_read_budget=3400)
    _txt = pathlib.Path("plugins/qq-bot/README.md").read_text(encoding="utf-8")
    chk("K-F README 文案改实（十分钟窗口＋上下文日志会记索引标题）",
        "十分钟内的同一私聊" in _txt and "上下文日志" in _txt
        and "记忆索引标题" in _txt, "")
    chk("K-Fb 卡片文案同步改实", "十分钟" in _page_src() and "上下文日志" in _page_src(), "")


def _raises_valueerror(fn):
    try:
        fn()
    except ValueError:
        return True
    except Exception:
        return False
    return False


def _raise_boom(*a, **k):
    raise RuntimeError("boom path")


# ================ L 第 2 轮发回修补（E4a–E4d：隔离期内对外动作兜底） ================

print("-- L 第 2 轮发回修补（E4a–E4d） --")


def _zc_round_then(msg_id):
    """造一个 zcode 轮（真执行 find），让隔离窗（与本轮标记）生效。"""
    dm = RunDaemon()
    m = owner_priv(id=msg_id, message_id=msg_id, text="查一下部署")
    run_round(m, ["[TOOL] zcode_mem_find {\"query\": \"部署\"}", "查到了。"], dm)
    return dm


def _owner_ctx():
    """全新 owner ctx（run fn 进门会往 msg 挂标记，各例互不污染）。"""
    return {"is_owner": True, "daemon": None, "msg": owner_priv()}


def l_round2_isolate_actions():
    write_reply_cfg({"tool_loop_enabled": True, "tool_confirm_write": False})
    app_cfg(zcode_ctx_memory=True, zcode_ctx_sessions=False, zcode_ctx_write=False,
            zcode_ctx_auto_index=False)

    # ---- E4a：隔离窗内 [发到群] 不执行 ----
    _zc_round_then("l1a")
    dm = RunDaemon()
    m = owner_priv(id="l1b", message_id="l1b", text="帮我在群里说一声")
    _, log = run_round(m, ["好的。[发到群: 555001|窗内带话]"], dm)
    chk("L-E4a 隔离窗内带 [发到群]：不往群发", not any(ct == "group"
        for ct, _cid in dm.sent_to), dm.sent_to)
    chk("L-E4ab 日志 reason=isolate_window",
        any("sendgrp=skipped" in l and "isolate_window" in l for l in log),
        [l for l in log if "sendgrp" in l][:2])
    chk("L-E4ac 主人的回复照常发送", any("好的" in t for ts in dm.sent
                                         for t in ts), dm.sent[:1])
    with A._ZC_ISOLATE_LOCK:
        A._ZC_ISOLATE_UNTIL[("private", OWNER_QQ)] = time.monotonic() - 1.0
    dm2 = RunDaemon()
    m2 = owner_priv(id="l1c", message_id="l1c", text="再带一次话")
    _, log2 = run_round(m2, ["好的。[发到群: 555001|过期后带话]"], dm2)
    chk("L-E4ad 窗过期后恢复走执行路径（AGENT_SENDGRP_MARK 在、无 skipped）",
        any("AGENT_SENDGRP_MARK" in l for l in log2)
        and not any("sendgrp=skipped" in l for l in log2),
        [l for l in log2 if "SENDGRP" in l or "sendgrp" in l][:3])

    # ---- E4b：隔离期内 write 级工具先复述（force_confirm_write） ----
    if T.get_tool("zz_probe_write") is None:
        T.register({"name": "zz_probe_write", "desc": "冒烟 write 探针",
                    "params": [{"name": "x", "type": "str", "required": True,
                                "desc": "占位"}],
                    "risk": "write", "scope": "owner", "returns": "结果",
                    "run": lambda d, m, a: "做了"})
    if T.get_tool("zz_probe_danger") is None:
        T.register({"name": "zz_probe_danger", "desc": "冒烟 danger 探针",
                    "params": [], "risk": "danger", "scope": "owner",
                    "returns": "结果", "run": lambda d, m, a: "做了"})

    # 同轮「先读 zcode、后 write」：write 的闸现算 force_confirm_write
    executed = []
    lctx = _owner_ctx()
    with patched(T, _REG=dict(T._REG)):
        T._REG["zz_probe_write"] = dict(
            T.get_tool("zz_probe_write"),
            run=lambda d, m, a: (executed.append(dict(a)), "做了")[1])
        first = ("[TOOL] zcode_mem_find {\"query\": \"部署\"}\n"
                 "[TOOL] zz_probe_write {\"x\": \"1\"}")
        res = T.tool_loop(lambda h: "收到。", [T.get_tool("zcode_mem_find"),
                                                T.get_tool("zz_probe_write")],
                          first, lctx, {"confirm_write": False,
                                        "force_confirm_write":
                                            lambda: A._zc_isolate_on(lctx["msg"])})
        chk("L-E4b 同轮先读后写：write 闸停在复述（stop=confirm，write 未执行）",
            res.get("stop") == "confirm" and executed == []
            and any(c.get("tool") == "zz_probe_write"
                    for c in (res.get("pending") or [])),
            (res.get("stop"), [c.get("tool") for c in res.get("pending") or []]))
        pend = res.get("pending") or []
        res2 = T.tool_loop(lambda h: "办好了。",
                           [T.get_tool("zcode_mem_find"),
                            T.get_tool("zz_probe_write")],
                           res.get("final") or first, lctx,
                           {"confirm_write": False,
                            "force_confirm_write":
                                lambda: A._zc_isolate_on(lctx["msg"])},
                           resume=pend, resume_done=res.get("actions") or [])
        chk("L-E4bb 确认后续跑：write 执行恰好一次（不二次确认）",
            len(executed) == 1 and res2.get("stop") == "final",
            (len(executed), res2.get("stop")))
    # 窗内单独一轮 write：也先复述
    with A._ZC_ISOLATE_LOCK:
        A._ZC_ISOLATE_UNTIL[("private", OWNER_QQ)] = time.monotonic() + 600.0
    lmsg2 = owner_priv()
    dec, _r = T.gate(T.get_tool("zz_probe_write"),
                     {"is_owner": True, "daemon": None, "msg": lmsg2},
                     {"confirm_write": False,
                      "force_confirm_write": lambda: A._zc_isolate_on(lmsg2)})
    chk("L-E4bc 窗内 write（tool_confirm_write 关）→ confirm",
        dec == "confirm", dec)
    # 窗过期：行为与从前一致
    with A._ZC_ISOLATE_LOCK:
        A._ZC_ISOLATE_UNTIL[("private", OWNER_QQ)] = time.monotonic() - 1.0
    lmsg3 = owner_priv()
    dec, _r = T.gate(T.get_tool("zz_probe_write"),
                     {"is_owner": True, "daemon": None, "msg": lmsg3},
                     {"confirm_write": False,
                      "force_confirm_write": lambda: A._zc_isolate_on(lmsg3)})
    chk("L-E4bd 窗过期＋confirm_write 关 → run（与从前一致）", dec == "run", dec)
    dec, _r = T.gate(T.get_tool("zz_probe_write"), _owner_ctx(),
                     {"confirm_write": True, "force_confirm_write": lambda: False})
    chk("L-E4be 窗外＋confirm_write 开 → confirm（与从前一致）", dec == "confirm", dec)
    dec, _r = T.gate(T.get_tool("zz_probe_danger"), _owner_ctx(),
                     {"force_confirm_write": True, "auth_ok": True})
    chk("L-E4bf danger 级不受影响（授权过 → run）", dec == "run", dec)
    dec, _r = T.gate(T.get_tool("zz_probe_danger"), _owner_ctx(),
                     {"force_confirm_write": True, "auth_ok": False})
    chk("L-E4bg danger 级授权没过仍 deny", dec == "deny", dec)

    # ---- E4c/E4d：文案 ----
    chk("L-E4c 清单头隐私提示补一句（十分钟内不主动发群/加定时，明确要求时等确认）",
        "不要主动往群里发东西或加定时任务"
        in A._zcode_doc_lines([T.get_tool("zcode_mem_find")]), "")
    _txt = pathlib.Path("plugins/qq-bot/README.md").read_text(encoding="utf-8")
    chk("L-E4d README 隔离句对齐（转发不会用发到群标记＋外部影响动作先确认）",
        "回复不会用『发到群』标记转发" in _txt
        and "有外部影响的动作" in _txt, "")
    chk("L-E4db 卡片隔离句对齐", "回复不会用『发到群』标记转发" in _page_src()
        and "有外部影响的动作" in _page_src(), "")


# =========================== G 端点 ===========================

print("-- G 端点 --")

UI_TOKEN_VALUE = "wire-smoke-ui-token-0123456789abcdef"
pathlib.Path(BOT_DATA, "ui_token").write_text(UI_TOKEN_VALUE, encoding="utf-8")


def ui_call(method, path, bodyq=None, authed=True, token=UI_TOKEN_VALUE):
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    raw = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    h.headers = {"Content-Length": str(len(raw))}
    if token is not None:
        h.headers["X-UI-Token"] = token
    h.rfile = io.BytesIO(raw)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    if authed:
        h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


def g_endpoints():
    app_cfg(zcode_ctx_memory=False, zcode_ctx_sessions=False,
            zcode_ctx_projects=[KEY_ALPHA])
    r = ui_call("do_POST", "/api/zcode-ctx/projects")
    _items = (r[0][1].get("projects") or []) if r else []
    _hit = [p for p in _items if p.get("key") == KEY_ALPHA]
    chk("G1 POST projects：200、ok、含合成项目（带 key/slug/mem_count/sessions）",
        r and r[0][0] == 200 and r[0][1].get("ok") is True
        and _hit and isinstance(_hit[0].get("mem_count"), int)
        and _hit[0]["mem_count"] >= 1 and _hit[0].get("sessions") == 4,
        {"code": r[0][0] if r else None,
         "hit": {k: _hit[0].get(k) for k in ("mem_count", "sessions", "slug")}
         if _hit else None, "n": len(_items)})
    orphan = [p for p in (r[0][1].get("projects") or [])
              if p.get("key") == "orphan-0123456789abcdef"]
    chk("G1b 对不上来源的目录 workspace=None（页面据此显示「未识别来源」）",
        orphan and orphan[0].get("workspace") is None, orphan)
    r2 = ui_call("do_POST", "/api/zcode-ctx/sessions", {"project": KEY_ALPHA})
    body2 = r2[0][1] if r2 else {}
    ids = [s.get("id") for s in (body2.get("sessions") or [])]
    chk("G2 POST sessions：开关关着也能用（管理台先挑后开）；只有顶层会话"
        "（子会话不出现）、最新在前",
        r2 and r2[0][0] == 200 and body2.get("ok") is True
        and ids == ["sess_over", "sess_exact", "sess_top2", "sess_top1"],
        (r2[:1] if r2 else None, ids))
    r2b = ui_call("do_POST", "/api/zcode-ctx/sessions", {"project": KEY_OUTSIDE})
    chk("G2b 不在允许清单的项目：ok=False 拒绝",
        r2b and r2b[0][1].get("ok") is False, r2b[:1])
    g1 = ui_call("do_GET", "/api/zcode-ctx/projects")
    g2 = ui_call("do_GET", "/api/zcode-ctx/sessions?project=x")
    chk("G3 GET 一律 404（默认 POST）",
        g1 and g1[0][0] == 404 and g2 and g2[0][0] == 404,
        (g1[:1], g2[:1]))
    u1 = ui_call("do_POST", "/api/zcode-ctx/projects", None, authed=False,
                 token=None)
    u2 = ui_call("do_POST", "/api/zcode-ctx/projects", None, authed=False,
                 token="wrong-token")
    u3 = ui_call("do_POST", "/api/zcode-ctx/sessions", {"project": KEY_ALPHA},
                 authed=False, token=None)
    chk("G4 无令牌 / 错令牌：两个端点都 401",
        u1 and u1[0][0] == 401 and u2 and u2[0][0] == 401
        and u3 and u3[0][0] == 401,
        (u1[:1], u2[:1], u3[:1]))


# =========================== H 模块小补丁 ===========================

print("-- H 模块小补丁 --")


def h_module_patch():
    chk("H1 关键词命中后的值部空格分段（许可密钥排版）被拒",
        ZC._secret_like("license key: XXXXX XXXXX XXXXX XXXXX XXXXX") is True,
        ZC._secret_like("license key: XXXXX XXXXX XXXXX XXXXX XXXXX"))
    chk("H2 普通英文长句（无关键词）不误伤——派单钉「不对全文并接」",
        ZC._secret_like("we deployed the new build yesterday and moved on") is False)
    chk("H2b 关键词后接短值部（去空格不足 20 位）不命中",
        ZC._secret_like("license key: see docs page") is False,
        ZC._secret_like("license key: see docs page"))
    chk("H2c 已知误伤（宁严勿松方向、模块已声明）：关键词后接 ≥20 字母英文值部也拒",
        ZC._secret_like("license key: see the docs page for details") is True,
        ZC._secret_like("license key: see the docs page for details"))
    chk("H3 既有形态不回退：token= 固定值仍拒、≥20 位字母数字串仍拒",
        ZC._secret_like("token: abcd1234efgh5678") is True
        and ZC._secret_like("0123456789abcdefghijklmnop") is True)


def h_exact_8000():
    app_cfg(zcode_ctx_sessions=True, zcode_ctx_session_scope={})
    r = ZC.sessions_read(lambda: dict(C.load_app_config()), KEY_ALPHA,
                         "sess_exact", tail=5)
    chk("H4 恰好 8000 分片的完整会话：truncated=False（不再多报）",
        r.get("ok") is True and r.get("truncated") is False
        and r.get("messages") == 5,
        {k: r.get(k) for k in ("ok", "truncated", "messages")})
    r2 = ZC.sessions_read(lambda: dict(C.load_app_config()), KEY_ALPHA,
                          "sess_over", tail=5)
    chk("H4b 8001 分片（多一行）仍如实标 truncated=True",
        r2.get("ok") is True and r2.get("truncated") is True,
        {k: r2.get(k) for k in ("ok", "truncated")})


# =========================== I 日志卫生 ===========================

print("-- I 日志卫生 --")


def i_log_hygiene():
    hits = []
    for line in ALOG:
        for s in SENTINELS:
            if s in line:
                hits.append((s, line[:120]))
    chk("I1 全程日志（out 收集）不含任何测试正文哨兵", not hits, hits[:3])
    mod_hits = []
    mod_log = []
    ZC.memory_index(lambda: {"zcode_ctx_root": ROOT,
                             "zcode_ctx_projects": [KEY_ALPHA],
                             "zcode_ctx_memory": True}, KEY_ALPHA,
                    log_fn=mod_log.append)
    for line in mod_log:
        for s in SENTINELS:
            if s in line:
                mod_hits.append((s, line[:120]))
    chk("I2 模块侧日志同样干净", not mod_hits, mod_hits[:3])


# =========================== J README ===========================

print("-- J README --")


def j_readme():
    txt = pathlib.Path("plugins/qq-bot/README.md").read_text(encoding="utf-8")
    has = ("zcode_ctx_memory" in txt and "zcode_ctx_sessions" in txt
           and "zcode_ctx_write" in txt)
    chk("J1 README 有「读 ZCode 项目上下文」小节且写明三个开关", has, "")
    chk("J2 写明默认关与只在主人私聊",
        ("默认关" in txt) and ("主人私聊" in txt) and ("确认" in txt), "")
    bad_names = [w for w in ("GLM", "智谱", "Claude", "OpenAI", "GPT", "DeepSeek",
                             "glm-") if w.lower() in txt.lower()
                 and w.lower() in _new_section(txt).lower()]
    chk("J3 新增小节不出现厂商/模型名", not bad_names, bad_names)


def _new_section(txt):
    i = txt.find("读 ZCode 项目上下文")
    if i < 0:
        return ""
    j = txt.find("\n## ", i)     # 只取本节（到下一个二级标题为止）
    return txt[i:j if j >= 0 else len(txt)]


# =========================== 跑 ===========================

a_defaults()
a_save_readback()
a_master_gate()
b_listing()
c_run_layer()
d_confirm()
e_auto_index()
f_isolation()
k_round2()
l_round2_isolate_actions()
g_endpoints()
h_module_patch()
h_exact_8000()
i_log_hygiene()
j_readme()

print("合计：%d 项，通过 %d，失败 %d" % (n_pass[0], n_pass[0] - len(fails),
                                      len(fails)))
sys.exit(1 if fails else 0)
