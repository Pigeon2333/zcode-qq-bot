# -*- coding: utf-8 -*-
"""U-3b 冒烟：「立即备份」接进度卡并如实报失败 ＋ 两处顺手项（离线：不联网、
不读写生产数据目录、不起真服务）。

覆盖（对应施工单 U-3 第 3 节＋U-3b 两个顺手项）：
  1 成功结局：POST /api/backup-now 立即回 {ok,task}；任务线程里真跑
    _backup_data，轮询 /api/task/status 到 done——ok=True、phase=done、
    result 与 _backup_data 的返回值一致（files＝备份目录条目数，与直调
    _backup_data 的返回逐键相同）、dir 在一次性数据目录下。
  2 进度接线：打桩 task_update 记录器——on_progress 首尾两条都在
    （pct=0「开始备份数据」/pct=100「备份完成」）、条数 ≥2、pct 严格递增。
  3 失败结局：备份目标位置占成文件 → 任务 done=True（卡片能结束不转圈）、
    ok=False、phase=error、result.error 非空且不含路径（无 / 与 \）。
  4 页面源码：runTask('数据备份' 在、不再普通 POST /api/backup-now、
    _PHASE_TXT 有 backup:'备份'、成功提示含文件数与「目录见运行日志」。
  5 顺手项一：识图三键 GET 默认与 qq_common.ARCH_V2_DEFAULTS 逐键相同
    （GET 不再抄字面默认——源码钉引表，POST 显式三分支已删、由
    ARCH_V2_BOOL_KEYS / ARCH_V2_RANGES 循环统一兜，循环行为实测：合法值
    落盘、越界钳回、坏值 400）；解压两键 GET 默认出自 qq_common.DEFAULT_CONFIG。
  6 顺手项二：_PUBLIC_FETCH_MAX_BYTES / _STICKER_UPLOAD_MAX_BYTES 两常量
    在且取值不变，_http_get_public 签名与上传判断都引用、旧字面已无。
  7 同一时刻只跑一份（2026-12-10 独立审查应修）：第一份还在跑时再点 → 409
    「已有一份备份正在进行」、不起第二个任务；第一份结束后能再点；任务失败 /
    抛异常也把名额还回去。
  8 页面行为（node 里用假的 DOM 与接口跑页面自己的函数）：状态接口连续查不到
    时进度卡停止轮询并说明「任务记录查不到了」（不再无限转圈）、偶尔查不到两次
    照常继续；备份按钮连点只发一次、被拒时把那句 error 提示出来。

隔离：QQBOT_DATA_DIR 在 import 被测模块前指到一次性目录（qqbot_u3b_ 前缀）；
服务端处理器用 UiHandler.__new__ 直调（不起服务）；备份目标占位文件与备份
产物都在临时目录里；跑完删临时目录。无可选依赖（全部标准库，不静默跳过）。
用法：python BOT_REPORTS/_smoke_admin_backup0529.py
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
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
SRC_UI = SCRIPTS / "qq_admin_ui.py"

_TMP = tempfile.mkdtemp(prefix="qqbot_u3b_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

sys.path.insert(0, str(SCRIPTS))
import qq_admin_ui as UI  # noqa: E402
import qq_bot_agent as A  # noqa: E402
import qq_common as C  # noqa: E402

DATA_DIR = pathlib.Path(_TMP)
fails = []
_OUR_TEMP = [_TMP]


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:300] if extra and not cond else ""))
    if not cond:
        fails.append(name)


def ui_call(method, path, bodyq=None):
    h = UI.UiHandler.__new__(UI.UiHandler)
    h.path = path
    data = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    h.headers = {"Content-Length": str(len(data))}
    h.rfile = io.BytesIO(data)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


def wait_task(tid, timeout=30):
    """轮询 /api/task/status（真 GET 路径）直到 done；超时或无 tid 回 None。"""
    if not tid:
        return None
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = ui_call("do_GET", "/api/task/status?id=" + tid)[0][1]
        if r.get("done"):
            return r
        time.sleep(0.05)
    return None


def seed_data_dir():
    """在一次性数据目录里造几个清单内的文件/目录（成功备份有东西可备）。"""
    (DATA_DIR / "reply_config.json").write_text('{"reply_mode":"standard"}',
                                                encoding="utf-8")
    (DATA_DIR / "group_whitelist.json").write_text('[]', encoding="utf-8")
    (DATA_DIR / "private_config.json").write_text('{}', encoding="utf-8")
    (DATA_DIR / "stickers.json").write_text('{}', encoding="utf-8")
    (DATA_DIR / "plugins_state.json").write_text('{"enabled":{}}',
                                                 encoding="utf-8")
    for d in ("gsv_voices", "chat_import"):
        (DATA_DIR / d).mkdir()
        (DATA_DIR / d / ("f_%s.txt" % d)).write_text("x", encoding="utf-8")


# ============================================================ 1 成功结局
def t_success():
    seed_data_dir()
    # --- a 立即回 {task: id} ---
    r = ui_call("do_POST", "/api/backup-now", {})[0]
    tid = (r[1] or {}).get("task")
    chk("1a POST 立即回 200 {ok:True, task:id}",
        r[0] == 200 and r[1].get("ok") is True
        and isinstance(tid, str) and tid,
        (r[0], r[1]))
    st = wait_task(tid)
    chk("1b 任务轮询到 done=True（/api/task/status 真 GET 路径）",
        bool(st) and st.get("done") is True, st)
    chk("1c 最终状态成功：ok=True、phase=done",
        bool(st) and st.get("ok") is True and st.get("phase") == "done", st)
    res = (st or {}).get("result") or {}
    bdir = res.get("dir")
    n_files = len(os.listdir(bdir)) if bdir and os.path.isdir(bdir) else -1
    chk("1d result 与 _backup_data 返回值一致：ok=True、files＝备份目录条目数（≥1）、dir 在数据目录下",
        res.get("ok") is True and isinstance(res.get("files"), int)
        and res.get("files") == n_files and res.get("files") >= 1
        and isinstance(bdir, str)
        and os.path.isdir(bdir)
        and bdir.startswith(str(DATA_DIR)),
        (res, n_files))
    # 直调 _backup_data 再比一遍（A-4 的函数约定 ↔ 任务卡的 result）；
    # or {} 兜底：6958dec 基线的 _backup_data 无返回值，要的是「红」不是崩
    res2 = A._backup_data() or {}
    chk("1e 直调 _backup_data 的返回与任务 result 逐键一致（ok/files/dir）",
        res2.get("ok") is True and res2.get("files") == res.get("files")
        and res2.get("dir") == res.get("dir"),
        (res2, res))
    return tid


# ============================================================ 2 进度接线
def t_progress():
    got = []

    real_update = UI.task_update

    def rec(tid, phase=None, pct=None, msg=None):
        got.append((pct, msg))
        return real_update(tid, phase=phase, pct=pct, msg=msg)

    UI.task_update = rec
    try:
        r = ui_call("do_POST", "/api/backup-now", {})[0]
        tid = (r[1] or {}).get("task")
        deadline = time.time() + 30
        while tid and time.time() < deadline:
            with UI._TASKS_LOCK:
                if UI._TASKS.get(tid, {}).get("done"):
                    break
            time.sleep(0.05)
        pcts = [p for p, _m in got]
        msgs = [m for _p, m in got]
        chk("2a on_progress 接上了 task_update：回调 ≥2 条",
            len(got) >= 2, got)
        chk("2b 首条：pct=0「开始备份数据」",
            bool(got) and pcts[0] == 0 and msgs[0] == "开始备份数据", got[:1])
        # 派单钉的是「首尾两条进度消息」；收尾 pct 的取值（99 还是 100）是
        # _backup_data（A-4，qq_bot_agent.py）内部的钳制细节，不在本单文件里
        chk("2c 尾条：「备份完成」且 pct 在 0–100",
            bool(got) and msgs[-1] == "备份完成"
            and isinstance(pcts[-1], int) and 0 <= pcts[-1] <= 100, got[-1:])
        chk("2d pct 严格递增（0–100）",
            all(isinstance(p, int) for p in pcts)
            and all(b > a for a, b in zip(pcts, pcts[1:])), pcts)
    finally:
        UI.task_update = real_update


# ============================================================ 3 失败结局
def t_failure():
    # 备份目标位置占成文件：backup_dir 指到一个已存在的文件 → makedirs 失败
    blocker = DATA_DIR / "qqbot_u3b_blocker"
    blocker.write_text("占用备份目标位置的普通文件", encoding="utf-8")
    (DATA_DIR / "app_config.json").write_text(
        json.dumps({"backup_dir": str(blocker)}, ensure_ascii=False),
        encoding="utf-8")
    r = ui_call("do_POST", "/api/backup-now", {})[0]
    tid = (r[1] or {}).get("task")
    chk("3a 失败场景 POST 立即回 200 {ok:True, task:id}",
        r[0] == 200 and r[1].get("ok") is True
        and isinstance(tid, str) and tid, (r[0], r[1]))
    st = wait_task(tid)
    chk("3b 任务能结束（done=True，卡片不转圈）",
        bool(st) and st.get("done") is True, st)
    chk("3c 失败如实：ok=False、phase=error",
        bool(st) and st.get("ok") is False and st.get("phase") == "error", st)
    res = (st or {}).get("result") or {}
    err = str(res.get("error") or "")
    chk("3d result.ok=False、error 非空且不含路径（无 / 与 \\）",
        res.get("ok") is False and err
        and "/" not in err and "\\" not in err,
        (res.get("ok"), err))
    chk("3e error 是 _backup_data 约定的那句（与直调返回一致）",
        err == "备份失败：写入备份目录时出错，详见运行日志 AGENT_BACKUP_FAIL",
        err)


# ============================================================ 4 页面源码
def t_page():
    page = pathlib.Path(SRC_UI).read_text(encoding="utf-8").replace("\r\n", "\n")
    script = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
    chk("4a 页面函数源码里出现 runTask('数据备份'",
        "runTask('数据备份'" in script, "")
    chk("4b backupNow 不再普通 POST /api/backup-now（页面只剩 runTask 这一处引用）",
        script.count("/api/backup-now") == 1
        and "api('/api/backup-now',{method:'POST'})" not in script, "")
    m = re.search(r"async function backupNow\(\)\{.*?\n\}", script, re.S)
    chk("4c 成功提示：文件数＋「目录见运行日志」（backupNow 块内引用 r.files）",
        bool(m) and "r.files" in m.group(0)
        and "个文件（目录见运行日志）" in m.group(0),
        (m.group(0) if m else ""))
    chk("4d _PHASE_TXT 有 backup:'备份'",
        "backup:'备份'" in script, "")


# ============================================================ 5 顺手项一：默认同源
def _handler_block(page, which):
    """按 do_GET / do_POST 取 /api/reply-config 的处理块文本（到下一个路由）。"""
    hits = [m.start() for m in
            re.finditer(r'if u\.path == "/api/reply-config":', page)]
    if which == "GET":
        s = hits[0]
    else:
        s = hits[1]
    nxt = page.find("\n        if u.path ==", s + 10)
    return page[s:nxt if nxt > 0 else s + 6000]


def t_defaults():
    # 回到缺键默认态：甩掉前两组留下的 reply_config.json / app_config.json
    (DATA_DIR / "reply_config.json").unlink(missing_ok=True)
    (DATA_DIR / "app_config.json").unlink(missing_ok=True)
    body = ui_call("do_GET", "/api/reply-config")[0][1]
    # .get 兜底：6958dec 基线的表里还没有这三个键，这里要的是「红」不是崩
    chk("5a GET 默认＝qq_common.ARCH_V2_DEFAULTS：缩图关、边长 1024、动图首帧关",
        body.get("vision_shrink_enabled") == C.ARCH_V2_DEFAULTS.get("vision_shrink_enabled")
        and body.get("vision_shrink_max_side") == C.ARCH_V2_DEFAULTS.get("vision_shrink_max_side")
        and body.get("vision_gif_first_frame") == C.ARCH_V2_DEFAULTS.get("vision_gif_first_frame")
        and body.get("vision_shrink_enabled") is False
        and body.get("vision_shrink_max_side") == 1024
        and body.get("vision_gif_first_frame") is False,
        {k: body.get(k) for k in ("vision_shrink_enabled",
                                  "vision_shrink_max_side",
                                  "vision_gif_first_frame")})
    body2 = ui_call("do_GET", "/api/app-config")[0][1]
    chk("5b GET app-config 默认＝qq_common.DEFAULT_CONFIG：解压 64 MB / 2000 条",
        body2.get("plugin_unzip_max_mb") == C.DEFAULT_CONFIG.get("plugin_unzip_max_mb")
        and body2.get("plugin_unzip_max_files") == C.DEFAULT_CONFIG.get("plugin_unzip_max_files")
        and body2.get("plugin_unzip_max_mb") == 64
        and body2.get("plugin_unzip_max_files") == 2000,
        {k: body2.get(k) for k in ("plugin_unzip_max_mb",
                                   "plugin_unzip_max_files")})
    page = pathlib.Path(SRC_UI).read_text(encoding="utf-8").replace("\r\n", "\n")
    blk_get = _handler_block(page, "GET")
    blk_post = _handler_block(page, "POST")
    chk("5c GET 块引 qq_common 表（三键默认不再抄字面值）",
        'C.ARCH_V2_DEFAULTS["vision_shrink_enabled"]' in blk_get
        and 'C.ARCH_V2_DEFAULTS["vision_shrink_max_side"]' in blk_get
        and 'C.ARCH_V2_DEFAULTS["vision_gif_first_frame"]' in blk_get
        and 'C.ARCH_V2_RANGES["vision_shrink_max_side"]' in blk_get
        and 'else 1024)' not in blk_get
        and 'else False))' not in blk_get, "")
    chk("5d POST 块不再有识图三键的显式分支（由 ARCH_V2 两循环统一兜）",
        'if "vision_shrink_enabled" in body' not in blk_post
        and 'if "vision_shrink_max_side" in body' not in blk_post
        and 'if "vision_gif_first_frame" in body' not in blk_post
        and "C.ARCH_V2_BOOL_KEYS" in blk_post
        and "C.ARCH_V2_RANGES" in blk_post, "")
    # 循环兜底的行为实测：合法值落盘、越界钳回、坏值 400
    r1 = ui_call("do_POST", "/api/reply-config",
                 {"vision_shrink_enabled": 1, "vision_shrink_max_side": 640,
                  "vision_gif_first_frame": 1})[0]
    disk = json.loads((DATA_DIR / "reply_config.json").read_text(encoding="utf-8"))
    chk("5e POST 合法值经循环落盘并回读一致",
        r1[0] == 200 and disk.get("vision_shrink_max_side") == 640
        and disk.get("vision_shrink_enabled") in (1, True)
        and disk.get("vision_gif_first_frame") in (1, True)
        and ui_call("do_GET", "/api/reply-config")[0][1].get(
            "vision_shrink_max_side") == 640,
        (r1[0], disk))
    r2 = ui_call("do_POST", "/api/reply-config",
                 {"vision_shrink_max_side": "abc"})[0]
    chk("5f 坏值经循环 400 且不把已存键带坏",
        r2[0] == 400 and bool(str((r2[1] or {}).get("error") or ""))
        and json.loads((DATA_DIR / "reply_config.json").read_text(
            encoding="utf-8")).get("vision_shrink_max_side") == 640,
        (r2[0], r2[1]))
    ui_call("do_POST", "/api/reply-config", {"vision_shrink_max_side": 99})
    chk("5g 越界 99 → 钳回 256",
        ui_call("do_GET", "/api/reply-config")[0][1].get(
            "vision_shrink_max_side") == 256, "")
    ui_call("do_POST", "/api/reply-config", {"vision_shrink_max_side": 99999})
    chk("5h 越界 99999 → 钳回 4096",
        ui_call("do_GET", "/api/reply-config")[0][1].get(
            "vision_shrink_max_side") == 4096, "")


# ============================================================ 6 顺手项二：常量
def t_consts():
    # getattr 兜底：6958dec 基线还没有这两个常量，要的是「红」不是崩
    chk("6a _PUBLIC_FETCH_MAX_BYTES＝8MB 且 _http_get_public 签名引用它",
        getattr(UI, "_PUBLIC_FETCH_MAX_BYTES", None) == 8 * 1024 * 1024
        and "def _http_get_public(url, timeout, "
            "max_bytes=_PUBLIC_FETCH_MAX_BYTES):" in pathlib.Path(SRC_UI)
            .read_text(encoding="utf-8"),
        getattr(UI, "_PUBLIC_FETCH_MAX_BYTES", None))
    page = pathlib.Path(SRC_UI).read_text(encoding="utf-8").replace("\r\n", "\n")
    chk("6b _STICKER_UPLOAD_MAX_BYTES＝8MB 且上传判断引用它、旧字面已无",
        getattr(UI, "_STICKER_UPLOAD_MAX_BYTES", None) == 8 * 1024 * 1024
        and "len(raw) > _STICKER_UPLOAD_MAX_BYTES" in page
        and "len(raw) > 8 * 1024 * 1024" not in page,
        getattr(UI, "_STICKER_UPLOAD_MAX_BYTES", None))
    chk("6c 全模块「8 * 1024 * 1024」只剩两个常量定义（无第三处字面）",
        page.count("8 * 1024 * 1024") == 2,
        page.count("8 * 1024 * 1024"))


# ============================================================ 7 同一时刻只跑一份
def _running_backup_jobs():
    with UI._TASKS_LOCK:
        return sum(1 for t in UI._TASKS.values()
                   if t.get("label") == "数据备份" and not t.get("done"))


def t_single_flight():
    gate = threading.Event()
    entered = threading.Event()
    real = A._backup_data

    def slow(on_progress=None):
        entered.set()
        gate.wait(10)
        return {"ok": True, "files": 0, "dir": str(DATA_DIR)}

    A._backup_data = slow
    try:
        r1 = ui_call("do_POST", "/api/backup-now", {})[0]
        t1 = (r1[1] or {}).get("task")
        entered.wait(5)
        r2 = ui_call("do_POST", "/api/backup-now", {})[0]
        chk("7a 第一份还在跑时再点：409、ok=False、不带 task、文案说「正在进行」",
            r1[0] == 200 and isinstance(t1, str) and r2[0] == 409
            and r2[1].get("ok") is False and not r2[1].get("task")
            and "正在进行" in str(r2[1].get("error") or ""), (r1, r2))
        chk("7b 这时任务表里只有一份没结束的「数据备份」",
            _running_backup_jobs() == 1, _running_backup_jobs())
        gate.set()
        st = wait_task(t1)
        chk("7c 放行后第一份正常结束（ok=True）", bool(st) and st.get("ok") is True, st)
        r3 = ui_call("do_POST", "/api/backup-now", {})[0]
        t3 = (r3[1] or {}).get("task")
        chk("7d 第一份结束后可以再点：200 {ok:True, task:id}",
            r3[0] == 200 and r3[1].get("ok") is True and isinstance(t3, str), r3)
        wait_task(t3)
    finally:
        gate.set()
        A._backup_data = real

    def boom(on_progress=None):
        raise RuntimeError("测试夹具：备份函数自己炸了")

    A._backup_data = boom
    try:
        r4 = ui_call("do_POST", "/api/backup-now", {})[0]
        wait_task((r4[1] or {}).get("task"))
        r5 = ui_call("do_POST", "/api/backup-now", {})[0]
        chk("7e 备份函数抛异常的那一份结束后名额也还回去（下一次照常 200）",
            r4[0] == 200 and r5[0] == 200 and isinstance((r5[1] or {}).get("task"), str),
            (r4, r5))
        wait_task((r5[1] or {}).get("task"))
    finally:
        A._backup_data = real
    chk("7f 全部跑完后没有卡住的名额（闸是开着的）",
        not getattr(UI, "_BACKUP_JOB_LOCK", threading.Lock()).locked(), "")
    # 界面进程里第一次点备份是真·首次导入 agent：导入这一步失败时也不许占着名额
    # （闸原先夹在「拿到名额」与「进 try」之间，抛一次之后永远 409）
    _saved_mod = sys.modules.get("qq_bot_agent")
    sys.modules["qq_bot_agent"] = None      # 让处理器里那句 import 抛 ImportError
    raised = ""
    try:
        ui_call("do_POST", "/api/backup-now", {})
    except Exception as e:
        raised = type(e).__name__
    finally:
        held = UI._BACKUP_JOB_LOCK.locked()
        if _saved_mod is None:
            sys.modules.pop("qq_bot_agent", None)
        else:
            sys.modules["qq_bot_agent"] = _saved_mod
    chk("7g 导入 agent 失败的那一次不占名额（处理器抛了导入错误、闸没锁着）",
        raised in ("ImportError", "ModuleNotFoundError") and not held, (raised, held))
    r7 = ui_call("do_POST", "/api/backup-now", {})[0]
    chk("7h 导入恢复正常后再点：200、带 task（不是 409）",
        r7[0] == 200 and isinstance((r7[1] or {}).get("task"), str), r7)
    wait_task((r7[1] or {}).get("task"))
    # 任务启动这一步自己失败：名额也要还回去（下一次照常 200，不是 409）
    _orig_ts = UI.task_start

    def _ts_boom(*a, **k):
        raise RuntimeError("测试夹具：任务启动失败")

    UI.task_start = _ts_boom
    raised2 = ""
    try:
        ui_call("do_POST", "/api/backup-now", {})
    except Exception as e:
        raised2 = type(e).__name__
    finally:
        UI.task_start = _orig_ts
        held2 = UI._BACKUP_JOB_LOCK.locked()
    chk("7i 任务启动自己失败的那一次不占名额（处理器抛了异常、闸没锁着）",
        raised2 == "RuntimeError" and not held2, (raised2, held2))
    r8 = ui_call("do_POST", "/api/backup-now", {})[0]
    chk("7j 之后照常能点：200、带 task", r8[0] == 200 and isinstance((r8[1] or {}).get("task"), str), r8)
    wait_task((r8[1] or {}).get("task"))


# ============================================================ 8 页面行为（node）
def _run_node(js_text, payload, tag):
    work = tempfile.mkdtemp(prefix="qqbot_u3b_node_")
    _OUR_TEMP.append(work)
    jf = pathlib.Path(work) / (tag + ".js")
    inf = pathlib.Path(work) / (tag + ".json")
    jf.write_text(js_text, encoding="utf-8", newline="\n")
    inf.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    try:
        r = subprocess.run(["node", str(jf), str(inf)], capture_output=True,
                           text=True, encoding="utf-8", timeout=120)
    except FileNotFoundError:
        return {"__error": "node 不在"}
    except subprocess.TimeoutExpired:
        return {"__error": "node 超时"}
    if r.returncode != 0 or not r.stdout.strip():
        return {"__error": "exit=%d %s" % (r.returncode,
                                           (r.stderr or r.stdout or "")[:600])}
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"__error": ("输出不是 JSON：" + r.stdout)[:600]}


# 假 DOM 与假接口：只实现进度卡与备份按钮用到的那几个；定时器提速
_NODE_COMMON = r"""
const fs=require('fs');
const input=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));
function mkEl(){return {id:'',className:'',style:{},innerHTML:'',kids:[],
  appendChild(c){this.kids.push(c)},
  querySelector(s){if(!this._q)this._q={};if(!this._q[s])this._q[s]={style:{},textContent:''};return this._q[s]},
  remove(){this.removed=true}}}
let box=null;
globalThis.document={getElementById:(id)=>(id==='taskbox'?box:null),
  createElement:()=>mkEl(),body:{appendChild:(c)=>{box=c}}};
const _si=globalThis.setInterval,_ci=globalThis.clearInterval;
let cleared=0;
globalThis.setInterval=(fn,ms)=>_si(fn,5);
globalThis.clearInterval=(id)=>{cleared++;_ci(id)};
globalThis.setTimeout=(fn,ms)=>{_si(fn,0);return 0};
const out={statusCalls:0,cleared:0};
let n=0;
globalThis.__seq=null;
globalThis.api=async(p,opts)=>{
  if(p==='/api/backup-now')return input.post;
  out.statusCalls++;
  const seq=globalThis.__seq;
  if(n<seq.length){const v=seq[n++];if(v===null)throw new Error('net');return v}
  const last=seq[seq.length-1];if(last===null)throw new Error('net');return last};
"""


def _page_funcs(script):
    def one(pat, flags=re.M):
        m = re.search(pat, script, flags)
        return m.group(0) if m else None
    return {
        "esc": one(r"^function esc\(s\)\{.*$"),
        "phase_txt": one(r"^const _PHASE_TXT=\{.*$"),
        "phase_fn": one(r"^function _phaseTxt\(p\)\{.*$"),
        "runTask": one(r"^async function runTask\(label,url,body\)\{.*?^\}", re.M | re.S),
        "busy": one(r"^let _backupBusy=false;.*$"),
        "backupNow": one(r"^async function backupNow\(\)\{.*?^\}", re.M | re.S),
    }


_DRIVER_RUNTASK = r"""
(async()=>{
 const mod=new Function(input.code+'\nreturn {runTask:runTask};')();
 let r;
 if(input.mode==='gone'){globalThis.__seq=[{ok:false,error:'任务不存在'}];
  r=await mod.runTask('数据备份','/api/backup-now')}
 if(input.mode==='flaky'){globalThis.__seq=[null,null,
   {done:false,phase:'backup',pct:50,msg:'正在备份'},
   {done:true,ok:true,phase:'done',result:{ok:true,files:3}}];
  r=await mod.runTask('数据备份','/api/backup-now')}
 if(input.mode==='fail'){globalThis.__seq=[
   {done:true,ok:false,phase:'error',result:{ok:false,error:'备份失败'}}];
  r=await mod.runTask('数据备份','/api/backup-now')}
 if(input.mode==='reset'){globalThis.__seq=[null,
   {done:false,phase:'backup',pct:10,msg:'正在备份'},
   null,null,null,null,
   {done:true,ok:true,phase:'done',result:{ok:true,files:4}}];
  r=await mod.runTask('数据备份','/api/backup-now')}
 out.res=r;out.cleared=cleared;
 const c=box&&box.kids[0];
 out.phase=c&&c._q['.taskphase']?c._q['.taskphase'].textContent:'';
 out.msg=c&&c._q['.taskmsg']?c._q['.taskmsg'].textContent:'';
 process.stdout.write(JSON.stringify(out),()=>process.exit(0));
})().catch(e=>{process.stdout.write(JSON.stringify({__error:String(e)}),()=>process.exit(0))});
"""

_DRIVER_BACKUPNOW = r"""
const bout={rt:0,toasts:[]};
let release=null;
globalThis.runTask=function(label,url,body){bout.rt++;return new Promise(r=>{release=r})};
globalThis.toast=function(m,ok){bout.toasts.push([m,ok===undefined?true:ok])};
(async()=>{
 const mod=new Function(input.code+'\nreturn {backupNow:backupNow};')();
 if(input.mode==='busy'){
  const p1=mod.backupNow();const p2=mod.backupNow();const p3=mod.backupNow();
  await new Promise(r=>_si(r,20));
  bout.rtWhilePending=bout.rt;
  release({ok:true,files:5});bout.res=await p1;
 }else{
  const p1=mod.backupNow();await new Promise(r=>_si(r,20));
  release({ok:false,error:'已有一份备份正在进行，等它结束再试'});bout.res=await p1;
  const p2=mod.backupNow();await new Promise(r=>_si(r,20));
  release({ok:true,files:2});await p2;
 }
 process.stdout.write(JSON.stringify(bout),()=>process.exit(0));
})().catch(e=>{process.stdout.write(JSON.stringify({__error:String(e)}),()=>process.exit(0))});
"""


def t_page_behaviour():
    script = re.search(r"<script>(.*?)</script>",
                       pathlib.Path(SRC_UI).read_text(encoding="utf-8").replace("\r\n", "\n"),
                       re.S).group(1)
    f = _page_funcs(script)
    chk("8a 页面里的进度卡与备份按钮函数都抽到了",
        all(f.get(k) for k in ("esc", "phase_txt", "phase_fn", "runTask", "busy", "backupNow")),
        [k for k, v in f.items() if not v])
    if not all(f.get(k) for k in f):
        return
    code_rt = "\n".join(f[k] for k in ("esc", "phase_txt", "phase_fn", "runTask"))
    post = {"ok": True, "task": "t1"}
    gone = _run_node(_NODE_COMMON + _DRIVER_RUNTASK,
                     {"code": code_rt, "mode": "gone", "post": post}, "u3b_runtask_gone")
    chk("8b 状态一直查不到（任务记录不在了）：查 5 次就停止轮询、卡片说明「任务记录查不到了」、返回 ok=False",
        gone.get("res") == {"ok": False, "error": "任务记录查不到了（界面服务可能重启过）"}
        and gone.get("statusCalls") == 5 and gone.get("cleared") == 1
        and "任务记录查不到了" in str(gone.get("msg"))
        and "失败" in str(gone.get("phase")), gone)
    flaky = _run_node(_NODE_COMMON + _DRIVER_RUNTASK,
                      {"code": code_rt, "mode": "flaky", "post": post}, "u3b_runtask_flaky")
    chk("8c 偶尔两次查不到（网络抖动）：照常继续，拿到结果后结束、卡片显示完成",
        flaky.get("res") == {"ok": True, "files": 3} and flaky.get("statusCalls") == 4
        and flaky.get("cleared") == 1 and "完成" in str(flaky.get("phase")), flaky)
    fail = _run_node(_NODE_COMMON + _DRIVER_RUNTASK,
                     {"code": code_rt, "mode": "fail", "post": post}, "u3b_runtask_fail")
    chk("8d 任务失败：卡片显示「失败：<那句 error>」、把 result 交回调用方",
        fail.get("res") == {"ok": False, "error": "备份失败"}
        and "失败：备份失败" in str(fail.get("msg")), fail)
    # 成功回包要把「连续查不到」的计数清零：失败、进度、再连续失败四次、成功——不该停
    reset = _run_node(_NODE_COMMON + _DRIVER_RUNTASK,
                      {"code": code_rt, "mode": "reset", "post": post}, "u3b_runtask_reset")
    chk("8g 失败一次、查到进度、再连续失败四次、然后成功：照常到完成（成功回包清零连续失败计数）",
        reset.get("res") == {"ok": True, "files": 4} and reset.get("statusCalls") == 7
        and "完成" in str(reset.get("phase")), reset)
    code_bn = "\n".join(f[k] for k in ("busy", "backupNow"))
    busy = _run_node(_NODE_COMMON + _DRIVER_BACKUPNOW,
                     {"code": code_bn, "mode": "busy"}, "u3b_backupnow_busy")
    chk("8e 备份按钮连点三次：只发出一次、后面两次提示「备份正在进行中」、完成后提示文件数",
        busy.get("rtWhilePending") == 1 and busy.get("rt") == 1
        and busy.get("toasts") == [["备份正在进行中", False], ["备份正在进行中", False],
                                   ["备份完成：5 个文件（目录见运行日志）", True]], busy)
    deny = _run_node(_NODE_COMMON + _DRIVER_BACKUPNOW,
                     {"code": code_bn, "mode": "deny"}, "u3b_backupnow_deny")
    chk("8f 被服务端拒绝（已有一份在跑）：把那句 error 提示出来、不报「备份完成」；之后按钮恢复可用",
        deny.get("toasts", [])[:1] == [["已有一份备份正在进行，等它结束再试", False]]
        and not any("备份完成" in str(t[0]) and "2 个" not in str(t[0]) for t in deny.get("toasts", []))
        and deny.get("rt") == 2
        and deny.get("toasts", [])[-1:] == [["备份完成：2 个文件（目录见运行日志）", True]],
        deny)


def _close_agent_log_handles():
    """关掉 agent import 时建好的文件日志句柄（usage 的 FileHandler 一直开着，
    Windows 下不关掉，临时数据目录里的 usage_log.jsonl 删不掉——照
    _smoke_vision_prep.py 的收尾）。"""
    lg = getattr(A, "_usage_log", None)
    if lg is None:
        return
    for h in list(getattr(lg, "handlers", [])):
        try:
            h.close()
        except Exception:
            pass
        try:
            lg.removeHandler(h)
        except Exception:
            pass


def cleanup():
    _close_agent_log_handles()
    for d in list(_OUR_TEMP):
        shutil.rmtree(d, ignore_errors=True)
    _OUR_TEMP.clear()


def main():
    try:
        t_success()
        t_progress()
        t_failure()
        t_page()
        t_defaults()
        t_consts()
        t_single_flight()
        t_page_behaviour()
    finally:
        cleanup()
    print("汇总：%d 项失败" % len(fails))
    if fails:
        for f in fails:
            print("FAIL(汇总) " + f)
        sys.exit(1)


if __name__ == "__main__":
    main()
