# -*- coding: utf-8 -*-
"""WP-36 测试帮手：给冒烟提供「单文件形态」的 qq_admin_ui.py 源码与 ui-page.js 文本。

背景（WP-36）：页面脚本从 qq_admin_ui.py 的 PAGE 挪到了 plugins/qq-bot/assets/ui-page.js，
工作区里 qq_admin_ui.py 的 PAGE 只剩一行外链标签
<script src="/ui-page.js?tk=__UITOKEN__"></script>。
既有冒烟大多「从 qq_admin_ui.py 源码正则抠 <script>…</script>」或「读整份源码做子串
断言」，改成经本模块的 ui_source(...) 取「单文件形态」（外链标签换回内联脚本块），
断言一字不动。

约定：
- 所有返回文本一律 CRLF→LF 归一（与 git archive 导出的基线一致，逐字节对照可直接比）。
- scripts_dir=None 时取仓库现行的 plugins/qq-bot/scripts；传基线目录时取那份。
  基线目录下没有 assets/ui-page.js（搬移前的形态）→ ui_source 原样返回那份 .py 源码。
- 单文件形态的源码里已经没有外链标签：ui_source 再被套用时 replace 找不到目标、
  原样返回——对「先转单文件形态再 mutate 再抽取」的变异链路是幂等的。
- 本模块只依赖标准库，不 import 被测模块；从仓库根目录或 BOT_REPORTS 目录跑都能用。
"""
import pathlib
import re

_TAG = '<script src="/ui-page.js?tk=__UITOKEN__"></script>'


def _norm(s):
    return s.replace("\r\n", "\n")


def _scripts_dir(scripts_dir=None):
    if scripts_dir:
        return pathlib.Path(scripts_dir)
    return pathlib.Path(__file__).resolve().parent.parent / "plugins" / "qq-bot" / "scripts"


def page_js(scripts_dir=None):
    """assets/ui-page.js 的文本（CRLF→LF 归一）。文件不存在/读失败返回空串。"""
    p = _scripts_dir(scripts_dir).parent / "assets" / "ui-page.js"
    try:
        return _norm(p.read_text(encoding="utf-8"))
    except OSError:
        return ""


def ui_source(scripts_dir=None):
    """「单文件形态」的 qq_admin_ui.py 源码（归一）：外链标签换回
    <script> + 换行 + 脚本内容 + </script>。scripts_dir 下没有 assets/ui-page.js
    （搬移前的基线）时原样返回那份 .py 源码——带 --base 的逐字节对照照旧能比。"""
    sd = _scripts_dir(scripts_dir)
    src = _norm((sd / "qq_admin_ui.py").read_text(encoding="utf-8"))
    js = page_js(scripts_dir)
    if not js:
        return src
    return src.replace(_TAG, "<script>\n" + js + "</script>")


def ui_source_real(scripts_dir=None):
    """真实的 qq_admin_ui.py 源码（归一），不做形态转换。"""
    return _norm((_scripts_dir(scripts_dir) / "qq_admin_ui.py").read_text(encoding="utf-8"))


def page_script(scripts_dir=None):
    """单文件形态源码里的内联 <script>…</script> 块内容（＝搬移前的页面脚本，归一）。
    ui-page.js 里没有 </script> 字面量、Python 部分也没有别的 script 标签，
    贪婪/非贪婪正则取到的都是同一块。找不到块时抛 SystemExit
    （与既有冒烟 page_blocks 的行为一致）。"""
    src = ui_source(scripts_dir)
    m = re.search(r"<script>(.*)</script>", src, re.S)
    if not m:
        raise SystemExit("单文件形态源码里找不到 <script> 块")
    return m.group(1)
