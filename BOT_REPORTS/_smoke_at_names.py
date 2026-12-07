# -*- coding: utf-8 -*-
"""冒烟：群消息里 @ 了别的群友时，机器人拿到的是名字而不是 QQ 号（2026-12-07 用户反馈）。

用户场景：群友发「@机器人 帮我@某某」，机器人回「没说要帮啥」。根因：NapCat 的 at 段不带 name，
daemon 把被 @ 的人渲染成「@QQ:号码」、agent 的引导行写成「@你和QQ:号码」——模型不知道那串数字是谁。
修法：daemon 用群成员列表（群名片优先、昵称其次）把 QQ 号换成名字，按群缓存；agent 引导行用名字，
并在这类消息上补一句有条件的提示。

数据目录隔离：import qq_daemon 前把 QQBOT_DATA_DIR 指到一次性临时目录，不读生产 ~/.zcode-qq-bot。
全部离线：群成员列表用桩（替换 daemon 实例的 _call_action），不联网、不连 NapCat。
跑完删临时目录。样例全部是假号与虚构昵称。"""
import os
import shutil
import sys
import tempfile
import threading
import time

sys.dont_write_bytecode = True
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 前生效：DATA_DIR 等模块常量在 import 时定死）
_TMP = tempfile.mkdtemp(prefix="atname_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP

import qq_daemon as D  # noqa: E402

BOT = 100000001          # 机器人（假号）
GID = 555001             # 群（假号）
UID = 99999              # 发言人（假号）
OTHER = 10086            # 被 @ 的群友（假号）
OTHER2 = 10010           # 第二个被 @ 的群友（假号）

fails = []
passed = 0


def chk(name, cond, detail=""):
    global passed
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(detail)) if (detail and not cond) else ""))
    if cond:
        passed += 1
    else:
        fails.append(name)


d = D.Daemon(ws_url="", token="", cfg={}, ctl_port=0)
d.login = {"user_id": BOT}

MEMBERS = [   # 群成员列表桩：群名片优先、昵称其次
    {"user_id": OTHER, "card": "极其", "nickname": "jiqi_9527"},
    {"user_id": OTHER2, "card": "", "nickname": "一铭0.94"},
    {"user_id": 30001, "card": "", "nickname": "没有名片的人"},
    {"user_id": BOT, "card": "智谱娘", "nickname": "zhipuniang"},
]
calls = []


def fake_call_action(action, params, timeout=None):
    calls.append((action, dict(params or {})))
    if action == "get_group_member_list":
        return [dict(m) for m in MEMBERS]
    raise RuntimeError("unexpected action %s" % action)


d._call_action = fake_call_action


def at(qq, name=None):
    """at 段；线上 NapCat 不带 name。"""
    data = {"qq": str(qq)}
    if name is not None:
        data["name"] = name
    return {"type": "at", "data": data}


def seg(text):
    return {"type": "text", "data": {"text": text}}


def run(segments, chat_type="group", warm_cache=False):
    """走 _handle_message_event 全链（拆段 → 换名字 → 触发判定 → 入箱）。
    默认从「缓存冷」起（启动后第一条的样子）；warm_cache=True 先把缓存填热。
    缓存冷时这条消息会换线程处理（拉名单），被@的消息本身还有「延迟 2.5 秒
    入箱」——所以先等在途的延迟入箱都落定、清空收件箱，再发本条，等它入箱。
    返回 (入箱的末条, 从处理到入箱的耗时)。"""
    time.sleep(3.2)            # 上一条被@消息的延迟入箱窗口（2.5 秒）
    with d.lock:
        d.inbox.clear()
    d._at_pending.clear()
    if warm_cache:
        warm()
    else:
        cold()
    ev = {"time": time.time(), "self_id": BOT, "message_type": chat_type,
          "group_id": GID if chat_type == "group" else None,
          "user_id": UID,
          "sender": {"user_id": UID, "nickname": "某群友", "card": ""},
          "message": segments, "message_id": "m%d" % (time.time_ns() % 10 ** 8)}
    with d.lock:
        d._group_whitelist()
    t0 = time.time()
    d._handle_message_event(ev)
    items = []
    deadline = time.time() + 10
    while time.time() < deadline:
        with d.lock:
            items = list(d.inbox)
        if items:
            break
        time.sleep(0.2)
    return ((items[-1] if items else None), time.time() - t0)


def warm():
    """把本群的成员名单缓存填热（模拟「这个群最近已经拉过名单」）。"""
    d._fetch_at_names(GID)
    calls[:] = []


def cold():
    """清空缓存（模拟「启动后第一条」）。"""
    with d.lock:
        d._at_name_cache.clear()
    calls[:] = []


def resolve(segments, chat_type="group"):
    """只走「拆段＋换名字」这一层（缓存热时的同步路径），返回 info（不入箱、不触发）。"""
    warm()
    info = D.extract_message_info(segments, str(BOT))
    if chat_type == "group" and d._needs_at_names(info):
        d._resolve_at_names(info, d._at_name_table(GID))
    return info


# ---------------- A：拆段渲染（名字优先） ----------------
cold()
info = resolve([at(BOT), seg("帮我@"), at(OTHER), seg("！！")])
chk("A1 at 段不带 name：被@的人渲染成群名片而不是 QQ 号",
    "@极其" in info["text"] and "@QQ:" not in info["text"], info["text"])
chk("A2 @机器人自己不进文本", "@智谱娘" not in info["text"] and "@zhipuniang" not in info["text"],
    info["text"])
chk("A3 at_me 为真、at_users 两个", info["at_me"] is True and info["at_users"] == [str(BOT), str(OTHER)])

info2 = resolve([at(BOT), at(OTHER), at(OTHER2), seg("你们俩")])
chk("A4 缓存热时换名字不调接口", sum(1 for a, _ in calls if a == "get_group_member_list") == 0,
    calls)
chk("A6 没群名片的人用昵称", "@一铭0.94" in info2["text"], info2["text"])
chk("A7 at_users 顺序不变（仍是 QQ 号，供触发判定用）",
    info2["at_users"] == [str(BOT), str(OTHER), str(OTHER2)], info2["at_users"])
chk("A8 新增 at_names：被@的其它人的显示名（不含机器人自己）",
    info2.get("at_names") == ["极其", "一铭0.94"], info2.get("at_names"))

# ---------------- B：退路与不变量 ----------------
info = resolve([at(BOT), seg("@"), at(77777777), seg("在吗")])
chk("B1 列表里查不到的人（刚退群等）退回 @QQ:号码",
    "@QQ:77777777" in info["text"], info["text"])
chk("B2 一个名字都查不到时不设 at_names", "at_names" not in info, info.get("at_names"))

# 两个人里只有一个查到名字：at_names 与 at_other_qq 逐位对应、查不到的那一位留空
info = resolve([at(BOT), at(77777777), at(OTHER), seg("你们俩")])
chk("B2b 逐位对应：第一个查不到留空、第二个是群名片",
    info.get("at_names") == ["", "极其"], info.get("at_names"))
chk("B2c 文本：查不到的还是 @QQ:号码、查到的换成名字",
    "@QQ:77777777" in info["text"] and "@极其" in info["text"], info["text"])

# 号码互为前缀：短号不能命中长号的前缀（独立审查必须修-3：第二个人被渲染成「甲乙丙666」）
OTHER3 = 10086666      # OTHER=10086 的延长
MEMBERS.append({"user_id": OTHER3, "card": "戊戊戊", "nickname": "wuwuwu"})
info = resolve([at(BOT), at(OTHER), at(OTHER3), seg("过来一下")])
chk("B2d 号码互为前缀：两个人各是各的名字",
    "@极其" in info["text"] and "@戊戊戊" in info["text"]
    and "666" not in info["text"].replace("@QQ:", ""), info["text"])
chk("B2e 号码互为前缀：at_names 逐位对应",
    info.get("at_names") == ["极其", "戊戊戊"], info.get("at_names"))
# 反过来：长号在前、短号在后
info = resolve([at(BOT), at(OTHER3), at(OTHER), seg("过来一下")])
chk("B2f 号码互为前缀（长号在前）：两个人各是各的名字",
    "@戊戊戊" in info["text"] and "@极其" in info["text"]
    and "@QQ:" not in info["text"], info["text"])

info = resolve([at(BOT), seg("在吗")])
chk("B3 只@机器人：文本与从前后一致（@自己不进文本）", info["text"] == "在吗", info["text"])
chk("B4 只@机器人：at_names 为空", (info.get("at_names") or []) == [], info.get("at_names"))

# 没@机器人、@了别人（群友之间的对话）：一律不换名字、不读群名片
#（独立审查必须修-2：范围只落在被@的消息上；第一版把越界行为钉成了期望）
cold()
_raw = D.extract_message_info([at(OTHER), seg("早上好")], str(BOT))
chk("B5 没@机器人、@了别人：不需要换名字", d._needs_at_names(_raw) is False)
chk("B5b 缓存冷、成员表为空时换名字是空操作",
    d._resolve_at_names(dict(_raw), None).get("text") == "@QQ:%s早上好" % OTHER,
    _raw["text"])
item, _dt = run([at(OTHER), seg("早上好")])
chk("B5c 全链：没@机器人的消息文本与修复前逐字相同、不调接口",
    item is not None and item.get("text") == "@QQ:%s早上好" % OTHER
    and sum(1 for a, _ in calls if a == "get_group_member_list") == 0,
    item and (item.get("text"), calls))
chk("B5d 全链：不@机器人时没有 at_names 键", item is not None and not item.get("at_names"),
    item and item.get("at_names"))

info = resolve([at(OTHER, name="旧名字"), seg("hi")])
chk("B6 at 段自带 name 时沿用段里的 name", "@旧名字" in info["text"], info["text"])

# 私聊里的 at：不换名字、不查群成员
cold()
item, _dt = run([at(BOT), at(OTHER), seg("在吗")], chat_type="private")
chk("B7 私聊：不换名字、不调群成员接口",
    item is None or ("@QQ:%d" % OTHER in str(item.get("text"))
                     and sum(1 for a, _ in calls if a == "get_group_member_list") == 0),
    item and item.get("text"))

# ---------------- B9：收线程上绝不能同步等接口（独立审查必须修-1） ----------------
# 忠实模拟生产的结构：事件处理跑在「收线程」上，接口回包也只能由这根线程
# 派发（它处理完当前事件之后才会去派发）。所以桩里的 call() 必须真的阻塞等
# 回包：处理函数若在收线程上同步调它，就永远等不到 → 等满超时 → 用例变红。
# 第一版的桩直接返回结果，线上必挂的代码它也放行——这个用例就是为了堵这个盲区。
cold()
_orig_call = d._call_action


class _Echo(object):
    def __init__(self, answer_timeout):
        self.ev = threading.Event()
        self.n = 0
        self.answer_timeout = answer_timeout

    def call(self, action, params, timeout=None):
        calls.append((action, dict(params or {})))
        self.n += 1
        # 真的等「回包被派发」；没人派发就等满超时（模拟线上死等）
        self.ev.wait(self.answer_timeout)
        return [dict(m) for m in MEMBERS]


def _pump(answer_timeout):
    """在收线程上处理一条「被@且@了别人」的消息（缓存冷），计时返回。
    修复正确时：处理函数发现缓存冷 → 换线程 → 立刻返回（后台线程里去等回包）。"""
    cold()
    echo = _Echo(answer_timeout)
    d._call_action = echo.call
    ev = {"time": time.time(), "self_id": BOT, "message_type": "group", "group_id": GID,
          "user_id": UID, "sender": {"user_id": UID, "nickname": "某群友", "card": ""},
          "message": [at(BOT), at(OTHER), seg("在吗")], "message_id": "mp%d" % (time.time_ns() % 10 ** 6)}
    with d.lock:
        d._group_whitelist()
    t0 = time.time()
    th = threading.Thread(target=d._handle_message_event, args=(ev,), daemon=True)
    th.start()
    th.join(6.0)
    dt = time.time() - t0
    # 收线程「处理完当前事件」了，现在派发回包
    echo.ev.set()
    d._call_action = _orig_call
    return dt, th.is_alive(), echo.n


dt, alive, n = _pump(8.0)
chk("B9a 缓存冷：收线程上的处理 1 秒内返回（不在收线程上等回包）",
    not alive and dt < 1.0, "%.2fs alive=%s" % (dt, alive))
chk("B9b 接口是在别的线程上调的（收线程返回后才发出）", n == 1, n)

# 对照：把「缓存永远是冷的、且不允许换线程」这个缺陷坐实——直接在当前线程
# （扮演收线程）上调 _fetch_at_names，必须等满超时。证明这个桩真能抓到问题
_orig_call = d._call_action
_e2 = _Echo(2.0)
d._call_action = _e2.call
t0 = time.time()
th2 = threading.Thread(target=d._fetch_at_names, args=(GID,), daemon=True)
th2.start()
th2.join(1.0)
chk("B9c 对照：同步等回包的线程在回包派发前确实卡着（桩有效）", th2.is_alive())
_e2.ev.set()
th2.join(3.0)
d._call_action = _orig_call
chk("B9d 对照：回包派发后它才返回", not th2.is_alive() and time.time() - t0 >= 1.0)

# ---------------- B10：拉取失败 / 缓存时效 ----------------
cold()


def boom(action, params, timeout=None):
    calls.append((action, dict(params or {})))
    raise OSError("connection reset")


d._call_action = boom
item, _dt = run([at(BOT), at(OTHER), seg("在吗")])
chk("B10a 成员列表拉不到：按 @QQ:号码 入箱、不抛异常",
    item is not None and "@QQ:%d" % OTHER in str(item.get("text"))
    and not item.get("at_names"), item and (item.get("text"), item.get("at_names")))
chk("B10b 拉取失败后留退避条目（60 秒内不再敲接口）",
    d._at_name_table(GID) is None and sum(1 for a, _ in calls
                                          if a == "get_group_member_list") == 1, calls)
d._call_action = _orig_call

warm()
chk("B10c 缓存热：有效期 600 秒内可直接用", d._at_name_table(GID) is not None)
with d.lock:
    d._at_name_cache[str(GID)] = (time.time() - 700, {"x": "y"})
chk("B10d 缓存过期（超过 600 秒）要重拉", d._at_name_table(GID) is None)

# ---------------- C：全链入箱 ----------------
item, _dt = run([at(BOT), seg("帮我@"), at(OTHER), seg("！！极其？！")])
chk("C1 入箱的 text 带群名片", item is not None and "@极其" in str(item.get("text")), item and item.get("text"))
chk("C2 入箱的 at_names 带名字", item is not None and item.get("at_names") == ["极其"], item and item.get("at_names"))
chk("C3 入箱的 at_users 仍是 QQ 号", item is not None and item.get("at_users") == [str(BOT), str(OTHER)],
    item and item.get("at_users"))
chk("C4 触发原因仍是 at", item is not None and item.get("trigger_reason") == "at",
    item and item.get("trigger_reason"))
chk("C4b 缓存冷（要换线程拉名单）时入箱不明显变慢：8 秒内",
    item is not None and _dt < 8.0, "%.1fs" % _dt)

item, _dt = run([at(BOT), seg("在吗")])
chk("C5 只@机器人的消息不带 at_names 键（提示词那一句不注入）",
    item is not None and not item.get("at_names"), item and item.get("at_names"))

# （缓存时效见 B10c / B10d；原先这里有一条只查缓存条目结构的 D1，已并入）

# ---------------- E：agent 侧——引导行用名字、说明句有条件注入 ----------------
# 同一个隔离数据目录下再 import agent（import 即开日志/登记，都是临时目录内）
import qq_bot_agent as A  # noqa: E402


class _ND(object):
    """最小假 daemon：只要 history / group_names。"""

    def history(self, chat_type, chat_id, limit=30):
        return []

    def group_names(self):
        return {}


def gmsg(text, at_me, at_users, at_names=None, trig="at", legacy=False):
    """按新 daemon 的入箱格式造消息（带 at_others）；legacy=True 造旧格式（不带）。"""
    m = {"chat_type": "group", "chat_id": GID, "chat_name": "测试群",
         "sender_id": UID, "sender_name": "某群友", "text": text,
         "at_me": at_me, "at_users": at_users, "image_urls": [],
         "has_reply": False, "trigger_reason": trig, "id": int(time.time()) % 100000}
    if not legacy:
        m["at_others"] = [q for q in at_users if q != str(BOT)]
    if at_names is not None:
        m["at_names"] = at_names
    return m


def user_block(m):
    msgs, _p = A.build_messages(_ND(), m)
    return str(msgs[-1]["content"])


def now_line(block):
    i = block.rfind("【现在】")
    return block[i:].split("\n", 1)[0] if i >= 0 else ""


b = user_block(gmsg("帮我@极其 ！！", True, [str(BOT), str(OTHER)], ["极其"]))
chk("E1 引导行用名字：@你和极其 说", "@你和极其说：" in now_line(b), now_line(b))
chk("E2 引导行不再出现 QQ 号", "QQ:%d" % OTHER not in now_line(b), now_line(b))
chk("E3 这类消息带「被@的不止你」说明句", "被@的不止你" in b)

b = user_block(gmsg("帮我@QQ:%d 在吗" % OTHER, True, [str(BOT), str(OTHER)]))
chk("E4 拿不到名字：引导行退回 QQ 号、不带说明句",
    ("和QQ:%d说：" % OTHER) in now_line(b) and "被@的不止你" not in b, now_line(b))

b = user_block(gmsg("在吗", True, [str(BOT)]))
chk("E5 只@机器人：引导行「@你说」、不带说明句",
    "@你说：" in now_line(b) and "被@的不止你" not in b)

b = user_block(gmsg("哈哈哈", False, []))
chk("E6 普通群消息：不带说明句", "被@的不止你" not in b)

b = user_block(gmsg("在吗", True, [str(BOT), str(OTHER)], ["极其"], trig="reply_to_bot"))
chk("E7 被回复且@了别人：也带说明句", "被@的不止你" in b)

# 旧 daemon 的消息（没有 at_others 键）在真实系统里不会出现（同一个包一起升级）；
# 这里只钉「不抛异常、说明句照常注入」——老办法剔机器人号靠的是写死的号，本测试的
# 机器人号故意不是它，所以不对引导行里的名单做断言
b = user_block(gmsg("帮我@极其", True, [str(BOT), str(OTHER)], ["极其"], legacy=True))
chk("E7b 旧格式消息不抛异常、说明句照常注入", "被@的不止你" in b, now_line(b))

# 两个人里只有一个查到名字（另一个刚退群）：走 daemon 全链拿到真实产出，再交给 agent。
# 引导行不能漏掉没查到名字的那个、也不能把名字安错人
item, _dt = run([at(BOT), at(77777777), at(OTHER), seg("你们俩在吗")])
chk("E8b daemon 全链：at_names 与 at_others 等长、逐位对应",
    item is not None and item.get("at_others") == ["77777777", str(OTHER)]
    and item.get("at_names") == ["", "极其"],
    item and (item.get("at_others"), item.get("at_names")))
b = user_block(dict(item))
nl = now_line(b)
chk("E9 两个被@的人、只有一个有名字：有名字的写名字", "@你" in nl and "极其" in nl, nl)
chk("E10 没名字的那个以 QQ 号列出、不被漏掉", "QQ:77777777" in nl, nl)
chk("E11 顺序与消息里@的顺序一致（号码在前、名字在后）",
    nl.find("QQ:77777777") < nl.find("极其"), nl)
chk("E11b 这类消息也带说明句", "被@的不止你" in b)

# 反过来：第一个有名字、第二个没有（防止把名字安到错的人头上）
item, _dt = run([at(BOT), at(OTHER), at(77777777), seg("你们俩")])
b = user_block(dict(item))
nl = now_line(b)
chk("E11c 第一个有名字、第二个没有：顺序仍是名字在前、号码在后",
    nl.find("极其") < nl.find("QQ:77777777"), nl)

# 私聊里即使带了 at_names 也不注入（条件里限定了群聊）
m = gmsg("帮我@极其", True, [str(BOT), str(OTHER)], ["极其"])
m["chat_type"] = "private"
m["chat_id"] = UID
b = user_block(m)
chk("E8 私聊不注入说明句", "被@的不止你" not in b)

def _cleanup():
    """删自己建的隔离目录。agent 一 import 就给 usage_log.jsonl 挂了文件句柄，
    进程活着时 Windows 删不掉——先关掉它。删不掉就如实报告（不谎报 cleaned）。"""
    import logging
    for h in list(logging.getLogger("usage").handlers):
        try:
            h.close()
        except Exception:
            pass
        logging.getLogger("usage").removeHandler(h)
    shutil.rmtree(_TMP, ignore_errors=True)
    return not os.path.isdir(_TMP)


print("%d 项通过，%d 项失败" % (passed, len(fails)))
if not fails:
    # 全绿才清自建的临时目录（FAIL 时保留现场供排查）
    if _cleanup():
        print("cleaned: %s" % _TMP)
    else:
        print("CLEANUP_FAIL 临时目录没删掉（进程退出后可手工删）：%s" % _TMP)
        sys.exit(2)
sys.exit(1 if fails else 0)
