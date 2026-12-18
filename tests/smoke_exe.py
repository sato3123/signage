# -*- coding: utf-8 -*-
"""
ビルドした実行ファイル（build/release）を、Python 環境に頼らず実際に動かして確認する

    python tests/smoke_exe.py

1. SignageAdmin --build           : PDF/PNG を変換して NAS に公開できるか
2. SignageAdmin --publish-player  : プレーヤー（exe）を NAS に配信できるか
3. SignageLauncher                : NAS からプレーヤーを取り込み、起動・同期できるか
4. 新しいプレーヤーを配信          : 表示側が自動で更新・再起動するか
5. SignageAdmin --watch           : ソースにファイルを足すと、表示側まで自動で反映されるか
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import make_pdf, make_png  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
REL = REPO / "build" / "release"
EXE = ".exe" if os.name == "nt" else ""


def clean_env():
    """exe が開発用の Python に頼っていないことを確かめるため、Python 関連の環境変数を外す"""
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("PYTHON", "VIRTUAL_ENV", "CONDA"))}
    path = env.get("PATH", "").split(os.pathsep)
    env["PATH"] = os.pathsep.join(p for p in path if "python" not in p.lower())
    env["QT_QPA_PLATFORM"] = "offscreen"
    return env


def wait_for(path: Path, text: str, timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if text in path.read_text(encoding="utf-8"):
                return True
        except OSError:
            pass
        time.sleep(1)
    return False


def kill_tree(proc):
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        os.killpg(proc.pid, signal.SIGKILL)


def main():
    work = Path(tempfile.mkdtemp(prefix="signage_smoke_"))
    admin, display, nas, src = work / "SignageAdmin", work / "SignageDisplay", work / "nas", work / "src"
    shutil.copytree(REL / "SignageAdmin", admin)
    shutil.copytree(REL / "SignageDisplay", display)
    nas.mkdir()
    make_pdf(src / "10_b.pdf", 2)
    make_pdf(src / "2_a.pdf", 1)
    make_png(src / "sub" / "z.png")

    json.dump({"nas_root": str(nas), "cache_dir": str(work / "cache"), "min_file_age_sec": 0,
               "watch_interval_sec": 5},
              open(admin / "settings.json", "w", encoding="utf-8"))
    json.dump({"channels": [{"id": "lobby", "width": 1280, "height": 720, "interval_sec": 5,
                             "sources": [{"type": "folder", "path": str(src)}]}]},
              open(admin / "channels.json", "w", encoding="utf-8"))
    json.dump({"nas_root": str(nas), "channel": "lobby", "sync_interval_sec": 10},
              open(display / "display.json", "w", encoding="utf-8"))
    env = clean_env()
    admin_exe = str(admin / f"SignageAdmin{EXE}")

    print("1) SignageAdmin --build", flush=True)
    r = subprocess.run([admin_exe, "--build"], env=env, timeout=600)
    print((admin / "logs" / "build.log").read_text(encoding="utf-8"))
    assert r.returncode == 0, f"build failed rc={r.returncode}"
    m = json.loads((nas / "channels" / "lobby" / "manifest.json").read_text(encoding="utf-8"))
    labels = [s["label"] for s in m["slides"]]
    assert labels == ["src/2_a.pdf p1", "src/10_b.pdf p1", "src/10_b.pdf p2", "src/sub/z.png p1"], labels

    print("2) SignageAdmin --publish-player", flush=True)
    r = subprocess.run([admin_exe, "--publish-player"], env=env, timeout=600)
    assert r.returncode == 0
    v1 = (nas / "app" / "version.txt").read_text().strip()
    assert (nas / "app" / f"player{EXE}").exists()

    print("3) SignageLauncher", flush=True)
    kw = {"creationflags": 0x00000200} if os.name == "nt" else {"start_new_session": True}
    proc = subprocess.Popen([str(display / f"SignageLauncher{EXE}")], cwd=str(display), env=env, **kw)
    try:
        plog = display / "cache" / "player.log"
        ok = wait_for(plog, "更新: チャンネル lobby / 4 枚", 180)
        print((display / "cache" / "launcher.log").read_text(encoding="utf-8"))
        if plog.exists():
            print(plog.read_text(encoding="utf-8"))
        assert ok, "player did not sync"
        assert (display / "app" / "version.txt").read_text().strip() == v1

        print("4) publish new player -> auto update", flush=True)
        time.sleep(1.1)
        (admin / "player" / "smoke_marker.txt").write_text("v2")
        r = subprocess.run([admin_exe, "--publish-player"], env=env, timeout=600)
        assert r.returncode == 0
        v2 = (nas / "app" / "version.txt").read_text().strip()
        assert v2 != v1
        ok = wait_for(plog, f"起動 version={v2}", 180)
        print((display / "cache" / "launcher.log").read_text(encoding="utf-8"))
        assert ok, "auto update did not happen"

        print("5) SignageAdmin --watch -> add a file -> display updates", flush=True)
        watcher = subprocess.Popen([admin_exe, "--watch"], env=env, **kw)
        try:
            time.sleep(10)
            make_pdf(src / "3_new.pdf", 1, "NEW")
            ok = wait_for(plog, "更新: チャンネル lobby / 5 枚", 120)
            print((admin / "logs" / "build.log").read_text(encoding="utf-8")[-1500:])
            assert ok, "watcher change was not reflected on the display"
        finally:
            kill_tree(watcher)
    finally:
        kill_tree(proc)
    print("SMOKE TEST PASSED")


if __name__ == "__main__":
    main()
