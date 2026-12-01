"""WAA v2 一键打包：PyInstaller -> release/WAA-v<版本>/，再压同名 zip 并执行自检门禁。

为什么逻辑放在 Python 里：.bat 在中文 Windows 上按 OEM 代码页解析，文件里任何
UTF-8 中文都会让 cmd 拆错行。所以批处理脚本只做纯 ASCII 入口，真实构建逻辑放在这里。

构建产物：
  - WAA.exe（主服务，入口 waa/cli.py，内置 web/dist 静态前端、waa/templates、waa/resources）
  - WAA_frame.exe（独立 --onefile 纯标准库悬浮帧窗，入口 tools/frame_window.py）

缓存说明：
  - 头像模板缓存已改用 SHA-256 内容指纹校验（waa/resources/manager.py），
    不再需要旧版的 os.utime 时间戳还原 hack。

用法：
    python tools/build_release.py
    python tools/build_release.py --with-resources
    python tools/build_release.py --build-web --with-resources
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
DIST = ROOT / "release"
BUILD = ROOT / "build"
PKG = ROOT / "packaging"
WEB_DIR = ROOT / "web"
WEB_DIST = WEB_DIR / "dist"
README = "使用说明.txt"
TEMPLATE = ROOT / "axes" / "WAA_标准模板.xlsx"

HIDDEN_IMPORTS: tuple[str, ...] = (
    "fastapi",
    "starlette.routing",
    "starlette.staticfiles",
    "starlette.responses",
    "starlette.middleware.cors",
    "uvicorn",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "websockets",
    "websockets.legacy",
    "websockets.legacy.server",
    "anyio._backends._asyncio",
    "pydantic",
)


def app_version() -> str:
    """从 waa/__init__.py 读版本号，产物目录跟着它走。"""
    text = (ROOT / "waa" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not m:
        raise SystemExit("读不到 waa/__init__.py 里的 __version__")
    return m.group(1)


def log(msg: str) -> None:
    print(msg, flush=True)


def run(cmd: list[object], *, cwd: Path = ROOT) -> None:
    log("  > " + " ".join(str(c) for c in cmd))
    subprocess.run([str(c) for c in cmd], cwd=str(cwd), check=True)


def ensure_web_dist(build_web: bool) -> bool:
    """确保 web/dist/index.html 就绪；必要时调用 npm run build。"""
    index_html = WEB_DIST / "index.html"
    if build_web:
        npm = shutil.which("npm.cmd") or shutil.which("npm")
        if not npm:
            raise SystemExit("找不到 npm，无法执行前端构建（请先安装 Node.js 或提前在 web/ 下构建 dist）")
        log("[0/4] 构建前端静态产物 web/dist/")
        run([npm, "run", "build"], cwd=WEB_DIR)
    if index_html.exists():
        return True
    log("[警告] 未检测到 web/dist/index.html，WAA.exe 启动后首页将显示构建提示页。")
    log("       建议先执行 `cd web && npm install && npm run build` 或附加 `--build-web` 参数。")
    return False


def build(stamp: str, *, include_web_dist: bool) -> Path:
    """构建到 build/dist_<stamp>，不碰已有产物。"""
    out = BUILD / f"dist_{stamp}"

    log("[1/4] 构建 WAA_frame.exe（纯标准库独立悬浮帧窗）")
    run(
        [
            PY,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--onefile",
            "--windowed",
            "--name",
            "WAA_frame",
            "--distpath",
            out,
            "--workpath",
            "build/pyinstaller_frame",
            "tools/frame_window.py",
        ]
    )

    log("[2/4] 构建 WAA.exe（WAA v2 本地服务主程序）")
    main_cmd: list[object] = [
        PY,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--onedir",
        "--console",
        "--name",
        "WAA",
        "--distpath",
        out,
        "--workpath",
        "build/pyinstaller",
        "--paths",
        ".",
    ]

    data_specs: list[tuple[Path, str]] = [
        (ROOT / "waa" / "resources", "waa/resources"),
        (ROOT / "waa" / "templates", "waa/templates"),
    ]
    if include_web_dist and WEB_DIST.exists():
        data_specs.append((WEB_DIST, "web/dist"))

    for src, dst in data_specs:
        if src.exists():
            main_cmd.extend(["--add-data", f"{src.relative_to(ROOT).as_posix()};{dst}"])

    for mod in HIDDEN_IMPORTS:
        main_cmd.extend(["--hidden-import", mod])

    main_cmd.append("waa/cli.py")
    run(main_cmd)
    return out


def copy_card_caches(app: Path) -> None:
    """随包复制已生成的头像模板缓存（SHA-256 指纹校验，无需修改 mtime）。"""
    out_dir = ROOT / "out"
    if not out_dir.exists():
        return
    copied = 0
    for npz in sorted(out_dir.glob("card_templates*.npz")):
        target = app / "out" / npz.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(npz, target)
        copied += 1
    if copied:
        log(f"  头像缓存已随包（{copied} 个缓存文件，SHA-256 内容指纹校验）")


def assemble(out: Path, with_resources: bool, app: Path) -> None:
    log(f"[3/4] 组装到 release/{app.name}")
    src_app = out / "WAA"
    if not (src_app / "WAA.exe").exists():
        raise SystemExit(f"构建产物缺失：{src_app / 'WAA.exe'}")

    shutil.copytree(src_app, app, dirs_exist_ok=True)
    shutil.copy2(out / "WAA_frame.exe", app / "WAA_frame.exe")

    readme_src = PKG / README
    if readme_src.exists():
        shutil.copy2(readme_src, app / README)

    axes = app / "axes"
    axes.mkdir(exist_ok=True)
    if TEMPLATE.exists():
        try:
            shutil.copy2(TEMPLATE, axes / TEMPLATE.name)
        except OSError as exc:
            log(f"  [跳过] 模板没拷进去（文件被占用）：{exc}")

    if with_resources:
        log("[extra] 打包游戏资源（ArknightsGameResource + gamedata）")
        for name in ("ArknightsGameResource", "gamedata"):
            src = ROOT / "out" / name
            if src.exists():
                shutil.copytree(src, app / "out" / name, dirs_exist_ok=True)
        copy_card_caches(app)


def make_zip(app: Path) -> Path:
    """把成品目录压成同名 zip，放在 release/ 下，方便直接发布。"""
    out = app.parent / f"{app.name}.zip"
    if out.exists():
        out.unlink()
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for base, dirs, files in os.walk(app):
            dirs.sort()
            for name in sorted(files):
                full = os.path.join(base, name)
                rel = os.path.relpath(full, app.parent)
                z.write(full, Path(rel).as_posix())
                n += 1
    log(f"[4/4] 打包 {out.name}（{n} 个文件）")
    return out


def selftest(app: Path) -> int:
    log("")
    log(f"自检门禁：release/{app.name}/WAA.exe --selftest")
    try:
        return subprocess.run(
            [str(app / "WAA.exe"), "--selftest"],
            cwd=str(app),
        ).returncode
    except Exception as exc:
        log(f"自检没跑起来：{exc!r}")
        return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="WAA v2 Release 打包工具")
    ap.add_argument(
        "--with-resources",
        action="store_true",
        help="随包附带 out/ArknightsGameResource 与 out/gamedata 游戏资源",
    )
    ap.add_argument(
        "--build-web",
        action="store_true",
        help="打包前先在 web/ 目录执行 npm run build 生成静态产物",
    )
    args = ap.parse_args(argv)

    if not PY.exists():
        log("[错误] 找不到 .venv。请先创建虚拟环境并安装依赖：")
        log("        py -3.12 -m venv .venv")
        log("        .venv\\Scripts\\python.exe -m pip install -e .[dev]")
        return 1

    include_web_dist = ensure_web_dist(args.build_web)

    version = app_version()
    app = DIST / f"WAA-v{version}"
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out = build(stamp, include_web_dist=include_web_dist)
    assemble(out, args.with_resources, app)

    size_mb = sum(f.stat().st_size for f in app.rglob("*") if f.is_file()) // 1048576
    log("")
    log(f"完成：release/{app.name}/  （{size_mb} MB，构建目录 build/dist_{stamp}）")
    log(f"  启动：双击 release/{app.name}/WAA.exe（将启动本地 WebUI 服务并自动打开浏览器）")

    zip_path = make_zip(app)
    log(f"  发布包：release/{zip_path.name}（{zip_path.stat().st_size // 1048576} MB）")

    rc = selftest(app)
    if rc != 0:
        log("")
        log("[失败] 打包后自检门禁未全部通过，见上面 FAIL 行。")
        return rc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
