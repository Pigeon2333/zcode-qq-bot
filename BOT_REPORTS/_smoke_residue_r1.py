# -*- coding: utf-8 -*-
"""已知残留第一批（R1）冒烟：_persona_stack_text 的「当前时间」一行。

R1（2026-12-05 核实）：qq_bot_agent._persona_stack_text 曾写
C.tz_now_info()["line"]——tz_now_info 从未有过 "line" 键（qq_common.tz_now_info
返回 iso / weekday / clock24 / clock12 / hour / period / tz 七键，见
qq_common.py），KeyError 被外层 except Exception 吞掉，人设全栈里的
当前时间一行从搭起来那天起就没出现过（3234dc2 引入即坏）。
修复按站内既有格式（5161/5232 同款）拼一行：日期 星期 12小时制（24小时制）。
本文件钉住：_persona_stack_text() 的输出按既有格式（iso 星期 clock12（clock24））
拼 tz_now_info 的返回值——修复前 FAIL、修复后 PASS。

2026-12-05 修正假红：本文件原本自己读一次 tz_now_info 当期望值、被测函数内部
再读一次拼实际值，两次读数跨过整分（如 16:09→16:10）就不相等（当天 16:09 全套
回归实撞一次，单跑必过）。现按站内既有手法（_smoke_sticker_menu.py FROZEN_TZ
同款）冻结时钟：期望值与实际值都从同一份固定值推出。

用法：python BOT_REPORTS/_smoke_residue_r1.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）：绝不读写生产数据 ~/.zcode-qq-bot
_SMOKE_OWN_DATA_DIR = None
if not os.environ.get("QQBOT_DATA_DIR"):
    _SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_residue_r1_iso_")
    os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_common as C  # noqa: E402
import qq_bot_agent as A  # noqa: E402

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra)[:110] if extra else ""))
    if not cond:
        fails.append(name)


# 冻结时钟（站内既有手法，_smoke_sticker_menu.py FROZEN_TZ 同款）：期望值与
# 被测函数内部读的时间都从同一份固定值推出，不再各自读一次系统时间。
FROZEN_TZ = {"iso": "2026-12-05", "weekday": "周六",
             "clock12": "下午4:09", "clock24": "16:09",
             "tz": "Asia/Shanghai", "hour": 16, "period": "下午"}
C.tz_now_info = lambda: dict(FROZEN_TZ)
_ti = FROZEN_TZ
stack = A._persona_stack_text()
chk("R1 人设全栈带当前时间行（含日期 %s）" % _ti["iso"], _ti["iso"] in stack,
    repr(stack[-90:]))
chk("R1 时间行含星期（%s）" % _ti["weekday"], _ti["weekday"] in stack)
# 一行文本、按站内格式拼（日期 星期 clock12（clock24））
chk("R1 时间行按既有格式拼（%s %s %s（%s））" % (_ti["iso"], _ti["weekday"],
                                                _ti["clock12"], _ti["clock24"]),
    "%s %s %s（%s）" % (_ti["iso"], _ti["weekday"], _ti["clock12"], _ti["clock24"])
    in stack)

print()
if fails:
    print("未通过 %d 项 ✗" % len(fails))
    sys.exit(1)
print("全部通过 ✓")
