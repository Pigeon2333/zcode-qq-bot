# -*- coding: utf-8 -*-
"""冒烟：A1-2 表情补号并发（读-改-整份写）加锁 + A4-6 sticker_menu_cap 0 哨兵
收拢后的行为守卫。

A1-2 背景：`_sticker_data_backfilled`（聊天热路径 sticker_menu / sticker_lookup
与管理台 GET /api/stickers 共用入口）对 stickers.json 是读-改-整份写。修复＝在
`_sticker_backfill_ids` 的写支加模块级线程锁：锁内 直读磁盘最新 stickers.json →
把同一确定性补号规则应用到最新内容 → 整份写回；纯计算（对快照的补号、改调用方
dict）照旧在锁外；没有缺号条目（不写盘）时根本不进锁。

用例：
  S1 不丢写：线程 T1 卡在读点（等测试放行）期间，测试往文件追加一条缺 id 新条目
     （模拟另一进程入库），T2 走完整一路补号写盘，然后放行 T1——T1 的写必须基于
     锁内重读的最新文件，不能把 T2/追加的条目整份覆盖丢掉（基线＝T1 拿旧快照整份
     写回，新条目丢失）。同时断言终态不重号、next_id 不回退、两路返回的 dict 各自
     补上了整数 id（行为不变）。
  S2 写不重叠：强制两路各自拿独立快照（绕过缓存，模拟缓存失效的最坏情形）、写侧
     加 50ms 停留，两路同时补号——STICKERS_PATH 的写必须零重叠（锁串行化）；
     终态内容正确。
  S3 并发内容守卫：6 路（独立快照）同时对 6 个池补号，终态每池 id 唯一、条目
     不丢、next_id 正确、文件可解析。
  C 组（A4-6 行为守卫，纯重构无行为变化，两版都应全绿）：sticker_menu_cap 的
     None/布尔/int()失败/负数 → 0，12.5 → 12、"20" → 20、300 → 200。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录；零联网、零真实
执行。跑完删临时目录。
用法：python BOT_REPORTS/_smoke_sticker_backfill_lock.py
      被测脚本目录默认是仓库的 plugins/qq-bot/scripts；设环境变量
      QQBOT_SMOKE_SCRIPTS 可指到另一份源码（如快照目录），同一份用例对快照跑
      RED、对工作区跑 GREEN。
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = (os.environ.get("QQBOT_SMOKE_SCRIPTS")
               or os.path.join(_REPO, "plugins", "qq-bot", "scripts"))
if not os.path.isdir(SCRIPTS_DIR):
    print("FAIL 环境 被测脚本目录不存在：%r" % SCRIPTS_DIR)
    sys.exit(2)
sys.path.insert(0, os.path.join(_REPO, "plugins", "qq-bot", "scripts"))
sys.path.insert(0, SCRIPTS_DIR)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_stkbf_iso_")
os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:200] if extra else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)


def _cleanup_iso_dir():
    for _h in list(A._usage_log.handlers):
        try:
            _h.close()
        except Exception:
            pass
        A._usage_log.removeHandler(_h)
    shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)
    if os.path.isdir(_SMOKE_OWN_DATA_DIR):
        print("FAIL 收尾 隔离目录没能删净 %s" % _SMOKE_OWN_DATA_DIR)
        return False
    return True


ALOG = []
A.out = lambda line: ALOG.append(str(line))
A.log_usage = lambda *x, **k: None
A._log_context_dump = lambda *x, **k: None

SP = A.STICKERS_PATH


def clear_sp_cache():
    """模拟任一合法的缓存失效（写侧 write_const 本来就会做这件事）。"""
    with A._JSON_CACHE_LOCK:
        A._JSON_CACHE["sig"].pop(SP, None)
        A._JSON_CACHE["val"].pop(SP, None)


def seed_sp(data):
    pathlib.Path(SP).write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    clear_sp_cache()


def read_sp():
    try:
        with open(SP, "r", encoding="utf-8") as f:
            return json.loads(f.read() or "{}")
    except (OSError, ValueError):
        return None


# ---- 被测函数打点：读侧（首读停等 / 强制独立快照）与写侧（重叠计数 / 停留）----

_LOAD = {"stall_first": False, "fresh_all": False, "n_normal": 0,
         "evt_first": threading.Event(), "go": threading.Event(),
         "timed_out": False}
_REAL_LOAD = A.load_json_const


def _wrap_load(path, default):
    if path == SP:
        st = _LOAD
        st["n_normal"] += 1
        if st["stall_first"] and st["n_normal"] == 1:
            # T1 的入口读：先把真实读做完（T1 拿到旧快照），再停在已到读点，
            # 等测试完成「追加条目 + T2 全程」再放行——复现「拿着旧快照去整份写回」
            _val = _REAL_LOAD(path, default)
            st["evt_first"].set()
            if not st["go"].wait(15):
                st["timed_out"] = True
            return _val
        if st["fresh_all"]:
            # 强制每次都拿独立快照（绕过缓存；模拟缓存频繁失效的最坏情形）——
            # 锁的价值在写侧串行化，读侧共享缓存带来的「碰巧不撞」不作为依赖
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError):
                return default
    return _REAL_LOAD(path, default)


_WRITE = {"sleep": 0.0, "active": 0, "overlaps": 0, "n": 0}
_REAL_WRITE = A.write_const


def _wrap_write(path, text):
    if path == SP:
        w = _WRITE
        w["n"] += 1
        w["active"] += 1
        if w["active"] > 1:
            w["overlaps"] += 1
        try:
            if w["sleep"]:
                threading.Event().wait(w["sleep"])
            return _REAL_WRITE(path, text)
        finally:
            w["active"] -= 1
    return _REAL_WRITE(path, text)


A.load_json_const = _wrap_load
A.write_const = _wrap_write


def run_backfill(results, idx, gate=None):
    if gate is not None:
        gate.wait(5)
    try:
        results[idx] = ("ok", A._sticker_data_backfilled())
    except Exception as exc:
        results[idx] = ("exc", repr(exc))


def ids_of(data, pool):
    pd = (data or {}).get(pool)
    if not isinstance(pd, dict) or not isinstance(pd.get("items"), list):
        return []
    return [it.get("id") for it in pd["items"]
            if isinstance(it, dict) and isinstance(it.get("id"), int)
            and not isinstance(it.get("id"), bool)]


def files_of(data, pool):
    pd = (data or {}).get(pool)
    if not isinstance(pd, dict) or not isinstance(pd.get("items"), list):
        return []
    return sorted(str(it.get("file") or "") for it in pd["items"]
                  if isinstance(it, dict))


def reset_wrappers(**load_kw):
    _LOAD.update({"stall_first": False, "fresh_all": False, "n_normal": 0,
                  "timed_out": False})
    _LOAD["evt_first"].clear()
    _LOAD["go"].clear()
    _LOAD.update(load_kw)
    _WRITE.update({"sleep": 0.0, "active": 0, "overlaps": 0, "n": 0})
    ALOG.clear()


print("INFO 被测脚本目录 %s" % os.path.abspath(SCRIPTS_DIR))

# ============ S1 组·两路补号不丢写（T1 卡读点 + 外部追加 + T2 全程） ============

reset_wrappers(stall_first=True)
seed_sp({"_global": {"items": [{"file": "a.png", "tags": [], "desc": ""}],
                     "next_id": 1}})
_res = {}
_t1 = threading.Thread(target=run_backfill, args=(_res, 1))
_t1.start()
_ok_evt = _LOAD["evt_first"].wait(10)
chk("S1.0 前置：T1 已到达入口读点并被卡住", bool(_ok_evt), _ok_evt)
# 模拟另一进程入库：往文件追加一条缺 id 的 c.png（不经被测进程的任何函数）
_d = read_sp()
_d["_global"]["items"].append({"file": "c.png", "tags": [], "desc": ""})
pathlib.Path(SP).write_text(
    json.dumps(_d, ensure_ascii=False, indent=2) + "\n\n", encoding="utf-8")
clear_sp_cache()
# T2 完整走一路补号（会读到 a+c 并补号写盘）
_t2 = threading.Thread(target=run_backfill, args=(_res, 2))
_t2.start()
_t2.join(15)
chk("S1.0b 前置：T2 已跑完（没卡死）", not _t2.is_alive(), _t2.is_alive())
_LOAD["go"].set()
_t1.join(15)
chk("S1.0c T1 也跑完（没卡死；停等兜底未触发）",
    not _t1.is_alive() and not _LOAD["timed_out"],
    (not _t1.is_alive(), _LOAD["timed_out"]))
_final = read_sp()
chk("S1.1 终态文件里 c.png 还在（T1 的写没有把追加/T2 写的条目整份覆盖丢掉）",
    files_of(_final, "_global") == ["a.png", "c.png"], files_of(_final, "_global"))
_ids = ids_of(_final, "_global")
chk("S1.2 终态不重号（a=1、c=2，整数 id 唯一）",
    sorted(_ids) == [1, 2] and len(set(_ids)) == len(_ids), _ids)
chk("S1.3 next_id 不回退（=3）", (_final or {}).get("_global", {}).get("next_id") == 3,
    (_final or {}).get("_global", {}).get("next_id"))
_r1 = _res.get(1, ("missing", None))[1]
_r2 = _res.get(2, ("missing", None))[1]
chk("S1.4 T1 返回的 dict 里 a.png 有整数 id（对调用方的行为不变）",
    isinstance(_r1, dict) and ids_of(_r1, "_global")[:1] == [1],
    ids_of(_r1, "_global") if isinstance(_r1, dict) else _res.get(1))
chk("S1.5 T2 返回的 dict 里 c.png 有整数 id 且不与 a 重号",
    isinstance(_r2, dict) and sorted(set(ids_of(_r2, "_global"))) == [1, 2],
    ids_of(_r2, "_global") if isinstance(_r2, dict) else _res.get(2))

# ============ S2 组·两路同时写零重叠（锁串行化） ============

reset_wrappers()
_LOAD["fresh_all"] = True
_WRITE["sleep"] = 0.05
seed_sp({"_global": {"items": [{"file": "d.png"}, {"file": "e.png"}],
                     "next_id": 1}})
_res2 = {}
_gate = threading.Event()
_ths = [threading.Thread(target=run_backfill, args=(_res2, i, _gate))
        for i in range(2)]
for _t in _ths:
    _t.start()
_gate.set()
for _t in _ths:
    _t.join(15)
chk("S2.0 两路都跑完（没卡死）", all(not t.is_alive() for t in _ths),
    [t.is_alive() for t in _ths])
chk("S2.1 STICKERS_PATH 写零重叠（两路补号的写被串行化）",
    _WRITE["overlaps"] == 0 and _WRITE["n"] >= 1,
    ("overlaps=%d writes=%d" % (_WRITE["overlaps"], _WRITE["n"])))
_f2 = read_sp()
chk("S2.2 终态内容正确（d=1、e=2、next_id=3、两条都在）",
    sorted(ids_of(_f2, "_global")) == [1, 2]
    and files_of(_f2, "_global") == ["d.png", "e.png"]
    and (_f2 or {}).get("_global", {}).get("next_id") == 3,
    (ids_of(_f2, "_global"), files_of(_f2, "_global")))

# ============ S3 组·6 路并发补号内容守卫 ============

reset_wrappers()
_LOAD["fresh_all"] = True
_seed3 = {}
for _i in range(6):
    _seed3["p%d" % _i] = {"items": [{"file": "p%da.png" % _i},
                                    {"file": "p%db.png" % _i}],
                          "next_id": 1}
seed_sp(_seed3)
_res3 = {}
_gate3 = threading.Event()
_ths3 = [threading.Thread(target=run_backfill, args=(_res3, i, _gate3))
         for i in range(6)]
for _t in _ths3:
    _t.start()
_gate3.set()
for _t in _ths3:
    _t.join(20)
chk("S3.0 六路都跑完（没卡死）", all(not t.is_alive() for t in _ths3),
    [t.is_alive() for t in _ths3])
_f3 = read_sp()
_ok3 = isinstance(_f3, dict)
_bad3 = []
if _ok3:
    for _i in range(6):
        _p = "p%d" % _i
        if sorted(ids_of(_f3, _p)) != [1, 2]:
            _bad3.append((_p, "ids", ids_of(_f3, _p)))
        if files_of(_f3, _p) != ["p%da.png" % _i, "p%db.png" % _i]:
            _bad3.append((_p, "files", files_of(_f3, _p)))
        if _f3.get(_p, {}).get("next_id") != 3:
            _bad3.append((_p, "next_id", _f3.get(_p, {}).get("next_id")))
chk("S3.1 终态每池 id 唯一（1、2）、next_id=3、12 条条目一条不丢、文件可解析",
    _ok3 and not _bad3, _bad3[:3])
chk("S3.2 写零重叠（6 路写全被串行化）",
    _WRITE["overlaps"] == 0 and _WRITE["n"] >= 1,
    ("overlaps=%d writes=%d" % (_WRITE["overlaps"], _WRITE["n"])))

# ============ C 组·A4-6 行为守卫：sticker_menu_cap 口径不变 ============

reset_wrappers()
_RC = A.REPLY_CONFIG_PATH


def _rc_set(v):
    obj = {} if v is None else {"sticker_menu_cap": v}
    pathlib.Path(_RC).write_text(
        json.dumps(obj, ensure_ascii=False) + "\n", encoding="utf-8")
    with A._JSON_CACHE_LOCK:
        A._JSON_CACHE["sig"].pop(_RC, None)
        A._JSON_CACHE["val"].pop(_RC, None)


_cap_cases = [(None, 0), (True, 0), ("abc", 0), (-5, 0),
              (12.5, 12), ("20", 20), (300, 200)]
for _v, _want in _cap_cases:
    _rc_set(_v)
    chk("C1 sticker_menu_cap(%r) == %d" % (_v, _want),
        A.sticker_menu_cap() == _want, A.sticker_menu_cap())
_rc_set(None)

print()
print(("PASS " if not fails else "FAIL ")
      + "汇总 通过=%d 失败=%d%s" % (n_pass, len(fails),
                                   ("： %s" % fails) if fails else ""))
if not _cleanup_iso_dir():
    fails.append("收尾 隔离目录没能删净")
sys.exit(1 if fails else 0)
