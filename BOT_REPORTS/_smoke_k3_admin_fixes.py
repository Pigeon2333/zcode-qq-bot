# -*- coding: utf-8 -*-
"""K3 四条小修冒烟（离线：不联网、不读写生产数据目录、不起真服务）。

覆盖（2026-12-11 施工单 K3，HEAD=3601ea5 基线）：
  1 U1-2 探测缓存代际号：探测 fn 在锁外跑，reset 发生在半路时旧结果不再带着
    新时间戳回填（确定性竞态：桩 fn 先放行、等 reset 发生后才返回）；对照：
    没有 reset 时结果照常写回；reset 递增代际号；reset 后正常探测仍会进缓存。
  2 U2-3 同步目标池补号：池存在但没有有效 next_id 时，同步先过既有的补号
    逻辑（_sticker_backfill_ids）——新条目 id 从「现有最大整数 id+1」续号，
    不再从 1 起重号；next_id 回写落盘；正常池（next_id 有效）行为不变（仍按
    next_id 发号，不重排现有条目）。
  3 MS1-8 页面取图限频同源＋缺字段降级（2026-12-12 审查补）：页面两个输入的
    max 属性、显示兜底、钳制不再写字面值（静态断言），钳制进 ifNumSave、上限在
    渲染期从 GET /api/reply-config 回包的 risk_limit_image_fetch_per_min_cap/_def
    （per_day 同）烙进参数；回包字段由 qq_common 的 IMG_FETCH_PER_MIN /
    IMG_FETCH_PER_DAY 渲染（同源，静态断言）；GET 回包里四个字段确有值（处理器
    直调）。node 真跑页面脚本：字段齐全 → 输入不禁用、max/兜底渲染正确、改值
    恰一次保存且钳到上限；删掉回包四个字段再渲染 → 两个输入 disabled、保存入口
    拿到 null（ifNumSave 先 return，行为级断言零保存请求）、卡片显示「上限暂时
    读不到」说明行（node 不在时打 FAIL，不静默跳过）。
  4 任务线程 BaseException：任务函数抛 SystemExit → 任务记录收尾
    （done=True、ok=False、phase=error、error 带异常说明）；KeyboardInterrupt
    同样收尾且照旧往外抛（threading.excepthook 收到）；普通 Exception 的既有
    行为不变（result 恰为 {"ok": False, "error": str(e)}）；成功路径不变。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到 tempfile.mkdtemp()；服务端处理
器用 UiHandler.__new__ 直调（不起服务，照 _smoke_sticker_sync.py）；线程型用
例等对方真到阻塞点、结束前放行；跑完按精确路径删临时目录。
基线对照（默认路径不依赖快照目录）：本脚本支持可选参数
  --scripts <目录>   指到改动前源码副本（如 git archive 导出的
                     plugins/qq-bot/scripts），对本单四条应跑出红。
用法：python BOT_REPORTS/_smoke_k3_admin_fixes.py
"""
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

sys.dont_write_bytecode = True
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"

# 可选 --scripts <目录>：指到改动前源码副本做基线对照（默认用仓库源码）
SCRIPTS = DEFAULT_SCRIPTS
_args = sys.argv[1:]
if "--scripts" in _args:
    SCRIPTS = pathlib.Path(_args[_args.index("--scripts") + 1]).resolve()

_TMP = tempfile.mkdtemp(prefix="k3_admin_fixes_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

sys.path.insert(0, str(SCRIPTS))
import qq_admin_ui as U  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

DATA_DIR = pathlib.Path(_TMP)
fails = []
_OUR_TEMP = [_TMP]


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:300] if extra and not cond else ""))
    if not cond:
        fails.append(name)


# ---------------------------------------------------------------- 通用桩
def write_stickers(d):
    (DATA_DIR / "stickers.json").write_text(
        json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def read_stickers():
    return json.loads((DATA_DIR / "stickers.json").read_text(encoding="utf-8"))


def put_img(rel, raw):
    p = DATA_DIR / "stickers" / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)
    return p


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


# ================================================================ 1 U1-2
def sec_probe():
    print("-- 1 U1-2 探测缓存代际号 --")
    chk("1-0 具备代际号机制（_APPCFG_PROBE_GEN 存在）",
        hasattr(U, "_APPCFG_PROBE_GEN"))
    U._appcfg_probe_reset()
    gen0 = getattr(U, "_APPCFG_PROBE_GEN", 0)

    e_started = threading.Event()
    e_release = threading.Event()
    got = {}

    def slow_probe(_tid=None):
        e_started.set()          # 已越过「读代际号」的点，停在写回之前
        e_release.wait(5)
        return "OLD"             # reset 之前开始探测拿到的旧值

    def runner():
        got["v"] = U._appcfg_probe("k_race", slow_probe)

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    try:
        chk("1a 桩已到阻塞点（探测在读过代际号之后、写回之前）",
            e_started.wait(5))
        U._appcfg_probe_reset()  # 探测半路发生 reset
        gen1 = getattr(U, "_APPCFG_PROBE_GEN", 0)
        chk("1b reset 递增代际号", gen1 == gen0 + 1, (gen0, gen1))
        e_release.set()          # 放行，让旧探测走到写回
        t.join(5)
        chk("1c 旧探测结果没有回填缓存（reset 后缓存里没有这个键）",
            "k_race" not in U._APPCFG_PROBE_CACHE,
            U._APPCFG_PROBE_CACHE.get("k_race"))
        chk("1c' 调用方仍拿到本次探测的返回值（只是不落缓存）",
            got.get("v") == "OLD", got)
    finally:
        e_release.set()
        t.join(5)

    # 对照：没有 reset 时，结果照常写回
    U._appcfg_probe("k_ctrl", lambda: "VAL")
    hit = U._APPCFG_PROBE_CACHE.get("k_ctrl")
    chk("1d 对照：没有 reset 时结果照常写回", bool(hit) and hit[0] == "VAL", hit)
    # reset 之后正常探测仍会进缓存（代际号没有把缓存永久关掉）
    U._appcfg_probe("k_ctrl2", lambda: "NEW2")
    hit2 = U._APPCFG_PROBE_CACHE.get("k_ctrl2")
    chk("1e reset 后的新探测照常进缓存", bool(hit2) and hit2[0] == "NEW2", hit2)


# ================================================================ 2 U2-3
RAW_A = b"\x89PNG\r\n\x1a\n" + b"A" * 32
RAW_B = b"\x89PNG\r\n\x1a\n" + b"B" * 32
RAW_C = b"\x89PNG\r\n\x1a\n" + b"C" * 32
SRC_POOL = "源库A"
DST_NOID = "无号库B"      # 池存在但没有有效 next_id
DST_OK = "正常池C"        # next_id 有效的正常池


def sec_sync():
    print("-- 2 U2-3 同步目标池补号 --")
    # 场景一（缺陷场景）：目标池存在但没有 next_id。与源池有一张内容相同
    # （去重照常跳过），另一张内容不同要复制。
    shutil.rmtree(DATA_DIR / "stickers", ignore_errors=True)
    (DATA_DIR / "stickers.json").unlink(missing_ok=True)
    put_img(SRC_POOL + "/s1.png", RAW_A)
    put_img(SRC_POOL + "/s2.png", RAW_B)
    put_img(DST_NOID + "/b1.png", RAW_A)
    write_stickers({
        "_settings": {"fav_enabled": True},
        SRC_POOL: {"next_id": 3, "items": [
            {"id": 1, "file": SRC_POOL + "/s1.png", "pool": SRC_POOL,
             "tags": [], "desc": "一", "uses": 0, "added": 111},
            {"id": 2, "file": SRC_POOL + "/s2.png", "pool": SRC_POOL,
             "tags": [], "desc": "二", "uses": 0, "added": 112}]},
        # 关键：池存在（条目带整数 id）但没有 next_id 键
        DST_NOID: {"items": [
            {"id": 1, "file": DST_NOID + "/b1.png", "pool": DST_NOID,
             "tags": [], "desc": "原有", "uses": 9, "added": 100}]},
    })

    copied, skipped, missing = U.stickers_sync_pools(SRC_POOL, DST_NOID)
    chk("2a 同步本身成功（copied=1 skipped=1 missing=0）",
        (copied, skipped, missing) == (1, 1, 0), (copied, skipped, missing))
    d = read_stickers()
    items = d.get(DST_NOID, {}).get("items", [])
    ids = sorted(i.get("id") for i in items if isinstance(i, dict))
    chk("2b 新条目续号不重号：id 恰为 [1,2]",
        ids == [1, 2], ids)
    chk("2c next_id 补写并落盘（=3）",
        d.get(DST_NOID, {}).get("next_id") == 3, d.get(DST_NOID, {}).get("next_id"))
    old = [i for i in items if isinstance(i, dict)
           and i.get("file") == DST_NOID + "/b1.png"]
    chk("2d 原有条目没被动过（id=1、file 不变）",
        len(old) == 1 and old[0].get("id") == 1, old)

    # 场景二（正常池，独立数据）：next_id 有效 → 行为不变，仍按 next_id 发号。
    # 单独落数据，避免场景一里补号把全文件一起梳一遍（与 GET /api/stickers
    # 读入口同一把刷子）先改掉这里的 next_id。
    shutil.rmtree(DATA_DIR / "stickers", ignore_errors=True)
    (DATA_DIR / "stickers.json").unlink(missing_ok=True)
    put_img(SRC_POOL + "/s1.png", RAW_A)
    put_img(DST_OK + "/c1.png", RAW_C)
    write_stickers({
        "_settings": {"fav_enabled": True},
        SRC_POOL: {"next_id": 2, "items": [
            {"id": 1, "file": SRC_POOL + "/s1.png", "pool": SRC_POOL,
             "tags": [], "desc": "一", "uses": 0, "added": 111}]},
        DST_OK: {"next_id": 50, "items": [
            {"id": 99, "file": DST_OK + "/c1.png", "pool": DST_OK,
             "tags": [], "desc": "原有", "uses": 0, "added": 101}]},
    })
    copied2, _, _ = U.stickers_sync_pools(SRC_POOL, DST_OK)
    d2 = read_stickers()
    ids2 = sorted(i.get("id") for i in d2.get(DST_OK, {}).get("items", []))
    chk("2e 正常池行为不变：仍按 next_id 发号（新 id=50、next_id=51）",
        copied2 == 1 and ids2 == [50, 99]
        and d2.get(DST_OK, {}).get("next_id") == 51, (copied2, ids2,
                                                      d2.get(DST_OK, {}).get("next_id")))


# ================================================================ 3 MS1-8
def _st_script():
    return _ui_page.ui_source(str(SCRIPTS))  # WP-36：单文件形态（已归一 LF）


def _risk_input_tag(norm, key):
    m = re.search(r'<input type="number"[^>]*' + re.escape(key) + r"'[^>]*>", norm)
    return m.group(0) if m else ""


def _grab_fn(src, name):
    """按花括号配平取一个顶层函数源码（体内字符串无裸花括号才安全；
    stRisk / ifNumSave 满足）。找不到返回 None。"""
    i = src.find("function " + name + "(")
    if i < 0:
        return None
    depth = 0
    start = src.index("{", i)
    for k in range(start, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    return None


def sec_page():
    print("-- 3 MS1-8 页面取图限频同源＋缺字段降级 --")
    norm = _st_script()

    for key in ("risk_limit_image_fetch_per_min", "risk_limit_image_fetch_per_day"):
        tag = _risk_input_tag(norm, key)
        short = key.replace("risk_limit_image_fetch_", "")
        mm = re.search(r'max="[^"]*"', tag) if tag else None
        chk("3a[%s] 页面里有取图限频输入（断言前提）" % short, bool(tag), tag[:120])
        chk("3b[%s] max 属性不再写字面值" % short,
            bool(tag) and re.search(r'max="\d', tag) is None,
            mm.group(0) if mm else "")
        chk("3c[%s] 输入框不再自带钳制字面值（钳制进 ifNumSave）" % short,
            bool(tag) and re.search(r'Math\.min\(\d', tag) is None)
        chk("3d[%s] 显示兜底不再写字面值" % short,
            bool(tag) and re.search(r'\)\?\d+:', tag) is None)
        chk("3e[%s] max/兜底/钳制都从回包的 cap/_def 字段渲染" % short,
            ("_cap" in tag) and ("_def" in tag), tag[:160])

    ifnum = _grab_fn(norm, "ifNumSave")
    chk("3p ifNumSave 缺上限先 return（不发保存请求的机制）",
        bool(ifnum) and ifnum.startswith(
            "function ifNumSave(key,cap,msg,v){if(cap==null)return;"), ifnum)
    chk("3u ifNumSave 函数体无上限字面值（1000/100000 只能从参数来）",
        bool(ifnum) and re.search(r"\d{4,}", ifnum) is None, ifnum)

    chk("3f GET 回包的上限/默认值引 qq_common 同一份（per_min）",
        '"risk_limit_image_fetch_per_min_cap": C.IMG_FETCH_PER_MIN[1]' in norm
        and '"risk_limit_image_fetch_per_min_def": C.IMG_FETCH_PER_MIN[0]' in norm)
    chk("3f' GET 回包的上限/默认值引 qq_common 同一份（per_day）",
        '"risk_limit_image_fetch_per_day_cap": C.IMG_FETCH_PER_DAY[1]' in norm
        and '"risk_limit_image_fetch_per_day_def": C.IMG_FETCH_PER_DAY[0]' in norm)

    # 处理器直调：GET /api/reply-config 带出四个字段且取值与 qq_common 一致
    code, body = ui_call("do_GET", "/api/reply-config")[0]
    chk("3g GET reply-config 200", code == 200, code)
    chk("3h 回包 cap/def 字段与 qq_common 同源",
        body.get("risk_limit_image_fetch_per_min_cap") == U.C.IMG_FETCH_PER_MIN[1]
        and body.get("risk_limit_image_fetch_per_min_def") == U.C.IMG_FETCH_PER_MIN[0]
        and body.get("risk_limit_image_fetch_per_day_cap") == U.C.IMG_FETCH_PER_DAY[1]
        and body.get("risk_limit_image_fetch_per_day_def") == U.C.IMG_FETCH_PER_DAY[0],
        {k: body.get(k) for k in ("risk_limit_image_fetch_per_min_cap",
                                  "risk_limit_image_fetch_per_min_def",
                                  "risk_limit_image_fetch_per_day_cap",
                                  "risk_limit_image_fetch_per_day_def")})

    # node 真跑页面脚本：渲染 stRisk ＋ 直调 ifNumSave（照 _smoke_plugin_page_dispatch
    # 的 run_node 做法，JS 文本落一次性临时目录；node 不在打 FAIL 不跳过）
    _node_render(norm, ifnum)


def _node_render(norm, ifnum):
    strisk = _grab_fn(norm, "stRisk")
    if not strisk or not ifnum:
        chk("3i 页面脚本可提取（stRisk＋ifNumSave，断言前提）", False)
        return

    def run_node(rv, calls, tag):
        """saveKVLoad 换记账桩，渲染 stRisk 并按 calls 直调 ifNumSave，
        返回 {html, saves}。"""
        work = tempfile.mkdtemp(prefix="k3_ms1_node_")
        _OUR_TEMP.append(work)
        jf = pathlib.Path(work) / (tag + ".js")
        jf.write_text(
            "globalThis.__saves=[];\n"
            "function saveKVLoad(p,body,okMsg){globalThis.__saves.push("
            "{p:p,body:body,okMsg:okMsg});return Promise.resolve({ok:true})}\n"
            + ifnum + "\n" + strisk + "\n"
            + "const rv=" + json.dumps(rv, ensure_ascii=False) + ";\n"
            + "const html=stRisk(rv);\n"
            + "const calls=" + json.dumps(calls) + ";\n"
            + "for(const c of calls){ifNumSave(c[0],c[1],c[2],c[3]);}\n"
            + "process.stdout.write(JSON.stringify({html:html,saves:globalThis.__saves}));\n",
            encoding="utf-8")
        r = subprocess.run(["node", str(jf)], capture_output=True,
                           text=True, encoding="utf-8", timeout=60)
        if r.returncode != 0:
            return None, (r.stderr or "")[:300]
        try:
            return json.loads(r.stdout), ""
        except ValueError:
            return None, ("输出不是 JSON：" + r.stdout)[:300]

    if shutil.which("node") is None:
        chk("3i node 可用（缺 node 按规矩打 FAIL 不跳过）", False)
        return

    def tags_of(html):
        return [t for t in re.findall(r'<input type="number"[^>]*>', html)
                if "risk_limit_image_fetch_per_min" in t
                or "risk_limit_image_fetch_per_day" in t]

    full_rv = {"risk_limit_image_fetch": True,
               "risk_limit_image_fetch_per_min_cap": 1000,
               "risk_limit_image_fetch_per_min_def": 10,
               "risk_limit_image_fetch_per_day_cap": 100000,
               "risk_limit_image_fetch_per_day_def": 150}
    full_calls = [["risk_limit_image_fetch_per_min", 1000, "每分钟取图上限已更新", "1234"],
                  ["risk_limit_image_fetch_per_day", 100000, "每日取图上限已更新", "999999"]]
    got, err = run_node(full_rv, full_calls, "full")
    if got is None:
        chk("3i node 渲染 stRisk 成功", False, err)
        return
    html_a, saves = got["html"], got["saves"]
    chk("3i node 渲染 stRisk 成功", True)
    tg = tags_of(html_a)
    chk("3o 字段齐全：两个上限输入不禁用",
        len(tg) == 2 and all("disabled" not in t for t in tg), tg)
    chk("3j[min] max 从回包渲染", 'max="1000"' in html_a)
    chk("3j[day] max 从回包渲染", 'max="100000"' in html_a)
    chk("3k[min] 显示兜底用回包的 def 字段", 'value="10"' in html_a)
    chk("3k[day] 显示兜底用回包的 def 字段", 'value="150"' in html_a)
    chk("3l[min] 保存入口烙进回包的上限（1000）",
        "'risk_limit_image_fetch_per_min',1000," in html_a)
    chk("3l[day] 保存入口烙进回包的上限（100000）",
        "'risk_limit_image_fetch_per_day',100000," in html_a)
    ok3r = (len(saves) == 2
            and saves[0]["p"] == "/api/reply-config"
            and saves[0]["body"] == {"risk_limit_image_fetch_per_min": 1000}
            and saves[1]["body"] == {"risk_limit_image_fetch_per_day": 100000})
    chk("3r 字段齐全：改值恰一次保存且钳到上限（1234→1000、999999→100000）",
        ok3r, saves)

    # 审查可留项：删掉回包里的四个字段再渲染 → 禁用＋改值不触发保存＋说明行
    stale_rv = {k: v for k, v in full_rv.items()
                if not (k.endswith("_cap") or k.endswith("_def"))}
    got2, _ = run_node(stale_rv,
                       [["risk_limit_image_fetch_per_min", None,
                         "每分钟取图上限已更新", "500"]], "stale")
    if got2 is None:
        chk("3m 缺字段渲染可跑（断言前提）", False)
        return
    html_b, saves2 = got2["html"], got2["saves"]
    tg2 = tags_of(html_b)
    chk("3m 缺字段：两个上限输入 disabled",
        len(tg2) == 2 and all(" disabled" in t for t in tg2), tg2)
    chk("3m' 缺字段：保存入口拿到的上限是 null（改值不发请求的结构面）",
        html_b.count(",null,") == 2, html_b[:400])
    chk("3m'' 缺字段：卡片显示「上限暂时读不到」说明行",
        "上限暂时读不到" in html_b)
    chk("3s 缺字段：行为级——改值零保存请求", saves2 == [], saves2)

    # 已有值照值回显（兜底只在缺值时用），且不禁用
    got3, _ = run_node(dict(full_rv, risk_limit_image_fetch_per_min=7), [], "val")
    chk("3n 已有值照值回显（7）", bool(got3) and 'value="7"' in got3["html"],
        (got3 or {}).get("html", "")[:200])


# ================================================================ 4 BaseException
def _wait_task(tid, timeout=6.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        with U._TASKS_LOCK:
            rec = U._TASKS.get(tid) or {}
            if rec.get("done"):
                return dict(rec)
        time.sleep(0.02)
    with U._TASKS_LOCK:
        return dict(U._TASKS.get(tid) or {})


def sec_task():
    print("-- 4 任务线程 BaseException --")
    # 4a 成功路径不变
    tid = U.task_start("K3-成功", lambda _tid: {"ok": True, "n": 1})
    rec = _wait_task(tid)
    chk("4a 成功路径不变（done/ok/phase/pct）",
        rec.get("done") is True and rec.get("ok") is True
        and rec.get("phase") == "done" and rec.get("pct") == 100, rec)

    # 4a' 普通 Exception 行为不变：result 恰为 {"ok": False, "error": str(e)}
    def boom(_tid):
        raise ValueError("boom")
    rec2 = _wait_task(U.task_start("K3-Exception", boom))
    chk("4a' 普通 Exception：既有行为不变",
        rec2.get("done") is True and rec2.get("ok") is False
        and rec2.get("phase") == "error"
        and rec2.get("result") == {"ok": False, "error": "boom"}, rec2)

    # 4b SystemExit：记录收尾，不再永远 done=False
    ev = threading.Event()

    def bye(_tid):
        ev.set()
        raise SystemExit(3)
    tid3 = U.task_start("K3-SystemExit", bye)
    chk("4b 前提：任务函数已跑到抛出点", ev.wait(5))
    rec3 = _wait_task(tid3)
    chk("4b SystemExit：任务记录收尾 done=True", rec3.get("done") is True, rec3)
    chk("4b' ok=False、phase=error、result.ok=False",
        rec3.get("ok") is False and rec3.get("phase") == "error"
        and (rec3.get("result") or {}).get("ok") is False, rec3)
    chk("4b'' error 带异常说明（含 SystemExit）",
        "SystemExit" in str((rec3.get("result") or {}).get("error", "")), rec3)

    # 4c KeyboardInterrupt：记录收尾，且照旧往外抛（线程 excepthook 收到）
    ev2 = threading.Event()
    captured = []
    old_hook = getattr(threading, "excepthook", None)

    def hook(args):
        captured.append(args)

    def bye2(_tid):
        ev2.set()
        raise KeyboardInterrupt()
    threading.excepthook = hook
    try:
        tid4 = U.task_start("K3-KeyboardInterrupt", bye2)
        chk("4c 前提：任务函数已跑到抛出点", ev2.wait(5))
        rec4 = _wait_task(tid4)
    finally:
        threading.excepthook = old_hook
    chk("4c KeyboardInterrupt：任务记录收尾 done=True、ok=False",
        rec4.get("done") is True and rec4.get("ok") is False, rec4)
    chk("4c' error 带异常说明（含 KeyboardInterrupt）",
        "KeyboardInterrupt" in str((rec4.get("result") or {}).get("error", "")), rec4)
    chk("4c'' 照旧往外抛（线程 excepthook 恰收到一次 KI）",
        len(captured) == 1 and captured[0].exc_type is KeyboardInterrupt,
        [(a.exc_type.__name__ if a.exc_type else None) for a in captured])


def main():
    sec_probe()
    sec_sync()
    sec_page()
    sec_task()
    print("汇总：%d 项失败" % len(fails))
    for f in fails:
        print("  失败：" + f)


if __name__ == "__main__":
    try:
        main()
    finally:
        for p in _OUR_TEMP:
            shutil.rmtree(p, ignore_errors=True)
    sys.exit(1 if fails else 0)
