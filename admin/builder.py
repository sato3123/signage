# -*- coding: utf-8 -*-
"""
サイネージ素材の生成・公開エンジン（管理PC用）

- チャンネル（サイネージの種類）ごとに、複数のソースフォルダ（サブフォルダも含む）と
  Power BI レポートを、画面解像度の PNG に変換して NAS に公開する
- PPTX は PowerPoint でスライドごとに PNG 出力（非表示スライドは除外）
- 変更のないファイルは再変換しない（キャッシュ）
- 表示PC用プレーヤーを NAS に配信する（表示PC側は自動更新）

NAS のレイアウト:
    <nas_root>/app/                       プレーヤー本体（version.txt で版管理）
    <nas_root>/displays.json              {"PC名": "チャンネルID"}
    <nas_root>/channels/<id>/manifest.json
    <nas_root>/channels/<id>/images/*.png
    （分割画面の manifest.json は、区画の位置と、区画に出すチャンネルIDだけを持つ）
"""
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

# exe 化（PyInstaller）した場合は exe のあるフォルダを基準にする
FROZEN = getattr(sys, "frozen", False)
HERE = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
SETTINGS_PATH = HERE / "settings.json"
CHANNELS_PATH = HERE / "channels.json"

DEFAULT_SETTINGS = {
    "nas_root": r"\\NAS\signage",
    "cache_dir": str(HERE / "build_cache"),
    "pptx_converter": "auto",
    "min_file_age_sec": 30,
    "browser_channel": "msedge",
    "pbi_profile_dir": str(HERE / "pbi_profile"),
    "pbi_wait_sec": 15,
    "watch_interval_sec": 30,     # ソースフォルダの変更を確認する間隔
    "full_refresh_min": 30,       # 全チャンネル（Power BI を含む）を作り直す間隔
}

PPT_EXTS = {".pptx", ".ppt", ".pptm", ".ppsx", ".pps"}
PDF_EXTS = {".pdf"}
IMG_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff"}
ALL_EXTS = PPT_EXTS | PDF_EXTS | IMG_EXTS
IGNORE_NAMES = {"thumbs.db", "desktop.ini"}

log = logging.getLogger("builder")


# --------------------------------------------------------------------------
# 共通
# --------------------------------------------------------------------------
def setup_logging():
    if log.handlers:
        return
    (HERE / "logs").mkdir(exist_ok=True)
    fh = RotatingFileHandler(HERE / "logs" / "build.log", maxBytes=2_000_000,
                             backupCount=3, encoding="utf-8")
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if sys.stdout:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        log.addHandler(sh)
    log.setLevel(logging.INFO)


def load_json(path: Path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".part")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    s.update(load_json(SETTINGS_PATH, {}))
    return s


def load_channels():
    return load_json(CHANNELS_PATH, {"channels": []})


def natural_key(text: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", text)]


def path_sort_key(rel: Path):
    """フォルダ→ファイル名（拡張子を除く）の自然順。a.pdf < a2.pdf < a10.pdf"""
    return tuple(natural_key(part) for part in rel.parent.parts) + (natural_key(rel.stem), [rel.suffix.lower()])


INVALID_ID_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_channel_id(name: str) -> str:
    return INVALID_ID_CHARS.sub("_", name).strip().rstrip(". ") or "_"


def all_channels(data=None):
    """手動で作ったチャンネル ＋ 自動作成フォルダのサブフォルダ（1フォルダ＝1チャンネル）"""
    data = load_channels() if data is None else data
    chans = [dict(c) for c in data.get("channels", [])]
    ids = {c["id"] for c in chans}
    splits = []
    for sp in data.get("split_screens", []):
        if sp["id"] in ids:
            log.warning("分割画面のID「%s」は他と重複するため使いません", sp["id"])
            continue
        ids.add(sp["id"])
        splits.append({**sp, "type": "split"})
    for root in data.get("auto_roots", []):
        rp = Path(root["path"])
        try:
            subs = sorted((d for d in rp.iterdir()
                           if d.is_dir() and not d.name.startswith((".", "_", "~$"))),
                          key=lambda d: natural_key(d.name))
        except OSError as e:
            log.warning("自動作成フォルダにアクセスできません（前回の内容を表示継続）: %s (%s)", rp, e)
            continue
        for d in subs:
            cid = safe_channel_id(root.get("prefix", "") + d.name)
            if cid in ids:
                log.warning("チャンネルID「%s」が重複するため、%s は使いません", cid, d)
                continue
            ids.add(cid)
            chans.append({"id": cid, "name": d.name, "auto": True,
                          "width": int(root.get("width", 1920)), "height": int(root.get("height", 1080)),
                          "interval_sec": float(root.get("interval_sec", 10)),
                          "sources": [{"type": "folder", "path": str(d)}]})
    return chans + splits


def clean_zones(zones):
    """区画（左・上・幅・高さを画面に対する % で指定）を検査し、画面内に収めて返す"""
    out = []
    for z in zones:
        try:
            x, y = (min(max(float(z[k]), 0.0), 100.0) for k in ("x", "y"))
            w, h = min(float(z["w"]), 100.0 - x), min(float(z["h"]), 100.0 - y)
        except (KeyError, TypeError, ValueError):
            continue
        if w > 0 and h > 0:
            out.append({"x": x, "y": y, "w": w, "h": h, "channel": z.get("channel") or ""})
    return out


def copy_atomic(src: Path, dst: Path):
    part = dst.with_name("." + dst.name + ".part")
    shutil.copy2(src, part)   # 実行権限なども保持
    os.replace(part, dst)


def file_hash(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class BuildLock:
    """GUI とタスクスケジューラの同時実行を防ぐ"""

    def __init__(self, path: Path):
        self.path = path

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                if time.time() - self.path.stat().st_mtime > 2 * 3600:
                    self.path.unlink(missing_ok=True)   # 古いロックは破棄
                    continue
                raise RuntimeError("別の生成処理が実行中です。しばらく待ってから再実行してください。")
        raise RuntimeError("ロックを取得できません")

    def __exit__(self, *a):
        self.path.unlink(missing_ok=True)


# --------------------------------------------------------------------------
# 変換
# --------------------------------------------------------------------------
def pdf_to_pngs(src: Path, out_dir: Path, w: int, h: int) -> int:
    """PDF / 画像ファイル → ページごとの PNG（画面に収まるサイズ）"""
    import pymupdf
    with pymupdf.open(src) as doc:
        for i, page in enumerate(doc, start=1):
            r = page.rect
            zoom = min(w / r.width, h / r.height)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            pix.save(out_dir / f"p{i:04d}.png")
        return doc.page_count


def find_soffice():
    for name in ("soffice", "soffice.exe", "libreoffice"):
        p = shutil.which(name)
        if p:
            return p
    for p in (r"C:\Program Files\LibreOffice\program\soffice.exe",
              r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"):
        if os.path.exists(p):
            return p
    return None


class PptConverter:
    """PowerPoint を1回だけ起動して使い回す"""

    def __init__(self, mode="auto"):
        self.mode = mode
        self.app = None

    def convert(self, src: Path, out_dir: Path, w: int, h: int) -> int:
        if os.name == "nt" and self.mode in ("auto", "powerpoint"):
            try:
                return self._powerpoint(src, out_dir, w, h)
            except Exception as e:
                if self.mode == "powerpoint":
                    raise
                log.warning("PowerPoint で変換できないため LibreOffice を使います: %s", e)
        return self._libreoffice(src, out_dir, w, h)

    def _powerpoint(self, src, out_dir, w, h):
        import pythoncom
        import win32com.client
        if self.app is None:
            pythoncom.CoInitialize()
            self.app = win32com.client.DispatchEx("PowerPoint.Application")
        pres = self.app.Presentations.Open(str(src.resolve()), ReadOnly=True,
                                           Untitled=False, WithWindow=False)
        try:
            sw, sh = pres.PageSetup.SlideWidth, pres.PageSetup.SlideHeight
            zoom = min(w / sw, h / sh)
            ow, oh = int(round(sw * zoom)), int(round(sh * zoom))
            n = 0
            for slide in pres.Slides:
                if slide.SlideShowTransition.Hidden:   # 非表示スライドは除外
                    continue
                n += 1
                slide.Export(str((out_dir / f"p{n:04d}.png").resolve()), "PNG", ow, oh)
            return n
        finally:
            pres.Close()

    def _libreoffice(self, src, out_dir, w, h):
        soffice = find_soffice()
        if not soffice:
            raise RuntimeError("PowerPoint も LibreOffice も使えません")
        with tempfile.TemporaryDirectory() as td:
            flags = 0x08000000 if os.name == "nt" else 0
            subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", td, str(src)],
                           check=True, timeout=600, creationflags=flags,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            pdf = Path(td) / (src.stem + ".pdf")
            if not pdf.exists():
                raise RuntimeError("LibreOffice の変換に失敗しました")
            return pdf_to_pngs(pdf, out_dir, w, h)

    def close(self):
        if self.app is not None:
            try:
                if self.app.Presentations.Count == 0:
                    self.app.Quit()
            except Exception:
                pass
            self.app = None


class RenderCache:
    """ソースファイル（パス・サイズ・更新日時・解像度）単位で変換結果を保持"""

    def __init__(self, root: Path, ppt: PptConverter):
        self.root = root
        self.ppt = ppt
        self.used = set()
        root.mkdir(parents=True, exist_ok=True)

    def get(self, src: Path, w: int, h: int):
        st = src.stat()
        key = hashlib.sha1(f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}|{w}x{h}"
                           .encode("utf-8")).hexdigest()[:20]
        out = self.root / key
        self.used.add(key)
        if not (out / ".done").exists():
            log.info("  変換: %s", src.name)
            work = self.root / (key + ".work")
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir()
            try:
                if src.suffix.lower() in PPT_EXTS:
                    n = self.ppt.convert(src, work, w, h)
                else:
                    n = pdf_to_pngs(src, work, w, h)
                (work / ".done").write_text(str(n))
                shutil.rmtree(out, ignore_errors=True)
                os.replace(work, out)
            except Exception:
                shutil.rmtree(work, ignore_errors=True)
                raise
        return sorted(out.glob("p*.png"))

    def cleanup(self):
        for d in self.root.iterdir():
            if d.is_dir() and d.name not in self.used:
                shutil.rmtree(d, ignore_errors=True)


# --------------------------------------------------------------------------
# Power BI
# --------------------------------------------------------------------------
class PowerBICapture:
    def __init__(self, settings, cache_dir: Path):
        self.s = settings
        self.cache_dir = cache_dir / "powerbi"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._pw = self._ctx = None

    def _context(self, headless=True):
        if self._ctx is None:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            kw = dict(headless=headless, locale="ja-JP", viewport={"width": 1920, "height": 1080})
            if self.s.get("browser_channel"):
                kw["channel"] = self.s["browser_channel"]
            self._ctx = self._pw.chromium.launch_persistent_context(self.s["pbi_profile_dir"], **kw)
        return self._ctx

    def capture(self, src: dict, w: int, h: int):
        """成功すれば新しい PNG、失敗したら前回成功分の PNG（無ければ None）を返す"""
        url = src["url"]
        last_good = self.cache_dir / (hashlib.sha1(f"{url}|{w}x{h}".encode()).hexdigest()[:20] + ".png")
        try:
            ctx = self._context()
            page = ctx.new_page()
            try:
                page.set_viewport_size({"width": w, "height": h})
                page.goto(url, wait_until="domcontentloaded", timeout=120_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=60_000)
                except Exception:
                    pass
                if any(s in page.url for s in ("login.microsoftonline.com", "login.live.com")):
                    raise RuntimeError("Power BI のサインインが切れています（管理画面の「Power BI サインイン」から再サインイン）")
                if src.get("wait_selector"):
                    page.wait_for_selector(src["wait_selector"], timeout=120_000)
                page.wait_for_timeout(int(float(src.get("wait_sec") or self.s["pbi_wait_sec"]) * 1000))
                tmp = last_good.with_suffix(".new.png")
                if src.get("selector"):
                    page.locator(src["selector"]).first.screenshot(path=str(tmp))
                else:
                    page.screenshot(path=str(tmp))
                os.replace(tmp, last_good)
                log.info("  Power BI 取得: %s", src.get("name") or url)
            finally:
                page.close()
        except Exception as e:
            log.error("  Power BI 取得失敗（前回の画像を使用）: %s", e)
        return last_good if last_good.exists() else None

    def close(self):
        try:
            if self._ctx:
                self._ctx.close()
            if self._pw:
                self._pw.stop()
        except Exception:
            pass

    @staticmethod
    def interactive_login(settings, url="https://app.powerbi.com/"):
        """ブラウザを開き、ユーザーがサインインしてウィンドウを閉じるまで待つ"""
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            kw = dict(headless=False, locale="ja-JP", no_viewport=True)
            if settings.get("browser_channel"):
                kw["channel"] = settings["browser_channel"]
            ctx = p.chromium.launch_persistent_context(settings["pbi_profile_dir"], **kw)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(url)
            log.info("ブラウザで Power BI にサインインし、レポートが表示されたらブラウザを閉じてください。")
            page.wait_for_event("close", timeout=0)
            ctx.close()
        log.info("サインイン情報を保存しました。")


# --------------------------------------------------------------------------
# 生成・公開
# --------------------------------------------------------------------------
def iter_source_files(folder: Path):
    """対象ファイルを列挙（サブフォルダも含む。_ . で始まるフォルダ、Office 一時ファイル等は除外）"""
    for root, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith((".", "~$", "_"))]
        for n in names:
            if (Path(n).suffix.lower() in ALL_EXTS and not n.startswith(("~$", "."))
                    and n.lower() not in IGNORE_NAMES):
                yield Path(root) / n


def list_folder_files(folder: Path, min_age: float):
    files, now = [], time.time()
    for p in iter_source_files(folder):
        try:
            if now - p.stat().st_mtime < min_age:
                log.info("  更新直後のため次回に回します: %s", p)
                continue
        except OSError:
            continue
        files.append(p)
    files.sort(key=lambda p: path_sort_key(p.relative_to(folder)))
    return files


def build_channel(ch, settings, cache: RenderCache, pbi_factory):
    w, h = int(ch.get("width", 1920)), int(ch.get("height", 1080))
    default_sec = float(ch.get("interval_sec", 10))
    slides = []  # (png, 秒数, ラベル)
    log.info("■ チャンネル %s（%s）%dx%d", ch["id"], ch.get("name", ""), w, h)

    for src in ch.get("sources", []):
        sec = float(src.get("interval_sec") or default_sec)
        if src.get("enabled", True) is False:
            continue
        if src["type"] == "folder":
            folder = Path(src["path"])
            if not folder.is_dir():
                # 一時的に見えないだけでスライドが消えるのを防ぐため、このチャンネルは公開しない
                raise RuntimeError(f"ソースフォルダにアクセスできません: {folder}")
            for f in list_folder_files(folder, float(settings["min_file_age_sec"])):
                rel = f.relative_to(folder).as_posix()
                try:
                    pngs = cache.get(f, w, h)
                except Exception as e:
                    log.error("  変換失敗（スキップ）%s: %s", rel, e)
                    continue
                for i, p in enumerate(pngs, 1):
                    slides.append((p, sec, f"{folder.name}/{rel} p{i}"))
        elif src["type"] == "powerbi":
            png = pbi_factory().capture(src, w, h)
            if png:
                slides.append((png, sec, f"PowerBI: {src.get('name') or src['url']}"))

    publish_channel(Path(settings["nas_root"]), ch, slides)


def publish_split(nas_root: Path, ch, channels):
    """分割画面を公開する。画像は持たず、どの区画にどのチャンネルを出すかだけを書く"""
    zones = clean_zones(ch.get("zones", []))
    if not zones:
        raise RuntimeError("区画がありません")
    normal = {c["id"] for c in channels if c.get("type") != "split"}
    for i, z in enumerate(zones, 1):
        if z["channel"] not in normal:
            log.warning("  区画%d のチャンネル「%s」が見つかりません", i, z["channel"] or "未設定")
    body = {"zones": zones, "gap": max(0, int(ch.get("gap", 0)))}
    signature = hashlib.sha1(json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    path = nas_root / "channels" / ch["id"] / "manifest.json"
    log.info("■ 分割画面 %s（%s）%d 区画", ch["id"], ch.get("name", ""), len(zones))
    if load_json(path, {}).get("signature") == signature:
        log.info("  変更なし")
        return
    save_json(path, {"type": "split", "channel": ch["id"], "name": ch.get("name", ""),
                     "signature": signature, "published": time.strftime("%Y-%m-%d %H:%M:%S"),
                     "slides": [], **body})
    log.info("  公開しました")


def publish_channel(nas_root: Path, ch, slides):
    dst = nas_root / "channels" / ch["id"]
    img_dir = dst / "images"
    img_dir.mkdir(parents=True, exist_ok=True)

    entries = []
    for png, sec, label in slides:
        name = file_hash(png)[:24] + ".png"
        target = img_dir / name
        if not target.exists():
            copy_atomic(png, target)
        entries.append({"file": name, "duration": sec, "label": label})

    signature = hashlib.sha1(json.dumps(entries, ensure_ascii=False).encode()).hexdigest()
    cur_path, prev_path = dst / "manifest.json", dst / "manifest_prev.json"
    current = load_json(cur_path, {})
    if current.get("signature") == signature:
        log.info("  変更なし（%d 枚）", len(entries))
    else:
        if cur_path.exists():
            shutil.copyfile(cur_path, prev_path)
        save_json(cur_path, {
            "channel": ch["id"], "name": ch.get("name", ""), "signature": signature,
            "published": time.strftime("%Y-%m-%d %H:%M:%S"), "slides": entries})
        log.info("  公開しました（%d 枚）", len(entries))

    # 今回と前回のマニフェストで使っていない画像を削除（同期途中の表示PCに配慮）
    keep = {e["file"] for e in entries}
    keep |= {e["file"] for e in load_json(prev_path, {}).get("slides", [])}
    for p in img_dir.iterdir():
        if p.name not in keep and (not p.name.endswith(".part") or time.time() - p.stat().st_mtime > 3600):
            try:
                p.unlink()
            except OSError:
                pass


def build(channel_ids=None):
    setup_logging()
    settings = load_settings()
    channels = all_channels()
    cache_root = Path(settings["cache_dir"])
    ok = True
    with BuildLock(cache_root / "build.lock"):
        ppt = PptConverter(settings["pptx_converter"])
        cache = RenderCache(cache_root / "render", ppt)
        pbi = None

        def pbi_factory():
            nonlocal pbi
            if pbi is None:
                pbi = PowerBICapture(settings, cache_root)
            return pbi

        try:
            for ch in channels:
                if channel_ids and ch["id"] not in channel_ids:
                    continue
                try:
                    if ch.get("type") == "split":
                        publish_split(Path(settings["nas_root"]), ch, channels)
                    else:
                        build_channel(ch, settings, cache, pbi_factory)
                except Exception as e:
                    ok = False
                    log.error("  チャンネル %s は公開しませんでした（前回の内容を表示継続）: %s", ch["id"], e)
        finally:
            ppt.close()
            if pbi:
                pbi.close()
        if not channel_ids and ok:
            cache.cleanup()
    log.info("完了")
    return ok


# --------------------------------------------------------------------------
# 変更の監視（ソースが更新されたら、そのチャンネルだけすぐ作り直す）
# --------------------------------------------------------------------------
def channel_fingerprint(ch):
    """チャンネルの設定とソースファイル（パス・サイズ・更新日時）から指紋を作る。
    戻り値: (指紋, いちばん新しいファイルの更新時刻)"""
    h = hashlib.sha1(json.dumps(ch, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    newest = 0.0
    for src in ch.get("sources", []):
        if src.get("type") != "folder" or src.get("enabled", True) is False:
            continue
        folder = Path(src["path"])
        try:
            if not folder.is_dir():
                h.update(b"missing|" + str(folder).encode("utf-8"))
                continue
            for p in iter_source_files(folder):
                try:
                    st = p.stat()
                except OSError:
                    continue
                h.update(f"{p}|{st.st_size}|{st.st_mtime_ns}\n".encode("utf-8"))
                newest = max(newest, st.st_mtime)
        except OSError:
            h.update(b"error|" + str(folder).encode("utf-8"))
    return h.hexdigest(), newest


class Watcher:
    def __init__(self):
        self.last_fp = {}
        self.last_full = 0.0

    def poll(self, now=None):
        """1回分の確認。作り直したチャンネルIDのリストを返す"""
        now = time.time() if now is None else now
        settings = load_settings()
        try:
            import forguncy                      # 期限が来た Forguncy 取得ジョブを先に実行
            forguncy.run_due_jobs(now)
        except Exception:
            log.exception("Forguncy 取得ジョブでエラー")
        chans = all_channels()
        min_age = float(settings["min_file_age_sec"])
        full_due = now - self.last_full >= float(settings["full_refresh_min"]) * 60
        self._heartbeat(settings, now)

        age_now = max(now, time.time())         # 取得ジョブがたった今書いたファイルも正しく判定する
        todo, fps = [], {}
        for ch in chans:
            fp, newest = channel_fingerprint(ch)
            if not full_due and fp == self.last_fp.get(ch["id"]):
                continue
            if age_now - newest < min_age:
                continue          # 書き込み途中かもしれないので、落ち着いてから作り直す
            todo.append(ch["id"])
            fps[ch["id"]] = fp
        if not todo:
            return []
        if not full_due:
            log.info("変更を検知: %s", ", ".join(todo))
        everything = full_due and len(todo) == len(chans)
        try:
            build(None if everything else todo)
        except RuntimeError as e:      # 手動の生成と重なった → 次回に再試行
            log.info("%s", e)
            return []
        self.last_fp.update(fps)
        if full_due:
            self.last_full = now
        return todo

    @staticmethod
    def _heartbeat(settings, now):
        try:
            p = Path(settings["cache_dir"]) / "watch_heartbeat.txt"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(str(now), encoding="utf-8")
        except OSError:
            pass


def watch():
    """常駐して変更を監視する（ログオン時にタスクスケジューラから起動）"""
    setup_logging()
    log.info("監視を開始します")
    w = Watcher()
    while True:
        try:
            w.poll()
        except Exception:
            log.exception("監視中にエラー（続行します）")
        time.sleep(max(5.0, float(load_settings()["watch_interval_sec"])))


def watch_status():
    """GUI 用：(動作中か, 最終確認時刻)"""
    s = load_settings()
    try:
        t = float((Path(s["cache_dir"]) / "watch_heartbeat.txt").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, None
    return time.time() - t < max(5.0, float(s["watch_interval_sec"])) * 3 + 600, t


def publish_player():
    """player フォルダ（exe 版なら player.exe 一式）を NAS の app フォルダへ配信"""
    setup_logging()
    settings = load_settings()
    src = HERE / "player"
    if not src.is_dir():
        raise RuntimeError(f"配信するプレーヤーが見つかりません: {src}")
    dst = Path(settings["nas_root"]) / "app"
    dst.mkdir(parents=True, exist_ok=True)
    files = sorted(p for p in src.rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts and p.name != "version.txt")
    h = hashlib.sha1()
    for p in files:
        h.update(p.relative_to(src).as_posix().encode())
        h.update(p.read_bytes())
    version = time.strftime("%Y%m%d-%H%M%S-") + h.hexdigest()[:8]

    rels = set()
    for p in files:
        rel = p.relative_to(src)
        rels.add(rel)
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        copy_atomic(p, dst / rel)
    for p in dst.rglob("*"):
        if p.is_file() and p.name != "version.txt" and p.relative_to(dst) not in rels:
            p.unlink()
    # version.txt は最後に書く（表示PCはこれを見て更新を判断する）
    part = dst / ".version.txt.part"
    part.write_text(version, encoding="utf-8")
    os.replace(part, dst / "version.txt")
    log.info("プレーヤーを配信しました: version %s", version)
    return version


def load_displays():
    return load_json(Path(load_settings()["nas_root"]) / "displays.json", {})


def save_displays(mapping: dict):
    save_json(Path(load_settings()["nas_root"]) / "displays.json", mapping)
