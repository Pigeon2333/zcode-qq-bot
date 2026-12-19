"""WP-27a 冒烟：Anthropic Messages 接口适配（qq_anthropic.py + glm_chat 分支 +
供应商表/管理台登记）。

用法：
  python BOT_REPORTS/_smoke_anthropic_adapter.py
      对被测 scripts 目录（--scripts，缺省仓库当前版）跑 T1..T17 全部断言。
  python BOT_REPORTS/_smoke_anthropic_adapter.py --base <基线 scripts 目录>
      先在本进程对被测版跑一遍，再在子进程里对基线副本跑一遍，打印两边红绿
      （RED→GREEN：新能力断言对基线是红的、不变量断言两边都绿）。
  python BOT_REPORTS/_smoke_anthropic_adapter.py --mutate M1..M13
      在被测目录的临时副本上用「全文唯一精确文本片段替换」改坏一处实现再跑，
      预期名单里的断言 id 必须全红（变异被抓住）才算 PASS。

全部离线：唯一的 HTTP 服务端是本进程里起在 127.0.0.1 现取空闲端口上的假
Anthropic/OpenAI 服务端（记录收到的路径/请求头/请求体，按用例回应答），
不连任何真实模型服务与外网；数据目录隔离（QQBOT_DATA_DIR 指一次性目录，
名字带 qqbot_anthropic_iso_，跑完删）；地址闸在进程内换成放行桩（照
_smoke_modelhealth.py 的做法，跑完还原）；进程内出现的密钥全是 sk-fake-…
假值，供应商环境变量先清空、finally 还原。不碰任何启停函数、不起管理台/
管道/大脑进程（UiHandler 是进程内直调，不绑端口）。
"""
import argparse
import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_TMP = tempfile.mkdtemp(prefix="qqbot_anthropic_iso_")
os.environ["QQBOT_DATA_DIR"] = _TMP
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ap = argparse.ArgumentParser()
ap.add_argument("--scripts", default=os.path.join(REPO, "plugins", "qq-bot", "scripts"),
                help="被测 scripts 目录（仓库当前版或任意导出/变异副本）")
ap.add_argument("--base", default="",
                help="基线 scripts 目录（git archive 导出副本）；给了才跑基线对照")
ap.add_argument("--mutate", default="", help="M1..M13：在被测目录副本上改坏一处实现再跑")
args = ap.parse_args()

SCRIPTS = os.path.abspath(args.scripts)
sys.dont_write_bytecode = True
sys.path.insert(0, SCRIPTS)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import qq_common as C  # noqa: E402  （import 前 QQBOT_DATA_DIR 已指向临时目录）
import qq_bot_agent as A  # noqa: E402
import qq_admin_ui as U  # noqa: E402
import _ui_page  # noqa: E402  WP-36：取 qq_admin_ui「单文件形态」源码用

# qq_anthropic 是本单新模块：对基线（旧代码）跑时不存在 → 转换函数整组
# 记红（RED→GREEN 的「红」），端到端用例照跑（旧代码走旧的供应商回落）
try:
    import qq_anthropic as QQ_AN  # noqa: E402
except ImportError:
    QQ_AN = None

# 测试期间大脑的日志一律吞掉，不污染 PASS/FAIL 行
A.out = lambda *a, **k: None

# ------------------------------------------------- 硬性前置的自证（不碰启停）
# 本单测试不起任何组件进程、不调 power_on/off/ensure_*/stop_*；唯一端口是
# 下面的假 HTTP 服务端（现取空闲端口）。这里仍按规矩断言数据目录不在生产
# 目录下、生产端口绝不被显式占用。
_DATA_ABS = os.path.abspath(C.DATA_DIR)
assert "qq-bot-local" not in _DATA_ABS, "隔离失败：数据目录落在了生产目录 %s" % _DATA_ABS
_PROD_PORTS = (3001, 3002, 39763, 39764, 39765)

# ---------------------------------------------------------------- 环境变量卫生
# 本机可能本来就设着供应商密钥环境变量：进程内先全部清掉、finally 还原；
# 用例里出现的密钥全是 sk-fake-… 假值
_ENV_NAMES = ("ZHIPU_API_KEY", "DEEPSEEK_API_KEY", "KIMI_API_KEY",
              "MOONSHOT_API_KEY", "OPENAI_API_KEY", "XAI_API_KEY",
              "GROK_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
              "OPENCODE_API_KEY", "COMMANDCODE_API_KEY", "ANTHROPIC_API_KEY")
_ENV_SAVED = {}


def env_clear_all():
    for n in _ENV_NAMES:
        _ENV_SAVED[n] = os.environ.get(n)
        os.environ.pop(n, None)


def env_restore():
    for n, v in _ENV_SAVED.items():
        if v is None:
            os.environ.pop(n, None)
        else:
            os.environ[n] = v


# ---------------------------------------------------------------- 文件帮手
def _invalidate(path):
    A._JSON_CACHE["sig"].pop(path, None)
    A._JSON_CACHE["val"].pop(path, None)


def put_json(path, obj):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    _invalidate(path)


def del_path(path):
    try:
        os.remove(path)
    except OSError:
        pass
    _invalidate(path)


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


FAKE_ANT_KEY = "sk-fake-anthropic-key-000000000000"
FAKE_CUS_KEY = "sk-fake-custom-key-000000000000"
FAKE_ZPU_KEY = "sk-fake-zhipu-key-000000000000"
ANTH_KID = "k_an"
CUS_KID = "k_cu"


def put_keys(chain=None):
    """隔离目录里放密钥池（与可选的模型链）。两个条目的地址都指向当前
    假服务端（_CUR_PORT，start_fake 之后调用）——保证端到端用例一个包都
    不出本机、不碰官方地址。"""
    put_json(A.API_KEYS_PATH, {"primary": ANTH_KID, "keys": [
        {"id": ANTH_KID, "label": "ant", "key": FAKE_ANT_KEY,
         "provider": "anthropic",
         "base_url": "http://127.0.0.1:%d" % _CUR_PORT[0]},
        {"id": CUS_KID, "label": "cus", "key": FAKE_CUS_KEY,
         "provider": "custom",
         "base_url": "http://127.0.0.1:%d/v1" % _CUR_PORT[0]},
    ]})
    if chain is None:
        del_path(A.MODEL_CHAIN_PATH)
    else:
        put_json(A.MODEL_CHAIN_PATH, {"models": chain})
    A.RT.cooldowns.clear()
    A.RT.pinned = ""


# ---------------------------------------------------------------- 假服务端
class _FakeHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        ln = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(ln) if ln else b""  # 先读完请求体再回包
        rec = {"path": self.path, "body": body,
               "headers": {k.lower(): v for k, v in self.headers.items()}}
        self.server.records.append(rec)
        cfg = self.server.responses.get(self.path, self.server.default)
        status, ctype, payload = cfg
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):  # 静默访问日志
        pass


class FakeServer(ThreadingHTTPServer):
    daemon_threads = True


# 现取端口占位（put_keys 里的 custom base_url 引用它；每起一个假服务端更新）
_CUR_PORT = [0]


def start_fake(responses, default):
    srv = FakeServer(("127.0.0.1", 0), _FakeHandler)
    port = srv.server_address[1]
    assert port not in _PROD_PORTS, "假服务端抢到了生产端口 %d" % port
    srv.responses = responses
    srv.default = default
    srv.records = []
    _CUR_PORT[0] = port
    threading.Thread(target=srv.serve_forever, daemon=True, args=()).start()
    return srv, port


# 一条标准的 Messages 应答（T12 端到端用；带一个思考块夹在两段正文中间）
GOOD_MSG = {"id": "msg_e2e_1", "type": "message", "role": "assistant",
            "model": "ma-model",
            "content": [{"type": "text", "text": "你好"},
                        {"type": "thinking", "thinking": "思考内容不应外泄"},
                        {"type": "text", "text": "，在的"}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 11, "cache_creation_input_tokens": 3,
                      "cache_read_input_tokens": 4, "output_tokens": 7}}
GOOD_MSG_TEXT = "你好，在的"
ERR_401 = {"type": "error",
           "error": {"type": "authentication_error", "message": "invalid x-api-key"}}
ERR_529 = {"type": "error",
           "error": {"type": "overloaded_error", "message": "overloaded"}}
# 审核类拒绝的应答（构造的英文文案：取值没有对真实服务端验证过，只钉
# 「_cooldown_sec 认得出 moderation 这个词」这条规则）
ERR_MOD = {"type": "error",
           "error": {"type": "invalid_request_error",
                     "message": "Your prompt was flagged by our moderation "
                                "system. Please modify your prompt and try "
                                "again."}}


def openai_ok(text):
    """OpenAI 形状的最小 200 应答（custom 候选/T14 用）。"""
    return (200, "application/json", json.dumps(
        {"id": "cmpl-x", "object": "chat.completion", "created": 1,
         "model": "m", "choices": [{"index": 0,
                                    "message": {"role": "assistant",
                                                "content": text},
                                    "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 1, "completion_tokens": 2,
                   "total_tokens": 3}}).encode("utf-8"))


def jbody(raw):
    return json.loads(raw.decode("utf-8"))


# ---------------------------------------------------------------- UiHandler 直调
def ui_call(method, path, bodyq=None):
    """进程内直调 UiHandler（照 _smoke_routes.py 的写法；不绑端口）。"""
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


def reset_keys_file():
    del_path(U.KEYS_PATH if hasattr(U, "KEYS_PATH") else A.API_KEYS_PATH)


# ================================================================ T1–T11 转换函数
def _need_qq_an(c, tid):
    if QQ_AN is None:
        c("%s 旧代码没有 qq_anthropic 模块（转换函数整组不可验）" % tid, False)
        return True
    return False


def t_conv_basics(c):
    """T1–T8：to_anthropic / headers。"""
    if _need_qq_an(c, "T1"):
        return
    # T1 纯文字对话
    body = {"model": " mod-a ", "temperature": 0.85, "max_tokens": 600,
            "thinking": {"type": "disabled"},
            "messages": [{"role": "system", "content": "你是助手"},
                         {"role": "user", "content": "u1"},
                         {"role": "assistant", "content": "a1"},
                         {"role": "user", "content": "u2"}]}
    out = QQ_AN.to_anthropic(body)
    c("T1a 顶层只有 model/messages/max_tokens/system 四个键",
      set(out.keys()) == {"model", "messages", "max_tokens", "system"},
      sorted(out.keys()))
    c("T1b system 抽到顶层且去首尾空白", out.get("system") == "你是助手",
      out.get("system"))
    c("T1c 消息顺序与角色不变",
      [(m.get("role"), m.get("content")) for m in out.get("messages", [])]
      == [("user", "u1"), ("assistant", "a1"), ("user", "u2")],
      out.get("messages"))
    c("T1d model 取请求体里的值", out.get("model") == "mod-a", out.get("model"))

    # T2 两条 system；developer 当 system
    out2 = QQ_AN.to_anthropic({"model": "m", "messages": [
        {"role": "system", "content": "s1"},
        {"role": "developer", "content": "d1"},
        {"role": "user", "content": "hi"}]})
    c("T2a 两条系统消息按顺序用空行连接进顶层 system",
      out2.get("system") == "s1\n\nd1", repr(out2.get("system")))
    c("T2b developer 角色不进 messages、system/developer 都抽走",
      [m["role"] for m in out2["messages"]] == ["user"], out2["messages"])

    # T3 带图消息
    d64 = "aGVsbG8="
    img_body = {"model": "m", "messages": [{"role": "user", "content": [
        {"type": "text", "text": "看图"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + d64}},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,J1"}},
        {"type": "image_url", "image_url": {"url": "data:image/gif;base64,G1"}},
        {"type": "image_url", "image_url": {"url": "data:image/webp;base64,W1"}},
        {"type": "image_url",
         "image_url": {"url": "https://img.example.com/x.jpg"}},
    ]}]}
    out3 = QQ_AN.to_anthropic(img_body)
    blocks = out3["messages"][0]["content"]
    b64s = [b for b in blocks if isinstance(b, dict)
            and b.get("type") == "image"
            and isinstance(b.get("source"), dict)
            and b["source"].get("type") == "base64"]
    urls = [b for b in blocks if isinstance(b, dict)
            and b.get("type") == "image"
            and isinstance(b.get("source"), dict)
            and b["source"].get("type") == "url"]
    c("T3a 四种允许的媒体类型都转成 base64 来源且 media_type/data 正确",
      [(b["source"].get("media_type"), b["source"].get("data")) for b in b64s]
      == [("image/png", d64), ("image/jpeg", "J1"), ("image/gif", "G1"),
          ("image/webp", "W1")], b64s)
    c("T3b http 地址转 url 来源", urls == [
        {"type": "image", "source": {"type": "url",
                                     "url": "https://img.example.com/x.jpg"}}], urls)
    c("T3c 文本块仍在图片块前面",
      blocks[0] == {"type": "text", "text": "看图"}, blocks[:1])

    # T4 不支持的媒体类型
    try:
        QQ_AN.to_anthropic({"model": "m", "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": "秘密内容 XYZ"},
                {"type": "image_url",
                 "image_url": {"url": "data:image/bmp;base64,Qk1Q"}}]}]})
        raised = None
    except ValueError as e:
        raised = e
    c("T4a 不支持的媒体类型抛 ValueError", raised is not None, repr(raised))
    c("T4b 文案固定、不含消息内容",
      raised is not None and "秘密内容 XYZ" not in str(raised)
      and "Qk1Q" not in str(raised) and "bmp" not in str(raised), str(raised))
    try:
        # 同一条消息里带一个文本块：若图片被悄悄丢掉，消息不为空、不会以
        # 「消息列表为空」抛错——这条断言就只认「不支持的媒体类型」这一条路
        QQ_AN.to_anthropic({"model": "m", "messages": [{"role": "user", "content": [
            {"type": "text", "text": "留住这条消息"},
            {"type": "image_url",
             "image_url": {"url": "data:image/svg+xml;base64,PHN2Zw=="}}]}]})
        raised2 = None
    except ValueError as e:
        raised2 = e
    c("T4c 非 base64 图片的 data: 地址同样抛错不悄悄发", raised2 is not None,
      repr(raised2))

    # T5 空消息丢弃与校验
    out5 = QQ_AN.to_anthropic({"model": "m", "messages": [
        {"role": "user", "content": [{"type": "document",
                                      "document": {"source": {}}}]},
        {"role": "user", "content": "真的消息"}]})
    c("T5a 映射后一块都没有的消息被丢掉",
      [m["content"] for m in out5["messages"]] == ["真的消息"], out5["messages"])
    try:
        QQ_AN.to_anthropic({"model": "m", "messages": [
            {"role": "user", "content": [{"type": "unknown"}]}]})
        e5 = None
    except ValueError as ex:
        e5 = ex
    c("T5b 全部丢光 → ValueError", e5 is not None, repr(e5))
    try:
        QQ_AN.to_anthropic({"model": "m", "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "预填"}]})
        e6 = None
    except ValueError as ex:
        e6 = ex
    c("T5c 最后一条不是 user → ValueError", e6 is not None, repr(e6))
    try:
        QQ_AN.to_anthropic({"model": "", "messages": [
            {"role": "user", "content": "hi"}]})
        e7 = None
    except ValueError as ex:
        e7 = ex
    c("T5d model 为空 → ValueError", e7 is not None, repr(e7))

    # T6 不认识的键一律不带；max_tokens
    out6 = QQ_AN.to_anthropic({"model": "m", "temperature": 0.85,
                               "top_p": 0.9, "thinking": {"type": "enabled"},
                               "unknown_key": 1, "max_tokens": 321,
                               "messages": [{"role": "user", "content": "hi"}]})
    c("T6a temperature/thinking/未知键都不出现在结果里",
      not ({"temperature", "top_p", "thinking", "unknown_key"} & set(out6.keys())),
      sorted(out6.keys()))
    c("T6b max_tokens 沿用请求体里的值", out6.get("max_tokens") == 321,
      out6.get("max_tokens"))
    out6b = QQ_AN.to_anthropic({"model": "m", "messages": [
        {"role": "user", "content": "hi"}]})
    c("T6c 缺 max_tokens 用 600", out6b.get("max_tokens") == 600,
      out6b.get("max_tokens"))
    out6c = QQ_AN.to_anthropic({"model": "m", "max_tokens": 0, "messages": [
        {"role": "user", "content": "hi"}]})
    c("T6d max_tokens 至少 1", out6c.get("max_tokens") == 1,
      out6c.get("max_tokens"))

    # T7 tool/function 角色防御性转换
    out7 = QQ_AN.to_anthropic({"model": "m", "messages": [
        {"role": "user", "content": "hi"},
        {"role": "tool", "content": "工具输出文本"},
        {"role": "function", "content": "旧式工具输出"}]})
    m7 = out7["messages"]
    c("T7a tool/function 都降级成 user 文本块且内容带前缀",
      m7 == [{"role": "user", "content": "hi"},
             {"role": "user", "content": [
                 {"type": "text", "text": "[工具结果]\n工具输出文本"}]},
             {"role": "user", "content": [
                 {"type": "text", "text": "[工具结果]\n旧式工具输出"}]}], m7)

    # T8 headers
    hs = QQ_AN.headers(FAKE_ANT_KEY, "zcode-qq-bot/test")
    c("T8a 六个头都在且值正确（两个认证头同值、版本头、类型头、UA）",
      hs.get("Content-Type") == "application/json"
      and hs.get("Accept") == "application/json"
      and hs.get("x-api-key") == FAKE_ANT_KEY
      and hs.get("Authorization") == "Bearer " + FAKE_ANT_KEY
      and hs.get("anthropic-version") == QQ_AN.ANTHROPIC_VERSION
      and hs.get("User-Agent") == "zcode-qq-bot/test", hs)
    c("T8b 不含别的会话头", "x-opencode-session" not in hs, sorted(hs))
    # 常量的字面值钉死（独立审查的变异 RA5：改坏版本常量后上面两条自比照样
    # 绿）。这两个值是派单定的接口事实，不是随手可调的旋钮——网关实测要改时
    # 连同这两条一起改
    c("T8c 版本头的字面值是 2023-06-01", QQ_AN.ANTHROPIC_VERSION == "2023-06-01",
      QQ_AN.ANTHROPIC_VERSION)
    c("T8d 接口路径常量的字面值是 /v1/messages", QQ_AN.PATH == "/v1/messages",
      QQ_AN.PATH)


def t_from_anthropic(c):
    """T9–T11：from_anthropic。"""
    if _need_qq_an(c, "T9"):
        return
    # T9 正文拼接 + 思考块 + stop_reason 全表
    raw = {"id": "msg_9", "type": "message", "role": "assistant",
           "content": [{"type": "text", "text": "第一段"},
                       {"type": "thinking", "thinking": "内部推理"},
                       {"type": "redacted_thinking", "data": "xx"},
                       {"type": "text", "text": "第二段"}],
           "stop_reason": "end_turn", "usage": {"input_tokens": 1,
                                                "output_tokens": 2}}
    r9 = QQ_AN.from_anthropic(200, raw, "m9")
    c("T9a 两个文本块按序拼接成正文", r9["choices"][0]["message"]["content"]
      == "第一段第二段", r9["choices"][0]["message"])
    c("T9b thinking/redacted_thinking 不进正文",
      "内部推理" not in r9["choices"][0]["message"]["content"]
      and r9["choices"][0]["message"]["content"] == "第一段第二段",
      r9["choices"][0]["message"]["content"])
    sr_cases = [("end_turn", "stop"), ("max_tokens", "length"),
                ("tool_use", "tool_calls"), ("stop_sequence", "stop"),
                ("pause_turn", "stop"), ("refusal", "content_filter"),
                ("model_context_window_exceeded", "length")]
    bad = []
    for sr, want in sr_cases:
        got = QQ_AN.from_anthropic(200, dict(raw, stop_reason=sr), "m9")[
            "choices"][0]["finish_reason"]
        if got != want:
            bad.append((sr, got, want))
    c("T9c 七种 stop_reason 全部按映射表转换", not bad, bad)
    got_none = QQ_AN.from_anthropic(200, dict(raw, stop_reason=None), "m9")[
        "choices"][0]["finish_reason"]
    got_odd = QQ_AN.from_anthropic(200, dict(raw, stop_reason="weird"), "m9")[
        "choices"][0]["finish_reason"]
    c("T9d 缺失或未知的 stop_reason 回退 stop",
      got_none == "stop" and got_odd == "stop", (got_none, got_odd))
    c("T9e 外层形状：object/created/model/role/index 都在",
      r9.get("object") == "chat.completion" and isinstance(r9.get("created"), int)
      and r9.get("model") == "m9" and r9["choices"][0]["index"] == 0
      and r9["choices"][0]["message"]["role"] == "assistant", r9)

    # T10 用量
    u_yes = QQ_AN.from_anthropic(200, dict(raw, usage={
        "input_tokens": 10, "cache_creation_input_tokens": 3,
        "cache_read_input_tokens": 4, "output_tokens": 6}), "m9")["usage"]
    c("T10a 有缓存字段：prompt=三项和 completion=output total=和",
      u_yes == {"prompt_tokens": 17, "completion_tokens": 6, "total_tokens": 23},
      u_yes)
    u_no = QQ_AN.from_anthropic(200, dict(raw, usage={
        "input_tokens": 10, "output_tokens": 6}), "m9")["usage"]
    c("T10b 没有缓存字段按 0：prompt=input completion=output",
      u_no == {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16},
      u_no)

    # T11 错误与空正文
    r11 = QQ_AN.from_anthropic(401, ERR_401, "m9")
    c("T11a 401 的 error 字典转成 OpenAI 形状（type: message 拼接）",
      r11 == {"error": {"message": "authentication_error: invalid x-api-key",
                        "type": "authentication_error"}}, r11)
    r11b = QQ_AN.from_anthropic(500, "<html>gateway</html>", "m9")
    c("T11b 非字典 → 固定文案 invalid_response",
      r11b == {"error": {"message": "Anthropic 接口返回了无法识别的应答",
                         "type": "invalid_response"}}, r11b)
    r11c = QQ_AN.from_anthropic(200, {"type": "ping"}, "m9")
    c("T11c type 不是 message → 固定文案",
      r11c.get("error", {}).get("type") == "invalid_response", r11c)
    r11d = QQ_AN.from_anthropic(200, {"id": "e", "type": "message",
                                      "content": [], "usage": {}}, "m9")
    c("T11d 正文为空时 content 是空串（模型链换下一个候选的逻辑照旧生效）",
      r11d["choices"][0]["message"]["content"] == "", r11d)


# ================================================================ T12–T14 端到端
def t_e2e(c):
    """T12 端到端正常链路；T13 错误链路；T14 其余供应商逐字节不变。"""
    real_check = C.api_host_check
    C.api_host_check = lambda host: (True, "", "127.0.0.1", "")  # 放行回环
    try:
        # T14（其余供应商逐字节不变）放最前：对基线跑时它是不变量、两边都绿；
        # T12/T13 是新能力断言（对基线红）
        _t14(c)
        _t12(c)
        _t13(c)
    finally:
        C.api_host_check = real_check


def _t12(c):
    msgs = [{"role": "system", "content": "你是助手"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"}]
    srv, port = start_fake(
        {"/v1/messages": (200, "application/json",
                          json.dumps(GOOD_MSG).encode("utf-8"))},
        (500, "application/json", b"{}"))
    put_keys(chain=[{"model": "ma-model", "key": ANTH_KID}])
    try:
        model, text = A.call_glm_with_fallback(msgs, route="reply")
        recs = srv.records
        c("T12a 请求打到假服务端的 /v1/messages",
          len(recs) == 1 and recs[0]["path"] == "/v1/messages",
          [r["path"] for r in recs])
        if recs:
            hd = recs[0]["headers"]
            c("T12b 请求头如 T8（两个认证头同值、版本头、类型头、自报 UA、无会话头）",
              hd.get("x-api-key") == FAKE_ANT_KEY
              and hd.get("authorization") == "Bearer " + FAKE_ANT_KEY
              and hd.get("anthropic-version") == (QQ_AN.ANTHROPIC_VERSION if QQ_AN else "?")
              and hd.get("content-type") == "application/json"
              and hd.get("accept") == "application/json"
              and hd.get("user-agent") == "zcode-qq-bot/%s" % C.APP_VERSION
              and "x-opencode-session" not in hd,
              {k: v for k, v in hd.items() if k in
               ("x-api-key", "authorization", "anthropic-version",
                "content-type", "accept", "user-agent")})
            bj = jbody(recs[0]["body"])
            c("T12c 请求体如 T1 形状：顶层键、system 抽出、消息序、无 temperature/thinking",
              set(bj.keys()) == {"model", "messages", "max_tokens", "system"}
              and bj["system"] == "你是助手"
              and [(m["role"], m["content"]) for m in bj["messages"]]
              == [("user", "u1"), ("assistant", "a1"), ("user", "u2")]
              and "temperature" not in bj and "thinking" not in bj
              and isinstance(bj["max_tokens"], int) and bj["max_tokens"] >= 1,
              bj)
        c("T12d call_glm_with_fallback 返回的正文与假服务端给的一致（思考块不进正文）",
          model == "ma-model" and text == GOOD_MSG_TEXT, (model, text))
        usage_lines = [json.loads(x) for x in
                       read_text(A.USAGE_LOG_PATH).splitlines() if x.strip()]
        last = usage_lines[-1] if usage_lines else {}
        c("T12e usage_log 三个 token 数等于映射值（含缓存字段）",
          last.get("model") == "ma-model" and last.get("key") == ANTH_KID
          and last.get("prompt_tokens") == 18 and last.get("completion_tokens") == 7
          and last.get("total_tokens") == 25, last)
    finally:
        srv.shutdown()
        srv.server_close()


def _t13(c):
    # 401 → 该候选冷却、换下一个候选（custom 备胎接住）
    srv, port = start_fake(
        {"/v1/messages": (401, "application/json",
                          json.dumps(ERR_401).encode("utf-8")),
         "/v1/chat/completions": openai_ok("自定义备胎正文")},
        (500, "application/json", b"{}"))
    put_keys(chain=[{"model": "ma-model", "key": ANTH_KID},
                    {"model": "mc-model", "key": CUS_KID}])
    try:
        model, text = A.call_glm_with_fallback(
            [{"role": "user", "content": "hi"}], route="reply")
        c("T13a 401 的候选被冷却（cooldowns 里有 k_an:ma-model）",
          A.RT.cooldowns.get("%s:%s" % (ANTH_KID, "ma-model"), 0) > 0,
          dict(A.RT.cooldowns))
        c("T13b 自动换下一个候选：正文来自 custom 备胎",
          model == "mc-model" and text == "自定义备胎正文", (model, text))
    finally:
        srv.shutdown()
        srv.server_close()

    # 审核类拒绝（Anthropic 形状的 400、英文文案；独立审查可留 1）：不走
    # 「去掉热点段重试」（派单明确不覆盖），但也不许按默认冷却 5 分钟——
    # 它是单条消息的问题，不是模型不可用（_cooldown_sec 的 moderation 锚点）
    srv, port = start_fake(
        {"/v1/messages": (400, "application/json",
                          json.dumps(ERR_MOD).encode("utf-8")),
         "/v1/chat/completions": openai_ok("自定义备胎正文")},
        (500, "application/json", b"{}"))
    put_keys(chain=[{"model": "ma-model", "key": ANTH_KID},
                    {"model": "mc-model", "key": CUS_KID}])
    try:
        st_mod, data_mod = A.glm_chat(
            "ma-model", [{"role": "user", "content": "hi"}],
            key={"key": FAKE_ANT_KEY, "provider": "anthropic",
                 "base_url": "http://127.0.0.1:%d" % port})
        detail_mod = str(data_mod.get("error", {}).get("message", ""))[:80]
        c("T13h 审核类拒绝（Anthropic 形状的 400）：不认成热点段重试，冷却是 0 秒",
          st_mod == 400 and A.is_moderation_reject(st_mod, data_mod) is False
          and A._cooldown_sec(detail_mod) == 0,
          (st_mod, A.is_moderation_reject(st_mod, data_mod),
           A._cooldown_sec(detail_mod)))
        n0 = len(srv.records)
        model, text = A.call_glm_with_fallback(
            [{"role": "user", "content": "hi"}], route="reply")
        paths_mod = [r["path"] for r in srv.records[n0:]]
        ck_mod = "%s:%s" % (ANTH_KID, "ma-model")
        c("T13i 审核拒绝端到端：只发了一次就换下一个候选（不热点重试）、该候选不在冷却里",
          model == "mc-model" and text == "自定义备胎正文"
          and paths_mod.count("/v1/messages") == 1
          and paths_mod[-1] == "/v1/chat/completions"
          and A.RT.cooldowns.get(ck_mod, 0) <= time.time(),
          (model, paths_mod,
           round(A.RT.cooldowns.get(ck_mod, 0) - time.time())))
        c("T13j 别的 400 照旧默认冷却；原有的三个锚点不动",
          A._cooldown_sec("invalid_request_error: max_tokens: Field required")
          == A.COOLDOWN_SECONDS
          and A._cooldown_sec("敏感内容") == 0
          and A._cooldown_sec("contentfilter") == 0
          and A._cooldown_sec("Sensitive content detected") == 0,
          A._cooldown_sec("invalid_request_error: max_tokens: Field required"))
    finally:
        srv.shutdown()
        srv.server_close()

    # 529 → 归为服务端故障（直接返回 error dict + 链上冷却）
    srv, port = start_fake(
        {"/v1/messages": (529, "application/json",
                          json.dumps(ERR_529).encode("utf-8"))},
        (500, "application/json", b"{}"))
    put_keys(chain=[{"model": "ma-model", "key": ANTH_KID}])
    try:
        status, data = A.glm_chat("ma-model", [{"role": "user", "content": "hi"}],
                                  key={"key": FAKE_ANT_KEY, "provider": "anthropic",
                                       "base_url": "http://127.0.0.1:%d" % port})
        c("T13c glm_chat 直接返回 529 与 OpenAI 形状的 error",
          status == 529 and data.get("error", {}).get("type") == "overloaded_error",
          (status, data))
        c("T13d 529 归为服务端故障（健康度分类）",
          A._model_fail_category(status=529) == "server",
          A._model_fail_category(status=529))
        try:
            A.call_glm_with_fallback([{"role": "user", "content": "hi"}],
                                     route="reply")
            raised = None
        except RuntimeError as e:
            raised = e
        c("T13e 529 端到端：候选冷却、链上无备胎时报「模型链全部不可用」",
          raised is not None and "模型链全部不可用" in str(raised)
          and A.RT.cooldowns.get("%s:%s" % (ANTH_KID, "ma-model"), 0) > 0,
          (raised, dict(A.RT.cooldowns)))
    finally:
        srv.shutdown()
        srv.server_close()

    # HTML 应答 → 现有非 JSON 路径：glm_chat 抛 ValueError、链上不崩
    srv, port = start_fake(
        {"/v1/messages": (200, "text/html", b"<html><body>gateway</body></html>")},
        (500, "application/json", b"{}"))
    put_keys(chain=[{"model": "ma-model", "key": ANTH_KID}])
    try:
        try:
            A.glm_chat("ma-model", [{"role": "user", "content": "hi"}],
                       key={"key": FAKE_ANT_KEY, "provider": "anthropic",
                            "base_url": "http://127.0.0.1:%d" % port})
            verr = None
        except ValueError as e:
            verr = e
        c("T13f HTML 应答：glm_chat 按现有非 JSON 路径抛 ValueError",
          verr is not None, repr(verr))
        try:
            A.call_glm_with_fallback([{"role": "user", "content": "hi"}],
                                     route="reply")
            raised = None
        except RuntimeError as e:
            raised = e
        c("T13g HTML 端到端：链上按网络类失败处理、不崩（冷却后报链不可用）",
          raised is not None and "模型链全部不可用" in str(raised), str(raised))
    finally:
        srv.shutdown()
        srv.server_close()


def _t14(c):
    """其余供应商的请求体/请求头/路径与改动前逐字节相同（直接断言拼装结果）。"""
    msgs = [{"role": "user", "content": "ping"}]
    extra = {"thinking": {"type": "enabled", "level": "low"}, "max_tokens": 1234}
    # 旧拼装公式（改动前源码原样）：先固定四键再并 extra_body；
    # extra_body 里已有的键覆盖值、保留原键位，新键（thinking）追加在后
    srv, port = start_fake({}, (200, "application/json",
                                json.dumps({"ok": True}).encode("utf-8")))
    put_keys()
    try:
        # zhipu 也指向假服务端（dict 形 key 带 base_url）——请求一个都不出本机
        A.glm_chat("mz-model", list(msgs),
                   key={"key": FAKE_ZPU_KEY, "provider": "zhipu",
                        "base_url": "http://127.0.0.1:%d" % port},
                   extra_body=dict(extra))
        A.glm_chat("mc-model", list(msgs),
                   key={"key": FAKE_CUS_KEY, "provider": "custom",
                        "base_url": "http://127.0.0.1:%d/v1" % port},
                   extra_body=dict(extra))
        recs = {r["path"]: r for r in srv.records}

        want_z = json.dumps({"model": "mz-model", "messages": msgs,
                             "temperature": 0.85, "max_tokens": 1234,
                             "thinking": {"type": "enabled", "level": "low"},
                             }).encode("utf-8")
        rz = recs.get("/api/paas/v4/chat/completions")
        c("T14a zhipu 请求体与改动前逐字节相同",
          rz is not None and rz["body"] == want_z,
          None if rz is None else repr(rz["body"][:200]))
        c("T14b zhipu 请求头与改动前相同（三件套，无 Anthropic 头、无会话头）",
          rz is not None
          and rz["headers"].get("content-type") == "application/json"
          and rz["headers"].get("authorization") == "Bearer " + FAKE_ZPU_KEY
          and rz["headers"].get("user-agent") == "zcode-qq-bot/%s" % C.APP_VERSION
          and "x-opencode-session" not in rz["headers"]
          and "x-api-key" not in rz["headers"]
          and "anthropic-version" not in rz["headers"]
          and "accept" not in rz["headers"],
          None if rz is None else sorted(rz["headers"]))

        want_c = json.dumps({"model": "mc-model", "messages": msgs,
                             "temperature": 0.85, "max_tokens": 1234,
                             "thinking": {"type": "enabled", "level": "low"},
                             }).encode("utf-8")
        rc = recs.get("/v1/chat/completions")
        c("T14c custom 请求体与改动前逐字节相同",
          rc is not None and rc["body"] == want_c,
          None if rc is None else repr(rc["body"][:200]))
        c("T14d custom 请求头与改动前相同（custom 的 /v1 前缀路径也不变）",
          rc is not None
          and rc["headers"].get("authorization") == "Bearer " + FAKE_CUS_KEY
          and "x-opencode-session" not in rc["headers"]
          and "x-api-key" not in rc["headers"]
          and "anthropic-version" not in rc["headers"],
          None if rc is None else sorted(rc["headers"]))
    finally:
        srv.shutdown()
        srv.server_close()


# ================================================================ T15–T17 登记
def t_endpoint(c):
    """T15 地址纠偏；T16 provider_shape 与 is_anthropic 等价。"""
    if QQ_AN is None:
        c("T15 旧代码没有 anthropic 供应商（地址纠偏整组不可验）", False)
    else:
        c("T15a 地址以 /v1/messages 结尾 → 纠偏成 <前缀> + /v1/messages",
          C.provider_endpoint("anthropic", "https://relay.example.com/v1/messages")
          == ("https://relay.example.com", QQ_AN.PATH),
          C.provider_endpoint("anthropic", "https://relay.example.com/v1/messages"))
        c("T15b 地址以 /v1 结尾 → 同样落到 <前缀> + /v1/messages",
          C.provider_endpoint("anthropic", "https://relay.example.com/v1")
          == ("https://relay.example.com", QQ_AN.PATH),
          C.provider_endpoint("anthropic", "https://relay.example.com/v1"))
        c("T15c 只有域名 → 域名 + /v1/messages",
          C.provider_endpoint("anthropic", "https://relay.example.com")
          == ("https://relay.example.com", QQ_AN.PATH),
          C.provider_endpoint("anthropic", "https://relay.example.com"))
        c("T15d 留空 → 官方地址 + /v1/messages",
          C.provider_endpoint("anthropic", "")
          == ("https://api.anthropic.com", QQ_AN.PATH),
          C.provider_endpoint("anthropic", ""))
    # 别的供应商纠偏规则不动：/messages 对 zhipu 不是资源后缀，不剥
    c("T15e 非 anthropic 供应商不认 /messages 后缀（规则不动）",
      C.provider_endpoint("zhipu", "https://x.example.com/v1/messages")
      == ("https://x.example.com/v1/messages", "/api/paas/v4/chat/completions"),
      C.provider_endpoint("zhipu", "https://x.example.com/v1/messages"))

    want = {}
    for p in C.API_PROVIDERS:
        want[p] = ("anthropic" if p == "anthropic" else "openai")
    want["custom"] = "openai"
    want["nope"] = "openai"
    got = {p: C.provider_shape(p) for p in want}
    if not hasattr(C, "provider_shape"):
        c("T16a provider_shape 存在且按表返回形状", False, "旧代码无 provider_shape")
    else:
        c("T16a provider_shape：anthropic=anthropic，其余 9 家与 custom、未知=openai",
          got == want, got)
    if QQ_AN is None:
        c("T16b is_anthropic 与 provider_shape 等价", False, "旧代码无 qq_anthropic")
    else:
        eq = all(QQ_AN.is_anthropic(p) == (C.provider_shape(p) == "anthropic")
                 for p in list(C.API_PROVIDERS) + ["custom", "nope", "anthropic",
                                                   "Anthropic "])
        c("T16b is_anthropic 与 provider_shape(p)==\"anthropic\" 全输入等价",
          eq and QQ_AN.is_anthropic("anthropic")
          and not QQ_AN.is_anthropic("zhipu")
          and not QQ_AN.is_anthropic("custom"),
          [(p, QQ_AN.is_anthropic(p), C.provider_shape(p))
           for p in ("anthropic", "zhipu", "custom", "nope")])


def _page_js():
    # WP-36：经 _ui_page 取单文件形态再抠（副本目录旁要有 assets/ui-page.js，
    # 变异引擎里已摆一份；基线目录没有 assets 时原样返回、照旧能比）
    src = _ui_page.ui_source(SCRIPTS)
    m = re.search(r"<script>(.*)</script>", src, re.S)
    return m.group(1) if m else ""


def t_admin(c):
    """T17 管理台密钥页登记。"""
    # 地址闸（safe_api_host）对 *.example.com 放行（测试域名不依赖真实 DNS，
    # 本机离线解析不了）；环回 IP 字面量的判定仍走真闸（T17g 靠它红）
    real_safe = C.safe_api_host

    def _safe_stub(host):
        if str(host or "").endswith(".example.com"):
            return True
        return real_safe(host)

    C.safe_api_host = _safe_stub
    try:
        _t_admin(c)
    finally:
        C.safe_api_host = real_safe


def _t_admin(c):
    page = _page_js()
    c("T17a 供应商下拉里有 Anthropic（每条 Key 的下拉与新增下拉各一处）",
      page.count('value="anthropic"') >= 2
      and page.count(">Anthropic</option>") >= 2,
      page.count("anthropic"))
    c("T17b 选 Anthropic 时显示接口地址输入框（占位：留空用官方地址；可填中转）",
      ("v==='anthropic'" in page or "v===\"anthropic\"" in page)
      and "接口地址：留空用官方地址" in page,
      "nkbase onchange/placeholder")
    c("T17c 密钥页说明里出现「Anthropic（Anthropic 接口格式，可填中转地址）」",
      "Anthropic（Anthropic 接口格式，可填中转地址）" in page, "说明句")
    c("T17d 改名提示认识 Anthropic（不再落「自定义」）",
      "prov==='anthropic'?'Anthropic'" in page, "setKeyProvider toast")
    c("T17n 密钥页卡头的供应商清单里有 Anthropic（主会话补）",
      "支持智谱、DeepSeek、Kimi、OpenAI、Grok、Gemini、Anthropic、自定义" in page,
      "卡头")
    c("T17o 已有 Key 的下拉切到 Anthropic 时会问接口地址（留空＝官方地址，取消＝放弃修改）",
      "else if(prov==='anthropic'){" in page
      and "if(base_url===null){load();return}" in page
      and "留空用官方地址：" in page, "setKeyProvider")
    c("T17p 新手引导的「也支持」名单里有 Anthropic（「两家」指智谱与 DeepSeek，不动）",
      "也支持 Kimi / OpenAI / Grok / Gemini / Anthropic / 自定义" in page
      and "模型链已预置两家默认模型" in page, "wizard")

    reset_keys_file()
    r1 = ui_call("do_POST", "/api/keys/add",
                 {"label": "a1", "key": FAKE_ANT_KEY, "provider": "anthropic",
                  "base_url": ""})
    c("T17e /api/keys/add 接受 anthropic（不带地址）",
      r1 and r1[0][0] == 200 and r1[-1][1].get("ok") is True, r1)
    r2 = ui_call("do_POST", "/api/keys/add",
                 {"label": "a2", "key": FAKE_ANT_KEY + "1",
                  "provider": "anthropic",
                  "base_url": "https://relay.example.com/v1"})
    c("T17f /api/keys/add 接受 anthropic（带中转地址）",
      r2 and r2[0][0] == 200 and r2[-1][1].get("ok") is True, r2)
    r3 = ui_call("do_POST", "/api/keys/add",
                 {"label": "a3", "key": FAKE_ANT_KEY + "2",
                  "provider": "anthropic", "base_url": "http://127.0.0.1:9"})
    c("T17g anthropic 的地址过地址闸（环回被拒，且不是「供应商非法」）",
      r3 and r3[0][0] == 400 and "主机被拒绝" in str(r3[-1][1].get("error", "")), r3)
    r4 = ui_call("do_POST", "/api/keys/add",
                 {"label": "a4", "key": FAKE_ANT_KEY + "3",
                  "provider": "nope", "base_url": ""})
    c("T17h 拒绝未知供应商（白名单外）",
      r4 and r4[0][0] == 400 and "供应商非法" in str(r4[-1][1].get("error", "")), r4)

    rk = ui_call("do_GET", "/api/keys")
    keys = (rk[-1][1] or {}).get("keys", []) if rk else []
    ant = [k for k in keys if k.get("provider") == "anthropic"]
    c("T17i GET /api/keys 对 anthropic 回显 base_url（带地址的有、留空的没有）",
      len(ant) == 2 and ant[0].get("base_url") == ""
      and ant[1].get("base_url") == "https://relay.example.com/v1",
      ant)
    c("T17j 任何接口都不回显密钥（掩码在，明文不在）",
      all(k.get("mask", "").endswith("…") or "…" in k.get("mask", "")
          for k in keys)
      and FAKE_ANT_KEY not in json.dumps(rk[-1][1])
      and all(not str(k.get("mask", "")).startswith(FAKE_ANT_KEY[:20] + FAKE_ANT_KEY[-4:])
              for k in keys),
      [k.get("mask") for k in keys])

    # rename：切到 anthropic 可带地址；不带地址回落官方（清掉旧的）
    kid = ant[1]["id"]
    r5 = ui_call("do_POST", "/api/keys/rename",
                 {"id": kid, "provider": "anthropic", "base_url": ""})
    rk2 = ui_call("do_GET", "/api/keys")
    keys2 = (rk2[-1][1] or {}).get("keys", [])
    hit2 = [k for k in keys2 if k.get("id") == kid]
    c("T17k rename 到 anthropic 不带地址 → 清掉旧地址（回落官方）",
      r5 and r5[-1][1].get("ok") is True and hit2
      and hit2[0].get("base_url") == "" and hit2[0].get("provider") == "anthropic",
      hit2)
    r6 = ui_call("do_POST", "/api/keys/rename",
                 {"id": kid, "provider": "anthropic",
                  "base_url": "https://relay2.example.com"})
    rk3 = ui_call("do_GET", "/api/keys")
    hit3 = [k for k in (rk3[-1][1] or {}).get("keys", []) if k.get("id") == kid]
    c("T17l rename 到 anthropic 带地址 → 校验并保存",
      r6 and r6[-1][1].get("ok") is True
      and hit3 and hit3[0].get("base_url") == "https://relay2.example.com", hit3)

    # env_keys：设了 ANTHROPIC_API_KEY 时 /admin/status 的名单列得出 anthropic
    old = os.environ.get("ANTHROPIC_API_KEY")
    os.environ["ANTHROPIC_API_KEY"] = FAKE_ANT_KEY
    try:
        snap_env = [p for p in C.API_PROVIDERS if C.env_key(p)]
        c("T17m 设了环境变量时 env_keys 列得出 anthropic（只有名字，不含值）",
          "anthropic" in snap_env
          and all(v != FAKE_ANT_KEY for v in snap_env), snap_env)
    finally:
        if old is None:
            os.environ.pop("ANTHROPIC_API_KEY", None)
        else:
            os.environ["ANTHROPIC_API_KEY"] = old
    reset_keys_file()


# ================================================================ 用例清单与套件
_LOOP_HOSTS = ("127.0.0.1", "localhost", "::1")
_TRIPWIRE = {"hosts": [], "orig": None}


def install_tripwire():
    """出站绊线（主会话 12-16 加）：本冒烟一个字节都不许出本机——任何
    http.client 连接只要目标不是回环地址，就在建立连接之前抛错。施工方开发期
    有两次试跑把带假密钥的请求发到了官方域名（隔离目录里地址留空就回落官方
    地址），靠人盯不住，靠这道绊线。HTTPSConnection 的 connect 最终也调到
    这里（它 super().connect()），所以 http / https 都管住。"""
    import http.client
    orig = http.client.HTTPConnection.connect

    def guarded(self, *a, **k):
        host = str(getattr(self, "host", ""))
        _TRIPWIRE["hosts"].append(host)
        if host not in _LOOP_HOSTS:
            raise OSError("冒烟绊线：拒绝连接非回环地址 %r" % host)
        return orig(self, *a, **k)

    http.client.HTTPConnection.connect = guarded
    _TRIPWIRE["orig"] = orig
    _TRIPWIRE["hosts"] = []


def restore_tripwire():
    import http.client
    if _TRIPWIRE["orig"] is not None:
        http.client.HTTPConnection.connect = _TRIPWIRE["orig"]
        _TRIPWIRE["orig"] = None


def t_tripwire(c):
    """绊线自己要真的拦得住（非恒真）：对一个文档保留地址发起连接，应当在
    建立连接之前就被绊线抛错拦下——一个包都不会发出去。"""
    import http.client
    n0 = len(_TRIPWIRE["hosts"])
    conn = http.client.HTTPConnection("192.0.2.1", 9, timeout=1)
    try:
        conn.connect()
        c("T0a 出站绊线拦得住非回环地址", False, "没有被绊线拦下")
    except OSError as e:
        c("T0a 出站绊线拦得住非回环地址", "冒烟绊线" in str(e), repr(e)[:120])
    finally:
        try:
            conn.close()
        except Exception:
            pass
        # 这一次是绊线自己的试金石，不算进「用例期间的连接目标」
        del _TRIPWIRE["hosts"][n0:]


CASES = [t_tripwire, t_conv_basics, t_from_anthropic, t_e2e, t_endpoint, t_admin]


def run_suite():
    results = []

    def chk(name, cond, extra=""):
        results.append((name, bool(cond), str(extra)))

    env_clear_all()
    install_tripwire()
    try:
        for fn in CASES:
            try:
                fn(chk)
            except Exception as e:  # 单个用例崩了不拖垮整套
                chk("%s 用例执行抛异常" % getattr(fn, "__name__", "case"), False,
                    repr(e)[:200])
        hosts = _TRIPWIRE["hosts"]
        chk("T0b 端到端用例是在绊线底下跑的：有回环请求、且没有任何非回环目标",
            len(hosts) >= 1 and all(h in _LOOP_HOSTS for h in hosts),
            "连接尝试 %d 次；非回环目标：%r" % (len(hosts),
                                           sorted({h for h in hosts if h not in _LOOP_HOSTS})[:5]))
    finally:
        env_restore()
        restore_tripwire()
    return results


def run_child(scripts_dir, timeout=300):
    """在子进程里对另一份 scripts 跑全套断言，回 (PASS 行数, FAIL 名单, 输出)。"""
    r = subprocess.run([sys.executable, os.path.abspath(__file__),
                        "--scripts", scripts_dir],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout,
                       env=os.environ.copy())
    passes, fails = 0, []
    for ln in (r.stdout or "").splitlines():
        if ln.startswith("PASS "):
            passes += 1
        elif ln.startswith("FAIL "):
            fails.append(ln[5:])
    return passes, fails, (r.stdout or ""), (r.stderr or "")


# ---------------------------------------------------------------- 变异
MUTATIONS = {
    "M1": {
        # 转换时不抽 system
        "files": [("qq_anthropic.py",
                   '    if sys_parts:\n        out["system"] = "\\n\\n".join(sys_parts)\n'
                   '    return out',
                   '    return out  # MUT M1：不抽 system')],
        "expect": ["T1b", "T2a", "T12c"],
    },
    "M2": {
        # 思考块进了正文
        "files": [("qq_anthropic.py",
                   '            if isinstance(b, dict) and b.get("type") == "text" \\\n'
                   '                    and isinstance(b.get("text"), str):\n'
                   '                parts.append(b["text"])',
                   '            if isinstance(b, dict) and b.get("type") in ("text", "thinking", "redacted_thinking"):\n'
                   '                parts.append(str(b.get("text") or b.get("thinking") or ""))  # MUT M2')],
        "expect": ["T9b"],
    },
    "M3": {
        # temperature 被带上
        "files": [("qq_anthropic.py",
                   '    out = {"model": model, "messages": msgs, "max_tokens": mt}',
                   '    out = {"model": model, "messages": msgs, "max_tokens": mt,\n'
                   '            "temperature": 0.85}  # MUT M3')],
        "expect": ["T1a", "T6a", "T12c"],
    },
    "M4": {
        # 不支持的媒体类型被悄悄丢掉
        "files": [("qq_anthropic.py",
                   '        elif typ == "image_url":\n'
                   '            out.append(_image_block(b.get("image_url")))',
                   '        elif typ == "image_url":\n'
                   '            try:\n'
                   '                out.append(_image_block(b.get("image_url")))\n'
                   '            except ValueError:\n'
                   '                pass  # MUT M4')],
        "expect": ["T4a", "T4c"],
    },
    "M5": {
        # 用量不加缓存字段
        "files": [("qq_anthropic.py",
                   '        prompt = (_tok(u, "input_tokens")\n'
                   '                  + _tok(u, "cache_creation_input_tokens")\n'
                   '                  + _tok(u, "cache_read_input_tokens"))',
                   '        prompt = _tok(u, "input_tokens")  # MUT M5')],
        "expect": ["T10a"],
    },
    "M6": {
        # 请求头只带一个认证头
        "files": [("qq_anthropic.py",
                   '        "x-api-key": cred,\n        "Authorization": "Bearer " + cred,',
                   '        "Authorization": "Bearer " + cred,  # MUT M6')],
        "expect": ["T8a", "T12b"],
    },
    "M7": {
        # glm_chat 对非 anthropic 供应商也走了转换
        "files": [("qq_bot_agent.py",
                   "    _anth = qq_anthropic.is_anthropic(provider)",
                   "    _anth = True  # MUT M7")],
        "expect": ["T14a", "T14c"],
    },
    "M8": {
        # stop_reason 的 max_tokens 映射成 stop
        "files": [("qq_anthropic.py",
                   '    "max_tokens": "length",',
                   '    "max_tokens": "stop",  # MUT M8')],
        "expect": ["T9c"],
    },
    "M9": {
        # 已有 Key 的下拉切到 Anthropic 时不再问接口地址（回到「要补中转地址得先删再加」）
        "files": [("qq_admin_ui.py",
                   " else if(prov==='anthropic'){",
                   " else if(false&&prov==='anthropic'){")],
        "expect": ["T17o"],
    },
    "M10": {
        # _cooldown_sec 去掉 moderation 锚点（审核拒绝又回到默认冷却 5 分钟）
        "files": [("qq_bot_agent.py",
                   '            or "moderation" in d.lower():\n        return 0\n',
                   '            or False:  # MUT M10\n        return 0\n')],
        "expect": ["T13h", "T13i"],
    },
    "M11": {
        # 版本头的字面值被改坏（独立审查的变异 RA5）
        "files": [("qq_anthropic.py",
                   'ANTHROPIC_VERSION = "2023-06-01"',
                   'ANTHROPIC_VERSION = "2099-01-01"  # MUT M11')],
        "expect": ["T8c"],
    },
    "M12": {
        # 新手引导的「也支持」名单漏掉 Anthropic
        "files": [("qq_admin_ui.py",
                   "Grok / Gemini / Anthropic / 自定义（详见",
                   "Grok / Gemini / 自定义（详见")],
        "expect": ["T17p"],
    },
    "M13": {
        # 接口路径常量被改坏
        "files": [("qq_anthropic.py",
                   'PATH = "/v1/messages"',
                   'PATH = "/messages"  # MUT M13')],
        "expect": ["T8d"],
    },
}


def main():
    if args.mutate:
        mut = MUTATIONS.get(args.mutate)
        if not mut:
            print("FAIL 未知变异：%s（可选 M1..M13）" % args.mutate)
            return 2
        dst = os.path.join(_TMP, "mut_%s" % args.mutate)
        shutil.copytree(SCRIPTS, dst)
        # WP-36：副本目录旁摆一份 assets/ui-page.js，子进程的 _page_js()
        # 经 _ui_page.ui_source(副本目录) 还能把页面脚本拼回来
        _mut_assets = os.path.join(_TMP, "assets")
        os.makedirs(_mut_assets, exist_ok=True)
        shutil.copyfile(os.path.join(REPO, "plugins", "qq-bot", "assets", "ui-page.js"),
                        os.path.join(_mut_assets, "ui-page.js"))
        for fname, old, new in mut["files"]:
            p = os.path.join(dst, fname)
            # 通用换行读写：锚点片段按 \n 匹配；变异副本是临时产物，统一 LF
            if fname == "qq_admin_ui.py":
                # WP-36：先把副本那份转成单文件形态再改（页面脚本里的锚点靠它）
                s = _ui_page.ui_source(dst)
            else:
                s = io.open(p, "r", encoding="utf-8").read()
            n = s.count(old)
            if n != 1:
                # 锚点必须全文唯一：找不到或出现多次都不算「变异已应用」
                print("FAIL 变异%s 应用失败：锚点在 %s 里出现 %d 次（要求恰好 1 次）"
                      % (args.mutate, fname, n))
                return 2
            s = s.replace(old, new, 1)
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(s)
        try:
            passes, fails, _out, err = run_child(dst)
        except subprocess.TimeoutExpired:
            print("FAIL 变异%s 子进程超时" % args.mutate)
            return 2
        if not passes and not fails:
            print("FAIL 变异%s 子进程没产出断言行：%s" % (args.mutate, err[-300:]))
            return 2
        red_ids = {f.split(" ", 1)[0] for f in fails}
        caught = [e for e in mut["expect"] if e in red_ids]
        missed = [e for e in mut["expect"] if e not in caught]
        print("REDLIST 变异%s：%s" % (args.mutate, "；".join(fails)[:600]))
        if missed:
            print("FAIL 变异%s 逃逸：%s（红条数=%d）"
                  % (args.mutate, "，".join(missed), len(fails)))
            return 1
        print("PASS 变异%s 被捕获（%s）；红条数=%d"
              % (args.mutate, "，".join(caught), len(fails)))
        return 0

    passed, fails = 0, []
    for name, cond, extra in run_suite():
        print(("PASS " if cond else "FAIL ") + name
              + ((" | " + extra)[:200] if (extra and not cond) else ""))
        if cond:
            passed += 1
        else:
            fails.append(name)

    if args.base:
        try:
            bpass, bfails, bout, berr = run_child(args.base)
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
    try:
        code = main()
    finally:
        env_restore()
        # 收尾先把 agent 在 import 时挂上的 usage_log FileHandler 关掉
        # （句柄在本进程手里，不关 rmtree 删不动 usage_log.jsonl）
        import logging as _logging
        for _h in list(_logging.getLogger("usage").handlers):
            try:
                _h.close()
            except Exception:
                pass
        _logging.getLogger("usage").handlers.clear()
        shutil.rmtree(_TMP, ignore_errors=True)
    sys.exit(code)
