# -*- coding: utf-8 -*-
"""生成 QQ Bot 应用图标（app.ico）与插件图标（icon.png）。

用法：
    python dev/make_icons.py --src <源图路径> [--repo <仓库根目录，默认脚本所在仓库>]

做法：
    1. 读入源图（只读，不修改源图），检测非白像素构成的圆角方块包围盒与四边留白，
       保留原始留白为透明边距，绝不裁剪、不拉伸变形、不改动圆角方块内部像素颜色。
    2. 对包围盒四个角分别采样白→暗边界跃迁点并做中位数误差圆弧拟合，自动剔除
       内部为浅色图案（如人物亮色区域）的非完整圆弧角，取有效角中位数得到圆角半径，
       并按外沿抗锯齿过渡带做微幅内缩以彻底去除源图自带的白灰边。
    3. 以 8× 超采样绘制圆角矩形抗锯齿 Alpha 遮罩（仅控制圆角外白底透明）。
    4. 缩放去白边：在保留遮罩内部（alpha == 255）全部像素不变的前提下，对透明外区
       沿圆角矩形径向延拓邻近内侧边缘像素颜色，再对每个目标尺寸（16/24/32/48/
       64/128/256）分别从全分辨率原图缩放（RGB 用 LANCZOS，Alpha 缩小用 BOX
       精确面积积分以避免振铃，并将 alpha == 0 的输出像素清零），避免小尺寸出现白边或黑边。
    5. 写出三份确定性（幂等）产物：
       - plugins/qq-bot/icon.png（256×256 RGBA PNG）
       - plugins/qq-bot/assets/icon.png（与上面字节完全相同）
       - plugins/qq-bot/assets/app.ico（正方形七帧 16/24/32/48/64/128/256）
"""

from __future__ import annotations

import argparse
import io
import math
import pathlib
import statistics
import sys
from typing import Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

ICO_SIZES: Tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)
PNG_SIZE: int = 256
SUPERSAMPLE: int = 8
WHITE_LUMA_THRESH: float = 240.0
EDGE_MID_LUMA: float = 180.0
DARK_LUMA_THRESH: float = 200.0


def _luma(rgb: Tuple[int, int, int]) -> float:
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def _is_white(rgb: Tuple[int, int, int], thresh: float = WHITE_LUMA_THRESH) -> bool:
    return rgb[0] >= thresh and rgb[1] >= thresh and rgb[2] >= thresh


def detect_bbox(img_rgb: Image.Image, white_thresh: float = WHITE_LUMA_THRESH) -> Tuple[int, int, int, int]:
    """检测非白圆角方块的包围盒 (x0, y0, x1, y1)（半开区间）。"""
    w, h = img_rgb.size
    px = img_rgb.load()
    min_row_hits = max(3, int(w * 0.02))
    min_col_hits = max(3, int(h * 0.02))

    y0 = 0
    for y in range(h):
        hits = 0
        for x in range(w):
            if not _is_white(px[x, y], white_thresh):
                hits += 1
                if hits >= min_row_hits:
                    y0 = y
                    break
        else:
            continue
        break

    y1 = h
    for y in range(h - 1, -1, -1):
        hits = 0
        for x in range(w):
            if not _is_white(px[x, y], white_thresh):
                hits += 1
                if hits >= min_row_hits:
                    y1 = y + 1
                    break
        else:
            continue
        break

    x0 = 0
    for x in range(w):
        hits = 0
        for y in range(y0, y1):
            if not _is_white(px[x, y], white_thresh):
                hits += 1
                if hits >= min_col_hits:
                    x0 = x
                    break
        else:
            continue
        break

    x1 = w
    for x in range(w - 1, -1, -1):
        hits = 0
        for y in range(y0, y1):
            if not _is_white(px[x, y], white_thresh):
                hits += 1
                if hits >= min_col_hits:
                    x1 = x + 1
                    break
        else:
            continue
        break

    if x1 <= x0 or y1 <= y0:
        raise ValueError("未能从源图中检测到非白内容区域")
    return (x0, y0, x1, y1)


def _sample_corner_boundary(
    px,
    bbox: Tuple[int, int, int, int],
    corner: str,
    max_scan: int,
    mid_luma: float = EDGE_MID_LUMA,
) -> List[Tuple[float, float]]:
    """采样指定角的白→暗边界亚像素坐标 (u, v)，原点在包围盒角点。"""
    x0, y0, x1, y1 = bbox

    def get_px(u: int, v: int) -> Tuple[int, int, int]:
        if corner == "TL":
            return px[x0 + u, y0 + v]
        if corner == "TR":
            return px[x1 - 1 - u, y0 + v]
        if corner == "BL":
            return px[x0 + u, y1 - 1 - v]
        return px[x1 - 1 - u, y1 - 1 - v]

    pts: List[Tuple[float, float]] = []
    # 按行扫描：对每个 v，找到从白到暗的第一次跃迁 u
    for v in range(max_scan):
        if _luma(get_px(0, v)) < mid_luma:
            # 该行起始已是暗色，说明已经越过圆角切点
            if v > 2:
                break
            continue
        for u in range(1, max_scan):
            l1 = _luma(get_px(u, v))
            if l1 < mid_luma:
                l0 = _luma(get_px(u - 1, v))
                frac = (l0 - mid_luma) / (l0 - l1) if l0 > l1 else 0.0
                uf = (u - 1) + frac
                pts.append((uf + 0.5, v + 0.5))
                break

    # 按列扫描：补充垂直方向采样点
    for u in range(max_scan):
        if _luma(get_px(u, 0)) < mid_luma:
            if u > 2:
                break
            continue
        for v in range(1, max_scan):
            l1 = _luma(get_px(u, v))
            if l1 < mid_luma:
                l0 = _luma(get_px(u, v - 1))
                frac = (l0 - mid_luma) / (l0 - l1) if l0 > l1 else 0.0
                vf = (v - 1) + frac
                pts.append((u + 0.5, vf + 0.5))
                break

    return pts


def _fit_corner_radius(
    pts: Sequence[Tuple[float, float]],
    max_r: float,
) -> Optional[Tuple[float, float]]:
    """用中位数绝对径向误差拟合单角圆弧半径，返回 (best_r, med_err)。"""
    if len(pts) < 12:
        return None

    def score(radius: float) -> Tuple[float, int]:
        errs = [
            abs(math.hypot(u - radius, v - radius) - radius)
            for u, v in pts
            if u < radius and v < radius
        ]
        if len(errs) < max(8, len(pts) // 3):
            return (1e9, 0)
        return (statistics.median(errs), len(errs))

    # 粗搜索：步长 2px
    best_r = 0.0
    best_err = 1e9
    r_min = max(4.0, max_r * 0.03)
    r_hi = max_r * 0.98
    step = max(1.0, max_r / 120.0)
    r = r_min
    while r <= r_hi:
        err, _ = score(r)
        if err < best_err:
            best_err = err
            best_r = r
        r += step

    if best_err >= 1e8:
        return None

    # 细搜索：步长 0.25px
    lo = max(r_min, best_r - step * 2.0)
    hi = min(r_hi, best_r + step * 2.0)
    r = lo
    while r <= hi:
        err, _ = score(r)
        if err < best_err:
            best_err = err
            best_r = r
        r += 0.25

    return (best_r, best_err)


def _measure_anti_alias_inset(
    px,
    bbox: Tuple[int, int, int, int],
    valid_corners: Sequence[str],
    r_mid: float,
    max_inset: float,
) -> float:
    """测量有效深色角在 r_mid 内侧仍残留的白/浅灰抗锯齿过渡宽度。"""
    x0, y0, x1, y1 = bbox

    def get_px(corner: str, u: int, v: int) -> Tuple[int, int, int]:
        if corner == "TL":
            return px[x0 + u, y0 + v]
        if corner == "TR":
            return px[x1 - 1 - u, y0 + v]
        if corner == "BL":
            return px[x0 + u, y1 - 1 - v]
        return px[x1 - 1 - u, y1 - 1 - v]

    # 沿 15°..75° 圆弧检测源图亮过渡像素完全消失所需的最小半径增量
    step = 0.25
    cand = 0.0
    while cand <= max_inset + 1e-6:
        r_test = r_mid + cand
        bright_hits = 0
        total_samples = 0
        for corner in valid_corners:
            for deg in range(15, 76, 3):
                rad = math.radians(deg)
                # 检查距离圆弧内侧 0.75px 处的像素是否仍接近白/浅灰
                d_in = max(0.0, r_test - 0.75)
                u = int(r_test - d_in * math.cos(rad))
                v = int(r_test - d_in * math.sin(rad))
                if u < 0 or v < 0 or x0 + u >= x1 or y0 + v >= y1:
                    continue
                total_samples += 1
                if _luma(get_px(corner, u, v)) >= WHITE_LUMA_THRESH - 10.0:
                    bright_hits += 1
        # 当有效角上沿弧内侧浅色残留 < 3% 时认为白灰过渡带已清理干净
        if total_samples > 0 and bright_hits / total_samples <= 0.03:
            return round(cand, 2)
        cand += step
    return round(max_inset, 2)


def _corner_arc_dark_coverage(
    px,
    bbox: Tuple[int, int, int, int],
    corner: str,
    radius: float,
) -> float:
    """检查拟合圆弧 10°..80° 内侧 3px 处为深色的比例（剔除白脸颊等浅色内角）。"""
    x0, y0, x1, y1 = bbox

    def get_px(u: int, v: int) -> Tuple[int, int, int]:
        if corner == "TL":
            return px[x0 + u, y0 + v]
        if corner == "TR":
            return px[x1 - 1 - u, y0 + v]
        if corner == "BL":
            return px[x0 + u, y1 - 1 - v]
        return px[x1 - 1 - u, y1 - 1 - v]

    d_in = max(0.0, radius - 3.0)
    hits = 0
    total = 0
    for deg in range(10, 81, 5):
        rad = math.radians(deg)
        u = int(radius - d_in * math.cos(rad))
        v = int(radius - d_in * math.sin(rad))
        if u < 0 or v < 0 or x0 + u >= x1 or y0 + v >= y1:
            continue
        total += 1
        if _luma(get_px(u, v)) < DARK_LUMA_THRESH:
            hits += 1
    return hits / max(1, total)


def detect_corner_radius(
    img_rgb: Image.Image,
    bbox: Tuple[int, int, int, int],
) -> Dict[str, object]:
    """自动检测包围盒圆角半径，返回各角读数、拟合半径与微缩后的遮罩半径。"""
    x0, y0, x1, y1 = bbox
    bw, bh = x1 - x0, y1 - y0
    short_side = min(bw, bh)
    max_scan = short_side // 2
    px = img_rgb.load()

    corner_fits: Dict[str, Optional[Tuple[float, float, float]]] = {}
    for corner in ("TL", "TR", "BL", "BR"):
        pts = _sample_corner_boundary(px, bbox, corner, max_scan)
        fit = _fit_corner_radius(pts, float(max_scan))
        if fit is None:
            corner_fits[corner] = None
        else:
            cov = _corner_arc_dark_coverage(px, bbox, corner, fit[0])
            corner_fits[corner] = (fit[0], fit[1], cov)

    # 有效角筛选：拟合中位误差小、半径合理、且圆弧内侧绝大部分是深色（>= 80%）
    err_limit = max(2.5, short_side * 0.004)
    valid = [
        (c, fit[0], fit[1], fit[2])
        for c, fit in corner_fits.items()
        if fit is not None
        and fit[1] <= err_limit
        and fit[0] <= short_side * 0.48
        and fit[2] >= 0.80
    ]
    if not valid:
        # 回退：取覆盖率较高且误差最小的可拟合角
        non_none = [(c, fit[0], fit[1], fit[2]) for c, fit in corner_fits.items() if fit is not None]
        if not non_none:
            raise ValueError("未能从源图任何角落检测到圆角半径")
        non_none.sort(key=lambda item: (-item[3], item[2]))
        valid = non_none[:1]

    # 以误差最小角为基准过滤掉因局部前景凸起（如猫耳尖）导致半径偏离的角
    valid.sort(key=lambda item: item[2])
    anchor_r = valid[0][1]
    tol = max(3.0, short_side * 0.005)
    consistent = [item for item in valid if abs(item[1] - anchor_r) <= tol]
    if consistent:
        valid = consistent

    r_mid = float(statistics.median([item[1] for item in valid]))
    valid_names = [item[0] for item in valid]
    max_inset = max(1.0, min(2.5, short_side * 0.002))
    inset = _measure_anti_alias_inset(px, bbox, valid_names, r_mid, max_inset)
    r_mask = min(float(short_side) / 2.0, r_mid + inset)

    return {
        "corner_fits": corner_fits,
        "valid_corners": valid_names,
        "r_mid": round(r_mid, 2),
        "inset": round(inset, 2),
        "r_mask": round(r_mask, 2),
    }


def build_supersampled_mask(
    size: Tuple[int, int],
    bbox: Tuple[int, int, int, int],
    radius: float,
    supersample: int = SUPERSAMPLE,
) -> Image.Image:
    """用高倍超采样（默认 8×）绘制抗锯齿圆角矩形 Alpha 遮罩。"""
    w, h = size
    x0, y0, x1, y1 = bbox
    ss = max(8, int(supersample))
    hi = Image.new("L", (w * ss, h * ss), 0)
    draw = ImageDraw.Draw(hi)
    draw.rounded_rectangle(
        [x0 * ss, y0 * ss, x1 * ss - 1, y1 * ss - 1],
        radius=int(round(radius * ss)),
        fill=255,
    )
    return hi.resize((w, h), Image.Resampling.BOX)


def diagnose_mask(
    img_rgb: Image.Image,
    alpha: Image.Image,
    bbox: Tuple[int, int, int, int],
    radius: float,
    valid_corners: Sequence[str],
) -> Dict[str, object]:
    """统计遮罩质量诊断指标。"""
    w, h = img_rgb.size
    x0, y0, x1, y1 = bbox
    px_rgb = img_rgb.load()
    px_a = alpha.load()

    total_pixels = w * h
    opaque_white_all = 0
    transparent_dark_all = 0
    opaque_total = 0
    transparent_total = 0

    for y in range(h):
        for x in range(w):
            a = px_a[x, y]
            rgb = px_rgb[x, y]
            if a >= 128:
                opaque_total += 1
                if _is_white(rgb, WHITE_LUMA_THRESH):
                    opaque_white_all += 1
            else:
                transparent_total += 1
                if _luma(rgb) < DARK_LUMA_THRESH:
                    transparent_dark_all += 1

    # 额外统计有效深色圆角弧内侧 8px 窄带中「遮罩说不透明但像素仍是白」的比例
    # （排除图内文字/人物白脸颊等正常白色内容，聚焦检查圆角贴合度）
    arc_band_opaque = 0
    arc_band_white = 0
    arc_band_trans = 0
    arc_band_dark = 0
    r_int = int(math.ceil(radius)) + 2
    for corner in valid_corners:
        for u in range(min(r_int, x1 - x0)):
            for v in range(min(r_int, y1 - y0)):
                cx, cy = u + 0.5, v + 0.5
                if cx >= radius or cy >= radius:
                    continue
                d = math.hypot(cx - radius, cy - radius)
                if abs(d - radius) > 8.0:
                    continue
                if corner == "TL":
                    x, y = x0 + u, y0 + v
                elif corner == "TR":
                    x, y = x1 - 1 - u, y0 + v
                elif corner == "BL":
                    x, y = x0 + u, y1 - 1 - v
                else:
                    x, y = x1 - 1 - u, y1 - 1 - v
                a = px_a[x, y]
                rgb = px_rgb[x, y]
                if a >= 128:
                    arc_band_opaque += 1
                    if _is_white(rgb, WHITE_LUMA_THRESH):
                        arc_band_white += 1
                else:
                    arc_band_trans += 1
                    if _luma(rgb) < DARK_LUMA_THRESH:
                        arc_band_dark += 1

    return {
        "total_pixels": total_pixels,
        "opaque_total": opaque_total,
        "transparent_total": transparent_total,
        "opaque_white_all": opaque_white_all,
        "opaque_white_all_ratio": opaque_white_all / max(1, total_pixels),
        "transparent_dark_all": transparent_dark_all,
        "transparent_dark_all_ratio": transparent_dark_all / max(1, total_pixels),
        "valid_corner_arc_opaque": arc_band_opaque,
        "valid_corner_arc_white": arc_band_white,
        "valid_corner_arc_white_ratio": arc_band_white / max(1, arc_band_opaque),
        "valid_corner_arc_trans": arc_band_trans,
        "valid_corner_arc_dark": arc_band_dark,
        "valid_corner_arc_dark_ratio": arc_band_dark / max(1, arc_band_trans),
    }


def defringe_fill_rgb(
    img_rgb: Image.Image,
    alpha: Image.Image,
    bbox: Tuple[int, int, int, int],
    radius: float,
) -> Image.Image:
    """去白边预处理：仅填充透明外区（alpha < 128）的 RGB，不动内部不透明像素。

    将透明外区像素的 RGB 设为沿圆角矩形径向往内最近不透明边界像素的颜色，
    使后续 LANCZOS 缩放时在深色角不混入白边、在浅色角不混入黑边。
    """
    w, h = img_rgb.size
    x0, y0, x1, y1 = bbox
    out = img_rgb.copy()
    px_out = out.load()
    px_src = img_rgb.load()
    px_a = alpha.load()

    # 骨架矩形：圆角圆心轨迹范围
    core_x0 = x0 + radius
    core_x1 = x1 - radius
    core_y0 = y0 + radius
    core_y1 = y1 - radius
    # 采样点落在遮罩边界内侧 2px，确保取到纯净的内部边缘色
    inner_r = max(0.0, radius - 2.0)

    for y in range(h):
        py = y + 0.5
        for x in range(w):
            if px_a[x, y] >= 128:
                continue
            px = x + 0.5
            cx = min(max(px, core_x0), core_x1)
            cy = min(max(py, core_y0), core_y1)
            dx = px - cx
            dy = py - cy
            dist = math.hypot(dx, dy)
            if dist > 1e-6:
                scale = inner_r / dist
                sx = int(round(cx + dx * scale - 0.5))
                sy = int(round(cy + dy * scale - 0.5))
            else:
                sx, sy = x, y
            sx = min(max(sx, x0), x1 - 1)
            sy = min(max(sy, y0), y1 - 1)
            px_out[x, y] = px_src[sx, sy]

    return out


def pad_to_square(
    rgb: Image.Image,
    alpha: Image.Image,
) -> Tuple[Image.Image, Image.Image]:
    """若源图非正方形，不拉伸变形，居中放入正方形画布（仅补全透明边距）。"""
    w, h = rgb.size
    if w == h:
        return rgb, alpha
    side = max(w, h)
    ox = (side - w) // 2
    oy = (side - h) // 2

    sq_a = Image.new("L", (side, side), 0)
    sq_a.paste(alpha, (ox, oy))

    # RGB 画布用四周边界色延拓，避免新增边距引入白边
    sq_rgb = Image.new("RGB", (side, side), (0, 0, 0))
    sq_rgb.paste(rgb, (ox, oy))
    if ox > 0:
        left_strip = rgb.crop((0, 0, 1, h)).resize((ox, h), Image.Resampling.NEAREST)
        right_strip = rgb.crop((w - 1, 0, w, h)).resize((side - ox - w, h), Image.Resampling.NEAREST)
        sq_rgb.paste(left_strip, (0, oy))
        sq_rgb.paste(right_strip, (ox + w, oy))
    if oy > 0:
        top_strip = sq_rgb.crop((0, oy, side, oy + 1)).resize((side, oy), Image.Resampling.NEAREST)
        bot_strip = sq_rgb.crop((0, oy + h - 1, side, oy + h)).resize((side, side - oy - h), Image.Resampling.NEAREST)
        sq_rgb.paste(top_strip, (0, 0))
        sq_rgb.paste(bot_strip, (0, oy + h))
    return sq_rgb, sq_a


def resize_clean_rgba(
    filled_rgb: Image.Image,
    alpha: Image.Image,
    target_size: int,
) -> Image.Image:
    """将去白边预处理后的全分辨率 RGB 与 Alpha 分别缩放到目标尺寸并合并。"""
    sq_rgb, sq_a = pad_to_square(filled_rgb, alpha)
    if sq_rgb.size == (target_size, target_size):
        r_s = sq_rgb.copy()
        a_s = sq_a.copy()
    else:
        r_s = sq_rgb.resize((target_size, target_size), Image.Resampling.LANCZOS)
        # Alpha 缩小采用 BOX（精确面积覆盖积分，避免 LANCZOS 振铃把内部 255 震成 254 或把外部 0 震成非 0）
        a_filter = (
            Image.Resampling.BOX
            if target_size < sq_a.size[0]
            else Image.Resampling.BICUBIC
        )
        a_s = sq_a.resize((target_size, target_size), a_filter)

    out = r_s.convert("RGBA")
    out.putalpha(a_s)

    # 将完全透明像素的 RGB 规范为 (0, 0, 0)，干净且保证确定性压缩
    px = out.load()
    for y in range(target_size):
        for x in range(target_size):
            if px[x, y][3] == 0:
                px[x, y] = (0, 0, 0, 0)
    return out


def prepare_masked_source(src_path: pathlib.Path) -> Dict[str, object]:
    """读取源图并生成包围盒、圆角参数、超采样遮罩、去白边 RGB 及诊断信息。"""
    with Image.open(src_path) as raw:
        img_rgba = raw.convert("RGBA")
    img_rgb = img_rgba.convert("RGB")
    w, h = img_rgb.size

    bbox = detect_bbox(img_rgb)
    x0, y0, x1, y1 = bbox
    margins = {
        "left": x0,
        "top": y0,
        "right": w - x1,
        "bottom": h - y1,
    }

    rad_info = detect_corner_radius(img_rgb, bbox)
    r_mask = float(rad_info["r_mask"])
    alpha = build_supersampled_mask((w, h), bbox, r_mask, SUPERSAMPLE)
    diag = diagnose_mask(img_rgb, alpha, bbox, r_mask, rad_info["valid_corners"])
    filled_rgb = defringe_fill_rgb(img_rgb, alpha, bbox, r_mask)

    return {
        "size": (w, h),
        "bbox": bbox,
        "margins": margins,
        "radius": rad_info,
        "diagnostics": diag,
        "img_rgb": img_rgb,
        "alpha": alpha,
        "filled_rgb": filled_rgb,
    }


def render_icon_bytes(prepared: Dict[str, object]) -> Tuple[bytes, bytes]:
    """根据预处理结果生成确定性的 PNG 字节与 ICO 字节。"""
    filled_rgb: Image.Image = prepared["filled_rgb"]
    alpha: Image.Image = prepared["alpha"]

    frames: Dict[int, Image.Image] = {}
    for sz in ICO_SIZES:
        frames[sz] = resize_clean_rgba(filled_rgb, alpha, sz)

    png_buf = io.BytesIO()
    frames[PNG_SIZE].save(png_buf, format="PNG", optimize=True)
    png_bytes = png_buf.getvalue()

    ico_buf = io.BytesIO()
    largest = frames[ICO_SIZES[-1]]
    others = [frames[sz] for sz in ICO_SIZES[:-1]]
    largest.save(
        ico_buf,
        format="ICO",
        sizes=[(sz, sz) for sz in ICO_SIZES],
        append_images=others,
    )
    ico_bytes = ico_buf.getvalue()
    return png_bytes, ico_bytes


def generate_icons(src_path: pathlib.Path, repo_root: pathlib.Path) -> Dict[str, object]:
    """读取源图并在仓库目标位置写出三个图标文件，返回诊断与产出信息。"""
    prepared = prepare_masked_source(src_path)
    png_bytes, ico_bytes = render_icon_bytes(prepared)

    out_plugin_png = repo_root / "plugins" / "qq-bot" / "icon.png"
    out_assets_png = repo_root / "plugins" / "qq-bot" / "assets" / "icon.png"
    out_assets_ico = repo_root / "plugins" / "qq-bot" / "assets" / "app.ico"

    out_plugin_png.parent.mkdir(parents=True, exist_ok=True)
    out_assets_png.parent.mkdir(parents=True, exist_ok=True)

    out_plugin_png.write_bytes(png_bytes)
    out_assets_png.write_bytes(png_bytes)
    out_assets_ico.write_bytes(ico_bytes)

    return {
        "prepared": prepared,
        "outputs": {
            "plugin_png": out_plugin_png,
            "assets_png": out_assets_png,
            "assets_ico": out_assets_ico,
        },
        "sizes_bytes": {
            "plugin_png": len(png_bytes),
            "assets_png": len(png_bytes),
            "assets_ico": len(ico_bytes),
        },
    }


def _print_diagnostics(src_path: pathlib.Path, result: Dict[str, object]) -> None:
    prep = result["prepared"]
    rad = prep["radius"]
    diag = prep["diagnostics"]
    margins = prep["margins"]
    w, h = prep["size"]

    print(f"Source: {src_path} ({w}x{h})")
    print(f"BBox: {prep['bbox']} | Margins(L/T/R/B): "
          f"{margins['left']}/{margins['top']}/{margins['right']}/{margins['bottom']} px")
    fits_str = ", ".join(
        f"{c}={f[0]:.2f}(err={f[1]:.2f},cov={f[2]*100:.0f}%)" if f is not None else f"{c}=N/A"
        for c, f in rad["corner_fits"].items()
    )
    print(f"Corners: {fits_str}")
    print(f"Valid corners: {rad['valid_corners']} | R_mid={rad['r_mid']} px | "
          f"inset={rad['inset']} px | R_mask={rad['r_mask']} px (supersample={SUPERSAMPLE}x)")
    print(f"Diag[valid-corner 8px arc band]: "
          f"opaque_but_white={diag['valid_corner_arc_white']}/{diag['valid_corner_arc_opaque']} "
          f"({diag['valid_corner_arc_white_ratio']*100:.3f}%), "
          f"transparent_but_dark={diag['valid_corner_arc_dark']}/{diag['valid_corner_arc_trans']} "
          f"({diag['valid_corner_arc_dark_ratio']*100:.3f}%)")
    print(f"Diag[full canvas]: "
          f"opaque_but_white={diag['opaque_white_all']}/{diag['total_pixels']} "
          f"({diag['opaque_white_all_ratio']*100:.3f}%), "
          f"transparent_but_dark={diag['transparent_dark_all']}/{diag['total_pixels']} "
          f"({diag['transparent_dark_all_ratio']*100:.3f}%)")
    for k, p in result["outputs"].items():
        print(f"Wrote {k}: {p} ({result['sizes_bytes'][k]} bytes)")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="从白底圆角源图生成 QQ Bot 的 icon.png 与多帧 app.ico。"
    )
    parser.add_argument(
        "--src",
        required=True,
        help="源图路径（只读，不修改源图）。",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="仓库根目录，默认脚本所在仓库根目录。",
    )
    args = parser.parse_args(argv)

    src_path = pathlib.Path(args.src).expanduser().resolve()
    if not src_path.is_file():
        print(f"ERROR: 源图不存在：{src_path}", file=sys.stderr)
        return 1

    if args.repo:
        repo_root = pathlib.Path(args.repo).expanduser().resolve()
    else:
        repo_root = pathlib.Path(__file__).resolve().parent.parent

    result = generate_icons(src_path, repo_root)
    _print_diagnostics(src_path, result)
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
