# ZCode QQ机器人 · 插件开发与上架指南

任何人都可以给「ZCode QQ机器人」写插件并发布到插件市场。本文是完整的开发 → 本地测试 → 上架流程。

## 一、插件长什么样

一个插件就是一个文件夹，里面两个必需文件：

```
my_plugin/
├── manifest.json    # 插件声明（名字/描述/设置项/分类/管理页）
└── plugin.py        # 逻辑：register(api) 里挂钩子
```

### manifest.json

```json
{
  "name": "my_plugin",
  "title": "我的插件",
  "description": "一句话描述（市场卡片上显示的）",
  "default_enabled": false,
  "permissions": ["context.inject", "network"],
  "category": "其他",
  "settings": [
    {"key": "city", "type": "text", "label": "城市", "default": ""},
    {"key": "enabled_x", "type": "toggle", "label": "某功能开关", "default": false},
    {"key": "interval", "type": "number", "label": "周期（分钟）", "default": 60, "min": 10, "max": 1440}
  ],
  "page": {"js": "myPageHtml", "data": "/api/my/status"}
}
```

- `name`：仅小写字母/数字/下划线，2-32 位（也是安装目录名）
- `default_enabled`：建议 `false`（涉及隐私/打扰的功能必须默认关）
- `permissions`：**强烈建议**声明（见下文「权限声明」一节）：插件用到的接口权限与仅告知行为；不写也能装，但弹窗会醒目警告
- `settings`：声明式设置项，自动出现在插件的设置页里，可省略
- `cost_estimate`：**可选**，消耗预估声明（见下文「消耗预估」一节；不会增加消耗的插件完全不写）
- `page`：进阶项，仅随宿主内置的插件可用（管理页渲染函数与数据端点都住在宿主 UI 里，第三方插件带不进来）。第三方插件用声明式 settings 就够
- `ui.surfaces`：进阶项，把一块面板开进 ZCode 会话侧栏（见下文）

**管理台开进 ZCode 侧栏（清单 `ui.surfaces` 字段）**：插件清单可声明 `ui.surfaces`，宿主会在 ZCode 会话侧栏里放一块该插件的面板——面板内容是插件自带 MCP 服务注册的 `ui://<插件>/<页>.html` 页面资源，与桌面应用同一套进程、同一份数据：

```json
"ui": {
  "surfaces": [
    {"id": "admin", "title": {"en": "QQ Bot", "zh-CN": "QQ 机器人"},
     "server": "qq-bot", "resourceUri": "ui://qq-bot/panel.html",
     "availability": "session"}
  ]
}
```

- `server` 指向插件自己声明的 MCP 服务，`resourceUri` 是该服务在 `resources/read` 里返回的页面资源；`availability: "session"` 表示随会话可用
- 页面由宿主在隔离环境里渲染、握手完成后才显示；页面能调哪些接口仍由插件自己的开关与鉴权管（本插件的开关是设置页的「允许 ZCode 侧栏面板调用」，默认开，跨域只放行 ZCode 插件沙箱来源）
- 参考实现：本仓库 `plugins/qq-bot/.zcode-plugin/plugin.json`（一块「QQ 机器人」面板，指向现有的 qq-bot MCP 服务）

### 消耗预估（可选，推荐给会注入上下文的插件）

机器人每条回复都有 token 消耗；如果你的插件会往每次回复的提示词里注入内容
（参考知识、状态摘要、风格参考等），用户启用了它却看不到"多花了多少"，
体验是断裂的。消耗预估让插件在「我的插件」列表和插件详情页显示一枚
**「预计消耗 +N%」**徽标（多个插件自动汇总到列表顶部）。

**原理（统一口径）**：
- 增幅百分比 = 插件注入到**每次回复**的 token 数 ÷ 典型上下文基数（约 4500 token）× 100
- 中文 token 估算 ≈ 字符数 / 1.7；只统计**每条回复都带**的固定注入部分
  （注入内容随聊天变化时按典型值估）；一次性/偶发的调用（用户手动点一次
  的总结、蒸馏）不算进徽标——在插件描述或页面里用文字说明即可
- 徽标只是**估算辅助**，允许不精确；重要的是给用户一个量级感

**接入方式（三步）**：
1. manifest.json 加 `"cost_estimate": {"route": "estimate"}`（route 名自定）
2. plugin.py 注册该 route：`api.route("estimate", lambda args: {"pct": 4.2})`，
   返回 `{"pct": 数字}`（按插件当前配置动态算最准；静态值也行）
3. 建议：route 同时返回 `note`（口径说明），并在插件设置页展示明细

参考实现：`style_learn`（按学习群数量与特征长度动态估算 pct）。
**不强制**：不注入上下文、或增加量可忽略的插件，完全不写这个字段。

**分类规则（上架必读）**：manifest 的 `category` 必填，只能取以下枚举之一——
`感知 / 娱乐 / 记忆 / 风格 / 工具`。插件市场和「我的插件」列表都按此分类分组筛选，
选错分类（或缺失）会被归到「其他」并在市场上架时被退回。当前市场的分类分布：
感知（每日一句、电脑状态、天气）、娱乐（B 站刷视频）、记忆（聊天记录导入、QQ/微信导入）、
风格（中文去AI味、语音回复）、工具（飞书互通）。

**插件自带设置页（page.js，v1.0.1+）**：插件包里可放一个 `page.js` 文件——宿主打开该插件
设置页时会自动注入执行，manifest `page.js` 字段指向其中的函数名。这样**页面改版可以随插件
zip 分发**（更新插件即更新页面，不必等应用发版）；数据端点仍走宿主稳定 API（`page.data`）。
契约与内置页一致：函数接收预取 data、返回 HTML 字符串、不自写 #view；需要 DOM 后再填的用
`setTimeout(fn,0)`。注意宿主只保证注入时机在调用页面函数之前，page.js 里不要放立即执行的
副作用代码。

**页面脚本运行在隔离的沙箱里（0.5.23+）**：page.js 不再进入管理台页面的全局作用域，而是
在宿主生成的 `<iframe sandbox="allow-scripts">` 里执行，拿不到管理台的令牌和其它全局变量。
沙箱里可以使用宿主提供的这几个同名函数：`api(path, opts)`、`esc()`、`toast(msg, ok)`、
`dlgConfirm(opts)`（返回 Promise 的结果）、`plPage(name)`（重新渲染自己的插件页）、`head()`。
其中 `api()` 只能调白名单里的路径——`/api/plugins/call`（请求体里的插件名会被强制为当前
插件，调不到别的插件的路由）、`/api/friend-names`、`/api/pick-dir`；白名单外的路径一律被拒。
另外不要自己写宿主的 `#view`——沙箱里也没有宿主的 `#view` 可写（页头用宿主给的 `head()` 拼
进返回的 HTML 即可）。

**setTimeout 必须在 `return` 之前调度（踩过两次的坑）**：写在 `return` 语句之后是死代码，
永远不会执行——页面"首次打开动态区空白、切走再切回来才出现"就是它（0.4.11 voice_reply、
0.4.17 hot_brief 都中过）。正确写法：

```js
function xxxPage(d){
  const html='<div>...</div>';      // 先把 HTML 存变量
  setTimeout(fillDynamic, 0);       // 再调度动态填充
  return html;                      // 最后返回
}
```

**page.js 变量命名（踩过的坑）**：这条主要影响沙箱开关关闭时的旧注入方式（page.js 与宿主
页面在同一个全局作用域执行）——**禁止在顶层用 `let`/`const`/`class` 声明**——宿主已有同名
绑定（如 `_VM`）时会抛 "Identifier has already been declared"，整个脚本一行都不执行，页面
静默退回宿主内置版；插件升级重新注入时也会再次失败。顶层共享状态一律用 `var` + 带插件前缀
的唯一名（如 `var __VRVM=null;`），或把实现包进 IIFE 只暴露页面函数。默认的沙箱模式下每个
插件 page.js 有自己的独立作用域，多个插件之间的同名函数不再互相覆盖。

**插件自定义端点 + 私有存储（v1.0.0+，第三方完整能力闭环）**：

```python
def register(api):
    # 自定义端点：page.js 可调（见下方 JS 端调用方式）
    api.route("my_method", lambda args: {"ok": True, "data": ...})
    # 私有存储（持久化 JSON，插件专用，与设置面板无关）
    api.store("my_key", {"any": "json"})
    v = api.load("my_key", default={})
```

page.js 调自定义端点：

```js
const r = await api('/api/plugins/call', {
  method: 'POST', headers: {'Content-Type': 'application/json'},
  body: JSON.stringify({name: 'my_plugin', method: 'my_method', args: {...}})
});
```

**设置保存体验规矩（上架必读）**：

所有插件设置必须让用户清楚知道"改完了到底存没存"。两种模式二选一，不能混用：

- **声明式设置**（manifest.json `settings`）：改完**自动保存**，宿主会弹绿色 toast「✓ 已保存（即时生效）」——你不需要写任何保存代码，宿主全包
- **自带 page.js 设置页**：必须提供明确的「**保存设置**」按钮，保存成功弹 toast 确认、失败弹 toast 告知原因。用户改完不需要猜"是自动存了还是要点保存"

禁止：page.js 设置页改完不弹任何提示让用户猜、或声明式设置区额外加保存按钮（造成混乱）。

宿主纯代理（UI → agent 转发到插件注册的 handler），**零宿主适配**——第三方插件的
数据、接口、页面全在插件包里，装上即用、更新即新。

**插件页硬规矩（宿主会校验）**：`page.js` 指向的函数必须是**同步纯函数**——接收宿主预取的 `data`（来自 `page.data` 端点）、**返回 HTML 字符串**。禁止在函数里自写 `#view`（会把宿主统一注入的页面头和「← 返回插件列表」按钮冲掉——每个插件页都必须能一键返回插件列表，这由宿主保证，插件不要自己碰）。返回 Promise 或 undefined 的页面会被宿主替换成错误提示；插入 DOM 后才能做的动态填充用 `setTimeout(fn, 0)`。

### plugin.py

```python
# -*- coding: utf-8 -*-

def register(api):
    api.every(30, my_round)        # 周期任务：每 30 分钟至多跑一次（首拍立即跑）
    api.inject_context(context)    # 给每轮对话注入一行上下文（返回 str 或 ""）

def my_round(daemon):
    ...                            # 周期逻辑（daemon 可查历史/发消息）

def context(chat_type, chat_id):
    return "现在外面在下雪"   # 返回空串则不注入
```

PluginAPI 提供（全部 17 个公开方法；「所需权限」列见下一节「权限声明」）：

| 能力 | 写法 | 所需权限 | 说明 |
| --- | --- | --- | --- |
| 发文字消息 | `api.send(chat_type, chat_id, texts)` | `message.send` | 以机器人身份发消息（走 daemon 发送队列：限流+打字延迟+防重复） |
| 发图片 | `api.send_image(chat_type, chat_id, file_path, caption=None)` | `message.send` | 文件须在数据目录约定子目录（cache/images、images、stickers） |
| 发语音 | `api.send_voice(chat_type, chat_id, file_path, text="")` | `message.send` | 文件须在 cache/tts 之下；text 写进会话历史 |
| 表情回应 | `api.set_msg_reaction(message_id, emoji_id, on=True)` | `message.react` | 给消息打/撤表情回应 |
| 「正在输入」 | `api.set_typing(user_id, on=True)` | `presence.set` | 私聊聊天栏的输入状态 |
| QQ 在线状态 | `api.set_qq_status(kind)` | `presence.set` | online/away/busy/dnd/qme/invisible + 12 种扩展状态 |
| 取语音文件 | `api.get_voice_file(message_id)` | `voice.read` | 消息里的语音转 mp3 落数据目录，返回 {ok, path} |
| 后台定时 | `api.on_tick(fn)` / `api.every(minutes, fn)` | `hooks.tick` | fn(daemon)，主循环每轮调用；every 自带窗口节流与首拍立即执行 |
| 读消息 | `api.on_message(fn)` / `api.on_observe(fn)` | `hooks.message` | 只读观察（禁止回复）；on_observe 收**每一条**群/私聊消息（text≤120 字） |
| 上下文注入 | `api.inject_context(fn)` | `context.inject` | fn(chat_type, chat_id) → str，注入聊天的感知块（空串=零成本） |
| 管理台端点 | `api.route(method, fn)` | `http.route` | 注册自定义端点：page.js 可 POST /api/plugins/call 调用 |
| 写私有存储 | `api.store(key, value)` | 无需声明 | 写插件自己的 plugins_data/<name>.json |
| 读私有存储 | `api.load(key, default=None)` | 无需声明 | 读插件自己的私有存储 |
| 读自己的设置 | `api.setting(key, default=None)` | 无需声明 | 用户在插件设置页改的值 |
| 日志 | `api.log(msg)` | 无需声明 | 进运行日志页（PLUGIN[名] 前缀） |

周期任务**必须**用 `api.every(minutes, fn)` 而不是在 tick 里自己算时间——它自带窗口节流与首拍立即执行。

### 权限声明（manifest 的 `permissions` 字段）

**先说清边界（如实）**：插件与宿主在**同一进程**里运行，权限声明**不是沙箱**。它做两件事：
①装之前让用户看清这个插件要用什么；②插件调用受强制的接口时按声明拦截（未声明的调用抛
`PluginPermissionError`）。插件代码里**不经过** PluginAPI 的行为——自己 import 宿主模块、
自己联网、直接读写文件、直接调用模型——权限声明管不住，上架审核时人工把关。内置插件同样
按实际能力如实声明（例：qq_status 会写应用的配置文件 app_config.json，已在清单里以仅告知的
`files.write` 如实声明）。安装/更新弹窗里也会写明这一点。

manifest 加可选字段 `permissions`（字符串列表，词表里的 ID）：

```json
{
  "name": "my_plugin",
  "permissions": ["context.inject", "network"]
}
```

词表（固定；新接口发布前必须先归类进词表）：

| ID | 对应的 PluginAPI 方法 | 给用户看的一句话 | 强制 |
| --- | --- | --- | --- |
| `message.send` | send / send_image / send_voice | 以机器人的身份发消息、图片、语音 | 是 |
| `message.react` | set_msg_reaction | 给消息贴表情回应 | 是 |
| `presence.set` | set_typing / set_qq_status | 改机器人的在线状态、「正在输入」 | 是 |
| `voice.read` | get_voice_file | 取出聊天里的语音文件 | 是 |
| `hooks.tick` | on_tick / every | 在后台定时运行 | 是 |
| `hooks.message` | on_message / on_observe | 读取聊天消息（含没人 @ 机器人的消息） | 是 |
| `context.inject` | inject_context | 往机器人的提示词里加内容 | 是 |
| `http.route` | route | 在管理台里提供自己的页面和接口 | 是 |
| `persona.read` | persona_info | 读取机器人的人设名单与当前人设名 | 是 |
| `network` | —（自己联网） | 自己联网（如调用第三方服务） | 否，仅告知 |
| `system.read` | —（读系统信息） | 读取系统信息（如电脑状态） | 否，仅告知 |
| `model.call` | —（import 宿主调模型） | 直接调用模型 | 否，仅告知 |
| `history.read` | —（读聊天记录） | 读取聊天记录 | 否，仅告知 |
| `files.write` | —（直接写文件） | 写数据目录里的文件 | 否，仅告知 |

规矩：

- **受强制的 ID 没声明** → 调用该组接口抛 `PluginPermissionError`；注册钩子类的
  （on_tick/every/inject_context/on_message/on_observe/route）在 `register(api)` 里就抛，
  插件会加载失败（运行日志记一行 `PLUGIN_LOAD_FAIL`）。同一插件同一方法的拒绝只打一行
  `PLUGIN_PERM_DENY` 日志，不刷屏。
- **没写 `permissions` 字段**：全部接口可用（旧插件向后兼容），但安装/更新弹窗会醒目警告
  「这个插件没有声明权限」，在插件自己的设置页里醒目标出。建议所有插件如实声明。
- **词表以外的 ID**（拼写错误或宿主版本较旧）：**安装/更新直接拒绝**（错误里列出未知的那几个）；
  已安装的插件在加载时遇到未知 ID：打一行 `PLUGIN_PERM_UNKNOWN` 警告、忽略未知 ID、
  已知的照常强制——不会因为一个拼写错误让插件变成全权，也不会让它加载失败。
- **类型不对**（permissions 不是字符串列表）：同未知 ID 处理（安装拒绝；加载时警告并整段忽略）。
- **仅告知的五种**写进清单后，安装/更新弹窗里单列并标注「未经强制」——用于如实告诉用户
  插件会自己联网、读系统信息、直接调模型、读聊天记录、写文件这些宿主接口层拦不住的行为。
  该声明是诚信声明：声明了宿主也不拦，但瞒着不写会在上架审核时被退回。
- 安装/更新前管理台会先弹窗列出这个包声明的权限（与已装版本相比新增的排最前），
  你确认了才安装；市场安装走「预览 → 确认 → 再装」两步，装进去的就是你预览确认过的那份包。

### 插件沙箱（进程隔离）

manifest.json 加 `"sandbox": true`，声明这个插件支持在独立进程里运行。含义：这个插件只用
`register(api)` 给你的 api 接口（含下面七个新方法）与 tick 参数上的 daemon 代理，能在宿主
进程里跑；实际跑在哪里由管理台插件页的总开关决定（关掉＝所有插件回主进程）。

**能用什么**：api 的全部方法不变，另有七个新方法：

| 方法 | 所需权限 | 说明 |
| --- | --- | --- |
| `api.owner_qq()` | 不用声明 | 机器人主人的 QQ 号。如实说明：任何启用的插件不声明权限就能读到主人账号（两种运行方式都一样），装插件的人应当知道这一点 |
| `api.call_model(messages, route="plugin", budget_sec=None)` | `model.call` | 调用模型链；route 只接受 `"plugin"`，单次最多 110 秒 |
| `api.history(chat_type, chat_id, limit=30)` | `history.read` | 读会话历史 |
| `api.group_names()` | `history.read` | 群名表 |
| `api.search_web(query)` | `network` | 联网搜索 |
| `api.enabled_groups()` | `history.read` | 机器人启用的群号列表（str） |
| `api.persona_info()` | `persona.read` | 人设名单与当前人设名（只回名字，不回人设卡内容） |

tick 回调收到的 daemon 只有白名单里的方法：`history / send / send_image / send_voice /
send_record / set_msg_reaction / get_voice_file / set_qq_status / set_typing / group_names`。

**钩子里不要做耗时的事（最重要的一条）**：宿主调用插件的每个钩子都带超时——消息链上的注入
与观察 5 秒、定时回调 15 秒、页面接口 55 秒；超时会把宿主进程连同里面所有插件一起重启。
联网、调用模型、批量导入这类工作要放到插件自己开的线程里做，钩子与页面接口的处理器立即
返回（页面需要结果就轮询）。同进程运行时没有这个限制，所以进沙箱前要自查。

**宿主是单线程顺序执行**：一个插件的钩子慢，其余沙箱插件的调用会排队；消息链上的调用连续
3 次超时（每次 5 秒）会把宿主连同里面的插件一起重启——哪怕它只是忙、没有死。重活放后台
线程（见上一条）。

**同一份代码怎么兼顾两种模式**：`api.sandboxed` 在沙箱里是 `True`、在主进程里是 `False`，
用它选择做法，例如 `if getattr(api, "sandboxed", False): …`。

**哪些变成真拦截**：同进程时「仅告知」的三类，在沙箱里经 api 调用就要声明——`call_model`
要 `model.call`，`history / group_names / daemon.history / daemon.group_names` 要
`history.read`，`search_web` 要 `network`。没声明就调用会抛 `PermissionError` 的子类
（同进程下没声明权限也是这个异常类型，插件两种模式可以用同一套 except）。

**必须声明权限**：清单不写 `permissions` 的插件在沙箱里什么受强制接口都用不了（注册钩子
也算：少声明一项，整个插件加载失败）。同进程的旧插件不写 `permissions` 是全放行的——
两种模式在这一点上不同，进沙箱前把权限逐项补齐。

**不能 import 宿主内部模块**：除 `qq_common` 外所有 `qq_` 开头的模块都会 `ImportError`
（含函数里的延迟 import、`importlib.import_module`）。需要宿主的能力请走 api。如实说明：
`qq_common` 能拿到常量与路径、`load_app_config()`（读应用配置）、`save_app_config()`
（写应用配置）、`gen_auth_code()`（生成授权码的随机数函数）等——所以它是护栏不是围墙。

**超时与重启**：宿主→插件的调用带超时（消息链上的注入与观察 5 秒、定时回调 15 秒、
页面接口 55 秒）；超时或崩溃会重启宿主进程（退避 1、2、4、8、16、32、60 秒；10 分钟内崩
5 次停用，等下次插件启停或设置变化再试）。宿主重启后插件会重新加载，`every()` 的窗口从头算
（首个节拍立即执行）。宿主重启或设置变化后崩溃计数会清零：改一次插件启停或设置就会再试
（这是恢复途径）。

**一次调用的时间上界**：`api.call_model` 单次最多 110 秒；api 的任何调用最多等 120 秒；
`call_model` 的 route 只接受 `"plugin"`。

**异常与返回值在沙箱里的差别（如实，不软化）**：只有 `PermissionError` 原样抛到插件里
（没声明权限时就是它）；其它异常在沙箱里都是同一个远程异常类型——插件 import 不到它的
类名，用实例的 `.etype` / `.msg` 判断（例如 `e.etype == "denied"`）。跨进程的值都过一遍
JSON：`api.load` 的默认值是元组时回来的是列表；`on_message` 收到的消息对象是副本（元组变
列表、字节串变字符串、整数键变字符串键）。

**起子进程的注意事项**：在沙箱里起子进程要显式写 `stdin=subprocess.DEVNULL`（或给它自己
的输入），不要让子进程继承宿主的标准输入——继承了标准输入的 Python 子进程会卡在启动阶段；
不要用 `close_fds=False` 把宿主的管道句柄传给子进程。宿主被结束时只会带走当时还连得上的
后代进程；父进程已经退出的孤儿进程不会被结束，长命的子进程要自己管好生命周期。

**信任边界（如实，不软化）**：插件之间不隔离：标了 sandbox 的插件共用一个宿主进程，一个
插件崩溃，其余的一起重新加载。宿主进程里发出的请求带的插件名是未经认证的声明——按权限
清单检查能防写错、防不住蓄意伪造。这不是操作系统级沙箱：插件进程仍能自己联网、读写本用户
有权读写的文件、起子进程。只装你信得过的插件。

**怎么回退**：管理台插件页的总开关，关掉＝所有插件回主进程。

**怎么自测**：写法与 `BOT_REPORTS/_smoke_plugin_sandbox_rpc.py` 的 E 组相同（临时插件目录＋
脚本模式拉起 `qq_plugin_host.py`）。

## 二、环境与安全红线

- 运行环境是 Python 3.10+（发布版为冻结解释器），只用标准库 + 已随附的第三方库
- 网络请求只用 `http.client`/`urllib` 且仅 https 公网；拒绝 localhost/内网/环回地址
- 不写 `~/.zcode-qq-bot/` 之外的任何路径；不读其他插件的数据文件
- API Key 一律走宿主的 Key 体系，插件代码与设置里**不得**出现密钥字面量
- 涉及设备/隐私信息（读窗口、定位等）的功能：独立开关且默认关闭
- 安装器会拒绝路径穿越（`../`）、绝对盘符写入口的 zip

## 三、本地开发与测试

1. Fork 并克隆本仓库；插件放 `plugins/qq-bot/scripts/plugins/<name>/`（内置目录）或 `~/.zcode-qq-bot/plugins/<name>/`（用户目录，同名覆盖内置的启停）
2. 启动机器人 → 插件页能看到你的插件；插件目录里的 `plugin.py` / `manifest.json` 被改动后会自动热加载（按文件改动检测，改完稍等片刻即生效），启停与设置同样即时生效
3. 用「插件页 → ⚙ 设置」验证 settings 读写；运行日志页看 `api.log` 输出
4. 参考 `plugins/qq-bot/scripts/plugins/` 下的内置插件（weather 是最简范例，bili_scroll 展示了管理页/分享/LLM 调用的进阶用法）

## 四、打包

zip 结构：`manifest.json`、`plugin.py` 等文件直接放在 zip 根下（实际发布的包都是这个形状；安装器也接受恰好一层子目录的包）：

```
my_plugin.zip
├── manifest.json
└── plugin.py
```

仓库内的**纯市场插件**源码放 `market/<name>/`（不进应用内置目录；例：bili_scroll）。内置插件源码在 `plugins/qq-bot/scripts/plugins/<name>/`（随应用打包，仅保留基础设施类）。

打包示例（在插件目录里）：

```
python -m zipfile -c my_plugin.zip manifest.json plugin.py
```

同名安装=更新覆盖（用户装过的设置保留）。

## 五、上架到插件市场

市场清单与 zip 托管在本仓库 GitHub Release（tag：`plugins`）。**清单文件名带版本**（market-v2.json、market-v3.json…）：release 资产的 CDN 缓存近乎永久，clobber 同名清单更新后用户拿到的仍是旧字节——**清单内容有变必须换新文件名**（zip 同理，已在条目规则里要求）。流程：

1. **提 PR**：把你的插件目录加到 `plugins/qq-bot/scripts/plugins/` 下（作为内置插件候选），或在 PR 里附上 zip 与说明；建议在 PR 描述里带上期望的市场条目（维护者会写进市场清单）：

   ```json
   {"name": "my_plugin", "title": "我的插件", "version": "1.0.0",
    "zip": "https://github.com/Pigeon2333/zcode-qq-bot/releases/download/plugins/my_plugin-1.0.0.zip",
    "category": "其他", "description": "一句话描述"}
   ```

   `zip` 是完整下载地址（发版后指向 `plugins` tag 的 release 资产）。文件名必须带版本号——市场下载走 CDN，同名文件更新后会被缓存，**更新时必须换文件名**
2. 仓库维护者审核（安全红线 + 代码可读性），通过后把 zip 与更新后的 `plugins.json` 传到 `plugins` release，全网用户即可在插件市场看到并一键安装
3. 发新版本：改代码 → bump `version` 与 `file` 里的版本号 → 再提 PR

### 审核要点（提前自查，过审更快）

- [ ] manifest 的 name/title/description 完整，default_enabled 合理（隐私类必须 false）
- [ ] 周期任务用 api.every；tick 里不做重活
- [ ] `permissions` 如实声明：PluginAPI 用到的权限 ID 齐全，仅告知行为（自己联网/读系统信息/调模型/读聊天记录/写文件）如实列出、不瞒报
- [ ] 无密钥、无内网地址、无数据目录之外的写入
- [ ] 声明式 settings 都能即时生效（热加载）
- [ ] 会注入上下文的插件声明了 cost_estimate（见「消耗预估」；非强制但建议）
- [ ] 在干净数据目录（新装机器人）上验证过安装→启用→设置→卸载全流程

## 六、许可

本仓库采用 PolyForm Noncommercial 1.0.0（可修改、可分发修改版、禁止商用）。提交 PR 即表示你同意以同一许可发布你的插件代码。
