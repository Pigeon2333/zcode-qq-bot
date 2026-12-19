# -*- coding: utf-8 -*-
"""提示词预算设置卡·收敛终态冒烟（离线：不起进程、不连端口、不写用户数据目录）。

0.5.25 设置收敛：「提示词预算（实验）」卡片从界面整体撤掉（三个开关＋「带几条
历史」输入＋说明行全删），GET 默认值表与 POST 白名单里四个键一并去掉（带旧键的
POST 不落盘、不报错）。原来看「开着时界面怎样」的用例（默认态/全开态/整数夹取/
与 text_img 同存互不覆盖/页面控件断言）随卡片撤除于 2026-12-02 删除，本文件改为
钉收敛后的终态：
  1 GET：缺键时四个键不再出现在返回里（接口不再回显）；缺键时不动磁盘。
  2 POST：带旧键（含坏值）→ 不落盘、不报错；既有键（burst/text_img）读写不受影响。
  3 页面（node 沙箱）：stDyn 渲染不再出现卡片任何文字；「动态上下文预算」开关
    原样还在、div 闭合平衡；Python 源码里四个键名零残留。

隔离方式：import 被测模块前把 QQBOT_DATA_DIR 指到 tempfile.mkdtemp()（照
_smoke_uifix2 的做法）；服务端处理器用 UiHandler.__new__ 直接调（GET/POST 断言
都走真函数，不只查源码字符串）；页面脚本在 node 里跑（照 _smoke_settings_tabs
的做法）。跑完删临时目录。

用法：python BOT_REPORTS/_smoke_promptbudget_ui.py
"""
import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="qqbot_promptbudget_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
SRC = SCRIPTS / "qq_admin_ui.py"
sys.path.insert(0, str(SCRIPTS))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_admin_ui as U  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）

fails = []


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra)[:180] if extra else ""))
    if not cond:
        fails.append(name)


@contextlib.contextmanager
def patched(obj, **names):
    old = {k: getattr(obj, k) for k in names}
    for k, v in names.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


def ui_call(method, path, bodyq=None):
    """进程内直调 UiHandler（照 _smoke_uifix2 的写法），不起服务。"""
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


OLD_KEYS = ("prompt_hard_rules_compact", "prompt_dedupe_legacy_tags",
            "gate_v2_lean_history", "gate_v2_hist_lines")
RC = pathlib.Path(_TMP) / "reply_config.json"


def get_cfg():
    with patched(U, REPLY_CONFIG_PATH=str(RC)):
        return ui_call("do_GET", "/api/reply-config")[0][1]


def post_cfg(body):
    with patched(U, REPLY_CONFIG_PATH=str(RC)):
        return ui_call("do_POST", "/api/reply-config", body)


def disk_cfg():
    return json.loads(RC.read_text(encoding="utf-8")) if RC.is_file() else {}


# ----------------------------------------------------------- 1 GET：键不再回显
def t_get_missing():
    RC.unlink(missing_ok=True)
    code = ui_call("do_GET", "/api/reply-config")[0][0]
    g = get_cfg()
    chk("1a GET 本身照常 200（接口活着）", code == 200, code)
    chk("1b 缺键：四个旧键都不在 GET 返回里",
        all(k not in g for k in OLD_KEYS), {k: g.get(k, "<缺>") for k in OLD_KEYS})
    chk("1c 缺键时不动磁盘（没有凭空写出配置文件）", not RC.exists(), str(RC))


# ----------------------------------------------------------- 2 POST：旧键不落盘不报错
def t_post_legacy():
    RC.unlink(missing_ok=True)
    body = {"prompt_hard_rules_compact": True, "prompt_dedupe_legacy_tags": True,
            "gate_v2_lean_history": True, "gate_v2_hist_lines": 9}
    r = post_cfg(body)
    chk("2a 带全部旧键的 POST → 200 ok（不报错）",
        bool(r) and r[0][0] == 200 and r[0][1].get("ok") is True, r[:1])
    chk("2b GET 读回没有这些键", all(k not in get_cfg() for k in OLD_KEYS),
        {k: get_cfg().get(k, "<缺>") for k in OLD_KEYS})
    chk("2c 磁盘同样没有这些键（不落盘）",
        all(k not in disk_cfg() for k in OLD_KEYS), disk_cfg())

    # 坏值同样安静：不落盘、不报错
    RC.unlink(missing_ok=True)
    r2 = post_cfg({"gate_v2_hist_lines": "abc", "prompt_hard_rules_compact": "yes"})
    chk("2d 旧键坏值（字符串）POST → 200 ok（不报错）",
        bool(r2) and r2[0][0] == 200 and r2[0][1].get("ok") is True, r2[:1])
    chk("2e 坏值也不落盘", not RC.exists() or all(
        k not in disk_cfg() for k in OLD_KEYS), disk_cfg())


# ----------------------------------------------------------- 3 既有键不受影响
def t_coexist():
    RC.unlink(missing_ok=True)
    r = post_cfg({"burst_merge_enabled": False, "text_img_merge_enabled": False})
    g = get_cfg()
    chk("3a 既有键照常保存：burst/text_img 落盘并读回",
        bool(r) and r[0][0] == 200 and g.get("burst_merge_enabled") is False
        and g.get("text_img_merge_enabled") is False, g)
    r = post_cfg({"burst_merge_enabled": True})
    g = get_cfg()
    chk("3b 再开 burst：读写如常、text_img 不丢",
        g.get("burst_merge_enabled") is True and g.get("text_img_merge_enabled") is False, g)
    chk("3c 全程旧键一个都没被顺带写进去", all(k not in disk_cfg() for k in OLD_KEYS), disk_cfg())


# ----------------------------------------------------------- 4 页面 + 源码零残留
def page_script():
    import _ui_page  # WP-36：页面脚本抽到 assets/ui-page.js，取「单文件形态」再抠
    return re.search(r"<script>(.*?)</script>", _ui_page.ui_source(str(SCRIPTS)), re.S).group(1)


def grab_block(script, start_pat, end_pat):
    a = re.search(start_pat, script, re.M)
    b = re.search(end_pat, script, re.M)
    if not a or not b or b.start() < a.start():
        raise SystemExit("区块定位失败：%s" % start_pat)
    return script[a.start():b.start()].rstrip() + "\n"


HARNESS = r"""
const input = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
const mod = new Function('rv', input.code + '\nreturn stDyn(rv);');
process.stdout.write(JSON.stringify({out: mod({})}));
"""


def t_page(work):
    if not shutil.which("node"):
        chk("4 页面渲染（需要 node）", False, "找不到 node")
        return
    code = grab_block(page_script(), r"^function stDyn\(rv\)\{", r"^function stArchV2\(rv\)\{")
    jf = work / "promptbudget_harness.js"
    jf.write_text(HARNESS, encoding="utf-8")
    inp = work / "promptbudget_input.json"
    inp.write_text(json.dumps({"code": code}, ensure_ascii=False), encoding="utf-8")
    r = subprocess.run(["node", str(jf), str(inp)], capture_output=True, text=True,
                       encoding="utf-8", timeout=120)
    if r.returncode != 0:
        chk("4 页面能在 node 里跑起来", False, (r.stderr or "")[:400])
        return
    try:
        out = json.loads(r.stdout).get("out") or ""
    except ValueError:
        chk("4 页面能在 node 里跑起来", False, (r.stdout or "")[:400])
        return
    chk("4 页面能在 node 里跑起来", True)
    html = out

    # 4a 卡片的一切文字都不再出现
    gone = ["提示词预算（实验）", "精简硬性规则",
            "不再重复教旧标记的写法", "判断该不该回时只带最近几条历史",
            "带几条历史", "这些是实验性开关，关着时和以前完全一样。"]
    left = [t for t in gone if t in html]
    chk("4a 收敛后卡片文字全部消失（%d 段）" % len(gone), not left, left)

    # 4b 原有「动态上下文预算」开关原样还在、保存入口唯一
    chk("4b 「动态上下文预算」开关还在且保存入口不变（恰好一次）",
        "动态上下文预算" in html
        and html.count("dyn_ctx_enabled:this.checked?1:0") == 1, "")

    # 4c div 闭合平衡
    bal = len(re.findall(r"<div\b", html)) - len(re.findall(r"</div>", html))
    chk("4c 卡片 div 闭合平衡", bal == 0, bal)

    # 4d Python 源码里四个键名零残留（接口与页面都不该再有）
    src = SRC.read_text(encoding="utf-8")
    left_keys = [k for k in OLD_KEYS if k in src]
    chk("4d 源码里四个旧键名零残留", not left_keys, left_keys)


def main():
    work = pathlib.Path(tempfile.mkdtemp(prefix="qqbot_promptbudget_work_"))
    try:
        chk("0 隔离生效：数据目录在临时目录",
            str(pathlib.Path(U.DATA_DIR).resolve()).startswith(str(pathlib.Path(_TMP).resolve())),
            U.DATA_DIR)
        t_get_missing()
        t_post_legacy()
        t_coexist()
        t_page(work)
    finally:
        shutil.rmtree(str(work), ignore_errors=True)
        shutil.rmtree(str(_TMP), ignore_errors=True)
    print()
    print("失败 %d 项" % len(fails) if fails else "全部通过 ✓")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
