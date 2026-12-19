# -*- coding: utf-8 -*-
"""冒烟：从备份恢复时不带回宿主相关设置（WP-33，2026-12-17 用户定）。

换机 / 重装后从备份恢复，备份里的端口、目录、协议框架、开机自启会让组件互连不上、
找错目录、旧机的自启与任务目录接管本机。现在恢复 app_config.json 时这 15 个键
（qq_common.HOST_SETTINGS；2026-12-18 用户定在原先 12 个之外再加外部协议端地址与
连接预设、ZCode 数据根）保留本机现值，其余键取备份里的值；同机恢复（值相同）时
与从前逐字节相同、不多弹一个字。

用例：
  R1  本机与备份的 ui_port 不同 → 恢复后仍是本机值；非宿主键取备份值
  R2  15 个键逐个「本机值 ≠ 备份值」→ 全部保持本机值；kept_host_keys 照 HOST_SETTINGS 的顺序
  R3  备份里缺某个宿主键 → 本机值还在
  R4  备份里的 app_config.json 损坏 / 不是对象 → 逐字节照备份恢复、kept_host_keys 为空
  R5  本机与备份完全相同、备份排版故意与 json.dumps 不同 → 逐字节照备份恢复（没有重新排版）
  R6  kept_host_keys 只列值不同或备份里没有的键
  R7  其它文件（文本 / 非 UTF-8 字节）照旧整文件恢复
  R8  响应形状：老键都在、新键是列表；清单里没有 app_config.json 时是空表
  R9  常量自检：恰好这 15 个键、无重复、都在 DEFAULT_CONFIG 里
  R10 备份里有而 DEFAULT_CONFIG 没登记的键 → 恢复后还在
  R11 页面脚本：三处文案与 kept_host_keys 的提示
  R12 清单不含 app_config.json（用户取消了「配置」组）→ 本机配置不动、新键是空表
  R13 app_config.json 没写进去（被占用）→ 记入 failed、新键是空表、本机文件原样
  R14 合并逻辑出岔子 → 这一项不恢复并记入 failed、本机配置原样、后面的文件照常恢复
  R15 备份里的值含不成对的代理转义、宿主键有差异 → 恢复照常完成（审查后的修订）
  R16 有文件没能恢复时提示里写出来并多留一会儿（审查后补的缺口）

全部离线：进程内直调 UiHandler，数据目录与备份目录都在一次性临时目录
qqbot_restorehk_iso_ 里（跑完删）；不起任何进程、不连任何端口；临时 app_config.json
里的端口全部现取并断言不等于生产端口。

用法：
  python BOT_REPORTS/_smoke_restore_host_keys.py [--scripts <被测 scripts 目录>]
                                                 [--base <基线 scripts 目录>] [--mutate M1..M14]
变异 --mutate M1..M14（逐个记被哪条断言抓住）。样例路径与端口号全是假的。
"""
import argparse
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="qqbot_restorehk_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测 scripts 目录（仓库当前版或任意导出/变异副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（git archive 导出副本）；给了才跑基线对照")
ap.add_argument("--mutate", default="", help="M1..M14：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

SCRIPTS = os.path.abspath(args.scripts)
sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_admin_ui as U  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码（页面脚本已抽到 assets/ui-page.js）

# qq_services 若因 import 链被带上，把启停函数全部打桩（一个真进程都不许拉）
_S = sys.modules.get("qq_services")


def _forbidden(*_a, **_k):
    raise AssertionError("冒烟不许调用组件启停函数")


if _S is not None:
    for _n in ("power_off", "power_on", "ensure_daemon", "ensure_agent", "ensure_ui",
               "ensure_all", "stop_daemon", "stop_agent", "stop_ui", "stop_all",
               "start_daemon", "start_agent", "start_ui", "_spawn",
               "stop_napcat", "stop_llonebot", "_wd_recover"):
        if hasattr(_S, _n):
            setattr(_S, _n, _forbidden)

# ------------------------------------------------- 硬性前置的自证（不碰启停）
_DATA_ABS = os.path.abspath(C.DATA_DIR)
assert "qq-bot-local" not in _DATA_ABS and ".zcode-qq-bot" not in _DATA_ABS, \
    "隔离失败：数据目录落在了生产目录 %s" % _DATA_ABS
_PROD_PORTS = (3001, 3002, 39763, 39764, 39765, 6099, 9880)
HOST_KEYS = ("ui_port", "daemon_port", "agent_admin_port", "napcat_ws_port",
             "llonebot_ws_port", "qqnt_dir", "llonebot_dir", "task_workspace",
             "backup_dir", "logs_dir", "autostart_with_windows", "protocol_backend",
             "onebot_ws_url", "onebot_ws_preset", "zcode_ctx_root")
NOTE_HOST = "本机设置保持现在的"      # 页面两处弹窗里的那一句
NOTE_TOAST = "保持本机现值，没有用备份里的"   # 恢复后提示里的那一句


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


_PORT_KEYS = ("ui_port", "daemon_port", "agent_admin_port", "napcat_ws_port", "llonebot_ws_port")
LOCAL_PORTS = {}
for _k in _PORT_KEYS:
    _p = _free_port()
    assert _p not in _PROD_PORTS and _p + 1 not in _PROD_PORTS, "隔离失败：现取到了生产端口"
    LOCAL_PORTS[_k] = _p

BK = os.path.join(_TMP, "backups")
NAME = "bk_host"
APP_CFG = str(C.APP_CONFIG_PATH)

_MISSING = object()


@contextlib.contextmanager
def patched(obj, **names):
    """临时替换模块属性（缺席属性用哨兵记录，退出时补删）。"""
    old = {k: getattr(obj, k, _MISSING) for k in names}
    for k, v in names.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is _MISSING:
                try:
                    delattr(obj, k)
                except AttributeError:
                    pass
            else:
                setattr(obj, k, v)


def ui_call(method, path, bodyq=None):
    """进程内直调 UiHandler（照 _smoke_uifix2 的写法），不打桩的回调全穿透。"""
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    raw = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    h.headers = {"Content-Length": str(len(raw))}
    h.rfile = io.BytesIO(raw)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


def local_cfg(**over):
    """本机的 app_config.json：端口全是现取的空闲端口，目录是假路径。"""
    cfg = {"ui_port": LOCAL_PORTS["ui_port"], "daemon_port": LOCAL_PORTS["daemon_port"],
           "agent_admin_port": LOCAL_PORTS["agent_admin_port"],
           "napcat_ws_port": LOCAL_PORTS["napcat_ws_port"],
           "llonebot_ws_port": LOCAL_PORTS["llonebot_ws_port"],
           "qqnt_dir": r"C:\fake\local\qq", "llonebot_dir": r"C:\fake\local\llo",
           "task_workspace": r"C:\fake\local\tasks", "logs_dir": r"C:\fake\local\logs",
           "autostart_with_windows": False, "protocol_backend": "napcat",
           "onebot_ws_url": "ws://192.0.2.20:3001", "onebot_ws_preset": "",
           "zcode_ctx_root": r"C:\fake\local\zcode",
           "close_action": "tray", "review_time": "03:30"}
    cfg.update(over)
    return cfg


def snap_cfg():
    """备份里的 app_config.json：15 个宿主键的值全都与本机不同，另带两个非宿主键的新值。"""
    return {"ui_port": LOCAL_PORTS["ui_port"] + 1, "daemon_port": LOCAL_PORTS["daemon_port"] + 1,
            "agent_admin_port": LOCAL_PORTS["agent_admin_port"] + 1,
            "napcat_ws_port": LOCAL_PORTS["napcat_ws_port"] + 1,
            "llonebot_ws_port": LOCAL_PORTS["llonebot_ws_port"] + 1,
            "qqnt_dir": r"D:\fake\snap\qq", "llonebot_dir": r"D:\fake\snap\llo",
            "task_workspace": r"D:\fake\snap\tasks", "logs_dir": r"D:\fake\snap\logs",
            "autostart_with_windows": True, "protocol_backend": "llonebot",
            "onebot_ws_url": "ws://192.0.2.10:3003", "onebot_ws_preset": "snowluma",
            "zcode_ctx_root": r"D:\fake\snap\zcode",
            "close_action": "exit_app", "review_time": "04:45"}


def write_local(cfg):
    with io.open(APP_CFG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def read_local_raw():
    with io.open(APP_CFG, "rb") as f:
        return f.read()


def read_local():
    return json.loads(read_local_raw().decode("utf-8"))


def dumps_crlf(obj, indent=2):
    # 备份文件按 Windows 惯例是 CRLF：恢复时读进来再去写出去，行尾原样回来
    return (json.dumps(obj, ensure_ascii=False, indent=indent, sort_keys=True) + "\n").replace("\n", "\r\n")


def make_backup(app_cfg_text=None, files=None):
    """重建备份目录；app_cfg_text 为 None＝备份里没有 app_config.json。"""
    shutil.rmtree(BK, ignore_errors=True)
    d = os.path.join(BK, NAME)
    os.makedirs(d)
    if app_cfg_text is not None:
        with io.open(os.path.join(d, "app_config.json"), "w", encoding="utf-8", newline="") as f:
            f.write(app_cfg_text)
    for fn, data in (files or {}).items():
        with io.open(os.path.join(d, fn), "wb") as f:
            f.write(data)
    return d


def restore():
    r = ui_call("do_POST", "/api/backup-restore", {"name": NAME})
    return r[0] if r else (0, {})


def src_text(fname):
    with io.open(os.path.join(SCRIPTS, fname), "r", encoding="utf-8") as f:
        return f.read().replace("\r\n", "\n")


# ---------------------------------------------------------------- R1
def t_r1(chk):
    write_local(local_cfg(backup_dir=BK))
    make_backup(dumps_crlf(snap_cfg()))
    code, body = restore()
    now = read_local()
    chk("R1a 本机与备份的 ui_port 不同 → 恢复后仍是本机值",
        code == 200 and now.get("ui_port") == LOCAL_PORTS["ui_port"], repr(now.get("ui_port")))
    chk("R1b 非宿主键取备份里的值（close_action、review_time）",
        now.get("close_action") == "exit_app" and now.get("review_time") == "04:45", repr(now))
    chk("R1c 响应里 kept_host_keys 是列表：值不同的 14 个＋备份里没有的 backup_dir，恰好这 15 个、顺序照常量表",
        isinstance(body.get("kept_host_keys"), list)
        and body.get("kept_host_keys") == list(HOST_KEYS)
        and list(getattr(C, "HOST_SETTINGS", ())) == list(HOST_KEYS),
        repr(body.get("kept_host_keys")))


# ---------------------------------------------------------------- R2
def t_r2(chk):
    write_local(local_cfg(backup_dir=BK))
    make_backup(dumps_crlf(snap_cfg()))
    code, body = restore()
    now = read_local()
    want = local_cfg(backup_dir=BK)
    bad = [k for k in HOST_KEYS if now.get(k) != want[k]]
    chk("R2 15 个键逐个「本机值 ≠ 备份值」→ 全部保持本机值", code == 200 and not bad, bad)
    chk("R2b kept_host_keys 恰好这 15 个、顺序照常量表",
        body.get("kept_host_keys") == list(HOST_KEYS), repr(body.get("kept_host_keys")))


# ---------------------------------------------------------------- R3
def t_r3(chk):
    write_local(local_cfg(backup_dir=BK, qqnt_dir=r"C:\fake\local\only_here"))
    snap = snap_cfg()
    del snap["qqnt_dir"]
    del snap["logs_dir"]
    make_backup(dumps_crlf(snap))
    code, body = restore()
    now = read_local()
    chk("R3 备份里缺宿主键 → 本机值还在（qqnt_dir、logs_dir）",
        code == 200 and now.get("qqnt_dir") == r"C:\fake\local\only_here"
        and now.get("logs_dir") == r"C:\fake\local\logs", repr((now.get("qqnt_dir"), now.get("logs_dir"))))
    chk("R3b 缺的键也列进 kept_host_keys",
        "qqnt_dir" in (body.get("kept_host_keys") or []) and "logs_dir" in (body.get("kept_host_keys") or []),
        repr(body.get("kept_host_keys")))


# ---------------------------------------------------------------- R4
def t_r4(chk):
    for label, raw in (("损坏的文本", b"{not json at all"), ("JSON 数组", b'[1, 2, 3]'), ("JSON 字符串", b'"x"')):
        write_local(local_cfg(backup_dir=BK))
        make_backup(raw.decode("ascii"))
        code, body = restore()
        chk("R4 备份里的 app_config.json 是%s → 逐字节照备份恢复、仍算恢复成功、新键为空表" % label,
            code == 200 and read_local_raw() == raw and "app_config.json" in body.get("restored", [])
            and body.get("kept_host_keys") == [],
            repr((code, read_local_raw()[:40], body.get("restored"), body.get("kept_host_keys"))))


# ---------------------------------------------------------------- R5
def t_r5(chk):
    same = local_cfg(backup_dir=BK)
    write_local(same)
    # 同机恢复的常态：值全同；备份排版故意与 json.dumps(indent=2) 不同（缩进 4、键序打乱）
    text4 = dumps_crlf(same, indent=4)
    make_backup(text4)
    code, body = restore()
    chk("R5 本机与备份相同时逐字节照备份恢复（没有重新排版）、新键为空表",
        code == 200 and read_local_raw().decode("utf-8") == text4 and body.get("kept_host_keys") == [],
        repr((code, len(read_local_raw()), len(text4), body.get("kept_host_keys"))))


# ---------------------------------------------------------------- R6
def t_r6(chk):
    write_local(local_cfg(backup_dir=BK))
    snap = snap_cfg()
    # 只留两个宿主键不同：ui_port 与 protocol_backend；其余与本机相同
    loc = local_cfg(backup_dir=BK)
    for k in HOST_KEYS:
        snap[k] = loc[k]
    snap["ui_port"] = LOCAL_PORTS["ui_port"] + 1
    snap["protocol_backend"] = "llonebot"
    make_backup(dumps_crlf(snap))
    code, body = restore()
    chk("R6 只有两个键不同 → kept_host_keys 恰好是这两个、顺序照常量表",
        body.get("kept_host_keys") == ["ui_port", "protocol_backend"], repr(body.get("kept_host_keys")))


# ---------------------------------------------------------------- R7 / R8
def t_r7(chk):
    write_local(local_cfg(backup_dir=BK))
    rc_text = '{"reply_mode": "chat"}\r\n'
    bin_data = b"\x00\x01\xff\xfe not utf8 \x80\x81"
    make_backup(dumps_crlf(snap_cfg()), {"reply_config.json": rc_text.encode("utf-8"),
                                        "stickers.json": bin_data})
    code, body = restore()
    with io.open(os.path.join(_TMP, "reply_config.json"), "rb") as f:
        got_rc = f.read()
    with io.open(os.path.join(_TMP, "stickers.json"), "rb") as f:
        got_bin = f.read()
    chk("R7 其它文件照旧整文件恢复（文本、非 UTF-8 字节）",
        got_rc == rc_text.encode("utf-8") and got_bin == bin_data
        and "reply_config.json" in body.get("restored", []) and "stickers.json" in body.get("restored", []),
        repr((got_rc, got_bin[:12], body.get("restored"))))


def t_r8(chk):
    write_local(local_cfg(backup_dir=BK))
    make_backup(dumps_crlf(snap_cfg()))
    code, body = restore()
    chk("R8 响应形状：ok / restored / failed / overlay / count 都在、kept_host_keys 是列表",
        code == 200 and body.get("ok") is True and isinstance(body.get("restored"), list)
        and isinstance(body.get("failed"), list) and isinstance(body.get("overlay"), list)
        and isinstance(body.get("count"), int) and isinstance(body.get("kept_host_keys"), list),
        repr(sorted(body)))


# ---------------------------------------------------------------- R9 / R10
def t_r9(chk):
    hs = getattr(C, "HOST_SETTINGS", None)
    chk("R9 常量自检：HOST_SETTINGS 恰好这 15 个键、无重复、都在 DEFAULT_CONFIG 里",
        isinstance(hs, (tuple, list)) and len(hs) == 15 and len(set(hs)) == 15
        and sorted(hs) == sorted(HOST_KEYS) and all(k in C.DEFAULT_CONFIG for k in hs), repr(hs))


def t_r10(chk):
    write_local(local_cfg(backup_dir=BK))
    snap = snap_cfg()
    snap["some_future_key"] = 7
    snap["another_unregistered"] = "x"
    make_backup(dumps_crlf(snap))
    code, body = restore()
    now = read_local()
    chk("R10 备份里有而 DEFAULT_CONFIG 没登记的键 → 恢复后还在",
        code == 200 and now.get("some_future_key") == 7 and now.get("another_unregistered") == "x"
        and "ui_port" in (body.get("kept_host_keys") or []),
        repr((now.get("some_future_key"), now.get("another_unregistered"))))


# ---------------------------------------------------------------- R11
def t_r11(chk):
    js = _ui_page.ui_source(SCRIPTS)  # WP-36：单文件形态（已归一 LF）
    chk("R11a 选择备份的弹窗补了「本机设置保持现在的」",
        js.count("（密钥不受影响）；端口、目录这类" + NOTE_HOST) == 1)
    chk("R11b 确认弹窗也补了这一句",
        js.count("（人设、记忆、配置、表情包索引等）；端口、目录这类" + NOTE_HOST) == 1)
    chk("R11c 恢复后的提示按 kept_host_keys 决定加不加那一句（为空时文案不变）",
        "(r.kept_host_keys||[]).length" in js and ("'；其中 '+nk+' 项本机设置（端口、目录这些）"
                                                   + NOTE_TOAST) in js
        and "toast('已恢复 '+r.count+' 个文件（配置已即时生效；建议重启 agent 确认）'+(nk?" in js)
    chk("R11d 文案里没有厂商名、没有案例",
        "智谱" not in js[js.find("async function restorePicker"):js.find("async function toggleDevCtrl")])
    fn = getattr(C, "restore_app_config_text", None)
    chk("R11e 纯函数 restore_app_config_text 存在：坏文本原样回、空表",
        callable(fn) and fn("{bad") == ("{bad", []) and fn("[1]") == ("[1]", []))


# ---------------------------------------------------------------- R12 / R13
def t_r12(chk):
    write_local(local_cfg(backup_dir=BK))
    make_backup(dumps_crlf(snap_cfg()), {"reply_config.json": b'{"reply_mode": "chat"}\r\n'})
    before = read_local_raw()
    real = C.backup_files_for

    def no_app(cfg):
        return [f for f in real(cfg) if f != "app_config.json"]

    with patched(U.C, backup_files_for=no_app):
        code, body = restore()
    chk("R12 清单不含 app_config.json → 本机配置一字不动、新键是空表",
        code == 200 and read_local_raw() == before and body.get("kept_host_keys") == [],
        repr((code, body.get("kept_host_keys"))))


def t_r13(chk):
    import pathlib
    write_local(local_cfg(backup_dir=BK))
    make_backup(dumps_crlf(snap_cfg()))
    before = read_local_raw()
    real_wt = pathlib.Path.write_text

    def busy(self, data, *a, **k):
        # 目标文件 app_config.json 与它的半截临时文件 app_config.json.restore.tmp
        _s = str(self)
        if _s.endswith("app_config.json") or ("app_config" in _s and _s.endswith(".restore.tmp")):
            raise PermissionError("冒烟：文件被占用")
        return real_wt(self, data, *a, **k)

    with patched(pathlib.Path, write_text=busy):
        code, body = restore()
    chk("R13 app_config.json 没写进去（被占用）→ 记入 failed、新键是空表、本机文件原样",
        code == 200 and "app_config.json" in body.get("failed", [])
        and body.get("kept_host_keys") == [] and "app_config.json" not in body.get("restored", [])
        and read_local_raw() == before,
        repr((body.get("failed"), body.get("restored"), body.get("kept_host_keys"))))
    chk("R13b 没留下半截的临时文件",
        not [n for n in os.listdir(_TMP) if ".restore." in n],
        repr([n for n in os.listdir(_TMP) if ".restore." in n]))


# ---------------------------------------------------------------- R14 合并出岔子
def t_r14(chk):
    write_local(local_cfg(backup_dir=BK))
    make_backup(dumps_crlf(snap_cfg()), {"reply_config.json": b'{"reply_mode": "chat"}\r\n',
                                        "stickers.json": b"\x00\x01\xff"})
    before = read_local_raw()

    def boom(_text):
        raise RuntimeError("冒烟：故意让合并出错")

    with patched(U.C, restore_app_config_text=boom):
        code, body = restore()
    chk("R14 合并出岔子 → app_config.json 记入 failed、本机配置原样、新键是空表",
        code == 200 and "app_config.json" in body.get("failed", [])
        and "app_config.json" not in body.get("restored", []) and read_local_raw() == before
        and body.get("kept_host_keys") == [],
        repr((body.get("failed"), body.get("restored"), body.get("kept_host_keys"))))
    chk("R14b 后面的文件照常恢复（没有半途而废）",
        "reply_config.json" in (body or {}).get("restored", [])
        and "stickers.json" in (body or {}).get("restored", []), repr(body.get("restored")))


# ---------------------------------------------------------------- R15 / R16 独立审查后的修订
def t_r15(chk):
    # 独立审查的应修 W1：备份里的值含不成对的代理转义（\ud800 这类，只有外部来源 / 手工构造的
    # 备份里才可能有）且宿主键有差异时，ensure_ascii=False 的合并文本编不成 UTF-8——原先写盘
    # 抛编码错误、恢复接口没有兜底，整个恢复中断（改动前同一份备份能恢复成功）
    write_local(local_cfg(backup_dir=BK))
    raw = dumps_crlf(snap_cfg()).replace(
        '"close_action": "exit_app"', '"weird_key": "\\ud800",\r\n  "close_action": "exit_app"')
    assert "\\ud800" in raw           # 备份文件本身是合法 UTF-8（转义是六个 ASCII 字符）
    make_backup(raw, {"reply_config.json": b'{"reply_mode": "chat"}\r\n'})
    code, body = restore()
    now = read_local()
    with io.open(APP_CFG, "rb") as f:
        disk = f.read()
    chk("R15 备份里有不成对的代理转义、宿主键有差异 → 恢复照常完成、宿主键保持本机值、那个值原样留着",
        code == 200 and "app_config.json" in body.get("restored", [])
        and body.get("kept_host_keys") == list(HOST_KEYS)
        and now.get("ui_port") == LOCAL_PORTS["ui_port"] and now.get("weird_key") == "\ud800"
        and "app_config.json" not in body.get("failed", []),
        repr((code, body.get("restored"), body.get("failed"), now.get("ui_port"))))
    chk("R15b 写到磁盘的是合法 UTF-8、读得回同样的值、没留半截临时文件",
        json.loads(disk.decode("utf-8")).get("weird_key") == "\ud800"
        and not [n for n in os.listdir(_TMP) if ".restore." in n],
        repr([n for n in os.listdir(_TMP) if ".restore." in n]))
    chk("R15c 后面的文件照常恢复", "reply_config.json" in body.get("restored", []),
        repr(body.get("restored")))


def t_r16(chk):
    # 「记入失败清单」要对用户可见：原先有文件没能恢复时，页面只报恢复成功的个数
    js = _ui_page.ui_source(SCRIPTS)  # WP-36：单文件形态（已归一 LF）
    i16 = js.find("const nf=(r.failed||[]).length")
    chk("R16 恢复后有文件没能恢复时提示里写出来（没有失败时文案与从前相同）",
        i16 > 0 and "'；有 '+nf+' 个文件没能恢复：'+(r.failed||[]).slice(0,5).join('、')" in js[i16:]
        and "!nf,nf?8000:2600);" in js[i16:i16 + 900])
    chk("R16b 提示函数的时长参数默认仍是 2600（别处的提示一个不受影响）",
        "function toast(m,ok=true,ms=2600)" in js and "t.style.display='none',ms)}" in js)


CASES = [t_r1, t_r2, t_r3, t_r4, t_r5, t_r6, t_r7, t_r8, t_r9, t_r10, t_r11, t_r12, t_r13,
         t_r14, t_r15, t_r16]


def run_suite():
    results = []

    def chk(name, cond, extra=""):
        results.append((name, bool(cond), str(extra)))

    for fn in CASES:
        try:
            fn(chk)
        except Exception as e:  # 单个用例崩了不拖垮整套
            chk("%s 用例执行抛异常" % fn.__name__, False, repr(e)[:300])
    return results


def run_child(scripts_dir, timeout=300):
    r = subprocess.run([sys.executable, os.path.abspath(__file__),
                        "--scripts", scripts_dir],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout, env=os.environ.copy())
    passes, fails = 0, []
    for ln in (r.stdout or "").splitlines():
        if ln.startswith("PASS "):
            passes += 1
        elif ln.startswith("FAIL ") or ln.startswith("FAIL[base] "):
            fails.append(ln[5:])
    return passes, fails, (r.stdout or ""), (r.stderr or "")


MUTATIONS = {
    # 不合并、整文件覆盖 → R1 / R2 红
    "M1": {"files": [("qq_admin_ui.py",
                      "                if os.path.basename(rel) == \"app_config.json\":\n",
                      "                if False and os.path.basename(rel) == \"app_config.json\":  # MUT M1\n")],
           "expect": ["R1a", "R2"]},
    # HOST_SETTINGS 少一个键（开机自启）→ R2 / R9 红
    "M2": {"files": [("qq_common.py",
                      "                 \"backup_dir\", \"logs_dir\", \"autostart_with_windows\", \"protocol_backend\",\n",
                      "                 \"backup_dir\", \"logs_dir\", \"protocol_backend\",  # MUT M2\n")],
           "expect": ["R2", "R9"]},
    # 备份里缺的宿主键不保留（本机那个键跟着没了）→ R3 红
    "M3": {"files": [("qq_common.py",
                      "        if k not in snap or snap[k] != local:\n"
                      "            kept.append(k)\n",
                      "        if k in snap and snap[k] != local:  # MUT M3\n"
                      "            kept.append(k)\n")],
           "expect": ["R3"]},
    # kept 列全部 15 个（值相同的也列、也重新排版）→ R5 / R6 红
    "M4": {"files": [("qq_common.py",
                      "        if k not in snap or snap[k] != local:\n"
                      "            kept.append(k)\n"
                      "    if not kept:\n"
                      "        return snap_text, []\n",
                      "        if True:  # MUT M4\n"
                      "            kept.append(k)\n"
                      "    if not kept:\n"
                      "        return snap_text, []\n")],
           "expect": ["R5", "R6"]},
    # 损坏文本也去解析（纯函数抛异常）→ 端点那边兜底成「这一项不恢复」，R4 红；
    # 纯函数自己的 R11e 也红
    "M5": {"files": [("qq_common.py",
                      "    try:\n"
                      "        snap = json.loads(snap_text)\n"
                      "    except (TypeError, ValueError):\n"
                      "        return snap_text, []\n",
                      "    snap = json.loads(snap_text)  # MUT M5\n")],
           "expect": ["R4", "t_r11"]},
    # 值相同也重新排版 → R5 红
    "M6": {"files": [("qq_common.py",
                      "    if not kept:\n"
                      "        return snap_text, []\n"
                      "    merged = dict(snap)\n",
                      "    merged = dict(snap)  # MUT M6\n")],
           "expect": ["R5"]},
    # 备份里没登记的键被丢掉 → R10 红
    "M7": {"files": [("qq_common.py",
                      "    merged = dict(snap)\n"
                      "    for k in kept:\n",
                      "    merged = {k2: v for k2, v in snap.items() if k2 in DEFAULT_CONFIG}  # MUT M7\n"
                      "    for k in kept:\n")],
           "expect": ["R10"]},
    # 选择备份的弹窗没补那一句 → R11a 红（WP-36 起这句话在 assets/ui-page.js 里）
    "M8": {"files": [("../assets/ui-page.js",
                      "（密钥不受影响）；端口、目录这类" + NOTE_HOST + "。目录：",
                      "（密钥不受影响）。目录：")],
           "expect": ["R11a"]},
    # 没写进去也报告「保留了哪些」→ R13 红
    "M9": {"files": [("qq_admin_ui.py",
                      "                kept = []\n"
                      "                try:\n"
                      "                    dst.parent.mkdir(parents=True, exist_ok=True)\n",
                      "                kept = []\n"
                      "                kept_keys = [\"ui_port\"]  # MUT M9\n"
                      "                try:\n"
                      "                    dst.parent.mkdir(parents=True, exist_ok=True)\n")],
           "expect": ["R13"]},
    # 合并出岔子时不兜底（异常冒出去，后面的文件都不恢复了）→ t_r14 红
    "M10": {"files": [("qq_admin_ui.py",
                       "                    try:\n"
                       "                        text, kept = C.restore_app_config_text(text)\n"
                       "                    except Exception:\n"
                       "                        missing.append(rel)\n"
                       "                        continue\n",
                       "                    text, kept = C.restore_app_config_text(text)  # MUT M10\n")],
            "expect": ["t_r14"]},
    # 2026-12-18 用户定加的三个键里漏掉 ZCode 数据根 → R2 / R9 红
    "M11": {"files": [("qq_common.py",
                       "                 \"onebot_ws_url\", \"onebot_ws_preset\", \"zcode_ctx_root\")\n",
                       "                 \"onebot_ws_url\", \"onebot_ws_preset\")  # MUT M11\n")],
            "expect": ["R2", "R9"]},
    # 审查后的修订：合并文本编不成 UTF-8 时不改用全转义排版（写盘抛错、整个恢复中断）→ t_r15 红
    "M12": {"files": [("qq_common.py",
                       "        text.encode(\"utf-8\")\n",
                       "        pass  # MUT M12\n")],
            "expect": ["t_r15"]},
    # 有文件没能恢复时提示里不说 → R16 红（WP-36 起这段在 assets/ui-page.js 里）
    "M13": {"files": [("../assets/ui-page.js",
                       "+(nf?'；有 '+nf+' 个文件没能恢复：'+(r.failed||[]).slice(0,5).join('、')+(nf>5?' 等':''):'')",
                       "")],
            "expect": ["R16"]},
    # 失败时不标红、不久留（与成功提示同样对待）→ R16 红
    "M14": {"files": [("../assets/ui-page.js",
                       ",!nf,nf?8000:2600);\n",
                       ");\n")],
            "expect": ["R16"]},
}


def main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 %s）" % (args.mutate, ",".join(sorted(MUTATIONS))))
            return 2
        root = os.path.join(_TMP, "mut_%s" % args.mutate)
        dst = os.path.join(root, "scripts")
        shutil.copytree(SCRIPTS, dst, ignore=shutil.ignore_patterns("__pycache__"))
        # WP-36 起页面脚本在 scripts 的上一级 assets/ui-page.js：变异它的条目
        # （文件名写成 ../assets/ui-page.js）要把它一起带进副本；被测子进程经
        # _ui_page.ui_source 取「单文件形态」。搬移前的 scripts 旁边没有这个
        # 文件——不带，子进程那边原样读 .py（内联脚本还在）。
        page_js = os.path.join(os.path.dirname(SCRIPTS), "assets", "ui-page.js")
        if os.path.isfile(page_js):
            dst_js = os.path.normpath(os.path.join(dst, "../assets/ui-page.js"))
            os.makedirs(os.path.dirname(dst_js), exist_ok=True)
            shutil.copyfile(page_js, dst_js)
        for fname, old, new in mut["files"]:
            p = os.path.normpath(os.path.join(dst, fname))
            with io.open(p, "r", encoding="utf-8") as f:
                s = f.read().replace("\r\n", "\n")
            n = s.count(old)
            if n != 1:
                print("FAIL 变异%s 应用失败：锚点在 %s 里出现 %d 次（要求恰好 1 次）"
                      % (args.mutate, fname, n))
                return 2
            s = s.replace(old, new, 1)
            with io.open(p, "w", encoding="utf-8", newline="") as f:
                f.write(s)
            if not fname.endswith(".py"):
                continue    # 页面脚本不做 Python 语法核对
            import ast as _ast
            try:
                _ast.parse(s, filename=fname)
            except SyntaxError as ex:
                print("FAIL 变异%s 应用后语法不通：%s 第 %s 行 %s"
                      % (args.mutate, fname, ex.lineno, ex.msg))
                return 2
        try:
            passes, fails, _out, err = run_child(dst)
        except subprocess.TimeoutExpired:
            print("FAIL 变异%s 子进程超时" % args.mutate)
            return 2
        if not passes and not fails:
            print("FAIL 变异%s 子进程没产出断言行：%s" % (args.mutate, err[-300:]))
            return 2
        red_ids = {f.split(" ", 1)[0] for f in fails}
        caught = [e for e in mut["expect"] if any(x == e or x.startswith(e)
                                                  for x in red_ids)]
        missed = [e for e in mut["expect"] if e not in caught]
        print("REDLIST 变异%s：%s" % (args.mutate, "；".join(fails)[:600]))
        if missed:
            print("FAIL 变异%s 逃逸：%s（红条数=%d）"
                  % (args.mutate, "，".join(missed), len(fails)))
            return 1
        print("PASS 变异%s 被捕获（%s）；红条数=%d"
              % (args.mutate, "，".join(caught), len(fails)))
        return 0

    results = run_suite()
    passed, fails = 0, []
    for name, cond, extra in results:
        print(("PASS " if cond else "FAIL ") + name
              + ((" | " + extra[:300]) if (extra and not cond) else ""))
        if cond:
            passed += 1
        else:
            fails.append(name)
    if args.base:
        try:
            bpass, bfails, _bout, berr = run_child(args.base)
        except subprocess.TimeoutExpired:
            print("FAIL 基线子进程超时")
            bpass, bfails = 0, ["基线子进程超时"]
        if not bpass and not bfails:
            print("FAIL 基线子进程没产出断言行：%s" % berr[-300:])
            bfails = ["基线子进程没产出断言行"]
        for f in bfails:
            print("FAIL[base] %.200s" % f)
        print("SUMMARY 基线(旧代码)：红 %d 条 / 共 %d 条；新代码：PASS %d / FAIL %d"
              % (len(bfails), len(bfails) + bpass, passed, len(fails)))
    else:
        print("SUMMARY PASS %d / FAIL %d" % (passed, len(fails)))
    return 0 if not fails else 1


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        import logging as _logging
        for _lg in [_logging.getLogger()] + list(
                _logging.Logger.manager.loggerDict.values()):
            for _h in list(getattr(_lg, "handlers", []) or []):
                try:
                    _h.close()
                except Exception:
                    pass
                try:
                    _lg.removeHandler(_h)
                except Exception:
                    pass
        shutil.rmtree(_TMP, ignore_errors=True)
    sys.exit(code)
