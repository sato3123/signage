# -*- coding: utf-8 -*-
"""Power BI のシート選択：模擬レポートを本物のブラウザーで開いて確認する"""
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

SHEETS = [("sec2", "在庫", 1, 0), ("sec1", "売上 サマリー", 0, 0), ("sec3", "作業用", 2, 1)]
COLORS = {"sec1": "#ff0000", "sec2": "#00ff00", "sec3": "#0000ff"}
HTML = """<!doctype html><body style="margin:0"><script>
fetch('/explore/reports/r/modelsAndExploration').then(r => r.json()).then(d => {
  const want = new URLSearchParams(location.search).get('pageName');
  const colors = %s;
  document.body.style.background = colors[want] || '#ffffff';
});</script></body>""" % json.dumps(COLORS)


class FakePowerBI:
    def __init__(self):
        self.sheets, self.fail, self.opened = list(SHEETS), False, []
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                if "modelsAndExploration" in u.path:
                    body = json.dumps({"models": [], "exploration": {"sections": [
                        {"name": n, "displayName": t, "ordinal": o, "config": json.dumps({"visibility": v})}
                        for n, t, o, v in srv.sheets]}}).encode()
                    ctype, code = "application/json; charset=utf-8", 500 if srv.fail else 200
                else:
                    if u.path == "/reportEmbed":
                        srv.opened.append(dict(urllib.parse.parse_qsl(u.query)).get("pageName"))
                    body, ctype, code = HTML.encode(), "text/html; charset=utf-8", 200
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/reportEmbed?reportId=r&autoAuth=true&pageName=sec2"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


@pytest.fixture
def pbi(b, tmp_path):
    settings = {**b.load_settings(), "pbi_profile_dir": str(tmp_path / "profile"), "pbi_wait_sec": 0.3}
    cap = None
    for channel in ("msedge", "chrome"):
        cap = b.PowerBICapture({**settings, "browser_channel": channel}, tmp_path / "cache")
        try:
            cap._context()
            break
        except Exception:
            cap.close()
            cap = None
    if cap is None:
        pytest.skip("Edge も Chrome もない環境")
    srv = FakePowerBI()
    yield cap, srv
    cap.close()
    srv.httpd.shutdown()


def color(path):
    import pymupdf
    return "#%02x%02x%02x" % pymupdf.Pixmap(str(path)).pixel(10, 10)[:3]


def test_with_page(b):
    assert b.with_page("https://x/reportEmbed?a=1&pageName=old&b=2", "A B") == "https://x/reportEmbed?a=1&b=2&pageName=A%20B"


def test_list_all_and_selected_sheets(pbi):
    cap, srv = pbi
    pages = cap.list_pages(srv.url)
    assert [(p["title"], p["hidden"]) for p in pages] == [("売上 サマリー", False), ("在庫", False), ("作業用", True)]

    src = {"type": "powerbi", "name": "R", "url": srv.url}
    got = cap.capture(src, 400, 300)                                   # 既定は URL のシートだけ
    assert [(t, color(p)) for p, t in got] == [("", COLORS["sec2"])]
    got = cap.capture({**src, "pages_mode": "all"}, 400, 300)          # 全シート（非表示は除く）
    assert [(t, color(p)) for p, t in got] == [("売上 サマリー", COLORS["sec1"]), ("在庫", COLORS["sec2"])]
    sel = {**src, "pages_mode": "selected", "pages": [{"name": "sec3", "title": "作業用"},
                                                      {"name": "sec1", "title": "売上"}]}
    got = cap.capture(sel, 400, 300)                                   # 選んだ順。非表示でも選べる
    assert [(t, color(p)) for p, t in got] == [("作業用", COLORS["sec3"]), ("売上", COLORS["sec1"])]

    srv.sheets = [s for s in SHEETS if s[0] != "sec3"]                 # 選んだシートが削除された
    assert [t for _, t in cap.capture(sel, 400, 300)] == ["売上"]


def test_all_sheets_uses_previous_list_when_unreadable(pbi, monkeypatch):
    cap, srv = pbi
    src = {"type": "powerbi", "name": "R", "url": srv.url, "pages_mode": "all"}
    assert len(cap.capture(src, 400, 300)) == 2
    real = cap.list_pages
    monkeypatch.setattr(cap, "list_pages", lambda url: real(url, timeout=2))
    srv.fail = True
    assert [t for _, t in cap.capture(src, 400, 300)] == ["売上 サマリー", "在庫"]
