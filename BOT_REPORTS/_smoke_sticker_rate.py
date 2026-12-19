# -*- coding: utf-8 -*-
"""表情包使用频率冒烟（离线：不联网、不读写生产 ~/.zcode-qq-bot）。

覆盖（对应 2026-12-02 施工单 C 节）：
  1 两个键走真路径：POST /api/reply-config 存 sticker_rate_enabled/prob →
    文件里有 → GET 返回 → agent 的 sticker_rate() 读回（读取函数不打桩）；
    钳值与坏值各一条；agent 侧对坏值的兜底（非数字/负数→0.3、>1→1.0、
    enabled 只认布尔 True）；
  2 掷点：固定种子下 prob=1.0 全中、0.0 全不中、0.5 落在 100–200；
  3 同一条消息多次读取一致；开关关时 msg 上没有这个键；
  4 提示词：群聊/私聊/主人/@、历史长短、v1 与 v2 两种提示词形态——
    a 开关关输出含「## 可用表情包」；b 开＋掷中＝与 a 只差克制规则那一行
    （「约七八条…」→「有贴合语境的才发、没有就不发」），菜单逐字节相同；
    c 开＋没掷中＝整段菜单消失、其余与 a 相同；
  5 没掷中：parse_reply 结果的 sticker_ids 被清空、send_image 没被调、
    有 AGENT_STICKER_ROLL_OFF 日志；掷中时表情照发（180 秒硬频控仍生效）；
  6 主人明确要表情 → prob=0 也掷中；非主人按 prob；正则命中/不命中样例；
  7 界面：页面源码里有「表情包使用频率」卡片（开关、滑块、说明文案）。

隔离方式：import 被测模块前把 QQBOT_DATA_DIR 指到 tempfile.mkdtemp()；模型调用
与 out 日志打桩；跑完删临时目录。
用法：python BOT_REPORTS/_smoke_sticker_rate.py
"""
import io
import json
import os
import pathlib
import random
import re
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_TMP = tempfile.mkdtemp(prefix="qqbot_sticker_rate_iso_")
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

OWNER_QQ = "10086"
fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra)[:220] if extra else ""))
    if not cond:
        fails.append(name)


def call_safe(fn, *a, **k):
    try:
        return fn(*a, **k)
    except Exception as e:
        return ("__EXC__", repr(e))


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


def read_cfg():
    try:
        return json.loads(CFG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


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


def enable_cfg(on, prob=0.3):
    write_cfg({"sticker_rate_enabled": bool(on), "sticker_rate_prob": prob})


@section("1 键登记（区块异常）")
def t_keys():
    # 走真实 POST 处理函数登记键
    code, b = ui_call("do_POST", "/api/reply-config",
                      {"sticker_rate_enabled": True, "sticker_rate_prob": 0.7})[0]
    chk("1a POST 登记：返回 200 ok",
        code == 200 and b.get("ok") is True, (code, b))
    disk = read_cfg()
    chk("1b 文件里有键：enabled=True、prob=0.7",
        disk.get("sticker_rate_enabled") is True and disk.get("sticker_rate_prob") == 0.7, disk)
    _, b2 = ui_call("do_GET", "/api/reply-config")[0]
    chk("1c GET 回读：enabled=True、prob=0.7",
        b2.get("sticker_rate_enabled") is True and b2.get("sticker_rate_prob") == 0.7,
        (b2.get("sticker_rate_enabled"), b2.get("sticker_rate_prob")))
    sr = call_safe(A.sticker_rate)
    chk("1d agent 的 sticker_rate() 读回 (True, 0.7)（真实读取函数）",
        not (isinstance(sr, tuple) and sr and sr[0] == "__EXC__") and sr == (True, 0.7), sr)
    ui_call("do_POST", "/api/reply-config", {"sticker_rate_prob": 5})
    _, b3 = ui_call("do_GET", "/api/reply-config")[0]
    chk("1e 钳值：prob=5 → 存成 1.0",
        b3.get("sticker_rate_prob") == 1.0, b3.get("sticker_rate_prob"))
    ui_call("do_POST", "/api/reply-config", {"sticker_rate_prob": -2})
    _, b4 = ui_call("do_GET", "/api/reply-config")[0]
    chk("1f 钳值：prob=-2 → 存成 0.0", b4.get("sticker_rate_prob") == 0.0,
        b4.get("sticker_rate_prob"))
    code5, _ = ui_call("do_POST", "/api/reply-config", {"sticker_rate_prob": "abc"})[0]
    chk("1g 坏值：prob='abc' → 400", code5 == 400, code5)
    _, b6 = ui_call("do_GET", "/api/reply-config")[0]
    chk("1h 坏值被拒后文件保持原值 0.0", b6.get("sticker_rate_prob") == 0.0,
        b6.get("sticker_rate_prob"))
    # 缺省默认
    CFG_PATH.unlink()
    _, b7 = ui_call("do_GET", "/api/reply-config")[0]
    chk("1i 缺省：enabled=False、prob=0.3",
        b7.get("sticker_rate_enabled") is False and b7.get("sticker_rate_prob") == 0.3,
        (b7.get("sticker_rate_enabled"), b7.get("sticker_rate_prob")))
    sr = call_safe(A.sticker_rate)
    chk("1j 缺省 sticker_rate() == (False, 0.3)", sr == (False, 0.3), sr)
    # agent 侧兜底（手工编辑文件的坏值）
    cases = [
        ({"sticker_rate_enabled": True, "sticker_rate_prob": "x"}, (True, 0.3), "prob 非数字→0.3"),
        ({"sticker_rate_enabled": True, "sticker_rate_prob": -1}, (True, 0.3), "prob 负数→0.3"),
        ({"sticker_rate_enabled": True, "sticker_rate_prob": 7}, (True, 1.0), "prob>1→1.0"),
        ({"sticker_rate_enabled": 1, "sticker_rate_prob": 0.5}, (False, 0.5), "enabled=1 不算开（只认布尔 True）"),
        ({"sticker_rate_enabled": "true"}, (False, 0.3), "enabled='true' 不算开"),
        ({"sticker_rate_prob": 0.9}, (False, 0.9), "没写 enabled 键→关"),
    ]
    for i, (cfg, want, label) in enumerate(cases):
        write_cfg(cfg)
        sr = call_safe(A.sticker_rate)
        chk("1k agent 兜底 %s：期望 %s" % (chr(97 + i), label), sr == want, sr)


@section("2/3 掷点（区块异常）")
def t_roll():
    enable_cfg(True, 1.0)
    random.seed(410)
    hits = 0
    for i in range(300):
        m = {"sender_id": "20001", "text": "消息%d" % i}
        A.sticker_roll_apply(m)
        if m.get("_sticker_roll") is True:
            hits += 1
    chk("2a prob=1.0：300 条全部掷中", hits == 300, hits)
    enable_cfg(True, 0.0)
    random.seed(410)
    hits = 0
    key_missing = 0
    for i in range(300):
        m = {"sender_id": "20001", "text": "消息%d" % i}
        A.sticker_roll_apply(m)
        if m.get("_sticker_roll") is True:
            hits += 1
        if "_sticker_roll" not in m:
            key_missing += 1
    chk("2b prob=0.0：300 条全部没掷中、键始终有（False）",
        hits == 0 and key_missing == 0, (hits, key_missing))
    enable_cfg(True, 0.5)
    random.seed(410)
    hits = 0
    for i in range(300):
        m = {"sender_id": "20001", "text": "消息%d" % i}
        A.sticker_roll_apply(m)
        hits += 1 if m.get("_sticker_roll") is True else 0
    chk("2c prob=0.5：命中数在 100–200 之间", 100 <= hits <= 200, hits)
    # 3 同一条消息多次读取一致；开关关 → 没有键
    enable_cfg(True, 0.5)
    random.seed(99)
    m = {"sender_id": "20002", "text": "再来一条"}
    A.sticker_roll_apply(m)
    vals = {m.get("_sticker_roll") for _ in range(3)}
    chk("3a 同一条消息的掷点结果一致（键只挂一次）",
        "_sticker_roll" in m and len(vals) == 1, vals)
    enable_cfg(False, 0.9)
    m2 = {"sender_id": "20002", "text": "开关关"}
    A.sticker_roll_apply(m2)
    chk("3b 开关关：msg 上没有 _sticker_roll 键", "_sticker_roll" not in m2, m2)


# ---------------- 4 提示词 ----------------
FROZEN_TZ = {"iso": "2026-12-02", "weekday": "周三",
             "clock12": "中午12:00", "clock24": "12:00",
             "tz": "Asia/Shanghai", "hour": 12, "period": "中午"}


def mkmsg(sid, chat_type="group", chat_id="g1", trigger="chat_random",
          text="聊聊今天的事", sender="20001", name="小明", at_me=False):
    return {"id": sid, "chat_type": chat_type, "chat_id": chat_id,
            "chat_name": chat_id, "sender_id": sender, "sender_name": name,
            "text": text, "trigger_reason": trigger, "message_id": "0",
            "image_urls": [], "at_me": at_me, "at_users": [],
            "has_reply": False, "reply_to": None, "reply_text": "",
            "face_count": 0}


def mkhist(n):
    out = []
    for i in range(n):
        out.append({"ts": 1700000000.0 + i * 60, "is_bot": i % 4 == 3,
                    "sender_name": "群友%d" % i,
                    "text": "第%d句话，说点日常的事" % i})
    return out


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


SCEN = [
    ("群聊闲聊长历史", mkmsg("s1", trigger="chat_random", text="哈哈哈这个太好笑了"),
     mkhist(14)),
    ("群聊被@短历史", mkmsg("s2", trigger="at", text="@机器帮个忙", at_me=True),
     mkhist(3)),
    ("私聊", mkmsg("s3", chat_type="private", chat_id="20002",
                   trigger="chat_random", text="在吗"), mkhist(6)),
    ("主人群聊", mkmsg("s4", trigger="at", text="帮我看看这个", sender=OWNER_QQ,
                      name="主人"), mkhist(2)),
    ("主人私聊", mkmsg("s5", chat_type="private", chat_id=OWNER_QQ,
                      trigger="chat_random", text="在忙吗", sender=OWNER_QQ,
                      name="主人"), mkhist(9)),
    ("群聊无历史", mkmsg("s6", trigger="chat_random", text="有人吗"), mkhist(0)),
]


@section("4 提示词（区块异常）")
def t_prompt():
    QC.tz_now_info = lambda: dict(FROZEN_TZ)
    # 菜单有真数据：_global 两张
    (DATA_DIR / "stickers.json").write_text(json.dumps({
        "_settings": {"fav_enabled": True},
        "_global": {"next_id": 3, "items": [
            {"id": 1, "file": "m1.png", "pool": "", "tags": ["开心"],
             "desc": "开心猫", "uses": 0, "added": 0},
            {"id": 2, "file": "m2.png", "pool": "", "tags": ["难过"],
             "desc": "难过狗", "uses": 0, "added": 0}]}}, ensure_ascii=False),
        encoding="utf-8")
    (DATA_DIR / "stickers").mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "stickers" / "m1.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"M" * 8)
    (DATA_DIR / "stickers" / "m2.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"N" * 8)

    write_cfg({})   # 开关关（键不存在）
    enable_cfg(True, 0.5)
    for mode, force in (("v1", False), ("v2", True)):
        A.PROMPT_V2_FORCE = force
        try:
            for name, msg, hist in SCEN:
                sys_a, _ = A.build_messages(PromptDaemon(hist), dict(msg))
                mb = dict(msg, _sticker_roll=True)
                sys_b, _ = A.build_messages(PromptDaemon(hist), mb)
                mc = dict(msg, _sticker_roll=False)
                sys_c, _ = A.build_messages(PromptDaemon(hist), mc)
                ta, tb, tc = sys_a[0]["content"], sys_b[0]["content"], sys_c[0]["content"]
                tag = "%s/%s" % (mode, name)
                chk("4a[%s] 开关关：输出含「## 可用表情包」" % tag,
                    "## 可用表情包" in ta, len(ta))
                la, lb, lc = ta.split("\n"), tb.split("\n"), tc.split("\n")
                diff = [(i, x, y) for i, (x, y) in enumerate(zip(la, lb)) if x != y]
                ok4b = (len(la) == len(lb) and len(diff) == 1
                        and "约七八条" in diff[0][1] and "表情包要克制" in diff[0][1]
                        and "有贴合语境的才发、没有就不发" in diff[0][2]
                        and "表情包要克制" in diff[0][2])
                chk("4b[%s] 开＋掷中：与开关关只差克制规则那一行" % tag, ok4b,
                    diff[:1])
                menu_a = [x for x in la if x.startswith("id=")]
                menu_b = [x for x in lb if x.startswith("id=")]
                chk("4b2[%s] 菜单段逐字节相同" % tag, menu_a == menu_b and menu_a,
                    menu_a[:1])
                i_menu = la.index("## 可用表情包")
                filtered = [x for x in la
                            if x != "## 可用表情包" and not x.startswith("id=")]
                # 允许的收口形状二：菜单原位置（前面那个空行）与后面的分隔空行
                # 收成一个——实现把规则段尾收干净时就是这种
                fa2 = list(filtered)
                if i_menu > 0 and la[i_menu - 1] == "":
                    j = i_menu - 1
                    if j + 1 < len(fa2) and fa2[j + 1] == "":
                        del fa2[j + 1]
                chk("4c[%s] 开＋没掷中：整段菜单消失、其余与开关关逐行相同（原位置不多空行）" % tag,
                    (lc == filtered or lc == fa2)
                    and "## 可用表情包" not in tc
                    and not any(x.startswith("id=") for x in lc)
                    and "表情包要克制" in tc, len(lc))
        finally:
            A.PROMPT_V2_FORCE = None
    write_cfg({})


@section("5/7 发送路径（区块异常）")
def t_send():
    (DATA_DIR / "stickers").mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "stickers" / "hc1.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"H" * 8)
    (DATA_DIR / "stickers.json").write_text(json.dumps({
        "_settings": {"fav_enabled": True},
        "_global": {"next_id": 2, "items": [
            {"id": 1, "file": "hc1.png", "pool": "", "tags": [], "desc": "哈哈",
             "uses": 0, "added": 0}]}}, ensure_ascii=False), encoding="utf-8")

    class SendDaemon(object):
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

    logs = []
    A.out = lambda line: logs.append(str(line))
    A.REPLY_V2_FORCE = False
    old_call = A.call_glm_with_fallback
    A.call_glm_with_fallback = lambda *a, **k: ("stub-model", "[STICKER:1] 给你看看这张～")
    enable_cfg(True, 0.5)
    try:
        d = SendDaemon()
        msg = mkmsg("m-off", chat_id="h5", trigger="at", text="发个表情看看吧")
        msg["_sticker_roll"] = False
        A._process_impl(d, msg)
        chk("5a 没掷中：表情没发（send_image 没被调）", d.imgs == [], d.imgs)
        chk("5b 没掷中：正文照发", len(d.sent) == 1, d.sent)
        chk("5c 没掷中：有 AGENT_STICKER_ROLL_OFF 日志",
            any("AGENT_STICKER_ROLL_OFF" in x for x in logs), logs[-3:])
        chk("5d 消息被 ack", "m-off" in d.acked, d.acked)
        d2 = SendDaemon()
        msg2 = mkmsg("m-on", chat_id="h6", trigger="at", text="发个表情看看吧")
        msg2["_sticker_roll"] = True
        A._process_impl(d2, msg2)
        chk("5e 掷中：表情照发（一张，路径指向真文件）",
            len(d2.imgs) == 1 and str(d2.imgs[0]).replace(chr(92), "/").endswith("hc1.png"),
            d2.imgs)
        # 7 180 秒硬频控在掷中时仍生效
        A._sticker_rate["group_h7"] = time.time()
        d3 = SendDaemon()
        msg3 = mkmsg("m-hc", chat_id="h7", trigger="at", text="再发一张")
        msg3["_sticker_roll"] = True
        A._process_impl(d3, msg3)
        chk("7a 180 秒硬频控：掷中但同会话 180 秒内已发过 → 表情被丢弃",
            d3.imgs == [] and any("AGENT_STICKER_RATE_DROP" in x for x in logs),
            (d3.imgs, logs[-2:]))
    finally:
        A.call_glm_with_fallback = old_call
        A.REPLY_V2_FORCE = None


@section("6 主人掷点（区块异常）")
def t_owner_roll():
    enable_cfg(True, 0.0)
    mo = {"sender_id": OWNER_QQ, "text": "发个表情包看看"}
    A.sticker_roll_apply(mo)
    chk("6a 主人明确要表情：prob=0 也掷中", mo.get("_sticker_roll") is True, mo)
    mn = {"sender_id": "20003", "text": "发个表情包看看"}
    A.sticker_roll_apply(mn)
    chk("6b 非主人同样的话：按 prob（prob=0 → 没掷中）",
        mn.get("_sticker_roll") is False, mn)
    mo2 = {"sender_id": OWNER_QQ, "text": "今天天气不错"}
    A.sticker_roll_apply(mo2)
    chk("6c 主人普通消息：按 prob（prob=0 → 没掷中）",
        mo2.get("_sticker_roll") is False, mo2)
    mo3 = {"sender_id": OWNER_QQ, "text": "给我一个表情包"}
    A.sticker_roll_apply(mo3)
    chk("6d 主人「给我一个表情包」：掷中", mo3.get("_sticker_roll") is True, mo3)
    hit_samples = ["发个表情", "来张表情包", "给我一个表情包", "发个表情包看看",
                   "来点表情", "丢个表情包", "表情包呢"]
    miss_samples = ["这个表情不错", "你发的表情很好看", "不要发表情",
                    "别发那么勤", "表情包库怎么加", "禁止发表情"]
    rx = call_safe(getattr, A, "_OWNER_STICKER_REQ_RE")
    if isinstance(rx, tuple):
        chk("6e 正则存在", False, rx)
        return
    bad_hit = [s for s in hit_samples if not rx.search(s)]
    bad_miss = [s for s in miss_samples if rx.search(s)]
    chk("6e 正则命中样例全部命中", not bad_hit, bad_hit)
    chk("6f 正则不命中样例全部不命中", not bad_miss, bad_miss)


@section("8 界面（区块异常）")
def t_ui():
    page = _ui_page.ui_source(str(SRC_UI.parent))  # WP-36：单文件形态（已归一 LF）
    chk("8a 页面有「表情包使用频率」卡片",
        "表情包使用频率" in page, None)
    chk("8b 卡片有开关与滑块＋0–100 数字输入（双向联动 stickerRatePaint）",
        "sticker_rate_enabled" in page and "sticker_rate_prob" in page
        and 'type="range"' in page and 'id="sratenum"' in page
        and 'type="number"' in page and "stickerRatePaint" in page
        and "saveStickerRate" in page, None)
    chk("8b2 开关关闭时滑块与数字输入置灰（disabled＋视觉变淡，打开才可调）",
        "stickerRateEnable" in page and "disabled" in page and "opacity" in page
        and "${rv.sticker_rate_enabled?'':'disabled'}" in page, None)
    chk("8c 说明文案写清行为（没掷中不注入菜单也不发送；主人明确要表情不受概率限制）",
        "没有贴合语境的表情宁可不发" in page
        and "不受这个概率限制" in page
        and "必给" not in page, None)


def main():
    t_keys()
    t_roll()
    t_prompt()
    t_send()
    t_owner_roll()
    t_ui()
    shutil.rmtree(_TMP, ignore_errors=True)
    print()
    print("失败 %d 项" % len(fails) if fails else "全部通过 ✓")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
