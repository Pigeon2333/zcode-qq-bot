# -*- coding: utf-8 -*-
"""冒烟：评测隔离修复（16.5，随 WP-11 一起做）——eval_run/eval_common 不再把
生产数据导进评测结果。

场景对应（派单 S14 / S15 与派单步骤 5 的「隔离生效证明」）：
  S14 不设 QQBOT_DATA_DIR 直接调 EC.setup_agent_isolation() → 自动指到评测
      隔离目录 <系统临时目录>/qqbot_eval_iso_<时间戳>_<pid>/（不在 eval/ 顶层
      留东西）；该目录里有 reply_config / app_config / model_chain / personas /
      styles / group_whitelist / botloop_verdicts；没有 api_keys / token /
      ui_token / private_config / mcp（也不含 bilibili_cookies / zhipu_api_key /
      memory/）；memory_stream.jsonl 是空文件、evolved.json 是 {}；
      调用方已设 QQBOT_DATA_DIR 时不动它。
  S15 隔离目录全量扫文件名：不含任何密钥/令牌文件；再全文扫一遍内容：
      生产记忆标记与假密钥串零出现。
  步骤5 走 --dry --dump 的同一条路径（eval_run.build_msg + _NullDaemon +
      A.build_messages）对一个合成消息导出 system：断言不含「长期记忆」段、
      不含任何生产记忆文本（假生产目录里埋了标记词）。

隔离：本测试自己也是全隔离——HOME/USERPROFILE 指到一次性假主目录（假生产
数据都在里面，与真实 ~/.zcode-qq-bot 无关），QQBOT_DATA_DIR 由被测的
setup_agent_isolation 自己设置；跑完删全部临时目录。
用法：python BOT_REPORTS/_smoke_eval_isolation.py
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "eval"))
sys.path.insert(0, str(ROOT / "plugins" / "qq-bot" / "scripts"))

# 真实主目录先记下来（后面 USERPROFILE 会被指到假主目录）——生产配置的
# 只读结构断言用；读到的值只放内存变量，不进任何输出。
_REAL_HOME = pathlib.Path(os.path.expanduser("~"))

# 假主目录（必须在 import eval_common 之前生效：EVAL_DIR 由 Path.home() 算出）
_FAKE_HOME = tempfile.mkdtemp(prefix="qqbot_evaliso_home_")
os.environ["USERPROFILE"] = _FAKE_HOME
os.environ["HOME"] = _FAKE_HOME
os.environ.pop("QQBOT_DATA_DIR", None)

# 假生产数据目录：白名单配置（含合成密钥样字段，验证逐字段置空）+ 记忆/
# 自进化标记 + 一批假密钥/隐私文件
_PROD = pathlib.Path(_FAKE_HOME) / ".zcode-qq-bot"
(_PROD / "personas").mkdir(parents=True, exist_ok=True)
(_PROD / "styles").mkdir(parents=True, exist_ok=True)
(_PROD / "memory").mkdir(parents=True, exist_ok=True)
_MEM_MARKER = "生产记忆标记张三在青岛的房子"
import random as _random  # noqa: E402
_SYNTH_KEY = "".join(_random.choice("abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789")
                     for _ in range(32))
_SYNTH_REPLY = {"voice": {"zhipu_key": _SYNTH_KEY, "enabled": True},
                "models": [{"name": "m1", "key": "k1"}],
                "owner_auth_code_enabled": True,
                "keywords": ["天气"]}
for name, data in (
    ("reply_config.json", _SYNTH_REPLY),
    ("app_config.json", {"owner_qq": "", "update_token": ""}),
    ("model_chain.json", {}),
    ("group_whitelist.json", {}),
    ("botloop_verdicts.json", {}),
    ("api_keys.json", {"key": "sk-test-secret"}),
    ("token", "fake-token"),
    ("ui_token", "fake-ui-token"),
    ("private_config.json", {"x": 1}),
    ("mcp.json", {"x": 1}),
    ("bilibili_cookies.json", {"x": 1}),
    ("zhipu_api_key", "fake-zhipu-key"),
):
    p = _PROD / name
    p.write_text(json.dumps(data, ensure_ascii=False)
                 if isinstance(data, dict) else str(data), encoding="utf-8")
(_PROD / "personas" / "collection.json").write_text(
    json.dumps({"_active": "测试人设", "_global": "", "测试人设": "你是测试人设。"},
               ensure_ascii=False), encoding="utf-8")
(_PROD / "styles" / "current_style.md").write_text("口语一点。", encoding="utf-8")
(_PROD / "styles" / "evolved.json").write_text(
    json.dumps({"测试人设": {"enabled": True, "notes": [{"ts": 1, "note": "旧观察"}]}},
               ensure_ascii=False), encoding="utf-8")
(_PROD / "memory" / "inner.txt").write_text("memory/ 目录里的东西", encoding="utf-8")
(_PROD / "memory_stream.jsonl").write_text(
    json.dumps({"ts": 1, "scope": "contact", "id": "10001", "text": _MEM_MARKER},
               ensure_ascii=False) + "\n", encoding="utf-8")

import eval_common as EC  # noqa: E402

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


_SECRET_NAMES = {"api_keys.json", "token", "ui_token", "private_config.json",
                 "mcp.json", "bilibili_cookies.json", "zhipu_api_key"}
_WANT_NAMES = {"reply_config.json", "app_config.json", "model_chain.json",
               "group_whitelist.json", "botloop_verdicts.json"}
_ISO_DIR = None      # setup_agent_isolation 自建的隔离目录（精确路径收尾删）
_CALLER_DIR = None   # S14 调用方用例临时建的目录（精确路径收尾删）


def main():
    global _ISO_DIR, _CALLER_DIR
    # ---- S14 自动隔离 ------------------------------------------------------
    iso = EC.setup_agent_isolation()
    _ISO_DIR = str(iso) if iso else None
    chk("S14 未设 QQBOT_DATA_DIR 时 setup 自动设置并返回隔离目录",
        iso is not None and os.environ.get("QQBOT_DATA_DIR") == str(iso),
        iso)
    ip = pathlib.Path(str(iso))
    chk("S14 隔离目录在系统临时目录下、名字以 qqbot_eval_iso_ 开头",
        ip.parent == pathlib.Path(tempfile.gettempdir())
        and ip.name.startswith("qqbot_eval_iso_"), ip)
    chk("S14 隔离目录不在 ~/.zcode-qq-bot/eval/ 下（评测不往 eval/ 顶层留东西）",
        EC.EVAL_DIR not in ip.parents, ip)
    chk("S14 白名单配置都在（reply_config/app_config/model_chain/group_whitelist/botloop_verdicts）",
        all((ip / n).is_file() for n in _WANT_NAMES),
        [n for n in _WANT_NAMES if not (ip / n).is_file()])
    chk("S14 personas/ 与 styles/ 复制到位",
        (ip / "personas" / "collection.json").is_file()
        and (ip / "styles" / "current_style.md").is_file())
    with open(ip / "memory_stream.jsonl", "rb") as f:
        chk("S14 memory_stream.jsonl 是空文件", f.read() == b"")
    chk("S14 evolved.json 是 {}（styles/ 下，生产观察不进隔离目录）",
        json.loads((ip / "styles" / "evolved.json").read_text(encoding="utf-8")) == {})

    # ---- S15 全量扫描：文件名 + 内容 ---------------------------------------
    all_names = sorted(p.name for p in ip.rglob("*") if p.is_file())
    chk("S15 全量扫文件名：不含任何密钥/令牌文件",
        not (set(all_names) & _SECRET_NAMES),
        sorted(set(all_names) & _SECRET_NAMES))
    chk("S15 memory/ 目录不进隔离目录", not (ip / "memory").exists())
    leaked = []
    for p in ip.rglob("*"):
        if p.is_file():
            try:
                t = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "张三" in t or "青岛" in t or "sk-test-secret" in t or "旧观察" in t:
                leaked.append(p.name)
    chk("S15 全文扫描：生产记忆/自进化/假密钥内容零出现", not leaked, leaked)

    # ---- I5（裁决 2026-11-30）：按字段防密钥，不按文件名防 ------------------
    with open(ip / "reply_config.json", encoding="utf-8") as f:
        scrubbed = json.load(f)
    chk("I5-① 合成配置逐字段置空：voice.zhipu_key → 空串（enabled 原样）",
        scrubbed.get("voice", {}).get("zhipu_key") == ""
        and scrubbed.get("voice", {}).get("enabled") is True,
        scrubbed.get("voice"))
    chk("I5-① 短编号/开关/关键词不受影响（models[0].key=k1、开关 True、keywords 原样）",
        scrubbed.get("models", [{}])[0].get("key") == "k1"
        and scrubbed.get("owner_auth_code_enabled") is True
        and scrubbed.get("keywords") == ["天气"],
        (scrubbed.get("models"), scrubbed.get("owner_auth_code_enabled"),
         scrubbed.get("keywords")))

    def _count_secretish(obj):
        """自数「键名像密钥且值是 ≥16 字符串」的字段数（不打印任何值）。"""
        n = 0
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, str) and len(v) >= 16 \
                        and EC._SECRET_KEY_RE.search(str(k)):
                    n += 1
                else:
                    n += _count_secretish(v)
        elif isinstance(obj, list):
            for v in obj:
                n += _count_secretish(v)
        return n

    def _find_secretish(obj):
        """取第一个密钥样长值（只在内存里比对，绝不打印）。"""
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, str) and len(v) >= 16 \
                        and EC._SECRET_KEY_RE.search(str(k)):
                    return v
                r = _find_secretish(v)
                if r is not None:
                    return r
        elif isinstance(obj, list):
            for v in obj:
                r = _find_secretish(v)
                if r is not None:
                    return r
        return None

    real_cfg_path = _REAL_HOME / ".zcode-qq-bot" / "reply_config.json"
    if real_cfg_path.is_file():
        real_cfg = json.loads(real_cfg_path.read_text(encoding="utf-8"))
        chk("I5-② 真实生产 reply_config（只读结构断言）：scrub 后密钥样长值字段数=0",
            _count_secretish(EC.scrub_secrets(
                json.loads(json.dumps(real_cfg)))) == 0)
        _secret_val = _find_secretish(real_cfg)
        if _secret_val:
            hits = 0
            for p in ip.rglob("*"):
                if p.is_file():
                    try:
                        hits += p.read_bytes().count(_secret_val.encode("utf-8"))
                    except OSError:
                        pass
            chk("I5-③ 隔离目录全文扫描：生产密钥值 0 次出现（值不打印）",
                hits == 0, "hits=%d" % hits)
        else:
            chk("I5-③ 生产配置当前无 ≥16 密钥样字段（按空集通过）", True)
    else:
        chk("I5-②③ 真实生产 reply_config 不存在（跳过真实配置断言）", True)

    # ---- S14 调用方已设 QQBOT_DATA_DIR → 不动它 -----------------------------
    caller_dir = tempfile.mkdtemp(prefix="qqbot_evaliso_caller_")
    _CALLER_DIR = caller_dir
    before = sorted(str(p) for p in pathlib.Path(caller_dir).rglob("*"))
    os.environ["QQBOT_DATA_DIR"] = caller_dir
    chk("S14 调用方已设 QQBOT_DATA_DIR → 返回 None、目录原样",
        EC.setup_agent_isolation() is None
        and os.environ["QQBOT_DATA_DIR"] == caller_dir
        and sorted(str(p) for p in pathlib.Path(caller_dir).rglob("*")) == before)

    # ---- 步骤5：--dry --dump 同一条路径导出 system，生产记忆不得出现 ---------
    import eval_run as ER  # noqa: E402
    import qq_bot_agent as A  # noqa: E402

    # 与 eval_run main() 相同的关生产副作用口径
    A.log_usage = lambda *x, **k: None
    scen = {"id": "s001", "source": "ctx", "chat_type": "private",
            "chat_id": "10001", "chat_name": "10001",
            "trigger": "chat_random",
            "msg": {"text": "在吗？", "sender_id": "10001", "sender_name": "小明",
                    "reply_text": "", "has_reply": False},
            "history": [], "expect": {"speak": "yes"}}
    msg = ER.build_msg(scen)
    if hasattr(A, "_TOPIC_LAST"):
        A._TOPIC_LAST.clear()
    try:
        ctx_k = 99
        if A.lean_ctx_on():
            cands = A._chain_candidates()
            ctx_k = cands[0][3] if cands else 32
    except Exception:
        ctx_k = 99
    messages, _persona = A.build_messages(ER._NullDaemon(scen), msg, ctx_k=ctx_k)
    system = messages[0]["content"]
    chk("步骤5 build_messages（--dry --dump 同一路径）导出 system 成功",
        isinstance(system, str) and len(system) > 200, len(system))
    mem_lines = [ln for ln in system.splitlines()
                 if ln.startswith("## 长期记忆") or ln.startswith("### 关于")]
    chk("步骤5 导出不含「## 长期记忆」段（隔离目录记忆为空 → 不注入）",
        not mem_lines, mem_lines[:1])
    chk("步骤5 导出不含任何生产记忆文本（标记词张三/青岛）",
        "张三" not in system and "青岛" not in system)
    chk("步骤5 生产记忆标记也没从 evolved/styles 漏进来",
        "旧观察" not in system and "sk-test-secret" not in system)

    print("\n%d 项检查，%d 项失败" % (n_pass, len(fails)))
    return 1 if fails else 0


def _cleanup():
    import qq_bot_agent as _A
    try:
        for _h in list(_A._usage_log.handlers):
            _h.close()
            _A._usage_log.removeHandler(_h)
    except Exception:
        pass
    shutil.rmtree(_FAKE_HOME, ignore_errors=True)
    # 只按精确路径删本测试自己建的三处临时目录（QQBOT_DATA_DIR 在用例中途
    # 被改指过，不能按环境变量删——那正是上次漏删隔离目录的原因）
    for d in (_FAKE_HOME, _ISO_DIR, _CALLER_DIR):
        if d and str(d).startswith(tempfile.gettempdir()):
            shutil.rmtree(str(d), ignore_errors=True)
    os.environ.pop("QQBOT_DATA_DIR", None)


if __name__ == "__main__":
    try:
        code = main()
    finally:
        _cleanup()
    sys.exit(code)
