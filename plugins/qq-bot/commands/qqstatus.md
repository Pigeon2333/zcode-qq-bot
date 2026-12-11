---
description: 查看机器人运行状态（三四行中文简报，不贴原始输出）
---
调用本插件的 MCP 工具 qq_status，按下面的样子用简体中文回复（总共不超过四行）：

- 第 1 行 运行：daemon 在不在运行、QQ 连上没有（ws_connected）。
- 第 2 行 暂停：agent 是否处于暂停中。
- 第 3 行 收发：已收 N 条 · 已发 N 条（daemon.stats.received / sent）。
- 没在运行或异常时如实说明是哪一层的问题（daemon 连不上 / QQ 未连接 / 已暂停），不要猜测别的故障。

不要贴原始 JSON 或字段名，不要出现 QQ 号、群名；工具不可用时如实说明。
