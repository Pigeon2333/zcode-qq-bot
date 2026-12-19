# -*- coding: utf-8 -*-
"""冒烟：WP-27b 默认链跟主凭证 ＋ 环境变量密钥。

覆盖：
  C1 链文件缺失、没有密钥文件 → default_chain() 与 list(FALLBACK_CHAIN) 逐字节相同
  C2 主密钥是智谱 → 与现在逐字节相同（字符串条目）；Runtime 初始链与 _chain_candidates
     的固定期望逐项相同（基线上也绿的不变量）
  C3 主密钥是 DeepSeek → 两条 {"model","key"} 条目，型号/顺序同 PROVIDER_DEFAULT_MODELS，
     key=主密钥条目 id；表本身与派单 3.1 逐字一致（C3d）
  C4 主密钥是 Kimi → 同上；anthropic/openai/grok/gemini/custom → 回退智谱链
  C5 primary 指向不存在的条目、密钥文件损坏 → 回退智谱链、不抛
  C6 链文件里有条目 → _chain_candidates() 与改动前的固定期望逐项相同（绑备用 Key、
     ctx/max_out、缺失 Key 跳过、上限 8 条；基线上也绿的不变量）
  C7 端到端：只有 DeepSeek 主密钥、链为空 → any_key_usable() 为真、每个候选都解析出密钥
  C7b 换主密钥后运行态跟着变：reload_chain 之后 RT.chain 是绑定它的默认链；换回智谱
     再 reload → 与 list(FALLBACK_CHAIN) 逐字节相同；冷却键 kid:model 与候选对得上
  C8 C.env_key：每家首选/备选变量、去首尾空白、非可见 ASCII 忽略、缺失返回空串、
     custom/未知供应商恒空串、按表依次取
  C9 glm_key(provider)：环境变量优先于 primary 条目与旧文件（智谱一条、别家各一条）；
     没有环境变量时的取用次序与改动前相同（primary → 同供应商首个 → 智谱旧文件）
  C10 /admin/status 的 env_keys：真起临时端口（回环、现取空闲端口），设两个变量时恰好
     列出这两家（界面上还没有的 anthropic 不列），应答任何地方不出现密钥值；变量清掉
     后变空列表
  C11 密钥页（node 沙箱跑页面脚本、api() 打桩，做法照 _smoke_ws_status.py 的 I 组）：
     env_keys 为空或字段不存在时页面不出现提示；非空时出现提示行（显示名经
     POST /api/provider-labels 同源取，取不到显示名字本身）且不含密钥值；
     「与基线页面逐字节相同」那半条只有带 --base 才跑（C11-7/C11-8）。同一张
     密钥卡里的说明文字按派单第五节改掉了型号名举例，整卡逐字节对照不可能
     成立——对照前把两边的说明句各自归一化成占位符，其余字节差异照样能抓住
  C12 密钥页说明文字不再出现任何型号名举例；新手引导那句文字未动；页面上有 Anthropic（WP-27a 起）
  C13 导入即默认链：模块级的 RT 在 import 那一刻就要拿到默认链（子进程里验：
     先放好「主 Key 是 DeepSeek」的密钥文件再 import，不等任何 reload_chain）

用法：
  python BOT_REPORTS/_smoke_default_chain.py [--scripts <被测 scripts 目录>] [--base <基线目录>]
  默认被测＝仓库 plugins/qq-bot/scripts；--base 给 git archive 导出的基线 scripts 目录时，
  整套断言在子进程里对基线再跑一遍（新断言应当红，行首标 [base]），并在本进程做密钥页
  的新旧渲染逐字节对照（C11-7/C11-8）。--mutate M1..M12 在被测目录的临时副本上用
  「全文唯一的精确文本片段 → 替换」改坏一处实现，再对副本跑全套断言，验证对应断言
  能抓住（详见 MUTATIONS；变异副本统一 LF，均为临时产物）。

全部离线：不连任何服务端口（C10 的 HTTP 只起在 127.0.0.1 的现取空闲端口上，跑完关）；
数据目录隔离（QQBOT_DATA_DIR 指到一次性目录，名字带 qqbot_defchain_iso_，跑完删）；
进程内出现的密钥全是 sk-fake-… 假值，先清空本进程相关环境变量再测、finally 还原。
"""
import argparse
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

_TMP = tempfile.mkdtemp(prefix="qqbot_defchain_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

# 导入探针（C13 用）：--import-probe 时本脚本只在子进程里做一件事——隔离目录里
# 先放一份「主 Key 是 DeepSeek」的密钥文件，让下面 import 大脑模块的那一刻就读
# 得到，然后把导入完成时的 RT.chain 打印出来退出（不等任何 reload_chain）
_IMPORT_PROBE = "--import-probe" in sys.argv
if _IMPORT_PROBE:
    sys.argv.remove("--import-probe")
    for _n in ("ZHIPU_API_KEY", "DEEPSEEK_API_KEY", "KIMI_API_KEY", "MOONSHOT_API_KEY",
               "OPENAI_API_KEY", "XAI_API_KEY", "GROK_API_KEY", "GEMINI_API_KEY",
               "GOOGLE_API_KEY", "OPENCODE_API_KEY", "COMMANDCODE_API_KEY",
               "ANTHROPIC_API_KEY"):
        os.environ.pop(_n, None)
    with open(os.path.join(_TMP, "api_keys.json"), "w", encoding="utf-8", newline="\n") as _f:
        json.dump({"primary": "k_ds", "keys": [
            {"id": "k_ds", "label": "probe", "key": "sk-fake-deepseek-probe-0000",
             "provider": "deepseek", "base_url": ""}]}, _f)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测 scripts 目录（仓库当前版或任意导出/变异副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（git archive 导出副本）；给了才跑基线红绿与逐字节对照")
ap.add_argument("--mutate", default="", help="M1..M12：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

SCRIPTS = os.path.abspath(args.scripts)
sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_bot_agent as A  # noqa: E402
import qq_memory  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

# 测试期间大脑与记忆模块的日志一律吞掉，不污染 PASS/FAIL 行
A.out = lambda *a, **k: None
qq_memory.log = lambda *a, **k: None

if _IMPORT_PROBE:
    print("IMPORT_PROBE " + json.dumps({
        "models": [A.Runtime._entry_model(e) for e in A.RT.chain],
        "kinds": ["dict" if isinstance(e, dict) else "str" for e in A.RT.chain],
        "has_fn": hasattr(A, "default_chain")}))
    import logging as _lg
    for _h in list(_lg.getLogger("usage").handlers):
        _h.close()
    _lg.getLogger("usage").handlers.clear()
    shutil.rmtree(_TMP, ignore_errors=True)
    sys.exit(0)


# ---------------------------------------------------------------- 环境变量卫生
# 本机可能本来就设着某些供应商的环境变量：进程内先全部清掉、finally 还原；
# 用例里用到的值都是 sk-fake-… 假值。旧 qq_common 没有 PROVIDER_KEY_ENV
# （--base 对基线跑时），退回写死的同一份名单
FALLBACK_ENV_NAMES = ("ZHIPU_API_KEY", "DEEPSEEK_API_KEY", "KIMI_API_KEY",
                      "MOONSHOT_API_KEY", "OPENAI_API_KEY", "XAI_API_KEY",
                      "GROK_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                      "OPENCODE_API_KEY", "COMMANDCODE_API_KEY",
                      "ANTHROPIC_API_KEY")
_pke = getattr(C, "PROVIDER_KEY_ENV", None)
ENV_NAMES = sorted({n for v in _pke.values() for n in v}) if _pke \
    else sorted(FALLBACK_ENV_NAMES)
_ENV_SAVED = {}


def env_clear_all():
    for n in ENV_NAMES:
        _ENV_SAVED[n] = os.environ.get(n)
        os.environ.pop(n, None)


def env_restore():
    for n, v in _ENV_SAVED.items():
        if v is None:
            os.environ.pop(n, None)
        else:
            os.environ[n] = v


# ---------------------------------------------------------------- 文件帮手
def _invalidate(path):
    A._JSON_CACHE["sig"].pop(path, None)
    A._JSON_CACHE["val"].pop(path, None)


def put_json(path, obj):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    _invalidate(path)


def del_path(path):
    try:
        os.remove(path)
    except OSError:
        pass
    _invalidate(path)


def keyent(i, prov, key):
    return {"id": i, "label": "测试" + i, "key": key, "provider": prov,
            "base_url": ""}


def keys_file(entries, primary=""):
    put_json(A.API_KEYS_PATH, {"keys": entries, "primary": primary})


def chain_file(entries):
    put_json(A.MODEL_CHAIN_PATH, {"models": entries})


def put_legacy(text):
    with open(A.API_KEY_PATH, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


# ---------------------------------------------------------------- 假密钥（全部 sk-fake-…）
FAKE_Z = "sk-fake-zhipu-0001"
FAKE_DS = "sk-fake-deepseek-0002"
FAKE_DS2 = "sk-fake-deepseek-alt-0003"
FAKE_KIMI = "sk-fake-kimi-0004"
FAKE_X = "sk-fake-other-0005"
FAKE_LEGACY = "sk-fake-legacy-zhipu-0006"
FAKE_ENV_Z = "sk-fake-env-zhipu-0007"
FAKE_ENV_DS = "sk-fake-env-deepseek-0008"
FAKE_ENV_KIMI = "sk-fake-env-kimi-0009"
FAKE_ENV_AN = "sk-fake-env-anthropic-0010"

FB = list(A.FALLBACK_CHAIN)

# 密钥页提示的特征片段（C11 的「来自环境变量」提示）
FRAGS_ENV = ("以下供应商的密钥来自环境变量", "不显示在下面的列表里",
             "改了环境变量要重启应用才生效")
# 说明文字里不许再出现的型号名举例（C12a）
FRAGS_MODEL = ("deepseek-chat", "deepseek-reasoner", "moonshot-v1", "gpt-4o",
               "grok-2", "gemini-2", "deepseek-v4-flash")


def dchain():
    """default_chain 的护栏调用：旧代码没有这个函数时给出明确原因。"""
    f = getattr(A, "default_chain", None)
    if f is None:
        return "模块没有 default_chain（旧代码）", None
    try:
        return "", f()
    except Exception as e:  # pragma: no cover
        return "default_chain 抛异常 %r" % (e,), None


def envkey(prov):
    """C.env_key 的护栏调用：旧代码没有这个函数时给出明确原因。"""
    f = getattr(C, "env_key", None)
    if f is None:
        return "模块没有 C.env_key（旧代码）", None
    try:
        return "", f(prov)
    except Exception as e:  # pragma: no cover
        return "C.env_key 抛异常 %r" % (e,), None


# ---------------------------------------------------------------- 用例
def t_c1(chk):
    del_path(A.API_KEYS_PATH)
    del_path(A.MODEL_CHAIN_PATH)
    err, got = dchain()
    chk("C1a 链文件缺失且无密钥文件：default_chain 与 list(FALLBACK_CHAIN) 逐字节相同",
        not err and got == FB and all(isinstance(x, str) for x in got),
        err or repr(got)[:160])
    cands = A._chain_candidates()
    chk("C1b 无链文件无密钥：_chain_candidates 为空列表（基线上也绿的不变量）",
        cands == [], repr(cands)[:120])
    # 回退分支每次返回新列表：调用方改坏返回值不会污染常量、也不影响下一次
    # 调用（独立审查的变异 VD 逃逸后 12-16 补）
    d1, d2 = dchain()[1], dchain()[1]
    polluted = isinstance(d1, list)
    if polluted:
        d1.append("被调用方改坏了")
    d3 = dchain()[1]
    chk("C1c 回退分支每次返回新列表（不是共享的 FALLBACK_CHAIN；改返回值不污染常量与下一次调用）",
        polluted and d1 is not d2 and d1 is not A.FALLBACK_CHAIN
        and d2 is not A.FALLBACK_CHAIN and d3 == FB and A.FALLBACK_CHAIN == FB,
        "d1=%r d2=%r d3=%r" % (type(d1).__name__, type(d2).__name__,
                               repr(d3)[:80]))


def t_c2(chk):
    keys_file([keyent("k_z", "zhipu", FAKE_Z)], primary="k_z")
    del_path(A.MODEL_CHAIN_PATH)
    err, got = dchain()
    chk("C2a 主 Key 是智谱：default_chain 与 list(FALLBACK_CHAIN) 逐字节相同（字符串条目，不是字典）",
        not err and got == FB and all(isinstance(x, str) for x in got),
        err or repr(got)[:200])
    rt = A.Runtime()
    chk("C2b 主 Key 是智谱：Runtime 初始链与 list(FALLBACK_CHAIN) 逐字节相同（基线上也绿的不变量）",
        rt.chain == FB and all(isinstance(x, str) for x in rt.chain),
        repr(rt.chain)[:200])
    exp = [("main", FAKE_Z, m, A._model_default_ctx(m), 0) for m in FB]
    got_c = A._chain_candidates()
    chk("C2c 主 Key 是智谱：_chain_candidates 与固定期望逐项相同（kid=main、主 Key 值、ctx、max_out）",
        got_c == exp, repr(got_c)[:300])


def t_c3(chk):
    keys_file([keyent("k_ds", "deepseek", FAKE_DS)], primary="k_ds")
    del_path(A.MODEL_CHAIN_PATH)
    tbl = getattr(C, "PROVIDER_DEFAULT_MODELS", None) or {}
    ds_models = tbl.get("deepseek") or []
    exp_chain = [{"model": m, "key": "k_ds"} for m in ds_models]
    err, got = dchain()
    chk("C3a 主 Key 是 DeepSeek：default_chain 两条 {\"model\",\"key\"} 条目，型号与顺序同表，key=主密钥条目 id",
        not err and got == exp_chain, err or repr(got)[:200])
    rt = A.Runtime()
    chk("C3b 主 Key 是 DeepSeek：Runtime 初始链=绑定主密钥的默认链",
        rt.chain == exp_chain, repr(rt.chain)[:200])
    exp = [("k_ds", {"key": FAKE_DS, "provider": "deepseek", "base_url": ""},
            m, A._model_default_ctx(m), 0) for m in ds_models]
    got_c = A._chain_candidates()
    chk("C3c 主 Key 是 DeepSeek：_chain_candidates 每条解析出主密钥（kid=条目 id、provider 正确）",
        got_c == exp, repr(got_c)[:300])
    # 12-16 WP-27a 合入后表里多了 Anthropic 一条（型号取自官方 SDK 留档）
    chk("C3d PROVIDER_DEFAULT_MODELS 与派单 3.1 加 WP-27a 逐字一致（DeepSeek、Kimi、Anthropic 三家）",
        tbl == {"deepseek": ["deepseek-flash", "deepseek-v4-pro"],
                "kimi": ["kimi-k3.1-pro-highspeed", "kimi-k3.1-pro"],
                "anthropic": ["claude-haiku-5-5", "claude-sonnet-5-5"]},
        repr(tbl)[:200])
    # 供应商名归一（独立审查的变异 VA 逃逸后 12-16 补）：密钥池里手写成
    # 大写 / 带空白的供应商照样命中默认表
    keys_file([keyent("k_ds", " DeepSeek ", FAKE_DS)], primary="k_ds")
    err, got = dchain()
    chk("C3e 主密钥条目的供应商写成「 DeepSeek 」（大小写与首尾空白）：照样命中默认表",
        not err and got == exp_chain, err or repr(got)[:200])


def t_c4(chk):
    tbl = getattr(C, "PROVIDER_DEFAULT_MODELS", None) or {}
    kimi_models = tbl.get("kimi") or []
    keys_file([keyent("k_k", "kimi", FAKE_KIMI)], primary="k_k")
    del_path(A.MODEL_CHAIN_PATH)
    err, got = dchain()
    chk("C4a 主 Key 是 Kimi：default_chain 与表一致且绑定主密钥条目",
        not err and got == [{"model": m, "key": "k_k"} for m in kimi_models],
        err or repr(got)[:200])
    ok, detail = True, []
    for prov in ("openai", "grok", "gemini", "custom"):
        keys_file([keyent("k_x", prov, FAKE_X)], primary="k_x")
        err, got = dchain()
        if err or got != FB or not all(isinstance(x, str) for x in (got or [])):
            ok = False
            detail.append("%s:%s%.60r" % (prov, err, got))
    chk("C4b 主 Key 是 openai/grok/gemini/custom：回退智谱链（这几家没登记默认型号）",
        ok, "；".join(detail)[:200])
    # 12-16 WP-27a 起 Anthropic 也登记了默认型号：与 DeepSeek / Kimi 同一规则
    an_models = tbl.get("anthropic") or []
    keys_file([keyent("k_an", "anthropic", FAKE_X)], primary="k_an")
    del_path(A.MODEL_CHAIN_PATH)
    err, got = dchain()
    chk("C4c 主 Key 是 Anthropic：默认链与表一致且绑定主密钥条目",
        not err and bool(an_models)
        and got == [{"model": m, "key": "k_an"} for m in an_models],
        err or repr(got)[:200])


def t_c5(chk):
    keys_file([keyent("k_z", "zhipu", FAKE_Z)], primary="nope")
    del_path(A.MODEL_CHAIN_PATH)
    err, got = dchain()
    chk("C5a primary 指向不存在的条目：回退智谱链、不抛",
        not err and got == FB, err or repr(got)[:160])
    with open(A.API_KEYS_PATH, "w", encoding="utf-8", newline="\n") as f:
        f.write("{oops not json")
    _invalidate(A.API_KEYS_PATH)
    err, got = dchain()
    chk("C5b 密钥文件损坏：回退智谱链、不抛",
        not err and got == FB, err or repr(got)[:160])


def t_c6(chk):
    keys_file([keyent("k_ds", "deepseek", FAKE_DS), keyent("k_z", "zhipu", FAKE_Z)],
              primary="k_ds")
    chain_file([FB[0],
                {"model": FB[1], "key": "k_ds", "ctx": 64, "max_out": 4096},
                {"model": FB[2], "key": "k_gone"}])
    exp = [("main", FAKE_Z, FB[0], A._model_default_ctx(FB[0]), 0),
           ("k_ds", {"key": FAKE_DS, "provider": "deepseek", "base_url": ""},
            FB[1], 64, 4096)]
    got_c = A._chain_candidates()
    chk("C6a 链文件里有条目：_chain_candidates 与改动前的固定期望逐项相同（绑备用 Key、ctx/max_out、基线上也绿的不变量）",
        got_c == exp, repr(got_c)[:400])
    chk("C6b 指向不存在备用 Key 的条目被跳过（不产生候选）",
        len(got_c) == 2 and all(c[2] != FB[2] for c in got_c), repr(got_c)[:200])
    chain_file(["chain-model-%02d" % i for i in range(1, 11)])
    got_c = A._chain_candidates()
    chk("C6c 链超过 8 条：只取前 8 条（基线上也绿的不变量）",
        len(got_c) == 8, str(len(got_c)))


def t_c7(chk):
    keys_file([keyent("k_ds", "deepseek", FAKE_DS)], primary="k_ds")
    del_path(A.MODEL_CHAIN_PATH)
    chk("C7a 只有 DeepSeek 主密钥、链为空：any_key_usable() 为真",
        A.any_key_usable() is True, repr(A.any_key_usable()))
    cands = A._chain_candidates()
    ok = bool(cands) and all(
        (isinstance(kv, dict) and str(kv.get("key", "")).strip())
        or (isinstance(kv, str) and kv.strip())
        for _kid, kv, _m, _c, _mo in cands)
    chk("C7c 只有 DeepSeek 主密钥、链为空：每个候选都解析出密钥（%d 条）" % len(cands),
        ok, repr(cands)[:200])


def t_c7b(chk):
    pool = [keyent("k_ds", "deepseek", FAKE_DS), keyent("k_z", "zhipu", FAKE_Z)]
    keys_file(pool, primary="k_z")
    del_path(A.MODEL_CHAIN_PATH)
    rt = A.Runtime()
    chk("C7b-0 主 Key 是智谱时 Runtime 初始链与 list(FALLBACK_CHAIN) 逐字节相同（基线上也绿的不变量）",
        rt.chain == FB and all(isinstance(x, str) for x in rt.chain),
        repr(rt.chain)[:200])
    keys_file(pool, primary="k_ds")
    rt.reload_chain()
    ds_models = (getattr(C, "PROVIDER_DEFAULT_MODELS", None) or {}).get("deepseek") or []
    exp_ds = [{"model": m, "key": "k_ds"} for m in ds_models]
    chk("C7b-1 主 Key 换成 DeepSeek 后 reload_chain：运行态链变为绑定它的默认链（链文件仍为空）",
        rt.chain == exp_ds, repr(rt.chain)[:200])
    cands = A._chain_candidates()
    pairs = [(rt._entry_ck(e), "%s:%s" % (kid, model))
             for e, (kid, _kv, model, _c, _mo) in zip(rt.chain, cands)]
    chk("C7b-2 运行态链各条的冷却键与 _chain_candidates 的 kid:model 对得上",
        len(cands) == len(rt.chain) and all(a == b for a, b in pairs), repr(pairs)[:240])
    keys_file(pool, primary="k_ds")
    rt2 = A.Runtime()  # 主 Key 是 DeepSeek 时构造：初始链=绑定它的默认链
    keys_file(pool, primary="k_z")
    rt2.reload_chain()
    chk("C7b-3 主 Key 换回智谱后 reload_chain：运行态链与 list(FALLBACK_CHAIN) 逐字节相同（此前链不是智谱链，reload 必须真换）",
        rt2.chain == FB and all(isinstance(x, str) for x in rt2.chain),
        repr(rt2.chain)[:200])


def t_c13(chk):
    """C13 导入即默认链：模块级的 RT 在 import 那一刻就要拿到默认链。
    本进程 import 时隔离目录里还没有密钥文件，所以放到子进程里验（--import-probe）。"""
    name = "C13 导入那一刻运行态链就是默认链（主 Key 是 DeepSeek；不必等 reload_chain）"
    try:
        r = subprocess.run([sys.executable, os.path.abspath(__file__),
                            "--scripts", SCRIPTS, "--import-probe"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=180, env=os.environ.copy())
    except subprocess.TimeoutExpired:
        chk(name, False, "探针子进程超时")
        return
    line = [ln for ln in (r.stdout or "").splitlines() if ln.startswith("IMPORT_PROBE ")]
    if not line:
        chk(name, False, "探针没有输出：%s" % (r.stderr or "")[-200:])
        return
    info = json.loads(line[0][len("IMPORT_PROBE "):])
    ds = (getattr(C, "PROVIDER_DEFAULT_MODELS", None) or {}).get("deepseek") or []
    chk(name, bool(ds) and info["models"] == ds and info["kinds"] == ["dict"] * len(ds),
        "%r" % (info,))


def t_c8(chk):
    ok, bad = True, []
    try:
        for prov, names in C.PROVIDER_KEY_ENV.items():
            fake = "sk-fake-%s-env-0010" % prov
            os.environ[names[0]] = fake
            err, got = envkey(prov)
            if err or got != fake:
                ok = False
                bad.append("%s:%s%r" % (prov, err, got))
            os.environ.pop(names[0], None)
        chk("C8a 每家首选环境变量：env_key 按表取值", ok, "；".join(bad)[:200])

        ok, bad = True, []
        for prov, var in (("kimi", "MOONSHOT_API_KEY"), ("grok", "GROK_API_KEY"),
                          ("gemini", "GOOGLE_API_KEY")):
            fake = "sk-fake-%s-alt-0011" % prov
            os.environ[var] = fake
            err, got = envkey(prov)
            if err or got != fake:
                ok = False
                bad.append("%s(%s):%s%r" % (prov, var, err, got))
            os.environ.pop(var, None)
        chk("C8b 备选变量（Kimi/Grok/Gemini 的第二个变量）生效", ok, "；".join(bad)[:200])

        os.environ["DEEPSEEK_API_KEY"] = "  sk-fake-ds-strip-0012  "
        err, got = envkey("deepseek")
        chk("C8c 值的首尾空白被去掉", not err and got == "sk-fake-ds-strip-0012",
            err or repr(got))
        os.environ.pop("DEEPSEEK_API_KEY", None)

        ok, bad = True, []
        for fake in ("abc\x01def", "sk-fake-café-0013", "a\tb"):
            os.environ["DEEPSEEK_API_KEY"] = fake
            err, got = envkey("deepseek")
            if not err and got != "":
                ok = False
                bad.append(repr(fake) + "->" + repr(got))
            os.environ.pop("DEEPSEEK_API_KEY", None)
        chk("C8d 含非可见 ASCII（控制字符/非 ASCII/制表符）的值当作没有", ok,
            "；".join(bad)[:200])

        err, got = envkey("deepseek")
        chk("C8e 变量不存在返回空串", not err and got == "", err or repr(got))

        orig_get = os.environ.get

        def _boom(*a, **k):
            raise OSError("模拟读环境变量失败")

        os.environ.get = _boom
        try:
            e9, g9 = envkey("deepseek")
        finally:
            os.environ.get = orig_get
        chk("C8h 读环境变量抛任何异常当作没有（返回空串）",
            not e9 and g9 == "", "%s%r" % (e9, g9))

        os.environ["CUSTOM_API_KEY"] = "sk-fake-custom-0014"
        e1, g1 = envkey("custom")
        e2, g2 = envkey("no-such-provider")
        chk("C8f custom 与未登记供应商恒为空串（custom 没有环境变量）",
            not e1 and g1 == "" and not e2 and g2 == "",
            "%s%r %s%r" % (e1, g1, e2, g2))
        os.environ.pop("CUSTOM_API_KEY", None)

        os.environ["KIMI_API_KEY"] = "sk-fake-kimi-first-0015"
        os.environ["MOONSHOT_API_KEY"] = "sk-fake-kimi-second-0016"
        err, got = envkey("kimi")
        chk("C8g 两支变量都在时按表序取首选（KIMI_API_KEY 优先）",
            not err and got == "sk-fake-kimi-first-0015", err or repr(got))

        # 供应商名归一（独立审查的变异 VB 逃逸后 12-16 补）
        e_i, g_i = envkey(" Kimi ")
        e_j, g_j = envkey("KIMI")
        chk("C8i 供应商名大小写与首尾空白归一：env_key(' Kimi ') 与 env_key('KIMI') 都取到 KIMI_API_KEY",
            not e_i and g_i == "sk-fake-kimi-first-0015"
            and not e_j and g_j == "sk-fake-kimi-first-0015",
            "%s%r %s%r" % (e_i, g_i, e_j, g_j))
    finally:
        for n in ENV_NAMES + ["CUSTOM_API_KEY"]:
            os.environ.pop(n, None)


def t_c9(chk):
    del_path(A.MODEL_CHAIN_PATH)
    try:
        keys_file([keyent("k_main_ds", "deepseek", FAKE_DS),
                   keyent("k_z", "zhipu", FAKE_Z)], primary="k_main_ds")
        put_legacy(FAKE_LEGACY)
        os.environ["ZHIPU_API_KEY"] = FAKE_ENV_Z
        got = A.glm_key()
        chk("C9a 智谱环境变量优先于 primary 条目与旧文件（基线上也绿的不变量）",
            got == FAKE_ENV_Z, repr(got))
        os.environ.pop("ZHIPU_API_KEY", None)

        os.environ["DEEPSEEK_API_KEY"] = FAKE_ENV_DS
        got = A.glm_key("deepseek")
        chk("C9b DeepSeek 环境变量优先于 primary 条目", got == FAKE_ENV_DS, repr(got))
        os.environ.pop("DEEPSEEK_API_KEY", None)

        os.environ["MOONSHOT_API_KEY"] = FAKE_ENV_KIMI
        got = A.glm_key("kimi")
        chk("C9c Kimi 备选变量 MOONSHOT_API_KEY 经 glm_key 生效", got == FAKE_ENV_KIMI,
            repr(got))
        os.environ.pop("MOONSHOT_API_KEY", None)

        got = A.glm_key("deepseek")
        chk("C9d 无环境变量：DeepSeek 取 primary 条目（次序与改动前相同）",
            got == FAKE_DS, repr(got))

        keys_file([keyent("k_first_ds", "deepseek", FAKE_DS2),
                   keyent("k_k", "kimi", FAKE_KIMI)], primary="k_k")
        got = A.glm_key("deepseek")
        chk("C9e 无环境变量、primary 是别家：DeepSeek 取同供应商首个（次序与改动前相同）",
            got == FAKE_DS2, repr(got))

        keys_file([], primary="")
        got = A.glm_key()
        chk("C9f 无环境变量无条目：智谱回退旧文件（次序与改动前相同）",
            got == FAKE_LEGACY, repr(got))

        # 旧密钥文件的回退只对智谱做：旧文件里只有智谱密钥、密钥池里没有别家
        # 条目时，glm_key("deepseek") / glm_key("kimi") 必须是空串——否则智谱
        # 的 Key 会被发往别家的接口（独立审查的变异 VE 逃逸后 12-16 补；
        # 基线上也绿的不变量）
        got_d, got_k = A.glm_key("deepseek"), A.glm_key("kimi")
        chk("C9g 旧密钥文件的回退只对智谱做：别家拿不到旧文件里的智谱 Key（防跨供应商错拿密钥）",
            got_d == "" and got_k == "",
            "deepseek=%r kimi=%r" % (got_d, got_k))
    finally:
        for n in ENV_NAMES:
            os.environ.pop(n, None)
        del_path(A.API_KEY_PATH)


def t_c10(chk):
    for n in ENV_NAMES:
        os.environ.pop(n, None)
    os.environ["DEEPSEEK_API_KEY"] = FAKE_ENV_DS
    os.environ["KIMI_API_KEY"] = FAKE_ENV_KIMI
    os.environ["ANTHROPIC_API_KEY"] = FAKE_ENV_AN
    A._ADMIN_TOKEN["t"] = "smoke-dc-token-0017"
    srv = ThreadingHTTPServer(("127.0.0.1", 0), A.AdminHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    port = srv.server_address[1]
    try:
        def get_status():
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/admin/status",
                         headers={"X-QQBot-Token": "smoke-dc-token-0017"})
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            conn.close()
            return resp.status, raw
        st, raw = get_status()
        try:
            j = json.loads(raw)
        except ValueError:
            j = {}
        ek = j.get("env_keys", "MISSING")
        chk("C10a /admin/status 的 env_keys：恰好列出设了变量的三家（anthropic 自 WP-27a 起在界面上）",
            st == 200 and ek == ["deepseek", "kimi", "anthropic"], "status=%s ek=%r" % (st, ek))
        leaks = [v for v in (FAKE_ENV_DS, FAKE_ENV_KIMI, FAKE_ENV_AN) if v in raw]
        chk("C10b /admin/status 应答任何地方都不出现密钥的值", not leaks,
            "泄漏：%s" % ("；".join(leaks) or "无"))
        for n in ("DEEPSEEK_API_KEY", "KIMI_API_KEY", "ANTHROPIC_API_KEY"):
            os.environ.pop(n, None)
        st2, raw2 = get_status()
        try:
            j2 = json.loads(raw2)
        except ValueError:
            j2 = {}
        ek2 = j2.get("env_keys", "MISSING")
        chk("C10c 变量清掉后 env_keys 变空列表", st2 == 200 and ek2 == [],
            "status=%s ek=%r" % (st2, ek2))
    finally:
        srv.shutdown()
        srv.server_close()
        for n in ("DEEPSEEK_API_KEY", "KIMI_API_KEY", "ANTHROPIC_API_KEY"):
            os.environ.pop(n, None)


# ---------------------------------------------------------------- C11 node 沙箱
HARNESS_JS = r"""
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const view = { html: '', set innerHTML(v){ this.html = String(v); }, get innerHTML(){ return this.html; } };
let FIX = {};
const stub = (t) => '<span data-stub="' + t + '"></span>';
const sandbox = {
  __ST_TAB: 'model',
  _SAVE_HINT: '',
  window: {},
  document: { getElementById: function(){ return null; } },
  $: function(sel){ return (sel === '#view') ? view : {textContent:'', style:{}}; },
  api: function(p){ return Promise.resolve(JSON.parse(JSON.stringify(FIX[p] || {}))); },
  stSec: function(t){ return '<span data-stub="stSec">' + t + '</span>'; },
  __stTabBar: function(){ return stub('tabbar'); },
  head: function(s){ return '<span data-stub="head">' + s + '</span>'; },
  saveHint: function(){ return stub('savehint'); },
  stVisionModel: function(){ return stub('vm'); },
  stLean: function(){ return stub('lean'); },
  stDyn: function(){ return stub('dyn'); },
  stHist: function(){ return stub('hist'); },
  stWorkers: function(){ return stub('workers'); },
  stEcon: function(){ return stub('econ'); },
  stRoutes: function(){ return stub('routes'); },
  visionStatePaint: function(){ return Promise.resolve(); },
  routesPaint: function(){ return Promise.resolve(); },
  bkGroupsRender: function(){},
};
const names = Object.keys(sandbox);
const mod = new Function(...names, input.helpers + '\n' + input.vsettings + '\n'
  + input.stkeys + '\nreturn {vSettings: vSettings};')(...Object.values(sandbox));
function baseFix(){ return {
  '/api/app-config': {api_proxy: '', ui_port: 39765},
  '/api/reply-config': {},
  '/api/keys': {ok: true, keys: [{id: 'k1', label: '主 Key', mask: 'sk-fa…abcd',
    primary: true, provider: 'deepseek', provider_label: 'DeepSeek', base_url: ''}]},
  '/api/agent-status': {ok: true, ready: true},
}; }
async function runFor(patch){
  FIX = Object.assign(baseFix(), patch || {});
  await mod.vSettings();
  return view.html;
}
const LABELS = {ok: true, labels: {zhipu: '智谱', deepseek: 'DeepSeek',
  kimi: 'Kimi 月之暗面', openai: 'OpenAI', grok: 'xAI Grok', gemini: 'Gemini',
  opencode: 'OpenCode（Go / Go Plus / Go Teams）', commandcode: 'CommandCode'}};
const out = {};
(async () => {
  out.absent = await runFor({});
  out.empty = await runFor({'/api/agent-status': {ok: true, ready: true, env_keys: []}});
  out.two = await runFor({'/api/agent-status': {ok: true, ready: true,
                          env_keys: ['deepseek', 'kimi']},
                          '/api/provider-labels': LABELS});
  out.nolabels = await runFor({'/api/agent-status': {ok: true, ready: true,
                               env_keys: ['deepseek']},
                               '/api/provider-labels': {}});
  process.stdout.write(JSON.stringify(out));
})().catch(e => { process.stdout.write(JSON.stringify({fatal: String(e && e.stack || e)})); });
"""


def page_blocks(ui_path):
    """从管理台页面源码抽出 esc / vSettings 区块 / stKeys 区块（照
    _smoke_ws_status.py 的做法；通用换行读取，node 拿到 LF）。
    WP-36：工作区那份是「外链标签」形态，经 _ui_page 取单文件形态再抠。"""
    src = _ui_page.ui_source(os.path.dirname(ui_path))
    m = re.search(r"<script>(.*)</script>", src, re.S)
    if not m:
        raise SystemExit("页面里找不到 <script> 块：%s" % ui_path)
    page = m.group(1)

    def find(pat, what):
        mm = re.search(pat, page, re.M)
        if not mm:
            raise SystemExit("页面脚本里找不到 %s（%s）" % (what, ui_path))
        return mm

    esc_line = find(r"^function esc\(s\)\{.*$", "esc").group(0)
    vs = find(r"^async function vSettings\(\)\{", "vSettings")
    sk = find(r"^function stKeys\(c,keysL", "stKeys")
    lean = find(r"^function stLean\(", "stLean")
    return {"helpers": esc_line,
            "vsettings": page[vs.start():sk.start()].rstrip() + "\n",
            "stkeys": page[sk.start():lean.start()].rstrip() + "\n"}


def run_node_harness(blocks):
    if not shutil.which("node"):
        return {"fatal": "node 不在 PATH"}
    jf = os.path.join(_TMP, "defchain_harness.js")
    with open(jf, "w", encoding="utf-8", newline="\n") as f:
        f.write(HARNESS_JS)
    inp = os.path.join(_TMP, "defchain_harness_in.json")
    with open(inp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(blocks, f, ensure_ascii=False)
    try:
        r = subprocess.run(["node", jf, inp], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120)
    except subprocess.TimeoutExpired:
        return {"fatal": "node 超时"}
    out = (r.stdout or "").strip()
    if not out:
        return {"fatal": "node 无输出: " + (r.stderr or "")[:300]}
    try:
        return json.loads(out.splitlines()[-1])
    except ValueError:
        return {"fatal": "node 输出不是 JSON: " + out[:300]}


# 与基线做渲染对照时的归一化：同一张密钥卡里的说明文字按派单第五节改了
# （去掉型号名举例），整卡逐字节相同不可能成立——把两边的说明句各自换成
# 占位符后再比，其余任何字节差异（提示行的插入、空白、结构）照样能抓住
DESC_OLD = ("预制供应商（OpenAI 兼容）：智谱、DeepSeek（deepseek-chat / deepseek-reasoner）、"
            "Kimi（moonshot-v1-8k…）、OpenAI（gpt-4o 等）、Grok（grok-2 等）、"
            "Gemini（gemini-2.0-flash 等）、自定义（填 Base URL，禁止内网地址）、"
            "OpenCode（Go/Go Plus/Go Teams 三套餐共用一套配置；Base URL 留空）、"
            "CommandCode（commandcode.ai，模型 ID 带厂商前缀如 deepseek/deepseek-v4-flash）。")
DESC_NEW = ("预制供应商（OpenAI 兼容）：智谱、DeepSeek、Kimi、OpenAI、Grok、Gemini、"
            "自定义（填 Base URL，禁止内网地址）、"
            "OpenCode（Go/Go Plus/Go Teams 三套餐共用一套配置；Base URL 留空）、"
            "CommandCode（commandcode.ai，模型 ID 带厂商前缀）。")
DESC_PLACEHOLDER = "[说明文字（按 WP-27b 归一化）]"


def normalize_desc(h):
    return (h or "").replace(DESC_OLD, DESC_PLACEHOLDER).replace(
        DESC_NEW, DESC_PLACEHOLDER)


def t_c11(scripts_dir, base_dir, chk):
    try:
        nr = run_node_harness(page_blocks(os.path.join(scripts_dir, "qq_admin_ui.py")))
    except SystemExit as e:
        chk("C11-0 密钥页脚本能跑起来（node 沙箱）", False, str(e))
        return
    if "fatal" in nr:
        chk("C11-0 密钥页脚本能跑起来（node 沙箱）", False, nr["fatal"])
        return
    h_abs = nr.get("absent", "")
    h_emp = nr.get("empty", "")
    h_two = nr.get("two", "")
    h_nol = nr.get("nolabels", "")

    def no_hit(h):
        return not any(f in (h or "") for f in FRAGS_ENV)

    chk("C11-1 env_keys 字段不存在（老版本大脑）：页面不出现「来自环境变量」提示",
        no_hit(h_abs) and h_abs != "", repr(h_abs)[:160])
    chk("C11-2 env_keys 为空列表：页面不出现提示", no_hit(h_emp) and h_emp != "",
        repr(h_emp)[:160])
    chk("C11-3 env_keys 非空：出现提示行，供应商显示名与重启提示都在",
        all(f in h_two for f in FRAGS_ENV) and "DeepSeek" in h_two
        and "Kimi 月之暗面" in h_two, repr(h_two[-300:])[:200])
    chk("C11-4 页面渲染结果不含密钥的值",
        FAKE_ENV_DS not in h_two and FAKE_ENV_KIMI not in h_two
        and FAKE_ENV_AN not in h_two, "leak?")
    chk("C11-5 labels 接口不在时提示显示供应商名字本身（同源取数兜底）",
        "deepseek" in h_nol and FRAGS_ENV[2] in h_nol and FAKE_ENV_DS not in h_nol,
        repr(h_nol[-200:])[:160])
    if base_dir:
        try:
            nr0 = run_node_harness(page_blocks(os.path.join(base_dir, "qq_admin_ui.py")))
        except SystemExit as e:
            chk("C11-6 基线页面能跑起来", False, str(e))
            return
        if "fatal" in nr0:
            chk("C11-6 基线页面能跑起来", False, nr0["fatal"])
            return
        chk("C11-7 env_keys 字段不存在：页面 HTML 与基线逐字节相同（说明句按上文口径归一化；带 --base 才跑）",
            normalize_desc(h_abs) == normalize_desc(nr0.get("absent"))
            and h_abs != "",
            "len=%d vs %d" % (len(h_abs), len(nr0.get("absent", ""))))
        chk("C11-8 env_keys 为空列表：页面 HTML 与基线逐字节相同（说明句归一化；带 --base 才跑）",
            normalize_desc(h_emp) == normalize_desc(nr0.get("empty"))
            and h_emp != "",
            "len=%d vs %d" % (len(h_emp), len(nr0.get("empty", ""))))


def t_c12(scripts_dir, chk):
    p = os.path.join(scripts_dir, "qq_admin_ui.py")
    # WP-36：说明文字两句都在页面脚本里（已抽到 assets/ui-page.js），取单文件形态
    src = _ui_page.ui_source(os.path.dirname(p))
    lines = [ln for ln in src.splitlines() if "预制供应商（OpenAI 兼容）" in ln]
    hits = [f for f in FRAGS_MODEL if len(lines) == 1 and f in lines[0]]
    chk("C12a 密钥页说明文字不再出现任何型号名举例",
        len(lines) == 1 and not hits,
        ("找到 %d 行" % len(lines)) if len(lines) != 1
        else ("残留型号名：%s" % "；".join(hits) or "无"))
    n_guide = sum("模型链已预置两家默认模型" in ln for ln in src.splitlines())
    chk("C12b 新手引导「模型链已预置两家默认模型」那句文字未动", n_guide == 1,
        "出现 %d 次" % n_guide)
    m = re.search(r"<script>(.*)</script>", src, re.S)
    page = m.group(1) if m else ""
    chk("C12c 页面上有 Anthropic（WP-27a 起密钥页的供应商下拉里有这一家）",
        "anthropic" in page.lower(), "页面脚本里没有 anthropic 字样")


# ---------------------------------------------------------------- 变异
MUTATIONS = {
    "M1": {
        # 主密钥是智谱时也返回绑定主密钥条目的链：去掉 zhipu/custom 守卫、
        # 没登记的供应商也借 DeepSeek 的表
        "files": [("qq_bot_agent.py",
                   "        models = C.PROVIDER_DEFAULT_MODELS.get(prov)",
                   "        models = C.PROVIDER_DEFAULT_MODELS.get(prov) or C.PROVIDER_DEFAULT_MODELS.get(\"deepseek\")  # MUT M1"),
                  ("qq_bot_agent.py",
                   "        if prov in (\"zhipu\", \"custom\") or not models:",
                   "        if not models:  # MUT M1")],
        "expect": ["C2a", "C2b", "C2c", "C4b", "C7b-0", "C7b-3"],
    },
    "M2": {
        # 链非空时也走默认链（链文件里有条目也覆盖）
        "files": [("qq_bot_agent.py",
                   "    if not isinstance(models, list) or not models:\n"
                   "        # 链空/文件缺 → 默认链（跟主 Key 供应商走，WP-27b）；主 Key 是智谱\n"
                   "        # 或没有主 Key 条目时与旧的 list(FALLBACK_CHAIN) 逐字相同\n"
                   "        models = default_chain()",
                   "    if True:  # MUT M2：链非空时也走默认链\n        models = default_chain()")],
        # C6b（缺失 Key 跳过）在此变异下平凡成立——文件内容被整体无视时
        # 「k_gone 不在候选里」照样为真；分辨力在 C6a（整张期望表）上
        "expect": ["C6a", "C6c"],
    },
    "M3": {
        # 默认链条目写成字符串（不绑定主密钥条目）
        "files": [("qq_bot_agent.py",
                   "        return [{\"model\": m, \"key\": str(ent.get(\"id\", \"\")).strip()}\n"
                   "                for m in models]",
                   "        return [str(m) for m in models]  # MUT M3：默认链条目不绑定主密钥条目")],
        # C7b-2（冷却键对齐）在字符串条目世界里自洽（字符串条目两边都记
        # "main:model"），抓不住这条变异；分辨力在不绑主 Key 的 C3/C7 上
        "expect": ["C3a", "C3b", "C3c", "C4a", "C7a", "C7c", "C7b-1"],
    },
    "M4": {
        # env_key 不去首尾空白、不做可打印 ASCII 校验
        "files": [("qq_common.py",
                   "        val = val.strip()\n"
                   "        if val and all(0x20 <= ord(ch) <= 0x7E for ch in val):\n"
                   "            return val",
                   "        if val:  # MUT M4：不去空白、不校验字符\n            return val")],
        "expect": ["C8c", "C8d"],
    },
    "M5": {
        # glm_key 里环境变量的优先级被挪到 primary 条目（与同供应商首个）之后
        "files": [("qq_bot_agent.py",
                   "    env = C.env_key(provider)\n    if env:\n        return env\n    data = load_json_const(API_KEYS_PATH, {})",
                   "    data = load_json_const(API_KEYS_PATH, {})  # MUT M5"),
                  ("qq_bot_agent.py",
                   "    return read_const(API_KEY_PATH) if provider == \"zhipu\" else \"\"",
                   "    env = C.env_key(provider)\n    if env:\n        return env  # MUT M5\n    return read_const(API_KEY_PATH) if provider == \"zhipu\" else \"\"")],
        "expect": ["C9a", "C9b"],
    },
    "M6": {
        # /admin/status 的 env_keys 里带上了密钥值
        "files": [("qq_bot_agent.py",
                   "            snap[\"env_keys\"] = [p for p in C.API_PROVIDERS if C.env_key(p)]",
                   "            snap[\"env_keys\"] = ([p for p in C.API_PROVIDERS if C.env_key(p)]\n"
                   "                                + [C.env_key(p) for p in C.API_PROVIDERS if C.env_key(p)])  # MUT M6")],
        "expect": ["C10a", "C10b"],
    },
    "M7": {
        # reload_chain 的空链分支不取 default_chain()（回到旧的不动手行为）
        "files": [("qq_bot_agent.py",
                   "            else:\n"
                   "                # 文件缺失/没有有效条目：取默认链（WP-27b）。此前这一支不动\n"
                   "                # self.chain——默认链开始跟主 Key 走之后，用户换了主 Key 而\n"
                   "                # 链文件仍为空时，运行态链要跟着变（「立即使用」的锁定按\n"
                   "                # RT.chain 条目的冷却键算，与实际候选对不上）；链里有条目时\n"
                   "                # 仍走上面的分支，行为不变\n"
                   "                self.chain = default_chain()",
                   "            else:\n                pass  # MUT M7：空链分支不取默认链")],
        "expect": ["C7b-1", "C7b-3"],
    },
    "M8": {
        # Runtime.__init__ 的初始链不取默认链：导入那一刻 RT.chain 退回智谱链，
        # 要等启动流程里的 reload_chain() 才改对（主会话 12-16 查出过一次同类
        # 问题：default_chain 读的路径常量定义在后面，导入时抛的 NameError
        # 被兜底吞掉——所以这条断言必须在子进程里、import 那一刻验）
        "files": [("qq_bot_agent.py",
                   "        # 主 Key 是智谱或没有主 Key 条目时与旧的 list(FALLBACK_CHAIN) 逐字相同\n"
                   "        self.chain = default_chain()",
                   "        self.chain = list(FALLBACK_CHAIN)  # MUT M8")],
        "expect": ["C13"],
    },
    "M9": {
        # default_chain 不再对 provider 做归一：密钥池里手写成大写 / 带空白的
        # 供应商认不出来，退回智谱链
        "files": [("qq_bot_agent.py",
                   "        prov = str(ent.get(\"provider\") or \"zhipu\").strip().lower()",
                   "        prov = str(ent.get(\"provider\") or \"zhipu\")  # MUT M9")],
        "expect": ["C3e"],
    },
    "M10": {
        # env_key 不再对 provider 做归一
        "files": [("qq_common.py",
                   "    names = PROVIDER_KEY_ENV.get(str(provider or \"\").strip().lower())",
                   "    names = PROVIDER_KEY_ENV.get(str(provider or \"\"))  # MUT M10")],
        "expect": ["C8i"],
    },
    "M11": {
        # 回退分支返回共享的 FALLBACK_CHAIN（调用方改返回值会污染常量）
        "files": [("qq_bot_agent.py",
                   "        if not isinstance(ent, dict):\n"
                   "            return list(FALLBACK_CHAIN)",
                   "        if not isinstance(ent, dict):\n"
                   "            return FALLBACK_CHAIN  # MUT M11")],
        "expect": ["C1c"],
    },
    "M12": {
        # glm_key 的旧文件回退不再只限智谱：智谱的 Key 会被发往别家的接口
        "files": [("qq_bot_agent.py",
                   "    return read_const(API_KEY_PATH) if provider == \"zhipu\" else \"\"",
                   "    return read_const(API_KEY_PATH)  # MUT M12：旧文件回退不再只限智谱")],
        "expect": ["C9g"],
    },
}


def run_suite(base_dir=""):
    results = []

    def chk(name, cond, extra=""):
        results.append((name, bool(cond), str(extra)))

    env_clear_all()
    try:
        cases = [t_c1, t_c2, t_c3, t_c4, t_c5, t_c6, t_c7, t_c7b, t_c8, t_c9,
                 t_c10,
                 lambda c: t_c11(SCRIPTS, base_dir, c),
                 lambda c: t_c12(SCRIPTS, c),
                 t_c13]
        for fn in cases:
            try:
                fn(chk)
            except Exception as e:  # 单个用例崩了不拖垮整套
                chk("%s 用例执行抛异常" % getattr(fn, "__name__", "case"), False,
                    repr(e)[:200])
    finally:
        env_restore()
    return results


def run_child(scripts_dir, timeout=300):
    """在子进程里对另一份 scripts 跑全套断言，回 (PASS 行数, FAIL 名单, 原始输出)。"""
    r = subprocess.run([sys.executable, os.path.abspath(__file__),
                        "--scripts", scripts_dir],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout,
                       env=os.environ.copy())
    passes, fails = 0, []
    for ln in (r.stdout or "").splitlines():
        if ln.startswith("PASS "):
            passes += 1
        elif ln.startswith("FAIL "):
            fails.append(ln[5:])
    return passes, fails, (r.stdout or ""), (r.stderr or "")


def main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 M1..M12）" % args.mutate)
            return 2
        dst = os.path.join(_TMP, "mut_%s" % args.mutate)
        shutil.copytree(SCRIPTS, dst)
        for fname, old, new in mut["files"]:
            p = os.path.join(dst, fname)
            # 通用换行读写：锚点片段按 \n 匹配；变异副本是临时产物，统一 LF
            s = io.open(p, "r", encoding="utf-8").read()
            n = s.count(old)
            if n != 1:
                # 锚点必须全文唯一：找不到或出现多次都不算「变异已应用」
                print("FAIL 变异%s 应用失败：锚点在 %s 里出现 %d 次（要求恰好 1 次）"
                      % (args.mutate, fname, n))
                return 2
            s = s.replace(old, new, 1)
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(s)
        try:
            passes, fails, _out, err = run_child(dst)
        except subprocess.TimeoutExpired:
            print("FAIL 变异%s 子进程超时" % args.mutate)
            return 2
        if not passes and not fails:
            print("FAIL 变异%s 子进程没产出断言行：%s" % (args.mutate, err[-300:]))
            return 2
        red_ids = {f.split(" ", 1)[0] for f in fails}
        caught = [e for e in mut["expect"] if e in red_ids]
        missed = [e for e in mut["expect"] if e not in caught]
        print("REDLIST 变异%s：%s" % (args.mutate, "；".join(fails)[:600]))
        if missed:
            print("FAIL 变异%s 逃逸：%s（红条数=%d）"
                  % (args.mutate, "，".join(missed), len(fails)))
            return 1
        print("PASS 变异%s 被捕获（%s）；红条数=%d"
              % (args.mutate, "，".join(caught), len(fails)))
        return 0

    passed, fails = 0, []
    for name, cond, extra in run_suite(base_dir=args.base):
        print(("PASS " if cond else "FAIL ") + name
              + ((" | " + extra)[:200] if (extra and not cond) else ""))
        if cond:
            passed += 1
        else:
            fails.append(name)

    if args.base:
        try:
            bpass, bfails, bout, berr = run_child(args.base)
        except subprocess.TimeoutExpired:
            print("FAIL 基线子进程超时")
            bpass, bfails = 0, ["基线子进程超时"]
        if not bpass and not bfails:
            print("FAIL 基线子进程没产出断言行：%s" % berr[-300:])
            bfails = ["基线子进程没产出断言行"]
        for f in bfails:
            print("FAIL[base] %.200s" % f)
        print("SUMMARY 基线(旧代码)：红 %d 条 / 共 %d 条；新代码：PASS %d / FAIL %d"
              % (len(bfails), len(bfails) + bpass, passed, len(fails)))
    else:
        print("SUMMARY PASS %d / FAIL %d" % (passed, len(fails)))
    return 0 if not fails else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        env_restore()
        # 收尾先把 agent 在 import 时挂上的 usage_log FileHandler 关掉
        # （句柄在本进程手里，不关 rmtree 删不动 usage_log.jsonl）
        import logging as _logging
        for _h in list(_logging.getLogger("usage").handlers):
            try:
                _h.close()
            except Exception:
                pass
        _logging.getLogger("usage").handlers.clear()
        shutil.rmtree(_TMP, ignore_errors=True)
    sys.exit(code)
