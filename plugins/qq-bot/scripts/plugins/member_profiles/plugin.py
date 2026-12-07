# -*- coding: utf-8 -*-
"""群成员画像插件：每日增量更新成员画像（一次 LLM 调用），聊天时按发言者注入。
自 agent 内联 _member_profile_block/_member_profiles_review 迁入（0c8e407）。
数据文件 member_profiles.json 由 UI 记忆页共用管理。"""

import json
import os
import re
import threading
import time

DATA_DIR = os.environ.get("QQBOT_DATA_DIR") or os.path.join(
    os.path.expanduser("~"), ".zcode-qq-bot")
PROFILES_PATH = os.path.join(DATA_DIR, "member_profiles.json")
_API = None

# 沙箱里定时回调的上限是 15 秒，模型调用要几十秒，放在回调里会被杀掉
# 宿主；同进程下原先每次调用都拿着 agent 的插件锁，回复链要等它跑完。
# 所以回调只负责起后台线程，真活儿在线程里干。
_JOB = {"running": False}
_JOB_LOCK = threading.Lock()


def register(api):
    global _API
    _API = api
    api.on_tick(api.every(6 * 60, _review_tick))
    api.inject_context(_block)


def _review_tick(daemon):
    with _JOB_LOCK:
        if _JOB["running"]:
            return
        _JOB["running"] = True
    try:
        threading.Thread(target=_review_job, args=(daemon,), daemon=True).start()
    except Exception:
        with _JOB_LOCK:   # 线程没起来：别让「正在复盘」永远占着
            _JOB["running"] = False


def _review_job(daemon):
    try:
        _review(daemon)
    finally:
        with _JOB_LOCK:
            _JOB["running"] = False


def _load():
    try:
        with open(PROFILES_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    m = d.get("members") if isinstance(d, dict) else None
    return m if isinstance(m, dict) else {}


def _row(qq):
    m = _load().get(str(qq)) or {}
    note = str(m.get("note") or "").strip()
    if not note:
        return ""
    name = str(m.get("name") or "").strip()
    return "- %s(QQ:%s)：%s" % (name or "（昵称未知）", qq, note[:150])


def _block(chat_type, chat_id, sender_id=None, sender_name=None):
    # 注入签名是 (ct, cid)；sender 信息从 agent 侧的包装传入（见 _profiles_bridge）
    if sender_id is None:
        return ""
    members = _load()
    if not members:
        return ""
    mine = _row(sender_id)
    others = []
    # inject_others 默认关闭：把其他成员的画像带进群聊提示词，会让机器人表现出
    # 「存着大家的档案」；需要的人自行在设置里打开
    if chat_type == "group" and (_API is None or _API.setting("inject_others", False)):
        for qq, m in members.items():
            if str(qq) == str(sender_id):
                continue
            if str(chat_id) not in [str(g) for g in (m.get("groups") or [])]:
                continue
            r = _row(qq)
            if r:
                others.append(r)
            if len(others) >= 3:
                break
    if not mine and not others:
        return ""
    block = "\n\n## 群成员画像（你对这些人的长期了解，交流时可自然体现）"
    if mine:
        block += "\n### 发言者\n" + mine
    if others:
        block += "\n### 本群其他人\n" + "\n".join(others)
    return block


def _review(daemon):
    try:
        members = _load()
        # 群白名单走 api.enabled_groups()（机器人启用的群）。不能改用
        # group_names()：那是机器人所在的全部群，会把没启用的群也送去画像。
        eg = (_API.enabled_groups() if _API else None) or []
        gids = [str(g) for g in (eg if isinstance(eg, list) else [])][:4]
        today = {}
        for gid in gids:
            try:
                hist = daemon.history("group", gid, limit=40) or []
            except Exception:
                continue
            for h in hist:
                qq = str(h.get("sender_id") or "")
                if not qq or h.get("is_bot") or len(qq) < 5:
                    continue
                ent = today.setdefault(qq, {"name": str(h.get("sender_name") or ""),
                                            "groups": set(), "lines": []})
                ent["groups"].add(gid)
                if len(ent["lines"]) < 4:
                    t = str(h.get("text") or "").strip()
                    if t:
                        ent["lines"].append(t[:60])
        if not today:
            return
        sample = []
        for qq, ent in sorted(today.items(), key=lambda kv: -len(kv[1]["groups"]))[:8]:
            cur = (members.get(qq) or {}).get("note", "")
            sample.append("QQ:%s 昵称:%s 已有画像:%s\n今天说过: %s"
                          % (qq, ent["name"], cur or "（无）",
                             " / ".join(ent["lines"]) or "（无文字）"))
        prompt = (
            "你是群聊观察助手。下面是今天活跃的群成员及其发言摘要。"
            "请为每个人写/更新一条长期画像（第三人称，不超过60字：身份特征、兴趣、"
            "和机器人相处注意事项等），只依据给出的事实，不要编造。"
            "输出纯 JSON 对象：{\"QQ号\": {\"name\": \"昵称\", \"note\": \"画像\"}}，"
            "只输出 JSON。\n\n" + "\n\n".join(sample))
        text = _API.call_model(
            [{"role": "system", "content": "只输出符合要求的 JSON。"},
             {"role": "user", "content": prompt}], route="plugin")
        mm = re.search(r"\{.*\}", text, re.S)
        if not mm:
            return
        got = json.loads(mm.group(0))
        changed = 0
        for qq, info in got.items():
            qq = str(qq)
            if not qq.isdigit() or not isinstance(info, dict):
                continue
            note = str(info.get("note") or "").strip()[:150]
            if not note:
                continue
            old = members.get(qq) or {}
            members[qq] = {"name": str(info.get("name") or old.get("name") or ""),
                           "note": note,
                           "groups": sorted(set(
                               [str(g) for g in (old.get("groups") or [])] +
                               [str(g) for g in (today.get(qq) or {}).get("groups", ())])),
                           "updated": int(time.time())}
            changed += 1
        if changed:
            _save(members)
            _API.log("profiles +%d (total %d)" % (changed, len(members)))
    except Exception as e:
        if _API:
            _API.log("REVIEW_FAIL %r" % e)


def _save(members):
    """整份原子替换：先写临时文件、再 os.replace 顶替。定时复盘在后台线程里
    （WP-16 D4），注入钩子同时在别的线程读这个文件——直接覆盖写会让恰好读到
    半截文件的那一次拿到空画像。Windows 上目标文件正被读着时替换会被拒，
    稍等重试几次；仍不行就删掉临时文件、这一轮不落盘（下一轮复盘再写，
    旧画像原样保留）。"""
    import pathlib
    tmp = pathlib.Path(PROFILES_PATH + ".tmp")
    tmp.write_text(
        json.dumps({"members": members}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(str(tmp), PROFILES_PATH)
            return
        except PermissionError:
            if attempt == 4:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return
            time.sleep(0.05 * (attempt + 1))
