---
name: qq-bot
description: ZCode QQ机器人的开发与运维手册。当用户要求启动/停止/排查机器人、改机器人功能或人设数据、打包发布、或学习NapCat部署排障时使用本技能。日常管理请用「ZCode QQ机器人」桌面应用的控制台（浏览器打开 http://127.0.0.1:39765）。
---

# ZCode QQ机器人 — 开发与运维手册

这是一个**完全自治**的 QQ 群聊 AI 机器人（大脑直连智谱 GLM，不依赖 ZCode 会话），
带桌面应用与管理控制台。本技能是它的开发/运维文档；产品功能一览见 `../../README.md`。

## 架构（2026-10 现行）

```
QQ ←→ NapCat Shell(OneBot v11 WS :3001) ←→ qq_daemon.py(:39763 消息管道,零文件写入)
                                             ↕ HTTP 收件箱轮询
qq_bot_agent.py(:39764 自治大脑)
  路由顺序: 主人通道(画图→私聊遥控→任务桥) → 防滥用 → 搜索注入 → 视觉 → 文本链
  结构性防插嘴(daemon): @别人(at_other)/回复别人(reply_other)的消息不进任何主动插话抽样; reply_to 摘要随消息传给 agent
  模型链降级+思考模式 / 人设+全局设定 / 长期记忆 / 三库表情包 / 夜间复盘线程
     ↕ spawn                        ↕ HTTP(回环)
qq_task_worker.py(沙箱执行器)     qq_admin_ui.py(:39765 管理台)
   WRITE/RUN/READ/DONE 循环          ↕ pywebview
                                    qq_app.py(窗口+托盘+看门狗自愈)
```

- 源码：本技能目录 `../../scripts/`（7 个模块，除 qq_app 需 pywebview/pystray/PIL 外全标准库）
- 数据：`~/.zcode-qq-bot/`（token、ws_token、zhipu_api_key、app_config.json、
  model_chain.json、reply_config.json、group_whitelist.json、private_config.json、
  personas/collection.json、stickers.json、styles/、memory*/、logs/、tasks/、images/）
- 全组件仅回环绑定；配置 mtime 秒级热加载（UI 保存即生效，下一条消息用新配置）

## 运维：日常操作

一切日常管理走**桌面应用控制台**（启停电源、回复模式、人设、表情包、用量、运行日志）。
主人私聊机器人也可遥控：让主人发「帮助」给机器人私聊拿指令菜单。

## 运维：进程级操作（排障用）

- 拉起：`python scripts/qq_app.py`（窗口）或分别 `ensure_ui/daemon/agent`（qq_services）
- **退出清理**：桌面窗口退出时 `qq_app._finalize_exit()` 统一收尾——
  `exit_app` 只停控制台（机器人组件保持运行），`exit_all` 先停控制台再停
  agent/daemon/NapCat；停止函数会等端口真正释放，超时才按「端口→PID→命令行指纹」
  强杀（不会误杀非本程序进程）。托盘不可用（缺 pystray/Pillow）时不会隐藏窗口，
  直接按退出应用处理；控制台由 qq_app 启动时带 `--parent-pid`，窗口进程异常消失会自动退出。
- 精准杀进程：按命令行匹配 `qq_daemon.py`/`qq_bot_agent.py`/`qq_admin_ui.py`
  （**勿用宽泛 taskkill 过滤，曾误杀**）；`/test/inject` 可注入消息做端到端测试
  （daemon 需 `X-QQBot-Token` 头；**含中文的 body 必须写 UTF-8 临时文件 + curl --data-binary**，
  直接 -d 会 GBK 乱码）
- 沙箱 worker 由 agent 登记并在退出时结束；worker 自带父进程监视，agent 被强杀也会自行退出
- 日志：`logs/daemon.log`（AGENT_EVENT/AGENT_LOG）、`logs/agent.log`
  （AGENT_DONE/SKIP/ERROR/TASK/DRAW/REVIEW 标记行）、UI 内存启动日志走 `/api/power/status`
- 配置（白名单/回复模式/私聊/分群）按文件 mtime 秒级失效：改完即测，无需等待

## 运维：NapCat 部署与排障（实战沉淀）

- 版本匹配：NapCat 4.18.13 ↔ QQ 9.9.36-53644；QQ 自动更新后报「文件已损坏」= 版本不匹配
- 「已登录,无法重复登录」= NTQQ 会话残留 → 用常规 QQ 正常登录该号再退出账号
- 配置按账号走：`QQNT/config/onebot11_<QQ>.json`（应用自动生成，UAC 下写入失败会给手动指引）
- **登录诊断三态**：QQ 进程在 + 6099(WebUI) 监听 + 3001 不监听 = NapCat 活着但**等账号登录**
  （快速登录凭据过期）→ 应用会自动弹 WebUI 扫码页；扫码后 3001 自动开放、daemon 自动连上
- launcher 控制台二维码必过期，扫码一律走 WebUI 页面
- 换号：设置页改 bot_qq → 全部停止 → 重新启动（onebot 配置自动重生成）

## 开发约定（在本工作区迭代时遵守）

1. **改任何前端**（qq_admin_ui.py 的 PAGE）后：`python -W error::SyntaxWarning -c "import ast; ast.parse(...)"`
   + 提取 `<script>` 用 `node -e "new Function(fs.readFileSync('extract.txt','utf8'))"` 双重校验
   （node --check 对非 .js 扩展名拒绝且 Mimosa 拦 .js 落盘，new Function 编译不执行是绕法）
2. 编辑工具只用 Edit/Write（bash heredoc 曾多次把 `\n`/`\x00`/JS 块写坏）
3. 数据文件路径段校验用黑名单式 `[/:*?"<>|\x00]`（白名单式会拒绝中文人设名）
4. **高危操作必须有二次确认**（自制 `dlgConfirm({danger:true})`，禁用原生 confirm/prompt）：
   - 必须确认：内容不可再生的删除（人设/表情文件/记忆流水/风格观察）、服务中断（停止组件）、
     放弃未保存修改、连带数据丢失的配置删除（如删白名单群会连带清分群覆盖）
   - 删除类操作也一律确认（删白名单群/删私聊白名单/删模型条目——用户实测反馈：删群静默直删不符合预期）
   - 不强制：新增、修改、可逆开关（用户能秒级自行恢复的操作不弹窗，避免确认疲劳）
   - 桌面关闭路径（qq_app exit_all）保留 tkinter 系统确认（JS 拦不住窗口关闭）
4. 对外请求：http.client + 常量主机；动态 URL 必须先 scheme/host 校验（拒环回/私有地址）
5. **绝不为了单测改写生产配置文件**（曾覆盖又误删 reply_config.json，靠记忆恢复）
6. Mimosa 钩子对 `subprocess shell=True` 拼接、未校验 open 动态路径会拦——参数列表 +
   显式 `_safe_path`/`_ensure_within` 前置校验可过
7. 改完重启对应组件（UI/agent/daemon 互不影响），UI 有看门狗会自动 reload 窗口

## 主人通道细节（排障速查）

- 触发前提：`app_config.owner_qq` 非空且消息 sender 与之相等
- 私聊遥控 `owner_command`：状态/用量/人设列表/切换人设 X/加群 X/移除群 X/
  开启|关闭 看图|联网搜索|防滥用/暂停/恢复/日志 N/帮助
- 任务桥 `_is_task_request`：「任务：/task:」前缀或任务滥用启发式命中；
  沙箱 worker 白名单 RUN（python/pip/dir/type/where/tree/findstr），产物在
  `app_config.task_workspace`（默认 `~/.zcode-qq-bot/tasks/`）
- 生图 `_DRAW_RE`+`_draw_prompt()`：`画：描述` 或自然说法（帮我画一张/给我画个/来一张/生成一张…），cogview-3-flash 免费档，偶发 1314 重试一次；系统提示词含生图能力认知（仅主人，未触发时引导格式）
- 复盘线程：每日 03:30（04:00-05:30 补跑窗口），统计→GLM 提炼→evolved.json→日报私聊主人

## 发布 TODO（面向公众）

PyInstaller 冻结（含 pywebview/pystray/PIL）+ 单实例锁 + 首次运行向导 +
NapCat Shell 文件内嵌释放与 QQ 版本校验 + 日志轮转 + UI 鉴权。

**打包注意**：用 `dev/build-exe.bat`（不要手敲 PyInstaller）。脚本会预检
`pyinstaller/pywebview/pystray/pillow`、用 `--collect-all webview` 收集
PyInstaller 实际要导入的包名 `webview`（发行包名才是 pywebview），并在产物上跑
`ZCodeQQBot.exe --self-test`；缺 webview 会直接报错，不会再产出“双击没反应”的 exe。


## 任务接力（ZCode 接管失败任务）
沙箱执行器处理失败的任务会记入 `<task_workspace>/PENDING.md`。
1. 读 PENDING.md 查看待接管任务（原始任务描述、沙箱目录、失败原因）
2. 与用户确认接管哪个 → 在 ZCode 全能环境中继续完成
3. 完成后告知用户，可选：把结果发回主人 QQ（POST daemon /send）

## 沙盒试运行（调试人设/防插嘴）
不打开 QQ 就能测试机器人的真实反应：
1. 构造 OneBot 消息事件 JSON（参照 mock_onebot.py 格式）
2. POST 到 daemon :39763 `/test/inject`，Header `X-QQBot-Token: <token>`
3. 等 5s 后查 agent.log 的 AGENT_DONE/AGENT_SKIP/AGENT_GATE_SKIP 看反应
4. 适合验证：人设修改效果、防插嘴判定、记忆标记格式

## ZCode 任务收件箱（zcode-tasks/）

主人在 QQ 里发「转交ZCode：<任务>」会把任务投递到收件箱（默认
`D:\ZCode\workspaces\qq-bot\zcode-tasks\`，或 task_workspace/zcode-tasks），
每个任务一个 `YYYYMMDD-HHMMSS.md` 文件。沙盒失败任务仍走 PENDING.md。

收件箱处理流程：
1. 列出 zcode-tasks/ 下未处理文件，向用户汇报待办任务清单
2. 用户选择接手 → 按文件内的任务描述在 ZCode 中完成
3. 完成后把结果摘要回复用户，并可选：POST daemon :39763 `/send`
   （body: chat_type=private, chat_id=<主人QQ>, texts=[结果]，
   Header X-QQBot-Token）把结果转发到主人 QQ
4. 已处理文件删除或加 `.done` 后缀归档，避免重复处理

## MCP 工具（qq-bot MCP 服务器）

本插件自带 MCP 服务器（.mcp.json → scripts/qq_mcp_server.py），ZCode 会话中可直接调用
（前提：机器人「ZCode 联动」总开关开启）：

- qq_status / qq_logs —— 机器人状态与日志
- qq_send(chat_type, chat_id, text) —— 以机器人身份发消息
- qq_notify(text) —— 给主人 QQ 发 [ZCode] 前缀通知（长任务完成提醒首选；受「通知」开关门控）
- qq_inject(...) —— 注入测试消息（调试人设/触发，不经过真实 QQ）
- qq_config_get / qq_config_set —— 读改回复配置
- qq_memory_add(scope, id, text) —— 写入长期记忆
- qq_persona_list / qq_persona_switch —— 人设管理
- qq_pause(action) —— 暂停或恢复机器人的回复（暂停后群聊和私聊都不回；恢复要用本工具、/qqpause 或管理台的暂停按钮，聊天里说「恢复」不管用；action=pause / resume / toggle，缺省 toggle）
- qq_task_done(task_file?, result) —— 收件箱任务完成回执（机器人会自动把结果转发主人 QQ）
- qq_sticker_add(path, desc?) —— 本地图片一键入库表情包 _zcode 池（受「表情包入库」开关门控）

ZCode 输入框旁有机器人状态小指示器（插件扩展每 15 秒刷新：在线/连接中/已暂停/没在运行），点一下用浏览器打开管理台。另有三个斜杠命令：/qq 发消息、/qqstatus 查状态、/qqpause 暂停|恢复。

## 审阅机器人表现（配合 复盘报告）

机器人每日复盘会写 `BOT_REPORTS/YYYYMMDD.md`（需在「ZCode 联动」页开启）。
用户说"审阅一下机器人最近表现"时：
1. 读最近几份 BOT_REPORTS + qq_logs 抽查
2. 产出具体建议：人设微调（给出改前/改后文案）、记忆清理清单（哪些该删）、
   风控/频率建议
3. 用户确认后通过 MCP（qq_config_set / qq_memory_add / qq_persona_ 相关 UI API）应用
4. 用 qq_notify 告知主人已应用

## GUI 任务的 computer-use 接力

机器人设备操控可原生打开/关闭程序，但**精细 GUI 操作**（点按钮、填表单）交给
ZCode 的电脑控制插件（computer-use）：主人在 QQ 转交任务时写明 GUI 步骤 →
ZCode 会话接手后用 computer-use 执行 → qq_task_done 回传结果。
机器人自身不做截屏点击（保持零 GUI 依赖）。
