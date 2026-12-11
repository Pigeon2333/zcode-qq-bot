# -*- coding: utf-8 -*-
"""冒烟：识图前预处理（缩图/动图取首帧）三键 + 数据备份进度回调与返回值
（A-4 批，2026-12-10）。

覆盖（对应派单 A-4 之一/之二、A-5 常量收拢）：
  1 两个开关都关：各种图经 _img_to_datauri（真实函数 + /image-file 桩通道）
    拿到的 data URI 与基线逐字节相同（同一份字节、同一个 mime——基线口径
    在本冒烟里现算，不依赖历史提交）；三个读取函数默认值 false/1024/false、
    坏值回默认、越界钳回。
  2 缩图开着：超限图等比缩到长边上限、比例不变；透明图输出仍是 PNG 且带
    alpha；未超限图字节不变；WebP 超限被重编码；坏字节/解不开的图原样
    返回并打 AGENT_VISION_PREP_FAIL reason=decode；PIL 导入失败打
    reason=import；动图 GIF 不被缩图重编码（防丢帧，只取首帧归动图开关）；
    带 EXIF 方向的 JPEG 先转正再缩（方向 3 / 6 / 8 逐值按象限像素核）；多帧
    JPEG（MPO，手机带副图的照片）按静止照片处理；长边恰好等于上限不重编码；
    像素超过上限的图不解码、原样送（图像库 load() 调用 0 次）。
  3 动图开关开着：GIF 变静态图（不再是 data:image/gif;）；合并转发记录
    那条路（record=True）照旧跳过 GIF（全 GIF 抛 _VisionNothing）、非 GIF
    不做转换；普通路径附转换后的 JPEG；后台表情描述走同一函数（开关全关
    时 URI 与基线逐字节一致）；像素超过上限同样不解码。
  4 备份：on_progress 回调 pct 严格递增 0–100、msg 非空，清单为空或只有
    一部分在场时完成那一条也到 100；失败时不报 100；回调抛异常不影响备份；返回 ok=True 且
    files 与实际备份条目一致、dir 存在；目标目录被占成文件 → ok=False 且
    error 不含路径，AGENT_BACKUP_FAIL 日志保留；不传回调时文件清单与带
    回调一致。
  5 常量收拢：新常量名都在、取值等于原值（每个常量一条）；三键在
    qq_common 的登记齐全。

隔离：import 被测模块前把 QQBOT_DATA_DIR 指到一次性临时目录；取图通道用
假 daemon（_request 返回临时文件路径），零联网；测试图用 PIL 现场生成；
跑完删临时目录。PIL 不可用时打印一行 SKIP 并以 0 退出。
用法：python BOT_REPORTS/_smoke_vision_prep.py
"""
import base64
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
sys.dont_write_bytecode = True
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

try:
    from PIL import Image  # noqa: F401
except Exception:
    print("SKIP PIL 不可用，识图预处理冒烟不跑")
    sys.exit(0)

# 数据目录隔离（必须在 import 被测模块之前生效）
_TMP = None
if not os.environ.get("QQBOT_DATA_DIR"):
    _TMP = tempfile.mkdtemp(prefix="qqbot_a4prep_iso_")
    os.environ["QQBOT_DATA_DIR"] = _TMP

sys.path.insert(0, os.path.join("plugins", "qq-bot", "scripts"))
import qq_bot_agent as A  # noqa: E402
import qq_common as C  # noqa: E402

DATA = os.environ["QQBOT_DATA_DIR"]
_OUR_TEMP = []
fails = []
n_pass = 0


def chk(name, cond, extra=""):
    global n_pass
    if cond:
        n_pass += 1
        print("PASS " + name)
    else:
        fails.append(name)
        print("FAIL " + name + (("  | " + str(extra)[:220]) if extra else ""))


def run(name, fn):
    """每条断言独立 try：被测模块缺函数（如对基线跑）时落 FAIL 而不是崩。"""
    try:
        fn()
    except Exception as e:
        chk(name, False, "EXC %r" % (e,))


@contextlib.contextmanager
def patched(obj, **kw):
    saved = {k: getattr(obj, k) for k in kw}
    for k, v in kw.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in saved.items():
            setattr(obj, k, v)


def set_reply_cfg(**kw):
    p = os.path.join(DATA, "reply_config.json")
    cur = {}
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                cur = json.load(f)
        except Exception:
            cur = {}
    cur.update(kw)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False)


def clear_reply_cfg():
    p = os.path.join(DATA, "reply_config.json")
    if os.path.isfile(p):
        os.remove(p)


def set_app_cfg(**kw):
    p = os.path.join(DATA, "app_config.json")
    cur = {}
    if os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                cur = json.load(f)
        except Exception:
            cur = {}
    cur.update(kw)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False)


class FakeDaemon:
    """/image-file 桩：url → 临时图片文件路径（照 NapCat 通道的返回形状）。"""

    def __init__(self, paths):
        self.paths = paths

    def _request(self, method, path, body=None, timeout=None):
        p = self.paths.get((body or {}).get("url"))
        if p and os.path.isfile(p):
            return {"ok": True, "path": p}
        return {"ok": False}


def decode_uri(uri):
    """data URI → (mime, bytes)。"""
    head, b64 = uri.split(";base64,", 1)
    return head[len("data:"):], base64.b64decode(b64)


def expected_uri(path):
    """基线口径（改动前的 _img_to_datauri）：magic 嗅探 mime + 原始字节。"""
    with open(path, "rb") as f:
        data = f.read()
    mime = "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        mime = "image/png"
    elif data[:3] == b"GIF":
        mime = "image/gif"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    return "data:%s;base64,%s" % (mime, base64.b64encode(data).decode("ascii"))


# ---------------- 测试图现场生成（PIL，全在临时目录） ----------------

IMG_DIR = tempfile.mkdtemp(prefix="qqbot_a4prep_img_")
_OUR_TEMP.append(IMG_DIR)

_IMGS = {}


def _mk(name, fn):
    p = os.path.join(IMG_DIR, name)
    fn(p)
    with open(p, "rb") as f:
        _IMGS[name] = f.read()
    return p


def _grad(w, h, alpha=False):
    im = Image.new("RGBA" if alpha else "RGB", (w, h))
    px = im.load()
    for y in range(h):
        for x in range(0, w, max(1, w // 64)):
            v = (x * 7 + y * 13) % 256
            px[x, y] = (v, 255 - v, (v * 3) % 256,
                        0 if (x + y) % 5 == 0 else 255) if alpha else \
                       (v, 255 - v, (v * 3) % 256)
    return im


def _save_exif(path, w, h, orientation):
    """带 EXIF 方向信息的 JPEG（手机照片的常见形态：像素按横向存，靠方向标签
    转正；Orientation=6 表示要顺时针转 90 度才正）。"""
    exif = Image.Exif()
    exif[274] = orientation
    _grad(w, h).save(path, format="JPEG", quality=90, exif=exif)


_QUAD = {"R": (255, 0, 0), "G": (0, 255, 0), "B": (0, 0, 255), "W": (255, 255, 255)}


def _save_quad_exif(path, orientation):
    """四块纯色的 2000×1500 图（左上红 / 右上绿 / 左下蓝 / 右下白）带 EXIF 方向：
    转对了没有，看输出四个象限中间的像素就知道（渐变图只看得出尺寸）。"""
    from PIL import ImageDraw
    im = Image.new("RGB", (2000, 1500))
    dr = ImageDraw.Draw(im)
    dr.rectangle([0, 0, 999, 749], fill=_QUAD["R"])
    dr.rectangle([1000, 0, 1999, 749], fill=_QUAD["G"])
    dr.rectangle([0, 750, 999, 1499], fill=_QUAD["B"])
    dr.rectangle([1000, 750, 1999, 1499], fill=_QUAD["W"])
    exif = Image.Exif()
    exif[274] = orientation
    im.save(path, format="JPEG", quality=92, exif=exif)


def _quad_name(im):
    """输出图四个象限（左上 / 右上 / 左下 / 右下）中间的像素各最接近哪种颜色。"""
    px = im.convert("RGB").load()
    w, h = im.size
    out = ""
    for fx, fy in ((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)):
        c = px[int(w * fx), int(h * fy)]
        out += min(_QUAD, key=lambda k: sum((a - b) ** 2 for a, b in zip(_QUAD[k], c)))
    return out


def _save_mpo(path, orientation, with_exif=True, small=False):
    """多帧 JPEG（MPO）：主图后面附一张小副图——手机带增益图 / 景深副图的照片
    就是这样存的。主图用四块纯色（同 _save_quad_exif），可不带 EXIF 方向；
    small=True 是长边不超限的 800×600。"""
    from PIL import ImageDraw
    im = Image.new("RGB", (2000, 1500))
    dr = ImageDraw.Draw(im)
    dr.rectangle([0, 0, 999, 749], fill=_QUAD["R"])
    dr.rectangle([1000, 0, 1999, 749], fill=_QUAD["G"])
    dr.rectangle([0, 750, 999, 1499], fill=_QUAD["B"])
    dr.rectangle([1000, 750, 1999, 1499], fill=_QUAD["W"])
    sub = Image.new("RGB", (200, 150), (30, 30, 200))
    if small:
        im = im.resize((800, 600))
        sub = sub.resize((80, 60))
    kw = {"save_all": True, "append_images": [sub], "quality": 92}
    if with_exif:
        exif = Image.Exif()
        exif[274] = orientation
        kw["exif"] = exif
    im.save(path, format="MPO", **kw)


IMGS = {
    "big_png.png": _mk("big_png.png", lambda p: _grad(2000, 1500).save(p, format="PNG")),
    "big_jpg.jpg": _mk("big_jpg.jpg", lambda p: _grad(2400, 1600).save(p, format="JPEG", quality=88)),
    "alpha_png.png": _mk("alpha_png.png", lambda p: _grad(1600, 1200, alpha=True).save(p, format="PNG")),
    "small_png.png": _mk("small_png.png", lambda p: _grad(800, 600).save(p, format="PNG")),
    "small_jpg.jpg": _mk("small_jpg.jpg", lambda p: _grad(800, 600).save(p, format="JPEG", quality=90)),
    "anim.gif": _mk("anim.gif", lambda p: [
        Image.new("RGB", (800, 600), (i * 80, 40, 0)) for i in range(3)
    ][0].save(p, format="GIF", save_all=True,
              append_images=[Image.new("RGB", (800, 600), (i * 80, 40, 0)) for i in range(1, 3)],
              duration=200, loop=0)),
    "webp.webp": _mk("webp.webp", lambda p: _grad(1300, 900).save(p, format="WEBP", quality=90)),
    "bad.png": _mk("bad.png", lambda p: open(p, "wb").write(
        b"\x89PNG\r\n\x1a\n" + b"\x00garbage_garbage_" * 100)),
    "trunc.jpg": _mk("trunc.jpg", lambda p: open(p, "wb").write(
        b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 1200)),
    "exif6.jpg": _mk("exif6.jpg", lambda p: _save_exif(p, 2000, 1500, 6)),
    "exact1024.png": _mk("exact1024.png", lambda p: _grad(1024, 768).save(p, format="PNG")),
    "anim_big.gif": _mk("anim_big.gif", lambda p: [
        Image.new("RGB", (1200, 900), (i * 80, 40, 0)) for i in range(3)
    ][0].save(p, format="GIF", save_all=True,
              append_images=[Image.new("RGB", (1200, 900), (i * 80, 40, 0)) for i in range(1, 3)],
              duration=200, loop=0)),
    "exif3.jpg": _mk("exif3.jpg", lambda p: _save_quad_exif(p, 3)),
    "exif8.jpg": _mk("exif8.jpg", lambda p: _save_quad_exif(p, 8)),
    "quad6.jpg": _mk("quad6.jpg", lambda p: _save_quad_exif(p, 6)),
    "mpo6.jpg": _mk("mpo6.jpg", lambda p: _save_mpo(p, 6)),
    "mpo_small.jpg": _mk("mpo_small.jpg", lambda p: _save_mpo(p, 1, with_exif=False, small=True)),
}
FD = FakeDaemon({"https://img.example/" + u: os.path.join(IMG_DIR, u)
                 for u in IMGS})
ALOG = []


def reset_fail_seen():
    getattr(A, "_VISION_PREP_FAIL_SEEN", set()).clear()


# ---------------- 1：两个开关都关（默认） ----------------

def t1():
    clear_reply_cfg()
    chk("1a 三读函数默认值 false/1024/false",
        A.vision_shrink_enabled() is False
        and A.vision_shrink_max_side() == 1024
        and A.vision_gif_first_frame() is False)
    set_reply_cfg(vision_shrink_max_side="abc")
    chk("1b max_side 坏值（非整数）回默认 1024", A.vision_shrink_max_side() == 1024)
    set_reply_cfg(vision_shrink_max_side=None)
    chk("1b2 max_side None 回默认 1024", A.vision_shrink_max_side() == 1024)
    set_reply_cfg(vision_shrink_max_side=100)
    chk("1c max_side 越界下限钳回 256", A.vision_shrink_max_side() == 256)
    set_reply_cfg(vision_shrink_max_side=9999)
    chk("1c2 max_side 越界上限钳回 4096", A.vision_shrink_max_side() == 4096)
    set_reply_cfg(vision_shrink_max_side=2048)
    chk("1c3 max_side 合法值 2048 原样", A.vision_shrink_max_side() == 2048)
    clear_reply_cfg()
    for name in ("big_png.png", "big_jpg.jpg", "anim.gif", "webp.webp",
                 "small_png.png", "small_jpg.jpg"):
        uri = A._img_to_datauri("https://img.example/" + name, daemon=FD)
        want = expected_uri(os.path.join(IMG_DIR, name))
        chk("1 两开关全关 data URI 与基线逐字节一致：%s" % name,
            uri == want and uri.split(";base64,")[0].startswith("data:image/"),
            uri[:60])
    # 带 EXIF 方向的（3 / 6 / 8）与多帧 JPEG（MPO）全关时同样逐字节不变
    for name in ("exif6.jpg", "exif3.jpg", "exif8.jpg", "quad6.jpg",
                 "mpo6.jpg", "mpo_small.jpg"):
        uri = A._img_to_datauri("https://img.example/" + name, daemon=FD)
        want = expected_uri(os.path.join(IMG_DIR, name))
        chk("1 两开关全关 data URI 与基线逐字节一致（带方向 / 多帧 JPEG）：%s" % name,
            uri == want and uri.split(";base64,")[0] == "data:image/jpeg", uri[:60])
    # 字节闸：1KB 以下仍不编（按原始字节判）
    tiny = os.path.join(IMG_DIR, "tiny.png")
    _grad(4, 4).save(tiny, format="PNG")
    chk("1 字节闸下限：1KB 以下小图回落原 URL",
        A._img_to_datauri("https://img.example/tiny.png", daemon=FakeDaemon(
            {"https://img.example/tiny.png": tiny})) == "https://img.example/tiny.png")


# ---------------- 2：缩图开着 ----------------

def _shrink_case(name):
    uri = A._img_to_datauri("https://img.example/" + name, daemon=FD)
    mime, payload = decode_uri(uri)
    im = Image.open(io.BytesIO(payload))
    return mime, payload, im


def t2():
    set_reply_cfg(vision_shrink_enabled=True)
    reset_fail_seen()
    mime, payload, im = _shrink_case("big_png.png")
    chk("2a 大PNG 缩到长边 1024、比例不变、重编码为 JPEG（不带透明）",
        im.size[0] == 1024
        and im.size[1] == int(round(1500 * 1024 / 2000))
        and mime == "image/jpeg" and im.mode == "RGB",
        (im.size, mime, im.mode))
    mime, payload, im = _shrink_case("big_jpg.jpg")
    chk("2b 大JPEG 缩到长边 1024（比例不变）",
        im.size[0] == 1024 and im.size[1] == int(round(1600 * 1024 / 2400)),
        im.size)
    mime, payload, im = _shrink_case("alpha_png.png")
    im.load()
    rgba = im.convert("RGBA")
    _px = rgba.load()
    alphas = [_px[x, y][3]
              for y in range(0, rgba.height, 61)
              for x in range(0, rgba.width, 67)]
    chk("2c 透明PNG 输出仍是 PNG 且 alpha 保留、长边 1024",
        mime == "image/png" and im.mode == "RGBA" and min(alphas) < 255
        and max(im.size) == 1024, (mime, im.mode, max(im.size)))
    uri_small = A._img_to_datauri("https://img.example/small_png.png", daemon=FD)
    chk("2d 未超限小图字节不变（不重编码）",
        uri_small == expected_uri(os.path.join(IMG_DIR, "small_png.png")))
    uri_small2 = A._img_to_datauri("https://img.example/small_jpg.jpg", daemon=FD)
    chk("2d2 未超限 JPEG 字节不变（不重编码）",
        uri_small2 == expected_uri(os.path.join(IMG_DIR, "small_jpg.jpg")))
    mime, _p, im = _shrink_case("webp.webp")
    chk("2e WebP 超限被重编码为 JPEG、长边 1024",
        mime == "image/jpeg" and max(im.size) == 1024, (mime, im.size))
    # 坏字节：原样返回 + reason=decode（先清 once 表再收日志）
    reset_fail_seen()
    with patched(A, out=lambda line: ALOG.append(str(line))):
        bad = A._vision_prep_bytes(_IMGS["bad.png"])
    chk("2f 坏字节原样返回并打 AGENT_VISION_PREP_FAIL reason=decode",
        bad[0] == _IMGS["bad.png"] and bad[1] == "image/png"
        and any("AGENT_VISION_PREP_FAIL reason=decode" in l for l in ALOG),
        (bad[1], ALOG[-2:]))
    reset_fail_seen()
    ALOG.clear()
    with patched(A, out=lambda line: ALOG.append(str(line))):
        tr = A._vision_prep_bytes(_IMGS["trunc.jpg"])
    chk("2g 截断 JPEG 解不开原样返回 + reason=decode",
        tr[0] == _IMGS["trunc.jpg"]
        and any("reason=decode" in l for l in ALOG), ALOG[-1:])
    # PIL 导入失败：原样返回 + reason=import（只拦包入口，PIL.Image 原样保存恢复）
    ALOG.clear()
    reset_fail_seen()
    _saved = {k: sys.modules.get(k) for k in ("PIL", "PIL.Image")}
    sys.modules["PIL"] = None
    try:
        with patched(A, out=lambda line: ALOG.append(str(line))):
            r = A._vision_prep_bytes(_IMGS["small_png.png"])
    finally:
        for k, v in _saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    chk("2h PIL 导入失败原样返回 + reason=import",
        r[0] == _IMGS["small_png.png"] and r[1] == "image/png"
        and any("AGENT_VISION_PREP_FAIL reason=import" in l for l in ALOG),
        ALOG[-2:])
    # 动图 GIF：缩图开着也不重编码（防丢帧；只取首帧归动图开关管）
    uri_gif = A._img_to_datauri("https://img.example/anim.gif", daemon=FD)
    chk("2i 动图 GIF 不被缩图重编码（字节不变）",
        uri_gif == expected_uri(os.path.join(IMG_DIR, "anim.gif")))
    # 端到端：经 _img_to_datauri 的桩通道拿缩图结果（接线检查）
    mime, _p, im = _shrink_case("big_png.png")
    chk("2j _img_to_datauri 接线：超限图真的变小（data URI mime=jpeg）",
        mime == "image/jpeg")
    # 带 EXIF 方向的 JPEG（手机照片常见）：先把方向烙进像素再缩——输出是竖版
    _src = Image.open(os.path.join(IMG_DIR, "exif6.jpg"))
    chk("2j2 夹具自检：测试图确实带 Orientation=6、像素按 2000×1500 横向存",
        _src.getexif().get(274) == 6 and _src.size == (2000, 1500), (_src.getexif().get(274), _src.size))
    mime, payload, im = _shrink_case("exif6.jpg")
    im.load()
    chk("2k 带 EXIF 方向的 JPEG 缩图后方向正确（竖版 768×1024，不是横版）",
        im.size == (768, 1024), im.size)
    chk("2k2 输出不再带方向标签（方向已烙进像素，模型端不会再转一次）",
        im.getexif().get(274) is None, im.getexif().get(274))
    # 方向值逐个核（四块纯色：转法错了象限就对不上；只看尺寸分不出 3 / 6 / 8）
    for name, want_quads, want_size in (("quad6.jpg", "BRWG", (768, 1024)),
                                        ("exif3.jpg", "WBGR", (1024, 768)),
                                        ("exif8.jpg", "GWRB", (768, 1024))):
        mime_q, _pl, im_q = _shrink_case(name)
        im_q.load()
        got_q = _quad_name(im_q)
        chk("2k3 方向转法逐值核对 %s：四个象限=%s、尺寸 %s" % (name, want_quads, want_size),
            got_q == want_quads and im_q.size == want_size and mime_q == "image/jpeg"
            and im_q.getexif().get(274) is None, (got_q, im_q.size, mime_q))
    # 多帧 JPEG（MPO）是带副图的静止照片：不算动图，照常转正与缩图
    _msrc = Image.open(os.path.join(IMG_DIR, "mpo6.jpg"))
    chk("2q 夹具自检：mpo6.jpg 确实是多帧 JPEG（format=MPO、2 帧、图像库判成动图、方向 6）",
        _msrc.format == "MPO" and getattr(_msrc, "n_frames", 1) == 2
        and bool(getattr(_msrc, "is_animated", False)) and _msrc.getexif().get(274) == 6,
        (_msrc.format, getattr(_msrc, "n_frames", 1), _msrc.getexif().get(274)))
    mime_m, _pl, im_m = _shrink_case("mpo6.jpg")
    im_m.load()
    chk("2q2 多帧 JPEG（MPO）按静止照片处理：缩图、转正（象限 BRWG）、单帧、不带方向标签",
        mime_m == "image/jpeg" and im_m.size == (768, 1024) and _quad_name(im_m) == "BRWG"
        and getattr(im_m, "n_frames", 1) == 1 and im_m.getexif().get(274) is None,
        (mime_m, im_m.size, _quad_name(im_m), getattr(im_m, "n_frames", 1)))
    r_ms = A._vision_prep_bytes(_IMGS["mpo6.jpg"])
    chk("2q3 多帧 JPEG 不记成动图（返回的动图标记为 False）", r_ms[2] is False, r_ms[2])
    r_msm = A._vision_prep_bytes(_IMGS["mpo_small.jpg"])
    chk("2q4 不超限的多帧 JPEG 原样返回同一个对象（副图不被丢）",
        r_msm[0] is _IMGS["mpo_small.jpg"] and r_msm[1] == "image/jpeg" and r_msm[2] is False,
        (r_msm[1], r_msm[2]))
    # 长边恰好等于上限：不重编码（同一个对象）
    r = A._vision_prep_bytes(_IMGS["exact1024.png"])
    chk("2l 长边恰好等于上限（1024）的图不重编码（返回同一个对象）",
        r[0] is _IMGS["exact1024.png"] and r[1] == "image/png" and r[2] is False,
        (r[1], r[2]))
    # 超限的多帧 GIF：缩图开着也不重编码（防丢帧）
    uri_ab = A._img_to_datauri("https://img.example/anim_big.gif", daemon=FD)
    chk("2m 超限的多帧 GIF 在缩图开着时不被重编码（字节不变）",
        uri_ab == expected_uri(os.path.join(IMG_DIR, "anim_big.gif")))
    # 像素闸：超过上限的图不解码、原样送（不算失败、不打日志）
    chk("2n 像素上限常量取值 6400 万（约 8000×8000）",
        getattr(A, "_VISION_PREP_MAX_PIXELS", None) == 64000000,
        getattr(A, "_VISION_PREP_MAX_PIXELS", None))
    ALOG.clear()
    reset_fail_seen()
    with patched(A, out=lambda line: ALOG.append(str(line)),
                 _VISION_PREP_MAX_PIXELS=1000000):
        r = A._vision_prep_bytes(_IMGS["big_png.png"])    # 2000×1500＝300 万像素
    chk("2o 像素超过上限的图：不解码、原样返回同一个对象、不打失败日志",
        r[0] is _IMGS["big_png.png"] and r[1] == "image/png" and r[2] is False
        and not ALOG, (r[1], r[2], ALOG[-1:]))
    # 「不解码」要有看得见的证据：图像库的 load() 一次都不许被调到
    import PIL.ImageFile as _IF
    _orig_load = _IF.ImageFile.load
    _loads = []

    def _counting_load(self, *a, **k):
        _loads.append(1)
        return _orig_load(self, *a, **k)

    with patched(A, _VISION_PREP_MAX_PIXELS=1000000), \
            patched(_IF.ImageFile, load=_counting_load):
        r = A._vision_prep_bytes(_IMGS["big_png.png"])
    _gated = len(_loads)
    _loads.clear()
    with patched(_IF.ImageFile, load=_counting_load):
        r2 = A._vision_prep_bytes(_IMGS["big_png.png"])
    chk("2o2 像素超过上限的图确实不解码（图像库 load() 调用 0 次；同一张图不挡时至少 1 次）",
        r[0] is _IMGS["big_png.png"] and _gated == 0 and len(_loads) >= 1
        and r2[0] is not _IMGS["big_png.png"], (_gated, len(_loads)))
    r = A._vision_prep_bytes(_IMGS["big_png.png"])
    chk("2p 上限恢复后同一张图照常缩图（返回的是新对象）", r[0] is not _IMGS["big_png.png"])
    clear_reply_cfg()


# ---------------- 3：动图取首帧开着 ----------------

def t3():
    set_reply_cfg(vision_gif_first_frame=True)
    reset_fail_seen()
    mime, payload, im = _shrink_case("anim.gif")
    im.load()
    chk("3a GIF 变静态图（不再是 image/gif）且单帧",
        mime in ("image/jpeg", "image/png") and getattr(im, "n_frames", 1) == 1,
        (mime, getattr(im, "n_frames", "?")))
    chk("3a2 GIF 尺寸不变（首帧 800×600）", im.size == (800, 600), im.size)
    # 像素闸对动图开关同样生效：超过上限不解码、原样返回（仍是 GIF、仍记动图）
    with patched(A, _VISION_PREP_MAX_PIXELS=1000):      # anim.gif 是 800×600＝48 万像素
        rg = A._vision_prep_bytes(_IMGS["anim.gif"])
    chk("3a3 动图开关开着、像素超过上限：不解码、原样返回（mime 仍是 image/gif）",
        rg[0] is _IMGS["anim.gif"] and rg[1] == "image/gif" and rg[2] is True, rg[1:])

    _MSGS = [{"role": "system", "content": "S"}, {"role": "user", "content": "U"}]

    def _cv_capture(urls, record):
        cap = {"parts": [], "raised": None}
        with patched(A, vision_model=lambda: "m1",
                     _vision_candidates=lambda pref: [("main", None, "m1", 0, 0)],
                     log_usage=lambda *a, **k: None):
            def _attempt(m, kv, vmsgs, th, mt):
                cap["parts"] = [p for p in vmsgs[1]["content"]
                                if isinstance(p, dict) and p.get("type") == "image_url"]
                return (200, {"choices": [{"message": {"content": "看到了"}}]})
            with patched(A, _vision_attempt=_attempt):
                try:
                    A.call_vision(_MSGS, urls, daemon=FD, record=record)
                except A._VisionNothing as e:
                    cap["raised"] = "nothing"
                except Exception as e:
                    cap["raised"] = repr(e)
        return cap

    cap = _cv_capture(["https://img.example/anim.gif"], True)
    chk("3c 转发记录全 GIF：照旧跳过（抛 _VisionNothing）",
        cap["raised"] == "nothing" and cap["parts"] == [], cap)
    cap = _cv_capture(["https://img.example/big_png.png"], True)
    chk("3d 转发记录非 GIF 不做转换（原字节直传）",
        cap["raised"] is None and len(cap["parts"]) == 1
        and cap["parts"][0]["image_url"]["url"]
        == expected_uri(os.path.join(IMG_DIR, "big_png.png")),
        (cap["raised"], len(cap["parts"])))
    cap = _cv_capture(["https://img.example/anim.gif"], False)
    chk("3e 普通路径 gif 开关开：附转换后的静态图",
        cap["raised"] is None and len(cap["parts"]) == 1
        and cap["parts"][0]["image_url"]["url"].startswith("data:image/jpeg;"),
        (cap["raised"], [p["image_url"]["url"][:24] for p in cap["parts"]]))
    # 后台表情描述走同一函数
    with patched(A, _chain_candidates=lambda: [("main", None, "m1", 0, 0)],
                 log_usage=lambda *a, **k: None):
        cap = {"uri": []}

        def _glm(model, vmsgs, **k):
            cap["uri"].append(vmsgs[1]["content"][1]["image_url"]["url"])
            return (200, {"choices": [{"message": {"content": "一只猫"}}]})

        with patched(A, glm_chat=_glm):
            A._vision_describe_file(os.path.join(IMG_DIR, "anim.gif"))
            chk("3f 表情描述 gif 开关开：URI 已转静态（非 image/gif）",
                cap["uri"] and not cap["uri"][0].startswith("data:image/gif;"),
                cap["uri"][:1])
            clear_reply_cfg()
            cap["uri"] = []
            A._vision_describe_file(os.path.join(IMG_DIR, "anim.gif"))
        chk("3g 表情描述两开关全关：URI 与基线逐字节一致（原 GIF 字节）",
            cap["uri"] and cap["uri"][0] == expected_uri(
                os.path.join(IMG_DIR, "anim.gif")),
            (cap["uri"][:1], expected_uri(os.path.join(IMG_DIR, "anim.gif"))[:60]))
    clear_reply_cfg()


# ---------------- 4：数据备份的进度回调与返回值 ----------------

def _touch(rel, text="a4prep"):
    p = os.path.join(DATA, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text + ":" + rel)


def _tree(root):
    out = {}
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            fp = os.path.join(dirpath, fn)
            rel = os.path.relpath(fp, root)
            with open(fp, "rb") as f:
                out[rel.replace("\\", "/")] = f.read()
    return out


def _expected_tree(names):
    """按备份口径推算应出现的文件集合：单文件 → basename；整目录 →
    <目录名>/<目录内相对路径>（copytree 保结构，备份根下带目录名前缀）。"""
    out = set()
    for nm in names:
        src = os.path.join(DATA, nm)
        if os.path.isdir(src):
            for dp, _d, fs in os.walk(src):
                for fn in fs:
                    fp = os.path.join(dp, fn)
                    out.add(os.path.join(os.path.basename(nm),
                            os.path.relpath(fp, src)).replace("\\", "/"))
        elif os.path.isfile(src):
            out.add(os.path.basename(nm))
    return out


def t4():
    for rel in ("personas/collection.json", "styles/current_style.md",
                "styles/evolved.json", "persona_routes.json",
                "memory_stream.jsonl", "group_reply_modes.json",
                "reply_config.json", "private_config.json",
                "group_whitelist.json", "model_chain.json",
                "model_routes.json", "app_config.json",
                "gsv_voices.json", "gsv_ft_models.json",
                "gsv_voices/v1.wav", "plugins_state.json",
                "plugins_data/hot_brief/x.json", "chat_import/s1/db.sqlite",
                "stickers.json", "member_profiles.json",
                "daily_summaries/d1.md", "device_ctrl_flow.json",
                "cron_tasks.json", "proactive_state.json",
                "usage_log.jsonl", ".last_review_pos"):
        _touch(rel)
    expect_names = [nm for nm in C.backup_files_for({})
                    if os.path.isdir(os.path.join(DATA, nm))
                    or os.path.isfile(os.path.join(DATA, nm))]

    prog = []
    set_app_cfg(backup_enabled=True)   # 不设 backup_dir：落默认 DATA_DIR/backups
    ALOG.clear()
    with patched(A, out=lambda line: ALOG.append(str(line))):
        r1 = A._backup_data(on_progress=lambda p, m: prog.append((p, m)))
    pcts = [p for p, _m in prog]
    chk("4a 回调 pct 严格递增、0–100、首 0 尾 100",
        all(isinstance(p, int) for p in pcts)
        and pcts == sorted(set(pcts)) and pcts and pcts[0] == 0 and pcts[-1] == 100
        and all(0 <= p <= 100 for p in pcts), pcts)
    msgs = [m for _p, m in prog]
    chk("4b 回调 msg 非空中文（开始/正在备份/完成）",
        msgs[0] == "开始备份数据" and msgs[-1] == "备份完成"
        and all(m for m in msgs)
        and sum(1 for m in msgs if m.startswith("正在备份")) == len(expect_names),
        msgs[:3])
    tree1 = _tree(r1["dir"]) if r1 and r1.get("ok") else {}
    chk("4c 返回 ok=True、files 与实际条目一致、dir 存在、文件清单齐",
        isinstance(r1, dict) and r1.get("ok") is True
        and r1.get("files") == len(expect_names)
        and os.path.isdir(r1.get("dir") or "")
        and len(tree1) > 0
        and set(tree1) == _expected_tree(expect_names),
        (r1, len(expect_names), sorted(set(tree1) ^ _expected_tree(expect_names))[:6]))
    chk("4e AGENT_BACKUP_OK/FAIL 日志行保留",
        any("AGENT_BACKUP_OK" in l for l in ALOG) and not any(
            "AGENT_BACKUP_FAIL" in l for l in ALOG), ALOG[-2:])

    # 失败：目标目录被占成文件 → ok=False，error 不含路径
    block = os.path.join(tempfile.mkdtemp(prefix="qqbot_a4prep_blk_"), "occupied")
    _OUR_TEMP.append(os.path.dirname(block))
    with open(block, "w", encoding="utf-8") as f:
        f.write("not a dir")
    set_app_cfg(backup_dir=block)
    ALOG.clear()
    with patched(A, out=lambda line: ALOG.append(str(line))):
        r2 = A._backup_data(on_progress=lambda p, m: None)
    chk("4d 目标目录占成文件：ok=False 且 error 不含路径",
        isinstance(r2, dict) and r2.get("ok") is False
        and isinstance(r2.get("error"), str) and r2["error"]
        and block not in r2["error"] and "/" not in r2["error"]
        and "\\" not in r2["error"], r2)
    chk("4e2 失败时 AGENT_BACKUP_FAIL 日志保留（真实异常进日志不进返回值）",
        any("AGENT_BACKUP_FAIL" in l for l in ALOG)
        and block not in " ".join(ALOG), ALOG[-1:])
    # 失败时不许报 100（进度卡见到 100 就当前已完成）
    prog2 = []
    ALOG.clear()
    with patched(A, out=lambda line: ALOG.append(str(line))):
        r2b = A._backup_data(on_progress=lambda p, m: prog2.append((p, m)))
    p2 = [p for p, _m in prog2]
    chk("4d2 失败时回调不报 100（序列里没有 100）、ok=False",
        isinstance(r2b, dict) and r2b.get("ok") is False
        and 100 not in p2 and p2 and p2[0] == 0, (p2, r2b))

    # 不传回调：文件清单与带回调一致
    b3 = tempfile.mkdtemp(prefix="qqbot_a4prep_b3_")
    _OUR_TEMP.append(b3)
    set_app_cfg(backup_dir=b3)
    r3 = A._backup_data()
    chk("4f 不传回调：返回值仍可用且文件清单与带回调一致",
        isinstance(r3, dict) and r3.get("ok") is True
        and r3.get("files") == len(expect_names)
        and _tree(r3["dir"]).keys() == tree1.keys()
        and _tree(r3["dir"]).get("reply_config.json")
            == tree1.get("reply_config.json"),
        (r3, len(tree1)))
    # 清单为空（所有组都取消勾选）：进度是 [0, 100]，不能停在 99
    b4 = tempfile.mkdtemp(prefix="qqbot_a4prep_b4_")
    _OUR_TEMP.append(b4)
    set_app_cfg(backup_dir=b4,
                backup_excluded=[g["group"] for g in C.BACKUP_GROUPS])
    prog4 = []
    r4 = A._backup_data(on_progress=lambda p, m: prog4.append((p, m)))
    chk("4g 清单为空：回调序列是 [0, 100]（完成那一条一定到 100）、ok=True、files=0",
        [p for p, _m in prog4] == [0, 100] and prog4[-1][1] == "备份完成"
        and isinstance(r4, dict) and r4.get("ok") is True and r4.get("files") == 0, prog4)
    # 清单末尾的几项不在场（可选的东西没装）：最后一条仍是 100、全程严格递增
    set_app_cfg(backup_dir=b4, backup_excluded=[])
    _gone = (".last_review_pos", "proactive_state.json", "cron_tasks.json")
    for rel in _gone:
        if os.path.isfile(os.path.join(DATA, rel)):
            os.remove(os.path.join(DATA, rel))
    try:
        prog5 = []
        r5 = A._backup_data(on_progress=lambda p, m: prog5.append((p, m)))
    finally:
        for rel in _gone:
            _touch(rel)
    p5 = [p for p, _m in prog5]
    chk("4h 清单末尾几项不在场：pct 严格递增、首 0 尾 100（不是停在 99）",
        len(p5) >= 3 and p5 == sorted(set(p5)) and p5[0] == 0 and p5[-1] == 100
        and prog5[-1][1] == "备份完成" and all(isinstance(p, int) and 0 <= p <= 100 for p in p5),
        prog5)
    chk("4h2 清单末尾几项不在场：files 等于在场的条目数、备份照常成功",
        isinstance(r5, dict) and r5.get("ok") is True
        and r5.get("files") == len(expect_names) - len(_gone), r5)

    # 回调抛异常：被吞，不影响备份本身
    def _evil(p, m):
        raise RuntimeError("测试夹具：回调炸了")

    r6 = A._backup_data(on_progress=_evil)
    chk("4i 回调抛异常被吞：备份照常完成（ok=True、文件数与正常一致）",
        isinstance(r6, dict) and r6.get("ok") is True
        and r6.get("files") == len(expect_names), r6)
    set_app_cfg(backup_dir="")
    clear_reply_cfg()


# ---------------- 5：常量收拢（静态断言，每常量一条） ----------------

def t5():
    _EXPECT = [
        ("_VISION_IMG_MIN_BYTES", 1024),
        ("_VISION_IMG_MAX_BYTES", 9 * 1024 * 1024),
        ("_VISION_IMGFILE_TIMEOUT", 30),
        ("_VISION_DIRECT_TIMEOUT", 15),
        ("_VISION_MAX_ATTACH", 4),
        ("_VISION_GIF_PREFIX", "data:image/gif;"),
        ("_VISION_HTTP_TIMEOUT", 60),
        ("_VISION_MIN_TOKENS", 1024),
        ("_VISION_THINK_RETRY_TOKENS", 2048),
        ("_VISION_TRUNC_RETRY_TOKENS", 8192),
        ("_VISION_CAP_TOKENS", 600),
        ("_VISION_COOL_NET", 60),
        ("_VISION_COOL_KEY", 900),
        ("_VISION_COOL_SOFT", 15),
        ("_VISION_QUEUE_EXPIRE", 180),
        ("_VISION_BYMID_MAX", 4000),
        ("_VISION_BYMID_TRIM", 1000),
        ("_VISION_BOOT_OBSERVE", 200),
        ("_VISION_POLL_GAP", 3),
        ("_VISION_CAP_GAP", 3),
        ("_VISION_CAP_YIELD_WAIT", 5),
        ("_VISION_CAP_IDLE_WAIT", 0.5),
        ("_VISION_CAP_ERR_WAIT", 3),
        ("_VISION_DAILY_LOG_GAP", 600),
        ("_VISION_WAIT_DESC", 4.0),
        ("_VISION_WAIT_DESC_POLL", 0.15),
        ("_VISION_DESC_MAX_CHARS", 80),
        ("_VISION_PROB_DEFAULT", 0.3),
        ("_VISION_CAP_DAILY_MIN", 0),
        ("_VISION_CAP_DAILY_MAX", 5000),
        ("_VISION_STICKER_FILE_MAX", 4 * 1024 * 1024),
        ("_VISION_STICKER_TIMEOUT", 45),
        ("_VISION_STICKER_TOKENS", 200),
        ("_VISION_STICKER_DESC_MAX", 30),
        ("_VISION_PROBE_SIZE", 128),
        ("_VISION_PROBE_TIMEOUT", 30),
        ("_VISION_PROBE_TOKENS", 64),
        ("_VISION_JPEG_QUALITY", 85),
        ("_VISION_PREP_MAX_PIXELS", 64000000),
        ("_STICKER_MENU_CAP_MAX", 200),
    ]
    for nm, val in _EXPECT:
        chk("5 常量 %s == %r" % (nm, val), getattr(A, nm, None) == val,
            getattr(A, nm, "<missing>"))
    chk("5 qq_common 三键登记 DEFAULTS",
        C.ARCH_V2_DEFAULTS.get("vision_shrink_enabled") is False
        and C.ARCH_V2_DEFAULTS.get("vision_shrink_max_side") == 1024
        and C.ARCH_V2_DEFAULTS.get("vision_gif_first_frame") is False)
    chk("5 qq_common BOOL_KEYS 含两个布尔键",
        "vision_shrink_enabled" in C.ARCH_V2_BOOL_KEYS
        and "vision_gif_first_frame" in C.ARCH_V2_BOOL_KEYS)
    chk("5 qq_common RANGES 钳制区间 (256, 4096)",
        C.ARCH_V2_RANGES.get("vision_shrink_max_side") == (256, 4096))


for _t in (t1, t2, t3, t5, t4):
    run("组 %s" % _t.__name__, _t)

print("SMOKE vision_prep: PASS=%d FAIL=%d" % (n_pass, len(fails)))


def _close_agent_log_handles():
    """关掉 agent import 时建好的文件日志句柄（usage 的 FileHandler 一直开着，
    Windows 下不关掉，临时数据目录里的 usage_log.jsonl 删不掉）。"""
    lg = getattr(A, "_usage_log", None)
    if lg is None:
        return
    for h in list(getattr(lg, "handlers", [])):
        try:
            h.close()
        except Exception:
            pass
        try:
            lg.removeHandler(h)
        except Exception:
            pass


_close_agent_log_handles()
if _OUR_TEMP:
    for d in _OUR_TEMP:
        shutil.rmtree(d, ignore_errors=True)
if _TMP:
    shutil.rmtree(_TMP, ignore_errors=True)
sys.exit(1 if fails else 0)
