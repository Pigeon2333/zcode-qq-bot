# -*- coding: utf-8 -*-
"""冒烟：SnowLuma 连接预设（WP-29；只做「连接预设」，不做应用内管理；离线验证）。

钉住的不变量（派单第三、四、五节）：
  - 默认（预设＝通用）时接口与行为与从前一致：DEFAULT_CONFIG 新键默认空串；
    GET /api/backends 恰好多 external_preset 一个键；不带 preset 的请求不碰
    已存预设；非法 preset 走「全存或全不存」（地址/富媒体/令牌一样不动）。
  - /api/external-ws-save：preset 归一化（去空白转小写）只认 ""/snowluma；
    校验在写令牌之前；应答多回 preset（存下的值）。
  - /api/backend-switch 外部分支：preset 与 url/media_mode 同做法（以请求体
    为准、切换时一并存下）；非法值在停组件之前拒绝（power_off 一次都不调，
    启停函数全部打桩）；其它后端忽略 body 里的 preset。
  - 页面：连接预设下拉初值取 /api/backends 的 external_preset；extPresetChange
    只做预填（地址为空才填 ws://127.0.0.1:3003）、显隐说明块、标脏；
    extSave / __beSwitch('external_ws') 请求体带 preset；说明文字与派单 4.1
    逐字相同（<br> 当换行）。
  - 状态页：预设 snowluma 时外部卡片多「连接预设 SnowLuma」一行；通用时
    不出现该行（--base 时整页逐字节对照）。
  - 协议事实（离线钉住）：WSClient 用 Authorization: Bearer <令牌> 握手；
    对服务端每 0.2s 的 ping 回 pong、连接保持；令牌不对 401 且
    ws_error_phrase 给得出原因短语。
  - 动作名：从 qq_daemon.py 源码提取（四种写法）逐个对 SnowLuma 支持清单；
    清单外仅限 download_file / upload_private_file（调研清单未含的两个文件
    传输动作，如实记录——见 WP29_final.md 待裁决）。

用法（照 _smoke_quote_at.py / _smoke_external_ws_ui.py）：
  python BOT_REPORTS/_smoke_snowluma_preset.py
      [--scripts <被测 scripts 目录>] [--base <基线 scripts 目录>] [--mutate M1..M8]
  --base：对基线（git archive 导出的 e3b431e scripts 目录）另起子进程跑同一套
  断言（应当红），红条数与编号原样转发；基线页面对照 + P8 两边相同另跑。
  --mutate：在被测目录的临时副本上用「全文唯一锚点 → 替换」改坏一处实现再跑
  子进程，按 FAIL 行第一个词核对预期名单（M6 改 qq_daemon.py 副本、M8 改本
  冒烟自己的副本）。

隔离与硬性前置（照 _smoke_external_ws_ui.py）：
  - QQBOT_DATA_DIR 在 import 被测模块前指到一次性目录（名字带 qqbot_w29_iso_）；
  - S.power_off / S.power_on 打桩成记录器，S.ensure_* / _spawn / stop_* /
    start_* 打桩成一调用就抛错的记录器——一个真进程都不拉；
  - 配置端口一律现取空闲端口，逐个断言不等于 3001/3002/39763/39764/39765；
  - import 被测模块后、跑任何用例前断言 C.DATA_DIR 不在生产目录下；
  - 唯一的网络是本进程内 127.0.0.1 现取端口上的 WebSocket 假服务端；不连外网、
  不下载不安装不导入任何第三方程序包、不启停任何协议端进程。
页面脚本在 node 沙箱里跑（JS 文本运行时落到一次性临时目录再跑；node 不在时
打一行 FAIL，不静默跳过）。逐字节对照只有带 --base 才跑；不带基线时另有
静态断言守同一批不变量。
"""
import argparse
import base64
import difflib
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测的 scripts 目录（仓库当前版或任意导出副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（git archive 导出副本）；给了才另起子进程对照")
ap.add_argument("--mutate", default="",
                help="M1..M8：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

sys.dont_write_bytecode = True
SCRIPTS = os.path.abspath(args.scripts)
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 数据目录隔离（必须在 import 被测模块前生效：DATA_DIR 等常量在 import 时定死）
_TMP = tempfile.mkdtemp(prefix="qqbot_w29_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_services as S  # noqa: E402
import qq_admin_ui as U  # noqa: E402
import qq_daemon as D  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

PROD_PORTS = {3001, 3002, 39763, 39764, 39765}
PROD_DIRS = (r"C:\Users\HP\.zcode-qq-bot", r"D:\ZCode\qq-bot-local")

fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    print(("PASS " if cond else "FAIL ") + name
          + ((" | " + str(extra)[:400]) if (extra and not cond) else ""))
    if cond:
        n_pass += 1
    else:
        fails.append(name)
    return cond


def guarded(caseid, fn):
    """单个用例抛异常记一条 FAIL，不拖垮整套（旧代码没有新函数名时走这里）。"""
    try:
        fn()
    except Exception as e:
        chk("%s-error 用例执行抛异常" % caseid, False, repr(e)[:200])


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    assert p not in PROD_PORTS, "现取端口撞上生产端口 %d" % p
    return p


def set_main():
    C.DATA_DIR = _TMP
    C.DATA_ROOT = pathlib.Path(_TMP)


def fresh(name):
    d = os.path.join(_TMP, name)
    os.makedirs(d, exist_ok=True)
    C.DATA_DIR = d
    C.DATA_ROOT = pathlib.Path(d)
    return d


def base_cfg(**extra):
    cfg = {"daemon_port": free_port(),
           "agent_admin_port": free_port(),
           "ui_port": free_port(),
           "napcat_ws_port": free_port()}
    cfg.update(extra)
    return cfg


def ui_call(method, path, bodyq=None, headers=None):
    """进程内直调 UiHandler（照 _smoke_external_ws_ui.py 的写法），不打桩的
    回调全穿透。"""
    h = U.UiHandler.__new__(U.UiHandler)
    h.path = path
    data = json.dumps(bodyq).encode("utf-8") if bodyq is not None else b""
    hh = {"Content-Length": str(len(data))}
    if headers:
        hh.update(headers)
    h.headers = hh
    h.rfile = io.BytesIO(data)
    replies = []
    h._reply = lambda code, obj: replies.append((code, obj))
    h._authed = lambda u, q: True
    getattr(h, method)()
    return replies


def ws_token_path():
    return pathlib.Path(C.DATA_DIR) / "ws_token"


def read_ws_token():
    try:
        return ws_token_path().read_text(encoding="utf-8")
    except OSError:
        return None


def disk_cfg():
    """读磁盘上的 app_config.json（save/load 都走 import 时定死的
    APP_CONFIG_PATH＝隔离根目录，fresh() 子目录只影响 C.DATA_ROOT 的令牌等）"""
    try:
        return json.loads(pathlib.Path(C.APP_CONFIG_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ---------------- 硬性前置：启停函数一律打桩 ----------------

class StopRec:
    """power_off / power_on 打桩成记录器：只记录，绝不碰任何进程。"""
    def __init__(self, label):
        self.label = label
        self.calls = []

    def __call__(self, *a, **k):
        self.calls.append((a, k))
        return []

    def clear(self):
        self.calls = []


class NoCall:
    """ensure_* / start_* / stop_* / _spawn 打桩：记录后直接抛 OSError，
    谁真的走到它谁就把用例弄红——一个真进程都不许拉。"""
    def __init__(self, label):
        self.label = label
        self.calls = []

    def __call__(self, *a, **k):
        self.calls.append((a, k))
        raise OSError("冒烟桩：禁止真实调用 %s（不是真进程）" % self.label)


_POWEROFF = StopRec("power_off")
_POWERON = StopRec("power_on")
_STUBBED = {}


def install_stubs():
    old = {}
    for name, rec in (("power_off", _POWEROFF), ("power_on", _POWERON),
                      ("ensure_daemon", NoCall("ensure_daemon")),
                      ("ensure_agent", NoCall("ensure_agent")),
                      ("ensure_ui", NoCall("ensure_ui")),
                      ("_spawn", NoCall("_spawn")),
                      ("stop_napcat", NoCall("stop_napcat")),
                      ("stop_llonebot", NoCall("stop_llonebot")),
                      ("stop_ui", NoCall("stop_ui")),
                      ("stop_agent", NoCall("stop_agent")),
                      ("stop_daemon", NoCall("stop_daemon")),
                      ("start_napcat", NoCall("start_napcat")),
                      ("start_llonebot", NoCall("start_llonebot"))):
        old[name] = getattr(S, name, None)
        setattr(S, name, rec)
        _STUBBED[name] = rec
    return old


def restore_stubs(old):
    for name, fn in old.items():
        if fn is None:
            try:
                delattr(S, name)
            except AttributeError:
                pass
        else:
            setattr(S, name, fn)


def run_node(js_path, input_path, timeout=240):
    return subprocess.run(["node", str(js_path), str(input_path)],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


# ---------------- 派单 4.1 的说明文字（用户可见文案，逐字对照基准） ----------------

NOTE_TEXT = ("它是独立程序，需要你自己下载、解压、运行；本应用不提供安装包，"
             "也不会替你启动或停止它。首次使用请在它自己的管理页里阅读并同意它的"
             "许可与隐私条款。\n"
             "① 先打开 QQ 并登录机器人账号，再启动它（QQ 登录在 QQ 自己的窗口里"
             "完成，它这边不用扫码）。\n"
             "② 在它的设置里把 WebSocket 服务端口设为 3003（它出厂用的是 3001，"
             "与 NapCat 相同），再把它的访问令牌填到下面（它默认已经生成了一个；"
             "只有绑定在本机回环地址上的节点才允许不设）。\n"
             "③ 点「测试连接」，成功后回到上方点「切换」。\n"
             "注意：同一个 QQ 同时挂两个框架（比如它和 NapCat）能不能用，"
             "没有官方说法——切换前先在另一个 QQ 上试，或先停掉当前框架。"
             "本接入只做过离线验证，未经真机验证。")

BACKENDS_GENERIC = None   # P1 里捕获：通用形态的 /api/backends 应答（喂页面沙箱）
BACKENDS_SNOWLUMA = None  # P2 里捕获：存了 snowluma 后的 /api/backends 应答
PG = {"fatal": "run_suite 还没跑页面沙箱"}  # run_suite 里填充（--base 对照要用）

# ---------------- P1：默认形态 ----------------


def case_p1():
    global BACKENDS_GENERIC
    set_main()
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9000/ws"))
    r = ui_call("do_GET", "/api/backends")
    ok = bool(r) and r[0][0] == 200 and isinstance(r[0][1], dict)
    chk("P1-backends-get 200 且是 dict", ok, repr(r)[:200])
    if ok:
        b = r[0][1]
        chk("P1-backends 默认形态 external_preset 为空串",
            b.get("external_preset") == "", repr(b.get("external_preset")))
        BACKENDS_GENERIC = b
    chk("P1-key DEFAULT_CONFIG 里有 onebot_ws_preset 且为空串",
        "onebot_ws_preset" in C.DEFAULT_CONFIG
        and C.DEFAULT_CONFIG.get("onebot_ws_preset") == "",
        repr(C.DEFAULT_CONFIG.get("onebot_ws_preset")))
    # 读方向的兜底：配置被手工改成怪值时，/api/backends 只回两个值之一——
    # 大小写与首尾空白（含全角空格）认成 snowluma，数字、布尔、null、列表
    # 一律回空串
    for i, (raw, want) in enumerate(((" SNOWLUMA ", "snowluma"),
                                     ("SnowLuma\u3000", "snowluma"),
                                     (1, ""), (True, ""), (None, ""),
                                     ([], ""))):
        C.save_app_config(base_cfg(protocol_backend="napcat",
                                   onebot_ws_url="ws://203.0.113.7:9000",
                                   onebot_ws_preset=raw))
        rr = ui_call("do_GET", "/api/backends")
        got = (rr[0][1].get("external_preset")
               if (rr and isinstance(rr[0][1], dict)) else None)
        chk("P1-read-%d 配置里的预设是 %s 时 external_preset 回 %r"
            % (i, repr(raw), want), got == want, repr(got))
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9000",
                               onebot_ws_preset=""))


# ---------------- P2：/api/external-ws-save ----------------


def case_p2():
    global BACKENDS_SNOWLUMA
    # a) preset=snowluma：存下、读回、应答带、GET /api/backends 回
    fresh("p2a")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://10.0.0.1:1",
                               onebot_media_mode="auto"))
    r = ui_call("do_POST", "/api/external-ws-save",
                {"url": "ws://203.0.113.7:9000", "media_mode": "base64",
                 "preset": "snowluma"})
    ok = bool(r) and r[0][0] == 200 and r[0][1].get("ok") is True
    chk("P2-save-ok 带 preset=snowluma 保存成功", ok, repr(r)[:240])
    if ok:
        chk("P2-save-resp 应答带回存下的 preset",
            r[0][1].get("preset") == "snowluma", repr(r[0][1]))
        cfg = disk_cfg()
        chk("P2-save-disk 磁盘 onebot_ws_preset=snowluma（从磁盘读回）",
            cfg.get("onebot_ws_preset") == "snowluma",
            repr(cfg.get("onebot_ws_preset")))
        b = ui_call("do_GET", "/api/backends")[0][1]
        chk("P2-save-backends GET /api/backends 回 snowluma",
            b.get("external_preset") == "snowluma", repr(b.get("external_preset")))
        BACKENDS_SNOWLUMA = b
    # b) 归一化：去首尾空白转小写
    fresh("p2b")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://10.0.0.1:2"))
    r = ui_call("do_POST", "/api/external-ws-save",
                {"url": "ws://203.0.113.7:9001", "preset": " SnowLuma "})
    cfg = disk_cfg()
    chk("P2-norm-ok 「 SnowLuma 」归一成 snowluma 存下",
        bool(r) and r[0][1].get("ok") is True
        and cfg.get("onebot_ws_preset") == "snowluma",
        (repr(r)[:160], repr(cfg.get("onebot_ws_preset"))))
    # c) 非法值：全存或全不存——地址、富媒体、令牌一样不动。setup 用
    # external_ws 后端＋预置令牌文件：令牌有资格被写，这条「全不存」才是
    # 真被 preset 校验拦住的（napcat 后端会先被令牌规则拦，碰巧也不存）
    fresh("p2c")
    C.save_app_config(base_cfg(protocol_backend="external_ws",
                               onebot_ws_url="ws://10.0.0.1:3",
                               onebot_media_mode="file"))
    ws_token_path().write_text("keep-p2c", encoding="utf-8")
    r = ui_call("do_POST", "/api/external-ws-save",
                {"url": "ws://203.0.113.7:9002", "token": "tk-p2c",
                 "media_mode": "base64", "preset": "nope"})
    chk("P2-bad-ok 拒绝且是那句文案",
        bool(r) and r[0][1].get("ok") is False
        and r[0][1].get("error") == "连接预设只能是 通用 / SnowLuma",
        repr(r)[:240])
    cfg = disk_cfg()
    chk("P2-bad-nosave 地址、富媒体方式、令牌一样都没被改",
        cfg.get("onebot_ws_url") == "ws://10.0.0.1:3"
        and cfg.get("onebot_media_mode") == "file"
        and read_ws_token() == "keep-p2c",
        repr((cfg.get("onebot_ws_url"), cfg.get("onebot_media_mode"),
              read_ws_token())))
    # d) 不带 preset：已存的预设不动
    fresh("p2d")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://10.0.0.1:4"))
    ui_call("do_POST", "/api/external-ws-save",
            {"url": "ws://203.0.113.7:9003", "preset": "snowluma"})
    r2 = ui_call("do_POST", "/api/external-ws-save",
                 {"url": "ws://203.0.113.7:9004"})
    cfg = disk_cfg()
    chk("P2-absent-keep 请求体不带 preset 时已存预设不动",
        bool(r2) and r2[0][1].get("ok") is True
        and cfg.get("onebot_ws_preset") == "snowluma",
        (repr(r2)[:120], repr(cfg.get("onebot_ws_preset"))))
    chk("P2-absent-resp 不带 preset 时应答仍回现值",
        bool(r2) and r2[0][1].get("preset") == "snowluma",
        repr(r2[0][1].get("preset") if r2 else None))


# ---------------- P3：/api/backend-switch 外部分支 ----------------


def case_p3():
    # a) 带 preset：一并存下；次序 power_off → 存配置 → power_on（无写令牌一步）
    fresh("p3a")
    # setup 显式把预设清回空串：save_app_config 是合并式、落盘位置是共享的
    # app_config.json（fresh() 只换令牌等文件所在的子目录），不清会带上前面
    # 用例留下的 snowluma——那样下面 P3-snow-disk 就成了恒真断言
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9000",
                               onebot_ws_preset=""))
    chk("P3-snow-pre 切换前磁盘预设是空串（前提，不然下面那条恒真）",
        disk_cfg().get("onebot_ws_preset") == "",
        repr(disk_cfg().get("onebot_ws_preset")))
    _POWEROFF.clear()
    _POWERON.clear()
    events = []
    orig_save = C.save_app_config

    def rec_save(c):
        orig_save(c)
        events.append("save")

    C.save_app_config = rec_save
    try:
        r = ui_call("do_POST", "/api/backend-switch",
                    {"backend": "external_ws", "url": "ws://192.0.2.9:9300",
                     "preset": "snowluma"})
    finally:
        C.save_app_config = orig_save
    chk("P3-snow-ok 带合法 preset 切换成功",
        bool(r) and r[0][1].get("ok") is True, repr(r)[:200])
    chk("P3-snow-order 次序 power_off → 存配置 → power_on",
        len(_POWEROFF.calls) == 1 and len(_POWERON.calls) == 1
        and events == ["save"], repr(events))
    cfg = disk_cfg()
    chk("P3-snow-disk 预设随切换一并存下",
        cfg.get("protocol_backend") == "external_ws"
        and cfg.get("onebot_ws_preset") == "snowluma",
        repr((cfg.get("protocol_backend"), cfg.get("onebot_ws_preset"))))
    # b) 不带 preset：已存的预设不动
    fresh("p3b")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9001",
                               onebot_ws_preset="snowluma"))
    _POWEROFF.clear()
    _POWERON.clear()
    r = ui_call("do_POST", "/api/backend-switch",
                {"backend": "external_ws", "url": "ws://192.0.2.9:9301"})
    cfg = disk_cfg()
    chk("P3-absent-keep 不带 preset 时已存预设不动",
        bool(r) and r[0][1].get("ok") is True
        and cfg.get("onebot_ws_preset") == "snowluma",
        (repr(r)[:120], repr(cfg.get("onebot_ws_preset"))))
    # c) 非法 preset：在停组件之前拒绝，配置一字不改
    fresh("p3c")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9002",
                               onebot_ws_preset="snowluma"))
    _POWEROFF.clear()
    _POWERON.clear()
    r = ui_call("do_POST", "/api/backend-switch",
                {"backend": "external_ws", "url": "ws://192.0.2.9:9302",
                 "preset": "nope"})
    chk("P3-bad-ok 非法 preset 拒绝且是那句文案",
        bool(r) and r[0][0] == 400 and r[0][1].get("ok") is False
        and r[0][1].get("error") == "连接预设只能是 通用 / SnowLuma",
        repr(r)[:240])
    chk("P3-bad-nostop 没有走到停组件那一步（power_off / power_on 零调用）",
        len(_POWEROFF.calls) == 0 and len(_POWERON.calls) == 0,
        "%d/%d" % (len(_POWEROFF.calls), len(_POWERON.calls)))
    cfg = disk_cfg()
    chk("P3-bad-cfg 配置一字未改（后端、预设、地址全原样）",
        cfg.get("protocol_backend") == "napcat"
        and cfg.get("onebot_ws_preset") == "snowluma"
        and cfg.get("onebot_ws_url") == "ws://203.0.113.7:9002",
        repr((cfg.get("protocol_backend"), cfg.get("onebot_ws_preset"))))
    chk("P3-nospawn 全程没碰 _spawn", len(_STUBBED["_spawn"].calls) == 0, "")
    # d) 其它后端带 preset：忽略（不存、原次序不变）。setup 显式把预设清回
    # 空串——save_app_config 是合并式，不清会带上一个用例留下的 snowluma
    fresh("p3d")
    C.save_app_config(base_cfg(protocol_backend="napcat",
                               onebot_ws_url="ws://203.0.113.7:9003",
                               onebot_ws_preset=""))
    _POWEROFF.clear()
    _POWERON.clear()
    orig_inst = S.llonebot_installed
    S.llonebot_installed = lambda cfg: True
    try:
        r = ui_call("do_POST", "/api/backend-switch",
                    {"backend": "llonebot", "preset": "snowluma"})
    finally:
        S.llonebot_installed = orig_inst
    cfg = disk_cfg()
    chk("P3-llob-ignore 其它后端忽略 body 里的 preset（不存、次序不变）",
        bool(r) and r[0][1].get("ok") is True
        and cfg.get("onebot_ws_preset", "") == ""
        and len(_POWEROFF.calls) == 1 and len(_POWERON.calls) == 1,
        repr((cfg.get("onebot_ws_preset"), len(_POWEROFF.calls))))


# ---------------- 页面脚本（node 沙箱） ----------------

SRC_PATH = pathlib.Path(SCRIPTS) / "qq_admin_ui.py"


def page_script():
    # WP-36：工作区那份是「外链标签」形态，经 _ui_page 取单文件形态再抠
    m = re.search(r"<script>(.*?)</script>",
                  _ui_page.ui_source(str(SCRIPTS)), re.S)
    if not m:
        raise SystemExit("页面脚本里找不到 <script> 块")
    return m.group(1)


def grab_line(script, pattern):
    m = re.search(pattern, script, re.M)
    if not m:
        raise SystemExit("页面脚本里找不到：%s" % pattern)
    return m.group(0)


def grab_block(script, start_pat, end_pat):
    a = re.search(start_pat, script, re.M)
    b = re.search(end_pat, script, re.M)
    if not a or not b or b.start() < a.start():
        raise SystemExit("区块定位失败：%s" % start_pat)
    return script[a.start():b.start()].rstrip() + "\n"


HARNESS = r"""
const input = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
const els = {};
const KNOWN = ['exturl','exttok','extmedia','exttokstate','extsavebtn',
  'extpreset','extpnote','nctoken','nchint'];
let focusedId = null;
const log = { api: [], dlg: [], toasts: [] };
let FIX = {};
function mkEl(id){
  return { id: id, value: '', textContent: '', innerHTML: '', disabled: false,
    style: {},
    focusCalls: 0,
    focus: function(){ focusedId = id; this.focusCalls++; },
    setSelectionRange: function(){},
    classList: { add: function(){}, remove: function(){} } };
}
const view = { html: '',
  set innerHTML(v){ this.html = String(v);
    for (const id of KNOWN){
      if (this.html.indexOf('id="' + id + '"') >= 0){
        if (!els[id]) els[id] = mkEl(id);
      } else delete els[id]; }
    if (this.html.indexOf('id="extsavebtn" disabled') >= 0 && els.extsavebtn)
      els.extsavebtn.disabled = true;
    for (const sid of ['extpreset','extmedia']){
      if (!els[sid]) continue;
      const m = this.html.match(new RegExp('<select id="' + sid + '"[^>]*>([\\s\\S]*?)</select>'));
      if (!m) continue;
      const om = m[1].match(/<option value="([^"]*)" selected>/);
      els[sid].value = om ? om[1] : '';
    } },
  get innerHTML(){ return this.html; } };
const sandbox = {
  TAB: 'status',
  UI_TOKEN: 'tk',
  window: {},
  localStorage: { setItem: function(){}, getItem: function(){ return null } },
  document: {
    getElementById: function(id){ return els[id] || null; },
    querySelector: function(){ return null; },
    querySelectorAll: function(){ return []; },
    addEventListener: function(){},
    get activeElement(){ return focusedId ? (els[focusedId] || null) : null; },
  },
  navigator: { clipboard: { writeText: function(){ return Promise.resolve(); } } },
  location: { search: '' },
  $: function(sel){ if (sel === '#view') return view;
    return (sel && sel.charAt(0) === '#') ? { textContent: '', style: {} } : null; },
  api: function(p, opts){
    log.api.push({ path: p, opts: opts ? JSON.parse(JSON.stringify(opts)) : null });
    return Promise.resolve(JSON.parse(JSON.stringify(FIX[p] || {}))); },
  pwApi: function(p, fb){ return sandbox.api(p).catch(function(){ return fb; }); },
  dlgConfirm: function(o){ log.dlg.push(o); return Promise.resolve(true); },
  toast: function(m, ok){ log.toasts.push(String(m)); },
  dirtyOn: function(el, btnId){
    if (el && el.classList) el.classList.add('dirty');
    const b = els[btnId] || null; if (b) b.disabled = false; },
  setInterval: function(){ return 0; },
  clearInterval: function(){},
  setTimeout: function(){ return 0; },
};
const names = Object.keys(sandbox);
const mod = new Function(...names, input.helpers + '\n' + input.code +
  '\nreturn { vBackend: typeof vBackend==="function"?vBackend:null,' +
  ' vStatus: typeof vStatus==="function"?vStatus:null,' +
  ' __beSwitch: typeof __beSwitch==="function"?__beSwitch:null,' +
  ' extSave: typeof extSave==="function"?extSave:null,' +
  ' extPresetChange: typeof extPresetChange==="function"?extPresetChange:null };')
  (...Object.values(sandbox));
const out = { note: '' };
function noteHtml(h){
  const m = h.match(/id="extpnote"[^>]*>([\s\S]*?)<\/div>/);
  return m ? m[1] : '';
}
function baseFix(){
  return {
    '/api/daemon-status': { ok: true, ws_connected: true,
      login: { nickname: 'n', user_id: '1' }, stats: {} },
    '/api/agent-status': { ok: true, ready: true, current_model: 'm',
      processed: 1, errors: 0, paused: false },
    '/api/power/status': { running: false, steps: [], failed: false, final: '' },
    '/api/app-config': { bot_qq: '123' },
    '/api/watchdog': { enabled: false, events: [] },
    '/api/app-info': {},
    '/api/qq-compat': { level: 'ok' },
    '/api/reply-config': {},
    '/api/keys': { keys: [{ id: 'k' }] },
    '/api/backends': input.be_default || {},
    '/api/napcat-login-info': { ok: true, token: 'nc-tok', webui_up: true, ws_ready: true },
    '/api/external-ws-save': { ok: true, token_set: false, url: '', preset: '' },
    '/api/backend-switch': { ok: true },
  };
}
function resetLog(){ log.api.length = 0; log.dlg.length = 0; log.toasts.length = 0; }
function snap(){ return JSON.parse(JSON.stringify(log.api)); }
function postsOf(snapArr, path){
  const c = (snapArr || []).filter(function(x){ return x.path === path; });
  return c.length ? JSON.parse((c[0].opts || {}).body || '{}') : {};
}
async function renderBackend(fix){
  for (const k of Object.keys(els)) delete els[k];
  FIX = Object.assign(baseFix(), fix ? { '/api/backends': fix } : {});
  sandbox.TAB = 'backend';
  await mod.vBackend(); return view.html;
}
async function renderStatus(fix){
  for (const k of Object.keys(els)) delete els[k];
  FIX = Object.assign(baseFix(), fix ? { '/api/backends': fix } : {});
  sandbox.TAB = 'status';
  await mod.vStatus(); return view.html;
}
async function each(name, fn){
  try { out[name] = await fn(); }
  catch (e) { out[name] = { error: String(e && e.stack || e) }; }
}
(async () => {
  await each('be_default', async () => {
    const h = await renderBackend(input.be_default);
    out.note = noteHtml(h); return h; });
  await each('be_snowluma', async () => await renderBackend(input.be_snowluma));
  await each('st_default', async () => await renderStatus(input.st_default));
  await each('st_snowluma', async () => await renderStatus(input.st_snowluma));
  await each('pc', async () => {
    const res = {};
    await renderBackend(input.be_default);
    els.extpreset.value = 'snowluma'; els.exturl.value = '';
    await mod.extPresetChange();
    res.prefill_empty = { url: els.exturl.value, note: els.extpnote.style.display,
      saveDisabled: els.extsavebtn.disabled };
    await renderBackend(input.be_default);
    els.extpreset.value = 'snowluma'; els.exturl.value = 'ws://192.0.2.9:9200';
    await mod.extPresetChange();
    res.prefill_keep = { url: els.exturl.value, note: els.extpnote.style.display };
    els.extpreset.value = '';
    await mod.extPresetChange();
    res.back = { url: els.exturl.value, note: els.extpnote.style.display };
    return res; });
  await each('save', async () => {
    const res = {};
    await renderBackend(input.be_snowluma);
    els.exturl.value = 'ws://192.0.2.9:9200'; els.exttok.value = ' tk2 ';
    els.extmedia.value = 'base64';
    resetLog();
    await mod.extSave();
    res.snowluma = { body: postsOf(snap(), '/api/external-ws-save') };
    await renderBackend(input.be_default);
    els.exturl.value = 'ws://192.0.2.9:9200'; els.exttok.value = '';
    resetLog();
    await mod.extSave();
    res.generic = { body: postsOf(snap(), '/api/external-ws-save') };
    return res; });
  await each('sw', async () => {
    const res = {};
    await renderBackend(input.be_snowluma);
    els.exturl.value = 'ws://203.0.113.7:9000'; els.extmedia.value = 'base64';
    els.exttok.value = '';
    resetLog();
    await mod.__beSwitch('external_ws');
    res.snowluma = { body: postsOf(snap(), '/api/backend-switch') };
    await renderBackend(input.be_default);
    els.exturl.value = 'ws://203.0.113.7:9000'; els.extmedia.value = 'auto';
    els.exttok.value = '';
    resetLog();
    await mod.__beSwitch('external_ws');
    res.generic = { body: postsOf(snap(), '/api/backend-switch') };
    return res; });
  process.stdout.write(JSON.stringify(out));
})().catch(e => { process.stdout.write(JSON.stringify({ fatal: String(e && e.stack || e) })); });
"""


def page_input():
    """页面沙箱的输入：框架管理页用真实 /api/backends 应答（napcat 当前）；
    状态页的外部卡片只在 current=external_ws 下渲染，用同值换 current 的变体。"""
    gen = BACKENDS_GENERIC or {}
    snow = BACKENDS_SNOWLUMA or {}
    return {"helpers": "", "code": "",   # 由 run_page_child 填充
            "be_default": gen, "be_snowluma": snow,
            "st_default": dict(gen, current="external_ws"),
            "st_snowluma": dict(snow, current="external_ws")}


def run_page_child(timeout=240):
    """对当前被测 scripts 目录跑页面沙箱，回 (out dict, stderr)。"""
    work = pathlib.Path(_TMP) / ("uipage_%d" % int(time.time() * 1000))
    work.mkdir(parents=True, exist_ok=True)
    script = page_script()
    helpers = "\n".join(grab_line(script, p) for p in (
        r"^const TITLES=\{.*\};?$", r"^function esc\(s\)\{.*\}$",
        r"^function head\(sub\)\{.*\}$"))
    code = grab_block(script, r"^let _bootTimer=null;$",
                      r"^async function vPersonas\(\)\{")
    jf = work / "w29_harness.js"
    jf.write_text(HARNESS, encoding="utf-8")
    inp = work / "w29_input.json"
    pi = page_input()
    pi["helpers"] = helpers
    pi["code"] = code
    inp.write_text(json.dumps(pi, ensure_ascii=False), encoding="utf-8")
    r = run_node(jf, inp, timeout=timeout)
    shutil.rmtree(str(work), ignore_errors=True)
    if r.returncode != 0:
        return {"fatal": (r.stderr or "")[:800]}, r.stderr or ""
    try:
        return json.loads(r.stdout), r.stderr or ""
    except ValueError:
        return {"fatal": ("no json: " + r.stdout[:300])}, r.stderr or ""


def run_page_child_at(scripts_dir, timeout=240):
    """对指定 scripts 目录只跑页面沙箱（同一份 harness、同一份输入）。"""
    work = pathlib.Path(_TMP) / ("uipage_base_%d" % int(time.time() * 1000))
    work.mkdir(parents=True, exist_ok=True)
    script = _ui_page.ui_source(str(scripts_dir))  # WP-36：单文件形态再抠
    m = re.search(r"<script>(.*?)</script>", script, re.S)
    ps = m.group(1) if m else ""
    helpers = "\n".join(grab_line(ps, p) for p in (
        r"^const TITLES=\{.*\};?$", r"^function esc\(s\)\{.*\}$",
        r"^function head\(sub\)\{.*\}$")) if ps else ""
    code = grab_block(ps, r"^let _bootTimer=null;$",
                      r"^async function vPersonas\(\)\{") if ps else ""
    jf = work / "w29_harness.js"
    jf.write_text(HARNESS, encoding="utf-8")
    inp = work / "w29_input.json"
    pi = page_input()
    pi["helpers"] = helpers
    pi["code"] = code
    inp.write_text(json.dumps(pi, ensure_ascii=False), encoding="utf-8")
    r = run_node(jf, inp, timeout=timeout)
    shutil.rmtree(str(work), ignore_errors=True)
    if r.returncode != 0:
        return {"fatal": (r.stderr or "")[:800]}
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"fatal": ("no json: " + r.stdout[:300])}


def insertion_diff(new, old):
    """假设 new 是在 old 里插入了一块：回 (是否纯插入, 插入块)。与
    _smoke_external_ws_ui.py 同款 difflib 判定：只许 equal / insert——
    首尾公共前后缀的近似算法在插入块尾部与插入点后原有文本同形时会过匹配
    （新说明块后面紧跟着与从前相同的「地址」行）。"""
    sm = difflib.SequenceMatcher(None, old, new, autojunk=False)
    inserted = []
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if tag != "insert":
            return False, ""
        inserted.append(new[j1:j2])
    return True, "".join(inserted)


# ---------------- P4：页面行为（extPresetChange / extSave / __beSwitch） ----------------


def case_p4(pg):
    if pg.get("fatal"):
        chk("P4 页面沙箱能跑起来", False, str(pg["fatal"])[:500])
        return
    chk("P4 页面沙箱能跑起来", True)
    be_def = pg.get("be_default") or ""
    be_snow = pg.get("be_snowluma") or ""
    # P1 的页面部分：下拉两选项、默认选「通用」；说明块隐藏
    m = re.search(r'<select id="extpreset"[^>]*>([\s\S]*?)</select>', be_def)
    opts = re.findall(r'<option value="([^"]*)"( selected)?>',
                      m.group(1)) if m else []
    chk("P1-select 下拉两选项（通用/SnowLuma）且默认选「通用」",
        opts == [("", " selected"), ("snowluma", "")], repr(opts))
    chk("P1-note-hidden 默认形态说明块藏在页面里（display:none）",
        'id="extpnote" style="display:none' in be_def, "")
    chk("P4-snow-select 选了 snowluma 时选中 SnowLuma、说明块不隐藏",
        '<option value="snowluma" selected>' in be_snow
        and 'id="extpnote"' in be_snow
        and 'id="extpnote" style="display:none' not in be_snow, "")
    # extPresetChange 的三件事
    pc = pg.get("pc") or {}
    if isinstance(pc.get("prefill_empty"), dict) and "error" not in pc:
        pe = pc["prefill_empty"]
        chk("P4-prefill-empty 选 SnowLuma 且地址为空：预填 ws://127.0.0.1:3003",
            pe.get("url") == "ws://127.0.0.1:3003", repr(pe))
        chk("P4-note-show 说明块出现（display 清空）", pe.get("note") == "",
            repr(pe.get("note")))
        chk("P4-save-btn 保存按钮变为可点", pe.get("saveDisabled") is False,
            repr(pe))
    else:
        chk("P4-prefill-empty 用例执行异常", False, repr(pc)[:200])
    pk = pc.get("prefill_keep") or {}
    chk("P4-prefill-keep 地址已有值时不覆盖", pk.get("url") == "ws://192.0.2.9:9200",
        repr(pk))
    pb = pc.get("back") or {}
    chk("P4-note-hide 选回通用：说明块消失（display:none）",
        pb.get("note") == "none", repr(pb))
    chk("P4-url-keep-back 选回通用：地址不动", pb.get("url") == "ws://192.0.2.9:9200",
        repr(pb))
    # extSave / __beSwitch 的请求体
    sv = pg.get("save") or {}
    body = (sv.get("snowluma") or {}).get("body") or {}
    chk("P4-save-body extSave 请求体带 preset=snowluma 与三个现值（令牌去空白）",
        body.get("preset") == "snowluma"
        and body.get("url") == "ws://192.0.2.9:9200"
        and body.get("media_mode") == "base64" and body.get("token") == "tk2",
        repr(body))
    bodyg = (sv.get("generic") or {}).get("body") or {}
    chk("P4-save-body-generic 通用时 extSave 请求体 preset 为空串",
        bodyg.get("preset") == "" and bodyg.get("url") == "ws://192.0.2.9:9200",
        repr(bodyg))
    sw = pg.get("sw") or {}
    body = (sw.get("snowluma") or {}).get("body") or {}
    chk("P4-sw-body __beSwitch('external_ws') 请求体带 preset=snowluma",
        body.get("preset") == "snowluma" and body.get("backend") == "external_ws"
        and body.get("url") == "ws://203.0.113.7:9000"
        and body.get("media_mode") == "base64", repr(body))
    bodyg = (sw.get("generic") or {}).get("body") or {}
    chk("P4-sw-body-generic 通用切换请求体 preset 为空串",
        bodyg.get("preset") == "", repr(bodyg))
    # 说明文字逐字（可见文本，<br> 当换行）
    note_html = pg.get("note") or ""
    vis = re.sub(r"<br\s*/?>", "\n", note_html)
    vis = re.sub(r"<[^>]+>", "", vis)
    chk("P4-note-text 说明文字与派单 4.1 逐字相同（<br> 当换行）",
        vis == NOTE_TEXT, "实测=%r" % vis[:400])


# ---------------- P5：状态页外部卡片 ----------------


def case_p5(pg):
    if pg.get("fatal"):
        return
    st_def = pg.get("st_default") or ""
    st_snow = pg.get("st_snowluma") or ""
    chk("P5-card-pres 两个形态下「外部协议端」卡都在",
        ">外部协议端</div>" in st_def and ">外部协议端</div>" in st_snow, "")
    chk("P5-static 默认形态不显示预设行",
        "连接预设</span> SnowLuma" not in st_def, "")
    chk("P5-snowluma 预设 snowluma 时外部卡片多「连接预设 SnowLuma」一行",
        "连接预设</span> SnowLuma" in st_snow,
        repr([seg for seg in st_snow.split("\n") if "连接预设" in seg][:2]))


# ---------------- P6：其余不变 ----------------

_BACKENDS_OLD_KEYS = {"ok", "current", "backends", "llonebot_installed",
                      "llonebot_dir", "llonebot_webui", "qq_version",
                      "qq_locked", "napcat_installed", "version_lock_cfg",
                      "external_url", "external_token_set",
                      "external_media_mode"}


def case_p6():
    b = BACKENDS_GENERIC or {}
    chk("P6-keys GET /api/backends 现有键不动、恰好多 external_preset 一个新键",
        _BACKENDS_OLD_KEYS <= set(b)
        and set(b) - _BACKENDS_OLD_KEYS == {"external_preset"},
        repr(sorted(set(b) - _BACKENDS_OLD_KEYS)))
    reg = S.PROTOCOL_BACKENDS
    chk("P6-registry 注册表仍是三个后端、键名一个不变",
        set(reg) == {"napcat", "llonebot", "external_ws"}, repr(sorted(reg)))
    chk("P6-nosnowluma 注册表没有 SnowLuma 条目、文案不出现",
        "snowluma" not in json.dumps(reg, ensure_ascii=False).lower()
        and reg.get("external_ws", {}).get("title") == "外部 OneBot（通用）", "")


def block_lines(path, start_re, end_re):
    txt = pathlib.Path(path).read_text(encoding="utf-8")
    a = re.search(start_re, txt, re.M)
    b = re.compile(end_re, re.M).search(txt, a.end()) if a else None
    if not a or not b:
        raise SystemExit("区块定位失败：%s" % start_re)
    return txt[a.start():b.start()].splitlines()


def case_p6_byte(base_dir):
    """--base 才跑：页面对照 + 注册表/默认配置块对照（另配不靠基线的静态断言，
    见 case_p6）。"""
    pg_old = run_page_child_at(base_dir)
    if pg_old.get("fatal"):
        chk("P6-base-page 基线页面沙箱能跑", False, str(pg_old["fatal"])[:300])
        return
    ok, mid = insertion_diff(PG.get("be_default") or "",
                             pg_old.get("be_default") or "")
    chk("P6-byte 通用形态框架管理页＝旧页面＋纯插入（含 extpreset/extpnote 片段）",
        ok and 'id="extpreset"' in mid and 'id="extpnote"' in mid,
        repr(mid[:220]))
    chk("P5-byte 通用形态状态页与旧代码逐字节相同（无插入）",
        (PG.get("st_default") or "") == (pg_old.get("st_default") or ""),
        "len %d vs %d" % (len(PG.get("st_default") or ""),
                          len(pg_old.get("st_default") or "")))
    reg_new = block_lines(os.path.join(SCRIPTS, "qq_services.py"),
                          r"^PROTOCOL_BACKENDS = \{", r"^\ndef protocol_backend")
    reg_old = block_lines(os.path.join(base_dir, "qq_services.py"),
                          r"^PROTOCOL_BACKENDS = \{", r"^\ndef protocol_backend")
    chk("P6-registry-byte PROTOCOL_BACKENDS 与基线逐行相同",
        Counter(reg_new) == Counter(reg_old),
        "新 %d 行 / 基线 %d 行" % (len(reg_new), len(reg_old)))
    cfg_new = block_lines(os.path.join(SCRIPTS, "qq_common.py"),
                          r"^DEFAULT_CONFIG = \{", r"^\}$")
    cfg_old = block_lines(os.path.join(base_dir, "qq_common.py"),
                          r"^DEFAULT_CONFIG = \{", r"^\}$")
    dn = list((Counter(cfg_new) - Counter(cfg_old)).elements())
    do = list((Counter(cfg_old) - Counter(cfg_new)).elements())
    chk("P6-cfg-line DEFAULT_CONFIG 相对基线只多 onebot_ws_preset 一行",
        len(dn) == 1 and "onebot_ws_preset" in dn[0] and do == [],
        repr((dn, do)))


# ---------------- P7：协议事实（进程内真 WebSocket 假服务端） ----------------

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_P7_SERVERS = []


def accept_of(key):
    return base64.b64encode(
        hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")


class PingServer:
    """SnowLuma WS 服务端行为的最小假身（照 _smoke_external_ws.py 的 FakeWS）：
    握手要求 Authorization: Bearer <令牌>（不对回 401）；连上后每 0.2s 发一个
    ping 帧（服务端→客户端不掩码）；记下收到的每个客户端帧 opcode（pong=0xA）。
    只绑回环地址现取端口，全程无外联。"""
    PING_INTERVAL = 0.2

    def __init__(self, token):
        self.token = token
        self.port = None
        self.lsrv = None
        self.conn = None
        self.thread = None
        self.done = threading.Event()
        self.got_head = b""
        self.in_opcodes = []
        self.lock = threading.Lock()
        _P7_SERVERS.append(self)

    def start(self):
        self.lsrv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.lsrv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.lsrv.bind(("127.0.0.1", 0))
        self.lsrv.listen(1)
        self.port = self.lsrv.getsockname()[1]
        assert self.port not in PROD_PORTS, "假服务端端口撞生产端口 %d" % self.port
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _authz(self):
        head = self.got_head.decode("latin-1")
        for line in head.split("\r\n"):
            if line.lower().startswith("authorization:"):
                return line.split(":", 1)[1].strip()
        return ""

    def _run(self):
        try:
            self.lsrv.settimeout(10)
            conn, _ = self.lsrv.accept()
        except OSError:
            self.done.set()
            return
        self.conn = conn
        try:
            conn.settimeout(5)
            req = b""
            while b"\r\n\r\n" not in req:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                req += chunk
            self.got_head = req.split(b"\r\n\r\n", 1)[0]
            if self._authz() != "Bearer " + self.token:
                conn.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
                return
            key = ""
            for line in self.got_head.decode("latin-1").split("\r\n"):
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            conn.sendall(("HTTP/1.1 101 Switching Protocols\r\n"
                          "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                          "Sec-WebSocket-Accept: %s\r\n\r\n"
                          % accept_of(key)).encode("ascii"))
            conn.settimeout(0.05)
            buf = b""
            next_ping = time.time() + self.PING_INTERVAL
            while not self.done.is_set():
                now = time.time()
                if now >= next_ping:
                    conn.sendall(b"\x89\x01p")   # FIN + ping(0x9) + 1 字节负载
                    next_ping = now + self.PING_INTERVAL
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                with self.lock:
                    buf, _ = self._drain(buf, self.in_opcodes)
        except OSError:
            pass
        finally:
            self.done.set()
            for s in (self.conn, self.lsrv):
                try:
                    if s:
                        s.close()
                except OSError:
                    pass

    @staticmethod
    def _drain(buf, sink):
        """从字节流里解客户端帧（必掩码），把 opcode 追加进 sink，回 (剩余, None)。"""
        while True:
            if len(buf) < 2:
                return buf, None
            b1, b2 = buf[0], buf[1]
            opcode = b1 & 0x0F
            ln = b2 & 0x7F
            hdr = 2
            if ln == 126:
                if len(buf) < 4:
                    return buf, None
                ln = int.from_bytes(buf[2:4], "big")
                hdr = 4
            elif ln == 127:
                if len(buf) < 10:
                    return buf, None
                ln = int.from_bytes(buf[2:10], "big")
                hdr = 10
            total = hdr + 4 + ln      # 客户端帧必带 4 字节掩码
            if len(buf) < total:
                return buf, None
            sink.append(opcode)
            buf = buf[total:]

    def stop(self):
        self.done.set()
        for s in (self.conn, self.lsrv):
            try:
                if s:
                    s.close()
            except OSError:
                pass
        if self.thread:
            self.thread.join(2)

    def pong_count(self):
        with self.lock:
            return self.in_opcodes.count(0xA)


def case_p7():
    tok = "w29-tok-16chars"
    # a) 带对 Bearer 头能连上；1.2 秒连接不断、服务端收到 pong
    srv = PingServer(tok)
    srv.start()
    ws = D.WSClient("ws://127.0.0.1:%d" % srv.port, tok,
                    on_status=lambda *a: None)
    try:
        ws.connect()
    except BaseException as e:
        chk("P7-connect 带对 Bearer 头能连上", False, repr(e)[:200])
        srv.stop()
        return
    chk("P7-connect 带对 Bearer 头能连上（connected=True）",
        ws.connected is True, "")
    stop_evt = threading.Event()

    def rx():
        while not stop_evt.is_set():
            try:
                ws.recv_message()   # ping 在这里被自动应答成 pong
            except Exception:
                return

    rx_t = threading.Thread(target=rx, daemon=True)
    rx_t.start()
    time.sleep(1.2)
    chk("P7-alive 服务端每 0.2s ping、1.2 秒后连接仍未断", ws.connected is True,
        str(ws.last_error))
    chk("P7-bearer 握手请求头带 Authorization: Bearer <令牌>",
        ("Authorization: Bearer " + tok).encode("ascii") in srv.got_head,
        repr(srv.got_head[:220]))
    stop_evt.set()
    ws.close()
    rx_t.join(3)
    pongs = srv.pong_count()
    chk("P7-pong 服务端收到了 pong 帧（调研：约 90 秒静默断开，回 pong 不判半开）",
        pongs >= 2, "pongs=%d opcodes=%s" % (pongs, srv.in_opcodes[:12]))
    srv.stop()
    # b) 令牌不对：握手 401，分类与原因短语
    srv = PingServer(tok)
    srv.start()
    ws = D.WSClient("ws://127.0.0.1:%d" % srv.port, "wrong-tk",
                    on_status=lambda *a: None)
    exc = None
    try:
        ws.connect()
    except BaseException as e:
        exc = e
    chk("P7-401-exc 令牌不对时握手被拒 401",
        exc is not None and "401" in str(exc), repr(exc))
    kind = D.ws_error_kind(exc) if exc is not None else None
    chk("P7-401-kind ws_error_kind 分类是 authentication", kind == "authentication",
        repr(kind))
    chk("P7-401-phrase ws_error_phrase 给得出原因短语",
        S.ws_error_phrase("authentication") == "协议端拒绝了连接（令牌不一致）"
        and bool(S.ws_error_phrase(kind or "")),
        repr(S.ws_error_phrase("authentication")))
    srv.stop()
    # c) 不带令牌：同样 401（服务端配了令牌就必查）
    srv = PingServer(tok)
    srv.start()
    ws = D.WSClient("ws://127.0.0.1:%d" % srv.port, "",
                    on_status=lambda *a: None)
    exc = None
    try:
        ws.connect()
    except BaseException as e:
        exc = e
    chk("P7-notok 不带令牌也被拒 401",
        exc is not None and "401" in str(exc), repr(exc))
    srv.stop()


# ---------------- P8：动作名（静态断言） ----------------

# SnowLuma 支持清单（调研报告 W29_snowluma_facts.md §8.1：30 个同名 + 3 组等价）
SNOWLUMA_ACTIONS = frozenset((
    "get_login_info", "get_status", "get_version_info", "can_send_image",
    "can_send_record", "send_group_msg", "send_private_msg", "send_msg",
    "get_msg", "delete_msg", "get_image", "get_record", "set_msg_emoji_like",
    "get_forward_msg", "set_input_status", "set_online_status",
    "_get_group_notice", "get_group_list", "get_group_member_list",
    "get_group_member_info", "get_group_info", "get_friend_list",
    "set_group_ban", "set_group_whole_ban", "set_group_kick", "set_group_name",
    "set_group_card", "set_group_special_title", "upload_group_file",
    "get_group_file_url", "_send_group_notice", "set_diy_online_status",
    "get_group_root_files", "get_group_files_by_folder"))

# 调研报告 §8.1 的任务清单没列、但当前源码确实在用的两个文件传输动作——主会话
# 2026-12-17 在它的源码快照里核过，两个都有（packages/onebot/src/actions 下
# extended.ts 的 name: 'download_file'、group-file.ts 的 name:
# 'upload_private_file'，同处还有 upload_group_file）：不是功能缺口，只是
# 当初的清单漏了。
EXTRA_ALLOWED = frozenset(("download_file", "upload_private_file"))

# qq_daemon.py 里动作名的四种实际写法（2026-12-17 只读探针核实）：
#   A  _call_action("X", …)                          ——含别名 d._call_action
#   B  行首 action = "X"                             ——行首锚点躲开 argparse 的 action="store_true"
#   C  行首 action, params = "X", {…}                ——发送/上传的分支赋值
#   D  for action, field in (("X","f"), …) 元组      ——能力探测
P8_FORMS = (
    ("A _call_action(\"X\"", re.compile(r'_call_action\(\s*"([^"]+)"')),
    ("B action = \"X\"", re.compile(r'^[ \t]+action\s*=\s*"([^"]+)"', re.M)),
    ("C action, params = \"X\"",
     re.compile(r'^[ \t]+action, params\s*=\s*"([^"]+)"', re.M)),
    ("D for-tuple",
     re.compile(r'for action, field in \(((?:\("[^"]+", "[^"]+"\),?\s*)+)\)')),
)


def p8_found(src_text):
    names = set()
    for _label, pat in P8_FORMS:
        for m in pat.findall(src_text):
            if isinstance(m, tuple):
                m = m[0]
            if _label.startswith("D"):
                names |= set(re.findall(r'\("([^"]+)", "[^"]+"\)', "(" + m + ")"))
            else:
                names.add(m)
    return names


def p8_out_of_list(found):
    return sorted(n for n in found if n not in SNOWLUMA_ACTIONS and n not in EXTRA_ALLOWED)


def case_p8():
    src = (pathlib.Path(SCRIPTS) / "qq_daemon.py").read_text(encoding="utf-8")
    found = p8_found(src)
    print("# P8 提取到的动作名（%d 个）：%s" % (len(found), " ".join(sorted(found))))
    chk("P8-found 四种写法并集提取到动作名（非空且覆盖已知核心）",
        len(found) >= 20 and {"send_group_msg", "get_msg", "get_login_info"} <= found,
        repr(sorted(found))[:400])
    unknown = p8_out_of_list(found)
    chk("P8-unknown 提取到的动作名都在 清单∪已核名单 内（清单外只许那两个）",
        unknown == [], repr(unknown))
    chk("P8-extra-recorded 两个清单外名字如实记录且当前确实在用",
        EXTRA_ALLOWED <= found, repr(sorted(EXTRA_ALLOWED - found)))
    chk("P8-equiv 三组改名动作：我们用的都是它支持的那个名",
        "send_group_notice" not in found and "set_qq_status" not in found
        and "get_group_files" not in found
        and {"_send_group_notice", "set_online_status", "get_group_root_files",
             "get_group_files_by_folder"} <= found, "")
    bad = p8_out_of_list({"definitely_not_supported_xyz"} | set(list(SNOWLUMA_ACTIONS)[:1]))
    chk("P8-canary 自检：检查器能抓出清单外动作",
        bad == ["definitely_not_supported_xyz"], repr(bad))


# ---------------- 变异（在被测目录副本上逐个改坏） ----------------

MUTATIONS = {
    "M1": {
        # 默认值改成 snowluma
        "files": [("qq_common.py",
                   '    "onebot_ws_preset": "",',
                   '    "onebot_ws_preset": "snowluma",')],
        "expect": ["P1-key", "P1-backends", "P1-select", "P1-note-hidden"],
    },
    "M2": {
        # preset 不校验就存（external-ws-save）
        "files": [("qq_admin_ui.py",
                   '                if preset not in ("", "snowluma"):',
                   '                if False and preset not in ("", "snowluma"):')],
        "expect": ["P2-bad-ok", "P2-bad-nosave"],
    },
    "M3": {
        # 预设覆盖已填的地址
        "files": [("qq_admin_ui.py",
                   "if(v==='snowluma'&&u&&!String(u.value||'').trim())u.value='ws://127.0.0.1:3003';",
                   "if(v==='snowluma'&&u)u.value='ws://127.0.0.1:3003';")],
        "expect": ["P4-prefill-keep"],
    },
    "M4": {
        # GET /api/backends 不回 external_preset
        "files": [("qq_admin_ui.py",
                   '"external_preset": _ext_preset_of(cfg)',
                   '"external_preset_x": _ext_preset_of(cfg)')],
        "expect": ["P1-backends", "P2-save-backends", "P6-keys"],
    },
    "M5": {
        # extSave 的请求体不带 preset
        "files": [("qq_admin_ui.py",
                   "const body={url:url,media_mode:media,preset:preset};",
                   "const body={url:url,media_mode:media};")],
        "expect": ["P4-save-body", "P4-save-body-generic"],
    },
    "M6": {
        # qq_daemon.py 收到 ping 不回 pong（改的是 qq_daemon.py 副本，不动仓库原件）
        "files": [("qq_daemon.py",
                   "            if opcode == 0x9:\n"
                   "                self.send_pong(payload)\n"
                   "                continue",
                   "            if opcode == 0x9:\n"
                   "                continue")],
        "expect": ["P7-pong"],
    },
    "M7": {
        # 状态页恒显示预设行
        "files": [("qq_admin_ui.py",
                   "+((be&&be.external_preset)==='snowluma'?"
                   "'  <div><span class=\"k\">连接预设</span> SnowLuma</div>\\n':'')",
                   "+'  <div><span class=\"k\">连接预设</span> SnowLuma</div>\\n'")],
        "expect": ["P5-static"],
    },
    "M8": {
        # 动作名断言恒真（改本冒烟自己的副本；canary 必须红）。锚点用相邻
        # 字符串拼接写出，避免它在源文件里出现第二次
        "self": ("    return sorted(n for n in found if n not in SN"
                 "OWLUMA_ACTIONS and n not in EXTRA_ALLOWED)",
                 "    return sorted(n for n in found if False and n not in SN"
                 "OWLUMA_ACTIONS and n not in EXTRA_ALLOWED)"),
        "expect": ["P8-canary"],
    },
}


def run_child(scripts_dir, smoke_path=None, timeout=900):
    """在子进程里对另一份 scripts 跑全套断言，回 (PASS 行数, FAIL 名单, stderr)。"""
    cmd = [sys.executable, smoke_path or os.path.abspath(__file__),
           "--scripts", scripts_dir]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout,
                       env=os.environ.copy())
    passes, fails0 = 0, []
    for ln in (r.stdout or "").splitlines():
        if ln.startswith("PASS "):
            passes += 1
        elif ln.startswith("FAIL "):
            fails0.append(ln[5:])
    return passes, fails0, (r.stderr or "")


# ---------------- 收尾与跑器 ----------------

def cleanup():
    for srv in list(_P7_SERVERS):
        try:
            srv.stop()
        except Exception:
            pass
    try:
        import logging
        for lg in [logging.getLogger()] + list(
                logging.Logger.manager.loggerDict.values()):
            for h in list(getattr(lg, "handlers", []) or []):
                try:
                    h.close()
                except Exception:
                    pass
                try:
                    lg.removeHandler(h)
                except Exception:
                    pass
    except Exception:
        pass


def run_suite():
    print("# 被测 scripts：%s" % SCRIPTS)
    print("# 临时隔离目录：%s" % _TMP)
    # 硬性前置（在跑任何用例之前）：数据目录不在生产目录下、端口不撞生产
    dd = str(pathlib.Path(C.DATA_DIR).resolve())
    hit = [p for p in PROD_DIRS if dd.startswith(p)]
    chk("P0-iso-data 数据目录在临时目录且不在生产目录下",
        not hit and "qqbot_w29_iso_" in os.path.basename(_TMP.rstrip("\\/"))
        and dd.startswith(str(pathlib.Path(_TMP).resolve())),
        dd + (" 撞生产目录！" if hit else ""))
    if hit:
        print("FAIL 数据目录撞生产目录，立即中止：%s" % dd)
        return 2
    ports = base_cfg()
    chk("P0-ports 四个配置端口现取空闲且不等于 3001/3002/39763/39764/39765",
        all(v not in PROD_PORTS for v in ports.values()), repr(ports))
    chk("P0-stubs 启停函数已全部打桩（power_off/power_on 记录、其余一碰就抛）",
        callable(_STUBBED.get("power_off")) and callable(_STUBBED.get("_spawn")), "")
    guarded("P1", case_p1)
    guarded("P2", case_p2)
    guarded("P3", case_p3)
    global PG
    try:
        pg, pg_err = run_page_child()
    except subprocess.TimeoutExpired:
        pg, pg_err = {"fatal": "页面沙箱子进程超时"}, ""
    PG = pg
    guarded("P4", lambda: case_p4(pg))
    guarded("P5", lambda: case_p5(pg))
    guarded("P6", case_p6)
    guarded("P7", case_p7)
    guarded("P8", case_p8)
    return 0


def _main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 M1..M8）" % args.mutate)
            return 2
        dst = os.path.join(_TMP, "mut_%s" % args.mutate)
        shutil.copytree(SCRIPTS, dst,
                        ignore=shutil.ignore_patterns("__pycache__"))
        smoke_path = os.path.abspath(__file__)
        for fname, old, new in mut.get("files", []):
            p = os.path.join(dst, fname)
            if fname == "qq_admin_ui.py":
                # WP-36：先把副本那份转成单文件形态再改（页面脚本里的锚点
                # 与子进程的页面抽取靠它）
                s = _ui_page.ui_source(dst)
            else:
                with open(p, "r", encoding="utf-8") as f:
                    s = f.read()
            n = s.count(old)
            if n != 1:
                print("FAIL 变异%s 应用失败：锚点在 %s 里出现 %d 次（要求恰好 1 次）"
                      % (args.mutate, fname, n))
                return 2
            s = s.replace(old, new, 1)
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(s)
        if "self" in mut:
            # M8：改本冒烟自己的副本，再拿它当被测跑
            old, new = mut["self"]
            with open(os.path.abspath(__file__), "r", encoding="utf-8") as f:
                s = f.read()
            n = s.count(old)
            if n != 1:
                print("FAIL 变异%s 应用失败：自锚点出现 %d 次（要求恰好 1 次）"
                      % (args.mutate, n))
                return 2
            s = s.replace(old, new, 1)
            smoke_path = os.path.join(_TMP, "mut_smoke_%s.py" % args.mutate)
            with open(smoke_path, "w", encoding="utf-8", newline="") as f:
                f.write(s)
        try:
            passes, fails0, err = run_child(dst, smoke_path=smoke_path)
        except subprocess.TimeoutExpired:
            print("FAIL 变异%s 子进程超时" % args.mutate)
            return 2
        if not passes and not fails0:
            print("FAIL 变异%s 子进程没产出断言行：%s" % (args.mutate, err[-300:]))
            return 2
        red_ids = {f.split(" ", 1)[0] for f in fails0}
        caught = [e for e in mut["expect"] if e in red_ids]
        missed = [e for e in mut["expect"] if e not in caught]
        print("REDLIST 变异%s：%s" % (args.mutate, "；".join(fails0)[:600]))
        if missed:
            print("FAIL 变异%s 逃逸：%s（红条数=%d）"
                  % (args.mutate, "，".join(missed), len(fails0)))
            return 1
        print("PASS 变异%s 被捕获（%s）；红条数=%d"
              % (args.mutate, "，".join(caught), len(fails0)))
        return 0

    code = run_suite()
    if code:
        return code
    if args.base:
        # 基线：页面逐字节对照 + 注册表/默认配置块对照 + 全套断言子进程
        try:
            case_p6_byte(args.base)
        except Exception as e:
            chk("P6 基线对照抛异常", False, repr(e)[:200])
        try:
            found_base = p8_found((pathlib.Path(args.base) / "qq_daemon.py")
                                  .read_text(encoding="utf-8"))
            found_new = p8_found((pathlib.Path(SCRIPTS) / "qq_daemon.py")
                                 .read_text(encoding="utf-8"))
            chk("P8-base-same 动作名提取两边完全相同（不变量对基线成立）",
                found_base == found_new,
                "基线 %d 个 / 新 %d 个" % (len(found_base), len(found_new)))
        except Exception as e:
            chk("P8-base-same 动作名对照抛异常", False, repr(e)[:200])
        try:
            bpass, bfails, berr = run_child(args.base)
        except subprocess.TimeoutExpired:
            print("FAIL 基线子进程超时")
            bpass, bfails = 0, ["基线子进程超时"]
        if not bpass and not bfails:
            print("FAIL 基线子进程没产出断言行：%s" % berr[-300:])
            bfails = ["基线子进程没产出断言行"]
        for f in bfails:
            print("FAIL[base] %.240s" % f)
        print("SUMMARY 基线(旧代码)：红 %d 条 / 共 %d 条；新代码：PASS %d / FAIL %d"
              % (len(bfails), len(bfails) + bpass, n_pass, len(fails)))
        if not bfails:
            print("FAIL 基线对旧代码没有红条：新断言分辨不出新旧实现")
            return 1
    else:
        print("SUMMARY PASS %d / FAIL %d" % (n_pass, len(fails)))
    return 0 if not fails else 1


def main():
    old = install_stubs()
    print("# 临时隔离目录：%s" % _TMP)
    code = 0
    try:
        code = _main()
    finally:
        restore_stubs(old)
        cleanup()
        shutil.rmtree(_TMP, ignore_errors=True)
        print("# 临时目录已清理: exists=%s" % os.path.exists(_TMP))
    return code


if __name__ == "__main__":
    sys.exit(main())
