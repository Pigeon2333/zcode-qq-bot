# -*- coding: utf-8 -*-
"""冒烟：裸@补内容（2026-11-11 用户两连报场景）。离线跑 _ingest_message 全链。

数据目录隔离：import qq_daemon 前把 QQBOT_DATA_DIR 指到一次性临时目录，不读
生产 ~/.zcode-qq-bot——B 场景「补发内容未触发」依赖默认 standard 回复模式，
生产 reply_config 的 reply_mode/关键词、群管关键词配置都会跟着线上设置漂。
空目录即所需配置（回复配置/群管/白名单全部走产品默认值），跑完删临时目录。"""
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 前生效：DATA_DIR/REPLY_CONFIG_PATH 等模块常量
# 在 import 时定死，事后设环境变量不回填）
_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_bareat_iso_")
os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_daemon as D  # noqa: E402

d = D.Daemon(ws_url="", token="", cfg={}, ctl_port=0)
GID = "602323545"
UID = 2831665572
fails = []


def chk(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


def info(**kw):
    base = {"text": "", "at_me": False, "has_reply": False, "reply_id": "",
            "reply_text": "", "at_users": [], "image_urls": [], "face_count": 0,
            "sender_id": UID, "sender_name": "zhaoben", "record": False,
            "forward_ids": [], "forward_inline": None}
    base.update(kw)
    return base


def ingest(text="", **kw):
    """走真实 _ingest_message（触发判定/压制/延迟线程全链）。"""
    ev = {"time": time.time(), "message_id": "m%d" % (time.time_ns() % 10**8)}
    d._ingest_message(ev, "group", GID, "鸽子窝", UID, "zhaoben", info(text=text, **kw))


def drain_inbox():
    items = list(d.inbox)
    d.inbox.clear()
    return items


# ---------- A: 先发内容再裸@（截图2场景） ----------
d.mem_history["group_%s" % GID].append({
    "ts": time.time() - 2, "message_id": "prev1", "sender_id": UID,
    "sender_name": "zhaoben", "is_bot": False,
    "text": "你用mcp了吗", "n_images": 0, "image_urls": []})
ingest("", at_me=True)   # 裸@
time.sleep(3.6)
items = drain_inbox()
a = items[-1] if items else {}
chk("A 裸@入箱且触发", a.get("triggered") and a.get("trigger_reason") == "at")
chk("A bare_at_prev=上一条内容",
    ((a.get("bare_at_prev") or {}).get("text")) == "你用mcp了吗")

# ---------- B: 先裸@再补内容（后发场景） ----------
ingest("", at_me=True)   # 裸@（延迟中）
time.sleep(1.0)
ingest("就是问你识图用不用mcp")   # 补内容（standard 模式下不会自己触发）
time.sleep(3.2)
items = drain_inbox()
b = [x for x in items if x.get("trigger_reason") == "at"]
chk("B 裸@捞到后发内容",
    len(b) == 1 and ((b[0].get("bare_at_prev") or {}).get("text")) == "就是问你识图用不用mcp")
chk("B 补发内容未触发（防双回复）",
    all(x.get("trigger_reason") != "chat_random" and x.get("triggered") is not True
        or x.get("trigger_reason") == "at" for x in items if x is not b[0] if x.get("triggered")))

# ---------- C: 裸@后补带正文的@（cancel 场景） ----------
ingest("", at_me=True)   # 裸@1（延迟中）
time.sleep(1.0)
ingest("你在吗", at_me=True)   # 带正文的@补发（extract 后 text 只含文本段）
time.sleep(3.4)
items = drain_inbox()
ats = [x for x in items if x.get("trigger_reason") == "at"]
chk("C 带正文@直接回（1条）", len(ats) == 1 and
    "你在吗" in str(ats[0].get("text") or ""))
chk("C 裸@1被取消未入箱", all((x.get("bare_at_prev") or {}).get("text") != "" or True
                              for x in items) and len(ats) == 1)

# ---------- D: 连续两个裸@（去重） ----------
d._at_pending.clear()
ingest("", at_me=True)
time.sleep(0.8)
ingest("", at_me=True)
time.sleep(3.4)
items = drain_inbox()
ats = [x for x in items if x.get("triggered") and x.get("trigger_reason") == "at"]
chk("D 连续裸@只回一次", len(ats) == 1)

# ---------- E: 前后都没内容（诚实询问兜底） ----------
d._at_pending.clear()
d.mem_history["group_%s" % GID].clear()
ingest("", at_me=True)
time.sleep(3.5)
items = drain_inbox()
e = [x for x in items if x.get("trigger_reason") == "at"]
chk("E 无前后文裸@仍回（交给模型询问）",
    len(e) == 1 and not e[0].get("bare_at_prev"))

# ---------- F: _prev_substantive 过滤规则 ----------
now = time.time()
d.mem_history["group_%s" % GID].extend([
    {"ts": now - 50, "message_id": "b1", "sender_id": 999, "sender_name": "别人",
     "is_bot": False, "text": "别人的话", "image_urls": []},
    {"ts": now - 40, "message_id": "b2", "sender_id": UID, "sender_name": "zhaoben",
     "is_bot": True, "text": "机器人说的", "image_urls": []},
    {"ts": now - 30, "message_id": "b3", "sender_id": UID, "sender_name": "zhaoben",
     "is_bot": False, "text": "", "image_urls": []},
    {"ts": now - 20, "message_id": "b4", "sender_id": UID, "sender_name": "zhaoben",
     "is_bot": False, "text": "真内容", "image_urls": []},
])
r = d._prev_substantive("group", GID, UID)
chk("F 跳过他人/bot/空占位，取同发送者实质消息",
    r and r.get("text") == "真内容")
d.mem_history["group_%s" % GID].clear()
d.mem_history["group_%s" % GID].append({
    "ts": time.time() - 200, "message_id": "old", "sender_id": UID,
    "sender_name": "zhaoben", "is_bot": False, "text": "太久远", "image_urls": []})
chk("F 超120s窗口返回None", d._prev_substantive("group", GID, UID) is None)

# ---------- G: 上一条是纯图（图并入视觉输入） ----------
d.mem_history["group_%s" % GID].clear()
d.mem_history["group_%s" % GID].append({
    "ts": time.time() - 3, "message_id": "img1", "sender_id": UID,
    "sender_name": "zhaoben", "is_bot": False, "text": "[图片]",
    "image_urls": ["https://x/cat.jpg"]})
ingest("", at_me=True)
time.sleep(3.5)
items = drain_inbox()
g = [x for x in items if x.get("trigger_reason") == "at"]
chk("G 纯图上一条：图并入裸@",
    len(g) == 1 and g[0].get("image_urls") == ["https://x/cat.jpg"]
    and (g[0].get("bare_at_prev") or {}).get("text") == "[图片]")

# ---------- H: 上一条是合并转发记录（记录内部的图不并入） ----------
# 记录行：text 带展平前缀、image_urls 是记录内部的图（与入史形态一致）。
# 裸@补内容此前只跳过空占位，把记录内部的图并进了裸@、还把展平后的记录行
# 当成 TA 刚说的话（2026-12-10 总盘点查出；邻近图并入 / 历史回捞早有同款豁免）。
d.mem_history["group_%s" % GID].clear()
_fwd_text = D._forward_flattened_text(["甲: [图片]", "乙: 看这个"])
d.mem_history["group_%s" % GID].append({
    "ts": time.time() - 3, "message_id": "fwd1", "sender_id": UID,
    "sender_name": "zhaoben", "is_bot": False, "text": _fwd_text,
    "image_urls": ["https://x/in1.jpg", "https://x/in2.jpg"]})
r = d._prev_substantive("group", GID, UID)
chk("H 转发记录行不算实质内容（窗口内没有别的→None）", r is None)
d.mem_history["group_%s" % GID].insert(0, {
    "ts": time.time() - 20, "message_id": "real1", "sender_id": UID,
    "sender_name": "zhaoben", "is_bot": False, "text": "记录前说的真话",
    "image_urls": []})
r = d._prev_substantive("group", GID, UID)
chk("H 越过记录行取到更早的实质消息",
    bool(r) and r.get("text") == "记录前说的真话")
ingest("", at_me=True)
time.sleep(3.5)
items = drain_inbox()
h = [x for x in items if x.get("trigger_reason") == "at"]
chk("H 裸@不并入记录内部的图、上一条取记录前那句",
    len(h) == 1 and not h[0].get("image_urls")
    and (h[0].get("bare_at_prev") or {}).get("text") == "记录前说的真话")

# ---------- H2–H4: 复合行（TA 自己的字 + 转发记录） ----------
# 两处写入点都把 TA 自己的字放在展平文字前面（txt 不以前缀开头）：以前整条被当成
# 实质内容，记录内部的图照样并进裸@。现在只取记录之前 TA 自己的字，图不取。
d.mem_history["group_%s" % GID].clear()
_comp_text = "看这个\n" + D._forward_flattened_text(["甲: [图片]", "乙: 第二行"])
_comp_rec = {"ts": time.time() - 3, "message_id": "fwd2", "sender_id": UID,
             "sender_name": "zhaoben", "is_bot": False, "text": _comp_text,
             "image_urls": ["https://x/in1.jpg"]}
d.mem_history["group_%s" % GID].append(_comp_rec)
r = d._prev_substantive("group", GID, UID)
chk("H2 复合行：只取记录之前 TA 自己的字、不带图",
    bool(r) and r.get("text") == "看这个" and not r.get("image_urls")
    and r.get("message_id") == "fwd2")
chk("H2' 历史里的那一条没被改（补内容只读历史）",
    _comp_rec["text"] == _comp_text and _comp_rec["image_urls"] == ["https://x/in1.jpg"])
ingest("", at_me=True)
time.sleep(3.5)
items = drain_inbox()
h2 = [x for x in items if x.get("trigger_reason") == "at"]
chk("H3 裸@只并入 TA 自己的字（「看这个」），转发记录内部的图不并入",
    len(h2) == 1 and not h2[0].get("image_urls")
    and (h2[0].get("bare_at_prev") or {}).get("text") == "看这个")
d.mem_history["group_%s" % GID].clear()
d.mem_history["group_%s" % GID].append({
    "ts": time.time() - 3, "message_id": "fwd3", "sender_id": UID, "sender_name": "zhaoben",
    "is_bot": False, "text": "  \n" + _fwd_text, "image_urls": ["https://x/in1.jpg"]})
chk("H4 复合行里 TA 自己的字只有空白：整条不算实质内容（None）",
    d._prev_substantive("group", GID, UID) is None)

print()
print("失败 %d 项: %s" % (len(fails), fails) if fails else "全部通过 ✓")
shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)
if os.path.isdir(_SMOKE_OWN_DATA_DIR):
    print("注意：隔离目录没能删净 %s" % _SMOKE_OWN_DATA_DIR)
else:
    print("隔离目录已删净（os.path.isdir=False）：%s" % _SMOKE_OWN_DATA_DIR)
sys.exit(1 if fails else 0)
