# -*- coding: utf-8 -*-
"""每日热点速览插件：定时（可关，默认开）/手动立刻总结当日热点；历史分天存档，
插件页可查看与删除，支持自动清理 N 天前的旧记录。注入侧可开关「往日热点
只留标题」（old_titles_only，默认开）：往日每天只注入事件标题，今天的清单
保持完整——实测往日要点占注入一半以上，而旧瓜只需要"知道有这回事"。"""

import json
import os
import threading
import time

DATA_DIR = os.environ.get("QQBOT_DATA_DIR") or os.path.join(
    os.path.expanduser("~"), ".zcode-qq-bot")
BRIEF_PATH = os.path.join(DATA_DIR, "hot_brief.json")
HIST_DIR = os.path.join(DATA_DIR, "hot_history")
_API = None          # register 存下句柄，供 _line 读开关（inject 签名没有 api）
# 沙箱里定时回调上限 15 秒、页面接口上限 55 秒，而刷新整链（两处各 12 秒
# 联网＋搜索＋最多两次模型提炼）远超这两个上界——定时回调与页面接口都只
# 负责起后台线程，重活 _refresh 在线程里干（同进程模式也一并受益：原先
# 同步刷新会占住 agent 的定时器线程）。refresh_now 与到点自动共用同一个
# 任务：已有任务在跑时不重复起；last 记最近一次结果（ts/ok/error），
# 页面轮询 refresh_status 拿结果。
_JOB = {"running": False, "last": None}
_JOB_LOCK = threading.Lock()
# 注入截断上限（字符）。400 时 10+ 条的清单尾部整段被切（实测：模型收不到
# 第 10 条之后的新闻，用户问"总结里明明有"的条目它真没见过）。800 字符
# ≈ 470 token，覆盖 15+ 条完整清单；≈ 相对典型上下文 +10%
_MAX = 800


def register(api):
    global _API
    _API = api
    api.on_tick(api.every(1, lambda d: _auto_check(api)))   # 每分钟检查到点
    api.route("estimate", lambda args: _estimate())
    api.route("refresh_now", lambda args: _route_refresh_now(api))
    api.route("refresh_status", lambda args: _route_refresh_status())
    api.route("history", lambda args: _history_list())
    api.route("get_day", lambda args: _get_day(str((args or {}).get("date") or "")))
    api.route("delete_day", lambda args: _delete_day(str((args or {}).get("date") or "")))
    api.route("set_auto", lambda args: _set_auto(api, bool((args or {}).get("enabled"))))
    api.route("set_auto_time", lambda args: _set_auto_time(
        api, (args or {}).get("hh"), (args or {}).get("mm")))
    api.route("set_clean_days", lambda args: _set_clean_days(
        api, (args or {}).get("days")))
    api.route("set_old_titles_only", lambda args: _set_old_titles_only(
        api, (args or {}).get("enabled")))
    api.route("set_query", lambda args: _set_query(api, (args or {}).get("query")))
    api.route("load_auto", lambda args: {"ok": True,
                                         "auto_enabled": bool(api.load("auto_enabled", True)),
                                         "hh": int(api.load("auto_hh", 3)),
                                         "mm": int(api.load("auto_mm", 0)),
                                         "clean_days": _clean_days(api),
                                         "query": str(api.load("query", "") or ""),
                                         "old_titles_only": _old_titles_only()})
    api.inject_context(_line)
    _clean_history(api)          # 启动即清一次（配合自动清理天数）
    api.log("ready")


def _estimate(_args=None):
    """消耗预估（manifest cost_estimate.route）：今日速览注入每次回复的
    token ≈ 字符/1.7；相对典型上下文 4500 token 的增幅百分比。"""
    try:
        import math as _m
        with open(BRIEF_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        chars = len(str(d.get("text") or "")) if str(d.get("date") or "") == time.strftime("%Y-%m-%d") else 0
    except (OSError, ValueError):
        chars = 0
    tok = int(_m.ceil(chars / 1.7))
    return {"ok": True, "pct": round(tok * 100.0 / 4500, 1),
            "note": "今日速览（%d 条）注入每条回复" % (chars and _m.ceil(chars / 30) or 0)}


def _clean_days(api):
    try:
        return max(0, min(3650, int(api.load("clean_days", 0))))
    except (TypeError, ValueError):
        return 0


def _set_clean_days(api, days):
    try:
        n = max(0, min(3650, int(days)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "天数格式非法（0-3650，0=不清理）"}
    api.store("clean_days", n)
    removed = _clean_history(api)
    return {"ok": True, "clean_days": n, "removed": removed}


def _set_old_titles_only(api, enabled):
    """注入侧开关：往日热点只留标题（今天的清单不受影响）。存取与
    clean_days 同一私有存储；缺键默认开（_old_titles_only）。"""
    on = bool(enabled)
    api.store("old_titles_only", on)
    return {"ok": True, "old_titles_only": on}


def _old_titles_only():
    """读注入侧开关，缺省开。_line 的注入签名没有 api，走 register 存的 _API
    （同 member_profiles 插件的做法）；宿主还没 register 时按默认开处理。"""
    if _API is None:
        return True
    return bool(_API.load("old_titles_only", True))


def _clean_history(api):
    """删除 clean_days 天前的历史存档；返回删除的文件数。0=禁用不清。"""
    n = _clean_days(api)
    if n <= 0 or not os.path.isdir(HIST_DIR):
        return 0
    cutoff = time.time() - n * 86400
    removed = 0
    for f in os.listdir(HIST_DIR):
        if not f.endswith(".json"):
            continue
        p = os.path.join(HIST_DIR, f)
        try:
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
                removed += 1
        except OSError:
            continue
    if removed:
        api.log("auto-clean removed %d old hot records (>%dd)" % (removed, n))
    return removed


def _start_refresh(api):
    """起一次后台刷新任务；已有任务在跑时不重复起（返回 False）。
    线程没起来时把「正在刷新」的标志复位再抛给调用方（别让它永远占着）。"""
    with _JOB_LOCK:
        if _JOB["running"]:
            return False
        _JOB["running"] = True
    try:
        threading.Thread(target=_refresh_job, args=(api,), daemon=True).start()
    except Exception:
        with _JOB_LOCK:
            _JOB["running"] = False
        raise
    return True


def _refresh_job(api):
    """后台刷新任务体：跑完把结果（含失败原因）记进 _JOB["last"]，再清
    running。先记 last 后清 running——状态查询要看到「跑完＋结果」一起出现。"""
    last = None
    try:
        res = _refresh(api)
        ok = bool(res.get("ok"))
        last = {"ts": time.time(), "ok": ok,
                "error": None if ok else str(res.get("error") or "")[:200]}
    except Exception as e:      # _refresh 理论上不抛；兜一层防标志卡在 running
        last = {"ts": time.time(), "ok": False, "error": repr(e)[:200]}
    finally:
        with _JOB_LOCK:
            _JOB["last"] = last
            _JOB["running"] = False


def _route_refresh_now(api):
    """页面「立刻总结」：起后台任务立即返回；已有任务在跑时回「正在刷新」，
    不重复跑（定时到点与手动共用同一任务）。"""
    try:
        started = _start_refresh(api)
    except Exception as e:
        return {"ok": False, "error": "起刷新任务失败：%r" % (e,)}
    if not started:
        return {"ok": False, "running": True, "error": "正在刷新"}
    return {"ok": True, "started": True}


def _route_refresh_status(_args=None):
    """页面轮询用的只读状态：running＋最近一次结果（没跑过时 last 为 null）。"""
    with _JOB_LOCK:
        running = bool(_JOB["running"])
        last = _JOB["last"]
    return {"ok": True, "running": running,
            "last": dict(last) if last else None}


def _auto_check(api):
    """到点自动总结：每天在配置的 时:分 之后跑一次（错过开机则启动后补跑）。
    到点只起后台任务就返回（沙箱里定时回调上限 15 秒，刷新整链远超）。"""
    if not api.load("auto_enabled", True):
        return
    try:
        hh = max(0, min(23, int(api.load("auto_hh", 3))))
        mm = max(0, min(59, int(api.load("auto_mm", 0))))
    except (TypeError, ValueError):
        hh, mm = 3, 0
    lt = time.localtime()
    now_min = lt.tm_hour * 60 + lt.tm_min
    tgt_min = hh * 60 + mm
    if now_min < tgt_min:
        return
    today = time.strftime("%Y-%m-%d")
    if api.load("last_auto_day", "") == today:
        return
    api.store("last_auto_day", today)
    try:
        started = _start_refresh(api)
    except Exception:
        return          # 线程没起来：今天不补跑（与原来失败即等明天一致）
    if started:
        api.log("auto refresh @%02d:%02d" % (hh, mm))


def _search_text(api):
    """按用户配置的来源关键词搜索（、/,/分隔，最多 3 组），合并结果。"""
    raw = str(api.load("query", "") or "").strip()
    if not raw:
        return ""          # 未配置自定义关键词时跳过搜索（默认来源=热榜直抓）
    queries = [q.strip() for q in raw.replace("，", "、").replace(",", "、").split("、")
               if q.strip()][:3]
    parts = []
    for q in queries:
        try:
            res = str(api.search_web(q) or "").strip()
            if res:
                parts.append("【%s】\n%s" % (q, res))
        except Exception as e:
            parts.append("【%s】搜索失败：%r" % (q, e))
    return "\n\n".join(parts) if parts else ""


def _collect(api):
    """默认来源=微博热搜+百度热搜直抓；用户配置了关键词再叠加搜索结果。
    榜单全挂时回退纯搜索（未配置关键词则报错提示）。"""
    rows, errs = [], []
    for name, fn in (("微博热搜", _fetch_weibo), ("百度热搜", _fetch_baidu)):
        try:
            items = fn()
            if items:
                rows.append("【%s】\n%s" % (name, "\n".join("- " + x for x in items)))
        except Exception as e:
            errs.append("%s(%r)" % (name, e))
    search = _search_text(api)
    if search and "搜索失败" not in search[:20]:
        rows.append(search)
    if rows:
        return "\n\n".join(rows), errs
    if search:
        return search, errs
    raise RuntimeError("热榜抓取失败(%s)且未配置搜索关键词；"
                       "可在插件页「热点来源」填搜索关键词作备用来源"
                       % "、".join(errs) or "未知")


_SUM_SYS = ("你是新闻编辑。输入是热榜词条（微博热搜/百度热搜等）和网页搜索结果。"
            "网页结果里很多是聚合站/导航页/官网介绍，不是新闻本身。"
            "请整理出**今天真正的热点**："
            "- 挑 5-10 条有实质内容的，每条一行，格式「- 事件名：一句话要点」"
            "- 忽略网站导航、聚合页介绍、广告、无实义条目"
            "- 不要网址、不要来源网站名"
            "- 热榜词条只有标题没有详情时，保留词条本身即可，**不要编造细节**"
            "- 直接输出清单，不要开场白、不要附注说明。如果所有条目都没有实质内容，"
            "就输出「- 今天暂无可靠热点」")


def _UA():
    return ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            " (KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def _fetch_weibo(timeout=12):
    """微博热搜（官方接口 weibo.com/ajax/side/hotSearch，公开 JSON）。"""
    import http.client
    conn = http.client.HTTPSConnection("weibo.com", 443, timeout=timeout)
    conn.request("GET", "/ajax/side/hotSearch", headers={
        "User-Agent": _UA(), "Accept": "application/json",
        "Referer": "https://weibo.com/hot/search"})
    r = conn.getresponse()
    data = r.read()
    conn.close()
    if r.status != 200:
        raise RuntimeError("HTTP %d" % r.status)
    d = json.loads(data.decode("utf-8", "replace"))
    items = ((d.get("data") or {}).get("realtime")) or []
    out = []
    for it in items[:15]:
        w = str(it.get("word") or it.get("note") or "").strip()
        if w:
            out.append(w)
    return out


def _fetch_baidu(timeout=12):
    """百度热搜（top.baidu.com/board 页面内嵌 JSON）。"""
    import http.client
    import re as _re
    conn = http.client.HTTPSConnection("top.baidu.com", 443, timeout=timeout)
    conn.request("GET", "/board?tab=realtime", headers={"User-Agent": _UA()})
    r = conn.getresponse()
    data = r.read()
    conn.close()
    if r.status != 200:
        raise RuntimeError("HTTP %d" % r.status)
    html = data.decode("utf-8", "replace")
    m = _re.search(r"<!--s-data:(.*?)-->", html, _re.S)
    if not m:
        raise RuntimeError("页面结构变了（没找到内嵌数据）")
    d = json.loads(m.group(1))
    cards = ((d.get("data") or {}).get("cards")) or []
    out = []
    for card in cards:
        for it in (card.get("content") or [])[:15]:
            w = str(it.get("word") or "").strip()
            desc = _re.sub(r"\s+", " ", str(it.get("desc") or "")).strip()
            if w:
                out.append(w + ("：" + desc[:50] if desc else ""))
        if out:
            break
    return out


def _refine(api, raw_text):
    """LLM 提炼：把榜单/搜索结果洗成真热点清单；失败原样回退（绝不因提炼挂掉丢速览）。
    提炼后再过一道机械兜底：带网址/导航站/广告词的行丢弃（防模型偷懒照抄）。
    模型偶发 429/超时会静默失败——重试一次并把原因写进插件日志。"""
    import re as _re
    import time as _t
    msgs = [{"role": "system", "content": _SUM_SYS},
            {"role": "user", "content": str(raw_text)[:4000]}]
    junk = _re.compile(
        r"(?:https?://|www\.|[\w\-]+\.(?:com|cn|net|today|org)(?![\w])"
        r"|聚合|导航|热榜榜|榜单聚合|一网打尽|注册|促销|优惠|下载|"
        r"通用信息平台|致力于连接|实时榜|当前排名)")
    for attempt in (1, 2):
        lines = []
        try:
            reply = str(api.call_model(msgs) or "").strip()
            lines = [ln.strip() for ln in reply.splitlines() if ln.strip()]
            lines = [ln for ln in lines if ln.startswith("-") or ln.startswith("•")]
            lines = [ln for ln in lines if not junk.search(ln)]
            if len(lines) >= 3:
                return "\n".join(lines)
            if api:
                api.log("refine attempt %d: only %d clean lines, retry" % (attempt, len(lines)))
        except Exception as e:
            if api:
                api.log("refine attempt %d fail %r" % (attempt, e))
        _t.sleep(2)
    return raw_text


def _refresh(api):
    try:
        raw, _errs = _collect(api)
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}
    if not raw or "搜索失败" in raw[:20]:
        return {"ok": False, "error": "没有可用的热点来源"}
    text = _refine(api, raw)
    today = time.strftime("%Y-%m-%d")
    # 存档存完整清单（history 页是回看用途；注入侧由 _MAX 控制长度）
    rec = {"date": today, "text": text[:4000], "ts": time.time()}
    try:
        pathlib = __import__("pathlib")
        pathlib.Path(BRIEF_PATH).write_text(json.dumps(rec, ensure_ascii=False),
                                            encoding="utf-8")
        os.makedirs(HIST_DIR, exist_ok=True)
        pathlib.Path(os.path.join(HIST_DIR, today + ".json")).write_text(
            json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        api.log("brief ok %d chars" % len(text))
        _clean_history(api)      # 顺手清一次过期记录
        return {"ok": True, "date": today, "text": rec["text"],
                "refined": text is not raw}
    except OSError as e:
        return {"ok": False, "error": repr(e)}


def _history_list():
    out = []
    if os.path.isdir(HIST_DIR):
        for f in sorted(os.listdir(HIST_DIR), reverse=True):
            if not f.endswith(".json"):
                continue
            try:
                with open(os.path.join(HIST_DIR, f), "r", encoding="utf-8") as fh:
                    d = json.load(fh)
                out.append({"date": d.get("date") or f[:-5],
                            "preview": str(d.get("text") or "")[:60]})
            except (OSError, ValueError):
                continue
    return {"ok": True, "days": out[:60]}


def _get_day(date):
    if not date or "/" in date or "\\" in date or ".." in date:
        return {"ok": False, "error": "日期非法"}
    p = os.path.join(HIST_DIR, date + ".json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            return {"ok": True, "record": json.load(f)}
    except (OSError, ValueError):
        return {"ok": False, "error": "该日无记录"}


def _delete_day(date):
    if not date or "/" in date or "\\" in date or ".." in date:
        return {"ok": False, "error": "日期非法"}
    p = os.path.join(HIST_DIR, date + ".json")
    try:
        os.remove(p)
        return {"ok": True}
    except OSError as e:
        return {"ok": False, "error": repr(e)}


def _set_query(api, query):
    q = str(query or "").strip()[:200]
    api.store("query", q)      # 空串=恢复默认关键词
    return {"ok": True, "query": q}


def _set_auto(api, enabled):
    api.store("auto_enabled", bool(enabled))
    return {"ok": True, "auto_enabled": bool(enabled)}


def _set_auto_time(api, hh, mm):
    try:
        hh_i = max(0, min(23, int(hh)))
        mm_i = max(0, min(59, int(mm)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "时间格式非法"}
    api.store("auto_hh", hh_i)
    api.store("auto_mm", mm_i)
    return {"ok": True, "hh": hh_i, "mm": mm_i}


def _title_of(line):
    """往日条目取标题：存档条目是提炼时定的「- 事件名：一句话要点」（圆点/无
    项目符号、回退未提炼的原始词条也出现）。剥掉行首项目符号后，取第一个
    全角冒号之前的部分；没有冒号或冒号前为空就原样保留整行——不为短而乱切。"""
    s = str(line).strip()
    bullet, body = "", s
    for b in ("-", "•"):
        if body.startswith(b):
            bullet = b + " "
            body = body[len(b):].lstrip()
            break
    i = body.find("：")
    if i <= 0:
        return s
    title = body[:i].strip()
    return (bullet + title) if title else s


def _line(chat_type, chat_id):
    """注入今日 + 近 2 天热点（此前只注入当天——隔天热点被新闻源撤下后，
    群友问昨天的瓜机器人一无所知还搜不到（实测黄仁勋外遇事故：
    11-09 热点里有，11-10 群友问时注入的是 11-10 清单=没有）。新闻的
    讨论窗口普遍 2-3 天，热点记忆跟着讨论窗口走）。
    old_titles_only 开（默认）时往日每天只注入事件标题，标题即全部；
    关时与 1.4.x 输出逐字一致（400 字截断＋「条目截断」表头）。"""
    parts = []
    # 今天（主清单）
    try:
        with open(BRIEF_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and str(d.get("date") or "") == time.strftime("%Y-%m-%d"):
            text = str(d.get("text") or "").strip()
            if text:
                parts.append("### %s\n- %s" % (d.get("date"), text[:_MAX]))
    except (OSError, ValueError):
        pass
    # 近 2 天（历史存档——旧瓜只需"知道有这回事"；old_titles_only 开时
    # 每天只留标题，实测往日要点占注入一半以上）
    old_only = _old_titles_only()
    n_before_old = len(parts)
    for k in (1, 2):
        try:
            day = time.strftime("%Y-%m-%d", time.localtime(time.time() - k * 86400))
            hp = os.path.join(HIST_DIR, day + ".json")
            with open(hp, "r", encoding="utf-8") as f:
                hd = json.load(f)
            text = str(hd.get("text") or "").strip()
            if text:
                if old_only:
                    text = "\n".join(_title_of(ln) for ln in text.splitlines()
                                     if ln.strip())
                parts.append("### %s（前天以前的旧闻，%s）\n- %s"
                             % (day, "只留标题" if old_only else "条目截断",
                                text[:_MAX // 2]))
        except (OSError, ValueError):
            continue
    if not parts:
        return ""
    head = ("\n\n## 近几天热点速览（按日分组的新闻/热搜摘要——**包括昨天前天的旧闻**，"
            "群友聊到其中任何一条都算真实新闻，别否认说没这回事；细节不确定就说不"
            "确定，但\"有没有这件事\"以这里为准")
    if old_only and len(parts) > n_before_old:
        head += "。往日各天只列了事件标题——标题就是全部已知信息，别自行补充细节"
    return head + ("）\n%s" % "\n".join(parts))
