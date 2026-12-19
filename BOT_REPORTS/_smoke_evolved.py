# -*- coding: utf-8 -*-
"""冒烟：WP-13 自进化结构化（qq_evolved.py）＋本地反馈信号＋看门狗＋管理台。

场景对应（派单 E1–E18 与不变量 K1–K8）：
  E1  总开关关（默认）：注入段、_persona_stack_text 注入、evolve_tick 提示词
      与解析写法与 WP-11 落地后的代码逐字节一致（旧格式原样抄进本文件当
      对照常量 OLD_*）；新条目仍写新格式但 status=active。
  E2  开关开、新观察：evolve_tick 返回对象数组 → status=candidate、带 kind/
      evidence；evidence 不含 QQ 号（≥5 位数字串）与「@」。
  E3  开关开、解析失败（纯文本数组）→ 退回旧写法：note 照收、kind=style、
      status=candidate。
  E4  旧数据 {ts, note}：读时兜底（kind=style/status=active/score=0，mid 同一
      条每次读出同一个）；写回不破坏其它人设的条目。
  E5  candidate 累计正反馈 ≥2 → settle 转 active；不足 2 不转。
  E6  active 连续 3 个完整自然日每天都有反馈且当日负 ≥ 正 → retired；
      retired 满 30 天删除。
  E7  active 超上限按 score 淘汰回 candidate；恰好等于上限不动。
  E8  注入只带生效的：开关开只有 active、教训与风格两段；开关关全带、一段。
  E9  主人纠正：_memory_forget 删掉条目 → 当前人设最近 24h 条目各记一次负
      反馈；没删掉不记。
  E10 去重器：AGENT_SEMANTIC_DUP（_semantic_dup_check 判 Y）→ 当前人设最近
      1h 条目记一次负反馈。
  E11 对方接续（正）：回复发出满 5 分钟，同一发送者在窗口内又说话 → 注入的
      条目记一次正反馈。
  E12 对方接续（无）：窗口内对方没再说话 → 不记任何反馈；待观察条目查完即
      清掉。
  E13 对方接续（别的发送者）：同一会话另一个人说话 → 不算接续。
  E14 待观察表有界（上限 200、满则丢最旧）；daemon.history 抛异常吞掉记一行
      日志，线程不死。
  E15 互聊改判：原话含否定词（不对/你搞错了）→ 记一次负反馈；无否定词不记。
  E16 登记三处：DEFAULT_CONFIG 默认值；GET /api/evolved 多带新字段；页面有
      状态标记、反馈计数、总开关复选框。
  E17 _persona_stack_text：开关开不含 retired；开关关与旧拼接逐字节一致。
  E18 既有缺陷修复：app-config POST 白名单补 evolved_max_notes（钳 30–300，
      坏值回默认 30）/ evolved_inject_notes（钳 4–40，坏值回默认 12）——
      修复前这两个键 POST 会被静默丢弃。
不变量：
  K1=E1（开关关逐字节一致）；K2=E11（假 daemon 只被调 history，碰发消息/
  收件箱/确认直接抛错）；K3=E14（异常吞掉+守护线程）；K4=E14＋注入登记表
  过期清理（内存、有上限、按时间过期）；K5=并发追加/归纳下文件始终是完整
  JSON 且无残留 .tmp；K6=E9/E10（别人设的条目不动）；K7=E8（注入条数 ≤
  evolved_inject_notes）；K8=签名断言（evolved_notes/evolved_append）。
隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录（照
_smoke_commands.py/_smoke_memory_store.py 的做法）；零真实数据读写、零联网、
不调模型（call_glm_with_fallback 打桩）、不启停进程、不发任何消息；跑完删
临时目录。evolved.json 用「写完核对大小」的写入助手（agent 的 evolved_notes
走 mtime+size 签名缓存）。app_config.json 无缓存，普通写即可。
用法：python BOT_REPORTS/_smoke_evolved.py
"""
import contextlib
import inspect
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
_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_evolved_iso_")
os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402
import qq_admin_ui as U   # noqa: E402
import qq_common as C     # noqa: E402
import qq_evolved as E    # noqa: E402
import _ui_page           # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:240] if extra and not cond else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)


@contextlib.contextmanager
def cleanup_tmp():
    """失败跑也不留隔离目录（收尾进 finally；只删本测试自己的临时目录）。
    qq_bot_agent 在 import 时给 usage_log.jsonl 挂了进程级 FileHandler，
    句柄不关 Windows 不让删文件（照 _smoke_memory_store 的做法先关再删）。"""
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


NOW = int(time.time())
PERSONA = "测试人设"
PERSONA_B = "别人设"
EV_PATH = A.EVOLVED_PATH

_PAD = [0]
_SIZE = {}


def _w(path, obj):
    """写 evolved.json（也用于任何走 mtime+size 签名缓存的读取方）：
    同一文件前后两次写的字节数必须不同，否则同一时间戳刻度里会被当成没变
    （照 _smoke_toolloop_lazydoc._w 的做法，写完核对大小，相同就再垫）。"""
    text = json.dumps(obj, ensure_ascii=False, indent=2)
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    for _ in range(8):
        _PAD[0] += 1
        with open(path, "w", encoding="utf-8") as f:
            f.write(text + ("\n" * _PAD[0]))
        size = os.path.getsize(path)
        if _SIZE.get(path) != size:
            _SIZE[path] = size
            return


def wcfg(**kw):
    """写 app_config.json（load_app_config 每次直读盘，无缓存，不需垫大小）。"""
    base = {"owner_qq": "10001"}
    base.update(kw)
    C.APP_CONFIG_PATH.write_text(json.dumps(base, ensure_ascii=False, indent=2),
                                 encoding="utf-8")


def ev_clear():
    """evolved.json 归零（两个测试人设都清掉）。"""
    _w(EV_PATH, {})


def ev_set(persona, entries, enabled=True):
    _w(EV_PATH, {persona: {"enabled": enabled, "notes": entries}})


def add_note(persona, note, ts=NOW, kind="style", status="active"):
    """造一条结构化条目（走真实 append；mid 由模块生成）。"""
    E.append(persona, [{"note": note, "kind": kind}], status=status, ts=ts)
    for e in E.notes(persona):
        if e["note"] == note:
            return e
    raise AssertionError("条目没写进去: %r" % note)


def fb(persona, note):
    for e in E.notes(persona):
        if e["note"] == note:
            return e
    raise AssertionError("找不到条目: %r" % note)


class NullDaemon(object):
    """只提供 history 与 group_names；其余任何方法都是无副作用的空操作
    （照 eval/eval_run._NullDaemon 的做法，供 build_messages / evolve_tick 用）。"""

    def __init__(self, hist=None):
        self._hist = hist or []

    def history(self, chat_type, chat_id, limit=30):
        return self._hist[-limit:] if limit else list(self._hist)

    def group_names(self):
        return {}

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False, "error": "smoke: no side effects"}
        return _noop


class StrictDaemon(object):
    """K2 的证明方式：只提供 history；tick 若碰了发消息/收件箱/确认收件等
    任何别的属性，这里直接抛 AttributeError——测试必红。"""

    def __init__(self, hist=None, fail=False):
        self._hist = hist or []
        self._fail = fail

    def history(self, chat_type, chat_id, limit=30):
        if self._fail:
            raise RuntimeError("boom")
        return self._hist[-limit:] if limit else list(self._hist)


def make_msg(mid="m1", sender="10001", chat_type="group", chat_id="555001",
             text="今天吃什么好呢"):
    return {"id": mid, "chat_type": chat_type, "chat_id": chat_id,
            "chat_name": chat_id, "sender_id": sender, "sender_name": "群友甲",
            "text": text, "trigger_reason": "keyword", "message_id": "0",
            "image_urls": [], "at_me": False, "at_users": [], "has_reply": False,
            "reply_to": None, "reply_text": "", "face_count": 0, "ts": NOW}


def stub_llm(calls, reply):
    def fake(messages, text_ctx="", budget_sec=None, route="reply"):
        calls.append({"messages": messages, "route": route})
        return "stub-model", reply
    return fake


HIST_OK = [
    {"ts": NOW - 300, "is_bot": False, "sender_name": "群友甲",
     "sender_id": "10001", "text": "今天天气不错适合出门逛街顺便买点吃的喝的再看看电影"},
    {"ts": NOW - 240, "is_bot": True, "sender_name": "BOT",
     "sender_id": "bot", "text": "是啊我也觉得这种天气挺舒服的适合到处走走看看再约上朋友"},
]

# ---- E1 对照：WP-11 落地后的注入/提示词原样照抄（改前代码实抄） ------------
OLD_EVOLVE_SYS = ("你是机器人「%s」的风格观察器。根据以下近期群聊（以\"我\"开头的行是你自己的发言），"
                  "提炼1-2条你的说话风格观察：哪类表达效果好/群友回应多/什么该多说什么该少说。"
                  "每条不超过40字，输出纯 JSON 数组（如 [\"观察1\",\"观察2\"]），不要其他文字。")
OLD_EVOLVE_EXISTING = "\n已有观察（勿重复）：\n" + "\n".join("- " + n for n in ["观察甲", "观察乙"])
OLD_INJECT_MAIN = ("\n\n## 自进化风格观察（你在真实聊天中积累的经验，"
                   "指导以后怎么说更自然）\n" + "\n".join("- %s" % n for n in ["观察甲", "观察乙"]))
OLD_INJECT_PLAIN = "\n\n## 自进化风格观察\n" + "\n".join("- %s" % n for n in ["观察甲", "观察乙"])


def write_persona_files():
    C.DATA_ROOT.joinpath("personas").mkdir(parents=True, exist_ok=True)
    (C.DATA_ROOT / "personas" / "collection.json").write_text(json.dumps(
        {"_active": PERSONA, "global": "", PERSONA: "你是测试机器人。",
         PERSONA_B: "另一个测试人设。"}, ensure_ascii=False, indent=2),
        encoding="utf-8")


def main():
    write_persona_files()
    ev_clear()
    wcfg()

    # ---- PART 0 接线与 K8 签名 -------------------------------------------
    chk("K8 接线 qq_evolved.PATH 指向 agent 的 EVOLVED_PATH", E.PATH == A.EVOLVED_PATH,
        (E.PATH, A.EVOLVED_PATH))
    sig_n = list(inspect.signature(A.evolved_notes).parameters)
    sig_a = list(inspect.signature(A.evolved_append).parameters)
    chk("K8 evolved_notes(persona) / evolved_append(persona, new_notes) 签名不变",
        sig_n == ["persona"] and sig_a == ["persona", "new_notes"], (sig_n, sig_a))

    # ---- PART 1 E4 旧数据 --------------------------------------------------
    ev_set(PERSONA_B, [{"ts": 1700000000, "note": "旧条目一"},
                       {"ts": 1700000001, "note": "旧条目二"}])
    old1 = E.notes(PERSONA_B)
    old2 = E.notes(PERSONA_B)
    chk("E4 旧条目读时兜底 kind=style/status=active/score=0/evidence 空/uses=0",
        len(old1) == 2 and all(e["kind"] == "style" and e["status"] == "active"
                               and e["score"] == 0 and e["evidence"] == ""
                               and e["uses"] == 0 for e in old1), old1)
    chk("E4 旧条目 mid 是确定值（同一条两次读出同一个）",
        [e["mid"] for e in old1] == [e["mid"] for e in old2]
        and all(e["mid"] for e in old1), [e["mid"] for e in old1])
    E.append(PERSONA, ["新人格式的观察"])
    raw = json.loads(open(EV_PATH, encoding="utf-8").read())
    chk("E4 写回不破坏其它人设的条目（旧条目原样还在）",
        [n["note"] for n in raw[PERSONA_B]["notes"]] == ["旧条目一", "旧条目二"]
        and raw[PERSONA_B]["enabled"] is True, raw.get(PERSONA_B))
    chk("E4 evolved_notes 包装对旧数据返回字符串列表（行为同从前）",
        A.evolved_notes(PERSONA_B)["notes"] == ["旧条目一", "旧条目二"]
        and A.evolved_notes(PERSONA_B)["enabled"] is True)
    ev_clear()

    # ---- PART 2 E5/E6/E7 settle -------------------------------------------
    c1 = add_note(PERSONA, "候选甲", status="candidate")
    E.add_feedback(PERSONA, lambda e: e["mid"] == c1["mid"], 1)
    st = E.settle(PERSONA, NOW)
    chk("E5 candidate 正反馈 1 次 → settle 后仍是 candidate",
        fb(PERSONA, "候选甲")["status"] == "candidate", st)
    E.add_feedback(PERSONA, lambda e: e["mid"] == c1["mid"], 1)
    st = E.settle(PERSONA, NOW)
    chk("E5 candidate 累计正反馈 ≥2 → settle 后变 active",
        fb(PERSONA, "候选甲")["status"] == "active", st)

    # E6：连续 3 个完整自然日负 ≥ 正 → retired；retired 满 30 天删除
    ev_clear()
    a1 = add_note(PERSONA, "要停用的观察", ts=NOW - 10 * 86400)
    a2 = add_note(PERSONA, "正反馈为主的观察", ts=NOW - 10 * 86400)
    for i in (1, 2, 3):
        E.add_feedback(PERSONA, lambda e: e["mid"] == a1["mid"], -1,
                       now=NOW - i * 86400)
    E.add_feedback(PERSONA, lambda e: e["mid"] == a2["mid"], 1, now=NOW - 86400)
    st = E.settle(PERSONA, NOW)
    chk("E6 active 连续 3 天（每天都有反馈且当日负 ≥ 正）→ retired",
        fb(PERSONA, "要停用的观察")["status"] == "retired", st)
    chk("E6 正反馈占优的条目同批 settle 不受牵连",
        fb(PERSONA, "正反馈为主的观察")["status"] == "active", st)
    ev_clear()
    r1 = add_note(PERSONA, "满 30 天的停用条目", ts=NOW - 40 * 86400)
    with patched(E, PATH=EV_PATH):
        data = json.loads(open(EV_PATH, encoding="utf-8").read())
        data[PERSONA]["notes"][0]["status"] = "retired"
        data[PERSONA]["notes"][0]["retired_at"] = NOW - 31 * 86400
        _w(EV_PATH, data)
    r2 = add_note(PERSONA, "刚停用的条目", ts=NOW - 3600)
    data = json.loads(open(EV_PATH, encoding="utf-8").read())
    for n in data[PERSONA]["notes"]:
        if n["note"] == "刚停用的条目":
            n["status"] = "retired"
            n["retired_at"] = NOW - 100
    _w(EV_PATH, data)
    st = E.settle(PERSONA, NOW)
    notes_now = [e["note"] for e in E.notes(PERSONA)]
    chk("E6 retired 满 30 天删除、未满 30 天保留",
        "满 30 天的停用条目" not in notes_now and "刚停用的条目" in notes_now
        and st["deleted"] == 1, (st, notes_now))

    # E7：封顶
    ev_clear()
    scores = {"观察S0": 0, "观察S1": 1, "观察S-1": -1, "观察S2a": 2, "观察S2b": 2}
    ts0 = NOW - 50 * 86400
    ent = {}
    for name, sc in scores.items():
        ts0 += 3600
        ent[name] = add_note(PERSONA, name, ts=ts0)
        for _ in range(abs(sc)):
            E.add_feedback(PERSONA, lambda e, _m=ent[name]["mid"]: e["mid"] == _m,
                           1 if sc > 0 else -1)
    st = E.settle(PERSONA, NOW, max_active=3)
    stat = {e["note"]: e["status"] for e in E.notes(PERSONA)}
    chk("E7 active 超上限：score 最低的淘汰回 candidate（-1 与 0 分先退）",
        st["demoted"] == 2 and stat["观察S-1"] == "candidate"
        and stat["观察S0"] == "candidate" and stat["观察S1"] == "active"
        and stat["观察S2a"] == "active" and stat["观察S2b"] == "active", (st, stat))
    st = E.settle(PERSONA, NOW, max_active=3)
    chk("E7 恰好等于上限时不动（再次 settle 零改动）",
        all(v == 0 for v in st.values()), st)
    ev_clear()

    # ---- PART 3 E8 注入选条 + K7 ------------------------------------------
    c2 = add_note(PERSONA, "候选观察一", status="candidate", ts=NOW - 400)
    c3 = add_note(PERSONA, "候选观察二", status="candidate", ts=NOW - 300)
    a3 = add_note(PERSONA, "生效观察一", ts=NOW - 200)
    a4 = add_note(PERSONA, "生效观察二", ts=NOW - 100, kind="lesson")
    r3 = add_note(PERSONA, "已停用观察", status="retired", ts=NOW - 50)
    sel = E.entries_for_inject(PERSONA, 12, True)
    chk("E8 开关开（only_active）：只选 active，候选与已停用不带、时间顺序保持",
        [e["note"] for e in sel] == ["生效观察一", "生效观察二"], sel)
    chk("E8 inject_notes 返回 note 文本串",
        E.inject_notes(PERSONA, 12, True) == ["生效观察一", "生效观察二"])
    sel_all = E.entries_for_inject(PERSONA, 12, False)
    chk("E8 开关关（only_active=False）：全带（含候选与已停用）",
        [e["note"] for e in sel_all] ==
        ["候选观察一", "候选观察二", "生效观察一", "生效观察二", "已停用观察"], sel_all)
    with patched(A, _evolve_feedback_on=lambda: True):
        blk, mids = A._evolved_block_v2(PERSONA,
                                        "## 自进化风格观察（你在真实聊天中积累的经验，指导以后怎么说更自然）")
    chk("E8 开关开：两段注入（风格段标题不变＋教训段），只有 active，mid 对齐",
        blk == ("\n\n## 自进化风格观察（你在真实聊天中积累的经验，指导以后怎么说更自然）\n- 生效观察一"
                "\n\n## 自进化教训（此前聊天中总结的教训，遇到类似情形先想到这些）\n- 生效观察二")
        and mids == [a3["mid"], a4["mid"]], (blk, mids))
    ev_clear()
    for i in range(40):
        E.append(PERSONA, ["注入压力观察%02d" % i], status="active", ts=NOW - 1000 + i)
    chk("K7 注入选条不超过 n（40 条 active 只取最后 12 条）",
        len(E.entries_for_inject(PERSONA, 12, True)) == 12
        and len(E.inject_notes(PERSONA, A._evolved_inject_n(), True)) <= A._evolved_inject_n())
    ev_clear()

    # ---- PART 4 K5 锁与原子写 ----------------------------------------------
    ev_clear()
    errs = []

    def _w_worker(tag):
        try:
            for i in range(20):
                E.append(PERSONA, ["并发观察%s%02d" % (tag, i)],
                         status="active", max_notes=300, ts=NOW)
        except Exception as e:  # pragma: no cover
            errs.append(e)

    def _fb_worker():
        try:
            for _ in range(10):
                E.add_feedback(PERSONA, None, 1, now=NOW)
        except Exception as e:  # pragma: no cover
            errs.append(e)

    def _st_worker():
        try:
            E.settle(PERSONA, NOW)
        except Exception as e:  # pragma: no cover
            errs.append(e)

    ths = [threading.Thread(target=_w_worker, args=("甲",)),
           threading.Thread(target=_w_worker, args=("乙",)),
           threading.Thread(target=_w_worker, args=("丙",)),
           threading.Thread(target=_fb_worker), threading.Thread(target=_st_worker)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    final = json.loads(open(EV_PATH, encoding="utf-8").read())
    tmps = [f for f in os.listdir(os.path.dirname(EV_PATH)) if f.endswith(".tmp")]
    chk("K5 并发追加/反馈/归纳下文件始终完整 JSON、条目数正确（3×20 条全保留）",
        not errs and len(final[PERSONA]["notes"]) == 60, (errs, len(final.get(PERSONA, {}).get("notes", []))))
    chk("K5 目录无残留 .tmp（写入一律临时文件→os.replace）", not tmps, tmps)
    ev_clear()

    # ---- PART 5 E1 / K1 开关关逐字节一致 ------------------------------------
    wcfg(evolve_feedback_enabled=False)
    ev_set(PERSONA, [{"ts": NOW - 200, "note": "观察甲", "kind": "style", "status": "active"},
                     {"ts": NOW - 100, "note": "观察乙", "kind": "lesson", "status": "active"}])
    try:
        A._TOPIC_LAST = {}
    except Exception:
        pass
    msgs, active_name = A.build_messages(NullDaemon(HIST_OK), make_msg())
    sys_txt = msgs[0]["content"]
    chk("E1/K1 开关关：build_messages 注入段与旧格式逐字节一致",
        active_name == PERSONA and OLD_INJECT_MAIN in sys_txt, active_name)
    chk("E1 开关关：不出现教训分段标题", "自进化教训" not in sys_txt)
    try:
        A._TOPIC_LAST = {}
    except Exception:
        pass
    ptext = A._persona_stack_text()
    chk("E17 开关关：_persona_stack_text 注入与旧拼接逐字节一致",
        "## 自进化风格观察\n- 观察甲\n- 观察乙" in ptext
        and "自进化教训" not in ptext, ptext[-300:])
    calls = []
    with patched(A, call_glm_with_fallback=stub_llm(calls, '["观察丙"]')):
        A.evolve_tick(NullDaemon(HIST_OK), make_msg(), PERSONA)
    cap = calls[0]["messages"][0]["content"] if calls else None
    chk("E1/K1 开关关：evolve_tick 提示词与旧版逐字节一致（含已有观察后缀）",
        cap == OLD_EVOLVE_SYS % PERSONA + OLD_EVOLVE_EXISTING, repr(cap))
    chk("E1 开关关：解析走旧写法（route=memo、输出 JSON 数组）",
        calls and calls[0]["route"] == "memo")
    new_e = fb(PERSONA, "观察丙")
    chk("E1 开关关：新条目仍写新格式但 status=active、kind=style",
        new_e["status"] == "active" and new_e["kind"] == "style"
        and set(new_e) >= {"ts", "note", "kind", "score", "evidence", "status", "uses", "feedback"},
        new_e)
    ev_clear()

    # ---- PART 6 E17 _persona_stack_text 开关开 -------------------------------
    wcfg(evolve_feedback_enabled=True)
    ev_set(PERSONA, [{"ts": NOW - 200, "note": "生效的观察", "kind": "style", "status": "active"},
                     {"ts": NOW - 150, "note": "候选的观察", "kind": "style", "status": "candidate"},
                     {"ts": NOW - 100, "note": "已停用的观察", "kind": "style", "status": "retired"},
                     {"ts": NOW - 50, "note": "生效的教训", "kind": "lesson", "status": "active"}])
    ptext = A._persona_stack_text()
    chk("E17 开关开：_persona_stack_text 只带 active，教训与风格分两段",
        "## 自进化风格观察\n- 生效的观察" in ptext
        and "自进化教训" in ptext and "- 生效的教训" in ptext
        and "候选的观察" not in ptext and "已停用的观察" not in ptext, ptext[-400:])
    # E8 接线全链路：开关开时 build_messages 的注入也走 active-only 两段，
    # 并把注入条目的 mid 登记进内存表（对方接续观察用）
    try:
        A._TOPIC_LAST = {}
    except Exception:
        pass
    msgs_on, _an = A.build_messages(NullDaemon(HIST_OK), make_msg(mid="mON"))
    sys_on = msgs_on[0]["content"]
    with A._EVOLVE_PENDING_LOCK:
        _inj_rec = A._EVOLVE_INJECTED.get("mON")
    _ev_inj_mids = [e["mid"] for e in E.notes(PERSONA)
                    if e["note"] in ("生效的观察", "生效的教训")]
    chk("E8 开关开：build_messages 注入只带 active、教训与风格两段、候选/停用不出现",
        "## 自进化风格观察（你在真实聊天中积累的经验，指导以后怎么说更自然）\n- 生效的观察" in sys_on
        and A._EVOLVE_LESSON_TITLE in sys_on and "- 生效的教训" in sys_on
        and "候选的观察" not in sys_on and "已停用的观察" not in sys_on,
        sys_on[-500:])
    chk("E8 开关开：本次注入的 mid 已登记进内存表（persona 对、mids 对）",
        _inj_rec is not None and _inj_rec["persona"] == PERSONA
        and _inj_rec["mids"] == _ev_inj_mids,
        (_inj_rec, _ev_inj_mids))
    with A._EVOLVE_PENDING_LOCK:
        A._EVOLVE_INJECTED.pop("mON", None)
    ev_clear()

    # ---- PART 7 E2/E3 evolve_tick 开关开 -------------------------------------
    wcfg(evolve_feedback_enabled=True)
    ev_set(PERSONA, [])
    calls = []
    struct = '[{"kind":"lesson","note":"少用反问句","evidence":"刚才 @13800000000 有人说我搞错了"},' \
             '{"kind":"timing","note":"晚上回复更短","evidence":"群友甲说太长了"}]'
    with patched(A, call_glm_with_fallback=stub_llm(calls, struct)):
        A.evolve_tick(NullDaemon(HIST_OK), make_msg(), PERSONA)
    chk("E2 开关开：写入 status=candidate、带 kind/evidence（lesson/timing 收下）",
        fb(PERSONA, "少用反问句")["status"] == "candidate"
        and fb(PERSONA, "少用反问句")["kind"] == "lesson"
        and fb(PERSONA, "晚上回复更短")["kind"] == "timing", E.notes(PERSONA))
    evi = fb(PERSONA, "少用反问句")["evidence"]
    chk("E2 evidence 净化：不含 @ 与 5 位以上数字串（QQ 号）",
        "@" not in evi and "13800000000" not in evi and len(evi) <= 40, evi)
    chk("E2 开关开：提示词要 kind/note/evidence（且不再是要纯字符串数组）",
        calls and all(w in calls[0]["messages"][0]["content"]
                      for w in ("kind", "note", "evidence"))
        and "输出纯 JSON 数组" in calls[0]["messages"][0]["content"])
    ev_clear()
    calls = []
    with patched(A, call_glm_with_fallback=stub_llm(calls, '["退回的观察"]')):
        A.evolve_tick(NullDaemon(HIST_OK), make_msg(), PERSONA)
    fe = fb(PERSONA, "退回的观察")
    chk("E3 开关开、解析失败（纯文本数组）：note 照收、kind=style、status=candidate",
        fe["kind"] == "style" and fe["status"] == "candidate", fe)
    ev_clear()
    calls = []
    with patched(A, call_glm_with_fallback=stub_llm(calls, "完全不是数组的输出")):
        A.evolve_tick(NullDaemon(HIST_OK), make_msg(), PERSONA)
    chk("E3 完全解析不出数组：静默不写（同从前）",
        E.notes(PERSONA) == [] and calls, E.notes(PERSONA))
    wcfg()

    # ---- PART 8 E9 主人纠正（记忆纠错）+ K6 -----------------------------------
    wcfg(evolve_feedback_enabled=True, owner_qq="10001")
    ev_clear()
    fresh = add_note(PERSONA, "24小时内的观察", ts=NOW - 3600)
    stale = add_note(PERSONA, "两天前的观察", ts=NOW - 2 * 86400)
    other = add_note(PERSONA_B, "别人设的观察", ts=NOW - 3600)
    mem_path = A.MEMORY_STREAM_PATH
    with open(mem_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": NOW, "scope": "contact", "id": "10001",
                            "text": "草莓糖的那条记忆"}, ensure_ascii=False) + "\n")
    dropped = A._memory_forget(NullDaemon(), make_msg(chat_type="private",
                                                      chat_id="10001"), ["草莓糖"])
    chk("E9 主人纠错删掉条目 → 当前人设最近 24h 条目各记一次负反馈",
        dropped == 1 and fb(PERSONA, "24小时内的观察")["feedback"]["neg"] == 1
        and fb(PERSONA, "24小时内的观察")["score"] == -1,
        fb(PERSONA, "24小时内的观察"))
    chk("E9 超过 24h 的条目不记", fb(PERSONA, "两天前的观察")["feedback"]["neg"] == 0)
    chk("K6 反馈不跨人设（别人设的条目不动）",
        fb(PERSONA_B, "别人设的观察")["feedback"]["neg"] == 0)
    with open(mem_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": NOW, "scope": "contact", "id": "10001",
                            "text": "另一条不相干的记忆"}, ensure_ascii=False) + "\n")
    neg_before = fb(PERSONA, "24小时内的观察")["feedback"]["neg"]
    dropped0 = A._memory_forget(NullDaemon(), make_msg(chat_type="private",
                                                       chat_id="10001"), ["不存在的关键词"])
    chk("E9 没删掉条目（dropped=0）→ 不记反馈",
        dropped0 == 0 and fb(PERSONA, "24小时内的观察")["feedback"]["neg"] == neg_before,
        (dropped0, neg_before))
    wcfg()
    ev_clear()

    # ---- PART 9 E10 去重器信号 ------------------------------------------------
    wcfg(evolve_feedback_enabled=True)
    ev_clear()
    dup_new = add_note(PERSONA, "一小时内产出的观察", ts=NOW - 1800)
    dup_old = add_note(PERSONA, "两小时前产出的观察", ts=NOW - 7200)
    _msg = make_msg(text="这句换了个说法但意思跟刚才差不多呢")
    _recent = ["这句换了个说法但意思跟刚才差不多是一样的意思"]
    with patched(A, call_glm_with_fallback=stub_llm([], "Y")):
        dup = A._semantic_dup_check(_msg, "这句换了个说法但意思跟刚才差不多呢", _recent)
    chk("E10 AGENT_SEMANTIC_DUP 判 Y → 当前人设最近 1h 条目记一次负反馈",
        dup is True and fb(PERSONA, "一小时内产出的观察")["feedback"]["neg"] == 1, dup)
    chk("E10 超过 1h 的条目不记", fb(PERSONA, "两小时前产出的观察")["feedback"]["neg"] == 0)
    ev_clear()

    # ---- PART 10 E15 互聊改判信号 ---------------------------------------------
    wcfg(evolve_feedback_enabled=True, owner_qq="10001")
    ev_clear()
    v1 = add_note(PERSONA, "改判前的观察", ts=NOW - 3600)
    chk("E15 否定词正则命中「不对 / 你搞错了」",
        A._NEG_VERDICT_RE.search("不对，小明是真人") is not None
        and A._NEG_VERDICT_RE.search("你搞错了，小明是机器人") is not None
        and A._NEG_VERDICT_RE.search("小明是机器人") is None)
    A._evolve_owner_correction(make_msg(chat_type="private", chat_id="10001"))
    chk("E15 纠正信号：当前人设最近 24h 条目记一次负反馈",
        fb(PERSONA, "改判前的观察")["feedback"]["neg"] == 1)
    wcfg(evolve_feedback_enabled=False, owner_qq="10001")
    A._evolve_owner_correction(make_msg(chat_type="private", chat_id="10001"))
    chk("E15 开关关：纠正信号链路不运行",
        fb(PERSONA, "改判前的观察")["feedback"]["neg"] == 1)
    wcfg(evolve_feedback_enabled=True, owner_qq="10001")
    src_agent = open(os.path.join("plugins", "qq-bot", "scripts", "qq_bot_agent.py"),
                     encoding="utf-8").read()
    i_intent = src_agent.index("if _bent is None and _botloop_verdict_intent_on():")
    region = src_agent[i_intent:i_intent + 600]
    chk("E15 互聊改判分支接了信号（_intent_botloop_verdict 命中且原文含否定词才记）",
        "_evolve_owner_correction(msg)" in region
        and region.index("_NEG_VERDICT_RE.search") < region.index("_evolve_owner_correction(msg)"),
        region[:300])
    wcfg()
    ev_clear()

    # ---- PART 11 E11–E14 看门狗 + K2/K3/K4 -------------------------------------
    wcfg(evolve_feedback_enabled=True)
    ev_clear()
    f1 = add_note(PERSONA, "被接续的观察", ts=NOW - 60)
    # E11：同一发送者在窗口内又说话 → 正反馈
    hist = [{"ts": NOW + 10, "is_bot": True, "sender_id": "bot", "text": "我的回复"},
            {"ts": NOW + 60, "is_bot": False, "sender_id": "10001", "text": "你刚才说得对"},
            {"ts": NOW + 61, "is_bot": False, "sender_id": "99999", "text": "别人插话"}]
    d = StrictDaemon(hist)
    A._evolve_watch_register(d, make_msg(), PERSONA, [f1["mid"]])
    logs = []
    with patched(A, out=lambda s: logs.append(s)):
        A._evolve_feedback_tick(d, now=NOW + 310)
    chk("E11 满 5 分钟同一发送者又说话 → 注入条目记一次正反馈",
        fb(PERSONA, "被接续的观察")["feedback"]["pos"] == 1
        and any(s.startswith("AGENT_EVOLVE_FOLLOWUP") for s in logs), (logs, fb(PERSONA, "被接续的观察")))
    chk("K2 看门狗只读聊天历史（假 daemon 只有 history，碰收件箱/发消息/确认即抛）",
        fb(PERSONA, "被接续的观察")["feedback"]["pos"] == 1 and A._EVOLVE_PENDING == [])
    # E12：对方没再说话 → 不记反馈，条目查完即清
    ev_clear()
    f2 = add_note(PERSONA, "没被接续的观察", ts=NOW - 60)
    d = StrictDaemon([{"ts": NOW + 10, "is_bot": True, "sender_id": "bot", "text": "只有我的发言"}])
    A._evolve_watch_register(d, make_msg(), PERSONA, [f2["mid"]])
    A._evolve_feedback_tick(d, now=NOW + 310)
    chk("E12 5 分钟内对方没再说话 → 不记任何反馈（不做负反馈）",
        fb(PERSONA, "没被接续的观察")["feedback"]["pos"] == 0
        and fb(PERSONA, "没被接续的观察")["feedback"]["neg"] == 0)
    chk("E12 待观察条目查完即清掉，表不增长", A._EVOLVE_PENDING == [], A._EVOLVE_PENDING)
    # E13：别的发送者说话不算接续（上面 E11 的历史里 99999 说话已被排除，
    # 这里单独再钉一遍：只有 99999 说话 → 不记）
    ev_clear()
    f3 = add_note(PERSONA, "别人接话的观察", ts=NOW - 60)
    d = StrictDaemon([{"ts": NOW + 60, "is_bot": False, "sender_id": "99999", "text": "另一个人说话"}])
    A._evolve_watch_register(d, make_msg(), PERSONA, [f3["mid"]])
    A._evolve_feedback_tick(d, now=NOW + 310)
    chk("E13 同一会话另一个人说话 → 不算接续、不记反馈",
        fb(PERSONA, "别人接话的观察")["feedback"]["pos"] == 0
        and A._EVOLVE_PENDING == [])
    # 窗口边界：第 300 秒整算接续，301 秒不算（按真实登记时刻取相对值，
    # 不依赖测试进程里 NOW 与 time.time() 的差）
    ev_clear()
    fb_edge = add_note(PERSONA, "边界观察", ts=NOW - 60)
    A._evolve_watch_register(StrictDaemon(), make_msg(), PERSONA, [fb_edge["mid"]])
    pts = A._EVOLVE_PENDING[0]["ts"]
    A._EVOLVE_PENDING.clear()
    d = StrictDaemon([{"ts": pts + 300, "is_bot": False, "sender_id": "10001", "text": "刚好第300秒"}])
    A._evolve_watch_register(d, make_msg(), PERSONA, [fb_edge["mid"]])
    A._evolve_feedback_tick(d, now=pts + 310)
    chk("E11 窗口边界：回复后第 300 秒整的发言算接续",
        fb(PERSONA, "边界观察")["feedback"]["pos"] == 1)
    ev_clear()
    fb_late = add_note(PERSONA, "超窗观察", ts=NOW - 60)
    A._evolve_watch_register(StrictDaemon(), make_msg(), PERSONA, [fb_late["mid"]])
    pts2 = A._EVOLVE_PENDING[0]["ts"]
    A._EVOLVE_PENDING.clear()
    d = StrictDaemon([{"ts": pts2 + 301, "is_bot": False, "sender_id": "10001", "text": "第301秒"}])
    A._evolve_watch_register(d, make_msg(), PERSONA, [fb_late["mid"]])
    A._evolve_feedback_tick(d, now=pts2 + 310)
    chk("E11 窗口边界：第 301 秒不算接续",
        fb(PERSONA, "超窗观察")["feedback"]["pos"] == 0)
    # E14：表有上限；history 抛异常吞掉并记一行日志；线程是守护线程
    ev_clear()
    g = StrictDaemon()
    for i in range(250):
        A._evolve_watch_register(g, make_msg(mid="w%03d" % i), PERSONA, ["m%d" % i])
    chk("E14 待观察表有上限（200，满则丢最旧）",
        len(A._EVOLVE_PENDING) == A._EVOLVE_PENDING_MAX
        and A._EVOLVE_PENDING[0]["mids"] == ["m%d" % (250 - A._EVOLVE_PENDING_MAX)],
        (len(A._EVOLVE_PENDING), A._EVOLVE_PENDING[0]["mids"] if A._EVOLVE_PENDING else None))
    A._EVOLVE_PENDING.clear()
    bad = StrictDaemon(fail=True)
    fb_err = add_note(PERSONA, "异常场景的观察", ts=NOW - 60)
    A._evolve_watch_register(bad, make_msg(), PERSONA, [fb_err["mid"]])
    logs = []
    with patched(A, out=lambda s: logs.append(s)):
        try:
            A._evolve_feedback_tick(bad, now=NOW + 310)
        except Exception as e:  # pragma: no cover
            logs.append("RAISED %r" % e)
    chk("E14/K3 daemon.history 抛异常：吞掉、记一行日志、表照常清、不往外抛",
        A._EVOLVE_PENDING == [] and not any(s.startswith("RAISED") for s in logs)
        and any(s.startswith("AGENT_EVOLVE_FEEDBACK_ERR") for s in logs)
        and len([s for s in logs if s.startswith("AGENT_EVOLVE_FEEDBACK_ERR")]) == 1, logs)
    _evl = src_agent[src_agent.index("def _evolve_feedback_loop"):src_agent.index("def _evolve_feedback_start")]
    chk("K3 看门狗循环体整段包在 try 里（线程不死）",
        "while True" in _evl and _evl.index("try:") < _evl.index("_evolve_feedback_tick")
        and "except Exception" in _evl, _evl[:200])
    A._evolve_feedback_start()
    t = A._EVOLVE_FEEDBACK_THREAD["t"]
    t.join(timeout=2)
    chk("K3 看门狗线程拉起且是守护线程（alive=True，daemon=True）",
        t.is_alive() and t.daemon, (t.is_alive(), t.daemon))
    # K4：注入登记表按时间过期、有上限
    with A._EVOLVE_PENDING_LOCK:
        A._EVOLVE_INJECTED["old"] = {"persona": PERSONA, "mids": ["x"], "ts": time.time() - 700}
        A._EVOLVE_INJECTED["new"] = {"persona": PERSONA, "mids": ["y"], "ts": time.time()}
    rec = A._evolve_injected_for("new")
    chk("K4 注入登记表在内存里、按时间过期清理（>10 分钟的条目被清）",
        rec["mids"] == ["y"] and "old" not in A._EVOLVE_INJECTED
        and isinstance(A._EVOLVE_INJECTED, dict),
        (rec, list(A._EVOLVE_INJECTED)))
    with A._EVOLVE_PENDING_LOCK:
        A._EVOLVE_INJECTED.clear()
    A._EVOLVE_PENDING.clear()
    wcfg()
    ev_clear()

    # ---- PART 12 E16/E18 登记与管理台 ------------------------------------------
    chk("E16 DEFAULT_CONFIG 默认值（evolve_feedback_enabled=False、evolved_active_max=20）",
        C.DEFAULT_CONFIG.get("evolve_feedback_enabled") is False
        and C.DEFAULT_CONFIG.get("evolved_active_max") == 20,
        (C.DEFAULT_CONFIG.get("evolve_feedback_enabled"),
         C.DEFAULT_CONFIG.get("evolved_active_max")))
    ev_set(PERSONA, [{"ts": NOW - 100, "note": "生效观察", "kind": "style", "status": "active",
                      "score": 2, "uses": 3, "feedback": {"pos": 3, "neg": 1, "days": {}, "last_ts": NOW}},
                     {"ts": NOW - 50, "note": "停用观察", "kind": "style", "status": "retired",
                      "score": -1, "uses": 0, "feedback": {"pos": 0, "neg": 2, "days": {}, "last_ts": 0}}])
    wcfg(evolve_feedback_enabled=True, evolved_active_max=50)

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

    code, obj = ui_call("do_GET", "/api/evolved")[0]
    row = next((r for r in obj.get("personas", []) if r["name"] == PERSONA), None)
    n0 = (row or {}).get("notes", [{}])[0]
    chk("E16 GET /api/evolved 每条多带 status/kind/score/uses/pos/neg",
        code == 200 and n0.get("status") == "active" and n0.get("kind") == "style"
        and n0.get("score") == 2 and n0.get("uses") == 3 and n0.get("pos") == 3
        and n0.get("neg") == 1, n0)
    chk("E16 GET /api/evolved 多带 feedback_enabled 与 active_max",
        obj.get("feedback_enabled") is True and obj.get("active_max") == 50,
        (obj.get("feedback_enabled"), obj.get("active_max")))
    ev_clear()
    wcfg()

    # E18：POST 白名单（既有缺陷修复：修复前这两个键被静默丢弃）
    ui_call("do_POST", "/api/app-config", {"evolved_max_notes": 77, "evolved_inject_notes": 9})
    disk = json.loads(C.APP_CONFIG_PATH.read_text(encoding="utf-8"))
    chk("E18 POST evolved_max_notes=77 / evolved_inject_notes=9 落盘（修复前被丢弃）",
        disk.get("evolved_max_notes") == 77 and disk.get("evolved_inject_notes") == 9,
        (disk.get("evolved_max_notes"), disk.get("evolved_inject_notes")))
    ui_call("do_POST", "/api/app-config", {"evolved_max_notes": 5, "evolved_inject_notes": 1})
    disk = json.loads(C.APP_CONFIG_PATH.read_text(encoding="utf-8"))
    chk("E18 越界值钳回范围（5→30、1→4）",
        disk.get("evolved_max_notes") == 30 and disk.get("evolved_inject_notes") == 4, disk)
    ui_call("do_POST", "/api/app-config", {"evolved_max_notes": 9999, "evolved_inject_notes": 9999})
    disk = json.loads(C.APP_CONFIG_PATH.read_text(encoding="utf-8"))
    chk("E18 越界值钳回范围（9999→300、9999→40）",
        disk.get("evolved_max_notes") == 300 and disk.get("evolved_inject_notes") == 40, disk)
    ui_call("do_POST", "/api/app-config", {"evolved_max_notes": "abc", "evolved_inject_notes": "abc"})
    disk = json.loads(C.APP_CONFIG_PATH.read_text(encoding="utf-8"))
    chk("E18 非数字回默认（30、12）",
        disk.get("evolved_max_notes") == 30 and disk.get("evolved_inject_notes") == 12, disk)
    ui_call("do_POST", "/api/app-config", {"evolve_feedback_enabled": True, "evolved_active_max": 150})
    disk = json.loads(C.APP_CONFIG_PATH.read_text(encoding="utf-8"))
    chk("E18 新键 POST 落盘：开关 true、封顶 150→100（钳 20–100）",
        disk.get("evolve_feedback_enabled") is True and disk.get("evolved_active_max") == 100, disk)
    ui_call("do_POST", "/api/app-config", {"evolve_feedback_enabled": False, "evolved_active_max": 3})
    disk = json.loads(C.APP_CONFIG_PATH.read_text(encoding="utf-8"))
    chk("E18 开关 false 落盘、封顶 3→20",
        disk.get("evolve_feedback_enabled") is False and disk.get("evolved_active_max") == 20, disk)
    ui_call("do_POST", "/api/app-config", {"evolved_active_max": "abc"})
    disk = json.loads(C.APP_CONFIG_PATH.read_text(encoding="utf-8"))
    chk("E18 封顶非数字回默认 20", disk.get("evolved_active_max") == 20, disk)

    src_ui = _ui_page.ui_source()  # WP-36：单文件形态（不再依赖 cwd）
    vfile = src_ui[src_ui.index("async function vFile"):src_ui.index("async function stDup")]
    chk("E16 自进化卡：每条带状态标记与反馈计数（候选/生效/已停用）",
        all(w in vfile for w in ("候选", "生效", "已停用"))
        and re.search(r"\+\s*'\s*\+\s*\(?n\.pos", vfile) is not None, vfile[:0] or "见源码")
    chk("E16 自进化卡：总开关复选框（用聊天反馈筛选）",
        "用聊天反馈筛选" in vfile and "evolve_feedback_enabled" in vfile)
    post_pos = src_ui.index("cfg_in = body")
    wl = src_ui[post_pos:post_pos + 9000]
    chk("E16/E18 POST 白名单登记四个键",
        all(('"%s" in cfg_in' % k) in wl for k in
            ("evolve_feedback_enabled", "evolved_active_max",
             "evolved_max_notes", "evolved_inject_notes")),
        [k for k in ("evolve_feedback_enabled", "evolved_active_max",
                     "evolved_max_notes", "evolved_inject_notes")
         if ('"%s" in cfg_in' % k) not in wl])

    print()
    print("失败 %d 项" % len(fails) if fails else "全部通过 ✓")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    with cleanup_tmp():
        main()
