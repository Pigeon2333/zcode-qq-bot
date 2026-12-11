# -*- coding: utf-8 -*-
"""冒烟：取图限频上限可设置（risk_limit_image_fetch_per_min / per_day，0.5.25）。

覆盖（派单 A1 + 主会话补充两条）：
  L1  缺键 = 默认 10/150：每分钟第 11 次拦截（文案带实际数字 10）；
      预置日计数 150 → 第 151 次拦截（文案带 150）。
  L2  走真实登记路径（写隔离目录的 reply_config.json → 实例 _reply_config()
      = load_reply_config_file() → 限频处按设置的值拦截，不用桩替换
      _reply_config）：per_min=2 第 3 次拦「每分钟 2 次上限」；per_day=3
      第 4 次拦「今日 3 次上限」。
  L3  0 = 该项不限：per_min=0 时窗口再满也放行；per_day=0 时日计数再大也放行。
  L4  坏值落默认："abc"、-1、None、[]、布尔 → 默认（helper 单测 + per_min="abc"
      走真实路径第 11 次拦「每分钟 10 次上限」）。
  L5  超上限按上限：per_min=5000 → 1000；per_day=999999 → 100000（预置计数
      验文案带实际钳值数字）。
  L6  总开关关 → 整段不执行：计数器满也放行、不计数。
  L7  缓存命中不计数：上限 1、窗口已有 1 条（非缓存必拦），缓存命中照常返回、
      零计数零下载。
  L8  透传钉住（主会话要求）：文件里写了两个新键 → load_reply_config_file()
      的返回必须含这两个键（防止以后有人从白名单删掉）。
  L9  热读取：默认拦到后把文件改成 per_min=0，同一实例下一条即放行。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录；download_file
(_call_action) 全打桩，零联网、不起服务、不写 ~/.zcode-qq-bot。
用法：python BOT_REPORTS/_smoke_imgfetch_limit.py
"""
import hashlib
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）
_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_imgfetch_iso_")
os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_daemon as D  # noqa: E402

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:160] if extra else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)


DLOG = []
D.out = lambda line: DLOG.append(str(line))

ISO_DIR = pathlib.Path(D.DATA_DIR)
_RCPAD = [0]


def write_rc(obj):
    """写隔离目录的 reply_config.json（追加换行保证 file_sig 必变 → 热加载生效）"""
    _RCPAD[0] += 1
    pathlib.Path(D.REPLY_CONFIG_PATH).write_text(
        json.dumps(obj, ensure_ascii=False) + ("\n" * _RCPAD[0]),
        encoding="utf-8")


def rm_rc():
    try:
        os.remove(D.REPLY_CONFIG_PATH)
    except OSError:
        pass


_CALLS = []


def stub_action(action, params, timeout=None):
    """download_file 桩：记录调用、不联网（返回空 → 调用方判「未返回本地文件」）。"""
    _CALLS.append((action, params.get("url")))
    return {}


class FakeDaemon(object):
    """取图路径需要的最小桩实例：_call_action 打桩 + 真实 _reply_config 热加载
    + 真实的 _img_fetch_window / _img_fetch_day / lock 字段（照 Daemon.__init__）。
    不实例化 Daemon（避免拉起 ws/线程），锁用普通 threading.Lock（单线程够）。"""

    def __init__(self):
        import threading
        self.lock = threading.Lock()
        self._img_fetch_window = {"m": []}
        self._img_fetch_day = {"d": time.strftime("%Y%m%d"), "n": 0}
        self._rc_sig = object()      # 与文件签名不同 → 首次读必重载
        self._rc_cfg = {}
        self._call_action = stub_action

    _reply_config = D.Daemon._reply_config       # 真实热加载逻辑
    get_image_file = D.Daemon.get_image_file     # 被测本体


def fill_window(d, n):
    d._img_fetch_window = {"m": [time.time() - 1] * n}


def today():
    return time.strftime("%Y%m%d")


rm_rc()

# ================= L1 缺键 = 默认 10/150 =================

d1 = FakeDaemon()
res = [d1.get_image_file("https://img.example/d%d.jpg" % i) for i in range(11)]
chk("L1a 缺键：前 10 次放行（走下载桩、逐条计数）",
    all(r == {"ok": False, "error": "NapCat 未返回本地文件"} for r in res[:10])
    and len(_CALLS) == 10 and len(d1._img_fetch_window["m"]) == 10,
    (len(_CALLS), d1._img_fetch_window))
chk("L1b 缺键默认每分钟 10：第 11 次拦、文案带实际数字 10、拦截不计数",
    res[10] == {"ok": False, "error": "图片获取限频（每分钟 10 次上限）"}
    and len(d1._img_fetch_window["m"]) == 10 and len(_CALLS) == 10,
    res[10])
d1b = FakeDaemon()
d1b._img_fetch_day = {"d": today(), "n": 150}
r = d1b.get_image_file("https://img.example/day.jpg")
chk("L1c 缺键默认每日 150：预置 150 后拦截、文案带 150、计数不涨",
    r == {"ok": False, "error": "图片获取限频（今日 150 次上限）"}
    and d1b._img_fetch_day["n"] == 150, r)

# ================= L2 真实登记路径：设置生效（不用桩替换 _reply_config） =================

write_rc({"risk_limit_image_fetch": True,
          "risk_limit_image_fetch_per_min": 2,
          "risk_limit_image_fetch_per_day": 3})
d2 = FakeDaemon()
res2 = [d2.get_image_file("https://img.example/m%d.jpg" % i) for i in range(3)]
chk("L2a per_min=2（真实文件→_reply_config）：前 2 次放行、第 3 次拦「每分钟 2 次上限」",
    res2[:2] == [{"ok": False, "error": "NapCat 未返回本地文件"}] * 2
    and res2[2] == {"ok": False, "error": "图片获取限频（每分钟 2 次上限）"},
    res2)
write_rc({"risk_limit_image_fetch": True,
          "risk_limit_image_fetch_per_min": 1000,
          "risk_limit_image_fetch_per_day": 3})
d2b = FakeDaemon()
res2b = [d2b.get_image_file("https://img.example/dd%d.jpg" % i) for i in range(4)]
chk("L2b per_day=3（真实文件→_reply_config）：前 3 次放行、第 4 次拦「今日 3 次上限」",
    res2b[:3] == [{"ok": False, "error": "NapCat 未返回本地文件"}] * 3
    and res2b[3] == {"ok": False, "error": "图片获取限频（今日 3 次上限）"}
    and d2b._img_fetch_day["n"] == 3,
    (res2b[3], d2b._img_fetch_day))

# ================= L3 0 = 该项不限 =================

write_rc({"risk_limit_image_fetch": True,
          "risk_limit_image_fetch_per_min": 0,
          "risk_limit_image_fetch_per_day": 0})
d3 = FakeDaemon()
fill_window(d3, 1000)
d3._img_fetch_day = {"d": today(), "n": 100000}
res3 = [d3.get_image_file("https://img.example/z%d.jpg" % i) for i in range(5)]
chk("L3a per_min=0：窗口满 1000 也不拦（每分钟这项不限）",
    all(r == {"ok": False, "error": "NapCat 未返回本地文件"} for r in res3),
    res3[-1])
d3b = FakeDaemon()
d3b._img_fetch_day = {"d": today(), "n": 100000}
r3b = d3b.get_image_file("https://img.example/zd.jpg")
chk("L3b per_day=0：日计数 100000 也不拦（每日这项不限）",
    r3b == {"ok": False, "error": "NapCat 未返回本地文件"}
    and d3b._img_fetch_day["n"] == 100001, (r3b, d3b._img_fetch_day))

# ================= L4 坏值落默认 =================

_cfg = {"risk_limit_image_fetch_per_min": "abc",
        "risk_limit_image_fetch_per_day": -1}
chk("L4a helper 单测：\"abc\"/-1/None/[]/布尔 → 全落默认",
    D._img_fetch_limit(_cfg, "risk_limit_image_fetch_per_min", 10, 1000) == 10
    and D._img_fetch_limit(_cfg, "risk_limit_image_fetch_per_day", 150, 100000) == 150
    and D._img_fetch_limit({"risk_limit_image_fetch_per_min": None}, "risk_limit_image_fetch_per_min", 10, 1000) == 10
    and D._img_fetch_limit({"risk_limit_image_fetch_per_min": []}, "risk_limit_image_fetch_per_min", 10, 1000) == 10
    and D._img_fetch_limit({"risk_limit_image_fetch_per_min": True}, "risk_limit_image_fetch_per_min", 10, 1000) == 10
    and D._img_fetch_limit({"risk_limit_image_fetch_per_min": False}, "risk_limit_image_fetch_per_min", 10, 1000) == 10)
write_rc({"risk_limit_image_fetch": True,
          "risk_limit_image_fetch_per_min": "abc"})
d4 = FakeDaemon()
res4 = [d4.get_image_file("https://img.example/b%d.jpg" % i) for i in range(11)]
chk("L4b per_min=\"abc\"（真实文件）：落默认 10，第 11 次拦「每分钟 10 次上限」",
    res4[10] == {"ok": False, "error": "图片获取限频（每分钟 10 次上限）"}
    and all(r == {"ok": False, "error": "NapCat 未返回本地文件"} for r in res4[:10]),
    res4[10])

# ================= L5 超上限按上限 =================

chk("L5a helper 单测：5000→1000、999999→100000、50→50",
    D._img_fetch_limit({"risk_limit_image_fetch_per_min": 5000}, "risk_limit_image_fetch_per_min", 10, 1000) == 1000
    and D._img_fetch_limit({"risk_limit_image_fetch_per_day": 999999}, "risk_limit_image_fetch_per_day", 150, 100000) == 100000
    and D._img_fetch_limit({"risk_limit_image_fetch_per_min": 50}, "risk_limit_image_fetch_per_min", 10, 1000) == 50)
write_rc({"risk_limit_image_fetch": True,
          "risk_limit_image_fetch_per_min": 5000,
          "risk_limit_image_fetch_per_day": 999999})
d5 = FakeDaemon()
fill_window(d5, 1000)
r5 = d5.get_image_file("https://img.example/c1.jpg")
chk("L5b per_min=5000 钳到 1000：预置 1000 条后拦、文案带 1000",
    r5 == {"ok": False, "error": "图片获取限频（每分钟 1000 次上限）"}, r5)
d5b = FakeDaemon()
d5b._img_fetch_day = {"d": today(), "n": 100000}
r5b = d5b.get_image_file("https://img.example/c2.jpg")
chk("L5c per_day=999999 钳到 100000：预置 100000 后拦、文案带 100000",
    r5b == {"ok": False, "error": "图片获取限频（今日 100000 次上限）"}, r5b)

# ================= L6 总开关关 → 整段不执行 =================

write_rc({"risk_limit_image_fetch": False,
          "risk_limit_image_fetch_per_min": 1,
          "risk_limit_image_fetch_per_day": 1})
d6 = FakeDaemon()
fill_window(d6, 1000)
d6._img_fetch_day = {"d": today(), "n": 100000}
n6 = len(_CALLS)
r6 = d6.get_image_file("https://img.example/off.jpg")
chk("L6 总开关关：计数器满也放行、不计数（窗口/日计数不变）",
    r6 == {"ok": False, "error": "NapCat 未返回本地文件"}
    and len(d6._img_fetch_window["m"]) == 1000
    and d6._img_fetch_day["n"] == 100000 and len(_CALLS) == n6 + 1,
    (r6, len(d6._img_fetch_window["m"]), d6._img_fetch_day))

# ================= L7 缓存命中不计数 =================

write_rc({"risk_limit_image_fetch": True,
          "risk_limit_image_fetch_per_min": 1,
          "risk_limit_image_fetch_per_day": 1})
d7 = FakeDaemon()
CU = "https://img.example/cached.jpg"
cache_dir = os.path.join(D.DATA_DIR, "cache", "images")
os.makedirs(cache_dir, exist_ok=True)
cpath = os.path.join(cache_dir, hashlib.sha256(CU.encode("utf-8")).hexdigest()[:24] + ".jpg")
pathlib.Path(cpath).write_bytes(b"img")
fill_window(d7, 1)    # 上限 1 且已用 1：非缓存调用必被拦
r7 = d7.get_image_file(CU)
chk("L7 缓存命中：上限已满仍返回缓存文件、零计数零下载",
    r7 == {"ok": True, "path": cpath}
    and len(d7._img_fetch_window["m"]) == 1
    and d7._img_fetch_day["n"] == 0
    and not any(u == CU for _a, u in _CALLS),
    (r7, len(d7._img_fetch_window["m"])))
r7b = d7.get_image_file("https://img.example/notcached.jpg")
chk("L7b 对照：同配置下非缓存 URL 照常被拦（每分钟 1 次上限）",
    r7b == {"ok": False, "error": "图片获取限频（每分钟 1 次上限）"}, r7b)

# ================= L8 透传钉住（主会话要求） =================

write_rc({"risk_limit_image_fetch": True,
          "risk_limit_image_fetch_per_min": 7,
          "risk_limit_image_fetch_per_day": 88})
loaded = D.load_reply_config_file()
chk("L8a load_reply_config_file 返回含两个新键（白名单透传，防删）",
    "risk_limit_image_fetch_per_min" in loaded
    and "risk_limit_image_fetch_per_day" in loaded
    and loaded["risk_limit_image_fetch_per_min"] == 7
    and loaded["risk_limit_image_fetch_per_day"] == 88,
    {k: v for k, v in loaded.items() if k.startswith("risk_limit")})
rm_rc()
loaded0 = D.load_reply_config_file()
chk("L8b 文件缺键：透传表不捏造（get 落 _img_fetch_limit 的默认）",
    "risk_limit_image_fetch_per_min" not in loaded0
    and "risk_limit_image_fetch_per_day" not in loaded0)

# ================= L9 热读取 =================

rm_rc()
d9 = FakeDaemon()
for i in range(11):
    d9.get_image_file("https://img.example/h%d.jpg" % i)
chk("L9a 默认 10：第 11 次拦（窗口已 10 条）",
    len(d9._img_fetch_window["m"]) == 10)
write_rc({"risk_limit_image_fetch": True,
          "risk_limit_image_fetch_per_min": 0})
r9 = d9.get_image_file("https://img.example/h_new.jpg")
chk("L9b 同一实例、文件改 per_min=0 后下一条即放行（热读取，非缓存实例化时读的旧值）",
    r9 == {"ok": False, "error": "NapCat 未返回本地文件"}, r9)

# ================= L10 默认值与上限的出处（2026-12-10 把散落的字面值收拢；取值不许变） =================

import inspect as _inspect
import qq_common as _C10
_gif_src = _inspect.getsource(D.Daemon.get_image_file)
chk("L10a 取图限频的默认值 / 上限在 qq_common 一处：每分钟 (10, 1000)、每日 (150, 100000)",
    _C10.IMG_FETCH_PER_MIN == (10, 1000)
    and _C10.IMG_FETCH_PER_DAY == (150, 100000),
    (_C10.IMG_FETCH_PER_MIN, _C10.IMG_FETCH_PER_DAY))
chk("L10b get_image_file 用的是 qq_common 那一份（函数体里不再写死 10 / 150 / 1000 / 100000）",
    "*IMG_FETCH_PER_MIN" in _gif_src and "*IMG_FETCH_PER_DAY" in _gif_src
    and "10, 1000" not in _gif_src and "150, 100000" not in _gif_src, _gif_src[:400])
chk("L10c 收图的三个底层上限取了名字、取值不变：单帧 16MB、下载超时 25 秒、暂存环形上限 200MB",
    D._WS_FRAME_MAX_BYTES == 16 * 1024 * 1024 and D._IMG_DOWNLOAD_TIMEOUT == 25
    and D._IMG_CACHE_MAX_BYTES == 200 * 1024 * 1024,
    (D._WS_FRAME_MAX_BYTES, D._IMG_DOWNLOAD_TIMEOUT, D._IMG_CACHE_MAX_BYTES))
chk("L10d get_image_file 的下载超时与环形上限用的是那两个名字（函数体里不再写死 25 与 200MB）",
    "timeout=_IMG_DOWNLOAD_TIMEOUT" in _gif_src
    and "total > _IMG_CACHE_MAX_BYTES" in _gif_src, "")
with open(os.path.join(os.path.dirname(os.path.abspath(D.__file__)),
                       "qq_admin_ui.py"), "r", encoding="utf-8") as _f_ui:
    _ui_src = _f_ui.read()
chk("L10e 管理台显示默认值与保存钳制也引 qq_common 那一份（不再写死 10 / 150）",
    _ui_src.count("C.IMG_FETCH_PER_MIN") >= 4 and _ui_src.count("C.IMG_FETCH_PER_DAY") >= 4
    and '"risk_limit_image_fetch_per_min", 10' not in _ui_src
    and '"risk_limit_image_fetch_per_day", 150' not in _ui_src
    and "data[\"risk_limit_image_fetch_per_min\"] = 10" not in _ui_src
    and "data[\"risk_limit_image_fetch_per_day\"] = 150" not in _ui_src,
    (_ui_src.count("C.IMG_FETCH_PER_MIN"), _ui_src.count("C.IMG_FETCH_PER_DAY")))

# ================= 收尾 =================

rm_rc()
print("=" * 60)
print("共 %d 项：PASS %d，FAIL %d" % (n_pass + len(fails), n_pass, len(fails)))
if fails:
    print("失败项：", fails)
shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)
if os.path.isdir(_SMOKE_OWN_DATA_DIR):
    print("注意：隔离目录没能删净 %s" % _SMOKE_OWN_DATA_DIR)
else:
    print("隔离目录已删净（os.path.isdir=False）：%s" % _SMOKE_OWN_DATA_DIR)
sys.exit(1 if fails else 0)
