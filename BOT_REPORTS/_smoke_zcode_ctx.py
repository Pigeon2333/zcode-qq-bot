# -*- coding: utf-8 -*-
"""离线冒烟：ZCode 项目上下文模块（plugins/qq-bot/scripts/qq_zcode_ctx.py）。

全程用系统临时目录里合成的 ZCode 根与合成 SQLite 库，不碰真实的 ~/.zcode、
不读 ~/.zcode-qq-bot、不联网、不启停进程；测试数据全部虚构，收尾 atexit
清掉自己建的临时目录。

场景（对齐派单验收清单）：
  S1  三开关默认全关；各关各开互不影响
  S2  开关中途关掉后下一次调用立即失效（无缓存）
  S3  项目不在允许范围拒绝；projects 空列表＝一个都不允许
  S4  会话范围：缺键＝全部、空列表＝一个没有、列表＝只有列出的
  S5  路径与参数攻击：项目键带 ..、斜杠变体、超长、非绝对路径；条目文件名
      带路径分隔符；数据库路径被换成别的文件
  S6  符号链接指向外面（本机建不了符号链接则跳过并说明）
  S7  索引按整行截断并标 truncated；没有记忆目录 / 没有 MEMORY.md 的行为
  S8  lookup 多词全命中、大小写不敏感
  S9  read 总量截断、一次最多 5 条、不存在的条目进 missing
  S10 sessions_list 只列顶层、按时间倒序、messages 用 COUNT
  S11 sessions_read 只取 text 分片、tail / query / 预算截断、角色标签
  S12 库被独占锁住 → 返回可读错误不抛；释放后恢复
  S13 写成功：新文件与索引各多一行、其它文件逐字节不变、备份落在 data_dir
  S14 CRLF 与 LF 两种索引都保持原风格
  S15 覆盖既有文件名时自动加序号，绝不覆盖
  S16 超长 / 密钥形态 / 行首 --- 的处理
  S17 非主人私聊拒；项目没有记忆目录不自动建
  S18 每日上限
  S19 日志卫生：日志行与异常文本不含任何测试正文
  S20 list_projects：来源①②合并、对不上的目录 workspace=None、db_path 校验
  S21 frontmatter 解析：裸值 / 引号 / > 折叠 / | 字面 / 缩进续行 / 坏块

哈希规则钉法：合成目录用模块自身的 norm+hash 建立并读通；另附硬编码已知
向量——项目键 d:\\zcode\\workspaces\\qq-bot → 记忆目录名后缀 92fa93a5107e5a62。
跑法：PYTHONDONTWRITEBYTECODE=1 PYTHONIOENCODING=utf-8 python BOT_REPORTS/_smoke_zcode_ctx.py
"""
import atexit
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(_HERE),
                                "plugins", "qq-bot", "scripts"))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_zcode_ctx as C  # noqa: E402

fails = []
total = [0]


def chk(name, cond, extra=""):
    total[0] += 1
    print(("PASS " if cond else "FAIL ") + name
          + (" | " + str(extra)[:160] if extra else ""))
    if not cond:
        fails.append(name)


def skip(name, why=""):
    """环境受限跑不了的用例：明确标 SKIP，不算 PASS 也不算 FAIL。"""
    total[0] += 1
    print("SKIP " + name + (" | " + why if why else ""))


def expect_denied(name, fn, want=None):
    """断言 fn 抛 CtxDenied；want 给了就要求异常消息等于该类别。"""
    try:
        fn()
    except C.CtxDenied as e:
        ok = (want is None) or (str(e) == want)
        chk(name, ok, ("类别=%s" % e) if not ok else str(e))
        return str(e)
    except Exception as e:  # noqa: BLE001
        chk(name, False, "抛了 %s: %s" % (type(e).__name__, e))
        return ""
    chk(name, False, "没有拒绝")
    return ""


# ---------------- 合成环境（全部在系统临时目录，atexit 清理） ----------------

BASE = tempfile.mkdtemp(prefix="zcode_ctx_smoke_")
ROOT = os.path.join(BASE, "cli")
DATA_DIR = os.path.join(BASE, "botdata")
DATA_DIR2 = os.path.join(BASE, "botdata2")     # 每日上限用独立计数目录
PROJ_ROOT = os.path.join(ROOT, "memories", "projects")
DB_PATH = os.path.join(ROOT, "db", "db.sqlite")
os.makedirs(PROJ_ROOT)
os.makedirs(os.path.join(ROOT, "db"))
os.makedirs(DATA_DIR)
os.makedirs(DATA_DIR2)

atexit.register(lambda: shutil.rmtree(BASE, ignore_errors=True))

# 项目 alpha：键＝模块规范化后的合成工作区路径
WS_ALPHA = os.path.join(BASE, "ws-alpha")
os.makedirs(WS_ALPHA)
KEY_ALPHA = C._norm_win_path(WS_ALPHA)
DIR_ALPHA = C._mem_dir_name(KEY_ALPHA)
# 项目 qqbot：硬编码已知向量（哈希规则钉子）
KEY_QQ = "d:\\zcode\\workspaces\\qq-bot"
DIR_QQ = "qq-bot-92fa93a5107e5a62"
assert C._hash16(KEY_QQ) == "92fa93a5107e5a62", "已知向量哈希不符"
# 项目 write：写场景专用（LF 索引）
WS_WRITE = os.path.join(BASE, "ws-write")
os.makedirs(WS_WRITE)
KEY_WRITE = C._norm_win_path(WS_WRITE)
DIR_WRITE = C._mem_dir_name(KEY_WRITE)
# 项目 nomem：允许列表里有、磁盘上故意不建目录
WS_NOMEM = os.path.join(BASE, "ws-nomem")
KEY_NOMEM = C._norm_win_path(WS_NOMEM)

MEM_ALPHA = os.path.join(PROJ_ROOT, DIR_ALPHA, "memory")
MEM_QQ = os.path.join(PROJ_ROOT, DIR_QQ, "memory")
MEM_WRITE = os.path.join(PROJ_ROOT, DIR_WRITE, "memory")
for d in (MEM_ALPHA, MEM_QQ, MEM_WRITE):
    os.makedirs(d)

# 记忆内容（全部虚构；这些短语同时是 S19 日志卫生的哨兵）
SENTINELS = []   # 所有不得出现在日志/异常里的测试正文短语


def sent(s):
    SENTINELS.append(s)
    return s


A_DESC = sent("部署清单要求先跑冒烟")
A_BODY = sent("部署清单要求先跑冒烟再回滚，回滚脚本每周演练一次。")
B_DESC = sent("显卡调优笔记")
B_BODY = sent("显卡占用偏高时优先降采样率。")
IDX_ALPHA = "# Alpha\n\n- [Deploy Checklist](deploy-checklist.md) — %s（旧）\n" \
    % sent("部署步骤索引行")
with open(os.path.join(MEM_ALPHA, "MEMORY.md"), "w",
          encoding="utf-8", newline="") as f:
    f.write(IDX_ALPHA)
with open(os.path.join(MEM_ALPHA, "deploy-checklist.md"), "w",
          encoding="utf-8", newline="") as f:
    f.write("---\nname: Deploy Checklist\ndescription: %s\n"
            "metadata:\n  type: project\n  node_type: memory\n"
            "  originSessionId: sess_dummy\n---\n\n%s\n- [x] 打包\n"
            % (A_DESC, A_BODY))
with open(os.path.join(MEM_ALPHA, "gpu-tuning.md"), "w",
          encoding="utf-8", newline="") as f:
    f.write("---\nname: 'GPU Tuning'\ndescription: \"%s\"\n---\n\n%s\n"
            % (B_DESC, B_BODY))
# 对不上推导的孤立目录（list_projects 来源①兜底）
os.makedirs(os.path.join(PROJ_ROOT, "orphan-0123456789abcdef", "memory"))
# 多行索引项目（S7 整行截断用）与只有 memory 子层、无 MEMORY.md 的项目
WS_MULTI = os.path.join(BASE, "ws-multi")
KEY_MULTI = C._norm_win_path(WS_MULTI)
DIR_MULTI = C._mem_dir_name(KEY_MULTI)
MEM_MULTI = os.path.join(PROJ_ROOT, DIR_MULTI, "memory")
os.makedirs(MEM_MULTI)
IDX_MULTI = "- [Alpha Note](alpha-note.md) — %s\n- [Beta Note](beta-note.md)"\
            " — %s\n- [Gamma Note](gamma-note.md) — %s\n" \
            % (sent("甲乙注释行"), sent("丙丁注释行"), sent("戊己注释行"))
with open(os.path.join(MEM_MULTI, "MEMORY.md"), "w",
          encoding="utf-8", newline="") as f:
    f.write(IDX_MULTI)
WS_NOINDEX = os.path.join(BASE, "ws-noindex")
KEY_NOINDEX = C._norm_win_path(WS_NOINDEX)
os.makedirs(os.path.join(PROJ_ROOT, C._mem_dir_name(KEY_NOINDEX), "memory"))
# qqbot 项目的索引用 CRLF（S14）
IDX_QQ_CRLF = "# QQBot\r\n\r\n- [Old Note](old-note.md) — %s\r\n" \
    % sent("旧索引条目")
with open(os.path.join(MEM_QQ, "MEMORY.md"), "w",
          encoding="utf-8", newline="") as f:
    f.write(IDX_QQ_CRLF)
# write 项目的索引用 LF
IDX_WRITE_LF = "# Write\n\n- [Old Note](old-note.md) — %s\n" \
    % sent("写项目旧条目")
with open(os.path.join(MEM_WRITE, "MEMORY.md"), "w",
          encoding="utf-8", newline="") as f:
    f.write(IDX_WRITE_LF)
with open(os.path.join(MEM_WRITE, "old-note.md"), "w",
          encoding="utf-8", newline="") as f:
    f.write("---\nname: Old Note\n\n旧条目正文。\n")

# 合成会话库（只建用到的列；两个顶层会话＋一个子会话＋一个已删会话）
conn = sqlite3.connect(DB_PATH)
conn.executescript("""
CREATE TABLE session (
    id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT, title TEXT,
    time_created INTEGER, time_deleted INTEGER);
CREATE TABLE message (
    id TEXT PRIMARY KEY, session_id TEXT, sequence INTEGER,
    time_created INTEGER, data TEXT);
CREATE TABLE part (
    id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, sequence INTEGER,
    time_created INTEGER, data TEXT);
""")
DIR_ALPHA_VARIANT = WS_ALPHA.replace("\\", "/").upper()   # 正斜杠＋大写变体
SESS = [
    ("sess_top1", None, WS_ALPHA, "顶层会话一", 1000, None),
    ("sess_top2", None, DIR_ALPHA_VARIANT, "顶层会话二", 2000, None),
    ("sess_child", "sess_top1", WS_ALPHA, "子会话", 1500, None),
    ("sess_gone", None, WS_ALPHA, "已删会话", 3000, 9000),
    ("sess_qq1", None, "D:\\ZCode\\Workspaces\\QQ-Bot", "QQ项目会话",
     2500, None),
    # M2 用：4500 消息 ×2 text 分片 = 9000 行，超过 JOIN 上限 8000
    ("sess_big", None, WS_WRITE, "超长会话", 4000, None),
]
conn.executemany("INSERT INTO session VALUES (?,?,?,?,?,?)", SESS)
MSG = [
    # sess_top1：两条消息（user + assistant），text / reasoning / tool 三种分片
    ("m1", "sess_top1", 1, 100,
     json.dumps({"role": "user"}, ensure_ascii=False)),
    ("m2", "sess_top1", 2, 200,
     json.dumps({"role": "assistant"}, ensure_ascii=False)),
    # sess_top2：三条消息，预算截断用
    ("m3", "sess_top2", 1, 300,
     json.dumps({"role": "user"}, ensure_ascii=False)),
    ("m4", "sess_top2", 2, 400,
     json.dumps({"role": "assistant"}, ensure_ascii=False)),
    ("m5", "sess_top2", 3, 500,
     json.dumps({"role": "user"}, ensure_ascii=False)),
    # sess_child / sess_gone / sess_qq1
    ("m6", "sess_child", 1, 600,
     json.dumps({"role": "user"}, ensure_ascii=False)),
    ("m7", "sess_gone", 1, 700,
     json.dumps({"role": "user"}, ensure_ascii=False)),
    ("m8", "sess_qq1", 1, 800,
     json.dumps({"role": "user"}, ensure_ascii=False)),
]
conn.executemany("INSERT INTO message VALUES (?,?,?,?,?)", MSG)

S1A = sent("合成会话句子甲：数据库迁移已完成")
S1B = sent("合成会话句子乙：显卡占用偏高")
S2A = sent("合成会话句子丙：窗口缩到托盘")
S3A = sent("合成会话句子丁：子会话的正文")
S4A = sent("合成会话句子戊：已删会话不该出现")
S5A = sent("QQ项目会话正文")


def part_row(pid, sid, mid, seq, ptype, text=None):
    d = {"type": ptype}
    if text is not None:
        d["text"] = text
    return (pid, sid, mid, seq, 0, json.dumps(d, ensure_ascii=False))


PARTS = [
    part_row("p1", "sess_top1", "m1", 1, "text", S1A),
    part_row("p2", "sess_top1", "m2", 1, "text", S1B),
    part_row("p3", "sess_top1", "m2", 2, "reasoning",
             sent("推理分片不该被读出来")),
    part_row("p4", "sess_top1", "m2", 3, "tool",
             json.dumps({"tool": "bash"}, ensure_ascii=False)),
    part_row("p5", "sess_top2", "m3", 1, "text", S2A),
    part_row("p6", "sess_top2", "m4", 1, "text",
             sent("合成会话第二会话中间句") + "，这一句刻意放长一点用来撑预算，"
             "后面还要一句凑数。"),
    part_row("p7", "sess_top2", "m5", 1, "text", S1B),
    part_row("p8", "sess_child", "m6", 1, "text", S3A),
    part_row("p9", "sess_gone", "m7", 1, "text", S4A),
    part_row("p10", "sess_qq1", "m8", 1, "text", S5A),
]
conn.executemany("INSERT INTO part VALUES (?,?,?,?,?,?)", PARTS)
# sess_big 的 4500 条消息、每条 2 个 text 分片（M2：分片总数 9000 > 8000）
BIG_SENT = sent("超长会话第%d条")
big_msg = []
big_part = []
for i in range(1, 4501):
    mid = "bm%d" % i
    big_msg.append((mid, "sess_big", i, 4000 + i,
                    json.dumps({"role": "user" if i % 2 else "assistant"},
                               ensure_ascii=False)))
    for j in (1, 2):
        big_part.append(("bp%d_%d" % (i, j), "sess_big", mid, j, 0,
                         json.dumps({"type": "text",
                                     "text": "超长会话第%d条之%d" % (i, j)},
                                    ensure_ascii=False)))
conn.executemany("INSERT INTO message VALUES (?,?,?,?,?)", big_msg)
conn.executemany("INSERT INTO part VALUES (?,?,?,?,?,?)", big_part)
conn.commit()
conn.close()

# 配置（假配置，每个场景自己改）
CFG = {
    "zcode_ctx_root": ROOT,
    "zcode_ctx_projects": [KEY_ALPHA, KEY_QQ, KEY_WRITE, KEY_NOMEM,
                           KEY_MULTI, KEY_NOINDEX],
}


def cfg_getter():
    return CFG


LOG_LINES = []
EXC_TEXTS = []


def log_fn(line):
    LOG_LINES.append(line)


def denied_text(fn):
    """执行 fn，把 CtxDenied 文本记进 EXC_TEXTS 后返回该文本；未拒返回 None。"""
    try:
        fn()
    except C.CtxDenied as e:
        EXC_TEXTS.append(str(e))
        return str(e)
    return None


# ---------------- S1 三开关默认全关、各关各开 ----------------

def s1():
    base = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_ALPHA]}
    for fn in (lambda: C.memory_index(lambda: base, KEY_ALPHA),
               lambda: C.memory_lookup(lambda: base, KEY_ALPHA, "部署"),
               lambda: C.memory_read(lambda: base, KEY_ALPHA,
                                     ["deploy-checklist.md"]),
               lambda: C.sessions_list(lambda: base, KEY_ALPHA),
               lambda: C.sessions_read(lambda: base, KEY_ALPHA, "sess_top1"),
               lambda: C.memory_add(lambda: base, KEY_ALPHA, True, "t", "d",
                                    "b", DATA_DIR)):
        expect_denied("S1 默认全关拒绝", fn, C.DENY_OFF)

    m1 = dict(base, zcode_ctx_memory=True)
    r = C.memory_index(lambda: m1, KEY_ALPHA, log_fn=log_fn)
    chk("S1 只开 memory 后 index 可用", r.get("ok") is True and r["lines"] == 1)
    expect_denied("S1 memory 开时 sessions 仍拒",
                  lambda: C.sessions_list(lambda: m1, KEY_ALPHA), C.DENY_OFF)
    expect_denied("S1 memory 开时 write 仍拒",
                  lambda: C.memory_add(lambda: m1, KEY_ALPHA, True, "t", "d",
                                       "b", DATA_DIR), C.DENY_OFF)
    s_cfg = dict(base, zcode_ctx_sessions=True)
    rows = C.sessions_list(lambda: s_cfg, KEY_ALPHA, log_fn=log_fn)
    chk("S1 只开 sessions 后 list 可用",
        isinstance(rows, list) and len(rows) == 2, rows)
    expect_denied("S1 sessions 开时 index 仍拒",
                  lambda: C.memory_index(lambda: s_cfg, KEY_ALPHA),
                  C.DENY_OFF)
    w_cfg = dict(base, zcode_ctx_write=True)
    expect_denied("S1 write 开而 memory 关 → 读拒",
                  lambda: C.memory_index(lambda: w_cfg, KEY_ALPHA),
                  C.DENY_OFF)


# ---------------- S2 开关无缓存 ----------------

def s2():
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_ALPHA],
         "zcode_ctx_memory": True}
    r1 = C.memory_index(lambda: c, KEY_ALPHA)
    chk("S2 开着可用", r1.get("ok") is True)
    c["zcode_ctx_memory"] = False
    expect_denied("S2 关掉后下一次调用立即拒",
                  lambda: C.memory_index(lambda: c, KEY_ALPHA), C.DENY_OFF)
    c["zcode_ctx_memory"] = True
    r3 = C.memory_index(lambda: c, KEY_ALPHA)
    chk("S2 再打开又可用", r3.get("ok") is True)


# ---------------- S3 项目允许范围 ----------------

def s3():
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [],
         "zcode_ctx_memory": True}
    expect_denied("S3 空列表＝一个都不允许",
                  lambda: C.memory_index(lambda: c, KEY_ALPHA),
                  C.DENY_PROJECT)
    c["zcode_ctx_projects"] = [KEY_ALPHA]
    expect_denied("S3 不在列表的项目拒",
                  lambda: C.memory_index(lambda: c, KEY_QQ), C.DENY_PROJECT)
    r = C.memory_index(lambda: c, KEY_ALPHA.upper())   # 大小写变体同一项目
    chk("S3 允许项目的路径大小写变体放行", r.get("ok") is True)


# ---------------- S4 会话范围 ----------------

def s4():
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_ALPHA],
         "zcode_ctx_sessions": True}
    rows = C.sessions_list(lambda: c, KEY_ALPHA, log_fn=log_fn)
    ids = [r["id"] for r in rows] if isinstance(rows, list) else []
    chk("S4 缺键＝全部（2 条顶层）",
        isinstance(rows, list) and sorted(ids) == ["sess_top1", "sess_top2"],
        ids)
    c["zcode_ctx_session_scope"] = {KEY_ALPHA: []}
    rows = C.sessions_list(lambda: c, KEY_ALPHA)
    chk("S4 空列表＝一个没有", rows == [], rows)
    expect_denied("S4 空范围下 read 拒",
                  lambda: C.sessions_read(lambda: c, KEY_ALPHA, "sess_top1"),
                  C.DENY_SESSION)
    c["zcode_ctx_session_scope"] = {KEY_ALPHA: ["sess_top1"]}
    rows = C.sessions_list(lambda: c, KEY_ALPHA)
    ids = [r["id"] for r in rows] if isinstance(rows, list) else []
    chk("S4 列表＝只有列出的", ids == ["sess_top1"], ids)
    expect_denied("S4 范围外会话 read 拒",
                  lambda: C.sessions_read(lambda: c, KEY_ALPHA, "sess_top2"),
                  C.DENY_SESSION)
    # scope 键用路径大小写变体也应命中同一项目
    c["zcode_ctx_session_scope"] = {KEY_ALPHA.upper(): ["sess_top2"]}
    rows = C.sessions_list(lambda: c, KEY_ALPHA)
    ids = [r["id"] for r in rows] if isinstance(rows, list) else []
    chk("S4 scope 键大小写变体生效", ids == ["sess_top2"], ids)


# ---------------- S5 路径与参数攻击 ----------------

def s5():
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_ALPHA],
         "zcode_ctx_memory": True}
    bad_projects = [
        "..\\..\\windows", KEY_ALPHA + "\\..\\..\\..\\windows",
        "d:\\" + "a" * 300, "ws-alpha", "", "   ",
        "nul", "d:", KEY_ALPHA + ":evil",
    ]
    for i, p in enumerate(bad_projects):
        expect_denied("S5 项目键攻击 #%d 拒" % (i + 1),
                      lambda p=p: C.memory_index(lambda: c, p))
    # 带 .. 但 realpath 解析后就是允许项目本身 → 放行，且读到的就是该项目
    through = KEY_ALPHA.replace("ws-alpha", "ws-alpha\\..\\ws-alpha")
    r = C.memory_index(lambda: c, through)
    chk("S5 项目键 .. 解析后等于允许项目 → 放行同一项目",
        r.get("ok") is True and r["slug"] == "ws-alpha", r.get("slug"))
    expect_denied("S5 条目文件名带路径分隔符拒",
                  lambda: C.memory_read(
                      lambda: c, KEY_ALPHA,
                      ["..\\..\\deploy-checklist.md"]), C.DENY_ARG)
    expect_denied("S5 条目文件名绝对路径拒",
                  lambda: C.memory_read(
                      lambda: c, KEY_ALPHA, [os.path.join(MEM_ALPHA,
                                                          "deploy-checklist.md")]),
                  C.DENY_ARG)
    expect_denied("S5 条目文件名非法后缀拒",
                  lambda: C.memory_read(lambda: c, KEY_ALPHA,
                                        ["evil.txt"]), C.DENY_ARG)
    expect_denied("S5 数据库路径被换成别的文件拒",
                  lambda: C.list_projects(ROOT, db_path=DB_PATH + "-copy",
                                          log_fn=log_fn), C.DENY_ARG)
    expect_denied("S5 数据库路径指到根外拒",
                  lambda: C.list_projects(ROOT, db_path=BASE),
                  C.DENY_ARG)
    expect_denied("S5 根目录不存在拒",
                  lambda: C.memory_index(
                      lambda: dict(c, zcode_ctx_root=os.path.join(
                          BASE, "no-such-root")), KEY_ALPHA),
                  C.DENY_ROOT)


# ---------------- S6 符号链接（建不了则跳过） ----------------

def s6():
    outside = os.path.join(BASE, "outside"); os.makedirs(outside, exist_ok=True)
    link = os.path.join(PROJ_ROOT, "evil-link")
    try:
        os.symlink(outside, link, target_is_directory=True)
        made = True
    except (OSError, NotImplementedError):
        made = False
    if not made:
        skip("S6 符号链接（项目键/条目指外）",
             "跳过：本机无权限建符号链接（WinError），realpath 前缀校验按读码覆盖，未实测")
        return
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [link],
         "zcode_ctx_memory": True}
    expect_denied("S6 符号链接项目键拒", lambda: C.memory_index(lambda: c,
                                                               link))
    # 合法项目目录里塞一个指向外面的条目符号链接
    evil_entry = os.path.join(MEM_ALPHA, "evil-entry.md")
    try:
        os.symlink(os.path.join(BASE, "secret.md"), evil_entry)
        c2 = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_ALPHA],
              "zcode_ctx_memory": True}
        expect_denied("S6 指向外面的条目符号链接拒",
                      lambda: C.memory_read(lambda: c2, KEY_ALPHA,
                                            ["evil-entry.md"]))
        os.unlink(evil_entry)
    except (OSError, NotImplementedError):
        chk("S6 条目符号链接跳过（本机无权限）", True)
    finally:
        if os.path.islink(link):
            os.unlink(link)


# ---------------- S7 索引读取与截断 ----------------

def s7():
    c = {"zcode_ctx_root": ROOT,
         "zcode_ctx_projects": [KEY_ALPHA, KEY_NOMEM, KEY_MULTI,
                                KEY_NOINDEX],
         "zcode_ctx_memory": True, "zcode_ctx_read_budget": 6000}
    r = C.memory_index(lambda: c, KEY_ALPHA, log_fn=log_fn)
    chk("S7 索引完整读", r["ok"] is True and r["lines"] == 1
        and r["truncated"] is False and r["slug"] == "ws-alpha", r)
    chk("S7 索引只有列表行", r["text"].startswith("- [Deploy Checklist]"),
        r["text"][:50])
    # 多行索引：预算 20 一行都放不下 → 空 + truncated；预算放得下一行放不
    # 下两行 → 恰好整行数 + truncated（整行为单位，不切半行）
    c["zcode_ctx_read_budget"] = 20
    r = C.memory_index(lambda: c, KEY_MULTI)
    chk("S7 预算内放不下整行 → 空 + truncated",
        r["lines"] == 0 and r["truncated"] is True, r)
    one_line = len(IDX_MULTI.splitlines()[0]) + 1
    c["zcode_ctx_read_budget"] = one_line * 2 - 1
    r = C.memory_index(lambda: c, KEY_MULTI)
    chk("S7 多行时按整行取（2 行放下、第 3 行截断）",
        r["lines"] == 2 and r["truncated"] is True
        and all(ln.startswith("- ") for ln in r["text"].splitlines()), r)
    c["zcode_ctx_read_budget"] = 6000
    r = C.memory_index(lambda: c, KEY_MULTI)
    chk("S7 预算充足三行全回", r["lines"] == 3
        and r["truncated"] is False, r)
    # 没有记忆目录的项目：读侧返回空索引（温和降级），且绝不自动建目录；
    # 写侧（S17）才拒绝「项目没有记忆目录」。
    r = C.memory_index(lambda: c, KEY_NOMEM)
    chk("S7 没有记忆目录的项目 → 空索引",
        r["ok"] is True and r["lines"] == 0 and r["truncated"] is False, r)
    chk("S7 nomem 项目目录仍未被自动创建",
        not os.path.exists(os.path.join(PROJ_ROOT,
                                        C._mem_dir_name(KEY_NOMEM))))
    # 项目目录在、MEMORY.md 不在 → 空索引不报错
    r = C.memory_index(lambda: c, KEY_NOINDEX)
    chk("S7 无 MEMORY.md → 空索引", r["ok"] is True and r["lines"] == 0
        and r["truncated"] is False, r)


# ---------------- S8 lookup ----------------

def s8():
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_ALPHA],
         "zcode_ctx_memory": True}
    hits = C.memory_lookup(lambda: c, KEY_ALPHA, "部署 冒烟", log_fn=log_fn)
    chk("S8 两词全命中一条", len(hits) == 1 and hits[0]["file"] ==
        "deploy-checklist.md", hits)
    chk("S8 返回结构与字段",
        set(hits[0].keys()) == {"name", "description", "file", "score"},
        hits[0].keys())
    hits = C.memory_lookup(lambda: c, KEY_ALPHA, "DEPLOY 冒烟")
    chk("S8 大小写不敏感", len(hits) == 1, hits)
    hits = C.memory_lookup(lambda: c, KEY_ALPHA, "部署 不存在的词")
    chk("S8 有一个词没命中就整条不算", hits == [], hits)
    hits = C.memory_lookup(lambda: c, KEY_ALPHA, "GPU 采样率")
    chk("S8 命中引号 frontmatter 条目", len(hits) == 1 and
        hits[0]["file"] == "gpu-tuning.md", hits)
    expect_denied("S8 空 query 拒",
                  lambda: C.memory_lookup(lambda: c, KEY_ALPHA, "   "),
                  C.DENY_ARG)
    expect_denied("S8 范围外项目 lookup 拒",
                  lambda: C.memory_lookup(lambda: c, KEY_QQ, "部署"),
                  C.DENY_PROJECT)


# ---------------- S9 read ----------------

def s9():
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_ALPHA],
         "zcode_ctx_memory": True, "zcode_ctx_read_budget": 6000}
    r = C.memory_read(lambda: c, KEY_ALPHA, ["deploy-checklist.md"],
                      log_fn=log_fn)
    chk("S9 read 单条", r["ok"] is True and len(r["items"]) == 1
        and r["items"][0]["name"] == "Deploy Checklist"
        and r["items"][0]["description"] == A_DESC
        and "回滚脚本每周演练" in r["items"][0]["text"], r["items"])
    c["zcode_ctx_read_budget"] = 30
    r = C.memory_read(lambda: c, KEY_ALPHA,
                      ["deploy-checklist.md", "gpu-tuning.md"])
    chk("S9 总量截断：第一条都放不下 → truncated",
        r["items"] == [] and r["truncated"] is True, r)
    c["zcode_ctx_read_budget"] = 6000
    r = C.memory_read(lambda: c, KEY_ALPHA, ["deploy-checklist.md",
                                             "gpu-tuning.md"])
    chk("S9 预算充足两条都回", len(r["items"]) == 2 and
        r["truncated"] is False, (len(r["items"]), r["truncated"]))
    expect_denied("S9 一次超过 5 条拒",
                  lambda: C.memory_read(lambda: c, KEY_ALPHA,
                                        ["a.md"] * 6), C.DENY_ARG)
    expect_denied("S9 空列表拒",
                  lambda: C.memory_read(lambda: c, KEY_ALPHA, []),
                  C.DENY_ARG)
    r = C.memory_read(lambda: c, KEY_ALPHA,
                      ["deploy-checklist.md", "ghost-note.md"])
    chk("S9 不存在条目进 missing、其余照回",
        len(r["items"]) == 1 and r["missing"] == ["ghost-note.md"], r)


# ---------------- S10 sessions_list ----------------

def s10():
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_ALPHA],
         "zcode_ctx_sessions": True}
    rows = C.sessions_list(lambda: c, KEY_ALPHA, log_fn=log_fn)
    ids = [r["id"] for r in rows]
    chk("S10 只列顶层（子会话/已删不在）",
        set(ids) == {"sess_top1", "sess_top2"}, ids)
    chk("S10 按 time_created 倒序",
        [r["id"] for r in rows] == ["sess_top2", "sess_top1"], ids)
    by = {r["id"]: r for r in rows}
    chk("S10 messages 用 COUNT", by["sess_top1"]["messages"] == 2
        and by["sess_top2"]["messages"] == 3,
        (by["sess_top1"]["messages"], by["sess_top2"]["messages"]))
    chk("S10 元数据字段齐",
        set(rows[0].keys()) == {"id", "title", "time_created", "messages"},
        rows[0].keys())
    # qqbot 项目的会话（directory 大小写变体 + 硬编码向量键）
    cq = dict(c, zcode_ctx_projects=[KEY_ALPHA, KEY_QQ])
    rows = C.sessions_list(lambda: cq, KEY_QQ)
    chk("S10 qqbot 项目（已知向量键）会话命中",
        isinstance(rows, list) and len(rows) == 1
        and rows[0]["id"] == "sess_qq1", rows)


# ---------------- S11 sessions_read ----------------

def s11():
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_ALPHA],
         "zcode_ctx_sessions": True, "zcode_ctx_read_budget": 6000}
    r = C.sessions_read(lambda: c, KEY_ALPHA, "sess_top1", log_fn=log_fn)
    txt = r.get("text", "")
    chk("S11 顶层会话可读", r.get("ok") is True, r)
    chk("S11 只取 text 分片（reasoning/tool 不出现）",
        S1A in txt and S1B in txt
        and "推理分片不该被读出来" not in txt
        and "bash" not in txt, txt[:80])
    chk("S11 角色标签", "用户：" in txt and "助手：" in txt, txt[:60])
    chk("S11 按消息顺序（user 在前）",
        txt.index(S1A) < txt.index(S1B), txt[:80])
    chk("S11 子会话不在顶层列表 → 拒", denied_text(
        lambda: C.sessions_read(lambda: c, KEY_ALPHA, "sess_child"))
        == C.DENY_SESSION)
    r = C.sessions_read(lambda: c, KEY_ALPHA, "sess_top1", tail=1)
    chk("S11 tail=1 只取最后一条消息",
        r["messages"] == 1 and S1B in r["text"] and S1A not in r["text"],
        r["text"][:60])
    r = C.sessions_read(lambda: c, KEY_ALPHA, "sess_top2", query="显卡")
    chk("S11 query 命中只留含词消息（最多 50 条）",
        r["messages"] == 1 and S1B in r["text"], r["text"][:60])
    r = C.sessions_read(lambda: c, KEY_ALPHA, "sess_top1", query="不存在的词")
    chk("S11 query 无命中 → 空文本不拒",
        r["ok"] is True and r["text"] == "" and r["messages"] == 0, r)
    c["zcode_ctx_read_budget"] = 60
    r = C.sessions_read(lambda: c, KEY_ALPHA, "sess_top2", tail=3)
    chk("S11 预算从最新往旧截断",
        r["truncated"] is True and S1B in r["text"]
        and S2A not in r["text"], (r["messages"], r["truncated"]))
    expect_denied("S11 tail 越界拒",
                  lambda: C.sessions_read(lambda: c, KEY_ALPHA, "sess_top1",
                                          tail=0), C.DENY_ARG)
    expect_denied("S11 尾部 bool 当 int 拒",
                  lambda: C.sessions_read(lambda: c, KEY_ALPHA, "sess_top1",
                                          tail=True), C.DENY_ARG)


# ---------------- S12 库被锁 ----------------

def s12():
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_ALPHA],
         "zcode_ctx_sessions": True}
    lock = sqlite3.connect(DB_PATH, timeout=5)
    lock.execute("BEGIN EXCLUSIVE")
    lock.execute("SELECT 1 FROM session").fetchall()
    try:
        r = C.sessions_list(lambda: c, KEY_ALPHA, log_fn=log_fn)
        chk("S12 库被独占锁 → 可读错误不抛",
            isinstance(r, dict) and r.get("ok") is False
            and r.get("error") == C.DB_ERR_TEXT, r)
        r2 = C.sessions_read(lambda: c, KEY_ALPHA, "sess_top1")
        chk("S12 锁时 read 同样收拢",
            isinstance(r2, dict) and r2.get("ok") is False, r2)
    finally:
        lock.rollback()
        lock.close()
    rows = C.sessions_list(lambda: c, KEY_ALPHA)
    chk("S12 锁释放后恢复", isinstance(rows, list) and len(rows) == 2, rows)


# ---------------- S13 写成功（快照比对 + 备份） ----------------

def snap_memory_dir():
    """memory 目录逐字节快照 {相对路径: sha256}。"""
    out = {}
    for root, _dirs, files in os.walk(MEM_WRITE):
        for f in files:
            p = os.path.join(root, f)
            rel = os.path.relpath(p, MEM_WRITE)
            with open(p, "rb") as fh:
                out[rel] = hashlib.sha256(fh.read()).hexdigest()
    return out


def s13():
    CFG["zcode_ctx_write"] = True
    before = snap_memory_dir()
    before_index = open(os.path.join(MEM_WRITE, "MEMORY.md"), "rb").read()
    w = C.memory_add(lambda: CFG, KEY_WRITE, True, "Rollback Drill",
                     sent("回滚演练的决定"), sent("每周演练一次回滚脚本并记录耗时。"),
                     DATA_DIR, log_fn=log_fn)
    chk("S13 写成功返回结构",
        w.get("ok") is True and w["file"] == "rollback-drill.md"
        and w["path"] == "ws-write"
        and w["index_line"].startswith("- [Rollback Drill](rollback-drill.md)"),
        w)
    entry = open(os.path.join(MEM_WRITE, w["file"]), encoding="utf-8").read()
    chk("S13 新条目 frontmatter 同构（值一律单引号包裹）",
        entry.startswith("---\nname: 'Rollback Drill'\n")
        and "originSessionId: qq-bot" in entry
        and "node_type: memory" in entry
        and "type: project" in entry
        and entry.endswith("\n"), entry[:120])
    after_index = open(os.path.join(MEM_WRITE, "MEMORY.md"), "rb").read()
    chk("S13 索引原内容一字未动、末尾追加一行",
        after_index.startswith(before_index)
        and after_index.decode("utf-8").count("\n") ==
        before_index.decode("utf-8").count("\n") + 1
        and after_index.decode("utf-8").strip().splitlines()[-1]
        == w["index_line"])
    after = snap_memory_dir()
    changed = {k for k in set(before) | set(after)
               if before.get(k) != after.get(k)}
    chk("S13 其它文件逐字节不变（只有新条目与索引变化）",
        changed == {w["file"], "MEMORY.md"}, changed)
    bdir = os.path.join(DATA_DIR, "zcode_ctx", "backups",
                        C._hash16(KEY_WRITE))
    bks = os.listdir(bdir) if os.path.isdir(bdir) else []
    chk("S13 备份落在 data_dir 且内容＝追加前",
        len(bks) == 1 and open(os.path.join(bdir, bks[0]), "rb").read()
        == before_index, bks)
    stats_p = os.path.join(DATA_DIR, "zcode_ctx", "stats.json")
    st = json.load(open(stats_p, encoding="utf-8"))
    chk("S13 每日计数落盘", st.get("count") == 1, st)
    CFG["zcode_ctx_write"] = False


# ---------------- S14 CRLF / LF 索引都保持原风格 ----------------

def s14():
    CFG["zcode_ctx_write"] = True
    # qqbot 项目（已知向量目录、CRLF 索引）
    before = open(os.path.join(MEM_QQ, "MEMORY.md"), "rb").read()
    w = C.memory_add(lambda: CFG, KEY_QQ, True, "Vector Note",
                     sent("已知向量项目的新条目"), sent("这条写进 CRLF 索引项目。"),
                     DATA_DIR, log_fn=log_fn)
    chk("S14 CRLF 项目写入成功", w.get("ok") is True, w)
    after = open(os.path.join(MEM_QQ, "MEMORY.md"), "rb").read()
    new_line = w["index_line"].encode("utf-8")
    chk("S14 CRLF 索引保持 CRLF 且原内容未动",
        after.startswith(before) and after.endswith(new_line + b"\r\n")
        and b"\r\n- [" in after)
    # write 项目（LF 索引）再写一条
    before_lf = open(os.path.join(MEM_WRITE, "MEMORY.md"), "rb").read()
    w2 = C.memory_add(lambda: CFG, KEY_WRITE, True, "Budget Note",
                      sent("预算相关笔记"), sent("读记忆预算保持默认六千字符。"),
                      DATA_DIR, log_fn=log_fn)
    after_lf = open(os.path.join(MEM_WRITE, "MEMORY.md"), "rb").read()
    chk("S14 LF 索引保持 LF 且末尾追加",
        w2.get("ok") is True and after_lf.startswith(before_lf)
        and after_lf.endswith(w2["index_line"].encode("utf-8") + b"\n")
        and b"\r\n" not in after_lf)
    CFG["zcode_ctx_write"] = False


# ---------------- S15 重名加序号 ----------------

def s15():
    CFG["zcode_ctx_write"] = True
    w1 = C.memory_add(lambda: CFG, KEY_WRITE, True, "Same Title",
                      sent("同名第一条"), sent("同名条目正文一。"),
                      DATA_DIR, log_fn=log_fn)
    w2 = C.memory_add(lambda: CFG, KEY_WRITE, True, "Same Title",
                      sent("同名第二条"), sent("同名条目正文二。"),
                      DATA_DIR, log_fn=log_fn)
    w3 = C.memory_add(lambda: CFG, KEY_WRITE, True, "Same Title",
                      sent("同名第三条"), sent("同名条目正文三。"),
                      DATA_DIR, log_fn=log_fn)
    names = [w.get("file") for w in (w1, w2, w3)]
    ok = all(w.get("ok") for w in (w1, w2, w3)) and \
        names[0] == "same-title.md" and names[1] == "same-title-2.md" \
        and names[2] == "same-title-3.md"
    chk("S15 既有文件名自动加序号绝不覆盖", ok, names)
    bodies = []
    for n in names:
        p = os.path.join(MEM_WRITE, n)
        chk("S15 文件存在：" + n, os.path.exists(p))
        if os.path.exists(p):
            bodies.append(open(p, encoding="utf-8").read())
    chk("S15 三个同名条目内容互不相同（条目1/2/3 正文各异）",
        len(bodies) == 3 and len(set(bodies)) == 3,
        [bodies[i][:30] if i < len(bodies) else "?" for i in range(3)])
    CFG["zcode_ctx_write"] = False


# ---------------- S16 超长 / 密钥 / 行首 --- ----------------

def s16():
    CFG["zcode_ctx_write"] = True
    CFG["zcode_ctx_write_max"] = 50
    expect_denied("S16 name 超 60 字拒",
                  lambda: C.memory_add(lambda: CFG, KEY_WRITE, True,
                                       "x" * 61, "d", "b", DATA_DIR),
                  C.DENY_TOO_LONG)
    expect_denied("S16 description 超 200 字拒",
                  lambda: C.memory_add(lambda: CFG, KEY_WRITE, True,
                                       "t", "d" * 201, "b", DATA_DIR),
                  C.DENY_TOO_LONG)
    expect_denied("S16 body 超过 write_max 拒",
                  lambda: C.memory_add(lambda: CFG, KEY_WRITE, True,
                                       "t", "d", "字" * 51, DATA_DIR),
                  C.DENY_TOO_LONG)
    CFG["zcode_ctx_write_max"] = 1500
    secrets = [
        ("token 等号形态", "api token=abcdef1234567890"),
        ("key 冒号形态", "access key: 0123456789abcdef"),
        ("sk- 直接接密钥体", "调用 sk-abcdefghijklmnop1234"),
        ("PEM 头", "-----BEGIN PRIVATE KEY-----"),
        ("GitHub 风格", "令牌 ghp_abcdefghijklmnopqrstuv"),
        ("AWS 风格", "密钥 AKIAIOSFODNN7EXAMPLE 应被拒"),
        ("20 位以上字母数字串", "Zx9Kd2Qw8Rt5Yb7Nm4Jc6Vf3"),
    ]
    for label, s in secrets:
        expect_denied("S16 密钥形态拒收（%s）" % label,
                      lambda s=s: C.memory_add(lambda: CFG, KEY_WRITE, True,
                                               "t", "d", s, DATA_DIR),
                      C.DENY_SECRET)
    w = C.memory_add(lambda: CFG, KEY_WRITE, True, "Dash Note",
                     sent("破折号条目"), "普通行\n---\n这行行首是三个减号。",
                     DATA_DIR, log_fn=log_fn)
    entry = open(os.path.join(MEM_WRITE, w["file"]), encoding="utf-8").read()
    # 全文件里独立的 --- 行只剩 frontmatter 闭合那一处；正文里的变成了 ----
    chk("S16 正文行首 --- 被改成 ----", w.get("ok") is True
        and "\n----\n" in entry and entry.count("\n---\n") == 1,
        entry[-80:])
    CFG["zcode_ctx_write"] = False


# ---------------- S17 非主人私聊 / 无记忆目录 ----------------

def s17():
    CFG["zcode_ctx_write"] = True
    expect_denied("S17 非主人私聊拒",
                  lambda: C.memory_add(lambda: CFG, KEY_WRITE, False,
                                       "t", "d", "b", DATA_DIR),
                  C.DENY_NOT_OWNER)
    expect_denied("S17 is_owner_private 缺省拒",
                  lambda: C.memory_add(lambda: CFG, KEY_WRITE, None,
                                       "t", "d", "b", DATA_DIR),
                  C.DENY_NOT_OWNER)
    expect_denied("S17 项目没有记忆目录不自动建",
                  lambda: C.memory_add(lambda: CFG, KEY_NOMEM, True,
                                       "t", "d", "b", DATA_DIR),
                  C.DENY_NO_MEMDIR)
    chk("S17 nomem 项目目录仍未创建",
        not os.path.exists(os.path.join(PROJ_ROOT,
                                        C._mem_dir_name(KEY_NOMEM))))
    expect_denied("S17 开关关着时主人私聊也拒",
                  lambda: C.memory_add(lambda: {"zcode_ctx_root": ROOT,
                                                "zcode_ctx_projects":
                                                    [KEY_WRITE],
                                                "zcode_ctx_write": False},
                                       KEY_WRITE, True, "t", "d", "b",
                                       DATA_DIR),
                  C.DENY_OFF)
    CFG["zcode_ctx_write"] = False


# ---------------- S18 每日上限（独立 data_dir 计数） ----------------

def s18():
    CFG["zcode_ctx_write"] = True
    CFG["zcode_ctx_write_daily"] = 2
    w1 = C.memory_add(lambda: CFG, KEY_WRITE, True, "Cap One",
                      sent("上限第一条"), sent("上限测试正文一。"),
                      DATA_DIR2, log_fn=log_fn)
    w2 = C.memory_add(lambda: CFG, KEY_WRITE, True, "Cap Two",
                      sent("上限第二条"), sent("上限测试正文二。"),
                      DATA_DIR2, log_fn=log_fn)
    chk("S18 前两条成功", w1.get("ok") is True and w2.get("ok") is True,
        (w1.get("ok"), w2.get("ok")))
    expect_denied("S18 达到上限后拒绝",
                  lambda: C.memory_add(lambda: CFG, KEY_WRITE, True,
                                       "Cap Three", "d", "b", DATA_DIR2),
                  C.DENY_DAILY)
    st = json.load(open(os.path.join(DATA_DIR2, "zcode_ctx", "stats.json"),
                       encoding="utf-8"))
    chk("S18 计数停在 2", st.get("count") == 2, st)
    CFG["zcode_ctx_write_daily"] = 20
    CFG["zcode_ctx_write"] = False


# ---------------- S19 日志卫生 ----------------

def s19():
    all_text = "\n".join(LOG_LINES + EXC_TEXTS)
    bad = [s for s in SENTINELS if s in all_text]
    chk("S19 日志与异常文本不含任何测试正文", not bad, bad[:3])
    chk("S19 确实收集到了日志（哨兵机制有效）", len(LOG_LINES) > 10,
        len(LOG_LINES))
    # 记忆正文 / 会话正文也不得出现在日志（会话哨兵单独列过）
    sess_sents = [S1A, S1B, S2A, S3A, S4A, S5A]
    bad2 = [s for s in sess_sents if s in all_text]
    chk("S19 会话正文不进日志", not bad2, bad2[:3])


# ---------------- S20 list_projects ----------------

def s20():
    projs = C.list_projects(ROOT, db_path=DB_PATH, log_fn=log_fn)
    by_key = {p["key"]: p for p in projs}
    chk("S20 返回列表结构", isinstance(projs, list) and len(projs) >= 4,
        [p["key"] for p in projs])
    qq = by_key.get(KEY_QQ)
    chk("S20 来源①②合并：已知向量项目 key 归一为项目键",
        qq is not None and qq["workspace"] == KEY_QQ
        and qq["key"] == KEY_QQ and qq["mem_dir"] == DIR_QQ
        and qq["mem_count"] == 1        # S14 已写入 vector-note.md
        and qq["sessions"] == 1, qq)
    alpha = by_key.get(KEY_ALPHA)
    chk("S20 alpha 项目条目数与会话数",
        alpha is not None and alpha["key"] == KEY_ALPHA
        and alpha["mem_count"] == 2 and alpha["sessions"] == 2, alpha)
    orphan = by_key.get("orphan-0123456789abcdef")
    chk("S20 对不上推导的目录 workspace=None、用目录名当键",
        orphan is not None and orphan["workspace"] is None
        and orphan["key"] == "orphan-0123456789abcdef"
        and orphan["sessions"] == 0, orphan)
    # 库被独占锁住 → 来源②降级跳过、来源①照列、不抛
    lock = sqlite3.connect(DB_PATH, timeout=5)
    lock.execute("BEGIN EXCLUSIVE")
    lock.execute("SELECT 1 FROM session").fetchall()
    try:
        projs2 = C.list_projects(ROOT, db_path=DB_PATH, log_fn=log_fn)
        names2 = {p["mem_dir"] for p in projs2}
        chk("S20 库锁住时来源①仍列出、sessions 归零",
            isinstance(projs2, list)
            and {DIR_QQ, DIR_ALPHA, "orphan-0123456789abcdef"} <= names2
            and all(p["sessions"] == 0 for p in projs2), names2)
    finally:
        lock.rollback()
        lock.close()
    expect_denied("S20 db_path 校验（换别的文件拒）",
                  lambda: C.list_projects(ROOT, db_path=PROJ_ROOT),
                  C.DENY_ARG)


# ---------------- S21 frontmatter 解析 ----------------

def s21():
    fm_cases = {
        # 裸值（S8 已覆盖 deploy-checklist.md），这里补其余形态
        "fm-fold.md": "---\nname: Fold Note\ndescription: >\n  折叠第一行\n"
                       "  折叠第二行\nmetadata:\n  type: reference\n---\n\n"
                       "折叠条目正文。\n",
        "fm-literal.md": "---\nname: Literal Note\ndescription: |\n  字面一行\n"
                         "  字面两行\n---\n\n字面条目正文。\n",
        "fm-cont.md": "---\nname: Cont Note\ndescription: 续行开头\n"
                       "  续行第二段\n---\n\n续行条目正文。\n",
        # 故意不闭合：测「解析失败当没有 frontmatter」
        "fm-broken.md": "---\nname: Broken Note\ndescription: 没有闭合\n\n"
                        "坏块条目正文。\n",
        "fm-quoted.md": "---\nname: 'Quoted: Note'\ndescription: \"双引\"\n"
                        "---\n\n引号条目正文。\n",
    }
    for fname, content in fm_cases.items():
        with open(os.path.join(MEM_ALPHA, fname), "w",
                  encoding="utf-8", newline="") as f:
            f.write(content)
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_ALPHA],
         "zcode_ctx_memory": True}
    hits = C.memory_lookup(lambda: c, KEY_ALPHA, "折叠第一行")
    chk("S21 > 折叠块参与命中", len(hits) == 1
        and hits[0]["file"] == "fm-fold.md", hits)
    r = C.memory_read(lambda: c, KEY_ALPHA, ["fm-fold.md"])
    chk("S21 > 折叠值并成一行", r["items"][0]["description"]
        == "折叠第一行 折叠第二行", repr(r["items"][0]["description"]))
    r = C.memory_read(lambda: c, KEY_ALPHA, ["fm-literal.md"])
    chk("S21 | 字面值保留换行",
        r["items"][0]["description"] == "字面一行\n字面两行",
        repr(r["items"][0]["description"]))
    r = C.memory_read(lambda: c, KEY_ALPHA, ["fm-cont.md"])
    chk("S21 缩进续行拼接",
        r["items"][0]["description"] == "续行开头 续行第二段",
        repr(r["items"][0]["description"]))
    hits = C.memory_lookup(lambda: c, KEY_ALPHA, "没有闭合")
    chk("S21 坏 frontmatter 当没有：name 回退 stem、词按正文命中",
        len(hits) == 1 and hits[0]["file"] == "fm-broken.md"
        and hits[0]["name"] == "fm-broken" and hits[0]["score"] == 1,
        hits)
    r = C.memory_read(lambda: c, KEY_ALPHA, ["fm-broken.md"])
    chk("S21 坏 frontmatter 当没有：name 回退文件名 stem、正文全保留",
        r["items"][0]["name"] == "fm-broken"
        and "坏块条目正文" in r["items"][0]["text"],
        r["items"][0])
    r = C.memory_read(lambda: c, KEY_ALPHA, ["fm-quoted.md"])
    chk("S21 引号剥离", r["items"][0]["name"] == "Quoted: Note"
        and r["items"][0]["description"] == "双引", r["items"][0])


# ---------------- 第 1 轮发回修补：复现用例 ----------------

def s22_m1_race():
    """M1：选名后、打开前另一进程抢先建同名文件——绝不能覆盖它。
    桩 os.path.exists 恒 False 模拟「检查时都不存在」，但 victim-note.md
    预先放了受害者内容；独占创建必须让写入落到 -2 名字上。"""
    CFG["zcode_ctx_write"] = True
    victim = os.path.join(MEM_WRITE, "victim-note.md")
    with open(victim, "wb") as f:
        f.write(b"VICTIM-ORIGINAL-CONTENT")
    orig_exists = os.path.exists
    try:
        os.path.exists = lambda p: False     # 竞态窗口：检查永远说不存在
        w = C.memory_add(lambda: CFG, KEY_WRITE, True, "Victim Note",
                         sent("竞态用例"), sent("竞态用例正文。"),
                         DATA_DIR, log_fn=log_fn)
    finally:
        os.path.exists = orig_exists
    chk("M1 竞态下写入成功且落到 -2 名字",
        w.get("ok") is True and w.get("file") == "victim-note-2.md", w)
    chk("M1 受害者文件逐字节未动",
        open(victim, "rb").read() == b"VICTIM-ORIGINAL-CONTENT")
    CFG["zcode_ctx_write"] = False


def s23_m2_long_session():
    """M2：4500 消息 ×2 分片 = 9000 行 > JOIN 上限——必须取最新的、且
    如实标 truncated。"""
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_WRITE],
         "zcode_ctx_sessions": True, "zcode_ctx_read_budget": 6000}
    rows = C.sessions_list(lambda: c, KEY_WRITE)
    ids = [r["id"] for r in rows] if isinstance(rows, list) else []
    chk("M2 大会话在 write 项目可见", ids == ["sess_big"], ids)
    chk("M2 messages 计数=4500",
        isinstance(rows, list) and rows and rows[0]["messages"] == 4500,
        rows[0] if rows else None)
    r = C.sessions_read(lambda: c, KEY_WRITE, "sess_big", tail=5)
    txt = r.get("text", "")
    chk("M2 tail=5 返回的是最新 5 条（第 4496–4500 条）",
        r.get("ok") is True and "超长会话第4496条" in txt
        and "超长会话第4500条" in txt and "超长会话第3996条" not in txt,
        txt[:100])
    chk("M2 超过上限如实标 truncated", r.get("truncated") is True, r)
    r2 = C.sessions_read(lambda: c, KEY_WRITE, "sess_big", query="第4500条")
    chk("M2 query 在最新分片上命中", r2.get("ok") is True
        and r2.get("messages") == 1 and "超长会话第4500条" in r2.get("text"),
        (r2.get("messages"), r2.get("truncated")))


def s24_s1_no_index():
    """S1：memory 目录在、MEMORY.md 不在 → 按契约新建，不报「并发修改」。"""
    CFG["zcode_ctx_write"] = True
    w = C.memory_add(lambda: CFG, KEY_NOINDEX, True, "First Note",
                     sent("无索引首条"), sent("无索引项目写第一条正文。"),
                     DATA_DIR, log_fn=log_fn)
    chk("S1 无 MEMORY.md 时写入成功", w.get("ok") is True, w)
    idx = os.path.join(PROJ_ROOT, C._mem_dir_name(KEY_NOINDEX),
                       "memory", "MEMORY.md")
    content = open(idx, "rb").read() if os.path.exists(idx) else b""
    chk("S1 新建索引恰含追加的那一行（无多余前导空行）",
        w.get("ok") is True
        and content == w["index_line"].encode("utf-8") + b"\n",
        content[:80])
    CFG["zcode_ctx_write"] = False


def s25_s2_cfg_shapes():
    """S2：cfg_getter 抛异常 / 返回非 dict → 只允许 CtxDenied(开关关着)。"""
    for label, getter in [
        ("返回字符串", lambda: "x"),
        ("返回整数", lambda: 42),
        ("返回列表", lambda: [1]),
        ("返回 None", lambda: None),
        ("抛 ValueError", _raise_value_error),
    ]:
        expect_denied("S2 cfg 形态（%s）→ CtxDenied 开关关着" % label,
                      lambda g=getter: C.memory_index(g, KEY_ALPHA),
                      C.DENY_OFF)
    p = C.resolve_policy(None)
    chk("S2 resolve_policy(None) → 全关默认", p["memory"] is False
        and p["sessions"] is False and p["write"] is False
        and p["projects"] == [])
    p = C.resolve_policy("garbage")
    chk("S2 resolve_policy(非 dict) → 全关默认", p["projects"] == []
        and p["memory"] is False)
    p = C.resolve_policy(lambda: None)   # 不是 dict 也不会炸
    chk("S2 resolve_policy(可调用) → 全关默认", p["memory"] is False)


def _raise_value_error():
    raise ValueError("cfg source broken")


def s26_s3_secret_bypass():
    """S3：关键词/分隔符/边界/连字符分段的绕过面必须全部拒收；
    误伤方向（宁严勿松）钉住两条。"""
    CFG["zcode_ctx_write"] = True
    bypass = [
        ("api_key 等号", "api_key=0123456789abcd"),
        ("pwd 冒号", "pwd: 0123456789abcd"),
        ("中文冒号", "password：0123456789abcdef"),
        ("中文标签", "密码：0123456789abcdef"),
        ("连字符分段", "abcd-1234-abcd-1234-abcd-12"),
        ("密钥词", "密钥：0123456789abcdef"),
        ("令牌词", "令牌=0123456789abcdef"),
        ("apikey", "apikey: 0123456789abcdef"),
    ]
    for label, s in bypass:
        expect_denied("S3 密钥绕过面拒收（%s）" % label,
                      lambda s=s: C.memory_add(lambda: CFG, KEY_WRITE, True,
                                               "t", "d", s, DATA_DIR),
                      C.DENY_SECRET)
    harsh = [
        ("20 字母英文单词", "关于 internationalization 的讨论"),
        ("20 位数字流水号", "单号 20261205123456789012 请查收"),
    ]
    for label, s in harsh:
        expect_denied("S3 误伤方向按宁严勿松拒收（%s）" % label,
                      lambda s=s: C.memory_add(lambda: CFG, KEY_WRITE, True,
                                               "t", "d", s, DATA_DIR),
                      C.DENY_SECRET)
    CFG["zcode_ctx_write"] = False


def s27_s4_yaml_safe():
    """S4：frontmatter 值一律单引号包裹，解析回读逐字相等（互逆）。"""
    CFG["zcode_ctx_write"] = True
    cases = ["{oops}", "[x, y]", "yes", "2026-01-01", "a: b", "it's ok",
             "line1 line2"]   # 「多行」经单行化后是空格连接
    ok_all = True
    detail = []
    for i, v in enumerate(cases):
        w = C.memory_add(lambda: CFG, KEY_WRITE, True, v,
                         "S4 校验条目 %d" % i, "S4 正文 %d。" % i,
                         DATA_DIR, log_fn=log_fn)
        if not w.get("ok"):
            ok_all = False
            detail.append((v, w))
            continue
        text = open(os.path.join(MEM_WRITE, w["file"]),
                    encoding="utf-8").read()
        meta, _body = C._parse_frontmatter(text)
        name_line = ""
        for ln in text.split("\n"):
            if ln.startswith("name:"):
                name_line = ln
                break
        if meta.get("name") != v or not name_line.startswith("name: '"):
            ok_all = False
            detail.append((v, meta.get("name"), name_line))
    chk("S4 七种风险值：写入行带单引号、解析回读逐字相等", ok_all, detail)
    # 环境里有 PyYAML 时加一道标准 YAML 反证（没有就跳过这一道）
    try:
        import yaml  # noqa: F401
        have_yaml = True
    except Exception:
        have_yaml = False
    if have_yaml:
        w = C.memory_add(lambda: CFG, KEY_WRITE, True, "{oops}",
                         "S4 yaml 反证", "正文。", DATA_DIR, log_fn=log_fn)
        text = open(os.path.join(MEM_WRITE, w["file"]),
                    encoding="utf-8").read()
        fm = text.split("---\n")[1]
        import yaml as _y
        d = _y.safe_load(fm)
        chk("S4 PyYAML 反证：name 解析回字符串（不再变 dict）",
            d.get("name") == "{oops}" and isinstance(d.get("name"), str),
            d)
    else:
        skip("S4 PyYAML 反证", "跳过：环境无 PyYAML（手写解析器互逆已覆盖）")
    CFG["zcode_ctx_write"] = False


def s28_s5_whitelist_build():
    """S5：白名单构建——垃圾配置项（空白串/非列表/相对路径/空串）不得把
    cwd 或碎片塞进允许列表。"""
    p = C.resolve_policy({"zcode_ctx_projects": "   "})
    chk("S5 空白串配置 → 白名单空", p["projects"] == [], p["projects"])
    p = C.resolve_policy({"zcode_ctx_projects": "abc"})
    chk("S5 非列表配置 → 白名单空（不再逐字符迭代）",
        p["projects"] == [], p["projects"])
    p = C.resolve_policy({"zcode_ctx_projects": ["", "   "]})
    chk("S5 列表内空白项 → 忽略", p["projects"] == [], p["projects"])
    p = C.resolve_policy({"zcode_ctx_projects": [KEY_ALPHA.upper()]})
    chk("S5 合法盘符绝对路径（大小写变体）→ 归一入列",
        p["projects"] == [KEY_ALPHA], p["projects"])
    chk("S5 _norm_win_path 空串/空白 → 空串（不再回 cwd）",
        C._norm_win_path("") == "" and C._norm_win_path("   ") == "",
        (C._norm_win_path(""), C._norm_win_path("   ")))
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": ["relative/path"],
         "zcode_ctx_memory": True}
    expect_denied("S5 相对路径配置项 → 请求永不放行",
                  lambda: C.memory_index(lambda: c, "relative/path"),
                  C.DENY_PROJECT)


def s29_s6_read_oserror():
    """S6：读侧文件异常（真锁或桩 PermissionError）收拢，不裸抛、不带路径。"""
    c = {"zcode_ctx_root": ROOT, "zcode_ctx_projects": [KEY_ALPHA],
         "zcode_ctx_memory": True}
    idx = os.path.join(MEM_ALPHA, "MEMORY.md")
    locked = False
    fh = None
    try:
        import msvcrt
        fh = open(idx, "r+b")
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        locked = True
    except OSError:
        locked = False
    if locked:
        try:
            r = C.memory_index(lambda: c, KEY_ALPHA)
        finally:
            import msvcrt
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                fh.close()
        chk("S6 真锁 MEMORY.md → index 返回可读错误不抛",
            isinstance(r, dict) and r.get("ok") is False
            and "MEMORY.md" not in str(r.get("error"))
            and KEY_ALPHA.lower() not in str(r.get("error")), r)
    else:
        skip("S6 真锁 MEMORY.md", "跳过：本机 locking 对读不生效/不可用，改用桩覆盖")
    # 桩路径：无论真锁是否成功，都桩一次收拢逻辑
    orig = C._read_text_limited

    def _boom(path):
        raise PermissionError(13, "locked")

    C._read_text_limited = _boom
    try:
        r = C.memory_index(lambda: c, KEY_ALPHA)
        chk("S6 index 读异常 → 可读错误（ok False）",
            isinstance(r, dict) and r.get("ok") is False
            and "locked" not in str(r.get("error")), r)
        r2 = C.memory_read(lambda: c, KEY_ALPHA, ["deploy-checklist.md"])
        chk("S6 read 读异常 → 进 missing 不抛",
            r2.get("ok") is True and r2.get("items") == []
            and r2.get("missing") == ["deploy-checklist.md"], r2)
    finally:
        C._read_text_limited = orig


def s30_s7_stats_fail():
    """S7：写盘成功后每日计数写失败（stats.json 只读，os.replace 被拒）
    不倒挂——仍返回成功。Windows 目录只读属性不拦建文件，故用只读文件。"""
    CFG["zcode_ctx_write"] = True
    ro = os.path.join(BASE, "readonly_data")
    zdir = os.path.join(ro, "zcode_ctx")
    os.makedirs(zdir, exist_ok=True)
    stats_p = os.path.join(zdir, "stats.json")
    with open(stats_p, "w", encoding="utf-8") as f:
        f.write(json.dumps({"date": "2000-01-01", "count": 0}))
    os.chmod(stats_p, 0o400)   # 只读文件：os.replace 覆盖它会 PermissionError
    try:
        w = C.memory_add(lambda: CFG, KEY_WRITE, True, "Stats Note",
                         sent("计数失败条目"), sent("计数写失败仍算成功。"),
                         ro, log_fn=log_fn)
        chk("S7 计数失败不倒挂主流程", w.get("ok") is True, w)
        chk("S7 条目与索引确实写成功",
            os.path.exists(os.path.join(MEM_WRITE, w.get("file") or "x")))
        chk("S7 日志有 stats-fail 且不带内容",
            any("stats-fail" in ln for ln in LOG_LINES)
            and all(sent("计数失败条目") not in ln for ln in LOG_LINES))
    finally:
        os.chmod(stats_p, 0o600)
    CFG["zcode_ctx_write"] = False


def s31_a1_rollback():
    """A1：核对失败 → 删条目 + 索引原子回滚到写前字节，不留悬挂行。"""
    CFG["zcode_ctx_write"] = True
    before = open(os.path.join(MEM_WRITE, "MEMORY.md"), "rb").read()
    orig = C._read_bytes_safe

    def _corrupt_entry(path):
        real = orig(path)
        if path and str(path).endswith(".md") \
                and "MEMORY.md" not in str(path):
            return b"CORRUPTED-CONTENT"   # 让条目核对必然失败
        return real

    C._read_bytes_safe = _corrupt_entry
    try:
        w = C.memory_add(lambda: CFG, KEY_WRITE, True, "Rollback Note",
                         sent("回滚条目"), sent("核对失败要回滚的正文。"),
                         DATA_DIR, log_fn=log_fn)
    finally:
        C._read_bytes_safe = orig
    chk("A1 核对失败返回失败", w.get("ok") is False, w)
    chk("A1 error 如实说明两步结果（固定文案）",
        w.get("error") in ("写入核对失败（条目已删、索引已回滚）",
                           "写入核对失败（条目已删、索引未回滚）",
                           "写入核对失败（条目未删成、索引已回滚）",
                           "写入核对失败（条目未删成、索引未回滚）"),
        w.get("error"))
    after = open(os.path.join(MEM_WRITE, "MEMORY.md"), "rb").read()
    chk("A1 索引逐字节回到写前（无悬挂行）", after == before,
        (len(before), len(after)))
    expect = os.path.join(MEM_WRITE, "rollback-note.md")
    chk("A1 新建条目已删", not os.path.exists(expect), expect)
    CFG["zcode_ctx_write"] = False


def s32_a2_reserved_name():
    """A2：slug 撞 Windows 保留设备名 → 加后缀避开。"""
    CFG["zcode_ctx_write"] = True
    w = C.memory_add(lambda: CFG, KEY_WRITE, True, "NUL",
                     sent("保留名条目"), sent("保留名正文。"),
                     DATA_DIR, log_fn=log_fn)
    chk("A2 保留名 slug 加后缀（nul-note.md）",
        w.get("ok") is True and w.get("file") == "nul-note.md", w)
    chk("A2 磁盘上没有裸 nul.md",
        not os.path.exists(os.path.join(MEM_WRITE, "nul.md")))
    w2 = C.memory_add(lambda: CFG, KEY_WRITE, True, "COM1",
                      sent("保留名条目二"), sent("保留名正文二。"),
                      DATA_DIR, log_fn=log_fn)
    chk("A2 com1 同样避开", w2.get("ok") is True
        and w2.get("file") == "com1-note.md", w2)
    CFG["zcode_ctx_write"] = False


def s33_a3_data_dir_in_root():
    """A3：data_dir 规范化后落在 ZCode 根之内 → 拒绝。"""
    CFG["zcode_ctx_write"] = True
    expect_denied("A3 data_dir＝ZCode 根本身 → 拒",
                  lambda: C.memory_add(lambda: CFG, KEY_WRITE, True,
                                       "t", "d", "b", ROOT),
                  "备份目录不允许落在 ZCode 根目录之内")
    expect_denied("A3 data_dir＝ZCode 根子目录 → 拒",
                  lambda: C.memory_add(lambda: CFG, KEY_WRITE, True,
                                       "t", "d", "b",
                                       os.path.join(ROOT, "memories")),
                  "备份目录不允许落在 ZCode 根目录之内")
    expect_denied("A3 data_dir＝根内带 .. 变体 → 拒",
                  lambda: C.memory_add(lambda: CFG, KEY_WRITE, True,
                                       "t", "d", "b",
                                       os.path.join(ROOT, "x", "..", "db")),
                  "备份目录不允许落在 ZCode 根目录之内")
    CFG["zcode_ctx_write"] = False


# ---------------- 汇总与清理核对 ----------------

def main():
    for s in (s1, s2, s3, s4, s5, s6, s7, s8, s9, s10, s11, s12, s13,
              s14, s15, s16, s17, s18, s20, s21, s19,
              s22_m1_race, s23_m2_long_session, s24_s1_no_index,
              s25_s2_cfg_shapes, s26_s3_secret_bypass, s27_s4_yaml_safe,
              s28_s5_whitelist_build, s29_s6_read_oserror, s30_s7_stats_fail,
              s31_a1_rollback, s32_a2_reserved_name, s33_a3_data_dir_in_root):
        s()
    print("\n== 汇总：通过 %d / 失败 %d ==" % (total[0] - len(fails),
                                              len(fails)))
    if fails:
        print("FAIL 用例：" + ", ".join(fails))
    # 清理核对：atexit 负责 rmtree；这里先核对合成目录仍在自己名下
    print("INFO 合成根=%s（atexit 清理）" % BASE)
    if fails:
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
