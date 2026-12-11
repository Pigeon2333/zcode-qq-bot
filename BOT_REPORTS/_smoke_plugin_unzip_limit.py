#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_smoke_plugin_unzip_limit.py — 插件包解压上限（单号 P-1）

钉住的规矩：
  1 两个键在 qq_common.DEFAULT_CONFIG 登记、默认 64 / 2000；save→load 真路径往返；
    坏值/越界值在读取处钳回合法范围（0-4096 MB / 0-100000 条，0＝不限）。
  2 正常小包（manifest.json＋plugin.py）照常解包，内容一致。
  3 声明解压总大小超限 → 返回对应对外文案，临时目录里没有任何解出的文件。
  4 条目数超限（文件＋目录都算）→ 同上。
  5 两项设成 0 ＝ 不限：刚被拒的包能过。
  6 三条路都生效：install_from_zip / preview_from_zip / market_preview→install_previewed
    （下载一步用本地字节打桩，不联网）。
  7 现有错误串行为不变：包内路径非法（../、绝对路径、盘符）、找不到 manifest.json；
    「路径越界」分支做静态断言（真实 zip 触发不了该分支）。
  8 设置改了立即生效（同进程内改完即用，不用重启）。
  9 边界：恰好等于上限放行、再多一个单位拒（钉住两处 `>` 的严格性，防 `>=` 回归）。
  10 加密条目（RuntimeError）/不认识的压缩方法（NotImplementedError）→
    「zip 包损坏」对外文案，异常不向上穿透（返工 2）。

跑法：python BOT_REPORTS/_smoke_plugin_unzip_limit.py
  QQBOT_DATA_DIR 由本脚本指到系统临时目录下的一次性目录（用完删）；
  QQBOT_SCRIPTS_DIR 可覆盖被测 scripts 目录（基线 / 变异副本对照用），
  默认用仓库工作区的 plugins/qq-bot/scripts。
"""
import hashlib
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
SCRIPTS = os.environ.get("QQBOT_SCRIPTS_DIR") or str(
    REPO / "plugins" / "qq-bot" / "scripts")
sys.path.insert(0, SCRIPTS)

# 一次性数据目录（必须在 import qq_common / qq_plugins 之前设：
# 两个模块都在 import 时推导 DATA_DIR）
ISO = pathlib.Path(tempfile.mkdtemp(prefix="qqbot_p1_unzip_iso_"))
os.environ["QQBOT_DATA_DIR"] = str(ISO)

import qq_common as C          # noqa: E402
import qq_plugins as P         # noqa: E402

_MB = 1024 * 1024
E_MB = ("插件包解压后超过上限（上限 %d MB，这个包解压后约 %d MB）。"
        "确属正常插件的话，可以在插件页的设置里调高上限。")
E_FILES = ("插件包里的条目数超过上限（上限 %d，这个包有 %d 条）。"
           "确属正常插件的话，可以在插件页的设置里调高上限。")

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


def save_cfg(mb, files):
    C.save_app_config({"plugin_unzip_max_mb": mb,
                       "plugin_unzip_max_files": files})


def mkzip(path, entries):
    """entries: [(name, bytes)]；名字以 / 结尾即目录条目。"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for nm, data in entries:
            zf.writestr(nm, data)


def mf_bytes(name):
    return json.dumps({"name": name, "title": name, "version": "1.0.0",
                       "description": "smoke", "default_enabled": False,
                       "permissions": []}, ensure_ascii=False).encode("utf-8")


def py_bytes(tag, size=0):
    data = (b"MARK %s\n" % tag.encode()) + (b"A" * size)
    return data


def zbytes(entries):
    """在内存里造 zip，返回字节（market_preview 打桩下载用）。"""
    import io
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for nm, data in entries:
            zf.writestr(nm, data)
    return buf.getvalue()


def tmp_after_unzip(zip_path):
    """直接调 _unzip_to_temp，返回 (err, 解出的条目数)。"""
    d = pathlib.Path(tempfile.mkdtemp(prefix="qqbot_p1_obs_"))
    try:
        err, base = P._unzip_to_temp(pathlib.Path(zip_path), d)
        return err, len(list(d.iterdir()))
    finally:
        shutil.rmtree(d, ignore_errors=True)


def call(fn, *args):
    """调 fn 收 dict；异常（如基线未接住 RuntimeError）折成标记 dict，
    让对应断言红而不是让整个冒烟崩掉。"""
    try:
        return fn(*args)
    except Exception as e:      # noqa: BLE001 - 折异常为失败标记
        return {"ok": False, "error": "RAISED:%r" % e}


def patched_zip(entries, flag_bit=None, method=None):
    """在内存造 zip 后改 header 字节：flag_bit=1 把 local+central 的
    general purpose flag 置加密位（extract 抛 RuntimeError）；
    method=99 改成不存在的压缩方法（extract 抛 NotImplementedError）。
    只需第一个条目触发。"""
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
    return bytes(raw)


def main():
    z_normal = str(ISO / "p_normal.zip")
    mkzip(z_normal, [("manifest.json", mf_bytes("p1ok")),
                     ("plugin.py", py_bytes("ok"))])

    big_py = py_bytes("big", 2 * _MB)
    total_big = len(mf_bytes("p1ok")) + len(big_py)
    ceil_big = -(-total_big // _MB)
    z_big = str(ISO / "p_big.zip")
    mkzip(z_big, [("manifest.json", mf_bytes("p1ok")),
                  ("plugin.py", big_py)])

    many = [("manifest.json", mf_bytes("p1many"))]
    many += [("d%04d/" % i, b"") for i in range(1000)]
    many += [("f%04d.txt" % i, b"x") for i in range(1100)]
    z_many = str(ISO / "p_many.zip")     # 2101 条目（> 默认 2000）
    mkzip(z_many, many)
    many11 = [("manifest.json", mf_bytes("p1many"))] + \
             [("m%02d.txt" % i, b"x") for i in range(10)]
    z_many11 = str(ISO / "p_many11.zip")  # 11 条目（供小上限对照）
    mkzip(z_many11, many11)

    # ---- 1 登记与往返、钳制 ----
    chk("1a plugin_unzip_max_mb 在 DEFAULT_CONFIG 且默认 64",
        C.DEFAULT_CONFIG.get("plugin_unzip_max_mb") == 64,
        repr(C.DEFAULT_CONFIG.get("plugin_unzip_max_mb")))
    chk("1b plugin_unzip_max_files 在 DEFAULT_CONFIG 且默认 2000",
        C.DEFAULT_CONFIG.get("plugin_unzip_max_files") == 2000,
        repr(C.DEFAULT_CONFIG.get("plugin_unzip_max_files")))
    save_cfg(128, 5000)
    back = C.load_app_config()
    chk("1c save→load 真路径往返（128/5000）",
        back.get("plugin_unzip_max_mb") == 128
        and back.get("plugin_unzip_max_files") == 5000,
        "%r/%r" % (back.get("plugin_unzip_max_mb"),
                   back.get("plugin_unzip_max_files")))
    chk("1d app_config.json 落在一次性数据目录",
        (ISO / "app_config.json").is_file())
    save_cfg("abc", -5)
    got = P._unzip_limits() if hasattr(P, "_unzip_limits") else None
    chk("1e 坏值钳回（'abc'/-5 → 64/0）", got == (64, 0), repr(got))
    save_cfg(99999, 200000)
    got = P._unzip_limits() if hasattr(P, "_unzip_limits") else None
    chk("1f 越界钳回（99999/200000 → 4096/100000）",
        got == (4096, 100000), repr(got))
    save_cfg(64, 2000)

    # ---- 2 正常小包照常解包 ----
    r = P.install_from_zip(z_normal)
    chk("2a 正常小包 install ok", bool(r.get("ok")), r)
    f = pathlib.Path(P.USER_DIR) / "p1ok" / "plugin.py"
    chk("2b 解出内容一致",
        f.is_file() and f.read_bytes() == py_bytes("ok"),
        "exists=%s" % f.is_file())
    P.uninstall("p1ok")

    # ---- 3 声明总大小超限 ----
    save_cfg(1, 2000)
    want = E_MB % (1, ceil_big)
    r = P.install_from_zip(z_big)
    chk("3a 大小超限 install 拒且文案精确",
        r.get("error") == want, repr(r.get("error")))
    r = P.preview_from_zip(z_big)
    chk("3b 大小超限 preview 拒且文案精确",
        r.get("error") == want, repr(r.get("error")))
    err, n_files = tmp_after_unzip(z_big)
    chk("3c 大小超限时临时目录无解出文件", err == want and n_files == 0,
        "err=%r files=%d" % (err, n_files))

    # ---- 4 条目数超限 ----
    save_cfg(64, 2000)   # 默认上限下 2101 条即拒（钉默认值生效）
    r = P.install_from_zip(z_many)
    chk("4a 默认 2000：2101 条 install 拒且文案精确",
        r.get("error") == E_FILES % (2000, 2101), repr(r.get("error")))
    save_cfg(64, 10)
    r = P.preview_from_zip(z_many11)
    chk("4b 上限 10：11 条 preview 拒且文案精确",
        r.get("error") == E_FILES % (10, 11), repr(r.get("error")))
    err, n_files = tmp_after_unzip(z_many11)
    chk("4c 条目超限时临时目录无解出文件", err == E_FILES % (10, 11)
        and n_files == 0, "err=%r files=%d" % (err, n_files))

    # ---- 5 两个 0 ＝ 不限 ----
    save_cfg(0, 0)
    r = P.install_from_zip(z_big)
    chk("5a mb=0：大小超限包能装", bool(r.get("ok")), r)
    r = P.install_from_zip(z_many11)
    chk("5b files=0：条目超限包能装", bool(r.get("ok")), r)
    P.uninstall("p1ok")
    P.uninstall("p1many")

    # ---- 6 三条路都生效（market 下载打桩，不联网） ----
    orig_list, orig_get = P.market_list, P._http_get

    def stub_list(name, data):
        sha = hashlib.sha256(data).hexdigest()
        return lambda url=None: {"ok": True, "plugins": [
            {"name": name, "zip": "%s-1.0.0.zip" % name,
             "sha256": sha, "version": "1.0.0"}]}

    def stub_get(data):
        return lambda url, timeout=60: data

    def with_stub(name, data):
        P.market_list = stub_list(name, data)
        P._http_get = stub_get(data)
        try:
            return P.market_preview(name)
        finally:
            P.market_list, P._http_get = orig_list, orig_get

    save_cfg(1, 2000)
    r = with_stub("p1ok", zbytes([("manifest.json", mf_bytes("p1ok")),
                                  ("plugin.py", big_py)]))
    chk("6a market_preview 大小超限拒且文案精确",
        r.get("error") == E_MB % (1, ceil_big), repr(r.get("error")))
    save_cfg(0, 10)
    r = with_stub("p1many", zbytes(many11))
    chk("6b market_preview 条目超限拒且文案精确",
        r.get("error") == E_FILES % (10, 11), repr(r.get("error")))
    incoming = list(pathlib.Path(P.INCOMING_DIR).iterdir()) \
        if pathlib.Path(P.INCOMING_DIR).is_dir() else []
    chk("6c 被拒的包不在 plugins_incoming 留残留", incoming == [], incoming)
    save_cfg(0, 0)
    r = with_stub("p1ok", zbytes([("manifest.json", mf_bytes("p1ok")),
                                  ("plugin.py", py_bytes("ok"))]))
    chk("6d market_preview 正常包预览 ok 且带回 preview_file",
        bool(r.get("ok")) and r.get("preview_file"), r)
    r2 = P.install_previewed(r.get("preview_file"))
    chk("6e install_previewed 走 install_from_zip 安装成功",
        bool(r2.get("ok")), r2)
    f = pathlib.Path(P.USER_DIR) / "p1ok" / "plugin.py"
    chk("6f 安装内容一致", f.is_file() and f.read_bytes() == py_bytes("ok"))
    P.uninstall("p1ok")

    # ---- 7 现有错误串行为不变 ----
    z_bad1 = str(ISO / "p_dotdot.zip")
    mkzip(z_bad1, [("manifest.json", mf_bytes("p1ok")),
                   ("a/../evil.txt", b"x")])
    err, _ = tmp_after_unzip(z_bad1)
    chk("7a .. 路径拒（包内路径非法）", err == "包内路径非法: a/../evil.txt",
        repr(err))
    z_bad2 = str(ISO / "p_abs.zip")
    mkzip(z_bad2, [("manifest.json", mf_bytes("p1ok")),
                   ("/abs.txt", b"x")])
    err, _ = tmp_after_unzip(z_bad2)
    chk("7b 绝对路径拒（包内路径非法）",
        err == "包内路径非法: /abs.txt", repr(err))
    z_bad3 = str(ISO / "p_drive.zip")
    mkzip(z_bad3, [("manifest.json", mf_bytes("p1ok")),
                   ("C:evil.txt", b"x")])
    err, _ = tmp_after_unzip(z_bad3)
    chk("7c 盘符拒（包内路径非法）",
        err == "包内路径非法: C:evil.txt", repr(err))
    z_nomf = str(ISO / "p_nomf.zip")
    mkzip(z_nomf, [("readme.txt", b"x")])
    err, _ = tmp_after_unzip(z_nomf)
    chk("7d 无 manifest 拒（原文案）",
        err == "包里找不到 manifest.json（文件应直接放在 zip 根下，"
               "或把整个插件文件夹打成一个子目录）", repr(err))
    src = pathlib.Path(SCRIPTS) / "qq_plugins.py"
    try:
        s = src.read_text(encoding="utf-8")
        chk("7e 「路径越界」分支仍在（静态断言）",
            '("路径越界", None)' in s)
    except OSError as e:
        chk("7e 「路径越界」分支仍在（静态断言）", False, repr(e))

    # ---- 8 设置改了立即生效（同进程现读） ----
    save_cfg(64, 2000)
    chk("8a 上限 64 时 2MB 包能装", bool(P.install_from_zip(z_big).get("ok")))
    save_cfg(1, 2000)
    r = P.install_from_zip(z_big)
    chk("8b 同包改 mb=1 立即拒（不用重启）",
        r.get("error") == E_MB % (1, ceil_big), repr(r.get("error")))
    save_cfg(64, 2000)
    chk("8c 改回 64 立即能装", bool(P.install_from_zip(z_big).get("ok")))
    P.uninstall("p1ok")
    z3 = str(ISO / "p3.zip")
    mkzip(z3, [("manifest.json", mf_bytes("p1ok"))] +
          [("s%d.txt" % i, b"x") for i in range(2)])
    save_cfg(64, 2)
    r = P.install_from_zip(z3)
    chk("8d files=2：3 条目包立即拒",
        r.get("error") == E_FILES % (2, 3), repr(r.get("error")))
    save_cfg(64, 2000)
    chk("8e 改回 2000 立即能装", bool(P.install_from_zip(z3).get("ok")))
    P.uninstall("p1ok")

    # ---- 9 边界：恰好等于上限放行，再多一个单位拒（钉 `>` 的严格性） ----
    mf_len = len(mf_bytes("p1ok"))
    eq_head = len(py_bytes("eq", 0))              # py_bytes 自带 MARK 头
    eq_py = py_bytes("eq", _MB - mf_len - eq_head)   # total = 恰好 1 MB
    z_eq = str(ISO / "p_eq.zip")
    mkzip(z_eq, [("manifest.json", mf_bytes("p1ok")), ("plugin.py", eq_py)])
    chk("9-0 等值包声明总字节恰好 1MB（构造自检）",
        mf_len + len(eq_py) == _MB, mf_len + len(eq_py))
    save_cfg(1, 2000)
    r = P.install_from_zip(z_eq)
    chk("9a 大小恰好等于上限放行（1MB 包 / 上限 1MB）",
        bool(r.get("ok")), r)
    f = pathlib.Path(P.USER_DIR) / "p1ok" / "plugin.py"
    chk("9b 等值放行的解出内容一致",
        f.is_file() and f.read_bytes() == eq_py, "exists=%s" % f.is_file())
    P.uninstall("p1ok")
    big1_head = len(py_bytes("big1", 0))
    big1_py = py_bytes("big1", _MB - mf_len - big1_head + 1)  # total = 1MB+1
    z_eq1 = str(ISO / "p_eq1.zip")
    mkzip(z_eq1, [("manifest.json", mf_bytes("p1ok")), ("plugin.py", big1_py)])
    r = P.install_from_zip(z_eq1)
    chk("9c 大小再多一字节拒且文案精确",
        r.get("error") == E_MB % (1, 2), repr(r.get("error")))
    z_eqf = str(ISO / "p_eqf.zip")
    mkzip(z_eqf, [("manifest.json", mf_bytes("p1ok")),
                  ("s1.txt", b"x"), ("s2.txt", b"x")])   # 恰好 3 条目
    save_cfg(64, 3)
    r = P.install_from_zip(z_eqf)
    chk("9d 条目恰好等于上限放行（3 条 / 上限 3）", bool(r.get("ok")), r)
    P.uninstall("p1ok")
    save_cfg(64, 2)
    r = P.install_from_zip(z_eqf)
    chk("9e 条目再多一条拒且文案精确",
        r.get("error") == E_FILES % (2, 3), repr(r.get("error")))
    save_cfg(64, 2000)

    # ---- 10 加密条目 / 不认识的压缩方法 → 「zip 包损坏」，不穿异常 ----
    z_enc = str(ISO / "p_enc.zip")
    pathlib.Path(z_enc).write_bytes(patched_zip(
        [("manifest.json", mf_bytes("p1ok")), ("plugin.py", py_bytes("ok"))],
        flag_bit=1))
    want_bad = {"ok": False, "error": "zip 包损坏"}
    r = call(P.install_from_zip, z_enc)
    chk("10a 加密条目 install 返回「zip 包损坏」不穿异常", r == want_bad, r)
    r = call(P.preview_from_zip, z_enc)
    chk("10b 加密条目 preview 返回「zip 包损坏」不穿异常", r == want_bad, r)
    z_meth = str(ISO / "p_meth.zip")
    pathlib.Path(z_meth).write_bytes(patched_zip(
        [("manifest.json", mf_bytes("p1ok")), ("plugin.py", py_bytes("ok"))],
        method=99))
    r = call(P.install_from_zip, z_meth)
    chk("10c 未知压缩方法 install 返回「zip 包损坏」不穿异常", r == want_bad, r)
    r = call(P.preview_from_zip, z_meth)
    chk("10d 未知压缩方法 preview 返回「zip 包损坏」不穿异常", r == want_bad, r)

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
