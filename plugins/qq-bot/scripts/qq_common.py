#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_common.py — 公共基础：路径推导、环境配置、端口约定

发布适配原则：
  - 一切路径由本模块动态推导，任何业务文件禁止硬编码绝对路径
  - 环境差异（QQNT 安装目录、机器人账号、端口）集中在 app_config.json，
    不存在时自动生成默认值（QQNT 目录用注册表探测）
  - 数据目录 ~/.zcode-qq-bot/（跟随用户家目录，跨用户可用）
"""

import json
import os
import pathlib
import time
import winreg

# 脚本目录（本文件所在目录），所有业务脚本与其同级
SCRIPTS_DIR = os.path.dirname(os.path.realpath(__file__))
# 数据目录（用户家目录下）
# 数据目录：默认 ~/.zcode-qq-bot；可用环境变量 QQBOT_DATA_DIR 覆盖
# （发布版测试 / 便携多实例用；生产保持默认）
DATA_DIR = os.environ.get("QQBOT_DATA_DIR") or os.path.join(
    os.path.expanduser("~"), ".zcode-qq-bot")
DATA_ROOT = pathlib.Path(DATA_DIR)

APP_VERSION = "0.5.30"         # 发布版本号（更新检查与本页展示用；发版时同步改）

# 对话架构 v2 各项的默认值（agent 读、设置页展示，共用这一份；没在
# reply_config.json 里写过的键就取这里的值）。
# 原则：会改变「机器人表现」的选项一律是设置，不写死；默认值保持改造前的做法。
#   - prompt_v2 / reply_v2 / reply_json 默认开：换的是做法（怎么判定、怎么输出、
#     怎么装配提示词），不是风格；关掉任一项即回到从前。
#   - vision_caption 默认关：后台识图会把会话里的图片发给模型服务商识别，属于
#     第三方信息类功能——独立开关、默认关闭。
#   - vision_shrink_enabled / vision_gif_first_frame 默认关：识图前改写图片
#     （缩图/取首帧）——关着时送给模型的数据与从前逐字节一致。
#   - len_follow_group / proactive_mode=reason / nudge_mode=restrained / react_only
#     默认关或为旧值：这四种是风格偏好（更短、更克制、可以不说话），要用户自己选。
#   - direct_must_reply 默认开：只保证「被点名了会应一声」，不规定怎么说。
ARCH_V2_DEFAULTS = {
    "prompt_v2": True,                   # 提示词 v2：长历史窗口 + 紧凑行
    "reply_v2": True,                    # 回复策略 v2：统一判定 + 策略层
    "reply_json": True,                  # v2 下主调用用结构化输出（要 reply_v2 开着才生效）
    "vision_caption": False,             # 后台识图：图到达即在后台生成一行描述（要 reply_v2）
    "vision_caption_model": "",          # 识图模型；留空＝不指定，按模型链的顺序找能看图的模型。
                                          # 不设内置默认值：不是所有用户都用同一家模型（2026-11-25）
    "vision_caption_daily_cap": 600,     # 每天最多识多少条带图消息（0=不识）
    "vision_shrink_enabled": False,      # 识图前先把大图缩小（等比缩到长边上限后重编码）
    "vision_shrink_max_side": 1024,      # 缩图后的长边上限（像素）；合法 256-4096，坏值回默认
    "vision_gif_first_frame": False,     # 识图前把动图（GIF）转成第一帧静态图
    "direct_must_reply": True,           # 直接@或回复时必须回应（模型沉默时带提示重试一次）
    "len_follow_group": False,           # 向群友的消息长度看齐（关：长度只受「闲聊回复长度上限」约束）
    "proactive_mode": "open",            # 主动消息风格：open=随缘找话头（从前）；reason=有具体由头才发
    "nudge_mode": "classic",             # 追聊风格：classic=从前；restrained=只在话没说完/有新进展时
    "react_only": False,                 # 允许只挂表情不说话（关：总是说话，表情只作点缀）
    "hist_lines": 50,                    # v2 历史窗口行数（10-120）
    "hist_budget_chars": 5000,           # v2 历史块字符预算，超出时丢最旧的（1000-20000）
}
ARCH_V2_BOOL_KEYS = ("prompt_v2", "reply_v2", "reply_json", "vision_caption",
                     "vision_shrink_enabled", "vision_gif_first_frame",
                     "direct_must_reply", "len_follow_group", "react_only")
ARCH_V2_MODES = {"proactive_mode": ("open", "reason"), "nudge_mode": ("classic", "restrained")}
ARCH_V2_RANGES = {"hist_lines": (10, 120), "hist_budget_chars": (1000, 20000),
                  "vision_shrink_max_side": (256, 4096)}

# 表情回应（QQ 系统表情，NapCat set_msg_emoji_like 的 emoji_id）。
# agent 教学 / daemon 执行 / 管理台勾选三方共用的全集；默认全开。
REACT_EMOJIS = [
    ("129", "👍 赞"), ("4", "😏 得意"), ("2", "😊 可爱"), ("5", "😭 流泪"),
    ("8", "😴 睡"), ("63", "🍉 吃瓜"), ("74", "🐶 狗头"),
]
REACT_EMOJI_IDS = [e[0] for e in REACT_EMOJIS]
# 更新默认指向主仓库（已开源，release 资产匿名可读；旧发布仓库已归档）
DEFAULT_UPDATE_REPO = "Pigeon2333/zcode-qq-bot"

APP_CONFIG_PATH = DATA_ROOT / "app_config.json"

DEFAULT_CONFIG = {
    "qqnt_dir": "",            # 空 = 自动探测注册表；探测失败由用户在设置页填写
    "bot_qq": "",              # 机器人 QQ 号
    "owner_qq": "",            # 主人 QQ（任务模式与私聊遥控的唯一白名单，空=禁用）
    "task_workspace": "",      # 任务沙箱根目录（空=~/.zcode-qq-bot/tasks；可指向 ZCode 工作区子目录）
    "protocol_backend": "napcat",  # 协议框架：napcat=QQNT注入（默认）| llonebot=独立协议实现
    "llonebot_ws_port": 3002,  # LLOneBot 的 OneBot WS 服务端口（与 NapCat 的 3001 分开）
    "llonebot_dir": "",        # LLOneBot 安装目录（空=数据目录/llonebot；切换框架不丢数据）
    "napcat_ws_port": 3001,
    "onebot_ws_url": "",       # 外部协议端（external_ws）的正向 WebSocket 地址；空串＝还没配
    "onebot_media_mode": "auto",  # 发图片/语音给协议端的方式：auto=按框架兜底 | base64 | file
    "onebot_ws_preset": "",    # 外部协议端的连接预设：""＝通用 | "snowluma"＝SnowLuma（只认这两个值，别的按通用；不登记进这里就读不到也存不上）
    "daemon_port": 39763,
    "agent_admin_port": 39764,
    "ui_port": 39765,
    "autostart_with_windows": False,
    "auto_power_on": False,    # 打开应用窗口后自动启动机器人组件
    "close_action": "tray",    # tray=最小化到托盘 | exit_app=退出应用(机器人保持) | exit_all=退出并停止机器人
    "review_time": "03:30",    # 夜间复盘触发时间（HH:MM）
    "backup_enabled": True,    # 每日数据快照开关
    "backup_time": "04:00",    # 备份触发时间（HH:MM）
    "backup_dir": "",          # 备份目录（空=~/.zcode-qq-bot/backups）
    "logs_dir": "",            # 日志目录（空=~/.zcode-qq-bot/logs；改动重启各组件后生效）
    "logs_autoclean_enabled": False,  # 日志自动清理（删 N 天前的 *.log）
    "qq_version_lock": True,  # 锁定 QQ 版本（hosts 屏蔽自动更新，保护 NapCat 兼容）
    "napcat_mode": "qqnt",    # qqnt=跟随用户 QQ 安装 | runtime=独立运行时（分离布局，QQ 升级不影响机器人）
    "logs_keep_days": 30,      # 日志保留天数（1-365）
    "owner_bilibili_uid": "",  # 主人的 B 站 UID（B站插件站内私信分享目标；曾漏在白名单外导致存了读不到）
    "backup_keep_days": 30,    # 备份保留天数（超过自动清理）
    "backup_excluded": [],     # 备份范围排除的组名（见 BACKUP_GROUPS；默认空=全备）
    "backup_keep_copies": 30,  # 每个备份保留份数（超过自动清理最旧的）
    "evolved_max_notes": 30,   # 自进化观察每人设保留上限（30-300；只影响存档）
    "evolved_inject_notes": 12,  # 自进化注入提示词条数（4-40；直接影响每条回复 token）
    "evolve_feedback_enabled": False,  # 用聊天反馈筛选自进化观察（默认关=行为同从前；开着时新观察先候选、攒够正反馈才生效）
    "evolved_active_max": 20,  # 生效（active）观察条数封顶（20-100；超出按反馈分退回候选，开关开着时由每日归纳执行）
    "timezone": "Asia/Shanghai",  # 机器人时区（IANA 名，影响 AI 感知的时间）
    "device_ctrl_enabled": False,  # 设备操控（高危，默认关）
    "device_ctrl_2fa": True,       # 设备操控动态授权码（每次需验证；旧开关，新开关 owner_auth_code_enabled 没设过时跟随它）
    "owner_auth_code_enabled": None,  # 危险操作是否需要授权码（设备操控的危险动作，以及工具循环里的 danger 级动作）；None＝跟随旧的 device_ctrl_2fa，用户没设过时行为不变
    "device_ctrl_protected_dirs": [],  # 额外保护目录（不可搜索/发送）
    "device_ctrl_actions": False,  # 动作执行（打开/关闭程序等真操作；独立高危开关，默认关）
    "device_ctrl_open_allow_exe": False,  # 「打开」动作允许启动程序和脚本（默认只开文档/媒体/文件夹/网页）
    "sched_pause_enabled": False,  # 定时暂停（时段内停止一切回复+零消耗）
    "sched_pause_start": "23:00",  # 暂停开始时间
    "sched_pause_end": "07:00",    # 暂停结束时间（支持跨午夜）
    "agent_workers": 1,        # 同时处理的会话数（1-8；1=逐个处理，与从前一致）
    "watchdog_enabled": True,      # NapCat 活性看门狗（半死连接检测）
    "watchdog_mode": "auto",       # auto=自动恢复（重连+重启 NapCat）| alert=仅告警
    "watchdog_interval": 120,      # 探测间隔秒（60-600）
    "qq_status_auto": False,       # 自动设置 QQ 在线状态（上线→在线；手动停止前→离开）
    "bot_name_enabled": False,     # 固定自称（开=覆盖所有人设卡的名字）
    "bot_name_value": "智谱娘",
    "owner_name_enabled": False,   # 固定主人称呼（开=覆盖人设里对主人的叫法）
    "owner_name_value": "主人",
    "user_blacklist": [],         # 用户黑名单：命中的 QQ 号无论群聊/私聊/@/关键词/戳一戳一律不响应
    "weather_city": "",           # 机器人所在地（城市名；主动消息感知当地天气，空=不感知）
    "api_proxy": "",               # API 出站代理（http://host:port；供 OpenAI/Grok/Gemini 等境外供应商用）
    "allow_local_api": False,      # 允许模型服务用本机/内网地址（WP-27c）。默认关＝地址闸与从前逐字节相同；只管模型服务，取图不跟它走
    "zcode_bridge_enabled": False, # ZCode 联动总开关（需本机安装 ZCode；以下子项都受它门控）
    "zcode_handoff_enabled": False,    # 任务转交（转交ZCode 指令 + 收件箱）
    "zcode_return_enabled": True,      # 收件箱任务完成后自动回传 QQ
    "zcode_notify_enabled": True,      # 允许 ZCode 侧（MCP qq_notify）向主人 QQ 发通知
    "zcode_reports_enabled": False,    # 每日复盘报告写入 ZCode 工作区 BOT_REPORTS/
    "zcode_sticker_enabled": False,    # 表情包生产线（MCP qq_sticker_add 一键入库）
    "zcode_watch_enabled": False,      # ZCode 进程监控（退出/重启时 QQ 提醒）
    "zcode_cron_enabled": False,       # 定时 ZCode 任务（定时 HH:MM zcode 任务）
    "zcode_context_enabled": False,    # 主动消息感知主人在 ZCode 的近期项目（默认关，隐私）
    # 读 ZCode 项目上下文（PP-3b；受 zcode_bridge_enabled 总开关门控）。三个
    # 能力各自独立开关、默认关（隐私）：读到的记忆与会话正文会发给模型服务商；
    # 只有主人私聊能用；往记忆里追加的每一条都要主人复述确认。
    "zcode_ctx_memory": False,         # 允许读项目记忆（找/读记忆；主人私聊自动带索引也由它管）
    "zcode_ctx_sessions": False,       # 允许读会话历史（列/读会话，只在指定范围内）
    "zcode_ctx_write": False,          # 允许往记忆里追加条目（每条都要主人确认，不可关）
    "zcode_ctx_auto_index": True,      # 主人私聊自动带默认项目的记忆索引（memory 开且默认项目在允许范围才生效）
    "zcode_ctx_projects": [],          # 允许使用的项目键（规范化工作区绝对路径；空＝一个都不允许）
    "zcode_ctx_session_scope": {},     # 每项目会话范围：缺键/null＝全部会话；会话 id 列表＝只有列出的
    "zcode_ctx_default_project": "",   # 默认项目键（须在允许清单里；自动带索引与工具省略 project 时用）
    "zcode_ctx_root": "",              # ZCode 数据根（…\\.zcode\\cli；空＝~/.zcode/cli）
    "zcode_ctx_read_budget": 3400,     # 每次读调用最多返回的字符数（工具读取实际上限见管理台说明）
    "zcode_ctx_write_max": 1500,       # 单条记忆正文最多字符数
    "zcode_ctx_write_daily": 20,       # 每天最多追加条数
    "ui_allow_sandbox_cors": True,     # 允许 ZCode 侧栏插件面板调用管理台接口（沙箱来源跨域，默认开；跨域仍只放行沙箱来源）
    "plugin_sandbox_enabled": True,  # 插件进程隔离总开关（WP-16）：开＝清单标了 "sandbox": true 的插件在独立宿主进程里跑；关＝全部同进程（回退用）；缺键＝开
    "plugin_unzip_max_mb": 64,     # 插件包解压后总大小上限（MB）：安装/更新/预览解包时声明字节合计超过就拒绝；0＝不限（合法 0-4096）
    "plugin_unzip_max_files": 2000,  # 插件包内条目数上限（文件＋目录都算）：超过就拒绝；0＝不限（合法 0-100000）
    "update_check": True,          # 启动时检查 GitHub Release 新版本（只查一次，不自动装）
    "update_repo": DEFAULT_UPDATE_REPO,  # 更新源仓库 owner/name（可改成自己的 fork/镜像）
    "update_token": "",            # 私有仓库读取 Release 用的 GitHub Token（留空=公开仓库匿名读）
    "update_mirror": "auto",       # 下载加速：auto=直连失败自动换镜像 | off=只直连 | 自定义前缀
    "update_skip_version": "",     # 用户选择跳过的版本号（如 0.1.2）
}

# 从备份恢复时保留本机现值的键（WP-33，2026-12-17 用户定）：端口、目录、协议框架、
# 开机自启这些跟「这台电脑」绑定——换机 / 重装后从备份恢复，备份里的值会让组件
# 互连不上、找错目录、旧机的自启与任务目录接管本机。只在恢复这一侧生效（备份仍是
# 全量；想连端口一起还原的人恢复后手工改）。合并规则见 restore_app_config_text。
# 2026-12-18 用户定再加三个：外部协议端地址与连接预设（换机后多半要重填）、
# ZCode 数据根（跟机器上的安装位置走；默认空串＝跟随用户目录）。
HOST_SETTINGS = ("ui_port", "daemon_port", "agent_admin_port", "napcat_ws_port",
                 "llonebot_ws_port", "qqnt_dir", "llonebot_dir", "task_workspace",
                 "backup_dir", "logs_dir", "autostart_with_windows", "protocol_backend",
                 "onebot_ws_url", "onebot_ws_preset", "zcode_ctx_root")


def onebot_ws_url_error(url):
    """外部协议端地址的合规校验（前后端共用这一份规则）。返回给用户看的
    错误文案，空串表示合规；空地址（还没配）也算合规。

    规则：去掉首尾空白后必须是 ws:// 或 wss://；必须有主机；不许携带用户
    信息（user:pass@）与片段（#）；路径与查询串只允许可见 ASCII（0x21–0x7E，
    空格与中文要先做 URL 编码）；端口写得不合法（非数字 / 超范围）也算不
    合规。文案不带 URL 原文——查询串里可能有访问令牌。与 daemon 连接入口
    的校验（WSClient.connect 的 ValueError）同一口径。"""
    import urllib.parse
    u = str(url or "").strip()
    if not u:
        return ""
    if not u.lower().startswith(("ws://", "wss://")):
        return "外部协议端地址必须以 ws:// 或 wss:// 开头"
    try:
        p = urllib.parse.urlsplit(u)
        port = p.port          # 非数字或超出 0-65535 时 urlsplit 会抛 ValueError
    except ValueError:
        return "外部协议端地址的端口不合法"
    if not p.hostname:
        return "外部协议端地址缺少主机"
    if p.username is not None or p.password is not None:
        return "外部协议端地址不允许携带用户信息（user:pass@），令牌请填到访问令牌栏"
    if p.fragment:
        return "外部协议端地址不允许携带 # 片段"
    path_q = p.path + (("?" + p.query) if p.query else "")
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in path_q):
        return ("外部协议端地址的路径与参数只允许可见 ASCII 字符，"
                "空格与中文需要先做 URL 编码")
    if port is not None and not (1 <= port <= 65535):
        return "外部协议端地址的端口不合法"
    return ""


# 取图限频（reply_config 的 risk_limit_image_fetch_per_min / _per_day）的默认值与
# 上限：daemon 读配置时兜底、管理台显示默认值与保存时钳制都用这一份，别各抄一遍。
# 每项 (默认, 上限)；0 = 该项不限。取值与从前一致（2026-12-10 只是把散落的字面值收拢）
IMG_FETCH_PER_MIN = (10, 1000)       # 每分钟最多取几张图
IMG_FETCH_PER_DAY = (150, 100000)    # 每天最多取几张图

# 备份/恢复统一文件清单（basename 冲突无；子目录文件扁平存放）
# 备份范围分组（UI 勾选用）。critical=True 的组取消勾选时 UI 弹强提醒
# 二次确认；group 键存 app_config.backup_excluded（被取消的组名列表）。
BACKUP_GROUPS = [
    {"group": "persona", "label": "人设与风格", "critical": True,
     "desc": "人设合集（含每人设风格卡）、通用风格卡、分对象人设路由、自进化"
             "观察——机器人的「性格」本体，重建成本最高（长期积累），强烈建议备份",
     "files": ["personas/collection.json", "styles/current_style.md",
               "styles/evolved.json", "persona_routes.json"]},
    {"group": "memory", "label": "长期记忆", "critical": True,
     "desc": "机器人对群友/好友的记忆流水（谁说过什么、喜好等）——纯积累型"
             "数据，丢了无法再生，强烈建议备份",
     "files": ["memory_stream.jsonl"]},
    {"group": "config", "label": "行为与开关配置", "critical": False,
     "desc": "回复模式/白名单/私聊/模型链/应用设置等——丢了可手动重配",
     "files": ["group_reply_modes.json", "reply_config.json",
               "private_config.json", "group_whitelist.json",
               "model_chain.json", "model_routes.json", "app_config.json"]},
    {"group": "voice", "label": "语音音色", "critical": False,
     "desc": "克隆音色（索引+参考音频本体）、微调模型索引——音频本体很小"
             "（约 1MB）会一起备；微调模型文件太大只备索引，丢了需重新导入",
     "files": ["gsv_voices.json", "gsv_ft_models.json", "gsv_voices"]},
    {"group": "plugins", "label": "插件与导入数据", "critical": False,
     "desc": "插件启停/设置状态、各插件的私有数据（热点配置与历史、风格学习"
             "的样本与记录）、聊天导入库——丢了插件数据清零、导入需重来",
     "files": ["plugins_state.json", "plugins_data", "chat_import"]},
    {"group": "misc", "label": "表情/成员画像/日报", "critical": False,
     "desc": "表情包索引（图片本体体积原因不备）、成员画像、每日复盘日报、"
             "设备操控流程、定时任务、用量流水——丢了影响小或可再生",
     "files": ["stickers.json", "member_profiles.json", "daily_summaries",
               "device_ctrl_flow.json", "cron_tasks.json",
               "proactive_state.json", "usage_log.jsonl", ".last_review_pos"]},
]

# 展平的完整清单（执行侧用：按 excluded 组过滤）
BACKUP_FILES = [f for g in BACKUP_GROUPS for f in g["files"]]


def backup_files_for(app_cfg):
    """按用户勾选返回实际备份文件清单。
    app_cfg.backup_excluded = 被取消勾选的组名列表（默认空=全备）。"""
    try:
        excluded = set(str(x) for x in (app_cfg or {}).get("backup_excluded") or [])
    except Exception:
        excluded = set()
    return [f for g in BACKUP_GROUPS if g["group"] not in excluded
            for f in g["files"]]

# 密钥类（api_keys.json / zhipu_api_key / token / ws_token）刻意不备份：备份目录
# 可能被用户指向网盘同步盘，避免明文密钥外泄。

# 多供应商注册表（chat/completions 均为 OpenAI 兼容）
# custom 供应商的 base 由 Key 条目自带 base_url。
# 注：openai/grok/gemini 国内直连不可达，需在设置里配 API 代理。
API_PROVIDERS = {
    "zhipu": {"label": "智谱", "base": "https://open.bigmodel.cn",
              "path": "/api/paas/v4/chat/completions"},
    "deepseek": {"label": "DeepSeek", "base": "https://api.deepseek.com",
                 "path": "/v1/chat/completions"},
    "kimi": {"label": "Kimi 月之暗面", "base": "https://api.moonshot.cn",
             "path": "/v1/chat/completions"},
    "openai": {"label": "OpenAI", "base": "https://api.openai.com",
               "path": "/v1/chat/completions"},
    "grok": {"label": "xAI Grok", "base": "https://api.x.ai",
             "path": "/v1/chat/completions"},
    "gemini": {"label": "Gemini", "base": "https://generativelanguage.googleapis.com",
               "path": "/v1beta/openai/chat/completions"},
    # OpenCode（opencode.ai/inference/go）：Go / Go Plus / Go Teams 三种订阅
    # 共用同一端点、同一 API Key、同一套头（官方文档明确：额度不同，API 面
    # 相同）→ 整合为单一「OpenCode」预设，用户无需按套餐分别配置。
    # 要求：x-opencode-session 头（稳定会话 ID，路由+prompt 缓存）+ 自报 UA。
    # base 只到 /inference/go（若贴 models 列表地址会被 provider_endpoint 纠偏）。
    "opencode": {"label": "OpenCode（Go / Go Plus / Go Teams）",
                 "base": "https://opencode.ai/inference/go",
                 "path": "/v1/chat/completions", "session_header": True},
    # CommandCode（commandcode.ai）：OpenAI 兼容；模型 ID 带厂商前缀
    # （deepseek/deepseek-v4-flash、moonshotai/Kimi-K3.1-Pro…）。
    # Go 套餐无 API 权限（403 upgrade_required）——需 GOAT/Pro/Max 及以上。
    "commandcode": {"label": "CommandCode",
                    "base": "https://api.commandcode.ai/provider/v1",
                    "path": "/chat/completions"},
    # Anthropic（WP-27a）：唯一不是 OpenAI 兼容形状的预设供应商——接口形状
    # 用 shape 字段标注（provider_shape / qq_anthropic.is_anthropic 判）。
    # Messages 接口：POST /v1/messages（官方 SDK
    # resources_messages_messages.py:1310），必填 max_tokens，认证见
    # qq_anthropic.headers。
    "anthropic": {"label": "Anthropic", "base": "https://api.anthropic.com",
                  "path": "/v1/messages", "shape": "anthropic"},
}

# 各供应商的默认模型链型号（WP-27b；anthropic 一条为 WP-27a 加）：仅「模型
# 链文件缺失/为空 且 主 Key 是该供应商」时用作默认链（见
# qq_bot_agent.default_chain）。只登记已对官方文档或官方 SDK 留档核对过
# 现行型号的几家（出处与核对日期见各自注释）；OpenAI / Grok / Gemini /
# OpenCode / CommandCode 官方页面核不到，不登记＝这几家维持旧的回退链。
PROVIDER_DEFAULT_MODELS = {
    # DeepSeek 官方「模型与价格」页（api-docs.deepseek.com/quick_start/
    # pricing，2026-12-14 核）：现列 deepseek-flash（V4.1-Flash，支持思考/
    # 非思考、看图、100 万上下文）与 deepseek-v4-pro（V4-Pro）；页面上已
    # 无 deepseek-chat / deepseek-reasoner（旧别名仍被接受）。
    "deepseek": ["deepseek-flash", "deepseek-v4-pro"],
    # Kimi 开放平台模型页（platform.kimi.com/docs/models，2026-12-14 核）：
    # 现列 kimi-k3.1-pro / kimi-k3.1-pro-highspeed / kimi-k3；K2 系列在
    # 「已下线」一节。
    "kimi": ["kimi-k3.1-pro-highspeed", "kimi-k3.1-pro"],
    # Anthropic（WP-27a）：官方 SDK 的型号清单本地留档（refs\
    # anthropic_sdk_models\types_model.py:10-11；SDK main 分支，2026-12-13
    # 取）：小档 haiku、中档 sonnet。官方文档站本机网络不可达，以留档
    # 清单为准（未对真实服务端验证过各型号的输出上限）。
    "anthropic": ["claude-haiku-5-5", "claude-sonnet-5-5"],
}

# 各供应商的密钥环境变量（WP-27b）：glm_key 的「环境变量优先」从智谱一家
# 扩到全部供应商，变量名逐家定、按序查看。anthropic 只认 ANTHROPIC_API_KEY
# （ANTHROPIC_AUTH_TOKEN 是另一种用途的凭证，不认）；custom 不设（没有
# 环境变量）。仅进程内读，不落文件、不打日志输出值。
PROVIDER_KEY_ENV = {
    "zhipu": ("ZHIPU_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "kimi": ("KIMI_API_KEY", "MOONSHOT_API_KEY"),
    "openai": ("OPENAI_API_KEY",),
    "grok": ("XAI_API_KEY", "GROK_API_KEY"),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "opencode": ("OPENCODE_API_KEY",),
    "commandcode": ("COMMANDCODE_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
}


def env_key(provider):
    """供应商 → 环境变量里的密钥（没有则空串）。按 PROVIDER_KEY_ENV 依次
    取，去首尾空白；值必须只含可打印 ASCII（0x20–0x7E）否则当作没有；
    读环境变量抛任何异常都当作没有。只在进程内读：不写文件、不打日志
    输出值。"""
    names = PROVIDER_KEY_ENV.get(str(provider or "").strip().lower())
    if not names:
        return ""
    for name in names:
        try:
            val = os.environ.get(name)
        except Exception:
            continue
        if not isinstance(val, str):
            continue
        val = val.strip()
        if val and all(0x20 <= ord(ch) <= 0x7E for ch in val):
            return val
    return ""


# 本地模型网关开关（WP-27c）：app_config 的 allow_local_api 打开时，api_host_check 在
# 结论不通过之后再看一眼「这个主机是不是明确指向本地」，是才放行——给接本机或
# 局域网里自建模型服务（本地部署的推理服务、本地网关）用的。开关默认关；关着时
# api_host_check 的行为与加开关之前逐字节相同。
#
# 「明确指向本地」的地址段：显式白名单，只用这些。为什么不写成「非公网就放行」：
# Python 的地址判定把 198.18.0.0/15（代理软件 TUN 模式的假地址段）也算作私网，
# 按「非公网」放行会把代理假地址一起放过去，用户就看不到「TUN 模式」那句提示了。
# 所以 198.18.0.0/15、链路本地、组播、未指定、其余保留地址都不在表里。
# 100.64.0.0/10（共享地址段）不在这张表里，也不需要：现行闸本来就把它当公网
# 放行，本单没有动它。
LOCAL_API_NETWORKS = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12",
                      "192.168.0.0/16", "::1", "fc00::/7")


def local_api_allowed():
    """本地模型网关开关（app_config.allow_local_api）开着没有：只有配置里的值
    严格等于 True 才算开。读配置抛任何异常、配置不是字典、值不是布尔，一律按
    关处理（关＝地址闸与从前逐字节相同）。"""
    try:
        cfg = load_app_config()
    except Exception:
        return False
    return isinstance(cfg, dict) and cfg.get("allow_local_api") is True


def _local_api_target(h, resolved):
    """开关打开时「这个主机是不是明确指向本地」（api_host_check 调）：是就回那个
    地址（字符串），不是就回空串。只看手头已有的结果，不为域名再解析一次——校验
    与真正建连之间本来就有一次重新解析的窗口，别再多开一次。判定顺序：
      - 主机名是 IP 字面量（ipaddress 认得，含 IPv6）→ 看它落在不在白名单；
      - localhost：api_host_check 在解析之前就回 bad_host，手头没有解析结果，
        这是唯一要补一次解析的情形——结果落在白名单才算，解析不出来仍然拒绝；
      - 其余名称：看 api_host_check 已经拿到的解析结果（resolved）落在不在白名单；
        没有解析结果（*.local 的 bad_host、dns_failed）的不去解析、仍然拒绝——
        *.local 是组播域名，局域网里任何人都能应答。"""
    import ipaddress
    import socket
    try:
        addr = ipaddress.ip_address(h)
    except ValueError:
        addr = None
    if addr is None and h.lower() == "localhost":
        try:
            addr = ipaddress.ip_address(socket.gethostbyname(h))
        except (OSError, ValueError):
            return ""
    elif addr is None:
        if not resolved:
            return ""
        try:
            addr = ipaddress.ip_address(resolved)
        except ValueError:
            return ""
    nets = [ipaddress.ip_network(n) for n in LOCAL_API_NETWORKS]
    return str(addr) if any(addr in net for net in nets) else ""


def api_host_check(host, *, allow_local=None):
    """API 主机安全校验（带细节）：返回 (ok, reason, ip, err)。

    safe_api_host 只回一个布尔，「域名解析失败」和「解析到非公网地址」两种
    情况混在同一句报错里，用户无从下手（2026-11-29 故障：代理 TUN 模式把
    模型服务域名解析成假 IP，机器人整夜调不到模型只报「主机被拒绝」）。
    本函数把细节拆开，调用方按 reason 给可操作的提示：
      ok=True    → reason=""，ip=解析到的公网地址
      reason="bad_host"    → 空/localhost/*.local（未做 DNS 解析）
      reason="dns_failed"  → 域名解析失败，err=系统错误原文，ip=None
      reason=地址类别（loopback/private/reserved/link_local/multicast/
              unspecified，与 ipaddress 的判定属性同名）→ 解析成功但非公网，
              ip=解析结果
    判定口径与原 safe_api_host 逐字一致：非公网=private/loopback/reserved/
    link_local/multicast/unspecified 任一为真。

    allow_local（WP-27c 本地模型网关开关；只能按关键字传）：结论不通过之后要不要
    再看一眼「是不是明确指向本地」——
      None（缺省）＝跟随设置里的开关（local_api_allowed）；
      True＝一律按「开关打开」处理，不读配置；
      False＝一律严格、只许公网，不读配置，与加开关之前的行为逐字节相同
             （取图那条路用它：qq_daemon._self_download_image）。
    开关关着（或 False）时本函数的返回与加开关之前逐字节相同。开关打开也只放行
    「明确指向本地」的主机（白名单 LOCAL_API_NETWORKS、判定 _local_api_target），
    放行时返回 (True, "", 解析结果或那个字面量, "")；其余照原结论返回，原因类别
    不改（198.18.x.x 仍是 private，「TUN 模式」那句提示因此保得住）。公网地址的
    路径不做任何多余的事、不读配置。"""
    import ipaddress
    import socket
    h = str(host or "").strip().rstrip(".")
    res = None      # 原流程的解析结果（只有确实解析过才有值）
    if not h or h.lower() in ("localhost",) or h.endswith(".local"):
        result = (False, "bad_host", None, "")
    else:
        try:
            ip_str = socket.gethostbyname(h)
        except OSError as e:
            result = (False, "dns_failed", None, str(e))
        else:
            try:
                addr = ipaddress.ip_address(ip_str)
            except ValueError:
                # gethostbyname 返回的不是合法 IP（罕见）：按解析失败处理
                result = (False, "dns_failed", None, "解析结果不是合法 IP：%s" % ip_str)
            else:
                res = ip_str
                result = (True, "", ip_str, "")
                for attr in ("loopback", "private", "reserved", "link_local",
                             "multicast", "unspecified"):
                    if getattr(addr, "is_" + attr):
                        result = (False, attr, ip_str, "")
                        break
    if result[0]:
        return result      # 公网地址：原样返回，不多做任何事、不读配置
    if allow_local is False:
        return result
    if allow_local is not True and not local_api_allowed():
        return result
    target = _local_api_target(h, res)
    if target:
        return (True, "", target, "")
    return result


def safe_api_host(host, *, allow_local=None):
    """API 主机安全校验：拒绝 localhost/环回/私网/保留地址（防 SSRF 打内网服务）。
    对外仍是布尔、口径不变；要看「为什么拒」用 api_host_check。
    allow_local（只能按关键字传）原样转给 api_host_check：None＝跟随本地模型网关
    开关，False＝一律严格（取图那条路用），True＝一律按开关打开处理。"""
    ok, _reason, _ip, _err = api_host_check(host, allow_local=allow_local)
    return ok


def provider_endpoint(provider, base_url=""):
    """供应商 → (base, path)。custom 必须给 base_url；未知供应商回落智谱。
    base_url 常见误填（2026-11-19 用户踩坑）：把「模型列表」或「完整
    chat/completions 地址」贴进来 —— 统一纠偏：先去掉结尾的
    /v1/models 与 /(v1/)chat/completions；再视供应商决定是否剥裸 /v1：
    内置供应商的 path 若已自带版本段（commandcode 的 /chat/completions 前面
    已有 /v1 在 base 里），不剥；否则剥（多数 OpenAI 兼容端点 base 到域名根）。"""
    key = str(provider or "zhipu").lower()
    p = API_PROVIDERS.get(key)
    b = str(base_url or "").strip().rstrip("/")
    # 先只剥尾部的具体资源段（models / chat-completions），保留其前的版本段，
    # 交给后面的版本段判定——否则 commandcode 的 /provider/v1 会被连带剥掉。
    for _suf in ("/models", "/chat/completions", "/completions"):
        if b.endswith(_suf):
            b = b[:-len(_suf)].rstrip("/")
            break
    # Anthropic 形状（WP-27a）：完整 /v1/messages 地址贴进来也当作「贴了
    # 完整接口地址」纠偏（与上面 /chat/completions 同一个做法）；别的供应
    # 商不认这个后缀，纠偏规则不动。剥完若落到裸 /v1，交给下面的版本段
    # 判定统一处理（anthropic 的规范 base 不含版本段，会剥掉）。
    if p and p.get("shape") == "anthropic" and b.endswith("/messages"):
        b = b[:-len("/messages")].rstrip("/")
    # 裸 /v1 只在「内置供应商且其规范 base 不含版本段」时才剥——内置 path
    # 通常已含 /v1（如 kimi 的 /v1/chat/completions）。custom 一律保留用户的
    # /v1：OpenAI SDK 惯例 base_url 就带 /v1，剥掉会 404。
    if p and b.endswith("/v1"):
        base_has_ver = "/v1" in (p.get("base") or "")
        if not base_has_ver:
            b = b[:-len("/v1")].rstrip("/")
    if p:
        # 用户自定义 base 覆盖内置（例如 opencode/commandcode 走自建反代）
        return (b or p["base"]), p["path"]
    if b:
        return b, "/chat/completions"
    return API_PROVIDERS["zhipu"]["base"], API_PROVIDERS["zhipu"]["path"]


def provider_shape(provider):
    """供应商 → 接口形状（WP-27a）：API_PROVIDERS 条目里登记了 shape 就
    返回它，否则 "openai"（现有 9 家与 custom 都是 OpenAI 兼容；当前登记
    了 anthropic 形状的只有 anthropic 一家，qq_anthropic.is_anthropic 与
    本函数 == "anthropic" 等价）。归一口径 strip + lower 与 load_api_keys
    / env_key 一致。"""
    p = API_PROVIDERS.get(str(provider or "").strip().lower())
    return str(p.get("shape") or "openai") if p else "openai"


def provider_needs_session(provider):
    """该供应商是否需要 x-opencode-session 头（opencode 系要求稳定会话 ID）。"""
    p = API_PROVIDERS.get(str(provider or "").lower()) or {}
    return bool(p.get("session_header"))


def zcode_installed():
    """检测本机是否安装 ZCode（多标记任一命中即认为已安装）。"""
    try:
        markers = [
            os.path.join(os.path.expanduser("~"), ".zcode"),
            r"D:\Program Files\ZCode\resources",
            r"C:\Program Files\ZCode\resources",
        ]
        return any(os.path.isdir(m) for m in markers)
    except OSError:
        return False


def detect_qqnt_dir():
    """从注册表探测 QQNT 安装目录（NapCat launcher 同款逻辑）。"""
    for root in ("SOFTWARE\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\QQ",
                 "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\QQ"):
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root)
            try:
                uninstall, _ = winreg.QueryValueEx(key, "UninstallString")
            finally:
                winreg.CloseKey(key)
        except OSError:
            continue
        qq_dir = os.path.dirname(os.path.abspath(uninstall.strip('"')))
        if os.path.isfile(os.path.join(qq_dir, "QQ.exe")):
            return qq_dir
    return ""


_LEGACY_UPDATE_REPO = "Pigeon2333/zcode-qq-bot-release"  # 已归档的旧发布仓库


def logs_dir():
    """日志目录（app_config.logs_dir 覆盖；默认 DATA_DIR/logs）。
    返回 str；调用方按需 mkdir。改动后需重启各组件生效（重定向句柄在启动时打开）。"""
    try:
        p = str(load_app_config().get("logs_dir") or "").strip()
    except Exception:
        p = ""
    return p or os.path.join(DATA_DIR, "logs")


def load_app_config():
    """读 app_config.json；不存在或格式异常时返回默认值（不回写，写由显式保存触发）。"""
    cfg = dict(DEFAULT_CONFIG)
    try:
        data = json.loads(APP_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if isinstance(data, dict):
        for k in DEFAULT_CONFIG:
            if k in data:
                cfg[k] = data[k]
    # 一次性迁移：旧发布仓库已归档，指向它的更新源改回主仓库
    # （用户手动改成其它 fork/镜像的不受影响）
    if cfg.get("update_repo") == _LEGACY_UPDATE_REPO:
        cfg["update_repo"] = DEFAULT_UPDATE_REPO
    return cfg


def save_app_config(cfg):
    """写 app_config.json（仅数据目录内；pathlib 常量路径）。

    Windows 下 os.replace 需要目标文件没有其他进程持有句柄——agent/daemon
    高频读取本文件时原子替换会偶发 WinError 5。策略：
    ① 最多重试 6 次 os.replace（每次间隔递增）；② 仍失败则退化为就地写入。
    """
    merged = load_app_config()
    for k in DEFAULT_CONFIG:
        if k in cfg:
            merged[k] = cfg[k]
    text = json.dumps(merged, ensure_ascii=False, indent=2)
    tmp = DATA_ROOT / "app_config.json.tmp"
    tmp.write_text(text, encoding="utf-8")
    last = None
    for attempt in range(6):
        try:
            os.replace(str(tmp), str(APP_CONFIG_PATH))
            return merged
        except PermissionError as e:
            last = e
            time.sleep(0.08 * (attempt + 1))
    # 兜底：就地覆盖（放弃原子性，保证保存成功）；失败才向上抛
    try:
        APP_CONFIG_PATH.write_text(text, encoding="utf-8")
        os.remove(str(tmp)) if tmp.exists() else None
        return merged
    except OSError:
        raise last if last else OSError("保存 app_config 失败")


def restore_app_config_text(snap_text):
    """从备份恢复 app_config.json 前的按键合并（WP-33）。回 (要写盘的文本, 保留本机的键列表)。

    备份里的内容不是 JSON 对象（损坏 / 是数组 / 是字符串）→ (原文, [])，照从前逐字节
    恢复。HOST_SETTINGS 里的键保留本机现值（此刻 load_app_config 读到的；备份里缺的
    也保留），其余键（含 DEFAULT_CONFIG 没登记的）取备份里的值。没有任何键需要保留
    （同机恢复的常态）→ (原文, [])，不重新排版。返回的键列表只列「备份里的值与本机
    现值不同、或备份里没有」的那些——值相同的不列，同机恢复时界面就不多弹一句。"""
    try:
        snap = json.loads(snap_text)
    except (TypeError, ValueError):
        return snap_text, []
    if not isinstance(snap, dict):
        return snap_text, []
    cur = load_app_config()
    kept = []
    for k in HOST_SETTINGS:
        local = cur.get(k, DEFAULT_CONFIG.get(k))
        if k not in snap or snap[k] != local:
            kept.append(k)
    if not kept:
        return snap_text, []
    merged = dict(snap)
    for k in kept:
        merged[k] = cur.get(k, DEFAULT_CONFIG.get(k))
    text = json.dumps(merged, ensure_ascii=False, indent=2)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        # 值里有不成对的代理转义（\ud800 这类；本程序自己写的配置里不会有，只有外部来源 /
        # 手工构造的备份里才可能有）：ensure_ascii=False 的文本编不成 UTF-8，照这个写盘会
        # 抛编码错误、把整个恢复打断。改用全转义排版——合法 JSON、值不变，只是非 ASCII
        # 字符写成 \uXXXX
        text = json.dumps(merged, ensure_ascii=True, indent=2)
    return text, kept


def qqnt_dir_resolved(cfg=None):
    """返回机器人实际使用的 QQNT 目录：
    napcat_mode=runtime（独立运行时）且运行时就绪 → 数据目录 napcat-runtime/；
    否则配置 qqnt_dir 优先，注册表探测兜底。"""
    cfg = cfg or load_app_config()
    if str(cfg.get("napcat_mode") or "") == "runtime":
        rt = os.path.join(DATA_DIR, "napcat-runtime")
        if os.path.isfile(os.path.join(rt, "QQ.exe")):
            return rt
        # 运行时未就绪时回落到常规目录（启动预检会引导安装）
    d = str(cfg.get("qqnt_dir") or "").strip()
    if d and os.path.isfile(os.path.join(d, "QQ.exe")):
        return d
    return detect_qqnt_dir()


def qq_current_version(qqnt=None):
    """QQ 当前实际运行版本：versions 布局读 config.json 的 curVersion；
    老式根目录布局返回 "legacy"。探测失败返回 ""。"""
    qqnt = qqnt or qqnt_dir_resolved()
    if not qqnt:
        return ""
    vcfg = os.path.join(qqnt, "versions", "config.json")
    try:
        with open(vcfg, "r", encoding="utf-8") as f:
            cur = str(json.loads(f.read()).get("curVersion") or "")
        return cur or "legacy"
    except (OSError, ValueError):
        # 无 versions 目录 = 老式根目录布局（QQ 程序直接在根目录）
        return "legacy" if os.path.isfile(os.path.join(qqnt, "QQNT.dll")) or \
            os.path.isdir(os.path.join(qqnt, "resources")) else ""


# ---------------- 高峰降耗（econ）：daemon 与 agent 共用的生效判定 ----------------

def _hhmm_to_min(s, default):
    try:
        h, m = str(s).strip().split(":")
        v = int(h) * 60 + int(m)
        return v if 0 <= v < 24 * 60 else default
    except (ValueError, AttributeError):
        return default


def econ_active(cfg):
    """高峰降耗此刻是否生效（reply_config 的 econ_* 字段）。
    econ_enabled 总开关关闭 → 不生效；econ_manual=true 立即开启（不限时）；
    否则按时间表：econ_days 命中当天（0=周一…6=周日，空=每天）+ start<=now<end（支持跨午夜）。
    兼容旧字段：econ_mode_override="on" / econ_workdays_only。异常一律 False。"""
    try:
        if not cfg.get("econ_enabled"):
            return False
        if cfg.get("econ_manual"):
            return True
        if str(cfg.get("econ_mode_override") or "") == "on":  # 旧三态兼容
            return True
        lt = time.localtime()
        days = cfg.get("econ_days")
        if isinstance(days, list) and days:
            try:
                allowed = [int(d) for d in days]
            except (TypeError, ValueError):
                allowed = []
            if allowed and lt.tm_wday not in allowed:
                return False
        elif days is None and cfg.get("econ_workdays_only", True) and lt.tm_wday >= 5:
            return False  # 旧仅工作日开关兼容
        cur = lt.tm_hour * 60 + lt.tm_min
        s = _hhmm_to_min(cfg.get("econ_start", "14:00"), 14 * 60)
        e = _hhmm_to_min(cfg.get("econ_end", "18:00"), 18 * 60)
        if s <= e:
            return s <= cur < e
        return cur >= s or cur < e  # 跨午夜时段（如 22:00-06:00）
    except Exception:
        return False


# 高峰降耗按路由（reply_config.econ_routes，PP-2）：降耗生效时要「关思考 /
# 剔链首」的路由名单；缺键/坏值＝全部（与从前逐字节一致）。值域＝四条模型
# 路由＋识图（识图候选的剔链首归 caption 这一条）；写侧校验与本判定共用此表。
ECON_ROUTES = ("reply", "gate", "judge", "memo", "caption")


def econ_route_allowed(cfg, route):
    """econ_routes 白名单判定（与 econ_active 同一配置对象）：
    缺键/坏值＝全部放行；给了列表＝只有名单内的路由生效。
    异常放行（与「全部」同义，不给坏配置把降耗整个打断）。"""
    try:
        routes = (cfg or {}).get("econ_routes")
        if not isinstance(routes, list):
            return True
        return str(route or "") in routes
    except Exception:
        return True


def tz_now_info():
    """按配置时区返回结构化当前时间（agent 注入 system prompt 用）。
    时区名无效时回退系统本地时间。
    时段划分按中文习惯（2026-11-20 修复：凌晨 0 点曾落进「上午」分支——
    主动消息在 00:44 说「大家中午好」的根因）：
    凌晨 0-5 / 早上 6-8 / 上午 9-11 / 中午 12-13 / 下午 14-17 / 晚上 18-23。"""
    import zoneinfo
    tz_name = str(load_app_config().get("timezone") or "Asia/Shanghai").strip()
    try:
        tz = zoneinfo.ZoneInfo(tz_name)
    except (ValueError, KeyError, OSError):
        tz = None
    import datetime
    now = datetime.datetime.now(tz) if tz else datetime.datetime.now()
    wd = ["一", "二", "三", "四", "五", "六", "日"][now.weekday()]
    h = now.hour
    if h < 6:
        ampm = "凌晨"
    elif h < 9:
        ampm = "早上"
    elif h < 12:
        ampm = "上午"
    elif h < 14:
        ampm = "中午"
    elif h < 18:
        ampm = "下午"
    else:
        ampm = "晚上"
    h12 = h if 1 <= h <= 12 else (h - 12 if h > 12 else 12)
    return {
        "iso": now.strftime("%Y-%m-%d"),
        "weekday": "周%s" % wd,
        "clock24": now.strftime("%H:%M"),
        "clock12": "%s%d:%02d" % (ampm, h12, now.minute),
        "hour": h,
        "period": ampm,
        "tz": tz_name,
    }


def gen_auth_code():
    """生成 6 位数字动态授权码（设备操控用）。"""
    import secrets
    return str(secrets.randbelow(900000) + 100000)


# ---------------------------------------------------------------------------
# 服务健康探测（WP-24）：三个服务各自的 do_GET 最先接走的两条免令牌路由
#
# 为什么免令牌：看门狗 / 启动预检要在不持有令牌的情况下判断「这个端口上是不是
# 我们自己的组件」，而这两条只回最少信息——/health/live 只有进程在不在、是哪个
# 服务、进程号；不回任何配置、令牌、数据目录路径或账号信息。
# 「是我们自己」由被探测方自证（/health/identity）：探测方出题（32 位小写十六
# 进制 nonce，一次一换），被探测方用控制令牌对 "<kind>:<nonce>:<pid>:<数据目录>"
# 算 HMAC-SHA256 回答。令牌始终不离开本进程，不发给端口上的未知程序；不知道
# 令牌就伪造不出 proof，nonce 换一次旧应答即作废（防重放）。
# 两道闸（local_request_only）：Host 必须是回环地址——防 DNS 重绑定（攻击域名
# 解到 127.0.0.1 时浏览器发出的请求会带上它自己的 Host）；带 Origin 头的请求
# 一律拒绝——浏览器页面发起的跨站探测到不了这里。其余路由的鉴权不受影响。
# ---------------------------------------------------------------------------

SERVICE_HEALTH_PATHS = ("/health/live", "/health/identity")


def local_request_only(headers) -> bool:
    """健康探测只许本机直连：Host 是回环地址（可带端口）且不带 Origin 头。"""
    import re
    host = str(headers.get("Host") or "").strip()
    # 与 qq_bot_agent._ADMIN_HOST_RE 同款白名单；fullmatch 防后缀拼接
    if not re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?", host):
        return False
    # 看的是「有没有这个头」而不是它的值：空值的 Origin 也算带（Headers 的成员判断不分大小写）
    return "Origin" not in headers


def service_proof(token, kind, nonce, pid) -> str:
    """组件身份证明：HMAC-SHA256 的十六进制摘要。密钥＝令牌的 utf-8 字节；
    被签名正文＝"<kind>:<nonce>:<pid>:<数据目录>"。令牌不进应答、不进日志。"""
    import hmac
    directory = os.path.normcase(os.path.realpath(DATA_DIR))
    payload = "%s:%s:%s:%s" % (kind, nonce, pid, directory)
    return hmac.new(token.encode("utf-8"), payload.encode("utf-8"),
                    "sha256").hexdigest()


def health_response(kind, path, headers, token):
    """/health/live 与 /health/identity 的统一应答；返回 (状态码, 应答字典)。
    path 不是这两条路由之一时返回 None（调用方照旧往下走自己的路由与鉴权）。
    成功应答只含允许的键（live 三个、identity 四个），不含令牌、数据目录
    路径或账号信息。"""
    import re
    import urllib.parse
    u = urllib.parse.urlsplit(str(path or ""))
    if u.path not in SERVICE_HEALTH_PATHS:
        return None
    if not local_request_only(headers):
        return (403, {"ok": False, "error": "forbidden"})
    pid = os.getpid()
    if u.path == "/health/live":
        return (200, {"ok": True, "service": kind, "pid": pid})
    # 令牌与各服务鉴权同源同处理（去首尾空白）；为空时如实说不可用，不伪造 proof
    tok = str(token or "").strip()
    if not tok:
        return (503, {"ok": False, "error": "token unavailable"})
    q = urllib.parse.parse_qs(u.query)
    nonce = str((q.get("nonce") or [""])[0])
    if not re.fullmatch(r"[0-9a-f]{32}", nonce):
        return (400, {"ok": False, "error": "bad nonce"})
    return (200, {"ok": True, "service": kind, "pid": pid,
                  "proof": service_proof(tok, kind, nonce, pid)})
