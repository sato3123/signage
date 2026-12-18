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
        seen.append(w.index)
        assert not w.label.pixmap().isNull()
    assert seen == [0, 1, 2, 0]
    assert w.timer.interval() == 7000
    w.next_slide(-1)
    assert w.index == 2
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
    assert w.slides[w.index]["label"] == "s1/a.pdf p2"
    before = w.label.pixmap().toImage()

    make_pdf(tmp_path / "s1" / "a.pdf", 2, "CHANGED")   # 中身を差し替え
    os.utime(tmp_path / "s1" / "a.pdf", (time.time() - 2, time.time() - 2))
    b.build()
    s.sync_once()
    w.mark_updated()
    assert w.slides[w.index]["label"] == "s1/a.pdf p2"   # 同じページのまま
    assert w.label.pixmap().toImage() != before          # 絵は新しい

    (tmp_path / "s1" / "a.pdf").unlink()                 # 表示中のファイルが削除された
    b.build()
    s.sync_once()
    w.mark_updated()
    assert w.slides[w.index]["label"] == "s1/b.pdf p1"   # すぐ次のページへ
    w.close()
    app.processEvents()
