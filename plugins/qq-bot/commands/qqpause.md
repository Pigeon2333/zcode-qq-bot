---
description: 暂停或恢复机器人自动回复（缺省在暂停/恢复之间切换）
argument-hint: [暂停|恢复|切换]
---
调用本插件的 MCP 工具 qq_pause 暂停或恢复机器人自动回复：

- 输入含「暂停」→ action="pause"；含「恢复」「继续」→ action="resume"；输入为空或「切换」→ action="toggle"。
- 只用 qq_pause；该工具不可用（比如机器人没运行或工具未注册）时如实说明，不要改用 qq_config_set 或私聊遥控等别的途径去暂停。
- 发完用一句话报告当前状态：是已暂停还是正在自动回复。
