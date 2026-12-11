"use strict";
/* qq-bot 的 ZCode 扩展：输入框旁的机器人状态小指示器 + 管理台入口。
 *
 * 激活后注册 command「open-console」与 view「console」（兜底静态页），
 * 每 15 秒照 qq_mcp_server.t_qq_status 的做法查一次机器人状态：
 *   读数据目录（QQBOT_DATA_DIR，缺省 ~/.zcode-qq-bot）的 app_config.json
 *   （daemon_port 缺省 39763 / agent_admin_port 缺省 39764）与 token 文件，
 *   GET daemon /status 与 agent /admin/status（X-QQBot-Token，超时 1.5 秒），
 *   把结果写进 slots["composer.status"] 的「bot-status」项。
 * 状态四种：连不上=没在运行；ws_connected=false=连接中；agent.paused=已暂停；否则在线。
 * 查询失败不清空已有文字；连续失败（≥2 次）按「没在运行」显示。
 * 点状态条 = 执行 open-console：拼管理台地址用系统默认浏览器打开，失败退回宿主内嵌视图。
 *
 * 全程防御：任何一步出错只走 ctx.log.warn，绝不抛出、绝不阻塞激活（宿主限时 10 秒）。
 * 只用 Node 内置模块；不写任何文件；不打印令牌。
 */

const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");
const { spawn } = require("child_process");

const STATUS_ID = "bot-status";      // plugin.json slots["composer.status"] 的项 id
const VIEW_ID = "console";           // plugin.json extension.contributes.views 的 id
const COMMAND_ID = "open-console";   // plugin.json extension.contributes.commands 的 id
const POLL_MS = 15000;               // 状态轮询周期
const HTTP_TIMEOUT_MS = 1500;        // 单次 HTTP 超时（照 t_qq_status 的口径收紧）
const HTTP_TOTAL_TIMEOUT_MS = 5000;  // 整轮总时限：空闲超时管「对端不回」，这个管「对端一直慢慢回」
const WARN_WINDOW_MS = 60 * 60 * 1000; // 同一原因告警的降频窗口（1 小时内最多一条）
const FAIL_STREAK_DOWN = 2;          // 连续失败这么多次后按「没在运行」显示

const TEXTS = {
  down: "机器人：没在运行",
  connecting: "机器人：连接中",
  paused: "机器人：已暂停",
  online: "机器人：在线",
};

let pollTimer = null;        // setInterval 句柄（unref，不吊住进程）
let failStreak = 0;          // 连续查询失败次数
let deactivated = false;     // 停用标志：deactivate 后在途轮询落地不再写 slots、不再排下一轮
let armedTotalTimers = 0;    // 已布防未拆的总时限计时器数（pendingTotalTimers 测试缝读它）
let updateScopeTried = false; // 是否已找到可用的 slots.update 第三参形态
let updateScope;             // 记住的第三参（宿主各版本口径不一，试出能用的就用它）

/* ---------------- 小工具（全部不抛出） ---------------- */

/* 日志：同一原因只打一条（与上一条同内容就不再打），原因变了再打。
 * 机器人没在运行是常态，轮询每 15 秒一轮，不去重会一天刷近六千行。 */
let lastLogKey = "";

function safeLog(ctx, level, msg) {
  try {
    const key = level + "|" + String(msg);
    if (key === lastLogKey) return;
    lastLogKey = key;
    const fn = ctx && ctx.log && ctx.log[level];
    if (typeof fn === "function") fn.call(ctx.log, String(msg));
  } catch (e) { /* 宿主日志不可用就算了 */ }
}

function safeWarn(ctx, msg) {
  safeLog(ctx, "warn", msg);
}

function safeInfo(ctx, msg) {
  safeLog(ctx, "info", msg);
}

/* 时间源：module.exports._now 可注入假时钟（返回毫秒数的函数；null = Date.now），
 * 供测试验证降频窗口而不真等 1 小时。 */
function nowMs() {
  const f = module.exports._now;
  return typeof f === "function" ? f() : Date.now();
}

/* slots.update 持续被宿主拒绝时的告警降频（Z1-F-4）：同一原因（同一条消息）
 * 第一次记一条，之后 1 小时内不再重复；原因变了立即重新记。不降频的代价：
 * 状态条长时间不被接受就是约每天 5760 行日志。不走 safeLog——safeLog 只去重
 * 「连续相同」，1 小时后的重记会因与上一条同文被吞，降频会退化成永久去重。 */
const warnLastByMsg = Object.create(null); // 消息原文 → 上次放行时刻

function warnThrottled(ctx, msg) {
  try {
    const now = nowMs();
    const last = warnLastByMsg[msg];
    if (typeof last === "number" && now - last < WARN_WINDOW_MS) return;
    warnLastByMsg[msg] = now;
    const fn = ctx && ctx.log && ctx.log.warn;
    if (typeof fn === "function") fn.call(ctx.log, String(msg));
  } catch (e) { /* 宿主日志不可用就算了 */ }
}

function dataDir() {
  const env = process.env.QQBOT_DATA_DIR;
  if (env && String(env).trim()) return String(env).trim();
  return path.join(os.homedir(), ".zcode-qq-bot");
}

function readJsonFile(p) {
  try {
    const v = JSON.parse(fs.readFileSync(p, "utf8"));
    return v && typeof v === "object" ? v : null;
  } catch (e) { return null; }
}

function readTrimmed(p) {
  try {
    return String(fs.readFileSync(p, "utf8")).trim();
  } catch (e) { return ""; }
}

function intOr(v, dflt) {
  const n = Number.parseInt(v, 10);
  return Number.isFinite(n) && n > 0 ? n : dflt;
}

function clamp(s, max) {
  const t = String(s == null ? "" : s);
  return t.length > max ? t.slice(0, max) : t;
}

/* ---------------- 配置读取（照 qq_mcp_server._ports 的键名与缺省值） ---------------- */

function loadPorts(dataDirOverride) {
  const cfg = readJsonFile(path.join(dataDirOverride || dataDir(), "app_config.json")) || {};
  return {
    daemon: intOr(cfg.daemon_port, 39763),
    agent: intOr(cfg.agent_admin_port, 39764),
    ui: intOr(cfg.ui_port, 39765),
  };
}

/* ---------------- 状态查询 ---------------- */

/* GET http://127.0.0.1:<port><path>，带 X-QQBot-Token；resolve 解析后的 JSON，失败 reject。
 * 两道时限：timeout 选项只是 socket 空闲超时，管「对端不回」；整轮总时限
 * （HTTP_TOTAL_TIMEOUT_MS，_totalTimeoutMs 测试缝可调）管「对端一直慢慢回」——
 * 对端每隔不到 1.5 秒吐一点就能把一轮拖到无限长，到点强拆、走同一条失败路径。
 * 四条落定路径（成功、JSON 解析失败、空闲超时、总时限）都走 finish：落定即拆
 * 总时限计时器，不让每轮成功都挂一个 5 秒的空计时器。 */
function fetchJson(port, token, pathname) {
  return new Promise((resolve, reject) => {
    let settled = false;
    let totalTimer = null; // 整轮总时限句柄（落定即拆，不吊住进程）
    const finish = (fn, arg) => {
      if (settled) return;
      settled = true;
      if (totalTimer) {
        clearTimeout(totalTimer);
        totalTimer = null;
        armedTotalTimers -= 1;
      }
      fn(arg);
    };
    let req;
    try {
      req = http.get(
        {
          host: "127.0.0.1",
          port,
          path: pathname,
          headers: token ? { "X-QQBot-Token": token } : {},
          timeout: HTTP_TIMEOUT_MS,
        },
        (res) => {
          const chunks = [];
          res.on("data", (c) => chunks.push(c));
          res.on("end", () => {
            try {
              finish(resolve, JSON.parse(Buffer.concat(chunks).toString("utf8")));
            } catch (e) { finish(reject, e); }
          });
          res.on("error", (e) => finish(reject, e));
        },
      );
    } catch (e) { finish(reject, e); return; }
    req.on("timeout", () => { try { req.destroy(new Error("timeout")); } catch (e) { finish(reject, e); } });
    req.on("error", (e) => finish(reject, e));
    totalTimer = setTimeout(() => {
      const err = new Error("overall timeout");
      try { req.destroy(err); } catch (e) { finish(reject, err); }
    }, intOr(module.exports._totalTimeoutMs, HTTP_TOTAL_TIMEOUT_MS));
    armedTotalTimers += 1;
    if (typeof totalTimer.unref === "function") totalTimer.unref(); // 不吊住宿主进程
  });
}

/* 测试缝：当前挂着未拆的总时限计时器数（布防 +1，finish 拆 −1）。
 * 成功路径若绕过 finish，这个数在请求成功后不会回落——③u 断言钉的就是它。 */
function pendingTotalTimers() {
  return armedTotalTimers;
}

/* 一轮轮询：daemon 查不到 → 失败计数（连续达标显示「没在运行」，否则保持原文字）；
 * daemon 正常但 ws_connected 为假 → 连接中；agent.paused → 已暂停；否则在线。
 * agent 查询失败只影响「已暂停」的判定，不推翻 daemon 的结论。
 * 每个 await 之后先查停用标志：deactivate 清不掉已在途的一轮，落地时若已停用
 * 就直接放弃——宿主侧会拒绝多余的 slots.update，无害但没必要发出去。 */
async function pollOnce(ctx) {
  if (deactivated) return;
  try {
    const ports = loadPorts();
    const token = readTrimmed(path.join(dataDir(), "token"));
    let daemonResp;
    try {
      daemonResp = await fetchJson(ports.daemon, token, "/status");
      if (!daemonResp || daemonResp.ok !== true) throw new Error("bad status payload");
    } catch (e) {
      if (deactivated) return;
      failStreak += 1;
      if (failStreak >= FAIL_STREAK_DOWN) applyStatus(ctx, { state: "down" });
      return;
    }
    if (deactivated) return;
    failStreak = 0;
    let agentResp = null;
    try {
      agentResp = await fetchJson(ports.agent, token, "/admin/status");
      if (!agentResp || agentResp.ok !== true) agentResp = null;
    } catch (e) { agentResp = null; }
    if (deactivated) return;
    const stats = daemonResp.stats && typeof daemonResp.stats === "object" ? daemonResp.stats : {};
    applyStatus(ctx, {
      state: daemonResp.ws_connected ? (agentResp && agentResp.paused ? "paused" : "online") : "connecting",
      received: stats.received,
      sent: stats.sent,
    });
  } catch (e) {
    safeWarn(ctx, "[qq-bot] status poll failed: " + (e && e.message ? e.message : e));
  }
}

/* ---------------- slots 更新 ---------------- */

/* 更新 composer.status 项；查不出文字时不要调这个（不清空旧文字）。
 * 第三参（scope）照样例「宿主给的插槽口径」传：先试宿主缺省，再试插槽声明值
 * "session"，最后 "app"；能用的那个记住，之后不再试。 */
function updateSlotSafe(ctx, patch) {
  try {
    if (!ctx || !ctx.slots || typeof ctx.slots.update !== "function") return;
    const variants = updateScopeTried ? [updateScope] : [undefined, "session", "app"];
    for (const scope of variants) {
      try {
        if (scope === undefined) ctx.slots.update(STATUS_ID, patch);
        else ctx.slots.update(STATUS_ID, patch, scope);
        updateScope = scope;
        updateScopeTried = true;
        return;
      } catch (e) { /* 换下一形态再试 */ }
    }
    warnThrottled(ctx, "[qq-bot] slots.update rejected all scopes");
  } catch (e) {
    safeWarn(ctx, "[qq-bot] slots.update failed: " + (e && e.message ? e.message : e));
  }
}

let lastAppliedState = null; // 上一次已呈现的状态；只在状态变化时打一条日志，不变不打

function applyStatus(ctx, st) {
  try {
    const state = st.state;
    const text = TEXTS[state] || TEXTS.online;
    if (state !== lastAppliedState) {
      safeInfo(ctx, "[qq-bot] 机器人状态：" + (lastAppliedState ? TEXTS[lastAppliedState] : "首次查询") + " → " + text);
      lastAppliedState = state;
    }
    const has = (v) => typeof v === "number" && Number.isFinite(v);
    const tooltip = has(st.received) && has(st.sent)
      ? "已收 " + st.received + " · 已发 " + st.sent + " · 点一下打开管理台"
      : "点一下打开管理台";
    updateSlotSafe(ctx, { text: clamp(text, 40), tooltip: clamp(tooltip, 200), visible: true });
  } catch (e) {
    safeWarn(ctx, "[qq-bot] applyStatus failed: " + (e && e.message ? e.message : e));
  }
}

/* ---------------- 管理台打开（两个可替换函数挂到导出，测试可换桩） ---------------- */

/* 拼管理台地址：http://127.0.0.1:<ui_port>/?tk=<ui_token>。
 * ui_port 读 app_config.json（缺省 39765），ui_token 读数据目录的 ui_token 文件。
 * 拿不到令牌返回 null（调用方退回宿主内嵌视图）。令牌不进日志。 */
function buildAdminUrl(dataDirOverride) {
  try {
    const dir = dataDirOverride || dataDir();
    const port = loadPorts(dir).ui;
    const tok = readTrimmed(path.join(dir, "ui_token"));
    if (!tok) return null;
    return "http://127.0.0.1:" + port + "/?tk=" + encodeURIComponent(tok);
  } catch (e) {
    return null;
  }
}

/* 用系统默认浏览器打开地址（Windows: cmd.exe /c start "" <地址>，地址独立传参，不走 shell 拼接）。
 * done(err)：spawn 成功 done(null)，spawn 失败 done(err)。只报 spawn 成败，不报页面加载结果。 */
function openBrowser(url, done) {
  const cb = typeof done === "function" ? done : function () {};
  let settled = false;
  const finish = (err) => { if (!settled) { settled = true; cb(err); } };
  try {
    let cmd, args;
    if (process.platform === "win32") {
      cmd = "cmd.exe";
      args = ["/c", "start", "", url];
    } else if (process.platform === "darwin") {
      cmd = "open";
      args = [url];
    } else {
      cmd = "xdg-open";
      args = [url];
    }
    const child = spawn(cmd, args, { detached: true, stdio: "ignore", windowsHide: true });
    child.on("error", (e) => finish(e));
    child.on("spawn", () => {
      try { child.unref(); } catch (e) { /* 无所谓 */ }
      finish(null);
    });
  } catch (e) { finish(e); }
}

/* command「open-console」的回调：浏览器打开失败/拼不出地址 → 退回宿主内嵌视图。 */
function openConsole(ctx) {
  try {
    const url = module.exports.buildAdminUrl();
    if (!url) {
      fallbackOpen(ctx, "[qq-bot] admin url unavailable (no ui_token)");
      return;
    }
    module.exports.openBrowser(url, (err) => {
      if (!err) return;
      fallbackOpen(ctx, "[qq-bot] browser open failed: " + (err && err.message ? err.message : err));
    });
  } catch (e) {
    fallbackOpen(ctx, "[qq-bot] open-console failed: " + (e && e.message ? e.message : e));
  }
}

function fallbackOpen(ctx, why) {
  safeWarn(ctx, why);
  try {
    const r = ctx && ctx.views && typeof ctx.views.open === "function"
      ? ctx.views.open(VIEW_ID, "app")
      : null;
    if (r && typeof r.catch === "function") {
      r.catch((e) => safeWarn(ctx, "[qq-bot] views.open failed: " + (e && e.message ? e.message : e)));
    }
  } catch (e) {
    safeWarn(ctx, "[qq-bot] views.open failed: " + (e && e.message ? e.message : e));
  }
}

/* ---------------- 激活 / 停用 ---------------- */

function activate(ctx) {
  /* 全程防御：每一小步各自兜底，任何失败都只告警，激活照常完成（宿主限时 10 秒）。 */
  ctx = ctx || {};
  try {
    if (ctx.commands && typeof ctx.commands.register === "function") {
      ctx.commands.register(COMMAND_ID, function () {
        module.exports.openConsole(ctx);
      });
    } else {
      safeWarn(ctx, "[qq-bot] ctx.commands.register unavailable");
    }
  } catch (e) {
    safeWarn(ctx, "[qq-bot] register command failed: " + (e && e.message ? e.message : e));
  }
  try {
    if (ctx.views && typeof ctx.views.register === "function") {
      ctx.views.register(VIEW_ID, { entry: "./extension/view.html" });
    } else {
      safeWarn(ctx, "[qq-bot] ctx.views.register unavailable");
    }
  } catch (e) {
    safeWarn(ctx, "[qq-bot] register view failed: " + (e && e.message ? e.message : e));
  }
  try {
    failStreak = 0;
    deactivated = false; // 重新激活：放行轮询（在途轮询的停用判废只到本轮为止）
    lastAppliedState = null; // 重新激活视为首查，首条状态日志照常打
    void pollOnce(ctx); // 启动先查一次；异步，内部自兜底
    pollTimer = setInterval(function () { void pollOnce(ctx); }, module.exports._pollMs);
    if (typeof pollTimer.unref === "function") pollTimer.unref(); // 不吊住宿主进程
  } catch (e) {
    safeWarn(ctx, "[qq-bot] start polling failed: " + (e && e.message ? e.message : e));
  }
}

function deactivate() {
  try {
    deactivated = true; // 停用标志：在途轮询落地时按它放弃写 slots
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  } catch (e) { /* 停用失败无从上报，吞掉 */ }
}

module.exports = { activate, deactivate, openConsole, buildAdminUrl, openBrowser };
module.exports._pollMs = POLL_MS; // 测试可改小轮询周期（改回 15000 才是生产行为）
module.exports._totalTimeoutMs = HTTP_TOTAL_TIMEOUT_MS; // 测试可调小整轮总时限加速（改回 5000 才是生产行为）
module.exports._now = null; // 测试可注入假时钟（返回毫秒数的函数）；null = Date.now
module.exports._internal = { STATUS_ID, VIEW_ID, COMMAND_ID, POLL_MS, HTTP_TIMEOUT_MS,
  HTTP_TOTAL_TIMEOUT_MS, FAIL_STREAK_DOWN, TEXTS, fetchJson, warnThrottled, pollOnce,
  pendingTotalTimers };
