# -*- coding: utf-8 -*-
"""冒烟：WP-12 记忆相关性召回（memory_recall 开关 + 打分选取 + topic 来源）。

场景对应（派单 R1–R9 与不变量 J1–J6，J5 按主会话 2026-11-30 裁决改为 J5′）：
  R1  开关缺省 / 关（未设、"recent"、1、true、"KEYWORD"、"other"）→ 模式都是
      recent；memory_snippets 输出与 WP-11 的 recent 结果逐字节相同（同一份
      流水上对比，新旧两版对照）；含「传了 topic 但模式是 recent」组——topic
      不许影响 recent 模式的结果（主会话裁决补充）。
  R2  开关开（"keyword"）：旧 2 条命中话题、最近 3 条无关 → limit=5 时 2 条
      相关入选、其余用最近的补足；总条数仍是 5；输出按 ts 升序。
  R2b 相关条数超过名额时按分数取最高（同分取更近的）。
  R3  没有相关的（话题与流水不沾 / topic 为空）→ 与 recent 结果完全相同。
  R4  打分（qq_memory.score 纯函数）：多关键词 > 少关键词 > 不命中；同命中数
      新 > 旧；重要度 owner 1.0 > preference/promise 0.8 > 其余 0.3。
  R5  总条数守恒：limit(1,2,5,8,12) × 相关条数(0,1,3,6)，两种模式返回条数
      恒等于 min(limit, 该对象全部条数)（J2）。
  R6  mark_hit：last_hit 更新、hits+1；同一条 10 分钟内再注入不重复写盘；
      memory_snippets 注入即记；写盘失败（只读文件）不抛异常。
  R7  topic 来源：当前消息文本 ＋ 最近 3 条对方（非机器人）消息文本，不含
      机器人的话；没有任何历史时只有当前消息；群聊与私聊各一；模式随配置
      流进 recall。
  R8  界面与登记：GET 缺键默认 recent；POST 存 keyword/recent/非法值读回
      keyword/recent/recent；页面下拉存在、选项与说明文案齐全。
  R9  qq_memory.content_keywords 与 qq_bot_agent._content_keywords 是同一个
      函数对象（别名，不是副本）。
不变量：
  J1=R1 组；J2=R5；J3=R4 纯函数探针（patch 掉 open 与 time.time 仍算得一致）；
  J4=R2 流水里的跨对象条目（R2 组内）＋ 专门用例（另一 scope/id 永不串）；
  J5′=T0 签名断言 + 主动消息两个调用点源码不带 topic=（inspect.getsource）
  + 主路径两处调用点带 topic=；J6=读流水失败返回空列表不抛异常。
2026-12-01 缺陷修复追加（每个新用例钉哪条规格）：
  S1 = t10 端到端：主路径 memory_snippets 传 limit=n_gmem/n_cmem 后，相关旧
       记忆不再被「补足的最近无关记忆」从注入块里挤掉。
  S2 = t11 话题方向：daemon.history 实际返回旧→新，[:3]→[-3:] 后 topic 取
       尾部最近三条非机器人行；只有 2 条对方行时两条都进 topic。
  默认模式不变 = t12：recent 模式 memory_snippets(limit=5) == 默认 12 条输出
       的最后 5 行；端到端注入块在「传 limit」前后逐字节一致。
  S3 = t13 content_keywords 按首次出现位置截断，结果与 PYTHONHASHSEED 无关，
       上限仍 48、保留文本开头的关键词。
  附带 = t14 keyword 注入后记忆文件里 hits>0 的条目数 ≤ limit。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录（照
_smoke_commands.py / _smoke_memory_store.py 的做法），零真实数据读写、零联网、
不调模型；跑完删临时目录。
用法：python BOT_REPORTS/_smoke_memory_recall.py
"""
import contextlib
import inspect
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）
_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_memrecall_iso_")
os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402
import qq_admin_ui as U   # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:220] if extra and not cond else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)


@contextlib.contextmanager
def cleanup_tmp():
    """失败跑也不留隔离目录（收尾进 finally；只删本测试自己的临时目录）。

    qq_bot_agent 在 import 时给 usage_log.jsonl 挂了进程级 FileHandler，
    句柄不关 Windows 不让删文件（照 _smoke_authswitch 的做法先关再删）。"""
    try:
        yield
    finally:
        try:
            for _h in list(A._usage_log.handlers):
                _h.close()
                A._usage_log.removeHandler(_h)
        except Exception:
            pass
        shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)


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


def read_raw(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def write_lines_raw(path, lines):
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(lines)


_SEQ = [0]


def newfile(lines=None):
    """发一个一次性流水文件路径；lines 是原始行（含 \n），缺省不建文件。"""
    _SEQ[0] += 1
    p = os.path.join(_SMOKE_OWN_DATA_DIR, "mem_%03d.jsonl" % _SEQ[0])
    if lines is not None:
        write_lines_raw(p, lines)
    return p


def jline(**rec):
    return json.dumps(rec, ensure_ascii=False) + "\n"


def load_recs(path):
    out = []
    with open(path, "r", encoding="utf-8") as f:
        for ln in f:
            if ln.strip():
                out.append(json.loads(ln))
    return out


# ---- 写 reply_config.json 的助手（照 _smoke_toolloop_lazydoc._w 的样板）----
# 被测代码按「修改时间＋文件大小」判断配置变没变；除了每次垫不同行数保证
# 大小不同外，再用 os.utime 显式步进 mtime——两次写大小撞车、时间戳同刻度
# 的偶发也一并杜绝。
_PAD = [0]
_UTIME = [1000000000000000000]


def _w(path, obj):
    text = json.dumps(obj, ensure_ascii=False, indent=2)
    for _ in range(8):
        _PAD[0] += 1
        _UTIME[0] += 2 * 10 ** 9   # mtime 每次步进 2 秒（ns 精度）
        pathlib.Path(path).write_text(text + ("\n" * _PAD[0]), encoding="utf-8")
        size = os.path.getsize(path)
        try:
            os.utime(path, ns=(_UTIME[0], _UTIME[0]))
        except OSError:
            pass
        if _SIZE_OK(path):
            return
    raise AssertionError("config 助手写不出不同签名: %s" % path)


_SIZE_SEEN = {}


def _SIZE_OK(path):
    st = os.stat(path)
    sig = (st.st_mtime_ns, st.st_size)
    if _SIZE_SEEN.get(path) != sig:
        _SIZE_SEEN[path] = sig
        return True
    return False


def set_rc(cfg):
    """把 reply_config.json 写成 cfg（A 读的就是 DATA_DIR 下这份）。"""
    _w(A.REPLY_CONFIG_PATH, cfg)


# ---- R1 对照：WP-11 落地前的 memory_snippets 原样照抄（_smoke_memory_store
# ---- 同款，qq_bot_agent.py 1266-1288 改造前版本，仅把常量路径换成参数）----
def old_memory_snippets(path, scope, cid, limit=12):
    import json as _json
    import time as _time
    items = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        for ln in reversed(lines):
            try:
                rec = _json.loads(ln)
            except ValueError:
                continue
            if rec.get("scope") == scope and str(rec.get("id")) == str(cid):
                items.append("[%s] %s" % (
                    _time.strftime("%m-%d", _time.localtime(rec.get("ts", 0))),
                    str(rec.get("text", ""))[:150]))
                if len(items) >= limit * 3:
                    break
        items.reverse()
    except OSError:
        return []
    return items[-limit:]


import qq_memory as QM  # noqa: E402


# ---- R7 桩（照 _smoke_arch.py 的 NullDaemon / group_msg） ------------------
class NullDaemon(object):
    """只提供 build_messages 需要的 history（列表按旧→新给，同 daemon.history
    与评测桩 _NullDaemon.history 的返回顺序——两者都 reversed 过/取尾部）。"""

    def __init__(self, history=None):
        self._history = history or []

    def history(self, chat_type, chat_id, limit=30):
        h = self._history
        return h[-limit:] if limit else h

    def group_names(self):
        return {}


def group_msg(text, mid, **kw):
    m = {"id": 7001, "chat_type": "group", "chat_id": "555001", "chat_name": "冒烟群",
         "sender_id": "10001", "sender_name": "小张", "text": text,
         "trigger_reason": "chat_random", "message_id": mid, "image_urls": [],
         "at_me": False, "at_users": [], "has_reply": False, "reply_to": None,
         "reply_text": "", "face_count": 0}
    m.update(kw)
    return m


def private_msg(text, mid, **kw):
    m = {"id": 7002, "chat_type": "private", "chat_id": "10001", "chat_name": "",
         "sender_id": "10001", "sender_name": "小张", "text": text,
         "trigger_reason": "at", "message_id": mid, "image_urls": [],
         "at_me": True, "at_users": [], "has_reply": False, "reply_to": None,
         "reply_text": "", "face_count": 0}
    m.update(kw)
    return m


def _noop(*a, **k):
    return None


# ---- R8 助手（照 _smoke_promptbudget_ui.py） --------------------------------
_RC = pathlib.Path(_SMOKE_OWN_DATA_DIR) / "ui_reply_config.json"


def ui_call(method, path, bodyq=None):
    """进程内直调 UiHandler，不起服务。"""
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    raw = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    h.headers = {"Content-Length": str(len(raw))}
    h.rfile = io.BytesIO(raw)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


def get_cfg():
    with patched(U, REPLY_CONFIG_PATH=str(_RC)):
        return ui_call("do_GET", "/api/reply-config")[0][1]


def post_cfg(body):
    with patched(U, REPLY_CONFIG_PATH=str(_RC)):
        r = ui_call("do_POST", "/api/reply-config", body)
        return r[0] if r else (None, None)


# ----------------------------------------------------------- T0 模块面与 J5′
def t0():
    for name in ("recall", "score", "content_keywords", "mark_hit", "render"):
        chk("T0a qq_memory.%s 存在" % name, callable(getattr(QM, name, None)))
    chk("T0b A._memory_recall_mode 存在", callable(getattr(A, "_memory_recall_mode", None)))
    chk("T0c R9 别名：A._content_keywords is QM.content_keywords",
        getattr(A, "_content_keywords", None) is QM.content_keywords)
    sig = str(inspect.signature(A.memory_snippets))
    chk("T0d J5′ 签名：前三个位置参数不变、只追加 topic=\"\"",
        sig == "(scope, cid, limit=12, topic='')", sig)
    for fn in ("_proactive_compose", "_proactive_compose_v2"):
        src = inspect.getsource(getattr(A, fn))
        chk("T0e J5′ 主动消息 %s 源码不带 topic=" % fn, "topic=" not in src,
            [ln.strip() for ln in src.splitlines() if "memory_snippets(" in ln])
    src_main = inspect.getsource(A._build_messages_impl)
    chk("T0f J5′ 主路径群记忆调用点带 topic=_mem_topic",
        'memory_snippets("group", msg["chat_id"], limit=n_gmem, topic=_mem_topic)'
        in src_main)
    chk("T0f' J5′ 主路径发言者记忆调用点带 topic=_mem_topic",
        'memory_snippets("contact", msg["sender_id"], limit=n_cmem, topic=_mem_topic)'
        in src_main)


# ----------------------------------------------------------- R1 / J1
_R1_TS = None


def make_r1_flow():
    """一份有嚼头的流水：20 条本对象条目（超 limit*3）、跨对象条目、坏行、
    超长文本。返回（路径，本对象条目 ts 列表）。"""
    ts0 = int(time.time()) - 86400 * 60
    lines = []
    ts = []
    for i in range(20):
        t = ts0 + i * 3600
        txt = ("第%d条" % i) + ("长" * 160 if i % 7 == 0 else "普通文本")
        lines.append(jline(ts=t, scope="contact", id="u1", text=txt))
        ts.append(t)
        if i % 4 == 1:
            lines.append(jline(ts=t + 1, scope="group", id="555001",
                               text="别的对象 pizza 条目 %d" % i))
        if i % 5 == 2:
            lines.append('{"broken json no comma\n')
    p = newfile(lines)
    return p, ts


def t1():
    global _R1_TS
    flow, ts = make_r1_flow()
    _R1_TS = ts
    cases = [None, "recent", 1, True, "KEYWORD", "other"]
    for v in cases:
        set_rc({} if v is None else {"memory_recall": v})
        tag = "未设" if v is None else json.dumps(v, ensure_ascii=False)
        chk("R1 %s → _memory_recall_mode()==recent" % tag,
            A._memory_recall_mode() == "recent", A._memory_recall_mode())
        for limit in (5, 12):
            with patched(A, MEMORY_STREAM_PATH=flow):
                got = A.memory_snippets("contact", "u1", limit)
            want = old_memory_snippets(flow, "contact", "u1", limit)
            chk("R1 %s limit=%d 与 WP-11 recent 逐字节相同" % (tag, limit),
                got == want, (got[:2], want[:2]))
        with patched(A, MEMORY_STREAM_PATH=flow):
            got = A.memory_snippets("contact", "u1", 5, topic="pizza 传了话题也不许影响 recent")
        want = old_memory_snippets(flow, "contact", "u1", 5)
        chk("R1 %s 传 topic 但模式 recent → 仍逐字节相同" % tag, got == want, got[:2])


# ----------------------------------------------------------- R2 / R3 / J4
def t2():
    ts0 = int(time.time()) - 86400 * 60
    # 8 条本群条目：最旧 2 条命中话题（pizza / sushi），其余 6 条无关；
    # 另有私聊对象的 2 条命中条目（J4：永不串进群结果）；坏行一条。
    lines = [
        jline(ts=ts0, scope="group", id="555001", text="pizza legacy one"),
        jline(ts=ts0 + 1, scope="group", id="555001", text="sushi legacy two"),
        jline(ts=ts0 + 2, scope="contact", id="10001", text="pizza 私聊对象条目"),
        jline(ts=ts0 + 3, scope="contact", id="10001", text="sushi 私聊对象条目二"),
        '{"bad line\n',
    ]
    recent = []
    for i in range(6):
        t = int(time.time()) - 3600 * (6 - i)
        recent.append(t)
        lines.append(jline(ts=t, scope="group", id="555001",
                           text="无关填充 %d" % i))
    flow = newfile(lines)
    topic = "talk about pizza and sushi"
    set_rc({"memory_recall": "keyword"})
    chk("R2 模式读成 keyword", A._memory_recall_mode() == "keyword")
    recs = QM.recall(flow, "group", "555001", 5, mode="keyword", topic=topic)
    texts = [r["text"] for r in recs]
    chk("R2 总条数仍是 5", len(recs) == 5, texts)
    chk("R2 两条相关入选",
        "pizza legacy one" in texts and "sushi legacy two" in texts, texts)
    fill = ["无关填充 5", "无关填充 4", "无关填充 3"]
    chk("R2 其余 3 条用最近的补足（不含最旧的无关填充 0/1/2）",
        all(f in texts for f in fill)
        and "无关填充 0" not in texts and "无关填充 1" not in texts
        and "无关填充 2" not in texts, texts)
    chk("R2 输出按 ts 升序",
        [r["ts"] for r in recs] == sorted(r["ts"] for r in recs),
        [r["ts"] for r in recs])
    chk("R2b J4 跨对象条目不串（私聊 pizza/sushi 不在群结果里）",
        not any("私聊对象" in t for t in texts), texts)
    # 包装层整链：memory_snippets(scope, cid, limit, topic) 输出 = render(上面那份)
    with patched(A, MEMORY_STREAM_PATH=flow):
        got = A.memory_snippets("group", "555001", 5, topic=topic)
    want = ["[%s] %s" % (time.strftime("%m-%d", time.localtime(r["ts"])), r["text"])
            for r in recs]
    chk("R2c memory_snippets(keyword+topic) 整链输出一致", got == want, (got, want))
    # R2d 相关多于名额：按分数取最高（2 命中且新 > 1 命中旧；同分取更近）
    lines2 = [
        jline(ts=ts0, scope="group", id="555002", text="pizza note old a"),
        jline(ts=ts0 + 1, scope="group", id="555002", text="sushi note old b"),
        jline(ts=int(time.time()) - 3600, scope="group", id="555002",
              text="pizza sushi duo new"),
    ]
    flow2 = newfile(lines2)
    recs2 = QM.recall(flow2, "group", "555002", 2, mode="keyword",
                      topic="pizza and sushi again")
    t2texts = [r["text"] for r in recs2]
    chk("R2d 名额不够时留下得分最高的（双命中新条目入选；两条 1 命中同分，"
        "更近的 sushi note old b 留下、更旧的 pizza note old a 出局）",
        len(recs2) == 2 and "pizza sushi duo new" in t2texts
        and "sushi note old b" in t2texts
        and "pizza note old a" not in t2texts, t2texts)

    # R3：话题不沾 / 空 topic → 退化为最近 N 条（与 recent 完全相同）
    with patched(A, MEMORY_STREAM_PATH=flow):
        kw_out = A.memory_snippets("group", "555001", 5, topic="完全无关的话题量子干涉")
        kw_empty = A.memory_snippets("group", "555001", 5, topic="")
        recent_out = old_memory_snippets(flow, "group", "555001", 5)
    chk("R3 话题与流水不沾 → 与 recent 完全相同", kw_out == recent_out,
        (kw_out, recent_out))
    chk("R3 空 topic → 与 recent 完全相同", kw_empty == recent_out,
        (kw_empty, recent_out))
    recs_recent = QM.recall(flow, "group", "555001", 5)[-5:]
    recs_kw = QM.recall(flow, "group", "555001", 5, mode="keyword", topic="量子干涉")
    chk("R3 recall 层同样退化一致（recent 契约是 ≤limit*3 条、包装层再截，"
        "对比时同样取最近 5 条）", recs_kw == recs_recent, (recs_kw, recs_recent))
    # J4 专门用例：问另一个对象 → 一条都不给
    chk("J4 问 (contact,10001) 只给该对象自己的条目",
        all("私聊对象" in r["text"] for r in
            QM.recall(flow, "contact", "10001", 5, mode="keyword", topic="pizza")),
        QM.recall(flow, "contact", "10001", 5, mode="keyword", topic="pizza"))


# ----------------------------------------------------------- R4 / J3
def t4():
    now = 1000000000
    day = 86400
    rec = lambda text, ts, src="heard", kind="fact": \
        {"ts": ts, "scope": "g", "id": "1", "text": text, "src": src, "kind": kind}
    topic = "pizza sushi"
    # 单调：多关键词 > 少关键词 > 不命中
    two = rec("pizza sushi bar", now - 3600)
    one = rec("pizza", now - 10 * day)
    zero = rec("nothing here", now - 3600)
    s = QM.score([two, one, zero], topic, now=now)
    chk("R4 分数单调：2命中(7天内) > 1命中(30天内) > 0命中",
        s[0] > s[1] > s[2] == 0.0, s)
    # 精确数：hits*2 + 新近度(7天内=1.0) + 重要度(fact=0.3)
    chk("R4 精确分 = 2*2+1.0+0.3", abs(s[0] - 5.3) < 1e-9, s[0])
    chk("R4 不命中 = 0.0", s[2] == 0.0, s[2])
    # 同命中数新 > 旧
    newer = rec("pizza", now - 3600)
    older = rec("pizza", now - 20 * day)
    s2 = QM.score([newer, older], topic, now=now)
    chk("R4 同命中数：新的 > 旧的", s2[0] > s2[1], s2)
    # 重要度：owner 1.0 > preference 0.8 > fact 0.3；owner+preference 按 owner 算
    f_owner = rec("pizza", now - 3600, src="owner", kind="preference")
    f_pref = rec("pizza", now - 3600, src="heard", kind="preference")
    f_fact = rec("pizza", now - 3600, src="heard", kind="fact")
    s3 = QM.score([f_owner, f_pref, f_fact], topic, now=now)
    chk("R4 重要度 owner > preference > fact", s3[0] > s3[1] > s3[2], s3)
    chk("R4 owner+preference 的重要度按 1.0（owner 优先）",
        abs((s3[0] - s3[2]) - (1.0 - 0.3)) < 1e-9, (s3[0], s3[2]))
    # J3 纯函数：patch 掉 open 与 time.time 后同参同果
    base = QM.score([two, one, zero, f_owner], topic, now=now)

    def _boom(*a, **k):
        raise AssertionError("score 必须是纯函数（不应读文件/看时钟）")
    try:
        with patched(sys.modules["builtins"], open=_boom), patched(time, time=_boom):
            again = QM.score([two, one, zero, f_owner], topic, now=now)
        chk("J3 score 纯函数：不读文件不看时钟（patch 掉 open/time.time 仍算得一致）",
            again == base, (again, base))
    except AssertionError as e:
        chk("J3 score 纯函数：不读文件不看时钟（patch 掉 open/time.time 仍算得一致）",
            False, e)


# ----------------------------------------------------------- R5 / J2
def t5():
    day = 86400
    for relevant in (0, 1, 3, 6):
        lines = []
        ts0 = int(time.time()) - day * 60
        for i in range(6):
            txt = ("pizza 相关条目 %d" % i) if i < relevant else ("填充条目 %d" % i)
            lines.append(jline(ts=ts0 + i * 60, scope="group", id="556001", text=txt))
        flow = newfile(lines)
        for limit in (1, 2, 5, 8, 12):
            with patched(A, MEMORY_STREAM_PATH=flow):
                n_recent = len(A.memory_snippets("group", "556001", limit))
                n_kw = len(A.memory_snippets("group", "556001", limit,
                                             topic="聊聊 pizza"))
            want = min(limit, 6)
            chk("R5 相关=%d limit=%d：两种模式条数都是 min(limit,6)=%d（recent=%d kw=%d）"
                % (relevant, limit, want, n_recent, n_kw),
                n_recent == want and n_kw == want)
            chk("J2 相关=%d limit=%d 条数不超 limit" % (relevant, limit),
                n_recent <= limit and n_kw <= limit)


# ----------------------------------------------------------- R6 mark_hit
def t6():
    T0 = 1700000000
    p = newfile([
        jline(ts=T0 - 100, scope="contact", id="u1", text="pizza mid one", mid="m-aa"),
        jline(ts=T0 - 90, scope="contact", id="u1", text="filler mid two", mid="m-bb"),
    ])
    QM._MARK_THROTTLE.clear()
    QM.mark_hit(p, ["m-aa"], now=T0)
    recs = {r["mid"]: r for r in load_recs(p)}
    chk("R6 mark_hit：hits+1、last_hit 更新",
        recs["m-aa"]["hits"] == 1 and recs["m-aa"]["last_hit"] == T0
        and recs["m-bb"].get("hits", 0) == 0, recs)
    QM.mark_hit(p, ["m-aa"], now=T0 + 300)
    recs = {r["mid"]: r for r in load_recs(p)}
    chk("R6 10 分钟内再注入不重复写盘",
        recs["m-aa"]["hits"] == 1 and recs["m-aa"]["last_hit"] == T0, recs["m-aa"])
    QM.mark_hit(p, ["m-aa", "m-bb"], now=T0 + 601)
    recs = {r["mid"]: r for r in load_recs(p)}
    chk("R6 节流窗过后再注入照记（两条一批各自 +1）",
        recs["m-aa"]["hits"] == 2 and recs["m-aa"]["last_hit"] == T0 + 601
        and recs["m-bb"]["hits"] == 1 and recs["m-bb"]["last_hit"] == T0 + 601, recs)
    # 包装层：注入即记；紧接着再注入被节流
    p2 = newfile([
        jline(ts=T0 - 3, scope="contact", id="u1", text="pizza wrap one", mid="w-1"),
        jline(ts=T0 - 2, scope="contact", id="u1", text="pizza wrap two", mid="w-2"),
        jline(ts=T0 - 1, scope="contact", id="u1", text="wrap three", mid="w-3"),
    ])
    QM._MARK_THROTTLE.clear()
    # 2026-11-30 主会话裁决：只有 keyword 模式才记命中——默认（recent）模式下
    # 流水仍是只读的（保持从前）。所以「注入即记 / 节流不重写」这组断言在开关
    # 开着时验；默认模式另用一份干净文件钉「逐字节不变」（p2 在上面已被
    # 直接调用的 mark_hit 改写过，不能拿来验「不写」）。
    p_ro = newfile([
        jline(ts=T0 - 3, scope="contact", id="u9", text="quiet pizza one", mid="q-1"),
        jline(ts=T0 - 2, scope="contact", id="u9", text="quiet pizza two", mid="q-2"),
    ])
    set_rc({})          # 这条要验的是「默认」模式——前面的用例可能把开关留在了 keyword
    _mode_default = A._memory_recall_mode()
    _before_default = open(p_ro, "rb").read()
    _mtime_default = os.path.getmtime(p_ro)
    with patched(A, MEMORY_STREAM_PATH=p_ro):
        A.memory_snippets("contact", "u9", 2)
    chk("R6 默认（recent）模式下注入不写记忆文件（逐字节不变、修改时间不变、不记命中）",
        _mode_default == "recent"
        and open(p_ro, "rb").read() == _before_default
        and os.path.getmtime(p_ro) == _mtime_default
        and all(r.get("hits", 0) == 0 and not r.get("last_hit") for r in load_recs(p_ro)),
        ("mode=%s" % _mode_default, load_recs(p_ro)))
    set_rc({"memory_recall": "keyword"})
    with patched(A, MEMORY_STREAM_PATH=p2):
        got_wrap = A.memory_snippets("contact", "u1", 2)
    injected = [ln.split("] ", 1)[1] for ln in got_wrap]
    recs = {r["mid"]: r for r in load_recs(p2)}
    chk("R6 memory_snippets 注入的是最近 2 条且注入即记",
        injected == ["pizza wrap two", "wrap three"]
        and recs["w-2"]["hits"] == 1 and recs["w-3"]["hits"] == 1
        and recs["w-1"].get("hits", 0) == 0, (injected, recs))
    with patched(A, MEMORY_STREAM_PATH=p2):
        A.memory_snippets("contact", "u1", 2)
    recs = {r["mid"]: r for r in load_recs(p2)}
    chk("R6 紧接着再注入被节流（不重复写盘）",
        recs["w-2"]["hits"] == 1 and recs["w-3"]["hits"] == 1, recs)
    set_rc({})
    # 写盘失败（只读文件）不抛异常
    p3 = newfile([
        jline(ts=T0 - 1, scope="contact", id="u1", text="ro pizza", mid="ro-1"),
    ])
    os.chmod(p3, 0o444)
    try:
        QM._MARK_THROTTLE.clear()
        try:
            QM.mark_hit(p3, ["ro-1"], now=T0 + 5000)
            no_raise = True
        except Exception as e:  # pragma: no cover
            no_raise = False
            extra = repr(e)
        recs = {r["mid"]: r for r in load_recs(p3)}
        chk("R6 写盘失败不抛异常", no_raise)
        chk("R6 写盘失败时条目未被改（只读文件挡住了 replace）",
            recs["ro-1"].get("hits", 0) == 0, recs["ro-1"])
    finally:
        os.chmod(p3, 0o644)


# ----------------------------------------------------------- R7 topic 来源
def t7():
    hist = [   # 旧→新（daemon.history / _NullDaemon.history 的真实返回顺序）
        {"ts": 1001, "text": "对方更早的话P4", "is_bot": False,
         "sender_name": "小张", "sender_id": "10001"},
        {"ts": 1002, "text": "对方话P3", "is_bot": False,
         "sender_name": "小王", "sender_id": "10002"},
        {"ts": 1003, "text": "对方话P2", "is_bot": False,
         "sender_name": "小张", "sender_id": "10001"},
        {"ts": 1004, "text": "机器人插话AT", "is_bot": True,
         "sender_name": "bot", "sender_id": "bot"},
        {"ts": 1005, "text": "对方新话P1", "is_bot": False,
         "sender_name": "小张", "sender_id": "10001"},
        {"ts": 1006, "text": "机器人回的话BT", "is_bot": True,
         "sender_name": "bot", "sender_id": "bot"},
    ]
    # 最近三条非机器人 = P3、P2、P1（旧→新拼进 topic，机器人的话与第 4 条不进）
    want_topic = "现在的话Q\n对方话P3\n对方话P2\n对方新话P1"
    real_recall = QM.recall

    def cap_recall(path, scope, cid, limit=12, mode="recent", topic="", now=None):
        CAP.append({"scope": scope, "cid": cid, "mode": mode, "topic": topic})
        return real_recall(path, scope, cid, limit, mode=mode, topic=topic, now=now)

    set_rc({})   # 缺省 recent
    with patched(QM, recall=cap_recall), \
            patched(A, PROMPT_V2_FORCE=True, VCAP_FORCE=False,
                    log_usage=_noop, _log_context_dump=_noop):
        CAP.clear()
        A.build_messages(NullDaemon(history=hist), group_msg("现在的话Q", "h30"))
        g = list(CAP)
    chk("R7 群消息恰好触发 2 次 recall（群 + 发言者）", len(g) == 2, g)
    scopes = sorted(x["scope"] for x in g)
    chk("R7 两个 scope：group + contact", scopes == ["contact", "group"], g)
    chk("R7 群聊 topic＝当前消息＋最近 3 条对方消息（不含机器人的话、不含第 4 条）",
        all(x["topic"] == want_topic for x in g),
        [x["topic"] for x in g])
    chk("R7 缺省配置下 mode=recent", all(x["mode"] == "recent" for x in g), g)
    # 私聊消息同题
    phist = [   # 旧→新（同上）
        {"ts": 2000, "text": "私聊对方话P2", "is_bot": False,
         "sender_name": "小张", "sender_id": "10001"},
        {"ts": 2001, "text": "私聊对方话P1", "is_bot": False,
         "sender_name": "小张", "sender_id": "10001"},
        {"ts": 2002, "text": "机器人私聊回话BT2", "is_bot": True,
         "sender_name": "bot", "sender_id": "bot"},
    ]
    want_priv = "私聊现在的话\n私聊对方话P2\n私聊对方话P1"
    with patched(QM, recall=cap_recall), \
            patched(A, PROMPT_V2_FORCE=True, VCAP_FORCE=False,
                    log_usage=_noop, _log_context_dump=_noop):
        CAP.clear()
        A.build_messages(NullDaemon(history=phist),
                         private_msg("私聊现在的话", "p30"))
        pr = list(CAP)
    chk("R7 私聊 topic 同规则（对方=非机器人）",
        len(pr) == 2 and all(x["topic"] == want_priv for x in pr),
        [x["topic"] for x in pr])
    pr_contact = [x for x in pr if x["scope"] == "contact"]
    chk("R7 私聊发言者记忆 scope=contact id=sender",
        len(pr_contact) == 1 and pr_contact[0]["cid"] == "10001", pr)
    # 没有任何历史时只有当前消息
    with patched(QM, recall=cap_recall), \
            patched(A, PROMPT_V2_FORCE=True, VCAP_FORCE=False,
                    log_usage=_noop, _log_context_dump=_noop):
        CAP.clear()
        A.build_messages(NullDaemon(history=[]), group_msg("冷启动第一句Q0", "h31"))
        e0 = list(CAP)
    chk("R7 没有任何历史时 topic 只有当前消息",
        len(e0) == 2 and all(x["topic"] == "冷启动第一句Q0" for x in e0),
        [x["topic"] for x in e0])
    # 模式随配置流进 recall
    set_rc({"memory_recall": "keyword"})
    with patched(QM, recall=cap_recall), \
            patched(A, PROMPT_V2_FORCE=True, VCAP_FORCE=False,
                    log_usage=_noop, _log_context_dump=_noop):
        CAP.clear()
        A.build_messages(NullDaemon(history=hist), group_msg("现在的话Q", "h32"))
        g2 = list(CAP)
    chk("R7 配置 keyword 时 recall 收到 mode=keyword（topic 同步传入）",
        len(g2) == 2 and all(x["mode"] == "keyword"
                             and x["topic"] == want_topic for x in g2), g2)
    set_rc({})


CAP = []


# ----------------------------------------------------------- R8 界面与登记
UI_DESC = ("只带最近的＝现在的做法；先挑与话题相关的＝先挑和当前话题有关的旧记忆，"
           "不够再用最近的补，总条数不变。挑出来的旧记忆会带日期，模型看得到新旧。")


def t8():
    _RC.unlink(missing_ok=True)
    g = get_cfg()
    chk("R8 GET 缺键默认 recent", g.get("memory_recall") == "recent", g.get("memory_recall"))
    chk("R8 缺键时不动磁盘", not _RC.exists(), str(_RC))
    for sent, want in (("keyword", "keyword"), ("recent", "recent"),
                       ("other", "recent"), (1, "recent"), (None, "recent")):
        r = post_cfg({"memory_recall": sent})
        g = get_cfg()
        disk = json.loads(_RC.read_text(encoding="utf-8")) if _RC.is_file() else {}
        ok = bool(r) and r[0] == 200 and g.get("memory_recall") == want \
            and disk.get("memory_recall") == want
        chk("R8 POST %s → 读回/落盘都是 %s" % (json.dumps(sent), want), ok,
            (r[0] if r else None, g.get("memory_recall"), disk.get("memory_recall")))
    # 与既有键同存互不覆盖
    post_cfg({"memory_recall": "keyword", "dyn_ctx_enabled": False})
    g = get_cfg()
    chk("R8 同一次保存与既有键各存各的",
        g.get("memory_recall") == "keyword" and g.get("dyn_ctx_enabled") is False, g)
    # 页面：源码字符串层
    # WP-36：页面脚本已抽到 assets/ui-page.js，取「单文件形态」源码（不再依赖 cwd）
    src = _ui_page.ui_source()
    chk("R8 页面有下拉保存入口（memory_recall 走 /api/reply-config）",
        "saveKVLoad('/api/reply-config',{memory_recall:this.value}" in src)
    chk("R8 两个选项文案齐", "只带最近的" in src and "先挑与话题相关的" in src)
    chk("R8 说明文案齐全", UI_DESC in src)
    # 页面：node 渲染层（stLean 卡）
    if not shutil.which("node"):
        chk("R8 页面渲染（需要 node）", False, "找不到 node")
        return
    page = re.search(r"<script>(.*?)</script>", src, re.S).group(1)
    a = re.search(r"^function stLean\(rv\)\{", page, re.M)
    b = re.search(r"^function stDyn\(rv\)\{", page, re.M)
    code = page[a.start():b.start()].rstrip() + "\n"
    work = pathlib.Path(tempfile.mkdtemp(prefix="qqbot_memrecall_ui_"))
    try:
        jf = work / "harness.js"
        jf.write_text(
            "const input=JSON.parse(require('fs').readFileSync(process.argv[2],'utf8'));"
            "const mod=new Function('rv',input.code+'\\nreturn stLean(rv);');"
            "const out={};out.off=mod({});"
            "out.on=mod({memory_recall:'keyword'});"
            "process.stdout.write(JSON.stringify(out));", encoding="utf-8")
        inp = work / "in.json"
        inp.write_text(json.dumps({"code": code}, ensure_ascii=False), encoding="utf-8")
        r = subprocess.run(["node", str(jf), str(inp)], capture_output=True,
                           text=True, encoding="utf-8", timeout=120)
        if r.returncode != 0:
            chk("R8 页面能在 node 里跑起来", False, (r.stderr or "")[:300])
            return
        out = json.loads(r.stdout)
        off, on = out.get("off") or "", out.get("on") or ""
        chk("R8 页面能在 node 里跑起来", True)
        chk("R8 缺省：recent 选中、keyword 未选",
            '<option value="recent" selected>' in off
            and '<option value="keyword" selected>' not in off, off[-400:])
        chk("R8 开关开：keyword 选中、recent 未选",
            '<option value="keyword" selected>' in on
            and '<option value="recent" selected>' not in on, on[-400:])
        attrs = re.findall(r'\sonchange="([^"]*)"', off)
        chk("R8 memory_recall 保存入口恰好一次",
            sum(1 for x in attrs if "memory_recall:this.value" in x) == 1, attrs)
        bal = len(re.findall(r"<div\b", off)) - len(re.findall(r"</div>", off))
        chk("R8 卡片 div 闭合平衡", bal == 0, bal)
        chk("R8 原有「精简上下文」控件原样还在（缺省渲染为勾选）",
            '<input type="checkbox" checked onchange="saveLeanCtx(this.checked)">'
            in off, off[:400])
    finally:
        shutil.rmtree(str(work), ignore_errors=True)


# ----------------------------------------------------------- J6 读失败静默
def t9():
    set_rc({"memory_recall": "keyword"})
    with patched(A, MEMORY_STREAM_PATH=os.path.join(_SMOKE_OWN_DATA_DIR,
                                                    "no_such_flow.jsonl")):
        chk("J6 文件不存在 → 空列表（recent）",
            A.memory_snippets("contact", "u1", 5) == [])
        chk("J6 文件不存在 → 空列表（keyword+topic 也不抛）",
            A.memory_snippets("contact", "u1", 5, topic="pizza") == [])
    dpath = os.path.join(_SMOKE_OWN_DATA_DIR, "dir_as_flow")
    os.makedirs(dpath, exist_ok=True)
    with patched(A, MEMORY_STREAM_PATH=dpath):
        chk("J6 路径是目录（IsADirectoryError）→ 空列表不抛",
            A.memory_snippets("contact", "u1", 5, topic="pizza") == [])
    set_rc({})


# --------------------------------------- S1/S2/S3/默认不变（2026-12-01 追加）
def _mem_lines(system, header):
    """从 system 提示词里抠出某段记忆行（「### 关于本群」/「### 关于发言者」）。
    记忆行是单行文本（150 字截断）；下一个「### 关于发言者」段头或块间空行
    （\n\n）之前的内容就是本段。抠不到 → []。"""
    i = system.find(header + "\n")
    if i < 0:
        return []
    rest = system[i + len(header) + 1:]
    for sep in ("\n### 关于发言者", "\n\n"):
        j = rest.find(sep)
        if j >= 0:
            rest = rest[:j]
    return rest.split("\n")


_BUILD_STUBS = dict(PROMPT_V2_FORCE=True, VCAP_FORCE=False,
                    log_usage=_noop, _log_context_dump=_noop)


def t10():
    """S1 端到端：keyword 模式下相关旧记忆不再被补足的无关记忆挤掉。
    6 条相关旧记忆（3–60 天前，都含话题词）+ 20 条更新无关记忆（1–2 天前）；
    修前（不传 limit）：recall 攒 12 条、注入块只取尾部 n_gmem=5 条 → 全是注水；
    修后（传 limit=n_gmem=5）：5 个名额全给得分最高的相关条目。"""
    now = int(time.time())
    day = 86400
    lines = []
    for i, d in enumerate((3, 10, 17, 24, 38, 60)):
        lines.append(jline(ts=now - d * day - i, scope="group", id="660001",
                           text="披萨旧事%d（%d天前的相关记忆）" % (i, d),
                           mid="rel-%d" % i))
    for i in range(20):
        lines.append(jline(ts=now - 3600 * (i + 1), scope="group", id="660001",
                           text="注水条目%d（与话题无关）" % i, mid="fill-%d" % i))
    flow = newfile(lines)
    hist = [{"ts": now - 60 * (20 - i), "text": "群里聊披萨的话%d" % (i + 1),
             "is_bot": False, "sender_name": "小张", "sender_id": "10001"}
            for i in range(20)]   # 旧→新
    set_rc({"memory_recall": "keyword"})
    with patched(A, MEMORY_STREAM_PATH=flow, dyn_ctx_enabled=lambda: False,
                 **_BUILD_STUBS), patched(QM, _MARK_THROTTLE={}):
        msgs, _ = A.build_messages(
            NullDaemon(history=hist),
            group_msg("聊聊披萨聚会吧", "s10a", chat_id="660001"))
    g_lines = _mem_lines(msgs[0]["content"], "### 关于本群")
    n_rel = sum(1 for x in g_lines if "披萨旧事" in x)
    chk("S1 端到端 keyword：「关于本群」注入至少 3 条相关旧记忆（修前为 0）",
        n_rel >= 3, g_lines)
    chk("S1 端到端 keyword：注入行数不超过 n_gmem=5（ctx_k=32 档、dyn_ctx 关）",
        0 < len(g_lines) <= 5, g_lines)
    chk("S1 相关条数(6)超过名额(5)时按分取最高（最旧的 60 天那条出局）",
        n_rel == 5 and "披萨旧事5" not in "".join(g_lines), g_lines)
    set_rc({})


def t11():
    """S2 话题方向：daemon.history 旧→新，[-3:] 取尾部最近三条非机器人行；
    对照：只有 2 条对方行时两条都进 topic；两处调用分别带 limit=n_gmem/n_cmem。"""
    now = int(time.time())
    captured = []

    def cap_snippets(scope, cid, limit=12, topic=""):
        captured.append({"scope": scope, "cid": cid,
                         "limit": limit, "topic": topic})
        return []

    hist = [{"ts": now - 60 * (20 - i), "text": "对方行%d" % (i + 1),
             "is_bot": False, "sender_name": "小张", "sender_id": "10001"}
            for i in range(20)]   # 旧→新：行1 最旧、行20 最新
    set_rc({})
    with patched(A, memory_snippets=cap_snippets, dyn_ctx_enabled=lambda: False,
                 **_BUILD_STUBS):
        captured.clear()
        A.build_messages(NullDaemon(history=hist), group_msg("现在这句", "s11a"))
        topics = [x["topic"] for x in captured]
        limits = [x["limit"] for x in captured]
    chk("S2 群消息截获两处 memory_snippets 调用", len(topics) == 2, topics)
    chk("S2 topic 含第 18/19/20 行（最近三条，不是最早的 1/2/3）",
        all({"对方行18", "对方行19", "对方行20"} <= set(t.split("\n"))
            for t in topics), topics)
    chk("S2 topic 不含第 1/2/3 行（近 20 条里最早的三条，按整行比对）",
        all(not ({"对方行1", "对方行2", "对方行3"} & set(t.split("\n")))
            for t in topics), topics)
    chk("S2 两处调用传 limit=n_gmem=5 / n_cmem=4（ctx_k=32 档、dyn_ctx 关）",
        limits == [5, 4], limits)
    with patched(A, memory_snippets=cap_snippets, dyn_ctx_enabled=lambda: False,
                 **_BUILD_STUBS):
        captured.clear()
        A.build_messages(NullDaemon(history=hist[:2]),
                         group_msg("现在这句", "s11b"))
        topics2 = [x["topic"] for x in captured]
    chk("S2 对照：只有 2 条对方行 → 两条都进 topic（行为不变）",
        len(topics2) == 2
        and all(("对方行1" in t and "对方行2" in t) for t in topics2), topics2)


def t12():
    """默认（recent）模式逐字节不变：limit=5 输出 == 默认 12 条输出的最后
    5 行；端到端注入块（群 + 发言者两段）等于默认输出的对应尾部。"""
    now = int(time.time())
    lines = [jline(ts=now - 3600 * (30 - i), scope="group", id="770001",
                   text="本群条目%02d" % i, mid="g-%02d" % i) for i in range(30)]
    lines += [jline(ts=now - 3600 * (30 - i), scope="contact", id="10001",
                    text="发言者条目%02d" % i, mid="c-%02d" % i) for i in range(30)]
    flow = newfile(lines)
    set_rc({})
    with patched(A, MEMORY_STREAM_PATH=flow):
        full_g = A.memory_snippets("group", "770001")
        five_g = A.memory_snippets("group", "770001", 5)
        full_c = A.memory_snippets("contact", "10001")
        five_c = A.memory_snippets("contact", "10001", 5)
    chk("S默认 group：limit=5 输出 = 默认 12 条输出的最后 5 行",
        five_g == full_g[-5:], (five_g, full_g[-5:]))
    chk("S默认 contact：limit=5 输出 = 默认 12 条输出的最后 5 行",
        five_c == full_c[-5:], (five_c, full_c[-5:]))
    hist = [{"ts": now - 30, "text": "随便一句", "is_bot": False,
             "sender_name": "小张", "sender_id": "10001"}]
    with patched(A, MEMORY_STREAM_PATH=flow, dyn_ctx_enabled=lambda: False,
                 **_BUILD_STUBS):
        msgs, _ = A.build_messages(
            NullDaemon(history=hist),
            group_msg("现在这句", "s12", chat_id="770001"))
    g_lines = _mem_lines(msgs[0]["content"], "### 关于本群")
    c_lines = _mem_lines(msgs[0]["content"], "### 关于发言者")
    with patched(A, MEMORY_STREAM_PATH=flow):
        want_g = full_g[-len(g_lines):] if g_lines else []
        want_c = full_c[-len(c_lines):] if c_lines else []
    chk("S默认 端到端：「关于本群」注入块 = 默认输出的尾部（传 limit 前后逐字节一致）",
        bool(g_lines) and g_lines == want_g, (g_lines, want_g))
    chk("S默认 端到端：「关于发言者」注入块 = 默认输出的尾部（逐字节一致）",
        bool(c_lines) and c_lines == want_c, (c_lines, want_c))


def t13():
    """S3 确定序：content_keywords 跨进程与 PYTHONHASHSEED 无关（子进程两遍
    seed=1/2 同果）；截断保留文本开头的关键词、上限仍 48。"""
    scripts_dir = os.path.abspath(os.path.join("plugins", "qq-bot", "scripts"))
    work = pathlib.Path(tempfile.mkdtemp(prefix="qqbot_kwdet_"))
    try:
        # 首段专有词（玄铁令牌…）→ 40 个互不相同、非停用词的中段汉字（≈77 个
        # n-gram，总 n-gram 远超 48）→ 尾段专有词（夸克墨水…）排在最后
        text = ("玄铁令牌馆开张了"
                + "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥"
                  "金木水火土风雨雷电山川湖海春夏秋冬晨昏昼夜"
                + "夸克墨水铺收摊了")
        tf = work / "kw_text.txt"
        tf.write_text(text, encoding="utf-8")
        child = (
            "import sys, json\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import qq_memory as QM\n"
            "text = open(sys.argv[2], encoding='utf-8').read()\n"
            "print(json.dumps(sorted(QM.content_keywords(text)),"
            " ensure_ascii=False))\n"
        )
        cf = work / "kw_child.py"
        cf.write_text(child, encoding="utf-8")
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1",
                   PYTHONIOENCODING="utf-8")
        outs = []
        for seed in ("1", "2"):
            r = subprocess.run(
                [sys.executable, str(cf), scripts_dir, str(tf)],
                capture_output=True, encoding="utf-8",
                env=dict(env, PYTHONHASHSEED=seed), timeout=120)
            if r.returncode != 0:
                chk("S3 子进程能跑起来（seed=%s）" % seed, False,
                    (r.stderr or "")[:300])
                return
            outs.append(json.loads(r.stdout))
        chk("S3 PYTHONHASHSEED=1 与 =2 两次结果相同（改前受哈希种子影响）",
            outs[0] == outs[1], outs)
        chk("S3 截断保留文本最前面那段的关键词（开头专有词在）",
            all(w in outs[0] for w in ("玄铁", "铁令", "令牌", "玄铁令")),
            outs[0])
        chk("S3 结尾专有词被截掉（不在 48 个里）",
            not any(w in outs[0] for w in ("夸克", "克墨", "墨水")), outs[0])
        chk("S3 上限仍是 48", len(outs[0]) == 48, len(outs[0]))
    finally:
        shutil.rmtree(str(work), ignore_errors=True)


def t14():
    """附带：keyword 注入只记注入的——hits>0 的条目数 ≤ limit。"""
    now = int(time.time())
    lines = [jline(ts=now - 86400 * (10 - i) - i, scope="contact", id="u20",
                   text="披萨命中条目%d" % i, mid="hk-%d" % i) for i in range(8)]
    flow = newfile(lines)
    set_rc({"memory_recall": "keyword"})
    with patched(A, MEMORY_STREAM_PATH=flow), patched(QM, _MARK_THROTTLE={}):
        got = A.memory_snippets("contact", "u20", 4, topic="聊聊披萨")
    recs = load_recs(flow)
    hit_mids = sorted(r["mid"] for r in recs
                      if int(r.get("hits", 0) or 0) > 0)
    chk("S5 keyword 注入 limit=4：hits>0 的条目恰好 4 条且都是注入的那批",
        len(got) == 4 and len(hit_mids) == 4
        and set(hit_mids) <= {"hk-%d" % i for i in range(8)},
        (len(got), hit_mids))
    set_rc({})


def main():
    with cleanup_tmp():
        chk("0 隔离生效：数据目录在临时目录",
            str(pathlib.Path(A.DATA_DIR).resolve()).startswith(
                str(pathlib.Path(_SMOKE_OWN_DATA_DIR).resolve())),
            A.DATA_DIR)
        t0()
        t1()
        t2()
        t4()
        t5()
        t6()
        t7()
        t8()
        t9()
        t10()
        t11()
        t12()
        t13()
        t14()
    print()
    print("失败 %d 项" % len(fails) if fails else "全部通过 ✓")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
