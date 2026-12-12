# -*- coding: utf-8 -*-
"""冒烟：Z-49 主人私聊提示词「当前状态」段末尾换行修复。

覆盖：
  1. _self_state_line() 返回值以 "\\n" 结尾：
     - 分支 A（未设固定休息时段 + 主人私聊）
     - 分支 B（已设固定休息时段 + 主人私聊，含 paused=True 拼接）
     - 对照：未设固定休息时段 + 非主人私聊 返回空串 ""
  2. build_messages() 构造主人私聊消息（带紧随其后的天气段注入）：
     - 「## 你的当前状态」段之后不与下一段标题粘连
     - 「## 当前天气」位于行首（(?m)^## 当前天气）
     - 「## 你的当前状态」段正文行的下一行是空行或以 "## " 开头的新段标题
  3. 对照：群聊与非主人私聊消息走 build_messages() 时，未设固定休息时段下
     不包含「## 你的当前状态」，且「## 当前天气」在行首。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录，零联网、不起服务、
不触碰生产数据目录；跑完删临时目录。
用法：python BOT_REPORTS/_smoke_sched_nl.py
"""
import os
import pathlib
import re
import shutil
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / "plugins" / "qq-bot" / "scripts"))

# 目录名要带 iso：脚本自己的 rmtree 常因 usage_log 句柄没关而静默失败，
# 回归跑器（_run_all_smoke.py）只清本轮新建的 qqbot_*iso* 目录。
_ISO_DIR = tempfile.mkdtemp(prefix="qqbot_sched_nl_iso_")
os.environ["QQBOT_DATA_DIR"] = _ISO_DIR

import qq_bot_agent as A  # noqa: E402

_OWNER_ID = "10001"
_OTHER_ID = "20002"
_GROUP_ID = "30003"


class _DummyDaemon:
    def history(self, chat_type, chat_id, limit=20):
        return []


def _run_tests():
    orig_owner = A.owner_qq
    orig_load_cfg = A.C.load_app_config
    orig_rt_snap = A.RT.snapshot
    orig_inject_all = A.PLUGIN_HOST.inject_all
    orig_on_msg_all = A.PLUGIN_HOST.on_message_all

    try:
        A.owner_qq = lambda: _OWNER_ID
        A.PLUGIN_HOST.on_message_all = lambda msg: None

        # --- 用例 1：_self_state_line 两个分支均以 "\n" 结尾 ---
        A.C.load_app_config = lambda: {"sched_pause_enabled": False}
        s_a = A._self_state_line("private", _OWNER_ID)
        assert s_a, "分支 A 不应为空"
        assert s_a.endswith("\n"), f"分支 A 末尾缺换行: {s_a[-30:]!r}"

        s_non_owner = A._self_state_line("private", _OTHER_ID)
        assert s_non_owner == "", f"非主人无作息时应返回空串，实际: {s_non_owner!r}"

        A.C.load_app_config = lambda: {
            "sched_pause_enabled": True,
            "sched_pause_start": "23:00",
            "sched_pause_end": "07:00",
        }
        A.RT.snapshot = lambda: {"paused": True}
        s_b = A._self_state_line("private", _OWNER_ID)
        assert s_b, "分支 B 不应为空"
        assert "暂停回应" in s_b, "分支 B 应包含暂停回应提示"
        assert s_b.endswith("\n"), f"分支 B 末尾缺换行: {s_b[-30:]!r}"
        # 行首必须是 PASS / FAIL：_run_all_smoke.py 只数以这两个词开头的行，数不到就不算绿
        print("PASS 1. _self_state_line 两分支均以 \\n 结尾，非主人无作息返回空串")

        # --- 用例 2：build_messages 主人私聊，当前状态段与天气段不粘连 ---
        A.C.load_app_config = lambda: {"sched_pause_enabled": False}
        A.PLUGIN_HOST.inject_all = (
            lambda chat_type, chat_id, sender_id=None, sender_name=None:
            "## 当前天气（所在地实况，测试桩）\n- 晴 22C\n"
        )
        msg_owner = {
            "chat_type": "private",
            "chat_id": _OWNER_ID,
            "sender_id": _OWNER_ID,
            "sender_name": "主人",
            "text": "在吗",
            "is_at": False,
        }
        res_owner = A.build_messages(_DummyDaemon(), msg_owner)
        msgs_owner = res_owner[0] if isinstance(res_owner, tuple) else res_owner
        sys_prompt = msgs_owner[0]["content"]
        assert "## 你的当前状态" in sys_prompt, "主人私聊应含「## 你的当前状态」"
        assert re.search(r"(?m)^## 当前天气", sys_prompt), (
            "「## 当前天气」不在行首（疑似粘在上一句末尾）"
        )
        lines = sys_prompt.splitlines()
        state_idx = next(i for i, ln in enumerate(lines) if ln.startswith("## 你的当前状态"))
        body_idx = state_idx + 1
        next_ln = lines[body_idx + 1] if body_idx + 1 < len(lines) else ""
        assert next_ln == "" or next_ln.startswith("## "), (
            f"当前状态段正文下一行应为空行或新段标题，实际: {next_ln!r}"
        )
        print("PASS 2. build_messages 主人私聊：当前状态段末尾换行正常，## 当前天气在行首")

        # --- 用例 3：对照 群聊与非主人私聊 ---
        for label, msg in (
            ("非主人私聊", {
                "chat_type": "private",
                "chat_id": _OTHER_ID,
                "sender_id": _OTHER_ID,
                "sender_name": "路人",
                "text": "你好",
                "is_at": False,
            }),
            ("群聊", {
                "chat_type": "group",
                "chat_id": _GROUP_ID,
                "chat_name": "测试群",
                "sender_id": _OTHER_ID,
                "sender_name": "群友",
                "text": "大家好",
                "is_at": True,
            }),
        ):
            res = A.build_messages(_DummyDaemon(), msg)
            msgs = res[0] if isinstance(res, tuple) else res
            sp = msgs[0]["content"]
            assert "## 你的当前状态" not in sp, f"{label}不应含「## 你的当前状态」"
            assert re.search(r"(?m)^## 当前天气", sp), f"{label}「## 当前天气」应在行首"
        print("PASS 3. 对照：群聊与非主人私聊无当前状态段，## 当前天气在行首")

    finally:
        A.owner_qq = orig_owner
        A.C.load_app_config = orig_load_cfg
        A.RT.snapshot = orig_rt_snap
        A.PLUGIN_HOST.inject_all = orig_inject_all
        A.PLUGIN_HOST.on_message_all = orig_on_msg_all


if __name__ == "__main__":
    try:
        _run_tests()
        print("ALL PASS (_smoke_sched_nl)")
    finally:
        shutil.rmtree(_ISO_DIR, ignore_errors=True)
