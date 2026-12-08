# -*- coding: utf-8 -*-
"""
表示PC用ランチャー（スタートアップから起動）

- NAS の <nas_root>/app に新しい版があれば app フォルダへ取り込んでから player.exe（または player.py）を起動
- player.py が「更新あり」（終了コード 3）で終わったら、更新して再起動
- 異常終了したら 5 秒後に再起動。新しい版が起動直後に 3 回続けて落ちたら前の版へ戻す
- NAS に繋がらなくても、手元の app でそのまま起動する
"""
import filecmp
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)   # SignageLauncher.exe として動いているか
ROOT = (Path(sys.executable) if FROZEN else Path(__file__)).resolve().parent
APP, APP_NEW, APP_OLD = ROOT / "app", ROOT / "app_new", ROOT / "app_old"
CACHE = ROOT / "cache"
BAD = CACHE / "bad_version.txt"
EXIT_UPDATE = 3
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

CACHE.mkdir(exist_ok=True)
log = logging.getLogger("launcher")
_h = RotatingFileHandler(CACHE / "launcher.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")
_h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
log.addHandler(_h)
log.setLevel(logging.INFO)


def cfg():
    try:
        with open(ROOT / "display.json", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def version(d: Path) -> str:
    try:
        return (d / "version.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def pip_install(req: Path):
    py = Path(sys.executable)
    if py.name.lower() == "pythonw.exe":
        py = py.with_name("python.exe")
    try:
        subprocess.run([str(py), "-m", "pip", "install", "-q", "-r", str(req)],
                       timeout=1800, creationflags=NO_WINDOW, check=True)
        log.info("パッケージを更新しました")
    except Exception as e:
        log.warning("パッケージ更新に失敗（続行）: %s", e)


def replace_dir(src: Path, dst: Path):
    """フォルダの差し替え。終了直後の exe はウイルス対策ソフト等で一瞬ロックされることがあるので再試行"""
    for i in range(20):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(0.5)
    os.replace(src, dst)


def player_command():
    for name in ("player.exe", "player"):   # Windows / それ以外
        exe = APP / name
        if exe.is_file():
            return [str(exe)]
    if (APP / "player.py").exists() and not FROZEN:
        return [sys.executable, str(APP / "player.py")]
    return None


def try_update():
    nas_app = Path(cfg().get("nas_root", r"\\NAS\signage")) / "app"
    try:
        rv = version(nas_app)
    except OSError:
        return
    if not rv or rv == version(APP) or rv == (BAD.read_text().strip() if BAD.exists() else ""):
        return
    log.info("更新開始: %s -> %s", version(APP) or "(なし)", rv)
    try:
        shutil.rmtree(APP_NEW, ignore_errors=True)
        shutil.copytree(nas_app, APP_NEW, ignore=shutil.ignore_patterns("__pycache__", ".*"))
        if version(APP_NEW) != rv:     # コピー中に配信が入れ替わった
            raise RuntimeError("配信中のため次回に再試行")
        req_new, req_old = APP_NEW / "requirements.txt", APP / "requirements.txt"
        if (not FROZEN and req_new.exists()
                and not (req_old.exists() and filecmp.cmp(req_new, req_old, shallow=False))):
            pip_install(req_new)   # スクリプト版のときだけ（exe 版は必要なものが同梱済み）
        shutil.rmtree(APP_OLD, ignore_errors=True)
        if APP.exists():
            replace_dir(APP, APP_OLD)
        replace_dir(APP_NEW, APP)
        log.info("更新完了: %s", rv)
    except Exception as e:
        log.warning("更新できませんでした（今の版で起動）: %s", e)
        shutil.rmtree(APP_NEW, ignore_errors=True)


def rollback():
    if not APP_OLD.exists():
        return
    bad = version(APP)
    log.error("version %s が起動直後に繰り返し落ちたため、前の版 %s に戻します", bad, version(APP_OLD))
    BAD.write_text(bad, encoding="utf-8")
    shutil.rmtree(APP, ignore_errors=True)
    replace_dir(APP_OLD, APP)


def main():
    fails = 0
    while True:
        try_update()
        cmd = player_command()
        if not cmd:
            log.warning("プレーヤーがまだありません（NAS からの初回取得待ち）")
            time.sleep(30)
            continue
        started = time.time()
        try:
            rc = subprocess.call(cmd, cwd=str(APP), creationflags=NO_WINDOW)
        except OSError as e:
            log.error("プレーヤーを起動できません: %s", e)
            rc = -1
        if rc == 0:
            log.info("終了")
            break
        if rc == EXIT_UPDATE:
            fails = 0
            continue
        log.warning("プレーヤーが異常終了しました (code=%s)", rc)
        fails = fails + 1 if time.time() - started < 60 else 0
        if fails >= 3:
            rollback()
            fails = 0
        time.sleep(5)


if __name__ == "__main__":
    while True:
        try:
            main()
            break
        except Exception:
            log.exception("ランチャーで予期しないエラー。10秒後に再開します")
            time.sleep(10)
