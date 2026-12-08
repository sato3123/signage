# -*- coding: utf-8 -*-
import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "admin"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def make_pdf(path: Path, pages: int, label="P"):
    import pymupdf
    doc = pymupdf.open()
    for i in range(pages):
        p = doc.new_page(width=842, height=595)
        p.insert_text((100, 300), f"{label} {i + 1}", fontsize=40)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)


def make_png(path: Path, w=400, h=300, gray=180):
    import pymupdf
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, w, h), 0)
    pix.clear_with(gray)
    path.parent.mkdir(parents=True, exist_ok=True)
    pix.save(path)


@pytest.fixture
def b(tmp_path, monkeypatch):
    """設定ファイルを一時フォルダに向けた builder モジュール"""
    import builder
    monkeypatch.setattr(builder, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(builder, "CHANNELS_PATH", tmp_path / "channels.json")
    nas = tmp_path / "nas"
    nas.mkdir()
    builder.save_json(builder.SETTINGS_PATH, {
        "nas_root": str(nas), "cache_dir": str(tmp_path / "cache"), "min_file_age_sec": 0,
        "pptx_converter": "auto"})
    builder.NAS = nas
    builder.TMP = tmp_path
    return builder


@pytest.fixture
def player_mod(tmp_path):
    """player.py を <tmp>/display/app/ に置いて読み込む（ROOT が tmp/display になる）"""
    app = tmp_path / "display" / "app"
    app.mkdir(parents=True)
    shutil.copy2(REPO / "admin" / "player" / "player.py", app / "player.py")
    (app / "version.txt").write_text("v1", encoding="utf-8")
    spec = importlib.util.spec_from_file_location("player_under_test", app / "player.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
