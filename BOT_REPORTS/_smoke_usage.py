# -*- coding: utf-8 -*-
"""冒烟：PP-2 用量按用途与降耗按路由。

对应派单 PP-2（2026-12-05）的每一项；词表与 econ_routes 值域按主会话裁决：
  U1 三处漏标调用标上用途：表情包识图→caption、任务桥→task、
     member_profiles 插件→plugin（静态断言源码；plugin 动态记录带 plugin
     且跟随主链——新用途值不进路由点名）。
  U2 /api/usage 归一认识新值（task/plugin 出现在 by_route）；空串、缺字段、
     不认识的值一律归「未标注」。
  U3 用途词表（purposes，后端与页面共用同一份）与按用途表接口 by_purpose：
     次数/输入/输出/合计/次数占比/token 占比与手算一致，行序=词表序；
     三档时间范围（全量/近30天/近7天/当日）各自分母正确。
  U4 价目表：模型条目可选单价（price_in/price_out，每百万 token）——
     没填 → 接口不出估算（不留空壳）；填了 → 按模型与按用途的约花费、
     「换用别的模型大约省多少」与手算一致（跟随主链的路由按记录里实际
     落到的模型算）；估算不改动任何设置文件（跑前跑后快照比对）。
  U5 econ_active() 时段判定直接单测：总开关/手动立即开/旧三态兼容/
     生效日命中与不命中/缺 days=每天/旧仅工作日开关/时段边界（含起止
     不含）/跨午夜/坏时段值落默认。
  U6 daemon 侧 load_reply_config_file 透传 econ_routes（真实登记的读取
     路径，不用假配置对象）：给了列表原样透传；缺键不加键（缺键＝全部）。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录；glm_chat
打桩零联网；管理台处理器 UiHandler.__new__ 直调，不起服务。模型名一律
m1/m2/m3 假名字，不预置任何厂商模型。跑完删临时目录。
用法：python BOT_REPORTS/_smoke_usage.py
"""
import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）
_SMOKE_OWN_DATA_DIR = None
if not os.environ.get("QQBOT_DATA_DIR"):
    _SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_usage_iso_")
    os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_bot_agent as A  # noqa: E402
import qq_admin_ui as U   # noqa: E402
import qq_daemon as D     # noqa: E402

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:200] if extra else ""))
    if not cond:
        fails.append(name)


@contextlib.contextmanager
def patched(obj, **names):
    old = {k: getattr(obj, k) for k in names}
    for k, v in names.items():
        setattr(obj, k, v)
    try:
        yield old
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


DATA = A.DATA_DIR
CHAIN_PATH = os.path.join(DATA, "model_chain.json")
RC_PATH = os.path.join(DATA, "reply_config.json")
USG_PATH = os.path.join(DATA, "usage_log.jsonl")


def write_json(path, obj):
    pathlib.Path(path).write_text(
        json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def write_rc(cfg):
    write_json(RC_PATH, cfg)


def _call_text(src, start):
    depth = 0
    i = start
    while i < len(src):
        if src[i] == "(":
            depth += 1
        elif src[i] == ")":
            depth -= 1
            if depth == 0:
                break
        i += 1
    return src[start:i + 1]


def _func_body(src, fname):
    i = src.index("def %s" % fname)
    j = src.index("\ndef ", i + 10)
    return src[i:j]


def ui_call(method, path, bodyq=None):
    """进程内直调 UiHandler（照 _smoke_routes.py 的写法）。"""
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    raw = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    h.headers = {"Content-Length": str(len(raw))}
    h.rfile = io.BytesIO(raw)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


# ------------------------------------------------------- U1 漏标的三处调用
def t_unmarked():
    src_agent = open("plugins/qq-bot/scripts/qq_bot_agent.py",
                     encoding="utf-8").read()
    src_task = open("plugins/qq-bot/scripts/qq_task_worker.py",
                    encoding="utf-8").read()
    src_plugin = open("plugins/qq-bot/scripts/plugins/member_profiles/plugin.py",
                      encoding="utf-8").read()
    body = _func_body(src_agent, "_vision_describe_file")
    calls = [_call_text(body, m.start())
             for m in re.finditer(r"log_usage\(", body)]
    chk("U1 表情包识图的用量记录带 route=\"caption\"",
        len(calls) == 1 and 'route="caption"' in calls[0]
        and '"sticker-vision"' in calls[0], calls)
    tcalls = [_call_text(src_task, m.start())
              for m in re.finditer(r"log_usage\(", src_task)]
    chk("U1' 任务桥的用量记录带 route=\"task\"",
        len(tcalls) == 1 and 'route="task"' in tcalls[0]
        and '"task"' in tcalls[0], tcalls)
    # WP-16 D4 起 member_profiles 的模型调用走 api.call_model（沙箱里只能经 api）；
    # 用途仍是 plugin——钉住调用文本里仍写着 route="plugin"、旧调用不再出现
    pcalls = [_call_text(src_plugin, m.start())
              for m in re.finditer(r"\.call_model\(", src_plugin)]
    chk("U1\" member_profiles 的模型调用带 route=\"plugin\"",
        len(pcalls) == 1 and 'route="plugin"' in pcalls[0]
        and "call_glm_with_fallback" not in src_plugin, pcalls)
    # 动态：plugin 是合法 route 值但不进路由点名（跟随主链），记录带 plugin
    write_json(CHAIN_PATH, {"models": ["m1", "m2"], "paused": False})
    write_json(os.path.join(DATA, "api_keys.json"), {"keys": [
        {"id": "k2", "label": "主Key", "key": "sk-test-main-0000000000000000",
         "provider": "zhipu", "base_url": ""}], "primary": "k2"})
    recs = []
    ok_data = {"choices": [{"message": {"content": " 好"}, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 3, "completion_tokens": 4,
                         "total_tokens": 7}}

    def glm_stub(model, messages, timeout=40, extra_body=None, key=None):
        return 200, ok_data

    with patched(A, glm_chat=glm_stub,
                 log_usage=lambda *a, **k: recs.append((a, k))):
        A.call_glm_with_fallback([{"role": "user", "content": "嗨"}], "",
                                 route="plugin")
    a0 = recs[0][0] if recs else ()
    chk("U1\"' route=\"plugin\" 的调用跟随主链且记录带 plugin（不进路由点名）",
        len(recs) == 1 and a0[0] == "m1" and a0[3] == "plugin", recs)
    try:
        os.unlink(CHAIN_PATH)
    except OSError:
        pass


# --------------------------------------------- U2/U3/U4 造一批用量记录
# 时间分布：r_today×6（此刻）、r_d8（8 天前，只进近30天）、r_d40（40 天前，
# 只进全量）。模型与 token 全部手算核对（价目：m1=(1,3) m2=(2,6) m3=无价）。
REC_TODAY = [
    # (route, model, prompt, completion)   total=p+c
    ("reply", "m1", 1000, 500),      # cost=(1000*1+500*3)/1e6=0.0025
    ("judge", "m2", 1000, 500),      # cost=0.005；换 m1 省 0.0025
    ("caption", "m3", 2000, 1000),   # m3 无价 → 约花费留空
    ("", "m1", 100, 50),             # 未标注
    ("task", "m1", 200, 100),
    ("plugin", "m1", 300, 150),
    ("typo", "m1", 50, 25),          # 不认识的值 → 未标注
]
REC_D8 = [("caption", "m3", 2000, 1000)]   # 8 天前：只进近30天
REC_D40 = [("memo", "m1", 500, 250)]       # 40 天前：只进全量

NOW = int(time.time())


def seed_usage():
    lines = []
    for route, model, p, c in REC_TODAY:
        lines.append({"ts": NOW, "model": model, "key": "main", "route": route,
                      "prompt_tokens": p, "completion_tokens": c,
                      "total_tokens": p + c})
    for route, model, p, c in REC_D8:
        lines.append({"ts": NOW - 8 * 86400, "model": model, "key": "main",
                      "route": route, "prompt_tokens": p,
                      "completion_tokens": c, "total_tokens": p + c})
    for route, model, p, c in REC_D40:
        lines.append({"ts": NOW - 40 * 86400, "model": model, "key": "main",
                      "route": route, "prompt_tokens": p,
                      "completion_tokens": c, "total_tokens": p + c})
    # 一条旧格式记录：无 route 字段（旧记录不改动，归未标注）
    lines.append({"ts": NOW, "model": "m1", "key": "main",
                  "prompt_tokens": 10, "completion_tokens": 20,
                  "total_tokens": 30})
    pathlib.Path(USG_PATH).write_text(
        "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n",
        encoding="utf-8")


def data_snap():
    """隔离数据目录里全部 *.json 的快照（估算不许改任何设置文件）。"""
    out = {}
    for p in sorted(pathlib.Path(DATA).glob("*.json")):
        try:
            out[p.name] = p.read_text(encoding="utf-8")
        except OSError as e:
            out[p.name] = "unreadable:%r" % e
    return out


def t_catalog_and_table():
    seed_usage()
    r = ui_call("do_GET", "/api/usage")
    body = r[0][1] if r else {}
    chk("U2 /api/usage 返回 200",
        bool(r) and r[0][0] == 200 and body.get("ok") is True,
        r[0][0] if r else None)
    want_purposes = [["reply", "回复"], ["gate", "该不该接话"],
                     ["judge", "判定"], ["memo", "记忆"], ["caption", "识图"],
                     ["task", "任务"], ["plugin", "插件"], ["", "未标注"]]
    chk("U3 词表 purposes：七名＋未标注兜底，顺序固定，后端与页面共用同一份",
        body.get("purposes") == want_purposes, body.get("purposes"))
    br = {x["route"]: x for x in body.get("by_route", [])}
    chk("U2 by_route 认识新值：task / plugin 出现",
        "task" in br and "plugin" in br, sorted(br))
    chk("U2' 空串、缺字段、不认识的值都归「未标注」",
        br.get("未标注", {}).get("calls") == 3
        and "typo" not in br,
        {k: v.get("calls") for k, v in br.items()})
    # ---- by_purpose 手算（全量档）----
    # 未标注 = (100,50)+(50,25)+(10,20缺route) → calls3 p160 c95 t255
    # memo 只在 40 天前那条（REC_D40），全量 1 条
    want = {
        "reply": (1, 1000, 500, 1500),
        "judge": (1, 1000, 500, 1500),
        "memo": (1, 500, 250, 750),
        "caption": (2, 4000, 2000, 6000),
        "task": (1, 200, 100, 300),
        "plugin": (1, 300, 150, 450),
        "": (3, 160, 95, 255),
    }
    bp = body.get("by_purpose", [])
    got = {x.get("code"): (x.get("calls"), x.get("prompt"),
                           x.get("completion"), x.get("total")) for x in bp}
    chk("U3' by_purpose 次数/输入/输出/合计与手算一致",
        got == want, got)
    order = [x.get("code") for x in bp]
    want_order = [c for c in ("reply", "gate", "judge", "memo", "caption",
                              "task", "plugin", "") if c in got]
    chk("U3\" by_purpose 行序＝词表序（没数据的用途不给行）",
        order == want_order, order)
    tot_calls = body.get("total_calls") or 0
    tot_tokens = body.get("total_tokens") or 0
    bp0 = bp[0] if bp else {}
    chk("U3\"' 占比两列（次数占比、token 占比，分母＝全量）",
        tot_calls and abs(bp0.get("call_ratio", -1) - 1 / tot_calls) < 1e-6
        and abs(bp0.get("token_ratio", -1) - 1500 / tot_tokens) < 1e-6,
        (bp0, tot_calls, tot_tokens))
    # ---- 三档 ----
    ranges = body.get("by_purpose_ranges", {})
    chk("U3\"\" 三档时间范围齐（d30/d7/today）",
        set(ranges) == {"d30", "d7", "today"}, sorted(ranges))
    d30 = {x.get("code"): x.get("calls") for x in ranges.get("d30", [])}
    today = {x.get("code"): x.get("calls") for x in ranges.get("today", [])}
    d7 = {x.get("code"): x.get("calls") for x in ranges.get("d7", [])}
    chk("U3\"\"' 近30天含 8 天前的 caption、不含 40 天前的 memo",
        d30.get("caption") == 2 and "memo" not in d30, d30)
    chk("U3\"\"\" 当日只有今天的 1 条 caption、无 40 天前的 memo",
        today.get("caption") == 1 and "memo" not in today, today)
    chk("U3\"\"\"\" 近7天与当日同分布（数据都在近一天/8天前）",
        d7 == today, (d7, today))
    # 三档各自的占比分母（全量 10755 − 40 天前的 memo 750 ＝ 近30天 10005）
    d30_rows = ranges.get("d30", [])
    d30_tot = sum(x.get("total", 0) for x in d30_rows)
    cap = next((x for x in d30_rows if x.get("code") == "caption"), {})
    chk("U3\"\"\"\"' 档内占比分母＝该档合计（近30天 token 10005）",
        d30_tot == 10005 and abs(cap.get("token_ratio", -1) - 6000 / 10005) < 1e-6,
        (d30_tot, cap))
    return body


def t_prices(body):
    # ---- 没填价：接口不出估算（不留空壳）----
    write_json(CHAIN_PATH, {"models": ["m1", "m2", "m3"], "paused": False})
    r = ui_call("do_GET", "/api/usage")
    b0 = r[0][1] if r else {}
    bm0 = (b0.get("by_model") or [{}])[0]
    br0 = (b0.get("by_route") or [{}])[0]
    bp0 = (b0.get("by_purpose") or [{}])[0]
    chk("U4 没填单价：接口无价目与估算字段（不留空壳）",
        "prices" not in b0 and "cost" not in bm0 and "cost" not in br0
        and "save" not in br0 and "cost" not in bp0 and "save" not in bp0,
        {"prices": b0.get("prices"), "bm": bm0, "br": br0})
    # ---- 填价：m1=(1,3) m2=(2,6) m3 无价 ----
    write_json(CHAIN_PATH, {"models": [
        {"model": "m1", "price_in": 1, "price_out": 3},
        {"model": "m2", "price_in": 2, "price_out": 6},
        {"model": "m3"}], "paused": False})
    snap = data_snap()
    r = ui_call("do_GET", "/api/usage")
    b = r[0][1] if r else {}
    chk("U4' 填了单价：prices 只收填了的模型（m3 不入）",
        b.get("prices") == {"m1": [1.0, 3.0], "m2": [2.0, 6.0]},
        b.get("prices"))
    bm = {x["model"]: x for x in b.get("by_model", [])}
    # m1 = reply(1000,500)+未标注(100,50)+task(200,100)+plugin(300,150)
    #      +typo(50,25)+旧格式(10,20)+40天前memo(500,250) → p=2160 c=1095
    # cost = (2160*1 + 1095*3)/1e6 = 0.005445
    chk("U4\" 按模型表的约花费＝(prompt*入价+completion*出价)/1e6",
        bm.get("m1", {}).get("cost") == 0.005445
        and bm.get("m2", {}).get("cost") == 0.005
        and "cost" not in bm.get("m3", {}),
        {k: v.get("cost") for k, v in bm.items()})
    bp = {x.get("code"): x for x in b.get("by_purpose", [])}
    chk("U4\"' 按用途表的约花费按该用途实际落到的模型算（跟随主链同口径）",
        bp.get("reply", {}).get("cost") == 0.0025
        and bp.get("judge", {}).get("cost") == 0.005
        and "cost" not in bp.get("caption", {}),
        {k: v.get("cost") for k, v in bp.items()})
    # 换模型省多少：judge 用 m2（价 2/6）→ 最便宜的其它有价模型 m1（1/3）
    # alt=(1000*1+500*3)/1e6=0.0025 → save=0.005-0.0025=0.0025
    chk("U4\"\" 换用别的模型省多少：judge 换 m1 省 0.0025（只为正时显示）",
        bp.get("judge", {}).get("save") == 0.0025
        and bp.get("judge", {}).get("save_model") == "m1",
        bp.get("judge"))
    chk("U4\"\"' 换了更贵不显示（reply 换 m2 是负数 → 不给 save）",
        "save" not in bp.get("reply", {}) and "save" not in bp.get("caption", {}),
        {k: v.get("save") for k, v in bp.items()})
    chk("U4\"\"\" 无可计价模型的用途不给约花费（caption 全落 m3）",
        "cost" not in bp.get("caption", {}), bp.get("caption"))
    chk("U4\"\"\"\" 估算只显示不改任何设置文件（跑前跑后快照一致）",
        data_snap() == snap, set(data_snap()) ^ set(snap))
    try:
        os.unlink(CHAIN_PATH)
    except OSError:
        pass


# ------------------------------------------------------- U5 econ_active 单测
class _FakeClock(object):
    """qq_common.time 桩：localtime 返回固定星期/时刻（tm_wday 0=周一）。"""

    def __init__(self, wday, hour, minute):
        self.wday, self.hour, self.minute = wday, hour, minute

    def localtime(self):
        return time.struct_time((2026, 12, 7, self.hour, self.minute, 0,
                                 self.wday, 341, 0))


def econ_case(name, cfg, wday, hour, minute, want):
    import qq_common as C
    with patched(C, time=_FakeClock(wday, hour, minute)):
        got = C.econ_active(cfg)
    chk("U5 %s" % name, got is want, "%s want=%s" % (got, want))


def t_econ_active():
    econ_case("总开关缺省＝关", {}, 0, 15, 0, False)
    econ_case("总开关关", {"econ_enabled": False}, 0, 15, 0, False)
    econ_case("手动立即开（不限时）",
              {"econ_enabled": True, "econ_manual": True}, 3, 3, 0, True)
    econ_case("旧三态 override=on 兼容",
              {"econ_enabled": True, "econ_mode_override": "on"}, 3, 3, 0, True)
    econ_case("工作日时段内命中",
              {"econ_enabled": True, "econ_days": [0]}, 0, 15, 0, True)
    econ_case("生效日不命中（只选周三，今天周一）",
              {"econ_enabled": True, "econ_days": [2]}, 0, 15, 0, False)
    econ_case("缺 days＝每天（工作日）", {"econ_enabled": True}, 0, 15, 0, True)
    econ_case("旧仅工作日开关：周六不生效",
              {"econ_enabled": True}, 5, 15, 0, False)
    econ_case("旧仅工作日开关关掉：周六生效",
              {"econ_enabled": True, "econ_workdays_only": False}, 5, 15, 0, True)
    econ_case("days 给了值就不看旧仅工作日开关（周六在 days 里）",
              {"econ_enabled": True, "econ_days": [5]}, 5, 15, 0, True)
    econ_case("时段起点含（14:00 命中）", {"econ_enabled": True}, 0, 14, 0, True)
    econ_case("时段前（13:59 不命中）", {"econ_enabled": True}, 0, 13, 59, False)
    econ_case("时段终点不含（18:00 不命中）",
              {"econ_enabled": True}, 0, 18, 0, False)
    XNIGHT = {"econ_enabled": True, "econ_start": "22:00", "econ_end": "06:00"}
    econ_case("跨午夜：深夜 23:00 命中", XNIGHT, 0, 23, 0, True)
    econ_case("跨午夜：次日凌晨 05:00 命中", XNIGHT, 1, 5, 0, True)
    econ_case("跨午夜：06:00 不命中", XNIGHT, 1, 6, 0, False)
    econ_case("跨午夜：白天 12:00 不命中", XNIGHT, 0, 12, 0, False)
    econ_case("坏时段值落默认（14:00–18:00，15:00 命中）",
              {"econ_enabled": True, "econ_start": "bad", "econ_end": "x"},
              0, 15, 0, True)
    econ_case("坏时段值落默认（12:00 不命中）",
              {"econ_enabled": True, "econ_start": "bad", "econ_end": "x"},
              0, 12, 0, False)


# ------------------------------------------------- U6 daemon 侧透传
def t_daemon_passthrough():
    write_rc({"reply_mode": "standard", "econ_enabled": True,
              "econ_routes": ["reply"]})
    cfg = D.load_reply_config_file()
    chk("U6 daemon 读取函数透传 econ_routes（列表原样）",
        cfg.get("econ_routes") == ["reply"]
        and cfg.get("econ_enabled") is True, dict(cfg))
    write_rc({"reply_mode": "standard"})
    cfg = D.load_reply_config_file()
    chk("U6' 缺键不加键（缺键＝全部的语义不被破坏）",
        "econ_routes" not in cfg, sorted(cfg))


def t_econ_routes_api():
    """U7 保存接口：合法列表落盘（去重保序）；null＝删键（缺键＝全部）；
    非法值 400 带说明；读侧对文件里的坏值归一成 None（页面照常全选）。"""
    write_rc({"reply_mode": "standard", "econ_enabled": True})
    r = ui_call("do_POST", "/api/reply-config", {"econ_routes": ["caption", "reply", "caption"]})
    chk("U7 保存合法列表 → 200 且去重保序落盘",
        bool(r) and r[0][0] == 200
        and json.loads(pathlib.Path(RC_PATH).read_text(encoding="utf-8"))
        .get("econ_routes") == ["caption", "reply"], r[0][1] if r else None)
    on_disk = json.loads(pathlib.Path(RC_PATH).read_text(encoding="utf-8"))
    chk("U7' 合法值域就是登记的五条（四条路由＋识图）",
        on_disk.get("econ_routes") == ["caption", "reply"], on_disk)
    for bad in (["reply", "hacker"], "reply", [["reply"]], 3):
        r = ui_call("do_POST", "/api/reply-config", {"econ_routes": bad})
        ok = bool(r) and r[0][0] == 400 and str(r[0][1].get("error") or "").strip()
        chk("U7\" 非法值 %r → 400 带说明" % (bad,), ok, r[0][1] if r else None)
    r = ui_call("do_POST", "/api/reply-config", {"econ_routes": None})
    on_disk = json.loads(pathlib.Path(RC_PATH).read_text(encoding="utf-8"))
    chk("U7\"' null → 删键（缺键＝全部的默认形态与从前逐字节一致）",
        bool(r) and r[0][0] == 200 and "econ_routes" not in on_disk, on_disk)
    # 读侧归一：文件里被手工改坏的非列表值 → 读出 None（页面照常全选）
    write_rc({"reply_mode": "standard", "econ_routes": "reply"})
    r = ui_call("do_GET", "/api/reply-config")
    body = r[0][1] if r else {}
    chk("U7\"\" 读侧坏值归一成 None（缺键＝全部）",
        body.get("econ_routes") is None
        and isinstance(body.get("purposes"), list)
        and body.get("purposes")[0] == ["reply", "回复"], body.get("econ_routes"))
    write_rc({})


def main():
    t_unmarked()
    body = t_catalog_and_table()
    t_prices(body)
    t_econ_active()
    t_daemon_passthrough()
    t_econ_routes_api()
    print()
    print("失败 %d 项" % len(fails) if fails else "全部通过 ✓")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    try:
        main()
    finally:
        # usage_log 的句柄不关，Windows 下隔离目录删不掉、每跑一次在系统临时目录
        # 里留一个（照 _smoke_capability_run 的收尾先关句柄再删）
        try:
            for _h in list(A._usage_log.handlers):
                _h.close()
                A._usage_log.removeHandler(_h)
        except Exception:
            pass
        if _SMOKE_OWN_DATA_DIR:
            shutil.rmtree(str(_SMOKE_OWN_DATA_DIR), ignore_errors=True)
