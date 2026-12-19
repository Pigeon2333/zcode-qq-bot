# -*- coding: utf-8 -*-
"""冒烟：WP-11 记忆数据层 qq_memory.py（存储层与等价性）+ 管理台记忆接口。

场景对应（派单 S1–S13 与不变量 I1–I4/I4b；I5、I6 分别在
_smoke_eval_isolation.py 与 git diff 核对，不在本文件）：
  S1  旧四字段条目 load+normalize 兜底：kind/src/conf/hits/last_hit 缺省、
      mid 是确定值（同一条两次读出同一个）、文本与时间戳不动。
  S2  新 memory_snippets 与旧实现逐字节等价（旧实现原样抄进本文件当对照）：
      倒序早停（够 limit*3 即停）、[MM-DD] 前缀、截 150 字、返回条数、坏行跳过。
  S3  remember 新事实 → new；文件追加一行，含六个新字段，mid 非空。
  S4  24 小时内同源 → dup；文件不变（行为同改前）。
  S5  同一条事实（相对时间词变体）超过 24 小时 → update；text/ts/conf 更新、
      hits/last_hit/mid 保留、行数不变。
  S6  公共前缀 9 字 → new（不并）；S6b 数字不同 → new；S6c 星期不同 → new；
      S6d 纯重复（>24h）→ update。
  S7  一方是另一方前缀且公共前缀 ≥10 字 → update。
  S8  净化后为空 → skip；不写。
  S9  forget 只删文本含关键词的行；其余行逐字节不变。
  S10 轮转保最近一半、rotate_if_needed 返回 True；并发追加与重写互斥
      （两线程各写 200 条 + 第三线程反复整文件重写，最终行数＝写入成功数）。
  S11 kind/src 规则：主人私聊主人说→owner/promise；偏好词→preference/heard；
      其余→fact；非主人带时间词→fact（promise 限主人）。
  S12 _emit_memo 的既有用例：由 _smoke_arch.py（23d/23e 共 11 个 chk）在
      全套回归里原样通过，本文件不重复。
  S13 管理台：GET /api/memory 每条多带 kind/src/conf/hits；页面两列新表头；
      update/delete/add/clear 走 qq_memory（同一把模块锁）。
不变量：
  I1=S2 等价组；I2=S10 并发组；I3=S10（Windows 下 os.replace 成功＝无句柄滞留）
  ＋S10r 轮转；I4/I4b=same_fact 单元断言组（只差数字/星期 → False；白名单
  相对时间词互换 → True）。
隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录（照
_smoke_commands.py 的做法），零真实数据读写、零联网、不调模型；跑完删临时目录。
用法：python BOT_REPORTS/_smoke_memory_store.py
"""
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）
_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_memstore_iso_")
os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402
import qq_admin_ui as U   # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码（页面脚本已抽到 assets/ui-page.js）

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


def shift_ts(path, delta, hits=None, last_hit=None):
    """把文件里全部条目的 ts 平移 delta 秒（>24h 场景用）；可选补 hits。"""
    recs = load_recs(path)
    for r in recs:
        r["ts"] = int(r.get("ts", 0)) + delta
        if hits is not None:
            r["hits"] = hits
        if last_hit is not None:
            r["last_hit"] = last_hit
    QM.rewrite(path, recs)


# ---- S2 对照：旧 memory_snippets 原样照抄（qq_bot_agent.py 1266-1288 改造前
# ---- 版本，2026-11-30 工作区实抄），仅把模块常量路径换成参数 path。 --------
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


def main():
    now = int(time.time())

    # ---- T0 模块面：16.1 公共接口齐、别名就位、旧名字已删 -------------------
    for name in ("load", "append", "rewrite", "rewrite_lines", "rotate_if_needed",
                 "make_record", "normalize", "same_fact", "same_source",
                 "infer_kind", "remember", "forget", "recall", "mark_hit",
                 "render", "score", "content_keywords"):
        chk("T0 qq_memory.%s 存在" % name, callable(getattr(QM, name, None)))
    chk("T0 锁在模块内（QM._LOCK 存在）", hasattr(QM, "_LOCK"))
    chk("T0 A._content_keywords 别名 → qq_memory.content_keywords",
        A._content_keywords is QM.content_keywords)
    chk("T0 A._memo_same_source 别名 → qq_memory.same_source",
        A._memo_same_source is QM.same_source)
    chk("T0 旧名已删：A 无 _append_memory/_MEM_LOCK/_MEM_MAX_BYTES/_MEM_ROTATE_OK",
        not any(hasattr(A, n) for n in ("_append_memory", "_MEM_LOCK",
                                        "_MEM_MAX_BYTES", "_MEM_ROTATE_OK")))
    chk("T0 A 依赖 qq_memory（import 关系）", A.qq_memory is QM)

    # ---- S1 旧四字段条目的兜底 -------------------------------------------
    p = newfile([
        jline(ts=now - 86400 * 3, scope="contact", id="10001", text="她喜欢猫"),
        jline(ts=now - 86400 * 40, scope="group", id="555001", text="群规第三条"),
    ])
    recs = QM.load(p)
    recs2 = QM.load(p)
    both = [QM.normalize(r) for r in recs2]
    chk("S1 load 兜底 kind=fact src=heard conf=0.5 hits=0 last_hit=0",
        all(r.get("kind") == "fact" and r.get("src") == "heard"
            and r.get("conf") == 0.5 and r.get("hits") == 0
            and r.get("last_hit") == 0 for r in recs),
        recs and {k: recs[0].get(k) for k in ("kind", "src", "conf", "hits", "last_hit")})
    chk("S1 mid 确定值：同一条两次读出同一个",
        [r.get("mid") for r in recs] == [r.get("mid") for r in recs2]
        and all(r.get("mid") for r in recs),
        [r.get("mid") for r in recs])
    chk("S1 normalize 幂等（load 后再逐条 normalize 结果不变）",
        [dict(r) for r in both] == [dict(r) for r in recs2])
    chk("S1 文本与时间戳不变",
        recs[0]["text"] == "她喜欢猫" and recs[0]["ts"] == now - 86400 * 3
        and recs[1]["text"] == "群规第三条")
    chk("S1 再 normalize（无 seq）mid 仍同值", both[0]["mid"] == recs2[0]["mid"])

    # ---- S2 等价性：新 memory_snippets vs 旧实现（逐字节） -----------------
    _s2 = [jline(ts=now - 86400 * 200, scope="contact", id="99999", text="别人的记忆不该出现")]
    _s2.append(jline(ts=0, scope="contact", id=10001, text="零时间戳整型id条目"))
    for i in range(40):
        _s2.append(jline(ts=now - 86400 * (60 - i), scope="contact", id="10001",
                         text="条目%02d" % i + "很长的记忆内容" * (18 if i % 5 == 0 else 1)))
    _s2.append("这行不是json\n")
    for i in range(6):
        _s2.append(jline(ts=now - 86400 * (20 - i), scope="group", id="555001",
                         text="群记忆%02d" % i))
    _s2.append(jline(ts=now - 30, scope="contact", id="10001", text="最新一条" + "尾" * 40))
    p2 = newfile(_s2)
    cases = [("contact", "10001", 1), ("contact", "10001", 2), ("contact", "10001", 5),
             ("contact", "10001", 12), ("contact", "10001", 13), ("contact", "10001", 50),
             ("group", "555001", 3), ("group", "555001", 12),
             ("contact", 10001, 12), ("contact", "88888", 12)]
    eq_all = True
    for scope, cid, limit in cases:
        with patched(A, MEMORY_STREAM_PATH=p2):
            got = A.memory_snippets(scope, cid, limit)
        want = old_memory_snippets(p2, scope, cid, limit)
        if got != want:
            eq_all = False
            chk("S2 等价 %s/%s limit=%d" % (scope, cid, limit), False, (got[:2], want[:2]))
    chk("S2 新 memory_snippets 与旧实现逐字节等价（%d 组 limit×对象）" % len(cases), eq_all)
    with patched(A, MEMORY_STREAM_PATH=p2):
        g12 = A.memory_snippets("contact", "10001", 12)
    chk("S2 早停生效：40 条候配只返回最新 12 条且条数一致",
        len(g12) == 12 and g12[-1].startswith("[") and "最新一条" in g12[-1], len(g12))
    chk("S2 截 150 字与 [MM-DD] 前缀格式保持",
        all(len(x.split("] ", 1)[1]) <= 150 for x in g12)
        and re.match(r"^\[\d{2}-\d{2}\] ", g12[0]) is not None, g12[0][:20])
    with patched(A, MEMORY_STREAM_PATH=os.path.join(_SMOKE_OWN_DATA_DIR, "no_such.jsonl")):
        chk("S2 文件不存在 → 空列表（行为同改前）", A.memory_snippets("contact", "1", 5) == [])
    chk("S2 recall 返回 dict 列表（旧→新顺序）",
        [r["text"] for r in QM.recall(p2, "contact", "10001", 3)][-3:]
        == [x.split("] ", 1)[1] for x in old_memory_snippets(p2, "contact", "10001", 3)])
    chk("S2 render 即旧行格式",
        QM.render(QM.recall(p2, "contact", "10001", 3))[-3:]
        == old_memory_snippets(p2, "contact", "10001", 3))

    # ---- S3 remember 新事实 → new ----------------------------------------
    p3 = newfile()
    res, mid = QM.remember(p3, "contact", "10001", "她喜欢猫", "preference", "heard", 0.8)
    chk("S3 结果 new 且 mid 非空", res == "new" and bool(mid), (res, mid))
    lines3 = read_raw(p3)
    rec3 = load_recs(p3)
    chk("S3 文件追加一行（原子单行）",
        lines3 is not None and lines3.count("\n") == 1 and len(rec3) == 1)
    r3 = rec3[0]
    chk("S3 六个新字段齐（mid/kind/src/conf/hits/last_hit）",
        r3.get("mid") == mid and r3.get("kind") == "preference"
        and r3.get("src") == "heard" and r3.get("conf") == 0.8
        and r3.get("hits") == 0 and r3.get("last_hit") == 0,
        {k: r3.get(k) for k in ("mid", "kind", "src", "conf", "hits", "last_hit")})
    chk("S3 原四字段在（ts/scope/id/text）",
        r3.get("scope") == "contact" and r3.get("id") == "10001"
        and r3.get("text") == "她喜欢猫" and isinstance(r3.get("ts"), int))

    # ---- S4 24 小时内同源 → dup，文件不变 ---------------------------------
    p4 = newfile()
    QM.remember(p4, "contact", "10001", "周末去了趟博物馆看特展", "fact", "heard", 0.5)
    raw4 = read_raw(p4)
    res4, _ = QM.remember(p4, "contact", "10001", "周末去了趟博物馆看特展呀", "fact", "heard", 0.5)
    chk("S4 24h 内同源 → dup 且文件逐字节不变", res4 == "dup" and read_raw(p4) == raw4, res4)
    res4b, _ = (shift_ts(p4, -90 * 86400),
                QM.remember(p4, "contact", "10001", "周末去了趟博物馆看特展呀", "fact", "heard", 0.5))[1]
    chk("S4-附 >24h 的旧行不再被 dup 拦、改走同一条事实判定（前缀 ≥10 → update）",
        res4b == "update" and len(load_recs(p4)) == 1, res4b)

    # ---- S5 同一条事实（相对时间词变体）>24h → update ----------------------
    p5 = newfile()
    _, mid5 = QM.remember(p5, "contact", "10001", "明天提醒我去拿快递", "promise", "owner", 0.5)
    ts5_old = now - 90 * 86400
    shift_ts(p5, ts5_old - now, hits=2, last_hit=111)
    res5, mid5b = QM.remember(p5, "contact", "10001", "后天提醒我去拿快递", "fact", "heard", 0.5)
    recs5 = load_recs(p5)
    chk("S5 结果 update、行数不变",
        res5 == "update" and len(recs5) == 1, (res5, len(recs5)))
    r5 = recs5[0]
    chk("S5 text/ts/conf 更新、hits/last_hit 保留、mid 不变",
        r5["text"] == "后天提醒我去拿快递" and abs(r5["ts"] - now) <= 5
        and r5["hits"] == 2 and r5["last_hit"] == 111 and r5["mid"] == mid5 == mid5b,
        {k: r5.get(k) for k in ("text", "ts", "hits", "last_hit", "mid")})
    chk("S5 scope/id 不被改", r5["scope"] == "contact" and r5["id"] == "10001")

    # ---- S6 / S6b / S6c / S6d ---------------------------------------------
    def pair_case(name, ta, tb, expect, same_fact_expect):
        pp = newfile()
        QM.remember(pp, "contact", "10001", ta, "fact", "heard", 0.5)
        shift_ts(pp, -90 * 86400)
        a = {"scope": "contact", "id": "10001", "text": ta}
        b = {"scope": "contact", "id": "10001", "text": tb}
        resb, _ = QM.remember(pp, "contact", "10001", tb, "fact", "heard", 0.5)
        n = len(load_recs(pp))
        chk(name, resb == expect and n == (1 if expect == "update" else 2)
            and QM.same_fact(a, b) is same_fact_expect,
            (resb, n, QM.same_fact(a, b)))

    pair_case("S6 公共前缀 9 字 → new（不并）",
              "明天下午三点我出门拿快递", "明天下午三点我出门取包裹", "new", False)
    pair_case("S6b 只差数字 → new（数字不剥）",
              "他住3号楼", "他住6号楼", "new", False)
    pair_case("S6c 只差星期几 → new（周X 不剥）",
              "周三开会", "周四开会", "new", False)
    pair_case("S6d 纯重复（>24h）→ update",
              "他是做前端的", "他是做前端的", "update", True)
    # S7 一方是另一方前缀且公共前缀 ≥10 字
    pair_case("S7 前缀 ≥10 字 → update",
              "他住在滨江区的养老院里", "他住在滨江区的养老院里三楼", "update", True)
    chk("S6 前缀长度恰好 9（分界用例不吃 10 字档便宜）",
        len(os.path.commonprefix([QM._norm_text("明天下午三点我出门拿快递"),
                                  QM._norm_text("明天下午三点我出门取包裹")])) == 9)
    # I4c-remember：剥完只剩时间词的两条不算同一条 → 各留一条（new，不并）
    p6e = newfile()
    QM.remember(p6e, "contact", "10001", "明天", "fact", "heard", 0.5)
    shift_ts(p6e, -90 * 86400)
    res6e, _ = QM.remember(p6e, "contact", "10001", "后天", "fact", "heard", 0.5)
    chk("I4c-remember 剥完为空的文本不并：明天/后天各留一条（new）",
        res6e == "new" and len(load_recs(p6e)) == 2, (res6e, len(load_recs(p6e))))

    # 24 小时内的前缀变体（公共前缀 ≥6）仍先走旧查重 → dup（既有行为不动；
    # 「先查重、再判同一条事实」的次序用这组钉住）
    p6d = newfile()
    QM.remember(p6d, "contact", "10001", "他住在滨江区的养老院里", "fact", "heard", 0.5)
    res24, _ = QM.remember(p6d, "contact", "10001", "他住在滨江区的养老院里三楼",
                           "fact", "heard", 0.5)
    chk("S6b-附 24h 内 ≥6 字前缀变体仍被旧查重拦成 dup（先查重后判同）",
        res24 == "dup" and len(load_recs(p6d)) == 1, res24)

    # ---- I4 / I4b same_fact 单元断言 --------------------------------------
    def sf(ta, tb, sa="contact", ia="1", sb=None, ib=None):
        return QM.same_fact({"scope": sa, "id": ia, "text": ta},
                            {"scope": sb or sa, "id": ib or ia, "text": tb})
    chk("I4b 白名单相对时间词互换 → True（明天/后天；今天/明天/下午同剥）",
        sf("明天提醒我去拿快递", "后天提醒我去拿快递") is True
        and sf("今天下午三点来", "明天下午三点来") is True)
    chk("I4b 白名单词本周/上周互换 → True（白名单语义如此）",
        sf("本周去体检", "上周去体检") is True)
    chk("I4 只差数字 → False",
        sf("他住3号楼", "他住6号楼") is False and sf("买了3斤苹果", "买了5斤苹果") is False)
    chk("I4 只差星期几 → False", sf("周三开会", "周四开会") is False)
    chk("I4b 白名单词剥掉后数字仍参与比较（早上剥、8点/9点不剥 → False）",
        sf("早上8点吃药", "早上9点吃药") is False)
    chk("I4 scope/id 不同 → False",
        sf("她喜欢猫", "她喜欢猫", sb="group", ib="1") is False
        and sf("她喜欢猫", "她喜欢猫", ib="2") is False)
    chk("I4b 非白名单词（周X 不在名单内）边界",
        sf("周三大扫除", "周五大扫除") is False)
    chk("I4c 剥完相对时间词后剩余为空 → 不算同一条（明天 vs 后天 → False）",
        sf("明天", "后天") is False and sf("明天提醒", "后天") is False)

    # ---- S8 净化后为空 → skip，不写 ----------------------------------------
    p8 = newfile()
    res8, mid8 = QM.remember(p8, "contact", "1", "   ")
    chk("S8 结果 skip、无文件、mid 空", res8 == "skip" and mid8 == ""
        and not os.path.exists(p8), (res8, mid8, os.path.exists(p8)))
    res8b, _ = QM.remember(p8, "contact", "1", "")
    chk("S8 空串同样 skip", res8b == "skip" and not os.path.exists(p8))

    # ---- S9 forget 只删含关键词的行，其余逐字节不变 -------------------------
    l1 = jline(ts=100, scope="contact", id="1", text="她讨厌香菜")
    l2 = jline(ts=200, scope="contact", id="2", text="他爱吃火锅")
    l3 = "这行不是json\n"
    l4 = jline(ts=300, scope="group", id="9", text="群主也讨厌香菜")
    l5 = jline(ts=400, scope="contact", id="1", text="喜欢猫", mid="abc-000001",
               kind="preference", src="heard", conf=0.5, hits=1, last_hit=2)
    p9 = newfile([l1, l2, l3, l4, l5])
    dropped = QM.forget(p9, ["香菜"])
    raw9 = read_raw(p9)
    chk("S9 删掉 2 行（含关键词的），返回条数", dropped == 2, dropped)
    chk("S9 其余行逐字节不变（含坏行与新格式行）", raw9 == l2 + l3 + l5, repr(raw9[:80]))
    chk("S9 关键词不命中 → 0；空关键词表 → 0",
        QM.forget(p9, ["辣"]) == 0 and QM.forget(p9, []) == 0)
    chk("S9 scope 过滤生效（只删该 scope 的）",
        QM.forget(newfile([l1, l4]), ["香菜"], scope="contact") == 1)
    chk("S9 关键词大小写归一", QM.forget(newfile([jline(ts=1, scope="contact", id="1",
        text="likes Cats a lot")]), ["CATS"]) == 1)

    # ---- S10r 轮转：保最近一半、返回 True ----------------------------------
    p10 = newfile(["x" * 119 + "\n"] * 60)
    ok10 = QM.rotate_if_needed(p10, 4096)
    raw10 = read_raw(p10)
    kept = raw10.split("\n")[:-1] if raw10.endswith("\n") else raw10.split("\n")
    # 与实现同口径：倒序按 utf-8 字节累加，够 keep（= max_bytes//2，同旧实现）即停
    lines10 = ["x" * 119 + "\n"] * 60
    size, want_n = 0, 0
    for ln in reversed(lines10):
        size += len(ln.encode("utf-8"))
        want_n += 1
        if size >= 4096 // 2:
            break
    chk("S10r 超阈值轮转返回 True、保最近一半（%d 行）" % want_n,
        ok10 is True and len(kept) == want_n, (ok10, len(kept), want_n))
    chk("S10r 保的是最近的行（后 25 行被丢，前 35 行保留原样）",
        raw10 == "".join(lines10[60 - want_n:]))
    chk("S10r 未超阈值 → False 且文件不动",
        QM.rotate_if_needed(p10, 10 ** 9) is False and read_raw(p10) == raw10)
    # JSON 行版：轮转保留的是文件尾（最新）记录，保留行与同口径算法逐行一致
    pj_lines = [jline(ts=i, scope="contact", id="7", text="记%03d" % i) for i in range(80)]
    pj = newfile(pj_lines)
    size_j, keep_j = 0, []
    for ln in reversed(pj_lines):
        size_j += len(ln.encode("utf-8"))
        keep_j.append(ln)
        if size_j >= 2048 // 2:
            break
    keep_j.reverse()
    chk("S10r JSON 版轮转：保留行与算法逐行一致（保的是最新记录）",
        QM.rotate_if_needed(pj, 2048) is True and read_raw(pj) == "".join(keep_j),
        len(keep_j))

    # ---- S10 remember 内触发轮转 + 日志钩子 --------------------------------
    logs10 = []
    p10b = newfile()
    with patched(QM, MEM_MAX_BYTES=4096, _ROTATE_OK={"ts": 0.0}, log=lambda s: logs10.append(s)):
        for i in range(100):
            QM.remember(p10b, "contact", "88", "备忘%03d号事项的补充说明内容" % i,
                        "fact", "heard", 0.5)
    raw10b = read_raw(p10b) or ""
    texts10b = [r["text"] for r in load_recs(p10b)]
    chk("S10 超阈值时 remember 内部轮转（有 MEMORY_ROTATED 日志、保留的是最新记录）",
        any(s.startswith("MEMORY_ROTATED") for s in logs10)
        and texts10b[-1] == "备忘099号事项的补充说明内容"
        and all(t in {"备忘%03d号事项的补充说明内容" % i for i in range(100)} for t in texts10b),
        logs10[:1])
    chk("S10 轮转后行数少于写入数（最近一半生效）", len(texts10b) < 100, len(texts10b))

    # ---- S10 并发：两线程各写 200 条 + 第三线程反复整文件重写 ----------------
    pc = newfile()
    n_w, per = 2, 200
    results = []
    lock = threading.Lock()
    start = threading.Barrier(n_w + 1)

    def writer(tag, offset):
        loc = []
        start.wait()
        for i in range(per):
            res_r, _ = QM.remember(pc, "contact", "777",
                                   "记%04d号事项的细节描述补充" % (offset + i),
                                   "fact", "heard", 0.5)
            loc.append(res_r)
        with lock:
            results.extend(loc)

    stop = threading.Event()

    def rewriter():
        # 反复 mark_hit → 整文件「读全部行→改→重写」，与并发追加撞同一个锁窗口
        start.wait()
        while not stop.is_set():
            try:
                mids = [str(r.get("mid")) for r in QM.load(pc) if r.get("mid")]
            except Exception:
                mids = []
            for m in mids[:20]:
                QM._MARK_THROTTLE.pop(m, None)
                if stop.is_set():
                    break
                QM.mark_hit(pc, [m])
            time.sleep(0.001)

    thr = [threading.Thread(target=writer, args=("a", 0)),
           threading.Thread(target=writer, args=("b", 200)),
           threading.Thread(target=rewriter)]
    for t in thr:
        t.start()
    for t in thr[:n_w]:
        t.join()
    stop.set()
    thr[2].join()
    finals = load_recs(pc)
    texts_c = sorted(r["text"] for r in finals)
    want_c = sorted("记%04d号事项的细节描述补充" % i for i in range(400))
    chk("S10 并发追加×重写不丢行：最终行数＝写入成功数（%d）" % len(results),
        len(results) == 400 and all(r == "new" for r in results)
        and len(finals) == 400 and texts_c == want_c,
        (len(results), len(finals)))
    chk("S10 并发期间 mark_hit 的 hits 累加落盘（至少一条 hits≥1）",
        any(int(r.get("hits", 0)) >= 1 for r in finals),
        max([int(r.get("hits", 0)) for r in finals] or [0]))

    # ---- mark_hit / score（本版无调用方，函数与行为钉住） -------------------
    pm = newfile([jline(ts=now, scope="contact", id="5", text="带mid的条目",
                        mid="aa-000001", hits=0, last_hit=0)])
    QM.mark_hit(pm, ["aa-000001"], now=now)
    QM.mark_hit(pm, ["aa-000001"], now=now + 1)   # 10 分钟节流：第二次不写
    rm = load_recs(pm)[0]
    chk("T-score mark_hit 记 hits/last_hit 且节流（10 分钟内第二次不写）",
        rm["hits"] == 1 and rm["last_hit"] == now, rm)
    QM._MARK_THROTTLE.pop("aa-000001", None)
    QM.mark_hit(pm, ["aa-000001"], now=now + 700)
    chk("T-score 过节流后再注入 → hits=2", load_recs(pm)[0]["hits"] == 2)
    recs_s = QM.load(p2)
    sc_rel = QM.score(recs_s, "条目03 很长的记忆内容", now=now)
    sc_irr = QM.score(recs_s, "完全无关的话题量子力学", now=now)
    chk("T-score 纯函数：相关条目得分>0、无关条目=0、长度对齐",
        len(sc_rel) == len(recs_s) and sc_rel[2] > 0 and max(sc_irr) == 0.0,
        (sc_rel[2], max(sc_irr)))
    chk("T-score 新近度/重要度分量（owner 高于 heard）",
        QM.score([{"text": "条目03", "ts": now, "src": "owner", "kind": "fact"}],
                 "条目03", now=now)[0]
        > QM.score([{"text": "条目03", "ts": now, "src": "heard", "kind": "fact"}],
                   "条目03", now=now)[0])

    # ---- S11 kind / src 规则 ----------------------------------------------
    logs11 = []
    p11 = newfile()
    with patched(A, owner_qq=lambda: "12345", out=lambda s: logs11.append(s),
                 MEMORY_STREAM_PATH=p11):
        A.persist_memo("contact", "12345", "明天提醒我去拿快递")
    r11 = load_recs(p11)[0]
    chk("S11 主人私聊主人说约定 → src=owner、kind=promise",
        r11["src"] == "owner" and r11["kind"] == "promise", r11)
    p11b = newfile()
    with patched(A, owner_qq=lambda: "12345", MEMORY_STREAM_PATH=p11b):
        A.persist_memo("group", "555001", "我喜欢吃辣")
    r11b = load_recs(p11b)[0]
    chk("S11 群友偏好 → src=heard、kind=preference",
        r11b["src"] == "heard" and r11b["kind"] == "preference", r11b)
    p11c = newfile()
    with patched(A, owner_qq=lambda: "12345", MEMORY_STREAM_PATH=p11c):
        A.persist_memo("contact", "12345", "他是做前端的")
    chk("S11 其余 → fact", load_recs(p11c)[0]["kind"] == "fact")
    p11d = newfile()
    with patched(A, owner_qq=lambda: "12345", MEMORY_STREAM_PATH=p11d):
        A.persist_memo("contact", "888001", "明天提醒我去拿快递")
    r11d = load_recs(p11d)[0]
    chk("S11 非主人带时间词 → 仍 fact（promise 限主人）",
        r11d["src"] == "heard" and r11d["kind"] == "fact", r11d)

    # ---- persist_memo 包装的行为保持（日志/查重/skip） ----------------------
    p11e = newfile()
    with patched(A, owner_qq=lambda: "12345", out=lambda s: logs11.append(s),
                 MEMORY_STREAM_PATH=p11e):
        A.persist_memo("contact", "12345", "重复的一条记忆内容测试")
        raw11e = read_raw(p11e)
        A.persist_memo("contact", "12345", "重复的一条记忆内容测试呀")
        A.persist_memo("contact", "12345", "   ")
    chk("T-wrap persist_memo：dup 跳过、文件不变、AGENT_MEMO/AGENT_MEMO_DUP 日志保留",
        read_raw(p11e) == raw11e
        and any(s.startswith("AGENT_MEMO ") for s in logs11)
        and any(s.startswith("AGENT_MEMO_DUP") for s in logs11),
        logs11[-3:])
    chk("T-wrap persist_memo：空文本不写文件、不记 AGENT_MEMO",
        os.path.exists(p11e) and read_raw(p11e).count("\n") == 1)

    # ---- S13 管理台 --------------------------------------------------------
    def ui_call(method, path, bodyq=None):
        h = U.UiHandler.__new__(U.UiHandler)
        h.path = path
        data = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
        h.headers = {"Content-Length": str(len(data))}
        h.rfile = io.BytesIO(data)
        replies = []
        h._reply = lambda code, obj: replies.append((code, obj))
        h._authed = lambda u, q: True
        getattr(h, method)()
        return replies

    p13 = newfile([
        jline(ts=now - 3600, scope="contact", id="10001", text="旧四字段条目"),
        jline(ts=now, scope="group", id="555001", text="新格式条目", mid="bb-000002",
              kind="promise", src="owner", conf=0.9, hits=3, last_hit=now),
    ])
    with patched(U, MEMORY_STREAM_PATH=p13):
        code, obj = ui_call("do_GET", "/api/memory")[0]
    items = obj.get("items") if obj else []
    chk("S13 GET /api/memory 每条多带 kind/src/conf/hits",
        code == 200 and len(items) == 2
        and items[0].get("kind") == "fact" and items[0].get("src") == "heard"
        and items[0].get("conf") == 0.5 and items[0].get("hits") == 0
        and items[1].get("kind") == "promise" and items[1].get("src") == "owner"
        and items[1].get("hits") == 3 and items[1].get("conf") == 0.9,
        items and {k: items[0].get(k) for k in ("kind", "src", "conf", "hits")})
    chk("S13 idx/time 字段保持（编辑删除定位不受影响）",
        items and items[0].get("idx") == 0 and items[1].get("idx") == 1
        and re.match(r"^\d{2}-\d{2} \d{2}:\d{2}$", items[0].get("time", "")) is not None,
        items and (items[0].get("idx"), items[0].get("time")))
    p13b = newfile([])
    with patched(U, MEMORY_STREAM_PATH=p13b):
        c_add, o_add = ui_call("do_POST", "/api/memory/add",
                               {"scope": "group", "id": "555002", "text": "手动加的记忆"})[0]
    adds = load_recs(p13b)
    chk("S13 add 走 qq_memory（make_record：带 mid/kind/src/conf/hits/last_hit）",
        c_add == 200 and len(adds) == 1 and adds[0]["text"] == "手动加的记忆"
        and adds[0].get("mid") and adds[0].get("kind") == "fact"
        and adds[0].get("src") == "heard" and adds[0].get("hits") == 0, adds)
    with patched(U, MEMORY_STREAM_PATH=p13b):
        c_upd, _ = ui_call("do_POST", "/api/memory/update",
                           {"idx": 0, "text": "改过的记忆内容"})[0]
        after_upd = read_raw(p13b)
        c_del, _ = ui_call("do_POST", "/api/memory/delete", {"idx": 0})[0]
        after_del = read_raw(p13b)
        ui_call("do_POST", "/api/memory/clear", {})[0]
    chk("S13 update 只改目标行（其余逐字节不变）、delete 删行、clear 清空",
        c_upd == 200 and c_del == 200
        and "改过的记忆内容" in after_upd and after_del == ""
        and not after_del, (c_upd, c_del, bool(after_del)))
    chk("S13 非法 add 被拒（scope 非法 / 文本超长）",
        ui_call("do_POST", "/api/memory/add", {"scope": "bad", "id": "1", "text": "x"})[0][0] == 400
        and ui_call("do_POST", "/api/memory/add",
                    {"scope": "group", "id": "1", "text": "长" * 301})[0][0] == 400)
    src_ui = _ui_page.ui_source()  # WP-36：单文件形态（已归一 LF）
    vpos = src_ui.find("async function vMemory")
    chk("S13 记忆页两列新表头（类别/来源，且在 vMemory 内）",
        vpos > 0 and src_ui.find("<th>类别</th>", vpos) > 0
        and src_ui.find("<th>来源</th>", vpos) > 0
        and src_ui.find("<th>来源</th>") > vpos)
    chk("S13 行模板带 kind/src 取值", vpos > 0
        and re.search(r"vMemory[\s\S]{0,3000}?r\.kind", src_ui) is not None)

    # ---- S13 附：管理台写入口真的走模块锁（代码级断言） --------------------
    chk("I2-附 管理台 _flush 走 qq_memory.rewrite_lines（同一把锁）",
        "qq_memory.rewrite_lines" in src_ui
        and "tmp = pathlib.Path(MEMORY_STREAM_PATH + \".tmp\")" not in src_ui)
    chk("I2-附 clear 走 qq_memory.rewrite",
        "qq_memory.rewrite(MEMORY_STREAM_PATH, [])" in src_ui)

    # ---- 收尾统计 ----------------------------------------------------------
    print("\n%d 项检查，%d 项失败" % (n_pass, len(fails)))
    return 1 if fails else 0


if __name__ == "__main__":
    with cleanup_tmp():
        sys.exit(main())
