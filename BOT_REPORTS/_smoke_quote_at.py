# -*- coding: utf-8 -*-
"""冒烟：群聊「引用别人的消息 + @机器人」三处有条件注入（WP-20，2026-12-09 用户反馈）。

用户场景：群友引用回复了另一位群友的消息、同时 @机器人，自己没说别的——机器人
把它当成一次普通 @，顺着群里当时在聊的别的话题接了一句。被引原文其实早就送到了
模型面前（rt_note），缺的是「这是引用回复、要回应的是被引用的那条」这句点破。
修法（全部有条件注入，条件＝群聊＋带引用＋被引的不是机器人自己的话＋被直接 @）：
  1) rt_note 在「【被引用的原文】」行后补引用意图说明；被引原文取不到时如实给
     「没取到」行再补说明（此前这种情况连「这是引用回复」都没有）；
  2) 「【现在】」行：TA 自己的话去掉对别人的 @ 之后一个字不剩时，「说：」后面写
     「（没说别的，只引用了上面那条并 @ 了你）」，不再把「@甲 @乙」当成 TA 说的话
     （拿不准名字就维持原样）；
  3) 「必须回应」强制重问的提示换成贴合引用情形的一句；其余情形一字不变。

用法：
  python BOT_REPORTS/_smoke_quote_at.py [--scripts <被测 scripts 目录>]
                                        [--base <基线 scripts 目录>]
  被测默认＝仓库 plugins/qq-bot/scripts；--base 指向 git archive 导出的基线副本
  （35ac44b）的 scripts 目录时，逐字节不变块做两边对照（同一批构造消息分别喂给
  两边 build_messages，断言 messages 完全相等）；缺省 --base 时该块记 SKIP。
  对基线副本跑（--scripts 指向基线）应当红：命中条件的断言全不满足。

全部离线（不调模型；强制重问块用脚本化的假模型链）；数据目录隔离：import 前
把 QQBOT_DATA_DIR 指到一次性临时目录，不读生产 ~/.zcode-qq-bot。样例全部是
假号与虚构群名/人名。跑完（全绿时）删临时目录。
"""
import argparse
import copy
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测的 scripts 目录（仓库当前版或任意导出副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（35ac44b 导出副本）；给了才跑逐字节对照块")
ap.add_argument("--golden", default="",
                help="导出目录：把 B 块不命中场景两边的提示词写成 golden_compare "
                     "的 {id,system,user} jsonl（golden_base.jsonl / golden_cand.jsonl）；"
                     "用绝对路径传给 eval/golden_compare.py 比对")
args = ap.parse_args()

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.abspath(args.scripts))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 前生效：DATA_DIR 等模块常量在 import 时定死）
_TMP = tempfile.mkdtemp(prefix="quote_at_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP

import qq_bot_agent as A  # noqa: E402  （被测副本）


def load_agent_copy(src_dir, name):
    """把另一份 qq_bot_agent.py 以别名装进来（qq_daemon/qq_common 等共享
    sys.modules 里已加载的那份——本单不改那些文件，两边内容一致）。"""
    path = os.path.join(os.path.abspath(src_dir), "qq_bot_agent.py")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


A0 = None
if args.base:
    if os.path.isdir(os.path.join(args.base, "qq_bot_agent.py")) or \
            os.path.isfile(os.path.join(args.base, "qq_bot_agent.py")):
        A0 = load_agent_copy(args.base, "qq_bot_agent_base_p20w")
    else:
        print("FAIL --base 目录里找不到 qq_bot_agent.py：%s" % args.base)
        sys.exit(2)

for _m in (A, A0):
    if _m is None:
        continue
    _m.PROMPT_V2_FORCE = True     # 断言按 v2 提示词写；v1 对照在 B 块里临时切 False
    _m.REPLY_JSON_FORCE = False   # 强制重问块走文本协议（脚本化输出才对得上）
    try:
        _m.log_usage = lambda *a, **k: None
    except Exception:
        pass

BOT = "100000001"     # 机器人（假号）
GID = "555001"        # 群（假号）
UID = "99999"         # 发言人（假号）
OTHER_QQ = "10086"    # 被 @ 的群友（假号）
NOW = time.time()
# 历史块：几行 2 小时前的旧话（「2小时前」在整场冒烟期间不会跳变，保证
# 两边逐字节对照不被相对时间打散）
HIST = [
    {"ts": NOW - 7200, "message_id": "h1", "sender_id": "20001",
     "sender_name": "小鱼", "is_bot": False, "text": "群里有人钓过夜钓吗",
     "image_urls": []},
    {"ts": NOW - 7100, "message_id": "h2", "sender_id": "20003",
     "sender_name": "老周", "is_bot": False, "text": "钓过，夏天去才行",
     "image_urls": []},
    {"ts": NOW - 7000, "message_id": "h3", "sender_id": BOT,
     "sender_name": "浮标酱", "is_bot": True, "text": "夜钓记得带够照明",
     "image_urls": []},
]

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


def skip(name):
    print("SKIP " + name)


class _ND(object):
    """最小假 daemon：history 给定值，其余无副作用空操作。"""

    def __init__(self, hist=None):
        self._h = list(hist or [])

    def history(self, chat_type, chat_id, limit=30):
        return list(self._h)

    def group_names(self):
        return {}

    def __getattr__(self, name):
        def _noop(*a, **k):
            return {"ok": False, "error": "smoke: no side effects"}
        return _noop


def qmsg(text, at_me=True, at_users=None, at_others=None, at_names=None,
         has_reply=True, reply_text="", reply_to=None, trig="at",
         img=None, record=False, chat_type="group"):
    """按 daemon 入箱格式造消息（引用＋@ 场景）。"""
    m = {
        "id": 4321, "ts": NOW - 5, "message_id": "m4321",
        "chat_type": chat_type,
        "chat_id": GID if chat_type == "group" else UID,
        "chat_name": "周末钓鱼群",
        "sender_id": UID, "sender_name": "阿凯",
        "text": text,
        "at_me": at_me,
        "at_users": at_users if at_users is not None
        else ([BOT] + [q for q in (at_others or [])]),
        "at_others": list(at_others or []),
        "at_names": list(at_names or []),
        "image_urls": list(img or []),
        "merged_nearby_image": False,
        "has_reply": has_reply,
        "reply_to": reply_to,
        "reply_text": reply_text,
        "reply_id": "r999",
        "face_count": 0, "has_record": record,
        "record_file": "", "record_url": "",
        "forward_lines": [],
        "trigger_reason": trig,
    }
    return m


def quote_to(name, text, is_bot=False, qq="20002"):
    return {"sender_name": name, "text": text, "is_bot": is_bot, "sender_id": qq}


def user_block(m, agent=None):
    msgs, persona = (agent or A).build_messages(_ND(HIST), copy.deepcopy(m))
    return str(msgs[-1]["content"])


def now_line(block):
    i = block.rfind("【现在】")
    return block[i:].split("\n", 1)[0] if i >= 0 else ""


QUOTE_Q = "夜钓到底要不要带夜光漂？第一次去不懂"
INTENT_HEAD = "（TA 这条是引用回复：TA 引用了上面这条消息来跟你说话"
BODY_ONLY_AT = "（没说别的，只引用了上面那条并 @ 了你）"
MUST_NEW = "（系统提示：对方这条是在直接跟你说话——TA 引用了一条消息并 @你"
MUST_OLD_MARK = "不知道说什么就简短应一声"

# ---------------- A：条件命中（对基线跑时本块应当红） ----------------
m = qmsg("@大勇", at_others=[OTHER_QQ], at_names=["大勇"],
         reply_to=quote_to("小鱼", QUOTE_Q), reply_text=QUOTE_Q)
b = user_block(m)
nl = now_line(b)
chk("A1 命中：被引原文行后紧跟引用意图说明",
    ("\n【被引用的原文】小鱼：" + QUOTE_Q + "\n" + INTENT_HEAD) in b, b[-500:])
chk("A1b 命中：只@人没说话时「说：」后是（没说别的…）",
    ("@你和大勇说：" + BODY_ONLY_AT) in nl, nl)
chk("A1c 命中：意图说明四层意思都在",
    all(k in b for k in ("引用回复", "对这条被引用的消息作出回应", "只是引子",
                         "同时 @ 了别人时也一样")))
chk("A1d 命中：不再把「@大勇」当成 TA 说的话", "@你和大勇说：" + BODY_ONLY_AT in nl, nl)

m = qmsg("", reply_to=quote_to("小鱼", QUOTE_Q), reply_text=QUOTE_Q)
nl = now_line(user_block(m))
chk("A2 命中：只@机器人没说话也一样改写",
    ("@你说：" + BODY_ONLY_AT) in nl, nl)

m = qmsg("你怎么看", reply_to=quote_to("小鱼", QUOTE_Q), reply_text=QUOTE_Q)
nl = now_line(user_block(m))
chk("A3 命中：TA 说了引子时正文原样保留",
    ("说：你怎么看" in nl) and (BODY_ONLY_AT not in nl), nl)
chk("A3b 命中：说了引子也带意图说明", INTENT_HEAD in user_block(m))

m = qmsg("", has_reply=True, reply_to=None, reply_text="")
nl = now_line(user_block(m))
chk("A4 命中：被引原文取不到时给「没取到」行＋说明",
    ("\n【被引用的原文】对方：没取到（已经不在最近的聊天记录里）\n"
     + INTENT_HEAD) in user_block(m) and (BODY_ONLY_AT in nl), nl)

m = qmsg("这是啥意思", has_reply=True, reply_to=None, reply_text="")
nl = now_line(user_block(m))
chk("A4b 取不到＋引子：正文原样、说明照给",
    ("说：这是啥意思" in nl) and ("没取到（已经不在最近的聊天记录里）" in user_block(m)), nl)

QTXT = "我买了套新钓箱，可重了"
m = qmsg("哈哈哈", reply_to=quote_to("大勇", QTXT), reply_text=QTXT)
b = user_block(m)
chk("A5 命中：玩笑被引也带意图说明", INTENT_HEAD in b)

RQTXT = "这是我上周在水库的收获，怎么样"
m = qmsg("", img=["https://example.invalid/pic.jpg"],
         reply_to=quote_to("小鱼", RQTXT), reply_text=RQTXT)
b = user_block(m)
chk("A6 命中：带图引用＝图也算被引内容，说明照给",
    INTENT_HEAD in b and "这条被引用的消息带图片" in b, b[-400:])

m = qmsg("[图片]", img=["https://example.invalid/pic.jpg"],
         reply_to=quote_to("小鱼", QUOTE_Q), reply_text=QUOTE_Q)
nl = now_line(user_block(m))
chk("A7 本条自带图：「说：」后维持图片占位、不写（没说别的…）",
    (BODY_ONLY_AT not in nl) and ("图" in nl) and INTENT_HEAD in user_block(m), nl)

m = qmsg("@QQ:7654321", at_others=["7654321"], at_names=["大勇"],
         reply_to=quote_to("小鱼", QUOTE_Q), reply_text=QUOTE_Q)
nl = now_line(user_block(m))
chk("A8 名字对不上（文本里是 @QQ:号）：维持原样不改写",
    ("说：@QQ:7654321" in nl) and (BODY_ONLY_AT not in nl)
    and INTENT_HEAD in user_block(m), nl)

# A9/A10 强制重问（脚本化假模型链：第一次只挂表情 → 策略层带提示重问一次）
class _Scripted(object):
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = []

    def __call__(self, messages, text_ctx="", budget_sec=None, route="reply", **kw):
        self.calls.append([dict(x) for x in messages])
        out = self.outputs.pop(0) if self.outputs else "好呀"
        return ("scripted-model", out)


def run_must_reply(m, agent=None):
    agent = agent or A
    scripted = _Scripted(["[回应:5]", "夜光漂新手建议带一只，不贵"])
    orig = agent.call_glm_with_fallback
    agent.call_glm_with_fallback = scripted
    try:
        msgs, _p = agent.build_messages(_ND(HIST), copy.deepcopy(m))
        _mo, reply = agent._generate_reply_v2(_ND(HIST), copy.deepcopy(m),
                                              [dict(x) for x in msgs], gate="")
    finally:
        agent.call_glm_with_fallback = orig
    return scripted, reply


m = qmsg("@大勇", at_others=[OTHER_QQ], at_names=["大勇"],
         reply_to=quote_to("小鱼", QUOTE_Q), reply_text=QUOTE_Q)
sc, reply = run_must_reply(m)
chk("A9 引用+@：强制重问用的是贴合引用情形的新提示",
    len(sc.calls) == 2 and MUST_NEW in sc.calls[-1][1]["content"]
    and MUST_OLD_MARK not in sc.calls[-1][1]["content"]
    and "夜光漂" in str(reply),
    (len(sc.calls), str(reply)[:80]))

m = qmsg("今晚有人去水库吗", has_reply=False, trig="at")
sc, reply = run_must_reply(m)
chk("A10 普通直@（无引用）：重问提示保持原句一字不变",
    len(sc.calls) == 2 and (MUST_NEW not in sc.calls[-1][1]["content"])
    and (MUST_OLD_MARK in sc.calls[-1][1]["content"]),
    (len(sc.calls), sc.calls[-1][1]["content"][-120:] if sc.calls else ""))

# ---------------- A2：细化条款（2026-12-09 二次派单） ----------------
# 细化1＝_quote_only_at_others 带图不再一票否决（被引消息的图会被 daemon 并进
# 本条 image_urls，带图＋只@没说话正是真实报告的形态）；细化2＝命中引用且只@
# 没说话时不再追加旧的「（被@的不止你：…）」说明（实测它让第一次调用就沉默的
# 次数翻倍）。其余消息两条都不影响：(c)(d)(e) 钉旧说明照旧追加、(f) 钉逐字节。
QUOTE_FOR_A2 = "看这个，我钓的第一条"
m = qmsg("", img=["https://example.invalid/quoted.jpg"],
         reply_to=quote_to("大勇", QUOTE_FOR_A2), reply_text=QUOTE_FOR_A2,
         at_others=[OTHER_QQ], at_names=["大勇"])
b = user_block(m)
nl = now_line(b)
chk("细化2·(a1) 引用+只@（本条带图=被引图并入）：不再出现「被@的不止你」",
    "被@的不止你" not in b, nl)
chk("细化1·(a2) 引用+只@（本条带图）：「说：」后仍改写成（没说别的…）",
    ("@你和大勇说：" + BODY_ONLY_AT) in nl, nl)
chk("细化2·(a3) 命中形态完整：被引原文行（含带图括注）后紧跟意图说明",
    ("\n【被引用的原文】大勇：" + QUOTE_FOR_A2
     + "（这条被引用的消息带图片——下方附的图就是它，结合图回答）\n" + INTENT_HEAD) in b,
    b[-400:])

m = qmsg("", reply_to=quote_to("大勇", QUOTE_FOR_A2), reply_text=QUOTE_FOR_A2,
         at_others=[OTHER_QQ], at_names=["大勇"])
nl = now_line(user_block(m))
chk("细化2·(b1) 引用+只@（不带图）：不再出现「被@的不止你」",
    "被@的不止你" not in user_block(m))
chk("细化1·(b2) 引用+只@（不带图）：「说：」后照旧改写",
    ("@你和大勇说：" + BODY_ONLY_AT) in nl, nl)

m = qmsg("帮我@大勇 ！！", at_others=[OTHER_QQ], at_names=["大勇"],
         reply_to=quote_to("大勇", QUOTE_FOR_A2), reply_text=QUOTE_FOR_A2)
b = user_block(m)
nl = now_line(b)
chk("细化2·(c1) 引用+自己说了话（帮我@某某）：旧说明照旧追加",
    "被@的不止你" in b, nl)
chk("条款二·(c2) 引用+自己说了话：「说：」后不改写",
    ("说：帮我@大勇 ！！" in nl) and (BODY_ONLY_AT not in nl), nl)

m = qmsg("", has_reply=False, at_others=[OTHER_QQ], at_names=["大勇"])
b = user_block(m)
chk("细化2·(d1) 不引用+只@别人：旧说明照旧追加（12-07 行为不变）",
    "被@的不止你" in b, now_line(b))

m = qmsg("", record=True, reply_to=quote_to("大勇", QUOTE_FOR_A2),
         reply_text=QUOTE_FOR_A2, at_others=[OTHER_QQ], at_names=["大勇"])
b = user_block(m)
nl = now_line(b)
chk("细化2·(e1) 引用+只@+语音（has_record）：旧说明照旧追加",
    "被@的不止你" in b, nl)
chk("细化1·(e2) 引用+只@+语音（has_record）：不改写（语音是本条自己的内容）",
    BODY_ONLY_AT not in nl, nl)

# ---------------- B：条件不命中 → 与基线逐字节相等 ----------------
B_CASES = [
    ("B1 引用机器人自己的话＋文字＋@",
     qmsg("你刚说的夜钓怎么报名", reply_to=quote_to("浮标酱", "夜钓活动我组织", is_bot=True,
                                                    qq=BOT),
          reply_text="夜钓活动我组织")),
    ("B2 不带引用的普通 @（有正文）",
     qmsg("今晚有人去水库吗", has_reply=False)),
    ("B3 私聊带引用",
     qmsg("你说的是什么意思", at_me=False, has_reply=True,
          reply_to=quote_to("老周", "水库周末人最多"), reply_text="水库周末人最多",
          trig="always", chat_type="private")),
    ("B4 群聊引用别人但没 @ 机器人（旁观）",
     qmsg("大勇你说是不是", at_me=False, at_users=[OTHER_QQ], at_others=[OTHER_QQ],
          at_names=["大勇"], reply_to=quote_to("大勇", "我周末值班去不了"),
          reply_text="我周末值班去不了", trig="chat_random")),
    ("B5 裸 @（只@没写正文、无引用）",
     qmsg("", has_reply=False)),
    ("B6 引用机器人自己的话＋只 @（没说话）",
     qmsg("", reply_to=quote_to("浮标酱", "夜钓记得带够照明", is_bot=True, qq=BOT),
          reply_text="夜钓记得带够照明")),
    ("B7 不引用＋只 @ 别人＋带图（细化1 的 has_reply 守卫）",
     qmsg("", has_reply=False, at_others=[OTHER_QQ], at_names=["大勇"],
          img=["https://example.invalid/own.jpg"])),
    # 审查补的一条（B3 里 at_me 是 False：把命中判定里的「只在群聊」去掉，冒烟
    # 不会红——这一条在私聊里被 @ 且带引用，才守得住那个条件）
    ("B8 私聊＋被 @＋引用别人的话（守住「只在群聊」）",
     qmsg("", has_reply=True, reply_to=quote_to("老周", "水库周末人最多"),
          reply_text="水库周末人最多", trig="at", chat_type="private")),
]

# 不命中消息上三处新注入的文字一个都不该出现。逐字节对照要给了 --base 才跑，
# 这几条不靠基线、每次回归都跑：命中判定里任何一个条件被去掉，至少在这里露头。
_NEW_MARKS = (INTENT_HEAD, BODY_ONLY_AT, "没取到（已经不在最近的聊天记录里）")
for name, m in B_CASES:
    b = user_block(m)
    hit = [x for x in _NEW_MARKS if x in b]
    chk("不命中·%s：三处新注入的文字都不出现" % name, not hit,
        ("出现了：%s" % hit[0]) if hit else "")

if A0 is not None:
    for mode, force in (("v2", True), ("v1", False)):
        A.PROMPT_V2_FORCE = force
        A0.PROMPT_V2_FORCE = force
        for name, m in B_CASES:
            ma, pa = A.build_messages(_ND(HIST), copy.deepcopy(m))
            mb, pb = A0.build_messages(_ND(HIST), copy.deepcopy(m))
            ma_c = [str(x.get("content")) for x in ma]
            mb_c = [str(x.get("content")) for x in mb]
            same = (ma_c == mb_c) and (pa == pb)
            if not same:
                import json as _json
                da = _json.dumps(ma_c, ensure_ascii=False)
                db = _json.dumps(mb_c, ensure_ascii=False)
                try:
                    i = next(k for k in range(min(len(da), len(db)))
                             if da[k] != db[k])
                    detail = "首个差异@%d …被测：%s || 基线：%s" % (
                        i, da[max(0, i - 40):i + 40], db[max(0, i - 40):i + 40])
                except StopIteration:
                    detail = "长度不同：%d vs %d" % (len(da), len(db))
                chk("%s：%s（与基线逐字节相等）" % (mode, name), False, detail)
            else:
                chk("%s：%s（与基线逐字节相等）" % (mode, name), True)
    A.PROMPT_V2_FORCE = True
    A0.PROMPT_V2_FORCE = True
else:
    for name, _m in B_CASES:
        skip("%s（未提供 --base，逐字节对照不跑）" % name)

# ---------------- golden 导出（可选）：B 块不命中场景两边提示词 ----------------
if args.golden and A0 is not None:
    os.makedirs(args.golden, exist_ok=True)
    rows_c, rows_b = [], []
    for name, m in B_CASES:
        gid = name.split()[0]
        mc, _pc = A.build_messages(_ND(HIST), copy.deepcopy(m))
        mb, _pb = A0.build_messages(_ND(HIST), copy.deepcopy(m))
        rows_c.append({"id": gid, "system": str(mc[0]["content"]),
                       "user": str(mc[-1]["content"])})
        rows_b.append({"id": gid, "system": str(mb[0]["content"]),
                       "user": str(mb[-1]["content"])})
    for fname, rows in (("golden_cand.jsonl", rows_c),
                        ("golden_base.jsonl", rows_b)):
        with open(os.path.join(args.golden, fname), "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print("golden 导出：%s（golden_base.jsonl / golden_cand.jsonl，%d 场景）"
          % (args.golden, len(rows_c)))

# ---------------- 收尾 ----------------
print()
print("%d 项通过，%d 项失败%s" % (
    passed, len(fails), ("，%d 项跳过" % len(B_CASES) if A0 is None else "")))
if fails:
    print("失败项：%s" % fails)


def _cleanup():
    for _m in (A, A0):
        if _m is None:
            continue
        try:
            import logging
            for h in list(logging.getLogger("usage").handlers):
                try:
                    h.close()
                except Exception:
                    pass
                logging.getLogger("usage").removeHandler(h)
        except Exception:
            pass
    shutil.rmtree(_TMP, ignore_errors=True)
    return not os.path.isdir(_TMP)


if not fails and _cleanup():
    print("cleaned: %s" % _TMP)
elif not fails:
    print("CLEANUP_FAIL 临时目录没删掉：%s" % _TMP)
sys.exit(1 if fails else 0)
