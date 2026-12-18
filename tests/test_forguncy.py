# -*- coding: utf-8 -*-
"""Forguncy 連携：模擬 Forguncy サーバーでログイン・コマンド実行・受け取り・スケジュールを確認"""
import io
import json
import os
import threading
import time
import urllib.parse
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import make_pdf


class FakeForguncy:
    """/UserService/.well-known/openid-configuration, /UserService/connect/token,
    /app1/ServerCommand/<name> を模擬する"""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.calls = []
        self.token_requests = []
        self.valid_tokens = set()
        self.pdf_pages = 2
        self.fail = False
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=b"", ctype="application/json", extra=None):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/UserService/.well-known/openid-configuration":
                    return self._send(200, json.dumps({
                        "token_endpoint": f"http://127.0.0.1:{srv.port}/UserService/connect/token"}).encode())
                return self.do_POST()

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                if self.path == "/UserService/connect/token":
                    f = dict(urllib.parse.parse_qsl(body.decode()))
                    srv.token_requests.append(f)
                    ok = (f.get("client_id") == "signage" and f.get("client_secret") == "s3cret"
                          and f.get("scope") == "app1"
                          and (f.get("grant_type") == "client_credentials"
                               or (f.get("username") == "display" and f.get("password") == "p@ss")))
                    if not ok:
                        return self._send(400, json.dumps({"error": "invalid_grant",
                                                           "error_description": "ユーザー名またはパスワードが違います"}).encode())
                    tok = f"tok{len(srv.token_requests)}"
                    srv.valid_tokens.add(tok)
                    return self._send(200, json.dumps({"access_token": tok, "expires_in": 7200}).encode())

                if self.path.startswith("/app1/ServerCommand/"):
                    auth = self.headers.get("Authorization", "")
                    if auth.removeprefix("Bearer ") not in srv.valid_tokens:
                        return self._send(401)
                    name = urllib.parse.unquote(self.path.split("/ServerCommand/")[1].split("?")[0])
                    q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
                    params = json.loads(body) if body and self.headers.get("Content-Type") == "application/json" else q
                    srv.calls.append((self.command, name, params))
                    if srv.fail:
                        return self._send(500, "サーバーエラー".encode())
                    if name == "ExportPdf":
                        p = srv.tmp / "out.pdf"
                        make_pdf(p, srv.pdf_pages, params.get("title", "R"))
                        return self._send(200, p.read_bytes(), "application/pdf",
                                          {"Content-Disposition": 'attachment; filename="report.pdf"'})
                    if name == "ExportZip":
                        buf = io.BytesIO()
                        with zipfile.ZipFile(buf, "w") as z:
                            for i in (1, 2):
                                p = srv.tmp / f"z{i}.pdf"
                                make_pdf(p, 1, f"Z{i}")
                                z.write(p, f"page{i}.pdf")
                        return self._send(200, buf.getvalue(), "application/zip")
                    if name == "SaveToNas":
                        make_pdf(Path(params["dest"]) / "from_server.pdf", 1, "S")
                        return self._send(200, b'{"result":"ok"}')
                    if name == "NoFile":
                        return self._send(200, b'{"result":"ok"}')
                    return self._send(404)
                return self._send(404)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def fg(b, tmp_path):
    import forguncy
    forguncy._connections.clear()
    srv = FakeForguncy(tmp_path)
    s = json.loads(b.SETTINGS_PATH.read_text(encoding="utf-8"))
    s["forguncy_connections"] = {"本番": {
        "user_service_url": srv.base + "/UserService", "grant_type": "password",
        "client_id": "signage", "client_secret": forguncy.protect("s3cret"), "scope": "app1",
        "username": "display", "password": forguncy.protect("p@ss")}}
    b.save_json(b.SETTINGS_PATH, s)
    yield forguncy, srv
    srv.close()


def set_jobs(b, jobs, channels=None, auto_roots=None):
    b.save_json(b.CHANNELS_PATH, {"channels": channels or [], "auto_roots": auto_roots or [],
                                  "forguncy_jobs": jobs})


def test_protect_roundtrip():
    import forguncy
    assert forguncy.unprotect(forguncy.protect("パスワード!")) == "パスワード!"
    assert forguncy.protect("") == ""
    assert "パスワード" not in forguncy.protect("パスワード")


def test_login_and_download_pdf_mode_a(b, fg, tmp_path):
    forguncy, srv = fg
    dest = tmp_path / "root" / "生産"
    set_jobs(b, [{"name": "日報", "connection": "本番", "app_url": srv.base + "/app1",
                  "command": "ExportPdf", "params": {"title": "日報"}, "mode": "download",
                  "save_folder": str(dest), "file_name": "日報",
                  "schedule": {"interval_min": 10}}])
    assert forguncy.test_connection("本番").startswith("ログイン成功")
    assert forguncy.run_due_jobs() == ["日報"]
    assert (dest / "日報.pdf").read_bytes().startswith(b"%PDF")
    assert srv.calls[-1] == ("POST", "ExportPdf", {"title": "日報"})
    assert srv.token_requests[0]["grant_type"] == "password"



def test_same_content_is_not_rewritten(tmp_path):
    """同じ内容なら書き換えない（＝サイネージも作り直さない）"""
    import forguncy
    data = b"%PDF-1.4 dummy"
    assert forguncy.save_received(data, {}, tmp_path, "a") is True
    mtime = (tmp_path / "a.pdf").stat().st_mtime_ns
    time.sleep(0.05)
    assert forguncy.save_received(data, {}, tmp_path, "a") is False
    assert (tmp_path / "a.pdf").stat().st_mtime_ns == mtime
    assert forguncy.save_received(b"\x89PNG....", {}, tmp_path, "a") is True   # 形式が変わった
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.png"]


def test_changed_pdf_is_replaced(b, fg, tmp_path):
    forguncy, srv = fg
    dest = tmp_path / "d"
    job = {"name": "j", "connection": "本番", "app_url": srv.base + "/app1", "command": "ExportPdf",
           "save_folder": str(dest), "file_name": "report"}
    set_jobs(b, [job])
    forguncy.run_due_jobs(force_names=["j"])
    import pymupdf
    assert pymupdf.open(dest / "report.pdf").page_count == 2
    srv.pdf_pages = 3
    forguncy.run_due_jobs(force_names=["j"])
    assert pymupdf.open(dest / "report.pdf").page_count == 3
    assert not list(dest.glob(".*"))           # 一時ファイルが残らない


def test_zip_response_is_extracted(b, fg, tmp_path):
    forguncy, srv = fg
    dest = tmp_path / "d"
    set_jobs(b, [{"name": "z", "connection": "本番", "app_url": srv.base + "/app1",
                  "command": "ExportZip", "save_folder": str(dest), "file_name": "まとめ"}])
    forguncy.run_due_jobs(force_names=["z"])
    assert sorted(p.name for p in (dest / "まとめ").iterdir()) == ["page1.pdf", "page2.pdf"]


def test_mode_b_server_saves_to_nas(b, fg, tmp_path):
    forguncy, srv = fg
    dest = tmp_path / "nas_src" / "工場"
    set_jobs(b, [{"name": "サーバー保存", "connection": "本番", "app_url": srv.base + "/app1",
                  "command": "SaveToNas", "params": {"dest": str(dest)}, "mode": "server"}])
    assert forguncy.run_due_jobs(force_names=["サーバー保存"]) == ["サーバー保存"]
    assert (dest / "from_server.pdf").exists()


def test_get_method_sends_query(b, fg, tmp_path):
    forguncy, srv = fg
    set_jobs(b, [{"name": "g", "connection": "本番", "app_url": srv.base + "/app1", "command": "ExportPdf",
                  "method": "GET", "params": {"title": "x"}, "save_folder": str(tmp_path / "d")}])
    forguncy.run_due_jobs(force_names=["g"])
    assert srv.calls[-1] == ("GET", "ExportPdf", {"title": "x"})


def test_expired_token_is_renewed(b, fg, tmp_path):
    forguncy, srv = fg
    set_jobs(b, [{"name": "j", "connection": "本番", "app_url": srv.base + "/app1", "command": "ExportPdf",
                  "save_folder": str(tmp_path / "d")}])
    forguncy.run_due_jobs(force_names=["j"])
    srv.valid_tokens.clear()                    # サーバー側でトークンが無効になった
    assert forguncy.run_due_jobs(force_names=["j"]) == ["j"]
    assert len(srv.token_requests) == 2


def test_errors_are_reported_and_previous_file_kept(b, fg, tmp_path):
    forguncy, srv = fg
    dest = tmp_path / "d"
    jobs = [{"name": "ok", "connection": "本番", "app_url": srv.base + "/app1", "command": "ExportPdf",
             "save_folder": str(dest), "file_name": "r", "schedule": {"interval_min": 5}},
            {"name": "nofile", "connection": "本番", "app_url": srv.base + "/app1", "command": "NoFile",
             "save_folder": str(dest), "schedule": {"interval_min": 5}}]
    set_jobs(b, jobs)
    t = time.time()
    assert forguncy.run_due_jobs(now=t) == ["ok"]
    assert "ファイルダウンロード" in forguncy.job_status(jobs[1])
    srv.fail = True
    assert forguncy.run_due_jobs(now=t + 6 * 60) == []
    assert (dest / "r.pdf").exists()                         # 前回の内容は残る
    assert "HTTP 500" in forguncy.job_status(jobs[0])
    srv.fail = False
    assert forguncy.run_due_jobs(now=t + 7 * 60) == []       # 再試行は5分後
    assert forguncy.run_due_jobs(now=t + 12 * 60) == ["ok"]
    assert forguncy.job_status(jobs[0]).startswith("最終成功")


def test_wrong_password(b, fg, tmp_path):
    forguncy, srv = fg
    s = json.loads(b.SETTINGS_PATH.read_text(encoding="utf-8"))
    s["forguncy_connections"]["本番"]["password"] = forguncy.protect("wrong")
    b.save_json(b.SETTINGS_PATH, s)
    forguncy._connections.clear()
    with pytest.raises(forguncy.ForguncyError, match="ログインできません"):
        forguncy.test_connection("本番")


def test_client_credentials_grant(b, fg):
    forguncy, srv = fg
    s = json.loads(b.SETTINGS_PATH.read_text(encoding="utf-8"))
    s["forguncy_connections"]["本番"]["grant_type"] = "client_credentials"
    b.save_json(b.SETTINGS_PATH, s)
    forguncy._connections.clear()
    forguncy.test_connection("本番")
    assert "username" not in srv.token_requests[-1]


# ---------------------------------------------------------------- スケジュール
def ts(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi).timestamp()


def test_schedule_interval_with_time_window_and_weekdays():
    import forguncy
    sch = {"interval_min": 15, "start": "08:00", "end": "18:00", "weekdays": [0, 1, 2, 3, 4]}
    mon = (2026, 12, 14)                                    # 2026-12-14 は月曜
    assert forguncy.is_due(sch, None, ts(*mon, 9, 0))
    assert not forguncy.is_due(sch, ts(*mon, 9, 0), ts(*mon, 9, 10))
    assert forguncy.is_due(sch, ts(*mon, 9, 0), ts(*mon, 9, 15))
    assert not forguncy.is_due(sch, None, ts(*mon, 7, 59))  # 時間帯の外
    assert not forguncy.is_due(sch, None, ts(*mon, 18, 0))
    assert not forguncy.is_due(sch, None, ts(2026, 12, 19, 9, 0))   # 土曜


def test_schedule_fixed_times():
    import forguncy
    sch = {"times": "8:00, 12:30"}
    d = (2026, 12, 15)
    assert not forguncy.is_due(sch, ts(*d, 8, 0), ts(*d, 12, 29))
    assert forguncy.is_due(sch, ts(*d, 8, 0), ts(*d, 12, 30))
    assert forguncy.is_due(sch, ts(*d, 8, 0), ts(*d, 13, 5))         # 止まっていても後から実行
    assert not forguncy.is_due(sch, ts(*d, 12, 31), ts(*d, 23, 0))
    assert forguncy.is_due(sch, ts(*d, 12, 31), ts(2026, 12, 16, 8, 1))   # 翌日
    assert forguncy.parse_times("25:00, 7:5, x, 07:05") == ["07:05"]


def test_schedule_overnight_window():
    import forguncy
    sch = {"interval_min": 30, "start": "22:00", "end": "06:00"}
    d = (2026, 12, 15)
    assert forguncy.is_due(sch, None, ts(*d, 23, 0))
    assert forguncy.is_due(sch, None, ts(*d, 3, 0))
    assert not forguncy.is_due(sch, None, ts(*d, 12, 0))
    assert forguncy.describe_schedule({}) == "自動実行なし"


# ---------------------------------------------------------------- サイネージまでの一連の流れ
def test_watcher_runs_due_job_and_updates_channel(b, fg, tmp_path):
    forguncy, srv = fg
    root = tmp_path / "root"
    (root / "生産").mkdir(parents=True)
    set_jobs(b, [{"name": "日報", "connection": "本番", "app_url": srv.base + "/app1",
                  "command": "ExportPdf", "save_folder": str(root / "生産"), "file_name": "日報",
                  "schedule": {"interval_min": 10}}],
             auto_roots=[{"path": str(root)}])
    w = b.Watcher()
    t = time.time()
    w.poll(now=t)
    m = json.loads((b.NAS / "channels" / "生産" / "manifest.json").read_text(encoding="utf-8"))
    assert [s["label"] for s in m["slides"]] == ["生産/日報.pdf p1", "生産/日報.pdf p2"]

    srv.pdf_pages = 3
    assert w.poll(now=t + 5 * 60) == []             # まだ10分経っていない
    assert len(srv.calls) == 1
    assert w.poll(now=t + 10 * 60) == ["生産"]      # 10分後に取得して、そのまま公開
    m = json.loads((b.NAS / "channels" / "生産" / "manifest.json").read_text(encoding="utf-8"))
    assert len(m["slides"]) == 3
