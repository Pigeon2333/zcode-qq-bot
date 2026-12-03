# -*- coding: utf-8 -*-
"""图标生成脚本 dev/make_icons.py 与仓库图标产物的离线冒烟测试。

覆盖项：
1. 合成带留白的白底+深色圆角方块源图（不依赖用户本机图片），通过子进程运行
   dev/make_icons.py --src <tmp_src> --repo <tmp_repo>：
   - 三个目标文件生成且两份 icon.png 字节完全相同、256x256 RGBA
   - app.ico 恰好包含 16/24/32/48/64/128/256 七个正方形帧
   - 四角 alpha == 0、中心 alpha == 255
   - 圆角方块内部色块颜色与合成源图对应位置一致（未改内部像素）
   - 半透明边缘无白边（RGB 远离白色）
   - 四边透明边距与源图留白成比例（未裁切）
   - 重复运行两次三个文件字节完全一致（幂等）
   - 跑完在 finally 中精确删除临时目录
2. 对仓库内现有三个图标文件做只读核验（不重写它们）：
   - app.ico 七个正方形帧、两份 icon.png 字节一致、256x256 RGBA、四角透明且中心不透明

零联网，不触碰生产数据目录（~/.zcode-qq-bot）。
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys
import tempfile
from typing import List, Tuple

from PIL import Image, ImageDraw

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "dev" / "make_icons.py"
EXPECTED_SIZES: List[Tuple[int, int]] = [
    (16, 16),
    (24, 24),
    (32, 32),
    (48, 48),
    (64, 64),
    (128, 128),
    (256, 256),
]

passed = 0
failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        msg = f"PASS {name}" + (f" ({detail})" if detail else "")
    else:
        failed += 1
        msg = f"FAIL {name}" + (f" ({detail})" if detail else "")
    print(msg)


def _make_synthetic_source(path: pathlib.Path) -> dict:
    """生成 512x512 合成源图：白底、四边各留白 32px、深色圆角方块内含特征色块。"""
    w, h = 512, 512
    pad = 32
    radius = 80
    bg_dark = (42, 48, 64)
    accent_red = (196, 68, 72)
    accent_blue = (64, 140, 212)
    accent_white = (250, 250, 250)

    # 先以 4x 绘制再 BOX 缩小，得到自然抗锯齿的合成白底源图
    ss = 4
    hi = Image.new("RGB", (w * ss, h * ss), (255, 255, 255))
    draw = ImageDraw.Draw(hi)
    draw.rounded_rectangle(
        [pad * ss, pad * ss, (w - pad) * ss - 1, (h - pad) * ss - 1],
        radius=radius * ss,
        fill=bg_dark,
    )
    # 内部显著色块，用来断言缩放后对应位置颜色未被篡改
    draw.rectangle([160 * ss, 160 * ss, 240 * ss - 1, 240 * ss - 1], fill=accent_red)
    draw.rectangle([272 * ss, 160 * ss, 352 * ss - 1, 240 * ss - 1], fill=accent_blue)
    draw.rectangle([200 * ss, 280 * ss, 312 * ss - 1, 360 * ss - 1], fill=accent_white)

    src = hi.resize((w, h), Image.Resampling.BOX)
    src.save(path, format="PNG")
    return {
        "size": (w, h),
        "pad": pad,
        "radius": radius,
        "samples": [
            ("dark_interior", (120, 256), bg_dark),
            ("red_block", (200, 200), accent_red),
            ("blue_block", (312, 200), accent_blue),
            ("white_block", (256, 320), accent_white),
        ],
    }


def _measure_transparent_margins(img: Image.Image) -> Tuple[int, int, int, int]:
    """沿着中心十字线测量四边完全透明（alpha == 0）的边距像素数。"""
    w, h = img.size
    px = img.load()
    mx, my = w // 2, h // 2

    left = next((x for x in range(w) if px[x, my][3] > 0), w)
    right = next((x for x in range(w) if px[w - 1 - x, my][3] > 0), w)
    top = next((y for y in range(h) if px[mx, y][3] > 0), h)
    bottom = next((y for y in range(h) if px[mx, h - 1 - y][3] > 0), h)
    return (left, top, right, bottom)


def test_synthetic_pipeline() -> None:
    tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="qqbot_icons_iso_"))
    try:
        src_path = tmp_dir / "synthetic_src.png"
        fake_repo = tmp_dir / "repo"
        fake_repo.mkdir(parents=True, exist_ok=True)
        meta = _make_synthetic_source(src_path)

        cmd = [
            sys.executable,
            str(SCRIPT),
            "--src",
            str(src_path),
            "--repo",
            str(fake_repo),
        ]
        r1 = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        check(
            "synth_cli_run1_ok",
            r1.returncode == 0,
            f"rc={r1.returncode}" if r1.returncode == 0 else f"rc={r1.returncode} stderr={r1.stderr.strip()[:160]}",
        )
        if r1.returncode != 0:
            return

        p_plugin = fake_repo / "plugins" / "qq-bot" / "icon.png"
        p_assets = fake_repo / "plugins" / "qq-bot" / "assets" / "icon.png"
        p_ico = fake_repo / "plugins" / "qq-bot" / "assets" / "app.ico"

        check(
            "synth_outputs_exist",
            p_plugin.is_file() and p_assets.is_file() and p_ico.is_file(),
            f"png={p_plugin.stat().st_size if p_plugin.is_file() else 0}B ico={p_ico.stat().st_size if p_ico.is_file() else 0}B",
        )

        b_plugin_1 = p_plugin.read_bytes()
        b_assets_1 = p_assets.read_bytes()
        b_ico_1 = p_ico.read_bytes()
        check("synth_png_bytes_identical", b_plugin_1 == b_assets_1, f"{len(b_plugin_1)} bytes")

        with Image.open(p_plugin) as im_png:
            im_png.load()
            check(
                "synth_png_size_and_mode",
                im_png.size == (256, 256) and im_png.mode == "RGBA",
                f"size={im_png.size} mode={im_png.mode}",
            )
            px = im_png.load()
            corners_a = (px[0, 0][3], px[255, 0][3], px[0, 255][3], px[255, 255][3])
            center_a = px[128, 128][3]
            check(
                "synth_corners_transparent_center_opaque",
                corners_a == (0, 0, 0, 0) and center_a == 255,
                f"corners_a={corners_a} center_a={center_a}",
            )

            # 内部色块颜色保真（512 -> 256，对应位置坐标减半，允许 <= 2 量化误差）
            color_ok = True
            color_details = []
            for label, (sx, sy), expected_rgb in meta["samples"]:
                ox, oy = sx // 2, sy // 2
                got = px[ox, oy]
                diff = max(abs(got[i] - expected_rgb[i]) for i in range(3))
                if got[3] != 255 or diff > 2:
                    color_ok = False
                color_details.append(f"{label}:got={got[:3]} exp={expected_rgb} a={got[3]}")
            check("synth_interior_colors_preserved", color_ok, "; ".join(color_details))

            # 半透明边缘无白边（合成源图所有外沿都是深色 (42,48,64)）
            semi = [
                px[x, y]
                for y in range(256)
                for x in range(256)
                if 1 <= px[x, y][3] <= 254
            ]
            max_ch = max((max(p[0], p[1], p[2]) for p in semi), default=0)
            check(
                "synth_edges_no_white_fringe",
                len(semi) > 0 and max_ch < 160,
                f"semi_count={len(semi)} max_channel={max_ch}",
            )

            # 透明边距与源图留白成比例（32/512 -> 16/256，允许 +-1px 抗锯齿误差）
            expected_pad = int(round(meta["pad"] * 256 / meta["size"][0]))
            margins = _measure_transparent_margins(im_png)
            margins_ok = all(abs(m - expected_pad) <= 1 for m in margins)
            check(
                "synth_margins_proportional_no_crop",
                margins_ok,
                f"margins_LTRB={margins} expected~={expected_pad}",
            )

        with Image.open(p_ico) as im_ico:
            got_sizes = sorted(im_ico.ico.sizes())
            check(
                "synth_ico_sizes_exact_7",
                got_sizes == EXPECTED_SIZES,
                f"sizes={got_sizes}",
            )

        # 幂等性：再跑一次，三份产物字节完全一致
        r2 = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        check("synth_cli_run2_ok", r2.returncode == 0, f"rc={r2.returncode}")
        if r2.returncode == 0:
            same = (
                p_plugin.read_bytes() == b_plugin_1
                and p_assets.read_bytes() == b_assets_1
                and p_ico.read_bytes() == b_ico_1
            )
            check("synth_idempotent_bytes", same, "run1 == run2 for all 3 files")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_repo_icons_readonly() -> None:
    p_plugin = ROOT / "plugins" / "qq-bot" / "icon.png"
    p_assets = ROOT / "plugins" / "qq-bot" / "assets" / "icon.png"
    p_ico = ROOT / "plugins" / "qq-bot" / "assets" / "app.ico"

    exists = p_plugin.is_file() and p_assets.is_file() and p_ico.is_file()
    check("repo_icon_files_exist", exists, f"plugin={p_plugin.is_file()} assets={p_assets.is_file()} ico={p_ico.is_file()}")
    if not exists:
        return

    b_plugin = p_plugin.read_bytes()
    b_assets = p_assets.read_bytes()
    check("repo_png_bytes_identical", b_plugin == b_assets, f"{len(b_plugin)} bytes")

    with Image.open(p_plugin) as im_png:
        im_png.load()
        check(
            "repo_png_256_rgba",
            im_png.size == (256, 256) and im_png.mode == "RGBA",
            f"size={im_png.size} mode={im_png.mode}",
        )
        px = im_png.load()
        corners_a = (px[0, 0][3], px[255, 0][3], px[0, 255][3], px[255, 255][3])
        center_a = px[128, 128][3]
        check(
            "repo_png_corners_alpha0_center_opaque",
            corners_a == (0, 0, 0, 0) and center_a == 255,
            f"corners_a={corners_a} center_a={center_a}",
        )
        # 检查非右下象限（TL/TR/BL 深色圆角边）半透明边缘无近白像素
        dark_semi = [
            px[x, y]
            for y in range(256)
            for x in range(256)
            if not (x >= 128 and y >= 128) and 1 <= px[x, y][3] <= 254
        ]
        near_white = [p for p in dark_semi if p[0] >= 220 and p[1] >= 220 and p[2] >= 220]
        check(
            "repo_png_dark_corners_no_white_fringe",
            len(dark_semi) > 0 and len(near_white) == 0,
            f"dark_semi={len(dark_semi)} near_white={len(near_white)}",
        )

    with Image.open(p_ico) as im_ico:
        got_sizes = sorted(im_ico.ico.sizes())
        check("repo_ico_7_square_sizes", got_sizes == EXPECTED_SIZES, f"sizes={got_sizes}")


def main() -> int:
    check("script_exists", SCRIPT.is_file(), str(SCRIPT))
    if SCRIPT.is_file():
        test_synthetic_pipeline()
    test_repo_icons_readonly()
    print(f"SUMMARY: passed={passed} failed={failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
