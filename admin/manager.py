# -*- coding: utf-8 -*-
"""
サイネージ管理ツール（管理PC用）

GUI:   SignageAdmin.exe            （開発時: pythonw manager.py）
CLI:   SignageAdmin.exe --build [チャンネルID ...]   生成・公開（タスクスケジューラ用）
       SignageAdmin.exe --publish-player             表示PCへプレーヤーを配信
       SignageAdmin.exe --pbi-login                  Power BI にサインイン
       SignageAdmin.exe --watch                      常駐してソースの変更を監視・自動公開
"""
import argparse
import copy
import logging
import re
import time
import sys
from pathlib import Path

import builder
from builder import CHANNELS_PATH, HERE, SETTINGS_PATH, load_json, save_json


# ==========================================================================
# CLI
# ==========================================================================
def cli(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", nargs="*", metavar="CHANNEL_ID")
    ap.add_argument("--publish-player", action="store_true")
    ap.add_argument("--pbi-login", action="store_true")
    ap.add_argument("--watch", action="store_true")
    a = ap.parse_args(argv)
    if a.watch:
        builder.watch()
        return 0
    if a.pbi_login:
        builder.PowerBICapture.interactive_login(builder.load_settings())
        return 0
    if a.publish_player:
        builder.publish_player()
        return 0
    if a.build is not None:
        try:
            return 0 if builder.build(a.build or None) else 1
        except RuntimeError as e:
            builder.log.error(str(e))
            return 2
    return None


# ==========================================================================
# GUI
# ==========================================================================
def gui():
    from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
    from PySide6.QtWidgets import (
        QAbstractItemView, QApplication, QComboBox, QDialog, QDialogButtonBox,
        QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout, QHeaderView,
        QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
        QMainWindow, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox,
        QSplitter, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)

    def hbox(*widgets):
        lay = QHBoxLayout()
        for w in widgets:
            lay.addWidget(w) if isinstance(w, QWidget) else lay.addStretch()
        return lay

    class LogBridge(QObject):
        line = Signal(str)

    class QtLogHandler(logging.Handler):
        def __init__(self, bridge):
            super().__init__()
            self.bridge = bridge
            self.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))

        def emit(self, record):
            self.bridge.line.emit(self.format(record))

    class Worker(QThread):
        """生成・配信などをバックグラウンドで実行（exe 版でも動くよう同じプロセス内で動かす）"""

        def __init__(self, fn):
            super().__init__()
            self.fn = fn
            self.ok = False

        def run(self):
            try:
                self.ok = self.fn() is not False
            except Exception as e:
                builder.log.error("エラー: %s", e)

    # ---------------------------------------------------------- 自動作成フォルダの編集
    class AutoRootDialog(QDialog):
        def __init__(self, parent, root):
            super().__init__(parent)
            self.root = copy.deepcopy(root)
            self.setWindowTitle("自動作成フォルダの設定")
            self.resize(640, 0)
            form = QFormLayout(self)
            self.path = QLineEdit(root.get("path", ""))
            b = QPushButton("参照…")
            b.clicked.connect(self._browse)
            self.w = QSpinBox(minimum=320, maximum=7680)
            self.w.setValue(int(root.get("width", 1920)))
            self.h = QSpinBox(minimum=240, maximum=4320)
            self.h.setValue(int(root.get("height", 1080)))
            self.sec = QDoubleSpinBox(minimum=1, maximum=3600, decimals=1, suffix=" 秒")
            self.sec.setValue(float(root.get("interval_sec", 10)))
            self.prefix = QLineEdit(root.get("prefix", ""))
            self.prefix.setPlaceholderText("（任意）チャンネルIDの先頭に付ける文字。例: 本社_")
            form.addRow("親フォルダ", hbox(self.path, b))
            form.addRow("解像度", hbox(self.w, QLabel("×"), self.h, None))
            form.addRow("1枚の表示秒数", self.sec)
            form.addRow("ID の接頭辞", self.prefix)
            bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            bb.accepted.connect(self.accept)
            bb.rejected.connect(self.reject)
            form.addRow(bb)

        def _browse(self):
            d = QFileDialog.getExistingDirectory(self, "親フォルダを選択", self.path.text())
            if d:
                self.path.setText(str(Path(d)))

        def result_root(self):
            self.root.update(path=self.path.text().strip(), width=self.w.value(), height=self.h.value(),
                             interval_sec=self.sec.value(), prefix=self.prefix.text().strip())
            if not self.root["prefix"]:
                del self.root["prefix"]
            return self.root

    # ---------------------------------------------------------- ソース編集
    class SourceDialog(QDialog):
        def __init__(self, parent, src):
            super().__init__(parent)
            self.src = copy.deepcopy(src)
            is_folder = src["type"] == "folder"
            self.setWindowTitle("フォルダの設定" if is_folder else "Power BI レポートの設定")
            self.resize(640, 0)
            form = QFormLayout(self)
            self.sec = QDoubleSpinBox(minimum=0, maximum=3600, decimals=1, suffix=" 秒")
            self.sec.setSpecialValueText("チャンネルの既定値")
            self.sec.setValue(float(src.get("interval_sec") or 0))
            if is_folder:
                self.path = QLineEdit(src.get("path", ""))
                b = QPushButton("参照…")
                b.clicked.connect(self._browse)
                form.addRow("フォルダ", hbox(self.path, b))
            else:
                self.name = QLineEdit(src.get("name", ""))
                self.url = QLineEdit(src.get("url", ""))
                self.url.setPlaceholderText("https://app.powerbi.com/reportEmbed?reportId=...&autoAuth=true&pageName=...")
                self.wait = QSpinBox(minimum=0, maximum=600, suffix=" 秒")
                self.wait.setSpecialValueText("既定")
                self.wait.setValue(int(src.get("wait_sec") or 0))
                self.selector = QLineEdit(src.get("selector") or "")
                self.selector.setPlaceholderText("（任意）切り抜く要素の CSS セレクター")
                form.addRow("名前", self.name)
                form.addRow("URL", self.url)
                form.addRow("描画待ち", self.wait)
                form.addRow("切り抜き", self.selector)
            form.addRow("1枚の表示秒数", self.sec)
            bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            bb.accepted.connect(self.accept)
            bb.rejected.connect(self.reject)
            form.addRow(bb)

        def _browse(self):
            d = QFileDialog.getExistingDirectory(self, "ソースフォルダを選択", self.path.text())
            if d:
                self.path.setText(str(Path(d)))

        def result_source(self):
            s = self.src
            s["interval_sec"] = self.sec.value() or None
            if s["type"] == "folder":
                s["path"] = self.path.text().strip()
            else:
                s.update(name=self.name.text().strip(), url=self.url.text().strip(),
                         wait_sec=self.wait.value() or None,
                         selector=self.selector.text().strip() or None)
            return s

    # ---------------------------------------------------------- メイン
    class MainWindow(QMainWindow):
        def __init__(self):
            super().__init__()
            self.setWindowTitle("サイネージ管理")
            self.resize(1100, 760)
            self.data = load_json(CHANNELS_PATH, {"channels": []})
            self.cur = None
            self.worker = None
            self.bridge = LogBridge()
            self.bridge.line.connect(self.append_log)
            builder.setup_logging()
            builder.log.addHandler(QtLogHandler(self.bridge))

            tabs = QTabWidget()
            tabs.addTab(self._auto_tab(), "フォルダから自動作成")
            tabs.addTab(self._channels_tab(), "サイネージ（個別に作成）")
            tabs.addTab(self._displays_tab(), "表示PCの割り当て")
            tabs.addTab(self._settings_tab(), "設定")

            self.log = QPlainTextEdit(readOnly=True)
            self.log.setMaximumBlockCount(5000)
            self.btn_build_all = QPushButton("すべて生成・公開")
            self.btn_build_one = QPushButton("選択中のチャンネルだけ生成・公開")
            self.btn_player = QPushButton("表示PCへプレーヤーを配信")
            self.btn_login = QPushButton("Power BI サインイン")
            self.btn_build_all.clicked.connect(lambda: self.run_task("すべて生成・公開", lambda: builder.build(None)))
            self.btn_build_one.clicked.connect(self._build_selected)
            self.btn_player.clicked.connect(self._publish_player)
            self.btn_login.clicked.connect(lambda: self.run_task(
                "Power BI サインイン",
                lambda: builder.PowerBICapture.interactive_login(builder.load_settings())))
            self.task_buttons = [self.btn_build_all, self.btn_build_one, self.btn_player, self.btn_login]

            split = QSplitter(Qt.Vertical)
            split.addWidget(tabs)
            bottom = QWidget()
            bl = QVBoxLayout(bottom)
            bl.setContentsMargins(0, 0, 0, 0)
            self.watch_label = QLabel()
            bl.addLayout(hbox(*self.task_buttons, None, self.watch_label))
            bl.addWidget(self.log)
            split.addWidget(bottom)
            split.setSizes([520, 240])
            self.setCentralWidget(split)

            self._reload_channel_list()
            self._reload_auto_roots()
            self._update_watch_status()
            self.watch_timer = QTimer(self)
            self.watch_timer.timeout.connect(self._update_watch_status)
            self.watch_timer.start(10_000)

        def _update_watch_status(self):
            running, t = builder.watch_status()
            if running:
                self.watch_label.setText(f"● 自動更新：動作中（最終確認 {time.strftime('%H:%M:%S', time.localtime(t))}）")
                self.watch_label.setStyleSheet("color: green;")
            else:
                self.watch_label.setText("● 自動更新：停止中（install.bat でタスクを登録してください）")
                self.watch_label.setStyleSheet("color: #c00;")

        # ---------------- 自動作成
        def _auto_tab(self):
            w = QWidget()
            lay = QVBoxLayout(w)
            lay.addWidget(QLabel(
                "親フォルダを登録すると、その中のサブフォルダが1つずつ別のサイネージ（チャンネル）になります。\n"
                "例: \\\\NAS\\share\\サイネージ\\受付\\、\\工場\\、\\食堂\\ → 「受付」「工場」「食堂」の3チャンネル\n"
                "フォルダを追加・削除すると自動でチャンネルが増減し、ファイルを更新すると30秒ほどで表示PCの画面も更新されます。\n"
                "（_ や . で始まるサブフォルダは対象外です）"))
            self.root_list = QListWidget()
            self.root_list.itemDoubleClicked.connect(lambda *_: self._edit_root())
            lay.addWidget(QLabel("登録している親フォルダ"))
            lay.addWidget(self.root_list, 1)
            btns = []
            for text, fn in (("追加", self._add_root), ("編集", self._edit_root), ("削除", self._del_root),
                             ("チャンネル一覧を更新", self._refresh_auto_preview)):
                b = QPushButton(text)
                b.clicked.connect(fn)
                btns.append(b)
            lay.addLayout(hbox(*btns, None))
            lay.addWidget(QLabel("作成されるチャンネル（チャンネルID ← フォルダ）"))
            self.auto_preview = QListWidget()
            lay.addWidget(self.auto_preview, 2)
            return w

        def roots(self):
            return self.data.setdefault("auto_roots", [])

        def _reload_auto_roots(self, select=None):
            self.root_list.clear()
            for r in self.roots():
                self.root_list.addItem(f"📁 {r['path']}   {r.get('width', 1920)}×{r.get('height', 1080)}  "
                                       f"{float(r.get('interval_sec', 10)):g}秒"
                                       + (f"  接頭辞「{r['prefix']}」" if r.get("prefix") else ""))
            if select is not None:
                self.root_list.setCurrentRow(select)
            self._refresh_auto_preview()

        def _refresh_auto_preview(self):
            self.auto_preview.clear()
            if not self.roots():
                return
            chans = [c for c in builder.all_channels({"channels": self.channels(), "auto_roots": self.roots()})
                     if c.get("auto")]
            for c in chans:
                self.auto_preview.addItem(f"{c['id']}  ←  {c['sources'][0]['path']}")
            if not chans:
                self.auto_preview.addItem("（サブフォルダが見つかりません。フォルダにアクセスできるか確認してください）")

        def _add_root(self):
            d = QFileDialog.getExistingDirectory(self, "親フォルダを選択")
            if d:
                dlg = AutoRootDialog(self, {"path": str(Path(d)), "width": 1920, "height": 1080, "interval_sec": 10})
                if dlg.exec():
                    self.roots().append(dlg.result_root())
                    self.save()
                    self._reload_auto_roots(len(self.roots()) - 1)

        def _edit_root(self):
            r = self.root_list.currentRow()
            if r >= 0:
                dlg = AutoRootDialog(self, self.roots()[r])
                if dlg.exec():
                    self.roots()[r] = dlg.result_root()
                    self.save()
                    self._reload_auto_roots(r)

        def _del_root(self):
            r = self.root_list.currentRow()
            if r >= 0 and QMessageBox.question(self, "削除", "この親フォルダの登録を削除しますか？\n"
                                                "（フォルダやファイル自体は消えません）") == QMessageBox.Yes:
                del self.roots()[r]
                self.save()
                self._reload_auto_roots()

        # ---------------- チャンネル
        def _channels_tab(self):
            w = QWidget()
            lay = QHBoxLayout(w)
            left = QVBoxLayout()
            self.ch_list = QListWidget()
            self.ch_list.currentRowChanged.connect(self._on_channel_selected)
            b_add, b_dup, b_del = QPushButton("追加"), QPushButton("複製"), QPushButton("削除")
            b_add.clicked.connect(self._add_channel)
            b_dup.clicked.connect(self._dup_channel)
            b_del.clicked.connect(self._del_channel)
            left.addWidget(QLabel("チャンネル"))
            left.addWidget(self.ch_list)
            left.addLayout(hbox(b_add, b_dup, b_del))

            self.editor = QWidget()
            form = QFormLayout(self.editor)
            self.f_id = QLabel()
            self.f_name = QLineEdit()
            self.f_w = QSpinBox(minimum=320, maximum=7680)
            self.f_h = QSpinBox(minimum=240, maximum=4320)
            self.f_sec = QDoubleSpinBox(minimum=1, maximum=3600, decimals=1, suffix=" 秒")
            self.src_list = QListWidget()
            self.src_list.setSelectionMode(QAbstractItemView.SingleSelection)
            self.src_list.itemDoubleClicked.connect(lambda *_: self._edit_source())
            for wdg in (self.f_name,):
                wdg.editingFinished.connect(self._commit)
            for wdg in (self.f_w, self.f_h, self.f_sec):
                wdg.valueChanged.connect(self._commit)
            form.addRow("ID", self.f_id)
            form.addRow("表示名", self.f_name)
            form.addRow("解像度", hbox(self.f_w, QLabel("×"), self.f_h, None))
            form.addRow("1枚の表示秒数", self.f_sec)

            btns = []
            for text, fn in (("フォルダ追加", self._add_folder), ("Power BI 追加", self._add_pbi),
                             ("編集", self._edit_source), ("削除", self._del_source),
                             ("↑", lambda: self._move_source(-1)), ("↓", lambda: self._move_source(1))):
                b = QPushButton(text)
                b.clicked.connect(fn)
                btns.append(b)
            form.addRow(QLabel("表示する素材（上から順に表示。フォルダ内はサブフォルダも含めファイル名順→ページ順）"))
            form.addRow(self.src_list)
            form.addRow(hbox(*btns, None))

            lay.addLayout(left, 1)
            lay.addWidget(self.editor, 3)
            return w

        def channels(self):
            return self.data.setdefault("channels", [])

        def _reload_channel_list(self, select=0):
            self.ch_list.blockSignals(True)
            self.ch_list.clear()
            for ch in self.channels():
                self.ch_list.addItem(f"{ch.get('name') or ch['id']}  [{ch['id']}]")
            self.ch_list.blockSignals(False)
            if self.channels():
                self.ch_list.setCurrentRow(min(select, len(self.channels()) - 1))
            else:
                self.cur = None
                self.editor.setEnabled(False)

        def _on_channel_selected(self, row):
            self.cur = self.channels()[row] if 0 <= row < len(self.channels()) else None
            self.editor.setEnabled(self.cur is not None)
            if not self.cur:
                return
            for wdg in (self.f_w, self.f_h, self.f_sec):
                wdg.blockSignals(True)
            self.f_id.setText(self.cur["id"])
            self.f_name.setText(self.cur.get("name", ""))
            self.f_w.setValue(int(self.cur.get("width", 1920)))
            self.f_h.setValue(int(self.cur.get("height", 1080)))
            self.f_sec.setValue(float(self.cur.get("interval_sec", 10)))
            for wdg in (self.f_w, self.f_h, self.f_sec):
                wdg.blockSignals(False)
            self._reload_sources()

        def _commit(self):
            if not self.cur:
                return
            self.cur.update(name=self.f_name.text().strip(), width=self.f_w.value(),
                            height=self.f_h.value(), interval_sec=self.f_sec.value())
            row = self.ch_list.currentRow()
            self.ch_list.item(row).setText(f"{self.cur['name'] or self.cur['id']}  [{self.cur['id']}]")
            self.save()

        def _ask_id(self, title):
            while True:
                cid, ok = QInputDialog.getText(self, title, "チャンネルID（半角英数字・-・_）\n例: lobby, factory1")
                if not ok:
                    return None
                cid = cid.strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]+", cid):
                    QMessageBox.warning(self, title, "半角英数字・-・_ で入力してください")
                elif any(c["id"] == cid for c in self.channels()):
                    QMessageBox.warning(self, title, "同じIDが既にあります")
                else:
                    return cid

        def _add_channel(self):
            cid = self._ask_id("チャンネルの追加")
            if cid:
                self.channels().append({"id": cid, "name": cid, "width": 1920, "height": 1080,
                                        "interval_sec": 10, "sources": []})
                self.save()
                self._reload_channel_list(len(self.channels()) - 1)

        def _dup_channel(self):
            if not self.cur:
                return
            cid = self._ask_id("チャンネルの複製")
            if cid:
                ch = copy.deepcopy(self.cur)
                ch.update(id=cid, name=f"{ch.get('name', '')}（コピー）")
                self.channels().append(ch)
                self.save()
                self._reload_channel_list(len(self.channels()) - 1)

        def _del_channel(self):
            if self.cur and QMessageBox.question(
                    self, "削除", f"チャンネル「{self.cur['id']}」を削除しますか？") == QMessageBox.Yes:
                self.channels().remove(self.cur)
                self.save()
                self._reload_channel_list()

        # ---------------- ソース
        def _reload_sources(self, select=None):
            self.src_list.clear()
            for s in self.cur.get("sources", []):
                sec = f"（{s['interval_sec']:g}秒）" if s.get("interval_sec") else ""
                if s["type"] == "folder":
                    text = f"📁 {s['path']} {sec}"
                else:
                    text = f"📊 Power BI: {s.get('name') or s['url']} {sec}"
                self.src_list.addItem(QListWidgetItem(text))
            if select is not None:
                self.src_list.setCurrentRow(select)

        def _sources(self):
            return self.cur.setdefault("sources", [])

        def _add_source(self, src):
            dlg = SourceDialog(self, src)
            if dlg.exec():
                s = dlg.result_source()
                if (s["type"] == "folder" and s["path"]) or (s["type"] == "powerbi" and s["url"]):
                    self._sources().append(s)
                    self.save()
                    self._reload_sources(len(self._sources()) - 1)

        def _add_folder(self):
            if not self.cur:
                return
            d = QFileDialog.getExistingDirectory(self, "ソースフォルダを選択")
            if d:
                self._sources().append({"type": "folder", "path": str(Path(d))})
                self.save()
                self._reload_sources(len(self._sources()) - 1)

        def _add_pbi(self):
            if self.cur:
                self._add_source({"type": "powerbi", "name": "", "url": ""})

        def _edit_source(self):
            r = self.src_list.currentRow()
            if self.cur and r >= 0:
                dlg = SourceDialog(self, self._sources()[r])
                if dlg.exec():
                    self._sources()[r] = dlg.result_source()
                    self.save()
                    self._reload_sources(r)

        def _del_source(self):
            r = self.src_list.currentRow()
            if self.cur and r >= 0:
                del self._sources()[r]
                self.save()
                self._reload_sources(min(r, len(self._sources()) - 1))

        def _move_source(self, d):
            r = self.src_list.currentRow()
            s = self._sources() if self.cur else []
            if 0 <= r < len(s) and 0 <= r + d < len(s):
                s[r], s[r + d] = s[r + d], s[r]
                self.save()
                self._reload_sources(r + d)

        # ---------------- 表示PC
        def _displays_tab(self):
            w = QWidget()
            lay = QVBoxLayout(w)
            lay.addWidget(QLabel("表示PCのコンピューター名と、表示するチャンネルの対応（NAS の displays.json に保存）。\n"
                                 "ここに無いPCは、表示PC側の display.json の channel を表示します。"))
            self.tbl = QTableWidget(0, 2)
            self.tbl.setHorizontalHeaderLabels(["コンピューター名", "チャンネル"])
            self.tbl.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
            lay.addWidget(self.tbl)
            b_load, b_add, b_del, b_save = (QPushButton(t) for t in ("NASから読み込み", "行を追加", "行を削除", "NASへ保存"))
            b_load.clicked.connect(lambda: self._load_displays())
            b_add.clicked.connect(lambda: self._add_display_row("", ""))
            b_del.clicked.connect(lambda: self.tbl.removeRow(self.tbl.currentRow()))
            b_save.clicked.connect(self._save_displays)
            lay.addLayout(hbox(b_load, b_add, b_del, None, b_save))
            return w

        def _add_display_row(self, host, ch):
            r = self.tbl.rowCount()
            self.tbl.insertRow(r)
            self.tbl.setItem(r, 0, QTableWidgetItem(host))
            cb = QComboBox()
            cb.setEditable(True)
            try:
                ids = [c["id"] for c in builder.all_channels(self.data)]
            except Exception:
                ids = [c["id"] for c in self.channels()]
            cb.addItems(ids + ([ch] if ch and ch not in ids else []))
            cb.setCurrentText(ch)
            self.tbl.setCellWidget(r, 1, cb)

        def _load_displays(self, silent=False):
            try:
                m = builder.load_displays()
            except Exception as e:
                if not silent:
                    QMessageBox.warning(self, "表示PC", f"読み込めません: {e}")
                return
            self.tbl.setRowCount(0)
            for host, ch in sorted(m.items()):
                self._add_display_row(host, ch)

        def _save_displays(self):
            m = {}
            for r in range(self.tbl.rowCount()):
                host = (self.tbl.item(r, 0).text() if self.tbl.item(r, 0) else "").strip()
                if host:
                    m[host] = self.tbl.cellWidget(r, 1).currentText().strip()
            try:
                builder.save_displays(m)
                self.append_log(f"表示PCの割り当てを保存しました（{len(m)} 台）")
            except Exception as e:
                QMessageBox.warning(self, "表示PC", f"保存できません: {e}")

        # ---------------- 設定
        def _settings_tab(self):
            w = QWidget()
            form = QFormLayout(w)
            s = builder.load_settings()
            self.s_nas = QLineEdit(s["nas_root"])
            self.s_cache = QLineEdit(s["cache_dir"])
            self.s_conv = QComboBox()
            self.s_conv.addItems(["auto", "powerpoint", "libreoffice"])
            self.s_conv.setCurrentText(s["pptx_converter"])
            self.s_browser = QComboBox()
            self.s_browser.addItems(["msedge", "chrome"])
            self.s_browser.setCurrentText(s["browser_channel"])
            self.s_wait = QSpinBox(minimum=1, maximum=600, suffix=" 秒")
            self.s_wait.setValue(int(s["pbi_wait_sec"]))
            self.s_age = QSpinBox(minimum=0, maximum=3600, suffix=" 秒")
            self.s_age.setValue(int(s["min_file_age_sec"]))
            self.s_watch = QSpinBox(minimum=5, maximum=3600, suffix=" 秒")
            self.s_watch.setValue(int(s["watch_interval_sec"]))
            self.s_full = QSpinBox(minimum=1, maximum=1440, suffix=" 分")
            self.s_full.setValue(int(s["full_refresh_min"]))
            form.addRow("NAS 公開先", self.s_nas)
            form.addRow("変換キャッシュ", self.s_cache)
            form.addRow("PPTX 変換方法", self.s_conv)
            form.addRow("Power BI 用ブラウザ", self.s_browser)
            form.addRow("Power BI 描画待ち", self.s_wait)
            form.addRow("更新直後のファイルを待つ", self.s_age)
            form.addRow("ソースの変更を確認する間隔", self.s_watch)
            form.addRow("全体（Power BI 含む）を作り直す間隔", self.s_full)
            b = QPushButton("設定を保存")
            b.clicked.connect(self._save_settings)
            form.addRow(hbox(b, None))
            return w

        def _save_settings(self):
            s = load_json(SETTINGS_PATH, {})
            s.update(nas_root=self.s_nas.text().strip(), cache_dir=self.s_cache.text().strip(),
                     pptx_converter=self.s_conv.currentText(), browser_channel=self.s_browser.currentText(),
                     pbi_wait_sec=self.s_wait.value(), min_file_age_sec=self.s_age.value(),
                     watch_interval_sec=self.s_watch.value(), full_refresh_min=self.s_full.value())
            save_json(SETTINGS_PATH, s)
            self.append_log("設定を保存しました")

        # ---------------- 実行
        def save(self):
            save_json(CHANNELS_PATH, self.data)

        def _build_selected(self):
            if self.cur:
                cid = self.cur["id"]
                self.run_task(f"{cid} を生成・公開", lambda: builder.build([cid]))

        def _publish_player(self):
            if QMessageBox.question(self, "プレーヤー配信",
                                    "admin\\player の内容を NAS に配信します。\n"
                                    "表示PCは次の同期で自動更新・再起動します。よろしいですか？") == QMessageBox.Yes:
                self.run_task("プレーヤー配信", builder.publish_player)

        def append_log(self, text):
            self.log.appendPlainText(text.rstrip())

        def run_task(self, title, fn):
            if self.worker:
                return
            self.save()
            for b in self.task_buttons:
                b.setEnabled(False)
            self.append_log(f"--- 開始: {title}")
            self.worker = Worker(fn)
            self.worker.finished.connect(self._task_done)
            self.worker.start()

        def _task_done(self):
            ok = self.worker.ok
            self.append_log(f"--- 終了（{'成功' if ok else 'エラーあり。ログを確認してください'}）")
            self.worker = None
            for b in self.task_buttons:
                b.setEnabled(True)

        def closeEvent(self, e):
            if self.worker:
                QMessageBox.information(self, "実行中", "処理が終わるまでお待ちください。")
                e.ignore()
                return
            self.save()
            super().closeEvent(e)

    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    win._load_displays(silent=True)
    return app.exec()


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    rc = cli(sys.argv[1:])
    sys.exit(rc if rc is not None else gui())
