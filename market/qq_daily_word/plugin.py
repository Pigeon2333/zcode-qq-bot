# -*- coding: utf-8 -*-
"""每日一句：hitokoto.cn 免费接口，每 2 小时取一句存数据文件，当天注入。"""
import json, os, threading, time, http.client, pathlib

DATA_DIR = os.environ.get("QQBOT_DATA_DIR") or os.path.join(
    os.path.expanduser("~"), ".zcode-qq-bot")
PATH = os.path.join(DATA_DIR, "daily_word.json")

# 沙箱里定时回调的上限是 15 秒，联网（最长 10 秒）放在回调里占了宿主的调度
# 线程，网络不好时会把同一个宿主里其余插件的消息链调用也拖到超时——回调只
# 负责起后台线程，真活儿在线程里干。取句失败不重试：两小时后的下一拍再试
# （与原来的行为一致）。
_JOB = {"running": False}
_JOB_LOCK = threading.Lock()


def register(api):
    api.on_tick(api.every(120, lambda d: _fetch_tick(api)))
    api.inject_context(_line)


def _fetch_tick(api):
    with _JOB_LOCK:
        if _JOB["running"]:
            return
        _JOB["running"] = True
    try:
        threading.Thread(target=_fetch_job, args=(api,), daemon=True).start()
    except Exception:
        with _JOB_LOCK:   # 线程没起来：别让「正在取」永远占着
            _JOB["running"] = False


def _fetch_job(api):
    try:
        _fetch(api)
    finally:
        with _JOB_LOCK:
            _JOB["running"] = False


def _fetch(api):
    try:
        c = http.client.HTTPSConnection("v1.hitokoto.cn", timeout=10)
        c.request("GET", "/?c=i&encode=json")
        d = json.loads(c.getresponse().read().decode("utf-8", "replace"))
        c.close()
        text = (str(d.get("hitokoto") or "").strip() + "——" + str(d.get("from") or "")).strip("-—")
        if text:
            pathlib.Path(PATH).write_text(json.dumps(
                {"date": time.strftime("%Y-%m-%d"), "text": text[:120]},
                ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        api.log("FETCH_FAIL %r" % e)


def _line(ct, cid):
    try:
        with open(PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        if d.get("date") == time.strftime("%Y-%m-%d") and d.get("text"):
            return ("\n\n## 今日一句（今天看到的话；聊天中偶尔可自然引用一句类似气质的话，"
                    "不必提及来源）\n- " + str(d["text"]))
    except Exception:
        pass
    return ""
