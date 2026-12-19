# -*- coding: utf-8 -*-
"""冒烟：模型调用健康度、可操作报错、看门狗「调不到模型」提醒、当前条目 current_entry。

对应 2026-11-29 施工单 A–E 的验收项：
  1 api_host_check 三种结果（公网 / 解析到非公网 / 解析失败）；safe_api_host
    对外布尔口径与旧实现逐例等价（含 localhost/.local 短路）。
  2 glm_chat 主机校验新报错：解析到非公网时带域名+解析结果+TUN/fake-ip 处置
    提示，异常对象带 resolved_ip；解析失败带域名+系统错误+查 DNS 提示。
  3 _model_fail_category 逐类判定与优先级（dns 先于 api_host_blocked、链级
    终结语最先）。
  4 call_glm_with_fallback 记账：连败 3 次才 ok=False；一次成功即恢复（含
    resolved_ts）；glm_chat 的 RuntimeError 穿出行为不变但记一次账
    （api_host_blocked 带 resolved_ip）；预算耗尽=budget；全冷却=
    model_chain_cooling；HTTP 状态归类（429/5xx/401）；空正文=other。
  5 /admin/status 真起临时端口：health 字段在、不含任何密钥；不带令牌 401。
  6 看门狗：health.ok=false 且满 180 秒 → 私聊主人一次；同一次故障（按
    first_fail_ts）不重复；恢复后清除并补一声「已恢复」；全程零次
    _wd_recover、组件 strikes 不被模型健康步触碰；model_fail_alert 已收敛成
    固定行为（配置里写 false 也照常告警）；看门狗总开关关着整步不跑。
  7 current_entry：同名模型两条，只有实际用到的那条标「当前」；current_model
    仍可读；老数据（无 current_entry）退回按名字判（页面表达式原样求值）。
  8 首页红卡：health.ok=false 渲染出告警（node 沙箱真跑 vStatus）；ok=true
    或无 health 字段时不渲染、与基准版（BASE，若在）逐字节一致。
  9 model_fail_alert 收敛终态（0.5.25 固定开）：DEFAULT_CONFIG 不再登记；
    UI 保存白名单不再收（POST 带该键 200、不落盘、不报错）；残留旧键的配置
    照常加载；设置页为固定说明（无控件）；告警照常（6h 钉）。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录；glm_chat / DNS
解析 / proxy_get / 通知与恢复函数全部打桩，零联网；绝不向真实 QQ 发消息；
模型名与 Key 全是假名字，不预置任何厂商模型；密钥值不进断言输出。跑完删临时目录。
用法：python BOT_REPORTS/_smoke_modelhealth.py
"""
import contextlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块之前生效）
_SMOKE_OWN_DATA_DIR = None
if not os.environ.get("QQBOT_DATA_DIR"):
    _SMOKE_OWN_DATA_DIR = tempfile.mkdtemp(prefix="qqbot_mh_iso_")
    os.environ["QQBOT_DATA_DIR"] = _SMOKE_OWN_DATA_DIR

import qq_common as C          # noqa: E402
import qq_bot_agent as A       # noqa: E402
import qq_admin_ui as U        # noqa: E402
import _ui_page                # noqa: E402  WP-36：取「单文件形态」源码用

ROOT = os.getcwd()
SCRIPTS = os.path.join(ROOT, "plugins", "qq-bot", "scripts")
BASE_SCRIPTS = r"D:\ZCode\qqbot-eval-base\plugins\qq-bot\scripts"

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:200] if extra else ""))
    if not cond:
        fails.append(name)


@contextlib.contextmanager
def patched(obj, **names):
    old = {k: getattr(obj, k) for k in names}
    for k, v in names.items():
        setattr(obj, k, v)
    try:
        yield old
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


def write_json(path, obj, t=None):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    if t is not None:  # load_json_const 按 mtime+size 缓存，显式拨时间保证失效
        os.utime(path, (t, t))


def ui_call(method, path, bodyq=None):
    """进程内直调 UiHandler（照 _smoke_pause_backlog 的写法），不起服务。"""
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    raw = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    h.headers = {"Content-Length": str(len(raw))}
    h.rfile = io.BytesIO(raw)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


# 假 Key（只在内存/临时目录，不打印值本身）
FAKE_MAIN_KEY = "sk-fake-main-000000000000000000"
FAKE_DUP_KEY = "sk-fake-dup-0000000000000000000"

DATA = A.DATA_DIR
CHAIN_PATH = A.MODEL_CHAIN_PATH
KEYS_PATH = A.API_KEYS_PATH


# ---------------------------------------------------------------- 1 主机校验
def t_host_check():
    table = {"pub.example": "1.2.3.4", "priv.example": "192.168.1.5",
             "loop.example": "127.0.0.1", "fake.example": "198.18.0.9",
             "link.example": "169.254.1.2"}
    real_resolve = socket.gethostbyname

    def fake_resolve(h):
        if h in table:
            return table[h]
        raise OSError(11001, "getaddrinfo failed")

    def old_safe_api_host(host):
        # 施工单要求：对外布尔行为与旧实现逐字等价（旧实现照抄自改动前源码）
        import ipaddress
        h = str(host or "").strip().rstrip(".")
        if not h or h.lower() in ("localhost",) or h.endswith(".local"):
            return False
        try:
            addr = ipaddress.ip_address(socket.gethostbyname(h))
            return not (addr.is_private or addr.is_loopback or addr.is_reserved
                        or addr.is_link_local or addr.is_multicast
                        or addr.is_unspecified)
        except (OSError, ValueError):
            return False

    socket.gethostbyname = fake_resolve
    try:
        hosts = ["pub.example", "priv.example", "loop.example", "fake.example",
                 "link.example", "nope.example", "localhost", "xxx.local", ""]
        ok = all(C.safe_api_host(h) == old_safe_api_host(h) for h in hosts)
        chk("1a safe_api_host 对外布尔与旧实现逐例等价", ok, hosts)
        ok, reason, ip, err = C.api_host_check("pub.example")
        chk("1b 公网：ok=True reason 空、带解析结果",
            ok is True and reason == "" and ip == "1.2.3.4", (ok, reason, ip))
        ok, reason, ip, err = C.api_host_check("fake.example")
        chk("1c 非公网（TUN 假 IP 段）：ok=False 带 ip 与类别",
            ok is False and reason == "private" and ip == "198.18.0.9",
            (ok, reason, ip))
        ok, reason, ip, err = C.api_host_check("loop.example")
        chk("1d 环回：类别 loopback",
            ok is False and reason == "loopback" and ip == "127.0.0.1",
            (ok, reason, ip))
        ok, reason, ip, err = C.api_host_check("nope.example")
        chk("1e 解析失败：ok=False、reason=dns_failed、err 带系统错误",
            ok is False and reason == "dns_failed" and ip is None
            and "getaddrinfo" in str(err), (ok, reason, ip, err))
        ok, reason, ip, err = C.api_host_check("localhost")
        chk("1f localhost：bad_host（未做 DNS）",
            ok is False and reason == "bad_host" and ip is None, (ok, reason, ip))
    finally:
        socket.gethostbyname = real_resolve


# ------------------------------------------------------------ 2 glm_chat 文案
def t_glm_chat_message():
    real_check = C.api_host_check
    domain = "endp.example.com"

    def check_private(host):
        return False, "private", "198.18.0.9", ""

    def check_dns(host):
        return False, "dns_failed", None, "[Errno 11001] getaddrinfo failed"

    key = {"key": FAKE_DUP_KEY, "provider": "custom",
           "base_url": "https://" + domain + "/v1"}
    try:
        with patched(C, api_host_check=check_private):
            try:
                A.glm_chat("mod-x", [{"role": "user", "content": "hi"}], key=key)
                raised = None
            except RuntimeError as e:
                raised = e
        msg = str(raised or "")
        chk("2a 非公网解析：报错带域名", raised is not None and domain in msg, msg[:160])
        chk("2b 非公网解析：报错带解析出的假 IP", "198.18.0.9" in msg, msg[:160])
        chk("2c 非公网解析：报错带 TUN 模式处置提示",
            "TUN" in msg and "fake-ip" in msg, msg[:200])
        chk("2d 异常对象带 resolved_ip 供健康度快照用",
            getattr(raised, "resolved_ip", None) == "198.18.0.9",
            getattr(raised, "resolved_ip", None))
        with patched(C, api_host_check=check_dns):
            try:
                A.glm_chat("mod-x", [{"role": "user", "content": "hi"}], key=key)
                raised2 = None
            except RuntimeError as e:
                raised2 = e
        msg2 = str(raised2 or "")
        chk("2e 解析失败：报错带域名与系统错误、提示查 DNS",
            raised2 is not None and domain in msg2 and "getaddrinfo" in msg2
            and "DNS" in msg2, msg2[:200])
        # bad_host（localhost）走真校验，不需要打 DNS
        key_local = {"key": FAKE_DUP_KEY, "provider": "custom",
                     "base_url": "http://localhost:9999"}
        try:
            A.glm_chat("mod-x", [{"role": "user", "content": "hi"}], key=key_local)
            raised3 = None
        except RuntimeError as e:
            raised3 = e
        msg3 = str(raised3 or "")
        chk("2f localhost：保留旧文案（禁止内网/环回）",
            raised3 is not None and "localhost" in msg3
            and "API 主机被拒绝" in msg3, msg3[:160])
    finally:
        C.api_host_check = real_check


# ---------------------------------------------------------------- 3 分类函数
def t_category():
    import http.client as hcmod
    cases = [
        ("模型链全部不可用（冷却中）: mod-a@main", "model_chain_cooling", {}),
        ("模型链预算耗尽（30s）", "budget", {}),
        ({"text": "API 主机被拒绝：…被解析到了非公网地址 198.18.0.9"},
         "api_host_blocked", {}),
        ({"text": "API 主机被拒绝：域名 xx 解析失败（getaddrinfo failed）"},
         "dns_failed", {}),
        ({"text": "xxx Name or service not known"}, "dns_failed", {}),
        ({"exc": socket.gaierror(11001, "getaddrinfo failed")}, "dns_failed", {}),
        ({"status": 401}, "auth", {}),
        ({"status": 403}, "auth", {}),
        ({"text": "无效的 API Key"}, "auth", {}),
        ({"text": "令牌已过期或验证不正确"}, "auth", {}),
        ({"text": "账户余额不足"}, "auth", {}),
        ({"text": "insufficient quota"}, "auth", {}),
        ({"status": 429}, "rate_limit", {}),
        ({"text": "并发过高"}, "rate_limit", {}),
        ({"text": "触发频率限制"}, "rate_limit", {}),
        ({"exc": socket.timeout("timed out")}, "network", {}),
        ({"exc": ConnectionRefusedError(10061, "connection refused")},
         "network", {}),
        ({"exc": hcmod.HTTPException("IncompleteRead")}, "network", {}),
        ({"text": "读超时"}, "network", {}),
        ({"status": 500}, "server", {}),
        ({"status": 503}, "server", {}),
        ({"text": "响应里全是天书"}, "other", {}),
        ({"exc": ValueError("非对象响应")}, "other", {}),
    ]
    bad = []
    for i, (inp, want, _) in enumerate(cases):
        if isinstance(inp, str):
            got = A._model_fail_category(text=inp)
        else:
            got = A._model_fail_category(**inp)
        if got != want:
            bad.append((i, want, got))
    chk("3a 逐类判定（23 例）", not bad, bad)
    # 优先级：dns 文案里同时带「主机被拒绝」字样 → 仍归 dns_failed
    got = A._model_fail_category(text="API 主机被拒绝：域名 xx 解析失败（x）")
    chk("3b dns 判在 api_host_blocked 之前", got == "dns_failed", got)
    got = A._model_fail_category(
        text="模型链全部不可用（冷却中）: … 429 … 余额不足")
    chk("3c 链级终结语判在最前", got == "model_chain_cooling", got)


# ------------------------------------------------------- 4 调用链记账
def t_fallback_accounting():
    os.environ["ZHIPU_API_KEY"] = FAKE_MAIN_KEY
    t0 = time.time()
    try:
        write_json(KEYS_PATH, {"keys": [{"id": "kdup", "label": "dup",
                                         "key": FAKE_DUP_KEY,
                                         "provider": "custom",
                                         "base_url": "https://endp.example.com"}],
                               "primary": ""}, t=t0 + 1)
        ok200 = (200, {"choices": [{"message": {"content": "好呀"},
                                    "finish_reason": "stop"}]})

        def run_rounds(glm, models, rounds=1, budget=None, clear_cd=True):
            """写链 → 全新 MH → 跑 N 轮调用链（共用一份健康度账）。
            记账口径（设计定稿）：「本候选失败」与「链终结 raise」各记一次——
            单候选链失败一轮 = 2 条记录；中途成功会清零连败。
            clear_cd=False 保留调用前预置的冷却（「全冷却」场景用）。"""
            write_json(CHAIN_PATH, {"models": models}, t=time.time() + 1)
            A.RT.reload_chain()  # RT.chain 只在 reload 时刷新（快照展示用）
            if clear_cd:
                A.RT.cooldowns.clear()
            A.RT.pinned = None
            logs = []
            snap = None
            with patched(A, MH=A.ModelHealth(), out=lambda *a: logs.append(a)):
                with patched(A, glm_chat=glm):
                    results = []
                    for i in range(rounds):
                        if i and clear_cd:
                            A.RT.cooldowns.clear()  # 每轮视为一次新调用（勿被上轮冷却挡住）
                        try:
                            results.append(A.call_glm_with_fallback(
                                [{"role": "user", "content": "hi"}], "",
                                budget_sec=budget, route="reply"))
                        except Exception as e:
                            results.append(e)
                    snap = A.MH.snapshot()  # 打桩块内取：块外 A.MH 已被还原
            return snap, results, logs

        # 4a-0 阈值钉死：恰好第 3 条连续失败才 ok=False（直接驱动健康度账）
        mhu = A.ModelHealth()
        mhu.record_failure(exc=OSError("x"))
        mhu.record_failure(exc=OSError("x"))
        ok2 = mhu.snapshot()["ok"]
        mhu.record_failure(exc=OSError("x"))
        ok3 = mhu.snapshot()["ok"]
        chk("4a-0 连败 2 次 ok 仍 True、第 3 次才 ok=False",
            ok2 is True and ok3 is False, (ok2, ok3))

        # 4a-1 单候选链失败一轮：候选失败与链终结各记 1 条（共 2）、ok 仍 True
        def glm_neterr(model, messages, timeout=40, extra_body=None, key=None):
            raise ConnectionRefusedError(10061, "connection refused")

        mh1, res1, _ = run_rounds(glm_neterr, ["mod-a"])
        chk("4a-1 一轮=候选+终结各 1 条：streak=2、ok 仍 True、终结语在账上",
            mh1["ok"] is True and mh1["fail_streak"] == 2
            and mh1["category"] == "model_chain_cooling"
            and "模型链全部不可用" in mh1["last_error"], mh1)
        chk("4a-2 调用链照样抛「模型链全部不可用」（行为不变）",
            isinstance(res1[0], RuntimeError)
            and "模型链全部不可用（冷却中）" in str(res1[0]), repr(res1[0]))
        # 4a-3 两候选全败一轮 = 2+1=3 条 → 恰好第 3 条翻 ok=False
        mh3, res3, _ = run_rounds(glm_neterr, ["mod-a", "mod-b"])
        chk("4a-3 两候选全败：streak=3、ok=False（恰好第 3 条翻转）",
            mh3["ok"] is False and mh3["fail_streak"] == 3, mh3)

        # 4b 先失败后成功（同一份账）：一次成功即恢复
        def glm_ok(model, messages, timeout=40, extra_body=None, key=None):
            return ok200

        # 两轮全失败（同一份账）：第 1 轮 2 条、第 2 轮 2 条——第 3 条已翻 ok
        mh4, res4, _ = run_rounds(glm_neterr, ["mod-a"], rounds=2)
        chk("4b-1 两轮失败：streak=4、ok=False（第 3 条已翻转）",
            mh4["ok"] is False and mh4["fail_streak"] == 4, mh4)

        def seq2(*fns):
            it = iter(fns)

            def _g(model, messages, timeout=40, extra_body=None, key=None):
                return next(it)(model, messages, timeout=timeout,
                                extra_body=extra_body, key=key)
            return _g

        mh5, res5, _ = run_rounds(seq2(glm_neterr, glm_ok), ["mod-a"], rounds=2)
        chk("4b-2 一次成功即恢复：ok=True、streak=0、resolved_ts 在",
            mh5["ok"] is True and mh5["fail_streak"] == 0
            and mh5["resolved_ts"] and mh5["resolved_ts"] >= t0, mh5)
        chk("4b-3 last_error/category 保留供查看（末次失败=链终结语）",
            mh5["category"] == "model_chain_cooling"
            and "模型链全部不可用" in mh5["last_error"], mh5)
        chk("4b-4 current_entry/current_model 记成功那条",
            A.RT.snapshot()["current_entry"] == "main:mod-a"
            and A.RT.snapshot()["current_model"] == "mod-a",
            A.RT.snapshot())
        chk("4b-5 线程私账 last_ck = 本线程真正走的那条",
            getattr(A._MH_TLS, "last_ck", None) == "main:mod-a",
            getattr(A._MH_TLS, "last_ck", None))

        # 4c glm_chat 的 RuntimeError：穿出行为不变 + 记账（api_host_blocked 带 ip）
        def glm_blocked(model, messages, timeout=40, extra_body=None, key=None):
            e = RuntimeError("API 主机被拒绝：模型服务的域名 endp.example.com "
                             "被解析到了非公网地址 198.18.0.9（私网地址）")
            e.resolved_ip = "198.18.0.9"
            raise e

        mh6, res6, _ = run_rounds(glm_blocked, ["mod-a"])
        chk("4c-1 RuntimeError 照样穿出（不改穿出行为）",
            isinstance(res6[0], RuntimeError) and "API 主机被拒绝" in str(res6[0]),
            repr(res6[0]))
        chk("4c-2 记账：类别 api_host_blocked、resolved_ip 带假 IP（穿出故无终结账）",
            mh6["category"] == "api_host_blocked"
            and mh6["resolved_ip"] == "198.18.0.9"
            and mh6["fail_streak"] == 1, mh6)

        # 4d 预算耗尽 → budget；全冷却 → 只记终结 1 条
        mh7, res7, _ = run_rounds(glm_ok, ["mod-a"], budget=0)
        chk("4d-1 预算耗尽：类别 budget、照样抛",
            isinstance(res7[0], RuntimeError) and "模型链预算耗尽" in str(res7[0])
            and mh7["category"] == "budget" and mh7["fail_streak"] == 1,
            (repr(res7[0]), mh7["category"]))
        A.RT.cooldown("main:mod-a", 300)
        mh8, res8, _ = run_rounds(glm_ok, ["mod-a"], clear_cd=False)
        chk("4d-2 全冷却：只记终结 1 条（streak=1 不翻 ok）、类别 cooling、照样抛",
            isinstance(res8[0], RuntimeError)
            and "模型链全部不可用（冷却中）" in str(res8[0])
            and mh8["category"] == "model_chain_cooling"
            and mh8["fail_streak"] == 1 and mh8["ok"] is True,
            (repr(res8[0]), mh8["category"]))

        # 4e HTTP 状态归类：失败候选后跟着成功候选——成功保留末次失败的类别
        def glm_429(model, messages, timeout=40, extra_body=None, key=None):
            return 429, {"error": {"message": "该模型当前访问量过大，请稍后再试"}}

        def glm_5xx(model, messages, timeout=40, extra_body=None, key=None):
            return 503, {"error": {"message": "service unavailable"}}

        def glm_401(model, messages, timeout=40, extra_body=None, key=None):
            return 401, {"error": {"message": "令牌已过期或验证不正确"}}

        def glm_empty(model, messages, timeout=40, extra_body=None, key=None):
            return 200, {"choices": [{"message": {"content": ""},
                                      "finish_reason": "stop"}]}

        m9, r9, _ = run_rounds(seq2(glm_429, glm_ok), ["mod-a", "mod-b"])
        chk("4e-1 HTTP 429 → rate_limit",
            m9["category"] == "rate_limit" and "访问量过大" in m9["last_error"]
            and m9["ok"] is True, m9)
        m10, r10, _ = run_rounds(seq2(glm_5xx, glm_ok), ["mod-a", "mod-b"])
        chk("4e-2 HTTP 5xx → server", m10["category"] == "server", m10)
        m11, r11, _ = run_rounds(seq2(glm_401, glm_ok), ["mod-a", "mod-b"])
        chk("4e-3 HTTP 401 → auth",
            m11["category"] == "auth" and "令牌已过期" in m11["last_error"], m11)
        m12, r12, _ = run_rounds(seq2(glm_empty, glm_ok), ["mod-a", "mod-b"])
        chk("4e-4 空正文 → other（记失败、冷却行为不变）",
            m12["category"] == "other" and "空正文" in m12["last_error"]
            and m12["ok"] is True, m12)

        # 4f 同名模型两条：只有实际用到的那条被标「当前」
        def glm_only_dup(model, messages, timeout=40, extra_body=None, key=None):
            # main 条目 500；kdup 条目成功——kv 是 dict（备用条目）才放行
            if isinstance(key, dict):
                return ok200
            return 500, {"error": {"message": "internal error"}}

        mh12, res12, _ = run_rounds(
            glm_only_dup, ["mod-a", {"model": "mod-a", "key": "kdup"}])
        snap = A.RT.snapshot()
        chk("4f-1 同名两条：current_entry 指向实际成功那条（kdup:mod-a）",
            snap["current_entry"] == "kdup:mod-a", snap)
        chk("4f-2 current_model 仍可读（仍是模型名）",
            snap["current_model"] == "mod-a", snap)
        chk("4f-3 链快照仍是两个同名条目",
            snap["chain"] == ["mod-a", "mod-a"], snap["chain"])
        A.RT.cooldowns.clear()

        def glm_only_main(model, messages, timeout=40, extra_body=None, key=None):
            if isinstance(key, dict):
                return 500, {"error": {"message": "internal error"}}
            return ok200

        mh13, res13, _ = run_rounds(
            glm_only_main, ["mod-a", {"model": "mod-a", "key": "kdup"}])
        snap = A.RT.snapshot()
        chk("4f-4 反向：走主 Key 条目 → current_entry=main:mod-a",
            snap["current_entry"] == "main:mod-a", snap)
        A.RT.cooldowns.clear()

        # 4g set_current 兼容老调用方（不带 kid）→ current_entry 清空、名字照记
        A.RT.set_current("mod-solo")
        snap = A.RT.snapshot()
        chk("4g set_current 不带 kid：current_entry 空、current_model 照记",
            snap["current_entry"] is None and snap["current_model"] == "mod-solo",
            snap)
    finally:
        os.environ.pop("ZHIPU_API_KEY", None)
        A.RT.cooldowns.clear()
        A.RT.pinned = None


# ---------------------------------------------- 5 /admin/status 带 health
def t_admin_status():
    A._ADMIN_TOKEN["t"] = "smoke-mh-token-0001"
    A.RT.cooldowns.clear()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), A.AdminHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    port = srv.server_address[1]
    try:
        A.MH = A.ModelHealth()
        for _ in range(3):
            A.MH.record_failure(text="无效的 API Key", status=401)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/admin/status",
                     headers={"X-QQBot-Token": "smoke-mh-token-0001"})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        j = json.loads(raw)
        h = j.get("health") or {}
        chk("5a /admin/status 带 health 且 ok=False（连败 3 次）",
            resp.status == 200 and j.get("ok") is True
            and h.get("ok") is False and h.get("fail_streak") == 3,
            {"status": resp.status, "health": h})
        chk("5b health 不含任何密钥",
            FAKE_MAIN_KEY not in raw and FAKE_DUP_KEY not in raw, "secrets-leak?")
        chk("5c health 字段齐：first/last_fail_ts、last_error、category、resolved_ip",
            all(k in h for k in ("first_fail_ts", "last_fail_ts", "last_error",
                                 "category", "resolved_ip", "resolved_ts")),
            sorted(h.keys()))
        conn.request("GET", "/admin/status")
        resp2 = conn.getresponse()
        body2 = resp2.read().decode("utf-8")
        chk("5d 不带令牌 → 401（老规矩没松）",
            resp2.status == 401, body2[:80])
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
        A._ADMIN_TOKEN["t"] = ""
        A.MH = A.ModelHealth()


# ------------------------------------------------------------- 6 看门狗
def t_watchdog():
    holder = {"health": {"ok": True}, "daemon": {"ok": True,
                                                 "ws_connected": True,
                                                 "ws_alive": True}}
    notes = []
    recovers = []

    def fake_proxy(host, port, path, token="", timeout=2.5):
        if path == "/status":
            return dict(holder["daemon"])
        if path == "/admin/status":
            return {"ok": True, "health": dict(holder["health"])}
        return {"ok": False}

    cfg = {"watchdog_enabled": True, "model_fail_alert": True,
           "watchdog_mode": "auto", "watchdog_interval": 120,
           "owner_qq": "10001"}

    def bad_health(ff, cat="api_host_blocked"):
        holder["health"] = {"ok": False, "fail_streak": 5, "category": cat,
                            "first_fail_ts": ff, "last_fail_ts": time.time(),
                            "last_error": "API 主机被拒绝：…", "resolved_ip": None,
                            "resolved_ts": None}

    with patched(C, load_app_config=lambda: dict(cfg)), \
            patched(U, proxy_get=fake_proxy), \
            patched(U, _wd_notify_owner=lambda c, t: notes.append(str(t))), \
            patched(U, _wd_recover=lambda c, scope="components":
                    recovers.append(scope)), \
            patched(U.S, port_open=lambda p: True):
        U._wd_state["strikes"] = 0
        U._mh_alert_state["alerted_ts"] = None
        U._mh_alert_state["recovered"] = False
        # 不满 180 秒：不报
        bad_health(time.time() - 10)
        r = U._wd_check_once()
        chk("6a 失败不满 180 秒：不私聊",
            r[0] is True and len(notes) == 0, (r, notes))
        # 满 180 秒：报一次，带中文类别与处置提示
        ff1 = time.time() - 200
        bad_health(ff1)
        U._wd_check_once()
        chk("6b 满 180 秒：私聊主人一次，文案含「调不到模型」与 TUN 提示",
            len(notes) == 1 and "调不到模型" in notes[0] and "TUN" in notes[0],
            notes)
        # 同一次故障（同一 first_fail_ts）不重复
        U._wd_check_once()
        chk("6c 同一次故障不重复报", len(notes) == 1, notes)
        # 组件巡检故障（strikes 路径）不被模型健康步触碰、仍不重复报
        holder["daemon"] = {"ok": False}
        U._wd_check_once()
        chk("6d 组件异常 strikes+1；模型告警不重复、不触发恢复",
            len(notes) == 1 and U._wd_state["strikes"] == 1
            and len(recovers) == 0,
            (notes, U._wd_state["strikes"], recovers))
        holder["daemon"] = {"ok": True, "ws_connected": True, "ws_alive": True}
        U._wd_check_once()
        chk("6e 组件恢复 strikes 清零（原有逻辑没被改坏）",
            U._wd_state["strikes"] == 0 and len(notes) == 1,
            (U._wd_state["strikes"], notes))
        # 恢复：清除记忆并补一声「已恢复」
        holder["health"] = {"ok": True, "fail_streak": 0, "first_fail_ts": None}
        U._wd_check_once()
        chk("6f ok 恢复：补报「已恢复」、记忆清除",
            len(notes) == 2 and "已恢复" in notes[1]
            and U._mh_alert_state["alerted_ts"] is None, notes)
        # 恢复后新故障：可再报
        ff2 = time.time() - 200
        bad_health(ff2, cat="auth")
        U._wd_check_once()
        chk("6g 恢复后的新故障再报一次（auth 文案）",
            len(notes) == 3 and "调不到模型" in notes[2] and "密钥" in notes[2],
            notes)
        # model_fail_alert 已收敛为固定行为：配置里写 false 也照常告警
        cfg["model_fail_alert"] = False
        n_before = len(notes)
        bad_health(time.time() - 300)
        U._wd_check_once()
        chk("6h 配置里写 false 也照常告警（收敛后固定开）",
            len(notes) == n_before + 1 and "调不到模型" in notes[-1], (n_before, notes))
        cfg["model_fail_alert"] = True
        # 看门狗总开关关：整步不跑
        cfg["watchdog_enabled"] = False
        bad_health(time.time() - 300)
        r = U._wd_check_once()
        chk("6i 看门狗总开关关：返回 disabled、不私聊",
            r == (True, "disabled") and len(notes) == n_before + 1, (r, notes))
        cfg["watchdog_enabled"] = True
        U._wd_check_once.__wrapped__ if False else None
        chk("6j 全程零次 _wd_recover（只告警不重启）", len(recovers) == 0, recovers)
    # 清场
    U._mh_alert_state["alerted_ts"] = None
    U._mh_alert_state["recovered"] = False
    U._wd_state["strikes"] = 0


# ------------------------------------------------- 7 current_entry 页面判定
def t_page_current_entry():
    src = _ui_page.ui_source(str(SCRIPTS))  # WP-36：单文件形态（isCur 在页面脚本里）
    m = re.search(r"const isCur=(a\.current_entry\?[^;]+);", src)
    if not shutil.which("node") or not m:
        chk("7 页面「当前」判定（需要 node）", False,
            "node missing" if not shutil.which("node") else m)
        return
    expr = m.group(1)
    jf = os.path.join(_SMOKE_OWN_DATA_DIR or tempfile.mkdtemp(prefix="mh_js_"),
                      "mh_expr.js")
    with open(jf, "w", encoding="utf-8") as f:
        f.write("const f=new Function('a','ck','e','return %s;');\n"
                "const t=[\n"
                " [f({current_entry:'kdup:mod-a',current_model:'mod-a'},"
                "'kdup:mod-a',{model:'mod-a'}), true],\n"
                " [f({current_entry:'kdup:mod-a',current_model:'mod-a'},"
                "'main:mod-a',{model:'mod-a'}), false],\n"
                " [f({current_entry:null,current_model:'mod-a'},"
                "'main:mod-a',{model:'mod-a'}), true],\n"
                " [f({current_model:'mod-a'},'main:mod-a',{model:'mod-a'}), true],\n"
                "];\n"
                "process.stdout.write(JSON.stringify(t));\n" % expr)
    r = subprocess.run(["node", jf], capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    try:
        pairs = json.loads(r.stdout)
    except ValueError:
        chk("7 页面「当前」判定表达式可独立求值", False, r.stderr[:300])
        return
    got = [p[0] for p in pairs]
    want = [True, False, True, True]
    chk("7 页面「当前」判定：同名两条只亮实际那条；无 current_entry 退回按名",
        got == want, (got, want))
    if os.path.isfile(jf):
        os.unlink(jf)


# ------------------------------------------------------- 8 首页红卡（node）
PAGE_HARNESS = r"""
const input = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
let headlineText = '';
const headlineEl = { textContent: '' };
const view = { html: '',
  set innerHTML(v){ this.html = String(v); },
  get innerHTML(){ return this.html; } };
const sandbox = {
  TAB: 'status',
  window: {},
  document: {
    getElementById: function(){ return null; },
    querySelector: function(){ return null; },
    querySelectorAll: function(){ return []; },
    activeElement: null,
  },
  $: function(sel){ if (sel === '#view') return view;
    if (sel === '#headline') return headlineEl;
    return {textContent: '', style: {}}; },
  api: function(p){ return Promise.resolve(JSON.parse(JSON.stringify(input.fix[p] || {}))); },
  pwApi: function(p){ return Promise.resolve(JSON.parse(JSON.stringify(input.fix[p] || {}))); },
  bootCardHtml: function(){ return ''; },
  manageBootTimer: function(){},
  ncFill: function(){},
  setInterval: function(){ return 0; },
  clearInterval: function(){},
};
const names = Object.keys(sandbox);
const mod = new Function(...names, input.helpers + '\n' + input.code +
  '\nreturn {vStatus: vStatus};')(...Object.values(sandbox));
(async () => {
  await mod.vStatus();
  process.stdout.write(JSON.stringify({html: view.html, headline: headlineEl.textContent}));
})().catch(e => { process.stdout.write(JSON.stringify({fatal: String(e && e.stack || e)})); });
"""

FIX_BASE = {
    '/api/daemon-status': {"ok": True, "ws_connected": True,
                           "login": {"nickname": "n", "user_id": "1"},
                           "stats": {}},
    '/api/agent-status': {"ok": True, "ready": True, "current_model": "mod-a"},
    '/api/power/status': {},
    '/api/app-config': {"bot_qq": "123", "watchdog_enabled": True,
                        "model_fail_alert": True},
    '/api/watchdog': {"enabled": True, "strikes": 0, "events": []},
    '/api/app-info': {},
    '/api/qq-compat': {"level": "ok"},
    '/api/keys': {"keys": [{"id": "k"}]},
    '/api/agent-queues': {"ok": False, "workers": 0, "busy": 0, "sessions": []},
}


def _extract_vstatus(src_path):
    src = _ui_page.ui_source(os.path.dirname(src_path))  # WP-36：单文件形态再抠
    m = re.search(r"<script>(.*?)</script>", src, re.S)
    script = m.group(1)

    def grab_line(pat):
        mm = re.search(pat, script, re.M)
        if not mm:
            raise SystemExit("页面脚本里找不到：%s" % pat)
        return mm.group(0)

    def grab_block(a_pat, b_pat):
        a = re.search(a_pat, script, re.M)
        b = re.search(b_pat, script, re.M)
        if not a or not b or b.start() < a.start():
            raise SystemExit("区块定位失败：%s" % a_pat)
        return script[a.start():b.start()].rstrip() + "\n"

    helpers = "\n".join(grab_line(p) for p in (
        r"^const TITLES=\{.*\};?$", r"^function esc\(s\)\{.*\}$",
        r"^function head\(sub\)\{.*\}$", r"^function saveHint\(text\)\{.*\}$",
        r"^const _SAVE_HINT=.*$", r"^const _REACT_TABLE=.*$",
        r"^let _gmModes=.*$", r"^let rvState=\{\}$", r"^let _ncTok='';$",
        r"^let _ncTokTimer=null;$"))
    code = grab_block(r"^async function vStatus\(\)\{", r"^let _ncTok='';$")
    return helpers, code


def _render(helpers, code, work, tag, fix):
    jf = os.path.join(work, "mh_harness_%s.js" % tag)
    inp = os.path.join(work, "mh_input_%s.json" % tag)
    with open(jf, "w", encoding="utf-8") as f:
        f.write(PAGE_HARNESS)
    with open(inp, "w", encoding="utf-8") as f:
        json.dump({"helpers": helpers, "code": code, "fix": fix}, f,
                  ensure_ascii=False)
    r = subprocess.run(["node", jf, inp], capture_output=True, text=True,
                       encoding="utf-8", timeout=120)
    try:
        out = json.loads(r.stdout)
    except ValueError:
        return {"fatal": (r.stderr or r.stdout)[:400]}
    return out


def t_homepage():
    if not shutil.which("node"):
        chk("8 首页红卡（需要 node）", False, "找不到 node")
        return
    work = _SMOKE_OWN_DATA_DIR or tempfile.mkdtemp(prefix="mh_page_")
    helpers, code = _extract_vstatus(os.path.join(SCRIPTS, "qq_admin_ui.py"))
    fix_bad = dict(FIX_BASE)
    fix_bad["/api/agent-status"] = dict(FIX_BASE["/api/agent-status"], health={
        "ok": False, "fail_streak": 5, "category": "api_host_blocked",
        "first_fail_ts": 1764382800, "last_fail_ts": 1764383100,
        "last_error": "API 主机被拒绝：模型服务的域名 xx 被解析到了非公网地址",
        "resolved_ip": "198.18.0.9", "resolved_ts": None})
    bad = _render(helpers, code, work, "bad", fix_bad)
    if "fatal" in bad:
        chk("8 首页红卡渲染", False, bad["fatal"])
        return
    html = bad.get("html") or ""
    chk("8a health.ok=false：红卡出现「调不到模型」+类别一句话",
        "调不到模型" in html
        and "模型服务的域名被解析到非公网地址" in html, html[:200])
    chk("8b 红卡带连续失败次数与开始时间",
        "已连续失败 5 次" in html and "开始" in html, html[:300])
    chk("8c 红卡带 TUN/fake-ip 处置提示",
        "TUN" in html and "fake-ip" in html, html[:300])
    chk("8d 红卡带最近错误原文", "最近错误" in html, html[:300])
    chk("8e 标题行换成告警（不再是「运行中」）",
        (bad.get("headline") or "").startswith("⚠ 调不到模型")
        and "运行中" not in (bad.get("headline") or ""), bad.get("headline"))
    # ok=true 与没有 health 字段：无红卡、标题「运行中」、两者逐字节一致
    fix_ok = dict(FIX_BASE)
    fix_ok["/api/agent-status"] = dict(FIX_BASE["/api/agent-status"], health={
        "ok": True, "fail_streak": 0, "category": "", "first_fail_ts": None,
        "last_fail_ts": None, "last_error": "", "resolved_ip": None,
        "resolved_ts": 1764383100})
    okr = _render(helpers, code, work, "ok", fix_ok)
    non = _render(helpers, code, work, "non", dict(FIX_BASE))
    if "fatal" in okr or "fatal" in non:
        chk("8f ok=true 渲染", False, (okr.get("fatal"), non.get("fatal")))
        return
    chk("8f health.ok=true：无红卡、标题「运行中」",
        "调不到模型" not in okr["html"]
        and okr["headline"] == "运行中", okr["headline"])
    chk("8g 无 health 字段（老版本 agent）：渲染与 ok=true 逐字节一致",
        okr["html"] == non["html"], None)
    base_ui = os.path.join(BASE_SCRIPTS, "qq_admin_ui.py")
    if os.path.isfile(base_ui):
        bh, bc = _extract_vstatus(base_ui)
        baser = _render(bh, bc, work, "base", dict(FIX_BASE))
        if "fatal" in baser:
            chk("8h 与基准版逐字节一致（基准渲染失败）", False, baser["fatal"])
        else:
            chk("8h health.ok=true 与改动前基准版首页逐字节一致",
                okr["html"] == baser["html"] and okr["headline"] == baser["headline"],
                None)
    else:
        chk("8h 与基准版逐字节一致（基准不在，跳过）", True, BASE_SCRIPTS)


# ------------------------------------------------------ 9 设置键收敛终态
def t_setting_key():
    # 0.5.25 收敛：model_fail_alert 固定开——不再登记、白名单不再收、残留旧键不报错
    chk("9a DEFAULT_CONFIG 不再登记 model_fail_alert",
        "model_fail_alert" not in C.DEFAULT_CONFIG,
        C.DEFAULT_CONFIG.get("model_fail_alert", "<无>"))
    r = ui_call("do_POST", "/api/app-config", {"model_fail_alert": False})
    d = C.load_app_config()
    chk("9b UI 保存白名单不再收：POST 带该键 → 200 ok、不落盘、不报错",
        bool(r) and r[0][0] == 200 and r[0][1].get("ok") is True
        and "model_fail_alert" not in d,
        (r[:1], d.get("model_fail_alert", "<无>")))
    # 残留旧键：旧版本写下的 app_config.json 带 model_fail_alert 也照常加载
    stale = os.path.join(C.DATA_DIR, "app_config.json")
    with open(stale, "w", encoding="utf-8") as f:
        json.dump({"model_fail_alert": False, "watchdog_enabled": True}, f)
    d2 = C.load_app_config()
    chk("9c 残留旧键不报错：配置照常加载、其余键不受影响、该键不再回传",
        isinstance(d2, dict) and d2.get("watchdog_enabled") is True
        and "model_fail_alert" not in d2, d2.get("model_fail_alert", "<无>"))
    # WP-36：这些句子都在页面脚本里（已抽到 assets/ui-page.js），取单文件形态源码；
    # 断言强度不变——从前 PAGE 的值本身就含整段页面脚本
    _page_src = _ui_page.ui_source(str(SCRIPTS))
    chk("9d 设置页看门狗卡改为固定说明（始终开启，无控件、无保存入口）",
        "调不到模型时告警" in _page_src and "（始终开启）" in _page_src
        and "不会自动重启任何东西" in _page_src
        and "model_fail_alert" not in _page_src, None)


def main():
    t_host_check()
    t_glm_chat_message()
    t_category()
    t_fallback_accounting()
    t_admin_status()
    t_watchdog()
    t_page_current_entry()
    t_homepage()
    t_setting_key()
    print("---")
    if fails:
        print("FAIL %d 项：%s" % (len(fails), "；".join(fails)))
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        if _SMOKE_OWN_DATA_DIR and os.path.isdir(_SMOKE_OWN_DATA_DIR):
            shutil.rmtree(_SMOKE_OWN_DATA_DIR, ignore_errors=True)
    sys.exit(code)
