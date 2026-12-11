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
  python BOT_REPORTS/_smoke_zcode_ext.py --plugin <插件目录>
      对指定插件目录（变异副本）跑同一套内嵌断言并逐条转发，变异对照用；
      默认不带此参数＝只跑仓库工作区，不依赖任何仓库外路径。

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
function chk(name, cond, detail) {
  if (cond) { passCount += 1; console.log("PASS " + name); }
  else { failCount += 1; console.log("FAIL " + name + (detail !== undefined ? " | " + detail : "")); }
}
function eq(a, b) { return JSON.stringify(a) === JSON.stringify(b); }
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
async function waitFor(fn, ms) {
  const deadline = Date.now() + ms;
  while (Date.now() < deadline) { if (fn()) return true; await sleep(20); }
  return fn();
}
/* 等 p 落定，最多等 ms 毫秒；返回 {done, er}（超时未落定 done=false，不吊死整个测试）。 */
async function settleWithin(p, ms) {
  let done = false; let er = null;
  const t = p.then(() => { done = true; }, (e) => { done = true; er = e; });
  await Promise.race([t, sleep(ms)]);
  return { done, er };
}
/* 记录 server 收下的连接，close 时移除；收尾统一 destroy，防 keep-alive 挂住进程。 */
function trackSocks(srv) {
  srv._socks = new Set();
  srv.on("connection", (s) => { srv._socks.add(s); s.on("close", () => srv._socks.delete(s)); });
  return srv;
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
  "③t 总时限常量为 5000（生产值不被测试改动覆盖）",
  "③t 慢吐对端在总时限内失败返回（总时限收场，不无限拖轮）",
  "③w 同因首次记一条、1 小时内不重复、过窗重记；换因立即记（假时钟）",
  "③w 轮询实测：持续被拒时降频为窗口首条（首条+过窗重记=2，窗内 3 轮零新增）",
  "③z 在途轮询落地不再写 slots（slots/日志零新增）",
  "③z 停用后不排下一轮（放行后零新请求打到假服务）",
  "③z2 停用后在途失败轮落地：failStreak 不虚增到 2、不翻状态不写 slots",
  "③z2 停用后放行失败不产生新请求",
  "③u 计时器计数缝存在（_internal.pendingTotalTimers）",
  "③u 成功路径落定后总时限计时器已拆",
  "③u 解析失败路径落定后计时器也已拆",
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
  let trickle = null; // 慢吐对端（③t 用）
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

  /* 假状态服务：一次监听、按 mode 应答（daemon /status 与 agent /admin/status 同端口不同路径）。
   * mode=hang：读掉请求体后挂起不回（③z「在途请求时停用」用），releaseHangs() 放行。 */
  let mode = "online"; // online | connecting | paused | err | hang
  let hits = 0;
  const hangRes = []; // hang 模式下挂起未答的 res
  function releaseHangs() {
    while (hangRes.length) {
      const res = hangRes.pop();
      try {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: true, ws_connected: true, paused: false,
                                 stats: { received: 1, sent: 1 } }));
      } catch (e) { /* 客户端已走就算了 */ }
    }
  }
  function destroyHangs() { // 放行＝失败收场（③z2：在途轮以 fetch reject 落地）
    while (hangRes.length) {
      const res = hangRes.pop();
      try { if (res.socket) res.socket.destroy(); } catch (e) { /* 尽力拆 */ }
    }
  }
  server = trackSocks(http.createServer((req, res) => {
    req.resume(); // 回包前读掉请求体（GET 无体也吞到 end）
    hits += 1;
    if (mode === "hang") { hangRes.push(res); return; }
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
    } else if (req.url === "/badjson") {
      // ③u 用：200 但不是 JSON → 客户端 JSON.parse 抛错走解析失败路径
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end("not-json{");
    } else {
      res.writeHead(404); res.end("{}");
    }
  }));
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const port = server.address().port;

  /* 慢吐对端（③t）：回 200 头后每 300ms 吐一个空格、永远不 end。300ms < 1500ms
   * socket 空闲超时，空闲超时永远不会触发；能把这一轮收场的只有整轮总时限。 */
  trickle = trackSocks(http.createServer((req, res) => {
    req.resume();
    try { res.writeHead(200, { "Content-Type": "application/json" }); } catch (e) { return; }
    const iv = setInterval(() => {
      try { res.write(" "); } catch (e) { /* 客户端断了就算了 */ }
    }, 300);
    res.on("close", () => clearInterval(iv));
  }));
  await new Promise((r) => trickle.listen(0, "127.0.0.1", r));
  const tricklePort = trickle.address().port;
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
  ext.deactivate(); // 收掉 C 的定时器，后面的人工驱动测试不再有真时钟轮询掺和

  /* ③t 整轮总时限（Z1-F-3）：慢吐对端永远不结束响应，每 300ms 有数据，
   * 1500ms 的 socket 空闲超时永不触发；只有整轮总时限能把这一轮收场。
   * 总时限经 ext._totalTimeoutMs 调小到 700ms 加速（写明做法：生产常量另用
   * 静态断言钉住为 5000，测试缝只在本块内生效、用完还原）。 */
  chk("③t 总时限常量为 5000（生产值不被测试改动覆盖）",
    !!(ext._internal && ext._internal.HTTP_TOTAL_TIMEOUT_MS === 5000));
  if (typeof (ext._internal || {}).fetchJson === "function") {
    ext._totalTimeoutMs = 700; // 测试缝：整轮总时限调小加速（生产读常量 5000）
    const t0 = Date.now();
    const out = await settleWithin(ext._internal.fetchJson(tricklePort, "tok", "/status"), 2500);
    const dt = Date.now() - t0;
    ext._totalTimeoutMs = 5000; // 还原生产值
    chk("③t 慢吐对端在总时限内失败返回（700ms+余量，实测 " + dt + "ms）",
      out.done && out.er instanceof Error && dt >= 550 && dt <= 2400,
      "done=" + out.done + " er=" + (out.er && out.er.message));
  } else {
    chk("③t 慢吐对端在总时限内失败返回（总时限收场，不无限拖轮；基线无 fetchJson 导出）", false);
  }

  /* ③w 告警降频（Z1-F-4）：同一原因（同一条消息）第一次记一条，之后 1 小时内
   * 不再重复；过了窗口重记；原因变了立即记。用假时钟（ext._now 注入），不真等
   * 1 小时。单元块直接调 warnThrottled；轮询块让 activate 的真实路径走一遍。 */
  const W = makeCtx(false);
  if (typeof (ext._internal || {}).warnThrottled === "function") {
    let wf = Date.now();
    ext._now = () => wf; // 假时钟
    ext._internal.warnThrottled(W.ctx, "③w 单元-原因甲"); // 首次 → 记
    ext._internal.warnThrottled(W.ctx, "③w 单元-原因甲"); // 同因同窗 → 不记
    wf += 30 * 60000;
    ext._internal.warnThrottled(W.ctx, "③w 单元-原因甲"); // 30min → 仍窗内不记
    wf += 31 * 60000;
    ext._internal.warnThrottled(W.ctx, "③w 单元-原因甲"); // 累计 61min → 重记
    ext._internal.warnThrottled(W.ctx, "③w 单元-原因乙"); // 换原因 → 立即记
    ext._now = null; // 还原真时钟
    const wa = W.rec.warns.filter((m) => m.includes("单元-原因甲"));
    const wb = W.rec.warns.filter((m) => m.includes("单元-原因乙"));
    chk("③w 同因首次记一条、1 小时内不重复、过窗重记；换因立即记（甲 2 条 / 乙 1 条）",
      wa.length === 2 && wb.length === 1,
      "甲=" + wa.length + " 乙=" + wb.length + " 全部=" + JSON.stringify(W.rec.warns));
  } else {
    chk("③w 同因首次记一条、1 小时内不重复、过窗重记；换因立即记（基线无 warnThrottled 导出）", false);
  }

  if (typeof (ext._internal || {}).pollOnce === "function") {
    mode = "online"; // 每轮都成功 → 每轮都尝试写 slots → 每轮都撞「被拒」告警，降频只由窗口决定
    let fakeD = Date.now() + 2 * 3600000; // 比之前真时钟告警晚 2 小时：不被真时钟那次的窗口压住
    const D = makeCtx(true);
    D.ctx.slots.update = function () { throw new Error("host rejected"); };
    ext._now = () => fakeD;
    ext._pollMs = 600000; // interval 拉到 10 分钟：测试窗口内不会自己跳，轮次全由手工驱动
    let threwD = false;
    try { ext.activate(D.ctx); } catch (e) { threwD = true; } // activate 顺带清掉上面 C 留下的停用标志
    await sleep(100); // activate 自带首轮落地：成功 → 写 slots 被拒 → 告警 #1（记在 fakeD）
    const cnt = () => D.rec.warns.filter((w) => w.includes("slots.update rejected")).length;
    const w1 = cnt();
    fakeD += 30 * 60000;
    await ext._internal.pollOnce(D.ctx); // 30min：同窗不记
    const w2 = cnt();
    fakeD += 31 * 60000;
    await ext._internal.pollOnce(D.ctx); // 累计 61min：过窗重记
    const w3 = cnt();
    fakeD += 10 * 60000;
    await ext._internal.pollOnce(D.ctx); // 新窗内不记
    const w4 = cnt();
    ext._now = null;
    ext.deactivate(); // 收掉 D 的 interval（下一块的 activate 会清停用标志）
    chk("③w 轮询实测：持续被拒时降频为窗口首条（首条+过窗重记=2，窗内 3 轮零新增）",
      !threwD && w1 === 1 && w2 === 1 && w3 === 2 && w4 === 2,
      "threw=" + threwD + " w1=" + w1 + " w2=" + w2 + " w3=" + w3 + " w4=" + w4);
  } else {
    chk("③w 轮询实测：持续被拒时降频为窗口首条（基线无 pollOnce 导出）", false);
  }

  /* ③z 停用标志（Z1-F-7）：请求在途时停用，放行后不得再写 slots、不得再起新轮。
   * 顺序照规矩：假对端卡住请求 → deactivate → 放行。 */
  mode = "hang";
  const E = makeCtx(true);
  ext._pollMs = 600000; // 人工控制节奏，interval 不参战
  let threwE = false;
  try { ext.activate(E.ctx); } catch (e) { threwE = true; }
  const reached = await waitFor(() => hangRes.length > 0, 2000); // 等请求真到阻塞点
  ext.deactivate(); // 停用：清定时器 + 置停用标志（此刻轮询还在途）
  const hitsZ = hits; // 此刻在途的 daemon 请求已计入；放行后不该再有任何新请求
  mode = "online";
  releaseHangs(); // 放行：在途请求拿到正常应答
  await sleep(150); // 让在途轮询落地
  await sleep(250); // 若误发 agent 查询或误排新轮，都会打到假服务上
  chk("③z 在途轮询落地不再写 slots（slots/状态日志零新增）",
    !threwE && reached && E.rec.slots.length === 0 && E.rec.infos.length === 0,
    "reached=" + reached + " slots=" + E.rec.slots.length + " infos=" + E.rec.infos.length);
  chk("③z 停用后不排下一轮（放行后零新请求打到假服务）", hits === hitsZ,
    "hits " + hitsZ + "→" + hits);

  /* ③z2 停用标志的失败路径（Z1-F-7）：先造一轮失败把 failStreak 顶到 1，
   * 再让一轮卡在途 → deactivate → 放行＝销毁连接（fetch reject 落地）。
   * 停用判废在：failStreak 不虚增到 2、不按「没在运行」翻状态、不写 slots。
   * 判废不在（变异）：failStreak 到 2 → applyStatus(down) → slots 被写 → 本块红。 */
  if (typeof (ext._internal || {}).pollOnce === "function") {
    mode = "err";
    const F = makeCtx(true);
    ext._pollMs = 600000; // interval 拉到 10 分钟，轮次全手工驱动
    let threwF = false;
    try { ext.activate(F.ctx); } catch (e) { threwF = true; } // 清停用标志；首轮 err：failStreak 0→1（<2 不写）
    await sleep(100); // 首轮落地
    mode = "hang";
    const pF = ext._internal.pollOnce(F.ctx); // 手工第二轮：卡在途
    const reachedF = await waitFor(() => hangRes.length > 0, 2000); // 等到阻塞点
    ext.deactivate(); // 停用：标志置位，此刻轮询还在途
    const hitsF = hits;
    destroyHangs(); // 放行＝失败收场（销毁连接 → fetch reject）
    await pF; // 让这轮落地
    await sleep(200);
    chk("③z2 停用后在途失败轮落地：failStreak 不虚增到 2、不翻状态不写 slots",
      !threwF && reachedF && F.rec.slots.length === 0 && F.rec.infos.length === 0,
      "threw=" + threwF + " reached=" + reachedF +
      " slots=" + F.rec.slots.length + " infos=" + F.rec.infos.length);
    chk("③z2 停用后放行失败不产生新请求", hits === hitsF, "hits " + hitsF + "→" + hits);
    mode = "online";
  } else {
    chk("③z2 停用后在途失败轮落地：failStreak 不虚增到 2、不翻状态不写 slots（基线无 pollOnce 导出）", false);
    chk("③z2 停用后放行失败不产生新请求（基线无 pollOnce 导出）", false);
  }

  /* ③u 成功/解析失败路径也拆总时限计时器（审查可留项）：四条落定路径都走
   * finish，「落定即拆」不只对失败路径成立。测试缝 _internal.pendingTotalTimers()
   * 读「布防未拆」计数：请求落定后马上看计数回落，不真等 5 秒。 */
  chk("③u 计时器计数缝存在（_internal.pendingTotalTimers）",
    typeof (ext._internal || {}).pendingTotalTimers === "function");
  if (typeof (ext._internal || {}).pendingTotalTimers === "function") {
    mode = "online"; // 此刻没有别的轮询在途（各 ctx 均已 deactivate），计数只受本块请求影响
    const before = ext._internal.pendingTotalTimers();
    const okv = await settleWithin(ext._internal.fetchJson(port, "tok", "/status"), 2000);
    const afterOk = ext._internal.pendingTotalTimers();
    chk("③u 成功路径落定后总时限计时器已拆（计数 " + before + "→" + afterOk + "）",
      okv.done && !okv.er && afterOk === before,
      "done=" + okv.done + " er=" + (okv.er && okv.er.message) + " 计数 " + before + "→" + afterOk);
    const bad = await settleWithin(ext._internal.fetchJson(port, "tok", "/badjson"), 2000);
    const afterBad = ext._internal.pendingTotalTimers();
    chk("③u 解析失败路径落定后计时器也已拆（计数 " + afterOk + "→" + afterBad + "）",
      bad.done && bad.er instanceof Error && afterBad === afterOk,
      "done=" + bad.done + " er=" + (bad.er && bad.er.message) + " 计数 " + afterOk + "→" + afterBad);
  } else {
    chk("③u 成功路径落定后总时限计时器已拆（基线无计数缝）", false);
    chk("③u 解析失败路径落定后计时器也已拆（基线无计数缝）", false);
  }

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

  cleanup([server, trickle], [tmp, tmpNoTok]);
}

function cleanup(servers, dirs) {
  for (const srv of servers) {
    if (!srv) continue;
    try { srv.close(); } catch (e) { /* 进程退出兜底 */ }
    try { for (const sk of srv._socks || []) sk.destroy(); } catch (e) { /* 尽力拆 */ }
  }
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


def run_workspace(base_json, plugin_dir=None):
    """工作区一遍：把内嵌脚本的每条断言转发成 PASS/FAIL 行。返回有无 FAIL。
    plugin_dir 缺省＝仓库工作区的插件目录；--plugin 传变异副本目录。"""
    cur_plugin = pathlib.Path(plugin_dir) if plugin_dir else BASE / "plugins" / "qq-bot"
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
    ap.add_argument("--plugin", default="",
                    help="被测插件目录（变异副本对照用）；缺省＝仓库工作区")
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
        return 1 if run_workspace(base_json, args.plugin or None) else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
