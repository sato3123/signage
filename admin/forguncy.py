# -*- coding: utf-8 -*-
"""
Forguncy 連携（管理PC用）

Forguncy にログイン（OAuth アクセストークン取得）してサーバーサイドコマンドを実行し、
レポートや画面の PDF をサイネージのソースフォルダへ届ける「取得ジョブ」。

受け取り方:
  A "download" : コマンドが［ファイルダウンロード］で返したファイル（PDF/画像/ZIP）を
                 管理PCが受け取り、保存先フォルダへ置く
  B "server"   : コマンド自身が NAS（ソースフォルダ）へ保存する。管理PCは実行するだけ

どちらの場合も、保存先フォルダを含むチャンネルは、フォルダ監視によって自動で作り直される。

設定:
  settings.json  "forguncy_connections": {接続名: {...}}   （パスワード等は暗号化して保存）
  channels.json  "forguncy_jobs": [{...}]
"""
import base64
import hashlib
import io
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

import builder
from builder import load_json, log, save_json

FILE_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff"}
WEEKDAY_NAMES = "月火水木金土日"
RETRY_SEC = 300             # 失敗したときに再試行するまでの秒数


# --------------------------------------------------------------------------
# パスワード・シークレットの保護（Windows では DPAPI でログオンユーザーにひも付けて暗号化）
# --------------------------------------------------------------------------
def _dpapi(data: bytes, encrypt: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    src = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    dst = BLOB()
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    fn = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(dst)):  # UI_FORBIDDEN
        raise OSError("DPAPI の処理に失敗しました（別のユーザーで暗号化された可能性があります）")
    try:
        return ctypes.string_at(dst.pbData, dst.cbData)
    finally:
        kernel32.LocalFree(dst.pbData)


def protect(text: str) -> str:
    if not text:
        return ""
    raw = text.encode("utf-8")
    if os.name == "nt":
        return "dpapi:" + base64.b64encode(_dpapi(raw, True)).decode()
    return "b64:" + base64.b64encode(raw).decode()      # Windows 以外（テスト用）


def unprotect(value: str) -> str:
    if not value:
        return ""
    kind, _, b64 = value.partition(":")
    raw = base64.b64decode(b64)
    if kind == "dpapi":
        return _dpapi(raw, False).decode("utf-8")
    if kind == "b64":
        return raw.decode("utf-8")
    return value


# --------------------------------------------------------------------------
# 接続（ログイン）
# --------------------------------------------------------------------------
class ForguncyError(RuntimeError):
    pass


class Connection:
    """OAuth 2.0 でアクセストークンを取得して保持する"""

    def __init__(self, name: str, conf: dict):
        self.name = name
        self.conf = conf
        self.token = None
        self.expires = 0.0
        self.ctx = None
        if conf.get("ignore_tls_errors"):
            self.ctx = ssl.create_default_context()
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE

    # -- HTTP
    def request(self, method, url, data=None, headers=None, timeout=300):
        req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=self.ctx) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers or {}), e.read()
        except urllib.error.URLError as e:
            raise ForguncyError(f"Forguncy サーバーに接続できません: {url} ({e.reason})")

    def token_endpoint(self) -> str:
        if self.conf.get("token_url"):
            return self.conf["token_url"]
        base = self.conf["user_service_url"].rstrip("/")
        st, _, body = self.request("GET", base + "/.well-known/openid-configuration", timeout=60)
        if st != 200:
            raise ForguncyError(f"ログイン先の情報を取得できません（HTTP {st}）: {base}")
        try:
            return json.loads(body)["token_endpoint"]
        except (ValueError, KeyError):
            raise ForguncyError("ログイン先の情報の形式が想定と違います（user_service_url を確認してください）")

    def login(self, force=False) -> str:
        if self.token and not force and time.time() < self.expires - 60:
            return self.token
        c = self.conf
        form = {"grant_type": c.get("grant_type", "password"),
                "client_id": c.get("client_id", ""),
                "client_secret": unprotect(c.get("client_secret", "")),
                "scope": c.get("scope", "")}
        if form["grant_type"] == "password":
            form.update(username=c.get("username", ""), password=unprotect(c.get("password", "")))
        st, _, body = self.request(
            "POST", self.token_endpoint(), data=urllib.parse.urlencode(form).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=60)
        try:
            res = json.loads(body)
        except ValueError:
            res = {}
        if st != 200 or "access_token" not in res:
            reason = res.get("error_description") or res.get("error") or body[:200].decode("utf-8", "replace")
            raise ForguncyError(f"Forguncy にログインできません（HTTP {st}）: {reason}")
        self.token = res["access_token"]
        self.expires = time.time() + float(res.get("expires_in", 3600))
        return self.token

    # -- サーバーサイドコマンド
    def run_command(self, app_url, command, params=None, method="POST", param_style="json"):
        url = app_url.rstrip("/") + "/ServerCommand/" + urllib.parse.quote(command)
        params = params or {}
        data, headers = None, {}
        if method == "GET" or param_style == "query":
            if params:
                url += "?" + urllib.parse.urlencode(params)
            if method != "GET":
                data = b""
        elif param_style == "form":
            data = urllib.parse.urlencode(params).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(params, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        for attempt in range(2):
            headers["Authorization"] = "Bearer " + self.login(force=attempt > 0)
            st, h, body = self.request(method, url, data=data, headers=headers)
            if st == 401 and attempt == 0:
                continue          # トークン切れ → 取り直して1回だけ再実行
            break
        if st == 401 or st == 403:
            raise ForguncyError(f"コマンド {command} を実行する権限がありません（HTTP {st}）。"
                                "ユーザーのロールと OAuth クライアントのスコープを確認してください")
        if st == 404:
            raise ForguncyError(f"コマンド {command} が見つかりません（HTTP 404）: {url}")
        if st >= 400:
            raise ForguncyError(f"コマンド {command} がエラーを返しました（HTTP {st}）: "
                                + body[:300].decode("utf-8", "replace"))
        return h, body


_connections = {}


def get_connection(name: str, settings=None) -> Connection:
    settings = settings or builder.load_settings()
    conf = settings.get("forguncy_connections", {}).get(name)
    if conf is None:
        raise ForguncyError(f"Forguncy 接続「{name}」が設定されていません")
    key = json.dumps([name, conf], sort_keys=True)
    if key not in _connections:
        _connections[key] = Connection(name, conf)
    return _connections[key]


def test_connection(name: str) -> str:
    conn = get_connection(name)
    conn.login(force=True)
    return f"ログイン成功（トークンの有効期限 {int(conn.expires - time.time())} 秒）"


# --------------------------------------------------------------------------
# 受け取ったファイルの保存（受け取り方 A）
# --------------------------------------------------------------------------
def detect_ext(body: bytes, headers: dict) -> str:
    if body.startswith(b"%PDF"):
        return ".pdf"
    if body.startswith(b"\x89PNG"):
        return ".png"
    if body.startswith(b"\xff\xd8"):
        return ".jpg"
    if body.startswith(b"PK"):
        return ".zip"
    cd = {k.lower(): v for k, v in headers.items()}.get("content-disposition", "")
    for ext in FILE_EXTS:
        if ext in cd.lower():
            return ext
    return ""


def _write_if_changed(path: Path, data: bytes) -> bool:
    try:
        if path.read_bytes() == data:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name("." + path.name + ".part")   # . で始まる名前は監視の対象外
    part.write_bytes(data)
    os.replace(part, path)
    return True


def save_received(body: bytes, headers: dict, folder: Path, file_name: str) -> bool:
    """受け取った内容を保存。内容が変わったときだけ書き換え、変わったら True"""
    ext = detect_ext(body, headers)
    if not ext:
        snippet = body[:200].decode("utf-8", "replace")
        raise ForguncyError("コマンドがファイルを返しませんでした。コマンドの最後に［ファイルダウンロード］"
                            f"を置いてください（受け取った内容: {snippet}）")
    stem = Path(file_name).stem if file_name else "forguncy"
    if ext != ".zip":
        changed = _write_if_changed(folder / (stem + ext), body)
        for other in folder.glob(stem + ".*"):           # 形式が変わった場合の古いファイルを削除
            if other.suffix.lower() in FILE_EXTS and other.suffix.lower() != ext:
                other.unlink(missing_ok=True)
                changed = True
        return changed

    # ZIP: <保存先>/<ファイル名>/ の中身をそっくり入れ替える
    target = folder / stem
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        members = {Path(n).name: z.read(n) for n in z.namelist()
                   if not n.endswith("/") and Path(n).suffix.lower() in FILE_EXTS}
    if not members:
        raise ForguncyError("ZIP の中に PDF や画像がありません")
    changed = False
    for name, data in members.items():
        changed |= _write_if_changed(target / name, data)
    for p in target.glob("*"):
        if p.is_file() and p.name not in members:
            p.unlink(missing_ok=True)
            changed = True
    return changed


# --------------------------------------------------------------------------
# スケジュール
# --------------------------------------------------------------------------
def _hm(text: str):
    h, m = text.strip().split(":")
    return int(h), int(m)


def parse_times(text) -> list:
    """'8:00, 12:30' → ['08:00', '12:30']（不正な値は無視）"""
    items = text if isinstance(text, list) else str(text or "").replace("、", ",").split(",")
    out = []
    for t in items:
        try:
            h, m = _hm(t)
            if 0 <= h < 24 and 0 <= m < 60:
                out.append(f"{h:02d}:{m:02d}")
        except ValueError:
            pass
    return sorted(set(out))


def is_due(schedule: dict, last_run, now: float) -> bool:
    """
    schedule:
      interval_min : 何分ごとに実行するか（0 なら使わない）
      start, end   : interval_min で実行する時間帯 "HH:MM"（省略で終日）
      times        : 決まった時刻 ["08:00", "12:30"]
      weekdays     : 実行する曜日 0=月 … 6=日（省略で毎日）
    """
    dt = datetime.fromtimestamp(now)
    if dt.weekday() not in schedule.get("weekdays", range(7)):
        return False
    last = last_run or 0.0

    for t in parse_times(schedule.get("times", [])):
        h, m = _hm(t)
        at = dt.replace(hour=h, minute=m, second=0, microsecond=0).timestamp()
        if last < at <= now:
            return True

    interval = float(schedule.get("interval_min") or 0)
    if interval <= 0:
        return False
    cur = dt.hour * 60 + dt.minute
    if schedule.get("start") and schedule.get("end"):
        s, e = (h * 60 + m for h, m in (_hm(schedule["start"]), _hm(schedule["end"])))
        inside = s <= cur < e if s <= e else (cur >= s or cur < e)     # 日をまたぐ時間帯も可
        if not inside:
            return False
    return now - last >= interval * 60


def describe_schedule(s: dict) -> str:
    parts = []
    if float(s.get("interval_min") or 0) > 0:
        span = f"{s['start']}〜{s['end']} の間 " if s.get("start") and s.get("end") else ""
        parts.append(f"{span}{float(s['interval_min']):g}分ごと")
    if parse_times(s.get("times", [])):
        parts.append("・".join(parse_times(s["times"])))
    if not parts:
        return "自動実行なし"
    text = " ＋ ".join(parts)
    wd = s.get("weekdays")
    if wd is not None and len(wd) < 7:
        text += "（" + "".join(WEEKDAY_NAMES[i] for i in sorted(wd)) + "）"
    return text


# --------------------------------------------------------------------------
# ジョブ
# --------------------------------------------------------------------------
def load_jobs():
    return builder.load_channels().get("forguncy_jobs", [])


def job_key(job: dict) -> str:
    return job.get("name") or hashlib.sha1(json.dumps(job, sort_keys=True).encode()).hexdigest()[:12]


class JobState:
    def __init__(self):
        self.path = Path(builder.load_settings()["cache_dir"]) / "forguncy_state.json"
        self.data = load_json(self.path, {})

    def get(self, key):
        return self.data.setdefault(key, {})

    def save(self):
        try:
            save_json(self.path, self.data)
        except OSError:
            pass


def run_job(job: dict) -> bool:
    """ジョブを1回実行。表示内容が変わった可能性があれば True"""
    conn = get_connection(job["connection"])
    params = job.get("params") or {}
    log.info("Forguncy: %s を実行（%s / %s）", job.get("name", ""), job["app_url"], job["command"])
    headers, body = conn.run_command(job["app_url"], job["command"], params,
                                     job.get("method", "POST"), job.get("param_style", "json"))
    if job.get("mode", "download") == "server":
        log.info("Forguncy: %s 完了（サーバー側で保存）", job.get("name", ""))
        return True
    folder = Path(job["save_folder"])
    changed = save_received(body, headers, folder, job.get("file_name") or job.get("name") or "forguncy")
    log.info("Forguncy: %s %s", job.get("name", ""), "新しい内容を保存しました" if changed else "内容に変更なし")
    return changed


def run_due_jobs(now=None, force_names=None) -> list:
    """期限が来たジョブ（または指定したジョブ）を実行。実行に成功したジョブ名を返す"""
    now = time.time() if now is None else now
    state = JobState()
    done = []
    for job in load_jobs():
        key = job_key(job)
        st = state.get(key)
        if force_names is not None:
            if key not in force_names and job.get("name") not in force_names:
                continue
        else:
            if job.get("enabled", True) is False:
                continue
            if now < st.get("retry_after", 0):
                continue
            if not is_due(job.get("schedule", {}), st.get("last_run"), now):
                continue
        try:
            run_job(job)
            st.update(last_run=now, last_ok=now, retry_after=0, last_error="")
            done.append(key)
        except Exception as e:
            log.error("Forguncy: %s の取得に失敗（前回の内容を表示継続）: %s", job.get("name", ""), e)
            st.update(retry_after=now + RETRY_SEC, last_error=str(e)[:500], last_fail=now)
        state.save()
    return done


def job_status(job: dict) -> str:
    st = JobState().get(job_key(job))
    fmt = lambda t: datetime.fromtimestamp(t).strftime("%m/%d %H:%M") if t else "-"
    if st.get("last_error"):
        return f"失敗 {fmt(st.get('last_fail'))}：{st['last_error'][:60]}"
    if not st.get("last_ok"):
        return "未実行"
    return f"最終成功 {fmt(st.get('last_ok'))}"
