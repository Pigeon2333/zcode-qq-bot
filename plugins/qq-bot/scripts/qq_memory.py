#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_memory.py — 长期记忆的存储 / 检索 / 打分（纯逻辑模块）。

只做存储、检索、打分：不调模型、不读配置、不联网、不依赖任何 qq 模块
（只用标准库）。条目格式 = 原四字段（ts / scope / id / text）+ 六个新字段：
  mid      稳定 ID：写入时 "%x-%06x" % (ts, 随机数)；旧条目缺了在读时补
           "%x-<行号>"（确定值，同一条每次读出同一个 mid）
  kind     fact / preference / event / promise（本版只写不用，规则见 infer_kind）
  src      heard / owner / inferred（本版只写不用）
  conf     0–1（默认 0.5）
  hits / last_hit   命中统计（mark_hit 记，本版无调用方，WP-12 用）

文件仍是 JSONL、一行一条（memory_stream.jsonl）。所有写入经模块内同一把
锁 _LOCK（agent 工作线程与管理台共用）；重写一律「写临时文件 → os.replace」，
追加即开即闭（长期持有句柄会挡住 Windows 下的原子替换）。

公共接口（WP-11 定稿）：
  存储层  load / append / rewrite / rewrite_lines / rotate_if_needed
  条目    make_record / normalize / same_fact / same_source / infer_kind
  写入口  remember（persist_memo 的本体）/ forget（_memory_forget 的本体）
  读入口  recall（memory_snippets 的本体，recent / keyword 两模式）/ mark_hit / render
  打分    score（keyword 模式的相关性打分，纯函数）

评测隔离（16.5）与本模块无关；kind / src 本版不进提示词，表现零变化。
"""
import json
import os
import random
import re
import tempfile
import threading
import time

# 所有对流水文件的写入共用这一把锁（agent 并行工作线程 + 管理台进程内直调）。
# 追加 / 查重 / 同一条事实重写 / 纠错 / 轮转 / 命中统计整段持锁，不会在
# 轮转重写窗口里丢行。
_LOCK = threading.Lock()
_ROTATE_OK = {"ts": 0.0}          # 上次轮转时刻（1 小时节流，避免频繁重写）
MEM_MAX_BYTES = 8 * 1024 * 1024   # 记忆流水轮转阈值（8MB；超出保最近 4MB）

# 轮转日志钩子：宿主（qq_bot_agent）可注入自己的 out()；纯模块自身不打印。
log = None


def _log(msg):
    fn = log
    if fn:
        try:
            fn(msg)
        except Exception:
            pass


# ---------------- kind / src 的确定性规则（本版只写不用） ----------------
# 「同一条事实」判定里允许剥离的相对时间词白名单：只认这些，其余一律不剥。
# 周X / 礼拜X 不剥（周一是具体的日子，换一天通常是另一件事）；
# X 点 X 分 / X 号 / X 月 X 日里的数字不剥；序数、楼号、数量一律不剥。
_REL_TIME_WORDS = ("今天", "明天", "后天", "大后天", "昨天", "前天", "本周", "下周",
                   "上周", "这周", "周末", "月底", "月初", "年底", "年初", "晚上",
                   "下午", "中午", "早上", "凌晨")

# promise（约定/提醒类，且须是主人的话）；preference（偏好类，不限谁说）
_PROMISE_HINTS = ("约", "说好", "提醒", "今天", "明天", "后天", "大后天", "昨天",
                  "前天", "本周", "下周", "上周", "周末", "月底", "月初", "年底",
                  "年初")
_PREFERENCE_HINTS = ("喜欢", "讨厌", "爱吃", "不吃", "偏好")
_DOW_RE = re.compile(r"周[一二三四五六日天]|礼拜[一二三四五六日天]")


def infer_kind(text, src="heard"):
    """kind 的确定性规则（不调模型）：主人的话里带约定/时间/提醒类词 →
    promise；带偏好类词 → preference；否则 fact。规则表 = 顶部常量。"""
    t = str(text or "")
    if src == "owner" and (any(w in t for w in _PROMISE_HINTS) or _DOW_RE.search(t)):
        return "promise"
    if any(w in t for w in _PREFERENCE_HINTS):
        return "preference"
    return "fact"


# ---------------- 条目 ----------------

def make_record(scope, cid, text, kind="fact", src="heard", conf=0.5):
    """造一条新条目：原四字段 + 六个新字段；mid = ts + 24 位随机数。"""
    ts = int(time.time())
    return {"ts": ts, "scope": scope, "id": str(cid), "text": str(text),
            "mid": "%x-%06x" % (ts, random.randrange(0x1000000)),
            "kind": kind, "src": src, "conf": conf, "hits": 0, "last_hit": 0}


def normalize(rec, seq=0):
    """旧条目读时兜底：kind=fact, src=heard, conf=0.5, hits=0, last_hit=0；
    mid 缺了用 "%x-<seq>" 补一个确定值（seq=行号；同一条每次读出同一个）。
    不改动已有字段，返回新 dict。"""
    if not isinstance(rec, dict):
        rec = {}
    out = dict(rec)
    out.setdefault("kind", "fact")
    out.setdefault("src", "heard")
    out.setdefault("conf", 0.5)
    out.setdefault("hits", 0)
    out.setdefault("last_hit", 0)
    if not out.get("mid"):
        try:
            ts = int(out.get("ts", 0) or 0)
        except (TypeError, ValueError):
            ts = 0
        out["mid"] = "%x-%d" % (ts, seq)
    return out


def load(path):
    """读整条流水；坏行跳过；旧条目（缺字段）读时兜底 normalize。"""
    out = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for i, ln in enumerate(f):
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(normalize(rec, i))
    except OSError:
        return []
    return out


# ---------------- 「同一条事实」判定 ----------------

def _norm_text(s):
    """归一化：去全部空白、转小写。"""
    return re.sub(r"\s+", "", str(s or "")).lower()


def _strip_rel_time(s):
    """只剥白名单里的相对时间词（长词优先，避免「大后天」被「后天」拆坏），
    剥完再压一次空白。数字、周X、礼拜X 一律不剥。"""
    for w in sorted(_REL_TIME_WORDS, key=len, reverse=True):
        s = s.replace(w, "")
    return re.sub(r"\s+", "", s)


def same_source(a, b):
    """同源判定（原 _memo_same_source 原样搬入）：归一化后互为前缀
    （公共前缀 ≥6 字且一方是另一方前缀），抓住同文、截断变体、加语气词变体。
    24 小时内的查重继续用它（行为同改前）。"""
    a, b = _norm_text(a), _norm_text(b)
    n = min(len(a), len(b))
    if n < 6:
        return False
    return a[:n] == b[:n]


def same_fact(a, b):
    """「同一条事实」判定（2026-11-30 裁法定稿）：
    前置：同 scope + 同 id。
    ① 归一化（去全部空白、转小写）、只剥白名单相对时间词（不剥任何数字、
       不剥周X）后完全相等——且两边剥完的剩余都非空（剥完只剩时间词 =
       这条记忆里没有事实，不参与合并）；
    ② 或不做任何剥离，归一化后一方是另一方的前缀且公共前缀 ≥ 10 字。
    其余一律 False（并错一条就丢一条事实，故意从严）。"""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    if str(a.get("scope")) != str(b.get("scope")) or \
            str(a.get("id")) != str(b.get("id")):
        return False
    na, nb = _norm_text(a.get("text")), _norm_text(b.get("text"))
    sa, sb = _strip_rel_time(na), _strip_rel_time(nb)
    if sa and sb and sa == sb:
        return True
    n = min(len(na), len(nb))
    return n >= 10 and na[:n] == nb[:n]


# ---------------- 存储层（写入全部持 _LOCK） ----------------

def _append_locked(path, rec):
    """追加一行 JSONL：即开即闭（不用常驻 FileHandler——长期持有句柄会挡住
    管理台对该文件的原子重写，Windows 下 replace 被拒）。调用方须已持 _LOCK。
    失败静默（行为同改前的 _append_memory）。"""
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def append(path, rec):
    """原子追加一条记录；返回这条的 mid（rec 里没有就返回空串）。"""
    with _LOCK:
        _append_locked(path, rec)
    return str(rec.get("mid") or "") if isinstance(rec, dict) else ""


def _write_lines_locked(path, lines):
    """原子重写原始行：写临时文件 → os.replace。调用方须已持 _LOCK。"""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    _fd, _tpath = tempfile.mkstemp(dir=d or ".", prefix="memwr_", suffix=".tmp")
    try:
        with os.fdopen(_fd, "w", encoding="utf-8") as f:
            f.writelines(lines)
        os.replace(_tpath, path)
    except OSError:
        try:
            os.unlink(_tpath)
        except OSError:
            pass
        raise


def rewrite(path, records):
    """原子重写整份流水为 records（纠错 / 更新 / 清空用）。"""
    lines = [json.dumps(r, ensure_ascii=False) + "\n" for r in records]
    with _LOCK:
        _write_lines_locked(path, lines)


def rewrite_lines(path, lines):
    """原子重写原始行（管理台按行号编辑 / 删除用：未触及的行逐字节保留）。
    与 rewrite 共用同一把锁。"""
    with _LOCK:
        _write_lines_locked(path, list(lines))


def _rotate_locked(path, max_bytes):
    """轮转：只保留最近一半（按 utf-8 字节）。调用方须已持 _LOCK。
    返回 True 表示执行了重写。"""
    try:
        if os.path.getsize(path) <= max_bytes:
            return False
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError as e:
        _log("MEMORY_ROTATE_FAIL %r" % e)
        return False
    keep = max_bytes // 2
    kept, size = [], 0
    for ln in reversed(lines):
        size += len(ln.encode("utf-8"))
        kept.append(ln)
        if size >= keep:
            break
    kept.reverse()
    try:
        _write_lines_locked(path, kept)
    except OSError as e:
        _log("MEMORY_ROTATE_FAIL %r" % e)
        return False
    _log("MEMORY_ROTATED %d->%d lines" % (len(lines), len(kept)))
    return True


def rotate_if_needed(path, max_bytes=MEM_MAX_BYTES):
    """流水超 max_bytes 时只保留最近一半；执行了轮转返回 True。"""
    with _LOCK:
        return _rotate_locked(path, max_bytes)


# ---------------- 写入口（persist_memo 的本体） ----------------

def _dup_recent(path, text, now):
    """24 小时内同源查重（旧 persist_memo 的规则原样保留）：最近 400 行、
    ts 在 24 小时内、same_source 命中即 True。不按 scope/id 过滤（同改前）。
    调用方须已持 _LOCK。"""
    key = _norm_text(text)[:18]
    if not key:
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()[-400:]
    except OSError:
        return False
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("ts", 0) > now - 86400 \
                and same_source(r.get("text", ""), text):
            return True
    return False


def _update_same_fact(path, rec, now):
    """找该对象「同一条事实」的旧条目并原位更新（text/ts/conf 改、
    hits/last_hit/mid/scope/id/kind/src 保留）；多条命中取最近一条。
    返回旧条目 mid；没命中或写失败返回 None。调用方须已持 _LOCK。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return None
    hit, hit_rec = -1, None
    for i, ln in enumerate(lines):
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict) and same_fact(r, rec):
            hit, hit_rec = i, r
    if hit < 0:
        return None
    old = normalize(hit_rec, hit)
    old["text"] = rec["text"]
    old["ts"] = rec["ts"]
    old["conf"] = rec["conf"]
    lines[hit] = json.dumps(old, ensure_ascii=False) + "\n"
    try:
        _write_lines_locked(path, lines)
    except OSError as e:
        _log("MEMORY_UPDATE_FAIL %r" % e)
        return None
    return str(old.get("mid") or "")


def remember(path, scope, cid, text, kind="", src="", conf=0.5):
    """写一条记忆。返回 (result, mid)，result ∈：
      "skip"    文本剥掉首尾空白后为空（不入库）
      "dup"     24 小时内已有同源条目（旧查重规则原样保留；不写）
      "update"  命中同一条事实：改旧条目的 text/ts/conf（不追加；行数不变）
      "new"     追加一条新条目（六个新字段齐），随后按 8MB 阈值轮转
    查重 → 判定 → 写（追加或重写）→ 轮转整段持 _LOCK：多个工作线程同时写
    记忆不会双双过查重，也不会在轮转重写窗口里丢行（锁内只有文件 IO）。"""
    text = str(text or "").strip()
    if not text:
        return "skip", ""
    if not src:
        src = "heard"
    if not kind:
        kind = infer_kind(text, src)
    now = int(time.time())
    rec = make_record(scope, cid, text, kind, src, conf)
    with _LOCK:
        if _dup_recent(path, text, now):
            return "dup", ""
        mid = _update_same_fact(path, rec, now)
        if mid is not None:
            return "update", mid
        _append_locked(path, rec)
        # 轮转（1 小时节流；同改前：先记账再轮转，失败静默）
        if now - _ROTATE_OK["ts"] > 3600:
            try:
                if os.path.getsize(path) > MEM_MAX_BYTES:
                    _ROTATE_OK["ts"] = now
                    _rotate_locked(path, MEM_MAX_BYTES)
            except OSError:
                pass
        return "new", str(rec.get("mid") or "")


def forget(path, keywords, scope=None, cid=None):
    """记忆纠错：删掉文本含任一关键词的记忆行（物理重写流水文件），
    返回删掉的条数。keywords 每个先 strip+lower、长度 ≥2、最多取前 3 个
    （同旧 _memory_forget）；scope / cid 给了就只删该对象的。其余行
    逐字节保留（含坏行）。"""
    kws = [str(k).strip().lower() for k in (keywords or [])
           if len(str(k).strip()) >= 2][:3]
    if not kws:
        return 0
    with _LOCK:
        try:
            with open(path, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            return 0
        keep, dropped = [], 0
        for ln in lines:
            try:
                rec = json.loads(ln)
                txt = str(rec.get("text") or "").lower()
            except ValueError:
                keep.append(ln)
                continue
            if not isinstance(rec, dict):
                keep.append(ln)
                continue
            if scope is not None and rec.get("scope") != scope:
                keep.append(ln)
                continue
            if cid is not None and str(rec.get("id")) != str(cid):
                keep.append(ln)
                continue
            if txt and any(k in txt for k in kws):
                dropped += 1
                continue
            keep.append(ln)
        if dropped:
            try:
                _write_lines_locked(path, keep)
            except OSError as e:
                _log("MEMORY_FORGET_FAIL %r" % e)
                return 0
        return dropped


# ---------------- 读入口（memory_snippets 的本体） ----------------

def _ts_of(rec):
    """条目 ts 的安全取值（排序键用；坏值按 0）。"""
    try:
        return int(rec.get("ts", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _recall_keyword(path, scope, cid, limit, topic, now):
    """keyword 模式（WP-12）：读该 scope + id 的全量条目（不早停——8MB 上限、
    单对象通常几百条，可接受），score() 打分后：得分 > 0（至少命中一个话题
    关键词）的按分降序取前 limit 条，不足 limit 用「最近的」补足；总条数
    不变（仍 ≤ limit）；按 ts 升序输出（保持时间顺序，模型读起来自然）。
    topic 为空 / 一条都不命中时退化为最近 limit 条——与 recent 模式完全一致。"""
    recs = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for i, ln in enumerate(f):
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("scope") == scope \
                        and str(rec.get("id")) == str(cid):
                    recs.append(normalize(rec, i))
    except OSError:
        return []
    if not recs or limit <= 0:
        return []
    scores = score(recs, topic, now)
    # 得分 > 0 的按（分数降序、同分新者优先）排；同分先后不影响总条数与升序输出
    ranked = sorted((i for i in range(len(recs)) if scores[i] > 0),
                    key=lambda i: (-scores[i], -_ts_of(recs[i])))
    chosen = ranked[:limit]
    if len(chosen) < limit:
        have = set(chosen)
        for i in range(len(recs) - 1, -1, -1):   # 从文件尾（最近）往回补足
            if len(chosen) >= limit:
                break
            if i not in have:
                chosen.append(i)
                have.add(i)
    chosen.sort(key=lambda i: (_ts_of(recs[i]), i))   # 稳定：同 ts 保持文件顺序
    return [recs[i] for i in chosen]


def recall(path, scope, cid, limit=12, mode="recent", topic="", now=None):
    """取该对象（scope + id）的记忆，返回条目 dict 列表（旧 → 新）。
    mode="recent"：倒序读 + 攒够 limit*3 即停（新记忆在文件尾，顺序全量扫描
    在活跃对象上白读 99% 的旧行）——与改前的 memory_snippets 逐字节等价
    （配合 render）。
    mode="keyword"（WP-12，由 reply_config.memory_recall 控制）：见
    _recall_keyword——先挑和当前话题相关的，不够用最近的补，总条数不变。"""
    if mode == "keyword":
        return _recall_keyword(path, scope, cid, limit, topic, now)
    items = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        for i in range(len(lines) - 1, -1, -1):
            try:
                rec = json.loads(lines[i])
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("scope") == scope \
                    and str(rec.get("id")) == str(cid):
                items.append(normalize(rec, i))
                if len(items) >= limit * 3:
                    break
        items.reverse()
    except OSError:
        return []
    return items


def render(records):
    """「[MM-DD] 文本」行，格式与改前 memory_snippets 逐字一致（截 150 字）。"""
    return ["[%s] %s" % (time.strftime("%m-%d", time.localtime(r.get("ts", 0))),
                         str(r.get("text", ""))[:150])
            for r in records]


# ---------------- 命中统计（WP-12：被注入的记忆记 last_hit / hits） ----------------

_MARK_THROTTLE = {}   # mid -> 上次写盘时刻（同一条 10 分钟内只写一次盘）
_MARK_THROTTLE_SEC = 600


def mark_hit(path, mids, now=None):
    """被注入的记忆记 last_hit=now、hits+=1。按条目节流（同一条 10 分钟内
    只写一次盘）；写失败静默（不影响回复）。整段持 _LOCK。"""
    now = time.time() if now is None else now
    want = []
    seen = set()
    for m in (mids or []):
        m = str(m or "")
        if not m or m in seen:
            continue
        seen.add(m)
        if now - _MARK_THROTTLE.get(m, 0.0) < _MARK_THROTTLE_SEC:
            continue
        want.append(m)
    if not want:
        return
    try:
        with _LOCK:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    lines = f.readlines()
            except OSError:
                return
            changed = False
            for i, ln in enumerate(lines):
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(r, dict):
                    continue
                m = str(r.get("mid") or "")
                if m not in want:
                    continue
                try:
                    r["hits"] = int(r.get("hits", 0) or 0) + 1
                except (TypeError, ValueError):
                    r["hits"] = 1
                r["last_hit"] = int(now)
                _MARK_THROTTLE[m] = now
                lines[i] = json.dumps(r, ensure_ascii=False) + "\n"
                changed = True
            if changed:
                _write_lines_locked(path, lines)
    except OSError:
        pass


# ---------------- 相关性打分（WP-12 keyword 模式用；纯函数） ----------------

STOPWORDS = set("了吗呢吧呀哦啊哈嗯嘿呢嘛啦咯咯的了是我你他她它们这个那个什么怎么"
                "要不要没有有点挺蛮好很挺再又就都还也和跟被把让想去说的"
                "一二三四五六七八九十现在刚才然后所以但是因为如果".split()) | \
    {"我们", "你们", "他们", "可以", "一下", "有点", "感觉", "今天", "明天",
     "还是", "或者", "东西", "时候", "什么", "怎么", "可能"}


_KW_TOKEN_RE = re.compile(r"([\u4e00-\u9fff]+)|([a-zA-Z]{3,})")


def content_keywords(text):
    """内容关键词（自 qq_bot_agent._content_keywords 原样搬入，原处留别名）：
    中文段切成 2/3 字滑窗 n-gram（去停用词），英文取 3+ 字母词，上限 48 个。
    n-gram 天然对齐，不受贪婪切词错位影响。
    按首次出现位置截断（同一位置先 2 字后 3 字，英文词按出现位置排在相应位置）：
    不用 set 切片是为了不受 PYTHONHASHSEED 影响，保证跨进程召回结果确定可复现。"""
    text = str(text or "")
    out = set()
    for m in _KW_TOKEN_RE.finditer(text):
        run = m.group(1)
        if run is not None:
            rlen = len(run)
            for i in range(rlen - 1):
                g2 = run[i:i + 2]
                if g2 not in STOPWORDS:
                    out.add(g2)
                    if len(out) >= 48:
                        return out
                if i + 2 < rlen:
                    g3 = run[i:i + 3]
                    if g3 not in STOPWORDS:
                        out.add(g3)
                        if len(out) >= 48:
                            return out
        else:
            out.add(m.group(2).lower())
            if len(out) >= 48:
                return out
    return out


def _recency(ts, now):
    """新近度：7 天内 1.0，30 天内 0.6，否则 0.2；7–30 天之间按 ts 线性过渡。"""
    try:
        age = max(0.0, float(now) - float(ts or 0))
    except (TypeError, ValueError):
        return 0.2
    if age <= 7 * 86400:
        return 1.0
    if age >= 30 * 86400:
        return 0.2
    f = (age - 7 * 86400) / (23 * 86400)
    return 1.0 - 0.4 * f


def _importance(rec):
    """重要度：src=owner 1.0；kind=preference / promise 0.8；其余 0.3。"""
    if rec.get("src") == "owner":
        return 1.0
    if rec.get("kind") in ("preference", "promise"):
        return 0.8
    return 0.3


def score(records, topic, now=None):
    """相关性打分（纯函数）：每条得分 = 关键词命中数×2 + 新近度 + 重要度；
    一个关键词都没命中 → 0.0。返回与 records 对齐的 float 列表。"""
    now = time.time() if now is None else now
    kws = content_keywords(topic)
    out = []
    for r in records:
        if not kws or not isinstance(r, dict):
            out.append(0.0)
            continue
        hits = len(content_keywords(r.get("text", "")) & kws)
        if hits <= 0:
            out.append(0.0)
            continue
        out.append(hits * 2 + _recency(r.get("ts", 0), now) + _importance(r))
    return out
