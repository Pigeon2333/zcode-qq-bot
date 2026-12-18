# -*- coding: utf-8 -*-
"""冒烟：面板握手 _PANEL_HANDSHAKE（ZCode ready + MCP Apps SEP-1865）离线回归。
覆盖：
  H1 静态：握手脚本含三段（zcode.ready / ui/initialize / initialized 通知 /
     ping 应答）、protocolVersion 用 MCP Apps 的 2025-03-26、appInfo.name 等于
     插件清单 name、appInfo.version 等于本文件 PANEL_APP_VERSION 且与
     qq_common.APP_VERSION 同步、initialize 的 id 用 Python 侧常量；
  H2 注入位置：_with_handshake 注入到最后一个 </body> 之前 / 无 </body> 接在
     末尾 / 不碰令牌占位符；--base 时另与基线对照（注入下标一致、去掉各自
     握手后逐字节相等）；
  H3 握手全文（含注释）不含 token 字样（大小写不敏感）；
  H4 行为：node 沙箱跑握手脚本（自造 window / parent / zcode），覆盖 ready
     恰一次、顶层窗口不监听不 post、框架内恰一条 ui/initialize（逐字段）、
     应答后恰一条 initialized 且只发一次、ping 回同 id / 无 id 不回、
     source / jsonrpc / 类型不对不回不抛、postMessage 抛异常不外抛。

用法（不带参数＝对当前仓库代码，必须全绿；输出行以 PASS / FAIL 开头）：
  python _smoke_panel_handshake.py
  python _smoke_panel_handshake.py --base <基线 scripts 目录>
      # 额外对基线副本跑同一组断言；标 mcp=True 的条目在基线上应当红
      # （基线握手脚本只有 ZCode ready 一段）
  python _smoke_panel_handshake.py --mutate
      # 对临时副本逐个应用 M1-M9 变异，断言各自的预期断言变红
隔离：QQBOT_DATA_DIR 指一次性目录（import 前设置，目录名带 iso）；纯逻辑，
不连任何端口、不起任何进程；node 的 JS 与入参写在一次性临时目录，用完删。"""
import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(BASE, "plugins", "qq-bot", "scripts")
PLUGIN_JSON = os.path.join(BASE, "plugins", "qq-bot", ".zcode-plugin", "plugin.json")

OLD_DATA_DIR_ENV = os.environ.get("QQBOT_DATA_DIR")
TMP = tempfile.mkdtemp(prefix="wp32_hs_iso_data_")
NODE_TMP = tempfile.mkdtemp(prefix="wp32_hs_iso_node_")
# 必须 import 前设置：qq_mcp_server / qq_common 在 import 时读它
os.environ["QQBOT_DATA_DIR"] = TMP
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_common  # noqa: E402  只为取 APP_VERSION 对帐

PLUGIN_NAME = json.loads(
    Path(PLUGIN_JSON).read_text(encoding="utf-8"))["name"]
COMMON_VER = qq_common.APP_VERSION

fails = []
passed = 0


def chk(name, cond, detail=""):
    global passed
    ok = bool(cond)
    line = ("PASS " if ok else "FAIL ") + name
    if detail and not ok:
        line += " :: " + str(detail)[:400]
    print(line)
    if ok:
        passed += 1
    else:
        fails.append(name)


def load_server(path, tag):
    """从任意 scripts 目录 import 一份 qq_mcp_server（自包含、模块级无副作用）。"""
    name = "qq_mcp_server_wp32_" + tag
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------- 合成页面（H2 注入位置） ----------
P1 = ('<html lang="zh"><head><meta charset="utf-8"></head><body>'
      "<p>一</body><p>二</body></html>")
P2 = '<html><head></head><p>没有 body 收尾</html>'
PT = P1.replace("</body>",
                '<div data-tk="__UITOKEN__">__UITOKEN__</div></body>', 1)


def hs_js(M):
    """取模块握手脚本的 JS 本体（剥掉 <script> 包皮）。"""
    js = getattr(M, "_PANEL_HANDSHAKE", "") or ""
    m = re.search(r"<script>(.*)</script>", js, re.S)
    return m.group(1) if m else js


# ---------- H1 / H2 / H3 静态断言 ----------
def static_items(M):
    """对一份 qq_mcp_server 模块跑全部静态断言，返回条目列表。
    mcp=True 的条目＝依赖 MCP Apps 段存在；基线（握手只有 ZCode ready 一段）
    上应当红。"""
    js = getattr(M, "_PANEL_HANDSHAKE", "") or ""
    iid = getattr(M, "_PANEL_APP_INIT_ID", None)
    ver = getattr(M, "PANEL_APP_VERSION", None)
    m = re.search(r"appInfo:\s*\{name:\s*'([^']*)',\s*version:\s*'([^']*)'", js)
    items = []

    def add(name, ok, mcp, detail=""):
        items.append({"name": name, "ok": bool(ok), "mcp": mcp,
                      "detail": detail})

    add("H1a ZCode 段原样保留（var zc = window.zcode / { zc.ready(); }）",
        "var zc = window.zcode;" in js and "{ zc.ready(); }" in js, False)
    add("H1b 主动发 ui/initialize（postMessage 里的 method 形状）",
        "method: 'ui/initialize'" in js, True)
    add("H1c 发 ui/notifications/initialized（postMessage 里的 method 形状）",
        "method: 'ui/notifications/initialized'" in js, True)
    add("H1d 含 ping 应答（d.method === 'ping' + result: {}）",
        "d.method === 'ping'" in js and "result: {}" in js, True)
    add("H1e protocolVersion 用 MCP Apps 的 2025-03-26",
        "protocolVersion: '2025-03-26'" in js, True)
    add("H1f appInfo.name 等于插件清单 name（%s）" % PLUGIN_NAME,
        bool(m) and m.group(1) == PLUGIN_NAME, True,
        "" if m else "脚本里没抓到 appInfo {name, version} 形状")
    add("H1g PANEL_APP_VERSION 与 qq_common.APP_VERSION 同步（%s）" % COMMON_VER,
        ver == COMMON_VER, True, "PANEL_APP_VERSION=%r" % (ver,))
    add("H1h 脚本 appInfo.version 等于 PANEL_APP_VERSION",
        bool(m) and bool(ver) and m.group(2) == ver, True)
    add("H1i initialize 的 id 用 Python 常量 _PANEL_APP_INIT_ID（监听处与主动 post 处各一）",
        isinstance(iid, int) and ("d.id === %d" % iid) in js
        and ("id: %d," % iid) in js, True)

    # H2 注入位置（不靠基线的静态钉法）
    hs = getattr(M, "_PANEL_HANDSHAKE", "")
    inject = getattr(M, "_with_handshake", None)
    ok_pos = callable(inject) and bool(hs)
    if ok_pos:
        for pg in (P1, P2, PT):
            out = inject(pg)
            j = pg.rfind("</body>")
            i = out.find(hs)
            if j >= 0:
                ok_pos = ok_pos and i == j and out == pg[:j] + hs + pg[j:]
            else:
                ok_pos = ok_pos and out == pg + "\n" + hs
    add("H2a 注入位置：最后一个 </body> 之前；无 </body> 接在末尾", ok_pos, False)
    add("H2b 注入不改令牌占位符（__UITOKEN__ 计数不变）",
        callable(inject) and inject(PT).count("__UITOKEN__") == PT.count("__UITOKEN__"),
        False)
    add("H2c ZCode ready 包在 try/catch（兼容 _smoke_plugin_panel D4 的钉法）",
        "try {" in js and "catch" in js and "zc.ready()" in js, False)
    bad = re.search(r"token", js, re.I)
    add("H3 握手全文（含注释）不含 token 字样（大小写不敏感）", bad is None, False,
        ("命中：%s" % bad.group(0)) if bad else "")
    add("H3b 消息守卫齐（source===window.parent / 对象 / jsonrpc==='2.0'）",
        "ev.source !== window.parent" in js and "typeof d !== 'object'" in js
        and "d.jsonrpc !== '2.0'" in js, True)
    return items


def base_compare(Mm, Mb):
    """带 --base 时的注入对照（H2d/H2e）。"""
    hs_m = getattr(Mm, "_PANEL_HANDSHAKE", "")
    hs_b = getattr(Mb, "_PANEL_HANDSHAKE", "")
    ok_pos = True
    ok_strip = True
    for pg in (P1, P2, PT):
        om = Mm._with_handshake(pg)
        ob = Mb._with_handshake(pg)
        ok_pos = ok_pos and om.find(hs_m) == ob.find(hs_b)
        ok_strip = ok_strip and om.replace(hs_m, "", 1) == ob.replace(hs_b, "", 1)
    chk("[base] H2d 注入下标与基线一致（合成页三种）", ok_pos)
    chk("[base] H2e 去掉各自握手后逐字节相等（令牌占位符处理同基线）", ok_strip)


# ---------- H4 行为（node 沙箱） ----------
NODE_JS = r"""
'use strict';
const fs = require('fs');
const payload = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const out = [];
for (const c of payload.cases) {
  const st = { readyCalls: 0, childPosts: [], selfPosts: [], listeners: 0,
               threwLoad: null, threwDispatch: null, afterLoadPosts: 0 };
  const parentWin = {
    postMessage: function (msg, origin) {
      if (c.parentPostThrows) { throw new Error('post refused'); }
      st.childPosts.push({ msg: msg, origin: String(origin) });
    }
  };
  const msgFns = [];
  const win = {
    addEventListener: function (type, fn) {
      st.listeners += 1; msgFns.push({ type: type, fn: fn });
    },
    postMessage: function (msg, origin) {
      st.selfPosts.push({ msg: msg, origin: String(origin) });
    }
  };
  win.parent = c.topLevel ? win : parentWin;
  if (c.hasZcode) { win.zcode = { ready: function () { st.readyCalls += 1; } }; }
  try { new Function('window', payload.script)(win); }
  catch (e) { st.threwLoad = String((e && e.message) || e); }
  st.afterLoadPosts = st.childPosts.length;
  for (const inc of (c.incoming || [])) {
    try {
      const source = (inc.source === 'other')
        ? { postMessage: function () {} } : win.parent;
      for (const l of msgFns) {
        if (l.type === 'message') { l.fn({ source: source, data: inc.data }); }
      }
    } catch (e) { st.threwDispatch = String((e && e.message) || e); }
  }
  out.push({ name: c.name, st: st });
}
process.stdout.write(JSON.stringify(out));
"""


def build_cases(init_id):
    def irep():
        return {"jsonrpc": "2.0", "id": init_id, "result": {}}

    def par(data):
        return {"source": "parent", "data": data}

    def oth(data):
        return {"source": "other", "data": data}

    return [
        {"name": "H4-1", "hasZcode": True},
        {"name": "H4-2", "hasZcode": False},
        {"name": "H4-3", "hasZcode": True, "topLevel": True},
        {"name": "H4-4", "hasZcode": False},
        {"name": "H4-6", "incoming": [par(irep())]},
        {"name": "H4-7", "incoming": [par(irep()), par(irep())]},
        {"name": "H4-8", "incoming": [par({"jsonrpc": "2.0", "method": "ping", "id": 123})]},
        {"name": "H4-9", "incoming": [par({"jsonrpc": "2.0", "method": "ping", "id": "s1"})]},
        {"name": "H4-10", "incoming": [par({"jsonrpc": "2.0", "method": "ping"})]},
        {"name": "H4-11", "incoming": [oth(irep()), oth({"jsonrpc": "2.0", "method": "ping", "id": 5})]},
        {"name": "H4-12", "incoming": [par({"jsonrpc": "1.0", "id": init_id, "result": {}}),
                                       par({"jsonrpc": "1.0", "method": "ping", "id": 6})]},
        {"name": "H4-13", "incoming": [par("hello"), par(42), par(None)]},
        {"name": "H4-14", "parentPostThrows": True,
         "incoming": [par(irep()), par({"jsonrpc": "2.0", "method": "ping", "id": 8})]},
    ]


# H4 条目名 → 完整标题（三种模式共用，变异预期按短名引用）
H4_TITLES = {
    "H4-1": "H4-1 zcode.ready 恰好被调一次、不抛错",
    "H4-2": "H4-2 没有 window.zcode 时不抛错",
    "H4-3": "H4-3 顶层窗口：不注册监听、零 post、ready 仍调一次",
    "H4-4": "H4-4 框架内恰一条 ui/initialize（逐字段：jsonrpc/id/method/protocolVersion/appInfo.name/appInfo.version/appCapabilities）",
    "H4-5": "H4-5 initialize 只经 window.parent 发出、targetOrigin=*",
    "H4-6": "H4-6 宿主应答 → 恰一条 ui/notifications/initialized（params 空、无 id）",
    "H4-7": "H4-7 同一应答重复投递 → initialized 只发一次",
    "H4-8": "H4-8 ping 数字 id → 回同 id 空 result",
    "H4-9": "H4-9 ping 字符串 id → 回同 id 空 result",
    "H4-10": "H4-10 不带 id 的 ping 不回",
    "H4-11": "H4-11 source 不是 window.parent 的消息不回、不抛",
    "H4-12": "H4-12 jsonrpc 非 2.0 不回、不抛",
    "H4-13": "H4-13 字符串/数字/null 消息不回、不抛",
    "H4-14": "H4-14 parent.postMessage 抛异常时脚本不向外抛",
}
# 基线（只有 ZCode 段）上应当红的 H4 条目
H4_MCP = {"H4-4", "H4-5", "H4-6", "H4-7", "H4-8", "H4-9", "H4-10",
          "H4-11", "H4-12", "H4-13"}


def behavior_items(M, res):
    """按 node 沙箱各场景的状态评断言，返回条目列表（与 static_items 同形状）。"""
    iid = getattr(M, "_PANEL_APP_INIT_ID", None)
    ver = getattr(M, "PANEL_APP_VERSION", None)
    items = []

    def add(key, ok, detail=""):
        items.append({"name": H4_TITLES[key], "ok": bool(ok),
                      "mcp": key in H4_MCP, "detail": detail})

    def get(key):
        return res.get(key) or {}

    def anchor(st):
        # 「不回」类断言的锚：框架内先真发出过 ui/initialize，基线（0 条）直接红
        return st.get("afterLoadPosts") == 1

    def replies(st):
        return [p["msg"] for p in (st.get("childPosts") or [])
                if isinstance(p["msg"], dict) and "method" not in p["msg"]]

    def bymethod(st, meth):
        return [p for p in (st.get("childPosts") or [])
                if isinstance(p["msg"], dict) and p["msg"].get("method") == meth]

    st = get("H4-1")
    add("H4-1", st.get("readyCalls") == 1 and st.get("threwLoad") is None, st)
    st = get("H4-2")
    add("H4-2", st.get("threwLoad") is None and st.get("readyCalls") == 0, st)
    st = get("H4-3")
    add("H4-3", st.get("listeners") == 0 and not st.get("childPosts")
        and not st.get("selfPosts") and st.get("readyCalls") == 1
        and st.get("threwLoad") is None, st)
    st = get("H4-4")
    ps = st.get("childPosts") or []
    m0 = ps[0]["msg"] if ps else None
    ai = (m0 or {}).get("params", {}).get("appInfo", {}) if isinstance(m0, dict) else {}
    ok44 = (st.get("threwLoad") is None and st.get("afterLoadPosts") == 1
            and isinstance(m0, dict)
            and m0.get("jsonrpc") == "2.0" and m0.get("id") == iid
            and m0.get("method") == "ui/initialize"
            and isinstance(m0.get("params"), dict)
            and m0["params"].get("protocolVersion") == "2025-03-26"
            and ai.get("name") == PLUGIN_NAME and ai.get("version") == ver
            and m0["params"].get("appCapabilities") == {})
    add("H4-4", ok44, {"posts": ps[:2], "initId": iid, "threwLoad": st.get("threwLoad")})
    ok45 = (not st.get("selfPosts") and len(ps) == 1
            and ps and ps[0].get("origin") == "*")
    add("H4-5", ok45, {"selfPosts": st.get("selfPosts"),
                       "origin": ps[0].get("origin") if ps else None})
    st = get("H4-6")
    ps = st.get("childPosts") or []
    note = bymethod(st, "ui/notifications/initialized")
    ok46 = (st.get("threwDispatch") is None and len(ps) == 2
            and len(bymethod(st, "ui/initialize")) == 1 and len(note) == 1
            and note and note[0]["msg"].get("jsonrpc") == "2.0"
            and note[0]["msg"].get("params") == {}
            and "id" not in note[0]["msg"]
            and note[0]["origin"] == "*")
    add("H4-6", ok46, {"posts": ps, "threwDispatch": st.get("threwDispatch")})
    st = get("H4-7")
    ps = st.get("childPosts") or []
    add("H4-7", st.get("threwDispatch") is None and len(ps) == 2
        and len(bymethod(st, "ui/notifications/initialized")) == 1,
        {"posts": ps})
    st = get("H4-8")
    rep = replies(st)
    add("H4-8", anchor(st) and st.get("threwDispatch") is None and len(rep) == 1
        and rep and rep[0].get("jsonrpc") == "2.0" and rep[0].get("id") == 123
        and rep[0].get("result") == {}, {"posts": st.get("childPosts")})
    st = get("H4-9")
    rep = replies(st)
    add("H4-9", anchor(st) and st.get("threwDispatch") is None and len(rep) == 1
        and rep and rep[0].get("jsonrpc") == "2.0" and rep[0].get("id") == "s1"
        and rep[0].get("result") == {}, {"posts": st.get("childPosts")})
    st = get("H4-10")
    add("H4-10", anchor(st) and st.get("threwDispatch") is None
        and len(st.get("childPosts") or []) == 1 and not replies(st),
        {"posts": st.get("childPosts")})
    st = get("H4-11")
    add("H4-11", anchor(st) and st.get("threwDispatch") is None
        and len(st.get("childPosts") or []) == 1 and not replies(st),
        {"posts": st.get("childPosts")})
    st = get("H4-12")
    add("H4-12", anchor(st) and st.get("threwDispatch") is None
        and len(st.get("childPosts") or []) == 1 and not replies(st),
        {"posts": st.get("childPosts")})
    st = get("H4-13")
    add("H4-13", anchor(st) and st.get("threwDispatch") is None
        and len(st.get("childPosts") or []) == 1 and not replies(st),
        {"posts": st.get("childPosts")})
    st = get("H4-14")
    add("H4-14", st.get("threwLoad") is None and st.get("threwDispatch") is None
        and not st.get("selfPosts"), st)
    return items


def run_node_cases(M, tag):
    """把握手脚本交给 node 沙箱跑全部场景；返回 {场景名: state}，失败返回 None。"""
    payload = {"script": hs_js(M),
               "cases": build_cases(getattr(M, "_PANEL_APP_INIT_ID", 0) or 0)}
    jf = os.path.join(NODE_TMP, "hs_%s.js" % tag)
    pf = os.path.join(NODE_TMP, "hs_%s.json" % tag)
    with open(jf, "w", encoding="utf-8") as f:
        f.write(NODE_JS)
    with open(pf, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    try:
        r = subprocess.run(["node", jf, pf], capture_output=True, text=True,
                           encoding="utf-8", timeout=120, cwd=NODE_TMP)
    except FileNotFoundError:
        chk("H4 node 不可用（行为断言全红）", False, "node 命令不存在")
        return None
    except subprocess.TimeoutExpired as e:
        chk("H4 node 超时", False, repr(((e.stderr or b"") + (e.stdout or b""))[-300:]))
        return None
    if r.returncode != 0 or not r.stdout.strip():
        chk("H4 node 运行失败", False, ((r.stderr or "") + (r.stdout or ""))[-600:])
        return None
    try:
        arr = json.loads(r.stdout)
    except ValueError:
        chk("H4 node 输出不是 JSON", False, r.stdout[:400])
        return None
    return {row["name"]: row["st"] for row in arr}


def print_items(items, mode):
    """mode='green'：逐条原样判；mode='base'：mcp 条目应当红、其余应当绿。"""
    def dstr(d):
        return d if isinstance(d, str) else json.dumps(d, ensure_ascii=False, default=str)
    for it in items:
        det = dstr(it["detail"]) if it["detail"] else ""
        if mode == "base" and it["mcp"]:
            chk("[base] %s（基线应红）" % it["name"], not it["ok"],
                ("基线意外为绿 :: " + det) if det else "基线意外为绿")
        elif mode == "base":
            chk("[base] %s（基线应绿）" % it["name"], it["ok"],
                ("基线意外为红 :: " + det) if det else "基线意外为红")
        else:
            chk(it["name"], it["ok"], det)


def run_all_checks(M, mode, cur=None):
    items = static_items(M)
    res = run_node_cases(M, mode)
    if res is not None:
        items = items + behavior_items(M, res)
    print_items(items, "base" if mode == "base" else "green")
    if mode == "base" and cur is not None:
        base_compare(cur, M)   # (当前模块, 基线模块)：注入下标与剥离后逐字节对照
    return items


# ---------- 变异（M1-M9）：对临时副本做精确文本替换 ----------
# 每条：(短名, 说明, [(旧文本, 新文本)...], 预期被抓住的断言短名列表)
MUTATIONS = [
    # M1：去掉 ZCode 段的两处调用（锚点是 JS 子串，各在源文件唯一）
    ("M1", "去掉 ZCode 段", [
        ("var zc = window.zcode;", ""),
        ("{ zc.ready(); }", ""),
    ], ["H1a", "H2c", "H4-1", "H4-3"]),
    # M2：整块删掉 ui/initialize 的主动 post（锚点是 4 行源码；JS 行内的 \n
    # 在源文件里是字面反斜杠+n，所以这里写成 \\n，行间才是真换行）
    ("M2", "不发 ui/initialize", [
        ('    "      window.parent.postMessage({\\n"\n'
         '    "        jsonrpc: \'2.0\', id: @@INIT_ID@@, method: \'ui/initialize\',\\n"\n'
         '    "        params: {protocolVersion: \'2025-03-26\', appInfo: {name: \'qq-bot\', version: \'@@VERSION@@\'}, appCapabilities: {}}\\n"\n'
         '    "      }, \'*\');\\n"', ''),
    ], ["H1b", "H1e", "H1f", "H1h", "H1i",
        "H4-4", "H4-5", "H4-6", "H4-7", "H4-8", "H4-9",
        "H4-10", "H4-11", "H4-12", "H4-13"]),
    ("M3", "应答后不发 initialized", [
        ("            window.parent.postMessage({jsonrpc: '2.0', method: 'ui/notifications/initialized', params: {}}, '*');",
         "void 0;"),
    ], ["H1c", "H4-6", "H4-7"]),
    ("M4", "initialized 可以重复发", [
        ("if (inited) { return; }", ""),
        ("inited = true;", ""),
    ], ["H4-7"]),
    ("M5", "ping 不回", [
        ("            window.parent.postMessage({jsonrpc: '2.0', id: d.id, result: {}}, '*');",
         "void 0;"),
    ], ["H1d", "H4-8", "H4-9"]),
    ("M6", "不校验 ev.source", [
        (" || ev.source !== window.parent", ""),
    ], ["H3b", "H4-11"]),
    ("M7", "脚本里混进 token 字样", [
        ("不含令牌、不含任何", "不含 token、不含任何"),
    ], ["H3"]),
    ("M8", "PANEL_APP_VERSION 与 APP_VERSION 不同步", [
        ('PANEL_APP_VERSION = "0.5.30"', 'PANEL_APP_VERSION = "0.5.29"'),
    ], ["H1g"]),
    ("M9", "protocolVersion 用了宿主层的 2025-11-25", [
        ("2025-03-26", "2025-11-25"),
    ], ["H1e", "H4-4"]),
]


def run_mutations():
    src_path = os.path.join(SCRIPTS, "qq_mcp_server.py")
    with open(src_path, "r", encoding="utf-8") as f:
        src = f.read()
    for idx, (short, label, repls, expected) in enumerate(MUTATIONS, 1):
        applied = True
        for old, _new in repls:
            n = src.count(old)
            if n != 1:
                chk("M%d %s：锚点未唯一命中（出现 %d 次）" % (idx, label, n),
                    False, old[:100])
                applied = False
        if not applied:
            continue
        text = src
        for old, new in repls:
            text = text.replace(old, new, 1)
        mdir = os.path.join(NODE_TMP, "mut_m%d" % idx)
        os.makedirs(mdir, exist_ok=True)
        mpath = os.path.join(mdir, "qq_mcp_server.py")
        with open(mpath, "w", encoding="utf-8") as f:
            f.write(text)
        MM = load_server(mpath, "mut%d" % idx)
        items = static_items(MM)
        res = run_node_cases(MM, "mut%d" % idx)
        if res is not None:
            items = items + behavior_items(MM, res)
        reds = set()
        for it in items:
            nm = it["name"].split(" ")[0]
            if not it["ok"]:
                reds.add(nm)
        missing = [e for e in expected if e not in reds]
        caught = [e for e in expected if e in reds]
        extra = sorted(reds - set(expected) - {"H4-14"})
        chk("M%d %s → 被抓住（%s）" % (idx, label, ", ".join(caught) or "无"),
            not missing,
            ("未抓住：%s" % missing) if missing
            else (("计划外变红：%s" % extra) if extra else ""))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="",
                    help="基线 scripts 目录（git archive 导出的副本）；"
                         "带上才跑基线对照块")
    ap.add_argument("--mutate", action="store_true",
                    help="对临时副本逐个应用 M1-M9 变异，断言各自变红")
    args = ap.parse_args()

    print("WP-32 面板握手冒烟：插件名=%s qq_common.APP_VERSION=%s" % (PLUGIN_NAME, COMMON_VER))
    # 当前代码（不带参数的回归路径跑的就是这一段，必须全绿）
    cur = load_server(os.path.join(SCRIPTS, "qq_mcp_server.py"), "cur")
    run_all_checks(cur, "cur")

    if args.base:
        bsrc = os.path.join(args.base, "qq_mcp_server.py")
        if not os.path.isfile(bsrc):
            chk("[base] --base 目录里找不到 qq_mcp_server.py", False, args.base)
        else:
            run_all_checks(load_server(bsrc, "base"), "base", cur=cur)

    if args.mutate:
        run_mutations()


try:
    main()
finally:
    # 收尾放在 finally：任何一步崩了也要清自己的临时目录（精确路径）
    shutil.rmtree(TMP, ignore_errors=True)
    shutil.rmtree(NODE_TMP, ignore_errors=True)
    if OLD_DATA_DIR_ENV is not None:
        os.environ["QQBOT_DATA_DIR"] = OLD_DATA_DIR_ENV
    else:
        os.environ.pop("QQBOT_DATA_DIR", None)
sys.exit(1 if fails else 0)
