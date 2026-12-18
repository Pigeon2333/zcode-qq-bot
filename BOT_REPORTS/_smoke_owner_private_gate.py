# -*- coding: utf-8 -*-
"""WP-30 冒烟：主人私聊豁免 + 按条移除 /inbox/remove（真路径：进程内起真的 Daemon
对象喂事件，照 _smoke_msg_dedup.py / _smoke_daemonfix.py 的夹具写法）。

用例（派单 G1-G8）：
  G1 私聊关（没有 private_config.json）、发送者是主人 → 进收件箱、triggered 为真
  G2 私聊关、发送者非主人 → 丢弃（收件箱不增、stats.received 不增）
  G3 私聊开、allow_all 关、非主人不在白名单 → 丢弃；在白名单 → 进；
     主人不在白名单 → 也进（豁免）
  G4 主人号没填（owner_qq 空）→ 主人豁免不存在：私聊关时谁私聊都丢（与基线逐项相同）；
     白名单模式时主人不在白名单也丢
  G5 主人在黑名单里 → 即使是主人、无论私聊开关 → 丢弃（黑名单优先）
  G6 群聊分支不受影响（探针实测：主人发的群消息在群白名单外＝丢弃，白名单内＝
     照常入箱；豁免不改变它）
  G7 /inbox/remove（真控制口 CtlServer + 直接调 inbox_remove）：只移除给定编号；
     acked_max 不变；不存在的编号进 missing；请求体不是正整数列表 → ok 假（HTTP 200）；
     用错令牌打 → 401；GET → 404
  G8 源码级（带 --base 对照）：豁免只出现在 _handle_message_event 的私聊分支里、
     且在黑名单判断之后；inbox_ack 与 /ack 两段源码与基线逐字相同；
     agent 的等待分支/放弃/收尾里不再出现 daemon.ack(
     （不靠基线的静态断言：inbox_ack 与 /ack 的关键行按精确文本钉住）

变异 X1-X5：去掉豁免（G1 红）；豁免放到黑名单前面（G5 红）；豁免写到了群聊分支
（G6 红）；inbox_remove 里顺手把 acked_max 推上去（G7 红）；/inbox/remove 漏了
令牌校验（G7 的 401 红）。

全部离线：不连任何生产端口；数据目录 QQBOT_DATA_DIR 指一次性 qqbot_opgate_iso_
（跑完删）；临时 app_config.json 里四个端口全部现取并断言不等于生产端口；
qq_services 的启停函数只要被加载就全部打桩（本冒烟不调任何启停函数、不起任何
组件进程；Daemon 用 ws_url="" / ctl_port=0，不连 WS、不起控制口）。本单没有模型请求。

用法：
  python BOT_REPORTS/_smoke_owner_private_gate.py
  python BOT_REPORTS/_smoke_owner_private_gate.py --base <基线 scripts 目录>
  python BOT_REPORTS/_smoke_owner_private_gate.py --mutate X1..X5
"""
import argparse
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

_TMP = tempfile.mkdtemp(prefix="qqbot_opgate_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测 scripts 目录（仓库当前版或任意导出/变异副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（git archive 导出副本）；给了才跑基线对照")
ap.add_argument("--mutate", default="", help="X1..X5：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

SCRIPTS = os.path.abspath(args.scripts)
sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_daemon as D  # noqa: E402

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

LOGS = []
D.out = lambda line: LOGS.append(line)   # daemon 的日志收进列表，不混进 PASS/FAIL

# ------------------------------------------------- 硬性前置的自证（不碰启停）
_DATA_ABS = os.path.abspath(C.DATA_DIR)
assert "qq-bot-local" not in _DATA_ABS and ".zcode-qq-bot" not in _DATA_ABS, \
    "隔离失败：数据目录落在了生产目录 %s" % _DATA_ABS
_PROD_PORTS = (3001, 3002, 39763, 39764, 39765)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    assert p not in _PROD_PORTS, "现取端口撞上了生产端口 %d" % p
    return p


CFG_PORTS = {"daemon_port": free_port(), "agent_admin_port": free_port(),
             "ui_port": free_port(), "napcat_ws_port": free_port()}
assert len(set(CFG_PORTS.values())) == 4, "四个端口没有取到互不相同的值"
assert not (set(CFG_PORTS.values()) & set(_PROD_PORTS)), "端口撞上生产"

OWNER = "100000002"
OTHER = "100000003"
BOT_SELF = 90001
IN_GROUP = "555002"
OUT_GROUP = "555001"
_mid = [100]


def _cfg_base():
    return {"bot_qq": "100000001", "watchdog_enabled": False, "update_check": False,
            "auto_power_on": False, "backup_enabled": False, **CFG_PORTS}


def write_app_config(owner=OWNER, blacklist=None):
    cfg = _cfg_base()
    if owner is not None:
        cfg["owner_qq"] = owner
    if blacklist:
        cfg["user_blacklist"] = blacklist
    with open(os.path.join(C.DATA_DIR, "app_config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f)


def write_private_config(enabled=False, allow_all=True, whitelist=None):
    p = os.path.join(C.DATA_DIR, "private_config.json")
    if enabled is None:
        try:
            os.remove(p)
        except OSError:
            pass
        return
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"enabled": enabled, "allow_all": allow_all,
                   "qq_whitelist": whitelist or []}, f)


def write_reply_config():
    # 被触发的纯文字条默认走 2.5s 延迟入箱等配图：测试里关掉，让条目立即入箱
    # （只影响入箱时序，不影响门槛判定）
    with open(os.path.join(C.DATA_DIR, "reply_config.json"), "w", encoding="utf-8") as f:
        json.dump({"text_img_merge_enabled": False}, f)


def write_group_whitelist(groups, allow_all=False):
    with open(os.path.join(C.DATA_DIR, "group_whitelist.json"), "w", encoding="utf-8") as f:
        json.dump({"enabled": True, "allow_all": allow_all, "groups": groups}, f)


def rm_group_whitelist():
    try:
        os.remove(os.path.join(C.DATA_DIR, "group_whitelist.json"))
    except OSError:
        pass


write_app_config()
write_private_config(None)          # 没有文件＝私聊关
write_reply_config()
rm_group_whitelist()


def fresh():
    """进程内新 Daemon（照 _smoke_daemonfix.py 的做法）：不连 WS、不起控制口。"""
    del LOGS[:]
    return D.Daemon(ws_url="", token="", cfg={}, ctl_port=0)


def prv_ev(uid, text="私聊测试一句"):
    _mid[0] += 1
    return {"post_type": "message", "message_type": "private", "self_id": BOT_SELF,
            "time": time.time(), "message_id": "pm%d" % _mid[0],
            "sender": {"user_id": uid, "nickname": "测试用户"},
            "message": text, "raw_message": text}


def grp_ev(gid, uid, text="群里的一句"):
    _mid[0] += 1
    return {"post_type": "message", "message_type": "group", "self_id": BOT_SELF,
            "time": time.time(), "message_id": "gm%d" % _mid[0], "group_id": gid,
            "group_name": "测试群",
            "sender": {"user_id": uid, "nickname": "测试用户", "card": ""},
            "message": text, "raw_message": text}


def poll_inbox(d, pred, timeout=4.0):
    end = time.time() + timeout
    while time.time() < end:
        for it in reversed(d.inbox):
            if pred(it):
                return it
        time.sleep(0.05)
    return None


def _ctl_post(port, token, path, body):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("POST", path, body=json.dumps(body).encode("utf-8"),
                     headers={"Content-Type": "application/json",
                              "X-QQBot-Token": token})
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            data = {"_raw": raw[:200]}
        return resp.status, data
    finally:
        conn.close()


def _ctl_get(port, token, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path, headers={"X-QQBot-Token": token})
        resp = conn.getresponse()
        raw = resp.read()
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            data = {"_raw": raw[:200]}
        return resp.status, data
    finally:
        conn.close()


def _src(name, scripts_dir=None):
    with io.open(os.path.join(scripts_dir or SCRIPTS, name), "r", encoding="utf-8") as f:
        return f.read().replace("\r\n", "\n")


def _region(src, start_marker, is_classmethod=True):
    """按函数起始标记截出一段源码（到下一个同缩进 def 为止）。"""
    i = src.find(start_marker)
    if i < 0:
        return None
    j = src.find("\n    def ", i + len(start_marker))
    return src[i:j if j > 0 else i + 4000]


# ================================================================ G1-G6 行为
def t_gate(c):
    # G1 私聊关（没有 private_config.json）、发送者是主人 → 进收件箱、triggered 为真
    write_app_config(owner=OWNER)
    write_private_config(None)
    d = fresh()
    st0 = d.stats["received"]
    d._handle_message_event(prv_ev(OWNER))
    it = poll_inbox(d, lambda x: x.get("chat_type") == "private")
    c("G1 私聊关、主人私聊：进收件箱且 triggered 为真",
      it is not None and it.get("triggered") is True
      and it.get("sender_id") == OWNER and d.stats["received"] == st0 + 1,
      it and (it.get("triggered"), it.get("sender_id")))

    # G2 私聊关、发送者非主人 → 丢弃
    d2 = fresh()
    st0 = d2.stats["received"]
    d2._handle_message_event(prv_ev(OTHER))
    time.sleep(0.3)
    c("G2 私聊关、非主人私聊：丢弃（收件箱不增、stats.received 不增）",
      not d2.inbox and d2.stats["received"] == st0,
      (len(d2.inbox), d2.stats["received"]))

    # G3 私聊开、allow_all 关：非主人看白名单；主人不看（豁免）
    write_private_config(enabled=True, allow_all=False, whitelist=[])
    d3 = fresh()
    d3._handle_message_event(prv_ev(OTHER, "白名单外的一句"))
    time.sleep(0.3)
    c("G3a 私聊开、allow_all 关、非主人不在白名单：丢弃",
      not d3.inbox, len(d3.inbox))
    write_private_config(enabled=True, allow_all=False, whitelist=[OTHER])
    d3b = fresh()
    d3b._handle_message_event(prv_ev(OTHER))
    it3b = poll_inbox(d3b, lambda x: x.get("sender_id") == OTHER)
    c("G3b 私聊开、非主人在白名单：进",
      it3b is not None, it3b and it3b.get("sender_id"))
    write_private_config(enabled=True, allow_all=False, whitelist=[])
    d3c = fresh()
    d3c._handle_message_event(prv_ev(OWNER))
    it3c = poll_inbox(d3c, lambda x: x.get("sender_id") == OWNER)
    c("G3c 私聊开、主人不在白名单：也进（主人豁免）",
      it3c is not None, it3c and it3c.get("sender_id"))

    # G4 主人号没填 → 豁免不存在（与基线逐项相同）
    write_app_config(owner="")
    write_private_config(None)
    d4 = fresh()
    st0 = d4.stats["received"]
    d4._handle_message_event(prv_ev(OWNER))
    time.sleep(0.3)
    c("G4a 主人号没填、私聊关：主人私聊也丢（与基线相同）",
      not d4.inbox and d4.stats["received"] == st0,
      (len(d4.inbox), d4.stats["received"]))
    write_private_config(enabled=True, allow_all=False, whitelist=[])
    d4b = fresh()
    d4b._handle_message_event(prv_ev(OWNER))
    time.sleep(0.3)
    c("G4b 主人号没填、白名单模式：主人不在白名单也丢（豁免不存在）",
      not d4b.inbox, len(d4b.inbox))

    # G5 主人在黑名单里 → 即使是主人、私聊开着也丢（黑名单优先）
    write_app_config(owner=OWNER, blacklist=[OWNER])
    write_private_config(enabled=True, allow_all=True)
    d5 = fresh()
    st0 = d5.stats["received"]
    d5._handle_message_event(prv_ev(OWNER))
    time.sleep(0.3)
    c("G5 主人在黑名单里：即使主人、私聊开着也丢（黑名单优先、stats 不增）",
      not d5.inbox and d5.stats["received"] == st0,
      (len(d5.inbox), d5.stats["received"]))

    # G6 群聊分支不受豁免影响（探针实测的基线行为：白名单外＝丢弃、白名单内＝入箱）
    write_app_config(owner=OWNER)
    write_private_config(None)
    write_group_whitelist([IN_GROUP], allow_all=False)
    d6 = fresh()
    st0 = d6.stats["received"]
    d6._handle_message_event(grp_ev(OUT_GROUP, OWNER))
    time.sleep(0.3)
    c("G6a 主人发的群消息在群白名单外：丢弃（豁免不写进群聊分支）",
      not d6.inbox and d6.stats["received"] == st0,
      (len(d6.inbox), d6.stats["received"]))
    d6._handle_message_event(grp_ev(IN_GROUP, OWNER))
    it6 = poll_inbox(d6, lambda x: x.get("chat_id") == IN_GROUP)
    c("G6b 主人发的群消息在白名单内：照常入箱（非@纯文字 triggered=False）",
      it6 is not None, it6 and (it6.get("chat_id"), it6.get("triggered")))
    d6b = fresh()
    d6b._handle_message_event(grp_ev(OUT_GROUP, OTHER))
    time.sleep(0.3)
    c("G6c 非主人的群消息在白名单外：同样丢弃（现状不变）",
      not d6b.inbox, len(d6b.inbox))
    write_private_config(None)
    rm_group_whitelist()


# ================================================================ G7 按条移除
def t_remove(c):
    write_app_config(owner=OWNER)
    d = fresh()
    d.ctl_token = "opgate-smoke-ctl-token"
    with d.lock:
        d.inbox.append({"id": 1, "text": "普通话一条", "sender_id": OWNER,
                        "chat_type": "private", "chat_id": OWNER,
                        "triggered": True, "trigger_reason": "private"})
        d.inbox.append({"id": 2, "text": "状态", "sender_id": OWNER,
                        "chat_type": "private", "chat_id": OWNER,
                        "triggered": True, "trigger_reason": "private"})
    srv = D.CtlServer(("127.0.0.1", 0), D.CtlHandler)
    srv.daemon = d
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.05}, daemon=True).start()
    port = srv.server_address[1]
    assert port not in _PROD_PORTS, "真控制口抢到了生产端口 %d" % port
    try:
        code, body = _ctl_post(port, d.ctl_token, "/inbox/remove", {"ids": [2]})
        ids_now = [m["id"] for m in d.inbox]
        c("G7a /inbox/remove 只移除给定编号：removed=[2]、1 留着",
          code == 200 and body.get("ok") is True and body.get("removed") == [2]
          and body.get("missing") == [] and ids_now == [1], (code, body, ids_now))
        c("G7b acked_max 不动（不是水位）", d.acked_max == -1, d.acked_max)
        code2, body2 = _ctl_post(port, d.ctl_token, "/inbox/remove", {"ids": [2]})
        c("G7c 不存在的编号进 missing", code2 == 200 and body2.get("ok") is True
          and body2.get("removed") == [] and body2.get("missing") == [2],
          (code2, body2))
        code3, body3 = _ctl_post(port, d.ctl_token, "/inbox/remove", {"ids": [0]})
        c("G7d 编号 0 不合法：HTTP 200、ok 假", code3 == 200 and body3.get("ok") is False
          and bool(body3.get("error")), (code3, body3))
        for bad in ({"ids": "x"}, {"ids": []}, {}):
            cb, bb = _ctl_post(port, d.ctl_token, "/inbox/remove", bad)
            c("G7d2 请求体 %s：ok 假" % (bad,), cb == 200 and bb.get("ok") is False,
              (cb, bb))
        code4, _b4 = _ctl_post(port, "wrong-token", "/inbox/remove", {"ids": [1]})
        c("G7e 用错令牌打：401", code4 == 401, code4)
        code5, _b5 = _ctl_get(port, d.ctl_token, "/inbox/remove")
        c("G7f GET /inbox/remove：404（只认 POST）", code5 == 404, code5)
        c("G7g 一轮下来 acked_max 仍不动、条目 1 还在",
          d.acked_max == -1 and [m["id"] for m in d.inbox] == [1],
          (d.acked_max, [m["id"] for m in d.inbox]))
        with d.lock:            # 把 2 号放回去（G7a 已把它移除），再试直接调用
            d.inbox.append({"id": 2, "text": "状态", "sender_id": OWNER,
                            "chat_type": "private", "chat_id": OWNER,
                            "triggered": True, "trigger_reason": "private"})
        r = d.inbox_remove(["3", 2, 2, 0, -1, True])
        c("G7h 直接调 inbox_remove：字符串编号也认、去重、非法的忽略、返回 removed/missing",
          r.get("ok") is True and r.get("removed") == [2] and r.get("missing") == [3]
          and d.acked_max == -1, r)
        lg = [x for x in LOGS if x.startswith("INBOX_REMOVE")]
        c("G7i 移除成功打 INBOX_REMOVE（只有编号、没有内容）",
          len(lg) == 2 and "普通话" not in lg[-1] and "ids=2" in lg[-1], lg)
    finally:
        srv.shutdown()
        srv.server_close()


# ================================================================ G8 源码级
PIN_ACK_HANDLER = ('if u.path == "/ack":\n'
                   '                return self._reply(200, {"ok": True, '
                   '**d.inbox_ack(body.get("ids", []))})')
PIN_INBOX_ACK = (
    "    def inbox_ack(self, ids):\n"
    "        with self.lock:\n"
    "            valid = [int(i) for i in ids if str(i).isdigit()]\n"
    "            m = max(valid, default=None)\n"
    "            if m is not None and m > self.acked_max:\n"
    "                self.acked_max = m\n"
    "            while self.inbox and self.inbox[0][\"id\"] <= self.acked_max:\n"
    "                self.inbox.popleft()\n"
    "        return {\"acked_max\": self.acked_max}\n"
)


def t_source(c):
    src = _src("qq_daemon.py")
    c("G8a 豁免只出现一次（self._is_owner_qq(user_id)）",
      src.count("self._is_owner_qq(user_id)") == 1, src.count("self._is_owner_qq(user_id)"))
    i_def = src.find("def _handle_message_event")
    body = _region(src, "def _handle_message_event") or ""
    i_grp = body.find('if chat_type == "group":')
    i_else = body.find("else:", i_grp + 10)
    i_bl = body.find("in self._user_blacklist()")
    i_ex = body.find("self._is_owner_qq(user_id)")
    c("G8b 豁免在 _handle_message_event 里、群聊分支之后（私聊分支）、黑名单判断之后",
      i_def >= 0 and 0 <= i_grp < i_else < i_ex and 0 <= i_bl < i_ex,
      (i_grp, i_else, i_bl, i_ex))
    c("G8c inbox_ack 源码没动（精确文本钉住）", PIN_INBOX_ACK in src)
    c("G8d /ack 控制口那两行没动（精确文本钉住）", PIN_ACK_HANDLER in src)
    asrc = _src("qq_bot_agent.py")
    i0 = asrc.find("def _nokey_remove_done")
    i1 = asrc.find("\ndef main():", i0 + 10)
    reg = asrc[i0:i1] if 0 <= i0 < i1 else ""
    c("G8e 等待分支/放弃/收尾那一组函数里不再出现 daemon.ack(（按条移除替代）",
      bool(reg) and "daemon.ack(" not in reg and "inbox_remove" in reg
      and "_nokey_flush" in reg,
      (bool(reg), reg.count("daemon.ack(")))
    if args.base:
        bsrc = _src("qq_daemon.py", args.base)
        reg_new = _region(src, "def inbox_ack") or ""
        reg_base = _region(bsrc, "def inbox_ack") or ""
        c("G8f inbox_ack 与基线逐字相同",
          reg_new == reg_base and bool(reg_base),
          "" if reg_new == reg_base else "有差异")
        h_new = "\n".join(ln for ln in src.splitlines()
                          if '"/ack"' in ln or "inbox_ack(body" in ln)
        h_base = "\n".join(ln for ln in bsrc.splitlines()
                           if '"/ack"' in ln or "inbox_ack(body" in ln)
        c("G8g /ack 处理分支与基线逐字相同", h_new == h_base and bool(h_base),
          "" if h_new == h_base else "有差异")


CASES = [t_gate, t_remove, t_source]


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
        elif ln.startswith("FAIL "):
            fails.append(ln[5:])
    return passes, fails, (r.stdout or ""), (r.stderr or "")


MUTATIONS = {
    # 去掉豁免（G1 红）
    "X1": {"files": [("qq_daemon.py",
                      "            if not self._is_owner_qq(user_id):\n"
                      "                if not pc[\"enabled\"]:\n",
                      "            if True:  # MUT X1\n"
                      "                if not pc[\"enabled\"]:\n")],
           "expect": ["G1"]},
    # 豁免放到黑名单前面（黑名单对主人失效）→ G5 红
    # （锚点带上后面几行：同一句黑名单判断在 qq_daemon.py 里另有一处，2026-12-17 主会话跑变异时查出）
    "X2": {"files": [("qq_daemon.py",
                      '        if str(user_id) in self._user_blacklist():\n'
                      '            return\n'
                      '\n'
                      '        if chat_type == "group":\n',
                      '        if str(user_id) in self._user_blacklist() and not self._is_owner_qq(user_id):  # MUT X2\n'
                      '            return\n'
                      '\n'
                      '        if chat_type == "group":\n')],
           "expect": ["G5"]},
    # 豁免写到了群聊分支 → G6 红
    "X3": {"files": [("qq_daemon.py",
                      '        if chat_type == "group":\n'
                      '            if not self._group_allowed(group_id):\n',
                      '        if chat_type == "group":\n'
                      '            if not self._group_allowed(group_id) '
                      'and not self._is_owner_qq(user_id):  # MUT X3\n')],
           "expect": ["G6a"]},
    # inbox_remove 里顺手把 acked_max 推上去 → G7 红
    "X4": {"files": [("qq_daemon.py",
                      "        removed, missing = [], []\n"
                      "        with self.lock:\n"
                      "            for i in want:\n",
                      "        removed, missing = [], []\n"
                      "        with self.lock:\n"
                      "            self.acked_max = max([self.acked_max] + want)  # MUT X4\n"
                      "            for i in want:\n")],
           "expect": ["G7b"]},
    # /inbox/remove 漏了令牌校验 → G7e 红
    "X5": {"files": [("qq_daemon.py",
                      "    def do_POST(self):\n"
                      "        if not self._check_token():\n"
                      '            return self._reply(401, {"ok": False, "error": "token 校验失败"})\n',
                      "    def do_POST(self):\n"
                      "        if not self._check_token() "
                      "and not self.path.startswith(\"/inbox/remove\"):  # MUT X5\n"
                      '            return self._reply(401, {"ok": False, "error": "token 校验失败"})\n')],
           "expect": ["G7e"]},
}


def main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 X1..X5）" % args.mutate)
            return 2
        dst = os.path.join(_TMP, "mut_%s" % args.mutate)
        shutil.copytree(SCRIPTS, dst, ignore=shutil.ignore_patterns("__pycache__"))
        for fname, old, new in mut["files"]:
            p = os.path.join(dst, fname)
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
              + ((" | " + extra[:200]) if (extra and not cond) else ""))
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
