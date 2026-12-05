# -*- coding: utf-8 -*-
"""qq_zcode_ctx — 机器人读 ZCode 项目上下文的底层模块（只读为主、写仅追加）。

供 PP-3b 接线用。三种能力各自独立开关、默认全关，且**每次公开调用都重新
读配置**（不在模块里缓存策略），用户在管理台关掉开关后下一次调用立即失效：

  zcode_ctx_memory          允许读项目记忆（memory_index / memory_lookup / memory_read）
  zcode_ctx_sessions        允许读会话历史（sessions_list / sessions_read）
  zcode_ctx_write           允许往记忆里追加条目（memory_add，只增不改）
  zcode_ctx_projects        允许使用的项目键列表（规范化工作区绝对路径；空＝一个都不允许）
  zcode_ctx_session_scope   每项目会话范围：缺键/None＝全部；列表（可空）＝只有列表里的会话
  zcode_ctx_root            ZCode 数据根（…\\.zcode\\cli）；空＝%USERPROFILE%\\.zcode\\cli
  zcode_ctx_read_budget     每次读调用最多返回的字符数（正整数，非法回默认 3400）
  zcode_ctx_write_max       单条记忆正文最多字符数（默认 1500）
  zcode_ctx_write_daily     每天最多追加条数（默认 20）

安全边界（本模块的底线）：
  * 纯本地文件/SQLite 只读（URI mode=ro、timeout=2），不联网、不启停进程。
  * 所有公开函数都不打印、不记录任何读到的记忆或会话内容；日志只走可选的
    log_fn，且只允许出现：动作名、项目 slug、条数/字符数、是否截断、拒绝
    的原因类别。异常文本同样不带内容。
  * 项目键＝规范化的工作区绝对路径（小写、反斜杠、去尾分隔符），必须通过
    白名单正则且是盘符绝对路径；拼出的每个文件路径都做 realpath 并要求仍
    以 <根>\\memories\\projects\\ 为前缀；条目文件名只允许 ^[a-z0-9][a-z0-9\\-]{0,79}\\.md$；
    数据库只允许 <根>\\db\\db.sqlite。规范化失败（含符号链接指到前缀之外）
    一律按不允许处理（fail-closed）。
  * 写入只增不改：绝不覆盖已有条目文件；MEMORY.md 只在末尾追加一行，改前
    先备份到机器人自己的数据目录（调用方传入 data_dir），不往 ZCode 目录里
    放任何非记忆文件。
  * 拒绝一律抛 CtxDenied，消息只说原因类别，不带任何读到的内容。

记忆目录名规则（探针只在 qq-bot 一个目录实测过，读侧用推导、list_projects
负责把对不上的目录照实列出，不猜）：
  <slug>-<hash16>，hash16 = sha256(项目键 UTF-8)[:16]，slug = 路径末段
  （非 [a-z0-9] 段换成 -、折叠连续 -、去首尾 -，空则 project）。
"""

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime

__all__ = [
    "CtxDenied",
    "resolve_policy",
    "list_projects",
    "memory_index",
    "memory_lookup",
    "memory_read",
    "sessions_list",
    "sessions_read",
    "admin_sessions_list",
    "memory_add",
]

# ---------------------------------------------------------------- 常量

CFG_MEMORY = "zcode_ctx_memory"
CFG_SESSIONS = "zcode_ctx_sessions"
CFG_WRITE = "zcode_ctx_write"
CFG_PROJECTS = "zcode_ctx_projects"
CFG_SCOPE = "zcode_ctx_session_scope"
CFG_ROOT = "zcode_ctx_root"
CFG_READ_BUDGET = "zcode_ctx_read_budget"
CFG_WRITE_MAX = "zcode_ctx_write_max"
CFG_WRITE_DAILY = "zcode_ctx_write_daily"

DEFAULT_READ_BUDGET = 3400
DEFAULT_WRITE_MAX = 1500
DEFAULT_WRITE_DAILY = 20

# 拒绝原因类别（异常消息只用这些短类别，不带内容）
DENY_OFF = "开关关着"
DENY_PROJECT = "项目不在允许范围"
DENY_SESSION = "会话不在范围"
DENY_ARG = "参数非法"
DENY_TOO_LONG = "内容超长"
DENY_SECRET = "内容疑似包含密钥"
DENY_NO_MEMDIR = "项目没有记忆目录"
DENY_NOT_OWNER = "非主人私聊"
DENY_DAILY = "每日上限已达"
DENY_ROOT = "zcode 根目录不可用"
DENY_PRIVATE = "主人私聊之外不允许写"
DENY_DATA_DIR = "备份目录不允许落在 ZCode 根目录之内"

DB_ERR_TEXT = "会话库暂时读不了"
INDEX_ERR_TEXT = "记忆索引暂时读不了"

# 单个记忆文件读取上限（防异常大文件；超出部分不参与匹配/返回）
_PER_FILE_LIMIT = 2 * 1024 * 1024
# 单项目条目文件枚举上限（防御）
_MAX_ENTRIES = 500
# 会话/分片单次查询行数上限（全部带 LIMIT）
_MAX_SESSION_ROWS = 500
_MAX_JOIN_ROWS = 8000

# 项目键白名单（派单给定），且必须是盘符绝对路径
_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_\-:\\.]{0,199}$")
_KEY_ABS_RE = re.compile(r"^[a-z]:\\")
# 记忆目录名：<slug>-<hash16>（slug 与 hash 都只含小写字母数字与 -）
_MEM_DIR_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,99}$")
# 条目文件名
_ENTRY_FILE_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,79}\.md$")


class CtxDenied(Exception):
    """策略拒绝。消息只带原因类别，不带任何读到的内容。"""


# ---------------------------------------------------------------- 日志


def _log(log_fn, line):
    """唯一允许的记录出口。line 只含动作/slug/计数/截断标志/拒绝类别。"""
    if log_fn:
        try:
            log_fn("zcode_ctx " + line)
        except Exception:
            pass


# ---------------------------------------------------------------- 路径规范化
# 照 qq_bot_agent._norm_win_path 的思路自实现一份小的（本模块不 import
# qq_bot_agent）：剥设备前缀 → realpath → 小写、反斜杠、去尾分隔符。
# 规范化失败返回空串，调用处按「不允许」处理（fail-closed）。


def _norm_win_path(p):
    def _unprefix(s):
        low = s.lower()
        if low.startswith("\\\\?\\unc\\"):
            return "\\\\" + s[8:]
        if low.startswith("\\\\?\\") or low.startswith("\\\\.\\") \
                or low.startswith("\\??\\"):
            return s[4:]
        return s

    try:
        s = str(p or "").strip()
        if not s:
            return ""     # S5：空串/纯空白经 abspath 会变成当前目录，直接拒
        s = _unprefix(s)
        s = os.path.realpath(os.path.abspath(s))
        s = _unprefix(s)   # realpath 对不存在的 UNC 目标可能保留前缀，再剥一遍
        s = s.replace("/", "\\").lower()
        return s.rstrip("\\")
    except Exception:
        return ""


def _hash16(project_key):
    """记忆目录名后缀：sha256(项目键)[:16]。项目键须已规范化。"""
    return hashlib.sha256(project_key.encode("utf-8")).hexdigest()[:16]


def _slug_of(project_key):
    """路径末段：非 [a-z0-9] 段换成 -、折叠连续 -、去首尾 -，空则 project。"""
    seg = re.split(r"[\\/]", project_key.strip().rstrip("\\"))[-1]
    seg = re.sub(r"[^a-z0-9]+", "-", seg.lower())
    seg = re.sub(r"-{2,}", "-", seg).strip("-")
    return seg or "project"


def _mem_dir_name(project_key):
    return "%s-%s" % (_slug_of(project_key), _hash16(project_key))


# ---------------------------------------------------------------- 策略


def _pos_int(v, default):
    """正整数；bool 是 int 子类，先排除；其余非法一律回默认。"""
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        return default
    return v


def _policy_of(cfg_getter):
    """公开函数统一入口：cfg_getter 抛异常 / 返回非 dict → 按全部关闭处理
    （CtxDenied("开关关着")）。对外只暴露 CtxDenied 或返回值两种形态。"""
    try:
        return resolve_policy(cfg_getter())
    except CtxDenied:
        raise
    except Exception:
        _log(None, "deny policy: cfg-unavailable")
        raise CtxDenied(DENY_OFF)


def resolve_policy(cfg):
    """从配置字典解析策略。每次公开调用都以 cfg_getter() 的返回值重新解析，
    不在模块里缓存。cfg 非 dict（None/字符串等垃圾输入）一律按空配置＝全关。"""
    if not isinstance(cfg, dict):
        cfg = {}
    projects = []
    raw_projects = cfg.get(CFG_PROJECTS)
    if isinstance(raw_projects, list):     # S5：只收列表，垃圾形态不迭代
        for item in raw_projects:
            if not isinstance(item, str):
                continue
            # S5：配置项必须是绝对路径写法——相对写法（含会被 abspath 归一
            # 到 cwd 下的碎片）在配置侧直接忽略，永不放行
            if not re.match(r"^[a-zA-Z]:[\\/]", item) \
                    and not item.startswith("\\\\"):
                continue
            nk = _norm_win_path(item)
            # 与请求侧同一套校验——白名单形态正则 + 盘符绝对路径
            if nk and _KEY_RE.match(nk) and _KEY_ABS_RE.match(nk) \
                    and nk not in projects:
                projects.append(nk)
    scope = {}
    raw_scope = cfg.get(CFG_SCOPE)
    if isinstance(raw_scope, dict):
        for k, v in raw_scope.items():
            if not isinstance(k, str):
                continue
            nk = _norm_win_path(k)
            if not nk or not _KEY_RE.match(nk):
                continue   # 非法键忽略＝该键下永远不放行
            if v is None:
                scope[nk] = None          # 全部
            elif isinstance(v, list):
                scope[nk] = [str(x) for x in v if isinstance(x, str)]
            else:
                scope[nk] = False         # 非法值＝一个都不放行
    root = cfg.get(CFG_ROOT)
    if not isinstance(root, str) or not root.strip():
        root = os.path.join(os.path.expanduser("~"), ".zcode", "cli")
    return {
        "memory": cfg.get(CFG_MEMORY) is True,
        "sessions": cfg.get(CFG_SESSIONS) is True,
        "write": cfg.get(CFG_WRITE) is True,
        "projects": projects,
        "scope": scope,
        "root": root,
        "read_budget": _pos_int(cfg.get(CFG_READ_BUDGET), DEFAULT_READ_BUDGET),
        "write_max": _pos_int(cfg.get(CFG_WRITE_MAX), DEFAULT_WRITE_MAX),
        "write_daily": _pos_int(cfg.get(CFG_WRITE_DAILY), DEFAULT_WRITE_DAILY),
    }


def _session_allowed(policy, project_key, session_id):
    v = policy["scope"].get(project_key, None)
    if v is None:
        return True            # 缺键或 None＝该项目全部会话
    if isinstance(v, list):
        return session_id in v  # 空列表＝一个都没有
    return False                # 非法值＝不放行


# ---------------------------------------------------------------- 项目与路径校验


def _check_root(root):
    """ZCode 根必须存在且是目录。"""
    if not root or not os.path.isdir(root):
        raise CtxDenied(DENY_ROOT)
    return root


def _resolve_project(policy, project):
    """项目参数 → (规范化键, 根)。白名单正则 + 绝对路径 + 允许列表，任一
    不过即拒。"""
    if not isinstance(project, str) or not project.strip():
        raise CtxDenied(DENY_ARG)
    key = _norm_win_path(project)
    if not key or not _KEY_RE.match(key) or not _KEY_ABS_RE.match(key):
        raise CtxDenied(DENY_ARG)
    if key not in policy["projects"]:
        raise CtxDenied(DENY_PROJECT)
    return key


def _projects_root_real(root):
    """<根>\\memories\\projects 的真实路径（realpath）。"""
    return os.path.realpath(os.path.join(root, "memories", "projects"))


def _resolve_mem_dir(root, project_key):
    """推导记忆目录并校验：目录名形态 → realpath → 必须在
    <根>\\memories\\projects\\ 前缀之下。返回真实目录路径。"""
    name = _mem_dir_name(project_key)
    if not _MEM_DIR_RE.match(name):
        raise CtxDenied(DENY_ARG)
    return _resolve_under(_projects_root_real(root), name, DENY_NO_MEMDIR)


def _resolve_under(base_real, name, deny_text):
    """在 base_real 下解析子路径 name：realpath 后必须仍在 base_real 之下
    （符号链接指到别处、规范化失败一律拒绝）。返回真实路径。"""
    try:
        real = os.path.realpath(os.path.join(base_real, name))
    except Exception:
        raise CtxDenied(deny_text)
    if real == base_real or not real.startswith(base_real + os.sep):
        raise CtxDenied(deny_text)
    return real


def _resolve_entry_file(root, project_key, filename):
    """条目文件名校验：白名单正则 + realpath 前缀。返回真实文件路径
    （条目在项目目录的 memory\\ 子层下）。"""
    if not isinstance(filename, str) or not _ENTRY_FILE_RE.match(filename):
        raise CtxDenied(DENY_ARG)
    mem_real = _resolve_mem_dir(root, project_key)
    return _resolve_under(_memory_subdir(mem_real), filename, DENY_ARG)


def _memory_subdir(project_real):
    """项目目录下的 memory\\ 子层（放 MEMORY.md 与条目），realpath 后必须
    仍在项目目录之下（防符号链接指到别处）。"""
    return _resolve_under(project_real, "memory", DENY_NO_MEMDIR)


def _db_real(root, db_path=None):
    """数据库只允许 <根>\\db\\db.sqlite。db_path 给了就必须与之相同。"""
    want = os.path.realpath(os.path.join(root, "db", "db.sqlite"))
    if db_path is None:
        return want
    got = _norm_win_path(db_path)
    want_n = _norm_win_path(want)
    if not got or got != want_n:
        raise CtxDenied(DENY_ARG)
    return want


# ---------------------------------------------------------------- SQLite 只读


class _DbUnavailable(Exception):
    """库读不了（表列缺失/被锁/损坏）。收拢成可读错误，不外抛原始异常。"""


def _ro_connect(db_real):
    """只读打开（URI mode=ro、timeout=2）。"""
    uri = os.path.abspath(db_real).replace("\\", "/")
    if not uri.startswith("/"):
        uri = "/" + uri
    try:
        return sqlite3.connect("file:" + uri + "?mode=ro", uri=True,
                               timeout=2.0)
    except Exception:
        raise _DbUnavailable()


def _top_sessions(db_real, project_key, policy):
    """该项目的顶层会话（parent_id 为空、time_deleted 为空），按
    time_created 倒序，已按会话范围过滤。只取元数据列，带 LIMIT。
    「属于该项目」＝directory 规范化后等于项目键，或以 项目键+分隔符 开头。"""
    rows = []
    conn = _ro_connect(db_real)
    try:
        cur = conn.execute(
            "SELECT id, title, time_created, directory FROM session "
            "WHERE parent_id IS NULL AND time_deleted IS NULL "
            "ORDER BY time_created DESC LIMIT ?",
            (_MAX_SESSION_ROWS,))
        for sid, title, tcr, directory in cur.fetchall():
            dkey = _norm_win_path(directory or "")
            if not dkey:
                continue
            if dkey != project_key and not dkey.startswith(project_key + "\\"):
                continue
            if not _session_allowed(policy, project_key, str(sid)):
                continue
            rows.append({"id": str(sid), "title": title,
                         "time_created": tcr, "directory": directory})
    except sqlite3.Error:
        raise _DbUnavailable()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return rows


def _count_messages(db_real, session_ids):
    counts = {}
    ids = list(session_ids)[:_MAX_SESSION_ROWS]
    if not ids:
        return counts
    conn = _ro_connect(db_real)
    try:
        qmarks = ",".join("?" * len(ids))
        cur = conn.execute(
            "SELECT session_id, COUNT(*) FROM message "
            "WHERE session_id IN (%s) GROUP BY session_id" % qmarks, ids)
        for sid, n in cur.fetchall():
            counts[str(sid)] = int(n)
    except sqlite3.Error:
        raise _DbUnavailable()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return counts


def _fetch_dialogue(db_real, session_id):
    """该会话的文字对话原料：JOIN message/part，只解析 type=="text" 分片。
    倒序取 LIMIT 行再反转＝恒取**最新**的分片；行数达到上限说明还有更早的
    内容没读进来，clipped 为真。返回 ([{seq, role, text}], clipped)。
    reasoning / tool / timeline 等分片一律不读。"""
    messages = {}
    order = []
    conn = _ro_connect(db_real)
    try:
        cur = conn.execute(
            "SELECT m.sequence AS mseq, m.data AS mdata, "
            "p.sequence AS pseq, p.data AS pdata "
            "FROM message m JOIN part p ON p.message_id = m.id "
            "WHERE m.session_id = ? "
            "ORDER BY m.sequence DESC, p.sequence DESC LIMIT ?",
            (session_id, _MAX_JOIN_ROWS + 1))
        rows = cur.fetchall()
    except sqlite3.Error:
        raise _DbUnavailable()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    # 复核建议的精化：多取一行判断是否真的还有更早内容——恰好 _MAX_JOIN_ROWS
    # 个分片的完整会话不再被多报为 truncated（行数超过上限才算）。
    clipped = len(rows) > _MAX_JOIN_ROWS
    if clipped:
        rows = rows[:_MAX_JOIN_ROWS]   # 倒序取的：截掉最老的一行，保留最新
    rows.reverse()                          # 恢复时间正序后再聚合
    for mseq, mdata, _pseq, pdata in rows:
        key = (mseq,)
        if key not in messages:
            try:
                role = str(json.loads(mdata).get("role") or "")
            except Exception:
                role = ""
            messages[key] = {"seq": mseq, "role": role, "parts": []}
            order.append(key)
        try:
            pd = json.loads(pdata)
        except Exception:
            continue   # 解析不了的分片跳过，不抛
        if not isinstance(pd, dict) or pd.get("type") != "text":
            continue   # 只取 text 分片
        txt = pd.get("text")
        if isinstance(txt, str) and txt:
            messages[key]["parts"].append(txt)
    out = []
    for key in order:
        m = messages[key]
        text = "\n".join(m["parts"])
        if text:
            out.append({"seq": m["seq"], "role": m["role"], "text": text})
    return out, clipped


_ROLE_NAMES = {"user": "用户", "assistant": "助手"}


def _role_label(role):
    return _ROLE_NAMES.get(role, role or "?")   # 未知角色原样，空则 "?"


# ---------------------------------------------------------------- frontmatter
# 不依赖第三方 YAML 库（仓库现有依赖没有 PyYAML）。只认文件开头
# --- … --- 之间的 name: / description:，支持：裸值、首尾成对的单/双引号、
# 紧跟的缩进续行（空格拼接）、> / >- 折叠块与 | / |- 字面块的最简情形。
# 解析失败一律当没有 frontmatter，不抛异常。


_FM_BOUNDARY_RE = re.compile(r"^---\s*$")
_FM_KEY_RE = re.compile(r"^([A-Za-z0-9_\-]+)\s*:\s*(.*)$")
_FM_BLOCK_RE = re.compile(r"^[>|][+-]?$")


def _strip_quotes(v):
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        body = v[1:-1]
        if v[0] == "'":
            body = body.replace("''", "'")
        return body
    return v


def _parse_fm_block(block):
    """解析 frontmatter 块内的 name / description。失败抛给上层当没有。"""
    lines = block.split("\n")
    out = {}
    i = 0
    while i < len(lines):
        ln = lines[i].rstrip("\r")
        if not ln.strip() or ln.lstrip().startswith("#"):
            i += 1
            continue
        if ln[0].isspace():
            i += 1          # 孤立缩进行（不属于任何键）跳过
            continue
        m = _FM_KEY_RE.match(ln)
        if not m:
            i += 1
            continue
        key = m.group(1).lower()
        val = m.group(2).strip()
        if key not in ("name", "description"):
            i += 1
            while i < len(lines) and lines[i].strip() \
                    and lines[i][0].isspace():
                i += 1      # 跳过 metadata: 等键的缩进子块
            continue
        if _FM_BLOCK_RE.match(val):
            buf = []
            i += 1
            while i < len(lines):
                nxt = lines[i].rstrip("\r")
                if not nxt.strip() or nxt[0].isspace():
                    if nxt.strip():
                        buf.append(nxt.strip())
                    i += 1
                else:
                    break
            out[key] = _strip_quotes("\n".join(buf) if val.startswith("|")
                                     else " ".join(buf))
        else:
            buf = [val] if val else []
            i += 1
            while i < len(lines):
                nxt = lines[i].rstrip("\r")
                if nxt.strip() and nxt[0].isspace():
                    buf.append(nxt.strip())
                    i += 1
                else:
                    break
            out[key] = _strip_quotes(" ".join(buf))
    return out


def _parse_frontmatter(text):
    """返回 (meta dict, body)。文件开头没有闭合的 --- 块或解析失败 →
    ({}, 原文)。"""
    try:
        if text.startswith("\ufeff"):
            text = text[1:]
        lines = text.split("\n")
        if not lines or not _FM_BOUNDARY_RE.match(lines[0].rstrip("\r")):
            return {}, text
        for i in range(1, len(lines)):
            if _FM_BOUNDARY_RE.match(lines[i].rstrip("\r")):
                meta = _parse_fm_block("\n".join(lines[1:i]))
                body = "\n".join(lines[i + 1:])
                if body.startswith("\n"):
                    body = body[1:]
                return (meta if isinstance(meta, dict) else {}), body
        return {}, text      # 没有闭合的 --- → 当没有 frontmatter
    except Exception:
        return {}, text


# ---------------------------------------------------------------- 公开读


def list_projects(root, db_path=None, log_fn=None):
    """列项目（不读任何记忆或会话内容，供管理台列项目用，由调用方决定谁能
    调，故不走开关）。来源① memories\\projects\\* 的目录（名、条目数）；
    来源② 数据库里顶层会话（parent_id 为空、未删除）的 session.directory
    去重 → 推导记忆目录名去匹配。每项：
      {key, slug, workspace, mem_dir, mem_count, sessions}
    哈希规则只在 qq-bot 一个目录实测过：对不上推导的记忆目录照样列出
    （workspace=None、用目录名当键），不猜。数据库读不了时来源②降级跳过
    （log 记一条，不抛）。正常返回 list；根不可用抛 CtxDenied。"""
    _check_root(root)
    proot = _projects_root_real(root)
    db = _db_real(root, db_path)
    items = {}

    def _touch(name):
        if name in items:
            return items[name]
        slug = name.rpartition("-")[0] or name
        it = {"key": name, "slug": slug, "workspace": None, "mem_dir": name,
              "mem_count": 0, "sessions": 0}
        items[name] = it
        return it

    try:
        names = sorted(os.listdir(proot))
    except OSError:
        names = []
    for name in names:
        if not _MEM_DIR_RE.match(name):
            continue
        full = os.path.join(proot, name)
        if not os.path.isdir(full):
            continue
        # 防穿越：realpath 后必须仍在 projects 根之下
        try:
            real = os.path.realpath(full)
            if not real.startswith(proot + os.sep):
                continue
        except Exception:
            continue
        it = _touch(name)
        mem_dir = os.path.join(real, "memory")
        try:
            entries = [f for f in os.listdir(mem_dir)
                       if f.lower().endswith(".md")
                       and f.lower() != "memory.md"]
            it["mem_count"] = len(entries[:_MAX_ENTRIES])
        except OSError:
            pass

    # 来源②：数据库顶层会话的 directory 去重（只取元数据列；库读不了就
    # 降级为只列来源①，log 记一条，不抛）。counts 按项目键记顶层会话数。
    dirs = []
    counts = {}
    conn = None
    try:
        conn = _ro_connect(db)
    except _DbUnavailable:
        conn = None
    if conn is None:
        _log(log_fn, "list_projects db-unavailable")
    else:
        try:
            cur = conn.execute(
                "SELECT directory FROM session "
                "WHERE parent_id IS NULL AND time_deleted IS NULL "
                "AND directory IS NOT NULL "
                "ORDER BY time_created DESC LIMIT ?",
                (_MAX_SESSION_ROWS,))
            for (d,) in cur.fetchall():
                k = _norm_win_path(d or "")
                if not k:
                    continue
                counts[k] = counts.get(k, 0) + 1
                if k not in dirs:
                    dirs.append(k)
        except sqlite3.Error:
            _log(log_fn, "list_projects db-unavailable")
        finally:
            try:
                conn.close()
            except Exception:
                pass
    for k, n in counts.items():
        name = _mem_dir_name(k)
        it = items.get(name)
        if it is None:
            it = {"key": k, "slug": _slug_of(k), "workspace": k,
                  "mem_dir": name, "mem_count": 0, "sessions": n}
            items[name] = it
        else:
            # 推导匹配上了磁盘目录：key 改为项目键（管理台可直接拿去配置
            # zcode_ctx_projects），目录名形态只留给匹配不上的孤目录。
            it["key"] = k
            it["slug"] = _slug_of(k)
            it["workspace"] = k
            it["sessions"] = n
    out = sorted(items.values(), key=lambda x: x["key"])
    _log(log_fn, "list_projects ok projects=%d" % len(out))
    return out


def _need(policy, flag, fn_name, log_fn):
    """开关检查：关着立即拒（每次调用都重新判定，无缓存）。"""
    if not policy.get(flag):
        _log(log_fn, "deny %s: %s" % (fn_name, DENY_OFF))
        raise CtxDenied(DENY_OFF)


def _read_text_limited(path):
    """读文本（UTF-8、replace），单文件上限 _PER_FILE_LIMIT。"""
    with open(path, "rb") as f:
        raw = f.read(_PER_FILE_LIMIT)
    return raw.decode("utf-8", errors="replace")


def memory_index(cfg_getter, project, log_fn=None):
    """读项目记忆索引：MEMORY.md 中以 '- ' 开头的列表行，整行为单位按预算
    截断。返回 {"ok", "slug", "text", "lines", "truncated"}。
    拒绝：开关关 / 项目不在允许范围 / 参数非法 / 根不可用 / 项目没有记忆目录。"""
    policy = _policy_of(cfg_getter)
    _need(policy, "memory", "memory_index", log_fn)
    key = _resolve_project(policy, project)
    _check_root(policy["root"])
    mem_real = _resolve_mem_dir(policy["root"], key)
    path = os.path.join(_memory_subdir(mem_real), "MEMORY.md")
    lines = []
    truncated = False
    budget = policy["read_budget"]
    used = 0
    if os.path.isfile(path):
        try:
            raw_text = _read_text_limited(path)
        except OSError:
            # S6：读不了（权限/锁等）收拢为可读错误，不带路径不裸抛
            _log(log_fn, "deny memory_index: %s" % INDEX_ERR_TEXT)
            return {"ok": False, "error": INDEX_ERR_TEXT}
        for ln in raw_text.splitlines():
            if not ln.startswith("- "):
                continue
            cost = len(ln) + 1
            if used + cost > budget:
                truncated = True
                break
            lines.append(ln)
            used += cost
    slug = _slug_of(key)
    _log(log_fn, "memory_index ok slug=%s lines=%d truncated=%s"
         % (slug, len(lines), truncated))
    return {"ok": True, "slug": slug, "text": "\n".join(lines),
            "lines": len(lines), "truncated": truncated}


def _entry_files(project_real):
    """项目目录 memory\\ 子层下的条目文件（排除 MEMORY.md），按名排序，
    有上限。"""
    try:
        names = os.listdir(_memory_subdir(project_real))
    except Exception:
        return []
    out = []
    for n in sorted(names):
        if n.lower() == "memory.md" or not n.lower().endswith(".md"):
            continue
        if not _ENTRY_FILE_RE.match(n):
            continue
        out.append(n)
        if len(out) >= _MAX_ENTRIES:
            break
    return out


def memory_lookup(cfg_getter, project, query, log_fn=None):
    """按关键词在条目里找（文件名 stem、frontmatter name/description、正文
    都算；query 按空白拆词，全部词都命中才算，大小写不敏感）。返回
    [{"name", "description", "file", "score"}] 最多 20 条，不返回正文。
    score＝命中词的加权分（name/stem 每词 3、description 每词 2、正文每词
    1），供排序参考。"""
    policy = _policy_of(cfg_getter)
    _need(policy, "memory", "memory_lookup", log_fn)
    key = _resolve_project(policy, project)
    _check_root(policy["root"])
    if not isinstance(query, str) or not query.strip():
        raise CtxDenied(DENY_ARG)
    words = [w.lower() for w in query.split() if w.strip()]
    mem_real = _resolve_mem_dir(policy["root"], key)
    memory_dir = _memory_subdir(mem_real)
    hits = []
    for fname in _entry_files(mem_real):
        try:
            text = _read_text_limited(os.path.join(memory_dir, fname))
        except OSError:
            continue
        low = text.lower()
        stem = fname[:-3]
        meta, _body = _parse_frontmatter(text)
        name = str(meta.get("name") or stem)
        desc = str(meta.get("description") or "")
        hay = {"name": (name + " " + stem).lower(),
               "desc": desc.lower(), "body": low}
        score = 0
        for w in words:
            wscore = 0
            if w in hay["name"]:
                wscore += 3
            if w in hay["desc"]:
                wscore += 2
            if w in hay["body"]:
                wscore += 1
            if wscore == 0:
                score = 0     # 有一个词没命中就整条不算
                break
            score += wscore
        if score > 0:
            hits.append({"name": name, "description": desc, "file": fname,
                         "score": score})
    hits.sort(key=lambda h: (-h["score"], h["file"]))
    hits = hits[:20]
    _log(log_fn, "memory_lookup ok slug=%s hits=%d"
         % (_slug_of(key), len(hits)))
    return hits


def memory_read(cfg_getter, project, names, log_fn=None):
    """读指定条目的 frontmatter 描述＋正文，总量按预算截断（条目为单位，
    超预算停并标 truncated）；一次最多 5 条；文件名不在允许集合（白名单
    正则 + 该项目目录 realpath 之下）的拒绝。返回
    {"ok", "slug", "items": [{"file", "name", "description", "text"}],
     "chars", "truncated", "missing": [没读到的名字]}。"""
    policy = _policy_of(cfg_getter)
    _need(policy, "memory", "memory_read", log_fn)
    key = _resolve_project(policy, project)
    _check_root(policy["root"])
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list) or not names or len(names) > 5 \
            or any(not isinstance(n, str) for n in names):
        raise CtxDenied(DENY_ARG)
    budget = policy["read_budget"]
    mem_real = _resolve_mem_dir(policy["root"], key)
    items = []
    missing = []
    used = 0
    truncated = False
    for n in names:
        if truncated:
            break
        real = _resolve_entry_file(policy["root"], key, n)
        if not os.path.isfile(real):
            missing.append(n)
            continue
        try:
            text = _read_text_limited(real)
        except OSError:
            # S6：读不了（权限/锁等）当作没读到，进 missing，不裸抛不带路径
            missing.append(n)
            continue
        meta, body = _parse_frontmatter(text)
        chunk = {"file": n,
                 "name": str(meta.get("name") or n[:-3]),
                 "description": str(meta.get("description") or ""),
                 "text": body}
        cost = len(body) + len(chunk["description"]) + 16
        if used + cost > budget:
            truncated = True
            break
        items.append(chunk)
        used += cost
    slug = _slug_of(key)
    _log(log_fn, "memory_read ok slug=%s items=%d chars=%d truncated=%s"
         % (slug, len(items), used, truncated))
    return {"ok": True, "slug": slug, "items": items, "chars": used,
            "truncated": truncated, "missing": missing}


def sessions_list(cfg_getter, project, log_fn=None):
    """该项目的顶层会话（parent_id 为空、time_deleted 为空），按
    time_created 倒序；会话范围不是「全部」时只留范围内的。返回
    [{"id", "title", "time_created", "messages"}]（messages 用 COUNT(*)）。
    库读不了（表列缺失/被锁/损坏）返回 {"ok": False, "error": 可读错误}，
    不抛、不带原始异常文本。"""
    policy = _policy_of(cfg_getter)
    _need(policy, "sessions", "sessions_list", log_fn)
    key = _resolve_project(policy, project)
    _check_root(policy["root"])
    db = _db_real(policy["root"])
    try:
        rows = _top_sessions(db, key, policy)
        counts = _count_messages(db, [r["id"] for r in rows])
    except _DbUnavailable:
        _log(log_fn, "deny sessions_list: %s" % DB_ERR_TEXT)
        return {"ok": False, "error": DB_ERR_TEXT}
    out = [{"id": r["id"], "title": r["title"],
            "time_created": r["time_created"],
            "messages": counts.get(r["id"], 0)} for r in rows]
    _log(log_fn, "sessions_list ok slug=%s sessions=%d"
         % (_slug_of(key), len(out)))
    return out


def sessions_read(cfg_getter, project, session_id, tail=30, query="",
                  log_fn=None):
    """读该会话的文字对话：只取 type=="text" 分片，按消息顺序拼「角色：文字」。
    默认取最后 tail 条消息（1..200）；给了 query（非空白）就只取包含该词的
    消息（最多 50 条，query 大小写不敏感）。从最新往旧累计到预算为止，标
    truncated；text 按时间正序。session_id 必须在 sessions_list 的结果里。
    返回 {"ok", "session", "text", "messages", "truncated"}；库读不了返回
    {"ok": False, "error": 可读错误}。"""
    policy = _policy_of(cfg_getter)
    _need(policy, "sessions", "sessions_read", log_fn)
    key = _resolve_project(policy, project)
    _check_root(policy["root"])
    if not isinstance(session_id, str) or not session_id.strip():
        raise CtxDenied(DENY_ARG)
    if isinstance(tail, bool) or not isinstance(tail, int) or not \
            (1 <= tail <= 200):
        raise CtxDenied(DENY_ARG)
    if not isinstance(query, str):
        raise CtxDenied(DENY_ARG)
    db = _db_real(policy["root"])
    # session_id 必须在该项目可见列表里（含会话范围过滤）
    try:
        visible = _top_sessions(db, key, policy)
    except _DbUnavailable:
        _log(log_fn, "deny sessions_read: %s" % DB_ERR_TEXT)
        return {"ok": False, "error": DB_ERR_TEXT}
    ids = [r["id"] for r in visible]
    if session_id not in ids:
        raise CtxDenied(DENY_SESSION)
    try:
        dialogue, clipped = _fetch_dialogue(db, session_id)
    except _DbUnavailable:
        _log(log_fn, "deny sessions_read: %s" % DB_ERR_TEXT)
        return {"ok": False, "error": DB_ERR_TEXT}
    q = query.strip().lower()
    if q:
        picked = [m for m in dialogue if q in m["text"].lower()][-50:]
    else:
        picked = dialogue[-tail:]
    budget = policy["read_budget"]
    lines = []
    used = 0
    truncated = clipped   # 分片超过查询上限＝还有更早内容没读，如实标
    for m in reversed(picked):            # 从最新往旧累计
        line = "%s：%s" % (_role_label(m["role"]), m["text"])
        cost = len(line) + 1
        if used + cost > budget:
            truncated = True
            break
        lines.append(line)
        used += cost
    lines.reverse()                       # 恢复时间正序
    _log(log_fn, "sessions_read ok slug=%s messages=%d chars=%d "
         "truncated=%s" % (_slug_of(key), len(lines), used, truncated))
    return {"ok": True, "session": session_id, "text": "\n".join(lines),
            "messages": len(lines), "truncated": truncated}


def admin_sessions_list(cfg_getter, project, log_fn=None):
    """列该项目的顶层会话——**仅供管理台挑选会话范围用**（管理台端点
    /api/zcode-ctx/sessions 专用；主人得先挑会话才能开「读会话历史」，
    所以本函数不带 zcode_ctx_sessions 开关）。agent 与工具那条路永远不
    import / 不调用它（模块里唯一一个不带开关的列会话入口）。
    项目仍必须在允许清单里（zcode_ctx_projects），会话范围过滤不生效
    （列出全部，才能在「全部/指定」之间改选）。返回形状与 sessions_list
    相同：[{"id", "title", "time_created", "messages"}]（time_created 为
    13 位毫秒原值）。库读不了返回 {"ok": False, "error": 可读错误}，不抛。"""
    policy = _policy_of(cfg_getter)
    key = _resolve_project(policy, project)
    _check_root(policy["root"])
    db = _db_real(policy["root"])
    try:
        rows = _top_sessions(db, key, dict(policy, scope={}))
        counts = _count_messages(db, [r["id"] for r in rows])
    except _DbUnavailable:
        _log(log_fn, "deny admin_sessions_list: %s" % DB_ERR_TEXT)
        return {"ok": False, "error": DB_ERR_TEXT}
    out = [{"id": r["id"], "title": r["title"],
            "time_created": r["time_created"],
            "messages": counts.get(r["id"], 0)} for r in rows]
    _log(log_fn, "admin_sessions_list ok slug=%s sessions=%d"
         % (_slug_of(key), len(out)))
    return out


# ---------------------------------------------------------------- 写（只增不改）

# 控制字符：正文保留 \n 与 \t，其余 C0 与 DEL 去掉
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# 常见密钥形态（宁严勿松；命中整条拒绝，错误只说「内容疑似包含密钥」）。
# 已知的误伤（按「宁严勿松」接受，不要改松）：≥20 个字母的英文单词
# （internationalization）、20 位纯数字流水号、连字符分段的普通编号。
_SECRET_RES = (
    re.compile(r"[A-Za-z0-9]{20,}"),                       # ≥20 位字母数字串
    # 关键词 + [=:]（含中文冒号）+ ≥12 位非空白；关键词前只要求不是字母
    # 数字（下划线不算），好让 api_key= / xxx_token= 这类写法命中
    re.compile(r"(?i)(?<![A-Za-z0-9])(key|api_key|apikey|token|secret|"
               r"password|passwd|pwd|密码|密钥|令牌|口令)\s*[=:：]\s*\S{12,}"),
    re.compile(r"(?i)(?<![A-Za-z0-9])sk-[A-Za-z0-9]{16,}"),  # sk- 直接接密钥体
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),   # PEM 头
    re.compile(r"(?<![A-Za-z0-9])gh[posru]_[A-Za-z0-9]{20,}"),  # GitHub 风格
    re.compile(r"(?<![A-Za-z0-9])(AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"),
)

# 关键词命中后的值部允许空格分段（许可密钥/恢复码的常见排版，如
# 「license key: XXXXX XXXXX XXXXX XXXXX XXXXX」）：**只对值部**去空白并接
# 再比对长度，≥20 位字母数字算命中。不做全文并接——那会让任何 ≥20 个
# 字母的英文句子整条被拒（PP-3a 终报的取舍，复核终报建议的收口）。
_SECRET_KW = (r"(?i)(?<![A-Za-z0-9])(key|api_key|apikey|token|secret|"
              r"password|passwd|pwd|密码|密钥|令牌|口令)")
_SECRET_SPACED_VAL_RE = re.compile(
    _SECRET_KW + r"\s*[=:：]\s*([A-Za-z0-9][A-Za-z0-9\s]{19,})")


def _spaced_value_hit(text):
    for m in _SECRET_SPACED_VAL_RE.finditer(text):
        val = re.sub(r"[\s\-]", "", m.group(2))   # group(2)＝值部（group(1) 是关键词）
        if len(val) >= 20:
            return True
    return False


def _secret_like(text):
    for rx in _SECRET_RES:
        if rx.search(text):
            return True
    # 值部空格并接（见 _SECRET_SPACED_VAL_RE 注释）：只吃关键词命中的值部，
    # 不对全文做并接。已知的误伤面：关键词冒号后紧跟 ≥20 个字母的英文句子
    # （如「password: they moved the deadline quickly」）——宁严勿松方向接受。
    if _spaced_value_hit(text):
        return True
    # 连字符分段的字母数字串：去掉分隔符后 ≥20 位也算
    # （abcd-1234-abcd-1234-abcd-12）。
    for seg in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]{19,}", text):
        if len(seg.replace("-", "")) >= 20:
            return True
    return False


def _clean_body(text):
    """去控制字符（保留换行/制表）；行首 --- 改成 ----（防 frontmatter 混乱）。"""
    text = _CTRL_RE.sub("", text)
    text = re.sub(r"(?m)^---(?!-)", "----", text)
    return text


def _clean_line(text):
    """单行字段（name/description）：控制字符与换行、制表都压成空格。"""
    text = _CTRL_RE.sub("", text)
    return re.sub(r"[\r\n\t]+", " ", text).strip()


# Windows 保留设备名（大小写不敏感）：文件名 stem 撞上时加 -note 后缀避开
_RESERVED_DEVICE_RE = re.compile(
    r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])$", re.I)


def _kebab_slug(name):
    """name → kebab-case 文件名 slug；非 ASCII 或结果不合法时回退
    note-<yyyymmdd>-<短哈希>；撞 Windows 保留设备名加 -note 后缀。"""
    has_non_ascii = any(ord(c) > 127 for c in name)
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower())
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    if has_non_ascii or not slug or not re.fullmatch(r"[a-z0-9]([a-z0-9\-]{0,58}[a-z0-9])?", slug):
        day = datetime.now().strftime("%Y%m%d")
        h = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
        slug = "note-%s-%s" % (day, h)
    slug = slug[:60].strip("-") or "note"
    if _RESERVED_DEVICE_RE.match(slug):
        slug = slug + "-note"       # A2：con/nul/com1… 旧版 Windows 是设备
    return slug[:60]


def _atomic_write_bytes(path, data):
    """写临时文件 → os.replace（同目录，失败清临时）。"""
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".zcode_ctx-tmp-", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_bytes_safe(path):
    try:
        with open(path, "rb") as f:
            return f.read(_PER_FILE_LIMIT)
    except OSError:
        return None


def _load_stats(data_dir):
    """每日计数：{"date": "YYYY-MM-DD", "count": n}。文件缺失/损坏按 0。"""
    try:
        with open(os.path.join(data_dir, "zcode_ctx", "stats.json"),
                  "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("count"), int) \
                and not isinstance(d.get("count"), bool):
            return d
    except Exception:
        pass
    return {"date": "", "count": 0}


def _save_stats(data_dir, date, count):
    zdir = os.path.join(data_dir, "zcode_ctx")
    os.makedirs(zdir, exist_ok=True)
    _atomic_write_bytes(os.path.join(zdir, "stats.json"),
                        json.dumps({"date": date, "count": count},
                                   ensure_ascii=False, indent=1).encode("utf-8"))


def _backup_memory(root, project_key, data_dir):
    """把项目 MEMORY.md 复制到 <data_dir>\\zcode_ctx\\backups\\<项目键哈希>\\，
    只留最近 5 份。返回 (备份路径 or None)。"""
    mem_real = _resolve_mem_dir(root, project_key)
    src = os.path.join(_memory_subdir(mem_real), "MEMORY.md")
    if not os.path.isfile(src):
        return None
    bdir = os.path.join(data_dir, "zcode_ctx", "backups", _hash16(project_key))
    os.makedirs(bdir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dst = os.path.join(bdir, "MEMORY-%s.md" % stamp)
    data = _read_bytes_safe(src)
    if data is None:
        return None
    with open(dst, "wb") as f:
        f.write(data)
    olds = sorted(n for n in os.listdir(bdir)
                  if n.startswith("MEMORY-") and n.endswith(".md"))
    while len(olds) > 5:
        try:
            os.unlink(os.path.join(bdir, olds.pop(0)))
        except OSError:
            break
    return dst


def _quote_fm_value(v):
    """S4：值一律用单引号包裹（内部 ' 翻倍）——保证产出是合法 YAML 标量
    （{oops} 不会变 dict、yes 不会变 bool、日期不会变 date），与
    _parse_frontmatter 的 _strip_quotes 互逆。"""
    return "'" + v.replace("'", "''") + "'"


def memory_add(cfg_getter, project, is_owner_private, name, description,
               body, data_dir, log_fn=None):
    """往项目记忆追加一条（只增不改）。前置缺一即拒：zcode_ctx_write 开、
    项目在允许范围、is_owner_private 为真、项目已有记忆目录（不自动建）。
    内容约束：name≤60 / description≤200 / body≤zcode_ctx_write_max；去控制
    字符；行首 --- 改 ----；像密钥的内容整条拒收。文件名 kebab-case、已存在
    加 -2/-3，绝不覆盖；索引在 MEMORY.md 末尾追加一行（保持原换行风格，改前
    先备份、写前核对没被并发修改，重试一次仍不行就放弃）。每日上限按本地日期
    计数（<data_dir>\\zcode_ctx\\stats.json）。成功返回
    {"ok": True, "file", "index_line", "path"}；返回前回读新文件与索引最后一行
    核对，对不上算失败：删掉新建的条目文件、索引不动、返回
    {"ok": False, "error": ...}。策略拒绝抛 CtxDenied。"""
    policy = _policy_of(cfg_getter)
    _need(policy, "write", "memory_add", log_fn)
    key = _resolve_project(policy, project)
    if is_owner_private is not True:
        _log(log_fn, "deny memory_add: %s" % DENY_NOT_OWNER)
        raise CtxDenied(DENY_NOT_OWNER)
    _check_root(policy["root"])
    if not isinstance(data_dir, str) or not data_dir.strip():
        raise CtxDenied(DENY_ARG)
    # A3：备份与计数只能落在机器人自己的数据目录；data_dir 被误配到 ZCode
    # 根之内（规范化后前缀比较，带分隔符）时拒绝，免得污染 ZCode 目录树。
    dd_norm = _norm_win_path(data_dir)
    root_norm = _norm_win_path(policy["root"])
    if dd_norm and root_norm and (dd_norm == root_norm
                                  or dd_norm.startswith(root_norm + "\\")):
        _log(log_fn, "deny memory_add: %s" % DENY_DATA_DIR)
        raise CtxDenied(DENY_DATA_DIR)
    if not isinstance(name, str) or not isinstance(description, str) \
            or not isinstance(body, str):
        raise CtxDenied(DENY_ARG)
    name = _clean_line(name)
    description = _clean_line(description)
    body = _clean_body(body)
    if not name or not body:
        raise CtxDenied(DENY_ARG)
    if len(name) > 60 or len(description) > 200 \
            or len(body) > policy["write_max"]:
        _log(log_fn, "deny memory_add: %s" % DENY_TOO_LONG)
        raise CtxDenied(DENY_TOO_LONG)
    if _secret_like(name) or _secret_like(description) or _secret_like(body):
        _log(log_fn, "deny memory_add: %s" % DENY_SECRET)
        raise CtxDenied(DENY_SECRET)
    mem_real = _resolve_mem_dir(policy["root"], key)
    if not os.path.isdir(mem_real):
        _log(log_fn, "deny memory_add: %s" % DENY_NO_MEMDIR)
        raise CtxDenied(DENY_NO_MEMDIR)
    memory_dir = _memory_subdir(mem_real)   # 不存在即拒（不自动建）
    slug = _slug_of(key)

    today = datetime.now().strftime("%Y-%m-%d")
    stats = _load_stats(data_dir)
    if stats.get("date") == today and stats.get("count", 0) \
            >= policy["write_daily"]:
        _log(log_fn, "deny memory_add: %s" % DENY_DAILY)
        raise CtxDenied(DENY_DAILY)

    # 文件名：slug 已存在就加 -2、-3 …… 绝不覆盖
    base_name = _kebab_slug(name)
    # M1：条目文件独占创建（O_CREAT|O_EXCL）——选名与占用一步完成，别的
    # 进程在校验后、打开前抢先建了同名文件就换下一个名字，绝不覆盖。
    fname = None
    entry_fd = -1
    candidates = [base_name + ".md"] \
        + ["%s-%d.md" % (base_name, i) for i in range(2, 1000)]
    for candidate in candidates:
        try:
            entry_fd = os.open(os.path.join(memory_dir, candidate),
                               os.O_CREAT | os.O_EXCL | os.O_WRONLY
                               | getattr(os, "O_BINARY", 0))
            fname = candidate
            break
        except FileExistsError:
            continue
    if fname is None:
        _log(log_fn, "deny memory_add: %s" % DENY_ARG)
        raise CtxDenied(DENY_ARG)
    entry_path = os.path.join(memory_dir, fname)

    entry_text = (
        "---\n"
        "name: %s\n"
        "description: %s\n"
        "metadata:\n"
        "  type: project\n"
        "  node_type: memory\n"
        "  originSessionId: qq-bot\n"
        "---\n"
        "\n"
        "%s\n" % (_quote_fm_value(name), _quote_fm_value(description), body))
    entry_bytes = entry_text.encode("utf-8")

    index_line = "- [%s](%s) — %s（机器人记于 %s）" % (name, fname, description,
                                                       today)
    index_path = os.path.join(memory_dir, "MEMORY.md")
    old_bytes = _read_bytes_safe(index_path)
    if old_bytes is None:
        old_bytes = b""       # 还没有索引文件：新建（无可备份）
    # 写之前核对没被并发修改；「仍是没文件」与空基准视为一致；改过就以最新
    # 为基准重试一次，仍不行放弃
    for _attempt in range(2):
        cur = _read_bytes_safe(index_path)
        if cur == old_bytes or (cur is None and old_bytes == b""):
            break
        old_bytes = cur if cur is not None else b""
    else:
        _log(log_fn, "memory_add fail slug=%s reason=concurrent" % slug)
        return {"ok": False, "error": "索引正在被并发修改，放弃写入"}

    # 备份（在写入前，备的是追加前的原文件）
    try:
        _backup_memory(policy["root"], key, data_dir)
    except OSError:
        pass                  # 备份失败不阻断写入（索引本身还有临时文件保护）

    sep = "\r\n" if b"\r\n" in old_bytes else "\n"
    if old_bytes and not old_bytes.endswith(b"\n"):
        new_bytes = old_bytes + sep.encode("ascii") \
            + index_line.encode("utf-8") + sep.encode("ascii")
    else:
        new_bytes = old_bytes + index_line.encode("utf-8") \
            + sep.encode("ascii")

    # 先写条目（fd 已独占创建、无覆盖），再原子替换索引；索引没写成则删条目
    with os.fdopen(entry_fd, "wb") as f:
        f.write(entry_bytes)
    try:
        _atomic_write_bytes(index_path, new_bytes)
    except OSError:
        try:
            os.unlink(entry_path)
        except OSError:
            pass
        _log(log_fn, "memory_add fail slug=%s reason=index-write" % slug)
        return {"ok": False, "error": "索引写入失败"}

    # 回读核对：新条目内容一致、索引最后一非空行就是追加的那行
    ok_entry = _read_bytes_safe(entry_path) == entry_bytes
    idx_now = _read_bytes_safe(index_path)
    last_line = ""
    if idx_now:
        try:
            tail_lines = [x for x in
                          idx_now.decode("utf-8", errors="replace")
                          .strip().splitlines() if x.strip()]
            last_line = tail_lines[-1] if tail_lines else ""
        except Exception:
            last_line = "?"
    if (not ok_entry) or last_line != index_line:
        # A1：核对失败不留悬挂行——删新建条目，并把索引原子回滚到写前字节；
        # 两步各自如实报告（回滚前先确认索引仍是我们写完的那份，被并发
        # 修改过就不动它）。
        entry_gone = False
        try:
            os.unlink(entry_path)
            entry_gone = True
        except OSError:
            pass
        idx_cur = _read_bytes_safe(index_path)
        index_restored = False
        if idx_cur == new_bytes:
            try:
                _atomic_write_bytes(index_path, old_bytes)
                index_restored = True
            except OSError:
                pass
        detail = "条目%s、索引%s" % (
            "已删" if entry_gone else "未删成",
            "已回滚" if index_restored
            else ("已被并发修改，未回滚" if idx_cur != new_bytes
                  else "未回滚"))
        _log(log_fn, "memory_add fail slug=%s reason=verify" % slug)
        return {"ok": False, "error": "写入核对失败（%s）" % detail}

    # S7：每日计数是辅助数据，写失败不把一次成功的写入倒挂成异常
    try:
        _save_stats(data_dir, today, stats.get("count", 0) + 1
                    if stats.get("date") == today else 1)
    except OSError:
        _log(log_fn, "memory_add ok slug=%s stats-fail" % slug)
    _log(log_fn, "memory_add ok slug=%s file-added chars=%d"
         % (slug, len(body)))
    return {"ok": True, "file": fname, "index_line": index_line,
            "path": slug}
