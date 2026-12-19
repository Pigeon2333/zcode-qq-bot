# -*- coding: utf-8 -*-
"""表情包菜单「每库最多注入」设置冒烟（离线：不联网、不读写生产数据目录）。

覆盖（对应 2026-12-03 用户裁决：库里有多少注入多少；「每库最多注入」做成
设置项，默认不限，取代写死的 12/20）：
  1 缺键 → 25 张的库出 25 行（全出）；
  2 cap=20 → 20 行；cap=7 → 7 行（键走真 POST 路径登记，读取函数不打桩）；
  3 坏值当 0：手工文件写 "abc" / -5 / true → 全出；POST "abc" → 400；
  4 cap=1000 → POST 钳到 200 存盘、250 张的库出 200 行；
  5 build_messages 层面：25 张库默认注入 25 行；cap=12 时 12 行，且除菜单行
    外与默认逐行相同（多出的 13 行菜单行原样少掉）；
  6 界面源码里有「每库最多注入」数字输入框与文案（字符串断言）。

隔离方式：import 被测模块前把 QQBOT_DATA_DIR 指到 tempfile.mkdtemp()；跑完删。
用法：python BOT_REPORTS/_smoke_sticker_menu.py
"""
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_TMP = tempfile.mkdtemp(prefix="qqbot_sticker_menu_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
pathlib.Path(_TMP, "app_config.json").write_text(
    json.dumps({"owner_qq": "10086"}), encoding="utf-8")

import qq_bot_agent as A  # noqa: E402
import qq_admin_ui as U  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码（页面脚本已抽到 assets/ui-page.js）
import qq_common as QC  # noqa: E402

DATA_DIR = pathlib.Path(_TMP)
CFG_PATH = DATA_DIR / "reply_config.json"
ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC_UI = ROOT / "plugins" / "qq-bot" / "scripts" / "qq_admin_ui.py"

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra)[:200] if extra else ""))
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


def write_cfg(d):
    A.write_const(str(CFG_PATH), json.dumps(d, ensure_ascii=False, indent=2))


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


def menu_rows(n_items, pool="_global"):
    """造一个 n_items 张的通用库并写 stickers.json。"""
    (DATA_DIR / "stickers").mkdir(parents=True, exist_ok=True)
    items = [{"id": i, "file": "m%d.png" % i, "pool": "", "tags": [],
              "desc": "第%d张" % i, "uses": 0, "added": 0}
             for i in range(1, n_items + 1)]
    (DATA_DIR / "stickers.json").write_text(json.dumps(
        {"_settings": {"fav_enabled": True},
         "_global": {"next_id": n_items + 1, "items": items}},
        ensure_ascii=False), encoding="utf-8")


def menu_lines():
    m = A.sticker_menu("")
    return [x for x in m.split("\n") if x.startswith("id=")]


def t_reader():
    # 缺键：config 文件不存在
    if CFG_PATH.exists():
        CFG_PATH.unlink()
    sr = A.sticker_menu_cap()
    chk("1a 缺键 → sticker_menu_cap()=0", sr == 0, sr)
    menu_rows(25)
    lines = menu_lines()
    chk("1b 缺键：25 张的库出 25 行（全出）", len(lines) == 25, len(lines))

    # cap=20 / cap=7 走真 POST 路径
    code, b = ui_call("do_POST", "/api/reply-config", {"sticker_menu_cap": 20})[0]
    got = A.sticker_menu_cap()
    chk("2a POST cap=20 → 200 ok、读取回 20、菜单 20 行",
        code == 200 and got == 20 and len(menu_lines()) == 20,
        (code, got, len(menu_lines())))
    ui_call("do_POST", "/api/reply-config", {"sticker_menu_cap": 7})
    got = A.sticker_menu_cap()
    chk("2b cap=7 → 菜单 7 行", got == 7 and len(menu_lines()) == 7,
        (got, len(menu_lines())))
    _, b3 = ui_call("do_GET", "/api/reply-config")[0]
    chk("2c GET 回读 sticker_menu_cap=7", b3.get("sticker_menu_cap") == 7,
        b3.get("sticker_menu_cap"))


def t_bad_values():
    # POST "abc" → 400
    code, b = ui_call("do_POST", "/api/reply-config", {"sticker_menu_cap": "abc"})[0]
    chk("3a POST 'abc' → 400", code == 400, (code, b))
    # 手工坏值（agent 读取兜底，不打桩）。口径照 qq_daemon._img_fetch_limit：
    # None/布尔 → 0；int() 失败 → 0；负数 → 0；小数与数字字符串取 int() 值
    cases = [
        ("abc", "字符串", 0, 25),
        (-5, "负数", 0, 25),
        (True, "布尔 true", 0, 25),
        (12.5, "小数", 12, 12),
        ("20", "数字字符串", 20, 20),
    ]
    for i, (v, label, want_cap, want_rows) in enumerate(cases):
        write_cfg({"sticker_menu_cap": v})
        got = A.sticker_menu_cap()
        chk("3b%s %s（%s）→ cap=%d、菜单 %d 行" % (chr(97 + i), json.dumps(v), label, want_cap, want_rows),
            got == want_cap and len(menu_lines()) == want_rows,
            (got, len(menu_lines())))


def t_clamp():
    ui_call("do_POST", "/api/reply-config", {"sticker_menu_cap": 1000})
    disk = json.loads(CFG_PATH.read_text(encoding="utf-8"))
    got = A.sticker_menu_cap()
    chk("4a POST cap=1000 → 钳到 200 存盘", disk.get("sticker_menu_cap") == 200
        and got == 200, (disk.get("sticker_menu_cap"), got))
    menu_rows(250)
    lines = menu_lines()
    chk("4b 250 张的库、cap=200 → 菜单 200 行", len(lines) == 200, len(lines))
    write_cfg({})   # 恢复缺键（不限）
    menu_rows(25)


# ---------------- 5 build_messages 层面 ----------------
FROZEN_TZ = {"iso": "2026-12-03", "weekday": "周四",
             "clock12": "中午12:00", "clock24": "12:00",
             "tz": "Asia/Shanghai", "hour": 12, "period": "中午"}


class PromptDaemon(object):
    def __init__(self, hist):
        self.hist = hist

    def history(self, chat_type, chat_id, limit=30):
        return self.hist[-limit:] if limit else self.hist

    def group_names(self):
        return {}

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False}
        return _noop


def mkmsg():
    return {"id": "s1", "chat_type": "group", "chat_id": "g1", "chat_name": "g1",
            "sender_id": "20001", "sender_name": "小明", "text": "随便聊聊",
            "trigger_reason": "chat_random", "message_id": "0", "image_urls": [],
            "at_me": False, "at_users": [], "has_reply": False, "reply_to": None,
            "reply_text": "", "face_count": 0}


@section("5 build_messages 层面（区块异常）")
def t_prompt():
    QC.tz_now_info = lambda: dict(FROZEN_TZ)
    sys_a, _ = A.build_messages(PromptDaemon([]), dict(mkmsg()))
    la = sys_a[0]["content"].split("\n")
    menu_a = [x for x in la if x.startswith("id=")]
    chk("5a build_messages 默认（不限）：25 张库注入 25 行菜单",
        len(menu_a) == 25, len(menu_a))
    ui_call("do_POST", "/api/reply-config", {"sticker_menu_cap": 12})
    sys_b, _ = A.build_messages(PromptDaemon([]), dict(mkmsg()))
    lb = sys_b[0]["content"].split("\n")
    menu_b = [x for x in lb if x.startswith("id=")]
    chk("5b cap=12：注入 12 行、取的是前 12 张", len(menu_b) == 12
        and menu_b == menu_a[:12], len(menu_b))
    rest_a = [x for x in la if not x.startswith("id=")]
    rest_b = [x for x in lb if not x.startswith("id=")]
    chk("5c cap=12：除菜单行外与默认逐行相同", rest_a == rest_b, len(rest_a))
    ui_call("do_POST", "/api/reply-config", {"sticker_menu_cap": 0})


@section("6 界面源码（区块异常）")
def t_ui():
    page = _ui_page.ui_source(str(SRC_UI.parent))  # WP-36：单文件形态（已归一 LF）
    chk("6a 页面有「每库最多注入」数字输入框",
        "每库最多注入" in page and 'id="smenucap"' in page, None)
    chk("6b 文案写清「0 = 不限，库里有多少给模型看多少」",
        "0 = 不限，库里有多少给模型看多少" in page, None)
    chk("6c 保存入口 saveStickerMenuCap 只传这一个键",
        "saveStickerMenuCap" in page
        and "{sticker_menu_cap:n}" in page, None)
    chk("6d 钳过的值写回输入框、且在保存成功之后（写回晚于 await saveKV）",
        "saveStickerMenuCap(this)" in page and "el.value=n" in page
        and page.index("await saveKV('/api/reply-config',{sticker_menu_cap:n}")
        < page.index("el.value=n"), None)


def main():
    t_reader()
    t_bad_values()
    t_clamp()
    t_prompt()
    t_ui()
    shutil.rmtree(_TMP, ignore_errors=True)
    print()
    print("失败 %d 项" % len(fails) if fails else "全部通过 ✓")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
