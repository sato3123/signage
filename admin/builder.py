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
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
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

# 画面や区画と縦横比が合わないときの合わせ方
FITS = {"contain": "全体を表示（余白あり）", "cover": "はみ出す部分をカット", "stretch": "比率を変えて引き伸ばす"}

# Power BI の取得日時を出す位置
STAMPS = {"br": "右下", "bl": "左下", "tr": "右上", "tl": "左上", "none": "表示しない"}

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
                          "sources": [{"type": "folder", "path": str(d)}],
                          **({"fit": root["fit"]} if root.get("fit") else {})})
    # カット・引き伸ばしで使うチャンネルは、拡大してもぼやけないように大きめに変換する
    filled = {z.get("channel") for sp in splits for z in sp.get("zones", []) if fit_of(z) != "contain"}
    for c in chans:
        if fit_of(c) != "contain" or c["id"] in filled:
            c["fill"] = True
    return chans + splits


def fit_of(d) -> str:
    return d["fit"] if d.get("fit") in FITS else "contain"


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
            out.append({"x": x, "y": y, "w": w, "h": h, "channel": z.get("channel") or "",
                        "fit": fit_of(z)})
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
def render_zoom(sw, sh, w, h, fill) -> float:
    """画面に収まる倍率。fill のときは画面を覆う倍率（極端に細長いものは3倍まで）"""
    a, b = sorted((w / sw, h / sh))
    return min(b, a * 3) if fill else a


def pdf_to_pngs(src: Path, out_dir: Path, w: int, h: int, fill=False) -> int:
    """PDF / 画像ファイル → ページごとの PNG"""
    import pymupdf
    with pymupdf.open(src) as doc:
        for i, page in enumerate(doc, start=1):
            r = page.rect
            zoom = render_zoom(r.width, r.height, w, h, fill)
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

    def convert(self, src: Path, out_dir: Path, w: int, h: int, fill=False) -> int:
        if os.name == "nt" and self.mode in ("auto", "powerpoint"):
            try:
                return self._powerpoint(src, out_dir, w, h, fill)
            except Exception as e:
                if self.mode == "powerpoint":
                    raise
                log.warning("PowerPoint で変換できないため LibreOffice を使います: %s", e)
        return self._libreoffice(src, out_dir, w, h, fill)

    def _powerpoint(self, src, out_dir, w, h, fill):
        import pythoncom
        import win32com.client
        if self.app is None:
            pythoncom.CoInitialize()
            self.app = win32com.client.DispatchEx("PowerPoint.Application")
        pres = self.app.Presentations.Open(str(src.resolve()), ReadOnly=True,
                                           Untitled=False, WithWindow=False)
        try:
            sw, sh = pres.PageSetup.SlideWidth, pres.PageSetup.SlideHeight
            zoom = render_zoom(sw, sh, w, h, fill)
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

    def _libreoffice(self, src, out_dir, w, h, fill):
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
            return pdf_to_pngs(pdf, out_dir, w, h, fill)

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

    def get(self, src: Path, w: int, h: int, fill=False):
        st = src.stat()
        key = hashlib.sha1(f"{src.resolve()}|{st.st_size}|{st.st_mtime_ns}|{w}x{h}{'|fill' if fill else ''}"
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
                    n = self.ppt.convert(src, work, w, h, fill)
                else:
                    n = pdf_to_pngs(src, work, w, h, fill)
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
def with_page(url: str, name: str) -> str:
    """レポートの URL の pageName を差し替える"""
    u = urllib.parse.urlsplit(url)
    q = [x for x in u.query.split("&") if x and not x.lower().startswith("pagename=")]
    return urllib.parse.urlunsplit(u._replace(query="&".join(q + ["pageName=" + urllib.parse.quote(name, safe="")])))


def without_chrome(url: str) -> str:
    """メニューやシートのタブ、フィルターの欄を隠す指定を URL に足す（すでに指定があればそのまま）"""
    u = urllib.parse.urlsplit(url)
    q = [x for x in u.query.split("&") if x]
    have = {x.split("=")[0].lower() for x in q}
    if u.path.lower().rstrip("/").endswith(("/reportembed", "/view")):
        extra = ("navContentPaneEnabled=false", "filterPaneEnabled=false")
    else:
        extra = ("chromeless=1",)
    q += [x for x in extra if x.split("=")[0].lower() not in have]
    return urllib.parse.urlunsplit(u._replace(query="&".join(q)))


def _visible_boxes(page, selector):
    """埋め込まれた枠（iframe）の中も含めて、見えている要素の位置を大きい順に返す"""
    boxes = []
    for frame in page.frames:
        try:
            for el in frame.query_selector_all(selector):
                box = el.bounding_box() if el.is_visible() else None
                if box and box["width"] > 1 and box["height"] > 1:
                    boxes.append((box["x"], box["y"], box["x"] + box["width"], box["y"] + box["height"]))
        except Exception:       # 読み込み中に枠が入れ替わった場合など
            continue
    return sorted(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)


def report_area(page):
    """レポート本体（シートの紙面）の範囲 (左, 上, 右, 下)。見つからなければ None"""
    vp = page.viewport_size
    clip = (0, 0, vp["width"], vp["height"])
    for sel in (".canvasFlexBox", ".displayAreaViewport"):        # 紙面を収めている枠からはみ出す分は除く
        boxes = _visible_boxes(page, sel)
        if boxes:
            clip = _overlap(clip, boxes[0])
    for sel in (".displayArea", ".visualContainerHost"):
        for box in _visible_boxes(page, sel)[:1]:
            x0, y0, x1, y1 = _overlap(clip, box)
            if x1 - x0 >= vp["width"] * 0.2 and y1 - y0 >= vp["height"] * 0.2:
                return x0, y0, x1, y1
    return None


def _overlap(a, b):
    return max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])


def watch_json(page) -> list:
    """ページが受け取る JSON の応答を集める（中身は後で読む）"""
    seen = []

    def on_response(r):
        if "json" in (r.headers.get("content-type") or ""):
            seen.append(r)
    page.on("response", on_response)
    return seen


def pages_from_responses(seen) -> list:
    """レポートの構成情報を探してシート一覧にする。調べ終えた応答は seen から取り除く"""
    while seen:
        r = seen.pop(0)
        if "explor" not in r.url.lower():       # 例: .../modelsAndExploration
            continue
        try:
            pages = find_sections(r.json())
        except Exception:
            continue
        if pages:
            return pages
    return []


def find_sections(obj) -> list:
    """JSON の中から "sections": [{"name", "displayName"}, ...] を探す"""
    if isinstance(obj, list):
        children = obj
    elif isinstance(obj, dict):
        secs = obj.get("sections")
        if (isinstance(secs, list) and secs
                and all(isinstance(x, dict) and x.get("name") and x.get("displayName") for x in secs)):
            if all(isinstance(x.get("ordinal"), (int, float)) for x in secs):
                secs = sorted(secs, key=lambda x: x["ordinal"])
            return [{"name": x["name"], "title": x["displayName"], "hidden": _is_hidden(x)} for x in secs]
        children = obj.values()
    else:
        return []
    for c in children:
        found = find_sections(c)
        if found:
            return found
    return []


def _is_hidden(sec) -> bool:
    conf = sec.get("config")
    if isinstance(conf, str):
        try:
            conf = json.loads(conf)
        except ValueError:
            conf = None
    v = sec.get("visibility", conf.get("visibility") if isinstance(conf, dict) else None)
    return v in (1, "1", "HiddenInViewMode")


def list_report_pages(url: str) -> list:
    """GUI 用：レポートのシート一覧を取得する"""
    setup_logging()
    settings = load_settings()
    cache_root = Path(settings["cache_dir"])
    with BuildLock(cache_root / "build.lock"):       # ブラウザーのプロファイルは同時に1つしか開けない
        pbi = PowerBICapture(settings, cache_root)
        try:
            pages = pbi.list_pages(url)
        finally:
            pbi.close()
    log.info("シート一覧を取得しました（%d シート）", len(pages))
    return pages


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
        """[(PNG, シート名), ...] を返す。取得できなかったシートは、前回の画像があればそれを使う。

        src["pages_mode"]: "url"（URL のシートだけ・既定） / "all"（全シート） / "selected"（src["pages"] のシート）
        """
        mode, url = src.get("pages_mode", "url"), src["url"]
        pages = [{"name": None, "title": ""}]
        if mode == "all":
            pages = self._all_pages(url) or pages
        elif mode == "selected":
            pages = src.get("pages", [])
        out = []
        for pg in pages:
            png = self._capture_one(src, with_page(url, pg["name"]) if pg["name"] else url, pg, w, h)
            if png:
                out.append((png, pg.get("title") or pg["name"] or ""))
        return out

    def _all_pages(self, url):
        """今のシート一覧（非表示は除く）。読み取れないときは前回の一覧"""
        saved = self.cache_dir / (hashlib.sha1(url.encode()).hexdigest()[:20] + ".pages.json")
        try:
            pages = [p for p in self.list_pages(url) if not p["hidden"]]
            save_json(saved, pages)
            return pages
        except Exception as e:
            pages = load_json(saved, [])
            log.error("  Power BI のシート一覧を取得できません（%s）: %s",
                      "前回の一覧を使用" if pages else "URL のシートだけを取得", e)
            return pages

    def list_pages(self, url, timeout=60):
        """レポートを開き、シートの一覧 [{"name", "title", "hidden"}, ...] を返す"""
        page = self._context().new_page()
        try:
            seen = watch_json(page)
            page.goto(url, wait_until="domcontentloaded", timeout=120_000)
            end = time.time() + timeout
            while time.time() < end:
                page.wait_for_timeout(500)
                self._check_signed_in(page)
                pages = pages_from_responses(seen)
                if pages:
                    return pages
            raise RuntimeError("シートの情報を読み取れませんでした（サインインと URL を確認してください）")
        finally:
            page.close()

    @staticmethod
    def _check_signed_in(page):
        if any(s in page.url for s in ("login.microsoftonline.com", "login.live.com")):
            raise RuntimeError("Power BI のサインインが切れています（管理画面の「Power BI サインイン」から再サインイン）")

    def _capture_one(self, src, url, pg, w, h):
        """成功すれば新しい PNG、失敗したら前回成功分の PNG（無ければ None）を返す"""
        last_good = self.cache_dir / (hashlib.sha1(f"{url}|{w}x{h}".encode()).hexdigest()[:20] + ".png")
        label = " / ".join(t for t in (src.get("name") or src["url"], pg.get("title")) if t)
        crop = src.get("crop", True) and not src.get("selector")
        if crop:
            url = without_chrome(url)
        try:
            page = self._context().new_page()
            try:
                seen = watch_json(page)
                page.set_viewport_size({"width": w, "height": h})
                page.goto(url, wait_until="domcontentloaded", timeout=120_000)
                try:
                    page.wait_for_load_state("networkidle", timeout=60_000)
                except Exception:
                    pass
                self._check_signed_in(page)
                if pg["name"]:
                    # 無くなったシートを指定すると別のシートが開くため、一覧が読めたときは確かめる
                    names = [p["name"] for p in pages_from_responses(seen)]
                    if names and pg["name"] not in names:
                        log.warning("  Power BI のシートが見つかりません（表示から外します）: %s", label)
                        return None
                if src.get("wait_selector"):
                    page.wait_for_selector(src["wait_selector"], timeout=120_000)
                page.wait_for_timeout(int(float(src.get("wait_sec") or self.s["pbi_wait_sec"]) * 1000))
                tmp = last_good.with_suffix(".new.png")
                if src.get("selector"):
                    page.locator(src["selector"]).first.screenshot(path=str(tmp))
                elif crop:
                    self._shoot_report(page, tmp, w, h, last_good.with_suffix(".cropped"), label)
                else:
                    page.screenshot(path=str(tmp))
                os.replace(tmp, last_good)
                log.info("  Power BI 取得: %s", label)
            finally:
                page.close()
        except Exception as e:
            log.error("  Power BI 取得失敗（前回の画像を使用）%s: %s", label, e)
        return last_good if last_good.exists() else None

    @staticmethod
    def _shoot_report(page, path, w, h, mark: Path, label):
        """レポート本体だけを撮る"""
        area = report_area(page)
        if area is None:
            if mark.exists():     # 前は撮れていた → サインインを求める画面などを出さず、前回の画像を使う
                raise RuntimeError("レポート本体が表示されていません（サインイン切れや読み込みの遅れの可能性）")
            log.warning("  レポート本体の範囲が分からないため、画面全体を撮ります: %s", label)
            page.screenshot(path=str(path))
            return
        frames = _visible_boxes(page, ".canvasFlexBox")
        if frames:                # 枠に取られている分だけ窓を広げ、本体を本来の大きさで撮る
            x0, y0, x1, y1 = frames[0]
            dw, dh = round(w - (x1 - x0)), round(h - (y1 - y0))
            if 0 <= dw <= w and 0 <= dh <= h and dw + dh > 8:
                page.set_viewport_size({"width": w + dw, "height": h + dh})
                page.wait_for_timeout(3000)
                area = report_area(page) or area
        x0, y0, x1, y1 = math.ceil(area[0]), math.ceil(area[1]), math.floor(area[2]), math.floor(area[3])
        page.screenshot(path=str(path), clip={"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0})
        mark.touch()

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
            if min_age > 0 and now - p.stat().st_mtime < min_age:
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
    slides = []  # (png, 秒数, ラベル, 追加の情報)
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
                    pngs = cache.get(f, w, h, ch.get("fill", False))
                except Exception as e:
                    log.error("  変換失敗（スキップ）%s: %s", rel, e)
                    continue
                for i, p in enumerate(pngs, 1):
                    slides.append((p, sec, f"{folder.name}/{rel} p{i}", {}))
        elif src["type"] == "powerbi":
            for png, title in pbi_factory().capture(src, w, h):
                pos = src.get("stamp", "br")
                extra = {}
                if pos != "none":      # 画像の更新時刻＝取得した時刻。取得に失敗した間は、前回の時刻のまま
                    taken = time.strftime("%Y/%m/%d %H:%M", time.localtime(png.stat().st_mtime))
                    extra = {"stamp": f"取得 {taken}", "stamp_pos": pos}
                slides.append((png, sec, f"PowerBI: {src.get('name') or src['url']}"
                               + (f" / {title}" if title else ""), extra))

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
    for png, sec, label, extra in slides:
        name = file_hash(png)[:24] + ".png"
        target = img_dir / name
        if not target.exists():
            copy_atomic(png, target)
        entries.append({"file": name, "duration": sec, "label": label, **extra})

    fit = fit_of(ch)
    signature = hashlib.sha1((json.dumps(entries, ensure_ascii=False)
                              + (fit if fit != "contain" else "")).encode()).hexdigest()
    cur_path, prev_path = dst / "manifest.json", dst / "manifest_prev.json"
    current = load_json(cur_path, {})
    if current.get("signature") == signature:
        log.info("  変更なし（%d 枚）", len(entries))
    else:
        if cur_path.exists():
            shutil.copyfile(cur_path, prev_path)
        save_json(cur_path, {
            "channel": ch["id"], "name": ch.get("name", ""), "signature": signature, "fit": fit,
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
            if min_age > 0 and age_now - newest < min_age:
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


def single_instance(name: str) -> bool:
    """Windows で同じものが二重に動くのを防ぐ。すでに動いていれば False"""
    if os.name != "nt":
        return True
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    single_instance.handle = kernel32.CreateMutexW(None, False, name)    # 終了するまで持ち続ける
    return ctypes.get_last_error() != 183        # ERROR_ALREADY_EXISTS


def register_autostart():
    """自動更新（監視）を、サインイン時に自動で始まるよう登録し、すぐ開始する"""
    if os.name != "nt":
        raise RuntimeError("自動起動の登録は Windows でだけ使えます")
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                        str(HERE / "register_task.ps1")],
                       capture_output=True, text=True, errors="replace", timeout=120, creationflags=0x08000000)
    if r.returncode != 0:
        raise RuntimeError(f"自動起動を登録できません: {(r.stderr or r.stdout).strip()[:400]}")
    log.info("自動起動を登録し、自動更新を開始しました")


def watch():
    """常駐して変更を監視する（サインイン時に自動で起動）"""
    setup_logging()
    if not single_instance("Local\\SignageWatch"):
        log.info("監視はすでに動いています")
        return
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
