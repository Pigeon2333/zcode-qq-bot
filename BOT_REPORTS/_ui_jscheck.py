# -*- coding: utf-8 -*-
"""WP-36 起两步核页面脚本（PAGE JS 规矩）：
1) 对 plugins/qq-bot/assets/ui-page.js 整个文件 node --check（直接对文件，不落临时文件）；
2) 对 qq_admin_ui.py 里剩余的内联 <script>…</script> 块照旧逐块核对（应为 0 块）。
不往仓库里留任何临时文件（留在仓库会被安全扫描误报、拦提交）。
"""
import pathlib
import re
import subprocess
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ROOT = pathlib.Path(__file__).resolve().parent.parent
JS = ROOT / "plugins" / "qq-bot" / "assets" / "ui-page.js"
UI_PY = ROOT / "plugins" / "qq-bot" / "scripts" / "qq_admin_ui.py"

fails = 0

# 1) 独立的页面脚本文件整个核一遍
try:
    r = subprocess.run(["node", "--check", str(JS)], capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
except FileNotFoundError:
    fails += 1
    print("FAIL node 不在 PATH，ui-page.js 没核到")
else:
    n_lines = JS.read_text(encoding="utf-8").count("\n")
    if r.returncode == 0:
        print("PASS ui-page.js 文件 %d 行 node --check OK" % n_lines)
    else:
        fails += 1
        print("FAIL ui-page.js 文件 node --check（%d 行）" % n_lines)
        print(r.stderr[:800])

# 2) qq_admin_ui.py 里剩余的内联 <script>…</script> 块（页面脚本搬出后应为 0）
src = UI_PY.read_text(encoding="utf-8")
blocks = re.findall(r"<script>(.*?)</script>", src, re.S)
print("inline blocks: %d 个（应为 0）" % len(blocks))
for i, b in enumerate(blocks):
    # 不落临时文件：把块文本经 stdin 喂给 node --check --input-type=commonjs
    r = subprocess.run(["node", "--check", "--input-type=commonjs", "-"],
                       input=b, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    status = "OK" if r.returncode == 0 else "FAIL"
    print(i, "lines=%d" % b.count("\n"), status)
    if r.returncode != 0:
        fails += 1
        print(r.stderr[:800])

sys.exit(1 if fails else 0)
