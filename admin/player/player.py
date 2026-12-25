# -*- coding: utf-8 -*-
"""
サイネージ プレーヤー（表示PC用）

このファイルは管理PCから NAS に配信され、表示PCの launcher.pyw が自動で取り込みます。
変換は管理PCが済ませているので、ここでは NAS の画像をローカルにコピーして表示するだけです。
画面を分割する場合は、区画ごとに別のチャンネルを、それぞれの秒数で切り替えます。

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

from PySide6.QtCore import QObject, QSize, Qt, QTimer, Signal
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
        remote = load_json(self.nas / "channels" / ch / "manifest.json", None)
        if remote is None:
            log.error("チャンネル %s の manifest.json がありません", ch)
            return
        local = load_json(self.manifest, {})
        known = {z["channel"]: {k: z.get(k) for k in ("channel", "signature", "slides")}
                 for z in state_zones(local) if z.get("channel")}
        try:
            if remote.get("type") == "split":
                state = {"type": "split", "channel": ch, "gap": remote.get("gap", 0),
                         "zones": [{**{k: z[k] for k in ("x", "y", "w", "h")}, "fit": z.get("fit", "contain"),
                                    **self._fetch(z["channel"], known)}
                                   for z in remote.get("zones", [])]}
            else:
                state = {**self._fetch(ch, known, remote), "fit": remote.get("fit", "contain")}
        except OSError as e:
            log.warning("画像のコピーに失敗。次回に再試行します: %s", e)
            return   # 揃わないうちは切り替えない
        if state_key(state) == state_key(local):
            return

        save_json(self.manifest, state)
        zones = state_zones(state)
        keep = {s["file"] for z in zones for s in z["slides"]}
        for p in self.images.iterdir():
            if p.name not in keep:
                try:
                    p.unlink()
                except OSError:
                    pass
        count = sum(len(z["slides"]) for z in zones)
        if state.get("type") == "split":
            log.info("更新: 分割画面 %s / %d 区画 / 計 %d 枚", ch, len(zones), count)
        else:
            log.info("更新: チャンネル %s / %d 枚 (%s)", ch, count, remote.get("published", ""))
        self.on_updated()

    def _fetch(self, ch, known, remote=None):
        """1チャンネル分の画像をローカルに揃える。揃えられないときは手元の内容を使い、無ければ OSError"""
        src = self.nas / "channels" / ch
        if remote is None:
            remote = load_json(src / "manifest.json", None) if ch else None
            if remote is None or remote.get("type") == "split":
                log.error("区画に表示するチャンネル「%s」がありません", ch)
                return known.get(ch) or {"channel": ch, "signature": "", "slides": []}
        old = known.get(ch)
        if old and old.get("signature") == remote.get("signature"):
            return old
        slides = remote.get("slides", [])
        try:
            for s in slides:
                dst = self.images / s["file"]
                if not dst.exists():
                    part = dst.with_name("." + dst.name + ".part")
                    shutil.copyfile(src / "images" / s["file"], part)
                    os.replace(part, dst)
        except OSError as e:
            if not old:
                raise
            log.warning("画像のコピーに失敗。次回に再試行します: %s", e)
            return old
        return {"channel": ch, "signature": remote.get("signature"), "slides": slides}


def state_zones(state):
    """手元の manifest を区画のリストにする（分割なしは、画面全体の1区画）"""
    if state.get("type") == "split":
        zones = state.get("zones", [])
    else:
        zones = [{"channel": state.get("channel", ""), "signature": state.get("signature"),
                  "fit": state.get("fit", "contain"), "slides": state.get("slides", [])}]
    return [{"x": 0, "y": 0, "w": 100, "h": 100, **z} for z in zones]


def state_key(state):
    return (state.get("type"), state.get("channel"), state.get("gap", 0),
            [(z["x"], z["y"], z["w"], z["h"], z.get("channel"), z.get("signature"),
              z.get("fit", "contain")) for z in state_zones(state)])


# --------------------------------------------------------------------------
class Bridge(QObject):
    updated = Signal()
    update_available = Signal()


ASPECT = {"contain": Qt.KeepAspectRatio, "cover": Qt.KeepAspectRatioByExpanding, "stretch": Qt.IgnoreAspectRatio}


class SlideView(QWidget):
    """1区画分の表示。区画ごとに独立して切り替わる"""

    def __init__(self, parent):
        super().__init__(parent)
        self.channel, self.fit = None, "contain"
        self.slides, self.index = [], -1
        self.label = QLabel(alignment=Qt.AlignCenter)
        self.label.setStyleSheet("color:#888;")
        self.label.setWordWrap(True)
        self.label.setMinimumSize(1, 1)          # 画像の大きさに引きずられず、区画の大きさに従う
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.label)
        self.stamp = QLabel(self)                # 取得日時（画面の隅に小さく重ねる）
        self.stamp.setStyleSheet("color: rgba(255,255,255,190); background: rgba(0,0,0,90);"
                                 "border-radius: 3px; padding: 1px 5px;")
        self.stamp.hide()
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self.next_slide)

    def update_slides(self, channel, new, fit="contain"):
        """新しい内容が届いたらすぐ反映する"""
        refit, self.fit = fit != self.fit, fit
        old, old_index = self.slides, self.index
        cur = old[old_index] if 0 <= old_index < len(old) and channel == self.channel else None
        self.channel, self.slides = channel, new
        if cur is None or not new:               # 初めての表示／別のチャンネルになった
            self.index = -1
            return self.next_slide()
        files = [s["file"] for s in new]
        labels = [s.get("label") for s in new]
        if cur["file"] in files:                 # 表示中のページに変更なし → そのまま
            self.index = files.index(cur["file"])
            if refit:
                self._draw(self.index)
            self._show_stamp(self.slides[self.index])
        elif cur.get("label") and cur["label"] in labels:   # 中身が更新された → その場で描き替え
            self.index = labels.index(cur["label"])
            if not self._draw(self.index):
                self.next_slide()
        else:                                    # 表示中のページが消えた → すぐ次へ
            self.index = min(old_index, len(new)) - 1
            self.next_slide()

    def _draw(self, i) -> bool:
        pix = QPixmap(str(CACHE / "images" / self.slides[i]["file"]))
        if pix.isNull():
            return False
        dpr = self.devicePixelRatioF()
        size = (self.size() * dpr).expandedTo(QSize(1, 1))
        scaled = pix.scaled(size, ASPECT.get(self.fit, Qt.KeepAspectRatio), Qt.SmoothTransformation)
        if self.fit == "cover":                  # 中央を残して、はみ出した分を切り落とす
            scaled = scaled.copy((scaled.width() - size.width()) // 2, (scaled.height() - size.height()) // 2,
                                 size.width(), size.height())
        scaled.setDevicePixelRatio(dpr)
        self.label.setPixmap(scaled)
        self._show_stamp(self.slides[i])
        return True

    def _show_stamp(self, slide):
        text = slide.get("stamp")
        self.stamp.setVisible(bool(text))
        if not text:
            return
        font = QFont("Meiryo")
        font.setPixelSize(max(10, min(26, round(self.height() * 0.016))))
        self.stamp.setFont(font)
        self.stamp.setText(text)
        self.stamp.adjustSize()
        m, pos = 4, slide.get("stamp_pos", "br")
        self.stamp.move(m if "l" in pos else self.width() - self.stamp.width() - m,
                        m if "t" in pos else self.height() - self.stamp.height() - m)
        self.stamp.raise_()

    def next_slide(self, step=1):
        for _ in range(len(self.slides)):
            self.index = (self.index + step) % len(self.slides)
            if self._draw(self.index):
                self.timer.start(int(float(self.slides[self.index].get("duration", 10)) * 1000))
                return
        if not self.slides:
            self.stamp.hide()
            self.label.setPixmap(QPixmap())
            self.label.setFont(QFont("Meiryo", max(10, min(28, self.width() // 40))))
            self.label.setText("表示するコンテンツがありません")
        self.timer.start(10_000)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if 0 <= self.index < len(self.slides):
            self._draw(self.index)


class SignageWindow(QWidget):
    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.views, self.zones, self.gap = [], [], 0

        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(cfg["background_color"]))
        self.setPalette(pal)
        self.setAutoFillBackground(True)
        self.setCursor(Qt.BlankCursor)

    def mark_updated(self):
        """手元の manifest を読み直して、区画の配置と内容に反映する"""
        state = load_json(CACHE / "manifest.json", {})
        self.zones, self.gap = state_zones(state), int(state.get("gap", 0))
        while len(self.views) > len(self.zones):
            v = self.views.pop()
            v.timer.stop()
            v.hide()
            v.deleteLater()
        while len(self.views) < len(self.zones):
            self.views.append(SlideView(self))
        self._place()
        for v, z in zip(self.views, self.zones):
            v.update_slides(z.get("channel"),
                            [s for s in z["slides"] if (CACHE / "images" / s["file"]).exists()],
                            z.get("fit", "contain"))
            v.show()

    def _place(self):
        """区画を % から実際の位置に直す。すき間は、画面の端ではない辺だけに半分ずつ付ける"""
        g = self.gap / 2
        for v, z in zip(self.views, self.zones):
            left, top, right, bottom = z["x"], z["y"], z["x"] + z["w"], z["y"] + z["h"]
            x0 = round(self.width() * left / 100 + (g if left > 0.01 else 0))
            y0 = round(self.height() * top / 100 + (g if top > 0.01 else 0))
            x1 = round(self.width() * right / 100 - (g if right < 99.99 else 0))
            y1 = round(self.height() * bottom / 100 - (g if bottom < 99.99 else 0))
            v.setGeometry(x0, y0, max(1, x1 - x0), max(1, y1 - y0))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._place()

    def next_slide(self, step=1):
        if not self.views:
            self.mark_updated()
            return
        for v in self.views:
            v.next_slide(step)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Right:
            self.next_slide(1)
        elif e.key() == Qt.Key_Left:
            self.next_slide(-1)
        elif self.cfg["allow_exit_key"] and (
                e.key() == Qt.Key_Escape or (e.key() == Qt.Key_Q and e.modifiers() & Qt.ControlModifier)):
            QApplication.exit(0)


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def single_instance(name: str) -> bool:
    """Windows で同じものが二重に動くのを防ぐ。すでに動いていれば False"""
    if os.name != "nt":
        return True
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    single_instance.handle = kernel32.CreateMutexW(None, False, name)    # 終了するまで持ち続ける
    return ctypes.get_last_error() != 183        # ERROR_ALREADY_EXISTS


def ensure_autostart():
    """サインイン時に自動で起動するよう登録する（exe 版のみ）。

    install.bat で作ったスタートアップのショートカットがあれば、それに任せる。
    uninstall_startup.ps1 で解除したとき（autostart_off.txt がある）は登録しない。
    """
    launcher = ROOT / "SignageLauncher.exe"
    if os.name != "nt" or not launcher.exists():
        return
    import winreg
    shortcut = Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Startup\Signage.lnk"
    if (ROOT / "autostart_off.txt").exists() or shortcut.exists():
        return
    command = f'"{launcher}"'
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        try:
            if winreg.QueryValueEx(key, "Signage")[0] == command:
                return
        except FileNotFoundError:
            pass
        winreg.SetValueEx(key, "Signage", 0, winreg.REG_SZ, command)
    log.info("自動起動に登録しました: %s", launcher)


def main():
    cfg = dict(DEFAULTS)
    cfg.update(load_json(ROOT / "display.json", {}))
    CACHE.mkdir(parents=True, exist_ok=True)
    h = RotatingFileHandler(CACHE / "player.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
    log.info("起動 version=%s host=%s", read_text(APP_DIR / "version.txt"), socket.gethostname())
    if not single_instance("Local\\SignagePlayer"):
        log.info("すでに表示中のため、あとから起動した方を終了します")
        return 0
    try:
        ensure_autostart()
    except OSError as e:
        log.warning("自動起動に登録できません（表示は続けます）: %s", e)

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
