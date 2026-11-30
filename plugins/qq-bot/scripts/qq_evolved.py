#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_evolved.py — 自进化观察的存储 / 反馈 / 归纳（纯逻辑模块）。

只做条目存储、反馈记账、状态归纳：不调模型、不读配置、不联网、不依赖任何
qq 模块（只用标准库）。app-config 的开关与上限由调用方（qq_bot_agent 薄包装）
读好传进来。条目格式 = 原 {ts, note} 扩成八个字段：
  ts        产出时间（秒）
  note      观察文本（≤60 字）
  kind      style / timing / content / lesson（旧条目兜底 style）
  score     净反馈分（正负反馈的代数和；旧条目兜底 0）
  evidence  触发提炼的原话摘要（≤40 字、无 @ 与 QQ 号；旧条目空串）
  status    candidate / active / retired（旧条目兜底 active；总开关关时新条目
            一律 active，由调用方传入）
  uses      被注入提示词的次数（touch_uses 记，按条目节流）
  feedback  {"pos": n, "neg": n, "days": {日期: {"pos": n, "neg": n}}, "last_ts": t}
            days 只保留最近 10 天（settle 的「连续 3 天」与界面反馈计数都用它）
另：retired 条目带 retired_at（停用时刻，满 30 天删除）；旧条目缺的 mid 在读
时补 "%x-<序号>" 的确定值（同一条每次读出同一个），写入时的 mid = ts + 随机数。

文件仍是 JSON（styles/evolved.json）：{人设名: {"enabled": bool, "notes": [...]}}。
所有写入经模块内同一把锁 _LOCK；重写一律「写临时文件 → os.replace」——
Windows 下半截文件读不出来，人设的观察会全丢。

公共接口（WP-13 派单定稿；qq_bot_agent 留薄包装）：
  notes(persona)                              该人设全部条目（读时兜底、补 mid）
  append(persona, items, status=..., max_notes=..., ts=...)
                                              追加（note 全文去重、封顶）
  set_status(persona, mids_or_indexes, status)
  add_feedback(persona, predicate, delta, now=...)
  settle(persona, now, max_active=20)         归纳（每日复盘末尾调一次）
  entries_for_inject(persona, n, only_active) 按注入规则选条目（带 mid/kind）
  inject_notes(persona, n, only_active)       上面那行的 note 文本串（便捷层）
  touch_uses(persona, mids, now=...)          被注入记 uses（10 分钟节流）
  normalize(rec, seq=0) / clean_evidence(text)（管理台与 agent 复用）
"""
import datetime
import json
import os
import random
import re
import tempfile
import threading
import time

# 数据目录：默认 ~/.zcode-qq-bot；QQBOT_DATA_DIR 覆盖（与 qq_common 同一套
# 解析）。qq_bot_agent import 时会用 EVOLVED_PATH 覆盖本值，以它为准。
_DATA_DIR = os.environ.get("QQBOT_DATA_DIR") or os.path.join(
    os.path.expanduser("~"), ".zcode-qq-bot")
PATH = os.path.join(_DATA_DIR, "styles", "evolved.json")

_LOCK = threading.Lock()

KINDS = ("style", "timing", "content", "lesson")
STATUSES = ("candidate", "active", "retired")

# 注入节流：同一条 10 分钟内只写一次盘（注入每条回复都发生，不能每条都写）
_TOUCH_TS = {}
_TOUCH_THROTTLE_SEC = 600

_QQ_NUM_RE = re.compile(r"\d{5,}")


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def clean_evidence(text):
    """evidence 净化：去掉 @ 与 5 位以上的数字串（QQ 号）、压缩空白、截 40 字。
    不带昵称由提示词约束，这里兜住机器可判的两类。"""
    t = re.sub(r"\s+", " ", str(text or "").replace("@", " "))
    t = _QQ_NUM_RE.sub("…", t)
    return t.strip()[:40]


def normalize(rec, seq=0):
    """旧条目读时兜底：kind=style、status=active、score=0、evidence 空、uses=0、
    feedback 全零；mid 缺了补 "%x-<seq>"（seq=序号；同一条每次读出同一个）。
    不改已有字段；返回新 dict。"""
    if not isinstance(rec, dict):
        rec = {}
    out = dict(rec)
    out["note"] = str(out.get("note", "")).strip()[:60]
    ts = _int(out.get("ts"))
    out["ts"] = ts
    if out.get("kind") not in KINDS:
        out["kind"] = "style"
    if out.get("status") not in STATUSES:
        out["status"] = "active"
    out["score"] = _int(out.get("score"))
    out["evidence"] = str(out.get("evidence", "")).strip()[:40]
    out["uses"] = _int(out.get("uses"))
    fb = out.get("feedback")
    if not isinstance(fb, dict):
        fb = {}
    days = fb.get("days")
    if not isinstance(days, dict):
        days = {}
    out["feedback"] = {"pos": max(0, _int(fb.get("pos"))),
                       "neg": max(0, _int(fb.get("neg"))),
                       "days": days,
                       "last_ts": _int(fb.get("last_ts"))}
    if not out.get("mid"):
        out["mid"] = "%x-%d" % (ts, seq)
    return out


def _valid(rec):
    return isinstance(rec, dict) and str(rec.get("note", "")).strip()


def _load_data():
    try:
        with open(PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_data_locked(data):
    """原子重写：写临时文件 → os.replace。调用方须已持 _LOCK
    （Windows 下半截文件读不出来，人设的观察会全丢）。"""
    d = os.path.dirname(PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d or ".", prefix="evowr_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2))
        os.replace(tmp, PATH)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _entry_of(data, persona, create=False):
    entry = data.get(persona)
    if not isinstance(entry, dict):
        if not create:
            return None
        entry = {"enabled": True, "notes": []}
        data[persona] = entry
    if not isinstance(entry.get("notes"), list):
        entry["notes"] = []
    return entry


def notes(persona):
    """该人设全部条目（读时兜底 normalize；坏条目跳过；文件顺序 = 时间顺序）。"""
    data = _load_data()
    entry = _entry_of(data, persona)
    if entry is None:
        return []
    return [normalize(r, i) for i, r in enumerate(entry.get("notes", []))
            if _valid(r)]


def append(persona, items, status="active", max_notes=30, ts=None):
    """追加观察（note 全文精确去重、封顶 max_notes），返回实际追加条数。
    items 是 str 列表（kind=style、无 evidence）或 dict 列表
    ({note, kind?, evidence?}；kind 不合法回 style，evidence 过净化）。
    status 由调用方按总开关传：关=active（与从前一致）、开=candidate。"""
    now = int(time.time()) if ts is None else int(ts)
    made = []
    for it in (items or []):
        if isinstance(it, dict):
            note = str(it.get("note", "")).strip()[:60]
            if not note:
                continue
            kind = it.get("kind") if it.get("kind") in KINDS else "style"
            made.append({"ts": now, "note": note, "kind": kind, "score": 0,
                         "evidence": clean_evidence(it.get("evidence")),
                         "status": status, "uses": 0,
                         "feedback": {"pos": 0, "neg": 0, "days": {}, "last_ts": 0}})
        else:
            note = str(it).strip()[:60]
            if not note:
                continue
            made.append({"ts": now, "note": note, "kind": "style", "score": 0,
                         "evidence": "", "status": status, "uses": 0,
                         "feedback": {"pos": 0, "neg": 0, "days": {}, "last_ts": 0}})
    if not made:
        return 0
    added = 0
    with _LOCK:
        data = _load_data()
        entry = _entry_of(data, persona, create=True)
        existing = {str(n.get("note", "")) for n in entry["notes"] if isinstance(n, dict)}
        for m in made:
            if m["note"] in existing:
                continue
            m["mid"] = "%x-%06x" % (m["ts"], random.randrange(0x1000000))
            existing.add(m["note"])
            entry["notes"].append(m)
            added += 1
        entry["notes"] = entry["notes"][-max(1, int(max_notes)):]
        _write_data_locked(data)
    return added


def set_status(persona, mids_or_indexes, status):
    """把指定条目改成 status（mid 字符串或该人设条目列表里的下标均可），
    返回改动条数。status 不合法 / 人设不存在 → 0（不写）。改为 retired 时
    补 retired_at（已带则保留）。未触及的条目在文件里原样保留。"""
    if status not in STATUSES:
        return 0
    want_mids, want_idx = set(), set()
    for x in (mids_or_indexes or []):
        if isinstance(x, bool):
            continue
        if isinstance(x, int):
            want_idx.add(int(x))
        else:
            x = str(x).strip()
            if x:
                want_mids.add(x)
    if not want_mids and not want_idx:
        return 0
    changed = 0
    with _LOCK:
        data = _load_data()
        entry = _entry_of(data, persona)
        if entry is None:
            return 0
        kept = []
        for i, raw in enumerate(entry.get("notes", [])):
            if not _valid(raw):
                kept.append(raw)
                continue
            e = normalize(raw, i)
            if e["mid"] in want_mids or i in want_idx:
                e["status"] = status
                if status == "retired":
                    e.setdefault("retired_at", int(time.time()))
                kept.append(e)
                changed += 1
            else:
                kept.append(raw)
        if changed:
            entry["notes"] = kept
            _write_data_locked(data)
    return changed


def _prune_days(days, now):
    """days 只保留最近 10 天（settle 只看 3 天；多留余量给界面）。"""
    if not isinstance(days, dict) or len(days) <= 10:
        return
    try:
        today = datetime.date.fromtimestamp(float(now))
    except (OverflowError, OSError, ValueError):
        return
    keep = set()
    for i in range(10):
        keep.add((today - datetime.timedelta(days=i)).isoformat())
    for k in list(days):
        if k not in keep:
            days.pop(k, None)


def add_feedback(persona, predicate, delta, now=None):
    """给满足 predicate(entry) 的条目各记一次反馈（delta>0 正 / <0 负；
    predicate=None 视为全匹配），返回记到反馈的条数。pos/neg 计数、当日
    计数、score 同步更新；整段持锁、只重写被触及的条目。"""
    if not delta:
        return 0
    now = time.time() if now is None else float(now)
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    changed = 0
    with _LOCK:
        data = _load_data()
        entry = _entry_of(data, persona)
        if entry is None:
            return 0
        kept = []
        for i, raw in enumerate(entry.get("notes", [])):
            if not _valid(raw):
                kept.append(raw)
                continue
            e = normalize(raw, i)
            try:
                hit = True if predicate is None else bool(predicate(e))
            except Exception:
                hit = False
            if not hit:
                kept.append(raw)
                continue
            fb = e["feedback"]
            if delta > 0:
                fb["pos"] += 1
            else:
                fb["neg"] += 1
            dcount = fb["days"].get(day)
            if not isinstance(dcount, dict):
                dcount = {"pos": 0, "neg": 0}
                fb["days"][day] = dcount
            if delta > 0:
                dcount["pos"] = _int(dcount.get("pos")) + 1
            else:
                dcount["neg"] = _int(dcount.get("neg")) + 1
            fb["last_ts"] = int(now)
            _prune_days(fb["days"], now)
            e["score"] = _int(e.get("score")) + delta
            kept.append(e)
            changed += 1
        if changed:
            entry["notes"] = kept
            _write_data_locked(data)
    return changed


def _neg_streak3(days, now):
    """最近 3 个完整自然日（不含今天）每天都记过反馈，且每天负 ≥ 正。
    某天一条反馈都没有 → 不成立（没被反馈过的条目不该因「沉默」被停用）。"""
    try:
        base = datetime.date.fromtimestamp(float(now))
    except (OverflowError, OSError, ValueError):
        return False
    for i in (1, 2, 3):
        c = (days or {}).get((base - datetime.timedelta(days=i)).isoformat())
        if not isinstance(c, dict) or (_int(c.get("pos")) + _int(c.get("neg"))) <= 0:
            return False
        if _int(c.get("neg")) < _int(c.get("pos")):
            return False
    return True


def settle(persona, now=None, max_active=20):
    """归纳（每日复盘末尾调一次；总开关开着才会被调）：
    ① candidate 累计正反馈 ≥2 → active；
    ② active 连续 3 个完整自然日每天都有反馈且当日负 ≥ 正 → retired（记 retired_at）；
    ③ retired 满 30 天删除（retired_at 缺失时按条目 ts 兜底）；
    ④ active 超过 max_active → score 最低的（同分按更旧）退回 candidate；
       恰好等于上限不动。
    没有任何改动不写盘。返回 {"promoted","retired","deleted","demoted"}。"""
    now = time.time() if now is None else float(now)
    out = {"promoted": 0, "retired": 0, "deleted": 0, "demoted": 0}
    with _LOCK:
        data = _load_data()
        entry = _entry_of(data, persona)
        if entry is None:
            return out
        ents = [normalize(r, i) for i, r in enumerate(entry.get("notes", []))
                if _valid(r)]
        kept = []
        for e in ents:
            if e["status"] == "candidate" and e["feedback"]["pos"] >= 2:
                e["status"] = "active"
                out["promoted"] += 1
            elif e["status"] == "active" and _neg_streak3(e["feedback"]["days"], now):
                e["status"] = "retired"
                e["retired_at"] = int(now)
                out["retired"] += 1
            if e["status"] == "retired":
                retired_at = _int(e.get("retired_at")) or e["ts"]
                if now - retired_at >= 30 * 86400:
                    out["deleted"] += 1
                    continue
            kept.append(e)
        max_active = max(1, _int(max_active, 20) or 20)
        actives = [e for e in kept if e["status"] == "active"]
        if len(actives) > max_active:
            ranked = sorted(actives, key=lambda e: (e["score"], e["ts"]))
            for e in ranked[:len(actives) - max_active]:
                e["status"] = "candidate"
                out["demoted"] += 1
        if any(out.values()):
            entry["notes"] = kept
            _write_data_locked(data)
    return out


def entries_for_inject(persona, n, only_active=False):
    """按注入规则选条目：该人设最后 n 条（only_active=True 时只在 active 里
    数），时间顺序（旧→新）保持。n ≤ 0 → 空列表。"""
    ents = notes(persona)
    if only_active:
        ents = [e for e in ents if e["status"] == "active"]
    n = int(n or 0)
    if n <= 0:
        return []
    return ents[-n:]


def inject_notes(persona, n, only_active=False):
    """entries_for_inject 的便捷层：只返回 note 文本串（旧→新）。"""
    return [e["note"] for e in entries_for_inject(persona, n, only_active)]


def touch_uses(persona, mids, now=None):
    """被注入的条目 uses+=1（按条目 10 分钟节流：注入每条回复都发生）。
    返回本次实际写盘的条数。"""
    now = time.time() if now is None else float(now)
    want, seen = [], set()
    for m in (mids or []):
        m = str(m or "")
        if not m or m in seen:
            continue
        seen.add(m)
        if now - _TOUCH_TS.get(m, 0.0) < _TOUCH_THROTTLE_SEC:
            continue
        want.append(m)
    if not want:
        return 0
    changed = 0
    with _LOCK:
        data = _load_data()
        entry = _entry_of(data, persona)
        if entry is None:
            return 0
        kept = []
        for i, raw in enumerate(entry.get("notes", [])):
            if not _valid(raw):
                kept.append(raw)
                continue
            e = normalize(raw, i)
            if e["mid"] in want:
                e["uses"] = _int(e.get("uses")) + 1
                _TOUCH_TS[e["mid"]] = now
                kept.append(e)
                changed += 1
            else:
                kept.append(raw)
        if changed:
            entry["notes"] = kept
            _write_data_locked(data)
    # 节流表有界（混进来的死 mid 靠时间自然过期；超限整体清一次）
    if len(_TOUCH_TS) > 4000:
        for m in sorted(_TOUCH_TS, key=_TOUCH_TS.get)[:2000]:
            _TOUCH_TS.pop(m, None)
    return changed
