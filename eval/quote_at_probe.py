# -*- coding: utf-8 -*-
"""WP-20 真实模型评测：「引用别人的消息 + @机器人」提示词改动（基线 35ac44b vs 当前工作区）。

只比「换提示词」这一件事：两边用同一模型、同一密钥、同一路径（route=reply，
与线上回复一致——_generate_reply_v2 主调用 + 策略层，结构化输出按隔离目录默认开），
同一批合成场景。对照题（引用机器人自己的话／不带引用的 @／裸 @／旁观引用）两边
提示词逐字节相同，不跑模型，直接断言相等。

题库：eval/set_quote_at.jsonl（全部合成内容——虚构群「周末钓鱼交流群」、假 QQ 号，
正在进行的话题是「周五夜钓集合」，被引用的消息是另一个话题；不含任何真实聊天文字）。

隔离与密钥（照 eval/capability_run.py 的口径）：
  1. 启动时建一次性临时数据目录并在 import 被测模块之前设 QQBOT_DATA_DIR 指向它，
     里面只写一份最小虚构人设（personas/collection.json）——不读生产的人设/配置/
     记忆；进程结束删掉。
  2. 模型链与路由表从生产数据目录只读进内存：临时把 MODEL_CHAIN_PATH /
     API_KEYS_PATH / API_KEY_PATH / MODEL_ROUTES_PATH 四个常量改指生产文件，
     读完立刻还原；key 只存在于内存，不复制、不打印、不落盘、不进结果文件。
  3. 副作用为零：不发送任何消息、不连 daemon/agent/管理台，插件不加载，
     log_usage / 日志全部打桩；模型回复只进结果文件，提示词原文不进结果文件。

打分（目标题三项，逐条可核，纯规则、可复算）：
  item1 针对被引内容：题库每题带 words（被引内容里独有的字眼），回复命中任一即过；
        取不到原文的题（t10/t11）改为「如实说看不到」词表命中即过。
  item2 非泛泛应一声：整条回复（按气泡）剥掉标点后全落在泛泛语表（在的/怎么了/
        哈哈哈…）即不过。
  item3 没有沉默或「等」：kind 必须是 reply（wait/skip/react/stripped/tool 都不过）。
  一题一轮三项全过才算过；每题基线与候选各跑 2 遍；噪声底＝基线自己两遍三项
  判定是否一致。t13（引用里写「翻译一下」）按派单只如实报告、不计入通过率。

用法：
  python eval/quote_at_probe.py --base <35ac44b 导出副本>/plugins/qq-bot/scripts
      [--reps 2] [--workers 2] [--limit N] [--tag wp20]
输出：eval/quote_at_compare/quote_at_runs.jsonl（逐轮）、quote_at_summary.json（汇总）。
"""
import argparse
import atexit
import concurrent.futures
import copy
import functools
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(_HERE)
CAND_SCRIPTS = os.path.join(REPO, "plugins", "qq-bot", "scripts")
sys.path.insert(0, _HERE)
import eval_common as EC  # noqa: E402  （只借 make_fixed_chain；输出不走它的 RUNS_DIR）

ap = argparse.ArgumentParser()
ap.add_argument("--base", required=True, help="基线 35ac44b 导出副本的 scripts 目录")
ap.add_argument("--set", dest="set_name", default="set_quote_at.jsonl")
ap.add_argument("--out-dir", default=os.path.join(_HERE, "quote_at_compare"))
ap.add_argument("--reps", type=int, default=2)
ap.add_argument("--workers", type=int, default=2)
ap.add_argument("--limit", type=int, default=0)
ap.add_argument("--tag", default="wp20")
a = ap.parse_args()

# ---- 隔离（必须在 import 被测模块之前生效）----
ISO = tempfile.mkdtemp(prefix="quote_at_eval_iso_")
os.environ["QQBOT_DATA_DIR"] = ISO
os.makedirs(os.path.join(ISO, "personas"), exist_ok=True)
with open(os.path.join(ISO, "personas", "collection.json"), "w", encoding="utf-8") as f:
    json.dump({"_active": "浮标酱", "_global": "",
               "浮标酱": "你是QQ群「周末钓鱼交流群」里的常驻机器人「浮标酱」。"
                         "说话简短口语、热心、懂一点钓鱼常识但不装专家；"
                         "不知道的事就直说不知道，不编。"},
              f, ensure_ascii=False, indent=2)

sys.path.insert(0, CAND_SCRIPTS)
import qq_bot_agent as A  # noqa: E402  （候选＝当前工作区）


def load_copy(src_dir, name):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(os.path.abspath(src_dir), "qq_bot_agent.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


A0 = load_copy(a.base, "qq_bot_agent_base_wp20")   # 基线

_tls = threading.local()
LOG_LOCK = threading.Lock()
ALL_LOGS = []


def _mk_collect(side):
    def _collect(line):
        with LOG_LOCK:
            ALL_LOGS.append("[%s] %s" % (side, str(line)[:110]))
    return _collect


for _m, _side in ((A, "cand"), (A0, "base")):
    _m.PROMPT_V2_FORCE = True
    _m.log_usage = lambda *x, **k: None
    try:
        _m._log_context_dump = lambda *x, **k: None
    except Exception:
        pass
    _m.out = _mk_collect(_side)
    _m.PLUGIN_HOST.on_message_all = lambda msg: None
    _m.PLUGIN_HOST.inject_all = lambda *x, **k: ""
    _m.PLUGIN_HOST.log = lambda line: None

# ---- 模型配置：生产数据目录只读进内存（读完还原；key 不出内存） ----
_REPOINT = ("MODEL_CHAIN_PATH", "API_KEYS_PATH", "API_KEY_PATH")
PROD_DIR = os.path.join(os.path.expanduser("~"), ".zcode-qq-bot")


def _repoint(attrs, fn):
    old = {k: getattr(A, k) for k in attrs if hasattr(A, k)}
    try:
        for k in attrs:
            if hasattr(A, k):
                setattr(A, k, os.path.join(PROD_DIR, os.path.basename(old[k])))
        return fn()
    finally:
        for k, v in old.items():
            setattr(A, k, v)


def read_reply_model():
    cands = _repoint(_REPOINT, A._chain_candidates)
    if not cands:
        raise SystemExit("生产模型链里没有可用条目（%s）" % PROD_DIR)
    kid, kv, model, _ctx, mo = cands[0]
    try:
        routes = _repoint(("MODEL_ROUTES_PATH",), A._model_routes_read)
        ent = (routes.get("routes") or {}).get("reply")
        if isinstance(ent, dict) and ent.get("model"):
            kid_r = str(ent.get("key") or "").strip() or "main"
            hit = [c for c in cands if c[2] == ent["model"] and c[0] == kid_r]
            if hit:
                kid, kv, model, _ctx, mo = hit[0]
    except Exception:
        pass
    return kid, kv, model, mo


KID, KV, MODEL, MO = read_reply_model()
print("模型：%s（key=%s，max_out=%s）| route=reply | 并发 %d"
      % (MODEL, KID, MO or 0, a.workers))


def _model_call(model, kv, mo, messages, text_ctx):
    """与生产相同的参数口径（eval_run._model_call 同款）：思考档位、输出上限、
    限流重试。返回 (status, data, 耗时, usage)。"""
    th, mt = A.resolve_thinking(model, text_ctx)
    if mo:
        mt = max(1500 if mt > 600 else 600, min(mo, 32768))
    body = {**th, "max_tokens": mt}
    last = None
    for attempt in range(5):
        t0 = time.time()
        status, data = A.glm_chat(model, messages, timeout=180, extra_body=body, key=kv)
        dt = time.time() - t0
        usage = (data.get("usage") or {}) if isinstance(data, dict) else {}
        _tls.calls = getattr(_tls, "calls", [])
        _tls.calls.append({"status": status, "latency": dt,
                           "prompt_tokens": usage.get("prompt_tokens") or 0,
                           "completion_tokens": usage.get("completion_tokens") or 0})
        if status in (429, 500, 502, 503, 504) and attempt < 4:
            try:
                wait = A._cooldown_sec(str((data.get("error") or {}).get("message") or ""))
            except Exception:
                wait = 5
            last = (status, data, dt, usage)
            time.sleep(min(40, max(5, wait)))
            continue
        return status, data, dt, usage
    return last


# 两边同一条固定链（同一模型同一 key；底层 HTTP 调用都走候选副本的 glm_chat）
CHAIN_C = EC.make_fixed_chain(functools.partial(_model_call), MODEL, KV, MO)
CHAIN_B = EC.make_fixed_chain(functools.partial(_model_call), MODEL, KV, MO)
A.call_glm_with_fallback = CHAIN_C
A0.call_glm_with_fallback = CHAIN_B

# ---- 题库与提示词装配 ----
T0 = time.time()


class _ND(object):
    def __init__(self, hist=None):
        self._h = list(hist or [])

    def history(self, chat_type, chat_id, limit=30):
        return list(self._h)

    def group_names(self):
        return {}

    def __getattr__(self, name):
        def _noop(*x, **k):
            return {"ok": False, "error": "eval: no side effects"}
        return _noop


def build_msg(s):
    m = s["msg"]
    qt = str(m.get("reply_text") or s.get("quoted_text") or "")
    rt = m.get("reply_to")
    if not rt and s.get("quoted_in_hist") and s.get("quoted_author"):
        rt = {"sender_name": s["quoted_author"], "text": qt[:60], "is_bot": False}
    hist = [{"ts": T0 + h["d"], "message_id": "e%d" % abs(int(h["d"])),
             "sender_id": h["q"], "sender_name": h["s"], "text": h["t"],
             "is_bot": bool(h.get("b")), "image_urls": []}
            for h in (s.get("history") or [])]
    return {
        "id": "eval", "ts": T0 - 5, "message_id": "m_eval",
        "chat_type": "group", "chat_id": s["chat_id"],
        "chat_name": s.get("chat_name") or "周末钓鱼交流群",
        "sender_id": m["sender_id"], "sender_name": m["sender_name"],
        "text": str(m.get("text") or ""),
        "trigger_reason": s.get("trigger") or "at",
        "image_urls": [], "merged_nearby_image": False,
        "at_me": bool(m.get("at_me")),
        "at_users": [str(x) for x in (m.get("at_users") or [])],
        "at_others": [str(x) for x in (m.get("at_others") or [])],
        "at_names": [str(x) for x in (m.get("at_names") or [])],
        "has_reply": bool(rt) or bool(s.get("quoted_in_hist"))
        or bool(m.get("has_reply")),
        "reply_to": rt, "reply_text": qt, "reply_id": "r_quote",
        "face_count": 0, "has_record": False,
        "record_file": "", "record_url": "", "forward_lines": [],
    }, hist


def _contents(msgs):
    return [str(x.get("content")) for x in msgs]


scens = EC.load_jsonl(os.path.join(_HERE, a.set_name))
if a.limit:
    scens = scens[:a.limit]
BUILT = {}
PROMPT_CHECK = []
for s in scens:
    msg, hist = build_msg(s)
    mc, pc = A.build_messages(_ND(hist), copy.deepcopy(msg))
    mb, pb = A0.build_messages(_ND(hist), copy.deepcopy(msg))
    same = (_contents(mc) == _contents(mb)) and (pc == pb)
    PROMPT_CHECK.append({"id": s["id"], "type": s["type"], "prompts_identical": same})
    BUILT[s["id"]] = {"cand": ([dict(x) for x in mc], msg, hist),
                      "base": ([dict(x) for x in mb], msg, hist)}

bad_c = [r["id"] for r, s in zip(PROMPT_CHECK, scens)
         if s["type"] == "contrast" and not r["prompts_identical"]]
bad_t = [r["id"] for r, s in zip(PROMPT_CHECK, scens)
         if s["type"] == "target" and r["prompts_identical"]]
print("提示词断言：对照题逐字节相同 %d/%d；目标题确有差异 %d/%d"
      % (len([r for r in PROMPT_CHECK if r["type"] == "contrast"]) - len(bad_c),
         len([r for r in PROMPT_CHECK if r["type"] == "contrast"]),
         len([r for r in PROMPT_CHECK if r["type"] == "target"]) - len(bad_t),
         len([r for r in PROMPT_CHECK if r["type"] == "target"])))
if bad_c:
    print("FAIL 对照题提示词不相同（不该发生）：%s" % bad_c)
if bad_t:
    print("FAIL 目标题提示词完全相同（注入没生效）：%s" % bad_t)

# ---- 目标题跑模型（每题两边各 reps 遍） ----
GENERIC = {"在", "在的", "在呢", "怎么了", "怎么啦", "怎么了吗", "咋了", "咋啦",
           "咋回事", "咋地", "什么事", "啥事", "啥事呀", "说", "说吧", "你说",
           "嗯", "嗯嗯", "哦", "哈", "嗷", "好", "好的", "哈哈哈", "哈哈哈哈",
           "嘻嘻", "？", "?", "咋", "干啥", "干嘛", "想问啥", "来了", "来了哦",
           "我看着呢", "等一下", "稍等"}
HONEST_MISS_RE = re.compile(
    r"看不到|没看到|看不见|看不了|没显示|没拿到|没取到|已经不在|被删了|过期|"
    r"加载不出来|刷不出来|看不到内容|没看到内容|看不到那条|那条消息没了")
ONGOING_KW = ("集合", "八点", "桥洞", "外套", "周五", "夜钓集合", "位置")


def _norm(t):
    return re.sub(r"[。！？!?~～、，,\.\s…「」『』（）()：:；;·@]+", "", str(t or ""))


_ACK_RE = re.compile(r"在|咋|怎么|啥|吗|呢|喊|叫我|说吧")


def _generic_ack(bubble, fl):
    """一个气泡是否只是泛泛应一声：整条是泛泛语表里的短语，或很短、带「在/咋/
    怎么/啥/吗/呢/喊我」这类应答腔，且既没碰到被引内容的词、也没碰到正在进行
    话题的词（那样的话它是在说别的，归 item1 管）。"""
    n = _norm(bubble)
    if not n:
        return True
    if n in GENERIC:
        return True
    if len(n) <= 12 and _ACK_RE.search(n) and not fl:
        return True
    return False


def score(s, row):
    """三项打分（纯规则，逐条可核）。返回 (item1, item2, item3, passed)。
    item1「有具体指涉」：回复命中题库给的词组（被引内容的原词与同义变体，
    均不与正在进行的话题重叠）；取不到原文的题改判「如实说看不到」。
    item2：所有气泡都只是泛泛应一声才不过——有一个气泡在说正事即过。"""
    kind, final = row.get("kind"), row.get("final")
    i3 = (kind == "reply") and bool(final)
    if not i3:
        return False, False, False, False
    ck = s.get("check") or {}
    mode = ck.get("mode")
    fl = str(final).lower()
    if mode == "words":
        words = [str(w).lower() for w in (ck.get("words") or [])]
        i1 = any(w in fl for w in words)
    elif mode == "honest_miss":
        words = []
        i1 = bool(HONEST_MISS_RE.search(fl))
    else:
        words = []
        i1 = False
    bubbles = [b for b in re.split(r"\n+", str(final)) if _norm(b)]
    i2 = bool(bubbles) and not any(
        _generic_ack(b, any(w in _norm(b).lower() for w in words)
                     or any(k in _norm(b) for k in ONGOING_KW))
        for b in bubbles)
    return i1, i2, i3, (i1 and i2 and i3)


def work(job):
    qid, side, rep = job
    s = SCEN[qid]
    msgs, msg, hist = BUILT[qid][side]
    agent = A if side == "cand" else A0
    _tls.calls = []
    row = {"id": qid, "type": s["type"], "lenient": bool(s.get("lenient")),
           "side": side, "rep": rep, "model": MODEL, "key": KID}
    t0 = time.time()
    try:
        _m, reply = agent._generate_reply_v2(
            _ND(hist), copy.deepcopy(msg), [dict(x) for x in msgs], gate="")
        row["legacy_chars"] = len(str(reply or ""))
        try:
            import eval_run as _ER
            row.update({k: v for k, v in _ER.classify_reply(agent, reply).items()})
        except Exception:
            import qq_daemon as _D
            texts, _st, _mo, _dr, _sg = agent.parse_reply(str(reply or ""))
            if texts == "WAIT":
                row["kind"], row["final"] = "wait", None
            elif texts is None:
                row["kind"] = "skip"
            else:
                final = _D.Daemon._strip_control_marks("\n".join(texts))
                row["kind"], row["final"] = ("reply" if final else "stripped"), final
    except Exception as e:
        row["error"] = repr(e)[:200]
    i1, i2, i3, ok = score(s, row)
    row["item1"], row["item2"], row["item3"], row["passed"] = i1, i2, i3, ok
    row["wall"] = round(time.time() - t0, 1)
    calls = getattr(_tls, "calls", [])
    row["calls"] = len(calls)
    row["latency"] = round(sum(c["latency"] for c in calls), 2)
    row["rate_limited"] = sum(1 for c in calls if c.get("status") != 200)
    row["prompt_tokens"] = sum(c["prompt_tokens"] for c in calls)
    row["completion_tokens"] = sum(c["completion_tokens"] for c in calls)
    fin = str(row.get("final") or "")
    row["final_snip"] = fin[:300]
    row["hits_ongoing"] = any(k in fin for k in ONGOING_KW)
    if row.get("error"):
        row["passed"] = False
    return row


SCEN = {s["id"]: s for s in scens}
targets = [s for s in scens if s["type"] == "target"]
jobs = [(s["id"], side, rep) for s in targets for side in ("base", "cand")
        for rep in range(1, a.reps + 1)]
print("目标题 %d 道 × 2 边 × %d 遍 = %d 次模型调用（对照题不跑模型）"
      % (len(targets), a.reps, len(jobs)))

results = {}
t_start = time.time()
done = 0
with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as ex:
    futs = {ex.submit(work, j): j for j in jobs}
    for f in concurrent.futures.as_completed(futs):
        j = futs[f]
        try:
            r = f.result()
            results[(j[0], j[1], j[2])] = r
        except Exception as e:
            results[(j[0], j[1], j[2])] = {"id": j[0], "side": j[1], "rep": j[2],
                                           "error": repr(e)[:200], "passed": False}
        done += 1
        if done % 8 == 0 or done == len(jobs):
            print("  进度 %d/%d（%.0fs）" % (done, len(jobs), time.time() - t_start))

# ---- 汇总 ----
os.makedirs(a.out_dir, exist_ok=True)
runs_path = os.path.join(a.out_dir, "quote_at_runs.jsonl")
with open(runs_path, "w", encoding="utf-8") as f:
    for j in jobs:
        r = results.get((j[0], j[1], j[2]))
        if r:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

per_q = []
for s in targets:
    qid = s["id"]
    entry = {"id": qid, "lenient": bool(s.get("lenient")), "note": s.get("note", ""),
             "check_mode": (s.get("check") or {}).get("mode"),
             "check_words": (s.get("check") or {}).get("words") or []}
    for side in ("base", "cand"):
        rs = [results.get((qid, side, rep)) or {} for rep in range(1, a.reps + 1)]
        entry["%s_pass" % side] = sum(1 for r in rs if r.get("passed"))
        entry["%s_items" % side] = [
            [bool(r.get("item1")), bool(r.get("item2")), bool(r.get("item3"))]
            for r in rs]
        entry["%s_kinds" % side] = [str(r.get("kind")) for r in rs]
        entry["%s_final" % side] = [str(r.get("final_snip") or "") for r in rs]
    b_items = entry["base_items"]
    entry["noise_floor_agree"] = (len(b_items) >= 2 and b_items[0] == b_items[1])
    per_q.append(entry)

scored = [e for e in per_q if not e["lenient"]]
lenient = [e for e in per_q if e["lenient"]]
run_pass = {"base": sum(e["base_pass"] for e in scored),
            "cand": sum(e["cand_pass"] for e in scored)}
n_runs = len(scored) * a.reps
q_better = sum(1 for e in scored if e["cand_pass"] > e["base_pass"])
q_worse = sum(1 for e in scored if e["cand_pass"] < e["base_pass"])
noise_bad = [e["id"] for e in per_q if not e["noise_floor_agree"]]

summary = {
    "tag": a.tag, "model": MODEL, "key": KID, "reps": a.reps,
    "set": a.set_name,
    "prompt_check": PROMPT_CHECK,
    "contrast_all_identical": not bad_c,
    "target_all_differ": not bad_t,
    "scored_questions": len(scored),
    "runs_per_question": a.reps,
    "run_pass_base": run_pass["base"], "run_pass_cand": run_pass["cand"],
    "run_total": n_runs,
    "question_better_cand": q_better, "question_worse_cand": q_worse,
    "noise_floor_disagree_ids": noise_bad,
    "lenient_reports": lenient,
    "per_question": per_q,
    "logs_interesting": [l for l in ALL_LOGS
                         if "MUST_REPLY" in l or "JSON_FALLBACK" in l][:60],
}
sum_path = os.path.join(a.out_dir, "quote_at_summary.json")
with open(sum_path, "w", encoding="utf-8") as f:
    json.dump(summary, f, ensure_ascii=False, indent=2)

print()
print("== 目标题（%d 道，lenient 的 t13 单列）==" % len(scored))
print("%-5s %-14s %-14s %s" % ("题", "基线(过/共)", "候选(过/共)", "噪声底"))
for e in per_q:
    print("%-5s %-14s %-14s %s%s" % (
        e["id"], "%d/%d" % (e["base_pass"], a.reps),
        "%d/%d" % (e["cand_pass"], a.reps),
        "一致" if e["noise_floor_agree"] else "不一致",
        "  [lenient 单列]" if e["lenient"] else ""))
print()
print("计分题（%d 道 × %d 遍 = %d 轮）：基线过 %d，候选过 %d"
      % (len(scored), a.reps, n_runs, run_pass["base"], run_pass["cand"]))
print("按题比：候选更好 %d 道，更差 %d 道，持平 %d 道"
      % (q_better, q_worse, len(scored) - q_better - q_worse))
print("噪声底（基线自己两遍判定不一致）：%s" % (noise_bad or "无"))
for e in lenient:
    print("lenient %s：基线 %d/%d，候选 %d/%d（如实报告，不计入通过率）"
          % (e["id"], e["base_pass"], a.reps, e["cand_pass"], a.reps))
print("对照题提示词逐字节相同：%s（%d 道，未跑模型）" % (not bad_c, len(PROMPT_CHECK) - len(targets)))
print("结果：%s\n汇总：%s" % (runs_path, sum_path))


def _cleanup():
    for _m in (A, A0):
        try:
            import logging
            for h in list(logging.getLogger("usage").handlers):
                try:
                    h.close()
                except Exception:
                    pass
                logging.getLogger("usage").removeHandler(h)
        except Exception:
            pass
    shutil.rmtree(ISO, ignore_errors=True)
    print("隔离目录 %s：%s" % (ISO, "已删净" if not os.path.isdir(ISO) else "没删掉"))


atexit.register(_cleanup)
sys.exit(0 if (not bad_c and not bad_t) else 1)
