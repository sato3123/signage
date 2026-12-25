# -*- coding: utf-8 -*-
"""
ビルドした実行ファイル（build/release）を、Python 環境に頼らず実際に動かして確認する

    python tests/smoke_exe.py

1. SignageAdmin --build           : PDF/PNG を変換して NAS に公開できるか
2. SignageAdmin --publish-player  : プレーヤー（exe）を NAS に配信できるか
3. SignageLauncher                : NAS からプレーヤーを取り込み、起動・同期できるか
4. 新しいプレーヤーを配信          : 表示側が自動で更新・再起動するか
5. SignageAdmin --watch           : ソースにファイルを足すと、表示側まで自動で反映されるか
6. SignageAdmin --forguncy-run    : 模擬 Forguncy にログインして PDF を取得し、表示側まで反映されるか
7. 分割画面                        : 割り当てを分割画面に変えると、表示側が区画に分かれるか
8. 自動起動（Windows のみ）         : 表示側と管理側が、サインイン時の自動起動に登録されるか
"""
import json
import os
import shutil
import signal
import socket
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


def ps(*args):
    return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", *args],
                          capture_output=True, text=True, errors="replace", timeout=180)


def run_value(name):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            return winreg.QueryValueEx(k, name)[0]
    except FileNotFoundError:
        return None


def check_autostart(admin, display, plog, env, work):
    launcher = str(display / "SignageLauncher.exe")
    assert run_value("Signage") == f'"{launcher}"', run_value("Signage")

    # 二重に起動しても、あとから起動した方が静かに終わる
    r = subprocess.run([launcher], cwd=str(display), env=env, timeout=120)
    assert r.returncode == 0 and "すでに表示中" in plog.read_text(encoding="utf-8")

    # install.bat の処理：ショートカットだけになる。解除すると両方なくなる
    lnk = Path(os.environ["APPDATA"]) / r"Microsoft\Windows\Start Menu\Programs\Startup\Signage.lnk"
    r = ps("-File", str(display / "install_startup.ps1"))
    assert r.returncode == 0 and lnk.exists() and run_value("Signage") is None, r.stdout + r.stderr
    target = ps("-Command", f"(New-Object -ComObject WScript.Shell).CreateShortcut('{lnk}').TargetPath").stdout.strip()
    assert os.path.samefile(target, launcher), target
    ps("-File", str(display / "uninstall_startup.ps1"))
    assert not lnk.exists() and (display / "autostart_off.txt").exists()

    beat = work / "cache" / "watch_heartbeat.txt"

    def beats():
        beat.unlink(missing_ok=True)
        end = time.time() + 90
        while time.time() < end and not beat.exists():
            time.sleep(1)
        return beat.exists()

    def stop():
        subprocess.run(["taskkill", "/F", "/IM", "SignageAdmin.exe"], capture_output=True)
        time.sleep(2)
    try:
        r = ps("-File", str(admin / "register_task.ps1"), "-RunKeyOnly")       # タスクが使えないPCの場合
        print(r.stdout, r.stderr)
        assert r.returncode == 0 and "--watch" in (run_value("SignageWatch") or "")
        assert beats(), "watcher did not start (Run key)"
        stop()
        r = ps("-File", str(admin / "register_task.ps1"))
        print(r.stdout, r.stderr)
        assert r.returncode == 0
        q = ps("-Command", "(Get-ScheduledTask -TaskName 'Signage Watch').Triggers[0].CimClass.CimClassName")
        assert "MSFT_TaskLogonTrigger" in q.stdout and run_value("SignageWatch") is None, q.stdout + q.stderr
        assert beats(), "watcher did not start (scheduled task)"
    finally:
        ps("-Command", "Unregister-ScheduledTask -TaskName 'Signage Watch' -Confirm:$false")
        stop()


def main():
    work = Path(tempfile.mkdtemp(prefix="signage_smoke_")).resolve()   # 短縮名（RUNNER~1）を避ける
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

        print("6) SignageAdmin --forguncy-run (mock Forguncy server)", flush=True)
        sys.path.insert(0, str(REPO / "admin"))
        import forguncy
        from test_forguncy import FakeForguncy
        fake = FakeForguncy(work)
        try:
            s = json.load(open(admin / "settings.json", encoding="utf-8"))
            s["forguncy_connections"] = {"本番": {
                "user_service_url": fake.base + "/UserService", "grant_type": "password",
                "client_id": "signage", "client_secret": forguncy.protect("s3cret"), "scope": "app1",
                "username": "display", "password": forguncy.protect("p@ss")}}
            json.dump(s, open(admin / "settings.json", "w", encoding="utf-8"), ensure_ascii=False)
            c = json.load(open(admin / "channels.json", encoding="utf-8"))
            c["forguncy_jobs"] = [{"name": "日報", "connection": "本番", "app_url": fake.base + "/app1",
                                   "command": "ExportPdf", "mode": "download",
                                   "save_folder": str(src / "fg"), "file_name": "99_日報"}]
            json.dump(c, open(admin / "channels.json", "w", encoding="utf-8"), ensure_ascii=False)
            r = subprocess.run([admin_exe, "--forguncy-run", "日報"], env=env, timeout=600)
            print((admin / "logs" / "build.log").read_text(encoding="utf-8")[-1200:])
            assert r.returncode == 0, f"forguncy-run failed rc={r.returncode}"
            assert fake.calls and fake.calls[-1][1] == "ExportPdf"
            ok = wait_for(plog, "更新: チャンネル lobby / 7 枚", 120)
            assert ok, "Forguncy PDF was not reflected on the display"
        finally:
            fake.close()

        print("7) split screen", flush=True)
        c = json.load(open(admin / "channels.json", encoding="utf-8"))
        make_pdf(work / "src2" / "x.pdf", 2)
        c["channels"].append({"id": "side", "sources": [{"type": "folder", "path": str(work / "src2")}]})
        c["split_screens"] = [{"id": "split1", "gap": 6, "zones": [
            {"x": 0, "y": 0, "w": 70, "h": 100, "channel": "lobby"},
            {"x": 70, "y": 0, "w": 30, "h": 100, "channel": "side"}]}]
        json.dump(c, open(admin / "channels.json", "w", encoding="utf-8"), ensure_ascii=False)
        json.dump({socket.gethostname(): "split1"}, open(nas / "displays.json", "w", encoding="utf-8"))
        r = subprocess.run([admin_exe, "--build"], env=env, timeout=600)
        assert r.returncode == 0
        ok = wait_for(plog, "更新: 分割画面 split1 / 2 区画 / 計 9 枚", 120)
        print(plog.read_text(encoding="utf-8")[-600:])
        assert ok, "split screen was not reflected on the display"

        if os.name == "nt":
            print("8) automatic start", flush=True)
            check_autostart(admin, display, plog, env, work)
    finally:
        kill_tree(proc)
    print("SMOKE TEST PASSED")


if __name__ == "__main__":
    main()
