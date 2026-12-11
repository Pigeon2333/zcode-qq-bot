# -*- coding: utf-8 -*-
"""表情库 A-1 冒烟：子目录库自动描述 + 写前重读 + 定时重看 + 空描述退避/熔断
+ _zcode 池进聊天菜单/查找（确定性补号）+ ZCode 工具入库带 id/pool。

离线：不联网（_vision_describe_file 全打桩）、不读写生产数据目录
（QQBOT_DATA_DIR 在 import 前指向 tempfile 一次性目录，跑完删）。

覆盖：
  ① 子目录库（人设/收藏/_zcode）条目被描述、传给描述函数的是子目录下的真实
    路径；通用库行为不变；路径穿越（../../x.png）、文件不存在、超 4MB 不描述
    也不记退避；
  ② 描述期间磁盘被别的进程加了条目 → 本轮写回后新条目还在（写前重读，绝不
    整份写回开头快照）；条目被并发删除 → 跳过不炸也不复活；
  ③ 菜单有「ZCode」组且条目带整数 id；缺 id 老条目确定性补号并落盘（agent
    与 mcp 两份实现独立算出的号相同）；按 id 能在 _zcode 查到文件；查找顺序
    专属→_global→收藏→_zcode；None 绝不误中任何条目；没有整数 id 的条目不
    进菜单；每库上限照常生效；
  ④ ZCode 工具入库：新条目带 id/pool、next_id 递增、池里已有无 id 老条目时
    先补号且号不冲突；开关关掉照旧入不了库；
  ⑤ 空描述退避：问过拿回空的 1 小时内不再问、过了会再问、条目删了键清掉；
    连续 5 次空描述熔断结束本轮（AGENT_STICKER_DESC_STOP streak=5）；
  ⑥ 定时线程：15 秒后第一次、之后每 600 秒一次（STICKER_DESC_INTERVAL），
    轮内异常不杀线程。

用法：python BOT_REPORTS/_smoke_sticker_zcode.py
"""
import copy
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_TMP = tempfile.mkdtemp(prefix="qqbot_sticker_zcode_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
pathlib.Path(_TMP, "app_config.json").write_text(
    json.dumps({"bot_qq": "10086", "owner_qq": "10086",
                "zcode_bridge_enabled": True, "zcode_sticker_enabled": True}),
    encoding="utf-8")

import qq_bot_agent as A    # noqa: E402
import qq_mcp_server as S   # noqa: E402
S.DATA_DIR = _TMP            # 双保险：模块属性也指向临时目录（照 _smoke_mcp）
S._zcode_installed = lambda: True   # 离线：ZCode 安装标记打桩

DATA = pathlib.Path(_TMP)
SP = DATA / "stickers.json"
STK = DATA / "stickers"
CFG = DATA / "reply_config.json"

fails = []
LOGS = []          # A.out 打桩后的日志收集
A.out = lambda line: LOGS.append(line)


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:200] if extra and not cond else ""))
    if not cond:
        fails.append(name)


def section(label):
    """区块守护：区块里抛异常 → 该区块记一条 FAIL（输出行保持 PASS/FAIL 开头）。"""
    def deco(fn):
        def wrap():
            try:
                fn()
            except Exception as e:
                chk(label, False, repr(e))
        return wrap
    return deco


def write_stickers(obj):
    A.write_const(str(SP), json.dumps(obj, ensure_ascii=False, indent=2))


def load_stickers():
    return json.loads(SP.read_text(encoding="utf-8"))


def set_app_cfg(d):
    (DATA / "app_config.json").write_text(
        json.dumps(d, ensure_ascii=False), encoding="utf-8")


def item(i, file, desc="", tags=None):
    return {"id": i, "file": file, "pool": "", "desc": desc,
            "tags": tags or [], "uses": 0, "added": 0}


def mkimg(rel, size=64):
    p = STK / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * size)
    return p


def big_img(rel):
    """>4MB 的图（_vision_describe_file 的体积闸）。"""
    return mkimg(rel, size=4 * 1024 * 1024 + 1)


def normcase(p):
    return os.path.normcase(os.path.normpath(str(p)))


class DescStub(object):
    """打桩 _vision_describe_file：full 记收到的完整路径（顺序）、calls 记
    basename；empty_names 里的文件名回空串（其余回「描述·<文件名>」）。"""
    def __init__(self, empty_names=(), on_call=None):
        self.full = []
        self.calls = []
        self.empty_names = set(empty_names)
        self.on_call = on_call

    def __call__(self, path):
        p = str(path)
        self.full.append(p)
        self.calls.append(os.path.basename(p))
        if self.on_call:
            self.on_call()
        base = os.path.basename(p)
        return "" if base in self.empty_names else "描述·%s" % base

    def normed(self):
        return [normcase(x) for x in self.full]


def swap_desc(stub):
    """换上打桩的 _vision_describe_file，返回还原函数。"""
    old = A._vision_describe_file
    A._vision_describe_file = stub

    def restore():
        A._vision_describe_file = old
    return restore


def menu_rows():
    return [x for x in A.sticker_menu("").split("\n") if x.startswith("id=")]


@section("1 子目录库描述：真实子目录路径 + 通用库不变 + 穿越/缺失/超4MB 不描述（区块异常）")
def s1_paths():
    g1 = mkimg("g1.png")
    same_root = mkimg("g_same.png")
    p10 = mkimg("人设A/p10.png")
    zs = mkimg("_zcode/g_same.png")
    mkimg("_zcode/zc1.png")
    big_img("fav_10086/f_big.png")
    esc = DATA / "escape.png"        # 在 DATA 根、stickers 根之外
    esc.write_bytes(b"\x89PNG smoke")
    write_stickers({
        "_settings": {"fav_enabled": True},
        "_global": {"next_id": 2, "items": [item(1, "g1.png")]},
        "人设A": {"next_id": 1, "items": [item(10, "人设A/p10.png")]},
        "fav_10086": {"next_id": 2, "items": [
            item(30, "fav_10086/f_missing.png"),
            item(31, "fav_10086/f_big.png")]},
        "_zcode": {"next_id": 3, "items": [
            item(20, "_zcode/g_same.png"),
            item(21, "../../escape.png"),
            item(22, "_zcode/zc1.png")]}})
    if hasattr(A, "_sticker_desc_fail"):
        A._sticker_desc_fail.clear()
    LOGS.clear()
    stub = DescStub(empty_names={"zc1.png"})
    restore = swap_desc(stub)
    try:
        A.describe_all_stickers()
    finally:
        restore()
    full = stub.normed()
    chk("1a 人设库子目录条目被描述，传入 stickers/人设A/ 下的真实路径",
        normcase(str(p10)) in full, full)
    chk("1b _zcode 条目拿到 _zcode/ 子目录那张（根目录同名图没被错用）",
        normcase(str(zs)) in full
        and normcase(str(same_root)) not in full, full)
    chk("1c 通用库行为不变：根目录 g1.png 照常描述",
        normcase(str(g1)) in full, full)
    chk("1d 路径穿越 ../../escape.png 没被描述", "escape.png" not in stub.calls,
        stub.calls)
    chk("1e 文件不存在（fav/f_missing.png）没被描述",
        "f_missing.png" not in stub.calls, stub.calls)
    chk("1f 超 4MB（fav/f_big.png）没被描述", "f_big.png" not in stub.calls,
        stub.calls)
    disk = load_stickers()
    chk("1g 描述写回：人设库与 _zcode 条目 desc 落盘",
        disk["人设A"]["items"][0].get("desc") == "描述·p10.png"
        and disk["_zcode"]["items"][0].get("desc") == "描述·g_same.png",
        (disk["人设A"]["items"][0].get("desc"),
         disk["_zcode"]["items"][0].get("desc")))
    chk("1h 空描述的条目 desc 保持空、穿越条目原样",
        disk["_zcode"]["items"][2].get("desc") == ""
        and disk["_zcode"]["items"][1].get("file") == "../../escape.png",
        [x.get("desc") for x in disk["_zcode"]["items"]])
    chk("1i 日志：DONE +3 与 STAT pending=1 fail=1（格式不变，另起 STAT 行）",
        "AGENT_STICKER_DESC_DONE +3" in LOGS
        and "AGENT_STICKER_DESC_STAT pending=1 fail=1" in LOGS, list(LOGS))


@section("1z 描述退避表：没发起调用的情形不记（区块异常）")
def s1_backoff():
    mkimg("z_only.png")
    big_img("z_big.png")
    write_stickers({"_settings": {}, "_global": {"next_id": 1, "items": [
        item(50, "z_missing.png"), item(51, "z_big.png"),
        item(52, "../z_out.png")]}})
    if hasattr(A, "_sticker_desc_fail"):
        A._sticker_desc_fail.clear()
    LOGS.clear()
    stub = DescStub()
    restore = swap_desc(stub)
    try:
        A.describe_all_stickers()
    finally:
        restore()
    chk("1za 缺文件/超4MB/穿越：一次都没发起调用", stub.calls == [], stub.calls)
    chk("1zb 退避表为空（没发起调用的不记）",
        hasattr(A, "_sticker_desc_fail") and len(A._sticker_desc_fail) == 0,
        getattr(A, "_sticker_desc_fail", None))


@section("2 写前重读：并发加的条目不丢、被删的条目不复活（区块异常）")
def s2():
    mkimg("w1.png")
    mkimg("w2.png")
    mkimg("w3.png")
    write_stickers({"_settings": {}, "_global": {"next_id": 4, "items": [
        item(1, "w1.png"), item(2, "w2.png"), item(3, "w3.png")]}})
    fired = [False]

    def on_call():
        """模拟另一个进程：第一张图描述期间往磁盘加一条、删一条（直写盘）。"""
        if fired[0]:
            return
        fired[0] = True
        fresh = load_stickers()
        fresh["_global"]["items"].append(item(9, "w_new.png"))
        fresh["_global"]["items"] = [x for x in fresh["_global"]["items"]
                                     if x.get("id") != 2]
        SP.write_text(json.dumps(fresh, ensure_ascii=False, indent=2),
                      encoding="utf-8")

    LOGS.clear()
    stub = DescStub(on_call=on_call)
    restore = swap_desc(stub)
    try:
        A.describe_all_stickers()
    finally:
        restore()
    disk = load_stickers()
    ids = sorted(x.get("id") for x in disk["_global"]["items"])
    descs = {x.get("id"): x.get("desc") for x in disk["_global"]["items"]}
    chk("2a 并发进程加的条目（id=9）在本轮写回后还在", 9 in ids, ids)
    chk("2b 被并发删除的条目（id=2）没有复活", 2 not in ids, ids)
    chk("2c 本轮写成功的 desc 都落盘",
        descs.get(1) == "描述·w1.png" and descs.get(3) == "描述·w3.png", descs)
    chk("2d DONE 只算写成功的（+2，不是 +3）",
        "AGENT_STICKER_DESC_DONE +2" in LOGS, list(LOGS))
    chk("2e STAT pending=1 fail=0（被删的那条计欠账）",
        "AGENT_STICKER_DESC_STAT pending=1 fail=0" in LOGS, list(LOGS))


@section("3 _zcode 进菜单/查找 + 确定性补号（区块异常）")
def s3():
    zc_old = mkimg("_zcode/zc_old.png")
    mkimg("_zcode/zc7.png")
    mkimg("_zcode/zc_late.png")
    mkimg("g1.png")
    orig = {"_settings": {"fav_enabled": True},
            "_global": {"next_id": 2, "items": [item(1, "g1.png", desc="通用一")]},
            "_zcode": {"items": [
                {"file": "_zcode/zc_old.png", "desc": "", "tags": ["ZCode"],
                 "uses": 0, "added": 0},
                {"id": 7, "file": "_zcode/zc7.png", "desc": "七", "tags": ["ZCode"],
                 "uses": 0, "added": 0},
                {"file": "_zcode/zc_late.png", "desc": "", "tags": ["ZCode"],
                 "uses": 0, "added": 0}]}}
    write_stickers(orig)
    snap = copy.deepcopy(orig)

    # 菜单/查找共用入口先补号并落盘：直接调一次菜单，盘上就该有号了
    rows = menu_rows()
    zrows = [x for x in rows if x.endswith("（ZCode）")]
    grows = [x for x in rows if x.endswith("（通用）")]
    disk = load_stickers()
    zdisk = disk.get("_zcode", {})
    ids = [x.get("id") for x in zdisk.get("items", [])]
    chk("3b 缺 id 老条目落盘补号：[None,7,None]→[8,7,9]、next_id=10",
        ids == [8, 7, 9] and zdisk.get("next_id") == 10,
        (ids, zdisk.get("next_id")))
    chk("3c 菜单有 ZCode 组且三条都带整数 id（8/7/9）",
        any(x.startswith("id=8 ") for x in zrows)
        and any(x.startswith("id=7 ") for x in zrows)
        and any(x.startswith("id=9 ") for x in zrows)
        and len(zrows) == 3, zrows)
    chk("3d ZCode 组排在通用组之后",
        rows.index(zrows[0]) > rows.index(grows[-1]), (rows.index(zrows[0]),
                                                       rows.index(grows[-1])))
    hit = A.sticker_lookup(8, "")
    chk("3e 按 id 在 _zcode 查到文件（池名记 _zcode）",
        hit is not None and normcase(hit[0]) == normcase(str(zc_old))
        and hit[1] == "_zcode", hit)
    chk("3f 查找 None 绝不误中（所有条目都有整数 id 时）",
        A.sticker_lookup(None, "") is None, A.sticker_lookup(None, ""))

    # 两次独立计算结果相同：agent 侧一份、mcp 侧一份（确定性，两进程各算各的）
    c_agent = copy.deepcopy(snap)
    A._sticker_backfill_ids(c_agent)
    c_mcp = copy.deepcopy(snap["_zcode"])
    S._zc_pool_backfill_ids(c_mcp)
    ids_agent = [x.get("id") for x in c_agent["_zcode"]["items"]]
    ids_mcp = [x.get("id") for x in c_mcp["items"]]
    chk("3a 补号确定性：agent 与 mcp 两份实现独立算出相同号 [8,7,9]",
        ids_agent == ids_mcp == [8, 7, 9], (ids_agent, ids_mcp))
    chk("3a' 两份实现的 next_id 都回写 10",
        c_agent["_zcode"].get("next_id") == 10
        and c_mcp.get("next_id") == 10,
        (c_agent["_zcode"].get("next_id"), c_mcp.get("next_id")))

    # 查找顺序：专属 → _global → 收藏 → _zcode
    mkimg("g5.png")
    mkimg("fav_10086/f5.png")
    mkimg("_zcode/z5.png")
    order = {"_settings": {"fav_enabled": True},
             "_global": {"next_id": 6, "items": [item(5, "g5.png")]},
             "fav_10086": {"next_id": 6, "items": [item(5, "fav_10086/f5.png")]},
             "_zcode": {"next_id": 6, "items": [item(5, "_zcode/z5.png")]}}
    write_stickers(order)
    rows2 = menu_rows()
    labels = [x[x.rindex("（"):] for x in rows2]
    chk("3g 菜单组顺序 通用→QQ收藏→ZCode",
        labels == ["（通用）", "（QQ收藏）", "（ZCode）"], labels)
    chk("3h 同 id 三库都有 → 命中 _global",
        (A.sticker_lookup(5, "") or ("", ""))[1] == "_global",
        A.sticker_lookup(5, ""))
    order.pop("_global")
    write_stickers(order)
    chk("3i 没了通用 → 命中收藏库",
        (A.sticker_lookup(5, "") or ("", ""))[1] == "fav_10086",
        A.sticker_lookup(5, ""))
    order.pop("fav_10086")
    write_stickers(order)
    chk("3j 只剩 _zcode → 命中 _zcode",
        (A.sticker_lookup(5, "") or ("", ""))[1] == "_zcode"
        and normcase(A.sticker_lookup(5, "")[0]) == normcase(str(STK / "_zcode" / "z5.png")),
        A.sticker_lookup(5, ""))

    # 没有整数 id 的条目不进菜单、查找绝不匹配（旧扁平结构不经补号，是极端情形）
    mkimg("g_flat.png")
    write_stickers({"items": [{"file": "g_flat.png", "desc": "", "tags": [],
                               "uses": 0, "added": 0}]})
    chk("3k 旧扁平结构里没有整数 id 的条目不进菜单",
        A.sticker_menu("") == "（表情包仓库为空）", A.sticker_menu(""))
    chk("3l 查找 None 在有缺 id 条目时也绝不匹配",
        A.sticker_lookup(None, "") is None, A.sticker_lookup(None, ""))
    write_stickers({"items": [dict(id=3, file="g_flat.png", desc="", tags=[],
                                   uses=0, added=0)]})
    hit3 = A.sticker_lookup(3, "")
    chk("3m 整数 id 照常匹配（扁平结构 id=3 → g_flat.png）",
        hit3 is not None and normcase(hit3[0]).endswith("g_flat.png"), hit3)

    # 每库上限照现有逻辑生效（filter 之后按组截断）
    write_stickers(orig)
    A.write_const(str(CFG), json.dumps({"sticker_menu_cap": 1}, ensure_ascii=False))
    rows3 = menu_rows()
    chk("3n cap=1：每库最多 1 行（通用 1 + ZCode 1）",
        len(rows3) == 2 and rows3[0].endswith("（通用）")
        and rows3[1].endswith("（ZCode）") and rows3[1].startswith("id=8 "),
        rows3)
    A.write_const(str(CFG), json.dumps({}, ensure_ascii=False))


@section("4 ZCode 工具入库带 id/pool、next_id 递增、老条目先补号（区块异常）")
def s4():
    src = DATA / "add_src.png"
    src.write_bytes(b"\x89PNG smoke")
    mkimg("_zcode/zc_old.png")
    write_stickers({"_settings": {}, "_zcode": {"items": [
        {"file": "_zcode/zc_old.png", "desc": "", "tags": ["ZCode"],
         "uses": 0, "added": 0}]}})
    r1 = S.t_qq_sticker_add({"path": str(src)})
    pool = load_stickers().get("_zcode", {})
    items = pool.get("items", [])
    ids = [x.get("id") for x in items]
    chk("4a 无 id 老条目先补号（id=1）、新条目 id=2、next_id=3（号不冲突）",
        ids == [1, 2] and pool.get("next_id") == 3, (ids, pool.get("next_id")))
    new = items[-1] if len(items) >= 2 else {}
    chk("4b 新条目带 id=2、pool=_zcode、tags=[ZCode]、file=_zcode/zc_*",
        new.get("id") == 2 and new.get("pool") == "_zcode"
        and new.get("tags") == ["ZCode"]
        and str(new.get("file", "")).startswith("_zcode/zc_"), new)
    chk("4c 图片确实复制进 _zcode 子目录",
        os.path.isfile(os.path.join(str(STK), "_zcode",
                                    os.path.basename(str(new.get("file", ""))))),
        new.get("file"))
    chk("4d 返回 ok=true 且 file 与条目一致",
        r1.get("ok") is True and r1.get("file") == new.get("file"), r1)
    r2 = S.t_qq_sticker_add({"path": str(src)})
    pool2 = load_stickers().get("_zcode", {})
    ids2 = [x.get("id") for x in pool2.get("items", [])]
    chk("4e 第二次入库 id=3、next_id=4",
        ids2 == [1, 2, 3] and pool2.get("next_id") == 4, (ids2, pool2.get("next_id")))
    set_app_cfg({"bot_qq": "10086", "owner_qq": "10086",
                 "zcode_bridge_enabled": True, "zcode_sticker_enabled": False})
    r3 = S.t_qq_sticker_add({"path": str(src)})
    chk("4f 开关关掉照旧入不了库（原有门控不变）", r3.get("ok") is False, r3)
    set_app_cfg({"bot_qq": "10086", "owner_qq": "10086",
                 "zcode_bridge_enabled": True, "zcode_sticker_enabled": True})


@section("5 空描述退避与熔断（区块异常）")
def s5():
    mkimg("b1.png")
    mkimg("b2.png")
    write_stickers({"_settings": {}, "_global": {"next_id": 3, "items": [
        item(1, "b1.png"), item(2, "b2.png")]}})
    A._sticker_desc_fail.clear()
    stub = DescStub(empty_names={"b1.png", "b2.png"})
    restore = swap_desc(stub)
    try:
        A.describe_all_stickers()
        k1 = A._sticker_desc_key("_global", {"id": 1, "file": "b1.png"})
        k2 = A._sticker_desc_key("_global", {"id": 2, "file": "b2.png"})
        chk("5a 两条都拿回空 → 退避表记两键（键=池名+id）",
            set(A._sticker_desc_fail) == {k1, k2}, set(A._sticker_desc_fail))
        LOGS.clear()
        A.describe_all_stickers()
        chk("5b 1 小时内不再问（第二轮零调用）", len(stub.calls) == 2, stub.calls)
        chk("5b' 退避常量 = 3600 秒", A._STICKER_DESC_BACKOFF == 3600,
            getattr(A, "_STICKER_DESC_BACKOFF", None))
        A._sticker_desc_fail[k1] = time.time() - 3601
        LOGS.clear()
        A.describe_all_stickers()
        chk("5c 过了退避窗口会再问（第三轮恰好补问 b1）",
            len(stub.calls) == 3 and stub.calls[-1] == "b1.png", stub.calls)
        write_stickers({"_settings": {}, "_global": {"next_id": 3, "items": [
            item(1, "b1.png")]}})
        LOGS.clear()
        A.describe_all_stickers()
        chk("5d 条目被删后退避键清掉（b2 的键没了、b1 的还在）",
            k2 not in A._sticker_desc_fail and k1 in A._sticker_desc_fail,
            dict(A._sticker_desc_fail))
    finally:
        restore()

    # 熔断：6 条全空 → 恰好问 5 次、STOP 行、本轮结束
    names = ["c%d.png" % i for i in range(1, 7)]
    for n in names:
        mkimg(n)
    write_stickers({"_settings": {}, "_global": {"next_id": 7, "items": [
        item(i, n) for i, n in enumerate(names, start=1)]}})
    A._sticker_desc_fail.clear()
    LOGS.clear()
    stub2 = DescStub(empty_names=set(names))
    restore2 = swap_desc(stub2)
    try:
        A.describe_all_stickers()
    finally:
        restore2()
    chk("5e 连续 5 次空描述熔断：只问 5 次（第 6 条本轮不再问）",
        len(stub2.calls) == 5, stub2.calls)
    chk("5f 日志有 AGENT_STICKER_DESC_STOP streak=5",
        "AGENT_STICKER_DESC_STOP streak=5" in LOGS, list(LOGS))
    chk("5g STAT pending=5 fail=5（本轮经手未成的都算欠账）",
        "AGENT_STICKER_DESC_STAT pending=5 fail=5" in LOGS, list(LOGS))
    chk("5h 熔断常量 = 5", A._STICKER_DESC_STOP_STREAK == 5,
        getattr(A, "_STICKER_DESC_STOP_STREAK", None))


class _StopLoop(Exception):
    pass


@section("6 定时线程：15 秒首跑、之后每 600 秒、异常不杀线程（区块异常）")
def s6():
    real_sleep = time.sleep
    calls = []

    def fake_sleep(sec):
        calls.append(sec)
        if len(calls) >= 3:
            raise _StopLoop()

    desc_calls = [0]

    def fake_desc():
        desc_calls[0] += 1
        if desc_calls[0] == 2:
            raise RuntimeError("模拟一轮中间炸掉")

    old_sleep = time.sleep
    old_desc = A.describe_all_stickers
    old_hook = threading.excepthook
    time.sleep = fake_sleep
    A.describe_all_stickers = fake_desc

    def quiet_hook(args):
        """测试停车哨兵 _StopLoop 从线程栈冒出来属预期，别打印 traceback。"""
        if args.exc_type is not _StopLoop:
            old_hook(args)
    threading.excepthook = quiet_hook
    LOGS.clear()
    try:
        th = threading.Thread(target=A._sticker_desc_loop, daemon=True)
        th.start()
        th.join(timeout=10)
    finally:
        time.sleep = old_sleep
        A.describe_all_stickers = old_desc
        threading.excepthook = old_hook
    chk("6a sleep 序列 [15, 600, 600]：15 秒首跑、之后每 600 秒",
        calls == [15, 600, 600], calls)
    chk("6b 第二轮描述抛异常后线程没死（继续走到第三次 sleep）",
        desc_calls[0] == 2 and len(calls) == 3, (desc_calls, calls))
    chk("6c 异常记了日志（AGENT_STICKER_DESC_LOOP_FAIL）且线程已退出",
        any(str(x).startswith("AGENT_STICKER_DESC_LOOP_FAIL") for x in LOGS)
        and not th.is_alive(), list(LOGS))
    chk("6d 重看间隔是模块常量 600 秒", A.STICKER_DESC_INTERVAL == 600,
        getattr(A, "STICKER_DESC_INTERVAL", None))


@section("7 静态钉住：启动点换成常驻线程（区块异常）")
def s7():
    src = open(os.path.join("plugins", "qq-bot", "scripts", "qq_bot_agent.py"),
               encoding="utf-8").read()
    chk("7a 启动点换成 _sticker_desc_loop 常驻线程",
        "threading.Thread(target=_sticker_desc_loop, daemon=True).start()" in src
        and "lambda: (time.sleep(15), describe_all_stickers())" not in src, None)


def main():
    s1_paths()
    s1_backoff()
    s2()
    s3()
    s4()
    s5()
    s6()
    s7()
    shutil.rmtree(_TMP, ignore_errors=True)
    print()
    print("失败 %d 项" % len(fails) if fails else "全部通过")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
