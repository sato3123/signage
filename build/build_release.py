# -*- coding: utf-8 -*-
"""
配布用の実行ファイル一式を作る（Python のある PC で1回だけ実行）

    python build/build_release.py

出力:
    build/release/SignageAdmin/     管理PCへコピー（Python 不要）
        SignageAdmin.exe, _internal/, settings.json, channels.json, install.bat, ...
        player/                     表示PCへ配信するプレーヤー（player.exe 一式）
    build/release/SignageDisplay/   表示PCへコピー（Python 不要）
        SignageLauncher.exe, _internal/, display.json, install.bat, ...
"""
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
B = ROOT / "build"
DIST, WORK, SPEC, REL = B / "dist", B / "work", B / "spec", B / "release"
EXE = ".exe" if sys.platform == "win32" else ""


def pyinstaller(name, script, *extra):
    print(f"\n===== {name} =====", flush=True)
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
                    "--name", name, "--distpath", str(DIST), "--workpath", str(WORK),
                    "--specpath", str(SPEC), *extra, str(script)], check=True)


def copy_files(src_dir: Path, dst_dir: Path, names, rename=None):
    for n in names:
        shutil.copy2(src_dir / n, dst_dir / ((rename or {}).get(n, n)))


def main():
    shutil.rmtree(DIST, ignore_errors=True)
    shutil.rmtree(REL, ignore_errors=True)
    admin, display = ROOT / "admin", ROOT / "display"

    # Qt の使わない大きなモジュールは除外してサイズを抑える
    qt_excludes = []
    for m in ("QtWebEngineCore", "QtWebEngineWidgets", "QtQuick", "QtQml", "Qt3DCore",
              "QtMultimedia", "QtCharts", "QtDataVisualization", "QtPdf", "QtSql"):
        qt_excludes += ["--exclude-module", f"PySide6.{m}"]

    # 使わない大型ライブラリを巻き込まないように除外
    for m in ("cv2", "scipy", "numpy", "onnxruntime", "matplotlib", "pandas", "torch",
              "tkinter", "gi", "IPython", "PIL"):
        qt_excludes += ["--exclude-module", m]

    pyinstaller("player", admin / "player" / "player.py", *qt_excludes)
    pyinstaller("SignageLauncher", display / "launcher.pyw")
    admin_extra = ["--collect-all", "playwright", *qt_excludes]
    if sys.platform == "win32":
        admin_extra += ["--hidden-import", "win32timezone", "--hidden-import", "pythoncom"]
    pyinstaller("SignageAdmin", admin / "manager.py", "--paths", str(admin), *admin_extra)

    # ---- 管理PC用
    out = REL / "SignageAdmin"
    shutil.copytree(DIST / "SignageAdmin", out)
    copy_files(admin, out, ["settings.json", "channels.json", "register_task.ps1", "install_exe.bat"],
               {"install_exe.bat": "install.bat"})
    shutil.copytree(DIST / "player", out / "player")
    shutil.copy2(admin / "player" / "requirements.txt", out / "player" / "requirements.txt")

    # ---- 表示PC用
    out = REL / "SignageDisplay"
    shutil.copytree(DIST / "SignageLauncher", out)
    copy_files(display, out, ["display.json", "install_startup.ps1", "uninstall_startup.ps1", "install_exe.bat"],
               {"install_exe.bat": "install.bat"})
    shutil.copy2(ROOT / "README.md", REL / "README.md")

    print(f"\n完成: {REL}")
    for d in sorted(REL.iterdir()):
        if d.is_dir():
            size = sum(p.stat().st_size for p in d.rglob("*") if p.is_file()) / 1e6
            print(f"  {d.name:16s} {size:7.1f} MB")


if __name__ == "__main__":
    main()
