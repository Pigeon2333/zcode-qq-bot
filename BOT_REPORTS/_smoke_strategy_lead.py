# -*- coding: utf-8 -*-
"""冒烟：句首「行动策略」句剥离收窄（2026-12-11，出站旧规则按评测复核）。

背景：qq_bot_agent.parse_reply 与 qq_daemon._strip_control_marks 各有一份
_STRATEGY_LEAD_RE，以前关键词里有「戳我」。824 条评测回复里这条规则命中 4 次，
全是误伤——正常的戳一戳回复（「咦，怎么光戳我？」）首句被整句吞掉，占戳一戳
回复的 4/31；真泄漏 0 次，线上出站同一道网 637 次回复也是 0 次。这次只去掉
「戳我」一个关键词，其余 15 个不动；原始泄漏「被戳就回应，短句娇嗔。」照旧剥。
另加一行只记条数的日志（AGENT_STRATEGY_LEAD_STRIP），这道网以前是静默的。

用例组：S1 两份规则逐字相同；S2 原始泄漏仍剥（agent / daemon）；S3 四条真实
误伤句原样发出（agent / daemon，daemon 不记 SEND_MARK_STRIP）；S4 agent 剥了
记日志、日志不带内容、没剥不记；S5 两句连写；S6 其它关键词照旧（与
_smoke_daemonfix 2-6a1 同句）。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录；零联网、零模型
调用。跑完删临时目录。
用法：python BOT_REPORTS/_smoke_strategy_lead.py
      QQBOT_SMOKE_SCRIPTS 可指到另一份源码（对改动前的快照跑 RED）。
"""
import os
import shutil
import sys
import tempfile

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = (os.environ.get("QQBOT_SMOKE_SCRIPTS")
               or os.path.join(_REPO, "plugins", "qq-bot", "scripts"))
if not os.path.isdir(SCRIPTS_DIR):
    print("FAIL 环境 被测脚本目录不存在：%r" % SCRIPTS_DIR)
    sys.exit(2)
sys.path.insert(0, os.path.join(_REPO, "plugins", "qq-bot", "scripts"))
sys.path.insert(0, SCRIPTS_DIR)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_strategylead_iso_")
os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_daemon as D  # noqa: E402
import qq_bot_agent as A  # noqa: E402

print("INFO 被测脚本目录 %s" % os.path.abspath(SCRIPTS_DIR))
fails = []


def chk(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)
        if detail != "":
            print("     实际：%r" % (detail,))


def agent_text(src):
    """过真实 parse_reply，返回会发出去的文字（各段用换行接回）。"""
    texts = A.parse_reply(src)[0]
    return None if texts is None else "\n".join(texts)


DLOGS = []
_orig_out_d = D.out
D.out = lambda line: DLOGS.append(str(line))
ALOGS = []
_orig_out_a = A.out
A.out = lambda line: ALOGS.append(str(line))

LEAK = "被戳就回应，短句娇嗔。yinkui戳我。"
# 评测里被误伤的四条（首句＋后文；原始输出的首句一字不改）
FP = [
    ("a", "又戳我，无事献殷勤？说吧什么事"),
    ("b", "哎呀，一大早就戳我，想我了呀？\n起来啦"),
    ("c", "咦，怎么光戳我？\n想我啦"),
    ("d", "宝宝就别再戳我啦，我认错还不行嘛。\n下次一定记住"),
]

# ---- S1 两份规则逐字相同 ----
chk("S1 agent 与 daemon 两份规则逐字相同",
    A._STRATEGY_LEAD_RE.pattern == D.Daemon._STRATEGY_LEAD_RE.pattern,
    (A._STRATEGY_LEAD_RE.pattern, D.Daemon._STRATEGY_LEAD_RE.pattern))
chk("S1b 关键词里已没有「戳我」",
    "戳我" not in A._STRATEGY_LEAD_RE.pattern)

# ---- S2 原始泄漏仍剥 ----
_got = agent_text(LEAK)
chk("S2a agent 剥掉原始泄漏的首句", _got == "yinkui戳我。", _got)
DLOGS.clear()
_got = D.Daemon._strip_control_marks(LEAK)     # 出站末尾会去掉句末标点
_chk = (_got == "yinkui戳我"
        and len([x for x in DLOGS if x.startswith("SEND_MARK_STRIP rule=STRATEGY_LEAD")]) == 1)
chk("S2b daemon 剥掉原始泄漏的首句、记一行 rule=STRATEGY_LEAD", _chk, (_got, DLOGS))

# ---- S3 四条真实误伤句原样发出 ----
for _k, _src in FP:
    _got = agent_text(_src)
    chk("S3%s agent 不再吞首句（%s）" % (_k, _k), _got == _src, _got)
for _k, _src in FP:
    DLOGS.clear()
    _got = D.Daemon._strip_control_marks(_src)
    _chk = (_got == _src
            and not [x for x in DLOGS if x.startswith("SEND_MARK_STRIP")])
    chk("S3%s daemon 不剥、不记日志（%s）" % (_k.upper(), _k), _chk, (_got, DLOGS))

# ---- S4 agent 剥了记日志、日志不带内容、没剥不记 ----
ALOGS.clear()
agent_text(LEAK)
_sl = [x for x in ALOGS if x.startswith("AGENT_STRATEGY_LEAD_STRIP")]
chk("S4a 剥了记一行 AGENT_STRATEGY_LEAD_STRIP n=1", _sl == ["AGENT_STRATEGY_LEAD_STRIP n=1"],
    ALOGS)
chk("S4b 日志行里没有被剥的那句",
    not [x for x in ALOGS if "娇嗔" in x or "被戳" in x], ALOGS)
ALOGS.clear()
agent_text(FP[0][1])
agent_text("今天天气不错，一起去吃饭")
chk("S4c 没剥不记", not [x for x in ALOGS if x.startswith("AGENT_STRATEGY_LEAD_STRIP")],
    ALOGS)

# ---- S5 两句连写 ----
_two = "被戳就回应，短句娇嗔。直接回他一句就好。真话来了"
ALOGS.clear()
_got = agent_text(_two)
chk("S5a agent 连剥两句", _got == "真话来了", _got)
ALOGS_after = [x for x in ALOGS if x.startswith("AGENT_STRATEGY_LEAD_STRIP")]
chk("S5b 日志 n=2", ALOGS_after == ["AGENT_STRATEGY_LEAD_STRIP n=2"], ALOGS_after)
chk("S5c daemon 连剥两句", D.Daemon._strip_control_marks(_two) == "真话来了",
    D.Daemon._strip_control_marks(_two))

# ---- S6 其它关键词照旧 ----
_chk_src = "我回复他了。他说没问题"
_got = agent_text(_chk_src)
chk("S6a agent「回复他」仍剥", _got == "他说没问题", _got)
chk("S6b daemon「回复他」仍剥",
    D.Daemon._strip_control_marks(_chk_src) == "他说没问题",
    D.Daemon._strip_control_marks(_chk_src))
_plain = "戳我干嘛？"
_ga = agent_text(_plain)
_gd = D.Daemon._strip_control_marks(_plain)
chk("S6c 只有一句「戳我干嘛？」本来就不剥（对照）", _ga == _plain and _gd == _plain,
    (_ga, _gd))

D.out = _orig_out_d
A.out = _orig_out_a
print()
print("失败 %d 项: %s" % (len(fails), fails) if fails else "全部通过 ✓")
for _h in list(A._usage_log.handlers):
    try:
        _h.close()
    except Exception:
        pass
    A._usage_log.removeHandler(_h)
shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)
if os.path.isdir(_SMOKE_OWN_DATA_DIR):
    print("注意：隔离目录没能删净 %s" % _SMOKE_OWN_DATA_DIR)
else:
    print("隔离目录已删净：%s" % _SMOKE_OWN_DATA_DIR)
sys.exit(1 if fails else 0)
