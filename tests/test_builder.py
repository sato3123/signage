# -*- coding: utf-8 -*-
"""管理PC側：ソースの読み込み・変換・公開"""
import json
import os
import shutil
import time
from pathlib import Path

import pytest

from conftest import make_pdf, make_png


def manifest(b, ch):
    return json.loads((b.NAS / "channels" / ch / "manifest.json").read_text(encoding="utf-8"))


def set_channels(b, channels):
    b.save_json(b.CHANNELS_PATH, {"channels": channels})


def test_path_sort_key(b):
    names = ["a10.pdf", "a.pdf", "a2.pdf", "sub/1.pdf", "b.pdf", "sub.pdf", "10.pdf", "2/x.pdf"]
    got = sorted(names, key=lambda n: b.path_sort_key(Path(n)))
    assert got == ["2/x.pdf", "10.pdf", "a.pdf", "a2.pdf", "a10.pdf", "b.pdf", "sub/1.pdf", "sub.pdf"]


def test_natural_key_order(b):
    names = ["10_b.pdf", "2_a.pdf", "1_x.pdf", "B.pdf", "a.pdf"]
    assert sorted(names, key=b.natural_key) == ["1_x.pdf", "2_a.pdf", "10_b.pdf", "a.pdf", "B.pdf"]


def test_list_folder_files_recursive_and_exclusions(b, tmp_path):
    src = tmp_path / "src"
    make_pdf(src / "10_b.pdf", 1)
    make_pdf(src / "2_a.pdf", 1)
    make_pdf(src / "sub" / "1_c.pdf", 1)
    make_pdf(src / "sub" / "deep" / "x.pdf", 1)
    make_pdf(src / "_draft" / "hidden.pdf", 1)          # _ で始まるフォルダは除外
    make_pdf(src / ".hidden" / "y.pdf", 1)              # . で始まるフォルダは除外
    (src / "~$lock.pptx").write_text("x")               # Office の一時ファイル
    (src / "Thumbs.db").write_text("x")
    (src / "memo.txt").write_text("x")                  # 対象外の拡張子
    got = [p.relative_to(src).as_posix() for p in b.list_folder_files(src, 0)]
    assert got == ["2_a.pdf", "10_b.pdf", "sub/1_c.pdf", "sub/deep/x.pdf"]


def test_list_folder_files_skips_recently_modified(b, tmp_path):
    src = tmp_path / "src"
    make_pdf(src / "old.pdf", 1)
    make_pdf(src / "new.pdf", 1)
    old = time.time() - 3600
    os.utime(src / "old.pdf", (old, old))
    got = [p.name for p in b.list_folder_files(src, 60)]
    assert got == ["old.pdf"]


def test_build_multiple_folders_and_channels(b, tmp_path):
    s1, s2 = tmp_path / "s1", tmp_path / "s2"
    make_pdf(s1 / "10_b.pdf", 2)
    make_pdf(s1 / "2_a.pdf", 1)
    make_pdf(s1 / "sub" / "1_c.pdf", 1)
    make_png(s2 / "z.png")
    make_png(s2 / "photo.png")
    set_channels(b, [
        {"id": "lobby", "name": "ロビー", "width": 1920, "height": 1080, "interval_sec": 10,
         "sources": [{"type": "folder", "path": str(s1)},
                     {"type": "folder", "path": str(s2), "interval_sec": 5}]},
        {"id": "tate", "width": 1080, "height": 1920, "interval_sec": 8,
         "sources": [{"type": "folder", "path": str(s1)}]},
    ])
    assert b.build() is True

    m = manifest(b, "lobby")
    labels = [s["label"] for s in m["slides"]]
    assert labels == ["s1/2_a.pdf p1", "s1/10_b.pdf p1", "s1/10_b.pdf p2", "s1/sub/1_c.pdf p1",
                      "s2/photo.png p1", "s2/z.png p1"]
    assert [s["duration"] for s in m["slides"]] == [10, 10, 10, 10, 5, 5]
    for s in m["slides"]:
        assert (b.NAS / "channels" / "lobby" / "images" / s["file"]).exists()

    # 縦型チャンネルは縦長の画像になる
    import pymupdf
    t = manifest(b, "tate")
    assert len(t["slides"]) == 4
    pix = pymupdf.Pixmap(str(b.NAS / "channels" / "tate" / "images" / t["slides"][0]["file"]))
    assert pix.width == 1080 and pix.height < 1920

    # 変更がなければ再公開しない
    sig = m["signature"]
    assert b.build() is True
    assert manifest(b, "lobby")["signature"] == sig


def test_file_removal_is_reflected_and_old_images_cleaned(b, tmp_path):
    s1 = tmp_path / "s1"
    make_pdf(s1 / "a.pdf", 1, "A")
    make_pdf(s1 / "b.pdf", 1, "B")
    set_channels(b, [{"id": "c", "sources": [{"type": "folder", "path": str(s1)}]}])
    b.build()
    first = {s["file"] for s in manifest(b, "c")["slides"]}
    (s1 / "a.pdf").unlink()
    b.build()
    assert [s["label"] for s in manifest(b, "c")["slides"]] == ["s1/b.pdf p1"]
    # 前回分は1世代だけ残す（同期途中の表示PCのため）
    b.build()  # 変更なし → manifest_prev は1つ前のまま
    make_pdf(s1 / "c.pdf", 1, "C")
    b.build()
    imgs = {p.name for p in (b.NAS / "channels" / "c" / "images").iterdir()}
    assert not (first - {s["file"] for s in manifest(b, "c")["slides"]}) & imgs


def test_unreachable_folder_keeps_previous_publish(b, tmp_path):
    s1 = tmp_path / "s1"
    make_pdf(s1 / "a.pdf", 1)
    set_channels(b, [{"id": "c", "sources": [{"type": "folder", "path": str(s1)}]}])
    b.build()
    before = manifest(b, "c")
    shutil.rmtree(s1)
    assert b.build() is False
    assert manifest(b, "c") == before


def test_powerbi_failure_uses_last_good_image(b, tmp_path, monkeypatch):
    """Power BI の取得に失敗しても前回の画像で公開を続ける"""
    calls = {"n": 0}

    class FakeCtx:
        def new_page(self):
            calls["n"] += 1
            if calls["n"] > 1:
                raise RuntimeError("network down")
            return FakePage()

    class FakePage:
        url = "https://app.powerbi.com/reportEmbed"
        viewport_size = {"width": 1920, "height": 1080}
        frames = []

        def on(self, *_): pass
        def set_viewport_size(self, *_): pass
        def goto(self, *a, **k): pass
        def wait_for_load_state(self, *a, **k): pass
        def wait_for_timeout(self, *_): pass
        def screenshot(self, path): make_png(Path(path), 1920, 1080)
        def close(self): pass

    monkeypatch.setattr(b.PowerBICapture, "_context", lambda self, headless=True: FakeCtx())
    set_channels(b, [{"id": "pbi", "sources": [
        {"type": "powerbi", "name": "売上", "url": "https://example/report", "wait_sec": 0}]}])
    b.build()
    assert [s["label"] for s in manifest(b, "pbi")["slides"]] == ["PowerBI: 売上"]
    b.build()   # 2回目は失敗 → 前回の画像を使う
    assert [s["label"] for s in manifest(b, "pbi")["slides"]] == ["PowerBI: 売上"]


@pytest.mark.skipif(not __import__("builder").find_soffice(), reason="LibreOffice がない環境")
def test_pptx_conversion_with_libreoffice(b, tmp_path):
    from pptx import Presentation
    s = tmp_path / "s"
    s.mkdir()
    pr = Presentation()
    for i in range(3):
        sl = pr.slides.add_slide(pr.slide_layouts[5])
        sl.shapes.title.text = f"Slide {i + 1}"
    pr.save(s / "deck.pptx")
    settings = json.loads(b.SETTINGS_PATH.read_text(encoding="utf-8"))
    settings["pptx_converter"] = "libreoffice"
    b.save_json(b.SETTINGS_PATH, settings)
    set_channels(b, [{"id": "p", "sources": [{"type": "folder", "path": str(s)}]}])
    assert b.build() is True
    assert [x["label"] for x in manifest(b, "p")["slides"]] == ["s/deck.pptx p1", "s/deck.pptx p2", "s/deck.pptx p3"]


def test_publish_player_writes_version_last(b, tmp_path, monkeypatch):
    here = tmp_path / "adminhome"
    (here / "player" / "sub").mkdir(parents=True)
    (here / "player" / "player.py").write_text("print(1)")
    (here / "player" / "sub" / "data.txt").write_text("x")
    monkeypatch.setattr(b, "HERE", here)
    stale = b.NAS / "app" / "old.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("old")
    v = b.publish_player()
    app = b.NAS / "app"
    assert (app / "version.txt").read_text() == v
    assert (app / "player.py").exists() and (app / "sub" / "data.txt").exists()
    assert not stale.exists()
    time.sleep(1.1)
    assert b.publish_player() != v


def test_displays_roundtrip(b):
    b.save_displays({"SIGNAGE-01": "lobby", "SIGNAGE-02": "tate"})
    assert b.load_displays() == {"SIGNAGE-01": "lobby", "SIGNAGE-02": "tate"}


def test_build_lock_prevents_parallel_runs(b, tmp_path):
    lock = tmp_path / "x.lock"
    with b.BuildLock(lock):
        with pytest.raises(RuntimeError):
            with b.BuildLock(lock):
                pass
    assert not lock.exists()


# ---------------------------------------------------------------- 自動作成・変更検知
def test_auto_roots_make_one_channel_per_subfolder(b, tmp_path):
    root = tmp_path / "サイネージ"
    make_pdf(root / "受付" / "a.pdf", 1)
    make_pdf(root / "工場" / "sub" / "b.pdf", 2)
    make_pdf(root / "_下書き" / "x.pdf", 1)          # _ で始まるフォルダは対象外
    make_pdf(root / "直下のファイル.pdf", 1)          # 親フォルダ直下のファイルは対象外
    b.save_json(b.CHANNELS_PATH, {
        "channels": [{"id": "manual", "sources": []}],
        "auto_roots": [{"path": str(root), "width": 1080, "height": 1920, "interval_sec": 6}]})
    chans = b.all_channels()
    assert [c["id"] for c in chans] == ["manual", "受付", "工場"]
    assert chans[1]["width"] == 1080 and chans[1]["interval_sec"] == 6 and chans[1]["auto"]
    assert b.build() is True
    assert [s["label"] for s in manifest(b, "受付")["slides"]] == ["受付/a.pdf p1"]
    assert [s["label"] for s in manifest(b, "工場")["slides"]] == ["工場/sub/b.pdf p1", "工場/sub/b.pdf p2"]


def test_auto_root_unreachable_is_skipped(b, tmp_path):
    b.save_json(b.CHANNELS_PATH, {"auto_roots": [{"path": str(tmp_path / "nope")}]})
    assert b.all_channels() == []


def test_safe_channel_id(b):
    assert b.safe_channel_id('a<b>:c?') == "a_b__c_"
    assert b.safe_channel_id("食堂 ") == "食堂"


def test_watcher_rebuilds_only_changed_channel(b, tmp_path):
    root = tmp_path / "root"
    make_pdf(root / "A" / "a.pdf", 1, "A")
    make_pdf(root / "B" / "b.pdf", 1, "B")
    b.save_json(b.CHANNELS_PATH, {"auto_roots": [{"path": str(root)}]})
    w = b.Watcher()
    assert sorted(w.poll()) == ["A", "B"]            # 初回は全部
    assert w.poll() == []                            # 変更なし
    sig_b = manifest(b, "B")["signature"]

    make_pdf(root / "A" / "a2.pdf", 1, "A2")         # A にファイル追加
    assert w.poll() == ["A"]
    assert [s["label"] for s in manifest(b, "A")["slides"]] == ["A/a.pdf p1", "A/a2.pdf p1"]
    assert manifest(b, "B")["signature"] == sig_b

    make_pdf(root / "A" / "a.pdf", 2, "A-new")       # 上書き更新
    os.utime(root / "A" / "a.pdf", (time.time() - 2, time.time() - 2))
    assert w.poll() == ["A"]
    assert len(manifest(b, "A")["slides"]) == 3

    (root / "B" / "b.pdf").unlink()                  # 削除
    assert w.poll() == ["B"]
    assert manifest(b, "B")["slides"] == []

    make_pdf(root / "C" / "c.pdf", 1)                # フォルダ追加 → 新チャンネル
    assert w.poll() == ["C"]
    assert manifest(b, "C")["slides"][0]["label"] == "C/c.pdf p1"


def test_watcher_waits_until_file_is_settled(b, tmp_path):
    root = tmp_path / "root"
    make_pdf(root / "A" / "a.pdf", 1)
    old = time.time() - 600
    os.utime(root / "A" / "a.pdf", (old, old))
    b.save_json(b.CHANNELS_PATH, {"auto_roots": [{"path": str(root)}]})
    s = json.loads(b.SETTINGS_PATH.read_text(encoding="utf-8"))
    s["min_file_age_sec"] = 60
    b.save_json(b.SETTINGS_PATH, s)
    w = b.Watcher()
    assert w.poll() == ["A"]
    make_pdf(root / "A" / "new.pdf", 1)              # たった今コピー中のファイル
    assert w.poll() == []                            # まだ作り直さない
    os.utime(root / "A" / "new.pdf", (old, old))     # 時間が経って書き込みが終わった
    assert w.poll() == ["A"]                         # 落ち着いたら作り直す
    assert len(manifest(b, "A")["slides"]) == 2


def test_watcher_full_refresh_and_config_change(b, tmp_path):
    root = tmp_path / "root"
    make_pdf(root / "A" / "a.pdf", 1)
    b.save_json(b.CHANNELS_PATH, {"auto_roots": [{"path": str(root), "interval_sec": 10}]})
    w = b.Watcher()
    t = time.time()
    w.poll(now=t)
    assert w.poll(now=t + 60) == []
    assert w.poll(now=t + 31 * 60) == ["A"]          # 30分ごとの全体更新
    b.save_json(b.CHANNELS_PATH, {"auto_roots": [{"path": str(root), "interval_sec": 4}]})
    assert w.poll(now=t + 32 * 60) == ["A"]          # 設定の変更も反映
    assert manifest(b, "A")["slides"][0]["duration"] == 4


def test_watcher_heartbeat(b):
    b.save_json(b.CHANNELS_PATH, {"channels": []})
    assert b.watch_status()[0] is False
    b.Watcher().poll()
    assert b.watch_status()[0] is True


# ---------------------------------------------------------------- 画面分割
def test_split_screen_publish_and_watch(b, tmp_path):
    make_pdf(tmp_path / "root" / "A" / "a.pdf", 1)
    data = {"auto_roots": [{"path": str(tmp_path / "root")}], "split_screens": [
        {"id": "sp", "gap": 4, "zones": [{"x": 0, "y": 0, "w": 50, "h": 100, "channel": "A"},
                                         {"x": 50, "y": 0, "w": 80, "h": 100, "channel": "A"}]}]}
    b.save_json(b.CHANNELS_PATH, data)
    w = b.Watcher()
    assert sorted(w.poll()) == ["A", "sp"]
    m = manifest(b, "sp")
    assert m["type"] == "split" and m["gap"] == 4
    assert m["zones"][1]["w"] == 50                       # 画面からはみ出す分は切り詰める
    assert w.poll() == []
    data["split_screens"][0]["zones"].pop()
    b.save_json(b.CHANNELS_PATH, data)
    assert w.poll() == ["sp"]                             # 区画の変更だけなら、画像は作り直さない
    assert len(manifest(b, "sp")["zones"]) == 1


def test_split_screen_id_conflict_is_ignored(b):
    chans = b.all_channels({"channels": [{"id": "x", "sources": []}],
                            "split_screens": [{"id": "x", "zones": []}]})
    assert len(chans) == 1 and chans[0].get("type") != "split"


# ---------------------------------------------------------------- 縦横比の合わせ方
def test_fit_is_published_and_renders_larger(b, tmp_path):
    import pymupdf
    make_png(tmp_path / "s" / "tall.png", 300, 600)
    ch = {"id": "c", "width": 1000, "height": 500, "sources": [{"type": "folder", "path": str(tmp_path / "s")}]}

    def size():
        m = manifest(b, "c")
        pix = pymupdf.Pixmap(str(b.NAS / "channels" / "c" / "images" / m["slides"][0]["file"]))
        return m["fit"], pix.width, pix.height
    set_channels(b, [ch])
    b.build()
    assert size() == ("contain", 250, 500)
    set_channels(b, [{**ch, "fit": "cover"}])
    b.build()
    assert size() == ("cover", 750, 1500)          # 3倍までに抑える

    # 分割画面の区画でカットする場合も、使われるチャンネルを大きめに変換する
    b.save_json(b.CHANNELS_PATH, {"channels": [ch], "split_screens": [
        {"id": "sp", "zones": [{"x": 0, "y": 0, "w": 100, "h": 100, "channel": "c", "fit": "cover"}]}]})
    b.build()
    assert size() == ("contain", 750, 1500)
    assert manifest(b, "sp")["zones"][0]["fit"] == "cover"


def test_zero_wait_accepts_file_with_slightly_future_time(b, tmp_path):
    """待ち時間 0 秒なら、時計のずれで更新時刻が少し先でもすぐ取り込む"""
    make_pdf(tmp_path / "s" / "a.pdf", 1)
    t = time.time() + 5
    os.utime(tmp_path / "s" / "a.pdf", (t, t))
    assert len(b.list_folder_files(tmp_path / "s", 0)) == 1
    assert b.list_folder_files(tmp_path / "s", 30) == []
