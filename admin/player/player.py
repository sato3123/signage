# -*- coding: utf-8 -*-
"""
サイネージ プレーヤー（表示PC用）

このファイルは管理PCから NAS に配信され、表示PCの launcher.pyw が自動で取り込みます。
変換は管理PCが済ませているので、ここでは NAS の画像をローカルにコピーして表示するだけです。

    <表示PCのルート>/display.json   端末ごとの設定
    <表示PCのルート>/app/            このプログラム（自動更新）
    <表示PCのルート>/cache/          ローカルキャッシュ（オフライン時もここから表示）

操作: → / ← 手動送り、Esc / Ctrl+Q 終了（display.json で無効化可）
"""
import json
import logging
import os
import shutil
import socket
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPalette, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

# exe 版（player.exe）なら exe のあるフォルダ、スクリプト版なら player.py のあるフォルダ
APP_DIR = (Path(sys.executable) if getattr(sys, "frozen", False) else Path(__file__)).resolve().parent
ROOT = APP_DIR.parent
CACHE = ROOT / "cache"
EXIT_UPDATE = 3   # launcher に「更新して再起動して」と伝える終了コード

DEFAULTS = {
    "nas_root": r"\\NAS\signage",
    "channel": "default",
    "sync_interval_sec": 30,      # NAS の更新を確認する間隔（秒）
    "screen_index": 0,
    "background_color": "#000000",
    "allow_exit_key": True,
    "keep_display_on": True,
}

log = logging.getLogger("player")


def load_json(path: Path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path: Path, data):
    tmp = path.with_name("." + path.name + ".part")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


# --------------------------------------------------------------------------
class Syncer:
    """NAS → ローカルキャッシュ。NAS に届かなければ何もしない（キャッシュで表示継続）"""

    def __init__(self, cfg, on_updated, on_update_available):
        self.cfg = cfg
        self.nas = Path(cfg["nas_root"])
        self.images = CACHE / "images"
        self.images.mkdir(parents=True, exist_ok=True)
        self.manifest = CACHE / "manifest.json"
        self.on_updated = on_updated
        self.on_update_available = on_update_available

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                self.sync_once()
            except Exception:
                log.exception("同期エラー")
            time.sleep(self.interval())

    def interval(self) -> float:
        # 旧版の sync_interval_min（既定5分）は使わず、秒指定（既定30秒）で確認する
        return max(10.0, float(self.cfg["sync_interval_sec"]))

    def channel(self, online: bool) -> str:
        """NAS の displays.json で自分のPC名に割り当てられたチャンネル。無ければ display.json の値"""
        saved = CACHE / "channel.txt"
        if online:
            host = socket.gethostname().lower()
            mapping = load_json(self.nas / "displays.json", {})
            ch = next((v for k, v in mapping.items() if k.lower() == host), None) or self.cfg["channel"]
            if read_text(saved) != ch:
                saved.write_text(ch, encoding="utf-8")
            return ch
        return read_text(saved) or self.cfg["channel"]

    def sync_once(self):
        try:
            online = (self.nas / "channels").is_dir()
        except OSError:
            online = False
        if not online:
            log.warning("NAS に接続できません。キャッシュで表示を続けます: %s", self.nas)
            return

        # プレーヤーの更新確認
        remote_v = read_text(self.nas / "app" / "version.txt")
        if (remote_v and remote_v != read_text(APP_DIR / "version.txt")
                and remote_v != read_text(CACHE / "bad_version.txt")):
            log.info("新しいプレーヤーがあります: %s", remote_v)
            self.on_update_available()
            return

        ch = self.channel(True)
        src = self.nas / "channels" / ch
        remote = load_json(src / "manifest.json", None)
        if remote is None:
            log.error("チャンネル %s の manifest.json がありません", ch)
            return
        local = load_json(self.manifest, {})
        if local.get("signature") == remote.get("signature") and local.get("channel") == ch:
            return

        for s in remote.get("slides", []):
            dst = self.images / s["file"]
            if dst.exists():
                continue
            part = dst.with_name("." + dst.name + ".part")
            try:
                shutil.copyfile(src / "images" / s["file"], part)
                os.replace(part, dst)
            except OSError as e:
                log.warning("画像のコピーに失敗。次回に再試行します: %s", e)
                return   # 揃わないうちは切り替えない

        remote["channel"] = ch
        save_json(self.manifest, remote)
        keep = {s["file"] for s in remote.get("slides", [])}
        for p in self.images.iterdir():
            if p.name not in keep:
                try:
                    p.unlink()
                except OSError:
                    pass
        log.info("更新: チャンネル %s / %d 枚 (%s)", ch, len(remote.get("slides", [])), remote.get("published", ""))
        self.on_updated()


# --------------------------------------------------------------------------
class Bridge(QObject):
    updated = Signal()
    update_available = Signal()


class SignageWindow(QWidget):
    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.slides, self.index = [], -1
        self.reload_pending = True

        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(cfg["background_color"]))
        self.setPalette(pal)
        self.setAutoFillBackground(True)
        self.setCursor(Qt.BlankCursor)

        self.label = QLabel(alignment=Qt.AlignCenter)
        self.label.setStyleSheet("color:#888;")
        self.label.setFont(QFont("Meiryo", 28))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.label)

        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self.next_slide)

    def mark_updated(self):
        """新しい内容が届いたらすぐ反映する"""
        action = self._reload()
        if action == "redraw":        # 表示中のページの中身が更新された → その場で描き替え
            if not self._draw(self.index):
                self.next_slide()
        elif action == "next":        # 表示中のページが消えた／初めての表示 → すぐ次へ
            self.next_slide()

    def _reload(self):
        """manifest を読み直す。戻り値: "none" / "redraw" / "next" """
        self.reload_pending = False
        m = load_json(CACHE / "manifest.json", {})
        new = [s for s in m.get("slides", []) if (CACHE / "images" / s["file"]).exists()]
        old, old_index = self.slides, self.index
        cur = old[old_index] if 0 <= old_index < len(old) else None
        self.slides = new
        if cur is None or not new:
            self.index = -1
            return "next"
        files = [s["file"] for s in new]
        if cur["file"] in files:
            self.index = files.index(cur["file"])
            return "none"
        labels = [s.get("label") for s in new]
        if cur.get("label") and cur["label"] in labels:
            self.index = labels.index(cur["label"])
            return "redraw"
        self.index = min(old_index, len(new)) - 1   # 消えたページの位置から続ける
        return "next"

    def _draw(self, i) -> bool:
        s = self.slides[i]
        pix = QPixmap(str(CACHE / "images" / s["file"]))
        if pix.isNull():
            return False
        dpr = self.devicePixelRatioF()
        scaled = pix.scaled(self.size() * dpr, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        scaled.setDevicePixelRatio(dpr)
        self.label.setPixmap(scaled)
        return True

    def next_slide(self, step=1):
        if self.reload_pending:
            self._reload()
        if not self.slides:
            self.label.setPixmap(QPixmap())
            self.label.setText("表示するコンテンツがありません")
            self.timer.start(10_000)
            return
        for _ in range(len(self.slides)):
            self.index = (self.index + step) % len(self.slides)
            if self._draw(self.index):
                self.timer.start(int(float(self.slides[self.index].get("duration", 10)) * 1000))
                return
            self.reload_pending = True
        self.timer.start(10_000)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Right:
            self.next_slide(1)
        elif e.key() == Qt.Key_Left:
            self.next_slide(-1)
        elif self.cfg["allow_exit_key"] and (
                e.key() == Qt.Key_Escape or (e.key() == Qt.Key_Q and e.modifiers() & Qt.ControlModifier)):
            QApplication.exit(0)


def main():
    cfg = dict(DEFAULTS)
    cfg.update(load_json(ROOT / "display.json", {}))
    CACHE.mkdir(parents=True, exist_ok=True)
    h = RotatingFileHandler(CACHE / "player.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
    log.info("起動 version=%s host=%s", read_text(APP_DIR / "version.txt"), socket.gethostname())

    app = QApplication(sys.argv)
    screens = app.screens()
    screen = screens[min(int(cfg["screen_index"]), len(screens) - 1)]

    bridge = Bridge()
    win = SignageWindow(cfg)
    bridge.updated.connect(win.mark_updated)
    bridge.update_available.connect(lambda: app.exit(EXIT_UPDATE))
    syncer = Syncer(cfg, bridge.updated.emit, bridge.update_available.emit)

    win.setGeometry(screen.geometry())
    win.showFullScreen()
    win.next_slide()      # まずキャッシュの内容を即表示
    syncer.start()

    if cfg["keep_display_on"] and os.name == "nt":
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x1 | 0x2)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
