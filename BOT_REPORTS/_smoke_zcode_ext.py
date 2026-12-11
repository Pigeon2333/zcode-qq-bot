# -*- coding: utf-8 -*-
"""冒烟：ZCode 插件 qq-bot 的清单 extension/slots、斜杠命令与扩展逻辑（单号 Z1）。

自包含：node 测试脚本全文作为字符串常量 JS_TEST 内嵌在本文件里，运行时照
_smoke_plugin_page_dispatch.run_node 的做法写进一次性临时目录、subprocess 调
node 跑、跑完删；仓库里不留 .cjs、不依赖任何仓库外文件。

用法：
  python BOT_REPORTS/_smoke_zcode_ext.py              默认＝只跑工作区一遍，
      把内嵌脚本的每一条断言原样转发成 PASS/FAIL 行（退出码按有无 FAIL 定），
      不跑基线对照、不碰 git；「原键与基线逐项相同」用的基线清单内嵌为
      EMBEDDED_BASE_MANIFEST（6958dec 时的 plugin.json 原文）。
  python BOT_REPORTS/_smoke_zcode_ext.py --base <git提交号|已导出的插件目录>
      额外跑基线对照：基线应当出 FAIL（RED），工作区应当全 PASS（GREEN），
      结果打一行 PASS/FAIL 汇总，FAIL 明细以 DETAIL 跟在后面。施工证据用。

不连 3001/39763/39764/39765；假状态服务监听系统分配的临时端口；QQBOT_DATA_DIR
由内嵌脚本指向其自建的一次性目录并在结束前删除，不读写真实数据目录。
"""
import argparse
import pathlib
import shutil
import subprocess
import sys
import tempfile

BASE = pathlib.Path(__file__).resolve().parent.parent

# 6958dec 时的 plugin.json 原文（施工时经 git archive 验证过的基线快照），
# 供 ①j「原有键与基线逐项相同」在日常回归中使用，避免默认路径依赖 git。
EMBEDDED_BASE_MANIFEST = """{
  "name": "qq-bot",
  "version": "0.2.0",
  "description": "QQ 群聊 AI 机器人：人设、指定群友风格模仿、长期记忆、联网搜索、看图、表情包自管理",
  "author": { "name": "HP" },
  "skills": "./skills",
  "ui": {
    "surfaces": [
      {
        "id": "admin",
        "title": { "en": "QQ Bot", "zh-CN": "QQ 机器人" },
        "server": "qq-bot",
        "resourceUri": "ui://qq-bot/panel.html",
        "availability": "session"
      }
    ]
  }
}
"""

JS_TEST = r"""
"use strict";
/* Z1 测试脚本（由 BOT_REPORTS/_smoke_zcode_ext.py 内嵌携带，不单独落仓库）。
 * 用法：node <本文件> <插件目录> [基线plugin.json路径]
 * 覆盖：清单 extension/slots 校验规则、斜杠命令文件、扩展逻辑（假 ctx + 本地假状态服务）。
 * 输出行以 PASS / FAIL 开头；退出码恒为 0（由调用方数行）。
 * 不连 3001/39763/39764/39765：假服务监听系统分配的临时端口，
 * QQBOT_DATA_DIR 指向脚本自建的一次性目录，结束时删除。 */

const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");

const pluginDir = path.resolve(process.argv[2] || ".");
const baselineJsonPath = process.argv[3] ? path.resolve(process.argv[3]) : null;

let passCount = 0;
let failCount = 0;
function chk(name, cond) {
  if (cond) { passCount += 1; console.log("PASS " + name); }
  else { failCount += 1; console.log("FAIL " + name); }
}
function eq(a, b) { return JSON.stringify(a) === JSON.stringify(b); }
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
async function waitFor(fn, ms) {
  const deadline = Date.now() + ms;
  while (Date.now() < deadline) { if (fn()) return true; await sleep(20); }
  return fn();
}

/* ---------------- ① 清单 ---------------- */

let manifest = null;
try {
  manifest = JSON.parse(fs.readFileSync(path.join(pluginDir, ".zcode-plugin", "plugin.json"), "utf8"));
  chk("①a 清单 JSON 可解析", true);
} catch (e) {
  chk("①a 清单 JSON 可解析 (" + e.message + ")", false);
}

const CID_RE = /^[a-z0-9._-]{1,64}$/;
const ICON_RE = /^[a-z0-9-]{1,48}$/;

if (manifest) {
  const extBlock = manifest.extension || null;
  const slots = manifest.slots || null;
  const cmds = (extBlock && extBlock.contributes && extBlock.contributes.commands) || [];
  const views = (extBlock && extBlock.contributes && extBlock.contributes.views) || [];
  const cs = (slots && Array.isArray(slots["composer.status"])) ? slots["composer.status"] : [];
  const nav = (slots && Array.isArray(slots["nav.primary"])) ? slots["nav.primary"] : [];
  const engines = extBlock && extBlock.engines && extBlock.engines.zcode;

  chk("①b extension.engines.zcode 存在且主版本为 1",
    typeof engines === "string" && /^(\^|~|>=)?1\./.test(engines));
  chk("①c extension.main 是插件根内相对路径（./ 开头、无 ..）",
    !!(extBlock && typeof extBlock.main === "string" &&
       extBlock.main.startsWith("./") && !extBlock.main.includes("..")));
  chk("①d activationEvents 含 onAvailable",
    !!(extBlock && Array.isArray(extBlock.activationEvents) &&
       extBlock.activationEvents.includes("onAvailable")));
  chk("①e contributes.commands 恰一条 open-console、id/title 合规",
    cmds.length === 1 && cmds[0].id === "open-console" && CID_RE.test(cmds[0].id) &&
    !!cmds[0].title && (typeof cmds[0].title === "string" || typeof cmds[0].title === "object"));
  chk("①f contributes.views 恰一条 console、id/icon 合规（icon=bot）",
    views.length === 1 && views[0].id === "console" && CID_RE.test(views[0].id) &&
    views[0].icon === "bot" && ICON_RE.test(views[0].icon));
  chk("①g composer.status 恰 1 项且 target 恰一个键、指向已声明的 command",
    cs.length === 1 && cs[0].target && Object.keys(cs[0].target).length === 1 &&
    typeof cs[0].target.command === "string" &&
    cmds.some((c) => c.id === cs[0].target.command));
  chk("①h nav.primary 恰 1 项且 target 恰一个键、指向已声明的 view",
    nav.length === 1 && nav[0].target && Object.keys(nav[0].target).length === 1 &&
    typeof nav[0].target.view === "string" &&
    views.some((v) => v.id === nav[0].target.view));
  chk("①i slots 项 id 与 icon 合规、slot 名都是宿主已知插槽",
    cs.concat(nav).every((it) => CID_RE.test(it.id) && (!it.icon || ICON_RE.test(it.icon))) &&
    (!slots || Object.keys(slots).every((k) =>
      ["composer.status", "sidePane.launcher", "nav.primary", "file.viewer", "composer.mention"].includes(k))));
  chk("①k 版本号为 0.2.1", manifest.version === "0.2.1");

  if (baselineJsonPath) {
    try {
      const base = JSON.parse(fs.readFileSync(baselineJsonPath, "utf8"));
      let diffKey = "";
      const same = Object.keys(base).every((k) => {
        if (k === "name" || k === "version") return true;
        if (!eq(base[k], manifest[k])) { diffKey = k; return false; }
        return true;
      });
      chk("①j 原有键与基线逐项相同（name/version 除外）" + (same ? "" : "（差异键：" + diffKey + "）"), same);
    } catch (e) {
      chk("①j 原有键与基线逐项相同（读基线失败：" + e.message + "）", false);
    }
  }
}

/* ---------------- ② 斜杠命令 ---------------- */

const CMD_NAME_RE = /^[a-z0-9][a-z0-9_:-]{0,63}$/;
const FM_KEYS = new Set(["description", "argument-hint", "allowed-tools", "model", "skills", "disable-noninteractive"]);

function readCmd(name) {
  const p = path.join(pluginDir, "commands", name + ".md");
  let raw;
  try { raw = fs.readFileSync(p, "utf8"); } catch (e) { return null; }
  const m = raw.match(/^---\r?\n([\s\S]*?)\r?\n---\r?\n?([\s\S]*)$/);
  if (!m) return { fm: null, body: raw };
  const fm = {};
  for (const line of m[1].split(/\r?\n/)) {
    const kv = line.match(/^([A-Za-z0-9_-]+)\s*:\s*(.*)$/);
    if (kv) fm[kv[1]] = kv[2].trim();
  }
  return { fm, body: m[2] };
}

for (const name of ["qq", "qqstatus", "qqpause"]) {
  const c = readCmd(name);
  chk("②" + name + " 命令文件存在且文件名合规", !!c && CMD_NAME_RE.test(name));
  chk("②" + name + " frontmatter 只有允许的键且 description 非空",
    !!(c && c.fm && Object.keys(c.fm).length > 0 &&
       Object.keys(c.fm).every((k) => FM_KEYS.has(k)) &&
       typeof c.fm.description === "string" && c.fm.description.length > 0));
  if (name === "qq") chk("②qq 正文含 $ARGUMENTS", !!(c && c.body && c.body.includes("$ARGUMENTS")));
}

/* ---------------- ③ 扩展逻辑（假 ctx + 假状态服务） ---------------- */

const THREE_FAILS = [
  "③0 扩展模块可加载并导出 activate",
  "③a activate 一秒内返回",
  "③b 注册了 command open-console 与 view console（entry 指 view.html）",
  "③c 状态四情形：在线/连接中/已暂停/没在运行 的文字正确且 text≤40、tooltip≤200",
  "③d 连续失败按「没在运行」显示、查询失败不杀定时器（恢复后继续更新）",
  "③e ctx 缺 slots 时 activate 不抛",
  "③f deactivate 后不再查询",
  "③g 管理台地址拼接正确（ui_port/ui_token 来自临时数据目录）",
  "③g 无 ui_token 时返回 null",
  "③g 令牌与真实令牌不出现在任何 log 字符串",
  "③g 危险令牌在地址里是编码形态（含 %26 %20 %25 %5E %22）",
  "③h command 回调把正确地址交给打开函数；桩失败时退回 ctx.views.open",
  "③i 状态变化才打日志：在线→没在运行→在线 恰两条 info、持续失败期间不刷",
  "③i slots.update 持续被拒时同因 warn 只打一次（不刷屏）",
];

function makeCtx(withSlots) {
  const rec = { slots: [], commands: [], viewsReg: [], viewsOpen: [], warns: [], infos: [] };
  const ctx = {
    commands: { register(id, fn) { rec.commands.push({ id, fn }); } },
    views: {
      register(id, def) { rec.viewsReg.push({ id, def }); },
      open(id, scope) { rec.viewsOpen.push({ id, scope }); return Promise.resolve(); },
    },
    log: {
      warn(m) { rec.warns.push(String(m)); },
      info(m) { rec.infos.push(String(m)); },
      error() {},
    },
  };
  if (withSlots) {
    ctx.slots = { update(id, patch, scope) { rec.slots.push({ id, patch, scope }); } };
  }
  return { ctx, rec };
}

async function main() {
  process.env.QQBOT_DATA_DIR = ""; // 防串台：先清掉，下面指到一次性目录
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "z1iso_"));
  const tmpNoTok = fs.mkdtempSync(path.join(os.tmpdir(), "z1iso2_"));
  let server = null;
  let ext = null;
  try {
    ext = require(path.join(pluginDir, "extension", "main.cjs"));
    chk("③0 扩展模块可加载并导出 activate", !!(ext && typeof ext.activate === "function" && typeof ext.deactivate === "function"));
  } catch (e) {
    chk("③0 扩展模块可加载并导出 activate（" + e.message + "）", false);
  }

  if (!ext) {
    for (const n of THREE_FAILS.slice(1)) chk(n, false);
    cleanup(server, [tmp, tmpNoTok]);
    return;
  }

  /* 假状态服务：一次监听、按 mode 应答（daemon /status 与 agent /admin/status 同端口不同路径）。 */
  let mode = "online"; // online | connecting | paused | err
  let hits = 0;
  server = http.createServer((req, res) => {
    hits += 1;
    if (mode === "err") { req.socket.destroy(); return; }
    const ok = mode !== "err";
    if (req.url === "/status") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({
        ok, ws_connected: mode !== "connecting",
        stats: { received: 11, sent: 7 },
      }));
    } else if (req.url === "/admin/status") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok, paused: mode === "paused" }));
    } else {
      res.writeHead(404); res.end("{}");
    }
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const port = server.address().port;
  fs.writeFileSync(path.join(tmp, "app_config.json"),
    JSON.stringify({ daemon_port: port, agent_admin_port: port, ui_port: 45680 }));
  fs.writeFileSync(path.join(tmp, "token"), "smoketoken");
  const DANGER_TOK = "a&b c%d^e\"f"; // 含 & 空格 % ^ "：编码去掉时 & 后半段会成为 cmd 第二条命令（审查 F-1）
  fs.writeFileSync(path.join(tmp, "ui_token"), DANGER_TOK);
  fs.writeFileSync(path.join(tmpNoTok, "app_config.json"), JSON.stringify({ ui_port: 45680 }));
  process.env.QQBOT_DATA_DIR = tmp;

  const A = makeCtx(true);
  ext._pollMs = 60; // 缩短轮询周期，测试跑得快；必须在 activate 之前设（activate 读取一次定终身）
  const t0 = Date.now();
  try { ext.activate(A.ctx); } catch (e) { chk("③a activate 一秒内返回（抛异常：" + e.message + "）", false); }
  chk("③a activate 一秒内返回", Date.now() - t0 < 1000);
  chk("③b 注册了 command open-console 与 view console（entry 指 view.html）",
    A.rec.commands.some((c) => c.id === "open-console") &&
    A.rec.viewsReg.some((v) => v.id === "console" &&
      v.def && typeof v.def.entry === "string" && v.def.entry.includes("view.html")));

  ext._pollMs = 60;
  chk("③ 轮询周期常量为 15000（生产值不被测试改动覆盖）", ext._internal && ext._internal.POLL_MS === 15000);

  const lastPatch = () => (A.rec.slots.length ? A.rec.slots[A.rec.slots.length - 1].patch : null);
  const lastText = () => { const p = lastPatch(); return p ? p.text : null; };
  async function expectState(label, m, wantText, tooltipNeed) {
    mode = m;
    const seen = await waitFor(() => lastText() === wantText, 3000);
    const p = lastPatch();
    const lenOk = !!(p && typeof p.text === "string" && p.text.length <= 40 &&
                     typeof p.tooltip === "string" && p.tooltip.length <= 200);
    const tipOk = tooltipNeed === undefined || !!(p && p.tooltip && p.tooltip.includes(tooltipNeed));
    chk("③c " + label + "：text=「" + wantText + "」且不超长" + (tooltipNeed ? "、tooltip 含「" + tooltipNeed + "」" : ""),
      seen && lenOk && tipOk);
  }
  await expectState("在线", "online", "机器人：在线", "已收 11");
  await expectState("连接中", "connecting", "机器人：连接中");
  await expectState("已暂停", "paused", "机器人：已暂停");

  /* 连续失败 → 没在运行；恢复 → 定时器还活着继续更新 */
  mode = "err";
  const sawDown = await waitFor(() => lastText() === "机器人：没在运行", 2000);
  chk("③d 连续失败按「没在运行」显示", sawDown);
  const n1 = A.rec.slots.length;
  mode = "online";
  const recovered = await waitFor(() => lastText() === "机器人：在线" && A.rec.slots.length > n1, 3000);
  chk("③d 查询失败不杀定时器（恢复后继续更新）", recovered);

  /* ③i 状态变化才打一条日志；持续失败期间不刷（防 15 秒轮询刷屏） */
  mode = "err";
  const infos0 = A.rec.infos.length;
  const warns0 = A.rec.warns.length;
  const downAgain = await waitFor(() => lastText() === "机器人：没在运行", 2000);
  await sleep(300); // 再熬约 5 轮失败
  mode = "online";
  const upAgain = await waitFor(() => lastText() === "机器人：在线" && A.rec.slots.length > n1, 3000);
  chk("③i 状态变化才打日志：在线→没在运行→在线 恰两条 info、持续失败期间不刷",
    downAgain && upAgain && A.rec.infos.length - infos0 === 2 && A.rec.warns.length === warns0);

  /* ③g 管理台地址拼接（不依赖激活状态）；令牌用含 & 空格 % ^ " 的危险样本 */
  const wantUrl = "http://127.0.0.1:45680/?tk=" + encodeURIComponent(DANGER_TOK);
  chk("③g 管理台地址拼接正确（ui_port/ui_token 来自临时数据目录）", ext.buildAdminUrl(tmp) === wantUrl);
  chk("③g 危险令牌在地址里是编码形态（含 %26 %20 %25 %5E %22）",
    ["%26", "%20", "%25", "%5E", "%22"].every((s) => ext.buildAdminUrl(tmp).includes(s)));
  chk("③g 无 ui_token 时返回 null", ext.buildAdminUrl(tmpNoTok) === null);

  /* ③h command 回调：桩收到正确地址；桩失败退回 ctx.views.open */
  const realOpen = ext.openBrowser;
  const stub = { urls: [], fail: false };
  ext.openBrowser = (u, done) => { stub.urls.push(u); done(stub.fail ? new Error("stub open failed") : null); };
  const cmdEntry = A.rec.commands.find((c) => c.id === "open-console");
  try { cmdEntry.fn(); } catch (e) { chk("③h command 回调不抛", false); }
  await sleep(60);
  const opens0 = A.rec.viewsOpen.length;
  stub.fail = true;
  try { cmdEntry.fn(); } catch (e) { /* 不应到这里 */ }
  await sleep(60);
  ext.openBrowser = realOpen;
  chk("③h command 回调把正确地址交给打开函数；桩失败时退回 ctx.views.open",
    stub.urls.length >= 1 && stub.urls[0] === wantUrl &&
    A.rec.viewsOpen.length === opens0 + 1 &&
    A.rec.viewsOpen[A.rec.viewsOpen.length - 1].id === "console");

  /* ③f deactivate 后不再查询 */
  ext.deactivate();
  await sleep(120); // 让在途的一轮落地
  const h1 = hits;
  await sleep(250);
  chk("③f deactivate 后不再查询", hits === h1);

  /* ③i slots.update 持续被拒时同因 warn 只打一次（审查 F-4 场景，防一天近六千行） */
  const C = makeCtx(true);
  C.ctx.slots.update = function () { throw new Error("host rejected"); };
  mode = "err";
  let threwC = false;
  try { ext.activate(C.ctx); } catch (e) { threwC = true; }
  await sleep(300); // ≥5 轮
  chk("③i slots.update 持续被拒时同因 warn 只打一次（不刷屏）",
    !threwC && C.rec.warns.filter((w) => w.includes("slots.update rejected")).length === 1);

  /* ③e ctx 缺 slots 时 activate 不抛（放最后：它会再起一个定时器，结尾统一收） */
  const B = makeCtx(false);
  let threw = false;
  try { ext.activate(B.ctx); } catch (e) { threw = true; }
  chk("③e ctx 缺 slots 时 activate 不抛", !threw);
  ext.deactivate();

  /* 令牌不出现在任何 log 字符串（含激活前后的全部 warn） */
  const allWarns = A.rec.warns.join("\n") + "\n" + B.rec.warns.join("\n");
  chk("③g 令牌不出现在任何 log 字符串",
    !allWarns.includes(DANGER_TOK) && !allWarns.includes("smoketoken") && !allWarns.includes(wantUrl));

  cleanup(server, [tmp, tmpNoTok]);
}

function cleanup(server, dirs) {
  try { server.close(); } catch (e) { /* 进程退出兜底 */ }
  for (const d of dirs) {
    try { fs.rmSync(d, { recursive: true, force: true }); } catch (e) { /* 尽力删 */ }
  }
}

main().then(() => {
  console.log("SUMMARY pass=" + passCount + " fail=" + failCount);
  process.exit(0);
}, (e) => {
  console.log("FAIL 测试脚本异常退出：" + (e && e.message ? e.message : e));
  process.exit(0);
});
"""


def run_node(js_text, tag, plugin_dir, baseline_json):
    """照 _smoke_plugin_page_dispatch.run_node 的做法：把 JS 与入参写进一次性
    目录跑 node，跑完删目录。node 不在 PATH 返回 None；超时返回假 CompletedProcess。"""
    work = pathlib.Path(tempfile.mkdtemp(prefix="Z1_node_"))
    jf = work / (tag + ".cjs")
    jf.write_text(js_text, encoding="utf-8")
    try:
        return subprocess.run(["node", str(jf), str(plugin_dir), str(baseline_json)],
                              capture_output=True, encoding="utf-8", errors="replace", timeout=120)
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="node 超时")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def count_lines(out):
    p = sum(1 for ln in out.splitlines() if ln.startswith("PASS"))
    f = sum(1 for ln in out.splitlines() if ln.startswith("FAIL"))
    return p, f


def node_available():
    try:
        nv = subprocess.run(["node", "--version"], capture_output=True,
                            encoding="utf-8", errors="replace", timeout=30)
        return nv.returncode == 0
    except (FileNotFoundError, OSError):
        return False


def run_workspace(base_json):
    """工作区一遍：把内嵌脚本的每条断言转发成 PASS/FAIL 行。返回有无 FAIL。"""
    cur_plugin = BASE / "plugins" / "qq-bot"
    r = run_node(JS_TEST, "z1_cur", cur_plugin, base_json)
    if r is None:
        print("FAIL Z1 node 无法启动（FileNotFoundError），工作区轮未跑")
        return True
    had_fail = False
    for ln in (r.stdout or "").splitlines():
        if ln.startswith("PASS"):
            print("PASS Z1 " + ln[len("PASS"):].strip())
        elif ln.startswith("FAIL"):
            had_fail = True
            print("FAIL Z1 " + ln[len("FAIL"):].strip())
    if "SUMMARY" not in (r.stdout or ""):
        print("FAIL Z1 内嵌测试脚本未正常跑完（无 SUMMARY）"
              + ("；stderr=" + (r.stderr or "")[:200] if r.stderr else ""))
        had_fail = True
    return had_fail


def base_compare(tmp, base_arg):
    """--base 对照（施工证据用）：基线应当红、工作区应当绿。一行汇总 + DETAIL 明细。"""
    base_plugin = None
    p = pathlib.Path(base_arg)
    if p.is_dir() and (p / ".zcode-plugin" / "plugin.json").is_file():
        base_plugin = p
    else:
        # 当作 git 提交号导出（git 命令只出现在这个分支；默认路径不碰 git）
        base_root = tmp / "base_git"
        base_root.mkdir(parents=True, exist_ok=True)
        arch = subprocess.run(
            ["git", "--no-optional-locks", "archive", base_arg, "plugins/qq-bot"],
            cwd=str(BASE), capture_output=True, timeout=60)
        if arch.returncode != 0:
            print("FAIL Z1 --base 基线导出失败（git archive %s）：%s"
                  % (base_arg, arch.stderr.decode("utf-8", "replace")[:200]))
            return 1
        tar = subprocess.run(["tar", "-x", "-C", str(base_root)],
                             input=arch.stdout, capture_output=True, timeout=60)
        if tar.returncode != 0:
            print("FAIL Z1 --base 基线解包失败（tar）："
                  + tar.stderr.decode("utf-8", "replace")[:200])
            return 1
        base_plugin = base_root / "plugins" / "qq-bot"
    base_json = base_plugin / ".zcode-plugin" / "plugin.json"

    rb = run_node(JS_TEST, "z1_base", base_plugin, base_json)
    if rb is None:
        print("FAIL Z1 node 无法启动（FileNotFoundError），基线轮未跑")
        return 1
    bp, bf = count_lines(rb.stdout or "")
    red_ok = bf > 0 and "SUMMARY" in (rb.stdout or "")

    rc = run_node(JS_TEST, "z1_cur_base", BASE / "plugins" / "qq-bot", base_json)
    if rc is None:
        print("FAIL Z1 node 无法启动（FileNotFoundError），工作区轮未跑")
        return 1
    cp, cf = count_lines(rc.stdout or "")
    green_ok = cf == 0 and cp > 0 and "SUMMARY" in (rc.stdout or "")

    ok = red_ok and green_ok
    print(("PASS" if ok else "FAIL")
          + " Z1 --base %s 对照：基线 RED（PASS %d/FAIL %d）+ 工作区 GREEN（PASS %d/FAIL %d）"
          % (base_arg, bp, bf, cp, cf))
    if not ok:
        for ln in list((rb.stdout or "").splitlines()) + list((rc.stdout or "").splitlines()):
            if ln.startswith("FAIL") or ln.startswith("SUMMARY"):
                print("DETAIL " + ln[:200])
    return 0 if ok else 1


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(
        description="ZCode 插件 qq-bot 扩展冒烟（单号 Z1；默认只跑工作区并逐条转发结果）")
    ap.add_argument("--base", default="",
                    help="基线（git 提交号或已导出的 plugins/qq-bot 目录）；"
                         "缺省不跑基线对照、不碰 git")
    args = ap.parse_args(argv)

    if not node_available():
        print("FAIL Z1 node 不在 PATH（本冒烟需要 node 跑内嵌测试脚本，无法静默跳过）")
        return 1

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="Z1_smoke_"))
    try:
        base_json = tmp / "embedded_base_plugin.json"
        base_json.write_text(EMBEDDED_BASE_MANIFEST, encoding="utf-8")
        if args.base:
            return base_compare(tmp, args.base)
        return 1 if run_workspace(base_json) else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
