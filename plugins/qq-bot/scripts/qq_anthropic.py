"""Anthropic Messages 接口形状转换（WP-27a）。

纯函数、零依赖：不 import 仓库里任何模块（尤其 qq_common，避免循环导入）。
OpenAI 形状的请求体与应答是机器人内部通用的形状，Anthropic Messages 的
请求与应答在这里互转；glm_chat 在供应商形状是 anthropic 时调用本模块。

接口字段以官方 SDK 源码为据，本地留档（只读查阅、不导入）：
D:/ZCode/qq-bot-tools/refs/anthropic_sdk/ 与 refs/anthropic_sdk_more/、
refs/anthropic_sdk_models/，取自 github.com/anthropics/anthropic-sdk-python
main 分支（2026-12-13）。应答顶层字段（id / type / usage 的四个 token 数）
在留档目录里没有单文件，出处是 WP27_design_notes.md「对着官方 SDK 源码核
过的事实」一节（2026-12-13 18:38 对 message.py / usage.py 核）。

不覆盖（派单明确不做）：工具调用（tools / tool_calls 不转换，tool 角色
消息只做防御性降级）、流式、思考参数（智谱形状的 thinking 在转换时丢弃）、
多模态里的文档块；内容审核拒绝按普通失败处理（换下一个候选）。

没有真实服务端验证过的两点（无密钥、官方地址本机网络不可达）：
anthropic-version 的取值（见常量注释）、两个认证头都带同一把密钥的写法。
"""

import time

# 版本头取 2023-06-01：官方 SDK 当前钉的是 2026-10-21（refs\
# anthropic_sdk_more\_constants.py:7 ANTHROPIC_API_VERSION），但中转/网关
# 按最早的稳定版本号放行的支持面最广，官方服务端对旧版本号长期兼容。
# 没有真实服务端验证过；网关实测不接受时改这里。
ANTHROPIC_VERSION = "2023-06-01"

# Messages 接口路径（SDK resources_messages_messages.py:1310
# self._post("/v1/messages", …)）。qq_common.API_PROVIDERS 里 anthropic 的
# path 与它一致；此常量供测试与文档对照。
PATH = "/v1/messages"

# base64 图片来源只认这四种媒体类型（SDK types_base64_image_source_param.py:15
# media_type: Literal["image/jpeg", "image/png", "image/gif", "image/webp"]）。
_IMAGE_MEDIA = ("image/jpeg", "image/png", "image/gif", "image/webp")

# stop_reason → OpenAI finish_reason（stop_reason 全部取值见 SDK
# types_stop_reason.py:5-7）；缺失或其它值 → stop。
_STOP_REASON_MAP = {
    "end_turn": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
    "stop_sequence": "stop",
    "pause_turn": "stop",
    "refusal": "content_filter",
    "model_context_window_exceeded": "length",
}


def is_anthropic(provider):
    """供应商是否走 Anthropic Messages 形状。与
    qq_common.provider_shape(provider) == "anthropic" 等价：供应商表里只有
    anthropic 登记了 shape="anthropic"，其余（含 custom 与未知名）都按
    openai。归一口径（strip + lower）与 provider_shape 一致。零依赖不
    import qq_common（glm_chat 已同时持有两个模块）；日后若有别家中转也
    登记 shape="anthropic"，这里要跟着改。"""
    return str(provider or "").strip().lower() == "anthropic"


def headers(cred, user_agent):
    """Messages 请求头。认证头两个都带同一把密钥：官方 SDK 当前只发
    Authorization: Bearer（refs/anthropic_sdk/_client.py:350-358
    auth_headers 合并 _bearer_auth 与 _api_key_auth，两者都拼 "Bearer "），
    X-Api-Key 只在它的头校验里还被认（_client.py:387-394）；老文档与多数
    中转网关认 x-api-key——两个都带对两边都成立（未对真实服务端验证过）。
    anthropic-version 见 ANTHROPIC_VERSION 注释。"""
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "x-api-key": cred,
        "Authorization": "Bearer " + cred,
        "anthropic-version": ANTHROPIC_VERSION,
        "User-Agent": user_agent,
    }


def to_anthropic(body):
    """OpenAI 形状请求体 → Messages 请求体。

    顶层只输出 model / messages / max_tokens（有系统内容时加 system）；
    temperature、thinking（智谱形状）与任何不认识的键一律丢弃（Messages
    接口的 create 签名里没有 temperature 等，见官方 SDK
    resources_messages_messages.py:1252-1280 的 create 签名）。system /
    developer 角色的
    消息抽出来拼成顶层 system（多条用空行连接）；user / assistant 按原
    顺序保留；连续同角色不合并（服务端会合并，见 SDK
    resources_messages_messages.py:151-157 的文档正文）。校验失败抛
    ValueError（文案固定、不带消息内容），让模型链换下一个候选。

    max_tokens：Messages 必填（resources_messages_messages.py:1251
    required_args）；取请求体里的值（整数，至少 1），没有就用 600。
    """
    if not isinstance(body, dict):
        raise ValueError("请求体不是对象")
    model = str(body.get("model") or "").strip()
    if not model:
        raise ValueError("模型名不能为空")
    try:
        mt = int(body.get("max_tokens"))
    except (TypeError, ValueError):
        mt = 600
    mt = max(1, mt)
    src = body.get("messages")
    src = src if isinstance(src, (list, tuple)) else []
    sys_parts = []
    msgs = []
    for m in src:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").strip().lower()
        content = m.get("content")
        if role in ("system", "developer"):
            t = _text_of(content)
            if t:
                sys_parts.append(t)
            continue
        if role in ("user", "assistant"):
            if isinstance(content, str):
                msgs.append({"role": role, "content": content})
            else:
                blocks = _blocks_of(content)
                if not blocks:
                    continue  # 映射后一块都没有：丢掉
                msgs.append({"role": role, "content": blocks})
            continue
        if role in ("tool", "function"):
            # 我们的代码不发工具字段；防御性处理成 user 文本块。
            msgs.append({"role": "user", "content": [
                {"type": "text", "text": "[工具结果]\n" + _text_of(content)}]})
            continue
        # 其它未知角色：跳过（不认识的形状一律不发）
    if not msgs:
        raise ValueError("转换后的消息列表为空")
    # 最后一条不是 user 时服务端当成「预填」，不支持的型号直接 400
    # （resources_messages_messages.py:163-168 的文档正文）。
    if msgs[-1].get("role") != "user":
        raise ValueError("最后一条消息必须是 user 角色（不支持预填）")
    out = {"model": model, "messages": msgs, "max_tokens": mt}
    if sys_parts:
        out["system"] = "\n\n".join(sys_parts)
    return out


def from_anthropic(status, raw, model):
    """Messages 应答/错误 → OpenAI 形状（glm_chat 的返回值）。

    status==200 且 raw 是字典且 type=="message" 才算成功：content 里
    type=="text" 的块按顺序拼成正文（thinking / redacted_thinking 等其它块
    不进正文——思考内容不得当聊天正文发出去）；stop_reason 映射见
    _STOP_REASON_MAP；用量 prompt_tokens=input_tokens+cache_creation_
    input_tokens+cache_read_input_tokens（缺的按 0）、completion_tokens=
    output_tokens（design notes 对 SDK usage.py 的核对结论）。正文为空时
    content 是空串（模型链「空正文换下一个候选」的逻辑照旧生效）。
    其余情形转成 OpenAI 形状的 error；应答不是 JSON 的 ValueError 由
    glm_chat 现有的 json.loads 解析处照旧抛出（不在本函数）。
    """
    if status == 200 and isinstance(raw, dict) and raw.get("type") == "message":
        parts = []
        for b in raw.get("content") or []:
            if isinstance(b, dict) and b.get("type") == "text" \
                    and isinstance(b.get("text"), str):
                parts.append(b["text"])
        u = raw.get("usage")
        u = u if isinstance(u, dict) else {}
        prompt = (_tok(u, "input_tokens")
                  + _tok(u, "cache_creation_input_tokens")
                  + _tok(u, "cache_read_input_tokens"))
        completion = _tok(u, "output_tokens")
        return {"id": str(raw.get("id") or ""),
                "object": "chat.completion",
                "created": int(time.time()),
                "model": str(model or ""),
                "choices": [{"index": 0,
                             "message": {"role": "assistant",
                                         "content": "".join(parts)},
                             "finish_reason":
                                 _STOP_REASON_MAP.get(raw.get("stop_reason"),
                                                      "stop")}],
                "usage": {"prompt_tokens": prompt,
                          "completion_tokens": completion,
                          "total_tokens": prompt + completion}}
    err = raw.get("error") if isinstance(raw, dict) else None
    if isinstance(err, dict):
        et = str(err.get("type") or "")
        em = str(err.get("message") or "")
        return {"error": {"message": ("%s: %s" % (et, em)) if et else em,
                          "type": et}}
    return {"error": {"message": "Anthropic 接口返回了无法识别的应答",
                      "type": "invalid_response"}}


def _text_of(content):
    """内容 → 纯文本（system/developer 抽取与 tool 防御性降级用）：
    字符串原样；块数组取 text 块的文本按换行拼接；其它形状 → 空串。"""
    if isinstance(content, str):
        return content
    parts = []
    for b in content if isinstance(content, (list, tuple)) else []:
        if isinstance(b, dict) and b.get("type") == "text" \
                and isinstance(b.get("text"), str):
            parts.append(b["text"])
    return "\n".join(parts)


def _blocks_of(content):
    """OpenAI 内容块数组 → Messages 内容块数组。text 块原样换形
    （SDK types_text_block_param.py:12-15：text + type:"text"）；image_url
    块转图片块（见 _image_block）；别的块类型跳过。"""
    out = []
    for b in content if isinstance(content, (list, tuple)) else []:
        if not isinstance(b, dict):
            continue
        typ = b.get("type")
        if typ == "text" and isinstance(b.get("text"), str):
            out.append({"type": "text", "text": b["text"]})
        elif typ == "image_url":
            out.append(_image_block(b.get("image_url")))
    return out


def _image_block(iu):
    """{"image_url":{"url":…}} → image 内容块。data:<媒体类型>;base64,<数据>
    → base64 来源（SDK types_base64_image_source_param.py:12-17）；http/https
    地址 → url 来源（types_url_image_source_param.py:8-11）。不支持的媒体
    类型与非 http(s)/data: 地址抛 ValueError——让模型链换下一个候选，
    不悄悄丢图；文案固定、不含消息内容。"""
    url = ""
    if isinstance(iu, dict):
        url = str(iu.get("url") or "")
    if url.startswith("http://") or url.startswith("https://"):
        return {"type": "image", "source": {"type": "url", "url": url}}
    if url.startswith("data:"):
        head, _sep, data = url.partition(",")
        meta = head[len("data:"):]
        if meta.endswith(";base64") and data:
            media = meta[:-len(";base64")]
            if media in _IMAGE_MEDIA:
                return {"type": "image", "source": {
                    "type": "base64", "media_type": media, "data": data}}
        raise ValueError("不支持的图片媒体类型（仅支持 jpeg/png/gif/webp）")
    raise ValueError("不支持的图片地址（仅支持 http/https 或 data: 地址）")


def _tok(u, key):
    """usage 字段取整数（缺字段 / 非数字按 0）。"""
    try:
        return int(u.get(key) or 0)
    except (TypeError, ValueError):
        return 0
