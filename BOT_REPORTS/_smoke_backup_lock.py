# -*- coding: utf-8 -*-
"""冒烟：A4-5 _backup_data 备份跨进程锁（Windows msvcrt 常驻锁文件一字节 +
进程内线程锁）。

背景：agent 的每日备份与管理台「立即备份」（ui 进程 import qq_bot_agent 后调
_backup_data）可能同时写同一个备份目录，此前只有 ui 侧的进程内单飞闸，没有
跨进程锁。修复＝_backup_data 内：进程内线程锁包全程；其内再拿跨进程锁
（DATA_DIR/backups/.backup.lock 一个字节，msvcrt.locking LK_NBLCK 轮询等待，
上限 _BACKUP_LOCK_WAIT=600 秒；进程退出系统自动释放，不留死锁）；拿不到锁
超时按既有方式返回 {"ok": False, "error": "另一个备份正在进行，请稍后再试"}。
备份内容、目录命名、返回值（成功路径）都不变。非 Windows（无 msvcrt）退化为
只有线程锁（本机 win32，该分支行为不在本冒烟覆盖，见回报）。

用例：
  T 组·进程内线程锁：两线程同时跑 _backup_data（copy2 打点加 350ms 停留），
     两路的复制时段零重叠；第二路确实等过（它在线程 1 未结束时已进入）；
     备份结果与既有行为一致（ok/files/dir）。
  X 组·真两进程互斥：子进程持锁若干秒，另一子进程短等待拿锁 → 超时失败；
     持锁者释放后重试（长等待）→ 成功。
  K 组·进程退出自动释放：杀掉持锁的子进程（不释放），另一子进程能在
     8 秒内拿到锁（系统在进程退出时关句柄释放字节锁）。
  R 组·超时报错走既有返回形状：子进程持锁期间，主进程 _backup_data
     （_BACKUP_LOCK_WAIT 调短）返回 {"ok": False, "error": "另一个备份正在
     进行，请稍后再试"}，并记 AGENT_BACKUP_FAIL 日志。

隔离：QQBOT_DATA_DIR 指到一次性临时目录（主进程与所有子进程同一目录）；
零联网；跑完删临时目录与子进程。总时长 <30 秒。
用法：python BOT_REPORTS/_smoke_backup_lock.py
      被测脚本目录默认是仓库的 plugins/qq-bot/scripts；设环境变量
      QQBOT_SMOKE_SCRIPTS 可指到另一份源码（如快照目录）。
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = (os.environ.get("QQBOT_SMOKE_SCRIPTS")
               or os.path.join(_REPO, "plugins", "qq-bot", "scripts"))
if not os.path.isdir(SCRIPTS_DIR):
    print("FAIL 环境 被测脚本目录不存在：%r" % SCRIPTS_DIR)
    sys.exit(2)
sys.path.insert(0, os.path.join(_REPO, "plugins", "qq-bot", "scripts"))
sys.path.insert(0, SCRIPTS_DIR)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_bkplock_iso_")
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


ALOG = []
A.out = lambda line: ALOG.append(str(line))
A.log_usage = lambda *x, **k: None
A._log_context_dump = lambda *x, **k: None

DATA_DIR = A.DATA_DIR
LOCK_PATH = os.path.join(DATA_DIR, "backups", ".backup.lock")
_HAS_LOCK = (hasattr(A, "_backup_lock_acquire")
             and hasattr(A, "_backup_lock_release")
             and hasattr(A, "_BACKUP_LOCK_WAIT"))

for _f in ("reply_config.json", "stickers.json"):
    pathlib.Path(os.path.join(DATA_DIR, _f)).write_text(
        json.dumps({"smoke": _f}, ensure_ascii=False), encoding="utf-8")
pathlib.Path(os.path.join(DATA_DIR, "memory_stream.jsonl")).write_text(
    '{"smoke":1}\n', encoding="utf-8")

_SUB_SCRIPT = r'''
import json, os, sys, time
sys.path.insert(0, SCRIPTS_DIR)
os.environ.setdefault("QQBOT_DATA_DIR", DATA_DIR)
import qq_bot_agent as A
mode, out_path = sys.argv[1], sys.argv[2]
res = {"error": None}
try:
    if mode == "hold":
        fd = A._backup_lock_acquire()
        res["held"] = fd is not None and fd >= 0
        if res["held"]:
            json.dump(res, open(out_path, "w", encoding="utf-8"))
            time.sleep(float(sys.argv[3]))
            A._backup_lock_release(fd)
            res["released"] = True
    elif mode == "tryacquire":
        A._BACKUP_LOCK_WAIT = float(sys.argv[3])
        t0 = time.time()
        fd = A._backup_lock_acquire()
        res["ok"] = fd is not None and fd >= 0
        res["waited"] = round(time.time() - t0, 2)
        if res["ok"]:
            A._backup_lock_release(fd)
except Exception as exc:
    res["error"] = repr(exc)
json.dump(res, open(out_path, "w", encoding="utf-8"))
'''


def _sub_env():
    env = dict(os.environ)
    env["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR
    env["QQBOT_SMOKE_SCRIPTS"] = SCRIPTS_DIR
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _write_sub_script():
    p = os.path.join(_SMOKE_OWN_DATA_DIR, "_bklock_sub.py")
    body = _SUB_SCRIPT.replace("SCRIPTS_DIR", repr(SCRIPTS_DIR)).replace(
        "DATA_DIR", repr(_SMOKE_OWN_DATA_DIR))
    pathlib.Path(p).write_text(body, encoding="utf-8")
    return p


def _wait_marker(path, timeout=8.0):
    dl = time.time() + timeout
    while time.time() < dl:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            time.sleep(0.05)
    return None


def _run_sub(script, mode, out_path, arg=""):
    import subprocess
    cmd = [sys.executable, "-I", script, mode, out_path]
    if arg:
        cmd.append(arg)
    return subprocess.Popen(cmd, env=_sub_env(), cwd=_SMOKE_OWN_DATA_DIR,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


print("INFO 被测脚本目录 %s" % os.path.abspath(SCRIPTS_DIR))
print("INFO 锁文件 %s" % LOCK_PATH)

# ============ T 组·进程内线程锁（两线程并发备份零重叠） ============

_copy_calls = []          # (thread_name, t_start, t_end)
_REAL_COPY2 = shutil.copy2
_shut = {"n": 0}


def _stub_copy2(src, dst, **kw):
    _shut["n"] += 1
    t0 = time.time()
    threading.Event().wait(0.35)          # 拉长复制窗口，基线必然重叠
    try:
        return _REAL_COPY2(src, dst, **kw)
    finally:
        _copy_calls.append((threading.current_thread().name, t0, time.time()))


if not _HAS_LOCK:
    chk("T0 基线缺少 _backup_lock_acquire/_backup_lock_release/_BACKUP_LOCK_WAIT（修复未做）",
        False, "hasattr 全 False")
_t_res = {}
_t_entry = {}
_gate = threading.Event()


def _bk(idx):
    if idx > 0:
        _gate.wait(5)
    _t_entry[idx] = time.time()          # 进入 _backup_data 的时刻
    _t_res[idx] = A._backup_data()


_ths = [threading.Thread(target=_bk, args=(i,), name="bk%d" % i)
        for i in range(2)]
old_copy2 = shutil.copy2
_old_acq = getattr(A, "_backup_lock_acquire", None)
_old_rel = getattr(A, "_backup_lock_release", None)
if _HAS_LOCK:
    # T 组只考进程内线程锁：把跨进程锁桩掉（-1 占位＝非 Windows 退化路径），
    # 否则 Windows 上第二句柄的 LK_NBLCK 轮询会碰巧把线程也串行化，把 M4b 掩住
    A._backup_lock_acquire = lambda: -1
    A._backup_lock_release = lambda fd: None
shutil.copy2 = _stub_copy2
try:
    _ths[0].start()
    time.sleep(0.1)                   # 线程 1 已进备份再放线程 2
    _ths[1].start()
    _gate.set()
    for _t in _ths:
        _t.join(20)
finally:
    shutil.copy2 = old_copy2
    if _HAS_LOCK:
        A._backup_lock_acquire = _old_acq
        A._backup_lock_release = _old_rel
chk("T0b 两路备份线程都跑完（没卡死）",
    all(not t.is_alive() for t in _ths), [t.is_alive() for t in _ths])
chk("T1 两路备份都成功、files 数一致（行为不变）",
    _t_res[0].get("ok") is True and _t_res[1].get("ok") is True
    and _t_res[0].get("files") == _t_res[1].get("files")
    and _t_res[0].get("files", 0) >= 3,
    (_t_res[0], _t_res[1]))
chk("T2 备份目录仍是 DATA_DIR/backups 下按天命名（目录命名不变）",
    os.path.normcase(str(_t_res[0].get("dir") or "")).startswith(
        os.path.normcase(os.path.join(DATA_DIR, "backups") + os.sep))
    and os.path.basename(str(_t_res[0].get("dir") or "")).isdigit(),
    _t_res[0].get("dir"))
_by = {}
for _name, _t0, _t1 in _copy_calls:
    _by.setdefault(_name, []).append((_t0, _t1))
_intervals = {k: (min(x[0] for x in v), max(x[1] for x in v))
              for k, v in _by.items() if v}
_overlap = (len(_intervals) == 2
            and _intervals["bk0"][1] > _intervals["bk1"][0]
            and _intervals["bk1"][1] > _intervals["bk0"][0])
chk("T3 两路复制时段零重叠（进程内线程锁包全程）",
    len(_intervals) == 2 and not _overlap, _intervals)
chk("T4 第二路确实等过（线程 2 在线程 1 复制结束前就已进入备份入口）",
    len(_intervals) == 2
    and 0 < _t_entry.get(1, 9e9) - _t_entry.get(0, 0) < 0.3
    and _t_entry[1] < _intervals["bk0"][1],
    (_t_entry, _intervals))

# ============ X 组·真两进程互斥 ============

_sub = _write_sub_script() if _HAS_LOCK else None
_out1 = os.path.join(_SMOKE_OWN_DATA_DIR, "_m1.json")
_out2 = os.path.join(_SMOKE_OWN_DATA_DIR, "_m2.json")
_out3 = os.path.join(_SMOKE_OWN_DATA_DIR, "_m3.json")
_procs = []

if _HAS_LOCK:
    _p_hold = _run_sub(_sub, "hold", _out1, "2.5")
    _procs.append(_p_hold)
    _m1 = _wait_marker(_out1, 8.0)
    chk("X0 前置：子进程已拿到锁", bool(_m1) and _m1.get("held") is True, _m1)
    chk("X0b 常驻锁文件已由持锁子进程创建", os.path.isfile(LOCK_PATH), LOCK_PATH)
    _p_try = _run_sub(_sub, "tryacquire", _out2, "1.2")
    _procs.append(_p_try)
    _p_try.wait(10)
    _m2 = _wait_marker(_out2, 2.0)
    chk("X1 持锁期间另一进程短等待拿锁：超时失败（互斥）",
        bool(_m2) and _m2.get("ok") is False and not _m2.get("error"),
        _m2)
    _p_try2 = _run_sub(_sub, "tryacquire", _out3, "8")
    _procs.append(_p_try2)
    _p_try2.wait(15)
    _m3 = _wait_marker(_out3, 2.0)
    chk("X2 持锁者释放后，另一进程长等待能拿到（waited≈持锁剩余时长）",
        bool(_m3) and _m3.get("ok") is True and 0.5 <= _m3.get("waited", 0) <= 8,
        _m3)
    _p_hold.wait(15)
else:
    chk("X0 基线：锁帮助函数缺失，两进程用例不成立（修复未做）", False, "skip")

# ============ K 组·杀掉持锁子进程后锁自动释放 ============

if _HAS_LOCK:
    _outk1 = os.path.join(_SMOKE_OWN_DATA_DIR, "_k1.json")
    _outk2 = os.path.join(_SMOKE_OWN_DATA_DIR, "_k2.json")
    _p_hold2 = _run_sub(_sub, "hold", _outk1, "30")
    _procs.append(_p_hold2)
    _mk1 = _wait_marker(_outk1, 8.0)
    chk("K0 前置：子进程已拿到锁（准备被杀）",
        bool(_mk1) and _mk1.get("held") is True, _mk1)
    _p_hold2.kill()
    _p_hold2.wait(10)
    _p_tryk = _run_sub(_sub, "tryacquire", _outk2, "8")
    _procs.append(_p_tryk)
    _p_tryk.wait(15)
    _mk2 = _wait_marker(_outk2, 2.0)
    chk("K1 杀掉持锁子进程后，另一进程 8 秒内拿到锁（进程退出自动释放）",
        bool(_mk2) and _mk2.get("ok") is True, _mk2)
else:
    chk("K0 基线：锁帮助函数缺失（修复未做）", False, "skip")

# ============ R 组·超时报错走既有返回形状 ============

if _HAS_LOCK:
    _out1b = os.path.join(_SMOKE_OWN_DATA_DIR, "_m1b.json")
    _p_hold3 = _run_sub(_sub, "hold", _out1b, "3.0")
    _procs.append(_p_hold3)
    _mk1b = _wait_marker(_out1b, 8.0)
    chk("R0 前置：子进程已拿到锁", bool(_mk1b) and _mk1b.get("held") is True, _mk1b)
    ALOG.clear()
    _old_wait = A._BACKUP_LOCK_WAIT
    A._BACKUP_LOCK_WAIT = 1.0
    try:
        _res = A._backup_data()
    finally:
        A._BACKUP_LOCK_WAIT = _old_wait
    chk("R1 拿不到跨进程锁：按既有方式返回 {ok: False, error: 另一个备份正在进行…}",
        _res.get("ok") is False
        and "另一个备份正在进行" in str(_res.get("error") or "")
        and "路径" not in str(_res.get("error") or ""),
        _res)
    chk("R2 记 AGENT_BACKUP_FAIL 日志", bool([l for l in ALOG
                                             if "AGENT_BACKUP_FAIL" in l]),
        [l[:80] for l in ALOG if "AGENT_BACKUP_FAIL" in l])
    _p_hold3.wait(10)
    chk("R3 持锁子进程正常退出（无残留）", _p_hold3.poll() is not None,
        _p_hold3.poll())
    # R4（独立审查补）：超时路径返回 None 后 fd 必须已 close——本进程若还留着
    # 锁文件句柄，Windows 上对它的原子改名会失败（此时持锁子进程已退出，改名
    # 被拒只能是本进程残留句柄）。探针：把锁文件改走再改回。
    _probe_ok = False
    _probe_err = ""
    if os.path.isfile(LOCK_PATH):
        _probe_tmp = LOCK_PATH + ".probe"
        try:
            os.replace(LOCK_PATH, _probe_tmp)
            try:
                os.replace(_probe_tmp, LOCK_PATH)
                _probe_ok = True
            except OSError as _e:
                _probe_err = "改回失败 %r" % _e
                try:
                    os.replace(_probe_tmp, LOCK_PATH)
                except OSError:
                    pass
        except OSError as _e:
            _probe_err = "改名被拒（本进程还开着锁文件？）%r" % _e
    else:
        _probe_err = "锁文件不存在"
    chk("R4 超时路径不留在本进程的锁文件句柄（fd 已 close，锁文件可原子改名）",
        _probe_ok, _probe_err)
else:
    chk("R0 基线：锁帮助函数缺失（修复未做）", False, "skip")

# ============ 收尾：进程与目录 ============

for _p in _procs:
    try:
        if _p.poll() is None:
            _p.kill()
        _p.wait(5)
    except Exception:
        pass
_alive = [p.pid for p in _procs if p.poll() is None]
chk("Z1 冒烟自己的子进程全部收干净（按记下的句柄核对，不是按前缀扫）",
    not _alive, _alive)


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


print()
print(("PASS " if not fails else "FAIL ")
      + "汇总 通过=%d 失败=%d%s" % (n_pass, len(fails),
                                   ("： %s" % fails) if fails else ""))
if not _cleanup_iso_dir():
    fails.append("收尾 隔离目录没能删净")
sys.exit(1 if fails else 0)
