#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""冒烟：沙盒试聊页面与端点（WP-35 B 段）。

被测：qq_admin_ui.py 的 /api/sandbox/* 五个端点（POST、X-UI-Token 鉴权）、
页面脚本（assets/ui-page.js：导航项、vSandbox 视图、状态页三步引导卡）、
sandbox_state.json 的读写、退出路径与管理台启动流程的沙盒挂接（静态）。

做法：进程内 ui_call 直调 UiHandler（照 _smoke_uisec 的写法，不起服务、
不占端口）；沙盒栈（SANDBOX.start/stop/send/history/status/shutdown）全部
打桩成记录调用的假对象；sandbox_state.json 与假「生产数据目录」都在一次性
临时目录（qqbot_sbpage_iso_ 前缀）里。页面断言走 BOT_REPORTS/_ui_page.py
（WP-36 起：页面脚本在 assets/ui-page.js，取源码一律经 ui_source/page_js）。
不带令牌的调用一律 401（用真 _authed，不打桩鉴权）。

用法：
  python BOT_REPORTS/_smoke_sandbox_page.py [--base <scripts 导出目录>]
                                           [--mutate 标签]
  --base 给了就从那个目录取源码与被测模块（变异用）；缺省＝仓库当前版。
  --mutate 只是打进 INFO 行做标记（变异本身由仓库外的跑器对一次性副本应用）。
"""
import argparse
import io
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import threading
import time

ap = argparse.ArgumentParser()
ap.add_argument("--base", default="",
                help="被测 scripts 导出目录；缺省＝本仓库当前版")
ap.add_argument("--mutate", default="",
                help="变异标签，仅打进 INFO 行做标记")
args = ap.parse_args()

SCRIPTS_DIR = os.path.abspath(args.base) if args.base else os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "plugins", "qq-bot", "scripts")
MUT = (args.mutate or "").strip()

sys.dont_write_bytecode = True
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

TMP = tempfile.mkdtemp(prefix="qqbot_sbpage_iso_")
os.environ["QQBOT_DATA_DIR"] = TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

sys.path.insert(0, SCRIPTS_DIR)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import qq_admin_ui as U  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_sandbox as SB  # noqa: E402  沙盒栈本体（打桩它的单例）
import _ui_page  # noqa: E402  WP-36 测试帮手

RESULTS = []


def check(cid, desc, ok, detail=""):
    RESULTS.append((cid, bool(ok)))
    print("%s %s %s%s" % ("PASS" if ok else "FAIL", cid, desc,
                          ("| " + str(detail)) if (detail and not ok) else ""),
          flush=True)
    return bool(ok)


def info(msg):
    print("INFO %s" % msg, flush=True)


# ---------------------------------------------------------------------------
# 硬性前置：数据目录必须已隔离（不满足就整体熔断，一条用例都不跑）
# ---------------------------------------------------------------------------

_data_real = os.path.realpath(U.C.DATA_DIR).lower()
if not (_data_real == os.path.realpath(TMP).lower()
        and "qq-bot-local" not in _data_real
        and "qqbot_sbpage_iso_" in _data_real):
    print("FAIL HEAD qq_common.DATA_DIR 没被隔离到临时目录: %s" % _data_real,
          flush=True)
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(1)

SANDBOX_ROUTES = ("/api/sandbox/status", "/api/sandbox/start",
                  "/api/sandbox/send", "/api/sandbox/history",
                  "/api/sandbox/stop")
STATE_PATH = os.path.join(U.C.DATA_DIR, "sandbox_state.json")
VENDOR_RE = re.compile(r"(智谱|DeepSeek|deepseek|OpenAI|openai|Anthropic|"
                       r"anthropic|Grok|grok|Gemini|gemini|Kimi|kimi|硅基|"
                       r"bigmodel|GPT)")


# ---------------------------------------------------------------------------
# 打桩：沙盒栈单例的全部入口（记录调用；start 可阻塞、stop 可放慢）
# ---------------------------------------------------------------------------

CALLS = {"send": [], "history": [], "start": [], "stop": [], "shutdown": []}
SEND_RESULT = {"ok": True}
HIST_RESULT = {"events": [], "seq": 0}
STATUS_RESULT = {"state": "stopped", "error": None}
START_BLOCK = threading.Event()
START_RESULT = {"state": "running", "error": None}   # start 桩的返回（失败用例会改成 error）
START_RAISE = {"on": False}                          # True＝start 桩直接抛异常
STOP_CFG = {"slow": 0.0}

_ORIG = {n: getattr(SB.SANDBOX, n) for n in
         ("status", "start", "send", "history", "stop", "shutdown")}


def install_stubs():
    def f_status():
        return dict(STATUS_RESULT)

    def f_send(text):
        CALLS["send"].append(text)
        return dict(SEND_RESULT)

    def f_history(since=0):
        CALLS["history"].append(since)
        return json.loads(json.dumps(HIST_RESULT))

    def f_start():
        CALLS["start"].append(time.time())
        START_BLOCK.wait(8)
        if START_RAISE["on"]:
            raise RuntimeError("smoke: start 桩按用例要求抛异常")
        return dict(START_RESULT)

    def f_stop():
        CALLS["stop"].append(time.time())
        if STOP_CFG["slow"]:
            time.sleep(STOP_CFG["slow"])
        return {"state": "stopped", "error": None}

    def f_shutdown():
        CALLS["shutdown"].append(time.time())

    SB.SANDBOX.status = f_status
    SB.SANDBOX.start = f_start
    SB.SANDBOX.send = f_send
    SB.SANDBOX.history = f_history
    SB.SANDBOX.stop = f_stop
    SB.SANDBOX.shutdown = f_shutdown


def reset_calls():
    for v in CALLS.values():
        del v[:]


def reset_single():
    SB.SANDBOX._state = "stopped"
    SB.SANDBOX._error = None
    SB.SANDBOX._dir = ""
    SB.SANDBOX._procs = []
    SB.SANDBOX._job = None


def ui_call(method, path, body=None, headers=None, authed=True):
    """进程内直调 UiHandler；鉴权用真 _authed（默认带正确令牌头）。"""
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    data = json.dumps(body).encode("utf-8") if body is not None else b""
    hh = {"Content-Length": str(len(data))}
    if authed:
        hh["X-UI-Token"] = U.ui_token()
    if headers:
        hh.update(headers)   # 自定义头最后写：要测错令牌时能盖掉默认令牌
    h.headers = hh
    h.rfile = io.BytesIO(data)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    getattr(h, method)()
    return replies


def del_state_file():
    try:
        os.remove(STATE_PATH)
    except OSError:
        pass


def wait_for(fn, timeout=6.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.1)
    return False


install_stubs()

# ===========================================================================
# P 组：端点行为（SANDBOX 已打桩）
# ===========================================================================


def case_p_status():
    cid, desc = "P1", "POST /api/sandbox/status：形状恰四键、初值干净（无 tried 文件）"
    del_state_file()
    r = ui_call("do_POST", SANDBOX_ROUTES[0], {})
    ok = len(r) == 1 and r[0][0] == 200
    b = r[0][1] if r else {}
    ok &= isinstance(b, dict) and set(b.keys()) == {"ok", "state", "error", "tried"}
    ok &= b.get("ok") is True and b.get("state") == "stopped" \
        and b.get("error") is None and b.get("tried") is False
    check(cid, desc, ok, repr(r))


def case_p_get_not_found():
    cid, desc = "P2", "GET /api/sandbox/* 一律不回 200（端点全在 POST 侧）"
    ok = True
    for p in SANDBOX_ROUTES:
        r = ui_call("do_GET", p)
        ok &= (not r or r[0][0] != 200)
    check(cid, desc, ok, [(p, r[0][0] if r else None)
                          for p, r in ((p, ui_call("do_GET", p))
                                       for p in SANDBOX_ROUTES)])


def case_p_send():
    cid, desc = "P3", "send：去首尾空白后才进栈；空白不发、回固定文案"
    del_state_file()
    reset_calls()
    r = ui_call("do_POST", SANDBOX_ROUTES[2], {"text": "  你好  "})
    ok = r and r[0][0] == 200 and r[0][1] == {"ok": True}
    ok &= CALLS["send"] == ["你好"]
    r2 = ui_call("do_POST", SANDBOX_ROUTES[2], {"text": "   "})
    ok &= r2 and r2[0][0] == 200 \
        and r2[0][1].get("error") == "发送内容不能是空的" \
        and len(CALLS["send"]) == 1
    check(cid, desc, ok, "calls=%r r2=%r" % (CALLS["send"],
                                             r2[0][1] if r2 else None))


def case_p_send_cap():
    cid, desc = "P4", "send：超过 300 字被 400 拒（照 /api/memory 的现行上限）、不进栈"
    reset_calls()
    long_text = "啊" * 301
    r = ui_call("do_POST", SANDBOX_ROUTES[2], {"text": long_text})
    ok = r and r[0][0] == 400 and not CALLS["send"]
    r2 = ui_call("do_POST", SANDBOX_ROUTES[2], {"text": "嗯" * 300})
    ok &= r2 and r2[0][0] == 200 and CALLS["send"] == ["嗯" * 300]
    check(cid, desc, ok, "code=%r stack=%s" % (r[0][0] if r else None,
                                               bool(CALLS["send"])))


def case_p_history():
    cid, desc = "P5", "history：形状恰三键；since 收敛成整数后才进栈"
    reset_calls()
    HIST_RESULT.clear()
    HIST_RESULT.update({"events": [{"seq": 1, "role": "bot", "text": "回",
                                    "ts": 123}], "seq": 1})
    r = ui_call("do_POST", SANDBOX_ROUTES[3], {"since": 0})
    ok = r and r[0][0] == 200
    b = r[0][1] if r else {}
    ok &= set(b.keys()) == {"ok", "events", "seq"} and b.get("seq") == 1 \
        and b.get("events") == [{"seq": 1, "role": "bot", "text": "回",
                                 "ts": 123}]
    ui_call("do_POST", SANDBOX_ROUTES[3], {"since": "abc"})
    ui_call("do_POST", SANDBOX_ROUTES[3], {"since": "7"})
    ui_call("do_POST", SANDBOX_ROUTES[3], {})
    ok &= CALLS["history"] == [0, 0, 7, 0]
    check(cid, desc, ok, "resp=%r since=%r" % (b, CALLS["history"]))


def case_p_start_async():
    cid, desc = "P6", "start：后台线程里做、接口立即回 starting；成功后写 tried"
    del_state_file()
    reset_calls()
    START_BLOCK.clear()
    t0 = time.time()
    r = ui_call("do_POST", SANDBOX_ROUTES[1], {})
    elapsed = time.time() - t0
    b = r[0][1] if r else {}
    ok = r and r[0][0] == 200 and elapsed < 3.0 \
        and b.get("state") == "starting" and b.get("error") is None \
        and b.get("tried") is False and set(b.keys()) == {
            "ok", "state", "error", "tried"}
    ok &= wait_for(lambda: bool(CALLS["start"]), 3.0)   # 后台线程确实进了 start
    START_BLOCK.set()                                    # 放行 → start 成功
    wrote = wait_for(lambda: os.path.isfile(STATE_PATH), 6.0)
    ok &= wrote
    if wrote:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        ok &= data == {"tried": True}
    check(cid, desc, ok, "elapsed=%.2fs resp=%r wrote=%s" % (
        elapsed, b, os.path.isfile(STATE_PATH)))


def _run_start_fail(cid, desc, setup, restore):
    """start 没成功（回 error 或抛异常）：后台线程走完之后不得留下 tried。"""
    del_state_file()
    reset_calls()
    reset_single()
    STATUS_RESULT.clear()
    STATUS_RESULT.update({"state": "stopped", "error": None})
    START_BLOCK.set()
    setup()
    try:
        pre_ok = not os.path.exists(STATE_PATH)
        r = ui_call("do_POST", SANDBOX_ROUTES[1], {})
        called = wait_for(lambda: bool(CALLS["start"]), 3.0)
        time.sleep(0.8)     # 让后台线程把 start 之后那一段走完
        left = os.path.exists(STATE_PATH)
        check(cid, desc, pre_ok and called and not left,
              "前提（事先没有状态文件）=%s 进了 start=%s 留下状态文件=%s resp=%r"
              % (pre_ok, called, left, r[0][1] if r else None))
    finally:
        restore()


def case_p_start_error_no_tried():
    # 独立审查（2026-12-19）应修 A2：自选变异「把写 tried 挪到 start 之前」曾逃逸——
    # 那样「点了开始但没成功」也会把引导卡第③步骗亮。启动失败不得写 tried。
    def _setup():
        START_RESULT.update({"state": "error", "error": "smoke-fake-start-error"})

    def _restore():
        START_RESULT.update({"state": "running", "error": None})
    _run_start_fail("P6b", "start 没成功（回 error）：不写 tried", _setup, _restore)


def case_p_start_raise_no_tried():
    def _setup():
        START_RAISE["on"] = True

    def _restore():
        START_RAISE["on"] = False
    _run_start_fail("P6c", "start 抛异常：不写 tried", _setup, _restore)


def case_p_start_running():
    cid, desc = "P7", "start：已在 running 时直接回当前状态、不再进栈"
    del_state_file()
    reset_calls()
    STATUS_RESULT.clear()
    STATUS_RESULT.update({"state": "running", "error": None})
    r = ui_call("do_POST", SANDBOX_ROUTES[1], {})
    ok = r and r[0][0] == 200 and r[0][1].get("state") == "running" \
        and not CALLS["start"]
    check(cid, desc, ok, "resp=%r starts=%d" % (r[0][1] if r else None,
                                                len(CALLS["start"])))


def case_p_stop_async():
    cid, desc = "P8", "stop：收尾在后台线程、接口立即回当前状态；stopped 时不进栈"
    reset_calls()
    STATUS_RESULT.clear()
    STATUS_RESULT.update({"state": "running", "error": None})
    STOP_CFG["slow"] = 0.6
    t0 = time.time()
    r = ui_call("do_POST", SANDBOX_ROUTES[4], {})
    elapsed = time.time() - t0
    b = r[0][1] if r else {}
    ok = r and r[0][0] == 200 and elapsed < 3.0 \
        and b.get("state") == "running" \
        and wait_for(lambda: bool(CALLS["stop"]), 5.0)
    STOP_CFG["slow"] = 0.0
    # 已停止：直接回、不再起线程
    reset_calls()
    STATUS_RESULT.clear()
    STATUS_RESULT.update({"state": "stopped", "error": None})
    r2 = ui_call("do_POST", SANDBOX_ROUTES[4], {})
    ok &= r2 and r2[0][0] == 200 and r2[0][1].get("state") == "stopped" \
        and not CALLS["stop"]
    check(cid, desc, ok, "elapsed=%.2f resp=%r" % (elapsed, b))


def case_p_auth():
    cid, desc = "P9", "鉴权：五个端点无令牌/错令牌一律 401（真 _authed）"
    ok = True
    for p in SANDBOX_ROUTES:
        r1 = ui_call("do_POST", p, {}, authed=False)
        r2 = ui_call("do_POST", p, {},
                     headers={"X-UI-Token": "definitely-wrong"})
        ok &= bool(r1) and r1[0][0] == 401
        ok &= bool(r2) and r2[0][0] == 401
    check(cid, desc, ok, [(p, r1[0][0] if r1 else None)
                          for p in SANDBOX_ROUTES])


def case_p_hygiene():
    cid, desc = "P10", "泄露：端点应答不带端口、令牌、路径（内部值种了假货也不出）"
    reset_calls()
    SB.SANDBOX._ports = {"mock_ws": 45601, "mock_api": 45602,
                         "daemon": 45603, "agent_admin": 45604,
                         "ui": 45605, "napcat_ws": 45606,
                         "llonebot_ws": 45607}
    SB.SANDBOX._tokens = ("f" * 64, "e" * 64)
    SB.SANDBOX._dir = os.path.join(TMP, "fake_sandbox_dir_leak")
    STATUS_RESULT.clear()
    STATUS_RESULT.update({"state": "error",
                          "error": "没有可用的模型密钥"})
    HIST_RESULT.clear()
    HIST_RESULT.update({"events": [{"seq": 1, "role": "bot", "text": "回复",
                                    "ts": 5}], "seq": 1})
    bad = []
    for p, body in ((SANDBOX_ROUTES[0], {}), (SANDBOX_ROUTES[1], {}),
                    (SANDBOX_ROUTES[2], {"text": "在吗"}),
                    (SANDBOX_ROUTES[3], {"since": 0}),
                    (SANDBOX_ROUTES[4], {})):
        r = ui_call("do_POST", p, body)
        if not (r and r[0][0] == 200):
            bad.append((p, "code=%s" % (r[0][0] if r else None)))
            continue
        blob = json.dumps([x[1] for x in r], ensure_ascii=False)
        for secret in ("45601", "45607", "f" * 64, "e" * 64,
                       "fake_sandbox_dir_leak"):
            if secret in blob:
                bad.append((p, secret[:12]))
    check(cid, desc, not bad, bad)
    SB.SANDBOX._ports = {}
    SB.SANDBOX._tokens = ("", "")
    SB.SANDBOX._dir = ""


def case_p_routes_static():
    cid, desc = "P11", "静态：五条路由只在 do_POST、且都在鉴权闸之后"
    src = _ui_page.ui_source_real(SCRIPTS_DIR)
    i_get = src.index("def do_GET")
    i_post = src.index("def do_POST")
    get_region = src[i_get:i_post]
    post_region = src[i_post:]
    guard = post_region.find("if not self._authed(u, q):")
    ok = guard >= 0
    det = []
    for p in SANDBOX_ROUTES:
        cnt = src.count(p)
        in_get = p in get_region
        i_p = post_region.find(p)
        after = i_p >= 0 and i_p > guard
        ok &= (not in_get) and cnt == 1 and after
        det.append((p, "n=%d get=%s after=%s" % (cnt, in_get, after)))
    check(cid, desc, ok, det)


# ===========================================================================
# K 组：key_check 接线（与 /api/keys 同源）
# ===========================================================================


def case_k_keycheck():
    cid, desc = "K1", "key_check＝管理台「有可用密钥」的判断，与 /api/keys 同源"
    ok = getattr(U, "qq_sandbox", None) is not None \
        and U.qq_sandbox.SANDBOX.key_check is getattr(U, "_has_model_key", None)
    check("K1a", desc + "（已接到 SANDBOX.key_check）", ok,
          "wired=%s" % (U.qq_sandbox.SANDBOX.key_check
                        if hasattr(U.qq_sandbox.SANDBOX, "key_check") else None))
    # 无密钥文件 → False；写一个密钥 → True
    try:
        os.remove(U.KEYS_PATH)
    except OSError:
        pass
    U.write_const(U.KEYS_PATH, json.dumps(
        {"keys": [{"id": "k1", "label": "测试", "key": "dummy-key-value"}],
         "primary": "k1"}))
    _, b = ui_call("do_GET", "/api/keys")[0]
    r = U._has_model_key()
    ok = b.get("ok") is True and len(b.get("keys") or []) == 1 and r is True
    # 空 keys → False
    U.write_const(U.KEYS_PATH, json.dumps({"keys": [], "primary": ""}))
    r2 = U._has_model_key()
    ok &= r2 is False
    check("K1b", "有密钥 True、空 False（与 GET /api/keys 同读数）", ok,
          "keys_n=%d has=%s empty=%s" % (len(b.get("keys") or []), r, r2))
    # 旧版 zhipu_api_key 在、keys 空 → 按现行 /api/keys 的收编逻辑判 True
    U.write_const(U.KEYS_PATH, json.dumps({"keys": [], "primary": ""}))
    U.write_const(os.path.join(U.C.DATA_DIR, "zhipu_api_key"),
                  "dummy-legacy-key-not-real")
    r3 = U._has_model_key()
    check("K1c", "只有旧版 zhipu_api_key 时也判「有可用」（同现行收编口径）",
          r3 is True, "r=%s" % r3)
    try:
        os.remove(os.path.join(U.C.DATA_DIR, "zhipu_api_key"))
    except OSError:
        pass


def case_k_start_nokey():
    cid, desc = "K2", "端到端：没配密钥时真 start() 回固定文案、不碰栈"
    reset_single()
    reset_calls()
    try:
        os.remove(U.KEYS_PATH)
    except OSError:
        pass
    for n in ("status", "start", "send", "history", "stop", "shutdown"):
        setattr(SB.SANDBOX, n, _ORIG[n])       # 这一例用真 start
    try:
        st = U.qq_sandbox.SANDBOX.start()
        ok = st == {"state": "error", "error": "没有可用的模型密钥"} \
            and SB.SANDBOX._procs == [] and SB.SANDBOX._dir == ""
    finally:
        install_stubs()
        reset_single()
    check(cid, desc, ok, repr(st))


# ===========================================================================
# C 组：sandbox_state.json 读写
# ===========================================================================


def case_c_state():
    cid, desc = "C1", "tried 读取：文件损坏/没有 → False；恰一键 tried=True"
    U.write_const(STATE_PATH, "这不是JSON{{{")
    r = ui_call("do_POST", SANDBOX_ROUTES[0], {})
    ok = r and r[0][0] == 200 and r[0][1].get("tried") is False
    U.write_const(STATE_PATH, json.dumps({"tried": True}))
    r2 = ui_call("do_POST", SANDBOX_ROUTES[0], {})
    ok &= r2 and r2[0][1].get("tried") is True
    with open(STATE_PATH, "r", encoding="utf-8") as f:
        ok &= set(json.load(f).keys()) == {"tried"}
    check(cid, desc, ok, "r=%r" % (r[0][1] if r else None))


# ===========================================================================
# D 组：退出路径与启动流程挂接
# ===========================================================================


def case_d_hooks():
    src = _ui_page.ui_source_real(SCRIPTS_DIR)
    i = src.index('"/api/shutdown"')
    j = src.index("os._exit(0)", i)
    seg = src[i:j]
    check("D1", "/api/shutdown 退出线程里调沙盒 shutdown（在 os._exit 之前）",
          "_sandbox_shutdown_quiet()" in seg, seg[-200:])

    app = pathlib.Path(SCRIPTS_DIR, "qq_app.py").read_text(encoding="utf-8")
    a = app.index("def _finalize_exit")
    b = app.index("def _tray_exit")
    seg2 = app[a:b]
    k_sb = seg2.find("import qq_sandbox")
    k_shut = seg2.find("SANDBOX.shutdown()")
    k_act = seg2.find('if action == "exit_all"')
    check("D2", "_finalize_exit 在停组件分支之前调沙盒 shutdown（懒 import＋幂等）",
          0 <= k_sb < k_shut < k_act, "import@%d shut@%d branch@%d" % (
              k_sb, k_shut, k_act))

    m = src[src.index("def main()"):]
    check("D3", "管理台 main() 后台线程里挂 sweep",
          "threading.Thread(target=_sandbox_sweep_quiet" in m, "")


def case_d_dynamic():
    reset_calls()
    U._sandbox_shutdown_quiet()
    ok1 = len(CALLS["shutdown"]) == 1
    seen = []
    old = SB.sweep
    try:
        SB.sweep = lambda: seen.append(1)
        U._sandbox_sweep_quiet()
    finally:
        SB.sweep = old
    check("D4", "两个静默帮手真的调到 SANDBOX.shutdown / sweep 且不抛",
          ok1 and len(seen) == 1, "shutdown=%d sweep=%d" % (
              len(CALLS["shutdown"]), len(seen)))


# ===========================================================================
# G 组：页面静态断言（导航 / 视图 / 引导卡 / 文案）
# ===========================================================================


def case_g_page():
    js = _ui_page.page_js(SCRIPTS_DIR)
    py = _ui_page.ui_source_real(SCRIPTS_DIR)
    check("G1", "导航：「模型管理」之后有 sandbox＝「沙盒试聊」",
          '<button data-t="sandbox">沙盒试聊</button>' in py
          and py.index('data-t="models"') < py.index('data-t="sandbox"')
          and py.index('data-t="sandbox"') < py.index('data-t="groups"'), "")
    check("G2", "TITLES 同步 sandbox:'沙盒试聊'",
          "sandbox:'沙盒试聊'" in js, "")
    check("G3", "load() 分发到 vSandbox、函数存在",
          "async function vSandbox()" in js and "vSandbox()" in js, "")
    check("G4", "顶部两句说明原文在页面里",
          "沙盒模式：这里的对话走的是你配置的模型、消耗额度，但不会发到真实 QQ。" in js
          and "沙盒用的是本机的人设、模型与对话设置；插件和会对外做事的功能"
          "（任务转交、设备操控、联网搜索、画图等）在沙盒里不启用，定时与主动"
          "消息也不会从本机带进来。" in js, "")
    g5_items = ("开始试聊", "正在启动沙盒…", "正在结束…", "重新开始", "结束试聊",
                "重试", "还没有回应：模型可能较慢，或者密钥不可用",
                "沙盒已结束，这次对话的记录已清除",
                "TAB!=='sandbox'&&_sbTimer")
    for i, t in enumerate(g5_items):
        check("G5%s" % chr(ord('a') + i), "按钮/状态文案在页面脚本里：" + t,
              t in js, "")
    g6_items = ("gStep(g1,'① 配模型密钥'", "gStep(g2,'② 设主人 QQ'",
                "gStep(g3,'③ 沙盒试聊或接入真实 QQ'",
                "初次设置已完成", "goTab('models')", "goSettings('general')",
                "goTab('sandbox')", "goTab('backend')")
    for i, t in enumerate(g6_items):
        check("G6%s" % chr(ord('a') + i), "引导卡三步与跳转在页面脚本里：" + t,
              t in js, "")
    check("G7", "完成态判断表达式（写反/漏判会红）",
          "g1=hasKey" in js
          and "g2=String(c.owner_qq||'').trim()!==''" in js
          and "g3=(ws===true||sbTried===true)" in js, "")
    bad = []
    for ln in js.splitlines():
        if "沙盒" in ln and VENDOR_RE.search(ln):
            bad.append(ln.strip()[:80])
    for ln in _ui_page.ui_source_real(SCRIPTS_DIR).splitlines():
        if "/api/sandbox" in ln and VENDOR_RE.search(ln):
            bad.append(ln.strip()[:80])
    check("G8", "沙盒相关文案不出现厂商/模型名", not bad, bad)
    # 独立审查（2026-12-19）查出的真缺陷：页面三处取状态没带 method——fetch 默认
    # GET，而端点只挂在 do_POST 上，页面永远拿不到状态。服务端的「GET 不通」（P2）
    # 与页面侧各自都绿、中间断了；这里把页面侧钉住：调用统一经 sbApi（写明 POST）
    m_def = re.search(r"async function sbApi\(p,body\)\{[^\n]*", js)
    def_body = m_def.group(0) if m_def else ""
    # 每处 ('/api/sandbox/… 要么紧跟 sbApi（帮手里写明 POST），要么是经 api 直接调且同一行
    # 写明了 method:'POST'——只经 sbApi 的状态页引导卡那一次调用是个例外：vStatus 会被别的
    # 冒烟单独拎进 node 沙箱跑，那里只有 api 这一个帮手（2026-12-19 全套回归查出的 5 个红）
    direct = []
    for m in re.finditer(r"\('/api/sandbox/", js):
        # 匹配从「(」开始：往前 5 个字符是 sbApi、往前 3 个字符是 api（再往前不是标识符字符）
        pre4, pre3 = js[m.start() - 4:m.start()], js[m.start() - 3:m.start()]
        via_api = pre3 == "api" and not (pre4[:1].isalnum() or pre4[:1] == "_")
        if js[m.start() - 5:m.start()] == "sbApi":
            continue
        ls = js.rfind("\n", 0, m.start()) + 1
        le = js.find("\n", m.start())
        line = js[ls:le if le >= 0 else len(js)]
        if via_api and "method:'POST'" in line:
            continue
        direct.append(line.strip()[:90])
    via = sorted(set(re.findall(r"sbApi\('/api/sandbox/([a-z]+)'", js)))
    check("G9a", "沙盒端点的调用统一经 sbApi，sbApi 里写明 method:'POST'",
          bool(def_body) and "method:'POST'" in def_body
          and "JSON.stringify(body||{})" in def_body, def_body[:120])
    check("G9b", "页面里没有不带 POST 方法就调 /api/sandbox/ 的地方（会被 fetch 当成 GET）",
          direct == [], "direct=%d %s" % (len(direct), direct))
    check("G9c", "五个端点都经 sbApi 调到",
          via == ["history", "send", "start", "status", "stop"], via)
    check("G9d", "输入框回车发送排除输入法选字（isComposing）",
          "!e.isComposing" in js, "")
    # 真实浏览器走查（2026-12-19）看到的：页面全局的 textarea 样式带 min-height:260px，
    # 两行的输入框被撑成一大块、对话区反而看不见——输入框要自己把最小高度归零
    m_ta = re.search(r'<textarea id="sbInput"[^>]*>', js)
    ta_tag = m_ta.group(0) if m_ta else ""
    check("G9e", "输入框不沿用全局文本域的最小高度（否则两行的输入框被撑成 260px）",
          'rows="2"' in ta_tag and "min-height:0" in ta_tag, ta_tag[:160])
    # 独立审查（2026-12-19）应修 A1：自选变异「机器人回复改用 innerHTML 渲染」曾逃逸。
    # 回复文本是模型输出、经 /sent 原样回流，只能当纯文本插进页面
    # 取到「return row}」为止＝只取这一个函数（取不到时 row_body 为空、断言为红）
    m_row = re.search(r"function sbMsgRow\(ev\)\{.*?return row\}", js, re.S)
    row_body = m_row.group(0) if m_row else ""
    check("G10", "对话行纯文本渲染：sbMsgRow 用 textContent、函数体里没有 innerHTML",
          "b.textContent=String(ev.text??'');" in row_body and "innerHTML" not in row_body,
          row_body[:160])


# ===========================================================================
# 主流程
# ===========================================================================


def _run_case(fn):
    try:
        fn()
    except BaseException as e:
        check("CRASH", "%s 用例异常" % fn.__name__, False, repr(e))


def main():
    info("被测 scripts 目录: %s" % SCRIPTS_DIR)
    if MUT:
        info("变异标签: %s" % MUT)
    info("生产端口守卫已挂载: %s" % ("sitecustomize" in sys.modules))
    _run_case(case_p_status)
    _run_case(case_p_get_not_found)
    _run_case(case_p_send)
    _run_case(case_p_send_cap)
    _run_case(case_p_history)
    _run_case(case_p_start_async)
    _run_case(case_p_start_error_no_tried)
    _run_case(case_p_start_raise_no_tried)
    _run_case(case_p_start_running)
    _run_case(case_p_stop_async)
    _run_case(case_p_auth)
    _run_case(case_p_hygiene)
    _run_case(case_p_routes_static)
    _run_case(case_k_keycheck)
    _run_case(case_k_start_nokey)
    _run_case(case_c_state)
    _run_case(case_d_hooks)
    _run_case(case_d_dynamic)
    _run_case(case_g_page)
    fails = [cid for cid, ok in RESULTS if not ok]
    info("共 %d 条断言，绿 %d 红 %d%s" % (
        len(RESULTS), len(RESULTS) - len(fails), len(fails),
        ("，红: " + " ".join(fails)) if fails else ""))
    return 1 if fails else 0


if __name__ == "__main__":
    _rc = 1
    try:
        _rc = main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
        print("INFO 临时目录已删: %s (存在=%s)" % (TMP, os.path.exists(TMP)),
              flush=True)
    sys.exit(_rc)
