# -*- coding: utf-8 -*-
"""冒烟：设计 A「等到了就接上后续内容」（wait_follow，2026-12-03 用户裁决）。

背景（用户实测）：群里发「难道说？」触发（chat_random）→ 3 秒后一张图因
碎片合并的 2.5 秒窗口已过、又被闲聊冷却挡住，triggered=false 从未送到模型；
agent 判「对方话没说完」只 ack（AGENT_WAIT）→ 26 分钟后主动接话只按文字。

覆盖（daemon 侧，离线实例 + 端口 0 的临时 CtlServer，照 _smoke_httpspin 的做法）：
  1 /wait-follow 时历史里已有未触发的后续（纯图）→ 入箱一条合成条目：
    text 含原话、image_urls 含那张图、trigger_reason=wait_follow、id 越过
    acked_max、没有布防、历史不重复入史。
  2 没有 → 布防；该发送者随后 reason="" 的群消息 → 并进原话、改判
    wait_follow、布防撤销（一次性）；再发一条 → 回普通路径。
  3 reason 非空（quiet / at_other / burst_wait 三种）→ 不覆盖，布防保留。
  4 布防过期 → 不覆盖。
  5 开关关 → 路由回 on=false、不布防、不回头找。
  6 私聊 / 别的发送者 / 别的群 → 不覆盖，布防保留。
  7 后续记录自身 triggered=True → 回头找不挑它（找不到才布防）。
  8 历史记录带 triggered 字段（_mem_push 新增）。
  9 窗口默认 60、钳 10–600、坏值按默认；开关缺键算开。
（agent 侧）
 10 AGENT_WAIT 分支：开关开＋群＋chat_random → 调 daemon.wait_follow（桩）
    且 anchor 的键齐全；开关关 → 不调；reason=at → 不调；桩抛异常 →
    不外抛、AGENT_WAIT 照常打、ack 照常。
 11 trigger_reason=wait_follow 的文字＋图条目走 chat_random 同一条路：
    判定 v2 → 看图 → _generate_reply_v2(vision=)，AGENT_IMG_END 带
    trigger=wait_follow；旧闸门 / 闲聊长度上限同理认 wait_follow。
 12 DaemonClient.wait_follow：200 返回解析 JSON；非 200 抛 RuntimeError。

隔离：import 被测模块前 QQBOT_DATA_DIR 指到一次性临时目录；daemon 用
ws_url=""/ctl_port=0 的离线实例；HTTP 服务绑 127.0.0.1 端口 0；测试数据
全用假 QQ 号；全部模型调用打桩，零联网。
用法：python BOT_REPORTS/_smoke_wait_follow.py
"""
import contextlib
import http.client
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）
_SMOKE_OWN_DATA_DIR = None
if not os.environ.get("QQBOT_DATA_DIR"):
    _SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_waitfollow_iso_")
    os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_daemon as D  # noqa: E402
import qq_bot_agent as A  # noqa: E402

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:160] if extra else ""))
    if not cond:
        fails.append(name)


@contextlib.contextmanager
def patched(obj, **names):
    old = {}
    for k, v in names.items():
        old[k] = getattr(obj, k)
        setattr(obj, k, v)
    try:
        yield old
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


RC_PATH = D.REPLY_CONFIG_PATH


def write_rc(obj):
    with open(RC_PATH, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


ALOG = []
A.out = lambda line: ALOG.append(str(line))
DLOG = []
D.out = lambda line: DLOG.append(str(line))

# 基础配置：关掉「文字后紧跟的图并入」的 2.5 秒延迟（入箱即时、测试免等）；
# 其余默认（standard 模式：无 @/回复/关键词的群消息 reason="" 不触发）
write_rc({"text_img_merge_enabled": False})

# ---------------- 9：设置（daemon 侧 load_reply_config_file） ----------------

write_rc({})
c9 = D.load_reply_config_file()
chk("9a 开关缺键不在透传白名单产出里（读方按缺省=开）",
    "wait_follow_enabled" not in c9
    and c9.get("wait_follow_enabled", True) is True)
chk("9b 窗口缺键 → 默认 60", c9.get("wait_follow_window_sec") == 60,
    c9.get("wait_follow_window_sec"))
write_rc({"wait_follow_window_sec": 5})
chk("9c 窗口 5 → 钳下限 10",
    D.load_reply_config_file().get("wait_follow_window_sec") == 10)
write_rc({"wait_follow_window_sec": 99999})
chk("9d 窗口 99999 → 钳上限 600",
    D.load_reply_config_file().get("wait_follow_window_sec") == 600)
write_rc({"wait_follow_window_sec": "abc"})
chk("9e 窗口坏值 → 按默认 60",
    D.load_reply_config_file().get("wait_follow_window_sec") == 60)
write_rc({"wait_follow_enabled": False})
chk("9f 开关明确 false → 透传为 False",
    D.load_reply_config_file().get("wait_follow_enabled") is False)
write_rc({"wait_follow_enabled": "false"})
chk("9g 开关坏值（字符串）不算关（只有明确 False 才算关）",
    D.load_reply_config_file().get("wait_follow_enabled", True) is not False)
write_rc({"text_img_merge_enabled": False})

# ---------------- 离线 daemon 与事件 helpers ----------------

GID = "770001"
GID2 = "770002"
U1 = "88001"     # 被等的人（假 QQ 号）
U2 = "88002"
BOT_SELF = 90001
CK1 = "group_%s_%s" % (GID, U1)
_mid = iter(range(5000, 5999))


def new_daemon():
    d = D.Daemon(ws_url="", token="", cfg={}, ctl_port=0,
                 ctl_token="smoke-token")
    d.mem_history["group_%s" % GID] = []
    d.mem_history["group_%s" % GID2] = []
    return d


def ev_of(segs, uid=U1, ts=None, gid=GID, mid=None):
    return {"message_type": "group", "group_id": gid, "self_id": BOT_SELF,
            "time": ts if ts is not None else time.time(),
            "message_id": mid or ("m%d" % next(_mid)),
            "sender": {"user_id": uid, "nickname": "小测"},
            "message": segs}


def txt_ev(t, uid=U1, ts=None, gid=GID):
    return ev_of([{"type": "text", "data": {"text": t}}], uid, ts, gid)


def img_ev(url, uid=U1, ts=None, gid=GID):
    return ev_of([{"type": "image", "data": {"url": url}}], uid, ts, gid)


def at_me_ev(t, uid=U1, ts=None, gid=GID):
    return ev_of([{"type": "at", "data": {"qq": str(BOT_SELF)}},
                  {"type": "text", "data": {"text": t}}], uid, ts, gid)


def at_other_ev(t, uid=U1, ts=None, gid=GID):
    return ev_of([{"type": "at", "data": {"qq": U2}},
                  {"type": "text", "data": {"text": t}}], uid, ts, gid)


def anchor_of(text="难道说？", ts=None, mid="mANC", urls=None):
    a = {"id": 77, "ts": ts if ts is not None else time.time() - 30,
         "message_id": mid, "chat_type": "group", "chat_id": GID,
         "chat_name": "冒烟群", "sender_id": U1, "sender_name": "小测",
         "text": text, "trigger_reason": "chat_random",
         "at_me": False, "at_users": [], "face_count": 0}
    if urls:
        a["image_urls"] = list(urls)
    return a


def poll_inbox(d, pred, timeout=6.0):
    """等延迟入箱线程（被触发的纯文字条走 2.5s 延迟）把 item 送进收件箱。"""
    end = time.time() + timeout
    while time.time() < end:
        for it in reversed(d.inbox):
            if pred(it):
                return it
        time.sleep(0.1)
    return None


# ---------------- 临时 CtlServer（端口 0，照 _smoke_httpspin） ----------------

dR = new_daemon()
SRV = D.CtlServer(("127.0.0.1", 0), D.CtlHandler)
SRV.daemon = dR
_srv_t = threading.Thread(target=SRV.serve_forever,
                          kwargs={"poll_interval": 0.05}, daemon=True)
_srv_t.start()
PORT = SRV.server_address[1]
TOKEN = "smoke-token"


def http_post(path, body, token=TOKEN):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
    try:
        conn.request("POST", path, body=json.dumps(body).encode("utf-8"),
                     headers={"X-QQBot-Token": token,
                              "Content-Type": "application/json"})
        r = conn.getresponse()
        return r.status, json.loads(r.read().decode("utf-8"))
    finally:
        conn.close()


def wf_post(anchor, uid=U1, chat_type="group", chat_id=GID, token=TOKEN):
    return http_post("/wait-follow", {"chat_type": chat_type,
                                      "chat_id": chat_id, "sender_id": uid,
                                      "anchor": anchor}, token)


# ---------------- 1：回头找 → 合成条目入箱 ----------------

dR.inbox.clear()
dR.acked_max = 100        # 合成条目 id 必须越过已确认最大值
_hist0 = len(dR.mem_history["group_%s" % GID])
dR._handle_message_event(img_ev("https://img.example/f1.jpg", ts=time.time()))
_rec = dR.mem_history["group_%s" % GID][-1]
chk("1-pre 图事件入史且未触发（triggered=False 已记录，钉用例 8）",
    bool(_rec) and _rec.get("triggered") is False
    and _rec.get("image_urls") == ["https://img.example/f1.jpg"], _rec)
st0 = dR.stats["triggered"]
_lc0 = dR._last_chat_ts.get(GID, 0.0)
st, r1 = wf_post(anchor_of())
it1 = dR.inbox[-1] if dR.inbox else None
chk("1a 路由 200 且 picked=1", st == 200 and r1 == {"ok": True, "picked": 1},
    (st, r1))
chk("1b 合成条目 text 含原话、image_urls 含那张图",
    bool(it1) and "难道说？" in str(it1.get("text"))
    and "https://img.example/f1.jpg" in (it1.get("image_urls") or []),
    (it1 or {}).get("text"))
chk("1c trigger_reason=wait_follow、triggered=True、wait_follow 标记齐",
    bool(it1) and it1.get("trigger_reason") == "wait_follow"
    and it1.get("triggered") is True and it1.get("wait_follow") is True
    and it1.get("wait_follow_parts") == 1, it1)
chk("1d 新 id 越过 acked_max", bool(it1) and it1["id"] > 100,
    (it1 or {}).get("id"))
chk("1e 没有布防", CK1 not in dR._wait_follow, dR._wait_follow.keys())
chk("1f 没有重复入史（历史条数不变）",
    len(dR.mem_history["group_%s" % GID]) == _hist0 + 1,
    len(dR.mem_history["group_%s" % GID]))
chk("1g stats[triggered] 计入", dR.stats["triggered"] == st0 + 1,
    dR.stats["triggered"])
chk("1h 日志 DAEMON_WAIT_FOLLOW_BACK",
    any("DAEMON_WAIT_FOLLOW_BACK" in l for l in DLOG), DLOG[-3:])
chk("1i 合成条目不带 base_trigger / botloop_quiet_src",
    bool(it1) and "base_trigger" not in it1 and "botloop_quiet_src" not in it1)
chk("1k 合成条目也记该群接话冷却（R3，像 chat_random）",
    dR._last_chat_ts.get(GID, 0.0) > _lc0, dR._last_chat_ts.get(GID))

# ---------------- 路由校验：400 ----------------

st, r2 = wf_post(anchor_of(), chat_type="private")
chk("2a chat_type 不是 group → 400 ok:false",
    st == 400 and r2.get("ok") is False and r2.get("error"), (st, r2))
st, r2b = wf_post(anchor_of(), chat_id="")
chk("2b 缺 chat_id → 400 ok:false",
    st == 400 and r2b.get("ok") is False, (st, r2b))
st, r2c = wf_post(anchor_of(), uid="")
chk("2c 缺 sender_id → 400 ok:false",
    st == 400 and r2c.get("ok") is False, (st, r2c))

# ---------------- 5：开关关 → on=false、不布防、不回头找 ----------------

write_rc({"text_img_merge_enabled": False, "wait_follow_enabled": False})
dR.inbox.clear()
st, r5 = wf_post(anchor_of())
chk("5a 开关关：路由回 {ok:true, on:false}",
    st == 200 and r5 == {"ok": True, "on": False}, (st, r5))
chk("5b 开关关：不布防、不回头找（收件箱没动）",
    CK1 not in dR._wait_follow and len(dR.inbox) == 0,
    (list(dR._wait_follow.keys()), len(dR.inbox)))
write_rc({"text_img_merge_enabled": False})

# ---------------- 7：后续记录自身 triggered=True → 回头找不挑 ----------------

dR.inbox.clear()
dR.mem_history["group_%s" % GID] = []   # 清掉用例 1 的历史，避免串扰
dR._handle_message_event(at_me_ev("这条是 @机器人 的（会触发）", ts=time.time()))
st, r7 = wf_post(anchor_of(ts=time.time() - 60))
chk("7a 触发过的后续不被回头找 → picked=0 转布防",
    st == 200 and r7.get("picked") == 0 and CK1 in dR._wait_follow,
    (r7, list(dR._wait_follow.keys())))
chk("7b 布防日志 DAEMON_WAIT_FOLLOW_ARM（带窗口秒数）",
    any("DAEMON_WAIT_FOLLOW_ARM" in l and "win=60s" in l for l in DLOG),
    [l for l in DLOG if "WAIT_FOLLOW" in l][-3:])
chk("7c 布防项结构：until/sender_id/anchor",
    CK1 in dR._wait_follow
    and dR._wait_follow[CK1].get("sender_id") == U1
    and (dR._wait_follow[CK1].get("anchor") or {}).get("text") == "难道说？",
    dR._wait_follow.get(CK1))
dR._wait_follow.pop(CK1, None)

# ---------------- 1 补充：窗口边界（now-ts 超窗不挑） ----------------

dR.inbox.clear()
dR.acked_max = 100
dR.mem_history["group_%s" % GID] = []
dR._handle_message_event(img_ev("https://img.example/old.jpg",
                                ts=time.time() - 70))
st, r7d = wf_post(anchor_of(ts=time.time() - 100))
chk("1j 超窗（70s>60s）的后续不挑 → 布防",
    st == 200 and r7d.get("picked") == 0 and CK1 in dR._wait_follow,
    (r7d, list(dR._wait_follow.keys())))
dR._wait_follow.pop(CK1, None)

# ---------------- 2：布防 → 合并改判 → 撤销 → 普通路径 ----------------

d1 = new_daemon()
d1.wait_follow_handle("group", GID, U1, anchor_of())
chk("2a 没挑到后续 → 布防", CK1 in d1._wait_follow,
    list(d1._wait_follow.keys()))
d1.inbox.clear()
d1._handle_message_event(txt_ev("后面呢"))
# 被触发的纯文字条走 2.5s 延迟入箱（既有行为；daemon 侧 text_img_merge
# 开关读不到文件键恒按开），轮询等它进收件箱
it2 = poll_inbox(d1, lambda it: it.get("wait_follow") is True)
chk("2b reason=\"\" 的群消息被合并改判 wait_follow",
    bool(it2) and it2.get("trigger_reason") == "wait_follow"
    and it2.get("triggered") is True, it2)
chk("2c 合并文字＝原话+后续（\\n 连接）",
    bool(it2) and it2.get("text") == "难道说？\n后面呢",
    repr((it2 or {}).get("text")))
_rec_r4 = d1.mem_history["group_%s" % GID][-1] \
    if d1.mem_history["group_%s" % GID] else None
chk("2c' 历史不重复（R4）：历史行是后续原文，不含原话",
    bool(_rec_r4) and _rec_r4.get("text") == "后面呢"
    and "难道说" not in str(_rec_r4.get("text")),
    repr(( _rec_r4 or {}).get("text")))
chk("2c'' 合并改判也记该群接话冷却（R3）",
    d1._last_chat_ts.get(GID, 0.0) > 0, d1._last_chat_ts.get(GID))
chk("2d wait_follow=True、wait_follow_parts=1 进了条目",
    bool(it2) and it2.get("wait_follow") is True
    and it2.get("wait_follow_parts") == 1, it2)
chk("2e 布防撤销（一次性）", CK1 not in d1._wait_follow,
    list(d1._wait_follow.keys()))
chk("2f 日志 DAEMON_WAIT_FOLLOW_LIVE",
    any("DAEMON_WAIT_FOLLOW_LIVE" in l for l in DLOG),
    [l for l in DLOG if "WAIT_FOLLOW" in l][-3:])
time.sleep(3.3)   # 避开碎片合并（连发判定用真实时间）
d1.inbox.clear()
d1._handle_message_event(txt_ev("再来一句"))
it2b = poll_inbox(d1, lambda it: it.get("text") == "再来一句")
chk("2g 再发一条 → 普通路径（不触发、不带 wait_follow）",
    bool(it2b) and it2b.get("triggered") is False
    and it2b.get("trigger_reason") == ""
    and "wait_follow" not in it2b, it2b)

# 合并时带图的原话：图并入、占位行不连
d1b = new_daemon()
d1b.wait_follow_handle("group", GID, U1, anchor_of(
    text="难道说？", urls=["https://img.example/a1.jpg"]))
d1b.inbox.clear()
d1b._handle_message_event(txt_ev("看这个"))
it2c = d1b.inbox[-1] if d1b.inbox else None
chk("2h 原话带图布防、后续纯文字：图并入合并条目",
    bool(it2c) and it2c.get("trigger_reason") == "wait_follow"
    and it2c.get("image_urls") == ["https://img.example/a1.jpg"]
    and it2c.get("text") == "难道说？\n看这个",
    ((it2c or {}).get("image_urls"), repr((it2c or {}).get("text"))))

# 占位行（[图片]）不连进合成文字；后续带图并入并标 merged_nearby_image
d1c = new_daemon()
d1c._handle_message_event(img_ev("https://img.example/b1.jpg"))
d1c.inbox.clear()
d1c.wait_follow_handle("group", GID, U1,
                       anchor_of(text="难道说？", ts=time.time() - 30))
it2d = d1c.inbox[-1] if d1c.inbox else None
chk("2i 回头找纯图后续：合成条目只带原话文字（占位行不连）、图并入",
    bool(it2d) and it2d.get("trigger_reason") == "wait_follow"
    and it2d.get("text") == "难道说？"
    and it2d.get("image_urls") == ["https://img.example/b1.jpg"],
    ((it2d or {}).get("text"), (it2d or {}).get("image_urls")))
chk("2j 有图并入 → merged_nearby_image=True、wait_follow_parts=1",
    bool(it2d) and it2d.get("merged_nearby_image") is True
    and it2d.get("wait_follow_parts") == 1, it2d)

# ---------------- 3：reason 非空（quiet / at_other / burst_wait）不覆盖 ----------------

d2 = new_daemon()
d2.wait_follow_handle("group", GID, U1, anchor_of())
d2.quiet_until = time.time() + 30
d2.inbox.clear()
d2._handle_message_event(txt_ev("安静期的一句"))
it3 = d2.inbox[-1] if d2.inbox else None
chk("3a quiet：不覆盖、布防保留",
    bool(it3) and it3.get("trigger_reason") == "quiet"
    and "wait_follow" not in it3 and CK1 in d2._wait_follow,
    ((it3 or {}).get("trigger_reason") if it3 else "-",
     list(d2._wait_follow.keys())))
d2.quiet_until = 0.0

d3 = new_daemon()
d3.wait_follow_handle("group", GID, U1, anchor_of())
d3.inbox.clear()
d3._handle_message_event(at_other_ev("在跟别人说话"))
it3b = d3.inbox[-1] if d3.inbox else None
chk("3b at_other：不覆盖、布防保留",
    bool(it3b) and it3b.get("trigger_reason") == "at_other"
    and "wait_follow" not in it3b and CK1 in d3._wait_follow,
    ((it3b or {}).get("trigger_reason") if it3b else "-",
     list(d3._wait_follow.keys())))

d4 = new_daemon()
d4._handle_message_event(txt_ev("第一条（先入史）"))
time.sleep(0.1)
# 原话 ts 设在第一条之后：回头找不会把它当「原话之后的后续」挑走
d4.wait_follow_handle("group", GID, U1, anchor_of(ts=time.time()))
d4.inbox.clear()
d4._handle_message_event(txt_ev("三秒内的第二条（连发中）"))
it3c = d4.inbox[-1] if d4.inbox else None
chk("3c burst_wait：不覆盖、布防保留",
    bool(it3c) and it3c.get("trigger_reason") == "burst_wait"
    and "wait_follow" not in it3c and CK1 in d4._wait_follow,
    ((it3c or {}).get("trigger_reason") if it3c else "-",
     list(d4._wait_follow.keys())))

# ---------------- 4：过期 → 不覆盖 ----------------

d5 = new_daemon()
d5.wait_follow_handle("group", GID, U1, anchor_of())
d5._wait_follow[CK1]["until"] = time.time() - 1   # 拨到已过期
d5.inbox.clear()
d5._handle_message_event(txt_ev("过期后才发的这句"))
it4 = d5.inbox[-1] if d5.inbox else None
chk("4 过期布防不覆盖（普通入箱）",
    bool(it4) and it4.get("triggered") is False
    and it4.get("trigger_reason") == ""
    and "wait_follow" not in it4, (it4 or {}).get("trigger_reason"))

# ---------------- 6：私聊 / 别的发送者 / 别的群 → 不覆盖 ----------------

with open(os.path.join(os.environ["QQBOT_DATA_DIR"], "private_config.json"),
          "w", encoding="utf-8") as f:
    json.dump({"enabled": True, "allow_all": True}, f)
d6 = new_daemon()
d6.wait_follow_handle("group", GID, U1, anchor_of())
d6.inbox.clear()
d6._handle_message_event(txt_ev("别人发的一句", uid=U2))
it6 = d6.inbox[-1] if d6.inbox else None
chk("6a 别的发送者：不覆盖、布防保留",
    bool(it6) and it6.get("triggered") is False
    and "wait_follow" not in it6 and CK1 in d6._wait_follow,
    d6._wait_follow.keys())
d6._handle_message_event(txt_ev("另一个群的一句", gid=GID2))
it6b = d6.inbox[-1] if d6.inbox else None
chk("6b 别的群：不覆盖、布防保留",
    bool(it6b) and it6b.get("triggered") is False
    and "wait_follow" not in it6b and CK1 in d6._wait_follow,
    d6._wait_follow.keys())
_prv = {"message_type": "private", "self_id": BOT_SELF,
        "time": time.time(), "message_id": "m%d" % next(_mid),
        "sender": {"user_id": U1, "nickname": "小测"},
        "message": [{"type": "text", "data": {"text": "私聊里的一句"}}]}
d6._handle_message_event(_prv)
# 私聊文字在标准模式下也触发，被触发的纯文字条走 2.5s 延迟入箱（既有行为）
it6c = poll_inbox(d6, lambda it: it.get("chat_type") == "private")
chk("6c 私聊：不覆盖、布防保留",
    bool(it6c) and it6c.get("chat_type") == "private"
    and "wait_follow" not in it6c and CK1 in d6._wait_follow,
    ((it6c or {}).get("chat_type"), d6._wait_follow.keys()))

# ---------------- 8：历史记录带 triggered 字段 ----------------

recs8 = list(d6.mem_history["group_%s" % GID])
chk("8 每条历史记录都有 triggered 布尔字段",
    bool(recs8) and all(isinstance(r.get("triggered"), bool) for r in recs8),
    [r.get("triggered") for r in recs8])

# ---------------- R1：转发记录不并进合成条目（回头找 / 布防改判两条路） ----------------

FWD_SUBS = [
    {"sender": {"user_id": 311, "nickname": "张三"},
     "message": [{"type": "text", "data": {"text": "看这个"}},
                 {"type": "image",
                  "data": {"url": "https://img.example/fw1.jpg"}}]},
]


def fwd_ev(uid=U1, ts=None, gid=GID):
    return ev_of([{"type": "forward", "data": {"content": FWD_SUBS}}],
                 uid, ts, gid)


# R1a 回头找：历史里的转发记录（内部图＋前缀文字）整条不挑
d9 = new_daemon()
d9._handle_message_event(fwd_ev(ts=time.time()))
_fwdrec = list(d9.mem_history["group_%s" % GID])[-1:] or [None]
d9.inbox.clear()
d9.wait_follow_handle("group", GID, U1,
                      anchor_of(ts=time.time() - 30))
it_r1a = d9.inbox[-1] if d9.inbox else None
chk("R1a-0 转发记录照常入史（前缀文字＋内部图，triggered=False）",
    bool(_fwdrec[0]) and str(_fwdrec[0].get("text") or "")
    .startswith("[合并转发记录")
    and bool(_fwdrec[0].get("image_urls"))
    and _fwdrec[0].get("triggered") is False,
    (_fwdrec[0] or {}).get("text"))
chk("R1a 回头找：转发记录整条不挑 → picked=0 转布防、没有合成条目",
    CK1 in d9._wait_follow and it_r1a is None,
    (list(d9._wait_follow.keys()), bool(it_r1a)))
d9._wait_follow.pop(CK1, None)

# R1b 布防改判：TA 随后发的是转发记录 → 不合并、不改判、布防保留
d10 = new_daemon()
d10.wait_follow_handle("group", GID, U1, anchor_of())
d10.inbox.clear()
d10._handle_message_event(fwd_ev())
_fwd2 = d10.inbox[-1] if d10.inbox else None
chk("R1b 布防后 TA 发转发记录：按原路径入箱、不带 wait_follow、布防保留",
    bool(_fwd2) and "wait_follow" not in _fwd2
    and str(_fwd2.get("text") or "").startswith("[合并转发记录")
    and _fwd2.get("triggered") is False
    and CK1 in d10._wait_follow,
    (str(( _fwd2 or {}).get("trigger_reason")),
     list(d10._wait_follow.keys())))

# ---------------- R5：text_img_merge_enabled 白名单透传（R5 顺手修的旧缺陷） ----------------

# 开关 false：被触发的纯文字条不登记 _fwd_pending、立即入箱
write_rc({"text_img_merge_enabled": False})
d11 = new_daemon()
d11.inbox.clear()
d11._handle_message_event(at_me_ev("带正文的@（会触发）"))
it_r5a = d11.inbox[-1] if d11.inbox else None
chk("R5a 开关 false：触发纯文字立即入箱、不登记 _fwd_pending",
    bool(it_r5a) and it_r5a.get("triggered") is True
    and not d11._fwd_pending,
    (bool(it_r5a), list(d11._fwd_pending.keys())))
# 缺键：照旧登记 _fwd_pending、延迟 2.5 秒入箱
write_rc({})
d12 = new_daemon()
d12._handle_message_event(at_me_ev("带正文的@（会触发，延迟）"))
_f5p = list(d12._fwd_pending.keys())
it_r5b = poll_inbox(d12, lambda it: it.get("triggered") is True, timeout=6)
chk("R5b 缺键：照旧登记 _fwd_pending、延迟后入箱",
    bool(_f5p) and bool(it_r5b) and it_r5b.get("triggered") is True,
    (_f5p, bool(it_r5b)))
write_rc({"text_img_merge_enabled": False})

# ---------------- 10/11/12：agent 侧 ----------------


class NullDaemon(object):
    """agent 侧桩：只带 process 会用到的方法，其余 no-op。"""

    def __init__(self):
        self.acked = []
        self.sent = []
        self.reactions = []

    def history(self, chat_type, chat_id, limit=30):
        return []

    def ack(self, ids):
        self.acked += list(ids)

    def send(self, chat_type, chat_id, texts, reply_message_id=None):
        self.sent.append(list(texts))

    def set_msg_reaction(self, message_id, emoji_id, on=True):
        self.reactions.append((message_id, emoji_id))

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False, "error": "smoke: no side effects"}
        return _noop


def group_msg(text, mid, trig="chat_random", sender=U1, msg_id=7001, **kw):
    m = {"id": msg_id, "chat_type": "group", "chat_id": GID,
         "chat_name": "冒烟群", "sender_id": sender, "sender_name": "小张",
         "text": text, "trigger_reason": trig, "message_id": mid,
         "image_urls": [], "at_me": False, "at_users": [], "has_reply": False,
         "reply_to": None, "reply_text": "", "face_count": 0, "ts": 1700000000}
    m.update(kw)
    return m


JSON_Y = ('{"want":2,"say":["识图回复"],"emoji":null,"memory":[],'
          '"wait":false,"voice":false,"sticker":null,'
          '"quiet_minutes":null,"actions":[]}')


def run_agent_case(msg, wait_follow=None, wait_follow_on=True, reply="[WAIT]",
                   **extra):
    """process() 打桩面（照 _smoke_fwdimg.run_process_case）。wait_follow
    缺省时在 NullDaemon 实例上挂记录桩；wait_follow_on 直接桩开关函数；
    reply 是文字链模型的输出（缺省 [WAIT] → 走 AGENT_WAIT 分支）。"""
    rec = {"wf": [], "vcalls": [], "glm": []}

    def _cv(messages, image_urls, daemon=None, record=False):
        rec["vcalls"].append({"urls": list(image_urls or []), "record": record,
                              "content": messages[1]["content"]})
        return "vm", JSON_Y

    def _bm(daemon, m, ctx_k=32):
        # build_messages 真身返回 (messages, persona_name) 二元组——照它
        return [{"role": "system", "content": "SYS"},
                {"role": "user", "content": "BODY"}], "P"

    def _glm(messages, *a, **k):
        rec["glm"].append([dict(x) for x in messages])
        return "m2", reply

    stubs = dict(build_messages=_bm, call_vision=_cv,
                 call_glm_with_fallback=_glm,
                 reply_v2_on=lambda: True,
                 reply_json_on=lambda: True,
                 vision_enabled=lambda: True,
                 vision_mode=lambda: "ask",
                 vision_caption_on=lambda: False,
                 vision_prob=lambda: 0.0,
                 chat_anti_interrupt_enabled=lambda: False,
                 lean_ctx_on=lambda: True,
                 chat_max_len=lambda: 0,
                 _react_allowed=lambda: True,
                 react_only_on=lambda: True,
                 reaction_allowed=lambda: (True, ["129"]),
                 web_search_enabled=lambda: False,
                 wait_follow_on=lambda: wait_follow_on,
                 owner_qq=lambda: "10086",
                 _log_context_dump=lambda *a, **k: None)
    stubs.update(extra)
    dm = NullDaemon()

    def _wf(chat_type, chat_id, sender_id, anchor, timeout=15):
        rec["wf"].append({"chat_type": chat_type, "chat_id": chat_id,
                          "sender_id": sender_id, "anchor": anchor})
        if callable(wait_follow):
            return wait_follow()
        return {"ok": True, "picked": 0}

    dm.wait_follow = _wf
    with patched(A, out=lambda line: ALOG.append(str(line)),
                 log_usage=lambda *a, **k: None, **stubs):
        A.PLUGIN_HOST.on_message_all = lambda m: None
        A.PLUGIN_HOST.daemon = dm
        n0 = len(ALOG)
        A.process(dm, msg)
        rec["log"] = ALOG[n0:]
    rec["dm"] = dm
    return rec


# 10a：开关开＋群＋chat_random → 调了 wait_follow，anchor 键齐全
ANCHOR_KEYS = {"id", "ts", "message_id", "chat_type", "chat_id", "chat_name",
               "sender_id", "sender_name", "text", "image_urls",
               "trigger_reason", "at_me", "at_users", "face_count"}
msg10 = group_msg("难道说？", "w1", trig="chat_random", msg_id=7001)
r10 = run_agent_case(msg10)
wf10 = r10["wf"]
chk("10a WAIT 分支调了 daemon.wait_follow（一次）",
    len(wf10) == 1, wf10)
chk("10b anchor 十四个键齐全、text 原样",
    bool(wf10) and set(wf10[0]["anchor"].keys()) == ANCHOR_KEYS
    and wf10[0]["anchor"]["text"] == "难道说？",
    sorted(wf10[0]["anchor"].keys()) if wf10 else "-")
chk("10c 入参 chat_type/chat_id/sender_id 正确",
    bool(wf10) and wf10[0]["chat_type"] == "group"
    and wf10[0]["chat_id"] == GID and wf10[0]["sender_id"] == U1,
    wf10[0] if wf10 else "-")
chk("10d AGENT_WAIT 照常打、ack 照常、AGENT_WAIT_FOLLOW 日志在",
    any("AGENT_WAIT " in l for l in r10["log"])
    and msg10["id"] in r10["dm"].acked
    and any("AGENT_WAIT_FOLLOW " in l and "picked=0" in l
            for l in r10["log"]), r10["log"])
chk("10e anchor 只含 JSON 安全类型",
    bool(wf10) and all(isinstance(v, (str, int, float, bool, list))
                       for v in wf10[0]["anchor"].values()))

# 10f：开关关 → 不调
msg10b = group_msg("难道说？", "w2", trig="chat_random", msg_id=7002)
r10b = run_agent_case(msg10b, wait_follow_on=False)
chk("10f 开关关：不调 wait_follow，其余照旧（ack）",
    r10b["wf"] == [] and msg10b["id"] in r10b["dm"].acked
    and any("AGENT_WAIT " in l for l in r10b["log"]), r10b["log"])

# 10g：reason=at → 不调
msg10c = group_msg("@我的消息", "w3", trig="at", at_me=True, msg_id=7003)
r10c = run_agent_case(msg10c)
chk("10g reason=at：不调 wait_follow",
    r10c["wf"] == [] and msg10c["id"] in r10c["dm"].acked, r10c["log"])

# 10h：私聊 → 不调（开关开也只对群）
msg10d = group_msg("难道说？", "w4", trig="chat_random", msg_id=7004)
msg10d["chat_type"] = "private"
r10d = run_agent_case(msg10d)
chk("10h 私聊：不调 wait_follow", r10d["wf"] == [], r10d["log"])

# 10i：桩抛异常 → 不外抛、AGENT_WAIT 照常、ack 照常、FAIL 日志在
def _boom():
    raise RuntimeError("smoke: daemon 不可达")


msg10e = group_msg("难道说？", "w5", trig="chat_random", msg_id=7005)
r10e = run_agent_case(msg10e, wait_follow=_boom)
chk("10i 桩抛异常：不外抛、AGENT_WAIT 与 ack 照常、FAIL 日志在",
    any("AGENT_WAIT " in l for l in r10e["log"])
    and msg10e["id"] in r10e["dm"].acked
    and any("AGENT_WAIT_FOLLOW_FAIL" in l for l in r10e["log"]),
    r10e["log"])

# 11：wait_follow 条目（文字＋图）走 chat_random 同一条路
_gate_calls = []


def _gate_v2(daemon, m, messages, persona):
    _gate_calls.append(m.get("message_id"))
    return "Y"


msg11 = group_msg("难道说？", "w6", trig="wait_follow", msg_id=7006,
                  image_urls=["https://img.example/v1.jpg"])
r11 = run_agent_case(msg11, chat_anti_interrupt_enabled=lambda: True,
                     _reply_gate_v2=_gate_v2)
chk("11a 判定 v2 被调（与 chat_random 同一条路的入口）",
    _gate_calls == ["w6"], _gate_calls)
chk("11b 看图恰好一次（call_vision record=False）",
    len(r11["vcalls"]) == 1 and r11["vcalls"][0]["record"] is False,
    r11["vcalls"])
chk("11c 回复来自策略层（识图桩的 say 发出）",
    any("识图回复" in t for tl in r11["dm"].sent for t in tl),
    r11["dm"].sent)
chk("11d AGENT_IMG_END 的 trigger=wait_follow",
    any("AGENT_IMG_END" in l and "trigger=wait_follow" in l
        for l in r11["log"]), [l for l in r11["log"]
                               if "AGENT_IMG_END" in l])

# 11e：旧轻量判定（v2 关）同样认 wait_follow
_gate_calls.clear()


def _gate_old(daemon, m, persona_name):
    _gate_calls.append(m.get("message_id"))
    return True


msg11b = group_msg("难道说？", "w7", trig="wait_follow", msg_id=7007,
                   image_urls=["https://img.example/v2.jpg"])
r11b = run_agent_case(msg11b, reply_v2_on=lambda: False,
                      chat_anti_interrupt_enabled=lambda: True,
                      _interrupt_gate=_gate_old)
chk("11e 旧闸门也被调（wait_follow 与 chat_random 同等待遇）",
    _gate_calls == ["w7"], _gate_calls)

# 11f：闲聊长度上限认 wait_follow（_len_cap_for）
with patched(A, chat_max_len=lambda: 80):
    cap_wf = A._len_cap_for(group_msg("x", "w8", trig="wait_follow"))
    cap_at = A._len_cap_for(group_msg("x", "w9", trig="at"))
chk("11f _len_cap_for：wait_follow 吃闲聊长度上限、at 不吃",
    cap_wf == 80 and cap_at == 0, (cap_wf, cap_at))

# 10j/10k：AGENT_WAIT 登记条件含旁观触发的另外两种（R6）
msg_r6a = group_msg("连发中的一句", "w10", trig="burst", msg_id=7010)
r_r6a = run_agent_case(msg_r6a)
chk("10j reason=burst：WAIT 分支也调 wait_follow",
    len(r_r6a["wf"]) == 1
    and any("AGENT_WAIT_FOLLOW " in l for l in r_r6a["log"]),
    (len(r_r6a["wf"]),))
msg_r6b = group_msg("群友对话里的一句", "w11", trig="peer_talk", msg_id=7011)
r_r6b = run_agent_case(msg_r6b)
chk("10k reason=peer_talk：WAIT 分支也调 wait_follow",
    len(r_r6b["wf"]) == 1
    and any("AGENT_WAIT_FOLLOW " in l for l in r_r6b["log"]),
    (len(r_r6b["wf"]),))

# 11g：防插嘴判定块对 wait_follow 生效（build_messages 的 skip_block 入口，
# 源码级钉住——运行时该处只在真实 build_messages 里拼装）
_src_agent = open(os.path.join("plugins", "qq-bot", "scripts",
                               "qq_bot_agent.py"), encoding="utf-8").read()
chk("11g 源码：旁观判定块条件含 wait_follow（与 chat_random 并列）",
    'msg.get("trigger_reason") in ("chat_random", "wait_follow")'
    in _src_agent)
chk("11h 源码：P3 压缩与 v2 闸门的触发原因元组含 wait_follow",
    _src_agent.count('("chat_random", "burst", "peer_talk", "wait_follow")')
    + _src_agent.count('("chat_random", "wait_follow")') >= 3)

# 12：DaemonClient.wait_follow——200 返回解析 JSON；非 200 抛 RuntimeError
_dcx = A.DaemonClient(PORT, TOKEN)
_dc_ok = _dcx.wait_follow("group", GID, U1, anchor_of())
chk("12a wait_follow：HTTP 200 → 返回解析后的 JSON",
    _dc_ok.get("ok") is True, _dc_ok)
try:
    _dcx.wait_follow("private", GID, U1, anchor_of())
    _dc_err = None
except RuntimeError as e:
    _dc_err = e
chk("12b wait_follow：非 200 → RuntimeError",
    isinstance(_dc_err, RuntimeError), repr(_dc_err))

# ---------------- 收尾 ----------------

try:
    SRV.shutdown()
    SRV.server_close()
except Exception:
    pass
if _SMOKE_OWN_DATA_DIR:
    shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)

print("\n== 结果: %s ==" % ("全部通过" if not fails else "失败 %d 项" % len(fails)))
sys.exit(1 if fails else 0)
