# -*- coding: utf-8 -*-
"""「同步当前表情库到指定表情库」冒烟（离线：不联网、不读写生产数据目录）。

覆盖（对应 2026-12-02 施工单 B 节；2026-12-10 U-2 起端点 job 化，POST 回
{task:id}、本冒烟轮询 /api/task/status 拿结果）：
  0 POST 立即回 200 与 {task:id}（不在线程里同步跑完才回）；
  1 合并：源 3 张、目标 1 张（其中一张与源内容相同）→ copied 2 / skipped 1；
    新文件落在目标库自己的目录、id 自增、desc/tags 带过去、uses=0、added 有值；
  2 幂等：再同步一次 → copied 0 / skipped 3；
  3 校验：from==to / 未知池 / "_settings" / 带路径分隔符 → 任务失败、result
    里的 error 如实（不再 400）；
  4 目标 _global 不存在 → 自动建；
  5 源文件缺失 → missing 计数、其余照常；
  6 目标池原有条目与文件一个不少（合并不删不覆盖）；
  7 界面：页面源码里有「同步当前表情库到」下拉与按钮（字符串断言）；
  8 长备注与多标签原样照抄（同步是库间复制，不做入口截断：150 字备注、12 个标签）；
  9 人设库同步（2026-12-03）：没建过的人设库当目标 → 自动建（9a/9b 幂等）；
    源库为空或文件全缺失 → 不落空壳库、stickers.json 不变（9c/9d）；
    未知目标任务失败且文案「目标库不存在」（9e）；下拉 pools 与同步端同源
    （9f）；loadStickerPool 函数体内刷新 _stPoolCount（9g）。

隔离方式：import 被测模块前把 QQBOT_DATA_DIR 指到 tempfile.mkdtemp()；服务端
处理器用 UiHandler.__new__ 直调（不起服务）；跑完删临时目录。
用法：python BOT_REPORTS/_smoke_sticker_sync.py
"""
import io
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time
import urllib.parse

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_TMP = tempfile.mkdtemp(prefix="qqbot_sticker_sync_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import qq_admin_ui as U  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码（页面脚本已抽到 assets/ui-page.js）

DATA_DIR = pathlib.Path(_TMP)
ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC_UI = ROOT / "plugins" / "qq-bot" / "scripts" / "qq_admin_ui.py"

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra)[:220] if extra else ""))
    if not cond:
        fails.append(name)


RAW_A = b"\x89PNG\r\n\x1a\n" + b"A" * 32
RAW_B = b"\x89PNG\r\n\x1a\n" + b"B" * 32
RAW_C = b"\x89PNG\r\n\x1a\n" + b"C" * 32

SRC_POOL = "源库A"
DST_POOL = "目标库B"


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


def setup_ab():
    """源库A 3 张（内容 A/B/C）；目标库B 1 张（内容与源的 A 相同）。"""
    put_img(os.path.join(SRC_POOL, "s1.png"), RAW_A)
    put_img(os.path.join(SRC_POOL, "s2.png"), RAW_B)
    put_img(os.path.join(SRC_POOL, "s3.png"), RAW_C)
    put_img(os.path.join(DST_POOL, "b1.png"), RAW_A)
    write_stickers({
        "_settings": {"fav_enabled": True},
        SRC_POOL: {"next_id": 4, "items": [
            {"id": 1, "file": SRC_POOL + "/s1.png", "pool": SRC_POOL,
             "tags": ["开心"], "desc": "第一张", "uses": 5, "added": 111},
            {"id": 2, "file": SRC_POOL + "/s2.png", "pool": SRC_POOL,
             "tags": ["生气"], "desc": "第二张", "uses": 0, "added": 112},
            {"id": 3, "file": SRC_POOL + "/s3.png", "pool": SRC_POOL,
             "tags": [], "desc": "", "uses": 2, "added": 113}]},
        DST_POOL: {"next_id": 2, "items": [
            {"id": 1, "file": DST_POOL + "/b1.png", "pool": DST_POOL,
             "tags": ["原有"], "desc": "原有的一张", "uses": 9, "added": 100}]}}
    )


def write_personas():
    """人设清单（隔离目录里补 personas/collection.json）：下划线键不算人设库。"""
    (DATA_DIR / "personas").mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "personas" / "collection.json").write_text(
        json.dumps({"_x": {}, "人设丙": {}, "人设丁": {}},
                   ensure_ascii=False, indent=2), encoding="utf-8")


def fresh_iso():
    """干净的隔离数据：清掉 stickers.json / stickers 目录，重建人设清单与源库。"""
    shutil.rmtree(DATA_DIR / "stickers", ignore_errors=True)
    (DATA_DIR / "stickers.json").unlink(missing_ok=True)
    write_personas()
    setup_ab()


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


_LAST_POST = (None, {})


def sync(fr, to, wait=10.0):
    """POST /api/stickers-sync（端点 job 化：200 + {task:id}），随后轮询
    /api/task/status?id= 直到 done，返回 (post_code, result)。失败任务的
    result 是 {ok: False, error: ...}。"""
    global _LAST_POST
    code, b = ui_call("do_POST", "/api/stickers-sync", {"from": fr, "to": to})[0]
    _LAST_POST = (code, b)
    if code != 200 or not b.get("task"):
        return code, b
    tid = str(b["task"])
    t0 = time.time()
    while time.time() - t0 < wait:
        st = ui_call("do_GET", "/api/task/status?id=" + tid)[0][1]
        if st.get("done"):
            return code, st.get("result") or {"ok": st.get("ok")}
        time.sleep(0.05)
    return code, {"ok": False, "error": "任务 %s 超时未结束" % tid}


def sync_fail(fr, to, needle):
    """同步任务失败且 error 里有指定文案（校验类失败现在走任务卡，不走 400）。"""
    _code, res = sync(fr, to)
    return _code == 200 and res.get("ok") is False \
        and needle in str(res.get("error", ""))


def main():
    setup_ab()
    # ---- 1 合并 ----
    code, b = sync(SRC_POOL, DST_POOL)
    chk("1-0 POST 立即回 200、{task:id}（job 化：不在请求线程里同步跑完才回）",
        _LAST_POST[0] == 200 and isinstance(_LAST_POST[1].get("task"), str)
        and _LAST_POST[1].get("task"),
        _LAST_POST)
    chk("1a 合并：copied 2 / skipped 1 / missing 0",
        code == 200 and b.get("ok") is True and b.get("copied") == 2
        and b.get("skipped") == 1 and b.get("missing") == 0, (code, b))
    d = read_stickers()
    dst = d.get(DST_POOL, {})
    items = dst.get("items", [])
    chk("1b 目标库现有 3 条、next_id 自增到 4",
        len(items) == 3 and dst.get("next_id") == 4, (len(items), dst.get("next_id")))
    new = [it for it in items if it.get("id") in (2, 3)]
    chk("1c 新条目 id 取 next_id 并自增（2、3）",
        sorted(it.get("id") for it in new) == [2, 3], sorted(it.get("id") for it in new))
    new_files = [it.get("file", "") for it in new]
    chk("1d 新文件落在目标库自己的目录且磁盘上存在",
        all(f.startswith(DST_POOL + "/") for f in new_files)
        and all((DATA_DIR / "stickers" / f).is_file() for f in new_files), new_files)
    descs = sorted(str(it.get("desc", "")) for it in new)
    tags_ok = all(("生气" in it.get("tags", [])) or (it.get("tags") == [])
                  for it in new)
    chk("1e desc / tags 照抄、uses=0、added 为当前时间戳",
        descs == ["", "第二张"] and tags_ok
        and all(it.get("uses") == 0 and isinstance(it.get("added"), int)
                and it["added"] > 0 for it in new), (descs, new))
    by_desc = {str(it.get("desc", "")): it for it in items}
    chk("1f 与目标已有内容相同的那张被跳过（目标里的原条目原样保留）",
        by_desc.get("原有的一张", {}).get("file") == DST_POOL + "/b1.png"
        and by_desc["原有的一张"].get("uses") == 9, by_desc.get("原有的一张"))

    # ---- 2 幂等 ----
    code, b = sync(SRC_POOL, DST_POOL)
    chk("2 再同步一次：copied 0 / skipped 3（幂等）",
        code == 200 and b.get("copied") == 0 and b.get("skipped") == 3, (code, b))
    chk("2b 目标库仍是 3 条（没有重复入库）",
        len(read_stickers().get(DST_POOL, {}).get("items", [])) == 3)

    # ---- 3 校验（U-2 起校验失败走任务卡：ok=False、error 如实）----
    chk("3a from == to → 任务失败「不能相同」",
        sync_fail(SRC_POOL, SRC_POOL, "源库和目标库不能相同"))
    chk("3b 未知源池 → 任务失败「源库不存在」",
        sync_fail("不存在的库", DST_POOL, "源库不存在"))
    chk("3c 未知目标池 → 任务失败「目标库不存在」",
        sync_fail(SRC_POOL, "不存在的库", "目标库不存在"))
    chk("3d _settings 不是池 → 任务失败（from）",
        sync_fail("_settings", DST_POOL, "_settings 不是表情库"))
    chk("3e _settings 不是池 → 任务失败（to）",
        sync_fail(SRC_POOL, "_settings", "_settings 不是表情库"))
    chk("3f 池名带 / → 任务失败「库名非法」", sync_fail(SRC_POOL, "a/b", "库名非法"))
    chk("3g 池名带 \\ → 任务失败「库名非法」", sync_fail(SRC_POOL, "a\\b", "库名非法"))
    chk("3h 池名带 .. → 任务失败「库名非法」", sync_fail(SRC_POOL, "a..b", "库名非法"))
    chk("3i 空 from/to → 任务失败「要指定源库和目标库」",
        sync_fail("", DST_POOL, "要指定源库和目标库")
        and sync_fail(SRC_POOL, "", "要指定源库和目标库"))

    # ---- 4 目标 _global 不存在 → 自动建 ----
    setup_ab()
    st = read_stickers()
    st.pop("_global", None)
    st.pop("items", None)
    write_stickers(st)
    code, b = sync(SRC_POOL, "_global")
    d = read_stickers()
    g = d.get("_global")
    chk("4a 目标 _global 不存在 → 自动建并复制 3 张",
        code == 200 and b.get("copied") == 3 and isinstance(g, dict)
        and len(g.get("items", [])) == 3 and g.get("next_id") == 4, (code, b, g))
    chk("4b 自动建的 _global 文件落在 stickers 根目录",
        isinstance(g, dict) and
        all(("/" not in it.get("file", "")) and
            (DATA_DIR / "stickers" / it.get("file", "x")).is_file()
            for it in g.get("items", [])),
        [it.get("file") for it in (g or {}).get("items", [])])

    # ---- 5 源文件缺失 → missing 计数 ----
    setup_ab()
    os.remove(DATA_DIR / "stickers" / SRC_POOL / "s2.png")
    code, b = sync(SRC_POOL, DST_POOL)
    d = read_stickers()
    dst_descs = sorted(str(it.get("desc", "")) for it in d.get(DST_POOL, {}).get("items", []))
    # s1 内容与目标已有相同 → skipped；s2 文件没了 → missing；s3 → copied
    chk("5a 源文件缺失 → missing 1、其余照常（copied 1 / skipped 1）",
        code == 200 and b.get("missing") == 1 and b.get("copied") == 1
        and b.get("skipped") == 1, (code, b))
    chk("5b 缺失的那张没有进目标库",
        dst_descs == ["", "原有的一张"], dst_descs)

    # ---- 6 合并不删不覆盖 ----
    setup_ab()
    b1_before = (DATA_DIR / "stickers" / DST_POOL / "b1.png").read_bytes()
    old_item = read_stickers()[DST_POOL]["items"][0]
    sync(SRC_POOL, DST_POOL)
    d = read_stickers()
    items_after = d[DST_POOL]["items"]
    chk("6a 目标原有条目还在且未被改动",
        items_after[0] == old_item, items_after[0])
    chk("6b 目标原有文件字节不变",
        (DATA_DIR / "stickers" / DST_POOL / "b1.png").read_bytes() == b1_before)
    chk("6c 源库条目原样（没被移动/删除）",
        len(d[SRC_POOL]["items"]) == 3
        and all((DATA_DIR / "stickers" / it.get("file", "x")).is_file()
                for it in d[SRC_POOL]["items"]))

    # ---- 7 界面控件（页面源码字符串断言）----
    page = _ui_page.ui_source(str(SRC_UI.parent))  # WP-36：单文件形态（已归一 LF）
    chk("7a 界面有「同步当前表情库到」下拉与按钮文案",
        "同步当前表情库到" in page and "syncPools" in page, None)
    chk("7b 确认文案说明「内容相同的会跳过、不删不覆盖」",
        "内容相同的会跳过" in page and "不会删除或覆盖" in page, None)
    chk("7c 没有其它库时按钮置灰并提示「没有其他表情库」",
        "没有其他表情库" in page, None)
    chk("7d 新端点只在 POST 用到（页面走 /api/stickers-sync）",
        "/api/stickers-sync" in page, None)

    # ---- 8 长备注与多标签原样照抄（同步是库间复制，不做入口截断）----
    setup_ab()
    d0 = read_stickers()
    long_desc = "很" * 150
    many_tags = ["标签%d" % i for i in range(12)]
    d0[SRC_POOL]["items"][1]["desc"] = long_desc      # update 端点允许到 200 字
    d0[SRC_POOL]["items"][1]["tags"] = many_tags      # update 端点允许到 15 个
    write_stickers(d0)
    code, b = sync(SRC_POOL, DST_POOL)
    new_item = next((it for it in read_stickers().get(DST_POOL, {}).get("items", [])
                     if it.get("id") == 2), None)
    chk("8a 150 字备注原样照抄（不被截成 100 字）",
        code == 200 and b.get("copied") == 2 and new_item is not None
        and new_item.get("desc") == long_desc,
        (code, b, len(str((new_item or {}).get("desc", "")))))
    chk("8b 12 个标签原样照抄",
        new_item is not None and new_item.get("tags") == many_tags,
        (new_item or {}).get("tags"))

    # ---- 9 人设库同步（下拉与同步端同源；空复制不落空壳库）----
    fresh_iso()
    code, b = sync(SRC_POOL, "人设丙")
    d = read_stickers()
    dst = d.get("人设丙", {})
    items = dst.get("items", [])
    chk("9a 没建过的人设库当目标 → 200、自动建、copied 3、next_id=4、3 条",
        code == 200 and b.get("ok") is True and b.get("copied") == 3
        and isinstance(dst, dict) and dst.get("next_id") == 4
        and len(items) == 3, (code, b))
    chk("9a2 新条目 id 1/2/3、file 落「人设丙/」且磁盘存在、pool=人设丙",
        sorted(it.get("id") for it in items) == [1, 2, 3]
        and all(str(it.get("file", "")).startswith("人设丙/")
                and (DATA_DIR / "stickers" / str(it.get("file"))).is_file()
                and it.get("pool") == "人设丙" for it in items),
        [(it.get("id"), it.get("file"), it.get("pool")) for it in items])
    by_desc9 = {str(it.get("desc", "")): it for it in items}
    chk("9a3 desc/tags 照抄、uses=0",
        by_desc9.get("第一张", {}).get("tags") == ["开心"]
        and by_desc9.get("第二张", {}).get("tags") == ["生气"]
        and all(it.get("uses") == 0 for it in items), list(items))

    code, b = sync(SRC_POOL, "人设丙")
    chk("9b 再同步一次 → copied 0 / skipped 3、目标仍 3 条（幂等）",
        code == 200 and b.get("copied") == 0 and b.get("skipped") == 3
        and len(read_stickers().get("人设丙", {}).get("items", [])) == 3, (code, b))

    fresh_iso()
    d0 = read_stickers()
    d0[SRC_POOL]["items"] = []
    write_stickers(d0)
    before_bytes = (DATA_DIR / "stickers.json").read_bytes()
    code, b = sync(SRC_POOL, "人设丁")
    chk("9c 源库空 → copied 0、目标人设库不落空壳、stickers.json 逐字节不变",
        code == 200 and b.get("copied") == 0
        and "人设丁" not in read_stickers()
        and not (DATA_DIR / "stickers" / "人设丁").exists()
        and (DATA_DIR / "stickers.json").read_bytes() == before_bytes, (code, b))

    fresh_iso()
    for i in (1, 2, 3):
        os.remove(DATA_DIR / "stickers" / SRC_POOL / ("s%d.png" % i))
    code, b = sync(SRC_POOL, "人设丙")
    chk("9d 源文件全缺失 → copied 0 / missing 3、目标人设库不落空壳",
        code == 200 and b.get("copied") == 0 and b.get("missing") == 3
        and "人设丙" not in read_stickers()
        and not (DATA_DIR / "stickers" / "人设丙").exists(), (code, b))

    chk("9e 目标非池/非人设/非_global/_zcode → 任务失败「目标库不存在」",
        sync_fail(SRC_POOL, "不存在的库", "目标库不存在"))

    pools9 = ui_call("do_GET", "/api/stickers")[0][1].get("pools", [])
    results9 = []
    for p in pools9:
        if p.get("fav"):
            continue
        fresh_iso()
        code, b = sync(SRC_POOL, p["id"])
        results9.append((p["id"], code, b.get("copied")))
    chk("9f 下拉 pools（收藏库除外）逐个当目标同步端都接受",
        results9 and all(code == 200 and n == 3 for _pid, code, n in results9),
        results9)

    page9 = _ui_page.ui_source(str(SRC_UI.parent))  # WP-36：单文件形态（已归一 LF）
    m9 = re.search(r"function loadStickerPool\(pool\)\{.*?\}", page9, re.S)
    chk("9g loadStickerPool 函数体内刷新 _stPoolCount",
        m9 is not None and "_stPoolCount=" in m9.group(0),
        m9.group(0)[:150] if m9 else "function not found")

    shutil.rmtree(_TMP, ignore_errors=True)
    print()
    print("失败 %d 项" % len(fails) if fails else "全部通过 ✓")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
