# -*- coding: utf-8 -*-
"""表示PC側：NAS との同期、表示、ランチャーの自動更新・ロールバック"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import REPO, make_pdf


@pytest.fixture
def published(b, tmp_path):
    """管理側で2チャンネルを公開した NAS"""
    s1 = tmp_path / "s1"
    make_pdf(s1 / "a.pdf", 2)
    make_pdf(s1 / "b.pdf", 1)
    b.save_json(b.CHANNELS_PATH, {"channels": [
        {"id": "lobby", "interval_sec": 7, "sources": [{"type": "folder", "path": str(s1)}]},
        {"id": "other", "interval_sec": 3, "sources": [{"type": "folder", "path": str(s1)}]},
    ]})
    assert b.build()
    return b.NAS


def cfg_for(player_mod, nas, **kw):
    c = dict(player_mod.DEFAULTS)
    c.update(nas_root=str(nas), channel="lobby", **kw)
    return c


def test_player_sync_and_offline(player_mod, published):
    events = []
    s = player_mod.Syncer(cfg_for(player_mod, published), lambda: events.append("u"), lambda: events.append("upd"))
    s.sync_once()
    m = json.loads(s.manifest.read_text(encoding="utf-8"))
    assert m["channel"] == "lobby" and len(m["slides"]) == 3
    assert all((s.images / x["file"]).exists() for x in m["slides"])
    assert events == ["u"]

    s.sync_once()                       # 変更なし → 通知なし
    assert events == ["u"]

    # NAS が見えなくなってもキャッシュは残る
    offline = player_mod.Syncer(cfg_for(player_mod, published.parent / "nope"), lambda: events.append("u"), lambda: None)
    offline.sync_once()
    assert len(json.loads(s.manifest.read_text(encoding="utf-8"))["slides"]) == 3


def test_player_channel_assignment_by_hostname(player_mod, published):
    (published / "displays.json").write_text(
        json.dumps({socket.gethostname().upper(): "other"}), encoding="utf-8")
    s = player_mod.Syncer(cfg_for(player_mod, published), lambda: None, lambda: None)
    s.sync_once()
    m = json.loads(s.manifest.read_text(encoding="utf-8"))
    assert m["channel"] == "other"
    assert {x["duration"] for x in m["slides"]} == {3}


def test_player_detects_new_version(player_mod, published):
    (published / "app").mkdir()
    (published / "app" / "version.txt").write_text("v2")
    events = []
    s = player_mod.Syncer(cfg_for(player_mod, published), lambda: events.append("u"), lambda: events.append("upd"))
    s.sync_once()
    assert events == ["upd"]
    # 不具合で戻された版は無視する
    (player_mod.CACHE / "bad_version.txt").write_text("v2")
    events.clear()
    s.sync_once()
    assert events == ["u"]


def test_player_window_cycles_slides(player_mod, published):
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    s = player_mod.Syncer(cfg_for(player_mod, published), lambda: None, lambda: None)
    s.sync_once()
    w = player_mod.SignageWindow(cfg_for(player_mod, published))
    w.resize(960, 540)
    seen = []
    for _ in range(4):
        w.next_slide()
        seen.append(w.views[0].index)
        assert not w.views[0].label.pixmap().isNull()
    assert seen == [0, 1, 2, 0]
    assert w.views[0].timer.interval() == 7000
    w.next_slide(-1)
    assert w.views[0].index == 2
    w.close()
    app.processEvents()


# ---------------------------------------------------------------- launcher
FAKE_PLAYER = """
import sys, pathlib
here = pathlib.Path(__file__).resolve().parent
log = here.parent / "cache" / "ran.txt"
log.parent.mkdir(exist_ok=True)
with open(log, "a") as f:
    f.write((here / "version.txt").read_text().strip() + "\\n")
sys.exit({code})
"""


def publish_fake(nas: Path, version: str, code: int):
    app = nas / "app"
    shutil.rmtree(app, ignore_errors=True)
    app.mkdir(parents=True)
    (app / "player.py").write_text(FAKE_PLAYER.format(code=code))
    (app / "version.txt").write_text(version)


def run_launcher(root: Path, timeout=120):
    return subprocess.run([sys.executable, str(root / "launcher.pyw")], timeout=timeout, cwd=str(root))


@pytest.fixture
def display_root(tmp_path):
    root = tmp_path / "display"
    root.mkdir()
    shutil.copy2(REPO / "display" / "launcher.pyw", root / "launcher.pyw")
    nas = tmp_path / "nas"
    nas.mkdir()
    (root / "display.json").write_text(json.dumps({"nas_root": str(nas)}), encoding="utf-8")
    return root, nas


def test_launcher_first_install_and_update(display_root):
    root, nas = display_root
    publish_fake(nas, "v1", 0)
    run_launcher(root)
    assert (root / "app" / "version.txt").read_text() == "v1"
    publish_fake(nas, "v2", 0)
    run_launcher(root)
    assert (root / "app" / "version.txt").read_text() == "v2"
    assert (root / "app_old" / "version.txt").read_text() == "v1"
    assert (root / "cache" / "ran.txt").read_text().split() == ["v1", "v2"]


def test_launcher_rolls_back_broken_version(display_root):
    root, nas = display_root
    publish_fake(nas, "v1", 0)
    run_launcher(root)
    publish_fake(nas, "v2-broken", 1)      # 起動直後に落ちる版
    t = time.time()
    run_launcher(root)
    assert (root / "cache" / "bad_version.txt").read_text() == "v2-broken"
    assert (root / "app" / "version.txt").read_text() == "v1"
    assert (root / "cache" / "ran.txt").read_text().split() == ["v1", "v2-broken", "v2-broken", "v2-broken", "v1"]
    # 同じ壊れた版は二度と取り込まない
    run_launcher(root)
    assert (root / "app" / "version.txt").read_text() == "v1"


def test_launcher_runs_cached_player_when_nas_offline(display_root):
    root, nas = display_root
    publish_fake(nas, "v1", 0)
    run_launcher(root)
    shutil.rmtree(nas)
    run_launcher(root)
    assert (root / "cache" / "ran.txt").read_text().split() == ["v1", "v1"]


def test_player_redraws_immediately_when_current_page_updated(player_mod, published, b, tmp_path):
    """表示中のファイルが更新されたら、次の切り替えを待たずにその場で描き替える"""
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    cfg = cfg_for(player_mod, published)
    s = player_mod.Syncer(cfg, lambda: None, lambda: None)
    s.sync_once()
    w = player_mod.SignageWindow(cfg)
    w.resize(640, 360)
    w.next_slide()
    w.next_slide()                                     # a.pdf p2 を表示中
    assert w.views[0].slides[w.views[0].index]["label"] == "s1/a.pdf p2"
    before = w.views[0].label.pixmap().toImage()

    make_pdf(tmp_path / "s1" / "a.pdf", 2, "CHANGED")   # 中身を差し替え
    os.utime(tmp_path / "s1" / "a.pdf", (time.time() - 2, time.time() - 2))
    b.build()
    s.sync_once()
    w.mark_updated()
    assert w.views[0].slides[w.views[0].index]["label"] == "s1/a.pdf p2"   # 同じページのまま
    assert w.views[0].label.pixmap().toImage() != before          # 絵は新しい

    (tmp_path / "s1" / "a.pdf").unlink()                 # 表示中のファイルが削除された
    b.build()
    s.sync_once()
    w.mark_updated()
    assert w.views[0].slides[w.views[0].index]["label"] == "s1/b.pdf p1"   # すぐ次のページへ
    w.close()
    app.processEvents()


# ---------------------------------------------------------------- 画面分割
@pytest.fixture
def split_nas(b, tmp_path):
    make_pdf(tmp_path / "s1" / "a.pdf", 2, "A")
    make_pdf(tmp_path / "s2" / "b.pdf", 3, "B")
    b.save_json(b.CHANNELS_PATH, {
        "channels": [
            {"id": "main", "interval_sec": 7, "sources": [{"type": "folder", "path": str(tmp_path / "s1")}]},
            {"id": "side", "interval_sec": 3, "sources": [{"type": "folder", "path": str(tmp_path / "s2")}]}],
        "split_screens": [{"id": "lobby", "name": "分割", "gap": 10, "zones": [
            {"x": 0, "y": 0, "w": 75, "h": 100, "channel": "main"},
            {"x": 75, "y": 0, "w": 25, "h": 100, "channel": "side"}]}]})
    assert b.build()
    return b.NAS


def test_split_zones_rotate_independently(player_mod, split_nas):
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    cfg = cfg_for(player_mod, split_nas)
    events = []
    s = player_mod.Syncer(cfg, lambda: events.append("u"), lambda: None)
    s.sync_once()
    s.sync_once()
    assert events == ["u"]                                  # 変更がなければ通知しない
    w = player_mod.SignageWindow(cfg)
    w.resize(1000, 500)
    w.next_slide()
    left, right = w.views
    assert (left.x(), left.width(), left.height()) == (0, 745, 500)      # すき間 10px は内側の辺だけ
    assert (right.x(), right.width()) == (755, 245)
    assert [v.timer.interval() for v in w.views] == [7000, 3000]
    assert left.label.pixmap().width() <= 745 and right.label.pixmap().width() <= 245
    right.next_slide()                                      # 片方だけ進めても、もう片方は変わらない
    assert (left.index, right.index) == (0, 1)
    w.close()
    app.processEvents()


def test_split_updates_only_changed_zone_and_can_go_back(player_mod, split_nas, b, tmp_path):
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    cfg = cfg_for(player_mod, split_nas)
    s = player_mod.Syncer(cfg, lambda: None, lambda: None)
    s.sync_once()
    w = player_mod.SignageWindow(cfg)
    w.resize(1000, 500)
    w.next_slide()
    w.views[0].next_slide()
    make_pdf(tmp_path / "s2" / "c.pdf", 1, "C")
    b.build()
    s.sync_once()
    w.mark_updated()
    assert w.views[0].index == 1 and [len(v.slides) for v in w.views] == [2, 4]

    # NAS が見えなくても、手元の内容で分割表示できる
    w2 = player_mod.SignageWindow(cfg)
    w2.resize(1000, 500)
    w2.next_slide()
    assert [len(v.slides) for v in w2.views] == [2, 4]

    # 分割をやめて1チャンネルの全画面に戻す
    (split_nas / "displays.json").write_text(json.dumps({socket.gethostname(): "side"}), encoding="utf-8")
    s.sync_once()
    w.mark_updated()
    assert len(w.views) == 1 and w.views[0].width() == 1000 and len(w.views[0].slides) == 4
    for x in (w, w2):
        x.close()
    app.processEvents()


def test_split_missing_channel_leaves_other_zone_working(player_mod, split_nas, b):
    d = json.loads(b.CHANNELS_PATH.read_text(encoding="utf-8"))
    d["split_screens"][0]["zones"][1]["channel"] = "nothing"
    b.save_json(b.CHANNELS_PATH, d)
    assert b.build()
    s = player_mod.Syncer(cfg_for(player_mod, split_nas), lambda: None, lambda: None)
    s.sync_once()
    zones = json.loads(s.manifest.read_text(encoding="utf-8"))["zones"]
    assert [len(z["slides"]) for z in zones] == [2, 0]


def test_split_does_not_switch_until_images_arrive(player_mod, split_nas):
    shutil.rmtree(split_nas / "channels" / "side" / "images")
    events = []
    s = player_mod.Syncer(cfg_for(player_mod, split_nas), lambda: events.append("u"), lambda: None)
    s.sync_once()
    assert events == [] and not s.manifest.exists()


@pytest.mark.parametrize("fit,expected", [("contain", (100, 200)), ("cover", (400, 200)), ("stretch", (400, 200))])
def test_fit_modes(player_mod, tmp_path, fit, expected):
    """縦長の画像（上半分が赤、下半分が青）を横長の画面に出す"""
    from PySide6.QtGui import QColor, QImage, QPainter
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    img = QImage(200, 400, QImage.Format_RGB32)
    img.fill(QColor("blue"))
    p = QPainter(img)
    p.fillRect(0, 0, 200, 100, QColor("red"))          # 上 1/4 だけ赤
    p.end()
    (player_mod.CACHE / "images").mkdir(parents=True)
    img.save(str(player_mod.CACHE / "images" / "x.png"))
    player_mod.save_json(player_mod.CACHE / "manifest.json", {
        "channel": "c", "signature": "1", "fit": fit, "slides": [{"file": "x.png", "duration": 5}]})
    w = player_mod.SignageWindow(dict(player_mod.DEFAULTS))
    w.resize(400, 200)
    w.next_slide()
    pix = w.views[0].label.pixmap()
    assert (pix.width(), pix.height()) == expected
    top = pix.toImage().pixelColor(expected[0] // 2, 5).name()
    assert top == ("#0000ff" if fit == "cover" else "#ff0000")   # カットでは上下が切れて赤が見えない
    w.close()
    app.processEvents()


def test_fit_change_redraws_current_page(player_mod, split_nas, b):
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    cfg = cfg_for(player_mod, split_nas)
    s = player_mod.Syncer(cfg, lambda: None, lambda: None)
    s.sync_once()
    w = player_mod.SignageWindow(cfg)
    w.resize(1000, 500)
    w.next_slide()
    assert w.views[1].label.pixmap().height() < 500
    d = json.loads(b.CHANNELS_PATH.read_text(encoding="utf-8"))
    d["split_screens"][0]["zones"][1]["fit"] = "stretch"
    b.save_json(b.CHANNELS_PATH, d)
    b.build()
    s.sync_once()
    w.mark_updated()
    assert (w.views[1].label.pixmap().width(), w.views[1].label.pixmap().height()) == (245, 500)
    assert w.views[1].index == 0
    w.close()
    app.processEvents()


def test_stamp_position_and_refresh(player_mod):
    from PySide6.QtWidgets import QApplication
    from conftest import make_png
    app = QApplication.instance() or QApplication([])
    make_png(player_mod.CACHE / "images" / "x.png")
    make_png(player_mod.CACHE / "images" / "y.png", gray=90)

    def put(**kw):
        player_mod.save_json(player_mod.CACHE / "manifest.json", {"channel": "c", "signature": "1", "slides": [
            {"file": "x.png", "duration": 5, "label": "a", **kw}, {"file": "y.png", "duration": 5, "label": "b"}]})
    put(stamp="取得 2026/12/22 10:43", stamp_pos="br")
    w = player_mod.SignageWindow(dict(player_mod.DEFAULTS))
    w.resize(960, 540)
    w.next_slide()
    st = w.views[0].stamp
    assert not st.isHidden() and st.x() + st.width() == 956 and st.y() + st.height() == 536
    assert st.height() < 40
    put(stamp="取得 2026/12/22 11:13", stamp_pos="tl")      # 絵は同じで、日時だけ進んだ
    w.mark_updated()
    assert st.text().endswith("11:13") and (st.x(), st.y()) == (4, 4)
    w.next_slide()                                            # 日時の無いスライドでは消える
    assert st.isHidden()
    w.close()
    app.processEvents()
