# -*- coding: utf-8 -*-
"""从上下文注入日志筛选「主人消息」聊天题库（set_owner_chat.jsonl）。

用法：
  python eval/eval_build_owner.py [--out set_owner_chat.jsonl] [--target 40]
                                  [--dedupe-set set_short.jsonl]

口径说明：
  1. 只收主人发的消息（sender_id == app_config.json 的 owner_qq，从数据目录
     只读读取，不写死、不打印）、满足 eval_build.usable、且同会话 2 分钟内有
     机器人回文字。
  2. 「机器人回了文字」的判定沿用上一轮盘点口径（同会话所有 ctx 的 history
     里出现 is_bot 且含实质文字的回复，时间戳落在 [floor(ts/60)*60, +120s]；
     v2 仅采用 delta <= 3600s 的高精度行用于跨记录匹配）。注意：这是保守下界
     ——若某条主人消息之后同会话短期内没有新的 ctx 注入记录，机器人即使回了
     文字也不会出现在后续 history 中，会被漏判。
  3. 隐私粗筛：检查 msg.text、msg.reply_text 与 history 每条 text，含疑似
     手机号、身份证号、邮箱、URL 的条目剔除，报告剔除条数与类型分布。
  4. 与既有题库（默认 set_short.jsonl）中的主人消息按 (chat_id, msg.text)
     去重，报告重叠条数。
  5. 题库输出到 ~/.zcode-qq-bot/eval/set_owner_chat.jsonl（不进仓库）；
     标准输出只打印条数与分布，绝不打印聊天原文、QQ 号或群名。
"""
import argparse
import collections
import glob
import json
import os
import pathlib
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import eval_build as EB  # noqa: E402
import eval_common as EC  # noqa: E402

PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
IDCARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL_RE = re.compile(r"https?://\S+|www\.[A-Za-z0-9.-]+\.[A-Za-z]{2,}", re.I)

PII_RULES = (
    ("phone", PHONE_RE),
    ("idcard", IDCARD_RE),
    ("email", EMAIL_RE),
    ("url", URL_RE),
)


def pii_hits(scen):
    """检查场景的 msg.text / reply_text 与 history 文本是否命中疑似敏感信息。
    返回命中的类别名集合（不返回命中原文）。"""
    texts = [
        str((scen.get("msg") or {}).get("text") or ""),
        str((scen.get("msg") or {}).get("reply_text") or ""),
    ]
    for h in scen.get("history") or []:
        texts.append(str(h.get("text") or ""))
    hits = set()
    for txt in texts:
        if not txt:
            continue
        for kind, pat in PII_RULES:
            if pat.search(txt):
                hits.add(kind)
    return hits


def _load_existing_owner_keys(set_path, owner_qq):
    """读取既有题库（如 set_short.jsonl）里主人消息的 (chat_id, msg.text) 集合。"""
    p = pathlib.Path(set_path)
    if not p.is_file():
        return set()
    keys = set()
    for s in EC.load_jsonl(p):
        m = s.get("msg") or {}
        if str(m.get("sender_id") or "") == owner_qq:
            keys.add((str(s.get("chat_id") or ""), str(m.get("text") or "")))
    return keys


def build_owner_dataset(ctx_dir, owner_qq, target=40, dedupe_set_path=None):
    """扫描 ctx_*.jsonl，筛选并按会话轮转取样主人聊天场景。
    返回 (chosen_rows, stats_dict)。"""
    files = sorted(glob.glob(str(pathlib.Path(ctx_dir) / "ctx_*.jsonl")))
    if not files:
        raise SystemExit("找不到上下文日志：%s" % ctx_dir)

    bot_text_ts_by_chat = collections.defaultdict(list)
    owner_usable = []
    total_recs = 0
    parsed_ok = 0
    parse_fail = 0

    for fp in files:
        day = pathlib.Path(fp).name[4:12]
        with open(fp, encoding="utf-8", errors="replace") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                total_recs += 1
                roles = rec.get("roles") or []
                u_content = str(roles[1].get("content") or "") if len(roles) >= 2 else ""
                is_v1 = bool(EB.HIST_RE.search(u_content))
                s = EB.parse_record(rec, owner_qq=owner_qq)
                if not s:
                    parse_fail += 1
                    continue
                parsed_ok += 1
                chat = "%s/%s" % (s["chat_type"], s["chat_id"])
                base_ts = int(s["rec_ts"])
                # 记录同会话 history 中机器人文字回复时间戳（v2 仅取 1 小时内高精度行）
                for h in s["history"]:
                    if h.get("is_bot") and EB.is_text_msg(h.get("text")):
                        if is_v1 or (base_ts - int(h["ts"])) <= 3600:
                            bot_text_ts_by_chat[chat].append(int(h["ts"]))

                if (str(s["msg"].get("sender_id") or "") == owner_qq
                        and EB.usable(s)):
                    s["_day"] = day
                    s["_chat_key"] = chat
                    owner_usable.append(s)

    bot_ts_sorted = {
        c: sorted(set((t // 60) * 60 for t in ts_list))
        for c, ts_list in bot_text_ts_by_chat.items()
    }

    def bot_replied_2m(chat, ts_sec):
        """检查同会话在 [floor(ts/60)*60, +120s] 是否有机器人文字回复（保守下界）。"""
        lo = (int(ts_sec) // 60) * 60
        hi = lo + 120
        for bts in bot_ts_sorted.get(chat, ()):
            if lo <= bts <= hi:
                return True
            if bts > hi:
                break
        return False

    # 1) 过滤「同会话 2 分钟内机器人回了文字」并按 dedupe_key 去重（按时间顺序）
    replied_dedup = []
    seen_dk = set()
    for s in sorted(owner_usable, key=lambda x: x["rec_ts"]):
        if not bot_replied_2m(s["_chat_key"], s["rec_ts"]):
            continue
        dk = EB.dedupe_key(s)
        if dk in seen_dk:
            continue
        seen_dk.add(dk)
        replied_dedup.append(s)

    # 2) 与既有题库（set_short.jsonl）的主人消息按 (chat_id, msg.text) 去重
    existing_keys = (_load_existing_owner_keys(dedupe_set_path, owner_qq)
                     if dedupe_set_path else set())
    overlap_count = 0
    non_overlap = []
    for s in replied_dedup:
        k = (str(s["chat_id"]), str(s["msg"]["text"]))
        if k in existing_keys:
            overlap_count += 1
            continue
        non_overlap.append(s)

    # 3) 隐私粗筛：剔除含疑似手机号 / 身份证号 / 邮箱 / URL 的条目
    pii_removed = 0
    pii_by_kind = collections.Counter()
    clean_pool = []
    for s in non_overlap:
        hits = pii_hits(s)
        if hits:
            pii_removed += 1
            for kind in hits:
                pii_by_kind[kind] += 1
            continue
        clean_pool.append(s)

    # 4) 按会话轮转取样（target 条，不足则全收）
    picked = EB.pick(clean_pool, target, EB.dedupe_key)

    # 5) 规范化为与 set_short.jsonl 完全一致的 10 键格式
    day_counter = collections.Counter()
    chosen = []
    for i, s in enumerate(picked, 1):
        day_counter[s.get("_day") or "unknown"] += 1
        row = {
            "id": "oc%03d" % i,
            "source": s["source"],
            "chat_type": s["chat_type"],
            "chat_id": s["chat_id"],
            "chat_name": s["chat_name"],
            "trigger": s["trigger"],
            "msg": dict(s["msg"]),
            "history": [
                {
                    "ts": h["ts"],
                    "sender_id": h["sender_id"],
                    "sender_name": h["sender_name"],
                    "text": h["text"],
                    "is_bot": bool(h["is_bot"]),
                }
                for h in s["history"]
            ],
            "persona_hint": s.get("persona_hint") or "",
            "expect": {
                "speak": ("yes" if s["trigger"] in ("at", "reply_to_bot")
                          else "maybe")
            },
        }
        chosen.append(row)

    stats = {
        "files": len(files),
        "first_day": pathlib.Path(files[0]).name[4:12],
        "last_day": pathlib.Path(files[-1]).name[4:12],
        "total_recs": total_recs,
        "parsed_ok": parsed_ok,
        "parse_fail": parse_fail,
        "owner_usable_raw": len(owner_usable),
        "replied_dedup": len(replied_dedup),
        "overlap_with_existing": overlap_count,
        "existing_owner_keys": len(existing_keys),
        "pii_removed": pii_removed,
        "pii_by_kind": dict(pii_by_kind),
        "clean_pool": len(clean_pool),
        "final_count": len(chosen),
        "by_trigger": dict(collections.Counter(r["trigger"] for r in chosen)),
        "by_chat_type": dict(collections.Counter(r["chat_type"] for r in chosen)),
        "by_day": dict(sorted(day_counter.items())),
        "distinct_chats": len({(r["chat_type"], r["chat_id"]) for r in chosen}),
        "hist_lens": [len(r["history"]) for r in chosen],
    }
    return chosen, stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="set_owner_chat.jsonl")
    ap.add_argument("--target", type=int, default=40)
    ap.add_argument("--dedupe-set", default="set_short.jsonl",
                    help="去重参照题库名（相对 ~/.zcode-qq-bot/eval/；空串则不去重）")
    ap.add_argument("--ctx-dir", default="",
                    help="上下文日志目录（默认 ~/.zcode-qq-bot/logs/context）")
    a = ap.parse_args()

    owner_qq = EB.load_owner_qq()
    if not owner_qq:
        raise SystemExit("未能从 app_config.json 读取 owner_qq")

    ctx_dir = (pathlib.Path(a.ctx_dir) if a.ctx_dir
               else pathlib.Path.home() / ".zcode-qq-bot" / "logs" / "context")
    dedupe_path = (EC.EVAL_DIR / a.dedupe_set) if a.dedupe_set else None

    chosen, st = build_owner_dataset(
        ctx_dir=ctx_dir,
        owner_qq=owner_qq,
        target=a.target,
        dedupe_set_path=dedupe_path,
    )
    out = EC.dump_jsonl(EC.EVAL_DIR / a.out, chosen)

    # 二次核查：最终落盘题库零隐私命中、零重叠
    final_pii = sum(1 for r in chosen if pii_hits(r))
    print("扫描文件：%d 个（%s .. %s），总记录 %d 条，解析成功 %d，失败 %d" % (
        st["files"], st["first_day"], st["last_day"],
        st["total_recs"], st["parsed_ok"], st["parse_fail"]))
    print("主人 usable 记录（原）：%d 条 | 2 分钟内回文字且去重：%d 条（保守下界）" % (
        st["owner_usable_raw"], st["replied_dedup"]))
    print("与 %s 主人消息（%d 条）按 (chat_id, msg.text) 重叠：%d 条（已剔除）" % (
        a.dedupe_set or "无", st["existing_owner_keys"], st["overlap_with_existing"]))
    print("隐私粗筛剔除：%d 条（分类：%s） | 清洗后可用池：%d 条" % (
        st["pii_removed"], st["pii_by_kind"], st["clean_pool"]))
    print("最终输出：%s（%d 条，覆盖 %d 个会话，二次隐私核查命中=%d）" % (
        out, st["final_count"], st["distinct_chats"], final_pii))
    print("触发类型分布：%s" % st["by_trigger"])
    print("会话类型分布：%s" % st["by_chat_type"])
    print("日期分布：%s" % st["by_day"])
    if st["hist_lens"]:
        hl = sorted(st["hist_lens"])
        print("历史行数：最少 %d，中位 %d，最多 %d" % (hl[0], hl[len(hl) // 2], hl[-1]))


if __name__ == "__main__":
    main()
