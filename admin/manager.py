# -*- coding: utf-8 -*-
"""
サイネージ管理ツール（管理PC用）

GUI:   SignageAdmin.exe            （開発時: pythonw manager.py）
CLI:   SignageAdmin.exe --build [チャンネルID ...]   生成・公開（タスクスケジューラ用）
       SignageAdmin.exe --publish-player             表示PCへプレーヤーを配信
       SignageAdmin.exe --pbi-login                  Power BI にサインイン
       SignageAdmin.exe --watch                      常駐してソースの変更を監視・自動公開
       SignageAdmin.exe --forguncy-run [ジョブ名 ...]  Forguncy 取得ジョブを今すぐ実行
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
    ap.add_argument("--forguncy-run", nargs="*", metavar="JOB_NAME",
                    help="Forguncy 取得ジョブを今すぐ実行（名前を省略すると全ジョブ）")
    a = ap.parse_args(argv)
    if a.watch:
        builder.watch()
        return 0
    if a.forguncy_run is not None:
        import forguncy
        builder.setup_logging()
        names = a.forguncy_run or [forguncy.job_key(j) for j in forguncy.load_jobs()]
        done = forguncy.run_due_jobs(force_names=names)
        if done:
            builder.build(None)
        return 0 if len(done) == len(names) else 1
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
        QSplitter, QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
        QCheckBox, QRadioButton, QTimeEdit, QGroupBox, QButtonGroup)
    from PySide6.QtCore import QRectF, QTime
    from PySide6.QtGui import QColor, QPainter
    import forguncy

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

    def fit_combo(value="contain"):
        cb = QComboBox()
        for k, text in builder.FITS.items():
            cb.addItem(text, k)
        cb.setCurrentIndex(max(0, cb.findData(value)))
        return cb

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
            self.fit = fit_combo(root.get("fit"))
            form.addRow("縦横比が合わないとき", self.fit)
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
                             interval_sec=self.sec.value(), prefix=self.prefix.text().strip(),
                             fit=self.fit.currentData())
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
                self.selector.setPlaceholderText("（任意）別の範囲を撮りたいときの CSS セレクター")
                self.crop = QCheckBox("レポート部分だけを撮る（メニューやサイドバーなどを除く）")
                self.crop.setChecked(src.get("crop", True))
                self.stamp = QComboBox()
                for k, text in builder.STAMPS.items():
                    self.stamp.addItem(text, k)
                self.stamp.setCurrentIndex(max(0, self.stamp.findData(src.get("stamp", "br"))))
                form.addRow("名前", self.name)
                form.addRow("URL", self.url)
                self._add_sheet_rows(form, src)
                form.addRow("描画待ち", self.wait)
                form.addRow("撮る範囲", self.crop)
                form.addRow("", self.selector)
                form.addRow("取得日時の表示", self.stamp)
            form.addRow("1枚の表示秒数", self.sec)
            self.bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            self.bb.accepted.connect(self._ok)
            self.bb.rejected.connect(self.reject)
            form.addRow(self.bb)

        # ---- Power BI のシート選択
        def _add_sheet_rows(self, form, src):
            self.worker = None
            self.sheet_mode = QComboBox()
            for k, text in (("url", "URL で開くシートだけ"), ("all", "すべてのシート（増減も自動で反映）"),
                            ("selected", "選んだシートだけ")):
                self.sheet_mode.addItem(text, k)
            self.sheet_mode.setCurrentIndex(max(0, self.sheet_mode.findData(src.get("pages_mode", "url"))))
            self.sheets = QListWidget()
            self.sheets.setDragDropMode(QAbstractItemView.InternalMove)
            self.sheets.setMinimumHeight(140)
            for pg in src.get("pages", []):
                self._add_sheet(pg["name"], pg.get("title") or pg["name"], True)
            self.b_fetch, self.b_manual = QPushButton("シート一覧を取得"), QPushButton("手動で追加")
            self.b_fetch.clicked.connect(self._fetch_sheets)
            self.b_manual.clicked.connect(self._manual_sheet)
            self.sheet_msg = QLabel("チェックしたシートを上から順に表示します。ドラッグで並べ替えられます。")
            self.sheet_msg.setWordWrap(True)
            form.addRow("出力するシート", self.sheet_mode)
            form.addRow("", self.sheets)
            form.addRow("", self.sheet_msg)
            form.addRow("", hbox(self.b_fetch, self.b_manual, None))
            self.sheet_mode.currentIndexChanged.connect(self._sheet_mode_changed)
            self._sheet_mode_changed()

        def _sheet_mode_changed(self, *_):
            on = self.sheet_mode.currentData() == "selected"
            for w in (self.sheets, self.b_fetch, self.b_manual):
                w.setEnabled(on)

        def _add_sheet(self, name, title, checked):
            item = QListWidgetItem(title)
            item.setData(Qt.UserRole, name)
            item.setToolTip(name)
            item.setFlags((item.flags() | Qt.ItemIsUserCheckable) & ~Qt.ItemIsDropEnabled)
            item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
            self.sheets.addItem(item)

        def _checked_sheets(self):
            items = [self.sheets.item(i) for i in range(self.sheets.count())]
            return [{"name": it.data(Qt.UserRole), "title": it.text()} for it in items
                    if it.checkState() == Qt.Checked]

        def _fetch_sheets(self):
            url = self.url.text().strip()
            if not url:
                self.sheet_msg.setText("先に URL を入力してください。")
                return
            result = []

            def task():
                try:
                    result.extend(builder.list_report_pages(url))
                except Exception as e:
                    result.append(str(e))

            def done():
                self.worker = None
                self.bb.setEnabled(True)
                self._sheet_mode_changed()
                if not result or isinstance(result[0], str):
                    self.sheet_msg.setText(f"取得できませんでした: {result[0] if result else ''}\n"
                                           "「手動で追加」でも指定できます。")
                    return
                chosen = [pg["name"] for pg in self._checked_sheets()]      # 選択と並び順は引き継ぐ
                result.sort(key=lambda pg: chosen.index(pg["name"]) if pg["name"] in chosen else len(chosen))
                self.sheets.clear()
                for pg in result:
                    self._add_sheet(pg["name"], pg["title"] + ("（非表示）" if pg["hidden"] else ""),
                                    pg["name"] in chosen if chosen else not pg["hidden"])
                self.sheet_msg.setText(f"{len(result)} シートを取得しました。表示するものにチェックを付けてください。")
            self.sheet_msg.setText("取得しています…（1分ほどかかることがあります）")
            self.bb.setEnabled(False)
            self.b_fetch.setEnabled(False)
            self.worker = Worker(task)
            self.worker.finished.connect(done)
            self.worker.start()

        def _manual_sheet(self):
            text, ok = QInputDialog.getText(
                self, "シートを手動で追加", "Power BI でそのシートを開いたときのアドレス、またはその末尾の名前")
            name = builder.urllib.parse.unquote(text.strip().split("?")[0].rstrip("/").split("/")[-1])
            if ok and name:
                title, ok = QInputDialog.getText(self, "シートを手動で追加", "一覧に出す名前", text=name)
                if ok:
                    self._add_sheet(name, title.strip() or name, True)

        def reject(self):
            if not getattr(self, "worker", None):       # 取得中は閉じない
                super().reject()

        def _ok(self):
            if (self.src["type"] == "powerbi" and self.sheet_mode.currentData() == "selected"
                    and not self._checked_sheets()):
                self.sheet_msg.setText("表示するシートを1つ以上選んでください。")
                return
            self.accept()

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
                         selector=self.selector.text().strip() or None,
                         crop=self.crop.isChecked(), stamp=self.stamp.currentData(),
                         pages_mode=self.sheet_mode.currentData(), pages=self._checked_sheets())
            return s

    # ---------------------------------------------------------- Forguncy 接続
    class ConnectionDialog(QDialog):
        def __init__(self, parent, name, conf):
            super().__init__(parent)
            self.setWindowTitle("Forguncy 接続の設定")
            self.resize(620, 0)
            self.conf = copy.deepcopy(conf)
            form = QFormLayout(self)
            self.name = QLineEdit(name)
            self.us = QLineEdit(conf.get("user_service_url", ""))
            self.us.setPlaceholderText("http://Forguncyサーバー名:22345/UserService")
            self.grant = QComboBox()
            self.grant.addItems(["password", "client_credentials"])
            self.grant.setCurrentText(conf.get("grant_type", "password"))
            self.cid = QLineEdit(conf.get("client_id", ""))
            self.secret = QLineEdit(echoMode=QLineEdit.Password)
            self.secret.setPlaceholderText("（変更しない場合は空欄）" if conf.get("client_secret") else "")
            self.scope = QLineEdit(conf.get("scope", ""))
            self.scope.setPlaceholderText("アプリ名（大文字・小文字を区別）。複数はカンマ区切り")
            self.user = QLineEdit(conf.get("username", ""))
            self.pw = QLineEdit(echoMode=QLineEdit.Password)
            self.pw.setPlaceholderText("（変更しない場合は空欄）" if conf.get("password") else "")
            self.tls = QCheckBox("証明書のエラーを無視する（自己署名証明書の社内サーバー用）")
            self.tls.setChecked(bool(conf.get("ignore_tls_errors")))
            form.addRow("接続名", self.name)
            form.addRow("ユーザー管理の URL", self.us)
            form.addRow("グラント種別", self.grant)
            form.addRow("OAuth クライアント ID", self.cid)
            form.addRow("クライアントシークレット", self.secret)
            form.addRow("スコープ", self.scope)
            form.addRow("ユーザー名", self.user)
            form.addRow("パスワード", self.pw)
            form.addRow(self.tls)
            form.addRow(QLabel("※ パスワードとシークレットは、このPCのこのユーザーでしか読めない形で暗号化して保存します。"))
            self.grant.currentTextChanged.connect(self._grant_changed)
            self._grant_changed(self.grant.currentText())
            bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            bb.accepted.connect(self.accept)
            bb.rejected.connect(self.reject)
            form.addRow(bb)

        def _grant_changed(self, g):
            for w in (self.user, self.pw):
                w.setEnabled(g == "password")

        def get_result(self):
            c = self.conf
            c.update(user_service_url=self.us.text().strip(), grant_type=self.grant.currentText(),
                     client_id=self.cid.text().strip(), scope=self.scope.text().strip(),
                     username=self.user.text().strip(), ignore_tls_errors=self.tls.isChecked())
            if self.secret.text():
                c["client_secret"] = forguncy.protect(self.secret.text())
            if self.pw.text():
                c["password"] = forguncy.protect(self.pw.text())
            return self.name.text().strip(), c

    # ---------------------------------------------------------- Forguncy 取得ジョブ
    class JobDialog(QDialog):
        def __init__(self, parent, job, connections):
            super().__init__(parent)
            self.setWindowTitle("Forguncy 取得ジョブの設定")
            self.resize(700, 0)
            self.job = copy.deepcopy(job)
            sch = job.get("schedule", {})
            lay = QVBoxLayout(self)
            form = QFormLayout()
            lay.addLayout(form)
            self.name = QLineEdit(job.get("name", ""))
            self.enabled = QCheckBox("有効")
            self.enabled.setChecked(job.get("enabled", True) is not False)
            self.conn = QComboBox()
            self.conn.addItems(connections)
            self.conn.setCurrentText(job.get("connection", ""))
            self.app = QLineEdit(job.get("app_url", ""))
            self.app.setPlaceholderText("http://Forguncyサーバー名/アプリ名")
            self.cmd = QLineEdit(job.get("command", ""))
            self.method = QComboBox()
            self.method.addItems(["POST", "GET"])
            self.method.setCurrentText(job.get("method", "POST"))
            self.style = QComboBox()
            self.style.addItems(["json", "form", "query"])
            self.style.setCurrentText(job.get("param_style", "json"))
            self.params = QPlainTextEdit("\n".join(f"{k}={v}" for k, v in (job.get("params") or {}).items()))
            self.params.setPlaceholderText("1行に1つ「名前=値」で入力（例: 部署=製造1課）")
            self.params.setFixedHeight(70)
            form.addRow("ジョブ名", hbox(self.name, self.enabled))
            form.addRow("Forguncy 接続", self.conn)
            form.addRow("アプリの URL", self.app)
            form.addRow("サーバーサイドコマンド名", self.cmd)
            form.addRow("HTTP メソッド", hbox(self.method, QLabel("パラメーターの送り方"), self.style, None))
            form.addRow("パラメーター", self.params)

            g = QGroupBox("受け取り方")
            gl = QFormLayout(g)
            self.mode_a = QRadioButton("A. コマンドが返すファイル（PDF・画像・ZIP）を受け取り、保存先フォルダに置く")
            self.mode_b = QRadioButton("B. コマンド自身が NAS に保存する（実行するだけ）")
            (self.mode_b if job.get("mode") == "server" else self.mode_a).setChecked(True)
            bg = QButtonGroup(self)
            bg.addButton(self.mode_a)
            bg.addButton(self.mode_b)
            self.folder = QLineEdit(job.get("save_folder", ""))
            self.folder.setPlaceholderText("サイネージのソースフォルダ（例: 自動作成の親フォルダの中のサブフォルダ）")
            bf = QPushButton("参照…")
            bf.clicked.connect(self._browse)
            self.fname = QLineEdit(job.get("file_name", ""))
            self.fname.setPlaceholderText("保存するファイル名（拡張子は自動）。表示順に関わるので番号を付けると便利")
            gl.addRow(self.mode_a)
            gl.addRow("保存先フォルダ", hbox(self.folder, bf))
            gl.addRow("ファイル名", self.fname)
            gl.addRow(self.mode_b)
            lay.addWidget(g)
            self.mode_a.toggled.connect(self._mode_changed)
            self._mode_changed()

            g2 = QGroupBox("実行のタイミング（管理PCの時刻）")
            f2 = QFormLayout(g2)
            self.interval = QSpinBox(minimum=0, maximum=1440, suffix=" 分ごと")
            self.interval.setSpecialValueText("間隔では実行しない")
            self.interval.setValue(int(float(sch.get("interval_min") or 0)))
            self.window = QCheckBox("次の時間帯だけ")
            self.window.setChecked(bool(sch.get("start") and sch.get("end")))
            self.start = QTimeEdit(QTime.fromString(sch.get("start", "08:00"), "HH:mm"), displayFormat="HH:mm")
            self.end = QTimeEdit(QTime.fromString(sch.get("end", "18:00"), "HH:mm"), displayFormat="HH:mm")
            self.times = QLineEdit(", ".join(forguncy.parse_times(sch.get("times", []))))
            self.times.setPlaceholderText("例: 07:30, 12:00, 16:45（空欄なら使わない）")
            self.days = []
            for i, n in enumerate(forguncy.WEEKDAY_NAMES):
                cb = QCheckBox(n)
                cb.setChecked(i in sch.get("weekdays", range(7)))
                self.days.append(cb)
            f2.addRow("間隔", hbox(self.interval, self.window, self.start, QLabel("〜"), self.end, None))
            f2.addRow("決まった時刻", self.times)
            f2.addRow("曜日", hbox(*self.days, None))
            lay.addWidget(g2)

            bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
            bb.accepted.connect(self._ok)
            bb.rejected.connect(self.reject)
            lay.addWidget(bb)

        def _browse(self):
            d = QFileDialog.getExistingDirectory(self, "保存先フォルダを選択", self.folder.text())
            if d:
                self.folder.setText(str(Path(d)))

        def _mode_changed(self):
            for w in (self.folder, self.fname):
                w.setEnabled(self.mode_a.isChecked())

        def _ok(self):
            missing = [n for n, w in (("ジョブ名", self.name), ("アプリの URL", self.app),
                                      ("コマンド名", self.cmd)) if not w.text().strip()]
            if self.mode_a.isChecked() and not self.folder.text().strip():
                missing.append("保存先フォルダ")
            if not self.conn.currentText():
                missing.append("Forguncy 接続（先に接続を登録してください）")
            if missing:
                QMessageBox.warning(self, "入力不足", "次を入力してください：\n" + "\n".join(missing))
                return
            self.accept()

        def get_result(self):
            params = {}
            for line in self.params.toPlainText().splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    params[k.strip()] = v.strip()
            sch = {"interval_min": self.interval.value(),
                   "times": forguncy.parse_times(self.times.text()),
                   "weekdays": [i for i, cb in enumerate(self.days) if cb.isChecked()]}
            if self.window.isChecked():
                sch.update(start=self.start.time().toString("HH:mm"), end=self.end.time().toString("HH:mm"))
            j = self.job
            j.update(name=self.name.text().strip(), enabled=self.enabled.isChecked(),
                     connection=self.conn.currentText(), app_url=self.app.text().strip(),
                     command=self.cmd.text().strip(), method=self.method.currentText(),
                     param_style=self.style.currentText(), params=params,
                     mode="download" if self.mode_a.isChecked() else "server",
                     save_folder=self.folder.text().strip(), file_name=self.fname.text().strip(),
                     schedule=sch)
            return j

    # ---------------------------------------------------------- 画面分割
    SPLIT_TEMPLATES = {     # (左, 上, 幅, 高さ) を画面に対する % で
        "左右に2分割": [(0, 0, 50, 100), (50, 0, 50, 100)],
        "上下に2分割": [(0, 0, 100, 50), (0, 50, 100, 50)],
        "左を大きく＋右": [(0, 0, 70, 100), (70, 0, 30, 100)],
        "左を大きく＋右に2段": [(0, 0, 66.7, 100), (66.7, 0, 33.3, 50), (66.7, 50, 33.3, 50)],
        "上を大きく＋下に帯": [(0, 0, 100, 80), (0, 80, 100, 20)],
        "左右に3分割": [(0, 0, 33.3, 100), (33.3, 0, 33.4, 100), (66.7, 0, 33.3, 100)],
        "上下に3分割": [(0, 0, 100, 33.3), (0, 33.3, 100, 33.4), (0, 66.7, 100, 33.3)],
        "4分割": [(0, 0, 50, 50), (50, 0, 50, 50), (0, 50, 50, 50), (50, 50, 50, 50)],
    }

    def zones_overlap(zones):
        for i, a in enumerate(zones):
            for c in zones[i + 1:]:
                if (min(a["x"] + a["w"], c["x"] + c["w"]) - max(a["x"], c["x"]) > 0.05
                        and min(a["y"] + a["h"], c["y"] + c["h"]) - max(a["y"], c["y"]) > 0.05):
                    return True
        return False

    class SplitPreview(QWidget):
        COLORS = ("#3b6ea5", "#4f8a5b", "#a5673b", "#7a5195", "#2f8f8f", "#a03d55")

        def __init__(self):
            super().__init__()
            self.screen = None
            self.setMinimumSize(200, 150)

        def show_screen(self, screen):
            self.screen = screen
            self.update()

        def paintEvent(self, _):
            if not self.screen:
                return
            p = QPainter(self)
            ratio = 9 / 16 if self.screen.get("portrait") else 16 / 9
            w = min(self.width() - 4, (self.height() - 4) * ratio)
            h = w / ratio
            ox, oy = (self.width() - w) / 2, (self.height() - h) / 2
            p.fillRect(QRectF(ox, oy, w, h), QColor("#111"))
            for i, z in enumerate(builder.clean_zones(self.screen.get("zones", []))):
                r = QRectF(ox + w * z["x"] / 100, oy + h * z["y"] / 100, w * z["w"] / 100, h * z["h"] / 100)
                r.adjust(1.5, 1.5, -1.5, -1.5)
                p.fillRect(r, QColor(self.COLORS[i % len(self.COLORS)]))
                p.setPen(QColor("white"))
                p.drawText(r, Qt.AlignCenter | Qt.TextWordWrap, f"{i + 1}\n{z['channel'] or '（未設定）'}")

    # ---------------------------------------------------------- メイン
    class MainWindow(QMainWindow):
        def __init__(self):
            super().__init__()
            self.setWindowTitle("サイネージ管理")
            self.resize(1100, 760)
            self.data = load_json(CHANNELS_PATH, {"channels": []})
            self.cur = None
            self.worker = None
            self._ids_cache = ("", 0.0, [])
            self.bridge = LogBridge()
            self.bridge.line.connect(self.append_log)
            builder.setup_logging()
            builder.log.addHandler(QtLogHandler(self.bridge))

            tabs = QTabWidget()
            tabs.addTab(self._auto_tab(), "フォルダから自動作成")
            tabs.addTab(self._channels_tab(), "サイネージ（個別に作成）")
            tabs.addTab(self._split_tab(), "画面分割")
            tabs.addTab(self._forguncy_tab(), "Forguncy 取得")
            tabs.addTab(self._displays_tab(), "表示PCの割り当て")
            tabs.addTab(self._settings_tab(), "設定")
            tabs.currentChanged.connect(lambda *_: self._refresh_channel_choices())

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

            self.task_buttons.append(self.b_split_publish)
            split = QSplitter(Qt.Vertical)
            split.addWidget(tabs)
            bottom = QWidget()
            bl = QVBoxLayout(bottom)
            bl.setContentsMargins(0, 0, 0, 0)
            self.watch_label = QLabel()
            self.btn_autostart = QPushButton("自動起動を登録して開始")
            self.btn_autostart.clicked.connect(
                lambda: self.run_task("自動起動の登録", builder.register_autostart))
            bl.addLayout(hbox(*self.task_buttons[:4], None, self.watch_label, self.btn_autostart))
            self.task_buttons.append(self.btn_autostart)
            bl.addWidget(self.log)
            split.addWidget(bottom)
            split.setSizes([520, 240])
            self.setCentralWidget(split)

            self._reload_channel_list()
            self._reload_auto_roots()
            self._reload_splits(0)
            self._update_watch_status()
            self.watch_timer = QTimer(self)
            self.watch_timer.timeout.connect(self._update_watch_status)
            self.watch_timer.start(10_000)

        def _update_watch_status(self):
            running, t = builder.watch_status()
            self.btn_autostart.setVisible(not running)
            if running:
                self.watch_label.setText(f"● 自動更新：動作中（最終確認 {time.strftime('%H:%M:%S', time.localtime(t))}）")
                self.watch_label.setStyleSheet("color: green;")
            else:
                self.watch_label.setText("● 自動更新：停止中")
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
            self.f_fit = fit_combo()
            self.f_fit.activated.connect(self._commit)
            form.addRow("縦横比が合わないとき", self.f_fit)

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
            self.f_fit.setCurrentIndex(max(0, self.f_fit.findData(self.cur.get("fit"))))
            for wdg in (self.f_w, self.f_h, self.f_sec):
                wdg.blockSignals(False)
            self._reload_sources()

        def _commit(self):
            if not self.cur:
                return
            self.cur.update(name=self.f_name.text().strip(), width=self.f_w.value(),
                            height=self.f_h.value(), interval_sec=self.f_sec.value(),
                            fit=self.f_fit.currentData())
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
                elif cid in self._channel_ids():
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
                    sheets = {"all": "［全シート］", "selected": f"［{len(s.get('pages', []))}シート］"}
                    text = f"📊 Power BI: {s.get('name') or s['url']} {sheets.get(s.get('pages_mode'), '')} {sec}"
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


        # ---------------- 画面分割
        def _channel_ids(self, with_splits=True):
            # NAS に届かないと一覧の取得に時間がかかるため、設定が同じなら10秒間は結果を使い回す
            key = builder.json.dumps(self.data, sort_keys=True)
            if self._ids_cache[0] != key or time.time() - self._ids_cache[1] > 10:
                self._ids_cache = (key, time.time(), builder.all_channels(self.data))
            return [c["id"] for c in self._ids_cache[2] if with_splits or c.get("type") != "split"]

        def _refresh_channel_choices(self):
            """タブを切り替えたとき、増えたチャンネルや分割画面を選択肢に反映する"""
            for table, col, ids in ((self.tbl, 1, self._channel_ids()),
                                    (self.zone_tbl, 4, self._channel_ids(False))):
                for r in range(table.rowCount()):
                    cb = table.cellWidget(r, col)
                    text = cb.currentText()
                    cb.blockSignals(True)
                    cb.clear()
                    cb.addItems(ids + ([text] if text and text not in ids else []))
                    cb.setCurrentIndex(cb.findText(text) if text else -1)
                    cb.blockSignals(False)

        def _split_tab(self):
            w = QWidget()
            lay = QHBoxLayout(w)
            left = QVBoxLayout()
            self.split_list = QListWidget()
            self.split_list.currentRowChanged.connect(self._on_split_selected)
            b_add, b_del = QPushButton("追加"), QPushButton("削除")
            b_add.clicked.connect(self._add_split)
            b_del.clicked.connect(self._del_split)
            left.addWidget(QLabel("分割画面"))
            left.addWidget(self.split_list)
            left.addLayout(hbox(b_add, b_del))

            self.split_editor = QWidget()
            form = QVBoxLayout(self.split_editor)
            form.addWidget(QLabel("区画ごとにチャンネルを選びます。区画はそれぞれの表示秒数で別々に切り替わります。\n"
                                  "作った分割画面は「表示PCの割り当て」タブで、チャンネルと同じように選べます。"))
            self.sp_name = QLineEdit()
            self.sp_name.editingFinished.connect(self._commit_split)
            self.sp_dir = QComboBox()
            self.sp_dir.addItems(["横型", "縦型"])
            self.sp_dir.activated.connect(self._commit_split)
            self.sp_gap = QSpinBox(minimum=0, maximum=100, suffix=" px")
            self.sp_gap.valueChanged.connect(self._commit_split)
            self.sp_tpl = QComboBox()
            self.sp_tpl.addItem("ひな形を選ぶ…")
            self.sp_tpl.addItems(list(SPLIT_TEMPLATES))
            self.sp_tpl.activated.connect(self._apply_template)
            form.addLayout(hbox(QLabel("表示名"), self.sp_name, QLabel("プレビューの向き"), self.sp_dir,
                                QLabel("区画のすき間"), self.sp_gap))
            self.zone_tbl = QTableWidget(0, 6)
            self.zone_tbl.setHorizontalHeaderLabels(["左 %", "上 %", "幅 %", "高さ %", "チャンネル", "縦横比が合わないとき"])
            self.zone_tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
            self.zone_tbl.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)
            self.preview = SplitPreview()
            mid = QHBoxLayout()
            mid.addWidget(self.zone_tbl, 5)
            mid.addWidget(self.preview, 2)
            z_add, z_del = QPushButton("区画を追加"), QPushButton("区画を削除")
            z_add.clicked.connect(self._add_zone)
            z_del.clicked.connect(self._del_zone)
            self.b_split_publish = QPushButton("この分割画面を公開")
            self.b_split_publish.clicked.connect(self._publish_split)
            self.sp_warn = QLabel()
            self.sp_warn.setStyleSheet("color: #c00;")
            form.addLayout(hbox(QLabel("分け方"), self.sp_tpl, z_add, z_del, None, self.b_split_publish))
            form.addLayout(mid, 1)
            form.addWidget(self.sp_warn)
            lay.addLayout(left, 1)
            lay.addWidget(self.split_editor, 4)
            return w

        def splits(self):
            return self.data.setdefault("split_screens", [])

        def _cur_split(self):
            r = self.split_list.currentRow()
            return self.splits()[r] if 0 <= r < len(self.splits()) else None

        def _reload_splits(self, select):
            self.split_list.blockSignals(True)
            self.split_list.clear()
            for sp in self.splits():
                self.split_list.addItem(f"{sp.get('name') or sp['id']}  [{sp['id']}]")
            self.split_list.setCurrentRow(min(select, len(self.splits()) - 1))
            self.split_list.blockSignals(False)
            self._on_split_selected()

        def _on_split_selected(self, *_):
            sp = self._cur_split()
            self.split_editor.setEnabled(sp is not None)
            self.sp_gap.blockSignals(True)
            self.sp_name.setText(sp.get("name", "") if sp else "")
            self.sp_dir.setCurrentIndex(1 if sp and sp.get("portrait") else 0)
            self.sp_gap.setValue(int(sp.get("gap", 0)) if sp else 0)
            self.sp_gap.blockSignals(False)
            self._reload_zones()

        def _reload_zones(self):
            sp = self._cur_split()
            self.zone_tbl.setRowCount(0)
            ids = self._channel_ids(False)
            for r, z in enumerate(sp["zones"] if sp else []):
                self.zone_tbl.insertRow(r)
                for c, k in enumerate(("x", "y", "w", "h")):
                    sb = QDoubleSpinBox(minimum=0 if c < 2 else 1, maximum=100, decimals=1)
                    sb.setValue(float(z[k]))
                    sb.valueChanged.connect(self._commit_split)
                    self.zone_tbl.setCellWidget(r, c, sb)
                cb = QComboBox()
                ch = z.get("channel", "")
                cb.addItems(ids + ([ch] if ch and ch not in ids else []))
                cb.setCurrentIndex(cb.findText(ch) if ch else -1)
                cb.currentIndexChanged.connect(self._commit_split)
                self.zone_tbl.setCellWidget(r, 4, cb)
                fit = fit_combo(z.get("fit"))
                fit.currentIndexChanged.connect(self._commit_split)
                self.zone_tbl.setCellWidget(r, 5, fit)
            self.zone_tbl.resizeColumnsToContents()
            self._check_split()

        def _commit_split(self, *_):
            sp = self._cur_split()
            if not sp:
                return
            sp.update(name=self.sp_name.text().strip(), gap=self.sp_gap.value(),
                      portrait=self.sp_dir.currentIndex() == 1,
                      zones=[{**{k: round(self.zone_tbl.cellWidget(r, c).value(), 1)
                                 for c, k in enumerate(("x", "y", "w", "h"))},
                              "channel": self.zone_tbl.cellWidget(r, 4).currentText(),
                              "fit": self.zone_tbl.cellWidget(r, 5).currentData()}
                             for r in range(self.zone_tbl.rowCount())])
            self.split_list.currentItem().setText(f"{sp['name'] or sp['id']}  [{sp['id']}]")
            self.save()
            self._check_split()

        def _check_split(self):
            sp = self._cur_split()
            self.preview.show_screen(sp)
            msg = []
            if sp:
                zones = sp["zones"]
                if any(z["x"] + z["w"] > 100.05 or z["y"] + z["h"] > 100.05 for z in zones):
                    msg.append("画面からはみ出す区画があります（はみ出した分は切り詰めます）")
                if zones_overlap(zones):
                    msg.append("区画が重なっています")
                if any(not z.get("channel") for z in zones):
                    msg.append("チャンネルが未設定の区画があります")
            self.sp_warn.setText(" ／ ".join(msg))

        def _add_split(self):
            sid = self._ask_id("分割画面の追加")
            if sid:
                self.splits().append({"id": sid, "name": sid, "gap": 0, "portrait": False,
                                      "zones": [dict(zip("xywh", z), channel="")
                                                for z in SPLIT_TEMPLATES["左右に2分割"]]})
                self.save()
                self._reload_splits(len(self.splits()) - 1)

        def _del_split(self):
            sp = self._cur_split()
            if sp and QMessageBox.question(self, "削除", f"分割画面「{sp['id']}」を削除しますか？\n"
                                           "（中で使っているチャンネルは消えません）") == QMessageBox.Yes:
                self.splits().remove(sp)
                self.save()
                self._reload_splits(0)

        def _apply_template(self, i):
            sp = self._cur_split()
            if sp and i > 0:       # 選択済みのチャンネルは、上の区画から順に引き継ぐ
                old = [{k: z[k] for k in ("channel", "fit") if k in z} for z in sp["zones"]]
                sp["zones"] = [{"channel": "", **dict(zip("xywh", z)), **(old[n] if n < len(old) else {})}
                               for n, z in enumerate(SPLIT_TEMPLATES[self.sp_tpl.itemText(i)])]
                self.save()
                self._reload_zones()
            self.sp_tpl.setCurrentIndex(0)

        def _add_zone(self):
            sp = self._cur_split()
            if sp:
                sp["zones"].append({"x": 0, "y": 0, "w": 50, "h": 50, "channel": ""})
                self.save()
                self._reload_zones()

        def _del_zone(self):
            sp, r = self._cur_split(), self.zone_tbl.currentRow()
            if sp and r >= 0 and len(sp["zones"]) > 1:
                del sp["zones"][r]
                self.save()
                self._reload_zones()

        def _publish_split(self):
            sp = self._cur_split()
            if sp:       # 中で使うチャンネルも合わせて作る
                ids = {sp["id"]} | {z["channel"] for z in sp["zones"] if z.get("channel")}
                self.run_task(f"分割画面 {sp['id']} を公開", lambda: builder.build(ids))

        # ---------------- Forguncy
        def _forguncy_tab(self):
            w = QWidget()
            lay = QVBoxLayout(w)
            lay.addWidget(QLabel(
                "Forguncy にログインしてサーバーサイドコマンドを実行し、レポートや画面の PDF をサイネージのソースフォルダへ取り込みます。\n"
                "取り込んだフォルダを含むサイネージは自動で更新されます（自動更新が動作中であること）。"))
            lay.addWidget(QLabel("接続（ログイン情報）"))
            self.conn_list = QListWidget()
            self.conn_list.setMaximumHeight(90)
            self.conn_list.itemDoubleClicked.connect(lambda *_: self._edit_conn())
            lay.addWidget(self.conn_list)
            bs = []
            for text, fn in (("追加", self._add_conn), ("編集", self._edit_conn), ("削除", self._del_conn),
                             ("接続テスト", self._test_conn)):
                b = QPushButton(text)
                b.clicked.connect(fn)
                bs.append(b)
            lay.addLayout(hbox(*bs, None))

            lay.addWidget(QLabel("取得ジョブ"))
            self.job_tbl = QTableWidget(0, 4)
            self.job_tbl.setHorizontalHeaderLabels(["ジョブ", "受け取り方・保存先", "実行のタイミング", "状態"])
            self.job_tbl.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
            self.job_tbl.setSelectionBehavior(QAbstractItemView.SelectRows)
            self.job_tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
            self.job_tbl.cellDoubleClicked.connect(lambda *_: self._edit_job())
            lay.addWidget(self.job_tbl, 1)
            bs = []
            for text, fn in (("追加", self._add_job), ("編集", self._edit_job), ("複製", self._dup_job),
                             ("削除", self._del_job), ("今すぐ実行", self._run_job_now), ("状態を更新", self._reload_jobs)):
                b = QPushButton(text)
                b.clicked.connect(fn)
                bs.append(b)
            lay.addLayout(hbox(*bs, None))
            self._reload_conns()
            self._reload_jobs()
            return w

        def _settings_data(self):
            return load_json(SETTINGS_PATH, {})

        def _conns(self):
            return self._settings_data().get("forguncy_connections", {})

        def _save_conns(self, conns):
            s = self._settings_data()
            s["forguncy_connections"] = conns
            save_json(SETTINGS_PATH, s)
            forguncy._connections.clear()

        def _reload_conns(self):
            self.conn_list.clear()
            for n, c in self._conns().items():
                who = c.get("username") if c.get("grant_type", "password") == "password" else "クライアント資格情報"
                self.conn_list.addItem(f"{n}   {c.get('user_service_url', '')}   （{who}）")

        def _cur_conn(self):
            r = self.conn_list.currentRow()
            names = list(self._conns())
            return names[r] if 0 <= r < len(names) else None

        def _add_conn(self):
            dlg = ConnectionDialog(self, "", {"grant_type": "password"})
            if dlg.exec():
                name, conf = dlg.get_result()
                if name:
                    conns = self._conns()
                    conns[name] = conf
                    self._save_conns(conns)
                    self._reload_conns()

        def _edit_conn(self):
            n = self._cur_conn()
            if not n:
                return
            conns = self._conns()
            dlg = ConnectionDialog(self, n, conns[n])
            if dlg.exec():
                name, conf = dlg.get_result()
                conns.pop(n)
                conns[name or n] = conf
                self._save_conns(conns)
                if name and name != n:      # ジョブ側の参照も付け替える
                    for j in self.jobs():
                        if j.get("connection") == n:
                            j["connection"] = name
                    self.save()
                self._reload_conns()
                self._reload_jobs()

        def _del_conn(self):
            n = self._cur_conn()
            if n and QMessageBox.question(self, "削除", f"接続「{n}」を削除しますか？") == QMessageBox.Yes:
                conns = self._conns()
                conns.pop(n)
                self._save_conns(conns)
                self._reload_conns()

        def _test_conn(self):
            n = self._cur_conn()
            if n:
                self.run_task(f"接続テスト（{n}）", lambda: builder.log.info(forguncy.test_connection(n)))

        def jobs(self):
            return self.data.setdefault("forguncy_jobs", [])

        def _reload_jobs(self, select=None):
            self.job_tbl.setRowCount(0)
            for j in self.jobs():
                r = self.job_tbl.rowCount()
                self.job_tbl.insertRow(r)
                if j.get("mode") == "server":
                    how = "B. サーバーが保存"
                else:
                    how = f"A. {Path(j.get('save_folder', '')) / (j.get('file_name') or j.get('name', ''))}"
                name = j.get("name", "") + ("" if j.get("enabled", True) is not False else "（無効）")
                try:
                    status = forguncy.job_status(j)
                except Exception:
                    status = ""
                for c, text in enumerate((name, how, forguncy.describe_schedule(j.get("schedule", {})), status)):
                    item = QTableWidgetItem(text)
                    item.setToolTip(text)
                    self.job_tbl.setItem(r, c, item)
            if select is not None:
                self.job_tbl.selectRow(select)

        def _cur_job(self):
            r = self.job_tbl.currentRow()
            return r if 0 <= r < len(self.jobs()) else None

        def _job_names_ok(self, job, exclude=None):
            if any(j.get("name") == job["name"] for i, j in enumerate(self.jobs()) if i != exclude):
                QMessageBox.warning(self, "ジョブ", "同じ名前のジョブがあります")
                return False
            return True

        def _add_job(self, base=None):
            if not self._conns():
                QMessageBox.information(self, "ジョブ", "先に「接続」を追加してください")
                return
            job = base or {"mode": "download", "method": "POST", "param_style": "json",
                           "schedule": {"interval_min": 30, "weekdays": list(range(7))}}
            dlg = JobDialog(self, job, list(self._conns()))
            if dlg.exec():
                j = dlg.get_result()
                if self._job_names_ok(j):
                    self.jobs().append(j)
                    self.save()
                    self._reload_jobs(len(self.jobs()) - 1)

        def _edit_job(self):
            r = self._cur_job()
            if r is None:
                return
            dlg = JobDialog(self, self.jobs()[r], list(self._conns()))
            if dlg.exec():
                j = dlg.get_result()
                if self._job_names_ok(j, exclude=r):
                    self.jobs()[r] = j
                    self.save()
                    self._reload_jobs(r)

        def _dup_job(self):
            r = self._cur_job()
            if r is not None:
                j = copy.deepcopy(self.jobs()[r])
                j["name"] = j.get("name", "") + "（コピー）"
                self._add_job(j)

        def _del_job(self):
            r = self._cur_job()
            if r is not None and QMessageBox.question(
                    self, "削除", f"ジョブ「{self.jobs()[r].get('name')}」を削除しますか？\n"
                                  "（取り込み済みのファイルは消えません）") == QMessageBox.Yes:
                del self.jobs()[r]
                self.save()
                self._reload_jobs()

        def _run_job_now(self):
            r = self._cur_job()
            if r is None:
                return
            name = self.jobs()[r].get("name")

            def task():
                ok = forguncy.run_due_jobs(force_names=[name])
                if ok:
                    builder.build(None)       # 取り込んだ内容をすぐサイネージに反映
                return bool(ok)
            self.run_task(f"{name} を今すぐ実行", task)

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
            ids = self._channel_ids()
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
            if hasattr(self, "job_tbl"):
                self._reload_jobs(self._cur_job())
            self.append_log(f"--- 終了（{'成功' if ok else 'エラーあり。ログを確認してください'}）")
            self.worker = None
            for b in self.task_buttons:
                b.setEnabled(True)
            QTimer.singleShot(3000, self._update_watch_status)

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
