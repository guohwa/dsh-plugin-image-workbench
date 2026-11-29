"""发版前检查：拿 npm 打出的真实 tarball 验证安装与升级链路。

为什么不能只跑源码烟测：过去多次「源码是好的、装到用户机器上是旧的」，问题出在
打包内容、package.json files 白名单、host.js 从包目录同步到运行时目录这一步。
本脚本用 pack 产物重演这三步，覆盖：

  1. 包内容：关键文件齐全、版本三处一致、manifest 指纹与包内文件对得上；
  2. 全新安装：运行时目录没有 package.json，host.js 是否补上版本并同步代码；
  3. 历史版本升级：运行时残留旧版本，是否对齐到新版本并覆盖旧代码；
  4. 真跨版本：可选 --old-tgz，先装旧包再换成新包，验证升级后代码确实更新；
  5. 运行时版本保护：工作台内升级过（运行时高于包）时，旧包不能把新代码盖回去。

用法：
    python scripts/release-check.py --tgz <新包.tgz> [--old-tgz <上一版.tgz>]

退出码 0 全过，非 0 表示发版前必须修。脚本只用标准库 + node，不依赖 fastapi。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "server"
PKG_NAME = "dsh-plugin-image-workbench"

# 少一个都装不出可用工作台（曾踩过 client.js / trends.js / relax-release-age.mjs 缺失）
MUST_HAVE = [
    "package/package.json",
    "package/host.js",
    "package/client.js",
    "package/install.mjs",
    "package/icon.svg",
    "package/cordis.patch.yml",
    "package/server/app.py",
    "package/server/static/index.html",
    "package/server/changelog.json",
    "package/server/update-manifest.json",
    "package/server/trends/trends.js",
    "package/server/trends/fs-json.js",
    "package/server/trends/wechat-article.js",
    "package/scripts/relax-release-age.mjs",
    "package/scripts/fetch-style-images.mjs",
    "package/scripts/style-sync-scheduler.mjs",
]

results: list[tuple[bool, str, str]] = []


def ok(name: str, cond: bool, detail: str = "") -> None:
    results.append((bool(cond), name, detail))
    print(("PASS " if cond else "FAIL ") + name + ((" | " + detail) if detail else ""))


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def unpack(tgz: Path, dest: Path, members: dict[str, bytes] | None = None) -> None:
    """把 tarball 的 package/ 顶层去掉，解到 dest。"""
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tgz, "r:gz") as tf:
        for m in tf.getmembers():
            if not m.name.startswith("package/") or not (m.isfile() or m.isdir()):
                continue
            rel = m.name[len("package/"):]
            target = dest / rel
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            data = tf.extractfile(m).read()
            target.write_bytes(data)
            if members is not None:
                members[rel] = data


def ver_key(v: str) -> int:
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)", str(v or ""))
    return (int(m.group(1)) * 1_000_000 + int(m.group(2)) * 1_000 + int(m.group(3))) if m else 0


def extract_version_fns() -> dict:
    """从 app.py 里只取版本判定相关的纯函数，避免为了验证去装 fastapi。"""
    tree = ast.parse((SERVER / "app.py").read_text(encoding="utf-8"))
    want = {"_read_pkg_version", "_ver_digits", "_plugin_version"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in want]
    ns = {"json": json, "Path": Path, "re": re, "os": os}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<app-version>", "exec"), ns)
    return ns


NODE_PROBE = """import { pathToFileURL } from 'node:url';
// host.js 在「运行时比包新」时会 console.log 一行提示，别让它混进探针的 JSON
console.log = () => {};
const host = process.argv[2];
const mod = await import(pathToFileURL(host).href + '?probe=' + Date.now());
process.stdout.write(JSON.stringify({ serverDir: mod.locateServer({}) }));
"""


def locate(home: Path, probe: Path) -> str:
    env = dict(os.environ)
    env["DSH_HOME"] = str(home)
    for k in ("DSH_IMAGE_SERVER_DIR", "DSH_IMAGE_PYTHON"):
        env.pop(k, None)
    out = subprocess.run(
        ["node", str(probe), str(home / "profiles" / "test" / "node_modules" / PKG_NAME / "host.js")],
        env=env, capture_output=True, text=True, timeout=60,
    )
    if out.returncode != 0:
        raise RuntimeError(f"host.js 探针失败：{out.stderr[-500:]}")
    return str(json.loads(out.stdout)["serverDir"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tgz", required=True, type=Path, help="npm pack 打出的新包")
    ap.add_argument("--old-tgz", type=Path, help="上一版 tarball；给了就做真跨版本升级模拟")
    a = ap.parse_args()
    tgz = a.tgz.resolve()
    if not tgz.is_file():
        print(f"找不到 tarball：{tgz}")
        return 2

    with tarfile.open(tgz, "r:gz") as tf:
        names = set(tf.getnames())
    missing = [p for p in MUST_HAVE if p not in names]
    ok("包内关键文件齐全", not missing, "缺：" + ", ".join(missing) if missing else f"{len(MUST_HAVE)} 项")

    with tarfile.open(tgz, "r:gz") as tf:
        pkg = json.loads(tf.extractfile("package/package.json").read())
        manifest = json.loads(tf.extractfile("package/server/update-manifest.json").read())
        changelog = json.loads(tf.extractfile("package/server/changelog.json").read())
    version = str(pkg.get("version") or "")
    ok("tarball 里有合法版本号", bool(re.match(r"^\d+\.\d+\.\d+$", version)), version)
    ok("升级清单版本与包一致", str(manifest.get("version")) == version,
       f"manifest={manifest.get('version')} pkg={version}")
    top = changelog[0].get("version") if isinstance(changelog, list) and changelog else ""
    ok("更新说明最新版本与包一致", str(top) == version, f"changelog={top} pkg={version}")
    dsh = pkg.get("dsh") or {}
    ok("dsh.client 声明对应真实 client.js",
       "client" not in dsh or "package/client.js" in names,
       "有 client 声明且包内带 client.js")

    # 清单里的指纹必须和新包内容对得上，否则客户端升级会误判「没变化」
    bad = []
    with tarfile.open(tgz, "r:gz") as tf:
        for rel, meta in (manifest.get("files") or {}).items():
            member = "package/" + rel.replace("\\", "/")
            if member not in names:
                bad.append(rel + "(缺文件)")
                continue
            data = tf.extractfile(member).read()
            h = hashlib.sha1(data.replace(b"\r\n", b"\n")).hexdigest()
            if h != meta.get("sha1"):
                bad.append(rel + "(指纹不符)")
    ok("升级清单指纹与包内文件一致", not bad, ", ".join(bad[:5]) if bad else f"{len(manifest.get('files') or {})} 个文件")

    fns = extract_version_fns()
    plugin_version = fns["_plugin_version"]
    probe = Path(tempfile.gettempdir()) / f"iw_release_probe_{os.getpid()}.mjs"
    probe.write_text(NODE_PROBE, encoding="utf-8")

    with tempfile.TemporaryDirectory(prefix="iw-release-check-") as td:
        base = Path(td)

        def scenario(name: str, old: Path | None, mutate) -> tuple[str, str]:
            home = base / name / "home"
            pkgdir = home / "profiles" / "test" / "node_modules" / PKG_NAME
            if old:
                unpack(old, pkgdir)
            else:
                unpack(tgz, pkgdir)
            runtime = home / "image-workbench"
            if mutate:
                mutate(runtime)
            located = locate(home, probe)
            return located, str(plugin_version(runtime_dir=runtime / "server",
                                               package_dirs=[pkgdir]))

        # 1. 全新安装：运行时根没有 package.json，必须补上版本并同步代码
        def fresh_pre(runtime: Path) -> None:
            pass

        located, seen = scenario("fresh", tgz, fresh_pre)
        rt = (base / "fresh" / "home" / "image-workbench")
        pkgjson = rt / "package.json"
        v = json.loads(pkgjson.read_text(encoding="utf-8")).get("version") if pkgjson.is_file() else ""
        ok("全新安装补齐运行时版本号", str(v) == version and seen == version,
           f"runtime={v} backend={seen}")
        ok("全新安装定位到独立运行时 server", located.replace("\\", "/").endswith("image-workbench/server"), located)
        ok("全新安装同步后端代码",
           (rt / "server" / "app.py").is_file()
           and (rt / "server" / "static" / "index.html").is_file(),
           "app.py / index.html")

        # 2. 历史版本残留：旧号必须被新包版本顶掉，旧代码被覆盖
        def stale_pre(runtime: Path) -> None:
            runtime.mkdir(parents=True, exist_ok=True)
            (runtime / "package.json").write_text('{"version":"1.1.121"}', encoding="utf-8")
            (runtime / "server" / "static").mkdir(parents=True, exist_ok=True)
            (runtime / "server" / "app.py").write_text("OLD-CODE", encoding="utf-8")
            (runtime / "server" / "static" / "index.html").write_text("OLD-HTML", encoding="utf-8")

        located, seen = scenario("stale", tgz, stale_pre)
        rt = base / "stale" / "home" / "image-workbench"
        app_txt = (rt / "server" / "app.py").read_text(encoding="utf-8")
        html_txt = (rt / "server" / "static" / "index.html").read_text(encoding="utf-8")
        ok("历史版本残留升级到新版本", seen == version, f"backend={seen}")
        ok("历史版本残留代码被覆盖", "OLD-CODE" not in app_txt and "OLD-HTML" not in html_txt)

        # 3. 真跨版本：装旧包 → 换新包 → 再启动，版本和代码都要变成新包
        if a.old_tgz:
            old = a.old_tgz.resolve()
            if not old.is_file():
                ok("指定的旧包存在", False, str(old))
            else:
                def none_pre(runtime: Path) -> None:
                    pass

                located, old_seen = scenario("cross-old", old, none_pre)
                old_home = base / "cross-old" / "home"
                old_pkg = old_home / "profiles" / "test" / "node_modules" / PKG_NAME
                old_ver = json.loads((old_pkg / "package.json").read_text(encoding="utf-8"))["version"]
                ok("旧包先装成旧版本", ver_key(old_seen) == ver_key(old_ver) and ver_key(old_seen) < ver_key(version),
                   f"old={old_seen} target={version}")

                # 只用新包覆盖 pkgdir，模拟 DSH 里把插件重装/升级到新版
                with tarfile.open(tgz, "r:gz") as tf:
                    for m in tf.getmembers():
                        if m.name.startswith("package/") and m.isfile():
                            rel = m.name[len("package/"):]
                            dst = old_pkg / rel
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            dst.write_bytes(tf.extractfile(m).read())
                expected_html = (old_pkg / "server" / "static" / "index.html").read_bytes()
                located = locate(old_home, probe)
                now = str(plugin_version(runtime_dir=old_home / "image-workbench" / "server",
                                         package_dirs=[old_pkg]))
                code = (old_home / "image-workbench" / "server" / "static" / "index.html").read_bytes()
                ok("旧包升级到新包后版本更新", now == version, f"{old_seen} -> {now}")
                ok("旧包升级到新包后代码更新", code == expected_html,
                   "运行时 index.html 与新包逐字节一致" if code == expected_html else "运行时仍是旧代码")

        # 4. 运行时更高：工作台内升级过，旧包不能反向覆盖
        def newer_pre(runtime: Path) -> None:
            runtime.mkdir(parents=True, exist_ok=True)
            (runtime / "package.json").write_text('{"version":"1.1.999"}', encoding="utf-8")
            (runtime / "server" / "static").mkdir(parents=True, exist_ok=True)
            (runtime / "server" / "app.py").write_text("KEEP-NEW-APP", encoding="utf-8")
            (runtime / "server" / "static" / "index.html").write_text("KEEP-NEW-HTML", encoding="utf-8")

        located, seen = scenario("newer", tgz, newer_pre)
        rt = base / "newer" / "home" / "image-workbench"
        ok("运行时高于包时保留高版本", seen == "1.1.999", f"backend={seen}")
        ok("运行时高于包时代码不被盖回",
           (rt / "server" / "app.py").read_text(encoding="utf-8") == "KEEP-NEW-APP"
           and (rt / "server" / "static" / "index.html").read_text(encoding="utf-8") == "KEEP-NEW-HTML")
        ok("运行时高于包时热榜脚本仍补齐",
           (rt / "server" / "trends" / "trends.js").is_file(), "trends.js")

        # 5. 后端遇到 unknown 不会再误判「已是最新」：只要包在，版本就能读到。
        #    这里不走 host.js（它会补写 package.json），直接验证 app.py 的兜底分支。
        home = base / "backend-only" / "home"
        pkgdir = home / "profiles" / "test" / "node_modules" / PKG_NAME
        unpack(tgz, pkgdir)
        runtime = home / "image-workbench"
        (runtime / "server").mkdir(parents=True, exist_ok=True)
        seen = str(plugin_version(runtime_dir=runtime / "server", package_dirs=[pkgdir]))
        ok("后端能从插件包兜底读版本（运行时无 package.json）",
           seen == version and not (runtime / "package.json").exists(), f"backend={seen}")

        # 6. 用户实际卡住的 unknown 残留：运行时残留旧号或压根没版本号，
        #    装上新版包后必须能读到新版本，否则「检查更新」直接判已是最新、
        #    用户永远升不上去（1.1.132 及更早的真实故障）。
        cases = [
            ("无版本号残留", None, version),
            ("残留旧版本 1.1.131", "1.1.131", version),
            ("运行时更新 1.1.140", "1.1.140", "1.1.140"),
        ]
        for label, run_ver, expected in cases:
            (runtime / "package.json").unlink(missing_ok=True)
            if run_ver:
                (runtime / "package.json").write_text(
                    json.dumps({"version": run_ver}), encoding="utf-8")
            got = str(plugin_version(runtime_dir=runtime / "server", package_dirs=[pkgdir]))
            ok(f"unknown/残留版本场景：{label}", got == expected,
               f"读到 {got}，期望 {expected}")

    probe.unlink(missing_ok=True)
    passed = sum(1 for p, _, _ in results if p)
    print(f"\n结果：{passed} 通过 / {len(results) - passed} 失败")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
