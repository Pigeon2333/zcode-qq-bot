# -*- coding: utf-8 -*-
"""表情包「用过N次」计数冒烟（离线：不联网、不读写生产 ~/.zcode-qq-bot）。

覆盖（对应 2026-12-02 施工单 A 节）：
  1 发送段计数：走真实的发送单元（_send_stickers：原 _process_impl 发送段的
   抽出函数），假 daemon 只记录 send_image——两个 id 一轮各 +1、再发一轮累加；
  2 GET /api/stickers 叠加显示：stickers.json uses=0、sticker_uses.json=3 →
    接口返回 uses=3（读时叠加，不改 stickers.json）；
  3 sticker_uses.json 不存在 / 坏 JSON / 结构不对 → 当作空、不报错；
  4 专属库与通用库同一个 id → 记在命中的那一个池（sticker_lookup 抽出单元，
    sticker_file_path 只回 path 的对外行为不变）；
  5 计数落盘抛异常 → 发送照常、不抛到上层（只记日志）。

隔离方式：import 被测模块前把 QQBOT_DATA_DIR 指到 tempfile.mkdtemp()；跑完删。
用法：python BOT_REPORTS/_smoke_sticker_uses.py
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile
import urllib.parse

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 前：DATA_DIR 等模块常量在 import 时定死）
_TMP = tempfile.mkdtemp(prefix="qqbot_sticker_uses_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import qq_bot_agent as A  # noqa: E402
import qq_admin_ui as U  # noqa: E402

DATA_DIR = pathlib.Path(_TMP)
STICKERS_ROOT = DATA_DIR / "stickers"

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra)[:200] if extra else ""))
    if not cond:
        fails.append(name)


# 两条内容不同的「图片」字节（无解码方，只要求扩展名合法 + 磁盘上存在）
RAW_A = b"\x89PNG\r\n\x1a\n" + b"A" * 32
RAW_B = b"\x89PNG\r\n\x1a\n" + b"B" * 32


def write_stickers(d):
    (DATA_DIR / "stickers.json").write_text(
        json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def write_uses(d):
    (DATA_DIR / "sticker_uses.json").write_text(
        json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def read_uses():
    try:
        return json.loads((DATA_DIR / "sticker_uses.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def setup_pools():
    """_global 两张（id 1/2）＋ 人设库两张（id 10，以及与通用库同 id 的 1）。"""
    for rel, raw in (("g1.png", RAW_A), ("g2.png", RAW_B),
                     (os.path.join("人设A", "p1.png"), RAW_B),
                     (os.path.join("人设A", "p10.png"), RAW_A)):
        p = STICKERS_ROOT / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
    write_stickers({
        "_settings": {"fav_enabled": True},
        "_global": {"next_id": 3, "items": [
            {"id": 1, "file": "g1.png", "pool": "", "tags": ["t1"],
             "desc": "通用一", "uses": 0, "added": 0},
            {"id": 2, "file": "g2.png", "pool": "", "tags": [],
             "desc": "通用二", "uses": 0, "added": 0}]},
        "人设A": {"next_id": 11, "items": [
            {"id": 10, "file": "人设A/p10.png", "pool": "人设A", "tags": [],
             "desc": "专属十", "uses": 0, "added": 0},
            {"id": 1, "file": "人设A/p1.png", "pool": "人设A", "tags": [],
             "desc": "专属一", "uses": 0, "added": 0}]}}
    )


class RecDaemon(object):
    """只记录发送；其余方法无副作用。"""

    def __init__(self):
        self.imgs = []
        self.sent = []
        self.acked = []

    def history(self, chat_type, chat_id, limit=30):
        return []

    def group_names(self):
        return {}

    def send(self, chat_type, chat_id, texts, **kw):
        self.sent.extend(texts)
        return {"ok": True}

    def send_image(self, chat_type, chat_id, path):
        self.imgs.append(path)

    def ack(self, ids):
        self.acked.extend(ids)

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False}
        return _noop


def ui_call(method, path, bodyq=None):
    """进程内直调 UiHandler（照 _smoke_uisec 的写法，不起服务）。"""
    import io as _io
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    data = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    h.headers = {"Content-Length": str(len(data))}
    h.rfile = _io.BytesIO(data)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


def section(label):
    """区块守护：区块里抛异常 → 该区块记一条 FAIL（输出行保持 PASS/FAIL 开头，
    不让 traceback 顶掉汇总行）。"""
    def deco(fn):
        def wrap():
            try:
                fn()
            except Exception as e:
                chk(label, False, repr(e))
        return wrap
    return deco


D_DAEMON = RecDaemon()
DESC = []


@section("1 发送段计数（区块异常）")
def s1():
    pairs = A._send_stickers(D_DAEMON, {"chat_type": "group", "chat_id": "g1", "id": "m1"},
                             [10, 1], "人设A", DESC)
    chk("1a 一轮两个 id：两张都发出、sent_desc 两条",
        len(D_DAEMON.imgs) == 2 and DESC == ["sticker:10", "sticker:1"],
        (D_DAEMON.imgs, DESC))
    uses = read_uses()
    chk("1b sticker_uses.json 出现 {池:{id:1}}：专属库 id10、id1 各 1 次",
        uses == {"人设A": {"10": 1, "1": 1}}, uses)
    chk("1c send_image 收到的是实际命中的专属库文件（两张都在 人设A/ 下）",
        all("人设A" in str(p) and os.path.isfile(str(p)) for p in D_DAEMON.imgs),
        D_DAEMON.imgs)
    A._send_stickers(D_DAEMON, {"chat_type": "group", "chat_id": "g1", "id": "m2"},
                     [1], "人设A", DESC)
    uses = read_uses()
    chk("1d 再发一轮同 id：累加为 2、别的 id 不动",
        uses == {"人设A": {"10": 1, "1": 2}}, uses)
    chk("1e id 没有的（不存在的 sid）不计数不发送",
        A._send_stickers(D_DAEMON, {"chat_type": "group", "chat_id": "g1", "id": "m3"},
                         [99], "人设A", DESC) == []
        and len(D_DAEMON.imgs) == 3
        and read_uses() == {"人设A": {"10": 1, "1": 2}},
        (len(D_DAEMON.imgs), read_uses()))


@section("2 GET /api/stickers 叠加显示（区块异常）")
def s2():
    write_uses({"人设A": {"1": 3}})
    code, body = ui_call("do_GET", "/api/stickers?pool=" +
                         urllib.parse.quote("人设A"))[0]
    items = {it.get("id"): it for it in (body.get("items") or [])}
    chk("2a 接口叠加：stickers.json uses=0 + 计数 3 → uses=3",
        code == 200 and items.get(1, {}).get("uses") == 3, (code, items.get(1)))
    chk("2b 没有计数记录的条目维持 stickers.json 的 uses",
        items.get(10, {}).get("uses") == 0, items.get(10))
    disk = json.loads((DATA_DIR / "stickers.json").read_text(encoding="utf-8"))
    chk("2c 叠加只改接口读数、不改 stickers.json",
        disk["人设A"]["items"][1]["uses"] == 0, disk["人设A"]["items"][1])


@section("3 文件缺失 / 坏 JSON / 结构不对（区块异常）")
def s3():
    (DATA_DIR / "sticker_uses.json").unlink()
    code, body = ui_call("do_GET", "/api/stickers?pool=_global")[0]
    items = {it.get("id"): it for it in (body.get("items") or [])}
    chk("3a 文件不存在 → 当作空、接口正常（uses 用 stickers.json 的值）",
        code == 200 and items.get(1, {}).get("uses") == 0, (code, items.get(1)))
    (DATA_DIR / "sticker_uses.json").write_text("这不是{JSON", encoding="utf-8")
    code, body = ui_call("do_GET", "/api/stickers?pool=_global")[0]
    chk("3b 坏 JSON → 当作空、不报错",
        code == 200 and all(it.get("uses") == 0 for it in body.get("items") or []), code)
    write_uses(["一", "二"])
    code, body = ui_call("do_GET", "/api/stickers?pool=_global")[0]
    chk("3c 结构不对（顶层是数组）→ 当作空、不报错",
        code == 200 and all(it.get("uses") == 0 for it in body.get("items") or []), code)
    write_uses({"_global": "不是字典"})
    code, body = ui_call("do_GET", "/api/stickers?pool=_global")[0]
    chk("3d 结构不对（池值不是字典）→ 当作空、不报错",
        code == 200 and all(it.get("uses") == 0 for it in body.get("items") or []), code)


@section("4 同 id 记在命中的那个池（区块异常）")
def s4():
    setup_pools()
    hit = A.sticker_lookup(1, "人设A")
    chk("4a 专属库与通用库同 id：带人设查 → 命中专属库（池名=人设名）",
        hit is not None and hit[1] == "人设A"
        and str(hit[0]).replace(chr(92), "/").endswith("人设A/p1.png"),
        hit)
    hit2 = A.sticker_lookup(1, "")
    chk("4b 不带人设查 → 命中通用库（池名=_global）",
        hit2 is not None and hit2[1] == "_global"
        and str(hit2[0]).replace(chr(92), "/").endswith("g1.png"), hit2)
    fp = A.sticker_file_path(1, "人设A")
    chk("4c sticker_file_path 对外行为不变（只回 path）",
        fp == hit[0], (fp, hit and hit[0]))
    A._send_stickers(D_DAEMON, {"chat_type": "group", "chat_id": "g1", "id": "m4"},
                     [1], "", DESC)
    chk("4d 按命中的池计数：这次落在 _global，专属库不动",
        read_uses() == {"_global": {"1": 1}}, read_uses())


@section("5 计数落盘抛异常 → 发送照常（区块异常）")
def s5():
    old_write = A.write_const

    def boom(path, text):
        raise RuntimeError("smoke: 落盘失败")

    A.write_const = boom
    n_before = len(D_DAEMON.imgs)
    ok = False
    try:
        A._send_stickers(D_DAEMON, {"chat_type": "group", "chat_id": "g1", "id": "m5"},
                         [10], "人设A", DESC)
        ok = len(D_DAEMON.imgs) == n_before + 1
    except Exception as e:
        chk("5z 异常细节", False, repr(e))
    finally:
        A.write_const = old_write
    chk("5a 计数落盘抛异常 → 发送照常、不抛到上层",
        ok and len(D_DAEMON.imgs) == n_before + 1, len(D_DAEMON.imgs))


def main():
    setup_pools()
    for fn in (s1, s2, s3, s4, s5):
        fn()
    shutil.rmtree(_TMP, ignore_errors=True)
    print()
    print("失败 %d 项" % len(fails) if fails else "全部通过 ✓")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
