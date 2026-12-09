# -*- coding: utf-8 -*-
r"""插件页四项冒烟（WP-17；离线：不联网、不碰生产数据目录、不发消息）。

覆盖（派单 WP-17 F）：
  P 组·源码断言：
    A 插件专属页分派按「页面脚本是谁的」——白名单（qqChatImpPage/wxChatImpPage）
      常量在、沙箱分支只给自带 page.js 且文本取到的插件、内置路径与「缺少 X()」
      兜底卡都在、旧「一律沙箱」分支消失；
    B 状态标全量显示——psbBadgeHtml 顶层函数、「未隔离」写法全页消失、停用显示
      「已停用」且说明按清单分、总开关关与接口取不到各归各位、五档映射齐全；
    C 设置页「权限管理」页签——_ST_TABS 位置在 safe 之后、vSettings 分支、
      stPermsBody 四种插件块、卡片权限标签移除、插件页边界卡换短句跳转、
      plPermBody（安装/更新确认框）原样保留；
    D 一键更新——按钮文案与 N=0 隐藏、与单个更新按钮同一个判定函数、
      preview 并发、单确认框、would_reject 不装、逐个顺序安装、结果框；
    E main() 端口占用——SERVICE_PORT_BUSY 标记行 + 原样的用户排查提示行 +
      os._exit(3)，admin_ui_ready 的 JSON 退出形式不再出现。
  J 组·node 沙盒真跑页面脚本：
    A 四条分派各一例（自带 page.js → 沙箱 iframe；无 page.js 且白名单内置函数 →
      主程序渲染、零 iframe；声明自带但文本没取到 → 「缺少 X()」卡零 iframe；
      白名单以外的名字 → 不走内置）；
    D 一键更新流程——只对名单发 preview、确认框只弹一次、取消零安装、顺序安装
      带 preview_file、单个失败后继续、结果框数字对、结束刷新、空名单零调用；
    B psbBadgeHtml 十六种取值各一例（含停用、总开关关、接口取不到、名单缺行、
      五档 agent 状态、矛盾态、坏状态）；C stPermsBody 四种插件块＋启用排前＋
      内置标＋页头边界句＋前往插件页。
  R 组·真渲染（隔离实例 + 无头浏览器 CDP）：隔离数据目录 + 启动前现取的空闲端口 +
    关看门狗起一个管理台实例，装 v34 的 qq_chat_import（发布包只读解包）并启用、
    造一个自带 page.js 的临时插件并启用。浏览器落在默认 status 页（vPlugins 不会
    跑），并在文档加载前给 fetch 打桩拦掉 /api/plugins/market 与 /api/plugins/
    sandbox（前者服务端会去拉 github，必须保证全程不联网），再 TAB='plugins' 后
    直调 plPage 取证：前者专属页渲染出导入页、无沙箱报错、零 iframe；后者仍在
    sandbox="allow-scripts" 的 iframe 里。只调 plPage 渲染，不点任何会改状态的控件。
  E 组·真进程：先占住一个现取的空闲端口，再用脚本模式起 qq_admin_ui.py ——
    3 秒内以退出码 3 退出、输出（qq_services 场景下被重定向进 logs/ui.log 的
    那条流）里有 SERVICE_PORT_BUSY port=… action=exit 一行。

隔离：QQBOT_DATA_DIR 只在子进程环境里指向 %TEMP%\qqbot_audit\ 下的一次性目录
（本进程不 import 被测模块）；起实例前先核对 qq_common 在该环境下解析出的数据
目录就是临时目录；sys.dont_write_bytecode = True；所有临时目录都带 p17_ 前缀、
路径先落盘、跑完按精确路径逐个删；只结束本脚本自己 Popen 的进程、按进程号。

用法：python BOT_REPORTS/_smoke_plugin_page_dispatch.py
"""
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

_AUDIT_BASE = pathlib.Path(tempfile.gettempdir()) / "qqbot_audit"
_AUDIT_BASE.mkdir(exist_ok=True)

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "plugins" / "qq-bot" / "scripts"
SRC = SCRIPTS / "qq_admin_ui.py"
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

fails = []
_OUR_TEMP = []          # 本脚本建的一次性目录（精确路径，收尾逐个删）
_OUR_PROCS = []         # 本脚本 Popen 的进程对象（收尾只对还在跑的补 kill）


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


SRC_TXT = SRC.read_text(encoding="utf-8")
UI_NORM = SRC_TXT.replace("\r\n", "\n")
SCRIPT = re.search(r"<script>(.*?)</script>", UI_NORM, re.S).group(1)


sys.path.insert(0, str(SCRIPTS))
import qq_proctree  # noqa: E402  R 组收尾用它结束无头浏览器的整棵进程树（工具模块，非被测对象）


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def run_node(js_text, payload, tag):
    """把 JS 与入参写进一次性目录跑 node，返回解析后的 dict（失败带 __error）。"""
    work = tempfile.mkdtemp(prefix="p17_node_", dir=str(_AUDIT_BASE))
    _OUR_TEMP.append(work)
    jf = pathlib.Path(work) / (tag + ".js")
    inf = pathlib.Path(work) / (tag + ".json")
    jf.write_text(js_text, encoding="utf-8")
    inf.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    try:
        r = subprocess.run(["node", str(jf), str(inf)], capture_output=True,
                           text=True, encoding="utf-8", timeout=180)
    except subprocess.TimeoutExpired as e:
        return {"__error": "node 超时；部分输出 stderr=%r stdout=%r"
                % ((e.stderr or "")[-600:], (e.stdout or "")[-300:])}
    if r.returncode != 0 or not r.stdout.strip():
        return {"__error": (r.stderr or r.stdout or "")[:800]}
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"__error": ("输出不是 JSON：" + r.stdout)[:800]}


# ============================================================ P 组·源码断言
BLK_WARN2PAGE = grab(SCRIPT, r"^const _PL_INSTALL_WARN=",
                     r"^async function plInstall\(\)\{")
BLK_PAGE = grab(SCRIPT, r"^async function plPage\(name\)\{",
                r"^async function plInstall\(\)\{")
BLK_BADGE = grab(SCRIPT, r"^function psbMasterOn\(",
                 r"^async function vPlugins\(\)\{")
BLK_PERMS = grab(SCRIPT, r"^async function stPermsBody\(",
                 r"^// ---- 按用途选模型")

NO_TITLE = "这个插件的清单没有声明支持隔离，在主进程里运行"
OFF_TITLE = "插件沙箱总开关已关闭：所有插件都在主进程里运行"
DIS_TITLE_ISO = "启用后在插件宿主里运行（已声明支持隔离）"
DIS_TITLE_PLAIN = "启用后在主进程里运行"
BOUNDARY = "权限声明只约束插件接口；没进沙箱的插件，代码与主程序在同一进程里运行"
m_shint = re.search(r"const _SAVE_HINT='([^']*)'", UI_NORM)
_SAVE_HINT_TEXT = m_shint.group(1) if m_shint else ""
_PERMS_HINT = "这一页只看不改：启停插件、改插件设置仍在插件页。"

# ---- A 源码
chk("PA1 内置页面函数白名单常量恰好两个名字",
    BLK_WARN2PAGE is not None
    and re.search(r"const _PL_BUILTIN_PAGES=\['qqChatImpPage','wxChatImpPage'\]",
                  BLK_WARN2PAGE) is not None,
    "白名单常量没找到或名字不对")
chk("PA2 沙箱分支只给「自带 page.js 且文本取到了」的插件",
    BLK_PAGE is not None
    and re.search(r"if\(sbOn&&p\.enabled&&p\.page&&p\.page_js&&pjText\)\{_sbRender",
                  BLK_PAGE) is not None,
    "沙箱分支条件没按 page_js&&pjText 收紧")
chk("PA2b 旧「启用且声明了 page 就进沙箱」的分支已消失",
    BLK_PAGE is not None
    and "if(sbOn&&p.enabled&&p.page){_sbRender(p,pjText,data);return}" not in BLK_PAGE)
chk("PA3 「插件设置页加载失败：缺少 X()」兜底卡还在（文本没取到时不进沙箱）",
    BLK_PAGE is not None and "插件设置页加载失败：缺少" in BLK_PAGE)
chk("PA4 内置路径只认白名单名字（fn 计算带 !p.page_js 与 _PL_BUILTIN_PAGES）",
    BLK_PAGE is not None
    and re.search(r"!p\.page_js&&_PL_BUILTIN_PAGES\.indexOf\(p\.page\.js\)>=0",
                  BLK_PAGE) is not None)
chk("PA5 沙箱关时的旧注入通道不再给非 page_js 的插件注入脚本",
    BLK_PAGE is not None
    and re.search(r"if\(p\.enabled&&p\.page&&p\.page_js&&pjText&&\(verChanged",
                  BLK_PAGE) is not None)

# ---- B 源码
chk("PB1 psbBadgeHtml 顶层函数在、vPlugins 里包了一层且卡片行仍在调用",
    BLK_BADGE is not None
    and "function psbBadge(p){return psbBadgeHtml(p,psb,psbOk,masterOn)}" in UI_NORM
    and "psbBadge(p)+" in UI_NORM)
chk("PB2 「未隔离」这个写法从整份页面脚本里消失", "未隔离" not in SCRIPT)
chk("PB3 停用的插件显示「已停用」，说明按清单分两样",
    BLK_BADGE is not None and "已停用'" in BLK_BADGE
    and DIS_TITLE_ISO in BLK_BADGE and DIS_TITLE_PLAIN in BLK_BADGE)
chk("PB4 总开关关：说明用总开关那句；没声明的用没声明那句",
    BLK_BADGE is not None and OFF_TITLE in BLK_BADGE and NO_TITLE in BLK_BADGE)
chk("PB5 状态接口取不到：声明支持隔离的显示「未知」；五档映射齐全",
    BLK_BADGE is not None
    and all(w in BLK_BADGE for w in ("已隔离", "宿主未运行", "已停用：反复崩溃",
                                     "加载失败", "未知"))
    and "if(!psbOk)" in BLK_BADGE)
chk("PB6 总开关显示值 helper（缺键＝开）只此一份、两处共用",
    "function psbMasterOn(v){return (v===undefined||v===null)?true:!!v}" in UI_NORM
    and UI_NORM.count("psbMasterOn(") >= 3)
chk("PB7 map 带 process 档：显示「主进程运行」＋如实说明（rv17 F2）",
    BLK_BADGE is not None
    and "process:['主进程运行','大脑组件这次加载时没有把它放进插件宿主，它在主进程里运行；"
        "改一次插件启停或重启大脑组件后会再试','']" in BLK_BADGE)

# ---- C 源码
m_tabs = re.search(r"const _ST_TABS=\[([\s\S]*?)\];", UI_NORM)
tab_ids = re.findall(r"\['([a-z]+)','([^']+)'", m_tabs.group(1)) if m_tabs else []
chk("PC1 _ST_TABS 新增「权限管理」且排在「安全与隐私」之后",
    [t[0] for t in tab_ids] == ["general", "model", "style", "safe", "perms",
                                "maint"]
    and any(t[0] == "perms" and t[1] == "权限管理" for t in tab_ids),
    tab_ids)
chk("PC2 vSettings 有 perms 分支（await stPermsBody(c)）",
    re.search(r"__ST_TAB==='perms'\s*\n\s*\?await stPermsBody\(c\)", UI_NORM)
    is not None)
seg_settings = grab(UI_NORM, r"// ---- 设置页的子分页", r"let _rtTimer=null;", re.S)
chk("PC3 stPermsBody 落在「设置页子分页 → _rtTimer」区间里"
    "（_smoke_settings_tabs 抓的整段自含）",
    seg_settings is not None and "async function stPermsBody(" in seg_settings)
chk("PC4 权限页页头一句固定说明用边界句常量",
    BLK_PERMS is not None and "esc(_PL_PERM_BOUNDARY)" in BLK_PERMS)
chk("PC5 权限页各提示句都在（没声明醒目警告/受强制空行/仅告知小节/未知行）",
    BLK_PERMS is not None
    and "这个插件没有声明权限：安装后它能使用全部插件接口。" in BLK_PERMS
    and "没有声明受强制的接口" in BLK_PERMS
    and "仅告知（宿主不强制）" in BLK_PERMS
    and "受强制（宿主按声明拦截）" in BLK_PERMS
    and "清单里有宿主不认识的权限名" in BLK_PERMS)
chk("PC5b 权限页每块带「前往插件页」与复用状态标",
    BLK_PERMS is not None and "前往插件页" in BLK_PERMS
    and "psbBadgeHtml(p,psb,psbOk,masterOn)" in BLK_PERMS)
chk("PC6 插件卡片上的权限标签整排移除（permTags 不再出现在页面脚本里）",
    "permTags" not in SCRIPT and "未知权限" not in SCRIPT
    and "未声明权限" not in SCRIPT)
chk("PC7 插件页边界卡换成一行短说明加跳转（权限声明统一在 设置 → 权限管理）",
    "权限声明统一在" in SCRIPT and "goSettings(\\'perms\\')" in UI_NORM
    and "插件页面在隔离环境里运行" not in SCRIPT)
m_pbody = re.search(r"function plPermBody\(pv,updating\)\{[\s\S]*?\n\}", UI_NORM)
chk("PC8 安装/更新确认框（plPermBody）原样：名称版本+能力清单+这是更新+两句固定话各一次",
    m_pbody is not None
    and "这是更新：将用市场版本覆盖本机已装的这一份。" in m_pbody.group(0)
    and m_pbody.group(0).count("esc(_PL_PERM_BOUNDARY)") == 1
    and m_pbody.group(0).count("esc(_PL_INSTALL_WARN)") == 1
    and "_plPermRows(pv)" in m_pbody.group(0)
    and BLK_WARN2PAGE is not None and "它要用的能力" in BLK_WARN2PAGE
    and "比当前版本多要的" in BLK_WARN2PAGE)
m_gopage = re.search(r"async function plGoPage\(name\)\{[\s\S]*?\n\}", UI_NORM)
chk("PC9 权限管理「前往插件页」走 plGoPage：先切导航高亮与 TAB 再渲染专属页（走查 W1）",
    m_gopage is not None
    and "classList.toggle('on',x.dataset.t==='plugins')" in m_gopage.group(0)
    and "TAB='plugins'" in m_gopage.group(0)
    and "await plPage(name)" in m_gopage.group(0)
    and BLK_PERMS is not None and "plGoPage(\\'" in BLK_PERMS
    and "plPage(\\'" not in BLK_PERMS,
    (m_gopage.group(0)[:200] if m_gopage else "plGoPage 没找到"))
chk("PC10 权限管理页签的提示换成「只看不改」那句，其它页签仍用原提示（走查 W1）",
    "const _PERMS_HINT='这一页只看不改：启停插件、改插件设置仍在插件页。';" in UI_NORM
    and "saveHint(__ST_TAB==='perms'?_PERMS_HINT:_SAVE_HINT)" in UI_NORM
    and "即时生效" in _SAVE_HINT_TEXT and "即时生效" not in _PERMS_HINT)

# ---- D 源码
chk("PD1 「更新全部待更新插件（N）」按钮在「从 zip 安装」同一行、N=0 不显示",
    "更新全部待更新插件（'+updNames.length+'）" in UI_NORM
    and re.search(r"\+\(updNames\.length\?'<button class=\"act\" id=\"plupdall\" "
                  r"style=\"margin:0\" onclick=\"plUpdateAll\(\)\">⬆ 更新全部待更新插件",
                  UI_NORM)
    is not None
    and 0 <= UI_NORM.index("更新全部待更新插件") < UI_NORM.index("从 zip 安装"))
chk("PD2 待更新判定与单个卡片同一份函数（isUpd 两处都用）",
    "const isUpd=p=>{const m=mkt[p.name];return !!(m&&m.version&&p.version&&verGt(m.version,p.version))}" in UI_NORM
    and "const updbtn=isUpd(p)?" in UI_NORM
    and "all.filter(isUpd)" in UI_NORM
    and "window._plUpdAll=" in UI_NORM)
chk("PD3 preview 并发等齐；would_reject / 失败进「不能更新」且不进安装名单",
    BLK_WARN2PAGE is not None
    and "async function plUpdateAll()" in BLK_WARN2PAGE
    and "'/api/plugins/preview'" in BLK_WARN2PAGE
    and "Promise.all" in BLK_WARN2PAGE
    and "pv.would_reject" in BLK_WARN2PAGE
    and "不能更新" in BLK_WARN2PAGE)
m_updall = re.search(r"async function plUpdateAll\(\)\{[\s\S]*?\n\}", UI_NORM)
chk("PD4 只弹一个确认框（danger 红键）才继续；边界句与警示句各一次",
    m_updall is not None
    and re.search(r"title:'更新 '\+todo\.length\+' 个插件'", BLK_WARN2PAGE) is not None
    and "okText:'继续更新',danger:true" in BLK_WARN2PAGE
    and m_updall.group(0).count("esc(_PL_PERM_BOUNDARY)") == 1
    and m_updall.group(0).count("esc(_PL_INSTALL_WARN)") == 1)
chk("PD5 逐个顺序安装（for + await runTask market-install，带 preview_file）",
    BLK_WARN2PAGE is not None
    and re.search(r"for\(let i=0;i<total;i\+\+\)", BLK_WARN2PAGE) is not None
    and "'/api/plugins/market-install',{name:x.name,preview_file:pv.preview_file}"
    in BLK_WARN2PAGE
    and "正在更新 '+(i+1)+'/'+total" in BLK_WARN2PAGE)
chk("PD6 结果框「成功 N 个、失败 M 个」＋失败清单＋结束后刷新",
    BLK_WARN2PAGE is not None
    and "成功 '+good+' 个、失败 '+failed.length+' 个" in BLK_WARN2PAGE
    and re.search(r"await dlgConfirm\(\{title:'一键更新完成'.*?\}\);\s*load\(\)",
                  BLK_WARN2PAGE, re.S) is not None)
chk("PD7 一键更新有重入守卫与按钮反馈：忙标志从点击保持到 finally 复位，按钮点击即置灰换文案（rv17 F1/走查 W2）",
    m_updall is not None
    and "if(window._plUpdAllBusy)return;" in m_updall.group(0)
    and "window._plUpdAllBusy=true;" in m_updall.group(0)
    and m_updall.group(0).count("window._plUpdAllBusy=false;") == 1
    and "btnSet(false,txt0);" in m_updall.group(0)
    and "正在准备 '+((window._plUpdAll||[]).length)+' 个插件的更新预览…" in m_updall.group(0)
    and 'id="plupdall"' in UI_NORM
    and "document.getElementById('plupdall')" in m_updall.group(0)
    and re.search(r"try\{[\s\S]*\}finally\{\s*window\._plUpdAllBusy=false;", m_updall.group(0)) is not None)

# ---- E 源码
seg_main = grab(UI_NORM, r"^def main\(\):", r"^if __name__ == .__main__.:")
chk("PE1 main() 端口占用：写 SERVICE_PORT_BUSY 一行后 os._exit(3)",
    seg_main is not None
    and "SERVICE_PORT_BUSY port=%d action=exit" in seg_main
    and "os._exit(3)" in seg_main)
chk("PE2 main() 端口占用：错误码认 10048 与 errno.EADDRINUSE；其它异常照旧抛",
    seg_main is not None
    and 'getattr(e, "winerror", None) == 10048' in seg_main
    and "e.errno == errno.EADDRINUSE" in seg_main
    and re.search(r"except OSError as e:.*?os\._exit\(3\).*?raise", seg_main, re.S)
    is not None)
chk("PE3 退出不再走 admin_ui_ready 的 JSON 形式（提示文字以普通日志行保留）；errno 已导入",
    '"admin_ui_ready": False' not in UI_NORM and "import errno" in UI_NORM)
chk("PE4 端口占用的用户排查提示还在：标记行之后、退出之前，关键短语按原文",
    seg_main is not None
    and "SERVICE_PORT_BUSY port=%d action=exit" in seg_main
    and "旧版本残留进程仍在" in seg_main
    and "请在任务管理器结束所有" in seg_main
    and 0 <= seg_main.index("SERVICE_PORT_BUSY port=%d action=exit")
        < seg_main.index("请在任务管理器结束所有")
    and seg_main.index("请在任务管理器结束所有") < seg_main.index("os._exit(3)"))

# ============================================================ J 组·node 沙盒
HELPERS = "\n".join(ln for ln in SCRIPT.splitlines()
                    if re.match(r"^function esc\(s\)\{.*$", ln)
                    or re.match(r"^function toast\(m,ok=true\)\{.*$", ln))

FIX_PLUGINS = r"""
globalThis.__FIXFN = function(p, opts){
  const plug = {};
  plug.p17_pjon = {name: 'p17_pjon', title: '自带页面脚本', version: '1.0',
    enabled: true, page: {js: 'p17PjonPage'}, page_js: true,
    settings: [], values: {}, permissions: {declared: true, enforced: [], advisory: [], unknown: []}};
  plug.p17_bi = {name: 'p17_bi', title: '白名单内置页', version: '1.0',
    enabled: true, page: {js: 'qqChatImpPage', data: '/api/none'}, page_js: false,
    settings: [], values: {}, permissions: {declared: true, enforced: [], advisory: [], unknown: []}};
  plug.p17_miss = {name: 'p17_miss', title: '声明自带但取不到', version: '1.0',
    enabled: true, page: {js: 'p17MissPage'}, page_js: true,
    settings: [], values: {}, permissions: {declared: true, enforced: [], advisory: [], unknown: []}};
  plug.p17_other = {name: 'p17_other', title: '白名单以外', version: '1.0',
    enabled: true, page: {js: 'someHostFn', data: '/api/none'}, page_js: false,
    settings: [], values: {}, permissions: {declared: true, enforced: [], advisory: [], unknown: []}};
  plug.p17_stale = {name: 'p17_stale', title: '旧缓存不带脚本', version: '1.0',
    enabled: true, page: {js: 'p17StalePage'}, page_js: false,
    settings: [], values: {}, permissions: {declared: true, enforced: [], advisory: [], unknown: []}};
  if (p.indexOf('/api/plugins/pagejs') === 0) {
    const nm = decodeURIComponent((p.split('name=')[1] || '').replace(/&.*$/, ''));
    if (nm === 'p17_pjon') return {ok: true, js: "function p17PjonPage(){return '<i>own</i>'}"};
    return {ok: false, error: '冒烟：脚本取不到'};
  }
  if (p === '/api/plugins') {
    const q = (opts && opts.body ? JSON.parse(opts.body) : {}).name;
    if (q) return plug[q] || {};
    return {ok: true, plugins: Object.keys(plug).map(k => plug[k])};
  }
  if (p === '/api/none') return {ok: true};
  if (p === '/api/plugins/preview') {
    const q = (opts && opts.body ? JSON.parse(opts.body) : {}).name;
    const base = {ok: true, title: '预览 ' + q, version: '2.0', declared: true,
      enforced: [{id: 'hooks.tick', desc: '在后台定时运行'}], advisory: [],
      unknown: [], new_perms: [], installed_version: '1.0'};
    if (q === 'upd_a') { base.preview_file = 'pa.zip'; return base; }
    if (q === 'upd_b') { base.preview_file = 'pb.zip'; return base; }
    if (q === 'upd_c') { base.would_reject = '清单里有宿主不认识的权限名：nope'; return base; }
    if (q === 'upd_d') { return {ok: false, error: '预览失败'}; }
    return base;
  }
  return {};
};
"""

H_DISPATCH = r"""
const input = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
const out = {};
const calls = {api: [], run: [], dlg: [], scripts: [], iframes: [], nav: [],
  inflight: 0, maxInflight: 0};
let confirmAnswers = [];
let runResults = [];
const view = {html: '', set innerHTML(v){this.html = String(v);}, get innerHTML(){return this.html;}};
function mkEl(id){ return {id: id, value: '', checked: false, textContent: '', style: {},
  disabled: false, children: [],
  appendChild: function(c){ this.children.push(c);
    if (c && c.tag === 'iframe') calls.iframes.push(c); },
  insertAdjacentHTML: function(pos, html){ this.innerHTML = String(this.innerHTML || '') + html; },
  remove: function(){}, querySelector: function(){ return null; } }; }
const els = {};
['plnote', 'plpage', 'taskbox', 'plupdall'].forEach(id => els[id] = mkEl(id));
// TAB 不进沙箱（字符串参数是拷贝，函数里的赋值传不回来）：页面代码对它的赋值
// 在非严格模式下落到全局，head 桩读全局 TAB 即可拿到 plGoPage 切换后的值
TAB = 'plugins';
const TITLES_G = {plugins: '插件', settings: '设置'};
const navBtns = ['plugins', 'settings', 'status'].map(t => ({
  dataset: {t: t},
  classList: {toggle: function(c, v){ calls.nav.push([t, c, v === true]); }},
}));
// 安装桩带真实延迟与在途计数：行为级钉住「同一时刻最多一个安装在途」
const __delay = ms => new Promise(r => setTimeout(r, ms));
const sandbox = {
  window: {addEventListener: function(){}, _sbMsgBound: false},
  $: function(sel){ if (sel === '#view') return view;
    const id = String(sel).slice(1);
    return els[id] || (els[id] = mkEl(id)); },
  head: function(sub){ return '<h2>' + (TITLES_G[TAB] || '?') + '</h2>'; },
  load: function(){ calls.load = (calls.load || 0) + 1; },
  setTimeout: function(){ return 0; },
  clearTimeout: function(){},
  dlgConfirm: function(o){ calls.dlg.push(o);
    const a = confirmAnswers.length ? confirmAnswers.shift() : false;
    return Promise.resolve(a); },
  runTask: function(label, path, body){ calls.run.push([label, path, body]);
    calls.inflight += 1;
    calls.maxInflight = Math.max(calls.maxInflight, calls.inflight);
    return __delay(25).then(() => { calls.inflight -= 1;
      const r = runResults.length ? runResults.shift() : {ok: true};
      return r; }); },
  api: function(p, opts){ calls.api.push(p);
    let v;
    try { v = globalThis.__FIXFN(p, opts); } catch (e) { v = {}; }
    return Promise.resolve(JSON.parse(JSON.stringify(v || {}))); },
  document: {
    getElementById: function(id){ return els[id] || null; },
    querySelector: function(sel){ return {textContent: ''}; },
    querySelectorAll: function(sel){ if (String(sel).indexOf('#nav') === 0) return navBtns;
      return []; },
    createElement: function(tag){ const el = {tag: tag, textContent: '', attrs: {}, style: {},
      setAttribute: function(k, v){ this.attrs[k] = v; }};
      return el; },
    body: {appendChild: function(o){ calls.scripts.push(String(o.textContent || '')); }},
  },
};
const names = Object.keys(sandbox);
const mod = new Function(...names, input.helpers + '\n' + input.code +
  '\nreturn {plPage: plPage, plGoPage: plGoPage, plUpdateAll: plUpdateAll};')(
  ...Object.values(sandbox));
function reset(){ calls.api.length = 0; calls.run.length = 0; calls.dlg.length = 0;
  calls.scripts.length = 0; calls.iframes.length = 0; calls.load = 0;
  calls.nav.length = 0; calls.inflight = 0; calls.maxInflight = 0;
  confirmAnswers = []; runResults = [];
  els.plpage.innerHTML = ''; els.plpage.children.length = 0; view.html = ''; }
""" + FIX_PLUGINS + r"""
(async () => {
  try {
    if (input.section === 'A') {
      reset();
      await mod.plPage('p17_pjon');
      out.a1 = {iframes: calls.iframes.length,
        sandboxAttr: (calls.iframes[0] && calls.iframes[0].attrs) ? calls.iframes[0].attrs.sandbox : null,
        scripts: calls.scripts.length};
      reset(); sandbox.window.qqChatImpPage = function(d, p){ return '<div class="card">P17BI_HTML</div>'; };
      await mod.plPage('p17_bi');
      out.a2 = {iframes: calls.iframes.length, scripts: calls.scripts.length,
        page: els.plpage.innerHTML, view: view.html};
      reset();
      await mod.plPage('p17_miss');
      out.a3 = {iframes: calls.iframes.length, scripts: calls.scripts.length,
        page: els.plpage.innerHTML};
      reset(); sandbox.window.someHostFn = function(){ return '<div class="card">HIJACK</div>'; };
      await mod.plPage('p17_other');
      out.a4 = {iframes: calls.iframes.length, scripts: calls.scripts.length,
        page: els.plpage.innerHTML};
      reset();
      sandbox.window.__pj_p17_stale = '1.0';
      sandbox.window.__pjText_p17_stale = "function p17StalePage(){return '<b>STALE</b>'}";
      await mod.plPage('p17_stale');
      out.a5 = {iframes: calls.iframes.length, scripts: calls.scripts.length,
        page: els.plpage.innerHTML};
    } else if (input.section === 'G') {
      TAB = 'settings';
      reset();
      sandbox.window.qqChatImpPage = function(d, p){ return '<div class="card">P17BI_HTML2</div>'; };
      await mod.plGoPage('p17_bi');
      out.g = {tab: TAB, nav: JSON.parse(JSON.stringify(calls.nav)),
        html: view.html.slice(0, 260), page: els.plpage.innerHTML,
        iframes: calls.iframes.length};
    } else {
      reset();
      sandbox.window._plUpdAll = ['upd_a', 'upd_b', 'upd_c', 'upd_d'];
      els.plupdall.textContent = '⬆ 更新全部待更新插件（4）';
      els.plupdall.disabled = false;
      // 连点两次：重入守卫必须让第二次直接返回
      confirmAnswers = [true, true, true, true];
      runResults = [{ok: true, title: '预览 upd_a'}, {ok: false, error: '安装失败：下载不完整'}];
      const p1 = mod.plUpdateAll(), p2 = mod.plUpdateAll();
      out.dmid = {busy: !!sandbox.window._plUpdAllBusy,
        dis: !!els.plupdall.disabled, txt: els.plupdall.textContent};
      await Promise.all([p1, p2]);
      // 取证存拷贝：后面 reset() 会清空 calls.*，引用会被冲掉
      out.dok = {previews: calls.api.filter(p => p.indexOf('/api/plugins/preview') === 0),
        dlg: JSON.parse(JSON.stringify(calls.dlg)),
        run: JSON.parse(JSON.stringify(calls.run)), load: calls.load,
        maxInflight: calls.maxInflight,
        busy: !!sandbox.window._plUpdAllBusy,
        dis: !!els.plupdall.disabled, txt: els.plupdall.textContent};
      reset();
      els.plupdall.textContent = '⬆ 更新全部待更新插件（4）';
      els.plupdall.disabled = false;
      sandbox.window._plUpdAll = ['upd_a', 'upd_b', 'upd_c', 'upd_d'];
      confirmAnswers = [false];
      await mod.plUpdateAll();
      out.dno = {previews: calls.api.filter(p => p.indexOf('/api/plugins/preview') === 0),
        run: JSON.parse(JSON.stringify(calls.run)),
        dlg: JSON.parse(JSON.stringify(calls.dlg)),
        busy: !!sandbox.window._plUpdAllBusy,
        dis: !!els.plupdall.disabled, txt: els.plupdall.textContent};
      reset();
      sandbox.window._plUpdAll = [];
      await mod.plUpdateAll();
      out.dempty = {api: calls.api.length, run: calls.run.length, dlg: calls.dlg.length};
    }
    process.stdout.write(JSON.stringify(out));
  } catch (e) { process.stdout.write(JSON.stringify({__error: String(e && e.stack || e)})); }
})();
"""

H_PERMS = r"""
const input = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
const calls = {api: []};
const sandbox = {
  window: {addEventListener: function(){}, _sbMsgBound: false},
  _PL_PERM_BOUNDARY: input.boundary,
  pwApi: async function(u, fb){ calls.api.push(u);
    if (u === '/api/plugins/sandbox') return input.psb;
    return {ok: true, plugins: input.plugins}; },
};
const names = Object.keys(sandbox);
const mod = new Function(...names, input.helpers + '\n' + input.badge + '\n' +
  input.perms + '\nreturn {psbBadgeHtml: psbBadgeHtml, stPermsBody: stPermsBody};')(
  ...Object.values(sandbox));
(async () => {
  try {
    const B = mod.psbBadgeHtml;
    const P = over => Object.assign({name: 'x', enabled: true, sandbox: true}, over);
    const out2 = {};
    out2.isolated = B(P({name: 'iso'}), input.psb, true, true);
    out2.host_down = B(P({name: 'hd'}), input.psb, true, true);
    out2.gave_up = B(P({name: 'gu'}), input.psb, true, true);
    out2.load_failed = B(P({name: 'lf'}), input.psb, true, true);
    out2.unknown_api = B(P({name: 'un'}), input.psb, true, true);
    out2.process_master_on = B(P({name: 'proc'}), input.psb, true, true);
    out2.weird = B(P({name: 'weird'}), input.psb, true, true);
    out2.row_missing = B(P({name: 'nobody'}), input.psb, true, true);
    out2.no_decl = B(P({sandbox: false}), input.psb, true, true);
    out2.no_decl_api_down = B(P({sandbox: false}), {ok: false}, false, true);
    out2.master_off = B(P({}), input.psb, true, false);
    out2.master_off_no_decl = B(P({sandbox: false}), input.psb, true, false);
    out2.api_down = B(P({}), {ok: false}, false, true);
    out2.disabled_iso = B(P({enabled: false}), input.psb, true, true);
    out2.disabled_plain = B(P({enabled: false, sandbox: false}), input.psb, true, true);
    out2.disabled_api_down = B(P({enabled: false}), {ok: false}, false, true);
    out2.c = await mod.stPermsBody({plugin_sandbox_enabled: true});
    process.stdout.write(JSON.stringify(out2));
  } catch (e) { process.stdout.write(JSON.stringify({__error: String(e && e.stack || e)})); }
})();
"""

PAYLOAD_PERMS = {
    "helpers": HELPERS,
    "badge": BLK_BADGE or "module.exports=null;",
    "perms": BLK_PERMS or "module.exports=null;",
    "boundary": BOUNDARY,
    "psb": {"ok": True, "plugins": [
        {"name": "iso", "state": "isolated", "error": ""},
        {"name": "hd", "state": "host_down", "error": ""},
        {"name": "gu", "state": "gave_up", "error": ""},
        {"name": "lf", "state": "load_failed", "error": "加载详情X"},
        {"name": "un", "state": "unknown", "error": ""},
        {"name": "proc", "state": "process", "error": ""},
        {"name": "weird", "state": "??", "error": ""}]},
    "plugins": [
        {"name": "pa", "title": "有声明", "version": "1.0", "enabled": True,
         "builtin": False, "sandbox": True,
         "permissions": {"declared": True,
                         "enforced": [{"id": "hooks.tick", "desc": "在后台定时运行"}],
                         "advisory": [{"id": "network", "desc": "自己联网"}],
                         "unknown": []}},
        {"name": "pb", "title": "空声明", "version": "2.0", "enabled": True,
         "builtin": False, "sandbox": False,
         "permissions": {"declared": True, "enforced": [], "advisory": [],
                         "unknown": []}},
        {"name": "pc", "title": "没有声明", "version": "3.0", "enabled": False,
         "builtin": False, "sandbox": False,
         "permissions": {"declared": False, "enforced": [], "advisory": [],
                         "unknown": []}},
        {"name": "pd", "title": "含未知项", "version": "4.0", "enabled": False,
         "builtin": True, "sandbox": True,
         "permissions": {"declared": True, "enforced": [], "advisory": [],
                         "unknown": ["nope.x", "nope.y"]}}],
}

if BLK_WARN2PAGE and BLK_PAGE:
    res_a = run_node(H_DISPATCH, {"helpers": HELPERS, "code":
                                  BLK_WARN2PAGE + "\n" + BLK_PAGE,
                                  "section": "A"}, "p17_dispatch_a")
else:
    res_a = {"__error": "区块抓取失败"}
if "__error" in res_a:
    chk("J-A 页面脚本沙盒跑起来", False, res_a["__error"])
    for nm in ("JA1 自带 page.js → 沙箱", "JA2 白名单内置页 → 主程序渲染",
               "JA3 文本没取到 → 缺卡", "JA4 白名单以外不走内置",
               "JA5 旧缓存且不带 page.js → 不进沙箱"):
        chk(nm, False, "前置失败")
else:
    a1 = res_a.get("a1") or {}
    a2 = res_a.get("a2") or {}
    a3 = res_a.get("a3") or {}
    a4 = res_a.get("a4") or {}
    a5 = res_a.get("a5") or {}
    chk("JA1 自带 page.js 且文本取到 → 渲染在 sandbox=allow-scripts 的 iframe 里",
        a1.get("iframes") == 1 and a1.get("sandboxAttr") == "allow-scripts"
        and a1.get("scripts") == 0, a1)
    chk("JA2 无 page.js 且白名单内置函数 → 主程序内置页渲染（零 iframe、零注入、无缺卡）",
        a2.get("iframes") == 0 and a2.get("scripts") == 0
        and "P17BI_HTML" in (a2.get("page") or "")
        and "插件设置页加载失败" not in (a2.get("page") or "")
        and "页面脚本出错了" not in (a2.get("page") or "")
        and "插件设置页加载失败" not in (a2.get("view") or ""), a2)
    chk("JA3 声明自带但文本没取到 → 「插件设置页加载失败：缺少 X()」卡，不进沙箱",
        a3.get("iframes") == 0 and a3.get("scripts") == 0
        and "插件设置页加载失败：缺少 p17MissPage()" in (a3.get("page") or ""), a3)
    chk("JA4 白名单以外的入口名不走内置（防挂名借宿主函数）",
        a4.get("iframes") == 0 and "HIJACK" not in (a4.get("page") or "")
        and "插件设置页加载失败：缺少 someHostFn()" in (a4.get("page") or ""), a4)
    chk("JA5 本会话早前缓存过脚本文本、现在的包不带 page.js → 不进沙箱（旧缓存不渲染，走缺卡路径）",
        a5.get("iframes") == 0 and a5.get("scripts") == 0
        and "插件设置页加载失败：缺少 p17StalePage()" in (a5.get("page") or "")
        and "STALE" not in (a5.get("page") or ""), a5)

if BLK_WARN2PAGE:
    res_d = run_node(H_DISPATCH, {"helpers": HELPERS, "code": BLK_WARN2PAGE,
                                  "section": "D"}, "p17_dispatch_d")
else:
    res_d = {"__error": "区块抓取失败"}
if "__error" in res_d:
    chk("J-D 页面脚本沙盒跑起来", False, res_d["__error"])
    for nm in ("JD1 只对名单发 preview", "JD2 确认框只弹一个", "JD3 不能更新不进安装",
               "JD4 确认框正文", "JD5 顺序安装", "JD6 结果框数字对",
               "JD7 取消零安装", "JD8 空名单零调用", "JD9 连点只算一次",
               "JD10 点击即反馈", "JD11 在途上限=1", "JD12 取消后恢复",
               "JD13 结束后复位"):
        chk(nm, False, "前置失败")
else:
    dok = res_d.get("dok") or {}
    dno = res_d.get("dno") or {}
    dempty = res_d.get("dempty") or {}
    dmid = res_d.get("dmid") or {}
    dlg = dok.get("dlg") or []
    run = dok.get("run") or []
    d0 = dlg[0] if dlg else {}
    d1 = dlg[1] if len(dlg) > 1 else {}
    chk("JD1 只对 _plUpdAll 名单里的插件发 preview（4 个待更新各一次）",
        len(dok.get("previews") or []) == 4
        and all(p == "/api/plugins/preview" for p in (dok.get("previews") or [])),
        dok.get("previews"))
    chk("JD2 确认框只弹一个、danger 红键、标题带个数；正文末尾边界句与警示句各一次",
        len(dlg) == 2 and d0.get("danger") is True
        and d0.get("title") == "更新 2 个插件"
        and d0.get("okText") == "继续更新"
        and (d0.get("body") or "").count("权限声明只约束插件接口") == 1
        and (d0.get("body") or "").count("插件代码会在机器人进程里运行") == 1,
        [d.get("title") for d in dlg])
    chk("JD3 would_reject / 预览失败的列进「不能更新」且不进安装（只装 upd_a/upd_b）",
        "不能更新" in (d0.get("body") or "")
        and "upd_c" in (d0.get("body") or "")
        and "清单里有宿主不认识的权限名：nope" in (d0.get("body") or "")
        and "预览失败" in (d0.get("body") or "")
        and len(run) == 2
        and [x[2].get("name") for x in run] == ["upd_a", "upd_b"], run)
    chk("JD4 确认框正文每块带「当前 vA → vB」与能力清单",
        "当前 v1.0 → v2.0" in (d0.get("body") or "")
        and "它要用的能力" in (d0.get("body") or "")
        and "hooks.tick" in (d0.get("body") or ""), (d0.get("body") or "")[:400])
    chk("JD5 逐个顺序安装，label 带 i/N 与名称，参数与单个更新相同（preview_file）",
        [x[0] for x in run] == ["正在更新 1/2：预览 upd_a", "正在更新 2/2：预览 upd_b"]
        and all(x[1] == "/api/plugins/market-install" for x in run)
        and run[0][2].get("preview_file") == "pa.zip"
        and run[1][2].get("preview_file") == "pb.zip", run)
    chk("JD6 单个失败不中断、结束后结果框数字与失败原因对、并刷新列表",
        len(dlg) == 2 and d1.get("title") == "一键更新完成"
        and "成功 1 个、失败 1 个" in (d1.get("body") or "")
        and "upd_b" in (d1.get("body") or "")
        and "安装失败：下载不完整" in (d1.get("body") or "")
        and (dok.get("load") or 0) >= 1, d1)
    chk("JD7 确认框取消：零安装调用",
        len(dno.get("run") or []) == 0 and len(dno.get("dlg") or []) == 1
        and not any("/api/plugins/market-install" in p
                    for p in (dno.get("previews") or [])), dno)
    chk("JD8 空名单：不发 preview、不弹框、不安装",
        dempty.get("api") == 0 and dempty.get("run") == 0
        and dempty.get("dlg") == 0, dempty)
    chk("JD9 连点两次：恰好一个确认框＋一个结果框、预览恰好 4 个（重入守卫）",
        len(dok.get("previews") or []) == 4 and len(dlg) == 2
        and d0.get("title") == "更新 2 个插件"
        and d1.get("title") == "一键更新完成"
        and len(run) == 2,
        {"previews": len(dok.get("previews") or []),
         "dlg": [d.get("title") for d in dlg], "run": len(run)})
    chk("JD10 点击即反馈：按钮同步置灰并换成「正在准备 4 个插件的更新预览…」",
        dmid.get("busy") is True and dmid.get("dis") is True
        and dmid.get("txt") == "正在准备 4 个插件的更新预览…", dmid)
    chk("JD11 同一时刻最多一个安装在途（延迟桩行为级钉住顺序安装）",
        (dok.get("maxInflight") or 0) == 1, dok.get("maxInflight"))
    chk("JD12 取消后恢复：忙标志复位、按钮恢复可点与原文案",
        dno.get("busy") is False and dno.get("dis") is False
        and dno.get("txt") == "⬆ 更新全部待更新插件（4）", dno)
    chk("JD13 全部结束后复位：忙标志复位、按钮恢复可点与原文案",
        dok.get("busy") is False and dok.get("dis") is False
        and dok.get("txt") == "⬆ 更新全部待更新插件（4）", {})
    res_g = (run_node(H_DISPATCH, {"helpers": HELPERS, "code":
                                   BLK_WARN2PAGE + "\n" + BLK_PAGE,
                                   "section": "G"}, "p17_dispatch_g")
             if (BLK_WARN2PAGE and BLK_PAGE) else {"__error": "区块抓取失败"})
    if "__error" in res_g:
        chk("JG1 权限管理「前往插件页」行为级", False, res_g["__error"])
    else:
        g = res_g.get("g") or {}
        chk("JG1 权限管理「前往插件页」：TAB 切到 plugins、导航高亮跟着切、大标题是「插件」",
            g.get("tab") == "plugins"
            and ["plugins", "on", True] in (g.get("nav") or [])
            and ["settings", "on", False] in (g.get("nav") or [])
            and "<h2>插件</h2>" in (g.get("html") or "")
            and "P17BI_HTML2" in (g.get("page") or "")
            and g.get("iframes") == 0, g)

res_bc = run_node(H_PERMS, PAYLOAD_PERMS, "p17_perms") if (BLK_BADGE and BLK_PERMS) \
    else {"__error": "区块抓取失败（psbBadgeHtml / stPermsBody）"}
if "__error" in res_bc:
    chk("J-B/C 页面脚本沙盒跑起来", False, res_bc["__error"])
    for nm in range(1, 18):
        chk("JB%d " % nm, False, "前置失败")
    for nm in range(1, 8):
        chk("JC%d " % nm, False, "前置失败")
else:
    b = {k: v for k, v in res_bc.items() if k != "c"}
    c = res_bc.get("c") or ""

    def bchk(tag, key, want_text, want_title=None, extra=None):
        h = b.get(key) or ""
        ok = want_text in h and ('title="%s"' % want_title in h
                                 if want_title is not None else True)
        if extra is not None:
            ok = ok and extra in h
        chk("JB%s %s" % (tag, key), ok, h)

    bchk("1", "isolated", "已隔离", None, 'class="badge b-ok"')
    bchk("2", "host_down", "宿主未运行", None, 'class="badge b-warn"')
    bchk("3", "gave_up", "已停用：反复崩溃", None, 'class="badge b-bad"')
    bchk("4", "load_failed", "加载失败", "加载详情X", 'class="badge b-bad"')
    bchk("5", "unknown_api", "未知", None, 'class="badge b-warn"')
    chk("JB6 声明隔离＋总开关开＋agent 报 process（这次没分进宿主）→「主进程运行」＋如实说明（rv17 F2）",
        "主进程运行" in (b.get("process_master_on") or "")
        and 'title="大脑组件这次加载时没有把它放进插件宿主，它在主进程里运行；'
            '改一次插件启停或重启大脑组件后会再试"' in (b.get("process_master_on") or "")
        and "未知" not in (b.get("process_master_on") or ""),
        b.get("process_master_on"))
    chk("JB7 agent 报不认识的状态 →「未知」", "未知" in (b.get("weird") or ""),
        b.get("weird"))
    chk("JB8 名单里没有这个（声明了的）插件 →「未知」",
        "未知" in (b.get("row_missing") or ""), b.get("row_missing"))
    bchk("9", "no_decl", "主进程运行", NO_TITLE)
    chk("JB10 没声明＋接口取不到 → 照常「主进程运行」（不依赖接口）",
        "主进程运行" in (b.get("no_decl_api_down") or "")
        and 'title="%s"' % NO_TITLE in (b.get("no_decl_api_down") or ""),
        b.get("no_decl_api_down"))
    bchk("11", "master_off", "主进程运行", OFF_TITLE)
    chk("JB12 总开关关：没声明的也显示「主进程运行」且说明是总开关那句",
        "主进程运行" in (b.get("master_off_no_decl") or "")
        and 'title="%s"' % OFF_TITLE in (b.get("master_off_no_decl") or "")
        and NO_TITLE not in (b.get("master_off_no_decl") or ""),
        b.get("master_off_no_decl"))
    chk("JB13 接口取不到：声明了的显示「未知」",
        "未知" in (b.get("api_down") or "")
        and "主进程运行" not in (b.get("api_down") or ""), b.get("api_down"))
    bchk("14", "disabled_iso", "已停用", DIS_TITLE_ISO)
    bchk("15", "disabled_plain", "已停用", DIS_TITLE_PLAIN)
    chk("JB16 停用＋接口取不到 → 照常「已停用」（不依赖接口）",
        "已停用" in (b.get("disabled_api_down") or ""), b.get("disabled_api_down"))
    chk("JB17 所有取值里都不出现「未隔离」",
        "未隔离" not in json.dumps(b, ensure_ascii=False), list(b.keys()))
    chk("JC1 页头一句固定边界说明在最前",
        BOUNDARY in c[:400] and c.startswith('<div class="card"'), c[:200])
    chk("JC2 有声明的块：受强制/仅告知两行能力标签＋悬浮说明",
        "受强制（宿主按声明拦截）" in c and "仅告知（宿主不强制）" in c
        and 'title="在后台定时运行"' in c and ">hooks.tick</span>" in c
        and 'title="自己联网"' in c and ">network</span>" in c, "")
    chk("JC3 空声明（声明了但都没要）的块：两行空提示",
        "没有声明受强制的接口" in c and "没有声明仅告知的行为" in c, "")
    chk("JC4 没有声明 permissions 的块：醒目警告原话",
        "这个插件没有声明权限：安装后它能使用全部插件接口。" in c, "")
    chk("JC5 未知能力 id 一行列出",
        "清单里有宿主不认识的权限名" in c and "nope.x、nope.y" in c, "")
    idx = [c.find(">" + t + "<") for t in ("有声明", "空声明", "没有声明", "含未知项")]
    chk("JC6 启用的排前、停用的排后；内置的标「内置」",
        all(i >= 0 for i in idx) and idx[0] < idx[1] and idx[2] < idx[3]
        and ">内置</span>" in c, idx)
    chk("JC7 每块带「前往插件页」按钮（plGoPage 入口）",
        "前往插件页" in c and c.count("plGoPage(") >= 4, c.count("plGoPage("))

# ============================================================ R 组·真渲染
def browser_exe():
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Google\Chrome\Application\chrome.exe"):
        if pathlib.Path(p).is_file():
            return p
    return None


H_RENDER = r"""
const input = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
const http = require('http');
const log = m => process.stderr.write('[render] ' + m + '\n');
function jget(path){ return new Promise((res, rej) => {
  const req = http.get({host: '127.0.0.1', port: input.debugPort, path: path}, r => {
    let b = ''; r.on('data', d => b += d);
    r.on('end', () => { try { res(JSON.parse(b)); } catch (e) { rej(e); } });
  });
  req.on('error', rej);
  req.setTimeout(2000, () => { req.destroy(new Error('jget timeout')); }); }); }
const sleep = ms => new Promise(r => setTimeout(r, ms));
(async () => {
  const out = {};
  try {
    let list = null;
    for (let i = 0; i < 40; i++) {
      try { list = await jget('/json/list'); if (list && list.length) break; }
      catch (e) { if (i % 8 === 0) log('jget retry ' + i + ': ' + e); }
      await sleep(250);
    }
    if (!list || !list.length) throw new Error('devtools /json/list 不可用');
    // Edge/Chrome 会带 background_page / service_worker 等自带 target，必须挑 page
    const page = list.find(t => t.type === 'page') || list[0];
    out.step = 'attach ' + page.type;
    log('targets: ' + list.map(t => t.type).join(',') + ' -> ' + page.type);
    const ws = new WebSocket(page.webSocketDebuggerUrl);
    await new Promise((res, rej) => {
      const t = setTimeout(() => rej(new Error('ws 连接 20 秒没完成')), 20000);
      ws.onopen = () => { clearTimeout(t); log('ws open'); res(); };
      ws.onerror = () => { clearTimeout(t); rej(new Error('ws 打不开')); }; });
    let seq = 0; const pend = {};
    ws.onmessage = m => { const d = JSON.parse(m.data);
      if (d.id && pend[d.id]) { pend[d.id](d); delete pend[d.id]; } };
    const send = (method, params, ms) => new Promise((res, rej) => {
      const id = ++seq; pend[id] = res;
      const t = setTimeout(() => rej(new Error('CDP ' + method + ' 超时')), ms || 20000);
      ws.send(JSON.stringify({id, method, params: params || {}}));
      pend[id] = r => { clearTimeout(t); res(r); }; });
    const ev = async expr => { const r = await send('Runtime.evaluate',
      {expression: expr, returnByValue: true, awaitPromise: true}, 60000);
      return r.result && r.result.result ? r.result.result.value : null; };
    await send('Runtime.enable'); await send('Page.enable');
    // 全程不联网：文档加载前拦掉两条会被服务端转成外网请求的路径
    //（/api/plugins/market 服务端会去拉 github）；其余照常走本地实例
    await send('Page.addScriptToEvaluateOnNewDocument', {source: `
      (function(){
        const real = window.fetch.bind(window);
        window.fetch = function(p, o){
          const path = String(p || '');
          if (path.indexOf('/api/plugins/market') === 0 ||
              path.indexOf('/api/plugins/sandbox') === 0) {
            return Promise.resolve({ok: true, status: 200,
              json: async(){ return {ok: false}; }});
          }
          return real(p, o);
        };
      })();`});
    out.step = 'navigate';
    await send('Page.navigate', {url: input.url});
    const ready = await ev("(async()=>{for(let i=0;i<120;i++){if(typeof window.plPage==='function')return true;await new Promise(r=>setTimeout(r,250))}return false})()");
    if (!ready) throw new Error('页面脚本没起来（30 秒）');
    out.step = 'plPage builtin';
    // 不让 10 秒的 status 轮询把取证中的 DOM 冲掉；也绝不进 vPlugins（会拉市场）
    await ev("TAB='plugins'");
    await ev("plPage('" + input.builtin + "')");
    out.builtin = await ev("(async()=>{for(let i=0;i<60;i++){const el=document.getElementById('plpage');if(el&&el.innerHTML.trim().length>200)break;await new Promise(r=>setTimeout(r,250))}" +
      "const el=document.getElementById('plpage');const f=document.querySelector('#plpage iframe');" +
      "return {html:el?el.innerHTML:'',iframe:!!f,sandbox:f?f.getAttribute('sandbox'):null}})()");
    out.step = 'plPage sandbox';
    log('builtin captured, opening sandbox plugin');
    await ev("plPage('" + input.sandbox + "')");
    out.sandbox = await ev("(async()=>{for(let i=0;i<60;i++){if(document.querySelector('#plpage iframe'))break;await new Promise(r=>setTimeout(r,250))}" +
      "const el=document.getElementById('plpage');const f=document.querySelector('#plpage iframe');" +
      "return {html:el?el.innerHTML.slice(0,600):'',iframe:!!f,sandbox:f?f.getAttribute('sandbox'):null,srcdocHasFn:!!(f&&f.getAttribute('srcdoc')&&f.getAttribute('srcdoc').indexOf('" + input.sandboxFn + "')>=0)}})()");
    // ws 连接会吊住事件循环：取证已写出，回调里显式退出（write 是异步的，直接
    // exit 会截断管道输出）
    process.stdout.write(JSON.stringify(out), () => process.exit(0));
  } catch (e) { out.__error = String(e && e.stack || e);
    process.stdout.write(JSON.stringify(out), () => process.exit(0)); }
})();
"""

market_zip = pathlib.Path(r"D:\ZCode\workspaces\qq-bot-dist\plugins-v34\qq_chat_import-1.1.1.zip")

if not market_zip.is_file():
    chk("R0 v34 发布包在（只读使用）", False, str(market_zip))
else:
    inst = pathlib.Path(tempfile.mkdtemp(prefix="p17_r_", dir=str(_AUDIT_BASE)))
    _OUR_TEMP.append(str(inst))
    ui_port, daemon_port, agent_port = free_port(), free_port(), free_port()
    while len({ui_port, daemon_port, agent_port}) < 3:
        agent_port = free_port()
    (inst / "app_config.json").write_text(json.dumps({
        "bot_qq": "100000001", "owner_qq": "100000002",
        "ui_port": ui_port, "daemon_port": daemon_port, "agent_admin_port": agent_port,
        "watchdog_enabled": False, "update_check": False, "backup_enabled": False,
        "auto_power_on": False}), encoding="utf-8")
    # 插件：v34 的 qq_chat_import（zip 只读解包）＋一个自带 page.js 的临时插件
    pdir = inst / "plugins" / "qq_chat_import"
    pdir.mkdir(parents=True)
    with zipfile.ZipFile(market_zip) as z:
        for n in z.namelist():
            if n.endswith((".json", ".py")) and not n.startswith("_"):
                (pdir / pathlib.PurePosixPath(n).name).write_bytes(z.read(n))
    sdir = inst / "plugins" / "p17_pjplug"
    sdir.mkdir(parents=True)
    (sdir / "manifest.json").write_text(json.dumps({
        "name": "p17_pjplug", "title": "P17 自带页面脚本", "version": "0.0.1",
        "description": "冒烟用占位插件：只验证自带 page.js 仍走沙箱。",
        "default_enabled": True, "category": "其他",
        "page": {"js": "p17PjPage", "data": "/api/chatimport/status?source=qq"},
        "permissions": []}, ensure_ascii=False), encoding="utf-8")
    (sdir / "plugin.py").write_text(
        "# -*- coding: utf-8 -*-\n\"\"\"冒烟占位：不注册钩子，界面进程也不执行它。\"\"\"\n\n\n"
        "def register(api):\n    return {}\n", encoding="utf-8")
    (sdir / "page.js").write_text(
        "function p17PjPage(d,p){return '<div class=\"card\">P17PJ_MARK</div>'}\n",
        encoding="utf-8")
    # 两个都启用（qq_chat_import 的清单 default_enabled=false）
    (inst / "plugins_state.json").write_text(json.dumps(
        {"enabled": {"qq_chat_import": True, "p17_pjplug": True}, "settings": {}},
        ensure_ascii=False), encoding="utf-8")

    env = dict(os.environ, QQBOT_DATA_DIR=str(inst), PYTHONIOENCODING="utf-8",
               PYTHONDONTWRITEBYTECODE="1")
    ui_proc = None
    br_proc = None
    ui_log = None
    dbg_port = free_port()
    try:
        resolved = subprocess.run(
            [sys.executable, "-c", "import qq_common; print(qq_common.DATA_DIR)"],
            cwd=str(SCRIPTS), env=env, capture_output=True, text=True, timeout=60)
        got = (resolved.stdout or "").strip()
        if pathlib.Path(got).resolve() != inst.resolve():
            chk("R0 隔离数据目录生效后才起实例", False, "qq_common 解析出 %s" % got)
        else:
            ui_log = open(inst / "ui_stdout.txt", "wb")
            ui_proc = subprocess.Popen(
                [sys.executable, str(SRC), "--port", str(ui_port),
                 "--daemon-port", str(daemon_port), "--agent-port", str(agent_port)],
                cwd=str(SCRIPTS), env=env, stdout=ui_log, stderr=subprocess.STDOUT)
            _OUR_PROCS.append(("ui", ui_proc))
            token = ""
            for _ in range(60):
                if ui_proc.poll() is not None:
                    break
                tf = inst / "ui_token"
                if tf.is_file():
                    token = tf.read_text(encoding="utf-8").strip()
                    if token:
                        break
                time.sleep(0.25)
            chk("R0 隔离实例启动（令牌文件就绪、进程活着）",
                bool(token) and ui_proc.poll() is None,
                "token=%r poll=%r" % (bool(token), ui_proc.poll()))
            bexe = browser_exe()
            if not bexe:
                chk("R1 真渲染：qq_chat_import 专属页", False, "找不到 Edge/Chrome")
                chk("R2 真渲染：自带 page.js 的插件仍在沙箱 iframe", False,
                    "找不到 Edge/Chrome")
            else:
                br_dir = tempfile.mkdtemp(prefix="p17_br_", dir=str(_AUDIT_BASE))
                _OUR_TEMP.append(br_dir)
                br_proc = subprocess.Popen(
                    [bexe, "--headless=new", "--disable-gpu", "--no-first-run",
                     "--no-default-browser-check",
                     "--remote-debugging-port=%d" % dbg_port,
                     "--user-data-dir=" + br_dir, "about:blank"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                _OUR_PROCS.append(("browser", br_proc))
                rr = run_node(H_RENDER, {
                    "debugPort": dbg_port,
                    "url": "http://127.0.0.1:%d/?tk=%s" % (ui_port, token),
                    "builtin": "qq_chat_import", "sandbox": "p17_pjplug",
                    "sandboxFn": "p17PjPage"}, "p17_render")
                if "__error" in rr:
                    chk("R1 真渲染：qq_chat_import 专属页", False, rr["__error"])
                    chk("R2 真渲染：自带 page.js 的插件仍在沙箱 iframe", False,
                        "前置失败")
                else:
                    bi = rr.get("builtin") or {}
                    sb = rr.get("sandbox") or {}
                    chk("R1 真渲染：qq_chat_import 专属页渲染出导入页（无沙箱报错、零 iframe）",
                        bi.get("iframe") is False
                        and "环境检测" in (bi.get("html") or "")
                        and "隔离库中的会话" in (bi.get("html") or "")
                        and "页面脚本出错了" not in (bi.get("html") or "")
                        and "插件设置页加载失败" not in (bi.get("html") or ""),
                        {k: (v[:200] if isinstance(v, str) else v)
                         for k, v in bi.items()})
                    chk("R2 真渲染：自带 page.js 的插件仍渲染在 sandbox=allow-scripts 的 iframe 里",
                        sb.get("iframe") is True
                        and sb.get("sandbox") == "allow-scripts"
                        and sb.get("srcdocHasFn") is True, sb)
    finally:
        # 无头浏览器是一棵进程树：用 qq_proctree.stop_tree 结整棵并等退出（走查 W3）；
        # 管理台实例 terminate → wait → kill。都不对已退出的进程号动手。
        if br_proc is not None:
            try:
                if br_proc.poll() is None:
                    qq_proctree.stop_tree(br_proc.pid, 10)
            except Exception:
                pass
        if ui_proc is not None:
            try:
                if ui_proc.poll() is None:
                    ui_proc.terminate()
                    try:
                        ui_proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        ui_proc.kill()
            except Exception:
                pass
        if ui_log is not None and not ui_log.closed:
            ui_log.close()

# ============================================================ E 组·真进程
E_TMP = pathlib.Path(tempfile.mkdtemp(prefix="p17_e_", dir=str(_AUDIT_BASE)))
_OUR_TEMP.append(str(E_TMP))
busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
busy.bind(("127.0.0.1", 0))
busy_port = busy.getsockname()[1]
t0 = time.time()
env = dict(os.environ, QQBOT_DATA_DIR=str(E_TMP), PYTHONIOENCODING="utf-8",
           PYTHONDONTWRITEBYTECODE="1")
try:
    r = subprocess.run(
        [sys.executable, str(SRC), "--port", str(busy_port),
         "--daemon-port", str(free_port()), "--agent-port", str(free_port())],
        cwd=str(SCRIPTS), env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=30)
    elapsed = time.time() - t0
    out_all = (r.stdout or "") + (r.stderr or "")
    chk("E1 端口被占：3 秒内以退出码 3 退出",
        r.returncode == 3 and elapsed <= 3.0,
        "rc=%r elapsed=%.2fs stdout=%r" % (r.returncode, elapsed, out_all[:200]))
    chk("E2 输出（qq_services 场景即 ui.log 那条流）里有标记行",
        ("SERVICE_PORT_BUSY port=%d action=exit" % busy_port) in out_all,
        out_all[:200])
except subprocess.TimeoutExpired:
    chk("E1 端口被占：3 秒内以退出码 3 退出", False, "30 秒没退出（挂住了）")
    chk("E2 输出里有标记行", False, "进程超时")
finally:
    busy.close()

# ============================================================ 收尾
def _cleanup():
    """按精确路径逐个删自己建的临时目录；进程只对还在跑的自家 Popen 对象
    （poll() is None）补一刀 .kill()——不对已退出的进程号动手，防进程号被
    别的进程复用时误杀（走查 W3）。不用 taskkill。"""
    killed = []
    for tag, proc in _OUR_PROCS:
        try:
            if proc.poll() is None:
                proc.kill()
                killed.append(tag)
        except Exception:
            pass
    ok_all = True
    for d in _OUR_TEMP:
        shutil.rmtree(d, ignore_errors=True)
        if os.path.isdir(d):
            ok_all = False
    return ok_all, killed


print("汇总：%d 项失败" % len(fails))
if not fails:
    ok, killed = _cleanup()
    if ok:
        print("cleaned: %d 个临时目录全删；补杀进程 %s"
              % (len(_OUR_TEMP), ",".join(killed) or "无"))
    else:
        left = [d for d in _OUR_TEMP if os.path.isdir(d)]
        print("CLEANUP_FAIL 没删掉：%s" % left)
        sys.exit(2)
sys.exit(1 if fails else 0)
