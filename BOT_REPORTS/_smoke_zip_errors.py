#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_smoke_zip_errors.py — 插件 zip 异常口径（单号 P1-2）

钉住的规矩：
  1 三种坏包在 install_from_zip / preview_from_zip 都按「zip 包损坏」对外文案拒绝，
    异常不向上穿透：加密条目（zipfile 抛 RuntimeError）、不认识的压缩方法/版本
    （NotImplementedError）、损坏包（BadZipFile）。
  2 出错路径上的临时目录清干净（finally rmtree，不留 plugin-ins-* / plugin-pv-*）。
  3 成功路径行为不变（对照：正常小包 install / preview 照常成功、内容一致）。

跑法：python BOT_REPORTS/_smoke_zip_errors.py
  QQBOT_DATA_DIR 指到系统临时目录下的一次性目录（用完删），不读写生产数据目录；
  QQBOT_SCRIPTS_DIR 可覆盖被测 scripts 目录（基线 / 变异副本对照用），
  默认用仓库工作区的 plugins/qq-bot/scripts，不依赖 git 与任何仓库外路径。
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile
import zipfile

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = pathlib.Path(__file__).resolve().parent.parent
REPO_SCRIPTS = str(REPO / "plugins" / "qq-bot" / "scripts")
SCRIPTS = os.environ.get("QQBOT_SCRIPTS_DIR") or REPO_SCRIPTS
sys.path.insert(0, SCRIPTS)
if os.path.abspath(SCRIPTS) != os.path.abspath(REPO_SCRIPTS):
    sys.path.append(REPO_SCRIPTS)  # 变异副本目录通常只放被改的 qq_plugins.py，其余 qq_* 用仓库的

# 一次性数据目录（必须在 import qq_common / qq_plugins 之前设：
# 两个模块都在 import 时推导 DATA_DIR）
ISO = pathlib.Path(tempfile.mkdtemp(prefix="qqbot_p12_ziperr_iso_"))
os.environ["QQBOT_DATA_DIR"] = str(ISO)

import qq_plugins as P         # noqa: E402

_n_pass = 0
_n_fail = 0


def chk(name, cond, detail=""):
    global _n_pass, _n_fail
    if cond:
        _n_pass += 1
        print("PASS " + name)
    else:
        _n_fail += 1
        line = "FAIL " + name
        if detail:
            line += " | " + str(detail)
        print(line)


def mf_bytes(name):
    return json.dumps({"name": name, "title": name, "version": "1.0.0",
                       "description": "smoke", "default_enabled": False,
                       "permissions": []}, ensure_ascii=False).encode("utf-8")


def mkzip(path, entries):
    """entries: [(name, bytes)]。"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for nm, data in entries:
            zf.writestr(nm, data)


def patched_zip(path, entries, flag_bit=None, method=None):
    """造 zip 后改 header 字节：flag_bit=1 置加密位（extract 抛 RuntimeError）；
    method=99 改成不认识的压缩方法（extract 抛 NotImplementedError）。"""
    import io
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for nm, data in entries:
            zf.writestr(nm, data)
    raw = bytearray(buf.getvalue())
    li = raw.find(b"PK\x03\x04")
    ci = raw.find(b"PK\x01\x02")
    if flag_bit is not None:
        raw[li + 6:li + 8] = bytes([flag_bit, 0])    # local header flags
        raw[ci + 8:ci + 10] = bytes([flag_bit, 0])   # central dir flags
    if method is not None:
        raw[li + 8:li + 10] = bytes([method, 0])     # local header method
        raw[ci + 10:ci + 12] = bytes([method, 0])    # central dir method
    pathlib.Path(path).write_bytes(bytes(raw))


def call(fn, *args):
    """调 fn 收 dict；异常（变异副本没接住时）折成标记 dict，让对应断言红
    而不是让整个冒烟崩掉。"""
    try:
        return fn(*args)
    except Exception as e:      # noqa: BLE001 - 折异常为失败标记
        return {"ok": False, "error": "RAISED:%r" % e}


def spy_mkdtemp():
    """包住 tempfile.mkdtemp，记录本次调用里宿主建的临时目录（前缀, 路径）。"""
    import tempfile as _tf
    orig = _tf.mkdtemp
    seen = []

    def patched(prefix=None, *a, **kw):
        d = orig(prefix=prefix, *a, **kw)
        seen.append((prefix, d))
        return d

    _tf.mkdtemp = patched
    return seen, lambda: setattr(_tf, "mkdtemp", orig)


def leftovers(seen, prefixes=("plugin-ins-", "plugin-pv-")):
    return [d for pfx, d in seen if pfx in prefixes and os.path.isdir(d)]


def main():
    want_bad = {"ok": False, "error": "zip 包损坏"}
    entries = [("manifest.json", mf_bytes("p12ok")),
               ("plugin.py", b"MARK p12\n")]

    # ---- 0 被测模块来自预期目录（变异副本对照时的锚） ----
    chk("0a 被测 qq_plugins 来自预期 scripts 目录",
        os.path.abspath(pathlib.Path(P.__file__).parent) == os.path.abspath(pathlib.Path(SCRIPTS)),
        P.__file__)

    # ---- 1 成功路径行为不变（对照） ----
    z_ok = str(ISO / "p12_ok.zip")
    mkzip(z_ok, entries)
    seen, restore = spy_mkdtemp()
    r = call(P.install_from_zip, z_ok)
    restore()
    chk("1a 正常包 install ok", bool(r.get("ok")), r)
    f = pathlib.Path(P.USER_DIR) / "p12ok" / "plugin.py"
    chk("1b 安装内容一致", f.is_file() and f.read_bytes() == b"MARK p12\n",
        "exists=%s" % f.is_file())
    chk("1c 成功路径临时目录也清干净", leftovers(seen) == [], leftovers(seen))
    seen, restore = spy_mkdtemp()
    r = call(P.preview_from_zip, z_ok)
    restore()
    chk("1d 正常包 preview ok", bool(r.get("ok")) and r.get("name") == "p12ok", r)
    chk("1e preview 临时目录也清干净", leftovers(seen) == [], leftovers(seen))
    P.uninstall("p12ok")

    # ---- 2 加密条目（RuntimeError）→「zip 包损坏」，不穿异常 ----
    z_enc = str(ISO / "p12_enc.zip")
    patched_zip(z_enc, entries, flag_bit=1)
    seen, restore = spy_mkdtemp()
    r = call(P.install_from_zip, z_enc)
    restore()
    chk("2a 加密条目 install 返回「zip 包损坏」不穿异常", r == want_bad, r)
    chk("2b 加密条目 install 临时目录清干净", leftovers(seen) == [], leftovers(seen))
    seen, restore = spy_mkdtemp()
    r = call(P.preview_from_zip, z_enc)
    restore()
    chk("2c 加密条目 preview 返回「zip 包损坏」不穿异常", r == want_bad, r)
    chk("2d 加密条目 preview 临时目录清干净", leftovers(seen) == [], leftovers(seen))

    # ---- 3 不认识的压缩方法（NotImplementedError）→「zip 包损坏」，不穿异常 ----
    z_meth = str(ISO / "p12_meth.zip")
    patched_zip(z_meth, entries, method=99)
    seen, restore = spy_mkdtemp()
    r = call(P.install_from_zip, z_meth)
    restore()
    chk("3a 未知压缩方法 install 返回「zip 包损坏」不穿异常", r == want_bad, r)
    chk("3b 未知压缩方法 install 临时目录清干净", leftovers(seen) == [], leftovers(seen))
    seen, restore = spy_mkdtemp()
    r = call(P.preview_from_zip, z_meth)
    restore()
    chk("3c 未知压缩方法 preview 返回「zip 包损坏」不穿异常", r == want_bad, r)
    chk("3d 未知压缩方法 preview 临时目录清干净", leftovers(seen) == [], leftovers(seen))

    # ---- 4 损坏包（BadZipFile：截断的真 zip 头）→「zip 包损坏」，不穿异常 ----
    z_bad = str(ISO / "p12_bad.zip")
    pathlib.Path(z_bad).write_bytes(pathlib.Path(z_ok).read_bytes()[:64])
    seen, restore = spy_mkdtemp()
    r = call(P.install_from_zip, z_bad)
    restore()
    chk("4a 截断包 install 返回「zip 包损坏」不穿异常", r == want_bad, r)
    chk("4b 截断包 install 临时目录清干净", leftovers(seen) == [], leftovers(seen))
    seen, restore = spy_mkdtemp()
    r = call(P.preview_from_zip, z_bad)
    restore()
    chk("4c 截断包 preview 返回「zip 包损坏」不穿异常", r == want_bad, r)
    chk("4d 截断包 preview 临时目录清干净", leftovers(seen) == [], leftovers(seen))

    print("SUMMARY pass=%d fail=%d" % (_n_pass, _n_fail))
    return 1 if _n_fail else 0


def cleanup():
    shutil.rmtree(ISO, ignore_errors=True)


if __name__ == "__main__":
    code = 0
    try:
        code = main()
    finally:
        cleanup()
    sys.exit(code)
