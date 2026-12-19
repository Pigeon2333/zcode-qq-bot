# -*- coding: utf-8 -*-
"""U-3a 冒烟（离线：不联网、不读写生产数据目录、不起真服务）。

覆盖（2026-12-10 施工单 U-3 第 1、2 节；第 3 节「立即备份」由 U-3b 完成，
  其断言在 _smoke_admin_backup0529.py——本件 2d 备份钉已随之撤下）：
  ① 五个键的登记链路（服务端处理器 UiHandler.__new__ 直调，走真的 POST 路径
    再从磁盘回读）：
    a GET /api/reply-config 默认：vision_shrink_enabled=False、
      vision_shrink_max_side=1024、vision_gif_first_frame=False；
    b GET /api/app-config 默认：plugin_unzip_max_mb=64、plugin_unzip_max_files=2000；
    c POST 合法值 → 200 → reply_config.json / app_config.json 落盘、GET 与
      C.load_app_config 回读一致（登记链路闭合）；
    d 坏值按现有惯例：缩图边长非整数 → 400（U-3b 起由 ARCH_V2_RANGES 循环
      统一兜，error 为循环通用文案）、别的键不被带坏；越界 → 钳回（99→256、
      99999→4096；解压上限 -5→0、99999→4096、200000→100000、0→0）；
      app-config 非整数 → 键不动（照 watchdog_interval 惯例）；
  ② 页面源码：五个控件都在、标签写清「0＝不限」、说明合规（无案例细节/
    说教/厂商模型名）；stVisionModel 用 GET 默认值在 node 里真渲染——
    缩图与动图两个开关显示为「关」（无 checked）、边长框显示 1024。
  ③ 备份端点断言：本单不做（U-3b）。

隔离：QQBOT_DATA_DIR 在 import 被测模块前指到 tempfile 一次性目录；页面脚本
抽取后在 node 里跑（照 _smoke_plugin_page_dispatch.py）；跑完删临时目录。
用法：python BOT_REPORTS/_smoke_admin_settings0529.py
"""
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
SRC_UI = SCRIPTS / "qq_admin_ui.py"

_TMP = tempfile.mkdtemp(prefix="u3a_admin_settings_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

sys.path.insert(0, str(SCRIPTS))
import qq_admin_ui as UI  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

DATA_DIR = pathlib.Path(_TMP)
fails = []
_OUR_TEMP = [_TMP]

VENDORS = ("智谱", "GLM", "glm", "DeepSeek", "deepseek", "OpenAI", "openai",
           "Kimi", "kimi", "Gemini", "gemini", "Grok", "grok", "moonshot",
           "Moonshot", "zhipu", "Zhipu")


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:300] if extra and not cond else ""))
    if not cond:
        fails.append(name)


def ui_call(method, path, bodyq=None):
    h = UI.UiHandler.__new__(UI.UiHandler)
    h.path = path
    data = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    h.headers = {"Content-Length": str(len(data))}
    h.rfile = io.BytesIO(data)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


def read_disk(name):
    p = DATA_DIR / name
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def run_node(js_text, payload, tag):
    work = tempfile.mkdtemp(prefix="u3a_node_")
    _OUR_TEMP.append(work)
    jf = pathlib.Path(work) / (tag + ".js")
    inf = pathlib.Path(work) / (tag + ".json")
    jf.write_text(js_text, encoding="utf-8", newline="\n")
    inf.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    try:
        r = subprocess.run(["node", str(jf), str(inf)], capture_output=True,
                           text=True, encoding="utf-8", timeout=120)
    except subprocess.TimeoutExpired:
        return {"__error": "node 超时"}
    if r.returncode != 0 or not r.stdout.strip():
        return {"__error": "exit=%d %s" % (r.returncode,
                                           (r.stderr or r.stdout or "")[:600])}
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"__error": ("输出不是 JSON：" + r.stdout)[:600]}


# ============================================================ ① 五个键
def t_keys():
    # --- a GET 默认（reply-config 三键）---
    body = ui_call("do_GET", "/api/reply-config")[0][1]
    chk("1a GET reply-config 默认：缩图开关关、边长 1024、动图取首帧关",
        body.get("vision_shrink_enabled") is False
        and body.get("vision_shrink_max_side") == 1024
        and body.get("vision_gif_first_frame") is False,
        {k: body.get(k) for k in ("vision_shrink_enabled",
                                  "vision_shrink_max_side",
                                  "vision_gif_first_frame")})
    # --- b GET 默认（app-config 两键，DEFAULT_CONFIG 由 P-1 登记）---
    body2 = ui_call("do_GET", "/api/app-config")[0][1]
    chk("1b GET app-config 默认：解压 64 MB / 2000 条",
        body2.get("plugin_unzip_max_mb") == 64
        and body2.get("plugin_unzip_max_files") == 2000,
        {k: body2.get(k) for k in ("plugin_unzip_max_mb",
                                   "plugin_unzip_max_files")})
    # --- c POST 合法值 → 落盘 → 回读一致 ---
    r1 = ui_call("do_POST", "/api/reply-config", {
        "vision_shrink_enabled": 1, "vision_shrink_max_side": 640,
        "vision_gif_first_frame": 1})[0]
    disk_rc = read_disk("reply_config.json")
    body3 = ui_call("do_GET", "/api/reply-config")[0][1]
    chk("1c POST reply-config 合法值：200、落盘、GET 回读一致",
        r1[0] == 200 and r1[1].get("ok") is True
        and disk_rc.get("vision_shrink_enabled") in (1, True)
        and disk_rc.get("vision_shrink_max_side") == 640
        and disk_rc.get("vision_gif_first_frame") in (1, True)
        and body3.get("vision_shrink_enabled") is True
        and body3.get("vision_shrink_max_side") == 640
        and body3.get("vision_gif_first_frame") is True,
        (r1[0], disk_rc, {k: body3.get(k) for k in
                          ("vision_shrink_enabled", "vision_shrink_max_side",
                           "vision_gif_first_frame")}))
    r2 = ui_call("do_POST", "/api/app-config", {
        "plugin_unzip_max_mb": 128, "plugin_unzip_max_files": 3000})[0]
    disk_ac = read_disk("app_config.json")
    via_load = UI.C.load_app_config()
    chk("1c' POST app-config 合法值：200、落盘、GET 与 load_app_config 回读一致",
        r2[0] == 200 and r2[1].get("ok") is True
        and disk_ac.get("plugin_unzip_max_mb") == 128
        and disk_ac.get("plugin_unzip_max_files") == 3000
        and via_load.get("plugin_unzip_max_mb") == 128
        and via_load.get("plugin_unzip_max_files") == 3000
        and ui_call("do_GET", "/api/app-config")[0][1].get(
            "plugin_unzip_max_mb") == 128,
        (r2[0], disk_ac, {k: via_load.get(k) for k in
                          ("plugin_unzip_max_mb", "plugin_unzip_max_files")}))
    # --- d 坏值：400 / 钳回 / 不带坏别的键 ---
    # U-3b 起缩图边长的保存由 ARCH_V2_RANGES 循环统一兜（A-4 把键登记进表后，
    # U-3a 的显式分支对坏值成了死分支）；循环的 400 文案跟着键走（2026-12-10：
    # 以前写死「历史窗口应为整数」，别的范围键填错时也对不上）
    r3 = ui_call("do_POST", "/api/reply-config",
                 {"vision_shrink_max_side": "abc"})[0]
    chk("1d 缩图边长非整数 → 400（ARCH_V2_RANGES 循环兜）、文案点出这一项与合法区间",
        r3[0] == 400 and (r3[1] or {}).get("error") == "缩图边长应为 256-4096 的整数", r3)
    r3b = ui_call("do_POST", "/api/reply-config",
                  {"hist_lines": "x", "hist_budget_chars": None})[0]
    chk("1d* 另外两个范围键填错时文案也各归各（按表里的顺序先报历史行数）",
        r3b[0] == 400 and (r3b[1] or {}).get("error") == "历史行数应为 10-120 的整数", r3b)
    chk("1d' 400 的那次没把已存的键带坏（磁盘上缩图开关与动图键原样）",
        read_disk("reply_config.json").get("vision_shrink_enabled") in (1, True)
        and read_disk("reply_config.json").get("vision_gif_first_frame") in (1, True),
        read_disk("reply_config.json"))
    ui_call("do_POST", "/api/reply-config", {"vision_shrink_max_side": 99})
    chk("1d\" 边长 99 → 钳回 256（GET 与磁盘一致）",
        ui_call("do_GET", "/api/reply-config")[0][1].get(
            "vision_shrink_max_side") == 256
        and read_disk("reply_config.json").get("vision_shrink_max_side") == 256,
        read_disk("reply_config.json").get("vision_shrink_max_side"))
    ui_call("do_POST", "/api/reply-config", {"vision_shrink_max_side": 99999})
    chk("1d\"' 边长 99999 → 钳回 4096",
        ui_call("do_GET", "/api/reply-config")[0][1].get(
            "vision_shrink_max_side") == 4096,
        ui_call("do_GET", "/api/reply-config")[0][1].get("vision_shrink_max_side"))
    # app-config：坏整数键不动（照 watchdog_interval 惯例），越界钳回
    ui_call("do_POST", "/api/app-config",
            {"plugin_unzip_max_mb": "abc", "plugin_unzip_max_files": "xyz"})
    ac = ui_call("do_GET", "/api/app-config")[0][1]
    chk("1e app-config 非整数 → 键不动（仍 128 / 3000）",
        ac.get("plugin_unzip_max_mb") == 128
        and ac.get("plugin_unzip_max_files") == 3000,
        {k: ac.get(k) for k in ("plugin_unzip_max_mb", "plugin_unzip_max_files")})
    ui_call("do_POST", "/api/app-config", {
        "plugin_unzip_max_mb": -5, "plugin_unzip_max_files": 200000})
    ac = ui_call("do_GET", "/api/app-config")[0][1]
    chk("1e' 越界钳回：-5→0（0＝不限）、200000→100000",
        ac.get("plugin_unzip_max_mb") == 0
        and ac.get("plugin_unzip_max_files") == 100000,
        {k: ac.get(k) for k in ("plugin_unzip_max_mb", "plugin_unzip_max_files")})
    ui_call("do_POST", "/api/app-config", {
        "plugin_unzip_max_mb": 0, "plugin_unzip_max_files": 0})
    ac = ui_call("do_GET", "/api/app-config")[0][1]
    chk("1e\" 0＝不限：合法值 0 能存能回",
        ac.get("plugin_unzip_max_mb") == 0
        and ac.get("plugin_unzip_max_files") == 0,
        {k: ac.get(k) for k in ("plugin_unzip_max_mb", "plugin_unzip_max_files")})


# ============================================================ ② 页面源码与默认渲染
def t_page():
    page = _ui_page.ui_source(str(SCRIPTS))  # WP-36：单文件形态（已归一 LF）
    script = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
    chk("2a 插件总开关卡里有两个解压上限输入（走 saveKVLoad→app-config）",
        "plugin_unzip_max_mb:plUnzipNum(this,64,0,4096)" in script
        and "plugin_unzip_max_files:plUnzipNum(this,2000,0,100000)" in script
        and script.count("plUnzipNum(this") == 2
        and "function plUnzipNum(el,def,lo,hi)" in script, "")
    chk("2a' 标签写清「0＝不限」且说明在总开关卡附近",
        "插件包解压上限" in script and "MB（0＝不限）" in script
        and "个（0＝不限）" in script
        and script.index("插件包解压上限") < script.index("MB（0＝不限）")
        and "插件沙箱（进程隔离）" in script
        and script.index("插件沙箱（进程隔离）") < script.index("插件包解压上限"), "")
    chk("2b 识图卡三个控件在（缩图开关/边长输入/动图开关，走 saveKVLoad→reply-config）",
        "vision_shrink_enabled:this.checked?1:0" in script
        and "vision_shrink_max_side:Math.max(256,Math.min(4096,parseInt(this.value)||1024))" in script
        and "vision_gif_first_frame:this.checked?1:0" in script, "")
    # 解压上限输入的钳制函数（「0＝不限」全靠它：不能用 parseInt||默认 的老写法，
    # 那会把合法的 0 顶成默认值）——node 里直接调，钉住函数体（2026-12-10 独立
    # 审查：只钉签名的话，函数体退回老写法时全绿）
    m_un = re.search(r"^function plUnzipNum\(el,def,lo,hi\)\{.*$", script, re.M)
    if not m_un:
        chk("2a'' node 直调 plUnzipNum：函数抽到了", False, "")
    else:
        js_u = ("const fs=require('fs');\n"
                "const input=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));\n"
                "const f=new Function(input.code+'\\nreturn plUnzipNum;')();\n"
                "const o={z0:f({value:'0'},64,0,4096),z0f:f({value:'0'},2000,0,100000),"
                "abc:f({value:'abc'},64,0,4096),empty:f({value:''},2000,0,100000),"
                "hi:f({value:'4097'},64,0,4096),lo:f({value:'-5'},2000,0,100000),"
                "n:f({value:'3000'},2000,0,100000)};\n"
                "process.stdout.write(JSON.stringify(o),()=>process.exit(0));\n")
        ru = run_node(js_u, {"code": m_un.group(0)}, "u3a_unzipnum")
        chk("2a'' node 直调 plUnzipNum：填 0 存 0（不被顶成默认值）、非整数与空回默认、越界钳回",
            ru == {"z0": 0, "z0f": 0, "abc": 64, "empty": 2000, "hi": 4096,
                   "lo": 0, "n": 3000}, ru)
    esc_line = re.search(r"^function esc\(s\)\{.*$", script, re.M)
    m = re.search(r"function stVisionModel\(rv\)\{return `.*?`\}", script, re.S)
    if not (esc_line and m):
        chk("2c node 渲染 stVisionModel：函数与 esc 都抽到了", False, "")
        return
    chk("2b' 说明合规：识图卡内两处「默认关」、新增文案无说教/厂商模型名",
        m.group(0).count("默认关。开启后") == 2
        and not any(v in m.group(0) for v in VENDORS)
        and "建议你" not in m.group(0)
        and not any(v in script[script.index("插件包解压上限"):
                                script.index("插件包解压上限") + 700]
                    for v in VENDORS), "")
    code = esc_line.group(0) + "\n" + m.group(0)
    # node 真渲染 stVisionModel：rv 用 GET /api/reply-config 的真实回包值
    # （GET 默认被改坏时，这里的「默认显示成关」断言跟着红）。先回到缺键
    # 默认态：删掉 reply_config.json，甩掉 t_keys 里 POST 留下的值
    (DATA_DIR / "reply_config.json").unlink(missing_ok=True)
    gbody = ui_call("do_GET", "/api/reply-config")[0][1]
    rv0 = {k: gbody.get(k) for k in ("vision_caption_model",
                                     "vision_caption_daily_cap",
                                     "vision_shrink_enabled",
                                     "vision_shrink_max_side",
                                     "vision_gif_first_frame")}
    js = "const fs=require('fs');\n" \
         "const input=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));\n" \
         "const mod=new Function(input.code+'\\nreturn {stVisionModel:stVisionModel};')();\n" \
         "const html=mod.stVisionModel(input.rv);\n" \
         "const side=(html.match(/边长上限<\\/span>\\s*<input type=\"number\"[\\s\\S]*?value=\"(\\d+)\"/)||[])[1]||'';\n" \
         "process.stdout.write(JSON.stringify({html:html," \
         "checkedAttrN:(html.match(/type=\"checkbox\" checked/g)||[]).length," \
         "sideVal:side}),()=>process.exit(0));\n"
    res = run_node(js, {"code": code, "rv": rv0}, "u3a_render")
    if "__error" in res:
        chk("2c node 渲染 stVisionModel 跑通", False, res["__error"])
        return
    chk("2c 默认值渲染：缩图/动图两个开关都显示为「关」（零 checked 属性）、边长框 1024",
        res.get("checkedAttrN") == 0 and res.get("sideVal") == "1024", res)
    rv1 = dict(rv0)
    rv1["vision_shrink_enabled"] = True
    rv1["vision_shrink_max_side"] = 640
    res2 = run_node(js, {"code": code, "rv": rv1}, "u3a_render2")
    if "__error" in res2:
        chk("2c' 开着缩图时渲染", False, res2["__error"])
        return
    chk("2c' 开着缩图：恰好一处 checked 属性（缩图开关）、边长框回显 640",
        res2.get("checkedAttrN") == 1 and res2.get("sideVal") == "640", res2)
    # 备份相关断言归 _smoke_admin_backup0529.py（U-3b 接了进度卡）


def cleanup():
    for d in list(_OUR_TEMP):
        shutil.rmtree(d, ignore_errors=True)
    _OUR_TEMP.clear()


def main():
    try:
        t_keys()
        t_page()
    finally:
        cleanup()
    print("汇总：%d 项失败" % len(fails))
    if fails:
        for f in fails:
            print("FAIL(汇总) " + f)
        sys.exit(1)


if __name__ == "__main__":
    main()
