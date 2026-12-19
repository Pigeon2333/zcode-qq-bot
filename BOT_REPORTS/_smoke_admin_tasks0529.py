# -*- coding: utf-8 -*-
"""U-2 冒烟（离线：不联网、不读写生产数据目录、不起真服务）。

覆盖（2026-12-10 施工单 U-2）：
  ① _zcode 池在管理台真能用：
    a _sticker_pool_ok 放行且只放行 "_zcode" 这一个下划线开头的名字；
    b GET /api/stickers 的 pools 在池存在时列出 ZCode、不存在时不列；
    c 缺 id 的老条目在读入口按 A-1 同一规则补号并落盘（next_id 缺失时从
      现有最大整数 id+1 起；next_id 偏小时以其与 max+1 的较大者为起点）；
    d 上传 / 库间同步（目标不存在自动建，同人设库做法）/ QQ 收藏同步选
      _zcode 都能过（sync-qq 的远端拉取打桩）；缩略图、改备注、删除可用。
  ② 表情库同步 job 化：
    a POST 立即回 200 与 {task:id}；
    b 任务结束后 /api/task/status 的 result 里 copied/skipped/missing 正确；
    c 进度递增：直调 stickers_sync_pools(on_progress=…) 的 (done,total) 序列
      单调；端点任务里 task_update 收到 phase="sync"、pct 递增、msg=已处理 i/N；
    d 失败如实：from==to → 任务 done、result.ok=False、error 带原因。
  ③ 页面：syncPools 走 runTask('同步表情库'，不再普通 POST /api/stickers-sync；
    backupNow 与 /api/backup-now 已由 U-3b 接进度卡（钉新状态：前端走
    runTask('数据备份'、端点包 task_start 回 {task:id}）——本单曾钉「原样」，
    U-3b 落地后改为钉新状态（U-3b 主会话裁决按 U-2 改 sticker_sync 的先例）；
    QQ 收藏同步这次不动（仍是普通 POST，不对称如实保留）。
  ④ 页面源码：ZCode 联动页新文案在；内置页白名单含 biliPageHtml 与 larkPage。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到 tempfile.mkdtemp()；服务端
处理器用 UiHandler.__new__ 直调（不起服务，照 _smoke_sticker_sync.py）；
sync-qq 的远端拉取与 task_update 在测试内打桩；跑完删临时目录。
用法：python BOT_REPORTS/_smoke_admin_tasks0529.py
"""
import base64
import io
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time

sys.dont_write_bytecode = True
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
SRC_UI = SCRIPTS / "qq_admin_ui.py"

_TMP = tempfile.mkdtemp(prefix="u2_admin_tasks_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

sys.path.insert(0, str(SCRIPTS))
import qq_admin_ui as U  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

DATA_DIR = pathlib.Path(_TMP)
fails = []

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SRC_POOL = "源库A"
DST_POOL = "目标库B"


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:300] if extra and not cond else ""))
    if not cond:
        fails.append(name)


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
    h._reply_bytes = lambda content_type, raw, cache_control="no-cache": \
        replies.append((200, {"__bytes__": content_type, "len": len(raw)}))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


def task_wait(tid, wait=10.0):
    """轮询 /api/task/status?id= 直到 done，返回 (status_dict, result)。"""
    t0 = time.time()
    while time.time() - t0 < wait:
        st = ui_call("do_GET", "/api/task/status?id=" + str(tid))[0][1]
        if st.get("done"):
            return st, st.get("result") or {"ok": st.get("ok")}
        time.sleep(0.03)
    return {"done": False}, {"ok": False, "error": "任务超时未结束"}


def setup_ab():
    put_img(SRC_POOL + "/s1.png", PNG + b"A")
    put_img(SRC_POOL + "/s2.png", PNG + b"B")
    put_img(SRC_POOL + "/s3.png", PNG + b"C")
    put_img(DST_POOL + "/b1.png", PNG + b"A")     # 内容与源的 s1 相同 → skipped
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
             "tags": ["原有"], "desc": "原有的一张", "uses": 9, "added": 100}]}})


def sync_and_wait(fr, to):
    replies = ui_call("do_POST", "/api/stickers-sync", {"from": fr, "to": to})
    code, b = replies[0]
    if code != 200 or not b.get("task"):
        return code, b, None
    st, res = task_wait(b["task"])
    return code, res, st


def rule_next_id(pd):
    """A-1 的发号规则（照 agent._sticker_backfill_ids 的注释重述）：
    起点 = max(池 next_id（非整数忽略）, 现有最大整数 id+1, 1)。"""
    nxt = pd.get("next_id")
    if not (isinstance(nxt, int) and not isinstance(nxt, bool)):
        nxt = None
    max_id = 0
    for it in pd.get("items", []):
        if isinstance(it, dict) and isinstance(it.get("id"), int) \
                and not isinstance(it.get("id"), bool):
            max_id = max(max_id, it["id"])
    return max(nxt if nxt is not None else 1, max_id + 1, 1)


# ============================================================ ① _zcode 池
def t_zcode():
    ok = U._sticker_pool_ok
    chk("1a _sticker_pool_ok 只放行 _zcode 这一个下划线开头的名字",
        ok("_zcode") is True
        and all(ok(x) is False for x in ("_settings", "_other", "_x", "_"))
        and ok("_global") is False          # 调用点单独特判，尺子本身不变
        and ok("人设库") is True and ok("a/b") is False,
        [(x, ok(x)) for x in ("_zcode", "_settings", "_other", "_global")])
    # 池不存在时下拉不列 ZCode
    setup_ab()
    pools0 = ui_call("do_GET", "/api/stickers")[0][1].get("pools", [])
    chk("1b _zcode 池不存在 → pools 不列 ZCode",
        all(p.get("id") != "_zcode" for p in pools0), pools0)
    # 上传到 _zcode
    r = ui_call("do_POST", "/api/stickers/upload",
                {"pool": "_zcode", "filename": "x.png",
                 "data_b64": base64.b64encode(PNG + b"Z").decode("ascii"),
                 "tags": "ZCode", "desc": "ZCode 出的图"})[0]
    chk("1c 上传选 _zcode → 200、文件落 stickers/_zcode/、条目登记在池里",
        r[0] == 200 and r[1].get("ok") is True
        and (DATA_DIR / "stickers" / "_zcode").is_dir()
        and any(str(it.get("file", "")).startswith("_zcode/")
                for it in read_stickers().get("_zcode", {}).get("items", [])),
        (r[0], r[1]))
    # 池存在后下拉列出
    pools1 = ui_call("do_GET", "/api/stickers")[0][1].get("pools", [])
    chk("1b' _zcode 池存在 → pools 列 {id:_zcode, label:ZCode}",
        {"id": "_zcode", "label": "ZCode"} in pools1, pools1)
    # 读入口补号：两个条目缺 id、一个整数 id=5、无 next_id；next_id 偏小的对照池
    put_img("_zcode/zc_a.png", PNG + b"a")
    put_img("_zcode/zc_b.png", PNG + b"b")
    put_img("_zcode/zc_c.png", PNG + b"c")
    d = read_stickers()
    d["_zcode"] = {"items": [
        {"file": "_zcode/zc_a.png", "pool": "_zcode", "desc": "甲", "uses": 0},
        {"id": 5, "file": "_zcode/zc_b.png", "pool": "_zcode", "desc": "乙",
         "uses": 0},
        {"file": "_zcode/zc_c.png", "pool": "_zcode", "desc": "丙", "uses": 0}]}
    d["_lowpool"] = {"next_id": 3, "items": [
        {"id": 9, "file": SRC_POOL + "/s1.png", "pool": SRC_POOL, "uses": 0},
        {"file": SRC_POOL + "/s2.png", "pool": SRC_POOL, "uses": 0}]}
    write_stickers(d)
    got = ui_call("do_GET", "/api/stickers?pool=_zcode")[0][1]
    items = got.get("items", [])
    ids = [it.get("id") for it in items]
    zc_on_disk = read_stickers().get("_zcode", {})
    expect_start = rule_next_id({"items": d["_zcode"]["items"]})
    chk("1d 缺 id 老条目按 A-1 规则补号（列表顺序、起点=max(next_id缺省,最大id+1,1)）",
        ids[:1] == [expect_start] and ids[1] == 5
        and ids[2] == expect_start + 1
        and zc_on_disk.get("next_id") == expect_start + 2,
        {"ids": ids, "expect_start": expect_start, "disk": zc_on_disk})
    low_disk = read_stickers().get("_lowpool", {})
    chk("1d' next_id 偏小的池：起点取 max(next_id, 最大id+1)＝10，回写 next_id=11",
        low_disk.get("next_id") == 11
        and [it.get("id") for it in low_disk.get("items", [])] == [9, 10],
        low_disk)
    chk("1d\" 补号已落盘（第二次 GET 不再改号）",
        (DATA_DIR / "stickers.json").read_text(encoding="utf-8").count(
            '"_zcode"') > 0
        and ui_call("do_GET", "/api/stickers?pool=_zcode")[0][1].get(
            "items")[0].get("id") == ids[0], ids)
    # 缩略图 / 改备注 / 删除
    tb = ui_call("do_GET", "/api/stickers/thumb?pool=_zcode&id=%s" % (ids[0],))[0]
    chk("1e _zcode 条目缩略图可用（回图片字节）",
        tb[1].get("__bytes__") == "image/png" and tb[1].get("len", 0) > 0, tb)
    up = ui_call("do_POST", "/api/stickers/update",
                 {"pool": "_zcode", "id": ids[0], "desc": "改过的备注"})[0]
    after_up = [it for it in read_stickers().get("_zcode", {}).get("items", [])
                if it.get("id") == ids[0]]
    chk("1e' 改备注对 _zcode 条目可用",
        up[0] == 200 and up[1].get("ok") is True
        and after_up and after_up[0].get("desc") == "改过的备注", (up, after_up))
    target_file = DATA_DIR / "stickers" / "_zcode" / "zc_c.png"
    de = ui_call("do_POST", "/api/stickers/delete",
                 {"pool": "_zcode", "id": ids[2]})[0]
    chk("1e\" 删除 _zcode 条目可用（条目移除、文件清掉）",
        de[0] == 200 and de[1].get("ok") is True
        and all(it.get("id") != ids[2]
                for it in read_stickers().get("_zcode", {}).get("items", []))
        and not target_file.exists(), (de, target_file))
    # 库间同步：目标 _zcode 不存在 → 自动建（同人设库做法）
    d2 = read_stickers()
    d2.pop("_zcode", None)
    write_stickers(d2)
    shutil.rmtree(DATA_DIR / "stickers" / "_zcode", ignore_errors=True)
    code, res, _st = sync_and_wait(SRC_POOL, "_zcode")
    zc = read_stickers().get("_zcode", {})
    chk("1f 同步目标 _zcode 不存在 → 自动建、copied 3、next_id=4、文件在 _zcode/ 子目录",
        code == 200 and res.get("ok") is True and res.get("copied") == 3
        and isinstance(zc, dict) and zc.get("next_id") == 4
        and len(zc.get("items", [])) == 3
        and all(str(it.get("file", "")).startswith("_zcode/") for it in zc.get("items", [])),
        (code, res, zc.get("next_id")))
    # QQ 收藏同步选 _zcode：远端拉取打桩，验证过得了库名这一关
    orig = U.sync_qq_favorite_stickers
    U.sync_qq_favorite_stickers = lambda pool, count: (1, 0, 1)
    try:
        rq = ui_call("do_POST", "/api/stickers/sync-qq",
                     {"pool": "_zcode", "count": 100})[0]
        chk("1g QQ 收藏同步选 _zcode → 过库名校验、走远端拉取桩（200）",
            rq[0] == 200 and rq[1].get("ok") is True
            and rq[1].get("added") == 1, rq)
        rq2 = ui_call("do_POST", "/api/stickers/sync-qq",
                      {"pool": "_nope", "count": 100})[0]
        chk("1g' 其它 _ 开头名字照旧拒绝（库名非法 400）",
            rq2[0] == 400 and "库名非法" in str(rq2[1].get("error", "")), rq2)
    finally:
        U.sync_qq_favorite_stickers = orig


# ============================================================ ② 同步 job 化
def t_task():
    setup_ab()
    updates = []
    orig_update = U.task_update

    def rec_update(tid, phase=None, pct=None, msg=None):
        updates.append({"phase": phase, "pct": pct, "msg": msg})
        return orig_update(tid, phase=phase, pct=pct, msg=msg)

    U.task_update = rec_update
    try:
        post = ui_call("do_POST", "/api/stickers-sync",
                       {"from": SRC_POOL, "to": DST_POOL})[0]
        tid = post[1].get("task")
        chk("2a POST 立即回 200、{task:id}（不在请求线程里同步跑完）",
            post[0] == 200 and post[1].get("ok") is True
            and isinstance(tid, str) and tid, post)
        if tid:
            st, res = task_wait(tid)
        else:
            st, res = {"done": False}, {"ok": False, "error": "响应里没有 task id"}
        chk("2b 任务结束 result 三个计数正确（copied 2 / skipped 1 / missing 0）",
            st.get("done") is True and res.get("ok") is True
            and res.get("copied") == 2 and res.get("skipped") == 1
            and res.get("missing") == 0, (st, res))
        syncs = [u for u in updates if u.get("phase") == "sync"]
        pcts = [u["pct"] for u in syncs if u.get("pct") is not None]
        chk("2c 任务里有 phase=sync 的进度：pct 递增、msg=已处理 i/N",
            len(syncs) >= 2 and pcts == sorted(pcts) and len(set(pcts)) == len(pcts)
            and all("已处理" in str(u.get("msg", "")) for u in syncs),
            syncs)
        # 直调函数级：on_progress 序列单调到满格
        rec = []
        U.stickers_sync_pools(SRC_POOL, DST_POOL,
                              on_progress=lambda d, n: rec.append((d, n)))
        dones = [x[0] for x in rec]
        chk("2c' 直调 on_progress：每张回调一次、done 单调、最后报满格",
            len(rec) == 3 and dones == sorted(dones) and rec[-1] == (3, 3)
            and all(n == 3 for _d, n in rec), rec)
    finally:
        U.task_update = orig_update
    # 失败如实
    code, res, st = sync_and_wait(SRC_POOL, SRC_POOL)
    chk("2d from==to → 任务 done、result.ok=False、error 如实",
        code == 200 and st.get("done") is True and st.get("phase") == "error"
        and res.get("ok") is False
        and "源库和目标库不能相同" in str(res.get("error", "")), (st, res))
    nf = ui_call("do_GET", "/api/task/status?id=no-such-task")[0]
    chk("2e 查不到的任务回 404（既有行为不变）",
        nf[0] == 404 and nf[1].get("ok") is False, nf)


# ============================================================ ③④ 页面源码
def t_page():
    page = _ui_page.ui_source(str(SCRIPTS))  # WP-36：单文件形态（已归一 LF）
    script = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
    chk("3a syncPools 走进度卡：runTask('同步表情库','/api/stickers-sync',{from,to})",
        "runTask('同步表情库','/api/stickers-sync',{from,to})" in page, "")
    chk("3a' 页面脚本不再普通 POST /api/stickers-sync（只剩 runTask 这一处引用）",
        script.count("/api/stickers-sync") == 1
        and "api('/api/stickers-sync'" not in page, "")
    chk("3b backupNow 已由 U-3b 接进度卡（runTask('数据备份'，不再普通 POST）",
        "async function backupNow(){" in page
        and "runTask('数据备份','/api/backup-now')" in page
        and "api('/api/backup-now',{method:'POST'})" not in page, "")
    chk("3b' /api/backup-now 端点已由 U-3b job 化（包 task_start、立即回 {task:id}）",
        'task_start("数据备份"' in page
        and '_A._backup_data(on_progress=_prog)' in page, "")
    chk("3c QQ 收藏同步这次不动（仍是普通 POST /api/stickers/sync-qq）",
        "api('/api/stickers/sync-qq'" in page, "")
    chk("4a ZCode 联动页新文案在（自动补描述、进 ZCode 库、可同步）",
        "入库后机器人会自动补上画面描述（通常几分钟内）" in page
        and "「表情包」页的 ZCode 库里，可以同步到别的库" in page
        and "视觉描述由机器人自动补全后即可在聊天中使用" not in page, "")
    chk("4b 白名单含 biliPageHtml 与 larkPage（四个内置页函数）",
        "const _PL_BUILTIN_PAGES=['qqChatImpPage','wxChatImpPage',"
        "'biliPageHtml','larkPage'];" in page, "")
    chk("4b' _PHASE_TXT 有 sync 阶段词「同步」",
        "sync:'同步'" in page, "")


def t_next_id():
    """下一个可用 id 的起点（2026-12-10 独立审查补钉：这条规则原先没有断言守，
    把实现退回「没有 next_id 就从 1 起」的旧行为时冒烟照样全绿）。"""
    chk("5a 池里登记了整数 next_id 就用它",
        U._sticker_pool_next_id({"p": {"next_id": 9, "items": [{"id": 3}]}}, "p") == 9)
    chk("5b 没有 next_id → 现有最大整数 id + 1（bool、非整数 id 不算）",
        U._sticker_pool_next_id({"p": {"items": [{"id": 6}, {"id": "x"}, {"id": True}, {}]}}, "p") == 7)
    chk("5b2 最大的「整数」是布尔（True）不算数：只有它时下一个仍是 1；next_id 是 True 也按坏值处理",
        U._sticker_pool_next_id({"p": {"items": [{"id": True}]}}, "p") == 1
        and U._sticker_pool_next_id({"p": {"next_id": True, "items": [{"id": 5}]}}, "p") == 6)
    chk("5c next_id 是坏值（非整数）→ 同样从最大整数 id + 1 起",
        U._sticker_pool_next_id({"p": {"next_id": "9", "items": [{"id": 4}]}}, "p") == 5)
    chk("5d 一个条目都没有才是 1（含池不存在）",
        U._sticker_pool_next_id({"p": {"items": []}}, "p") == 1
        and U._sticker_pool_next_id({}, "nope") == 1)


def cleanup():
    shutil.rmtree(DATA_DIR, ignore_errors=True)


def main():
    try:
        t_zcode()
        t_task()
        t_page()
        t_next_id()
    finally:
        cleanup()
    print("汇总：%d 项失败" % len(fails))
    if fails:
        for f in fails:
            print("FAIL(汇总) " + f)
        sys.exit(1)


if __name__ == "__main__":
    main()
