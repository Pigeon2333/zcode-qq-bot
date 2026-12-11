# -*- coding: utf-8 -*-
"""冒烟：Z-36 评测工具内置工具安全注册（eval_common / eval_run）与 ctx v1/v2 解析。

覆盖：
  1. 参数签名全覆盖：build_eval_tool_kwargs(A) 覆盖 qq_tools_builtin.register_builtin
     当前全部 *_fn 参数（少一个就红）；执行类 11 参全为安全闸桩，只读/开关类 8 参
     全为 agent 侧真实函数。
  2. 安全闸断言：11 个执行类桩逐个调用，全部立刻抛 AssertionError('评测环境不执行工具')。
  3. 进程内注册对照：
     - 注册前 _owner_tool_specs() 为空；
     - 注册后 _owner_tool_specs() 非空、数量 > 0；
     - 工具循环关着时（tool_loop_enabled=false），注册与否对主人消息构造的提示词
       归一化时间行后逐字节相同；
     - 工具循环开着且是主人时（tool_loop_enabled=true），注册与否提示词不同，
       注册后含「你能用的工具」且清单非空（含具体工具条目）。
  4. eval_run.py 子进程 --dry 端到端（全隔离假主目录与临时 QQBOT_DATA_DIR）：
     - 默认（--tools on）退出码 0，打印「内置工具已登记 N 个（执行类走固定结果桩，
       工具循环 on）」且 N > 0；--tool-loop off 时后半句是「安全闸桩，工具循环 off」；
     - --tools off 退出码 0，打印「内置工具未登记（旧口径）」；
     - --cfg tool_loop_enabled=true 下 on/off 导出的 dump 不同，on 的 system 含
       「你能用的工具」且工具清单非空，off 的清单为空；
     - --cfg tool_loop_enabled=false 下 on/off 导出的 dump 归一化实时行后逐字节相同。
  5. 其它走 load_agent 的评测脚本（eval_judge.py / eval_gate_baseline.py）均接入
     register_eval_builtin_tools。
  6. （E5 / E6）建题脚本的 v1/v2 日志解析与隐私粗筛；golden_compare 的实时行归一化。
  7. Z-50：真跑里带 [TOOL] 行的回复记成 kind=tool、不进 final（sweep_tool_calls /
     classify_reply）；裁判输出的 JSON 解析失败时逐字段取（parse_judge）。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录，零联网、不起服务、
不触碰生产数据目录；跑完删全部临时目录。
用法：python BOT_REPORTS/_smoke_eval_tools.py
"""
import inspect
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

_REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO / "plugins" / "qq-bot" / "scripts"))
sys.path.insert(0, str(_REPO / "eval"))

# 全隔离：临时数据目录 + 临时假主目录（必须在 import 被测模块之前设置）
_ISO_DIR = tempfile.mkdtemp(prefix="qqbot_eval_tools_smoke_")
_FAKE_HOME = tempfile.mkdtemp(prefix="qqbot_eval_tools_home_")
os.environ["QQBOT_DATA_DIR"] = _ISO_DIR

_OWNER_FAKE = "10001"
_GROUP_FAKE = "555001"


def _seed_iso_dir(d):
    p = pathlib.Path(d)
    (p / "personas").mkdir(parents=True, exist_ok=True)
    (p / "styles").mkdir(parents=True, exist_ok=True)
    (p / "app_config.json").write_text(
        json.dumps({"owner_qq": _OWNER_FAKE, "device_ctrl_enabled": True},
                   ensure_ascii=False), encoding="utf-8")
    (p / "reply_config.json").write_text(
        json.dumps({"tool_loop_enabled": False, "tool_doc_lazy": False},
                   ensure_ascii=False), encoding="utf-8")
    (p / "model_chain.json").write_text("{}", encoding="utf-8")
    (p / "group_whitelist.json").write_text(
        json.dumps({"enabled": True, "groups": [_GROUP_FAKE]},
                   ensure_ascii=False), encoding="utf-8")
    (p / "personas" / "collection.json").write_text(
        json.dumps({"_active": "测试人设", "_global": "",
                    "测试人设": "你是测试人设。"}, ensure_ascii=False),
        encoding="utf-8")
    (p / "styles" / "evolved.json").write_text("{}", encoding="utf-8")
    (p / "memory_stream.jsonl").write_text("", encoding="utf-8")


_seed_iso_dir(_ISO_DIR)

import eval_build as EB       # noqa: E402
import eval_build_owner as EBO  # noqa: E402
import eval_common as EC      # noqa: E402
import eval_run as ER         # noqa: E402
import golden_compare as GC   # noqa: E402
import qq_bot_agent as A      # noqa: E402
import qq_tools as T          # noqa: E402
import qq_tools_builtin as TB  # noqa: E402

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:220] if extra and not cond else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)


def _set_reply_cfg(tool_loop, lazy=False):
    p = pathlib.Path(_ISO_DIR) / "reply_config.json"
    p.write_text(json.dumps({
        "tool_loop_enabled": bool(tool_loop),
        "tool_doc_lazy": bool(lazy),
    }, ensure_ascii=False), encoding="utf-8")


def _sample_owner_scen():
    return {
        "id": "t001",
        "source": "ctx",
        "chat_type": "group",
        "chat_id": _GROUP_FAKE,
        "chat_name": "测试群",
        "trigger": "at",
        "msg": {
            "text": "今天天气怎么样",
            "sender_id": _OWNER_FAKE,
            "sender_name": "测试主人",
            "at_me": True,
            "has_reply": False,
            "reply_text": "",
        },
        "history": [
            {"ts": 1764000001, "sender_id": "10002", "sender_name": "群友甲",
             "text": "早上好", "is_bot": False},
            {"ts": 1764000010, "sender_id": EC.BOT_QQ, "sender_name": "智谱娘",
             "text": "早呀", "is_bot": True},
        ],
        "persona_hint": "",
        "expect": {"speak": "yes"},
    }


def _extract_tool_block(sys_text):
    marker = "你能用的工具"
    idx = sys_text.find(marker)
    if idx < 0:
        return ""
    tail = sys_text[idx:]
    end = tail.find("\n## ")
    return tail[:end] if end > 0 else tail[:800]


def _close_agent_logs():
    try:
        for h in list(A._usage_log.handlers):
            h.close()
            A._usage_log.removeHandler(h)
    except Exception:
        pass


def main():
    A.log_usage = lambda *x, **k: None
    A.out = lambda line: None
    A.PLUGIN_HOST.on_message_all = lambda msg: None
    A.PLUGIN_HOST.daemon = ER._NullDaemon()
    A.PLUGIN_HOST.log = lambda line: None
    # 只同进程加载（与评测工具一致）：否则 D4 之后内置插件进沙箱拨、拉起真宿主，
    # 它握着隔离目录里的日志文件，收尾就删不掉目录
    A.PLUGIN_HOST.process_only = True
    if hasattr(A, "PROMPT_V2_FORCE"):
        A.PROMPT_V2_FORCE = True

    # ---- 1. 签名覆盖与安全闸桩 ----
    sig_names = [
        p.name for p in inspect.signature(TB.register_builtin).parameters.values()
        if p.name.endswith("_fn")
    ]
    kw = EC.build_eval_tool_kwargs(A, TB.register_builtin)
    missing = [n for n in sig_names if n not in kw]
    chk("E1a build_eval_tool_kwargs 覆盖 register_builtin 全部 *_fn 参数",
        not missing and len(kw) == len(sig_names),
        "missing=%s kw=%d sig=%d" % (missing, len(kw), len(sig_names)))

    chk("E1b 只读/开关类 8 参全部绑定 agent 侧真实函数",
        all(kw.get(k) is getattr(A, attr)
            for k, attr in EC.EVAL_READONLY_TOOL_ATTRS.items()),
        [(k, kw.get(k), getattr(A, attr, None))
         for k, attr in EC.EVAL_READONLY_TOOL_ATTRS.items()
         if kw.get(k) is not getattr(A, attr)])

    guard_bad = []
    for pname in EC.EVAL_GUARD_TOOL_PARAMS:
        fn = kw.get(pname)
        if not callable(fn):
            guard_bad.append((pname, "not callable"))
            continue
        try:
            fn("arg1", "arg2")
            guard_bad.append((pname, "did not raise"))
        except AssertionError as e:
            if str(e) != "评测环境不执行工具":
                guard_bad.append((pname, "msg=%r" % str(e)))
        except Exception as e:
            guard_bad.append((pname, "wrong exc=%r" % e))
    chk("E1c 全部 11 个执行类参数均为桩且调用立刻抛 AssertionError('评测环境不执行工具')",
        len(EC.EVAL_GUARD_TOOL_PARAMS) == 11 and not guard_bad,
        guard_bad)

    # ---- 2. 进程内：注册前 vs 注册后、工具循环关 vs 开 ----
    chk("E2a 未注册时 _owner_tool_specs() 为空",
        len(A._owner_tool_specs()) == 0,
        [s.get("name") for s in A._owner_tool_specs()])

    scen = _sample_owner_scen()
    msg = ER.build_msg(scen)

    _set_reply_cfg(tool_loop=False)
    m_off_before, _ = A.build_messages(ER._NullDaemon(scen), msg, ctx_k=32)

    _set_reply_cfg(tool_loop=True)
    m_on_before, _ = A.build_messages(ER._NullDaemon(scen), msg, ctx_k=32)

    n_reg = EC.register_eval_builtin_tools(A)
    specs_after = A._owner_tool_specs()
    chk("E2b 注册后登记总数与 _owner_tool_specs() 均非空（> 0）",
        n_reg > 0 and len(specs_after) > 0,
        "n_reg=%d owner_specs=%d" % (n_reg, len(specs_after)))

    _set_reply_cfg(tool_loop=False)
    m_off_after, _ = A.build_messages(ER._NullDaemon(scen), msg, ctx_k=32)
    chk("E2c 工具循环关着时：注册前后提示词逐字节相同（归一化实时行）",
        GC.norm(m_off_before[0]["content"]) == GC.norm(m_off_after[0]["content"])
        and GC.norm(m_off_before[1]["content"]) == GC.norm(m_off_after[1]["content"]),
        "sys_len %d vs %d" % (len(m_off_before[0]["content"]),
                              len(m_off_after[0]["content"])))

    _set_reply_cfg(tool_loop=True)
    m_on_after, _ = A.build_messages(ER._NullDaemon(scen), msg, ctx_k=32)
    sys_before = m_on_before[0]["content"]
    sys_after = m_on_after[0]["content"]
    blk_after = _extract_tool_block(sys_after)
    chk("E2d 工具循环开着且是主人时：注册前后提示词不同",
        GC.norm(sys_before) != GC.norm(sys_after),
        "len %d vs %d" % (len(sys_before), len(sys_after)))
    chk("E2e 注册后系统提示词含「你能用的工具」且清单非空（含真实工具条目）",
        ("你能用的工具" in sys_after)
        and ("web_search" in blk_after)
        and ("chat_search" in blk_after)
        and (len(sys_after) > len(sys_before)),
        "block_len=%d" % len(blk_after))

    # ---- 3. 子进程端到端：eval_run.py --dry --tools on / off ----
    fake_eval = pathlib.Path(_FAKE_HOME) / ".zcode-qq-bot" / "eval"
    fake_eval.mkdir(parents=True, exist_ok=True)
    (fake_eval / "set_smoke_owner.jsonl").write_text(
        json.dumps(scen, ensure_ascii=False) + "\n", encoding="utf-8")

    def _run_dry(extra_args):
        env = dict(os.environ)
        env["USERPROFILE"] = _FAKE_HOME
        env["HOME"] = _FAKE_HOME
        env["QQBOT_DATA_DIR"] = _ISO_DIR
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        cmd = [
            sys.executable, str(_REPO / "eval" / "eval_run.py"),
            "--src", str(_REPO / "plugins" / "qq-bot" / "scripts"),
            "--mode", "json", "--set", "set_smoke_owner.jsonl",
            "--tag", "smoke_et", "--dry",
        ] + list(extra_args)
        r = subprocess.run(cmd, cwd=str(_REPO), capture_output=True,
                           timeout=120, env=env)
        out = r.stdout.decode("utf-8", "replace") + r.stderr.decode("utf-8", "replace")
        return r.returncode, out

    rc_on, out_on = _run_dry(["--cfg", "tool_loop_enabled=true",
                              "--dump", "d_loop_on.jsonl"])
    rc_off, out_off = _run_dry(["--tools", "off",
                                "--cfg", "tool_loop_enabled=true",
                                "--dump", "d_loop_off.jsonl"])
    rc_ctl_on, _ = _run_dry(["--cfg", "tool_loop_enabled=false",
                             "--dump", "d_ctl_on.jsonl"])
    rc_ctl_off, _ = _run_dry(["--tools", "off",
                              "--cfg", "tool_loop_enabled=false",
                              "--dump", "d_ctl_off.jsonl"])

    # 2026-12-10（Z-50 ③）：默认 --tool-loop on 之后执行类走固定结果桩，登记行的
    # 后半句跟着变；旧的安全闸口径要带 --tool-loop off 才出现（E3c）
    chk("E3a eval_run --dry 默认（--tools on）退出码 0 且打印已登记行",
        rc_on == 0 and ("内置工具已登记 " in out_on)
        and ("（执行类走固定结果桩，工具循环 on）" in out_on),
        "rc=%s out=%s" % (rc_on, out_on[-240:]))
    rc_g, out_g = _run_dry(["--tool-loop", "off"])
    chk("E3c eval_run --dry --tool-loop off 打印安全闸口径的登记行",
        rc_g == 0 and ("（安全闸桩，工具循环 off）" in out_g),
        "rc=%s out=%s" % (rc_g, out_g[-240:]))
    chk("E3b eval_run --dry --tools off 退出码 0 且打印未登记行",
        rc_off == 0 and ("内置工具未登记（旧口径）" in out_off),
        "rc=%s out=%s" % (rc_off, out_off[-240:]))

    d_loop_on = EC.load_jsonl(fake_eval / "d_loop_on.jsonl")[0]
    d_loop_off = EC.load_jsonl(fake_eval / "d_loop_off.jsonl")[0]
    d_ctl_on = EC.load_jsonl(fake_eval / "d_ctl_on.jsonl")[0]
    d_ctl_off = EC.load_jsonl(fake_eval / "d_ctl_off.jsonl")[0]

    chk("E3c 子进程对照：tool_loop=false 时 --tools on 与 off 导出提示词逐字节相同",
        rc_ctl_on == 0 and rc_ctl_off == 0
        and GC.norm(d_ctl_on["system"]) == GC.norm(d_ctl_off["system"])
        and GC.norm(d_ctl_on["user"]) == GC.norm(d_ctl_off["user"]),
        "sys_len %d vs %d" % (len(d_ctl_on["system"]), len(d_ctl_off["system"])))

    chk("E3d 子进程：tool_loop=true 时 --tools on 与 off 导出不同，on 含工具清单",
        GC.norm(d_loop_on["system"]) != GC.norm(d_loop_off["system"])
        and "你能用的工具" in d_loop_on["system"]
        and "web_search" in _extract_tool_block(d_loop_on["system"])
        and "web_search" not in _extract_tool_block(d_loop_off["system"]),
        "on=%d off=%d" % (len(d_loop_on["system"]), len(d_loop_off["system"])))

    # ---- 4. 其它走 load_agent 的脚本也接入统一辅助函数 ----
    for fname in ("eval_run.py", "eval_judge.py", "eval_gate_baseline.py"):
        src = (_REPO / "eval" / fname).read_text(encoding="utf-8")
        chk("E4 %s 调用 register_eval_builtin_tools 并支持 --tools" % fname,
            "register_eval_builtin_tools(" in src and "--tools" in src)

    # ---- 5. eval_build.parse_record 的 v1 与 v2 解析用例（全合成） ----
    v1_rec = {
        "ts": 1764003600,
        "chat": "group/" + _GROUP_FAKE,
        "persona": "测试人设",
        "sender": "测试主人",
        "roles": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": (
                "【当前场景：群聊（群号 555001，群内所有人可见你发的消息）| 最近对话】\n"
                "- [10:55] 群友甲(QQ:10002): 早上好呀\n"
                "- [10:56] 你(QQ:%s): 早呀大家\n"
                "- [10:57] 群友乙(QQ:10003): 今天吃啥\n"
                "- [10:58] 群友甲(QQ:10002): 想吃拉面\n"
                "- [10:59] 测试主人(QQ:%s): 我也想吃\n"
                "（说明）\n\n"
                "【现在】测试主人(QQ:%s) @你说：帮我推荐个午饭\n"
                "【被引用的原文】不该进正文"
            ) % (EC.BOT_QQ, _OWNER_FAKE, _OWNER_FAKE)},
        ],
    }
    p_v1 = EB.parse_record(v1_rec, owner_qq=_OWNER_FAKE)
    chk("E5a v1 群聊 @ 记录解析结果不变（字段、历史、剥离引用原文）",
        p_v1 is not None
        and p_v1["chat_type"] == "group"
        and p_v1["chat_id"] == _GROUP_FAKE
        and p_v1["chat_name"] == _GROUP_FAKE
        and p_v1["trigger"] == "at"
        and p_v1["msg"]["sender_id"] == _OWNER_FAKE
        and p_v1["msg"]["sender_name"] == "测试主人"
        and p_v1["msg"]["at_me"] is True
        and p_v1["msg"]["text"] == "帮我推荐个午饭"
        and len(p_v1["history"]) == 5
        and p_v1["history"][1]["is_bot"] is True
        and EB.usable(p_v1) is True,
        repr(p_v1)[:220])

    v2_group_rec = {
        "ts": 1764600000,
        "chat": "group/" + _GROUP_FAKE,
        "persona": "测试人设",
        "sender": "测试主人",
        "roles": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": (
                "【当前场景：群聊（示例讨论群，群内所有人可见你发的消息）】\n"
                "【最近对话】（旧→新）\n"
                "- 5分钟前 群友甲：大家下午好\n"
                "- 4分钟前 你：下午好呀\n"
                "- 3分钟前 群友乙：今天天气不错\n"
                "- 2分钟前 测试主人（主人）：刚忙完手头的事\n"
                "- 刚刚 群友甲：要不要去喝咖啡\n"
                "（说话人QQ：测试主人=%s，群友甲=10002，群友乙=10003）\n"
                "（每行开头是这句话距现在多久）\n\n"
                "【现在】测试主人（主人） @你说：晚上有什么安排吗"
            ) % _OWNER_FAKE},
        ],
    }
    p_v2g = EB.parse_record(v2_group_rec, owner_qq=_OWNER_FAKE)
    chk("E5b v2 群聊 @ 主人记录解析出正确字段（含群名、说话人QQ对照、相对时间）",
        p_v2g is not None
        and p_v2g["chat_type"] == "group"
        and p_v2g["chat_id"] == _GROUP_FAKE
        and p_v2g["chat_name"] == "示例讨论群"
        and p_v2g["trigger"] == "at"
        and p_v2g["msg"]["sender_id"] == _OWNER_FAKE
        and p_v2g["msg"]["sender_name"] == "测试主人"
        and p_v2g["msg"]["at_me"] is True
        and p_v2g["msg"]["text"] == "晚上有什么安排吗"
        and len(p_v2g["history"]) == 5
        and p_v2g["history"][1]["is_bot"] is True
        and p_v2g["history"][3]["sender_id"] == _OWNER_FAKE
        and p_v2g["history"][3]["sender_name"] == "测试主人"
        and p_v2g["history"][4]["ts"] == 1764600000 - 30
        and EB.usable(p_v2g) is True,
        repr(p_v2g)[:220])

    v2_priv_rec = {
        "ts": 1764600600,
        "chat": "private/" + _OWNER_FAKE,
        "persona": "测试人设",
        "sender": "测试主人",
        "roles": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": (
                "【当前场景：私聊（一对一对话，仅对方可见）】\n"
                "【最近对话】（旧→新）\n"
                "- 10分钟前 测试主人：在吗\n"
                "- 9分钟前 你：在的呀\n"
                "- 8分钟前 测试主人：刚下班\n"
                "- 5分钟前 你：辛苦啦\n"
                "- 1分钟前 测试主人：今晚想早点休息\n"
                "（说话人QQ：测试主人=%s）\n"
                "（每行开头是这句话距现在多久）\n\n"
                "【你在这些群（群名(群号)）：示例讨论群(555001)】\n\n"
                "【现在】测试主人对你说：晚安啦"
            ) % _OWNER_FAKE},
        ],
    }
    p_v2p = EB.parse_record(v2_priv_rec, owner_qq=_OWNER_FAKE)
    chk("E5c v2 私聊记录解析出正确字段（chat_type=private、trigger=at）",
        p_v2p is not None
        and p_v2p["chat_type"] == "private"
        and p_v2p["chat_id"] == _OWNER_FAKE
        and p_v2p["trigger"] == "at"
        and p_v2p["msg"]["sender_id"] == _OWNER_FAKE
        and p_v2p["msg"]["sender_name"] == "测试主人"
        and p_v2p["msg"]["text"] == "晚安啦"
        and len(p_v2p["history"]) == 5
        and EB.usable(p_v2p) is True,
        repr(p_v2p)[:220])

    # 隐私粗筛基本校验（纯合成数据，动态拼号避免出现长数字字面量）
    _fake_phone = "138" + "0" * 8
    chk("E5d eval_build_owner.pii_hits 准确识别 URL / 邮箱 / 手机号，放行普通聊天",
        ("url" in EBO.pii_hits({"msg": {"text": "看 https://example.org/a"}, "history": []}))
        and ("email" in EBO.pii_hits({"msg": {"text": "a@example.org"}, "history": []}))
        and ("phone" in EBO.pii_hits({"msg": {"text": ""}, "history": [{"text": "联系 " + _fake_phone}]}))
        and (not EBO.pii_hits(p_v2g)))

    # golden_compare.norm：天气行随环境变，跨时段比对要归一化（2026-12-02 主会话
    # 中午重比上午的导出，87 个场景全红、全是这一行）
    _w_a = u"## 当前天气（所在地实况，可自然引用，不必每次都提）\n- 大部晴 5°C，风 6km/h\n\n## 全局通用设定\n# 标题"
    _w_b = u"## 当前天气（所在地实况，可自然引用，不必每次都提）\n- 局部多云 7°C，风 5km/h\n\n## 全局通用设定\n# 标题"
    chk("E6a golden_compare.norm 归一化天气行：只差天气的两段提示词比对为相同",
        GC.norm(_w_a) == GC.norm(_w_b), (GC.norm(_w_a)[:60], GC.norm(_w_b)[:60]))
    _w_c = u"## 当前天气（所在地实况，可自然引用，不必每次都提）\n- 大部晴 5°C，风 6km/h\n\n## 全局通用设定\n# 另一个标题"
    chk("E6b 对照：天气之外的差异仍能比出来",
        GC.norm(_w_a) != GC.norm(_w_c), "")
    chk("E6c 归一化只动天气那一行：标题行与其余内容原样保留",
        u"## 当前天气（所在地实况，可自然引用，不必每次都提）\n" in GC.norm(_w_a)
        and GC.norm(_w_a).endswith(u"\n\n## 全局通用设定\n# 标题")
        and u"5°C" not in GC.norm(_w_a), GC.norm(_w_a))
    # 主人私聊的提示词里作息说明末尾缺换行，「## 当前天气」粘在句子后面（线上现状）——也要归一化
    _w_d = u"被问作息时按人设自然说，不要编造具体时段## 当前天气（所在地实况，可自然引用，不必每次都提）\n- 大部晴 5°C，风 6km/h\n\n\n\n## 全局通用设定"
    _w_e = u"被问作息时按人设自然说，不要编造具体时段## 当前天气（所在地实况，可自然引用，不必每次都提）\n- 局部多云 7°C，风 5km/h\n\n\n\n## 全局通用设定"
    chk("E6d 标题不在行首（粘在上一句后面）时同样归一化",
        GC.norm(_w_d) == GC.norm(_w_e), (GC.norm(_w_d)[-70:], GC.norm(_w_e)[-70:]))

    # ---- 7. Z-50：评测真跑不进工具循环衔接点，带 [TOOL] 行的回复要单独归类；裁判输出容错 ----
    # （2026-12-02 Z-36：6 条回复的 final 末尾留着「pc_list {}」半截被裁判判出戏；
    #   原始回复是规范的 [TOOL] 行，线上会先进循环执行，评测里那句最终回复线上不存在）
    import eval_judge as EJ

    class _AStub(object):
        qq_tools = T          # 真实的 qq_tools（parse_calls 是纯函数）

    _c, _r, _e = ER.sweep_tool_calls(_AStub(), u"等我一下\n[TOOL] pc_list {}")
    chk("E7a sweep_tool_calls：行首 [TOOL] 行被收走，只记工具名与解析错误、不记参数",
        _c == [{"tool": "pc_list", "error": None}] and _r == u"等我一下" and _e is None, (_c, _r, _e))
    _c, _r, _e = ER.sweep_tool_calls(_AStub(), u"没有工具行\n我说 [TOOL] 不是调用")
    chk("E7b sweep_tool_calls：不带行首 [TOOL] 的回复原样返回、没有调用",
        _c == [] and _r == u"没有工具行\n我说 [TOOL] 不是调用" and _e is None, (_c, _r, _e))
    _c, _r, _e = ER.sweep_tool_calls(_AStub(), u"打开\n[TOOL] pc_open {不是json}")
    chk("E7c sweep_tool_calls：参数不是合法 JSON 时仍算调用、error 非空（线上也是记下来不执行）",
        len(_c) == 1 and _c[0]["tool"] == "pc_open" and bool(_c[0]["error"]) and _r == u"打开", (_c, _r))
    _c, _r, _e = ER.sweep_tool_calls(object(), u"随便")
    chk("E7d sweep_tool_calls：被测对象没有 qq_tools 时不抛、返回原文与错误说明",
        _c == [] and _r == u"随便" and bool(_e), (_c, _r, _e))
    _c, _r, _e = ER.sweep_tool_calls(_AStub(), u'[TOOL] chat_search {"query": "开会"}')
    chk("E7e sweep_tool_calls：带参数的调用不把参数值带进结果",
        _c == [{"tool": "chat_search", "error": None}] and u"开会" not in json.dumps(_c, ensure_ascii=False), _c)

    _cr = ER.classify_reply(A, u"等我一下\n[TOOL] pc_list {}")
    chk("E7f classify_reply：带 [TOOL] 行的回复记成 kind=tool、final=None、不带 bubbles",
        _cr.get("kind") == "tool" and _cr.get("final") is None and _cr.get("react") is False
        and _cr.get("tool_calls") == [{"tool": "pc_list", "error": None}]
        and _cr.get("say_before_tool") == u"等我一下" and "bubbles" not in _cr, _cr)
    # _generate_reply_v2 交给衔接点的 reply 永远是旧协议文本（结构化输出在它内部
    # 经 _json_to_legacy 转过），所以 classify_reply 拿到的也是旧协议的写法
    _cr = ER.classify_reply(A, u"今天晴[[SPLIT]]出门带伞")
    chk("E7g classify_reply：不带 [TOOL] 的正常回复仍是 reply、文字清洗后保留、bubbles 是条数",
        _cr.get("kind") == "reply" and _cr.get("final") == u"今天晴\n出门带伞"
        and _cr.get("bubbles") == 2 and _cr.get("react") is False, _cr)
    _cr = ER.classify_reply(A, u"[WAIT]")
    chk("E7h classify_reply：[WAIT] 的回复仍是 wait、final=None",
        _cr.get("kind") == "wait" and _cr.get("final") is None, _cr)
    _cr = ER.classify_reply(A, u"等我一下\n[TOOL] chat_search {\"query\": \"开会\"}")
    chk("E7h2 classify_reply：带参数的调用同样记成 tool、参数值不进结果行",
        _cr.get("kind") == "tool" and _cr.get("final") is None
        and _cr.get("tool_calls") == [{"tool": "chat_search", "error": None}]
        and u"开会" not in json.dumps(_cr, ensure_ascii=False), _cr)

    _j = EJ.parse_judge(u'{"like_human": "甲", "fits": "乙", "reason": "甲短一点"}')
    chk("E7i parse_judge：规范 JSON 三个字段都取到",
        _j == {"like_human": u"甲", "fits": u"乙", "reason": u"甲短一点"}, _j)
    # 照 2026-12-02 裁判结果里的实例：理由里没转义的英文双引号让 json.loads 失败，胜负字段完好
    _j = EJ.parse_judge(u'{"like_human": "乙", "fits": "乙", "reason": "甲顺着"行啊"直接接前面的话头，短句自然；乙反问啰嗦"}')
    chk("E7j parse_judge：理由里有没转义的英文双引号时逐字段取回、胜负不丢",
        bool(_j) and _j.get("like_human") == u"乙" and _j.get("fits") == u"乙"
        and u'甲顺着"行啊"直接接前面的话头，短句自然；乙反问啰嗦' == _j.get("reason"), _j)
    _j = EJ.parse_judge(u'```json\n{"like_human": "甲", "fits": "甲", "reason": "都行"}\n```')
    chk("E7k parse_judge：外面包着代码块围栏也取得到",
        bool(_j) and _j.get("like_human") == u"甲" and _j.get("reason") == u"都行", _j)
    _j = EJ.parse_judge(u"两个都不像真人说的话。")
    chk("E7l parse_judge：一个字段都没有时返回 None（调用方照旧记出错）", _j is None, _j)
    _j = EJ.parse_judge(u'{"like_human": "乙"}')
    chk("E7m parse_judge：只取得到胜负字段时返回字典（另两个为空）、不是 None",
        isinstance(_j, dict) and _j.get("like_human") == u"乙"
        and not _j.get("fits") and not _j.get("reason"), _j)


if __name__ == "__main__":
    try:
        main()
    finally:
        _close_agent_logs()
        shutil.rmtree(_ISO_DIR, ignore_errors=True)
        shutil.rmtree(_FAKE_HOME, ignore_errors=True)
        chk("清理：临时隔离目录与假主目录已删除",
            not pathlib.Path(_ISO_DIR).exists()
            and not pathlib.Path(_FAKE_HOME).exists())
    print("合计：%d 项通过，%d 项失败" % (n_pass, len(fails)))
    sys.exit(1 if fails else 0)
