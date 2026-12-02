# -*- coding: utf-8 -*-
"""_smoke_cfg_fresh.py — 配置热加载「刚写完不信签名」窗口（Z-35，2026-12-01）冒烟。

背景：daemon 侧各配置热加载按 file_sig（mtime_ns+size）判变化。同一文件、
同样字节数、同一时间戳刻度内连写两次，签名不变，读进程要等下一次改动才
看得到新值（2026-11-29 回归偶发红的根因）。修法：文件的修改时间在最近
约 100 毫秒内时，file_sig 返回的签名追加一维每次调用递增的序号——窗口内
连续两次调用必不同（调用方判「变了」→ 重读），窗口外与旧实现逐字一致。
管理台 load_json_const 无缓存、每次读盘：本单一字不改，只钉「同尺寸连写
两次立刻读拿到新值」的回归。

测试不依赖文件系统时间分辨率：窗口内用 qq_daemon._fs_now() 打桩成「文件
修改时刻 + 50 毫秒」来造；「同尺寸同刻度连写两次」把 os.stat 的 mtime 冻结
在同一刻度（size 取真实值，两次写入内容等长）；窗口外用真实时间。

隔离：QQBOT_DATA_DIR 指向 tempfile.mkdtemp()（import 被测模块之前），全部
读写只在临时目录；不起服务、不碰生产端口与生产数据目录，跑完删除临时目录。

用法：PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8 python BOT_REPORTS/_smoke_cfg_fresh.py
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time

_TMP = tempfile.mkdtemp(prefix="qqbot_cfgfresh_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_daemon as D  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_admin_ui as U  # noqa: E402

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra)[:200] if extra else ""))
    if not cond:
        fails.append(name)


WORK = pathlib.Path(_TMP)
P = WORK / "probe_sig.json"
V1 = json.dumps({"v": "aaaa"}, ensure_ascii=False)
V2 = json.dumps({"v": "bbbb"}, ensure_ascii=False)   # 与 V1 同样字节数

REAL_FS_NOW = D._fs_now
REAL_OS_STAT = D.os.stat

try:
    # ---- 甲1 窗口外：签名稳定、与旧实现逐字一致（调用方契约：相等 → 命中缓存不重读盘）
    P.write_text(V1, encoding="utf-8")
    time.sleep(0.15)   # 放凉出窗（真实时间）
    st = os.stat(str(P))
    s1, s2 = D.file_sig(str(P)), D.file_sig(str(P))
    chk("甲1 窗口外：连续两次签名相等且 = (mtime_ns, size) 两元组（调用方命中缓存不读盘）",
        s1 == s2 == (st.st_mtime_ns, st.st_size) and len(s1) == 2, (s1, s2))

    # ---- 甲2 窗口内（_fs_now 打桩成修改时刻+50ms）：连续两次签名必不同
    st0 = os.stat(str(P))
    D._fs_now = lambda: st0.st_mtime + 0.05
    w1, w2 = D.file_sig(str(P)), D.file_sig(str(P))
    chk("甲2 窗口内：连续两次签名不同且都带序号维（调用方判「变了」→ 重读）",
        w1 != w2 and len(w1) == 3 and len(w2) == 3
        and w1[:2] == w2[:2] == (st0.st_mtime_ns, st0.st_size), (w1, w2))
    D._fs_now = REAL_FS_NOW

    # ---- 甲3 同尺寸、同一时间戳刻度连写两次（冻结 mtime，不依赖文件系统分辨率）
    P.write_text(V1, encoding="utf-8")
    frozen = os.stat(str(P))
    FROZEN_NS = frozen.st_mtime_ns

    class _FrozenStat(object):
        """真实 stat 替身：mtime 冻在同一刻度（模拟同刻度连写），size 用真实值。"""

        def __init__(self, real):
            self.st_mtime_ns = FROZEN_NS
            self.st_mtime = FROZEN_NS / 1e9
            self.st_size = real.st_size

    def fake_stat(path, *a, **k):
        stt = REAL_OS_STAT(path, *a, **k)
        return _FrozenStat(stt) if str(path) == str(P) else stt

    D.os.stat = fake_stat
    D._fs_now = lambda: FROZEN_NS / 1e9 + 0.05
    try:
        sig_a = D.file_sig(str(P))
        P.write_text(V2, encoding="utf-8")   # 同样字节数、同一冻结刻度的第二次写
        sig_b = D.file_sig(str(P))
        chk("甲3 同尺寸同刻度连写两次：第二次写完签名即不同（调用方必重读）",
            sig_a != sig_b and sig_a[:2] == sig_b[:2] == (FROZEN_NS, len(V2.encode("utf-8"))),
            (sig_a, sig_b))
    finally:
        D.os.stat = REAL_OS_STAT
        D._fs_now = REAL_FS_NOW
    chk("甲3b 第二次写入后立刻直接读盘拿到的是新值",
        json.loads(P.read_text(encoding="utf-8")) == {"v": "bbbb"}, "")

    # ---- 甲4 出窗后回到稳定两元组；甲5 文件不存在 → None
    time.sleep(0.15)
    st1 = os.stat(str(P))
    s3, s4 = D.file_sig(str(P)), D.file_sig(str(P))
    chk("甲4 出窗后签名回到稳定两元组（与改前实现逐字一致）",
        s3 == s4 == (st1.st_mtime_ns, st1.st_size) and len(s3) == 2, (s3, s4))
    chk("甲5 文件不存在 → None", D.file_sig(str(WORK / "nope.json")) is None, "")

    # ---- 乙 管理台 load_json_const（无缓存、每次读盘；按裁决一字不改，钉回归）
    Q = WORK / "probe_admin.json"
    Q.write_text(V1, encoding="utf-8")
    Q.write_text(V2, encoding="utf-8")   # 同尺寸连写两次
    chk("乙1 同尺寸连写两次后立刻读拿到的是新值",
        U.load_json_const(str(Q), None) == {"v": "bbbb"},
        U.load_json_const(str(Q), None))
    chk("乙2 文件不存在回 default", U.load_json_const(str(WORK / "nope2.json"), {"d": 1}) == {"d": 1}, "")
    BAD = WORK / "probe_bad.json"
    BAD.write_text("{oops", encoding="utf-8")
    chk("乙3 坏 JSON 回 default", U.load_json_const(str(BAD), {}) == {}, "")
finally:
    D._fs_now = REAL_FS_NOW
    D.os.stat = REAL_OS_STAT
    shutil.rmtree(_TMP, ignore_errors=True)
    print("临时目录已删:", not pathlib.Path(_TMP).exists())

print()
print("失败 %d 项" % len(fails) if fails else "全部通过 ✓")
sys.exit(1 if fails else 0)
