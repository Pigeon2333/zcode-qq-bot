# -*- coding: utf-8 -*-
"""U-1 六处小改动冒烟（离线：不联网、不读写生产数据目录、不起真服务）。

覆盖（2026-12-10 施工单 U-1）：
  1 GET /api/app-config 的系统探测缓存（_APPCFG_PROBE_TTL=5 秒，仅四个派生值）：
    a TTL 内第二次 GET 不再触发探测（计数桩一个不涨）；
    b 过了有效期（把缓存时刻回拨）会重新探测；
    c 写路径之后立刻重探：POST /api/autostart、POST /api/app-config（set_autostart
      换桩，绝不碰真实注册表；卸载与 NapCat zip 两条写路径的失效调用由静态断言钉）；
    d load_app_config 每次照读（两次 GET 计数 +2，保存后新值直接可见）；
    e 响应键集合不变（两次 GET 一致，含 ok 与四个派生键、update_token_set）；
    f 独立端点 GET /api/autostart 仍每次直查（不走缓存）。
  2 chatImpPage 两个内置页按钮（node 真跑页面脚本）：会话名带单引号/双引号/尖括号
    → 按钮带 data-src/data-name 属性（值过 esc）、onclick 只剩
    ciLearn(this.dataset.src,this.dataset.name) / ciDelete(...) 形式、不再有
    onclick 里拼 JS 字符串的写法；data-* 值按 HTML 实体解码能还原出原名
    （dataset 取到的就是原名，函数签名没变）。
  3 插件专属页宿主状态缓存 window._psbCache（node 真跑 plPage）：新鲜缓存不重取；
    超过 _PSB_CACHE_TTL（30 秒）重取两个接口并重写缓存（带新 at、新值进权限卡）；
    TTL 边界内不重取；旧格式（无 at）的缓存也视为过期。
  4 旧注入通道已删净（静态）：版本对比注入分支、appendChild 注入、_sbEnabled 不在；
    沙箱分支、_sbAllow、clErr('plugin_page_sandbox',…) 上报、SBX 桥接脚本还在。
  5 文案（静态）：<b>工具循环</b> 在、旧标题「工具循环（实验性）」不在；
    「冷处理 30 分钟」换成两种情形都准确的说法（降温开→「不接话」分钟数、关→30 分钟）；
    「多轮工具循环」（另一句话）不受影响。

隔离：QQBOT_DATA_DIR 在 import 被测模块前指到一次性临时目录；服务端处理器用
UiHandler.__new__ 直调（不起服务，照 _smoke_sticker_sync.py）；探测函数全部换
计数桩；页面脚本抽取后在 node 里跑（照 _smoke_plugin_page_dispatch.py）；
跑完按精确路径删临时目录。
用法：python BOT_REPORTS/_smoke_admin_small0529.py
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

_TMP = tempfile.mkdtemp(prefix="u1_admin_small_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

sys.path.insert(0, str(SCRIPTS))
import qq_admin_ui as UI  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

SRC_UI = _ui_page.ui_source(str(SCRIPTS))  # WP-36：单文件形态（已归一 LF）
UI_NORM = SRC_UI.replace("\r\n", "\n")
SCRIPT = re.search(r"<script>(.*?)</script>", UI_NORM, re.S).group(1)

fails = []
_OUR_TEMP = [_TMP]


def chk(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:300] if extra and not cond else ""))
    if not cond:
        fails.append(name)


def grab(src, start_pat, end_pat, flags=re.M):
    """按起点/终点正则抓一段页面脚本；抓不到返回 None（断言里如实报 FAIL）。"""
    a = re.search(start_pat, src, flags)
    b = re.search(end_pat, src, flags)
    if not a or not b or b.start() < a.start():
        return None
    return src[a.start():b.start()]


BLK_PAGE = grab(SCRIPT, r"^async function plPage\(name\)\{",
                r"^async function plInstall\(\)\{")
ESC_LINE = re.search(r"^function esc\(s\)\{.*$", UI_NORM, re.M)
CI_BLK = grab(UI_NORM, r"^function chatImpPage\(d,p\)\{", r"^function qqChatImpPage")
PSON_LINE = re.search(r"^function psbMasterOn\(v\)\{.*$", UI_NORM, re.M)
BUILTIN_LINE = re.search(r"^const _PL_BUILTIN_PAGES=\[.*$", UI_NORM, re.M)
TTL_LINE = re.search(r"^const _PSB_CACHE_TTL=(\d+);$", UI_NORM, re.M)


def run_node(js_text, payload, tag):
    """JS 与入参写进一次性目录跑 node，stdout 必须是 JSON（失败带 __error）。"""
    work = tempfile.mkdtemp(prefix="u1_node_")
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
        return {"__error": ("输出不是 JSON：" + r.stdout)[:800]}


# ============================================================ 1 app-config 探测缓存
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


_STUBS = {}


def install_stubs():
    counts = {"detect": 0, "autostart": 0, "zcode": 0,
              "set_autostart": 0, "load": 0}
    _STUBS["counts"] = counts
    _STUBS["detect"] = UI.C.detect_qqnt_dir
    _STUBS["autostart"] = UI.S.autostart_enabled
    _STUBS["zcode"] = UI.C.zcode_installed
    _STUBS["set_autostart"] = UI.S.set_autostart
    _STUBS["load"] = UI.C.load_app_config

    def _detect():
        counts["detect"] += 1
        return "C:\\u1_fake_qqnt"

    def _autostart():
        counts["autostart"] += 1
        return True

    def _zcode():
        counts["zcode"] += 1
        return True

    def _set_autostart(enable):
        counts["set_autostart"] += 1
        return True, "ok"

    real_load = UI.C.load_app_config

    def _load():
        counts["load"] += 1
        return real_load()

    UI.C.detect_qqnt_dir = _detect
    UI.S.autostart_enabled = _autostart
    UI.C.zcode_installed = _zcode
    UI.S.set_autostart = _set_autostart
    UI.C.load_app_config = _load
    UI._appcfg_probe_reset()


def restore_stubs():
    UI.C.detect_qqnt_dir = _STUBS["detect"]
    UI.S.autostart_enabled = _STUBS["autostart"]
    UI.C.zcode_installed = _STUBS["zcode"]
    UI.S.set_autostart = _STUBS["set_autostart"]
    UI.C.load_app_config = _STUBS["load"]
    UI._appcfg_probe_reset()


def backdate_cache(seconds):
    for k, v in list(UI._APPCFG_PROBE_CACHE.items()):
        UI._APPCFG_PROBE_CACHE[k] = (v[0], time.time() - seconds)


def t_appcfg():
    if not (hasattr(UI, "_appcfg_probe") and hasattr(UI, "_appcfg_probe_reset")
            and hasattr(UI, "_APPCFG_PROBE_TTL")):
        chk("1 准备：缓存机制三件套（probe/reset/TTL 常量）都在", False, "缺属性")
        return
    chk("1-0 _APPCFG_PROBE_TTL = 5.0", UI._APPCFG_PROBE_TTL == 5.0,
        repr(getattr(UI, "_APPCFG_PROBE_TTL", None)))
    install_stubs()
    try:
        c = _STUBS["counts"]
        r1 = ui_call("do_GET", "/api/app-config")
        chk("1a 第一次 GET：200 且带四个派生键",
            r1 and r1[0][0] == 200
            and {"detected_qqnt", "autostart_with_windows", "zcode_installed",
                 "napcat_ok"} <= set(r1[0][1].keys()),
            r1 and (r1[0][0], sorted(r1[0][1].keys())[:12]))
        c0 = dict(c)
        r2 = ui_call("do_GET", "/api/app-config")
        chk("1a 有效期内第二次 GET：探测桩计数一个都不涨",
            r2 and r2[0][0] == 200
            and c["detect"] == c0["detect"] and c["autostart"] == c0["autostart"]
            and c["zcode"] == c0["zcode"],
            (dict(c0), dict(c)))
        keys1 = set(r1[0][1].keys())
        keys2 = set(r2[0][1].keys())
        chk("1e 响应键集合两次一致、含 ok/四个派生键/update_token_set/api_proxy",
            keys1 == keys2
            and {"ok", "detected_qqnt", "autostart_with_windows",
                 "zcode_installed", "napcat_ok", "update_token_set",
                 "api_proxy"} <= keys1,
            (len(keys1), len(keys2)))
        chk("1e' update_token 原键已摘掉（只回 update_token_set）",
            "update_token" not in keys1, sorted(keys1))
        backdate_cache(UI._APPCFG_PROBE_TTL + 1)
        c0 = dict(c)
        r3 = ui_call("do_GET", "/api/app-config")
        chk("1b 缓存过了有效期：这次 GET 重新探测（三类桩各至少 +1）",
            r3 and r3[0][0] == 200
            and c["detect"] >= c0["detect"] + 1
            and c["autostart"] >= c0["autostart"] + 1
            and c["zcode"] >= c0["zcode"] + 1,
            (dict(c0), dict(c)))
        c0 = dict(c)
        ui_call("do_GET", "/api/app-config")
        ui_call("do_GET", "/api/app-config")
        chk("1d load_app_config 每次照读（两次 GET 计数恰好 +2）",
            c["load"] == c0["load"] + 2, (c0["load"], c["load"]))
        # 写路径失效之一：POST /api/autostart
        ui_call("do_GET", "/api/app-config")   # 预热缓存（此刻是新鲜的）
        c0 = dict(c)
        pa = ui_call("do_POST", "/api/autostart", {"enable": True})
        chk("1c-0 POST /api/autostart 走 set_autostart 桩（200，未碰真实注册表）",
            pa and pa[0][0] == 200
            and c["set_autostart"] == c0["set_autostart"] + 1,
            pa and (pa[0][0], pa[0][1]))
        ui_call("do_GET", "/api/app-config")
        chk("1c POST /api/autostart 之后缓存立刻失效（重探：三类桩各至少 +1）",
            c["detect"] > c0["detect"] and c["autostart"] > c0["autostart"]
            and c["zcode"] > c0["zcode"], (dict(c0), dict(c)))
        # 写路径失效之二：POST /api/app-config
        ui_call("do_GET", "/api/app-config")
        c0 = dict(c)
        ps = ui_call("do_POST", "/api/app-config", {"auto_power_on": True})
        r4 = ui_call("do_GET", "/api/app-config")
        chk("1c' POST /api/app-config 保存成功、缓存失效重探、保存的新值直接可见",
            ps and ps[0][0] == 200 and ps[0][1].get("ok") is True
            and r4 and r4[0][0] == 200
            and r4[0][1].get("auto_power_on") is True
            and c["detect"] > c0["detect"] and c["autostart"] > c0["autostart"],
            (ps and ps[0][0], r4 and r4[0][1].get("auto_power_on"),
             dict(c0), dict(c)))
        # U-1 返工：/api/napcat-mode 直写 napcat_mode（绕过 save_app_config）
        ui_call("do_GET", "/api/app-config")   # 预热缓存
        c0 = dict(c)
        pmode = ui_call("do_POST", "/api/napcat-mode", {"mode": "qqnt"})
        ui_call("do_GET", "/api/app-config")
        chk("1h POST /api/napcat-mode 直写之后缓存立刻失效（重探：桩各至少 +1）",
            pmode and pmode[0][0] == 200 and pmode[0][1].get("ok") is True
            and c["detect"] > c0["detect"] and c["autostart"] > c0["autostart"],
            (pmode and pmode[0][0], dict(c0), dict(c)))
        # U-1 返工：/api/napcat-runtime/delete（同步删运行时目录＋直写 napcat_mode；
        # _RT.delete 打桩避免真删隔离目录结构）
        import qq_napcat_runtime as _RTM
        orig_delete = _RTM.delete
        _RTM.delete = lambda: {"ok": True}
        try:
            ui_call("do_GET", "/api/app-config")   # 预热缓存
            c0 = dict(c)
            pdel = ui_call("do_POST", "/api/napcat-runtime/delete", {})[0]
            ui_call("do_GET", "/api/app-config")
            chk("1i POST /api/napcat-runtime/delete 之后缓存立刻失效（重探：桩各至少 +1）",
                pdel[0] == 200 and pdel[1].get("ok") is True
                and c["detect"] > c0["detect"] and c["autostart"] > c0["autostart"],
                (pdel[0], dict(c0), dict(c)))
        finally:
            _RTM.delete = orig_delete
        # 独立端点不走缓存
        c0 = dict(c)
        a1 = ui_call("do_GET", "/api/autostart")
        a2 = ui_call("do_GET", "/api/autostart")
        chk("1f GET /api/autostart 每次直查（两次各 +1）、回 enabled",
            a1 and a1[0][0] == 200 and a1[0][1].get("enabled") is True
            and a2 and a2[0][0] == 200 and a2[0][1].get("enabled") is True
            and c["autostart"] == c0["autostart"] + 2,
            (dict(c0), dict(c)))
    finally:
        restore_stubs()
    # 卸载 / NapCat zip 两条写路径的失效调用（不在直调范围，静态钉在源码上）
    chk("1g 卸载流程 set_autostart(False) 之后有 _appcfg_probe_reset()",
        re.search(r"S\.set_autostart\(False\)\s*\n\s*except Exception:\s*\n\s*pass\s*\n\s*_appcfg_probe_reset\(\)",
                  UI_NORM) is not None, "")
    chk("1g' NapCat zip 安装之后有 _appcfg_probe_reset()",
        re.search(r"S\.install_napcat_zip\(C\.load_app_config\(\), zpath\)\s*\n\s*_appcfg_probe_reset\(\)",
                  UI_NORM) is not None, "")


# ============================================================ 2 chatImpPage 按钮
NAMES_2 = [
    "小明's \"群\" <测试&1>",
    "x'); alert(1);('",
    "正常会话名-123",
]


def t_chatimp():
    if not (ESC_LINE and CI_BLK):
        chk("2 准备：esc 与 chatImpPage 都抽到了", False, "")
        return
    code = ESC_LINE.group(0) + "\n" + CI_BLK
    js = "const fs=require('fs');\n" \
         "const input=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));\n" \
         "const mod=new Function(input.code+'\\nreturn {esc:esc,chatImpPage:chatImpPage};')();\n" \
         "function decodeEntities(s){return String(s).replace(/&amp;/g,'&').replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&quot;/g,'\"').replace(/&#39;/g,\"'\")}\n" \
         "const out=[];\n" \
         "for(const nm of input.names){\n" \
         " const d={source:'qq',sessions:[{name:nm,count:3,range:['2026-01-01 10:00','2026-01-02 20:00'],senders:['甲','乙']}],probe:{}};\n" \
         " const html=mod.chatImpPage(d,{});\n" \
         " const learnN=html.split('onclick=\"ciLearn(this.dataset.src,this.dataset.name)\"').length-1;\n" \
         " const delN=html.split('onclick=\"ciDelete(this.dataset.src,this.dataset.name)\"').length-1;\n" \
         " const concat=html.includes(\"ciLearn('\")||html.includes(\"ciDelete('\");\n" \
         " const dataAttr=html.includes('data-src=\"'+mod.esc('qq')+'\"')&&html.includes('data-name=\"'+mod.esc(nm)+'\"');\n" \
         " const vals=[...html.matchAll(/data-name=\"([^\"]*)\"/g)].map(m=>decodeEntities(m[1]));\n" \
         " out.push({name:nm,learnN:learnN,delN:delN,concat:concat,dataAttr:dataAttr,names:vals});\n" \
         "}\n" \
         "process.stdout.write(JSON.stringify(out),()=>process.exit(0));\n"
    res = run_node(js, {"code": code, "names": NAMES_2}, "u1_ci")
    if "__error" in res:
        chk("2 node 跑通 chatImpPage", False, res["__error"])
        return
    for it in res:
        nm = it["name"]
        chk("2 按钮 onclick 只剩 dataset 形式（学习/删除各一次）：%s" % nm[:20],
            it["learnN"] == 1 and it["delN"] == 1,
            (it["learnN"], it["delN"]))
        chk("2 不再有 onclick 拼 JS 字符串的写法：%s" % nm[:20],
            it["concat"] is False, it)
        chk("2 data-src/data-name 属性在且值过 esc：%s" % nm[:20],
            it["dataAttr"] is True, it)
        chk("2 data-name 实体解码后还原出原名（dataset 拿到的就是原名）：%s" % nm[:20],
            len(it["names"]) == 2 and all(v == nm for v in it["names"]),
            it["names"])


# ============================================================ 3 _psbCache TTL
def t_psb_cache():
    if not (BLK_PAGE and PSON_LINE and BUILTIN_LINE and TTL_LINE):
        chk("3 准备：plPage / psbMasterOn / _PL_BUILTIN_PAGES / TTL 常量都抽到了",
            False, "")
        return
    chk("3-0 _PSB_CACHE_TTL = 30", TTL_LINE.group(1) == "30", TTL_LINE.group(0))
    js_head = (
        "const fs=require('fs');\n"
        "const input=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));\n"
        "const calls={api:[],perm:[]};\n"
        "const view={innerHTML:''};\n"
        "const els={plpage:{innerHTML:''}};\n"
        "const escReal=s=>String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/\"/g,'&quot;').replace(/'/g,'&#39;');\n"
        "function api(p,o){calls.api.push(p);\n"
        " if(p==='/api/plugins')return Promise.resolve({plugins:[{name:'ci',title:'聊天导入',enabled:true,page:{js:'qqChatImpPage',data:'/api/chatimport/status'}}]});\n"
        " if(p.indexOf('/api/plugins/pagejs')===0)return Promise.resolve({ok:true,js:'window.__t=1'});\n"
        " if(p==='/api/plugins/sandbox')return Promise.resolve({ok:true,state:'ready'});\n"
        " if(p==='/api/app-config')return Promise.resolve(input.cfg);\n"
        " return Promise.resolve({});}\n"
        "function plPermCardHtml(p,psb,psbOk,masterOn){calls.perm.push({psbOk:psbOk,masterOn:masterOn});return '<perm>';}\n"
        "function plSettingsHtml(p){return '';}\n"
        "function head(sub){return '<h2>'+sub+'</h2>';}\n"
        "function toast(m,ok){}\n"
        "const $=function(){return view;};\n"
        "const document={getElementById:function(id){return els[id]||{innerHTML:''};}};\n"
        "const win={qqChatImpPage:function(d,p){return '<builtin-ok>';}};\n"
    )
    js_tail = (
        "\nasync function main(){\n"
        " const rounds=[];\n"
        " // S1 新鲜缓存：不重取\n"
        " win._psbCache={psb:{state:'ready'},psbOk:true,masterOn:true,at:Date.now()};\n"
        " calls.api.length=0;await mod.plPage('ci');\n"
        " rounds.push({tag:'fresh',api:calls.api.slice(),perm:calls.perm.slice(),cache:win._psbCache});\n"
        " // S2 过期（31 秒前）：重取两个接口、重写缓存、新值进权限卡\n"
        " win._psbCache.at=Date.now()-31000;\n"
        " const t0=Date.now();\n"
        " calls.api.length=0;await mod.plPage('ci');\n"
        " rounds.push({tag:'expired',api:calls.api.slice(),perm:calls.perm.slice(),cache:win._psbCache,t0:t0});\n"
        " // S3 TTL 边界内（29.5 秒前）：不重取\n"
        " win._psbCache={psb:{state:'ready'},psbOk:true,masterOn:true,at:Date.now()-29500};\n"
        " calls.api.length=0;await mod.plPage('ci');\n"
        " rounds.push({tag:'within',api:calls.api.slice(),perm:calls.perm.slice(),cache:win._psbCache});\n"
        " // S4 旧格式缓存（无 at）：当过期，重取\n"
        " win._psbCache={psb:{},psbOk:true,masterOn:true};\n"
        " calls.api.length=0;await mod.plPage('ci');\n"
        " rounds.push({tag:'legacy',api:calls.api.slice(),perm:calls.perm.slice(),cache:win._psbCache});\n"
        " process.stdout.write(JSON.stringify(rounds),()=>process.exit(0));\n"
        "}\n"
        "main().catch(e=>{process.stdout.write(JSON.stringify({__error:String(e&&e.message||e)}),()=>process.exit(0))});\n"
    )
    code = (TTL_LINE.group(0) + "\n" + PSON_LINE.group(0) + "\n"
            + BUILTIN_LINE.group(0) + "\n" + BLK_PAGE)
    js = js_head + "const mod=new Function('window','$','api','esc','toast','head',"
    js += "'plPermCardHtml','plSettingsHtml','document',"
    js += "input.code+'\\nreturn {plPage:plPage};')(win,$,api,escReal,toast,head,"
    js += "plPermCardHtml,plSettingsHtml,document);\n"
    js += js_tail
    payload = {"code": code, "cfg": {"plugin_sandbox_enabled": False}}
    res = run_node(js, payload, "u1_psb")
    if "__error" in res:
        chk("3 node 跑通 plPage", False, res["__error"])
        return
    by = {r["tag"]: r for r in res}

    def api_set(r):
        return [x for x in r["api"]]

    fresh = by.get("fresh") or {}
    chk("3a 新鲜缓存：本轮不再请求 sandbox 与 app-config",
        "/api/plugins/sandbox" not in api_set(fresh)
        and "/api/app-config" not in api_set(fresh)
        and any(x == "/api/plugins" for x in api_set(fresh)),
        fresh.get("api"))
    expired = by.get("expired") or {}
    chk("3b 超过 30 秒：重取 sandbox 与 app-config 各一次",
        api_set(expired).count("/api/plugins/sandbox") == 1
        and api_set(expired).count("/api/app-config") == 1,
        expired.get("api"))
    perm_e = (expired.get("perm") or [{}])[-1]
    chk("3b' 重取到的新值进了权限卡（本轮 cfg 的 masterOn=false）",
        perm_e.get("masterOn") is False, expired.get("perm"))
    cache_e = expired.get("cache") or {}
    chk("3b\" 缓存已重写：带新 at（>= 重取时刻）且 masterOn=false",
        cache_e.get("at", 0) >= (expired.get("t0") or 0)
        and cache_e.get("masterOn") is False and cache_e.get("psbOk") is True,
        cache_e)
    within = by.get("within") or {}
    chk("3c TTL 边界内（29.5 秒前）：不重取",
        "/api/plugins/sandbox" not in api_set(within)
        and "/api/app-config" not in api_set(within),
        within.get("api"))
    legacy = by.get("legacy") or {}
    chk("3d 旧格式缓存（无 at）：当过期处理，重取",
        api_set(legacy).count("/api/plugins/sandbox") == 1
        and api_set(legacy).count("/api/app-config") == 1,
        legacy.get("api"))


# ============================================================ 4 旧注入通道删净
def t_old_channel():
    chk("4a _sbEnabled 在整份页面脚本里不存在",
        "_sbEnabled" not in SCRIPT, "")
    chk("4b 版本对比注入分支不存在（pjText&&(verChanged||typeof…）",
        BLK_PAGE is not None
        and re.search(r"pjText&&\(verChanged\|\|typeof", BLK_PAGE) is None, "")
    chk("4b' appendChild 注入不存在",
        BLK_PAGE is not None
        and "document.body.appendChild(s)" not in BLK_PAGE, "")
    chk("4c 调用点落成 const sbOn=true;（与 vPlugins 同款）",
        BLK_PAGE is not None and "const sbOn=true;" in BLK_PAGE
        and UI_NORM.count("const sbOn=true;") == 2, "")
    chk("4d 沙箱分支还在（只给自带 page.js 且文本取到的插件）",
        BLK_PAGE is not None
        and "if(sbOn&&p.enabled&&p.page&&p.page_js&&pjText){_sbRender(p,pjText,data);return}" in BLK_PAGE,
        "")
    chk("4e _sbAllow 还在（沙箱桥的 API 路径白名单）",
        "function _sbAllow(name,path){" in SCRIPT, "")
    chk("4e' clErr('plugin_page_sandbox',…) 错误上报还在（两处）",
        UI_NORM.count("clErr('plugin_page_sandbox'") == 2, "")
    chk("4f SBX 桥接脚本还在（SBX-START/SBX-END 成对）",
        "/* SBX-START" in SCRIPT and "/* SBX-END */" in SCRIPT
        and UI_NORM.index("/* SBX-START") < UI_NORM.index("/* SBX-END */"), "")
    chk("4g _sbRender 沙箱渲染链还在（iframe/sandbox=allow-scripts/srcdoc）",
        "function _sbRender(p,pjText,data){" in SCRIPT
        and "f.setAttribute('sandbox','allow-scripts')" in SCRIPT
        and "f.srcdoc=_sbSrcdoc(p,ch,pjText,data);" in SCRIPT, "")


# ============================================================ 5 两处文案
def t_copy():
    chk("5a 卡片标题 <b>工具循环</b> 在",
        "<b>工具循环</b>" in UI_NORM, "")
    chk("5a' 旧标题「工具循环（实验性）」整份源码不再出现",
        "工具循环（实验性）" not in SRC_UI, "")
    chk("5b「冷处理 30 分钟」旧口径不再出现",
        "冷处理 30 分钟" not in SRC_UI, "")
    new_copy = ("冷处理一段时间（开启「悄悄降温」时按下方「不接话」的分钟数，"
                "没开时 30 分钟）")
    chk("5b' 新口径在原句位置上（两种情形都准确）",
        new_copy in UI_NORM, "")
    chk("5c「多轮工具循环」（另一句话）不受影响",
        "多轮工具循环" in UI_NORM, "")


def cleanup():
    for d in list(_OUR_TEMP):
        shutil.rmtree(d, ignore_errors=True)
    _OUR_TEMP.clear()


def main():
    try:
        t_appcfg()
        t_chatimp()
        t_psb_cache()
        t_old_channel()
        t_copy()
    finally:
        cleanup()
    print("汇总：%d 项失败" % len(fails))
    if fails:
        for f in fails:
            print("FAIL(汇总) " + f)
        sys.exit(1)


if __name__ == "__main__":
    main()
